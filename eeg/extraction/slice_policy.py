"""retained-slice policy: fixed length from condition start.

(operator) each retained slice starts at its
condition's start and is exactly 2,500 SD and 1,250 live samples (the
preregistered 10-second slice). The host's CONDITION_END time is never used to
cut a slice. A slice whose last sample reaches past CONDITION_END plus the
same-rate guard rule: a slice fails loudly when less than
``FILTER_ISOLATION_CONTEXT_S`` of same-rate white follows its last sample
before the next refresh-rate or screen change (time taken from the recorded
guard evidence); any slice whose last sample reaches past CONDITION_END at all
is reported with the overlap in milliseconds. No sample is padded, copied, interpolated or shifted, with one narrow
exception: a card row the exact corrupt-row detector flags (``sd_corrupt_rows``)
is replaced by linear interpolation on the affected chip's channels only, and every such
repair is listed in the extraction record. Nothing else is ever repaired.
"""

from __future__ import annotations

from eeg.contracts.timing import FILTER_ISOLATION_CONTEXT_S

from .contracts import ExtractionError

RETAINED_SD_SAMPLES = 2500
RETAINED_LIVE_SAMPLES = 1250
SLICE_POLICY_ID = "d76_condition_start_fixed_length.v1"
SLICE_GUARD_SHORTFALL_ERROR = "slice_guard_shortfall"
SLICE_GUARD_EVIDENCE_MISSING_ERROR = "slice_guard_evidence_missing"
SD_SLICE_OUTSIDE_STRETCH_ERROR = "sd_slice_outside_fit_stretch"
#: The SD overlap is computed through the fitted line, not from host timestamps.
SD_OVERLAP_BASIS = "fitted line; estimate within the fit's maximum marker residual"
LIVE_OVERLAP_BASIS = "host timestamps of the live samples"


def ended_overlap(last_sample_time: float, ended_time: float) -> dict:
    """How far the slice's last included sample lies past CONDITION_END.

    A sample at exactly CONDITION_END already lies past it (the old half-open
    host interval excluded it), so ``past_ended`` is ``>=``.
    """

    margin_s = float(last_sample_time) - float(ended_time)
    return {
        "last_sample_time": float(last_sample_time),
        "ended_time": float(ended_time),
        "past_ended": margin_s >= 0.0,
        "overlap_ms": max(0.0, margin_s * 1000.0),
    }


def enforce_condition_guard(boundary: dict, selection: dict, *, source: str) -> dict | None:
    """Fail loudly when less than the guard follows a slice before the next change.

    The slice's last sample plus ``FILTER_ISOLATION_CONTEXT_S`` must be at or
    before ``boundary["next_change_time"]``, the time (host LSL clock) of the
    next refresh-rate or screen change, taken from the recorded guard evidence.
    Returns the spare in ms (and the evidence source) for the summary report.
    """

    if selection.get("status") != "selected" or selection.get("last_sample_time") is None:
        return None
    next_change = boundary.get("next_change_time")
    if next_change is None:
        raise ExtractionError(
            SLICE_GUARD_EVIDENCE_MISSING_ERROR,
            (
                f"{source} slice for sequence {boundary.get('sequence_index')}: no recorded "
                "next refresh/screen-change time, so the 1.5 s same-rate guard after the "
                "slice cannot be proved (D-76 b)"
            ),
            details={"sequence_index": boundary.get("sequence_index"), "source": source},
        )
    last = float(selection["last_sample_time"])
    spare_ms = (float(next_change) - last - FILTER_ISOLATION_CONTEXT_S) * 1000.0
    next_change_source = boundary.get("next_change_source")
    if spare_ms < 0.0:
        raise ExtractionError(
            SLICE_GUARD_SHORTFALL_ERROR,
            (
                f"{source} slice for sequence {boundary.get('sequence_index')} leaves only "
                f"{(float(next_change) - last) * 1000.0:.3f} ms of same-rate white after its last "
                f"sample before the next change; {FILTER_ISOLATION_CONTEXT_S * 1000.0:.0f} ms is "
                f"required, short by {-spare_ms:.3f} ms (D-76 b; change time from {next_change_source})"
            ),
            details={
                "sequence_index": boundary.get("sequence_index"),
                "source": source,
                "shortfall_ms": -spare_ms,
                "guard_ms": FILTER_ISOLATION_CONTEXT_S * 1000.0,
                "last_sample_time": last,
                "next_change_time": float(next_change),
                "next_change_source": next_change_source,
                "overlap_ms": selection.get("overlap_ms"),
            },
        )
    return {"guard_spare_ms": spare_ms, "next_change_time": float(next_change), "next_change_source": next_change_source}
