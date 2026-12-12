from __future__ import annotations

import math
import random
from pathlib import Path
from types import SimpleNamespace

import pytest

from eeg.acquisition.openbci_sd import OPENBCI_ADS1299_SCALE_UV
from eeg.technical_validation.cyton_daisy_timing import (
    DOCUMENTED_MODEL,
    MODEL_TIMING_MS,
    assess_cyton_daisy_timing,
    publish_timing_result,
    reconstruct_firmware_mean_uv,
    resolve_counter_anchors,
)


def _fixture(*, daisy_shift=0, flat=False, outlier=False, anchor_start=20):
    rng = random.Random(20260813)
    sd = []
    for sample in range(720):
        row = []
        for channel in range(16):
            if flat:
                value = 2.0 + channel * 0.01
            else:
                value = (
                    10.0 * math.sin(0.071 * sample + channel * 0.19)
                    + 3.0 * math.sin(0.173 * sample + channel * 0.07)
                    + rng.uniform(-0.4, 0.4)
                )
            row.append(value)
        sd.append(row)
    anchors = list(range(anchor_start, 680, 2))
    wireless = []
    for row_index, anchor in enumerate(anchors):
        row = [
            reconstruct_firmware_mean_uv(sd[anchor][channel], sd[anchor + 1][channel])
            for channel in range(8)
        ]
        shifted = anchor + 2 * daisy_shift
        row.extend(
            reconstruct_firmware_mean_uv(sd[shifted - 1][channel], sd[shifted][channel])
            for channel in range(8, 16)
        )
        if outlier:
            row[15] = 100.0 * math.sin(row_index * 0.41)
        wireless.append(row)
    phase4b = {
        "fit_available": True,
        "run_complete": True,
        "residual_qc_eligible": True,
        "host_clock_domain": "lsl_local_clock.v1",
        "primary_fit": {"observed_intercept_seconds": 1.0, "host_seconds_per_sd_sample": 0.004},
    }
    return {
        "workflow_id": "timing-workflow-test",
        "run_id": "run-test",
        "evidence_id": "evidence-test",
        "wireless_source_identity": "wireless-test",
        "sd_source_identity": "sd-test",
        "phase4b_alignment_identity": "phase4b-test",
        "software_provenance": {"git_commit": "a" * 40, "brainflow_version": "5.22.2"},
        "hardware_identity": {
            "brainflow_board_id": 2,
            "board_family": "Cyton+Daisy",
            "configured_channel_count": 16,
            "firmware_version": "v3.1.2",
            "firmware_query_status": "established",
            "firmware_raw_response": "Firmware: v3.1.2$$$",
            "firmware_identity_source_reference": "prepared BoardShim config_board('V') response",
            "firmware_identity_recorded_by": "automatic_connection_setup",
            "firmware_physical_query_performed": True,
            "firmware_query_outcome_reason": "one_unique_semantic_version",
        },
        "wireless_to_sd_even_indices": anchors,
        "wireless": {
            "server_owned": True,
            "sample_rate_hz": 125,
            "continuity_status": "complete",
            "continuity": [True] * len(wireless),
            "channels_uv": wireless,
        },
        "sd": {
            "server_owned": True,
            "sample_rate_hz": 250,
            "continuity_status": "complete",
            "continuity": [True] * len(sd),
            "channels_uv": sd,
        },
        "sd_association": {"state": "matched_complete", "canonical_run_id": "run-test"},
        "phase4b_alignment": phase4b,
    }


def test_source_model_regression_pins_parity_averaging_pairing_and_sign():
    result = assess_cyton_daisy_timing(_fixture())
    transport = result["documented_transport"]
    assert transport["packet_order"] == "even Daisy packet, then following odd Cyton packet"
    assert transport["cyton_effective_time_samples_from_even_counter"] == 0.5
    assert transport["daisy_effective_time_samples_from_even_counter"] == -0.5
    assert transport["documented_expected_daisy_minus_cyton_ms"] == -4.0
    assert MODEL_TIMING_MS[DOCUMENTED_MODEL] == -4.0
    assert result["classification"] == "documented_model_supported"
    assert result["observed_best_model"] == DOCUMENTED_MODEL
    assert result["observed_daisy_minus_cyton_ms"] == -4.0
    assert result["correction_applied"] is False


def test_source_model_regression_pins_signed_integer_firmware_average():
    scale = OPENBCI_ADS1299_SCALE_UV
    assert reconstruct_firmware_mean_uv(2 * scale, 3 * scale) == 2 * scale
    assert reconstruct_firmware_mean_uv(-2 * scale, -3 * scale) == -2 * scale


def test_previous_adjacent_row_fixture_is_selected_with_negative_eight_ms_shift():
    result = assess_cyton_daisy_timing(_fixture(daisy_shift=-1))
    assert result["classification"] == "alternate_adjacent_pairing_supported"
    assert result["observed_best_model"] == "daisy_previous_wireless_row.v1"
    assert result["observed_daisy_minus_cyton_ms"] == -12.0
    assert result["row_shift_interpretation"]["adjacent_row_difference_from_documented_ms"] == -8.0


def test_following_adjacent_row_fixture_is_selected_with_positive_eight_ms_shift():
    result = assess_cyton_daisy_timing(_fixture(daisy_shift=1))
    assert result["classification"] == "alternate_adjacent_pairing_supported"
    assert result["observed_best_model"] == "daisy_following_wireless_row.v1"
    assert result["observed_daisy_minus_cyton_ms"] == 4.0
    assert result["row_shift_interpretation"]["adjacent_row_difference_from_documented_ms"] == 8.0


def test_flat_fixture_is_inconclusive_instead_of_selecting_a_model():
    result = assess_cyton_daisy_timing(_fixture(flat=True))
    assert result["classification"] == "inconclusive_insufficient_observability"
    assert result["observed_best_model"] is None


def test_wireless_counter_gap_invalidates_recording():
    evidence = _fixture()
    evidence["wireless"]["continuity_status"] = "discontinuous"
    evidence["wireless"]["continuity"][100] = False
    result = assess_cyton_daisy_timing(evidence)
    assert result["classification"] == "invalid_recording"
    assert result["observed_best_model"] is None


def test_sd_row_loss_invalidates_recording():
    evidence = _fixture()
    evidence["sd"]["continuity_status"] = "discontinuous"
    evidence["sd"]["continuity"][200] = False
    result = assess_cyton_daisy_timing(evidence)
    assert result["classification"] == "invalid_recording"


def test_wrong_sd_association_is_rejected_before_timing_inference():
    evidence = _fixture()
    evidence["sd_association"]["canonical_run_id"] = "another-run"
    result = assess_cyton_daisy_timing(evidence)
    assert result["classification"] == "invalid_recording"
    assert "matched Run" in result["limitations"][0]


def test_missing_primary_phase4b_is_not_evaluable():
    evidence = _fixture()
    evidence["phase4b_alignment"]["fit_available"] = False
    result = assess_cyton_daisy_timing(evidence)
    assert result["classification"] == "not_evaluable_missing_phase4b"
    assert result["observed_daisy_minus_cyton_ms"] is None


def test_wrong_brainflow_version_is_invalid():
    wrong_version = _fixture()
    wrong_version["software_provenance"]["brainflow_version"] = "5.22.1"
    assert assess_cyton_daisy_timing(wrong_version)["classification"] == "invalid_recording"


@pytest.mark.parametrize(
    ("updates", "label"),
    [
        ({"firmware_version": None}, "missing"),
        ({"firmware_query_status": "not_established"}, "unknown"),
        ({"firmware_version": "custom-v3.1.2"}, "custom"),
        (
            {
                "firmware_version": "v3.1.1",
                "firmware_raw_response": "Firmware: v3.1.1$$$",
            },
            "unsupported",
        ),
    ],
)
def test_only_source_pinned_stock_firmware_identity_is_evaluable(updates, label):
    evidence = _fixture()
    evidence["hardware_identity"].update(updates)
    result = assess_cyton_daisy_timing(evidence)
    assert result["classification"] == "invalid_recording", label
    assert result["status"] == "not_evaluable"


def test_group_disagreement_does_not_publish_a_timing_offset():
    evidence = _fixture()
    sd = evidence["sd"]["channels_uv"]
    anchors = evidence["wireless_to_sd_even_indices"]
    for row_index, anchor in enumerate(anchors):
        for channel in range(8):
            evidence["wireless"]["channels_uv"][row_index][channel] = (
                sd[anchor + 10][channel] + sd[anchor + 11][channel]
            ) / 2.0
    result = assess_cyton_daisy_timing(evidence)
    assert result["classification"] == "inconsistent_group_pairing"
    assert result["observed_daisy_minus_cyton_ms"] is None


def test_one_channel_outlier_is_reported_without_dominating_group():
    result = assess_cyton_daisy_timing(_fixture(outlier=True))
    assert result["classification"] == "documented_model_supported"
    assert "CH16" in result["model_selection"]["anomalous_channels"]
    assert result["model_selection"]["consistent_daisy_channels"] == 7


def test_edge_anchor_is_excluded_from_every_fixed_model_without_negative_wraparound():
    evidence = _fixture(anchor_start=2)
    evidence["sd"]["channels_uv"][-1] = [1e9] * 16
    result = assess_cyton_daisy_timing(evidence)
    assert result["classification"] == "documented_model_supported"
    expected_usable_rows = len(evidence["wireless_to_sd_even_indices"]) - 1
    for model in result["per_model_metrics"].values():
        for group in ("cyton", "daisy"):
            assert all(
                channel["sample_count"] == expected_usable_rows
                for channel in model[group]["channels"]
            )


def test_phase4b_selects_counter_wrap_occurrence_then_requires_exact_two_row_steps():
    rows = [SimpleNamespace(board_sample_counter=index % 256) for index in range(1000)]
    counters = [(300 + 2 * index) % 256 for index in range(300)]
    wireless = {
        "packet_counters": counters,
        "timestamps_s": [10.0 + (300 + 2 * index) * 0.004 + 0.004 for index in range(300)],
    }
    anchors = resolve_counter_anchors(
        wireless, rows, intercept_s=10.0, seconds_per_sample=0.004
    )
    assert anchors == list(range(300, 900, 2))


def test_human_readable_publication_is_qc_only_and_never_claims_correction(tmp_path):
    result = assess_cyton_daisy_timing(_fixture())
    publication = publish_timing_result(result, root=tmp_path)
    note = Path(publication["human_readable_path"]).read_text(encoding="utf-8")
    assert "Correction applied: false" in note
    assert "No Cyton-Daisy timing correction has been applied." in note
