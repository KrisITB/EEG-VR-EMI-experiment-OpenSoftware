from __future__ import annotations

from pathlib import Path

import pytest

from eeg.reports.contracts import ReportError
from eeg.reports.review_package import publish_review_package


def _publication(root: Path, *, synthetic: bool) -> Path:
    root.mkdir(parents=True)
    names = (
        (
            "synthetic_validation_report.html",
            "synthetic_validation_report.md",
            "synthetic_validation_report.tex",
        )
        if synthetic
        else ("report.html", "report.md", "report.tex")
    )
    for name in names:
        (root / name).write_text(name, encoding="utf-8")
    (root / "technical_summary.md").write_text("technical", encoding="utf-8")
    if not synthetic:
        # D-75: the decision index is part of every ordinary report.
        (root / "decision_index.html").write_text("decision index", encoding="utf-8")
        (root / "decision_index.md").write_text("decision index", encoding="utf-8")
    (root / "report_summary.v4.json").write_text("{}\n", encoding="utf-8")
    figures = root / "figures"
    figures.mkdir()
    for name in ("primary.svg", "mains.svg"):
        (figures / name).write_text(f"<svg id='{name}'/>\n", encoding="utf-8")
    return root


def test_ordinary_review_package_has_only_three_interfaces_and_one_figure_set(
    tmp_path: Path,
):
    ordinary = _publication(tmp_path / "ordinary", synthetic=False)
    result = publish_review_package(tmp_path / "ordinary-review", ordinary)
    package = Path(result["path"])
    assert {path.name for path in package.iterdir()} == {
        "results_report.html",
        "results_report.md",
        "results_report.tex",
        "technical_summary.md",
        "report_summary.v4.json",
        "decision_index.html",
        "decision_index.md",
        "figures",
    }
    assert result["figure_directory_count"] == 1
    assert result["analysis_workspace_copied"] is False
    assert {path.name for path in (package / "figures").iterdir()} == {
        "primary.svg", "mains.svg",
    }


def test_synthetic_review_package_shares_one_figure_set_and_fails_closed(
    tmp_path: Path,
):
    ordinary = _publication(tmp_path / "ordinary", synthetic=False)
    synthetic = _publication(tmp_path / "synthetic", synthetic=True)
    result = publish_review_package(
        tmp_path / "synthetic-review",
        ordinary,
        synthetic_report_root=synthetic,
    )
    package = Path(result["path"])
    assert {path.name for path in package.iterdir()} == {
        "synthetic_validation_report.html",
        "synthetic_validation_report.md",
        "synthetic_validation_report.tex",
        "technical_summary.md",
        "report_summary.v4.json",
        "figures",
    }
    assert len(list(package.rglob("figures"))) == 1
    assert not any("analysis" in path.name for path in package.iterdir())
    with pytest.raises(ReportError, match="already exists"):
        publish_review_package(
            package,
            ordinary,
            synthetic_report_root=synthetic,
        )
