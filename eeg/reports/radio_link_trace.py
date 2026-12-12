"""radio-link recoveries, projected for the technical trace only.

A recovery is an operational fact about a Run, not a scientific result: it appears as ONE plain line per affected Run in ``technical_summary.md``
and nowhere in the results report. The Run's durable record carries a compact
``radio_link_recoveries`` summary (written by
``eeg.protocols.run_manager.ProtocolRunManager.record_manifest_event``); this
module only reads it, from the Run record each accepted input already names
(``run_manifest_ref`` in the dataset manifest). It never infers, counts or
reclassifies anything itself, and an unreadable Run record is reported as
unread, never as "no recovery".
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Final

from eeg.contracts.path_authority import PathAuthorityError, authorize_path

RADIO_LINK_SUMMARY_KEY: Final[str] = "radio_link_recoveries"
SIMPLE_RUN_RUNTIME_RECORD: Final[tuple[str, ...]] = ("raw", "host_events", "protocol_runtime.json")
_SIMPLE_RUN_MANIFEST_SCHEMA: Final[str] = "experiment1_run_manifest.v1"


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _run_record(data_root: Path, reference: object) -> tuple[str, dict | None]:
    """(status, record): the run manager's durable record for one Run."""

    if not isinstance(reference, str) or not reference:
        return "no_reference", None
    try:
        manifest_path = authorize_path(data_root, data_root / reference).resolved_candidate
    except PathAuthorityError:
        return "unreadable", None
    manifest = _read_json(manifest_path)
    if manifest is None:
        return "unreadable", None
    if manifest.get("schema_version") != _SIMPLE_RUN_MANIFEST_SCHEMA:
        return "read", manifest  # legacy layout: the run manager wrote run_manifest.json
    try:
        runtime_path = authorize_path(
            data_root, manifest_path.parent.joinpath(*SIMPLE_RUN_RUNTIME_RECORD)
        ).resolved_candidate
    except PathAuthorityError:
        return "unreadable", None
    runtime = _read_json(runtime_path)
    return ("read", runtime) if runtime is not None else ("unreadable", None)


_REPLY_CUT_OFF: Final[str] = "cut_off_close_statistics"
# cut off with one damaged character in its last line (eeg.board).
_REPLY_CUT_OFF_CORRUPTED: Final[str] = "cut_off_corrupted_close_statistics"
# the board's radio-buffer overflow text in place of the statistics (eeg.board).
_REPLY_OVERFLOW_RESET: Final[str] = "overflow_reset_close_statistics"
_REPLY_STATISTICS_BEGUN: Final[frozenset] = frozenset(
    {_REPLY_CUT_OFF, _REPLY_CUT_OFF_CORRUPTED, _REPLY_OVERFLOW_RESET}
)


def _sd_close_replies(block: dict) -> list[dict]:
    """The close-reply sequence of each close recovery, as recorded (never inferred)."""

    replies = []
    for item in block.get("recoveries") or []:
        if not isinstance(item, dict) or not item.get("reply_shape"):
            continue
        shapes = [str(s) for s in item.get("sd_close_reply_shapes") or [item["reply_shape"]]]
        counts = [int(n or 0) for n in item.get("sd_close_reply_bytes") or [item.get("reply_bytes")]]
        replies.append({
            "sd_close_outcome": item.get("sd_close_outcome"),
            "reply_shapes": shapes,
            "reply_bytes": counts,
            "reply_sequence_inconsistent_with_firmware_rule": bool(
                item.get("reply_sequence_inconsistent_with_firmware_rule")
            ),
        })
    return replies


def _describe_reply(shape: str, count: int) -> str:
    if shape == "silent":
        return "silent"
    if shape == _REPLY_CUT_OFF:
        return f"cut off after {count} bytes (the close-statistics header was seen)"
    if shape == _REPLY_CUT_OFF_CORRUPTED:
        return (f"cut off after {count} bytes with one damaged character in its last line "
                "(the close-statistics header was seen)")
    if shape == _REPLY_OVERFLOW_RESET:
        return (f"the board's radio-buffer overflow message after {count} bytes "
                "(the close statistics had begun)")
    if shape == "full_close_statistics":
        return "the complete close statistics"
    if shape == "no_open_file":
        return "\"No open file to close\""
    return f"not recorded ({shape})"


def _describe_sequence(reply: dict) -> str:
    shapes, counts = reply["reply_shapes"], reply["reply_bytes"]
    first = _describe_reply(shapes[0], counts[0] if counts else 0)
    if len(shapes) < 2:
        return f"the close command's reply was {first}"
    second = _describe_reply(shapes[1], counts[1] if len(counts) > 1 else 0)
    return (
        f"the close command's reply was {first}, and after the radio reset the second "
        f"close command's reply was {second}"
    )


def _close_reply_sentences(run: dict) -> str:
    replies = list(run.get("sd_close_replies") or [])
    text = ""
    if run.get("closed_reply_lost_count"):
        lost = [r for r in replies if r.get("sd_close_outcome") == "closed_reply_lost"]
        cut = [r for r in lost if _REPLY_STATISTICS_BEGUN.intersection(r["reply_shapes"])]
        if cut:
            sequence = "; ".join(_describe_sequence(r) for r in cut)
            text += (
                f" {sequence[0].upper()}{sequence[1:]}, so the SD close is recorded as "
                "\"closed, reply lost\" (`closed_reply_lost`, D-77): a "
                "cut-off or overflow reply is never a confirmed close. The card cannot show whether a file "
                "was closed, so this rests on the board firmware's reply (it begins the close "
                "statistics only when it closes an open file)."
            )
        else:
            text += (
                " The close command's reply was lost, so the SD close is recorded as "
                "\"closed, reply lost\" (`closed_reply_lost`, D-77). The card cannot show whether a file was closed, so this "
                "rests on the board firmware's rule (a silent reply means no file is open)."
            )
    for reply in replies:
        if reply.get("reply_sequence_inconsistent_with_firmware_rule"):
            sequence = _describe_sequence(reply)
            text += (
                f" WARNING: {sequence}; this sequence contradicts the board firmware's rule "
                "that the close statistics begin only when an open file is closed "
                "(`reply_sequence_inconsistent_with_firmware_rule`). It is recorded; "
                "the Run was not stopped for it."
            )
    return text


def collect_radio_link_recoveries(authority: dict) -> dict:
    """Per-Run recovery summaries for ``report_summary.v4.json``."""

    data_root = Path(authority.get("data_root") or ".")
    accepted = list(((authority.get("dataset") or {}).get("manifest") or {}).get("accepted_inputs") or [])
    runs: list[dict] = []
    counts = {"read": 0, "unreadable": 0, "no_reference": 0}
    for row in accepted:
        status, record = _run_record(data_root, row.get("run_manifest_ref"))
        counts[status] += 1
        block = (record or {}).get(RADIO_LINK_SUMMARY_KEY)
        if not isinstance(block, dict) or not int(block.get("count") or 0):
            continue
        runs.append({
            "run_id": row.get("run_id"),
            "formal_run_number": row.get("formal_run_number"),
            "count": int(block.get("count") or 0),
            "contexts": [str(item) for item in block.get("contexts") or []],
            "outcome": block.get("outcome"),
            **(
                {"closed_reply_lost_count": int(block["closed_reply_lost_count"])}
                if block.get("closed_reply_lost_count") else {}
            ),
            **(
                {"reply_sequence_inconsistent_count": int(block["reply_sequence_inconsistent_count"])}
                if block.get("reply_sequence_inconsistent_count") else {}
            ),
            **({"sd_close_replies": replies} if (replies := _sd_close_replies(block)) else {}),
        })
    return {
        "decision": "D-74",
        "presentation": "technical_trace_only",
        "runs": runs,
        "run_records_read": counts["read"],
        "run_records_unreadable": counts["unreadable"],
        "runs_without_record_reference": counts["no_reference"],
    }


def radio_link_trace_lines(block: dict | None) -> list[str]:
    """ONE plain Markdown line per Run with a recovery, else one 'none' line."""

    block = block or {}
    lines = []
    for run in block.get("runs") or []:
        count = int(run.get("count") or 0)
        lines.append(
            f"- Run {run.get('formal_run_number')} (`{run.get('run_id')}`): the EEG radio link "
            f"was reset {'once' if count == 1 else f'{count} times'} (D-74); "
            f"where: {', '.join(run.get('contexts') or ['not recorded'])}; "
            f"outcome: {run.get('outcome') or 'not recorded'}."
            + _close_reply_sentences(run)
        )
    if not lines:
        lines.append(
            "- No radio-link recovery (D-74) is recorded in the "
            f"{int(block.get('run_records_read') or 0)} Run record(s) read."
        )
    unread = int(block.get("run_records_unreadable") or 0) + int(
        block.get("runs_without_record_reference") or 0
    )
    if unread:
        lines.append(
            f"- {unread} Run record(s) could not be read for radio-link recoveries; "
            "their status is unknown, not \"none\"."
        )
    return lines


__all__ = ["collect_radio_link_recoveries", "radio_link_trace_lines"]
