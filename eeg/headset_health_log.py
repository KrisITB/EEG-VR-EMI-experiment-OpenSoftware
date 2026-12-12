"""part B: the campaign-level headset health record.

The headset's
battery level and temperatures are read over USB (read-only) at the start of each
campaign, at each between-Runs contact check (before the next Run starts) and at
the end of the campaign. They are recorded for information only: a failed reading
is noted and nothing stops.

This module owns the durable side of that record and nothing else:

- :class:`HeadsetHealthLog` appends one JSON line per capture to
  ``headset_health.jsonl`` next to the campaign state file. The file is
  append-only (opened ``"a"``, never truncated or rewritten); each line carries an
  increasing sequence number, the campaign id, the Run slot (between Runs) and the
  capture dict. It is NOT part of any Run's raw inventory, digest or schema.
- :func:`default_capture` calls part A's blocking
  ``vr.headset_health.capture_headset_health(runner, phase, timeout_s=5.0,
  serial=...)`` over the QuestService's logging runner; if the import fails it
  returns a ``status: failed`` dict naming why.

Every function here is fail-soft: nothing raises into the campaign loop. The
orchestrator (``eeg.campaign``) runs :meth:`HeadsetHealthLog.capture_and_record`
on a worker thread, never on the event loop, and never while a Run is active.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("eeg.headset_health_log")

HEADSET_HEALTH_FILENAME = "headset_health.jsonl"
LINE_SCHEMA = "campaign_headset_health_line.v1"
CAPTURE_SCHEMA = "headset_health.v1"  # part A's capture dict schema
#: each ADB call of a capture is bounded at 5 s.
CAPTURE_TIMEOUT_S = 5.0

PHASE_CAMPAIGN_START = "campaign_start"
PHASE_BETWEEN_RUNS = "between_runs"
PHASE_CAMPAIGN_END = "campaign_end"
PHASES = (PHASE_CAMPAIGN_START, PHASE_BETWEEN_RUNS, PHASE_CAMPAIGN_END)

#: A Real-mode reading with no server-owned USB binding: failed, no ADB traffic.
NO_BOUND_SERIAL_ERROR = "no bound headset serial"

#: Recorded (instead of a capture) when the guard refuses: a Run is active.
REFUSED_RUN_ACTIVE = "run_active"

CaptureFn = Callable[[str], Any]


def failed_capture(phase: str, error: str) -> dict:
    """A part-A-shaped ``status: failed`` capture, for when no reading was taken."""

    return {
        "schema": CAPTURE_SCHEMA,
        "phase": phase,
        "captured_at": time.time(),
        "monotonic_s": time.monotonic(),
        "status": "failed",
        "battery": None,
        "thermal": None,
        "error": str(error),
    }


def default_capture(quest: Any, phase: str) -> dict:
    """Part A's blocking capture over the QuestService's logging runner.

    The runner is ``quest._runner`` (the ``_LoggingCommandRunner`` wrapper), so each
    command is logged with its timestamp. The serial is the operator's
    server-owned USB binding (``quest.bound_real_serial``) -- read without any ADB
    traffic, so every ADB call of the reading is one of part A's 5 s calls. With no
    binding the commands go to plain ``adb`` only in emulator mode; in Real mode (or
    when the mode cannot be read) a missing binding is a ``status: failed`` reading
    with ``error: no bound headset serial`` and no ADB traffic, so a Real reading
    never goes to an unbound device (review).

    Never raises: no Quest service, or an import failure of ``vr.headset_health``,
    is recorded as a ``status: failed`` reading.
    """

    try:
        from vr.headset_health import capture_headset_health  # part A
    except Exception as exc:  # noqa: BLE001 -- a broken import is a failed reading, never a crash
        return failed_capture(
            phase, f"vr.headset_health could not be imported ({type(exc).__name__}: {exc})"
        )
    try:
        runner = getattr(quest, "_runner", None) if quest is not None else None
        serial = getattr(quest, "bound_real_serial", None) if quest is not None else None
        emulator = getattr(quest, "is_emulator_enabled", None) if quest is not None else None
    except Exception as exc:  # noqa: BLE001 -- a broken Quest service must not break the campaign
        return failed_capture(phase, f"Quest service unreadable ({type(exc).__name__}: {exc})")
    if runner is None:
        return failed_capture(phase, "no Quest service / ADB runner is available")
    if not serial and emulator is not True:
        # Real mode (or an unreadable mode): never an unscoped ``adb shell``.
        return failed_capture(phase, NO_BOUND_SERIAL_ERROR)
    return capture_headset_health(
        runner, phase, timeout_s=CAPTURE_TIMEOUT_S, serial=str(serial) if serial else None
    )


class HeadsetHealthLog:
    """Append-only ``headset_health.jsonl`` under ``directory``. Thread-safe."""

    def __init__(self, directory: Path, capture: Optional[CaptureFn] = None) -> None:
        self.path = Path(directory) / HEADSET_HEALTH_FILENAME
        self._capture = capture
        self._lock = threading.Lock()
        self._last_seq: Optional[int] = None

    @property
    def enabled(self) -> bool:
        return self._capture is not None

    # ---------------------------------------------------------------- sequence
    def _read_last_seq(self) -> int:
        """Highest ``seq`` already in the file (0 if none or unreadable lines)."""

        last = 0
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                for raw in fh:
                    try:
                        seq = json.loads(raw).get("seq")
                    except Exception:  # noqa: BLE001 -- a torn line is skipped, never fatal
                        continue
                    if isinstance(seq, int) and not isinstance(seq, bool) and seq > last:
                        last = seq
        except FileNotFoundError:
            return 0
        return last

    # ------------------------------------------------------------------- write
    def append(self, entry: dict) -> Optional[dict]:
        """Append one line (``seq`` assigned here). Returns the line, or None on a write error.

        Never raises: a failed write is logged and the campaign carries on.
        """

        with self._lock:
            try:
                if self._last_seq is None:
                    self._last_seq = self._read_last_seq()
                line = {"schema": LINE_SCHEMA, "seq": self._last_seq + 1, **entry}
                text = json.dumps(line, sort_keys=True, default=str) + "\n"
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(text)
                    fh.flush()
                    os.fsync(fh.fileno())
                self._last_seq = line["seq"]
                return line
            except Exception as exc:  # noqa: BLE001 -- a failed write stops nothing
                # Re-read the file next time: the write may have been partial.
                self._last_seq = None
                logger.warning(
                    "[headset-health] could not append to %s (%s: %s); the campaign continues",
                    self.path, type(exc).__name__, exc,
                )
                return None

    # ----------------------------------------------------------------- capture
    def capture_and_record(
        self,
        phase: str,
        *,
        campaign_id: Optional[str],
        purpose: Optional[str] = None,
        run_slot: Optional[int] = None,
        completed_runs: Optional[int] = None,
    ) -> Optional[dict]:
        """BLOCKING: take one reading and append it. Run on a worker thread. Never raises."""

        started = time.time()
        try:
            if self._capture is None:
                return None
            try:
                capture = self._capture(phase)
                if not isinstance(capture, dict):
                    capture = failed_capture(
                        phase, f"capture returned {type(capture).__name__}, not a dict"
                    )
            except Exception as exc:  # noqa: BLE001 -- part A never raises; this is the backstop
                capture = failed_capture(phase, f"{type(exc).__name__}: {exc}")
            if capture.get("status") != "ok":
                logger.warning(
                    "[headset-health] %s reading for campaign %s: status %s (%s)",
                    phase, campaign_id, capture.get("status"), capture.get("error"),
                )
            return self.append(
                {
                    "campaign_id": campaign_id,
                    "purpose": purpose,
                    "phase": phase,
                    "run_slot": run_slot,
                    "completed_runs": completed_runs,
                    "recorded_at": started,
                    "thread": threading.current_thread().name,
                    "refused": None,
                    "capture": capture,
                }
            )
        except Exception:  # noqa: BLE001 -- nothing here may reach the campaign loop
            logger.exception("[headset-health] %s capture could not be recorded", phase)
            return None

    def record_refusal(
        self,
        phase: str,
        reason: str,
        *,
        campaign_id: Optional[str],
        purpose: Optional[str] = None,
        run_slot: Optional[int] = None,
        completed_runs: Optional[int] = None,
    ) -> Optional[dict]:
        """Note that the guard refused a capture (no ADB traffic). Never raises."""

        logger.warning(
            "[headset-health] %s capture refused for campaign %s: %s", phase, campaign_id, reason
        )
        return self.append(
            {
                "campaign_id": campaign_id,
                "purpose": purpose,
                "phase": phase,
                "run_slot": run_slot,
                "completed_runs": completed_runs,
                "recorded_at": time.time(),
                "thread": threading.current_thread().name,
                "refused": str(reason),
                "capture": None,
            }
        )


__all__ = [
    "CAPTURE_TIMEOUT_S",
    "HEADSET_HEALTH_FILENAME",
    "HeadsetHealthLog",
    "NO_BOUND_SERIAL_ERROR",
    "PHASES",
    "PHASE_BETWEEN_RUNS",
    "PHASE_CAMPAIGN_END",
    "PHASE_CAMPAIGN_START",
    "REFUSED_RUN_ACTIVE",
    "default_capture",
    "failed_capture",
]
