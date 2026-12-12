"""post-collection noise floor for the sensitivity table.

Recorded decision (operator, option A; closes final
freeze review finding FR-03). The minimum-detectable-amplitude table
needs an observed noise floor. fixes a result-independent rule for it
that is applied AFTER collection, to the collected data, with no
pre-experiment measurement:

* For each rail and each target coordinate (the rail's alias frequency of
  each of the twelve components), the observed noise floor is the MEDIAN PSD
  over the neighbourhood 1-4 Hz from the target on either side, EXCLUDING
  +/-1 Hz around the target (so a line at the target, or its skirt, cannot
  inflate the floor), over ALL retained epochs of ALL accepted Runs (every
  condition pooled), using the SAME Welch settings as the primary analysis
  (the frozen 10-second four-segment periodic-Hann estimator on the 0.25 Hz
  grid, primary pipeline -- since the deciding ``raw`` form
  it was ``scipy_standard_clean`` when was recorded).
* The floor is divided by the modelled chain gain (the frozen ADS1299 sinc3 +
  Daisy adjacent-average transfer model already in :mod:`eeg.analysis.
  components`) to give the minimum detectable electrode-referred amplitude,
  ``A_min = sqrt(P_floor,band) / |G(f)|`` -- its own formula, where
  ``P_floor,band`` is the floor PSD integrated over the +/-0.5 Hz target band
  (median density x 1.0 Hz band width).
* Input identity (dataset, Runs, rails, epoch count, Welch settings,
  neighbourhood) and a digest are saved with the analysis output
  (``outputs/reporting_support/d44_noise_floor_sensitivity.v1.json``) so the
  renderer only reads and verifies it. Missing or invalid input yields an
  explicit "not evaluable" cell with the reason -- never a silent zero and
  never a gains-only figure.

Interpretation choices where the decision text is silent (all recorded in
the saved ``assumptions`` block and printed with the table, and isolated in
one function each so a policy change can change them without touching anything
else)

1. Pooling. Each saved Run-condition cell in ``run_psd_linear_uv2_per_hz``
   is the mean of its retained-epoch PSDs (enforced upstream) 24, or 23 on
   SD when left a not-evaluable SD epoch out. The
   floor is taken from the mean over Runs and conditions of those cells,
   each weighted by its number of retained epochs
   (``run_psd_used_epoch_count``), which IS the mean over all retained
   epochs: every retained epoch weighs the same, as says. With every
   cell at 24 this equals the plain mean of the cells.
2. Aggregation. Median over the neighbourhood bins per channel, then the
   mean of those medians over the 16 channels (the same channel-mean the
   existing band-power rule uses).
3. Neighbourhood boundaries. Bins at exactly 1.0 Hz and 4.0 Hz from the
   target are included (closed interval [1, 4] Hz); bins strictly inside 1 Hz
   are excluded.
4. Density to band power. ``P_floor,band = median PSD x 1.0 Hz`` (the
   +/-0.5 Hz target band width), so the amplitude formula keeps its units.

This module reads only the already-prepared analysis inputs; it never
touches raw acquisition data or re-runs the Welch estimator.
"""

from __future__ import annotations

import hashlib
import math
from typing import Any

import numpy as np

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.run_count import run_count_of

from .components import (
    TARGET_HALF_WIDTH_HZ,
    build_component_registry,
)
from .contracts import PROCESSING_POLICY_ID, TARGET_POLICY_ID, WELCH_POLICY_ID
from .regions import REGION_IDS, REGION_WHOLE_HEAD, REGIONS
from .scientific_policy import CONDITIONS, PRIMARY_PIPELINE, STREAMS
from .sensitivity_table import (
    component_gain_db,
    component_gain_linear,
    minimum_detectable_amplitude,
)

D54_SCHEMA = "experiment1_d44_d54_noise_floor_sensitivity.v1"
D54_POLICY_ID = "experiment1_d54_post_collection_noise_floor.v1"
D54_ARTIFACT_RELATIVE_PATH = (
    "outputs/reporting_support/d44_noise_floor_sensitivity.v1.json"
)
NEIGHBOURHOOD_INNER_HZ = 1.0
NEIGHBOURHOOD_OUTER_HZ = 4.0
TARGET_BAND_WIDTH_HZ = 2.0 * TARGET_HALF_WIDTH_HZ
EPOCHS_PER_RUN = 96
EPOCHS_PER_RUN_CONDITION_CELL = 24
_TOL_HZ = 1.0e-9
_EXPECTED_SHAPE_TAIL = (len(STREAMS), len(CONDITIONS), 16)


def neighbourhood_bin_mask(frequencies_hz: object, target_hz: float) -> np.ndarray:
    """Bins whose distance from ``target_hz`` lies in the closed interval
    [1 Hz, 4 Hz]; everything within +/-1 Hz of the target is excluded."""

    distance = np.abs(np.asarray(frequencies_hz, dtype="<f8") - float(target_hz))
    return (distance >= NEIGHBOURHOOD_INNER_HZ - _TOL_HZ) & (
        distance <= NEIGHBOURHOOD_OUTER_HZ + _TOL_HZ
    )


def _not_evaluable(reason: str, **extra: Any) -> dict:
    return {
        "median_psd_uv2_per_hz": None,
        "bin_count": extra.pop("bin_count", 0),
        "reason": reason,
        **extra,
    }


def neighbourhood_median_psd(
    frequencies_hz: object, psd_uv2_per_hz: object, target_hz: float
) -> dict:
    """The observed noise floor at one target: per-channel median of the
    pooled PSD over the 1-4 Hz neighbourhood (excluding +/-1 Hz), then the
    mean across channels. ``median_psd_uv2_per_hz`` is ``None`` and
    ``reason`` says why when the input cannot support an honest floor."""

    if psd_uv2_per_hz is None or frequencies_hz is None:
        return _not_evaluable("pooled PSD input is missing")
    try:
        frequencies = np.asarray(frequencies_hz, dtype="<f8")
        density = np.atleast_2d(np.asarray(psd_uv2_per_hz, dtype="<f8"))
    except (TypeError, ValueError):
        return _not_evaluable("pooled PSD input is not numeric")
    if frequencies.ndim != 1 or density.ndim != 2 or density.shape[1] != len(frequencies):
        return _not_evaluable("PSD shape does not match the frequency grid")
    if len(frequencies) < 2 or not np.all(np.isfinite(frequencies)) or not np.all(
        np.diff(frequencies) > 0
    ):
        return _not_evaluable("frequency grid is not a finite strictly increasing vector")
    low = float(target_hz) - NEIGHBOURHOOD_OUTER_HZ
    high = float(target_hz) + NEIGHBOURHOOD_OUTER_HZ
    if frequencies[0] > low + _TOL_HZ or frequencies[-1] < high - _TOL_HZ:
        return _not_evaluable(
            "neighbourhood incomplete: extends outside the PSD frequency range"
        )
    mask = neighbourhood_bin_mask(frequencies, target_hz)
    count = int(np.count_nonzero(mask))
    if count == 0:
        return _not_evaluable("neighbourhood contains no PSD bins")
    values = density[:, mask]
    if not np.isfinite(values).all():
        return _not_evaluable(
            "PSD values in the neighbourhood are not finite", bin_count=count
        )
    floor = float(np.mean(np.median(values, axis=1)))
    if not math.isfinite(floor) or floor <= 0.0:
        return _not_evaluable("median PSD is not positive", bin_count=count)
    return {"median_psd_uv2_per_hz": floor, "bin_count": count, "reason": None}


def pooled_retained_epoch_psd(
    run_psd_linear_uv2_per_hz: object, used_epoch_count: object | None = None
) -> np.ndarray:
    """Mean over all retained epochs of all accepted Runs, all conditions
    pooled -> ``(rail, channel, frequency)``.

    Each saved Run-condition cell is the mean of its retained epochs (24, or
    23 on SD: B), so each cell is weighted by its retained-epoch
    count (``used_epoch_count``, (Run, rail, condition)); every retained epoch
    then weighs the same. Without counts every cell holds 24 and the
    result is the plain mean of the cells."""

    psd = np.asarray(run_psd_linear_uv2_per_hz, dtype="<f8")
    if used_epoch_count is None:
        return np.mean(psd, axis=(0, 2))
    weights = np.asarray(used_epoch_count, dtype="<f8")
    weighted = np.sum(psd * weights[:, :, :, None, None], axis=(0, 2))
    return weighted / np.sum(weights, axis=(0, 2))[:, None, None]


def _assumptions() -> dict:
    return {
        "decision": "D-54",
        "decision_date": "2026-09-30",
        "decided_by": "human_researcher",
        "extends": "D-44 (S2 formula A_min = sqrt(P_floor,band) / |G(f)|)",
        "noise_floor_timing": "computed_after_collection_from_collected_data",
        "pre_experiment_measurement_used": False,
        "noise_floor_statistic": "median_psd_over_neighbourhood",
        "neighbourhood_rule": (
            "bins 1 to 4 Hz from the target on either side (closed interval), "
            "excluding +/-1 Hz around the target"
        ),
        "epoch_pool": "all retained epochs of all accepted Runs, all conditions pooled",
        "retained_epoch_count_note": (
            "retained_epoch_count is counted per rail from the retained epochs of "
            "each Run-condition cell (planned: 24 per cell, accepted Runs x 96 per "
            "rail); under D-96: B an SD cell retains 23 when D-96 left a "
            "not-evaluable SD epoch out, so the SD count is lower by those epochs"
        ),
        "notch_and_amplitude_note": (
            "D-79: the primary (deciding) form is raw, with no notch, so mains at "
            "50 Hz can sit inside the 1-4 Hz neighbourhood of the wireless targets "
            "45, 53 and 55 Hz (the median keeps the effect small); the amplitude is "
            "RMS-equivalent, sqrt(power)"
        ),
        "aggregation": (
            "mean over Runs and conditions of the saved Run-condition PSD cells, "
            "each weighted by its retained-epoch count (24, or 23 on SD under "
            "D-96: B), i.e. every retained epoch weighs the same; then per-channel "
            "median over neighbourhood bins, then mean over the 16 channels"
        ),
        "welch_settings": "identical to the primary analysis (saved primary-pipeline PSD)",
        "primary_pipeline": PRIMARY_PIPELINE,
        "target_band_half_width_hz": TARGET_HALF_WIDTH_HZ,
        "target_band_width_hz": TARGET_BAND_WIDTH_HZ,
        "floor_band_power": "P_floor,band = median PSD (uV^2/Hz) x target band width (Hz)",
        "amplitude_formula": "A_min = sqrt(P_floor,band) / |G(f)|",
        "detection_criterion_db": 3.0,
        "transfer_model": "ads1299_sinc3_decimation_and_daisy_adjacent_average",
        "transfer_model_version": (
            "ads1299_sinc3_ideal_magnitude_v1+cyton_daisy_adjacent_average_expected_v1"
        ),
        "gain_source": "eeg.analysis.components.build_component_registry transfer_prediction",
        "physical_positive_control": "not performed; future work (D-44)",
        "not_evaluable_rule": (
            "a cell with missing or invalid input, a non-positive floor, or a zero "
            "modelled gain prints 'not evaluable' with its reason; never zero, "
            "never a gains-only figure"
        ),
    }


def _sha_array(*arrays: np.ndarray) -> str:
    digest = hashlib.sha256()
    for array in arrays:
        contiguous = np.ascontiguousarray(array, dtype="<f8")
        digest.update(str(contiguous.shape).encode("ascii"))
        digest.update(contiguous.tobytes())
    return "sha256:" + digest.hexdigest()


def _digest_blocks(artifact: dict) -> dict:
    return {
        "identity_sha256": canonical_json_sha256(
            {
                "schema_version": artifact["schema_version"],
                "policy_id": artifact["policy_id"],
                "input_identity": artifact["input_identity"],
                "assumptions": artifact["assumptions"],
                "input_array_sha256": artifact["digest"].get("input_array_sha256"),
            }
        ),
        "result_sha256": canonical_json_sha256(
            {
                "status": artifact["status"],
                "reason": artifact["reason"],
                "rows": artifact["rows"],
            }
        ),
    }


def _cell(
    *, target_hz: float | None, gain_linear: float | None, gain_db: float | None,
    floor: dict,
) -> dict:
    psd = floor["median_psd_uv2_per_hz"]
    band_power = None if psd is None else float(psd) * TARGET_BAND_WIDTH_HZ
    amplitude = None
    reason = floor["reason"]
    if psd is not None:
        if gain_linear is None:
            reason = "modelled chain gain is unavailable"
        elif gain_linear == 0:
            reason = "modelled chain gain is exactly zero (sinc null) at this frequency"
        else:
            amplitude = minimum_detectable_amplitude(band_power, gain_linear)
            if amplitude is None:
                reason = "amplitude could not be evaluated from the floor and gain"
    return {
        "target_hz": target_hz,
        "modelled_gain_linear": gain_linear,
        "modelled_gain_db": gain_db,
        "observed_noise_floor_psd_uv2_per_hz": psd,
        "floor_band_power_uv2": band_power,
        "neighbourhood_bin_count": floor["bin_count"],
        "minimum_detectable_amplitude_uv": amplitude,
        "status": "evaluable" if amplitude is not None else "not_evaluable",
        "reason": None if amplitude is not None else reason,
    }


def _floor_rows(
    registry: dict,
    pooled: np.ndarray | None,
    frequencies: object,
    global_reason: str | None,
    *,
    channel_indices: tuple[int, ...] | None,
) -> tuple[list[dict], str]:
    """One row per component (both rails) and the overall status, from the pooled PSD of the
    given channels (``None`` = all sixteen, the whole head)."""

    rows = []
    evaluable = 0
    total = 0
    for component in registry["components"]:
        gains_db = component_gain_db(component)
        gains_linear = component_gain_linear(component)
        aliases = component.get("aliases_hz") or {}
        rails = {}
        for rail_index, rail in enumerate(STREAMS):
            target = aliases.get(rail)
            gain_linear = gains_linear[f"{rail}_gain_linear"]
            gain_db = gains_db[f"{rail}_gain_db"]
            if pooled is None or target is None:
                floor = _not_evaluable(
                    global_reason
                    or "component has no alias coordinate on this rail"
                )
            else:
                density = (
                    pooled[rail_index]
                    if channel_indices is None
                    else pooled[rail_index][list(channel_indices)]
                )
                floor = neighbourhood_median_psd(frequencies, density, float(target))
            cell = _cell(
                target_hz=None if target is None else float(target),
                gain_linear=gain_linear,
                gain_db=gain_db,
                floor=floor,
            )
            rails[rail] = cell
            total += 1
            evaluable += cell["status"] == "evaluable"
        rows.append(
            {
                "component_id": str(component["component_id"]),
                "active_condition_hz": int(component["active_condition_hz"]),
                "harmonic": int(component["harmonic"]),
                "physical_frequency_hz": float(component["physical_frequency_hz"]),
                "rails": rails,
                "status": (
                    "complete"
                    if all(item["status"] == "evaluable" for item in rails.values())
                    else "not_evaluable"
                ),
            }
        )
    status = (
        "complete" if evaluable == total
        else "not_evaluable" if evaluable == 0
        else "partial"
    )
    return rows, status


def _region_assumptions() -> dict:
    return {
        "decision": "D-149",
        "rule": (
            "each region's floor and minimum detectable amplitude come from that region's own "
            "channels: the same pooled retained-epoch PSD, neighbourhood, Welch settings, band "
            "width and gain as the whole head; per-channel median over the neighbourhood bins, "
            "then the equal-weight mean over the region's channels"
        ),
        "channel_indices_by_region": {
            row["region_id"]: list(row["channel_indices"]) for row in REGIONS
        },
        "whole_head_rows_unchanged": "rows_by_region.whole_head equals rows (plus region_id)",
        "aggregation_note": (
            "for the whole head this is the D-54 rule (mean of the 16 per-channel medians); "
            "for Fp1/Fp2 the same rule on CH01 and CH02"
        ),
    }


def _region_digest(artifact: dict) -> str:
    return canonical_json_sha256(
        {
            "regions": artifact["regions"],
            "status_by_region": artifact["status_by_region"],
            "region_assumptions": artifact["region_assumptions"],
            "rows_by_region": artifact["rows_by_region"],
        }
    )


def build_noise_floor_sensitivity(inputs: dict, dataset: dict | None) -> dict:
    """Build the saved artifact from already-prepared analysis inputs
    (``run_psd_linear_uv2_per_hz`` and ``frequency_hz``)."""

    dataset = dataset or {}
    registry = build_component_registry()
    authority = list(inputs.get("ordered_authority") or [])
    run_psd = inputs.get("run_psd_linear_uv2_per_hz")
    frequencies = inputs.get("frequency_hz")
    used_counts = inputs.get("run_psd_used_epoch_count")

    global_reason: str | None = None
    counts = None
    pooled = None
    input_sha: str | None = None
    run_count = 0
    if run_psd is None or frequencies is None:
        global_reason = (
            "prepared analysis input run_psd_linear_uv2_per_hz / frequency_hz is missing"
        )
    else:
        try:
            array = np.asarray(run_psd, dtype="<f8")
            grid = np.asarray(frequencies, dtype="<f8")
        except (TypeError, ValueError):
            array = grid = None
            global_reason = "prepared PSD input is not numeric"
        if array is not None:
            run_count = int(array.shape[0]) if array.ndim == 5 else 0
            planned_runs = run_count_of(inputs)
            if (
                array.ndim != 5
                or array.shape[0] != planned_runs
                or tuple(array.shape[1:4]) != _EXPECTED_SHAPE_TAIL
                or grid.ndim != 1
                or array.shape[4] != len(grid)
            ):
                global_reason = (
                    "prepared PSD input has an unexpected shape (expected "
                    f"{planned_runs} Runs x 2 rails x 4 conditions x 16 channels x frequency bins)"
                )
            else:
                if used_counts is None:
                    # Inputs without counts (the synthetic fixture): every cell is 24.
                    counts = np.full(array.shape[:3], EPOCHS_PER_RUN_CONDITION_CELL, dtype=int)
                else:
                    counts = np.asarray(used_counts)
                    if (
                        counts.shape != array.shape[:3]
                        or not np.issubdtype(counts.dtype, np.integer)
                        or np.any(counts < 1)
                        or np.any(counts > EPOCHS_PER_RUN_CONDITION_CELL)
                    ):
                        counts = None
                        global_reason = (
                            "prepared retained-epoch counts are malformed (expected "
                            f"{planned_runs} Runs x 2 rails x 4 conditions, each 1 to 24)"
                        )
                if counts is not None:
                    pooled = pooled_retained_epoch_psd(array, counts)
                    input_sha = (
                        _sha_array(array, grid)
                        if used_counts is None
                        else _sha_array(array, grid, counts)
                    )

    rows, status = _floor_rows(registry, pooled, frequencies, global_reason, channel_indices=None)
    # D-149 (option C, Change 6): the floor and the MDA of each region from that region's own
    # channels. The whole head keeps its rows, status and digests exactly as before.
    rows_by_region = {}
    status_by_region = {}
    for region in REGIONS:
        region_id = region["region_id"]
        if region_id == REGION_WHOLE_HEAD:
            region_rows, region_status = rows, status
        else:
            region_rows, region_status = _floor_rows(
                registry, pooled, frequencies, global_reason,
                channel_indices=tuple(region["channel_indices"]),
            )
        rows_by_region[region_id] = [{**row, "region_id": region_id} for row in region_rows]
        status_by_region[region_id] = region_status
    frequency_summary = (
        None
        if frequencies is None or global_reason is not None
        else {
            "bin_count": int(len(frequencies)),
            "first_hz": float(np.asarray(frequencies)[0]),
            "last_hz": float(np.asarray(frequencies)[-1]),
            "spacing_hz": float(np.asarray(frequencies)[1] - np.asarray(frequencies)[0]),
        }
    )
    artifact = {
        "schema_version": D54_SCHEMA,
        "policy_id": D54_POLICY_ID,
        "decision": "D-54",
        "extends_decision": "D-44",
        "scientific_role": "reporting_support_extension_non_inferential",
        "inference_performed": False,
        "status": status,
        "reason": global_reason,
        "input_identity": {
            "dataset_id": dataset.get("dataset_id"),
            "accepted_run_count": run_count,
            "run_ids": [str(row.get("run_id")) for row in authority],
            "run_feature_ids": [
                str(row["run_feature_id"]) for row in authority if row.get("run_feature_id")
            ],
            "rails": list(STREAMS),
            "conditions_pooled": list(CONDITIONS),
            "retained_epoch_count": (
                {rail: int(np.sum(counts[:, index])) for index, rail in enumerate(STREAMS)}
                if counts is not None
                else None
            ),
            "planned_epoch_count_per_rail": run_count * EPOCHS_PER_RUN,
            "retained_epoch_count_source": (
                "prepared_input_counts" if used_counts is not None
                else "planned_24_per_cell_input_carries_no_counts"
            ),
            "epochs_per_run_condition_cell": EPOCHS_PER_RUN_CONDITION_CELL,
            "pipeline": PRIMARY_PIPELINE,
            "processing_policy_id": PROCESSING_POLICY_ID,
            "welch_policy_id": WELCH_POLICY_ID,
            "target_policy_id": TARGET_POLICY_ID,
            "component_registry_digest": registry.get("registry_digest"),
            "frequency_grid": frequency_summary,
            "neighbourhood_hz": {
                "inner_exclusion_hz": NEIGHBOURHOOD_INNER_HZ,
                "outer_hz": NEIGHBOURHOOD_OUTER_HZ,
            },
            "units": {"psd": "uV^2/Hz", "amplitude": "uV (electrode-referred)"},
        },
        "assumptions": _assumptions(),
        "digest": {"input_array_sha256": input_sha},
        "rows": rows,
        "regions": list(REGION_IDS),
        "status_by_region": status_by_region,
        "region_assumptions": _region_assumptions(),
        "rows_by_region": rows_by_region,
    }
    artifact["digest"].update(_digest_blocks(artifact))
    artifact["digest"]["region_result_sha256"] = _region_digest(artifact)
    return artifact


def verify_noise_floor_sensitivity(artifact: object) -> tuple[bool, str | None]:
    """Check a saved artifact's own digest.  Returns ``(True, None)`` or
    ``(False, reason)``; used by the renderer, which never recomputes the
    statistic itself."""

    if not isinstance(artifact, dict) or artifact.get("schema_version") != D54_SCHEMA:
        return False, "saved D-54 noise-floor artifact is missing or has an unknown schema"
    try:
        expected = _digest_blocks(artifact)
        saved = artifact.get("digest") or {}
    except (KeyError, TypeError, ValueError):
        return False, "saved D-54 noise-floor artifact is malformed (digest cannot be checked)"
    for key, value in expected.items():
        if saved.get(key) != value:
            return False, f"saved D-54 noise-floor artifact digest mismatch ({key})"
    if "rows_by_region" in artifact or "region_result_sha256" in saved:
        try:
            region = _region_digest(artifact)
        except (KeyError, TypeError, ValueError):
            return False, "saved D-54 noise-floor artifact is malformed (region digest cannot be checked)"
        if saved.get("region_result_sha256") != region:
            return False, "saved D-54 noise-floor artifact digest mismatch (region_result_sha256)"
    return True, None


__all__ = [
    "D54_ARTIFACT_RELATIVE_PATH",
    "D54_POLICY_ID",
    "D54_SCHEMA",
    "NEIGHBOURHOOD_INNER_HZ",
    "NEIGHBOURHOOD_OUTER_HZ",
    "build_noise_floor_sensitivity",
    "neighbourhood_bin_mask",
    "neighbourhood_median_psd",
    "pooled_retained_epoch_psd",
    "verify_noise_floor_sensitivity",
]
