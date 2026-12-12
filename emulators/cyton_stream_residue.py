"""Cyton stopped-state stream-residue model for emulators and test doubles.

On the real board a ``stop_stream`` leaves already-in-flight stream packets
(each starting ``0xA0``) in the serial input. BrainFlow's ``config_board`` then
reads that residue as the start of the reply to the next stopped-state command;
its UTF-8 decode raises ``UnicodeDecodeError`` (session 8, CH11). This module
models exactly that, deterministically, with an injectable clock so no real
time passes in tests.

Model (an emulation of the observed race, not a claim about firmware timing):

* ``stop`` after the stream ran for at least ``min_live_s`` arms a residue tail
  that stays in the serial input until ``residue_window_s`` has elapsed.
* Short-stream mode (``max_live_s`` set; session 8: a restore start, then a stop
  ~70 ms later, then the next command): a stop after at most ``max_live_s`` of
  streaming arms residue that PERSISTS until a reply or a discarded read
  consumes it -- it never expires by time, so waiting alone cannot clear it.
* ``persist_until_read=True`` (session 13: a 5 s stream per channel; residue
  outlasted >= 1.5 s): every such stop arms residue that never expires by time.
* While armed, each stopped-state ``config_board`` reply (up to
  ``polluted_replies`` of them) is contaminated: it raises
  ``UnicodeDecodeError`` whose ``object`` is the residue followed by the real
  reply (or by nothing when ``include_acknowledgement`` is false), padded with
  NULs like BrainFlow's 4096-byte buffer.
* ``drain_serial_input()`` models a discarded read: it returns the number of
  residue bytes that were still pending, and clears them.
"""

from __future__ import annotations

from dataclasses import dataclass, field


STREAM_PACKET_RESIDUE = b"\xa0\x12\xc0\x00\x7f\x05\xff\x80" * 4 + b"\xc0"
BUFFER_CAPACITY = 4096


class ManualClock:
    """Deterministic clock; ``sleep`` advances it instead of waiting."""

    def __init__(self) -> None:
        self.now = 0.0

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))


@dataclass
class StreamResidueModel:
    clock: ManualClock
    residue_window_s: float = 0.300
    min_live_s: float = 0.0
    max_live_s: float | None = None
    # Session-13 shape: every stop of a stream that ran >= ``min_live_s`` arms
    # residue that persists until a read consumes it (it outlasted >= 1.5 s).
    persist_until_read: bool = False
    polluted_replies: int = 1
    include_acknowledgement: bool = True
    residue: bytes = STREAM_PACKET_RESIDUE
    # Register dump behaviour: "tolerable" prefixes residue before the dump
    # (parser already tolerates this); "lost" returns residue only (no $$$).
    dump_pollution: str = "none"
    started_at: float | None = field(default=None, init=False)
    armed_until: float | None = field(default=None, init=False)
    remaining_pollution: int = field(default=0, init=False)
    pollution_events: list[dict] = field(default_factory=list, init=False)
    drained_bytes: int = field(default=0, init=False)

    def on_start(self) -> None:
        self.started_at = self.clock.time()
        self.armed_until = None
        self.remaining_pollution = 0

    def on_stop(self) -> None:
        now = self.clock.time()
        live = None if self.started_at is None else now - self.started_at
        self.started_at = None
        if live is None:
            return
        if self.max_live_s is not None:
            if live <= self.max_live_s:
                self.armed_until = float("inf")  # persists until read
                self.remaining_pollution = int(self.polluted_replies)
        elif live >= self.min_live_s:
            self.armed_until = (
                float("inf") if self.persist_until_read else now + self.residue_window_s
            )
            self.remaining_pollution = int(self.polluted_replies)

    def _armed(self) -> bool:
        return (
            self.armed_until is not None
            and self.clock.time() < self.armed_until
            and self.remaining_pollution > 0
        )

    def drain_serial_input(self) -> int:
        """Discarded read: bytes that were pending; clears them."""

        if self.armed_until is not None and self.clock.time() < self.armed_until:
            pending = len(self.residue)
            self.drained_bytes += pending
            self.armed_until = None
            self.remaining_pollution = 0
            return pending
        return 0

    def contaminate(self, command: str, reply: str) -> None:
        """Raise ``UnicodeDecodeError`` when this reply is polluted."""

        if not self._armed():
            return
        self.remaining_pollution -= 1
        payload = self.residue + (reply.encode("ascii") if self.include_acknowledgement else b"")
        buffer = payload.ljust(BUFFER_CAPACITY, b"\x00")
        self.pollution_events.append({"command": command, "at": self.clock.time()})
        raise UnicodeDecodeError("utf-8", buffer, 0, 1, "invalid start byte")

    def pollute_dump(self, dump: str) -> str:
        if self.dump_pollution == "none" or not self._armed():
            return dump
        self.remaining_pollution -= 1
        self.pollution_events.append({"command": "?", "at": self.clock.time()})
        residue = self.residue.decode("latin-1")
        if self.dump_pollution == "lost":
            return residue
        return residue + dump
