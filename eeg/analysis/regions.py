"""The two confirmatory regions (D-149, option C).

Each confirmatory family holds eight tests: the four refresh rates, each on two regions fixed
by position before any Main data.

* ``whole_head``: all sixteen channels (CH01-CH16), the equal-weight linear mean of the
  sixteen channel powers. Its cells are computed exactly as before this decision.
* ``fp1_fp2``: the display-proximal pair, Fp1 (CH01) and Fp2 (CH02), the electrodes nearest
  the headset's display and face cushion: the equal-weight linear mean of the two channel
  powers. Every other step is the same as for the whole head (the same epochs, SD-epoch
  exclusion, target integration, dB conversion, collision-safe controls and contrast).

Both aggregates come from the same epoch values; no region is computed from the other, and
neither gates the other. Order everywhere: ``whole_head`` first, then ``fp1_fp2``.
"""

from __future__ import annotations

from typing import Final

import numpy as np

from .contracts import AnalysisError
from .scientific_policy import ELECTRODES

REGION_WHOLE_HEAD: Final[str] = "whole_head"
REGION_FP1_FP2: Final[str] = "fp1_fp2"
REGION_IDS: Final[tuple[str, ...]] = (REGION_WHOLE_HEAD, REGION_FP1_FP2)
REGION_POLICY_ID: Final[str] = "experiment1_confirmatory_regions.v1"
CHANNEL_COUNT: Final[int] = 16

REGIONS: Final[tuple[dict, ...]] = (
    {
        "region_id": REGION_WHOLE_HEAD,
        "label": "Whole head (CH01-CH16)",
        "channel_indices": tuple(range(CHANNEL_COUNT)),
        "channels": tuple(f"CH{index + 1:02d}" for index in range(CHANNEL_COUNT)),
        "electrodes": tuple(ELECTRODES),
        "aggregate": "equal_weight_linear_mean_of_the_16_channel_powers_then_db",
        "chosen_by": "fixed_before_main_data_all_channels",
    },
    {
        "region_id": REGION_FP1_FP2,
        "label": "Fp1 and Fp2 (CH01, CH02)",
        "channel_indices": (0, 1),
        "channels": ("CH01", "CH02"),
        "electrodes": ("Fp1", "Fp2"),
        "aggregate": "equal_weight_linear_mean_of_the_fp1_and_fp2_channel_powers_then_db",
        "chosen_by": "fixed_by_position_before_main_data_nearest_the_display_and_face_cushion",
    },
)
REGION_BY_ID: Final[dict[str, dict]] = {row["region_id"]: row for row in REGIONS}
FP1_FP2_CHANNEL_INDICES: Final[tuple[int, ...]] = REGION_BY_ID[REGION_FP1_FP2]["channel_indices"]

#: Separator of a test id: ``<component_id>@<region_id>``.
TEST_ID_SEPARATOR: Final[str] = "@"


def make_test_id(component_id: str, region_id: str) -> str:
    """The id of one confirmatory test: ``<component_id>@<region_id>``."""

    if region_id not in REGION_BY_ID:
        raise AnalysisError("confirmatory_region_unknown", f"Unknown confirmatory region {region_id!r}")
    return f"{component_id}{TEST_ID_SEPARATOR}{region_id}"


def split_test_id(value: str) -> tuple[str, str]:
    """``(component_id, region_id)`` of a test id."""

    component_id, separator, region_id = str(value).rpartition(TEST_ID_SEPARATOR)
    if not separator or region_id not in REGION_BY_ID:
        raise AnalysisError("confirmatory_test_id_invalid", f"Not a confirmatory test id: {value!r}")
    return component_id, region_id


def member_test_ids(component_ids: list[str]) -> list[str]:
    """The eight test ids of one family: region-major (whole head, then Fp1/Fp2), rates in order."""

    return [make_test_id(component_id, region_id) for region_id in REGION_IDS for component_id in component_ids]


def region_mean_linear(channel_powers: np.ndarray, region_id: str) -> np.ndarray:
    """The equal-weight linear mean of the region's channel powers (last axis = 16 channels)."""

    values = np.asarray(channel_powers, dtype=float)
    if values.ndim < 1 or values.shape[-1] != CHANNEL_COUNT:
        raise AnalysisError(
            "confirmatory_region_input_invalid",
            f"Region aggregation needs the {CHANNEL_COUNT} channel powers on the last axis",
        )
    indices = list(REGION_BY_ID[region_id]["channel_indices"]) if region_id in REGION_BY_ID else None
    if indices is None:
        raise AnalysisError("confirmatory_region_unknown", f"Unknown confirmatory region {region_id!r}")
    return np.mean(values[..., indices], axis=-1)


def linear_to_db(linear: np.ndarray) -> np.ndarray:
    """10 log10 of a linear power; a missing or non-positive value stays missing (NaN), never imputed."""

    values = np.asarray(linear, dtype=float)
    out = np.full(values.shape, np.nan, dtype="<f8")
    usable = np.isfinite(values) & (values > 0.0)
    out[usable] = 10.0 * np.log10(values[usable])
    return out


def fp1_fp2_cells_db(channels_by_component: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """Fp1/Fp2 cells (Run, stream, condition) in dB from the saved per-channel Run-cell powers.

    ``channels_by_component[c]`` is the (Run, stream[sd, wireless], condition, 16 channel)
    linear power, each channel already the linear mean over the cell's retained epochs (the
    same epochs as the whole-head cell). The pair is averaged in linear power, then
    converted once to dB.
    """

    out = {}
    for component_id, values in channels_by_component.items():
        array = np.asarray(values, dtype=float)
        if array.ndim != 4 or array.shape[1:] != (2, 4, CHANNEL_COUNT):
            raise AnalysisError(
                "confirmatory_region_input_invalid",
                "Per-channel Run cells must be (Run, 2 recordings, 4 conditions, 16 channels)",
            )
        out[component_id] = linear_to_db(region_mean_linear(array, REGION_FP1_FP2))
    return out


def region_cells_from_channels(channels_by_component: dict[str, np.ndarray]) -> dict[str, dict[str, np.ndarray]]:
    """Both regions' cells from per-channel Run-cell powers (simulation and fixtures).

    The analysis keeps its saved whole-head cells as computed before D-149; this helper is
    for inputs that carry only the per-channel cell powers.
    """

    whole = {}
    for component_id, values in channels_by_component.items():
        array = np.asarray(values, dtype=float)
        whole[component_id] = linear_to_db(region_mean_linear(array, REGION_WHOLE_HEAD))
    return {REGION_WHOLE_HEAD: whole, REGION_FP1_FP2: fp1_fp2_cells_db(channels_by_component)}


__all__ = [
    "FP1_FP2_CHANNEL_INDICES",
    "REGIONS",
    "REGION_BY_ID",
    "REGION_FP1_FP2",
    "REGION_IDS",
    "REGION_POLICY_ID",
    "REGION_WHOLE_HEAD",
    "TEST_ID_SEPARATOR",
    "fp1_fp2_cells_db",
    "linear_to_db",
    "member_test_ids",
    "region_cells_from_channels",
    "region_mean_linear",
    "split_test_id",
    "make_test_id",
]
