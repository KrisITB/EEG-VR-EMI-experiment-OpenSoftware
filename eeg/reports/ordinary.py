"""Ordinary, non-content-addressed Experiment 1 report publications.

This module intentionally does not import the scientific analysis package.  It
validates and projects already-saved ordinary artifacts, then invokes only the
presentation renderers owned by :mod:`eeg.reports`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from eeg.contracts.canonical_json import file_sha256_hex
from eeg.run_count import run_count_of
from eeg.contracts.path_authority import PathAuthorityError, authorize_path
from eeg.contracts.registry_lock import atomic_json_replace, registry_write_lock

from .contracts import (
    ORDINARY_REPORT_POLICY_ID,
    ORDINARY_REPORT_FILENAME,
    ORDINARY_REPORT_CONFIG_ID,
    ORDINARY_REPORT_RENDERER_ID,
    ORDINARY_REPORT_SCHEMA,
    OrdinaryReportConfig,
    OrdinaryReportResultRef,
    ProgressCallback,
    ReportError,
    ordinary_analysis_id,
    ordinary_report_id,
)
from .html import render_html
from .appendix import build_appendix_model
from . import polish
from .decision_index import build_decision_index, map_model_display_text, strip_model_decision_references
from .formatting import singular_counts
from .table_layout import live_before_sd_model
from .appendix_figures import build_appendix_figure_charts
from .finality import resolve_report_finality
from .markdown import render_markdown
from .markings import resolve_markings, technical_validation_variant
from eeg import main_test_mode
from .mains_figure import build_mains_frequency_chart
from .pdf import (
    browser_converter_versions,
    convert_svg_figures,
    append_appendix_pages,
    export_html_document,
    export_html_report,
    validate_pdf_semantic_parity,
)
from .explanatory_figures import build_explanatory_charts
from .publication_figures import build_publication_figure_charts
from .report_model import build_report_model, finalize_report_model
from .results_summary import prepare_report_summary
from .storage import publish, write_binary, write_json, write_text
from .svg import (
    build_epoch_frequency_heatmap_charts,
    build_primary_saved_estimate_chart,
    build_primary_saved_estimate_charts,
    build_target_control_coordinate_charts,
)
from .tex import render_tex
from .technical_trace import render_technical_summary
from .validation import (
    validate_cross_format_semantic_parity,
    validate_generated_text,
    validate_marking_placement,
    validate_report_model,
    validate_svg,
)


RUN_LEVEL_ANALYSIS_SCHEMA = "experiment1_run_level_analysis_manifest.v2"
ANALYSIS_FILENAME = "analysis_manifest.json"
DATASET_SCHEMA = "experiment1_experiment_dataset_manifest.v1"
RUN_FEATURE_SCHEMA = "experiment1_continuous_run_features_manifest.v2"
RUN_FEATURE_FILENAME = "run_features_manifest.json"
REPORT_POLICY_ID = ORDINARY_REPORT_POLICY_ID
from .policies import report_policy
REPORT_FORMATS = ("html", "markdown", "tex", "pdf")
CORE_REPORT_FORMATS = ("html", "markdown", "tex")
SOFTWARE_VERSION = "experiment1-current-method-report-v7-d75"
#: The value reports generated before carry. It is the manifest field that
#: marks a report as -- the only kind that may lack a decision index.
LEGACY_SOFTWARE_VERSION = "experiment1-current-method-report-v7"

_CORE_MANIFEST_KEYS = {
    "schema_version",
    "report_id",
    "created_at",
    "completed_at",
    "analysis",
    "software",
    "renderer",
    "report_configuration",
    "report_finality",
    "source_state",
    # (Dry Run 3 gap) the
    # Arm-bound config fingerprint, threaded from the dataset manifest.
    # Always present (may be null for a source dataset with no recorded
    # fingerprint, e.g. one built before this fix) -- exact-match like every
    # other key here, never optional the way "pdf" is.
    "config_fingerprint",
    "output_formats",
    "output_files",
    "figure_files",
    "markings",
    "repeats_report_id",
    "warnings",
    "errors",
    "execution_status",
}
_MANIFEST_KEYS = _CORE_MANIFEST_KEYS | {"pdf"}

_OUTPUT_MEDIA = {
    "report.html": ("report_html", "text/html; charset=utf-8", "inline"),
    "report.md": ("report_markdown", "text/markdown; charset=utf-8", "attachment"),
    "report.tex": ("report_tex", "application/x-tex; charset=utf-8", "attachment"),
    "report.pdf": ("report_pdf", "application/pdf", "inline"),
    "report_appendix.html": ("report_appendix_html", "text/html; charset=utf-8", "inline"),
    "report_appendix.md": ("report_appendix_markdown", "text/markdown; charset=utf-8", "attachment"),
    "report_appendix.tex": ("report_appendix_tex", "application/x-tex; charset=utf-8", "attachment"),
    "report_appendix.pdf": ("report_appendix_pdf", "application/pdf", "inline"),
    "report_summary.v4.json": (
        "report_summary",
        "application/json",
        "attachment",
    ),
    "technical_summary.md": (
        "technical_summary_markdown",
        "text/markdown; charset=utf-8",
        "attachment",
    ),
    # the decision index every in-text decision reference links to.
    "decision_index.html": ("decision_index_html", "text/html; charset=utf-8", "inline"),
    "decision_index.md": ("decision_index_markdown", "text/markdown; charset=utf-8", "attachment"),
}
# the decision index is written by every report this generator produces
# so verification REQUIRES it. It is optional only for a report whose manifest
# marks it as generated before (``software.software_version`` equals
# LEGACY_SOFTWARE_VERSION), whether or not its text cites decision IDs. The
# manifest field decides, never the file's absence.
_DECISION_INDEX_FILES = frozenset({"decision_index.html", "decision_index.md"})


def is_pre_d75_manifest(manifest: dict) -> bool:
    """True when the manifest itself says the report predates."""

    software = manifest.get("software")
    return isinstance(software, dict) and software.get("software_version") == LEGACY_SOFTWARE_VERSION


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _emit(progress: ProgressCallback | None, stage: str, **details: object) -> None:
    if progress:
        progress({"schema_version": "report_progress.v1", "stage": stage, **details})


def _json(path: Path, code: str, message: str) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReportError(code, message) from exc
    if not isinstance(value, dict):
        raise ReportError(code, message)
    return value


def _safe_relative(value: object, *, code: str = "source_artifact_mismatch") -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ReportError(code, "Artifact path must be a normalized relative POSIX path")
    relative = PurePosixPath(value)
    if (
        relative.is_absolute()
        or Path(value).is_absolute()
        or (relative.parts and relative.parts[0].endswith(":"))
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise ReportError(code, "Artifact path must be a normalized relative POSIX path")
    return relative


def _authorized_file(root: Path, relative: object, *, code: str = "source_artifact_mismatch") -> Path:
    pure = _safe_relative(relative, code=code)
    try:
        path = authorize_path(root, root.joinpath(*pure.parts)).resolved_candidate
    except PathAuthorityError as exc:
        raise ReportError(code, str(exc)) from exc
    if not path.is_file():
        raise ReportError(code, f"Required saved artifact is missing: {pure.as_posix()}")
    return path


def _allocate_report_id(root: Path) -> str:
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    allocation = root / ".report_allocation.json"
    with registry_write_lock(allocation):
        value = {"date": today, "last": 0}
        if allocation.exists():
            try:
                observed = json.loads(allocation.read_text(encoding="utf-8"))
                if observed.get("date") == today:
                    value["last"] = int(observed.get("last") or 0)
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        while True:
            value["last"] += 1
            report_id = f"report_{today}_{value['last']:03d}"
            if not (root / report_id).exists():
                atomic_json_replace(allocation, value)
                return report_id


def _git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "not_recorded"
    value = result.stdout.strip().lower()
    return value if len(value) == 40 and all(char in "0123456789abcdef" for char in value) else "not_recorded"


def _analysis_output_map(root: Path, manifest: dict) -> dict[str, dict]:
    artifacts: dict[str, dict] = {}
    listed: set[str] = set()
    outputs = manifest.get("output_files")
    if not isinstance(outputs, list) or not outputs:
        raise ReportError("source_artifact_mismatch", "Ordinary analysis has no listed outputs")
    for item in outputs:
        if not isinstance(item, dict):
            raise ReportError("source_artifact_mismatch", "Ordinary analysis output descriptor is invalid")
        relative = _safe_relative(item.get("relative_path")).as_posix()
        if relative in listed:
            raise ReportError("source_artifact_mismatch", "Ordinary analysis output paths are ambiguous")
        listed.add(relative)
        path = _authorized_file(root, relative)
        if relative.startswith("outputs/"):
            canonical = relative.removeprefix("outputs/")
        elif relative.startswith("figure_data/"):
            canonical = "visualizations/" + relative.removeprefix("figure_data/")
        else:
            raise ReportError(
                "source_artifact_mismatch",
                "Ordinary analysis listed an output outside outputs/ or figure_data/",
            )
        if canonical in artifacts:
            raise ReportError("source_artifact_mismatch", "Ordinary analysis source aliases are ambiguous")
        artifacts[canonical] = {
            "path": path,
            "source_file": relative,
            "source_status": "available_in_saved_source",
        }
    actual = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path.name != ANALYSIS_FILENAME
    }
    if actual != listed:
        raise ReportError(
            "source_artifact_mismatch",
            "Ordinary analysis output_files does not exactly describe saved outputs",
        )
    manifest_path = root / ANALYSIS_FILENAME
    artifacts["analysis_manifest.v2.json"] = {
        "path": manifest_path,
        "source_file": ANALYSIS_FILENAME,
        "source_status": "available_in_saved_source",
    }
    artifacts["result_states.v2.json"] = {
        "path": manifest_path,
        "source_file": ANALYSIS_FILENAME,
        "pointer_prefix": "/result_states",
        "source_status": "available_in_saved_source",
    }
    return artifacts


def _planned_run_count(manifest: dict) -> int:
    """The planned Run count the saved analysis records (its ``result_states.run_count``)."""

    try:
        return run_count_of(manifest.get("result_states"))
    except ValueError as error:
        raise ReportError("analysis_state_invalid", str(error)) from error


def _verify_dataset(data_root: Path, manifest: dict) -> dict:
    reference = manifest.get("experiment_dataset")
    if not isinstance(reference, dict):
        raise ReportError("source_artifact_mismatch", "Ordinary analysis dataset reference is missing")
    dataset_id = reference.get("dataset_id")
    expected_ref = f"derived/experiment1/datasets/{dataset_id}/experiment_dataset_manifest.json"
    if reference.get("manifest_ref") != expected_ref:
        raise ReportError("source_artifact_mismatch", "Ordinary analysis dataset manifest reference is not exact")
    path = _authorized_file(data_root, expected_ref)
    dataset = _json(path, "source_artifact_mismatch", "Ordinary dataset manifest is invalid")
    planned = _planned_run_count(manifest)
    if (
        dataset.get("schema_version") != DATASET_SCHEMA
        or dataset.get("dataset_id") != dataset_id
        or dataset.get("purpose") != manifest.get("purpose")
        or dataset.get("run_count") != planned
        or dataset.get("completeness_status") != f"complete_{planned}_run_set"
        or dataset.get("accepted_inputs") != manifest.get("accepted_inputs")
    ):
        raise ReportError("source_artifact_mismatch", "Ordinary analysis and dataset state disagree")
    return {"path": path, "manifest": dataset, "manifest_ref": expected_ref}


def _verify_run_features(
    data_root: Path, manifest: dict, dataset_manifest: dict
) -> tuple[list[dict], list[str]]:
    planned = _planned_run_count(manifest)
    rows = manifest.get("ordered_run_features")
    if not isinstance(rows, list) or len(rows) != planned:
        completed = len(rows) if isinstance(rows, list) else 0
        raise ReportError(
            "source_artifact_mismatch",
            f"Ordinary analysis planned {planned} Runs but lists {completed} completed Run features; "
            "a report needs every planned Run",
        )
    if len({row.get("run_id") for row in rows if isinstance(row, dict)}) != planned:
        raise ReportError("source_artifact_mismatch", "Ordinary analysis Run-feature authority is ambiguous")
    features = []
    marking_sets: set[tuple[str, ...]] = set()
    for position, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ReportError("source_artifact_mismatch", "Ordinary Run-feature reference is invalid")
        run_id = row.get("run_id")
        attempt_id = row.get("attempt_id")
        config_id = row.get("feature_config_id")
        if (
            run_id != f"run_{position + 1:03d}"
            or not isinstance(attempt_id, str)
            or Path(attempt_id).name != attempt_id
            or not isinstance(config_id, str)
            or Path(config_id).name != config_id
            or row.get("run_feature_schema") != RUN_FEATURE_SCHEMA
        ):
            raise ReportError("source_artifact_mismatch", "Ordinary Run-feature ordering or identity is invalid")
        purpose = manifest.get("purpose")
        explicit_manifest_ref = row.get("feature_manifest_ref")
        if purpose == "MAIN_EXPERIMENT":
            expected_manifest_ref = (
                f"experiment1/main/{run_id}/{attempt_id}/derived/run_features/"
                f"{config_id}/{RUN_FEATURE_FILENAME}"
            )
        elif purpose == "PIPELINE_TEST":
            context_id = dataset_manifest.get("campaign_context")
            if not isinstance(context_id, str) or Path(context_id).name != context_id:
                raise ReportError("source_artifact_mismatch", "PIPELINE_TEST campaign context is invalid")
            expected_manifest_ref = (
                f"experiment1/pipeline_test/{context_id}/{run_id}/{attempt_id}/"
                f"derived/run_features/{config_id}/{RUN_FEATURE_FILENAME}"
            )
        else:
            raise ReportError("source_artifact_mismatch", "Ordinary report purpose is unsupported")
        if explicit_manifest_ref is None:
            if purpose == "PIPELINE_TEST":
                raise ReportError(
                    "source_artifact_mismatch",
                    "PIPELINE_TEST Run-feature authority requires an exact saved manifest reference",
                )
            explicit_manifest_ref = expected_manifest_ref
        if explicit_manifest_ref != expected_manifest_ref:
            raise ReportError("source_artifact_mismatch", "Ordinary Run-feature path authority disagrees")
        feature_relative = str(Path(expected_manifest_ref).parent).replace("\\", "/")
        try:
            root = authorize_path(data_root, data_root / feature_relative).resolved_candidate
        except PathAuthorityError as exc:
            raise ReportError("source_artifact_mismatch", str(exc)) from exc
        feature_manifest = _json(
            root / RUN_FEATURE_FILENAME,
            "source_artifact_mismatch",
            "Referenced ordinary Run-feature manifest is invalid",
        )
        configuration = feature_manifest.get("feature_configuration") or {}
        if (
            feature_manifest.get("schema_version") != RUN_FEATURE_SCHEMA
            or feature_manifest.get("run_feature_id") != row.get("run_feature_id")
            or feature_manifest.get("run_id") != run_id
            or feature_manifest.get("attempt_id") != attempt_id
            or configuration.get("id") != config_id
            or feature_manifest.get("scientific_purpose") != manifest.get("purpose")
        ):
            raise ReportError("source_artifact_mismatch", "Referenced ordinary Run-feature identity disagrees")
        feature_artifacts: dict[str, dict] = {}
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            authorized = _authorized_file(root, relative)
            canonical = "run_feature_manifest.v2.json" if relative == RUN_FEATURE_FILENAME else relative
            feature_artifacts[canonical] = {
                "path": authorized,
                "source_file": f"{feature_relative}/{relative}",
                "source_status": "available_in_saved_source",
            }
        required = tuple(feature_manifest.get("required_report_markings") or [])
        marking_sets.add(required)
        features.append(
            {
                "position": position,
                "root": root,
                "manifest": feature_manifest,
                "artifacts": feature_artifacts,
            }
        )
    if len(marking_sets) != 1:
        raise ReportError("source_artifact_mismatch", "Ordinary Run-feature report markings disagree")
    return features, list(next(iter(marking_sets)))


def resolve_ordinary_analysis(data_root: str | Path, analysis_id: str) -> dict:
    try:
        ordinary_analysis_id(analysis_id)
    except ValueError as exc:
        raise ReportError("unsupported_input_contract", str(exc)) from exc
    data = Path(data_root).resolve(strict=False)
    authority_root = data / "analyses" / "experiment1"
    try:
        root = authorize_path(
            authority_root,
            authority_root / analysis_id,
            forbidden_prefixes=(".tmp-",),
        ).resolved_candidate
    except PathAuthorityError as exc:
        raise ReportError("analysis_reference_invalid", str(exc)) from exc
    if not root.is_dir():
        raise ReportError("analysis_reference_missing", "Named ordinary analysis does not exist")
    manifest = _json(
        root / ANALYSIS_FILENAME,
        "analysis_reference_missing",
        "Named ordinary analysis manifest is unreadable",
    )
    if manifest.get("schema_version") != RUN_LEVEL_ANALYSIS_SCHEMA:
        raise ReportError(
            "unsupported_input_contract",
            "The current report accepts only experiment1_run_level_analysis_manifest.v2",
        )
    states = manifest.get("result_states")
    if (
        manifest.get("schema_version") != RUN_LEVEL_ANALYSIS_SCHEMA
        or manifest.get("analysis_id") != analysis_id
        or manifest.get("purpose")
        not in {
            "MAIN_EXPERIMENT",
            "PIPELINE_TEST",
        }
        or manifest.get("execution_status") != "complete"
        or not isinstance(states, dict)
        or states.get("analysis_execution_status") != "complete"
        or states.get("scientific_purpose") != manifest.get("purpose")
        or states.get("report_layer_calculations_allowed") is not False
        or states.get("result_dependent_fallback_allowed") is not False
    ):
        raise ReportError("analysis_state_invalid", "Named ordinary analysis is not a completed render-only source")
    dataset = _verify_dataset(data, manifest)
    artifacts = _analysis_output_map(root, manifest)
    mains_reference = (
        (dataset["manifest"].get("descriptive_acquisition_context") or {})
        .get("mains_frequency")
    )
    if isinstance(mains_reference, dict) and mains_reference.get("artifact"):
        mains_path = _authorized_file(
            dataset["path"].parent,
            mains_reference["artifact"],
        )
        artifacts["descriptive/mains_frequency_context.v1.json"] = {
            "path": mains_path,
            "source_file": (
                f"derived/experiment1/datasets/"
                f"{dataset['manifest']['dataset_id']}/"
                f"{mains_reference['artifact']}"
            ),
            "source_status": "available_in_saved_source",
        }
    required_figure_keys = (
        "visualizations/epoch_frequency_heatmap.v1.json",
        "visualizations/epoch_frequency_heatmap_db.f64.npy",
    )
    if any(key not in artifacts for key in required_figure_keys):
        raise ReportError("source_artifact_mismatch", "Required ordinary figure data is missing or unlisted")
    suite_keys = (
        "visualizations/publication_visualization_suite.v1.json",
        "visualizations/welch_psd_overlay.v1.json",
        "visualizations/spatial_topographies.v1.json",
        "visualizations/run_distributions.v1.json",
        "visualizations/run_condition_frequency_heatmaps.v1.json",
    )
    raw_suite_keys = (
        "visualizations/cyton_daisy_phase.v1.json",
        "visualizations/morlet_power.v1.json",
    )
    has_suite = all(key in artifacts for key in suite_keys)
    if any(key in artifacts for key in suite_keys) and not has_suite:
        raise ReportError("source_artifact_mismatch", "Publication visualization suite is partial")
    has_raw_suite = all(key in artifacts for key in raw_suite_keys)
    if any(key in artifacts for key in raw_suite_keys) and not has_raw_suite:
        raise ReportError("source_artifact_mismatch", "Raw-derived visualization suite is partial")
    features, required_markings = _verify_run_features(
        data, manifest, dataset["manifest"]
    )
    explicit_markings = manifest.get("required_report_markings")
    if explicit_markings is not None and list(explicit_markings) != required_markings:
        raise ReportError("source_artifact_mismatch", "Analysis and Run-feature report markings disagree")
    return {
        "root": root,
        "data_root": data,
        "manifest": {**manifest, "scientific_purpose": manifest["purpose"]},
        "states": states,
        "artifacts": artifacts,
        "run_features": features,
        "required_report_markings": required_markings,
        "dataset": dataset,
        "source_kind": "ordinary",
        "publication_visualizations_available": has_suite,
        "raw_publication_visualizations_available": has_raw_suite,
    }


def _render_outputs(
    model: dict, inline_svgs: dict[str, str], *, pdf_figures: bool = False
) -> dict[str, str]:
    return {
        "report.html": render_html(model, inline_svgs),
        "report.md": render_markdown(model),
        "report.tex": render_tex(model, pdf_figures=pdf_figures),
    }


def _stamp_outputs(outputs: dict[str, str], manifest: dict) -> dict[str, str]:
    """Main test mode (pm160): the header line on every rendered format of a stamped report.
    Unchanged output for a report whose manifest is not stamped."""

    if not main_test_mode.is_stamped(manifest):
        return outputs
    text = main_test_mode.BANNER_TEXT
    stamped = dict(outputs)
    html = stamped["report.html"]
    at = html.index("</head><body>") + len("</head><body>")
    stamped["report.html"] = html[:at] + "\n" + main_test_mode.banner_html(manifest) + html[at:]
    stamped["report.md"] = "\n".join(main_test_mode.banner_lines(manifest)) + "\n" + stamped["report.md"]
    tex = stamped["report.tex"]
    at = tex.index(r"\begin{document}") + len(r"\begin{document}")
    stamped["report.tex"] = tex[:at] + "\n" + r"{\centering\bfseries " + text + r"\par}" + tex[at:]
    return stamped


def _output_descriptors(root: Path) -> tuple[list[dict], list[dict]]:
    outputs: list[dict] = []
    figures: list[dict] = []
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        relative = path.relative_to(root).as_posix()
        if relative.startswith("figures/") and relative.endswith(".svg"):
            descriptor = {
                "role": f"figure_{path.stem}",
                "relative_path": relative,
                "media_type": "image/svg+xml; charset=utf-8",
                "disposition": "attachment",
            }
            figures.append(descriptor)
        elif relative.startswith("appendix_figures/") and relative.endswith(".svg"):
            descriptor = {
                "role": f"appendix_figure_{path.stem}",
                "relative_path": relative,
                "media_type": "image/svg+xml; charset=utf-8",
                "disposition": "attachment",
            }
        elif relative.startswith("appendix_figures_pdf/") and relative.endswith(".pdf"):
            descriptor = {
                "role": f"appendix_figure_pdf_{path.stem}",
                "relative_path": relative,
                "media_type": "application/pdf",
                "disposition": "attachment",
            }
        elif relative.startswith("figures_pdf/") and relative.endswith(".pdf"):
            descriptor = {
                "role": f"figure_pdf_{path.stem}",
                "relative_path": relative,
                "media_type": "application/pdf",
                "disposition": "attachment",
            }
        elif relative in _OUTPUT_MEDIA:
            role, media_type, disposition = _OUTPUT_MEDIA[relative]
            descriptor = {
                "role": role,
                "relative_path": relative,
                "media_type": media_type,
                "disposition": disposition,
            }
        else:
            raise ReportError("report_publication_failure", f"Unexpected ordinary report output: {relative}")
        outputs.append(descriptor)
    roles = [item["role"] for item in outputs]
    if len(roles) != len(set(roles)):
        raise ReportError("report_publication_failure", "Ordinary report output roles are ambiguous")
    return outputs, figures


def _manifest_base(
    report_id: str,
    analysis_id: str,
    config: OrdinaryReportConfig,
    created_at: str,
) -> dict:
    return {
        "schema_version": ORDINARY_REPORT_SCHEMA,
        "report_id": report_id,
        "created_at": created_at,
        "completed_at": None,
        "analysis": {
            "analysis_id": analysis_id,
            "analysis_manifest_ref": f"analyses/experiment1/{analysis_id}/{ANALYSIS_FILENAME}",
            "analysis_purpose": None,
            "analysis_execution_status": None,
        },
        "software": {
            "git_commit": _git_commit(),
            "software_version": SOFTWARE_VERSION,
        },
        "renderer": {"renderer_id": config.renderer_id, "renderer_version": "7"},
        "report_configuration": {
            "report_config_id": config.report_config_id,
            "report_config_version": "7",
        },
        "report_finality": {
            "mode": None,
            "required_authorities_frozen": False,
            "authority_slots": [],
        },
        # (Dry Run 3 gap) filled in from the dataset
        # manifest once ``resolve_ordinary_analysis`` runs; stays ``None``
        # (present, not absent) if generation fails before that point.
        "config_fingerprint": None,
        "source_state": {},
        "output_formats": [],
        "output_files": [],
        "figure_files": [],
        "markings": [],
        "repeats_report_id": config.repeats_report_id,
        "warnings": [],
        "errors": [],
        "execution_status": "running",
    }


def generate_ordinary_report(
    analysis_id: str,
    config: OrdinaryReportConfig = OrdinaryReportConfig(),
    *,
    progress: ProgressCallback | None = None,
) -> OrdinaryReportResultRef:
    try:
        ordinary_analysis_id(analysis_id)
        config.validate()
    except ValueError as exc:
        raise ReportError("unsupported_input_contract", str(exc)) from exc
    if config.repeats_report_id is not None:
        repeated = get_ordinary_report(config.data_root, config.repeats_report_id)
        if repeated.get("analysis_id") != analysis_id:
            raise ReportError(
                "analysis_reference_invalid",
                "Repeated report must reference the same exact ordinary analysis",
            )
    report_root = Path(config.data_root).resolve(strict=False) / "reports" / "experiment1"
    report_root.mkdir(parents=True, exist_ok=True)
    report_id = _allocate_report_id(report_root)
    destination = report_root / report_id
    staging = report_root / f".tmp-{report_id}-{uuid.uuid4().hex[:10]}"
    created_at = _now()
    manifest = _manifest_base(report_id, analysis_id, config, created_at)
    try:
        staging.mkdir(parents=False, exist_ok=False)
        _emit(progress, "source_verification", report_id=report_id)
        authority = resolve_ordinary_analysis(config.data_root, analysis_id)
        report_finality = resolve_report_finality(
            authority["manifest"],
            dataset_manifest=authority["dataset"]["manifest"],
            data_root=config.data_root,
        )
        manifest["report_finality"] = report_finality
        # (Dry Run 3 gap) stamp
        # the Arm-bound config fingerprint top-level in report_manifest.json
        # -- the same "config_fingerprint" the dataset manifest carries
        # (eeg.extraction.dataset), itself read from each accepted Run's own
        # run_manifest.json -- for the same greppability reasoning
        # operator_mode/virtual_clock already use at the acquisition layer
        manifest["config_fingerprint"] = (
            authority["dataset"]["manifest"].get("config_fingerprint")
        )
        # Main test mode (pm160): labelled from the DATA (test-root data folder, or a
        # stamped dataset/analysis) or a test-mode server, inside the digested manifest.
        main_test_mode.stamp(
            manifest,
            data_root=config.data_root,
            sources=[authority["dataset"]["manifest"], authority["manifest"]],
        )
        manifest["analysis"].update(
            {
                "analysis_purpose": authority["manifest"]["purpose"],
                "analysis_execution_status": authority["manifest"]["execution_status"],
            }
        )
        manifest["source_state"] = {
            **authority["states"],
            "required_report_markings": list(authority["required_report_markings"]),
        }
        _emit(progress, "source_projection", report_id=report_id)
        report_summary = prepare_report_summary(
            report_id,
            authority,
            producer={
                **manifest["software"],
                "report_configuration": manifest["report_configuration"],
            },
            report_finality=report_finality,
        )
        model = build_report_model(
            report_id, authority, REPORT_POLICY_ID, report_summary
        )
        visualization_section = next(
            section for section in model["sections"]
            if section["section_id"] == "primary-h1-h3-results"
        )
        if authority["publication_visualizations_available"]:
            suite_artifact = authority["artifacts"][
                "visualizations/publication_visualization_suite.v1.json"
            ]
            visualization_section["fields"].append(
                {
                    "field_id": "publication_visualization_suite",
                    "saved_source_value": "descriptive_visualization_not_inferential_input",
                    "display_formatted_value": "Analysis-owned descriptive figure families",
                    "source_artifact_key": suite_artifact["source_file"],
                    "source_field_or_json_pointer": "/scientific_role",
                    "source_status": "available_in_saved_source",
                }
            )
            visualization_section["availability"] = "available"
        inline_svgs: dict[str, str] = {}
        for chart, svg in build_primary_saved_estimate_charts(model, REPORT_POLICY_ID):
            model["charts"].append(chart)
            inline_svgs[chart["chart_id"]] = svg
            validate_svg(chart, svg, REPORT_POLICY_ID)
            write_text(staging / "figures" / f"{chart['chart_id']}.svg", '<?xml version="1.0" encoding="UTF-8"?>\n' + svg)
        for item, item_svg in build_explanatory_charts(model, REPORT_POLICY_ID):
            model["charts"].append(item)
            inline_svgs[item["chart_id"]] = item_svg
            validate_svg(item, item_svg, REPORT_POLICY_ID)
            write_text(staging / "figures" / f"{item['chart_id']}.svg", '<?xml version="1.0" encoding="UTF-8"?>\n' + item_svg)
        for item, item_svg in build_target_control_coordinate_charts(model, REPORT_POLICY_ID):
            model["charts"].append(item)
            inline_svgs[item["chart_id"]] = item_svg
            validate_svg(item, item_svg, REPORT_POLICY_ID)
            write_text(staging / "figures" / f"{item['chart_id']}.svg", '<?xml version="1.0" encoding="UTF-8"?>\n' + item_svg)
        for item, item_svg in build_epoch_frequency_heatmap_charts(authority, REPORT_POLICY_ID):
            model["charts"].append(item)
            inline_svgs[item["chart_id"]] = item_svg
            validate_svg(item, item_svg, REPORT_POLICY_ID)
            write_text(staging / "figures" / f"{item['chart_id']}.svg", '<?xml version="1.0" encoding="UTF-8"?>\n' + item_svg)
        mains_chart, mains_svg = build_mains_frequency_chart(authority, report_id)
        if mains_chart and mains_svg:
            model["charts"].append(mains_chart)
            inline_svgs[mains_chart["chart_id"]] = mains_svg
            validate_svg(mains_chart, mains_svg, REPORT_POLICY_ID)
            write_text(
                staging / "figures" / f"{mains_chart['chart_id']}.svg",
                '<?xml version="1.0" encoding="UTF-8"?>\n' + mains_svg,
            )
        technical_chart_ids = {
            "publication_cyton_daisy_phase",
            "publication_morlet_wireless",
            "publication_morlet_sd",
            "publication_stitched_wireless",
            "publication_stitched_sd",
        }
        technical_charts: list[dict] = []
        technical_svgs: dict[str, str] = {}
        if authority["publication_visualizations_available"]:
            for item, item_svg in build_publication_figure_charts(authority, report_id):
                from .report_text import confirmed_finding  # local: report_text imports this module's peers

                finding = confirmed_finding(authority["manifest"], item["chart_id"])
                if finding:
                    item["caption_addendum"] = finding
                if item["chart_id"] in technical_chart_ids:
                    technical_charts.append(item)
                    technical_svgs[item["chart_id"]] = item_svg
                    validate_svg(item, item_svg, REPORT_POLICY_ID)
                    write_text(
                        staging / "appendix_figures" / f"{item['chart_id']}.svg",
                        '<?xml version="1.0" encoding="UTF-8"?>\n' + item_svg,
                    )
                    continue
                model["charts"].append(item)
                inline_svgs[item["chart_id"]] = item_svg
                validate_svg(item, item_svg, REPORT_POLICY_ID)
                write_text(
                    staging / "figures" / f"{item['chart_id']}.svg",
                    '<?xml version="1.0" encoding="UTF-8"?>\n' + item_svg,
                )
                # pm574 B2: the Runs the box-plot figure flags are named in the text as well.
                if item["chart_id"] == "publication_run_distributions" and str(
                    item.get("caption_addendum") or ""
                ).startswith("Runs beyond"):
                    visualization_section.setdefault("paragraphs", []).append(
                        "Run-level effects figure (one panel per predicted frequency): "
                        + str(item["caption_addendum"])
                    )
        for item, item_svg in build_appendix_figure_charts(authority, report_id):
            pdf_bytes = item.pop("_pdf_bytes")
            technical_charts.append(item)
            technical_svgs[item["chart_id"]] = item_svg
            validate_svg(item, item_svg, REPORT_POLICY_ID)
            write_text(
                staging / "appendix_figures" / f"{item['chart_id']}.svg",
                '<?xml version="1.0" encoding="UTF-8"?>\n' + item_svg,
            )
            write_binary(
                staging / "appendix_figures_pdf" / f"{item['chart_id']}.pdf",
                pdf_bytes,
            )
        finalize_report_model(model)
        figure_order = {
            item["figure_id"]: item["number"]
            for item in model["presentation"]["figure_inventory"]
        }
        model["charts"].sort(key=lambda item: figure_order[item["chart_id"]])
        report_summary["figure_inventory"] = [
            {
                "figure_id": chart["chart_id"],
                "relative_path": f"figures/{chart['chart_id']}.svg",
                "source_artifacts": sorted(
                    {
                        datum["source_artifact_key"]
                        for datum in chart.get("data", [])
                        if datum.get("source_artifact_key")
                    }
                ),
            }
            for chart in model["charts"]
            if chart.get("chart_id") in inline_svgs
        ]
        report_summary["appendix_figure_inventory"] = [
            {
                "figure_id": chart["chart_id"],
                "relative_path": f"appendix_figures/{chart['chart_id']}.svg",
                "section_id": chart.get("section_id"),
                "source_artifacts": sorted({
                    datum["source_artifact_key"]
                    for datum in chart.get("data", [])
                    if datum.get("source_artifact_key")
                }),
            }
            for chart in technical_charts
        ]
        report_summary["heatmap_display_bounds_db"] = {
            chart["chart_id"]: {
                "bounds": chart["display_domain_db"],
                "q02_q98": chart.get("display_quantiles_db"),
                "algorithm": chart.get("display_scaling"),
            }
            for chart in model["charts"]
            if chart.get("display_scaling")
        }
        figure_derivatives = convert_svg_figures(staging)
        appendix_figure_derivatives = (
            convert_svg_figures(
                staging,
                source_directory="appendix_figures",
                destination_directory="appendix_figures_pdf",
                allow_existing_destination=True,
                skip_existing_pdfs=True,
            )
            if technical_charts
            else []
        )
        report_summary["tex_figure_derivatives"] = figure_derivatives
        report_summary["appendix_tex_figure_derivatives"] = appendix_figure_derivatives
        # every re-record of every pair, for every reason class, with the reason it failed
        # (report-only; kept in the saved summary so the report reproduces from its own bundle).
        from eeg.pair_rerecord import collect_pair_attempts
        from eeg.research_provenance import ResearchProvenanceStore

        # Main data only: a pipeline-test or technical-validation report never lists Main re-records. The
        # pair states come through the store's validated read. A technical-validation pipeline-test report
        # lists that campaign's own re-records instead (keyed by its pipeline_test_mode record).
        _pair_attempts = []
        if (authority["dataset"]["manifest"].get("purpose") == "MAIN_EXPERIMENT"):
            _pair_attempts = collect_pair_attempts(
                Path(config.data_root) / "experiment1" / "main",
                pair_states=ResearchProvenanceStore(config.data_root).accepted_index(trust_unchanged_files=False)["pair_states"],
            )
        else:
            from eeg.tv_rerecord import report_pair_attempts

            _pair_attempts = report_pair_attempts(config.data_root, report_summary)
        if _pair_attempts:
            report_summary["pair_attempts"] = _pair_attempts
        # pm574 A4: name every repeated attempt with its saved reason in place of the bare
        # "does not state why" sentence (display text only; the counts are unchanged).
        from .primary_results_text import NO_REPEAT_REASON_SENTENCE, repeated_attempt_sentence

        _attempt_outcomes = []
        if authority["dataset"]["manifest"].get("purpose") == "MAIN_EXPERIMENT":
            from eeg.morning_after import ACCEPTANCE_OUTCOMES_FILENAME, read_acceptance_outcomes

            _attempt_outcomes = read_acceptance_outcomes(
                Path(config.data_root) / "experiment1" / "main" / ACCEPTANCE_OUTCOMES_FILENAME
            )
        if _attempt_outcomes:
            # the string fields the A4 sentence reads, saved so a re-render from the bundle is the same text
            report_summary["attempt_outcomes"] = [
                {
                    **{k: o.get(k) for k in (
                        "run_id", "attempt_id", "status", "import_outcome", "import_reason",
                        "import_reason_code", "import_rerecord_reason_text", "qc_overall_status",
                    )},
                    "acceptance": {"reason_code": (o.get("acceptance") or {}).get("reason_code")},
                }
                for o in _attempt_outcomes if isinstance(o, dict)
            ]
        _attempt_sentence = repeated_attempt_sentence(
            ((report_summary.get("acquisition_qc_reporting_support") or {}).get("runs")),
            report_summary.get("pair_attempts"),
            report_summary.get("attempt_outcomes"),
        )
        if _attempt_sentence:
            model = map_model_display_text(
                model, lambda text: text.replace(NO_REPEAT_REASON_SENTENCE, _attempt_sentence)
            )
        appendix_model = build_appendix_model(model, report_summary, technical_charts)
        report_summary["presentation_inventory"] = {
            "main_table_count": len(model["presentation"]["table_inventory"]),
            "appendix_table_count": len(appendix_model["presentation"]["table_inventory"]),
            "main_figure_count": len(model["presentation"]["figure_inventory"]),
            "appendix_figure_count": len(appendix_model["presentation"]["figure_inventory"]),
        }
        validate_report_model(model)
        # pm446 (the human researcher's request; supersedes D-75(a) for the report): the
        # report and appendix carry no decision references. Taken out of the display text
        # only, after the model is validated; the decision index stays in the bundle and
        # still lists every decision the text cited, so the cited IDs are read from the
        # text as rendered before the strip (stats-review E1 of the polish).
        cited_before_strip = {
            **{f"cited/{name}": content for name, content in _render_outputs(model, inline_svgs, pdf_figures=True).items()},
            **{f"cited/appendix_{name}": content for name, content in _render_outputs(appendix_model, technical_svgs, pdf_figures=True).items()},
        }
        model = strip_model_decision_references(model)
        appendix_model = strip_model_decision_references(appendix_model)
        # R4: one Run / one reversal pair reads in the singular in every sentence.
        model = map_model_display_text(model, singular_counts)
        appendix_model = map_model_display_text(appendix_model, singular_counts)
        if polish.LIVE_BEFORE_SD:
            # pm446 item 5 in the text: a sentence naming both recordings names the live stream first.
            model = live_before_sd_model(model)
            appendix_model = live_before_sd_model(appendix_model)
        outputs = _stamp_outputs(_render_outputs(model, inline_svgs, pdf_figures=True), manifest)
        appendix_outputs = _stamp_outputs({
            "report.html": render_html(appendix_model, technical_svgs),
            "report.md": render_markdown(appendix_model),
            "report.tex": render_tex(appendix_model, pdf_figures=True),
        }, manifest)
        validate_generated_text(appendix_outputs, REPORT_POLICY_ID)
        validate_cross_format_semantic_parity(appendix_model, appendix_outputs)
        outputs.update({f"report_appendix.{name.split('.')[-1]}": content for name, content in appendix_outputs.items()})
        validate_generated_text(outputs, REPORT_POLICY_ID)
        validate_cross_format_semantic_parity(model, outputs)
        validate_marking_placement(model, outputs)
        for name, content in outputs.items():
            write_text(staging / name, content)
        write_json(staging / "report_summary.v4.json", report_summary)
        technical_summary = render_technical_summary(report_summary)
        write_text(staging / "technical_summary.md", technical_summary)
        # one decision index for everything this bundle cites.
        for name, content in build_decision_index(
            {**outputs, "technical_summary.md": technical_summary, **cited_before_strip}
        ).items():
            write_text(staging / name, content)
        if config.include_pdf:
            try:
                compiler = export_html_report(staging, report_id)
                validate_pdf_semantic_parity(
                    staging / "report.pdf", model, compiler["html_layout_diagnostics"]
                )
                manifest["pdf"] = {
                    "status": "complete",
                    "presentation_derivative": True,
                    "scientific_authority": False,
                    "converter_versions": browser_converter_versions(compiler),
                    "compiler": compiler,
                    "figure_derivatives": figure_derivatives,
                }
                appendix_compiler = export_html_document(
                    staging,
                    report_id + "-appendix",
                    html_name="report_appendix.html",
                    pdf_name="report_appendix.pdf",
                )
                report_summary["appendix_pdf"] = appendix_compiler
                # pm574 A1: the appendices are part of the one report PDF (the appendix PDF stays too).
                manifest["pdf"]["compiler"] = append_appendix_pages(
                    staging / "report.pdf", staging / "report_appendix.pdf", compiler
                )
            except Exception as exc:
                pdf_error = exc if isinstance(exc, ReportError) else ReportError(
                    "report_pdf_tooling_unavailable", str(exc)
                )
                report_pdf = staging / "report.pdf"
                if report_pdf.is_file():
                    report_pdf.unlink()
                manifest["pdf"] = {
                    "status": "failed",
                    "presentation_derivative": True,
                    "scientific_authority": False,
                    "converter_versions": {},
                    "compiler": None,
                    "figure_derivatives": figure_derivatives,
                }
                manifest["warnings"].append(
                    {
                        "code": pdf_error.code,
                        "message": pdf_error.message,
                        **({"details": pdf_error.details} if pdf_error.details else {}),
                    }
                )
        output_files, rendered_figures = _output_descriptors(staging)
        charts = {chart["chart_id"]: chart for chart in model["charts"]}
        figure_files = []
        for rendered in rendered_figures:
            figure_id = rendered["role"].removeprefix("figure_")
            sources = {
                (
                    str(datum["source_artifact_key"]),
                    str(datum["source_field_or_json_pointer"]),
                )
                for datum in charts.get(figure_id, {}).get("data", [])
                if datum.get("source_artifact_key")
                and datum.get("source_field_or_json_pointer")
            }
            figure_files.append(
                {
                    "figure_id": figure_id,
                    "source_figure_data": [
                        {"source_file": source_file, "source_pointer": pointer}
                        for source_file, pointer in sorted(sources)
                    ],
                    "relative_path": rendered["relative_path"],
                    "media_type": rendered["media_type"],
                }
            )
        manifest.update(
            {
                "completed_at": _now(),
                "output_formats": list(
                    REPORT_FORMATS
                    if (manifest.get("pdf") or {}).get("status") == "complete"
                    else CORE_REPORT_FORMATS
                ),
                "output_files": output_files,
                "figure_files": figure_files,
                "markings": model["markings"],
                "execution_status": "complete",
            }
        )
        write_json(staging / ORDINARY_REPORT_FILENAME, manifest)
        verify_ordinary_report(
            staging, expected_report_id=report_id, allow_staging=True
        )
        publish(staging, destination)
    except Exception as exc:
        error = exc if isinstance(exc, ReportError) else ReportError("report_publication_failure", str(exc))
        try:
            if not staging.exists():
                staging.mkdir(parents=False, exist_ok=False)
            manifest.update(
                {
                    "completed_at": _now(),
                    "output_formats": [],
                    "output_files": [],
                    "figure_files": [],
                    "errors": [{"code": error.code, "message": error.message}],
                    "execution_status": "failed",
                }
            )
            if config.include_pdf and "pdf" not in manifest:
                manifest["pdf"] = {
                    "status": "failed",
                    "presentation_derivative": True,
                    "scientific_authority": False,
                    "converter_versions": {},
                    "compiler": None,
                    "figure_derivatives": [],
                }
            for path in sorted(staging.rglob("*"), reverse=True):
                if path.is_file():
                    path.unlink()
                elif path.is_dir():
                    path.rmdir()
            write_json(staging / ORDINARY_REPORT_FILENAME, manifest)
            publish(staging, destination)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
        _emit(progress, "failed", report_id=report_id, reason_code=error.code)
        raise error
    _emit(progress, "complete", report_id=report_id, outcome="created")
    return OrdinaryReportResultRef(
        report_id,
        analysis_id,
        str(destination),
        "complete",
        tuple(manifest["output_formats"]),
        tuple(item["relative_path"] for item in figure_files),
        tuple(manifest["warnings"]),
        tuple(manifest["errors"]),
        "created",
    )


def _forbidden_provenance_keys(value: object) -> bool:
    if isinstance(value, dict):
        return any(
            any(term in key.casefold() for term in ("digest", "checksum", "seal", "inventory", "registry"))
            or _forbidden_provenance_keys(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_forbidden_provenance_keys(item) for item in value)
    return False


def _valid_figure_descriptor(item: object, outputs_by_path: dict[str, dict]) -> bool:
    if not isinstance(item, dict) or set(item) != {
        "figure_id",
        "source_figure_data",
        "relative_path",
        "media_type",
    }:
        return False
    relative = item.get("relative_path")
    figure_id = item.get("figure_id")
    output = outputs_by_path.get(relative)
    if (
        not isinstance(relative, str)
        or not relative.startswith("figures/")
        or not isinstance(figure_id, str)
        or not figure_id
        or output is None
        or output.get("role") != f"figure_{figure_id}"
        or item.get("media_type") != output.get("media_type")
    ):
        return False
    sources = item.get("source_figure_data")
    if not isinstance(sources, list):
        return False
    if not sources:
        # A fixed teaching diagram (aliasing picture, live-stream construction, analysis
        # flow) carries no data and so has no saved source; nothing else may be empty.
        explanatory = report_policy(REPORT_POLICY_ID)["svg_policy"].get("explanatory_figures") or {}
        return figure_id in explanatory
    for source in sources:
        if not isinstance(source, dict) or set(source) != {
            "source_file",
            "source_pointer",
        }:
            return False
        try:
            _safe_relative(source.get("source_file"), code="report_publication_failure")
        except ReportError:
            return False
        pointer = source.get("source_pointer")
        if not isinstance(pointer, str) or not pointer.startswith("/"):
            return False
    return True


def _valid_pdf_contract(pdf: object, execution_status: str) -> bool:
    if not isinstance(pdf, dict) or set(pdf) != {
        "status", "presentation_derivative", "scientific_authority",
        "converter_versions", "compiler", "figure_derivatives"
    } or pdf.get("presentation_derivative") is not True or pdf.get("scientific_authority") is not False:
        return False
    traces = pdf.get("figure_derivatives")
    if not isinstance(traces, list) or any(
        not isinstance(item, dict)
        or set(item) != {
            "figure_id", "source_svg_relative_path", "source_svg_sha256",
            "pdf_relative_path", "pdf_sha256",
        }
        or not re.fullmatch(r"[0-9a-f]{64}", str(item.get("source_svg_sha256", "")))
        or not re.fullmatch(r"[0-9a-f]{64}", str(item.get("pdf_sha256", "")))
        for item in traces
    ):
        return False
    if pdf.get("status") == "failed":
        return (
            pdf.get("converter_versions") == {}
            and pdf.get("compiler") is None
            and (bool(traces) if execution_status == "complete" else traces == [])
        )
    if not traces:
        return False
    if execution_status == "failed":
        return False
    versions = pdf.get("converter_versions")
    compiler = pdf.get("compiler")
    browser_fields = {
        "compiler_path", "compiler_capability", "compiler_identity",
        "compiler_version", "distribution", "distribution_version", "passes",
        "timeout_seconds_per_pass", "shell_escape_used",
        "network_package_install_used", "page_count", "page_dimensions_points",
        "text_page_count", "blank_page_count", "pdf_sha256", "pdf_bytes",
        "export_policy_id", "html_layout_diagnostics",
    }
    if (
        pdf.get("status") != "complete"
        or not isinstance(versions, dict)
        or set(versions) != {"node", "playwright", "chromium", "pypdf"}
        or any(not isinstance(value, str) or not value for value in versions.values())
        or not isinstance(compiler, dict)
        or set(compiler) != browser_fields
        or compiler.get("compiler_capability") != "playwright_chromium_print_to_pdf"
        or compiler.get("export_policy_id") != "experiment1_html_chromium_pdf_export.v1"
        or compiler.get("passes") != 1
        or compiler.get("shell_escape_used") is not False
        or compiler.get("network_package_install_used") is not False
        or not isinstance(compiler.get("page_count"), int)
        or compiler.get("page_count", 0) < 1
        or compiler.get("text_page_count") != compiler.get("page_count")
        or compiler.get("blank_page_count") != 0
        or not isinstance(compiler.get("page_dimensions_points"), list)
        or not isinstance(compiler.get("pdf_bytes"), int)
        or compiler.get("pdf_bytes", 0) < 1
    ):
        return False
    return True


def _valid_manifest_contract(manifest: dict, report_id: str) -> bool:
    analysis = manifest.get("analysis")
    software = manifest.get("software")
    renderer = manifest.get("renderer")
    configuration = manifest.get("report_configuration")
    finality = manifest.get("report_finality")
    source_state = manifest.get("source_state")
    if (
        set(manifest) - {main_test_mode.STAMP_FIELD} not in (_CORE_MANIFEST_KEYS, _MANIFEST_KEYS)
        or manifest.get(main_test_mode.STAMP_FIELD, True) is not True
        or not isinstance(analysis, dict)
        or set(analysis)
        != {
            "analysis_id",
            "analysis_manifest_ref",
            "analysis_purpose",
            "analysis_execution_status",
        }
        or not isinstance(software, dict)
        or set(software) != {"git_commit", "software_version"}
        or not isinstance(renderer, dict)
        or renderer
        != {
            "renderer_id": ORDINARY_REPORT_RENDERER_ID,
            "renderer_version": "7",
        }
        or not isinstance(configuration, dict)
        or configuration
        != {
            "report_config_id": ORDINARY_REPORT_CONFIG_ID,
            "report_config_version": "7",
        }
        or not isinstance(finality, dict)
        or set(finality) != {"mode", "required_authorities_frozen", "authority_slots"}
        or not isinstance(finality.get("required_authorities_frozen"), bool)
        or not isinstance(finality.get("authority_slots"), list)
        or not isinstance(source_state, dict)
        or not isinstance(manifest.get("created_at"), str)
        or not manifest.get("created_at")
        or not isinstance(manifest.get("completed_at"), str)
        or not all(
            isinstance(manifest.get(key), list)
            for key in (
                "output_formats",
                "output_files",
                "figure_files",
                "markings",
                "warnings",
                "errors",
            )
        )
    ):
        return False
    if "pdf" in manifest and not _valid_pdf_contract(
        manifest.get("pdf"), manifest.get("execution_status")
    ):
        return False
    analysis_id = analysis.get("analysis_id")
    try:
        ordinary_analysis_id(analysis_id)
    except ValueError:
        return False
    if analysis.get("analysis_manifest_ref") != (
        f"analyses/experiment1/{analysis_id}/{ANALYSIS_FILENAME}"
    ):
        return False
    git_commit = software.get("git_commit")
    if not (
        software.get("software_version") in {SOFTWARE_VERSION, LEGACY_SOFTWARE_VERSION}
        and isinstance(git_commit, str)
        and (
            git_commit == "not_recorded"
            or (
                len(git_commit) == 40
                and all(char in "0123456789abcdef" for char in git_commit)
            )
        )
    ):
        return False
    repeated = manifest.get("repeats_report_id")
    if repeated is not None:
        try:
            ordinary_report_id(repeated)
        except ValueError:
            return False
        if repeated == report_id:
            return False
    if manifest.get("execution_status") == "complete":
        if (
            analysis.get("analysis_execution_status") != "complete"
            or not isinstance(analysis.get("analysis_purpose"), str)
            or source_state.get("scientific_purpose")
            != analysis.get("analysis_purpose")
            or not isinstance(source_state.get("required_report_markings"), list)
            or finality.get("mode") not in {"PIPELINE_TEST", "FINAL_EMPIRICAL_REPORT"}
            or (
                finality.get("mode") == "FINAL_EMPIRICAL_REPORT"
                and finality.get("required_authorities_frozen") is not True
            )
        ):
            return False
    return True


def verify_ordinary_report(
    root: str | Path,
    *,
    expected_report_id: str | None = None,
    allow_staging: bool = False,
) -> dict:
    publication = Path(root).absolute()
    try:
        report_id = ordinary_report_id(expected_report_id or publication.name)
    except ValueError as exc:
        raise ReportError("report_publication_failure", str(exc)) from exc
    try:
        publication = authorize_path(
            publication.parent,
            publication,
            forbidden_prefixes=() if allow_staging else (".tmp-",),
        ).resolved_candidate
    except PathAuthorityError as exc:
        raise ReportError("report_publication_failure", str(exc)) from exc
    manifest = _json(
        publication / ORDINARY_REPORT_FILENAME,
        "report_publication_failure",
        "Ordinary report manifest is unreadable",
    )
    if (
        manifest.get("schema_version") != ORDINARY_REPORT_SCHEMA
        or manifest.get("report_id") != report_id
        or manifest.get("execution_status") not in {"complete", "failed"}
        or not _valid_manifest_contract(manifest, report_id)
        or _forbidden_provenance_keys(manifest)
    ):
        raise ReportError("report_publication_failure", "Ordinary report identity or provenance contract is invalid")
    files = manifest.get("output_files")
    figures = manifest.get("figure_files")
    if not isinstance(files, list) or not isinstance(figures, list):
        raise ReportError("report_publication_failure", "Ordinary report output descriptors are invalid")
    roles: set[str] = set()
    listed: set[str] = set()
    for item in files:
        if not isinstance(item, dict) or set(item) != {"role", "relative_path", "media_type", "disposition"}:
            raise ReportError("report_publication_failure", "Ordinary report output descriptor is invalid")
        role = item.get("role")
        if not isinstance(role, str) or not role or role in roles:
            raise ReportError("report_publication_failure", "Ordinary report output roles are ambiguous")
        roles.add(role)
        relative = _safe_relative(item.get("relative_path"), code="report_publication_failure").as_posix()
        if relative in listed:
            raise ReportError("report_publication_failure", "Ordinary report output paths are ambiguous")
        listed.add(relative)
        _authorized_file(publication, relative, code="report_publication_failure")
        if relative in _OUTPUT_MEDIA:
            expected_role, expected_media, expected_disposition = _OUTPUT_MEDIA[relative]
        elif (
            relative.startswith("figures/")
            and relative.endswith(".svg")
            and len(PurePosixPath(relative).parts) == 2
        ):
            expected_role = f"figure_{Path(relative).stem}"
            expected_media = "image/svg+xml; charset=utf-8"
            expected_disposition = "attachment"
        elif (
            relative.startswith("figures_pdf/")
            and relative.endswith(".pdf")
            and len(PurePosixPath(relative).parts) == 2
        ):
            expected_role = f"figure_pdf_{Path(relative).stem}"
            expected_media = "application/pdf"
            expected_disposition = "attachment"
        elif (
            relative.startswith("appendix_figures/")
            and relative.endswith(".svg")
            and len(PurePosixPath(relative).parts) == 2
        ):
            expected_role = f"appendix_figure_{Path(relative).stem}"
            expected_media = "image/svg+xml; charset=utf-8"
            expected_disposition = "attachment"
        elif (
            relative.startswith("appendix_figures_pdf/")
            and relative.endswith(".pdf")
            and len(PurePosixPath(relative).parts) == 2
        ):
            expected_role = f"appendix_figure_pdf_{Path(relative).stem}"
            expected_media = "application/pdf"
            expected_disposition = "attachment"
        else:
            raise ReportError(
                "report_publication_failure",
                "Ordinary report contains an unsupported output path",
            )
        if (
            role != expected_role
            or item.get("media_type") != expected_media
            or item.get("disposition") != expected_disposition
        ):
            raise ReportError(
                "report_publication_failure",
                "Ordinary report output role or media contract is invalid",
            )
    figure_paths = {item.get("relative_path") for item in figures if isinstance(item, dict)}
    by_path = {item["relative_path"]: item for item in files}
    if (
        len(figure_paths) != len(figures)
        or not figure_paths.issubset(listed)
        or any(not _valid_figure_descriptor(item, by_path) for item in figures)
    ):
        raise ReportError("report_publication_failure", "Ordinary report figure descriptors disagree with outputs")
    actual = {
        path.relative_to(publication).as_posix()
        for path in publication.rglob("*")
        if path.is_file() and path.name != ORDINARY_REPORT_FILENAME
    }
    if manifest["execution_status"] == "complete":
        pdf_complete = (manifest.get("pdf") or {}).get("status") == "complete"
        expected_formats = list(REPORT_FORMATS if pdf_complete else CORE_REPORT_FORMATS)
        required_outputs = set(_OUTPUT_MEDIA)
        if is_pre_d75_manifest(manifest):
            required_outputs -= _DECISION_INDEX_FILES
        if not pdf_complete:
            required_outputs.remove("report.pdf")
            required_outputs.remove("report_appendix.pdf")
        if (
            actual != listed
            or manifest.get("output_formats") != expected_formats
            or not required_outputs.issubset(listed)
        ):
            missing_index = sorted(_DECISION_INDEX_FILES & required_outputs - listed)
            raise ReportError(
                "report_publication_failure",
                "Ordinary report is missing its decision index: " + ", ".join(missing_index)
                if missing_index
                else "Ordinary report outputs are incomplete",
            )
        if pdf_complete:
            pdf = manifest["pdf"]
            compiler = pdf["compiler"]
            report_pdf = publication / "report.pdf"
            if (
                compiler["pdf_bytes"] != report_pdf.stat().st_size
                or compiler["pdf_sha256"] != file_sha256_hex(report_pdf)
            ):
                raise ReportError("report_publication_failure", "Ordinary report PDF identity mismatch")
        if manifest.get("pdf"):
            for trace in manifest["pdf"]["figure_derivatives"]:
                svg_path = _authorized_file(publication, trace["source_svg_relative_path"], code="report_publication_failure")
                derivative_path = _authorized_file(publication, trace["pdf_relative_path"], code="report_publication_failure")
                if (
                    file_sha256_hex(svg_path) != trace["source_svg_sha256"]
                    or file_sha256_hex(derivative_path) != trace["pdf_sha256"]
                ):
                    raise ReportError("report_publication_failure", "TeX figure derivative identity mismatch")
    elif actual or listed or figures or manifest.get("output_formats"):
        raise ReportError("report_publication_failure", "Failed ordinary report retained unexpected outputs")
    return {"root": publication, "manifest": manifest}


def _report_response(root: Path, manifest: dict) -> dict:
    complete = manifest.get("execution_status") == "complete"
    return {
        "path": str(root),
        **manifest,
        "analysis_id": (manifest.get("analysis") or {}).get("analysis_id"),
        "available_formats": list(manifest.get("output_formats") or []),
        "valid": True,
        "verified": complete,
        "selectable": complete,
        "artifacts": list(manifest.get("output_files") or []),
        "markings": (
            manifest.get("markings") or []
        ),
        "result_states": manifest.get("source_state") or {},
    }


def get_ordinary_report(data_root: str | Path, report_id: str) -> dict:
    try:
        ordinary_report_id(report_id)
    except ValueError as exc:
        raise ReportError("unsupported_input_contract", str(exc)) from exc
    reports_root = Path(data_root).resolve(strict=False) / "reports" / "experiment1"
    if not (reports_root / report_id).is_dir():
        raise ReportError("report_not_found", "Named ordinary report does not exist")
    verified = verify_ordinary_report(reports_root / report_id, expected_report_id=report_id)
    manifest = verified["manifest"]
    if manifest.get("execution_status") == "complete":
        analysis_id = (manifest.get("analysis") or {}).get("analysis_id")
        authority = resolve_ordinary_analysis(data_root, analysis_id)
        allowed_sources = {
            item["source_file"]
            for item in authority["artifacts"].values()
            if isinstance(item.get("source_file"), str)
        }
        allowed_sources.update(
            item["source_file"]
            for feature in authority["run_features"]
            for item in feature["artifacts"].values()
            if isinstance(item.get("source_file"), str)
        )
        if (
            manifest.get("source_state")
            != {
                **authority["states"],
                "required_report_markings": list(authority["required_report_markings"]),
            }
            or (manifest.get("analysis") or {}).get("analysis_purpose")
            != authority["manifest"]["purpose"]
            or (manifest.get("analysis") or {}).get("analysis_execution_status")
            != authority["manifest"]["execution_status"]
        ):
            raise ReportError(
                "report_publication_failure",
                "Ordinary report source state disagrees with its named analysis",
            )
        if any(
            source.get("source_file") not in allowed_sources
            for figure in manifest.get("figure_files") or []
            for source in figure.get("source_figure_data") or []
        ):
            raise ReportError(
                "report_publication_failure",
                "Ordinary report figure trace does not name a saved analysis source",
            )
        expected_markings = resolve_markings(
            authority["manifest"]["purpose"],
            authority["required_report_markings"],
            REPORT_POLICY_ID,
            variant=technical_validation_variant((authority.get("dataset") or {}).get("manifest")),
        )
        for marking in expected_markings:
            marking["policy_source"].pop("source_artifact_digest", None)
        if manifest.get("markings") != expected_markings:
            raise ReportError(
                "report_publication_failure",
                "Ordinary report mandatory markings disagree with its source",
            )
    return _report_response(verified["root"], manifest)


def list_ordinary_reports(data_root: str | Path, analysis_id: str) -> list[dict]:
    try:
        ordinary_analysis_id(analysis_id)
    except ValueError as exc:
        raise ReportError("unsupported_input_contract", str(exc)) from exc
    root = Path(data_root).resolve(strict=False) / "reports" / "experiment1"
    if not root.is_dir():
        return []
    results = []
    for path in sorted(root.iterdir(), key=lambda item: item.name):
        if not path.is_dir() or not path.name.startswith("report_"):
            continue
        try:
            verified = verify_ordinary_report(path, expected_report_id=path.name)
        except ReportError as exc:
            bound_analysis = _unverified_report_analysis_id(path)
            if bound_analysis is not None and bound_analysis != analysis_id:
                continue
            results.append({
                "path": str(path),
                "report_id": path.name,
                "analysis_id": bound_analysis,
                "requested_analysis_id": analysis_id,
                "association_status": "verified_from_manifest" if bound_analysis else "unresolved",
                "valid": False,
                "verified": False,
                "selectable": False,
                "status": "invalid",
                "reason_code": exc.code,
                "message": exc.message,
            })
            continue
        if (verified["manifest"].get("analysis") or {}).get("analysis_id") == analysis_id:
            try:
                results.append(get_ordinary_report(data_root, path.name))
            except ReportError as exc:
                results.append({
                    "path": str(path),
                    "report_id": path.name,
                    "analysis_id": analysis_id,
                    "requested_analysis_id": analysis_id,
                    "association_status": "verified_from_manifest",
                    "valid": False,
                    "verified": False,
                    "selectable": False,
                    "status": "invalid",
                    "reason_code": exc.code,
                    "message": exc.message,
                })
    return results


def _unverified_report_analysis_id(path: Path) -> str | None:
    try:
        value = json.loads((path / ORDINARY_REPORT_FILENAME).read_text(encoding="utf-8"))
        analysis_id = (value.get("analysis") or {}).get("analysis_id")
        return ordinary_analysis_id(analysis_id)
    except (AttributeError, OSError, TypeError, ValueError, json.JSONDecodeError):
        return None


def list_ordinary_analyses(data_root: str | Path) -> list[dict]:
    """Discover completed ordinary analyses by their explicit directory IDs."""

    root = Path(data_root).resolve(strict=False) / "analyses" / "experiment1"
    if not root.is_dir():
        return []
    results = []
    for path in sorted(root.iterdir(), key=lambda item: item.name):
        if not path.is_dir() or not path.name.startswith("analysis_"):
            continue
        try:
            authority = resolve_ordinary_analysis(data_root, path.name)
        except ReportError as exc:
            results.append({
                "path": str(path),
                "analysis_id": path.name,
                "valid": False,
                "verified": False,
                "selectable": False,
                "status": "invalid",
                "reason_code": exc.code,
                "message": exc.message,
            })
            continue
        manifest = authority["manifest"]
        results.append(
            {
                "path": str(authority["root"]),
                **manifest,
                "valid": True,
                "verified": True,
                "selectable": True,
            }
        )
    return results


__all__ = [
    "generate_ordinary_report",
    "get_ordinary_report",
    "list_ordinary_reports",
    "list_ordinary_analyses",
    "resolve_ordinary_analysis",
    "verify_ordinary_report",
]
