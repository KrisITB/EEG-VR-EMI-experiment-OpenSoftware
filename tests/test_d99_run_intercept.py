"""D-99: the synthetic source carries a realistic Run intercept; the LMM
known-answer expectation applies only to components classed recoverable."""

from __future__ import annotations

import numpy as np
import pytest

from eeg.analysis.components import build_component_registry
from eeg.testing.expectations import (
    lmm_direction_check_passes,
    synthetic_expectation_policy,
    _lmm_sensitivity_direction_evidence,
)
from eeg.testing.synthetic_source import (
    SYNTHETIC_RUN_INTERCEPT_SD_DB,
    condition_generator,
    load_replay_spec,
    publish_synthetic_source,
    run_intercept_from_spec,
    synthetic_run_intercept_db,
)

pytestmark = pytest.mark.tier1
SEQUENCE = [72, 80, 90, 120] * 24


def test_run_intercept_is_deterministic_per_seed_and_slot_and_varies_across_runs():
    assert synthetic_run_intercept_db(7, 3) == synthetic_run_intercept_db(7, 3)
    values = np.array([synthetic_run_intercept_db(1000 + s, s) for s in range(1, 25)])
    assert len(set(values.round(9))) == 24
    assert 0.0 < float(values.std(ddof=1)) < 4 * SYNTHETIC_RUN_INTERCEPT_SD_DB


def test_replay_spec_records_the_run_intercept_and_generator_applies_it(tmp_path):
    ref = publish_synthetic_source(tmp_path, seed=201, run_slot=5, sequence=SEQUENCE)
    spec = load_replay_spec(ref)
    offset = spec["physical_source"]["run_intercept_db"]
    assert offset == synthetic_run_intercept_db(201, 5)
    batch = condition_generator(ref, 72).generate_frames(start_index=0, frame_count=500)
    # same source with the intercept removed differs by exactly the recorded gain
    spec_zero = dict(spec)
    spec_zero["physical_source"] = {**spec["physical_source"], "run_intercept_db": 0.0}
    import eeg.testing.synthetic_source as module

    original = module.load_replay_spec
    module.load_replay_spec = lambda _ref: spec_zero
    try:
        base = condition_generator(ref, 72).generate_frames(start_index=0, frame_count=500)
    finally:
        module.load_replay_spec = original
    ratio = batch.values_uv[3, 10:] / base.values_uv[3, 10:]
    assert np.allclose(ratio, 10.0 ** (offset / 20.0))


def _row(component_id, stream, status, estimate, cls):
    return {"component_id": component_id, "stream": stream, "status": status,
            "estimate_db": estimate, "recovery_class": cls}


def test_lmm_check_requires_positive_estimate_only_for_recoverable_rows():
    rows = [
        _row("a", "sd", "complete", 5.0, "recoverable"),
        _row("b", "sd", "complete", -0.01, "near_transfer_null"),
    ]
    assert lmm_direction_check_passes(rows)


def test_lmm_check_fails_on_negative_recoverable_estimate():
    rows = [_row("a", "sd", "complete", -0.5, "recoverable")]
    assert not lmm_direction_check_passes(rows)


def test_lmm_check_not_evaluable_recoverable_allowed_but_never_vacuous():
    ok = _row("a", "sd", "complete", 5.0, "recoverable")
    nev = _row("b", "sd", "not_evaluable_model_failed", None, "recoverable")
    assert lmm_direction_check_passes([ok, nev])
    # all-not-evaluable is a vacuous pass: refused (non-vacuity guard, as PR #503)
    assert not lmm_direction_check_passes([nev])
    assert not lmm_direction_check_passes([])


def test_lmm_check_fails_when_only_near_null_rows_are_complete():
    rows = [
        _row("a", "sd", "not_evaluable_model_failed", None, "recoverable"),
        _row("b", "sd", "complete", 0.01, "near_transfer_null"),
    ]
    assert not lmm_direction_check_passes(rows)


@pytest.mark.parametrize("cls", [None, "", "mystery", "Recoverable"])
def test_missing_or_unknown_class_is_treated_as_recoverable(cls):
    ok = _row("a", "sd", "complete", 5.0, "recoverable")
    bad = _row("b", "sd", "complete", -3.0, cls)
    if cls is None:
        del bad["recovery_class"]
    assert not lmm_direction_check_passes([ok, bad])
    fine = dict(bad, estimate_db=1.0)
    assert lmm_direction_check_passes([ok, fine])


@pytest.mark.parametrize(
    "status,estimate,expected",
    [
        ("complete", 0.0, True),
        ("complete", -0.25, True),
        ("complete", -0.26, False),
        ("complete", None, False),
        ("complete", float("nan"), False),
        ("complete", float("-inf"), False),
        ("not_evaluable_model_failed", None, True),
        ("pending", 0.5, False),
        (None, 0.5, False),
        ("failed", 0.5, False),
    ],
)
def test_near_null_rows_need_valid_status_and_floor(status, estimate, expected):
    ok = _row("a", "sd", "complete", 5.0, "recoverable")
    near = _row("b", "sd", status, estimate, "near_transfer_null")
    assert lmm_direction_check_passes([ok, near]) is expected


def test_recoverable_formula_is_single_shared_helper():
    from eeg.testing import expectations

    policy = synthetic_expectation_policy()
    for component in build_component_registry()["components"]:
        if component["testability_status"] != "uniquely_testable":
            continue
        for stream in ("sd", "wireless"):
            expected = (
                "recoverable"
                if expectations.is_recoverable(component, stream, policy)
                else "near_transfer_null"
            )
            assert expectations._recovery_class(component, stream, policy) == expected
            assert expectations.predicted_output_amplitude_uv(component, stream, policy) >= 0.0


def test_run_intercept_from_spec_reads_value_and_fails_closed_when_absent():
    assert run_intercept_from_spec({"physical_source": {"run_intercept_db": 0.07}}) == 0.07
    with pytest.raises(ValueError, match="run_intercept_db"):
        run_intercept_from_spec({"physical_source": {}})
    with pytest.raises(ValueError, match="run_intercept_db"):
        run_intercept_from_spec({})


def test_board_path_carries_intercept_into_authoritative_profile(tmp_path):
    from emulators.openbci import SyntheticOpenBCIBoard

    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd", seed=7)
    board._rebuild_acquisition_source()
    assert board._experiment1_profile.run_intercept_db == 0.0
    board.run_intercept_db = 0.2
    board._rebuild_acquisition_source()
    assert board._experiment1_profile.run_intercept_db == 0.2
    assert board._experiment1_profile.to_metadata()["run_intercept_db"] == 0.2


def test_default_path_is_byte_identical_at_zero_intercept():
    from emulators.acquisition import Authoritative250HzGenerator
    from emulators.experiment1 import (
        AcquisitionNoiseConfig,
        Experiment1Profile,
        RefreshComponentConfig,
    )

    def profile(**extra):
        return Experiment1Profile(
            profile_id="d99-default-path", seed=3, refresh_rate_hz=72,
            refresh_components=tuple(
                RefreshComponentConfig(
                    harmonic_order=o, source_amplitude_uv=1.0, phase_rad=None,
                    provenance="test",
                )
                for o in (1, 2, 3)
            ),
            pure_emi=False,
            acquisition_noise=AcquisitionNoiseConfig(0.1, "d99-noise"),
            **extra,
        )

    plain, zero, shifted = profile(), profile(run_intercept_db=0.0), profile(run_intercept_db=0.5)
    assert "run_intercept_db" not in plain.to_metadata()
    assert "run_intercept_db" not in zero.to_metadata()
    a = Authoritative250HzGenerator(plain).generate_frames(start_index=0, frame_count=300)
    b = Authoritative250HzGenerator(zero).generate_frames(start_index=0, frame_count=300)
    c = Authoritative250HzGenerator(shifted).generate_frames(start_index=0, frame_count=300)
    assert a.values_uv.tobytes() == b.values_uv.tobytes()
    assert np.allclose(c.values_uv, a.values_uv * 10.0 ** (0.5 / 20.0))


def test_direction_evidence_carries_recovery_class(tmp_path):
    import json

    analysis = tmp_path / "analysis"
    for component in build_component_registry()["components"]:
        if component["testability_status"] != "uniquely_testable":
            continue
        root = analysis / "outputs" / "components" / component["component_id"]
        root.mkdir(parents=True)
        (root / "lmm_sensitivity_contrasts.v2.json").write_text(
            json.dumps({s: {"status": "not_evaluable_model_failed"} for s in ("sd", "wireless")}),
            encoding="utf-8",
        )
    evidence = _lmm_sensitivity_direction_evidence({"path": str(analysis)})
    assert {row["recovery_class"] for row in evidence} <= {"recoverable", "near_transfer_null"}
    assert synthetic_expectation_policy()["tolerances"]["recoverable_output_amplitude_uv"] == 0.25
