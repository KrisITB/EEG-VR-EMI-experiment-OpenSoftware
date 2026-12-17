"""
EEG-VR EMI Control Backend
==========================
Application composition for board control, VR control, protocol execution, data
management, analysis, and static assets. Route implementations live in
dedicated ``eeg.routes_*`` modules.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from eeg.brainflow_native_log import configure_brainflow_native_log
from eeg.custom_logging import setup_logging
from eeg.static_files import NoCacheStaticFiles
from eeg.access_log import configure_access_log_filters
from eeg.app_runtime import AppState, EEGStreamService
from eeg.app_runtime.gc_log_probe import GcLogProbe
from eeg.app_runtime.loop_lag_probe import LoopLagProbe
from eeg.board import BOARD_ID, NUM_EEG_CHANNELS, SAMPLE_RATE
from eeg.acquisition.main_collection import enforce_main_collection_single_process
from eeg.contracts.study_state import StudyStateError
from eeg import allow_freeze, main_test_mode, tv_mode
from eeg.routes_arm import register_arm_routes
from eeg.routes_headset_placement import register_headset_placement_routes
from eeg.routes_board import register_board_routes
from eeg.routes_content import register_content_routes
from eeg.routes_data import register_data_routes
from eeg.routes_diagnostics import register_diagnostic_routes
from eeg.routes_diagnostics_calibration_qc import register_diagnostics_calibration_qc_routes
from eeg.routes_flightdeck_snapshot import register_flightdeck_snapshot_routes
from eeg.routes_devices import register_device_routes
from eeg.routes_campaign import register_campaign_routes
from eeg.routes_pair_state import register_pair_state_routes
from eeg.routes_morning_after import register_morning_after_routes
from eeg.routes_pre_run import register_pre_run_routes
from eeg.routes_protocols import register_protocol_routes
from eeg.routes_sandbox import register_sandbox_routes
from eeg.routes_run_page import register_run_page_routes
from eeg.routes_settings import register_settings_routes
from eeg.routes_testing import register_testing_routes
from eeg.routes_tv_analysis import register_tv_analysis_routes
from eeg.routes_ws import register_ws_routes
from vr.quest_control import CommandResult, QuestService
from vr.routes import register_vr_routes

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
setup_logging(log_level=LOG_LEVEL, log_dir="logs")
if "pytest" not in sys.modules:
    # BrainFlow's native board logger -> file (not the console); before any BoardShim use.
    configure_brainflow_native_log("logs")
logging.getLogger("watchfiles").setLevel(logging.WARNING)
logging.getLogger("watchfiles.main").setLevel(logging.WARNING)
configure_access_log_filters()
logger = logging.getLogger("eeg-vr-emi")

POLL_INTERVAL_S = 0.03
MAX_WS_CLIENTS = 10

# Main collection progression is process-local by design.  Supported
# production launch surfaces must remain exactly one application worker.
MAIN_COLLECTION_PROCESS_EVIDENCE = enforce_main_collection_single_process()

# Main test mode (PM pm160): read ONCE, here, before any store is opened. Refuses to start
# when the switch and the working directory disagree. Never changed while the server runs.
MAIN_TEST_MODE = main_test_mode.boot()
if MAIN_TEST_MODE.enabled:
    logger.warning("%s -- test root %s", main_test_mode.BANNER_TEXT, MAIN_TEST_MODE.root)
    # Item B3: the test-mode server reads card files from the test root's own drop zone.
    logger.warning("Main test mode: card files go in %s", main_test_mode.ensure_drop_zone(MAIN_TEST_MODE))
# pm224: the two start options, read ONCE here (``--tv-mode``, ``--allow-freeze``).
TV_MODE = tv_mode.boot()
ALLOW_FREEZE = allow_freeze.boot()
logger.info("Technical-validation mode: %s; freeze allowed: %s", "on" if TV_MODE else "off",
            "yes" if ALLOW_FREEZE else "no")


def _env_float(name: str, default: float, *, min_value: float, max_value: float) -> float:
    """
    Parse a float from an environment variable, clamping it to a specified range.

    Parameters
    ----------
    name : str
        The name of the environment variable to read.
    default : float
        The default value to return if the environment variable is not set or cannot be parsed.
    min_value : float
        The minimum allowed value (inclusive).
    max_value : float
        The maximum allowed value (inclusive).

    Returns
    -------
    float
        The parsed and clamped float value, or the default if parsing fails.
    """
    try:
        # Attempt to read and parse the environment variable as a float
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        # Fall back to the default if parsing fails
        return default
    # Clamp the value between min_value and max_value to ensure it's within safe bounds
    return max(min_value, min(max_value, value))


UI_DISPLAY_SAMPLE_RATE_HZ = _env_float(
    "EEG_UI_DISPLAY_SAMPLE_RATE_HZ",
    25.0,
    min_value=5.0,
    max_value=120.0,
)

state = AppState(
    display_sample_rate_hz=UI_DISPLAY_SAMPLE_RATE_HZ,
    poll_interval_s=POLL_INTERVAL_S,
    max_ws_clients=MAX_WS_CLIENTS,
)
bfm = state.bfm
ws_mgr = state.ws_mgr
# log-only event-loop lag probe (WARNING when the loop is held >= 0.5 s).
LOOP_LAG_PROBE = LoopLagProbe()
# log-only garbage-collection diagnostic (every full collection; process memory once a minute).
GC_LOG_PROBE = GcLogProbe()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Manage the lifespan of the FastAPI application.

    This async context manager runs startup code before the application
    starts receiving requests, and teardown code after it stops.

    Parameters
    ----------
    app : FastAPI
        The FastAPI application instance.

    Yields
    ------
    None
    """
    # Startup phase: Log that the server is starting
    logger.info(
        "EEG-VR EMI server starting on %s:%s",
        os.getenv("EEG_HOST", "0.0.0.0"),
        os.getenv("EEG_PORT", "8000"),
    )
    # this is the one LIVE server. It alone owns the shared headset marker:
    # a leftover "prepared" marker from a previous process is downgraded so the
    # operator must Connect (which restores the leftover first) before Arm; and
    # state.shutdown restores the headset on the way out.
    try:
        state.quest.preparation.downgrade_leftover()
    except Exception:  # pragma: no cover - startup must not fail on this
        logger.warning("Could not downgrade a leftover headset marker", exc_info=True)
    state.owns_headset = True
    # D-175: the boundary contact schedule moved to an append-only log. Convert the v1
    # file once HERE, before the port is bound (never lazily during a Run), and replay
    # the log into the module's cache. A refusal (corrupt v1, or a v1 written again by
    # an older build after the conversion) does not stop startup: every schedule reader
    # then refuses by name, which fails closed (block active; boundary_contact names
    # the way out, ``reconvert-after-rollback``).
    try:
        from eeg.protocol_execution import boundary_contact

        converted = boundary_contact.convert_legacy_schedule(state.protocols.base_dir)
        boundary_contact.warm_cache(state.protocols.base_dir)
        if converted is not None:
            logger.info("Boundary contact schedule log: converted from %s (sha256 %s)",
                        converted.get("file"), converted.get("sha256"))
    except Exception:  # noqa: BLE001 -- startup must not fail on this; the readers refuse by name
        logger.error("Boundary contact schedule could not be converted or read", exc_info=True)
    # the end-of-Run contact re-check is gone (reset the
    # board; the pair is recorded again). A re-check older code left waiting in the
    # boundary store becomes the "post_scan_not_valid" pair-repeat block (same
    # identity; the re-check is archived, never deleted), so nothing starts unpaused.
    # Idempotent; nothing here can stop startup.
    try:
        from eeg.protocol_execution import post_scan_not_valid

        migrated = post_scan_not_valid.migrate_waiting_recheck(state.protocols.base_dir)
        if migrated is not None:
            logger.warning(
                "End-of-Run contact re-check of %s replaced at startup by the pair-repeat block (%s)",
                migrated.get("blocked_after_run_id"), migrated.get("kind"),
            )
    except Exception:  # noqa: BLE001 -- startup must not fail on this; the store readers refuse by name
        logger.warning("Could not migrate a waiting end-of-Run re-check", exc_info=True)
    # PR E2: a Run a killed backend left RECORDING is ended ABORTED (kept on disk). No
    # conductor exists yet in this process, so nothing live can be touched. Never blocks startup.
    try:
        from eeg.research_provenance import acquire_backend_instance_lock

        # uvicorn runs this before it binds the port: only the process holding the data
        # folder's instance lock may abort stale attempts (held for the process lifetime).
        app.state.backend_instance_lock = acquire_backend_instance_lock(state.attempt_registry.data_root)
        if app.state.backend_instance_lock is None:
            logger.warning("another backend process holds the data folder; stale attempts not touched")
        else:
            state.attempt_registry.provenance.abort_stale_recording_attempts(
                "the backend stopped while this Run was recording (crash or kill); "
                "completed_at is the time of the restart"
            )
    except Exception:  # noqa: BLE001
        logger.warning("Could not end stale RECORDING attempts at startup", exc_info=True)
    # bind the application loop so a recording-integrity failure on a
    # writer thread can schedule the Run stop on it.
    state.bind_event_loop()
    # diagnostic only -- logs, never records or refuses anything.
    LOOP_LAG_PROBE.start()
    owns_gc_log_probe = GC_LOG_PROBE.start()
    try:
        # Yield control back to the FastAPI framework to run the app
        yield
        # Teardown phase: Log shutdown and ensure hardware/streams are released
        logger.info("Server shutting down - releasing board...")
        # the headset restore ("shutdown") runs inside state.shutdown, after
        # the Run/conductor stop and while the Quest service is still alive.
        await state.shutdown()
    finally:
        # Stopped last, so a held loop or a full collection during shutdown is still logged.
        if owns_gc_log_probe:
            GC_LOG_PROBE.stop()
        await LOOP_LAG_PROBE.stop()


app = FastAPI(title="EEG-VR EMI Control", version="1.0.1", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(_request: Request, exc: RequestValidationError):
    """input safety: answer a bad request with a plain 422.

    FastAPI's stock handler echoes the offending ``input`` back, and a JSON
    ``NaN``/``Infinity`` literal in it cannot be serialised, which turned a bad
    number into a 500. Keep only where / what / which rule failed, and never
    echo the input (also keeps 10 kB strings out of the response).
    """

    detail = [
        {"loc": [str(part) for part in error.get("loc", ())], "msg": str(error.get("msg", "")), "type": str(error.get("type", ""))}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


@app.exception_handler(StudyStateError)
async def _study_state_error_handler(_request: Request, exc: StudyStateError):
    """A study-state refusal is a 409 with its sentence.

    ``StudyStateError`` is raised when the study-state record cannot be used -- for
    example an unreadable record (``study_state_unreadable``) or one with another
    identity (``study_state_authority_mismatch``). Read routes that call
    ``status`` without their own ``try`` (purpose, study-state, main-run
    pre-run validation) answered a bare 500; they now answer 409 with the
    reason code and the plain sentence, the same body the transition route already
    returns. A valid record never raises, so no route changes for it.
    """

    return JSONResponse(status_code=409, content=exc.to_dict())

register_content_routes(app, state)
register_device_routes(app, state)
register_board_routes(app, state, bfm, ws_mgr)
register_protocol_routes(app, state, bfm, ws_mgr)
register_pair_state_routes(app, state, bfm, ws_mgr)
register_morning_after_routes(app, state, bfm, ws_mgr)
register_campaign_routes(app, state, bfm, ws_mgr)
register_pre_run_routes(app, state, bfm)
register_run_page_routes(app, state, bfm)
register_arm_routes(app, state, bfm)
register_headset_placement_routes(app, state)
register_data_routes(app, state, bfm, ws_mgr)
register_tv_analysis_routes(app, state, ws_mgr)
register_diagnostic_routes(app, state)
register_diagnostics_calibration_qc_routes(app, state, bfm)
register_flightdeck_snapshot_routes(app, state)
register_sandbox_routes(app, state, bfm, ws_mgr)
register_settings_routes(app, state)
register_testing_routes(app, state)
register_vr_routes(app, state, bfm)
register_ws_routes(app, state, bfm, ws_mgr)


@app.get("/api/server/mode")
async def server_mode():
    """Main test mode as chosen at server start (read-only; no route sets it)."""

    return {
        **MAIN_TEST_MODE.to_status(),
        "tv_mode": tv_mode.enabled(),
        "freeze_allowed": allow_freeze.enabled(),
    }

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(exist_ok=True)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """
    Serve the favicon for the application.

    Returns
    -------
    FileResponse
        A response containing the SVG favicon file.
    """
    # Return the static favicon file with the correct SVG MIME type
    return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")


@app.api_route(
    "/api/{unmatched_path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    include_in_schema=False,
)
async def unknown_api_route(unmatched_path: str):
    """Keep unknown API requests out of the root static-file mount."""

    return JSONResponse(
        status_code=404,
        content={"detail": "API route not found", "path": f"/api/{unmatched_path}"},
    )


# no-cache + content-versioned VR scripts: a browser never runs a stale cached script.
app.mount("/", NoCacheStaticFiles(directory=str(STATIC_DIR), html=True), name="static")

__all__ = [
    "app",
    "bfm",
    "state",
    "CommandResult",
    "QuestService",
    "EEGStreamService",
    "BOARD_ID",
    "NUM_EEG_CHANNELS",
    "SAMPLE_RATE",
    "time",
]

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host=os.getenv("EEG_HOST", "0.0.0.0"),
        port=int(os.getenv("EEG_PORT", "8000")),
        reload=False,
        workers=1,
        log_level="info",
    )
