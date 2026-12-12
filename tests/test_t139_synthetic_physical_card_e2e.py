"""T-139 end to end: one synthetic campaign Run on the physical card path (slow)."""

from __future__ import annotations

import pytest

from eeg.acquisition.openbci_sd import inspect_openbci_cyton_daisy_sd, sd_unbroken_stretches
from emulators.synthetic_physical_card import PhysicalCardModel


@pytest.mark.slow
@pytest.mark.asyncio
async def test_synthetic_single_run_takes_the_physical_card_path_end_to_end(request):
    """One campaign Run: physical parser -> D-76 stretch fit -> 96 exact slices."""

    import json
    import shutil
    import uuid
    from pathlib import Path

    from eeg.acquisition.run_artifacts import resolve_run_artifacts
    from eeg.testing.contracts import ClockMode, TestingWorkflowConfig
    from eeg.testing.synthetic_runtime import execute_synthetic_single_run

    task_root = Path.cwd() / ".s" / uuid.uuid4().hex[:6]
    request.addfinalizer(lambda: shutil.rmtree(task_root, ignore_errors=True))
    workspace = task_root / "campaign-workspace"
    result = await execute_synthetic_single_run(
        workspace,
        TestingWorkflowConfig(
            profile_id="synthetic_full_campaign.v1",
            clock_mode=ClockMode.VIRTUAL,
            run_slot=1,
            seed=913682553,
            workspace_id="t139-physical-card",
        ),
    )
    attempt = Path(result["ordinary_attempt"]["attempt_path"])
    artifacts = resolve_run_artifacts(attempt)
    assert artifacts.sd_source_kind == "physical_openbci_cyton_daisy"
    # Provenance: synthetic data, physical layout -- never real-hardware evidence.
    assert artifacts.runtime_manifest["sources"]["lsl"]["source"] == "emulator"
    assert artifacts.runtime_manifest["sources"]["sd_card"]["synthetic"] is True
    from eeg.evidence.bundle_finalization import RunBundleFinalizer

    record = RunBundleFinalizer(attempt.parent).evaluate_sd_alignment(attempt, artifacts.sd_source)
    assert record["hardware_interface_status"] == "emulator_physical_layout"
    assert record["sd_layout"] == "physical_v312" and record["synthetic"] is True

    # The attached card is the real layout: many stamped stretches, counter at 00
    # in each, drift, and a v3.1.2 close.
    inspection = inspect_openbci_cyton_daisy_sd(artifacts.sd_source)
    stretches = sd_unbroken_stretches(inspection)
    assert len(stretches) == len(PhysicalCardModel().pre_pauses_s) + 1 + len(PhysicalCardModel().post_pauses_s)
    assert all(inspection.rows[s.first_row].board_sample_counter == 0 for s in stretches)
    assert inspection.terminal_partial is not None
    assert len(inspection.stream_boundary_stamps) >= 2 * (len(stretches) - 1)

    # D-76: the fit used the one main stretch, RUN_START / RUN_END were listed and left out.
    extraction = Path(result["run_extraction"]["path"])
    summary = json.loads((extraction / "alignment_summary.json").read_text(encoding="utf-8"))
    assert summary["fit_stretch"]["index"] == len(PhysicalCardModel().pre_pauses_s)
    assert {row["frame_type"] for row in summary["fit_excluded_anchors"]} == {"RUN_START", "RUN_END"}
    assert result["epoch_count"] == 96
    assert result["sample_contract_verification"]["status"] == "pass"

    # Non-zero SD-vs-host drift, recovered by the fit (slope is host seconds per SD row).
    slope = float(summary["primary_fit"]["primary_fit"]["slope"]
                  if "primary_fit" in summary["primary_fit"] else summary["primary_fit"]["slope"])
    drift_ppm = ((1.0 / slope) / 250.0 - 1.0) * 1e6
    assert drift_ppm == pytest.approx(PhysicalCardModel().clock_drift_ppm, abs=15.0)
