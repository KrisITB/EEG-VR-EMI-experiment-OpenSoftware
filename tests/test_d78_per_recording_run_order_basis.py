"""D-78 (2026-10-29) supersedes D-53's card-only run-order basis.

Synthetic data through the real ``_compute_component_statistics`` path: each
recording's own D-36 run-order check sets THAT recording's basis (24 Runs or
12 reversal-pair means). A trip on the card no longer moves the live stream,
and a trip on the live stream now moves the live stream's own test.
"""

from __future__ import annotations

import numpy as np

from eeg.analysis import scientific_service
from eeg.analysis.scientific_policy import STREAMS
from eeg.reports import primary_results_text as prt

from tests.test_run_level_primary_orchestration import (
    _inputs,
    _patch_supporting_methods,
)

COMPONENT = "condition_72_h1"
SD, WIRELESS = STREAMS.index("sd"), STREAMS.index("wireless")


def _noise(seed: int) -> np.ndarray:
    return 0.4 + np.random.default_rng(seed).normal(0.0, 0.05, 24)


def _run(monkeypatch, sd: np.ndarray, wireless: np.ndarray) -> dict:
    inputs = _inputs()
    diffs = np.zeros((24, 2))
    diffs[:, SD] = sd
    diffs[:, WIRELESS] = wireless
    inputs["run_differences_db"][COMPONENT] = diffs
    _patch_supporting_methods(monkeypatch, lmm_status="complete")
    return scientific_service._compute_component_statistics(inputs)


def _trend() -> np.ndarray:
    return 0.4 + np.linspace(-1.0, 1.0, 24) + _noise(1) - 0.4


def test_sd_trip_moves_only_the_sd_test_to_pair_means(monkeypatch) -> None:
    result = _run(monkeypatch, _trend(), _noise(2))
    dep = result["run_order_dependence"][COMPONENT]
    assert dep["per_path"]["sd"]["tripped"] is True
    assert dep["per_path"]["wireless"]["tripped"] is False
    assert dep["analysis_basis_by_recording"] == {
        "sd": "reversal_pair_means", "wireless": "24_run",
    }
    comp = result["primary_component_results"][COMPONENT]
    assert comp["analysis_basis_by_recording"]["sd"] == "reversal_pair_means"
    sd = comp["pathways"]["sd"]
    assert sd["analysis_basis"] == "reversal_pair_means"
    assert sd["n_runs"] == 12 and sd["degrees_of_freedom"] == 11
    wireless = comp["pathways"]["wireless"]
    assert wireless["analysis_basis"] == "24_run"
    assert wireless["n_runs"] == 24 and wireless["degrees_of_freedom"] == 23


def test_wireless_only_trip_moves_only_the_wireless_test(monkeypatch) -> None:
    result = _run(monkeypatch, _noise(3), _trend())
    dep = result["run_order_dependence"][COMPONENT]
    assert dep["per_path"]["wireless"]["tripped"] is True
    assert dep["per_path"]["sd"]["tripped"] is False
    assert dep["any_path_tripped"] is True
    assert dep["per_path"]["wireless"]["trend"]["p_value"] < 0.05
    comp = result["primary_component_results"][COMPONENT]
    assert comp["pathways"]["sd"]["analysis_basis"] == "24_run"
    assert comp["pathways"]["sd"]["n_runs"] == 24
    assert comp["pathways"]["wireless"]["analysis_basis"] == "reversal_pair_means"
    assert comp["pathways"]["wireless"]["n_runs"] == 12






def test_legacy_independent_unit_follows_the_sd_basis_per_recording(monkeypatch) -> None:
    result = _run(monkeypatch, _noise(3), _trend())
    comp = result["primary_component_results"][COMPONENT]
    assert comp["independent_unit_by_recording"] == {
        "sd": "Run", "wireless": "reversal_pair_mean",
    }
    assert comp["independent_unit"] == "Run"
    assert comp["required_run_count"] == 24
