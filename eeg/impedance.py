"""Transactional Cyton+Daisy N-side contact-impedance measurement."""

from __future__ import annotations

import asyncio
import functools
from pathlib import Path
from typing import Any, Callable

from eeg.cyton_impedance_estimator import (
    METHOD_ID,
    estimate_acquisition,
    method_parameters,
    method_record,
    publish_bounded_raw_evidence,
)
from eeg.impedance_methods import LEGACY_METHOD_ID, resolve_method_id
from eeg.cyton_impedance_transaction import (
    REQUIRED_ACTIVE_ROWS,
    CytonImpedanceAcquisition,
    CytonImpedanceTransaction,
)
from eeg.cyton_settings import (
    IMPEDANCE_ACTIVE_SETTINGS_FIELDS,
    NORMAL_EXPERIMENT1_SETTINGS_FIELDS,
)
from eeg.impedance_evaluability import evaluate_impedance_result
from eeg.impedance_schema_v2 import build_measurement_v2
from eeg.operational_qc.stream_link_guard import (
    BOARD_STOPPED_HINT,
    require_stream_alive,
    stream_lost_reason,
)
from eeg.rail_detection import RAILED_UV_THRESHOLD


CYTON_IMPEDANCE_CHANNEL_SETTINGS = IMPEDANCE_ACTIVE_SETTINGS_FIELDS
CYTON_DEFAULT_CHANNEL_SETTINGS = NORMAL_EXPERIMENT1_SETTINGS_FIELDS


#: ADS1299 LOFF register values the new method requires (and the firmware's
#: boardReset sets): 6 nA lead-off current at 31.2 Hz.
REQUIRED_LEAD_OFF_CURRENT = "6nA"
REQUIRED_LEAD_OFF_FREQUENCY = "31.2Hz"


@functools.lru_cache(maxsize=1)
def _code_provenance() -> dict[str, Any]:
    """Git commit of the running code, resolved once per process.

    Reuses the application's existing process-start Git provenance
    (``eeg.flightdeck_snapshot.capture_process_git_provenance``).
    """

    try:
        from eeg.flightdeck_snapshot import capture_process_git_provenance

        provenance = capture_process_git_provenance()
    except Exception as exc:  # provenance is evidence, never a scan blocker
        return {"code_commit": None, "tracked_tree_clean": None, "code_commit_warning": f"{type(exc).__name__}: {exc}"}
    try:
        # runtime fingerprint: computed once per process (normally at
        # server start) and cached by eeg.runtime_fingerprint.
        from eeg.runtime_fingerprint import cached_runtime_fingerprint

        runtime = cached_runtime_fingerprint(Path(__file__).resolve().parents[1])
        runtime_fingerprint = getattr(runtime, "fingerprint", None)
        runtime_dirty = getattr(runtime, "dirty", None)
    except Exception:  # evidence only
        runtime_fingerprint = None
        runtime_dirty = None
    return {
        "code_commit": provenance.get("git_commit"),
        "tracked_tree_clean": provenance.get("tracked_tree_clean"),
        "code_commit_warning": provenance.get("warning"),
        "runtime_fingerprint": runtime_fingerprint,
        "runtime_dirty": runtime_dirty,
    }


def lead_off_current_verification(final_verification: dict | None) -> dict:
    """Read the lead-off current and frequency from the scan-end ``?`` readback.

    the LOFF register (current magnitude, frequency) is not written by
    the per-channel ``z`` commands, so the scan-end readback shows the value
    that was in force during the scan. ``verified`` only when both ADS chips
    read 6 nA and 31.2 Hz; ``mismatch`` when a parsed readback shows anything
    else; ``unknown`` without a parsed readback. This summary itself is
    evidence only: no evaluability rule reads it. But since (human
    researcher) the same scan-end readback also compares LOFF
    (and CONFIG1-4) on both chips with the required values
    (``eeg.cyton_registers.global_register_mismatches``) and a mismatch
    fails the final verification closed, so a wrong LOFF now stops board
    use; it is no longer evidence only at scan end.
    """

    readback = (final_verification or {}).get("readback") if isinstance(final_verification, dict) else None
    parsed = (readback or {}).get("parsed") if isinstance(readback, dict) else None
    if not isinstance(readback, dict) or readback.get("status") != "parsed" or not isinstance(parsed, dict):
        return {
            "status": "unknown",
            "required_current_magnitude": REQUIRED_LEAD_OFF_CURRENT,
            "required_frequency": REQUIRED_LEAD_OFF_FREQUENCY,
            "ads": None,
            "source": "scan_end_register_readback",
        }
    ads: dict[str, Any] = {}
    ok = True
    for name, summary in sorted((parsed.get("ads") or {}).items()):
        loff = (summary or {}).get("loff") or {}
        ads[name] = {
            "current_magnitude": loff.get("current_magnitude"),
            "frequency": loff.get("frequency"),
            "raw_hex": loff.get("raw_hex"),
        }
        if (
            loff.get("current_magnitude") != REQUIRED_LEAD_OFF_CURRENT
            or loff.get("frequency") != REQUIRED_LEAD_OFF_FREQUENCY
        ):
            ok = False
    if not ads:
        ok = False
    return {
        "status": "verified" if ok else "mismatch",
        "required_current_magnitude": REQUIRED_LEAD_OFF_CURRENT,
        "required_frequency": REQUIRED_LEAD_OFF_FREQUENCY,
        "ads": ads,
        "source": "scan_end_register_readback",
    }


def _method_record_digest() -> str | None:
    """The live method authority record's digest (the value an approval pins)."""

    try:
        from eeg.impedance_method_authority import load_active_impedance_method_authority

        return load_active_impedance_method_authority().get("digest")
    except Exception:  # evidence only; a missing digest never pairs (fail closed)
        return None


def _method_record_status(method_id: str) -> str:
    """The lifecycle status a scan of ``method_id`` states (D2).

    The current method's status is its authority record's own (Phantom QC refuses a
    scan whose ``method_status`` differs from the record's). The legacy method has no
    approved record and stays ``candidate``; so does an unreadable record, which
    Phantom QC then refuses (fail closed).
    """

    if resolve_method_id(method_id) != METHOD_ID:
        return "candidate"
    try:
        from eeg.impedance_method_authority import load_active_impedance_method_authority

        return str(load_active_impedance_method_authority().get("status") or "candidate")
    except Exception:  # evidence only; a mismatch is refused downstream
        return "candidate"


def _run_method_parameters(method_id: str) -> dict | None:
    """New-method parameters plus the method record digest, the running code's
    commit and the runtime fingerprint; ``None`` for legacy. Blocking
    (file reads / git) call it off the event loop."""

    params = method_parameters(method_id)
    if params is None:
        return None
    return {**params, "method_record_digest": _method_record_digest(), **_code_provenance()}


def stamp_emulated_method(summary: dict, method_id: str = METHOD_ID) -> dict:
    """Stamp a scan summary with the method id (and the new method's
    parameters). Used for the emulator's synthetic scans (which model neither
    method's physics) and for the real-board single-channel summary, so every
    record, baseline and pairing carries the method exactly as ``measure_all``
    summaries do. Blocking: call it off the event loop."""

    method = resolve_method_id(method_id)
    stamped = dict(summary or {})
    stamped["method_id"] = method
    stamped["method_status"] = _method_record_status(method)  # D2: the record's status
    parameters = _run_method_parameters(method)
    if parameters is not None:
        stamped["method_parameters"] = parameters
    else:
        stamped.pop("method_parameters", None)
    return stamped


def skipped_railed_result(method_id: str = METHOD_ID) -> dict:
    return {
        "z_kohm": None,
        "status": "RAILED",
        "color": "red",
        "mean_uV": None,
        "std_uV": None,
        "skipped": True,
        "railed": True,
        "evaluable": False,
        "evaluability_status": "railed",
        "method_id": resolve_method_id(method_id),
        "blocking_reasons": ["railed"],
    }


def _not_measured_result(reason: str, method_id: str = METHOD_ID) -> dict:
    """Represent a requested channel that a fail-closed scan did not reach."""

    return {
        "z_kohm": None,
        "status": "NOT MEASURED",
        "color": "gray",
        "mean_uV": None,
        "std_uV": None,
        "skipped": True,
        "railed": False,
        "saturated": False,
        "evaluable": False,
        "evaluability_status": "not_measured",
        "method_id": resolve_method_id(method_id),
        "blocking_reasons": [str(reason)],
        "transaction": None,
        "raw_evidence": None,
        "layer_a": None,
        "layer_b": None,
        "measurement_record": None,
    }


def _failed_transaction_result(acquisition: CytonImpedanceAcquisition) -> dict:
    return {
        "z_kohm": None,
        "status": "RECOVERY REQUIRED" if acquisition.status == "recovery_required" else "NOT EVALUABLE",
        "color": "red" if acquisition.status == "recovery_required" else "gray",
        "mean_uV": None,
        "std_uV": None,
        "active_sample_count": int(acquisition.active_sample_count),
        "required_active_sample_count": REQUIRED_ACTIVE_ROWS,
        "railed": False,
        "saturated": False,
        "evaluable": False,
        "evaluability_status": acquisition.status,
        "blocking_reasons": list(acquisition.blocking_reasons),
        "method_id": resolve_method_id(getattr(acquisition, "method_id", METHOD_ID)),
        "transaction": acquisition.evidence(),
        "raw_evidence": None,
        "layer_a": None,
        "layer_b": None,
        "measurement_record": None,
    }


def _estimate_result(
    acquisition: CytonImpedanceAcquisition,
    board_manager,
    *,
    evidence_root: str | Path,
) -> dict:
    if not acquisition.succeeded:
        result = _failed_transaction_result(acquisition)
        result["layer_b"] = evaluate_impedance_result(
            acquisition=acquisition,
            layer_a=None,
            firmware_identity=getattr(board_manager, "firmware_identity", None),
            current_connection_generation=int(getattr(board_manager, "connection_generation", 0)),
        )
        result["evaluability_status"] = result["layer_b"]["status"]
        result["blocking_reasons"] = result["layer_b"]["blocking_reasons"]
        result["measurement_record"] = build_measurement_v2(result, board_manager=board_manager)
        return result
    try:
        estimate = estimate_acquisition(
            acquisition,
            board_id=int(board_manager.board_id),
            sample_rate_hz=int(board_manager.sample_rate),
        )
        raw_evidence = publish_bounded_raw_evidence(
            acquisition,
            evidence_root,
            board_id=int(board_manager.board_id),
            sample_rate_hz=int(board_manager.sample_rate),
        )
    except Exception as exc:
        result = {
            **_failed_transaction_result(acquisition),
            "evaluability_status": "not_evaluable_estimator",
            "blocking_reasons": [f"estimator_failed:{exc}"],
        }
        result["layer_b"] = evaluate_impedance_result(
            acquisition=acquisition,
            layer_a=None,
            firmware_identity=getattr(board_manager, "firmware_identity", None),
            current_connection_generation=int(getattr(board_manager, "connection_generation", 0)),
        )
        result["measurement_record"] = build_measurement_v2(result, board_manager=board_manager)
        return result
    layer_b = evaluate_impedance_result(
        acquisition=acquisition,
        layer_a=estimate,
        firmware_identity=getattr(board_manager, "firmware_identity", None),
        current_connection_generation=int(getattr(board_manager, "connection_generation", 0)),
    )
    evaluable = layer_b["evaluable"] is True
    result = {
        "z_kohm": estimate["compatibility_estimate_kohm"] if evaluable else None,
        "compatibility_estimate_kohm": estimate["compatibility_estimate_kohm"],
        "status": "EVALUABLE ESTIMATE" if evaluable else "NOT EVALUABLE",
        "color": "neutral",
        "mean_uV": estimate["raw_mean_uV"],
        "std_uV": estimate["population_std_uV"],
        "railed": "railed" in layer_b["blocking_reasons"],
        "saturated": "saturated" in layer_b["blocking_reasons"],
        "evaluable": evaluable,
        "evaluability_status": layer_b["status"],
        "blocking_reasons": layer_b["blocking_reasons"],
        "method_id": estimate["method_id"],
        "layer_a": estimate,
        "layer_b": layer_b,
        "transaction": acquisition.evidence(),
        "raw_evidence": raw_evidence,
        "measurement_record": None,
    }
    if estimate.get("method_parameters") is not None:
        result["method_parameters"] = estimate["method_parameters"]
    result["measurement_record"] = build_measurement_v2(result, board_manager=board_manager)
    return result


def _scan_end_transport(final_verification: dict | None) -> dict:
    """Polluted replies / retries across the scan-end restore re-sends and the
    ``?`` register-dump attempts (evidence only)."""

    events = (final_verification or {}).get("events") or []
    polluted = sum(int(e.get("polluted_replies") or 0) for e in events)
    retries = sum(int(e.get("retries") or 0) for e in events)
    total = int((final_verification or {}).get("readback_attempts_total") or 0)
    unparsed = int((final_verification or {}).get("readback_unparsed_attempts") or 0)
    return {
        "restore_polluted_replies": polluted,
        "restore_retries": retries,
        "register_dump_attempts": total,
        "register_dump_unparsed_attempts": unparsed,
        "register_dump_retries": max(0, total - 1) if total else 0,
    }


_BOARD_GONE_FAILURES = frozenset(
    {"register_readback_unavailable", "stream_restart_failed", "final_stop_failed"}
)


def _board_stopped_from_evidence(summary: dict, final_verification: dict | None) -> bool:
    """True when the scan's OWN evidence shows the board stopped answering.

    The live freshness timestamp is refreshed throughout a scan on real
    hardware, so it cannot be the only signal. Evidence used: the scan-end
    verification failing in a way only an unresponsive board produces, or an
    attempted channel that returned no rows at all. A healthy slow scan
    (rows present, readback parsed) is never flagged. Diagnosis only.
    """

    if str((final_verification or {}).get("failure") or "") in _BOARD_GONE_FAILURES:
        return True
    for result in ((summary or {}).get("channels") or {}).values():
        transaction = result.get("transaction") if isinstance(result, dict) else None
        if not isinstance(transaction, dict):
            continue
        reasons = {str(r) for r in transaction.get("blocking_reasons") or []}
        # Cancelled, an explicit NAK (the board answered) and an ambiguous
        # reply are never evidence of a dead board.
        if "cancelled" in reasons or "active_command_explicit_failure" in reasons:
            continue
        if "active_command_ambiguous" in reasons:
            continue
        if reasons & {"active_command_missing", "residue_sync_no_reply"}:
            return True
        # Zero rows count only when the collect step was actually reached.
        if (
            "not_evaluable_sample_count" in reasons
            and transaction.get("active_sample_count") == 0
        ):
            return True
    return False


async def measure_channel(
    board_manager,
    ch: int,
    *,
    evidence_root: str | Path | None = None,
    method_id: str = METHOD_ID,
) -> dict:
    """Run one exclusive transaction and calculate the method's estimate."""

    result = await measure_all(
        board_manager,
        channels=[int(ch)],
        evidence_root=evidence_root,
        method_id=method_id,
    )
    return result["channels"][f"CH{int(ch):02d}"]


async def measure_all(
    board_manager,
    progress_callback: Callable[[int, dict], None] | None = None,
    *,
    skip_channels: set[int] | None = None,
    channels: list[int] | tuple[int, ...] | None = None,
    evidence_root: str | Path | None = None,
    method_id: str = METHOD_ID,
) -> dict:
    """Measure requested channels under one scan-level exclusive owner.

    ``method_id`` defaults to the current (new) method; only the legacy id
    selects the legacy settings and estimator. An unknown id raises
    ``UnknownImpedanceMethodError`` (a ``ValueError``) before any board command.
    """

    method = resolve_method_id(method_id)
    run_parameters = None
    if method != LEGACY_METHOD_ID:
        # Git provenance, the runtime fingerprint and the manifest digest are
        # blocking reads; resolve them off the event loop.
        run_parameters = await asyncio.to_thread(_run_method_parameters, method)
    requested = [int(channel) for channel in (channels or tuple(range(1, 17)))]
    if not requested or any(channel not in range(1, 17) for channel in requested):
        raise ValueError("Cyton+Daisy impedance channels must be between 1 and 16")
    skip = {int(channel) for channel in (skip_channels or set()) if int(channel) in requested}
    output_root = Path(
        evidence_root
        if evidence_root is not None
        else getattr(board_manager, "impedance_evidence_root", Path("data") / "operational_qc" / "impedance_measurements")
    )
    results: dict[str, dict] = {}

    async def publish_progress(channel: int, acquisition: CytonImpedanceAcquisition) -> None:
        value = _estimate_result(acquisition, board_manager, evidence_root=output_root)
        if run_parameters is not None and value.get("method_parameters") is not None:
            value["method_parameters"] = run_parameters
        results[f"CH{channel:02d}"] = value
        if progress_callback is not None:
            callback_result = progress_callback(channel, value)
            if asyncio.iscoroutine(callback_result):
                await callback_result

    for channel in requested:
        if channel in skip:
            value = skipped_railed_result(method)
            results[f"CH{channel:02d}"] = value
            if progress_callback is not None:
                callback_result = progress_callback(channel, value)
                if asyncio.iscoroutine(callback_result):
                    await callback_result

    active = [channel for channel in requested if channel not in skip]
    final_verification: dict | None = None
    if active:
        # Session 9: refuse before the first board command on a dead link.
        require_stream_alive(board_manager)
        transaction = CytonImpedanceTransaction(board_manager)
        # Set after construction (not as a constructor keyword) so a caller- or
        # test-supplied transaction factory keeps working unchanged.
        transaction.method_id = method
        try:
            await transaction.acquire_channels(active, progress_callback=publish_progress)
        finally:
            final_verification = transaction.final_verification
    verification_status = (
        "not_run_no_board_commands"
        if not active
        else (final_verification or {}).get("status") or "not_run"
    )
    recovery_required = bool(getattr(board_manager, "recovery_required", False))
    # Session 5 lead-off item: "completed" requires the scan-end register
    # readback to prove every channel normal with lead-off excitation off.
    verification_failed = bool(active) and verification_status != "verified"
    missing = [channel for channel in requested if f"CH{channel:02d}" not in results]
    if missing:
        reason = (
            "scan_aborted_configuration_recovery_required"
            if recovery_required
            else "scan_aborted_before_channel_measurement"
        )
        for channel in missing:
            value = _not_measured_result(reason, method)
            results[f"CH{channel:02d}"] = value
            if progress_callback is not None:
                callback_result = progress_callback(channel, value)
                if asyncio.iscoroutine(callback_result):
                    await callback_result
    ordered = {f"CH{channel:02d}": results[f"CH{channel:02d}"] for channel in requested}
    evaluable = [name for name, value in ordered.items() if value.get("evaluable") is True]
    measured = [
        name
        for name, value in ordered.items()
        if isinstance(value.get("compatibility_estimate_kohm"), (int, float))
    ]
    acquired = [
        name
        for name, value in ordered.items()
        if (value.get("transaction") or {}).get("status") == "acquired"
    ]
    # Diagnosis only: the board stopped answering/streaming during the scan.
    # No acceptance rule reads this; it just names the likely cause.
    board_stopped = _board_stopped_from_evidence(
        {"channels": ordered}, final_verification
    ) or (
        stream_lost_reason(board_manager) is not None
        and (
            bool(getattr(board_manager, "stream_loss_detected", False))
            or bool(missing)
            or verification_failed
        )
    )
    lead_off_current = (
        lead_off_current_verification(final_verification)
        if active
        else {**lead_off_current_verification(None), "status": "not_run_no_board_commands"}
    )
    summary = {
        "schema_version": "experiment1_impedance_scan_summary.v2",
        "board_stopped": board_stopped,
        "board_stopped_hint": BOARD_STOPPED_HINT if board_stopped else None,
        "method": method_record(method),
        "method_id": method,
        "method_status": _method_record_status(method),
        "channels": ordered,
        "channel_count": len(ordered),
        "transaction_acquired_channel_count": len(acquired),
        "candidate_estimate_channel_count": len(measured),
        "evaluable_channel_count": len(evaluable),
        "all_channels_evaluable": len(evaluable) == len(ordered),
        "scan_status": (
            "recovery_required"
            if recovery_required or verification_failed
            else "incomplete" if missing else "completed"
        ),
        "register_verification": {
            "status": verification_status,
            "failure": (final_verification or {}).get("failure"),
            "detail": (final_verification or {}).get("detail"),
            "mismatches": list((final_verification or {}).get("mismatches") or []),
            "unacknowledged_restore_channels": list(
                (final_verification or {}).get("unacknowledged_restore_channels") or []
            ),
            "lead_off": (final_verification or {}).get("lead_off"),
            "transport": _scan_end_transport(final_verification),
        },
        "recovery_required": recovery_required,
        "recovery_reason": (
            str(getattr(board_manager, "recovery_reason", "") or "") or None
        ),
        "lead_off_current_verification": lead_off_current,
    }
    if run_parameters is not None:
        summary["method_parameters"] = {
            **run_parameters,
            "lead_off_current_readback": lead_off_current,
        }
    return summary


async def measure_gate(board_manager, cutoff_kohm: float, *, method_id: str = METHOD_ID) -> dict:
    """Compatibility gate that fails closed unless every estimate is evaluable."""

    result = await measure_all(board_manager, method_id=method_id)
    failed = []
    values = []
    for channel, summary in result["channels"].items():
        value = summary.get("z_kohm")
        if summary.get("evaluable") is not True or not isinstance(value, (int, float)):
            failed.append(channel)
            continue
        values.append(float(value))
        if float(value) > float(cutoff_kohm):
            failed.append(channel)
    return {
        "ok": not failed,
        "cutoff_kohm": float(cutoff_kohm),
        "max_z_kohm": round(max(values), 2) if values else None,
        "failed_channels": failed,
        "channels": result["channels"],
        "method_id": result["method_id"],
    }


__all__ = [
    "CYTON_DEFAULT_CHANNEL_SETTINGS",
    "CYTON_IMPEDANCE_CHANNEL_SETTINGS",
    "lead_off_current_verification",
    "measure_all",
    "stamp_emulated_method",
    "measure_channel",
    "measure_gate",
    "skipped_railed_result",
]
