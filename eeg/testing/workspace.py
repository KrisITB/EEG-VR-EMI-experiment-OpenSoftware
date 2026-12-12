"""Isolated, persisted testing-workspace authority."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import time
from pathlib import Path
from typing import Iterator

from eeg.acquisition.io import atomic_write_json
from eeg.contracts.canonical_json import canonical_json_sha256


WORKSPACE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")
TESTING_WORKFLOW_PROFILES = {
    "generate_synthetic_source.v1",
    "synthetic_failure_scenarios.v1",
    "synthetic_full_campaign.v1",
    "synthetic_single_run.v1",
}


class TestingWorkspaceError(RuntimeError):
    pass


class TestingWorkspaceManager:
    def __init__(
        self,
        root: str | Path = ".w",
        *,
        production_data_root: str | Path = "data",
    ) -> None:
        self.root = Path(root).resolve(strict=False)
        self.production_data_root = Path(production_data_root).resolve(strict=False)
        if (
            self.root == self.production_data_root
            or self.production_data_root in self.root.parents
            or self.root in self.production_data_root.parents
        ):
            raise TestingWorkspaceError(
                "Testing workspaces must be outside the production data root"
            )

    def path(self, workspace_id: str) -> Path:
        token = str(workspace_id or "").strip().lower()
        if WORKSPACE_ID_PATTERN.fullmatch(token) is None:
            raise TestingWorkspaceError("Invalid testing workspace identity")
        candidate = (self.root / token).resolve(strict=False)
        if self.root not in candidate.parents:
            raise TestingWorkspaceError("Testing workspace escapes its isolated root")
        return candidate

    def create(self, workspace_id: str, initial_state: dict) -> Path:
        path = self.path(workspace_id)
        path.mkdir(parents=True, exist_ok=False)
        (path / "data").mkdir()
        profile = str(initial_state.get("workflow_profile") or "")
        if "retention_class" not in initial_state:
            initial_state = {
                **initial_state,
                "retention_class": (
                    "release_candidate_active"
                    if initial_state.get("validation_scope")
                    else "diagnostic_preserved"
                ),
            }
        workspace_type = (
            "synthetic_full_campaign"
            if profile == "synthetic_full_campaign.v1"
            else "synthetic_failure_scenarios"
            if profile == "synthetic_failure_scenarios.v1"
            else "synthetic_single_run"
            if profile == "synthetic_single_run.v1"
            else "testing_workspace"
        )
        root_identity = canonical_json_sha256(
            {
                "schema_version": "testing_workspace_root_identity.v1",
                "workspace_id": workspace_id,
                "workspace_path": str(path),
                "isolated_root": str(self.root),
            }
        )
        creation_identity = canonical_json_sha256(
            {
                "schema_version": "testing_workspace_creation_identity.v1",
                "workspace_id": workspace_id,
                "workspace_type": workspace_type,
                "profile": profile,
                "purpose": initial_state.get("purpose"),
                "created_at": initial_state.get("created_at"),
                "root_identity": root_identity,
            }
        )
        initial_state = {
            **initial_state,
            "workspace_authority": {
                "schema_version": "testing_workspace_authority.v1",
                "workspace_id": workspace_id,
                "workspace_type": workspace_type,
                "purpose": initial_state.get("purpose"),
                "profile": profile,
                "workspace_path": str(path),
                "isolated_root": str(self.root),
                "root_identity": root_identity,
                "creation_identity": creation_identity,
                "production_data_root": str(self.production_data_root),
                "allowed_operations": ["synthetic_testing", "explicit_cleanup"],
                "cleanup_policy": {
                    "policy_id": "isolated_testing_workspace_cleanup.v1",
                    "explicit_confirmation_required": True,
                    "preservation_clear_required": True,
                    "links_and_reparse_points_allowed": False,
                    "main_experiment_evidence_allowed": False,
                },
                "production_eligibility": False,
            },
        }
        atomic_write_json(path / "campaign_state.v1.json", initial_state)
        return path

    def load(self, workspace_id: str) -> dict:
        state_path = self.path(workspace_id) / "campaign_state.v1.json"
        try:
            return json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TestingWorkspaceError("Testing workspace state is unreadable") from exc

    def save(self, workspace_id: str, state: dict) -> None:
        atomic_write_json(self.path(workspace_id) / "campaign_state.v1.json", state)

    def _lock_path(self, workspace_id: str) -> Path:
        return self.path(workspace_id) / "campaign_runner.lock"

    @staticmethod
    def _process_is_alive(pid: object) -> bool:
        try:
            value = int(pid)
            if value <= 0:
                return False
            os.kill(value, 0)
        except (TypeError, ValueError, ProcessLookupError):
            return False
        except PermissionError:
            return True
        except OSError as exc:
            # Windows reports a missing PID from ``os.kill(pid, 0)`` as
            # ERROR_INVALID_PARAMETER rather than ProcessLookupError. Treat
            # that one documented absence signal as stale; retain fail-closed
            # ownership for access-denied and unknown operating-system errors.
            if os.name == "nt" and getattr(exc, "winerror", None) == 87:
                return False
            return True
        return True

    def active_campaign_lock(
        self,
        workspace_id: str,
        *,
        clear_stale: bool = False,
    ) -> dict | None:
        lock_path = self._lock_path(workspace_id)
        try:
            lock = json.loads(lock_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            lock = {}
        if (
            lock.get("schema_version") == "testing_campaign_runner_lock.v1"
            and self._process_is_alive(lock.get("pid"))
        ):
            return lock
        try:
            initializing = time.time() - lock_path.stat().st_mtime < 10.0
        except OSError:
            initializing = False
        if not lock and initializing:
            return {
                "schema_version": "testing_campaign_runner_lock.v1",
                "workspace_id": workspace_id,
                "status": "initializing",
            }
        if clear_stale:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError as exc:
                raise TestingWorkspaceError(
                    "Stale testing campaign lock cannot be cleared"
                ) from exc
        return None

    def acquire_campaign_lock(self, workspace_id: str, owner_id: str) -> dict:
        lock_path = self._lock_path(workspace_id)
        payload = {
            "schema_version": "testing_campaign_runner_lock.v1",
            "workspace_id": workspace_id,
            "owner_id": owner_id,
            "pid": os.getpid(),
        }
        for _attempt in range(2):
            try:
                descriptor = os.open(
                    lock_path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
            except FileExistsError:
                active = self.active_campaign_lock(
                    workspace_id,
                    clear_stale=True,
                )
                if active is not None:
                    raise TestingWorkspaceError(
                        "Another backend process owns this campaign workspace"
                    )
                continue
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                    json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except Exception:
                lock_path.unlink(missing_ok=True)
                raise
            return payload
        raise TestingWorkspaceError("Testing campaign lock could not be acquired")

    def release_campaign_lock(self, workspace_id: str, owner_id: str) -> None:
        lock_path = self._lock_path(workspace_id)
        try:
            lock = json.loads(lock_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise TestingWorkspaceError("Testing campaign lock is unreadable") from exc
        if lock.get("owner_id") != owner_id or lock.get("pid") != os.getpid():
            raise TestingWorkspaceError(
                "Testing campaign lock belongs to another backend process"
            )
        lock_path.unlink()

    def list(self) -> list[dict]:
        if not self.root.exists():
            return []
        values = []
        for path in sorted(self.root.iterdir()):
            if not path.is_dir():
                continue
            try:
                values.append(self.load(path.name))
            except TestingWorkspaceError:
                values.append({"workspace_id": path.name, "status": "unreadable"})
        return values

    @staticmethod
    def _native_path(path: Path) -> str:
        """Return an absolute Windows path that remains usable beyond MAX_PATH."""

        value = str(path.resolve(strict=False))
        if os.name != "nt" or value.startswith("\\\\?\\"):
            return value
        if value.startswith("\\\\"):
            return "\\\\?\\UNC\\" + value[2:]
        return "\\\\?\\" + value

    @staticmethod
    def _is_reparse_stat(info: os.stat_result) -> bool:
        return bool(
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )

    def _walk_without_following_links(
        self, path: Path
    ) -> Iterator[tuple[str, os.stat_result]]:
        """Inspect a tree with extended paths, never following a reparse point."""

        root = self._native_path(path)
        try:
            root_info = os.stat(root, follow_symlinks=False)
        except OSError as exc:
            raise TestingWorkspaceError(
                "Testing workspace cannot be inspected safely"
            ) from exc
        yield "", root_info
        pending: list[tuple[str, str]] = [(root, "")]
        while pending:
            native_parent, relative_parent = pending.pop()
            try:
                with os.scandir(native_parent) as entries:
                    rows = list(entries)
            except OSError as exc:
                raise TestingWorkspaceError(
                    "Testing workspace cannot be inspected safely"
                ) from exc
            for entry in rows:
                relative = (
                    f"{relative_parent}/{entry.name}"
                    if relative_parent
                    else entry.name
                )
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise TestingWorkspaceError(
                        "Testing workspace cannot be inspected safely"
                    ) from exc
                yield relative.replace("\\", "/"), info
                if stat.S_ISDIR(info.st_mode) and not self._is_reparse_stat(info):
                    pending.append((entry.path, relative))

    def _authority_status(self, workspace_id: str, state: dict, path: Path) -> str:
        authority = state.get("workspace_authority") or {}
        expected_root_identity = canonical_json_sha256(
            {
                "schema_version": "testing_workspace_root_identity.v1",
                "workspace_id": workspace_id,
                "workspace_path": str(path),
                "isolated_root": str(self.root),
            }
        )
        expected_creation_identity = canonical_json_sha256(
            {
                "schema_version": "testing_workspace_creation_identity.v1",
                "workspace_id": workspace_id,
                "workspace_type": authority.get("workspace_type"),
                "profile": state.get("workflow_profile") or "",
                "purpose": state.get("purpose"),
                "created_at": state.get("created_at"),
                "root_identity": expected_root_identity,
            }
        )
        cleanup_policy = authority.get("cleanup_policy") or {}
        try:
            authority_path = Path(authority.get("workspace_path", "")).resolve(
                strict=False
            )
            authority_root = Path(authority.get("isolated_root", "")).resolve(
                strict=False
            )
        except (OSError, TypeError, ValueError):
            return "legacy_unverified"
        if (
            authority.get("workspace_id") == workspace_id
            and authority_path == path
            and authority_root == self.root
            and authority.get("purpose") == state.get("purpose")
            and authority.get("profile") == (state.get("workflow_profile") or "")
            and authority.get("root_identity") == expected_root_identity
            and authority.get("creation_identity") == expected_creation_identity
            and cleanup_policy.get("policy_id")
            == "isolated_testing_workspace_cleanup.v1"
            and cleanup_policy.get("explicit_confirmation_required") is True
            and cleanup_policy.get("preservation_clear_required") is True
            and authority.get("production_eligibility") is False
        ):
            return "verified"
        return "legacy_unverified"

    def inspect_cleanup_candidate(
        self, workspace_id: str, *, allow_legacy_authority: bool = False
    ) -> dict:
        """Return a fail-closed cleanup inspection without changing the workspace."""

        path = self.path(workspace_id)
        if not os.path.isdir(self._native_path(path)):
            raise TestingWorkspaceError("Testing workspace does not exist")
        state = self.load(workspace_id)
        if state.get("workspace_id") != workspace_id:
            raise TestingWorkspaceError("Testing workspace identity does not match its path")
        authority_status = self._authority_status(workspace_id, state, path)
        if authority_status != "verified" and not allow_legacy_authority:
            raise TestingWorkspaceError("Testing workspace cleanup authority is invalid")
        if (
            path == self.production_data_root
            or self.production_data_root in path.parents
            or path in self.production_data_root.parents
        ):
            raise TestingWorkspaceError(
                "Production data roots cannot be deleted as testing workspaces"
            )

        file_count = 0
        directory_count = 0
        byte_count = 0
        main_evidence: list[str] = []
        technical_validation: list[str] = []
        for relative, info in self._walk_without_following_links(path):
            if stat.S_ISLNK(info.st_mode) or self._is_reparse_stat(info):
                raise TestingWorkspaceError(
                    "Testing workspace contains a link or reparse point; cleanup refused"
                )
            lowered_parts = tuple(part.lower() for part in relative.split("/") if part)
            if "main-experiment" in lowered_parts:
                main_evidence.append(relative)
            if any(
                part in {"technical-validation", "technical_validation"}
                for part in lowered_parts
            ):
                technical_validation.append(relative)
            if stat.S_ISDIR(info.st_mode):
                directory_count += 1
            elif stat.S_ISREG(info.st_mode):
                file_count += 1
                byte_count += int(info.st_size)
        if main_evidence:
            raise TestingWorkspaceError(
                "Testing workspace contains MAIN_EXPERIMENT evidence; cleanup refused"
            )
        if technical_validation:
            raise TestingWorkspaceError(
                "Testing workspace contains technical-validation evidence; cleanup refused"
            )
        if state.get("purpose") != "PIPELINE_TEST":
            raise TestingWorkspaceError("Only PIPELINE_TEST workspaces may be cleaned")
        if state.get("workflow_profile") not in TESTING_WORKFLOW_PROFILES:
            raise TestingWorkspaceError("Testing workspace profile is not cleanup-eligible")
        return {
            "schema_version": "testing_workspace_cleanup_inspection.v1",
            "workspace_id": workspace_id,
            "workspace_path": str(path),
            "purpose": state.get("purpose"),
            "workflow_profile": state.get("workflow_profile"),
            "status": state.get("status"),
            "preserved": state.get("preserved", True),
            "authority_status": authority_status,
            "file_count": file_count,
            "directory_count": directory_count,
            "byte_count": byte_count,
            "main_experiment_evidence_count": 0,
            "technical_validation_evidence_count": 0,
            "links_or_reparse_points_count": 0,
        }

    def _assert_cleanup_safe(
        self,
        workspace_id: str,
        state: dict,
        *,
        allow_legacy_authority: bool = False,
    ) -> Path:
        path = self.path(workspace_id)
        inspection = self.inspect_cleanup_candidate(
            workspace_id, allow_legacy_authority=allow_legacy_authority
        )
        if state.get("workspace_id") != inspection["workspace_id"]:
            raise TestingWorkspaceError("Testing workspace changed during cleanup inspection")
        return path

    def delete(self, workspace_id: str, *, allow_legacy_authority: bool = False) -> None:
        state = self.load(workspace_id)
        path = self._assert_cleanup_safe(
            workspace_id,
            state,
            allow_legacy_authority=allow_legacy_authority,
        )
        shutil.rmtree(self._native_path(path))
        if os.path.lexists(self._native_path(path)):
            raise TestingWorkspaceError("Testing workspace cleanup did not remove its target")
