"""Test-only permutation policy and digest-verified schedule caching."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import mne
import numpy as np

from eeg.acquisition.io import atomic_write_json
from eeg.analysis.map_statistics import permutation_schedule, schedule_digest
from eeg.analysis.scientific_policy import (
    MAP_POLICY_ID,
    MNE_VERSION,
    PERMUTATION_COUNT,
    PERMUTATION_SEED,
    SENSOR_EDGES,
)
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.registry_lock import registry_write_lock


REDUCED_TEST_POLICY_ID = "experiment1_test_only_reduced_permutations.v1"
MILESTONE_POLICY_ID = "experiment1_exact_10000_permutation_milestone.v1"
REDUCED_TEST_PERMUTATION_COUNT = 16


def _adjacency_digest() -> str:
    return canonical_json_sha256(
        {
            "schema_version": "experiment1_frozen_sensor_adjacency.v1",
            "sensor_edges": [list(edge) for edge in SENSOR_EDGES],
            "frequency_adjacency": "immediate_bins",
        }
    )


def reduced_test_permutation_policy() -> dict:
    value = {
        "schema_version": "experiment1_test_permutation_policy.v1",
        "policy_id": REDUCED_TEST_POLICY_ID,
        "status": "test_only_nonpublishable",
        "permutation_count": REDUCED_TEST_PERMUTATION_COUNT,
        "seed": PERMUTATION_SEED,
        "run_count": 24,
        "condition_count": 4,
        "adjacency_digest": _adjacency_digest(),
        "scientific_publication_allowed": False,
        "main_experiment_allowed": False,
        "synthetic_only": True,
        "result_cache_allowed": False,
    }
    value["policy_digest"] = canonical_json_sha256(value)
    return value


def exact_milestone_permutation_policy() -> dict:
    value = {
        "schema_version": "experiment1_milestone_permutation_policy.v1",
        "policy_id": MILESTONE_POLICY_ID,
        "scientific_map_policy_id": MAP_POLICY_ID,
        "status": "exact_production_schedule_validation",
        "permutation_count": PERMUTATION_COUNT,
        "seed": PERMUTATION_SEED,
        "run_count": 24,
        "condition_count": 4,
        "adjacency_digest": _adjacency_digest(),
        "mne_version": MNE_VERSION,
        "numpy_version": np.__version__,
        "result_cache_allowed": False,
    }
    value["policy_digest"] = canonical_json_sha256(value)
    return value


def _cache_key(policy: dict) -> dict:
    return {
        "schema_version": "permutation_schedule_cache_key.v1",
        "policy_identity": policy["policy_id"],
        "policy_digest": policy["policy_digest"],
        "seed": int(policy["seed"]),
        "permutation_count": int(policy["permutation_count"]),
        "run_count": int(policy["run_count"]),
        "condition_count": int(policy["condition_count"]),
        "adjacency_digest": policy["adjacency_digest"],
        "dependencies": {
            "mne": mne.__version__,
            "numpy": np.__version__,
        },
    }


def _verify_cached(array_path: Path, manifest_path: Path, key: dict) -> tuple[np.ndarray, dict]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    array = np.load(array_path, allow_pickle=False)
    if (
        manifest.get("schema_version") != "permutation_schedule_cache.v1"
        or manifest.get("cache_key") != key
        or manifest.get("cache_key_digest") != canonical_json_sha256(key)
        or array.dtype != np.dtype("u1")
        or array.shape != (key["permutation_count"], key["run_count"], key["condition_count"])
        or manifest.get("schedule_digest") != schedule_digest(array)
    ):
        raise ValueError("Cached permutation schedule failed digest verification")
    return array, manifest


def _cached_permutation_schedule_locked(root: Path, policy: dict) -> dict:
    key = _cache_key(policy)
    key_digest = canonical_json_sha256(key)
    entry = root / key_digest.removeprefix("sha256:")
    array_path = entry / "permutation_schedule.u8.npy"
    manifest_path = entry / "permutation_schedule_cache.v1.json"
    try:
        array, manifest = _verify_cached(array_path, manifest_path, key)
        return {
            "outcome": "reused_verified",
            "path": str(entry),
            "schedule": array,
            "manifest": manifest,
        }
    except FileNotFoundError:
        pass
    except (OSError, ValueError, json.JSONDecodeError):
        if entry.exists():
            quarantine = root / f".corrupt-{entry.name}-{uuid.uuid4().hex}"
            os.replace(entry, quarantine)

    schedule = permutation_schedule(
        count=int(policy["permutation_count"]),
        seed=int(policy["seed"]),
    )
    staging = root / f".staging-{uuid.uuid4().hex}"
    staging.mkdir(parents=False, exist_ok=False)
    try:
        with (staging / "permutation_schedule.u8.npy").open("xb") as handle:
            np.save(handle, schedule, allow_pickle=False)
            handle.flush()
            os.fsync(handle.fileno())
        manifest = {
            "schema_version": "permutation_schedule_cache.v1",
            "cache_key": key,
            "cache_key_digest": key_digest,
            "schedule_digest": schedule_digest(schedule),
            "shape": list(schedule.shape),
            "dtype": schedule.dtype.str,
            "scientific_results_cached": False,
        }
        atomic_write_json(staging / "permutation_schedule_cache.v1.json", manifest)
        os.replace(staging, entry)
    except Exception:
        if staging.exists():
            quarantine = root / f".failed-{staging.name}-{uuid.uuid4().hex}"
            os.replace(staging, quarantine)
        raise
    verified, verified_manifest = _verify_cached(array_path, manifest_path, key)
    return {
        "outcome": "created_new",
        "path": str(entry),
        "schedule": verified,
        "manifest": verified_manifest,
    }


def cached_permutation_schedule(cache_root: str | Path, policy: dict) -> dict:
    """Cache schedules only; scientific results are never cached."""

    root = Path(cache_root).resolve(strict=False)
    root.mkdir(parents=True, exist_ok=True)
    with registry_write_lock(root / "permutation_schedule_cache_registry.v1.json"):
        return _cached_permutation_schedule_locked(root, policy)


def verify_cached_permutation_schedule(cache_root: str | Path, policy: dict) -> dict:
    """Verify one existing schedule cache entry without locks or filesystem writes."""

    root = Path(cache_root).resolve(strict=False)
    key = _cache_key(policy)
    key_digest = canonical_json_sha256(key)
    entry = root / key_digest.removeprefix("sha256:")
    array, manifest = _verify_cached(
        entry / "permutation_schedule.u8.npy",
        entry / "permutation_schedule_cache.v1.json",
        key,
    )
    return {
        "outcome": "verified_read_only",
        "path": str(entry),
        "schedule": array,
        "manifest": manifest,
    }


__all__ = [
    "MILESTONE_POLICY_ID",
    "REDUCED_TEST_POLICY_ID",
    "cached_permutation_schedule",
    "exact_milestone_permutation_policy",
    "reduced_test_permutation_policy",
    "verify_cached_permutation_schedule",
]
