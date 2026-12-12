"""Phase 7B content-addressed diagnostic scientific analysis."""

from .contracts import (
    AnalysisConfig,
    AnalysisError,
    OrdinaryAnalysisResultRef,
    OrdinaryRunFeatureRef,
)
from .run_features import build_ordinary_run_features, verify_ordinary_run_features
from .scientific_policy import SCIENTIFIC_ANALYSIS_POLICY_ID
from .scientific_service import (
    analyze_ordinary_experiment,
    get_ordinary_analysis,
    verify_ordinary_analysis,
)

__all__ = [
    "AnalysisConfig", "AnalysisError",
    "OrdinaryAnalysisResultRef", "OrdinaryRunFeatureRef",
    "SCIENTIFIC_ANALYSIS_POLICY_ID",
    "analyze_ordinary_experiment", "build_ordinary_run_features",
    "get_ordinary_analysis", "verify_ordinary_analysis",
    "verify_ordinary_run_features",
]
