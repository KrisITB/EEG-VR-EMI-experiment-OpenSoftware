"""Versioned contracts for the independent research-data export stage."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Mapping


EXPORT_POLICY_ID = "experiment1_interoperable_research_export.v1"
REQUEST_SCHEMA = "research_export_request.v1"
MANIFEST_SCHEMA = "research_export_manifest.v2"
SOURCE_MAP_SCHEMA = "research_export_source_map.v2"
VERIFICATION_SCHEMA = "research_export_verification.v1"
RELEASE_METADATA_SCHEMA = "research_export_release_metadata.v1"
SEAL_SCHEMA = "research_export_seal.v1"
DiskCapacityProvider = Callable[[Path], int]


class EvidenceClass(str, Enum):
    MAIN_EXPERIMENT = "MAIN_EXPERIMENT"
    PIPELINE_TEST_SYNTHETIC = "PIPELINE_TEST_SYNTHETIC"
    TECHNICAL_VALIDATION_QC = "TECHNICAL_VALIDATION_QC"


class ExportProfile(str, Enum):
    ANALYSIS_READY = "experiment1_export_analysis_ready.v1"
    FULL_REPRODUCTION = "experiment1_export_full_reproduction.v1"
    SYNTHETIC_VALIDATION = "experiment1_export_synthetic_validation.v1"
    TECHNICAL_VALIDATION_QC = "experiment1_export_technical_validation_qc.v1"


SYNTHETIC_WARNING = (
    "Synthetic data — software validation only\n\n"
    "This output tests mathematical and software recovery.\n"
    "It is not empirical experiment evidence."
)

PROFILE_EVIDENCE_CLASSES = {
    ExportProfile.ANALYSIS_READY: {
        EvidenceClass.MAIN_EXPERIMENT, EvidenceClass.PIPELINE_TEST_SYNTHETIC,
    },
    ExportProfile.FULL_REPRODUCTION: {
        EvidenceClass.MAIN_EXPERIMENT, EvidenceClass.PIPELINE_TEST_SYNTHETIC,
    },
    ExportProfile.SYNTHETIC_VALIDATION: {EvidenceClass.PIPELINE_TEST_SYNTHETIC},
    ExportProfile.TECHNICAL_VALIDATION_QC: {EvidenceClass.TECHNICAL_VALIDATION_QC},
}

SCIENTIFIC_SOURCE_KINDS = {
    "experiment_extraction", "run_features", "analysis", "report",
}


D84_SOURCE_TYPE = "technical_validation_campaign"
D84_EXPORT_BLOCKED_MESSAGE = (
    "This is a D-84 pipeline-test dataset built from a technical-validation campaign "
    "(real recordings, not a result, never cited, never joined to Main). It cannot be "
    "exported as research data, and is not 'Synthetic data' either."
)


def block_d84_export(source_type: object) -> None:
    """Refuse export of anything derived from a technical-validation campaign."""

    if source_type == D84_SOURCE_TYPE:
        raise ResearchExportError("d84_pipeline_test_export_blocked", D84_EXPORT_BLOCKED_MESSAGE)


class ResearchExportError(RuntimeError):
    def __init__(self, code: str, message: str, *, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"reason_code": self.code, "message": str(self), "details": self.details}


@dataclass(frozen=True)
class OrdinaryExportSourceRef:
    """Explicit ordinary source identity; storage paths are resolved server-side."""

    source_kind: str
    scientific_purpose: str
    run_id: str | None = None
    attempt_id: str | None = None
    dataset_id: str | None = None
    analysis_id: str | None = None
    report_id: str | None = None

    @property
    def publication_id(self) -> str:
        values = {
            "run": self.run_id,
            "dataset": self.dataset_id,
            "analysis": self.analysis_id,
            "report": self.report_id,
        }
        return str(values.get(self.source_kind) or "")

    def to_dict(self, *, include_path: bool = True) -> dict:
        del include_path
        return {
            key: value for key, value in asdict(self).items()
            if value is not None
        }

    def validate(self) -> None:
        if self.source_kind not in {"run", "dataset", "analysis", "report"}:
            raise ResearchExportError("source_reference_incomplete", "Ordinary source kind is unsupported")
        if not self.publication_id or Path(self.publication_id).name != self.publication_id:
            raise ResearchExportError("source_reference_incomplete", "Ordinary source requires one safe explicit ID")
        if self.source_kind == "run" and (
            not self.attempt_id or Path(self.attempt_id).name != self.attempt_id
        ):
            raise ResearchExportError("source_reference_incomplete", "Run source requires an explicit safe attempt_id")
        expected = {
            "run": {"run_id", "attempt_id"}, "dataset": {"dataset_id"},
            "analysis": {"analysis_id"}, "report": {"report_id"},
        }[self.source_kind]
        present = {
            key for key in ("run_id", "attempt_id", "dataset_id", "analysis_id", "report_id")
            if getattr(self, key) is not None
        }
        if present != expected:
            raise ResearchExportError("source_reference_incomplete", "Ordinary source contains ambiguous IDs")


@dataclass(frozen=True)
class ResearchExportRequest:
    evidence_class: EvidenceClass
    profile: ExportProfile
    sources: tuple[OrdinaryExportSourceRef, ...]
    formats: tuple[str, ...] = ("csv", "spss", "matlab", "osf")
    include_raw_evidence: bool = False
    include_report: bool = False
    include_safe_code_archive: bool = False
    privacy_review_status: str = "investigator_required"
    release_metadata_status: str = "investigator_required"
    license_status: str = "investigator_required"
    study_phase: str = "technical_validation"
    archive_part_threshold_bytes: int | None = None
    schema_version: str = REQUEST_SCHEMA

    def validate(self) -> None:
        if self.schema_version != REQUEST_SCHEMA:
            raise ResearchExportError("unsupported_request_schema", "Unsupported research export request schema")
        if self.evidence_class not in PROFILE_EVIDENCE_CLASSES[self.profile]:
            raise ResearchExportError("profile_evidence_class_mismatch", "The selected profile cannot contain this evidence class")
        if not self.sources:
            raise ResearchExportError("source_reference_required", "At least one explicit source is required")
        for source in self.sources:
            source.validate()
        purposes = {source.scientific_purpose for source in self.sources}
        expected = {
            EvidenceClass.MAIN_EXPERIMENT: {"MAIN_EXPERIMENT"},
            EvidenceClass.PIPELINE_TEST_SYNTHETIC: {"PIPELINE_TEST", "PIPELINE_TEST_SYNTHETIC"},
            EvidenceClass.TECHNICAL_VALIDATION_QC: {"TECHNICAL_VALIDATION"},
        }[self.evidence_class]
        if not purposes.issubset(expected):
            raise ResearchExportError(
                "evidence_class_mixing_blocked",
                "All sources must belong to the package evidence class",
                details={"observed_purposes": sorted(purposes)},
            )
        kinds = {source.source_kind for source in self.sources}
        if self.evidence_class is EvidenceClass.TECHNICAL_VALIDATION_QC:
            prohibited = sorted(kinds & SCIENTIFIC_SOURCE_KINDS)
            if prohibited:
                raise ResearchExportError(
                    "technical_validation_scientific_output_blocked",
                    "Technical-validation packages cannot consume scientific output publications",
                    details={"prohibited_source_kinds": prohibited},
                )
        if self.evidence_class is EvidenceClass.MAIN_EXPERIMENT and kinds & SCIENTIFIC_SOURCE_KINDS:
            if self.study_phase != "analysis_unlocked":
                raise ResearchExportError(
                    "main_analysis_unlock_required",
                    "MAIN_EXPERIMENT scientific exports require study phase analysis_unlocked",
                )
        allowed_formats = {"csv", "spss", "matlab", "osf", "code", "report", "raw"}
        if not self.formats or set(self.formats) - allowed_formats:
            raise ResearchExportError("unsupported_export_format", "The request contains an unsupported export format")
        if self.profile is ExportProfile.SYNTHETIC_VALIDATION and self.evidence_class is not EvidenceClass.PIPELINE_TEST_SYNTHETIC:
            raise ResearchExportError("synthetic_profile_requires_synthetic_source", "Synthetic validation requires synthetic sources")
        if self.archive_part_threshold_bytes is not None and self.archive_part_threshold_bytes < 1:
            raise ResearchExportError("invalid_archive_threshold", "Archive part threshold must be positive")

@dataclass(frozen=True)
class ResearchExportConfig:
    source_data_root: Path
    output_root: Path
    production_data_root: Path | None = None
    repository_root: Path | None = None
    safety_reserve_bytes: int = 10 * 1024**3
    disk_capacity_provider: DiskCapacityProvider | None = field(
        default=None,
        compare=False,
        repr=False,
    )
    sorting_policy_id: str = "experiment1_export_stable_sorting.v1"
    float_serialization_policy_id: str = "python_float64_round_trip_repr.v1"


@dataclass(frozen=True)
class ResearchExportResult:
    export_id: str
    path: str
    outcome: str
    evidence_class: str
    profile: str
    verification_status: str

    def to_dict(self) -> dict:
        return asdict(self)


ProgressCallback = Callable[[dict], None]


def source_refs(values: Mapping[str, Mapping] | list[Mapping]) -> tuple[OrdinaryExportSourceRef, ...]:
    rows = values.values() if isinstance(values, Mapping) else values
    return tuple(OrdinaryExportSourceRef(**dict(row)) for row in rows)
