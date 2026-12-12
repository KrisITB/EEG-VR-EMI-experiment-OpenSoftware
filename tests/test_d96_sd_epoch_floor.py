"""D-96 floor: a Run counts if no condition loses more than 1 of its 24 SD epochs."""

from __future__ import annotations

import pytest

from eeg.analysis.contracts import AnalysisError
from eeg.analysis.scientific_policy import CONDITIONS
from eeg.analysis.sd_epoch_floor import sd_epoch_floor


def _epochs(lost: set[int] = frozenset()) -> list[dict]:
    return [
        {
            "sequence_index": index,
            "condition_hz": CONDITIONS[index % 4],
            "sd": {"sd_evaluability": "not_evaluable_on_sd" if index in lost else "evaluable"},
        }
        for index in range(96)
    ]


def test_a_clean_run_counts_with_24_epochs_in_every_cell():
    result = sd_epoch_floor(_epochs())
    assert result["run_counts"] and result["verdict"] == "run_counts"
    assert all(item["sd_epochs_used"] == 24 for item in result["per_condition"].values())


def test_one_lost_epoch_in_a_condition_still_counts_with_23():
    result = sd_epoch_floor(_epochs({5}))  # index 5 -> condition CONDITIONS[1]
    assert result["run_counts"]
    assert result["per_condition"][str(CONDITIONS[1])]["sd_epochs_used"] == 23
    assert result["sd_not_evaluable_sequence_indices"] == [5]


def test_one_lost_epoch_in_each_of_the_four_conditions_still_counts():
    assert sd_epoch_floor(_epochs({0, 1, 2, 3}))["run_counts"]


def test_two_lost_in_one_condition_fails_the_floor_and_the_pair_is_re_recorded():
    result = sd_epoch_floor(_epochs({0, 4}))  # both in CONDITIONS[0]
    assert not result["run_counts"] and result["verdict"] == "re_record_pair"
    assert result["per_condition"][str(CONDITIONS[0])]["lost_sequence_indices"] == [0, 4]


def test_epochs_without_the_d96_field_fail_closed():
    epochs = [{"sequence_index": i, "condition_hz": CONDITIONS[i % 4], "sd": {}} for i in range(96)]
    with pytest.raises(AnalysisError) as raised:
        sd_epoch_floor(epochs)
    assert raised.value.code == "scientific_sd_d96_evidence_missing"


# D-135: the count lives in the extraction package so Main QC applies the same count.


def test_d135_main_qc_and_analysis_share_one_count():
    from eeg.analysis import sd_epoch_floor as analysis_module
    from eeg.extraction import sd_epoch_floor as shared

    assert analysis_module.count_sd_epoch_floor is shared.count_sd_epoch_floor
    assert shared.CONDITIONS_HZ == CONDITIONS
    assert shared.MAX_SD_EPOCHS_LOST_PER_CONDITION == 1 and shared.PLANNED_EPOCHS_PER_CONDITION == 24
    for lost in (set(), {5}, {0, 1, 2, 3}, {0, 4}):
        assert shared.count_sd_epoch_floor(_epochs(lost)) == sd_epoch_floor(_epochs(lost))


def test_d135_the_shared_count_fails_closed_without_the_d96_field():
    from eeg.extraction.sd_epoch_floor import SdEvaluabilityMissing, count_sd_epoch_floor

    epochs = [{"sequence_index": i, "condition_hz": CONDITIONS[i % 4], "sd": {}} for i in range(96)]
    with pytest.raises(SdEvaluabilityMissing):
        count_sd_epoch_floor(epochs)


def test_d135_main_qc_does_not_import_the_analysis_package_for_the_floor():
    import ast
    from pathlib import Path

    import eeg.extraction.feasibility as feasibility
    import eeg.extraction.sd_epoch_floor as shared

    for module in (feasibility, shared):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        imported = [
            node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        ] + [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
        assert not any("analysis" in name for name in imported), imported
