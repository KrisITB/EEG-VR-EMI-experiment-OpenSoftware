"""The stored wireless packet-skip record (T-432): its name, place, reader and display line.

Shared by the counter (``eeg.acquisition.wireless_skip_counter``, which writes it),
the Run QC payload and the report appendix (which only read it). Record only: no
QC gate, extraction or analysis reads it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Final

WIRELESS_DISCONTINUITIES_SCHEMA: Final[str] = "wireless_discontinuities.v1"
WIRELESS_DISCONTINUITIES_RELATIVE: Final[tuple[str, ...]] = ("derived", "wireless_discontinuities.v1.json")


def not_evaluated(reason: str, **extra) -> dict:
    """A record that says why nothing was counted; its totals are ``None``, never zero."""

    return {
        "status": "not_evaluated",
        "reason": str(reason),
        "event_count": None,
        "lost_row_count": None,
        "skipped_sd_line_count": None,
        "events": [],
        **extra,
    }


def read_wireless_discontinuities(attempt_dir: str | Path) -> dict:
    """The stored record, or ``not_evaluated`` when it was never computed for this Run."""

    path = Path(attempt_dir).joinpath(*WIRELESS_DISCONTINUITIES_RELATIVE)
    head = {"schema_version": WIRELESS_DISCONTINUITIES_SCHEMA}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {**head, **not_evaluated("not computed for this Run")}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {**head, **not_evaluated(f"record unreadable: {exc}")}
    if not isinstance(value, dict) or value.get("schema_version") != WIRELESS_DISCONTINUITIES_SCHEMA:
        return {**head, **not_evaluated("record has an unknown schema")}
    return value


def wireless_skip_line(record: dict) -> str:
    """The one plain line shown on the Run QC panel and in the report appendix."""

    if record.get("status") == "evaluated":
        return (
            f"Wireless packet skips recorded: {int(record.get('event_count') or 0)} events, "
            f"{int(record.get('lost_row_count') or 0)} rows"
        )
    return f"Wireless packet skips: not evaluated ({record.get('reason') or 'no reason recorded'})"


__all__ = [
    "WIRELESS_DISCONTINUITIES_RELATIVE",
    "WIRELESS_DISCONTINUITIES_SCHEMA",
    "not_evaluated",
    "read_wireless_discontinuities",
    "wireless_skip_line",
]
