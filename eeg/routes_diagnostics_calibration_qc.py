"""Diagnostics -> Operational-QC live-capture routes
The operational-QC threshold capture route
(``POST /api/pre-run/hardware-system-test/qc-thresholds``) existed but no
route ever produced the ``operational_qc_sample.v1`` file it consumes.

retired ``POST /api/diagnostics/calibration/measure`` (the seven-change
boundary-calibration measurement) together with the boundary-calibration gate
and record it fed; only the two operational-QC routes below remain.

Two routes:

- ``POST /api/diagnostics/operational-qc/record-sample`` -- a bounded live
  raw-board capture plus the single ping-group sync-pulse capture, written as
  an ``operational_qc_sample.v1`` file (``"sync_pulses": false`` writes
  ``sync: None`` instead; sync anchors are never fabricated).
- ``POST /api/diagnostics/operational-qc/capture-thresholds`` -- a
  convenience that runs the capture above and returns the
  fifteen configured values (rows 1-15 of the sixteen quality limits), still unapproved. A sample the writer cannot fit is
  reported as a 409 naming the reason, never silently swallowed.

** (BLOCKER).** ``capture-thresholds`` writes
``config/study_config.yaml`` only when the sample's own
``sync_provenance.hardware_verified`` -- COMPUTED at capture (real
hardware, >=5 matched pings, |drift| <= 2,000 ppm) -- is literally ``true``. Otherwise it
returns 409, keeps the sample file as evidence (its path is in the error),
and never calls the config writer. ``record-sample`` (and that 409) carry a
``derived_not_applied`` block: the fifteen configured values (rows 1-15 of the sixteen quality limits)
``derive_operational_qc_thresholds_from_sample`` derives from the written
sample plus each scale's fitted drift in ppm, labelled "derived, not
applied, sync not hardware-verified" -- computed, never written anywhere.

**Hardware session 5.** Both live captures used to
call ``board.get_board_data`` themselves while the server's stream loop
was draining the same consuming BrainFlow buffer every 30 ms, so they got
0 samples on the real board. Each capture now reads through
``eeg.acquisition.stream_tap.live_capture_source`` -- a copy of what the
stream loop drains (``state.stream``) -- and the two operational-QC routes
drive the live sync-pulse driver through
``eeg.acquisition.brainflow_session_sync_adapter.BrainFlowSessionSyncProbeAdapter``,
which sends ``<``/``>`` through the BrainFlow session that owns the serial
port (never a second serial handle) and reads the C3/C5 responses from
another stream tap. ``record-sample`` accepts ``"sync_pulses": false`` to
write the old ``sync: None`` sample without pulsing the board.

Every device-source refusal reuses ``eeg.routes_pre_run.device_sources``
-- the one place this codebase already reads (eeg_source, quest_source) --
rather than a second, independently-maintained detector.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import Body
from fastapi.responses import JSONResponse

from eeg.acquisition.brainflow_session_sync_adapter import (
    BrainFlowSessionSyncError,
    BrainFlowSessionSyncProbeAdapter,
)
from eeg.acquisition.live_sync_pulse_driver import LiveSyncPulseDriverError
from eeg.acquisition.operational_qc_live_sample import (
    OperationalQCLiveCaptureError,
    record_live_operational_qc_sample,
)
from eeg.acquisition.stream_tap import live_capture_source, stream_is_polling
from eeg.hardware_system_test_qc import (
    HardwareSystemTestQCError,
    capture_hardware_qc_thresholds,
)
from eeg.operational_qc.contact_then_record import run_contact_then_record
from eeg.operational_qc.qc_record import (
    OperationalQCRecordError,
    derive_operational_qc_thresholds_from_sample,
    fit_operational_qc_sample_sync,
    live_device_identity,
)
from eeg.pre_run_refusal_log import log_pre_run_refusals
from eeg.routes_pre_run import device_sources
from vr.immersive_check_routes import headset_run_active_reason
from eeg.study_config import (
    StudyConfigError,
    load as load_study_config,
    quality_limits_recording_s,
)

#: Inter-pulse sleep handed to the sync-pulse driver (``None`` = its real
#: ``asyncio.sleep``). A module attribute so route tests can shorten the
#: 120 s (60 pings x 2 s) clock-check span; production never sets it.
_SYNC_PULSE_SLEEP = None


#: labels on the no-write derived-values block.
DERIVED_NOT_APPLIED_LABEL = "derived, not applied"
DERIVED_NOT_APPLIED_UNVERIFIED_LABEL = "derived, not applied, sync not hardware-verified"

#: `fit_operational_qc_sample_sync`'s
#: per-scale dict now carries "sync verified" verdict and the
#: dropped-reply count alongside the original float measurements -- neither
#: is a plain float/int, so ``_derived_not_applied`` casts each key to its
#: own real type instead of a blanket float-unless-anchor_count rule.
_INT_SYNC_FIT_KEYS = frozenset({"anchor_count", "dropped_outside_window_count"})
_PASSTHROUGH_SYNC_FIT_KEYS = frozenset({"sync_verified", "sync_verified_reason", "excluded_halved_pulses"})


def _sync_hardware_verified(sample: Any) -> bool:
    """True only when the sample's own sync provenance says, literally,
    ``hardware_verified: true``. Anything else -- ``False``, missing, no
    provenance at all -- is unverified."""

    provenance = sample.get("sync_provenance") if isinstance(sample, dict) else None
    return isinstance(provenance, dict) and provenance.get("hardware_verified") is True


def _capture_sync_verdict(sample: dict) -> dict[str, Any]:
    """Return the already-computed per-scale sync facts for the capture UI.

    The values come from the same canonical fitter used by the threshold
    writer. ``hardware_verified`` is the sample's device-provenance fact
    drift, anchor count, and reason are reported for the one ping group
 instead of being collapsed into a client-invented label.
    """

    fit = fit_operational_qc_sample_sync(sample)
    return {
        "hardware_verified": _sync_hardware_verified(sample),
        "drift_ppm": {
            scale: values["drift_ppm"] for scale, values in fit.items()
        },
        "anchor_count": {
            scale: values["anchor_count"] for scale, values in fit.items()
        },
        "reason": {
            scale: values["sync_verified_reason"] for scale, values in fit.items()
        },
    }


def _derived_not_applied(sample: dict) -> dict:
    """the fifteen configured values (rows 1-15 of the sixteen quality limits)
    :func:`derive_operational_qc_thresholds_from_sample` derives from the
    just-written sample, plus each scale's fitted drift in ppm -- for
    inspection only. Pure: writes nothing, never touches
    ``config/study_config.yaml``. A correct board-time decode shows about
    0 ppm; the doubled Daisy AUX sum shows about -500,000 ppm."""

    verified = _sync_hardware_verified(sample)
    block: dict[str, Any] = {
        "label": DERIVED_NOT_APPLIED_LABEL if verified else DERIVED_NOT_APPLIED_UNVERIFIED_LABEL,
        "applied_to_config": False,
        "sync_hardware_verified": verified,
        "thresholds": None,
        "derivations": None,
        "fitted_drift_ppm": None,
        "sync_fit": None,
        "sync_verified": None,
        "error": None,
    }
    if sample.get("sync") is None:
        block["error"] = (
            "no sync pulses were captured for this sample (sync_pulses=false) "
            "-- nothing can be derived from it"
        )
        return block
    try:
        fit = fit_operational_qc_sample_sync(sample)
        derived = derive_operational_qc_thresholds_from_sample(sample)
    except OperationalQCRecordError as exc:
        block["error"] = f"the sample's sync pulses could not be fit: {exc}"
        return block
    sync_fit = {
        scale: {
            key: (
                value if key in _PASSTHROUGH_SYNC_FIT_KEYS
                else int(value) if key in _INT_SYNC_FIT_KEYS
                else float(value)
            )
            for key, value in values.items()
        }
        for scale, values in fit.items()
    }
    block.update(
        thresholds=dict(derived["thresholds"]),
        derivations=dict(derived["derivations"]),
        fitted_drift_ppm={scale: values["drift_ppm"] for scale, values in sync_fit.items()},
        sync_fit=sync_fit,
        #: real "sync verified" verdict, per scale -- what the asked for on the Pre-run/thresholds-capture UI (not
        #: ``sync_hardware_verified`` above, which is the sample's own
        #: device-provenance flag, a different, older concept).
        sync_verified={scale: values["sync_verified"] for scale, values in sync_fit.items()},
    )
    return block


def _session_sync_probe_adapter(bfm, stream):
    """The real-board sync-pulse adapter: commands through the owning
    BrainFlow session, responses from a stream tap. Its tap is released by
    ``adapter.release``."""

    if stream is None or not stream_is_polling(stream):
        raise BrainFlowSessionSyncError(
            "sync pulses need the live EEG stream running -- start streaming first"
        )
    tap = stream.open_raw_tap(label="operational_qc_sync_pulses")
    try:
        adapter = BrainFlowSessionSyncProbeAdapter(bfm, tap)
    except Exception:
        stream.close_raw_tap(tap)
        raise
    adapter.release = lambda: stream.close_raw_tap(tap)
    return adapter


#: Factory for the sync-pulse ``ProbeAdapter`` (module attribute so route
#: tests can substitute the emulator adapter).
_SYNC_PROBE_ADAPTER_FACTORY = _session_sync_probe_adapter


def _both_hardware_refusal(state) -> JSONResponse | None:
    eeg_source, quest_source = device_sources(state)
    if eeg_source == "hardware" and quest_source == "hardware":
        return None
    return JSONResponse(
        status_code=409,
        content={
            "error": (
                "This diagnostics capture requires both the EEG and Quest "
                "sources to be real hardware right now "
                f"(eeg={eeg_source!r}, quest={quest_source!r})."
            )
        },
    )


async def _capture_operational_qc_sample(
    state, bfm, duration_s: float, *, device_identity: dict, with_sync: bool
):
    """One operational-QC capture: the raw window read through a stream
    tap, then (``with_sync``) the single ping group through the
    session-shared adapter. Returns the writer's result dict, or a 409
    ``JSONResponse`` naming why nothing was written."""

    busy = (
        "An operational-QC capture is already running"
        if getattr(bfm, "_operational_qc_capture_running", False)
        else "An impedance check is currently using the board"
        if getattr(bfm, "_impedance_running", False)
        else None
    )
    if busy is not None:
        return JSONResponse(
            status_code=409,
            content={"error": f"{busy} -- wait for it to finish first."},
        )

    stream = getattr(state, "stream", None)
    bfm._operational_qc_capture_running = True
    probe_adapter = None
    try:
        if with_sync:
            try:
                probe_adapter = _SYNC_PROBE_ADAPTER_FACTORY(bfm, stream)
            except LiveSyncPulseDriverError as exc:
                return JSONResponse(status_code=409, content={"error": str(exc)})
        with live_capture_source(bfm, stream, label="operational_qc_raw") as source:
            return await record_live_operational_qc_sample(
                source,
                duration_s=duration_s,
                device_identity=device_identity,
                active_source="hardware",
                probe_adapter=probe_adapter,
                sync_pulse_sleep=_SYNC_PULSE_SLEEP,
            )
    except OperationalQCLiveCaptureError as exc:
        return JSONResponse(status_code=409, content={"error": str(exc)})
    finally:
        release = getattr(probe_adapter, "release", None)
        if callable(release):
            release()
        bfm._operational_qc_capture_running = False


def _json_body(response: JSONResponse) -> dict:
    return json.loads(response.body)


_CAMPAIGN_NAMES = {"hardware_system_test": "hardware system test campaign", "main": "Main collection"}


def _paused_campaign_purpose(state) -> str | None:
    """Purpose of a campaign that is active but NOT running (paused), else None. Never raises."""
    try:
        purpose_fn = getattr(state, "campaign_active_purpose", None)
        purpose = purpose_fn() if callable(purpose_fn) else None
        live_fn = getattr(state, "campaign_run_live", None)
        live = bool(live_fn()) if callable(live_fn) else False
    except Exception:  # noqa: BLE001 -- wording only; the refusal itself stands
        return None
    return str(purpose) if purpose and not live else None


async def run_quality_limits_capture(state, bfm) -> tuple[int, dict]:
    """the ONE operation that writes the quality-limits record.

    Used by BOTH writers of that record -- ``POST /api/diagnostics/
    operational-qc/capture-thresholds`` and ``POST /api/pre-run/
    hardware-system-test/qc-thresholds`` -- so neither can accept an earlier
    contact record. Returns ``(http_status, body)``.
    """

    # Review: this press drives the headset (immersive contact/recording)
    # so it must not run while a protocol Run, campaign or sandbox is active.
    active_reason = headset_run_active_reason(state)
    if active_reason is not None:
        body = {
            "error": (
                "A protocol run, campaign or sandbox session is active; the "
                "quality-limits recording cannot run now."
            ),
            "reason": "run_active",
            "detail": active_reason,
            "recorded": False,
            "limits_written": False,
        }
        paused = _paused_campaign_purpose(state)
        if paused is not None:
            # Session 13d: name the paused campaign and the fix (additive field).
            body["error"] = (
                f"The {_CAMPAIGN_NAMES.get(paused, paused)} is paused; the quality-limits "
                "recording cannot run now. End campaign or Resume first."
            )
            body["paused_campaign"] = paused
        return 409, body

    refusal = _both_hardware_refusal(state)
    if refusal is not None:
        return refusal.status_code, _json_body(refusal)

    # (operator) the quality-limits recording
    # length is the frozen configuration value (30 s). The server alone
    # decides it; any ``duration_s`` a client sends is ignored.
    try:
        duration_s = quality_limits_recording_s(load_study_config())
    except (StudyConfigError, KeyError, TypeError, ValueError) as exc:
        return 409, {
            "error": (
                "The quality-limits recording length could not be read from "
                f"the study configuration: {exc}"
            )
        }

    device_identity = live_device_identity(state, bfm)

    async def _record(contact_identity: dict) -> tuple[int, dict]:
        sample_result = await _capture_operational_qc_sample(
            state, bfm, duration_s, device_identity=device_identity, with_sync=True
        )
        if isinstance(sample_result, JSONResponse):
            return sample_result.status_code, _json_body(sample_result)

        #  (BLOCKER) fail closed. the clock
        # check is trusted only when COMPUTED so from the sample's own ping
        # group (real hardware source, >=5 matched pings, |drift| <=
        # 2,000 ppm). Otherwise (for instance a doubled Daisy AUX decode,
        # ~-500,000 ppm drift, whose ceiling passes anything) the sample is
        # kept as evidence and its derived values are returned, but NOTHING
        # reaches the config writer.
        if not _sync_hardware_verified(sample_result["sample"]):
            return 409, {
                "error": (
                    "QC thresholds were NOT written to config/study_config.yaml: "
                    "this sample's sync-pulse board-time decode is not "
                    "hardware-verified (sync_provenance.hardware_verified is "
                    "not true), so its fitted clock drift cannot be trusted "
                    "as a QC ceiling. The sample itself was kept as evidence "
                    f"at {sample_result['path']}; the values derived from it "
                    "are returned under 'derived_not_applied' for inspection "
                    "only."
                ),
                "sample_path": sample_result["path"],
                "sample_digest": sample_result["digest"],
                "derived_not_applied": _derived_not_applied(sample_result["sample"]),
            }

        try:
            record_result = capture_hardware_qc_thresholds(
                sample_result["path"],
                live_identity=device_identity,
                contact_record=contact_identity,
            )
        except HardwareSystemTestQCError as exc:
            # The writer refused the sample (for example a sync block that
            # could not be fit) -- reported honestly with the sample's own
            # path, never swallowed.
            return 409, {
                "error": str(exc),
                "sample_path": sample_result["path"],
                "sample_digest": sample_result["digest"],
            }
        return 200, {
            "path": record_result["path"],
            "digest": record_result["digest"],
            "thresholds": record_result["record"]["thresholds"],
            "sync_verdict": _capture_sync_verdict(sample_result["sample"]),
            "approval_state": "recorded, not approved",
            "duration_s": duration_s,
        }

    return await run_contact_then_record(
        state,
        bfm,
        recording_duration_s=duration_s,
        record_fn=_record,
        stream=getattr(state, "stream", None),
    )


def register_diagnostics_calibration_qc_routes(app, state, bfm) -> None:
    @app.post("/api/diagnostics/operational-qc/record-sample")
    async def record_operational_qc_sample(payload: dict = Body(default={})):
        refusal = _both_hardware_refusal(state)
        if refusal is not None:
            return refusal

        duration_s = payload.get("duration_s")
        if duration_s is None:
            return JSONResponse(
                status_code=422,
                content={
                    "error": (
                        "'duration_s' is required -- no existing operational-QC "
                        "capture-duration configuration exists to default from."
                    )
                },
            )
        try:
            duration_s = float(duration_s)
        except (TypeError, ValueError):
            return JSONResponse(
                status_code=422, content={"error": "'duration_s' must be numeric"}
            )

        device_identity = live_device_identity(state, bfm)
        result = await _capture_operational_qc_sample(
            state,
            bfm,
            duration_s,
            device_identity=device_identity,
            with_sync=bool(payload.get("sync_pulses", True)),
        )
        if isinstance(result, JSONResponse):
            return result
        return {
            "path": result["path"],
            "digest": result["digest"],
            "derived_not_applied": _derived_not_applied(result["sample"]),
        }

    @app.post("/api/diagnostics/operational-qc/capture-thresholds")
    @log_pre_run_refusals("Quality-limits capture", "POST /api/diagnostics/operational-qc/capture-thresholds")
    async def capture_operational_qc_thresholds(payload: dict = Body(default={})):
        # one press = one server-side operation (fresh 16-channel
        # contact check -> verdict -> 30 s recording + limits). The same
        # function serves ``POST /api/pre-run/hardware-system-test/qc-thresholds``.
        status, body = await run_quality_limits_capture(state, bfm)
        return JSONResponse(status_code=status, content=body) if status != 200 else body


__all__ = ["register_diagnostics_calibration_qc_routes", "run_quality_limits_capture"]
