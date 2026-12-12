from __future__ import annotations

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.cyton_impedance_estimator import METHOD_ID, method_record
from eeg.cyton_settings import CYTON_DAISY_SELECTORS
from eeg.impedance_methods import ACTIVE_SETTINGS_FIELDS_BY_METHOD
from eeg.impedance_method_authority import TEST_SCHEMA_VERSION, load_active_impedance_method_authority
from eeg.impedance_schema_v2 import build_scan_v2
from eeg.phantom_impedance_policy import CHANNEL_POSITION_MAP


TEST_TIMESTAMP = "2026-08-02T00:00:00+00:00"


def approved_test_method_authority() -> dict:
    authority = load_active_impedance_method_authority()
    authority.update(
        schema_version=TEST_SCHEMA_VERSION,
        status="approved",
        # D2: the isolated fixture is the empirical-validation shape (three passed).
        approval_basis="empirical_validation",
        test_only=True,
        passive_fixture_validation={"status": "passed", "evidence_ref": "isolated:fixture"},
        pinned_gui_comparison={"status": "passed", "evidence_ref": "isolated:gui"},
        watermelon_confirmation={"status": "passed", "evidence_ref": "isolated:watermelon"},
        investigator_approval={
            "approved": True,
            "approved_by": "TEST FIXTURE - NOT AN APPROVAL",
            "approved_at": TEST_TIMESTAMP,
        },
        effective_timestamp=TEST_TIMESTAMP,
    )
    authority["digest"] = canonical_json_sha256(
        {key: value for key, value in authority.items() if key != "digest"}
    )
    return authority


def measurement_v2(
    channel: int, value_kohm: float, *, evaluable: bool = True, method_id: str = METHOD_ID
) -> dict:
    name = f"CH{channel:02d}"
    selector = CYTON_DAISY_SELECTORS[channel - 1]
    fields = ACTIVE_SETTINGS_FIELDS_BY_METHOD[method_id]
    layer_b = {
        "evaluable": evaluable,
        "status": "valid_estimate" if evaluable else "not_evaluable_signal_clamped_zero",
        "blocking_reasons": [] if evaluable else ["not_evaluable_signal_clamped_zero"],
        "transaction_identity": f"test-transaction-{channel}",
        "method_identity": method_id,
    }
    record = {
        "schema_version": "experiment1_impedance_measurement.v2",
        "transaction_identity": f"test-transaction-{channel}",
        "channel_position": CHANNEL_POSITION_MAP[name],
        "openbci_channel": channel,
        "selector": CYTON_DAISY_SELECTORS[channel - 1],
        "tested_side": "N",
        "method_identity": method_record(method_id),
        "firmware_identity": {"status": "established", "identity": "test-firmware"},
        "board_identity": {"board_id": 2, "connection_generation": 1, "connection_identity": "test"},
        "brainflow_identity": {"version": "5.22.2", "commit": "bf1dbb3fe5c689bff6ac1f6f870da2f9f039aba5"},
        "configuration_snapshot": {"known": True},
        "active_command": f"x{selector}{fields}Xz{selector}01Z",
        "command_response_classification": {"classification": "acknowledged"},
        "active_sample_inventory": {"observed": 625, "required_minimum": 625, "bounded_window": 625, "estimator_tail": 125},
        "raw_window_reference": {"sha256": "sha256:" + f"{channel:02x}" * 32, "shape": [625, 16]},
        "layer_a": {
            "method_id": method_id,
            "preclamp_ohm": value_kohm * 1000.0,
            "compatibility_estimate_ohm": value_kohm * 1000.0,
            "compatibility_estimate_kohm": value_kohm,
        },
        "layer_b": layer_b,
        "disable_result": {"classification": "acknowledged"},
        "restoration_result": {"status": "acknowledged", "command": "restore"},
        "prior_stream_restoration": {"prior_intent": True, "restored": True},
        "rail_saturation_result": {"railed": False, "saturated": False},
        "timestamp": TEST_TIMESTAMP,
        "inventory": {"verified": True, "entries": ["isolated_fixture"], "scientific_analysis_eligible": False},
        "seal": {},
    }
    record["seal"] = {
        "algorithm": "sha256",
        "digest": canonical_json_sha256({key: value for key, value in record.items() if key != "seal"}),
        "sealed_at": TEST_TIMESTAMP,
    }
    return record


def scan_v2(
    run_id: str,
    phase: str,
    values: list[float] | None = None,
    *,
    purpose: str = "MAIN_EXPERIMENT",
    method_status: str = "approved",
    non_evaluable_channel: int | None = None,
    attempt_id: str | None = None,
) -> dict:
    values = values or [155.0] * 16
    return build_scan_v2(
        [
            measurement_v2(index, float(value), evaluable=index != non_evaluable_channel)
            for index, value in enumerate(values, start=1)
        ],
        run_identity=run_id,
        attempt_identity=attempt_id or run_id,
        purpose=purpose,
        phase=phase,
        method_status=method_status,
    )
