import copy
from types import SimpleNamespace

import pytest

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.cyton_impedance_estimator import METHOD_ID, method_record
from eeg.impedance_evaluability import evaluate_impedance_result
from eeg.impedance_schema_v2 import (
    ImpedanceEvidenceV2Error,
    build_measurement_v2,
    build_scan_v2,
    validate_measurement_v2,
    validate_scan_v2,
)


pytestmark = pytest.mark.tier1


def firmware(known=True):
    return {
        "status": "established" if known else "not_established",
        "identity": "v3.1.2" if known else None,
        "source_reference": "prepared BoardShim config_board('V') response" if known else None,
        "recorded_by": "automatic_connection_setup" if known else None,
        "physical_query_performed": known,
    }


def acquisition(channel=1, *, active="acknowledged", restore="acknowledged", status="acquired"):
    selector = "12345678QWERTYUI"[channel - 1]
    return SimpleNamespace(
        transaction_id=f"transaction-{channel:02d}",
        channel=channel,
        selector=selector,
        connection_generation=7,
        status=status,
        blocking_reasons=[],
        configuration_snapshot={"known": True, "channel": channel},
        active_command=f"x{selector}000010Xz{selector}01Z",  # T-246 current method
        active_response={"classification": active, "response": "bounded"},
        disable_restore_command=f"x{selector}060110Xz{selector}00Z",
        disable_restore_response={"classification": restore, "response": "bounded"},
        restoration_status="acknowledged" if restore == "acknowledged" else "restoration_failed",
        prior_stream_intent=True,
        prior_stream_restored=restore == "acknowledged",
        active_sample_count=625,
    )


def layer_a(**changes):
    value = {
        "schema_version": "experiment1_impedance_measurement.v2",
        "channel": 1,
        "selector": "1",
        "tested_side": "N",
        "method_id": METHOD_ID,
        "sample_rate_hz": 125,
        "active_sample_count": 625,
        "bounded_active_sample_count": 625,
        "retained_sample_count": 125,
        "estimator_window_count": 5,  # T-246: required for the current method (eeg-review R4)
        "population_std_uV": 1000.0,
        "preclamp_ohm": 233500.0,
        "preclamp_kohm": 233.5,
        "compatibility_estimate_ohm": 233500.0,
        "compatibility_estimate_kohm": 233.5,
        "display_rounded_kohm": 233.5,
        "raw_minimum_uV": -1500.0,
        "raw_maximum_uV": 1500.0,
        "raw_mean_uV": 0.0,
        "raw_std_uV": 1000.0,
        "filter_identity": {},
        "manual_gain_correction": None,
        "brainflow_output_units": "gain-aware microvolts",
    }
    value.update(changes)
    return value


def evaluate(acq=None, numeric=None, fw=None, generation=7):
    return evaluate_impedance_result(
        acquisition=acq or acquisition(),
        layer_a=numeric or layer_a(),
        firmware_identity=fw or firmware(),
        current_connection_generation=generation,
    )


def test_valid_layer_b_is_independent_and_candidate_only():
    result = evaluate()
    assert result["evaluable"] is True
    assert result["status"] == "valid_estimate"
    assert result["candidate_status"] == "candidate_valid_estimate"
    assert result["numeric_estimate_has_no_override_authority"] is True


def test_automatic_prepared_session_firmware_identity_is_evaluable():
    automatic = firmware()
    automatic.update({
        "status": "established",
        "firmware_query_status": "established",
        "identity": "v3.1.2",
        "source_reference": "prepared BoardShim config_board('V') response",
        "recorded_by": "automatic_connection_setup",
        "physical_query_performed": True,
        "raw_response": "Firmware: v3.1.2$$$",
    })

    result = evaluate(fw=automatic)

    assert result["evaluable"] is True
    assert result["status"] == "valid_estimate"


@pytest.mark.parametrize(
    ("classification", "expected"),
    [
        ("missing", "not_evaluable_command_missing"),
        ("ambiguous", "not_evaluable_command_ambiguous"),
        ("explicit_failure", "not_evaluable_command_failed"),
    ],
)
def test_command_response_failures_are_non_evaluable(classification, expected):
    result = evaluate(acq=acquisition(active=classification))
    assert result["evaluable"] is False
    assert expected in result["blocking_reasons"]


def test_clamped_zero_is_non_evaluable_and_numeric_value_cannot_override():
    result = evaluate(numeric=layer_a(preclamp_ohm=-1.0, compatibility_estimate_ohm=0.0))
    assert result["evaluable"] is False
    assert result["status"] == "not_evaluable_signal_clamped_zero"
    assert "not_evaluable_signal_clamped_zero" in result["blocking_reasons"]


def test_automatic_unknown_firmware_does_not_block_evaluability():
    # Category-1 decision 2026-10-07: UNKNOWN is a recorded identity.
    unknown = evaluate(fw={"status": "defaulted_unknown", "identity": "UNKNOWN"})
    assert unknown["evaluable"] is True
    assert unknown["status"] == "valid_estimate"
    assert unknown["blocking_reasons"] == []


def test_never_recorded_firmware_and_connection_change_fail_closed():
    unknown = evaluate(fw=firmware(False))
    assert unknown["status"] == "not_evaluable_firmware_identity"
    changed = evaluate(generation=8)
    assert "connection_changed" in changed["blocking_reasons"]


def test_transaction_failure_is_not_masked_by_missing_firmware_identity():
    failed = acquisition(status="not_evaluable")
    failed.blocking_reasons = ["not_evaluable_sample_count"]
    failed.active_sample_count = 412

    result = evaluate_impedance_result(
        acquisition=failed,
        layer_a=None,
        firmware_identity=firmware(False),
        current_connection_generation=7,
    )

    assert result["status"] == "not_evaluable_sample_count"
    assert result["blocking_reasons"] == [
        "not_evaluable_sample_count",
        "not_evaluable_firmware_identity",
    ]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"sample_rate_hz": 250}, "not_evaluable_sample_rate"),
        ({"active_sample_count": 624}, "not_evaluable_sample_count"),
        ({"population_std_uV": float("nan")}, "not_evaluable_nonfinite"),
        ({"manual_gain_correction": 24}, "not_evaluable_scaling"),
        ({"raw_mean_uV": 4_488_000.0}, "railed"),
        ({"raw_maximum_uV": 4_488_000.0}, "saturated"),
    ],
)
def test_numerical_and_inventory_failures_are_explicit(changes, reason):
    result = evaluate(numeric=layer_a(**changes))
    assert result["evaluable"] is False
    assert reason in result["blocking_reasons"]


def test_restoration_failure_blocks_even_with_a_good_number():
    result = evaluate(acq=acquisition(restore="missing"))
    assert result["evaluable"] is False
    assert "restoration_failed" in result["blocking_reasons"]


def manager():
    return SimpleNamespace(
        board_id=2,
        connection_generation=7,
        connection_identity="connection-7",
        firmware_identity=firmware(),
    )


def channel_result(channel):
    acq = acquisition(channel)
    numeric = layer_a(channel=channel, selector=acq.selector)
    policy = evaluate(acq=acq, numeric=numeric)
    return {
        "transaction": {
            "transaction_id": acq.transaction_id,
            "channel": channel,
            "selector": acq.selector,
            "configuration_snapshot": acq.configuration_snapshot,
            "active_command": acq.active_command,
            "active_response": acq.active_response,
            "active_sample_count": 625,
            "disable_restore_response": acq.disable_restore_response,
            "disable_restore_command": acq.disable_restore_command,
            "restoration_status": acq.restoration_status,
            "prior_stream_intent": True,
            "prior_stream_restored": True,
        },
        "layer_a": numeric,
        "layer_b": policy,
        "raw_evidence": {
            "reference": f"operational-qc/{acq.transaction_id}.npz",
            "byte_size": 1000,
            "sha256": "sha256:" + "a" * 64,
            "scientific_analysis_eligible": False,
        },
    }


def test_measurement_v2_binds_transaction_layers_inventory_and_seal():
    record = build_measurement_v2(channel_result(9), board_manager=manager())
    assert record["schema_version"] == "experiment1_impedance_measurement.v2"
    assert record["openbci_channel"] == 9
    assert record["selector"] == "Q"
    assert record["channel_position"] == "C3"
    assert record["layer_b"]["evaluable"] is True
    assert record["inventory"]["scientific_analysis_eligible"] is False
    assert validate_measurement_v2(record)["seal"]["digest"].startswith("sha256:")
    corrupt = copy.deepcopy(record)
    corrupt["active_command"] = "changed"
    with pytest.raises(ImpedanceEvidenceV2Error, match="pinned N-side"):
        validate_measurement_v2(corrupt)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda row: row["raw_window_reference"].update(reference="C:/private/window.npz"), "portable"),
        (lambda row: row["layer_a"].update(population_std_uV=float("nan")), "non-finite"),
        (lambda row: row["layer_b"].update(status="looks_good"), "status"),
    ],
)
def test_measurement_v2_rejects_private_nonfinite_and_unapproved_authority(mutation, message):
    record = build_measurement_v2(channel_result(1), board_manager=manager())
    mutation(record)
    try:
        record["seal"]["digest"] = canonical_json_sha256(
            {key: value for key, value in record.items() if key != "seal"}
        )
    except ValueError:
        # Non-finite values are deliberately unsealable; the structural
        # validator must independently reject them before seal verification.
        pass
    with pytest.raises(ImpedanceEvidenceV2Error, match=message):
        validate_measurement_v2(record)


def test_scan_v2_requires_exact_16_channel_inventory_and_preserves_candidate_status():
    rows = [build_measurement_v2(channel_result(channel), board_manager=manager()) for channel in range(1, 17)]
    scan = build_scan_v2(
        rows,
        run_identity="run-1",
        attempt_identity="attempt-1",
        purpose="TECHNICAL_VALIDATION",
        phase="preflight",
    )
    assert scan["schema_version"] == "experiment1_phantom_impedance_scan.v2"
    assert scan["method_status"] == "candidate"
    assert scan["all_channels_evaluable"] is True
    assert len(scan["channel_transactions"]) == 16
    assert validate_scan_v2(scan)["inventory"]["scientific_analysis_eligible"] is False
    with pytest.raises(ImpedanceEvidenceV2Error, match="exactly CH1"):
        build_scan_v2(
            rows[:-1],
            run_identity="run-1",
            attempt_identity="attempt-1",
            purpose="TECHNICAL_VALIDATION",
            phase="preflight",
        )
    mismatched = copy.deepcopy(scan)
    mismatched["source_evidence"][0] = None
    mismatched["seal"]["digest"] = canonical_json_sha256(
        {key: value for key, value in mismatched.items() if key != "seal"}
    )
    with pytest.raises(ImpedanceEvidenceV2Error, match="source inventory"):
        validate_scan_v2(mismatched)


def test_json_schemas_are_successors_not_v1_mutations():
    from pathlib import Path
    import json

    root = Path(__file__).resolve().parents[1] / "experiment_manifests" / "schemas"
    measurement = json.loads((root / "experiment1_impedance_measurement.v2.schema.json").read_text(encoding="utf-8"))
    scan = json.loads((root / "experiment1_phantom_impedance_scan.v2.schema.json").read_text(encoding="utf-8"))
    assert measurement["properties"]["schema_version"]["const"] == "experiment1_impedance_measurement.v2"
    assert scan["properties"]["schema_version"]["const"] == "experiment1_phantom_impedance_scan.v2"
