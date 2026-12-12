"""Frozen broad-map repeated-measures, cluster, and FDR statistics."""

from __future__ import annotations

import hashlib
from collections import deque

import mne
import numpy as np
from scipy import stats

from eeg.run_count import study_run_count, validate_run_count

from .contracts import AnalysisError
from .scientific_policy import (
    ELECTRODES,
    MAP_POLICY_ID,
    MNE_VERSION,
    PERMUTATION_COUNT,
    PERMUTATION_SEED,
    POINTWISE_POLICY_ID,
    SENSOR_EDGES,
)
from .scientific_stats import insufficient_units


def _planned_runs(run_count: int | None) -> int:
    """The planned Run count N (default: the study count, 24), validated."""

    try:
        return validate_run_count(study_run_count() if run_count is None else run_count)
    except ValueError as exc:
        raise AnalysisError("map_run_count_invalid", str(exc)) from exc


def _error_df(run_count: int) -> int:
    """Error degrees of freedom of the one-way four-condition RM ANOVA: 3 (N - 1)."""

    return 3 * (run_count - 1)


def permutation_schedule(
    *,
    count: int = PERMUTATION_COUNT,
    seed: int = PERMUTATION_SEED,
    run_count: int | None = None,
) -> np.ndarray:
    """Condition-label permutations, ``(count, N, 4)``, from the frozen seeded generator.

    One draw of shape ``(count, N, 4)``: for the study count (N = 24) this is
    byte-identical to the historical schedule; any other N is its own draw from
    the same seed, and its digest (``schedule_digest``, which binds the shape)
    is its own.
    """

    if count < 1:
        raise ValueError("Permutation count must be positive")
    runs = validate_run_count(study_run_count() if run_count is None else run_count)
    generator = np.random.Generator(np.random.PCG64(int(seed)))
    schedule = np.argsort(
        generator.random((int(count), runs, 4)), axis=2
    ).astype("u1")
    return schedule


def schedule_digest(schedule: np.ndarray) -> str:
    value = np.ascontiguousarray(schedule, dtype="u1")
    digest = hashlib.sha256()
    digest.update(value.dtype.str.encode("ascii"))
    digest.update(b"\0")
    digest.update(",".join(str(item) for item in value.shape).encode("ascii"))
    digest.update(b"\0")
    digest.update(value.tobytes(order="C"))
    return "sha256:" + digest.hexdigest()


def repeated_measures_f_map(values: np.ndarray, *, run_count: int | None = None) -> dict:
    """Pointwise one-way RM ANOVA over N Runs by four conditions, df (3, 3(N-1)).

    Below the Greenhouse-Geisser minimum (``MINIMUM_UNITS``) an explicit
    ``not_evaluable`` record is returned instead of a map.
    """

    runs = _planned_runs(run_count)
    if mne.__version__ != MNE_VERSION:
        raise AnalysisError(
            "mne_dependency_identity_mismatch",
            f"Scientific maps require MNE {MNE_VERSION}",
        )
    data = np.asarray(values, dtype=float)
    if data.ndim < 3 or data.shape[:2] != (runs, 4):
        raise AnalysisError(
            "map_input_shape_invalid",
            f"Map input must start with {runs} Run by four Condition dimensions",
        )
    if not np.isfinite(data).all():
        raise AnalysisError("map_input_nonfinite", "Map input must be finite")
    too_small = insufficient_units(
        "anova_greenhouse_geisser", runs, policy_id=MAP_POLICY_ID, n_runs=runs,
    )
    if too_small is not None:
        return too_small
    df_error = float(_error_df(runs))
    spatial_shape = data.shape[2:]
    flattened = data.reshape(runs, 4, -1)
    run_mean = np.mean(flattened, axis=1)
    # P12: centre within each Run first so the condition and error sums
    # of squares come from small comparable numbers, not a cancelling subtraction
    # of large Run terms. Same statistic, algebraically identical.
    run_centred = flattened - run_mean[:, None, :]
    centred_condition_mean = np.mean(run_centred, axis=0)
    ss_condition = float(runs) * np.sum(centred_condition_mean ** 2, axis=0)
    ss_error = np.sum(
        (run_centred - centred_condition_mean[None, :, :]) ** 2, axis=(0, 1)
    )
    if np.any(ss_error <= 0.0):
        raise AnalysisError(
            "map_error_variance_nonpositive",
            "Repeated-measures map contains a nonpositive error variance",
        )
    f_value = (ss_condition / 3.0) / (ss_error / df_error)

    # (operator, Astra R-03 option B) epsilon is the
    # textbook Greenhouse-Geisser estimator from the RESIDUAL covariance, both
    # the Run means and the condition means removed, the same estimator as the
    # scalar path (scientific_stats.greenhouse_geisser_epsilon: H S H with S the
    # sample covariance). The double-centred residual reuses the P12 within-Run
    # centring above. Before the condition means were not removed, so a
    # fixed condition offset changed epsilon (as in MNE 1.12.1's f_mway_rm).
    residual = run_centred - centred_condition_mean[None, :, :]
    epsilon = _epsilon_from_covariance(
        np.einsum("rkp,rlp->klp", residual, residual, optimize=True) / float(runs - 1)
    )
    p_uncorrected = stats.f.sf(f_value, 3.0, df_error)
    p_corrected = stats.f.sf(
        f_value, 3.0 * epsilon, df_error * epsilon
    )

    mne_result = mne.stats.f_mway_rm(
        flattened,
        factor_levels=[4],
        effects="A",
        correction=False,
        return_pvals=True,
    )
    mne_f = np.asarray(mne_result[0], dtype=float).reshape(-1)
    mne_p = np.asarray(mne_result[1], dtype=float).reshape(-1)
    if not np.allclose(f_value, mne_f, rtol=2e-11, atol=2e-12):
        raise AnalysisError(
            "mne_f_oracle_mismatch",
            "Equivalent repeated-measures F differs from MNE f_mway_rm",
        )
    if not np.allclose(p_uncorrected, mne_p, rtol=2e-11, atol=2e-12):
        raise AnalysisError(
            "mne_p_oracle_mismatch",
            "Equivalent repeated-measures p differs from MNE f_mway_rm",
        )
    # MNE 1.12.1's corrected p uses uncentred moments for epsilon, so it
    # is not an oracle for the textbook estimator. The corrected p is checked
    # instead against an independent covariance reference (orthonormal contrast
    # scores, then their sample covariance), at the same tolerance.
    reference_epsilon = _reference_greenhouse_geisser_epsilon(flattened)
    reference_p = stats.f.sf(
        f_value, 3.0 * reference_epsilon, df_error * reference_epsilon
    )
    if not (
        np.allclose(epsilon, reference_epsilon, rtol=2e-11, atol=2e-12)
        and np.allclose(p_corrected, reference_p, rtol=2e-11, atol=2e-12)
    ):
        raise AnalysisError(
            "greenhouse_geisser_reference_mismatch",
            "Greenhouse-Geisser pointwise epsilon or p differs from the "
            "independent covariance reference",
        )
    return {
        "f_value": f_value.reshape(spatial_shape),
        "p_value_uncorrected": p_uncorrected.reshape(spatial_shape),
        "greenhouse_geisser_epsilon": epsilon.reshape(spatial_shape),
        "p_value_greenhouse_geisser": p_corrected.reshape(spatial_shape),
        "degrees_of_freedom": [3, _error_df(runs)],
        "mne_function": "mne.stats.f_mway_rm",
        "mne_version": mne.__version__,
        "equivalent_oracle_verified": True,
        "greenhouse_geisser_oracle_verified": True,
        "greenhouse_geisser_estimator": (
            "residual_covariance_run_and_condition_means_removed"
        ),
        "greenhouse_geisser_reference": (
            "independent_orthonormal_contrast_sample_covariance"
        ),
    }


def _epsilon_from_covariance(covariance: np.ndarray) -> np.ndarray:
    """Box epsilon tr(V)^2 / ((k-1) tr(V V)) per point, clipped to [1/3, 1]."""
    trace = np.einsum("kkp->p", covariance)
    trace_square = np.einsum(
        "klp,lkp->p", covariance, covariance, optimize=True
    )
    denominator = 3.0 * trace_square
    epsilon = np.ones_like(trace)
    valid = denominator > 0.0
    epsilon[valid] = np.clip(
        trace[valid] ** 2 / denominator[valid], 1.0 / 3.0, 1.0
    )
    return epsilon


# Orthonormal Helmert contrasts for four conditions (4 x 3), written out.
_HELMERT_4 = np.column_stack(
    [
        np.array([1.0, -1.0, 0.0, 0.0]) / np.sqrt(2.0),
        np.array([1.0, 1.0, -2.0, 0.0]) / np.sqrt(6.0),
        np.array([1.0, 1.0, 1.0, -3.0]) / np.sqrt(12.0),
    ]
)


def _reference_greenhouse_geisser_epsilon(flattened: np.ndarray) -> np.ndarray:
    """Independent reference: sample covariance of contrast scores.

    A different arithmetic route from the primary path: project each Run's four
    values onto orthonormal contrasts first (removes the Run mean), then take
    the ordinary sample covariance of the three contrast scores over Runs
    (removes the condition means). V = C' S C; epsilon = tr(V)^2 / (3 tr(V V)).
    """
    # Points first, so V is a stack of 3 x 3 matrices: (point, run, contrast).
    scores = np.moveaxis(flattened, 2, 0) @ _HELMERT_4
    deviations = scores - np.mean(scores, axis=1, keepdims=True)
    v = np.swapaxes(deviations, 1, 2) @ deviations / (scores.shape[1] - 1.0)
    trace_v = np.trace(v, axis1=1, axis2=2)
    trace_vv = np.trace(v @ v, axis1=1, axis2=2)
    epsilon = np.ones(len(v))
    valid = trace_vv > 0.0
    epsilon[valid] = np.clip(
        trace_v[valid] ** 2 / (3.0 * trace_vv[valid]), 1.0 / 3.0, 1.0
    )
    return epsilon


def benjamini_hochberg(
    p_values: np.ndarray,
    *,
    q: float = 0.05,
) -> dict:
    values = np.asarray(p_values, dtype=float)
    if not np.isfinite(values).all() or np.any((values < 0) | (values > 1)):
        raise AnalysisError("fdr_input_invalid", "FDR p-values are invalid")
    flat = values.reshape(-1)
    order = np.argsort(flat, kind="stable")
    ranked = flat[order]
    count = len(ranked)
    raw_q = ranked * count / np.arange(1, count + 1)
    monotone = np.minimum.accumulate(raw_q[::-1])[::-1]
    monotone = np.clip(monotone, 0.0, 1.0)
    adjusted = np.empty_like(monotone)
    adjusted[order] = monotone
    rejected = adjusted <= q
    passing = np.flatnonzero(
        ranked <= q * np.arange(1, count + 1) / count
    )
    critical_rank = int(passing[-1] + 1) if len(passing) else 0
    critical_p = float(ranked[critical_rank - 1]) if critical_rank else None
    return {
        "schema_version": "experiment1_pointwise_bh_fdr.v1",
        "policy_id": POINTWISE_POLICY_ID,
        "status": "complete",
        "q": q,
        "family_size": count,
        "critical_rank": critical_rank,
        "critical_p_value": critical_p,
        "rejection_count": int(np.count_nonzero(rejected)),
        "adjusted_p_values": adjusted.reshape(values.shape),
        "rejected": rejected.reshape(values.shape),
    }


def _sensor_neighbors() -> list[list[int]]:
    lookup = {name: index for index, name in enumerate(ELECTRODES)}
    neighbors = [[] for _ in ELECTRODES]
    for left, right in SENSOR_EDGES:
        a, b = lookup[left], lookup[right]
        neighbors[a].append(b)
        neighbors[b].append(a)
    return [sorted(values) for values in neighbors]


def _point_neighbors(channel_count: int, frequency_count: int) -> list[list[int]]:
    if channel_count != len(ELECTRODES):
        raise AnalysisError(
            "cluster_channel_count_invalid",
            "Cluster maps require the frozen 16-electrode montage",
        )
    sensor = _sensor_neighbors()
    neighbors: list[list[int]] = []
    for channel in range(channel_count):
        for frequency in range(frequency_count):
            local = []
            if frequency:
                local.append(channel * frequency_count + frequency - 1)
            if frequency + 1 < frequency_count:
                local.append(channel * frequency_count + frequency + 1)
            local.extend(
                other * frequency_count + frequency
                for other in sensor[channel]
            )
            neighbors.append(sorted(local))
    return neighbors


def _clusters(
    statistic: np.ndarray,
    threshold: float,
    neighbors: list[list[int]],
) -> list[dict]:
    flat = np.asarray(statistic, dtype=float).reshape(-1)
    active = flat >= threshold
    visited = np.zeros(len(flat), dtype=bool)
    clusters = []
    for start in np.flatnonzero(active):
        if visited[start]:
            continue
        queue = deque([int(start)])
        visited[start] = True
        nodes = []
        while queue:
            node = queue.popleft()
            nodes.append(node)
            for other in neighbors[node]:
                if active[other] and not visited[other]:
                    visited[other] = True
                    queue.append(other)
        clusters.append(
            {
                "node_indices": sorted(nodes),
                "mass": float(np.sum(flat[nodes])),
                "size": len(nodes),
            }
        )
    return sorted(
        clusters,
        key=lambda row: (-row["mass"], row["node_indices"][0]),
    )


def _permuted_f_batch(
    flattened: np.ndarray,
    schedules: np.ndarray,
) -> np.ndarray:
    runs = flattened.shape[0]
    batch = len(schedules)
    expanded = np.broadcast_to(
        flattened[None, :, :, :],
        (batch, *flattened.shape),
    )
    indices = np.broadcast_to(
        schedules[:, :, :, None],
        (batch, flattened.shape[0], flattened.shape[1], flattened.shape[2]),
    )
    permuted = np.take_along_axis(
        expanded,
        indices,
        axis=2,
    )
    run_mean = np.mean(permuted, axis=2)
    # P12: same within-Run-centred formula as repeated_measures_f_map.
    run_centred = permuted - run_mean[:, :, None, :]
    centred_condition_mean = np.mean(run_centred, axis=1)
    ss_condition = float(runs) * np.sum(centred_condition_mean ** 2, axis=1)
    ss_error = np.sum(
        (run_centred - centred_condition_mean[:, None, :, :]) ** 2,
        axis=(1, 2),
    )
    return (ss_condition / 3.0) / (ss_error / float(_error_df(runs)))


def cluster_permutation_map(
    values: np.ndarray,
    frequencies_hz: np.ndarray,
    schedule: np.ndarray,
    *,
    map_id: str,
    batch_size: int = 4,
    run_count: int | None = None,
) -> dict:
    runs = _planned_runs(run_count)
    data = np.asarray(values, dtype=float)
    frequencies = np.asarray(frequencies_hz, dtype=float)
    if (
        data.ndim != 4
        or data.shape[:2] != (runs, 4)
        or data.shape[2] != 16
        or data.shape[3] != len(frequencies)
        or not np.isfinite(data).all()
    ):
        raise AnalysisError(
            "cluster_input_invalid",
            "Cluster input must be finite Run by Condition by Channel by Frequency",
        )
    schedules = np.asarray(schedule, dtype="u1")
    if schedules.ndim != 3 or schedules.shape[1:] != (runs, 4):
        raise AnalysisError(
            "permutation_schedule_invalid",
            f"Permutation schedule must be permutation by {runs} Runs by Condition",
        )
    if not np.all(
        np.sort(schedules, axis=2)
        == np.arange(4, dtype="u1")[None, None, :]
    ):
        raise AnalysisError(
            "permutation_schedule_invalid",
            "Each Run schedule row must permute all four conditions",
        )
    observed = repeated_measures_f_map(data, run_count=runs)
    if observed.get("status") == "not_evaluable":
        return {
            "schema_version": "experiment1_cluster_permutation_map.v1",
            **observed,
            "map_id": map_id,
            "input_shape": list(data.shape),
            "n_permutations": len(schedules),
            "permutation_seed": PERMUTATION_SEED,
            "permutation_schedule_digest": schedule_digest(schedules),
        }
    f_value = observed["f_value"]
    df_error = _error_df(runs)
    threshold = float(stats.f.ppf(0.95, 3, df_error))
    neighbors = _point_neighbors(16, len(frequencies))
    observed_clusters = _clusters(f_value, threshold, neighbors)
    flattened = data.reshape(runs, 4, -1)
    null_max = np.zeros(len(schedules), dtype="<f8")
    for start in range(0, len(schedules), batch_size):
        stop = min(len(schedules), start + batch_size)
        batch_f = _permuted_f_batch(flattened, schedules[start:stop])
        for offset, statistic in enumerate(batch_f):
            clusters = _clusters(statistic, threshold, neighbors)
            null_max[start + offset] = (
                clusters[0]["mass"] if clusters else 0.0
            )
    cluster_rows = []
    frequency_count = len(frequencies)
    for index, cluster in enumerate(observed_clusters):
        nodes = cluster["node_indices"]
        channels = sorted({node // frequency_count for node in nodes})
        frequency_indices = sorted(
            {node % frequency_count for node in nodes}
        )
        p_value = float(
            (1 + np.count_nonzero(null_max >= cluster["mass"]))
            / (len(null_max) + 1)
        )
        cluster_rows.append(
            {
                "cluster_index": index,
                **cluster,
                "channel_indices": channels,
                "electrodes": [ELECTRODES[channel] for channel in channels],
                "frequency_indices": frequency_indices,
                "frequency_range_hz": [
                    float(frequencies[frequency_indices[0]]),
                    float(frequencies[frequency_indices[-1]]),
                ],
                "cluster_p_value": p_value,
                "familywise_significant": p_value <= 0.05,
            }
        )
    return {
        "schema_version": "experiment1_cluster_permutation_map.v1",
        "policy_id": MAP_POLICY_ID,
        "map_id": map_id,
        "status": "complete",
        "input_shape": list(data.shape),
        "frequency_hz": frequencies.tolist(),
        "electrodes": list(ELECTRODES),
        "sensor_edges": [list(edge) for edge in SENSOR_EDGES],
        "frequency_adjacency": "immediate_bins",
        "cluster_forming_p": 0.05,
        "cluster_forming_threshold": threshold,
        "threshold_derivation": f"scipy.stats.f.ppf(0.95,3,{df_error})",
        "degrees_of_freedom": [3, df_error],
        "tail": 1,
        "cluster_mass": "sum_observed_f",
        "familywise_alpha": 0.05,
        "n_permutations": len(schedules),
        "permutation_seed": PERMUTATION_SEED,
        "permutation_schedule_digest": schedule_digest(schedules),
        "exchangeability": (
            "condition_labels_permuted_independently_within_each_run_"
            "and_shared_over_all_points"
        ),
        "clusters": cluster_rows,
        "null_max_cluster_mass": null_max,
        **observed,
    }
