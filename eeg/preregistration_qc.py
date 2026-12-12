"""Hard run-level quality gates defined by ``preregistration.md``.

The experiment uses epochs as the unit of analysis and does not permit channel
repair, epoch imputation, or incomplete runs.  This module keeps those rules in
one place so both Data Management and the report engine enforce the same gate.
"""

from __future__ import annotations

import csv
import math
from collections import Counter
from itertools import permutations
from pathlib import Path
from typing import Optional

from eeg.contracts.scientific_design import EXPERIMENT1_DESIGN, REFRESH_RATES_HZ
from eeg.rail_detection import RAILED_UV_THRESHOLD, rail_channel_mask
from eeg.phantom_impedance_policy import (
    PhantomImpedancePolicyError,
    load_active_phantom_impedance_policy,
    normalize_impedance_input_type,
    phase_absolute_max_kohm,
)


ALIASING_HYPOTHESIS = "aliasing_nyquist_proof"
# Recorded decision (operator), resolving finding EEG-01:
# QC follows the acquisition policy -- one source of truth. The historical
# wet-scalp 6.0 kOhm preflight / 10.0 kOhm postflight constants that used to live
# here have been removed. The numeric ceiling now comes from the versioned policy
# authority via ``phase_absolute_max_kohm``; the amendment record
# ``experiment1.phantom_contact_impedance.amendment.v1`` names that policy as the
# successor to the 6/10 pair. No limit is defined in this module.
#
# There is no approved contact-impedance limit for human/wet-scalp input in this
# study's documents, and human input is unsupported for Experiment 1 collection,
# so that limit is reported as ``not_in_scope`` rather than guessed.
NOT_IN_SCOPE_LIMIT_SOURCE = "not_in_scope"
# Epochs in one Run, read from the design authority rather than re-typed.  The
# montage size below is frozen in the preregistration too (the 16-channel
# arrangement), but it has no field in ``EXPERIMENT1_DESIGN`` today, so it stays
# a literal here -- treat it as a preregistered parameter, not as plumbing.
MAIN_EXPERIMENT_EPOCH_COUNT = EXPERIMENT1_DESIGN.epochs_per_run
MAIN_EXPERIMENT_CHANNEL_COUNT = 16
MAIN_EXPERIMENT_REFRESH_RATES = REFRESH_RATES_HZ
# Historical import aliases.
FORMAL_EPOCH_COUNT = MAIN_EXPERIMENT_EPOCH_COUNT
FORMAL_CHANNEL_COUNT = MAIN_EXPERIMENT_CHANNEL_COUNT
FORMAL_REFRESH_RATES = MAIN_EXPERIMENT_REFRESH_RATES

_BAD_IMPEDANCE_STATUSES = {
    "BAD",
    "FAIR",
    "NO CONTACT",
    "RAILED",
    "SKIPPED_RAILED",
}


def preregistration_run_qc(run_dir: Path, manifest: dict) -> dict:
    """Return the deterministic preregistration inclusion decision for a run."""

    run_dir = Path(run_dir)
    if str(manifest.get("hypothesis_name") or "") != ALIASING_HYPOTHESIS:
        return {"applicable": False, "valid": True, "blockers": [], "warnings": []}

    planned_epochs = _planned_epoch_count(manifest)
    formal_run = planned_epochs >= MAIN_EXPERIMENT_EPOCH_COUNT
    blockers: list[str] = []
    warnings: list[str] = []

    dataset = manifest.get("dataset") or {}
    if dataset.get("preregistration_valid") is False:
        blockers.extend(str(item) for item in dataset.get("exclusion_reasons") or [])
    if manifest.get("abort_reason") or str(manifest.get("status") or "").lower() == "aborted":
        blockers.append("Run was aborted.")
    if any(
        str(event.get("event") or "") == "operator_impedance_override"
        for event in manifest.get("events") or []
        if isinstance(event, dict)
    ):
        blockers.append("Pre-flight impedance was overridden; the declared input-specific contact policy does not permit an override.")

    config = manifest.get("config") if isinstance(manifest.get("config"), dict) else {}
    declared_input = config.get("input_type") or manifest.get("input_type")
    input_type = (
        "legacy_historical_record"
        if declared_input is None
        else normalize_impedance_input_type(declared_input)
    )
    policy: Optional[dict] = None
    policy_error: Optional[str] = None
    if input_type == "watermelon_phantom" or str(declared_input or "") == "synthetic_fixture" or input_type == "legacy_historical_record":
        try:
            policy = load_active_phantom_impedance_policy()
        except PhantomImpedancePolicyError as exc:
            policy_error = str(exc)

    if policy_error is not None:
        # Fail closed: without the authority record there is no limit in force,
        # and no number may be invented here to stand in for it.
        reason = f"Contact-impedance policy authority is unavailable: {policy_error}"
        pre = _not_applicable_impedance_phase("pre", reason, blocker=True)
        post = _not_applicable_impedance_phase("post", reason, blocker=True)
    elif input_type == "watermelon_phantom":
        pre = _impedance_phase_qc(manifest, "pre", policy=policy, formal_run=formal_run)
        post = _impedance_phase_qc(manifest, "post", policy=policy, formal_run=formal_run)
        _append_phantom_balance_and_change_failures(manifest, pre, post)
    elif input_type == "dummy_load":
        pre = _not_applicable_impedance_phase("pre", "Dummy-load fixture authority is not declared")
        post = _not_applicable_impedance_phase("post", "Dummy-load fixture authority is not declared")
    elif str(declared_input or "") == "synthetic_fixture" or input_type == "legacy_historical_record":
        # Synthetic and legacy compatibility records inherit the same successor
        # authority; the historical 6/10 kOhm pair they used to be judged against
        # was removed by recorded decisi.
        pre = _impedance_phase_qc(manifest, "pre", policy=policy, formal_run=formal_run)
        post = _impedance_phase_qc(manifest, "post", policy=policy, formal_run=formal_run)
    else:
        reason = "Human or other input is unsupported for formal Experiment 1 collection"
        pre = _not_applicable_impedance_phase("pre", reason, blocker=formal_run)
        post = _not_applicable_impedance_phase("post", reason, blocker=formal_run)
    blockers.extend(pre["blockers"])
    blockers.extend(post["blockers"])
    warnings.extend(pre["warnings"])
    warnings.extend(post["warnings"])

    starts, ends = _condition_event_counts(manifest)
    if planned_epochs:
        if starts != planned_epochs or ends != planned_epochs:
            blockers.append(
                f"Stimulus marker set is incomplete ({starts} starts and {ends} ends; expected {planned_epochs} each)."
            )
    elif formal_run:
        blockers.append("Planned stimulus epoch count is missing.")
    if formal_run:
        if planned_epochs != MAIN_EXPERIMENT_EPOCH_COUNT:
            blockers.append(
                f"Main Experiment 1 plan contains {planned_epochs} epochs; preregistration requires exactly {MAIN_EXPERIMENT_EPOCH_COUNT}."
            )
        start_rates = _condition_start_rates(manifest)
        rate_counts = Counter(start_rates)
        expected_counts = {rate: MAIN_EXPERIMENT_EPOCH_COUNT // len(MAIN_EXPERIMENT_REFRESH_RATES) for rate in MAIN_EXPERIMENT_REFRESH_RATES}
        if dict(sorted(rate_counts.items())) != expected_counts:
            blockers.append(
                "Formal H1 condition allocation is not exactly 24 epochs each at 72, 80, 90, and 120 Hz."
            )
        if len(start_rates) == MAIN_EXPERIMENT_EPOCH_COUNT:
            observed_permutations = Counter(
                tuple(start_rates[index : index + len(MAIN_EXPERIMENT_REFRESH_RATES)])
                for index in range(0, MAIN_EXPERIMENT_EPOCH_COUNT, len(MAIN_EXPERIMENT_REFRESH_RATES))
            )
            expected_permutations = Counter(permutations(MAIN_EXPERIMENT_REFRESH_RATES))
            if observed_permutations != expected_permutations:
                blockers.append("Formal H1 run does not contain each of the 24 refresh-rate permutations exactly once.")

    live_continuity = _live_continuity_qc(run_dir, manifest, formal_run=formal_run)
    blockers.extend(live_continuity["blockers"])
    warnings.extend(live_continuity["warnings"])

    unique_blockers = list(dict.fromkeys(item for item in blockers if item))
    unique_warnings = list(dict.fromkeys(item for item in warnings if item))
    return {
        "applicable": True,
        "valid": not unique_blockers,
        "formal_run": formal_run,
        "planned_epoch_count": planned_epochs,
        "blockers": unique_blockers,
        "warnings": unique_warnings,
        "impedance": {"pre": pre, "post": post},
        "live_continuity": live_continuity,
        "rules": {
            "impedance_input_type": input_type,
            "impedance_limit_source": pre.get("limit_source"),
            "phantom_pre_impedance_max_kohm": (
                pre.get("limit_kohm") if input_type == "watermelon_phantom" else None
            ),
            "phantom_post_impedance_max_kohm": (
                post.get("limit_kohm") if input_type == "watermelon_phantom" else None
            ),
            "missing_data_allowed": False,
            "railed_channel_repair_allowed": False,
            "outlier_rejection_allowed": False,
        },
    }


def impedance_exclusion_reasons(
    summary: dict,
    phase: str,
    *,
    limit_kohm: Optional[float],
    required_channel_count: Optional[int] = MAIN_EXPERIMENT_CHANNEL_COUNT,
) -> list[str]:
    """Return channel-level preregistration failures for one impedance result.

    ``limit_kohm`` is a required keyword argument by recorded decisi: the
    caller must name the absolute per-channel ceiling that is in force, so the
    limit that gets published is provably the limit that gets applied. Pass
    ``None`` when no approved absolute-max authority covers the declared input
    type; the status, rail and missing-value checks still run, but no numeric
    comparison is made against an invented number.
    """

    normalized = str(phase or "").strip().lower()
    limit = None if limit_kohm is None else float(limit_kohm)
    channels = (summary or {}).get("channels") or {}
    reasons: list[str] = []
    if required_channel_count is not None and len(channels) != int(required_channel_count):
        reasons.append(
            f"{normalized.title()}-flight impedance contains {len(channels)} channels; expected {int(required_channel_count)}."
        )
    for channel, result in channels.items():
        if not isinstance(result, dict):
            reasons.append(f"{normalized.title()}-flight impedance for {channel} is malformed.")
            continue
        status = str(result.get("status") or "").strip().upper()
        value = _float_or_none(result.get("z_kohm"))
        if status in _BAD_IMPEDANCE_STATUSES or bool(result.get("railed")):
            reasons.append(f"{normalized.title()}-flight channel {channel} is {status or 'invalid'}.")
        elif value is None:
            reasons.append(f"{normalized.title()}-flight impedance is missing for {channel}.")
        elif limit is not None and value > limit:
            reasons.append(
                f"{normalized.title()}-flight impedance for {channel} is {value:.2f} kOhm, above the {limit:.1f} kOhm limit."
            )
    return reasons


def _not_applicable_impedance_phase(
    phase: str, reason: str, *, blocker: bool = False
) -> dict:
    return {
        "phase": phase,
        "available": False,
        "applicable": False,
        "valid": not blocker,
        # No approved absolute-max authority covers this input type, so no number
        # is published. ``not_in_scope`` is deliberate, not a missing value.
        "limit_kohm": None,
        "limit_source": NOT_IN_SCOPE_LIMIT_SOURCE,
        "blockers": [reason] if blocker else [],
        "warnings": [] if blocker else [reason],
        "reason": reason,
    }


def _append_phantom_balance_and_change_failures(
    manifest: dict, pre: dict, post: dict
) -> None:
    phase_values: dict[str, dict[str, float]] = {}
    for phase, result in (("pre", pre), ("post", post)):
        baseline = _baseline(manifest, phase)
        channels = ((baseline.get("summary") or {}).get("channels") or {})
        values = {}
        for channel, item in channels.items():
            value = _float_or_none((item or {}).get("z_kohm") if isinstance(item, dict) else None)
            if value is not None and value > 0:
                values[str(channel)] = value
        phase_values[phase] = values
        if len(values) == 16:
            ordered = sorted(values.values())
            median = (ordered[7] + ordered[8]) / 2.0
            ratio = max(ordered) / median
            result["median_kohm"] = median
            result["maximum_kohm"] = max(ordered)
            result["maximum_to_median_ratio"] = ratio
            if ratio > 3.0:
                result.setdefault("blockers", []).append(
                    f"{phase.title()}flight phantom impedance maximum exceeds 3.0 times the 16-channel median."
                )
                result["valid"] = False
    if set(phase_values.get("pre", {})) == set(phase_values.get("post", {})) and len(phase_values.get("pre", {})) == 16:
        deteriorated = [
            channel for channel, pre_value in phase_values["pre"].items()
            if phase_values["post"][channel] / pre_value > 2.0
        ]
        post["postflight_to_preflight_ratios"] = {
            channel: phase_values["post"][channel] / pre_value
            for channel, pre_value in phase_values["pre"].items()
        }
        if deteriorated:
            post.setdefault("blockers", []).append(
                "Postflight phantom impedance more than doubled for: "
                + ", ".join(deteriorated)
            )
            post["valid"] = False


def mark_manifest_preregistration_invalid(manifest: dict, reasons: list[str]) -> None:
    """Persist a non-destructive exclusion flag on an in-memory run manifest."""

    clean = list(dict.fromkeys(str(reason) for reason in reasons if reason))
    if not clean:
        return
    dataset = manifest.setdefault("dataset", {})
    dataset["active_for_analysis"] = False
    dataset["analysis_ready"] = False
    dataset["preregistration_valid"] = False
    prior = [str(item) for item in dataset.get("exclusion_reasons") or []]
    dataset["exclusion_reasons"] = list(dict.fromkeys([*prior, *clean]))
    manifest["analysis_active"] = False


def _impedance_phase_qc(
    manifest: dict, phase: str, *, policy: Optional[dict], formal_run: bool
) -> dict:
    """Judge one impedance phase against the single-source policy limit.

    The published ``limit_kohm`` is the value handed to
    ``impedance_exclusion_reasons``, so the advertised criterion and the enforced
    criterion cannot drift apart (recorded decisi, finding EEG-01).
    """

    limit = phase_absolute_max_kohm(phase, policy=policy)
    limit_source = str((policy or {}).get("policy_id") or "")
    baseline = _baseline(manifest, phase)
    if not baseline:
        message = f"{phase.title()}-flight impedance baseline is missing."
        return {
            "status": "missing",
            "limit_kohm": limit,
            "limit_source": limit_source,
            "channel_count": 0,
            "blockers": [message],
            "warnings": [],
        }
    summary = baseline.get("summary") if isinstance(baseline, dict) else {}
    channels = (summary or {}).get("channels") if isinstance(summary, dict) else {}
    channels = channels if isinstance(channels, dict) else {}
    failures = impedance_exclusion_reasons(
        summary or {}, phase, limit_kohm=limit, required_channel_count=None
    )
    warnings: list[str] = []
    if formal_run and len(channels) != MAIN_EXPERIMENT_CHANNEL_COUNT:
        failures.append(
            f"{phase.title()}-flight impedance contains {len(channels)} channels; the main-experiment Run requires all {MAIN_EXPERIMENT_CHANNEL_COUNT}."
        )
    elif not channels:
        warnings.append(f"{phase.title()}-flight impedance has legacy metadata but no channel-level values.")
    return {
        "status": "failed" if failures else "complete",
        "limit_kohm": limit,
        "limit_source": limit_source,
        "channel_count": len(channels),
        "blockers": failures,
        "warnings": warnings,
    }


def _live_continuity_qc(run_dir: Path, manifest: dict, *, formal_run: bool) -> dict:
    files = manifest.get("files") or {}
    relative = str(files.get("continuous_eeg") or "continuous_eeg.csv")
    path = _safe_run_path(run_dir, relative)
    if path is None or not path.exists():
        return {"status": "missing", "sample_count": 0, "blockers": ["Live EEG file is missing."], "warnings": []}

    timestamps: list[float] = []
    malformed_rows = 0
    railed_channels: set[str] = set()
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        header = next(reader, [])
        normalized = [str(item).strip().lower() for item in header]
        timestamp_index = next(
            (normalized.index(name) for name in ("lsl_timestamp", "timestamp", "timestamp_s", "time", "time_s") if name in normalized),
            0,
        )
        channel_indices = [
            index
            for index, name in enumerate(header)
            if str(name).strip().upper().startswith(("CH", "EEG"))
        ]
        for row in reader:
            try:
                timestamp = float(row[timestamp_index])
            except (IndexError, TypeError, ValueError):
                malformed_rows += 1
                continue
            timestamps.append(timestamp)
            try:
                channel_values = [float(row[index]) for index in channel_indices]
            except (IndexError, TypeError, ValueError):
                malformed_rows += 1
                continue
            if not math.isfinite(timestamp) or not channel_values or not all(math.isfinite(value) for value in channel_values):
                malformed_rows += 1
                continue
            row_rail_mask = rail_channel_mask(channel_values)
            for position, index in enumerate(channel_indices):
                if row_rail_mask & (1 << position):
                    railed_channels.add(str(header[index]).strip() or f"column_{index}")

    blockers: list[str] = []
    warnings: list[str] = []
    if malformed_rows:
        blockers.append(f"Live EEG contains {malformed_rows} malformed, non-finite, or incomplete sample rows.")
    if railed_channels:
        blockers.append(
            "Live EEG contains amplifier-rail values on " + ", ".join(sorted(railed_channels)) + "."
        )
    if len(timestamps) < 2:
        message = "Live EEG does not contain enough samples to establish continuity."
        (blockers if formal_run else warnings).append(message)
        return {
            "status": "failed" if blockers else "not_evaluable",
            "sample_count": len(timestamps),
            "railed_channels": sorted(railed_channels),
            "blockers": blockers,
            "warnings": warnings,
        }

    sample_rate = _sample_rate(manifest, "lsl") or 125.0
    expected_interval = 1.0 / sample_rate
    gaps = [right - left for left, right in zip(timestamps, timestamps[1:])]
    nonpositive = sum(1 for gap in gaps if gap <= 0)
    dropped_intervals = sum(1 for gap in gaps if gap > expected_interval * 1.5)
    observed_rate = (len(timestamps) - 1) / max(timestamps[-1] - timestamps[0], expected_interval)
    if nonpositive:
        blockers.append(f"Live EEG timestamps are non-monotonic or duplicated at {nonpositive} interval(s).")
    if dropped_intervals:
        blockers.append(f"Live EEG has {dropped_intervals} timestamp gap(s) consistent with missing telemetry samples.")
    if formal_run and abs(observed_rate - sample_rate) / sample_rate > 0.01:
        blockers.append(
            f"Live EEG effective sample rate is {observed_rate:.3f} Hz; expected {sample_rate:.3f} Hz within 1%."
        )
    return {
        "status": "complete" if not blockers else "failed",
        "sample_count": len(timestamps),
        "sample_rate_hz": sample_rate,
        "observed_sample_rate_hz": round(observed_rate, 6),
        "nonpositive_interval_count": nonpositive,
        "missing_interval_count": dropped_intervals,
        "railed_channels": sorted(railed_channels),
        "blockers": blockers,
        "warnings": warnings,
    }


def _baseline(manifest: dict, phase: str) -> dict:
    direct = manifest.get(f"impedance_baseline_{phase}")
    if isinstance(direct, dict):
        return direct
    provenance = manifest.get("provenance") or {}
    baselines = provenance.get("impedance_baselines") or {}
    value = baselines.get(phase)
    return value if isinstance(value, dict) else {}


def _condition_event_counts(manifest: dict) -> tuple[int, int]:
    starts = ends = 0
    for event in manifest.get("condition_events") or []:
        if not isinstance(event, dict):
            continue
        event_name = str(event.get("event") or "").lower()
        marker_type = str(event.get("marker_type") or event.get("type") or "").upper()
        starts += int(event_name == "start" or marker_type == "CONDITION_START")
        ends += int(event_name == "end" or marker_type == "CONDITION_END")
    return starts, ends


def _condition_start_rates(manifest: dict) -> list[int]:
    rates: list[int] = []
    for event in manifest.get("condition_events") or []:
        if not isinstance(event, dict):
            continue
        event_name = str(event.get("event") or "").lower()
        marker_type = str(event.get("marker_type") or event.get("type") or "").upper()
        if event_name != "start" and marker_type != "CONDITION_START":
            continue
        condition = event.get("condition") if isinstance(event.get("condition"), dict) else {}
        value = condition.get("rate_hz", event.get("rate_hz"))
        try:
            rates.append(int(value))
        except (TypeError, ValueError):
            continue
    return rates


def _planned_epoch_count(manifest: dict) -> int:
    protocol = manifest.get("protocol") or {}
    config = manifest.get("config") or {}
    sequence = config.get("aliasing_sequence") or {}
    for value in (
        protocol.get("planned_block_count"),
        sequence.get("epoch_count"),
        sequence.get("sequence_length"),
        len(config.get("presentation_order_rates") or []),
    ):
        try:
            count = int(value)
        except (TypeError, ValueError):
            continue
        if count > 0:
            return count
    return 0


def _sample_rate(manifest: dict, source: str) -> Optional[float]:
    value = ((manifest.get("sources") or {}).get(source) or {}).get("sample_rate_hz")
    return _float_or_none(value)


def _safe_run_path(run_dir: Path, relative: str) -> Optional[Path]:
    path = Path(str(relative).replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts:
        return None
    root = Path(run_dir).resolve(strict=False)
    resolved = (root / path).resolve(strict=False)
    if resolved != root and root not in resolved.parents:
        return None
    return resolved


def _float_or_none(value: object) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "ALIASING_HYPOTHESIS",
    "NOT_IN_SCOPE_LIMIT_SOURCE",
    "FORMAL_EPOCH_COUNT",
    "FORMAL_CHANNEL_COUNT",
    "FORMAL_REFRESH_RATES",
    "MAIN_EXPERIMENT_EPOCH_COUNT",
    "MAIN_EXPERIMENT_CHANNEL_COUNT",
    "MAIN_EXPERIMENT_REFRESH_RATES",
    "preregistration_run_qc",
    "impedance_exclusion_reasons",
    "mark_manifest_preregistration_invalid",
]
