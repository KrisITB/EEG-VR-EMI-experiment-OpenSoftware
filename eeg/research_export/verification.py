"""Format-specific deterministic release verification."""

from __future__ import annotations

import csv
import math
import re
from pathlib import Path

import h5py

from .csv_tables import CORE_TABLE_HEADERS, STATISTICAL_TABLE_HEADERS
from .independent_use import verify_software_neutral_payload
from .matlab import GROUPS
from .spss import SPSS_NAME


ABSOLUTE = re.compile(r"(?:[A-Za-z]:[\\/]|/(?:home|Users)/)")


def verify_interoperable_payload(root: Path) -> dict:
    software_neutral = verify_software_neutral_payload(root, verify_hdf5=True)
    csv_results = {}
    for section, catalog in (("analysis_ready", CORE_TABLE_HEADERS), ("statistical_results", STATISTICAL_TABLE_HEADERS)):
        for name, expected_headers in catalog.items():
            path = root / section / name
            with path.open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.reader(handle))
            if not rows or rows[0] != expected_headers:
                raise ValueError(f"CSV header mismatch: {section}/{name}")
            if any(cell in {"NaN", "Infinity", "-Infinity"} for row in rows[1:] for cell in row):
                raise ValueError(f"Forbidden numeric text in {section}/{name}")
            csv_results[f"{section}/{name}"] = len(rows) - 1
    spss_csv = (root / "spss" / "primary_run_level_wide.csv")
    with spss_csv.open("r", encoding="utf-8", newline="") as handle:
        variables = next(csv.reader(handle))
    if len({value.lower() for value in variables}) != len(variables) or not all(SPSS_NAME.match(value) for value in variables):
        raise ValueError("SPSS variables are invalid or ambiguous")
    for script in (root / "spss").glob("*.sps"):
        if ABSOLUTE.search(script.read_text(encoding="utf-8")):
            raise ValueError(f"SPSS script contains an absolute path: {script.name}")
    with h5py.File(root / "matlab" / "experiment1_data.h5", "r") as handle:
        if sorted(handle.keys()) != sorted(GROUPS):
            raise ValueError("MATLAB HDF5 groups are incomplete")
        hdf5_result = {"groups": sorted(handle.keys()), "export_id": handle["metadata/export_id"].asstr()[()]}
    for script in (root / "matlab").glob("*.m"):
        text = script.read_text(encoding="utf-8")
        if ABSOLUTE.search(text) or not text.startswith("function "):
            raise ValueError(f"MATLAB script is unsafe or has no matching function: {script.name}")
        function = re.match(r"function(?:\s+\w+\s*=)?\s*(\w+)", text)
        if not function or function.group(1) != script.stem:
            raise ValueError(f"MATLAB function and filename differ: {script.name}")
    return {"csv": csv_results, "software_neutral": software_neutral, "spss": {"status": "structurally_verified", "execution_status": "not_executed_in_spss_or_pspp", "native_execution_required": False}, "matlab": {"status": "hdf5_round_trip_and_scripts_verified", "execution_status": "not_executed_in_matlab_or_octave", "native_execution_required": False, **hdf5_result}}
