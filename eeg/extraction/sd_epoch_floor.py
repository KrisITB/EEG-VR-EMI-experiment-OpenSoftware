"""the per-condition count of epochs lost to corrupt SD-card rows.

A condition has 24 planned epochs per Run. An epoch holding two or more
consecutive corrupt card rows is "not evaluable on SD". A Run still counts when
no condition loses more than one of its 24 SD epochs this way. If any condition
loses more, the Run does not count and its pair is re-recorded.

This module holds the count and nothing else, so that Main QC and the
analysis apply the same count: Main QC reads it before acceptance, the analysis
reads it again when it loads its inputs (``eeg.analysis.sd_epoch_floor``). No
number here is new; the values are 's.
"""

from __future__ import annotations

CONDITIONS_HZ = (72, 80, 90, 120)
PLANNED_EPOCHS_PER_CONDITION = 24
MAX_SD_EPOCHS_LOST_PER_CONDITION = 1
EVALUABLE = "evaluable"
NOT_EVALUABLE = "not_evaluable_on_sd"


class SdEvaluabilityMissing(ValueError):
    """An epoch carries no ``sd_evaluability``; silence never reads as "no corrupt rows"."""

    def __init__(self, sequence_index) -> None:
        super().__init__(f"Epoch {sequence_index} carries no D-96 sd_evaluability")
        self.sequence_index = sequence_index


def count_sd_epoch_floor(epochs: list[dict], *, conditions=CONDITIONS_HZ) -> dict:
    """Count SD epochs lost to corrupt rows per condition and apply the floor.

    Each epoch needs ``sequence_index``, ``condition_hz`` and ``sd.sd_evaluability``.
    """

    for row in epochs:
        if (row.get("sd") or {}).get("sd_evaluability") not in {EVALUABLE, NOT_EVALUABLE}:
            raise SdEvaluabilityMissing(row.get("sequence_index"))
    per_condition = {}
    excluded: list[int] = []
    for condition in conditions:
        rows = [row for row in epochs if int(row["condition_hz"]) == condition]
        lost = sorted(
            int(row["sequence_index"]) for row in rows
            if (row.get("sd") or {}).get("sd_evaluability") == NOT_EVALUABLE
        )
        excluded.extend(lost)
        per_condition[str(condition)] = {
            "planned": len(rows),
            "sd_epochs_lost": len(lost),
            "sd_epochs_used": len(rows) - len(lost),
            "lost_sequence_indices": lost,
            "within_floor": len(lost) <= MAX_SD_EPOCHS_LOST_PER_CONDITION,
        }
    counts = all(item["within_floor"] for item in per_condition.values())
    return {
        "run_counts": counts,
        "verdict": "run_counts" if counts else "re_record_pair",
        "max_sd_epochs_lost_per_condition": MAX_SD_EPOCHS_LOST_PER_CONDITION,
        "sd_not_evaluable_sequence_indices": sorted(excluded),
        "per_condition": per_condition,
    }
