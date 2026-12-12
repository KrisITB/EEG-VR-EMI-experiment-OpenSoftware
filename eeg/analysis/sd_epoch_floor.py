"""the per-condition floor for epochs lost to corrupt SD-card rows.

A condition has 24 planned epochs per Run. An epoch holding two or more
consecutive corrupt card rows is "not evaluable on SD" (the extraction record
says so). A Run still counts when no condition loses more than one of its 24 SD
epochs this way, so a condition cell may rest on 23 SD epochs. If any condition
loses more, the Run does not count and its pair is re-recorded.

This module applies that count and nothing else; it only says which SD epochs
are out. The weighting is decided:
the not-evaluable SD epoch is left out of the SD cell, the component/effect
maps and the SD Run spectrum (``eeg.analysis.run_features``).

the count itself lives in ``eeg.extraction.sd_epoch_floor`` so that Main
QC applies the very same count before a Run is accepted. This module keeps the
analysis error codes and turns missing evidence into an ``AnalysisError``.
"""

from __future__ import annotations

from eeg.extraction.sd_epoch_floor import (
    EVALUABLE,
    MAX_SD_EPOCHS_LOST_PER_CONDITION,
    NOT_EVALUABLE,
    PLANNED_EPOCHS_PER_CONDITION,
    SdEvaluabilityMissing,
    count_sd_epoch_floor,
)

from .contracts import AnalysisError
from .scientific_policy import CONDITIONS

FLOOR_NOT_MET_ERROR = "scientific_sd_epoch_floor_not_met"
D96_EVIDENCE_MISSING_ERROR = "scientific_sd_d96_evidence_missing"
FEATURE_EXTRACTION_MISMATCH_ERROR = "scientific_feature_extraction_digest_mismatch"


def sd_epoch_floor(epochs: list[dict]) -> dict:
    """Count SD epochs lost to corrupt rows per condition and apply the floor."""

    # Fail closed: an extraction made before says nothing about corrupt rows
    # and silence must never read as "no corrupt rows".
    try:
        return count_sd_epoch_floor(epochs, conditions=CONDITIONS)
    except SdEvaluabilityMissing as exc:
        raise AnalysisError(
            D96_EVIDENCE_MISSING_ERROR,
            f"Epoch {exc.sequence_index} carries no D-96 sd_evaluability; "
            "re-extract the Run with the current extraction before analysis",
        ) from exc


__all__ = [
    "D96_EVIDENCE_MISSING_ERROR",
    "EVALUABLE",
    "FEATURE_EXTRACTION_MISMATCH_ERROR",
    "FLOOR_NOT_MET_ERROR",
    "MAX_SD_EPOCHS_LOST_PER_CONDITION",
    "NOT_EVALUABLE",
    "PLANNED_EPOCHS_PER_CONDITION",
    "sd_epoch_floor",
]
