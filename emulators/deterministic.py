"""Index-addressable deterministic primitives for emulator acquisition data."""

from __future__ import annotations

import hashlib
import math
from typing import Any

import numpy as np


_UINT64_MASK = np.uint64(0xFFFFFFFFFFFFFFFF)
_GOLDEN_GAMMA = np.uint64(0x9E3779B97F4A7C15)
_MIX_MULTIPLIER_1 = np.uint64(0xBF58476D1CE4E5B9)
_MIX_MULTIPLIER_2 = np.uint64(0x94D049BB133111EB)
_CHANNEL_SALT = np.uint64(0xD2B74407B1CE6E93)
_LANE_SALT = np.uint64(0xCA5A826395121157)
_TWO_POW_NEG_53 = 1.0 / float(1 << 53)


def _stable_key(seed: Any, stream_id: str) -> np.uint64:
    payload = (
        f"{type(seed).__qualname__}:{seed!s}\x00"
        f"{type(stream_id).__qualname__}:{stream_id!s}"
    ).encode("utf-8")
    digest = hashlib.blake2s(payload, digest_size=8).digest()
    return np.uint64(int.from_bytes(digest, "little", signed=False))


def _indices(sample_indices: Any) -> np.ndarray:
    values = np.asarray(sample_indices)
    if not np.issubdtype(values.dtype, np.integer):
        raise ValueError("sample_indices must contain integers")
    if np.any(values < 0):
        raise ValueError("sample_indices must be nonnegative")
    return values.astype(np.uint64, copy=False)


def _nonnegative_integer(value: int, label: str) -> int:
    if not isinstance(value, (int, np.integer)) or isinstance(value, bool):
        raise ValueError(f"{label} must be a nonnegative integer")
    result = int(value)
    if result < 0:
        raise ValueError(f"{label} must be a nonnegative integer")
    return result


def _splitmix64(values: np.ndarray) -> np.ndarray:
    with np.errstate(over="ignore"):
        z = (values + _GOLDEN_GAMMA) & _UINT64_MASK
        z = ((z ^ (z >> np.uint64(30))) * _MIX_MULTIPLIER_1) & _UINT64_MASK
        z = ((z ^ (z >> np.uint64(27))) * _MIX_MULTIPLIER_2) & _UINT64_MASK
        return z ^ (z >> np.uint64(31))


def indexed_uniform(
    seed: Any,
    stream_id: str,
    sample_indices: Any,
    channel_index: int = 0,
    lane: int = 0,
) -> np.ndarray:
    """Return deterministic U(0, 1) values addressed by absolute indices."""

    channel = _nonnegative_integer(channel_index, "channel_index")
    lane_value = _nonnegative_integer(lane, "lane")
    indices = _indices(sample_indices)
    with np.errstate(over="ignore"):
        keyed = (
            indices
            ^ _stable_key(seed, str(stream_id))
            ^ (np.uint64(channel + 1) * _CHANNEL_SALT)
            ^ (np.uint64(lane_value + 1) * _LANE_SALT)
        ) & _UINT64_MASK
    mixed = _splitmix64(keyed)
    mantissa = (mixed >> np.uint64(11)).astype(np.float64)
    # The half-step keeps values strictly inside (0, 1), which makes Box-Muller
    # finite without a request-dependent clipping branch.
    return (mantissa + 0.5) * _TWO_POW_NEG_53


def indexed_normal(
    seed: Any,
    stream_id: str,
    sample_indices: Any,
    channel_index: int = 0,
    lane: int = 0,
) -> np.ndarray:
    """Return deterministic standard-normal values via Box-Muller."""

    lane_value = _nonnegative_integer(lane, "lane")
    first_lane = lane_value * 2
    uniform_1 = indexed_uniform(
        seed, stream_id, sample_indices, channel_index=channel_index, lane=first_lane
    )
    uniform_2 = indexed_uniform(
        seed,
        stream_id,
        sample_indices,
        channel_index=channel_index,
        lane=first_lane + 1,
    )
    return np.sqrt(-2.0 * np.log(uniform_1)) * np.cos(2.0 * np.pi * uniform_2)


def deterministic_phase_rad(seed: Any, component_id: str) -> float:
    """Resolve one stable component phase in the half-open interval [0, 2pi)."""

    if not str(component_id).strip():
        raise ValueError("component_id must not be empty")
    unit = indexed_uniform(
        seed,
        f"component-phase:{component_id}",
        np.asarray([0], dtype=np.uint64),
    )[0]
    return float(unit * (2.0 * math.pi))


__all__ = ["deterministic_phase_rad", "indexed_uniform", "indexed_normal"]
