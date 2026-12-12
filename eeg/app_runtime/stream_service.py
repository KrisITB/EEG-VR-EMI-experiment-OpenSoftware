"""EEG background board-polling stream service.

Part of the move-only split of the former single-file ``eeg/app_runtime.py``
((a)). No logic
changed: ``EEGStreamService`` moved intact -- it is not split further, the
same way ``ProtocolConductor`` was kept whole in the prior
``eeg/protocol_execution.py`` split: a class body
is not divided across files any more than a function's is. As a direct
consequence this is the largest resulting file.

``tests/test_pipeline_runtime_sync.py`` monkeypatches
``eeg.app_runtime.local_clock`` directly (``monkeypatch.setattr`` on the
package attribute) to control the streaming loop's read of the LSL local
clock. Because Python's bare-name lookup inside a function body resolves
against that function's *own* module globals -- not the package's -- this
module reads ``local_clock`` through the live ``eeg.app_runtime`` package
object (``_ar.local_clock``) at its call sites (the poll loop, and since
the reader-thread read function, which stamps the read time on the
reader thread immediately after the native read returns),
instead of importing a frozen copy of the name, exactly the same pattern
``eeg/protocol_execution/scheduler.py`` and ``.../conductor.py`` use for
their own monkeypatched constants (see those modules' docstrings). This is
the one place this split could not be perfectly mechanical.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import csv
import json
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional

import numpy as np

import eeg.app_runtime as _ar
from eeg.board import BOARD_ID, NUM_EEG_CHANNELS, SAMPLE_RATE, BoardShim, BrainFlowManager
from eeg.acquisition.live_sample_counter import LiveSampleCounterTracker
from eeg.acquisition.semantic_markers import cyton_daisy_marker_observations
from eeg.dashboard_stream import (
    DEFAULT_POLAR_FILTER_MODE,
    DEFAULT_SPECTROGRAM_FILTER_MODE,
    DEFAULT_STREAM_WINDOW_MS,
    DEFAULT_UI_DISPLAY_SAMPLE_RATE_HZ,
    STREAM_HISTORY_MAX_SAMPLES,
    STREAM_SOURCE_EMULATOR_SD,
    STREAM_SOURCE_LIVE,
    build_dashboard_display_chunk,
    build_eeg_chunk_payload,
    chunk_sample_timestamps,
    dashboard_display_downsample_factor,
    normalize_stream_source,
    normalize_stream_window_ms,
)
from eeg.app_runtime.stream_history import (
    HistorySnapshot,
    RawHistoryStore,
    StreamHistoryStore,
    raw_rows,
)
from eeg.emulator_test_data import EmulatorTestDataRecorder
from eeg.filters import OPENBCI_GUI_ENV_NOISE_MODE, StreamingDisplayFilter
from eeg.rail_detection import (
    RAIL_DETECTION_POLICY_ID,
    RAILED_UV_THRESHOLD,
    rail_channel_labels,
    rail_channel_mask,
    rail_channels_from_mask,
)
from eeg.coherent_frequency import (
    CoherentFrequencyLockController,
    TRACKER_UPDATE_HZ,
    TRACKER_WINDOW_SECONDS,
    estimate_coherent_frequencies,
)
from eeg.pair_state_machine import PairState, RunOutcome
from eeg.phase import (
    PHASE_WINDOW_SECONDS,
    TARGET_DIAGNOSTIC_UPDATE_HZ,
    build_phase_diagnostic_snapshot,
    normalize_live_frequency_hz,
)
from eeg.protocols import ProtocolRunManager

from eeg.app_runtime.shared import DEFAULT_POLL_INTERVAL_S, logger
from eeg.app_runtime.ws_manager import broadcast_typed

# the stream reader's native BrainFlow read runs on this one dedicated
# thread, never on the event loop. BrainFlow allows one native call at a time
# so a config_board on another worker thread (impedance, the ``?`` readback, SD
# close) used to hold the whole loop while an on-loop read waited behind it.
READER_THREAD_NAME_PREFIX = "eeg-stream-reader"


def emulator_live_packet_counter(metadata) -> int:
    """The continuity counter recorded with one emulator live row.

    One persisted 16-channel row is one complete Cyton+Daisy cycle; the counter advances
    by one per row the host received (pm256 E: ``host_row_index``). With no lost row that
    is the cycle index, as before; after a lost radio row the emulator's stream is spliced
    as the real board's is (no gap flag in the recorded live stream), so the live window
    keeps 1,250 received rows and the extraction does not refuse it.
    """

    return int(getattr(metadata, "host_row_index", metadata.cycle_index)) % 256


def _recording_attempt(recorder):
    """``(writer, attempt_dir, run_id)`` of the recording in progress; ``(None, None, None)``."""

    writer = getattr(recorder, "_writer", None) if recorder is not None else None
    attempt_dir = getattr(writer, "attempt_dir", None) if writer is not None else None
    if writer is None or attempt_dir is None:
        return None, None, None
    active = getattr(recorder, "active_run", None)
    return writer, attempt_dir, getattr(active, "run_id", None)


@dataclass(frozen=True)
class _NativeReadOutcome:
    """What one reader-thread native read returned.

    ``skipped_for_claim``: a stream claim was held when the reader thread was
    about to read, so no native read was made (the claim holder is the sole
    destructive reader). ``current_count`` is set only on the IMPEDANCE_TEST
    hardware path (the ring-buffer count the tail peek was based on); ``data``
    is None there when nothing new had arrived. ``read_time_s`` is the LSL
    local clock taken on the reader thread immediately after the native read
    returned (the "clock at the board read"), so a later wait for the
    event loop never shifts it; None when the read was not stamped there (the
    emulator path, which stamps on the loop).
    """

    data: Optional[np.ndarray] = None
    skipped_for_claim: bool = False
    current_count: Optional[int] = None
    read_time_s: Optional[float] = None


def _native_stream_read(
    bfm,
    board,
    signal_state: str,
    impedance_observed_count: int,
    stamp_read_time: bool = False,
) -> _NativeReadOutcome:
    """The stream poll's native read, exactly as it ran on the loop.

    Runs on the reader thread for a real board (on the loop for the emulator).
    The stream claim is re-checked here, immediately before the native call, so
    a claim taken after the loop's own check still excludes this read (best
    effort, as before: a worker may take the claim just after this check).
    With ``stamp_read_time`` (the reader-thread path), the LSL local clock is
    read right after the native call returns and carried as ``read_time_s``.
    """

    def stamp() -> Optional[float]:
        return float(_ar.local_clock()) if stamp_read_time else None

    if getattr(bfm, "stream_claimed", False):
        return _NativeReadOutcome(skipped_for_claim=True)
    if signal_state == "IMPEDANCE_TEST" and not bfm.is_emulator:
        # The hardware impedance transaction remains the sole destructive
        # reader. Diagnostics observe only the newly arrived tail of the same
        # BrainFlow ring buffer.
        current_count = int(board.get_board_data_count())
        observed = impedance_observed_count if current_count >= impedance_observed_count else 0
        new_count = current_count - observed
        if new_count <= 0:
            return _NativeReadOutcome(current_count=current_count)
        data = board.get_current_board_data(new_count)
        return _NativeReadOutcome(data=data, current_count=current_count, read_time_s=stamp())
    data = board.get_board_data()
    return _NativeReadOutcome(data=data, read_time_s=stamp())


class EEGStreamService:
    """Owns the background board-polling task."""

    def __init__(
        self,
        board_manager: BrainFlowManager,
        ws_manager: WSClientManager,
        *,
        display_sample_rate_hz: float = DEFAULT_UI_DISPLAY_SAMPLE_RATE_HZ,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        emulator_test_recorder: Optional[EmulatorTestDataRecorder] = None,
        protocol_manager: Optional[ProtocolRunManager] = None,
    ) -> None:
        """
        Initialize the streaming service.

        Parameters
        ----------
        board_manager : BrainFlowManager
            The manager instance handling hardware connections.
        ws_manager : WSClientManager
            The manager handling WebSocket UI clients.
        display_sample_rate_hz : float, optional
            The target rate to send UI data. Defaults to DEFAULT_UI_DISPLAY_SAMPLE_RATE_HZ.
        poll_interval_s : float, optional
            How often to poll hardware in seconds. Defaults to DEFAULT_POLL_INTERVAL_S.
        emulator_test_recorder : EmulatorTestDataRecorder, optional
            Optional recorder for emulator testing.
        protocol_manager : ProtocolRunManager, optional
            Manager tracking active experimental protocols.
        """
        self._bfm = board_manager
        self._ws_mgr = ws_manager
        self._display_sample_rate_hz = float(display_sample_rate_hz)
        self._stream_window_ms = DEFAULT_STREAM_WINDOW_MS
        self._stream_source = STREAM_SOURCE_LIVE
        self._spectrogram_filter_mode = DEFAULT_SPECTROGRAM_FILTER_MODE
        self._polar_filter_mode = DEFAULT_POLAR_FILTER_MODE
        self._phase_target_frequency_hz = 50.0
        self._poll_interval_s = float(poll_interval_s)
        self._emulator_test_recorder = emulator_test_recorder
        self._protocol_manager = protocol_manager
        # pm256 (record only): the real board's live sample counter, per Run
        self._live_sample_counter = LiveSampleCounterTracker()
        self._task: Optional[asyncio.Task] = None
        # one reader thread per running loop (single-flight by
        # construction) and the read it is running, if any.
        self._reader_executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._reader_inflight: Optional[asyncio.Future] = None
        self._live_rail_safety_callback: Optional[
            Callable[[dict], Awaitable[dict | None]]
        ] = None
        self._stream_loss_stop_callback: Optional[
            Callable[[str], Awaitable[dict]]
        ] = None
        self._diagnostic_marker_callback: Optional[Callable[[object], None]] = None
        self._latest_phase_diagnostic_snapshot: Optional[dict] = None
        
        # pm398: both histories are numpy-packed and bounded by samples, not chunks
        # (``eeg.app_runtime.stream_history``); no Python object per sample.
        self._history = StreamHistoryStore(STREAM_HISTORY_MAX_SAMPLES)
        self._history_append_failed_logged = False
        self._raw_history = RawHistoryStore()
        self._raw_stream_generation = 0
        self._raw_next_sample_coordinate = 0
        self._raw_last_sample_coordinate: int | None = None
        self._raw_last_packet_counter: int | None = None
        self._raw_last_acquisition_timestamp_s: float | None = None
        # Hardware session 5: this loop is the ONE
        # reader of BrainFlow's consuming ring buffer. Diagnostics captures
        # read a copy of what it drains through these taps
        # (``eeg.acquisition.stream_tap``) instead of competing with it.
        self._raw_taps: list = []
        self._polling_active = False
        # settle fix: the signal state the loop has actually OBSERVED
        # (set where its own transition handling runs) and how many
        # non-empty batches have arrived in that state since the transition.
        self._observed_signal_state: str | None = None
        self._batches_since_state_change = 0

    @property
    def observed_signal_state(self) -> str | None:
        """The signal state the loop last observed (None when not running)."""

        return self._observed_signal_state

    @property
    def batches_since_state_change(self) -> int:
        """Non-empty batches drained since the loop last changed state."""

        return int(self._batches_since_state_change)

    def is_polling(self) -> bool:
        """True while ``_run`` is actively draining the board."""

        return bool(self._polling_active)

    def open_raw_tap(self, *, label: str):
        """Subscribe a capture to a copy of every array this loop drains."""

        from eeg.acquisition.stream_tap import RawStreamTap

        tap = RawStreamTap(label=label)
        self._raw_taps.append(tap)
        return tap

    def close_raw_tap(self, tap) -> None:
        tap.close()
        try:
            self._raw_taps.remove(tap)
        except ValueError:
            pass

    def _interrupt_raw_taps(self, reason: str) -> None:
        for tap in list(self._raw_taps):
            tap.interrupt(reason)

    def _feed_raw_taps(self, data, *, signal_state: str) -> None:
        if not self._raw_taps:
            return
        arrival_monotonic_s = time.monotonic()
        arrival_wall_s = time.time()
        for tap in list(self._raw_taps):
            # a tap is a passenger on the live
            # display/recording loop -- a failing tap interrupts only that
            # tap (its capture then refuses honestly) and is logged; it can
            # never end the loop.
            try:
                tap.feed(
                    data,
                    signal_state=signal_state,
                    stream_generation=self._raw_stream_generation,
                    arrival_monotonic_s=arrival_monotonic_s,
                    arrival_wall_s=arrival_wall_s,
                )
            except Exception as exc:  # noqa: BLE001 -- isolate the tap, keep the loop
                logger.error(
                    "raw stream tap %r failed and was interrupted: %s",
                    getattr(tap, "label", tap),
                    exc,
                )
                try:
                    tap.interrupt(f"raw stream tap feed failed: {exc}")
                except Exception:  # noqa: BLE001 -- best effort; loop continues
                    logger.exception("could not interrupt failed raw stream tap")

    def set_live_rail_safety_callback(
        self,
        callback: Callable[[dict], Awaitable[dict | None]] | None,
    ) -> None:
        """Attach the server-owned Main controller safety boundary."""

        self._live_rail_safety_callback = callback

    def set_stream_loss_stop_callback(
        self,
        callback: Callable[[str], Awaitable[dict]] | None,
    ) -> None:
        """Attach the supported-stop owner for a stream-loss abort.

        Same shape as set_live_rail_safety_callback
when set, this is expected to route through
        ProtocolConductor.stop(reason) -- which cancels the conductor's own
        running execution task before touching the run record -- rather than
        reaching into ProtocolRunManager.stop directly while that task is
        still executing the master sequence. When unset (no conductor is
        wired for this stream, e.g. a bare EEGStreamService in a unit test),
        _handle_stream_loss_detected falls back to the direct
        ProtocolRunManager.stop call it always used.
        """

        self._stream_loss_stop_callback = callback

    def set_diagnostic_marker_callback(
        self, callback: Callable[[object], None] | None,
    ) -> None:
        """Attach the exclusive QC-only raw-AUX marker observation consumer."""

        if callback is not None and self._diagnostic_marker_callback not in {None, callback}:
            raise RuntimeError("a diagnostic marker consumer is already attached")
        self._diagnostic_marker_callback = callback

    def set_stream_window_ms(self, value: object) -> int:
        """
        Set the dashboard display time window.

        Parameters
        ----------
        value : object
            The new window value in milliseconds or seconds.

        Returns
        -------
        int
            The normalized stream window value in milliseconds.
        """
        self._stream_window_ms = normalize_stream_window_ms(value)
        return self._stream_window_ms

    def get_history(self, start_ts: float, end_ts: float) -> list[dict]:
        """
        Retrieve a slice of historical EEG payloads.
        
        Parameters
        ----------
        start_ts : float
            Unix timestamp (in seconds) representing the start of the window.
        end_ts : float
            Unix timestamp (in seconds) representing the end of the window.
            
        Returns
        -------
        list of dict
            The chronological list of matching payloads.
        """
        return self.history_snapshot(start_ts, end_ts).materialize()

    def history_snapshot(self, start_ts: float, end_ts: float) -> HistorySnapshot:
        """Select the payloads with ``start_ts <= ts <= end_ts`` (cheap, on the loop);
        ``materialize()`` builds them and is safe to run on a worker thread."""

        return self._history.snapshot(start_ts, end_ts)

    def _append_history_payload(self, payload: dict) -> None:
        """Keep one broadcast payload for history refill (its phase snapshot is never
        served: history payloads carry ``phase_cycle_diagnostic: None``).

        The history is display only (eeg-review F4): a failure here is logged once and
        the stream loop carries on; it never reaches recording, markers or QC."""

        try:
            self._history.append(payload)
        except Exception as exc:  # noqa: BLE001 -- display only; never end the loop
            if not self._history_append_failed_logged:
                self._history_append_failed_logged = True
                logger.error("stream history append failed (display only; logged once, "
                             "stream continues): %r", exc)

    def _reset_raw_history(self) -> None:
        """Drop the raw history and its continuity state (a signal-state transition)."""

        self._raw_history.clear()
        self._raw_next_sample_coordinate = 0
        self._raw_last_sample_coordinate = None
        self._raw_last_packet_counter = None
        self._raw_last_acquisition_timestamp_s = None

    @property
    def latest_phase_diagnostic_snapshot(self) -> Optional[dict]:
        """Return the immutable latest backend-owned phase snapshot."""

        return self._latest_phase_diagnostic_snapshot

    def _observe_live_sample_counter(
        self, recorder, signal_state, wireless_row_metadata, packet_counters
    ) -> None:
        """(record only, pm256) pass one chunk's BrainFlow package counters to the Run's
        live sample counter record. Never raises; nothing reads the record to decide."""

        try:
            writer, attempt_dir, run_id = _recording_attempt(recorder)
            if wireless_row_metadata or getattr(self._bfm, "is_emulator", False):
                self._live_sample_counter.observe_emulator(
                    writer=writer, attempt_dir=attempt_dir, run_id=run_id
                )
                return
            self._live_sample_counter.observe(
                writer=writer,
                attempt_dir=attempt_dir,
                run_id=run_id,
                counters=packet_counters if signal_state == "NORMAL_EEG" else (),
                # E9: a stretch that is not NORMAL_EEG breaks the counter sequence (no false gap)
                normal=signal_state == "NORMAL_EEG",
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("live sample counter record failed (ignored): %s", exc)

    def _append_raw_pre_notch_chunk(
        self,
        eeg_data,
        sample_timestamps,
        *,
        wireless_row_metadata=(),
        packet_counters=(),
        acquisition_timestamps_s=(),
    ) -> None:
        """Retain raw samples with the live acquisition owner's continuity evidence.

        Fails closed and never ends the stream loop (eeg-review F4): a batch that cannot
        be kept is logged and the next kept row is marked discontinuous, so a timing
        capture or gap summary over the lost span reports it."""

        try:
            self._retain_raw_pre_notch_chunk(
                eeg_data,
                sample_timestamps,
                wireless_row_metadata=wireless_row_metadata,
                packet_counters=packet_counters,
                acquisition_timestamps_s=acquisition_timestamps_s,
            )
        except Exception as exc:  # noqa: BLE001 -- fail closed, never end the loop
            self._raw_history.mark_discontinuity()
            logger.error("raw history: a polled batch could not be kept; a capture over it "
                         "reports discontinuous (stream continues): %r", exc)

    def _retain_raw_pre_notch_chunk(
        self,
        eeg_data,
        sample_timestamps,
        *,
        wireless_row_metadata=(),
        packet_counters=(),
        acquisition_timestamps_s=(),
    ) -> None:

        sample_count = int(eeg_data.shape[1])
        if sample_count == 0 or len(sample_timestamps) != sample_count:
            return
        metadata_complete = len(wireless_row_metadata) == sample_count
        counters_complete = len(packet_counters) == sample_count
        acquisition_complete = len(acquisition_timestamps_s) == sample_count
        coordinates = []
        counters = []
        acquisition_times = []
        continuity = []
        for index in range(sample_count):
            metadata = wireless_row_metadata[index] if metadata_complete else None
            coordinate = (
                int(metadata.cycle_index)
                if metadata is not None
                else int(self._raw_next_sample_coordinate)
            )
            packet_counter = (
                int(metadata.cycle_index) % 256
                if metadata is not None
                else int(packet_counters[index]) % 256
                if counters_complete
                else None
            )
            expected_packet_step = 1 if metadata is not None else 2
            acquisition_time = (
                float(metadata.completed_delivery_timestamp_s)
                if metadata is not None
                else float(acquisition_timestamps_s[index])
                if acquisition_complete
                else None
            )
            row_continuous = bool(
                packet_counter is not None
                and acquisition_time is not None
                and math.isfinite(acquisition_time)
                and (
                    self._raw_last_sample_coordinate is None
                    or coordinate == self._raw_last_sample_coordinate + 1
                )
                and (
                    self._raw_last_packet_counter is None
                    or packet_counter == (
                        self._raw_last_packet_counter + expected_packet_step
                    ) % 256
                )
                and (
                    self._raw_last_acquisition_timestamp_s is None
                    or acquisition_time > self._raw_last_acquisition_timestamp_s
                )
            )
            coordinates.append(coordinate)
            counters.append(packet_counter)
            acquisition_times.append(acquisition_time)
            continuity.append(row_continuous)
            self._raw_last_sample_coordinate = coordinate
            self._raw_last_packet_counter = packet_counter
            self._raw_last_acquisition_timestamp_s = acquisition_time
            self._raw_next_sample_coordinate = max(
                self._raw_next_sample_coordinate + 1, coordinate + 1
            )
        # per-sample identities are rebuilt on read from the coordinate:
        # "wireless-cycle:<c>" when the batch had wireless metadata, else "brainflow-row:<c>"
        self._raw_history.append(
            channels=eeg_data,
            timestamps=[float(value) for value in sample_timestamps],
            acquisition_times=acquisition_times,
            coordinates=coordinates,
            counters=counters,
            continuity=continuity,
            generation=self._raw_stream_generation,
            wireless=metadata_complete,
            authority=(
                "wireless_cycle_metadata.v1"
                if metadata_complete else "brainflow_package_counter.v1"
            ),
        )

    def capture_raw_pre_notch_interval(self, start_s: float, end_s: float) -> dict:
        """Copy an exact server-owned raw interval in the LSL clock domain."""

        selected_times: list[float] = []
        selected_rows: list[list[float]] = []
        selected_coordinates: list[int] = []
        selected_counters: list[int | None] = []
        selected_acquisition_times: list[float | None] = []
        selected_identities: list[str] = []
        selected_continuity: list[bool] = []
        authorities: set[str] = set()
        generations: set[int] = set()
        for record, indices in self._raw_history.select(
            float(start_s), float(end_s), half_open_capture=True
        ):
            rows = raw_rows(record, indices)
            selected_times.extend(rows["timestamps_s"])
            selected_rows.extend(rows["channels_uv"])
            selected_coordinates.extend(rows["coordinates"])
            selected_counters.extend(rows["counters"])
            selected_acquisition_times.extend(rows["acquisition_times"])
            selected_identities.extend(rows["identities"])
            selected_continuity.extend(rows["continuity"])
            authorities.add(record.authority)
            generations.add(record.generation)
        expected = int(round((float(end_s) - float(start_s)) * 125.0))
        complete = bool(
            len(generations) == 1
            and len(selected_times) == expected
            and all(right > left for left, right in zip(selected_times, selected_times[1:]))
            and all(right == left + 1 for left, right in zip(selected_coordinates, selected_coordinates[1:]))
            and all(selected_continuity)
            and len(authorities) == 1
        )
        return {
            "sample_rate_hz": 125,
            "signal_filter": "raw_pre_notch",
            "timestamps_s": selected_times,
            "channels_uv": selected_rows,
            "continuity": selected_continuity,
            "sample_coordinates": selected_coordinates,
            "packet_counters": selected_counters,
            "acquisition_timestamps_s": selected_acquisition_times,
            "source_sample_identities": selected_identities,
            "continuity_authority": next(iter(authorities)) if len(authorities) == 1 else None,
            "server_owned": True,
            "continuity_status": "complete" if complete else "discontinuous",
            "clock_domain": "lsl_local_clock.v1",
            "host_interval_start_s": float(start_s),
            "host_interval_end_s": float(end_s),
            "stream_generation": next(iter(generations)) if len(generations) == 1 else None,
        }

    def raw_gap_summary(self, start_ts: float | None = None, end_ts: float | None = None) -> dict:
        """Server-side, SD-independent packet/sample continuity facts.

        Serves the evidence record ("a read-only
        endpoint for the raw packet-counter record"): 158
        ``eeg_stream_clock_reanchored`` events were seen in one session and
        could not be attributed to a browser stall vs. a real board gap,
        because the existing reanchor telemetry is CLIENT-observed
        arrival-drift only. This reads the exact same per-sample continuity
        evidence ``capture_raw_pre_notch_interval`` already retains in
        the raw history store (``eeg.acquisition.semantic_markers``
        wireless-cycle metadata when available, else the BrainFlow package
        counter -- see ``_append_raw_pre_notch_chunk``'s own docstring) --
        never a fresh measurement, never a write, purely a summary of
        continuity facts the stream loop already computed on every batch.

        ``start_ts``/``end_ts`` optionally bound the summary to a window in
        the same LSL local-clock domain ``get_history``/
        ``capture_raw_pre_notch_interval`` use; omitted, the summary covers
        the entire retained raw-history buffer (bounded by
        ``RAW_HISTORY_MAX_SAMPLES``, ``eeg.app_runtime.stream_history``).

        Returns a dict with:

        - ``sample_count`` / ``discontinuous_sample_count``: totals across
          the window.
        - ``gap_events``: one entry per sample flagged discontinuous
          (``continuity`` False for that sample in
          ``_append_raw_pre_notch_chunk``), each carrying its
          ``sample_coordinate``, ``packet_counter``,
          ``acquisition_timestamp_s``, ``timestamp_s`` (LSL local clock),
          ``source_sample_identity`` and ``stream_generation`` -- a real
          source-side discontinuity, independent of anything the browser
          observed about arrival timing.
        - ``continuity_authorities``: the distinct evidence sources backing
          the window (``"wireless_cycle_metadata.v1"`` and/or
          ``"brainflow_package_counter.v1"``) -- more than one means the
          window spans a metadata-availability change, not just a stream
          reanchor.
        - ``stream_generation``: the CURRENT generation counter (bumps on
          every signal-state transition / buffer reset, see ``_run``).
        - ``stream_loss``: the transport-boundary watchdog's own latched
          state (``eeg.board.BrainFlowManager.record_sample_batch_result``)
          -- ``detected``, ``detected_at``, ``last_good_sample_at`` and
          ``threshold_s`` -- a SEPARATE, coarser signal (an entire
          transport-loss edge) from the per-sample ``gap_events`` above.
        """

        sample_count = 0
        gap_events: list[dict] = []
        authorities: set[str] = set()
        generations: set[int] = set()
        for record, indices in self._raw_history.select(
            None if start_ts is None else float(start_ts),
            None if end_ts is None else float(end_ts),
            half_open_capture=False,
        ):
            sample_count += int(indices.size)
            authorities.add(record.authority)
            generations.add(record.generation)
            gaps = indices[(record.ints[indices, 2] & 1) == 0]
            if not gaps.size:
                continue
            rows = raw_rows(record, gaps)
            for index in range(int(gaps.size)):
                gap_events.append({
                    "timestamp_s": rows["timestamps_s"][index],
                    "sample_coordinate": rows["coordinates"][index],
                    "packet_counter": rows["counters"][index],
                    "acquisition_timestamp_s": rows["acquisition_times"][index],
                    "source_sample_identity": rows["identities"][index],
                    "stream_generation": record.generation,
                    "continuity_authority": record.authority,
                })
        return {
            "server_owned": True,
            "clock_domain": "lsl_local_clock.v1",
            "host_interval_start_s": float(start_ts) if start_ts is not None else None,
            "host_interval_end_s": float(end_ts) if end_ts is not None else None,
            "sample_count": sample_count,
            "discontinuous_sample_count": len(gap_events),
            "gap_events": gap_events,
            "continuity_authorities": sorted(authorities),
            "stream_generation": self._raw_stream_generation,
            "observed_stream_generations": sorted(generations),
            "stream_loss": {
                "detected": bool(self._bfm.stream_loss_detected),
                "detected_at": self._bfm.stream_loss_detected_at,
                "last_good_sample_at": self._bfm.stream_loss_last_good_sample_at,
                "threshold_s": self._bfm.stream_loss_threshold_s,
            },
        }

    @property
    def stream_window_ms(self) -> int:
        """
        Get the current dashboard display window in milliseconds.

        Returns
        -------
        int
            The current window in milliseconds.
        """
        return self._stream_window_ms

    def set_stream_source(self, value: object) -> str:
        """
        Update the data source mode for the stream.

        Parameters
        ----------
        value : object
            The new source mode string (e.g., 'live', 'emulator_sd').

        Returns
        -------
        str
            The effectively set stream source.
        """
        requested = normalize_stream_source(value)
        # Ensure emulator SD source is only allowed if actually running the emulator
        if requested == STREAM_SOURCE_EMULATOR_SD and not self._bfm.is_emulator:
            requested = STREAM_SOURCE_LIVE
        self._stream_source = requested
        return self._stream_source

    @property
    def stream_source(self) -> str:
        """
        Get the current active stream source.

        Returns
        -------
        str
            The active stream source.
        """
        if self._stream_source == STREAM_SOURCE_EMULATOR_SD and not self._bfm.is_emulator:
            self._stream_source = STREAM_SOURCE_LIVE
            return STREAM_SOURCE_LIVE
        return self._stream_source

    def set_spectrogram_filter_mode(self, value: object) -> str:
        """Set the independent display-only spectrogram filter mode."""

        requested = str(value or "").strip().lower()
        if requested not in StreamingDisplayFilter.VALID_MODES:
            raise ValueError("Unknown spectrogram filter mode")
        self._spectrogram_filter_mode = requested
        return self._spectrogram_filter_mode

    @property
    def spectrogram_filter_mode(self) -> str:
        """Return the independent display-only spectrogram filter mode."""

        return self._spectrogram_filter_mode

    def set_polar_filter_mode(self, value: object) -> str:
        """Set the independent display-only phase-polar filter mode."""

        requested = str(value or "").strip().lower()
        if requested not in StreamingDisplayFilter.VALID_MODES:
            raise ValueError("Unknown polar filter mode")
        self._polar_filter_mode = requested
        return self._polar_filter_mode

    @property
    def polar_filter_mode(self) -> str:
        """Return the independent display-only phase-polar filter mode."""

        return self._polar_filter_mode

    def set_phase_target_frequency_hz(self, value: object) -> float:
        """Select the raw live phase/cycle diagnostic frequency only."""

        self._phase_target_frequency_hz = normalize_live_frequency_hz(float(value))
        return self._phase_target_frequency_hz

    @property
    def phase_target_frequency_hz(self) -> float:
        """Return the selected raw live phase/cycle diagnostic frequency."""

        return self._phase_target_frequency_hz

    async def start(self) -> None:
        """
        Start the background polling task.

        Parameters
        ----------
        None

        Returns
        -------
        None
        """
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="eeg-stream-service")
            self._task.add_done_callback(self._log_task_completion)

    @staticmethod
    def _log_task_completion(task: asyncio.Task) -> None:
        if task.cancelled():
            logger.info("EEG stream task cancelled cleanly.")
            return
        error = task.exception()
        if error is None:
            logger.info("EEG stream task completed cleanly.")
            return
        logger.error(
            "EEG stream task failed: %s",
            error,
            exc_info=(type(error), error, error.__traceback__),
        )

    async def stop(self) -> None:
        """
        Stop the background polling task and wait for it to cleanly exit.

        Parameters
        ----------
        None

        Returns
        -------
        None
        """
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        self._latest_phase_diagnostic_snapshot = None

    async def _handle_stream_loss_detected(self, signal_state: str) -> None:
        """React to a newly-detected transport-boundary stream loss.

        Runs once, on the edge where BrainFlowManager.record_sample_batch_result
        first returns True: if a Run is active, marks it incomplete and stops
        it through the supported stop path -- no retry, per the "no
        retry for a lost link" rule (pair-restart/retry is and is
        deliberately not built here) -- and only then broadcasts the
        operator-facing loss event (the Campaign-page red banner is driven from
        this, per docs/coordination/D16_DESIGN_TO_CODE_PLAN_2026-09-08.md
        S5), carrying what was actually done rather than a fixed claim.

        fix: the stop is routed through
        set_stream_loss_stop_callback when one is attached -- the same shape
        as set_live_rail_safety_callback, expected to call
        ProtocolConductor.stop(reason), which cancels the conductor's own
        running execution task *before* touching the run record. Calling
        ProtocolRunManager.stop directly left that task running: it kept
        executing the master sequence past the abort and appended a
        master_sequence_complete event into the already-sealed manifest.
        The direct ProtocolRunManager.stop call is now only the fallback
        for a stream with no conductor wired (e.g. a bare EEGStreamService in
        a unit test). The broadcast also now happens after the stop is
        attempted, not before, and never asserts a stop happened when there
        was no active Run to stop.
        """
        detected_at = self._bfm.stream_loss_detected_at
        last_good_sample_at = self._bfm.stream_loss_last_good_sample_at
        logger.error(
            "EEG stream loss detected: no new samples for >= %.2fs (signal_state=%s)",
            self._bfm.stream_loss_threshold_s,
            signal_state,
        )

        active_run = getattr(self._protocol_manager, "active_run", None)
        run_id = getattr(active_run, "run_id", None) if active_run is not None else None
        stop_attempted = False
        stop_succeeded = False
        stop_error: Optional[str] = None

        if self._protocol_manager is not None and active_run is not None:
            event_payload = {
                "stream_loss_detected_at": detected_at,
                "last_good_sample_at": last_good_sample_at,
                "signal_state": signal_state,
                "threshold_s": self._bfm.stream_loss_threshold_s,
                "run_id": run_id,
            }
            try:
                self._protocol_manager.record_manifest_event(
                    "stream_loss_detected", event_payload,
                )
            except Exception as exc:
                logger.error("Failed to record stream_loss_detected manifest event: %s", exc)

            # report the outcome to the pair state
            # machine BEFORE the stop below -- ProtocolRunManager.stop
            # clears active_run, and ProtocolRunManager._record_pair_state_stop
            # (the on_stream_loss hook) no-ops once active_run is None, so it
            # must run while the Run is still active or the stop context is
            # lost. Same push-mode pattern as ProtocolConductor's
            # enter_run_collection call at pre-flight impedance success
            # (eeg/protocol_execution.py).
            #
            # this must never be narrower than
            # `except Exception`, matching the record_manifest_event call
            # above and the broadcast below -- a fault in the pair-state
            # bookkeeping (e.g. a manifest-write OSError inside
            # _record_pair_state_stop) must not take down the stream loop
            # itself and silence the operator-facing eeg_stream_loss banner,
            # which is the whole point of this handler.
            pair_state_machine = getattr(self._protocol_manager, "pair_state_machine", None)
            if pair_state_machine is not None:
                try:
                    if pair_state_machine.state is PairState.RUN_COLLECTION:
                        pair_state_machine.report_run_outcome(
                            RunOutcome.STREAM_LOSS,
                            detail={
                                "run_id": run_id,
                                "signal_state": signal_state,
                                # the manifest's
                                # stream_loss_detected_at field must be the
                                # watchdog's own reading (monotonic, the same
                                # value already carried in event_payload
                                # above under this name) -- not
                                # PairStateMachine's own wall-clock _clock
                                # which is a different clock domain under the
                                # same field name.
                                "detected_at": detected_at,
                                "last_good_sample_at": last_good_sample_at,
                            },
                        )
                    else:
                        logger.error(
                            "Stream loss detected but pair state machine was in "
                            "%s, not run_collection -- outcome not recorded",
                            pair_state_machine.state,
                        )
                except Exception as exc:
                    logger.error(
                        "Pair state machine could not record stream-loss outcome: %s", exc
                    )

            stop_attempted = True
            try:
                callback = self._stream_loss_stop_callback
                if callback is not None:
                    await callback("stream_loss")
                else:
                    self._protocol_manager.stop(
                        board_manager=self._bfm,
                        status="aborted",
                        abort_reason="stream_loss",
                    )
                stop_succeeded = True
            except Exception as exc:
                stop_error = f"{type(exc).__name__}: {exc}"
                logger.error("Failed to stop Run after stream loss: %s", exc)

        payload = {
            "type": "eeg_stream_loss",
            "link": "eeg",
            "detected": True,
            "detected_at": detected_at,
            "last_good_sample_at": last_good_sample_at,
            "signal_state": signal_state,
            "threshold_s": self._bfm.stream_loss_threshold_s,
            "run_id": run_id,
            "run_was_active": active_run is not None,
            "stop_attempted": stop_attempted,
            "stop_succeeded": stop_succeeded,
            "stop_error": stop_error,
        }
        try:
            await self._ws_mgr.broadcast(json.dumps(payload))
        except Exception as exc:  # pragma: no cover - broadcast failure must not block the stop
            logger.error("Failed to broadcast eeg_stream_loss event: %s", exc)

    async def _run(self) -> None:
        """Run :meth:`_run_loop`, marking this service as the live reader
        while it runs and interrupting any open capture tap when it stops
        (cancelled, failed or exited), so a capture never mistakes a
        stopped stream for a quiet one."""

        self._polling_active = True
        self._reader_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=READER_THREAD_NAME_PREFIX
        )
        try:
            await self._run_loop()
        finally:
            self._polling_active = False
            self._observed_signal_state = None
            self._batches_since_state_change = 0
            try:
                self._interrupt_raw_taps("the EEG stream loop stopped")
            finally:
                self._shutdown_reader_executor()

    def _shutdown_reader_executor(self) -> None:
        """Retire the reader thread.  ``_read_board`` never returns while its
        read is in flight, so the thread is idle here and the join is
        immediate; the guard below only covers an impossible orphan."""

        executor, self._reader_executor = self._reader_executor, None
        if executor is None:
            return
        inflight = self._reader_inflight
        if inflight is not None and not inflight.done():  # pragma: no cover - defensive
            logger.error("EEG stream reader stopped with a native read still in flight")
            executor.shutdown(wait=False)
            return
        executor.shutdown(wait=True)

    async def _read_board(self, board, signal_state: str, impedance_observed_count: int) -> _NativeReadOutcome:
        """Run the poll's native read on the reader thread.

        Single-flight: the poll awaits each read before making the next, on a
        one-thread executor. Cancellation never orphans a read or drops its
        samples: if the poll is cancelled while the read is in flight, this
        waits for the read to finish, returns its samples for normal processing,
        and re-requests the cancellation so it lands at the loop's next await --
        exactly where it landed when the read ran on the loop. The emulator's
        (non-native) read stays on the loop, unchanged.
        """

        executor = self._reader_executor
        if executor is None or self._bfm.is_emulator:
            return _native_stream_read(self._bfm, board, signal_state, impedance_observed_count)
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(
            executor,
            _native_stream_read,
            self._bfm,
            board,
            signal_state,
            impedance_observed_count,
            True,
        )
        self._reader_inflight = future
        cancel_requested = False
        try:
            while not future.done():
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    if future.cancelled():  # pragma: no cover - never cancelled here
                        raise
                    cancel_requested = True
                except Exception:  # noqa: BLE001 - surfaced by future.result below
                    pass
            return future.result()
        finally:
            self._reader_inflight = None
            if cancel_requested:
                task = asyncio.current_task()
                if task is not None:
                    task.uncancel()
                    task.cancel()

    async def _run_loop(self) -> None:
        """
        Main polling loop for the EEG board.
        
        It periodically fetches data from the board, applies necessary filters and
        downsampling, routes data to WebSockets, records data if applicable, and
        pushes to the LSL outlet.

        Returns
        -------
        None
        """
        display_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
        spectrogram_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
        polar_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
        phase_diagnostic_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
        phase_diagnostic_snapshot: Optional[dict] = None
        phase_diagnostic_signature: Optional[tuple[int, str]] = None
        phase_buffer_start_sample_index = 0
        phase_next_sample_index = 0
        phase_last_snapshot_end_index: Optional[int] = None
        phase_diagnostic_sequence_id = 0
        phase_tracker_snapshot: Optional[dict] = None
        phase_tracker_controller = CoherentFrequencyLockController()
        phase_tracker_sequence_id = 0
        phase_tracker_last_end_index: Optional[int] = None
        phase_stream_generation = 0
        last_sample_timestamp_s: Optional[float] = None
        display_filter: Optional[StreamingDisplayFilter] = None
        display_filter_signature: Optional[tuple[str, int, int, str]] = None
        spectrogram_filter: Optional[StreamingDisplayFilter] = None
        spectrogram_filter_signature: Optional[tuple[str, int, int, str]] = None
        polar_filter: Optional[StreamingDisplayFilter] = None
        polar_filter_signature: Optional[tuple[str, int, int, str]] = None
        last_filter_mode = str(self._bfm.filter_mode)
        last_spectrogram_filter_mode = self.spectrogram_filter_mode
        last_polar_filter_mode = self.polar_filter_mode
        last_stream_window_ms = self._stream_window_ms
        last_stream_source = self.stream_source
        last_mains_freq = int(getattr(self._bfm, "mains_freq", 50) or 50)
        last_ws_downsample_factor: Optional[int] = None
        pending_wireless_marker_observations = []
        physical_wireless_packet_index = 0
        physical_marker_command_ordinal = 0
        last_signal_state: Optional[str] = None
        impedance_observed_count = 0
        logger.info(
            "EEG stream loop started. [Filter Mode: %s] [Display noise removal: %s]",
            last_filter_mode,
            OPENBCI_GUI_ENV_NOISE_MODE
        )

        while self._bfm.is_streaming and self._bfm.board is not None:
            phase_snapshot_for_payload = None
            signal_state = (
                "CONFIGURATION_UNSAFE"
                if bool(getattr(self._bfm, "recovery_required", False))
                else "IMPEDANCE_TEST"
                if bool(getattr(self._bfm, "_impedance_running", False))
                else "NORMAL_EEG"
            )
            if signal_state != last_signal_state:
                if last_signal_state is not None:
                    self._interrupt_raw_taps(
                        f"stream signal state changed {last_signal_state!r} -> {signal_state!r}"
                    )
                display_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
                spectrogram_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
                polar_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
                phase_diagnostic_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
                phase_diagnostic_snapshot = None
                self._latest_phase_diagnostic_snapshot = None
                phase_diagnostic_signature = None
                phase_buffer_start_sample_index = 0
                phase_next_sample_index = 0
                phase_last_snapshot_end_index = None
                phase_tracker_snapshot = None
                phase_tracker_controller = CoherentFrequencyLockController()
                phase_tracker_last_end_index = None
                phase_stream_generation += 1
                self._raw_stream_generation += 1
                self._reset_raw_history()
                display_filter = None
                display_filter_signature = None
                spectrogram_filter = None
                spectrogram_filter_signature = None
                polar_filter = None
                polar_filter_signature = None
                impedance_observed_count = 0
                last_signal_state = signal_state
                # Counter first: a reader that sees the new observed
                # state must never pair it with the previous state's count.
                self._batches_since_state_change = 0
                self._observed_signal_state = signal_state

            filter_mode = str(self._bfm.filter_mode)
            spectrogram_filter_mode = self.spectrogram_filter_mode
            polar_filter_mode = self.polar_filter_mode
            stream_window_ms = self._stream_window_ms
            stream_source = self.stream_source
            mains_freq = int(getattr(self._bfm, "mains_freq", 50) or 50)
            filter_changed = filter_mode != last_filter_mode
            spectrogram_filter_changed = (
                spectrogram_filter_mode != last_spectrogram_filter_mode
            )
            polar_filter_changed = polar_filter_mode != last_polar_filter_mode
            stream_source_changed = stream_source != last_stream_source
            display_configuration_changed = (
                filter_changed
                or stream_window_ms != last_stream_window_ms
                or stream_source_changed
                or mains_freq != last_mains_freq
            )
            spectrogram_configuration_changed = (
                spectrogram_filter_changed
                or stream_source_changed
                or mains_freq != last_mains_freq
            )
            polar_configuration_changed = (
                polar_filter_changed
                or stream_source_changed
                or mains_freq != last_mains_freq
            )
            if display_configuration_changed:
                if filter_changed:
                    logger.info(
                        "EEG backend filter switching: %s -> %s; resetting causal filter state and processing arriving samples",
                        last_filter_mode,
                        filter_mode,
                    )
                display_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
                if filter_changed or stream_source_changed or mains_freq != last_mains_freq:
                    display_filter = None
                    display_filter_signature = None
                last_filter_mode = filter_mode
                last_stream_window_ms = stream_window_ms
                last_stream_source = stream_source
                last_mains_freq = mains_freq
                last_ws_downsample_factor = None
            if spectrogram_configuration_changed:
                if spectrogram_filter_changed:
                    logger.info(
                        "EEG spectrogram filter switching: %s -> %s; FFT/waveform filter unchanged",
                        last_spectrogram_filter_mode,
                        spectrogram_filter_mode,
                    )
                spectrogram_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
                spectrogram_filter = None
                spectrogram_filter_signature = None
                last_spectrogram_filter_mode = spectrogram_filter_mode
            if polar_configuration_changed:
                if polar_filter_changed:
                    logger.info(
                        "EEG phase-polar filter switching: %s -> %s; FFT/spectrogram filters unchanged",
                        last_polar_filter_mode,
                        polar_filter_mode,
                    )
                polar_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
                polar_filter = None
                polar_filter_signature = None
                last_polar_filter_mode = polar_filter_mode

            stream_loss_watchdog = getattr(self._bfm, "record_sample_batch_result", None)
            if not callable(stream_loss_watchdog):
                stream_loss_watchdog = None

            try:
                claim_skip = bool(getattr(self._bfm, "stream_claimed", False))
                outcome = None
                if not claim_skip:
                    # the native read runs on the reader thread, which
                    # re-checks the claim immediately before reading.
                    outcome = await self._read_board(
                        self._bfm.board, signal_state, impedance_observed_count
                    )
                    claim_skip = outcome.skipped_for_claim
                if claim_skip:
                    # A stream claim (the two holders are the Arm marker cycle and
                    # register readback; impedance and recovery take no claim) is the
                    # sole destructive reader: a concurrent get_board_data could give
                    # the sample to the wrong reader.  Make no native read.  Best
                    # effort: a worker may take the claim just after this check.  The claim that
                    # suspends the stream-loss watchdog already has it reset every
                    # iteration (as for IMPEDANCE_TEST below); a claim that does not
                    # suspend it is left alone rather than fed a false empty batch.
                    if stream_loss_watchdog is not None and getattr(
                        self._bfm, "_stream_loss_watchdog_suspended", False
                    ):
                        stream_loss_watchdog(signal_state, 0)
                    await asyncio.sleep(self._poll_interval_s)
                    continue
                if outcome.current_count is not None:
                    # IMPEDANCE_TEST on a real board: the reader thread made the
                    # count + newly-arrived-tail peek (see _native_stream_read).
                    current_count = outcome.current_count
                    if current_count < impedance_observed_count:
                        impedance_observed_count = 0
                    if outcome.data is None:
                        # the stream-loss watchdog is suspended (and
                        # continuously reset) for the duration of the
                        # impedance transaction's own destructive read, not
                        # armed against it -- see BrainFlowManager.
                        # record_sample_batch_result.
                        if stream_loss_watchdog is not None:
                            stream_loss_watchdog(signal_state, 0)
                        await asyncio.sleep(self._poll_interval_s)
                        continue
                    impedance_observed_count = current_count
                data = outcome.data
                board_read_time_s = outcome.read_time_s
            except Exception as exc:
                logger.error("get_board_data error: %s", exc)
                if stream_loss_watchdog is not None:
                    stream_loss_watchdog(signal_state, 0)
                await asyncio.sleep(self._poll_interval_s)
                continue

            self._feed_raw_taps(data, signal_state=signal_state)
            try:
                if int(data.shape[1]) > 0:
                    self._batches_since_state_change += 1
            except Exception:  # noqa: BLE001 -- a counter must never end the loop
                pass

            if stream_loss_watchdog is not None:
                newly_lost = stream_loss_watchdog(signal_state, int(data.shape[1]))
                if newly_lost:
                    await self._handle_stream_loss_detected(signal_state)

            wireless_row_metadata = ()
            if hasattr(self._bfm.board, "drain_wireless_row_metadata"):
                wireless_row_metadata = self._bfm.board.drain_wireless_row_metadata()
            recorder = getattr(self._bfm, "protocol_recording_service", None)
            if recorder is None:
                pending_wireless_marker_observations.clear()
            wireless_marker_observations = ()
            if hasattr(self._bfm.board, "drain_wireless_marker_observations"):
                wireless_marker_observations = self._bfm.board.drain_wireless_marker_observations()
                if recorder is not None:
                    pending_wireless_marker_observations.extend(
                        wireless_marker_observations
                    )

            num_samples = data.shape[1]
            if num_samples == 0:
                await asyncio.sleep(self._poll_interval_s)
                continue

            eeg_channels = self._bfm.eeg_channels[:NUM_EEG_CHANNELS]
            if len(eeg_channels) != NUM_EEG_CHANNELS:
                logger.error("Expected %d EEG channels, got %d.", NUM_EEG_CHANNELS, len(eeg_channels))
                await asyncio.sleep(self._poll_interval_s)
                continue

            eeg_data = data[eeg_channels, :]
            sample_rate = int(getattr(self._bfm, "sample_rate", SAMPLE_RATE) or SAMPLE_RATE)
            row_rail_masks = [
                rail_channel_mask(eeg_data[:, col]) for col in range(num_samples)
            ]
            live_rail_mask = 0
            for row_mask in row_rail_masks:
                live_rail_mask |= int(row_mask)
            live_railed_channels = set(
                rail_channels_from_mask(live_rail_mask, channel_count=NUM_EEG_CHANNELS)
            )
            self._bfm.railed_channels = live_railed_channels

            # the LSL local clock at the board read. On the hardware
            # path it was taken on the reader thread right after the native
            # call returned, so a wait for the loop afterwards does
            # not shift it; the emulator path stamps here, as before.
            chunk_read_time_s = (
                board_read_time_s if board_read_time_s is not None else _ar.local_clock()
            )
            sample_timestamps = chunk_sample_timestamps(
                chunk_end_ts=chunk_read_time_s,
                sample_rate_hz=sample_rate,
                num_samples=num_samples,
                previous_sample_ts=last_sample_timestamp_s,
            )
            if sample_timestamps:
                # (record only) save the computer's read time and the sample count with the Run.
                # Nothing checks these values; a failure here is swallowed and never reaches acquisition.
                record_chunk_read = getattr(recorder, "write_chunk_read_time", None)
                if callable(record_chunk_read):
                    try:
                        record_chunk_read(
                            read_time_s=chunk_read_time_s,
                            sample_count=num_samples,
                            sample_rate_hz=sample_rate,
                            first_stamp_s=sample_timestamps[0],
                            last_stamp_s=sample_timestamps[-1],
                            signal_state=signal_state,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.error("chunk read-time record failed (ignored): %s", exc)
                last_sample_timestamp_s = sample_timestamps[-1]
                packet_counters = ()
                acquisition_timestamps_s = ()
                if not wireless_row_metadata:
                    try:
                        package_channel = int(BoardShim.get_package_num_channel(BOARD_ID))
                        timestamp_channel = int(BoardShim.get_timestamp_channel(BOARD_ID))
                        packet_counters = tuple(int(value) for value in data[package_channel, :])
                        acquisition_timestamps_s = tuple(float(value) for value in data[timestamp_channel, :])
                    except (IndexError, TypeError, ValueError):
                        packet_counters = ()
                        acquisition_timestamps_s = ()
                self._append_raw_pre_notch_chunk(
                    eeg_data,
                    sample_timestamps,
                    wireless_row_metadata=wireless_row_metadata,
                    packet_counters=packet_counters,
                    acquisition_timestamps_s=acquisition_timestamps_s,
                )
                self._observe_live_sample_counter(
                    recorder, signal_state, wireless_row_metadata, packet_counters
                )
                diagnostic_marker_callback = self._diagnostic_marker_callback
                if (
                    (recorder is not None or diagnostic_marker_callback is not None)
                    and not self._bfm.is_emulator
                    and getattr(self._bfm, "semantic_marker_transport_status", None)
                    == "physical_raw_aux_active"
                    and getattr(self._bfm, "_semantic_marker_mode_generation", None)
                    == getattr(self._bfm, "connection_generation", None)
                ):
                    try:
                        physical = cyton_daisy_marker_observations(
                            data,
                            sample_timestamps,
                            other_channels=BoardShim.get_other_channels(BOARD_ID),
                            package_channel=BoardShim.get_package_num_channel(BOARD_ID),
                            first_wireless_packet_index=physical_wireless_packet_index,
                            first_command_ordinal=physical_marker_command_ordinal,
                        )
                        for observation in physical:
                            if recorder is not None:
                                recorder.write_wireless_marker_observation(observation)
                            if diagnostic_marker_callback is not None:
                                diagnostic_marker_callback(observation)
                        physical_marker_command_ordinal += len(physical)
                    except (IndexError, TypeError, ValueError) as exc:
                        logger.error("Physical Cyton marker extraction failed closed: %s", exc)
                physical_wireless_packet_index += num_samples
            if recorder is not None and pending_wireless_marker_observations:
                lsl_offset = None
                if wireless_row_metadata and sample_timestamps:
                    lsl_offset = (
                        float(sample_timestamps[-1])
                        - float(wireless_row_metadata[-1].completed_delivery_timestamp_s)
                    )
                for observation in pending_wireless_marker_observations:
                    if lsl_offset is None or observation.host_observation_timestamp_s is None:
                        recorder.write_wireless_marker_observation(observation)
                    else:
                        recorder.write_wireless_marker_observation(
                            observation,
                            host_observation_timestamp_s=(
                                float(observation.host_observation_timestamp_s) + lsl_offset
                            ),
                            host_clock_domain="lsl_local_clock.v1",
                        )
                pending_wireless_marker_observations.clear()
            pending_live_rail_trips = []
            last_live_source_identity = None
            for col, ts in enumerate(sample_timestamps):
                sample = eeg_data[:, col].tolist()
                metadata = wireless_row_metadata[col] if col < len(wireless_row_metadata) else None
                source_sample_identity = (
                    f"wireless-cycle:{metadata.cycle_index}" if metadata is not None else None
                )
                last_live_source_identity = source_sample_identity
                if signal_state == "NORMAL_EEG" and self._bfm.lsl_eeg_outlet is not None:
                    self._bfm.lsl_eeg_outlet.push_sample(sample, ts)
                enqueued = False
                if signal_state == "NORMAL_EEG" and getattr(self._bfm, "protocol_recording_service", None) is not None:
                    enqueued = self._bfm.protocol_recording_service.write_sample(
                        ts,
                        sample,
                        source_sample_identity=source_sample_identity,
                        packet_counter=(
                            # One persisted 16-channel row represents one
                            # complete Cyton+Daisy cycle.  Raw packet production
                            # indices advance by two per row, so using the Daisy
                            # index here falsely marked every healthy row as a
                            # gap.  The counter advances by one per received row;
                            # a lost radio row is spliced as on the real board
                            # (pm256 E, ``emulator_live_packet_counter``).
                            emulator_live_packet_counter(metadata) if metadata is not None else None
                        ),
                    )
                row_rail_mask = row_rail_masks[col]
                active_run = getattr(self._protocol_manager, "active_run", None)
                purpose = str(
                    ((getattr(active_run, "config", None) or {}).get("scientific_purpose") or "")
                ).upper()
                if (
                    signal_state == "NORMAL_EEG"
                    and enqueued
                    and row_rail_mask
                    and purpose == "MAIN_EXPERIMENT"
                ):
                    config = getattr(active_run, "config", None) or {}
                    attempt = config.get("phase7a1_attempt") or {}
                    allocation = config.get("frozen_allocation") or {}
                    pending_live_rail_trips.append({
                        "schema_version": "experiment1_live_rail_trip.v1",
                        "policy_id": RAIL_DETECTION_POLICY_ID,
                        "reason_code": "live_wireless_rail_detected",
                        "run_id": str(getattr(active_run, "run_id", "") or attempt.get("run_id") or ""),
                        "attempt_id": str(attempt.get("attempt_id") or ""),
                        "formal_slot": allocation.get("run_number") or attempt.get("run_number"),
                        "acquisition_purpose": purpose,
                        "observed_at": datetime.now(timezone.utc).isoformat(),
                        "source_sample_identity": source_sample_identity,
                        "rail_channel_mask": int(row_rail_mask),
                        "channels": rail_channel_labels(row_rail_mask, channel_count=NUM_EEG_CHANNELS),
                        "threshold_uv": RAILED_UV_THRESHOLD,
                        "source": "raw_live_wireless",
                        "signal_state": signal_state,
                    })

            if signal_state == "NORMAL_EEG" and sample_timestamps:
                source_identity = last_live_source_identity
                if live_rail_mask:
                    last_railed_index = max(
                        index for index, mask in enumerate(row_rail_masks) if mask
                    )
                    metadata = (
                        wireless_row_metadata[last_railed_index]
                        if last_railed_index < len(wireless_row_metadata)
                        else None
                    )
                    source_identity = (
                        f"wireless-cycle:{metadata.cycle_index}" if metadata is not None else None
                    )
                update_live_rail = getattr(self._bfm, "update_live_rail_observation", None)
                if callable(update_live_rail):
                    update_live_rail(
                        rail_mask=live_rail_mask,
                        observed_at=datetime.now(timezone.utc).isoformat(),
                        source_sample_identity=source_identity,
                        signal_state=signal_state,
                    )
                callback = self._live_rail_safety_callback
                if callback is not None:
                    for trip in pending_live_rail_trips:
                        try:
                            await callback(trip)
                        except Exception as exc:  # pragma: no cover - fail-closed owner logs separately
                            logger.error("Live Main rail safety callback failed: %s", exc)


            if (
                self._emulator_test_recorder is not None
                and self._bfm.is_emulator
                and signal_state == "NORMAL_EEG"
                and getattr(self._protocol_manager, "active_run", None) is None
            ):
                self._emulator_test_recorder.write_eeg_chunk(
                    sample_timestamps,
                    eeg_data,
                    sample_rate_hz=sample_rate,
                    source=STREAM_SOURCE_LIVE,
                )

            dashboard_data = eeg_data
            dashboard_sample_rate = sample_rate
            dashboard_stream_source = STREAM_SOURCE_LIVE
            if stream_source == STREAM_SOURCE_EMULATOR_SD and self._bfm.is_emulator:
                sd_live_data = self._bfm.get_emulator_sd_live_data()
                if sd_live_data is None or sd_live_data.shape[1] == 0:
                    await asyncio.sleep(self._poll_interval_s)
                    continue
                dashboard_data = sd_live_data[:NUM_EEG_CHANNELS, :]
                dashboard_sample_rate = int(getattr(self._bfm, "sd_sample_rate", SAMPLE_RATE) or SAMPLE_RATE)
                dashboard_stream_source = STREAM_SOURCE_EMULATOR_SD

            next_phase_diagnostic_signature = (
                int(dashboard_sample_rate),
                dashboard_stream_source,
            )
            if phase_diagnostic_signature is None:
                phase_diagnostic_signature = next_phase_diagnostic_signature
            elif phase_diagnostic_signature != next_phase_diagnostic_signature:
                phase_diagnostic_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
                phase_diagnostic_snapshot = None
                self._latest_phase_diagnostic_snapshot = None
                phase_diagnostic_signature = next_phase_diagnostic_signature
                phase_buffer_start_sample_index = 0
                phase_next_sample_index = 0
                phase_last_snapshot_end_index = None
                phase_tracker_snapshot = None
                phase_tracker_controller = CoherentFrequencyLockController()
                phase_tracker_last_end_index = None
                phase_stream_generation += 1
            if phase_diagnostic_buffer.shape[1] == 0:
                phase_buffer_start_sample_index = phase_next_sample_index
            phase_diagnostic_buffer = np.concatenate(
                (phase_diagnostic_buffer, dashboard_data), axis=1
            )
            phase_next_sample_index += int(dashboard_data.shape[1])
            source_kind = str(getattr(self._bfm, "source_mode", "hardware"))
            source_identity = (
                "SYNTH-OPENBCI-CYTON-DAISY"
                if source_kind == "emulator"
                else str(getattr(self._bfm, "serial_port", None) or "serial not established")
            )
            source_description = (
                "Synthetic OpenBCI emulator"
                if source_kind == "emulator"
                else f"Cyton+Daisy {getattr(self._bfm, 'serial_port', None) or 'serial not established'}"
            )
            phase_window_samples = int(round(PHASE_WINDOW_SECONDS * dashboard_sample_rate))
            tracker_window_samples = int(round(TRACKER_WINDOW_SECONDS * dashboard_sample_rate))
            if phase_diagnostic_buffer.shape[1] > tracker_window_samples:
                dropped_samples = phase_diagnostic_buffer.shape[1] - tracker_window_samples
                phase_diagnostic_buffer = phase_diagnostic_buffer[:, -tracker_window_samples:]
                phase_buffer_start_sample_index += dropped_samples
            tracker_update_samples = max(
                1,
                int(round(dashboard_sample_rate / TRACKER_UPDATE_HZ)),
            )
            tracker_complete = phase_diagnostic_buffer.shape[1] >= tracker_window_samples
            tracker_update_due = (
                phase_tracker_last_end_index is None
                or phase_next_sample_index - phase_tracker_last_end_index >= tracker_update_samples
            )
            tracker_waiting_became_complete = (
                tracker_complete
                and phase_tracker_snapshot is not None
                and phase_tracker_snapshot.get("status") == "waiting"
            )
            tracker_snapshot_updated = False
            if phase_tracker_snapshot is None or tracker_waiting_became_complete or (
                tracker_complete and tracker_update_due
            ):
                atomic_tracker_window = np.array(
                    phase_diagnostic_buffer, dtype=float, copy=True
                )
                atomic_tracker_window.setflags(write=False)
                phase_tracker_sequence_id += 1
                tracker_candidates = estimate_coherent_frequencies(
                    atomic_tracker_window,
                    sample_rate_hz=dashboard_sample_rate,
                    stream_generation=phase_stream_generation,
                    tracker_sequence_id=phase_tracker_sequence_id,
                    sample_start_index=phase_buffer_start_sample_index,
                    sample_end_index=phase_next_sample_index,
                    unavailable_channels=live_railed_channels,
                    source_kind=source_kind,
                    source_identity=source_identity,
                    source_description=source_description,
                    locked_frequencies_hz=phase_tracker_controller.locked_frequencies_hz,
                )
                phase_tracker_snapshot = phase_tracker_controller.update(tracker_candidates)
                tracker_snapshot_updated = True
                if tracker_complete:
                    phase_tracker_last_end_index = phase_next_sample_index
            if (
                tracker_snapshot_updated
                and phase_tracker_snapshot is not None
                and sample_timestamps
                and signal_state == "NORMAL_EEG"
                and self._protocol_manager is not None
            ):
                try:
                    self._protocol_manager.record_mains_frequency_observation(
                        phase_tracker_snapshot,
                        acquisition_time_s=float(sample_timestamps[-1]),
                    )
                except (OSError, ValueError, csv.Error) as exc:
                    # Descriptive provenance must never interrupt acquisition.
                    logger.error("Could not retain mains-frequency tracker observation: %s", exc)
            phase_update_samples = max(
                1,
                int(round(dashboard_sample_rate / TARGET_DIAGNOSTIC_UPDATE_HZ)),
            )
            complete_window = phase_diagnostic_buffer.shape[1] >= phase_window_samples
            phase_update_due = (
                phase_last_snapshot_end_index is None
                or phase_next_sample_index - phase_last_snapshot_end_index >= phase_update_samples
            )
            waiting_became_complete = (
                complete_window
                and phase_diagnostic_snapshot is not None
                and phase_diagnostic_snapshot.get("status") == "waiting"
            )
            if phase_diagnostic_snapshot is None or waiting_became_complete or (
                complete_window and phase_update_due
            ):
                # Capture exactly one immutable channel-major raw/pre-notch
                # matrix. Both 25-Hz and 50-Hz targets are batch-calculated
                # from this same absolute sample interval.
                atomic_phase_window = np.array(
                    phase_diagnostic_buffer[:, -phase_window_samples:],
                    dtype=float,
                    copy=True,
                )
                atomic_phase_window.setflags(write=False)
                atomic_phase_start_index = (
                    phase_next_sample_index - atomic_phase_window.shape[1]
                )
                phase_diagnostic_sequence_id += 1
                phase_diagnostic_snapshot = build_phase_diagnostic_snapshot(
                    atomic_phase_window,
                    sample_rate_hz=dashboard_sample_rate,
                    stream_generation=phase_stream_generation,
                    diagnostic_sequence_id=phase_diagnostic_sequence_id,
                    sample_start_index=atomic_phase_start_index,
                    sample_end_index=phase_next_sample_index,
                    source_kind=source_kind,
                    source_identity=source_identity,
                    source_description=source_description,
                    unavailable_channels=live_railed_channels,
                    tracker_snapshot=phase_tracker_snapshot,
                )
                self._latest_phase_diagnostic_snapshot = phase_diagnostic_snapshot
                # The exact two-second excerpt remains backend-owned until an
                # explicit diagnostic export. Keep routine WebSocket updates
                # compact while preserving the existing raw-fold tail.
                phase_snapshot_for_payload = dict(phase_diagnostic_snapshot)
                phase_snapshot_for_payload.pop("raw_excerpt", None)
                if complete_window:
                    phase_last_snapshot_end_index = phase_next_sample_index

            next_filter_signature = (
                filter_mode,
                int(dashboard_sample_rate),
                mains_freq,
                dashboard_stream_source,
            )
            if display_filter is None or display_filter_signature != next_filter_signature:
                display_filter = StreamingDisplayFilter(
                    channel_count=NUM_EEG_CHANNELS,
                    sample_rate_hz=dashboard_sample_rate,
                    filter_mode=filter_mode,
                    mains_freq=mains_freq,
                    env_noise_mode=OPENBCI_GUI_ENV_NOISE_MODE,
                )
                display_filter_signature = next_filter_signature
                logger.info(
                    "EEG causal display filter active: mode=%s sample_rate=%sHz source=%s; persistent state spans polling chunks",
                    filter_mode,
                    dashboard_sample_rate,
                    dashboard_stream_source,
                )
            display_data = display_filter.process(dashboard_data)

            next_spectrogram_filter_signature = (
                spectrogram_filter_mode,
                int(dashboard_sample_rate),
                mains_freq,
                dashboard_stream_source,
            )
            if (
                spectrogram_filter is None
                or spectrogram_filter_signature != next_spectrogram_filter_signature
            ):
                spectrogram_filter = StreamingDisplayFilter(
                    channel_count=NUM_EEG_CHANNELS,
                    sample_rate_hz=dashboard_sample_rate,
                    filter_mode=spectrogram_filter_mode,
                    mains_freq=mains_freq,
                    env_noise_mode=OPENBCI_GUI_ENV_NOISE_MODE,
                )
                spectrogram_filter_signature = next_spectrogram_filter_signature
                logger.info(
                    "EEG causal spectrogram filter active: mode=%s sample_rate=%sHz source=%s",
                    spectrogram_filter_mode,
                    dashboard_sample_rate,
                    dashboard_stream_source,
                )
            spectrogram_data = spectrogram_filter.process(dashboard_data)

            next_polar_filter_signature = (
                polar_filter_mode,
                int(dashboard_sample_rate),
                mains_freq,
                dashboard_stream_source,
            )
            if (
                polar_filter is None
                or polar_filter_signature != next_polar_filter_signature
            ):
                polar_filter = StreamingDisplayFilter(
                    channel_count=NUM_EEG_CHANNELS,
                    sample_rate_hz=dashboard_sample_rate,
                    filter_mode=polar_filter_mode,
                    mains_freq=mains_freq,
                    env_noise_mode=OPENBCI_GUI_ENV_NOISE_MODE,
                )
                polar_filter_signature = next_polar_filter_signature
                logger.info(
                    "EEG causal phase-polar filter active: mode=%s sample_rate=%sHz source=%s",
                    polar_filter_mode,
                    dashboard_sample_rate,
                    dashboard_stream_source,
                )
            polar_data = polar_filter.process(dashboard_data)

            if filter_mode != "raw":
                ws_downsample_factor = dashboard_display_downsample_factor(
                    sample_rate_hz=dashboard_sample_rate,
                    stream_window_ms=self._stream_window_ms,
                    filter_mode=filter_mode,
                )
                display_mode = "filtered"
            else:
                ws_downsample_factor = dashboard_display_downsample_factor(
                    sample_rate_hz=dashboard_sample_rate,
                    stream_window_ms=self._stream_window_ms,
                    filter_mode="raw",
                )
                display_mode = "raw"
            display_sample_rate = dashboard_sample_rate / ws_downsample_factor
            if last_ws_downsample_factor is not None and ws_downsample_factor != last_ws_downsample_factor:
                display_buffer = np.zeros((NUM_EEG_CHANNELS, 0), dtype=float)
            last_ws_downsample_factor = ws_downsample_factor
            display_buffer = np.concatenate((display_buffer, display_data), axis=1)
            ws_chunk, display_buffer = build_dashboard_display_chunk(
                display_buffer,
                downsample_factor=ws_downsample_factor,
            )
            spectrogram_buffer = np.concatenate(
                (spectrogram_buffer, spectrogram_data), axis=1
            )
            spectrogram_chunk, spectrogram_buffer = build_dashboard_display_chunk(
                spectrogram_buffer,
                downsample_factor=ws_downsample_factor,
            )
            polar_buffer = np.concatenate((polar_buffer, polar_data), axis=1)
            polar_chunk, polar_buffer = build_dashboard_display_chunk(
                polar_buffer,
                downsample_factor=ws_downsample_factor,
            )

            if ws_chunk:
                mains_interference_enabled = None
                if self._bfm.is_emulator:
                    reported_enabled = getattr(
                        self._bfm.board,
                        "mains_interference_enabled",
                        None,
                    )
                    if isinstance(reported_enabled, bool):
                        mains_interference_enabled = reported_enabled
                payload = build_eeg_chunk_payload(
                    ws_chunk=ws_chunk,
                    display_sample_rate_hz=display_sample_rate,
                    display_window_samples=ws_downsample_factor,
                    display_mode=display_mode,
                    mains_freq_hz=int(getattr(self._bfm, "mains_freq", 50) or 50),
                    filter_mode=filter_mode,
                    source=getattr(self._bfm, "source_mode", "hardware"),
                    spectrogram_chunk=spectrogram_chunk,
                    spectrogram_filter_mode=spectrogram_filter_mode,
                    polar_chunk=polar_chunk,
                    polar_filter_mode=polar_filter_mode,
                    phase_cycle_diagnostic=phase_snapshot_for_payload,
                    mains_interference_enabled=mains_interference_enabled,
                    stream_source=dashboard_stream_source,
                    railed_channels=sorted(live_railed_channels),
                    signal_state=signal_state,
                    impedance_context={
                        "frequency_hz": 31.5,
                        "channel": getattr(self._bfm, "_impedance_active_channel", None),
                        "index": getattr(self._bfm, "_impedance_progress_index", None),
                        "total": getattr(self._bfm, "_impedance_progress_total", None),
                    } if signal_state == "IMPEDANCE_TEST" else {},
                )
                # Historical waveform refill does not need the comparatively
                # large transient phase snapshot: the history store packs each
                # block of payloads into numpy arrays (pm398) and keeps
                # ``phase_cycle_diagnostic`` as None, as it always served it.
                self._append_history_payload(payload)
                # Enqueue only (drop-oldest per client) the stream reader never
                # waits for a browser (1.035 s stall on a dead tab).
                # Not sent to headset pages: vr.html never handles eeg_chunk.
                await broadcast_typed(
                    self._ws_mgr, json.dumps(payload), kind="frame", exclude_roles=("vr",)
                )

            await asyncio.sleep(self._poll_interval_s)

        logger.info("EEG stream loop exited.")
