"""Item 4: the synthetic harness's own identity, approval and
workspace rules.

* The harness signs as ``synthetic-harness`` (any non-blank name is
  accepted by ``ProtocolSigningService.sign``; the identity is distinguished
  by its **emulator scope**, not by a name allow-list) -- with an **emulator-scoped**
   ``refresh_settling`` approval that the Main reader refuses and only the
  rehearsal / hardware-system-test reader (Arm step 6, non-Main purpose)
  accepts.
* The provenance is hard-coded emulator scope (``main_eligible`` False); an
  override that would make it Main-eligible raises before anything is written.
* The approval lives in a throwaway directory under ``local_review/`` that is
  removed when the Arm session ends, and the private ``AppState``'s own
  ``investigator_validation`` (rooted at the live, cwd-relative ``.w``) is put
  back untouched.
* Tier 4 (``campaign --release-candidate``) runs in its own throwaway workspace
  root and refuses the live ``.w``; the in-backend campaign reads the live
  signature through :class:`LiveSignatureReader` (read-only).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping

from eeg.protocol_signing import (
    NOT_RECORDED_EMULATOR,
    SIGNATURE_SCOPE_EMULATOR,
    signature_main_refusal,
)

HARNESS_IDENTITY = "synthetic-harness"
LIVE_WORKSPACE_NAME = ".w"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_THROWAWAY_PARENT = _REPO_ROOT / "local_review" / "synthetic-harness"
HARNESS_RECORD_ID = "synthetic-harness-headset-response-check"


class HarnessMainEligibilityRefused(ValueError):
    """The harness was asked to produce a Main-eligible signature/approval."""


class HarnessLiveWorkspaceRefused(ValueError):
    """The harness was pointed at the live ``.w`` workspace."""


def _primary_checkout_root() -> Path:
    """The primary checkout's root, resolved from git's common dir so a path
    into it is recognised as live even when running from a worktree. Falls
    back to this checkout's own root when git cannot answer."""

    try:
        out = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=_REPO_ROOT, check=True, capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        common = Path(out)
        if common.name == ".git":
            return common.parent.resolve(strict=False)
    except (OSError, subprocess.SubprocessError):
        pass
    return _REPO_ROOT


def is_live_workspace_root(path: str | Path) -> bool:
    """True for the live ``.w`` (cwd-relative, as ``AppState`` resolves it, or
    this checkout's or the PRIMARY checkout's own) and the live ``data``, and
    anything inside them."""

    resolved = Path(path).resolve(strict=False)
    roots = {_REPO_ROOT, _primary_checkout_root()}
    live_roots = {Path(LIVE_WORKSPACE_NAME).resolve(strict=False)}
    for root in roots:
        live_roots.add((root / LIVE_WORKSPACE_NAME).resolve(strict=False))
        live_roots.add((root / "data").resolve(strict=False))
    for live in live_roots:
        if resolved == live or live in resolved.parents:
            return True
    return False


def throwaway_workspace_root(workspace_id: str) -> Path:
    """A throwaway campaign workspace root (gitignored, inside the repository,
    never the live ``.w``)."""

    root = _THROWAWAY_PARENT / str(workspace_id).strip().lower()
    if is_live_workspace_root(root):  # pragma: no cover - defensive
        raise HarnessLiveWorkspaceRefused(str(root))
    return root


def _settling_rule() -> dict[str, Any]:
    from eeg.study_config import fixed_refresh_settling_s, load

    value_s = fixed_refresh_settling_s(load())
    rule = {
        "source": "headset_response_check",
        "decision": "D-50",
        "value_s": value_s,
        "record_id": HARNESS_RECORD_ID,
        "blocked": False,
        "emulated": True,
        "provenance": "synthetic-harness emulator default; never Main",
    }
    rule["digest"] = "sha256:" + hashlib.sha256(
        json.dumps(rule, sort_keys=True).encode()
    ).hexdigest()
    return rule


def _emulator_provenance() -> dict[str, Any]:
    return {
        "eeg_source": "emulator",
        "quest_source": "emulator",
        "board_identity": HARNESS_IDENTITY,
        "headset_identity": HARNESS_IDENTITY,
        "emulator_sourced": True,
        "main_eligible": False,
        "signature_scope": SIGNATURE_SCOPE_EMULATOR,
    }


def _snapshot(rule: Mapping[str, Any], provenance: Mapping[str, Any]) -> dict[str, Any]:
    items = [
        {"kind": kind, "record_id": NOT_RECORDED_EMULATOR, "digest": NOT_RECORDED_EMULATOR}
        for kind in (
            "impedance_method", "phantom_contact_policy", "operational_qc_policy",
            "technical_validation_set",
        )
    ]
    items.append({"kind": "refresh_settling", "record_id": rule["record_id"], "digest": rule["digest"]})
    return {
        "snapshot_id": "synthetic-harness-" + str(rule["digest"])[-12:],
        "content": {
            "approval_items": items,
            "device_provenance": dict(provenance),
            "fixed_settling_rule": dict(rule),
            "evidence": {},
        },
    }


def sign_as_synthetic_harness(service, *, _provenance_override: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Write the emulator-scoped approval lines and the
    ``synthetic-harness`` signature into ``service`` (an
    ``InvestigatorValidationService``) and point its live projection at
    the matching harness rule. Refuses, writing nothing, if the resulting
    snapshot would be Main-eligible."""

    rule = _settling_rule()
    provenance = {**_emulator_provenance(), **dict(_provenance_override or {})}
    snapshot = _snapshot(rule, provenance)
    if (
        provenance.get("main_eligible") is not False
        or provenance.get("signature_scope") != SIGNATURE_SCOPE_EMULATOR
        or provenance.get("emulator_sourced") is not True
        or signature_main_refusal(snapshot["content"]) is None
    ):
        raise HarnessMainEligibilityRefused(
            "The synthetic harness can only sign emulator-scoped, Main-ineligible records."
        )
    service.protocol_snapshot_provider = lambda: snapshot
    from eeg.protocol_signing import _now

    return service.approve_protocol_snapshot(
        snapshot=snapshot, name=HARNESS_IDENTITY, timestamp=_now()
    )


@contextlib.contextmanager
def harness_workdir():
    """A throwaway directory for one harness Arm session (gitignored, inside the
    repository, never the live ``.w``), removed on exit."""

    _THROWAWAY_PARENT.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="arm-", dir=_THROWAWAY_PARENT))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@contextlib.contextmanager
def harness_arm_session(state, root: Path | None = None):
    """Swap ``state.investigator_validation`` for a throwaway service signed by
    the harness for the duration of one Arm gate, then restore the original.
    With no ``root`` it makes (and removes) its own :func:`harness_workdir`."""

    from eeg.investigator_validation import InvestigatorValidationService

    with contextlib.ExitStack() as stack:
        work = Path(root) if root is not None else stack.enter_context(harness_workdir())
        original = getattr(state, "investigator_validation", None)
        service = InvestigatorValidationService(work / "investigator_validation")
        sign_as_synthetic_harness(service)
        state.investigator_validation = service
        try:
            yield service
        finally:
            state.investigator_validation = original


class LiveSignatureMissing(RuntimeError):
    """No usable signed line exists on the live workspace."""


LIVE_SIGNATURE_MISSING_MESSAGE = (
    "There is no signed refresh-settling line on this workspace. Sign the Protocol on "
    "Preparation first, or start the campaign from the CLI harness "
    "(python -m eeg.testing campaign ...)."
)


class LiveSignatureReader:
    """Read-only reader of the live workspace's signature + approval.

    the in-backend Diagnostics/Pre-run campaign reads the live
    signature, refuses plainly if there is none, and never calls ``snapshot``
    (``ProtocolSigningService``) nor any writer against the live ``.w``. It
    opens the investigator-validation JSON read-only (no mkdir, no service
    construction) and judges the approval against the snapshot STORED in the
    current signature, not a freshly derived one.
    """

    FILE_NAME = "investigator_validation.v1.json"

    def __init__(
        self,
        live_root: str | Path,
        *,
        config_fingerprint_provider=None,
        commit_provider=None,
    ) -> None:
        self._path = Path(live_root) / self.FILE_NAME
        self._config_fingerprint_provider = config_fingerprint_provider
        self._commit_provider = commit_provider

    def _drifted(self, signature: Mapping[str, Any]) -> bool:
        """True when the signature's recorded config fingerprint or software
        commit differs from the CURRENT one, evaluated afresh on every call
        (no caching). A fact absent on either side is "nothing to compare"
        (the convention). Does not call ``snapshot``."""

        protocol = ((signature.get("snapshot") or {}).get("content") or {}).get("protocol_identity") or {}
        recorded_fp = protocol.get("study_config_fingerprint")
        recorded_commit = (protocol.get("software") or {}).get("commit")
        if recorded_fp is not None:
            if self._config_fingerprint_provider is None:
                from eeg.study_config import fingerprint as live_fingerprint
                current_fp = live_fingerprint()
            else:
                current_fp = self._config_fingerprint_provider()
            if current_fp is not None and current_fp != recorded_fp:
                return True
        if recorded_commit is not None:
            if self._commit_provider is None:
                from eeg.investigator_validation import _project_commit
                current_commit = _project_commit(_REPO_ROOT)
            else:
                current_commit = self._commit_provider()
            if current_commit is not None and current_commit != recorded_commit:
                return True
        return False

    def _state(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def current_signed_records(self) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        """``(current signature, its approval records)`` or ``None``."""

        state = self._state()
        if state is None:
            return None
        signatures = [s for s in state.get("protocol_signatures") or [] if isinstance(s, dict) and s.get("current") is True]
        if not signatures:
            return None
        signature = signatures[-1]
        if self._drifted(signature):
            return None
        ids = set(signature.get("approval_ids") or [])
        approvals = [a for a in state.get("approvals") or [] if isinstance(a, dict) and a.get("approval_id") in ids and a.get("current") is True]
        kinds = {a.get("kind") for a in approvals}
        if "refresh_settling" not in kinds:
            return None
        return signature, approvals


@contextlib.contextmanager
def live_signature_session(state, root: Path, reader: LiveSignatureReader):
    """In-backend path: copy the live current signature + its approvals (read
    only) into a throwaway service under ``root`` and judge them against the
    signature's own stored snapshot. Raises :class:`LiveSignatureMissing` when
    there is nothing to read. The live ``.w`` is never written."""

    from eeg.investigator_validation import InvestigatorValidationService

    found = reader.current_signed_records()
    original = getattr(state, "investigator_validation", None)
    service = InvestigatorValidationService(Path(root) / "investigator_validation")
    if found is not None:
        signature, approvals = found
        data = service.load()
        data["approvals"] = [dict(a) for a in approvals]
        data["protocol_signatures"] = [dict(signature)]
        service._save(data)
        stored = dict(signature.get("snapshot") or {})
        service.protocol_snapshot_provider = lambda: stored
    state.investigator_validation = service
    try:
        yield found is not None
    finally:
        state.investigator_validation = original


__all__ = [
    "HARNESS_IDENTITY", "HarnessLiveWorkspaceRefused", "HarnessMainEligibilityRefused",
    "LIVE_SIGNATURE_MISSING_MESSAGE", "LiveSignatureMissing", "LiveSignatureReader", "live_signature_session", "harness_arm_session", "harness_workdir",
    "is_live_workspace_root", "sign_as_synthetic_harness", "throwaway_workspace_root",
]
