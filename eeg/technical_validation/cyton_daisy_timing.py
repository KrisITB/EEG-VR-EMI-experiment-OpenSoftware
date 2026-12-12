"""QC-only Cyton/Daisy Wireless timing reconstruction.

The evaluator compares each Wireless group with values reconstructed from the
same group's simultaneous physical SD samples.  It never changes either data
source and never supplies a correction to scientific processing.
"""

from __future__ import annotations

import json
import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from eeg.acquisition.io import atomic_write_bytes, atomic_write_json
from eeg.acquisition.openbci_sd import OPENBCI_ADS1299_SCALE_UV
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.cyton_firmware import parsed_firmware_versions


WORKFLOW_PROFILE = "technical_validation_cyton_daisy_timing.v1"
RESULT_SCHEMA = "technical_validation_cyton_daisy_timing_result.v1"
METHOD_ID = "cyton_daisy_sd250_wireless125_reconstruction.v1"
RECORDING_DURATION_S = 25.0
WIRELESS_RATE_HZ = 125.0
SD_RATE_HZ = 250.0
SUPPORTED_STOCK_FIRMWARE_VERSION = "v3.1.2"
SUPPORTED_FIRMWARE_QUERY_SOURCE = "prepared BoardShim config_board('V') response"
SUPPORTED_FIRMWARE_QUERY_OWNER = "automatic_connection_setup"

DOCUMENTED_MODEL = "brainflow_5_22_2_even_daisy_then_odd_cyton.v1"
MODEL_DAISY_SHIFTS = {
    DOCUMENTED_MODEL: 0,
    "daisy_previous_wireless_row.v1": -1,
    "daisy_following_wireless_row.v1": 1,
}
MODEL_TIMING_MS = {
    model: -4.0 + (8.0 * shift) for model, shift in MODEL_DAISY_SHIFTS.items()
}

SOURCE_REFERENCES = (
    {
        "owner": "OpenBCI",
        "kind": "official_documentation",
        "url": "https://docs.openbci.com/Cyton/CytonDataFormat/",
        "assertion": "250-SPS Board/Daisy acquisition; odd Board and even Daisy packets; current/previous averaging",
    },
    {
        "owner": "OpenBCI",
        "kind": "official_source",
        "repository": "OpenBCI/OpenBCI_Cyton_Library",
        "commit": "24e1c4269b60c3bec6d831bca03cae42f267b3c6",
        "path": "OpenBCI_32bit_Library.cpp",
        "url": "https://github.com/OpenBCI/OpenBCI_Cyton_Library/blob/24e1c4269b60c3bec6d831bca03cae42f267b3c6/OpenBCI_32bit_Library.cpp",
        "assertion": "mean arrays average last/current samples and serial parity sends odd Board, even Daisy",
    },
    {
        "owner": "BrainFlow",
        "kind": "official_source",
        "version": "5.22.2",
        "commit": "bf1dbb3fe5c689bff6ac1f6f870da2f9f039aba5",
        "path": "src/board_controller/openbci/cyton_daisy.cpp",
        "url": "https://github.com/brainflow-dev/brainflow/blob/bf1dbb3fe5c689bff6ac1f6f870da2f9f039aba5/src/board_controller/openbci/cyton_daisy.cpp",
        "assertion": "even Daisy packet is retained, following odd Cyton packet commits one 16-channel row",
    },
)


@dataclass(frozen=True)
class TimingAssessmentPolicy:
    """Conservative, predeclared engineering classification thresholds."""

    minimum_rows: int = 250
    minimum_observable_std_uv: float = 1e-6
    maximum_supported_nrmse: float = 0.25
    minimum_runner_up_ratio: float = 2.0
    minimum_consistent_channels: int = 6


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _finite_rows(value: Any, *, width: int) -> list[list[float]] | None:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return None
    rows: list[list[float]] = []
    for row in value:
        if not isinstance(row, Sequence) or isinstance(row, (str, bytes)) or len(row) != width:
            return None
        try:
            numeric = [float(item) for item in row]
        except (TypeError, ValueError):
            return None
        if any(not math.isfinite(item) for item in numeric):
            return None
        rows.append(numeric)
    return rows


def _correlation(left: Sequence[float], right: Sequence[float]) -> float | None:
    if len(left) < 2 or len(left) != len(right):
        return None
    mean_left = statistics.fmean(left)
    mean_right = statistics.fmean(right)
    centered_left = [item - mean_left for item in left]
    centered_right = [item - mean_right for item in right]
    denominator = math.sqrt(
        math.fsum(item * item for item in centered_left)
        * math.fsum(item * item for item in centered_right)
    )
    if denominator <= 0.0:
        return None
    return math.fsum(a * b for a, b in zip(centered_left, centered_right)) / denominator


def _channel_metric(observed: Sequence[float], predicted: Sequence[float]) -> dict[str, Any]:
    residuals = [a - b for a, b in zip(observed, predicted)]
    rmse = math.sqrt(math.fsum(item * item for item in residuals) / len(residuals))
    mae = math.fsum(abs(item) for item in residuals) / len(residuals)
    variation = statistics.pstdev(predicted)
    return {
        "sample_count": len(residuals),
        "rmse_uv": rmse,
        "mae_uv": mae,
        "predicted_std_uv": variation,
        "normalized_rmse": rmse / variation if variation > 0.0 else None,
        "correlation": _correlation(observed, predicted),
    }


def reconstruct_firmware_mean_uv(left_uv: float, right_uv: float) -> float:
    """Reproduce PIC32 signed-integer division before BrainFlow scaling."""

    left_count = round(float(left_uv) / OPENBCI_ADS1299_SCALE_UV)
    right_count = round(float(right_uv) / OPENBCI_ADS1299_SCALE_UV)
    mean_count = math.trunc((left_count + right_count) / 2.0)
    return float(mean_count) * OPENBCI_ADS1299_SCALE_UV


def _median(values: Sequence[float | None]) -> float | None:
    finite = [float(value) for value in values if value is not None and math.isfinite(float(value))]
    return statistics.median(finite) if finite else None


def _model_summary(channels: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return {
        "channel_count": len(channels),
        "median_rmse_uv": _median([item["rmse_uv"] for item in channels]),
        "median_mae_uv": _median([item["mae_uv"] for item in channels]),
        "median_normalized_rmse": _median([item["normalized_rmse"] for item in channels]),
        "median_correlation": _median([item["correlation"] for item in channels]),
        "median_predicted_std_uv": _median([item["predicted_std_uv"] for item in channels]),
    }


def _base_result(evidence: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": RESULT_SCHEMA,
        "method_id": METHOD_ID,
        "purpose": "TECHNICAL_VALIDATION",
        "scientific_authority": False,
        "main_slot_effect": "none",
        "workflow_id": evidence.get("workflow_id"),
        "workflow_profile": WORKFLOW_PROFILE,
        "run_id": evidence.get("run_id"),
        "evidence_id": evidence.get("evidence_id"),
        "created_at": _now(),
        "software_provenance": dict(evidence.get("software_provenance") or {}),
        "hardware_identity": dict(evidence.get("hardware_identity") or {}),
        "sample_rates_hz": {"physical_sd": SD_RATE_HZ, "wireless": WIRELESS_RATE_HZ},
        "wireless_source_identity": evidence.get("wireless_source_identity"),
        "sd_source_identity": evidence.get("sd_source_identity"),
        "phase4b_alignment_identity": evidence.get("phase4b_alignment_identity"),
        "documented_transport": {
            "model": DOCUMENTED_MODEL,
            "physical_ads1299_rate_hz": SD_RATE_HZ,
            "wireless_row_rate_hz": WIRELESS_RATE_HZ,
            "packet_order": "even Daisy packet, then following odd Cyton packet",
            "averaging": "integer mean of current and previous 250-SPS samples in firmware",
            "brainflow_pairing": "retain even Daisy; commit after following odd Cyton",
            "cyton_effective_time_samples_from_even_counter": 0.5,
            "daisy_effective_time_samples_from_even_counter": -0.5,
            "documented_expected_daisy_minus_cyton_ms": -4.0,
            "source_scope": "stock OpenBCI Cyton+Daisy serial Wireless path with BrainFlow 5.22.2",
            "supported_stock_identity": {
                "brainflow_board_id": 2,
                "board_family": "Cyton+Daisy",
                "firmware_version": SUPPORTED_STOCK_FIRMWARE_VERSION,
                "firmware_query_status": "established",
                "firmware_identity_source_reference": SUPPORTED_FIRMWARE_QUERY_SOURCE,
                "firmware_identity_recorded_by": SUPPORTED_FIRMWARE_QUERY_OWNER,
                "firmware_physical_query_performed": True,
            },
            "unresolved_source_ambiguity": None,
            "source_references": [dict(item) for item in SOURCE_REFERENCES],
        },
        "evaluated_fixed_models": [
            {
                "model": model,
                "daisy_row_shift_from_documented": shift,
                "daisy_minus_cyton_ms": MODEL_TIMING_MS[model],
            }
            for model, shift in MODEL_DAISY_SHIFTS.items()
        ],
        "timing_sign_convention": (
            "daisy_minus_cyton_ms = effective_time_daisy - effective_time_cyton; "
            "positive means Daisy is represented later"
        ),
        "correction_applied": False,
    }


def _invalid(result: dict[str, Any], classification: str, reason: str) -> dict[str, Any]:
    result.update(
        classification=classification,
        status="not_evaluable",
        observed_best_model=None,
        observed_daisy_minus_cyton_ms=None,
        row_shift_interpretation=None,
        limitations=[reason],
        operator_interpretation=reason,
        candidate_review_required=False,
    )
    return result


def _continuity_valid(stream: Mapping[str, Any], expected_rate: float) -> bool:
    if float(stream.get("sample_rate_hz") or -1) != expected_rate:
        return False
    if stream.get("continuity_status") != "complete":
        return False
    continuity = stream.get("continuity")
    return not isinstance(continuity, Sequence) or all(bool(item) for item in continuity)


def _supported_stock_firmware_identity(hardware: Mapping[str, Any]) -> bool:
    raw_response = hardware.get("firmware_raw_response")
    return bool(
        hardware.get("brainflow_board_id") == 2
        and hardware.get("board_family") == "Cyton+Daisy"
        and hardware.get("firmware_version") == SUPPORTED_STOCK_FIRMWARE_VERSION
        and hardware.get("firmware_query_status") == "established"
        and hardware.get("firmware_identity_source_reference")
        == SUPPORTED_FIRMWARE_QUERY_SOURCE
        and hardware.get("firmware_identity_recorded_by")
        == SUPPORTED_FIRMWARE_QUERY_OWNER
        and hardware.get("firmware_physical_query_performed") is True
        and hardware.get("firmware_query_outcome_reason")
        == "one_unique_semantic_version"
        and parsed_firmware_versions(raw_response)
        == {SUPPORTED_STOCK_FIRMWARE_VERSION}
    )


def _anchor_indices(evidence: Mapping[str, Any], wireless_count: int, sd_count: int) -> list[int] | None:
    explicit = evidence.get("wireless_to_sd_even_indices")
    if isinstance(explicit, Sequence) and len(explicit) == wireless_count:
        try:
            values = [int(item) for item in explicit]
        except (TypeError, ValueError):
            return None
        if all(1 <= value < sd_count - 1 for value in values) and all(
            right == left + 2 for left, right in zip(values, values[1:])
        ):
            return values
    return None


def resolve_counter_anchors(
    wireless: Mapping[str, Any],
    sd_rows: Sequence[Any],
    *,
    intercept_s: float,
    seconds_per_sample: float,
) -> list[int]:
    """Bind BrainFlow even package counters to exact physical SD rows.

    Phase 4B is used only to choose the correct counter occurrence across
    wraps.  Once the first exact match is selected, both counter sequences
    must remain continuous and every later anchor must be exactly two SD rows
    later.  No interpolation or lag search is performed.
    """

    counters = wireless.get("packet_counters")
    timestamps = wireless.get("timestamps_s")
    if not isinstance(counters, Sequence) or not isinstance(timestamps, Sequence):
        raise ValueError("Wireless package counters and timestamps are required")
    if len(counters) != len(timestamps) or not counters:
        raise ValueError("Wireless counter/timestamp lengths do not match")
    try:
        packet_counters = [int(item) for item in counters]
        host_times = [float(item) for item in timestamps]
    except (TypeError, ValueError) as exc:
        raise ValueError("Wireless counters or timestamps are invalid") from exc
    if any(counter % 2 for counter in packet_counters):
        raise ValueError("BrainFlow Cyton-Daisy rows must expose the even Daisy package counter")
    if any(right % 256 != (left + 2) % 256 for left, right in zip(packet_counters, packet_counters[1:])):
        raise ValueError("Wireless package counters are not continuous at two packets per row")
    if any(right <= left for left, right in zip(host_times, host_times[1:])):
        raise ValueError("Wireless timestamps are not strictly increasing")
    if not math.isfinite(float(intercept_s)) or not math.isfinite(float(seconds_per_sample)):
        raise ValueError("Phase 4B affine coefficients are invalid")
    if float(seconds_per_sample) <= 0.0:
        raise ValueError("Phase 4B seconds per sample must be positive")

    sd_counters = [int(row.board_sample_counter) for row in sd_rows]
    if any(right % 256 != (left + 1) % 256 for left, right in zip(sd_counters, sd_counters[1:])):
        raise ValueError("SD package counters are not continuous")
    first_counter = packet_counters[0]
    candidates = [index for index, counter in enumerate(sd_counters) if counter == first_counter]
    if not candidates:
        raise ValueError("The first Wireless package counter is absent from SD")
    first = min(
        candidates,
        key=lambda index: abs(
            math.fsum((float(intercept_s), float(seconds_per_sample) * index)) - host_times[0]
        ),
    )
    anchors = [first + 2 * offset for offset in range(len(packet_counters))]
    if anchors[-1] >= len(sd_rows):
        raise ValueError("The matched SD interval does not cover the Wireless interval")
    if any(sd_counters[index] != packet_counters[offset] for offset, index in enumerate(anchors)):
        raise ValueError("Wireless and SD package counters disagree after the Phase 4B anchor")
    return anchors


def assess_cyton_daisy_timing(
    evidence: Mapping[str, Any], policy: TimingAssessmentPolicy | None = None
) -> dict[str, Any]:
    """Evaluate exact server-owned Wireless/SD evidence against fixed models."""

    policy = policy or TimingAssessmentPolicy()
    result = _base_result(evidence)
    software = evidence.get("software_provenance") or {}
    hardware = evidence.get("hardware_identity") or {}
    if str(software.get("brainflow_version") or "") != "5.22.2":
        return _invalid(result, "invalid_recording", "BrainFlow 5.22.2 provenance is required")
    if int(hardware.get("configured_channel_count") or 0) != 16:
        return _invalid(result, "invalid_recording", "A recorded 16-channel Cyton+Daisy configuration is required")
    if not _supported_stock_firmware_identity(hardware):
        return _invalid(
            result,
            "invalid_recording",
            "The automatically queried, source-pinned stock Cyton+Daisy firmware identity is required",
        )
    wireless = evidence.get("wireless")
    sd = evidence.get("sd")
    if not isinstance(wireless, Mapping) or not isinstance(sd, Mapping):
        return _invalid(result, "invalid_recording", "Wireless and SD evidence are both required")
    association = evidence.get("sd_association") or {}
    if association.get("state") != "matched_complete" or association.get("canonical_run_id") != evidence.get("run_id"):
        return _invalid(result, "invalid_recording", "The physical SD evidence is not the exact matched Run")
    alignment = evidence.get("phase4b_alignment") or {}
    if not (
        alignment.get("fit_available") is True
        and alignment.get("run_complete") is True
        and alignment.get("residual_qc_eligible") is True
        and alignment.get("host_clock_domain") == "lsl_local_clock.v1"
        and isinstance(alignment.get("primary_fit"), Mapping)
    ):
        return _invalid(result, "not_evaluable_missing_phase4b", "A valid primary Phase 4B affine authority is required")
    if wireless.get("server_owned") is not True or sd.get("server_owned") is not True:
        return _invalid(result, "invalid_recording", "Only server-owned saved evidence is evaluable")
    if not _continuity_valid(wireless, WIRELESS_RATE_HZ):
        return _invalid(result, "invalid_recording", "Wireless row or packet continuity is invalid")
    if not _continuity_valid(sd, SD_RATE_HZ):
        return _invalid(result, "invalid_recording", "Physical SD row continuity is invalid")

    wireless_rows = _finite_rows(wireless.get("channels_uv"), width=16)
    sd_rows = _finite_rows(sd.get("channels_uv"), width=16)
    if wireless_rows is None or sd_rows is None:
        return _invalid(result, "invalid_recording", "Wireless or SD channels are malformed or nonfinite")
    anchors = _anchor_indices(evidence, len(wireless_rows), len(sd_rows))
    if anchors is None:
        return _invalid(result, "invalid_recording", "Exact Wireless-to-SD packet-counter anchors are unavailable or discontinuous")
    usable = [index for index, anchor in enumerate(anchors) if 3 <= anchor < len(sd_rows) - 2]
    if len(usable) < policy.minimum_rows:
        return _invalid(result, "invalid_recording", f"Fewer than {policy.minimum_rows} edge-safe paired rows are available")

    per_model: dict[str, Any] = {}
    per_channel: dict[str, dict[str, Any]] = {f"CH{channel + 1}": {} for channel in range(16)}
    for model, daisy_shift in MODEL_DAISY_SHIFTS.items():
        group_metrics: dict[str, Any] = {}
        for group, channel_range in (("cyton", range(8)), ("daisy", range(8, 16))):
            channels = []
            for channel in channel_range:
                observed: list[float] = []
                predicted: list[float] = []
                for wireless_index in usable:
                    anchor = anchors[wireless_index]
                    if group == "cyton":
                        left, right = anchor, anchor + 1
                    else:
                        shifted = anchor + (2 * daisy_shift)
                        left, right = shifted - 1, shifted
                    if not (0 <= left < len(sd_rows) and 0 <= right < len(sd_rows)):
                        return _invalid(
                            result,
                            "invalid_recording",
                            "A fixed timing model would index outside the matched physical SD interval",
                        )
                    observed.append(wireless_rows[wireless_index][channel])
                    predicted.append(reconstruct_firmware_mean_uv(sd_rows[left][channel], sd_rows[right][channel]))
                metric = _channel_metric(observed, predicted)
                metric.update(channel=f"CH{channel + 1}", group=group)
                channels.append(metric)
                per_channel[f"CH{channel + 1}"][model] = dict(metric)
            group_metrics[group] = {"channels": channels, "summary": _model_summary(channels)}
        combined = [
            item["normalized_rmse"]
            for group in group_metrics.values()
            for item in group["channels"]
            if item["normalized_rmse"] is not None
        ]
        per_model[model] = {
            "daisy_row_shift_from_documented": daisy_shift,
            "daisy_minus_cyton_ms": MODEL_TIMING_MS[model],
            "cyton": group_metrics["cyton"],
            "daisy": group_metrics["daisy"],
            "median_channel_normalized_rmse": _median(combined),
        }
    result["per_model_metrics"] = per_model
    result["per_channel_metrics"] = per_channel
    result["cyton_group_summary"] = per_model[DOCUMENTED_MODEL]["cyton"]["summary"]

    documented_cyton = per_model[DOCUMENTED_MODEL]["cyton"]
    cyton_observable = sum(
        item["predicted_std_uv"] >= policy.minimum_observable_std_uv
        for item in documented_cyton["channels"]
    )
    daisy_observable = sum(
        item["predicted_std_uv"] >= policy.minimum_observable_std_uv
        for item in per_model[DOCUMENTED_MODEL]["daisy"]["channels"]
    )
    if min(cyton_observable, daisy_observable) < policy.minimum_consistent_channels:
        return _invalid(
            result,
            "inconclusive_insufficient_observability",
            "Too few channels contain enough temporal variation to distinguish fixed pairing models",
        )

    cyton_supported = sum(
        item["normalized_rmse"] is not None
        and item["normalized_rmse"] <= policy.maximum_supported_nrmse
        for item in documented_cyton["channels"]
    )
    if cyton_supported < policy.minimum_consistent_channels:
        return _invalid(
            result,
            "inconsistent_group_pairing",
            "Cyton Wireless values do not consistently match the source-pinned SD reconstruction",
        )

    daisy_scores = {
        model: value["daisy"]["summary"]["median_normalized_rmse"]
        for model, value in per_model.items()
    }
    if any(value is None for value in daisy_scores.values()):
        return _invalid(result, "inconclusive_insufficient_observability", "Daisy normalized residuals are unavailable")
    ordered = sorted(daisy_scores, key=lambda model: (float(daisy_scores[model]), model))
    winner, runner_up = ordered[:2]
    winner_score = float(daisy_scores[winner])
    runner_score = float(daisy_scores[runner_up])
    channel_wins = 0
    anomalous_channels = []
    for channel in range(8, 16):
        key = f"CH{channel + 1}"
        scores = {
            model: per_channel[key][model]["normalized_rmse"] for model in MODEL_DAISY_SHIFTS
        }
        finite = {model: float(value) for model, value in scores.items() if value is not None}
        channel_winner = min(finite, key=lambda model: (finite[model], model)) if finite else None
        if channel_winner == winner and finite[channel_winner] <= policy.maximum_supported_nrmse:
            channel_wins += 1
        else:
            anomalous_channels.append(key)
    result["daisy_group_summary"] = per_model[winner]["daisy"]["summary"]
    result["model_selection"] = {
        "winner": winner,
        "winner_median_normalized_rmse": winner_score,
        "runner_up": runner_up,
        "runner_up_median_normalized_rmse": runner_score,
        "runner_up_ratio": runner_score / max(winner_score, 1e-15),
        "consistent_daisy_channels": channel_wins,
        "required_consistent_channels": policy.minimum_consistent_channels,
        "anomalous_channels": anomalous_channels,
        "maximum_supported_nrmse": policy.maximum_supported_nrmse,
        "minimum_runner_up_ratio": policy.minimum_runner_up_ratio,
    }
    if (
        winner_score > policy.maximum_supported_nrmse
        or channel_wins < policy.minimum_consistent_channels
    ):
        return _invalid(result, "inconsistent_group_pairing", "The best Daisy model is not consistent across enough channels")
    if runner_score / max(winner_score, 1e-15) < policy.minimum_runner_up_ratio:
        return _invalid(result, "inconclusive_models_not_separable", "The fixed models are not separated by the predeclared residual criterion")

    row_shift = MODEL_DAISY_SHIFTS[winner]
    classification = (
        "documented_model_supported" if winner == DOCUMENTED_MODEL
        else "alternate_adjacent_pairing_supported"
    )
    result.update(
        status="candidate_review_required",
        classification=classification,
        observed_best_model=winner,
        observed_daisy_minus_cyton_ms=MODEL_TIMING_MS[winner],
        row_shift_interpretation={
            "daisy_rows_from_documented": row_shift,
            "wireless_row_ms": 8.0,
            "adjacent_row_difference_from_documented_ms": 8.0 * row_shift,
        },
        limitations=[
            "This is QC-only engineering evidence from the exact saved recording.",
            "ADS1299 TESTSIG phase and environmental 50-Hz phase were not used as timing authorities.",
        ],
        operator_interpretation=(
            "The documented BrainFlow/OpenBCI model is supported; investigator review is still required."
            if winner == DOCUMENTED_MODEL
            else "An adjacent-row guard model fits better; treat this only as a candidate interpretation pending review."
        ),
        candidate_review_required=True,
    )
    return result


def publish_timing_result(result: Mapping[str, Any], *, root: str | Path) -> dict[str, Any]:
    """Persist an immutable ordinary JSON result and concise human-readable note."""

    destination = Path(root).resolve(strict=False)
    destination.mkdir(parents=True, exist_ok=True)
    identity = canonical_json_sha256(dict(result))
    filename_token = identity.replace(":", "-")[:23]
    json_path = destination / f"cyton_daisy_timing_result_{filename_token}.v1.json"
    note_path = destination / f"cyton_daisy_timing_result_{filename_token}.md"
    if json_path.exists() or note_path.exists():
        raise FileExistsError("timing result publication already exists")
    atomic_write_json(json_path, dict(result), canonical=True)
    observed = result.get("observed_daisy_minus_cyton_ms")
    note = (
        "# Cyton-Daisy timing technical validation\n\n"
        "Purpose: TECHNICAL_VALIDATION (QC only)\n\n"
        f"Classification: {result.get('classification')}\n\n"
        f"Documented model: {DOCUMENTED_MODEL} (-4.0 ms Daisy-Cyton)\n\n"
        f"Observed model: {result.get('observed_best_model') or 'none'}\n\n"
        f"Observed Daisy-Cyton: {observed if observed is not None else 'not supported'} ms\n\n"
        "Correction applied: false\n\n"
        "No Cyton-Daisy timing correction has been applied.\n"
    )
    atomic_write_bytes(note_path, note.encode("utf-8"))
    return {
        "schema_version": "technical_validation_cyton_daisy_timing_publication.v1",
        "result_id": identity,
        "result_path": str(json_path),
        "human_readable_path": str(note_path),
        "result_digest": identity,
    }


__all__ = [
    "DOCUMENTED_MODEL", "METHOD_ID", "MODEL_DAISY_SHIFTS", "MODEL_TIMING_MS",
    "RECORDING_DURATION_S", "RESULT_SCHEMA", "SOURCE_REFERENCES", "TimingAssessmentPolicy",
    "WORKFLOW_PROFILE", "assess_cyton_daisy_timing", "publish_timing_result",
    "reconstruct_firmware_mean_uv", "resolve_counter_anchors",
]
