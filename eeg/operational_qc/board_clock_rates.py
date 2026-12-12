"""The headset's display rate on the EEG board clock, judged after card attach (pm256, F).

The declared display rates (lane L1's record, ``eeg.analysis.declared_rates``)
are cycles per *board* second. The Run's board rate against the computer is
measured by the extraction: card rows per host CLOCK_MONOTONIC second over
gap-free intervals, from each marker byte's host send time paired with its card
row (``eeg.extraction.host_placement.board_model``), recorded as
``host_placement.board_rate_hz_vs_host`` (pm258, pm261). Call it R. A card row
is 1/250 board second, so the factor is R / 250 board seconds per computer
second and a rate measured on the computer clock is, on the board clock::

    f_board = f_computer / (R / 250)

the same rule as ``eeg.analysis.declared_rates.board_hz_from_computer`` and
``tools.declared_rates``. The card fit (``primary_fit``) is NEVER used here: it
regresses card rows against the live-stream stamps (8 ms per delivered live
row), so it tracks live-row loss, not the board clock (pm258). A Run without its
own R fails closed by name; neither the fit slope nor the record's factor stands
in for it.

The measured rate of one window is the headset's page-frame least-squares rate
the refresh verification records on each quest_refresh result
(``measured_rate_hz_headset_clock``, lane L2). Per condition the Run mean of
the window rates is judged: ``|mean - declared| > limit`` fails the Run; exactly the limit
passes (pm261), compared at 1 nHz resolution. The largest window deviation is reported, never
judged. **The limit is the signed quality-limits record's** (decision of 2026-11-29, "Put it in
signed record"): ``main_run`` passes the value the Main attempt froze from that record
(``limit_hz``); the declared record supplies the rates only (its own ``refusal_limit_hz`` is kept
in the block as provenance and never judges). No signed limit (a set frozen from a record made
before the limit was kept in it) fails the Run closed, reason ``display_rate_limit_not_signed``.

**Only verified windows count** (E7/M12, as the run-stop block
``vr.declared_rate_check.run_display_rates_block``): a window whose quest_refresh
``verification_status`` is not ``"verified"`` is recorded in the block but never
enters a Run mean.

**A condition that should have been measured and was not FAILS limit 16** (E1/M5/S7),
reason ``headset_rate_not_measured``, naming the condition. "Should have been
measured" is read from the Run's OWN schedule, stored in the block as
``scheduled_conditions``: the distinct conditions of the Run manifest's
``scientific_identity.condition_sequence`` (what the Run was allocated to show).
When a block carries no schedule (a block built by a caller that has none), the
schedule is the set of conditions the Run actually requested from the headset (its
quest_refresh results). So a test or shortened Run that never shows a condition is
not failed for that condition, while a Run that was scheduled to show it and has no
verified measured window for it -- the estimator gave nothing, the window failed
verification, or no refresh result exists -- fails, by name. A block with neither a
schedule nor any refresh request is ``not_evaluated`` (nothing was scheduled).

Two pure functions: ``build_board_clock_display_rates_evidence`` makes the
evidence block QC stores; ``evaluate_board_clock_display_rates`` recomputes the
verdict from that block and the frozen signed limit alone, so the acceptance-time
re-evaluation of stored evidence gives the same bytes even after the declared record is
replaced or the limits are pressed again.
"""

from __future__ import annotations

import math
from typing import Any, Callable, Iterable, Mapping

SCHEMA_VERSION = "experiment1_board_clock_display_rates.v3"
BOARD_CLOCK_RATE_REASON_CODE = "run_rate_off_declared_board_clock"
DECLARED_RATES_INVALID_REASON_CODE = "declared_rates_invalid"
DECLARED_RATES_UNAVAILABLE_REASON_CODE = "declared_rates_unavailable"
NOT_MEASURED_REASON_CODE = "headset_rate_not_measured"
BOARD_RATE_UNAVAILABLE_REASON_CODE = "board_rate_vs_host_unavailable"
#: decision of 2026-11-29: the frozen threshold set carries no signed display-rate limit
DISPLAY_RATE_LIMIT_ABSENT_REASON_CODE = "display_rate_limit_not_signed"
#: where the board rate comes from (stored in the block, never recomputed from a fit)
BOARD_RATE_SOURCE = (
    "extraction host_placement.board_rate_hz_vs_host (eeg.extraction.host_placement.board_model: "
    "card rows per host CLOCK_MONOTONIC second over gap-free intervals); never primary_fit (pm258)"
)
#: card (SD) samples per board second
CARD_SAMPLES_PER_BOARD_SECOND = 250.0
#: the quest_refresh result field holding one window's measured rate (computer clock)
MEASURED_FIELD = "measured_rate_hz_headset_clock"
#: E7/M12: only windows whose quest_refresh verification_status is this count
VERIFIED_STATUS = "verified"
SCHEDULE_SOURCE_RUN = "run_manifest.scientific_identity.condition_sequence"
SCHEDULE_SOURCE_REQUESTS = "quest_refresh_results.requested_target_rate_hz"
CONDITIONS = (72, 80, 90, 120)
#: pm261: exactly the limit passes; only MORE than the limit refuses. The deviation is
#: compared at this many decimals (1 nHz) so float noise from the clock conversion
#: (+-1e-14 Hz) never turns an exact-limit Run into a refusal.
COMPARISON_DECIMALS = 9


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _declared_block(loader: Callable[[], Any] | None) -> tuple[dict | None, str | None, str | None]:
    """``(declared, reason_code, detail)``; never raises."""

    if loader is None:
        return None, DECLARED_RATES_UNAVAILABLE_REASON_CODE, "no declared display-rate loader"
    try:
        record = loader()
    except ImportError as exc:
        return None, DECLARED_RATES_UNAVAILABLE_REASON_CODE, f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001 -- the loader fails closed; QC records why
        return None, DECLARED_RATES_INVALID_REASON_CODE, f"{type(exc).__name__}: {exc}"
    try:
        rates = {str(int(label)): float(rate) for label, rate in dict(record.rates_hz).items()}
        limit = float(record.refusal_limit_hz)
        if sorted(rates, key=int) != [str(c) for c in CONDITIONS] or not all(
            math.isfinite(value) for value in [*rates.values(), limit]
        ) or limit <= 0:
            raise ValueError("rates or limit are not four finite declared rates and a positive limit")
        return {
            "record_id": str(record.record_id),
            "status": str(record.status),
            "record_digest": str(record.record_digest),
            "rates_hz": rates,
            "refusal_limit_hz": limit,
        }, None, None
    except Exception as exc:  # noqa: BLE001
        return None, DECLARED_RATES_INVALID_REASON_CODE, f"{type(exc).__name__}: {exc}"


def build_board_clock_display_rates_evidence(
    *,
    run_id: str,
    quest_refresh_results: Iterable[Mapping[str, Any]],
    board_rate_hz_vs_host: Any,
    declared_loader: Callable[[], Any] | None,
    condition_sequence: Iterable[Any] | None = None,
) -> dict:
    """The evidence block QC stores (inputs and their identity). Never raises.

    ``condition_sequence`` is the Run's own schedule (the manifest's
    ``scientific_identity.condition_sequence``); its distinct conditions are stored as
    ``scheduled_conditions``, the conditions that must each have a verified measured window."""

    declared, reason_code, detail = _declared_block(declared_loader)
    windows = []
    for item in quest_refresh_results or ():
        if not isinstance(item, Mapping):
            continue
        try:
            condition = int(item.get("requested_target_rate_hz"))
        except (TypeError, ValueError):
            continue
        try:
            sequence_index = int(item.get("sequence_index"))
        except (TypeError, ValueError):
            sequence_index = None
        windows.append({
            "sequence_index": sequence_index,
            "condition_hz": condition,
            "measured_rate_hz_computer_clock": _finite(item.get(MEASURED_FIELD)),
            "verification_status": (
                str(item.get("verification_status")) if item.get("verification_status") is not None else None
            ),
        })
    rate = _finite(board_rate_hz_vs_host)
    rate = rate if rate is not None and rate > 0 else None
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": str(run_id),
        "clock": "eeg_board_sample_clock",
        "conversion": "f_board = f_computer / factor, factor = board_rate_hz_vs_host / 250 (board seconds per computer second)",
        "measured_field": MEASURED_FIELD,
        "declared": declared,
        "declared_unavailable": (
            None if declared is not None else {"reason_code": reason_code, "detail": detail}
        ),
        "board_clock": {
            "board_rate_hz_vs_host": rate,
            "factor_board_s_per_computer_s": (rate / CARD_SAMPLES_PER_BOARD_SECOND) if rate is not None else None,
            "source": BOARD_RATE_SOURCE,
        },
        "scheduled_conditions": _schedule(condition_sequence),
        "windows": windows,
    }


def _schedule(condition_sequence: Iterable[Any] | None) -> list[int] | None:
    if condition_sequence is None:
        return None
    out = set()
    for value in condition_sequence:
        try:
            out.add(int(value))
        except (TypeError, ValueError):
            continue
    return sorted(out)


def _not_evaluated(code: str, reason: str) -> dict:
    return {"status": "not_evaluated", "reason_code": code, "reason": reason, "measured_by_condition": {}}


def evaluate_board_clock_display_rates(block: Mapping[str, Any], *, limit_hz: Any) -> dict:
    """Recompute the verdict from the stored block and the signed limit (pure). Never raises.

    ``limit_hz`` is the sixteenth quality limit as the Main attempt froze it from the signed
    quality-limits record; ``None`` (a set frozen from a record made before the limit was kept
    in it) fails closed."""

    from .thresholds import display_rate_limit_refusal

    block = block if isinstance(block, Mapping) else {}
    limit_refusal = display_rate_limit_refusal(limit_hz)
    if limit_refusal is not None:
        return {
            "status": "failed",
            "reason_code": DISPLAY_RATE_LIMIT_ABSENT_REASON_CODE,
            "reason": f"Run {str(block.get('run_id') or '')}: the headset rate cannot be judged. "
            + limit_refusal + " The Run fails quality control.",
            "measured_by_condition": {},
        }
    declared = block.get("declared") if isinstance(block.get("declared"), Mapping) else None
    run_id = str(block.get("run_id") or "")
    if declared is None:
        missing = block.get("declared_unavailable") if isinstance(block.get("declared_unavailable"), Mapping) else {}
        code = str(missing.get("reason_code") or DECLARED_RATES_INVALID_REASON_CODE)
        detail = str(missing.get("detail") or "absent")
        reason = f"The declared display-rate record is missing or invalid: {detail}."
        if code == DECLARED_RATES_UNAVAILABLE_REASON_CODE:
            return _not_evaluated(code, reason)
        return {"status": "failed", "reason_code": code, "reason": reason, "measured_by_condition": {}}
    board = block.get("board_clock") if isinstance(block.get("board_clock"), Mapping) else {}
    rate = _finite(board.get("board_rate_hz_vs_host"))
    if rate is None or rate <= 0:
        # fails closed: never the card fit slope, never the declared record's factor
        return {
            "status": "failed",
            "reason_code": BOARD_RATE_UNAVAILABLE_REASON_CODE,
            "reason": (
                f"Run {run_id}: the board rate against the computer clock (card rows per computer second, "
                "from the marker send times) is not available, so the headset rate cannot be judged on "
                "the board clock. The Run fails quality control."
            ),
            "measured_by_condition": {},
        }
    to_board = CARD_SAMPLES_PER_BOARD_SECOND / rate
    limit = float(limit_hz)
    rows: dict[str, dict] = {}
    failed: list[str] = []
    unmeasured: list[int] = []
    windows = [item for item in block.get("windows") or [] if isinstance(item, Mapping)]
    stored_schedule = block.get("scheduled_conditions")
    if isinstance(stored_schedule, list):
        scheduled = {value for value in stored_schedule if isinstance(value, int) and not isinstance(value, bool)}
        schedule_source = SCHEDULE_SOURCE_RUN
    else:
        scheduled = {item.get("condition_hz") for item in windows}
        schedule_source = SCHEDULE_SOURCE_REQUESTS
    scheduled &= set(CONDITIONS)
    if not scheduled:
        return _not_evaluated(
            NOT_MEASURED_REASON_CODE,
            "The Run scheduled no headset condition, so it was not judged on the board clock.",
        )
    for condition in CONDITIONS:
        label = str(condition)
        target = float(declared["rates_hz"][label])
        measured = [
            float(item["measured_rate_hz_computer_clock"]) * to_board
            for item in windows
            if item.get("condition_hz") == condition
            and item.get("verification_status") == VERIFIED_STATUS
            and _finite(item.get("measured_rate_hz_computer_clock")) is not None
        ]
        if not measured:
            if condition in scheduled:
                unmeasured.append(condition)
            continue
        mean = math.fsum(measured) / len(measured)
        deviation = mean - target
        within = round(abs(deviation), COMPARISON_DECIMALS) <= limit
        rows[label] = {
            "declared_hz": target,
            "run_mean_hz_board": mean,
            "deviation_hz": deviation,
            "max_window_dev_hz": max(abs(value - target) for value in measured),
            "n_windows": len(measured),
            "limit_hz": limit,
            "verdict": "passed" if within else "failed",
        }
        if not within:
            failed.append(
                f"Run {run_id}: on the board clock the headset ran at {mean:.3f} Hz at {condition} Hz; "
                f"declared {target:.3f} Hz, limit {limit:g} Hz. The Run fails quality control."
            )
    missing_text = [
        f"Run {run_id}: the headset rate at the {condition} Hz setting has no verified measured window, "
        "so it cannot be judged on the board clock. The Run fails quality control."
        for condition in unmeasured
    ]
    extra = {"scheduled_conditions": sorted(scheduled), "schedule_source": schedule_source,
             "unmeasured_conditions": unmeasured}
    if failed or unmeasured:
        return {
            "status": "failed",
            "reason_code": BOARD_CLOCK_RATE_REASON_CODE if failed else NOT_MEASURED_REASON_CODE,
            "reason_codes": ([BOARD_CLOCK_RATE_REASON_CODE] if failed else [])
            + ([NOT_MEASURED_REASON_CODE] if unmeasured else []),
            "reason": " ".join(failed + missing_text),
            "measured_by_condition": rows,
            **extra,
        }
    return {"status": "passed", "reason_code": None, "reason": None, "measured_by_condition": rows, **extra}


__all__ = [
    "BOARD_CLOCK_RATE_REASON_CODE",
    "BOARD_RATE_UNAVAILABLE_REASON_CODE",
    "DISPLAY_RATE_LIMIT_ABSENT_REASON_CODE",
    "CARD_SAMPLES_PER_BOARD_SECOND",
    "MEASURED_FIELD",
    "NOT_MEASURED_REASON_CODE",
    "SCHEMA_VERSION",
    "VERIFIED_STATUS",
    "build_board_clock_display_rates_evidence",
    "evaluate_board_clock_display_rates",
]
