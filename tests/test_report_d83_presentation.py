"""D-83 / contribution-4 presentation items: figures, run accounting, wording, glossary, registry.

Presentation only: nothing here computes a statistic; every number is read from saved output.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from eeg.reports import explanatory_figures, primary_results_text as prt, svg
from eeg.reports.contracts import ORDINARY_REPORT_POLICY_ID
from eeg.reports.decision_index import load_decision_registry
from eeg.reports.formatting import display_units
from eeg.reports.policies import report_policy
from eeg.reports.report_text import GLOSSARY_TERMS
from eeg.reports.table_wording import apply_table_wording

D83_TEXT = (
    "The extra robustness checks run the same way as the main tests: on all 24 tests, each recording "
    "separately, and on the reversal-pair means wherever the main test switched to them. They decide "
    "nothing. Two descriptive additions are kept: the \"Reading\" column in the live-minus-card table, "
    "naming which of the three cases (pure folding, both, genuine signal) each row looks like from its "
    "intervals; and one sentence naming any test where the rank-based check disagrees with the main test."
)

# Clarification, issue #2 comment 6533998425 (human researcher, 2026-10-30, PM option "A").
D83_CLARIFICATION = (
    "ANOVA and Friedman also switch to the 12 reversal-pair means wherever the main test for that "
    "component on that recording switched. The slice-level mixed model works on individual 10-second "
    "slices rather than per-Run averages, so the pair-means rule does not apply to it."
)


@pytest.mark.tier1
def test_d83_is_in_the_registry_word_for_word_and_listed_in_the_index():
    from eeg.reports.decision_index import build_decision_index

    entry = load_decision_registry()["D-83"]
    assert entry["text"] == D83_TEXT + " " + D83_CLARIFICATION
    # D-149 (option C) doubles the tests the robustness checks mirror (48), so it amends D-83.
    assert entry["text_status"] == "recorded" and entry["amended_by"] == ["D-149"]
    assert "**" not in entry["text"]
    built = build_decision_index({"all.md": "D-83"})
    assert "D-83" in built["decision_index.md"]


@pytest.mark.tier1
def test_figure_2_draws_physical_fold_points_arrows_and_labels():
    svg_text = explanatory_figures.aliasing_picture("id", {"policy_id": "p"})
    for label in ("90 Hz → 35 Hz", "120 Hz → 5 Hz", "180 Hz → 55 Hz", "240 Hz → 10 Hz"):
        assert label in svg_text, label
    assert "fold 62.5" in svg_text and "fold 125" in svg_text and "fold 250" in svg_text
    assert "0–360" in svg_text
    ticks = {int(t) for t in re.findall(r'text-anchor="middle" font-family="system-ui, sans-serif" font-size="10">(\d+)</text>', svg_text)}
    assert {0, 50, 100, 350} <= ticks
    assert "(stays)" in svg_text  # SD-card 72-120 Hz are not folded


@pytest.mark.tier1
def test_coordinate_figure_ticks_are_round():
    assert svg.round_axis_ticks(62.5) == [0.0, 10.0, 20.0, 30.0, 40.0, 50.0, 60.0]
    assert svg.round_axis_ticks(125.0) == [0.0, 25.0, 50.0, 75.0, 100.0, 125.0]


def _counts(**kw):
    base = {"expected_count": 24, "attempted_count": 24, "accepted_count": 24, "repeated_count": 0, "excluded_count": 0}
    return {**base, **kw}


@pytest.mark.tier1
def test_one_press_campaign_reads_24_attempted_24_accepted():
    counts = _counts()
    text = prt.data_accounting_sentence(counts, prt.classify_data_accounting_case(counts))
    assert text.startswith("24 Runs were expected, 24 attempted, 24 accepted and 0 repeated")
    assert "at least one" not in text


@pytest.mark.tier1
def test_repeats_are_stated_with_saved_reason_or_an_honest_absence():
    counts = _counts(attempted_count=26, repeated_count=2, excluded_count=2)
    case = prt.classify_data_accounting_case(counts)
    with_reason = prt.data_accounting_sentence(counts, case, ["Run 7: saturated channel", "Run 9: marker missing"])
    assert "24 Runs were expected, 26 attempted, 24 accepted and 2 repeated" in with_reason
    assert "Run 7: saturated channel; Run 9: marker missing" in with_reason
    without = prt.data_accounting_sentence(counts, case, None)
    assert "does not state why" in without
    for text in (with_reason, without, *prt.DATA_ACCOUNTING_TEXT.values()):
        assert "at least one" not in text


@pytest.mark.tier1
def test_leave_one_run_out_pair_label_uses_runs_and_en_dash():
    _, rows, _ = apply_table_wording(
        "influence-summary",
        ["Component", "Stream", "Full Δ (dB)", "Omission range (dB)", "Max |change| (dB)", "Sign changed", "Most influential Run"],
        [["F", "SD", 1.0, [0.9, 1.1], 0.1, False, "run_001+run_002"]],
        None,
    )
    assert rows[0][-1] == "Runs 1–2"
    _, rows, _ = apply_table_wording("other", ["A"], [["run_003+run_004"]], None)
    assert rows[0][0] == "Runs 3–4"


@pytest.mark.tier1
def test_units_are_dB_microvolt_squared():
    assert display_units("Colour: dB uV^2; PSD dB uV^2/Hz; 5 uV") == "Colour: dB µV²; PSD dB µV²/Hz; 5 µV"


@pytest.mark.tier1
def test_glossary_entries_are_short_capitalised_single_sentences_and_cover_the_new_terms():
    terms = {term: meaning for term, meaning in GLOSSARY_TERMS}
    for needed in ("Live stream", "SD card", "Safe control rate", "Difference of differences", "Minimum detectable amplitude", "Welch's method"):
        assert needed in terms, needed
    for term, meaning in terms.items():
        assert term[0].isupper() or term[0] in "dg", term
        assert meaning[0].isupper(), term
        assert meaning.endswith(".") and meaning.count(". ") == 0, term


@pytest.mark.tier1
def test_appendix_figure_captions_say_live_stream_and_recording_not_wireless_pathway():
    policy = report_policy(ORDINARY_REPORT_POLICY_ID)
    figures = policy["svg_policy"]["publication_visualizations"]["figures"]
    blob = " ".join(" ".join(str(v) for v in caption.values()) for caption in figures.values())
    assert not re.search(r"wireless|pathway|bluetooth|frozen hierarchy|uV\^2", blob, re.IGNORECASE)
    assert "OpenBCI radio link" in figures["publication_cyton_daisy_phase"]["limitation"]
    source = (Path(__file__).resolve().parents[1] / "eeg" / "reports" / "appendix_figures.py").read_text(encoding="utf-8")
    for stale in ("SD and Wireless", "pathway-specific", "pathway diagnostics"):
        assert stale not in source


@pytest.mark.tier1
def test_primary_t_equation_states_the_pair_means_case():
    from eeg.reports.scientific_report import EQUATIONS

    equation = EQUATIONS["primary_t_test"]
    for form in ("plain", "tex", "markdown"):
        assert "n = 12" in equation[form] or "n=12" in equation[form], form
        assert "11" in equation[form] and "23" in equation[form], form
