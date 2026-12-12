"""Versioned sealed impedance measurement and 16-channel scan records."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Mapping

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.cyton_impedance_estimator import (
    BRAINFLOW_COMMIT,
    BRAINFLOW_VERSION,
    METHOD_ID,
    MEASUREMENT_SCHEMA_VERSION,
    method_record,
)
from eeg.cyton_impedance_transaction import (
    RESPONSE_ACKNOWLEDGED,
    RESPONSE_AMBIGUOUS,
    RESPONSE_EXPLICIT_FAILURE,
    RESPONSE_MISSING,
    REQUIRED_ACTIVE_ROWS,
    REQUIRED_ESTIMATOR_ROWS,
)
from eeg.cyton_settings import CYTON_DAISY_SELECTORS
from eeg.impedance_methods import (
    ACTIVE_SETTINGS_FIELDS_BY_METHOD,
    KNOWN_METHOD_IDS,
    resolve_method_id,
)
from eeg.impedance_evaluability import REQUIRED_STATUSES, VALID_ESTIMATE
from eeg.phantom_impedance_policy import CHANNEL_POSITION_MAP


SCAN_SCHEMA_VERSION_V2 = "experiment1_phantom_impedance_scan.v2"
MEASUREMENT_FIELDS = {
    "schema_version", "transaction_identity", "channel_position", "openbci_channel",
    "selector", "tested_side", "method_identity", "firmware_identity", "board_identity",
    "brainflow_identity", "configuration_snapshot", "active_command",
    "command_response_classification", "active_sample_inventory", "raw_window_reference",
    "layer_a", "layer_b", "disable_result", "restoration_result",
    "prior_stream_restoration", "rail_saturation_result", "timestamp", "inventory", "seal",
}
SCAN_FIELDS_V2 = {
    "schema_version", "scan_id", "run_identity", "attempt_identity", "purpose", "input_type",
    "phase", "timestamp", "method_identity", "method_status", "channel_transactions",
    "all_channels_evaluable", "source_evidence", "inventory", "seal",
}


class ImpedanceEvidenceV2Error(ValueError):
    pass


RESPONSE_STATUSES = {
    RESPONSE_ACKNOWLEDGED,
    RESPONSE_AMBIGUOUS,
    RESPONSE_EXPLICIT_FAILURE,
    RESPONSE_MISSING,
}


def _nonempty(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ImpedanceEvidenceV2Error(f"{label} must be a non-empty string")
    return value


def _finite_numbers(value: Any, label: str) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ImpedanceEvidenceV2Error(f"{label} contains a non-finite number")
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _finite_numbers(item, f"{label}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _finite_numbers(item, f"{label}[{index}]")


def _response(value: Any, label: str, *, optional: bool = False) -> None:
    if value is None and optional:
        return
    if not isinstance(value, Mapping) or value.get("classification") not in RESPONSE_STATUSES:
        raise ImpedanceEvidenceV2Error(f"{label} classification is invalid")
    response_text = value.get("response")
    if response_text is not None and (
        not isinstance(response_text, str) or len(response_text) > 4096
    ):
        raise ImpedanceEvidenceV2Error(f"{label} response text is invalid")


def _portable_reference(raw: Any) -> None:
    if raw is None:
        return
    if not isinstance(raw, Mapping):
        raise ImpedanceEvidenceV2Error("Raw-window reference is invalid")
    reference = raw.get("reference")
    if reference is None:
        return
    text = _nonempty(reference, "Raw-window reference").replace("\\", "/")
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts or ":" in text:
        raise ImpedanceEvidenceV2Error("Raw-window reference must be portable and relative")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sealed(record: dict[str, Any], timestamp: str) -> dict[str, Any]:
    record["seal"] = {
        "algorithm": "sha256",
        "digest": canonical_json_sha256({key: value for key, value in record.items() if key != "seal"}),
        "sealed_at": timestamp,
    }
    return record


def build_measurement_v2(channel_result: Mapping[str, Any], *, board_manager) -> dict[str, Any]:
    transaction = dict(channel_result.get("transaction") or {})
    layer_a = channel_result.get("layer_a")
    layer_b = dict(channel_result.get("layer_b") or {})
    raw = channel_result.get("raw_evidence")
    channel = int(transaction.get("channel") or 0)
    channel_name = f"CH{channel:02d}"
    if channel_name not in CHANNEL_POSITION_MAP:
        raise ImpedanceEvidenceV2Error("Impedance measurement channel is invalid")
    timestamp = _now()
    record = {
        "schema_version": MEASUREMENT_SCHEMA_VERSION,
        "transaction_identity": transaction.get("transaction_id"),
        "channel_position": CHANNEL_POSITION_MAP[channel_name],
        "openbci_channel": channel,
        "selector": transaction.get("selector"),
        "tested_side": "N",
        "method_identity": method_record(
            resolve_method_id(channel_result.get("method_id") or METHOD_ID)
        ),
        "firmware_identity": dict(getattr(board_manager, "firmware_identity", {}) or {}),
        "board_identity": {
            "board_id": int(board_manager.board_id),
            "connection_generation": int(getattr(board_manager, "connection_generation", 0)),
            "connection_identity": getattr(board_manager, "connection_identity", None),
        },
        "brainflow_identity": {"version": BRAINFLOW_VERSION, "commit": BRAINFLOW_COMMIT},
        "configuration_snapshot": transaction.get("configuration_snapshot"),
        "active_command": transaction.get("active_command"),
        "command_response_classification": transaction.get("active_response"),
        "active_sample_inventory": {
            "observed": int(transaction.get("active_sample_count") or 0),
            "required_minimum": 625,
            "bounded_window": 625,
            "estimator_tail": 125,
        },
        "raw_window_reference": raw,
        "layer_a": layer_a,
        "layer_b": layer_b,
        "disable_result": transaction.get("disable_restore_response"),
        "restoration_result": {
            "status": transaction.get("restoration_status"),
            "command": transaction.get("disable_restore_command"),
        },
        "prior_stream_restoration": {
            "prior_intent": bool(transaction.get("prior_stream_intent")),
            "restored": bool(transaction.get("prior_stream_restored")),
            "stream_restore": transaction.get("stream_restore"),
        },
        "rail_saturation_result": {
            "railed": "railed" in set(layer_b.get("blocking_reasons") or []),
            "saturated": "saturated" in set(layer_b.get("blocking_reasons") or []),
        },
        "timestamp": timestamp,
        "inventory": {
            "verified": True,
            "entries": [
                "transaction", "configuration_snapshot", "active_response", "raw_window",
                "layer_a", "layer_b", "disable_restore", "stream_restoration",
            ],
            "scientific_analysis_eligible": False,
        },
        "seal": {},
    }
    return validate_measurement_v2(_sealed(record, timestamp))


def validate_measurement_v2(record: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(record, Mapping) or set(record) != MEASUREMENT_FIELDS:
        raise ImpedanceEvidenceV2Error("Impedance measurement v2 schema is incomplete")
    value = dict(record)
    if value["schema_version"] != MEASUREMENT_SCHEMA_VERSION:
        raise ImpedanceEvidenceV2Error("Unsupported impedance measurement schema")
    _nonempty(value["transaction_identity"], "Transaction identity")
    channel = int(value["openbci_channel"])
    name = f"CH{channel:02d}"
    if name not in CHANNEL_POSITION_MAP or value["channel_position"] != CHANNEL_POSITION_MAP[name]:
        raise ImpedanceEvidenceV2Error("Impedance measurement channel position mismatch")
    if value["selector"] != CYTON_DAISY_SELECTORS[channel - 1]:
        raise ImpedanceEvidenceV2Error("Impedance measurement channel selector mismatch")
    if value["tested_side"] != "N":
        raise ImpedanceEvidenceV2Error("Experiment 1 impedance measurement must use N side")
    # a record names its method (current id = new method; legacy_ id =
    # legacy method) and must carry exactly that method's record. A pre-
    # record (current id, legacy content) therefore fails here by name.
    record_method = (
        value["method_identity"].get("method_id")
        if isinstance(value["method_identity"], Mapping)
        else None
    )
    if (
        record_method not in KNOWN_METHOD_IDS
        or dict(value["method_identity"]) != method_record(record_method)
    ):
        raise ImpedanceEvidenceV2Error(
            "Impedance method identity mismatch (a record made with the superseded "
            "zero-state filter start (before D-129) or another method record is refused)"
        )
    board = value["board_identity"]
    if (
        not isinstance(board, Mapping)
        or board.get("board_id") != 2
        or not isinstance(board.get("connection_generation"), int)
        or board.get("connection_generation") <= 0
    ):
        raise ImpedanceEvidenceV2Error("Cyton+Daisy board identity is invalid")
    if value["brainflow_identity"] != {
        "version": BRAINFLOW_VERSION,
        "commit": BRAINFLOW_COMMIT,
    }:
        raise ImpedanceEvidenceV2Error("BrainFlow identity mismatch")
    firmware = value["firmware_identity"]
    if not isinstance(firmware, Mapping) or firmware.get("status") not in {
        "not_established",
        "established",
        "defaulted_unknown",
        "operator_recorded",  # read-only: saved evidence
    }:
        raise ImpedanceEvidenceV2Error("Firmware identity status is invalid")
    snapshot = value["configuration_snapshot"]
    if not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("known"), bool):
        raise ImpedanceEvidenceV2Error("Configuration snapshot is invalid")
    active_command = _nonempty(value["active_command"], "Active command")
    fields = ACTIVE_SETTINGS_FIELDS_BY_METHOD[record_method]
    expected_suffix = f"x{value['selector']}{fields}Xz{value['selector']}01Z"
    if active_command != expected_suffix:
        raise ImpedanceEvidenceV2Error("Active command does not match the pinned N-side method")
    _response(value["command_response_classification"], "Active command", optional=True)
    _response(value["disable_result"], "Disable/restore", optional=True)
    sample_inventory = value["active_sample_inventory"]
    if not isinstance(sample_inventory, Mapping) or sample_inventory.get("required_minimum") != REQUIRED_ACTIVE_ROWS or sample_inventory.get("bounded_window") != REQUIRED_ACTIVE_ROWS or sample_inventory.get("estimator_tail") != REQUIRED_ESTIMATOR_ROWS:
        raise ImpedanceEvidenceV2Error("Active sample inventory is invalid")
    _portable_reference(value["raw_window_reference"])
    if not isinstance(value["layer_b"], Mapping) or not isinstance(value["layer_b"].get("evaluable"), bool):
        raise ImpedanceEvidenceV2Error("Impedance evaluability is missing")
    layer_b = value["layer_b"]
    if layer_b.get("status") not in REQUIRED_STATUSES:
        raise ImpedanceEvidenceV2Error("Impedance evaluability status is invalid")
    if (
        layer_b.get("transaction_identity") != value["transaction_identity"]
        or layer_b.get("method_identity") != record_method
    ):
        raise ImpedanceEvidenceV2Error("Layer B authority identity is inconsistent")
    reasons = layer_b.get("blocking_reasons")
    if not isinstance(reasons, list) or any(reason not in REQUIRED_STATUSES for reason in reasons):
        raise ImpedanceEvidenceV2Error("Impedance evaluability reasons are invalid")
    if (layer_b["evaluable"] is True) != (
        layer_b.get("status") == VALID_ESTIMATE and reasons == []
    ):
        raise ImpedanceEvidenceV2Error("Impedance evaluability projection is inconsistent")
    if layer_b["evaluable"] is True and (
        firmware.get("status") not in {"established", "defaulted_unknown", "operator_recorded"}
        or not isinstance(firmware.get("identity"), str)
        or not firmware.get("identity").strip()
    ):
        raise ImpedanceEvidenceV2Error("Evaluable measurement lacks firmware identity")
    if value["layer_a"] is not None:
        if not isinstance(value["layer_a"], Mapping) or value["layer_a"].get("method_id") != record_method:
            raise ImpedanceEvidenceV2Error("Layer A impedance estimate is invalid")
        _finite_numbers(value["layer_a"], "Layer A")
    _finite_numbers(value, "Impedance measurement")
    if (
        not isinstance(value["inventory"], Mapping)
        or value["inventory"].get("verified") is not True
        or value["inventory"].get("scientific_analysis_eligible") is not False
    ):
        raise ImpedanceEvidenceV2Error("Impedance measurement inventory is unverified")
    seal = value["seal"]
    if not isinstance(seal, Mapping) or seal.get("algorithm") != "sha256":
        raise ImpedanceEvidenceV2Error("Impedance measurement seal is malformed")
    if seal.get("digest") != canonical_json_sha256({key: item for key, item in value.items() if key != "seal"}):
        raise ImpedanceEvidenceV2Error("Impedance measurement seal is corrupt")
    return value


def build_scan_v2(
    measurements: list[Mapping[str, Any]],
    *,
    run_identity: str,
    attempt_identity: str,
    purpose: str,
    phase: str,
    method_status: str = "candidate",
) -> dict[str, Any]:
    rows = [validate_measurement_v2(item) for item in measurements]
    if len(rows) != 16 or sorted(int(row["openbci_channel"]) for row in rows) != list(range(1, 17)):
        raise ImpedanceEvidenceV2Error("A v2 scan requires exactly CH1 through CH16")
    methods = {row["method_identity"]["method_id"] for row in rows}
    if len(methods) != 1:
        raise ImpedanceEvidenceV2Error("A v2 scan must use one impedance method")
    (scan_method,) = methods
    timestamp = _now()
    all_evaluable = all(row["layer_b"]["evaluable"] is True for row in rows)
    record = {
        "schema_version": SCAN_SCHEMA_VERSION_V2,
        "scan_id": canonical_json_sha256({
            "transactions": [row["transaction_identity"] for row in rows],
            "run_identity": run_identity,
            "attempt_identity": attempt_identity,
            "phase": phase,
        }),
        "run_identity": str(run_identity),
        "attempt_identity": str(attempt_identity),
        "purpose": str(purpose).upper(),
        "input_type": "watermelon_phantom",
        "phase": str(phase),
        "timestamp": timestamp,
        "method_identity": scan_method,
        "method_status": str(method_status),
        "channel_transactions": rows,
        "all_channels_evaluable": all_evaluable,
        "source_evidence": [row["raw_window_reference"] for row in rows],
        "inventory": {
            "verified": True,
            "channel_count": 16,
            "channels": [f"CH{index:02d}" for index in range(1, 17)],
            "scientific_analysis_eligible": False,
        },
        "seal": {},
    }
    return validate_scan_v2(_sealed(record, timestamp))


def validate_scan_v2(record: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(record, Mapping) or set(record) != SCAN_FIELDS_V2:
        raise ImpedanceEvidenceV2Error("Phantom impedance scan v2 schema is incomplete")
    value = dict(record)
    if value["schema_version"] != SCAN_SCHEMA_VERSION_V2:
        raise ImpedanceEvidenceV2Error("Unsupported phantom impedance scan schema")
    if value["purpose"] not in {"TECHNICAL_VALIDATION", "MAIN_EXPERIMENT"}:
        raise ImpedanceEvidenceV2Error("Phantom impedance scan v2 purpose is invalid")
    if value["input_type"] != "watermelon_phantom":
        raise ImpedanceEvidenceV2Error("Phantom impedance scan v2 input type is invalid")
    if value["phase"] not in {"preflight", "postflight"}:
        raise ImpedanceEvidenceV2Error("Phantom impedance scan v2 phase is invalid")
    if value["method_identity"] not in KNOWN_METHOD_IDS or value["method_status"] not in {
        "candidate", "approved", "rejected", "superseded"
    }:
        raise ImpedanceEvidenceV2Error("Phantom impedance scan v2 method authority is invalid")
    rows = value["channel_transactions"]
    if not isinstance(rows, list) or len(rows) != 16:
        raise ImpedanceEvidenceV2Error("Phantom impedance scan v2 requires 16 transactions")
    validated = [validate_measurement_v2(item) for item in rows]
    if sorted(int(item["openbci_channel"]) for item in validated) != list(range(1, 17)):
        raise ImpedanceEvidenceV2Error("Phantom impedance scan v2 channel inventory is invalid")
    if any(item["method_identity"].get("method_id") != value["method_identity"] for item in validated):
        raise ImpedanceEvidenceV2Error("Phantom impedance scan v2 contains a method mismatch")
    expected_evaluable = all(item["layer_b"]["evaluable"] is True for item in validated)
    if value["all_channels_evaluable"] is not expected_evaluable:
        raise ImpedanceEvidenceV2Error("Phantom impedance scan evaluability projection is inconsistent")
    if value["source_evidence"] != [item["raw_window_reference"] for item in validated]:
        raise ImpedanceEvidenceV2Error("Phantom impedance scan v2 source inventory is incomplete")
    inventory = value["inventory"]
    if (
        not isinstance(inventory, Mapping)
        or inventory.get("verified") is not True
        or inventory.get("channel_count") != 16
        or inventory.get("channels") != [f"CH{index:02d}" for index in range(1, 17)]
        or inventory.get("scientific_analysis_eligible") is not False
    ):
        raise ImpedanceEvidenceV2Error("Phantom impedance scan v2 inventory is unverified")
    _nonempty(value["run_identity"], "Run identity")
    _nonempty(value["attempt_identity"], "Attempt identity")
    _finite_numbers(value, "Phantom impedance scan")
    seal = value["seal"]
    if not isinstance(seal, Mapping) or seal.get("algorithm") != "sha256" or seal.get("digest") != canonical_json_sha256(
        {key: item for key, item in value.items() if key != "seal"}
    ):
        raise ImpedanceEvidenceV2Error("Phantom impedance scan v2 seal is corrupt")
    return value


__all__ = [
    "ImpedanceEvidenceV2Error",
    "SCAN_SCHEMA_VERSION_V2",
    "build_measurement_v2",
    "build_scan_v2",
    "validate_measurement_v2",
    "validate_scan_v2",
]
