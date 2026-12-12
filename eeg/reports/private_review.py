"""Explicit, development-only publication of two curated review generations."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from eeg.contracts.canonical_json import file_sha256_hex

from .contracts import ReportError

from eeg.testing.synthetic_report_fixture import (
    DEFAULT_SEED,
    SCIENTIFIC_FIXTURE_CONFIG_ID,
)
from .ordinary import is_pre_d75_manifest, verify_ordinary_report


SCENARIO_EXPECTATIONS = {
    "mixed": ("mixed", None),
    "strong_positive": ("strong_positive", (12, 0, 0)),
    "global_null": ("global_null", (0, 12, 0)),
    "primary_valid_lmm_not_evaluable": ("primary_valid_lmm_not_evaluable", None),
}
_ROOT_FILES = {
    "report.pdf", "report.tex", "report.html", "report.md",
    "report_appendix.pdf", "report_appendix.tex", "report_appendix.html", "report_appendix.md",
    "report_manifest.json", "report_summary.v4.json", "technical_summary.md",
    "decision_index.html", "decision_index.md",
}
_DECISION_INDEX_FILES = {"decision_index.html", "decision_index.md"}
_REQUIRED_ROOT_FILES = _ROOT_FILES - {"report.pdf", "report_appendix.pdf"} - _DECISION_INDEX_FILES


def _is_reparse(path: Path) -> bool:
    attributes = getattr(path.lstat(), "st_file_attributes", 0)
    return path.is_symlink() or bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ReportError("review_snapshot_source_invalid", f"Unreadable JSON: {path.name}") from exc
    if not isinstance(value, dict):
        raise ReportError("review_snapshot_source_invalid", f"JSON object required: {path.name}")
    return value


def _validate_scenario(name: str, root: Path) -> dict:
    if name not in SCENARIO_EXPECTATIONS:
        raise ReportError("review_snapshot_source_invalid", f"Unsupported review scenario: {name}")
    profile, expected_counts = SCENARIO_EXPECTATIONS[name]
    verified = verify_ordinary_report(root, expected_report_id=root.name)
    manifest = verified["manifest"]
    if manifest.get("execution_status") != "complete":
        raise ReportError("review_snapshot_source_invalid", "Review source is not a complete report")
    analysis = manifest.get("analysis") or {}
    analysis_id = analysis.get("analysis_id")
    purpose = "PIPELINE_TEST"
    if not isinstance(analysis_id, str) or analysis.get("analysis_purpose") != purpose:
        raise ReportError("review_snapshot_source_invalid", "Review source analysis or purpose mismatch")
    if manifest.get("repeats_report_id") is not None:
        raise ReportError("review_snapshot_source_invalid", "Review source must be a fresh current-policy publication")
    summary = _json(root / "report_summary.v4.json")
    if summary.get("analysis_id") != analysis_id or summary.get("report_id") != root.name:
        raise ReportError("review_snapshot_source_invalid", "Review summary identity mismatch")
    decisions = [str(item.get("result_state")) for item in summary.get("key_results") or [] if isinstance(item, dict)]
    reject = decisions.count("Reject H0")
    fail = decisions.count("Fail to reject H0")
    not_evaluable = decisions.count("Not evaluable")
    observed_counts = (reject, fail, not_evaluable)
    if (expected_counts is not None and observed_counts != expected_counts) or len(decisions) != 12:
        raise ReportError("review_snapshot_source_invalid", "Review source decision count mismatch")
    fixture = summary.get("synthetic_fixture") or {}
    if fixture.get("profile") != profile:
        raise ReportError("review_snapshot_source_invalid", "Review source fixture profile mismatch")
    if fixture.get("seed") != DEFAULT_SEED:
        raise ReportError(
            "review_snapshot_source_invalid",
            "Curated review sources must use the frozen v5 scientific-fixture seed",
        )
    if fixture.get("scientific_fixture_config_id") != SCIENTIFIC_FIXTURE_CONFIG_ID:
        raise ReportError(
            "review_snapshot_source_invalid",
            "Curated review sources must declare the frozen scientific-fixture configuration",
        )
    if name == "primary_valid_lmm_not_evaluable":
        diagnostics = summary.get("model_diagnostics") or {}
        if diagnostics.get("complete_model_count") != 0 or not_evaluable != 0:
            raise ReportError("review_snapshot_source_invalid", "LMM-failure scenario semantics mismatch")
    pdf_state = manifest.get("pdf") or {"status": "not_requested"}
    pdf_page_count = (pdf_state.get("compiler") or {}).get("page_count")
    if pdf_state.get("status") == "complete" and (
        not isinstance(pdf_page_count, int) or pdf_page_count < 1
    ):
        raise ReportError("review_snapshot_source_invalid", "Review source PDF page count is unavailable")
    return {
        "scenario": name,
        "role_profile": profile,
        "source_analysis_id": analysis_id,
        "baseline_report_id": None,
        "new_report_id": root.name,
        "purpose": purpose,
        "reject_h0_count": reject,
        "fail_to_reject_h0_count": fail,
        "not_evaluable_count": not_evaluable,
        "expected_primary_counts": {
            "reject_h0": reject if expected_counts is None else expected_counts[0],
            "fail_to_reject_h0": fail if expected_counts is None else expected_counts[1],
            "not_evaluable": not_evaluable if expected_counts is None else expected_counts[2],
        },
        "pdf_page_count": pdf_page_count,
        "pdf_status": pdf_state.get("status"),
        "renderer": manifest.get("renderer"),
        "report_configuration": manifest.get("report_configuration"),
        "pdf": manifest.get("pdf"),
    }


def _allowed_files(root: Path) -> list[Path]:
    root = root.resolve(strict=True)
    if _is_reparse(root):
        raise ReportError("review_snapshot_source_invalid", "Review source root is a link or reparse point")
    allowed: list[Path] = []
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        relative = path.relative_to(root).as_posix()
        if _is_reparse(path):
            raise ReportError(
                "review_snapshot_source_invalid",
                f"Review source contains a link or reparse point: {relative}",
            )
        if path.is_dir():
            if relative not in {"figures", "figures_pdf", "appendix_figures", "appendix_figures_pdf"}:
                raise ReportError(
                    "review_snapshot_source_invalid",
                    f"Review source contains unsupported directory: {relative}",
                )
            continue
        parts = PurePosixPath(relative).parts
        supported = (
            relative in _ROOT_FILES
            or (len(parts) == 2 and parts[0] == "figures" and relative.endswith(".svg"))
            or (len(parts) == 2 and parts[0] == "figures_pdf" and relative.endswith(".pdf"))
            or (len(parts) == 2 and parts[0] == "appendix_figures" and relative.endswith(".svg"))
            or (len(parts) == 2 and parts[0] == "appendix_figures_pdf" and relative.endswith(".pdf"))
        )
        if not supported:
            raise ReportError("review_snapshot_source_invalid", f"Review source contains unsupported path: {relative}")
        if path.resolve(strict=True).parent not in {root, root / "figures", root / "figures_pdf", root / "appendix_figures", root / "appendix_figures_pdf"}:
            raise ReportError("review_snapshot_source_invalid", "Review source path escapes its completed report root")
        allowed.append(path)
    relative_set = {path.relative_to(root).as_posix() for path in allowed}
    required = set(_REQUIRED_ROOT_FILES)
    # the decision index is part of every report, bar one whose manifest
    # marks it as generated before (the field decides, not the file's absence).
    if not is_pre_d75_manifest(_json(root / "report_manifest.json")):
        required |= _DECISION_INDEX_FILES
    if not required.issubset(relative_set) or not any(name.startswith("figures/") for name in relative_set):
        raise ReportError("review_snapshot_source_invalid", "Review source is missing curated report artifacts")
    return allowed


def _directory_bytes(root: Path) -> int:
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def _uses_golden_scientific_seed(root: Path) -> bool:
    if not root.is_dir():
        return False
    try:
        seeds = {
            _json(root / name / "report_summary.v4.json")
            .get("synthetic_fixture", {})
            .get("seed")
            for name in SCENARIO_EXPECTATIONS
        }
    except (OSError, ReportError):
        return False
    return seeds == {DEFAULT_SEED}


def publish_private_review_snapshots(
    review_root: str | Path,
    scenario_roots: dict[str, str | Path],
    *,
    development_source_commit: str,
) -> dict:
    """Publish corrected current while retaining the stable golden-seed baseline."""

    if len(development_source_commit) != 40 or any(char not in "0123456789abcdef" for char in development_source_commit):
        raise ReportError("review_snapshot_source_invalid", "Development source commit must be a lowercase 40-character Git ID")
    expected_names = set(SCENARIO_EXPECTATIONS)
    if set(scenario_roots) != expected_names:
        raise ReportError("review_snapshot_source_invalid", "Review scenario set is not explicit and complete")
    target_root = Path(review_root).resolve(strict=False)
    target_root.mkdir(parents=True, exist_ok=True)
    current = target_root / "synthetic_report_current"
    previous = target_root / "synthetic_report_previous"
    staging = target_root / f".tmp-review-current-{uuid.uuid4().hex[:10]}"
    if staging.exists():
        raise ReportError("review_snapshot_publication_failure", "Review snapshot staging path exists")
    inspections: list[tuple[str, Path, dict, list[Path]]] = []
    for name, supplied in scenario_roots.items():
        source = Path(supplied).resolve(strict=True)
        inspections.append((name, source, _validate_scenario(name, source), _allowed_files(source)))
    staging.mkdir()
    try:
        scenario_entries = []
        compiler_identity = None
        renderer_identity = None
        config_identity = None
        for name, source, inspection, files in inspections:
            scenario_target = staging / name
            scenario_target.mkdir()
            records = []
            for path in files:
                relative = path.relative_to(source)
                destination = scenario_target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, destination)
                records.append({
                    "relative_path": relative.as_posix(),
                    "sha256": file_sha256_hex(destination),
                    "byte_size": destination.stat().st_size,
                })
            entry = {key: value for key, value in inspection.items() if key not in {"renderer", "report_configuration", "pdf"}}
            entry["curated_files"] = records
            scenario_entries.append(entry)
            renderer_identity = renderer_identity or inspection.get("renderer")
            config_identity = config_identity or inspection.get("report_configuration")
            compiler_identity = compiler_identity or (inspection.get("pdf") or {}).get("compiler")
        versions = next(
            (
                (inspection.get("pdf") or {}).get("converter_versions")
                for _, _, inspection, _ in inspections
                if (inspection.get("pdf") or {}).get("status") == "complete"
            ),
            {},
        )
        manifest = {
            "schema_version": "experiment1_private_review_snapshot.v1",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "development_source_commit": development_source_commit,
            "report_renderer": renderer_identity,
            "report_configuration": config_identity,
            "pdf_compiler": compiler_identity,
            "converter_versions": versions,
            "scientific_authority": False,
            "production_eligible": False,
            "technical_validation_eligible": False,
            "main_slot_effect": "none",
            "human_readability_approval": "pending",
            "scenarios": scenario_entries,
        }
        (staging / "review_manifest.json").write_text(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        same_current_generation = False
        if (current / "review_manifest.json").is_file():
            existing = _json(current / "review_manifest.json")
            existing_reports = {
                item.get("scenario"): item.get("new_report_id")
                for item in existing.get("scenarios") or []
                if isinstance(item, dict)
            }
            staged_reports = {
                item["scenario"]: item["new_report_id"]
                for item in scenario_entries
            }
            same_current_generation = (
                existing.get("development_source_commit")
                == development_source_commit
                and existing_reports == staged_reports
            )
        if same_current_generation:
            shutil.rmtree(current)
        else:
            stable_previous_exists = _uses_golden_scientific_seed(previous)
            if stable_previous_exists:
                if current.exists():
                    shutil.rmtree(current)
            else:
                if previous.exists():
                    shutil.rmtree(previous)
                if current.exists():
                    os.replace(current, previous)
        os.replace(staging, current)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    generations = sum(path.is_dir() for path in (current, previous))
    return {
        "current": str(current),
        "previous": str(previous) if previous.is_dir() else None,
        "generation_count": generations,
        "scenario_count": len(inspections),
        "current_bytes": _directory_bytes(current),
        "previous_bytes": _directory_bytes(previous) if previous.is_dir() else 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eeg.reports.private_review",
        description="Publish exactly four explicit completed reports as two retained review generations.",
    )
    parser.add_argument("--review-root", default="private_review_examples")
    parser.add_argument("--development-source-commit", required=True)
    parser.add_argument("--mixed", required=True)
    parser.add_argument("--strong-positive", required=True)
    parser.add_argument("--global-null", required=True)
    parser.add_argument("--primary-valid-lmm-not-evaluable", required=True)
    args = parser.parse_args(argv)
    result = publish_private_review_snapshots(
        args.review_root,
        {
            "mixed": args.mixed,
            "strong_positive": args.strong_positive,
            "global_null": args.global_null,
            "primary_valid_lmm_not_evaluable": args.primary_valid_lmm_not_evaluable,
        },
        development_source_commit=args.development_source_commit,
    )
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["SCENARIO_EXPECTATIONS", "main", "publish_private_review_snapshots"]
