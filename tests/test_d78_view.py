"""The reader-facing view of the saved six-family results reads, never recomputes."""

from __future__ import annotations

from eeg.reports import d78_view, explanatory_figures
from eeg.reports.validation import validate_svg


def _test(rate, effect, **extra):
    return {
        "active_condition_hz": rate,
        "target_hz": 35.0,
        "control_conditions_hz": [120],
        "mean_difference_db": effect,
        "confidence_interval_95_db": [effect - 0.2, effect + 0.2],
        "analysis_basis": "reversal_pair_means" if extra.pop("pairs", False) else "24_run",
        "run_order_check": {"tripped": False, "lag1_autocorrelation": {"r": -0.1}, "trend": {"p_value": 0.4}},
        **extra,
    }


def _confirmatory():
    tests = {"condition_72_h1": _test(72, 1.0), "condition_90_h1": _test(90, -0.3, pairs=True)}
    family = {
        "decisions": {"condition_72_h1": "reject_h0", "condition_90_h1": "fail_to_reject_h0"},
        "adjusted_p_values": {"condition_72_h1": 0.001, "condition_90_h1": 1.0},
    }
    return {"by_form": {"raw": {"tests": {"H1": tests}, "families": {"H1": family}}}}


def test_family_table_has_one_row_per_rate_with_verdict_and_basis():
    table = d78_view.family_table(_confirmatory(), "H1")
    assert [row[0] for row in table["rows"]] == ["72", "90"]
    assert table["rows"][0][-2:] == ["Supported", "24 Runs"]
    assert table["rows"][1][-2:] == ["Not supported", "12 pair means"]
    assert d78_view.family_table(_confirmatory(), "H2a.1") is None


def test_one_sentence_per_component_not_supported_and_none_for_supported():
    sentences = d78_view.not_supported_sentences(_confirmatory())
    assert len(sentences) == 1 and sentences[0].startswith("H1, 90 Hz")
    assert "not supported" in sentences[0]


def test_d82c_table_puts_bound_beside_minimum_detectable_amplitude():
    rows = [
        {
            "family_id": "H1", "active_condition_hz": 72, "status": "evaluable",
            "upper_confidence_bound_db": 1.234, "mda_status": "evaluable",
            "minimum_detectable_amplitude_uv": 0.0123,
        }
    ]
    table = d78_view.d82c_table({"rows": rows, "interpretation": "A non-significant test does not show that a refresh rate is safe."})
    first = table["rows"][0]
    assert first[:2] == ["H1", "SD card"] and first[3] == "1.23"
    assert table["rows"][1][3] == "0.012"
    assert "safe" in table["notes"][0]


def test_difference_of_differences_lists_only_clean_card_positions():
    dod = {"by_form": {"raw": {"tests": {
        "condition_72_h1": {
            "status": "complete", "beside_family_id": "H2a.1", "active_condition_hz": 72,
            "live_target_hz": 53.0, "mean_live_rise_db": 2.0, "mean_card_rise_db": 0.0,
            "mean_difference_db": 2.0, "confidence_interval_95_db": [1.0, 3.0], "p_value": 0.001,
            "card_rise_confidence_interval_95_db": [-0.3, 0.3], "reading": "folding",
        },
        "condition_72_h3": {
            "status": "not_applicable_card_not_clean_at_position", "beside_family_id": "H2a.3",
            "active_condition_hz": 72, "live_target_hz": 34.0,
        },
    }}}}
    table, skipped = d78_view.difference_of_differences_table(dod)
    assert len(table["rows"]) == 1 and table["rows"][0][-2:] == ["[-0.30, 0.30]", "folding"]
    assert skipped and "not screened clean" in skipped[0]


def test_slice_dependence_table_prints_effective_slices():
    cell = {"status": "complete", "lag1_autocorrelation": 0.03, "icc_between_runs": 0.32,
            "effective_independent_slices_total": 73.0, "nominal_slices_total": 2304}
    table = d78_view.slice_dependence_table({"components": {"condition_72_h1": {"sd": cell, "wireless": cell}}})
    assert table["rows"][0][-2:] == ["73", "2304"]


def test_teaching_diagrams_are_valid_svg_with_identity_and_no_data():
    model = {"report_id": "report_test_001"}
    charts = explanatory_figures.build_explanatory_charts(model)
    assert {chart["chart_id"] for chart, _ in charts} == {
        "aliasing_folding_picture", "live_stream_construction", "analysis_flow_diagram",
    }
    for chart, svg in charts:
        assert chart["data"] == []
        validate_svg(chart, svg)
