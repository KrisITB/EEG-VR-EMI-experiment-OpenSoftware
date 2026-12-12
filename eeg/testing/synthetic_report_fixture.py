"""Fast mathematical Experiment 1 analysis-to-report fixture.

This module deliberately starts at the prepared scientific-input boundary.  It
does not create acquisition attempts, accepted Main inputs, raw EEG, or
technical-validation evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from eeg.analysis.components import build_component_registry
from eeg.analysis.scientific_policy import CONDITIONS, STREAMS
from eeg.analysis.scientific_service import _write_ordinary_analysis
from eeg.contracts.path_authority import filesystem_path
from eeg.extraction.dataset import EXPERIMENT_DATASET_FILENAME
from eeg.reports import OrdinaryReportConfig, generate_ordinary_report
from eeg.sequence_allocation import load_allocation, lookup_run_entry


FIXTURE_SCHEMA = "experiment1_synthetic_report_fixture_parameters.v1"
FIXTURE_VERSION = "experiment1_fast_mathematical_report_fixture.v2"
SCIENTIFIC_FIXTURE_CONFIG_ID = "experiment1_synthetic_scientific_fixture_golden_v5.v1"
FIXTURE_PROFILE = "mixed"
SUPPORTED_FIXTURE_PROFILES = (
    FIXTURE_PROFILE,
    "strong_positive",
    "global_null",
    "primary_valid_lmm_not_evaluable",
)
DEFAULT_SEED = 20260813
SOURCE_TYPE = "synthetic_report_fixture"
PURPOSE = "PIPELINE_TEST"
FEATURE_CONFIG_ID = "synthetic_report_fixture_features_v1"
DATASET_ID = "synthetic_report_fixture_dataset_v1"
ANALYSIS_CONFIG_ID = "experiment1_run_level_scientific_analysis_v2"
CAMPAIGN_CONTEXT = "synthetic_report_fixture"
FREQUENCY_HZ = np.arange(0.0, 125.25, 0.25, dtype="<f8")
LOCAL_REVIEW_DIRECTORY = "local_review"
LOCAL_REVIEW_REPORT_DIRECTORY = "synthetic_report"
PRIVATE_WORKSPACE_DIRECTORY = "w"

_FIXTURE_SAFETY = {
    "source_type": SOURCE_TYPE,
    "scientific_authority": False,
    "main_slot_effect": "none",
    "real_hardware": False,
    "production_eligible": False,
    "technical_validation_eligible": False,
    "creates_acquisition_attempt": False,
    "creates_accepted_main_attempt": False,
}

# Active-condition effects in dB.  They are input parameters, not target
# statistics.  The ordinary analysis decides estimates, intervals and p-values.
_ACTIVE_EFFECTS_DB = {
    "condition_72_h1": {"sd": 3.20, "wireless": 2.40},
    "condition_72_h2": {"sd": 1.45, "wireless": 1.00},
    "condition_72_h3": {"sd": 0.00, "wireless": 0.00},
    "condition_80_h1": {"sd": 1.05, "wireless": 0.70},
    "condition_80_h2": {"sd": 0.35, "wireless": 0.20},
    "condition_80_h3": {"sd": 0.70, "wireless": 0.45},
    "condition_90_h1": {"sd": 0.00, "wireless": 0.00},
    "condition_90_h2": {"sd": -0.55, "wireless": -0.30},
    "condition_90_h3": {"sd": 0.15, "wireless": 0.00},
    "condition_120_h1": {"sd": -0.85, "wireless": -0.55},
    "condition_120_h2": {"sd": 2.10, "wireless": 1.35},
    "condition_120_h3": {"sd": -0.40, "wireless": -0.20},
}

_STRONG_POSITIVE_EFFECTS_DB = {
    component_id: {"sd": 5.0, "wireless": 4.0}
    for component_id in _ACTIVE_EFFECTS_DB
}
_GLOBAL_NULL_EFFECTS_DB = {
    component_id: {"sd": 0.0, "wireless": 0.0}
    for component_id in _ACTIVE_EFFECTS_DB
}

_SCENARIOS = {
    FIXTURE_PROFILE: {
        "description": (
            "Complete 24-Run report-development template with strong, modest, "
            "null, positive, and negative declared input effects."
        ),
        "active_condition_effects_db": _ACTIVE_EFFECTS_DB,
        "spectral_peak_amplitude_db_by_harmonic": {"1": 7.0, "2": 3.8, "3": 1.6},
        "balanced_null_nuisance": False,
        "injected_edge_cases": [
            "null component effects", "negative active-condition effects",
            "ACQUIRING/WEAK mains observations with null frequency",
        ],
    },
    "strong_positive": {
        "description": (
            "Complete 24-Run high-SNR report-development scenario with positive "
            "active-condition effects for every frozen H1-H3 component."
        ),
        "active_condition_effects_db": _STRONG_POSITIVE_EFFECTS_DB,
        "spectral_peak_amplitude_db_by_harmonic": {"1": 7.0, "2": 5.0, "3": 3.0},
        "balanced_null_nuisance": False,
        "injected_edge_cases": [
            "ACQUIRING/WEAK mains observations with null frequency",
        ],
    },
    "global_null": {
        "description": (
            "Complete 24-Run global-null report-development scenario with zero "
            "condition-associated component effects and spectral refresh peaks."
        ),
        "active_condition_effects_db": _GLOBAL_NULL_EFFECTS_DB,
        "spectral_peak_amplitude_db_by_harmonic": {"1": 0.0, "2": 0.0, "3": 0.0},
        "balanced_null_nuisance": True,
        "injected_edge_cases": [
            "balanced-null nuisance across 24 Runs",
            "ACQUIRING/WEAK mains observations with null frequency",
        ],
    },
    "primary_valid_lmm_not_evaluable": {
        "description": (
            "Complete 24-Run report-development scenario with valid Run-level primary "
            "results and deliberately non-evaluable epoch-level LMM sensitivity models."
        ),
        "active_condition_effects_db": _ACTIVE_EFFECTS_DB,
        "spectral_peak_amplitude_db_by_harmonic": {"1": 7.0, "2": 3.8, "3": 1.6},
        "balanced_null_nuisance": False,
        "force_lmm_sensitivity_not_evaluable": True,
        "injected_edge_cases": [
            "LMM sensitivity non-evaluable while Run-level primary remains valid",
            "ACQUIRING/WEAK mains observations with null frequency",
        ],
    },
}


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=_repository_root(),
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "not_recorded"
    value = result.stdout.strip().lower()
    return value if len(value) == 40 else "not_recorded"


def _allocation() -> tuple[dict, list[dict]]:
    path = (
        _repository_root()
        / "experiment_manifests"
        / "experiment1.v1"
        / "experiment_sequence_allocation.v1.json"
    )
    allocation = load_allocation(path)
    return allocation, [lookup_run_entry(allocation, number) for number in range(1, 25)]


def synthetic_fixture_manifest(
    *, profile: str = FIXTURE_PROFILE, seed: int = DEFAULT_SEED
) -> dict:
    """Return the complete structured generator parameters and coverage."""

    if profile not in SUPPORTED_FIXTURE_PROFILES:
        raise ValueError(f"Unsupported synthetic report fixture profile: {profile}")
    scenario = _SCENARIOS[profile]
    allocation, runs = _allocation()
    registry = build_component_registry()
    component_baselines = {
        component["component_id"]: (
            -14.0
            + 0.35 * CONDITIONS.index(int(component["active_condition_hz"]))
            - 1.15 * (int(component["harmonic"]) - 1)
        )
        for component in registry["components"]
    }
    return {
        "schema_version": FIXTURE_SCHEMA,
        "fixture_version": FIXTURE_VERSION,
        "scientific_fixture_config_id": SCIENTIFIC_FIXTURE_CONFIG_ID,
        "fixture_profile": profile,
        "seed": int(seed),
        **_FIXTURE_SAFETY,
        "scenario": scenario["description"],
        "component_registry_digest": registry["registry_digest"],
        "component_coordinates": [{
            key: component[key]
            for key in (
                "component_id", "active_condition_hz", "harmonic",
                "final_control_conditions_hz", "aliases_hz",
            )
        } for component in registry["components"]],
        "boundary": {
            "input_contract": "eeg.analysis.scientific_inputs.prepare_scientific_inputs return value",
            "analysis_owner": "eeg.analysis.scientific_service._write_ordinary_analysis",
            "report_owner": "eeg.reports.generate_ordinary_report",
            "bypassed": [
                "real acquisition", "Main attempt allocation", "VR", "BrainFlow",
                "physical SD collection and parsing", "raw EEG epoch extraction",
                "hardware and technical validation",
            ],
        },
        "design": {
            "run_count": 24,
            "reversal_pair_count": 12,
            "epochs_per_run": 96,
            "epochs_per_condition_per_run": 24,
            "conditions_hz": list(CONDITIONS),
            "streams": list(STREAMS),
            "allocation_id": allocation["allocation_id"],
            "allocation_digest": allocation["allocation_digest"],
            "sequence_source": (
                "frozen allocation loaded by eeg.sequence_allocation.load_allocation/lookup_run_entry"
            ),
            "sequence_execution_authority": False,
            "run_sequence_digests": [run["sequence_digest"] for run in runs],
        },
        "model": {
            "equations": {
                "component_observation": (
                    "Power_dB = component_baseline + stream_offset + active_condition_effect "
                    "+ run_intercept + run_condition_deviation + run_stream_condition_deviation "
                    "+ time_slope * centered_minutes + epoch_shared_residual + stream_residual"
                ),
                "broad_spectrum": (
                    "PSD_dB = 1/f_baseline + stream_offset + channel_offset + run_offset "
                    "+ declared condition peaks + smooth deterministic residual"
                ),
                "mains_context": (
                    "f_locked = 50 Hz + run_offset + condition_offset + deterministic residual; "
                    "ACQUIRING/WEAK measured frequency is null"
                ),
            },
            "units": {
                "component_observation": "dB",
                "broad_spectrum": "dB uV^2/Hz",
                "component_channel_power": "uV^2",
                "mains_frequency": "Hz",
                "time_covariate": "centered minutes",
            },
            "component_baseline": {
                "equation": "-14 + 0.35*condition_index - 1.15*(harmonic-1)",
                "condition_index_order_hz": list(CONDITIONS),
                "values_db_by_component": component_baselines,
            },
            "stream_offset_db": {"sd": 0.0, "wireless": -0.65},
            "active_condition_effects_db": scenario["active_condition_effects_db"],
            "time_slope_db_per_minute": 0.025,
            "channel_offsets_db": np.linspace(-1.2, 1.2, 16).round(6).tolist(),
            "broad_spectrum_parameters": {
                "baseline_intercept_db": -25.0,
                "log10_one_plus_frequency_slope_db": -9.0,
                "stream_offset_db": {"sd": 0.0, "wireless": -1.4},
                "channel_offset_range_db": [-1.0, 1.0],
                "peak_amplitude_db_by_harmonic": scenario[
                    "spectral_peak_amplitude_db_by_harmonic"
                ],
                "peak_gaussian_standard_deviation_hz": 0.55,
                "frequency_grid_hz": {"start": 0.0, "stop": 125.0, "step": 0.25},
            },
            "mains_parameters": {
                "nominal_reference_hz": 50.0,
                "condition_offset_hz": {
                    "72": -0.006, "80": -0.002, "90": 0.003, "120": 0.007
                },
                "acquiring_rule": "(run_position + epoch_position) modulo 17 equals 0",
                "weak_rule": "otherwise, (run_position + epoch_position) modulo 29 equals 0",
                "measured_frequency_for_unlocked_states": None,
            },
            "variance_parameters": {
                "run_intercept_sd_db": 0.90,
                "run_condition_sd_db": 0.32,
                "run_stream_condition_sd_db": 0.22,
                "epoch_shared_residual_sd_db": 0.75,
                "stream_residual_sd_db": 0.45,
                "broad_spectrum_run_sd_db": 0.55,
                "broad_spectrum_residual_sd_db": 0.22,
                "mains_run_sd_hz": 0.018,
                "mains_residual_sd_hz": 0.012,
            },
            "balanced_null_nuisance": scenario["balanced_null_nuisance"],
            "force_lmm_sensitivity_not_evaluable": bool(
                scenario.get("force_lmm_sensitivity_not_evaluable", False)
            ),
            "residual_generator": "numpy.random.Generator(PCG64) with one explicit integer seed",
            "covariance": {
                "paired_stream_epoch_residual": "shared epoch residual plus independent stream residual",
                "other_residuals": "independent before deterministic spectral smoothing",
            },
            "missing_data": {
                "scientific_inputs": "none",
                "mains_tracker": (
                    "deterministic ACQUIRING and WEAK rows have null measured frequency"
                ),
            },
            "injected_edge_cases": scenario["injected_edge_cases"],
        },
        "coverage": _coverage(profile=profile),
        "software": {
            "generator_module": "eeg.testing.synthetic_report_fixture",
            "git_commit": _git_commit(),
            "numpy_version": np.__version__,
        },
    }


def _coverage(*, profile: str = FIXTURE_PROFILE) -> dict:
    return {
        "schema_version": "experiment1_synthetic_report_fixture_coverage.v1",
        "profile": profile,
        "report_sections": {
            "study authority and exploratory scope": "exercised",
            "Run values, missingness, QC, and synchronization": "exercised",
            "H1-H3 coordinates and controls": "exercised",
            "processing agreement and sensitivities": "exercised_with_fixture_metadata",
            "assumption diagnostics": "exercised",
            "Wilcoxon and Hodges-Lehmann": "exercised",
            "Friedman tests": "exercised",
            "2x4 repeated-measures ANOVA": "exercised",
            "Run-level primary tests and separate H1/H2/H3 Holm families": "exercised",
            "MNE cluster-permutation maps": "exercised",
            "pointwise FDR maps": "exercised",
            "leave-one-Run-out influence": "exercised",
            "reproducibility and source trace": "exercised",
            "hardware / spectral visualization evidence": "partially_exercised",
            "measured mains-frequency context": "exercised",
        },
        "figures": {
            "primary saved estimate": "exercised",
            "target/control linear charts": "exercised",
            "epoch-frequency heatmaps": "exercised",
            "retained-epoch mains frequency": "exercised",
            "raw Welch, topography, distribution, phase, and Morlet suite": (
                "deferred_to_full_raw_synthetic_campaign"
            ),
        },
        "statistical_paths": {
            "Run-level t primary": "executed", "LMM sensitivity": "executed", "ANOVA": "executed", "Wilcoxon/HL robustness": "executed",
            "Friedman": "executed", "Holm": "executed", "influence": "executed",
            "cluster permutation": "executed", "pointwise FDR": "executed",
        },
        "not_validated": [
            "physical EEG acquisition",
            "BrainFlow streaming",
            "Quest / VR",
            "SD-card recording",
            "OpenBCI raw SD parsing",
            "packet continuity",
            "Phase 4B physical synchronization",
            "real sample timing",
            "real epoch extraction from raw EEG",
            "hardware technical validation",
        ],
    }


def _component_baseline(component: dict) -> float:
    condition_index = CONDITIONS.index(int(component["active_condition_hz"]))
    return -14.0 + 0.35 * condition_index - 1.15 * (int(component["harmonic"]) - 1)


def _centered_minutes() -> np.ndarray:
    starts = np.arange(96, dtype="<f8") * 12.0
    centers = starts + 5.0
    return (centers - np.mean(centers)) / 60.0


def _build_component_inputs(
    rng: np.random.Generator,
    registry: dict,
    sequences: list[list[int]],
    active_effects_db: dict[str, dict[str, float]],
    *,
    balanced_null_nuisance: bool = False,
) -> dict:
    centered = _centered_minutes()
    observations: dict[str, list[dict]] = {}
    cells: dict[str, np.ndarray] = {}
    channel_linear: dict[str, np.ndarray] = {}
    differences: dict[str, np.ndarray | None] = {}
    channel_offsets = np.linspace(-1.2, 1.2, 16, dtype="<f8")
    stream_offsets = np.asarray([0.0, -0.65], dtype="<f8")

    for component in registry["components"]:
        component_id = component["component_id"]
        active = int(component["active_condition_hz"])
        baseline = _component_baseline(component)
        run_effect = rng.normal(0.0, 0.90, 24)
        run_condition = rng.normal(0.0, 0.32, (24, 4))
        run_stream_condition = rng.normal(0.0, 0.22, (24, 2, 4))
        epoch_shared = rng.normal(0.0, 0.75, (24, 96))
        stream_residual = rng.normal(0.0, 0.45, (24, 96, 2))
        if balanced_null_nuisance:
            # Center each condition nuisance contribution across the complete
            # 24-Run set. Run-level condition and stream-by-condition
            # deviations remain nonzero, so ANOVA error terms and within-cell
            # variability remain genuine while grand condition means balance.
            run_condition -= np.mean(run_condition, axis=0, keepdims=True)
            run_stream_condition -= np.mean(
                run_stream_condition, axis=0, keepdims=True
            )
            sequence_array = np.asarray(sequences)
            for condition in CONDITIONS:
                selected = sequence_array == condition
                epoch_shared[selected] -= np.mean(epoch_shared[selected])
                for stream_index in range(2):
                    stream_values = stream_residual[..., stream_index]
                    stream_values[selected] -= np.mean(stream_values[selected])
        component_rows = []
        component_cells = np.empty((24, 2, 4), dtype="<f8")
        for run_index, sequence in enumerate(sequences):
            run_id = f"run_{run_index + 1:03d}"
            by_cell = {(stream_index, condition): [] for stream_index in range(2) for condition in CONDITIONS}
            for sequence_index, condition in enumerate(sequence):
                condition_index = CONDITIONS.index(condition)
                for stream_index, stream in enumerate(STREAMS):
                    active_effect = (
                        active_effects_db[component_id][stream]
                        if condition == active
                        else 0.0
                    )
                    value = (
                        baseline
                        + stream_offsets[stream_index]
                        + active_effect
                        + run_effect[run_index]
                        + run_condition[run_index, condition_index]
                        + run_stream_condition[run_index, stream_index, condition_index]
                        + 0.025 * centered[sequence_index]
                        + epoch_shared[run_index, sequence_index]
                        + stream_residual[run_index, sequence_index, stream_index]
                    )
                    value = float(value)
                    by_cell[(stream_index, condition)].append(value)
                    component_rows.append({
                        "schema_version": "experiment1_lmm_observation.v1",
                        "run_id": run_id,
                        "run_epoch_id": f"{run_id}:epoch:{sequence_index:02d}",
                        "allocation_slot_ref": f"experiment1.v1-run-{run_index + 1:02d}",
                        "sequence_index_design_metadata": sequence_index,
                        "stream": stream,
                        "condition_hz": condition,
                        "Power_dB": value,
                        "TimeWithinRun_centered_min": float(centered[sequence_index]),
                    })
            for stream_index in range(2):
                for condition_index, condition in enumerate(CONDITIONS):
                    component_cells[run_index, stream_index, condition_index] = np.mean(
                        by_cell[(stream_index, condition)]
                    )
        observations[component_id] = component_rows
        cells[component_id] = component_cells
        channel_db = component_cells[..., None] + channel_offsets
        channel_linear[component_id] = np.power(10.0, channel_db / 10.0)
        controls = [CONDITIONS.index(value) for value in component["final_control_conditions_hz"]]
        active_index = CONDITIONS.index(active)
        differences[component_id] = (
            component_cells[:, :, active_index]
            - np.mean(component_cells[:, :, controls], axis=2)
            if controls
            else None
        )
    return {
        "observations": observations,
        "run_component_cells_db": cells,
        "run_component_channels_linear": channel_linear,
        "run_differences_db": differences,
    }


def _spectral_inputs(
    rng: np.random.Generator,
    registry: dict,
    sequences: list[list[int]],
    peak_amplitude_db_by_harmonic: dict[str, float],
) -> dict:
    frequencies = FREQUENCY_HZ
    baseline = -25.0 - 9.0 * np.log10(1.0 + frequencies)
    channel_offsets = np.linspace(-1.0, 1.0, 16, dtype="<f8")
    stream_offsets = np.asarray([0.0, -1.4], dtype="<f8")
    values = np.empty((24, 2, 4, 16, len(frequencies)), dtype="<f8")
    run_offsets = rng.normal(0.0, 0.55, 24)
    residual = rng.normal(0.0, 0.22, values.shape)
    residual[..., 1:-1] = (
        residual[..., :-2] + 2.0 * residual[..., 1:-1] + residual[..., 2:]
    ) / 4.0
    for run_index in range(24):
        for stream_index, stream in enumerate(STREAMS):
            for condition_index, condition in enumerate(CONDITIONS):
                spectrum = (
                    baseline[None, :]
                    + channel_offsets[:, None]
                    + stream_offsets[stream_index]
                    + run_offsets[run_index]
                    + residual[run_index, stream_index, condition_index]
                )
                for component in registry["components"]:
                    if int(component["active_condition_hz"]) != condition:
                        continue
                    center = float(component["aliases_hz"][stream])
                    harmonic = int(component["harmonic"])
                    amplitude = peak_amplitude_db_by_harmonic[str(harmonic)]
                    peak = amplitude * np.exp(-0.5 * ((frequencies - center) / 0.55) ** 2)
                    spectrum += peak[None, :] * (1.0 + channel_offsets[:, None] * 0.08)
                values[run_index, stream_index, condition_index] = spectrum

    heatmap_frequency = np.arange(66, dtype="<f8")
    heatmap = np.empty((2, 96, 66), dtype="<f8")
    availability = np.ones((2, 96, 66), dtype="u1")
    availability[1, :, 63:] = 0
    for stream_index in range(2):
        for sequence_index in range(96):
            linear_rows = []
            for run_index, sequence in enumerate(sequences):
                condition_index = CONDITIONS.index(sequence[sequence_index])
                linear_rows.append(
                    np.power(10.0, values[run_index, stream_index, condition_index] / 10.0)
                )
            mean_linear = np.mean(np.stack(linear_rows), axis=(0, 1))
            for frequency_index, center in enumerate(heatmap_frequency):
                selected = (frequencies >= max(0.0, center - 0.5)) & (frequencies < center + 0.5)
                heatmap[stream_index, sequence_index, frequency_index] = 10.0 * np.log10(
                    np.mean(mean_linear[selected])
                )
    heatmap[availability == 0] = np.nan
    return {
        "run_psd_db": values,
        "run_psd_linear_uv2_per_hz": np.power(10.0, values / 10.0),
        # Run-mean spectra per data form (raw is the primary input).
        "run_psd_linear_by_pipeline_uv2_per_hz": {
            "raw": np.power(10.0, values / 10.0),
            "highpass_notch": np.power(10.0, (values - 0.15) / 10.0),
            "highpass_notch_lowpass40": np.power(10.0, (values - 0.25) / 10.0),
        },
        "frequency_hz": frequencies.copy(),
        "epoch_frequency_heatmap_frequency_hz": heatmap_frequency,
        "epoch_frequency_heatmap_db": heatmap,
        "epoch_frequency_heatmap_availability": availability,
        "epoch_frequency_heatmap_run_count": availability.astype("<i2") * 24,
    }


def build_synthetic_scientific_inputs(
    *, profile: str = FIXTURE_PROFILE, seed: int = DEFAULT_SEED
) -> tuple[dict, dict]:
    """Build the deterministic analysis-ready input and its generator truth."""

    parameters = synthetic_fixture_manifest(profile=profile, seed=seed)
    _, allocation_runs = _allocation()
    sequences = [list(run["flat_sequence"]) for run in allocation_runs]
    registry = build_component_registry()
    rng = np.random.default_rng(int(seed))
    active_effects_db = parameters["model"]["active_condition_effects_db"]
    spectral_peaks = parameters["model"]["broad_spectrum_parameters"][
        "peak_amplitude_db_by_harmonic"
    ]
    component = _build_component_inputs(
        rng,
        registry,
        sequences,
        active_effects_db,
        balanced_null_nuisance=bool(parameters["model"]["balanced_null_nuisance"]),
    )
    spectral = _spectral_inputs(rng, registry, sequences, spectral_peaks)
    ordered_authority = []
    timing_evidence = []
    for run_index, allocation in enumerate(allocation_runs, 1):
        run_id = f"run_{run_index:03d}"
        ordered_authority.append({
            "allocation_slot_ref": allocation["run_slot_id"],
            "run_id": run_id,
            "run_feature_id": f"synthetic_fixture_feature_{run_index:03d}",
            "run_feature_schema": "experiment1_continuous_run_features_manifest.v2",
            "component_registry_digest": registry["registry_digest"],
            "attempt_id": "synthetic_fixture_attempt_01",
            "feature_config_id": FEATURE_CONFIG_ID,
            "source_extraction_id": f"synthetic_fixture_bypassed_extraction_{run_index:03d}",
            "feature_manifest_ref": (
                f"experiment1/pipeline_test/{CAMPAIGN_CONTEXT}/{run_id}/"
                f"synthetic_fixture_attempt_01/derived/run_features/{FEATURE_CONFIG_ID}/"
                "run_features_manifest.json"
            ),
        })
        timing_evidence.append({
            "run_id": run_id,
            "clock_domains": ["synthetic_fixture_mathematical_clock.v1"],
            "included_epoch_identities": [f"{run_id}:epoch:{index:02d}" for index in range(96)],
            "centered_minutes": _centered_minutes().tolist(),
            "source_type": SOURCE_TYPE,
        })
    inputs = {
        "ordered_authority": ordered_authority,
        "component_registry": registry,
        **component,
        **spectral,
        "timing_evidence": timing_evidence,
    }
    primary_cells = inputs["run_component_cells_db"]
    pipeline_cells = {
        "raw": {
            component_id: values.copy() for component_id, values in primary_cells.items()
        }
    }
    # the two supporting forms (the no-notch and BrainFlow variants
    # were deleted).
    pipeline_adjustments = {
        "highpass_notch": -0.06,
        "highpass_notch_lowpass40": -0.12,
    }
    run_axis = np.arange(24, dtype="<f8")[:, None, None]
    stream_axis = np.arange(2, dtype="<f8")[None, :, None]
    condition_axis = np.arange(4, dtype="<f8")[None, None, :]
    for pipeline, offset in pipeline_adjustments.items():
        pipeline_cells[pipeline] = {}
        for component_index, (component_id, values) in enumerate(sorted(primary_cells.items())):
            # Deterministic synthetic reporting support only.  The adjustment
            # is applied to copies and never enters the primary input arrays.
            adjustment = (
                offset
                + 0.004 * np.sin((run_axis + 1.0) * (component_index + 1.0))
                + 0.003 * stream_axis
                + 0.002 * condition_axis
            )
            pipeline_cells[pipeline][component_id] = values + adjustment
    inputs["run_component_cells_by_pipeline_db"] = pipeline_cells
    # D-149: the per-channel Run cells of each supporting form (the same channel pattern as the
    # primary per-channel cells), so both confirmatory regions exist in every data form.
    channel_offsets = np.linspace(-1.2, 1.2, 16, dtype="<f8")
    inputs["run_component_channels_linear_by_pipeline"] = {
        pipeline: {
            component_id: np.power(10.0, (values[..., None] + channel_offsets) / 10.0)
            for component_id, values in cells.items()
        }
        for pipeline, cells in pipeline_cells.items()
    }
    inputs["acquisition_qc_evidence"] = [{
        "run_id": f"run_{run_index:03d}",
        "feature_issue_codes": [],
        "wireless_packet_integrity": "not_available_at_fast_mathematical_fixture_boundary",
        "sd_row_integrity": "not_available_at_fast_mathematical_fixture_boundary",
        "rail_saturation_state": "not_hardware_validated_synthetic_fixture",
        "refresh_adherence_status": "not_available_at_fast_mathematical_fixture_boundary",
        "screenshot_evidence_completeness": "not_available_at_fast_mathematical_fixture_boundary",
        "semantic_marker_completeness": "not_available_at_fast_mathematical_fixture_boundary",
        "synchronization_anchor_count": "not_available_at_fast_mathematical_fixture_boundary",
        "synchronization_anchor_temporal_span_seconds": "not_available_at_fast_mathematical_fixture_boundary",
        "effective_sd_sps": "not_measured_synthetic_fixture",
        "clock_drift_ppm": "not_measured_synthetic_fixture",
        "synchronization_residual_rms_seconds": "not_measured_synthetic_fixture",
        "synchronization_residual_median_absolute_seconds": "not_measured_synthetic_fixture",
        "synchronization_residual_p95_absolute_seconds": "not_measured_synthetic_fixture",
        "synchronization_residual_maximum_absolute_seconds": "not_measured_synthetic_fixture",
    } for run_index in range(1, 25)]
    _validate_inputs(inputs, allocation_runs)
    if parameters["model"].get("force_lmm_sensitivity_not_evaluable"):
        inputs["force_lmm_sensitivity_not_evaluable"] = True
    known_truth = {
        "schema_version": "experiment1_synthetic_report_fixture_known_truth.v1",
        "fixture_version": FIXTURE_VERSION,
        "scientific_fixture_config_id": SCIENTIFIC_FIXTURE_CONFIG_ID,
        "fixture_profile": profile,
        "seed": int(seed),
        **_FIXTURE_SAFETY,
        "declared_active_condition_effects_db": active_effects_db,
        "declared_variance_parameters": parameters["model"]["variance_parameters"],
        "declared_model_parameters": parameters["model"],
        "generated_dataset_dimensions": {
            "run_count": parameters["design"]["run_count"],
            "reversal_pair_count": parameters["design"]["reversal_pair_count"],
            "epoch_count": (
                parameters["design"]["run_count"]
                * parameters["design"]["epochs_per_run"]
            ),
            "epochs_per_run": parameters["design"]["epochs_per_run"],
            "epochs_per_condition_per_run": parameters["design"][
                "epochs_per_condition_per_run"
            ],
            "conditions_hz": parameters["design"]["conditions_hz"],
        },
        "declared_null_effects": [
            f"{component_id}.{stream}"
            for component_id, paths in active_effects_db.items()
            for stream, value in paths.items()
            if value == 0.0
        ],
        "report_statistics": "not_stored_as_generator_truth",
    }
    return inputs, known_truth


def _validate_inputs(inputs: dict, allocation_runs: list[dict]) -> None:
    if len(allocation_runs) != 24 or len(inputs["ordered_authority"]) != 24:
        raise ValueError("Synthetic fixture must contain exactly 24 Runs")
    seen_epochs = set()
    for run_index, allocation in enumerate(allocation_runs, 1):
        sequence = list(allocation["flat_sequence"])
        if len(sequence) != 96 or any(sequence.count(condition) != 24 for condition in CONDITIONS):
            raise ValueError("Synthetic fixture Run sequence is not balanced")
        if run_index % 2 == 0 and sequence != list(reversed(allocation_runs[run_index - 2]["flat_sequence"])):
            raise ValueError("Synthetic fixture reversal pair is invalid")
        for sequence_index in range(96):
            identity = (f"run_{run_index:03d}", sequence_index)
            if identity in seen_epochs:
                raise ValueError("Synthetic fixture epoch identity is duplicated")
            seen_epochs.add(identity)
    if len(seen_epochs) != 2304:
        raise ValueError("Synthetic fixture epoch count is invalid")
    for component_id, rows in inputs["observations"].items():
        if len(rows) != 24 * 96 * 2:
            raise ValueError(f"Synthetic observations are incomplete for {component_id}")
        if not all(math.isfinite(float(row["Power_dB"])) for row in rows):
            raise ValueError(f"Synthetic observations are nonfinite for {component_id}")
    for key in ("run_psd_db", "run_psd_linear_uv2_per_hz"):
        if not np.isfinite(inputs[key]).all():
            raise ValueError(f"Synthetic scientific array {key} is nonfinite")


def _json_write(path: Path, value: object) -> None:
    native = filesystem_path(path.absolute())
    native.parent.mkdir(parents=True, exist_ok=True)
    native.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _jsonl_write(path: Path, rows: list[dict]) -> None:
    native = filesystem_path(path.absolute())
    native.parent.mkdir(parents=True, exist_ok=True)
    native.write_text(
        "".join(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n" for row in rows),
        encoding="utf-8",
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with filesystem_path(path.absolute()).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _persist_analysis_input(root: Path, inputs: dict, allocation_runs: list[dict]) -> dict:
    input_root = root / "analysis_input"
    artifacts = []

    def record(path: Path) -> None:
        native = filesystem_path(path.absolute())
        artifacts.append({
            "relative_path": path.relative_to(root).as_posix(),
            "sha256": _sha256(path),
            "byte_size": native.stat().st_size,
        })

    sequences_path = input_root / "run_sequences.json"
    _json_write(sequences_path, [{
        "run_number": run["run_number"],
        "run_slot_id": run["run_slot_id"],
        "reversal_pair_id": run["reversal_pair_id"],
        "reversal_role": run["reversal_role"],
        "reversal_source_run_slot_id": run["reversal_source_run_slot_id"],
        "condition_sequence": run["flat_sequence"],
        "sequence_digest": run["sequence_digest"],
    } for run in allocation_runs])
    record(sequences_path)
    global_arrays = (
        "frequency_hz", "run_psd_db", "run_psd_linear_uv2_per_hz",
        "epoch_frequency_heatmap_frequency_hz",
        "epoch_frequency_heatmap_db", "epoch_frequency_heatmap_availability",
        "epoch_frequency_heatmap_run_count",
    )
    for key in global_arrays:
        path = input_root / "arrays" / f"{key}.npy"
        native = filesystem_path(path.absolute())
        native.parent.mkdir(parents=True, exist_ok=True)
        np.save(native, np.ascontiguousarray(inputs[key]), allow_pickle=False)
        record(path)
    for component_id in sorted(inputs["observations"]):
        observations_path = input_root / "observations" / f"{component_id}.jsonl"
        _jsonl_write(observations_path, inputs["observations"][component_id])
        record(observations_path)
        for label, values in (
            ("run_cells_db", inputs["run_component_cells_db"][component_id]),
            ("run_component_channels_linear", inputs["run_component_channels_linear"][component_id]),
            ("run_differences_db", inputs["run_differences_db"][component_id]),
        ):
            if values is None:
                continue
            path = input_root / "components" / component_id / f"{label}.npy"
            native = filesystem_path(path.absolute())
            native.parent.mkdir(parents=True, exist_ok=True)
            np.save(native, np.ascontiguousarray(values), allow_pickle=False)
            record(path)
    digest = hashlib.sha256()
    for item in sorted(artifacts, key=lambda row: row["relative_path"]):
        digest.update(item["relative_path"].encode("utf-8"))
        digest.update(item["sha256"].encode("ascii"))
    manifest = {
        "schema_version": "experiment1_synthetic_analysis_input_manifest.v1",
        "fixture_version": FIXTURE_VERSION,
        **_FIXTURE_SAFETY,
        "canonical_boundary": "prepared_scientific_inputs",
        "run_count": 24,
        "epoch_count": 2304,
        "component_count": len(inputs["observations"]),
        "artifact_count": len(artifacts),
        "artifacts": sorted(artifacts, key=lambda row: row["relative_path"]),
        "scientific_numeric_content_digest": "sha256:" + digest.hexdigest(),
    }
    manifest_path = input_root / "analysis_input_manifest.json"
    _json_write(manifest_path, manifest)
    return manifest


def _accepted_inputs(allocation_runs: list[dict]) -> list[dict]:
    return [{
        "formal_run_number": index,
        "formal_slot": f"synthetic_fixture_run_{index:03d}",
        "run_id": f"run_{index:03d}",
        "attempt_id": "synthetic_fixture_attempt_01",
        "purpose": PURPOSE,
        "campaign_context": CAMPAIGN_CONTEXT,
        "reversal_pair_id": run["reversal_pair_id"],
        "reversal_role": run["reversal_role"],
        "condition_sequence": run["flat_sequence"],
        **_FIXTURE_SAFETY,
    } for index, run in enumerate(allocation_runs, 1)]


def _write_report_authority_inputs(
    data_root: Path, inputs: dict, allocation_runs: list[dict], rng: np.random.Generator
) -> dict:
    accepted = _accepted_inputs(allocation_runs)
    dataset_root = data_root / "derived" / "experiment1" / "datasets" / DATASET_ID
    dataset = {
        "schema_version": "experiment1_experiment_dataset_manifest.v1",
        "dataset_id": DATASET_ID,
        "purpose": PURPOSE,
        "campaign_context": CAMPAIGN_CONTEXT,
        "accepted_inputs": accepted,
        "completeness_status": "complete_24_run_set",
        "run_count": 24,
        "reversal_pair_count": 12,
        **_FIXTURE_SAFETY,
        "descriptive_acquisition_context": {
            "mains_frequency": {
                "artifact": "mains_frequency_context.v1.json",
                "schema_version": "mains_frequency_dataset_summary.v1",
                "scientific_role": "synthetic_descriptive_context_not_confirmatory_outcome",
                "used_by_confirmatory_model": False,
            }
        },
    }
    _json_write(dataset_root / EXPERIMENT_DATASET_FILENAME, dataset)
    mains = _mains_context(allocation_runs, rng)
    _json_write(dataset_root / "mains_frequency_context.v1.json", {**mains, "dataset_id": DATASET_ID})

    for run_index, (allocation, authority) in enumerate(
        zip(allocation_runs, inputs["ordered_authority"], strict=True), 1
    ):
        run_id = authority["run_id"]
        feature_root = (
            data_root / "experiment1" / "pipeline_test" / CAMPAIGN_CONTEXT / run_id
            / authority["attempt_id"] / "derived" / "run_features" / FEATURE_CONFIG_ID
        )
        manifest = {
            "schema_version": "experiment1_continuous_run_features_manifest.v2",
            "run_feature_id": authority["run_feature_id"],
            "run_id": run_id,
            "attempt_id": authority["attempt_id"],
            "scientific_purpose": PURPOSE,
            "feature_configuration": {"id": FEATURE_CONFIG_ID, "version": "2"},
            "source_run_extraction": {"extraction_id": authority["source_extraction_id"]},
            "allocation_slot_ref": allocation["run_slot_id"],
            "reversal_pair_id": allocation["reversal_pair_id"],
            "reversal_role": allocation["reversal_role"],
            "condition_sequence": allocation["flat_sequence"],
            "required_report_markings": ["pipeline_test_non_scientific_v1"],
            **_FIXTURE_SAFETY,
        }
        _json_write(feature_root / "run_features_manifest.json", manifest)
        _json_write(feature_root / "run_feature_policy_snapshot.v2.json", {
            "processing": {
                "fixture_boundary": "prepared_scientific_inputs",
                "raw_filter_execution": "bypassed_by_fast_fixture",
                "analysis_math": "canonical_unchanged",
            },
            **_FIXTURE_SAFETY,
        })
        _jsonl_write(feature_root / "feature_issues.v1.jsonl", [])
        timing_rows = [{
            "sequence_index": sequence_index,
            "epoch_identity": f"{run_id}:epoch:{sequence_index:02d}",
            "condition_hz": condition,
            "retained_start_host_time": float(sequence_index * 12.0),
            "retained_end_host_time": float(sequence_index * 12.0 + 10.0),
            "clock_domain_identity": "synthetic_fixture_mathematical_clock.v1",
            "source_type": SOURCE_TYPE,
        } for sequence_index, condition in enumerate(allocation["flat_sequence"])]
        _jsonl_write(feature_root / "timing_evidence.v1.jsonl", timing_rows)
        _jsonl_write(feature_root / "processing_evidence.v1.jsonl", [{
            "pipeline": pipeline,
            "execution_status": "bypassed_at_analysis_ready_fixture_boundary",
            "source_type": SOURCE_TYPE,
        } for pipeline in (
            "raw", "highpass_notch", "highpass_notch_lowpass40",
        )])
        run_cells = []
        for component_id in sorted(inputs["run_component_cells_db"]):
            values = inputs["run_component_cells_db"][component_id][run_index - 1]
            for stream_index, stream in enumerate(STREAMS):
                for condition_index, condition in enumerate(CONDITIONS):
                    run_cells.append({
                        "run_id": run_id, "component_id": component_id,
                        "stream": stream, "condition_hz": condition,
                        "power_db": float(values[stream_index, condition_index]),
                        "source_type": SOURCE_TYPE,
                    })
        _jsonl_write(feature_root / "run_cells.v1.jsonl", run_cells)
    return dataset


def _mains_context(allocation_runs: list[dict], rng: np.random.Generator) -> dict:
    run_offsets = rng.normal(0.0, 0.018, 24)
    observations = []
    states = []
    locked_values = []
    runs = []
    for run_index, allocation in enumerate(allocation_runs, 1):
        run_id = f"run_{run_index:03d}"
        locked_count = 0
        for sequence_index, condition in enumerate(allocation["flat_sequence"], 1):
            token = run_index + sequence_index
            state = "ACQUIRING" if token % 17 == 0 else "WEAK" if token % 29 == 0 else "LOCKED"
            measured = None
            if state == "LOCKED":
                measured = float(
                    50.0 + run_offsets[run_index - 1]
                    + {72: -0.006, 80: -0.002, 90: 0.003, 120: 0.007}[condition]
                    + rng.normal(0.0, 0.012)
                )
                locked_values.append(measured)
                locked_count += 1
            states.append(state)
            observations.append({
                "accepted_run_position": run_index,
                "run_id": run_id,
                "attempt_id": "synthetic_fixture_attempt_01",
                "retained_epoch_position": sequence_index,
                "plot_position": run_index - 0.5 + (sequence_index - 0.5) / 96.0,
                "refresh_hz": condition,
                "tracker_state": state,
                "locked_epoch_median_hz": measured,
                "source_type": SOURCE_TYPE,
            })
        runs.append({
            "accepted_run_position": run_index,
            "run_id": run_id,
            "attempt_id": "synthetic_fixture_attempt_01",
            "availability": "available",
            "expected_retained_epoch_count": 96,
            "retained_epoch_summary_count": 96,
            "locked_observation_count": locked_count,
            "source_type": SOURCE_TYPE,
        })
    count = len(states)
    locked = len(locked_values)
    acquiring = states.count("ACQUIRING")
    weak = states.count("WEAK")
    return {
        "schema_version": "mains_frequency_dataset_summary.v1",
        "scientific_role": "synthetic_descriptive_context_not_confirmatory_outcome",
        "accepted_run_count": 24,
        **_FIXTURE_SAFETY,
        "study_summary": {
            "tracker_observation_count": count,
            "locked_observation_count": locked,
            "lock_fraction": locked / count,
            "acquiring_observation_count": acquiring,
            "acquiring_fraction": acquiring / count,
            "weak_observation_count": weak,
            "weak_fraction": weak / count,
            "mains_median_hz": float(np.median(locked_values)),
            "mains_mean_hz": float(np.mean(locked_values)),
            "mains_min_hz": float(np.min(locked_values)),
            "mains_max_hz": float(np.max(locked_values)),
            "mains_standard_deviation_hz": float(np.std(locked_values)),
            "nominal_reference_hz": 50.0,
            "pooling_unit": "synthetic_fixture_retained_epoch_tracker_context",
        },
        "runs": runs,
        "plot_data": {
            "schema_version": "mains_frequency_retained_epoch_plot_data.v1",
            "scientific_role": "synthetic_descriptive_context_not_confirmatory_outcome",
            "x_axis": "accepted_run_position_with_retained_epochs_ordered_within_run",
            "y_axis": "locked_epoch_median_mains_frequency_hz",
            "nominal_reference_hz": 50.0,
            "display_domain_hz": [49.9, 50.1],
            "accepted_run_count": 24,
            "runs": runs,
            "observations": observations,
            "missing_value_semantics": "gap_not_zero_and_no_nominal_fallback",
            "observation_unit": "synthetic_fixture_retained_epoch_context_not_empirical_sample",
        },
        "interpretation": "synthetic descriptive context only; not empirical evidence",
    }


def _default_review_output(*, profile: str = FIXTURE_PROFILE) -> Path:
    """Return a unique persistent, non-authoritative investigator review path."""

    commit = _git_commit()
    short_head = commit[:8] if commit != "not_recorded" else "unknown"
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return (
        _repository_root()
        / LOCAL_REVIEW_DIRECTORY
        / LOCAL_REVIEW_REPORT_DIRECTORY
        / f"{short_head}_{profile}_{timestamp}"
    )


def _safe_output_root(output: str | Path) -> Path:
    candidate = Path(output)
    lexical_root = candidate.absolute()
    root = candidate.resolve(strict=False)
    repository = _repository_root().resolve(strict=False)
    local_review_path = repository / LOCAL_REVIEW_DIRECTORY
    local_review_root = local_review_path.resolve(strict=False)
    lexical_inside_repository = (
        lexical_root == repository or repository in lexical_root.parents
    )
    resolved_inside_repository = root == repository or repository in root.parents
    if lexical_inside_repository or resolved_inside_repository:
        local_review_descendant = (
            local_review_path in lexical_root.parents
            and local_review_root in root.parents
            and not local_review_path.is_symlink()
        )
        if not local_review_descendant:
            raise ValueError(
                "Repository-local synthetic fixture output is allowed only beneath "
                f"{LOCAL_REVIEW_DIRECTORY}/"
            )
    if root.exists():
        raise FileExistsError("Synthetic fixture output directory must not already exist")
    return root


def generate_fixture(
    output: str | Path,
    *,
    profile: str = FIXTURE_PROFILE,
    seed: int = DEFAULT_SEED,
    include_pdf: bool = False,
) -> dict:
    """Generate, analyze and render one isolated synthetic report fixture."""

    started = time.perf_counter()
    output_root = _safe_output_root(output)
    output_root.mkdir(parents=True, exist_ok=False)
    parameters = synthetic_fixture_manifest(profile=profile, seed=seed)
    _json_write(output_root / "synthetic_report_fixture_parameters.json", parameters)
    _json_write(output_root / "coverage.json", parameters["coverage"])
    inputs, known_truth = build_synthetic_scientific_inputs(profile=profile, seed=seed)
    _json_write(output_root / "known_truth.json", known_truth)
    _, allocation_runs = _allocation()
    input_manifest = _persist_analysis_input(output_root, inputs, allocation_runs)
    # Keep the private working root compact so ordinary analysis publications
    # remain below legacy Windows directory-length limits. Public review paths
    # and all persisted scientific identities remain unchanged.
    data_root = output_root / PRIVATE_WORKSPACE_DIRECTORY
    # A separate RNG stream prevents persistence/report metadata from changing
    # the scientific inputs while retaining deterministic mains context.
    context_rng = np.random.default_rng(int(seed) + 1_000_003)
    dataset = _write_report_authority_inputs(data_root, inputs, allocation_runs, context_rng)
    dataset["synthetic_fixture"] = {
        "fixture_version": FIXTURE_VERSION,
        "scientific_fixture_config_id": SCIENTIFIC_FIXTURE_CONFIG_ID,
        "fixture_profile": profile,
        "seed": int(seed),
        "scientific_numeric_content_identity": input_manifest[
            "scientific_numeric_content_digest"
        ],
    }
    _json_write(
        data_root
        / "derived"
        / "experiment1"
        / "datasets"
        / DATASET_ID
        / EXPERIMENT_DATASET_FILENAME,
        dataset,
    )
    analysis_started = time.perf_counter()
    analysis = _write_ordinary_analysis(
        inputs=inputs,
        dataset=dataset,
        data_root=data_root,
        analysis_config_id=ANALYSIS_CONFIG_ID,
        progress=None,
        repeats_analysis_id=None,
        include_publication_visualizations=False,
        permutation_count=256,
    )
    analysis_seconds = time.perf_counter() - analysis_started
    report_started = time.perf_counter()
    report = generate_ordinary_report(
        analysis.analysis_id,
        OrdinaryReportConfig(data_root=data_root, include_pdf=include_pdf),
    )
    report_seconds = time.perf_counter() - report_started
    report_root = Path(report.path)
    synthetic_report_started = time.perf_counter()
    from .synthetic_validation_report import generate_synthetic_validation_report

    synthetic_report = generate_synthetic_validation_report(
        output_root,
        report_root,
        Path(analysis.path),
    )
    from eeg.reports.review_package import publish_review_package

    review_package = publish_review_package(
        output_root / "review_package",
        report_root,
        synthetic_report_root=synthetic_report["path"],
    )
    synthetic_report_seconds = time.perf_counter() - synthetic_report_started
    elapsed = time.perf_counter() - started
    summary = {
        "schema_version": "experiment1_synthetic_report_fixture_generation.v1",
        "fixture_version": FIXTURE_VERSION,
        "fixture_profile": profile,
        "seed": int(seed),
        **_FIXTURE_SAFETY,
        "runs": 24,
        "epochs": 2304,
        "scientific_numeric_content_digest": input_manifest["scientific_numeric_content_digest"],
        "parameters": str(output_root / "synthetic_report_fixture_parameters.json"),
        "known_truth": str(output_root / "known_truth.json"),
        "coverage": str(output_root / "coverage.json"),
        "analysis_input_manifest": str(output_root / "analysis_input" / "analysis_input_manifest.json"),
        "analysis_manifest": str(Path(analysis.path) / "analysis_manifest.json"),
        "report_manifest": str(report_root / "report_manifest.json"),
        "report_summary": str(report_root / "report_summary.v4.json"),
        "report_html": str(report_root / "report.html"),
        "report_markdown": str(report_root / "report.md"),
        "report_tex": str(report_root / "report.tex"),
        "report_technical_summary": str(report_root / "technical_summary.md"),
        "synthetic_validation_report_manifest": synthetic_report["manifest"],
        "synthetic_validation_report_html": synthetic_report["html"],
        "synthetic_validation_report_markdown": synthetic_report["markdown"],
        "synthetic_validation_report_tex": synthetic_report["tex"],
        "synthetic_validation_technical_summary": synthetic_report["technical_summary"],
        "review_package": review_package["path"],
        "review_package_files": review_package["files"],
        "review_package_figures": review_package["figures"],
        "synthetic_validation_report_sizes_bytes": synthetic_report[
            "output_sizes_bytes"
        ],
        "synthetic_validation_preamble_contribution_bytes": synthetic_report[
            "preamble_contribution_bytes"
        ],
        "timing_seconds": {
            "analysis": analysis_seconds,
            "report": report_seconds,
            "synthetic_validation_wrapper": synthetic_report_seconds,
            "complete": elapsed,
        },
        "raw_publication_visualization_suite": "deferred_to_full_raw_synthetic_campaign",
        "fixture_map_permutation_count": 256,
        "pdf_requested": include_pdf,
        "final_synthetic_report_preamble": "implemented",
        "ordinary_analysis_reused_by_synthetic_report": True,
    }
    _json_write(output_root / "generation_summary.json", summary)
    return summary


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profile", default=FIXTURE_PROFILE, choices=SUPPORTED_FIXTURE_PROFILES
    )
    parser.add_argument("--seed", default=DEFAULT_SEED, type=int)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--include-pdf", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    output = args.output or _default_review_output(profile=args.profile)
    summary = generate_fixture(
        output, profile=args.profile, seed=args.seed, include_pdf=args.include_pdf
    )
    print("Synthetic software-validation report generated")
    print(f"Review directory: {Path(summary['parameters']).parent}")
    print(f"Profile: {summary['fixture_profile']}")
    print(f"Seed: {summary['seed']}")
    print(f"Runs: {summary['runs']}")
    print(f"Epochs: {summary['epochs']}")
    print(f"Parameters: {summary['parameters']}")
    print(f"Coverage: {summary['coverage']}")
    print(f"HTML: {summary['synthetic_validation_report_html']}")
    print(f"Markdown: {summary['synthetic_validation_report_markdown']}")
    print(f"TeX: {summary['synthetic_validation_report_tex']}")
    print(f"Technical Summary: {summary['synthetic_validation_technical_summary']}")
    print(f"Transfer package: {summary['review_package']}")
    print(f"Synthetic report manifest: {summary['synthetic_validation_report_manifest']}")
    print(f"Elapsed seconds: {summary['timing_seconds']['complete']:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
