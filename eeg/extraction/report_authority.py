"""Bind the six report-authority slots for a Main dataset (M1, PM brief pm135 item 3).

At Main dataset creation the binder reads two saved records only -- the freeze record
(the study-state ``record_refs`` the preregistration freeze wrote) and each accepted
Run's own ``run_manifest.json`` -- and decides, slot by slot, whether the Runs match
the freeze. A matching slot is ``FROZEN`` with a binding made of ids, numbers and
digests (and, for the impedance slot, the method's approval basis token and current
approval date, D2/pm408), ending with ``freeze <freeze_record_digest>``. The freeze record is
used only when its ``freeze_record_digest`` matches its contents (recomputed with
the freeze writer's own ``eeg.acquisition.study_state.freeze_record_digest``): a
record edited after the freeze binds nothing. A slot that does not
match is ``UNBOUND`` with a plain reason, so the Main report fails closed and names
that slot (``eeg.reports.finality``). Nothing here is recomputed at report time: the
slots are saved in the dataset manifest and copied into the analysis manifest.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Callable, Mapping

from eeg.acquisition.study_state import Experiment1StudyState, freeze_record_digest, release_version_or_none
from eeg.contracts.approval import APPROVAL_BASES
from eeg.contracts.impedance_method_disclosure import current_approval_date
from eeg.contracts.report_authority import (
    FREEZE_HARDWARE_RUN_FIELDS,
    FROZEN,
    REPORT_AUTHORITY_SLOT_IDS,
    UNBOUND,
    binding_has_placeholder,
    compared_hardware_identity,
    freeze_citation,
    is_digest,
)
from eeg.contracts.study_state import StudyStateError
from eeg.cyton_firmware import FIRMWARE_UNKNOWN
from eeg.run_count import slot_ids, study_run_count
from vr.refresh_response_check import SETTLE_BLOCK_THRESHOLD_S, SETTLE_MARGIN


#: The largest settling time A the approved rule can give: the check blocks a
#: slowest settle above SETTLE_BLOCK_THRESHOLD_S (2.0 s), so the derived window
#: (slowest × SETTLE_MARGIN, 1.5) is never above 3.0 s (checkpoint v1.0,
#: "Headset response check and the refresh-settling exclusion window").
SETTLING_WINDOW_MAX_S = SETTLE_BLOCK_THRESHOLD_S * SETTLE_MARGIN

#: The approved settling rule, built from the check's own constants
#: (vr/refresh_response_check.py), stated once in every settling binding.
SETTLING_RULE_TEXT = (
    f"rule window slowest×{SETTLE_MARGIN!r}, block slowest >{SETTLE_BLOCK_THRESHOLD_S!r} s "
    f"(window >{SETTLING_WINDOW_MAX_S!r} s)"
)

ARCHIVE_STAGES = ("acquisition", "extraction", "analysis", "reporting")


class _Unbound(Exception):
    """One slot does not match; the message is the plain reason."""


NO_FREEZE_RECORD_REASON = "No freeze record with a freeze_record_digest is on file in the study state"
EDITED_FREEZE_RECORD_REASON = (
    "The freeze record was changed after the freeze: its contents no longer match "
    "its freeze_record_digest"
)


def _study_state_record_refs(data_root: str | Path) -> dict | None:
    try:
        refs = Experiment1StudyState(data_root).current().get("record_refs") or {}
    except StudyStateError:
        return None
    return refs if isinstance(refs, dict) else None


def freeze_record_refusal(refs: Any) -> str | None:
    """Why ``refs`` is not a usable freeze record, or ``None`` when it is: it has a
    ``freeze_record_digest`` and that digest is the one its contents give."""

    if not isinstance(refs, dict) or not is_digest(refs.get("freeze_record_digest")):
        return NO_FREEZE_RECORD_REASON
    if refs["freeze_record_digest"] != freeze_record_digest(refs):
        return EDITED_FREEZE_RECORD_REASON
    return None


def load_freeze_record(data_root: str | Path) -> dict | None:
    """The freeze record from the study-state ``record_refs``, or ``None`` when no
    record is on file or its ``freeze_record_digest`` does not match its contents."""

    refs = _study_state_record_refs(data_root)
    return refs if freeze_record_refusal(refs) is None else None


def _load_run_manifests(data_root: Path, entries: list[dict]) -> dict[str, dict]:
    manifests = {}
    for entry in entries:
        run_id = str(entry["run_id"])
        path = data_root / str(entry["run_manifest_ref"])
        try:
            manifests[run_id] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            manifests[run_id] = {}
    return manifests


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _get(mapping: Any, *path: str) -> Any:
    value = mapping
    for key in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    return value


def _authorities(manifest: dict) -> dict:
    value = _get(manifest, "operational_metadata", "purpose_snapshot", "operational_authorities")
    return value if isinstance(value, dict) else {}


def _require_freeze_fields(freeze: dict, *fields: str) -> dict[str, str]:
    values = {}
    for field in fields:
        value = _text(freeze.get(field))
        if value is None:
            raise _Unbound(f"The freeze record has no {field}")
        values[field] = value
    return values


def _recorded_methodology(freeze: dict) -> str:
    """pm154: what the freeze recorded about the preregistration file (its sha256,
    or "not present"). A record only: never compared with the file, a pin or a Run."""

    return _text(freeze.get("preregistration_digest")) or "not present"


def _methodology(freeze: dict, runs: dict[str, dict]) -> str:
    # pm154 (stage contract with eeg.reports.finality's slot-1 text): slot 1 binds
    # what the freeze recorded and the release version; it never refuses on the
    # preregistration text (absent, edited or different on a Run's manifest).
    del runs
    version = release_version_or_none(freeze.get("release_version"))
    if version is None:
        raise _Unbound(
            "The freeze record does not carry a valid release version (MAJOR.MINOR.PATCH, from the VERSION file)"
        )
    return f"methodology recorded at freeze: {_recorded_methodology(freeze)}; release v{version}"


def _settling(freeze: dict, runs: dict[str, dict]) -> str:
    del freeze
    values = []
    for run_id, manifest in runs.items():
        raw = _authorities(manifest).get("approved_refresh_stabilization_s")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw <= 0:
            raise _Unbound(f"{run_id} has no approved settling duration in its operational authorities")
        if raw > SETTLING_WINDOW_MAX_S:
            raise _Unbound(
                f"{run_id}'s approved settling duration {float(raw)!r} s is above the "
                f"{SETTLING_WINDOW_MAX_S!r} s the approved rule allows"
            )
        values.append(f"{run_id} {float(raw)!r} s")
    return f"{SETTLING_RULE_TEXT}; " + ", ".join(values)


def _impedance(freeze: dict, runs: dict[str, dict]) -> str:
    frozen = freeze.get("impedance_contact")
    if not isinstance(frozen, dict):
        raise _Unbound("The freeze record has no impedance_contact")
    expected = {key: _text(frozen.get(key)) for key in ("method_id", "method_digest", "phantom_id", "phantom_digest")}
    missing = [key for key, value in expected.items() if value is None]
    if missing:
        raise _Unbound(f"The freeze record's impedance_contact has no {', '.join(missing)}")
    approvals: list[tuple[str, tuple[str, str, str]]] = []
    for run_id, manifest in runs.items():
        authorities = _authorities(manifest)
        observed = {
            "method_id": _text(_get(authorities, "impedance_measurement_method", "method_id")),
            "method_digest": _text(_get(authorities, "impedance_measurement_method", "digest")),
            "phantom_id": _text(_get(authorities, "phantom_contact_policy", "policy_id")),
            "phantom_digest": _text(_get(authorities, "phantom_contact_policy", "digest")),
        }
        differing = [key for key in expected if observed[key] != expected[key]]
        if differing:
            raise _Unbound(
                f"{run_id}'s impedance/contact authority differs from the freeze record ({', '.join(differing)})"
            )
        # D2: the approval basis and dates each Run froze with the method record
        # (the Main attempt snapshot holds the whole record); one on every Run.
        approval = _method_approval(run_id, authorities)
        if approvals and approval != approvals[0][1]:
            first_run, first = approvals[0]
            if approval[:2] != first[:2]:
                raise _Unbound(
                    f"{run_id}'s impedance method approval ({' '.join(approval[:2])}) differs from "
                    f"{first_run}'s ({' '.join(first[:2])})"
                )
            raise _Unbound(
                f"{run_id}'s impedance method approval differs from {first_run}'s "
                "in the recorded investigator_approval.approved_at"
            )
        approvals.append((run_id, approval))
    if not approvals:
        raise _Unbound("No accepted Run names its impedance method approval")
    basis, approved_on, _ = approvals[0][1]
    return (
        f"impedance method {expected['method_id']} {expected['method_digest']} "
        f"approval_basis {basis} approved {approved_on}; "
        f"phantom policy {expected['phantom_id']} {expected['phantom_digest']}; runs {len(runs)}"
    )


def _method_approval(run_id: str, authorities: dict) -> tuple[str, str, str]:
    """``(basis, current approval day, approved_at day)`` of the method record
    ``run_id`` froze, or UNBOUND.

    The binding states the current approval day only (pm408, ``current_approval_date``,
    the same day the report's approval sentence states). The ``approved_at`` day is
    never printed; it stays in the comparison between Runs.
    """

    record = _get(authorities, "impedance_measurement_method")
    basis = _text(_get(record, "approval_basis"))
    approved_at = _text(_get(record, "investigator_approval", "approved_at"))
    approved_on = None if approved_at is None else current_approval_date(record)
    if basis not in APPROVAL_BASES or approved_on is None:
        raise _Unbound(f"{run_id}'s frozen impedance method names no approval basis and approval date")
    return basis, approved_on, approved_at[:10]


def _hardware(freeze: dict, runs: dict[str, dict]) -> str:
    frozen = freeze.get("hardware_identities")
    if not isinstance(frozen, dict):
        raise _Unbound("The freeze record has no hardware_identities")
    expected = {key: _text(frozen.get(key)) for key in FREEZE_HARDWARE_RUN_FIELDS}
    missing = [key for key, value in expected.items() if value is None]
    if missing:
        raise _Unbound(f"The freeze record's hardware_identities has no {', '.join(missing)}")
    # F1 (eeg-review of #745): a failed firmware query is the literal UNKNOWN.
    # It is not an identity and never binds, on either side.
    if expected["firmware"].upper() == FIRMWARE_UNKNOWN:
        raise _Unbound("The freeze record's firmware identity is UNKNOWN (the firmware query failed)")
    for run_id, manifest in runs.items():
        devices = _get(manifest, "operational_metadata", "devices") or {}
        blocks = {name: devices.get(name) if isinstance(devices, dict) else None for name in ("eeg", "headset")}
        if not isinstance(blocks["eeg"], dict) or not blocks["eeg"]:
            raise _Unbound(f"{run_id} has no recorded EEG board identity")
        if not isinstance(blocks["headset"], dict) or not blocks["headset"]:
            raise _Unbound(f"{run_id} has no recorded headset identity")
        run_firmware = compared_hardware_identity("firmware", blocks["eeg"].get("firmware_version"))
        if run_firmware is None or run_firmware.upper() == FIRMWARE_UNKNOWN:
            raise _Unbound(f"{run_id}'s firmware identity is UNKNOWN or missing (the firmware query failed)")
        # The meaning of each field on both sides is defined once, in
        # eeg.contracts.report_authority.FREEZE_HARDWARE_RUN_FIELDS.
        differing = [
            key for key, (block, field) in FREEZE_HARDWARE_RUN_FIELDS.items()
            if compared_hardware_identity(key, blocks[block].get(field))
            != compared_hardware_identity(key, expected[key])
        ]
        if differing:
            raise _Unbound(f"{run_id}'s hardware identity differs from the freeze record ({', '.join(differing)})")
    # The board is compared by kind only, so the binding names the kind; the port
    # is the freeze's own, never a claim about the port each Run used.
    return (
        f"board kind {compared_hardware_identity('board_id', expected['board_id'])} "
        f"freeze port {expected['board_id']} firmware {expected['firmware']} "
        f"dongle {expected['dongle_usb_serial']} quest {expected['quest_serial']} "
        f"build {expected['quest_build']} browser {expected['quest_browser_version']} "
        f"dongle firmware {_text(frozen.get('dongle_firmware')) or 'not_available'}; runs {len(runs)}"
    )


def _software(freeze: dict, runs: dict[str, dict]) -> str:
    fields = _require_freeze_fields(freeze, "software_head", "runtime_fingerprint", "dependency_lock_digest")
    archives = freeze.get("source_archive_digests")
    if not isinstance(archives, dict) or any(_text(archives.get(stage)) is None for stage in ARCHIVE_STAGES):
        raise _Unbound(
            "The freeze record does not carry all four source archive digests "
            "(acquisition, extraction, analysis, reporting)"
        )
    for run_id, manifest in runs.items():
        observed = _text(manifest.get("runtime_fingerprint"))
        if observed is None:
            raise _Unbound(f"{run_id} has no recorded runtime fingerprint")
        # Main forbids a software carry-over (v1.0, "Resuming technical validation
        # across a software update"): a carried-over Run shows a different
        # fingerprint here and is a mismatch.
        if observed != fields["runtime_fingerprint"]:
            raise _Unbound(f"{run_id}'s runtime fingerprint differs from the freeze record")
    # pm148: the release version (the committed VERSION file the freeze
    # recorded) is required and cited as ``release v<VERSION>``; the ``v`` is
    # added here, in the text, never stored.
    version = release_version_or_none(freeze.get("release_version"))
    if version is None:
        raise _Unbound(
            "The freeze record does not carry a valid release version (MAJOR.MINOR.PATCH, from the VERSION file)"
        )
    release = f" release v{version}"
    archive_text = " ".join(f"{stage} {_text(archives.get(stage))}" for stage in ARCHIVE_STAGES)
    return (
        f"commit {fields['software_head']}{release} runtime {fields['runtime_fingerprint']} "
        f"lock {fields['dependency_lock_digest']} archives {archive_text}; runs {len(runs)}"
    )


def _deferred_sd(freeze: dict, runs: dict[str, dict]) -> str:
    # pm154: the preregistration text is recorded at the freeze, never pinned here.
    for run_id, manifest in runs.items():
        raw_files = _get(manifest, "operational_metadata", "raw_files") or []
        if not any(
            isinstance(item, dict) and str(item.get("relative_path") or "").startswith("raw/sd/")
            for item in raw_files
        ):
            raise _Unbound(f"{run_id} has no attached SD card file")
    return (
        f"methodology recorded at freeze: {_recorded_methodology(freeze)}; after-sitting card import; "
        f"sd attached runs {len(runs)}"
    )


_SLOT_BINDERS: dict[str, Callable[[dict, dict[str, dict]], str]] = {
    "FINAL_METHODOLOGY_AUTHORITY": _methodology,
    "APPROVED_SETTLING_DURATION": _settling,
    "FINAL_IMPEDANCE_CONTACT_AUTHORITY": _impedance,
    "FINAL_HARDWARE_IDENTITIES": _hardware,
    "FINAL_SOFTWARE_SOURCE_DEPENDENCY_FREEZE": _software,
    "DEFERRED_SD_OVERNIGHT_COLLECTION_METHODOLOGY": _deferred_sd,
}
assert tuple(_SLOT_BINDERS) == REPORT_AUTHORITY_SLOT_IDS


def run_set_refusal(entries: Any, *, run_count: int | None = None) -> str | None:
    """Why ``entries`` are not the study's Runs each exactly once, or ``None``.

    The study's Runs are ``slot_ids(run_count)``: the Main planned Run count (PM pm162,
    the count the first Main booking recorded), or the 24-slot pool
    (``slot_ids(study_run_count())``, ``run_001`` .. ``run_024``) when None; a repeated,
    missing or extra Run id is refused by name."""

    required = slot_ids(study_run_count() if run_count is None else run_count)
    if not isinstance(entries, list) or not all(isinstance(entry, Mapping) for entry in entries):
        return f"The accepted inputs are not a list of Run entries (the study's {len(required)} Runs are required)"
    listed = [str(entry.get("run_id")) for entry in entries]
    if sorted(listed) == required:
        return None
    problems = []
    missing = [run_id for run_id in required if run_id not in listed]
    repeated = sorted({run_id for run_id in listed if listed.count(run_id) > 1})
    extra = sorted({run_id for run_id in listed if run_id not in required})
    if missing:
        problems.append("missing " + ", ".join(missing))
    if repeated:
        problems.append("repeated " + ", ".join(repeated))
    if extra:
        problems.append("not a study Run " + ", ".join(extra))
    return (
        f"The accepted Runs are not exactly the study's {len(required)} Runs "
        f"{required[0]} to {required[-1]}, each once ({'; '.join(problems)})"
    )


def _unbound(reason: str, digest: str | None) -> dict:
    return {"state": UNBOUND, "binding": "", "freeze_record_digest": digest, "reason": reason}


def build_report_authority_slots(
    data_root: str | Path,
    entries: list[dict],
    *,
    freeze_record: dict | None = None,
    run_manifests: Mapping[str, dict] | None = None,
    run_count: int | None = None,
) -> dict[str, dict]:
    """Bind the six report-authority slots for the accepted Main ``entries``.

    ``run_count`` is the Main planned Run count the entries must cover (PM pm162); None
    means the 24-slot pool, as before.

    ``entries`` are the dataset's accepted inputs (``run_id`` and ``run_manifest_ref``
    relative to ``data_root``). ``run_manifests`` may supply the already-loaded Run
    manifests by ``run_id``; ``freeze_record`` the already-loaded freeze record
    (checked against its own digest exactly like one read from the study state).
    Returns ``{slot_id: {state, binding, freeze_record_digest[, reason]}}`` in the
    fixed slot order.
    """

    root = Path(data_root)
    freeze = freeze_record if freeze_record is not None else _study_state_record_refs(root)
    refusal = freeze_record_refusal(freeze)
    if refusal is not None:
        return {slot_id: _unbound(refusal, None) for slot_id in REPORT_AUTHORITY_SLOT_IDS}
    digest = freeze["freeze_record_digest"]
    # Second stats-review of #745, F1: Runs are keyed by run_id below, so a repeated
    # entry would collapse (24 entries -> 23 Runs) and the missing Run would never be
    # compared. The entries must be the study's Runs, each exactly once.
    reason = run_set_refusal(entries, run_count=run_count)
    if reason is not None:
        return {slot_id: _unbound(reason, digest) for slot_id in REPORT_AUTHORITY_SLOT_IDS}
    if run_manifests is None:
        runs = _load_run_manifests(root, entries)
    else:
        runs = {str(entry["run_id"]): dict(run_manifests.get(str(entry["run_id"])) or {}) for entry in entries}
    if not runs or len(runs) != len(entries):
        reason = f"The {len(entries)} accepted entries give {len(runs)} distinct Runs; each Run is bound once"
        return {slot_id: _unbound(reason, digest) for slot_id in REPORT_AUTHORITY_SLOT_IDS}
    slots = {}
    for slot_id, binder in _SLOT_BINDERS.items():
        try:
            binding = f"{binder(freeze, runs)}; {freeze_citation(digest)}"
        except _Unbound as exc:
            slots[slot_id] = _unbound(str(exc), digest)
            continue
        if binding_has_placeholder(binding):
            slots[slot_id] = _unbound(
                "The binding would contain a placeholder word (NOT_YET, PENDING, TODO or TBD) "
                "from a recorded identity",
                digest,
            )
            continue
        slots[slot_id] = {"state": FROZEN, "binding": binding, "freeze_record_digest": digest}
    return slots


__all__ = [
    "EDITED_FREEZE_RECORD_REASON",
    "NO_FREEZE_RECORD_REASON",
    "SETTLING_RULE_TEXT",
    "SETTLING_WINDOW_MAX_S",
    "build_report_authority_slots",
    "freeze_record_refusal",
    "load_freeze_record",
    "run_set_refusal",
]
