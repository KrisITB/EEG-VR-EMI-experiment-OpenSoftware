"""Locale-independent scientific-report display formatting."""

from __future__ import annotations

import re

import math


MISSING = "—"

_SUPERSCRIPT = str.maketrans("-0123456789", "⁻⁰¹²³⁴⁵⁶⁷⁸⁹")


def _scientific(value: float) -> str:
    mantissa, exponent = f"{value:.2e}".split("e")
    return f"{mantissa} × 10{str(int(exponent)).translate(_SUPERSCRIPT)}"


def format_fixed(value: float, digits: int, *, signed: bool = False) -> str:
    """Fixed-point text; a value that rounds to zero prints unsigned ("0.00", never "-0.00").

    With signed=True a nonzero positive result keeps its "+", and zero from a
    negative value prints without any sign. A real negative keeps its minus.
    """
    text = f"{value:.{digits}f}"
    if float(text) == 0.0:
        text = text.lstrip("-")
        return ("+" + text) if signed and value > 0 else text
    return ("+" + text) if signed and value > 0 else text


def _fixed(value: float, digits: int) -> str:
    return format_fixed(value, digits)


#: pm574 C2: the one p-value display format -- three decimals, or "< 0.001" below that.
P_VALUE_DISPLAY_FLOOR = 0.001


def format_p_value(value: object) -> str:
    """A p-value for display: "0.123", or "< 0.001" below the floor; "—" when missing.

    Presentation only: the saved float is never changed (pm574 C2, the human researcher's
    request for one consistent format instead of a mix of "3.3e-08" and "0.0001").
    """

    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return MISSING
    if value < P_VALUE_DISPLAY_FLOOR:
        return f"< {P_VALUE_DISPLAY_FLOOR:g}"
    text = f"{value:.3f}"
    # pm581 F3: a p that rounds onto the family alpha at three decimals would read as "0.050" whether it
    # is just below or just above it; such a p is printed to four decimals instead.
    from .dependence_figures import NOMINAL_ALPHA  # the report's one alpha (code reuse; local: no cycle)

    if text == f"{NOMINAL_ALPHA:.3f}":
        return f"{value:.4f}"
    return text


def p_relation(value: object) -> str:
    """The relation and value after a "p": "= 0.123", "< 0.001", or "= —" when missing."""

    text = format_p_value(value)
    return text if text.startswith("<") else f"= {text}"


def format_value(value: object, field_id: str = "") -> str:
    if value is None:
        return MISSING
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(
            format_value(item, field_id) for item in value
        ) + "]"
    if isinstance(value, float):
        if not math.isfinite(value):
            return MISSING
        lower = field_id.lower()
        absolute = abs(value)
        if "p_value" in lower or lower.endswith(".p"):
            text = format_p_value(value)
        elif any(token in lower for token in ("db", "confidence", " ci", "interval", "estimate", "effect", "change")):
            text = _fixed(value, 4)
        elif absolute != 0 and (absolute < 1e-4 or absolute >= 1e6):
            text = _scientific(value)
        elif "frequency" in lower or "_hz" in lower:
            text = f"{value:.3f}"
        else:
            text = f"{value:.6g}"
        if text.startswith("-0") and float(text) == 0.0:
            return text[1:]
        return text
    if isinstance(value, str):
        return value
    return str(value)


_UNIT_SQUARED = re.compile(r"\buV(?:\^2|\u00b2)")
_UNIT_PLAIN = re.compile(r"\buV\b")


def display_units(text: str) -> str:
    """Reader-facing unit symbols: "dB uV^2" -> "dB \u00b5V\u00b2", "uV" -> "\u00b5V". Presentation only."""

    return _UNIT_PLAIN.sub("\u00b5V", _UNIT_SQUARED.sub("\u00b5V\u00b2", text))


def count_noun(count: object, singular: str, plural: str | None = None) -> str:
    """"1 Run", "2 Runs": the count with its noun in the right number. Presentation only."""

    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


_ONE_PLURAL = re.compile(r"(?<![\d.,])1 (Runs|reversal pairs|reversal-pair means|pair means|epochs)\b")
_SINGULAR_OF = {"Runs": "Run", "reversal pairs": "reversal pair", "reversal-pair means": "reversal-pair mean", "pair means": "pair mean", "epochs": "epoch"}


def singular_counts(text: str) -> str:
    """"1 Runs" -> "1 Run", "1 reversal pairs" -> "1 reversal pair" (also pair means, epochs).

    Applied once to the finished display text so every sentence that interpolates a count
    reads correctly when the count is one; text with no such count is returned unchanged.
    """

    return _ONE_PLURAL.sub(lambda match: "1 " + _SINGULAR_OF[match.group(1)], text)


#: pm574 A1: the report mode in words on the title page (the saved mode is unchanged).
REPORT_MODE_WORDS = {
    "FINAL_EMPIRICAL_REPORT": "final report on the accepted Runs of a frozen campaign",
    "PIPELINE_TEST": "pipeline test, not a result",
}


def report_mode_words(mode: object) -> str:
    return REPORT_MODE_WORDS.get(str(mode), "not resolved")


def nice_step(span: float, target_intervals: int = 5) -> float:
    """A round tick step (1, 2, 2.5 or 5 times a power of ten) giving about ``target_intervals``."""

    if not math.isfinite(span) or span <= 0:
        return 1.0
    raw = span / max(1, target_intervals)
    magnitude = 10.0 ** math.floor(math.log10(raw))
    for multiple in (1.0, 2.0, 2.5, 5.0, 10.0):
        if multiple * magnitude >= raw - 1e-12:
            return multiple * magnitude
    return 10.0 * magnitude
