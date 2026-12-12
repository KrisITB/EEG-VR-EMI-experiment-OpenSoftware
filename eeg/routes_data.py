"""Data management, SD ingest, and analysis report API route registration."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import subprocess
import sys
import uuid
from pathlib import Path

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import ValidationError
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from eeg.api_models import (
    DataPathPayload,
    SDDropzoneScanPayload,
    SDDropzoneManualAttachPayload,
    SDDropzoneSessionMatchPayload,
    SDManualUploadPayload,
    Phase7A1SDFinalizePayload,
    OrdinaryRunExtractionPayload,
    ExperimentDatasetPayload,
    OrdinaryAnalysisPayload,
    OrdinaryReportPayload,
    IndependentStagePayload,
    ResearchExportPayload,
    ResearchExportLocationPayload,
)
from eeg import data_library_archive as archive_store
from eeg.live_data_root import live_data_root_for  # noqa: F401 -- kept importable from here
from eeg.data_management import DataManagementError, DataManagementService
from eeg.contracts.canonical_json import file_sha256
from eeg.contracts.path_authority import PathAuthorityError, authorize_path
from eeg.protocols.sd_dropzone_export import match_dropzone_to_run
from eeg.protocols.sd_card_full import CardFileFullError, card_file_full_response
from eeg.protocols.sd_campaign_closure import (
    CampaignClosedError,
    CampaignClosureReader,
    campaign_closed_response,
)
from eeg.protocols.sd_run_match import SDFingerprintError, SDMarkerLossError
from eeg.protocols.sd_filename_gate import SDFilenameGateError, sd_filename_gate_response
from eeg.protocols.sd_session_record import SDSessionRecordError, build_sd_session_record
from eeg.extraction import (
    ExtractionError,
    RunExtractionConfig,
    extract_ordinary_run,
    create_experiment_dataset,
)
from eeg.extraction.library import ExtractionLibraryService
from eeg.app_runtime.stream_history import serve_history_json
from eeg.dashboard_stream import STREAM_HISTORY_RECORDING_MAX_SPAN_S
from eeg.page_snapshot import recording_now
from eeg.operational_qc.automation import (
    auto_publish_finalized_run_outputs,
    auto_publish_finalized_dropzone_result,
)
from eeg.protocols import SDDropzoneService
from eeg.protocols.sd_dropzone import SDScanRunning

#: S2 (pm224): the SD routes' refusal while another SD scan runs (nothing inspected).
_SD_SCAN_RUNNING_REFUSAL = {
    "reason_code": "sd_scan_running",
    "error": "An SD scan is already running; wait for it to finish, then choose the file again.",
}
from eeg.evidence import RunBundleFinalizer
from eeg.file_management import (
    INLINE_IMAGE_TYPES,
    FileManagementPolicyError,
    atomic_write_new_bytes,
    decode_sd_upload,
    load_sd_upload_policy,
    safe_response_filename,
    validate_sd_filename,
)
from eeg.analysis import (
    SCIENTIFIC_ANALYSIS_POLICY_ID,
    AnalysisConfig,
    AnalysisError,
    analyze_ordinary_experiment,
    get_ordinary_analysis,
)
from eeg.reports import (
    OrdinaryReportConfig,
    ReportError,
    generate_ordinary_report,
    get_ordinary_report,
    list_ordinary_reports,
    list_ordinary_analyses,
    resolve_report_artifact,
)
from eeg.pipeline_stages import IndependentPipelineStages, StageExecutionResult, StageStatus
from eeg.research_export import (
    EvidenceClass,
    ExportProfile,
    ResearchExportConfig,
    ResearchExportError,
    ResearchExportRequest,
    create_research_export,
    inspect_research_export,
    list_research_exports,
    verify_export_publication,
    source_refs,
    discover_analysis_source_set,
    cleanup_export_publication,
)
from eeg.acquisition import FrozenAllocationRuntime
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.testing.contracts import ClockMode, TestingWorkflowConfig
from eeg.testing.synthetic_runtime import execute_synthetic_single_run, finalize_synthetic_acquisition
from eeg.testing.synthetic_source import (
    SyntheticSourceRef, conformance_summary, load_replay_spec,
    publish_synthetic_source, verify_synthetic_source,
)

logger = logging.getLogger("eeg-vr-emi")

OPERATOR_INSPECTION_HEADERS = {
    "X-EEG-File-Role": "operator-inspection-only",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}
SANDBOXED_CONTENT_HEADERS = {
    **OPERATOR_INSPECTION_HEADERS,
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


def register_data_routes(app, state, bfm, ws_mgr) -> None:
    """
    Register data management, SD ingest, and analysis report API routes.

    Parameters
    ----------
    app : FastAPI
        The FastAPI application instance.
    state : AppState
        The global application state.
    bfm : BoardManager
        The board manager.
    ws_mgr : WebSocketManager
        The WebSocket manager for broadcasting updates.
    """
    def data_service() -> DataManagementService:
        """
        Instantiate the DataManagementService.

        Returns
        -------
        DataManagementService
            The configured data management service.
        """
        return DataManagementService(data_dir=state.protocols.base_dir)

    upload_policy = load_sd_upload_policy()

    def data_error_response(exc: DataManagementError) -> JSONResponse:
        """
        Create a JSON response for a data management error.

        Parameters
        ----------
        exc : DataManagementError
            The exception caught.

        Returns
        -------
        JSONResponse
            A formatted JSON error response with the correct HTTP status code.
        """
        return JSONResponse(status_code=exc.status_code, content={"error": str(exc)})

    def inspection_error_response(exc: DataManagementError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": str(exc)},
            headers=OPERATOR_INSPECTION_HEADERS,
        )

    def upload_error_response(exc: FileManagementPolicyError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    async def bounded_upload_payload(request: Request, model_type):
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                declared_size = int(content_length)
            except ValueError as exc:
                raise FileManagementPolicyError("Content-Length must be an integer") from exc
            if declared_size < 0:
                raise FileManagementPolicyError("Content-Length must not be negative")
            if declared_size > upload_policy.max_request_body_bytes:
                raise FileManagementPolicyError(
                    "SD upload request body exceeds the configured request limit",
                    status_code=413,
                    configured_limit=upload_policy.max_request_body_bytes,
                    observed_size=declared_size,
                )
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > upload_policy.max_request_body_bytes:
                raise FileManagementPolicyError(
                    "SD upload request body exceeds the configured request limit",
                    status_code=413,
                    configured_limit=upload_policy.max_request_body_bytes,
                    observed_size=len(body),
                )
        try:
            raw_payload = json.loads(bytes(body).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FileManagementPolicyError(
                "SD upload request body must be valid UTF-8 JSON",
                configured_limit=upload_policy.max_request_body_bytes,
                observed_size=len(body),
            ) from exc
        try:
            payload = model_type.model_validate(raw_payload)
        except ValidationError as exc:
            raise FileManagementPolicyError(
                "SD upload request does not match the required model",
                configured_limit=upload_policy.max_request_body_bytes,
                observed_size=len(body),
            ) from exc
        filename = validate_sd_filename(payload.filename, upload_policy)
        content = decode_sd_upload(
            content_base64=payload.content_base64,
            content_text=payload.content_text,
            policy=upload_policy,
        )
        return payload, filename, content

    async def bounded_stream_upload(
        request: Request,
        *,
        safe_name: str,
        temporary_dir: Path,
        destination_factory,
        retry_name_collisions: bool = False,
        reuse_identical_in: Path | None = None,
    ) -> tuple[Path, int, bool]:
        """Write a raw request incrementally and publish one complete new file."""

        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                declared_size = int(content_length)
            except ValueError as exc:
                raise FileManagementPolicyError(
                    "Content-Length must be an integer"
                ) from exc
            if declared_size < 0:
                raise FileManagementPolicyError(
                    "Content-Length must not be negative"
                )
            if declared_size > upload_policy.max_decoded_file_bytes:
                raise FileManagementPolicyError(
                    "Streamed SD upload exceeds the configured file limit",
                    status_code=413,
                    configured_limit=upload_policy.max_decoded_file_bytes,
                    observed_size=declared_size,
                )

        temporary_dir.mkdir(parents=True, exist_ok=True)
        # Keep the request-owned name short. Phase 7A1 Run paths are already
        # deep on Windows and repeating the upload name plus a full UUID can
        # cross MAX_PATH even when the final evidence path itself is valid.
        temporary = temporary_dir / f".upload-{uuid.uuid4().hex[:12]}.tmp"
        observed_size = 0
        streamed_digest = hashlib.sha256()
        try:
            with temporary.open("xb") as handle:
                async for chunk in request.stream():
                    observed_size += len(chunk)
                    if observed_size > upload_policy.max_decoded_file_bytes:
                        raise FileManagementPolicyError(
                            "Streamed SD upload exceeds the configured file limit",
                            status_code=413,
                            configured_limit=upload_policy.max_decoded_file_bytes,
                            observed_size=observed_size,
                        )
                    streamed_digest.update(chunk)
                    await run_in_threadpool(handle.write, chunk)
                if observed_size == 0:
                    raise FileManagementPolicyError("Streamed SD upload is empty")
                await run_in_threadpool(handle.flush)
                await run_in_threadpool(os.fsync, handle.fileno())

            if reuse_identical_in is not None and reuse_identical_in.is_dir():
                expected_digest = f"sha256:{streamed_digest.hexdigest()}"
                for existing in sorted(reuse_identical_in.iterdir()):
                    if not existing.is_file() or existing.stat().st_size != observed_size:
                        continue
                    if await run_in_threadpool(file_sha256, existing) == expected_digest:
                        return existing, observed_size, True

            while True:
                destination = Path(destination_factory())
                destination.parent.mkdir(parents=True, exist_ok=True)
                try:
                    # A same-volume hard link publishes atomically and fails
                    # instead of replacing existing lifecycle evidence.
                    os.link(temporary, destination)
                    return destination, observed_size, False
                except FileExistsError:
                    if retry_name_collisions:
                        continue
                    raise
                except OSError as exc:
                    if exc.errno == errno.EEXIST:
                        if retry_name_collisions:
                            continue
                        raise FileExistsError(destination) from exc
                    raise
        finally:
            temporary.unlink(missing_ok=True)

    async def broadcast_data_library_updated(reason: str, **extra) -> None:
        """
        Broadcast a WebSocket event when the data library changes.

        Parameters
        ----------
        reason : str
            The reason for the update (e.g., 'analysis_active_changed').
        **extra
            Additional key-value pairs to include in the payload.
        """
        # Send the update event to all connected WebSocket clients
        await ws_mgr.broadcast(json.dumps({"type": "data_library_updated", "reason": reason, **extra}))

    def phase7a1_run_dir(run_id: str) -> Path | None:
        if Path(run_id).name != run_id or not run_id:
            return None
        try:
            resolver = getattr(state.attempt_registry, "find_attempt_dir", None)
            if callable(resolver):
                return resolver(run_id)
            matches = [
                path
                for path in state.attempt_registry.root.glob(f"*/run-*/attempts/{run_id}")
                if path.is_dir() and path.name == run_id
            ]
            return matches[0] if len(matches) == 1 else None
        except (AttributeError, RuntimeError):
            return None

    @app.get("/api/data/tree")
    async def data_tree(path: str = ""):
        """
        Retrieve the file tree under a specific data directory path.

        Parameters
        ----------
        path : str, optional
            The relative path within the data directory to explore.

        Returns
        -------
        dict | JSONResponse
            The directory tree structure, or an error response.
        """
        try:
            # Query the data service for the tree structure
            return JSONResponse(
                content=data_service().tree(path),
                headers=OPERATOR_INSPECTION_HEADERS,
            )
        except DataManagementError as exc:
            return inspection_error_response(exc)

    @app.get("/api/stream/history")
    async def stream_history(start_ts: float, end_ts: float):
        """
        Fetch historical EEG streaming chunks from the active in-memory buffer.

        pm398: the selection is taken on the loop (cheap). Building the payloads
        from the compact store and encoding them runs on a worker thread, one
        block at a time (``encode_history_json``): ``json.dumps`` holds the GIL
        for a whole call, so encoding piecewise is what lets the loop run between
        pieces. One request is built at a time, on the history's own worker
        (``serve_history_json``); others queue there, not on the loop or the
        default pool. The bytes are exactly those returning ``{"chunks": [...]}``
        for the span served.

        PM pm404: while a Run records (``recording_now``, the one existing rule),
        one request serves at most its newest ``STREAM_HISTORY_RECORDING_MAX_SPAN_S``
        and says so in ``X-Stream-History-Truncated``; outside recording the whole
        requested span is served, unchanged.
        """
        headers = None
        if recording_now(state) and end_ts - start_ts > STREAM_HISTORY_RECORDING_MAX_SPAN_S:
            served_start = end_ts - STREAM_HISTORY_RECORDING_MAX_SPAN_S
            headers = {"X-Stream-History-Truncated": (
                f"reason=run_recording; requested_start_ts={start_ts!r}; "
                f"served_start_ts={served_start!r}; max_span_s={STREAM_HISTORY_RECORDING_MAX_SPAN_S!r}"
            )}
            start_ts = served_start
        snapshot = state.stream.history_snapshot(start_ts, end_ts)
        body = await serve_history_json(snapshot)
        return Response(content=body, media_type="application/json", headers=headers)

    @app.get("/api/stream/gaps")
    async def stream_gaps(start_ts: float | None = None, end_ts: float | None = None):
        """
        Read-only server-side packet/sample continuity summary Independent of the browser's own
        arrival-time reconstruction: reports the raw packet-counter/
        wireless-cycle continuity evidence ``EEGStreamService`` already
        tracks on every polled batch, so a real source-side gap can be told
        apart from a browser-side rendering stall. No side effects.

        ``start_ts``/``end_ts`` optionally bound the window (LSL local
        clock, same domain as ``/api/stream/history``); omitted, covers
        the entire retained raw-history buffer.
        """
        return state.stream.raw_gap_summary(start_ts, end_ts)

    @app.get("/api/data-library/campaign-archive")
    async def data_library_campaign_archive_get():
        """Which campaigns are archived (a presentation flag; nothing is moved or deleted)."""
        return {"archived": await asyncio.to_thread(archive_store.archived_list, state.attempt_registry.data_root)}

    @app.post("/api/data-library/campaign-archive")
    async def data_library_campaign_archive_post(request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse(status_code=422, content={"reason_code": "body_invalid", "error": "Send a JSON object."})
        archived_flag = body.get("archived")
        if not isinstance(archived_flag, bool):
            return JSONResponse(
                status_code=422,
                content={"reason_code": "archived_invalid", "error": "Say whether to archive (true) or restore (false)."},
            )
        try:
            rows = await asyncio.to_thread(
                lambda: archive_store.set_archived(
                    state.attempt_registry.data_root,
                    campaign_id=str(body.get("campaign_id") or ""),
                    archived_by=str(body.get("archived_by") or ""),
                    archived=archived_flag,
                )
            )
        except archive_store.CampaignArchiveError as exc:
            return JSONResponse(status_code=exc.status_code, content={"reason_code": exc.reason_code, "error": str(exc)})
        await broadcast_data_library_updated("campaign_archive_changed", campaign_id=str(body.get("campaign_id")))
        return {"archived": rows}

    @app.get("/api/data/runs")
    async def data_runs():
        """
        List all completed protocol runs and group them by experiment/hypothesis.

        Returns
        -------
        dict
            A dictionary containing 'runs' and 'experiments'.
        """
        # P7b: every open browser re-fetches this after each
        # data_library_updated broadcast; the projection globs and parses every
        # attempt's manifest (about 0.5 ms per attempt unloaded, 0.16-0.21 s at
        # 300 attempts), so it runs on a worker thread. Same answer.
        service = ExtractionLibraryService(
            state.attempt_registry.data_root,
            dropzone_dir=Path(getattr(state.protocols, "base_dir", state.attempt_registry.data_root)) / "sd_dropzone",
        )

        def project() -> dict:
            runs = service.list_runs()
            return {"runs": runs, "experiments": service.list_experiments(runs)}

        return await asyncio.to_thread(project)

    @app.get("/api/data/bin")
    async def data_bin():
        """
        List items currently in the recycle bin.

        Returns
        -------
        dict
            A dictionary containing 'items'.
        """
        # Fetch the contents of the trash bin
        return {"items": data_service().list_bin()}

    @app.get("/api/data/download")
    async def data_download(path: str):
        """
        Download a specific data artifact file.

        Parameters
        ----------
        path : str
            The relative path to the file.

        Returns
        -------
        Response | JSONResponse
            The file content with attachment headers, or an error response.
        """
        try:
            # Retrieve the file artifact
            artifact = data_service().download(path)
        except DataManagementError as exc:
            return inspection_error_response(exc)
        background = (
            BackgroundTask(artifact.path.unlink, missing_ok=True)
            if artifact.cleanup_after_response
            else None
        )
        return FileResponse(
            artifact.path,
            media_type=artifact.media_type,
            filename=safe_response_filename(artifact.filename),
            content_disposition_type="attachment",
            headers=OPERATOR_INSPECTION_HEADERS,
            background=background,
        )

    @app.get("/api/data/image")
    async def data_image(path: str):
        """
        Serve a run image artifact (PNG/JPEG/SVG) inline for embedding in the
        report. Unlike ``/api/data/download`` this returns an image media type
        and no attachment disposition, so it renders in an ``<img>`` element.
        """
        try:
            target = data_service().resolve_existing_path(path)
        except DataManagementError as exc:
            return inspection_error_response(exc)
        media_type = INLINE_IMAGE_TYPES.get(target.suffix.lower())
        if target.is_dir() or media_type is None:
            return JSONResponse(
                status_code=400,
                content={"error": "Only PNG, JPEG, and WebP raster images may be displayed inline"},
                headers=OPERATOR_INSPECTION_HEADERS,
            )
        return FileResponse(
            target,
            media_type=media_type,
            headers=SANDBOXED_CONTENT_HEADERS,
        )

    @app.get("/api/data/preview")
    async def data_preview(path: str):
        """
        Preview the text content of a data file.

        Parameters
        ----------
        path : str
            The relative path to the file.

        Returns
        -------
        dict | JSONResponse
            The text content preview, or an error response.
        """
        try:
            # Retrieve the textual preview for the file
            preview = data_service().text_preview(path)
        except DataManagementError as exc:
            return inspection_error_response(exc)
        content = preview["content"]
        if preview["truncated"]:
            content += (
                f"\n\n[Preview truncated: showing the first {preview['max_bytes']} bytes "
                f"of {preview['size_bytes']} bytes.]"
            )
        headers = {
            **SANDBOXED_CONTENT_HEADERS,
            "X-EEG-Preview-Filename": safe_response_filename(preview["filename"]),
            "X-EEG-Preview-Kind": preview["kind"],
            "X-EEG-Preview-Size-Bytes": str(preview["size_bytes"]),
            "X-EEG-Preview-Max-Bytes": str(preview["max_bytes"]),
            "X-EEG-Preview-Truncated": str(preview["truncated"]).lower(),
            "X-EEG-Preview-Encoding": preview["encoding"],
            "X-EEG-Preview-Line-Count": str(preview["line_count"]),
        }
        return Response(content=content, media_type="text/plain; charset=utf-8", headers=headers)

    @app.post("/api/data/reveal")
    async def data_reveal(payload: DataPathPayload):
        """
        Reveal a data file or directory in Windows Explorer.

        Parameters
        ----------
        payload : DataPathPayload
            The path to reveal.

        Returns
        -------
        dict | JSONResponse
            Status of the reveal operation, or an error response.
        """
        try:
            # Resolve the path to ensure it exists within the data directory
            target = data_service().resolve_existing_path(payload.path)
        except DataManagementError as exc:
            return inspection_error_response(exc)
        # Check platform support
        if not sys.platform.startswith("win"):
            return JSONResponse(
                status_code=400,
                content={"error": "Explorer reveal is available on Windows only"},
                headers=OPERATOR_INSPECTION_HEADERS,
            )
        try:
            target = data_service().resolve_existing_path(payload.path)
        except DataManagementError as exc:
            return inspection_error_response(exc)
        # Format the explorer.exe arguments
        args = ["explorer.exe", str(target)] if target.is_dir() else ["explorer.exe", f"/select,{target}"]
        try:
            # Launch the file explorer
            subprocess.Popen(args)
        except OSError as exc:
            logger.warning("Failed to reveal data artifact %s: %s", target, exc)
            return JSONResponse(
                status_code=500,
                content={"error": "Could not open Explorer"},
                headers=OPERATOR_INSPECTION_HEADERS,
            )
        return JSONResponse(
            content={
                "status": "opened",
                "path": target.relative_to(data_service().data_dir).as_posix(),
            },
            headers=OPERATOR_INSPECTION_HEADERS,
        )

    @app.delete("/api/data/runs/{hypothesis_name}/{run_id}")
    async def data_delete_run(hypothesis_name: str, run_id: str):
        """
        Permanently delete a run without moving it to the bin.

        Parameters
        ----------
        hypothesis_name : str
            The experiment/hypothesis name.
        run_id : str
            The ID of the run to delete.

        Returns
        -------
        dict | JSONResponse
            The result of the deletion, or an error response.
        """
        active = state.protocols.active_run
        # Guard against deleting the currently active run
        if active is not None and active.run_id == run_id:
            return JSONResponse(status_code=409, content={"error": "Cannot deactivate the active protocol run"})
        try:
            # Perform the permanent deletion
            result = data_service().delete_run(hypothesis_name, run_id)
        except DataManagementError as exc:
            return data_error_response(exc)
        # Notify clients about the change
        await broadcast_data_library_updated("analysis_active_changed", hypothesis_name=hypothesis_name, run_id=run_id)
        return result

    @app.post("/api/data/runs/{hypothesis_name}/{run_id}/bin")
    async def data_move_run_to_bin(hypothesis_name: str, run_id: str):
        """
        Move a completed run to the recycle bin.

        Parameters
        ----------
        hypothesis_name : str
            The experiment/hypothesis name.
        run_id : str
            The ID of the run to bin.

        Returns
        -------
        dict | JSONResponse
            The result of the binning operation, or an error response.
        """
        active = state.protocols.active_run
        # Guard against trashing the currently active run
        if active is not None and active.run_id == run_id:
            return JSONResponse(status_code=409, content={"error": "Cannot move the active protocol run to bin"})
        try:
            # Move the run directory to the trash
            result = data_service().move_run_to_bin(hypothesis_name, run_id)
        except DataManagementError as exc:
            return data_error_response(exc)
        # Notify clients about the change
        await broadcast_data_library_updated("run_moved_to_bin", hypothesis_name=hypothesis_name, run_id=run_id)
        return result

    @app.post("/api/data/bin/{hypothesis_name}/{trash_id}/restore")
    async def data_restore_bin_run(hypothesis_name: str, trash_id: str):
        """
        Restore a run from the recycle bin back to its original location.

        Parameters
        ----------
        hypothesis_name : str
            The original experiment/hypothesis name.
        trash_id : str
            The ID of the trashed run directory.

        Returns
        -------
        dict | JSONResponse
            The result of the restoration, or an error response.
        """
        try:
            # Perform the restore operation
            result = data_service().restore_bin_run(hypothesis_name, trash_id)
        except DataManagementError as exc:
            return data_error_response(exc)
        # Notify clients about the restored run
        await broadcast_data_library_updated(
            "run_restored_from_bin",
            hypothesis_name=result.get("hypothesis_name"),
            run_id=result.get("run_id"),
            trash_id=trash_id,
        )
        return result

    @app.delete("/api/data/bin")
    async def data_permanently_delete_all_removable_bin_runs():
        """Permanently delete eligible pipeline-test or technical-validation Bin entries."""

        result = data_service().permanently_delete_all_removable_bin_runs()
        await broadcast_data_library_updated(
            "removable_bin_entries_deleted",
            deleted_count=result["deleted_count"],
            skipped_count=result["skipped_count"],
        )
        return result

    @app.delete("/api/data/bin/{hypothesis_name}/{trash_id}")
    async def data_permanently_delete_bin_run(hypothesis_name: str, trash_id: str):
        """
        Permanently delete a run that is currently in the recycle bin.

        Parameters
        ----------
        hypothesis_name : str
            The original experiment/hypothesis name.
        trash_id : str
            The ID of the trashed run directory.

        Returns
        -------
        dict | JSONResponse
            The result of the permanent deletion, or an error response.
        """
        try:
            # Perform the permanent deletion on the trashed directory
            result = data_service().permanently_delete_bin_run(hypothesis_name, trash_id)
        except DataManagementError as exc:
            return data_error_response(exc)
        # Notify clients
        await broadcast_data_library_updated(
            "run_permanently_deleted",
            hypothesis_name=hypothesis_name,
            trash_id=trash_id,
        )
        return result

    @app.get("/api/data/sd-upload-policy")
    async def data_sd_upload_policy():
        return upload_policy.to_dict()

    @app.post("/api/data/runs/{hypothesis_name}/{run_id}/sd/upload")
    async def data_upload_sd_file(hypothesis_name: str, run_id: str, request: Request):
        """
        Manually upload and attach an SD card file to a run.

        Parameters
        ----------
        hypothesis_name : str
            The experiment/hypothesis name.
        run_id : str
            The ID of the run.
        payload : SDManualUploadPayload
            The payload containing the file content.

        Returns
        -------
        dict | JSONResponse
            The result of the upload and attachment operation.
        """
        service = data_service()
        try:
            _, filename, content = await bounded_upload_payload(request, SDManualUploadPayload)
            # Attach the file to the specified run
            status = await run_in_threadpool(
                service.attach_sd_upload,
                hypothesis_name,
                run_id,
                filename=filename,
                content=content,
            )
        except CampaignClosedError as exc:  # never attach to an ended campaign
            return JSONResponse(status_code=409, content=campaign_closed_response(exc))
        except FileManagementPolicyError as exc:
            return upload_error_response(exc)
        except DataManagementError as exc:
            return data_error_response(exc)
        except CardFileFullError as exc:
            return JSONResponse(status_code=409, content=card_file_full_response(exc))
        except SDFilenameGateError as exc:
            return JSONResponse(status_code=409, content=sd_filename_gate_response(exc))
        except (SDFingerprintError, SDMarkerLossError) as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "reason_code": exc.code, **(
                    {"d103": exc.d103} if isinstance(exc, SDMarkerLossError) else {}
                )},
            )
        # Notify clients about the successful upload
        await ws_mgr.broadcast(
            json.dumps(
                {
                    "type": "sd_upload",
                    "hypothesis_name": hypothesis_name,
                    "run_id": run_id,
                    "status": status,
                }
            )
        )
        await broadcast_data_library_updated("sd_upload", hypothesis_name=hypothesis_name, run_id=run_id)
        return status

    @app.post("/api/data/runs/{run_id}/sd/finalize-upload")
    async def phase7a1_finalize_sd_upload(run_id: str, request: Request):
        try:
            payload, safe_name, content = await bounded_upload_payload(
                request,
                Phase7A1SDFinalizePayload,
            )
            run_dir = phase7a1_run_dir(run_id)
            if run_dir is None:
                raise DataManagementError("Phase 7A1 Run not found", status_code=404)
            # (review S2) a Run of an ended campaign takes no card file; refused
            # before anything is written, by the same rule as the drop-zone scan (fail closed).
            await run_in_threadpool(
                CampaignClosureReader(state.protocols.base_dir).refuse_if_closed, run_dir
            )
            upload_dir = run_dir / "evidence_transactions" / "uploads"
            upload_path = upload_dir / safe_name
            await run_in_threadpool(atomic_write_new_bytes, upload_path, content)
            try:
                result = await run_in_threadpool(
                    RunBundleFinalizer(state.protocols.base_dir).attach_sd,
                    run_dir,
                    upload_path,
                    operator_identity=payload.operator_identity,
                    idempotency_key=payload.idempotency_key,
                )
            except Exception:
                # This request created the upload. If finalization fails, remove
                # only that file so an idempotent retry can publish it again.
                await run_in_threadpool(upload_path.unlink, missing_ok=True)
                raise
        except CampaignClosedError as exc:  # never attach to an ended campaign
            return JSONResponse(status_code=409, content=campaign_closed_response(exc))
        except FileManagementPolicyError as exc:
            return upload_error_response(exc)
        except DataManagementError as exc:
            return data_error_response(exc)
        except CardFileFullError as exc:
            return JSONResponse(status_code=409, content=card_file_full_response(exc))
        except SDFilenameGateError as exc:
            return JSONResponse(status_code=409, content=sd_filename_gate_response(exc))
        except (SDFingerprintError, SDMarkerLossError) as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "reason_code": exc.code, **(
                    {"d103": exc.d103} if isinstance(exc, SDMarkerLossError) else {}
                )},
            )
        except FileExistsError:
            return JSONResponse(
                status_code=409,
                content={"error": "An SD upload with this validated filename already exists"},
            )
        except (ValueError, RuntimeError, OSError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        await broadcast_data_library_updated("phase7a1_sd_finalized", run_id=run_id)
        return result

    @app.post("/api/data/runs/{run_id}/sd/finalize-upload-stream")
    async def phase7a1_finalize_sd_stream_upload(
        run_id: str,
        request: Request,
        filename: str,
        operator_identity: str,
        idempotency_key: str,
    ):
        """Stream a bounded SD file into the existing Phase 7A1 finalizer."""

        try:
            safe_name = validate_sd_filename(filename, upload_policy)
            if not operator_identity.strip() or not idempotency_key.strip():
                raise FileManagementPolicyError(
                    "Operator identity and idempotency key are required"
                )
            run_dir = phase7a1_run_dir(run_id)
            if run_dir is None:
                raise DataManagementError("Phase 7A1 Run not found", status_code=404)
            # (review S2) a Run of an ended campaign takes no card file; refused
            # before anything is written, by the same rule as the drop-zone scan (fail closed).
            await run_in_threadpool(
                CampaignClosureReader(state.protocols.base_dir).refuse_if_closed, run_dir
            )
            upload_dir = run_dir / "evidence_transactions" / "uploads"
            upload_path, observed_size, _ = await bounded_stream_upload(
                request,
                safe_name=safe_name,
                temporary_dir=upload_dir,
                destination_factory=lambda: upload_dir / safe_name,
            )
            try:
                result = await run_in_threadpool(
                    RunBundleFinalizer(state.protocols.base_dir).attach_sd,
                    run_dir,
                    upload_path,
                    operator_identity=operator_identity,
                    idempotency_key=idempotency_key,
                )
            except Exception:
                # The finalizer can recover an already-published revision on a
                # subsequent request, but the request-owned upload must not
                # block that retry at the filename publication boundary.
                await run_in_threadpool(upload_path.unlink, missing_ok=True)
                raise
            logger.info(
                "Streamed SD file into Phase 7A1 finalizer: run_id=%s name=%s size_bytes=%s",
                run_id,
                safe_name,
                observed_size,
            )
        except CampaignClosedError as exc:  # never attach to an ended campaign
            return JSONResponse(status_code=409, content=campaign_closed_response(exc))
        except FileManagementPolicyError as exc:
            return upload_error_response(exc)
        except DataManagementError as exc:
            return data_error_response(exc)
        except CardFileFullError as exc:
            return JSONResponse(status_code=409, content=card_file_full_response(exc))
        except SDFilenameGateError as exc:
            return JSONResponse(status_code=409, content=sd_filename_gate_response(exc))
        except (SDFingerprintError, SDMarkerLossError) as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "reason_code": exc.code, **(
                    {"d103": exc.d103} if isinstance(exc, SDMarkerLossError) else {}
                )},
            )
        except FileExistsError:
            return JSONResponse(
                status_code=409,
                content={"error": "An SD upload with this validated filename already exists"},
            )
        except (ValueError, RuntimeError, OSError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        await broadcast_data_library_updated("phase7a1_sd_finalized", run_id=run_id)
        return result

    @app.get("/api/data/runs/{hypothesis_name}/{run_id}/sd/status")
    async def data_sd_status(hypothesis_name: str, run_id: str):
        """
        Retrieve the SD file status for a specific run.

        Parameters
        ----------
        hypothesis_name : str
            The experiment/hypothesis name.
        run_id : str
            The ID of the run.

        Returns
        -------
        dict | JSONResponse
            The SD file status (e.g., whether it has been uploaded/attached).
        """
        try:
            # Check the run directory for attached SD files
            return data_service().sd_status(hypothesis_name, run_id)
        except DataManagementError as exc:
            return data_error_response(exc)

    @app.get("/api/data/runs/{hypothesis_name}/{run_id}/screenshots")
    async def data_run_screenshots(hypothesis_name: str, run_id: str):
        """
        List the headset screengrabs captured during a run.

        Each entry includes a data-tree-relative ``image_path`` for use with
        ``GET /api/data/image`` and a ``validation`` block from the automated
        white-screen check. See ``docs/API_CONTRACT.md``.
        """
        try:
            return data_service().screenshots(hypothesis_name, run_id)
        except DataManagementError as exc:
            return data_error_response(exc)

    @app.get("/api/data/sd_dropzone")
    async def sd_dropzone_preview():
        """
        List the contents of the SD dropzone (item B5, 4-5 Dec sitting).

        Returns
        -------
        dict
            ``SDDropzoneService.listing``: names, full paths, sizes, times and the
            full-card check; no card file is decoded (a full classification of a
            133 MB card file took more than 40 s). A status read writes nothing (no
            ``_rejected`` record, no folder); ``POST /api/data/sd_dropzone/scan`` is
            the scan that classifies, matches and records. No page calls this route.
        """
        dropzone = SDDropzoneService(data_dir=state.protocols.base_dir)
        return await run_in_threadpool(dropzone.listing)

    @app.get("/api/data/sd_scan_status")
    async def sd_dropzone_scan_status():
        """Progress of the explicit SD scan: {running, started_at, current_index, total,
        current_name, finished_at, elapsed_s} for the live drop-zone folder (a scan of another
        folder, e.g. a synthetic workspace, is not shown). A cheap in-memory read; never blocks the scan."""
        return SDDropzoneService(data_dir=state.protocols.base_dir).progress.snapshot()

    def _record_tv_scan_result(dropzone_dir) -> dict:
        from eeg import tv_rerecord
        from eeg.routes_morning_after import match_run_for_tv_link

        hook = getattr(state, "campaign_rearm", None)
        if hook is None:
            return {"recorded": False, "reason": "no technical-validation campaign is available"}
        try:
            doc = tv_rerecord.record_scan_result(
                registry=state.attempt_registry, orchestrator=hook.orchestrator(),
                data_root=state.attempt_registry.data_root, dropzone_dir=dropzone_dir,
                matcher=match_run_for_tv_link,
            )
        except Exception as exc:  # noqa: BLE001 - the scan's own result is never lost to this step
            logger.exception("Storing the technical-validation SD scan result failed")
            return {"recorded": False, "reason": f"{type(exc).__name__}: {exc}"}
        return {"recorded": True, "scanned_at": doc.get("scanned_at"), "problem_count": len(doc.get("entries") or [])}

    @app.post("/api/data/sd_dropzone/scan")
    async def sd_dropzone_scan(payload: SDDropzoneScanPayload | None = None):
        """
        Scan the SD dropzone and optionally auto-attach matching files.

        Parameters
        ----------
        payload : SDDropzoneScanPayload | None, optional
            The payload specifying whether to automatically attach files to matching runs.

        Returns
        -------
        dict
            The dropzone scan results and attachment statuses; 409
            ``sd_scan_running`` while another SD scan runs.
        """
        payload = payload or SDDropzoneScanPayload()
        dropzone = SDDropzoneService(data_dir=state.protocols.base_dir)
        # Scan and optionally process auto-attachments
        try:
            result = await run_in_threadpool(
                dropzone.scan,
                auto_attach=payload.auto_attach,
            )
        except SDScanRunning:
            return JSONResponse(status_code=409, content={
                **_SD_SCAN_RUNNING_REFUSAL,
                "error": "An SD scan is already running; wait for it to finish, then press Scan SD dropzone again.",
            })
        result = await run_in_threadpool(
            auto_publish_finalized_dropzone_result,
            result,
            data_root=state.attempt_registry.data_root,
            attempt_registry=state.attempt_registry,
        )
        # pm115: after the scan has linked what it can, store what is wrong with each technical-validation
        # attempt it could not link. The Data Management page reads only this stored result.
        result["tv_sd_scan_result"] = await run_in_threadpool(_record_tv_scan_result, dropzone.dropzone_dir)
        # Notify clients about the dropzone state
        await ws_mgr.broadcast(json.dumps({"type": "sd_dropzone", "sd_dropzone": result}))
        await broadcast_data_library_updated("sd_dropzone_scan")
        return result

    @app.post("/api/sd/dropzone/match")
    async def sd_dropzone_session_match(payload: SDDropzoneSessionMatchPayload):
        """
        Identify a dropzone file for one already-stopped SD session.

        Matches only by the board-reported filename and the semantic marker
        sequence the run recorded, read through
        ``eeg.protocols.sd_session_record`` from facts ``eeg/board.py`` and
        ``eeg/protocols/run_manager.py`` already capture durably -- never by date, mtime or dropzone arrival order.
        Outcomes are exactly ``matched`` (with filename + marker-sequence
        evidence and a decoded ``.npz`` path), ``no_match``, ``ambiguous``
        (refused, not resolved automatically) or ``refused`` (with a named
        ``reason_code``). An unusable run record is a 422 with
        ``reason_code``; a missing run is a 404.

        This is separate from ``POST /api/data/sd_dropzone/scan``, which
        matches formal Phase 7A1 attempts and legacy heuristic runs; this
        route is for any run with a consolidated session record, including
        a rehearsal/calibration session with no formal Main attempt context.
        """
        try:
            authorized = authorize_path(state.protocols.base_dir, payload.run_dir)
        except PathAuthorityError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        run_dir = authorized.resolved_candidate
        try:
            result = await run_in_threadpool(
                match_dropzone_to_run,
                run_dir=run_dir,
                dropzone_dir=SDDropzoneService(data_dir=state.protocols.base_dir).dropzone_dir,
                export=payload.export,
            )
        except FileNotFoundError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        except SDSessionRecordError as exc:
            return JSONResponse(
                status_code=422,
                content={"error": str(exc), "reason_code": exc.code},
            )
        if result.get("outcome") == "matched":
            await broadcast_data_library_updated("sd_dropzone_session_match")
        return result

    @app.get("/api/sd/dropzone/session/{run_dir:path}")
    async def sd_dropzone_session_record(run_dir: str):
        """Read back the consolidated SD session record for one run."""
        try:
            authorized = authorize_path(state.protocols.base_dir, run_dir)
        except PathAuthorityError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        try:
            return await run_in_threadpool(
                build_sd_session_record, authorized.resolved_candidate
            )
        except FileNotFoundError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        except SDSessionRecordError as exc:
            return JSONResponse(
                status_code=422,
                content={"error": str(exc), "reason_code": exc.code},
            )

    @app.post("/api/data/sd_dropzone/attach-identified")
    async def sd_dropzone_attach_identified(payload: SDDropzoneManualAttachPayload):
        """Explicitly attach one signature-identified pending SD candidate."""

        try:
            safe_name = validate_sd_filename(payload.filename, upload_policy)
            run_dir = phase7a1_run_dir(payload.run_id)
            if run_dir is None:
                raise DataManagementError("Phase 7A1 Run not found", status_code=404)
            dropzone = SDDropzoneService(data_dir=state.protocols.base_dir)
            status = await run_in_threadpool(
                dropzone.attach_identified_candidate,
                filename=safe_name,
                run_id=payload.run_id,
                operator_identity=payload.operator_identity,
                confirmation=payload.confirmation,
            )
            result = await run_in_threadpool(dropzone.refreshed_listing)
            result["manual_attachment"] = status
            if status.get("status") == "complete":
                try:
                    result["manual_attachment_automatic_extraction"] = (
                        await run_in_threadpool(
                            auto_publish_finalized_run_outputs,
                            status,
                            data_root=state.attempt_registry.data_root,
                            attempt_registry=state.attempt_registry,
                        )
                    )
                except Exception as exc:
                    result["manual_attachment_automatic_extraction"] = {
                        "status": "error",
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
        except CampaignClosedError as exc:  # never attach to an ended campaign
            return JSONResponse(status_code=409, content=campaign_closed_response(exc))
        except FileManagementPolicyError as exc:
            return upload_error_response(exc)
        except DataManagementError as exc:
            return data_error_response(exc)
        except CardFileFullError as exc:
            return JSONResponse(status_code=409, content=card_file_full_response(exc))
        except SDFilenameGateError as exc:
            return JSONResponse(status_code=409, content=sd_filename_gate_response(exc))
        except (SDFingerprintError, SDMarkerLossError) as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "reason_code": exc.code, **(
                    {"d103": exc.d103} if isinstance(exc, SDMarkerLossError) else {}
                )},
            )
        except SDMarkerLossError as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "reason_code": exc.code, "d103": exc.d103},
            )
        except (FileNotFoundError, ValueError, RuntimeError, OSError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        await ws_mgr.broadcast(
            json.dumps({"type": "sd_dropzone", "sd_dropzone": result})
        )
        await broadcast_data_library_updated(
            "sd_dropzone_identified_attachment",
            run_id=payload.run_id,
        )
        return result

    @app.delete("/api/data/sd_dropzone/duplicates/{filename}")
    async def sd_dropzone_delete_duplicate(filename: str, duplicate_of: str, operator: str = "data_library_operator"):
        """Delete one extra dropzone copy after re-verifying byte identity."""

        dropzone = SDDropzoneService(data_dir=state.protocols.base_dir)
        try:
            deletion = await run_in_threadpool(
                dropzone.delete_exact_duplicate,
                filename=filename,
                duplicate_of=duplicate_of,
                operator=operator,
            )
            result = await run_in_threadpool(dropzone.refreshed_listing)
            result["duplicate_deletion"] = deletion
        except (FileNotFoundError, ValueError, OSError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        await ws_mgr.broadcast(
            json.dumps({"type": "sd_dropzone", "sd_dropzone": result})
        )
        await broadcast_data_library_updated(
            "sd_dropzone_duplicate_deleted",
            filename=filename,
            retained_file=duplicate_of,
        )
        return result

    @app.post("/api/data/sd_dropzone/upload")
    async def sd_dropzone_upload(request: Request):
        """
        Upload a file to the SD dropzone and attempt to auto-attach it.

        Parameters
        ----------
        payload : SDManualUploadPayload
            The payload containing the file content.

        Returns
        -------
        dict | JSONResponse
            The result of the upload and dropzone processing.
        """
        service = data_service()
        try:
            _, filename, content = await bounded_upload_payload(request, SDManualUploadPayload)
            # Add to dropzone and immediately try to auto-attach
            dropzone = SDDropzoneService(data_dir=state.protocols.base_dir)
            result = await run_in_threadpool(
                dropzone.add_upload,
                filename=filename,
                content=content,
                auto_attach=True,
            )
            result = await run_in_threadpool(
                auto_publish_finalized_dropzone_result,
                result,
                data_root=state.attempt_registry.data_root,
                attempt_registry=state.attempt_registry,
            )
        except FileManagementPolicyError as exc:
            return upload_error_response(exc)
        except SDScanRunning as exc:  # saved, but another scan outlasted the wait
            return JSONResponse(status_code=409, content={
                **_SD_SCAN_RUNNING_REFUSAL, "error": str(exc), "uploaded_file": exc.uploaded_file,
            })
        except (DataManagementError, ValueError) as exc:
            return data_error_response(DataManagementError(str(exc)))
        # Broadcast the new dropzone status
        await ws_mgr.broadcast(json.dumps({"type": "sd_dropzone", "sd_dropzone": result}))
        await broadcast_data_library_updated("sd_dropzone_upload")
        return result

    @app.post("/api/data/sd_dropzone/upload-stream")
    async def sd_dropzone_stream_upload(request: Request, filename: str):
        """Stream a bounded local SD file without browser Base64 expansion."""

        dropzone = SDDropzoneService(data_dir=state.protocols.base_dir)
        if dropzone.progress.snapshot().get("running"):
            # S2 (pm224): refused before anything is written.
            return JSONResponse(status_code=409, content=_SD_SCAN_RUNNING_REFUSAL)
        try:
            safe_name = validate_sd_filename(filename, upload_policy)
            dropzone.dropzone_dir.mkdir(parents=True, exist_ok=True)
            incoming = dropzone.dropzone_dir / "_incoming"
            destination, observed_size, deduplicated = await bounded_stream_upload(
                request,
                safe_name=safe_name,
                temporary_dir=incoming,
                destination_factory=lambda: dropzone._unique_dropzone_destination(
                    dropzone.dropzone_dir / safe_name
                ),
                retry_name_collisions=True,
                reuse_identical_in=dropzone.dropzone_dir,
            )
            logger.info(
                "Streamed SD file into dropzone: name=%s size_bytes=%s",
                safe_name,
                observed_size,
            )
            # S2 (pm224): only the uploaded file is inspected and attached (matched
            # against every pending Run); "Scan SD dropzone" stays the full scan.
            try:
                result = await run_in_threadpool(dropzone.scan_chosen_file, destination)
            except SDScanRunning:
                return JSONResponse(status_code=409, content={
                    **_SD_SCAN_RUNNING_REFUSAL,
                    "error": (f"{destination.name} is in the drop folder, but an SD scan started meanwhile; "
                              "it was not inspected. Press Scan SD dropzone, or choose the file again."),
                    "uploaded_file": destination.name,
                })
            result["uploaded_file"] = destination.name
            result["uploaded_path"] = str(destination)
            result["transport"] = "http_stream"
            result["size_bytes"] = observed_size
            result["deduplicated"] = deduplicated
            result = await run_in_threadpool(
                auto_publish_finalized_dropzone_result,
                result,
                data_root=state.attempt_registry.data_root,
                attempt_registry=state.attempt_registry,
            )
        except FileManagementPolicyError as exc:
            return upload_error_response(exc)
        except (DataManagementError, ValueError, OSError) as exc:
            return data_error_response(DataManagementError(str(exc)))
        # pm115 as /scan: the uploaded file's outcome is recorded for the technical-validation
        # "SD file missing or unusable" list the same way a scan records it.
        result["tv_sd_scan_result"] = await run_in_threadpool(_record_tv_scan_result, dropzone.dropzone_dir)

        await ws_mgr.broadcast(
            json.dumps({"type": "sd_dropzone", "sd_dropzone": result})
        )
        await broadcast_data_library_updated("sd_dropzone_stream_upload")
        return result

    def make_extraction_progress_emitter(run_id=None):
        """Bridge the library's optional callback to WebSocket UI events."""
        loop = asyncio.get_running_loop()

        def emit_progress(event: dict) -> None:
            try:
                asyncio.run_coroutine_threadsafe(
                    ws_mgr.broadcast(json.dumps({**event, "run_id": run_id})),
                    loop,
                )
            except Exception:
                logger.debug("Failed to broadcast extraction progress event.", exc_info=True)

        return emit_progress

    def extraction_error_response(exc: ExtractionError) -> JSONResponse:
        status = 404 if exc.code == "bundle_reference_not_found" else 500 if exc.code == "publication_failed" else 409
        return JSONResponse(status_code=status, content=exc.to_dict())

    @app.post("/api/research-provenance/extractions/runs")
    async def create_ordinary_run_extraction(payload: OrdinaryRunExtractionPayload):
        try:
            result = await run_in_threadpool(
                extract_ordinary_run,
                payload.run_id,
                payload.attempt_id,
                RunExtractionConfig(
                    data_root=state.attempt_registry.data_root,
                    extraction_config_id=payload.extraction_config_id,
                ),
                regenerate=payload.regenerate,
            )
        except ExtractionError as exc:
            return extraction_error_response(exc)
        await broadcast_data_library_updated(
            "run_extraction_completed",
            run_id=result.run_id,
            extraction_id=result.extraction_id,
        )
        return result.to_dict()

    @app.post("/api/research-provenance/datasets")
    async def create_ordinary_experiment_dataset(payload: ExperimentDatasetPayload):
        try:
            result = await run_in_threadpool(
                create_experiment_dataset,
                state.attempt_registry.data_root,
                dataset_config_id=payload.dataset_config_id,
                extraction_config_id=payload.extraction_config_id,
            )
        except ExtractionError as exc:
            return extraction_error_response(exc)
        return result.to_dict()

    def analysis_error_response(exc: AnalysisError) -> JSONResponse:
        status = 404 if exc.code in {"analysis_not_found", "experiment_extraction_not_found"} else 500 if exc.code == "publication_failed" else 409
        return JSONResponse(status_code=status, content=exc.to_dict())

    def research_export_error_response(exc: ResearchExportError) -> JSONResponse:
        return JSONResponse(status_code=409, content=exc.to_dict())

    def research_export_output_root(value: str) -> Path:
        path = Path(value)
        if not path.is_absolute():
            path = Path.cwd() / path
        return path

    @app.post("/api/research-exports")
    async def create_research_data_export(payload: ResearchExportPayload):
        try:
            request = ResearchExportRequest(
                evidence_class=EvidenceClass(payload.evidence_class),
                profile=ExportProfile(payload.profile),
                sources=source_refs(payload.sources),
                formats=tuple(payload.formats),
                include_raw_evidence=payload.include_raw_evidence,
                include_report=payload.include_report,
                include_safe_code_archive=payload.include_safe_code_archive,
                privacy_review_status=payload.privacy_review_status,
                release_metadata_status=payload.release_metadata_status,
                license_status=payload.license_status,
                study_phase=payload.study_phase,
                archive_part_threshold_bytes=payload.archive_part_threshold_bytes,
            )
            export_config = ResearchExportConfig(
                    source_data_root=Path(state.attempt_registry.data_root),
                    output_root=research_export_output_root(payload.output_root),
                    production_data_root=Path(state.attempt_registry.data_root),
                    disk_capacity_provider=state.research_export_capacity_provider,
                )
            loop = asyncio.get_running_loop()

            def emit_export_progress(event: dict) -> None:
                asyncio.run_coroutine_threadsafe(
                    ws_mgr.broadcast(json.dumps({"type": "research_export_progress", **event})),
                    loop,
                )

            result = await run_in_threadpool(
                lambda: create_research_export(
                    request, export_config, progress=emit_export_progress,
                )
            )
        except (ResearchExportError, TypeError, ValueError) as exc:
            if not isinstance(exc, ResearchExportError):
                exc = ResearchExportError("invalid_export_request", str(exc))
            return research_export_error_response(exc)
        await broadcast_data_library_updated(
            "research_export_completed", export_id=result.export_id,
        )
        return result.to_dict()

    @app.get("/api/research-exports/source-sets/analysis/{analysis_id}")
    async def read_research_export_source_set(analysis_id: str, report_id: str | None = None):
        try:
            return await run_in_threadpool(
                discover_analysis_source_set,
                Path(state.attempt_registry.data_root),
                analysis_id,
                report_id=report_id,
            )
        except ResearchExportError as exc:
            return research_export_error_response(exc)

    @app.get("/api/research-exports")
    async def read_research_exports(output_root: str = ".releases"):
        return {"exports": await run_in_threadpool(list_research_exports, research_export_output_root(output_root))}

    @app.get("/api/research-exports/{export_id}")
    async def read_research_export(export_id: str, output_root: str = ".releases"):
        token = export_id.split(":", 1)[-1]
        root = research_export_output_root(output_root) / "packages" / token / "experiment1_release"
        try:
            return await run_in_threadpool(inspect_research_export, root)
        except ResearchExportError as exc:
            return research_export_error_response(exc)

    @app.post("/api/research-exports/{export_id}/verify")
    async def verify_research_export(export_id: str, output_root: str = ".releases"):
        token = export_id.split(":", 1)[-1]
        root = research_export_output_root(output_root) / "packages" / token / "experiment1_release"
        try:
            verified = await run_in_threadpool(verify_export_publication, root, export_id)
        except ResearchExportError as exc:
            return research_export_error_response(exc)
        return {"export_id": verified["manifest"]["export_id"], "verification_status": "verified"}

    @app.get("/api/research-exports/{export_id}/artifacts")
    async def download_research_export_artifact(
        export_id: str, relative_path: str, output_root: str = ".releases",
    ):
        token = export_id.split(":", 1)[-1]
        root = research_export_output_root(output_root) / "packages" / token / "experiment1_release"
        try:
            verified = await run_in_threadpool(verify_export_publication, root, export_id)
            allowed = {item["relative_path"] for item in verified["inventory"]["artifacts"]}
            if relative_path not in allowed:
                raise ResearchExportError("export_artifact_not_found", "Requested artifact is not in the export file inventory")
            path = authorize_path(root, root / relative_path).resolved_candidate
        except (ResearchExportError, PathAuthorityError) as exc:
            if isinstance(exc, PathAuthorityError):
                exc = ResearchExportError("export_artifact_path_violation", str(exc))
            return research_export_error_response(exc)
        return FileResponse(
            path, filename=path.name,
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
        )

    @app.post("/api/research-exports/{export_id}/reveal")
    async def reveal_research_export(export_id: str, payload: ResearchExportLocationPayload):
        token = export_id.split(":", 1)[-1]
        root = research_export_output_root(payload.output_root) / "packages" / token / "experiment1_release"
        try:
            verified = await run_in_threadpool(verify_export_publication, root, export_id)
        except ResearchExportError as exc:
            return research_export_error_response(exc)
        if not sys.platform.startswith("win"):
            return JSONResponse(status_code=400, content={"error": "Explorer reveal is available on Windows only"})
        try:
            subprocess.Popen(["explorer.exe", str(verified["root"])])
        except OSError:
            return JSONResponse(status_code=500, content={"error": "Could not open Explorer"})
        return {"status": "opened", "export_id": export_id}

    @app.delete("/api/research-exports/{export_id}")
    async def delete_research_export(export_id: str, output_root: str = ".releases"):
        try:
            return await run_in_threadpool(
                cleanup_export_publication,
                research_export_output_root(output_root),
                export_id,
            )
        except ResearchExportError as exc:
            return research_export_error_response(exc)

    def make_analysis_progress_emitter(experiment_extraction_id: str):
        loop = asyncio.get_running_loop()

        def emit_progress(event: dict) -> None:
            payload = {
                "type": "analysis_progress",
                "experiment_extraction_id": experiment_extraction_id,
                **event,
            }
            asyncio.run_coroutine_threadsafe(ws_mgr.broadcast(json.dumps(payload)), loop)

        return emit_progress

    @app.post("/api/research-provenance/analyses")
    async def create_ordinary_analysis(payload: OrdinaryAnalysisPayload):
        try:
            result = await run_in_threadpool(
                analyze_ordinary_experiment,
                payload.dataset_id,
                AnalysisConfig(
                    data_root=state.attempt_registry.data_root,
                    analysis_policy_id=SCIENTIFIC_ANALYSIS_POLICY_ID,
                ),
                analysis_config_id=payload.analysis_config_id,
                feature_config_id=payload.feature_config_id,
                repeats_analysis_id=payload.repeats_analysis_id,
                progress=make_analysis_progress_emitter(payload.dataset_id),
            )
        except AnalysisError as exc:
            return analysis_error_response(exc)
        await broadcast_data_library_updated(
            "analysis_completed",
            dataset_id=payload.dataset_id,
            analysis_id=result.analysis_id,
        )
        return result.to_dict()

    @app.get("/api/analyses/{analysis_id}")
    async def read_analysis(analysis_id: str):
        try:
            return get_ordinary_analysis(
                state.attempt_registry.data_root, analysis_id
            )
        except AnalysisError as exc:
            return analysis_error_response(exc)

    def report_error_response(exc: ReportError) -> JSONResponse:
        status = 404 if exc.code in {"analysis_reference_missing", "report_not_found"} else 500 if exc.code == "report_publication_failure" else 409
        return JSONResponse(status_code=status, content=exc.to_dict())

    def make_report_progress_emitter(analysis_id: str):
        loop = asyncio.get_running_loop()

        def emit_progress(event: dict) -> None:
            payload = {"type": "report_progress", "analysis_id": analysis_id, **event}
            asyncio.run_coroutine_threadsafe(ws_mgr.broadcast(json.dumps(payload)), loop)

        return emit_progress

    @app.post("/api/research-provenance/reports")
    async def create_ordinary_report(payload: OrdinaryReportPayload):
        try:
            result = await run_in_threadpool(
                generate_ordinary_report,
                payload.analysis_id,
                OrdinaryReportConfig(
                    data_root=state.attempt_registry.data_root,
                    report_config_id=payload.report_config_id,
                    renderer_id=payload.renderer_id,
                    repeats_report_id=payload.repeats_report_id,
                    include_pdf=payload.include_pdf,
                ),
                progress=make_report_progress_emitter(payload.analysis_id),
            )
            response = get_ordinary_report(
                state.attempt_registry.data_root, result.report_id
            ) | {"outcome": result.outcome}
        except ReportError as exc:
            return report_error_response(exc)
        await broadcast_data_library_updated(
            "report_completed",
            analysis_id=payload.analysis_id,
            report_id=result.report_id,
        )
        return response

    @app.get("/api/research-provenance/analyses")
    async def read_ordinary_analyses():
        return {
            "schema_version": "experiment1_analysis_discovery.v1",
            "analyses": await run_in_threadpool(
                list_ordinary_analyses, state.attempt_registry.data_root
            ),
        }

    @app.get("/api/pipeline/stages")
    async def read_independent_pipeline_stages():
        return IndependentPipelineStages.catalog()

    @app.post("/api/pipeline/stages/{stage_name}")
    async def run_independent_pipeline_stage(
        stage_name: str, payload: IndependentStagePayload,
    ):
        if stage_name in {"generate_synthetic_source", "acquire_evidence", "finalize_run"}:
            try:
                manager = state.testing_campaigns.workspaces
                if stage_name == "generate_synthetic_source":
                    workspace_id = str(payload.config.get("workspace_id") or f"source-{uuid.uuid4().hex[:12]}").lower()
                    run_slot = int(payload.config.get("run_slot") or 1)
                    seed = int(payload.config.get("seed") or 20260716)
                    workspace = manager.create(workspace_id, {
                        "schema_version": "diagnostics_campaign_state.v1", "workspace_id": workspace_id,
                        "status": "running", "purpose": "PIPELINE_TEST",
                        "workflow_profile": "generate_synthetic_source.v1",
                        "production_eligibility": False, "preserved": True,
                    })
                    allocation = FrozenAllocationRuntime().execution_snapshot(run_slot, AcquisitionPurpose.PIPELINE_TEST)
                    ref = await run_in_threadpool(
                        publish_synthetic_source, workspace / "data", seed=seed, run_slot=run_slot,
                        sequence=[int(value) for value in allocation["flat_sequence"]],
                        clock_profile=payload.config.get("clock_profile"),
                        failure_profile=payload.config.get("failure_profile"),
                    )
                    conformance = await run_in_threadpool(conformance_summary, ref)
                    size = sum(path.stat().st_size for path in Path(ref.path).iterdir() if path.is_file())
                    output = {
                        **ref.to_dict(), "workspace_id": workspace_id, "workspace_path": str(workspace),
                        "seed": seed, "run_slot": run_slot, "component_profile": "physical_H1_H2_H3_common_mains_noise",
                        "clock_profile": load_replay_spec(ref)["sampling_clock"],
                        "failure_profile": load_replay_spec(ref)["failure_injection_profile"],
                        "expected_physical_frequencies_hz": sorted({
                            item["physical_frequency_hz"] for item in conformance["alias_coordinate_checks"]
                        }),
                        "publication_size_bytes": size, "conformance": conformance,
                        "creates_acquisition_attempt": False, "creates_run_bundle": False,
                    }
                    manager.save(workspace_id, {**manager.load(workspace_id), "status": "complete", "active_stage": "synthetic_source_sealed", "result": output})
                elif stage_name == "acquire_evidence":
                    source = verify_synthetic_source(SyntheticSourceRef(**payload.upstream_ref))
                    spec = load_replay_spec(source)
                    workspace_id = str(payload.config.get("workspace_id") or f"acquire-{uuid.uuid4().hex[:12]}").lower()
                    workspace = manager.create(workspace_id, {
                        "schema_version": "diagnostics_campaign_state.v1", "workspace_id": workspace_id,
                        "status": "running", "purpose": "PIPELINE_TEST",
                        "workflow_profile": "acquire_evidence.v1", "production_eligibility": False,
                        "preserved": True, "synthetic_source": source.to_dict(),
                    })
                    workflow = TestingWorkflowConfig(
                        profile_id="synthetic_single_run.v1",
                        clock_mode=ClockMode(str(payload.config.get("clock_mode") or "virtual")),
                        run_slot=int(spec["run_slot"]), seed=int(spec["seed"]), workspace_id=workspace_id,
                    )
                    # (Dry Run 3
                    # gap;) thread the Arm-bound
                    # config fingerprint the same way
                    # eeg.testing.service.TestingCampaignService does, so a
                    # Run acquired through this independent-stage route
                    # carries the same fingerprint as one acquired through
                    # the campaign harness -- absent (None) when no Arm
                    # session is frozen for this state, exactly the
                    # already-correct "never recorded" case.
                    current_arm_manifest = state.arm_manifest_store.current()
                    output = await execute_synthetic_single_run(
                        workspace, workflow, acquisition_only=True,
                        synthetic_source_ref=source.to_dict(),
                        config_fingerprint=(
                            current_arm_manifest.config_fingerprint
                            if current_arm_manifest is not None
                            else None
                        ),
                    )
                    manager.save(workspace_id, {**manager.load(workspace_id), "status": "complete", "active_stage": "awaiting_sd", "result": output})
                else:
                    acquisition = dict(payload.upstream_ref["acquisition_core"])
                    sd_source = dict(payload.upstream_ref["sd_source"])
                    output = await run_in_threadpool(
                        finalize_synthetic_acquisition,
                        Path(acquisition["workspace_path"]), acquisition, sd_source,
                        synchronization_policy=str(payload.config.get("synchronization_policy") or "D"),
                        # review S3: workspace_path comes from the request; the finalizer
                        # refuses a workspace whose data root is (or overlaps) the live data root.
                        # A registry without ``data_root`` falls back to the protocols base dir: the guard
                        # returns silently on None, so None must never reach it.
                        live_data_root=live_data_root_for(state),
                    )
                stage_status = StageStatus.COMPLETED
                result = StageExecutionResult(stage_name, stage_status, dict(payload.upstream_ref), output_ref=output)
                await broadcast_data_library_updated("independent_pipeline_stage_completed", stage=stage_name, stage_status=result.status.value)
                return JSONResponse(content=result.to_dict())
            except Exception as exc:
                result = StageExecutionResult(stage_name, StageStatus.BLOCKED, dict(payload.upstream_ref), reason_code=type(exc).__name__, message=str(exc))
                return JSONResponse(status_code=409, content=result.to_dict())
        result = await run_in_threadpool(
            IndependentPipelineStages(state.attempt_registry.data_root).execute,
            stage_name,
            payload.upstream_ref,
            payload.config,
        )
        response = result.to_dict()
        status_code = 409 if response["status"] == "blocked" else 500 if response["status"] == "failed" else 200
        if response["status"] == "completed":
            await broadcast_data_library_updated(
                "independent_pipeline_stage_completed",
                stage=stage_name,
                stage_status=response["status"],
            )
        return JSONResponse(status_code=status_code, content=response)

    @app.get("/api/reports/{report_id}/artifacts/{artifact_key}")
    async def read_report_artifact(report_id: str, artifact_key: str):
        try:
            report = get_ordinary_report(
                state.attempt_registry.data_root, report_id
            )
            item, path = resolve_report_artifact(report, artifact_key)
            headers = {
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": f'{item["disposition"]}; filename="{path.name}"',
            }
            if artifact_key == "report_html":
                # img-src data: only: report.html embeds its figures as data:image/png
                # rasters inside inline SVG (same rule as its meta policy, eeg/reports/html.py).
                headers["Content-Security-Policy"] = (
                    "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                    "font-src 'none'; connect-src 'none'; media-src 'none'; object-src 'none'; frame-src 'none'; "
                    "worker-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
                )
            return Response(content=path.read_bytes(), media_type=item["media_type"], headers=headers)
        except ReportError as exc:
            return report_error_response(exc)

    @app.get("/api/reports/{report_id}")
    async def read_report(report_id: str):
        try:
            return get_ordinary_report(
                state.attempt_registry.data_root, report_id
            )
        except ReportError as exc:
            return report_error_response(exc)

    @app.get("/api/reports")
    async def read_reports(analysis_id: str):
        try:
            return {
                "reports": list_ordinary_reports(
                    state.attempt_registry.data_root, analysis_id
                )
            }
        except ReportError as exc:
            return report_error_response(exc)
