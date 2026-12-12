"""Fixed, result-independent prose of the results report (Stage B rewrite).

Written for a graduate in neuropsychology, neurology or computer science who
designs EEG + VR experiments (``docs/reports/REPORT_REVIEW_PLAN_2026-10-29.md``).
Plain words in the main text: a "recording" is either the SD card or the live
stream; decision IDs and specialist jargon live in the appendices.

Nothing here computes a statistic or chooses wording from a result. Result-
dependent sentences are built in :mod:`eeg.reports.results_summary` from the
saved analysis artifacts. Characters are limited to those the TeX renderer
maps (see ``eeg.reports.tex``).
"""

from __future__ import annotations

from copy import deepcopy
from typing import Final, NamedTuple

from eeg.run_count import (
    MAIN_DECISION_MINIMUM_RUNS,
    decisions_issued_for,
    pair_count,
    study_run_count,
    validate_run_count,
)
from . import polish
from .calibration_figures import (
    DECLARED_RATE_CALIBRATION,
    across_family_appendix_sentence,
    across_family_sentence,
    run_order_calibration_sentence,
    simulation_method_paragraphs,
)
from .dependence_figures import SIX_FAMILY_DEPENDENCE, run_order_dependence_sentence
from .sensitivity_table import SENSITIVITY_TABLE_METHODS_PARAGRAPH
from .placeholders import (
    from_pre_run_record,
    set_at_freeze,
)

#: The preregistered 24-Run design is the only one the familywise false-positive simulation covers.
SIMULATED_RUN_COUNT: Final[int] = 24

#: D-149 (option C): each family holds eight tests, the four refresh rates on two regions.
REGION_SCOPE_PLAIN: Final[str] = (
    "the whole head (the average over the 16 channels) and Fp1 and Fp2 (the two electrodes nearest "
    "the headset's display and face cushion)"
)


#: D-178 (the human researcher, category 1): the third-harmonic families are exploratory.
THIRD_HARMONIC_PARAGRAPH: Final[str] = (
    "Four of the six families are confirmatory: H1, H2a.1, H2a.2 and H2b.2 "
    "(D-178). The two third-harmonic families, H2a.3 and H2b.3, are exploratory: they are computed and "
    "reported in exactly the same way, labelled exploratory, but they are in no confirmatory Holm family "
    "and issue no decision. The reasons: the converter's own filter weakens the third harmonics by 40 to "
    "83 dB; and at the declared display rates the 5th harmonic of 72 Hz (about 358.43 Hz) lies about "
    "0.01 Hz from the 3rd harmonic of 120 Hz (about 358.42 Hz), which on the SD card falls at about "
    "108.4 Hz and on the live stream at about 16.6 Hz, outside the harmonic 1-4 screen of the control "
    "rates, so 72 Hz is not a clean control for the 120 Hz third harmonic."
)
#: D-179 (the human researcher, category 1): equivalence tests and both forms of every test.
EQUIVALENCE_PARAGRAPH: Final[str] = (
    "Beside each confirmatory test the report gives two one-sided tests of equivalence on the "
    "same Run effect (dB) and the same unit (Runs or pair means): is the effect above -3 dB, and is it "
    "below +3 dB, each at the 5% level (the same as the 90% interval lying inside -3 to +3 dB). 3 dB is the "
    "threshold the report already uses for its sensitivity statement; +3 dB means the target holds twice "
    "the power with the headset at that rate. Each test gets one label: 'effect detected' (significant "
    "after Holm's correction), 'equivalent within 3 dB' (not that, and both equivalence tests "
    "significant) or 'inconclusive' (neither). The equivalence tests are not corrected for several tests, "
    "because a claim that an effect is negligible is made test by test, never for a family as a whole; "
    "they are secondary and never change a confirmatory result. Every test is also printed in both "
    "forms, on the Runs and on the reversal-pair means, beside the run-order check's trend p value and "
    "lag-1 correlation; the check designates the form and only the designated form decides (D-179)."
)

#: D-179: the equivalence formulas in Appendix A.
#: The same paragraph as it read before PM pm446 item 2 (formulas in ASCII), kept for the flag-off render.
_APPENDIX_EQUIVALENCE_ASCII: Final[str] = (
    "Equivalence (D-179): beside each confirmatory test, two one-sided t tests on the same Run "
    "effects and the same unit (Runs or pair means): t_lower = (D-bar + 3) / (s_D / sqrt(n)) against "
    "H0: mean <= -3 dB and t_upper = (D-bar - 3) / (s_D / sqrt(n)) against H0: mean >= +3 dB, each "
    "one-sided at 5% with n - 1 degrees of freedom. Both significant is the same as the two-sided 90% t "
    "interval lying inside -3 to +3 dB. No multiplicity correction is applied; the label is decided per "
    "test, and identical Run effects follow the same exact limiting rule as the primary test."
)

APPENDIX_EQUIVALENCE_PARAGRAPH: Final[str] = (
    "Equivalence (D-179): beside each confirmatory test, two one-sided t tests on the same Run "
    "effects and the same unit (Runs or pair means). The lower test takes the mean effect plus 3 dB "
    "and divides it by its standard error (the sample standard deviation of the effects divided by the "
    "square root of n); it tests against a true mean of -3 dB or less. The upper test takes the mean "
    "effect minus 3 dB, divided by the same standard error, against a true mean of +3 dB or more. Each "
    "is one-sided at 5% with n - 1 degrees of freedom. Both significant is the same as the two-sided 90% t "
    "interval lying inside -3 to +3 dB. No multiplicity correction is applied; the label is decided per "
    "test, and identical Run effects follow the same exact limiting rule as the primary test."
)

#: stats-review F8: the report states eight tests on two regions per family (D-149). An older
#: saved analysis (whole head only, four tests per family) is rendered with these exact
#: substitutions instead, so its text says what that analysis actually tested. Applied by
#: :func:`four_test_wording` only when the saved confirmatory output is not regional.
_WHOLE_HEAD_ONLY: Final[str] = (
    "the whole head (the average over the 16 channels; this analysis was saved before the "
    "two-region families of D-149)"
)
FOUR_TEST_WORDING: Final[tuple[tuple[str, str], ...]] = (
    (
        "each with eight tests: the four refresh rates, each on two regions fixed before the data, "
        + REGION_SCOPE_PLAIN + ". Neither region gates the other, and ",
        "each with four tests: the four refresh rates on " + _WHOLE_HEAD_ONLY + ", and ",
    ),
    (
        "each with eight tests: the four refresh rates, each on two regions fixed before the data, the "
        "whole head (the average over the 16 channels) and Fp1 and Fp2 (the two electrodes nearest the display); "
        "neither region gates the other; ",
        "each with four tests: the four refresh rates on " + _WHOLE_HEAD_ONLY + "; ",
    ),
    (
        "Each of the six tables has eight rows: one per refresh rate on each of the two regions "
        "(whole head; Fp1 and Fp2). ",
        "Each of the six tables has four rows: one per refresh rate on the whole head. ",
    ),
    (
        "Each of the four tables has eight rows: one per refresh rate on each of the two regions "
        "(whole head; Fp1 and Fp2). ",
        "Each of the four tables has four rows: one per refresh rate on the whole head. ",
    ),
    (
        "within one recording and region.",
        "within one recording.",
    ),
    (
        "each with eight tests: one per refresh rate on each of two regions fixed by position before any Main data (D-149), "
        + REGION_SCOPE_PLAIN + ". The pair is kept because interference from the display may be "
        "strongest at the nearest electrodes and diluted in a sixteen-channel mean; the whole head is "
        "kept because interference through the cables, the reference or the bias electrode would reach "
        "every channel. Neither region gates the other. ",
        "each with four tests: one per refresh rate on " + _WHOLE_HEAD_ONLY + ". ",
    ),
    ("over all eight tests of the family", "over all four tests of the family"),
    (
        "Testing eight tests (four refresh rates on two regions) at the 5% level",
        "Testing four tests (the four refresh rates) at the 5% level",
    ),
    ("dividing 5% by eight.", "dividing 5% by four."),
    (
        "(eight tests each: four refresh rates on two regions)",
        "(four tests each: the four refresh rates on the whole head)",
    ),
    ("not adjusted for the family of eight", "not adjusted for the family of four"),
    (
        "each row carries the whole head (filled point, upper) and Fp1 and Fp2 (open point, lower) "
        "side by side, so neither hides the other.",
        "each row carries the whole head.",
    ),
)
#: The ``confirmatory_scope`` a report summary and model carry for an older four-test saved
#: analysis; absent for every regional (D-149) analysis.
FOUR_TEST_SCOPE: Final[str] = "whole_head_four_tests_per_family"
#: Phrases that belong to the eight-test families only; none may survive :func:`four_test_wording`.
EIGHT_TEST_MARKERS: Final[tuple[str, ...]] = (
    "eight tests", "eight rows", "two regions", "family of eight", "by eight", "neither region",
    "Neither region", "open point",
)


def four_test_wording(value):
    """F8: the same report text, worded for an older four-test (whole-head) saved analysis.

    Walks strings, lists and dicts and returns a new value; the input is not modified.
    """

    if isinstance(value, str):
        for old, new in FOUR_TEST_WORDING:
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [four_test_wording(item) for item in value]
    if isinstance(value, tuple):
        return tuple(four_test_wording(item) for item in value)
    if isinstance(value, dict):
        return {key: four_test_wording(item) for key, item in value.items()}
    return value


#: pm574 A1/A3: where the simulation behind every quoted error rate and power figure is described,
#: in the report itself (never a repository path).
SIMULATION_APPENDIX: Final[str] = "Appendix A, 'How the error rates and power were simulated'"


def calibration_pointer(run_count: int) -> str:
    """pm574 A3: the short reference used after the one full statement of the 24-Run-only rates."""

    return f"the simulated error rates are for 24 runs only; see {SIMULATION_APPENDIX}"


def per_family_calibration_sentence(run_count: int) -> str:
    """PM pm162 (Q3/S2/F9): for a planned count other than 24, the error rates are not known."""

    return (
        "the per-family rates and the across-family figure are simulated for "
        f"24 runs only (not known for {int(run_count)} runs)"
    )


#: Audit C1/C2: two record facts in the setup text. The policy text keeps these labelled
#: placeholders; :mod:`eeg.reports.record_facts` replaces each one, when the report is
#: built, with the saved record's value (the approved phantom contact policy; each
#: Run's approved settling duration from the APPROVED_SETTLING_DURATION binding).
PHANTOM_CRITERION_LEAD: Final[str] = "Phantom contact-quality acceptance criterion: "
PHANTOM_CRITERION_PLACEHOLDER: Final[str] = set_at_freeze(
    "phantom contact-quality acceptance criterion, the phantom contact policy approval line in the study configuration"
)
#: Audit C1 (PM pm145): the cap as the human researcher recorded it ("coated OpenBCI EEG
#: Electrode Cap Ag/AgCl sized Large (58-62cm) mounted on watermelon with circumference of
#: 61.2cm"), stated once, here. PM pm412: the one watermelon of the experiment has a
#: circumference of 61.24 cm, measured on 11 November 2026.
CAP_FACT: Final[str] = (
    "an OpenBCI EEG Electrode Cap with Ag/AgCl-coated electrodes, size Large (58-62 cm), "
    "mounted on the watermelon phantom (circumference 61.24 cm)"
)
#: Audit C3 (PM pm148): the Y-splitter as the human researcher recorded it ("a cable that came in
#: with openbci that allows to connect 2 pins on daisy and cyton to the same electrode ... it is
#: literally a y split cable that comes in the box"); it has no model, and the leads are the cap's own.
Y_SPLITTER_FACT: Final[str] = (
    "Y-splitter cable supplied with the OpenBCI Cyton+Daisy kit, joining the corresponding Cyton and "
    "Daisy pins to one electrode; the electrode leads are those built into the cap."
)
SETTLING_LEAD: Final[str] = "Refresh-settling duration: "
SETTLING_PLACEHOLDER: Final[str] = from_pre_run_record("headset response check record")


class RunWording(NamedTuple):
    """Run and pair counts the report prose states, all derived from one planned Run count."""

    runs: int
    pairs: int
    df_runs: int
    df_pairs: int
    slices: int
    #: The familywise sentence fragments: the 24-Run simulation, or a plain statement that it covers 24 Runs only.
    familywise: str
    familywise_appendix: str


def run_wording(run_count: int | None = None) -> RunWording:
    """The wording for ``run_count`` Runs (the configured study count when none is named)."""

    n = validate_run_count(run_count if run_count is not None else study_run_count())
    pairs = pair_count(n)
    if n == SIMULATED_RUN_COUNT:
        # D-149: every calibration number comes from eeg.reports.calibration_figures (pending
        # until the eight-test calibration is recorded).
        familywise = across_family_sentence()
        appendix = across_family_appendix_sentence()
    else:
        familywise = (
            f"the simulated figure applies to 24-Run campaigns only and was not simulated for {n} Runs"
        )
        appendix = f"not known for {n} Runs ({calibration_pointer(n)})"
    return RunWording(n, pairs, n - 1, pairs - 1, n * 96, familywise, appendix)


OPENBCI_ELECTROCAP_URL: Final[str] = "docs.openbci.com/AddOns/Headwear/ElectrodeCap/"
OPENBCI_DATA_FORMAT_URL: Final[str] = "docs.openbci.com/Cyton/CytonDataFormat/"
#: Item 20: cite by document title and link, not "see the... documentation".
OPENBCI_GUIDE: Final[str] = (
    "the OpenBCI documentation pages \"Electrode Cap\" (" + OPENBCI_ELECTROCAP_URL + ") and "
    "\"Cyton Data Format\" (" + OPENBCI_DATA_FORMAT_URL + ")"
)

#: Plain-words boxes (rendered as boxed notes by the existing "educational_note" role).
def box(title: str, *paragraphs: str) -> dict:
    return {"title": title, "paragraphs": list(paragraphs), "role": "educational_note"}


def why_not(step: str, *paragraphs: str) -> dict:
    return box(f"Why not the simpler way? {step}", *paragraphs)


#: The summary's pointer to its key figure; dropped when the figure is not in the report (R5).
KEY_FIGURE_LEAD: Final[str] = "The key figure below"
KEY_FIGURE_CHART_ID: Final[str] = "primary_run_level_effects_wireless"


def summary_paragraphs(run_count: int | None = None) -> list[str]:
    w = run_wording(run_count)
    family_rate = (
        "each confirmatory family keeps its own 5% false-positive rate."
        if w.runs == SIMULATED_RUN_COUNT
        else f"each confirmatory family is corrected on its own (Holm) at a nominal 5% level; {calibration_pointer(w.runs)}."
    )
    return [
        "The question. When a virtual-reality headset is worn next to an EEG system, does the "
        "headset's display leave a trace in the recording, and does that trace move to a new "
        "frequency when the EEG is sampled slowly (aliasing)? We tested a Meta Quest 2 at four "
        "display refresh rates: 72, 80, 90 and 120 Hz.",
        "What was done. A watermelon fitted with an EEG cap served as a phantom: it conducts like a "
        "head but has no brain, eye, blink or muscle activity, so any change in the recording "
        "while the refresh rate changes can be attributed to the headset and the equipment, not to "
        "a person. A 16-channel OpenBCI Cyton + Daisy board recorded it in two ways at the same "
        "time: to its SD card at 250 samples per second, and over the wireless link as a live stream "
        f"at 125 samples per second. Across {w.runs} Runs, each Run cycled through all four refresh "
        "rates in 10-second epochs.",
        "How the answer is reached. For each refresh rate we ask whether power at the predicted "
        "frequency is higher when the headset runs at that rate than at the rates that do not "
        "disturb that frequency, always inside one and the same recording. That gives one number "
        f"per Run, tested over the {w.runs} Runs. "
        + (
            "The tests are grouped into four confirmatory families and two exploratory families, one per "
            "harmonic and recording (the exploratory ones are the two third-harmonic families, H2a.3 and H2b.3, "
            "which decide nothing), "
            if polish.FAMILY_COUNT_WORDING
            else "The tests are grouped into six families, one per harmonic and recording "
            "(four confirmatory; the two third-harmonic families, H2a.3 and H2b.3, are exploratory and decide nothing), "
        )
        + "each with eight tests: the four refresh rates, each on two regions fixed before the data, "
        + REGION_SCOPE_PLAIN + ". Neither region gates the other, and " + family_rate,
        KEY_FIGURE_LEAD + " shows, for the live stream, the effect of each refresh rate at the position "
        "where its 1st, 2nd and 3rd harmonics land, with 95% intervals. Intervals clearly above zero are "
        "where the live stream carries a trace of the headset. The 3rd-harmonic panel is exploratory (D-178) and decides nothing.",
    ]


BACKGROUND: Final[dict] = {
    "id": "background-plain-words",
    "narrative": (
        "This section explains, without statistics, why a headset might disturb an EEG "
        "recording and why the disturbance can appear at a frequency that looks unrelated "
        "to the headset."
    ),
    "subsections": [
        {
            "title": "Why a headset might disturb EEG",
            "paragraphs": [
                "A VR headset redraws its screen many times per second (its refresh rate). The "
                "display electronics and the drive circuitry switch currents at that rate and at "
                "its multiples, called harmonics. If any of this reaches the EEG electrodes or "
                "cables, it appears as a narrow peak in the spectrum at the refresh rate (the "
                "fundamental or 1st harmonic), at twice that rate (2nd harmonic), at three times "
                "(3rd harmonic), and so on.",
                "The four refresh rates tested here are 72, 80, 90 and 120 Hz. Their harmonics lie "
                "far above the frequencies that matter for most EEG work, which is why the "
                "interference is easy to overlook: it is outside the band of interest, but it can "
                "come back into that band through aliasing.",
            ],
        },
        {
            "title": "Aliasing in one picture",
            "paragraphs": [
                "A recording that takes 250 samples per second can only represent frequencies up to "
                "half that rate, 125 Hz (the Nyquist frequency). A recording at 125 samples per "
                "second can only represent frequencies up to 62.5 Hz. A signal above that limit is "
                "not lost: it is folded back (aliased) to a lower frequency, as a wheel on film "
                "appears to turn slowly or backwards. The first figure below shows the folding. For example, a "
                "90 Hz component recorded at 125 samples per second appears at 35 Hz, because "
                "125 - 90 = 35.",
            ],
            "equation_ids": ["nyquist_folding"],
        },
        {
            "title": "The two recordings",
            "paragraphs": [
                "The board writes every sample to its SD card at 250 samples per second. The same "
                "samples are also sent over the wireless link as a live stream, but at half the rate: "
                "125 samples per second. We therefore have two recordings of the same phantom at "
                "the same time, with different aliasing. The SD card is the better-resolved "
                "recording; the live stream is the one that most users of this type of board record.",
                "The live stream is built as follows (second figure below). The Cyton board carries channels "
                "1 to 8 and the Daisy board carries channels 9 to 16, and the wireless link alternates "
                "between them: it sends every other sample, and each sample sent is the average of two "
                "consecutive samples. The receiving software (BrainFlow) pairs a Cyton sample and a "
                "Daisy sample back together into one 16-channel record, so the 16-channel live stream "
                "has 125 records per second (see " + OPENBCI_GUIDE + "). Averaging two samples is a "
                "crude low-pass step, and the halved rate is what moves interference to new "
                "frequencies on the live stream.",
            ],
        },
    ],
}


def experiment_content(run_count: int | None = None) -> dict:
    w = run_wording(run_count)
    return {
        "id": "experimental-design-acquisition",
        "narrative": (
            "This section describes what was recorded and how, in enough detail to repeat it."
        ),
        "subsections": [
            {
                "title": "Why a watermelon phantom",
                "paragraphs": [
                    "A phantom is an object that stands in for the participant. We needed something "
                    "that conducts electricity and holds electrodes like a head, but that produces no "
                    "eye movements, blinks, muscle activity or brain signals of its own. Any of those "
                    "would add noise that varies from moment to moment and could be mistaken for, or hide, "
                    "interference. A watermelon (Citrullus lanatus) is conductive, cheap, and the same "
                    "shape from Run to Run when prepared the same way. It is not punctured and is not "
                    "meant to model neural activity; it isolates the electrical coupling between the "
                    "headset and the recording system.",
                ],
            },
            {
                "title": "Cap, gel, electrodes and wiring",
                "paragraphs": [
                    "The phantom wears an OpenBCI EEG Electrocap (large), whose electrodes are coated "
                    "Ag/AgCl, filled with ZERO GEL (VARIA, 250 ml) conductive gel. The 16 measurement "
                    "channels follow the 10-20 positions in Table 2. Cyton channels 1 to 8 use the "
                    "Cyton bottom pins N1P to N8P; Daisy channels 9 to 16 use the Daisy bottom pins N1P "
                    "to N8P. Both boards' bottom SRB pins are joined with a Y-splitter to the REF "
                    "electrode (CPz); the Cyton bottom BIAS pin goes to GND (AFz). Source: "
                    + OPENBCI_GUIDE + ".",
                    PHANTOM_CRITERION_LEAD
                    + PHANTOM_CRITERION_PLACEHOLDER
                    + ". The cap is "
                    + CAP_FACT
                    + ".",
                ],
            },
            {
                "title": "The headset and the refresh rate",
                "paragraphs": [
                    "A Meta Quest 2 is placed over the phantom and shows the same fully white scene "
                    "throughout, so only the refresh rate changes. Before an epoch begins, the software "
                    "requests the refresh rate and records what the browser and the headset (through "
                    "Android Debug Bridge) report. These checks confirm the requested state; they are "
                    "not an independent optical measurement of the refresh rate.",
                    SETTLING_LEAD + SETTLING_PLACEHOLDER + ".",
                ],
            },
            {
                "title": "Runs, refresh-rate order and 10-second epochs",
                "paragraphs": [
                    "One Run is a continuous recording of 96 epochs of 10 seconds. Each refresh rate is "
                    "shown in 24 of them. The order of the four rates is varied on purpose: all 24 possible "
                    "orders of the four rates occur once in every Run, and every second Run is the exact "
                    f"reverse of the one before it (a reversal pair). The {w.runs} Runs are therefore {w.pairs} reversal "
                    f"pairs, and in total {w.slices:,} epochs were analysed. The order balances slow drifts in the "
                    "equipment so that they cannot masquerade as a refresh-rate effect.",
                    "A Run is accepted or rejected as a whole. Missing or saturated data are never "
                    "repaired by dropping channels, samples or epochs; a failed attempt is kept and its "
                    "pair is re-recorded.",
                ],
            },
            {
                "title": "Do the two recordings need to be synchronised?",
                "paragraphs": [
                    "Not sample by sample. The two recordings run on independent clocks, and the analysis "
                    "never compares one SD-card sample with one live-stream sample. What is needed is to "
                    "know, for every epoch and in each recording separately, which refresh rate was on. "
                    "Markers written into the data stream by the board locate the switch-overs in both "
                    "recordings (D-76), so each epoch can be cut out of each recording and labelled with "
                    "its refresh rate.",
                ],
            },
        ],
    }


def reading_guide(run_count: int | None = None) -> dict:
    """The reading guide; below the decision floor (PM pm162, the decided minimum) its tables
    paragraph describes the descriptive-only verdict cell instead of 'Not supported'."""

    n = validate_run_count(run_count if run_count is not None else study_run_count())
    if decisions_issued_for(n):
        return READING_GUIDE
    guide = deepcopy(READING_GUIDE)
    guide["subsections"][0]["paragraphs"] = [
        READING_GUIDE_TABLES_LEAD
        + "Positive means more power with the headset at that rate. Look at the confidence "
        f"interval. No hypothesis decision is issued: {n} Runs were analysed and decisions need at least "
        f"{MAIN_DECISION_MINIMUM_RUNS}, so each confirmatory row's decision cell reads 'Descriptive only'.",
        READING_GUIDE_BOTH_FORMS_BELOW_FLOOR,
        READING_GUIDE_EXPLORATORY,
    ]
    return guide


#: D-178/D-179 (methodology-review M-F3, stats-review S-F3): the reading guide names the four
#: confirmatory tables, their both-forms and equivalence tables, and the two exploratory tables.
READING_GUIDE_TABLES_LEAD: Final[str] = (
    "The confirmatory results are four tables, one per confirmatory family (H1, H2a.1, H2a.2 and H2b.2). "
    "Each of the four tables has eight rows: one per refresh rate on each of the two regions "
    "(whole head; Fp1 and Fp2). The effect is the power at the "
    "target frequency with the headset at that refresh rate minus the power at the same "
    "frequency with the headset at the safe rates, in decibels, within one recording and region. "
)
READING_GUIDE_BOTH_FORMS_LEAD: Final[str] = (
    "After them, one table per confirmatory family shows each test in both forms, on the Runs and on "
    "the reversal-pair means, beside the run-order check (its trend p value and the lag-1 correlation of "
    "neighbouring Runs), which designates the form that decides; the other form decides nothing. "
)
#: PM pm413: the legend line under the labels (the reading guide and the equivalence tables).
BOTH_LABELS_LEGEND: Final[str] = (
    "A test can show both a detected effect and equivalence within ±3 dB; together they mean a real "
    "effect smaller than 3 dB."
)
READING_GUIDE_BOTH_FORMS: Final[str] = (
    READING_GUIDE_BOTH_FORMS_LEAD
    + "The same table gives two one-sided equivalence tests per test, against -3 dB and +3 dB, "
    "and one label: 'effect detected' when the test is significant after Holm's correction; "
    "'equivalent within 3 dB' when it is not and the 90% interval of the effect lies inside -3 to "
    "+3 dB, so, at the 5% level, the data rule out an effect as large as a doubling (+3 dB) or a "
    "halving (-3 dB) of the power; 'inconclusive' when neither "
    "holds: the data neither show an effect nor rule out one of 3 dB. A test that is both significant "
    "and within 3 dB is labelled 'effect detected' with '(also within ±3 dB)' beside it. "
    + BOTH_LABELS_LEGEND + " Only the "
    "designated form gets a label. The equivalence tests are secondary and never change a verdict."
)
READING_GUIDE_BOTH_FORMS_BELOW_FLOOR: Final[str] = (
    READING_GUIDE_BOTH_FORMS_LEAD
    + "The same table gives the two one-sided equivalence tests, against -3 dB and +3 dB, and the 90% "
    "interval of each test, reported descriptively: no label is issued below the decision floor, so the "
    "label cell reads 'Descriptive only'."
)
READING_GUIDE_EXPLORATORY: Final[str] = (
    "Then two exploratory tables, one each for H2a.3 and H2b.3 (the 3rd harmonics, D-178), in the same "
    "layout, with the run-order check and the other form beside each test. They are in no confirmatory "
    "Holm family and decide nothing: at every Run count their decision cell reads 'Exploratory (no "
    "decision)'. Their exploratory figure is the one-sided p, not adjusted; the column beside it gives "
    "the Holm-adjusted p within each family. Both are exploratory and neither supports a claim."
)

READING_GUIDE: Final[dict] = {
    "id": "reading-guide",
    "narrative": (
        "Before the results, here is what each figure and table shows and what to look for. "
        "Each one is named again, with its own one-line pointer, where it appears."
    ),
    "subsections": [
        {
            "title": "The results tables (one per hypothesis family)",
            "paragraphs": [
                READING_GUIDE_TABLES_LEAD
                + "Positive means more power with the headset at that rate. Look at the confidence "
                "interval and the verdict; 'Not supported' means the data did not show the effect, "
                "not that it is absent.",
                READING_GUIDE_BOTH_FORMS,
                READING_GUIDE_EXPLORATORY,
            ],
        },
        {
            "title": "The largest-compatible-interference table",
            "paragraphs": [
                "For every test this table gives the largest interference still compatible with the data "
                "(upper end of the two-sided 95% interval) beside the smallest interference this setup could have "
                "detected. Look for tests where the largest compatible value is large: those are tests "
                "that could not rule out a considerable interference.",
            ],
        },
        {
            "title": "The effect figures",
            "paragraphs": [
                "The effect figures draw the same effects as the tables, with their 95% intervals, one "
                "panel per harmonic. Look at whether an interval sits clearly above zero.",
            ],
        },
        {
            "title": "The spectra, the power maps and the effect maps",
            "paragraphs": [
                "A spectrum plots power against frequency; look for peaks that move with the refresh "
                "rate. A power map shows the power at a target frequency over the 16 channels; an effect "
                "map shows the same after subtracting the safe-rate power (refresh on minus control). "
                "Look for channels that stand out, which would point to where on the cap the "
                "interference couples in. Both are descriptive and decide nothing.",
            ],
        },
        {
            "title": "The scans of every channel and frequency",
            "paragraphs": [
                "These tables scan beyond the predicted targets, over every channel and frequency, for "
                "any difference between refresh rates. Look at whether anything survives the "
                "correction for the very many tests; they are exploratory.",
            ],
        },
    ],
}


#: stats-review S-F6: an output saved before D-178/D-179 (no ``confirmatory_family_ids``) holds six
#: confirmatory families, no equivalence tests and only the designated form of each test. Its report
#: is worded with these substitutions (the same precedent as the F8 four-test wording above), so no
#: four-family sentence stands beside its six confirmatory tables. Applied by :func:`six_family_wording`.
SIX_FAMILY_SCOPE: Final[str] = "six_confirmatory_families_before_d178"
SIX_FAMILY_THIRD_HARMONIC: Final[str] = (
    "The saved analysis this report reads was made before the third-harmonic families were made "
    "exploratory (D-178): all six families are confirmatory in it, and the report shows them exactly as saved."
)
#: Paragraphs that describe only what a pre-D-178 output does not hold; dropped from lists.
SIX_FAMILY_DROPPED_PARAGRAPHS: Final[frozenset[str]] = frozenset({
    EQUIVALENCE_PARAGRAPH,
    APPENDIX_EQUIVALENCE_PARAGRAPH,
    READING_GUIDE_BOTH_FORMS,
    READING_GUIDE_BOTH_FORMS_BELOW_FLOOR,
    READING_GUIDE_EXPLORATORY,
})
SIX_FAMILY_WORDING: Final[tuple[tuple[str, str], ...]] = (
    # The calibration and run-dependence sentences (eeg.reports.calibration_figures,
    # eeg.reports.dependence_figures): a six-family output quotes the six-family figures. Whole
    # sentences, so these come first, before any substitution below could alter them.
    (across_family_sentence(), across_family_sentence(DECLARED_RATE_CALIBRATION, six_family=True)),
    (
        across_family_appendix_sentence(),
        across_family_appendix_sentence(DECLARED_RATE_CALIBRATION, six_family=True),
    ),
    (run_order_calibration_sentence(), run_order_calibration_sentence(DECLARED_RATE_CALIBRATION, six_family=True)),
    (run_order_dependence_sentence(), run_order_dependence_sentence(SIX_FAMILY_DEPENDENCE, six_family=True)),
    (THIRD_HARMONIC_PARAGRAPH, SIX_FAMILY_THIRD_HARMONIC),
    (
        "recording (four confirmatory; the two third-harmonic families, H2a.3 and H2b.3, are exploratory and "
        "decide nothing), ",
        "recording, ",
    ),
    (" The 3rd-harmonic panel is exploratory (D-178) and decides nothing.", ""),
    ("each confirmatory family keeps its own", "each family keeps its own"),
    ("Each confirmatory family keeps its own", "Each family keeps its own"),
    ("each confirmatory family is corrected on its own", "each family is corrected on its own"),
    ("Each confirmatory family is corrected on its own", "Each family is corrected on its own"),
    ("Across the four confirmatory families together", "Across all six families together"),
    (
        "within each of the four confirmatory families (eight tests each: four refresh rates on two regions) "
        "only; the two exploratory third-harmonic families are in no confirmatory Holm family (D-178), and the "
        "simulated chance of at least one false positive across the confirmatory families is",
        "within each of the six families (eight tests each: four refresh rates on two regions) only, and the "
        "simulated chance of at least one false positive across all six families is",
    ),
    (" H2a.3 and H2b.3 are exploratory (D-178).", ""),
    (
        "The confirmatory tests form four families, H1, H2a.1, H2a.2 and H2b.2, each with eight tests",
        "The tests form six families, one per harmonic and recording, each with eight tests",
    ),
    (
        " The two third-harmonic families (H2a.3, H2b.3) are exploratory and decide nothing. Beside each "
        "confirmatory test, two one-sided equivalence tests against -3 and +3 dB are reported (secondary, test "
        "by test).",
        "",
    ),
    (
        "The confirmatory results are four tables, one per confirmatory family (H1, H2a.1, H2a.2 and H2b.2). "
        "Each of the four tables has eight rows",
        "Each of the six tables has eight rows",
    ),
    ("so each confirmatory row's decision cell", "so each row's decision cell"),
    *(
        (f"({names} {verb} exploratory since D-178.) ", "")
        for names, verb in (("H2a.3", "is"), ("H2b.3", "is"), ("H2a.3 and H2b.3", "are"))
    ),
    # PM pm446 item 9 (FAMILY_COUNT_WORDING): the family count, back to six for such an output.
    (
        "The tests are grouped into four confirmatory families and two exploratory families, one per "
        "harmonic and recording (the exploratory ones are the two third-harmonic families, H2a.3 and H2b.3, "
        "which decide nothing), ",
        "The tests are grouped into six families, one per harmonic and recording, ",
    ),
    (
        "There are four confirmatory families and two exploratory families (H2a.3 and H2b.3), "
        "one per harmonic and recording",
        "There are six families, one per harmonic and recording",
    ),
    # The analysis-flow teaching diagram (eeg.reports.explanatory_figures).
    (
        "Four confirmatory families (the two 3rd-harmonic families exploratory), each with eight tests:",
        "Six families (one per harmonic and recording), each with eight tests:",
    ),
)
#: Phrases that belong to the D-178/D-179 wording only; none may survive :func:`six_family_wording`.
FOUR_FAMILY_MARKERS: Final[tuple[str, ...]] = (
    "four confirmatory", "Four confirmatory", "Four of the six", "each confirmatory family",
    "Each confirmatory family", "exploratory and decide nothing", "3rd-harmonic panel is exploratory",
    "equivalent within 3 dB", "one-sided equivalence", "Exploratory (no decision)", "two exploratory",
    "exploratory since D-178", "confirmatory row",
)


def _dropped_for_six_families(item: object) -> bool:
    return isinstance(item, str) and item in SIX_FAMILY_DROPPED_PARAGRAPHS


def six_family_wording(value):
    """S-F6: the same report text, worded for an output saved before D-178/D-179 (six confirmatory
    families). Walks strings, lists, tuples and dicts and returns a new value; list items that are
    one of :data:`SIX_FAMILY_DROPPED_PARAGRAPHS` are dropped. The input is not modified."""

    if isinstance(value, str):
        for old, new in SIX_FAMILY_WORDING:
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [six_family_wording(item) for item in value if not _dropped_for_six_families(item)]
    if isinstance(value, tuple):
        return tuple(six_family_wording(item) for item in value if not _dropped_for_six_families(item))
    if isinstance(value, dict):
        return {key: six_family_wording(item) for key, item in value.items()}
    return value


def analysis_content(run_count: int | None = None) -> dict:
    w = run_wording(run_count)
    return {
        "id": "signal-processing-statistical-methods",
        "merged_ids": ["sampling-path-folding-coordinates", "how-evidence-is-assessed"],
        "narrative": (
            "The flow diagram below shows the whole analysis on one page. Each step is explained below, and every "
            "step that is less simple than the obvious approach says why in a short box."
        ),
        "subsections": [
            box(
                "Worked example (120 Hz; illustrative numbers, not from the data)",
                "Suppose the headset runs at 120 Hz. At the target frequency, in one Run, the power with "
                "the headset at 120 Hz is 20 dB and the average power at the safe rates is 2 dB. The "
                f"effect for that Run is 20 - 2 = 18 dB. Doing this for each of the {w.runs} Runs gives {w.runs} "
                "numbers, one per Run, and a one-sided test (it asks only whether the mean is above zero) "
                "checks whether that mean is reliably above zero.",
                "Why compare inside the same recording? Take a background of 5 units that is present "
                "whatever the headset does (for example noise folded down onto the live stream), plus "
                "2 units from the headset. With the headset on we measure 5 + 2 = 7, with it off 5, "
                "and the difference is 2: the background cancels and only the headset's contribution "
                "is left. That is what 'on minus control' within one recording removes.",
            ),
            {
                "title": "From recording to one number per Run",
                "paragraphs": [
                    "Each 10-second epoch is cut out of the recording and its power spectrum is "
                    "estimated. The power at the predicted frequency is read off for each epoch, "
                    "averaged over the region's channels (all 16 for the whole head; Fp1 and Fp2 for the "
                    "display-proximal pair) and within a refresh rate, converted to decibels, and the refresh rate "
                    "in question is compared with the safe rates to give one effect per Run. The "
                    f"{w.runs} Run effects are tested together (or the {w.pairs} reversal-pair means, see below). The "
                    "formula for the effect is in Appendix A.",
                ],
            },
            {
                "title": "The test over the Runs",
                "paragraphs": [
                    "Each family member is a one-sided one-sample t test on the Run effects, asking whether "
                    f"their mean is above zero; with {w.runs} Runs the test has {w.df_runs} degrees of freedom "
                    f"({w.df_pairs} with the {w.pairs} pair means). Negative effects are opposite to the prediction and give a "
                    "p-value near 1. The equations, with the mean Run effect and its standard deviation "
                    "defined, are in Appendix A.",
                ],
            },
            why_not(
                "Refresh on versus a safe control.",
                "There is no headset-off condition in this design: the headset is always on, at one of "
                "four refresh rates.",
                "A plain comparison of the live stream with the SD card would mix the headset's effect "
                "with everything else that differs between the two recordings (sampling rate, averaging, "
                "noise).",
                "Comparing the headset at one rate with the headset at safe rates, inside one recording, "
                "removes everything that does not change with the refresh rate.",
                "The difference of differences, shown beside the live-stream results, subtracts each "
                "recording's own background first: the live rise minus the SD-card rise.",
            ),
            why_not(
                "Welch's method.",
                "A single plain spectrum of a 10-second epoch is very noisy. Welch's method cuts the "
                "epoch into four overlapping 4-second pieces, windows each and averages their spectra, "
                "trading a little frequency resolution for a much steadier estimate.",
            ),
            why_not(
                "One number per Run.",
                "Epochs from the same Run share the same cap, gel and drift, so they are not independent "
                f"of each other. Treating all {w.slices:,} epochs as independent would make the evidence look "
                "stronger than it is. The Run (or the reversal pair) is the independent unit; the "
                "epoch-level dependence is reported as a descriptive table in the results.",
            ),
            why_not(
                "Averaging power before converting to decibels.",
                "Decibels are a logarithm. Averaging logarithms of noisy power values gives a different "
                "(biased) answer from the logarithm of the average. We average the power within a Run "
                "and refresh rate first and take the logarithm afterwards.",
            ),
            {
                "title": "Which comparisons are safe, and why",
                # stats-review S1: no frequency, distance or control list is written here. They depend on
                # the declared display rates, so they are printed only in the control-list table, which
                # is built from the saved control registry.
                "paragraphs": [
                    "A refresh rate can serve as a control for a target frequency only if none of its own "
                    "first four harmonics lands within the exclusion distance of that target in the same "
                    "recording. The exclusion distance (the leakage distance plus a small margin, because "
                    "the targets are built at the declared display rates) is read from the saved control "
                    "registry and printed under the table 'Which refresh rates are safe controls, recording "
                    "by recording'. Some coincidences are unavoidable: where a harmonic of another refresh "
                    "rate folds onto or next to a target, that rate is not a control for it.",
                    "Each recording has its own control list (D-82). Because folding differs between the "
                    "SD card and the live stream, a rate may be safe in one recording and not in the "
                    "other. As a result, some tests rest on fewer control rates than others, some on a "
                    "single one; the table lists, from the saved control registry, every target's position "
                    "and its controls in each recording. Where two components reach the same target, they "
                    "exclude each other as controls.",
                    "A component with no safe control at all is reported as not evaluable; no result "
                    "is forced.",
                ],
            },
            {
                "title": "The hypothesis families" if polish.FAMILY_COUNT_WORDING else "The six hypothesis families",
                "paragraphs": [
                    (
                        "There are four confirmatory families and two exploratory families (H2a.3 and H2b.3), "
                        "one per harmonic and recording (D-78), each with eight tests: one per "
                        if polish.FAMILY_COUNT_WORDING
                        else "There are six families, one per harmonic and recording (D-78), each with eight tests: one per "
                    )
                    + "refresh rate on each of two regions fixed by position before any Main data (D-149), "
                    + REGION_SCOPE_PLAIN + ". The pair is kept because interference from the display may be "
                    "strongest at the nearest electrodes and diluted in a sixteen-channel mean; the whole head is "
                    "kept because interference through the cables, the reference or the bias electrode would reach "
                    "every channel. Neither region gates the other. "
                    "H1 asks whether the interference exists: power at the unfolded 1st harmonic "
                    "(72, 80, 90, 120 Hz) in the SD-card recording. H2a.1, H2a.2 and H2a.3 ask whether "
                    "the folded 1st, 2nd and 3rd harmonics appear at their predicted positions on the "
                    "live stream; H2b.2 and H2b.3 ask the same for the 2nd and 3rd harmonics on the SD "
                    "card. H2 is tested whatever H1 finds, so a null result for H1 never switches the "
                    "aliasing tests off. Harmonics get separate families because they are different "
                    "physical questions and are not all expected to be present.",
                    THIRD_HARMONIC_PARAGRAPH,
                    EQUIVALENCE_PARAGRAPH,
                    (
                        "Each confirmatory family keeps its own 5% false-positive rate (Holm's step-down correction, a standard "
                        "adjustment for several tests, over all eight tests of the family). Across the four confirmatory families together, the chance of at least one false "
                        f"positive is higher: {w.familywise} "
                        f"(D-81 calibration; the simulation is described in {SIMULATION_APPENDIX})."
                    ) if w.runs == SIMULATED_RUN_COUNT else (
                        "Each confirmatory family is corrected on its own (Holm's step-down correction, a standard adjustment for "
                        "several tests, over all eight tests of the family) at a nominal 5% level; "
                        f"{calibration_pointer(w.runs)} (D-81 calibration)."
                    ),
                ],
            },
            why_not(
                "Holm's correction.",
                "Testing eight tests (four refresh rates on two regions) at the 5% level each would give more than a 5% chance of at "
                "least one false alarm per family. Holm's step-down correction keeps the family at "
                + ("5% " if w.runs == SIMULATED_RUN_COUNT else "a nominal 5% ")  # stats-review F7
                + "and is never less powerful than simply dividing 5% by eight.",
            ),
            why_not(
                "Scans with FDR and clusters.",
                "The scans of every channel and frequency involve thousands of tests. Testing each point "
                "on its own at 5% would flag hundreds of chance results. False-discovery-rate control and "
                "cluster permutation tests keep the expected share of false findings low and respect "
                "that neighbouring channels and frequencies are related.",
            ),
            {
                "title": "Raw decides; filtered forms support",
                "paragraphs": [
                    "Three forms of the data are analysed in full (D-79). The raw form decides: it is the "
                    "recorded signal without any filtering. The second form adds a 1 Hz high-pass filter "
                    "and a 50 Hz notch filter, and the third also adds a 40 Hz low-pass filter, which is "
                    "what a typical laboratory pipeline would do; these two are supporting. The question "
                    "the third form answers is whether the folded interference survives a typical lab "
                    "pipeline. Targets above 40 Hz are not applicable for the low-pass form, because the "
                    "filter removes them before analysis, and are reported as such.",
                ],
            },
            why_not(
                "The run-order check and the switch to pair means.",
                "Neighbouring Runs can resemble each other (drift in the equipment, for example). If "
                f"neighbouring Runs are positively related, the {w.runs} Runs carry less independent "
                f"information than {w.runs} and the test would be too eager, so that recording's test uses the "
                f"{w.pairs} reversal-pair means instead (D-81). A negative relationship between neighbours makes "
                "the test more cautious, not more eager, so it does not trigger the switch. The check "
                "is made separately for every test in its own recording and region.",
            ),
        ],
    }


ROBUSTNESS_NARRATIVE: Final[str] = (
    "The primary test is the one-sided t test on the Run effects, shown in the results tables. "
    "Everything in this section is an extra check of how stable that answer is. None of these "
    "checks can overturn or replace the primary result."
)


#: D-160 report note (fixed text; reads no data). The per-Run flag counts are the appendix
#: slice-placement table's C3b column, which extraction already records.
CARD_ROW_LOSS_LIMITATION: Final[str] = (
    "Card samples lost at slow card writes (D-160). While it writes to its memory card the "
    "board sometimes pauses and loses samples (or stops sampling); those samples are missing "
    "from the card file, and the "
    "board's sample counter does not show the gap. Card epochs with such a loss are kept as "
    "recorded: each is still the 2,500 consecutive card samples from its start, so an epoch "
    "with a pause inside it spans 10 s plus the pause. Nothing is padded, interpolated, cut "
    "out or re-placed, and no epoch is excluded for it. The software finds a pause from the "
    "marker timing between one condition-onset marker and the next (about 22 s apart) and "
    "flags every epoch whose stretch between those markers holds a pause longer than 8 ms "
    "(about two samples), whether the pause fell inside the 10 s, before the epoch's start "
    "(an uncertain start, D-115) or after its end; the last epoch of each Run has no reading, "
    "because no onset marker follows it. The flagged epochs are listed per Run in Appendix C, "
    "table 'Epoch placement on the computer's clock', column 'C3b: hidden pause between "
    "frames'. The flag therefore marks "
    "more epochs than actually contain a loss. A synthetic instrument test, not a result of "
    "this study: 20 simulated full-length campaigns of white noise and tones, with card rows removed "
    "in the sizes of a test sitting's card losses, at their located or inferred positions, and "
    "otherwise drawn within their measured intervals or, as a worst case, put in the middle of "
    "the epoch. Removing the rows changed no confirmatory card-recording decision when every test "
    "detected the tone with or without them; at most 2 of the confirmatory card-recording "
    "decisions changed near the detection threshold (at most 1 with no tone), an upper bound from "
    "the original check of 480 card tests; and moved the active condition's target power, averaged "
    "over the 24 runs, by at most 0.015 dB (the maximum over all 480)."
)

#: Added note on the appendix slice-placement table (D-160).
CARD_ROW_LOSS_PLACEMENT_NOTE: Final[str] = (
    "A C3b listing means a board pause lies somewhere between the epoch's onset frame and the "
    "next one: inside the epoch, before its start or after its end. An SD epoch with a pause "
    "inside it is kept as recorded and spans 10 s plus the pause (D-160)."
)


IMPLICATIONS: Final[dict] = {
    "id": "interpretation-limitations",
    "narrative": (
        "What the results mean for an EEG + VR experiment, and where they stop applying."
    ),
    "subsections": [
        {
            "title": "Limits of what was tested",
            "paragraphs": [
                "The phantom is a watermelon, not a head, and no neural activity was recorded. "
                "Results apply to the four tested refresh rates, to harmonics 1 to 3, to the two "
                "recordings, and to this hardware and configuration. The refresh-rate checks "
                "(browser and Android Debug Bridge) confirm the requested state but are not an "
                "independent optical measurement. The live stream is an averaged, halved recording, "
                "not a second independent measurement of the same signal.",
                CARD_ROW_LOSS_LIMITATION,
            ],
        },
    ],
}


#: Where the appendix's control-selection paragraph names the exclusion distance; filled from the
#: saved component registry when the appendix is built (``eeg/reports/appendix.py``), the same
#: values Table 6 prints. The report layer never imports the analysis package.
CONTROL_EXCLUSION_TOKEN: Final[str] = "{control_exclusion_distance}"


def control_exclusion_words(guard_hz: object = None, leakage_hz: object = None, margin_hz: object = None) -> str:
    """The control-exclusion distance in words, from the saved registry's numbers (R1).

    With no saved number the text names the rule without one rather than carrying a second copy
    of the value.
    """

    is_num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)  # noqa: E731
    if not is_num(guard_hz):
        return "centre-to-centre distance from the target (the leakage distance plus the control margin)"
    detail = (
        f" ({float(leakage_hz):g} Hz leakage distance plus a {float(margin_hz):g} Hz margin)"
        if is_num(leakage_hz) and is_num(margin_hz) else ""
    )
    return f"{float(guard_hz):g}-Hz centre-to-centre distance from the target{detail}"


def appendix_a_subsections(run_count: int | None = None) -> list[dict]:
    w = run_wording(run_count)
    return [
        {
            "title": "Refresh verification and retained intervals",
            "paragraphs": [
                "Before a retained interval begins, the software records the requested refresh rate, the "
                "browser-reported WebXR rate, and Android Debug Bridge evidence from the headset. Screenshot "
                "and marker evidence are retained where required. Verification happens outside the analysed "
                "interval, and the scene remains full white throughout.",
                "The separate 1.5-second filter-isolation context is used only when validating "
                "continuous-filter boundaries; it does not define physical display settling.",
            ],
        },
        {
            "title": "Signal processing in full",
            "paragraphs": [
                "Three data forms are analysed in full (D-79). The raw form, which decides, preserves the "
                "recorded signal without filtering, so it includes slow baseline drift and 50-Hz mains "
                "interference as well as the component structure of interest. The first supporting form uses a "
                "fourth-order Butterworth 1-Hz high-pass filter followed by a 50-Hz notch with Q = 30; the "
                "second adds a fourth-order Butterworth 40-Hz low-pass filter, as a typical laboratory "
                "pipeline would, and its targets above 40 Hz are reported as not applicable. The filters "
                "barely touch the target frequencies, which is why the three forms are expected to agree "
                "closely.",
                "Welch power spectral density uses four periodic 4-second Hann segments beginning at 0, 2, 4, "
                "and 6 seconds, with 50% overlap, constant detrending, and a native 0.25-Hz frequency grid. "
                "Target power integrates the predefined 0.5-Hz band either side of the target. Within one "
                "Run, refresh rate, component and recording, linear target-band power is averaged over 24 "
                "epochs and over the region's channels (the 16 channels for the whole head; Fp1 and Fp2 for the "
                "display-proximal pair, with equal weight) before that Run cell is converted once to decibels. "
                "Both regions come from the same epoch values; no region is computed from the other.",
            ],
        },
        {
            "title": "Control selection in full",
            "paragraphs": [
                "For each target component, every other refresh rate begins as a possible control. The "
                "predicted 1st- to 4th-harmonic positions of each possible control are checked on each "
                "recording separately (D-82). A control is excluded if one of those positions lies within the "
                "predefined inclusive " + CONTROL_EXCLUSION_TOKEN + ". Every remaining collision-safe control is kept "
                "with equal weight, and active and control power are measured at exactly the same target "
                "position and window in the same recording.",
            ],
        },
        {
            "title": "Statistics in full",
            "equation_ids": ["run_level_effect", "primary_t_test"],
            "paragraphs": [
                "In the first equation, r is the Run, s the recording, c the target component, P the Run-cell "
                "power in decibels, C_c the collision-safe control set and K_c its number of equally weighted "
                "rates; the effect D is power with the headset at the tested rate minus the average over the "
                "controls. In the second, D-bar is the mean Run effect, s_D its sample standard deviation, and "
                f"n = {w.runs} Runs ({w.pairs} pair means).",
                "Each test is the one-sided one-sample t test on the Run effects described in Section 5, with "
                "the ordinary two-sided 95% t interval of the mean effect. If all effects are identical, a "
                "predefined deterministic limiting rule is used and no artificial variance floor is added. "
                "Holm's step-down correction is applied within each of the four confirmatory families (eight tests each: four "
                "refresh rates on two regions) only; the two exploratory third-harmonic families are in no confirmatory "
                "Holm family (D-178), and the "
                f"simulated chance of at least one false positive across the confirmatory families is {w.familywise_appendix}.",
                APPENDIX_EQUIVALENCE_PARAGRAPH if polish.FORMULAS_IN_WORDS else _APPENDIX_EQUIVALENCE_ASCII,
                "Run-order check (D-81): for each test in its own recording and region, the detrended lag-1 "
                f"autocorrelation r1 of the {w.runs} Run effects and a linear trend against Run number are "
                f"computed. The test switches to the {w.pairs} reversal-pair means when r1 exceeds +0.3 or the trend "
                "p-value is below 0.05, or when the check cannot be evaluated; a negative r1 does not trigger "
                "the switch. Both statistics are always computed and reported.",
                "Epoch-level dependence (D-80), descriptive only: per component and recording, the lag-1 "
                "autocorrelation of epochs within a Run, the intraclass correlation (share of variation "
                "between Runs) and the effective number of independent epochs. Counting epochs as independent "
                "would have added apparent power but would overstate the evidence, so it is not done and no "
                "decision uses these numbers.",
                "Largest compatible interference (D-82 c): the upper end of the two-sided 95% t "
                "interval of each deciding-form test (the same interval as in the family tables), shown beside the D-44/D-54 minimum detectable "
                "amplitude of the same component, recording and region. Nothing is inferred from it and a bound never "
                "shows that a refresh rate is safe.",
            ],
        },
        {
            # pm574 A1: the simulation described here, not by a repository path.
            "title": "How the error rates and power were simulated",
            "paragraphs": simulation_method_paragraphs(w.runs),
        },
        {
            "title": "Sensitivity: minimum detectable amplitude",
            "paragraphs": [SENSITIVITY_TABLE_METHODS_PARAGRAPH],
            "equation_ids": ["minimum_detectable_amplitude"],
        },
        {
            "title": "Epoch-level mixed model (exploratory)",
            "paragraphs": [
                "A predefined linear mixed model is fitted separately on each recording, on the whole-head aggregate only (the SD card recording and "
                f"the live stream), using that recording's {w.slices:,} epochs, with refresh rate, time within the "
                "Run, and a random intercept for Run. An epoch-level random term is not fitted: each epoch has one "
                "observation per recording, so it cannot be told apart from the residual. It is exploratory "
                "and additional context only: it issues no decision and cannot replace the Run-level test.",
            ],
            "equation_ids": ["lmm_sensitivity"],
        },
        {
            "title": "Mains-frequency tracking",
            "paragraphs": [
                "Mains-frequency tracking supplies descriptive acquisition context. Each point is a "
                "retained-epoch median from a tracker observation that met the saved stable-lock checks: at "
                "least 3 dB prominence, at least 1 dB distinct-peak margin, no search-edge peak, and three "
                "secure updates agreeing within 0.05 Hz. Secure updates refresh the held estimate; the third "
                "consecutive poor update changes the tracker state to WEAK. Points are ordered by accepted "
                "Run and retained epoch; gaps denote unavailable observations. These observations are not "
                "independent experimental replications.",
            ],
        },
        {
            "title": "Internal identifiers",
            "paragraphs": [
                "Hypothesis families are named H1, H2a.1, H2a.2, H2a.3, H2b.2 and H2b.3 (D-78): H1 is the "
                "unfolded 1st harmonic on the SD card, H2a the folded harmonics on the live stream, H2b the "
                "folded harmonics on the SD card. H2a.3 and H2b.3 are exploratory (D-178).",
            ],
        },
    ]

def appendix_sections(run_count: int | None = None) -> list[dict]:
    letters = "BC" if polish.APPENDIX_WITHOUT_DECISION_INDEX else "CD"
    return [
        {
            "id": "appendix-a-full-methods",
            "title": "Appendix A: Full methods for specialists",
            "narrative": (
                "Statistics in full, sensitivity, mains tracking, whole-spectrum scans, secondary tests "
                "and the run-order checks. Every value is read from a saved analysis artifact."
            ),
            "subsections": appendix_a_subsections(run_count),
        },
        # pm446 (report polish): the report and appendix carry no decision references, so the
        # former Appendix B (decision index) is gone; the index stays in the report bundle only.
        *([] if polish.APPENDIX_WITHOUT_DECISION_INDEX else [{
            "id": "appendix-b-decision-index",
            "title": "Appendix B: Decision index",
            "narrative": (
                "Every decision cited in this report, with its recorded text. The decision index "
                "is also saved beside the report as decision_index.html and decision_index.md."
            ),
        }]),
        {
            "id": "appendix-c-glossary",
            "title": f"Appendix {letters[0]}: Glossary",
            "narrative": "Terms used in the main text.",
        },
        {
            "id": "appendix-d-data-accounting-provenance",
            "title": f"Appendix {letters[1]}: Data accounting and provenance",
            "narrative": (
                "Quality-control tables, digests and software versions."
            ),
        },
    ]

def glossary_terms(run_count: int | None = None) -> list[tuple[str, str]]:
    w = run_wording(run_count)
    return [
        ("Alias / aliasing", "A frequency above half the sampling rate that is recorded as a lower, false frequency."),
        ("Cluster FWE", "A test of whether a connected patch of channels and frequencies stands out, corrected for the many patches examined."),
        ("Control condition", "A refresh rate that does not disturb the target frequency, used for comparison."),
        ("dB (decibel)", "Ten times the base-10 logarithm of a power ratio; +3 dB is about a doubling of power."),
        ("Difference of differences", "The rise in power on the live stream at a target frequency minus the rise on the SD card at the same frequency."),
        ("Epoch", "One 10-second stretch of one Run at one refresh rate."),
        ("GG ε", "A correction factor of at most 1 that the repeated-measures analysis of variance applies when its equal-variance assumption fails."),
        ("Harmonic", "A multiple of a frequency: the 2nd harmonic of 72 Hz is 144 Hz."),
        ("Hodges–Lehmann", "A rank-based estimate of the typical effect that does not assume normally distributed values."),
        ("Holm", "A step-down correction that keeps the chance of any false positive within a family of tests at 5%."),
        ("Live stream", "The recording that reaches the computer over the OpenBCI radio link at 125 samples per second."),
        ("Minimum detectable amplitude", "The smallest interference amplitude, at the electrode, that the recorded noise would have let the test detect."),
        ("Nyquist frequency", "Half the sampling rate: 125 Hz for the SD card, 62.5 Hz for the live stream."),
        ("One-sided", "A test that asks only whether the effect is above zero, the predicted direction."),
        ("Partial η²", "The share of variation that one term of the analysis of variance explains once the other terms are removed."),
        ("Pointwise FDR", "A limit on the expected share of false findings among all flagged channel-by-frequency points."),
        ("PSD (power spectral density)", "Power per unit of frequency, the quantity plotted in a spectrum."),
        ("Reversal pair", "Two consecutive Runs, the second with the refresh-rate order reversed."),
        ("Run", f"One continuous recording of 96 epochs; the {w.runs} Runs are the independent units of the tests."),
        ("Safe control rate", "A refresh rate whose first four harmonics all miss the target frequency in that recording by more than the exclusion distance saved in the control registry, used as a comparison."),
        ("SD card", "The recording the Cyton board writes to its own card at 250 samples per second, with no averaging."),
        ("Welch's method", "A way of estimating a spectrum by averaging the spectra of many short overlapping segments."),
    ]


#: The prose for the configured study count (24 as preregistered), for callers that read it without a Run count.
SUMMARY_PARAGRAPHS: Final[list[str]] = summary_paragraphs()
APPENDIX_A_SUBSECTIONS: Final[list[dict]] = appendix_a_subsections()
APPENDIX_SECTIONS: Final[list[dict]] = appendix_sections()
GLOSSARY_TERMS: Final[list[tuple[str, str]]] = glossary_terms()


#: pm575 item 3 / pm577: findings confirmed by inspecting one saved analysis's recordings, quoted in a
#: figure caption of that analysis's report only. Keyed by the saved analysis id and its creation time.
CONFIRMED_DATA_FINDINGS: Final[dict] = {
    ("analysis_20261210_001", "2026-12-10T06:51:25.963068+00:00"): {
        "publication_welch_psd_wireless": (
            "The saved QC records and figure data point to one such epoch in this campaign: Run 8, live stream, "
            "epoch 67, headset at 90 Hz, most likely one corrupt board sample carried into the live stream."
        ),
    },
}


def confirmed_finding(manifest: dict, chart_id: str) -> str:
    key = (str((manifest or {}).get("analysis_id")), str((manifest or {}).get("created_at")))
    return CONFIRMED_DATA_FINDINGS.get(key, {}).get(chart_id, "")
