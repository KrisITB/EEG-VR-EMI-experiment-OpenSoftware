"""Provisional Cyton+Daisy wireless derivation from authoritative 250-SPS frames.

Only the properties needed to derive the conceptual wireless pathway are
represented here. Marker bytes, AUX layout, and SD format deliberately remain
outside this Phase 2 interface.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, replace
from enum import Enum
from typing import Iterable, Protocol

import numpy as np

from emulators.acquisition import (
    ACQUISITION_MODEL_VERSION,
    AuthoritativeFrameBatch,
)
from emulators.marker_transport import HostMarkerObservation


CYTON_DAISY_WIRELESS_MODEL_VERSION = "cyton_daisy_adjacent_average_v1"


class AuthoritativeFrameSource(Protocol):
    def generate_frames(
        self, *, start_index: int, frame_count: int
    ) -> AuthoritativeFrameBatch: ...


class BoardGroup(Enum):
    CYTON = "cyton"
    DAISY = "daisy"


@dataclass(frozen=True)
class ProvisionalWirelessInterface:
    """Versioned assumptions required only for wireless sample derivation."""

    model_version: str = CYTON_DAISY_WIRELESS_MODEL_VERSION
    status: str = "provisional"
    cyton_channel_indices: tuple[int, ...] = tuple(range(0, 8))
    daisy_channel_indices: tuple[int, ...] = tuple(range(8, 16))
    authoritative_sample_rate_hz: float = 250.0
    package_counter_modulus: int = 256
    packet_delivery_latency_s: float = 0.0
    incomplete_pair_policy: str = "omit_and_record_gap"

    def __post_init__(self) -> None:
        if self.cyton_channel_indices != tuple(range(0, 8)):
            raise ValueError("Cyton membership must be CH1 through CH8")
        if self.daisy_channel_indices != tuple(range(8, 16)):
            raise ValueError("Daisy membership must be CH9 through CH16")
        if self.authoritative_sample_rate_hz != 250.0:
            raise ValueError("The authoritative board-production rate must be 250 SPS")
        if self.package_counter_modulus != 256:
            raise ValueError("The provisional package counter is an unsigned byte")
        if self.packet_delivery_latency_s < 0.0:
            raise ValueError("packet_delivery_latency_s must be nonnegative")
        if self.incomplete_pair_policy != "omit_and_record_gap":
            raise ValueError("Incomplete pairs must be omitted and recorded")

    @property
    def board_sample_period_s(self) -> float:
        return 1.0 / self.authoritative_sample_rate_hz

    def source_indices(self, cycle_index: int, board_group: BoardGroup) -> tuple[int, int]:
        if cycle_index < 0:
            raise ValueError("cycle_index must be nonnegative")
        if board_group is BoardGroup.CYTON:
            return (2 * cycle_index, 2 * cycle_index + 1)
        if board_group is BoardGroup.DAISY:
            return (2 * cycle_index + 1, 2 * cycle_index + 2)
        raise ValueError("Unsupported board group")

    def production_index(self, cycle_index: int, board_group: BoardGroup) -> int:
        return self.source_indices(cycle_index, board_group)[1]

    def package_counter(self, production_index: int) -> int:
        if production_index < 0:
            raise ValueError("production_index must be nonnegative")
        return production_index % self.package_counter_modulus

    def board_timestamp_s(self, production_index: int) -> float:
        return production_index / self.authoritative_sample_rate_hz

    def delivery_timestamp_s(self, production_index: int) -> float:
        return self.board_timestamp_s(production_index) + self.packet_delivery_latency_s

    def to_metadata(self) -> dict:
        return {
            "model_version": self.model_version,
            "status": self.status,
            "cyton_channel_indices": list(self.cyton_channel_indices),
            "daisy_channel_indices": list(self.daisy_channel_indices),
            "cyton_source_index_rule": "(2k, 2k+1)",
            "daisy_source_index_rule": "(2k+1, 2k+2)",
            "packet_alternation": [BoardGroup.CYTON.value, BoardGroup.DAISY.value],
            "authoritative_sample_rate_hz": self.authoritative_sample_rate_hz,
            "board_sample_period_s": self.board_sample_period_s,
            "package_counter_modulus": self.package_counter_modulus,
            "packet_delivery_latency_s": self.packet_delivery_latency_s,
            "incomplete_pair_policy": self.incomplete_pair_policy,
        }


@dataclass(frozen=True)
class WirelessPacket:
    model_version: str
    authoritative_model_version: str
    board_group: BoardGroup
    cycle_index: int
    channel_indices: tuple[int, ...]
    source_indices: tuple[int, int]
    production_index: int
    package_counter: int
    board_timestamp_s: float
    delivery_timestamp_s: float
    marker_byte: int
    marker_command_ordinal: int | None
    marker_frame_index: int | None
    values_uv: np.ndarray
    source_board_times_s: tuple[float, float] | None = None

    def __post_init__(self) -> None:
        values = np.array(self.values_uv, dtype=np.float64, copy=True)
        if values.shape != (8,):
            raise ValueError("A wireless packet must contain exactly eight channel values")
        values.flags.writeable = False
        object.__setattr__(self, "values_uv", values)


@dataclass(frozen=True)
class WirelessRowMetadata:
    cycle_index: int
    cyton_source_indices: tuple[int, int]
    daisy_source_indices: tuple[int, int]
    cyton_production_index: int
    daisy_production_index: int
    cyton_board_timestamp_s: float
    daisy_board_timestamp_s: float
    completed_delivery_timestamp_s: float
    #: pm256 E: set only when rows were lost on the radio and the live stream was spliced
    #: (``splice_lost_rows``): the row's position among the rows the host received.
    delivered_row_index: int | None = None

    @property
    def host_row_index(self) -> int:
        """The row's index as the host sees it: contiguous over received rows.

        Equal to ``cycle_index`` when no row was lost (the unchanged case)."""

        return self.cycle_index if self.delivered_row_index is None else self.delivered_row_index


@dataclass(frozen=True)
class WirelessGapEvent:
    cycle_index: int
    missing_groups: tuple[BoardGroup, ...]
    expected_cyton_production_index: int
    expected_daisy_production_index: int
    reason: str = "incomplete_packet_pair_omitted"


@dataclass(frozen=True)
class WirelessMatrixBatch:
    model_version: str
    authoritative_model_version: str
    values_uv: np.ndarray
    rows: tuple[WirelessRowMetadata, ...]
    gaps: tuple[WirelessGapEvent, ...]
    packets: tuple[WirelessPacket, ...] = ()
    marker_observations: tuple[HostMarkerObservation, ...] = ()

    def __post_init__(self) -> None:
        values = np.array(self.values_uv, dtype=np.float64, order="C", copy=True)
        if values.ndim != 2 or values.shape[0] != 16:
            raise ValueError("Wireless public data must have shape (16, row_count)")
        if values.shape[1] != len(self.rows):
            raise ValueError("Wireless row metadata must match the matrix columns")
        values.flags.writeable = False
        object.__setattr__(self, "values_uv", values)

    def with_sd_rows(self, rows) -> "WirelessMatrixBatch":
        from emulators.provisional_sd import sd_marker_frame_lookup

        lookup = sd_marker_frame_lookup(rows)
        observations = tuple(
            observation.with_sd_decoded_frame_index(
                lookup.get(
                    (observation.marker_byte, observation.authoritative_frame_index)
                )
            )
            for observation in self.marker_observations
        )
        return replace(self, marker_observations=observations)


class CytonDaisyWirelessDeriver:
    """Derive alternating packets exclusively from authoritative frames."""

    def __init__(
        self,
        source: AuthoritativeFrameSource,
        *,
        descriptor: ProvisionalWirelessInterface | None = None,
    ) -> None:
        self.source = source
        self.descriptor = descriptor or ProvisionalWirelessInterface()

    def derive_packets(
        self,
        *,
        start_cycle: int,
        cycle_count: int,
        dropped_production_indices: Iterable[int] = (),
    ) -> tuple[WirelessPacket, ...]:
        if not isinstance(start_cycle, int) or isinstance(start_cycle, bool) or start_cycle < 0:
            raise ValueError("start_cycle must be a nonnegative integer")
        if not isinstance(cycle_count, int) or isinstance(cycle_count, bool) or cycle_count < 0:
            raise ValueError("cycle_count must be a nonnegative integer")
        if cycle_count == 0:
            return ()
        packets, _ = self._derive_packets_and_frames(
            start_cycle=start_cycle,
            cycle_count=cycle_count,
            dropped_production_indices=dropped_production_indices,
        )
        return packets

    def _derive_packets_and_frames(
        self,
        *,
        start_cycle: int,
        cycle_count: int,
        dropped_production_indices: Iterable[int] = (),
    ) -> tuple[tuple[WirelessPacket, ...], AuthoritativeFrameBatch]:
        dropped = {int(index) for index in dropped_production_indices}
        if any(index < 0 for index in dropped):
            raise ValueError("dropped production indices must be nonnegative")

        first_source_index = 2 * start_cycle
        frame_count = 2 * cycle_count + 1
        frames = self.source.generate_frames(
            start_index=first_source_index,
            frame_count=frame_count,
        )
        packets: list[WirelessPacket] = []
        for cycle_index in range(start_cycle, start_cycle + cycle_count):
            for board_group, channels in (
                (BoardGroup.CYTON, self.descriptor.cyton_channel_indices),
                (BoardGroup.DAISY, self.descriptor.daisy_channel_indices),
            ):
                source_indices = self.descriptor.source_indices(cycle_index, board_group)
                production_index = source_indices[1]
                if production_index in dropped:
                    continue
                local_left = source_indices[0] - first_source_index
                local_right = source_indices[1] - first_source_index
                local_production = production_index - first_source_index
                marker_frame = frames.marker_frames[local_production]
                values = np.mean(
                    frames.values_uv[
                        np.asarray(channels, dtype=np.int64),
                        local_left : local_right + 1,
                    ],
                    axis=1,
                    dtype=np.float64,
                )
                source_times = (
                    float(frames.actual_board_time_s[local_left]),
                    float(frames.actual_board_time_s[local_right]),
                )
                midpoint_time = (source_times[0] + source_times[1]) / 2.0
                packets.append(
                    WirelessPacket(
                        model_version=self.descriptor.model_version,
                        authoritative_model_version=frames.model_version,
                        board_group=board_group,
                        cycle_index=cycle_index,
                        channel_indices=channels,
                        source_indices=source_indices,
                        production_index=production_index,
                        package_counter=self.descriptor.package_counter(production_index),
                        board_timestamp_s=midpoint_time,
                        delivery_timestamp_s=(
                            midpoint_time + self.descriptor.packet_delivery_latency_s
                        ),
                        marker_byte=marker_frame.marker_byte,
                        marker_command_ordinal=marker_frame.command_ordinal,
                        marker_frame_index=(
                            marker_frame.consumed_frame_index
                            if marker_frame.marker_byte != 0
                            else None
                        ),
                        values_uv=values,
                        source_board_times_s=source_times,
                    )
                )
        return tuple(packets), frames

    def derive_rows(
        self,
        *,
        start_cycle: int,
        cycle_count: int,
        dropped_production_indices: Iterable[int] = (),
    ) -> WirelessMatrixBatch:
        if not isinstance(start_cycle, int) or isinstance(start_cycle, bool) or start_cycle < 0:
            raise ValueError("start_cycle must be a nonnegative integer")
        if not isinstance(cycle_count, int) or isinstance(cycle_count, bool) or cycle_count < 0:
            raise ValueError("cycle_count must be a nonnegative integer")
        if cycle_count == 0:
            return reconstruct_wireless_rows(
                (), expected_cycle_indices=(), descriptor=self.descriptor
            )
        packets, frames = self._derive_packets_and_frames(
            start_cycle=start_cycle,
            cycle_count=cycle_count,
            dropped_production_indices=dropped_production_indices,
        )
        matrix = reconstruct_wireless_rows(
            packets,
            expected_cycle_indices=range(start_cycle, start_cycle + cycle_count),
            descriptor=self.descriptor,
        )
        packet_by_production = {packet.production_index: packet for packet in packets}
        expected_groups = {
            self.descriptor.production_index(cycle, group): group
            for cycle in range(start_cycle, start_cycle + cycle_count)
            for group in (BoardGroup.CYTON, BoardGroup.DAISY)
        }
        observations: list[HostMarkerObservation] = []
        for marker in frames.marker_frames:
            if marker.marker_byte == 0 or marker.consumed_frame_index is None:
                continue
            production_index = marker.consumed_frame_index
            group = expected_groups.get(production_index)
            if group is None:
                continue
            packet = packet_by_production.get(production_index)
            dropped = packet is None
            production_timestamp = float(
                frames.actual_board_time_s[production_index - frames.start_index]
            )
            delivery_timestamp = self.descriptor.delivery_timestamp_s(production_index)
            observations.append(
                HostMarkerObservation(
                    marker_byte=marker.marker_byte,
                    command_ordinal=int(marker.command_ordinal),
                    authoritative_frame_index=production_index,
                    expected_packet_group=group,
                    wireless_packet_index=production_index,
                    wireless_packet_counter=self.descriptor.package_counter(
                        production_index
                    ),
                    packet_production_timestamp_s=production_timestamp,
                    packet_delivery_timestamp_s=delivery_timestamp,
                    host_observation_timestamp_s=(None if dropped else delivery_timestamp),
                    status=(
                        "missing_wireless_observation" if dropped else "observed"
                    ),
                    dropped=dropped,
                    missing=dropped,
                )
            )
        return replace(
            matrix,
            packets=packets,
            marker_observations=tuple(observations),
        )


def reconstruct_wireless_rows(
    packets: Iterable[WirelessPacket],
    *,
    expected_cycle_indices: Iterable[int],
    descriptor: ProvisionalWirelessInterface | None = None,
) -> WirelessMatrixBatch:
    """Pair packets by exact cycle, omitting every incomplete or duplicate pair."""

    interface = descriptor or ProvisionalWirelessInterface()
    packets = tuple(packets)
    grouped: dict[int, dict[BoardGroup, list[WirelessPacket]]] = {}
    authoritative_versions: set[str] = set()
    for packet in packets:
        authoritative_versions.add(packet.authoritative_model_version)
        grouped.setdefault(packet.cycle_index, {}).setdefault(packet.board_group, []).append(
            packet
        )

    columns: list[np.ndarray] = []
    rows: list[WirelessRowMetadata] = []
    gaps: list[WirelessGapEvent] = []
    for cycle_index in expected_cycle_indices:
        cycle = int(cycle_index)
        groups = grouped.get(cycle, {})
        cyton = groups.get(BoardGroup.CYTON, [])
        daisy = groups.get(BoardGroup.DAISY, [])
        missing = tuple(
            group
            for group, candidates in (
                (BoardGroup.CYTON, cyton),
                (BoardGroup.DAISY, daisy),
            )
            if len(candidates) != 1
        )
        if missing:
            gaps.append(
                WirelessGapEvent(
                    cycle_index=cycle,
                    missing_groups=missing,
                    expected_cyton_production_index=interface.production_index(
                        cycle, BoardGroup.CYTON
                    ),
                    expected_daisy_production_index=interface.production_index(
                        cycle, BoardGroup.DAISY
                    ),
                )
            )
            continue
        cyton_packet = cyton[0]
        daisy_packet = daisy[0]
        columns.append(np.concatenate((cyton_packet.values_uv, daisy_packet.values_uv)))
        rows.append(
            WirelessRowMetadata(
                cycle_index=cycle,
                cyton_source_indices=cyton_packet.source_indices,
                daisy_source_indices=daisy_packet.source_indices,
                cyton_production_index=cyton_packet.production_index,
                daisy_production_index=daisy_packet.production_index,
                cyton_board_timestamp_s=cyton_packet.board_timestamp_s,
                daisy_board_timestamp_s=daisy_packet.board_timestamp_s,
                completed_delivery_timestamp_s=max(
                    cyton_packet.delivery_timestamp_s,
                    daisy_packet.delivery_timestamp_s,
                ),
            )
        )

    values = (
        np.stack(columns, axis=1).astype(np.float64, copy=False)
        if columns
        else np.zeros((16, 0), dtype=np.float64)
    )
    authoritative_model_version = (
        next(iter(authoritative_versions))
        if len(authoritative_versions) == 1
        else ACQUISITION_MODEL_VERSION
    )
    return WirelessMatrixBatch(
        model_version=interface.model_version,
        authoritative_model_version=authoritative_model_version,
        values_uv=values,
        rows=tuple(rows),
        gaps=tuple(gaps),
        packets=tuple(packet for groups in grouped.values() for candidates in groups.values() for packet in candidates),
        marker_observations=tuple(
            HostMarkerObservation(
                marker_byte=packet.marker_byte,
                command_ordinal=int(packet.marker_command_ordinal),
                authoritative_frame_index=int(packet.marker_frame_index),
                expected_packet_group=packet.board_group,
                wireless_packet_index=packet.production_index,
                wireless_packet_counter=packet.package_counter,
                packet_production_timestamp_s=packet.board_timestamp_s,
                packet_delivery_timestamp_s=packet.delivery_timestamp_s,
                host_observation_timestamp_s=packet.delivery_timestamp_s,
            )
            for packet in packets
            if packet.marker_byte != 0
        ),
    )


def lost_cycles(
    dropped_production_indices: Iterable[int],
    descriptor: ProvisionalWirelessInterface | None = None,
) -> frozenset[int]:
    """The cycles (live rows) a set of lost packets removes: a row needs both its packets."""

    interface = descriptor or ProvisionalWirelessInterface()
    cycles: set[int] = set()
    for index in dropped_production_indices:
        index = int(index)
        # Cyton production index 2c + 1, Daisy 2c + 2 (``source_indices``)
        if index % 2 == 1:
            cycles.add((index - 1) // 2)
        elif index >= 2:
            cycles.add((index - 2) // 2)
    return frozenset(cycle for cycle in cycles if cycle >= 0)


def splice_lost_rows(
    batch: WirelessMatrixBatch,
    *,
    dropped_production_indices: Iterable[int],
    descriptor: ProvisionalWirelessInterface | None = None,
) -> WirelessMatrixBatch:
    """Splice the received rows as the real board's host does (pm256 E).

    On the real Cyton+Daisy a lost radio row leaves no trace in the live stream: the
    host stamps the rows it receives on an exact 8 ms grid and there is no counter in
    the recorded row, so a 1,250-row live window spans more board time. Each kept row
    gets its ``delivered_row_index`` (its position among received rows, the same in
    any chunking) and a ``completed_delivery_timestamp_s`` regenerated on that grid.
    Board-side facts (cycle, production indices, board times, values) and the batch's
    ``gaps`` (the emulator's ground truth) are unchanged.
    """

    interface = descriptor or ProvisionalWirelessInterface()
    lost = sorted(lost_cycles(dropped_production_indices, interface))
    if not lost:
        return batch
    rows = []
    for row in batch.rows:
        before = _count_below(lost, row.cycle_index)
        delivered = row.cycle_index - before
        # the no-loss stamp of the row the host believes this is: Daisy packet midpoint
        # of cycle ``delivered`` ((2c + 1.5) board samples) plus the delivery latency
        stamp = (2 * delivered + 1.5) * interface.board_sample_period_s + interface.packet_delivery_latency_s
        rows.append(replace(row, delivered_row_index=delivered, completed_delivery_timestamp_s=stamp))
    return replace(batch, rows=tuple(rows))


def _count_below(sorted_values: list[int], value: int) -> int:
    return bisect_left(sorted_values, value)


def wireless_loss_schedule(
    *, seed: int, first_cycle: int, cycle_count: int, lost_rows: int
) -> tuple[int, ...]:
    """A deterministic set of lost live rows for a campaign (pm256 E).

    ``lost_rows`` distinct cycles in ``[first_cycle, first_cycle + cycle_count)`` chosen
    by ``seed``; returned as the Daisy production indices (2c + 2) for
    ``set_wireless_packet_loss``. Same arguments, same schedule.
    """

    if cycle_count < 0 or lost_rows < 0 or lost_rows > cycle_count or first_cycle < 0:
        raise ValueError("the loss schedule needs 0 <= lost_rows <= cycle_count and first_cycle >= 0")
    rng = np.random.default_rng(int(seed))
    chosen = rng.choice(int(cycle_count), size=int(lost_rows), replace=False)
    return tuple(sorted(2 * (int(first_cycle) + int(offset)) + 2 for offset in chosen))


__all__ = [
    "CYTON_DAISY_WIRELESS_MODEL_VERSION",
    "lost_cycles",
    "splice_lost_rows",
    "wireless_loss_schedule",
    "BoardGroup",
    "ProvisionalWirelessInterface",
    "WirelessPacket",
    "WirelessRowMetadata",
    "WirelessGapEvent",
    "WirelessMatrixBatch",
    "CytonDaisyWirelessDeriver",
    "reconstruct_wireless_rows",
]
