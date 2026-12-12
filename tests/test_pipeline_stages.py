from eeg.pipeline_stages import IndependentPipelineStages, STAGE_ORDER
from eeg.reports.contracts import (
    ORDINARY_REPORT_CONFIG_ID,
    ORDINARY_REPORT_RENDERER_ID,
    OrdinaryReportResultRef,
)
from eeg.testing.workspace import TestingWorkspaceManager as WorkspaceManager


def test_independent_stage_catalog_has_all_operations_and_statuses(tmp_path):
    catalog = IndependentPipelineStages(tmp_path / "data").catalog()
    assert tuple(catalog["stages"]) == STAGE_ORDER
    assert catalog["statuses"] == [
        "completed", "blocked", "failed", "not_applicable",
    ]
    assert catalog["no_upstream_stage"] == "generate_synthetic_source"
    assert catalog["exact_upstream_required"] == list(STAGE_ORDER[1:])
    assert catalog["report_only_saved_artifacts"] is True


def test_independent_stages_fail_closed_without_explicit_ordinary_upstream(tmp_path):
    stages = IndependentPipelineStages(tmp_path / "data")
    for name in ("generate_synthetic_source", "acquire_evidence", "finalize_run"):
        boundary = stages.execute(name, {})
        assert boundary.status.value == "not_applicable"
        assert boundary.reason_code == "stage_executor_required"
    blocked = stages.execute("extract_run", {"run_id": "incomplete"})
    assert blocked.status.value == "blocked"
    unknown = stages.execute("not-a-stage", {})
    assert unknown.status.value == "not_applicable"


def test_scientific_stage_accepts_explicit_dataset_reference(
    tmp_path, monkeypatch,
):
    observed = {}

    class Result:
        outcome = "created"

        @staticmethod
        def to_dict():
            return {"analysis_id": "analysis_20260809_001", "outcome": "created"}

    def fake_analyze(dataset_id, _config, **kwargs):
        observed.update({"dataset_id": dataset_id, **kwargs})
        return Result()

    monkeypatch.setattr("eeg.pipeline_stages.analyze_ordinary_experiment", fake_analyze)
    result = IndependentPipelineStages(tmp_path / "data").execute(
        "run_scientific_analysis",
        {
            "dataset_id": "dataset_20260809_001",
        },
    )
    assert result.status.value == "completed"
    assert observed == {
        "dataset_id": "dataset_20260809_001",
        "analysis_config_id": "experiment1_run_level_scientific_analysis_v2",
        "feature_config_id": "experiment1_continuous_full_10s_features_v3",
    }


def test_report_stage_defaults_match_current_report_contract(tmp_path, monkeypatch):
    observed = {}

    def fake_generate(analysis_id, config):
        observed.update(
            analysis_id=analysis_id,
            report_config_id=config.report_config_id,
            renderer_id=config.renderer_id,
        )
        return OrdinaryReportResultRef(
            report_id="report_20260901_001",
            analysis_id=analysis_id,
            path=str(tmp_path / "report"),
            execution_status="complete",
            available_formats=("html",),
            figure_files=(),
            warnings=(),
            errors=(),
            outcome="created",
        )

    monkeypatch.setattr("eeg.pipeline_stages.generate_ordinary_report", fake_generate)
    result = IndependentPipelineStages(tmp_path / "data").execute(
        "generate_report",
        {"analysis_id": "analysis_20260901_001"},
    )

    assert result.status.value == "completed"
    assert observed == {
        "analysis_id": "analysis_20260901_001",
        "report_config_id": ORDINARY_REPORT_CONFIG_ID,
        "renderer_id": ORDINARY_REPORT_RENDERER_ID,
    }


def test_stage_route_exposes_distinct_boundaries_without_browser_chaining(tmp_path):
    from fastapi.testclient import TestClient
    from main import app, state

    old_workspaces = state.testing_campaigns.workspaces
    state.testing_campaigns.workspaces = WorkspaceManager(
        tmp_path / "workspaces", production_data_root=tmp_path / "production",
    )
    try:
        with TestClient(app) as client:
            catalog = client.get("/api/pipeline/stages").json()
            response = client.post(
                "/api/pipeline/stages/generate_synthetic_source",
                json={"upstream_ref": {}, "config": {"workspace_id": "source-route-test"}},
            )
    finally:
        state.testing_campaigns.workspaces = old_workspaces
    assert catalog["stages"][:3] == [
        "generate_synthetic_source", "acquire_evidence", "finalize_run",
    ]
    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert response.json()["output_ref"]["creates_acquisition_attempt"] is False


def test_stage_order_lists_run_features_before_the_dataset_that_verifies_them():
    # eeg/extraction/dataset.py verifies each Run's saved features when it builds the
    # experiment dataset, so the features stage must come first (PM 6593811180).
    assert STAGE_ORDER.index("extract_run") < STAGE_ORDER.index("build_run_features")
    assert STAGE_ORDER.index("build_run_features") < STAGE_ORDER.index("build_experiment_extraction")
    assert STAGE_ORDER.index("build_experiment_extraction") < STAGE_ORDER.index("run_scientific_analysis")


def test_no_stale_copy_of_the_stage_order_in_the_python_or_js_displays():
    # The operator-result checks and the diagnostics page keep display copies of the
    # eight-stage order; they must follow eeg/pipeline_stages.py (PM 6605239365 follow-up).
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    eight = list(STAGE_ORDER[:8])
    from eeg.testing import operator_catalog
    assert operator_catalog.EIGHT_STAGE_ORDER == eight
    js = (root / "static/modules/features/diagnostics_testing.js").read_text(encoding="utf-8")
    block = re.search(r"SINGLE_RUN_STAGE_ORDER = \[(.*?)\];", js, re.S).group(1)
    assert re.findall(r"'([a-z_]+)'", block) == eight
