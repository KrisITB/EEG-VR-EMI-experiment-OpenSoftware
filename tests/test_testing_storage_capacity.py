from __future__ import annotations

import errno
from pathlib import Path

import pytest

from eeg.testing.contracts import ClockMode, TestingWorkflowConfig as WorkflowConfig
from eeg.testing.service import TestingCampaignService as CampaignService
from eeg.testing import storage as storage_module
from eeg.testing.storage import (
    MINIMUM_SAFETY_MARGIN,
    StorageCapacityError as CapacityError,
    assert_not_enospc,
    capacity_check,
    estimate_tier4_storage,
    stage_budget,
)


def test_estimator_is_deterministic_scales_and_binds_sample_contract() -> None:
    first = estimate_tier4_storage()
    second = estimate_tier4_storage()
    assert first == second
    assert estimate_tier4_storage(run_count=12)["estimated_peak_additional_bytes"] < first[
        "estimated_peak_additional_bytes"
    ]
    assert first["components"]["single_copy_core_samples"] == 1_105_920_000
    assert first["sample_contract"]["wireless_samples_per_epoch"] == 1250
    assert first["sample_contract"]["sd_samples_per_epoch"] == 2500
    assert first["required_safety_reserve_bytes"] >= int(
        first["estimated_peak_additional_bytes"] * MINIMUM_SAFETY_MARGIN
    )
    assert first["components"]["features_analysis_permutation_cache"] > 0
    assert first["components"]["report_export_and_atomic_staging"] > 0
    calibration = first["current_architecture_calibration"]
    # T-290 (2026-11-12): recalibrated from the measured complete Tier 4 campaigns.
    assert calibration["representative_run_workspace_bytes"] == 366_302_549
    assert calibration["projected_run_workspace_bytes"] == 8_791_261_176
    assert calibration["complete_current_report_measured"] is True
    assert not any("bundle" in key or "sealed" in key for key in first["components"])


# --- T-290 (2026-11-12): the estimate is based on the measured Tier 4 peak ---------
# Recorded peak of a complete 24-Run Tier 4 campaign: "about 8.7 GB" (ledger T-290;
# workspaces t4-p12-20261111 and t4-final-20261112b), taken as 8.75 GiB.
T290_MEASURED_PEAK_BYTES = 9_395_240_960
T290_RESERVE_BYTES = 2_348_810_240
T290_REQUIRED_FREE_BYTES = 11_744_051_200
# Exact bytes of the raw evidence plus the attached card-file copies of all 24 Runs
# (campaign_state.v1.json of t4-final-20261112b: raw_inventory + attach_status).
T290_MEASURED_RAW_AND_ATTACHED_BYTES = 3_301_990_445 + 1_165_418_496


def test_required_free_space_is_the_measured_peak_plus_the_unchanged_25_percent() -> None:
    estimate = estimate_tier4_storage()
    assert MINIMUM_SAFETY_MARGIN == 0.25
    assert estimate["safety_margin_fraction"] == 0.25
    assert estimate["observed_calibration_bytes"] == T290_MEASURED_PEAK_BYTES
    assert estimate["estimated_peak_additional_bytes"] == T290_MEASURED_PEAK_BYTES
    assert estimate["required_safety_reserve_bytes"] == T290_RESERVE_BYTES
    assert estimate["total_required_free_bytes"] == T290_REQUIRED_FREE_BYTES
    # The model no longer exceeds the measurement, and never sits far below it.
    modeled = estimate["modeled_peak_additional_bytes"]
    assert T290_MEASURED_PEAK_BYTES - 24 < modeled <= T290_MEASURED_PEAK_BYTES


def test_recalibrated_model_is_never_below_what_was_measured() -> None:
    estimate = estimate_tier4_storage()
    components = estimate["components"]
    assert all(value >= 0 for value in components.values())
    assert (
        components["measured_raw_and_sd_evidence"] >= T290_MEASURED_RAW_AND_ATTACHED_BYTES
    )
    # Analysis outputs of t4-p12-20261111 measured 52,344,409 bytes at rest.
    assert storage_module.CURRENT_ANALYSIS_REPORT_ALLOWANCE_BYTES >= 52_344_409
    assert estimate["estimated_peak_additional_bytes"] >= T290_MEASURED_PEAK_BYTES


def test_safety_margin_floor_cannot_be_lowered() -> None:
    with pytest.raises(ValueError):
        estimate_tier4_storage(safety_margin=0.2499)
    more = estimate_tier4_storage(safety_margin=0.5)
    assert more["total_required_free_bytes"] > T290_REQUIRED_FREE_BYTES


@pytest.mark.parametrize(
    ("stage", "remaining_runs", "expected_additional"),
    [
        ("campaign_start", 0, 9_395_240_960),
        ("before_run", 24, 9_395_240_952),
        ("before_run", 1, 970_282_325),
        ("before_finalize_run", 0, 366_302_549),
        ("before_run_extraction", 0, 366_302_549),
        ("before_experiment_extraction", 0, 67_108_864),
        ("before_features", 0, 536_870_912),
        ("before_analysis", 0, 536_870_912),
        ("before_report", 0, 268_435_456),
    ],
)
def test_stage_budgets_are_pinned_and_always_carry_the_full_reserve(
    stage: str, remaining_runs: int, expected_additional: int
) -> None:
    additional, reserve = stage_budget(
        estimate_tier4_storage(), stage, remaining_runs=remaining_runs
    )
    assert additional == expected_additional
    assert reserve == T290_RESERVE_BYTES


def test_preflight_refuses_one_byte_below_the_required_figure_and_passes_at_it(
    tmp_path: Path,
) -> None:
    additional, reserve = stage_budget(estimate_tier4_storage(), "campaign_start")
    with pytest.raises(CapacityError) as caught:
        capacity_check(
            tmp_path,
            stage="campaign_start",
            estimated_additional_bytes=additional,
            required_safety_reserve_bytes=reserve,
            disk_usage_provider=lambda _path: {"free": T290_REQUIRED_FREE_BYTES - 1},
        )
    assert caught.value.check["status"] == "blocked_insufficient_storage"
    assert caught.value.check["total_required_free_bytes"] == T290_REQUIRED_FREE_BYTES
    assert caught.value.check["difference_bytes"] == 1
    for free in (T290_REQUIRED_FREE_BYTES, T290_REQUIRED_FREE_BYTES + 1):
        passed = capacity_check(
            tmp_path,
            stage="campaign_start",
            estimated_additional_bytes=additional,
            required_safety_reserve_bytes=reserve,
            disk_usage_provider=lambda _path, free=free: {"free": free},
        )
        assert passed["status"] == "pass"
        assert passed["total_required_free_bytes"] == T290_REQUIRED_FREE_BYTES


@pytest.mark.asyncio
async def test_release_candidate_preflight_blocks_one_byte_below_the_required_figure(
    tmp_path: Path,
) -> None:
    service = CampaignService(
        workspace_root=tmp_path / "w",
        production_data_root=tmp_path / "production",
        recover_interrupted=False,
        storage_disk_usage_provider=lambda _path: {"free": T290_REQUIRED_FREE_BYTES - 1},
    )
    state = await service.start_full_campaign(
        WorkflowConfig(
            profile_id="synthetic_full_campaign.v1",
            clock_mode=ClockMode.VIRTUAL,
            workspace_id="blocked-tier4-one-byte",
            validation_scope="software release-candidate validation only",
        )
    )
    assert state["status"] == "blocked"
    assert state["run_progress"]["completed"] == 0
    block = state["storage_capacity_block"]
    assert block["status"] == "blocked_insufficient_storage"
    assert block["total_required_free_bytes"] == T290_REQUIRED_FREE_BYTES
    assert block["difference_bytes"] == 1


def test_verified_reuse_reduces_only_modeled_reusable_bytes() -> None:
    baseline = estimate_tier4_storage(observed_complete_bytes=None)
    reused = estimate_tier4_storage(
        observed_complete_bytes=None, verified_reusable_bytes=1024
    )
    assert baseline["modeled_peak_additional_bytes"] - reused["modeled_peak_additional_bytes"] == 1024


@pytest.mark.parametrize(
    "stage",
    [
        "before_run",
        "before_finalize_run",
        "before_run_extraction",
        "before_experiment_extraction",
        "before_features",
        "before_analysis",
        "before_report",
    ],
)
def test_capacity_checks_block_before_every_large_stage(tmp_path: Path, stage: str) -> None:
    estimate = estimate_tier4_storage(observed_complete_bytes=None)
    additional, reserve = stage_budget(estimate, stage, remaining_runs=24)
    with pytest.raises(CapacityError) as caught:
        capacity_check(
            tmp_path,
            stage=stage,
            estimated_additional_bytes=additional,
            required_safety_reserve_bytes=reserve,
            disk_usage_provider=lambda _path: {"free": 1},
        )
    assert caught.value.check["total_required_free_bytes"] > 1
    assert caught.value.check["available_bytes"] == 1
    assert caught.value.check["stage"] == stage


@pytest.mark.asyncio
async def test_release_candidate_preflight_persists_block_before_campaign_start(tmp_path: Path) -> None:
    service = CampaignService(
        workspace_root=tmp_path / "w",
        production_data_root=tmp_path / "production",
        recover_interrupted=False,
        storage_disk_usage_provider=lambda _path: {"free": 1},
    )
    state = await service.start_full_campaign(
        WorkflowConfig(
            profile_id="synthetic_full_campaign.v1",
            clock_mode=ClockMode.VIRTUAL,
            workspace_id="blocked-tier4",
            validation_scope="software release-candidate validation only",
        )
    )
    assert state["status"] == "blocked"
    assert state["run_progress"]["completed"] == 0
    assert state["storage_capacity_block"]["available_bytes"] == 1
    assert state["production_eligibility"] is False
    assert state["formal_slot_effect"] == "none"


def test_enospc_is_reported_as_storage_block() -> None:
    with pytest.raises(CapacityError) as caught:
        assert_not_enospc(OSError(errno.ENOSPC, "disk full"))
    assert caught.value.check["status"] == "blocked_enospc"
