"""Live, bounded capture of a raw board window for
``eeg.operational_qc.qc_record``'s ``operational_qc_sample.v1`` format
(: "quality-threshold capture on the real rig").

**What this module closes, and what it does not (flagged, not invented --
this role's mandate, ``CLAUDE.md`` section 2 rule 2).** Nothing in this
codebase, before this module, ever called BrainFlow's own
``get_board_data`` to record a live ``operational_qc_sample.v1`` file --
``eeg.operational_qc.qc_record.write_operational_qc_thresholds_record``
always read an already-recorded file from disk. This module is the live
capture side: a bounded (``duration_s``), board-interface-only read of the
current real board (the same ``board_manager.board.get_board_data``
primitive the retired seven-change collector used), written
as a genuine ``operational_qc_sample.v1`` document.

**The gap this module does NOT close.**
:func:`eeg.operational_qc.qc_record.derive_operational_qc_thresholds_from_sample`
requires the sample's own ``sync.clock_check`` block (legacy
samples carry ``sync.drill``/``sync.baseline``, of which only the
long ``baseline`` scale is read) -- a
list of host-side ``commands`` (a sync-pulse event's own host send time)
matched against board-side ``packets`` (a board-time-stamped receive
event), fit through ``eeg.acquisition.board_time.match_sync_pulses``/
``fit_host_board_affine`` to derive the fifteen configured values (rows 1-15 of the sixteen quality limits) (drift,
residual statistics, anchor count/span). **No live sync-pulse command
driver -- something that issues a host-timestamped command and correlates
it against a board-time-stamped response packet -- exists anywhere in this
codebase today** (checked ``eeg/board.py``, ``eeg/cyton_settings.py``,
``eeg/acquisition/board_time.py`` itself, and every existing test fixture
for ``operational_qc_sample.v1`` -- every one of them, including
``tests/test_aud15_03_qc_record.py``'s own ``_make_sync_sample``, hand-
constructs synthetic ``sync`` data rather than deriving it from a live
capture). Building that driver is a genuinely separate, larger piece of
infrastructure -- not a board-interface read, but a live-timed protocol
between the host and the board's own command/response cycle -- and this
role's mandate treats fabricating ``sync`` data to
paper over that gap (writing synthetic anchors under a `source:
technical_validation` label that claims it came from a real sync-pulse
capture) as exactly the kind of artifact/evidence-integrity problem it
must flag, not build.

**What this module writes instead.** A genuine, honest
``operational_qc_sample.v1`` document: ``schema``, ``active_source``
(always ``"hardware"`` -- this module refuses an emulator source outright,
see :func:`record_live_operational_qc_sample`), ``device_identity``
(:func:`eeg.operational_qc.qc_record.live_device_identity`'s own shape,
reused rather than re-derived), and ``sync`` -- ``None`` when no
``probe_adapter`` is supplied (present and explicitly null, never omitted,
so a reader can tell "no sync capture was attempted" apart from "the field
is simply missing" -- a malformed document in the schema this module itself
follows), or a genuine ``{"clock_check": {...}}`` block when
one is. The document also carries a ``raw_capture`` block (``duration_s``,
``captured_at``, ``sample_count``, ``channel_count``) as honest provenance
of what WAS captured -- a bounded, real board read, timestamped and bounded
exactly as it happened, never padded or fabricated
(:class:`OperationalQCLiveCaptureError` if the board delivers fewer samples
than the requested window implies, the same refuse-rather-than-fabricate
convention of the earlier live collectors).

**The sync-pulse driver gap is now closed**:
``eeg.acquisition.live_sync_pulse_driver.capture_clock_check_sync``
issues the documented ``b"<"`` sync-pulse command through an
``eeg.testing.cyton_aux_probe.ProbeAdapter`` and reads back each command's
board-time-stamped C5 response, building the exact ``commands``/``packets``
shape ``eeg.acquisition.board_time.match_sync_pulses``/
``fit_host_board_affine`` already expect (both UNCHANGED, black-box). Pass
``probe_adapter=`` to :func:`record_live_operational_qc_sample` to use it --
omit it (the default) and the document still honestly writes ``sync: None``,
unchanged from before this round. **This round's dispatch tested the driver
only against ``emulators.cyton_aux_probe_adapter.EmulatedCytonAuxProbeAdapter``**
-- whether a real-hardware ``ProbeAdapter`` (raw serial) can share the same
physical Cyton connection concurrently with the BrainFlow session this
module already reads raw-AUX windows through is a genuinely separate
hardware-session question, not answered or assumed here.

**Hardware session 5 -- where the rows come.** On the
real rig this module used to call ``board.get_board_data`` itself while
the server's own stream loop was draining the same consuming BrainFlow ring
buffer every 30 ms, so a 60 s window came back with 0 samples. The route now
hands this function an ``eeg.acquisition.stream_tap.TappedBoardManager``
while the stream loop is polling, so ``_drain_raw`` below reads a copy of
what the loop drained -- the same call, a single reader. A window short by
the few samples still in flight is topped up for at most
:data:`DEFAULT_SHORTFALL_GRACE_S`
seconds; a window that is still short is refused exactly as before.

Calling :func:`eeg.operational_qc.qc_record.derive_operational_qc_thresholds_from_sample`
(or, downstream, ``eeg.hardware_system_test_qc.capture_hardware_qc_thresholds``)
on a sample this module writes without a ``probe_adapter`` will honestly
refuse (``operational QC sample 'sync' must carry a 'clock_check' block``) -- an accurate reflection of the no-adapter path, not a bug in
either module.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from eeg.acquisition.live_sync_pulse_driver import (
    CLOCK_CHECK_LABEL,
    LiveSyncPulseDriverError,
    capture_clock_check_sync,
)
from eeg.acquisition.board_time import evaluate_clock_check_trust
from eeg.acquisition.stream_tap import RawStreamTapInterrupted
from eeg.acquisition.sync_pulse_classification import classify_sync_pulses
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.operational_qc.qc_record import SAMPLE_SCHEMA_ID
from eeg.testing.cyton_aux_probe import ProbeAdapter

DEFAULT_SAMPLE_ROOT = Path("data") / "operational_qc" / "live_samples"
#: Hardware session 5: how long a capture keeps reading
#: after its nominal window when the stream has not yet delivered the
#: ``round(duration * fs)`` samples the window needs. A stream read through
#: the server's poll loop (``eeg.acquisition.stream_tap``) lands in ~30 ms
#: batches, so a window ending mid-batch is routinely a few samples short
#: of its nominal count. This is an operational wait for samples the board
#: is still delivering -- the sample-count requirement itself, and the
#: refusal when it is not met, are unchanged. Bounded; never open-ended.
#: (Moved here from the retired ``d27v3_live_collector``.)
DEFAULT_SHORTFALL_GRACE_S = 1.0
_TOPUP_STEP_S = 0.05

#:  the window's per-sample, per-channel EEG is
#: kept in a sidecar file next to the sample so a later press can compare its
#: first seconds with the rest. Bounded: a window longer than this is not
#: retained (recorded as ``retained: false`` with the reason, never silently).
#: 120 s x 16 ch x 250 Hz x 8 B = 3.8 MB at most.
MAX_RETAINED_DURATION_S = 120.0
RETAINED_EEG_SUFFIX = ".raw_eeg.npz"


class OperationalQCLiveCaptureError(RuntimeError):
    """Raised when a live operational-QC sample cannot honestly be
    captured or written (never padded, never fabricated)."""


async def _drain_raw(board_manager: Any) -> np.ndarray:
    """The board-interface-uniform drain primitive, never a second,
    independently-written drain call. Defined at the function-body level so
    this module has no import-time dependency on a sibling module's
    private helper; the two are kept in sync by both calling exactly
    ``board_manager.board.get_board_data`` and nothing else."""

    board = getattr(board_manager, "board", None)
    if board is None:
        raise OperationalQCLiveCaptureError("board_manager.board is not connected")
    try:
        raw = board.get_board_data()
    except RawStreamTapInterrupted as exc:
        raise OperationalQCLiveCaptureError(str(exc)) from exc
    array = np.asarray(raw)
    if array.ndim != 2:
        raise OperationalQCLiveCaptureError(
            f"get_board_data() returned an unexpected shape {array.shape!r}"
        )
    return array


async def _drain_count_at_least(
    board_manager: Any, *, expected: int, sleeper, grace_s: float
) -> tuple[int, float, list[np.ndarray]]:
    """Drain once; if short of ``expected``, keep draining for at most
    ``grace_s`` seconds (bounded by wall clock and step count). Returns the
    total sample count drained -- never padded -- and the seconds spent
    topping up after the first drain (recorded as metadata
    only; no estimator reads it). The drained arrays are returned too
    (retained as evidence, never altered)."""

    first = await _drain_raw(board_manager)
    chunks = [first]
    count = int(first.shape[1])
    topup_started = time.monotonic()
    deadline = topup_started + max(0.0, float(grace_s))
    for _ in range(int(math.ceil(max(0.0, float(grace_s)) / _TOPUP_STEP_S))):
        if count >= expected or time.monotonic() >= deadline:
            break
        await sleeper(_TOPUP_STEP_S)
        more = await _drain_raw(board_manager)
        chunks.append(more)
        count += int(more.shape[1])
    return count, round(time.monotonic() - topup_started, 6), chunks


def _retain_eeg(
    chunks: list[np.ndarray],
    *,
    eeg_rows: list[int],
    sample_rate_hz: float,
    duration_s: float,
    sidecar: Path,
) -> dict[str, Any]:
    """Write the EEG rows of the drained window to ``sidecar`` (float64
    ``[channel, sample]``, lossless) and return the record block naming it
    with its sha256. Over-long windows are not retained, and say so."""

    if duration_s > MAX_RETAINED_DURATION_S:
        return {
            "retained": False,
            "reason": (
                f"window {duration_s:g} s exceeds the {MAX_RETAINED_DURATION_S:g} s "
                "retention bound"
            ),
        }
    usable = [c for c in chunks if c.ndim == 2 and c.shape[1] > 0]
    if not usable:
        return {"retained": False, "reason": "no samples were drained"}
    full = np.concatenate(usable, axis=1)
    rows = [int(r) for r in eeg_rows if 0 <= int(r) < full.shape[0]]
    if not rows:
        return {"retained": False, "reason": "no EEG channel rows resolvable"}
    data = np.ascontiguousarray(full[rows, :], dtype=np.float64)
    np.savez_compressed(sidecar, eeg=data)
    payload = sidecar.read_bytes()
    return {
        "retained": True,
        "file": sidecar.name,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "bytes": len(payload),
        "dtype": "float64",
        "layout": "npz key 'eeg': [channel, sample], board units as drained",
        "shape": [int(data.shape[0]), int(data.shape[1])],
        "board_rows": rows,
        "sample_rate_hz": float(sample_rate_hz),
    }


def load_retained_eeg(path: str | Path, *, expected_sha256: str) -> np.ndarray:
    """Load a retained window, refusing a file whose bytes do not match the
    digest in the sample record."""

    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise OperationalQCLiveCaptureError(
            f"retained EEG file {Path(path).name} does not match its recorded sha256"
        )
    import io

    with np.load(io.BytesIO(raw)) as archive:
        return np.asarray(archive["eeg"])


def first_vs_rest_summary(
    data: np.ndarray, *, sample_rate_hz: float, head_s: float = 2.0
) -> dict[str, Any]:
    """Per channel RMS (about the mean) and peak-to-peak of the first
    ``head_s`` seconds versus the remainder. Report-only: it changes no
    threshold and writes nothing."""

    head_n = int(round(float(head_s) * float(sample_rate_hz)))
    if data.ndim != 2 or not (0 < head_n < data.shape[1]):
        raise OperationalQCLiveCaptureError("window too short to split into first/rest")

    def _stats(block: np.ndarray) -> tuple[float, float]:
        centred = block - block.mean()
        return float(np.sqrt(np.mean(centred**2))), float(block.max() - block.min())

    channels: dict[str, Any] = {}
    for index in range(data.shape[0]):
        first_rms, first_ptp = _stats(data[index, :head_n])
        rest_rms, rest_ptp = _stats(data[index, head_n:])
        channels[f"CH{index + 1:02d}"] = {
            "first_rms": first_rms, "rest_rms": rest_rms,
            "first_ptp": first_ptp, "rest_ptp": rest_ptp,
        }
    return {
        "head_s": float(head_s),
        "head_samples": head_n,
        "rest_samples": int(data.shape[1] - head_n),
        "channels": channels,
    }


async def record_live_operational_qc_sample(
    board_manager: Any,
    *,
    duration_s: float,
    device_identity: Mapping[str, Any],
    active_source: str,
    out_dir: str | Path = DEFAULT_SAMPLE_ROOT,
    sleep=None,
    probe_adapter: ProbeAdapter | None = None,
    sync_pulse_sleep=None,
    shortfall_grace_s: float = DEFAULT_SHORTFALL_GRACE_S,
) -> dict:
    """Capture a bounded (``duration_s`` seconds) live raw window from the
    current board and write it as an honest ``operational_qc_sample.v1``
    document.

    ``sync`` is ``None`` (present and explicit, see module docstring)
    unless ``probe_adapter`` is supplied, in which case
    :func:`eeg.acquisition.live_sync_pulse_driver.capture_clock_check_sync`
    drives the single ping group (60 pings, one every 2 s, 120 s span)
    through it and its ``commands``/``packets`` block is written as
    ``sync.clock_check``; ``sync_provenance.hardware_verified`` is then
    COMPUTED from it (:func:`eeg.acquisition.board_time.evaluate_clock_check_trust`:
    real hardware source, >=5 matched pings, |drift| <= 2,000 ppm), never
    taken from the adapter. ``sync_pulse_sleep`` is passed through to the driver
    as its own ``sleep`` (default real ``asyncio.sleep`` between pulses;
    tests inject a fast stub so the 2 s ping spacing does not cost
    real wall-clock seconds) -- independent of ``sleep`` above, which times
    only this module's own raw-AUX capture window.

    Refuses (``OperationalQCLiveCaptureError``) unless ``active_source ==
    "hardware"`` -- this route is for a real-rig capture only; an
    emulator-sourced sample is never written by this function (the
    "no emulator sealing" convention this codebase already applies
    elsewhere, ``eeg.hardware_system_test_qc.capture_hardware_qc_thresholds``,
    applied here at the point of CAPTURE rather than left to a later
    reader to catch).

    Returns ``{"path": <repo-relative or absolute str>, "digest":
    <canonical-JSON sha256>, "sample": <the written document>}`` -- the
    same ``{path, digest}`` shape
    ``eeg.operational_qc.qc_record._validate_sample_pointer`` expects, so
    the returned ``path`` is directly usable as
    ``POST /api/pre-run/hardware-system-test/qc-thresholds``'s own
    ``sample_path`` field.
    """

    if active_source != "hardware":
        raise OperationalQCLiveCaptureError(
            "Live operational-QC sample capture requires a real hardware "
            f"board -- refusing active_source={active_source!r}."
        )
    duration = float(duration_s)
    if duration <= 0.0:
        raise OperationalQCLiveCaptureError("duration_s must be positive")

    fs = float(getattr(board_manager, "sample_rate", 0.0) or 0.0)
    if fs <= 0.0:
        raise OperationalQCLiveCaptureError(
            "board_manager.sample_rate is not set -- cannot size a "
            "capture window without it (never guessed)"
        )
    channel_count = int(device_identity.get("channel_count") or 0)
    if channel_count <= 0:
        raise OperationalQCLiveCaptureError(
            "device_identity.channel_count must be a positive integer"
        )

    sleeper = sleep
    if sleeper is None:
        import asyncio as _asyncio

        sleeper = _asyncio.sleep

    # Discard whatever was already buffered before this capture's own
    # window begins, so "sample_count" below describes exactly this
    # duration_s window -- the same discard-then-wait-then-drain shape.
    expected = int(round(duration * fs))
    await _drain_raw(board_manager)
    started_at = datetime.now(timezone.utc)
    started_monotonic = time.monotonic()
    await sleeper(duration)
    sample_count, shortfall_topup_s, drained_chunks = await _drain_count_at_least(
        board_manager, expected=expected, sleeper=sleeper, grace_s=shortfall_grace_s
    )
    elapsed_s = time.monotonic() - started_monotonic
    if sample_count < expected:
        raise OperationalQCLiveCaptureError(
            f"live operational-QC capture delivered {sample_count} samples, "
            f"fewer than the {expected} expected for {duration}s at {fs} Hz "
            "-- refusing to pad or fabricate"
        )

    sync: dict[str, Any] | None = None
    sync_provenance: dict[str, Any] | None = None
    if probe_adapter is not None:
        try:
            clock_check = await capture_clock_check_sync(
                probe_adapter, sleep=sync_pulse_sleep
            )
            sync = {CLOCK_CHECK_LABEL: clock_check}
        except (LiveSyncPulseDriverError, RawStreamTapInterrupted) as exc:
            raise OperationalQCLiveCaptureError(
                f"live sync-pulse capture failed: {exc}"
            ) from exc
        describe = getattr(probe_adapter, "sync_provenance", None)
        sync_provenance = dict(describe()) if callable(describe) else {
            "transport": type(probe_adapter).__name__,
        }
        # Hardware session 7 item 1: account for every sent pulse. Reads only
        # the recorded sync block and the adapter's retained row log.
        row_log = sync_provenance.get("timestamp_row_log")
        if sync is not None and row_log is not None:
            sync_provenance["pulse_classification"] = {
                CLOCK_CHECK_LABEL: classify_sync_pulses(
                    sync[CLOCK_CHECK_LABEL], row_log,
                    sync_provenance.get("timestamp_row_log_truncated") or 0)
            }
        # hardware_verified is COMPUTED here from the recorded group
        # (real hardware source, >=5 matched pings, |drift| <= 2,000 ppm),
        # overriding anything the adapter might have said.
        trust = evaluate_clock_check_trust(
            active_source,
            sync[CLOCK_CHECK_LABEL]["commands"],
            sync[CLOCK_CHECK_LABEL]["packets"],
        )
        detail = trust.to_dict()
        # tie each excluded half-value pulse to its row-log row
        # (same decoded value), so the record shows which row was dropped.
        for item in detail.get("excluded_halved_pulses") or []:
            item["row_log_index"] = next(
                (i for i, row in enumerate(row_log or [])
                 if row.get("status") == "decoded"
                 and row.get("board_time_ms") == item["board_time_ms"]),
                None,
            )
        sync_provenance["hardware_verified"] = trust.trusted
        sync_provenance["hardware_verified_detail"] = detail

    document = {
        "schema": SAMPLE_SCHEMA_ID,
        "active_source": "hardware",
        "device_identity": dict(device_identity),
        "sync": sync,
        "sync_provenance": sync_provenance,
        "raw_capture": {
            "duration_s": duration,
            "captured_at": started_at.isoformat(),
            "elapsed_s": round(elapsed_s, 6),
            "sample_count": sample_count,
            "shortfall_topup_s": shortfall_topup_s,
            "channel_count": channel_count,
            "eeg_data": None,  # filled below once the file name is known
            "read_path": (
                "server_stream_tap"
                if getattr(board_manager, "raw_stream_tap", None) is not None
                else "direct_board_read"
            ),
        },
    }

    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    safe_timestamp = started_at.isoformat().replace(":", "").replace("+00:00", "Z")
    path = root / f"{safe_timestamp}.json"
    temp = root / f".{safe_timestamp}.json.tmp"
    document["raw_capture"]["eeg_data"] = _retain_eeg(
        drained_chunks,
        eeg_rows=list(getattr(board_manager, "eeg_channels", None) or []),
        sample_rate_hz=fs,
        duration_s=duration,
        sidecar=root / f"{safe_timestamp}{RETAINED_EEG_SUFFIX}",
    )
    temp.write_text(json.dumps(document, sort_keys=True, indent=2), encoding="utf-8")
    temp.replace(path)

    digest = canonical_json_sha256(document)
    return {"path": str(path), "digest": digest, "sample": document}


__all__ = [
    "OperationalQCLiveCaptureError",
    "DEFAULT_SAMPLE_ROOT",
    "MAX_RETAINED_DURATION_S",
    "first_vs_rest_summary",
    "load_retained_eeg",
    "record_live_operational_qc_sample",
]
