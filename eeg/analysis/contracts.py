"""Versioned Phase 7B contracts and result-state vocabulary."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable


PROCESSING_POLICY_ID = "experiment1_continuous_full_10s_processing.v5"
WELCH_POLICY_ID = "phase7b_welch_full_10s_four_segment.v2"
TARGET_POLICY_ID = "experiment1_h1_h3_path_aligned_targets.v1"
TIMING_POLICY_ID = "elapsed_retained_midpoint_centering.v1"
MODEL_POLICY_ID = "phase7b_mixedlm_run_nested_epoch.v1"
COLLISION_POLICY_ID = "phase7b_collision_h1_h10.v1"
ANALYSIS_STORAGE_SCHEMA = "phase7b_numpy_jsonl.v1"
# Data format of leave_one_run_out_primary.v2.json.  v2: per-recording omissions
# (``omissions_by_recording``, ``omission_count_by_recording``); v1 had one
# ``omissions`` list.  A data-format bump only; the influence POLICY id
# (scientific_policy.INFLUENCE_POLICY_ID) is versioned separately (v5 policy: .v3).
LEAVE_ONE_OUT_SCHEMA_VERSION = "experiment1_run_level_leave_one_run_out.v2"


class AnalysisError(RuntimeError):
    def __init__(self, code: str, message: str, *, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"reason_code": self.code, "message": str(self), "details": self.details}


@dataclass(frozen=True)
class AnalysisConfig:
    data_root: Path = Path("data")
    # Default is the current policy, v6 (v4 =; v5 = corrected HL / leave-one-out wording; v6 = ANOVA/Friedman ids).
    # This is a plain literal, not an import of
    # ``eeg.analysis.scientific_policy.SCIENTIFIC_ANALYSIS_POLICY_ID``,
    # because that module transitively imports this one
    # (``scientific_policy`` -> ``run_order_dependence`` -> ``contracts``);
    # keep this literal in sync with that constant by hand.
    analysis_policy_id: str = "experiment1_run_level_primary_analysis.v8"


@dataclass(frozen=True)
class OrdinaryRunFeatureRef:
    run_feature_id: str
    run_id: str
    attempt_id: str
    path: str
    feature_config_id: str
    outcome: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class OrdinaryAnalysisResultRef:
    analysis_id: str
    dataset_id: str
    path: str
    outcome: str
    scientific_purpose: str

    def to_dict(self) -> dict:
        return asdict(self)


ProgressCallback = Callable[[dict], None]
