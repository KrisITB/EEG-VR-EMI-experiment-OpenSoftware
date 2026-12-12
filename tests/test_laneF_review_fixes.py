"""Stats-review fixes S6-S9: leave-one-out schema, shared-axis figure, failed checks, evaluable."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from eeg.analysis import contracts as analysis_contracts
from eeg.reports import appendix_figures
from eeg.reports import contracts as report_contracts
from eeg.reports.contracts import ReportError
from eeg.reports.results_summary import leave_one_out_sentence
from eeg.testing import expectations

pytestmark = pytest.mark.tier1

KEY = "components/c1/leave_one_run_out_primary.v2.json"


def test_schema_version_is_v2_and_pinned_between_stages() -> None:
    assert analysis_contracts.LEAVE_ONE_OUT_SCHEMA_VERSION.endswith(".v2")
    assert (
        report_contracts.LEAVE_ONE_OUT_SCHEMA_VERSION
        == analysis_contracts.LEAVE_ONE_OUT_SCHEMA_VERSION
    )


def test_analysis_writes_the_current_schema_string() -> None:
    from eeg.analysis import scientific_service

    source = Path(scientific_service.__file__).read_text(encoding="utf-8")
    assert '"schema_version": LEAVE_ONE_OUT_SCHEMA_VERSION' in source
    assert "run_level_leave_one_run_out.v1" not in source


def test_older_schema_helper() -> None:
    cur = report_contracts.LEAVE_ONE_OUT_SCHEMA_VERSION
    assert report_contracts.leave_one_out_older_schema({"schema_version": cur}) is None
    assert report_contracts.leave_one_out_older_schema({}) is None  # missing artifact is not "older"
    assert "run_level_leave_one_run_out.v1" in report_contracts.leave_one_out_older_schema(
        {"schema_version": "experiment1_run_level_leave_one_run_out.v1"}
    )
    assert report_contracts.leave_one_out_older_schema({"omissions": []}) == "unversioned"


def test_report_sentence_names_older_schema_not_unavailable() -> None:
    text = leave_one_out_sentence([["c", "SD", None]], {"c1": "x.v1"})
    assert "older schema" in text and "x.v1" in text and "unavailable" not in text
    assert "unavailable" in leave_one_out_sentence([["c", "SD", None]], {})
    assert "sensitivity to omitting" in leave_one_out_sentence([["c", "SD", 1.0]], {})


def _authority(tmp_path: Path, payload: dict) -> dict:
    path = tmp_path / "loo.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return {"artifacts": {KEY: {"path": path, "source_file": KEY}}}


def test_appendix_figure_refuses_older_schema_explicitly(tmp_path) -> None:
    authority = _authority(
        tmp_path, {"schema_version": "experiment1_run_level_leave_one_run_out.v1", "omissions": []}
    )
    with pytest.raises(ReportError) as info:
        appendix_figures._influence_figures(authority, "r1")
    assert "older schema" in info.value.message


def _rows(n: int) -> list[dict]:
    return [{"omitted_unit_id": str(i), "mean_difference_db": 1.0 + 0.01 * i} for i in range(n)]


def test_pair_rows_plot_between_their_two_runs_and_caption_names_both_bases(tmp_path) -> None:
    assert list(appendix_figures.omission_x_positions(12)) == [2 * k - 0.5 for k in range(1, 13)]
    assert list(appendix_figures.omission_x_positions(24)) == list(range(1, 25))
    authority = _authority(
        tmp_path,
        {
            "schema_version": report_contracts.LEAVE_ONE_OUT_SCHEMA_VERSION,
            "full_24_run_primary": {"sd": {"mean_difference_db": 1.0}, "wireless": {"mean_difference_db": 1.0}},
            "omissions_by_recording": {"sd": _rows(12), "wireless": _rows(24)},
        },
    )
    (chart, svg), = appendix_figures._influence_figures(authority, "r1")
    assert "n=24 or 12 pair means" in chart["caption"]["limitation"]
    assert "n=24 primary decision" not in chart["caption"]["limitation"]
    assert svg.lstrip().startswith("<?xml") or "<svg" in svg


def test_failed_is_every_check_not_pass_or_skipped() -> None:
    checks = [
        {"check_id": "a", "status": "pass"},
        {"check_id": "b", "status": "skipped"},
        {"check_id": "c", "status": "fail"},
        {"check_id": "d", "status": "error"},
        {"check_id": "e", "status": "not_evaluable"},
    ]
    assert expectations._failed_check_ids(checks) == ["c", "d", "e"]


@pytest.mark.parametrize(
    "status,expected",
    [
        ("complete", True),
        ("exact_zero_variance_positive", True),
        ("exact_zero_variance_negative", True),
        ("exact_zero_variance_null", True),
        ("not_evaluable", False),
    ],
)
def test_zero_variance_statuses_are_evaluable_as_in_the_analysis(status, expected) -> None:
    pathway = {"status": status, "evaluable": expected, "differences_db": [1.0] * 24}
    assert expectations._pathway_evaluable(pathway) is expected
    assert expectations._pathway_evaluable({"status": "complete", "differences_db": []}) is False


def test_expected_omission_count_is_cross_checked_against_primary_basis() -> None:
    primary = {"sd": {"n_runs": 12}, "wireless": {"n_runs": 24}}
    assert expectations._omission_basis_matches_primary({"sd": 12, "wireless": 24}, primary)
    assert not expectations._omission_basis_matches_primary({"sd": 24, "wireless": 24}, primary)
    assert expectations._omission_basis_matches_primary({"sd": 12}, {})  # no saved n_runs: nothing to compare
