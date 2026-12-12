"""Immutable backend boot identity and live repository identity checks."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from eeg.runtime_fingerprint import (
    UNKNOWN_FINGERPRINT,
    RuntimeFingerprint,
    cached_runtime_fingerprint,
    normalize_runtime_fingerprint,
)


UNKNOWN_COMMIT = "not_recorded"
STALE_SOURCE_CLASSIFICATION = "FAIL_STALE_BACKEND_SOURCE_IDENTITY"


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class RepositorySourceIdentity:
    commit: str
    tracked_worktree_clean: bool


@dataclass(frozen=True)
class BackendBootIdentity:
    boot_source_commit: str
    boot_tracked_worktree_clean: bool
    backend_pid: int
    backend_started_at_utc: str
    repository_root: str
    #: what "still the same software" means for pre-run records
    #: ``eeg.runtime_fingerprint``. Captured once at boot, with the dirty flag.
    boot_runtime_fingerprint: str = UNKNOWN_FINGERPRINT
    boot_runtime_dirty: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def _run_git(repository: Path, *arguments: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *arguments],
            cwd=repository,
            capture_output=True,
            text=True,
            check=False,
            shell=False,
        )
    except OSError:
        return None


def read_repository_source_identity(repository: Path) -> RepositorySourceIdentity:
    """Read current tracked Git identity without treating untracked files as dirty."""

    root = Path(repository).resolve()
    head = _run_git(root, "rev-parse", "HEAD")
    status = _run_git(root, "status", "--short", "--untracked-files=no")
    commit = (
        head.stdout.strip()
        if head is not None and head.returncode == 0 and head.stdout.strip()
        else UNKNOWN_COMMIT
    )
    clean = bool(
        status is not None
        and status.returncode == 0
        and not status.stdout.strip()
    )
    return RepositorySourceIdentity(commit=commit, tracked_worktree_clean=clean)


def normalize_repository_source_identity(
    value: RepositorySourceIdentity | Mapping,
) -> RepositorySourceIdentity:
    if isinstance(value, RepositorySourceIdentity):
        return value
    return RepositorySourceIdentity(
        commit=str(value.get("commit") or value.get("repository_current_commit") or UNKNOWN_COMMIT),
        tracked_worktree_clean=bool(
            value.get("tracked_worktree_clean")
            if "tracked_worktree_clean" in value
            else value.get("repository_current_tracked_worktree_clean")
        ),
    )


def normalize_backend_boot_identity(
    value: BackendBootIdentity | Mapping,
) -> BackendBootIdentity:
    if isinstance(value, BackendBootIdentity):
        return value
    return BackendBootIdentity(
        boot_source_commit=str(value.get("boot_source_commit") or value.get("backend_boot_commit") or UNKNOWN_COMMIT),
        boot_tracked_worktree_clean=bool(
            value.get("boot_tracked_worktree_clean")
            if "boot_tracked_worktree_clean" in value
            else value.get("backend_boot_tracked_worktree_clean")
        ),
        backend_pid=int(value.get("backend_pid") or 0),
        backend_started_at_utc=str(value.get("backend_started_at_utc") or "not_recorded"),
        repository_root=str(value.get("repository_root") or "not_recorded"),
        boot_runtime_fingerprint=str(
            value.get("boot_runtime_fingerprint") or value.get("runtime_fingerprint") or UNKNOWN_FINGERPRINT
        ),
        boot_runtime_dirty=bool(value.get("boot_runtime_dirty", value.get("runtime_dirty", False))),
    )


def capture_backend_boot_identity(
    repository: Path,
    *,
    repository_identity_provider: Callable[[Path], RepositorySourceIdentity | Mapping] = read_repository_source_identity,
    pid_provider: Callable[[], int] = os.getpid,
    clock: Callable[[], str] = _now_utc,
    runtime_fingerprint_provider: Callable[[Path], RuntimeFingerprint | Mapping] = cached_runtime_fingerprint,
) -> BackendBootIdentity:
    """Capture the process identity once; callers retain the returned frozen value."""

    root = Path(repository).resolve()
    source = normalize_repository_source_identity(repository_identity_provider(root))
    runtime = normalize_runtime_fingerprint(runtime_fingerprint_provider(root))
    return BackendBootIdentity(
        boot_source_commit=source.commit,
        boot_tracked_worktree_clean=source.tracked_worktree_clean,
        backend_pid=int(pid_provider()),
        backend_started_at_utc=str(clock()),
        repository_root=str(root),
        boot_runtime_fingerprint=runtime.fingerprint,
        boot_runtime_dirty=runtime.dirty,
    )


def evaluate_hardware_source_identity(
    boot: BackendBootIdentity | Mapping,
    current: RepositorySourceIdentity | Mapping,
    *,
    checked_at_utc: str | None = None,
) -> dict:
    """Return explicit boot/current evidence and the fail-closed readiness result."""

    boot_value = normalize_backend_boot_identity(boot)
    current_value = normalize_repository_source_identity(current)
    boot_commit_known = bool(re.fullmatch(r"[0-9a-fA-F]{40}", boot_value.boot_source_commit))
    current_commit_known = bool(re.fullmatch(r"[0-9a-fA-F]{40}", current_value.commit))
    commits_match = bool(
        boot_commit_known
        and current_commit_known
        and boot_value.boot_source_commit == current_value.commit
    )
    ready = bool(
        commits_match
        and boot_value.boot_tracked_worktree_clean
        and current_value.tracked_worktree_clean
    )
    if ready:
        remediation = "Backend source identity matches the current clean tracked repository."
    else:
        remediation = (
            "Do not run hardware. Stop the existing backend, restore a clean tracked worktree, "
            "then start one fresh backend from the intended commit and verify source match before START TEST."
        )
    return {
        "schema_version": "backend_runtime_source_identity.v1",
        "backend_boot_commit": boot_value.boot_source_commit,
        "repository_current_commit": current_value.commit,
        "source_identity_match": commits_match,
        "backend_boot_tracked_worktree_clean": boot_value.boot_tracked_worktree_clean,
        "repository_current_tracked_worktree_clean": current_value.tracked_worktree_clean,
        "backend_pid": boot_value.backend_pid,
        "backend_started_at_utc": boot_value.backend_started_at_utc,
        "repository_root": boot_value.repository_root,
        "backend_boot_runtime_fingerprint": boot_value.boot_runtime_fingerprint,
        "backend_boot_runtime_dirty": boot_value.boot_runtime_dirty,
        "identity_checked_at_utc": checked_at_utc or _now_utc(),
        "hardware_validation_source_ready": ready,
        "failure_classification": None if ready else STALE_SOURCE_CLASSIFICATION,
        "remediation": remediation,
    }


__all__ = [
    "BackendBootIdentity",
    "RepositorySourceIdentity",
    "STALE_SOURCE_CLASSIFICATION",
    "capture_backend_boot_identity",
    "evaluate_hardware_source_identity",
    "normalize_backend_boot_identity",
    "normalize_repository_source_identity",
    "read_repository_source_identity",
]
