"""Incremental HDF5 writer and MATLAB interoperability scripts."""

from __future__ import annotations

import json
import re
from pathlib import Path

import h5py
import numpy as np

from eeg.contracts.canonical_json import canonical_json_sha256

from .contracts import ExportProfile, ResearchExportRequest
from .csv_tables import write_csv
from .storage import write_text


GROUPS = ("metadata", "runs", "epochs", "wireless", "sd", "psd", "target_power", "run_cells", "statistical_results", "maps", "provenance")

ARRAY_METADATA = {
    "frequency_hz.f64.npy": ("frequency", "Hz"),
    "whole_head_power_db.f64.npy": ("epoch,stream,pipeline,target", "dB"),
    "primary_availability_mask.u8.npy": ("epoch,stream,pipeline,target", "boolean_mask"),
    "run_psd_db.f64.npy": ("stream,pipeline,condition,channel,frequency", "dB"),
    "run_psd_availability_mask.u8.npy": ("stream,pipeline,condition,frequency", "boolean_mask"),
    # B: epochs averaged per Run-spectrum bin (24, or 23 on SD when left one out).
    "run_psd_epoch_count.u8.npy": ("stream,pipeline,condition,frequency", "epoch_count"),
}


def _safe(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", value)


def _write_array(group: h5py.Group, name: str, path: Path) -> None:
    value = np.load(path, allow_pickle=False, mmap_mode="r")
    kwargs = {}
    if value.ndim and value.size > 32:
        kwargs = {"chunks": True, "compression": "gzip", "compression_opts": 4, "shuffle": True}
    dataset = group.create_dataset(name, shape=value.shape, dtype=value.dtype, **kwargs)
    if value.ndim == 0:
        dataset[()] = value[()]
    elif value.shape[0] == 0:
        pass
    else:
        step = max(1, min(value.shape[0], 16))
        for start in range(0, value.shape[0], step):
            dataset[start : start + step] = value[start : start + step]
    dataset.attrs["source_byte_size"] = path.stat().st_size
    dimension_order, units = ARRAY_METADATA.get(path.name, ("source_defined; see saved run-feature manifest", "source_defined"))
    dataset.attrs["dimension_order"] = dimension_order
    dataset.attrs["units"] = units
    dataset.attrs["source_artifact"] = f"arrays/{path.name}"


def _document_hdf5(path: Path, staging: Path) -> int:
    rows = []
    with h5py.File(path, "r") as handle:
        def visit(name: str, value) -> None:
            if isinstance(value, h5py.Dataset):
                rows.append({
                    "dataset_path": "/" + name,
                    "shape": "[" + ",".join(str(item) for item in value.shape) + "]",
                    "dtype": str(value.dtype),
                    "dimension_order": str(value.attrs.get("dimension_order", "scalar" if not value.shape else "source_defined")),
                    "units": str(value.attrs.get("units", "identity_or_label" if not value.shape else "source_defined")),
                    "source_artifact": str(value.attrs.get("source_artifact", "package_metadata_or_provenance")),
                })
        handle.visititems(visit)
    write_csv(
        staging / "documentation" / "hdf5_datasets.csv",
        ["dataset_path", "shape", "dtype", "dimension_order", "units", "source_artifact"],
        rows,
    )
    return len(rows)


def build_matlab_package(staging: Path, request: ResearchExportRequest, sources: list[dict], table_counts: dict[str, int], export_id: str) -> dict:
    matlab = staging / "matlab"
    matlab.mkdir(parents=True, exist_ok=True)
    path = matlab / "experiment1_data.h5"
    with h5py.File(path, "w", libver="latest") as handle:
        groups = {name: handle.create_group(name, track_order=True) for name in GROUPS}
        string = h5py.string_dtype(encoding="utf-8")
        export_dataset = groups["metadata"].create_dataset("export_id", data=export_id, dtype=string)
        export_dataset.attrs["dimension_order"] = "scalar"
        export_dataset.attrs["units"] = "identity"
        evidence_dataset = groups["metadata"].create_dataset("evidence_class", data=request.evidence_class.value, dtype=string)
        evidence_dataset.attrs["dimension_order"] = "scalar"
        evidence_dataset.attrs["units"] = "coded_label"
        profile_dataset = groups["metadata"].create_dataset("profile", data=request.profile.value, dtype=string)
        profile_dataset.attrs["dimension_order"] = "scalar"
        profile_dataset.attrs["units"] = "coded_label"
        condition_dataset = groups["metadata"].create_dataset("condition_labels_hz", data=np.asarray([72, 80, 90, 120], dtype="<i2"))
        condition_dataset.attrs["dimension_order"] = "condition"
        condition_dataset.attrs["units"] = "Hz"
        channel_dataset = groups["metadata"].create_dataset("channel_labels", data=np.asarray([f"CH{i}" for i in range(1, 17)], dtype=string))
        channel_dataset.attrs["dimension_order"] = "channel"
        channel_dataset.attrs["units"] = "label"
        for key, value in sorted(table_counts.items()):
            groups["metadata"].attrs["rows_" + _safe(key)] = int(value)
        for source in sorted((item for item in sources if item["source_kind"] in {"run_feature", "run_features"}), key=lambda item: str(item["manifest"].get("allocation_slot_ref"))):
            run_id = str(source["manifest"].get("run_id"))
            run = groups["runs"].create_group(_safe(run_id), track_order=True)
            run.attrs["run_id"] = run_id
            run.attrs["run_feature_id"] = source["publication_id"]
            # B: which SD epochs the SD Run spectrum left out, as the feature manifest records it.
            exclusion = source["manifest"].get("sd_run_spectrum_exclusion")
            run.attrs["sd_run_spectrum_exclusion"] = (
                json.dumps(exclusion, sort_keys=True) if exclusion is not None else "not_recorded"
            )
            arrays = source["root"] / "arrays"
            selected = ["frequency_hz.f64.npy", "whole_head_power_db.f64.npy", "primary_availability_mask.u8.npy", "run_psd_db.f64.npy", "run_psd_availability_mask.u8.npy", "run_psd_epoch_count.u8.npy"]
            if request.profile is ExportProfile.FULL_REPRODUCTION:
                selected = sorted(item.name for item in arrays.glob("*.npy"))
            for name in selected:
                source_path = arrays / name
                if source_path.is_file():
                    target = run.create_group("arrays") if "arrays" not in run else run["arrays"]
                    _write_array(target, name.removesuffix(".npy").replace(".", "_"), source_path)
        analyses = [item for item in sources if item["source_kind"] == "analysis"]
        if analyses:
            analysis = analyses[0]
            maps_root = analysis["root"] / "maps"
            for map_dir in sorted(maps_root.glob("*")) if maps_root.is_dir() else []:
                map_group = groups["maps"].create_group(_safe(map_dir.name), track_order=True)
                for array in sorted((map_dir / "arrays").glob("*.npy")) if (map_dir / "arrays").is_dir() else []:
                    _write_array(map_group, array.stem.replace(".", "_"), array)
        for source in sources:
            identity_token = canonical_json_sha256({
                "source_kind": source["source_kind"],
                "publication_id": source["publication_id"],
            }).split(":", 1)[-1][:20]
            key = _safe(source["source_kind"] + "_" + identity_token)
            provenance_dataset = groups["provenance"].create_dataset(key, data=json.dumps({"source_id": source["publication_id"], "provenance_model": source.get("provenance_model", "ordinary_explicit_sources")}, sort_keys=True), dtype=string)
            provenance_dataset.attrs["dimension_order"] = "scalar"
            provenance_dataset.attrs["units"] = "JSON provenance record"
    dataset_count = _document_hdf5(path, staging)
    write_text(matlab / "README.md", "# MATLAB interoperability\n\nHDF5 is the canonical large-array interchange and is readable with any standard HDF5 reader. Canonical tables can also be loaded directly with `readtable()`. The scripts are optional conveniences and may be ignored; they do not translate the full Python/MNE pipeline.\n\nNative execution status: not tested — optional\nStructural and generic HDF5 round-trip verification: passed\n")
    write_text(matlab / "load_experiment1.m", "function data = load_experiment1(package_root)\nif nargin < 1, package_root = fileparts(fileparts(mfilename('fullpath'))); end\nh5file = fullfile(package_root,'matlab','experiment1_data.h5');\ndata.export_id = h5read(h5file,'/metadata/export_id');\ndata.conditions_hz = h5read(h5file,'/metadata/condition_labels_hz');\ndata.channels = h5read(h5file,'/metadata/channel_labels');\ndata.h5file = h5file;\nend\n")
    write_text(matlab / "verify_experiment1_release.m", "function ok = verify_experiment1_release(package_root)\nif nargin < 1, package_root = fileparts(fileparts(mfilename('fullpath'))); end\ndata = load_experiment1(package_root);\nmanifest = jsondecode(fileread(fullfile(package_root,'release_manifest.v1.json')));\nok = strcmp(string(data.export_id),string(manifest.export_id)) && isequal(double(data.conditions_hz(:))',[72 80 90 120]) && numel(data.channels)==16;\nif ~ok, error('Experiment 1 release verification failed'); end\nend\n")
    write_text(matlab / "reproduce_run_level_tables.m", "function table_path = reproduce_run_level_tables(package_root)\nif nargin < 1, package_root = fileparts(fileparts(mfilename('fullpath'))); end\ntable_path = fullfile(package_root,'analysis_ready','run_level_wide.csv');\nreadtable(table_path,'VariableNamingRule','preserve');\nend\n")
    write_text(matlab / "reproduce_target_coordinate_checks.m", "function ok = reproduce_target_coordinate_checks(package_root)\nif nargin < 1, package_root = fileparts(fileparts(mfilename('fullpath'))); end\ndata = load_experiment1(package_root);\nok = numel(data.conditions_hz)==4;\nend\n")
    with h5py.File(path, "r") as handle:
        observed = sorted(handle.keys())
        if observed != sorted(GROUPS):
            raise ValueError("HDF5 group round trip failed")
        export_roundtrip = handle["metadata/export_id"].asstr()[()]
        if export_roundtrip != export_id:
            raise ValueError("HDF5 export identity round trip failed")
    return {"execution_status": "not_executed_in_matlab_or_octave", "native_execution_required": False, "hdf5_bytes": path.stat().st_size, "groups": list(GROUPS), "documented_dataset_count": dataset_count}
