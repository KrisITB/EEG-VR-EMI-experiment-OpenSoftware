"""Reader-facing names and cell formats for the report tables (item 2.12, 2.17, 2.18).

Presentation only. The names "live stream", "SD card" and "recording" replace the older
"Wireless", "Stream", "Recording path" and "pathway" in every table header, cell and note;
Table 17 loses its bookkeeping "Status" column (R13) and Table 25 is shown with three
decimals, Yes/No and "Run 9". Applied where a table is assembled, by column name, so it
holds whichever module produced the rows and nothing is recomputed (a later stage never
forces an earlier one).
"""

from __future__ import annotations

import math
import re
from typing import Final

from .formatting import format_fixed

_COLUMN_NAMES: Final[dict[str, str]] = {
    "Stream": "Recording",
    "Recording path": "Recording",
    "Pathway": "Recording",
    "Wireless recorded coordinate": "Live-stream recorded coordinate",
    "SD estimate (dB)": "SD-card estimate (dB)",
    "SD SE (dB)": "SD-card SE (dB)",
}

_RECORDING_CELLS: Final[dict[str, str]] = {
    "sd": "SD card",
    "sd-card": "SD card",
    "sd card": "SD card",
    "wireless": "Live stream",
    "live stream": "Live stream",
}

_EFFECT_CELLS: Final[dict[str, str]] = {
    "Condition": "Refresh rate",
    "Stream": "Recording",
    "Stream × Condition": "Recording × refresh rate",
}

_TEXT_REPLACEMENTS: Final[tuple[tuple[str, str], ...]] = (
    ("Stream × Condition permits pathway differences", "the recording × refresh-rate interaction permits differences between recordings"),
    ("Pathway-specific active minus equal-weight predefined controls", "Recording-specific refresh-on minus equal-weight safe controls"),
    ("Stream × Condition", "recording × refresh rate"),
    ("Stream shows", "The recording term shows"),
    ("planned Condition or", "planned refresh-rate or"),
)

#: Bare "Wireless"/"wireless" -> "live stream" in running prose (notes) only; never inside an
#: identifier such as ``wireless_condition`` and never in table cells.
_BARE_WIRELESS = re.compile(r"\b[Ww]ireless\b(?![_-])")


def _column_name(name: str) -> str:
    if name in _COLUMN_NAMES:
        return _COLUMN_NAMES[name]
    if name.startswith("Wireless "):
        return "Live-stream " + name[len("Wireless "):]
    return name


def _text(value: object, *, prose: bool = False) -> object:
    if not isinstance(value, str):
        return value
    out = value
    for old, new in _TEXT_REPLACEMENTS:
        out = out.replace(old, new)
    out = _run_pair_labels(out)
    if prose:
        out = _BARE_WIRELESS.sub("live stream", out)
    return out


def _three_decimals(value: object) -> object:
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return format_fixed(value, 3) if math.isfinite(value) else value
    if isinstance(value, (list, tuple)) and all(isinstance(item, (int, float)) for item in value):
        return "[" + ", ".join(format_fixed(float(item), 3) for item in value) + "]"
    return value


_RUN_PAIR = re.compile(r"\brun_?0*(\d+)\s*\+\s*run_?0*(\d+)\b", flags=re.IGNORECASE)


def _run_pair_labels(text: str) -> str:
    """"run_001+run_002" -> "Runs 1\u20132" (en dash); a pair of Runs is a reversal pair."""

    return _RUN_PAIR.sub(lambda m: f"Runs {int(m.group(1))}\u2013{int(m.group(2))}", text)


def _run_label(value: object) -> object:
    paired = _run_pair_labels(str(value).strip())
    if paired.startswith("Runs "):
        return paired
    match = re.fullmatch(r"run_?0*(\d+)", str(value).strip(), flags=re.IGNORECASE)
    return f"Run {int(match.group(1))}" if match else value


def apply_table_wording(
    table_id: str, columns: list[str], rows: list[list[object]], notes: list[str] | None
) -> tuple[list[str], list[list[object]], list[str]]:
    """Return (columns, rows, notes) with the reader-facing names; inputs are not modified."""

    new_columns = [_column_name(name) for name in columns]
    new_rows: list[list[object]] = []
    for row in rows:
        out = list(row)
        for index, (old_name, new_name) in enumerate(zip(columns, new_columns)):
            if index >= len(out):
                break
            if new_name == "Recording" and isinstance(out[index], str):
                out[index] = _RECORDING_CELLS.get(out[index].strip().lower(), out[index])
            elif old_name == "Effect" and isinstance(out[index], str):
                out[index] = _EFFECT_CELLS.get(out[index], out[index])
            elif isinstance(out[index], str):
                out[index] = _text(out[index])
        if table_id == "influence-summary":
            for index, name in enumerate(new_columns):
                if index >= len(out):
                    break
                if name in {"Full Δ (dB)", "Omission range (dB)", "Max |change| (dB)"}:
                    out[index] = _three_decimals(out[index])
                elif name == "Sign changed" and isinstance(out[index], bool):
                    out[index] = "Yes" if out[index] else "No"
                elif name == "Sign changed" and out[index] in {"true", "false"}:
                    out[index] = "Yes" if out[index] == "true" else "No"
                elif name == "Most influential Run":
                    out[index] = _run_label(out[index])
        new_rows.append(out)
    if table_id == "fdr-map-summary" and "Status" in new_columns:
        drop = new_columns.index("Status")
        new_columns = [name for index, name in enumerate(new_columns) if index != drop]
        new_rows = [[cell for index, cell in enumerate(row) if index != drop] for row in new_rows]
    return new_columns, new_rows, [str(_text(note, prose=True)) for note in (notes or [])]


__all__ = ["apply_table_wording"]
