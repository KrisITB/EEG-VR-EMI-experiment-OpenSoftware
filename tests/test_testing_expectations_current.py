from __future__ import annotations

import json

from eeg.analysis.components import build_component_registry
from eeg.testing.expectations import _lmm_sensitivity_direction_evidence


def test_expectations_read_current_lmm_sensitivity_contrasts(tmp_path) -> None:
    analysis = tmp_path / "analysis_current"
    expected = 0
    for component in build_component_registry()["components"]:
        if component["testability_status"] != "uniquely_testable":
            continue
        root = analysis / "outputs" / "components" / component["component_id"]
        root.mkdir(parents=True)
        (root / "lmm_sensitivity_contrasts.v2.json").write_text(
            json.dumps(
                {
                    "sd": {
                        "status": "not_evaluable_model_failed",
                        "scientific_role": "lmm_sensitivity_only",
                    },
                    "wireless": {
                        "status": "not_evaluable_model_failed",
                        "scientific_role": "lmm_sensitivity_only",
                    },
                }
            ),
            encoding="utf-8",
        )
        expected += 2

    evidence = _lmm_sensitivity_direction_evidence({"path": str(analysis)})

    assert len(evidence) == expected
    assert {row["status"] for row in evidence} == {
        "not_evaluable_model_failed"
    }
