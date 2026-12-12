"""Expected epoch identity and retained host-boundary matching."""

from __future__ import annotations

import json
from pathlib import Path

from eeg.contracts.canonical_json import canonical_json_sha256

from .contracts import ExtractionError


def _jsonl(path: Path) -> list[dict]:
    try:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, json.JSONDecodeError) as exc:
        raise ExtractionError("source_artifact_mismatch", f"Invalid JSONL artifact: {path.name}") from exc


def match_boundaries(epochs: list[dict], host_path: Path, semantic_path: Path, run_id: str) -> list[dict]:
    hosts = _jsonl(host_path)
    semantics = _jsonl(semantic_path)
    results = []
    for epoch in epochs:
        index = epoch["sequence_index"]
        issues = []
        semantic_candidates = [row for row in semantics if row.get("frame_type") == "CONDITION_ONSET" and int(row.get("sequence_index", -1)) == index]
        semantic_unique = {canonical_json_sha256(row): row for row in semantic_candidates}
        semantic_ids = {str(row.get("semantic_event_id")) for row in semantic_unique.values()}
        semantic_id = next(iter(semantic_ids)) if len(semantic_ids) == 1 else None
        candidates = [row for row in hosts if int(row.get("sequence_index", -1)) == index and row.get("run_id") == run_id]
        starts = {canonical_json_sha256(row): row for row in candidates if row.get("event_type") == "CONDITION_START"}
        ends = {canonical_json_sha256(row): row for row in candidates if row.get("event_type") == "CONDITION_END"}
        status = "identified"
        if not starts or not ends or semantic_id is None:
            status = "incomplete"
            issues.append("boundary_missing")
        elif len(starts) > 1 or len(ends) > 1 or len(semantic_unique) > 1:
            status = "ambiguous"
            issues.append("boundary_ambiguous")
        start = next(iter(starts.values()), None)
        end = next(iter(ends.values()), None)
        if status == "identified" and start and end:
            expected_epoch = f"{run_id}-epoch-{index:03d}"
            valid_identity = all(
                row.get("semantic_event_id") == semantic_id
                and row.get("condition_id") == epoch["condition_id"]
                and row.get("epoch_id") == expected_epoch
                and row.get("schema_version") == "host_condition_event.v2"
                for row in (start, end)
            )
            if not valid_identity or float(end["lsl_timestamp"]) <= float(start["lsl_timestamp"]):
                status = "corrupt"
                issues.append("boundary_identity_or_order_conflict")
        results.append({
            **epoch,
            "semantic_event_id": semantic_id,
            "host_start_event_id": start.get("host_condition_event_id") if start else None,
            "host_end_event_id": end.get("host_condition_event_id") if end else None,
            "start_time": float(start["lsl_timestamp"]) if start and status == "identified" else None,
            "end_time": float(end["lsl_timestamp"]) if end and status == "identified" else None,
            "start_host_monotonic_s": (
                float(start["host_monotonic_time"])
                if start and status == "identified" and start.get("host_monotonic_time") is not None
                else None
            ),
            "end_host_monotonic_s": (
                float(end["host_monotonic_time"])
                if end and status == "identified" and end.get("host_monotonic_time") is not None
                else None
            ),
            "host_clock_domain": "lsl_local_clock.v1",
            "boundary_status": status,
            "issues": issues,
        })
    return results
