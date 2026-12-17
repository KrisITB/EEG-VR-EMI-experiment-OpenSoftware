from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from eeg.api_models import OrdinaryReportPayload
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.reports.formatting import format_value
from eeg.reports.markings import resolve_markings
from eeg.reports.policies import report_policy, schema_digests, source_map
from eeg.reports.contracts import (
    ORDINARY_REPORT_CONFIG_ID,
    ORDINARY_REPORT_RENDERER_ID,
    OrdinaryReportConfig,
)


def test_current_report_source_sets_are_summary_owned():
    value = source_map()
    assert value == {
        "source_map_id": "experiment1_report_summary_source_sets.v4",
        "records": [],
    }
    # Round-29 item 1(b)/1(c) fix-forward (PR #256): the twelve-section manifest
    # (eeg/reports/report_structure.py) is now wired into the renderer, plus a
    # thirteenth "Appendices" section linking the companion appendix document.
    assert len(report_policy()["section_policy"]["sections"]) == 9
    assert schema_digests()


def test_historical_source_map_translation_is_absent_from_current_package():
    assert not Path("eeg/reports/source_map.py").exists()
    policies = Path("eeg/reports/policies.py").read_text(encoding="utf-8")
    assert "phase7c_report_policy" not in policies
    assert "experiment1_exploratory_report_policy" not in policies


_REPORT_FORBIDDEN_IMPORTS = (
    "eeg.analysis", "scipy", "statsmodels", "mne", "fastapi", "starlette",
    "websocket", "eeg.extraction", "eeg.reporting", "eeg.evidence", "eeg.acquisition",
)
# The ONE named exception (PR #745 review F1, accepted by the PM, pm137 (C)): the
# Main finality gate (eeg/reports/finality.py) re-runs the read-only
# report-authority binder over the saved freeze record and Run manifests. It
# computes no result. The binder makes no direct scientific import; importing it
# does load numpy, through the eeg.extraction / eeg.acquisition package __init__s,
# but never scipy and never eeg.analysis (checked in a clean interpreter below,
# second stats-review of #745, F4). Exactly this module, from exactly this file.
_REPORT_IMPORT_EXCEPTIONS = {"finality.py": frozenset({"eeg.extraction.report_authority"})}
# T-431 (lane 4, PM pm144): the guard now resolves RELATIVE imports too, which found
# these three in one more file. They are NOT fixed in lane 4 (the brief: list them, do
# not fix); they are named here, exactly, so the list cannot grow, and reported to the
# NCO for a follow-on ticket. Remove an entry when its import moves to a pure module.
_PENDING_RELATIVE_ANALYSIS_IMPORTS = {
    "sensitivity_table.py": frozenset({
        "eeg.analysis.components", "eeg.analysis.noise_floor", "eeg.analysis.sensitivity_table",
    }),
}


def _imported_names(file_name: str, source: str, package: str = "eeg.reports") -> list[str]:
    """Every module a report file imports, relative imports resolved against ``package``."""

    tree = ast.parse(source, filename=file_name)
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if not node.level:
                imported.append(node.module or "")
                continue
            parts = package.split(".")
            base = ".".join(parts[: len(parts) - (node.level - 1)])
            if node.module:
                imported.append(f"{base}.{node.module}")
            else:
                imported.extend(f"{base}.{alias.name}" for alias in node.names)
    return imported


def _forbidden_report_imports(file_name: str, source: str) -> list[str]:
    allowed = _REPORT_IMPORT_EXCEPTIONS.get(file_name, frozenset()) | _PENDING_RELATIVE_ANALYSIS_IMPORTS.get(
        file_name, frozenset()
    )
    return [
        name for name in _imported_names(file_name, source)
        if name.startswith(_REPORT_FORBIDDEN_IMPORTS) and name not in allowed
    ]


def test_the_guard_catches_relative_imports_of_analysis_and_extraction():
    for source in (
        "from ..analysis.d100_sensitivity import verify_d100_sensitivity",
        "from ..analysis import d100_sensitivity",
        "from .. import analysis",
        "from ..extraction.dataset import x",
        "from ..extraction.report_authority import x",
    ):
        assert _forbidden_report_imports("d100_view.py", source), source
    assert _forbidden_report_imports("d100_view.py", "from .formatting import format_fixed") == []
    assert _forbidden_report_imports("d100_view.py", "from ..contracts.d100_digest import x") == []


def test_the_pending_relative_import_list_is_exactly_the_reported_one():
    assert _PENDING_RELATIVE_ANALYSIS_IMPORTS == {
        "sensitivity_table.py": frozenset({
            "eeg.analysis.components", "eeg.analysis.noise_floor", "eeg.analysis.sensitivity_table",
        }),
    }
    # Every pending entry is still really imported (an entry must go once its import does).
    source = Path("eeg/reports/sensitivity_table.py").read_text(encoding="utf-8")
    assert _PENDING_RELATIVE_ANALYSIS_IMPORTS["sensitivity_table.py"] <= set(
        _imported_names("sensitivity_table.py", source)
    )


def _modules_after_import(module: str) -> list[str]:
    """eeg.analysis/scipy modules loaded by importing ``module`` alone, in a clean interpreter.

    ``eeg.reports`` is stubbed as a bare package so its ``__init__`` (the whole report
    API) does not run: this measures the module and what it imports, nothing else."""

    import subprocess
    import sys

    root = str(Path(__file__).resolve().parents[1])
    probe = (
        f"import json, sys, types\nsys.path.insert(0, {root!r})\n"
        "import eeg\n"
        "package = types.ModuleType('eeg.reports'); package.__path__ = [str(__import__('pathlib').Path(eeg.__file__).parent / 'reports')]\n"
        "sys.modules['eeg.reports'] = package\n"
        f"import {module}\n"
        "print(json.dumps(sorted(m for m in sys.modules if m == 'scipy' or m.startswith(('scipy.', 'eeg.analysis')))))\n"
    )
    result = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_the_d100_view_verifies_with_the_pure_contract_module():
    """T-431: the D-100 view imports the pure digest module and nothing from eeg.analysis
    (statically; the runtime cascade through report_text is the xfail below)."""

    source = Path("eeg/reports/d100_view.py").read_text(encoding="utf-8")
    names = _imported_names("d100_view.py", source)
    assert "eeg.contracts.d100_digest" in names
    assert not [name for name in names if name.startswith("eeg.analysis")]
    from eeg.analysis import d100_sensitivity
    from eeg.contracts import d100_digest

    # The analysis module keeps its public names, and they are the pure module's.
    assert d100_sensitivity.verify_d100_sensitivity is d100_digest.verify_d100_sensitivity
    assert d100_sensitivity.D100_SCHEMA == d100_digest.D100_SCHEMA


@pytest.mark.xfail(
    strict=True,
    reason="T-431 follow-on (not lane 4): d100_view -> d78_view -> report_text -> sensitivity_table "
    "still imports eeg.analysis.components / noise_floor / sensitivity_table, and the eeg.analysis "
    "package __init__ then loads the whole analysis package (scipy included)",
)
def test_importing_the_d100_view_loads_no_analysis_module_at_all():
    assert _modules_after_import("eeg.reports.d100_view") == []


def test_the_pure_d100_digest_module_loads_no_analysis_module():
    loaded = _modules_after_import("eeg.contracts.d100_digest")
    assert loaded == []


def test_report_package_has_render_only_import_boundary():
    for path in Path("eeg/reports").glob("*.py"):
        assert not _forbidden_report_imports(path.name, path.read_text(encoding="utf-8")), path


def test_the_import_boundary_exception_is_exactly_one_module_in_one_file():
    assert _REPORT_IMPORT_EXCEPTIONS == {"finality.py": frozenset({"eeg.extraction.report_authority"})}
    assert _forbidden_report_imports("finality.py", "from eeg.extraction.report_authority import x") == []
    for source in (
        "from eeg.extraction.dataset import x",
        "import eeg.extraction.dataset",
        "from eeg.extraction import report_authority",
        "from eeg.extraction.report_authority_extra import x",
        "import eeg.extraction",
        "from eeg.analysis.provenance import x",
    ):
        assert _forbidden_report_imports("finality.py", source), source
    for other in ("renderer.py", "contracts.py", "svg.py"):
        assert _forbidden_report_imports(other, "from eeg.extraction.report_authority import x"), other


def test_importing_the_binder_loads_no_scipy_and_no_analysis_module():
    """F4 (second stats-review of #745): what importing the one allowed extraction
    module actually loads, measured in a clean subprocess. numpy arrives through the
    package __init__s; scipy and every eeg.analysis module stay absent."""

    import subprocess
    import sys

    probe = (
        "import json, sys\n"
        "import eeg.extraction.report_authority\n"
        "print(json.dumps(sorted(m for m in sys.modules if m == 'scipy' or m.startswith(('scipy.', 'eeg.analysis')))))\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})\n" + probe],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == []


# The ONE named exception to the no-averaging rule (issue #877, pm725 option (b)): exactly two
# display-only functions in publication_figures.py average values the analysis already saved, for the
# "All conditions" panel of the Welch figures and the mean-vector arrow of the phase figure. Both are
# labelled on the figure as display averages. No other function may call a forbidden name.
_DISPLAY_AVERAGE_EXCEPTIONS = {
    "publication_figures.py": frozenset({"display_mean_psd_db", "display_mean_phase_vector"}),
}
_FORBIDDEN_REPORT_CALLS = {
    # Built-in sum() remains valid for counting saved artifacts and boolean
    # availability flags; scientific aggregation stays forbidden by import
    # boundary and the numerical/statistical calls below.
    "mean", "nanmean", "average", "diff", "gradient", "filtfilt",
    "sosfiltfilt", "welch", "periodogram", "fft", "trapz", "trapezoid",
    "simpson", "MixedLM", "ttest_1samp", "ttest_ind", "wilcoxon",
}


def _forbidden_calls_outside_exceptions(file_name: str, source: str) -> set[str]:
    """Forbidden call names in ``source``, ignoring the bodies of the named display-average functions."""

    exempt = _DISPLAY_AVERAGE_EXCEPTIONS.get(file_name, frozenset())
    tree = ast.parse(source, filename=file_name)
    skipped: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in exempt:
            skipped.update(id(inner) for inner in ast.walk(node))
    return {
        node.func.id if isinstance(node.func, ast.Name) else node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and id(node) not in skipped
        and isinstance(node.func, (ast.Name, ast.Attribute))
    } & _FORBIDDEN_REPORT_CALLS


def test_report_package_has_no_dynamic_scientific_load_or_recomputation_calls():
    for path in Path("eeg/reports").glob("*.py"):
        source = path.read_text(encoding="utf-8")
        found = _forbidden_calls_outside_exceptions(path.name, source)
        assert not found, (path, found)
        assert "importlib.import_module" not in source and "__import__(" not in source


def test_display_average_exception_names_exactly_two_functions_and_they_exist_once():
    assert _DISPLAY_AVERAGE_EXCEPTIONS == {
        "publication_figures.py": frozenset({"display_mean_psd_db", "display_mean_phase_vector"}),
    }
    source = Path("eeg/reports/publication_figures.py").read_text(encoding="utf-8")
    defined = [n.name for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef)]
    for name in _DISPLAY_AVERAGE_EXCEPTIONS["publication_figures.py"]:
        assert defined.count(name) == 1
    # the exception is real: without it the two functions would be flagged
    assert _forbidden_calls_outside_exceptions("other.py", source)
    assert not _forbidden_calls_outside_exceptions("publication_figures.py", source)


def test_display_average_functions_are_called_once_each_inside_the_figure_builder_only():
    """S877-4: each display-average function is called exactly once, in build_publication_figure_charts, nowhere else."""

    source = Path("eeg/reports/publication_figures.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    builder = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "build_publication_figure_charts")
    inside = {id(n) for n in ast.walk(builder)}
    for name in sorted(_DISPLAY_AVERAGE_EXCEPTIONS["publication_figures.py"]):
        calls = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name
        ]
        assert len(calls) == 1, (name, len(calls))
        assert id(calls[0]) in inside, name
        for path in Path("eeg/reports").glob("*.py"):
            if path.name != "publication_figures.py":
                assert name not in path.read_text(encoding="utf-8"), (name, path)


def test_a_third_averaging_function_still_fails_the_guard():
    third = "import numpy as np\ndef display_mean_other(x):\n    return np.mean(x)\n"
    assert _forbidden_calls_outside_exceptions("publication_figures.py", third) == {"mean"}
    # the exemption is by exact name, not by prefix, and not by file
    same_name = "import numpy as np\ndef display_mean_psd_db(x):\n    return np.mean(x)\n"
    assert _forbidden_calls_outside_exceptions("publication_figures.py", same_name) == set()
    assert _forbidden_calls_outside_exceptions("ordinary.py", same_name) == {"mean"}
    # a call outside the named function in the same file is still caught
    mixed = same_name + "def helper(x):\n    return np.average(x)\n"
    assert _forbidden_calls_outside_exceptions("publication_figures.py", mixed) == {"average"}


def test_formatting_is_fixed_and_locale_independent():
    assert format_value(20.0, "target_hz") == "20.000"
    assert format_value(-0.0, "estimate_db") == "0.0000"
    # pm574 C2: one p format, three decimals or "< 0.001".
    assert format_value(.00001, "p_value") == "< 0.001"
    assert format_value(.00234, "p_value") == "0.002"
    assert format_value(None) == "—"


def test_mandatory_markings_are_exact_and_have_all_placements():
    pipeline = resolve_markings("PIPELINE_TEST", ["pipeline_test_non_scientific_v1"])[0]
    assert pipeline["full_text"].startswith(
        "PIPELINE TEST — SYNTHETIC / NON-SCIENTIFIC DATA"
    )
    assert "must not be used for scientific inference" in pipeline["full_text"]
    assert pipeline["verified_placement_records"]["html"] == [
        "top_level_banner", "cover", "print_fixed_header"
    ]
    with pytest.raises(Exception):
        resolve_markings("TECHNICAL_PILOT", ["technical_pilot_provisional_v1"])


def test_policy_digest_components_are_nonrecursive_inputs():
    policy = report_policy()
    identity_input = {
        "report_policy_digest": canonical_json_sha256(policy),
        "source_map_digest": canonical_json_sha256(source_map()),
        "format_set": policy["output_formats"],
    }
    combined = json.dumps(identity_input, sort_keys=True)
    assert "report.html" not in combined
    assert "report_seal_digest" not in combined


def test_report_transport_exposes_only_ordinary_writes_and_readers():
    model = Path("eeg/api_models.py").read_text(encoding="utf-8")
    routes = Path("eeg/routes_data.py").read_text(encoding="utf-8")
    assert "class ReportPayload" not in model
    assert "class AnalysisPayload" not in model
    assert '@app.post("/api/reports")' not in routes
    for route in (
        '@app.get("/api/reports/{report_id}")',
        '@app.get("/api/reports")',
        '@app.get("/api/reports/{report_id}/artifacts/{artifact_key}")',
    ):
        assert route in routes
    assert "resolve_report_artifact(report, artifact_key)" in routes
    assert "get_ordinary_report" in routes
    assert "list_ordinary_reports" in routes
    assert "X-Content-Type-Options" in routes
    ordinary = model.split("class OrdinaryReportPayload", 1)[1].split("class ", 1)[0]
    assert 'analysis_id: str = Field(pattern=r"^analysis_' in ordinary
    assert "analysis_seal_id" not in ordinary
    assert "analysis_seal_digest" not in ordinary
    assert 'extra="forbid"' in ordinary
    assert '@app.post("/api/research-provenance/reports")' in routes


@pytest.mark.parametrize(
    "forbidden",
    [
        "path",
        "directory_name",
        "latest",
        "preferred",
        "analysis_seal_id",
        "analysis_seal_digest",
        "report_registry",
    ],
)
def test_ordinary_report_request_rejects_path_and_seal_authority(forbidden):
    with pytest.raises(ValidationError):
        OrdinaryReportPayload.model_validate(
            {
                "analysis_id": "analysis_20260808_001",
                forbidden: "not-authority",
            }
        )


def test_ordinary_report_request_defaults_match_current_report_contract():
    payload = OrdinaryReportPayload.model_validate(
        {"analysis_id": "analysis_20260808_001"}
    )

    assert payload.report_config_id == ORDINARY_REPORT_CONFIG_ID
    assert payload.renderer_id == ORDINARY_REPORT_RENDERER_ID
    OrdinaryReportConfig(
        report_config_id=payload.report_config_id,
        renderer_id=payload.renderer_id,
    ).validate()


def test_legacy_renderer_and_browser_dependency_closure_is_absent():
    assert not list(Path("eeg/reporting").glob("*.py"))
    production = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for root in (Path("eeg"), Path("static"))
        for path in root.rglob("*") if path.is_file() and path.suffix in {".py", ".js", ".html", ".css"}
    )
    assert "from eeg.reporting" not in production and "import eeg.reporting" not in production
    assert "analysisResultObject" not in production
    assert "analysis-notebook" not in production and "analysis-figure-group" not in production
    assert "/api/reports/{report_id}/artifacts/{artifact_key}" in Path("eeg/routes_data.py").read_text(encoding="utf-8")
    assert "/api/reports/{report_id}/artifacts/{relative_path" not in production


def test_the_orphan_preregistration_template_is_gone():
    """Audit C18 (D-28: legacy code is deleted): the result-blind template generator had no
    caller; the saved attachment files under preregistration_attachment/ are data and stay."""

    assert not Path("eeg/reports/preregistration_template.py").exists()
    assert Path("preregistration_attachment/experiment1_report_template_v7_candidate/attachment_manifest.json").is_file()
