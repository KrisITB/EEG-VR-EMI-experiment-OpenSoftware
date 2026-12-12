"""`python -m eeg.testing revalidate`: check an existing workspace against a chosen analysis."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from eeg.testing import __main__ as cli
from eeg.testing import revalidate as module

pytestmark = pytest.mark.tier1

ANALYSIS_ID = "analysis_20261030_001"


def _workspace(tmp_path: Path, recorded_root: str = "/old/place/data") -> Path:
    ws = tmp_path / "ws"
    (ws / "data" / "analyses" / "experiment1" / ANALYSIS_ID).mkdir(parents=True)
    (ws / "data" / "analyses" / "experiment1" / ANALYSIS_ID / "analysis_manifest.json").write_text(
        json.dumps({"experiment_dataset": {"dataset_id": "dataset_x"}}), encoding="utf-8"
    )
    runs = [
        {"run_id": f"run_{i:03d}", "run_features": {"path": f"{recorded_root}/derived/run_{i}"}}
        for i in range(1, 25)
    ]
    (ws / "campaign_state.v1.json").write_text(
        json.dumps(
            {"workspace_id": "ws", "data_root": recorded_root, "status": "failed",
             "completed_run_results": runs}
        ),
        encoding="utf-8",
    )
    return ws


def _tree_hash(root: Path) -> dict:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def _fake_validate(captured: dict, failing=()):
    def validate(**kwargs):
        captured.update(kwargs)
        checks = [
            {"check_id": name, "status": "fail" if name in failing else "pass", "evidence": {}}
            for name in ("24_unique_runs", "emulator_component_signs_and_channel_pattern")
        ]
        failed = [c["check_id"] for c in checks if c["status"] == "fail"]
        return {
            "checks": checks, "failed_checks": failed,
            "status": "fail" if failed else "pass",
            "dataset_id": kwargs["experiment"]["dataset_id"],
            "analysis_id": kwargs["analysis"]["analysis_id"], "report_id": None,
        }
    return validate


def test_revalidate_reads_workspace_writes_only_the_new_report(tmp_path, monkeypatch) -> None:
    ws = _workspace(tmp_path)
    captured: dict = {}
    monkeypatch.setattr(module, "validate_synthetic_campaign", _fake_validate(captured))
    before = _tree_hash(ws)
    out = tmp_path / "out" / "report.json"
    result = module.revalidate_workspace(ws, ANALYSIS_ID, output=out)
    assert _tree_hash(ws) == before  # campaign and analysis untouched
    assert out.is_file()
    assert json.loads(out.read_text())["analysis_id"] == ANALYSIS_ID
    assert result["status"] == "pass"
    assert captured["analysis"]["path"].endswith(f"analyses/experiment1/{ANALYSIS_ID}")
    assert captured["experiment"]["dataset_id"] == "dataset_x"
    assert captured["report"] is None  # no rendered report bound: reported, not invented
    # absolute paths recorded at campaign time follow the workspace
    assert captured["run_results"][0]["run_features"]["path"] == f"{ws.resolve()}/data/derived/run_1"


def test_default_output_is_outside_the_workspace_and_leaves_it_unchanged(tmp_path, monkeypatch) -> None:
    ws = _workspace(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(module, "validate_synthetic_campaign", _fake_validate({}))
    before = _tree_hash(ws)
    result = module.revalidate_workspace(ws, ANALYSIS_ID)
    assert _tree_hash(ws) == before  # whole workspace tree unchanged, default output
    target = Path(result["report_path"])
    assert target.is_file()
    assert ws.resolve() not in target.parents
    assert target.parent == cwd.resolve() / "revalidation_reports"


def test_default_output_with_cwd_inside_workspace_still_lands_outside(tmp_path, monkeypatch) -> None:
    ws = _workspace(tmp_path)
    monkeypatch.chdir(ws)
    monkeypatch.setattr(module, "validate_synthetic_campaign", _fake_validate({}))
    before = _tree_hash(ws)
    result = module.revalidate_workspace(ws, ANALYSIS_ID)
    assert _tree_hash(ws) == before
    assert ws.resolve() not in Path(result["report_path"]).parents


def test_unknown_analysis_is_refused(tmp_path) -> None:
    with pytest.raises(module.RevalidationError):
        module.revalidate_workspace(_workspace(tmp_path), "analysis_20990101_001")


def test_cli_prints_table_and_exits_nonzero_on_failure(tmp_path, monkeypatch, capsys) -> None:
    ws = _workspace(tmp_path)
    monkeypatch.setattr(
        module, "validate_synthetic_campaign",
        _fake_validate({}, failing=("emulator_component_signs_and_channel_pattern",)),
    )
    code = cli.main(
        ["revalidate", "--workspace", str(ws), "--analysis-id", ANALYSIS_ID,
         "--output", str(tmp_path / "r.json")]
    )
    out = capsys.readouterr().out
    assert code == 1
    assert "24_unique_runs" in out and "PASS" in out
    assert "emulator_component_signs_and_channel_pattern" in out and "FAIL" in out
    assert "OVERALL: FAIL" in out
