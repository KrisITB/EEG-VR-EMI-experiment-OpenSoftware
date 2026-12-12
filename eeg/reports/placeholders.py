"""every unfilled value in the report says why it is empty.

Exactly four labelled forms are allowed::

    [FROM PRE-RUN RECORD: <which record>; empty in a synthetic campaign]
    [SET AT FREEZE: <what>]
    [DECISION PENDING: <what is to be decided>]
    [DETAIL MISSING: <what>; source: <where it should come from>]

An unlabelled placeholder (``[NOT YET FROZEN]``, ``[TBD]``, a label with an
empty field, a label missing its second field) fails
:func:`eeg.reports.validation.validate_generated_text`. Pure presentation: this
module only builds, finds and splits the text; it reads no analysis data.

What counts as "placeholder-style" (and so must be well-formed) a bracket whose
content opens with an upper-case label of two or more words ("NOT YET FROZEN",
"SET AT FREEZE:...") or with an upper-case word of three or more characters
followed by a colon, or the bare tokens TBD / TODO / TBC. Citations ``[1]``,
array notation ``a[0]``, interval ``[0.5, 1.5]``, links ``[text](url)`` and
single abbreviations such as are not placeholder-style and are never
inspected.
"""

from __future__ import annotations

import re
from typing import Final

#: Where the cap, lead and pin details will come from.
CAP_AND_WIRING_SOURCE: Final[str] = "OpenBCI cap guide and the bench wiring record"

_FIELD = r"[^\[\];\s](?:[^\[\];]*[^\[\];\s])?"
_FREE_FIELD = r"[^\[\]\s](?:[^\[\]]*[^\[\]\s])?"

_FORMS: Final[tuple[str, ...]] = (
    rf"FROM PRE-RUN RECORD: {_FIELD}; empty in a synthetic campaign",
    rf"SET AT FREEZE: {_FREE_FIELD}",
    rf"DECISION PENDING: {_FREE_FIELD}",
    rf"DETAIL MISSING: {_FIELD}; source: {_FREE_FIELD}",
)

#: A well-formed placeholder: one of the four labelled forms, fields non-empty.
PLACEHOLDER_STYLE: Final[re.Pattern[str]] = re.compile(
    r"\[(?:" + "|".join(f"(?:{form})" for form in _FORMS) + r")\]"
)

_CANDIDATE = re.compile(r"\[([^\[\]]{1,400})\]")
_PLACEHOLDER_LIKE = re.compile(
    r"^(?:"
    r"[A-Z][A-Z0-9-]*(?: [A-Z][A-Z0-9-]*)+(?::|$)"  # two or more upper-case words
    r"|[A-Z][A-Z0-9-]{2,}:"  # one upper-case word and a colon
    r"|(?:TBD|TODO|TBC)$"
    r")"
)


def _clean(value: str, name: str) -> str:
    cleaned = " ".join(str(value).split())
    if not cleaned or any(char in cleaned for char in "[];"):
        raise ValueError(f"placeholder field {name!r} must be non-empty text without [ ] ;")
    return cleaned


def from_pre_run_record(record: str) -> str:
    return f"[FROM PRE-RUN RECORD: {_clean(record, 'record')}; empty in a synthetic campaign]"


def set_at_freeze(what: str) -> str:
    return f"[SET AT FREEZE: {_clean(what, 'what')}]"


def decision_pending(what: str) -> str:
    return f"[DECISION PENDING: {_clean(what, 'what')}]"


def detail_missing(what: str, source: str) -> str:
    return f"[DETAIL MISSING: {_clean(what, 'what')}; source: {_clean(source, 'source')}]"


def malformed_placeholders(text: str) -> list[str]:
    """Every placeholder-style bracket in ``text`` that is not one of the four forms."""

    found = []
    for match in _CANDIDATE.finditer(text):
        if _PLACEHOLDER_LIKE.match(match.group(1)) and not PLACEHOLDER_STYLE.fullmatch(match.group(0)):
            found.append(match.group(0))
    return found


def split_placeholders(text: str) -> list[tuple[bool, str]]:
    """``text`` as ordered ``(is_placeholder, segment)`` pieces (well-formed only)."""

    pieces: list[tuple[bool, str]] = []
    position = 0
    for match in PLACEHOLDER_STYLE.finditer(text):
        if match.start() > position:
            pieces.append((False, text[position : match.start()]))
        pieces.append((True, match.group(0)))
        position = match.end()
    if position < len(text):
        pieces.append((False, text[position:]))
    return pieces


__all__ = [
    "CAP_AND_WIRING_SOURCE",
    "PLACEHOLDER_STYLE",
    "decision_pending",
    "detail_missing",
    "from_pre_run_record",
    "malformed_placeholders",
    "set_at_freeze",
    "split_placeholders",
]
