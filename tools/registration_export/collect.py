"""Read the saved FROZEN study-state record and every record it binds. Read-only.

Every value comes from a file on disk, read through the loader the software itself uses:

* the freeze record: ``eeg.extraction.report_authority.load_freeze_record`` (the same read
  the Main dataset binder uses, so ``freeze_record_digest`` here is the digest every
  report-authority binding cites in Appendix C as ``freeze <digest>``), the study phase from
  ``Experiment1StudyState.current``, and the journal's own freeze event line (the same match
  ``eeg.reports.finality._journal_freezes_digest`` makes; that helper answers only yes/no,
  and the export needs the line itself, byte for byte);
* the quality-limits record: the file the freeze names (``path@digest``), checked against that
  digest with ``canonical_json_sha256`` (the check ``eeg.study_config`` makes), its sixteenth
  limit read by ``eeg.operational_qc.qc_record.display_rate_limit_of``;
* the declared display rates: ``eeg.analysis.declared_rates.load_declared_rates``;
* the impedance method and phantom contact policy: their ``load_active_*`` loaders;
* the protocol signature and settling value: ``InvestigatorValidationService.load``.

Any record missing, unreadable, or different from what the freeze recorded is a refusal
(:class:`ExportRefused`); nothing is guessed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from eeg.acquisition.study_state import Experiment1StudyState
from eeg.analysis.declared_rates import RECORD_RELATIVE_PATH as DECLARED_RATES_RELATIVE_PATH
from eeg.analysis.declared_rates import validate_record as validate_declared_record
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.study_state import StudyPhase, StudyStateError
from eeg.extraction.report_authority import load_freeze_record
from eeg.freeze_facts import REPOSITORY_ROOT
from eeg.impedance_method_authority import ACTIVE_AUTHORITY_PATH, validate_impedance_method_authority
from eeg.investigator_validation import InvestigatorValidationService
from eeg.operational_qc.qc_record import display_rate_limit_of
from eeg.phantom_impedance_policy import (
    ACTIVE_POLICY_PATH,
    phase_absolute_max_kohm,
    validate_phantom_impedance_policy,
)

#: The phases at and after the freeze (the freeze is one-way).
FROZEN_PHASES = frozenset({
    StudyPhase.PREREGISTRATION_FROZEN.value,
    StudyPhase.COLLECTION_ACTIVE.value,
    StudyPhase.COLLECTION_COMPLETE.value,
    StudyPhase.ANALYSIS_UNLOCKED.value,
})
#: The server's runtime root default (``eeg.app_runtime.state``: ``runtime_root=".w"``).
DEFAULT_VALIDATION_SUBPATH = Path(".w") / "investigator_validation"
VALIDATION_STORE_NAME = "investigator_validation.v1.json"


class ExportRefused(RuntimeError):
    """The export cannot be made; the message says why in plain words."""


NOT_FROZEN_SENTENCE = (
    "This study has not been frozen yet; press Freeze for Main in the software first, "
    "then run this command again."
)


class StudyNotFrozen(ExportRefused):
    """No study-state record, or a phase before the freeze: the user has a step to take first."""

    def __init__(self) -> None:
        super().__init__(NOT_FROZEN_SENTENCE)


@dataclass
class FreezeExport:
    refs: dict
    study_phase: str
    freeze_event_bytes: bytes
    quality_limits: dict
    display_rate_limit: float
    declared: Any
    method: dict
    phantom: dict
    contact_limits_kohm: dict
    signature: dict
    settling: dict
    #: output name -> the bytes read ONCE from the source and checked; written as they are.
    copies: dict[str, bytes] = field(default_factory=dict)


def _read_bytes(path: Path) -> bytes:
    """The one read of a bound file: the bytes checked are the bytes written."""

    try:
        return Path(path).read_bytes()
    except OSError as exc:
        raise ExportRefused(f"The record cannot be read: {path}") from exc


def _json_of(data: bytes, path: Path):
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExportRefused(f"The record is not readable JSON: {path}") from exc


def _repo_relative(path: Path) -> Path:
    return Path(path).resolve().relative_to(REPOSITORY_ROOT.resolve())


def _freeze_event_line(journal_bytes: bytes, digest: str) -> bytes:
    """The journal's PREREGISTRATION_FROZEN line carrying ``digest``, as written (bytes)."""

    for line in journal_bytes.splitlines():
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        refs = event.get("operator_supplied_record_references") if isinstance(event, dict) else None
        if (
            isinstance(refs, dict)
            and event.get("new_state") == StudyPhase.PREREGISTRATION_FROZEN.value
            and refs.get("freeze_record_digest") == digest
        ):
            return line
    raise ExportRefused("The study-state journal holds no freeze event carrying the freeze record's digest")


def _frozen_state(data_root: Path) -> tuple[Experiment1StudyState, dict, str]:
    study = Experiment1StudyState(data_root)
    if not study.current_path.is_file():
        raise StudyNotFrozen()
    try:
        phase = study.current()["study_phase"]
    except StudyStateError as exc:
        raise ExportRefused(f"The study-state record cannot be read ({exc})") from exc
    if phase not in FROZEN_PHASES:
        raise StudyNotFrozen()
    refs = load_freeze_record(data_root)
    if refs is None:
        raise ExportRefused(
            "The study is past the freeze, but its freeze record is missing or no longer matches its digest"
        )
    return study, refs, phase


def _quality_limits(refs: dict, repository_root: Path) -> tuple[bytes, dict, float]:
    pointer = str(refs.get("frozen_technical_thresholds") or "")
    path_text, sep, digest = pointer.rpartition("@")
    if not sep or not path_text:
        raise ExportRefused("The freeze record names no quality-limits record")
    path = repository_root / path_text
    data = _read_bytes(path)
    record = _json_of(data, path)
    if canonical_json_sha256(record) != digest:
        raise ExportRefused(
            f"The quality-limits record at {path} no longer matches the digest the freeze recorded"
        )
    limit, reason = display_rate_limit_of(record)
    if limit is None:
        raise ExportRefused(f"The quality-limits record has no usable display-rate limit: {reason}")
    if not isinstance(record.get("thresholds"), dict):
        raise ExportRefused("The quality-limits record carries no limits")
    return data, record, limit


def _declared(refs: dict, repository_root: Path) -> tuple[bytes, Any]:
    frozen = refs.get("declared_display_rates")
    if not isinstance(frozen, dict):
        raise ExportRefused("The freeze record names no declared display-rate record")
    path = repository_root / DECLARED_RATES_RELATIVE_PATH
    data = _read_bytes(path)
    try:
        declared = validate_declared_record(_json_of(data, path))
    except Exception as exc:  # noqa: BLE001 -- the loader's own refusal, shown as is
        raise ExportRefused(f"The declared display-rate record cannot be read: {exc}") from exc
    if (declared.record_id, declared.record_digest) != (frozen.get("record_id"), frozen.get("record_digest")):
        raise ExportRefused(
            f"The declared display-rate record at {path} is not the one the freeze recorded"
        )
    return data, declared


def _contact(refs: dict, repository_root: Path) -> tuple[bytes, dict, bytes, dict]:
    frozen = refs.get("impedance_contact") or {}
    method_path = repository_root / _repo_relative(ACTIVE_AUTHORITY_PATH)
    phantom_path = repository_root / _repo_relative(ACTIVE_POLICY_PATH)
    method_bytes = _read_bytes(method_path)
    phantom_bytes = _read_bytes(phantom_path)
    try:
        method = validate_impedance_method_authority(_json_of(method_bytes, method_path))
        phantom = validate_phantom_impedance_policy(_json_of(phantom_bytes, phantom_path))
    except Exception as exc:  # noqa: BLE001
        raise ExportRefused(f"The impedance method or phantom contact policy cannot be read: {exc}") from exc
    if (method.get("method_id"), method.get("digest")) != (frozen.get("method_id"), frozen.get("method_digest")):
        raise ExportRefused(f"The impedance method record at {method_path} is not the one the freeze recorded")
    if (phantom.get("policy_id"), phantom.get("digest")) != (frozen.get("phantom_id"), frozen.get("phantom_digest")):
        raise ExportRefused(f"The phantom contact policy at {phantom_path} is not the one the freeze recorded")
    return method_bytes, method, phantom_bytes, phantom


def _instant(text: Any) -> datetime | None:
    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _signature(refs: dict, validation_root: Path) -> tuple[bytes, dict, dict]:
    """The protocol signature the freeze accepted: the latest one made at or before the freeze
    whose approval lines include the technical-validation set the freeze names, and the
    refresh-settling line signed with it. A signature made after the freeze is never used."""

    store_path = validation_root / VALIDATION_STORE_NAME
    if not store_path.is_file():
        # Checked first so the service never creates the folder (its constructor mkdirs).
        raise ExportRefused(f"No protocol signature store at {store_path}")
    store_bytes = _read_bytes(store_path)
    try:
        InvestigatorValidationService(validation_root).load()  # the software's own validity check
    except Exception as exc:  # noqa: BLE001
        raise ExportRefused(f"The protocol signature store cannot be read: {exc}") from exc
    state = _json_of(store_bytes, store_path)
    if not isinstance(state, dict):
        raise ExportRefused(f"The protocol signature store is not a record: {store_path}")
    approval = refs.get("technical_validation_approval_record")
    frozen_at = _instant(refs.get("frozen_at"))
    if not approval or frozen_at is None:
        raise ExportRefused("The freeze record names no technical-validation approval or no freeze time")
    candidates = []
    for row in state.get("protocol_signatures") or []:
        if not isinstance(row, dict) or approval not in (row.get("approval_ids") or []):
            continue
        signed_at = _instant(row.get("at"))
        if signed_at is not None and signed_at <= frozen_at:
            candidates.append((signed_at, row))
    if not candidates:
        raise ExportRefused(
            "No protocol signature made at or before the freeze signed the approval the freeze record names"
        )
    signature = max(candidates, key=lambda pair: pair[0])[1]
    signed = set(signature.get("approval_ids") or [])
    settling = next(
        (row for row in state.get("approvals") or []
         if isinstance(row, dict) and row.get("kind") == "refresh_settling" and row.get("approval_id") in signed),
        None,
    )
    if settling is None:
        raise ExportRefused(
            "The protocol signature carries no refresh-settling line; the signature store does not "
            "match what the freeze accepted"
        )
    return store_bytes, signature, settling


def collect(
    data_root: str | Path,
    *,
    repository_root: str | Path | None = None,
    validation_root: str | Path | None = None,
) -> FreezeExport:
    """Everything the export prints and copies, or :class:`ExportRefused`. Writes nothing."""

    data_root = Path(data_root)
    repository_root = Path(repository_root) if repository_root is not None else REPOSITORY_ROOT
    validation_root = (
        Path(validation_root) if validation_root is not None else repository_root / DEFAULT_VALIDATION_SUBPATH
    )
    study, refs, phase = _frozen_state(data_root)
    current_bytes = _read_bytes(study.current_path)
    journal_bytes = _read_bytes(study.journal_path)
    event = _freeze_event_line(journal_bytes, refs["freeze_record_digest"])
    limits_bytes, limits, display_limit = _quality_limits(refs, repository_root)
    declared_bytes, declared = _declared(refs, repository_root)
    method_bytes, method, phantom_bytes, phantom = _contact(refs, repository_root)
    store_bytes, signature, settling = _signature(refs, validation_root)
    contact_limits = {
        phase_name: phase_absolute_max_kohm(phase_name, policy=phantom) for phase_name in ("pre", "post")
    }
    return FreezeExport(
        refs=refs,
        study_phase=phase,
        freeze_event_bytes=event,
        quality_limits=limits,
        display_rate_limit=display_limit,
        declared=declared,
        method=method,
        phantom=phantom,
        contact_limits_kohm=contact_limits,
        signature=signature,
        settling=settling,
        copies={
            "study_state_current.v1.json": current_bytes,
            "study_state_transitions.v1.jsonl": journal_bytes,
            "quality_limits_record.json": limits_bytes,
            "declared_display_rates.json": declared_bytes,
            "impedance_measurement_method.json": method_bytes,
            "phantom_contact_policy.json": phantom_bytes,
            "protocol_signature_store.json": store_bytes,
        },
    )
