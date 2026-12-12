"""Select the FINAL attempt of every Run slot for the BIDS publish step.  Read-only on ``data_root``.

* Main (``tree="main"``): the final attempts are the ACCEPTED ones, from
  ``ResearchProvenanceStore(data_root).accepted_index()["accepted"]`` (run_id -> attempt; validated against
  the Run manifests unless ``validate_accepted_index=False``, which tests with synthetic roots use).  Every
  other attempt in the Main tree is excluded with a reason: superseded by a pair re-record (from the
  pair-attempt ledger / pair states), QC failed, aborted, or "not_accepted".
* Technical validation (``tree="technical_validation"``, test data only): the newest completed attempt of a
  slot of the campaign that is not superseded.  "Superseded" comes from ``campaign_attempt_table`` (pair
  rewind) AND from the durable pair-attempt ledger ``pair_attempts.json`` read through
  ``tv_rerecord.ledger_for`` / ``pair_rerecord.AttemptLedger``: a ledger row of pair-K with attempt_key
  ``run_NNN_attempt_MM`` supersedes attempts 1..MM of BOTH slots 2K-1 and 2K, with the row's reason code.
* ``select_final_attempts(data_root, campaign_id=None, *, tree=None)``: tree defaults to "main" when
  ``campaign_id`` is None, else "technical_validation".
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from eeg import campaign_attempt_table as _cat

_REASON_CODES = {
    "superseded": "superseded",
    "aborted": "aborted",
    "in_progress": "in_progress",
    "unreadable": "unreadable",
    "reserved (no recording)": "reserved_no_recording",
}
_SRC = "campaign_attempt_table"
_LEDGER_SRC = "pair_attempts.json"
_PAIR_RE = re.compile(r"pair-(\d+)$")
_KEY_RE = re.compile(r"run_(\d+)_attempt_(\d+)$")


def _attempt_dir(data_root: Path, tree: str, slot: int, attempt: int) -> Optional[Path]:
    base = data_root / "experiment1" / Path(*str(tree).split("/"))
    for slot_name in (f"run_{slot:03d}", f"run_{slot}"):
        for att_name in (f"attempt_{attempt:02d}", f"attempt_{attempt}", f"attempt_{attempt:03d}"):
            candidate = base / slot_name / att_name
            if candidate.is_dir():
                return candidate
    return None


def _json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _opt(path: Path) -> Optional[Path]:
    return path if path.is_file() else None


def _sd_file(attempt_dir: Path) -> Optional[Path]:
    try:
        files = sorted(p for p in (attempt_dir / "raw" / "sd").iterdir()
                       if p.is_file() and p.suffix.upper() == ".TXT")
    except OSError:
        return None
    return files[0] if files else None


def _final_entry(adir: Optional[Path], *, run_id: str, attempt_id: str, slot: int, tree: str, status: str,
                 row: Optional[dict] = None) -> dict:
    manifest_path = adir / "run_manifest.json" if adir else None
    manifest = _json(manifest_path) if manifest_path else {}
    meta = manifest.get("operational_metadata") or {}
    row = row or {}
    return {
        "run_id": run_id, "attempt_id": attempt_id, "run_dir": adir, "slot": slot, "tree": tree,
        "started_at": meta.get("started_at") or row.get("started_at") or None,
        "stopped_at": meta.get("completed_at"),
        "sd_raw_path": _sd_file(adir) if adir else None,
        "live_csv_path": _opt(adir / "raw" / "wireless" / "continuous_eeg.csv") if adir else None,
        "markers_csv_path": _opt(adir / "raw" / "host_events" / "lsl_markers.csv") if adir else None,
        "condition_events_path": _opt(adir / "raw" / "host_events" / "condition_events.v2.jsonl") if adir else None,
        "run_manifest_path": _opt(manifest_path) if manifest_path else None,
        "disposition": str(meta.get("disposition") or ""),
        "status": status,
        "commit": str(meta.get("git_commit") or row.get("commit") or ""),
        "runtime_fingerprint": str(manifest.get("runtime_fingerprint") or row.get("runtime_fingerprint") or ""),
    }


def _ledger_reason(row: dict) -> tuple[str, str]:
    code = str(row.get("reason_code") or row.get("reason_class") or "pair_rerecord")
    text = str(row.get("reason_text") or "")
    return code, f"superseded by pair re-record ({code}){': ' + text if text else ''}"


_RESTART_RE = re.compile(r"^superseded by pair restart \(([^)]+)\)")


def _superseded_code(reason: str) -> str:
    """The reason code of an attempt the attempts table already marked superseded (pm144 m7)."""

    match = _RESTART_RE.match(str(reason or ""))
    return match.group(1) if match else _REASON_CODES["superseded"]


def _campaign_of(row: dict, adir: Optional[Path]) -> str:
    if row.get("campaign_id"):
        return str(row["campaign_id"])
    meta = (_json(adir / "run_manifest.json").get("operational_metadata") or {}) if adir else {}
    return str(meta.get("semantic_campaign_id") or "")


def _exclusion(run_id: str, attempt_id: str, code: str, text: str, source: str) -> dict:
    return {"run_id": run_id, "attempt_id": attempt_id, "reason_code": code, "reason_text": text, "source": source}


# ------------------------------------------------------------------ technical validation (test data)
def _when(value) -> Optional[datetime]:
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _tv_ledger_hits(root: Path, tree: str, campaign_id: str,
                    started: Optional[dict[tuple[int, int], str]] = None) -> dict[tuple[int, int], dict]:
    """(slot, attempt number) -> ledger row, for every attempt the pair-attempt ledger supersedes.

    Per slot, only what was actually superseded (review of 87c75937): the two slots of a pair need not share
    attempt numbers (run_001 at attempt_45 beside run_002 at attempt_09). For the slot of the row's own
    ``attempt_key`` that is attempts 1..MM. For the partner slot it is the attempts that started before the
    row was recorded (``started``: (slot, attempt) -> start time); when either time cannot be read, attempts
    1..MM except the partner's newest one -- a slot's newest attempt is never set aside on a guess.
    """

    from eeg import tv_rerecord  # lazy: heavy import

    started = started or {}
    parts = str(tree).split("/")
    if len(parts) < 2:
        return {}
    ledger = tv_rerecord.ledger_for(root, parts[1])  # read-only use
    try:
        rows = ledger.all_rows(tv_rerecord.SCOPE_TV)
    except Exception:  # noqa: BLE001 -- unreadable ledger: nothing can be proven superseded
        return {}
    hits: dict[tuple[int, int], dict] = {}
    # pm144 m7: an attempt covered by several rows is attributed to the EARLIEST one (the event that
    # actually set it aside), by recorded time, else by the smaller attempt number it covers to.
    best: dict[tuple[int, int], tuple] = {}
    for row in rows:
        pair_id = str(row.get("pair_id", ""))
        pair, key = _PAIR_RE.search(pair_id), _KEY_RE.search(str(row.get("attempt_key", "")))
        if pair_id.split("/")[0] != str(campaign_id) or not pair or not key:
            continue
        k, own_slot, upto = int(pair.group(1)), int(key.group(1)), int(key.group(2))
        recorded = _when(row.get("recorded_at"))
        for slot in (2 * k - 1, 2 * k):
            numbers = sorted(n for (s, n) in started if s == slot)
            if slot == own_slot:
                superseded = [n for n in range(1, upto + 1)]
            elif recorded is not None and numbers:
                superseded = [n for n in numbers
                              if (t := _when(started.get((slot, n)))) is not None and t < recorded]
            else:
                newest = numbers[-1] if numbers else None
                superseded = [n for n in range(1, upto + 1) if n != newest]
            order = (recorded.timestamp() if recorded is not None else float("inf"), upto)
            for n in superseded:
                if (slot, n) not in best or order < best[(slot, n)]:
                    best[(slot, n)] = order
                    hits[(slot, n)] = row
    return hits


def _select_tv(root: Path, campaign_id: str) -> dict:
    rows = _cat.build_rows(root)
    kept = []
    for r in rows:
        if not (isinstance(r.get("slot"), int) and isinstance(r.get("attempt"), int)):
            continue
        if r.get("outcome") in ("postflight-block", _cat.AUTO_RETRY_OUTCOME):
            continue
        adir = _attempt_dir(root, r["tree"], r["slot"], r["attempt"])
        if _campaign_of(r, adir) != str(campaign_id):
            continue
        kept.append((r, adir))
    by_slot: dict[tuple, list] = {}
    for r, adir in kept:
        by_slot.setdefault((r["tree"], r["slot"]), []).append((r, adir))
    hits_cache: dict[str, dict] = {}

    final: list[dict] = []
    excluded: list[dict] = []
    starts_by_tree: dict[str, dict[tuple[int, int], str]] = {}
    for r, _adir in kept:
        starts_by_tree.setdefault(r["tree"], {})[(r["slot"], r["attempt"])] = r.get("started_at") or ""
    for (tree, slot), group in sorted(by_slot.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        group.sort(key=lambda g: g[0]["attempt"])
        if tree not in hits_cache:
            hits_cache[tree] = _tv_ledger_hits(root, tree, campaign_id, starts_by_tree.get(tree, {}))
        hits = hits_cache[tree]
        completed = [g for g in group if g[0]["outcome"] == "completed" and (slot, g[0]["attempt"]) not in hits]
        chosen = completed[-1][0] if completed else None
        for r, adir in group:
            run_id, attempt_id = f"run_{slot:03d}", f"attempt_{r['attempt']:02d}"
            hit = hits.get((slot, r["attempt"]))
            if r is chosen:
                final.append(_final_entry(adir, run_id=run_id, attempt_id=attempt_id, slot=slot, tree=tree,
                                          status=r["outcome"], row=r))
            elif hit is not None and (
                r["outcome"] == "completed"
                or (r["outcome"] == "superseded" and str(r.get("reason") or "") in ("", _ledger_reason(hit)[1]))
            ):
                code, text = _ledger_reason(hit)
                excluded.append(_exclusion(run_id, attempt_id, code, text, _LEDGER_SRC))
            elif r["outcome"] == "superseded":
                # pm144 m7: set aside by an earlier event (a pair restart or rewind) than the ledger row
                # that also covers it; the reason is that event's, never the later one's.
                excluded.append(_exclusion(run_id, attempt_id, _superseded_code(r.get("reason")),
                                           str(r.get("reason") or ""), _SRC))
            elif hit is not None:
                own = _REASON_CODES.get(r["outcome"], str(r["outcome"]))
                text = str(r.get("reason") or r.get("rule_code") or "")
                code, ltext = _ledger_reason(hit)
                excluded.append(_exclusion(run_id, attempt_id, own, f"{text}; also {ltext}".strip("; "), _SRC))
            elif r["outcome"] == "completed":
                excluded.append(_exclusion(run_id, attempt_id, "replaced_by_newer_attempt",
                                           f"a newer completed attempt ({chosen_name(chosen)}) of this slot exists", _SRC))
            else:
                excluded.append(_exclusion(run_id, attempt_id, _REASON_CODES.get(r["outcome"], str(r["outcome"])),
                                           str(r.get("reason") or r.get("rule_code") or ""), _SRC))
    final.sort(key=lambda e: e["slot"])
    return {"campaign_id": str(campaign_id), "tree": "technical_validation", "final": final, "excluded": excluded}


def chosen_name(row: Optional[dict]) -> str:
    return f"attempt_{row['attempt']:02d}" if row else "none"


# ------------------------------------------------------------------ Main
def _accepted_index(root: Path, validate: bool) -> dict:
    if validate:
        from eeg.research_provenance import ResearchProvenanceStore

        return ResearchProvenanceStore(root).accepted_index(trust_unchanged_files=False)
    index = _json(root / "experiment1" / "main" / "accepted_attempts.json")
    index.setdefault("accepted", {})
    return index


def select_accepted_main(data_root, campaign_id: Optional[str] = None, *, validate_accepted_index: bool = True) -> dict:
    """Main: final = accepted index; every other attempt of the Main tree is excluded with a reason."""

    from eeg import pair_rerecord

    root = Path(data_root)
    index = _accepted_index(root, validate_accepted_index)
    accepted = {str(run): str((entry or {}).get("attempt_id")) for run, entry in (index.get("accepted") or {}).items()}
    main_root = root / "experiment1" / "main"
    pair_rows = pair_rerecord.collect_pair_attempts(main_root, "main", pair_states=index.get("pair_states") or {})
    rows = [r for r in _cat.build_rows(root) if r.get("tree") == "main"
            and isinstance(r.get("slot"), int) and isinstance(r.get("attempt"), int)
            and r.get("outcome") not in ("postflight-block", _cat.AUTO_RETRY_OUTCOME)]
    final: list[dict] = []
    excluded: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for r in sorted(rows, key=lambda r: (r["slot"], r["attempt"])):
        run_id, attempt_id = f"run_{r['slot']:03d}", f"attempt_{r['attempt']:02d}"
        adir = _attempt_dir(root, "main", r["slot"], r["attempt"])
        seen.add((run_id, attempt_id))
        if accepted.get(run_id) == attempt_id:
            final.append(_final_entry(adir, run_id=run_id, attempt_id=attempt_id, slot=r["slot"], tree="main",
                                      status="accepted", row=r))
            continue
        if campaign_id and r.get("campaign_id") and str(r["campaign_id"]) != str(campaign_id):
            continue
        manifest = _json(adir / "run_manifest.json") if adir else {}
        ident = manifest.get("scientific_identity") or {}
        meta = manifest.get("operational_metadata") or {}
        disposition = str(meta.get("disposition") or "").lower()
        pair = next((p for p in pair_rows
                     if p.get("pair_id") == ident.get("reversal_pair_id")
                     and str(p.get("generation")) == str(ident.get("pair_generation"))), None)
        if pair is not None:
            code, text = _ledger_reason(pair)
            excluded.append(_exclusion(run_id, attempt_id, code, text, _LEDGER_SRC if pair.get("source") == "ledger" else "accepted_attempts.json pair_states"))
        elif r["outcome"] == "aborted" or disposition == "aborted":
            excluded.append(_exclusion(run_id, attempt_id, str(r.get("rule_code") or "aborted"),
                                       str(r.get("reason") or "aborted"), _SRC))
        elif disposition == "qc_failed":
            excluded.append(_exclusion(run_id, attempt_id, "qc_failed", "quality check failed", _SRC))
        elif r["outcome"] in ("in_progress", "unreadable", "reserved (no recording)"):
            excluded.append(_exclusion(run_id, attempt_id, _REASON_CODES.get(r["outcome"], r["outcome"]),
                                       str(r.get("reason") or ""), _SRC))
        else:
            excluded.append(_exclusion(run_id, attempt_id, "not_accepted",
                                       f"attempt ended '{disposition or r['outcome']}' but is not in the accepted index", "accepted_attempts.json"))
    for run, attempt in sorted(accepted.items()):  # accepted but with no row (should not happen): still final
        if (run, attempt) not in seen:
            m = re.search(r"(\d+)$", run)
            slot = int(m.group(1)) if m else 0
            final.append(_final_entry(main_root / run / attempt if (main_root / run / attempt).is_dir() else None,
                                      run_id=run, attempt_id=attempt, slot=slot, tree="main", status="accepted"))
    final.sort(key=lambda e: e["slot"])
    return {"campaign_id": str(campaign_id) if campaign_id else None, "tree": "main",
            "final": final, "excluded": excluded}


def select_final_attempts(data_root, campaign_id: Optional[str] = None, *, tree: Optional[str] = None,
                          validate_accepted_index: bool = True) -> dict:
    """Return ``{"campaign_id", "tree", "final": [...], "excluded": [...]}`` (see module docstring)."""

    tree = tree or ("main" if campaign_id is None else "technical_validation")
    if tree == "main":
        return select_accepted_main(data_root, campaign_id, validate_accepted_index=validate_accepted_index)
    if tree != "technical_validation":
        raise ValueError(f"unknown tree {tree!r}")
    if not campaign_id:
        raise ValueError("technical-validation selection needs a campaign_id")
    return _select_tv(Path(data_root), str(campaign_id))
