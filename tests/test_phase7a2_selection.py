from __future__ import annotations

import json
import ast
import csv
import math
from pathlib import Path

import numpy as np

from eeg.extraction.slice_policy import SD_OVERLAP_BASIS
from eeg.extraction.boundaries import match_boundaries
from eeg.extraction.integrity import SOURCE_MAP_DTYPE, ScientificRows, read_live
from eeg.extraction.live_selection import select_live
from eeg.extraction.sd_selection import (
    _boundary_tolerance,
    _ceil_boundary,
    normalize_fit,
    select_sd,
)


def _rows(timestamps: list[float]) -> ScientificRows:
    return ScientificRows(
        values=np.arange(len(timestamps) * 16, dtype="<f8").reshape((-1, 16)),
        timestamps=np.asarray(timestamps, dtype="<f8"),
        source_map=np.zeros(len(timestamps), dtype=SOURCE_MAP_DTYPE),
        identity_dictionary=[], anomaly_dictionary=[],
        monotonic=all(right >= left for left, right in zip(timestamps, timestamps[1:])),
    )


def _boundary(**updates) -> dict:
    return {
        "boundary_status": "identified", "start_time": 1.0, "end_time": 2.0,
        "host_clock_domain": "lsl_local_clock.v1", "issues": [], **updates,
    }


def test_live_selection_starts_at_condition_start_and_is_fixed_length():
    # D-76: first sample at/after CONDITION_START, then exactly sample_count rows;
    # CONDITION_END only reports the overlap, it never cuts the slice.
    selected = select_live(_rows([0.5, 1.0, 1.0, 1.5, 2.0]), _boundary(), sample_count=3)
    assert selected == {
        "status": "selected", "start": 1, "end": 4, "count": 3, "issues": [],
        "last_sample_time": 1.5, "past_ended": False, "overlap_ms": 0.0,
    }
    longer = select_live(_rows([0.5, 1.0, 1.0, 1.5, 2.0]), _boundary(), sample_count=4)
    assert longer["count"] == 4 and longer["past_ended"] is True


def test_live_selection_rejects_decreasing_timestamps_without_deduplication():
    selected = select_live(_rows([0.5, 1.5, 1.25, 2.0]), _boundary())
    assert selected["status"] == "timestamp_nonmonotonic"
    assert selected["count"] == 0


def test_sd_mapping_uses_inverse_affine_ceil_start_and_fixed_length():
    fit = normalize_fit({"primary_fit": {
        "intercept": 0.0, "slope": 0.5, "mapping_direction": "sample_to_time",
        "target_clock_domain": "lsl_local_clock.v1",
    }})
    assert select_sd(20, _boundary(start_time=1.01, end_time=2.01), fit, sample_count=2) == {
        "mapped_start_float": 2.02, "mapped_end_float": 4.02,
        "rounding_policy": "ceil_start_fixed_length", "status": "selected",
        "start": 3, "end": 5, "count": 2, "issues": [],
        "last_sample_time": 2.0, "past_ended": False, "overlap_ms": 0.0,
        "overlap_basis": SD_OVERLAP_BASIS,
    }


def test_sd_mapping_stabilizes_float_only_jitter_at_integer_boundaries():
    exact_start = 130_961.0
    jittered_start = math.nextafter(exact_start, math.inf)
    fit = normalize_fit({"primary_fit": {
        "intercept": 0.0, "slope": 1.0, "mapping_direction": "sample_to_time",
        "target_clock_domain": "lsl_local_clock.v1",
    }})

    selected = select_sd(
        200_000,
        _boundary(start_time=jittered_start, end_time=133_461.0),
        fit,
    )

    assert selected["mapped_start_float"] == jittered_start
    assert selected["start"] == 130_961
    assert selected["end"] == 133_461
    assert selected["count"] == 2_500


def test_sd_mapping_does_not_snap_a_genuine_fractional_boundary():
    fit = normalize_fit({"primary_fit": {
        "intercept": 0.0, "slope": 1.0, "mapping_direction": "sample_to_time",
        "target_clock_domain": "lsl_local_clock.v1",
    }})

    selected = select_sd(
        200_000,
        _boundary(start_time=130_961.000_001, end_time=133_461.0),
        fit,
    )

    assert selected["start"] == 130_962
    # D-76: fixed length from the start; CONDITION_END no longer trims it.
    assert selected["count"] == 2_500


def test_sd_mapping_stabilizes_integer_boundary_at_realistic_host_uptime_intercept():
    # Regression for round-12 Dry Run 2 (`existing_extraction_corrupt`): at
    # FILTER_ISOLATION_CONTEXT_S = 1.5s, 1.5*250 = 376 exactly, so the affine
    # round-trip ((t - intercept) / slope) deterministically lands ~1e-13
    # samples above the intended integer whenever intercept is at realistic
    # host-uptime scale (hundreds to thousands of seconds) rather than 0.0.
    # The old tolerance (16 * ULP of the *mapped* value) undershot this by
    # ~31-500x because the rounding error originates from the ULP of the
    # pre-division timestamp, then gets amplified by dividing by the small
    # sample-period slope (1/250 here) -- see `_boundary_tolerance`.
    slope = 1.0 / 250.0
    for intercept in (1000.0, 12_345.6789, 18_000.0):
        boundary_time = intercept + 376 * slope
        end_time = intercept + 386 * slope
        fit = normalize_fit({"primary_fit": {
            "intercept": intercept, "slope": slope,
            "mapping_direction": "sample_to_time",
            "target_clock_domain": "lsl_local_clock.v1",
        }})
        selected = select_sd(
            10_000,
            _boundary(start_time=boundary_time, end_time=end_time),
            fit,
            sample_count=10,
        )
        assert selected["status"] == "selected", (intercept, selected)
        assert selected["start"] == 376, (intercept, selected)
        assert selected["end"] == 386, (intercept, selected)
        assert selected["count"] == 10


def test_ceil_boundary_snaps_within_tolerance_and_ceils_outside_it():
    # Direct unit test of `_ceil_boundary` itself (not the differential
    # select_sd repro above). A value within the caller-supplied tolerance of
    # an exact integer snaps to that integer; a value the same distance
    # outside the tolerance falls through to strict mathematical ceil.
    assert _ceil_boundary(376.0 + 2e-10, tolerance=1e-9) == 376
    assert _ceil_boundary(376.0 - 2e-10, tolerance=1e-9) == 376
    assert _ceil_boundary(376.0 + 2e-8, tolerance=1e-9) == 377
    # A genuine fractional boundary well outside any realistic tolerance
    # still strictly ceils, never snaps.
    assert _ceil_boundary(376.5, tolerance=1e-9) == 377


def test_ceil_boundary_regression_pr163_16_ulp_of_mapped_value_was_31x_too_small():
    # Regression for PR #163 (round-12 Dry Run 2, `existing_extraction_corrupt`):
    # the pre-fix tolerance was `16 * ulp(mapped_value)` -- i.e. scaled from the
    # ULP of the *post-division* mapped value. That undershoots whenever
    # `slope` < 1, because the float-only integer jitter actually originates
    # from the ULP of the *pre-division* host-clock timestamp and is amplified
    # by `1 / slope` on the way through the division, not attenuated. This
    # reproduces the exact numeric case PR #163 fixed: a realistic host-uptime
    # intercept (~12,345.68 s, not 0.0) with slope = 1/250 s/sample, where an
    # exact integer sample boundary (376) round-trips through the affine
    # inversion to land ~2e-10 samples above 376 -- about 8000x larger than
    # the old `16 * ulp(mapped_value)` tolerance and comfortably inside the
    # correct pre-division-scaled tolerance `_boundary_tolerance` computes.
    intercept = 12_345.6789
    slope = 1.0 / 250.0
    boundary_time = intercept + 376 * slope

    mapped = (boundary_time - intercept) / slope
    nearest = round(mapped)
    assert nearest == 376
    jitter = abs(mapped - nearest)
    assert jitter > 0.0, "this regression needs a case with real float jitter"

    old_tolerance = 16 * max(math.ulp(mapped), math.ulp(float(nearest)))
    assert jitter > old_tolerance, (
        "fixture no longer reproduces the pre-PR#163 defect: the old "
        "16*ulp(mapped_value) tolerance would already cover this jitter"
    )

    correct_tolerance = _boundary_tolerance(boundary_time, intercept, slope)
    assert correct_tolerance > old_tolerance
    assert jitter <= correct_tolerance

    # The bug: the old (too-small) tolerance fails to snap the exact-integer
    # boundary and falls through to strict ceil, landing one sample high.
    assert _ceil_boundary(mapped, tolerance=old_tolerance) == 377
    # The fix: the correctly-scaled tolerance snaps it to the intended integer.
    assert _ceil_boundary(mapped, tolerance=correct_tolerance) == 376


def test_sd_mapping_does_not_clip_or_construct_clock_bridge():
    fit = normalize_fit({"primary_fit": {
        "intercept": 0.0, "slope": 0.5, "mapping_direction": "sample_to_time",
        "target_clock_domain": "other_clock.v1",
    }})
    assert select_sd(2, _boundary(), fit)["status"] == "clock_domain_mismatch"
    matching = {**fit, "target_clock_domain": "lsl_local_clock.v1"}
    assert select_sd(2, _boundary(), matching)["status"] == "selection_out_of_bounds"


def test_invalid_primary_fit_is_not_replaced_by_sensitivity_fit():
    fit = normalize_fit({
        "primary_fit": {"intercept": 0.0, "slope": 0.0, "target_clock_domain": "lsl_local_clock.v1"},
        "sensitivity_fit": {"fit_id": "usable-looking", "intercept": 0.0, "slope": 0.5},
    })
    assert fit["available"] is False
    assert fit["sensitivity_reference"] == "usable-looking"
    assert select_sd(20, _boundary(), fit)["status"] == "alignment_fit_invalid"


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _epoch() -> dict:
    return {
        "sequence_index": 0, "condition_id": "condition-001", "condition_hz": 72,
        "permutation_index": 1, "permutation_pair_index": 1,
        "position_in_permutation": 1, "reversal_pair_id": "pair-01",
        "reversal_role": "odd_primary", "refresh_revision": 1,
    }


def _events(run_id: str) -> tuple[dict, dict, dict]:
    semantic = {"frame_type": "CONDITION_ONSET", "sequence_index": 0, "semantic_event_id": "s1"}
    common = {
        "schema_version": "host_condition_event.v2", "sequence_index": 0,
        "run_id": run_id, "epoch_id": f"{run_id}-epoch-000",
        "condition_id": "condition-001", "semantic_event_id": "s1",
    }
    start = {**common, "event_type": "CONDITION_START", "host_condition_event_id": "h-start", "lsl_timestamp": 1.0}
    end = {**common, "event_type": "CONDITION_END", "host_condition_event_id": "h-end", "lsl_timestamp": 2.0}
    return semantic, start, end


def _match(tmp_path: Path, hosts: list[dict], semantics: list[dict]) -> dict:
    host_path, semantic_path = tmp_path / "host.jsonl", tmp_path / "semantic.jsonl"
    _write_jsonl(host_path, hosts); _write_jsonl(semantic_path, semantics)
    return match_boundaries([_epoch()], host_path, semantic_path, "run-1")[0]


def test_exact_duplicate_host_records_are_compatible(tmp_path: Path):
    semantic, start, end = _events("run-1")
    assert _match(tmp_path, [start, start, end, end], [semantic])["boundary_status"] == "identified"


def test_conflicting_duplicate_host_records_are_ambiguous(tmp_path: Path):
    semantic, start, end = _events("run-1")
    conflicting = {**start, "host_condition_event_id": "h-start-2", "lsl_timestamp": 1.1}
    assert _match(tmp_path, [start, conflicting, end], [semantic])["boundary_status"] == "ambiguous"


def test_missing_and_reversed_boundaries_remain_explicit(tmp_path: Path):
    semantic, start, end = _events("run-1")
    assert _match(tmp_path, [start], [semantic])["boundary_status"] == "incomplete"
    reversed_end = {**end, "lsl_timestamp": 0.5}
    assert _match(tmp_path, [start, reversed_end], [semantic])["boundary_status"] == "corrupt"


def test_semantic_or_condition_link_conflict_is_corrupt(tmp_path: Path):
    semantic, start, end = _events("run-1")
    bad = {**end, "condition_id": "different"}
    assert _match(tmp_path, [start, bad], [semantic])["boundary_status"] == "corrupt"


def test_extraction_package_has_no_analysis_hardware_api_or_reporting_imports():
    forbidden = ("fastapi", "mne", "scipy", "statistics", "eeg.reporting", "eeg.app_runtime", "eeg.hardware")
    root = Path(__file__).resolve().parents[1] / "eeg" / "extraction"
    imported = []
    for path in root.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
    assert not [name for name in imported if name.startswith(forbidden)]


def test_live_integrity_preserves_rails_gaps_and_excluded_malformed_identity(tmp_path: Path):
    eeg_path = tmp_path / "continuous_eeg.csv"
    with eeg_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["lsl_timestamp", *[f"CH{i}" for i in range(1, 17)]])
        writer.writerow([1.0, 999.0, *range(1, 16)])
        writer.writerow([2.0, *range(16)])
    index_path = tmp_path / "wireless_row_index.v1.csv"
    fields = ["source_row_index", "persisted_row_index", "source_sample_identity", "packet_counter", "quality_status_bitmask", "rail_channel_mask", "discontinuity_id", "anomaly_record_id"]
    with index_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields); writer.writeheader()
        writer.writerows([
            dict(zip(fields, [0, 0, "wireless:0", 10, 3, 1, 7, "rail-episode-start"])),
            dict(zip(fields, [1, "", "wireless:malformed:1", 11, 4, 0, 7, "short-row-1"])),
            dict(zip(fields, [2, 1, "wireless:2", 14, 129, 0, 8, "packet-gap-1"])),
        ])
    summary = tmp_path / "wireless_summary.v1.json"
    summary.write_text(json.dumps({"status": "complete", "failure": None}), encoding="utf-8")
    rows = read_live(eeg_path, index_path, summary)
    assert rows.values.shape == (2, 16)
    assert rows.values[0, 0] == 999.0
    assert rows.source_map[0]["rail_channel_mask"] == 1
    assert rows.source_map[1]["packet_counter"] == 14
    assert rows.source_map[1]["discontinuity_id"] == 8
    assert "wireless:malformed:1" in rows.identity_dictionary
    assert "short-row-1" in rows.anomaly_dictionary
    assert not np.any(np.all(rows.values == 0.0, axis=1))
