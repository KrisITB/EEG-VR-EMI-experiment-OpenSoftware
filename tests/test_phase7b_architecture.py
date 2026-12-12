from __future__ import annotations

import ast
import json
from pathlib import Path


def test_analysis_package_has_no_transport_acquisition_finalization_or_renderer_imports():
    forbidden = (
        "fastapi",
        "starlette",
        "websocket",
        "playwright",
        "selenium",
        "eeg.app_runtime",
        "eeg.evidence",
        "eeg.reporting",
        "eeg.routes_data",
    )
    for path in Path("eeg/analysis").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
        assert not [name for name in imported if name.startswith(forbidden)], (
            path,
            imported,
        )


def test_scientific_dependencies_are_pinned_for_current_analysis():
    requirements = Path("requirements.txt").read_text(encoding="utf-8").splitlines()
    for requirement in (
        "numpy==2.4.6",
        "pandas==3.0.3",
        "scipy==1.18.0",
        "statsmodels==0.14.6",
        "brainflow==5.22.2",
        "mne==1.12.1",
    ):
        assert requirement in requirements
    assert not [line for line in requirements if line.lower().startswith("matplotlib")]
    scientific = json.loads(
        Path(
            "experiment_manifests/experiment1_scientific_analysis_dependencies.v1.json"
        ).read_text(encoding="utf-8")
    )
    assert scientific["packages"]["mne"] == "1.12.1"
    assert scientific["result_dependent_fallback_allowed"] is False


def test_retired_sealed_analysis_modules_and_tost_backend_are_absent():
    for path in (
        "eeg/analysis/authority.py",
        "eeg/analysis/registry.py",
        "eeg/analysis/service.py",
        "eeg/analysis/equivalence.py",
    ):
        assert not Path(path).exists()
    source = Path("eeg/analysis/scientific_service.py").read_text(encoding="utf-8")
    assert "analyze_scientific_experiment" not in source
    assert "parametric_tost" not in source
    assert "wilcoxon_tost" not in source


def test_retired_scientific_routes_and_imports_are_absent():
    production = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for root in (Path("eeg"), Path("static"))
        for path in root.rglob("*")
        if path.is_file() and path.suffix in {".py", ".js", ".html"}
    )
    for retired in (
        "eeg.analysis.service",
        "eeg.analysis.authority",
        "eeg.analysis.registry",
        "eeg.reporting.aliasing",
        "eeg.reporting.engine",
    ):
        assert retired not in production
    assert "/api/analysis/analyse" not in production
    assert "/api/analysis/reports" not in production
