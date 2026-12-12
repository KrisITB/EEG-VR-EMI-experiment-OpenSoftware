"""Independently callable wrappers around ordinary pipeline stage services."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from eeg.analysis import (
    SCIENTIFIC_ANALYSIS_POLICY_ID,
    AnalysisConfig,
    AnalysisError,
    analyze_ordinary_experiment,
)
from eeg.analysis.run_features import build_ordinary_run_features
from eeg.extraction import (
    ExtractionError,
    RunExtractionConfig,
    create_pipeline_test_experiment_dataset,
    extract_ordinary_pipeline_test_run,
    extract_technical_validation_run_as_pipeline_test,
    extract_ordinary_run,
    create_experiment_dataset,
    verify_ordinary_run_extraction,
)
from eeg.reports import (
    OrdinaryReportConfig,
    ReportError,
    generate_ordinary_report,
)
from eeg.research_export import (
    EvidenceClass,
    ExportProfile,
    ResearchExportConfig,
    ResearchExportError,
    ResearchExportRequest,
    create_research_export,
    source_refs,
)


class StageStatus(str, Enum):
    COMPLETED = "completed"
    BLOCKED = "blocked"
    FAILED = "failed"
    NOT_APPLICABLE = "not_applicable"


STAGE_ORDER = (
    "generate_synthetic_source",
    "acquire_evidence",
    "finalize_run",
    "extract_run",
    "build_run_features",
    "build_experiment_extraction",
    "run_scientific_analysis",
    "generate_report",
    "generate_research_data_export",
)


@dataclass(frozen=True)
class StageExecutionResult:
    stage: str
    status: StageStatus
    exact_upstream_identity: dict[str, Any]
    output_ref: dict[str, Any] | None = None
    reason_code: str | None = None
    message: str | None = None
    report_only_saved_artifacts: bool | None = None
    downstream_stages_run: tuple[str, ...] = ()
    schema_version: str = "independent_pipeline_stage_result.v1"

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["status"] = self.status.value
        result["downstream_stages_run"] = list(self.downstream_stages_run)
        return result


class IndependentPipelineStages:
    """Execute one downstream stage from an explicit upstream reference."""

    def __init__(self, data_root: str | Path):
        self.data_root = Path(data_root)

    def _planned_run_count(self, upstream: Mapping[str, Any], options: Mapping[str, Any]) -> int | None:
        """The planned Run count: named by the caller, else the one the campaign recorded when it was created
        (None: the configured study count)."""

        named = upstream.get("slot_count") or options.get("slot_count")
        from eeg.campaign import recorded_run_count

        recorded = recorded_run_count(
            self.data_root, upstream.get("campaign_id") or options.get("campaign_id")
        )
        if named and recorded is not None and int(named) != recorded:
            # A named count never overrides what the campaign planned: a stopped campaign cannot be passed off as complete.
            raise ExtractionError(
                "scientific_scope_invalid",
                f"The named Run count {named} differs from the {recorded} Runs the campaign planned",
            )
        return named or recorded

    @staticmethod
    def catalog() -> dict[str, Any]:
        return {
            "schema_version": "independent_pipeline_stage_catalog.v1",
            "stages": list(STAGE_ORDER),
            "statuses": [status.value for status in StageStatus],
            "exact_upstream_required": list(STAGE_ORDER[1:]),
            "no_upstream_stage": "generate_synthetic_source",
            "full_synthetic_campaign_role": "convenience_orchestrator_over_same_stage_services",
            "report_only_iteration": True,
            "report_only_saved_artifacts": True,
        }

    @staticmethod
    def _status(outcome: str) -> StageStatus:
        del outcome
        return StageStatus.COMPLETED

    @staticmethod
    def _blocked(stage: str, upstream: Mapping[str, Any], exc: Exception) -> StageExecutionResult:
        return StageExecutionResult(
            stage, StageStatus.BLOCKED, dict(upstream),
            reason_code=str(getattr(exc, "code", "invalid_exact_upstream")),
            message=str(exc),
            report_only_saved_artifacts=stage == "generate_report",
        )

    def execute(
        self, stage: str, upstream_ref: Mapping[str, Any],
        config: Mapping[str, Any] | None = None,
    ) -> StageExecutionResult:
        name = str(stage)
        upstream = dict(upstream_ref)
        options = dict(config or {})
        if name not in STAGE_ORDER:
            return StageExecutionResult(
                name, StageStatus.NOT_APPLICABLE, upstream,
                reason_code="unknown_stage", message="Unknown independent pipeline stage",
            )
        try:
            if name in {
                "generate_synthetic_source", "acquire_evidence", "finalize_run",
            }:
                return StageExecutionResult(
                    name, StageStatus.NOT_APPLICABLE, upstream,
                    reason_code="stage_executor_required",
                    message=(
                        "This boundary requires its dedicated source, acquisition, or "
                        "finalization executor; no adjacent stage is run implicitly."
                    ),
                )
            if name == "extract_run":
                if {"run_id", "attempt_id"}.issubset(upstream) and "bundle_revision_id" not in upstream:
                    extraction_config = RunExtractionConfig(
                        data_root=self.data_root,
                        extraction_config_id=str(
                            upstream.get("extraction_config_id")
                            or options.get("extraction_config_id")
                            or "experiment1_continuous_primary_v2"
                        ),
                    )
                    if (
                        upstream.get("purpose") == "PIPELINE_TEST"
                        and upstream.get("source") == "technical_validation"
                    ):
                        # a technical-validation recording read in pipeline-test mode.
                        result = extract_technical_validation_run_as_pipeline_test(
                            str(upstream["run_id"]),
                            str(upstream["attempt_id"]),
                            str(upstream.get("campaign_context") or ""),
                            extraction_config,
                            regenerate=bool(options.get("regenerate", False)),
                            campaign_id=upstream.get("campaign_id") or options.get("campaign_id"),
                            # The campaign's planned Run count when known (6-Run campaign); None is the study count.
                            slot_count=self._planned_run_count(upstream, options),
                        )
                    elif upstream.get("purpose") == "PIPELINE_TEST":
                        result = extract_ordinary_pipeline_test_run(
                            str(upstream["run_id"]),
                            str(upstream["attempt_id"]),
                            str(upstream.get("campaign_context") or ""),
                            extraction_config,
                            regenerate=bool(options.get("regenerate", False)),
                        )
                    else:
                        result = extract_ordinary_run(
                            str(upstream["run_id"]),
                            str(upstream["attempt_id"]),
                            extraction_config,
                            regenerate=bool(options.get("regenerate", False)),
                        )
                    return StageExecutionResult(
                        name, self._status(result.outcome), upstream, result.to_dict()
                    )
                raise ExtractionError(
                    "historical_writer_retired",
                    "New Run extraction requires explicit ordinary run_id and attempt_id",
                )
            if name == "build_experiment_extraction":
                if upstream.get("purpose") == "PIPELINE_TEST":
                    result = create_pipeline_test_experiment_dataset(
                        self.data_root,
                        str(upstream.get("campaign_context") or ""),
                        list(upstream.get("run_results") or []),
                        dataset_config_id=str(
                            upstream.get("dataset_config_id")
                            or options.get("dataset_config_id")
                            or "experiment1_pipeline_test_complete24_v1"
                        ),
                        source=str(upstream.get("source") or "pipeline_test"),
                        campaign_id=upstream.get("campaign_id") or options.get("campaign_id"),
                        # The campaign's planned Run count; the dataset records it as ``run_count``.
                        run_count=self._planned_run_count(upstream, options),
                    )
                    return StageExecutionResult(
                        name, self._status(result.outcome), upstream, result.to_dict()
                    )
                if upstream.get("accepted_main_inventory") == "server":
                    result = create_experiment_dataset(
                        self.data_root,
                        dataset_config_id=str(
                            upstream.get("dataset_config_id")
                            or options.get("dataset_config_id")
                            or "experiment1_accepted_main_v1"
                        ),
                        extraction_config_id=str(
                            upstream.get("extraction_config_id")
                            or options.get("extraction_config_id")
                            or "experiment1_continuous_primary_v2"
                        ),
                    )
                    return StageExecutionResult(
                        name, self._status(result.outcome), upstream, result.to_dict()
                    )
                raise ExtractionError(
                    "historical_writer_retired",
                    "New datasets use the server accepted-attempt inventory",
                )
            if name == "build_run_features":
                if "attempt_id" in upstream and "extraction_seal_id" not in upstream:
                    if upstream.get("scientific_purpose") == "PIPELINE_TEST":
                        context = str(upstream.get("campaign_context") or "")
                        expected = (
                            self.data_root
                            / "experiment1"
                            / "pipeline_test"
                            / context
                            / str(upstream["run_id"])
                            / str(upstream["attempt_id"])
                            / "derived"
                            / "extraction"
                            / str(upstream["extraction_config_id"])
                        )
                        if Path(str(upstream["path"])).resolve(strict=False) != expected.resolve(strict=False):
                            raise ExtractionError(
                                "identity_conflict",
                                "PIPELINE_TEST extraction path is outside its exact campaign context",
                            )
                    if upstream.get("scientific_purpose") == "PIPELINE_TEST" and (
                        self.data_root / "experiment1" / "technical_validation"
                        / str(upstream.get("campaign_context") or "-")
                        / str(upstream["run_id"]) / str(upstream["attempt_id"])
                    ).is_dir():
                        # the same gate as extraction, before anything is read or written.
                        from eeg.extraction.tv_source import gate_technical_validation_campaign

                        gate_technical_validation_campaign(
                            self.data_root,
                            str(upstream.get("campaign_context") or ""),
                            campaign_id=upstream.get("campaign_id") or options.get("campaign_id"),
                            slot_count=self._planned_run_count(upstream, options),
                        )
                    verified = verify_ordinary_run_extraction(
                        upstream["path"],
                        expected_run_id=str(upstream["run_id"]),
                        expected_attempt_id=str(upstream["attempt_id"]),
                        expected_config_id=str(upstream["extraction_config_id"]),
                        expected_purpose=(
                            "PIPELINE_TEST"
                            if upstream.get("scientific_purpose") == "PIPELINE_TEST"
                            else None
                        ),
                        expected_context_id=(
                            str(upstream.get("campaign_context"))
                            if upstream.get("scientific_purpose") == "PIPELINE_TEST"
                            else None
                        ),
                    )
                    result = build_ordinary_run_features(
                        verified,
                        self.data_root,
                        feature_config_id=str(
                            options.get("feature_config_id")
                            or "experiment1_continuous_full_10s_features_v3"
                        ),
                        regenerate=bool(options.get("regenerate", False)),
                    )
                    return StageExecutionResult(
                        name, self._status(result.outcome), upstream, result.to_dict()
                    )
                raise ExtractionError(
                    "historical_writer_retired",
                    "New Run features require an ordinary extraction reference",
                )
            if name == "run_scientific_analysis":
                if "dataset_id" in upstream and "experiment_extraction_id" not in upstream:
                    result = analyze_ordinary_experiment(
                        str(upstream["dataset_id"]),
                        AnalysisConfig(
                            data_root=self.data_root,
                            analysis_policy_id=SCIENTIFIC_ANALYSIS_POLICY_ID,
                        ),
                        analysis_config_id=str(
                            upstream.get("analysis_config_id")
                            or options.get("analysis_config_id")
                            or "experiment1_run_level_scientific_analysis_v2"
                        ),
                        feature_config_id=str(
                            options.get("feature_config_id")
                            or "experiment1_continuous_full_10s_features_v3"
                        ),
                        # on by default (the analysis's own default); only an explicit
                        # False turns it off. The main results never depend on it.
                        **(
                            {"sd_repaired_row_sensitivity": False}
                            if options.get("sd_repaired_row_sensitivity") is False else {}
                        ),
                    )
                    return StageExecutionResult(
                        name, self._status(result.outcome), upstream, result.to_dict()
                    )
                raise AnalysisError(
                    "historical_writer_retired",
                    "New scientific analysis requires an explicit ordinary dataset_id",
                )
            if name == "generate_research_data_export":
                request_value = dict(options.get("request") or {})
                sources = source_refs(
                    request_value.get("sources") or upstream.get("sources") or ()
                )
                request = ResearchExportRequest(
                    evidence_class=EvidenceClass(request_value["evidence_class"]),
                    profile=ExportProfile(request_value["profile"]),
                    sources=sources,
                    formats=tuple(request_value.get("formats") or ("csv", "spss", "matlab", "osf")),
                    include_raw_evidence=bool(request_value.get("include_raw_evidence", False)),
                    include_report=bool(request_value.get("include_report", False)),
                    include_safe_code_archive=bool(request_value.get("include_safe_code_archive", False)),
                    privacy_review_status=str(request_value.get("privacy_review_status") or "investigator_required"),
                    release_metadata_status=str(request_value.get("release_metadata_status") or "investigator_required"),
                    license_status=str(request_value.get("license_status") or "investigator_required"),
                    study_phase=str(request_value.get("study_phase") or "technical_validation"),
                    archive_part_threshold_bytes=request_value.get("archive_part_threshold_bytes"),
                )
                result = create_research_export(
                    request,
                    ResearchExportConfig(
                        source_data_root=self.data_root,
                        output_root=Path(str(options["output_root"])),
                        production_data_root=Path(str(options["production_data_root"]))
                        if options.get("production_data_root") else None,
                        safety_reserve_bytes=int(options.get("safety_reserve_bytes", 10 * 1024**3)),
                    ),
                )
                return StageExecutionResult(
                    name, self._status(result.outcome), upstream, result.to_dict()
                )
            analysis_id = str(upstream["analysis_id"])
            if analysis_id.startswith("analysis_"):
                result = generate_ordinary_report(
                    analysis_id,
                    OrdinaryReportConfig(
                        data_root=self.data_root,
                        report_config_id=str(
                            options.get("report_config_id")
                            or "experiment1_scientific_report.v7"
                        ),
                        renderer_id=str(
                            options.get("renderer_id")
                            or "experiment1_scientific_report_renderer.v7"
                        ),
                        repeats_report_id=options.get("repeats_report_id"),
                        include_pdf=bool(options.get("include_pdf", False)),
                    ),
                )
            else:
                raise ReportError(
                    "historical_writer_retired",
                    "New reports require an ordinary analysis_ identity",
                )
            return StageExecutionResult(
                name, self._status(result.outcome), upstream, asdict(result),
                report_only_saved_artifacts=True,
            )
        except (ExtractionError, AnalysisError, ReportError, ResearchExportError, KeyError, TypeError, ValueError) as exc:
            return self._blocked(name, upstream, exc)
        except OSError as exc:
            # Capacity can change after a successful preflight.  Preserve the
            # native ENOSPC signal so the Tier-4 orchestrator can persist an
            # operator-readable storage block instead of misclassifying a
            # partial-write attempt as an ordinary stage failure.
            if exc.errno == 28 or getattr(exc, "winerror", None) == 112:
                raise
            return StageExecutionResult(
                name, StageStatus.FAILED, upstream,
                reason_code=type(exc).__name__, message=str(exc),
                report_only_saved_artifacts=name == "generate_report",
            )
        except Exception as exc:  # pragma: no cover - defensive stage boundary
            return StageExecutionResult(
                name, StageStatus.FAILED, upstream,
                reason_code=type(exc).__name__, message=str(exc),
                report_only_saved_artifacts=name == "generate_report",
            )


__all__ = [
    "IndependentPipelineStages", "STAGE_ORDER", "StageExecutionResult", "StageStatus",
]
