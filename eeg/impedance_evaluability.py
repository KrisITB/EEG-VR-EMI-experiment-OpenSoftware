"""Experiment 1 impedance evaluability policy, separate from Layer A."""

from __future__ import annotations

import math
from typing import Any, Mapping

from eeg.cyton_impedance_estimator import METHOD_ID, method_record
from eeg.impedance_methods import UnknownImpedanceMethodError, resolve_method_id


VALID_ESTIMATE = "valid_estimate"
REQUIRED_STATUSES = {
    VALID_ESTIMATE,
    "not_evaluable_firmware_identity",
    "not_evaluable_configuration_unknown",
    "not_evaluable_command_missing",
    "not_evaluable_command_ambiguous",
    "not_evaluable_command_failed",
    "not_evaluable_scaling",
    "not_evaluable_sample_rate",
    "not_evaluable_sample_count",
    "not_evaluable_nonfinite",
    "not_evaluable_signal_clamped_zero",
    "railed",
    "saturated",
    "disable_failed",
    "restoration_failed",
    "connection_changed",
    "cancelled",
}
GAIN1_FULL_SCALE_UV = 4_488_000.0


def _response_status(response: Mapping[str, Any] | None, prefix: str) -> str | None:
    classification = str((response or {}).get("classification") or "missing")
    if classification == "acknowledged":
        return None
    return {
        "missing": f"not_evaluable_{prefix}_missing",
        "ambiguous": f"not_evaluable_{prefix}_ambiguous",
        "explicit_failure": f"not_evaluable_{prefix}_failed",
    }.get(classification, f"not_evaluable_{prefix}_ambiguous")


def evaluate_impedance_result(
    *,
    acquisition,
    layer_a: Mapping[str, Any] | None,
    firmware_identity: Mapping[str, Any] | None,
    current_connection_generation: int,
    method_id: str | None = None,
) -> dict[str, Any]:
    """Return Layer B without changing or repairing the numerical estimate.

    the method is the acquisition's own (``acquisition.method_id``
    default the current method) unless ``method_id`` is given. The rules are
    identical for both methods; only the identity they check against differs.
    """

    try:
        method = resolve_method_id(
            method_id if method_id is not None else getattr(acquisition, "method_id", METHOD_ID)
        )
    except UnknownImpedanceMethodError:
        method = None
    reasons: list[str] = []
    if method is None:
        reasons.append("not_evaluable_scaling")
    warnings: list[str] = []
    transaction_status = str(getattr(acquisition, "status", "not_evaluable"))
    if transaction_status == "cancelled":
        reasons.append("cancelled")
    if int(getattr(acquisition, "connection_generation", -1)) != int(current_connection_generation):
        reasons.append("connection_changed")
    snapshot = getattr(acquisition, "configuration_snapshot", None)
    if not isinstance(snapshot, Mapping) or snapshot.get("known") is not True:
        reasons.append("not_evaluable_configuration_unknown")

    active_problem = _response_status(getattr(acquisition, "active_response", None), "command")
    if active_problem:
        reasons.append(active_problem)
    restore_problem = _response_status(
        getattr(acquisition, "disable_restore_response", None), "restoration"
    )
    if restore_problem:
        if restore_problem.endswith("failed"):
            reasons.extend(("disable_failed", "restoration_failed"))
        else:
            reasons.append("restoration_failed")
    if str(getattr(acquisition, "restoration_status", "")) not in {"acknowledged", "restored"}:
        reasons.append("restoration_failed")
    if getattr(acquisition, "prior_stream_restored", False) is not True:
        reasons.append("restoration_failed")

    if layer_a is not None:
        if (
            method is None
            or layer_a.get("method_id") != method
            or method_record(method).get("method_id") != method
        ):
            reasons.append("not_evaluable_scaling")
        if layer_a.get("manual_gain_correction") is not None:
            reasons.append("not_evaluable_scaling")
        if layer_a.get("brainflow_output_units") != "gain-aware microvolts":
            reasons.append("not_evaluable_scaling")
        if int(layer_a.get("sample_rate_hz") or 0) != 125:
            reasons.append("not_evaluable_sample_rate")
        if (
            int(layer_a.get("active_sample_count") or 0) < 625
            or int(layer_a.get("bounded_active_sample_count") or 0) != 625
            # Legacy: the retained final-1-s tail (125 rows). Current method:
            # rows per 1-s estimator window (125) and exactly five windows.
            or int(layer_a.get("retained_sample_count") or 0) != 125
            # (the window count is REQUIRED for the current
            # method; a missing key is not evaluable.)
            or (
                method == METHOD_ID
                and int(layer_a.get("estimator_window_count") or 0) != 5
            )
        ):
            reasons.append("not_evaluable_sample_count")
        numeric_fields = (
            "population_std_uV",
            "preclamp_ohm",
            "compatibility_estimate_ohm",
            "raw_minimum_uV",
            "raw_maximum_uV",
            "raw_mean_uV",
            "raw_std_uV",
        )
        if any(
            isinstance(layer_a.get(name), bool)
            or not isinstance(layer_a.get(name), (int, float))
            or not math.isfinite(float(layer_a[name]))
            for name in numeric_fields
        ):
            reasons.append("not_evaluable_nonfinite")
        else:
            if abs(float(layer_a["raw_mean_uV"])) >= GAIN1_FULL_SCALE_UV:
                reasons.append("railed")
            if max(
                abs(float(layer_a["raw_minimum_uV"])),
                abs(float(layer_a["raw_maximum_uV"])),
            ) >= GAIN1_FULL_SCALE_UV:
                reasons.append("saturated")
            if float(layer_a["preclamp_ohm"]) <= 0:
                reasons.append("not_evaluable_signal_clamped_zero")

    # Transaction and numeric failures describe whether a measurement was
    # actually captured. Keep them ahead of the independent firmware-identity
    # authority gate so the UI cannot misreport a missing sample window as a
    # firmware problem.
    for transaction_reason in getattr(acquisition, "blocking_reasons", []) or []:
        token = str(transaction_reason)
        mapping = {
            "active_command_missing": "not_evaluable_command_missing",
            "active_command_ambiguous": "not_evaluable_command_ambiguous",
            "active_command_explicit_failure": "not_evaluable_command_failed",
            "not_evaluable_sample_count": "not_evaluable_sample_count",
            "disable_failed": "disable_failed",
            "restoration_failed": "restoration_failed",
            "cancelled": "cancelled",
        }
        if token in mapping:
            reasons.append(mapping[token])

    firmware = dict(firmware_identity or {})
    # Category-1 decision (see eeg/cyton_firmware.py) an automatic
    # UNKNOWN firmware identity is a recorded identity and does not block
    # evaluability. The reason survives only for a never-recorded identity.
    if firmware.get("status") not in {"established", "defaulted_unknown"} or not firmware.get("identity"):
        reasons.append("not_evaluable_firmware_identity")

    if layer_a is None and not reasons:
        reasons.append("not_evaluable_nonfinite")

    reasons = list(dict.fromkeys(reasons))
    status = reasons[0] if reasons else VALID_ESTIMATE
    if status not in REQUIRED_STATUSES:
        status = "not_evaluable_configuration_unknown"
        reasons.insert(0, status)
    evaluable = not reasons
    return {
        "evaluable": evaluable,
        "status": VALID_ESTIMATE if evaluable else status,
        "candidate_status": "candidate_valid_estimate" if evaluable else "candidate_non_evaluable",
        "blocking_reasons": reasons,
        "warnings": warnings,
        "transaction_identity": getattr(acquisition, "transaction_id", None),
        "method_identity": method if method is not None else METHOD_ID,
        "source_evidence_identities": {
            "openbci_gui_commit": method_record(method or METHOD_ID)["openbci_gui"]["commit"],
            "brainflow_commit": method_record(method or METHOD_ID)["brainflow"]["commit"],
        },
        "firmware_identity": firmware,
        "restoration_status": getattr(acquisition, "restoration_status", None),
        "prior_stream_restored": bool(getattr(acquisition, "prior_stream_restored", False)),
        "numeric_estimate_has_no_override_authority": True,
    }


__all__ = ["GAIN1_FULL_SCALE_UV", "REQUIRED_STATUSES", "VALID_ESTIMATE", "evaluate_impedance_result"]
