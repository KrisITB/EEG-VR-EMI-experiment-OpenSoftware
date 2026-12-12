"""D-82 (c): the largest interference compatible with the data, per test.

Descriptive only, no decision uses it. The builder reads the saved D-78
confirmatory results (raw form) and the saved D-54 noise-floor artifact; it
re-derives no statistic. The report reads the saved JSON only.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from eeg.analysis.compatible_interference import (
    D82C_ARTIFACT_RELATIVE_PATH,
    D82C_SCHEMA,
    build_compatible_interference,
)
# D-178: the compatible-interference table keeps all six D-78 families (two marked exploratory).
from eeg.analysis.confirmatory_families import (
    D78_FAMILIES as CONFIRMATORY_FAMILIES,
    compute_confirmatory_families,
)
from eeg.analysis.components import build_component_registry
from eeg.analysis.regions import REGION_FP1_FP2, REGION_WHOLE_HEAD, make_test_id

pytestmark = pytest.mark.tier1

RUN_IDS = [f"run_{index:03d}" for index in range(1, 25)]


def _confirmatory(effect: float = 0.0, seed: int = 5) -> dict:
    rng = np.random.default_rng(seed)
    cells = {}
    for component in build_component_registry()["components"]:
        values = rng.normal(-15.0, 1.0, size=(24, 2, 4))
        active = (72, 80, 90, 120).index(int(component["active_condition_hz"]))
        values[:, :, active] += effect
        cells[component["component_id"]] = values
    return {
        "deciding_form": "raw",
        # D-149: both regions (the same cells here; the region logic is pinned elsewhere).
        "by_form": {"raw": compute_confirmatory_families(
            {REGION_WHOLE_HEAD: cells, REGION_FP1_FP2: cells}, RUN_IDS, form_id="raw"
        )},
    }


#: Synthetic MDA per (region, rail): D-149 gives each region its own floor.
MDA = {REGION_WHOLE_HEAD: {"sd": 0.25, "wireless": 0.5}, REGION_FP1_FP2: {"sd": 0.75, "wireless": 1.0}}


def _noise_floor(missing: set[str] | None = None) -> dict:
    by_region = {}
    for region_id, levels in MDA.items():
        rows = []
        for component in build_component_registry()["components"]:
            cid = component["component_id"]
            rails = {}
            for rail in ("sd", "wireless"):
                ok = not (missing and cid in missing)
                rails[rail] = {
                    "target_hz": 10.0,
                    "minimum_detectable_amplitude_uv": levels[rail],
                    "status": "evaluable" if ok else "not_evaluable",
                    "reason": None if ok else "synthetic",
                }
                if not ok:
                    rails[rail]["minimum_detectable_amplitude_uv"] = None
            rows.append({"component_id": cid, "rails": rails})
        by_region[region_id] = rows
    return {
        "status": "complete", "rows": by_region[REGION_WHOLE_HEAD], "rows_by_region": by_region,
        "digest": {"combined_sha256": "abc"},
    }


def test_one_row_per_test_with_upper_bound_beside_mda() -> None:
    result = build_compatible_interference(_confirmatory(3.0), _noise_floor())
    assert result["schema_version"] == D82C_SCHEMA
    assert result["decision"] == "D-82(c)"
    assert result["inference_performed"] is False
    assert result["no_decision_uses_this"] is True
    assert result["form_id"] == "raw"
    rows = result["rows"]
    assert len(rows) == 48
    assert {row["family_id"] for row in rows} == {f["family_id"] for f in CONFIRMATORY_FAMILIES}
    confirmatory = _confirmatory(3.0)["by_form"]["raw"]
    for row in rows:
        test = confirmatory["tests"][row["family_id"]][row["test_id"]]
        assert row["status"] == "evaluable"
        # The bound is copied from the saved test, never recomputed.
        assert row["upper_confidence_bound_db"] == test["confidence_interval_95_db"][1]
        assert row["lower_confidence_bound_db"] == test["confidence_interval_95_db"][0]
        assert row["mean_difference_db"] == test["mean_difference_db"]
        assert row["confidence_level"] == 0.95
        assert row["analysis_basis"] == test["analysis_basis"]
        assert row["n_units"] == test["n_units"]
        assert row["recording"] == test["recording"]
        assert row["minimum_detectable_amplitude_uv"] == MDA[row["region_id"]][row["recording"]]
        assert row["detection_criterion_db"] == 3.0
        assert row["upper_bound_is_not_a_safety_claim"] is True


def test_missing_mda_keeps_the_bound_and_says_why() -> None:
    result = build_compatible_interference(
        _confirmatory(), _noise_floor(missing={"condition_72_h1"})
    )
    row = next(r for r in result["rows"] if r["component_id"] == "condition_72_h1")
    assert row["upper_confidence_bound_db"] is not None
    assert row["minimum_detectable_amplitude_uv"] is None
    assert row["mda_status"] == "not_evaluable"
    assert row["mda_reason"] == "synthetic"


def test_non_evaluable_test_gives_null_bound_with_reason() -> None:
    confirmatory = _confirmatory()
    test = confirmatory["by_form"]["raw"]["tests"]["H1"][make_test_id("condition_72_h1", REGION_WHOLE_HEAD)]
    for key in ("confidence_interval_95_db", "mean_difference_db"):
        test.pop(key, None)
    test.update({"status": "not_evaluable", "evaluable": False})
    result = build_compatible_interference(confirmatory, _noise_floor())
    row = next(
        r for r in result["rows"]
        if r["family_id"] == "H1" and r["test_id"] == make_test_id("condition_72_h1", REGION_WHOLE_HEAD)
    )
    assert row["status"] == "not_evaluable"
    assert row["upper_confidence_bound_db"] is None
    # S6: the test's own status is copied, not collapsed to a generic reason.
    assert row["test_status"] == "not_evaluable"
    assert row["reason"] == "not_evaluable"


def test_rows_copy_family_status_and_the_tests_own_status_and_reason_code() -> None:
    confirmatory = _confirmatory()
    raw = confirmatory["by_form"]["raw"]
    test = raw["tests"]["H1"][make_test_id("condition_80_h1", REGION_WHOLE_HEAD)]
    for key in ("confidence_interval_95_db", "mean_difference_db"):
        test.pop(key, None)
    test.update(
        {"status": "not_evaluable", "evaluable": False,
         "reason_code": "run_level_input_nonfinite", "message": "nan"}
    )
    raw["families"]["H1"]["status"] = "family_not_evaluable"
    result = build_compatible_interference(confirmatory, _noise_floor())
    assert len(result["rows"]) == 48
    by_key = {(r["family_id"], r["test_id"]): r for r in result["rows"]}
    broken = by_key[("H1", make_test_id("condition_80_h1", REGION_WHOLE_HEAD))]
    assert broken["family_status"] == "family_not_evaluable"
    assert broken["test_status"] == "not_evaluable"
    assert broken["test_reason_code"] == "run_level_input_nonfinite"
    assert broken["reason"] == "run_level_input_nonfinite"
    # Every one of the 48 rows carries the status of its own family and test.
    for family in CONFIRMATORY_FAMILIES:
        for key in family["member_test_ids"]:
            row = by_key[(family["family_id"], key)]
            assert row["family_status"] == raw["families"][family["family_id"]]["status"]
            assert row["test_status"] == raw["tests"][family["family_id"]][key]["status"]
    healthy = by_key[("H2a.1", make_test_id("condition_72_h1", REGION_WHOLE_HEAD))]
    assert healthy["family_status"] == "complete"
    assert healthy["test_status"] == "complete"
    assert healthy["test_reason_code"] is None and healthy["reason"] is None


def test_missing_noise_floor_artifact_is_explicit_not_silent() -> None:
    result = build_compatible_interference(_confirmatory(), None)
    assert all(r["minimum_detectable_amplitude_uv"] is None for r in result["rows"])
    assert all(r["mda_status"] == "not_evaluable" for r in result["rows"])
    assert all(r["upper_confidence_bound_db"] is not None for r in result["rows"])


def test_output_is_json_serialisable_and_digest_stable() -> None:
    a = build_compatible_interference(_confirmatory(), _noise_floor())
    b = build_compatible_interference(_confirmatory(), _noise_floor())
    json.dumps(a)
    assert a["digest"] == b["digest"]
    assert D82C_ARTIFACT_RELATIVE_PATH == (
        "outputs/reporting_support/d82_compatible_interference.v1.json"
    )
