"""Tier 4 small version, part (i) check (pm242 ruling 4): read one synthetic Run's saved
features and show, per channel and per recording, that the target-component power rises
at the active rate on CH01/CH02 and not on CH03-CH16.

Usage (read-only; writes nothing)::

    python -m eeg.testing.fp1_fp2_feature_check --workspace <throwaway workspace>

What it compares: for each component (condition x harmonic) with collision-safe controls,
per recording (SD, wireless) and channel, the mean target power over the epochs at the
component's active rate against the registry-weighted mean over its control-rate epochs,
in dB. It uses the ``raw`` processing form so no filter shapes the answer.

What it does NOT show: it is one synthetic Run with a planted, noise-light effect, so it
says nothing about power, false-positive rate or the confirmatory test over 24 Runs; it
does not run the region average, the family tests or the report (part ii does that on
injected features); it does not show that real Quest 2 interference is spatially confined;
and it checks the emulator's own sampling model, not the hardware's.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

STREAMS = ("wireless", "sd")  # eeg.analysis.run_features.STREAMS (axis 1 order)
RAW_PIPELINE_INDEX = 0  # eeg.analysis.processing.PIPELINES[0] == "raw"
TARGET_CHANNELS = (0, 1)  # CH01 (Fp1), CH02 (Fp2)
DEFAULT_RISE_DB = 3.0
#: R-a (PM ruling, 2026-11-29; ledger T-508): 1.5 dB, was 1.0 dB. One CH03-CH16 contrast has an
#: SD of about 0.33 dB (24 active epochs against the control mean, per-epoch coefficient of
#: variation about 0.31). The check takes the LARGEST of 336 contrasts (2 streams x 12
#: components x 14 channels); the median of the largest of 336 |N(0, 0.33 dB)| is about
#: 3.1 SD ~ 1.0 dB, so 1.0 dB sat near the median of pure noise. Observed worst +1.35 dB with
#: off-target power at the noise floor and no sign bias. 1.5 dB is about 4.5 SD of one
#: contrast (noise alone exceeds it in roughly 0.2 % of Runs), and a display effect on
#: CH03-CH16 of the default pattern's size (several dB) still fails. The per-channel
#: assertion is unchanged in form.
DEFAULT_FLAT_TOLERANCE_DB = 1.5


def component_contrasts_db(
    component_power: np.ndarray,
    epoch_conditions: Sequence[int],
    components: Sequence[Mapping[str, Any]],
    *,
    pipeline_index: int = RAW_PIPELINE_INDEX,
) -> list[dict[str, Any]]:
    """Per stream, component and channel: active-rate mean over control mean, in dB.

    ``component_power`` has the saved shape (96 epochs, 2 streams, pipelines, 12
    components, 16 channels). Components without collision-safe controls are skipped.
    """

    power = np.asarray(component_power, dtype=float)
    conditions = np.asarray([int(value) for value in epoch_conditions])
    rows: list[dict[str, Any]] = []
    for stream_index, stream in enumerate(STREAMS):
        for component_index, component in enumerate(components):
            weights = {int(k): float(v) for k, v in (component.get("final_control_weights") or {}).items()}
            if not weights:
                continue
            values = power[:, stream_index, pipeline_index, component_index, :]
            active = conditions == int(component["active_condition_hz"])
            active_mean = np.nanmean(values[active], axis=0)
            control_mean = sum(
                weight * np.nanmean(values[conditions == rate], axis=0)
                for rate, weight in weights.items()
            )
            contrast = 10.0 * np.log10(active_mean / control_mean)
            rows.append({
                "stream": stream,
                "component_id": component["component_id"],
                "active_condition_hz": int(component["active_condition_hz"]),
                "harmonic": int(component["harmonic"]),
                "contrast_db_by_channel": [float(value) for value in contrast],
            })
    return rows


def evaluate(
    rows: Sequence[Mapping[str, Any]],
    *,
    rise_db: float = DEFAULT_RISE_DB,
    flat_tolerance_db: float = DEFAULT_FLAT_TOLERANCE_DB,
) -> dict[str, Any]:
    """Pass when, on both recordings: for each of the four active rates, CH01 and CH02
    both rise by at least ``rise_db`` on that rate's strongest testable component; and
    every CH03-CH16 contrast on every testable component stays within
    +/- ``flat_tolerance_db``. Not every harmonic is required to rise on CH01/CH02:
    some sit near a modelled transfer null on one path (the ADS1299 sinc3 or the
    wireless adjacent average); the table reports them all."""

    failures: list[str] = []
    per_stream: dict[str, Any] = {}
    for stream in STREAMS:
        stream_rows = [row for row in rows if row["stream"] == stream]
        if not stream_rows:
            failures.append(f"{stream}: no testable components")
            continue
        off_target = [
            abs(value)
            for row in stream_rows
            for index, value in enumerate(row["contrast_db_by_channel"])
            if index not in TARGET_CHANNELS
        ]
        worst_off = max(off_target) if off_target else math.inf
        if not worst_off <= flat_tolerance_db:
            failures.append(f"{stream}: CH03-CH16 worst |contrast| {worst_off:.2f} dB > {flat_tolerance_db} dB")
        best_by_rate: dict[int, float] = {}
        for row in stream_rows:
            target = min(row["contrast_db_by_channel"][i] for i in TARGET_CHANNELS)
            rate = int(row["active_condition_hz"])
            best_by_rate[rate] = max(best_by_rate.get(rate, -math.inf), target)
        for rate in (72, 80, 90, 120):
            value = best_by_rate.get(rate)
            if value is None:
                failures.append(f"{stream}: no testable component at {rate} Hz")
            elif not value >= rise_db:
                failures.append(f"{stream}: {rate} Hz best CH01/CH02 rise {value:.2f} dB < {rise_db} dB")
        per_stream[stream] = {
            "worst_off_target_abs_contrast_db": worst_off,
            "best_target_rise_db_by_rate": {str(k): v for k, v in sorted(best_by_rate.items())},
        }
    return {"passed": not failures, "failures": failures, "per_stream": per_stream}


def _load_features(publication: Path) -> tuple[np.ndarray, list[int], list[dict]]:
    manifest = json.loads((publication / "run_features_manifest.json").read_text(encoding="utf-8"))
    item = (manifest.get("array_metadata") or {}).get("component_target_power_uv2") or {}
    power = np.load(publication / item.get("path", "component_target_power_uv2.f64.npy"), allow_pickle=False)
    timing = [
        json.loads(line)
        for line in (publication / "timing_evidence.v1.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    conditions = [0] * power.shape[0]
    for row in timing:
        conditions[int(row["sequence_index"])] = int(row["condition_hz"])
    registry = json.loads((publication / "component_control_registry.v1.json").read_text(encoding="utf-8"))
    return power, conditions, list(registry["components"])


RUN_PARAMETERS = "raw/host_events/run_parameters.json"
EXPECTED_PROFILE = "fp1_fp2_only"


def _sha256(path: Path) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def recorded_profiles(workspace: Path) -> dict[str, str]:
    """Where one synthetic Run records its display profile, read fail-closed.

    - ``run_parameters``: the Run's own raw ``run_parameters.json``
      (``parameters.synthetic_vr_spatial_profile_id``); absent reads ``not_recorded``,
      never ``default``. (The canonical ``run_manifest.json`` has a fixed schema with no
      protocol config, so it carries no profile at all and is not read.)
    - ``replay_spec`` / ``source_manifest``: the sealed synthetic source that Run cites,
      found by its id inside this workspace and seal-verified. The replay spec omits the
      key for the default profile by design, so absent reads ``default`` there.
    """

    from .synthetic_source import SyntheticSourceRef, verify_synthetic_source

    data = workspace / "data"
    parameter_files = sorted(data.rglob(RUN_PARAMETERS))
    if len(parameter_files) != 1:
        raise SystemExit(f"expected exactly one Run under {data}, found {len(parameter_files)} run_parameters.json")
    parameters = json.loads(parameter_files[0].read_text(encoding="utf-8")).get("parameters") or {}
    profiles = {"run_parameters": str(parameters.get("synthetic_vr_spatial_profile_id", "not_recorded"))}
    ref = dict(parameters.get("synthetic_source_ref") or {})
    source_id = str(ref.get("synthetic_source_id") or "")
    local = data / "synthetic_sources" / source_id.removeprefix("sha256:")
    if not source_id or not local.is_dir():
        profiles["replay_spec"] = profiles["source_manifest"] = "not_recorded"
        return profiles
    verify_synthetic_source(SyntheticSourceRef(**{**ref, "path": str(local)}))
    spec = json.loads((local / "replay_spec.v1.json").read_text(encoding="utf-8"))
    manifest = json.loads((local / "synthetic_source.v1.json").read_text(encoding="utf-8"))
    profiles["replay_spec"] = str((spec.get("physical_source") or {}).get("refresh_channel_profile_id", "default"))
    profiles["source_manifest"] = str(manifest.get("vr_spatial_profile_id", "default"))
    return profiles


def _features_cite_run_parameters(workspace: Path, publication: Path) -> bool:
    """The feature publication's raw checksums include this exact run_parameters.json."""

    manifest = json.loads((publication / "run_features_manifest.json").read_text(encoding="utf-8"))
    rows = (manifest.get("source_identity") or {}).get("raw_checksums") or []
    cited = {str(row.get("relative_path")): str(row.get("sha256")) for row in rows if isinstance(row, dict)}
    attempt = next(
        (parent for parent in publication.parents if (parent / RUN_PARAMETERS).is_file()), None
    )
    return attempt is not None and cited.get(RUN_PARAMETERS) == _sha256(attempt / RUN_PARAMETERS)


def check_workspace(workspace: Path, **thresholds: float) -> dict[str, Any]:
    publications = sorted({path.parent for path in (workspace / "data").rglob("run_features_manifest.json")})
    if len(publications) != 1:
        raise SystemExit(f"expected exactly one Run feature publication under {workspace}/data, found {len(publications)}")
    power, conditions, components = _load_features(publications[0])
    rows = component_contrasts_db(power, conditions, components)
    result = evaluate(rows, **thresholds)
    profiles = recorded_profiles(workspace)
    wrong = {key: value for key, value in profiles.items() if value != EXPECTED_PROFILE}
    if wrong:
        result["passed"] = False
        result["failures"].append(f"display profile records not {EXPECTED_PROFILE}: {wrong}")
    if not _features_cite_run_parameters(workspace, publications[0]):
        result["passed"] = False
        result["failures"].append(f"the features do not cite this Run's {RUN_PARAMETERS} checksum")
    return {"feature_publication": str(publications[0]), "recorded_profiles": profiles, "rows": rows, **result}


def _table(result: Mapping[str, Any]) -> str:
    header = "stream    component          " + " ".join(f"CH{i:02d}" for i in range(1, 17))
    lines = [header]
    for row in result["rows"]:
        values = " ".join(f"{value:+5.1f}"[:5].rjust(4) for value in row["contrast_db_by_channel"])
        lines.append(f"{row['stream']:<9} {row['component_id']:<18} {values}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m eeg.testing.fp1_fp2_feature_check")
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--rise-db", type=float, default=DEFAULT_RISE_DB)
    parser.add_argument("--flat-tolerance-db", type=float, default=DEFAULT_FLAT_TOLERANCE_DB)
    args = parser.parse_args(argv)
    result = check_workspace(args.workspace, rise_db=args.rise_db, flat_tolerance_db=args.flat_tolerance_db)
    print("contrast, dB (active-rate epochs over control-rate epochs), raw form")
    print(_table(result))
    print(json.dumps({key: value for key, value in result.items() if key != "rows"}, sort_keys=True, indent=1))
    print("PASS" if result["passed"] else "FAIL")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
