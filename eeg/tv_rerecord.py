"""W6 : the technical-validation campaign's "SD file missing or unusable" button.

The same behaviour as Main's button (:func:`eeg.morning_after.report_sd_file_unusable`), built on the SAME
shared component, :mod:`eeg.pair_rerecord` (attempt ledger, analysis-start guard, ``request_rerecord``) with
``scope="technical_validation"``. Only the campaign-specific seam differs: the ``supersede`` callable reopens
the technical-validation campaign at the pair (:meth:`eeg.campaign.CampaignOrchestrator.
reopen_pair_for_sd_unusable`) instead of superseding a Main pair generation.

Records live beside the campaign's attempts, ``experiment1/technical_validation/<context>/``:
``pair_attempts.json`` (every re-record and its reason) and ``analysis_started.<campaign_id>.json`` (the
immutable record written by the first statistical analysis run of that campaign). Nothing here is read
or written under Main's tree. No limit on re-records; none after the analysis has started; extraction and QC never write the guard.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from eeg import morning_after, pair_rerecord, sd_problem
from eeg.campaign import CampaignError, CampaignStateError
from eeg.contracts.canonical_json import file_sha256

SCOPE_TV = pair_rerecord.TECHNICAL_VALIDATION_SCOPE
#: pm115: the stored result of the last Scan, beside ``campaign_state.json`` (the campaign it belongs to).
SCAN_RESULT_FILENAME = "tv_sd_scan_result.json"
SCAN_RESULT_SCHEMA = "tv_sd_scan_result.v1"
TV_SOURCE = "technical_validation"
_PENDING_SD = frozenset({"ACQUISITION_COMPLETE", "AWAITING_SD"})


class TvRerecordError(RuntimeError):
    def __init__(self, message: str, *, reason_code: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.status_code = status_code


class _ReopenRefused(TvRerecordError):
    """The campaign refused the reopen and changed nothing (``CampaignStateError``)."""


def _safe(name: str, what: str) -> str:
    value = str(name or "")
    if not value or Path(value).name != value:
        raise TvRerecordError(f"The {what} is not a safe name.", reason_code="unsafe_name", status_code=422)
    return value


def context_root(data_root: str | Path, context_id: str) -> Path:
    return Path(data_root) / "experiment1" / TV_SOURCE / _safe(context_id, "campaign context")


def ledger_for(data_root: str | Path, context_id: str) -> pair_rerecord.AttemptLedger:
    return pair_rerecord.AttemptLedger(context_root(data_root, context_id) / pair_rerecord.PAIR_ATTEMPTS_FILENAME)


def guard_for(data_root: str | Path, context_id: str, campaign_id: str) -> pair_rerecord.AnalysisStartGuard:
    name = f"analysis_started.{_safe(campaign_id, 'campaign id')}.json"
    return pair_rerecord.AnalysisStartGuard(context_root(data_root, context_id) / name)


def _manifest_campaign_id(manifest: dict) -> Optional[str]:
    meta = manifest.get("operational_metadata") or {}
    snapshot = meta.get("purpose_snapshot") if isinstance(meta.get("purpose_snapshot"), dict) else {}
    value = meta.get("campaign_id") or snapshot.get("campaign_id")
    return str(value) if value else None


def _attempt_number(path: Path) -> int:
    try:
        return int(path.name.rsplit("_", 1)[1])
    except (IndexError, ValueError):
        return -1


def waiting_for_card_count(registry: Any, campaign_id: Optional[str], data_root: str | Path) -> int:
    """How many Runs of ``campaign_id`` still wait for their SD card file (read-only; writes nothing).

    The same definition ``offered_status`` uses: a slot counts when its newest attempt belongs to the campaign
    and is ``ACQUISITION_COMPLETE`` or ``AWAITING_SD``. An unreadable attempt is not counted.

    It counts only technical-validation attempts (``<data_root>/experiment1/technical_validation``); Main
    attempts are never counted. That is enough for the Start/Restart close warning only because of the
    routes, not because of this helper: Start on Main returns before the warning is reached, and Restart on
    Main is refused earlier (``main_restart_not_offered``). It is not a general guarantee for Main.
    """

    provenance = getattr(registry, "provenance", None)
    if provenance is None or not campaign_id:
        return 0
    base = Path(data_root) / "experiment1" / TV_SOURCE
    count = 0
    for slot_dir in sorted(base.glob("*/run_*")) if base.is_dir() else []:
        newest = max(slot_dir.glob("attempt_*"), key=_attempt_number, default=None)
        if newest is None:
            continue
        try:
            if _manifest_campaign_id(provenance.load(newest)) != campaign_id:
                continue
            if str(provenance.state(newest).get("status") or "").upper() in _PENDING_SD:
                count += 1
        except Exception:  # noqa: BLE001 - an unreadable attempt is simply not counted
            continue
    return count


def report_tv_sd_file_unusable(
    *,
    run_id: str,
    operator_identity: str,
    reason_code: Optional[str],
    reason_text: Optional[str],
    registry: Any,
    dropzone_dir: Path,
    matcher: Callable[[Path, Path], dict],
    orchestrator: Any,
    data_root: str | Path,
) -> dict:
    """The button for a technical-validation Run still awaiting its card."""

    provenance = getattr(registry, "provenance", None)
    if provenance is None:
        raise TvRerecordError("No research-provenance store is available.", reason_code="no_provenance_store")
    try:
        run_dir = Path(registry.find_attempt_dir(run_id))
    except Exception as exc:  # noqa: BLE001
        raise TvRerecordError(
            f"Run {run_id!r} was not found: {exc}", reason_code="run_not_found", status_code=404
        ) from exc
    parts = run_dir.parts
    if len(parts) < 4 or parts[-4] != TV_SOURCE:
        raise TvRerecordError(
            "This button is for technical-validation Runs; Main has its own button.",
            reason_code="not_a_technical_validation_run",
        )
    context_id = parts[-3]
    manifest = provenance.load(run_dir)
    campaign = orchestrator.status()
    campaign_id = _manifest_campaign_id(manifest)
    if not campaign_id or campaign_id != campaign.get("campaign_id"):
        raise TvRerecordError(
            "This Run does not belong to the current technical-validation campaign, so the button is not offered.",
            reason_code="sd_button_not_offered",
        )
    guard = guard_for(data_root, context_id, campaign_id)
    ledger = ledger_for(data_root, context_id)
    try:
        guard.assert_rerecord_allowed()
    except pair_rerecord.RerecordError as exc:
        raise TvRerecordError(str(exc), reason_code=exc.reason_code, status_code=exc.status_code) from exc
    state = provenance.state(run_dir)
    status = str(state.get("status") or "").upper()
    if morning_after.card_file_linked(status, provenance, run_dir):
        raise TvRerecordError(
            morning_after._LINKED_REFUSAL.format(run_id=run_id), reason_code="card_file_linked"
        )
    if status not in _PENDING_SD:
        raise TvRerecordError(
            f"Run {run_id} is in state {status or 'UNKNOWN'}; the button is only for a Run awaiting its card.",
            reason_code="sd_button_not_offered",
        )
    newest = max(_attempt_number(p) for p in run_dir.parent.glob("attempt_*"))
    if _attempt_number(run_dir) != newest:
        raise TvRerecordError(
            "A newer attempt of this Run exists, so the button is not offered for this one.",
            reason_code="sd_button_not_offered",
        )
    try:
        scientific = manifest["scientific_identity"]
        identity = {
            "reversal_pair_id": str(scientific["reversal_pair_id"]),
            "attempt_key": str(scientific["attempt_key"]),
        }
        slot = int(scientific["formal_run_number"])
    except (KeyError, TypeError, ValueError) as exc:  # technical-validation attempts carry no pair generation
        raise TvRerecordError(
            "The attempt's slot or pair identity is missing.", reason_code="attempt_identity_missing"
        ) from exc
    if slot in set(campaign.get("rerecord_slots") or []):
        raise TvRerecordError(
            "This Run's pair is already waiting to be recorded again.", reason_code="pair_already_queued"
        )

    def _precheck() -> None:
        # The campaign's own reopen refusals (ended, running, pair in flight or queued ...), asked BEFORE
        # anything is written: a refused press leaves no evidence file, ledger row or state change.
        try:
            orchestrator.check_reopen_pair_for_sd_unusable(slot)
        except CampaignError as exc:
            raise TvRerecordError(str(exc), reason_code=exc.reason_code or "campaign_not_reopenable") from exc

    _precheck()

    match = matcher(run_dir, Path(dropzone_dir))
    refusal = link_refusal(match)  # pm115: the same rule the Scan links by and the stored offer uses
    if refusal is not None:
        raise TvRerecordError(refusal[1], reason_code=refusal[0])
    # B2: an absent reason is filled by the system from the same diagnosis the page shows (never from the client).
    auto_filled = False
    code_in = str(reason_code or "").strip()
    text_in = str(reason_text or "").strip()
    if not code_in or not text_in:
        problem = sd_problem.compute_problem(match, Path(dropzone_dir))
        if not code_in:
            if problem is None:
                raise TvRerecordError(
                    "The system could not tell what is wrong with the card file. Please choose a reason.",
                    reason_code="reason_required",
                    status_code=422,
                )
            code_in, text_in = problem["reason_code"], f"{problem['label']}. {problem['evidence']}".strip()
            auto_filled = True
        else:  # a code was sent without text: the text is the code's plain label (plus the evidence if it is the diagnosed one)
            label = pair_rerecord.REASON_LABELS.get(code_in, code_in)
            same = problem is not None and problem["reason_code"] == code_in
            text_in = f"{label}. {problem['evidence']}".strip() if same else label
            auto_filled = True
    reason_code, reason_text = code_in, text_in
    listing = []
    if Path(dropzone_dir).is_dir():
        for path in sorted(Path(dropzone_dir).iterdir()):
            if path.is_file():
                listing.append({"filename": path.name, "size_bytes": path.stat().st_size, "sha256": file_sha256(path)})
    observed = {
        "dropzone_files": listing,
        "import_outcome": match.get("outcome"),
        "import_reason_code": match.get("reason_code"),
        "import_reason": match.get("reason"),
        "campaign_id": campaign_id,
    }
    backfill_ledger(data_root, context_id, campaign_id)  # a crash between reopen and ledger write is healed first
    pair_key = f"{campaign_id}/{identity['reversal_pair_id']}"
    # TV has no pair generations: the generation of this failure is the count of earlier re-records + 1.
    generation = ledger.count(SCOPE_TV, pair_key) + 1
    was_complete = str(campaign.get("state")) == "complete"
    in_sitting = True  # a successful reopen always leaves the campaign paused for an immediate Re-arm

    def _supersede(ref: str, digest: str) -> dict:
        try:
            return orchestrator.reopen_pair_for_sd_unusable(slot, evidence_ref=ref, evidence_digest=digest)
        except CampaignStateError as exc:  # refused before any change, or rolled back: nothing cites the file
            raise _ReopenRefused(str(exc), reason_code=exc.reason_code or "campaign_not_reopenable") from exc
        except CampaignError as exc:
            raise TvRerecordError(str(exc), reason_code=exc.reason_code or "campaign_not_reopenable") from exc

    try:
        result = pair_rerecord.request_rerecord(
            scope=SCOPE_TV,
            ledger=ledger,
            guard=guard,
            evidence_dir=context_root(data_root, context_id) / "sd_rerecord_evidence",
            supersede=_supersede,
            pair_id=pair_key,
            generation=generation,
            attempt_key=identity["attempt_key"],
            run_id=run_id,
            reason_code=reason_code,
            reason_text=reason_text,
            operator=operator_identity,
            in_sitting=in_sitting,
            observed=observed,
            auto_filled=auto_filled,
            precheck=_precheck,  # asked again right before the write (the state may have moved)
            # reopen_pair_for_sd_unusable raises CampaignStateError only before it changes anything or after
            # rolling back, so a refusal there means nothing cites the evidence file this press just wrote.
            supersede_refusals=(_ReopenRefused,),
        )
    except pair_rerecord.RerecordError as exc:
        raise TvRerecordError(str(exc), reason_code=exc.reason_code, status_code=exc.status_code) from exc
    _forget_scan_entries(data_root, campaign_id, identity["reversal_pair_id"])  # an accepted re-record clears it
    result["pair_attempts"] = ledger.attempts(SCOPE_TV, pair_key)
    result["message"] = (
        "Both Runs of the pair will be recorded again "
        + ("after you Resume" if was_complete else "next, after you run the pre-run checks and press Resume")
        + ". You will need to run the pre-run checks again, repeat the contact check (about 6 minutes) and confirm the headset "
        "placement again before they can be recorded."
    )
    return result


def _lost_rows(data_root: str | Path, context_id: str, campaign_id: str) -> list[dict]:
    """Ledger rows of re-records whose reopen committed (``campaign_state.json`` ``pair_rerecords``) but whose
    ledger row is missing (a crash between the two writes), rebuilt from the content-addressed evidence file
    (digest checked). Read-only."""

    state_path = Path(data_root) / "campaign_state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if state.get("campaign_id") != campaign_id:
        return []
    known = {r.get("evidence_digest") for r in ledger_for(data_root, context_id).all_rows(SCOPE_TV)}
    rows = []
    for record in state.get("pair_rerecords") or []:
        digest = record.get("evidence_digest")
        if not digest or digest in known:
            continue
        path = context_root(data_root, context_id) / "sd_rerecord_evidence" / Path(str(record.get("evidence_ref"))).name
        try:
            body = path.read_bytes()
        except OSError:
            continue
        if f"sha256:{hashlib.sha256(body).hexdigest()}" != digest:
            continue
        try:
            ev = json.loads(body.decode("utf-8"))
            rows.append(
                {
                    "scope": SCOPE_TV, "pair_id": ev["pair_id"], "generation": int(ev["generation"]),
                    "attempt_key": ev["attempt_key"], "run_id": ev["run_id"], "reason_code": ev["reason_code"],
                    "reason_text": ev["reason_text"], "operator": ev["operator"],
                    # "recovered": rebuilt after a crash, so the real redo label is unknown (shown as is).
                    "redo_when": "recovered", "evidence_ref": record["evidence_ref"], "evidence_digest": digest,
                    "recorded_at": ev["recorded_at"],
                }
            )
        except (ValueError, KeyError, TypeError):
            continue
    return rows


def backfill_ledger(data_root: str | Path, context_id: str, campaign_id: str) -> int:
    """Write the lost ledger rows (see :func:`_lost_rows`). Idempotent; returns the number written. Called by
    status reads and presses only -- never by a report."""

    ledger = ledger_for(data_root, context_id)
    rows = _lost_rows(data_root, context_id, campaign_id)
    for row in rows:
        ledger.record_attempt(row)
    return len(rows)


def collect_pair_attempts(data_root: str | Path, context_id: str, campaign_id: str) -> list[dict]:
    """Every re-record of the campaign for the report, declared tests included with their fixed text. Read-only."""

    # Read-only: a report never writes the ledger. A row lost to a crash still shows (rebuilt in memory).
    rows = []
    for row in ledger_for(data_root, context_id).all_rows(SCOPE_TV) + _lost_rows(data_root, context_id, campaign_id):
        if str(row.get("pair_id", "")).startswith(f"{campaign_id}/"):
            rows.append({**row, "reason_class": row.get("reason_code"), "source": "ledger"})
    return rows


def report_pair_attempts(data_root: str | Path, report_summary: dict) -> list[dict]:
    """The TV rows for a report whose summary carries the pipeline-test mode record; else none."""

    mode = report_summary.get("pipeline_test_mode") or {}
    if mode.get("source") != TV_SOURCE or not mode.get("campaign_id") or not mode.get("campaign_context"):
        return []
    return collect_pair_attempts(data_root, str(mode["campaign_context"]), str(mode["campaign_id"]))


def link_refusal(match: Optional[dict]) -> Optional[tuple[str, str]]:
    """pm115: ``(reason_code, message)`` when the card file links by the Scan's rule, else ``None``.

    The ONE rule for the offer and the acceptance: ``match`` comes from the technical-validation matcher
    (:func:`eeg.routes_morning_after.match_run_for_tv_link`), which accepts exactly what the Scan links
    (:func:`eeg.protocols.sd_run_match.card_file_links`). A file that links is never offered, and a press for
    it is refused."""

    if not match or match.get("outcome") != "matched":
        return None
    loss = (match.get("evidence") or {}).get("sd_marker_loss") or {}
    lost = int(loss.get("lost_condition_onset_count") or 0)
    if lost:
        total = loss.get("expected_condition_onset_count")
        cap = int(loss.get("max_lost_condition_onsets") or 3)
        return (
            "file_links_within_tolerance",
            "The card file for this Run links within the allowed marker-loss tolerance "
            f"({lost} of {total} onsets lost, at most {cap}): link it from Data Management instead "
            "(press Scan SD dropzone).",
        )
    return (
        "file_now_imports",
        "The card file for this Run can be imported now. Import it from the data page instead.",
    )


def scan_result_path(data_root: str | Path) -> Path:
    return Path(data_root) / SCAN_RESULT_FILENAME


def dropzone_listing(dropzone_dir: Optional[str | Path]) -> list[dict]:
    """Names, sizes and mtimes of the drop zone's top-level files (cheap; no file is opened)."""

    if dropzone_dir is None or not Path(dropzone_dir).is_dir():
        return []
    out = []
    try:
        for path in sorted(Path(dropzone_dir).iterdir()):
            if path.is_file():
                stat = path.stat()
                out.append({"filename": path.name, "size_bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns})
    except OSError:
        return [{"filename": "<unreadable>", "size_bytes": -1, "mtime_ns": -1}]
    return out


def _load_scan_result(data_root: str | Path) -> Optional[dict]:
    try:
        doc = json.loads(scan_result_path(data_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and doc.get("schema") == SCAN_RESULT_SCHEMA else None


def _write_scan_result(data_root: str | Path, doc: dict) -> None:
    from eeg.acquisition.io import atomic_write_json

    atomic_write_json(scan_result_path(data_root), doc)


def _forget_scan_entries(data_root: str | Path, campaign_id: str, reversal_pair_id: str) -> None:
    """Drop the stored entries of one pair (an accepted re-record). Writes only when something changes."""

    doc = _load_scan_result(data_root)
    if doc is None or doc.get("campaign_id") != campaign_id:
        return
    entries = doc.get("entries") or []
    kept = [e for e in entries if str(e.get("reversal_pair_id")) != str(reversal_pair_id)]
    if len(kept) != len(entries):
        _write_scan_result(data_root, {**doc, "entries": kept})


def _pending_attempts(provenance: Any, campaign_id: str, data_root: str | Path):
    """``(context_id, slot_dir, newest, manifest, pending)`` for the newest attempt of every slot of the
    campaign (read-only). ``pending``: ``ACQUISITION_COMPLETE`` / ``AWAITING_SD``; ``slot`` is in the manifest."""

    base = Path(data_root) / "experiment1" / TV_SOURCE
    for slot_dir in sorted(base.glob("*/run_*")) if base.is_dir() else []:
        newest = max(slot_dir.glob("attempt_*"), key=_attempt_number, default=None)
        if newest is None:
            continue
        try:
            manifest = provenance.load(newest)
            if _manifest_campaign_id(manifest) != campaign_id:
                continue
            pending = str(provenance.state(newest).get("status") or "").upper() in _PENDING_SD
            int(manifest["scientific_identity"]["formal_run_number"])
        except Exception:  # noqa: BLE001 - an unreadable attempt is simply not offered
            continue
        yield slot_dir.parent.name, slot_dir, newest, manifest, pending


def _set_aside(data_root: str | Path, campaign_id: str) -> set[tuple[str, str]]:
    """pm116: the attempts the export selection sets aside (one source, ``select_final_attempts``)."""

    from eeg.extraction.library import campaign_attempt_selection

    try:
        marks = campaign_attempt_selection(data_root, campaign_id)
    except Exception:  # noqa: BLE001 - no selection can be read: nothing is proven set aside
        return set()
    return {key for key, mark in marks.items() if mark.get("selection") == "set_aside"}


def record_scan_result(
    *,
    registry: Any,
    orchestrator: Any,
    data_root: str | Path,
    dropzone_dir: Path,
    matcher: Callable[[Path, Path], dict],
    now: Optional[Callable[[], datetime]] = None,
) -> dict:
    """pm115: run by the Scan (``POST /api/data/sd_dropzone/scan``) after it has scanned and linked: store, for
    every technical-validation attempt of the current campaign the Scan could not link, what is wrong with its
    card file. The page reads only this (:func:`offered_status`); it never checks a file itself.

    One shared rule: an attempt whose file links (:func:`link_refusal`) is not stored. A set-aside attempt
    (pm116) and a linked one are not stored. The whole result is replaced, atomically.
    """

    provenance = getattr(registry, "provenance", None)
    campaign_id = orchestrator.status().get("campaign_id")
    dropzone = Path(dropzone_dir)
    entries: list[dict] = []
    if provenance is not None and campaign_id:
        aside = _set_aside(data_root, campaign_id)
        for context_id, slot_dir, newest, manifest, pending in _pending_attempts(provenance, campaign_id, data_root):
            if not pending or morning_after.card_file_linked("", provenance, newest):
                continue
            if (slot_dir.name, newest.name) in aside:
                continue
            try:  # the diagnosis is a convenience: a failure stores the attempt with an unknown problem
                match = matcher(newest, dropzone)
            except Exception:  # noqa: BLE001
                match = None
            if link_refusal(match) is not None:
                continue
            try:
                problem = sd_problem.compute_problem(match, dropzone) if match is not None else None
            except Exception:  # noqa: BLE001
                problem = None
            ident = manifest["scientific_identity"]
            entries.append({
                "run_id": slot_dir.name,
                "run_number": int(ident["formal_run_number"]),
                "attempt_key": ident.get("attempt_key"),
                "attempt_id": newest.name,
                "reversal_pair_id": ident.get("reversal_pair_id"),
                "context_id": context_id,
                "problem": problem,
                "match_outcome": (match or {}).get("outcome"),
                "match_reason_code": (match or {}).get("reason_code"),
            })
    doc = {
        "schema": SCAN_RESULT_SCHEMA,
        "campaign_id": campaign_id,
        "scanned_at": (now or (lambda: datetime.now(timezone.utc)))().isoformat(timespec="seconds"),
        "dropzone_listing": dropzone_listing(dropzone),
        "entries": sorted(entries, key=lambda e: e["run_number"]),
    }
    _write_scan_result(data_root, doc)
    return doc


def offered_status(
    *,
    registry: Any,
    orchestrator: Any,
    data_root: str | Path,
    dropzone_dir: Optional[Path] = None,
) -> dict:
    """What the data page shows: the current campaign's attempts for which the button is offered, the guard,
    and every earlier re-record with its reason.

    pm115: the offer comes ONLY from the stored result of the last Scan (:func:`record_scan_result`). No
    matcher runs and no card file is read here; ``dropzone_dir`` is only listed (names, sizes, mtimes) to say
    whether the drop zone changed since that Scan (``scan.stale``). Before any Scan of this campaign
    ``scan`` is ``None`` and nothing is offered.

    A stored attempt is offered only while it is still the newest attempt of its slot, still awaiting its
    card, not linked and not queued, and when a press would be accepted: the campaign's own reopen refusals
    (:meth:`eeg.campaign.CampaignOrchestrator.check_reopen_pair_for_sd_unusable`) are asked per Run, so an
    ended campaign offers nothing. ``offer_closed`` says why when the campaign itself refuses every press.
    Writes nothing to the drop zone or the campaign; the one write is :func:`backfill_ledger`'s crash heal.
    """

    provenance = getattr(registry, "provenance", None)
    campaign = orchestrator.status()
    campaign_id = campaign.get("campaign_id")
    queued = set(campaign.get("rerecord_slots") or [])
    offered: list[dict] = []
    attempts: list[dict] = []
    started = False
    contexts: set[str] = set()
    check = getattr(orchestrator, "check_reopen_pair_for_sd_unusable", None)

    def _refusal(slot: Optional[int]) -> Optional[dict]:
        if not callable(check):  # an orchestrator without the check: only the state rule can be applied
            if str(campaign.get("state")) in ("paused", "complete") and not campaign.get("running"):
                return None
            return {"reason_code": "campaign_not_reopenable", "message": f"The campaign is {campaign.get('state')}."}
        try:
            check(slot)
        except CampaignError as exc:
            return {"reason_code": exc.reason_code or "campaign_not_reopenable", "message": str(exc)}
        return None

    stored = _load_scan_result(data_root) if campaign_id else None
    if stored is not None and stored.get("campaign_id") != campaign_id:
        stored = None  # another campaign's Scan: not this campaign's truth
    scan = None
    by_key: dict = {}
    if stored is not None:
        by_key = {str(e.get("attempt_key")): e for e in stored.get("entries") or [] if e.get("attempt_key")}
        scan = {
            "scanned_at": stored.get("scanned_at"),
            "stale": (dropzone_listing(dropzone_dir) != (stored.get("dropzone_listing") or []))
            if dropzone_dir is not None else None,
        }
    offer_closed = _refusal(None) if campaign_id else None
    if provenance is not None and campaign_id:
        for context_id, slot_dir, newest, manifest, pending in _pending_attempts(provenance, campaign_id, data_root):
            contexts.add(context_id)
            ident = manifest["scientific_identity"]
            entry = by_key.get(str(ident.get("attempt_key")))
            if entry is None or not pending:
                continue
            slot = int(ident["formal_run_number"])
            if slot in queued or offer_closed is not None or _refusal(slot) is not None:
                continue
            if morning_after.card_file_linked("", provenance, newest):
                continue
            offered.append({
                "run_id": slot_dir.name, "run_number": slot,
                "attempt_key": ident["attempt_key"], "attempt_id": newest.name,
                "problem": entry.get("problem"),
            })
        for context_id in sorted(contexts):
            backfill_ledger(data_root, context_id, campaign_id)
            attempts += ledger_for(data_root, context_id).all_rows(SCOPE_TV)
            started = started or guard_for(data_root, context_id, campaign_id).started()
    return {
        "campaign_id": campaign_id,
        "campaign_state": campaign.get("state"),
        "analysis_started": started,
        "offered": [] if started else sorted(offered, key=lambda r: r["run_number"]),
        "offer_closed": offer_closed,
        "pending_rerecord_slots": sorted(queued),
        "pair_attempts": attempts,
        "reason_codes": sorted(pair_rerecord.allowed_reason_codes(SCOPE_TV)),
        "scan": scan,
    }


def analysis_gate(data_root: str | Path, dataset_manifest: dict) -> Optional[pair_rerecord.AnalysisStartGuard]:
    """for a technical-validation pipeline-test dataset: refuse unless all N slots are ready (N is the
    planned Run count the dataset manifest records, ``run_count``) and no pair is waiting to be re-recorded; return the guard to mark at the first statistical analysis run.

    Returns ``None`` for a dataset that is not a technical-validation campaign's.
    """

    from eeg.extraction.dataset import TV_DATASET_SOURCE_TYPE

    if dataset_manifest.get("source_type") != TV_DATASET_SOURCE_TYPE:
        return None
    from eeg.analysis.contracts import AnalysisError
    from eeg.analysis import technical_validation_pipeline as tvp

    context_id = str(dataset_manifest["campaign_context"])
    campaign_id = (dataset_manifest.get("pipeline_test_mode") or {}).get("campaign_id")
    if not campaign_id:
        return None
    from eeg.run_count import run_count_of

    guard = guard_for(data_root, context_id, str(campaign_id))
    try:
        planned = run_count_of(dataset_manifest)
        assessment = tvp.assess_technical_validation_campaign(
            data_root, context_id, campaign_id=str(campaign_id), slot_count=planned
        )
        guard.assert_may_start(accepted_count=len(assessment["accepted_by_slot"]), required=planned)
        state_path = Path(data_root) / "campaign_state.json"
        if state_path.is_file():
            campaign_state = json.loads(state_path.read_text(encoding="utf-8"))
            if campaign_state.get("campaign_id") == campaign_id and campaign_state.get("rerecord_slots"):
                raise pair_rerecord.RerecordError(
                    "A pair is waiting to be recorded again; the analysis starts only when every Run is ready.",
                    reason_code="pair_rerecord_pending",
                )
    except pair_rerecord.RerecordError as exc:
        raise AnalysisError(exc.reason_code, str(exc)) from exc
    except tvp.TechnicalValidationCampaignRefused as exc:
        raise AnalysisError("not_all_runs_accepted", str(exc)) from exc
    except ValueError as exc:
        raise AnalysisError("not_all_runs_accepted", str(exc)) from exc
    return guard


__all__ = ["SCOPE_TV", "TvRerecordError", "analysis_gate", "backfill_ledger", "collect_pair_attempts", "report_pair_attempts", "context_root", "link_refusal", "offered_status", "guard_for", "ledger_for", "record_scan_result", "report_tv_sd_file_unusable", "scan_result_path"]
