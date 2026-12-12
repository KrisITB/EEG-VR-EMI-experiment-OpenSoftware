"""S7: the validation-only conjunction keeps the guard and rule key of the deleted
``joint_pathway_conjunction`` (finite-probability guard, ``combination_rule``)."""
from __future__ import annotations

import pytest

from eeg.analysis.contracts import AnalysisError
from eeg.testing.statistical_method_validation import _both_recordings_conjunction

pytestmark = pytest.mark.tier1

RULE = "maximum_one_sided_pathway_p_value"


def _paths(sd_p: float, wireless_p: float) -> dict:
    return {
        "sd": {"status": "complete", "evaluable": True, "p_value": sd_p},
        "wireless": {"status": "complete", "evaluable": True, "p_value": wireless_p},
    }


def test_complete_conjunction_is_the_larger_p_and_names_its_rule() -> None:
    result = _both_recordings_conjunction("c", _paths(0.01, 0.3))
    assert result["p_value"] == 0.3
    assert result["combination_rule"] == RULE
    assert result["pathway_p_values"] == {"sd": 0.01, "wireless": 0.3}


def test_incomplete_pair_names_its_rule_too() -> None:
    result = _both_recordings_conjunction(
        "c", {"sd": {"status": "complete", "evaluable": True, "p_value": 0.1}}
    )
    assert result["status"] == "not_evaluable_incomplete_pathway_pair"
    assert result["combination_rule"] == RULE


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -0.1, 1.5])
def test_non_probability_p_value_is_rejected(bad: float) -> None:
    with pytest.raises(AnalysisError) as excinfo:
        _both_recordings_conjunction("c", _paths(0.2, bad))
    assert excinfo.value.code == "primary_pathway_p_value_invalid"
