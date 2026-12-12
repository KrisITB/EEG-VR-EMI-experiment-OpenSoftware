"""(backend half) HTTP surface for the morning-after card import.

Thin wiring over :mod:`eeg.morning_after` (the stage contract). All sequencing
and decisions live there; this module only builds the real collaborators
(drop-zone matcher, SD attacher, operational-QC publisher, Main acceptance
authority) from ``state`` and maps named errors to HTTP statuses.

* ``GET /api/morning-after/status``
* ``GET /api/morning-after/contact-values`` (read only)
* ``POST /api/morning-after/import-and-check``
* ``POST /api/morning-after/sd-file-unusable`` (re-record the pair; no limit)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

import eeg.acquisition  # noqa: F401  (import-order guard; see routes_pair_state)
from eeg.acquisition.main_collection import ACTIVE_STATES as MAIN_COLLECTION_ACTIVE_STATES
from eeg.acquisition.main_collection import PAUSED_STATES as MAIN_COLLECTION_PAUSED_STATES
from eeg.contracts.canonical_json import run_trusting_unchanged_files
from eeg import contact_table, morning_after, pair_recovery, pair_rerecord
from eeg.operational_qc.automation import auto_publish_finalized_run_outputs
from eeg.operational_qc.main_run import MainRunProgression
from eeg.protocols import SDDropzoneService
from eeg.protocols.sd_campaign_closure import CampaignClosedError
from eeg.protocols.sd_dropzone_export import match_dropzone_to_run
from eeg.protocols import sd_session_record
from eeg.protocols.sd_session_record import SDSessionRecordError

logger = logging.getLogger("eeg-vr-emi")


class MorningAfterImportPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operator_identity: str = Field(min_length=1, max_length=200)
    #: One Run (``run_001`` ...). Omitted: every Main Run still awaiting its card, in Run order.
    run_id: Optional[str] = Field(default=None, min_length=1, max_length=200)


class SdFileUnusablePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operator_identity: str = Field(min_length=1, max_length=200)
    run_id: str = Field(min_length=1, max_length=200)
    # Optional, as for technical validation: when absent the system fills them from the import's own answer.
    reason_code: Optional[str] = Field(default=None, max_length=64)
    reason: Optional[str] = Field(default=None, max_length=2000)


def match_run_to_dropzone(run_dir: Path, dropzone_dir: Path, *, accept_d103_loss: bool = False) -> dict:
    """The drop-zone matcher both Main's and the technical-validation SD button use (one implementation).

    Main's morning-after import calls it as is (complete card files only, unchanged). Technical validation
    uses :func:`match_run_for_tv_link`, the same matcher with the Scan's own D-103 (1) linking rule."""

    try:
        return match_dropzone_to_run(
            run_dir=run_dir, dropzone_dir=dropzone_dir, export=False, accept_d103_loss=accept_d103_loss
        )
    except SDSessionRecordError as exc:
        return {"outcome": "refused", "reason_code": exc.code, "reason": str(exc)}
    except FileNotFoundError as exc:
        # The Run's own durable session evidence is missing: nothing can be
        # matched, so nothing is imported.
        return {
            "outcome": "refused",
            "reason_code": "run_session_evidence_missing",
            "reason": f"The Run's recorded session evidence is missing ({exc.filename or exc}).",
        }


def match_run_for_tv_link(run_dir: Path, dropzone_dir: Path) -> dict:
    """pm115: the technical-validation matcher -- the Scan's linking rule
    (:func:`eeg.protocols.sd_run_match.card_file_links`), used by the Scan's stored re-record offer and by the
    acceptance of "Record this pair again", so a file the Scan links is never offered and never accepted."""

    return match_run_to_dropzone(run_dir, dropzone_dir, accept_d103_loss=True)


def attach_through_dropzone(dropzone, *, filename: str, run_id: str, operator_identity: str) -> dict:
    """The morning-after attacher: one identified drop-zone file into one Main Run.

    The file was already identified by board filename + marker sequence; a complete signature attaches
    without the incomplete-signature confirmation. A closed campaign (``CampaignClosedError``, a
    ``ValueError``) is caught FIRST and reported with its reason code (review S5), so it is not
    turned into a generic, retry-shaped import error.
    """

    try:
        return dropzone.attach_identified_candidate(
            filename=filename,
            run_id=run_id,
            operator_identity=operator_identity,
            confirmation=False,
        )
    except CampaignClosedError as exc:
        return morning_after.campaign_closed_attach_status(exc)
    except (FileNotFoundError, ValueError, RuntimeError, OSError) as exc:
        return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}


_SD_FAULT_CACHE: dict = {}
_SD_FAULT_TTL_S = 60.0


def _dropzone_signature(dropzone_dir: Path) -> tuple:
    """Cheap fingerprint of the drop zone (names, sizes, mtimes only; no file is read)."""

    try:
        return tuple(
            sorted(
                (entry.name, entry.stat().st_size, entry.stat().st_mtime_ns)
                for entry in Path(dropzone_dir).iterdir()
                if entry.is_file()
            )
        )
    except OSError:
        return ("unreadable",)


def sd_card_name_check(run_dir: Path, dropzone_dir: Path) -> dict:
    """G9 / ruling Q13: the status poll's card check, by name and size only. No card file is opened.

    ``name_found`` is True when a drop-zone file carries the board-reported name (case-insensitive) and is not
    empty. It says "name found", never "verified": only the press (``match_run_to_dropzone``) decodes the file,
    checks its markers and whether it is full.
    """

    view = {"expected_filename": None, "name_found": False, "size_bytes": None, "reason_code": None}
    try:
        record = sd_session_record.build_sd_session_record(Path(run_dir))
    except (FileNotFoundError, SDSessionRecordError, OSError, ValueError):
        view["reason_code"] = "run_session_evidence_unreadable"
        return view
    # G8: when the Run's card file was recorded, from the Run's own record (shown beside the expected name).
    for key, source in (("record_start_time", "host_start_time"), ("record_stop_time", "host_stop_time")):
        if record.get(source):
            view[key] = record[source]
    expected = record.get("board_reported_filename")
    if not expected:
        view["reason_code"] = "no_board_reported_filename"
        return view
    view["expected_filename"] = str(expected)
    try:
        entries = [entry for entry in Path(dropzone_dir).iterdir() if entry.is_file()]
    except OSError:
        entries = []
    for entry in entries:
        if entry.name.casefold() == str(expected).casefold():
            size = entry.stat().st_size
            view.update(size_bytes=size, name_found=size > 0, reason_code=None if size > 0 else "card_file_empty")
            return view
    view["reason_code"] = "card_file_name_not_found"
    return view


def _cached_sd_name_check(run_id: str, run_dir: Path, dropzone_dir: Path, *, clock=None) -> dict:
    """One name check per Run per drop-zone change (keyed on the attempt directory and the drop zone's
    name/size/mtime listing; a 60 s ceiling covers anything else). The press never uses the cache."""

    import time as _time

    now = (clock or _time.monotonic)()
    key = (run_id, str(run_dir), _dropzone_signature(dropzone_dir))
    hit = _SD_FAULT_CACHE.get(key)
    if hit is not None and now - hit[0] < _SD_FAULT_TTL_S:
        return hit[1]
    view = sd_card_name_check(run_dir, dropzone_dir)
    if len(_SD_FAULT_CACHE) > 256:
        _SD_FAULT_CACHE.clear()
    _SD_FAULT_CACHE[key] = (now, view)
    return view


def _cached_sd_fault(run_id: str, run_dir: Path, dropzone_dir: Path, *, clock=None) -> bool:
    """B / G9: True when the Run's card file is missing from the drop zone by name (or empty). Name and size
    only (ruling Q13): a status poll never decodes a card file. Fails open as before: a file present by name
    but undecodable is offered the re-record only after the press reports it."""

    return not _cached_sd_name_check(run_id, run_dir, dropzone_dir, clock=clock)["name_found"]


def register_morning_after_routes(app, state, bfm, ws_mgr) -> None:
    lock = asyncio.Lock()

    def _dropzone() -> SDDropzoneService:
        return SDDropzoneService(data_dir=state.protocols.base_dir)

    def _progression() -> MainRunProgression:
        return MainRunProgression(
            attempt_registry=state.attempt_registry,
            frozen_allocation=state.frozen_allocation,
            study_state=state.experiment1_study_state,
            boundary_base_dir=state.protocols.base_dir,
        )

    _matcher = match_run_to_dropzone

    def _attacher(*, filename: str, run_id: str, operator_identity: str) -> dict:
        return attach_through_dropzone(
            _dropzone(), filename=filename, run_id=run_id, operator_identity=operator_identity
        )

    def _qc_publisher(attach_status: dict) -> dict:
        return auto_publish_finalized_run_outputs(
            attach_status,
            data_root=state.attempt_registry.data_root,
            attempt_registry=state.attempt_registry,
        )

    def _pair_recovery() -> dict:
        try:
            return pair_recovery.main_pair_recovery_state(
                state.protocols.base_dir, state.attempt_registry
            )
        except Exception as exc:  # noqa: BLE001 - informational; never breaks the response
            return {"phase": "unreadable", "reason": f"{type(exc).__name__}: {exc}"}

    def _collection_busy() -> bool:
        if state.protocol_conductor.is_running():
            return True
        controller = getattr(state, "main_collection_controller", None)
        if controller is None:
            return False
        task = getattr(controller, "_task", None)
        if task is not None and not task.done():
            return True
        try:
            return str(controller.status().get("state")) in MAIN_COLLECTION_ACTIVE_STATES
        except Exception:  # noqa: BLE001 - unreadable controller state fails closed
            return True

    progress_state: dict = {"current": None}
    loop_holder: dict = {"loop": None}

    def _progress_for(run_id: str, batch_index: Optional[int], batch_total: Optional[int]):
        """``(report, end)`` for one Run of a press. ``end()`` (always called) closes the reporter; a
        progress still active then (the import raised or was cancelled) is published once more as failed."""

        started_at = datetime.now(timezone.utc).isoformat()
        guard = threading.Lock()  # a cancelled press may leave its import thread still reporting
        mine: dict = {"view": None, "closed": False}

        def publish(step: str, **extra) -> None:
            # E1: per-Run step, kept for the status (a reload sees it) and broadcast to the open pages.
            now = datetime.now(timezone.utc).isoformat()
            view = {
                "run_id": run_id,
                "step": step,
                "step_index": morning_after.IMPORT_STEPS.index(step) if step in morning_after.IMPORT_STEPS else None,
                "step_count": len(morning_after.IMPORT_STEPS),
                "started_at": started_at,
                "step_started_at": now,
                "batch_index": batch_index,
                "batch_total": batch_total,
                "active": step != "done",
                **extra,
            }
            mine["view"] = progress_state["current"] = view
            loop = loop_holder["loop"]
            if loop is not None and not loop.is_closed():
                asyncio.run_coroutine_threadsafe(
                    ws_mgr.broadcast(json.dumps({"type": "morning_after_progress", "progress": view})), loop
                )

        def report(step: str) -> None:
            with guard:
                if not mine["closed"]:
                    publish(step)

        def end() -> None:
            with guard:
                mine["closed"] = True
                last = mine["view"]
                if last is not None and last["active"]:
                    publish("failed", active=False, failed=True, failed_step=last["step"])

        return report, end

    def _import_one(run_id: str, operator_identity: str, progress) -> dict:
        dropzone_dir = _dropzone().dropzone_dir
        # Item B2: every import is on record in the server log (the result line is
        # eeg.morning_after.record_acceptance_outcome's).
        logger.info(
            "Card import started: %s from drop-zone folder %s (operator %s)",
            run_id, Path(dropzone_dir).resolve(), operator_identity,
        )
        return morning_after.import_and_check_card(
            progress=progress,
            run_id=run_id,
            operator_identity=operator_identity,
            registry=state.attempt_registry,
            progression=_progression(),
            base_dir=state.protocols.base_dir,
            dropzone_dir=dropzone_dir,
            matcher=_matcher,
            attacher=_attacher,
            qc_publisher=_qc_publisher,
            pair_recovery_provider=_pair_recovery,
            set_aside_phase=_set_aside_phase,
        )

    async def _run_import(
        run_id: str, operator_identity: str, batch_index: Optional[int] = None, batch_total: Optional[int] = None
    ) -> dict:
        report, end = _progress_for(run_id, batch_index, batch_total)
        try:
            return await run_in_threadpool(_import_one, run_id, operator_identity, report)
        finally:  # also on cancellation: no await here
            end()

    def _main_root() -> Path:
        return Path(state.attempt_registry.provenance.root) / "main"

    def _ledger() -> pair_rerecord.AttemptLedger:
        return pair_rerecord.AttemptLedger(_main_root() / pair_rerecord.PAIR_ATTEMPTS_FILENAME)

    def _guard() -> pair_rerecord.AnalysisStartGuard:
        return pair_rerecord.AnalysisStartGuard(_main_root() / pair_rerecord.ANALYSIS_STARTED_FILENAME)

    def _controller_state() -> Optional[str]:
        controller = getattr(state, "main_collection_controller", None)
        if controller is None:
            return None
        try:
            return str(controller.status().get("state"))
        except Exception:  # noqa: BLE001 - unreadable controller state fails closed (treated as running)
            return "unreadable"

    def _set_aside_phase() -> str:
        """eeg-review F1: what happens next to a set-aside pair, from the same state the Campaign page's
        Start uses (``routes_campaign.main_rerecord_offer`` / ``main_rerecord_start_refusal``): analysis
        started, collection ended, paused (Resume records it next), or waiting for cards after the last
        planned Run (Start offers "Record the pair again"). Anything else makes no promise."""

        from eeg.acquisition.main_collection import ENDED_STATE
        from eeg.routes_campaign import MAIN_DEFERRED_STATE

        try:
            if _guard().started():
                return "analysis_started"
        except Exception:  # noqa: BLE001 - unreadable: no promise is made
            return "other"
        controller_state = _controller_state()
        if controller_state == ENDED_STATE:
            return "ended"
        if controller_state in MAIN_COLLECTION_PAUSED_STATES:
            return "paused"
        if controller_state == MAIN_DEFERRED_STATE:
            return "deferred"
        return "other"

    def _in_sitting() -> bool:
        """A sitting is open: the Full Auto controller is paused (between Runs). A running controller is
        refused before this is asked; a finished or idle one means the next sitting."""

        return _controller_state() in MAIN_COLLECTION_PAUSED_STATES

    def _status() -> dict:
        try:  # heal a re-record whose ledger row was lost to a crash (rows are rebuilt from the finality record)
            pair_rerecord.backfill_ledger(_ledger(), _main_root(), morning_after.SCOPE_MAIN)
        except Exception:  # noqa: BLE001 - a state read must never break the page
            pass
        dropzone = _dropzone().dropzone_dir

        def _sd_fault(run_id: str) -> bool:
            # B: the re-record is offered only for a Run whose card file is rejected or missing (it does
            # not import); the same matcher the press re-checks with. A Run whose manifest already holds an
            # ``sd`` file is linked: never offered (the press refuses it too).
            run_dir = state.attempt_registry.find_attempt_dir(run_id)
            if morning_after.card_file_linked("", getattr(state.attempt_registry, "provenance", None), run_dir):
                return False
            return _cached_sd_fault(run_id, run_dir, dropzone)

        snapshot = morning_after.campaign_run_states(
            state.attempt_registry,
            boundary_base_dir=state.protocols.base_dir,
            attempt_ledger=_ledger(),
            analysis_guard=_guard(),
            sd_fault_for=_sd_fault,
        )
        # G8 / G9: the expected card file per waiting Run, by name and size only ("name found").
        for item in snapshot["runs"]:
            if item["state"] != "acquired":
                continue
            try:
                run_dir = state.attempt_registry.find_attempt_dir(item["run_id"])
                item["card_file"] = _cached_sd_name_check(item["run_id"], run_dir, dropzone)
            except Exception:  # noqa: BLE001 - a state read must never break the page
                item["card_file"] = None
        files = (
            [
                {"filename": path.name, "size_bytes": path.stat().st_size}
                for path in sorted(dropzone.iterdir())
                if path.is_file()
            ]
            if dropzone.is_dir()
            else []
        )
        # Q11: one filter (``morning_after.import_prompted``): a Run whose own post-scan failed stays listed
        # but is not prompted for import.
        snapshot["awaiting_card_run_ids"] = morning_after.awaiting_card_run_ids(snapshot["runs"])
        snapshot["awaiting_card_listed_run_ids"] = [
            item["run_id"] for item in snapshot["runs"] if item["state"] == "acquired"
        ]
        # Item B3: the FULL folder (the server's data/ is cwd-relative; in Main test mode it is the test root's).
        snapshot["drop_zone"] = {"path": str(Path(dropzone).resolve()), "files": files}
        snapshot["import_progress"] = progress_state["current"]
        snapshot["action"] = {
            "id": "import_and_check_card_data",
            "label": "Import and check card data",
            "method": "POST",
            "route": "/api/morning-after/import-and-check",
            "payload_fields": ["operator_identity", "run_id (optional)"],
        }
        snapshot["sd_unusable_action"] = {
            "id": "sd_file_unusable",
            "label": "SD file missing or unusable",
            "method": "POST",
            "route": "/api/morning-after/sd-file-unusable",
            "payload_fields": ["operator_identity", "run_id", "reason_code", "reason"],
            "reason_codes": sorted(pair_rerecord.SD_REASON_CODES),
        }
        return snapshot

    def _error(exc: morning_after.MorningAfterError, run_id: Optional[str] = None) -> JSONResponse:
        logger.warning("Card import refused for %s: %s: %s", run_id or "every waiting Run", exc.reason_code, exc)
        return JSONResponse(
            status_code=exc.status_code,
            content={"reason_code": exc.reason_code, "error": str(exc)},
        )

    def _blocked(exc: Exception, run_id: Optional[str]) -> JSONResponse:
        """Item B4 / eeg-review F2, F3: an import that raised is never relabelled. The operator reads the
        real error in plain words (``str(exc)``; the class name only in ``detail`` and the log). When the
        Run's pair is set aside, that context (why, what is kept, the next step for the current phase) is
        added beside the error, never in its place. Every such refusal is logged with its traceback."""

        detail = f"{type(exc).__name__}: {exc}"
        context = None
        if run_id:
            try:
                context = morning_after.set_aside_pair_context(
                    state.attempt_registry, run_id, boundary_base_dir=state.protocols.base_dir,
                    phase=_set_aside_phase(),
                )
            except Exception:  # noqa: BLE001 - the refusal is still reported with its own text
                context = None
        logger.warning(
            "Card import refused for %s: morning_after_blocked: %s%s", run_id or "every waiting Run", detail,
            " (its pair is set aside)" if context else "", exc_info=exc,
        )
        content = {"reason_code": "morning_after_blocked", "error": str(exc) or type(exc).__name__, "detail": detail}
        if context:
            content["pair_set_aside"] = context
        return JSONResponse(status_code=409, content=content)

    @app.get("/api/morning-after/contact-values")
    async def morning_after_contact_values():
        """Every Main contact scan's 16 values, from the attempts' own files. Reads only; no board access."""

        try:
            return await run_in_threadpool(contact_table.build_contact_table, state.attempt_registry)
        except Exception as exc:  # noqa: BLE001 - a read that fails says so
            logger.warning("contact values could not be read", exc_info=True)
            return JSONResponse(status_code=500, content={"reason": f"{type(exc).__name__}: {exc}"})

    @app.get("/api/morning-after/status")
    async def morning_after_status():
        """Per-Run campaign state (the slot pool, 24 slots; PM pm162: the planned count is on the study-state status) plus the drop zone's current files."""

        # D-19: display only; an unchanged accepted file keeps the digest computed before.
        return await run_in_threadpool(run_trusting_unchanged_files, _status)

    @app.post("/api/morning-after/import-and-check")
    async def morning_after_import_and_check(payload: MorningAfterImportPayload):
        """Import the card, run the Run's QC, and accept when eligible.

        With ``run_id``: the single-Run result object (``eeg.morning_after.
        SCHEMA_VERSION``). Without: ``{"schema_version", "results": [...],
        "summary": {...}}`` covering every Run still awaiting its card.
        """

        loop_holder["loop"] = asyncio.get_running_loop()
        async with lock:
            if _collection_busy():
                logger.warning("Card import refused for %s: collection_in_progress", payload.run_id or "every waiting Run")
                return JSONResponse(
                    status_code=409,
                    content={
                        "reason_code": "collection_in_progress",
                        "error": "A Run is still being collected; import the card after the campaign has stopped.",
                    },
                )
            try:
                if payload.run_id:
                    result = await _run_import(payload.run_id, payload.operator_identity)
                else:
                    pending = await run_in_threadpool(
                        lambda: morning_after.runs_to_process(
                            morning_after.campaign_run_states(
                                state.attempt_registry,
                                boundary_base_dir=state.protocols.base_dir,
                            )["runs"]
                        )
                    )
                    results = []
                    for index, run_id in enumerate(pending, start=1):
                        results.append(
                            await _run_import(run_id, payload.operator_identity, index, len(pending))
                        )
                    counts: dict[str, int] = {}
                    for item in results:
                        counts[item["status"]] = counts.get(item["status"], 0) + 1
                    result = {
                        "schema_version": morning_after.SCHEMA_VERSION + ".batch",
                        "results": results,
                        "summary": {"runs_processed": len(results), "by_status": counts},
                    }
            except morning_after.MorningAfterError as exc:
                return _error(exc, payload.run_id)
            except (RuntimeError, ValueError, OSError) as exc:
                return _blocked(exc, payload.run_id)
        # F6 (pm343): re-read the attempt authority into the Main controller, so its
        # "acquired, pending SD" count drops the Runs this import attached. After the
        # route lock (the authority read takes no lock of this route); reads only, and
        # never fails the import.
        refresh = getattr(getattr(state, "main_collection_controller", None), "refresh_authority_counts", None)
        if callable(refresh):
            try:
                await refresh()
            except Exception:  # noqa: BLE001 -- the counts refresh at the next transition
                logger.exception("Main controller counts not refreshed after the card import")
        await ws_mgr.broadcast(json.dumps({"type": "morning_after", "morning_after": result}))
        return result

    @app.post("/api/morning-after/sd-file-unusable")
    async def morning_after_sd_file_unusable(payload: SdFileUnusablePayload):
        """this Run's SD file is missing or unusable -- re-record the pair (no limit)."""

        controller = getattr(state, "main_collection_controller", None)
        # G2: hold the controller's own command lock (the one Start, Continue and the automatic retry's resume
        # take) while the state is checked and the supersession commits, so a resume cannot start the loop
        # in between and reorder the pairs.
        controller_lock = getattr(controller, "command_lock", None)
        async with lock, (controller_lock if controller_lock is not None else contextlib.nullcontext()):
            if state.protocol_conductor.is_running() or _controller_state() in (
                MAIN_COLLECTION_ACTIVE_STATES | {"unreadable"}
            ):
                # The Full Auto loop is working (a Run, or the gaps between Runs: starting, accepting,
                # advancing). Superseding now could pull a generation out from under it. Pause it first.
                return JSONResponse(
                    status_code=409,
                    content={
                        "reason_code": "collection_in_progress",
                        "error": "Collection is running. Press \"Pause after this pair\", wait until it has "
                                 "paused, then press this button; the pair is then the next thing recorded "
                                 "when you continue.",
                    },
                )
            try:
                result = await run_in_threadpool(
                    lambda: morning_after.report_sd_file_unusable(
                        run_id=payload.run_id,
                        operator_identity=payload.operator_identity,
                        reason_code=payload.reason_code,
                        reason_text=payload.reason,
                        registry=state.attempt_registry,
                        dropzone_dir=_dropzone().dropzone_dir,
                        matcher=_matcher,
                        ledger=_ledger(),
                        guard=_guard(),
                        in_sitting=_in_sitting(),
                    )
                )
            except morning_after.MorningAfterError as exc:
                return _error(exc)
            except (RuntimeError, ValueError, OSError) as exc:
                return JSONResponse(
                    status_code=409,
                    content={"reason_code": "sd_rerecord_blocked", "error": str(exc)},
                )
        await ws_mgr.broadcast(json.dumps({"type": "morning_after", "morning_after": result}))
        return result


__all__ = ["MorningAfterImportPayload", "SdFileUnusablePayload", "match_run_for_tv_link", "match_run_to_dropzone", "register_morning_after_routes"]
