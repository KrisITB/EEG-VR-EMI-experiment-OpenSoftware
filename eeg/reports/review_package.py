"""Minimal human/AI transfer packages for saved Experiment 1 reports."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path

from .contracts import ReportError
from .ordinary import is_pre_d75_manifest


_ORDINARY_FILES = {
    "report.html": "results_report.html",
    "report.md": "results_report.md",
    "report.tex": "results_report.tex",
    "technical_summary.md": "technical_summary.md",
    "report_summary.v4.json": "report_summary.v4.json",
}
# the results report links its decision references to this index, so it
# always travels with the report. Only a report whose manifest marks it as
# generated before may lack one (the manifest field decides, never the
# file's absence).
_DECISION_INDEX_FILES = ("decision_index.html", "decision_index.md")


def _decision_index_required(report_root: Path) -> bool:
    try:
        manifest = json.loads((report_root / "report_manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    return not (isinstance(manifest, dict) and is_pre_d75_manifest(manifest))
_SYNTHETIC_FILES = {
    "synthetic_validation_report.html": "synthetic_validation_report.html",
    "synthetic_validation_report.md": "synthetic_validation_report.md",
    "synthetic_validation_report.tex": "synthetic_validation_report.tex",
    "technical_summary.md": "technical_summary.md",
    "report_summary.v4.json": "report_summary.v4.json",
}


def publish_review_package(
    destination: str | Path,
    ordinary_report_root: str | Path,
    *,
    synthetic_report_root: str | Path | None = None,
) -> dict:
    """Copy only the three review interfaces and one shared figure set."""

    target = Path(destination).resolve(strict=False)
    if target.exists():
        raise ReportError(
            "review_package_exists", "Review package destination already exists"
        )
    ordinary = Path(ordinary_report_root).resolve(strict=False)
    source = (
        Path(synthetic_report_root).resolve(strict=False)
        if synthetic_report_root is not None
        else ordinary
    )
    mapping = dict(_SYNTHETIC_FILES if synthetic_report_root is not None else _ORDINARY_FILES)
    if synthetic_report_root is None and _decision_index_required(source):
        mapping.update({name: name for name in _DECISION_INDEX_FILES})
    missing = [name for name in mapping if not (source / name).is_file()]
    figure_source = source / "figures"
    if missing or not figure_source.is_dir():
        raise ReportError(
            "review_package_source_invalid",
            "Saved report publication is incomplete for review packaging",
            details={"missing": missing},
        )
    staging = target.parent / f".tmp-review-package-{uuid.uuid4().hex[:10]}"
    if staging.exists():
        raise ReportError(
            "review_package_staging_conflict", "Review package staging path exists"
        )
    staging.mkdir(parents=True, exist_ok=False)
    try:
        copied = dict(mapping)
        if synthetic_report_root is None:
            copied.update({
                name: name for name in _DECISION_INDEX_FILES if (source / name).is_file()
            })
        for source_name, target_name in copied.items():
            shutil.copyfile(source / source_name, staging / target_name)
        figures = staging / "figures"
        figures.mkdir()
        figure_names = []
        for item in sorted(figure_source.iterdir(), key=lambda path: path.name):
            if not item.is_file() or item.suffix.lower() != ".svg":
                raise ReportError(
                    "review_package_source_invalid",
                    "Review package figure source contains an unsupported entry",
                )
            shutil.copyfile(item, figures / item.name)
            figure_names.append(item.name)
        if not figure_names:
            raise ReportError(
                "review_package_source_invalid", "Review package has no figures"
            )
        os.replace(staging, target)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {
        "path": str(target),
        "synthetic": synthetic_report_root is not None,
        "files": sorted(copied.values()),
        "figures": figure_names,
        "figure_directory_count": 1,
        "analysis_workspace_copied": False,
    }


__all__ = ["publish_review_package"]
