"""PM first review of the report render (2026-10-30), item 2 "Render fixes".

Presentation-only checks: reading order, names, wording and the single copy of each table.
Nothing here computes a statistic; every number is read from the saved analysis.
"""

from __future__ import annotations

import re
from html import unescape
from pathlib import Path

import pytest

from eeg.reports import d78_view
from eeg.reports.section_blocks import resolve_blocks
from eeg.reports.table_wording import apply_table_wording


@pytest.mark.tier1
def test_section_blocks_print_in_the_declared_order_and_never_drop_an_item():
    section = {
        "availability": "available",
        "subsections": [{"title": "S0"}, {"title": "S1"}],
        "paragraphs": ["P0", "P1"],
        "tables": [{"table_id": "t-a"}, {"table_id": "t-b"}],
        "blocks": [{"table": "t-b"}, {"subsection": 1}, {"figure": "fig-2"}, {"paragraph": 1}],
    }
    order = resolve_blocks(section, ["fig-1", "fig-2"])
    kinds = [(kind, payload.get("title") or payload.get("table_id") if isinstance(payload, dict) else payload) for kind, payload in order]
    assert kinds[:4] == [("table", "t-b"), ("subsection", "S1"), ("figure", "fig-2"), ("paragraph", "P1")]
    # everything not named is still printed, once, afterwards
    assert sorted(str(payload.get("title") or payload.get("table_id")) if isinstance(payload, dict) else str(payload) for _, payload in order) == sorted(
        ["S0", "S1", "P0", "P1", "t-a", "t-b", "fig-1", "fig-2"]
    )


@pytest.mark.tier1
def test_table_wording_uses_live_stream_sd_card_and_recording_everywhere():
    columns, rows, notes = apply_table_wording(
        "friedman-summary", ["Component", "Stream", "p"], [["x", "SD", 0.1], ["y", "Wireless", 0.2]], ["Wireless rows."]
    )
    assert columns == ["Component", "Recording", "p"]
    assert [row[1] for row in rows] == ["SD card", "Live stream"]
    assert notes == ["live stream rows."]
    columns, _, _ = apply_table_wording("x", ["Wireless gain", "Recording path", "Pathway"], [], None)
    assert columns == ["Live-stream gain", "Recording", "Recording"]


@pytest.mark.tier1
def test_table_17_loses_status_and_table_25_is_three_decimals_yes_no_run_n():
    columns, rows, _ = apply_table_wording("fdr-map-summary", ["Scan of", "Status"], [["SD card", "Complete"]], None)
    assert columns == ["Scan of"] and rows == [["SD card"]]
    columns, rows, _ = apply_table_wording(
        "influence-summary",
        ["Component", "Stream", "Full Δ (dB)", "Omission range (dB)", "Max |change| (dB)", "Sign changed", "Most influential Run"],
        [["F", "SD", 29.54621, [29.5436, 29.5491], 0.0029, True, "run_009"]],
        None,
    )
    assert columns[1] == "Recording"
    assert rows == [["F", "SD card", "29.546", "[29.544, 29.549]", "0.003", "Yes", "Run 9"]]


@pytest.mark.tier1
def test_compatible_interference_label_is_exactly_the_upper_end_of_the_two_sided_interval():
    assert d78_view.UPPER_END_LABEL.endswith("upper end of the two-sided 95% interval (dB)")
    # stats-review S2: the rows carry the committed registry's declared-rate targets (not the nominal
    # 10 and 20 Hz), so the near-null caveat is exercised where the declared rates put it.
    from eeg.analysis.components import build_component_registry

    registry = build_component_registry()
    sd = {c["component_id"]: c["aliases_hz"]["sd"] for c in registry["components"]}
    rows = [
        {"family_id": "H2a.2", "component_id": "condition_120_h2", "active_condition_hz": 120, "status": "evaluable",
         "upper_confidence_bound_db": 0.04, "mda_status": "evaluable", "minimum_detectable_amplitude_uv": 3771.889,
         "mda_target_hz": sd["condition_120_h2"]},
        {"family_id": "H2a.3", "component_id": "condition_90_h3", "active_condition_hz": 90, "status": "evaluable",
         "upper_confidence_bound_db": 5.1, "mda_status": "evaluable", "minimum_detectable_amplitude_uv": 704.104,
         "mda_target_hz": sd["condition_90_h3"]},
        {"family_id": "H1", "component_id": "condition_72_h1", "active_condition_hz": 72, "status": "evaluable",
         "upper_confidence_bound_db": 29.0, "mda_status": "evaluable", "minimum_detectable_amplitude_uv": 0.438,
         "mda_target_hz": sd["condition_72_h1"]},
    ]
    assert sd["condition_120_h2"] != 10.0 and sd["condition_90_h3"] != 20.0
    table = d78_view.d82c_table({"rows": rows}, registry)
    assert table["rows"][0][2] == d78_view.UPPER_END_LABEL
    assert len(table["notes"]) == 1, "the two notes are merged into one"
    assert "0.7–3.8 mV" in table["notes"][0] and "practically blind" in table["notes"][0]


def _render(tmp_path: Path) -> tuple[str, str, str]:
    from eeg.reports import OrdinaryReportConfig, generate_ordinary_report
    from tests.test_wave3a_reporting_provenance import seed_ordinary_analysis

    analysis = seed_ordinary_analysis(tmp_path)
    result = generate_ordinary_report(analysis.name, OrdinaryReportConfig(tmp_path / "data"))
    read = lambda name: Path(result.path, name).read_text(encoding="utf-8")  # noqa: E731
    return read("report.md"), unescape(read("report.html")), read("report_appendix.md")


@pytest.mark.tier1
def test_rendered_report_item2_fixes(tmp_path: Path):
    md, html, appendix = _render(tmp_path)
    # 1: the family structure is stated correctly everywhere
    assert "six families of four" not in md.lower() and "Six families of four" not in html
    assert "one per harmonic and recording" in md
    # 3b: Figure 4 (the flow diagram) opens section 5, before the first box
    section5 = md[md.index("## 5. How the analysis works"):md.index("## 6. Results")]
    assert section5.index("Figure 4.") < section5.index("### Worked example")
    assert "In the equation below" not in md
    # 5: Table 4 no longer carries the mixed live/SD control column
    assert "| Refresh condition | Harmonic order | Physical component | Live-stream recorded coordinate | SD-card recorded coordinate |" in md
    # 8: results order
    results = md[md.index("## 6. Results"):md.index("## 7. Robustness")]
    # (the seeded fixture has no six-family tables; the real C2 render was checked by hand)
    tokens = (
        "### Components not supported", "### Where the tests were insensitive", "### Mains-frequency context",
        "The tables below scan every channel", "Cluster-permutation summary", "Pointwise false-discovery-rate summary",
    )
    positions = [results.index(token) for token in tokens]
    assert positions == sorted(positions)
    assert all(results.rindex(figure) < positions[3] for figure in re.findall(r"\*\*Figure \d+\.", results))
    # 9: the insensitivity paragraph appears once
    assert md.count("Where the test could barely detect anything") == 1
    # 6: stale robustness text is gone and the calibration is cited
    for stale in ("uncharacterised", "conjunction", "D-36", "(Section 8"):
        assert stale not in md
    assert md.count("### Epoch-level mixed model") == 1
    assert "How the error rates and power were simulated" in md  # pm574 A1: described, not a path
    # 7, 10: the three-forms table and the mixed-model table are in Appendix A only
    assert "The same tests on three forms of the data" not in md
    assert "Mixed-model component summary" not in md and "Mixed-model component summary" in appendix
    assert "Leave-one-Run-out influence summary" not in appendix and "Repeated-measures analysis of variance summary" not in appendix
    # 11: pipeline banner line
    from eeg.reports.scientific_report import PIPELINE_MARKING

    assert "these verdicts say nothing about power" in PIPELINE_MARKING["full_text"]
    # 12: names
    assert not re.search(r"\|\s*(Stream|Recording path|Pathway)\s*\|", md)
    assert "sd card" not in md
    # 13: every main-text figure caption says what to look for
    for caption in re.findall(r"\*\*Figure \d+\..*", md):
        assert "What to look for" in caption, caption[:80]
    # 19, 20
    assert "bench wiring record" in md and "current tracked setup authority" not in md
    assert "docs.openbci.com/" in md  # schemeless: the offline guard forbids internet URL literals
    # 21: the HTML Contents links resolve
    ids = set(re.findall(r'id="([^"]+)"', html))
    assert all(target in ids for target in re.findall(r'<a[^>]+href="#([^"]+)"', html))


# ---------------------------------------------------------------------------
# Thesis lane (PM rulings 4a-4d, F5): saved reading, rank-check disagreements,
# merged mixed-model text, ANOVA/Friedman note, per-recording template columns.
# ---------------------------------------------------------------------------

def _dod(difference_ci, card_ci, reading):
    return {"by_form": {"raw": {"tests": {"condition_72_h1": {
        "status": "complete", "beside_family_id": "H2a.1", "active_condition_hz": 72,
        "live_target_hz": 53.0, "mean_live_rise_db": 2.0, "mean_card_rise_db": 0.1,
        "mean_difference_db": 1.9, "confidence_interval_95_db": difference_ci, "p_value": 0.001,
        "card_rise_confidence_interval_95_db": card_ci, "card_rise_ci_basis": "24_run",
        "reading_rule_id": "experiment1_card_rise_ci_reading.v1", "reading": reading,
    }}}}}


@pytest.mark.tier1
@pytest.mark.parametrize(
    "reading, expected",
    [
        ("folding", "folding"),
        ("both", "both"),
        ("genuine signal", "genuine signal"),
        ("card larger", "card larger"),
        ("folding: card lower", "folding: card lower"),
        (None, "—"),
    ],
)
def test_table_14_prints_the_saved_reading_and_the_card_rise_interval(reading, expected):
    table, _ = d78_view.difference_of_differences_table(_dod([1.0, 3.0], [-0.2, 0.4], reading))
    assert table["columns"][-2:] == ["SD-card rise 95% confidence interval (dB)", "Reading"]
    assert table["rows"][0][-2:] == ["[-0.20, 0.40]", expected]


@pytest.mark.tier1
def test_table_14_note_states_the_rule_is_a_description_and_no_ratio_cutoffs_remain():
    table, _ = d78_view.difference_of_differences_table(_dod([1.0, 3.0], [-0.2, 0.4], "folding"))
    note = table["notes"][0]
    assert "not a further test" in note
    assert "folding: card lower" in note
    assert "fourth description of folding" in note
    assert "wholly below zero" in note
    for phrase in ("includes zero", "above zero", "below zero"):
        assert phrase in note
    assert "10%" not in note and "90%" not in note
    assert not hasattr(d78_view, "READING_FLAT_SHARE") and not hasattr(d78_view, "READING_EQUAL_SHARE")
    assert not hasattr(d78_view, "reading_label")


@pytest.mark.tier1
def test_rank_check_disagreements_are_named_or_none():
    empty = {"alpha": 0.05, "disagreements": [], "families_not_compared": []}
    text = d78_view.rank_check_disagreement_paragraph(empty)
    assert "Holm 5% level: none." in text and "Every family was compared." in text
    saved = {
        "alpha": 0.05,
        "disagreements": [{
            "family_id": "H2a.1", "component_id": "condition_72_h1", "recording": "wireless",
            "primary_verdict": "reject_h0", "rank_check_verdict": "fail_to_reject_h0",
            "rank_check_holm_adjusted_p": 0.0731,
        }],
        "families_not_compared": [{"family_id": "H2b.3", "reason": "not_evaluable"}],
    }
    text = d78_view.rank_check_disagreement_paragraph(saved)
    for part in ("H2a.1", "72 Hz", "live stream", "0.073", "supported", "not supported", "H2b.3", "not evaluable"):
        assert part in text
    assert "none" not in text.split("level:")[1].split(".")[0]


@pytest.mark.tier1
def test_mixed_model_text_is_one_paragraph_with_the_ruled_wording():
    from eeg.reports import results_summary
    from eeg.reports.primary_results_text import mixed_model_exploratory_subsection

    status = results_summary._lmm_status_paragraph(
        {"model_count": 12, "complete_model_count": 0, "warning_count": 0, "flagged_models": []},
        {},
    )
    paragraphs = mixed_model_exploratory_subsection(status)["paragraphs"]
    joined = " ".join(paragraphs)
    assert "wireless recording" not in joined and "reserve" not in joined
    assert "owns no Reject H0" not in joined and "Fail to reject H0" not in joined
    assert "rescue or reverse" in joined and "the live stream" in joined
    merged = [p for p in paragraphs if "predefined linear mixed model" in p]
    assert len(merged) == 1 and "exploratory, additional analysis" in merged[0]
    assert "owns no" not in results_summary.LMM_EXPLORATORY_SENTENCE


@pytest.mark.tier1
def test_robustness_sample_sentence_is_true_for_both_bases():
    from eeg.reports.results_summary import _robustness_sample_sentence

    assert _robustness_sample_sentence(["24_run", "24_run"]).startswith("Wilcoxon rows use the 24 Runs.")
    mixed = _robustness_sample_sentence(["24_run", "reversal_pair_means"])
    assert "24 Runs" in mixed and "12 pair means" in mixed
    assert "12 reversal-pair means" in _robustness_sample_sentence(["reversal_pair_means"])
    for bases in (["24_run"], ["reversal_pair_means"], ["24_run", "reversal_pair_means"]):
        text = _robustness_sample_sentence(bases)
        assert "ANOVA and Friedman" in text and "Friedman rows use the 24 Runs" not in text


@pytest.mark.tier1
def test_same_target_position_note_names_the_identical_rows():
    from eeg.reports import results_summary

    note = results_summary.SAME_TARGET_POSITION_NOTE
    assert "same target position on the same recording" in note.replace("whose target position is the same on the same recording", "same target position on the same recording")
    assert "identical" in note and "80 Hz 3rd harmonic" in note and "120 Hz 2nd harmonic" in note
