"""Per-step Arm timing log (lane A, a2).

One grep-able INFO line per event, so the next failure names its step::

    ARM_TIMING step=<name> event=start|end wall=<UTC ISO-8601> [duration_s=<s> passed=<bool>] [k=v ...]

``grep ARM_TIMING`` lists every Arm step and every eeg_preflight sub-check
(``step=eeg_preflight.<sub_check>``) with its wall-clock time and duration.  Logging
never changes an Arm result: a logging failure is swallowed.
"""

from __future__ import annotations

import contextlib
import logging
import time
from datetime import datetime, timezone
from typing import Any, Iterator

logger = logging.getLogger("eeg.arm_timing")

PREFIX = "ARM_TIMING"


def _fmt(value: Any) -> str:
    return str(value).replace(" ", "_").replace("\n", " ")


_RESERVED = frozenset({"step", "event", "duration_s"})


def _safe_outcome(outcome: dict) -> dict:
    """A step's outcome keys may not shadow ``_emit``'s own; namespace them."""

    return {(f"outcome_{k}" if k in _RESERVED else k): v for k, v in outcome.items()}


def _emit(step: str, event: str, **fields: Any) -> None:
    try:
        wall = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        extra = "".join(f" {k}={_fmt(v)}" for k, v in fields.items() if v is not None)
        logger.info("%s step=%s event=%s wall=%s%s", PREFIX, step, event, wall, extra)
    except Exception:  # noqa: BLE001 -- logging must never change an Arm result
        pass


@contextlib.contextmanager
def timed_step(step: str) -> Iterator[dict]:
    """Log ``start`` now and ``end`` (duration, plus whatever the body put in ``outcome``).

    The body sets ``outcome["passed"]`` and any extra fields (e.g.
    ``seconds_since_last_sample``) before leaving the block.  An exception is logged as
    ``passed=False error=<type>`` and re-raised.
    """

    outcome: dict = {}
    _emit(step, "start")
    t0 = time.monotonic()
    try:
        yield outcome
    except BaseException as exc:
        _emit(step, "end", duration_s=f"{time.monotonic() - t0:.3f}", passed=False, error=type(exc).__name__)
        raise
    _emit(step, "end", duration_s=f"{time.monotonic() - t0:.3f}", **_safe_outcome(outcome))
