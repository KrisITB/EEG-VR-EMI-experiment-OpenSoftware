"""Ordinary, regenerable extraction for current Experiment 1 attempts.

This module accepts only the current simple-manifest source format and never writes
seals, artifact inventories, registry entries, or content-addressed IDs.
"""

from __future__ import annotations

import json
import math
import os
import platform
import shutil
import subprocess
import sys
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from eeg import main_test_mode
from eeg.acquisition.recording_integrity import build_sd_integrity_artifacts
from eeg.acquisition.run_artifacts import resolve_run_artifacts
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.timing import FILTER_ISOLATION_CONTEXT_S
from eeg.contracts.path_authority import filesystem_path, lexical_path
from eeg.evidence.bundle_finalization import RunBundleFinalizer
from eeg.research_provenance import (
    RUN_MANIFEST_SCHEMA,
    ResearchProvenanceError,
    ResearchProvenanceStore,
    validate_qc_record,
    verify_raw_inventory,
)

from .boundaries import match_boundaries
from .completeness import summarize
from .context_authority import MATCH_ABSENT_BY_CAMPAIGN, frozen_context_match
from .contracts import (
    ENGINE_ID,
    ExtractionError,
    OrdinaryRunExtractionRef,
    ProgressCallback,
    RunExtractionConfig,
)
from .integrity import read_live, read_sd
from .feasibility import (
    filter_isolation_guards as _filter_isolation_guards,
    prepare_run_slices,
    require_sd_stretch_selection,
    validate_continuous_source_map as _validate_continuous_source_map,
    validate_filter_isolation_guard as _validate_filter_isolation_guard,
)
from .host_placement import (
    LEGACY_PLACEMENT_REFUSED_ERROR,
    PLACEMENT_BASIS_LEGACY,
    PLACEMENT_POLICY_ID,
)
from .sd_corrupt_rows import (
    DETECTOR_CONSTANTS,
    DETECTOR_ID as SD_REPAIR_DETECTOR_ID,
    KNOWN_MISSES,
    NOT_EVALUABLE_CODE,
    REPAIR_METHOD,
)
from .sd_selection import normalize_fit
from .slice_policy import (
    LIVE_OVERLAP_BASIS,
    SLICE_POLICY_ID,
)


ORDINARY_EXTRACTION_SCHEMA = "experiment1_continuous_run_extraction_manifest.v2"
ORDINARY_EXTRACTION_FILENAME = "extraction_manifest.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _emit(progress: ProgressCallback | None, stage: str, **details) -> None:
    if progress is not None:
        progress({"type": "extraction_progress", "stage": stage, **details})


def _safe_label(value: str, field: str) -> str:
    text = str(value)
    if not text or Path(text).name != text or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for ch in text):
        raise ExtractionError("unsupported_input_contract", f"{field} must be one safe path label")
    return text


def _git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parents[2],
            check=True,
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "not_recorded"


def _json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExtractionError("source_artifact_mismatch", f"Cannot read {path.name}") from exc


def _jsonl(path: Path) -> list[dict]:
    try:
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExtractionError("source_artifact_mismatch", f"Cannot read {path.name}") from exc


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n" for row in rows), encoding="utf-8")


def _write_array(path: Path, value: np.ndarray, *, role: str) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    array = np.ascontiguousarray(value)
    with path.open("wb") as handle:
        np.save(handle, array, allow_pickle=False)
    return {
        "role": role,
        "relative_path": path.parent.name + "/" + path.name,
        "shape": list(array.shape),
        "dtype": array.dtype.str,
    }


def _raw_by_role(attempt: Path, manifest: dict, role: str) -> list[Path]:
    return [
        attempt / item["relative_path"]
        for item in manifest["operational_metadata"]["raw_files"]
        if item["role"] == role
    ]


def _expected_epochs(manifest: dict, semantic_path: Path, condition_path: Path) -> list[dict]:
    identity = manifest["scientific_identity"]
    sequence = [int(value) for value in identity["condition_sequence"]]
    semantics = _jsonl(semantic_path)
    onset = {
        int(row["sequence_index"]): row
        for row in semantics
        if row.get("frame_type") == "CONDITION_ONSET"
        and str(row.get("sequence_index", "")).lstrip("-").isdigit()
    }
    host_starts = {
        int(row["sequence_index"]): row
        for row in _jsonl(condition_path)
        if row.get("event_type") == "CONDITION_START"
        and str(row.get("sequence_index", "")).lstrip("-").isdigit()
    }
    if len(sequence) != 96 or Counter(sequence) != Counter({72: 24, 80: 24, 90: 24, 120: 24}):
        raise ExtractionError("unsupported_input_contract", "Run manifest does not contain the frozen 96-epoch design")
    if set(onset) != set(range(96)):
        raise ExtractionError("source_artifact_mismatch", "Semantic evidence does not identify every planned epoch")
    epochs = []
    for index, rate in enumerate(sequence):
        row = onset[index]
        observed_rate = row.get("condition_hz", row.get("rate_hz"))
        if observed_rate is not None and int(observed_rate) != rate:
            raise ExtractionError("source_artifact_mismatch", "Semantic evidence and frozen condition order disagree")
        permutation = index // 4 + 1
        epochs.append({
            "sequence_index": index,
            "condition_hz": rate,
            "condition_id": str(row.get("condition_id") or (host_starts.get(index) or {}).get("condition_id") or ""),
            "permutation_index": permutation,
            "permutation_pair_index": (permutation + 1) // 2,
            "position_in_permutation": index % 4 + 1,
            "reversal_pair_id": identity["reversal_pair_id"],
            "reversal_role": identity["reversal_role"],
            "refresh_revision": row.get("refresh_revision"),
        })
    return epochs


def _alignment(attempt: Path, sd_path: Path, staging: Path) -> dict:
    """Run the established Phase 4B calculation from the exact ordinary Run."""

    del staging  # Retained for the established injectable test boundary.
    experiment_root = next(
        (parent for parent in attempt.parents if parent.name == "experiment1"),
        None,
    )
    if experiment_root is None:
        raise ExtractionError("source_artifact_mismatch", "Ordinary attempt root is invalid")
    phase4b = RunBundleFinalizer(experiment_root.parent)._phase4b_result(attempt, sd_path)
    require_sd_stretch_selection(phase4b)
    return phase4b


def _accepted_entry(store: ResearchProvenanceStore, run_id: str, attempt_id: str, purpose: str) -> dict | None:
    if purpose != "MAIN_EXPERIMENT":
        return None
    entry = store.accepted_index(trust_unchanged_files=False)["accepted"].get(run_id)
    if not entry or entry.get("attempt_id") != attempt_id:
        raise ExtractionError("attempt_not_accepted", "Main extraction requires the exact server-accepted attempt")
    return entry


def _source_identity(manifest: dict, raw: list[dict], config: RunExtractionConfig) -> dict:
    identity = manifest["scientific_identity"]
    return {
        "run_id": identity["run_id"],
        "attempt_id": identity["attempt_id"],
        "raw_checksums": [
            {"relative_path": row["relative_path"], "byte_size": row["byte_size"], "sha256": row["sha256"]}
            for row in raw
        ],
        "extraction_config_id": config.effective_extraction_config_id,
        "extraction_config_version": config.extraction_config_version,
        "slice_placement": {
            "policy": PLACEMENT_POLICY_ID,
            "basis": config.placement_basis,
            "latency_allowance_ms": float(config.latency_allowance_ms),
        },
    }


def _refuse_legacy_placement(config: RunExtractionConfig, identity: dict) -> None:
    """the live-clock placement is not allowed on Main or technical-validation recordings."""

    if config.placement_basis == PLACEMENT_BASIS_LEGACY and identity["purpose"] in {"MAIN_EXPERIMENT", "TECHNICAL_VALIDATION"}:
        raise ExtractionError(
            LEGACY_PLACEMENT_REFUSED_ERROR,
            "The pre-D-98 live-clock slice placement is refused for Main and technical-validation recordings (D-98): "
            "their slices are placed from the marker send times",
        )


def verify_ordinary_run_extraction(
    root: str | Path,
    *,
    expected_run_id: str | None = None,
    expected_attempt_id: str | None = None,
    expected_config_id: str | None = None,
    expected_purpose: str | None = None,
    expected_context_id: str | None = None,
) -> dict:
    publication = filesystem_path(Path(root).absolute())
    manifest = _json(publication / ORDINARY_EXTRACTION_FILENAME)
    if manifest.get("schema_version") != ORDINARY_EXTRACTION_SCHEMA:
        raise ExtractionError("existing_extraction_corrupt", "Ordinary extraction schema is invalid")
    source = manifest.get("source") or {}
    configuration = manifest.get("configuration") or {}
    if expected_run_id and source.get("run_id") != expected_run_id:
        raise ExtractionError("identity_conflict", "Extraction Run identity mismatch")
    if expected_attempt_id and source.get("attempt_id") != expected_attempt_id:
        raise ExtractionError("identity_conflict", "Extraction attempt identity mismatch")
    if expected_config_id and configuration.get("extraction_config_id") != expected_config_id:
        raise ExtractionError("identity_conflict", "Extraction configuration mismatch")
    if expected_purpose and source.get("purpose") != expected_purpose:
        raise ExtractionError("purpose_firewall", "Extraction purpose mismatch")
    if expected_context_id and source.get("context_id") != expected_context_id:
        raise ExtractionError("identity_conflict", "Extraction campaign context mismatch")
    epochs = _jsonl(publication / "epoch_index.jsonl")
    qc = _jsonl(publication / "epoch_qc.jsonl")
    guards = [
        _validate_filter_isolation_guard(row)
        for row in _jsonl(publication / "filter_isolation_guards.v1.jsonl")
    ]
    if len(epochs) != 96 or len(qc) != 96 or [int(row.get("sequence_index", -1)) for row in epochs] != list(range(96)):
        raise ExtractionError("existing_extraction_corrupt", "Extraction does not contain the exact ordered 96 epochs")
    if Counter(int(row["condition_hz"]) for row in epochs) != Counter({72: 24, 80: 24, 90: 24, 120: 24}):
        raise ExtractionError("existing_extraction_corrupt", "Extraction condition inventory is invalid")
    if len(guards) != 96 or [int(row.get("sequence_index", -1)) for row in guards] != list(range(96)):
        raise ExtractionError("existing_extraction_corrupt", "Filter-isolation guard evidence is incomplete")
    arrays = {}
    for item in manifest.get("output_files") or []:
        if "shape" not in item:
            continue
        path = publication / item["relative_path"]
        try:
            array = np.load(path, allow_pickle=False, mmap_mode="r")
        except (OSError, ValueError) as exc:
            raise ExtractionError("existing_extraction_corrupt", f"Cannot read {item.get('role')}") from exc
        if list(array.shape) != item["shape"] or array.dtype.str != item["dtype"] or array.dtype.hasobject:
            raise ExtractionError("existing_extraction_corrupt", f"Array contract failed for {item.get('role')}")
        arrays[item["role"]] = array
    required = {"live_values_uv", "live_timestamps", "live_source_map", "sd_values_uv", "sd_source_map"}
    if set(arrays) != required or arrays["live_values_uv"].shape[1:] != (16,) or arrays["sd_values_uv"].shape[1:] != (16,):
        raise ExtractionError("existing_extraction_corrupt", "Extraction array inventory is incomplete")
    if not np.isfinite(arrays["live_values_uv"]).all() or not np.isfinite(arrays["sd_values_uv"]).all():
        raise ExtractionError("existing_extraction_corrupt", "Extraction arrays contain nonfinite values")
    spans = manifest.get("continuous_spans") or {}
    for source, value_role, map_role, rate in (
        ("wireless", "live_values_uv", "live_source_map", 125),
        ("sd", "sd_values_uv", "sd_source_map", 250),
    ):
        span = spans.get(source) or {}
        bounds = span.get("source_persisted_bounds") or []
        if (
            len(bounds) != 2
            or int(span.get("sample_count", -1)) != len(arrays[value_role])
            or int(bounds[1]) - int(bounds[0]) != len(arrays[value_role])
            or int(span.get("context_samples_each_outer_edge", -1))
            != int(math.ceil(FILTER_ISOLATION_CONTEXT_S * rate))
        ):
            raise ExtractionError("existing_extraction_corrupt", "Continuous span identity is invalid")
        _validate_continuous_source_map(arrays[map_role], 0, len(arrays[map_role]))
    for epoch in epochs:
        for source, role in (("live", "live_values_uv"), ("sd", "sd_values_uv")):
            start, end = [int(value) for value in epoch[source]["offsets"][:2]]
            if start < 0 or end < start or end > len(arrays[role]) or end - start != int(epoch[source]["count"]):
                raise ExtractionError("existing_extraction_corrupt", "Epoch offsets do not match extracted arrays")
            expected = 1250 if source == "live" else 2500
            if end - start != expected:
                raise ExtractionError("existing_extraction_corrupt", "Retained epoch pointer is not exactly ten seconds")
    return {"root": publication, "manifest": manifest, "epochs": epochs, "arrays": arrays}


def _extraction_source_block(
    *,
    run_id: str,
    attempt_id: str,
    expected_purpose: str,
    source_purpose: str | None,
    context_id: str | None,
    context_match: str | None,
    qc: dict | None,
    accepted: dict | None,
    raw: list[dict],
    source_identity: dict,
) -> dict:
    """The ``source`` block of the extraction manifest (``context_match`` only for the tolerant case)."""

    return {
        "run_id": run_id,
        "attempt_id": attempt_id,
        "purpose": expected_purpose,
        **({"source_purpose": source_purpose} if source_purpose else {}),
        "context_id": context_id,
        **({"context_match": context_match} if context_match == MATCH_ABSENT_BY_CAMPAIGN else {}),
        "run_manifest_ref": (
            f"experiment1/technical_validation/{context_id}/{run_id}/{attempt_id}/run_manifest.json"
            if source_purpose
            else "../../../run_manifest.json"
        ),
        "qc_ref": (
            (
                f"experiment1/technical_validation/{context_id}/{run_id}/{attempt_id}/qc.json"
                if source_purpose
                else "../../../qc.json"
            )
            if qc is not None
            else None
        ),
        "accepted_inventory_ref": "../../../../accepted_attempts.json" if accepted else None,
        "raw_file_inventory": raw,
        "raw_checksums": source_identity["raw_checksums"],
    }


def _extract_ordinary_run_impl(
    run_id: str,
    attempt_id: str,
    config: RunExtractionConfig,
    attempt: Path,
    *,
    expected_purpose: str,
    context_id: str | None,
    progress: ProgressCallback | None = None,
    regenerate: bool = False,
    derived_attempt: Path | None = None,
    source_purpose: str | None = None,
    campaign_id: str | None = None,
) -> OrdinaryRunExtractionRef:
    """Extract one exact purpose-owned simple-manifest attempt.

    ``derived_attempt`` / ``source_purpose`` are the pipeline-test mode:
    the recording is read from ``attempt`` (a technical-validation attempt whose
    manifest purpose is ``source_purpose``) but the extraction is published,
    and stamped as ``expected_purpose`` (``PIPELINE_TEST``), under
    ``derived_attempt`` in the pipeline-test tree. The source is never written.
    """

    run_id = _safe_label(run_id, "run_id")
    attempt_id = _safe_label(attempt_id, "attempt_id")
    config_id = _safe_label(config.effective_extraction_config_id, "extraction_config_id")
    store = ResearchProvenanceStore(config.data_root)
    if not attempt.is_dir():
        raise ExtractionError("source_not_found", "The explicit Run/attempt does not exist")
    try:
        manifest = store.load(attempt)
        raw = verify_raw_inventory(attempt, manifest, trust_unchanged_files=False)
        qc = (
            validate_qc_record(_json(attempt / "qc.json"), manifest=manifest)
            if (attempt / "qc.json").is_file()
            else None
        )
    except ResearchProvenanceError as exc:
        raise ExtractionError("source_artifact_mismatch", str(exc)) from exc
    identity = manifest["scientific_identity"]
    if identity["run_id"] != run_id or identity["attempt_id"] != attempt_id:
        raise ExtractionError("identity_conflict", "The requested Run/attempt does not match its manifest")
    if identity["purpose"] != (source_purpose or expected_purpose):
        raise ExtractionError("purpose_firewall", "The requested purpose does not match its Run manifest")
    if source_purpose is not None and (
        derived_attempt is None
        or expected_purpose != "PIPELINE_TEST"
        or source_purpose != "TECHNICAL_VALIDATION"
    ):
        raise ExtractionError("purpose_firewall", "Only technical-validation recordings may be read in pipeline-test mode")
    _refuse_legacy_placement(config, identity)
    context_match = None
    if expected_purpose == "PIPELINE_TEST":
        context_match = frozen_context_match(
            manifest,
            context_id=context_id,
            campaign_id=campaign_id,
            folder=attempt.parent.parent.name,
        )
        if context_match is None:
            raise ExtractionError(
                "identity_conflict",
                "PIPELINE_TEST campaign context does not match its frozen Run authority",
            )
        state = store.state(attempt)
        if state["status"] not in {"SD_ATTACHED", "QC_PASSED", "QC_FAILED", "QC_NOT_EVALUABLE"}:
            raise ExtractionError(
                "source_artifact_mismatch",
                "PIPELINE_TEST extraction requires an exact SD-finalized ordinary attempt",
            )
        if not any(item.get("role") == "sd" for item in raw):
            raise ExtractionError("source_artifact_mismatch", "PIPELINE_TEST SD evidence is absent")
    accepted = _accepted_entry(store, run_id, attempt_id, expected_purpose)
    if expected_purpose == "MAIN_EXPERIMENT" and (
        qc is None or qc["overall_status"] != "passed"
    ):
        raise ExtractionError("qc_not_passed", "Accepted Main extraction requires passed QC")
    source_identity = _source_identity(manifest, raw, config)
    extraction_id = f"{run_id}_{attempt_id}_{config_id}"
    destination = filesystem_path(
        ((derived_attempt or attempt) / "derived" / "extraction" / config_id).absolute()
    )
    prior_exists = destination.exists()
    # pm623: the live-copy repair (imported here: eeg.operational_qc imports this package).
    from eeg.operational_qc.live_corrupt_copies import (
        REPAIR_BLOCK_KEY as LIVE_REPAIR_BLOCK_KEY,
        live_copies_of_flagged_card_rows,
        live_row_repair_block,
        repair_live_copies,
    )

    # an extraction made before the corrupt-row scan carries no ``sd_row_repairs`` block
    # and is not reused under the same config id; it is rebuilt.
    # The existing extraction is verified first, exactly as before, so a corrupt or foreign one
    # still raises its original error; only a sound extraction is rebuilt.
    if prior_exists and not regenerate:
        existing = verify_ordinary_run_extraction(
            destination,
            expected_run_id=run_id,
            expected_attempt_id=attempt_id,
            expected_config_id=config_id,
            expected_purpose=expected_purpose,
            expected_context_id=context_id,
        )
        if not isinstance(existing["manifest"].get("sd_row_repairs"), dict) or not isinstance(
            existing["manifest"].get("host_placement"), dict
        ) or not isinstance(existing["manifest"].get(LIVE_REPAIR_BLOCK_KEY), dict):  # pm623: rebuilt with the live repairs
            regenerate = True
    if prior_exists and not regenerate:
        if existing["manifest"].get("source_identity") == source_identity:
            return OrdinaryRunExtractionRef(extraction_id, run_id, attempt_id, str(lexical_path(destination)), config_id, expected_purpose, "existing")
        raise ExtractionError(
            "identity_conflict",
            "Existing ordinary extraction source identity mismatch",
        )
    _emit(progress, "read_sources", run_id=run_id, attempt_id=attempt_id)
    wireless = _raw_by_role(attempt, manifest, "wireless")
    sd_sources = _raw_by_role(attempt, manifest, "sd")
    if len(wireless) != 1 or len(sd_sources) != 1:
        raise ExtractionError("source_artifact_mismatch", "Extraction requires exactly one Wireless and one original SD source")
    live_path = wireless[0]
    sd_path = sd_sources[0]
    sd_source_kind = resolve_run_artifacts(attempt).sd_source_kind
    host = attempt / "raw" / "host_events"
    semantic_path = host / "semantic_markers" / "evidence.v2.jsonl"
    condition_path = host / "condition_events.v2.jsonl"
    protocol_runtime_path = host / "protocol_runtime.json"
    live_integrity = attempt / "raw" / "wireless" / "recording_integrity"
    required_live = [live_path, semantic_path, condition_path, protocol_runtime_path, live_integrity / "wireless_row_index.v1.csv", live_integrity / "wireless_summary.v1.json"]
    if not all(path.is_file() for path in required_live):
        raise ExtractionError("source_artifact_mismatch", "Ordinary raw source is missing required Wireless or host-event evidence")
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = parent / f".tmp-{config_id}-{uuid.uuid4().hex[:10]}"
    try:
        staging.mkdir(parents=False, exist_ok=False)
        sd_integrity = staging / ".source-support" / "sd_integrity"
        build_sd_integrity_artifacts(
            sd_path,
            sd_integrity,
            source_kind=sd_source_kind,
        )
        phase4b = _alignment(attempt, sd_path, staging)
        fit = normalize_fit(phase4b)
        epochs = _expected_epochs(manifest, semantic_path, condition_path)
        filter_guards = _filter_isolation_guards(_json(protocol_runtime_path))
        boundaries = match_boundaries(epochs, condition_path, semantic_path, run_id)
        live = read_live(live_path, live_integrity / "wireless_row_index.v1.csv", live_integrity / "wireless_summary.v1.json")
        sd = read_sd(
            sd_path,
            sd_integrity / "sd_row_index.v1.csv",
            sd_integrity / "sd_summary.v1.json",
            source_kind=sd_source_kind,
        )
        # the placement and every refusal that follows from it live in one shared
        # function, which Main QC also runs before a Run is accepted.
        prepared = prepare_run_slices(
            placement_basis=config.placement_basis,
            latency_allowance_ms=float(config.latency_allowance_ms),
            fit=fit,
            boundaries=boundaries,
            filter_guards=filter_guards,
            live=live,
            sd=sd,
            semantic_path=semantic_path,
            observations_path=live_integrity / "wireless_marker_observations.v1.jsonl",
            sd_path=sd_path,
            sd_source_kind=sd_source_kind,
        )
        live_selections, sd_selections = prepared.live_selections, prepared.sd_selections
        host_placement_block = prepared.host_placement_block
        guard_spares = prepared.guard_spares
        slice_overlaps = [
            {
                "sequence_index": boundary["sequence_index"],
                "condition_end_time": boundary["end_time"],
                "live": {**{key: live_selection.get(key) for key in ("past_ended", "overlap_ms", "last_sample_time")}, "overlap_basis": live_selection.get("overlap_basis", LIVE_OVERLAP_BASIS), **live_spare},
                "sd": {**{key: sd_selection.get(key) for key in ("past_ended", "overlap_ms", "last_sample_time", "overlap_basis")}, **sd_spare},
            }
            for boundary, live_selection, sd_selection, (live_spare, sd_spare) in zip(
                boundaries, live_selections, sd_selections, guard_spares, strict=True
            )
        ]
        guard_spare_min = {
            path: min((row[path]["guard_spare_ms"] for row in slice_overlaps if "guard_spare_ms" in row[path]), default=None)
            for path in ("sd", "live")
        }
        live_span, sd_span = prepared.live_span, prepared.sd_span
        # pm623: a live row that is a radio copy of a D-96-flagged card row (the finding Main QC
        # makes, ``live_corrupt_copies``) is repaired in memory between its live neighbours on that
        # chip's 8 channels, after the placement (which reads the rows as recorded). The raw file
        # is never changed; every repair is listed under ``live_row_repairs``. Two or more copies
        # in a row in one epoch fail Main QC; here they are listed and no epoch is dropped.
        try:
            live_copies = live_copies_of_flagged_card_rows(
                live.values, sd_path, sd.sd_repairs,
                require_count_scale=sd_source_kind == "physical_openbci_cyton_daisy",
            )
        except ValueError as exc:
            raise ExtractionError("source_artifact_mismatch", f"Live copies of corrupt card rows: {exc}") from exc
        live_values, live_repairs = repair_live_copies(live.values, live_copies)
        live_repair_block = live_row_repair_block(
            live_copies,
            live_repairs,
            [
                (int(boundary["sequence_index"]), int(selection["start"]), int(selection["end"]))
                for boundary, selection in zip(boundaries, live_selections, strict=True)
            ],
        )
        live_span_times = prepared.live_span_times
        records: list[dict] = []
        qc_records: list[dict] = []
        issues: list[dict] = []
        for boundary, live_selection, sd_selection, sd_evaluability in zip(
            boundaries, live_selections, sd_selections, prepared.sd_evaluability, strict=True
        ):
            live_offsets = (
                int(live_selection["start"]) - live_span[0],
                int(live_selection["end"]) - live_span[0],
            )
            sd_offsets = (
                int(sd_selection["start"]) - sd_span[0],
                int(sd_selection["end"]) - sd_span[0],
            )
            live_ok, sd_ok = live_selection["count"] > 0, sd_selection["count"] > 0
            # two or more consecutive corrupt card rows make the epoch not evaluable on SD
            # (``sd_evaluability``, computed with the placement in ``prepare_run_slices``).
            structural = "paired_extractable" if live_ok and sd_ok else "live_only_extractable" if live_ok else "sd_only_extractable" if sd_ok else "not_extractable"
            local_issues = [*boundary["issues"], *live_selection["issues"], *sd_selection["issues"]]
            qc_status = "pass" if not local_issues else "fail" if boundary["boundary_status"] in {"ambiguous", "corrupt"} or live_selection["status"] in {"timestamp_nonmonotonic", "selection_corrupt"} else "incomplete"
            record = {
                "schema_version": "continuous_extracted_epoch_pointer.v2",
                "experiment_id": "experiment1.v1",
                "run_id": run_id,
                "attempt_id": attempt_id,
                "scientific_purpose": expected_purpose,
                "extraction_id": extraction_id,
                "allocation_slot_ref": f"experiment1.v1-run-{int(identity['formal_run_number']):02d}",
                "allocation_slot_entry_digest": identity.get("allocation_slot_entry_digest"),
                **{key: boundary.get(key) for key in ("reversal_pair_id", "reversal_role", "sequence_index", "permutation_index", "permutation_pair_index", "position_in_permutation", "condition_id", "condition_hz", "refresh_revision", "semantic_event_id", "host_start_event_id", "host_end_event_id")},
                "boundary_status": boundary["boundary_status"],
                "host_clock_domain": boundary["host_clock_domain"],
                "live": {"boundary_times": [boundary["start_time"], boundary["end_time"]], "offsets": list(live_offsets), "source_map_offsets": list(live_offsets), "source_persisted_bounds": [live_selection["start"], live_selection["end"]], "count": live_selection["count"], "status": live_selection["status"], "pointer_semantics": "half_open_offsets_into_continuous_wireless_span", "slice_policy": SLICE_POLICY_ID, "past_ended": live_selection.get("past_ended"), "ended_overlap_ms": live_selection.get("overlap_ms")},
                "sd": {"mapped_float_boundaries": [sd_selection["mapped_start_float"], sd_selection["mapped_end_float"]], "selected_integer_boundaries": [sd_selection["start"], sd_selection["end"]], "offsets": list(sd_offsets), "source_map_offsets": list(sd_offsets), "source_persisted_bounds": [sd_selection["start"], sd_selection["end"]], "count": sd_selection["count"], "status": sd_selection["status"], "rounding_policy": sd_selection["rounding_policy"], "pointer_semantics": "half_open_offsets_into_continuous_sd_span", "slice_policy": SLICE_POLICY_ID, "past_ended": sd_selection.get("past_ended"), "ended_overlap_ms": sd_selection.get("overlap_ms"), **sd_evaluability},
                "phase4b": {"fit_id": fit["fit_id"], "mapping_fingerprint": fit["mapping_fingerprint"], "mapping_direction": fit["mapping_direction"], "target_clock_domain": fit["target_clock_domain"], "primary_fit_status": fit["primary_status"], "residual_diagnostics": fit["residual_diagnostics"], "sensitivity_fit_reference": fit["sensitivity_reference"], "sensitivity_substituted": False},
                "source_availability": {"live": "available", "sd": "available"},
                "structural_extractability": structural,
                "extraction_qc_status": qc_status,
                "upstream_evidence_summary": {
                    "records": [
                        {
                            "evidence_type": (
                                "ordinary_qc" if qc is not None else "ordinary_sd_finalization"
                            ),
                            "status": (
                                qc["overall_status"] if qc is not None else "sd_attached"
                            ),
                            "evidence_reference": (
                                "qc.json" if qc is not None else "run_manifest.json"
                            ),
                        }
                    ],
                    "failure_count": (
                        0
                        if qc is None or qc["overall_status"] == "passed"
                        else 1
                    ),
                    "reinterpretation_applied": False,
                },
                "completeness_status": "epoch_complete" if structural == "paired_extractable" else "epoch_incomplete",
                "confirmatory_eligibility": "unresolved_policy" if expected_purpose == "MAIN_EXPERIMENT" else "blocked",
                "issue_codes": sorted(set(local_issues)),
                "warning_codes": [NOT_EVALUABLE_CODE] if sd_evaluability["sd_evaluability"] == "not_evaluable_on_sd" else [],
                "evidence_references": ["raw/host_events/condition_events.v2.jsonl", "raw/host_events/semantic_markers/evidence.v2.jsonl", "raw/wireless/recording_integrity/wireless_row_index.v1.csv", "derived extraction SD integrity", "derived extraction Phase 4B alignment"],
            }
            records.append(record)
            qc_records.append({"schema_version": "extraction_epoch_qc.v1", "sequence_index": boundary["sequence_index"], "extraction_qc_status": qc_status, "issue_codes": record["issue_codes"]})
            issues.extend({"schema_version": "extraction_issue.v1", "sequence_index": boundary["sequence_index"], "issue_code": code, "category": "boundary_problem" if code.startswith("boundary") else "extraction_local_failure"} for code in record["issue_codes"])
        completeness = summarize(records)
        completeness["sd_not_evaluable_epochs"] = [
            row["sequence_index"] for row in records if row["sd"]["sd_evaluability"] == "not_evaluable_on_sd"
        ]
        completeness["sd_corrupt_rows_repaired"] = sum(1 for item in sd.sd_repairs if item["repaired"])
        completeness["confirmatory_eligibility"] = "unresolved_policy" if expected_purpose == "MAIN_EXPERIMENT" else "blocked"
        output_files = [
            _write_array(staging / "arrays" / "live_values_uv.f64.npy", np.asarray(live_values[live_span[0]:live_span[1]], dtype="<f8"), role="live_values_uv"),
            _write_array(staging / "arrays" / "live_timestamps.f64.npy", live_span_times, role="live_timestamps"),
            _write_array(staging / "arrays" / "live_source_map.v1.npy", np.asarray(live.source_map[live_span[0]:live_span[1]]), role="live_source_map"),
            _write_array(staging / "arrays" / "sd_values_uv.f64.npy", np.asarray(sd.values[sd_span[0]:sd_span[1]], dtype="<f8"), role="sd_values_uv"),
            _write_array(staging / "arrays" / "sd_source_map.v1.npy", np.asarray(sd.source_map[sd_span[0]:sd_span[1]]), role="sd_source_map"),
        ]
        support = staging / ".source-support"
        shutil.rmtree(support, ignore_errors=True)
        _write_jsonl(staging / "epoch_index.jsonl", records)
        _write_jsonl(staging / "epoch_qc.jsonl", qc_records)
        _write_jsonl(staging / "filter_isolation_guards.v1.jsonl", filter_guards)
        _write_jsonl(staging / "extraction_issues.jsonl", issues)
        _write_json(staging / "alignment_summary.json", {
            "schema_version": "extraction_alignment_summary.v1",
            "primary_fit": fit,
            "sensitivity_substituted": False,
            "clock_domain_match": fit["target_clock_domain"] == "lsl_local_clock.v1",
            # evidence: the stretch the fit used, every anchor left out with
            # its reason, and every slice's overlap past CONDITION_END in ms.
            "fit_stretch": fit.get("fit_stretch"),
            "fit_excluded_anchors": fit.get("fit_excluded_anchors") or [],
            "slice_policy": SLICE_POLICY_ID,
            "host_placement": host_placement_block,
            "slices_past_ended": sum(
                1 for row in slice_overlaps if row["live"]["past_ended"] or row["sd"]["past_ended"]
            ),
            "slice_ended_overlap": slice_overlaps,
            # amended: spare same-rate white after each slice (ms), minimum per path.
            "guard_spare_ms_min": guard_spare_min,
        })
        _write_json(staging / "completeness_summary.json", completeness)
        output_files.extend([
            {"role": "epoch_index", "relative_path": "epoch_index.jsonl"},
            {"role": "epoch_qc", "relative_path": "epoch_qc.jsonl"},
            {"role": "filter_isolation_guards", "relative_path": "filter_isolation_guards.v1.jsonl"},
            {"role": "issues", "relative_path": "extraction_issues.jsonl"},
            {"role": "alignment", "relative_path": "alignment_summary.json"},
            {"role": "completeness", "relative_path": "completeness_summary.json"},
        ])
        condition_counts = {str(rate): 24 for rate in (72, 80, 90, 120)}
        extraction_manifest = {
            "schema_version": ORDINARY_EXTRACTION_SCHEMA,
            "extraction_id": extraction_id,
            "run_id": run_id,
            "created_at": _now(),
            "source_identity": source_identity,
            "source": _extraction_source_block(
                run_id=run_id,
                attempt_id=attempt_id,
                expected_purpose=expected_purpose,
                source_purpose=source_purpose,
                context_id=context_id,
                context_match=context_match,
                qc=qc,
                accepted=accepted,
                raw=raw,
                source_identity=source_identity,
            ),
            "software": {"git_commit": _git_commit(), "software_version": manifest["operational_metadata"].get("software_version"), "extraction_engine_version": ENGINE_ID, "python": platform.python_version(), "numpy": np.__version__},
            "configuration": {"extraction_config_id": config_id, "extraction_config_version": config.extraction_config_version, "extraction_policy_id": config.extraction_policy_id, "checksum": canonical_json_sha256({"id": config_id, "version": config.extraction_config_version, "policy": config.extraction_policy_id, "placement": {"policy": PLACEMENT_POLICY_ID, "basis": config.placement_basis, "latency_allowance_ms": float(config.latency_allowance_ms)}})},
            "input_facts": {"wireless_sample_rate_hz": 125, "sd_sample_rate_hz": 250, "channel_inventory": [f"CH{i}" for i in range(1, 17)], "condition_sequence": identity["condition_sequence"]},
            "continuous_spans": {
                "wireless": {"source_persisted_bounds": list(live_span), "sample_count": live_span[1] - live_span[0], "sample_rate_hz": 125, "context_samples_each_outer_edge": int(math.ceil(FILTER_ISOLATION_CONTEXT_S * 125)), "continuity": "verified_no_gaps_or_duplicates"},
                "sd": {"source_persisted_bounds": list(sd_span), "sample_count": sd_span[1] - sd_span[0], "sample_rate_hz": 250, "context_samples_each_outer_edge": int(math.ceil(FILTER_ISOLATION_CONTEXT_S * 250)), "continuity": "verified_no_gaps_or_duplicates", "alignment_fit_id": fit["fit_id"]},
                "interpolation_or_resampling": "+".join(
                    ([("sd_corrupt_rows_d96_listed_in_sd_row_repairs")] if any(item["repaired"] for item in sd.sd_repairs) else [])
                    + (["live_copies_of_corrupt_card_rows_listed_in_live_row_repairs"] if live_repair_block["rows_repaired"] else [])
                ) or "none",
                "filter_isolation_context_s": FILTER_ISOLATION_CONTEXT_S,
                "filter_isolation_guard_evidence": {"path": "filter_isolation_guards.v1.jsonl", "record_count": 96, "schema_version": "experiment1_filter_isolation_guard.v1"},
            },
            "output_facts": {"epoch_count": 96, "condition_counts": condition_counts, "wireless_sample_count": live_span[1] - live_span[0], "sd_sample_count": sd_span[1] - sd_span[0], "retained_wireless_sample_count": int(sum(row["live"]["count"] for row in records)), "retained_sd_sample_count": int(sum(row["sd"]["count"] for row in records)), "channel_order": [f"CH{i}" for i in range(1, 17)], "source_mapping_status": "continuous_complete", "alignment_status": fit["primary_status"], "qc_completeness_status": completeness},
            "scientific_purpose": expected_purpose,
            "required_report_markings": (
                ["pipeline_test_non_scientific_v1"]
                if expected_purpose == "PIPELINE_TEST"
                else []
            ),
            "allocation_slot_ref": f"experiment1.v1-run-{int(identity['formal_run_number']):02d}",
            "allocation_slot_entry_digest": identity.get("allocation_slot_entry_digest"),
            "reversal_pair_id": identity["reversal_pair_id"],
            "reversal_role": identity["reversal_role"],
            "source_identity_dictionaries": {"live": live.identity_dictionary, "sd": sd.identity_dictionary},
            "anomaly_identity_dictionaries": {"live": live.anomaly_dictionary, "sd": sd.anomaly_dictionary},
            # every repaired card row, listed. The raw card file is never changed.
            "host_placement": {
                **{k: v for k, v in host_placement_block.items() if k not in {"comparison_start_rows", "c3", "c3_live", "live_lags", "guard_consequence"}},
                **({"c3": {k: v for k, v in host_placement_block["c3"].items() if k != "epochs"}} if "c3" in host_placement_block else {}),
                **({"c3_live": {k: v for k, v in host_placement_block["c3_live"].items() if k != "epochs"}} if "c3_live" in host_placement_block else {}),
                **({"guard_consequence": {k: v for k, v in host_placement_block["guard_consequence"].items() if k != "epochs"}} if "guard_consequence" in host_placement_block else {}),
            },
            "sd_row_repairs": {
                "detector": SD_REPAIR_DETECTOR_ID,
                "method": REPAIR_METHOD,
                "rows_flagged": len(sd.sd_repairs),
                "rows_repaired": sum(1 for item in sd.sd_repairs if item["repaired"]),
                "detector_constants": dict(DETECTOR_CONSTANTS),
                "known_misses": list(KNOWN_MISSES),
                "warnings": list(sd.sd_repair_warnings),
                "not_evaluable_on_sd_sequence_indices": completeness["sd_not_evaluable_epochs"],
                "repairs": list(sd.sd_repairs),
            },
            # pm623: every live row repaired as a copy of a corrupt card row, listed with its epoch.
            LIVE_REPAIR_BLOCK_KEY: live_repair_block,
            "output_files": output_files,
            "warnings": [],
            "errors": [],
        }
        # Main test mode (pm160): labelled from the source Run manifest, the data folder or a
        # test-mode server; no-op for real data in real mode.
        main_test_mode.stamp(extraction_manifest, data_root=config.data_root, sources=[manifest])
        _write_json(staging / ORDINARY_EXTRACTION_FILENAME, extraction_manifest)
        verify_ordinary_run_extraction(
            staging,
            expected_run_id=run_id,
            expected_attempt_id=attempt_id,
            expected_config_id=config_id,
            expected_purpose=expected_purpose,
            expected_context_id=context_id,
        )
        backup = parent / f".old-{config_id}-{uuid.uuid4().hex[:10]}"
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
    outcome = "regenerated" if prior_exists or regenerate else "created"
    _emit(progress, "complete", extraction_id=extraction_id, outcome=outcome)
    return OrdinaryRunExtractionRef(extraction_id, run_id, attempt_id, str(lexical_path(destination)), config_id, expected_purpose, outcome)


def extract_ordinary_run(
    run_id: str,
    attempt_id: str,
    config: RunExtractionConfig,
    progress: ProgressCallback | None = None,
    *,
    regenerate: bool = False,
) -> OrdinaryRunExtractionRef:
    """Extract one exact accepted Main attempt; the public Main API is unchanged."""

    safe_run = _safe_label(run_id, "run_id")
    safe_attempt = _safe_label(attempt_id, "attempt_id")
    store = ResearchProvenanceStore(config.data_root)
    return _extract_ordinary_run_impl(
        safe_run,
        safe_attempt,
        config,
        store.root / "main" / safe_run / safe_attempt,
        expected_purpose="MAIN_EXPERIMENT",
        context_id=None,
        progress=progress,
        regenerate=regenerate,
    )


def extract_ordinary_pipeline_test_run(
    run_id: str,
    attempt_id: str,
    context_id: str,
    config: RunExtractionConfig,
    progress: ProgressCallback | None = None,
    *,
    regenerate: bool = False,
) -> OrdinaryRunExtractionRef:
    """Extract one exact campaign-bound PIPELINE_TEST ordinary attempt."""

    safe_run = _safe_label(run_id, "run_id")
    safe_attempt = _safe_label(attempt_id, "attempt_id")
    safe_context = _safe_label(context_id, "context_id")
    store = ResearchProvenanceStore(config.data_root)
    return _extract_ordinary_run_impl(
        safe_run,
        safe_attempt,
        config,
        store.root / "pipeline_test" / safe_context / safe_run / safe_attempt,
        expected_purpose="PIPELINE_TEST",
        context_id=safe_context,
        progress=progress,
        regenerate=regenerate,
    )


def extract_technical_validation_run_as_pipeline_test(
    run_id: str,
    attempt_id: str,
    context_id: str,
    config: RunExtractionConfig,
    progress: ProgressCallback | None = None,
    *,
    regenerate: bool = False,
    campaign_id: str | None = None,
    slot_count: int | None = None,
) -> OrdinaryRunExtractionRef:
    """extract one technical-validation recording in pipeline-test mode.

    ``slot_count``: the campaign's planned Run count when known (a 6-Run campaign: 6); None is the
    study count (``eeg.run_count.study_run_count``).

    Reads ``experiment1/technical_validation/<context>/<run>/<attempt>`` and
    publishes the extraction under ``experiment1/pipeline_test/<context>/...``
    stamped ``PIPELINE_TEST``. Never touches Main. The caller is responsible for
    having assessed the whole campaign first (the dataset step does).
    """

    safe_run = _safe_label(run_id, "run_id")
    safe_attempt = _safe_label(attempt_id, "attempt_id")
    safe_context = _safe_label(context_id, "context_id")
    # Assess the whole campaign FIRST and gate the placement confirmation: nothing is
    # extracted for a partial campaign, a non-accepted attempt, or a missing /
    # unreadable placement confirmation.
    from .tv_source import gate_technical_validation_campaign

    gated = gate_technical_validation_campaign(
        config.data_root, safe_context, campaign_id=campaign_id, slot_count=slot_count
    )
    assessment = gated["assessment"]
    try:
        slot = int(safe_run.rsplit("_", 1)[-1])
    except ValueError as exc:
        raise ExtractionError("identity_conflict", "Run id is not a formal slot") from exc
    if (assessment["accepted_by_slot"].get(slot) or {}).get("attempt_id") != safe_attempt:
        raise ExtractionError(
            "attempt_not_accepted",
            "D-84 extraction requires the campaign's accepted attempt for the slot",
        )
    store = ResearchProvenanceStore(config.data_root)
    return _extract_ordinary_run_impl(
        safe_run,
        safe_attempt,
        config,
        store.root / "technical_validation" / safe_context / safe_run / safe_attempt,
        expected_purpose="PIPELINE_TEST",
        context_id=safe_context,
        progress=progress,
        regenerate=regenerate,
        derived_attempt=store.root / "pipeline_test" / safe_context / safe_run / safe_attempt,
        source_purpose="TECHNICAL_VALIDATION",
        campaign_id=campaign_id,
    )


__all__ = [
    "extract_technical_validation_run_as_pipeline_test",
    "ORDINARY_EXTRACTION_FILENAME",
    "ORDINARY_EXTRACTION_SCHEMA",
    "extract_ordinary_pipeline_test_run",
    "extract_ordinary_run",
    "verify_ordinary_run_extraction",
]
