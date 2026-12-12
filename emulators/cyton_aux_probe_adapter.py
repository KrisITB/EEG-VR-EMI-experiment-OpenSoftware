"""Software-only adapter for deterministic AUX probe matrix execution."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Mapping

from eeg.acquisition.cyton_packets import CytonStopByte
from emulators.cyton_aux_packets import build_cyton_packet, timestamp_packet


class EmulatedCytonAuxProbeAdapter:
    """Model candidate stock-command combinations without approving hardware."""

    serial_port = "EMULATOR-NOT-HARDWARE"

    def __init__(
        self,
        *,
        combined_mode_supported: bool,
        transition_gap_packets: int = 0,
        initial_board_time_ms: int = 1000,
        host_locked_clock: bool = False,
    ) -> None:
        # by default the emulated board clock ticks 4 ms per packet
        # independent of the host clock (so its fitted drift is meaningless).
        # ``host_locked_clock=True`` makes it a clock-honest board whose time
        # follows the host monotonic clock (zero drift) -- for tests of the
        # clock-link check that must see a real, hardware-like link.
        self.host_locked_clock = bool(host_locked_clock)
        self._initial_board_time_ms = int(initial_board_time_ms)
        self._clock_origin = time.monotonic()
        self.combined_mode_supported = bool(combined_mode_supported)
        self.transition_gap_packets = int(transition_gap_packets)
        self.counter = 0
        self.board_time_ms = int(initial_board_time_ms) & 0xFFFFFFFF
        self.timestamp_active = False
        self.marker_mode = False
        self.streaming = False
        self.pending_sync = False
        self.pending_marker: int | None = None
        self.opened = False
        self.commands: list[bytes] = []

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.opened = False

    def identity(self) -> Mapping[str, Any]:
        return {
            "serial_port": self.serial_port,
            "cyton_firmware_version": "EMULATOR_FIXTURE",
            "dongle_identity_version": "EMULATOR_FIXTURE",
            "brainflow_version": "not_applicable",
            "emulator_only": True,
        }

    def query_identity(self) -> Mapping[str, Any]:
        self.commands.append(b"V")
        return self.identity()

    def write(self, command: bytes) -> bytes:
        value = bytes(command)
        self.commands.append(value)
        if value == b"s":
            self.streaming = False
        elif value == b"b":
            self.streaming = True
        elif value == b">":
            self.timestamp_active = False
            self.pending_sync = False
        elif value == b"/0":
            self.marker_mode = False
        elif value == b"/4":
            self.marker_mode = True
            if not self.combined_mode_supported:
                self.timestamp_active = False
            self.counter = (self.counter + self.transition_gap_packets) % 256
        elif value == b"<":
            self.timestamp_active = True
            self.pending_sync = True
        elif value.startswith(b"`") and len(value) == 2:
            self.pending_marker = value[1]
        return b""

    def collect_packets(self, timeout_s: float) -> tuple[tuple[bytes, float, float], ...]:
        if not self.streaming:
            return ()
        count = max(3, min(8, int(float(timeout_s) * 50)))
        packets = []
        for _ in range(count):
            self.counter = (self.counter + 1) % 256
            if self.host_locked_clock:
                elapsed_ms = round((time.monotonic() - self._clock_origin) * 1000.0)
                self.board_time_ms = (self._initial_board_time_ms + elapsed_ms) & 0xFFFFFFFF
            marker = self.pending_marker
            if self.timestamp_active:
                packet = timestamp_packet(
                    sample_counter=self.counter,
                    board_time_ms=self.board_time_ms,
                    udf=(marker or 0, 0),
                    sync=self.pending_sync,
                )
            else:
                aux = (marker or 0, 0, 0, 0, 0, 0)
                packet = build_cyton_packet(
                    sample_counter=self.counter,
                    stop_byte=(
                        CytonStopByte.STANDARD_RAW_AUX
                        if self.marker_mode
                        else CytonStopByte.STANDARD_ACCEL
                    ),
                    raw_aux_bytes=aux,
                )
            self.pending_sync = False
            self.pending_marker = None
            self.board_time_ms = (self.board_time_ms + 4) & 0xFFFFFFFF
            packets.append((packet, time.time(), time.monotonic()))
        return tuple(packets)


__all__ = ["EmulatedCytonAuxProbeAdapter"]
