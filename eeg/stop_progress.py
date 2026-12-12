"""What "Stop this Run now" is doing, while it does it (4-5 Dec test sitting: a Stop took 73 s).

A display record only, held in memory. It is not evidence: nothing here is written to a Run,
read by a gate, or able to change what the board is sent. The board and the Stop route note
the step they have reached; every page reads it from the campaign status
(``stop_progress``) and from the ``campaign_stop_progress`` message.

Notes arrive from the board's worker threads, so every access is under one lock. A note with
no Stop in progress (a connect, a normal Run end) is ignored.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

MESSAGE_TYPE = "campaign_stop_progress"
STATUS_FIELD = "stop_progress"

ACCEPTED = "accepted"
CLOSING_CARD = "closing_card"
RADIO_RESET = "radio_reset"
RESTORING_SETTINGS = "restoring_settings"
CHECKING_BOARD = "checking_board"
CONFIRMING_CLOSE = "confirming_close"
RESTORING_MODE = "restoring_mode"
HEADSET_RESTORE = "headset_restore"
FINISHED = "finished"
FAILED = "failed"

STEP_TEXT = {
    ACCEPTED: "Stop accepted. Ending the Run now.",
    CLOSING_CARD: "Closing the recording on the EEG board's card.",
    RADIO_RESET: (
        "The EEG board's radio stopped replying (a known OpenBCI radio defect). "
        "Resetting the radio; its settings are then restored, which takes about 45 seconds."
    ),
    RESTORING_SETTINGS: "The radio was reset. Restoring the board's channel settings",
    CHECKING_BOARD: "Channel settings restored. Checking the board's mode and registers.",
    CONFIRMING_CLOSE: "The board is back. Asking it again to close the recording on its card.",
    RESTORING_MODE: "Putting the board back to its normal mode.",
    HEADSET_RESTORE: "Putting the headset back to its normal settings.",
    FINISHED: "The Stop has finished. See the Campaign page for what was kept and what to do next.",
    FAILED: "The Stop ended with an error on the server. Check the campaign status and the Campaign page.",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(step: str, channel: Optional[int]) -> str:
    text = STEP_TEXT[step]
    if step == RESTORING_SETTINGS:
        return f"{text}: channel {int(channel)} of 16." if channel else f"{text}."
    return text


class StopProgress:
    """The one Stop in progress (or the last one), for display."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._record: Optional[dict] = None
        self._started = 0.0
        self._token = 0

    def begin(self, *, campaign_id: Optional[str], run_id: Optional[str]) -> Optional[int]:
        """A Stop was accepted. Returns its token; ``None`` while one is already in progress
        (a second press never restarts it, and only the first one's request finishes it)."""

        with self._lock:
            if self._record is not None and self._record["active"]:
                return None
            self._token += 1
            self._started = self._clock()
            self._record = {
                "active": True,
                "campaign_id": campaign_id,
                "run_id": run_id,
                "requested_at": _utc_now(),
                "finished_at": None,
                "finished_after_s": None,
                "steps": [],
            }
            self._append(ACCEPTED, None)
            return self._token

    def note(self, step: str, *, channel: Optional[int] = None) -> None:
        with self._lock:
            if self._record is not None and self._record["active"]:
                self._append(step, channel)

    def finish(self, token: Optional[int], *, failed: bool = False) -> None:
        with self._lock:
            if token is None or token != self._token or not (self._record or {}).get("active"):
                return
            self._append(FAILED if failed else FINISHED, None)
            self._record.update(
                active=False, finished_at=_utc_now(),
                finished_after_s=round(self._clock() - self._started, 1),
            )

    def _append(self, step: str, channel: Optional[int]) -> None:
        entry = {"step": step, "text": _text(step, channel), "at": _utc_now()}
        steps = self._record["steps"]
        # One line per step: the channel count replaces its own line.
        if steps and steps[-1]["step"] == step:
            steps[-1] = entry
        else:
            steps.append(entry)

    def snapshot(self) -> Optional[dict]:
        with self._lock:
            if self._record is None:
                return None
            steps = [dict(entry) for entry in self._record["steps"]]
            elapsed = self._record["finished_after_s"]
            if elapsed is None:
                elapsed = round(self._clock() - self._started, 1)
            return {
                **self._record, "steps": steps, "step": steps[-1]["step"],
                "text": steps[-1]["text"], "elapsed_s": elapsed,
            }


def note(owner, step: str, *, channel: Optional[int] = None) -> None:
    """Note ``step`` on ``owner.stop_progress`` when it has one. Never raises: a display
    note must not be able to interrupt a board sequence."""

    progress = getattr(owner, "stop_progress", None)
    if not isinstance(progress, StopProgress):
        return
    progress.note(step, channel=channel)


__all__ = [
    "ACCEPTED", "CHECKING_BOARD", "CLOSING_CARD", "CONFIRMING_CLOSE", "FAILED", "FINISHED",
    "HEADSET_RESTORE", "MESSAGE_TYPE", "RADIO_RESET", "RESTORING_MODE", "RESTORING_SETTINGS",
    "STATUS_FIELD", "STEP_TEXT", "StopProgress", "note",
]
