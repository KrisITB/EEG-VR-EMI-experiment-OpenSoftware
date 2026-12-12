from __future__ import annotations

import copy
import math

import pytest

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.impedance_method_authority import load_active_impedance_method_authority
from eeg.phantom_impedance_policy import CHANNEL_POSITION_MAP, load_active_phantom_impedance_policy
from eeg.phantom_impedance_qc import (
    LEGACY_DISPOSITION,
    PhantomImpedanceScanError,
    convert_impedance_to_kohm,
    evaluate_phantom_impedance_pair,
    evaluate_phantom_impedance_scan,
    validate_phantom_impedance_scan,
)
from tests.impedance_v2_fixtures import scan_v2


OBSERVED = [156, 155, 151, 302, 145, 154, 155, 159, 148, 155, 154, 150, 150, 162, 169, 161]


def scan(
    values=OBSERVED,
    *,
    phase="preflight",
    run="run-01",
    attempt="attempt-01",
    unit="kOhm",
    purpose="TECHNICAL_VALIDATION",
):
    rows = [
        {
            "channel": channel,
            "position": position,
            "value": float(value),
            "unit": unit,
            "railed": False,
            "saturated": False,
        }
        for (channel, position), value in zip(CHANNEL_POSITION_MAP.items(), values, strict=True)
    ]
    value = {
        "schema_version": "experiment1_phantom_impedance_scan.v1",
        "scan_id": f"{attempt}-{phase}",
        "run_identity": run,
        "attempt_identity": attempt,
        "purpose": purpose,
        "input_type": "watermelon_phantom",
        "phase": phase,
        "timestamp": "2026-08-03T12:00:00+00:00",
        "board_identity": "cyton-serial-1",
        "firmware_identity": "cyton-fw-observed-1",
        "daisy_identity": "daisy-observed-1",
        "montage": "experiment1_10_20_16_position.v1",
        "active_input_side": "N",
        "reference_configuration": "SRB2 common reference; SRB1 disconnected",
        "bias_configuration": "BIAS included during ordinary streaming; excluded during sequential measurement",
        "channel_positions": rows,
        "units": unit,
        "measurement_method": "cyton_ads1299_sequential_lead_off_gain1_n_input.v1",
        "source_evidence": [{
            "reference": "structured-export.json", "byte_size": 1234,
            "sha256": "sha256:" + "a" * 64, "verified": True,
        }],
        "operator_confirmation": {
            "operator_identity": "fixture-operator",
            "structured_values_confirmed": True,
            "normal_settings_restored": True,
        },
        "inventory": {"verified": True, "entries": ["structured-export.json"]},
        "seal": {},
    }
    value["seal"] = {
        "algorithm": "sha256",
        "digest": canonical_json_sha256({key: item for key, item in value.items() if key != "seal"}),
        "sealed_at": "2026-08-03T12:01:00+00:00",
    }
    return value


def reseal(value):
    value["seal"]["digest"] = canonical_json_sha256(
        {key: item for key, item in value.items() if key != "seal"}
    )
    return value


def candidate_scan(values=OBSERVED, *, phase="preflight", run="run-01", attempt="run-01"):
    value = scan_v2(
        run, phase, list(values), purpose="TECHNICAL_VALIDATION",
        # D2: a scan states the active method record's status (approved since D2);
        # Phantom QC refuses a scan whose status differs from the record's.
        method_status=load_active_impedance_method_authority()["status"],
    )
    if attempt != run:
        value["attempt_identity"] = attempt
        reseal(value)
    return value


def reseal_v2(value):
    for row in value["channel_transactions"]:
        row["seal"]["digest"] = canonical_json_sha256(
            {key: item for key, item in row.items() if key != "seal"}
        )
    return reseal(value)


def test_exactly_sixteen_channels_pass_structural_validation():
    assert len(validate_phantom_impedance_scan(scan())["channel_positions_by_channel"]) == 16


@pytest.mark.parametrize("count", [15, 17])
def test_wrong_channel_count_fails(count):
    value = scan()
    if count == 15:
        value["channel_positions"].pop()
    else:
        value["channel_positions"].append(copy.deepcopy(value["channel_positions"][-1]))
    reseal(value)
    with pytest.raises(PhantomImpedanceScanError, match="exactly 16"):
        validate_phantom_impedance_scan(value)


def test_missing_duplicate_and_unknown_positions_fail():
    missing = scan()
    missing["channel_positions"] = missing["channel_positions"][:-1]
    reseal(missing)
    with pytest.raises(PhantomImpedanceScanError):
        validate_phantom_impedance_scan(missing)
    duplicate = scan()
    duplicate["channel_positions"][15] = copy.deepcopy(duplicate["channel_positions"][0])
    reseal(duplicate)
    with pytest.raises(PhantomImpedanceScanError, match="duplicate"):
        validate_phantom_impedance_scan(duplicate)
    unknown = scan()
    unknown["channel_positions"][0]["position"] = "X1"
    reseal(unknown)
    with pytest.raises(PhantomImpedanceScanError, match="unknown or mismatched"):
        validate_phantom_impedance_scan(unknown)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -1.0, 0.0])
def test_nonfinite_nonpositive_values_fail(bad):
    value = scan()
    value["channel_positions"][0]["value"] = bad
    if math.isfinite(bad):
        reseal(value)
    with pytest.raises(PhantomImpedanceScanError, match="finite and greater than zero"):
        validate_phantom_impedance_scan(value)


def test_mixed_units_wrong_montage_and_wrong_input_side_fail():
    mixed = scan()
    mixed["channel_positions"][0]["unit"] = "kΩ"
    reseal(mixed)
    # Canonical-equivalent spellings are not scientifically mixed.
    validate_phantom_impedance_scan(mixed)
    mixed["channel_positions"][0]["unit"] = "Ohm"
    reseal(mixed)
    with pytest.raises((PhantomImpedanceScanError, ValueError)):
        validate_phantom_impedance_scan(mixed)
    for field, value, message in (
        ("montage", "wrong", "montage"), ("active_input_side", "P", "input side")
    ):
        candidate = scan()
        candidate[field] = value
        reseal(candidate)
        with pytest.raises(PhantomImpedanceScanError, match=message):
            validate_phantom_impedance_scan(candidate)


def test_wrong_run_attempt_binding_and_corrupt_seal_fail():
    with pytest.raises(PhantomImpedanceScanError, match="wrong Run"):
        validate_phantom_impedance_scan(scan(), expected_run_identity="other")
    with pytest.raises(PhantomImpedanceScanError, match="wrong attempt"):
        validate_phantom_impedance_scan(scan(), expected_attempt_identity="other")
    corrupt = scan()
    corrupt["seal"]["digest"] = "sha256:" + "0" * 64
    with pytest.raises(PhantomImpedanceScanError, match="seal is corrupt"):
        validate_phantom_impedance_scan(corrupt)


def test_source_evidence_and_restoration_confirmation_fail_closed():
    absent = scan()
    absent["source_evidence"] = []
    reseal(absent)
    with pytest.raises(PhantomImpedanceScanError, match="source evidence is absent"):
        validate_phantom_impedance_scan(absent)
    unrestored = scan()
    unrestored["operator_confirmation"]["normal_settings_restored"] = False
    reseal(unrestored)
    with pytest.raises(PhantomImpedanceScanError, match="restoration is unconfirmed"):
        validate_phantom_impedance_scan(unrestored)


def test_absolute_boundary_is_inclusive_and_unrounded_value_controls_decision():
    policy = load_active_phantom_impedance_policy()
    at_limit = evaluate_phantom_impedance_scan(candidate_scan([500.0] * 16), policy)
    above = evaluate_phantom_impedance_scan(candidate_scan([500.000000001] + [500.0] * 15), policy)
    assert at_limit["passed"] is True
    assert above["passed"] is False
    assert above["maximum_kohm"] == 500.000000001


def test_within_scan_ratio_boundary_is_inclusive():
    policy = load_active_phantom_impedance_policy()
    exact = evaluate_phantom_impedance_scan(candidate_scan([300.0] + [100.0] * 15), policy)
    above = evaluate_phantom_impedance_scan(candidate_scan([300.000001] + [100.0] * 15), policy)
    assert exact["maximum_to_median_ratio"] == 3.0
    assert exact["passed"] is True
    assert above["passed"] is False


def test_post_pre_ratio_boundary_is_inclusive_and_deterioration_detected():
    policy = load_active_phantom_impedance_policy()
    pre = candidate_scan([100.0] * 16)
    exact = candidate_scan([200.0] * 16, phase="postflight")
    above = candidate_scan([200.000001] + [200.0] * 15, phase="postflight")
    assert evaluate_phantom_impedance_pair(pre, exact, policy)["passed"] is True
    failed = evaluate_phantom_impedance_pair(pre, above, policy)
    assert failed["passed"] is False
    assert failed["deteriorated_channels"] == ["CH01"]


def test_observed_example_has_exact_deterministic_median_and_ratio():
    result = evaluate_phantom_impedance_scan(candidate_scan(), load_active_phantom_impedance_policy())
    assert result["median_kohm"] == 155.0
    assert result["maximum_kohm"] == 302.0
    assert result["maximum_to_median_ratio"] == pytest.approx(302 / 155)
    assert result["passed"] is True


def test_damaged_cable_4736_kohm_fails_absolute_and_balance():
    result = evaluate_phantom_impedance_scan(
        candidate_scan([4736.0] + OBSERVED[1:]), load_active_phantom_impedance_policy()
    )
    assert result["passed"] is False
    assert result["failing_channels"] == ["CH01"]
    assert len(result["hard_failure_reasons"]) == 2


def test_railing_and_saturation_fail_regardless_of_impedance():
    policy = load_active_phantom_impedance_policy()
    for flag in ("railed", "saturated"):
        value = candidate_scan([100.0] * 16)
        value["channel_transactions"][0]["rail_saturation_result"][flag] = True
        reseal_v2(value)
        result = evaluate_phantom_impedance_scan(value, policy)
        assert result["passed"] is False


def test_unit_conversion_is_explicit_and_deterministic():
    assert convert_impedance_to_kohm(155.0, "kΩ") == 155.0
    assert convert_impedance_to_kohm(155000.0, "Ohm") == 155.0


def test_legacy_v1_is_quarantined_without_reinterpretation():
    original = scan()
    result = evaluate_phantom_impedance_scan(
        original, load_active_phantom_impedance_policy()
    )
    assert result["status"] == LEGACY_DISPOSITION
    assert result["passed"] is False
    assert original["channel_positions"][0]["value"] == OBSERVED[0]


def test_scientific_outputs_are_rejected_before_evaluation():
    value = scan()
    value["inventory"]["psd"] = [1, 2, 3]
    reseal(value)
    with pytest.raises(PhantomImpedanceScanError, match="Scientific outputs"):
        validate_phantom_impedance_scan(value)


@pytest.mark.parametrize("status", ["rejected", "superseded"])
def test_rejected_or_superseded_policy_is_not_evaluable(status):
    policy = copy.deepcopy(load_active_phantom_impedance_policy())
    policy["status"] = status
    # The validator cross-checks lifecycle against the approval block, so a
    # non-approved lifecycle must carry no approval metadata.
    policy["investigator_approval"] = {
        "approved": False, "approved_by": None, "approved_at": None,
    }
    policy["effective_timestamp"] = None
    policy["digest"] = canonical_json_sha256(
        {key: item for key, item in policy.items() if key != "digest"}
    )
    with pytest.raises(PhantomImpedanceScanError, match="not evaluable"):
        evaluate_phantom_impedance_scan(candidate_scan(), policy)
