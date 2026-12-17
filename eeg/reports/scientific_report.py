"""Fixed, result-independent Experiment 1 scientific-report policy.

This module owns the small report "CMS": a reviewed narrative and a stable
layout into which :mod:`eeg.reports.results_summary` projects saved values.
Nothing here fits a model, recomputes a statistic, or chooses wording from an
observed effect direction.
"""

from __future__ import annotations

from copy import deepcopy

from . import polish
from .contracts import ORDINARY_REPORT_POLICY_ID
from .formatting import count_noun
from .placeholders import (
    CAP_AND_WIRING_SOURCE,
    detail_missing,
    from_pre_run_record,
    set_at_freeze,
)
from eeg.run_count import MAIN_DECISION_MINIMUM_RUNS, decisions_issued_for, descriptive_only_label

from .report_structure import REPORT_STRUCTURE
from .report_text import (
    ROBUSTNESS_NARRATIVE,
    BACKGROUND,
    IMPLICATIONS,
    SIMULATED_RUN_COUNT,
    analysis_content,
    appendix_sections,
    experiment_content,
    four_test_wording,
    six_family_wording,
    per_family_calibration_sentence,
    reading_guide,
    run_wording,
    summary_paragraphs,
)
from .sensitivity_table import (
    SENSITIVITY_TABLE_LIMITATIONS_CITATION,
    SENSITIVITY_TABLE_METHODS_PARAGRAPH,
)


def indefinite_article(number: object) -> str:
    """pm574 A5: "An" before a number said with a vowel sound (8, 11, 18, 80...), else "A"."""

    text = str(number)
    return "An" if text.startswith("8") or text in {"11", "18"} else "A"


def study_title(run_count: int | None = None) -> str:
    runs = run_wording(run_count).runs
    return (
        "Refresh-Rate-Related Electrical Interference in Dual-Path OpenBCI "
        f"Recordings: {indefinite_article(runs)} {runs}-Run Phantom Study"
    )


STUDY_TITLE = study_title()

PIPELINE_MARKING = {
    "full_text_version": "pipeline_test_non_scientific_text.v3",
    "full_text": (
        "PIPELINE TEST — SYNTHETIC / NON-SCIENTIFIC DATA\n\n"
        "This report validates software flow using synthetic/test data. "
        "It must not be used for scientific inference.\n\n"
        "Synthetic component strengths are set by the emulator, not the modelled strengths in the "
        "power simulation, so these verdicts say nothing about power."
    ),
    "compact_text_id": "pipeline_test_non_scientific_compact.v2",
    "compact_text": "PIPELINE TEST — SYNTHETIC / NON-SCIENTIFIC DATA",
}

# the same pipeline-test marking for real technical-validation recordings. The
# headset-placement line is appended at build time from the saved placement confirmation.
PIPELINE_MARKING_TECHNICAL_VALIDATION_ID = "pipeline_test_technical_validation_d84_v1"
PIPELINE_MARKING_TECHNICAL_VALIDATION = {
    "full_text_version": "pipeline_test_technical_validation_text.v1",
    "full_text": (
        "PIPELINE TEST — TECHNICAL-VALIDATION RECORDINGS (D-84), NOT A RESULT\n\n"
        "This report checks the software flow on real recordings made for technical validation. "
        "It is never cited as a result and must not be used for scientific inference."
    ),
    "compact_text_id": "pipeline_test_technical_validation_compact.v1",
    "compact_text": "PIPELINE TEST — TECHNICAL-VALIDATION RECORDINGS (D-84), NOT A RESULT",
}

FRONT_MATTER = {
    "question_title": "Research question and confirmatory rule",
    "question": (
        "Does changing the Meta Quest 2 display refresh rate among 72, 80, 90, and "
        "120 Hz produce corresponding changes in the electrical interference recorded "
        "by the OpenBCI system, and do those changes appear at the frequencies predicted "
        "for the 250-samples-per-second SD-card recording and the simultaneous "
        "125-samples-per-second wireless stream?"
    ),
    "confirmatory_rule": (
        "For each refresh rate, the analysis compares the power at the predicted frequency "
        "with the headset at that rate against the rates that do not disturb that frequency, "
        "always within one recording (SD card or live stream). The confirmatory tests form four families, "
        "H1, H2a.1, H2a.2 and H2b.2, each with eight tests: the four refresh rates, each on two regions fixed before the data, the "
        "whole head (the average over the 16 channels) and Fp1 and Fp2 (the two electrodes nearest the display); "
        "neither region gates the other; each confirmatory family is corrected on its own (Holm) and keeps its "
        "own 5% false-positive rate. The two third-harmonic families (H2a.3, H2b.3) are exploratory and "
        "decide nothing. Beside each confirmatory test, two one-sided equivalence tests against -3 and +3 dB "
        "are reported (secondary, test by test). The raw data decide; filtered versions are supporting."
    ),
}

#: pm574 A2: (identifier, role, recording, harmonic and where it is read) for the numbered list on
#: the title page, in the preregistration's order and words (Hypotheses).
HYPOTHESIS_ROWS: tuple[tuple[str, str, str, str], ...] = (
    ("H1", "confirmatory", "SD card (250 samples per second)", "1st harmonic, unfolded: at the refresh rate itself"),
    ("H2a.1", "confirmatory", "live stream (125 samples per second)", "1st harmonic, at its predicted folded (aliased) frequency"),
    ("H2a.2", "confirmatory", "live stream (125 samples per second)", "2nd harmonic, at its predicted folded (aliased) frequency"),
    ("H2b.2", "confirmatory", "SD card (250 samples per second)", "2nd harmonic, at its predicted folded (aliased) frequency"),
    ("H2a.3", "exploratory", "live stream (125 samples per second)", "3rd harmonic, at its predicted folded (aliased) frequency"),
    ("H2b.3", "exploratory", "SD card (250 samples per second)", "3rd harmonic, at its predicted folded (aliased) frequency"),
)


def hypothesis_list(run_count: int | None = None) -> list[str]:
    """pm574 A2: RQ1, then each hypothesis family: identifier, recording, harmonic, what is compared,
    the test, and alpha with its correction. Wording only; the tests are those of the analysis."""

    w = run_wording(run_count)
    compared = (
        "per Run, the power at the predicted frequency with the headset at the tested rate minus the "
        "equal-weight mean power (in dB) at the same frequency under the collision-safe other rates, within the "
        "same recording; at each of the four refresh rates (72, 80, 90, 120 Hz) on two regions (whole head; "
        "Fp1 and Fp2), eight tests"
    )
    test = (
        f"one-sided one-sample t test that the mean effect is above zero, on the {w.runs} Runs "
        f"(df = {w.df_runs}), or on the {w.pairs} reversal-pair means (df = {w.df_pairs}) where the Run-order check designates them"
    )
    items = [
        "RQ1. Do the four refresh-rate conditions produce condition-specific spectral responses at the "
        "fundamental and harmonic frequencies predicted for each of the two recordings?"
    ]
    for family_id, role, recording, harmonic in HYPOTHESIS_ROWS:
        decides = (
            "it decides" if decisions_issued_for(w.runs)
            else descriptive_only_label(w.runs)  # the existing label (code reuse)
        )
        alpha = (
            f"5% per family, Holm's correction over the family's eight tests; {decides}"
            if role == "confirmatory"
            else "reported with unadjusted p values and Holm-adjusted p values beside them; in no confirmatory family, decides nothing"
        )
        items.append(
            f"{family_id} ({role}). Recording: {recording}. Harmonic: {harmonic}. Compared: {compared}. "
            f"Test: {test}. Alpha and correction: {alpha}."
        )
    return items


#: pm574: the simulation subsection's wording for an analysis saved under an older family scope
#: (pre-D-178 six families, or the four-test whole-head families), whose quoted figures come from
#: that scope's own simulation; the current scope's numbers are not restated for it.
LEGACY_SIMULATION_PARAGRAPH = (
    "The error rates and power figures quoted in this report come from computer simulations of the whole "
    "analysis under assumed noise levels, fixed before the Main experiment; the simulations were of "
    "24-Run campaigns, and each quoted figure is stated where it is used."
)


def _legacy_scope(value: object) -> object:
    """The current policy without the two blocks that describe the current family scope in full: the
    title-page hypothesis list (pm574 A2) and the simulation subsection's numbers (pm574 A1)."""

    if isinstance(value, dict):
        out = {k: _legacy_scope(v) for k, v in value.items() if not (k == "hypotheses")}
        if out.get("title") == "How the error rates and power were simulated":
            out["paragraphs"] = [LEGACY_SIMULATION_PARAGRAPH]
        return out
    if isinstance(value, list):
        return [_legacy_scope(item) for item in value]
    return value


def front_matter(run_count: int | None = None) -> dict:
    """The front matter; for a planned count other than 24 the confirmatory rule does not claim
    the per-family 5% rate, which was checked by simulation for 24 Runs only (PM pm162, Q3/F9)."""

    runs = run_wording(run_count).runs
    if runs == SIMULATED_RUN_COUNT:
        return {**FRONT_MATTER, "hypotheses": hypothesis_list(runs)}
    rule = FRONT_MATTER["confirmatory_rule"].replace(
        "each confirmatory family is corrected on its own (Holm) and keeps its own 5% false-positive rate.",
        "each confirmatory family is corrected on its own (Holm) at a nominal 5% level; "
        f"{per_family_calibration_sentence(runs)}.",
    )
    return {**FRONT_MATTER, "confirmatory_rule": rule, "hypotheses": hypothesis_list(runs)}


def primary_t_test_equation(run_count: int | None = None) -> dict:
    """The primary t statistic with its sample sizes and degrees of freedom for ``run_count`` Runs."""

    w = run_wording(run_count)
    n, m, dn, dm = w.runs, w.pairs, w.df_runs, w.df_pairs
    # R6: the sample sizes follow the formula as one plain-text clause (\text / <mtext>), the same
    # words as "plain"; separate math tokens for "(df", "or" and "pair means" ran together when the
    # equation was read as text ("n = 2df = 1orn = 1").
    clause = f"with n = {count_noun(n, 'Run')} (df = {dn}) or n = {count_noun(m, 'pair mean')} (df = {dm})"
    return {
        "label": "Primary one-sample t statistic",
        "plain": f"t = D̄ / (s_D / √n), {clause}",
        "tex": rf"t=\frac{{\bar{{D}}}}{{s_D/\sqrt{{n}}}},\quad \text{{{clause}}}",
        "markdown": rf"$t=\frac{{\bar{{D}}}}{{s_D/\sqrt{{n}}}},\quad \text{{{clause}}}$",
        "mathml": (
            "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mi>t</mi><mo>=</mo><mfrac><mover><mi>D</mi><mo>¯</mo></mover><mrow><msub><mi>s</mi><mi>D</mi></msub><mo>/</mo><msqrt><mi>n</mi></msqrt></mrow></mfrac><mo>,</mo><mspace width=\"1em\"/>"
            f"<mtext>{clause}</mtext></math>"
        ),
    }


EQUATIONS = {
    "nyquist_folding": {
        "label": "Nyquist folding",
        "plain": "f_fold(f; f_s) = min_k |f − k f_s|,  0 ≤ f_fold ≤ f_s / 2",
        "tex": (
            r"f_{\mathrm{fold}}(f;f_s)=\min_{k\in\mathbb{Z}}"
            r"\left\lvert f-kf_s\right\rvert,\qquad "
            r"0\leq f_{\mathrm{fold}}\leq \frac{f_s}{2}"
        ),
        "markdown": r"$f_{\mathrm{fold}}(f;f_s)=\min_{k\in\mathbb{Z}}|f-kf_s|,\quad 0\leq f_{\mathrm{fold}}\leq f_s/2$",
        "mathml": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><msub><mi>f</mi><mtext>fold</mtext></msub><mo>(</mo><mi>f</mi><mo>;</mo><msub><mi>f</mi><mi>s</mi></msub><mo>)</mo><mo>=</mo><munder><mo>min</mo><mrow><mi>k</mi><mo>∈</mo><mi>ℤ</mi></mrow></munder><mo>|</mo><mi>f</mi><mo>−</mo><mi>k</mi><msub><mi>f</mi><mi>s</mi></msub><mo>|</mo><mo>,</mo><mspace width=\"1em\"/><mn>0</mn><mo>≤</mo><msub><mi>f</mi><mtext>fold</mtext></msub><mo>≤</mo><mfrac><msub><mi>f</mi><mi>s</mi></msub><mn>2</mn></mfrac></math>",
    },
    "run_level_effect": {
        "label": "Run-level active-minus-control effect",
        "plain": "D_{r,s,c} = P_{r,s,c,active} − (1/K_c) Σ_{k∈C_c} P_{r,s,c,k}",
        "tex": (
            r"D_{r,s,c}=P_{r,s,c,\mathrm{active}}-\frac{1}{K_c}"
            r"\sum_{k\in C_c}P_{r,s,c,k}"
        ),
        "markdown": r"$D_{r,s,c}=P_{r,s,c,\mathrm{active}}-\frac{1}{K_c}\sum_{k\in C_c}P_{r,s,c,k}$",
        "mathml": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><msub><mi>D</mi><mrow><mi>r</mi><mo>,</mo><mi>s</mi><mo>,</mo><mi>c</mi></mrow></msub><mo>=</mo><msub><mi>P</mi><mrow><mi>r</mi><mo>,</mo><mi>s</mi><mo>,</mo><mi>c</mi><mo>,</mo><mtext>active</mtext></mrow></msub><mo>−</mo><mfrac><mn>1</mn><msub><mi>K</mi><mi>c</mi></msub></mfrac><munder><mo>∑</mo><mrow><mi>k</mi><mo>∈</mo><msub><mi>C</mi><mi>c</mi></msub></mrow></munder><msub><mi>P</mi><mrow><mi>r</mi><mo>,</mo><mi>s</mi><mo>,</mo><mi>c</mi><mo>,</mo><mi>k</mi></mrow></msub></math>",
    },
    "primary_t_test": primary_t_test_equation(),
    "minimum_detectable_amplitude": {
        "label": "Minimum detectable amplitude",
        "plain": "A_min = sqrt(P_floor,band) / |G(f)|",
        "tex": r"A_{\min}=\frac{\sqrt{P_{\mathrm{floor,band}}}}{\lvert G(f)\rvert}",
        "markdown": r"$A_{\min}=\frac{\sqrt{P_{\mathrm{floor,band}}}}{|G(f)|}$",
        "mathml": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><msub><mi>A</mi><mtext>min</mtext></msub><mo>=</mo><mfrac><msqrt><msub><mi>P</mi><mtext>floor,band</mtext></msub></msqrt><mrow><mo>|</mo><mi>G</mi><mo>(</mo><mi>f</mi><mo>)</mo><mo>|</mo></mrow></mfrac></math>",
    },
    "lmm_sensitivity": {
        "label": "Epoch-level LMM sensitivity model (one recording at a time)",
        "plain": (
            "Power_dB ~ Condition + TimeWithinRun_centered_min + (1 | Run), "
            "fitted on each recording separately"
        ),
        "tex": (
            r"\mathrm{Power}_{\mathrm{dB}}\sim \mathrm{Condition}"
            r"+\mathrm{TimeWithinRun}_{\mathrm{centered\_min}}"
            r"+(1\mid\mathrm{Run})"
        ),
        "markdown": r"$\mathrm{Power}_{\mathrm{dB}}\sim\mathrm{Condition}+\mathrm{TimeWithinRun}_{\mathrm{centered\_min}}+(1\mid\mathrm{Run})$",
        "mathml": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mtext>Power_dB ~ Condition + TimeWithinRun_centered_min + (1 | Run), fitted on each recording separately</mtext></math>",
    },
}


# (b)/1(c) (review)
# `report_structure.REPORT_STRUCTURE` (the twelve-section manifest recorded from
# PM4 §3 / the, see that module's own docstring) is now the
# single source of order and title for this policy's rendered sections --
# `_SECTION_CONTENT` below supplies each manifest section_id's actual content,
# keyed by that manifest id, and `SECTIONS` is *built* by walking
# `REPORT_STRUCTURE` in its declared order and looking each entry up here. A
# manifest entry with no matching key raises `KeyError` at import time
# (fail-closed) the two can no longer drift apart silently the way the old
# hardcoded list could.
#
# Each entry's own "id" field is the pre-existing (legacy) section id already
# relied on elsewhere in this package (`results_summary.py`'s tables/
# section_paragraphs/section_subsections dicts,
# the SVG/publication-figure section_id references below, and existing tests) --
# kept unchanged so this does not have to touch that wiring. Titles
# are NOT taken from here: the manifest's own title (report_structure.py) is
# authoritative and is applied when `SECTIONS` is built, below.
#
# Two manifest sections ("design", "how-evidence-is-assessed") did not have a
# distinct legacy section before this fix -- they are carved out of the
# subsections of "setup" / "recording-to-measurement" (previously
# "experimental-design-acquisition" / "signal-processing-statistical-methods"
# carried Design's and How-evidence-is-assessed's content as trailing
# subsections of a single combined section). "what-the-recordings-look-like"
# additionally absorbs the former standalone "exploratory-acquisition-context"
# section's content via `merged_ids` (see `report_model.build_report_model`,
# which now looks up each section's tables/paragraphs/subsections under its own
# id *and* any `merged_ids`) -- PM4 §3 names no separate slot for the
# mains-frequency acquisition-context material, and it is squarely descriptive
# "what the recordings look like" content per that section's own PM4 wording.
def _section_content(run_count: int | None = None) -> dict[str, dict]:
    w = run_wording(run_count)
    return {
        "summary": {
            "id": "study-overview",
            "narrative": "",
            "paragraphs": summary_paragraphs(run_count),
        },
        "background": deepcopy(BACKGROUND),
        "experiment": {**experiment_content(run_count), "merged_ids": ["dataset-qc-summary"]},
        "reading-guide": deepcopy(reading_guide(run_count)),
        "how-the-analysis-works": analysis_content(run_count),
        "results": {
            "id": "primary-h1-h3-results",
            "merged_ids": ["spectral-spatial-time-frequency-evidence", "exploratory-acquisition-context"],
            "narrative": (
                "One table per hypothesis family, then the supporting checks, the figures and the maps. "
                "'Not supported' means the test did not show an effect; it never shows that an effect is "
                "absent, and where a test was insensitive the text says so."
            ) if decisions_issued_for(w.runs) else (
                # stats-review F3: below the decision floor no verdict is issued.
                "One table per hypothesis family, then the supporting checks, the figures and the maps. "
                f"No hypothesis decision is issued at {w.runs} Runs (decisions need at least "
                f"{MAIN_DECISION_MINIMUM_RUNS}); every effect is reported descriptively. A small or "
                "uncertain effect never shows that an effect is absent, and where a test was insensitive "
                "the text says so."
            ),
        },
        "robustness": {
            "id": "supporting-robustness-analyses",
            "narrative": ROBUSTNESS_NARRATIVE,
            "subsections": [
                {
                    "title": "Which test is primary, and what each extra check adds",
                    "paragraphs": [
                        f"Primary: the one-sided t test on the Run effects (or the {w.pairs} pair means), "
                        "shown in the results tables. It decides.",
                        "Rank-based check (Wilcoxon signed-rank test with Hodges–Lehmann estimates, a typical "
                        "effect taken from ranks rather than means): repeats the test using ranks instead of "
                        "means, so one extreme Run cannot drive the answer.",
                        "Repeated-measures analysis of variance and Friedman tests: ask whether the four "
                        "refresh rates differ from one another at all, without picking a control. The "
                        "analysis of variance corrects for unequal variances between conditions "
                        "(Greenhouse–Geisser) and reports how much of the variation the refresh rate explains "
                        "(partial η²).",
                        f"Leave-one-Run-out: repeats the estimate {w.runs} times, each time without one Run ({w.df_runs} Runs "
                        f"remain; where a recording uses the {w.pairs} reversal-pair means, the Run's whole pair is "
                        f"dropped and {w.df_pairs} pair means remain), to see whether any single Run controls the result.",
                        "The scans over every channel and frequency (cluster permutation and false-discovery "
                        "rate) and the epoch-level mixed model are exploratory context and issue no decision.",
                    ],
                },
            ],
        },
        "implications": deepcopy(IMPLICATIONS),
    }


# The manifest (report_structure.py) declares twelve sections; Appendices is a
# real thirteenth top-level section this dispatch adds so the appendix is
# linked from the main report rather than left as a wholly separate, unlinked
# `report_appendix.*` document (review). Its
# content stays fixed_text cross-reference prose (no href -- HTML internal
# links must be `#`-anchors only, per `validate_generated_text`), naming the
# appendix's four subsections and the companion filenames by name, in the same
# established style the Reproducibility section already uses to cite
# `report_manifest.json` by name rather than by hyperlink.
#: PM pm446 item 8: the mains-frequency figure's caption in plain words -- what is plotted, why
#: it is shown, and what to look for. Presentation only; the figure itself is unchanged.
MAINS_FREQUENCY_CAPTION: dict = {
    "title": "Mains frequency during the recording (background only)",
    "method": (
        "Each point is one epoch kept for analysis: the median of the mains (power-line) frequency "
        "readings taken during that epoch while the frequency tracker was locked to the mains, close "
        "to 50 Hz. The epochs of each accepted Run sit side by side, in recording order, above that "
        "Run's number. The first panel shows every epoch; the other four show only the epochs "
        "recorded at 72, 80, 90 and 120 Hz."
    ),
    "scope": (
        "It is shown because the power line is the strongest steady electrical interference in the "
        "room and the analysis tracks its frequency. It is background to the results, not a result: "
        "no hypothesis test uses it."
    ),
    "units": "Vertical axis: mains frequency in Hz, ticked every 0.1 Hz (or 0.05 Hz on a narrow range), with the dashed line at the nominal 50 Hz; horizontal axis: accepted Run, every Run labelled.",
    "stream_condition": (
        "What to look for: points that stay close to 50 Hz and look the same in all four refresh-rate "
        "panels (all panels share one vertical scale). A refresh-rate panel that sits apart from the "
        "others would mean the mains frequency differed while the headset ran at that rate."
    ),
    "limitation": "The points from one Run are not independent repeats of the experiment.",
}

_MAINS_FREQUENCY_CAPTION_BEFORE: dict = {"title": "Retained-epoch mains-frequency context", "method": "LOCKED retained-epoch medians in overview and condition panels.", "scope": "Descriptive acquisition context, not a confirmatory outcome.", "units": "Frequency (Hz) by accepted Run position.", "stream_condition": "Overview plus 72, 80, 90, and 120 Hz panels share one y-domain.", "limitation": "Tracker observations are not independent experimental replicates."}


APPENDICES_SECTION_CONTENT: dict = {
    "id": "appendices",
    "narrative": (
        # pm574 A1: the appendices follow in the same PDF; nothing needs a separate file to be understood.
        "The specialist detail behind this report is in three appendices, which follow this section in "
        "the same document: the full methods (including how the error rates and power were simulated), "
        "a glossary, and the data accounting with the provenance of every input (its identifiers and "
        "digests, listed as data in Appendix C)."
    ),
    "paragraphs": [
        "Appendix A: Full methods for specialists. Appendix B: Glossary. "
        "Appendix C: Data accounting and provenance.",
        "Table and figure numbers in the companion appendix document are numbered "
        "independently, starting again from 1 within that document; a table or "
        "figure number cited there is never the same numbering scope as this "
        "report's own Table/Figure numbers.",
    ],
}


def _build_sections(run_count: int | None = None) -> list[dict]:
    """Build the rendered section list by walking the manifest in its declared order.

    Each `report_structure.REPORT_STRUCTURE` entry supplies the authoritative
    order and title; `_section_content` supplies that manifest section_id's
    actual narrative/subsections/paragraphs/equations, keyed by legacy `id` for
    backward-compatible wiring elsewhere in this package. A manifest entry with
    no matching content key raises `KeyError` here, at import time -- this is
    deliberate: the manifest and the renderer cannot silently drift apart.
    """

    section_content = _section_content(run_count)
    sections = []
    for entry in REPORT_STRUCTURE:
        content = section_content[entry["section_id"]]
        section = {"id": content["id"], "title": entry["title"]}
        for key in ("narrative", "subsections", "paragraphs", "equation_ids", "merged_ids"):
            if key in content:
                section[key] = deepcopy(content[key])
        sections.append(section)
    sections.append({"title": "Appendices", **deepcopy(APPENDICES_SECTION_CONTENT)})
    return sections


SECTIONS = _build_sections()


APPENDIX_SECTIONS = appendix_sections()


def publication_figures(run_count: int | None = None) -> dict:
    w = run_wording(run_count)
    return {
        "publication_welch_psd_wireless": {"title": "Live-stream Welch power spectral density", "method": "Average spectrum of each refresh rate, every Run counted equally.", "scope": "Power against frequency on the live stream (125 samples per second, up to 62.5 Hz).", "units": "Frequency (Hz) on the horizontal axis; power spectral density in dB re 1 µV²/Hz on the vertical axis. Dashed lines, coloured by harmonic (blue 1st, green 2nd, orange 3rd) and labelled with the harmonic and its frequency in Hz, mark where that refresh rate's 1st to 3rd harmonics land on this recording after folding (the table named Predefined components and recorded coordinates); a folded line also names the frequency it folds from. The dotted grey line marks 50 Hz mains.", "stream_condition": "What to look for: narrow peaks that sit at different frequencies for different refresh rates. The five panels share one vertical scale, so heights compare between panels. The bottom panel, All conditions, is a display average of the four saved curves (equal weight, averaged in power, shown in dB) on the same scale. Thin purple dotted lines, labelled in Hz, mark the 25 Hz line and the unexplained 31.25 Hz line, the same in every panel. The average is taken over power, not over dB, so a single epoch with very high broadband power can dominate a panel: it lifts the whole curve and can hide the peaks.", "limitation": "Descriptive; it does not replace the tests."},
        "publication_welch_psd_sd": {"title": "SD-card Welch power spectral density", "method": "Average spectrum of each refresh rate, every Run counted equally.", "scope": "Power against frequency on the SD card (250 samples per second, up to 125 Hz).", "units": "Frequency (Hz) on the horizontal axis; power spectral density in dB re 1 µV²/Hz on the vertical axis. Dashed lines, coloured by harmonic (blue 1st, green 2nd, orange 3rd) and labelled with the harmonic and its frequency in Hz, mark where that refresh rate's 1st to 3rd harmonics land on this recording after folding (the table named Predefined components and recorded coordinates); a folded line also names the frequency it folds from. The dotted grey line marks 50 Hz mains.", "stream_condition": "What to look for: narrow peaks at the refresh rate and its multiples, which stay where they are on the SD card. The five panels share one vertical scale, so heights compare between panels. The bottom panel, All conditions, is a display average of the four saved curves (equal weight, averaged in power, shown in dB) on the same scale. Thin purple dotted lines, labelled in Hz, mark the 25 Hz line, the unexplained 31.25 Hz line and its multiple at 93.75 Hz, the same in every panel.", "limitation": "The average is taken over power, not over dB, so a single epoch with very high broadband power can dominate a panel. Descriptive; it does not replace the tests."},
        "publication_spatial_topographies_sd": {"title": "SD-card power maps", "method": "Power at the target frequency only (not total power) with the headset at that refresh rate, over the 16 channels: three harmonic rows by four refresh-rate columns. This is a power map, not an effect map: the effect maps (refresh on minus control) follow after the power maps.", "scope": "Where on the cap the power at each predicted frequency is largest, on the SD-card recording.", "units": "Colour: dB re 1 µV²; each subtitle gives the recorded frequency. What to look for: channels that stand out from the rest.", "stream_condition": "One pooled SD-card colour range is used across the 12 panels.", "limitation": "Display geometry is not electrical source localization."},
        "publication_effect_maps_sd": {"title": "SD-card effect maps", "method": f"Effect maps, refresh on minus control: per channel, the power at the target frequency with the headset at that refresh rate minus the average power at the same frequency with the headset at this recording's own safe control rates, in dB, averaged over the {w.runs} Runs. A component with no collision-safe control on this recording is shown as not evaluable (grey panel), never filled. This is not total power.", "scope": "Where on the cap the refresh rate adds power at the predicted frequency, beyond the controls, on the SD-card recording.", "units": "Colour: dB, refresh on minus control; red above zero, blue below zero, pale yellow at zero. What to look for: channels clearly away from zero.", "stream_condition": "One symmetric SD-card colour range is used across the 12 panels.", "limitation": "Descriptive and not a replacement test; display geometry is not electrical source localization."},
        "publication_spatial_topographies_wireless": {"title": "Live-stream power maps", "method": "Power at the target frequency only (not total power) with the headset at that refresh rate, over the 16 channels: three harmonic rows by four refresh-rate columns. This is a power map, not an effect map: the effect maps (refresh on minus control) follow after the power maps.", "scope": "Where on the cap the power at each predicted frequency is largest, on the live-stream recording.", "units": "Colour: dB re 1 µV²; each subtitle gives the recorded frequency. What to look for: channels that stand out from the rest.", "stream_condition": "One pooled live-stream colour range is used across the 12 panels.", "limitation": "Display geometry is not electrical source localization."},
        "publication_effect_maps_wireless": {"title": "Live-stream effect maps", "method": f"Effect maps, refresh on minus control: per channel, the power at the target frequency with the headset at that refresh rate minus the average power at the same frequency with the headset at this recording's own safe control rates, in dB, averaged over the {w.runs} Runs. A component with no collision-safe control on this recording is shown as not evaluable (grey panel), never filled. This is not total power.", "scope": "Where on the cap the refresh rate adds power at the predicted frequency, beyond the controls, on the live-stream recording.", "units": "Colour: dB, refresh on minus control; red above zero, blue below zero, pale yellow at zero. What to look for: channels clearly away from zero.", "stream_condition": "One symmetric live-stream colour range is used across the 12 panels.", "limitation": "Descriptive and not a replacement test; display geometry is not electrical source localization."},
        "publication_run_distributions": {"title": "Run-level effects, one panel per predicted frequency", "method": f"Refresh-on-minus-control effects for all {w.runs} independent Runs, one panel per refresh rate and harmonic, the SD card and the live stream side by side.", "scope": "Run-level consistency and spread across every fundamental and harmonic component.", "units": "Vertical axis on every panel: effect, refresh on minus control, in dB. Each box spans the middle half of the Runs (first to third quartile), with the median as the line inside it; each whisker reaches the furthest Run within 1.5 times the box height of the box; every Run is drawn as a dot, and a Run beyond the whiskers is labelled with its Run number. What to look for: the boxes and points sitting above zero.", "stream_condition": "The four panels of one harmonic row share one linear vertical scale (round 5 dB steps, always including 0), set by the whiskers of that row, so heights compare along a row; the rows differ because the harmonics differ in size. A Run beyond the scale is drawn as a triangle at the edge with its value printed; nothing is removed.", "limitation": "Descriptive and not a replacement test."},
        "publication_run_frequency_wireless": {"title": "Live-stream spectra Run by Run", "method": "One spectrum per Run and refresh rate, drawn as colour.", "scope": "Whether the spectrum looks the same from Run to Run for each refresh rate, on the live stream.", "units": "Run (one column each), frequency (Hz) in the analysis's 0.25 Hz Welch bins, one row per bin, drawn without interpolation; colour is power spectral density (dB re 1 µV²/Hz).", "stream_condition": "What to look for: a peak that appears at the same frequency in every Run. All four panels share one colour scale.", "limitation": "Descriptive; extreme values are clipped in the colour scale for display."},
        "publication_run_frequency_sd": {"title": "SD-card spectra Run by Run", "method": "One spectrum per Run and refresh rate, drawn as colour.", "scope": "Whether the spectrum looks the same from Run to Run for each refresh rate, on the SD card.", "units": "Run (one column each), frequency (Hz) in the analysis's 0.25 Hz Welch bins, one row per bin, drawn without interpolation; colour is power spectral density (dB re 1 µV²/Hz).", "stream_condition": "What to look for: a peak that appears at the same frequency in every Run. All four panels share one colour scale.", "limitation": "Descriptive; extreme values are clipped in the colour scale for display."},
        "publication_cyton_daisy_phase": {"title": "Cyton-Daisy 50-Hz phase diagnostic", "method": "Each dot is one EEG channel: red dots are the 8 channels of the Cyton board (CH1–CH8), blue dots the 8 channels of the Daisy board (CH9–CH16). A dot's angle is when that channel sees the 50 Hz mains wave, measured from the Cyton channels, as saved by the analysis; its distance from the centre is how strong the 50 Hz wave is on that channel compared with the strongest channel.", "scope": "Whether the two boards record the same mains wave at the same moment.", "units": "Angle in degrees: one full turn is one 50 Hz cycle, 20 ms, so 18 degrees is 1 ms. Distance of a dot from the centre: relative strength, 0 to 1, no unit. The two mean arrows (one per board) show direction only and are all drawn at the same fixed length, so their length carries no information.", "stream_condition": "What to look for: blue dots near 0 degrees mean the two boards are in step. The angles are measured from the Cyton channels, so the Cyton arrow is near 0 degrees by construction; the Daisy arrow is the board-to-board offset, to compare with the reference at 4 ms (72 degrees). The dashed black line is the reference at 72 degrees, where the blue dots would sit if the Daisy board recorded 4 ms (one sample at 250 samples per second) later than the Cyton board.", "limitation": "Not evidence establishing a delay in the OpenBCI radio link."},
        "publication_morlet_wireless": {"title": "Live-stream averaged Morlet power", "method": "Saved Morlet (time-frequency) power of each epoch, averaged as saved by the analysis.", "scope": "Temporal localization.", "units": "Time (s), frequency (Hz), power (dB re 1 µV²).", "stream_condition": "Live-stream panels are separated by refresh rate.", "limitation": "Not evoked power or ERSP."},
        "publication_morlet_sd": {"title": "SD-card averaged Morlet power", "method": "Saved Morlet (time-frequency) power of each epoch, averaged as saved by the analysis.", "scope": "Temporal localization.", "units": "Time (s), frequency (Hz), power (dB re 1 µV²).", "stream_condition": "SD-card panels are separated by refresh rate.", "limitation": "Not evoked power or ERSP."},
        "publication_stitched_wireless": {"title": "Live-stream stitched consistency atlas", "method": "Saved occurrence blocks with explicit separators.", "scope": "Within-Run occurrence consistency.", "units": "Frequency (Hz) and power (dB re 1 µV²).", "stream_condition": "Live-stream occurrence blocks are grouped by refresh rate.", "limitation": "Not a continuous timeline."},
        "publication_stitched_sd": {"title": "SD-card stitched consistency atlas", "method": "Saved occurrence blocks with explicit separators.", "scope": "Within-Run occurrence consistency.", "units": "Frequency (Hz) and power (dB re 1 µV²).", "stream_condition": "SD-card occurrence blocks are grouped by refresh rate.", "limitation": "Not a continuous timeline."},
    }


def _primary_caption_sd(w) -> dict:
    return {
        "title": "Effect of each refresh rate, SD-card recording",
        "method": (
            f"Mean effect (refresh on minus the safe rates, same recording) with its two-sided 95% confidence interval "
            f"from the t distribution: df = {w.runs - 1} for a test on the {w.runs} Runs (round point), "
            f"df = {w.pairs - 1} for a test on the {w.pairs} reversal-pair means (square point), "
            "whichever that test's run-order check chose (the 'Run-order basis' column of the results tables)."
        ),
        "scope": "1st, 2nd and 3rd harmonics in three stacked panels, one row per refresh rate, at the position each lands on the SD card; each row carries the whole head (filled point, upper) and Fp1 and Fp2 (open point, lower) side by side, so neither hides the other. The 3rd-harmonic panel is exploratory (D-178) and decides nothing.",
        "units": (
            "Horizontal axis on every panel: effect, refresh on minus safe rates, in dB (ten times the "
            "base-10 logarithm of the power ratio), symmetric about 0 with ticks at round values; light "
            "gridlines at every tick. What to look for: an interval clearly above zero."
        ),
        "stream_condition": (
            "Intervals are ordinary 95% intervals, not adjusted for the family of eight; the verdicts are in the results tables."
            if decisions_issued_for(w.runs)
            # stats-review F3
            else "Intervals are ordinary 95% intervals, not adjusted for the family of eight; no decision is issued at this Run count."
        ),
        "limitation": "Descriptive display of the same effects as the family tables; it decides nothing.",
        "scientific_role": "PRIMARY_CONFIRMATORY",
        "inclusion": "MAIN_REPORT",
    }


def _primary_caption_wireless(w) -> dict:
    return {
        **_primary_caption_sd(w),
    "title": "Effect of each refresh rate, live-stream recording",
        "scope": "1st, 2nd and 3rd harmonics in three stacked panels, one row per refresh rate, at the position each folds to on the live stream; each row carries the whole head (filled point, upper) and Fp1 and Fp2 (open point, lower) side by side, so neither hides the other. The 3rd-harmonic panel is exploratory (D-178) and decides nothing.",
    }


def scientific_report_policy(
    run_count: int | None = None, *, regional: bool = True, six_family: bool = False
) -> dict:
    """Return the one current Experiment 1 report policy, worded for ``run_count`` planned Runs
    (the configured study count when none is named).

    ``regional`` is whether the saved analysis holds the D-149 eight-test, two-region families
    (the default and every current analysis). ``False`` words the same policy for an older
    saved four-test analysis (stats-review F8, :func:`report_text.four_test_wording`).
    ``six_family`` words it for an analysis saved before D-178/D-179, which holds six confirmatory
    families (stats-review S-F6, :func:`report_text.six_family_wording`; applied before F8).
    """
    if not regional or six_family:
        value = _legacy_scope(scientific_report_policy(run_count))
        if six_family:
            value = six_family_wording(value)
        return value if regional else four_test_wording(value)
    w = run_wording(run_count)
    sections = _build_sections(run_count)
    appendix_sections_for_count = appendix_sections(run_count)
    publication = publication_figures(run_count)
    return deepcopy(
        {
            "schema_version": "experiment1_scientific_report_policy.v7",
            "report_policy_id": ORDINARY_REPORT_POLICY_ID,
            "report_title": study_title(run_count),
            "report_subtitle": "Experiment 1 Scientific Report",
            "front_matter": front_matter(run_count),
            "equations": {**EQUATIONS, "primary_t_test": primary_t_test_equation(run_count)},
            "print_break_before_sections": [
                "experimental-design-acquisition",
                "signal-processing-statistical-methods",
                "primary-h1-h3-results",
                "supporting-robustness-analyses",
                "interpretation-limitations",
                "appendices",
            ],
            # Figure order must match rendered *document* order, which is
            # section order first (html.py/markdown.py/tex.py each render all
            # of a section's figures together, in this list's relative order,
            # before moving to the next section) -- not simply an
            # importance ranking. (b)/1(c) moved
            # "primary-h1-h3-results" (id "primary-results" in the manifest)
            # to *after* "what-the-recordings-look-like" in section order (PM4
            # §3's declared order), so its two figures move to the end of this
            # list too; leaving them first would put Figure 3/4 physically
            # after Figure 5-14 in the rendered HTML/Markdown/TeX and trip
            # `validate_generated_text`'s "HTML figure numbering is
            # inconsistent" fail-closed check.
            "figure_order": [
                "primary_run_level_effects_wireless",
                "aliasing_folding_picture",
                "live_stream_construction",
                "analysis_flow_diagram",
                "wireless_target_control_coordinates",
                "sd_target_control_coordinates",
                "primary_run_level_effects_sd",
                "publication_welch_psd_wireless",
                "publication_welch_psd_sd",
                "publication_run_frequency_wireless",
                "publication_run_frequency_sd",
                "publication_spatial_topographies_sd",
                "publication_spatial_topographies_wireless",
                "publication_effect_maps_sd",
                "publication_effect_maps_wireless",
                "publication_run_distributions",
                "sd_epoch_frequency_heatmap",
                "wireless_epoch_frequency_heatmap",
                "mains_frequency_retained_epochs",
            ],
            "section_policy": {"policy_id": "experiment1_scientific_sections.v7", "sections": sections},
            "appendix_section_policy": {"policy_id": "experiment1_scientific_report_appendix.v1", "sections": appendix_sections_for_count},
            "marking_policy": {"policy_id": "experiment1_scientific_markings.v1", "pipeline_test_non_scientific_v1": PIPELINE_MARKING, PIPELINE_MARKING_TECHNICAL_VALIDATION_ID: PIPELINE_MARKING_TECHNICAL_VALIDATION},
            "format_policy": {"policy_id": "experiment1_scientific_formatting.v6", "missing_display": "—", "p_value_decimal_places": 3, "tiny_p_notation": "below_0.001_as_lt_0.001", "effect_display_decimals": 4},
            "terminology_policy": {"policy_id": "experiment1_scientific_terminology.v5", "approved_terms": ["associated with", "consistent with", "collision-safe controls"], "forbidden_active_terms": ["accept H0", "minimum contamination", "causal proof"]},
            "html_security_policy": {"policy_id": "experiment1_self_contained_html.v2", "javascript_allowed": False, "external_resources_allowed": False},
            "markdown_policy": {"policy_id": "experiment1_plain_markdown.v2", "raw_html_allowed": False},
            "tex_policy": {"policy_id": "experiment1_a4_tex.v3", "pdf_compilation_allowed": True, "external_resources_allowed": False, "figure_format": "report_local_pdf_derivatives", "shell_escape_allowed": False},
            "artifact_serving_policy": {"policy_id": "experiment1_opaque_artifact_keys.v1", "relative_path_routes_allowed": False},
            "output_formats": ["html", "markdown", "tex", "json", "svg", "pdf"],
            "svg_policy": {
                "policy_id": "experiment1_run_level_primary_effects.v5",
                "section_id": "primary-h1-h3-results",
                "width": 720,
                "height": 420,
                "view_box": "0 0 720 420",
                "primary_height": 760,
                "display_domain_db": [-20, 20],
                "primary_figures": {
                    "sd": {"chart_id": "primary_run_level_effects_sd", "caption": _primary_caption_sd(w)},
                    "wireless": {"chart_id": "primary_run_level_effects_wireless", "caption": _primary_caption_wireless(w), "section_id": "study-overview"},
                },
                "explanatory_figures": {
                    "aliasing_folding_picture": {
                        "section_id": "background-plain-words",
                        "title": "How a frequency above the Nyquist limit folds back",
                        "caption": {
                            "title": "How a frequency above the Nyquist limit folds back",
                            "method": "A fixed teaching diagram, not data, drawn at the nominal settings; the analysis uses the declared rates. It shows each component's physical frequency (open circle) on a 0\u2013360 Hz line, the Nyquist fold points (dashed lines), and the frequency at which it is recorded (filled circle) for each recording.",
                            "scope": "The SD card (250 samples per second, limit 125 Hz) and the live stream (125 samples per second, limit 62.5 Hz).",
                            "units": "Frequency in Hz.",
                            "stream_condition": "What to look for: on the live stream, 90 Hz lands at 35 Hz and 120 Hz at 5 Hz, while on the SD card they stay where they are.",
                            "limitation": "Illustration of folding only; it contains no measurement.",
                        },
                    },
                    "live_stream_construction": {
                        "section_id": "background-plain-words",
                        "title": "How the live stream is built",
                        "caption": {
                            "title": "How the live stream is built",
                            "method": "A fixed teaching diagram, not data: the Cyton and Daisy boards alternate, each radio sample is the average of two board samples, and BrainFlow pairs a Cyton and a Daisy sample into one 16-channel record.",
                            "scope": "From 250 samples per second on the boards to 125 records per second on the live stream.",
                            "units": "Samples per second.",
                            "stream_condition": "What to look for: halving the rate is what moves interference onto new frequencies.",
                            "limitation": "Schematic of the data path described in the OpenBCI documentation; it contains no measurement.",
                        },
                    },
                    "analysis_flow_diagram": {
                        "section_id": "signal-processing-statistical-methods",
                        "title": "The analysis from recording to test",
                        "caption": {
                            "title": "The analysis from recording to test",
                            "method": f"A fixed flow diagram, not data: recording, epochs, spectrum, power at the predicted frequency, refresh on versus safe control, one number per Run, the test over {w.runs} Runs.",
                            "scope": "The same steps for every test and both recordings.",
                            "units": "No data units.",
                            "stream_condition": "What to look for: each arrow is explained in the text below, and the raw data decide.",
                            "limitation": "Schematic only; it contains no measurement.",
                        },
                    },
                },
                "palette": ["#2563eb", "#0f766e", "#b45309", "#7c3aed"],
                "font_stack": "system-ui, sans-serif",
                "coordinate_maps": {
                    "policy_id": "experiment1_target_coordinates.v4",
                    "section_id": "signal-processing-statistical-methods",
                    "wireless": {"chart_id": "wireless_target_control_coordinates", "sampling_rate_hz": 125, "nyquist_hz": 62.5, "title": "Live-stream recorded target coordinates", "caption": {"title": "Live-stream recorded target coordinates", "method": "Where each predefined component lands on the live stream after folding (one point per component).", "scope": "Physical frequency of the component to the frequency at which it is recorded on the live stream.", "units": "Recorded frequency (Hz).", "stream_condition": "What to look for: which components fold onto low frequencies. Rows run by refresh rate, then fundamental, 2nd and 3rd harmonic.", "limitation": "The controls are measured at this same frequency; a control has no frequency of its own."}},
                    "sd": {"chart_id": "sd_target_control_coordinates", "sampling_rate_hz": 250, "nyquist_hz": 125, "title": "SD-card recorded target coordinates", "caption": {"title": "SD-card recorded target coordinates", "method": "Where each predefined component lands on the SD card after folding (one point per component).", "scope": "Physical frequency of the component to the frequency at which it is recorded on the SD card.", "units": "Recorded frequency (Hz).", "stream_condition": "What to look for: which components stay where they are and which fold. Rows run by refresh rate, then fundamental, 2nd and 3rd harmonic.", "limitation": "The controls are measured at this same frequency; a control has no frequency of its own."}},
                    "target_symbol": "filled_circle",
                },
                "epoch_frequency_heatmaps": {
                    "policy_id": "experiment1_epoch_frequency_heatmap_svg.v5",
                    "section_id": "primary-h1-h3-results",
                    "source_descriptor": "visualizations/epoch_frequency_heatmap.v1.json",
                    "source_array": "visualizations/epoch_frequency_heatmap_db.f64.npy",
                    "display_scaling": "finite_q02_q98_minimum_6db_pad_5pct_round_outward_1db_per_stream",
                    "frequency_domain_hz": {"wireless": [0, 62.5], "sd_saved_zoom": [0, 65]},
                    "epoch_position_domain": [1, 96],
                    "wireless": {"chart_id": "wireless_epoch_frequency_heatmap", "stream_index": 1, "title": "Live-stream drift across the Run, 0–62.5 Hz", "caption": {"title": "Live-stream drift across the Run, 0–62.5 Hz", "method": f"Spectrum at each of the 96 epoch positions of a Run, averaged over the {w.runs} Runs (the live stream loses no epoch to the D-96 rule, which applies to the SD card only).", "scope": "Slow drift of the live-stream spectrum from the start to the end of a Run.", "units": "Epoch position 1–96 (horizontal), one column per epoch position; frequency 0–62.5 Hz (vertical) in 1 Hz rows, each the mean power of the 0.25 Hz Welch bins within ±0.5 Hz of its centre, as saved by the analysis; colour is power spectral density (dB re 1 µV²/Hz). Each cell is drawn as a flat block: nothing is interpolated between bins.", "stream_condition": "What to look for: horizontal bands that change colour from left to right, meaning the equipment drifts during a Run. The refresh-rate order is mixed across Runs, so a refresh-rate effect does not show up here.", "limitation": "Not a refresh-rate effect map; see the Run-by-Run spectra for that."}},
                    "sd": {"chart_id": "sd_epoch_frequency_heatmap", "stream_index": 0, "title": "SD-card drift across the Run, 0–65 Hz", "caption": {"title": "SD-card drift across the Run, 0–65 Hz", "method": f"Spectrum at each of the 96 epoch positions of a Run, averaged over the Runs that have that epoch: {w.runs}, or fewer where a Run's SD epoch was not evaluable and was left out (D-96); such a position is marked with its count, for example n={w.runs - 1}. A position is drawn only when at least {w.pairs} Runs have it.", "scope": "Slow drift of the SD-card spectrum from the start to the end of a Run. Only 0–65 Hz is shown, although the SD card records up to 125 Hz, because the saved analysis output for this figure holds 0–65 Hz only; showing 65–125 Hz, or the native 0.25 Hz bins, would need a new saved analysis output, not a presentation change.", "units": "Epoch position 1–96 (horizontal), one column per epoch position; frequency 0–65 Hz (vertical) in 1 Hz rows, each the mean power of the 0.25 Hz Welch bins within ±0.5 Hz of its centre, as saved by the analysis; colour is power spectral density (dB re 1 µV²/Hz). Each cell is drawn as a flat block: nothing is interpolated between bins.", "stream_condition": "What to look for: horizontal bands that change colour from left to right, meaning the equipment drifts during a Run. The refresh-rate order is mixed across Runs, so a refresh-rate effect does not show up here.", "limitation": "Not a refresh-rate effect map; see the Run-by-Run spectra for that."}},
                    "color_mapping": "robust_clipped_linear_mapping_in_saved_db_units",
                    "unavailable_fill": "#e2e8f0",
                },
                "publication_visualizations": {"policy_id": "experiment1_publication_matplotlib_agg.v4", "section_id": "primary-h1-h3-results", "chart_ids": list(publication), "backend": "Matplotlib Agg", "figure_width_inches": 10.0, "dpi": 100, "font_family": "DejaVu Sans", "dense_layers": "embedded_png_raster_with_vector_axes_and_labels", "figures": publication},
                "mains_frequency_context": {"policy_id": "experiment1_mains_frequency_context_svg.v2", "section_id": "primary-h1-h3-results", "chart_id": "mains_frequency_retained_epochs", "placement": "after_table", "caption": MAINS_FREQUENCY_CAPTION if polish.PLAIN_MAINS_CAPTION else _MAINS_FREQUENCY_CAPTION_BEFORE},
            },
        }
    )


__all__ = ["APPENDIX_SECTIONS", "SECTIONS", "STUDY_TITLE", "scientific_report_policy"]
