"""Deterministic isolated Experiment 1 synthetic acquisition runtime."""

from __future__ import annotations

import asyncio
import json
import math
import secrets
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable

import numpy as np

from eeg.acquisition import (
    AcquisitionPurposeController,
    AttemptRegistry,
    FrozenAllocationRuntime,
)
from eeg.acquisition.continue_readiness import evaluate_continue_readiness
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.operator_mode import OperatorMode, operator_mode_record
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.operator_flow import ProtocolOperatorFlow
from eeg.operator_guidance import ProtocolOperatorGateManager
from eeg.protocol_execution import ProtocolConductor, build_execution_plan
from eeg.protocols import ProtocolRunManager, SDDropzoneService
from eeg.protocols.manifest_writer import OrderedManifestWriter
from eeg.research_provenance import ResearchProvenanceStore, verify_raw_inventory
from emulators.openbci import (
    DEFAULT_VR_SPATIAL_PROFILE_ID,
    FP1_FP2_VR_SPATIAL_PROFILE_ID,
    SyntheticOpenBCIBoard,
)
from emulators.synthetic_physical_card import (
    DEFAULT_MODEL as PHYSICAL_CARD_MODEL,
    build_physical_card,
)
from emulators.quest import _make_png

from .contracts import ClockMode, SYNTHETIC_WARNING_FULL, TestingWorkflowConfig
from .synthetic_source import (
    SyntheticSourceRef,
    _spatial_profile_id,
    load_replay_spec,
    publish_synthetic_source,
    run_intercept_from_spec,
    verify_synthetic_source,
)


ProgressCallback = Callable[[dict], None]
CapacityCheckCallback = Callable[[str], object]
SYNTHETIC_MARKER_OBSERVATION_PHASE_S = 0.002


def _run_boundary_marker_byte_counts(marker_bytes: np.ndarray) -> tuple[int, int]:
    """Marker bytes taken by every RUN_START copy at the head and RUN_END copy at the tail.

    A frame may be transmitted more than once, so the head can hold several
    RUN_START copies and the tail several RUN_END copies. The non-zero stream is
    decoded and each decoded frame's encoded length is summed.
    """

    from emulators.semantic_marker_codec import (
        FrameType,
        decode_marker_bytes,
        encode_frame,
    )

    stream = bytes(int(value) for value in marker_bytes if int(value))
    decoded = decode_marker_bytes(stream)
    if decoded.diagnostics:
        raise RuntimeError(
            "Synthetic marker stream does not decode cleanly: "
            f"{decoded.diagnostics[0].detail}"
        )
    lengths = [(frame.frame_type, len(encode_frame(frame).marker_bytes)) for frame in decoded.frames]
    if sum(length for _, length in lengths) != len(stream):
        raise RuntimeError("Synthetic marker stream has bytes outside any decoded frame")

    def run_edge(items, kind) -> int:
        total = 0
        for frame_type, length in items:
            if frame_type is not kind:
                break
            total += length
        return total

    return (
        run_edge(lengths, FrameType.RUN_START),
        run_edge(reversed(lengths), FrameType.RUN_END),
    )


def write_synthetic_physical_card(path: Path, sd_batch, model=None) -> Path:
    """Write the authoritative batch as a physical v3.1.2 card file."""

    marker_bytes = np.array(
        [int(frame.marker_byte) for frame in sd_batch.marker_frames], dtype=np.int64
    )
    start_bytes, end_bytes = _run_boundary_marker_byte_counts(marker_bytes)
    card = build_physical_card(
        np.asarray(sd_batch.values_uv, dtype="<f8"),
        marker_bytes,
        model or PHYSICAL_CARD_MODEL,
        run_start_frame_count=start_bytes,
        run_end_frame_count=end_bytes,
    )
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(card.data)
    return destination


def _passing_impedance(z_kohm: float) -> dict:
    return {
        "channels": {
            f"CH{index:02d}": {"z_kohm": z_kohm, "status": "OK"}
            for index in range(1, 17)
        }
    }


def _verify_epoch_sample_contract(epoch_index: list[dict]) -> dict:
    """Verify observed extraction counts before advertising the nominal contract."""

    unexpected = [
        {
            "sequence_index": int(epoch["sequence_index"]),
            "wireless": int((epoch.get("live") or {}).get("count") or 0),
            "sd": int((epoch.get("sd") or {}).get("count") or 0),
        }
        for epoch in epoch_index
        if int((epoch.get("live") or {}).get("count") or 0) != 1250
        or int((epoch.get("sd") or {}).get("count") or 0) != 2500
    ]
    if len(epoch_index) != 96 or unexpected:
        raise RuntimeError(
            "Synthetic extraction violated the exact 96-epoch, "
            "1,250/2,500-sample contract: "
            f"epoch_count={len(epoch_index)}, unexpected={unexpected[:8]}"
        )
    return {
        "status": "pass",
        "epochs_verified": len(epoch_index),
        "samples_per_epoch": {"wireless": 1250, "sd": 2500},
    }


def emulated_authoritative_seconds_per_host_second(card_model=None) -> float:
    """The emulated board's sample clock against the host clock in a synthetic Run (pm256, F; pm258).

    Chosen so the synthetic world is consistent on both clocks. The declared record's
    factor is board seconds per computer second = card rows per host second / 250. The
    emulated card writes ``1 + clock_drift_ppm`` card rows per authoritative sample
    (``emulators.synthetic_physical_card``: the card's drift against the live stream,
    which is what the live-stamp card fit sees), so the authoritative clock runs at
    ``factor / (1 + ppm)`` against the host and the card at exactly ``250 x factor`` rows
    per host second. The emulated page runs at D x factor on the computer clock
    (``vr.declared_rate_check.emulator_frame_rate_hz``), so the per-Run computer-clock
    check (record factor) and quality limit 16 (the Run's own board rate against the
    host, ``host_placement.board_rate_hz_vs_host``) both read the declared rate D.
    Without a valid record, the factor is 1.0 (the page then keeps its nominal label too).
    """

    from emulators.openbci import declared_board_clock_factor  # the live emulator's same factor

    return declared_board_clock_factor() / float((card_model or PHYSICAL_CARD_MODEL).rate_factor)


class SyntheticAcquisitionClock:
    """Advance nominal acquisition time while preserving exact sample counts.

    ``value_s`` is the host clock (CLOCK_MONOTONIC: protocol deadlines, marker send
    times). The emulated board's sample clock runs ``authoritative_seconds_per_host_second``
    (k) seconds per host second (1.0 by default; a synthetic Run passes
    ``emulated_authoritative_seconds_per_host_second()``): one live cycle (two
    authoritative samples) takes ``1 / (125 k)`` host seconds. The live stream is stamped 8 ms per delivered
    row from its own anchor, as BrainFlow stamps it (``chunk_sample_timestamps``), so the
    live stamps keep the board's pace, not the host's.
    """

    def __init__(
        self,
        board_manager,
        manager,
        *,
        mode: ClockMode,
        progress: ProgressCallback | None = None,
        offset_s: float = 1000.0,
        authoritative_seconds_per_host_second: float = 1.0,
    ) -> None:
        factor = float(authoritative_seconds_per_host_second)
        if not (math.isfinite(factor) and factor > 0.0):
            raise ValueError("authoritative_seconds_per_host_second must be a positive finite number")
        self.board_manager = board_manager
        self.manager = manager
        self.mode = mode
        self.value_s = float(offset_s)
        self.authoritative_seconds_per_host_second = factor
        #: the live-stream stamp anchor: advances on the board's pace (equals ``value_s`` at factor 1)
        self._live_value_s = float(offset_s)
        self.nominal_elapsed_s = 0.0
        self._progress = progress
        self._authoritative_segments: list[tuple[int, np.ndarray]] = []
        # the host time of an authoritative frame, for the per-byte marker send times in the evidence.
        board_manager.board.semantic_marker_host_time_s = self._frame_host_time_s

    def _frame_host_time_s(self, frame_index: int) -> float:
        """Host time of the stream cycle that carries authoritative frame ``frame_index`` (two frames per cycle)."""

        board = self.board_manager.board
        return self.value_s + (frame_index / 2.0 - float(board._stream_sample_index)) / (
            125.0 * self.authoritative_seconds_per_host_second
        )

    def now(self) -> float:
        return self.value_s

    async def sleep(self, seconds: float) -> None:
        duration = max(0.0, float(seconds))
        if duration == 0.0:
            await asyncio.sleep(0)
            return
        exact_cycle_count = duration * 125.0 * self.authoritative_seconds_per_host_second
        nearest_cycle_count = round(exact_cycle_count)
        cycle_count = max(
            1,
            int(
                nearest_cycle_count
                if abs(exact_cycle_count - nearest_cycle_count) < 1e-9
                else math.ceil(exact_cycle_count)
            ),
        )
        board = self.board_manager.board
        remaining = cycle_count
        while remaining:
            chunk_cycles = min(125, remaining)
            wall_sleep_s = (chunk_cycles / 125.0) * self.mode.wall_time_scale
            if wall_sleep_s:
                await asyncio.sleep(wall_sleep_s)
            else:
                await asyncio.sleep(0)
            start_cycle = int(board._stream_sample_index)
            source_start = 2 * start_cycle
            source_count = 2 * chunk_cycles
            source_batch = board.generate_authoritative_batch(
                start_index=source_start,
                frame_count=source_count,
            )
            self._authoritative_segments.append(
                (source_start, np.array(source_batch.values_uv, copy=True))
            )
            batch = board.generate_wireless_samples(
                start_cycle=start_cycle,
                num_rows=chunk_cycles,
            )
            host_offset = self._live_value_s - float(
                batch.rows[0].completed_delivery_timestamp_s
            )
            for metadata, values in zip(
                batch.rows, batch.values_uv.T, strict=True
            ):
                cyton_pair = metadata.cyton_source_indices
                daisy_pair = metadata.daisy_source_indices
                source_identity = (
                    f"wireless-cycle:{metadata.cycle_index};"
                    f"cyton:{cyton_pair[0]},{cyton_pair[1]};"
                    f"daisy:{daisy_pair[0]},{daisy_pair[1]};"
                    f"packets:{(2 * metadata.cycle_index) % 256},"
                    f"{(2 * metadata.cycle_index + 1) % 256}"
                )
                if not self.manager.write_sample(
                    host_offset + float(metadata.completed_delivery_timestamp_s),
                    values.tolist(),
                    source_sample_identity=source_identity,
                    # pm256 E: one count per row the host received (``host_row_index``),
                    # as the live stream path does (``emulator_live_packet_counter``); with
                    # no lost row this is the cycle index, as before, and a loss campaign's
                    # spliced stream is not a recording discontinuity.
                    packet_counter=metadata.host_row_index % 256,
                ):
                    raise RuntimeError("Synthetic wireless sample was not recorded")
            for observation in batch.marker_observations:
                if not self.manager.write_wireless_marker_observation(
                    observation,
                    host_observation_timestamp_s=(
                    host_offset
                    + float(observation.host_observation_timestamp_s)
                    + SYNTHETIC_MARKER_OBSERVATION_PHASE_S
                ),
                    host_clock_domain="lsl_local_clock.v1",
                ):
                    raise RuntimeError("Synthetic marker observation was not recorded")
            board._stream_sample_index += chunk_cycles
            board_elapsed = chunk_cycles / 125.0
            elapsed = board_elapsed / self.authoritative_seconds_per_host_second
            self.value_s += elapsed
            self._live_value_s += board_elapsed
            self.nominal_elapsed_s += elapsed
            remaining -= chunk_cycles
            writer = getattr(self.manager, "_writer", None)
            integrity = getattr(writer, "_integrity", None)
            queue = getattr(integrity, "_queue", None)
            while queue is not None and queue.qsize() > 2048:
                await asyncio.sleep(0.001)
            if self._progress:
                self._progress(
                    {
                        "stage": "acquisition",
                        "nominal_elapsed_s": self.nominal_elapsed_s,
                    }
                )

    def materialize_authoritative_batch(self, frame_count: int):
        """Return captured 250-Hz values without regenerating final-state EEG.

        The board call supplies immutable clock/marker metadata only. Scientific
        EEG values are filled exclusively from segments captured while the
        conductor advanced the condition timeline. Any requested post-recording
        tail remains zero and is outside retained protocol intervals.
        """

        board = self.board_manager.board
        batch = board.generate_authoritative_batch(
            start_index=0,
            frame_count=int(frame_count),
        )
        values = np.zeros_like(batch.values_uv)
        expected_start = 0
        for start, segment in self._authoritative_segments:
            if start != expected_start:
                raise RuntimeError(
                    "Synthetic authoritative timeline is not contiguous: "
                    f"expected {expected_start}, observed {start}"
                )
            stop = start + int(segment.shape[1])
            if stop > values.shape[1]:
                raise RuntimeError("Synthetic authoritative timeline exceeds SD handoff")
            values[:, start:stop] = segment
            expected_start = stop
        return replace(batch, values_uv=values)


class Fp1Fp2SyntheticOpenBCIBoard(SyntheticOpenBCIBoard):
    """Testing-only emulator board: the display effect on CH01/CH02 only (pm242 ruling 4).

    Lives here, in the headless testing runtime, and nowhere else: the operator
    server's emulator (eeg.board) and the real-device path never import it, so it
    cannot reach a normal operator Run or a real board. Selected only through
    ``SyntheticBoardManager(vr_spatial_profile="fp1_fp2_only")``.
    """

    vr_spatial_profile_id = FP1_FP2_VR_SPATIAL_PROFILE_ID


_BOARD_BY_SPATIAL_PROFILE = {
    DEFAULT_VR_SPATIAL_PROFILE_ID: SyntheticOpenBCIBoard,
    FP1_FP2_VR_SPATIAL_PROFILE_ID: Fp1Fp2SyntheticOpenBCIBoard,
}


class SyntheticBoardManager:
    is_streaming = True
    is_emulator = True
    sample_rate = 125
    sd_sample_rate = 250
    source_mode = "emulator"
    # the card this runtime writes is physical v3.1.2, not provisional.
    sd_source_kind = "physical_openbci_cyton_daisy"
    mains_freq = 50
    board_id = "SYNTHETIC_CYTON_DAISY"
    serial_port = "EMULATOR"

    def __init__(
        self, sd_root: Path, *, seed: int,
        vr_spatial_profile: str = DEFAULT_VR_SPATIAL_PROFILE_ID,
    ) -> None:
        board_class = _BOARD_BY_SPATIAL_PROFILE.get(str(vr_spatial_profile))
        if board_class is None:
            raise ValueError(f"Unknown synthetic display spatial profile: {vr_spatial_profile!r}")
        self.board = board_class(sd_root=sd_root, seed=int(seed))
        # The isolated testing runtime owns both emulators. Refresh H1-H3 are
        # gated on Quest-emulator activation as well as display wake state.
        self.board.set_vr_emulator_active(True)
        self.clock = None
        self.manager = None

    def push_marker(self, marker: str, ts=None) -> float:
        timestamp = float(ts if ts is not None else self.clock.now())
        self.manager.write_marker(timestamp, marker)
        # P10: the rich protocol marker is NOT fed to ``board.ingest_marker``.
        # The runtime drives the board's display state itself (set_condition,
        # the synthetic Quest), and ingest_marker's text match takes any JSON
        # number 72/80/90/120 (e.g. "sequence_index":72) as a refresh rate,
        # which silently changed the synthetic display rate mid-Run; the
        # managed path's post-epoch audit now catches exactly that.
        return timestamp

    def start_emulated_sd_recording(
        self, duration, *, run_id=None, hypothesis_name=None
    ) -> dict:
        return {
            "status": "started",
            "duration": duration,
            "sd_card": {
                "path": str(self.board.sd_recorder.root_dir / "OBCI_01.TXT"),
                "run_id": run_id,
                "hypothesis_name": hypothesis_name,
                "sample_rate_hz": 250,
            },
        }


SYNTHETIC_QUEST_EVIDENCE_PROVENANCE = "synthetic_isolated_runtime_quest_state.v1"


class SyntheticQuestState:
    """The synthetic Quest 2 the isolated runtime owns: no headset, no ADB.

    Every value is read from the synthetic board's own VR state (the board is
    what the synthetic EEG signal is generated from), so the refresh evidence
    and the signal describe the same synthetic display. A refresh request
    changes the board's rate immediately (the synthetic headset switches at
    once); the visual state is whatever the conductor last commanded.
    """

    def __init__(self, board) -> None:
        self.board = board

    def _awake(self) -> bool:
        return bool(self.board.vr_display_active)

    def emulator_status(self) -> dict:
        awake = self._awake()
        return {
            "enabled": True,
            "synthetic_active_rate_hz": int(self.board.refresh_rate_hz),
            "wakefulness": "Awake" if awake else "Asleep",
            "browser_running": True,
            "browser_is_visible_vr": awake,
            "immersive": awake,
            "visual_state": str(self.board.visual_state),
            "brightness_percent": 100,
            "synthetic": True,
        }

    def force_refresh_rate(self, hz: int) -> dict:
        self.board.set_condition(rate_hz=int(hz))
        return {
            "status": "ok",
            "synthetic": True,
            "message": f"Synthetic Quest refresh set to {int(hz)} Hz (no headset).",
            "refresh_rate": self.refresh_rate_status(),
        }

    def refresh_rate_status(self) -> dict:
        rate = int(self.board.refresh_rate_hz)
        return {
            "status": "ok",
            "synthetic": True,
            "adb_configured_rate_hz": rate,
            "adb_active_mode_hz": float(rate),
            "display_refresh_rate_hz": rate,
        }

    def refresh_evidence_snapshot(self, refresh: dict | None = None) -> dict:
        refresh = dict(refresh) if refresh is not None else self.refresh_rate_status()
        awake = self._awake()
        return {
            "status": "ok",
            "synthetic": True,
            "refresh_rate": refresh,
            "adb_active_mode_hz": refresh.get("adb_active_mode_hz"),
            "display_active": awake,
            "headset_wake_state": "Awake" if awake else "Asleep",
            "browser_visible_vr": awake,
            "brightness_percent": 100,
            "continuous_brightness_observable": True,
            "evidence_provenance": SYNTHETIC_QUEST_EVIDENCE_PROVENANCE,
        }


class _NoHeadsetSockets:
    """The refresh coordinator's socket sink: the isolated runtime has no pages."""

    async def send_session(self, *_args, **_kwargs) -> int:
        return 0

    async def broadcast(self, *_args, **_kwargs) -> None:
        return None


class SyntheticProtocolRuntime:
    """The isolated runtime behind a synthetic (PIPELINE_TEST) Run.

    P10 (inventory cluster 6, Option 6-CONVERT): a synthetic Run takes the same
    managed WHITE boundary structure on the non-formal policy (0.5 s
    post-restoration settling, synthetic evidence); not the Main
    refresh-adherence procedure or its approved settling. The managed-refresh
    hooks below drive the real
    ``QuestRefreshCoordinator`` on the emulator policy, with
    :class:`SyntheticQuestState` standing in for the headset, exactly as the
    application's own emulator path does (``AppProtocolRuntime``), and the
    coordinator writes its usual ``quest_refresh/`` evidence into the Run.
    """

    def __init__(
        self,
        clock: SyntheticAcquisitionClock,
        *,
        progress: ProgressCallback | None = None,
        protocol_manager=None,
    ) -> None:
        self.clock = clock
        self._progress = progress
        self.quest = SyntheticQuestState(clock.board_manager.board)
        self.refresh_coordinator = None
        if protocol_manager is not None:
            from types import SimpleNamespace

            from vr.refresh_verification import QuestRefreshCoordinator

            self.refresh_coordinator = QuestRefreshCoordinator(
                quest_service=self.quest,
                vr_device=SimpleNamespace(state=SimpleNamespace(
                    selected_mode=SimpleNamespace(value="emulator"),
                    selection_revision=1,
                )),
                ws_manager=_NoHeadsetSockets(),
                protocol_manager=protocol_manager,
                monotonic_clock=clock.now,
                sleep=clock.sleep,
            )

    async def sleep(self, seconds):
        await self.clock.sleep(seconds)

    def _coordinator(self):
        if self.refresh_coordinator is None:
            raise RuntimeError(
                "The synthetic runtime was built without its refresh coordinator "
                "(protocol_manager missing); a refresh-managed boundary cannot run."
            )
        return self.refresh_coordinator

    async def read_quest_active_mode_pre_request(self) -> dict:
        """one active-mode read before the first request (synthetic, no ADB)."""

        return self.quest.refresh_rate_status()

    async def prepare_quest_refresh(
        self, run_id, block, *, same_rate: bool, policy_name=None,
        evidence_same_rate: bool = False, same_rate_basis=None,
    ) -> dict:
        """Request and verify one refresh revision on the synthetic Quest.

        Mirrors ``AppProtocolRuntime.prepare_quest_refresh`` on the emulator:
        request, one active-mode read, then deterministic synthetic evidence
        decided by the real verification engine.
        """

        from eeg.app_runtime.shared import _without_binary_content

        coordinator = self._coordinator()
        refresh = await coordinator.begin_request(
            run_id=str(run_id),
            condition_id=str(block.condition_id),
            sequence_index=int(block.index),
            requested_target_rate_hz=int(block.rate_hz),
            same_rate=bool(same_rate),
            policy_name=policy_name,
            evidence_same_rate=bool(evidence_same_rate),
            same_rate_basis=same_rate_basis,
        )
        command_started = coordinator.monotonic_now()
        command = (
            {"status": "not_applicable", "reason": "same_rate_boundary_skips_refresh_request"}
            if same_rate
            else self.quest.force_refresh_rate(int(block.rate_hz))
        )

        async def read_refresh() -> dict:
            return self.quest.refresh_rate_status()

        async def read_snapshot(verdict_read: dict) -> dict:
            return self.quest.refresh_evidence_snapshot(refresh=verdict_read)

        from eeg.app_runtime.protocol_bridge import ADB_ACTIVE_MODE_VERIFICATION_LIMIT_S

        command_elapsed = max(0.0, coordinator.monotonic_now() - command_started)
        verified, snapshot = await coordinator.verify_headset_active_mode(
            refresh.refresh_revision,
            read_refresh=read_refresh,
            read_snapshot=read_snapshot,
            timeout_s=max(0.0, ADB_ACTIVE_MODE_VERIFICATION_LIMIT_S - command_elapsed),
        )
        time_to_match = verified.adb_active_mode_time_to_match_s
        result = await coordinator.synthesize_emulator_evidence(refresh.refresh_revision)
        return {
            **result.to_dict(),
            "adb_verification_time_s": (
                command_elapsed + float(time_to_match) if time_to_match is not None else None
            ),
            "refresh_command": _without_binary_content(command),
            "headset_snapshot": _without_binary_content(snapshot),
        }

    async def post_epoch_quest_refresh_audit(self, refresh_revision: int) -> dict:
        from eeg.app_runtime.shared import _without_binary_content

        coordinator = self._coordinator()
        snapshot = self.quest.refresh_evidence_snapshot()
        result = await coordinator.add_headset_snapshot(refresh_revision, snapshot)
        await coordinator.finalize_retained(
            refresh_revision, post_audit_complete=snapshot.get("status") == "ok"
        )
        return {
            "refresh_revision": refresh_revision,
            "post_epoch_audit": _without_binary_content(snapshot),
            "verification_status": result.verification_status,
            "retained_adherence_status": result.retained_adherence_status,
            "invalidation_reasons": list(result.invalidation_reasons),
            "abort_run_requested": bool(result.threshold_status.get("abort_run_requested")),
        }

    async def start_quest_refresh_retained(self, refresh_revision: int, marker_linkage: dict) -> dict:
        result = await self._coordinator().start_retained(refresh_revision, marker_linkage)
        return result.to_dict()

    async def attach_quest_refresh_screenshot(self, refresh_revision: int, screenshot: dict) -> dict:
        return self._coordinator().attach_screenshot(refresh_revision, screenshot).to_dict()

    async def show_vr_evidence_overlay(self, run_id, evidence) -> int:
        # The excluded evidence overlay sits on the WHITE scene.
        self.clock.board_manager.board.set_condition(visual_state="WHITE")
        self._evidence_overlay_visible = True
        return 1

    async def restore_vr_pure_white(self, run_id, *, ack_condition_id=None) -> int:
        self.clock.board_manager.board.set_condition(visual_state="WHITE")
        self._evidence_overlay_visible = False
        return 1

    async def close_refresh_evidence(self) -> None:
        if self.refresh_coordinator is not None:
            await self.refresh_coordinator.shutdown()

    async def send_vr_condition(self, run_id, block, plan):
        self.clock.board_manager.board.set_condition(
            visual_state=block.visual_state, rate_hz=int(block.rate_hz)
        )
        return 1

    async def send_vr_visual_state(self, run_id, block, plan):
        # Visual state only: the refresh path owns the rate.
        self.clock.board_manager.board.set_condition(visual_state=block.visual_state)
        return 1

    async def send_vr_black(self, run_id, reason):
        # Pre- and post-baseline blackout only (headset asleep); no boundary is BLACK.
        self.clock.board_manager.board.set_condition(visual_state="BLACK")
        return 1

    async def set_vr_refresh_rate(self, hz):
        self.clock.board_manager.board.set_condition(
            visual_state="WHITE", rate_hz=int(hz)
        )
        return {
            "status": "ok",
            "refresh_rate": {"display_refresh_rate_hz": int(hz)},
        }

    async def prepare_vr_ack(self, run_id, condition_id):
        return None

    async def wait_for_vr_ack(self, run_id, condition_id, timeout_s):
        return {
            "type": "protocol_condition_ack",
            "run_id": run_id,
            "condition_id": condition_id,
            "source": "synthetic_testing_runtime",
            # The synthetic page acknowledges the visual state it now shows
            # (the managed path requires WHITE before a refresh verification).
            "visual_state": str(self.clock.board_manager.board.visual_state),
            # G6: the synthetic page reports the evidence panel state it holds.
            "evidence_overlay_visible": bool(getattr(self, "_evidence_overlay_visible", False)),
        }

    async def vr_ack_source_ready(self, run_id):
        return True

    async def disable_screen_timeout_for_experiment(self):
        return {"status": "ok"}

    async def restore_screen_timeout_default(self):
        return {"status": "ok"}

    async def force_vr_sleep(self):
        self.clock.board_manager.board.set_vr_display_active(False)
        return {"status": "ok"}

    async def force_vr_wake(self):
        self.clock.board_manager.board.set_vr_display_active(True)
        return {"status": "ok"}

    async def dim_display_for_baseline(self):
        return await self.force_vr_sleep()

    async def restore_display_from_baseline(self):
        return await self.force_vr_wake()

    async def enter_immersive_for_experiment(
        self, launch_url=None, *, relaunch=True, attempt=1
    ):
        #  (eeg/protocol_execution/conductor.py) the
        # conductor now confirms an attempt only from status=="ok" and
        # stage=="verified" (the page-reported WebXR session confirmation),
        # not from the screengrab probe alone -- keep this synthetic double
        # in sync with that contract so the synthetic campaign path confirms
        # immersive entry as it did before.
        return {"status": "ok", "stage": "verified", "launch_url": launch_url, "attempt": attempt}

    async def capture_screenshot(self):
        return {
            "status": "ok",
            "content": _make_png(4, 4, "WHITE", 100, 0),
            "synthetic": True,
        }

    async def run_preflight_impedance(self, run_id, hypothesis_name):
        return _passing_impedance(5.0)

    async def run_postflight_impedance(self, run_id, hypothesis_name):
        return _passing_impedance(8.0)

    async def stop_eeg_stream(self):
        return {"status": "stopped"}

    async def broadcast_event(self, message):
        if self._progress:
            self._progress({"stage": "protocol", "protocol": message})


async def _execute_synthetic_acquisition(
    workspace: Path,
    config: TestingWorkflowConfig,
    *,
    progress: ProgressCallback | None = None,
    synthetic_source_ref: dict | None = None,
    config_fingerprint: str | None = None,
) -> dict:
    """Run synthetic acquisition through the current physical-SD handoff.

    ``config_fingerprint`` (Dry
    Run 3 gap) the Arm-bound ``eeg.study_config.fingerprint`` value the
    campaign's own required rehearsal Arm attempt already froze into its
    session manifest (``eeg.testing.arm_gate.require_rehearsal_arm`` ->
    ``eeg.routes_arm.attempt_arm``) -- threaded through here into
    ``protocol_config`` so ``ProtocolRunManager.start`` stamps it onto this
    Run's own canonical ``run_manifest.json``, the same way ``operator_mode``
    and the resolved ``virtual_clock`` already are. Optional so a caller that never went through Arm (existing
    unit tests, ``execute_synthetic_single_run`` invoked without an Arm
    manifest) is unaffected.
    """

    config.validate()
    workflow_started = time.perf_counter()
    stage_started = workflow_started
    stage_timings_s: dict[str, float] = {}
    if config.profile_id not in {
        "synthetic_single_run.v1",
        "synthetic_full_campaign.v1",
    }:
        raise ValueError("This executor accepts only synthetic Run profiles")
    source_ref = None
    if synthetic_source_ref is not None:
        source_ref = verify_synthetic_source(SyntheticSourceRef(**synthetic_source_ref))
        source_spec = load_replay_spec(source_ref)
        if int(source_spec["seed"]) != int(config.seed) or int(source_spec["run_slot"]) != int(config.run_slot):
            raise ValueError("synthetic source seed/slot does not match acquisition configuration")
        if _spatial_profile_id(source_spec) != str(config.vr_spatial_profile):
            raise ValueError(
                "synthetic source display spatial profile does not match acquisition configuration"
            )
    data_root = workspace / "data"
    purpose = AcquisitionPurposeController()
    challenge = purpose.select("PIPELINE_TEST")
    purpose.confirm_pipeline_test(challenge["confirmation_token"])
    allocation_runtime = FrozenAllocationRuntime()
    attempt_registry = AttemptRegistry(data_root)
    allocation = allocation_runtime.execution_snapshot(
        config.run_slot, AcquisitionPurpose.PIPELINE_TEST
    )
    if source_ref is None:
        source_ref = publish_synthetic_source(
            data_root,
            seed=int(config.seed),
            run_slot=int(config.run_slot),
            sequence=[int(value) for value in allocation["flat_sequence"]],
            vr_spatial_profile=config.vr_spatial_profile,
        )
        source_spec = load_replay_spec(source_ref)
    expected_sequence = [
        int(item["condition_hz"]) for item in source_spec["condition_timeline"]
    ]
    if expected_sequence != [int(value) for value in allocation["flat_sequence"]]:
        raise ValueError(
            "synthetic source sequence does not match the exact frozen allocation"
        )
    stage_timings_s["generate_synthetic_source"] = time.perf_counter() - stage_started
    stage_started = time.perf_counter()
    reservation_purpose = purpose.selected_snapshot().to_dict()
    reservation_purpose["context_id"] = config.workspace_id
    attempt = attempt_registry.reserve(
        allocation,
        reservation_purpose,
        # one harness workspace is one identity scope.
        semantic_campaign_id=f"{HARNESS_CAMPAIGN_SCOPE_PREFIX}{config.workspace_id}",
    )
    purpose_snapshot = purpose.snapshot_for_attempt(attempt["run_id"]).to_dict()
    purpose_snapshot["context_id"] = config.workspace_id
    manager = ProtocolRunManager(
        base_dir=data_root,
        allocation_runtime=allocation_runtime,
        attempt_registry=attempt_registry,
        purpose_controller=purpose,
        # P7b: the same ordered manifest writer as the live server.
        manifest_writer=OrderedManifestWriter(),
    )
    # M1 item 4: the synthetic Quest has no serial and no build; the headset
    # block is still written (source emulator, values unknown, never invented).
    manager.headset_identity_provider = lambda: {
        "quest_serial": None, "quest_build": None, "quest_browser_version": None, "source": "emulator",
    }
    board_manager = SyntheticBoardManager(
        workspace / "emulated-sd", seed=config.seed,
        vr_spatial_profile=config.vr_spatial_profile,
    )
    board_manager.manager = manager
    board_manager.board.run_intercept_db = run_intercept_from_spec(source_spec)
    clock = SyntheticAcquisitionClock(
        board_manager, manager, mode=config.clock_mode, progress=progress,
        # pm258: the emulated card runs at 250 x the declared record's factor rows per host
        # second, as the emulated page runs at D x factor (emulated_authoritative_seconds_per_host_second)
        authoritative_seconds_per_host_second=emulated_authoritative_seconds_per_host_second(),
    )
    board_manager.clock = clock
    runtime = SyntheticProtocolRuntime(clock, progress=progress, protocol_manager=manager)
    protocol_config = {
        "phase7a1_attempt": attempt,
        "frozen_allocation": allocation,
        "purpose_snapshot": purpose_snapshot,
        "scientific_purpose": "PIPELINE_TEST",
        "acquisition_mode": "pipeline_test",
        # this headless synthetic runtime has no
        # human operator to click a gate -- operator_mode=synthetic makes
        # that explicit and stamps every manifest this campaign produces
        # with the unmistakable emulated-data marker. See
        # eeg.contracts.operator_mode; ProtocolRunManager.start hard-stops
        # if this were ever combined with scientific_purpose=MAIN_EXPERIMENT
        # (it never is here -- this executor accepts only PIPELINE_TEST
        # synthetic Run profiles, asserted above).
        "operator_mode": OperatorMode.SYNTHETIC.value,
        "formal_readiness": False,
        "confirmatory_eligible": False,
        "required_report_markings": ["pipeline_test_non_scientific_v1"],
        "headset_model": "Meta Quest 2",
        "vr_backend": "quest_emulator",
        "vr_selected_mode": "emulator",
        "eeg_selected_mode": "emulator",
        # P10 (inventory cluster 6): the same managed WHITE boundary structure
        # on the non-formal policy (0.5 s post-restoration settling, synthetic
        # evidence; no headset); not the Main refresh-adherence procedure or
        # its approved settling.
        "phase6b_nonformal_enabled": True,
        "quest_refresh_policy": "synthetic_test_strict",
        "block_duration_s": 10.0,
        "require_vr_ack": True,
        "testing_clock_mode": config.clock_mode.value,
        "testing_workspace_id": config.workspace_id,
        "synthetic_marker_observation_phase_s": (
            SYNTHETIC_MARKER_OBSERVATION_PHASE_S
        ),
        "synthetic_source_ref": source_ref.to_dict(),
        "synthetic_signal_policy_id": source_ref.policy_id,
    }
    if config.vr_spatial_profile != DEFAULT_VR_SPATIAL_PROFILE_ID:
        # stamped into this Run's own run_manifest.json config (default Runs unchanged)
        protocol_config["synthetic_vr_spatial_profile_id"] = str(config.vr_spatial_profile)
    if config_fingerprint:
        # only set the key when
        # truthy, matching the guards ProtocolRunManager.start already
        # uses (eeg/protocols.py) -- an unconditional null here would have
        # let manifest["config"]["config_fingerprint"] read as an explicit
        # None while the top-level key stayed absent, muddying the "absent
        # means never recorded" invariant that guard establishes.
        protocol_config["config_fingerprint"] = config_fingerprint
    started = manager.start(
        "aliasing_nyquist_proof",
        board_manager=board_manager,
        config=protocol_config,
    )
    run_dir = Path(started["run_dir"])
    protocol_definition = manager.get_protocol("aliasing_nyquist_proof")
    plan = build_execution_plan(
        protocol_definition,
        run_id=started["run_id"],
        config=started["config"],
    )
    # route the campaign through the same real
    # ProtocolOperatorGateManager/ProtocolOperatorFlow objects the live HTTP
    # route (eeg.protocol_start_service / eeg.routes_board, via
    # eeg.app_runtime.AppState) drives, instead of constructing a bare
    # ProtocolConductor with gate_manager=None that silently skipped the
    # preflight operator gate entirely -- the earlier finding this item was
    # dispatched to fix. auto_operator_ack (stamped into every manifest by
    # operator_mode_record(OperatorMode.SYNTHETIC)) is the only
    # thing that lets ProtocolOperatorFlow.auto_continue_preflight auto-clear
    # this real gate; a live Run can never reach that path
    # because operator_mode_record never sets auto_operator_ack for
    # operator_mode=live.
    gate_manager = ProtocolOperatorGateManager()
    conductor = ProtocolConductor(
        manager,
        board_manager,
        runtime,
        gate_manager,
        monotonic_clock=clock.now,
        deadline_sleep=clock.sleep,
    )
    flow = ProtocolOperatorFlow(
        gate_manager=gate_manager,
        protocol_conductor=conductor,
        protocol_manager=manager,
    )
    mode_record = operator_mode_record(OperatorMode.SYNTHETIC)
    # AUD15-05(b) closure:
    # ProtocolConductor._run now refuses Run collection unconditionally
    # without a current, pair-bound, fingerprint-bound full-readiness
    # result -- the synthetic single-Run/campaign harness (this function,
    # shared by both, see execute_synthetic_single_run's own docstring)
    # is one of the four supported callers and must supply one too. This
    # runs the SAME canonical evaluator eeg.protocol_start_service and the
    # live Continue doors use (eeg.acquisition.continue_readiness.
    # evaluate_continue_readiness), with check callables honest about this
    # being a headless synthetic/emulator pipeline-test context rather than
    # eeg.routes_pre_run.build_readiness_checks(state, bfm) -- there is no
    # live AppState here to build those checks. PIPELINE_TEST is
    # exempt from Main-adjacent policy approvals (the rehearsal
    # precedent) and from the Arm-manifest requirement
    # (eeg.protocol_start_service._require_full_readiness_before_collection's
    # require_arm_manifest=False for this same purpose), but NOT from this
    # evaluation itself any more.
    #
    # (rail) same-call binding
    # no clock -- generate a fresh per-admission token right here, fold it
    # into pair_binding (covered by the evidence digest like every other
    # pair_binding field), and copy the SAME local variable onto the
    # plan's own admission_token below. See
    # eeg.protocol_start_service._require_full_readiness_before_collection
    # for the parallel live-path implementation and the full rationale.
    admission_token = secrets.token_hex(16)
    synthetic_readiness = evaluate_continue_readiness(
        connections_check=lambda: {
            "passed": True,
            "message": (
                "Synthetic pipeline-test acquisition: EEG and VR are both "
                "the declared emulator sources for this headless Run."
            ),
            "detail": {"eeg_source": "emulator", "vr_source": "emulator"},
        },
        liveness_check=lambda: {
            "passed": board_manager.board is not None,
            "message": "Synthetic board manager liveness.",
            "detail": {"board_present": board_manager.board is not None},
        },
        policy_check=lambda: {
            "passed": True,
            "message": (
                "PIPELINE_TEST is exempt from Main-adjacent policy "
                "approvals (D-29 rehearsal precedent)."
            ),
            "detail": {"scientific_purpose": "PIPELINE_TEST"},
        },
        pair_binding={
            "hypothesis_name": protocol_definition.hypothesis_name,
            "run_id": started["run_id"],
            "scientific_purpose": "PIPELINE_TEST",
            "config_fingerprint": config_fingerprint,
            "operator_mode": OperatorMode.SYNTHETIC.value,
            "attempt": 1,
            "admission_token": admission_token,
        },
    )
    if not synthetic_readiness["passed"]:
        raise RuntimeError(
            "Synthetic full-readiness evaluation failed -- conductor "
            f"would refuse Run collection: {synthetic_readiness['reasons']}"
        )
    plan = replace(
        plan,
        full_readiness_evidence=synthetic_readiness["evidence"],
        admission_token=admission_token,
    )
    flow.start_preflight(
        run_id=started["run_id"],
        hypothesis_name=protocol_definition.hypothesis_name,
        plan=plan,
        protocol=protocol_definition.to_dict(),
    )
    preflight_summary = await runtime.run_preflight_impedance(
        started["run_id"], protocol_definition.hypothesis_name
    )
    flow.auto_continue_preflight(
        impedance_summary=preflight_summary,
        operator_mode_record=mode_record,
        run_id=started["run_id"],
        hypothesis_name=protocol_definition.hypothesis_name,
    )
    try:
        completed = await conductor.wait_until_stopped()
    finally:
        await runtime.close_refresh_evidence()
    if completed.get("phase") != "complete":
        raise RuntimeError(f"Synthetic protocol did not complete: {completed}")

    if progress:
        progress({"stage": "sd_handoff"})
    marker_truth = board_manager.board._marker_timeline.marker_truth()
    last_frame = max(item.consumed_frame_index for item in marker_truth)
    sd_batch = clock.materialize_authoritative_batch(last_frame + 250)
    dropzone = data_root / "sd_dropzone"
    dropzone.mkdir(parents=True, exist_ok=True)
    # Materialize the synthetic card image directly at the real handoff
    # boundary. Keeping a second byte-identical pre-dropzone copy adds hundreds
    # of megabytes per campaign without exercising another service contract.
    copied_sd = dropzone / "OBCI_01.TXT"
    # write the card in the physical v3.1.2 layout (stamped stretches
    # counter restarts, drift, close), not the provisional one, so the
    # campaign takes the real path: physical parser -> -> slice extraction.
    write_synthetic_physical_card(copied_sd, sd_batch)
    stage_timings_s["acquire_evidence"] = time.perf_counter() - stage_started
    stage_started = time.perf_counter()
    def acquisition_result() -> dict:
        import hashlib
        sd_digest = "sha256:" + hashlib.sha256(copied_sd.read_bytes()).hexdigest()
        sd_source = {
            "schema_version": "synthetic_sd_source.v1",
            "sd_source_id": canonical_json_sha256({
                "run_id": started["run_id"], "sha256": sd_digest,
                "byte_size": copied_sd.stat().st_size,
            }),
            "run_id": started["run_id"],
            "path": str(copied_sd),
            "sha256": sd_digest,
            "byte_size": copied_sd.stat().st_size,
            "sample_rate_hz": 250,
            "attached": False,
        }
        ordinary_manifest = attempt_registry.provenance.load(run_dir)
        ordinary_state = attempt_registry.provenance.state(run_dir)
        if ordinary_state.get("status") != "AWAITING_SD":
            details = (ordinary_manifest.get("operational_metadata") or {}).get(
                "status_details"
            ) or {}
            raise RuntimeError(
                "Synthetic ordinary acquisition did not reach AWAITING_SD: "
                f"{ordinary_state.get('status')} ({details})"
            )
        ordinary_raw = verify_raw_inventory(run_dir, ordinary_manifest)
        raw_identity = [
            {key: item[key] for key in ("relative_path", "byte_size", "sha256")}
            for item in ordinary_raw
        ]
        acquisition_identity = {
            "run_id": started["run_id"],
            "attempt_id": attempt["attempt_id"],
            "campaign_context": config.workspace_id,
            "allocation_slot_entry_digest": allocation["allocation_slot_entry_digest"],
            "sequence_digest": allocation.get("sequence_digest"),
            "raw_evidence_identity": raw_identity,
            "synthetic_source_id": source_ref.synthetic_source_id,
        }
        return {
            "schema_version": "ordinary_pipeline_test_acquisition_result.v1",
            "run_id": started["run_id"],
            "attempt_id": attempt["attempt_id"],
            "attempt_path": str(run_dir),
            "run_slot": int(config.run_slot),
            "run_number": int(config.run_slot),
            "campaign_context": config.workspace_id,
            "ordinary_acquisition_id": canonical_json_sha256(acquisition_identity),
            "run_dir": str(run_dir),
            "workspace_path": str(workspace),
            "sd_source": sd_source,
            "synthetic_source": source_ref.to_dict() if source_ref else None,
            "purpose": "PIPELINE_TEST",
            "frozen_allocation": allocation,
            "allocation_slot_entry_digest": allocation["allocation_slot_entry_digest"],
            "sequence_digest": allocation.get("sequence_digest"),
            "condition_sequence": allocation["flat_sequence"],
            "raw_evidence_identity": raw_identity,
            "sd_finalization_status": "awaiting_sd",
            "workflow_profile": config.profile_id,
            "clock_policy": config.clock_mode.value,
            "lifecycle_state": "awaiting_sd",
            "production_eligible": False,
            "downstream_stages_run": [],
            "nominal_duration_s": clock.nominal_elapsed_s,
            "stage_timings_s": stage_timings_s,
        }
    return acquisition_result()


def finalize_synthetic_acquisition(
    workspace: Path,
    acquisition: dict,
    sd_source: dict,
    *,
    synchronization_policy: str = "D",
    live_data_root: Path | None = None,
) -> dict:
    """Attach one exact SD source and verify the current ordinary Run authority.

    ``live_data_root`` (review S3) the operator's live data root. A caller that takes
    ``workspace`` from a request (the independent-stage route) passes it, and a workspace whose data root
    is, is inside, or contains the live data root is refused before anything is read or written.
    """

    import hashlib

    if synchronization_policy != "D":
        raise ValueError("synthetic finalization cannot promote production synchronization beyond design D")
    data_root = Path(workspace) / "data"
    _refuse_live_data_root(data_root, live_data_root)
    run_id = str(acquisition["run_id"])
    run_dir = Path(acquisition["run_dir"])
    if data_root.resolve(strict=False) not in run_dir.resolve(strict=False).parents:
        raise ValueError("ordinary acquisition path is outside the selected isolated workspace")
    attempt_id = str(acquisition.get("attempt_id") or "")
    campaign_context = str(acquisition.get("campaign_context") or "")
    store = ResearchProvenanceStore(data_root)
    expected_attempt = (
        store.root
        / "pipeline_test"
        / campaign_context
        / run_id
        / attempt_id
    )
    if run_dir.resolve(strict=False) != expected_attempt.resolve(strict=False):
        raise ValueError("ordinary PIPELINE_TEST attempt path/context mismatch")
    acquisition_manifest = store.load(expected_attempt)
    acquisition_raw = verify_raw_inventory(expected_attempt, acquisition_manifest)
    acquisition_raw_identity = [
        {key: item[key] for key in ("relative_path", "byte_size", "sha256")}
        for item in acquisition_raw
    ]
    acquisition_identity = {
        "run_id": run_id,
        "attempt_id": attempt_id,
        "campaign_context": campaign_context,
        "allocation_slot_entry_digest": acquisition.get("allocation_slot_entry_digest"),
        "sequence_digest": acquisition.get("sequence_digest"),
        "raw_evidence_identity": acquisition_raw_identity,
        "synthetic_source_id": (acquisition.get("synthetic_source") or {}).get("synthetic_source_id"),
    }
    if (
        acquisition_raw_identity != acquisition.get("raw_evidence_identity")
        or canonical_json_sha256(acquisition_identity)
        != acquisition.get("ordinary_acquisition_id")
    ):
        raise ValueError("exact ordinary acquisition identity mismatch")

    def ordinary_result(outcome: str, attach_status: dict | None = None) -> dict:
        ordinary_manifest = store.load(expected_attempt)
        identity = ordinary_manifest["scientific_identity"]
        raw_inventory = verify_raw_inventory(expected_attempt, ordinary_manifest)
        state = store.state(expected_attempt)
        if (
            identity.get("purpose") != "PIPELINE_TEST"
            or identity.get("run_id") != run_id
            or identity.get("attempt_id") != attempt_id
            or state.get("status") != "SD_ATTACHED"
        ):
            raise ValueError("ordinary PIPELINE_TEST finalization authority is invalid")
        sd_rows = [row for row in raw_inventory if row.get("role") == "sd"]
        if (
            len(sd_rows) != 1
            or sd_rows[0].get("sha256") != sd_source.get("sha256")
            or int(sd_rows[0].get("byte_size") or -1) != int(sd_source.get("byte_size") or -2)
        ):
            raise ValueError("ordinary PIPELINE_TEST SD inventory does not match the exact source")
        from .synthetic_source import publish_conformance_result
        ordinary_authority = {
            "run_id": run_id,
            "attempt_id": attempt_id,
            "campaign_context": campaign_context,
            "attempt_path": str(expected_attempt),
            "run_manifest": str(expected_attempt / "run_manifest.json"),
        }
        conformance = publish_conformance_result(
            data_root,
            acquisition["synthetic_source"],
            acquisition_core=acquisition,
            sd_source=sd_source,
            ordinary_attempt=ordinary_authority,
        )
        return {
            "schema_version": "ordinary_pipeline_test_run_finalization_result.v1",
            "run_id": run_id,
            "attempt_id": attempt_id,
            "campaign_context": campaign_context,
            "purpose": "PIPELINE_TEST",
            "ordinary_attempt": ordinary_authority,
            "ordinary_acquisition_id": acquisition["ordinary_acquisition_id"],
            "sd_source_id": sd_source["sd_source_id"],
            "synchronization_policy": "D",
            "sd_matching_result": "matched_exact_run",
            "sd_integrity": "verified",
            "sd_finalization_status": "sd_attached",
            "raw_inventory": raw_inventory,
            "verification_status": "ordinary_run_manifest_and_raw_inventory_verified",
            "conformance": conformance,
            "attach_status": attach_status,
            "downstream_stages_run": [],
            "scientific_authority": False,
            "production_eligible": False,
            "technical_validation_eligible": False,
            "formal_slot_effect": "none",
            "outcome": outcome,
        }

    if (expected_attempt / "run_manifest.json").is_file():
        current_state = store.state(expected_attempt)
        if current_state.get("status") == "SD_ATTACHED":
            return ordinary_result("existing")
    sd_path = Path(sd_source["path"])
    if not sd_path.is_file() or sd_path.parent.resolve(strict=False) != (data_root / "sd_dropzone").resolve(strict=False):
        raise ValueError("exact SD source is absent or outside the isolated dropzone")
    digest = "sha256:" + hashlib.sha256(sd_path.read_bytes()).hexdigest()
    if digest != sd_source.get("sha256") or sd_path.stat().st_size != int(sd_source.get("byte_size") or -1):
        raise ValueError("exact SD source identity or digest mismatch")
    # -11-16 (STRICT) the scan attaches a card file to an attempt that carries a campaign
    # id only when the data root's campaign state can be read and names that campaign as current and not
    # ended (eeg.protocols.sd_campaign_closure). The harness workspace is one campaign scope of its own
    # ("harness-workspace-<id>"), so it declares that scope's state before its own handoff scan.
    _declare_harness_campaign_state(
        data_root,
        (acquisition_manifest.get("operational_metadata") or {}).get("semantic_campaign_id"),
        live_data_root=live_data_root,
    )
    # waits for a running scan (one scan at a time) rather than failing the handoff
    scan = SDDropzoneService(data_dir=data_root).scan(auto_attach=True, wait_s=SDDropzoneService.scan_wait_s)
    matched = next((item for item in scan["files"] if item.get("selected_run_id") == run_id), None)
    if not matched or matched.get("action") != "attached":
        raise RuntimeError(f"Synthetic SD handoff did not attach: {matched}")
    attached = matched["attach_status"]
    if attached.get("format") != "simple_manifest":
        raise RuntimeError("Synthetic SD handoff did not produce an ordinary attempt")
    return ordinary_result("created", attached)


#: one harness workspace is one campaign identity scope.
HARNESS_CAMPAIGN_SCOPE_PREFIX = "harness-workspace-"


def _refuse_live_data_root(data_root: Path, live_data_root: Path | None) -> None:
    """Raise ``ValueError`` when ``data_root`` is, is inside, or contains the live data root."""

    if live_data_root is None:
        return
    candidate = Path(data_root).resolve(strict=False)
    live = Path(live_data_root).resolve(strict=False)
    if candidate == live or live in candidate.parents or candidate in live.parents:
        raise ValueError(
            "synthetic finalization refuses a workspace whose data root overlaps the live data root"
        )


def _declare_harness_campaign_state(
    data_root: Path, campaign_id: object, *, live_data_root: Path | None = None
) -> None:
    """Write the isolated harness workspace's ``campaign_state.json`` for its own campaign scope.

    Only for the harness's own scope (``harness-workspace-<id>``, written at reservation above), and
    only when absent: the file is published by an exclusive create (``atomic_write_new_bytes``: a
    complete temporary file hard-linked into place, never replacing a final file; review S4)
    so an existing state file -- or one another writer creates first -- is never overwritten. If it
    names another campaign (it never should in an isolated workspace), the scan refuses and the handoff
    fails closed. Any other campaign id gets no state from here. Never in the live data root (S3).
    """

    from eeg.file_management import atomic_write_new_bytes
    from eeg.protocols.sd_campaign_closure import TV_STATE_FILENAME

    cid = str(campaign_id or "").strip()
    if not cid.startswith(HARNESS_CAMPAIGN_SCOPE_PREFIX):
        return
    _refuse_live_data_root(data_root, live_data_root)
    payload = json.dumps({
        "campaign_id": cid,
        "state": "complete",
        "purpose": "pipeline_test",
        "written_by": "eeg.testing.synthetic_runtime",
    }).encode("utf-8")
    try:
        atomic_write_new_bytes(Path(data_root) / TV_STATE_FILENAME, payload)
    except FileExistsError:
        return  # an existing state file is left exactly as it is


async def execute_synthetic_single_run(
    workspace: Path,
    config: TestingWorkflowConfig,
    *,
    progress: ProgressCallback | None = None,
    bundle_only: bool = False,
    acquisition_only: bool = False,
    synthetic_source_ref: dict | None = None,
    capacity_check: CapacityCheckCallback | None = None,
    config_fingerprint: str | None = None,
) -> dict:
    """Backend-owned orchestration over the exact independent stage boundaries."""

    from eeg.pipeline_stages import IndependentPipelineStages

    config.validate()
    data_root = Path(workspace) / "data"
    allocation = FrozenAllocationRuntime().execution_snapshot(
        config.run_slot, AcquisitionPurpose.PIPELINE_TEST
    )
    source_started = time.perf_counter()
    source = (
        verify_synthetic_source(SyntheticSourceRef(**synthetic_source_ref))
        if synthetic_source_ref is not None
        else publish_synthetic_source(
            data_root, seed=int(config.seed), run_slot=int(config.run_slot),
            sequence=[int(value) for value in allocation["flat_sequence"]],
            vr_spatial_profile=config.vr_spatial_profile,
        )
    )
    timings = {"generate_synthetic_source": time.perf_counter() - source_started}
    acquisition_started = time.perf_counter()
    acquisition = await _execute_synthetic_acquisition(
        workspace, config, progress=progress,
        synthetic_source_ref=source.to_dict(),
        config_fingerprint=config_fingerprint,
    )
    timings["acquire_evidence"] = time.perf_counter() - acquisition_started
    if acquisition_only:
        acquisition["stage_timings_s"] = timings
        return acquisition
    if capacity_check is not None:
        capacity_check("before_finalize_run")
    finalization_started = time.perf_counter()
    finalization = await asyncio.to_thread(
        finalize_synthetic_acquisition,
        Path(workspace), acquisition, acquisition["sd_source"],
    )
    timings["finalize_run"] = time.perf_counter() - finalization_started
    base = {
        "run_id": acquisition["run_id"],
        "attempt_id": acquisition["attempt_id"],
        "campaign_context": acquisition["campaign_context"],
        "purpose": "PIPELINE_TEST",
        "run_slot": allocation["run_slot_id"],
        "run_number": int(config.run_slot),
        "nominal_duration_s": acquisition["nominal_duration_s"],
        "nominal_epoch_duration_s": 10.0,
        "synthetic_marker_observation_phase_s": SYNTHETIC_MARKER_OBSERVATION_PHASE_S,
        "condition_sequence": allocation["flat_sequence"],
        "allocation_slot_entry_digest": allocation["allocation_slot_entry_digest"],
        "reversal_pair_id": allocation.get("reversal_pair_id"),
        "ordinary_attempt": finalization["ordinary_attempt"],
        "synthetic_source": source.to_dict(),
        "synthetic_signal_policy_id": source.policy_id,
        "acquisition": acquisition,
        "finalization": finalization,
        "production_eligible": False,
        "scientific_authority": False,
        "technical_validation_eligible": False,
        "formal_slot_effect": "none",
        "stage_timings_s": timings,
        "independent_stage_order": [
            "generate_synthetic_source", "acquire_evidence", "finalize_run",
        ],
    }
    if config.vr_spatial_profile != DEFAULT_VR_SPATIAL_PROFILE_ID:
        base["synthetic_vr_spatial_profile_id"] = str(config.vr_spatial_profile)
    if bundle_only:
        return {
            **base,
            "stage_boundary": "ordinary_pipeline_test_run_finalized",
            "downstream_stages_run": [],
        }
    stages = IndependentPipelineStages(data_root)
    if capacity_check is not None:
        capacity_check("before_run_extraction")
    extract_started = time.perf_counter()
    extracted = await asyncio.to_thread(
        stages.execute,
        "extract_run",
        {
            "run_id": acquisition["run_id"],
            "attempt_id": acquisition["attempt_id"],
            "purpose": "PIPELINE_TEST",
            "campaign_context": acquisition["campaign_context"],
        },
    )
    if extracted.status.value != "completed":
        raise RuntimeError(f"independent extract_run failed: {extracted.to_dict()}")
    timings["extract_run"] = time.perf_counter() - extract_started
    run_extraction = extracted.output_ref
    epoch_index = [
        json.loads(line) for line in (Path(run_extraction["path"]) / "epoch_index.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    sample_contract = _verify_epoch_sample_contract(epoch_index)
    feature_started = time.perf_counter()
    feature_upstream = {
        **run_extraction,
        "campaign_context": acquisition["campaign_context"],
    }
    feature = await asyncio.to_thread(
        stages.execute, "build_run_features", feature_upstream
    )
    if feature.status.value != "completed":
        raise RuntimeError(f"independent Run features failed: {feature.to_dict()}")
    timings["build_run_features"] = time.perf_counter() - feature_started
    return {
        **base,
        "nominal_samples_per_epoch": sample_contract["samples_per_epoch"],
        "sample_contract_verification": sample_contract,
        "epoch_count": len(epoch_index),
        "run_extraction": run_extraction,
        "run_features": feature.output_ref,
        "marker_identity": "phase7a1_semantic_marker_protocol.v2",
        "synthetic_warning": SYNTHETIC_WARNING_FULL,
        "independent_stage_order": [
            "generate_synthetic_source", "acquire_evidence", "finalize_run",
            "extract_run", "build_run_features",
        ],
        "stage_boundary": "ordinary_run_features_ready",
        "downstream_stages_run": ["extract_run", "build_run_features"],
    }
