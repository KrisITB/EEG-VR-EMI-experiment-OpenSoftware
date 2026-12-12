"""decision references and the report bundle's decision index.

The results report cites recorded decisions by ID only ("", never
""). Every report bundle carries ``decision_index.html`` and
``decision_index.md``: each decision the bundle cites, with its ID and recorded
text (no dates), behind a clickable table of contents. In-text references in
``report.html`` / ``report.md`` link to the matching index entry; TeX keeps the
plain ID (a cross-file link out of a TeX/PDF document would not resolve).

The decision texts have ONE source of truth, ``decision_registry.yaml`` next to
this module. Each text states the rule in force; the ``source`` field is never
rendered. Pure presentation: nothing here reads analysis data.
"""

from __future__ import annotations

import re
from functools import lru_cache
from html import escape
from pathlib import Path
from typing import Final, Iterable, Mapping

import yaml

from .contracts import ReportError


DECISION_REGISTRY_PATH: Final[Path] = Path(__file__).with_name("decision_registry.yaml")
DECISION_REGISTRY_SCHEMA: Final[str] = "experiment1_report_decision_registry.v1"
DECISION_INDEX_HTML: Final[str] = "decision_index.html"
DECISION_INDEX_MARKDOWN: Final[str] = "decision_index.md"
#: The decision that governs the index itself; always listed.
GOVERNING_DECISION: Final[str] = "D-75"

DECISION_ID: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9])D-(\d{2,3})(?!\d)")
#: A decision ID with a date attached -- what forbids in rendered text.
DATED_DECISION_REFERENCE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9])D-\d{2,3}(?!\d)\s*(?:,|\()\s*(?:human researcher,\s*)?\d{4}-\d{2}-\d{2}"
)
#: The one non-``#`` link a rendered report.html may carry.
DECISION_INDEX_HREF: Final[re.Pattern[str]] = re.compile(r"decision_index\.html#d-\d{2,3}")

_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_HTML_LINK = re.compile(
    r'<a class="decision-ref" href="decision_index\.html#d-\d{2,3}">(D-\d{2,3})</a>'
)
_MARKDOWN_LINK = re.compile(r"\[(D-\d{2,3})\]\(decision_index\.md#d-\d{2,3}\)")


def decision_anchor(decision_id: str) -> str:
    return decision_id.lower()


def _sort_key(decision_id: str) -> int:
    return int(decision_id.split("-", 1)[1])


@lru_cache(maxsize=1)
def _load_registry_file() -> tuple[tuple[str, dict], ...]:
    try:
        document = yaml.safe_load(DECISION_REGISTRY_PATH.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ReportError("report_decision_registry_invalid", str(exc)) from exc
    if not isinstance(document, dict) or document.get("schema_version") != DECISION_REGISTRY_SCHEMA:
        raise ReportError("report_decision_registry_invalid", "Decision registry schema is invalid")
    entries: dict[str, dict] = {}
    for raw in document.get("decisions") or []:
        if not isinstance(raw, dict):
            raise ReportError("report_decision_registry_invalid", "Decision registry entry is invalid")
        decision_id = str(raw.get("id") or "")
        text = raw.get("text")
        status = raw.get("text_status")
        entry = {
            "id": decision_id,
            "title": str(raw.get("title") or "").strip(),
            "text": " ".join(str(text).split()) if text is not None else None,
            "text_status": status,
            "amended_by": [str(item) for item in raw.get("amended_by") or []],
            "superseded_by": [str(item) for item in raw.get("superseded_by") or []],
            "source": str(raw.get("source") or "").strip(),
        }
        if (
            not DECISION_ID.fullmatch(decision_id)
            or decision_id in entries
            or not entry["title"]
            or not entry["source"]
            or (text is None) != (status == "not_recorded")
            or status not in {"recorded", "not_recorded"}
            or _ISO_DATE.search(entry["title"] + " " + (entry["text"] or ""))
        ):
            raise ReportError(
                "report_decision_registry_invalid",
                f"Decision registry entry {decision_id or '?'} is invalid",
            )
        entries[decision_id] = entry
    return tuple(entries.items())


def load_decision_registry() -> dict[str, dict]:
    """The registry as ``{id: entry}``; ``source`` is for audit, never rendered."""

    return {key: dict(value) for key, value in _load_registry_file()}


def cited_decision_ids(texts: Iterable[str]) -> list[str]:
    found = {f"D-{match.group(1)}" for text in texts for match in DECISION_ID.finditer(text)}
    return sorted(found, key=_sort_key)


# ---------------------------------------------------------------- in-text links


def link_html(rendered: str) -> str:
    """Link each ID in already-escaped HTML text to its index entry."""

    return DECISION_ID.sub(
        lambda match: (
            f'<a class="decision-ref" href="{DECISION_INDEX_HTML}#'
            f'{decision_anchor(match.group(0))}">{match.group(0)}</a>'
        ),
        rendered,
    )


def unlink_html(html: str) -> str:
    return _HTML_LINK.sub(r"\1", html)


def link_markdown(text: str) -> str:
    return DECISION_ID.sub(
        lambda match: (
            f"[{match.group(0)}]({DECISION_INDEX_MARKDOWN}#{decision_anchor(match.group(0))})"
        ),
        text,
    )


def unlink_markdown(markdown: str) -> str:
    return _MARKDOWN_LINK.sub(r"\1", markdown)


# ---------------------------------------------------- report text without IDs
#
# The human researcher's request (PM pm446, report polish; supersedes D-75(a) for the
# report): the results report and its appendix carry no decision references. The
# bundle's decision index and technical summary keep them. Presentation only: the
# report's prose comes from code and from saved analysis outputs, so the IDs are taken
# out of the finished display text, never out of a saved record.

_REF = (
    r"(?<![A-Za-z0-9])D-\d{2,3}(?!\d)"
    r"(?:\s?\((?:[a-z]|\d{1,2})\)|\s[a-z](?=\))|:\s[A-Z](?![A-Za-z]))?"
)
_REFS = rf"{_REF}(?:\s*(?:/|,|;|\band\b|\bor\b)\s*{_REF})*"
#: A decision a sentence points to as "the rule" is named in words instead, so the reader
#: has an antecedent ("the corrupt-card-row rule", not a bare "the rule").
_RULE_NAMES: Final[dict[str, str]] = {"D-96": "the corrupt-card-row rule"}
_NAMED_RULE_REF = re.compile(r"D-96(?::\s[A-Z])?")


def _named_rule(match: re.Match[str]) -> str:
    """``under D-96: B`` -> ``under the corrupt-card-row rule``; other IDs -> ``the rule``."""

    ref = match.group(2).strip()
    name = _RULE_NAMES["D-96"] if _NAMED_RULE_REF.fullmatch(ref) else "the rule"
    return f"{match.group(1)} {name}"


_STRIP_STEPS: Final[tuple[tuple[re.Pattern[str], object], ...]] = tuple(
    (re.compile(pattern), replacement)
    for pattern, replacement in (
        # "decided: D-115 (latency allowance ...)" -> "decided (latency allowance ...)"
        (rf"\bdecided:\s*{_REFS}\s+\(", "decided ("),
        # "(D-178)", "(D-44/D-54)", "(D-82(b))", "(D-82 c)"
        (rf"\s*\(\s*(?:see\s+|since\s+)?{_REFS}\s*\)", ""),
        # "(..., D-178)" and "(...; D-81)"
        (rf"\s*[,;]\s*(?:see\s+|since\s+)?{_REFS}(?=\s*[)\].,;:])", ""),
        # "(D-81; docs/...)", "(D-96: B rule)"
        (rf"\(\s*{_REFS}\s*[,;:]\s*", "("),
        (rf"\(\s*{_REFS}\s+", "("),
        # "the D-96 rule" names the rule in words (a bare "the rule" has no antecedent)
        (r"(?<![A-Za-z0-9])\b(the|a|an|its|this|that|each)\s+D-96(?::\s[A-Z](?![A-Za-z]))?\s+rule\b",
         r"\1 corrupt-card-row rule"),
        # "the D-79 rule", "its D-79 form"
        (rf"\b(the|a|an|its|this|each)\s+{_REFS}\s+", r"\1 "),
        # "since D-178." drops; "as D-96 defines them" -> "as the rule defines them"
        (rf"\s*\b(?:since|see)\s+{_REFS}", ""),
        (rf"\b(as|that|when|under|Per|per|by)\s+({_REFS})", _named_rule),
        (rf"{_REFS}\s*:?\s*", ""),
        (r"\(\s*\)", ""),
        (r"\(\s+", "("),
        (r"\s+\)", ")"),
        (r"[ \t]{2,}", " "),
        (r"\s+([.,;:])", r"\1"),
        (r"([(\[])[,;:]\s*", r"\1"),
    )
)


def strip_decision_references(text: str) -> str:
    """``text`` with every decision ID and its punctuation taken out."""

    if not isinstance(text, str) or not DECISION_ID.search(text):
        return text
    value = text
    for pattern, replacement in _STRIP_STEPS:
        value = pattern.sub(replacement, value)
    value = value.strip()
    return value[:1].upper() + value[1:] if text[:1].isupper() or DECISION_ID.match(text) else value


#: Model keys that hold identifiers or source pointers, never display text.
_NON_DISPLAY_KEYS: Final[frozenset[str]] = frozenset({
    "source_artifact_key", "source_file", "source_field_or_json_pointer", "saved_source_value",
    "chart_id", "figure_id", "table_id", "section_id", "field_id", "policy_source",
    "chart_specification_id", "chart_identity", "mathml", "directive_id",
    # traced chart data and the policy trace, never display text
    "policy_trace", "charts",
})


def map_model_display_text(value: object, change) -> object:
    """A copy of a report model with every display string passed through ``change``;
    identifiers, source pointers and chart data are kept as they are."""

    if isinstance(value, dict):
        return {k: (v if k in _NON_DISPLAY_KEYS else map_model_display_text(v, change)) for k, v in value.items()}
    if isinstance(value, list):
        return [map_model_display_text(item, change) for item in value]
    if isinstance(value, tuple):
        return tuple(map_model_display_text(item, change) for item in value)
    if isinstance(value, str):
        return change(value)
    return value


def strip_model_decision_references(value: object) -> object:
    """A copy of a report model with every display string passed through
    :func:`strip_decision_references`; identifiers, source pointers and chart data
    are kept as they are."""

    return map_model_display_text(value, strip_decision_references)


# ---------------------------------------------------------------- index files


def _listed_ids(cited: list[str], registry: Mapping[str, dict]) -> list[str]:
    """Cited IDs, the governing, and every ID an entry itself refers to."""

    listed = set(cited) | {GOVERNING_DECISION}
    pending = list(listed)
    while pending:
        entry = registry.get(pending.pop())
        if entry is None:
            continue
        for other in [*entry["amended_by"], *entry.get("superseded_by", []), *cited_decision_ids([entry["text"] or ""])]:
            if other not in listed:
                listed.add(other)
                pending.append(other)
    return sorted(listed, key=_sort_key)


def _index_link_html(text: str, listed: set[str]) -> str:
    return DECISION_ID.sub(
        lambda match: (
            f'<a href="#{decision_anchor(match.group(0))}">{match.group(0)}</a>'
            if match.group(0) in listed
            else match.group(0)
        ),
        escape(text),
    )


def _index_link_markdown(text: str, listed: set[str]) -> str:
    return DECISION_ID.sub(
        lambda match: (
            f"[{match.group(0)}](#{decision_anchor(match.group(0))})"
            if match.group(0) in listed
            else match.group(0)
        ),
        text.replace("<", "&lt;").replace(">", "&gt;"),
    )


_INDEX_CSS = (
    "body{font-family:system-ui,-apple-system,'Segoe UI',sans-serif;max-width:46rem;"
    "margin:0 auto;padding:1.5rem 1rem;line-height:1.55;color:#1d232b;background:#fff}"
    "h1{font-size:1.6rem}nav ol{padding-left:1.4rem}nav li{margin:.2rem 0}"
    "section{border-top:1px solid #d7dde4;padding-top:.6rem;margin-top:1.2rem}"
    "h2{font-size:1.15rem;margin:.3rem 0}.title{font-weight:600}"
    ".back{font-size:.9rem}"
    "@media (prefers-color-scheme:dark){body{color:#e4e8ee;background:#14181d}"
    "section{border-color:#38414c}a{color:#8cb8ff}}"
)
_INDEX_CSP = (
    "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src 'none'; "
    "font-src 'none'; connect-src 'none'; media-src 'none'; object-src 'none'; "
    "frame-src 'none'; worker-src 'none'; base-uri 'none'; form-action 'none'"
)
_INDEX_INTRO = (
    "Every decision this report bundle cites, by ID, with its recorded text. "
    "References in the report carry the ID only; select an ID to read the decision."
)


def render_decision_index_html(listed: list[str], registry: Mapping[str, dict]) -> str:
    listed_set = set(listed)
    contents = "".join(
        f'<li><a href="#{decision_anchor(item)}">{escape(item)}</a> '
        f'&mdash; {escape(registry[item]["title"])}</li>'
        for item in listed
    )
    sections = []
    for item in listed:
        entry = registry[item]
        body = f"<p>{_index_link_html(entry['text'], listed_set)}</p>"
        amended = (
            "<p>Superseded by: "
            + ", ".join(_index_link_html(other, listed_set) for other in entry.get("superseded_by", []))
            + ".</p>"
            if entry.get("superseded_by", [])
            else ""
        ) + (
            "<p>Amended by: "
            + ", ".join(_index_link_html(other, listed_set) for other in entry["amended_by"])
            + ".</p>"
            if entry["amended_by"]
            else ""
        )
        sections.append(
            f'<section id="{decision_anchor(item)}"><h2>{escape(item)}</h2>'
            f'<p class="title">{escape(entry["title"])}</p>{body}{amended}'
            '<p class="back"><a href="#decision-index-contents">Back to contents</a></p></section>'
        )
    return "\n".join([
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f'<meta http-equiv="Content-Security-Policy" content="{escape(_INDEX_CSP, quote=True)}">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        "<title>Decision index</title>",
        f"<style>{_INDEX_CSS}</style>",
        "</head><body>",
        "<h1>Decision index</h1>",
        f"<p>{escape(_INDEX_INTRO)}</p>",
        f'<nav id="decision-index-contents" aria-label="Decisions"><h2>Contents</h2><ol>{contents}</ol></nav>',
        "<main>",
        *sections,
        "</main></body></html>",
        "",
    ])


def render_decision_index_markdown(listed: list[str], registry: Mapping[str, dict]) -> str:
    listed_set = set(listed)
    lines = [
        '<a id="decision-index-contents"></a>',
        "",
        "# Decision index",
        "",
        _INDEX_INTRO,
        "",
        "## Contents",
        "",
    ]
    lines.extend(
        f"{number}. [{item}](#{decision_anchor(item)}) — {registry[item]['title']}"
        for number, item in enumerate(listed, 1)
    )
    lines.append("")
    for item in listed:
        entry = registry[item]
        lines.extend([
            f'<a id="{decision_anchor(item)}"></a>',
            "",
            f"## {item}",
            "",
            f"**{entry['title']}**",
            "",
            _index_link_markdown(entry["text"], listed_set),
            "",
        ])
        if entry.get("superseded_by", []):
            lines.extend([
                "Superseded by: "
                + ", ".join(_index_link_markdown(other, listed_set) for other in entry.get("superseded_by", []))
                + ".",
                "",
            ])
        if entry["amended_by"]:
            lines.extend([
                "Amended by: "
                + ", ".join(_index_link_markdown(other, listed_set) for other in entry["amended_by"])
                + ".",
                "",
            ])
        lines.extend(["[Back to contents](#decision-index-contents)", ""])
    return "\n".join(lines)


def build_decision_index(outputs: Mapping[str, str]) -> dict[str, str]:
    """Render both index files for every decision cited in ``outputs``.

    Fails closed when the bundle cites an ID the registry does not hold
    (``report_decision_index_incomplete``) or one whose text is
    ``not_recorded`` (``report_decision_text_not_recorded``): an index entry is
    never invented and never printed without its recorded text.
    """

    registry = load_decision_registry()
    texts = [unlink_markdown(unlink_html(content)) for content in outputs.values()]
    cited = cited_decision_ids(texts)
    missing = [item for item in cited if item not in registry]
    if missing:
        raise ReportError(
            "report_decision_index_incomplete",
            "The report cites decisions missing from eeg/reports/decision_registry.yaml: "
            + ", ".join(missing),
        )
    listed = [item for item in _listed_ids(cited, registry) if item in registry]
    unrecorded = [item for item in listed if registry[item]["text_status"] != "recorded"]
    if unrecorded:
        raise ReportError(
            "report_decision_text_not_recorded",
            "The report renders decisions whose text is not recorded in "
            "eeg/reports/decision_registry.yaml: " + ", ".join(unrecorded),
        )
    return {
        DECISION_INDEX_HTML: render_decision_index_html(listed, registry),
        DECISION_INDEX_MARKDOWN: render_decision_index_markdown(listed, registry),
    }


__all__ = [
    "DATED_DECISION_REFERENCE",
    "DECISION_INDEX_HREF",
    "DECISION_INDEX_HTML",
    "DECISION_INDEX_MARKDOWN",
    "build_decision_index",
    "cited_decision_ids",
    "decision_anchor",
    "link_html",
    "link_markdown",
    "load_decision_registry",
    "strip_decision_references",
    "strip_model_decision_references",
    "unlink_html",
    "unlink_markdown",
]
