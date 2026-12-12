"""Plain-English glosses inserted at a statistical term's first use in the report.

(c). Target reader: a neuroscientist without a statistics
specialisation (the same target reader). PM4 §3's own
MAJOR-severity readability findings already name this requirement generally
("every variable defined at first use incl. Stream × Condition vs per-path
Condition"); this module gives it one concrete, testable mechanism: a fixed
gloss per term, plus a pure first-use injector that inserts "term (gloss)"
the first time a term appears in an ordered stream of paragraph text, and
leaves every later occurrence of that term untouched.

This module never rewrites what a paragraph *says* -- ``GLOSSARY`` values
are fixed, plain-English explanations of vocabulary, not restatements of a
scientific finding, and ``insert_first_use_glosses`` only ever inserts text
immediately after a term's own first occurrence; it never edits, reorders,
or removes anything already there.
"""

from __future__ import annotations

import re
from typing import Final


# Eleven terms named by the (c) dispatch, in no particular
# order (the injector below determines actual first-use order from the
# document text itself, not from this dict's iteration order). The original
# commit message undercounted this as "ten" -- review finding
# (MINOR) -- there are eleven keys below.
GLOSSARY: Final[dict[str, str]] = {
    "Stream": (
        "which of the two simultaneous recordings a value came from -- the "
        "physical SD-card recording or the reconstructed wireless recording"
    ),
    "Condition": (
        "which of the four tested Meta Quest 2 display refresh rates (72, 80, "
        "90, or 120 Hz) was active when a value was recorded"
    ),
    "Stream × Condition": (
        "a comparison that treats recording path and refresh setting as two "
        "separate factors together, as distinct from a per-path Condition "
        "comparison, which looks at refresh setting within one recording path "
        "at a time and is what the primary analysis actually uses"
    ),
    "Holm": (
        "the Holm step-down procedure, a way of adjusting several p-values "
        "computed in the same family of comparisons so that the chance of at "
        "least one false positive across the whole family stays controlled, "
        "without assuming the comparisons are statistically independent"
    ),
    "one-sided": (
        "a statistical test that only asks whether an effect is greater than "
        "zero in the predicted direction, rather than asking whether it "
        "differs from zero in either direction"
    ),
    "Hodges–Lehmann": (
        "the Hodges-Lehmann estimator, a robust, rank-based estimate of a "
        "typical (median-like) effect size that does not assume the "
        "underlying values are normally distributed, reported alongside the "
        "Wilcoxon signed-rank test"
    ),
    "cluster FWE": (
        "cluster familywise-error-rate correction: a way of testing whether a "
        "connected region of channels and frequencies survives correction for "
        "multiple comparisons, treating the whole connected region as one test "
        "rather than correcting every point in it separately"
    ),
    "pointwise FDR": (
        "pointwise false discovery rate control: a way of limiting the "
        "expected proportion of false positives among every individually "
        "significant channel-by-frequency point, evaluated point by point "
        "rather than by connected region"
    ),
    "GG ε": (
        "the Greenhouse-Geisser epsilon, a correction factor (at most 1) "
        "applied to the degrees of freedom of a repeated-measures analysis of "
        "variance when the assumption that condition variances and "
        "covariances are equal (sphericity) does not hold; a smaller epsilon "
        "means a larger correction"
    ),
    "partial η²": (
        "partial eta-squared, an effect-size measure for a repeated-measures "
        "analysis of variance term, giving the proportion of variance that "
        "term explains after removing the variance already explained by the "
        "other modelled terms"
    ),
}

# A term may appear in report prose under more than one literal spelling
# (ASCII vs Unicode symbols, or a longer form actually used in the text);
# this maps each *searchable* literal string to the canonical glossary key
# whose text is inserted. Longer/more specific patterns are tried first by
# ``insert_first_use_glosses`` so "Stream × Condition" is glossed as a whole
# rather than "Stream" or "Condition" each separately claiming it first.
_SEARCH_PATTERNS: Final[tuple[tuple[str, str], ...]] = (
    ("Stream × Condition", "Stream × Condition"),
    ("Stream x Condition", "Stream × Condition"),
    ("Hodges-Lehmann", "Hodges–Lehmann"),
    ("Hodges–Lehmann", "Hodges–Lehmann"),
    ("cluster FWE", "cluster FWE"),
    ("cluster familywise-error-rate", "cluster FWE"),
    ("pointwise FDR", "pointwise FDR"),
    ("pointwise false discovery rate", "pointwise FDR"),
    ("Greenhouse–Geisser ε", "GG ε"),
    ("Greenhouse-Geisser ε", "GG ε"),
    ("GG ε", "GG ε"),
    ("Greenhouse–Geisser epsilon", "GG ε"),
    ("Greenhouse-Geisser epsilon", "GG ε"),
    ("partial η²", "partial η²"),
    ("partial eta-squared", "partial η²"),
    ("partial eta squared", "partial η²"),
    ("one-sided", "one-sided"),
    ("Holm", "Holm"),
    ("Stream", "Stream"),
    ("Condition", "Condition"),
)


def _first_letter_case_insensitive_pattern(literal: str) -> str:
    """Build a regex source matching ``literal`` case-insensitively in its
    first letter only, exactly (including case) in the rest.

     (review) a term whose
    real first use in the report happens to be sentence-initial (for
    example "Cluster familywise-error-rate (FWE) inference...") is
    capitalized only in that first letter -- the rest of the term keeps its
    normal casing. A lowercase-only literal search pattern therefore never
    matches a term's own true sentence-initial first use. This is a general
    fix to the matching logic, not a per-term patch: every entry in
    ``_SEARCH_PATTERNS`` goes through this function, so any term with a
    letter (rather than a symbol) as its first character gets the same
    tolerance, whether or not a sentence-initial occurrence has actually
    been observed in the shipped narrative yet.
    """

    if not literal:
        return re.escape(literal)
    first, rest = literal[0], literal[1:]
    lower, upper = first.lower(), first.upper()
    if lower == upper:
        # Not a cased letter (e.g. starts with a digit or symbol) -- no
        # case-insensitivity to add.
        return re.escape(literal)
    return f"[{re.escape(lower)}{re.escape(upper)}]" + re.escape(rest)


def insert_first_use_glosses(
    paragraphs: list[str], skip_keys: frozenset[str] | None = None
) -> list[str]:
    """Insert "term (gloss)" immediately after each term's true first use.

    ``paragraphs`` is an ordered list of paragraph strings, in the order
    they will actually appear in the rendered document. This function walks
    that order once, finds the first occurrence of each glossary term
    (matching whole words, with the first letter matched case-insensitively
    -- see :func:`_first_letter_case_insensitive_pattern` -- and every
    remaining letter matched exactly to the term's own printed casing)
    across the whole list, and inserts the fixed gloss in parentheses right
    after that occurrence. Every later occurrence of the same term, in the
    same or a later paragraph, is left untouched. A term that never appears
    is simply never glossed -- this function does not force every glossary
    entry into the text.

    ``skip_keys``, if given, names glossary keys this call must never gloss,
    even on their own true first use within ``paragraphs`` -- used by
    :mod:`eeg.reports.report_model` to run a second pass over the fully
    merged report (fixed narrative plus the dynamically appended
    rule-chosen text `results_summary.py` contributes) without re-glossing
    a term whose true first use already got a gloss in an earlier, fixed-
    narrative-only pass.

    Match positions are found in a first pass over the *original*,
    unmodified paragraph text only; insertions are then applied in a second
    pass. This two-pass split matters: a gloss's own text can contain
    another glossary term as an ordinary English word (for example the
    "Stream × Condition" gloss uses the word "Condition"), and scanning
    already-inserted gloss text for further matches would wrongly treat
    that word, inside the gloss, as the term's true first use.
    """

    glossed_keys: set[str] = set(skip_keys or ())
    # paragraph_index -> list of (start, end, matched_text, key), left to right.
    insertions_by_paragraph: dict[int, list[tuple[int, int, str, str]]] = {}
    for index, paragraph in enumerate(paragraphs):
        if not isinstance(paragraph, str) or not paragraph:
            continue
        existing_spans = insertions_by_paragraph.setdefault(index, [])
        for literal, key in _SEARCH_PATTERNS:
            if key in glossed_keys:
                continue
            pattern = re.compile(
                r"(?<![\w])" + _first_letter_case_insensitive_pattern(literal) + r"(?![\w])"
            )
            # A shorter term (e.g. "Condition") matching inside a longer
            # term already recorded in this same paragraph (e.g.
            # "Stream × Condition", tried first -- _SEARCH_PATTERNS lists
            # longer/more specific patterns before their shorter
            # substrings) is not a distinct first use of the shorter term.
            # Walk every match in this paragraph, in order, and take the
            # first one that does not overlap an already-recorded span, so
            # a later, genuinely separate occurrence of the shorter term in
            # the same paragraph still gets glossed.
            for match in pattern.finditer(paragraph):
                if any(
                    match.start() < end and start < match.end()
                    for start, end, _, _ in existing_spans
                ):
                    continue
                existing_spans.append((match.start(), match.end(), match.group(0), key))
                glossed_keys.add(key)
                break

    result: list[str] = []
    for index, paragraph in enumerate(paragraphs):
        pending = insertions_by_paragraph.get(index)
        if not pending or not isinstance(paragraph, str):
            result.append(paragraph)
            continue
        updated = paragraph
        for start, end, matched_text, key in sorted(pending, key=lambda item: item[0], reverse=True):
            insertion = f"{matched_text} ({GLOSSARY[key]})"
            updated = updated[:start] + insertion + updated[end:]
        result.append(updated)
    return result


def already_glossed_keys(paragraphs: list[str]) -> frozenset[str]:
    """Return the ``GLOSSARY`` keys whose gloss text already appears in ``paragraphs``.

    Used to chain two ``insert_first_use_glosses`` passes over different
    parts of a report (a fixed-narrative-only pass, then a later pass over
    the fully merged document once dynamically appended text has been added)
    without a term getting a second, duplicate gloss inserted at a later
    occurrence: a key is "already glossed" exactly when its own fixed gloss
    text is already present somewhere in the text, which is true if and only
    if an earlier pass already inserted it (the gloss text itself is fixed,
    reviewed prose that never otherwise appears verbatim in the report).
    """

    present: set[str] = set()
    for paragraph in paragraphs:
        if not isinstance(paragraph, str) or not paragraph:
            continue
        for key, gloss in GLOSSARY.items():
            if key not in present and gloss in paragraph:
                present.add(key)
    return frozenset(present)


def _flatten_sections(sections: list[dict]) -> tuple[list[str], list[tuple[int, str, int | None]]]:
    """Walk ``sections`` in fixed render order and return (flat texts, locations).

    ``sections`` entries may use either ``eeg.reports.scientific_report``'s
    ``_SECTION_CONTENT``-shaped dicts or ``eeg.reports.report_model``'s
    already-merged section dicts -- both use the same ``narrative`` /
    ``subsections`` (each with ``paragraphs``) / ``paragraphs`` keys, walked
    in the same order a rendered document actually prints them in
    (``eeg.reports.markdown``), so one flatten/write-back implementation
    serves both the fixed-narrative-only pass and the later full-document
    pass over the merged report.
    """

    flat: list[str] = []
    locations: list[tuple[int, str, int | None]] = []
    for section_index, section in enumerate(sections):
        narrative = section.get("narrative")
        if narrative:
            locations.append((section_index, "narrative", None))
            flat.append(narrative)
        for subsection_index, subsection in enumerate(section.get("subsections") or []):
            for paragraph_index, _paragraph in enumerate(subsection.get("paragraphs") or []):
                locations.append((section_index, f"subsection:{subsection_index}", paragraph_index))
                flat.append(subsection["paragraphs"][paragraph_index])
        for paragraph_index, _paragraph in enumerate(section.get("paragraphs") or []):
            locations.append((section_index, "paragraph", paragraph_index))
            flat.append(section["paragraphs"][paragraph_index])
    return flat, locations


def gloss_sections(sections: list[dict], skip_keys: frozenset[str] | None = None) -> None:
    """Insert first-use glosses into ``sections`` (narrative/subsections/paragraphs) in place.

    Flattens ``sections`` into document order (see :func:`_flatten_sections`),
    runs :func:`insert_first_use_glosses` once over that flat list (passing
    ``skip_keys`` through so a key already glossed by an earlier pass is
    never glossed again), and writes the results back into ``sections``.
    """

    flat, locations = _flatten_sections(sections)
    glossed = insert_first_use_glosses(flat, skip_keys=skip_keys)
    for (section_index, kind, sub_index), text in zip(locations, glossed, strict=True):
        section = sections[section_index]
        if kind == "narrative":
            section["narrative"] = text
        elif kind == "paragraph":
            section["paragraphs"][sub_index] = text
        else:
            subsection_index = int(kind.split(":", 1)[1])
            section["subsections"][subsection_index]["paragraphs"][sub_index] = text


__all__ = [
    "GLOSSARY",
    "insert_first_use_glosses",
    "already_glossed_keys",
    "gloss_sections",
]
