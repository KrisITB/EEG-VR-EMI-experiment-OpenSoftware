"""Table layout for the results report and appendix (PM pm446, items 3 and 4).

Presentation only: a table's cells are never changed, only arranged.

* A table wider than :data:`WIDE` columns is split into parts that each repeat the key
  columns (family, refresh rate, region, form, ...) so every row can still be read on its own.
  Part 1 keeps the table id; part k is ``<id>--part-k``. A section's reading order prints the
  parts together (``section_blocks.resolve_blocks``).
* A column that holds the same long text on every row is moved into a note under the table.
* :func:`group_starts` names the rows where the family or the region changes; the renderers
  draw a heavier rule above them (between the last "whole head" row and the first
  "Fp1 and Fp2" row, and between families).
"""

from __future__ import annotations

import math
from typing import Final

#: More columns than this and a table is split.
WIDE: Final[int] = 9
#: The most columns one part may hold (key columns included), where the keys allow it.
PART_COLUMNS: Final[int] = 8
#: The columns that identify a row; every part repeats them.
KEY_COLUMNS: Final[frozenset[str]] = frozenset({
    "Family", "Refresh rate (Hz)", "Refresh setting (Hz)", "Refresh condition", "Region",
    "Component", "Recording", "Form", "Run", "Condition", "Pathway", "Quantity",
})
#: The columns whose change starts a new group of rows.
GROUP_COLUMNS: Final[tuple[str, ...]] = ("Family", "Region")
#: A repeated text at least this long moves into a note ...
REPEATED_TEXT_MIN: Final[int] = 40
#: ... and only from an explanatory column (never a verdict, label or value column).
REPEATED_TEXT_COLUMNS: Final[tuple[str, ...]] = ("basis", "reason", "source", "note")
PART_SUFFIX: Final[str] = "--part-"


def _repeated_columns_to_notes(table: dict) -> dict:
    rows = table.get("rows") or []
    if len(rows) < 2:
        return table
    columns = list(table["columns"])
    moved = [
        index for index, column in enumerate(columns)
        if column not in KEY_COLUMNS
        and any(word in column.casefold() for word in REPEATED_TEXT_COLUMNS)
        and len({row[index] for row in rows}) == 1
        and len(str(rows[0][index])) >= REPEATED_TEXT_MIN
    ]
    if not moved or len(moved) == len(columns):
        return table
    keep = [index for index in range(len(columns)) if index not in moved]
    notes = [f"{columns[index]} (every row): {rows[0][index]}" for index in moved]
    return {
        **table,
        "columns": [columns[index] for index in keep],
        "rows": [[row[index] for index in keep] for row in rows],
        "notes": [*notes, *list(table.get("notes") or [])],
    }


def split_wide_table(table: dict) -> list[dict]:
    """``table`` as one or more tables of at most about :data:`PART_COLUMNS` columns."""

    table = _repeated_columns_to_notes(table)
    columns = list(table["columns"])
    if len(columns) <= WIDE:
        return [table]
    keys = [index for index, column in enumerate(columns) if column in KEY_COLUMNS] or [0]
    rest = [index for index in range(len(columns)) if index not in keys]
    per_part = max(3, PART_COLUMNS - len(keys))
    count = math.ceil(len(rest) / per_part)
    size = math.ceil(len(rest) / count)
    chunks = [rest[start:start + size] for start in range(0, len(rest), size)]
    parts = []
    for number, chunk in enumerate(chunks, 1):
        chosen = sorted(keys + chunk)
        parts.append({
            **table,
            "table_id": table["table_id"] if number == 1 else f"{table['table_id']}{PART_SUFFIX}{number}",
            "title": f"{table['title']} (part {number} of {len(chunks)})",
            "columns": [columns[index] for index in chosen],
            "rows": [[row[index] for index in chosen] for row in table.get("rows") or []],
            "notes": list(table.get("notes") or []) if number == len(chunks) else [],
        })
    return parts


#: Recording values, live stream first (item 5).
_RECORDING_ORDER: Final[dict[str, int]] = {"live stream": 0, "wireless": 0, "sd card": 1, "sd": 1}


def _recording_rank(value: object) -> int | None:
    text = str(value).strip().casefold()
    return next((rank for name, rank in _RECORDING_ORDER.items() if text == name or text.startswith(name + " ")), None)


def live_before_sd_rows(table: dict) -> dict:
    """Rows that differ only in the "Recording" column are put live stream first; nothing else
    moves (each run of such neighbouring rows keeps its place)."""

    columns = list(table.get("columns") or [])
    if "Recording" not in columns:
        return table
    at = columns.index("Recording")
    rows = [list(row) for row in table.get("rows") or []]
    keys = [index for index, column in enumerate(columns) if column in KEY_COLUMNS and index != at]
    out: list[list] = []
    start = 0
    while start < len(rows):
        end = start + 1
        same = lambda row: [row[i] for i in keys] == [rows[start][i] for i in keys]  # noqa: E731
        while end < len(rows) and same(rows[end]):
            end += 1
        block = rows[start:end]
        ranks = [_recording_rank(row[at]) for row in block]
        if len(block) > 1 and None not in ranks and len(set(ranks)) == len(ranks):
            block = [row for _rank, row in sorted(zip(ranks, block), key=lambda pair: pair[0])]
        out.extend(block)
        start = end
    return {**table, "rows": out}


def _twin(figure_id: str) -> str | None:
    """The live-stream twin of an SD-card figure id, or None."""

    if figure_id.endswith("_sd"):
        return figure_id[: -len("_sd")] + "_wireless"
    if figure_id.startswith("sd_"):
        return "wireless_" + figure_id[len("sd_"):]
    return None


#: Item 5 in the text: a sentence that names both recordings names the live stream first.
#: Each pair is an exact phrase and its flipped form; a sentence about one recording only
#: never matches, and no number is changed (each value moves with its recording).
_LIVE_FIRST_PHRASES: Final[tuple[tuple[str, str], ...]] = (
    ("SD card (250 samples per second, limit 125 Hz) and the live stream (125 samples per second, limit 62.5 Hz)",
     "live stream (125 samples per second, limit 62.5 Hz) and the SD card (250 samples per second, limit 125 Hz)"),
    ("to its SD card at 250 samples per second, and over the wireless link as a live stream at 125 samples per second",
     "over the wireless link as a live stream at 125 samples per second, and to its SD card at 250 samples per second"),
    ("125 Hz for the SD card, 62.5 Hz for the live stream", "62.5 Hz for the live stream, 125 Hz for the SD card"),
    ("for the SD card, for the live stream,", "for the live stream, for the SD card,"),
    ("one SD-card sample with one live-stream sample", "one live-stream sample with one SD-card sample"),
    ("the physical SD-card recording or the reconstructed wireless recording",
     "the reconstructed wireless recording or the physical SD-card recording"),
    ("the SD card recording and the live stream", "the live stream and the SD card recording"),
    ("SD card and the live stream", "live stream and the SD card"),
    ("SD-card and live-stream", "live-stream and SD-card"),
    ("SD card or live stream", "live stream or SD card"),
    ("SD card; live stream", "live stream; SD card"),
)


def live_before_sd_text(text: str) -> str:
    """``text`` with each phrase naming the SD card before the live stream flipped."""

    if not isinstance(text, str) or ("SD" not in text):
        return text
    for before, after in _LIVE_FIRST_PHRASES:
        start = 0
        while (at := text.find(before, start)) >= 0:
            flipped = after
            # a flipped phrase that opens the text or a sentence starts with a capital
            if at == 0 or text[:at].rstrip().endswith((".", ":", "?", "!")) and text[at - 1] == " ":
                flipped = flipped[:1].upper() + flipped[1:]
            text = text[:at] + flipped + text[at + len(before):]
            start = at + len(flipped)
    return text


def live_before_sd_model(model):
    """A copy of a report model whose display text names the live stream first."""

    from .decision_index import map_model_display_text

    return map_model_display_text(model, live_before_sd_text)


def live_before_sd_figures(figures: list[dict]) -> list[dict]:
    """An SD-card figure directly followed by its live-stream twin swaps places with it."""

    out = list(figures)
    index = 0
    while index + 1 < len(out):
        if _twin(out[index]["figure_id"]) == out[index + 1]["figure_id"]:
            out[index], out[index + 1] = out[index + 1], out[index]
            index += 2
        else:
            index += 1
    return out


def split_wide_tables(tables: list[dict]) -> list[dict]:
    return [part for table in tables for part in split_wide_table(table)]


def is_part_of(table_id: str, parent_id: str) -> bool:
    return table_id.startswith(parent_id + PART_SUFFIX)


def parent_table_id(table_id: str) -> str:
    """The id of the table a split part came from (the id itself for a whole table), so a
    part keeps every renderer rule its parent table has."""

    return str(table_id).split(PART_SUFFIX, 1)[0]


def group_starts(table: dict) -> set[int]:
    """Row indices (never 0) where the family or region differs from the row above."""

    columns = list(table.get("columns") or [])
    indices = [columns.index(name) for name in GROUP_COLUMNS if name in columns]
    if not indices:
        return set()
    rows = table.get("rows") or []
    keys = [tuple(row[index] for index in indices) for row in rows]
    return {position for position in range(1, len(keys)) if keys[position] != keys[position - 1]}


def content_widths(columns: list[str], rows: list[list[str]]) -> list[float]:
    """Relative column widths from the header's longest word and the cells' typical length."""

    weights = []
    for index, column in enumerate(columns):
        longest_word = max((len(word) for word in str(column).split()), default=4)
        cells = [len(str(row[index])) for row in rows if index < len(row)]
        typical = sorted(cells)[len(cells) // 2] if cells else 0
        weights.append(min(max(longest_word, typical, 4), 36))
    return weights


__all__ = [
    "GROUP_COLUMNS", "KEY_COLUMNS", "PART_SUFFIX", "WIDE", "content_widths", "group_starts",
    "is_part_of", "live_before_sd_figures", "live_before_sd_model", "live_before_sd_rows", "live_before_sd_text",
    "parent_table_id", "split_wide_table", "split_wide_tables",
]
