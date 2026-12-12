"""Stream-lost guard for the quality-limits press and every contact scan.

Hardware session 9: a contact scan ran on a link the stream-loss watchdog had
already reported dead (STREAM LOSS 18:57:23, scan from 18:57:33, CH01 4/625).
Every path that would send a board command for a contact scan refuses first
when no samples arrived in the last ``STREAM_FRESH_WINDOW_S`` seconds, or when
the watchdog has latched a loss. Hardware link only: the synthetic emulator has
no serial link to lose. Evidence/refusal only; no threshold or QC policy.
"""

from __future__ import annotations

import time
from typing import Any

STREAM_FRESH_WINDOW_S = 2.0
# Diagnosis wording only: appended to a contact-scan result when the board
# stopped answering or streaming during the scan, so a dead board is not read
# as a bad electrode contact. It changes no acceptance rule or threshold.
BOARD_STOPPED_HINT = "board stopped responding, most likely battery or radio"
# Original operator wording kept as the prefix; the hint is appended.
STREAM_LOST_MESSAGE = f"EEG stream lost — switch the board off and on ({BOARD_STOPPED_HINT})"


class StreamLostError(RuntimeError):
    """Raised before any board command when the EEG link is already dead."""


def stream_lost_reason(bfm: Any, *, now: float | None = None) -> str | None:
    """``STREAM_LOST_MESSAGE`` when the hardware link is dead, else ``None``.

    Fail-closed: a missing timestamp (no sample ever seen) counts as lost. The
    latched ``stream_loss_detected`` flag refuses on its own, because the
    stream loop refreshes the timestamp while an impedance state is observed.
    """

    if getattr(bfm, "is_emulator", False) or getattr(bfm, "source_mode", None) == "emulator":
        return None
    if bool(getattr(bfm, "stream_loss_detected", False)):
        return STREAM_LOST_MESSAGE
    last = getattr(bfm, "_stream_loss_last_successful_sample_monotonic", None)
    if last is None:
        return STREAM_LOST_MESSAGE
    current = time.monotonic() if now is None else now
    if current - float(last) > STREAM_FRESH_WINDOW_S:
        return STREAM_LOST_MESSAGE
    return None


def require_stream_alive(bfm: Any) -> None:
    reason = stream_lost_reason(bfm)
    if reason is not None:
        raise StreamLostError(reason)
