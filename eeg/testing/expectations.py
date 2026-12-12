"""Versioned, result-independent synthetic campaign expectation policy."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from eeg.acquisition import FrozenAllocationRuntime
from eeg.analysis.components import build_component_registry
from eeg.analysis.contracts import LEAVE_ONE_OUT_SCHEMA_VERSION
from eeg.analysis.run_features import (
    ORDINARY_RUN_FEATURE_SCHEMA,
    verify_ordinary_run_features,
)
from eeg.analysis.scientific_service import (
    ORDINARY_ANALYSIS_SCHEMA,
    verify_ordinary_analysis,
)
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.extraction import verify_experiment_dataset, verify_ordinary_run_extraction
from eeg.reports import verify_ordinary_report
from eeg.research_provenance import ResearchProvenanceStore, verify_raw_inventory
from eeg.testing.synthetic_source import SYNTHETIC_RUN_INTERCEPT_SD_DB
from emulators.openbci import (
    EMULATOR_ACQUISITION_NOISE_UV,
    EXPERIMENT1_REFRESH_SOURCE_AMPLITUDES_UV,
    VR_SPATIAL_MULTIPLIERS,
)


SYNTHETIC_EXPECTATION_POLICY_ID = (
    "experiment1.synthetic_full_campaign_expectations.v2"
)


def synthetic_expectation_policy() -> dict:
    registry = build_component_registry()
    source_amplitudes = {
        f"H{index}": value
        for index, value in enumerate(
            EXPERIMENT1_REFRESH_SOURCE_AMPLITUDES_UV, start=1
        )
    }
    policy = {
        "schema_version": "synthetic_expectation_policy.v1",
        "policy_id": SYNTHETIC_EXPECTATION_POLICY_ID,
        "emulator_profile_id": "experiment1.cyton_daisy_signal_emulation.v1",
        "historical_emulator_profile_id": "openbci_experiment1_emulator.v1",
        "purpose": "PIPELINE_TEST",
        "profile": "synthetic_full_campaign.v1",
        "source_amplitudes_uv": source_amplitudes,
        "acquisition_noise_uv": EMULATOR_ACQUISITION_NOISE_UV,
        "run_intercept_sd_db": SYNTHETIC_RUN_INTERCEPT_SD_DB,
        "expected_channel_pattern": list(
            map(float, VR_SPATIAL_MULTIPLIERS.tolist())
        ),
        "component_registry_id": registry["registry_id"],
        "component_registry_digest": registry["registry_digest"],
        "expected_path_coordinates": [
            {
                "component_id": row["component_id"],
                "physical_frequency_hz": row["physical_frequency_hz"],
                "wireless_hz": row["aliases_hz"]["wireless"],
                "sd_hz": row["aliases_hz"]["sd"],
                "predicted_output_amplitude_uv": {
                    "sd": source_amplitudes[f"H{row['harmonic']}"]
                    * row["transfer_prediction"]["ads1299_gain_linear"],
                    "wireless": source_amplitudes[f"H{row['harmonic']}"]
                    * row["transfer_prediction"]["ads1299_gain_linear"]
                    * row["transfer_prediction"]["wireless_averaging_gain_linear"],
                },
                "expected_active_minus_control_sign": (
                    "positive_when_transfer_recoverable; noise_tolerant_near_null"
                ),
                "testability_status": row["testability_status"],
            }
            for row in registry["components"]
        ],
        "processing_expectations": {
            "identical_inputs": True,
            "pipelines": [
                "raw",
                "highpass_notch",
                "highpass_notch_lowpass40",
            ],
            "raw_50hz": "50Hz removal is omitted only in the raw form (D-79)",
        },
        "absent_component_expectations": [
            {
                "component": "H4_and_above",
                "expectation": "not_enabled_as_scientific_component",
            }
        ],
        "tolerances": {
            "frequency_hz": 0.25,
            "recoverable_output_amplitude_uv": 0.25,
            "near_null_effect_floor_db": -0.25,
            "strong_channel_pattern_correlation": 0.75,
            "raw_minus_notched_50hz_gain_db": 20.0,
            "sign": "positive_above_transfer_threshold; bounded_near_zero_below",
            "exact_p_values_required": False,
            "cluster_overlap": "contains_predefined_component_coordinate_when_detected",
        },
        "statistical_expectations": {
            "lmm_direction": "positive_for_recoverable_components_only_(D-99)",
            "joint_h1_family": "complete_or_explicit_not_evaluable",
            "anova": "ordinary_saved_broad_condition_effect",
            "wilcoxon_hl": "positive_direction_when_evaluable",
            "friedman": "sealed_four_condition_result",
            "holm": "exact_frozen_family_membership",
            "cluster_and_fdr": "separate_complete_maps",
            "leave_one_run_out": "all_omissions_on_the_primary_basis_(12_pairs_or_24_runs)_without_run_exclusion",
        },
    }
    return {
        **policy,
        "policy_digest": canonical_json_sha256(policy),
    }


def _check(check_id: str, passed: bool, evidence: object) -> dict:
    return {
        "check_id": check_id,
        "status": "pass" if passed else "fail",
        "evidence": evidence,
    }


def _pathway_evaluable(pathway: dict) -> bool:
    """Evaluable exactly as the analysis defines it (``run_level_one_sample_t``):
    ``evaluable`` is true for a ``complete`` result and for the three exact
    zero-variance limit states (``exact_zero_variance_positive|negative|null``)."""

    status = str(pathway.get("status") or "")
    has_status = status == "complete" or status.startswith("exact_zero_variance")
    flag = pathway.get("evaluable")
    return bool(has_status and flag is not False and pathway.get("differences_db"))


def _failed_check_ids(checks: list[dict]) -> list[str]:
    """Every check that did not pass; only ``pass`` and ``skipped`` are not failures."""

    return [row["check_id"] for row in checks if row["status"] not in {"pass", "skipped"}]


def _omission_basis_matches_primary(expected: dict, primary_pathways: dict) -> bool:
    """The expected omission count must equal the primary test's own n_runs
    (12 pair means or 24 Runs) for every recording that saved one."""

    for stream, count in (expected or {}).items():
        n_runs = (primary_pathways.get(stream) or {}).get("n_runs")
        if n_runs is not None and n_runs != count:
            return False
    return True


def _saved_effect_summaries(
    analysis_path: str | Path,
    components: list[dict],
    policy: dict,
) -> list[dict]:
    """Compare the analysis's SAVED effects with the emulator's ground truth.

    Nothing is estimated here. The per-Run effects are the analysis's own
    ``primary_run_level.v1.json`` differences (dB of the mean power, raw data
    form, each recording's own controls:); the per-channel effect
    maps are its own saved ``spatial_topographies`` effect maps. A check that
    computed a second estimate could disagree with the analysis it checks
    (campaign C2: per-epoch-dB mean versus dB of mean power).
    """

    root = Path(analysis_path)
    figure_root = root / "figure_data"
    topography = json.loads(
        (figure_root / "spatial_topographies.v1.json").read_text(encoding="utf-8")
    )
    metadata = topography["array_metadata"]["effect_channel_values_db"]
    channel_maps = np.load(root / metadata["path"])
    map_index = {
        (row["component_id"], row["stream"]): (index, row)
        for index, row in enumerate(topography["effect_map_order"])
    }
    pattern = np.square(np.asarray(policy["expected_channel_pattern"], dtype=float))
    if len(topography["channel_order"]) != pattern.size:
        raise ValueError("Saved effect maps do not have the emulator channel count")
    tolerances = policy["tolerances"]
    summaries = []
    for component in components:
        component_id = component["component_id"]
        primary = json.loads(
            (
                root / "outputs" / "components" / component_id / "primary_run_level.v1.json"
            ).read_text(encoding="utf-8")
        )
        predicted = {
            stream: predicted_output_amplitude_uv(component, stream, policy)
            for stream in ("sd", "wireless")
        }
        for stream in ("wireless", "sd"):
            pathway = primary["pathways"][stream]
            recoverable = is_recoverable(component, stream, policy)
            evaluable = _pathway_evaluable(pathway)
            values = (
                np.asarray(pathway["differences_db"], dtype=float)
                if evaluable
                else np.asarray([], dtype=float)
            )
            median_effect = float(np.median(values)) if evaluable else None
            correlation = None
            index, map_row = map_index[(component_id, stream)]
            if evaluable and map_row.get("status") == "evaluable":
                channel_delta = np.asarray(channel_maps[index], dtype=float)
                value = float(np.corrcoef(pattern, channel_delta)[0, 1])
                correlation = value if np.isfinite(value) else None
            if not evaluable:
                # No collision-safe control on this recording: a
                # recoverable component cannot be shown, a near-null one is not asked to.
                sign_pass = not recoverable
            elif recoverable:
                sign_pass = median_effect > 0.0
            else:
                sign_pass = median_effect >= tolerances["near_null_effect_floor_db"]
            pattern_pass = (
                (
                    correlation is not None
                    and correlation >= tolerances["strong_channel_pattern_correlation"]
                )
                if recoverable
                else True
            )
            summaries.append(
                {
                    "component_id": component_id,
                    "stream": stream,
                    "expected_coordinate_hz": component["aliases_hz"][stream],
                    "predicted_output_amplitude_uv": float(predicted[stream]),
                    "recovery_class": "recoverable" if recoverable else "near_transfer_null",
                    "effect_source": "saved_analysis_primary_run_level",
                    "evaluable": bool(evaluable),
                    "median_active_minus_control_db": median_effect,
                    "positive_run_count": int(np.count_nonzero(values > 0.0)),
                    "run_count": int(values.size),
                    "channel_pattern_correlation": correlation,
                    "sign_pass": bool(sign_pass),
                    "channel_pattern_pass": bool(pattern_pass),
                }
            )
    return summaries


def _spectral_expectation_evidence(
    feature_publications: list[dict],
    run_results: list[dict],
    components: list[dict],
    policy: dict,
    analysis_path: str | Path,
) -> dict:
    """Coordinate contracts and the 50 Hz processing check from the stored
    feature arrays; the effect and channel-pattern rows come from the analysis's
    saved outputs (``_saved_effect_summaries``)."""

    pipeline_order = [
        "raw",
        "highpass_notch",
        "highpass_notch_lowpass40",
    ]
    stream_order = ["wireless", "sd"]
    raw_50hz: dict[str, list[float]] = {stream: [] for stream in stream_order}
    coordinate_contracts = []

    for publication in feature_publications:
        manifest = publication["manifest"]
        arrays = publication["arrays"]
        psd = arrays["epoch_psd_uv2_per_hz"]
        frequencies = arrays["frequency_hz"]
        coordinate_contracts.append(
            {
                "run_id": manifest["run_id"],
                "component_order": manifest["dimensions"]["component_id"],
                "pipeline_order": manifest["dimensions"]["pipeline"],
                "stream_order": manifest["dimensions"]["stream"],
                "frequency_spacing_hz": manifest["dimensions"]["frequency_hz"]["spacing"],
            }
        )
        bin_50 = int(np.argmin(np.abs(frequencies - 50.0)))
        if abs(float(frequencies[bin_50]) - 50.0) > policy["tolerances"]["frequency_hz"]:
            raise ValueError("Ordinary feature frequency grid does not contain 50 Hz")
        for stream_index, stream in enumerate(stream_order):
            standard = float(
                10.0 * np.log10(np.nanmean(psd[:, stream_index, 1, :, bin_50]))
            )
            raw = float(
                10.0 * np.log10(np.nanmean(psd[:, stream_index, 0, :, bin_50]))
            )
            raw_50hz[stream].append(raw - standard)

    expected_component_order = [row["component_id"] for row in components]
    coordinates_pass = bool(coordinate_contracts) and all(
        row["component_order"] == expected_component_order
        and row["pipeline_order"] == pipeline_order
        and row["stream_order"] == stream_order
        and float(row["frequency_spacing_hz"])
        == policy["tolerances"]["frequency_hz"]
        for row in coordinate_contracts
    )
    return {
        "coordinate_contracts_pass": coordinates_pass,
        "component_summaries": _saved_effect_summaries(analysis_path, components, policy),
        "processing": {
            "raw_minus_notched_50hz_gain_db": {
                stream: float(np.median(values))
                for stream, values in raw_50hz.items()
            },
        },
    }


def predicted_output_amplitude_uv(component: dict, stream: str, policy: dict) -> float:
    """Predicted output amplitude (uV) of one component on one recording (single formula)."""

    sd_amplitude = (
        policy["source_amplitudes_uv"][f"H{component['harmonic']}"]
        * component["transfer_prediction"]["ads1299_gain_linear"]
    )
    if stream == "sd":
        return float(sd_amplitude)
    return float(
        sd_amplitude * component["transfer_prediction"]["wireless_averaging_gain_linear"]
    )


def is_recoverable(component: dict, stream: str, policy: dict) -> bool:
    return (
        predicted_output_amplitude_uv(component, stream, policy)
        >= policy["tolerances"]["recoverable_output_amplitude_uv"]
    )


def _recovery_class(component: dict, stream: str, policy: dict) -> str:
    """The recoverable / near-transfer-null class of one component and recording."""

    return "recoverable" if is_recoverable(component, stream, policy) else "near_transfer_null"


def _lmm_sensitivity_direction_evidence(analysis: dict) -> list[dict]:
    evidence = []
    policy = synthetic_expectation_policy()
    for component in build_component_registry()["components"]:
        if component["testability_status"] != "uniquely_testable":
            continue
        component_root = (
            Path(analysis["path"])
            / "outputs"
            / "components"
            / component["component_id"]
        )
        contrasts = json.loads(
            (component_root / "lmm_sensitivity_contrasts.v2.json").read_text(
                encoding="utf-8"
            )
        )
        for stream in ("sd", "wireless"):
            item = contrasts.get(stream) or {}
            evidence.append(
                {
                    "component_id": component["component_id"],
                    "stream": stream,
                    "status": item.get("status"),
                    "estimate_db": item.get("estimate_db"),
                    "recovery_class": _recovery_class(component, stream, policy),
                }
            )
    return evidence


def _near_null_row_passes(row: dict, floor_db: float) -> bool:
    """A near-transfer-null row: model failure is allowed; a complete fit may not be below the floor."""

    if row.get("status") == "not_evaluable_model_failed":
        return True
    if row.get("status") != "complete":
        return False
    estimate = row.get("estimate_db")
    if estimate is None or not np.isfinite(float(estimate)):
        return False
    return float(estimate) >= floor_db


def lmm_direction_check_passes(direction_evidence: list[dict]) -> bool:
    """combined LMM rule (same name and shape as check).

    1. A row is recoverable unless it is explicitly ``near_transfer_null``
       (missing or unknown class fails closed to recoverable).
    2. At least one recoverable row must be complete (no vacuous pass).
    3. Every recoverable row is complete with estimate > 0, or
       ``not_evaluable_model_failed``.
    4. Near-null rows pass only with status complete or not_evaluable_model_failed,
       and a complete one needs a finite estimate >= near_null_effect_floor_db.
    """

    if not direction_evidence:
        return False
    floor_db = synthetic_expectation_policy()["tolerances"]["near_null_effect_floor_db"]
    recoverable_rows = [
        row for row in direction_evidence if row.get("recovery_class") != "near_transfer_null"
    ]
    near_null_rows = [
        row for row in direction_evidence if row.get("recovery_class") == "near_transfer_null"
    ]
    if not any(row.get("status") == "complete" for row in recoverable_rows):
        return False
    for row in recoverable_rows:
        estimate = row.get("estimate_db")
        complete_positive = (
            row.get("status") == "complete"
            and estimate is not None
            and np.isfinite(float(estimate))
            and float(estimate) > 0.0
        )
        if not (complete_positive or row.get("status") == "not_evaluable_model_failed"):
            return False
    return all(_near_null_row_passes(row, floor_db) for row in near_null_rows)


# Old name kept as an alias for external callers only (direction on the
# merge); code and tests in this repository call lmm_direction_check_passes.
_positive_lmm_recovery_passes = lmm_direction_check_passes


#: D-149 (option C): the robustness files of each region; the whole head's sit in the component
#: folder itself, every other region's under ``regions/<region_id>/``.
_ROBUSTNESS_REGIONS = ("whole_head", "fp1_fp2")
_STUDY_COMPONENT_IDS = tuple(
    f"condition_{condition}_h{harmonic}"
    for condition in (72, 80, 90, 120)
    for harmonic in (1, 2, 3)
)


def _region_primary_units(analysis_path: Path) -> dict:
    """``{(component_id, region_id): {recording: {"n_runs": n_units}}}`` from the saved raw-form
    confirmatory tests (the main test's own unit, per recording and region)."""

    path = analysis_path / "outputs" / "multiplicity" / "confirmatory_families.v4.json"
    if not path.is_file():
        return {}
    saved = json.loads(path.read_text(encoding="utf-8"))
    raw = ((saved.get("by_form") or {}).get(saved.get("deciding_form") or "raw") or {}).get("tests") or {}
    out: dict = {}
    for family_tests in raw.values():
        for test in family_tests.values():
            key = (test.get("component_id"), test.get("region_id", "whole_head"))
            out.setdefault(key, {})[test.get("recording")] = {"n_runs": test.get("n_units")}
    return out


def robustness_artifact_evidence(analysis_path: Path) -> tuple[bool, list[dict]]:
    """The ANOVA, Friedman, rank-check and leave-one-out files of every component and region,
    each complete, current, and on its main test's own unit (24 Runs or 12 pair means)."""

    analysis_path = Path(analysis_path)
    region_units = _region_primary_units(analysis_path)
    rows = []
    for component_id in sorted(_STUDY_COMPONENT_IDS):
        component_root = analysis_path / "outputs" / "components" / component_id
        for region_id in _ROBUSTNESS_REGIONS:
            root = component_root if region_id == "whole_head" else component_root / "regions" / region_id

            def _load(name: str, root: Path = root) -> dict:
                path = root / name
                return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

            anova = _load("rm_anova_refresh.v1.json")
            friedman = _load("friedman.v1.json")
            wilcoxon = _load("wilcoxon_hl_robustness.v2.json")
            influence = _load("leave_one_run_out_primary.v2.json")
            if region_id == "whole_head":
                primary_path = component_root / "primary_run_level.v1.json"
                primary_pathways = (
                    (json.loads(primary_path.read_text(encoding="utf-8")).get("pathways") or {})
                    if primary_path.is_file()
                    else {}
                )
            else:
                primary_pathways = region_units.get((component_id, region_id)) or {}
            rows.append(
                {
                    "component_id": component_id,
                    "region_id": region_id,
                    "region_matches": region_id == "whole_head" or all(
                        item.get("region_id") == region_id
                        for item in (anova, friedman, wilcoxon, influence)
                    ),
                    "anova_status": {s: (anova.get(s) or {}).get("status") for s in ("sd", "wireless")},
                    "friedman_status": {s: (friedman.get(s) or {}).get("status") for s in ("sd", "wireless")},
                    "wilcoxon_status": {s: (wilcoxon.get(s) or {}).get("status") for s in ("sd", "wireless")},
                    "influence_status": influence.get("status"),
                    "influence_schema_version": influence.get("schema_version"),
                    "influence_schema_current": (
                        influence.get("schema_version") == LEAVE_ONE_OUT_SCHEMA_VERSION
                    ),
                    "influence_older_schema": (
                        None
                        if influence.get("schema_version") == LEAVE_ONE_OUT_SCHEMA_VERSION
                        else f"older schema {influence.get('schema_version') or 'unversioned'}: "
                        f"re-run the analysis (expected {LEAVE_ONE_OUT_SCHEMA_VERSION})"
                    ),
                    "primary_unit_found": bool(primary_pathways),
                    "expected_matches_primary_basis": _omission_basis_matches_primary(
                        influence.get("expected_omission_count_by_recording"), primary_pathways
                    ),
                    "omission_count_by_recording": influence.get("omission_count_by_recording"),
                    "expected_omission_count_by_recording": influence.get(
                        "expected_omission_count_by_recording"
                    ),
                    "run_exclusion_performed": influence.get("run_exclusion_performed"),
                }
            )
    passed = all(
        all(
            value == "complete"
            for key in ("anova_status", "friedman_status", "wilcoxon_status")
            for value in row[key].values()
        )
        and row["region_matches"]
        # The whole head keeps its pre-D-149 rule; another region must find its main test's unit.
        and (row["region_id"] == "whole_head" or row["primary_unit_found"])
        and row["influence_schema_current"]
        and row["influence_status"] == "complete"
        and row["expected_matches_primary_basis"]
        and bool(row["expected_omission_count_by_recording"])
        and all(
            count in (12, 24)
            for count in row["expected_omission_count_by_recording"].values()
        )
        and row["omission_count_by_recording"]
        == row["expected_omission_count_by_recording"]
        and row["run_exclusion_performed"] is False
        for row in rows
    )
    return passed, rows


def holm_family_evidence(multiplicity: dict) -> tuple[bool, list[dict]]:
    """The four confirmatory families of eight tests (D-149, D-178), and the robustness Holm families:
    the rank check, ANOVA and Friedman over the same eight test ids; the exploratory mixed
    model whole-head, over the family's four component ids."""

    confirmatory = multiplicity.get("confirmatory_families") or {}
    # D-178: the robustness families still cover all six D-78 families; the two third-harmonic
    # ones are saved beside the four confirmatory ones as exploratory families (no decisions).
    exploratory = multiplicity.get("exploratory_families") or {}
    evidence = []
    passed = True
    for group in (
        "lmm_sensitivity_by_d78_family",
        "wilcoxon_robustness_by_d78_family",
        "anova_by_d78_family",
        "friedman_by_d78_family",
    ):
        for family_id, family in (multiplicity.get(group) or {}).items():
            source = confirmatory.get(family_id) or exploratory.get(family_id) or {}
            members = set(
                source.get("member_component_ids") or []
                if group == "lmm_sensitivity_by_d78_family"
                else source.get("member_test_ids") or []
            )
            required = set(
                family.get("required_test_ids") or (family.get("raw_p_values") or {}).keys()
            )
            evidence.append(
                {
                    "family": f"{group}.{family_id}",
                    "status": family.get("status"),
                    "required_test_ids": sorted(required),
                    "method": family.get("method"),
                }
            )
            if group == "lmm_sensitivity_by_d78_family":
                # Exploratory: a family may be incomplete when a fit did not converge.
                status_ok = family.get("status") in {
                    "complete", "not_evaluable_incomplete_frozen_family"
                } and len(members) == 4
            else:
                status_ok = (
                    family.get("status") == "complete"
                    and family.get("method") == "holm_step_down"
                    and len(members) == 8
                )
            passed = passed and required == members and status_ok
        passed = passed and len(multiplicity.get(group) or {}) == 6
    # the four confirmatory families (D-178), each Holm over its own eight tests (4 rates x 2 regions).
    passed = passed and sorted(confirmatory) == ["H1", "H2a.1", "H2a.2", "H2b.2"]
    passed = passed and sorted(exploratory) == ["H2a.3", "H2b.3"]
    for family_id, family in confirmatory.items():
        members = list(family.get("member_test_ids") or [])
        evidence.append(
            {
                "family": f"confirmatory.{family_id}",
                "status": family.get("status"),
                "required_test_ids": sorted(members),
                "method": family.get("method"),
            }
        )
        passed = passed and (
            family.get("status") == "complete"
            and family.get("method") == "holm_step_down"
            and len(members) == 8
            and len(family.get("member_component_ids") or []) == 4
            and sorted(family.get("adjusted_p_values") or {}) == sorted(members)
            and family.get("eligible_tests_removed_after_results") is False
        )
    passed = passed and len(confirmatory) == 4  # D-178
    return passed, evidence



def validate_synthetic_campaign(
    *,
    data_root: str | Path,
    run_results: list[dict],
    experiment: dict,
    analysis: dict,
    report: dict | None,
) -> dict:
    """Validate exact current ordinary outputs without choosing results."""

    root = Path(data_root)
    policy = synthetic_expectation_policy()
    checks = []
    run_ids = [row.get("run_id") for row in run_results]
    slots = [row.get("run_slot") for row in run_results]
    pairs = [row.get("reversal_pair_id") for row in run_results]
    attempt_identities = [
        (row.get("run_id"), row.get("attempt_id")) for row in run_results
    ]
    condition_counts = {
        condition: sum(
            list(row.get("condition_sequence") or []).count(condition)
            for row in run_results
        )
        for condition in (72, 80, 90, 120)
    }
    allocation = FrozenAllocationRuntime()
    frozen_sequence_evidence = []
    for slot, row in enumerate(run_results, start=1):
        expected = allocation.execution_snapshot(
            slot,
            AcquisitionPurpose.PIPELINE_TEST,
        )
        frozen_sequence_evidence.append(
            {
                "run_slot": row.get("run_slot"),
                "sequence_matches": row.get("condition_sequence")
                == expected["flat_sequence"],
                "allocation_digest_matches": row.get(
                    "allocation_slot_entry_digest"
                )
                == expected["allocation_slot_entry_digest"],
                "reversal_pair_matches": row.get("reversal_pair_id")
                == expected.get("reversal_pair_id"),
            }
        )
    checks.extend(
        [
            _check("24_unique_runs", len(run_ids) == len(set(run_ids)) == 24, run_ids),
            _check(
                "24_frozen_slots",
                slots == [f"experiment1.v1-run-{index:02d}" for index in range(1, 25)],
                slots,
            ),
            _check(
                "24_exact_frozen_sequences",
                len(frozen_sequence_evidence) == 24
                and all(
                    row["sequence_matches"]
                    and row["allocation_digest_matches"]
                    and row["reversal_pair_matches"]
                    for row in frozen_sequence_evidence
                ),
                frozen_sequence_evidence,
            ),
            _check(
                "12_reversal_pairs",
                len(set(pairs)) == 12 and all(pairs.count(pair) == 2 for pair in set(pairs)),
                pairs,
            ),
            _check(
                "2304_retained_epochs",
                sum(int(row.get("epoch_count") or 0) for row in run_results) == 2304,
                [row.get("epoch_count") for row in run_results],
            ),
            _check(
                "24_unique_ordinary_attempts",
                len(attempt_identities) == len(set(attempt_identities)) == 24
                and all(run_id and attempt_id for run_id, attempt_id in attempt_identities),
                attempt_identities,
            ),
            _check(
                "576_epochs_per_condition",
                condition_counts == {72: 576, 80: 576, 90: 576, 120: 576},
                condition_counts,
            ),
            _check(
                "no_production_effect",
                all(
                    row.get("formal_slot_effect") == "none"
                    and row.get("production_eligible") is False
                    for row in run_results
                ),
                "all synthetic Run records are non-production",
            ),
        ]
    )
    ordinary_run_evidence = []
    feature_publications = []
    store = ResearchProvenanceStore(root)
    for row in run_results:
        run_id = str(row["run_id"])
        attempt_id = str(row["attempt_id"])
        context_id = str(row["campaign_context"])
        attempt = store.root / "pipeline_test" / context_id / run_id / attempt_id
        source_manifest = store.load(attempt)
        raw_inventory = verify_raw_inventory(attempt, source_manifest)
        extraction_ref = row["run_extraction"]
        verified_run = verify_ordinary_run_extraction(
            extraction_ref["path"],
            expected_run_id=run_id,
            expected_attempt_id=attempt_id,
            expected_config_id=extraction_ref["extraction_config_id"],
            expected_purpose="PIPELINE_TEST",
            expected_context_id=context_id,
        )
        manifest_row = verified_run["manifest"]
        feature_ref = row["run_features"]
        verified_feature = verify_ordinary_run_features(
            feature_ref["path"],
            expected_run_id=run_id,
            expected_attempt_id=attempt_id,
            expected_config_id=feature_ref["feature_config_id"],
        )
        feature_publications.append(verified_feature)
        ordinary_run_evidence.append(
            {
                "run_id": run_id,
                "attempt_id": attempt_id,
                "campaign_context": context_id,
                "extraction_id": manifest_row.get("extraction_id"),
                "run_feature_id": verified_feature["manifest"].get("run_feature_id"),
                "scientific_purpose": manifest_row.get("scientific_purpose"),
                "paired_extractable_epochs": (
                    manifest_row.get("output_facts", {}).get("qc_completeness_status") or {}
                ).get("paired_extractable_epochs"),
                "raw_file_count": len(raw_inventory),
            }
        )
    checks.append(
        _check(
            "all_ordinary_attempts_extractions_and_features_verified",
            len(ordinary_run_evidence) == 24
            and all(
                row["attempt_id"]
                and row["extraction_id"]
                and row["run_feature_id"]
                and row["scientific_purpose"] == "PIPELINE_TEST"
                and row["paired_extractable_epochs"] == 96
                for row in ordinary_run_evidence
            ),
            ordinary_run_evidence,
        )
    )
    analysis_verified = verify_ordinary_analysis(
        analysis["path"],
        expected_analysis_id=analysis["analysis_id"],
    )
    manifest = analysis_verified["manifest"]
    dataset_verified = verify_experiment_dataset(
        experiment["path"],
        data_root=root,
    )
    # ``report`` is None only when re-validating an existing workspace against an
    # analysis that has no rendered report: that one check is then "skipped".
    report_verified = (
        verify_ordinary_report(
            report["path"],
            expected_report_id=report["report_id"],
        )
        if report is not None
        else None
    )
    checks.append(
        _check(
            "24_ordinary_run_features",
            len(feature_publications) == 24
            and all(
                item["manifest"].get("schema_version") == ORDINARY_RUN_FEATURE_SCHEMA
                for item in feature_publications
            ),
            len(feature_publications),
        )
    )
    states = manifest["result_states"]
    checks.extend(
        [
            _check(
                "ordinary_current_analysis",
                manifest.get("schema_version") == ORDINARY_ANALYSIS_SCHEMA
                and manifest.get("purpose") == "PIPELINE_TEST"
                and len(manifest.get("ordered_run_features") or []) == 24,
                manifest.get("analysis_id"),
            ),
            _check(
                "ordinary_complete_testing_dataset",
                dataset_verified["manifest"].get("dataset_id") == experiment.get("dataset_id")
                and dataset_verified["manifest"].get("purpose") == "PIPELINE_TEST",
                experiment.get("dataset_id"),
            ),
            _check(
                "frozen_statistical_outputs",
                manifest.get("execution_status") == "complete"
                and states.get("analysis_execution_status") == "complete"
                and states.get("report_layer_calculations_allowed") is False
                and states.get("scientific_purpose") == "PIPELINE_TEST",
                states,
            ),
            (
                _check(
                    "render_only_report",
                    report_verified["manifest"].get("report_id") == report.get("report_id")
                    and (report_verified["manifest"].get("analysis") or {}).get("analysis_purpose")
                    == "PIPELINE_TEST",
                    report.get("report_id"),
                )
                if report is not None
                else {
                    "check_id": "render_only_report",
                    "status": "skipped",
                    "evidence": "no rendered report is bound to this analysis",
                }
            ),
        ]
    )
    component_dirs = list((Path(analysis["path"]) / "outputs" / "components").glob("condition_*_h*"))
    components = build_component_registry()["components"]
    expected_component_ids = {row["component_id"] for row in components}
    map_dirs = [
        Path(analysis["path"]) / "outputs" / "maps" / map_id
        for map_id in (
            "wireless_condition",
            "sd_condition",
            "stream_condition_difference",
        )
    ]
    checks.extend(
        [
            _check(
                "h1_h3_component_artifacts",
                {path.name for path in component_dirs} == expected_component_ids,
                sorted(path.name for path in component_dirs),
            ),
            _check(
                "three_cluster_and_fdr_maps",
                all(
                    (path / "cluster_result.v1.json").is_file()
                    and (path / "pointwise_fdr_result.v1.json").is_file()
                    for path in map_dirs
                ),
                [path.name for path in map_dirs if path.is_dir()],
            ),
        ]
    )
    spectral = _spectral_expectation_evidence(
        feature_publications,
        run_results,
        components,
        policy,
        analysis["path"],
    )
    checks.extend(
        [
            _check(
                "ordinary_component_coordinate_contracts",
                spectral["coordinate_contracts_pass"],
                {
                    "component_registry_digest": policy["component_registry_digest"],
                    "verified_run_feature_count": len(feature_publications),
                },
            ),
            _check(
                "emulator_component_signs_and_channel_pattern",
                all(
                    row["sign_pass"] and row["channel_pattern_pass"]
                    for row in spectral["component_summaries"]
                ),
                spectral["component_summaries"],
            ),
            _check(
                "raw_50hz_recovery",
                all(
                    value >= policy["tolerances"]["raw_minus_notched_50hz_gain_db"]
                    for value in spectral["processing"]["raw_minus_notched_50hz_gain_db"].values()
                ),
                spectral["processing"]["raw_minus_notched_50hz_gain_db"],
            ),
        ]
    )
    direction_evidence = _lmm_sensitivity_direction_evidence(analysis)
    checks.append(
        _check(
            "positive_lmm_recovery_when_evaluable",
            lmm_direction_check_passes(direction_evidence),
            direction_evidence,
        )
    )
    hl_evidence = []
    for condition in (72, 80, 90, 120):
        component_id = f"condition_{condition}_h1"
        path = (
            Path(analysis["path"])
            / "outputs"
            / "components"
            / component_id
            / "wilcoxon_hl_robustness.v2.json"
        )
        values = json.loads(path.read_text(encoding="utf-8"))
        for stream in ("sd", "wireless"):
            item = values.get(stream) or {}
            hl_evidence.append(
                {
                    "component_id": component_id,
                    "stream": stream,
                    "status": item.get("status"),
                    "estimate_db": item.get("hodges_lehmann_pseudomedian_db"),
                }
            )
    checks.append(
        _check(
            "positive_h1_hodges_lehmann_recovery",
            all(
                row["status"] == "complete"
                and float(row["estimate_db"]) > 0.0
                for row in hl_evidence
            ),
            hl_evidence,
        )
    )
    # D-149: every robustness check runs on each test's own recording AND region
    # (48 tests = 12 components x 2 recordings x 2 regions; one file set per component and region).
    robustness_pass, robustness_artifacts = robustness_artifact_evidence(Path(analysis["path"]))
    checks.append(
        _check(
            "anova_friedman_wilcoxon_and_influence_per_recording",
            robustness_pass,
            robustness_artifacts,
        )
    )
    multiplicity = json.loads(
        (
            Path(analysis["path"])
            / "outputs"
            / "multiplicity"
            / "planned_families.v2.json"
        ).read_text(encoding="utf-8")
    )
    family_pass, family_evidence = holm_family_evidence(multiplicity)
    checks.append(
        _check("exact_frozen_holm_families", family_pass, family_evidence)
    )
    map_evidence = []
    map_pass = True
    for map_path in map_dirs:
        cluster = json.loads(
            (map_path / "cluster_result.v1.json").read_text(encoding="utf-8")
        )
        fdr = json.loads(
            (map_path / "pointwise_fdr_result.v1.json").read_text(encoding="utf-8")
        )
        row = {
            "map_id": map_path.name,
            "cluster_status": cluster.get("status"),
            "permutation_seed": cluster.get("permutation_seed"),
            "permutation_count": cluster.get("n_permutations"),
            "significant_cluster_count": sum(
                bool(item.get("familywise_significant"))
                for item in cluster.get("clusters") or []
            ),
            "fdr_status": fdr.get("status"),
            "fdr_rejection_count": fdr.get("rejection_count"),
        }
        map_evidence.append(row)
        map_pass = map_pass and (
            row["cluster_status"] == "complete"
            and row["permutation_seed"] == 913682553
            and row["permutation_count"] == 10000
            and row["fdr_status"] == "complete"
        )
    checks.append(
        _check("exact_cluster_and_distinct_fdr_maps", map_pass, map_evidence)
    )
    failed = _failed_check_ids(checks)
    return {
        "schema_version": "synthetic_expectation_report.v1",
        "expectation_policy": policy,
        "dataset_id": experiment["dataset_id"],
        "analysis_id": analysis["analysis_id"],
        "report_id": report["report_id"] if report is not None else None,
        "checks": checks,
        "status": "pass" if not failed else "fail",
        "failed_checks": failed,
    }
