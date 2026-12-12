"""RED/GREEN tests for ``eeg/acquisition/brainflow_session_sync_adapter.py``'s
C3/C5 board-time reconstruction (hardware session 6, round 29 part 2 item 3).

**The bug this closes.** Hardware sessions 4/5 found the live sync-pulse
capture on the real Cyton+Daisy either producing only one usable board-time
anchor, or a fitted drift near -500000 ppm, instead of a clean fit near
0 ppm. The generic Daisy marker-compensation rule
(``eeg.acquisition.semantic_markers._cyton_daisy_compensated_aux_bytes``),
reused here for ALL six raw-AUX bytes on a timestamp-set (C3/C5) row,
assumes the Cyton/Daisy pair's other half is genuinely zero -- true for a
one-off marker byte, but not for the four board-time bytes once timestamp
mode is on: the Cyton forwards its board time to the Daisy board too, so
BOTH halves of the pair carry the SAME board-time bytes and BrainFlow's
per-byte average of the pair already IS the true byte. Doubling it (the old
behaviour) either overflows a byte out of 0..255 (row silently rejected --
the "only one anchor" symptom) or, when it doesn't overflow, decodes a
board time double the true one (the "-500000 ppm" symptom: see
``eeg.acquisition.board_time.fit_host_board_affine``'s ``beta_s_per_ms``,
which would be half its true 0.001 s/ms).

These tests build minimal synthetic BrainFlow rows directly (the same shape
``tests/test_physical_technical_boundary.py``'s Daisy-marker tests use:
``other_channels[0]`` = footer, ``other_channels[1:7]`` = the six raw AUX
byte rows) and drive :meth:`BrainFlowSessionSyncProbeAdapter.collect_packets`
through a stub tap and stub board manager -- never touching real hardware,
BrainFlow or the network.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from eeg.acquisition.brainflow_session_sync_adapter import (
    BrainFlowSessionSyncProbeAdapter,
    _timestamp_set_aux_bytes,
)
from eeg.acquisition.cyton_packets import CytonStopByte, parse_cyton_packet

pytestmark = pytest.mark.tier1

_OTHER_CHANNELS = (20, 21, 22, 23, 24, 25, 26)


def _board_time_bytes(value: int) -> tuple[int, int, int, int]:
    return tuple(value.to_bytes(4, "big"))


def _row(footer: int, aux_bytes: tuple[int, ...], *, package: int = 0) -> np.ndarray:
    """One BrainFlow row (32 channels x 1 sample): footer at row 20,
    the six raw AUX bytes at rows 21-26 -- already averaged across the
    Cyton/Daisy pair exactly as BrainFlow would report it (the caller
    decides what "already averaged" looks like for each scenario)."""

    data = np.zeros((32, 1), dtype=float)
    data[0, 0] = package
    data[20, 0] = footer
    for offset, value in enumerate(aux_bytes):
        data[21 + offset, 0] = value
    return data


class _StubTap:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.interrupted = None

    def pop_chunks(self):
        chunks, self._chunks = self._chunks, []
        return chunks


def _adapter(chunks) -> BrainFlowSessionSyncProbeAdapter:
    bfm = SimpleNamespace(
        board=SimpleNamespace(),
        is_streaming=True,
        _impedance_running=False,
        protocol_recording_service=None,
        connection_identity="stub",
        board_id=2,
        send_board_command=lambda command, *, provenance: "",
    )
    tap = _StubTap(chunks)
    adapter = BrainFlowSessionSyncProbeAdapter(
        bfm, tap, other_channels=_OTHER_CHANNELS, package_channel=0, timestamp_channel=None,
    )
    adapter.opened = True
    return adapter


class TestTimestampSetAuxBytes:
    def test_GREEN_board_time_bytes_are_not_doubled_when_pair_carries_the_same_value(self):
        """Both halves of the Cyton/Daisy pair carry the SAME board time
        once timestamp mode is on -- BrainFlow's average of two identical
        values already IS the true byte. The board-time bytes (offsets
        2-5) must come back unmodified, not doubled."""

        board_time = 0x0001F400  # 128000 ms -- a realistic multi-hour uptime value
        aux = (0, 0, *_board_time_bytes(board_time))
        recovered = _timestamp_set_aux_bytes(_row(int(CytonStopByte.TIMESTAMP_SET_RAW_AUX), aux), _OTHER_CHANNELS, 0)
        assert recovered == aux

    def test_GREEN_the_old_x2_marker_rule_would_have_rejected_or_doubled_this_row(self):
        """Documents the bug directly: applying the reused marker x2 rule
        to the same row either overflows a byte (0xF4=244 -> 488, rejected)
        or, for a row where no byte overflows, doubles the decoded value.
        This is the regression the fix in _timestamp_set_aux_bytes closes."""

        board_time = 0x0001F400  # byte 244 in position 2 -- doubles past 255
        aux = (0, 0, *_board_time_bytes(board_time))
        doubled = tuple(min(255, b * 2) for b in aux)
        assert any(b * 2 > 255 for b in aux), "fixture must exercise the overflow-reject case"
        # The correct decode (this fix) is NOT what naive doubling would produce.
        recovered = _timestamp_set_aux_bytes(_row(int(CytonStopByte.TIMESTAMP_SET_RAW_AUX), aux), _OTHER_CHANNELS, 0)
        assert recovered != doubled
        assert recovered == aux

    def test_GREEN_marker_style_bytes_0_and_1_still_use_zero_vs_value_x2(self):
        """Bytes 0-1 (accel code/value, or extra raw-AUX bytes) are
        unrelated to the forwarded board-time bytes and keep the existing
        zero-vs-value x2 marker convention: a stored 20 recovers as 40."""

        aux_stored = (20, 0, 0, 0, 0, 0)
        recovered = _timestamp_set_aux_bytes(
            _row(int(CytonStopByte.TIMESTAMP_SET_ACCEL), aux_stored), _OTHER_CHANNELS, 0,
        )
        assert recovered == (40, 0, 0, 0, 0, 0)

    def test_RED_out_of_range_board_time_byte_fails_closed(self):
        aux = (0, 0, 300, 0, 0, 0)  # not a valid byte -- never guessed
        data = _row(int(CytonStopByte.TIMESTAMP_SET_RAW_AUX), aux)
        assert _timestamp_set_aux_bytes(data, _OTHER_CHANNELS, 0) is None

    def test_GREEN_a_bytes_0_1_x2_mismatch_never_vetoes_an_otherwise_decodable_row(self):
        """Fix-forward (F5, eeg-review): on a C3 row bytes 0-1 are a signed
        accel code+value, not a marker with a genuinely-zero partner, so the
        zero-vs-value x2 rule can legitimately fail to land on a clean byte
        there even though the board time (bytes 2-5) is perfectly valid.
        Row acceptance is gated on bytes 2-5 only -- a x2 mismatch on bytes
        0-1 falls back to the row's own unmodified, clamped value rather
        than rejecting the whole row."""

        board_time = 0x0001F400
        # 130 * 2 = 260, out of 0..255 -- the old code vetoed the whole row
        # on this alone even though the board time below is perfectly valid.
        aux = (130, 0, *_board_time_bytes(board_time))
        recovered = _timestamp_set_aux_bytes(
            _row(int(CytonStopByte.TIMESTAMP_SET_ACCEL), aux), _OTHER_CHANNELS, 0,
        )
        assert recovered is not None
        assert recovered[2:] == aux[2:]  # board-time bytes recovered unmodified
        assert recovered[0] == 130  # fallback: unmodified, clamped value


class TestBrainFlowSessionSyncProbeAdapterReconstruct:
    def test_GREEN_two_c5_rows_with_equal_paired_board_time_yield_a_fittable_two_anchor_set(self):
        """The scenario the timing fit actually needs: two (or more) C5
        rows, each carrying its own -- correctly decoded, non-doubled --
        board time, so eeg.acquisition.board_time.match_sync_pulses /
        fit_host_board_affine (UNCHANGED, exercised for real here) can fit
        a real slope near 1 ms/ms (beta near 0.001 s/ms), not the
        near-2-ms/ms slope the old doubling bug produced."""

        from eeg.acquisition.board_time import fit_host_board_affine, match_sync_pulses

        bt1 = 100_000
        bt2 = 101_000  # 1000 ms later on the board
        row1 = _row(int(CytonStopByte.TIMESTAMP_SET_RAW_AUX), (0, 0, *_board_time_bytes(bt1)))
        row2 = _row(int(CytonStopByte.TIMESTAMP_SET_RAW_AUX), (0, 0, *_board_time_bytes(bt2)))

        adapter = _adapter([(row1, 10.0, 10.0), (row2, 11.0, 11.0)])
        packets = adapter.collect_packets(0.0)
        assert len(packets) == 2

        parsed = [parse_cyton_packet(raw) for raw, _wall, _mono in packets]
        assert [p.board_time_ms_raw for p in parsed] == [bt1, bt2]

        commands = [
            {
                "command_identity": "drill:sync:0", "sync_command_id": "drill:sync:0",
                "semantic_event_identity": None, "host_send_wall_time": 9.5,
                "host_send_time_s": 9.5, "host_send_monotonic_time": 9.5,
                "serial_write_result": "ok", "expected_packet_type": "C5",
            },
            {
                "command_identity": "drill:sync:1", "sync_command_id": "drill:sync:1",
                "semantic_event_identity": None, "host_send_wall_time": 10.5,
                "host_send_time_s": 10.5, "host_send_monotonic_time": 10.5,
                "serial_write_result": "ok", "expected_packet_type": "C5",
            },
        ]
        packet_dicts = [
            {
                "packet_identity": f"drill:packet:{i}", "source_identity": f"drill:packet:{i}",
                "packet_ordinal": i, "board_time_ms": int(p.board_time_ms_raw),
                "host_receive_wall_time": wall, "host_receive_time_s": mono,
                "host_receive_monotonic_time": mono, "packet_continuity_status": "accepted",
                "packet_type": p.packet_type,
            }
            for i, (p, (_raw, wall, mono)) in enumerate(zip(parsed, packets))
        ]

        anchors = match_sync_pulses(commands, packet_dicts)
        assert len(anchors) == 2
        fit = fit_host_board_affine(anchors)
        # True slope is 1 host-ms per 1 board-ms == 0.001 s/ms; the old
        # doubling bug would have produced ~0.0005 (drift ~ -500000 ppm).
        assert fit.beta_s_per_ms == pytest.approx(0.001, rel=0.05)
        assert fit.drift_ppm == pytest.approx(0.0, abs=100_000)

    def test_RED_rows_before_the_last_write_are_never_forwarded_as_a_response(self):
        row = _row(int(CytonStopByte.TIMESTAMP_SET_RAW_AUX), (0, 0, *_board_time_bytes(100_000)))
        adapter = _adapter([])
        adapter.write(b"<")
        # A row that arrived (monotonically) before the write must be
        # rejected, not accepted as this command's response.
        adapter._tap._chunks = [(row, 0.0, 0.0)]
        packets = adapter.collect_packets(0.0)
        assert packets == ()
        assert adapter.rows_before_command == 1
