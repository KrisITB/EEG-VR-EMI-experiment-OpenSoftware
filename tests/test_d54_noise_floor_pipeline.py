"""D-54 (FR-03) stage-decoupling proof on the synthetic report fixture.

The fixture's prepared scientific inputs are the same generator that produced
the 2026-09-29 synthetic campaign report.  The real ordinary analysis writes the
D-54 artifact with its identity and digest; the real ordinary report reads it
back.  The report stage is then re-run with the inputs of the analysis stage
absent (only the saved artifact on disk) to show it needs no re-analysis.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest

from eeg.analysis.noise_floor import (
    D54_ARTIFACT_RELATIVE_PATH,
    verify_noise_floor_sensitivity,
)


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    root = Path(tempfile.mkdtemp(prefix="d54-"))
    previous = {
        key: os.environ.get(key)
        for key in ("EEG_DATA_ROOT", "EXPERIMENT1_DATA_ROOT", "EEG_TESTING_WORKSPACE_ROOT")
    }
    for key in previous:
        os.environ[key] = str(root / key.lower())
    import eeg.testing.synthetic_report_fixture as fixture

    summary = fixture.generate_fixture(root / "out")
    yield summary
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    shutil.rmtree(root, ignore_errors=True)


@pytest.mark.slow
def test_analysis_saves_d54_artifact_with_identity_and_digest(generated) -> None:
    manifest_path = Path(generated["analysis_manifest"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    block = manifest["d44_noise_floor"]
    assert block["decision"] == "D-54" and block["status"] == "complete"
    assert block["artifact"] == D54_ARTIFACT_RELATIVE_PATH
    assert D54_ARTIFACT_RELATIVE_PATH in {
        item["relative_path"] for item in manifest["output_files"]
    }
    artifact = json.loads(
        (manifest_path.parent / D54_ARTIFACT_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    assert verify_noise_floor_sensitivity(artifact) == (True, None)
    assert artifact["digest"] == block["digest"]
    identity = artifact["input_identity"]
    assert identity["dataset_id"] and identity["accepted_run_count"] == 24
    assert identity["retained_epoch_count"] == {"sd": 2304, "wireless": 2304}
    assert len(artifact["rows"]) == 12
    for row in artifact["rows"]:
        for cell in row["rails"].values():
            assert cell["status"] == "evaluable"
            assert cell["minimum_detectable_amplitude_uv"] > 0


@pytest.mark.slow
def test_report_prints_the_twelve_amplitudes_from_the_saved_artifact(generated) -> None:
    summary = json.loads(Path(generated["report_summary"]).read_text(encoding="utf-8"))
    groups = json.dumps(summary)
    assert "d44-sensitivity" in groups
    support = summary["d44_noise_floor_reporting_support"]
    assert support["status"] == "complete" and support["reason"] is None
    assert support["input_identity"]["accepted_run_count"] == 24
    # Stage B (R15): the sensitivity table lives in the appendix tables.
    table = next(
        table
        for table in summary["appendix_only_tables"]
        if table["table_id"] == "d44-sensitivity"
    )
    # D-149: the twelve amplitudes are printed for each region (the whole head, then Fp1 and Fp2).
    assert len(table["rows"]) == 24
    assert [row[1] for row in table["rows"]] == ["whole head"] * 12 + ["Fp1 and Fp2"] * 12
    for row in table["rows"]:
        assert "not evaluable" not in " ".join(str(cell) for cell in row).lower()
    notes = " ".join(table["notes"])
    assert "D-54" in notes and "sha256:" in notes and "no pre-experiment" in notes.lower()


@pytest.mark.slow
def test_report_stage_reads_only_the_saved_artifact_and_flags_a_tampered_one(generated) -> None:
    """Stage decoupling: the report is regenerated from disk alone (no analysis
    inputs are supplied); a saved artifact that fails its digest prints
    'not evaluable' instead of a number."""

    from eeg.reports import OrdinaryReportConfig, generate_ordinary_report

    manifest_path = Path(generated["analysis_manifest"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    data_root = manifest_path.parents[3]
    artifact_path = manifest_path.parent / D54_ARTIFACT_RELATIVE_PATH
    original = artifact_path.read_text(encoding="utf-8")
    saved = json.loads(original)
    saved["rows"][0]["rails"]["sd"]["minimum_detectable_amplitude_uv"] = 123.0
    artifact_path.write_text(json.dumps(saved), encoding="utf-8")
    try:
        report = generate_ordinary_report(
            manifest["analysis_id"],
            OrdinaryReportConfig(data_root=data_root, include_pdf=False),
        )
        summary = json.loads(
            (Path(report.path) / "report_summary.v4.json").read_text(encoding="utf-8")
        )
    finally:
        artifact_path.write_text(original, encoding="utf-8")
    support = summary["d44_noise_floor_reporting_support"]
    assert support["status"] == "not_evaluable"
    assert "digest" in support["reason"]
    # Stage B (R15): the sensitivity table lives in the appendix tables.
    table = next(
        table
        for table in summary["appendix_only_tables"]
        if table["table_id"] == "d44-sensitivity"
    )
    assert all(row[6] == "not evaluable" and row[7] == "not evaluable" for row in table["rows"])
    assert "123" not in json.dumps(table)


@pytest.mark.slow
def test_analysis_saves_d82c_compatible_interference_for_the_report(generated) -> None:
    """D-82 (c): the saved artifact is a durable output the report only reads."""

    from eeg.analysis.compatible_interference import (
        D82C_ARTIFACT_RELATIVE_PATH,
        D82C_SCHEMA,
    )

    manifest_path = Path(generated["analysis_manifest"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["d82c_compatible_interference"]["artifact"] == D82C_ARTIFACT_RELATIVE_PATH
    assert D82C_ARTIFACT_RELATIVE_PATH in {
        item["relative_path"] for item in manifest["output_files"]
    }
    artifact = json.loads(
        (manifest_path.parent / D82C_ARTIFACT_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    assert artifact["schema_version"] == D82C_SCHEMA
    assert len(artifact["rows"]) == 48  # D-149: one row per test, both regions
    assert artifact["digest"] == manifest["d82c_compatible_interference"]["digest"]
