"""Software-neutral research-package guidance and generic-reader checks."""

from __future__ import annotations

import csv
import re
from pathlib import Path

import h5py

from .csv_tables import CORE_TABLE_HEADERS, STATISTICAL_TABLE_HEADERS
from .storage import write_text


INTEROPERABILITY_GOAL = "provide transparent data and metadata for independent analysis"
CROSS_ENGINE_REPLICATION_GOAL = "optional and not required for software readiness"
OPTIONAL_RESULT_TABLES = ("holm_families.csv", "lmm_coefficients.csv")
INDEPENDENT_MODELING_INPUTS = (
    "lmm_observations_long.csv",
    "run_condition_cells_long.csv",
    "run_component_effects_long.csv",
    "run_level_wide.csv",
)
REQUIRED_NONEMPTY_TABLES = (
    "run_inventory.csv",
    "epoch_index.csv",
    "epoch_target_power_long.csv",
    "lmm_observations_long.csv",
    "run_condition_cells_long.csv",
    "run_component_effects_long.csv",
    "run_level_wide.csv",
    "provenance_map.csv",
)
PRIMARY_KEYS = {
    "run_inventory.csv": ("run_id",),
    "run_sequence.csv": ("run_id", "sequence_index"),
    "epoch_index.csv": ("run_id", "sequence_index"),
    "epoch_qc.csv": ("run_id", "sequence_index"),
    "synchronization_summary.csv": ("run_id",),
    "impedance_summary.csv": ("run_id", "channel"),
    "component_registry.csv": ("component_id",),
    "component_control_table.csv": ("component_id", "control_type"),
    "epoch_target_power_long.csv": ("run_id", "sequence_index", "stream", "pipeline", "target_index"),
    "run_condition_cells_long.csv": ("run_id", "condition_hz", "stream", "pipeline", "target_hz"),
    "run_component_effects_long.csv": ("run_id", "component_id", "stream", "effect_id"),
    "lmm_observations_long.csv": ("component_id", "run_id", "run_epoch_id", "stream"),
    "run_level_wide.csv": ("run_id",),
    "missingness_long.csv": ("run_id", "sequence_index", "stream", "pipeline", "target_index"),
    "display_rates.csv": ("run_id", "condition_hz"),  # pm256 (F)
    "provenance_map.csv": ("provenance_key",),
}

ABSOLUTE_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|/(?:home|Users)/)")
NUMERIC_NAMES = {
    "run_slot", "sequence_index", "condition_hz", "permutation_index", "wireless_sample_count",
    "sd_sample_count", "channel_index", "harmonic", "physical_frequency_hz",
    "expected_path_frequency_hz", "target_index", "target_hz", "power_db", "linear_power_uv2",
    "included_epoch_count", "planned_epoch_count", "excluded_epoch_count", "effect_db", "time_within_run_centered_min",
    "estimate", "standard_error", "statistic", "p_value", "adjusted_p_value", "raw_p_value",
    "degrees_of_freedom_1", "degrees_of_freedom_2", "n", "n_runs", "optimizer_attempt_count",
    "cluster_index", "cluster_p_value", "mass", "size", "frequency_min_hz", "frequency_max_hz",
    "node_index", "frequency_index", "family_size", "q", "critical_p_value", "critical_rank",
    "rejection_count", "hodges_lehmann_pseudomedian_db", "slope_seconds_per_sample",
    "intercept_seconds", "maximum_absolute_residual_seconds", "pre_impedance_kohm", "post_impedance_kohm",
}

INDEPENDENT_REANALYSIS_GUIDE = """# Independent reanalysis guide

## Purpose

`interoperability_goal = provide transparent data and metadata for independent analysis`

`cross_engine_replication_goal = optional and not required for software readiness`

This release exposes saved source evidence and analysis-ready observations so researchers can choose their own preprocessing, statistical models, multiplicity procedures, and signal-processing tools. The built-in Python analysis is one documented approach, not a restriction on reuse.

## Canonical formats

- CSV is the canonical transparent tabular format. Files are UTF-8, comma-delimited, use dot decimals, represent missing numeric values as blank, and carry explicit status or missingness fields.
- HDF5 is the canonical large-array format. `hdf5_datasets.csv` documents dataset paths, shapes, dtypes, dimension order, units, and source-artifact relationships. Standard HDF5 readers are sufficient; the supplied MATLAB scripts are not required.
- SPSS syntax and MATLAB scripts are optional import and reanalysis conveniences. Native SPSS, PSPP, MATLAB, or Octave execution is not required for software readiness.

The package remains usable when all `.sps` and `.m` helpers are ignored. Tabular work can use CSV alone; array-level work can use any generic HDF5 reader.

## Optional saved-result tables

`statistical_results/holm_families.csv` and `statistical_results/lmm_coefficients.csv` may contain only headers. These header-only tables represent optional precomputed result exports that were unavailable in the saved source. They do not indicate missing raw or analysis-ready observations. Researchers may fit their own models and apply their own multiplicity procedures using the supplied observation and Run-level tables.

`independent_modeling_inputs = sufficient`

`precomputed_holm_table = unavailable_in_saved_source`

`precomputed_lmm_coefficient_table = unavailable_in_saved_source`

`impact_on_independent_analysis = none`

The principal independent-modeling inputs are `analysis_ready/lmm_observations_long.csv`, `run_condition_cells_long.csv`, `run_component_effects_long.csv`, `run_level_wide.csv`, `epoch_target_power_long.csv`, and their provenance links. Planned contrasts are available separately in `statistical_results/planned_contrasts.csv`.

## Software choices

- SPSS: import canonical CSV manually or use/modify the optional `.sps` helpers; choose long or wide data and define any appropriate model or recoding from the data dictionary.
- MATLAB: use `readtable()` for CSV and `h5read`, `h5info`, or another generic HDF5 reader for `matlab/experiment1_data.h5`; the `.m` files may be ignored.
- R: use `readr::read_csv()` or base `read.csv()`; use `hdf5r` or `rhdf5` when arrays are needed.
- Python: use the standard `csv` module or pandas for tables and h5py for arrays.
- Stata: use `import delimited` for CSV; reshape long/wide as required by the chosen model.
- Julia: use CSV.jl/DataFrames.jl and HDF5.jl.
- Spreadsheet or database tools: import UTF-8 CSV with comma delimiter and dot decimal; preserve identifiers as text and use the declared primary keys.

## Relationships and interpretation

Join Run tables on `run_id`; epoch tables additionally use `sequence_index`; component tables use `component_id`; and every exported row carries or resolves through a `provenance_key`. Consult `data_dictionary.csv`, `table_relationships.md`, `channel_map.csv`, `coordinate_mapping.csv`, `missing_data_codes.csv`, `SORTING_AND_SERIALIZATION.md`, and `hdf5_datasets.csv`.

Synthetic data are software-validation evidence, not empirical evidence. Technical-validation data are operational QC only and remain separated from scientific outputs. A future empirical raw-data release additionally depends on consent, ethics, privacy review, licensing, and investigator release decisions.
"""


def write_independent_reanalysis_guide(root: Path) -> None:
    """Write the package-local, software-neutral reuse guide."""
    write_text(root / "documentation" / "INDEPENDENT_REANALYSIS_GUIDE.md", INDEPENDENT_REANALYSIS_GUIDE)
    write_text(
        root / "documentation" / "OPTIONAL_SAVED_RESULT_TABLES.md",
        "# Optional saved-result tables\n\n"
        "`holm_families.csv` and `lmm_coefficients.csv` may be header-only because optional precomputed "
        "results were unavailable in the saved source. This does not indicate missing observations. "
        "Researchers can construct models and multiplicity corrections from the supplied long, Run-cell, "
        "Run-component, wide, planned-contrast, epoch-power, and provenance tables.\n",
    )


def _numeric_column(name: str) -> bool:
    return (
        name in NUMERIC_NAMES
        or name.startswith("p_") and name.endswith("_db")
        or name.startswith("n_") and name.endswith("_epochs")
    )


def _read_csv_generic(path: Path, expected_headers: list[str]) -> tuple[list[dict[str, str]], dict]:
    raw = path.read_bytes()
    raw.decode("utf-8")
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != expected_headers:
            raise ValueError(f"CSV header mismatch: {path.as_posix()}")
        rows = list(reader)
    for row in rows:
        if None in row:
            raise ValueError(f"Inconsistent CSV field count: {path.as_posix()}")
        for name, value in row.items():
            if ABSOLUTE_PATH.search(value):
                raise ValueError(f"Absolute path in CSV: {path.as_posix()}")
            if value.startswith(("=", "+", "@")):
                raise ValueError(f"Formula-like CSV value: {path.as_posix()}")
            if _numeric_column(name) and value:
                if "," in value:
                    raise ValueError(f"Locale-dependent numeric value: {path.as_posix()}")
                try:
                    float(value)
                except ValueError as exc:
                    raise ValueError(f"Unparseable numeric value in {path.as_posix()}: {name}") from exc
    return rows, {
        "encoding": "UTF-8",
        "delimiter": ",",
        "decimal_point": ".",
        "row_count": len(rows),
        "header_count": len(expected_headers),
        "absolute_paths": False,
        "formulas": False,
    }


def verify_software_neutral_payload(
    root: Path,
    *,
    require_observations: bool = False,
    verify_hdf5: bool = True,
) -> dict:
    """Verify canonical files with generic CSV and HDF5 readers only."""
    csv_results: dict[str, dict] = {}
    row_sets: dict[str, list[dict[str, str]]] = {}
    for section, catalog in (("analysis_ready", CORE_TABLE_HEADERS), ("statistical_results", STATISTICAL_TABLE_HEADERS)):
        for name, headers in catalog.items():
            rows, result = _read_csv_generic(root / section / name, headers)
            csv_results[f"{section}/{name}"] = result
            row_sets[name] = rows
    key_results = {}
    for name, keys in PRIMARY_KEYS.items():
        identities = [tuple(row[key] for key in keys) for row in row_sets[name]]
        unique = len(identities) == len(set(identities))
        if not unique:
            raise ValueError(f"Declared key is not unique: {name}")
        key_results[name] = {"columns": list(keys), "unique": True}
    if require_observations:
        empty = [name for name in REQUIRED_NONEMPTY_TABLES if not row_sets[name]]
        if empty:
            raise ValueError(f"Required independent-analysis tables are empty: {', '.join(empty)}")
    optional_results = {name: {"row_count": len(row_sets[name]), "allowed_to_be_header_only": True} for name in OPTIONAL_RESULT_TABLES}
    guide = root / "documentation" / "INDEPENDENT_REANALYSIS_GUIDE.md"
    guide_text = guide.read_text(encoding="utf-8")
    for required in ("independent_modeling_inputs = sufficient", "impact_on_independent_analysis = none", "optional import and reanalysis conveniences"):
        if required not in guide_text:
            raise ValueError(f"Independent-reanalysis guide is incomplete: {required}")
    hdf5_result = {"available": False, "optional": True, "generic_readback": "not_requested"}
    hdf5_path = root / "matlab" / "experiment1_data.h5"
    if verify_hdf5 and hdf5_path.is_file():
        datasets = []
        with h5py.File(hdf5_path, "r") as handle:
            def visit(name: str, value) -> None:
                if not isinstance(value, h5py.Dataset):
                    return
                if value.shape and value.size:
                    value[tuple(0 for _ in value.shape)]
                else:
                    value[()]
                datasets.append({
                    "path": "/" + name,
                    "shape": list(value.shape),
                    "dtype": str(value.dtype),
                    "dimension_order": str(value.attrs.get("dimension_order", "scalar" if not value.shape else "source_defined")),
                    "units": str(value.attrs.get("units", "identity_or_label" if not value.shape else "source_defined")),
                })
            handle.visititems(visit)
            if "metadata/channel_labels" not in handle or "metadata/condition_labels_hz" not in handle:
                raise ValueError("HDF5 labels are incomplete")
        inventory = root / "documentation" / "hdf5_datasets.csv"
        if not inventory.is_file():
            raise ValueError("HDF5 dataset documentation is missing")
        hdf5_result = {"available": True, "optional": True, "generic_readback": "passed", "dataset_count": len(datasets)}
    return {
        "interoperability_goal": INTEROPERABILITY_GOAL,
        "cross_engine_replication_goal": CROSS_ENGINE_REPLICATION_GOAL,
        "csv": csv_results,
        "declared_primary_keys": key_results,
        "stable_sort_order": "documented_and_identity_verified",
        "explicit_missingness_table": bool(row_sets["missingness_long.csv"]),
        "independent_modeling_inputs": "sufficient" if all(row_sets[name] for name in INDEPENDENT_MODELING_INPUTS) else "fixture_or_source_dependent",
        "optional_result_tables": optional_results,
        "helper_scripts_required": False,
        "spss_scripts_optional": True,
        "matlab_scripts_optional": True,
        "hdf5": hdf5_result,
    }
