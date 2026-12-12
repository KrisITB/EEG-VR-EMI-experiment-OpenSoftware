"""Strict scan evidence and deterministic watermelon-phantom contact QC."""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timezone
from typing import Any, Mapping

from eeg.contracts.canonical_json import canonical_json_bytes, canonical_json_sha256
from eeg.cyton_impedance_estimator import METHOD_ID
from eeg.impedance_method_authority import (
    ImpedanceMethodAuthorityError,
    load_active_impedance_method_authority,
    validate_impedance_method_authority,
)
from eeg.impedance_schema_v2 import (
    ImpedanceEvidenceV2Error,
    SCAN_SCHEMA_VERSION_V2,
    build_scan_v2,
    validate_scan_v2,
)
from eeg.phantom_impedance_policy import (
    CANONICAL_UNIT,
    CHANNEL_POSITION_MAP,
    WATERMELON_INPUT,
    canonical_impedance_unit,
    validate_phantom_impedance_policy,
)


SCAN_SCHEMA_VERSION = "experiment1_phantom_impedance_scan.v1"
PAIR_SCHEMA_VERSION = "experiment1_phantom_impedance_qc.v1"
LEGACY_METHOD_ID = "experiment1.cyton_impedance_streaming_bias_excluded_28_35_full_window.v1"
LEGACY_DISPOSITION = "quarantined_legacy_not_evaluable"
LEGACY_WARNING = (
    "Legacy measurement — method was found invalid during source-parity review. "
    "This value cannot be used for Run eligibility."
)
EXPECTED_POSITIONS = tuple(CHANNEL_POSITION_MAP)
PROHIBITED_SCIENTIFIC_KEYS = {
    "fft", "psd", "spectrum", "spectra", "target_power", "effect_size",
    "p_value", "significance", "cluster", "fdr", "emi_pattern",
}
SCAN_FIELDS = {
    "schema_version", "scan_id", "run_identity", "attempt_identity", "purpose",
    "input_type", "phase", "timestamp", "board_identity", "firmware_identity",
    "daisy_identity", "montage", "active_input_side", "reference_configuration",
    "bias_configuration", "channel_positions", "units", "measurement_method",
    "source_evidence", "operator_confirmation", "inventory", "seal",
}


#: Policy lifecycle states a scan may be judged under. A rejected or
#: superseded policy is not evaluable. Shared with
#: ``eeg.operational_qc.contact_record.evaluate_contact_record`` so both judge
#: under the same rule.
EVALUABLE_POLICY_STATES = frozenset({"candidate", "approved"})
REFUSED_POLICY_MESSAGE = "Rejected or superseded phantom policy is not evaluable"


class PhantomImpedanceScanError(ValueError):
    pass


def is_evaluable_estimate_kohm(estimate: Any) -> bool:
    """A compatibility estimate counts as a measurement only when it is a
    finite number greater than zero. Zero, negative, NaN, infinite,
    boolean or missing values are not evaluable. Shared with
    ``eeg.operational_qc.contact_record.evaluate_contact_record``."""

    return (
        isinstance(estimate, (int, float)) and not isinstance(estimate, bool)
        and math.isfinite(float(estimate)) and float(estimate) > 0
    )


def build_phantom_impedance_scan_from_summary(
    summary: Mapping[str, Any],
    *,
    phase: str,
    run_identity: str,
    attempt_identity: str,
    purpose: str,
    board_identity: str,
    firmware_identity: str,
    operator_identity: str,
) -> dict[str, Any]:
    """Create the authoritative structured record from direct programmatic values."""

    channels = summary.get("channels") if isinstance(summary, Mapping) else None
    if not isinstance(channels, Mapping):
        raise PhantomImpedanceScanError("Direct phantom measurement has no channel values")
    measurements = []
    for channel, position in CHANNEL_POSITION_MAP.items():
        measured = channels.get(channel)
        if not isinstance(measured, Mapping):
            raise PhantomImpedanceScanError("Direct phantom measurement is missing a channel")
        record = measured.get("measurement_record")
        if not isinstance(record, Mapping):
            raise PhantomImpedanceScanError(
                "A v2 phantom scan requires the sealed per-channel transaction records"
            )
        measurements.append(record)
    try:
        return build_scan_v2(
            measurements,
            run_identity=run_identity,
            attempt_identity=attempt_identity,
            purpose=purpose,
            phase=phase,
            method_status=str(summary.get("method_status") or "candidate"),
        )
    except ImpedanceEvidenceV2Error as exc:
        raise PhantomImpedanceScanError(str(exc)) from exc


def legacy_impedance_disposition(scan: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Project the fixed quarantine disposition without rewriting historical bytes."""

    if not isinstance(scan, Mapping) or scan.get("schema_version") != SCAN_SCHEMA_VERSION:
        return None
    return {
        "method_id": LEGACY_METHOD_ID,
        "status": LEGACY_DISPOSITION,
        "evaluable": False,
        "production_eligible": False,
        "warning": LEGACY_WARNING,
        "historical_bytes_preserved": True,
    }


def _method_authority(
    authority: Mapping[str, Any] | None,
    *,
    require_approved: bool,
    investigator_approval: Mapping[str, Any] | None,
    allow_test_only: bool,
    isolated_test: bool,
) -> dict[str, Any]:
    candidate = authority
    if candidate is None:
        candidate = load_active_impedance_method_authority()
    validated = validate_impedance_method_authority(
        candidate,
        require_approved=False,
        allow_test_only=allow_test_only,
        isolated_test=isolated_test,
    )
    approved_for_study = bool(
        isinstance(investigator_approval, Mapping)
        and investigator_approval.get("kind") == "impedance_method"
        and investigator_approval.get("current") is True
        and investigator_approval.get("method_id") == validated["method_id"]
        and investigator_approval.get("candidate_digest") == validated["digest"]
        and investigator_approval.get("approval_id")
    )
    if require_approved and validated["status"] != "approved" and not approved_for_study:
        raise ImpedanceMethodAuthorityError(
            "Approved impedance measurement method is absent"
        )
    return validated


def convert_impedance_to_kohm(value: Any, unit: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PhantomImpedanceScanError("Impedance value must be numeric")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise PhantomImpedanceScanError("Impedance values must be finite and greater than zero")
    token = str(unit or "").strip().lower().replace(" ", "")
    if token in {"kohm", "kω", "kΩ", "kiloohm", "kiloohms"}:
        return number
    if token in {"ohm", "ohms", "ω", "Ω"}:
        return number / 1000.0
    raise PhantomImpedanceScanError("Unsupported impedance unit")


def _timestamp(value: Any, field: str) -> None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise PhantomImpedanceScanError(f"{field} is invalid") from exc
    if parsed.tzinfo is None:
        raise PhantomImpedanceScanError(f"{field} must include a timezone")


def _walk_keys(value: Any):
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key).strip().lower()
            yield from _walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_keys(item)


def validate_phantom_impedance_scan(
    scan: Mapping[str, Any] | None,
    *,
    expected_run_identity: str | None = None,
    expected_attempt_identity: str | None = None,
    expected_phase: str | None = None,
) -> dict[str, Any]:
    if not isinstance(scan, Mapping) or set(scan) != SCAN_FIELDS:
        raise PhantomImpedanceScanError("Phantom impedance scan schema is incomplete")
    value = dict(scan)
    if value["schema_version"] != SCAN_SCHEMA_VERSION:
        raise PhantomImpedanceScanError("Unsupported phantom impedance scan schema")
    for key in (
        "scan_id", "run_identity", "attempt_identity", "purpose", "timestamp",
        "board_identity", "firmware_identity", "daisy_identity", "montage",
        "reference_configuration", "bias_configuration", "measurement_method",
    ):
        if not isinstance(value[key], str) or not value[key].strip():
            raise PhantomImpedanceScanError(f"Phantom scan {key} is missing")
    if value["purpose"] not in {"TECHNICAL_VALIDATION", "MAIN_EXPERIMENT"}:
        raise PhantomImpedanceScanError("Phantom scan purpose is invalid")
    if value["input_type"] != WATERMELON_INPUT:
        raise PhantomImpedanceScanError("Phantom scan input type is invalid")
    if value["phase"] not in {"preflight", "postflight"}:
        raise PhantomImpedanceScanError("Phantom scan phase is invalid")
    if expected_phase and value["phase"] != expected_phase:
        raise PhantomImpedanceScanError("Phantom scan phase does not match its evidence slot")
    if expected_run_identity and value["run_identity"] != expected_run_identity:
        raise PhantomImpedanceScanError("Phantom scan is bound to the wrong Run")
    if expected_attempt_identity and value["attempt_identity"] != expected_attempt_identity:
        raise PhantomImpedanceScanError("Phantom scan is bound to the wrong attempt")
    _timestamp(value["timestamp"], "Phantom scan timestamp")
    if value["montage"] != "experiment1_10_20_16_position.v1":
        raise PhantomImpedanceScanError("Phantom scan montage mismatch")
    if value["active_input_side"] != "N":
        raise PhantomImpedanceScanError("Phantom scan active input side must resolve to N")
    unit = canonical_impedance_unit(value["units"])
    rows = value["channel_positions"]
    if not isinstance(rows, list) or len(rows) != 16:
        raise PhantomImpedanceScanError("Phantom scan must contain exactly 16 channel positions")
    positions: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {
            "channel", "position", "value", "unit", "railed", "saturated"
        }:
            raise PhantomImpedanceScanError("Phantom channel row is malformed")
        channel = str(row["channel"])
        if channel in positions:
            raise PhantomImpedanceScanError("Phantom scan contains a duplicate channel position")
        if channel not in CHANNEL_POSITION_MAP or row["position"] != CHANNEL_POSITION_MAP[channel]:
            raise PhantomImpedanceScanError("Phantom scan contains an unknown or mismatched position")
        if canonical_impedance_unit(row["unit"]) != unit:
            raise PhantomImpedanceScanError("Phantom scan contains mixed units")
        numeric = convert_impedance_to_kohm(row["value"], row["unit"])
        if not isinstance(row["railed"], bool) or not isinstance(row["saturated"], bool):
            raise PhantomImpedanceScanError("Phantom rail and saturation flags must be explicit")
        positions[channel] = {**row, "value_kohm": numeric}
    if tuple(sorted(positions)) != EXPECTED_POSITIONS:
        raise PhantomImpedanceScanError("Phantom scan is missing a frozen channel position")
    sources = value["source_evidence"]
    if not isinstance(sources, list) or not sources:
        raise PhantomImpedanceScanError("Required phantom source evidence is absent")
    for source in sources:
        if not isinstance(source, dict) or set(source) != {"reference", "byte_size", "sha256", "verified"}:
            raise PhantomImpedanceScanError("Phantom source evidence is malformed")
        if (
            not isinstance(source["reference"], str) or not source["reference"].strip()
            or not isinstance(source["byte_size"], int) or source["byte_size"] <= 0
            or not isinstance(source["sha256"], str) or not source["sha256"].startswith("sha256:")
            or len(source["sha256"]) != 71 or source["verified"] is not True
        ):
            raise PhantomImpedanceScanError("Phantom source evidence is absent or corrupt")
    confirmation = value["operator_confirmation"]
    if not isinstance(confirmation, dict) or set(confirmation) != {
        "operator_identity", "structured_values_confirmed", "normal_settings_restored"
    }:
        raise PhantomImpedanceScanError("Phantom operator confirmation is malformed")
    if (
        not isinstance(confirmation["operator_identity"], str)
        or not confirmation["operator_identity"].strip()
        or confirmation["structured_values_confirmed"] is not True
        or confirmation["normal_settings_restored"] is not True
    ):
        raise PhantomImpedanceScanError("Normal channel settings restoration is unconfirmed")
    if not isinstance(value["inventory"], dict) or value["inventory"].get("verified") is not True:
        raise PhantomImpedanceScanError("Phantom scan inventory is absent or unverified")
    if PROHIBITED_SCIENTIFIC_KEYS & set(_walk_keys(value)):
        raise PhantomImpedanceScanError("Scientific outputs are prohibited from phantom operational QC")
    seal = value["seal"]
    if not isinstance(seal, dict) or set(seal) != {"algorithm", "digest", "sealed_at"}:
        raise PhantomImpedanceScanError("Phantom scan seal is malformed")
    if seal["algorithm"] != "sha256":
        raise PhantomImpedanceScanError("Phantom scan seal algorithm is invalid")
    _timestamp(seal["sealed_at"], "Phantom scan seal timestamp")
    unsigned = {key: item for key, item in value.items() if key != "seal"}
    if seal["digest"] != canonical_json_sha256(unsigned):
        raise PhantomImpedanceScanError("Phantom scan evidence seal is corrupt")
    value["channel_positions_by_channel"] = positions
    return value


def evaluate_phantom_impedance_scan(
    scan: Mapping[str, Any],
    policy: Mapping[str, Any],
    *,
    allow_test_only: bool = False,
    isolated_test: bool = False,
    method_authority: Mapping[str, Any] | None = None,
    method_approval: Mapping[str, Any] | None = None,
    approved_thresholds: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    authority = validate_phantom_impedance_policy(
        policy, allow_test_only=allow_test_only, isolated_test=isolated_test
    )
    if authority["status"] not in EVALUABLE_POLICY_STATES:
        raise PhantomImpedanceScanError(REFUSED_POLICY_MESSAGE)
    legacy = legacy_impedance_disposition(scan)
    if legacy is not None:
        return {
            "phase": scan.get("phase"), "channel_count": 16, "minimum_kohm": None,
            "median_kohm": None, "maximum_kohm": None,
            "maximum_to_median_ratio": None, "failing_channels": [],
            "railed_channels": [], "saturated_channels": [],
            "warnings": [LEGACY_WARNING], "hard_failure_reasons": [LEGACY_WARNING],
            "passed": False, "evaluable": False, "status": LEGACY_DISPOSITION,
            "legacy_disposition": legacy,
        }
    try:
        validated = validate_scan_v2(scan)
        method = _method_authority(
            method_authority,
            require_approved=validated["purpose"] == "MAIN_EXPERIMENT",
            investigator_approval=method_approval,
            allow_test_only=allow_test_only,
            isolated_test=isolated_test,
        )
    except (ImpedanceEvidenceV2Error, ImpedanceMethodAuthorityError) as exc:
        raise PhantomImpedanceScanError(str(exc)) from exc
    if (
        validated["method_identity"] != method["method_id"]
        or validated["method_status"] != method["status"]
        or authority["measurement_method"] != method["method_id"]
    ):
        raise PhantomImpedanceScanError("Phantom scan, contact policy, and measurement method do not match")
    rows = {f"CH{int(row['openbci_channel']):02d}": row for row in validated["channel_transactions"]}
    non_evaluable = []
    values = []
    for channel in EXPECTED_POSITIONS:
        row = rows[channel]
        estimate = (row.get("layer_a") or {}).get("compatibility_estimate_kohm")
        if row["layer_b"]["evaluable"] is not True or not is_evaluable_estimate_kohm(estimate):
            non_evaluable.append(channel)
        else:
            values.append(float(estimate))
    if non_evaluable or len(values) != 16:
        return {
            "phase": validated["phase"], "channel_count": 16, "minimum_kohm": None,
            "median_kohm": None, "maximum_kohm": None, "maximum_to_median_ratio": None,
            "failing_channels": [], "railed_channels": [], "saturated_channels": [],
            "non_evaluable_channels": non_evaluable,
            "warnings": [], "hard_failure_reasons": ["All 16 impedance channels must be evaluable"],
            "passed": False, "evaluable": False, "status": "not_evaluable",
            "method": {"method_id": method["method_id"], "status": method["status"], "digest": method["digest"]},
        }
    median = float(statistics.median(values))
    maximum = max(values)
    minimum = min(values)
    ratio = maximum / median
    thresholds = dict(approved_thresholds or {})
    absolute_limit = float(
        thresholds.get("preflight_absolute_max", authority["preflight_absolute_max"])
        if validated["phase"] == "preflight"
        else thresholds.get("postflight_absolute_max", authority["postflight_absolute_max"])
    )
    ratio_limit = float(
        thresholds.get(
            "within_scan_max_to_median_ratio",
            authority["within_scan_max_to_median_ratio"],
        )
    )
    if not math.isfinite(absolute_limit) or absolute_limit <= 0:
        raise PhantomImpedanceScanError("Approved phantom absolute limit is invalid")
    if not math.isfinite(ratio_limit) or ratio_limit <= 0:
        raise PhantomImpedanceScanError("Approved phantom median-ratio limit is invalid")
    failing = [ch for ch in EXPECTED_POSITIONS if float(rows[ch]["layer_a"]["compatibility_estimate_kohm"]) > absolute_limit]
    rails = [ch for ch in EXPECTED_POSITIONS if rows[ch]["rail_saturation_result"]["railed"]]
    saturation = [ch for ch in EXPECTED_POSITIONS if rows[ch]["rail_saturation_result"]["saturated"]]
    reasons = []
    if failing:
        reasons.append(f"One or more channels exceed {absolute_limit:g} kOhm")
    if ratio > ratio_limit:
        reasons.append(
            f"Maximum impedance exceeds {ratio_limit:g} times the 16-channel median"
        )
    if rails:
        reasons.append("Railing was retained")
    if saturation:
        reasons.append("Saturation was retained")
    return {
        "phase": validated["phase"], "channel_count": 16, "minimum_kohm": minimum,
        "median_kohm": median, "maximum_kohm": maximum,
        "maximum_to_median_ratio": ratio, "failing_channels": failing,
        "railed_channels": rails, "saturated_channels": saturation,
        "warnings": [], "hard_failure_reasons": reasons, "passed": not reasons,
        "evaluable": True, "status": "passed" if not reasons else "failed",
        "method": {"method_id": method["method_id"], "status": method["status"], "digest": method["digest"]},
    }


def evaluate_phantom_impedance_pair(
    preflight: Mapping[str, Any],
    postflight: Mapping[str, Any],
    policy: Mapping[str, Any],
    *,
    expected_run_identity: str | None = None,
    expected_attempt_identity: str | None = None,
    allow_test_only: bool = False,
    isolated_test: bool = False,
    method_authority: Mapping[str, Any] | None = None,
    method_approval: Mapping[str, Any] | None = None,
    approved_thresholds: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    authority = validate_phantom_impedance_policy(
        policy, allow_test_only=allow_test_only, isolated_test=isolated_test
    )
    pre_legacy = legacy_impedance_disposition(preflight)
    post_legacy = legacy_impedance_disposition(postflight)
    if pre_legacy is not None or post_legacy is not None:
        return {
            "schema_version": PAIR_SCHEMA_VERSION, "policy": {
                "policy_id": authority["policy_id"], "status": authority["status"], "digest": authority["digest"]
            }, "run_identity": (preflight or {}).get("run_identity"),
            "attempt_identity": (preflight or {}).get("attempt_identity"), "input_type": WATERMELON_INPUT,
            "preflight": evaluate_phantom_impedance_scan(
                preflight, authority, approved_thresholds=approved_thresholds
            ),
            "postflight": evaluate_phantom_impedance_scan(
                postflight, authority, approved_thresholds=approved_thresholds
            ),
            "postflight_to_preflight_ratios": {}, "deteriorated_channels": [],
            "hard_failure_reasons": [LEGACY_WARNING], "status": LEGACY_DISPOSITION,
            "passed": False, "scientific_outputs_consulted": False,
            "whole_run_disposition": "preserve_evidence_keep_slot_retry_new_attempt",
            "channels_removed": [], "legacy_disposition": pre_legacy or post_legacy,
        }
    try:
        pre = validate_scan_v2(preflight)
        post = validate_scan_v2(postflight)
    except ImpedanceEvidenceV2Error as exc:
        raise PhantomImpedanceScanError(str(exc)) from exc
    for value, expected_phase in ((pre, "preflight"), (post, "postflight")):
        if value["phase"] != expected_phase:
            raise PhantomImpedanceScanError("Phantom scan phase does not match its evidence slot")
        if expected_run_identity and value["run_identity"] != expected_run_identity:
            raise PhantomImpedanceScanError("Phantom scan is bound to the wrong Run")
        if expected_attempt_identity and value["attempt_identity"] != expected_attempt_identity:
            raise PhantomImpedanceScanError("Phantom scan is bound to the wrong attempt")
    pair_reasons = []
    for field in (
        "run_identity", "attempt_identity", "purpose", "method_identity",
    ):
        if pre[field] != post[field]:
            pair_reasons.append(f"Preflight and postflight {field} do not match")
    pre_result = evaluate_phantom_impedance_scan(
        preflight, authority, allow_test_only=allow_test_only, isolated_test=isolated_test,
        method_authority=method_authority, method_approval=method_approval,
        approved_thresholds=approved_thresholds,
    )
    post_result = evaluate_phantom_impedance_scan(
        postflight, authority, allow_test_only=allow_test_only, isolated_test=isolated_test,
        method_authority=method_authority, method_approval=method_approval,
        approved_thresholds=approved_thresholds,
    )
    ratios = {}
    deteriorated = []
    limit = float(
        (approved_thresholds or {}).get(
            "postflight_to_preflight_max_ratio",
            authority["postflight_to_preflight_max_ratio"],
        )
    )
    if not math.isfinite(limit) or limit <= 0:
        raise PhantomImpedanceScanError("Approved phantom postflight ratio limit is invalid")
    if pre_result.get("evaluable") is True and post_result.get("evaluable") is True:
        pre_rows = {int(row["openbci_channel"]): row for row in pre["channel_transactions"]}
        post_rows = {int(row["openbci_channel"]): row for row in post["channel_transactions"]}
        for channel in EXPECTED_POSITIONS:
            index = int(channel[2:])
            ratio = (
                float(post_rows[index]["layer_a"]["compatibility_estimate_kohm"])
                / float(pre_rows[index]["layer_a"]["compatibility_estimate_kohm"])
            )
            ratios[channel] = ratio
            if ratio > limit:
                deteriorated.append(channel)
    if deteriorated:
        pair_reasons.append(
            f"One or more channels exceed the approved {limit:g} postflight/preflight ratio"
        )
    reasons = [*pre_result["hard_failure_reasons"], *post_result["hard_failure_reasons"], *pair_reasons]
    passed = not reasons
    status = (
        "candidate_pass" if passed and authority["status"] == "candidate"
        else "candidate_fail" if authority["status"] == "candidate"
        else "pass" if passed else "fail"
    )
    return {
        "schema_version": PAIR_SCHEMA_VERSION,
        "policy": {
            "policy_id": authority["policy_id"], "status": authority["status"],
            "digest": authority["digest"],
            "applied_thresholds": dict(approved_thresholds or {}),
        },
        "run_identity": pre["run_identity"], "attempt_identity": pre["attempt_identity"],
        "input_type": WATERMELON_INPUT, "preflight": pre_result, "postflight": post_result,
        "postflight_to_preflight_ratios": ratios, "deteriorated_channels": deteriorated,
        "hard_failure_reasons": list(dict.fromkeys(reasons)), "status": status,
        "passed": passed, "scientific_outputs_consulted": False,
        "whole_run_disposition": (
            "preserve_evidence_keep_slot_retry_new_attempt" if not passed else "eligible_for_remaining_operational_qc"
        ),
        "channels_removed": [],
        "method": pre_result.get("method"),
    }


__all__ = [
    "EVALUABLE_POLICY_STATES", "REFUSED_POLICY_MESSAGE", "is_evaluable_estimate_kohm",
    "LEGACY_DISPOSITION", "LEGACY_METHOD_ID", "LEGACY_WARNING", "PAIR_SCHEMA_VERSION", "SCAN_SCHEMA_VERSION", "PhantomImpedanceScanError",
    "build_phantom_impedance_scan_from_summary", "convert_impedance_to_kohm", "evaluate_phantom_impedance_pair",
    "evaluate_phantom_impedance_scan", "legacy_impedance_disposition", "validate_phantom_impedance_scan",
]
