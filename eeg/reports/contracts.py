"""Current Experiment 1 scientific-report public contracts."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable


ORDINARY_REPORT_POLICY_ID = "experiment1_scientific_report_policy.v7"
REPORT_POLICY_ID = ORDINARY_REPORT_POLICY_ID
SUPPORTED_REPORT_POLICY_IDS = frozenset({ORDINARY_REPORT_POLICY_ID})
ORDINARY_REPORT_SCHEMA = "experiment1_report_manifest.v4"
ORDINARY_REPORT_FILENAME = "report_manifest.json"
ORDINARY_REPORT_CONFIG_ID = "experiment1_scientific_report.v7"
ORDINARY_REPORT_RENDERER_ID = "experiment1_scientific_report_renderer.v7"
PDF_EXPORT_POLICY_ID = "experiment1_html_chromium_pdf_export.v1"
# Must equal eeg.analysis.contracts.LEAVE_ONE_OUT_SCHEMA_VERSION (reports read saved
# output and do not import the analysis stage; a test pins the two together).
LEAVE_ONE_OUT_SCHEMA_VERSION = "experiment1_run_level_leave_one_run_out.v2"
SUPPORTED_ORDINARY_REPORT_CONFIG_IDS = frozenset({ORDINARY_REPORT_CONFIG_ID})
SUPPORTED_ORDINARY_RENDERER_IDS = frozenset({ORDINARY_REPORT_RENDERER_ID})


def leave_one_out_older_schema(artifact: object) -> str | None:
    """Name the older schema of a saved leave-one-Run-out artifact, else ``None``."""

    if not isinstance(artifact, dict) or not artifact:
        return None
    found = artifact.get("schema_version")
    if found == LEAVE_ONE_OUT_SCHEMA_VERSION:
        return None
    return str(found) if found else "unversioned"


class ReportError(RuntimeError):
    """Structured fail-closed reporting error."""

    def __init__(self, code: str, message: str, *, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"reason_code": self.code, "message": self.message, "details": self.details}


# R18-04 (REVIEW_2026-09-18_SYNTHETIC_REPORTS.md) the diagnostic
# summary must state a stage's outcome using exactly one of these four words,
# and never pair a "failed" status with a sentence that asserts success. The
# canonical defect site for this finding is `eeg/testing/operator_catalog.py`
# (-owned, outside `eeg/reports/**`); this contract is published
# here so any report-facing status text -- and, eventually, that module --
# can validate against one shared vocabulary rather than each inventing its
# own words for "we don't know" versus "it broke".
DIAGNOSTIC_STATUS_VALUES = frozenset({"passed", "failed", "not_verified", "not_run"})

_STATUS_SUCCESS_MARKERS = (
    "were produced", "was produced", "verified", "succeeded", " passed",
)


def assert_valid_diagnostic_status(status: object, *, context: str = "") -> str:
    """Reject any diagnostic-stage status outside the exact four-word
    vocabulary (`passed` / `failed` / `not_verified` / `not_run`)."""

    prefix = f"{context}: " if context else ""
    if status not in DIAGNOSTIC_STATUS_VALUES:
        raise ReportError(
            "diagnostic_status_vocabulary_violation",
            f"{prefix}status must be exactly one of "
            f"{sorted(DIAGNOSTIC_STATUS_VALUES)}, got {status!r}",
        )
    return status


def assert_status_message_not_self_contradictory(
    status: object, message: str, *, context: str = ""
) -> None:
    """R18-04 guard: a diagnostic stage marked ``failed`` must never carry a
    message that asserts the same stage succeeded (e.g. "... were produced",
    "... verified") in the same breath. Raises before such a pair can reach a
    printed diagnostic summary."""

    assert_valid_diagnostic_status(status, context=context)
    prefix = f"{context}: " if context else ""
    lowered = str(message).casefold()
    if status == "failed" and any(
        marker in lowered for marker in _STATUS_SUCCESS_MARKERS
    ):
        raise ReportError(
            "diagnostic_status_self_contradiction",
            f"{prefix}status is 'failed' but the message asserts success: "
            f"{message!r}",
        )


@dataclass(frozen=True)
class OrdinaryReportConfig:
    data_root: str | Path = "data"
    report_config_id: str = ORDINARY_REPORT_CONFIG_ID
    renderer_id: str = ORDINARY_REPORT_RENDERER_ID
    repeats_report_id: str | None = None
    include_pdf: bool = False

    def validate(self) -> None:
        if self.report_config_id not in SUPPORTED_ORDINARY_REPORT_CONFIG_IDS:
            raise ValueError(
                f"Unsupported ordinary report configuration: {self.report_config_id}"
            )
        if self.renderer_id not in SUPPORTED_ORDINARY_RENDERER_IDS:
            raise ValueError(
                f"Unsupported ordinary report renderer: {self.renderer_id}"
            )
        if self.repeats_report_id is not None:
            _ordinary_id(self.repeats_report_id, "repeats_report_id", "report")
        if not isinstance(self.include_pdf, bool):
            raise ValueError("include_pdf must be boolean")


def _ordinary_id(value: str, field: str, prefix: str) -> str:
    import re

    pattern = rf"{prefix}_[0-9]{{8}}_[0-9]{{3}}"
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        raise ValueError(f"{field} must match {pattern}")
    return value


def ordinary_analysis_id(value: str) -> str:
    return _ordinary_id(value, "analysis_id", "analysis")


def ordinary_report_id(value: str) -> str:
    return _ordinary_id(value, "report_id", "report")


@dataclass(frozen=True)
class OrdinaryReportResultRef:
    report_id: str
    analysis_id: str
    path: str
    execution_status: str
    available_formats: tuple[str, ...]
    figure_files: tuple[str, ...]
    warnings: tuple[dict, ...]
    errors: tuple[dict, ...]
    outcome: str


ProgressCallback = Callable[[dict], None]


