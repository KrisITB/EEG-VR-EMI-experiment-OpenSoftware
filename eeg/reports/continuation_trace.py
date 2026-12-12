"""continuation evidence, projected for the technical trace only.

A Main Run continued after a reconnect or a server restart is an operational fact
about the Run, not a scientific result. The Run's card record keeps the evidence the
board judged (``sd_card.reconnect_continuation``, written by
``eeg.protocols.run_manager.ProtocolRunManager``); this module only reads it, from
the Run record each accepted input already names (``run_manifest_ref``), and shows
ONE plain line per continued Run in ``technical_summary.md``, so the method record
can list which Main Runs were continued and on what proof. A Run without the field
gets no line. It never infers or reclassifies anything itself.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

from eeg.contracts.purpose import continuation_record_text

from .radio_link_trace import _run_record

CONTINUATION_KEY: Final[str] = "reconnect_continuation"


def collect_reconnect_continuations(authority: dict) -> dict:
    """Per-Run continuation lines for ``report_summary.v4.json``."""

    data_root = Path(authority.get("data_root") or ".")
    accepted = list(((authority.get("dataset") or {}).get("manifest") or {}).get("accepted_inputs") or [])
    runs: list[dict] = []
    counts = {"read": 0, "unreadable": 0, "no_reference": 0}
    for row in accepted:
        status, record = _run_record(data_root, row.get("run_manifest_ref"))
        counts[status] += 1
        sd_card = (record or {}).get("sd_card")
        evidence = sd_card.get(CONTINUATION_KEY) if isinstance(sd_card, dict) else None
        text = continuation_record_text(evidence)
        if not text:
            continue
        runs.append({
            "run_id": row.get("run_id"),
            "formal_run_number": row.get("formal_run_number"),
            "previous_connection_source": evidence.get("previous_connection_source"),
            "release_basis": evidence.get("release_basis"),
            "text": text,
        })
    return {
        "presentation": "technical_trace_only",
        "runs": runs,
        "run_records_read": counts["read"],
        "run_records_unreadable": counts["unreadable"],
        "runs_without_record_reference": counts["no_reference"],
    }


def reconnect_continuation_trace_lines(block: dict | None) -> list[str]:
    """ONE plain Markdown line per continued Run; none when no Run was continued and
    every Run record was read. A Run record that could not be read (or names no
    record) is shown as unknown, never as "not continued" (F-A, as the radio-link
    section does)."""

    lines = [
        f"- Run {run.get('formal_run_number')} (`{run.get('run_id')}`): {run.get('text')}"
        for run in (block or {}).get("runs") or []
        if run.get("text")
    ]
    unread = int((block or {}).get("run_records_unreadable") or 0) + int(
        (block or {}).get("runs_without_record_reference") or 0
    )
    if unread:
        lines.append(
            f"- {unread} Run record(s) could not be read; continuation status unknown."
        )
    return lines


__all__ = ["collect_reconnect_continuations", "reconnect_continuation_trace_lines"]
