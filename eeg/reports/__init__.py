"""Self-contained Experiment 1 scientific-report API."""

from .contracts import (
    OrdinaryReportConfig,
    OrdinaryReportResultRef,
    ReportError,
)
from .artifacts import resolve_report_artifact
from .ordinary import (
    generate_ordinary_report,
    get_ordinary_report,
    list_ordinary_reports,
    list_ordinary_analyses,
    verify_ordinary_report,
)
from .review_package import publish_review_package

__all__ = [
    "OrdinaryReportConfig",
    "OrdinaryReportResultRef",
    "ReportError",
    "generate_ordinary_report",
    "get_ordinary_report",
    "list_ordinary_reports",
    "list_ordinary_analyses",
    "publish_review_package",
    "resolve_report_artifact",
    "verify_ordinary_report",
]
