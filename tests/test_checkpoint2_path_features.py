from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from eeg.analysis.components import (
    build_component_registry,
    build_path_screened_control_registry,
)
from eeg.analysis.declared_rates import RECORD_RELATIVE_PATH, load_declared_rates
from eeg.analysis import run_features as run_features_module
from eeg.analysis.run_features import (
    ORDINARY_RUN_FEATURE_SCHEMA,
    verify_ordinary_run_features,
)
from eeg.analysis.storage import write_json
from eeg.contracts.path_authority import filesystem_path
from emulators.signal_path import (
    adjacent_average_gain as emulator_adjacent_average_gain,
    ads1299_sinc3_gain as emulator_ads1299_sinc3_gain,
    alias_coordinate_hz as emulator_alias_coordinate_hz,
)


def test_committed_component_control_authority_matches_complete_runtime_registry():
    """The committed control authority (v2) against the two runtime registries.

    The authority's table was derived by hand, not printed by the functions
    under test. Its only run-time input is the declared-rate record: targets are
    linear forms of the declared rates, and the two candidates near the 1.1 Hz
    guard are decided by the boundary distances the authority writes out, so a
    replaced declared-rate record needs no edit while the fixed entries hold.
    """

    authority = json.loads(
        Path(
            "experiment_manifests/experiment1_component_control_registry.v2.json"
        ).read_text(encoding="utf-8")
    )
    superseded = authority["supersedes"]
    superseded_bytes = Path(superseded["file"]).read_bytes()
    assert superseded["byte_digest"] == (
        f"sha256:{hashlib.sha256(superseded_bytes).hexdigest()}"
    )
    assert superseded["registry_id"] == json.loads(superseded_bytes)["registry_id"]
    assert authority["methodology_authority"] == {
        "file": "preregistration_experiment1_checkpoint_v1_0.md",
        "version": "1.0",
    }

    assert authority["declared_display_rates_record"] == RECORD_RELATIVE_PATH
    declared = load_declared_rates()
    union = build_component_registry()
    screened = build_path_screened_control_registry()
    for key, registry in (("union", union), ("path_screened", screened)):
        expected_identity = authority["registries"][key]
        assert registry["schema_version"] == expected_identity["schema_version"]
        assert registry["registry_id"] == expected_identity["registry_id"]
        for field in (
            "condition_levels_hz",
            "component_harmonics",
            "control_collision_audit_harmonics",
            "sampling_paths_hz",
        ):
            assert registry[field] == authority[field], (key, field)
        assert registry["selection_uses_observed_spectra"] is False
    assert screened["control_screening"] == (
        authority["registries"]["path_screened"]["control_screening"]
    )

    guard = authority["leakage_guard"]
    distance_limit = guard["unsafe_center_distance_hz"]
    assert distance_limit == pytest.approx(
        guard["leakage_exclusion_distance_hz"]
        + guard["declared_rate_control_margin_hz"]
    )
    assert declared.leakage_exclusion_distance_hz == (
        guard["leakage_exclusion_distance_hz"]
    )
    assert declared.control_margin_hz == guard["declared_rate_control_margin_hz"]
    assert screened["control_exclusion_distance_hz"] == pytest.approx(distance_limit)
    assert screened["unsafe_center_distance_operator"] == (
        guard["unsafe_center_distance_operator"]
    )

    def linear(constant_hz, coefficients):
        return constant_hz + sum(
            coefficient * declared.rate_hz(int(label))
            for label, coefficient in coefficients.items()
        )

    clear = {}
    for name, boundary in authority["rate_dependent_candidates"].items():
        distance = abs(linear(boundary["constant_hz"], boundary["coefficients"]))
        # "<= guard" is excluded; rounded so that exactly the guard is excluded.
        clear[name] = round(distance, 9) > round(distance_limit, 9)

    assert len(authority["control_table"]) == 12
    for frozen, generated, by_path in zip(
        authority["control_table"],
        union["components"],
        screened["components"],
        strict=True,
    ):
        component_id = frozen["component_id"]
        assert generated["component_id"] == by_path["component_id"] == component_id
        active = generated["active_condition_hz"]
        others = [c for c in authority["condition_levels_hz"] if c != active]

        def expected_controls(scope):
            fixed = frozen[f"{scope}_controls_hz"]
            dependent = {int(c): name for c, name in frozen["rate_dependent"].items()}
            assert not set(fixed) & set(dependent), component_id
            return sorted(fixed + [c for c, name in dependent.items() if clear[name]])

        expected = expected_controls("union")
        assert generated["final_control_conditions_hz"] == expected, component_id
        assert [
            row["condition_hz"]
            for row in generated["candidate_controls"]
            if not row["eligible"]
        ] == [c for c in others if c not in expected], component_id
        assert generated["final_control_weights"] == {
            str(c): 1.0 / len(expected) for c in expected
        }, component_id
        generated_guard = generated["leakage_guard"]
        for field in (
            "target_window_half_width_hz",
            "additional_margin_hz",
            "declared_rate_control_margin_hz",
            "unsafe_center_distance_operator",
        ):
            assert generated_guard[field] == guard[field], (component_id, field)
        assert generated_guard["unsafe_center_distance_hz"] == pytest.approx(
            distance_limit
        )
        assert generated_guard["path_combination"] == (
            authority["registries"]["union"]["path_combination"]
        )

        for path in ("wireless", "sd"):
            constant, coefficient = frozen[f"{path}_target"]
            target = linear(constant, {active: coefficient})
            recording = by_path["by_recording"][path]
            assert generated["aliases_hz"][path] == pytest.approx(target)
            assert recording["target_hz"] == pytest.approx(target)
            controls = expected_controls(path)
            assert recording["control_conditions_hz"] == controls, (component_id, path)
            assert [
                row["condition_hz"] for row in recording["rejected_candidates"]
            ] == [c for c in others if c not in controls], (component_id, path)
            assert recording["control_weights"] == {
                str(c): 1.0 / len(controls) for c in controls
            }, (component_id, path)


def test_current_run_feature_schema_is_ordinary_and_has_no_sealed_authority():
    schema = json.loads(
        Path(
            "experiment_manifests/schemas/research_provenance/experiment1_continuous_run_features_manifest.v2.schema.json"
        ).read_text(encoding="utf-8")
    )
    assert schema["properties"]["schema_version"]["const"] == ORDINARY_RUN_FEATURE_SCHEMA
    assert "seal" not in json.dumps(schema).casefold()


def test_component_registry_math_matches_the_acquisition_emulator_oracle():
    registry = build_component_registry()
    for component in registry["components"]:
        physical = component["physical_frequency_hz"]
        assert component["aliases_hz"] == {
            "wireless": emulator_alias_coordinate_hz(physical, 125),
            "sd": emulator_alias_coordinate_hz(physical, 250),
        }
        prediction = component["transfer_prediction"]
        assert prediction["ads1299_gain_linear"] == emulator_ads1299_sinc3_gain(
            physical
        )
        assert prediction[
            "wireless_averaging_gain_linear"
        ] == emulator_adjacent_average_gain(physical)


@pytest.mark.skipif(os.name != "nt", reason="Windows MAX_PATH regression")
def test_current_run_feature_schema_detection_uses_long_path_safe_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    padding = "r" * max(1, 236 - len(str(tmp_path)) - 1)
    root = tmp_path / padding
    safe_root = filesystem_path(root)
    safe_root.mkdir()
    write_json(
        safe_root / "run_features_manifest.json",
        {
            "schema_version": ORDINARY_RUN_FEATURE_SCHEMA,
            "run_feature_id": "run_001_attempt_01_experiment1_continuous_full_10s_features_v3",
            "run_id": "run_001",
            "attempt_id": "attempt_01",
            "feature_configuration": {"id": "experiment1_continuous_full_10s_features_v3"},
        },
    )
    monkeypatch.setattr(run_features_module, "_verify_v2_arrays", lambda *_: {})

    manifest = root / "run_features_manifest.json"
    assert len(str(manifest)) > 260
    assert filesystem_path(manifest).is_file()
    verified = verify_ordinary_run_features(
        root,
        expected_run_id="run_001",
        expected_attempt_id="attempt_01",
        expected_config_id="experiment1_continuous_full_10s_features_v3",
    )

    assert verified["manifest"]["schema_version"] == ORDINARY_RUN_FEATURE_SCHEMA
