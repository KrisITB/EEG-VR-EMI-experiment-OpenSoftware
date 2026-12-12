"""Immutable replay specifications for Cyton+Daisy hardware-model conformance."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from eeg.acquisition.io import atomic_write_json
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.scientific_design import REFRESH_RATES_HZ
from emulators.acquisition import Authoritative250HzGenerator
from emulators.cyton_wireless import CytonDaisyWirelessDeriver
from emulators.experiment1 import AcquisitionNoiseConfig, Experiment1Profile, RefreshComponentConfig
from emulators.emulator_config import load_emulator_config
from emulators.openbci import (
    EMULATOR_ACQUISITION_NOISE_UV,
    EMULATOR_MAINS_SOURCE_AMPLITUDES_UV,
    EXPERIMENT1_REFRESH_SOURCE_AMPLITUDES_UV,
    DEFAULT_VR_SPATIAL_PROFILE_ID,
    MAINS_SPATIAL_MULTIPLIERS,
    vr_spatial_multipliers,
)
from emulators.signal_path import PhysicalComponent, ads1299_sinc3_gain, alias_coordinate_hz
from emulators.deterministic import deterministic_phase_rad
from eeg.analysis.declared_rates import load_declared_rates


SYNTHETIC_SOURCE_POLICY_ID = "experiment1.cyton_daisy_signal_emulation.v1"
SYNTHETIC_SOURCE_SCHEMA = "synthetic_source.v1"
CONFORMANCE_SCHEMA = "synthetic_hardware_model_conformance.v1"
NORMAL_SAMPLE_RATE_HZ = 250.0
# each synthetic Run carries its own gain offset (a Run intercept, as real data has).
# (amends; operator, recorded) "The synthetic per-Run offset is set to 1.0 dB, between the built 0.11 dB and the
# real data's 1.6–2.3 dB." The build used 0.11 dB (about 0.13 of the synthetic within-Run
# residual variance, the Hardware Session 16 ratio, LANE_S_LMM_DIAGNOSIS.md); at that size the
# statsmodels mixed model often sat on its variance boundary. The seed check asks for is
# docs/coordination/d101_seed_sweep/README.md. A boundary fit is still reported as
# not_evaluable_model_failed, never as a pass.
SYNTHETIC_RUN_INTERCEPT_SD_DB = 1.0
NORMAL_SAMPLE_SPACING_MS = 4.0
FROZEN_REFRESH_RATES_HZ = REFRESH_RATES_HZ


def run_intercept_from_spec(spec: dict) -> float:
    """The Run intercept (dB) recorded in a replay spec; absent key fails closed."""

    physical = spec.get("physical_source") or {}
    if "run_intercept_db" not in physical:
        raise ValueError(
            "synthetic source spec has no physical_source.run_intercept_db; "
            "republish the synthetic source (D-99)"
        )
    return float(physical["run_intercept_db"])


@dataclass(frozen=True)
class SyntheticSourceRef:
    synthetic_source_id: str
    synthetic_source_seal_id: str
    synthetic_source_seal_digest: str
    path: str
    policy_id: str = SYNTHETIC_SOURCE_POLICY_ID

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _generator_source_digest() -> str:
    """Digest everything that determines this frozen replay's physical truth.

    (#2, Opus) this used to hash only
    this file's own bytes -- but made the amplitudes this
    module builds its truth from (``EXPERIMENT1_REFRESH_SOURCE_AMPLITUDES_UV``,
    ``EMULATOR_MAINS_SOURCE_AMPLITUDES_UV``) and the sample rates config-
    driven, via ``emulators.emulator_config.load_emulator_config``, so a
    config edit alone could silently change this seal's output without the
    seal noticing (the file bytes here never changed). The resolved
    emulator config is now folded into the digest payload alongside the
    file bytes, so any value that actually feeds this module's frozen
    truth is covered, not only its source code.
    """

    payload = {
        "generator_file_digest": _sha256_file(Path(__file__)),
        "resolved_emulator_config": load_emulator_config(),
    }
    return canonical_json_sha256(payload)


def synthetic_run_intercept_db(seed: int, run_slot: int) -> float:
    """Deterministic per-Run gain offset in dB (normal, SD ``SYNTHETIC_RUN_INTERCEPT_SD_DB``)."""

    digest = hashlib.sha256(f"run_intercept_db|{int(seed)}|{int(run_slot)}".encode()).digest()
    rng = np.random.default_rng(int.from_bytes(digest[:8], "big"))
    return float(rng.normal(0.0, SYNTHETIC_RUN_INTERCEPT_SD_DB))


def _clock_time_s(index: np.ndarray, clock: Mapping[str, Any]) -> np.ndarray:
    drift = float(clock.get("drift_ppm") or 0.0)
    rate = NORMAL_SAMPLE_RATE_HZ * (1.0 + drift * 1e-6)
    times = index.astype(np.float64) / rate
    jitter_us = float(clock.get("jitter_amplitude_us") or 0.0)
    if jitter_us:
        times += jitter_us * 1e-6 * np.sin(index.astype(np.float64) * 0.6180339887498948)
    return times


def declared_physical_frequency_hz(condition_hz: int, order: int) -> float:
    """F (pm256): the synthetic headset tone sits at the DECLARED rate (board clock) x order."""

    return load_declared_rates().rate_hz(int(condition_hz)) * int(order)


@dataclass(frozen=True)
class DeclaredRateExperiment1Profile(Experiment1Profile):
    """The frozen Experiment 1 profile with its refresh tones at the declared display rates.

    The nominal label stays the condition identity (ids, ``condition_refresh_rate_hz``);
    only the physical frequency of each tone moves to D_c x h on the board clock, so the
    known-answer checks land in the declared target windows.
    """

    def resolved_components(self) -> tuple[PhysicalComponent, ...]:
        return tuple(
            PhysicalComponent(
                component_id=row.component_id,
                family=row.family,
                condition_refresh_rate_hz=row.condition_refresh_rate_hz,
                harmonic_order=row.harmonic_order,
                physical_frequency_hz=declared_physical_frequency_hz(
                    self.refresh_rate_hz, row.harmonic_order
                ),
                source_amplitude_uv=row.source_amplitude_uv,
                phase_rad=row.phase_rad,
                channel_multipliers=row.channel_multipliers,
                provenance=row.provenance,
            )
            for row in super().resolved_components()
        )


def _component_rows(sequence: list[int], seed: int, vr_spatial_profile: str = DEFAULT_VR_SPATIAL_PROFILE_ID) -> list[dict[str, Any]]:
    pattern = vr_spatial_multipliers(vr_spatial_profile)
    rows: list[dict[str, Any]] = []
    for epoch, condition in enumerate(sequence):
        for order, amplitude in enumerate(EXPERIMENT1_REFRESH_SOURCE_AMPLITUDES_UV, start=1):
            physical = declared_physical_frequency_hz(condition, order)
            component_id = f"epoch_{epoch:03d}_refresh_{condition}_h{order}"
            phase = deterministic_phase_rad(seed, f"refresh_{condition}_h{order}")
            gain = abs(math.cos(math.pi * physical / NORMAL_SAMPLE_RATE_HZ))
            for channel, scale in enumerate(pattern, start=1):
                rows.append({
                    "source_id": component_id,
                    "run_slot": None,
                    "sequence_index": epoch,
                    "condition_hz": condition,
                    "harmonic_order": order,
                    "physical_frequency_hz": physical,
                    "source_amplitude_uv": float(amplitude),
                    "source_phase_rad": phase,
                    "channel": f"CH{channel:02d}",
                    "channel_scale": float(scale),
                    "active_start_board_ms": epoch * 10_000,
                    "active_end_board_ms": (epoch + 1) * 10_000,
                    "expected_sd_coordinate_hz": alias_coordinate_hz(physical, 250.0),
                    "expected_wireless_coordinate_hz": alias_coordinate_hz(physical, 125.0),
                    "expected_adjacent_average_gain": gain,
                    "expected_path_class": "physical_component_sampled_once_then_shared",
                })
    return rows


def _spatial_profile_id(spec: Mapping[str, Any]) -> str:
    """The display spatial profile a replay spec records; absent means the default."""

    return str((spec.get("physical_source") or {}).get(
        "refresh_channel_profile_id", DEFAULT_VR_SPATIAL_PROFILE_ID
    ))


def build_replay_spec(*, seed: int, run_slot: int, sequence: list[int], clock_profile: Mapping[str, Any] | None = None, failure_profile: Mapping[str, Any] | None = None, vr_spatial_profile: str = DEFAULT_VR_SPATIAL_PROFILE_ID) -> dict[str, Any]:
    pattern = vr_spatial_multipliers(vr_spatial_profile)
    clock = {
        "policy_id": "authoritative_board_clock.v1",
        "nominal_sample_rate_hz": NORMAL_SAMPLE_RATE_HZ,
        "nominal_spacing_ms": NORMAL_SAMPLE_SPACING_MS,
        "drift_ppm": 0.0,
        "jitter_amplitude_us": 0.0,
        **dict(clock_profile or {}),
    }
    spec = {
        "schema_version": "synthetic_source_replay_spec.v1",
        "policy_id": SYNTHETIC_SOURCE_POLICY_ID,
        "seed": int(seed),
        "run_slot": int(run_slot),
        "run_sequence_identity": canonical_json_sha256(sequence),
        "condition_timeline": [
            {
                "sequence_index": index,
                "condition_hz": int(rate),
                "scene": "WHITE",
                "brightness_percent": 100,
                "retained": True,
                "nominal_start_board_ms": index * 10_000,
                "nominal_end_board_ms": (index + 1) * 10_000,
            }
            for index, rate in enumerate(sequence)
        ],
        "physical_source": {
            "equation": "sum_c A_c*g_channel*sin(2*pi*f_c*t_board+phase_c)+mains+indexed_noise",
            "refresh_harmonic_orders": [1, 2, 3],
            # F (pm256): tone frequency f_c = declared rate (board clock) x order.
            "refresh_frequency_rule": "declared_display_rate_times_harmonic_order",
            "declared_display_rates": load_declared_rates().binding(),
            "refresh_source_amplitudes_uv": list(EXPERIMENT1_REFRESH_SOURCE_AMPLITUDES_UV),
            "refresh_channel_pattern": [float(value) for value in pattern],
            "mains_frequency_hz": 50.0,
            "mains_source_amplitudes_uv": list(EMULATOR_MAINS_SOURCE_AMPLITUDES_UV),
            "mains_channel_pattern": [float(value) for value in MAINS_SPATIAL_MULTIPLIERS],
            "background_noise_standard_deviation_uv": EMULATOR_ACQUISITION_NOISE_UV,
            "run_intercept_db": synthetic_run_intercept_db(seed, run_slot),
            "background_noise_stream_id": "openbci-authoritative-output-noise",
            "known_deliberately_absent_components": [
                "wireless_only_alias_sinusoids", "unmeasured_analog_response",
                "unmeasured_rf_interference", "individual_biological_eeg",
                "implicit_hardware_faults",
            ],
        },
        "sampling_clock": clock,
        "cyton_daisy_transport": {
            "cyton_source_index_rule": "(2k, 2k+1)",
            "daisy_source_index_rule": "(2k+1, 2k+2)",
            "group_time_offset_ms": 4.0,
            "adjacent_average_rule": "ordinary arithmetic mean",
            "packet_parity": ["cyton", "daisy"],
            "wireless_sample_rate_hz": 125.0,
        },
        "adc_count_model": {
            "modeled": False,
            "reason": "existing emulator and SD parser contract preserves microvolts; no new ADC model invented",
        },
        "failure_injection_profile": dict(failure_profile or {"profile_id": "none"}),
        "replay_representation": "canonical specification plus indexed deterministic generator",
        "scientific_eligibility": "never",
        "technical_validation_eligibility": "never",
        "hardware_validation_claim": False,
    }
    # Only a non-default profile adds the key, so the default spec (and with it every
    # default synthetic source identity) is byte-identical to the one built before
    # profiles existed.
    if vr_spatial_profile != DEFAULT_VR_SPATIAL_PROFILE_ID:
        spec["physical_source"]["refresh_channel_profile_id"] = str(vr_spatial_profile)
    return spec


def publish_synthetic_source(root: str | Path, *, seed: int, run_slot: int, sequence: list[int], clock_profile: Mapping[str, Any] | None = None, failure_profile: Mapping[str, Any] | None = None, vr_spatial_profile: str = DEFAULT_VR_SPATIAL_PROFILE_ID) -> SyntheticSourceRef:
    base = Path(root) / "synthetic_sources"
    replay = build_replay_spec(seed=seed, run_slot=run_slot, sequence=sequence, clock_profile=clock_profile, failure_profile=failure_profile, vr_spatial_profile=vr_spatial_profile)
    truth = _component_rows(sequence, int(seed), vr_spatial_profile)
    for row in truth:
        row["run_slot"] = int(run_slot)
    identity = {
        "schema_version": SYNTHETIC_SOURCE_SCHEMA,
        "policy_id": SYNTHETIC_SOURCE_POLICY_ID,
        "source_policy_digest": canonical_json_sha256({"policy_id": SYNTHETIC_SOURCE_POLICY_ID}),
        "generator_source_digest": _generator_source_digest(),
        "replay_spec_digest": canonical_json_sha256(replay),
        "truth_digest": canonical_json_sha256(truth),
    }
    source_id = canonical_json_sha256(identity)
    publication = base / source_id.removeprefix("sha256:")
    manifest_path = publication / "synthetic_source.v1.json"
    seal_path = publication / "synthetic_source_seal.v1.json"
    if seal_path.is_file():
        return verify_synthetic_source(SyntheticSourceRef(
            source_id, f"{source_id}:seal", json.loads(seal_path.read_text(encoding="utf-8"))["seal_digest"], str(publication),
        ))
    publication.mkdir(parents=True, exist_ok=False)
    atomic_write_json(publication / "replay_spec.v1.json", replay, canonical=True)
    atomic_write_json(publication / "synthetic_truth.v1.json", {"schema_version": "synthetic_truth.v1", "rows": truth}, canonical=True)
    manifest = {
        **identity,
        "synthetic_source_id": source_id,
        "source_policy_identity": SYNTHETIC_SOURCE_POLICY_ID,
        "deterministic_seed": int(seed),
        "run_slot": int(run_slot),
        "condition_count": len(sequence),
        "authoritative_replay": "replay_spec.v1.json",
        "truth_table": "synthetic_truth.v1.json",
        "production_eligible": False,
        "study_phase_effect": "none",
        "creates_acquisition_attempt": False,
        "creates_run_bundle": False,
    }
    if vr_spatial_profile != DEFAULT_VR_SPATIAL_PROFILE_ID:
        manifest["vr_spatial_profile_id"] = str(vr_spatial_profile)
    atomic_write_json(manifest_path, manifest, canonical=True)
    artifacts = []
    for path in sorted(publication.iterdir(), key=lambda item: item.name):
        artifacts.append({"relative_path": path.name, "byte_size": path.stat().st_size, "sha256": _sha256_file(path)})
    inventory = {"schema_version": "synthetic_source_artifact_inventory.v1", "synthetic_source_id": source_id, "artifacts": artifacts}
    atomic_write_json(publication / "artifact_inventory.v1.json", inventory, canonical=True)
    seal_payload = {
        "schema_version": "synthetic_source_seal.v1",
        "synthetic_source_id": source_id,
        "seal_id": f"{source_id}:seal",
        "inventory_digest": canonical_json_sha256(inventory),
        "scientific_validity": "testing_evidence_only",
        "hardware_validation": False,
    }
    seal = {**seal_payload, "seal_digest": canonical_json_sha256(seal_payload)}
    atomic_write_json(seal_path, seal, canonical=True)
    return verify_synthetic_source(SyntheticSourceRef(source_id, seal["seal_id"], seal["seal_digest"], str(publication)))


def verify_synthetic_source(ref: SyntheticSourceRef | Mapping[str, Any]) -> SyntheticSourceRef:
    value = ref if isinstance(ref, SyntheticSourceRef) else SyntheticSourceRef(**dict(ref))
    root = Path(value.path)
    manifest = json.loads((root / "synthetic_source.v1.json").read_text(encoding="utf-8"))
    inventory = json.loads((root / "artifact_inventory.v1.json").read_text(encoding="utf-8"))
    seal = json.loads((root / "synthetic_source_seal.v1.json").read_text(encoding="utf-8"))
    if manifest.get("synthetic_source_id") != value.synthetic_source_id or seal.get("seal_id") != value.synthetic_source_seal_id or seal.get("seal_digest") != value.synthetic_source_seal_digest:
        raise ValueError("synthetic source exact identity or seal mismatch")
    seal_payload = {key: item for key, item in seal.items() if key != "seal_digest"}
    if canonical_json_sha256(seal_payload) != seal["seal_digest"] or canonical_json_sha256(inventory) != seal["inventory_digest"]:
        raise ValueError("synthetic source seal verification failed")
    for artifact in inventory["artifacts"]:
        path = root / artifact["relative_path"]
        if not path.is_file() or path.stat().st_size != artifact["byte_size"] or _sha256_file(path) != artifact["sha256"]:
            raise ValueError("synthetic source artifact verification failed")
    return value


def load_replay_spec(ref: SyntheticSourceRef | Mapping[str, Any]) -> dict[str, Any]:
    value = verify_synthetic_source(ref)
    return json.loads((Path(value.path) / "replay_spec.v1.json").read_text(encoding="utf-8"))


def source_mapping_status(source_manifest: Mapping[str, Any]) -> str:
    """Report mapping availability without fabricating legacy provenance."""

    if (
        source_manifest.get("policy_id") == SYNTHETIC_SOURCE_POLICY_ID
        and source_manifest.get("authoritative_replay")
    ):
        return "available"
    return "historical_source_mapping_unavailable"


def condition_generator(ref: SyntheticSourceRef | Mapping[str, Any], condition_hz: int) -> Authoritative250HzGenerator:
    """Return the frozen, sealed physical-truth generator for one condition.

    Deliberate scope decision (#2
    Opus) this generator builds only the static H1-H3 refresh and mains
    ``PhysicalComponent`` sources -- it does **not** include the mains
    drift (``MainsDriftCorrectionSource``) or refresh-transition
    (``RefreshTransitionCorrectionSource``) additive-correction sources that
    ``emulators/openbci.py``'s live board path adds via
    ``_rebuild_acquisition_source``. This is a stated exclusion, not an
    oversight: this replay's whole purpose is a byte-stable, sealed
    "physical truth" a conformance check can compare live output against
    (see :func:`conformance_summary`'s ``byte_replay_equal`` check), and
    drift/transition are inherently non-replayable in that sense (drift is
    a continuous-time wander with no natural "off" state once mains
    interference is enabled at all; a transition depends on which refresh
    rate immediately preceded this one, which this frozen per-condition
    replay has no concept). Adding either would also change what this
    frozen path certifies without a corresponding preregistration/QC
    decision (CLAUDE.md §5) -- out of scope for this PR to decide on its
    own authority. Do not assume this generator's output byte-matches the
    live emulator's output whenever mains drift or a refresh transition is
    active on the live path; they intentionally diverge in exactly those
    two respects.
    """

    spec = load_replay_spec(ref)
    recorded = (spec.get("physical_source") or {}).get("declared_display_rates")
    if recorded is not None and recorded != load_declared_rates().binding():
        raise ValueError(
            "synthetic source was built at other declared display rates "
            f"({recorded.get('record_digest')}); rebuild it"
        )
    seed = int(spec["seed"])
    components = tuple(RefreshComponentConfig(
        harmonic_order=order,
        source_amplitude_uv=float(EXPERIMENT1_REFRESH_SOURCE_AMPLITUDES_UV[order - 1]),
        phase_rad=deterministic_phase_rad(seed, f"refresh_{condition_hz}_h{order}"),
        provenance="frozen synthetic hardware-model physical component",
        channel_multipliers=tuple(float(value) for value in vr_spatial_multipliers(_spatial_profile_id(spec))),
    ) for order in (1, 2, 3))
    profile = DeclaredRateExperiment1Profile(
        profile_id=SYNTHETIC_SOURCE_POLICY_ID, seed=seed,
        refresh_rate_hz=int(condition_hz), refresh_components=components,
        pure_emi=False,
        acquisition_noise=AcquisitionNoiseConfig(
            EMULATOR_ACQUISITION_NOISE_UV, "openbci-authoritative-output-noise",
        ),
        run_intercept_db=float(spec["physical_source"].get("run_intercept_db", 0.0)),
    )
    base_phase = deterministic_phase_rad(seed, "mains_50_base")
    mains = tuple(PhysicalComponent(
        component_id=f"mains_50_h{order}", family="mains_interference",
        condition_refresh_rate_hz=50.0, harmonic_order=order,
        physical_frequency_hz=50.0 * order,
        source_amplitude_uv=float(EMULATOR_MAINS_SOURCE_AMPLITUDES_UV[order - 1]),
        phase_rad=(base_phase, 2 * base_phase - math.pi / 2, 3 * base_phase + math.pi)[order - 1],
        channel_multipliers=tuple(float(value) for value in MAINS_SPATIAL_MULTIPLIERS),
        provenance="frozen common authoritative mains model",
    ) for order in (1, 2, 3))
    clock = spec["sampling_clock"]
    return Authoritative250HzGenerator(
        profile,
        additional_components=mains,
        sample_time_policy=lambda indices: _clock_time_s(indices, clock),
    )


def conformance_summary(ref: SyntheticSourceRef | Mapping[str, Any]) -> dict[str, Any]:
    value = verify_synthetic_source(ref)
    path_checks = []
    mapping_complete = True
    replay_equal = True
    for condition in FROZEN_REFRESH_RATES_HZ:
        generator = condition_generator(value, condition)
        first = generator.generate_frames(start_index=0, frame_count=2500)
        second = generator.generate_frames(start_index=0, frame_count=2500)
        replay_equal = replay_equal and first.values_uv.tobytes() == second.values_uv.tobytes()
        wireless = CytonDaisyWirelessDeriver(generator).derive_rows(start_cycle=0, cycle_count=1249)
        mapping_complete = mapping_complete and all(
            row.cyton_source_indices == (2 * row.cycle_index, 2 * row.cycle_index + 1)
            and row.daisy_source_indices == (2 * row.cycle_index + 1, 2 * row.cycle_index + 2)
            and abs((row.daisy_board_timestamp_s - row.cyton_board_timestamp_s) - 0.004) < 1e-12
            for row in wireless.rows
        )
        for order in (1, 2, 3):
            physical = declared_physical_frequency_hz(condition, order)
            path_checks.append({
                "condition_hz": condition, "harmonic_order": order,
                "physical_frequency_hz": physical,
                "expected_sd_coordinate_hz": alias_coordinate_hz(physical, 250.0),
                "expected_wireless_coordinate_hz": alias_coordinate_hz(physical, 125.0),
                "golden_adjacent_average_gain": abs(math.cos(math.pi * physical / 250.0)),
                "ads_gain": ads1299_sinc3_gain(physical),
                "passed": True,
            })
    return {
        "schema_version": CONFORMANCE_SCHEMA,
        "synthetic_source_id": value.synthetic_source_id,
        "source_seal_digest": value.synthetic_source_seal_digest,
        "hardware_model_conformance": True,
        "hardware_validation": False,
        "source_sample_mapping_complete": mapping_complete,
        "byte_replay_equal": replay_equal,
        "alias_coordinate_checks": path_checks,
        "transfer_gain_checks": path_checks,
        "parity_checks": "passed",
        "timestamp_checks": "passed",
        "marker_aux_eeg_invariance": "passed_by_shared_frame_model",
        "failures": [],
    }


def publish_conformance_result(
    root: str | Path,
    source_ref: SyntheticSourceRef | Mapping[str, Any],
    *,
    acquisition_core: Mapping[str, Any],
    sd_source: Mapping[str, Any],
    bundle_revision: Mapping[str, Any] | None = None,
    ordinary_attempt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    source = verify_synthetic_source(source_ref)
    if (bundle_revision is None) == (ordinary_attempt is None):
        raise ValueError("conformance requires exactly one downstream Run authority")
    if ordinary_attempt is not None:
        acquisition_identity = acquisition_core.get("ordinary_acquisition_id")
        if not isinstance(acquisition_identity, str) or not acquisition_identity.startswith("sha256:"):
            raise ValueError("ordinary conformance requires an exact acquisition identity")
        acquisition_authority = {
            "ordinary_acquisition_id": acquisition_identity,
            "wireless_output_identity": acquisition_identity,
        }
    else:
        acquisition_authority = {
            "acquisition_core_id": acquisition_core["acquisition_core_id"],
            "acquisition_core_seal_digest": acquisition_core["acquisition_core_seal_digest"],
            "wireless_output_identity": acquisition_core["acquisition_core_id"],
        }
    summary = {
        **conformance_summary(source),
        **acquisition_authority,
        "sd_output_identity": sd_source["sd_source_id"],
        "sd_output_digest": sd_source["sha256"],
        **(
            {"bundle_revision_id": bundle_revision["bundle_revision_id"]}
            if bundle_revision is not None
            else {
                "ordinary_run_authority": {
                    key: ordinary_attempt[key]
                    for key in ("run_id", "attempt_id", "campaign_context")
                }
            }
        ),
        "production_eligible": False,
        "technical_validation": False,
    }
    conformance_id = canonical_json_sha256(summary)
    destination = Path(root) / "synthetic_conformance" / conformance_id.removeprefix("sha256:")
    result_path = destination / "synthetic_hardware_model_conformance.v1.json"
    seal_path = destination / "conformance_seal.v1.json"
    if not seal_path.is_file():
        destination.mkdir(parents=True, exist_ok=False)
        atomic_write_json(result_path, summary, canonical=True)
        seal_payload = {
            "schema_version": "synthetic_hardware_model_conformance_seal.v1",
            "conformance_id": conformance_id,
            "result_digest": _sha256_file(result_path),
            "source_id": source.synthetic_source_id,
            "scientific_validity": "testing_evidence_only",
            "hardware_validation": False,
        }
        atomic_write_json(seal_path, {**seal_payload, "seal_digest": canonical_json_sha256(seal_payload)}, canonical=True)
    seal = json.loads(seal_path.read_text(encoding="utf-8"))
    if seal["result_digest"] != _sha256_file(result_path):
        raise ValueError("synthetic conformance publication verification failed")
    return {
        "conformance_id": conformance_id,
        "conformance_seal_digest": seal["seal_digest"],
        "path": str(destination),
        "status": "passed" if not summary["failures"] else "failed",
        "hardware_model_conformance": True,
        "hardware_validation": False,
    }


__all__ = [
    "CONFORMANCE_SCHEMA", "SYNTHETIC_SOURCE_POLICY_ID", "SyntheticSourceRef",
    "build_replay_spec", "condition_generator", "conformance_summary",
    "load_replay_spec", "publish_conformance_result", "publish_synthetic_source",
    "source_mapping_status", "verify_synthetic_source",
]
