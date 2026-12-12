"""Quest refresh evidence ingestion, cadence analysis, and decisions."""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import hashlib
import json
import math
import logging
import statistics
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Optional

from vr.refresh_state import (
    DECLARED_RATE_RESULT_FIELDS,
    CallbackIntervalSummary,
    QuestRefreshPolicy,
    QuestRefreshResult,
    RefreshRequestOutcome,
    RefreshVerificationStatus,
    policy_profile,
)
from vr.refresh_adherence import QuestRetainedAdherenceMonitor

logger = logging.getLogger("eeg-vr-emi")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


#: start-to-start spacing of ADB active-mode reads after a refresh
#: command. Hardware session 16's timing check read at this same 100 ms
#: spacing (measured median 100.2 ms, max 115.5 ms) and found the active mode
#: switches 0.81-1.06 s after ``setprop`` (one 0.42 s outlier), so its
#: distribution applies directly and time-to-match is resolved to about one
#: read. One read is ``getprop`` + ``dumpsys display`` (two adb commands); at
#: most ~100 reads fit in the 10 s limit. Not a threshold: the verdict rule and
#: the limit are unchanged.
ADB_ACTIVE_MODE_REREAD_INTERVAL_S = 0.1

#: The retained-coverage rule a refresh result was judged by (recorded on
#: ``threshold_status.retained_coverage.coverage_rule``). D-161 with definition A
#: (pm341): gaps between the page's heartbeats on the page clock, from the first
#: heartbeat (start-edge guard against the page's receipt of the open message) to the
#: page's close marker; every page message received. A result without the field was
#: judged on server arrival for every gap (before D-161).
RETAINED_COVERAGE_RULE = "v6_d161_definition_a_page_clock.v1"

#: v6 (D-164, PM pm341): how "verified" is judged over a retained window -- reported
#: display mode within 0.5 Hz (heartbeats and the post-audit ADB mode, as before) and
#: the mean frame interval within 2 % of 1 / requested rate, with the frames spanning
#: the whole window from the server's open decision with no gap over 1.0 s. Missed
#: frames and long gaps are recorded, never failing on their own.
RETAINED_WINDOW_VERIFICATION_RULE = "v6_d164_mean_frame_interval.v1"


def _recorded_retained_rules(threshold_status: dict[str, Any]) -> dict[str, Any]:
    """The part of ``threshold_status`` a Run's result summary carries for Main QC
    (``eeg.operational_qc.automation._refresh_evidence``): which rules judged the retained
    window. Only those fields; the full record stays in the saved result file. A block the
    window does not have (not yet judged, or no browser window) stays ``None``.
    """

    def _block(name: str, fields: tuple[str, ...]) -> Optional[dict[str, Any]]:
        block = threshold_status.get(name)
        if not isinstance(block, dict):
            return None
        return {field_name: block.get(field_name) for field_name in fields}

    return {
        "retained_coverage": _block("retained_coverage", ("source", "coverage_rule")),
        "retained_window_verification": _block("retained_window_verification", ("rule",)),
    }


@dataclass(frozen=True)
class AdbActiveModeReread:
    """The record of one ADB active-mode re-read after a refresh command."""

    mode: str
    target_rate_hz: float
    tolerance_hz: float
    timeout_s: float
    interval_s: float
    matched: bool
    time_to_match_s: Optional[float]
    elapsed_s: float
    verdict_read: dict[str, Any]
    reads: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "quest_adb_active_mode_reread.v1",
            "mode": self.mode,
            "target_rate_hz": self.target_rate_hz,
            "tolerance_hz": self.tolerance_hz,
            "timeout_s": self.timeout_s,
            "interval_s": self.interval_s,
            "matched": self.matched,
            "time_to_match_s": self.time_to_match_s,
            "elapsed_s": self.elapsed_s,
            "read_count": len(self.reads),
            "verdict_read_index": self.verdict_read.get("_reread_index"),
            "reads": [dict(item) for item in self.reads],
        }


def _active_mode_matches(value: Any, target: float, tolerance: float) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and abs(number - float(target)) <= float(tolerance)


async def reread_adb_active_mode(
    read: Callable[[], Awaitable[dict[str, Any]]],
    *,
    target_rate_hz: float,
    tolerance_hz: float,
    timeout_s: float,
    interval_s: float = ADB_ACTIVE_MODE_REREAD_INTERVAL_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> AdbActiveModeReread:
    """Re-read the ADB active mode until it matches the target or the limit expires.

    A read counts only if it *completed* within ``timeout_s`` of the start; a
    read that shows the target after the limit is recorded but never counted,
    so a slow switch cannot pass late. The verdict read is the matching read,
    or else the last read that completed within the limit (its old, third or
    ambiguous value then gives the existing mismatch/inconclusive verdict).
    When no read completed within the limit, the verdict read carries no
    active mode. The match rule is the verification engine's own
    (``|active - target| <= nominal_tolerance_hz``).
    """

    started = float(clock())
    reads: list[dict[str, Any]] = []
    verdict: Optional[dict[str, Any]] = None
    matched = False
    time_to_match: Optional[float] = None
    while True:
        read_started = float(clock())
        status = dict(await read() or {})
        read_completed = float(clock())
        offset_end = read_completed - started
        # a limit that is already spent (timeout_s <= 0) lets no read count.
        within_limit = float(timeout_s) > 0.0 and offset_end <= float(timeout_s)
        value = status.get("adb_active_mode_hz")
        is_match = within_limit and _active_mode_matches(value, target_rate_hz, tolerance_hz)
        index = len(reads)
        reads.append({
            "index": index,
            "started_offset_s": read_started - started,
            "completed_offset_s": offset_end,
            "adb_active_mode_hz": value,
            "status": status.get("status"),
            "within_limit": within_limit,
            "matched": is_match,
        })
        if within_limit:
            verdict = {**status, "_reread_index": index}
        if is_match:
            matched = True
            time_to_match = offset_end
            break
        if not within_limit:
            break
        now = float(clock())
        next_start = read_started + float(interval_s)
        if next_start - started > float(timeout_s):
            break
        await sleep(max(0.0, next_start - now))
    if verdict is None:
        verdict = {
            "status": "error",
            "message": "no ADB active-mode read completed within the verification limit",
            "adb_active_mode_hz": None,
        }
    return AdbActiveModeReread(
        mode="reread_until_match_or_limit",
        target_rate_hz=float(target_rate_hz),
        tolerance_hz=float(tolerance_hz),
        timeout_s=float(timeout_s),
        interval_s=float(interval_s),
        matched=matched,
        time_to_match_s=time_to_match,
        elapsed_s=float(clock()) - started,
        verdict_read=verdict,
        reads=tuple(reads),
    )


def _operator_scope(policy: QuestRefreshPolicy) -> str:
    if policy.evidence_scope == "main_experiment_operational_qc":
        return "MAIN EXPERIMENT MANIPULATION-ADHERENCE QC — NOT OPTICAL MEASUREMENT"
    return "NONFORMAL / PROVISIONAL"


def _quantile(values: list[float], fraction: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


class QuestCallbackCadenceAnalyzer:
    """Pure analyzer retaining raw delivery and inferred base cadence separately."""

    def analyze(
        self,
        timestamps_ms: Iterable[float],
        *,
        requested_rate_hz: float,
        policy: QuestRefreshPolicy,
    ) -> CallbackIntervalSummary:
        values = list(timestamps_ms)
        raw_intervals: list[float] = []
        classified_base_intervals: list[float] = []
        invalid_reasons: list[str] = []
        missed = doubled = long_gaps = invalid = 0
        expected = 1.0 / float(requested_rate_hz)
        absolute = float(policy.thresholds["integer_multiple_absolute_tolerance_seconds"])
        relative = float(policy.thresholds["integer_multiple_relative_tolerance_fraction"])
        tolerance = max(absolute, expected * relative)

        for index in range(1, len(values)):
            previous, current = values[index - 1], values[index]
            try:
                previous_f, current_f = float(previous), float(current)
            except (TypeError, ValueError):
                invalid += 1
                invalid_reasons.append(f"nonfinite_timestamp:{index}")
                continue
            if not math.isfinite(previous_f) or not math.isfinite(current_f):
                invalid += 1
                invalid_reasons.append(f"nonfinite_timestamp:{index}")
                continue
            delta_ms = current_f - previous_f
            if delta_ms == 0:
                invalid += 1
                invalid_reasons.append(f"duplicate_timestamp:{index}")
                continue
            if delta_ms < 0:
                invalid += 1
                invalid_reasons.append(f"decreasing_timestamp:{index}")
                continue
            interval = delta_ms / 1000.0
            raw_intervals.append(interval)
            multiple = max(1, int(round(interval / expected)))
            if abs(interval - multiple * expected) <= tolerance:
                classified_base_intervals.append(interval / multiple)
                if multiple > 1:
                    missed += multiple - 1
                if multiple == 2:
                    doubled += 1
                if multiple >= int(policy.thresholds["long_gap_minimum_frame_multiple"]):
                    long_gaps += 1

        total_intervals = max(0, len(values) - 1)
        valid = len(raw_intervals)
        valid_fraction = valid / total_intervals if total_intervals else None
        median_raw = statistics.median(raw_intervals) if raw_intervals else None
        median_base = statistics.median(classified_base_intervals) if classified_base_intervals else None
        mad = (
            statistics.median(abs(value - median_raw) for value in raw_intervals)
            if median_raw is not None
            else None
        )

        # A decreasing timestamp invalidates continuity and never creates a rate segment.
        decreasing = any(reason.startswith("decreasing_timestamp") for reason in invalid_reasons)
        segment_count = 1 if raw_intervals and not decreasing else (None if not raw_intervals else 0)
        if segment_count == 1:
            width = int(policy.thresholds["sustained_shift_minimum_intervals"])
            tolerance_fraction = float(policy.thresholds["callback_rate_tolerance_fraction"])
            windows = [
                statistics.median(raw_intervals[i : i + width])
                for i in range(0, max(0, len(raw_intervals) - width + 1), width)
            ]
            shifts = sum(
                1
                for left, right in zip(windows, windows[1:])
                if abs((1.0 / right) - (1.0 / left)) / max(1.0 / left, 1e-9) > tolerance_fraction
            )
            segment_count += shifts

        # D-166: the whole window's mean frame interval (used when no missed-frame window is recorded).
        mean_interval_ms, mean_rate = mean_frame_interval(values)
        return CallbackIntervalSummary(
            callback_count=len(values),
            valid_callback_count=valid,
            valid_callback_fraction=valid_fraction,
            callback_interval_q05_seconds=_quantile(raw_intervals, 0.05),
            callback_interval_q25_seconds=_quantile(raw_intervals, 0.25),
            callback_interval_median_seconds=median_raw,
            callback_interval_q75_seconds=_quantile(raw_intervals, 0.75),
            callback_interval_q95_seconds=_quantile(raw_intervals, 0.95),
            maximum_callback_interval_seconds=max(raw_intervals) if raw_intervals else None,
            observed_callback_delivery_rate_hz=(1.0 / median_raw if median_raw else None),
            inferred_base_cadence_hz=(1.0 / median_base if median_base else None),
            # Explicit compatibility alias; never rendered as delivery rate.
            effective_callback_rate_hz=(1.0 / median_base if median_base else None),
            median_absolute_interval_deviation_seconds=mad,
            missed_frame_count=missed if raw_intervals else None,
            doubled_interval_count=doubled if raw_intervals else None,
            long_gap_count=long_gaps if raw_intervals else None,
            invalid_interval_count=invalid if total_intervals else None,
            rate_segment_count=segment_count,
            evidence_duration_seconds=(sum(raw_intervals) if raw_intervals else None),
            continuity_valid=not decreasing,
            invalidation_reasons=invalid_reasons,
            mean_frame_interval_seconds=(mean_interval_ms / 1000.0 if mean_interval_ms is not None else None),
            mean_frame_rate_hz=mean_rate,
        )


MISSED_FRAME_WINDOW_RULE = "d123_post_confirmation_missed_frames.v1"
MISSED_FRAME_WINDOW_CONFIRMED = "confirmed"
MISSED_FRAME_WINDOW_SAME_RATE = "whole_window_same_rate"
MISSED_FRAME_WINDOW_UNCONFIRMED = "unconfirmed"
MISSED_FRAME_WINDOW_EMPTY = "no_frames_after_confirmation"
#: The page's frame-clock position of a frameratechange event: the timestamp of
#: the last animation-frame callback recorded before the event fired.
FRAME_CLOCK_POSITION_FIELD = "last_callback_timestamp_ms"


def _finite_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


#: D-164 / D-166: the frame-timing rate is 1 / the mean frame interval, never a count per second.
MEAN_FRAME_RATE_BASIS = "rate_from_the_mean_frame_interval"
BOUNDARY_FRAME_TIMING_RULE = "d166_boundary_mean_frame_interval.v1"
#: vr M1 (PM pm348 item 3): on a changed-rate boundary the mean frame interval needs at least
#: this many counted frame intervals after the rate-change confirmation. With fewer the boundary
#: keeps collecting within the existing limit (``real_changed_boundary_seconds``); it is neither
#: verified nor failed early, and at the limit it times out. The same-rate path has no
#: confirmation; its whole-window mean already needs ``same_rate_minimum_valid_intervals``.
BOUNDARY_MINIMUM_POST_CONFIRMATION_INTERVALS = 60
TOO_FEW_POST_CONFIRMATION_INTERVALS = "too_few_post_confirmation_intervals"


def post_confirmation_intervals_short(window: Optional[dict[str, Any]], *, same_rate: bool) -> bool:
    """True when a changed-rate window has a placed confirmation but fewer than the minimum
    counted intervals after it (vr M1). An unconfirmed window is not this case (it fails closed
    as ``missed_frame_window_unconfirmed``); nor is the same-rate path."""

    if same_rate or not window:
        return False
    if window.get("status") not in {MISSED_FRAME_WINDOW_CONFIRMED, MISSED_FRAME_WINDOW_EMPTY}:
        return False
    return int(window.get("counted_interval_count") or 0) < BOUNDARY_MINIMUM_POST_CONFIRMATION_INTERVALS


def mean_frame_interval(frames_ms: Iterable[Any]) -> tuple[Optional[float], Optional[float]]:
    """The mean frame interval (ms) and its rate (Hz): ``(t_last - t_first) / (N - 1)`` over the
    finite frame timestamps in time order. One formula for the boundary (D-166) and the retained
    window (D-164); ``(None, None)`` with fewer than two frames."""

    values = sorted(number for number in (_finite_float(value) for value in frames_ms) if number is not None)
    if len(values) < 2:
        return None, None
    interval = (values[-1] - values[0]) / (len(values) - 1)
    return interval, (1000.0 / interval if interval > 0 else None)


def missed_frame_window(
    timestamps_ms: Iterable[Any],
    *,
    frameratechange_events: Iterable[dict[str, Any]],
    refresh_revision: int,
    requested_rate_hz: float,
    same_rate: bool,
    policy: QuestRefreshPolicy,
    analyzer: Optional["QuestCallbackCadenceAnalyzer"] = None,
) -> dict[str, Any]:
    """which frames of a verification window the missed-frame count uses.

    Decision (operator) missed frames are counted only
    frames delivered after the headset has confirmed the new rate; the
    allowance is unchanged. The confirmation used here is the page's
    ``frameratechange`` event for the target rate. Its position is taken on the
    page's own frame clock (``last_callback_timestamp_ms``: the last frame
    recorded before the event fired), never from its ``performance.now``
    stamp: the frame timestamps are the A-Frame scene clock, which runs a
    per-page constant behind ``performance.now`` (about 0.3 s in campaign
    d7f01eb9), so comparing the two would drop real post-switch frames.

    same-rate path (no rate change, so no confirmation event) every frame
    of the window is counted, so the window is never shortened and no miss is
    lost. A changed-rate window with no placed confirmation, or with no frame
    interval after it, is reported as such and the engine fails it closed.
    """

    analyzer = analyzer or QuestCallbackCadenceAnalyzer()
    values = list(timestamps_ms)
    whole = analyzer.analyze(values, requested_rate_hz=requested_rate_hz, policy=policy)
    whole_interval_ms, whole_rate = mean_frame_interval(values)
    record: dict[str, Any] = {
        "rule": MISSED_FRAME_WINDOW_RULE,
        "callback_count": len(values),
        "whole_window_missed_frame_count": whole.missed_frame_count,
        "confirmation_source": None,
        "confirmation_evidence_sequence": None,
        "confirmation_browser_monotonic_timestamp": None,
        "confirmation_frame_clock_position_ms": None,
        "usb_mode_read_used_as_confirmation": False,
        "excluded_pre_confirmation_callback_count": 0,
        "counted_callback_count": len(values),
        "counted_interval_count": whole.valid_callback_count,
        "missed_frame_count": whole.missed_frame_count,
        "doubled_interval_count": whole.doubled_interval_count,
        # D-166: the boundary's frame timing is judged on these same frames' mean interval.
        "mean_frame_interval_ms": whole_interval_ms,
        "mean_frame_rate_hz": whole_rate,
    }
    if same_rate:
        return {**record, "status": MISSED_FRAME_WINDOW_SAME_RATE}

    tolerance = float(policy.thresholds["nominal_tolerance_hz"])
    placed: list[tuple[float, dict[str, Any]]] = []
    matching = 0
    for event in frameratechange_events:
        if event.get("refresh_revision") not in {None, refresh_revision}:
            continue
        nominal = _finite_float(event.get("observed_nominal_rate_hz"))
        if nominal is None or abs(nominal - float(requested_rate_hz)) > tolerance:
            continue
        matching += 1
        if FRAME_CLOCK_POSITION_FIELD not in event:
            continue  # a page that does not report the position cannot place it
        position = event.get(FRAME_CLOCK_POSITION_FIELD)
        if position is None:
            # The event fired before any frame was recorded: every frame is after it.
            placed.append((-math.inf, event))
            continue
        number = _finite_float(position)
        if number is not None:
            placed.append((number, event))

    unconfirmed = {
        **record,
        "status": MISSED_FRAME_WINDOW_UNCONFIRMED,
        "matching_frameratechange_count": matching,
        "counted_callback_count": 0,
        "counted_interval_count": None,
        "missed_frame_count": None,
        "doubled_interval_count": None,
        "mean_frame_interval_ms": None,
        "mean_frame_rate_hz": None,
    }
    if not placed:
        return unconfirmed

    # The earliest placed confirmation counts the most frames.
    anchor, event = min(placed, key=lambda item: item[0])
    start = len(values)
    for index, value in enumerate(values):
        number = _finite_float(value)
        if number is not None and number > anchor:
            start = index
            break
    counted = values[start:]
    post = analyzer.analyze(counted, requested_rate_hz=requested_rate_hz, policy=policy)
    post_interval_ms, post_rate = mean_frame_interval(counted)
    record.update({
        "matching_frameratechange_count": matching,
        "confirmation_source": "frameratechange",
        "confirmation_evidence_sequence": event.get("evidence_sequence"),
        "confirmation_browser_monotonic_timestamp": event.get("browser_monotonic_timestamp"),
        "confirmation_frame_clock_position_ms": None if math.isinf(anchor) else anchor,
        "excluded_pre_confirmation_callback_count": start,
        "counted_callback_count": len(counted),
        "counted_interval_count": post.valid_callback_count,
        "missed_frame_count": post.missed_frame_count,
        "doubled_interval_count": post.doubled_interval_count,
        "mean_frame_interval_ms": post_interval_ms,
        "mean_frame_rate_hz": post_rate,
    })
    if not post.valid_callback_count:
        return {**record, "status": MISSED_FRAME_WINDOW_EMPTY, "missed_frame_count": None}
    return {**record, "status": MISSED_FRAME_WINDOW_CONFIRMED}


def _declared_rate_measurement(
    timestamps_ms: list[Any], window: Optional[dict[str, Any]], requested_rate_hz: int, same_rate: bool,
) -> dict[str, Any]:
    """pm256 (F): the window's achieved rate against the declared rate, from the same
    frames the missed-frame count uses (after the confirmation; the whole window on
    the same-rate path; none when the change was never confirmed). Record only."""

    from vr.declared_rate_check import window_measurement

    status = (window or {}).get("status")
    if same_rate or status == MISSED_FRAME_WINDOW_SAME_RATE:
        frames = list(timestamps_ms)
    elif status == MISSED_FRAME_WINDOW_CONFIRMED:
        anchor = _finite_float((window or {}).get("confirmation_frame_clock_position_ms"))
        frames = [
            value for value in timestamps_ms
            if anchor is None or ((number := _finite_float(value)) is not None and number > anchor)
        ]
    else:
        frames = []
    try:
        measurement = window_measurement(frames, nominal_hz=int(requested_rate_hz))
    except Exception as exc:  # noqa: BLE001 -- a record field must never break the decision
        logger.exception("Declared-rate measurement failed for a %s Hz window", requested_rate_hz)
        measurement = {"measurement_error": f"{type(exc).__name__}: {exc}"}
    measurement["frames_used"] = len(frames)
    measurement["frames_source"] = status
    return measurement


@dataclass(frozen=True)
class EvidenceIngestionResult:
    accepted: bool
    duplicate: bool = False
    incomplete: bool = False
    reason: Optional[str] = None


class QuestRefreshEvidenceStore:
    """Bounded serialized evidence queue with append-only JSONL persistence."""

    def __init__(
        self,
        *,
        policy: QuestRefreshPolicy,
        path_provider: Optional[Callable[[dict[str, Any]], Optional[Path]]] = None,
        on_event: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
    ) -> None:
        self.policy = policy
        self.path_provider = path_provider
        self.on_event = on_event
        self.on_apply_failure: Optional[Callable[[dict[str, Any], BaseException], Awaitable[None]]] = None
        self._queue: asyncio.Queue[tuple[dict[str, Any], int]] = asyncio.Queue(
            maxsize=int(policy.thresholds["maximum_pending_chunks"])
        )
        self._pending_bytes = 0
        self._worker: Optional[asyncio.Task] = None
        self._diagnostic_write_lock = asyncio.Lock()
        self._diagnostic_tasks: set[asyncio.Task] = set()
        self._diagnostic_persistence_failures: list[dict[str, str]] = []
        self._seen: dict[tuple[str, int], str] = {}
        self._expected: dict[str, int] = {}
        self.diagnostics: list[dict[str, Any]] = []

    async def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run(), name="quest-refresh-evidence-store")

    async def submit(self, event: dict[str, Any]) -> EvidenceIngestionResult:
        await self.start()
        session = str(event.get("browser_session_id") or "")
        try:
            sequence = int(event["evidence_sequence"])
        except (KeyError, TypeError, ValueError):
            return self._reject(event, "missing_or_invalid_evidence_sequence")
        if not session:
            return self._reject(event, "missing_browser_session_id")

        timestamps = event.get("callback_timestamps_ms")
        maximum = int(self.policy.thresholds["maximum_timestamps_per_chunk"])
        if isinstance(timestamps, list) and len(timestamps) > maximum:
            return self._reject(event, "maximum_timestamps_per_chunk_exceeded")

        serialized = json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=True)
        size = len(serialized.encode("utf-8"))
        digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        key = (session, sequence)
        if key in self._seen:
            if self._seen[key] == digest:
                return EvidenceIngestionResult(accepted=True, duplicate=True)
            return self._reject(event, "conflicting_duplicate", invalid=True)

        expected = self._expected.get(session, 0)
        if sequence < expected:
            return self._reject(event, "out_of_order_sequence", invalid=True)
        incomplete = sequence > expected
        if incomplete:
            self._diagnostic(event, "missing_sequence", expected_sequence=expected)
        self._expected[session] = sequence + 1
        self._seen[key] = digest

        limit = int(self.policy.thresholds["maximum_pending_bytes"])
        if self._queue.full() or self._pending_bytes + size > limit:
            self._seen.pop(key, None)
            return self._reject(event, "evidence_queue_overflow", invalid=True)
        self._pending_bytes += size
        self._queue.put_nowait((dict(event), size))
        return EvidenceIngestionResult(accepted=True, incomplete=incomplete)

    async def finalize(self) -> bool:
        """Drain accepted evidence; diagnostic persistence is drained by ``close``."""

        timeout = float(self.policy.thresholds["finalization_timeout_seconds"])
        try:
            await asyncio.wait_for(self._queue.join(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            self._diagnostic({}, "unflushed_final_chunk")
            return False

    async def close(self) -> None:
        """Drain evidence and every pending diagnostic append before returning."""

        await self.finalize()
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
            self._worker = None
        if self._diagnostic_tasks:
            await asyncio.gather(*tuple(self._diagnostic_tasks), return_exceptions=True)

    def _reject(self, event: dict[str, Any], reason: str, *, invalid: bool = False) -> EvidenceIngestionResult:
        self._diagnostic(event, reason, invalid=invalid)
        return EvidenceIngestionResult(accepted=False, incomplete=True, reason=reason)

    def _diagnostic(self, event: dict[str, Any], reason: str, **extra: Any) -> None:
        diagnostic = {
            "reason": reason,
            "refresh_revision": event.get("refresh_revision"),
            "browser_session_id": event.get("browser_session_id"),
            "evidence_sequence": event.get("evidence_sequence"),
            "recorded_at": utc_now(),
            **extra,
        }
        self.diagnostics.append(diagnostic)
        path = self.path_provider(event) if self.path_provider else None
        if path is not None:
            destination = path.with_name("diagnostics.v1.jsonl")
            line = json.dumps(diagnostic, sort_keys=True, separators=(",", ":")) + "\n"
            try:
                task = asyncio.get_running_loop().create_task(
                    self._append_diagnostic_line(destination, line)
                )
                self._diagnostic_tasks.add(task)
                task.add_done_callback(self._diagnostic_tasks.discard)
            except RuntimeError:
                pass

    async def _append_diagnostic_line(self, destination: Path, line: str) -> None:
        """Serialize this store's diagnostic appends without blocking the event loop."""

        async with self._diagnostic_write_lock:
            try:
                await asyncio.to_thread(self._append_line, destination, line)
            except Exception as exc:  # Diagnostic failures must not recurse into diagnostics.
                self._diagnostic_persistence_failures.append({
                    "destination": str(destination),
                    "error_type": type(exc).__name__,
                    "detail": str(exc),
                })

    async def _run(self) -> None:
        while True:
            event, size = await self._queue.get()
            try:
                event.setdefault("backend_received_timestamp", utc_now())
                path = self.path_provider(event) if self.path_provider else None
                if path is not None:
                    line = json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=True) + "\n"
                    try:
                        await asyncio.to_thread(self._append_line, path, line)
                    except Exception as exc:  # pragma: no cover - filesystem failures are platform-specific
                        self._diagnostic(event, "evidence_persistence_failure", detail=str(exc), invalid=True)
                        event["evidence_persistence_failed"] = True
                        event["evidence_persistence_error"] = str(exc)
                if self.on_event is not None:
                    try:
                        await self.on_event(event)
                    except Exception as exc:
                        # R-05: one failing event must not kill the worker and
                        # silently strand every later accepted event.
                        self._diagnostic(event, "evidence_apply_failure", detail=str(exc), invalid=True)
                        if self.on_apply_failure is not None:
                            try:
                                await self.on_apply_failure(event, exc)
                            except Exception:
                                logger.exception("quest refresh evidence apply-failure handler failed")
            finally:
                self._pending_bytes = max(0, self._pending_bytes - size)
                self._queue.task_done()

    @staticmethod
    def _append_line(path: Path, line: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="") as handle:
            handle.write(line)


RESULT_WRITER_THREAD_PREFIX = "quest-refresh-result-writer"


class QuestRefreshResultWriter:
    """R-06: ordered, tracked, off-loop writer for result records.

    The caller snapshots the record (serializes it) on the event loop; the
    disk work (``mkdir`` + write) runs on this writer's own single thread
    (not the shared default executor), one job at a time in submission
    order, so a slow disk never stalls the shared loop and a later snapshot
    can never be overwritten by an earlier one. Every job is tracked:
    ``write`` returns its outcome within ``write_timeout_s``, ``close`` drains
    within ``close_timeout_s``, and every failure (error, cancellation,
    timeout, writes left unsaved at close) is recorded in ``failures`` and
    reported through ``on_failure`` -- never silently dropped.
    """

    def __init__(self, *, write_timeout_s: float = 5.0, close_timeout_s: float = 5.0) -> None:
        self._queue: asyncio.Queue[tuple[Path, str, asyncio.Future]] = asyncio.Queue()
        self._worker: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self.write_timeout_s = float(write_timeout_s)
        self.close_timeout_s = float(close_timeout_s)
        self.failures: list[dict[str, str]] = []
        self.write_threads: collections.deque[str] = collections.deque(maxlen=64)
        self.on_failure: Optional[Callable[[dict[str, str]], None]] = None

    def _record_failure(self, destination: Any, error_type: str, detail: str) -> None:
        entry = {
            "destination": str(destination),
            "error_type": error_type,
            "detail": detail,
            "recorded_at": utc_now(),
        }
        self.failures.append(entry)
        if self.on_failure is not None:
            try:
                self.on_failure(entry)
            except Exception:  # reporting must never break the writer
                logger.exception("quest refresh result-writer failure report failed")

    def submit(self, destination: Path, text: str) -> asyncio.Future:
        """Enqueue a snapshot now (ordering is fixed at call time)."""

        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            # A writer outliving its loop would strand every later write; start
            # fresh on the running loop (jobs left on a closed loop are recorded).
            if self._loop is not None and not self._queue.empty():
                self._record_failure(
                    "", "EventLoopChanged",
                    f"{self._queue.qsize()} queued write(s) left on a previous event loop",
                )
            self._queue = asyncio.Queue()
            self._worker = None
            self._loop = loop
        if self._worker is None or self._worker.done():
            self._worker = loop.create_task(self._run(), name=RESULT_WRITER_THREAD_PREFIX)
        future: asyncio.Future = loop.create_future()
        self._queue.put_nowait((Path(destination), text, future))
        return future

    async def wait(self, future: asyncio.Future, destination: Path) -> bool:
        """Await one submitted write, bounded by ``write_timeout_s``."""

        try:
            return bool(await asyncio.wait_for(asyncio.shield(future), timeout=self.write_timeout_s))
        except asyncio.TimeoutError:
            self._record_failure(
                destination, "WriteTimeout",
                f"write not confirmed within {self.write_timeout_s} s; treated as not saved",
            )
            return False

    async def write(self, destination: Path, text: str) -> bool:
        """Persist one snapshot off-loop and return whether it reached disk."""

        return await self.wait(self.submit(destination, text), destination)

    async def close(self) -> None:
        if self._worker is None or self._loop is not asyncio.get_running_loop():
            self._worker = None
            self._shutdown_executor()
            return
        try:
            await asyncio.wait_for(self._queue.join(), timeout=self.close_timeout_s)
        except asyncio.TimeoutError:
            unsaved = []
            while not self._queue.empty():
                destination, _text, future = self._queue.get_nowait()
                self._queue.task_done()
                unsaved.append(str(destination))
                if not future.done():
                    future.set_result(False)
            self._record_failure(
                ",".join(unsaved), "CloseTimeout",
                f"writer did not drain within {self.close_timeout_s} s; "
                f"{len(unsaved)} queued write(s) not saved",
            )
        self._worker.cancel()
        try:
            await self._worker
        except asyncio.CancelledError:
            pass
        self._worker = None
        self._shutdown_executor()

    def _shutdown_executor(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False)
            self._executor = None

    def _fail_queued(self, detail: str) -> None:
        unsaved = []
        while not self._queue.empty():
            destination, _text, future = self._queue.get_nowait()
            self._queue.task_done()
            unsaved.append(str(destination))
            if not future.done():
                future.set_result(False)
        if unsaved:
            self._record_failure(",".join(unsaved), "Cancelled", f"{detail}; {len(unsaved)} queued write(s) not saved")

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                destination, text, future = await self._queue.get()
            except asyncio.CancelledError:
                self._fail_queued("writer cancelled while idle")
                raise
            ok = False
            try:
                if self._executor is None:
                    self._executor = concurrent.futures.ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix=RESULT_WRITER_THREAD_PREFIX
                    )
                await loop.run_in_executor(self._executor, self._write_job, destination, text)
                ok = True
            except asyncio.CancelledError:
                self._record_failure(destination, "Cancelled", "writer cancelled during a write")
                self._fail_queued("writer cancelled during a write")
                raise
            except Exception as exc:  # recorded; the caller decides what it blocks
                self._record_failure(destination, type(exc).__name__, str(exc))
            finally:
                # R-06: the waiting caller is always answered, even on cancel.
                self._queue.task_done()
                if not future.done():
                    future.set_result(ok)

    def _write_job(self, destination: Path, text: str) -> None:
        self.write_threads.append(threading.current_thread().name)
        self._write_text(destination, text)

    @staticmethod
    def _write_text(destination: Path, text: str) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8")


class QuestRefreshVerificationEngine:
    """Only authority that assigns ``verified_active_rate_hz``."""

    def decide(self, result: QuestRefreshResult, *, same_rate: bool, vr_mode: str) -> QuestRefreshResult:
        policy = result.policy
        # Re-evaluation may invalidate previously adequate evidence. Preserve
        # ever_verified for audit, but never leave a stale active conclusion.
        result.verified_active_rate_hz = None
        reasons: list[str] = []
        warnings: list[str] = list(result.warnings)
        target = result.requested_target_rate_hz
        summary = result.callback_interval_summary

        # (operator) a refresh change is verified by the
        # headset's own mode read over USB (ADB) and the headset page's own frame
        # timing (callback cadence). The page's acknowledgement of its own request
        # (request_outcome, request_fulfilled_at, pre-request nominal) is recorded
        # when it arrives but is NOT a gate: on the Quest 2 the USB setting
        # overrides the page's request. Deadlines and every other check unchanged.
        if result.request_outcome not in {
            None, RefreshRequestOutcome.FULFILLED.value, RefreshRequestOutcome.TIMED_OUT.value,
        }:
            warnings.append(f"page_request_{result.request_outcome}_not_a_gate_d118")
        deadline_exceeded = bool(result.threshold_status.get("deadline_exceeded"))
        if target is None or result.observed_nominal_rate_hz is None:
            # The post-request nominal reading is its own page event, sent whether or
            # not the request promise settles; does not relax it.
            result.verification_status = RefreshVerificationStatus.INSUFFICIENT_EVIDENCE.value
            reasons.append("missing_target_or_nominal_evidence")
        else:
            nominal_tolerance = float(policy.thresholds["nominal_tolerance_hz"])
            if abs(float(result.observed_nominal_rate_hz) - float(target)) > nominal_tolerance:
                reasons.append("nominal_rate_mismatch")
            if vr_mode == "emulator":
                if result.synthetic_active_rate_hz is None:
                    reasons.append("missing_synthetic_active_rate")
                elif int(result.synthetic_active_rate_hz) != int(target):
                    reasons.append("synthetic_active_rate_mismatch")
            elif vr_mode == "real":
                if result.adb_active_mode_hz is None:
                    result.verification_status = RefreshVerificationStatus.INCONCLUSIVE.value
                    reasons.append("missing_or_ambiguous_adb_active_mode")
                elif abs(float(result.adb_active_mode_hz) - float(target)) > nominal_tolerance:
                    reasons.append("adb_active_mode_mismatch")

            if summary is None or summary.valid_callback_count is None:
                result.verification_status = RefreshVerificationStatus.INSUFFICIENT_EVIDENCE.value
                reasons.append("missing_callback_evidence")
            else:
                count_key = "same_rate_minimum_valid_intervals" if same_rate else "changed_minimum_valid_intervals"
                duration_key = "same_rate_minimum_evidence_duration_seconds" if same_rate else "changed_minimum_evidence_duration_seconds"
                if summary.valid_callback_count < int(policy.thresholds[count_key]):
                    result.verification_status = RefreshVerificationStatus.INSUFFICIENT_EVIDENCE.value
                    reasons.append("too_few_callback_intervals")
                if (summary.evidence_duration_seconds or 0.0) < float(policy.thresholds[duration_key]):
                    result.verification_status = RefreshVerificationStatus.INSUFFICIENT_EVIDENCE.value
                    reasons.append("callback_evidence_too_short")
                if (summary.valid_callback_fraction or 0.0) < float(policy.thresholds["minimum_valid_fraction"]):
                    reasons.append("callback_valid_fraction_below_threshold")
                window = result.missed_frame_window
                # D-166 (line 93): frame timing within 2 % of the request is judged on the
                # MEAN frame interval, as in the v6 window rule (mean_frame_interval), over
                # the frames the missed-frame count uses (after the confirmation; the whole
                # window on the same-rate path). Without a recorded window (hand-built
                # results only) the whole window's mean is judged. The inferred base cadence
                # (1 / median) stays on the record for information only.
                tolerance = float(policy.thresholds["callback_rate_tolerance_fraction"])
                if window is None:
                    frames_source = "whole_window_no_recorded_missed_frame_window"
                    mean_rate = summary.mean_frame_rate_hz
                    mean_interval_ms = (
                        summary.mean_frame_interval_seconds * 1000.0
                        if summary.mean_frame_interval_seconds is not None else None
                    )
                else:
                    frames_source = window.get("status")
                    mean_rate = _finite_float(window.get("mean_frame_rate_hz"))
                    mean_interval_ms = _finite_float(window.get("mean_frame_interval_ms"))
                deviation = abs(mean_rate - float(target)) / float(target) if mean_rate is not None else None
                result.threshold_status["boundary_frame_timing"] = {
                    "rule": BOUNDARY_FRAME_TIMING_RULE,
                    "rate_basis": MEAN_FRAME_RATE_BASIS,
                    "frames_source": frames_source,
                    "mean_frame_interval_ms": mean_interval_ms,
                    "mean_frame_rate_hz": mean_rate,
                    "mean_rate_deviation_fraction": deviation,
                    "callback_rate_tolerance_fraction": tolerance,
                    "inferred_base_cadence_hz_information_only": summary.inferred_base_cadence_hz,
                }
                if not same_rate and window is not None:
                    # vr M1: the mean needs the minimum counted intervals after the confirmation.
                    result.threshold_status["boundary_frame_timing"].update({
                        "minimum_post_confirmation_intervals": BOUNDARY_MINIMUM_POST_CONFIRMATION_INTERVALS,
                        "counted_interval_count": window.get("counted_interval_count"),
                    })
                    if post_confirmation_intervals_short(window, same_rate=same_rate):
                        reasons.append(TOO_FEW_POST_CONFIRMATION_INTERVALS)
                window_unplaced = window is not None and window.get("status") in {
                    MISSED_FRAME_WINDOW_UNCONFIRMED, MISSED_FRAME_WINDOW_EMPTY,
                }
                if deviation is None:
                    if not window_unplaced:  # an unplaced window is incomplete (below), not off-rate
                        reasons.append("mean_frame_timing_mismatch")
                elif deviation > tolerance:
                    reasons.append("mean_frame_timing_mismatch")
                if not summary.continuity_valid:
                    reasons.append("callback_continuity_invalid")
                gap_information: list[str] = []
                if (summary.long_gap_count or 0) > 0:
                    gap_information.append("callback_long_gap")
                # on a changed-rate window the missed frames are counted only
                # from frames delivered after the headset confirmed the new rate; the
                # allowance is unchanged. A window that is not confirmed, or has no
                # frames after the confirmation, is never adherent (fail closed).
                # Without a recorded missed-frame window (only callers that build a
                # result by hand) the whole window is counted, which is never more
                # lenient than.
                if window is None:
                    missed = summary.missed_frame_count or 0
                else:
                    if window.get("status") == MISSED_FRAME_WINDOW_UNCONFIRMED:
                        reasons.append("missed_frame_window_unconfirmed")
                    elif window.get("status") == MISSED_FRAME_WINDOW_EMPTY:
                        reasons.append("missed_frame_window_empty")
                    missed = int(window.get("missed_frame_count") or 0)
                if missed > int(policy.thresholds["allowed_isolated_missed_frames"]):
                    gap_information.append("repeated_missed_frames")
                elif missed > 0:
                    warnings.append("isolated_missed_frame")
                if gap_information:
                    # D-166: recorded as information at the boundary, never a reason that
                    # invalidates verification or stops the Run (as D-164 in the window).
                    result.threshold_status["boundary_frame_gap_information"] = {
                        "reasons": gap_information,
                        "long_gap_count": int(summary.long_gap_count or 0),
                        "missed_frame_count": int(missed),
                        "allowed_isolated_missed_frames": int(policy.thresholds["allowed_isolated_missed_frames"]),
                        "fails_verification": False,
                    }
                    warnings.extend(f"{reason}_recorded" for reason in gap_information)

            matching_events = [
                event for event in result.frameratechange_events
                if event.get("refresh_revision") in {None, result.refresh_revision}
                and event.get("observed_nominal_rate_hz") is not None
                and abs(float(event["observed_nominal_rate_hz"]) - float(target)) <= nominal_tolerance
            ]
            contradictory = [
                event for event in result.frameratechange_events
                if event.get("observed_nominal_rate_hz") is not None
                and abs(float(event["observed_nominal_rate_hz"]) - float(target)) > nominal_tolerance
            ]
            if contradictory:
                reasons.append("contradictory_frameratechange")
            if not same_rate and not matching_events:
                reasons.append("missing_matching_frameratechange")

            for field_name, required in (
                ("document_visible", True),
                ("immersive_session_active", True),
                ("xr_callbacks_active", True),
                ("scene_visual_state", "WHITE"),
                ("display_active", True),
                ("browser_visible_vr", True),
            ):
                value = getattr(result, field_name)
                if value != required:
                    reasons.append(f"{field_name}_precondition_failed")

        result.invalidation_reasons = list(dict.fromkeys(result.invalidation_reasons + reasons))
        result.warnings = list(dict.fromkeys(warnings))
        hard_invalid = any(
            reason.endswith("_mismatch")
            or reason.startswith("contradictory_")
            or reason in {
                "callback_continuity_invalid",
                "missing_matching_frameratechange", "conflicting_duplicate",
            }
            or reason.endswith("_precondition_failed")
            for reason in result.invalidation_reasons
        )
        incomplete = bool(result.threshold_status.get("evidence_window_incomplete")) or any(
            reason in {
                "missing_callback_evidence", "too_few_callback_intervals",
                "callback_evidence_too_short", "missing_target_or_nominal_evidence",
                "missing_evidence_sequence", "evidence_queue_overflow", "unflushed_final_chunk",
                "missed_frame_window_unconfirmed", "missed_frame_window_empty",
                TOO_FEW_POST_CONFIRMATION_INTERVALS,
            }
            for reason in result.invalidation_reasons
        )
        inconclusive = any(
            reason == "missing_or_ambiguous_adb_active_mode"
            for reason in result.invalidation_reasons
        )
        if (
            deadline_exceeded and result.invalidation_reasons
            and not hard_invalid and not result.threshold_status.get("evidence_window_invalid")
        ):
            # Deadline unchanged: at the deadline, evidence that does not
            # verify the change is a timeout, unless it positively contradicts it
            # (hard invalid, handled below, keeps its reasons); evidence that does is verified.
            result.verification_status = RefreshVerificationStatus.TIMED_OUT.value
            result.invalidation_reasons = list(dict.fromkeys(
                result.invalidation_reasons + ["request_or_evidence_deadline_exceeded"]
            ))
        elif hard_invalid or result.threshold_status.get("evidence_window_invalid"):
            result.verification_status = RefreshVerificationStatus.INVALID.value
        elif incomplete:
            result.verification_status = RefreshVerificationStatus.INSUFFICIENT_EVIDENCE.value
        elif inconclusive:
            result.verification_status = RefreshVerificationStatus.INCONCLUSIVE.value

        if not result.invalidation_reasons and policy.permits_verified_result:
            result.verified_active_rate_hz = float(target) if target is not None else None
            result.verification_status = RefreshVerificationStatus.VERIFIED.value
            result.ever_verified = True
            result.operator_summary = f"{target} Hz — verified — {_operator_scope(policy)}"
        elif not policy.permits_verified_result and result.verification_status not in {
            RefreshVerificationStatus.INVALID.value,
            RefreshVerificationStatus.TIMED_OUT.value,
            RefreshVerificationStatus.INSUFFICIENT_EVIDENCE.value,
        }:
            result.verification_status = RefreshVerificationStatus.INCONCLUSIVE.value
            result.operator_summary = f"Evidence calculated — descriptive only — {_operator_scope(policy)}"
        else:
            if result.verification_status in {RefreshVerificationStatus.UNVERIFIED.value, RefreshVerificationStatus.COLLECTING.value}:
                result.verification_status = RefreshVerificationStatus.INVALID.value
            result.operator_summary = f"{target or '--'} Hz — {result.verification_status} — {_operator_scope(policy)}"
        result.verification_completed_at = utc_now()
        result.threshold_status = {
            **result.threshold_status,
            "policy_name": policy.name,
            "policy_version": policy.version,
            "thresholds": dict(policy.thresholds),
            "all_required_gates_passed": result.verification_status == RefreshVerificationStatus.VERIFIED.value,
        }
        return result


class QuestRefreshCoordinator:
    """Backend authority for refresh identities, evidence, and results."""

    def __init__(
        self,
        *,
        quest_service,
        vr_device,
        ws_manager,
        protocol_manager,
        synthetic_display_adapter=None,
        monotonic_clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        marker_watch_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._monotonic_clock = monotonic_clock
        self._sleep = sleep
        # The closing-marker watcher is a background timer. It never awaits
        # ``sleep``: in the synthetic runtime that is the Run's acquisition
        # clock, and a background await of it generates and records samples
        # concurrently with the protocol (j9 rehearsal regression).
        self._marker_watch_sleep = marker_watch_sleep
        # revisions whose ADB re-read is still running, and those whose
        # browser finalization arrived meanwhile and was deferred until the
        # re-read's verdict read is on the result.
        self._adb_reread_pending: set[int] = set()
        self._finalize_deferred: set[int] = set()
        # vr M1: revisions whose browser finalization arrived with fewer than the minimum
        # counted intervals after the confirmation; decided again on each later frame chunk,
        # or at the limit (``wait_for_result``).
        self._awaiting_post_confirmation: set[int] = set()
        self.quest_service = quest_service
        self.vr_device = vr_device
        self.ws_manager = ws_manager
        self.protocol_manager = protocol_manager
        self.synthetic_display_adapter = synthetic_display_adapter
        self._lock = asyncio.Lock()
        self._refresh_revision = 0
        self._browser_generation = 0
        self._authoritative_browser_by_run: dict[str, str] = {}
        self._results: dict[int, QuestRefreshResult] = {}
        self._callback_timestamps: dict[int, list[float]] = {}
        self._retained_last_callback_timestamp: dict[int, float] = {}
        self._futures: dict[int, asyncio.Future] = {}
        self._failed_epochs_by_run: dict[str, dict[str, int]] = {}
        self._engine = QuestRefreshVerificationEngine()
        self._analyzer = QuestCallbackCadenceAnalyzer()
        self._adherence = QuestRetainedAdherenceMonitor()
        # R-05: retained-window coverage, timed on the coordinator's own clock
        # at evidence arrival. Keyed by refresh revision.
        self._retained_window_started_mono: dict[int, float] = {}
        self._retained_arrivals: dict[int, dict[str, list[float]]] = {}
        # v6 clock mapping, per browser session: the lowest server-arrival minus page
        # timestamp (ms) over page-clock messages, and the lowest page-minus-frame
        # clock offset the page reports on its callback chunks (A-Frame scene clock).
        self._session_page_offset_ms: dict[str, float] = {}
        self._session_frame_offset_ms: dict[str, float] = {}
        # R-05: late evidence for a finalized window is judged only until the
        # page's closing marker, the next refresh request, the Run ending, or
        # the policy's finalization_timeout_seconds after finalization --
        # whichever comes first. Keyed by refresh revision (monotonic deadline).
        self._late_judgement_deadline: dict[int, float] = {}
        # Per accepted late event, whether it arrived while judgement was open.
        self._late_flags: dict[tuple[str, int], bool] = {}
        #: Receipt time of each accepted event, used to advance the session's clock offsets
        #: when the event is APPLIED (in sequence order), never when it is received: evidence
        #: received after a close marker must not move the mapping that marker is judged with.
        self._page_clock_arrivals: dict[tuple[str, int], float] = {}
        # R-05: each result is bound to the Run (id, directory) it belongs to
        # it is written only while that Run is the active Run.
        self._result_run: dict[int, tuple[str, Optional[Path]]] = {}
        # Results of earlier Runs, moved out at the next Run's first request so
        # their late evidence is refused instead of entering the new Run.
        self._retired_results: dict[int, QuestRefreshResult] = {}
        # the latest labelled revision per Run (a late relabel of an older
        # epoch does not recompute escalation over a later epoch's counts).
        self._latest_labelled_by_run: dict[str, int] = {}
        # one watcher per labelled window, flagging a missing closing marker.
        self._marker_watch_tasks: set[asyncio.Task] = set()
        # R-06: every result write goes through one ordered, tracked writer.
        _bound = float(self._policy_for_current_mode().thresholds["finalization_timeout_seconds"])
        self._result_writer = QuestRefreshResultWriter(write_timeout_s=_bound, close_timeout_s=_bound)
        self._result_writer.on_failure = self._on_result_write_failure
        self._persist_tasks: set[asyncio.Task] = set()
        self._store = QuestRefreshEvidenceStore(
            policy=self._policy_for_current_mode(),
            path_provider=self._evidence_path,
            on_event=self._apply_event,
        )
        self._store.on_apply_failure = self._on_apply_failure

    def _policy_for_current_mode(self, requested: Optional[str] = None) -> QuestRefreshPolicy:
        mode = self.vr_device.state.selected_mode.value
        if requested:
            policy = policy_profile(requested)
        elif mode == "emulator":
            policy = policy_profile("synthetic_test_strict")
        else:
            policy = policy_profile("descriptive_only")
        if mode == "real" and policy.name == "synthetic_test_strict":
            raise ValueError("synthetic_test_strict cannot issue Real-mode conclusions")
        return policy

    def register_browser(self, *, run_id: Optional[str]) -> dict[str, Any]:
        self._browser_generation += 1
        browser_session_id = str(uuid.uuid4())
        if run_id and run_id not in self._authoritative_browser_by_run:
            self._authoritative_browser_by_run[str(run_id)] = browser_session_id
        return {
            "browser_session_id": browser_session_id,
            "connection_generation": self._browser_generation,
            "authoritative_for_run": bool(run_id and self._authoritative_browser_by_run.get(str(run_id)) == browser_session_id),
        }

    async def browser_disconnected(
        self,
        *,
        browser_session_id: Optional[str],
        run_id: Optional[str],
    ) -> None:
        """Release browser ownership and invalidate an active retained epoch."""

        if not browser_session_id:
            return
        run_key = str(run_id) if run_id else None
        if run_key and self._authoritative_browser_by_run.get(run_key) == browser_session_id:
            self._authoritative_browser_by_run.pop(run_key, None)
        result = self.current()
        if result is None or result.browser_session_id != browser_session_id:
            return
        if result.retained_adherence_status == "active":
            self._adherence.observe(result, {
                "browser_session_id": f"disconnected:{browser_session_id}",
                "refresh_revision": result.refresh_revision,
                "condition_id": result.condition_id,
                "callback_stopped": True,
                "backend_received_timestamp": utc_now(),
            })
            result.invalidation_reasons = list(dict.fromkeys(
                result.invalidation_reasons + ["browser_disconnected_during_retained"]
            ))
            await self._persist_result(
                result,
                on_failure=lambda failed: self._adherence.mark_incomplete(
                    failed, "retained_result_persistence_failure"
                ),
            )
            await self.ws_manager.broadcast(json.dumps({
                "type": "quest_refresh_adherence.v1", **result.to_dict()
            }))
        elif result.verification_status in {
            RefreshVerificationStatus.REQUESTING.value,
            RefreshVerificationStatus.COLLECTING.value,
        }:
            result.threshold_status["evidence_window_invalid"] = True
            result.invalidation_reasons.append("browser_disconnected_before_verification")

    async def begin_request(
        self,
        *,
        run_id: Optional[str],
        condition_id: Optional[str],
        sequence_index: Optional[int],
        requested_target_rate_hz: int,
        same_rate: bool,
        policy_name: Optional[str] = None,
        evidence_same_rate: bool = False,
        same_rate_basis: Optional[str] = None,
    ) -> QuestRefreshResult:
        policy = self._policy_for_current_mode(policy_name)
        async with self._lock:
            # the next request does NOT end late judgement of the window
            # just labelled (the page's closing batch arrives after it). Late
            # judgement is keyed per revision and ends at that window's marker,
            # its bound, or its Run ending. R-05: other Runs' results retire.
            if run_id is not None:
                self._retire_other_runs(str(run_id))
            self._refresh_revision += 1
            revision = self._refresh_revision
            request_id = str(uuid.uuid4())
            browser_session_id = self._authoritative_browser_by_run.get(str(run_id)) if run_id else None
            quest = self.quest_service.emulator_status()
            result = QuestRefreshResult(
                policy=policy,
                run_id=run_id,
                condition_id=condition_id,
                sequence_index=sequence_index,
                selection_revision=int(self.vr_device.state.selection_revision),
                refresh_revision=revision,
                request_id=request_id,
                browser_session_id=browser_session_id,
                requested_target_rate_hz=int(requested_target_rate_hz),
                synthetic_active_rate_hz=(
                    int(quest.get("synthetic_active_rate_hz"))
                    if self.vr_device.state.selected_mode.value == "emulator" and quest.get("synthetic_active_rate_hz") is not None
                    else None
                ),
                request_started_at=utc_now(),
                verification_status=RefreshVerificationStatus.REQUESTING.value,
                operator_summary=f"Requested {requested_target_rate_hz} Hz — requesting — {_operator_scope(policy)}",
            )
            result.threshold_status["same_rate"] = bool(same_rate)
            # the boundary keeps its changed-rate request and deadlines, but the
            # evidence is judged with the same-rate thresholds and needs no
            # frameratechange event when the headset already showed the rate.
            result.threshold_status["evidence_same_rate"] = bool(evidence_same_rate)
            if same_rate_basis is not None:
                result.threshold_status["same_rate_basis"] = str(same_rate_basis)
            self._results[revision] = result
            self._bind_run(result)
            self._callback_timestamps[revision] = []
            self._futures[revision] = asyncio.get_running_loop().create_future()
            self._store.policy = policy

        message = {
            "type": "quest_refresh_request.v1",
            "schema_version": "quest_refresh_request.v1",
            "run_id": run_id,
            "condition_id": condition_id,
            "sequence_index": sequence_index,
            "selection_revision": result.selection_revision,
            "refresh_revision": revision,
            "request_id": request_id,
            "browser_session_id": browser_session_id,
            "requested_target_rate_hz": int(requested_target_rate_hz),
            "same_rate": bool(same_rate),
            "policy_name": policy.name,
            "policy_version": policy.version,
        }
        if run_id:
            await self.ws_manager.send_session(str(run_id), json.dumps(message), role="vr")
        await self._broadcast_state(result)
        return result

    async def ingest_browser_evidence(self, event: dict[str, Any], *, registered_browser_session_id: Optional[str]) -> EvidenceIngestionResult:
        revision = event.get("refresh_revision")
        try:
            result = self._results[int(revision)]
        except (KeyError, TypeError, ValueError):
            return self._store._reject(event, "unknown_refresh_revision", invalid=True)
        if registered_browser_session_id != result.browser_session_id:
            result.threshold_status["evidence_window_invalid"] = True
            result.invalidation_reasons.append("stale_or_non_authoritative_browser_session")
            return self._store._reject(event, "stale_or_non_authoritative_browser_session", invalid=True)
        identity_checks = {
            "run_id": result.run_id,
            "condition_id": result.condition_id,
            "selection_revision": result.selection_revision,
            "request_id": result.request_id,
        }
        for key, expected in identity_checks.items():
            if event.get(key) != expected:
                result.threshold_status["evidence_window_invalid"] = True
                result.invalidation_reasons.append(f"identity_mismatch:{key}")
                return self._store._reject(event, f"identity_mismatch:{key}", invalid=True)
        # pm297 F2: an in-window failure keeps the window open until it is labelled.
        retained_open = self._adherence.window_open(result)
        retained_observable = self._adherence.window_observable(result)
        finalized = self._adherence.window_finalized(result)
        arrival = self.monotonic_now()
        late_allowed = self._late_judgement_open(result, arrival) if finalized else True
        ingestion = await self._store.submit(event)
        if ingestion.accepted and not ingestion.duplicate:
            clock_key = self._evidence_key(event)
            if clock_key is None:
                self._note_page_clock(event, arrival)
            else:
                self._page_clock_arrivals[clock_key] = arrival
            late_heartbeat = (
                finalized and late_allowed and str(event.get("evidence_type") or "") == "retained_passive"
            )
            if retained_open or late_heartbeat:
                # definition A: a heartbeat sent before the page learned of the close
                # and received before the close marker still covers the window's end.
                self._record_retained_arrival(result.refresh_revision, event, arrival)
            if finalized:
                key = self._evidence_key(event)
                if key is not None:
                    self._late_flags[key] = late_allowed
            if str(event.get("evidence_type") or "") == "retained_window_closed":
                # The page's closing flush precedes this marker; judgement ends here
                # (saved on the record when the worker applies it,).
                self._late_judgement_deadline.pop(int(result.refresh_revision), None)
        if ingestion.incomplete and retained_observable:
            # R-05: queue loss or a sequence gap inside (or after) the retained
            # window means the window's evidence is not continuous.
            if self._adherence.mark_incomplete(
                result, f"retained_evidence_loss:{ingestion.reason or 'missing_evidence_sequence'}",
                late_relabel_allowed=late_allowed,
            ):
                await self._after_late_relabel(result, status_before="adherent")
        if ingestion.incomplete:
            result.threshold_status["evidence_window_incomplete"] = True
            result.invalidation_reasons.append(ingestion.reason or "missing_evidence_sequence")
        if ingestion.reason == "conflicting_duplicate":
            result.threshold_status["evidence_window_invalid"] = True
            result.invalidation_reasons.append("conflicting_duplicate")
        return ingestion

    #: page messages stamped with ``performance.now()`` (``static/vr_refresh.js``);
    #: callback chunks carry the scene clock and are not used for the offset.
    _PAGE_CLOCK_EVIDENCE_TYPES = frozenset({
        "retained_passive", "retained_window_closed", "lifecycle", "finalize_window", "request_result",
    })

    def _note_page_clock(self, event: dict[str, Any], arrival: float) -> None:
        session = str(event.get("browser_session_id") or "")
        evidence_type = str(event.get("evidence_type") or "")
        page_ms = _finite_float(event.get("browser_monotonic_timestamp"))
        if session and evidence_type in self._PAGE_CLOCK_EVIDENCE_TYPES and page_ms is not None:
            value = arrival * 1000.0 - page_ms
            current = self._session_page_offset_ms.get(session)
            self._session_page_offset_ms[session] = value if current is None else min(current, value)
        frame_offset = _finite_float(event.get("frame_clock_offset_ms"))
        if session and evidence_type == "callback_chunk" and frame_offset is not None:
            current = self._session_frame_offset_ms.get(session)
            self._session_frame_offset_ms[session] = frame_offset if current is None else min(current, frame_offset)

    @staticmethod
    def _evidence_key(event: dict[str, Any]) -> Optional[tuple[str, int]]:
        try:
            return (str(event.get("browser_session_id") or ""), int(event["evidence_sequence"]))
        except (KeyError, TypeError, ValueError):
            return None

    async def _apply_event(self, event: dict[str, Any]) -> None:
        key = self._evidence_key(event)
        late_allowed = self._late_flags.get(key, True) if key is not None else True
        arrival = self._page_clock_arrivals.pop(key, None) if key is not None else None
        if arrival is not None:
            self._note_page_clock(event, arrival)
        await self._apply_event_body(event, late_allowed)
        if key is not None:
            # Popped only on success; on an exception _on_apply_failure pops it.
            self._late_flags.pop(key, None)

    async def _apply_event_body(self, event: dict[str, Any], late_allowed: bool) -> None:
        result = self._results.get(int(event.get("refresh_revision") or -1))
        if result is None:
            return
        evidence_type = str(event.get("evidence_type") or "")
        result.evidence_provenance.append({
            "evidence_type": evidence_type,
            "evidence_sequence": event.get("evidence_sequence"),
            "evidence_provenance": event.get("evidence_provenance"),
            "backend_received_timestamp": event.get("backend_received_timestamp"),
        })
        status_before = result.retained_adherence_status
        if evidence_type == "retained_window_closed" and self._adherence.window_finalized(result):
            result.threshold_status["retained_window_closed_marker_received"] = True
            result.threshold_status["retained_window_closed_marker_received_at"] = event.get("backend_received_timestamp")
            result.threshold_status["retained_window_closed_page_ms"] = event.get("browser_monotonic_timestamp")
            self._judge_retained_window_on_close(
                result, close_page_ms=event.get("browser_monotonic_timestamp"), late_allowed=late_allowed,
            )
            await self._persist_result(result)
        if event.get("evidence_persistence_failed"):
            result.threshold_status["evidence_window_invalid"] = True
            result.invalidation_reasons.append("evidence_persistence_failure")
            if self._adherence.window_observable(result):
                self._adherence.mark_incomplete(
                    result, "retained_evidence_persistence_failure", late_relabel_allowed=late_allowed,
                )
        if evidence_type == "request_result":
            if event.get("request_result_arrived_late"):
                # recorded when it arrives, in separate fields; the first
                # recorded outcome is never overwritten and the verdict never changes.
                result.request_outcome_late = event.get("request_outcome")
                result.request_fulfilled_at_late = event.get("request_fulfilled_at")
                result.request_result_arrived_late = True
            else:
                result.request_outcome = event.get("request_outcome")
                result.request_fulfilled_at = event.get("request_fulfilled_at")
                result.pre_request_nominal_rate_hz = event.get("pre_request_nominal_rate_hz")
                result.pre_request_nominal_observed_at = event.get("pre_request_nominal_observed_at")
                if result.verification_completed_at is None:
                    result.verification_status = RefreshVerificationStatus.COLLECTING.value
        elif evidence_type == "nominal_observation":
            result.observed_nominal_rate_hz = event.get("observed_nominal_rate_hz")
            result.nominal_rate_observed_at = event.get("nominal_rate_observed_at") or event.get("backend_received_timestamp")
        elif evidence_type == "frameratechange":
            result.frameratechange_events.append(dict(event))
            if self._adherence.window_observable(result):
                retained_event = {
                    **event,
                    "frameratechange_observed_nominal_rate_hz": event.get(
                        "observed_nominal_rate_hz"
                    ),
                }
                self._adherence.observe(result, retained_event, late_relabel_allowed=late_allowed)
                await self.ws_manager.broadcast(json.dumps({
                    "type": "quest_refresh_adherence.v1", **result.to_dict()
                }))
        elif evidence_type == "callback_chunk":
            callback_values = event.get("callback_timestamps_ms") or []
            self._callback_timestamps.setdefault(result.refresh_revision, []).extend(callback_values)
            previous = self._retained_last_callback_timestamp.get(result.refresh_revision)
            finite_values = [
                float(value) for value in callback_values
                if isinstance(value, (int, float)) and math.isfinite(float(value))
            ]
            if finite_values:
                # pm297 F1: kept current for every chunk of the revision, also while
                # the window is not observable (after an in-window failure), so a
                # later chunk is never joined to a stale frame (a false long gap).
                self._retained_last_callback_timestamp[result.refresh_revision] = finite_values[-1]
            if self._adherence.window_observable(result):
                retained_values = list(callback_values)
                if previous is not None:
                    retained_values.insert(0, previous)
                retained_summary = self._analyzer.analyze(
                    retained_values,
                    requested_rate_hz=float(result.verified_active_rate_hz or result.requested_target_rate_hz),
                    policy=result.policy,
                )
                retained_event = {
                    **event,
                    "long_gap_count": retained_summary.long_gap_count or 0,
                    "repeated_missed_frames": (
                        (retained_summary.missed_frame_count or 0)
                        > int(result.policy.thresholds["allowed_isolated_missed_frames"])
                    ),
                }
                self._adherence.observe(result, retained_event, late_relabel_allowed=late_allowed)
        elif evidence_type in {"lifecycle", "finalize_window", "retained_passive"}:
            for field_name in (
                "document_visible", "immersive_session_active", "xr_callbacks_active", "scene_visual_state"
            ):
                if field_name in event:
                    setattr(result, field_name, event.get(field_name))
            if event.get("browser_evidence_window_incomplete"):
                if result.verification_completed_at is not None:
                    # evidence after the verdict is a diagnostic, not a reason.
                    result.post_decision_diagnostics.append("browser_evidence_queue_overflow")
                else:
                    result.threshold_status["evidence_window_incomplete"] = True
                    result.invalidation_reasons.append("browser_evidence_queue_overflow")
            if event.get("browser_evidence_loss_diagnostics"):
                result.evidence_provenance.append({
                    "evidence_type": "browser_evidence_loss_diagnostics",
                    "diagnostics": list(event.get("browser_evidence_loss_diagnostics") or []),
                    "backend_received_timestamp": event.get("backend_received_timestamp"),
                })
            if evidence_type == "retained_passive":
                self._adherence.observe(result, event, late_relabel_allowed=late_allowed)
                await self.ws_manager.broadcast(json.dumps({"type": "quest_refresh_adherence.v1", **result.to_dict()}))
        if status_before != result.retained_adherence_status and self._adherence.window_finalized(result):
            # R-05: a late failure or loss relabelled an already-finalized window.
            await self._after_late_relabel(result, status_before=status_before)
        if event.get("finalize_window") or (
            evidence_type == "callback_chunk" and result.refresh_revision in self._awaiting_post_confirmation
        ):
            await self.finalize_verification(result.refresh_revision, from_evidence=True)

    async def _on_apply_failure(self, event: dict[str, Any], _exc: BaseException) -> None:
        key = self._evidence_key(event)
        late_allowed = self._late_flags.pop(key, True) if key is not None else True
        if key is not None:
            self._page_clock_arrivals.pop(key, None)
        result = self._results.get(int(event.get("refresh_revision") or -1))
        if result is None:
            return
        status_before = result.retained_adherence_status
        result.threshold_status["evidence_window_invalid"] = True
        if "evidence_apply_failure" not in result.invalidation_reasons:
            result.invalidation_reasons.append("evidence_apply_failure")
        if self._adherence.window_observable(result):
            # R-05: a late downgrade goes through the same save-and-announce path.
            if self._adherence.mark_incomplete(
                result, "retained_evidence_apply_failure", late_relabel_allowed=late_allowed,
            ):
                await self._after_late_relabel(result, status_before=status_before)

    def _late_judgement_open(self, result: QuestRefreshResult, at: float) -> bool:
        """R-05: may late evidence arriving at ``at`` still relabel this window?"""

        deadline = self._late_judgement_deadline.get(int(result.refresh_revision))
        if deadline is None or at > deadline:
            return False
        state, _run_dir = self._persist_target(result)
        return state != "refused"

    def _retire_other_runs(self, run_id: str) -> None:
        for revision, result in list(self._results.items()):
            owner = self._result_run.get(revision, (None, None))[0]
            if owner is None and result.run_id is not None:
                owner = str(result.run_id)
            if owner is not None and owner != run_id:
                self._retired_results[revision] = self._results.pop(revision)
                self._late_judgement_deadline.pop(revision, None)

    def _escalate(self, result: QuestRefreshResult, counters: dict[str, int], *, failed: bool) -> None:
        thresholds = result.policy.thresholds
        escalation_enabled = bool(thresholds.get("escalation_enabled", False))
        result.threshold_status["abort_run_requested"] = bool(
            escalation_enabled
            and failed
            and (
                bool(thresholds.get("abort_on_first_failure"))
                or counters["consecutive_failed_epochs"] >= int(thresholds["maximum_consecutive_failed_epochs"])
                or counters["total_failed_epochs"] >= int(thresholds["maximum_total_failed_epochs"])
            )
        )
        result.threshold_status["failed_epoch_counts"] = dict(counters)

    def _count_relabelled_failure(self, result: QuestRefreshResult) -> None:
        """An ``adherent`` epoch relabelled failed/incomplete after its label was set.

        Late judgement ends before the next request (R-05), so this epoch is
        still the Run's latest: the counts and the abort request are recomputed
        as if it had failed at finalization. The conductor already read the
        abort flag at finalization; the recomputed flag is on the record and
        the Run's counters, so it takes effect from the next epoch's decision.
        """

        if result.threshold_status.get("late_relabel_counted"):
            return
        run_key = str(result.run_id or "unscoped")
        counters = self._failed_epochs_by_run.setdefault(
            run_key, {"total_failed_epochs": 0, "consecutive_failed_epochs": 0},
        )
        latest = self._latest_labelled_by_run.get(run_key)
        if latest is not None and latest != int(result.refresh_revision):
            # a later epoch is already labelled; its consecutive count and
            # abort decision stand. Only the Run's failed total moves.
            counters["total_failed_epochs"] += 1
            result.threshold_status["late_relabel_counted"] = True
            result.threshold_status["late_escalation_skipped_later_epoch_labelled"] = True
            return
        before = int(result.threshold_status.get(
            "consecutive_failed_epochs_before_epoch", counters["consecutive_failed_epochs"]
        ))
        counters["total_failed_epochs"] += 1
        counters["consecutive_failed_epochs"] = before + 1
        result.threshold_status["late_relabel_counted"] = True
        self._escalate(result, counters, failed=True)
        result.threshold_status["late_escalation_recomputed"] = True

    def _record_retained_arrival(self, revision: int, event: dict[str, Any], arrival: float) -> None:
        evidence_type = str(event.get("evidence_type") or "")
        record = self._retained_arrivals.setdefault(int(revision), {})
        try:
            # the window's first and last page message (diagnostic; loss itself is
            # judged by the evidence store for the whole session).
            record.setdefault("evidence_sequences", []).append(int(event["evidence_sequence"]))
        except (KeyError, TypeError, ValueError):
            pass
        if evidence_type == "retained_passive":
            record.setdefault("retained_passive_page", []).append({
                "arrival": arrival,
                "page_ms": _finite_float(event.get("browser_monotonic_timestamp")),
                "evidence_sequence": event.get("evidence_sequence"),
                # v6 start-edge guard: the page's own receipt of the open message
                "open_received_page_ms": _finite_float(event.get("retained_open_received_page_ms")),
            })
        if evidence_type == "callback_chunk":
            values = event.get("callback_timestamps_ms") or []
            if not any(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in values):
                return
        elif evidence_type != "retained_passive":
            return
        record.setdefault(evidence_type, []).append(arrival)

    def _retained_window_edge_gaps(
        self, *, started: float, passive: list[dict[str, Any]], close_page_ms: Optional[float],
    ) -> dict[str, Any]:
        """The window edges, definition A (PM pm341, Q2), on the page clock.

        The window runs from the first heartbeat to the page's close marker
        (``retained_window_closed``). Start-edge guard: the first heartbeat must
        follow the page's own receipt of the open message
        (``retained_open_received_page_ms``) by no more than the freshness limit. The
        server-clock delay from the open decision to the first heartbeat's arrival is
        kept for information only. ``passive`` is non-empty, in page order;
        ``close_page_ms`` is ``None`` until the close marker has arrived. This is the
        one place the edge definition lives.
        """

        first = passive[0]
        last = passive[-1]
        receipt = next((
            item.get("open_received_page_ms") for item in passive
            if item.get("open_received_page_ms") is not None
        ), None)
        guard = (
            (float(first["page_ms"]) - float(receipt)) / 1000.0
            if receipt is not None and first.get("page_ms") is not None else None
        )
        end_gap = (
            (float(close_page_ms) - float(last["page_ms"])) / 1000.0
            if close_page_ms is not None and last.get("page_ms") is not None else None
        )
        return {
            "edge_definition": "A_first_heartbeat_to_page_close_marker",
            "edge_clock": "page_clock",
            "open_received_page_ms": receipt,
            "start_guard_gap_seconds": guard,
            "end_edge_gap_seconds": end_gap,
            "start_server_delay_seconds": float(first["arrival"]) - started,
        }

    def _page_heartbeat_coverage(
        self, result: QuestRefreshResult, *, close_page_ms: Optional[float],
    ) -> tuple[list[str], dict[str, Any]]:
        """Heartbeat coverage on the page clock (D-161, definition A); reasons and figures."""

        revision = int(result.refresh_revision)
        reasons: list[str] = []
        freshness = float(result.policy.thresholds["evidence_freshness_seconds"])
        started = self._retained_window_started_mono.get(revision)
        page_records = sorted(
            self._retained_arrivals.get(revision, {}).get("retained_passive_page", []),
            key=lambda item: (item.get("evidence_sequence") is None, item.get("evidence_sequence") or 0),
        )
        figures: dict[str, Any] = {"maximum_interior_gap_seconds": None, "page_timestamp_missing_count": 0}
        if not page_records:
            return reasons, figures
        page_values = [item.get("page_ms") for item in page_records]
        missing = sum(1 for value in page_values if value is None)
        figures["page_timestamp_missing_count"] = missing
        if missing:
            reasons.append("retained_window_page_timestamp_missing")
            return reasons, figures
        interior = [(b - a) / 1000.0 for a, b in zip(page_values, page_values[1:])]
        if any(gap < 0 for gap in interior):
            reasons.append("retained_window_page_timestamp_not_monotonic")
            return reasons, figures
        figures["maximum_interior_gap_seconds"] = max(interior) if interior else 0.0
        if started is None:
            return reasons, figures
        edges = self._retained_window_edge_gaps(started=started, passive=page_records, close_page_ms=close_page_ms)
        figures.update(edges)
        if edges["open_received_page_ms"] is None:
            reasons.append("retained_window_open_receipt_missing")
        elif edges["start_guard_gap_seconds"] is not None and (
            edges["start_guard_gap_seconds"] < 0 or edges["start_guard_gap_seconds"] > freshness
        ):
            reasons.append("retained_window_first_heartbeat_late")
        judged = [figures["maximum_interior_gap_seconds"]]
        if edges["end_edge_gap_seconds"] is not None:
            judged.append(edges["end_edge_gap_seconds"])
        figures["maximum_passive_gap_seconds"] = max(judged)
        if max(judged) > freshness or (edges["end_edge_gap_seconds"] or 0.0) < 0:
            reasons.append("retained_window_coverage_gap")
        return reasons, figures

    def _retained_coverage(self, result: QuestRefreshResult, *, ended: float, drained: bool, mode: str) -> dict[str, Any]:
        """R-05 / D-161 / v6: retained-window coverage, provisional at finalization.

        Judged now: the window needs browser ``retained_passive`` heartbeats and at
        least one callback chunk; a drain timeout is a coverage failure; heartbeat
        gaps are timed on the page's own clock (``browser_monotonic_timestamp``);
        the start-edge guard of definition A (:meth:`_retained_window_edge_gaps`).
        Heartbeat loss (a missing ``evidence_sequence`` from the session) is found
        by the evidence store and marks the window incomplete as it arrives
        (``retained_evidence_loss:*``), so it is not judged a second time here.
        Judged when the page's close marker arrives (:meth:`_judge_retained_window_on_close`):
        the end edge and the frame-timing rule. The server-arrival gap is kept as a
        diagnostic, not judged.

        Missing coverage makes the window ``incomplete``, never ``adherent``. The
        deterministic emulator path (no headset, ``synthetic_test`` evidence) is
        covered by synthetic state.
        """

        revision = int(result.refresh_revision)
        reasons: list[str] = []
        if not drained:
            reasons.append("retained_evidence_drain_timeout")
        freshness = float(result.policy.thresholds["evidence_freshness_seconds"])
        started = self._retained_window_started_mono.get(revision)
        arrivals = self._retained_arrivals.get(revision, {})
        passive = sorted(arrivals.get("retained_passive", []))
        chunks = sorted(arrivals.get("callback_chunk", []))
        sequences = sorted(set(arrivals.get("evidence_sequences", [])))
        synthetic = mode == "emulator" and any(
            item.get("evidence_type") == "deterministic_synthetic_refresh_bundle"
            for item in result.evidence_provenance
        )
        figures: dict[str, Any] = {}
        maximum_server_gap: Optional[float] = None
        if synthetic:
            source = "synthetic_emulator_state"
        else:
            source = "browser_retained_evidence"
            if started is None:
                reasons.append("retained_window_start_unrecorded")
            if not passive:
                reasons.append("retained_window_passive_evidence_missing")
            if not chunks:
                reasons.append("retained_window_callback_evidence_missing")
            if len(passive) > 1:
                maximum_server_gap = max(b - a for a, b in zip(passive, passive[1:]))
            page_reasons, figures = self._page_heartbeat_coverage(result, close_page_ms=None)
            reasons.extend(page_reasons)
        result.threshold_status["retained_coverage"] = {
            "source": source,
            "coverage_rule": RETAINED_COVERAGE_RULE,
            "drained": bool(drained),
            "retained_passive_count": len(passive),
            "callback_chunk_count": len(chunks),
            "maximum_passive_gap_seconds": figures.get("maximum_passive_gap_seconds"),
            "interior_gap_clock": "browser_monotonic_timestamp",
            "maximum_interior_gap_seconds": figures.get("maximum_interior_gap_seconds"),
            "edge_definition": figures.get("edge_definition"),
            "edge_clock": figures.get("edge_clock"),
            "open_received_page_ms": figures.get("open_received_page_ms"),
            "start_guard_gap_seconds": figures.get("start_guard_gap_seconds"),
            "end_edge_gap_seconds": None,
            "start_server_delay_seconds": figures.get("start_server_delay_seconds"),
            "maximum_server_arrival_gap_seconds": maximum_server_gap,
            "page_timestamp_missing_count": figures.get("page_timestamp_missing_count", 0),
            "evidence_sequence_first": sequences[0] if sequences else None,
            "evidence_sequence_last": sequences[-1] if sequences else None,
            "evidence_freshness_seconds": freshness,
            "window_seconds": (ended - started) if started is not None else None,
            "judged_at_close_marker": False,
            "reasons": list(reasons),
        }
        return {"reasons": reasons}

    def _retained_frame_timing(self, result: QuestRefreshResult, *, close_page_ms: float) -> dict[str, Any]:
        """v6 (D-164, PM pm341): frame timing over the retained window.

        The window's frames are those between the server's open decision, mapped to
        the page clock, and the page's close marker. Clocks: the server-to-page offset
        is the lowest ``arrival - browser_monotonic_timestamp`` over the session's
        page-clock messages; frame timestamps run on the A-Frame scene clock, behind
        the page clock by ``frame_clock_offset_ms`` (lowest per-chunk value the page
        reports; ``static/vr_aframe.js``). Minimum evidence: at least two frames, and
        no gap over ``callback_stoppage_seconds`` from the mapped open to the first
        frame, between frames, or from the last frame to the close marker; otherwise
        the evidence is incomplete. Verified rate: the mean frame interval
        ((t_last - t_first) / (N - 1)) within ``callback_rate_tolerance_fraction`` of
        1 / requested rate; otherwise off-rate.
        """

        thresholds = result.policy.thresholds
        session = str(result.browser_session_id or "")
        offset = self._session_page_offset_ms.get(session)
        frame_offset = self._session_frame_offset_ms.get(session)
        started = self._retained_window_started_mono.get(int(result.refresh_revision))
        requested = float(result.requested_target_rate_hz)
        record: dict[str, Any] = {
            "rule": RETAINED_WINDOW_VERIFICATION_RULE,
            "requested_target_rate_hz": requested,
            "server_to_page_offset_ms": offset,
            "page_minus_frame_clock_ms": frame_offset,
            "close_page_ms": close_page_ms,
            "incomplete_reasons": [],
            "off_rate_reasons": [],
        }
        if offset is None or frame_offset is None or started is None:
            record["incomplete_reasons"].append("retained_frame_clock_mapping_unavailable")
            return record
        open_page_ms = started * 1000.0 - offset
        receipt = next((
            item.get("open_received_page_ms")
            for item in self._retained_arrivals.get(int(result.refresh_revision), {}).get("retained_passive_page", [])
            if item.get("open_received_page_ms") is not None
        ), None)
        record.update({"open_page_ms": open_page_ms, "open_received_page_ms": receipt})
        if receipt is None or open_page_ms > receipt:
            # vr review F2: the page cannot receive the open message before the server
            # decided it; a mapped open after the page's receipt means the session's
            # offset no longer holds (for example a stale minimum), so the frame record
            # cannot be placed in the window.
            record["incomplete_reasons"].append("retained_frame_clock_mapping_unsound")
            return record
        open_frame_ms = open_page_ms - frame_offset
        close_frame_ms = float(close_page_ms) - frame_offset
        finite_frames = (
            _finite_float(value) for value in self._callback_timestamps.get(int(result.refresh_revision), [])
        )
        frames = sorted(
            value for value in finite_frames
            if value is not None and open_frame_ms <= value <= close_frame_ms
        )
        record.update({
            "open_frame_clock_ms": open_frame_ms,
            "close_frame_clock_ms": close_frame_ms,
            "frame_count": len(frames),
        })
        if len(frames) < 2:
            record["incomplete_reasons"].append("retained_frame_evidence_insufficient")
            return record
        points = [open_frame_ms, *frames, close_frame_ms]
        maximum_gap = max(b - a for a, b in zip(points, points[1:])) / 1000.0
        mean_interval, rate = mean_frame_interval(frames)
        deviation = abs(rate - requested) / requested if rate is not None else None
        record.update({
            "first_frame_clock_ms": frames[0],
            "last_frame_clock_ms": frames[-1],
            "maximum_frame_gap_seconds": maximum_gap,
            "callback_stoppage_seconds": float(thresholds["callback_stoppage_seconds"]),
            "mean_frame_interval_ms": mean_interval,
            # methodology N1: the rate is 1 / the mean interval, not a count of frames per second
            "rate_basis": MEAN_FRAME_RATE_BASIS,
            "mean_frame_rate_hz": rate,
            "mean_rate_deviation_fraction": deviation,
            "callback_rate_tolerance_fraction": float(thresholds["callback_rate_tolerance_fraction"]),
        })
        if maximum_gap > float(thresholds["callback_stoppage_seconds"]):
            record["incomplete_reasons"].append("retained_frame_evidence_gap")
        elif deviation is None or deviation > float(thresholds["callback_rate_tolerance_fraction"]):
            record["off_rate_reasons"].append("retained_frame_timing_off_rate")
        return record

    def _judge_retained_window_on_close(
        self, result: QuestRefreshResult, *, close_page_ms: Any, late_allowed: bool,
    ) -> None:
        """v6: the end edge (definition A) and frame timing, judged at the close marker."""

        coverage = result.threshold_status.get("retained_coverage") or {}
        if coverage.get("source") != "browser_retained_evidence":
            return
        close_page_ms = _finite_float(close_page_ms)
        incomplete: list[str] = []
        off_rate: list[str] = []
        if not late_allowed:
            # vr review F5: a close marker that arrives after judgement closed (late, or
            # the Run's record refused) cannot be judged, so the window's end and frame
            # timing are unproven: incomplete, never left adherent.
            result.threshold_status["retained_window_closed_marker_after_judgement_closed"] = True
            # (the caller's relabel path counts, saves and announces the change)
            self._adherence.mark_incomplete(result, "retained_window_closed_marker_late")
            return
        if close_page_ms is None:
            incomplete.append("retained_window_close_marker_timestamp_missing")
            verification: dict[str, Any] = {"rule": RETAINED_WINDOW_VERIFICATION_RULE}
        else:
            page_reasons, figures = self._page_heartbeat_coverage(result, close_page_ms=close_page_ms)
            incomplete.extend(page_reasons)
            coverage.update({
                "end_edge_gap_seconds": figures.get("end_edge_gap_seconds"),
                "maximum_passive_gap_seconds": figures.get("maximum_passive_gap_seconds"),
                "maximum_interior_gap_seconds": figures.get("maximum_interior_gap_seconds"),
                "judged_at_close_marker": True,
            })
            coverage["reasons"] = list(dict.fromkeys(list(coverage.get("reasons") or []) + page_reasons))
            verification = self._retained_frame_timing(result, close_page_ms=close_page_ms)
            incomplete.extend(verification["incomplete_reasons"])
            off_rate.extend(verification["off_rate_reasons"])
        verification["reported_mode_within_tolerance"] = not any(
            reason in result.invalidation_reasons
            for reason in ("sustained_rate_departure", "post_audit_active_mode_mismatch", "mid_retained_frameratechange")
        )
        verification["judged_with_late_relabel_allowed"] = bool(late_allowed)
        result.threshold_status["retained_window_verification"] = verification
        for reason in dict.fromkeys(incomplete):
            self._adherence.mark_incomplete(result, reason, late_relabel_allowed=late_allowed)
        for reason in off_rate:
            self._adherence.mark_failed(result, reason, late_relabel_allowed=late_allowed)

    async def _after_late_relabel(self, result: QuestRefreshResult, *, status_before: Optional[str]) -> None:
        """Count, save and announce a finalized window relabelled by late evidence."""

        if status_before == "adherent" and result.retained_adherence_status in {"failed", "incomplete"}:
            self._count_relabelled_failure(result)
        result.threshold_status["late_retained_relabel"] = True
        # A refused or failed save is recorded on the result by _persist_result.
        await self._persist_result(result)
        await self.ws_manager.broadcast(json.dumps({"type": "quest_refresh_adherence.v1", **result.to_dict()}))

    async def add_headset_snapshot(self, refresh_revision: int, snapshot: dict[str, Any]) -> QuestRefreshResult:
        result = self._results[int(refresh_revision)]
        if self.vr_device.state.selected_mode.value == "emulator":
            synthetic_active = self.quest_service.emulator_status().get(
                "synthetic_active_rate_hz"
            )
            if synthetic_active is not None:
                result.synthetic_active_rate_hz = int(synthetic_active)
        refresh = snapshot.get("refresh_rate") if isinstance(snapshot.get("refresh_rate"), dict) else snapshot
        result.adb_configured_rate_hz = refresh.get("adb_configured_rate_hz")
        result.adb_active_mode_hz = refresh.get("adb_active_mode_hz")
        result.adb_mode_observed_at = utc_now()
        result.display_active = snapshot.get("display_active")
        result.headset_wake_state = snapshot.get("headset_wake_state") or snapshot.get("wakefulness")
        result.browser_visible_vr = snapshot.get("browser_visible_vr") or snapshot.get("browser_is_visible_vr")
        result.brightness_percent = snapshot.get("brightness_percent") or snapshot.get("percent")
        if result.verification_completed_at is None:
            result.brightness_verified_at_start = result.brightness_percent is not None
        result.continuous_brightness_observable = bool(snapshot.get("continuous_brightness_observable", False))
        if result.verification_completed_at is None and result.brightness_percent is not None:
            result.threshold_status.setdefault(
                "brightness_percent_at_verification", int(result.brightness_percent)
            )
        result.evidence_provenance.append({
            "evidence_type": "headset_snapshot",
            "evidence_provenance": snapshot.get("evidence_provenance"),
            "evidence": dict(snapshot),
            "backend_received_timestamp": utc_now(),
        })
        return result

    def monotonic_now(self) -> float:
        """The coordinator's own monotonic clock (row 12 starts at the command)."""

        return float(self._monotonic_clock())

    async def verify_headset_active_mode(
        self,
        refresh_revision: int,
        *,
        read_refresh: Callable[[], Awaitable[dict[str, Any]]],
        read_snapshot: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        timeout_s: float,
        interval_s: float = ADB_ACTIVE_MODE_REREAD_INTERVAL_S,
    ) -> tuple[QuestRefreshResult, dict[str, Any]]:
        """re-read the ADB active mode after a refresh command, then
        attach one composite headset snapshot built on the verdict read.

        Real mode re-reads until the active mode matches the target or
        ``timeout_s`` (the existing ADB verification limit) expires; the
        verdict uses the matching read, or the last in-limit read when none
        matched, so a non-match stays the engine's hard invalid. A browser
        finalization arriving during the re-read is deferred until the
        verdict read is on the result, so no decision is made on a stale or
        missing active mode. Non-real modes keep one read: their verdict uses
        the synthetic state, not ADB.
        """

        revision = int(refresh_revision)
        result = self._results[revision]
        target = float(result.requested_target_rate_hz)
        tolerance = float(result.policy.thresholds["nominal_tolerance_hz"])
        real = self.vr_device.state.selected_mode.value == "real"
        if real:
            self._adb_reread_pending.add(revision)
        try:
            if real:
                reread = await reread_adb_active_mode(
                    read_refresh,
                    target_rate_hz=target,
                    tolerance_hz=tolerance,
                    timeout_s=float(timeout_s),
                    interval_s=float(interval_s),
                    clock=self._monotonic_clock,
                    sleep=self._sleep,
                )
            else:
                started = float(self._monotonic_clock())
                status = dict(await read_refresh() or {})
                elapsed = float(self._monotonic_clock()) - started
                value = status.get("adb_active_mode_hz")
                is_match = _active_mode_matches(value, target, tolerance)
                reread = AdbActiveModeReread(
                    mode="single_read_non_real",
                    target_rate_hz=target,
                    tolerance_hz=tolerance,
                    timeout_s=float(timeout_s),
                    interval_s=float(interval_s),
                    matched=is_match,
                    time_to_match_s=elapsed if is_match else None,
                    elapsed_s=elapsed,
                    verdict_read={**status, "_reread_index": 0},
                    reads=({
                        "index": 0, "started_offset_s": 0.0, "completed_offset_s": elapsed,
                        "adb_active_mode_hz": value, "status": status.get("status"),
                        "within_limit": True, "matched": is_match,
                    },),
                )
            verdict_read = {
                key: value for key, value in reread.verdict_read.items()
                if key != "_reread_index"
            }
            snapshot = await read_snapshot(verdict_read)
            await self.add_headset_snapshot(revision, snapshot)
            record = reread.to_dict()
            result.adb_active_mode_time_to_match_s = reread.time_to_match_s
            result.adb_active_mode_read_count = len(reread.reads)
            result.adb_active_mode_reread = record
            result.evidence_provenance.append({
                "evidence_type": "adb_active_mode_reread",
                "evidence": record,
                "backend_received_timestamp": utc_now(),
            })
        except BaseException as exc:
            # V1: a failure after the browser's finalize was deferred (for example
            # ``read_snapshot`` raising) must not strand that finalize in
            # ``_finalize_deferred`` with the record undecided. Clear the pending
            # mark, take the deferred finalize and decide the record on the
            # evidence that exists (the engine fails closed on a missing or
            # non-matching active mode); the original error still propagates.
            self._adb_reread_pending.discard(revision)
            deferred = revision in self._finalize_deferred
            self._finalize_deferred.discard(revision)
            if deferred and isinstance(exc, Exception):
                try:
                    await self.finalize_verification(revision)
                except Exception:  # the original failure is the one to report
                    pass
            raise
        finally:
            self._adb_reread_pending.discard(revision)
        if revision in self._finalize_deferred:
            self._finalize_deferred.discard(revision)
            await self.finalize_verification(revision)
        return result, snapshot

    async def synthesize_emulator_evidence(self, refresh_revision: int) -> QuestRefreshResult:
        """Create deterministic evidence from physical synthetic Quest state."""

        from emulators.quest_refresh import SyntheticQuestRefreshScenario
        from vr.declared_rate_check import emulator_frame_rate_hz

        result = self._results[int(refresh_revision)]
        status = self.quest_service.emulator_status()
        active = int(status.get("synthetic_active_rate_hz"))
        same_rate = bool(result.threshold_status.get("same_rate")) or bool(
            result.threshold_status.get("evidence_same_rate")
        )
        scenario = SyntheticQuestRefreshScenario(
            requested_target_rate_hz=int(result.requested_target_rate_hz),
            synthetic_active_rate_hz=active,
            # pm256 (F): the emulated page runs at the declared rate (computer clock).
            frame_rate_hz=emulator_frame_rate_hz(active),
            emit_frameratechange=not same_rate,
            display_active=str(status.get("wakefulness") or "").lower() == "awake",
            headset_wake_state=str(status.get("wakefulness") or "Unknown"),
            browser_visible_vr=bool(status.get("browser_is_visible_vr")),
            immersive_session_active=bool(status.get("immersive")),
            document_visible=bool(status.get("browser_running")),
            scene_visual_state=str(status.get("visual_state") or "WHITE"),
            brightness_percent=int(status.get("brightness_percent") or 0),
        )
        evidence = scenario.evidence()
        result.synthetic_active_rate_hz = active
        result.request_outcome = evidence["request_outcome"]
        result.request_fulfilled_at = utc_now()
        result.pre_request_nominal_rate_hz = result.pre_request_nominal_rate_hz or float(active)
        result.pre_request_nominal_observed_at = result.pre_request_nominal_observed_at or result.request_started_at
        result.observed_nominal_rate_hz = evidence["observed_nominal_rate_hz"]
        result.nominal_rate_observed_at = utc_now()
        result.callback_interval_summary = self._analyzer.analyze(
            evidence["callback_timestamps_ms"],
            requested_rate_hz=int(result.requested_target_rate_hz),
            policy=result.policy,
        )
        # Finalization always analyzes the coordinator-owned raw timestamp
        # record. Synthetic evidence follows that same auditable path.
        self._callback_timestamps[result.refresh_revision] = list(
            evidence["callback_timestamps_ms"]
        )
        result.frameratechange_events = [
            {**item, "refresh_revision": result.refresh_revision, "synthetic": True}
            for item in evidence["frameratechange_events"]
        ]
        for field_name in (
            "document_visible", "immersive_session_active", "xr_callbacks_active",
            "scene_visual_state", "display_active", "headset_wake_state",
            "browser_visible_vr", "brightness_percent",
        ):
            setattr(result, field_name, evidence.get(field_name))
        result.brightness_verified_at_start = True
        result.continuous_brightness_observable = True
        result.evidence_provenance.append({
            "evidence_type": "deterministic_synthetic_refresh_bundle",
            "evidence_provenance": evidence["evidence_provenance"],
            "backend_received_timestamp": utc_now(),
        })
        return await self.finalize_verification(refresh_revision)

    async def finalize_verification(self, refresh_revision: int, *, from_evidence: bool = False) -> QuestRefreshResult:
        if int(refresh_revision) in self._adb_reread_pending:
            # the ADB re-read has not produced its verdict read yet
            # decide once it has (verify_headset_active_mode finalizes).
            self._finalize_deferred.add(int(refresh_revision))
            return self._results[int(refresh_revision)]
        result = self._results[int(refresh_revision)]
        if result.threshold_status.get("deadline_exceeded") and result.verification_completed_at is not None:
            # Decided at the deadline; later evidence does not re-decide it.
            return result
        timestamps = self._callback_timestamps.get(result.refresh_revision, [])
        if result.requested_target_rate_hz is not None:
            result.callback_interval_summary = self._analyzer.analyze(
                timestamps,
                requested_rate_hz=result.requested_target_rate_hz,
                policy=result.policy,
            )
            if (
                result.callback_interval_summary.rate_segment_count is not None
                and result.callback_interval_summary.continuity_valid
            ):
                matching_events = sum(
                    1
                    for event in result.frameratechange_events
                    if event.get("refresh_revision") in {None, result.refresh_revision}
                )
                result.callback_interval_summary.rate_segment_count += matching_events
        same_rate = bool(result.threshold_status.get("same_rate")) or bool(
            result.threshold_status.get("evidence_same_rate")
        )
        if result.requested_target_rate_hz is not None:
            # the frames the missed-frame count is taken.
            result.missed_frame_window = missed_frame_window(
                timestamps,
                frameratechange_events=result.frameratechange_events,
                refresh_revision=result.refresh_revision,
                requested_rate_hz=float(result.requested_target_rate_hz),
                same_rate=same_rate,
                policy=result.policy,
                analyzer=self._analyzer,
            )
            result.declared_rate_measurement = _declared_rate_measurement(
                timestamps, result.missed_frame_window, int(result.requested_target_rate_hz), same_rate,
            )
            if (
                not result.threshold_status.get("deadline_exceeded")
                and result.verification_completed_at is None
                and post_confirmation_intervals_short(result.missed_frame_window, same_rate=same_rate)
            ):
                # vr M1: fewer than the minimum counted intervals after the confirmation. Keep
                # collecting: not decided, not saved, the waiting caller not answered. Each later
                # frame chunk decides again; the limit in ``wait_for_result`` is unchanged.
                self._awaiting_post_confirmation.add(int(refresh_revision))
                result.threshold_status["awaiting_post_confirmation_intervals"] = {
                    "counted_interval_count": result.missed_frame_window.get("counted_interval_count"),
                    "minimum_post_confirmation_intervals": BOUNDARY_MINIMUM_POST_CONFIRMATION_INTERVALS,
                }
                return result
        self._awaiting_post_confirmation.discard(int(refresh_revision))
        mode =self.vr_device.state.selected_mode.value
        result = self._engine.decide(result, same_rate=same_rate, vr_mode=mode)
        await self.apply_run_escalation_before_verification(result)

        def not_saved(failed: QuestRefreshResult) -> None:
            # R-06: a result that never reached disk cannot be accepted; decided
            # again BEFORE its manifest summary is recorded.
            failed.threshold_status["evidence_window_invalid"] = True
            self._engine.decide(failed, same_rate=same_rate, vr_mode=mode)

        # a manifest error is raised to the conductor-awaited caller, as
        # before; inside the evidence worker it is recorded, not raised.
        await self._persist_result(result, on_failure=not_saved, reraise_manifest=not from_evidence)
        future = self._futures.get(result.refresh_revision)
        if future is not None and not future.done():
            future.set_result(result)
        await self._broadcast_state(result)
        return result

    async def apply_run_escalation_before_verification(self, result: QuestRefreshResult) -> QuestRefreshResult:
        """vr review F1: in-Run stops for failures found after an epoch was labelled.

        The post-epoch audit returns at ``finalize_retained``, before the page's close
        marker (it is the audit's own broadcast that makes the page close), so a frame
        timing failure or a missing marker relabels the epoch afterwards and recomputes
        the Run's escalation (``_count_relabelled_failure``). The conductor reads the
        abort flag only from the audit, so this verdict -- of the NEXT epoch's
        verification, which runs seconds later, inside the boundary and before any
        marker -- carries it:

        * an earlier window of this Run still without its close marker is closed now
          as incomplete (``retained_window_closed_marker_missing``) and counted;
        * if the Run's latest labelled epoch then carries a recomputed abort request,
          this verification is invalid (``retained_escalation_abort_requested``) and the
          conductor stops the Run before recording this epoch.

        No boundary time is added: the close marker normally arrives during the
        verification window the boundary already spends (about 1.6-2.1 s).
        """

        run_key = str(result.run_id or "unscoped")
        for revision, earlier in sorted(self._results.items()):
            if revision >= int(result.refresh_revision) or str(earlier.run_id or "unscoped") != run_key:
                continue
            if not self._adherence.window_finalized(earlier) or revision not in self._late_judgement_deadline:
                continue
            if earlier.threshold_status.get("retained_window_closed_marker_received"):
                continue
            self._late_judgement_deadline.pop(revision, None)
            if (earlier.threshold_status.get("retained_coverage") or {}).get("source") != "browser_retained_evidence":
                continue
            earlier.threshold_status["retained_window_closed_marker_missing"] = True
            status_before = earlier.retained_adherence_status
            self._adherence.mark_incomplete(earlier, "retained_window_closed_marker_missing")
            if status_before != earlier.retained_adherence_status:
                await self._after_late_relabel(earlier, status_before=status_before)
        latest_revision = self._latest_labelled_by_run.get(run_key)
        latest = self.get(latest_revision) if latest_revision is not None else None
        if (
            latest is not None and int(latest_revision) != int(result.refresh_revision)
            and latest.threshold_status.get("late_escalation_recomputed")
            and latest.threshold_status.get("abort_run_requested")
        ):
            result.verification_status = RefreshVerificationStatus.INVALID.value
            result.invalidation_reasons = list(dict.fromkeys(
                result.invalidation_reasons + ["retained_escalation_abort_requested"]
            ))
            result.threshold_status["all_required_gates_passed"] = False
            result.threshold_status["abort_run_requested"] = True
            result.threshold_status["abort_requested_by_refresh_revision"] = int(latest_revision)
            result.operator_summary = (
                "Stopped: earlier epochs of this Run were not verified at their requested rate "
                "(two in a row, or three in all)."
            )
        return result

    async def wait_for_result(self, refresh_revision: int, timeout_s: float) -> QuestRefreshResult:
        future = self._futures[int(refresh_revision)]
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout=float(timeout_s))
        except asyncio.TimeoutError:
            result = self._results[int(refresh_revision)]
            # the deadline is unchanged, but the page's acknowledgement is not
            # required. Record that no acknowledgement arrived, then decide on the
            # ADB mode and the page's frame timing as they stand at the deadline.
            result.request_outcome = result.request_outcome or RefreshRequestOutcome.TIMED_OUT.value
            result.threshold_status["deadline_exceeded"] = True
            return await self.finalize_verification(refresh_revision)

    def _refuse_if_retired(self, refresh_revision: int, action: str) -> Optional[QuestRefreshResult]:
        """a retired (earlier Run's) result is refused by name, not KeyError."""

        revision = int(refresh_revision)
        if revision in self._results or revision not in self._retired_results:
            return None
        result = self._retired_results[revision]
        diagnostic = f"{action}_refused_result_retired"
        if diagnostic not in result.post_decision_diagnostics:
            result.post_decision_diagnostics.append(diagnostic)
        self._store._diagnostic({"refresh_revision": revision}, diagnostic)
        logger.warning("Quest refresh %s refused for revision %s: its Run has ended", action, revision)
        return result

    async def start_retained(self, refresh_revision: int, marker_linkage: dict[str, Any]) -> QuestRefreshResult:
        retired = self._refuse_if_retired(refresh_revision, "start_retained")
        if retired is not None:
            return retired
        result = self._adherence.start(self._results[int(refresh_revision)], marker_linkage=marker_linkage)
        result.threshold_status.pop("retained_window_closed_marker_received", None)
        result.threshold_status.pop("retained_window_closed_marker_received_at", None)
        result.threshold_status.pop("retained_window_closed_marker_missing", None)
        timestamps = self._callback_timestamps.get(int(refresh_revision), [])
        finite_values = [
            float(value) for value in timestamps
            if isinstance(value, (int, float)) and math.isfinite(float(value))
        ]
        if finite_values:
            self._retained_last_callback_timestamp[int(refresh_revision)] = finite_values[-1]
        self._bind_run(result)
        self._late_judgement_deadline.pop(int(refresh_revision), None)
        self._retained_window_started_mono[int(refresh_revision)] = self.monotonic_now()
        self._retained_arrivals[int(refresh_revision)] = {}
        await self._persist_result(
            result,
            on_failure=lambda failed: self._adherence.mark_incomplete(failed, "retained_start_persistence_failure"),
            reraise_manifest=True,
        )
        await self.ws_manager.broadcast(json.dumps({"type": "quest_refresh_adherence.v1", **result.to_dict()}))
        return result

    async def finalize_retained(self, refresh_revision: int, *, post_audit_complete: bool) -> QuestRefreshResult:
        retired = self._refuse_if_retired(refresh_revision, "finalize_retained")
        if retired is not None:
            return retired
        result = self._results[int(refresh_revision)]
        mode = self.vr_device.state.selected_mode.value
        ended = self.monotonic_now()
        # R-05 drain barrier: every accepted retained event is applied before
        # the window is labelled; a drain timeout is a coverage failure.
        drained = await self._store.finalize()
        coverage = self._retained_coverage(result, ended=ended, drained=drained, mode=mode)
        self._adherence.observe(result, {
            "browser_session_id": result.browser_session_id,
            "refresh_revision": result.refresh_revision,
            "condition_id": result.condition_id,
            "display_active": result.display_active,
            "headset_wake_state": result.headset_wake_state,
            "browser_visible_vr": result.browser_visible_vr,
            "brightness_percent": result.brightness_percent,
            "adb_active_mode_hz": result.adb_active_mode_hz,
            "synthetic_active_rate_hz": result.synthetic_active_rate_hz,
            "backend_received_timestamp": utc_now(),
            "evidence_provenance": "excluded_post_epoch_headset_audit.v1",
        })
        if mode == "real" and result.adb_active_mode_hz is None:
            if result.retained_adherence_status == "active":
                result.retained_adherence_status = "incomplete"
            result.invalidation_reasons.append("post_audit_active_mode_ambiguous")
        result = self._adherence.finalize(
            result, post_audit_complete=post_audit_complete, coverage_reasons=coverage["reasons"],
        )
        run_key = str(result.run_id or "unscoped")
        counters = self._failed_epochs_by_run.setdefault(
            run_key, {"total_failed_epochs": 0, "consecutive_failed_epochs": 0}
        )
        failed = result.retained_adherence_status in {"failed", "incomplete"}
        result.threshold_status["consecutive_failed_epochs_before_epoch"] = counters["consecutive_failed_epochs"]
        result.threshold_status.pop("late_relabel_counted", None)
        if failed:
            counters["total_failed_epochs"] += 1
            counters["consecutive_failed_epochs"] += 1
        else:
            counters["consecutive_failed_epochs"] = 0
        thresholds = result.policy.thresholds
        self._escalate(result, counters, failed=failed)
        result.threshold_status["epoch_invalidation_policy"] = thresholds.get("invalidation_level")
        result.threshold_status["allow_reverification_at_next_boundary"] = bool(
            thresholds.get("allow_reverification_at_next_boundary")
        )
        self._latest_labelled_by_run[run_key] = int(result.refresh_revision)
        # late judgement opens as soon as the label exists, before the
        # save is awaited (evidence arriving during the save is judged), and
        # before the close is announced (the announcement makes the page send
        # its closing flush and marker).
        bound = float(thresholds["finalization_timeout_seconds"])
        self._late_judgement_deadline[int(result.refresh_revision)] = self.monotonic_now() + bound
        self._watch_closing_marker(result, bound)

        def not_saved(failed: QuestRefreshResult) -> None:
            # R-06: the label is provenance; one that did not reach disk is never
            # adherent. downgraded BEFORE the manifest summary is recorded.
            was_adherent = failed.retained_adherence_status == "adherent"
            self._adherence.mark_incomplete(failed, "retained_result_persistence_failure")
            if was_adherent:
                self._count_relabelled_failure(failed)

        await self._persist_result(result, on_failure=not_saved, reraise_manifest=True)
        await self.ws_manager.broadcast(json.dumps({"type": "quest_refresh_adherence.v1", **result.to_dict()}))
        return result

    def attach_screenshot(self, refresh_revision: int, screenshot: dict[str, Any]) -> QuestRefreshResult:
        retired = self._refuse_if_retired(refresh_revision, "attach_screenshot")
        if retired is not None:
            return retired
        result = self._results[int(refresh_revision)]
        result.screenshot = dict(screenshot)
        self._schedule_persist(result)
        return result

    def current(self) -> Optional[QuestRefreshResult]:
        return self._results.get(self._refresh_revision)

    def get(self, refresh_revision: int) -> Optional[QuestRefreshResult]:
        revision = int(refresh_revision)
        return self._results.get(revision) or self._retired_results.get(revision)

    def retained_active(self) -> bool:
        current = self.current()
        active_run = getattr(self.protocol_manager, "active_run", None)
        return bool(
            active_run is not None
            and current
            and str(current.run_id or "") == str(getattr(active_run, "run_id", ""))
            and current.retained_adherence_status == "active"
        )

    def _watch_closing_marker(self, result: QuestRefreshResult, bound: float) -> None:
        """When the bound passes with no closing marker, flag it on the record.

        v6 (definition A, pm341): for a browser-evidenced window the label also
        becomes ``incomplete`` -- the window's end and its frame timing cannot be
        judged without the marker. The emulator's synthetic path has no page and
        keeps the flag only.
        """

        ended_at = result.retained_ended_at

        async def watch() -> None:
            await self._marker_watch_sleep(bound)
            if result.retained_ended_at != ended_at or result.threshold_status.get(
                "retained_window_closed_marker_received"
            ):
                return
            self._late_judgement_deadline.pop(int(result.refresh_revision), None)
            result.threshold_status["retained_window_closed_marker_missing"] = True
            if "retained_window_closed_marker_missing" not in result.post_decision_diagnostics:
                result.post_decision_diagnostics.append("retained_window_closed_marker_missing")
            coverage = result.threshold_status.get("retained_coverage") or {}
            if coverage.get("source") == "browser_retained_evidence":
                # v6 definition A: the window ends at the page's close marker; without
                # it the end edge and the frame timing cannot be judged (incomplete).
                status_before = result.retained_adherence_status
                self._adherence.mark_incomplete(result, "retained_window_closed_marker_missing")
                if status_before != result.retained_adherence_status:
                    await self._after_late_relabel(result, status_before=status_before)
                    return
            await self._persist_result(result)

        try:
            task = asyncio.get_running_loop().create_task(watch())
        except RuntimeError:
            return
        self._marker_watch_tasks.add(task)
        task.add_done_callback(self._marker_watch_tasks.discard)

    async def shutdown(self) -> None:
        for task in tuple(self._marker_watch_tasks):
            task.cancel()
        if self._marker_watch_tasks:
            await asyncio.gather(*tuple(self._marker_watch_tasks), return_exceptions=True)
        await self._store.close()
        if self._persist_tasks:
            await asyncio.gather(*tuple(self._persist_tasks), return_exceptions=True)
        await self._result_writer.close()

    async def _broadcast_state(self, result: QuestRefreshResult) -> None:
        await self.ws_manager.broadcast(json.dumps({"type": "quest_refresh_state.v1", **result.to_dict()}))

    def _run_dir(self) -> Optional[Path]:
        run = getattr(self.protocol_manager, "active_run", None)
        return Path(run.run_dir) if run is not None and getattr(run, "run_dir", None) else None

    def _evidence_path(self, event: dict[str, Any]) -> Optional[Path]:
        """Evidence goes to its own result's Run, and only while that Run is active."""

        try:
            revision = int(event.get("refresh_revision"))
        except (TypeError, ValueError):
            revision = None
        result = self.get(revision) if revision is not None else None
        if result is not None:
            state, run_dir = self._persist_target(result)
            return run_dir / "quest_refresh" / "evidence.v1.jsonl" if state == "ok" else None
        run_dir = self._run_dir()
        return run_dir / "quest_refresh" / "evidence.v1.jsonl" if run_dir else None

    def _active_run_identity(self) -> Optional[tuple[str, Path]]:
        run = getattr(self.protocol_manager, "active_run", None)
        if run is None or not getattr(run, "run_dir", None):
            return None
        return str(getattr(run, "run_id", "") or ""), Path(run.run_dir)

    def _bind_run(self, result: QuestRefreshResult) -> None:
        """R-05: bind a result to its Run the first time a Run is in view."""

        revision = int(result.refresh_revision)
        if revision in self._result_run:
            return
        active = self._active_run_identity()
        if active is None:
            return
        if result.run_id is not None and str(result.run_id) != active[0]:
            self._result_run[revision] = (str(result.run_id), None)  # never this Run's
            return
        self._result_run[revision] = active

    def _persist_target(self, result: QuestRefreshResult) -> tuple[str, Optional[Path]]:
        """``ok`` (its Run is active), ``unbound`` (never part of a Run) or ``refused``."""

        self._bind_run(result)
        binding = self._result_run.get(int(result.refresh_revision))
        if binding is None:
            return "unbound", None
        if binding[1] is None or self._active_run_identity() != binding:
            return "refused", None
        return "ok", binding[1]

    def _record_unsaved(self, result: QuestRefreshResult) -> None:
        """A result whose Run is no longer active is never written into another Run."""

        binding = self._result_run.get(int(result.refresh_revision), (None, None))
        active = self._active_run_identity()
        reason = "result_not_persisted_run_not_active"
        if reason not in result.invalidation_reasons:
            result.invalidation_reasons.append(reason)
        result.threshold_status["unsaved_result_record"] = {
            "reason": reason,
            "bound_run_id": binding[0],
            "active_run_id": active[0] if active else None,
            "retained_adherence_status": result.retained_adherence_status,
            "recorded_at": utc_now(),
        }
        self._store._diagnostic(
            {"refresh_revision": result.refresh_revision}, reason,
            bound_run_id=binding[0], active_run_id=active[0] if active else None,
            retained_adherence_status=result.retained_adherence_status,
        )
        logger.warning(
            "Quest refresh result %s not saved: its Run (%s) is not the active Run (%s)",
            result.refresh_revision, binding[0], active[0] if active else None,
        )

    def _on_result_write_failure(self, entry: dict[str, str]) -> None:
        """R-06: every writer failure is also a store diagnostic (memory and disk)."""

        self._store._diagnostic({}, "result_writer_failure", **{
            key: value for key, value in entry.items() if key != "recorded_at"
        })
        logger.error("Quest refresh result write failed: %s", entry)

    def _schedule_persist(self, result: QuestRefreshResult) -> None:
        """Persist from synchronous code through the same tracked, ordered writer.

        The snapshot is taken and queued now; a tracked task (drained by
        ``shutdown``) records the outcome and the manifest once it lands.
        """

        state, run_dir = self._persist_target(result)
        if state == "unbound":
            return
        if state == "refused":
            self._record_unsaved(result)
            return
        destination = self._result_path(run_dir, result)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # No loop (synchronous caller): write in place, as before.
            QuestRefreshResultWriter._write_text(destination, self._result_snapshot(result))
            self._record_result_manifest(result, destination, run_dir)
            return
        future = self._result_writer.submit(destination, self._result_snapshot(result))
        task = asyncio.get_running_loop().create_task(
            self._complete_persist(result, future, destination, run_dir)
        )
        self._persist_tasks.add(task)
        task.add_done_callback(lambda done, result=result: self._persist_task_done(done, result))

    def _persist_task_done(self, task: asyncio.Task, result: QuestRefreshResult) -> None:
        """R-06: a scheduled persist that raised is logged and marked, never dropped."""

        self._persist_tasks.discard(task)
        if task.cancelled():
            reason, detail = "result_persistence_task_cancelled", "cancelled"
        elif task.exception() is not None:
            reason, detail = "result_persistence_task_failure", repr(task.exception())
        else:
            return
        logger.error("Quest refresh scheduled persist for %s failed: %s", result.refresh_revision, detail)
        if reason not in result.invalidation_reasons:
            result.invalidation_reasons.append(reason)
        result.threshold_status["result_persistence_failed"] = True

    @staticmethod
    def _result_path(run_dir: Path, result: QuestRefreshResult) -> Path:
        return run_dir / "quest_refresh" / f"result_{result.refresh_revision:04d}.v1.json"

    @staticmethod
    def _result_snapshot(result: QuestRefreshResult) -> str:
        return json.dumps(result.to_dict(), indent=2, sort_keys=True)

    async def _complete_persist(
        self, result: QuestRefreshResult, future, destination: Path, run_dir: Path,
        *, on_failure: Optional[Callable[[QuestRefreshResult], Any]] = None, reraise_manifest: bool = False,
    ) -> bool:
        ok = await self._result_writer.wait(future, destination)
        if not ok:
            failure = "result_persistence_failure"
            if failure not in result.invalidation_reasons:
                result.invalidation_reasons.append(failure)
            result.threshold_status["result_persistence_failed"] = True
            # the caller's downgrade happens BEFORE the manifest summary
            # is recorded, and a corrective write of the downgraded snapshot is
            # queued behind the failed or timed-out one, so neither the summary
            # Main QC reads nor the file can end on a stale label.
            if on_failure is not None:
                on_failure(result)
            if self._persist_target(result)[0] == "ok":
                self._result_writer.submit(destination, self._result_snapshot(result))
        if self._persist_target(result)[0] != "ok":
            # The Run changed while the write was in flight: no manifest entry
            # for it in whatever Run is active now.
            self._record_unsaved(result)
            return False
        try:
            self._record_result_manifest(result, destination, run_dir)
        except Exception as exc:  # R-06: not an evidence-apply failure
            logger.exception("Quest refresh result manifest record failed for %s", result.refresh_revision)
            reason = "result_manifest_record_failure"
            if reason not in result.invalidation_reasons:
                result.invalidation_reasons.append(reason)
            result.threshold_status["result_manifest_record_failed"] = repr(exc)
            if reraise_manifest:
                raise
            return False
        return ok

    async def _persist_result(
        self, result: QuestRefreshResult, *,
        on_failure: Optional[Callable[[QuestRefreshResult], Any]] = None, reraise_manifest: bool = False,
    ) -> bool:
        """Snapshot on the loop, write off-loop in order, then record the manifest.

        Returns True with no write only for a result that was never part of a
        Run. Returns False when the record did not reach disk (R-06) or its Run
        is no longer the active Run (R-05, recorded on the result); callers
        that need the record for provenance or acceptance fail closed.
        """

        state, run_dir = self._persist_target(result)
        if state == "unbound":
            return True
        if state == "refused":
            self._record_unsaved(result)
            if on_failure is not None:
                on_failure(result)
            return False
        destination = self._result_path(run_dir, result)
        future = self._result_writer.submit(destination, self._result_snapshot(result))
        return await self._complete_persist(
            result, future, destination, run_dir, on_failure=on_failure, reraise_manifest=reraise_manifest,
        )

    def _record_result_manifest(self, result: QuestRefreshResult, destination: Path, run_dir: Path) -> None:
        if hasattr(self.protocol_manager, "record_manifest_event"):
            summary = {
                "refresh_revision": result.refresh_revision,
                "condition_id": result.condition_id,
                "sequence_index": result.sequence_index,
                "condition_event_id": result.condition_event_id,
                "request_id": result.request_id,
                "browser_session_id": result.browser_session_id,
                "requested_target_rate_hz": result.requested_target_rate_hz,
                "synthetic_active_rate_hz": result.synthetic_active_rate_hz,
                "observed_nominal_rate_hz": result.observed_nominal_rate_hz,
                "adb_active_mode_hz": result.adb_active_mode_hz,
                "verified_active_rate_hz": result.verified_active_rate_hz,
                "verification_status": result.verification_status,
                "retained_adherence_status": result.retained_adherence_status,
                "threshold_status": _recorded_retained_rules(result.threshold_status),
                "invalidation_reasons": list(result.invalidation_reasons),
                "result_file": str(destination.relative_to(run_dir)).replace("\\", "/"),
                "schema_version": "quest_refresh_result.v1",
                "policy_name": result.policy.name,
                "policy_version": result.policy.version,
                "formal_acquisition_allowed": result.policy.formal_acquisition_allowed,
                "evidence_scope": result.policy.evidence_scope,
                "independent_optical_measurement": result.policy.independent_optical_measurement,
                "scientific_endpoint_authority": result.policy.scientific_endpoint_authority,
                "hardware_approval_authority": result.policy.hardware_approval_authority,
                "requires_external_main_readiness": result.policy.requires_external_main_readiness,
            }
            # pm256 (F): the window's measured rate, for the Run-stop refusal.
            measurement = result.declared_rate_measurement or {}
            summary.update({name: measurement.get(name) for name in DECLARED_RATE_RESULT_FIELDS})
            if hasattr(self.protocol_manager, "record_quest_refresh_result"):
                self.protocol_manager.record_quest_refresh_result(summary)
            self.protocol_manager.record_manifest_event("quest_refresh_result", summary)


__all__ = [
    "EvidenceIngestionResult",
    "QuestCallbackCadenceAnalyzer",
    "QuestRefreshCoordinator",
    "QuestRefreshEvidenceStore",
    "QuestRefreshVerificationEngine",
    "utc_now",
]
