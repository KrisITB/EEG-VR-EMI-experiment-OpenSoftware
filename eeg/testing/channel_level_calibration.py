"""Channel-level null/power generator and parallel runner (option C calibration, D-149).

Option C (pm241/pm242): each confirmatory family holds eight tests, four
refresh rates x two fixed regions (``whole_head`` = CH01-CH16, ``fp1_fp2`` =
the equal-weight linear mean of CH01 and CH02), Holm across all eight. The
calibration computes both regions from the SAME simulated data, at an equal
between-channel correlation fixed before the run (0, 0.5 and 0.9), and runs
every campaign through the production decision code
(:func:`eeg.analysis.confirmatory_families.compute_confirmatory_families`,
raw form, the contract interface).

Every choice the ruling does not settle is an explicit, required field of
:class:`ChannelGeneratorSpec` (no silent default); the choices and the recorded
grid are described in ``docs/STATISTICAL_METHOD_VALIDATION.md`` (section "D-149
calibration of the eight-test families: the nine-cell grid").

Reproducibility: every campaign draws from its own generator seeded by
:func:`stable_seed` over (spec id, label, campaign index), so the result does
not depend on how campaigns are split across worker processes. The option-1b
scale is solved once per correlation, deterministically (fixed probe seeds,
fixed bisection), before any campaign, and recorded in the result.

Noise grid (D-149, the human researcher: "Add the grid"): the assumed
BASELINE values plus the Run x Condition noise at 0.5x and 2x, at each of the
three correlations. The multiplier is on the SD of that one term
(``BASELINE.run_condition_sd_db`` = 0.32 dB): 0.5 -> 0.16 dB, 1.0 -> 0.32 dB,
2.0 -> 0.64 dB SD. No other term is scaled and no other value can be run. The
noise levels are assumed, not estimated from data.

Full run: one ``run-correlation`` command per grid cell and correlation (each
inside the host's 540 s limit), then one ``merge`` of all nine results that
writes the report numbers to a small tracked JSON under ``docs/``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

from eeg.analysis.components import build_component_registry
from eeg.analysis.regions import (
    REGION_BY_ID,
    REGION_IDS,
    region_cells_from_channels,
    split_test_id,
)
from eeg.testing.statistical_method_validation import (
    BASELINE,
    CONDITIONS,
    GeneratorParameters,
    _clopper_pearson,
    _condition_time_means,
    _frozen_sequences,
    modelled_effects_db,
    stable_seed,
)

GENERATOR_ID = "experiment1_option_c_channel_level_generator.v1"
CALIBRATION_SCHEMA = "experiment1_option_c_channel_level_calibration_grid.v1"
PARTIAL_SCHEMA = "experiment1_option_c_channel_level_calibration_partial.v1"
DECISION_CODE = "eeg.analysis.confirmatory_families.compute_confirmatory_families(cells_by_region, run_ids, form_id='raw')"
N_CHANNELS = 16
#: Fixed regions, in contract order (whole head first), from the core registry.
REGIONS: dict[str, tuple[int, ...]] = {
    region_id: tuple(int(i) for i in REGION_BY_ID[region_id]["channel_indices"]) for region_id in REGION_IDS
}
RULED_CORRELATIONS = (0.0, 0.5, 0.9)
RULED_NULL_CAMPAIGNS = 10_000
RULED_POWER_CAMPAIGNS = 2_000
AMPLITUDE_MULTIPLES = (0.5, 1.0, 10.0)
FAMILY_ALPHA = 0.05

#: The fixed noise grid: multipliers on the SD (not the variance) of the Run x
#: Condition term, BASELINE.run_condition_sd_db = 0.32 dB -> 0.16 / 0.32 / 0.64 dB.
RUN_CONDITION_SD_GRID = (0.5, 1.0, 2.0)
SCALED_TERM = "run_condition_sd_db"
NOISE_LEVEL_STATUS = "assumed, not estimated from data"
GRID_STATEMENT = (
    "Multiplier on the SD (not the variance) of the Run x Condition term only, "
    "BASELINE run_condition_sd_db = 0.32 dB: 0.5 -> 0.16 dB, 1.0 -> 0.32 dB, 2.0 -> 0.64 dB. "
    "No other term is scaled. All noise levels are assumed, not estimated from data."
)


def grid_parameters(run_condition_sd_multiplier: float) -> GeneratorParameters:
    """BASELINE with the Run x Condition SD scaled; only the fixed grid values are allowed."""

    multiplier = float(run_condition_sd_multiplier)
    if multiplier not in RUN_CONDITION_SD_GRID:
        raise ValueError(f"run_condition_sd_multiplier must be one of {RUN_CONDITION_SD_GRID}, got {multiplier!r}")
    if multiplier == 1.0:
        return BASELINE
    return replace(BASELINE, run_condition_sd_db=BASELINE.run_condition_sd_db * multiplier)


def grid_cell_id(run_condition_sd_multiplier: float, between_channel_correlation: float) -> str:
    return f"run_condition_sd_x{float(run_condition_sd_multiplier):g}|rho={float(between_channel_correlation):g}"


def _parameters_tag(parameters: GeneratorParameters) -> str:
    """Empty for BASELINE, so the multiplier-1 spec ids are unchanged from 279b5f46."""

    if parameters == BASELINE:
        return ""
    if replace(BASELINE, run_condition_sd_db=parameters.run_condition_sd_db) == parameters:
        return f"|run_condition_sd_db={parameters.run_condition_sd_db!r}"
    digest = hashlib.sha256(json.dumps(asdict(parameters), sort_keys=True).encode("utf-8")).hexdigest()[:12]
    return f"|parameters={digest}"

VARIANCE_SCALINGS = ("whole_head_matches_baseline", "whole_head_solved_to_baseline", "each_channel_baseline")
SIMULATION_LEVELS = ("cell_db", "epoch_linear")
CORRELATED_TERMS = ("all_terms", "run_terms_only")
EFFECT_REGIONS = ("all_channels", "fp_pair_only")

#: Random terms. "run" terms are drawn once per Run cell; the two epoch terms
#: are the shared-epoch and stream-residual noise.
RUN_TERMS = ("run", "run_condition", "run_stream_condition")
EPOCH_TERMS = ("shared_epoch", "stream_residual")

#: Option 1b solve: fixed probe and bisection, so the solved value is deterministic.
SOLVE_PROBE_CAMPAIGNS = 40
SOLVE_ITERATIONS = 24
SOLVE_BRACKET = (0.25, 2.0)


@dataclass(frozen=True)
class ChannelGeneratorSpec:
    """Every unsettled choice is required; nothing defaults silently.

    ``solved_scale_multiplier`` is required (and only allowed) with
    ``whole_head_solved_to_baseline``: the value :func:`solve_whole_head_scale`
    returned for this correlation, level and correlated terms.
    """

    between_channel_correlation: float
    variance_scaling: str
    simulation_level: str
    correlated_terms: str
    effect_region: str
    parameters: GeneratorParameters = field(default=BASELINE)
    solved_scale_multiplier: float | None = None

    def __post_init__(self) -> None:
        rho = float(self.between_channel_correlation)
        if not 0.0 <= rho < 1.0:
            raise ValueError("between_channel_correlation must be in [0, 1)")
        for name, allowed in (
            ("variance_scaling", VARIANCE_SCALINGS),
            ("simulation_level", SIMULATION_LEVELS),
            ("correlated_terms", CORRELATED_TERMS),
            ("effect_region", EFFECT_REGIONS),
        ):
            if getattr(self, name) not in allowed:
                raise ValueError(f"{name} must be one of {allowed}, got {getattr(self, name)!r}")
        solved = self.variance_scaling == "whole_head_solved_to_baseline"
        if solved and (self.solved_scale_multiplier is None or not self.solved_scale_multiplier > 0.0):
            raise ValueError("whole_head_solved_to_baseline needs the solved_scale_multiplier from solve_whole_head_scale")
        if not solved and self.solved_scale_multiplier is not None:
            raise ValueError("solved_scale_multiplier is only for whole_head_solved_to_baseline")
        p = self.parameters
        if p.heavy_tail_df is not None or p.residual_correlation != 0.0:
            raise ValueError("channel-level generator supports the Gaussian, rho_stream=0 BASELINE family only")
        if p.missing_run_index is not None or p.exact_run_difference_db is not None:
            raise ValueError("missing-input and exact-zero scenarios are not channel-level scenarios")
        if p.influential_run_index is not None:
            raise ValueError("influential-Run scenario is not a channel-level scenario")

    @property
    def spec_id(self) -> str:
        solved = "" if self.solved_scale_multiplier is None else f"|m={self.solved_scale_multiplier!r}"
        return (
            f"{GENERATOR_ID}|rho={self.between_channel_correlation:g}|{self.variance_scaling}{solved}"
            f"|{self.simulation_level}|{self.correlated_terms}|{self.effect_region}"
            f"{_parameters_tag(self.parameters)}"
        )

    @property
    def noise_id(self) -> str:
        """The spec without the effect placement: null campaigns share it."""

        solved = "" if self.solved_scale_multiplier is None else f"|m={self.solved_scale_multiplier!r}"
        return (
            f"{GENERATOR_ID}|rho={self.between_channel_correlation:g}|{self.variance_scaling}{solved}"
            f"|{self.simulation_level}|{self.correlated_terms}{_parameters_tag(self.parameters)}"
        )

    def term_correlation(self, term: str) -> float:
        if self.correlated_terms == "all_terms" or term in RUN_TERMS:
            return float(self.between_channel_correlation)
        return 0.0

    def term_scale(self, term: str) -> float:
        """Per-channel SD multiplier of ``term``.

        ``whole_head_matches_baseline`` (option 1): the variance of the dB
        mean over the 16 channels equals the BASELINE variance of that term,
        sd_ch^2 * (rho + (1 - rho) / 16) = sd_baseline^2.
        ``whole_head_solved_to_baseline`` (option 1b): option 1 times one
        multiplier solved numerically so the measured LINEAR whole-head
        aggregate's condition-contrast variance equals BASELINE's.
        ``each_channel_baseline`` (option 2): every channel carries the BASELINE SD.
        """

        if self.variance_scaling == "each_channel_baseline":
            return 1.0
        rho = self.term_correlation(term)
        scale = 1.0 / math.sqrt(rho + (1.0 - rho) / N_CHANNELS)
        if self.variance_scaling == "whole_head_solved_to_baseline":
            scale *= float(self.solved_scale_multiplier)
        return scale


def implied_region_variance_ratio(spec: ChannelGeneratorSpec, term: str, region_id: str) -> float:
    """Variance of the region's dB mean for ``term``, relative to BASELINE (dB-mean approximation)."""

    rho = spec.term_correlation(term)
    n = len(REGIONS[region_id])
    return spec.term_scale(term) ** 2 * (rho + (1.0 - rho) / n)


def _static_inputs() -> dict[str, Any]:
    """The data-free inputs of one calibration, cached per declared display-rate record (S3)."""

    from eeg.analysis.declared_rates import load_declared_rates

    return _static_inputs_for_digest(load_declared_rates().record_digest)


@lru_cache(maxsize=4)
def _static_inputs_for_digest(record_digest: str) -> dict[str, Any]:
    run_ids, sequences = _frozen_sequences()
    seq = np.asarray(sequences, dtype=int)  # (24, 96)
    onehot = np.stack([(seq == c) for c in CONDITIONS], axis=-1).astype(float)  # (24, 96, 4)
    if not np.all(onehot.sum(axis=1) == 24):
        raise RuntimeError("frozen sequences must hold 24 epochs per condition")
    centered = ((np.arange(96, dtype=float) * 12.0 + 5.0) - np.mean(np.arange(96, dtype=float) * 12.0 + 5.0)) / 60.0
    registry = build_component_registry()
    bound = (registry.get("declared_display_rates") or {}).get("record_digest")
    if bound != record_digest:
        raise RuntimeError(
            f"declared_rates_digest_mismatch: the component registry is bound to {bound}, not {record_digest}"
        )
    components = [
        (row["component_id"], CONDITIONS.index(int(row["active_condition_hz"])))
        for row in registry["components"]
    ]
    return {
        "declared_rates_digest": record_digest,
        # The record of the registry actually used (record_id, status, record_digest).
        "declared_display_rates": dict(registry["declared_display_rates"]),
        "run_ids": list(run_ids),
        "epoch_condition_weights": onehot / 24.0,  # (24, 96, 4): mean over a cell's epochs
        "epoch_condition_index": np.argmax(onehot, axis=-1),  # (24, 96)
        "centered_minutes": centered,
        "time_means": _condition_time_means(sequences),  # (24, 4)
        "components": components,
    }


def _correlated(rng: np.random.Generator, shape: tuple[int, ...], rho: float) -> np.ndarray:
    """Standard normal with equal correlation ``rho`` across the last (channel) axis."""

    common = rng.standard_normal(shape[:-1] + (1,))
    own = rng.standard_normal(shape)
    if rho == 0.0:
        return own
    return math.sqrt(rho) * common + math.sqrt(1.0 - rho) * own


def _effect_channels(spec: ChannelGeneratorSpec) -> np.ndarray:
    mask = np.zeros(N_CHANNELS)
    channels = REGIONS["whole_head"] if spec.effect_region == "all_channels" else REGIONS["fp1_fp2"]
    mask[list(channels)] = 1.0
    return mask


def generate_campaign_channel_power(
    spec: ChannelGeneratorSpec,
    rng: np.random.Generator,
    effects: dict[tuple[str, str], float] | None,
) -> dict[str, np.ndarray]:
    """Per-channel linear cell power, {component_id: array(24, 2, 4, 16)}.

    The dB value of an epoch (or of a cell, at ``cell_db``) on one channel is
    the BASELINE sum of terms, each term drawn per channel with the spec's
    between-channel correlation and scale; a planted effect (dB) is added on
    the active condition of the tested recording on the spec's effect
    channels. ``epoch_linear`` converts each epoch to linear power and
    averages the 24 epochs of a cell in linear power, as
    ``aggregate_run_spectra`` does; ``cell_db`` draws the cell mean in dB
    directly (epoch terms with variance sd^2/24), as the four-test
    calibration did, then converts the cell to linear power.
    """

    p = spec.parameters
    static = _static_inputs()
    C = N_CHANNELS
    effect_mask = _effect_channels(spec)
    stream_offset = np.asarray([0.0, p.wireless_offset_db])
    out: dict[str, np.ndarray] = {}
    for component_id, active in static["components"]:
        run = p.run_sd_db * spec.term_scale("run") * _correlated(rng, (24, 1, 1, C), spec.term_correlation("run"))
        run_condition = p.run_condition_sd_db * spec.term_scale("run_condition") * _correlated(
            rng, (24, 1, 4, C), spec.term_correlation("run_condition"))
        run_stream_condition = p.run_stream_condition_sd_db * spec.term_scale("run_stream_condition") * _correlated(
            rng, (24, 2, 4, C), spec.term_correlation("run_stream_condition"))
        cell_terms = p.baseline_db + stream_offset[None, :, None, None] + run + run_condition + run_stream_condition
        if effects:
            add = np.zeros((2, 4, C))
            for stream_index, stream in enumerate(("sd", "wireless")):
                add[stream_index, active, :] = effects.get((component_id, stream), 0.0) * effect_mask
            cell_terms = cell_terms + add[None]
        shared_scale = p.shared_epoch_sd_db * spec.term_scale("shared_epoch")
        residual_scale = p.stream_residual_sd_db * spec.term_scale("stream_residual")
        rho_shared = spec.term_correlation("shared_epoch")
        rho_residual = spec.term_correlation("stream_residual")
        if spec.simulation_level == "cell_db":
            shared = shared_scale / math.sqrt(24.0) * _correlated(rng, (24, 1, 4, C), rho_shared)
            residual = residual_scale / math.sqrt(24.0) * _correlated(rng, (24, 2, 4, C), rho_residual)
            cell_db = cell_terms + shared + residual + p.time_slope_db_per_minute * static["time_means"][:, None, :, None]
            out[component_id] = np.power(10.0, cell_db / 10.0)
        else:
            shared = shared_scale * _correlated(rng, (24, 96, 1, C), rho_shared)
            residual = residual_scale * _correlated(rng, (24, 96, 2, C), rho_residual)
            index = static["epoch_condition_index"]  # (24, 96)
            per_epoch_cell = np.take_along_axis(
                cell_terms, index[:, None, :, None].repeat(2, axis=1).repeat(C, axis=3), axis=2
            ).transpose(0, 2, 1, 3)  # (24, 96, 2, C)
            epoch_db = (
                per_epoch_cell + shared + residual
                + p.time_slope_db_per_minute * static["centered_minutes"][None, :, None, None]
            )
            linear = np.power(10.0, epoch_db / 10.0)
            out[component_id] = np.einsum("reo,resc->rsoc", static["epoch_condition_weights"], linear)
    return out


def regional_cells_db(channel_power: dict[str, np.ndarray]) -> dict[str, dict[str, np.ndarray]]:
    """Contract shape {region_id: {component_id: array(24, 2, 4) dB}}, via the core region helper."""

    return region_cells_from_channels(channel_power)


def simulate_campaign(
    spec: ChannelGeneratorSpec, label: str, campaign_index: int, effects: dict | None
) -> dict[str, dict[str, np.ndarray]]:
    rng = np.random.default_rng(stable_seed("option_c_channel_calibration", spec.spec_id, label, int(campaign_index)))
    return regional_cells_db(generate_campaign_channel_power(spec, rng, effects))


# --------------------------------------------------------------------------
# Option 1b: one multiplier, solved once per (correlation, level, terms).
# --------------------------------------------------------------------------

def baseline_condition_contrast_variance(parameters: GeneratorParameters = BASELINE) -> float:
    """BASELINE variance of (cell[c1] - cell[c2]) within one Run and recording, dB^2.

    The Run term cancels; this is the noise every confirmatory contrast sees.
    """

    p = parameters
    return 2.0 * (p.run_condition_sd_db**2 + p.run_stream_condition_sd_db**2
                  + (p.shared_epoch_sd_db**2 + p.stream_residual_sd_db**2) / 24.0)


def measured_whole_head_contrast_variance(spec: ChannelGeneratorSpec, probe_campaigns: int) -> float:
    """Measured variance of the LINEAR whole-head aggregate's condition contrasts (null, fixed probe seeds)."""

    pairs = [(a, b) for a in range(4) for b in range(a + 1, 4)]
    total, count = 0.0, 0
    sums = 0.0
    for index in range(probe_campaigns):
        # Common random numbers: the probe seed does not depend on the multiplier.
        rng = np.random.default_rng(stable_seed(
            "option_c_scale_solve", spec.between_channel_correlation, spec.simulation_level,
            spec.correlated_terms, index))
        power = generate_campaign_channel_power(spec, rng, None)
        for values in power.values():
            whole = 10.0 * np.log10(values.mean(axis=-1))
            for a, b in pairs:
                diff = whole[..., a] - whole[..., b]
                total += float(np.sum(diff**2))
                sums += float(np.sum(diff))
                count += diff.size
    mean = sums / count
    return total / count - mean**2


def solve_whole_head_scale(
    between_channel_correlation: float,
    simulation_level: str,
    correlated_terms: str,
    *,
    parameters: GeneratorParameters = BASELINE,
    probe_campaigns: int = SOLVE_PROBE_CAMPAIGNS,
    iterations: int = SOLVE_ITERATIONS,
) -> dict[str, Any]:
    """Option 1b multiplier: bisection on log(m) so measured == the assumed contrast variance.

    The target and every probe use ``parameters`` (a grid cell's scaled
    values), so the whole head keeps that cell's assumed noise.

    The target (:func:`baseline_condition_contrast_variance`) leaves out the
    common time-slope term (``time_slope_db_per_minute``, a fixed drift, not a
    random term); only the random Run x Condition, Run x stream x Condition,
    epoch and residual terms enter it, while the measured probes still contain
    the drift. (stats-review F10: said here and in the method document only. The
    ``rule`` string below is copied into every stored result and the tracked
    record, so it is left exactly as recorded.)
    """

    target = baseline_condition_contrast_variance(parameters)

    def measured(m: float) -> float:
        spec = ChannelGeneratorSpec(between_channel_correlation, "whole_head_solved_to_baseline",
                                    simulation_level, correlated_terms, "all_channels", parameters,
                                    solved_scale_multiplier=m)
        return measured_whole_head_contrast_variance(spec, probe_campaigns)

    low, high = math.log(SOLVE_BRACKET[0]), math.log(SOLVE_BRACKET[1])
    if not measured(math.exp(low)) < target < measured(math.exp(high)):
        raise RuntimeError("option 1b solve: target outside the bracket")
    for _ in range(iterations):
        mid = 0.5 * (low + high)
        if measured(math.exp(mid)) < target:
            low = mid
        else:
            high = mid
    multiplier = math.exp(0.5 * (low + high))
    solve = {
        "between_channel_correlation": float(between_channel_correlation),
        "simulation_level": simulation_level,
        "correlated_terms": correlated_terms,
        "solved_scale_multiplier": multiplier,
        "target_contrast_variance_db2": target,
        "achieved_contrast_variance_db2": measured(multiplier),
        "option1_contrast_variance_db2": measured_whole_head_contrast_variance(
            ChannelGeneratorSpec(between_channel_correlation, "whole_head_matches_baseline", simulation_level,
                                 correlated_terms, "all_channels", parameters), probe_campaigns),
        "probe_campaigns": probe_campaigns,
        "iterations": iterations,
        "bracket": list(SOLVE_BRACKET),
        "rule": "multiplier on the option-1 per-channel scale; bisection on log(m), fixed probe seeds "
                "stable_seed('option_c_scale_solve', rho, level, terms, i); measured = variance of the "
                "linear whole-head aggregate's within-Run condition contrasts under the null",
    }
    if parameters != BASELINE:
        # Multiplier-1 solves keep exactly the 279b5f46 fields.
        solve["target_parameters_run_condition_sd_db"] = parameters.run_condition_sd_db
    return solve


# --------------------------------------------------------------------------
# Evaluation: the production decision code through the contract interface.
# --------------------------------------------------------------------------

def evaluate_campaign(cells_by_region: dict, run_ids: list[str]) -> dict:
    """Normalised {"families": {family_id: {"status", "decisions": {(component, region): str}, "bases"}}}."""

    from eeg.analysis.confirmatory_families import compute_confirmatory_families

    result = compute_confirmatory_families(cells_by_region, run_ids, form_id="raw")
    families = {}
    for family_id, family in result["families"].items():
        tests = result["tests"][family_id]
        decisions = dict(family["decisions"])
        if family.get("analysis_role") == "exploratory":
            # D-178: an exploratory family issues no decision. The D-149 calibration simulated all
            # six families; to keep reproducing it unchanged (the six-family figure is the upper
            # bound the report quotes for the four confirmatory families) its saved descriptive
            # Holm flag is counted here as before. A four-family calibration (C) filters these out.
            below = family.get("descriptive_holm_below_alpha") or {}
            decisions = {
                test_id: ("reject_h0" if below[test_id] else "fail_to_reject_h0") if test_id in below else value
                for test_id, value in decisions.items()
            }
        families[family_id] = {
            "status": family["status"],
            "decisions": {split_test_id(test_id): value for test_id, value in decisions.items()},
            "bases": {split_test_id(test_id): tests[test_id].get("analysis_basis") for test_id in family["decisions"]},
        }
    return {"families": families}


# --------------------------------------------------------------------------
# Parallel runner. Counts are integers summed over campaigns, so the total is
# independent of how campaigns are split across workers.
# --------------------------------------------------------------------------

def _empty_counts() -> dict[str, Any]:
    return {"campaigns": 0, "any_family": 0, "family_any": {}, "test_reject": {}, "pair_basis": {},
            "not_evaluable_family": 0}


def _merge_counts(total: dict, part: dict) -> dict:
    for key in ("campaigns", "any_family", "not_evaluable_family"):
        total[key] += part[key]
    for key in ("family_any", "test_reject", "pair_basis"):
        for inner, value in part[key].items():
            total[key][inner] = total[key].get(inner, 0) + value
    return total


def _run_chunk(args: tuple) -> dict:
    spec, label, effects, indices = args
    run_ids = _static_inputs()["run_ids"]
    counts = _empty_counts()
    for index in indices:
        result = evaluate_campaign(simulate_campaign(spec, label, index, effects), run_ids)
        hit_any = False
        for family_id, family in result["families"].items():
            counts["family_any"].setdefault(family_id, 0)
            if family["status"] != "complete":
                counts["not_evaluable_family"] += 1
                continue
            hit = any(value == "reject_h0" for value in family["decisions"].values())
            counts["family_any"][family_id] += int(hit)
            hit_any = hit_any or hit
            for (component_id, region_id), value in family["decisions"].items():
                key = f"{family_id}|{component_id}|{region_id}"
                counts["test_reject"][key] = counts["test_reject"].get(key, 0) + int(value == "reject_h0")
                basis = family["bases"].get((component_id, region_id))
                counts["pair_basis"][key] = counts["pair_basis"].get(key, 0) + int(basis == "reversal_pair_means")
        counts["any_family"] += int(hit_any)
        counts["campaigns"] += 1
    return counts


def run_condition_counts(
    spec: ChannelGeneratorSpec,
    label: str,
    effects: dict | None,
    count: int,
    *,
    workers: int,
    chunk_size: int = 50,
) -> dict:
    if workers < 1 or workers > 12:
        raise ValueError("workers must be 1..12 on this host")
    chunks = [range(start, min(start + chunk_size, count)) for start in range(0, count, chunk_size)]
    jobs = [(spec, label, effects, list(chunk)) for chunk in chunks]
    total = _empty_counts()
    if workers == 1:
        for part in map(_run_chunk, jobs):
            _merge_counts(total, part)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for part in pool.map(_run_chunk, jobs):
                _merge_counts(total, part)
    for key in ("family_any", "test_reject", "pair_basis"):
        total[key] = dict(sorted(total[key].items()))
    return total


def _choices(variance_scaling: str, simulation_level: str, correlated_terms: str,
             effect_regions: tuple[str, ...]) -> dict[str, Any]:
    return {"variance_scaling": variance_scaling, "simulation_level": simulation_level,
            "correlated_terms": correlated_terms, "effect_regions": list(effect_regions)}


def run_correlation(
    between_channel_correlation: float,
    *,
    run_condition_sd_multiplier: float,
    variance_scaling: str,
    simulation_level: str,
    correlated_terms: str,
    effect_regions: tuple[str, ...],
    null_campaigns: int,
    power_campaigns: int,
    amplitude_multiples: tuple[float, ...],
    workers: int,
) -> dict[str, Any]:
    """Null and power counts at ONE correlation (one command of the full run)."""

    if not effect_regions or len(set(effect_regions)) != len(effect_regions):
        raise ValueError("effect_regions must name each placement once")
    rho = float(between_channel_correlation)
    if rho not in RULED_CORRELATIONS:
        raise ValueError(f"between_channel_correlation must be one of {RULED_CORRELATIONS}")
    parameters = grid_parameters(run_condition_sd_multiplier)
    record = dict(_static_inputs()["declared_display_rates"])
    solve = None
    multiplier = None
    if variance_scaling == "whole_head_solved_to_baseline":
        start = time.perf_counter()
        solve = solve_whole_head_scale(rho, simulation_level, correlated_terms, parameters=parameters)
        solve["wall_seconds"] = time.perf_counter() - start
        multiplier = solve["solved_scale_multiplier"]

    def spec_for(effect_region: str) -> ChannelGeneratorSpec:
        return ChannelGeneratorSpec(rho, variance_scaling, simulation_level, correlated_terms, effect_region,
                                    parameters, solved_scale_multiplier=multiplier)

    # The null does not depend on the effect placement; it is drawn under the first one named.
    null_spec = spec_for(effect_regions[0])
    start = time.perf_counter()
    null = run_condition_counts(null_spec, "null", None, null_campaigns, workers=workers)
    null_wall = time.perf_counter() - start
    power: dict[str, Any] = {}
    for effect_region in effect_regions:
        for multiple in amplitude_multiples:
            label = f"power_x{multiple:g}_{effect_region}"
            start = time.perf_counter()
            counts = run_condition_counts(spec_for(effect_region), label, modelled_effects_db(multiple),
                                          power_campaigns, workers=workers)
            power[label] = {"effect_region": effect_region, "amplitude_multiple_of_reference": multiple,
                            "counts": counts, "wall_seconds": time.perf_counter() - start}
    if _static_inputs()["declared_display_rates"] != record:
        raise RuntimeError("declared_rates_record_changed: the declared display-rate record changed during the run")
    return {
        "schema_version": PARTIAL_SCHEMA,
        # Null and power counts were computed at this record.
        "declared_display_rates": record,
        "generator_id": GENERATOR_ID,
        "decision_code": DECISION_CODE,
        "between_channel_correlation": rho,
        "choices": _choices(variance_scaling, simulation_level, correlated_terms, effect_regions),
        # The parameters actually used (279b5f46 recorded BASELINE whatever was run).
        "parameters": asdict(parameters),
        "run_condition_sd_multiplier": float(run_condition_sd_multiplier),
        "run_condition_sd_db": parameters.run_condition_sd_db,
        "grid_cell_id": grid_cell_id(run_condition_sd_multiplier, rho),
        "noise_level_status": NOISE_LEVEL_STATUS,
        "null_spec_id": null_spec.spec_id,
        "option_1b_solve": solve,
        "null": {"counts": null, "wall_seconds": null_wall},
        "power": power,
    }


def _rate(hits: int, n: int) -> dict[str, Any]:
    return {"rate": hits / n, "ci95": _clopper_pearson(hits, n), "hits": hits, "campaigns": n}


def partial_grid_cell(partial: dict[str, Any]) -> tuple[float, float]:
    """(run_condition_sd_multiplier, correlation) of one result, checked against what it says it ran.

    A 279b5f46 result (no multiplier field) is a multiplier-1 cell; it is accepted
    unchanged when its recorded parameters are BASELINE.
    """

    if partial.get("schema_version") != PARTIAL_SCHEMA:
        raise ValueError("not a channel-level calibration partial result")
    rho = float(partial["between_channel_correlation"])
    if rho not in RULED_CORRELATIONS:
        raise ValueError(f"correlation {rho} is not one of {RULED_CORRELATIONS}")
    recorded = partial.get("run_condition_sd_multiplier", 1.0)
    multiplier = float(recorded)
    parameters = grid_parameters(multiplier)  # refuses a value off the grid
    if partial["parameters"] != asdict(parameters):
        raise ValueError(f"{grid_cell_id(multiplier, rho)}: recorded parameters do not match the grid cell")
    if "run_condition_sd_db" in partial and partial["run_condition_sd_db"] != parameters.run_condition_sd_db:
        raise ValueError(f"{grid_cell_id(multiplier, rho)}: run_condition_sd_db does not match the grid cell")
    choices = partial["choices"]
    solve = partial["option_1b_solve"]
    expected = ChannelGeneratorSpec(
        rho, choices["variance_scaling"], choices["simulation_level"], choices["correlated_terms"],
        choices["effect_regions"][0], parameters,
        solved_scale_multiplier=None if solve is None else solve["solved_scale_multiplier"],
    ).spec_id
    if partial["null_spec_id"] != expected:
        raise ValueError(f"{grid_cell_id(multiplier, rho)}: null spec id does not match the grid cell")
    return multiplier, rho


RECORD_FIELDS = ("record_id", "status", "record_digest")


def _partial_record(partial: dict[str, Any]) -> dict[str, str]:
    """The declared display-rate record one result says it was computed at; refuses its absence."""

    block = partial.get("declared_display_rates")
    if not isinstance(block, dict) or not all(isinstance(block.get(k), str) and block[k] for k in RECORD_FIELDS):
        raise ValueError(
            f"declared_rates_record_missing: {partial.get('grid_cell_id', 'a result')} does not name the "
            "declared display-rate record (record_id, status, record_digest) it was computed at"
        )
    return {k: block[k] for k in RECORD_FIELDS}


def _cell_numbers(partial: dict[str, Any]) -> dict[str, Any]:
    null = partial["null"]["counts"]
    n = null["campaigns"]
    families = {}
    for family_id, hits in null["family_any"].items():
        row = _rate(hits, n)
        row["gate_ci_lower_at_or_below_nominal"] = "pass" if row["ci95"][0] <= FAMILY_ALPHA else "fail"
        families[family_id] = row
    power_rows: dict[str, Any] = {}
    for label, entry in partial["power"].items():
        counts = entry["counts"]
        power_rows[label] = {
            "effect_region": entry["effect_region"],
            "amplitude_multiple_of_reference": entry["amplitude_multiple_of_reference"],
            "families": {family_id: _rate(hits, counts["campaigns"]) for family_id, hits in counts["family_any"].items()},
            # stats-review F2: the per-test rejection rates, from the counts each stored result
            # already holds (a merge-output field only; nothing is re-run or re-sampled).
            "tests": {test_id: _rate(hits, counts["campaigns"]) for test_id, hits in counts["test_reject"].items()},
        }
    parameters = partial["parameters"]
    return {
        "declared_display_rates": _partial_record(partial),
        "run_condition_sd_multiplier": float(partial.get("run_condition_sd_multiplier", 1.0)),
        "run_condition_sd_db": parameters[SCALED_TERM],
        "between_channel_correlation": float(partial["between_channel_correlation"]),
        "parameters": parameters,
        "null_family_false_positive_rate": families,
        "null_across_family_rate": _rate(null["any_family"], n),
        "null_not_evaluable_family_count": null["not_evaluable_family"],
        "null_pair_basis_share_range": [min(null["pair_basis"].values()) / n, max(null["pair_basis"].values()) / n],
        "power": power_rows,
        # Timing is machine-dependent; the merged report numbers carry none.
        "option_1b_solve": None if partial["option_1b_solve"] is None else {
            key: value for key, value in partial["option_1b_solve"].items() if key != "wall_seconds"},
        "null_spec_id": partial["null_spec_id"],
    }


def merge_partials(partials: list[dict[str, Any]]) -> dict[str, Any]:
    """Report numbers from all nine grid results; refuses a missing, duplicate or mismatched one.

    Every result must name the declared display-rate record it was computed at, and all must name
    the same one; the merged result and each of its cells carry it.
    """

    if not partials:
        raise ValueError("no partial results")
    keyed: dict[tuple[float, float], dict[str, Any]] = {}
    for partial in partials:
        key = partial_grid_cell(partial)
        if key in keyed:
            raise ValueError(f"duplicate grid cell {grid_cell_id(*key)}")
        keyed[key] = partial
    required = [(m, rho) for m in RUN_CONDITION_SD_GRID for rho in RULED_CORRELATIONS]
    missing = [grid_cell_id(*key) for key in required if key not in keyed]
    if missing:
        raise ValueError(f"missing grid cells: {missing}")
    choices = partials[0]["choices"]
    if any(partial["choices"] != choices for partial in partials):
        raise ValueError("grid results were run with different choices")
    records = [_partial_record(partial) for partial in partials]
    record = records[0]
    if any(other != record for other in records):
        digests = sorted({other["record_digest"] for other in records})
        raise ValueError(
            f"declared_rates_record_mismatch: grid results were computed at different declared display-rate records {digests}"
        )
    labels = set(partials[0]["power"])
    if any(set(partial["power"]) != labels for partial in partials):
        raise ValueError("grid results hold different power conditions")

    cells: dict[str, Any] = {}
    least_favourable: dict[str, Any] = {}
    highest_across = None
    lowest_power: dict[str, Any] = {}
    gates_pass = True
    for key in required:
        cell_id = grid_cell_id(*key)
        cell = _cell_numbers(keyed[key])
        cells[cell_id] = cell
        where = {"grid_cell_id": cell_id, "run_condition_sd_multiplier": key[0],
                 "run_condition_sd_db": cell["run_condition_sd_db"], "between_channel_correlation": key[1]}
        for family_id, row in cell["null_family_false_positive_rate"].items():
            gates_pass = gates_pass and row["gate_ci_lower_at_or_below_nominal"] == "pass"
            if family_id not in least_favourable or row["rate"] > least_favourable[family_id]["rate"]:
                least_favourable[family_id] = {**row, **where}
        across = cell["null_across_family_rate"]
        if highest_across is None or across["rate"] > highest_across["rate"]:
            highest_across = {**across, **where}
        for entry in cell["power"].values():
            for family_id, row in entry["families"].items():
                power_key = f"{family_id}|{entry['effect_region']}|k={entry['amplitude_multiple_of_reference']:g}"
                if power_key not in lowest_power or row["rate"] < lowest_power[power_key]["rate"]:
                    lowest_power[power_key] = {
                        **row, **where, "family_id": family_id, "effect_region": entry["effect_region"],
                        "amplitude_multiple_of_reference": entry["amplitude_multiple_of_reference"]}
    worst = max(least_favourable.items(), key=lambda item: item[1]["rate"])
    return {
        "schema_version": CALIBRATION_SCHEMA,
        "decision": "D-149",
        "generator_id": GENERATOR_ID,
        "decision_code": DECISION_CODE,
        "declared_display_rates": record,
        "choices": choices,
        "noise_levels": {
            "status": NOISE_LEVEL_STATUS,
            "scaled_term": SCALED_TERM,
            "statement": GRID_STATEMENT,
            "grid": [{"run_condition_sd_multiplier": m, "run_condition_sd_db": grid_parameters(m).run_condition_sd_db}
                     for m in RUN_CONDITION_SD_GRID],
            "baseline_parameters": asdict(BASELINE),
        },
        "correlations": list(RULED_CORRELATIONS),
        "cells": cells,
        "least_favourable_family_false_positive_rate": least_favourable,
        "highest_false_positive_rate": {"family_id": worst[0], **worst[1]},
        "highest_across_family_rate": highest_across,
        "lowest_power_per_family_and_placement": dict(sorted(lowest_power.items())),
        "fwer_gate_rule": "per family and grid cell: pass when the 95% Clopper-Pearson lower bound is <= 0.05",
        "status": "pass" if gates_pass else "blocked",
        "across_family_statement": "each family keeps its own 5% rate; the across-family rate under the null is higher",
    }


def _add_choice_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--variance-scaling", required=True, choices=VARIANCE_SCALINGS)
    parser.add_argument("--simulation-level", required=True, choices=SIMULATION_LEVELS)
    parser.add_argument("--correlated-terms", required=True, choices=CORRELATED_TERMS)
    parser.add_argument("--effect-regions", required=True, nargs="+", choices=EFFECT_REGIONS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run-correlation", help="null and power at one grid cell and correlation")
    run.add_argument("--correlation", required=True, type=float, choices=RULED_CORRELATIONS)
    run.add_argument("--run-condition-sd-multiplier", required=True, type=float, choices=RUN_CONDITION_SD_GRID,
                     help="multiplier on the SD of the Run x Condition term (0.32 dB): 0.5 -> 0.16, 1 -> 0.32, 2 -> 0.64 dB")
    _add_choice_arguments(run)
    run.add_argument("--null-campaigns", type=int, default=RULED_NULL_CAMPAIGNS)
    run.add_argument("--power-campaigns", type=int, default=RULED_POWER_CAMPAIGNS)
    run.add_argument("--amplitude-multiples", nargs="+", type=float, default=list(AMPLITUDE_MULTIPLES))
    run.add_argument("--workers", type=int, default=min(12, os.cpu_count() or 1))
    run.add_argument("--output", required=True, type=Path)
    merge = sub.add_parser("merge", help="write the report numbers from all nine grid results")
    merge.add_argument("partials", nargs="+", type=Path)
    merge.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "run-correlation":
        start = time.perf_counter()
        result = run_correlation(
            args.correlation, run_condition_sd_multiplier=args.run_condition_sd_multiplier,
            variance_scaling=args.variance_scaling, simulation_level=args.simulation_level,
            correlated_terms=args.correlated_terms, effect_regions=tuple(args.effect_regions),
            null_campaigns=args.null_campaigns, power_campaigns=args.power_campaigns,
            amplitude_multiples=tuple(args.amplitude_multiples), workers=args.workers,
        )
        result["wall_seconds"] = time.perf_counter() - start
    else:
        result = merge_partials([json.loads(path.read_text(encoding="utf-8")) for path in args.partials])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    summary = {key: result.get(key) for key in ("between_channel_correlation", "wall_seconds", "option_1b_solve",
                                                "highest_false_positive_rate", "status")}
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
