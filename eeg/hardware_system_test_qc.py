"""``hardware_system_test`` purpose -- the durable operational-
QC-threshold record this purpose's own Arm step 8 requires.

** (morning) one
mechanism, nothing else learns a new path.** the original
version of this module kept its own, SEPARATE durable record and pointer
file under ``data/acquisition/hardware_system_test/`` -- explicitly *not*
``config/study_config.yaml``'s ``operational_qc_thresholds`` block, on the
stated reasoning that widening that block's frozen top-level key set (see
``eeg/study_config.py``'s ``_validate_operational_qc_thresholds``) was real
schema surgery better left to a follow-up round. That reasoning is
withdrawn here on the rule: **no schema widening is needed
because none was ever required** -- ``config/study_config.yaml``'s
``operational_qc_thresholds`` block (``source``/``record``/``thresholds``)
is *already* the "hardware" set (the top-level block, as opposed to the
sibling ``.rehearsal`` block, which is always ``source: emulator``); the
file's own pre-existing comments already document exactly this: "the
hardware session later replaces `source` with `technical_validation`, sets
`record` to the real technical-validation session record's path+digest,
and overwrites every placeholder value below with a real measurement."
This module's separate ``data/acquisition/hardware_system_test/`` record
and pointer files are retired: keeping them would leave the exact three-way
divergence exists to close (Gate 6/Main-admission read
``config/study_config.yaml``'s top-level ``operational_qc_thresholds``
block; the rehearsal branch reads its ``.rehearsal`` sibling; this purpose
alone read a fourth, unrelated file nothing else consulted) -- this module
now writes and reads the exact same top-level block Gate 3/Gate 6/
Main-attempt admission already use, via ``eeg.study_config.apply_edits``
(the existing, separately-reviewed field-edit mechanism the settings
screen already uses -- not a new writer built for this purpose) and via
``eeg.study_config.operational_qc_threshold_authority``/
``operational_qc_threshold_record_refusal`` (Gate 6's own readers, reused
rather than reimplemented).

**Reuses, never reimplements, the QC writer**
(``eeg.operational_qc.qc_record.write_operational_qc_thresholds_record``,
AUD15-03 closure) for the durable technical-validation record itself --
this module supplies only the "no emulator sealing" refusal requires
for this purpose specifically (the writer itself derives
``source: technical_validation`` vs ``source: emulator`` from the sample's
own ``active_source`` field; this module additionally REFUSES to seal a
hardware_system_test record from an emulator-sourced sample, which the
writer alone would happily accept), and then threads the written record's
``{path, digest}`` and its fifteen configured threshold values (rows 1-15 of the
sixteen quality limits; row 16 is the declared display-rate limit) into
``config/study_config.yaml`` through :func:`eeg.study_config.apply_edits`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from eeg import main_test_mode
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.operational_qc.qc_record import (
    DEFAULT_RECORD_PATH,
    OperationalQCRecordError,
    validate_qc_threshold_record,
    write_operational_qc_thresholds_record,
)
from eeg.study_config import (
    ACTIVE_CONFIG_PATH,
    OPERATIONAL_QC_THRESHOLD_SOURCE,
    StudyConfigError,
    apply_edits,
    fixed_refresh_settling_s,
    operational_qc_threshold_authority,
    operational_qc_threshold_record_refusal,
)
from eeg.study_config import load as load_study_config

REPO_ROOT = Path(__file__).resolve().parent.parent

# Retained only as the default durable-record location -- the SAME default
# every other caller of `write_operational_qc_thresholds_record` uses
# (`eeg.operational_qc.qc_record.DEFAULT_RECORD_PATH`); re-exported here
# under this module's own name for callers/tests that imported it from here
HARDWARE_QC_RECORD_PATH = DEFAULT_RECORD_PATH


class HardwareSystemTestQCError(ValueError):
    """Raised for any refusal capturing or reading the hardware_system_test
    operational-QC-threshold record (never a bare exception a caller has to
    guess the meaning of)."""


def capture_hardware_qc_thresholds(
    sample_path: str | Path,
    *,
    record_path: str | Path = DEFAULT_RECORD_PATH,
    config_path: str | Path | None = None,
    repo_root: Path | None = None,
    live_identity: Mapping[str, Any] | None = None,
    contact_record: Mapping[str, Any],
) -> dict[str, Any]:
    """Derive the hardware_system_test operational-QC-threshold record from
    a recorded ``operational_qc_sample.v1`` file, refusing
    (``HardwareSystemTestQCError``) unless the sample's own
    ``active_source`` is ``"hardware"`` -- the "no emulator sealing"
    requirement for this purpose -- and then write it to the ONE location
    Gate 3, Gate 6 and Main-attempt admission already read
    (``config/study_config.yaml``'s ``operational_qc_thresholds`` block:
    ``source``, ``record``, ``thresholds``), via
    :func:`eeg.study_config.apply_edits`.

    ** (Opus, narrow admission-safety pass), preserved across :** the ``active_source == "hardware"``
    check above is only a capture-time CONVENTION -- a sample can declare
    ``active_source: "hardware"`` while its own
    ``device_identity.board_identity`` still names an emulator board, the
    exact forgery class its own (AUD15-03) already
    closed for the generic QC writer via ``live_identity``. ``live_identity``
    (typically :func:`eeg.operational_qc.qc_record.live_device_identity`'s
    own return value, passed straight through by the caller -- this module
    never queries live state itself, per the stage-isolation rule,
    ``CLAUDE.md`` section 1) is compared against the just-written record's
    own ``device_identity`` via the SAME validator already
    established (:func:`eeg.operational_qc.qc_record.
    validate_qc_threshold_record`), reused here rather than reimplemented.
    A record that fails this comparison is never left sealed on disk for a
    later read to trust: the just-written record file is removed, and
    ``config/study_config.yaml`` is never touched, before this function
    raises.

    ** (same review), preserved across :** ``sample_path``
    must resolve to a path inside the repository root (``repo_root``/
    ``REPO_ROOT``) -- refusing an absolute path outside it, or a relative
    path that escapes it via ``..``, by name, rather than joining/reading it
    unconditionally.

    Returns ``{"path", "digest", "record"}`` (the durable record's own
    repo-relative path and canonical-JSON digest, plus the full written
    record) -- :func:`read_hardware_qc_thresholds` is the reader, and reads
    back from ``config_path``, not from any file this function returns a
    path to directly.

    ``config_path`` defaults to ``None``, resolved to this module's own
    ``ACTIVE_CONFIG_PATH`` name INSIDE the function body (a fresh lookup on
    every call, never a value bound once at import time as a default
    argument would be) -- this is what lets a test safely redirect every
    real, unmodified production call site (which never passes
    ``config_path`` explicitly) at a throwaway copy via
    ``monkeypatch.setattr("eeg.hardware_system_test_qc.ACTIVE_CONFIG_PATH",
    tmp_copy)``, without ever risking a write to the real
    ``config/study_config.yaml``.
    """

    # Main test mode (pm160): the record and config/study_config.yaml are anchored to
    # the repository, not the test root, so the press refuses in test mode.
    main_test_mode.refuse_repository_write(
        "the quality-limits record (eeg/operational_qc/records, config/study_config.yaml)"
    )
    # (operator) the quality-limits record is only
    # valid when written right after the fresh contact check made by the same
    # press (``eeg.operational_qc.contact_then_record``). ``contact_record``
    # is that check's identity ({id, digest, measured_at}); it has no default
    # so no caller can write the record without naming one, and it is stored
    # inside the durable record (whose digest the Pre-run signature binds).
    if not isinstance(contact_record, Mapping) or any(
        not isinstance(contact_record.get(name), str) or not contact_record[name].strip()
        for name in ("id", "digest", "measured_at")
    ):
        raise HardwareSystemTestQCError(
            "Quality-limits capture refused -- it needs the fresh contact "
            "record made by the same press (id, digest and time). Nothing was written."
        )
    if config_path is None:
        config_path = ACTIVE_CONFIG_PATH
    root = (repo_root or REPO_ROOT).resolve()
    sample_input = Path(sample_path)
    sample_abs = (sample_input if sample_input.is_absolute() else root / sample_input).resolve()
    try:
        sample_abs.relative_to(root)
    except ValueError:
        raise HardwareSystemTestQCError(
            "'sample_path' must be a path inside the repository -- "
            f"refusing {sample_path!r}, which resolves outside it."
        )
    try:
        raw_sample = json.loads(sample_abs.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HardwareSystemTestQCError(
            f"Could not read the operational-QC sample file at {sample_path!r}: {exc}"
        ) from exc
    active_source = str(raw_sample.get("active_source") or "").strip().lower()
    if active_source != "hardware":
        raise HardwareSystemTestQCError(
            "Hardware system test requires an operational-QC sample "
            "captured on real hardware (active_source='hardware') -- no "
            "emulator sealing is permitted for a hardware system test."
        )

    #  The sync fit is what sets the drift ceiling
    # this function seals into config. A sample whose sync pulses were not
    # hardware-verified (the Daisy AUX decode is unverified today) must never
    # reach config through this path either -- fail closed, write nothing.
    provenance = raw_sample.get("sync_provenance")
    if not (isinstance(provenance, dict) and provenance.get("hardware_verified") is True):
        raise HardwareSystemTestQCError(
            "Hardware system test QC capture refused -- the sample's sync "
            "pulses are not hardware-verified (sync_provenance."
            "hardware_verified is not true), so its drift fit cannot set a "
            "threshold. Nothing was written."
        )

    try:
        result = write_operational_qc_thresholds_record(
            sample_abs, out_path=record_path, repo_root=root,
            contact_record=contact_record,
        )
    except OperationalQCRecordError as exc:
        raise HardwareSystemTestQCError(str(exc)) from exc

    # the sample's self-declared `active_source` above is a
    # convention, not proof -- compare the record's own device identity
    # against the live setup before sealing it as hardware evidence.
    identity_ok, identity_reason = validate_qc_threshold_record(
        result["record"], live_identity=live_identity, repo_root=root,
    )
    if not identity_ok:
        written_abs = root / result["path"]
        try:
            written_abs.unlink(missing_ok=True)
        except OSError:  # pragma: no cover -- best-effort cleanup only
            pass
        raise HardwareSystemTestQCError(
            "Hardware system test QC capture refused -- recorded device "
            f"identity does not match the live setup: {identity_reason}"
        )

    # thread the written record's pointer and its fifteen configured values (rows 1-15 of 16) into
    # the ONE config location Gate 3/Gate 6/Main-attempt admission already
    # read -- never a second, parallel path.
    try:
        apply_edits(
            {
                "operational_qc_thresholds.source": OPERATIONAL_QC_THRESHOLD_SOURCE,
                "operational_qc_thresholds.record": {
                    "path": result["path"],
                    "digest": result["digest"],
                },
                "operational_qc_thresholds.thresholds": dict(result["record"]["thresholds"]),
            },
            path=config_path,
            _quality_limits_press=True,  # the press is the only writer
        )
    except StudyConfigError as exc:
        written_abs = root / result["path"]
        try:
            written_abs.unlink(missing_ok=True)
        except OSError:  # pragma: no cover -- best-effort cleanup only
            pass
        raise HardwareSystemTestQCError(
            f"Hardware system test QC capture could not be written to the "
            f"study configuration: {exc}"
        ) from exc

    return result


def read_hardware_qc_thresholds(
    *,
    config_path: str | Path | None = None,
    repo_root: Path | None = None,
    live_identity: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Read the fifteen configured QC threshold values (rows 1-15 of the sixteen quality
    limits) back out of
    ``config/study_config.yaml``'s ``operational_qc_thresholds`` block --
    the ONE location Gate 6/Main-attempt admission already read -- reusing Gate 6's own readers
    (:func:`eeg.study_config.operational_qc_threshold_record_refusal`,
    :func:`eeg.study_config.operational_qc_threshold_authority`) rather than
    a second, purpose-specific admission check.

    Returns ``None`` when nothing has been captured yet (``source`` is not
    ``"technical_validation"``) or when the record fails Gate 6's own
    "absent" checks (missing thresholds, etc. -- see
    :func:`eeg.study_config.operational_qc_threshold_authority`). Raises
    :class:`HardwareSystemTestQCError` for every REFUSAL Gate 6 gives a
    plain-English reason for (missing/tamper-mismatched record, unsuitable
    content, device-identity mismatch, or a record whose own declared
    ``source`` is not ``"technical_validation"`` -- the "no emulator
    sealing", enforced as an admission gate here exactly as it already is
    at Gate 6, not only as the capture-time convention
    :func:`capture_hardware_qc_thresholds` applies once).

    ``config_path`` defaults to ``None`` (resolved to this module's own
    ``ACTIVE_CONFIG_PATH`` name at call time, symmetric with
    :func:`capture_hardware_qc_thresholds` -- see that function's own
    docstring for why this matters for tests).
    """

    if config_path is None:
        config_path = ACTIVE_CONFIG_PATH
    root = repo_root or REPO_ROOT
    try:
        config = load_study_config(config_path)
    except StudyConfigError as exc:
        raise HardwareSystemTestQCError(
            f"Study configuration is invalid: {exc}"
        ) from exc

    qc = config.get("operational_qc_thresholds")
    if not isinstance(qc, Mapping) or qc.get("source") != OPERATIONAL_QC_THRESHOLD_SOURCE:
        return None

    refusal = operational_qc_threshold_record_refusal(
        config, eeg_source="hardware", live_identity=live_identity,
    )
    if refusal is not None:
        error = HardwareSystemTestQCError(refusal)
        # PM pm107, display only: when and on which software the refused record was
        # made, read from the file the configuration pins (digest checked). The
        # record stays refused.
        error.record_on_file = None
        try:
            ref = qc.get("record") or {}
            raw = json.loads((root / str(ref["path"])).read_text(encoding="utf-8"))
            if canonical_json_sha256(raw) == ref.get("digest"):
                identity = raw.get("device_identity") or {}
                error.record_on_file = {"captured_at": raw.get("derived_at"),
                                        "runtime_fingerprint": identity.get("runtime_fingerprint")}
        except (KeyError, TypeError, AttributeError, OSError, ValueError):
            pass
        raise error

    authority =operational_qc_threshold_authority(
        config, eeg_source="hardware", live_identity=live_identity,
    )
    if authority is None:
        return None

    record_ref = qc.get("record") or {}
    status = None
    derived_at = None
    device_identity = None
    contact_record = None
    record_rel = record_ref.get("path")
    if record_rel:
        try:
            raw = json.loads((root / str(record_rel)).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        status = raw.get("status")
        derived_at = raw.get("derived_at")
        # the raw
        # record file already carries this record's own `device_identity`
        # (written by `eeg.operational_qc.qc_record.
        # write_operational_qc_thresholds_record` -- it is part of
        # `RECORD_KEYS`) but this function used to drop it on the floor,
        # so `eeg.routes_pre_run.setup_evidence_applicability`'s
        # `record.get("device_identity")` was always `None` and its
        # `evaluate_setup_evidence_applicability` call could therefore only
        # ever return `{"applicable": True...}` -- vacuous, regardless of
        # whether the live board/headset actually changed. Threading it
        # through here is what lets that comparison do real work.
        device_identity = raw.get("device_identity")
        # the contact record this limits record was made right after
        # (``None`` for a record written).
        contact_record = raw.get("contact_record")

    return {
        "path": record_ref.get("path"),
        "digest": record_ref.get("digest"),
        "source": qc.get("source"),
        "status": status,
        "derived_at": derived_at,
        "device_identity": device_identity,
        "contact_record": contact_record,
        "thresholds": dict(qc.get("thresholds") or {}),
    }


def propose_refresh_settling_duration(
    *,
    eeg_source: str | None = None,
    quest_source: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the fixed refresh-settling policy from study config.

    retired the boundary-calibration measurement from this decision:
    the value is the configured fixed window, whose provenance is hardware
    session 1's headset self-report, not an EEG-observed calibration. Live
    device sources still scope what an approval of that value may authorise:
    only a hardware/hardware proposal is eligible for the canonical Main
    approval; every other source pair remains purpose-scoped to the system
    test/rehearsal path.
    """

    if config is None:
        try:
            config = load_study_config()
        except StudyConfigError as exc:
            return {
                "available": False,
                "reason": f"Study configuration is invalid: {exc}",
            }
    proposed = fixed_refresh_settling_s(config)
    device_sources = {"eeg": eeg_source, "quest": quest_source}
    main_eligible = eeg_source == "hardware" and quest_source == "hardware"
    return {
        "available": True,
        "proposed_settling_s": proposed,
        "source": "fixed_window_config",
        "decision": "D-43",
        "device_sources": device_sources,
        "main_eligible": main_eligible,
        "approval_scope": (
            "main_and_hardware_system_test"
            if main_eligible
            else "hardware_system_test_or_rehearsal_only"
        ),
        "provenance": {
            "policy": "fixed",
            "basis": "headset_self_report",
            "session": "hardware_session_1",
            "statement": (
                "Fixed policy based on the headset's self-report in hardware session 1; "
                "not an EEG-measured calibration."
            ),
        },
    }


__all__ = [
    "HARDWARE_QC_RECORD_PATH",
    "HardwareSystemTestQCError",
    "capture_hardware_qc_thresholds",
    "read_hardware_qc_thresholds",
    "propose_refresh_settling_duration",
]
