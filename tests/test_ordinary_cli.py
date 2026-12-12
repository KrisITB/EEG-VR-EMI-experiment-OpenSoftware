from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


@pytest.mark.tier1
def test_extraction_cli_uses_explicit_run_and_attempt(monkeypatch, capsys):
    import eeg.extraction.cli as cli

    observed = {}

    def fake(run_id, attempt_id, config, *, regenerate=False):
        observed.update(
            run_id=run_id, attempt_id=attempt_id,
            config_id=config.extraction_config_id, regenerate=regenerate,
        )
        return SimpleNamespace(to_dict=lambda: {"extraction_id": "explicit"})

    monkeypatch.setattr(cli, "extract_ordinary_run", fake)
    assert cli.main([
        "run", "--run-id", "run_001", "--attempt-id", "attempt_01",
        "--regenerate",
    ]) == 0
    assert observed == {
        "run_id": "run_001", "attempt_id": "attempt_01",
        "config_id": "experiment1_continuous_primary_v2", "regenerate": True,
    }
    assert json.loads(capsys.readouterr().out)["extraction_id"] == "explicit"


@pytest.mark.tier1
def test_analysis_cli_uses_dataset_id_without_seal_fields(monkeypatch, capsys):
    import eeg.analysis.__main__ as cli
    from eeg.analysis.scientific_policy import SCIENTIFIC_ANALYSIS_POLICY_ID

    observed = {}

    def fake(dataset_id, config, **kwargs):
        observed.update(
            dataset_id=dataset_id,
            analysis_policy_id=config.analysis_policy_id,
            **kwargs,
        )
        return SimpleNamespace(to_dict=lambda: {"analysis_id": "analysis_20260809_001"})

    monkeypatch.setattr(cli, "analyze_ordinary_experiment", fake)
    assert cli.main(["--dataset-id", "dataset_20260809_001"]) == 0
    assert observed["dataset_id"] == "dataset_20260809_001"
    assert observed["analysis_policy_id"] == SCIENTIFIC_ANALYSIS_POLICY_ID
    assert set(observed) == {
        "dataset_id", "analysis_policy_id", "analysis_config_id", "feature_config_id",
        "repeats_analysis_id",
    }
    assert json.loads(capsys.readouterr().out)["analysis_id"].startswith("analysis_")


@pytest.mark.tier1
def test_report_cli_creates_new_ordinary_report(monkeypatch, capsys):
    import eeg.reports.cli as cli

    monkeypatch.setattr(
        cli, "generate_ordinary_report",
        lambda analysis_id, config: SimpleNamespace(
            report_id="report_20260809_001", outcome="created"
        ),
    )
    monkeypatch.setattr(
        cli, "get_ordinary_report",
        lambda data_root, report_id: {
            "report_id": report_id, "analysis_id": "analysis_20260809_001"
        },
    )
    assert cli.main(["--analysis-id", "analysis_20260809_001"]) == 0
    value = json.loads(capsys.readouterr().out)
    assert value == {
        "analysis_id": "analysis_20260809_001", "outcome": "created",
        "report_id": "report_20260809_001",
    }
