"""analysis requires slices placed on the computer's clock, and reports the placement for QC.

The source extraction must carry a ``host_placement`` block made by the extraction (policy id
``host_send_times`` basis, a finite latency allowance equal to the one in its source identity). Every Run
of one analysis must have been extracted with the same latency allowance. The placement figures are carried
for reporting only; nothing here excludes an epoch or a Run.
"""

from __future__ import annotations

import math

from .contracts import AnalysisError

PLACEMENT_POLICY_ID = "d98_host_send_time_placement.v1"
PLACEMENT_BASIS = "host_send_times"
D98_PLACEMENT_MISSING_ERROR = "scientific_d98_placement_missing"
D98_ALLOWANCE_INCONSISTENT_ERROR = "scientific_d98_latency_allowance_inconsistent"
LATENCY_ALLOWANCE_STATUS = "decided: D-115 (latency allowance 0 ms; hidden pauses and live-only losses kept as placed, flagged and listed)"
PAUSE_RULE_STATUS = "decided: D-115 (latency allowance 0 ms; hidden pauses and live-only losses kept as placed, flagged and listed)"


def _missing(run_id: str, reason: str) -> AnalysisError:
    return AnalysisError(
        D98_PLACEMENT_MISSING_ERROR,
        f"Run {run_id}: {reason}; re-extract the Run with the current extraction (D-98) before analysis",
    )


def _recorded(block: dict, key: str):
    """The recorded list, or None when an older extraction did not record this key ("not recorded", not "none")."""

    return list(block[key]) if isinstance(block.get(key), list) else None


def require_host_placement(run_id: str, extraction_manifest: dict) -> dict:
    """Return the Run's placement evidence, or fail closed."""

    block = extraction_manifest.get("host_placement")
    if not isinstance(block, dict):
        raise _missing(run_id, "the source extraction has no host_placement block")
    if block.get("basis") != PLACEMENT_BASIS:
        raise _missing(run_id, f"its slices were not placed from the marker send times (basis {block.get('basis')!r})")
    if block.get("policy") != PLACEMENT_POLICY_ID:
        raise _missing(run_id, f"its placement policy is {block.get('policy')!r}, not {PLACEMENT_POLICY_ID}")
    allowance = block.get("latency_allowance_ms")
    recorded = ((extraction_manifest.get("source_identity") or {}).get("slice_placement") or {}).get("latency_allowance_ms")
    if (
        isinstance(allowance, bool) or not isinstance(allowance, (int, float)) or not math.isfinite(float(allowance))
        or isinstance(recorded, bool) or not isinstance(recorded, (int, float)) or float(recorded) != float(allowance)
    ):
        raise _missing(run_id, "its latency allowance is missing, not finite, or differs from the one in its source identity")
    c3 = block.get("c3")
    if not isinstance(c3, dict) or not isinstance(c3.get("tolerance_ms"), (int, float)) or isinstance(c3.get("tolerance_ms"), bool):
        raise _missing(run_id, "its placement record has no C3 readings (c3 with tolerance_ms)")
    if block.get("pause_rule_status") != PAUSE_RULE_STATUS:
        raise _missing(run_id, "its placement record does not state that the hidden-pause rule is open (pause_rule_status)")
    c3_live = block.get("c3_live") or {}
    guard = block.get("guard_consequence") or {}
    return {
        "latency_allowance_ms": float(allowance),
        "latency_allowance_status": LATENCY_ALLOWANCE_STATUS,
        "board_rate_hz_vs_host": block.get("board_rate_hz_vs_host"),
        "anchor_attempts_used": block.get("anchor_attempts_used"),
        "pause_handling": block.get("pause_handling"),
        "pause_rule_status": block.get("pause_rule_status"),
        "c3_tolerance_ms": c3.get("tolerance_ms"),
        # Always empty: a C3a failure refuses the Run at extraction. Listed so the report can say so.
        "c3a_failures": list(c3.get("c3a_failures") or []),
        "live_c3_tolerance_ms": c3_live.get("tolerance_ms"),
        "live_rows_lost_or_pause_in_bracket": list(c3_live.get("rows_lost_or_pause_in_bracket") or []),
        "live_anchor_not_last_attempt": list(c3_live.get("anchor_not_last_attempt") or []),
        # The last epoch of each Run has no next onset frame: no C3b / live C3 reading (None: not recorded).
        "c3b_no_reading_epochs": _recorded(c3, "no_bracket"),
        "live_c3_no_reading_epochs": _recorded(c3_live, "no_bracket"),
        "live_attempts_disagree": _recorded(c3_live, "attempts_disagree"),
        # guard spare after the recorded losses (record only; upper bounds).
        "live_only_row_loss_epochs": _recorded(guard, "live_only_row_loss_epochs"),
        "sd_guard_spare_negative_after_loss": _recorded(guard, "sd_guard_spare_negative_after_loss"),
        "live_guard_spare_negative_after_loss": _recorded(guard, "live_guard_spare_negative_after_loss"),
        "c3a_attempts_disagree": list(c3.get("c3a_attempts_disagree") or []),
        "c3b_epochs_with_pause_in_bracket": list(c3.get("c3b_epochs_with_pause_in_bracket") or []),
    }


def require_one_allowance(evidence: list[dict]) -> None:
    """Every Run of one analysis was extracted with the same latency allowance."""

    values = {item["d98_placement"]["latency_allowance_ms"] for item in evidence if item.get("d98_placement")}
    if len(values) > 1:
        raise AnalysisError(
            D98_ALLOWANCE_INCONSISTENT_ERROR,
            f"The Runs were extracted with different latency allowances ({sorted(values)} ms); "
            "re-extract all Runs with one allowance (D-98)",
        )
