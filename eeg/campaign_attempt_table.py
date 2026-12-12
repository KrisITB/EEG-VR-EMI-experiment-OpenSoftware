"""Campaign attempts table: one row per attempt directory, read-only.

Built from durable disk only (each attempt's ``run_manifest.json`` and its
``raw/sd`` folder under ``<data_root>/experiment1/``), never from live state.
Covers Main and the technical-validation tree.  Rule codes are names only,
parsed from text the system already wrote; no threshold, QC rule or
behaviour is defined or changed here.  Anything that cannot be parsed is
left blank and the reason text is kept; nothing is guessed.  An unreadable
attempt is listed, not skipped.

CLI: ``python -m eeg.campaign_attempt_table [--csv|--md] [--data-root PATH]``.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from eeg.contracts.purpose import continuation_record_text

logger = logging.getLogger(__name__)

CSV_NAME = "campaign_attempts.csv"
MD_NAME = "campaign_attempts.md"

COLUMNS = (
    "tree", "context", "campaign_id", "slot", "attempt", "started_at", "duration_s",
    "outcome", "rule_code", "sd_close_failed", "channel", "value", "unit", "threshold",
    "sd_file", "reason",
    # Software version each attempt ran on (appended; earlier columns keep their meaning)
    # operational_metadata.git_commit and the Arm-frozen top-level runtime_fingerprint.
    "commit", "runtime_fingerprint",
    # Review E (appended): "automatic retry" when the attempt was started by an automatic
    # retry's resume (from the retry ledger), else blank (an operator's start/resume).
    "started_by",
    # (appended) plain words for the continuation evidence the Run's card record
    # keeps (``sd_card.reconnect_continuation``), else blank.
    "continuation",
)

SD_RECORD_RELATIVE = ("derived", "sd_session_record.v1.json")
_SD_CLOSE_SPLIT = re.compile(r";\s*physical_sd_close_failed")

_ATTEMPT_RE = re.compile(r"attempt_(\d+)$")
_RUN_RE = re.compile(r"run_(\d+)$")
_IMPEDANCE_RE = re.compile(
    r"impedance for (CH\d+) is ([0-9.]+) (kOhm), above the ([0-9.]+) kOhm limit"
)
_CHANNEL_RE = re.compile(r"\bCH\d{2}\b")

_COMPLETED = {
    "acquisition_complete", "awaiting_sd", "sd_attached", "qc_running",
    "qc_passed", "not_evaluable", "accepted",
}
_SUPERSEDED = {"qc_failed", "excluded"}


def _parse_time(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _primary_reason(reason: str) -> str:
    """The reason text before any secondary SD-close failure."""

    primary = _SD_CLOSE_SPLIT.split(reason, maxsplit=1)[0].strip()
    return "" if primary.startswith("physical_sd_close_failed") else primary


def _sd_close_failed(reason: str) -> bool:
    return "physical_sd_close_failed" in reason or "sd_close_failed" in reason.lower()


def _rule_code(reason: str, outcome: str, stream_loss_at: Any) -> str:
    """Rule code from the PRIMARY reason; an SD-close failure is a separate flag."""

    if outcome == "reserved (no recording)":
        return "run_start_refused" if reason else ""
    if outcome != "aborted":
        return ""
    primary = _primary_reason(reason)
    low = primary.lower()
    if not low:
        return "sd_close_failed" if _sd_close_failed(reason) else "unknown"
    if low.startswith("immersive_entry_unconfirmed"):
        # First: its embedded per-attempt messages can contain the words
        # checked below (stream loss, pre-flight, post-flight).
        return "immersive_entry_unconfirmed"
    if "stream_loss" in low or "eeg stream lost" in low:
        # "EEG stream lost" = the link was already dead before a contact scan
        # (checked before the pre/post-flight branches, whose wording the
        # abort text also carries).
        return "stream_loss"
    if "pre-flight" in low or "preflight" in low:
        return "preflight_policy"
    if "post-flight" in low or "postflight" in low:
        return "postflight_policy"
    if low.startswith(("operator_stop", "operator_abort")):
        return "operator_stop"
    if stream_loss_at:
        return "stream_loss"
    return "unknown"


def attempt_sd_file(attempt_dir: Path) -> str:
    """SD file name of THIS attempt only: the board-reported name from its own
    session record, else the imported copy under its own ``raw/sd/``."""

    try:
        record = json.loads(Path(attempt_dir).joinpath(*SD_RECORD_RELATIVE).read_text(encoding="utf-8"))
        name = record.get("board_reported_filename")
        if isinstance(name, str) and name.strip():
            return name.strip()
    except (OSError, ValueError, AttributeError):
        pass
    try:
        files = sorted(p.name for p in (Path(attempt_dir) / "raw" / "sd").iterdir() if p.is_file())
        return files[0] if files else ""
    except OSError:
        return ""


def _impedance_fill(row: dict, reason: str) -> None:
    """Fill channel/value/unit/threshold only when exactly one failure matches."""

    matches = _IMPEDANCE_RE.findall(reason)
    if len(matches) == 1:
        row["channel"], row["value"], row["unit"], row["threshold"] = matches[0]
    elif not matches:
        channels = sorted(set(_CHANNEL_RE.findall(reason)))
        if len(channels) == 1:
            row["channel"] = channels[0]


RUNTIME_RECORD_RELATIVE = ("raw", "host_events", "protocol_runtime.json")
_CONTINUATION_KEY = b'"reconnect_continuation"'


def attempt_continuation_text(attempt_dir: Path, manifest: Optional[dict] = None) -> str:
    """plain words for THIS attempt's recorded continuation evidence, else ``""``.

    Read from the Run's card record ``raw/host_events/protocol_runtime.json`` (the
    legacy layout keeps ``sd_card`` in ``run_manifest.json``). The runtime record is
    several MB, so it is parsed only when it names the field. Never raises."""

    evidence = None
    try:
        data = Path(attempt_dir).joinpath(*RUNTIME_RECORD_RELATIVE).read_bytes()
        if _CONTINUATION_KEY in data:
            runtime = json.loads(data)
            if isinstance(runtime, dict) and isinstance(runtime.get("sd_card"), dict):
                evidence = runtime["sd_card"].get("reconnect_continuation")
    except (OSError, ValueError):
        evidence = None
    if evidence is None and isinstance(manifest, dict) and isinstance(manifest.get("sd_card"), dict):
        evidence = manifest["sd_card"].get("reconnect_continuation")
    try:
        return continuation_record_text(evidence)
    except Exception:  # noqa: BLE001 -- display only: a malformed record shows nothing
        return ""


def _blank_row(tree: str, slot: Any, attempt: Any) -> dict:
    row = {c: "" for c in COLUMNS}
    row.update(tree=tree, slot=slot, attempt=attempt)
    return row


def _row_for(tree: str, run_dir: Path, attempt_dir: Path, slot: int, attempt: int) -> dict:
    row = _blank_row(tree, slot, attempt)
    row["context"] = tree.split("/", 1)[1] if "/" in tree else ""
    row["sd_file"] = attempt_sd_file(attempt_dir)
    try:
        manifest = json.loads((attempt_dir / "run_manifest.json").read_text(encoding="utf-8"))
        meta = manifest["operational_metadata"]
        disposition = str(meta["disposition"]).strip().lower()
    except (OSError, ValueError, KeyError, TypeError):
        row["outcome"] = "unreadable"
        return row
    snapshot = meta.get("purpose_snapshot") if isinstance(meta.get("purpose_snapshot"), dict) else {}
    row["campaign_id"] = str(
        meta.get("campaign_id") or snapshot.get("campaign_id") or meta.get("semantic_campaign_id") or ""
    )
    row["commit"] = str(meta.get("git_commit") or "")
    row["runtime_fingerprint"] = str(manifest.get("runtime_fingerprint") or "")
    row["continuation"] = attempt_continuation_text(attempt_dir, manifest)
    if not row["context"]:
        row["context"] = str(snapshot.get("context_id") or "")
    details = meta.get("status_details") or {}
    reason = ""
    if isinstance(details, dict):
        reason = str(details.get("abort_reason") or details.get("reason") or "")
    started, completed = meta.get("started_at"), meta.get("completed_at")
    row["started_at"] = started or ""
    t0, t1 = _parse_time(started), _parse_time(completed)
    if t0 and t1:
        try:
            row["duration_s"] = int((t1 - t0).total_seconds())
        except TypeError:  # naive vs aware
            pass
    if disposition == "aborted":
        outcome = "aborted"
    elif disposition == "reserved":
        outcome = "reserved (no recording)"
    elif disposition in _COMPLETED:
        outcome = "completed"
    elif disposition in _SUPERSEDED:
        outcome = "superseded"
    elif disposition == "recording":
        outcome = "in_progress"
    else:
        outcome = "unreadable"
    row["outcome"] = outcome
    row["reason"] = reason
    row["rule_code"] = _rule_code(reason, outcome, meta.get("stream_loss_detected_at"))
    row["sd_close_failed"] = "yes" if (reason and _sd_close_failed(reason)) else ""
    _impedance_fill(row, _primary_reason(reason))
    return row


def aborted_attempt_sd_file(data_root: str | Path, slot: int, since_epoch: float) -> Optional[str]:
    """SD file of the ABORTED attempt of ``slot`` started at/after ``since_epoch``.

    Reads that attempt's own record only; never falls back to another attempt,
    tree or context.  None when it cannot be identified or has no name.
    """

    best: Optional[tuple] = None
    for _tree, base in _trees(Path(data_root) / "experiment1"):
        slot_dir = base / f"run_{int(slot):03d}"
        try:
            dirs = [p for p in slot_dir.iterdir() if p.is_dir() and _ATTEMPT_RE.match(p.name)]
        except OSError:
            continue
        for attempt_dir in dirs:
            try:
                meta = json.loads((attempt_dir / "run_manifest.json").read_text(encoding="utf-8"))["operational_metadata"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            t = _parse_time(meta.get("started_at"))
            if str(meta.get("disposition")).lower() != "aborted" or t is None:
                continue
            epoch = (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()
            if epoch >= since_epoch and (best is None or epoch > best[0]):
                best = (epoch, attempt_dir)
    if best is None:
        return None
    return attempt_sd_file(best[1]) or None


def _trees(root: Path):
    main = root / "main"
    if main.is_dir():
        yield "main", main
    tv = root / "technical_validation"
    if tv.is_dir():
        for ctx in sorted(p for p in tv.iterdir() if p.is_dir()):
            yield f"technical_validation/{ctx.name}", ctx


def build_rows(data_root: str | Path = "data") -> list[dict]:
    root = Path(data_root) / "experiment1"
    rows: list[dict] = []
    for tree, base in _trees(root):
        try:
            run_dirs = sorted(p for p in base.iterdir() if p.is_dir() and _RUN_RE.match(p.name))
        except OSError:
            continue
        for run_dir in run_dirs:
            slot = int(_RUN_RE.match(run_dir.name).group(1))
            try:
                attempts = sorted(
                    (int(m.group(1)), p) for p in run_dir.iterdir()
                    if p.is_dir() and (m := _ATTEMPT_RE.match(p.name))
                )
            except OSError:
                continue
            for number, attempt_dir in attempts:
                rows.append(_row_for(tree, run_dir, attempt_dir, slot, number))
    _mark_rewound(rows, Path(data_root))
    _mark_automatic(rows, Path(data_root))
    rows.extend(_link_blocks(_block_rows(Path(data_root)), rows))
    rows.extend(_auto_retry_rows(Path(data_root)))
    rows.sort(key=lambda r: (r["tree"] != "main", r["tree"], r["slot"] or 0, r["attempt"] or 0,
                             r["outcome"] == "postflight-block"))
    return rows


STATE_FILENAME = "campaign_state.json"


def _epoch(value: Any) -> Optional[float]:
    t = _parse_time(value)
    if t is None:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


LEDGER_FILENAME = "campaign_pair_recoveries.json"


def append_recovery_ledger(data_root: str | Path, entry: dict) -> None:
    """Append one pair recovery to a durable ledger next to the state file.

    ``campaign_state.json`` resets ``pair_recoveries`` when a new campaign
    starts; this ledger keeps each recovery with its campaign id and start time
    so older rewinds stay marked.  Best effort for the caller.
    """

    root = Path(data_root)
    path = root / LEDGER_FILENAME
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            entries = []
    except (OSError, ValueError):
        entries = []
    entries.append(entry)
    root.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, json.dumps(entries, indent=2, sort_keys=True))


def _recovery_entries(data_root: Path) -> list[dict]:
    """Recoveries from the ledger plus the current state (the current campaign's)."""

    entries: list[dict] = []
    try:
        ledger = json.loads((data_root / LEDGER_FILENAME).read_text(encoding="utf-8"))
        entries.extend(e for e in ledger if isinstance(e, dict))
    except (OSError, ValueError, TypeError):
        pass
    try:
        state = json.loads((data_root / STATE_FILENAME).read_text(encoding="utf-8"))
        for rec in state.get("pair_recoveries") or []:
            if isinstance(rec, dict):
                entries.append({
                    **rec,
                    "campaign_id": state.get("campaign_id"),
                    "campaign_started_at": state.get("started_at"),
                })
    except (OSError, ValueError, AttributeError):
        pass
    return entries


def _any_epoch(value: Any) -> Optional[float]:
    """A recorded time as epoch seconds: a number as it is, else an ISO 8601 text."""

    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return _epoch(value)


def _recovery_reason(rec: dict) -> str:
    if rec.get("kind") == "pair_restart":
        code = str(rec.get("reason_code") or "pair_interrupted_restart")
        text = str(rec.get("reason_text") or "")
        return f"superseded by pair restart ({code}){': ' + text if text else ''}"
    return str(rec.get("reason_text") or "pair rewound after a failed boundary scan")


def _recovery_events(rows: list[dict], data_root: Path):
    """``(row, when, reason)`` for every completed TV attempt a pair recovery (a failed boundary
    scan's rewind, or a pair restart after an interruption) superseded.

    Only attempts of the recovering campaign are marked: started at/after that
    campaign's start and before ``recovered_at``, and not stamped with a
    different campaign id.  Attempts of other campaigns are left unchanged.
    (The recovery's affected ids are protocol run ids with no attempt id, so
    the start-time window is the guard.)  Times may be epoch numbers or ISO
    text (a pair restart writes ISO text; pm144 m6: it was silently skipped).
    """

    for rec in _recovery_entries(data_root):
        try:
            first, last = int(rec["pair_start"]), int(rec["pair_end"])
        except (KeyError, TypeError, ValueError):
            continue
        cutoff = _any_epoch(rec.get("recovered_at"))
        began = _any_epoch(rec.get("campaign_started_at"))
        if cutoff is None or began is None:
            continue
        camp = str(rec.get("campaign_id") or "")
        for row in rows:
            started = _epoch(row["started_at"])
            if (
                row["outcome"] == "completed"
                and str(row["tree"]).startswith("technical_validation")
                and isinstance(row["slot"], int) and first <= row["slot"] <= last
                and started is not None and began <= started < cutoff
                and (not row["campaign_id"] or not camp or row["campaign_id"] == camp)
            ):
                yield row, cutoff, _recovery_reason(rec)


def _ledger_events(rows: list[dict], data_root: Path):
    """``(row, when, reason)`` for every completed TV attempt the durable pair-attempt ledger
    (``pair_attempts.json``: an SD-file re-record or a pair restart) supersedes (pm144 m6: the
    attempts table never read it, so those attempts showed "completed")."""

    from eeg.research_export import bids_selection  # lazy: it imports this module

    groups: dict[tuple[str, str], dict[tuple[int, int], dict]] = {}
    for row in rows:
        if (
            str(row["tree"]).startswith("technical_validation/") and row["campaign_id"]
            and isinstance(row["slot"], int) and isinstance(row["attempt"], int)
        ):
            groups.setdefault((row["tree"], row["campaign_id"]), {})[(row["slot"], row["attempt"])] = row
    for (tree, campaign), members in groups.items():
        started = {key: row.get("started_at") or "" for key, row in members.items()}
        try:
            hits = bids_selection._tv_ledger_hits(data_root, tree, campaign, started)
        except Exception:  # noqa: BLE001 -- display only: an unreadable ledger marks nothing
            continue
        for key, hit in hits.items():
            row = members.get(key)
            if row is not None and row["outcome"] == "completed":
                when = _any_epoch(hit.get("recorded_at"))
                yield row, (float("inf") if when is None else when), bids_selection._ledger_reason(hit)[1]


def _mark_rewound(rows: list[dict], data_root: Path) -> None:
    """A completed attempt whose pair was superseded shows 'superseded', with the reason of the
    EARLIEST event that superseded it (pm144 m7: an attempt set aside by a pair restart is not
    re-attributed to a later re-record of the same pair). Events: the pair recoveries
    (``_recovery_events``) and the pair-attempt ledger (``_ledger_events``)."""

    chosen: dict[int, tuple[float, str, dict]] = {}
    for source in (_recovery_events(rows, data_root), _ledger_events(rows, data_root)):
        for row, when, reason in source:
            if id(row) not in chosen or when < chosen[id(row)][0]:
                chosen[id(row)] = (when, reason, row)
    for _when, reason, row in chosen.values():
        row["outcome"] = "superseded"
        row["reason"] = row["reason"] or reason


def _link_blocks(blocks: list[dict], rows: list[dict]) -> list[dict]:
    """Give block rows the tree/context/campaign of the attempt they belong to."""

    for block in blocks:
        same = [
            r for r in rows
            if r["slot"] == block["slot"] and r["attempt"] == block["attempt"]
            and (r["tree"] == block["tree"] or str(r["tree"]).startswith(block["tree"] + "/"))
        ]
        if len(same) == 1:
            block["tree"], block["context"] = same[0]["tree"], same[0]["context"]
            block["campaign_id"] = block["campaign_id"] or same[0]["campaign_id"]
            block["started_at"] = same[0]["started_at"]
    return blocks


def _block_records(data_root: Path) -> list[dict]:
    """Every durable post-flight block (active, resolved, archived), as dicts."""

    # read through boundary_contact's cached accessor (private copies)
    # not a second full parse of the file; unreadable still means no blocks.
    from eeg.protocol_execution import boundary_contact

    try:
        state = boundary_contact.read_view(data_root, "block", "history")
    except (OSError, ValueError, boundary_contact.BoundaryContactStateError):
        return []
    found: list[dict] = []
    if isinstance(state.get("block"), dict):
        found.append(state["block"])
    for entry in state.get("history") or []:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("block"), dict) and entry.get("block_archived") is not None:
            found.append(entry["block"])
        elif entry.get("block_resolved") is not None:
            found.append({
                "blocked_after_run_id": entry.get("block_resolved"),
                "blocked_after_attempt_id": entry.get("block_resolved_attempt_id"),
                "scientific_purpose": entry.get("scientific_purpose"),
                "channels": entry.get("channels"),
                "values": {},
                "rule": entry.get("rule"),
                "diagnosis": entry.get("diagnosis"),
            })
    return found


def _block_rows(data_root: Path) -> list[dict]:
    rows: list[dict] = []
    for block in _block_records(data_root):
        rule = str(block.get("rule") or "")
        if not rule.startswith("postflight_policy"):
            continue
        run_match = re.search(r"(\d+)$", str(block.get("blocked_after_run_id") or ""))
        att_match = _ATTEMPT_RE.search(str(block.get("blocked_after_attempt_id") or ""))
        purpose = str(block.get("scientific_purpose") or "").upper()
        tree = "main" if purpose == "MAIN_EXPERIMENT" else (
            "technical_validation" if purpose == "TECHNICAL_VALIDATION" else "")
        inner = rule[len("postflight_policy"):].strip()
        if inner.startswith("(") and inner.endswith(")"):
            inner = inner[1:-1]
        reasons = [r.strip() for r in inner.split("; ") if r.strip()] or [""]
        values = block.get("values") if isinstance(block.get("values"), dict) else {}
        channels = [str(c) for c in (block.get("channels") or []) if isinstance(c, str)]
        for reason in reasons:
            row = _blank_row(
                tree,
                int(run_match.group(1)) if run_match else "",
                int(att_match.group(1)) if att_match else "",
            )
            row.update(outcome="postflight-block", rule_code="postflight_policy", reason=reason or rule)
            row["campaign_id"] = str(block.get("campaign_id") or "")
            _impedance_fill(row, reason)
            if row["channel"] and not row["value"] and values.get(row["channel"]) is not None:
                row["value"], row["unit"] = str(values[row["channel"]]), "kOhm"
            elif not reason and len(channels) == 1:
                row["channel"] = channels[0]
            rows.append(row)
        diagnosis = str(block.get("diagnosis") or "").strip()
        if diagnosis:
            # Likely cause of the block (e.g. a dead board). Shown beside the
            # channel rows; it has no rule_code, so it is not counted as a rule.
            row = _blank_row(
                tree,
                int(run_match.group(1)) if run_match else "",
                int(att_match.group(1)) if att_match else "",
            )
            row.update(outcome="postflight-block", reason=diagnosis)
            row["campaign_id"] = str(block.get("campaign_id") or "")
            rows.append(row)
    return rows


AUTO_RETRY_OUTCOME = "auto-retry"
STARTED_BY_AUTOMATIC = "automatic retry"


def _mark_automatic(rows: list[dict], data_root: Path) -> None:
    """Review E: mark, per resumed automatic retry, the first attempt of the same tree and
    slot that started at or after the retry's recovery began as started by it. Display
    only: it never changes an outcome, a rule code or any count."""

    from eeg import campaign_auto_retry  # local: the retry module imports nothing from here

    for entry in campaign_auto_retry.read_ledger(data_root):
        if entry.get("outcome") != "resumed":
            continue
        slot = entry.get("run_index")
        since = entry.get("recovery_started_at") or entry.get("scheduled_at")
        try:
            since_dt = datetime.fromtimestamp(float(since), tz=timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        prefix = "main" if entry.get("purpose") == "main" else "technical_validation/"
        candidates = []
        for row in rows:
            tree = str(row.get("tree") or "")
            if (tree != "main") if prefix == "main" else not tree.startswith(prefix):
                continue
            if row.get("slot") != slot or row.get("started_by"):
                continue
            started = _parse_time(row.get("started_at"))
            if started is None or started.tzinfo is None:
                continue
            if started >= since_dt:
                candidates.append((started, row))
        if candidates:
            min(candidates, key=lambda c: c[0])[1]["started_by"] = STARTED_BY_AUTOMATIC


def _iso(epoch: Any) -> str:
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _auto_retry_rows(data_root: Path) -> list[dict]:
    """One row per automatic retry (technical validation or Main), from its durable ledger.

    Says which recovery happened, when, after which cause, how long it waited and
    how it ended. It has no rule code, so it is never counted as a rule.
    """

    from eeg import campaign_auto_retry  # local: the retry module imports nothing from here

    rows: list[dict] = []
    for entry in campaign_auto_retry.read_ledger(data_root):
        slot = entry.get("run_index")
        tree = "main" if entry.get("purpose") == "main" else "technical_validation"
        row = _blank_row(tree, slot if isinstance(slot, int) else "", "")
        row["outcome"] = AUTO_RETRY_OUTCOME
        row["campaign_id"] = str(entry.get("campaign_id") or "")
        when = entry.get("recovery_started_at") or entry.get("scheduled_at") or entry.get("finished_at")
        row["started_at"] = _iso(when)
        try:
            row["duration_s"] = int(float(entry["finished_at"]) - float(entry["scheduled_at"]))
        except (KeyError, TypeError, ValueError):
            pass
        row["reason"] = campaign_auto_retry.describe(entry)
        rows.append(row)
    return rows


def runs_per_version(rows: list[dict]) -> list[dict]:
    """How many attempts ran on each software version (commit + runtime fingerprint).

    Only attempt rows count (block and automatic-retry rows have no version). A blank
    commit or fingerprint is kept as its own group (""), never guessed. Returns one
    dict per version with ``attempts`` and per-outcome counts, oldest first by the
    earliest attempt start.
    """

    groups: dict[tuple[str, str], dict] = {}
    for row in rows:
        if row.get("outcome") in ("postflight-block", AUTO_RETRY_OUTCOME):
            continue
        key = (str(row.get("commit") or ""), str(row.get("runtime_fingerprint") or ""))
        group = groups.setdefault(key, {
            "commit": key[0], "runtime_fingerprint": key[1], "attempts": 0,
            "outcomes": {}, "first_started_at": "",
        })
        group["attempts"] += 1
        outcome = str(row.get("outcome") or "")
        group["outcomes"][outcome] = group["outcomes"].get(outcome, 0) + 1
        started = str(row.get("started_at") or "")
        if started and (not group["first_started_at"] or started < group["first_started_at"]):
            group["first_started_at"] = started
    return sorted(groups.values(), key=lambda g: (g["first_started_at"] == "", g["first_started_at"]))


def rule_counts(rows: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for row in rows:
        if row["rule_code"]:
            counts[row["rule_code"]] = counts.get(row["rule_code"], 0) + 1
    return counts


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


def to_markdown(rows: list[dict]) -> str:
    esc = lambda v: str(v).replace("|", "\\|").replace("\n", " ")
    lines = ["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
    for row in rows:
        lines.append("| " + " | ".join(esc(row[c]) for c in COLUMNS) + " |")
    lines.append("")
    lines.append("Per-rule counts:")
    counts = rule_counts(rows)
    lines.extend(f"- {k}: {v}" for k, v in sorted(counts.items())) if counts else lines.append("- none")
    return "\n".join(lines) + "\n"


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_outputs(data_root: str | Path) -> None:
    """Write the CSV and Markdown next to ``campaign_state.json`` (atomically)."""

    root = Path(data_root)
    rows = build_rows(root)
    root.mkdir(parents=True, exist_ok=True)
    _atomic_write(root / CSV_NAME, to_csv(rows))
    _atomic_write(root / MD_NAME, to_markdown(rows))
    _write_pair_attempts_report(root)


PAIR_ATTEMPTS_MD_NAME = "pair_attempts.md"
TV_PAIR_ATTEMPTS_MD_NAME = "pair_attempts_technical_validation.md"


def _write_pair_attempts_report(root: Path) -> None:
    """W5 : every re-record of every pair, whatever its reason, with the reason it failed."""

    from eeg import pair_rerecord

    rows = pair_rerecord.collect_pair_attempts(root / "experiment1" / "main")
    if rows:
        _atomic_write(
            root / PAIR_ATTEMPTS_MD_NAME,
            "# Pair re-records (every attempt and the reason it failed)\n\n" + pair_rerecord.rows_markdown(rows),
        )
    # technical-validation re-records, from their own ledgers (read-only), in a file beside it.
    tv_rows = []
    for ledger_path in sorted((root / "experiment1" / "technical_validation").glob("*/" + pair_rerecord.PAIR_ATTEMPTS_FILENAME)):
        try:
            tv_rows += [
                {**r, "reason_class": r.get("reason_code")}
                for r in pair_rerecord.AttemptLedger(ledger_path).all_rows(pair_rerecord.TECHNICAL_VALIDATION_SCOPE)
            ]
        except pair_rerecord.RerecordError:
            continue
    if tv_rows:
        _atomic_write(
            root / TV_PAIR_ATTEMPTS_MD_NAME,
            "# Technical-validation pair re-records (every attempt and the reason it failed)\n\n"
            + pair_rerecord.rows_markdown(tv_rows),
        )


def write_outputs_best_effort(data_root: str | Path) -> bool:
    """The one helper the campaign uses: a failure is logged, never raised."""

    try:
        write_outputs(data_root)
        return True
    except Exception as exc:
        logger.warning("campaign attempts table not written under %s: %s", data_root, exc)
        return False


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m eeg.campaign_attempt_table")
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--csv", action="store_true")
    fmt.add_argument("--md", action="store_true")
    parser.add_argument("--data-root", default="data")
    args = parser.parse_args(argv)
    rows = build_rows(args.data_root)
    if args.csv:
        sys.stdout.write(to_csv(rows))
    else:
        sys.stdout.write(to_markdown(rows))
    if args.csv:
        for k, v in sorted(rule_counts(rows).items()):
            sys.stderr.write(f"{k}: {v}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
