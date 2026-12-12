"""Synthetic-validation front matter around an exact ordinary report body."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from datetime import datetime, timezone
from html import escape as html_escape
from pathlib import Path

from eeg.contracts.canonical_json import file_sha256
from eeg.reports.ordinary import verify_ordinary_report
from eeg.reports.technical_trace import render_technical_summary
from eeg.reports.tex import _escape as tex_escape

from .synthetic_report_fixture import (
    FIXTURE_SCHEMA,
    FIXTURE_VERSION,
    SOURCE_TYPE,
    SUPPORTED_FIXTURE_PROFILES,
    _git_commit,
)


SYNTHETIC_REPORT_SCHEMA = "experiment1_synthetic_validation_report_manifest.v1"
SYNTHETIC_REPORT_VERSION = "experiment1_synthetic_validation_report.v1"
SYNTHETIC_REPORT_DIRECTORY = "synthetic_validation_report"
SYNTHETIC_REPORT_FILENAMES = {
    "html": "synthetic_validation_report.html",
    "markdown": "synthetic_validation_report.md",
    "tex": "synthetic_validation_report.tex",
}
TECHNICAL_SUMMARY_FILENAME = "technical_summary.md"
PARAMETERS_FILENAME = "synthetic_report_fixture_parameters.json"
KNOWN_TRUTH_FILENAME = "known_truth.json"
COVERAGE_FILENAME = "coverage.json"
INPUT_MANIFEST_RELATIVE = "analysis_input/analysis_input_manifest.json"
REPORT_MANIFEST_FILENAME = "synthetic_validation_report_manifest.json"

_CORE_SAFETY = {
    "source_type": SOURCE_TYPE,
    "scientific_authority": False,
    "main_slot_effect": "none",
    "real_hardware": False,
    "production_eligible": False,
    "technical_validation_eligible": False,
}

_HTML_START = "<!-- SYNTHETIC-VALIDATION-PREAMBLE-START -->"
_HTML_END = "<!-- SYNTHETIC-VALIDATION-PREAMBLE-END -->"
_MARKDOWN_START = "<!-- SYNTHETIC-VALIDATION-PREAMBLE-START -->"
_MARKDOWN_END = "<!-- SYNTHETIC-VALIDATION-PREAMBLE-END -->"
_TEX_START = "% SYNTHETIC-VALIDATION-PREAMBLE-START"
_TEX_END = "% SYNTHETIC-VALIDATION-PREAMBLE-END"


class SyntheticValidationReportError(RuntimeError):
    """Fail-closed synthetic report error with a stable reason code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _json(path: Path, label: str) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SyntheticValidationReportError(
            "synthetic_manifest_invalid", f"{label} is missing or malformed"
        ) from exc
    if not isinstance(value, dict):
        raise SyntheticValidationReportError(
            "synthetic_manifest_invalid", f"{label} must be a JSON object"
        )
    return value


def _relative(root: Path, path: Path) -> str:
    try:
        return path.resolve(strict=False).relative_to(root.resolve(strict=False)).as_posix()
    except ValueError as exc:
        raise SyntheticValidationReportError(
            "synthetic_output_isolation_failed",
            "Synthetic report inputs and outputs must remain under the fixture root",
        ) from exc


def _require_safety(value: dict, label: str) -> None:
    observed = {key: value.get(key) for key in _CORE_SAFETY}
    if observed != _CORE_SAFETY:
        raise SyntheticValidationReportError(
            "synthetic_firewall_mismatch",
            f"{label} does not carry the exact synthetic authority firewall",
        )


def _descriptor(root: Path, path: Path, value: dict) -> dict:
    return {
        "relative_path": _relative(root, path),
        "schema_version": value.get("schema_version"),
        "byte_sha256": file_sha256(path),
        "byte_size": path.stat().st_size,
    }


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def _coverage_rows(coverage: dict) -> list[dict]:
    rows = []
    for category, values in (
        ("Report section", coverage.get("report_sections")),
        ("Figure", coverage.get("figures")),
        ("Statistical path", coverage.get("statistical_paths")),
    ):
        if not isinstance(values, dict):
            raise SyntheticValidationReportError(
                "synthetic_manifest_inconsistent",
                f"Coverage {category.lower()} records are invalid",
            )
        for item, status in values.items():
            rows.append({"category": category, "item": str(item), "status": str(status)})
    not_validated = coverage.get("not_validated")
    if not isinstance(not_validated, list) or not all(
        isinstance(value, str) and value for value in not_validated
    ):
        raise SyntheticValidationReportError(
            "synthetic_manifest_inconsistent", "Coverage limitations are invalid"
        )
    rows.extend(
        {"category": "Upstream path", "item": value, "status": "not_validated"}
        for value in not_validated
    )
    return rows


def _coverage_summary_rows(coverage: dict) -> list[dict]:
    statistical = list((coverage.get("statistical_paths") or {}).values())
    figures = coverage.get("figures") or {}
    report_figures = [
        status
        for name, status in figures.items()
        if "raw Welch" not in name
    ]
    raw_status = next(
        (status for name, status in figures.items() if "raw Welch" in name),
        "not listed",
    )
    return [
        {
            "category": "Scientific statistical paths",
            "status": "all exercised" if statistical and all(value == "executed" for value in statistical) else "see structured coverage",
        },
        {
            "category": "Fast-fixture report figure classes",
            "status": f"{sum(value == 'exercised' for value in report_figures)} exercised",
        },
        {"category": "Raw-only visualization suite", "status": raw_status},
        {
            "category": "Upstream acquisition/hardware path",
            "status": "not validated",
        },
    ]


def _limitation_summary(coverage: dict) -> list[str]:
    not_validated = coverage.get("not_validated")
    if not isinstance(not_validated, list) or not all(
        isinstance(value, str) and value for value in not_validated
    ):
        raise SyntheticValidationReportError(
            "synthetic_manifest_inconsistent", "Coverage limitations are invalid"
        )
    return [
        "Physical acquisition, EEG hardware, VR, SD capture/parsing, packet continuity, synchronization, and real timing are not validated.",
        "Real EEG sampling and raw-signal epoch extraction are not validated.",
        "Hardware technical validation is not exercised by this fast mathematical fixture.",
        "The complete canonical upstream limitation list remains at report_summary.v4.json#/synthetic_fixture/upstream_limitations.",
    ]
def _flatten_parameters(value: object, prefix: str = "model") -> list[tuple[str, object]]:
    rows: list[tuple[str, object]] = []
    if isinstance(value, dict):
        for key in sorted(value):
            if prefix == "model" and key in {
                "active_condition_effects_db", "channel_offsets_db", "equations",
            }:
                continue
            if prefix == "model.component_baseline" and key == "values_db_by_component":
                continue
            rows.extend(_flatten_parameters(value[key], f"{prefix}.{key}"))
    else:
        rows.append((prefix, value))
    return rows


def _unit(parameter: str, units: dict) -> str:
    lowered = parameter.casefold()
    if lowered.endswith("_db_per_minute"):
        return "dB/min"
    if lowered.endswith("_db") or "_sd_db" in lowered:
        return "dB"
    if lowered.endswith("_hz") or "_sd_hz" in lowered or "frequency_grid_hz" in lowered:
        return "Hz"
    if lowered.endswith("seed"):
        return "integer seed"
    if lowered.startswith("model.units."):
        return "unit declaration"
    if "offsets_db" in lowered:
        return "dB"
    return str(units.get(parameter.rsplit(".", 1)[-1], "declared value"))


def _display(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return format(value, ".12g")
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
    return str(value)


def _parameter_rows(parameters: dict) -> list[dict]:
    model = parameters["model"]
    rows = [
        {
            "parameter": "fixture.seed",
            "value": _display(parameters["seed"]),
            "unit": "integer seed",
            "role": "Deterministic pseudo-random realization",
        },
        {
            "parameter": "fixture.profile",
            "value": _display(parameters["fixture_profile"]),
            "unit": "profile identity",
            "role": "Fixture scenario",
        },
    ]
    units = model.get("units") if isinstance(model.get("units"), dict) else {}
    for path, value in _flatten_parameters(model):
        rows.append(
            {
                "parameter": path,
                "value": _display(value),
                "unit": _unit(path, units),
                "role": path.rsplit(".", 1)[-1].replace("_", " "),
            }
        )
    channel_offsets = model.get("channel_offsets_db")
    if isinstance(channel_offsets, list) and channel_offsets:
        rows.append(
            {
                "parameter": "model.channel_offsets_db",
                "value": (
                    f"{len(channel_offsets)} channel offsets linearly spanning "
                    f"{_display(min(channel_offsets))} to {_display(max(channel_offsets))} dB"
                ),
                "unit": "dB",
                "role": "Deterministic linear channel-offset specification; exact array in report summary",
            }
        )
    return rows


def _effect_rows(parameters: dict) -> list[dict]:
    effects = parameters["model"].get("active_condition_effects_db")
    if not isinstance(effects, dict) or not effects:
        raise SyntheticValidationReportError(
            "synthetic_manifest_inconsistent", "Declared synthetic input effects are missing"
        )
    rows = []
    for component_id, streams in effects.items():
        matched = re.fullmatch(r"condition_([0-9]+)_h([123])", str(component_id))
        if not matched or not isinstance(streams, dict) or set(streams) != {"sd", "wireless"}:
            raise SyntheticValidationReportError(
                "synthetic_manifest_inconsistent", "Declared synthetic input effects are invalid"
            )
        rows.append(
            {
                "condition_hz": int(matched.group(1)),
                "harmonic": f"H{matched.group(2)}",
                "sd_db": _display(streams["sd"]),
                "wireless_db": _display(streams["wireless"]),
                "component_id": str(component_id),
            }
        )
    return sorted(rows, key=lambda row: (row["condition_hz"], row["harmonic"]))


def build_synthetic_preamble_data(
    fixture_root: str | Path,
    ordinary_report_root: str | Path,
    analysis_root: str | Path,
    *,
    generated_at: str | None = None,
) -> dict:
    """Validate fixture authorities and build one format-neutral preamble model."""

    root = Path(fixture_root).resolve(strict=False)
    report_root = Path(ordinary_report_root).resolve(strict=False)
    analysis = Path(analysis_root).resolve(strict=False)
    _relative(root, report_root)
    _relative(root, analysis)
    parameters_path = root / PARAMETERS_FILENAME
    known_truth_path = root / KNOWN_TRUTH_FILENAME
    coverage_path = root / COVERAGE_FILENAME
    input_path = root / INPUT_MANIFEST_RELATIVE
    parameters = _json(parameters_path, "Synthetic fixture parameter manifest")
    known_truth = _json(known_truth_path, "Synthetic fixture known truth")
    coverage = _json(coverage_path, "Synthetic fixture coverage manifest")
    scientific_input = _json(input_path, "Synthetic analysis-input manifest")
    if (
        parameters.get("schema_version") != FIXTURE_SCHEMA
        or parameters.get("fixture_version") != FIXTURE_VERSION
        or parameters.get("fixture_profile") not in SUPPORTED_FIXTURE_PROFILES
        or known_truth.get("schema_version")
        != "experiment1_synthetic_report_fixture_known_truth.v1"
        or coverage.get("schema_version")
        != "experiment1_synthetic_report_fixture_coverage.v1"
        or scientific_input.get("schema_version")
        != "experiment1_synthetic_analysis_input_manifest.v1"
    ):
        raise SyntheticValidationReportError(
            "synthetic_manifest_schema_unsupported",
            "Synthetic fixture report authorities use an incompatible schema or fixture version",
        )
    for value, label in (
        (parameters, "Parameter manifest"),
        (known_truth, "Known truth"),
        (scientific_input, "Analysis-input manifest"),
    ):
        _require_safety(value, label)
    profile = parameters.get("fixture_profile")
    seed = parameters.get("seed")
    if (
        known_truth.get("fixture_profile") != profile
        or known_truth.get("fixture_version") != parameters.get("fixture_version")
        or known_truth.get("seed") != seed
        or coverage.get("profile") != profile
        or scientific_input.get("fixture_version") != parameters.get("fixture_version")
        or known_truth.get("declared_model_parameters") != parameters.get("model")
        or known_truth.get("declared_active_condition_effects_db")
        != (parameters.get("model") or {}).get("active_condition_effects_db")
        or parameters.get("coverage") != coverage
    ):
        raise SyntheticValidationReportError(
            "synthetic_manifest_inconsistent",
            "Synthetic parameters, known truth, coverage, or analysis-input identity disagree",
        )
    design = parameters.get("design")
    if not isinstance(design, dict) or not isinstance(design.get("conditions_hz"), list):
        raise SyntheticValidationReportError(
            "synthetic_manifest_inconsistent", "Synthetic fixture design is invalid"
        )
    try:
        run_count = int(design["run_count"])
        pair_count = int(design["reversal_pair_count"])
        epochs_per_run = int(design["epochs_per_run"])
        epochs_per_condition = int(design["epochs_per_condition_per_run"])
        epoch_count = int(scientific_input["epoch_count"])
    except (KeyError, TypeError, ValueError) as exc:
        raise SyntheticValidationReportError(
            "synthetic_manifest_inconsistent", "Synthetic fixture dimensions are invalid"
        ) from exc
    if (
        scientific_input.get("run_count") != run_count
        or pair_count * 2 != run_count
        or run_count * epochs_per_run != epoch_count
        or len(design["conditions_hz"]) * epochs_per_condition != epochs_per_run
    ):
        raise SyntheticValidationReportError(
            "synthetic_manifest_inconsistent",
            "Synthetic parameter and analysis-input dimensions disagree",
        )
    expected_dimensions = {
        "run_count": run_count,
        "reversal_pair_count": pair_count,
        "epoch_count": epoch_count,
        "epochs_per_run": epochs_per_run,
        "epochs_per_condition_per_run": epochs_per_condition,
        "conditions_hz": list(design["conditions_hz"]),
    }
    if known_truth.get("generated_dataset_dimensions") != expected_dimensions:
        raise SyntheticValidationReportError(
            "synthetic_manifest_inconsistent",
            "Known-truth and parameter-manifest dataset dimensions disagree",
        )
    try:
        verified_report = verify_ordinary_report(report_root)
    except Exception as exc:
        raise SyntheticValidationReportError(
            "ordinary_report_invalid", "The ordinary report body is not a verified publication"
        ) from exc
    report_manifest = verified_report["manifest"]
    analysis_manifest = _json(analysis / "analysis_manifest.json", "Canonical analysis manifest")
    analysis_source = analysis_manifest.get("source_metadata") or {}
    report_source = report_manifest.get("source_state") or {}
    _require_safety(analysis_source, "Analysis manifest")
    _require_safety(report_source, "Ordinary report source state")
    scientific_digest = scientific_input.get("scientific_numeric_content_digest")
    expected_fixture_binding = {
        "fixture_version": parameters["fixture_version"],
        "fixture_profile": profile,
        "seed": seed,
        "scientific_fixture_config_id": parameters["scientific_fixture_config_id"],
        "scientific_numeric_content_identity": scientific_digest,
    }
    if (
        not isinstance(scientific_digest, str)
        or not scientific_digest
        or analysis_source.get("synthetic_fixture") != expected_fixture_binding
        or report_source.get("synthetic_fixture") != expected_fixture_binding
    ):
        raise SyntheticValidationReportError(
            "synthetic_analysis_identity_mismatch",
            "Synthetic fixture parameters and scientific analysis binding disagree",
        )
    report_analysis = report_manifest.get("analysis") or {}
    if (
        analysis_manifest.get("schema_version") != "experiment1_run_level_analysis_manifest.v2"
        or analysis_manifest.get("purpose") != "PIPELINE_TEST"
        or analysis_manifest.get("execution_status") != "complete"
        or report_analysis.get("analysis_id") != analysis_manifest.get("analysis_id")
        or report_analysis.get("analysis_purpose") != "PIPELINE_TEST"
        or report_manifest.get("execution_status") != "complete"
    ):
        raise SyntheticValidationReportError(
            "synthetic_analysis_identity_mismatch",
            "Synthetic analysis and ordinary report identities disagree",
        )
    ordinary_files = {
        "html": report_root / "report.html",
        "markdown": report_root / "report.md",
        "tex": report_root / "report.tex",
    }
    if not all(path.is_file() for path in ordinary_files.values()):
        raise SyntheticValidationReportError(
            "ordinary_report_invalid", "The ordinary report body is incomplete"
        )
    report_summary_path = report_root / "report_summary.v4.json"
    technical_summary_path = report_root / TECHNICAL_SUMMARY_FILENAME
    if not report_summary_path.is_file() or not technical_summary_path.is_file():
        raise SyntheticValidationReportError(
            "ordinary_report_invalid",
            "The ordinary Results Report summary or Technical Summary is incomplete",
        )
    report_summary = _json(report_summary_path, "Ordinary report summary")
    if (
        report_summary.get("schema_version") != "experiment1_report_summary.v4"
        or report_summary.get("report_id") != report_manifest.get("report_id")
        or report_summary.get("analysis_id") != analysis_manifest.get("analysis_id")
        or report_summary.get("scientific_authority") is not False
        or report_summary.get("inference_performed") is not False
    ):
        raise SyntheticValidationReportError(
            "ordinary_report_invalid",
            "The ordinary Results Report summary identity is invalid",
        )
    limitations = _limitation_summary(coverage)
    exercised = [
        row["item"]
        for row in _coverage_rows(coverage)
        if row["status"].casefold().startswith("exercised")
        or row["status"].casefold() == "executed"
    ]
    created = generated_at or datetime.now(timezone.utc).isoformat()
    software = parameters.get("software") or {}
    return {
        "schema_version": "experiment1_synthetic_validation_preamble_data.v1",
        "title": "SYNTHETIC SOFTWARE VALIDATION REPORT",
        "warning": "MATHEMATICALLY GENERATED DATA — NOT EMPIRICAL EEG",
        "generated_at": created,
        "fixture": {
            "schema_version": parameters["schema_version"],
            "fixture_version": parameters["fixture_version"],
            "profile": profile,
            "seed": seed,
            "scenario": parameters.get("scenario"),
            "generator_module": software.get("generator_module"),
            "generator_git_commit": software.get("git_commit"),
            "numpy_version": software.get("numpy_version"),
        },
        "authority": dict(_CORE_SAFETY),
        "design": {
            "run_count": run_count,
            "reversal_pair_count": pair_count,
            "epoch_count": epoch_count,
            "epochs_per_run": epochs_per_run,
            "epochs_per_condition_per_run": epochs_per_condition,
            "conditions_hz": list(design["conditions_hz"]),
            "allocation_id": design.get("allocation_id"),
            "sequence_source": design.get("sequence_source"),
            "sequence_execution_authority": design.get("sequence_execution_authority"),
        },
        "equations": dict(parameters["model"]["equations"]),
        "parameter_rows": _parameter_rows(parameters),
        "effect_rows": _effect_rows(parameters),
        "fixture_design_intent": {
            "scenario": parameters.get("scenario"),
            "injected_edge_cases": list(parameters["model"].get("injected_edge_cases") or []),
        },
        "scope": _dedupe(exercised),
        "limitations": _dedupe(limitations),
        "coverage_rows": _coverage_summary_rows(coverage),
        "reproducibility": {
            "analysis_id": analysis_manifest.get("analysis_id"),
            "analysis_software_version": analysis_manifest.get("software_version"),
            "analysis_git_commit": analysis_manifest.get("git_commit"),
            "analysis_configuration": analysis_manifest.get("analysis_configuration"),
            "ordinary_report_id": report_manifest.get("report_id"),
            "ordinary_report_software": report_manifest.get("software"),
            "ordinary_renderer": report_manifest.get("renderer"),
            "ordinary_report_configuration": report_manifest.get("report_configuration"),
            "synthetic_wrapper_version": SYNTHETIC_REPORT_VERSION,
            "synthetic_wrapper_git_commit": _git_commit(),
        },
        "artifacts": {
            "parameters": _descriptor(root, parameters_path, parameters),
            "known_truth": _descriptor(root, known_truth_path, known_truth),
            "coverage": _descriptor(root, coverage_path, coverage),
            "analysis_input": _descriptor(root, input_path, scientific_input),
            "analysis": _descriptor(root, analysis / "analysis_manifest.json", analysis_manifest),
            "ordinary_report": _descriptor(
                root, report_root / "report_manifest.json", report_manifest
            ),
        },
        "ordinary_files": {
            key: {
                "path": path,
                "relative_path": _relative(root, path),
                "byte_sha256": file_sha256(path),
                "byte_size": path.stat().st_size,
            }
            for key, path in ordinary_files.items()
        },
        "ordinary_report_root": report_root,
        "ordinary_report_summary": report_summary,
        "ordinary_technical_summary": {
            "path": technical_summary_path,
            "byte_sha256": file_sha256(technical_summary_path),
            "byte_size": technical_summary_path.stat().st_size,
        },
    }


def _html_table(headers: list[str], rows: list[list[object]]) -> str:
    head = "".join(f"<th>{html_escape(header)}</th>" for header in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{html_escape(_display(value))}</td>" for value in row) + "</tr>"
        for row in rows
    )
    return (
        '<div style="overflow-x:auto"><table style="width:100%;table-layout:fixed;border-collapse:collapse">'
        f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"
    )


def render_synthetic_preamble_html(data: dict) -> str:
    design = data["design"]
    authority_rows = [[key, value] for key, value in data["authority"].items()]
    parameter_rows = [
        [row["parameter"], row["value"], row["unit"], row["role"]]
        for row in data["parameter_rows"]
    ]
    effect_rows = [
        [row["condition_hz"], row["harmonic"], row["sd_db"], row["wireless_db"], row["component_id"]]
        for row in data["effect_rows"]
    ]
    coverage_rows = [
        [row["category"], row["status"]] for row in data["coverage_rows"]
    ]
    equations = "".join(
        f"<dt><strong>{html_escape(name.replace('_', ' ').title())}</strong></dt>"
        f"<dd><code style=\"white-space:normal;overflow-wrap:anywhere\">{html_escape(value)}</code></dd>"
        for name, value in data["equations"].items()
    )
    return "\n".join(
        [
            _HTML_START,
            '<section class="synthetic-validation-preamble" data-synthetic-validation="true" '
            'style="box-sizing:border-box;max-width:1100px;margin:0 auto 2rem;padding:1.25rem;overflow-wrap:anywhere">',
            '<div role="alert" style="border:4px solid #991b1b;background:#fff1f2;color:#450a0a;padding:1rem;margin-bottom:1.25rem">',
            f'<h1 style="margin:.1rem 0 .5rem">{html_escape(data["title"])}</h1>',
            f'<p style="font-size:1.2rem;font-weight:800;margin:.25rem 0">{html_escape(data["warning"])}</p>',
            '<p>This document was generated solely to test the Experiment 1 software pipeline and reporting procedure using mathematically generated synthetic data.</p>',
            '<p>It contains no participant EEG data and must not be interpreted as empirical evidence for or against the scientific hypotheses of Experiment 1. It is not scientific evidence.</p>',
            '<p>The scientific analyses, tables, figures, and report body below are produced by the same software pathways intended for real Experiment 1 reporting, but their inputs in this document are synthetic.</p>',
            '</div>',
            '<h2>Validation Scope</h2>'
            f'<p>This fixture exercises deterministic mathematical analysis-ready input generation, the complete {design["run_count"]}-Run-equivalent structure, canonical statistical analysis, analysis-to-report integration, tables, figures, and HTML/Markdown/TeX export.</p>',
            '<h2>Validation Limitations</h2><p>This fast fixture does not test the upstream physical/raw-acquisition path:</p><ul>'
            + "".join(f"<li>{html_escape(value)}</li>" for value in data["limitations"])
            + '</ul><p><strong>This does not replace the final full raw synthetic campaign.</strong></p>',
            '<h2>Scientific Authority Firewall</h2>'
            + _html_table(["Field", "Value"], authority_rows)
            + '<p>This report cannot authorize Main Experiment collection, satisfy technical validation, create or consume Main Experiment slots, or serve as participant evidence.</p>',
            '<h2>Generated Dataset Shape</h2><p>'
            f'{design["run_count"]} Runs; {design["reversal_pair_count"]} odd/even reversal pairs; '
            f'{design["epoch_count"]} retained epochs; {design["epochs_per_run"]} epochs per Run; '
            f'{design["epochs_per_condition_per_run"]} epochs per condition per Run; conditions '
            f'{html_escape(", ".join(str(value) for value in design["conditions_hz"]))} Hz.</p>'
            f'<p>Sequence source: <code>{html_escape(_display(design["sequence_source"]))}</code>. '
            'The frozen canonical allocation structure is used without invoking the Main slot engine.</p>',
            '<h2>Reproducibility</h2>'
            + _html_table(
                ["Field", "Value"],
                [["generated_at", data["generated_at"]]]
                + [[f"fixture.{key}", value] for key, value in data["fixture"].items()]
                + [[key, value] for key, value in data["reproducibility"].items()],
            )
            + '<p>Identical profile, parameters, seed, and generator version produce the same mathematical inputs under the fixture determinism contract.</p>',
            '<h2>Mathematical Generator Model</h2><dl>' + equations + '</dl>',
            '<h2>Independent Generator Parameters</h2>'
            + _html_table(["Parameter", "Value", "Unit", "Role / description"], parameter_rows),
            '<h2>DECLARED SYNTHETIC INPUT EFFECTS</h2><p>These are generator inputs, not observed or recovered effects.</p>'
            + _html_table(["Condition (Hz)", "Harmonic", "SD (dB)", "Wireless (dB)", "Component"], effect_rows),
            '<h2>Generator Truth and Analysis Output</h2><p>Generator truth records parameters deliberately used to create the synthetic observations. The ordinary report body contains estimates and statistics recovered independently by the canonical scientific analysis. No p-value or fitted coefficient is declared as known truth, and this report applies no new recovery-accuracy pass/fail criterion.</p>',
            '<h2>Fixture Design Intent</h2><p>'
            + html_escape(_display(data["fixture_design_intent"]["scenario"]))
            + '</p><ul>'
            + "".join(
                f"<li>{html_escape(value)}</li>"
                for value in data["fixture_design_intent"]["injected_edge_cases"]
            )
            + '</ul><p>These are fixture design intentions, not expected scientific conclusions.</p>',
            '<h2>Software Path Coverage</h2>'
            + _html_table(["Category", "Status"], coverage_rows)
            + '<p>Full structured coverage: <code>report_summary.v4.json#/synthetic_fixture/coverage</code>.</p>',
            '<h2>Reproducibility Interfaces</h2><p>AI/audit snapshot: '
            '<code>report_summary.v4.json</code>. Human engineering overview: '
            '<code>technical_summary.md</code>. Exact manifest identities and hashes are in those interfaces.</p>',
            '<div style="border-top:4px solid #1d4ed8;margin-top:1.5rem;padding-top:1rem">'
            '<h2 style="color:#1e3a8a">NORMAL EXPERIMENT 1 REPORT OUTPUT FROM SYNTHETIC INPUTS</h2>'
            '<p>Everything following this transition is the unchanged ordinary Experiment 1 report output operating on the synthetic analysis results.</p></div>',
            '</section>',
            '<div aria-label="Synthetic software validation marker" style="position:fixed;right:8px;bottom:6px;z-index:9999;padding:2px 6px;border:1px solid #991b1b;background:#fff;color:#7f1d1d;font:700 9px system-ui,sans-serif;letter-spacing:.04em">SYNTHETIC SOFTWARE VALIDATION</div>',
            _HTML_END,
        ]
    ) + "\n"


def _markdown_safe(value: object) -> str:
    return (
        _display(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("|", "\\|")
        .replace("`", "\\`")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _markdown_table(headers: list[str], rows: list[list[object]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    lines.extend("| " + " | ".join(_markdown_safe(value) for value in row) + " |" for row in rows)
    return "\n".join(lines)


def render_synthetic_preamble_markdown(data: dict) -> str:
    design = data["design"]
    lines = [
        _MARKDOWN_START,
        f"# {data['title']}",
        "",
        f"> **{data['warning']}**",
        ">",
        "> This document was generated solely to test the Experiment 1 software pipeline and reporting procedure using mathematically generated synthetic data.",
        ">",
        "> It contains no participant EEG data and is not empirical EEG or scientific evidence for or against the Experiment 1 hypotheses.",
        "> It is not scientific evidence.",
        ">",
        "> The analyses, tables, figures, and ordinary report body use the same software pathways intended for real Experiment 1 reporting, but their inputs here are synthetic.",
        "",
        "## Validation Scope",
        "",
        f"This fixture exercises deterministic mathematical analysis-ready input generation, the complete {design['run_count']}-Run-equivalent structure, canonical statistical analysis, analysis-to-report integration, tables, figures, and HTML/Markdown/TeX export.",
        "",
        "## Validation Limitations",
        "",
        *[f"- {_markdown_safe(value)}" for value in data["limitations"]],
        "",
        "**This does not replace the final full raw synthetic campaign.**",
        "",
        "## Scientific Authority Firewall",
        "",
        _markdown_table(["Field", "Value"], [[key, value] for key, value in data["authority"].items()]),
        "",
        "This report cannot authorize Main Experiment collection, satisfy technical validation, create or consume Main Experiment slots, or serve as participant evidence.",
        "",
        "## Generated Dataset Shape",
        "",
        f"{design['run_count']} Runs; {design['reversal_pair_count']} odd/even reversal pairs; {design['epoch_count']} retained epochs; {design['epochs_per_run']} epochs per Run; {design['epochs_per_condition_per_run']} epochs per condition per Run; conditions {', '.join(str(value) for value in design['conditions_hz'])} Hz.",
        "",
        f"Sequence source: `{_markdown_safe(design['sequence_source'])}`. The frozen canonical allocation structure is used without invoking the Main slot engine.",
        "",
        "## Reproducibility",
        "",
        _markdown_table(
            ["Field", "Value"],
            [["generated_at", data["generated_at"]]]
            + [[f"fixture.{key}", value] for key, value in data["fixture"].items()]
            + [[key, value] for key, value in data["reproducibility"].items()],
        ),
        "",
        "Identical profile, parameters, seed, and generator version produce the same mathematical inputs under the fixture determinism contract.",
        "",
        "## Mathematical Generator Model",
        "",
    ]
    for name, equation in data["equations"].items():
        lines.extend(
            [
                f"**{_markdown_safe(name.replace('_', ' ').title())}**",
                "",
                f"`{_markdown_safe(equation)}`",
                "",
            ]
        )
    lines.extend(
        [
            "## Independent Generator Parameters",
            "",
            _markdown_table(
                ["Parameter", "Value", "Unit", "Role / description"],
                [[row["parameter"], row["value"], row["unit"], row["role"]] for row in data["parameter_rows"]],
            ),
            "",
            "## DECLARED SYNTHETIC INPUT EFFECTS",
            "",
            "These are generator inputs, not observed or recovered effects.",
            "",
            _markdown_table(
                ["Condition (Hz)", "Harmonic", "SD (dB)", "Wireless (dB)", "Component"],
                [[row["condition_hz"], row["harmonic"], row["sd_db"], row["wireless_db"], row["component_id"]] for row in data["effect_rows"]],
            ),
            "",
            "## Generator Truth and Analysis Output",
            "",
            "Generator truth records parameters deliberately used to create the synthetic observations. The ordinary report body contains estimates and statistics recovered independently by the canonical scientific analysis. No p-value or fitted coefficient is declared as known truth, and this report applies no new recovery-accuracy pass/fail criterion.",
            "",
            "## Fixture Design Intent",
            "",
            _markdown_safe(data["fixture_design_intent"]["scenario"]),
            "",
            *[
                f"- {_markdown_safe(value)}"
                for value in data["fixture_design_intent"]["injected_edge_cases"]
            ],
            "",
            "These are fixture design intentions, not expected scientific conclusions.",
            "",
            "## Software Path Coverage",
            "",
            _markdown_table(
                ["Category", "Status"],
                [[row["category"], row["status"]] for row in data["coverage_rows"]],
            ),
            "",
            "Full structured coverage: `report_summary.v4.json#/synthetic_fixture/coverage`.",
            "",
            "## Reproducibility Interfaces",
            "",
            "AI/audit snapshot: `report_summary.v4.json`. Human engineering overview: `technical_summary.md`. Exact manifest identities and hashes are in those interfaces.",
            "",
            "---",
            "",
            "# NORMAL EXPERIMENT 1 REPORT OUTPUT FROM SYNTHETIC INPUTS",
            "",
            "Everything following this transition is the unchanged ordinary Experiment 1 report output operating on the synthetic analysis results.",
            "",
            _MARKDOWN_END,
            "",
        ]
    )
    return "\n".join(lines)


def _tex_table(headers: list[str], rows: list[list[object]], widths: list[str]) -> str:
    column_spec = "".join(f"p{{{width}\\textwidth}}" for width in widths)
    lines = [r"\begin{longtable}{" + column_spec + "}", " & ".join(tex_escape(value) for value in headers) + r" \\ \hline"]
    lines.extend(" & ".join(tex_escape(_display(value)) for value in row) + r" \\" for row in rows)
    lines.append(r"\end{longtable}")
    return "\n".join(lines)


def render_synthetic_preamble_tex(data: dict) -> str:
    design = data["design"]
    lines = [
        _TEX_START,
        r"\pagestyle{fancy}\fancyfoot[C]{\textbf{SYNTHETIC SOFTWARE VALIDATION}}",
        r"\begin{center}",
        r"\fbox{\begin{minipage}{0.92\textwidth}\centering",
        r"{\Large\bfseries " + tex_escape(data["title"]) + r"}\par\medskip",
        r"{\large\bfseries " + tex_escape(data["warning"]) + r"}\par\medskip",
        tex_escape("This document was generated solely to test the Experiment 1 software pipeline and reporting procedure using mathematically generated synthetic data.") + r"\par\medskip",
        tex_escape("It contains no participant EEG data and is not empirical EEG or scientific evidence for or against the Experiment 1 hypotheses.") + r"\par\medskip",
        tex_escape("It is not scientific evidence.") + r"\par\medskip",
        tex_escape("The analyses, tables, figures, and ordinary report body use the same software pathways intended for real Experiment 1 reporting, but their inputs here are synthetic."),
        r"\end{minipage}}",
        r"\end{center}",
        r"\section*{Validation Scope}",
        tex_escape(f"This fixture exercises deterministic mathematical analysis-ready input generation, the complete {design['run_count']}-Run-equivalent structure, canonical statistical analysis, analysis-to-report integration, tables, figures, and HTML/Markdown/TeX export."),
        r"\section*{Validation Limitations}",
        r"\begin{itemize}",
        *[r"\item " + tex_escape(value) for value in data["limitations"]],
        r"\end{itemize}",
        r"\textbf{" + tex_escape("This does not replace the final full raw synthetic campaign.") + "}",
        r"\section*{Scientific Authority Firewall}",
        _tex_table(["Field", "Value"], [[key, value] for key, value in data["authority"].items()], ["0.40", "0.54"]),
        tex_escape("This report cannot authorize Main Experiment collection, satisfy technical validation, create or consume Main Experiment slots, or serve as participant evidence."),
        r"\section*{Generated Dataset Shape}",
        tex_escape(f"{design['run_count']} Runs; {design['reversal_pair_count']} odd/even reversal pairs; {design['epoch_count']} retained epochs; {design['epochs_per_run']} epochs per Run; {design['epochs_per_condition_per_run']} epochs per condition per Run; conditions {', '.join(str(value) for value in design['conditions_hz'])} Hz."),
        "\n" + tex_escape(f"Sequence source: {design['sequence_source']}. The frozen canonical allocation structure is used without invoking the Main slot engine."),
        r"\section*{Reproducibility}",
        _tex_table(
            ["Field", "Value"],
            [["generated_at", data["generated_at"]]]
            + [[f"fixture.{key}", value] for key, value in data["fixture"].items()]
            + [[key, value] for key, value in data["reproducibility"].items()],
            ["0.38", "0.56"],
        ),
        tex_escape("Identical profile, parameters, seed, and generator version produce the same mathematical inputs under the fixture determinism contract."),
        r"\section*{Mathematical Generator Model}",
    ]
    for name, equation in data["equations"].items():
        lines.extend(
            [
                r"\textbf{" + tex_escape(name.replace("_", " ").title()) + r"}\\",
                r"\begin{quote}\ttfamily " + tex_escape(equation) + r"\end{quote}",
            ]
        )
    lines.extend(
        [
            r"\section*{Independent Generator Parameters}",
            r"\small",
            _tex_table(
                ["Parameter", "Value", "Unit", "Role / description"],
                [[row["parameter"], row["value"], row["unit"], row["role"]] for row in data["parameter_rows"]],
                ["0.27", "0.28", "0.14", "0.25"],
            ),
            r"\normalsize",
            r"\section*{DECLARED SYNTHETIC INPUT EFFECTS}",
            tex_escape("These are generator inputs, not observed or recovered effects."),
            _tex_table(
                ["Condition (Hz)", "Harmonic", "SD (dB)", "Wireless (dB)", "Component"],
                [[row["condition_hz"], row["harmonic"], row["sd_db"], row["wireless_db"], row["component_id"]] for row in data["effect_rows"]],
                ["0.15", "0.13", "0.13", "0.16", "0.35"],
            ),
            r"\section*{Generator Truth and Analysis Output}",
            tex_escape("Generator truth records parameters deliberately used to create the synthetic observations. The ordinary report body contains estimates and statistics recovered independently by the canonical scientific analysis. No p-value or fitted coefficient is declared as known truth, and this report applies no new recovery-accuracy pass/fail criterion."),
            r"\section*{Fixture Design Intent}",
            tex_escape(data["fixture_design_intent"]["scenario"]),
            r"\begin{itemize}",
            *[r"\item " + tex_escape(value) for value in data["fixture_design_intent"]["injected_edge_cases"]],
            r"\end{itemize}",
            tex_escape("These are fixture design intentions, not expected scientific conclusions."),
            r"\section*{Software Path Coverage}",
            r"\small",
            _tex_table(
                ["Category", "Status"],
                [[row["category"], row["status"]] for row in data["coverage_rows"]],
                ["0.48", "0.46"],
            ),
            r"\normalsize",
            tex_escape("Full structured coverage: report_summary.v4.json#/synthetic_fixture/coverage."),
            r"\section*{Reproducibility Interfaces}",
            tex_escape("AI/audit snapshot: report_summary.v4.json. Human engineering overview: technical_summary.md. Exact manifest identities and hashes are in those interfaces."),
            r"\clearpage",
            r"\begin{center}{\Large\bfseries " + tex_escape("NORMAL EXPERIMENT 1 REPORT OUTPUT FROM SYNTHETIC INPUTS") + r"}\end{center}",
            tex_escape("Everything following this transition is the unchanged ordinary Experiment 1 report output operating on the synthetic analysis results."),
            r"\clearpage",
            _TEX_END,
            "",
        ]
    )
    return "\n".join(lines)


def _copy_with_insertion(source: Path, destination: Path, marker: bytes, insertion: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as input_stream, destination.open("wb") as output_stream:
        buffered = b""
        while marker not in buffered:
            chunk = input_stream.read(65536)
            if not chunk:
                raise SyntheticValidationReportError(
                    "ordinary_report_boundary_missing",
                    f"Ordinary report boundary was not found in {source.name}",
                )
            buffered += chunk
            if len(buffered) > 2 * 1024 * 1024:
                raise SyntheticValidationReportError(
                    "ordinary_report_boundary_missing",
                    f"Ordinary report boundary was not found near the start of {source.name}",
                )
        offset = buffered.index(marker) + len(marker)
        output_stream.write(buffered[:offset])
        output_stream.write(insertion)
        output_stream.write(buffered[offset:])
        shutil.copyfileobj(input_stream, output_stream, length=1024 * 1024)


def remove_synthetic_preamble(value: str, format_name: str) -> str:
    """Remove only the wrapper insertion, recovering the exact ordinary file."""

    markers = {
        "html": (_HTML_START, _HTML_END),
        "markdown": (_MARKDOWN_START, _MARKDOWN_END),
        "tex": (_TEX_START, _TEX_END),
    }
    try:
        start, end = markers[format_name]
        left, remainder = value.split(start, 1)
        _, right = remainder.split(end, 1)
    except (KeyError, ValueError) as exc:
        raise SyntheticValidationReportError(
            "synthetic_preamble_boundary_invalid", "Synthetic preamble markers are missing or ambiguous"
        ) from exc
    return left + right.removeprefix("\n")


def generate_synthetic_validation_report(
    fixture_root: str | Path,
    ordinary_report_root: str | Path,
    analysis_root: str | Path,
    *,
    generated_at: str | None = None,
    destination_name: str = SYNTHETIC_REPORT_DIRECTORY,
) -> dict:
    """Publish synthetic front matter plus exact saved ordinary report files."""

    started = time.perf_counter()
    root = Path(fixture_root).resolve(strict=False)
    if not re.fullmatch(
        r"synthetic_validation_report(?:_[A-Za-z0-9][A-Za-z0-9._-]*)?",
        destination_name,
    ):
        raise SyntheticValidationReportError(
            "synthetic_report_destination_invalid",
            "Synthetic validation report destination must be a supported local name",
        )
    data = build_synthetic_preamble_data(
        root, ordinary_report_root, analysis_root, generated_at=generated_at
    )
    destination = root / destination_name
    if destination.exists():
        raise SyntheticValidationReportError(
            "synthetic_report_exists", "Synthetic validation report output already exists"
        )
    staging = root / f".tmp-synthetic-validation-{uuid.uuid4().hex[:10]}"
    staging.mkdir(parents=False, exist_ok=False)
    try:
        preambles = {
            "html": render_synthetic_preamble_html(data),
            "markdown": render_synthetic_preamble_markdown(data),
            "tex": render_synthetic_preamble_tex(data),
        }
        boundaries = {
            "html": b"</head><body>",
            "markdown": b"",
            "tex": b"\\begin{document}",
        }
        output_files = []
        for format_name, filename in SYNTHETIC_REPORT_FILENAMES.items():
            source = data["ordinary_files"][format_name]["path"]
            target = staging / filename
            insertion = preambles[format_name].encode("utf-8")
            if format_name == "markdown":
                with target.open("wb") as output_stream, source.open("rb") as input_stream:
                    output_stream.write(insertion)
                    shutil.copyfileobj(input_stream, output_stream, length=1024 * 1024)
            else:
                _copy_with_insertion(source, target, boundaries[format_name], insertion)
            media_type = {
                "html": "text/html; charset=utf-8",
                "markdown": "text/markdown; charset=utf-8",
                "tex": "application/x-tex; charset=utf-8",
            }[format_name]
            output_files.append(
                {
                    "role": f"synthetic_validation_report_{format_name}",
                    "relative_path": filename,
                    "media_type": media_type,
                    "byte_size": target.stat().st_size,
                    "byte_sha256": file_sha256(target),
                    "ordinary_body_byte_sha256": data["ordinary_files"][format_name]["byte_sha256"],
                    "ordinary_body_byte_size": data["ordinary_files"][format_name]["byte_size"],
                    "preamble_contribution_bytes": target.stat().st_size - source.stat().st_size,
                }
            )
        technical_summary_target = staging / TECHNICAL_SUMMARY_FILENAME
        technical_summary_target.write_text(
            render_technical_summary(
                data["ordinary_report_summary"],
                supplemental_artifacts=data["artifacts"],
            ),
            encoding="utf-8",
        )
        output_files.append(
            {
                "role": "synthetic_validation_technical_summary_markdown",
                "relative_path": TECHNICAL_SUMMARY_FILENAME,
                "media_type": "text/markdown; charset=utf-8",
                "byte_size": technical_summary_target.stat().st_size,
                "byte_sha256": file_sha256(technical_summary_target),
                "ordinary_summary_byte_sha256": data["ordinary_technical_summary"][
                    "byte_sha256"
                ],
                "ordinary_summary_byte_size": data["ordinary_technical_summary"][
                    "byte_size"
                ],
                "synthetic_context": "rendered_from_same_report_summary_with_fixture_authorities",
            }
        )
        report_summary_target = staging / "report_summary.v4.json"
        shutil.copyfile(
            data["ordinary_report_root"] / "report_summary.v4.json",
            report_summary_target,
        )
        output_files.append(
            {
                "role": "report_summary",
                "relative_path": "report_summary.v4.json",
                "media_type": "application/json",
                "byte_size": report_summary_target.stat().st_size,
                "byte_sha256": file_sha256(report_summary_target),
            }
        )
        ordinary_figures = data["ordinary_report_root"] / "figures"
        figure_files = []
        if ordinary_figures.is_dir():
            for source in sorted(ordinary_figures.iterdir(), key=lambda path: path.name):
                if not source.is_file() or source.suffix.lower() != ".svg":
                    raise SyntheticValidationReportError(
                        "ordinary_report_invalid", "Ordinary report figure directory is invalid"
                    )
                target = staging / "figures" / source.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                figure_files.append(
                    {
                        "relative_path": target.relative_to(staging).as_posix(),
                        "media_type": "image/svg+xml; charset=utf-8",
                        "byte_size": target.stat().st_size,
                        "byte_sha256": file_sha256(target),
                        "ordinary_figure_byte_sha256": file_sha256(source),
                    }
                )
        manifest = {
            "schema_version": SYNTHETIC_REPORT_SCHEMA,
            "report_version": SYNTHETIC_REPORT_VERSION,
            "generated_at": data["generated_at"],
            **_CORE_SAFETY,
            "purpose": "PIPELINE_TEST",
            "fixture": data["fixture"],
            "parameter_manifest": data["artifacts"]["parameters"],
            "known_truth": data["artifacts"]["known_truth"],
            "coverage": data["artifacts"]["coverage"],
            "analysis_input": data["artifacts"]["analysis_input"],
            "canonical_analysis": data["artifacts"]["analysis"],
            "ordinary_report_body": {
                **data["artifacts"]["ordinary_report"],
                "analysis_id": data["reproducibility"]["analysis_id"],
                "report_id": data["reproducibility"]["ordinary_report_id"],
                "reuse_method": "front_matter_inserted_into_exact_saved_ordinary_output_bytes",
                "analysis_rerun": False,
            },
            "software": {
                "git_commit": _git_commit(),
                "generator": "eeg.testing.synthetic_validation_report",
                "version": SYNTHETIC_REPORT_VERSION,
            },
            "output_files": output_files,
            "figure_files": figure_files,
            "preamble_contribution_bytes": sum(
                item.get("preamble_contribution_bytes", 0) for item in output_files
            ),
            "report_volume_optimization": "results_report_technical_summary_and_ai_snapshot_separated",
            "execution_status": "complete",
        }
        manifest_path = staging / REPORT_MANIFEST_FILENAME
        manifest_path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    elapsed = time.perf_counter() - started
    return {
        "schema_version": "experiment1_synthetic_validation_report_result.v1",
        "path": str(destination),
        "manifest": str(destination / REPORT_MANIFEST_FILENAME),
        "html": str(destination / SYNTHETIC_REPORT_FILENAMES["html"]),
        "markdown": str(destination / SYNTHETIC_REPORT_FILENAMES["markdown"]),
        "tex": str(destination / SYNTHETIC_REPORT_FILENAMES["tex"]),
        "technical_summary": str(destination / TECHNICAL_SUMMARY_FILENAME),
        "report_summary": str(destination / "report_summary.v4.json"),
        "elapsed_seconds": elapsed,
        "output_sizes_bytes": {
            item["role"]: item["byte_size"] for item in manifest["output_files"]
        },
        "preamble_contribution_bytes": manifest["preamble_contribution_bytes"],
        "ordinary_analysis_reused": True,
    }


__all__ = [
    "SYNTHETIC_REPORT_SCHEMA",
    "SYNTHETIC_REPORT_VERSION",
    "SyntheticValidationReportError",
    "build_synthetic_preamble_data",
    "generate_synthetic_validation_report",
    "remove_synthetic_preamble",
    "render_synthetic_preamble_html",
    "render_synthetic_preamble_markdown",
    "render_synthetic_preamble_tex",
]
