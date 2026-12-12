"""Current per-Run path-aligned features from ordinary extraction arrays."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path

import numpy as np

from eeg.acquisition.study_state import Experiment1StudyState
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.path_authority import filesystem_path, lexical_path
from eeg.contracts.study_state import StudyStateError

from .components import CONDITIONS, PATHS, build_component_registry
from .contracts import (
    ANALYSIS_STORAGE_SCHEMA,
    PROCESSING_POLICY_ID,
    TARGET_POLICY_ID,
    WELCH_POLICY_ID,
    AnalysisError,
    OrdinaryRunFeatureRef,
    ProgressCallback,
)
from .features import whole_head_db
from .processing import PIPELINES, array_digest, filter_continuous, slice_retained_epoch
from .provenance import dependency_snapshot, git_provenance
from .policies import run_feature_policy_snapshot
from .sd_epoch_floor import (
    MAX_SD_EPOCHS_LOST_PER_CONDITION,
    PLANNED_EPOCHS_PER_CONDITION,
    sd_epoch_floor,
)
from .spectral import welch_density
from .storage import (
    write_array,
    write_json,
    write_jsonl,
)
from .target_power import integrate_target_window


STREAMS = ("wireless", "sd")
TARGETS = (20.0, 35.0)
CHANNELS = tuple(f"CH{index}" for index in range(1, 17))
FREQUENCIES_HZ = np.arange(0.0, 125.0 + 0.25, 0.25, dtype="<f8")
# Legacy 20/35 Hz analysis-ready export arrays (research export only).
# deleted the no-notch variant; the HP+notch form keeps the "standard_clean"
# export label the research-export tables already use.
ANALYSIS_READY_PIPELINES = ("standard_clean",)
_ANALYSIS_READY_CANONICAL = {
    "highpass_notch": 0,
}

ORDINARY_RUN_FEATURE_SCHEMA = "experiment1_continuous_run_features_manifest.v2"
ORDINARY_RUN_FEATURE_FILENAME = "run_features_manifest.json"
# v3: the SD Run spectrum leaves the not-evaluable SD epoch
# out. A new id puts the features in a new folder, so v2 features are never reused.
DEFAULT_FEATURE_CONFIG_ID = "experiment1_continuous_full_10s_features_v3"

#: B -- the manifest block that records which SD epochs the SD Run spectrum leaves out.
SD_RUN_SPECTRUM_EXCLUSION_KEY = "sd_run_spectrum_exclusion"
SD_RUN_SPECTRUM_EXCLUSION_SCHEMA = "experiment1_sd_run_spectrum_d96_exclusion.v1"
SD_RUN_SPECTRUM_EXCLUSION_RULE = (
    "d96_not_evaluable_sd_epoch_left_out_of_the_sd_run_spectrum"
)

#: B follow-on: the legacy 20/35 Hz Run cells
#: leave the same not-evaluable SD epochs out. v2 records carry the excluded list.
LEGACY_RUN_CELLS_KEY = "run_cells"
LEGACY_RUN_CELLS_FILENAME = "run_cells.v1.jsonl"
LEGACY_RUN_CELL_SCHEMA = "direct_run_cell.v2"
LEGACY_RUN_CELLS_RULE = "d96_not_evaluable_sd_epoch_left_out_of_the_legacy_sd_run_cells"
LEGACY_RUN_CELL_FLOOR_NOT_MET = "unavailable_d96_sd_epoch_floor_not_met"


def sd_run_spectrum_exclusion(epochs: list[dict]) -> dict:
    """B -- the SD epochs the SD Run spectrum leaves out, per condition.

    The list is the count itself (``eeg.analysis.sd_epoch_floor``), so the
    spectrum leaves out exactly the epochs the SD cell leaves out. An epoch with
    no ``sd_evaluability`` fails closed (silence never reads as "no corrupt rows").
    """

    floor = sd_epoch_floor(epochs)
    per_condition = []
    for condition in CONDITIONS:
        item = floor["per_condition"][str(condition)]
        excluded = [int(value) for value in item["lost_sequence_indices"]]
        per_condition.append(
            {
                "condition_hz": int(condition),
                # Both counts come from the count itself, not a constant.
                "planned_epoch_count": int(item["planned"]),
                "excluded_sequence_indices": excluded,
                "used_epoch_count": int(item["sd_epochs_used"]),
                "within_floor": bool(item["within_floor"]),
            }
        )
    return {
        "schema_version": SD_RUN_SPECTRUM_EXCLUSION_SCHEMA,
        "decision": "D-96: B",
        "rule": SD_RUN_SPECTRUM_EXCLUSION_RULE,
        "stream": "sd",
        "live_stream_affected": False,
        "max_sd_epochs_lost_per_condition": int(
            floor["max_sd_epochs_lost_per_condition"]
        ),
        "sd_not_evaluable_sequence_indices": [
            int(value) for value in floor["sd_not_evaluable_sequence_indices"]
        ],
        "per_condition": per_condition,
    }


def expected_run_spectrum_epoch_counts(
    exclusion: dict | None,
) -> tuple[np.ndarray, np.ndarray]:
    """(stream, condition) epochs a complete Run spectrum averages, and whether it may be complete.

    Wireless: always 24. SD: the condition's planned epochs minus its not-evaluable
    ones, allowed only within the floor (at most one lost) and only when 24 were
    planned. With no exclusion block (features made: B) every cell needs 24
    as before; the analysis then refuses the Run if lists a loss
    (``scientific_sd_run_spectrum_exclusion_mismatch``) and flags the absent record.
    """

    counts = np.full((len(STREAMS), len(CONDITIONS)), PLANNED_EPOCHS_PER_CONDITION, dtype=int)
    allowed = np.ones((len(STREAMS), len(CONDITIONS)), dtype=bool)
    if exclusion is None:
        return counts, allowed
    per_condition = exclusion.get("per_condition") if isinstance(exclusion, dict) else None
    if (
        not isinstance(exclusion, dict)
        or exclusion.get("schema_version") != SD_RUN_SPECTRUM_EXCLUSION_SCHEMA
        or exclusion.get("stream") != "sd"
        or not isinstance(per_condition, list)
        or [item.get("condition_hz") if isinstance(item, dict) else None for item in per_condition]
        != list(CONDITIONS)
    ):
        raise AnalysisError(
            "existing_analysis_corrupt",
            "The SD Run-spectrum exclusion record (D-96: B) is malformed",
        )
    sd_index = STREAMS.index("sd")
    seen: list[int] = []
    for condition_index, item in enumerate(per_condition):
        excluded = item.get("excluded_sequence_indices")
        planned = item.get("planned_epoch_count")
        if (
            not isinstance(excluded, list)
            or not all(isinstance(v, int) and not isinstance(v, bool) for v in excluded)
            or not all(0 <= v < 96 for v in excluded)
            or len(set(excluded)) != len(excluded)
            or not isinstance(planned, int)
            or isinstance(planned, bool)
            or item.get("used_epoch_count") != planned - len(excluded)
            or item.get("within_floor")
            is not (len(excluded) <= MAX_SD_EPOCHS_LOST_PER_CONDITION)
        ):
            raise AnalysisError(
                "existing_analysis_corrupt",
                "The SD Run-spectrum exclusion record (D-96: B) is inconsistent",
            )
        seen.extend(excluded)
        counts[sd_index, condition_index] = planned - len(excluded)
        allowed[sd_index, condition_index] = bool(
            item["within_floor"] and planned == PLANNED_EPOCHS_PER_CONDITION
        )
    if len(set(seen)) != len(seen) or exclusion.get(
        "sd_not_evaluable_sequence_indices"
    ) != sorted(seen):
        raise AnalysisError(
            "existing_analysis_corrupt",
            "The SD Run-spectrum exclusion record (D-96: B) disagrees with its own epoch list",
        )
    return counts, allowed


def sd_run_spectrum_excluded_by_condition(manifest: dict) -> dict[int, list[int]]:
    """Per condition, the SD epochs a saved feature publication left out of its SD Run spectrum.

    With no exclusion record (features made: B) every list is empty; the
    analysis then flags the record as absent and refuses the Run if lists a loss.
    """

    block = manifest.get(SD_RUN_SPECTRUM_EXCLUSION_KEY)
    if block is None:
        return {int(condition): [] for condition in CONDITIONS}
    expected_run_spectrum_epoch_counts(block)
    return {
        int(item["condition_hz"]): sorted(int(v) for v in item["excluded_sequence_indices"])
        for item in block["per_condition"]
    }


def sd_run_spectrum_excluded_indices(manifest: dict) -> set[int]:
    """The SD epochs a saved feature publication left out of its SD Run spectrum (empty if none)."""

    return {
        value
        for values in sd_run_spectrum_excluded_by_condition(manifest).values()
        for value in values
    }


def _emit(progress: ProgressCallback | None, stage: str, **details) -> None:
    if progress:
        progress({"schema_version": "analysis_progress.v1", "stage": stage, **details})


def _array(root: Path, filename: str) -> np.ndarray:
    return np.load(root / "arrays" / filename, allow_pickle=False, mmap_mode="r")


def _structurally_valid(
    values: np.ndarray, source_map: np.ndarray
) -> tuple[bool, list[str]]:
    issues = []
    if values.ndim != 2 or values.shape[1:] != (16,):
        issues.append("unexpected_precrop_shape")
    elif len(values) not in {1250, 2500}:
        issues.append("exact_pre_crop_sample_count_required")
    if not np.all(np.isfinite(values)):
        issues.append("nonfinite_primary_channels")
    if len(source_map) != len(values):
        issues.append("source_map_length_mismatch")
    elif len(source_map):
        expected_rows = np.arange(
            source_map[0]["persisted_row_index"],
            source_map[0]["persisted_row_index"] + len(source_map),
        )
        if not np.array_equal(source_map["persisted_row_index"], expected_rows):
            issues.append("source_timeline_discontinuity")
        if np.any(source_map["rail_channel_mask"] != 0):
            issues.append("railed_primary_channel")
        if np.any(source_map["discontinuity_id"] != -1):
            issues.append("recording_discontinuity")
        if np.any(source_map["anomaly_identity_ref"] != -1):
            issues.append("source_anomaly_reference")
    return not issues, issues


EXTRACTION_MANIFEST_FILENAME = "extraction_manifest.json"


def extraction_manifest_digest(extraction_root: str | Path) -> str:
    """sha256 of the extraction manifest file's bytes, exactly as written.

    Features are bound to this, so any change to the extraction record (a repair
    listing, a later decision's block) makes older features stale instead of reused.
    """

    path = filesystem_path(Path(extraction_root).absolute()) / EXTRACTION_MANIFEST_FILENAME
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise AnalysisError(
            "source_provenance_incomplete", "Run extraction manifest is unavailable for its digest"
        ) from exc


def aggregate_run_spectra(
    epochs: list[dict],
    epoch_psd: np.ndarray,
    epoch_psd_available: np.ndarray,
) -> dict:
    """Per (stream, pipeline, condition) Run spectra: the linear mean of the used epochs' PSDs.

    ``epoch_psd`` is (epoch, stream, pipeline, channel, frequency) and
    ``epoch_psd_available`` (epoch, stream, pipeline, frequency). A bin is complete
    when every used epoch of the condition is available there; only complete bins
    get a value (NaN elsewhere). Used epochs: all 24 on the live stream; on SD the
    24 minus the not-evaluable ones, allowed within the floor.
    """

    run_psd = np.full((2, len(PIPELINES), 4, 16, 501), np.nan, dtype="<f8")
    run_psd_db = np.full_like(run_psd, np.nan)
    run_psd_available = np.zeros((2, len(PIPELINES), 4, 501), dtype="u1")
    run_psd_epoch_count = np.zeros((2, len(PIPELINES), 4, 501), dtype="u1")
    # B (operator) the SD epoch calls
    # "not evaluable" is left out of the SD Run spectrum too, as it already is out of the
    # SD cell and the component/effect maps. The live stream always uses its 24 epochs.
    sd_spectrum_exclusion = sd_run_spectrum_exclusion(epochs)
    expected_counts, spectrum_allowed = expected_run_spectrum_epoch_counts(
        sd_spectrum_exclusion
    )
    sd_excluded_by_condition = {
        int(item["condition_hz"]): set(item["excluded_sequence_indices"])
        for item in sd_spectrum_exclusion["per_condition"]
    }
    for condition_index, condition in enumerate(CONDITIONS):
        all_indices = [
            int(row["sequence_index"])
            for row in epochs
            if int(row["condition_hz"]) == condition
        ]
        for stream_index in range(2):
            excluded = (
                sd_excluded_by_condition.get(int(condition), set())
                if STREAMS[stream_index] == "sd"
                else set()
            )
            indices = [index for index in all_indices if index not in excluded]
            for pipeline_index in range(len(PIPELINES)):
                available_rows = epoch_psd_available[
                    indices, stream_index, pipeline_index
                ]
                counts = np.sum(available_rows, axis=0, dtype=np.uint16)
                run_psd_epoch_count[
                    stream_index, pipeline_index, condition_index
                ] = counts.astype("u1")
                # Complete: every one of the condition's used epochs is available in the
                # bin -- 24, or 23 on SD when left one not-evaluable epoch out (the
                # floor). A condition over the floor, or a planned count other than
                # 24, is never complete.
                if (
                    len(all_indices) == PLANNED_EPOCHS_PER_CONDITION
                    and spectrum_allowed[stream_index, condition_index]
                ):
                    complete_bins = counts == expected_counts[stream_index, condition_index]
                else:
                    complete_bins = np.zeros(counts.shape, dtype=bool)
                run_psd_available[
                    stream_index, pipeline_index, condition_index, complete_bins
                ] = 1
                if np.any(complete_bins):
                    linear = np.mean(
                        epoch_psd[
                            indices,
                            stream_index,
                            pipeline_index,
                            :,
                            :,
                        ],
                        axis=0,
                    )
                    run_linear_view = run_psd[
                        stream_index, pipeline_index, condition_index
                    ]
                    run_linear_view[:, complete_bins] = linear[:, complete_bins]
                    positive = linear[:, complete_bins] > 0
                    converted = np.full_like(linear[:, complete_bins], np.nan)
                    converted[positive] = 10.0 * np.log10(
                        linear[:, complete_bins][positive]
                    )
                    run_db_view = run_psd_db[
                        stream_index, pipeline_index, condition_index
                    ]
                    run_db_view[:, complete_bins] = converted

    return {
        "run_psd_linear_uv2_per_hz": run_psd,
        "run_psd_db": run_psd_db,
        "run_psd_availability_mask": run_psd_available,
        "run_psd_epoch_count": run_psd_epoch_count,
        "sd_run_spectrum_exclusion": sd_spectrum_exclusion,
    }


def build_legacy_run_cells(
    epochs: list[dict],
    analysis_ready_power: np.ndarray,
    analysis_ready_available: np.ndarray,
    sd_spectrum_exclusion: dict,
) -> list[dict]:
    """The legacy 20/35 Hz Run cells (``run_cells.v1.jsonl``, research export only).

    Each cell is the linear mean of its condition's used epochs' 16-channel target power.
    Used epochs: all 24 on the live stream; on SD the 24 minus the not-evaluable ones
    exactly as ``aggregate_run_spectra`` (B follow-on).
    A cell is complete with 24 used epochs, or 23 on SD when the floor allows one
    loss; over the floor, or short an epoch for any other reason, it has no value. The
    exclusion list is the same record the manifest carries (``sd_run_spectrum_exclusion``).
    """

    expected_counts, allowed = expected_run_spectrum_epoch_counts(sd_spectrum_exclusion)
    excluded_by_condition = {
        int(item["condition_hz"]): sorted(int(v) for v in item["excluded_sequence_indices"])
        for item in sd_spectrum_exclusion["per_condition"]
    }
    sd_within_floor = {
        int(item["condition_hz"]): bool(item["within_floor"])
        for item in sd_spectrum_exclusion["per_condition"]
    }
    run_cells = []
    for stream_index, stream in enumerate(STREAMS):
        for condition_index, condition in enumerate(CONDITIONS):
            all_indices = [
                int(row["sequence_index"])
                for row in epochs
                if int(row["condition_hz"]) == condition
            ]
            excluded = excluded_by_condition.get(int(condition), []) if stream == "sd" else []
            indices = [index for index in all_indices if index not in set(excluded)]
            floor_met = bool(allowed[stream_index, condition_index])
            for pipeline_index, pipeline in enumerate(ANALYSIS_READY_PIPELINES):
                for target_index, target in enumerate(TARGETS):
                    available = analysis_ready_available[
                        indices, stream_index, pipeline_index, target_index
                    ]
                    present = bool(
                        len(all_indices) == PLANNED_EPOCHS_PER_CONDITION
                        and floor_met
                        and len(indices) == int(expected_counts[stream_index, condition_index])
                        and np.all(available)
                    )
                    linear = (
                        float(
                            np.mean(
                                analysis_ready_power[
                                    indices, stream_index, pipeline_index, target_index
                                ]
                            )
                        )
                        if present
                        else None
                    )
                    if present:
                        status = "complete"
                    elif stream == "sd" and not sd_within_floor.get(int(condition), True):
                        # Only a floor breach gets this status; a planned count other
                        # than 24 is an ordinary missing-epoch cell.
                        status = LEGACY_RUN_CELL_FLOOR_NOT_MET
                    else:
                        status = "unavailable_primary_epoch_response"
                    run_cells.append(
                        {
                            "schema_version": LEGACY_RUN_CELL_SCHEMA,
                            "stream": stream,
                            "condition_hz": condition,
                            "pipeline": pipeline,
                            "target_hz": target,
                            "planned_epoch_count": PLANNED_EPOCHS_PER_CONDITION,
                            "included_epoch_count": len(indices)
                            if present
                            else int(np.sum(available)),
                            "excluded_epoch_count": len(excluded),
                            "excluded_sequence_indices": list(excluded),
                            "linear_power_uv2": linear,
                            "power_db": float(10 * np.log10(linear))
                            if linear is not None and linear > 0
                            else None,
                            "status": status,
                        }
                    )
    return run_cells


def verify_legacy_run_cells(publication: Path, manifest: dict) -> None:
    """Check the legacy Run cells against the manifest's exclusion record.

    Runs only when the manifest carries the ``run_cells`` block (features made after the
B follow-on). Each SD cell must list exactly its condition's not-evaluable
    epochs; a complete cell must count exactly the epochs the record allows (24, or 23
    on SD within the floor); a cell over the floor may not be complete.
    """

    block = manifest.get(LEGACY_RUN_CELLS_KEY)
    if block is None:
        return
    if not isinstance(block, dict) or block != legacy_run_cells_manifest_block():
        raise AnalysisError(
            "existing_analysis_corrupt", "The legacy Run-cell record is malformed"
        )
    expected_counts, allowed = expected_run_spectrum_epoch_counts(
        manifest.get(SD_RUN_SPECTRUM_EXCLUSION_KEY)
    )
    excluded_by_condition = sd_run_spectrum_excluded_by_condition(manifest)
    try:
        rows = [
            json.loads(line)
            for line in (publication / LEGACY_RUN_CELLS_FILENAME)
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AnalysisError(
            "existing_analysis_corrupt", "Legacy Run cells are unavailable"
        ) from exc
    expected_keys = {
        (stream, int(condition), pipeline, float(target))
        for stream in STREAMS
        for condition in CONDITIONS
        for pipeline in ANALYSIS_READY_PIPELINES
        for target in TARGETS
    }
    seen = set()
    for row in rows:
        try:
            key = (
                str(row["stream"]),
                int(row["condition_hz"]),
                str(row["pipeline"]),
                float(row["target_hz"]),
            )
            stream_index = STREAMS.index(key[0])
            condition_index = CONDITIONS.index(key[1])
        except (KeyError, TypeError, ValueError) as exc:
            raise AnalysisError(
                "existing_analysis_corrupt", "Legacy Run cell is malformed"
            ) from exc
        expected_excluded = excluded_by_condition[key[1]] if key[0] == "sd" else []
        complete = row.get("status") == "complete"
        if (
            row.get("schema_version") != LEGACY_RUN_CELL_SCHEMA
            or key in seen
            or row.get("excluded_sequence_indices") != expected_excluded
            or row.get("excluded_epoch_count") != len(expected_excluded)
            or (
                complete
                and (
                    not allowed[stream_index, condition_index]
                    or row.get("included_epoch_count")
                    != int(expected_counts[stream_index, condition_index])
                    or row.get("linear_power_uv2") is None
                )
            )
            or (not complete and row.get("linear_power_uv2") is not None)
        ):
            raise AnalysisError(
                "existing_analysis_corrupt",
                "Legacy Run cell disagrees with the D-96 exclusion record",
            )
        seen.add(key)
    if seen != expected_keys:
        raise AnalysisError(
            "existing_analysis_corrupt", "Legacy Run cells are incomplete"
        )


def legacy_run_cells_manifest_block() -> dict:
    """The manifest record saying the legacy Run cells leave the epochs out."""

    return {
        "path": LEGACY_RUN_CELLS_FILENAME,
        "record_schema": LEGACY_RUN_CELL_SCHEMA,
        "rule": LEGACY_RUN_CELLS_RULE,
        "sd_exclusion_record": SD_RUN_SPECTRUM_EXCLUSION_KEY,
        "live_stream_affected": False,
    }


def build_run_features(
    verified_run: dict,
    data_root: str | Path,
    progress: ProgressCallback | None = None,
    *,
    ordinary_context: dict | None = None,
) -> dict:
    """Build the current ordinary Run-feature publication."""
    manifest = verified_run["manifest"]
    try:
        Experiment1StudyState(data_root).assert_scientific_analysis_allowed(
            manifest["scientific_purpose"]
        )
    except StudyStateError as exc:
        raise AnalysisError(exc.code, str(exc), details=exc.details) from exc

    root = Path(verified_run["root"])
    publication_timestamp = manifest.get("created_at")
    if not publication_timestamp:
        raise AnalysisError(
            "source_provenance_incomplete",
            "Run extraction lacks a stable publication timestamp",
        )
    context = dict(ordinary_context or {})
    extraction_digest = extraction_manifest_digest(root)
    feature_config_id = str(context["feature_config_id"])
    attempt_id = str(context["attempt_id"])
    identity = {
        "schema_version": "experiment1_continuous_run_features_identity.v2",
        "run_id": manifest["run_id"],
        "attempt_id": attempt_id,
        "source_extraction_id": manifest["extraction_id"],
        "source_raw_checksums": manifest["source"]["raw_checksums"],
        "source_extraction_manifest_sha256": extraction_digest,
        "feature_config_id": feature_config_id,
        "feature_config_version": str(context["feature_config_version"]),
        "processing_policy_id": PROCESSING_POLICY_ID,
        "welch_policy_id": WELCH_POLICY_ID,
        "target_policy_id": TARGET_POLICY_ID,
        "policy_snapshot": run_feature_policy_snapshot(),
        "dependencies": dependency_snapshot(),
        "output_schema_version": ORDINARY_RUN_FEATURE_SCHEMA,
        "storage_schema_version": ANALYSIS_STORAGE_SCHEMA,
    }
    feature_id = f"{manifest['run_id']}_{attempt_id}_{feature_config_id}"
    destination = filesystem_path(
        (
            Path(context["attempt_dir"])
            / "derived"
            / "run_features"
            / feature_config_id
        ).absolute()
    )
    context["prior_exists"] = destination.exists()
    base = destination.parent
    if destination.exists():
        try:
            result = verify_ordinary_run_features(
                destination,
                expected_run_id=manifest["run_id"],
                expected_attempt_id=attempt_id,
                expected_config_id=feature_config_id,
            )
            # Features saved before the: B follow-on carry legacy Run cells that still
            # average the not-evaluable SD epoch (no ``run_cells`` record) rebuild them.
            if not context.get("regenerate") and result["manifest"].get(
                LEGACY_RUN_CELLS_KEY
            ) == legacy_run_cells_manifest_block() and result["manifest"].get(
                "source_identity"
            ) == {
                "extraction_id": manifest["extraction_id"],
                "raw_checksums": manifest["source"]["raw_checksums"],
                "extraction_manifest_sha256": extraction_digest,
                "feature_config_id": feature_config_id,
                "feature_config_version": str(context["feature_config_version"]),
            }:
                return {
                    "run_feature_id": feature_id,
                    "path": str(lexical_path(destination)),
                    "manifest": result["manifest"],
                    "outcome": "existing",
                }
            del result
        except AnalysisError:
            pass

    _emit(progress, "run_features_started", run_id=manifest["run_id"])
    epochs = verified_run["epochs"]
    values = {
        "wireless": _array(root, "live_values_uv.f64.npy"),
        "sd": _array(root, "sd_values_uv.f64.npy"),
    }
    maps = {
        "wireless": _array(root, "live_source_map.v1.npy"),
        "sd": _array(root, "sd_source_map.v1.npy"),
    }
    filtered_spans: dict[tuple[str, str], np.ndarray] = {}
    continuous_source_evidence: list[dict] = []
    for stream in STREAMS:
        sample_rate = 125 if stream == "wireless" else 250
        continuous_input = np.ascontiguousarray(values[stream].T, dtype="<f8")
        source_indices = np.asarray(maps[stream]["persisted_row_index"], dtype=np.int64)
        source_digest = array_digest(continuous_input)
        for pipeline in PIPELINES:
            filtered = filter_continuous(
                continuous_input,
                sample_rate,
                pipeline,
                source_indices=source_indices,
            )
            filtered_spans[(stream, pipeline)] = filtered
            continuous_source_evidence.append({
                "schema_version": "continuous_processing_source.v1",
                "stream": stream,
                "pipeline": pipeline,
                "sample_rate_hz": sample_rate,
                "source_span_shape": list(continuous_input.shape),
                "source_span_digest": source_digest,
                "source_index_bounds": [int(source_indices[0]), int(source_indices[-1]) + 1],
                "source_index_continuity": "verified_consecutive",
                "filter_call_count": 1,
                "filtered_span_digest": array_digest(filtered),
                "persisted_filtered_copy": False,
            })
    component_registry = build_component_registry()
    components = component_registry["components"]

    analysis_ready_power = np.full((96, 2, len(ANALYSIS_READY_PIPELINES), 2, 16), np.nan, dtype="<f8")
    analysis_ready_db = np.full((96, 2, len(ANALYSIS_READY_PIPELINES), 2), np.nan, dtype="<f8")
    analysis_ready_available = np.zeros((96, 2, len(ANALYSIS_READY_PIPELINES), 2), dtype="u1")

    epoch_psd = np.full((96, 2, len(PIPELINES), 16, 501), np.nan, dtype="<f8")
    epoch_psd_available = np.zeros((96, 2, len(PIPELINES), 501), dtype="u1")
    component_power = np.full((96, 2, len(PIPELINES), 12, 16), np.nan, dtype="<f8")
    component_db = np.full((96, 2, len(PIPELINES), 12), np.nan, dtype="<f8")
    component_available = np.zeros((96, 2, len(PIPELINES), 12), dtype="u1")

    issues: list[dict] = []
    geometry: list[dict] = []
    processing_evidence: list[dict] = []
    timing: list[dict] = []

    for epoch in epochs:
        index = int(epoch["sequence_index"])
        boundary = (epoch.get("live") or {}).get("boundary_times") or []
        timing.append(
            {
                "schema_version": "run_feature_timing.v1",
                "run_id": manifest["run_id"],
                "sequence_index": index,
                "epoch_identity": f'{manifest["run_id"]}:epoch:{index:02d}',
                "condition_hz": int(epoch["condition_hz"]),
                "retained_start_host_time": boundary[0]
                if len(boundary) == 2
                else None,
                "retained_end_host_time": boundary[1]
                if len(boundary) == 2
                else None,
                "retained_midpoint_host_time": (boundary[0] + boundary[1]) / 2
                if len(boundary) == 2
                else None,
                "clock_domain_identity": epoch.get("host_clock_domain"),
                "time_evidence_references": epoch.get("evidence_references") or [],
            }
        )
        for stream_index, stream in enumerate(STREAMS):
            source = "live" if stream == "wireless" else "sd"
            source_row = epoch.get(source) or {}
            offsets = source_row.get("offsets") or [0, 0, 0]
            start, stop = int(offsets[0]), int(offsets[1])
            epoch_values = np.asarray(values[stream][start:stop], dtype="<f8")
            epoch_map = maps[stream][start:stop]
            valid, local_issues = _structurally_valid(epoch_values, epoch_map)
            if not valid:
                for code in local_issues:
                    issues.append(
                        {
                            "schema_version": "run_feature_issue.v1",
                            "sequence_index": index,
                            "stream": stream,
                            "issue_code": code,
                        }
                    )
                continue

            sample_rate = 125 if len(epoch_values) == 1250 else 250
            input_array = np.ascontiguousarray(epoch_values.T, dtype="<f8")
            input_sha256 = array_digest(input_array)
            for pipeline_index, pipeline in enumerate(PIPELINES):
                try:
                    processed = slice_retained_epoch(
                        filtered_spans[(stream, pipeline)], sample_rate, start, stop
                    )
                    output_sha256 = array_digest(processed)
                    welch = welch_density(processed, sample_rate)
                    frequencies = welch["frequencies_hz"]
                    density = welch["psd_uv2_per_hz"]
                    frequency_count = len(frequencies)
                    if not np.array_equal(
                        frequencies, FREQUENCIES_HZ[:frequency_count]
                    ):
                        raise ValueError("PSD frequency vector is not the frozen grid")
                    epoch_psd[
                        index,
                        stream_index,
                        pipeline_index,
                        :,
                        :frequency_count,
                    ] = density
                    epoch_psd_available[
                        index, stream_index, pipeline_index, :frequency_count
                    ] = 1
                    processing_evidence.append(
                        {
                            "schema_version": "continuous_epoch_processing_evidence.v2",
                            "sequence_index": index,
                            "epoch_identity": f'{manifest["run_id"]}:epoch:{index:02d}',
                            "stream": stream,
                            "pipeline": pipeline,
                            "sample_rate_hz": sample_rate,
                            "channel_order": list(CHANNELS),
                            "input_shape": list(input_array.shape),
                            "input_dtype": input_array.dtype.str,
                            "input_digest": input_sha256,
                            "continuous_filter_source_digest": next(
                                row["source_span_digest"]
                                for row in continuous_source_evidence
                                if row["stream"] == stream and row["pipeline"] == pipeline
                            ),
                            "retained_epoch_pointer": [start, stop],
                            "crop_each_edge_seconds": 0,
                            "output_shape": list(processed.shape),
                            "output_dtype": processed.dtype.str,
                            "output_digest": output_sha256,
                            "operation_order": (
                                identity["policy_snapshot"]["processing"]["raw"]["operation_order"]
                                if pipeline == "raw"
                                else identity["policy_snapshot"]["processing"]["scipy"][
                                    "pipelines"
                                ][pipeline]["operation_order"]
                            ),
                        }
                    )

                    density_digest = array_digest(density)
                    for component_index, component in enumerate(components):
                        target = float(component["aliases_hz"][stream])
                        result = integrate_target_window(
                            density, frequencies, target
                        )
                        channel_power = result["bandpower_uv2"]
                        component_power[
                            index,
                            stream_index,
                            pipeline_index,
                            component_index,
                        ] = channel_power
                        component_db[
                            index,
                            stream_index,
                            pipeline_index,
                            component_index,
                        ] = whole_head_db(channel_power)
                        component_available[
                            index,
                            stream_index,
                            pipeline_index,
                            component_index,
                        ] = 1
                        geometry.append(
                            {
                                "schema_version": "target_integration_evidence.v2",
                                "sequence_index": index,
                                "stream": stream,
                                "pipeline": pipeline,
                                "component_id": component["component_id"],
                                "target_hz": target,
                                "source_epoch_psd_digest": density_digest,
                                "source_epoch_psd_array_coordinate": [
                                    index,
                                    stream_index,
                                    pipeline_index,
                                ],
                                "target_power_array_coordinate": [
                                    index,
                                    stream_index,
                                    pipeline_index,
                                    component_index,
                                ],
                                "total_covered_width_hz": result[
                                    "total_covered_width_hz"
                                ],
                                "contributing_cells": [
                                    {
                                        key: cell[key]
                                        for key in (
                                            "bin_index",
                                            "bin_center_hz",
                                            "cell_left_hz",
                                            "cell_right_hz",
                                            "overlap_width_hz",
                                        )
                                    }
                                    for cell in result["contributions"]
                                ],
                            }
                        )

                    analysis_ready_index = _ANALYSIS_READY_CANONICAL.get(pipeline)
                    if analysis_ready_index is not None:
                        for target_index, target in enumerate(TARGETS):
                            result = integrate_target_window(
                                density, frequencies, target
                            )
                            channel_power = result["bandpower_uv2"]
                            analysis_ready_power[
                                index,
                                stream_index,
                                analysis_ready_index,
                                target_index,
                            ] = channel_power
                            analysis_ready_db[
                                index,
                                stream_index,
                                analysis_ready_index,
                                target_index,
                            ] = whole_head_db(channel_power)
                            analysis_ready_available[
                                index,
                                stream_index,
                                analysis_ready_index,
                                target_index,
                            ] = 1
                except (AnalysisError, RuntimeError, ValueError) as exc:
                    code = (
                        exc.code
                        if isinstance(exc, AnalysisError)
                        else "signal_processing_contract_failure"
                    )
                    issues.append(
                        {
                            "schema_version": "run_feature_issue.v1",
                            "sequence_index": index,
                            "stream": stream,
                            "pipeline": pipeline,
                            "issue_code": code,
                            "message": str(exc),
                        }
                    )

    spectra = aggregate_run_spectra(epochs, epoch_psd, epoch_psd_available)
    run_psd = spectra["run_psd_linear_uv2_per_hz"]
    run_psd_db = spectra["run_psd_db"]
    run_psd_available = spectra["run_psd_availability_mask"]
    run_psd_epoch_count = spectra["run_psd_epoch_count"]
    sd_spectrum_exclusion = spectra["sd_run_spectrum_exclusion"]

    run_cells = build_legacy_run_cells(
        epochs,
        analysis_ready_power,
        analysis_ready_available,
        sd_spectrum_exclusion,
    )

    staging = base / f".tmp-{feature_config_id}-{uuid.uuid4().hex[:10]}"
    try:
        staging.mkdir(parents=True, exist_ok=False)
        arrays = {
            "frequency_hz": (
                "frequency_hz.f64.npy",
                FREQUENCIES_HZ,
            ),
            "epoch_psd_uv2_per_hz": (
                "epoch_psd_uv2_per_hz.f64.npy",
                epoch_psd,
            ),
            "epoch_psd_availability_mask": (
                "epoch_psd_availability_mask.u8.npy",
                epoch_psd_available,
            ),
            "component_target_power_uv2": (
                "component_target_power_uv2.f64.npy",
                component_power,
            ),
            "component_whole_head_power_db": (
                "component_whole_head_power_db.f64.npy",
                component_db,
            ),
            "component_availability_mask": (
                "component_availability_mask.u8.npy",
                component_available,
            ),
            "run_psd_linear_uv2_per_hz": (
                "run_psd_linear_uv2_per_hz.f64.npy",
                run_psd,
            ),
            "run_psd_db": ("run_psd_db.f64.npy", run_psd_db),
            "run_psd_availability_mask": (
                "run_psd_availability_mask.u8.npy",
                run_psd_available,
            ),
            "run_psd_epoch_count": (
                "run_psd_epoch_count.u8.npy",
                run_psd_epoch_count,
            ),
            "channel_target_power_uv2": (
                "channel_target_power_uv2.f64.npy",
                analysis_ready_power,
            ),
            "whole_head_power_db": (
                "whole_head_power_db.f64.npy",
                analysis_ready_db,
            ),
            "primary_availability_mask": (
                "primary_availability_mask.u8.npy",
                analysis_ready_available,
            ),
        }
        metadata = {
            name: write_array(staging / "arrays" / filename, array)
            for name, (filename, array) in arrays.items()
        }
        for item in metadata.values():
            item["path"] = Path(item["path"]).relative_to(staging).as_posix()
            item.pop("byte_sha256", None)

        feature_manifest = {
            "schema_version": ORDINARY_RUN_FEATURE_SCHEMA,
            "run_feature_id": feature_id,
            "run_feature_identity": identity,
            "experiment_id": "experiment1.v1",
            "run_id": manifest["run_id"],
            "attempt_id": attempt_id,
            "scientific_purpose": manifest["scientific_purpose"],
            "allocation_slot_ref": manifest["allocation_slot_ref"],
            "allocation_slot_entry_digest": manifest[
                "allocation_slot_entry_digest"
            ],
            "required_report_markings": manifest.get("required_report_markings")
            or [],
            "source_run_extraction": {
                "extraction_id": manifest["extraction_id"],
                "manifest_ref": "../../extraction/"
                + str(manifest["configuration"]["extraction_config_id"])
                + "/extraction_manifest.json",
                "raw_checksums": manifest["source"]["raw_checksums"],
                "manifest_sha256": extraction_digest,
            },
            "array_metadata": metadata,
            "dimensions": {
                "epoch": 96,
                "stream": list(STREAMS),
                "pipeline": list(PIPELINES),
                "condition_hz": list(CONDITIONS),
                "component_id": [
                    component["component_id"] for component in components
                ],
                "channel": list(CHANNELS),
                "frequency_hz": {
                    "array": "frequency_hz",
                    "spacing": 0.25,
                    "count": 501,
                    "path_nyquist_hz": {
                        path: sample_rate / 2.0
                        for path, sample_rate in PATHS.items()
                    },
                },
                "analysis_ready_export": {
                    "pipeline": list(ANALYSIS_READY_PIPELINES),
                    "target_hz": list(TARGETS),
                },
            },
            "montage": {
                "identity": "openbci_cyton_daisy_primary_channels.v1",
                "channel_order": list(CHANNELS),
                "reference": "source_epoch_reference_unchanged",
                "repair_allowed": False,
            },
            "component_registry_digest": component_registry["registry_digest"],
            # F (pm256): the declared display-rate record the components were built at.
            "declared_display_rates": dict(component_registry["declared_display_rates"]),
            "processing_evidence": {
                "path": "processing_evidence.v1.jsonl",
                "record_count": len(processing_evidence),
                "same_input_digest_across_pipelines_required": True,
                "continuous_source_path": "continuous_processing_sources.v1.jsonl",
                "continuous_source_record_count": len(continuous_source_evidence),
                "filter_call_structure": "once_per_stream_pipeline_then_epoch_pointer_slice",
                "input_output_contract": identity["policy_snapshot"]["processing"],
            },
            "run_aggregation": identity["policy_snapshot"]["full_spectrum"],
            SD_RUN_SPECTRUM_EXCLUSION_KEY: sd_spectrum_exclusion,
            LEGACY_RUN_CELLS_KEY: legacy_run_cells_manifest_block(),
            "primary_available_count": int(np.sum(analysis_ready_available)),
            "created_at": publication_timestamp,
        }
        feature_manifest.update(
            {
                    "source_identity": {
                        "extraction_id": manifest["extraction_id"],
                        "raw_checksums": manifest["source"]["raw_checksums"],
                        "extraction_manifest_sha256": extraction_digest,
                        "feature_config_id": feature_config_id,
                        "feature_config_version": str(
                            context["feature_config_version"]
                        ),
                    },
                    "feature_configuration": {
                        "id": feature_config_id,
                        "version": str(context["feature_config_version"]),
                    },
                    "processing_policies": {
                        "processing": PROCESSING_POLICY_ID,
                        "welch": WELCH_POLICY_ID,
                        "target": TARGET_POLICY_ID,
                    },
                    "git_commit": git_provenance().get("commit", "not_recorded"),
                    "dependency_versions": dependency_snapshot(),
                    "epoch_ordering": list(range(96)),
                    "conditions": list(CONDITIONS),
                    "availability_masks": [
                        "epoch_psd_availability_mask",
                        "component_availability_mask",
                        "run_psd_availability_mask",
                        "primary_availability_mask",
                    ],
                    "output_files": [
                        {
                            "role": name,
                            "relative_path": item["path"],
                            "shape": item["shape"],
                            "dtype": item["dtype"],
                        }
                        for name, item in metadata.items()
                    ],
                    "warnings": [],
                    "errors": issues,
            }
        )
        feature_manifest.pop("publication_id", None)
        write_json(staging / ORDINARY_RUN_FEATURE_FILENAME, feature_manifest)
        write_json(
            staging / "run_feature_policy_snapshot.v2.json",
            identity["policy_snapshot"],
        )
        write_json(
            staging / "component_control_registry.v1.json", component_registry
        )
        write_jsonl(staging / "timing_evidence.v1.jsonl", timing)
        write_jsonl(
            staging / "target_integration_evidence.v2.jsonl", geometry
        )
        write_jsonl(
            staging / "processing_evidence.v1.jsonl", processing_evidence
        )
        write_jsonl(
            staging / "continuous_processing_sources.v1.jsonl",
            continuous_source_evidence,
        )
        write_jsonl(staging / LEGACY_RUN_CELLS_FILENAME, run_cells)
        write_jsonl(staging / "feature_issues.v1.jsonl", issues)
        verify_ordinary_run_features(
            staging,
            expected_run_id=manifest["run_id"],
            expected_attempt_id=attempt_id,
            expected_config_id=feature_config_id,
        )
        backup = base / f".old-{feature_config_id}-{uuid.uuid4().hex[:10]}"
        if destination.exists():
            os.replace(destination, backup)
        try:
            os.replace(staging, destination)
        except Exception:
            if backup.exists() and not destination.exists():
                os.replace(backup, destination)
            raise
        shutil.rmtree(backup, ignore_errors=True)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    _emit(
        progress,
        "run_features_complete",
        run_id=manifest["run_id"],
        run_feature_id=feature_id,
    )
    return {
        "run_feature_id": feature_id,
        "path": str(lexical_path(destination)),
        "manifest": feature_manifest,
        "outcome": "regenerated" if context.get("prior_exists") else "created",
    }


def _load_expected_arrays(
    publication: Path,
    manifest: dict,
    expected: dict[str, tuple[tuple[int, ...], np.dtype]],
) -> dict[str, np.ndarray]:
    arrays = {}
    for name, (shape, dtype) in expected.items():
        item = manifest.get("array_metadata", {}).get(name) or {}
        path = publication / item.get("path", "missing")
        try:
            array = np.load(path, allow_pickle=False, mmap_mode="r")
        except (OSError, ValueError) as exc:
            raise AnalysisError(
                "existing_analysis_corrupt", f"Cannot load {name}"
            ) from exc
        if array.dtype.hasobject or array.shape != shape or array.dtype != dtype:
            raise AnalysisError(
                "existing_analysis_corrupt",
                f"Invalid array contract for {name}",
            )
        arrays[name] = array
    return arrays


def verify_ordinary_run_features(
    root: str | Path,
    *,
    expected_run_id: str | None = None,
    expected_attempt_id: str | None = None,
    expected_config_id: str | None = None,
) -> dict:
    publication = filesystem_path(Path(root).absolute())
    try:
        manifest = json.loads(
            (publication / ORDINARY_RUN_FEATURE_FILENAME).read_text(
                encoding="utf-8"
            )
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AnalysisError(
            "existing_analysis_corrupt",
            "Ordinary Run-feature manifest is unavailable",
        ) from exc
    configuration = manifest.get("feature_configuration") or {}
    if (
        manifest.get("schema_version") != ORDINARY_RUN_FEATURE_SCHEMA
        or (expected_run_id and manifest.get("run_id") != expected_run_id)
        or (
            expected_attempt_id
            and manifest.get("attempt_id") != expected_attempt_id
        )
        or (
            expected_config_id
            and configuration.get("id") != expected_config_id
        )
    ):
        raise AnalysisError(
            "scientific_feature_authority_invalid",
            "Ordinary Run-feature identity is invalid",
        )
    arrays = _verify_v2_arrays(publication, manifest)
    verify_legacy_run_cells(publication, manifest)
    return {"root": publication, "manifest": manifest, "arrays": arrays}


def build_ordinary_run_features(
    extraction: dict,
    data_root: str | Path,
    progress: ProgressCallback | None = None,
    *,
    feature_config_id: str = DEFAULT_FEATURE_CONFIG_ID,
    feature_config_version: str = "1",
    regenerate: bool = False,
) -> OrdinaryRunFeatureRef:
    """Build regenerable features from one verified ordinary extraction."""

    from eeg.extraction.ordinary import (
        ORDINARY_EXTRACTION_SCHEMA,
        verify_ordinary_run_extraction,
    )

    if Path(feature_config_id).name != feature_config_id:
        raise AnalysisError(
            "unsupported_analysis_policy", "Feature configuration ID is unsafe"
        )
    source_manifest = extraction.get("manifest") or {}
    if source_manifest.get("schema_version") != ORDINARY_EXTRACTION_SCHEMA:
        raise AnalysisError(
            "scientific_feature_authority_invalid",
            "Ordinary feature generation requires an explicit ordinary extraction",
        )
    verified = verify_ordinary_run_extraction(
        extraction["root"],
        expected_run_id=source_manifest["source"]["run_id"],
        expected_attempt_id=source_manifest["source"]["attempt_id"],
        expected_config_id=source_manifest["configuration"][
            "extraction_config_id"
        ],
    )
    verified["manifest"] = source_manifest
    attempt_dir = Path(extraction["root"]).parents[2]
    result = build_run_features(
        verified,
        data_root,
        progress,
        ordinary_context={
            "attempt_id": source_manifest["source"]["attempt_id"],
            "attempt_dir": attempt_dir,
            "feature_config_id": feature_config_id,
            "feature_config_version": feature_config_version,
            "regenerate": bool(regenerate),
        },
    )
    return OrdinaryRunFeatureRef(
        result["run_feature_id"],
        source_manifest["run_id"],
        source_manifest["source"]["attempt_id"],
        result["path"],
        feature_config_id,
        result["outcome"],
    )


def _verify_v2_arrays(publication: Path, manifest: dict) -> dict[str, np.ndarray]:
    expected = {
        "frequency_hz": ((501,), np.dtype("<f8")),
        "epoch_psd_uv2_per_hz": ((96, 2, len(PIPELINES), 16, 501), np.dtype("<f8")),
        "epoch_psd_availability_mask": ((96, 2, len(PIPELINES), 501), np.dtype("u1")),
        "component_target_power_uv2": ((96, 2, len(PIPELINES), 12, 16), np.dtype("<f8")),
        "component_whole_head_power_db": ((96, 2, len(PIPELINES), 12), np.dtype("<f8")),
        "component_availability_mask": ((96, 2, len(PIPELINES), 12), np.dtype("u1")),
        "run_psd_linear_uv2_per_hz": ((2, len(PIPELINES), 4, 16, 501), np.dtype("<f8")),
        "run_psd_db": ((2, len(PIPELINES), 4, 16, 501), np.dtype("<f8")),
        "run_psd_availability_mask": ((2, len(PIPELINES), 4, 501), np.dtype("u1")),
        "run_psd_epoch_count": ((2, len(PIPELINES), 4, 501), np.dtype("u1")),
        "channel_target_power_uv2": ((96, 2, len(ANALYSIS_READY_PIPELINES), 2, 16), np.dtype("<f8")),
        "whole_head_power_db": ((96, 2, len(ANALYSIS_READY_PIPELINES), 2), np.dtype("<f8")),
        "primary_availability_mask": ((96, 2, len(ANALYSIS_READY_PIPELINES), 2), np.dtype("u1")),
    }
    arrays = _load_expected_arrays(publication, manifest, expected)
    if not np.array_equal(arrays["frequency_hz"], FREQUENCIES_HZ):
        raise AnalysisError(
            "existing_analysis_corrupt", "Frequency vector is not the frozen grid"
        )
    for name in (
        "epoch_psd_availability_mask",
        "component_availability_mask",
        "run_psd_availability_mask",
        "primary_availability_mask",
    ):
        if not np.all(np.isin(arrays[name], [0, 1])):
            raise AnalysisError(
                "existing_analysis_corrupt", f"{name} is not a binary mask"
            )
    epoch_mask = arrays["epoch_psd_availability_mask"].astype(bool)[
        :, :, :, None, :
    ]
    if np.any(epoch_mask & ~np.isfinite(arrays["epoch_psd_uv2_per_hz"])):
        raise AnalysisError(
            "existing_analysis_corrupt",
            "Available epoch spectrum contains nonfinite values",
        )
    if np.any(~epoch_mask & ~np.isnan(arrays["epoch_psd_uv2_per_hz"])):
        raise AnalysisError(
            "existing_analysis_corrupt",
            "Unavailable epoch spectrum is not represented by NaN",
        )
    component_mask = arrays["component_availability_mask"].astype(bool)[
        :, :, :, :, None
    ]
    if np.any(
        component_mask & ~np.isfinite(arrays["component_target_power_uv2"])
    ):
        raise AnalysisError(
            "existing_analysis_corrupt",
            "Available component power contains nonfinite values",
        )
    run_mask = arrays["run_psd_availability_mask"].astype(bool)[
        :, :, :, None, :
    ]
    if np.any(run_mask & ~np.isfinite(arrays["run_psd_linear_uv2_per_hz"])):
        raise AnalysisError(
            "existing_analysis_corrupt",
            "Available Run spectrum contains nonfinite values",
        )
    if np.any(~run_mask & ~np.isnan(arrays["run_psd_linear_uv2_per_hz"])):
        raise AnalysisError(
            "existing_analysis_corrupt",
            "Unavailable Run spectrum is not represented by NaN",
        )
    # B: an SD condition may average 23 epochs when its exclusion record says
    # left one not-evaluable epoch out; every other cell needs all 24.
    expected_counts, spectrum_allowed = expected_run_spectrum_epoch_counts(
        manifest.get(SD_RUN_SPECTRUM_EXCLUSION_KEY)
    )
    expected_run_mask = (
        arrays["run_psd_epoch_count"]
        == expected_counts[:, None, :, None]
    ) & spectrum_allowed[:, None, :, None]
    if not np.array_equal(
        arrays["run_psd_availability_mask"].astype(bool), expected_run_mask
    ):
        raise AnalysisError(
            "existing_analysis_corrupt",
            "Run spectrum mask is inconsistent with its epoch counts",
        )
    if np.any(
        arrays["epoch_psd_availability_mask"][:, 0, :, 251:] != 0
    ):
        raise AnalysisError(
            "existing_analysis_corrupt",
            "Wireless spectrum exposes bins above its 62.5 Hz Nyquist",
        )
    registry_path = publication / "component_control_registry.v1.json"
    try:
        component_registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AnalysisError(
            "existing_analysis_corrupt", "Component registry is unavailable"
        ) from exc
    digest = component_registry.get("registry_digest")
    registry_input = dict(component_registry)
    registry_input.pop("registry_digest", None)
    if (
        digest != canonical_json_sha256(registry_input)
        or digest != manifest.get("component_registry_digest")
    ):
        raise AnalysisError(
            "existing_analysis_corrupt", "Component registry digest is inconsistent"
        )
    declared_binding = manifest.get("declared_display_rates")
    if declared_binding is not None and declared_binding != component_registry.get(
        "declared_display_rates"
    ):
        raise AnalysisError(
            "existing_analysis_corrupt",
            "Run features name a declared display-rate record their registry does not carry",
        )
    evidence_path = publication / "processing_evidence.v1.jsonl"
    try:
        evidence = [
            json.loads(line)
            for line in evidence_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AnalysisError(
            "existing_analysis_corrupt", "Processing evidence is unavailable"
        ) from exc
    expected_count = int(
        (manifest.get("processing_evidence") or {}).get("record_count", -1)
    )
    if len(evidence) != expected_count:
        raise AnalysisError(
            "existing_analysis_corrupt", "Processing evidence count is inconsistent"
        )
    groups: dict[tuple[int, str], list[dict]] = {}
    for row in evidence:
        groups.setdefault(
            (int(row["sequence_index"]), str(row["stream"])), []
        ).append(row)
    for rows in groups.values():
        if (
            len(rows) != len(PIPELINES)
            or {row["pipeline"] for row in rows} != set(PIPELINES)
            or len({row["input_digest"] for row in rows}) != 1
        ):
            raise AnalysisError(
                "existing_analysis_corrupt",
                "The D-79 data forms did not receive one identical epoch input",
            )
    return arrays
