"""The headset's measured display rate against the declared rate (F, pm254/pm256).

The human researcher's decision F: the analysis targets sit at the headset's
*declared* display rates (board clock), declared before Main from headset timing
only, and each Run's measured rate is recorded and refused when it is further from
the declared rate than one named limit. The declared record, its digest, its status
(``placeholder`` | ``final``), the board-to-computer ``factor`` and the limit
(``refusal_limit_hz``) are all read from the one record through lane L1's loader
(:func:`eeg.analysis.declared_rates.load_declared_rates`). This module holds no rate
and no limit of its own.

**Requested is not achieved.** The nominal label (72/80/90/120) is what the software
*requests*; the existing refresh verification still judges that request (0.5 Hz of
the request, 2 % frame timing). What this module adds is what the headset
*achieved*, measured from its own page-frame timestamps, and the comparison of that
measurement with the declared rate.

**The estimator** (:func:`estimate_page_frame_rate`, as figured in pm254): the page's
animation-frame callback times (headset clock, ms) of one verification window are
indexed by whole frame periods -- an interval of ``k`` nominal periods (within
``max(1 ms, 10 %)`` of a period) advances the index by ``k``, so a dropped frame
leaves a gap in the index instead of stretching a period; an interval that is no
whole number of periods (a late frame outside the band, a latency step) starts a new
segment. Segments shorter than 10 frames are dropped; the rate is ``1 / slope`` of
one least-squares line with a common slope over all segments (pooled within-segment
regression). Fewer than 20 frames, or less than 0.5 s of span, gives no estimate.

**Clocks.** The window rate is on the headset's page clock. It is converted to the
board clock as ``rate / factor`` (``factor`` = board seconds per computer second,
from the record); the page clock is taken as the computer clock for that step, as
the contract's conversion states. ⚠️ The headset page clock differs from the host
clock by tens of ppm (pm254: about 0.003 Hz at 120 Hz); that difference is inside
the conversion and is not corrected here. The board-clock verdict from the SD card
fit (lane L3) supersedes this computer-clock one when the card is attached.

**Where the refusals apply.**

* :func:`run_display_rates_block` -- per Run, at Run stop: the Run mean of the
  verified windows per condition; reason ``run_rate_off_declared_computer_clock``.
* :func:`headset_check_declared_rates` -- the headset response check: one mean rate
  per condition; reason ``headset_rate_off_declared``.
* an invalid or missing record -- reason ``declared_rates_invalid`` (fail closed).

The run-level check is the sixteenth quality limit (pm256 R7, pm262): "headset rate
within the limit of the declared rate"; its refusal is a quality-control failure of
the Run, worded as the other quality limits are. A departure of exactly the limit
passes (pm261).
"""

from __future__ import annotations

import math
import statistics
from typing import Any, Iterable, Mapping, Optional, Sequence

from vr.refresh_state import DECLARED_RATE_RESULT_FIELDS

CONDITION_LABELS: tuple[int, ...] = (72, 80, 90, 120)

#: The integer-multiple band of the estimator: an interval within
#: ``max(FRAME_TOLERANCE_MIN_MS, FRAME_TOLERANCE_FRACTION * period)`` of a whole
#: number of nominal periods is classified; anything else starts a new segment.
FRAME_TOLERANCE_MIN_MS = 1.0
FRAME_TOLERANCE_FRACTION = 0.10
MIN_SEGMENT_FRAMES = 10
MIN_WINDOW_FRAMES = 20
MIN_SPAN_S = 0.5

ESTIMATOR = "segment_pooled_least_squares_page_frames.v1"

REASON_HEADSET_CHECK = "headset_rate_off_declared"
REASON_RUN_COMPUTER_CLOCK = "run_rate_off_declared_computer_clock"
REASON_INVALID = "declared_rates_invalid"

VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
VERDICT_NOT_MEASURED = "not_measured"
VERDICT_INCOMPLETE = "incomplete"
RUN_VERDICTS = (VERDICT_PASS, VERDICT_FAIL, VERDICT_INCOMPLETE)

#: The contracted per-window fields (one definition, beside the result model).
WINDOW_FIELDS = DECLARED_RATE_RESULT_FIELDS


def load_declared_rates_source() -> Any:
    """Lane L1's loader, the only reader of the declared record. Raises whatever the
    loader raises for an invalid or missing record; callers here translate any
    failure into ``declared_rates_invalid``."""

    from eeg.analysis.declared_rates import load_declared_rates

    return load_declared_rates()


def invalid_text(detail: Any) -> str:
    detail = str(detail).strip().rstrip(".") or "no detail"
    return f"The declared display-rate record is missing or invalid: {detail}."


def headset_check_text(measured: float, label: int, declared: float, limit: float) -> str:
    return (
        f"The headset ran at {measured:.3f} Hz (board clock, converted) at the {label} Hz setting; "
        f"the declared rate is {declared:.3f} Hz and the limit is {limit:g} Hz. The headset check fails."
    )


def run_text(run_id: str, measured: float, label: int, declared: float, limit: float) -> str:
    return (
        f"Run {run_id}: the headset ran at {measured:.3f} Hz (converted) at {label} Hz; "
        f"declared {declared:.3f} Hz, limit {limit:g} Hz. The Run fails quality control."
    )


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def estimate_page_frame_rate(timestamps_ms: Iterable[Any], *, nominal_hz: float) -> Optional[dict[str, Any]]:
    """Least-squares page-frame rate of one window (see the module docstring).

    Returns ``{"rate_hz", "n_frames", "n_segments", "span_s", "estimator"}`` on the
    timestamps' own clock, or ``None`` when the window carries too little evidence."""

    values = sorted({v for v in (_finite(x) for x in timestamps_ms) if v is not None})
    if len(values) < MIN_WINDOW_FRAMES or not nominal_hz:
        return None
    period = 1000.0 / float(nominal_hz)
    band = max(FRAME_TOLERANCE_MIN_MS, FRAME_TOLERANCE_FRACTION * period)
    segments: list[list[tuple[int, float]]] = [[(0, values[0])]]
    for previous, current in zip(values, values[1:]):
        interval = current - previous
        multiple = max(1, round(interval / period))
        if abs(interval - multiple * period) > band:
            segments.append([(0, current)])
        else:
            segments[-1].append((segments[-1][-1][0] + multiple, current))
    segments = [segment for segment in segments if len(segment) >= MIN_SEGMENT_FRAMES]
    sxx = sxy = 0.0
    frames = 0
    span_ms = 0.0
    for segment in segments:
        mean_i = statistics.fmean(i for i, _ in segment)
        mean_t = statistics.fmean(t for _, t in segment)
        sxx += sum((i - mean_i) ** 2 for i, _ in segment)
        sxy += sum((i - mean_i) * (t - mean_t) for i, t in segment)
        frames += len(segment)
        span_ms += segment[-1][1] - segment[0][1]
    if not segments or sxx <= 0 or sxy <= 0 or span_ms / 1000.0 < MIN_SPAN_S:
        return None
    return {
        "rate_hz": 1000.0 / (sxy / sxx),
        "n_frames": frames,
        "n_segments": len(segments),
        "span_s": round(span_ms / 1000.0, 6),
        "estimator": ESTIMATOR,
    }


def _rate_for(declared: Any, label: int) -> float:
    rates = declared.rates_hz
    value = rates.get(int(label), rates.get(str(int(label)))) if isinstance(rates, Mapping) else None
    if value is None:
        raise ValueError(f"no declared rate for the {int(label)} Hz condition")
    return float(value)


def _declared_summary(declared: Any) -> dict[str, Any]:
    return {
        "record_id": declared.record_id,
        "status": declared.status,
        "record_digest": declared.record_digest,
        "rates_hz": {str(label): _rate_for(declared, label) for label in CONDITION_LABELS},
        "factor": float(declared.factor),
        "refusal_limit_hz": float(declared.refusal_limit_hz),
    }


def _load(declared: Any = None) -> tuple[Any, Optional[str]]:
    """``(record, None)`` or ``(None, reason text)``; never raises."""

    if declared is not None:
        return declared, None
    try:
        record = load_declared_rates_source()
        _declared_summary(record)  # every field this module reads must be present
        return record, None
    except Exception as exc:  # noqa: BLE001 -- any loader failure fails closed, by name
        return None, invalid_text(exc)


def emulator_frame_rate_hz(label: int, declared: Any = None) -> float:
    """The emulator's page-frame rate for a condition: the declared rate (board clock)
    expressed on the computer clock the emulated page runs on (``D * factor``), so the
    converted measurement lands on ``D``. Without a valid record, the nominal label
    (the run-level check then fails closed on the record itself)."""

    record, error = _load(declared)
    if error is not None:
        return float(label)
    return _rate_for(record, label) * float(record.factor)


def window_measurement(
    timestamps_ms: Iterable[Any], *, nominal_hz: int, declared: Any = None,
) -> dict[str, Any]:
    """The contracted per-window fields of one quest_refresh result. Never raises."""

    estimate = estimate_page_frame_rate(timestamps_ms, nominal_hz=nominal_hz)
    measured = estimate["rate_hz"] if estimate else None
    fields: dict[str, Any] = {name: None for name in WINDOW_FIELDS}
    fields.update({
        "measured_rate_hz_headset_clock": round(measured, 6) if measured is not None else None,
        "rate_estimate": estimate,
        "declared_rates_reason_code": None,
        "declared_rates_reason": None,
    })
    record, error = _load(declared)
    if error is not None:
        fields.update({
            "declared_rates_status": "invalid",
            "declared_rates_reason_code": REASON_INVALID,
            "declared_rates_reason": error,
        })
        return fields
    rate = _rate_for(record, nominal_hz)
    fields.update({
        "declared_rate_hz": rate,
        "declared_rates_digest": record.record_digest,
        "declared_rates_status": record.status,
        "rate_limit_hz": float(record.refusal_limit_hz),
        "board_to_computer_factor": float(record.factor),
    })
    if measured is not None:
        converted = measured / float(record.factor)
        fields["measured_rate_hz_board_clock_converted"] = round(converted, 6)
        fields["rate_deviation_hz"] = round(converted - rate, 6)
    return fields


def _beyond_limit(deviation_hz: float, limit_hz: float) -> bool:
    """Refuse only when the departure is MORE than the limit (pm261): exactly the
    limit passes. The departure is compared at 1e-9 Hz resolution so a value that is
    the limit in decimal (e.g. ``(D + L) * factor / factor - D``) is not refused by a
    floating-point remainder; a real departure of 1e-6 Hz beyond it still refuses."""

    return round(abs(float(deviation_hz)), 9) > round(float(limit_hz), 9)


def _not_measured() -> dict[str, Any]:
    return {"run_mean_hz_converted": None, "max_window_dev_hz": None, "n_windows": 0, "verdict": VERDICT_NOT_MEASURED}


def _overall(verdicts: Sequence[str]) -> str:
    if VERDICT_FAIL in verdicts:
        return VERDICT_FAIL
    if verdicts and all(v == VERDICT_PASS for v in verdicts):
        return VERDICT_PASS
    return VERDICT_INCOMPLETE


#: decision of 2026-11-29: where the run-stop block's limit came from (it is recorded only;
#: Main's quality check judges limit 16 with the frozen signed value).
SIGNED_LIMIT_SOURCE = "signed_quality_limits_record.display_rate_limit"
DECLARED_LIMIT_SOURCE = "declared_display_rates.refusal_limit_hz"


def run_display_rates_block(
    run_id: str, refresh_summaries: Iterable[Mapping[str, Any]], *, declared: Any = None,
    signed_limit_hz: Optional[float] = None,
) -> dict[str, Any]:
    """The Run manifest's ``display_rates`` block, judged on the Run mean (recorded only).

    ``refresh_summaries`` are the Run's quest_refresh result summaries; only verified
    windows with a headset-clock measurement count. Each window is converted with the
    record loaded now (one record judges the whole Run). Never raises.

    ``signed_limit_hz`` (decision of 2026-11-29) is the display-rate limit a Main attempt froze
    from the signed quality-limits record; when given it is the limit used here. A Run that
    froze none (a technical-validation or test Run) is compared with the declared record's
    ``refusal_limit_hz``, and the block says so (``limit.source``). Either way the block is
    recorded only: the Run's quality check is ``main_run``'s limit 16."""

    record, error = _load(declared)
    block: dict[str, Any] = {
        "schema_version": "experiment1_run_display_rates.v1",
        "clock": "computer_clock_converted_to_board_clock",
        "estimator": ESTIMATOR,
        "judged_on": "run_mean_of_verified_windows",
        "declared": None,
        "measured_by_condition": {},
        "reasons": [],
        "verdict": VERDICT_FAIL,
    }
    if error is not None:
        block["measured_by_condition"] = {str(label): _not_measured() for label in CONDITION_LABELS}
        block["reasons"] = [{"reason_code": REASON_INVALID, "condition_hz": None, "text": error}]
        return block
    block["declared"] = _declared_summary(record)
    factor = float(record.factor)
    signed = _finite(signed_limit_hz)
    limit = signed if signed is not None else float(record.refusal_limit_hz)
    block["limit"] = {
        "value_hz": limit,
        "source": SIGNED_LIMIT_SOURCE if signed is not None else DECLARED_LIMIT_SOURCE,
        "recorded_only": True,
    }
    windows: dict[int, list[float]] = {label: [] for label in CONDITION_LABELS}
    digests: set[str] = set()
    for summary in refresh_summaries:
        if summary.get("verification_status") != "verified":
            continue
        measured = _finite(summary.get("measured_rate_hz_headset_clock"))
        try:
            label = int(summary.get("requested_target_rate_hz"))
        except (TypeError, ValueError):
            continue
        if measured is None or label not in windows:
            continue
        windows[label].append(measured)
        if summary.get("declared_rates_digest"):
            digests.add(str(summary["declared_rates_digest"]))
    verdicts = []
    for label in CONDITION_LABELS:
        values = windows[label]
        if not values:
            block["measured_by_condition"][str(label)] = _not_measured()
            verdicts.append(VERDICT_NOT_MEASURED)
            continue
        rate = _rate_for(record, label)
        mean = statistics.fmean(values) / factor
        verdict = VERDICT_FAIL if _beyond_limit(mean - rate, limit) else VERDICT_PASS
        block["measured_by_condition"][str(label)] = {
            "run_mean_hz_converted": round(mean, 6),
            "max_window_dev_hz": round(max(abs(v / factor - rate) for v in values), 6),
            "n_windows": len(values),
            "verdict": verdict,
        }
        verdicts.append(verdict)
        if verdict == VERDICT_FAIL:
            block["reasons"].append({
                "reason_code": REASON_RUN_COMPUTER_CLOCK,
                "condition_hz": label,
                "text": run_text(run_id, mean, label, rate, limit),
            })
    # Windows measured while a different record was in force are named, not hidden.
    block["window_record_digests"] = sorted(digests)
    block["verdict"] = _overall(verdicts)
    return block


def headset_check_declared_rates(
    mean_rates_headset_clock: Mapping[int, Optional[float]], *, declared: Any = None,
) -> dict[str, Any]:
    """The headset response check's ``declared_rate_check`` field: one mean page-frame
    rate per condition (computer clock), converted and judged against the declared
    rate. Never raises."""

    record, error = _load(declared)
    result: dict[str, Any] = {"declared": None, "by_condition": {}, "reasons": [], "verdict": VERDICT_FAIL}
    if error is not None:
        result["reasons"] = [{"reason_code": REASON_INVALID, "condition_hz": None, "text": error}]
        return result
    result["declared"] = _declared_summary(record)
    factor = float(record.factor)
    limit = float(record.refusal_limit_hz)
    verdicts = []
    for label in CONDITION_LABELS:
        rate = _rate_for(record, label)
        measured = _finite(mean_rates_headset_clock.get(label))
        if measured is None:
            result["by_condition"][str(label)] = {
                "measured_rate_hz_headset_clock": None, "measured_rate_hz_board_clock_converted": None,
                "declared_rate_hz": rate, "rate_deviation_hz": None, "verdict": VERDICT_NOT_MEASURED,
            }
            verdicts.append(VERDICT_NOT_MEASURED)
            continue
        converted = measured / factor
        verdict = VERDICT_FAIL if _beyond_limit(converted - rate, limit) else VERDICT_PASS
        result["by_condition"][str(label)] = {
            "measured_rate_hz_headset_clock": round(measured, 6),
            "measured_rate_hz_board_clock_converted": round(converted, 6),
            "declared_rate_hz": rate,
            "rate_deviation_hz": round(converted - rate, 6),
            "verdict": verdict,
        }
        verdicts.append(verdict)
        if verdict == VERDICT_FAIL:
            result["reasons"].append({
                "reason_code": REASON_HEADSET_CHECK,
                "condition_hz": label,
                "text": headset_check_text(converted, label, rate, limit),
            })
    result["verdict"] = _overall(verdicts)
    return result


__all__ = [
    "CONDITION_LABELS",
    "ESTIMATOR",
    "REASON_HEADSET_CHECK",
    "REASON_INVALID",
    "REASON_RUN_COMPUTER_CLOCK",
    "RUN_VERDICTS",
    "WINDOW_FIELDS",
    "emulator_frame_rate_hz",
    "estimate_page_frame_rate",
    "headset_check_declared_rates",
    "invalid_text",
    "load_declared_rates_source",
    "run_display_rates_block",
    "window_measurement",
]
