from __future__ import annotations

import inspect

import numpy as np
import pytest

from eeg.api_models import ProtocolStartPayload
from eeg.routes_protocols import experiment1_acquisition_gate
from emulators.openbci import SyntheticOpenBCIBoard


def test_openbci_facade_sd_and_wireless_share_authoritative_frames(tmp_path):
    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd", seed=2026)
    board.set_vr_emulator_active(True)
    board.set_condition(visual_state="WHITE", rate_hz=90)
    authoritative = board.generate_authoritative_samples(start_index=0, num_samples=3)
    wireless = board.generate_wireless_samples(start_cycle=0, num_rows=1)
    assert np.array_equal(wireless.values_uv[0:8, 0], np.mean(authoritative[0:8, 0:2], axis=1))
    assert np.array_equal(wireless.values_uv[8:16, 0], np.mean(authoritative[8:16, 1:3], axis=1))


def test_openbci_facade_chunk_and_polling_order_do_not_change_values(tmp_path):
    first = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd-a", seed=2026)
    second = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd-b", seed=2026)
    for board in (first, second):
        board.set_vr_emulator_active(True)
        board.set_condition(visual_state="WHITE", rate_hz=90)
    whole = first.generate_wireless_samples(start_cycle=0, num_rows=100).values_uv
    second.generate_authoritative_samples(start_index=500, num_samples=100)
    late = second.generate_wireless_samples(start_cycle=40, num_rows=60).values_uv
    early = second.generate_wireless_samples(start_cycle=0, num_rows=40).values_uv
    assert np.array_equal(whole, np.concatenate([early, late], axis=1))


def test_openbci_public_wireless_matrix_remains_16_channels(tmp_path):
    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd")
    rows = board.generate_wireless_samples(start_cycle=0, num_rows=7)
    assert rows.values_uv.shape == (16, 7)


def test_openbci_obsolete_generation_entrypoints_are_not_reachable(tmp_path):
    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd")
    constructor_parameters = inspect.signature(SyntheticOpenBCIBoard).parameters
    assert not hasattr(board, "generate_samples")
    assert not hasattr(board, "_generate_samples_at_rate")
    assert not hasattr(board, "_live_stream_decimation_factor")
    assert "stream_sample_rate_hz" not in constructor_parameters
    assert "sd_sample_rate_hz" not in constructor_parameters
    assert "sample_rate_hz" not in inspect.signature(
        board.generate_authoritative_samples
    ).parameters


def test_openbci_status_identifies_wireless_derivation_and_provisional_gate(tmp_path):
    status = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd").status()
    assert status["live_stream_source"] == "cyton_daisy_adjacent_average_v1"
    assert status["wireless_interface_status"] == "provisional"
    assert status["formal_acquisition_allowed"] is False
    assert "live_stream_decimation_factor" not in status


@pytest.mark.parametrize(
    ("hypothesis_name", "mode", "allowed"),
    [
        ("aliasing_nyquist_proof", "formal", False),
        ("aliasing_nyquist_proof", "technical_pilot", True),
        ("aliasing_nyquist_proof", "emulator_validation", True),
        ("aliasing_nyquist_proof", "sandbox", True),
        ("aliasing_nyquist_proof", "nonformal", True),
        ("unrelated_protocol", "formal", True),
    ],
)
def test_revised_formal_gate_is_scoped(hypothesis_name, mode, allowed):
    result = experiment1_acquisition_gate(hypothesis_name, mode)
    assert result["allowed"] is allowed
    assert result["hardware_interface_status"] == "provisional"


@pytest.mark.parametrize(
    "mode", ["formal", "technical_pilot", "emulator_validation", "sandbox", "nonformal"]
)
def test_protocol_start_payload_accepts_explicit_acquisition_modes(mode):
    assert ProtocolStartPayload(acquisition_mode=mode).acquisition_mode == mode
