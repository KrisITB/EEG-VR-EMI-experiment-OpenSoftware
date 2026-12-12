from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.freeze_record_helpers import frozen_record_refs
from eeg.acquisition.allocation_runtime import FrozenAllocationRuntime
from eeg.acquisition.attempts import AttemptRegistry
from eeg.acquisition.study_state import Experiment1StudyState
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.operational_qc.main_run import (
    MainRunOperationalQCError,
    MainRunProgression,
    evaluate_main_run_operational_qc,
    publish_main_run_operational_qc,
    verify_main_run_operational_qc,
)
from eeg.operational_qc.thresholds import (
    REQUIRED_THRESHOLDS,
    TEST_ONLY_SCHEMA_VERSION,
    THRESHOLD_TABLE,
    ThresholdAuthorityError,
    build_threshold_set,
    validate_operational_threshold_authority,
)
from eeg.phantom_impedance_policy import (
    CHANNEL_POSITION_MAP,
    TEST_SCHEMA_VERSION,
    load_active_phantom_impedance_policy,
)
from tests.impedance_v2_fixtures import approved_test_method_authority, scan_v2


COMMIT = "1" * 40
DIGEST = "sha256:" + ("2" * 64)
CHANNELS = [f"CH{i}" for i in range(1, 17)]


def threshold_authority(*, approved=True, bad_units=False, display_rate_limit_hz=None) -> dict:
    """D-26 stage 2 (round 20 item 1): the new bare threshold-set shape --
    direction/unit are THRESHOLD_TABLE's own fixed knowledge, this fixture
    supplies only raw numbers (plus, for `bad_units`, a hand-corrupted unit
    to exercise the malformed-threshold rejection path, since
    :func:`build_threshold_set` itself can never produce a wrong unit)."""

    values = {
        "sync_anchors_min_count": 8,
        "anchor_temporal_span_min_s": 60.0,
        "effective_sd_rate_min_hz": 249.0,
        "effective_sd_rate_max_hz": 251.0,
        "absolute_drift_max_ppm": 100.0,
        "residual_rms_max_s": 0.01,
        "median_absolute_residual_max_s": 0.01,
        "p95_absolute_residual_max_s": 0.02,
        "absolute_residual_max_s": 0.03,
        "changed_rate_boundary_timeout_max_s": 10.0,
        "same_rate_boundary_timeout_max_s": 10.0,
        "adb_verification_timeout_max_s": 10.0,
        "screenshot_timeout_max_s": 10.0,
        "marker_timestamp_readiness_timeout_max_s": 10.0,
        "post_restoration_settling_interval_min_s": 2.0,
    }
    schema_version = TEST_ONLY_SCHEMA_VERSION if approved else "experiment1_operational_qc_threshold_set.v1"
    unsigned = {
        "schema_version": schema_version,
        "source": "hardware",
        "config_fingerprint": "sha256:" + "f" * 64,
        "record": None,
        "thresholds": {
            key: {
                "value": values[key],
                "unit": "wrong" if bad_units and key == "residual_rms_max_s" else entry["unit"],
                "comparison": entry["comparison"],
            }
            for key, entry in THRESHOLD_TABLE.items()
        },
    }
    if display_rate_limit_hz is not None:
        # the sixteenth quality limit, as a Main freeze copies it from the signed record
        unsigned["thresholds"]["display_rate_departure_max_hz"] = {
            "value": display_rate_limit_hz, "unit": "hertz", "comparison": "le",
        }
    return {**unsigned, "authority_digest": canonical_json_sha256(unsigned)}


def phantom_authority() -> dict:
    authority = load_active_phantom_impedance_policy()
    authority.update(
        schema_version=TEST_SCHEMA_VERSION,
        status="approved",
        test_only=True,
        investigator_approval={
            "approved": True,
            "approved_by": "TEST FIXTURE - NOT AN APPROVAL",
            "approved_at": "2026-08-02T00:00:00+00:00",
        },
        effective_timestamp="2026-08-02T00:00:00+00:00",
    )
    authority["digest"] = canonical_json_sha256(
        {key: value for key, value in authority.items() if key != "digest"}
    )
    return authority


def phantom_scan(run_id: str, phase: str, values=None, *, attempt_id=None) -> dict:
    return scan_v2(
        run_id, phase, values or [155.0] * 16, attempt_id=attempt_id
    )


def reseal_phantom_scan(scan: dict) -> None:
    for row in scan["channel_transactions"]:
        row["seal"]["digest"] = canonical_json_sha256(
            {key: value for key, value in row.items() if key != "seal"}
        )
    scan["seal"]["digest"] = canonical_json_sha256(
        {key: value for key, value in scan.items() if key != "seal"}
    )


def feasible_block(slot: dict, *, lost: frozenset[int] = frozenset()) -> dict:
    """D-135 evidence block as ``assess_run_feasibility`` writes it for an extractable Run."""

    from eeg.extraction.sd_epoch_floor import count_sd_epoch_floor

    floor = count_sd_epoch_floor([
        {
            "sequence_index": index,
            "condition_hz": condition,
            "sd": {"sd_evaluability": "not_evaluable_on_sd" if index in lost else "evaluable"},
        }
        for index, condition in enumerate(slot["flat_sequence"])
    ])
    return {
        "schema_version": "main_run_extraction_feasibility.v1",
        "placement": {
            "policy": "d98_host_send_time_placement.v1",
            "basis": "host_send_times",
            "latency_allowance_ms": 0.0,
        },
        "extractable": True,
        "refusal": None,
        "sd_epoch_floor": floor,
        "feasible": floor["run_counts"],
    }


def complete_evidence(slot: dict, *, run_id="run-main-test", attempt_id=None) -> dict:
    epochs = []
    for index, condition in enumerate(slot["flat_sequence"], start=1):
        epochs.append({
            "index": index,
            "condition_hz": condition,
            "wireless": {
                "sample_count": 1250, "channels": CHANNELS, "finite": True,
                "prohibited_placeholders": 0, "duplicate_rows": 0,
                "unrecoverable_gaps": 0, "rail_or_saturation": False,
                "corrupt_card_row_copies": [],
            },
            "sd": {
                "sample_count": 2500, "channels": CHANNELS, "finite": True,
                "prohibited_placeholders": 0, "duplicate_rows": 0,
                "unrecoverable_gaps": 0, "rail_or_saturation": False,
            },
        })
    return {
        "identity": {
            "run_id": run_id,
            "attempt_id": attempt_id or run_id,
            "purpose": "MAIN_EXPERIMENT",
            "formal_slot": f"run_{int(slot['run_number']):03d}" if attempt_id else slot["run_slot_id"],
            "slot_number": slot["run_number"],
            "sequence_digest": slot["sequence_digest"],
            "allocation_slot_entry_digest": slot["allocation_slot_entry_digest"],
            "reversal_pair_id": slot["reversal_pair_id"],
            "reversal_role": slot["reversal_role"],
            "acquisition_core_identity": "acquisition-seal:test",
            "run_bundle_identity": "bundle-seal:test",
            "run_extraction_identity": "run-extraction-seal:test",
            "experiment_extraction_identity": "experiment-extraction-seal:test",
            "run_manifest_ref": "run_manifest.json" if attempt_id else None,
        },
        "raw_inventory_verified": True if attempt_id else None,
        "reversal_verified": True,
        "run_signature_complete": True,
        "run_signature_unambiguous": True,
        "run_signature_state": "matched_complete",
        "lost_condition_onset_count": 0,
        "extraction_feasibility": feasible_block(slot),
        "accepted_run_already_exists": False,
        "epochs": epochs,
        "sd_source": {"attached": True, "bytes_verified": True, "digest_verified": True},
        "markers": {key: True for key in (
            "run_start_valid", "run_end_valid", "condition_events_complete",
            "event_ids_complete", "run_identity_matches",
            "no_conflicting_valid_frame", "unambiguous",
        )},
        "synchronization_evidence": {key: True for key in (
            "affine_fit_available", "anchors_present", "epoch_boundaries_unambiguous",
            "sd_alignment_complete_without_conflicts",
        )},
        "refresh_evidence": {key: True for key in (
            "requests_present", "webxr_completion_present", "adb_active_mode_present",
            "screenshots_present", "white_scene_restored", "readiness_before_retained_start",
            "no_post_start_operations", "retained_adherence_complete",
            "evidence_overlay_hidden_acknowledged", "retained_window_rule_current",  # Main QC v6
        )},
        "phantom_impedance_scans": {
            "preflight": phantom_scan(run_id, "preflight", attempt_id=attempt_id),
            "postflight": phantom_scan(run_id, "postflight", attempt_id=attempt_id),
        },
        "publication_integrity": {key: True for key in (
            (
                "run_manifest_valid", "raw_files_present", "byte_sizes_verified",
                "sha256_verified", "source_references_resolve",
            ) if attempt_id else (
                "acquisition_core_verified", "run_bundle_verified", "run_extraction_verified",
                "inventories_verified", "source_references_resolve", "byte_sizes_verified",
                "sha256_verified", "canonical_registration_resolved", "not_corrupt_or_quarantined",
            )
        )},
        "threshold_metrics": {
            "valid_synchronization_anchors": 10,
            "anchor_temporal_span_s": 80.0,
            "effective_sd_rate_hz": 250.0,
            "absolute_drift_ppm": 20.0,
            "residual_rms_s": 0.005,
            "median_absolute_residual_s": 0.004,
            "p95_absolute_residual_s": 0.008,
            "maximum_absolute_residual_s": 0.009,
            "maximum_changed_rate_boundary_s": 5.0,
            "maximum_same_rate_boundary_s": 5.0,
            "maximum_adb_verification_s": 5.0,
            "maximum_screenshot_s": 5.0,
            "marker_timestamp_readiness_s": 5.0,
            "post_restoration_settling_s": 3.0,
            "maximum_refresh_error_hz": 0.5,
        },
    }


def add_simple_raw(registry: AttemptRegistry, attempt: dict) -> None:
    root = Path(attempt["run_dir"])
    wireless = root / "raw" / "wireless" / "continuous_eeg.csv"
    sd = root / "raw" / "sd" / "OpenBCI-RAW-test.txt"
    wireless.write_bytes(b"wireless-test-input")
    sd.write_bytes(b"sd-test-input")
    registry.provenance.record_raw_files(
        root, [("wireless", wireless), ("sd", sd)]
    )


def evaluate(evidence, slot, authority=None):
    return evaluate_main_run_operational_qc(
        evidence,
        expected_slot=slot,
        threshold_authority=authority,
        phantom_impedance_authority=phantom_authority(),
        impedance_method_authority=approved_test_method_authority(),
        allow_test_only_authority=authority is not None,
        allow_test_only_phantom_policy=True,
        allow_test_only_impedance_method=True,
        isolated_test=True,
    )


def test_complete_hard_fixture_blocks_only_because_production_thresholds_are_absent():
    slot = FrozenAllocationRuntime().slot(1)
    result = evaluate(complete_evidence(slot), slot)
    assert result["overall_status"] == "blocked_pending_thresholds"
    assert result["blocking_failures"] == []
    assert result["blockers"] == ["Approved operational QC threshold authority is absent"]
    assert result["scientific_analysis_generated"] is False


def _mutate_95(value):
    value["epochs"].pop()


def _mutate_balance(value):
    value["epochs"][0]["condition_hz"] = value["epochs"][1]["condition_hz"]


def _mutate_wireless_low(value):
    value["epochs"][36]["wireless"]["sample_count"] = 1249


def _mutate_wireless_high(value):
    value["epochs"][36]["wireless"]["sample_count"] = 1251


def _mutate_sd_low(value):
    value["epochs"][80]["sd"]["sample_count"] = 2499


def _mutate_sd_high(value):
    value["epochs"][80]["sd"]["sample_count"] = 2501


def _mutate_channel(value):
    value["epochs"][0]["wireless"]["channels"] = CHANNELS[:-1]


def _mutate_nonfinite(value):
    value["epochs"][0]["sd"]["finite"] = False


def _mutate_packet_gap(value):
    value["epochs"][0]["wireless"]["unrecoverable_gaps"] = 1


def _mutate_sd_gap(value):
    value["epochs"][80]["sd"]["unrecoverable_gaps"] = 1


def _mutate_rail(value):
    value["epochs"][0]["wireless"]["rail_or_saturation"] = True


def _mutate_live_corrupt_copy(value):
    # pm577: a retained live row that is a radio copy of a P:184-flagged card row. Policy v8
    # (pm623): an isolated copy is repaired, so the failing case is two copies in a row.
    value["epochs"][66]["wireless"]["corrupt_card_row_copies"] = [
        {"wireless_row_index": 52316, "chip": "cyton", "sd_line_number": 435767, "sd_counter": 52},
        {"wireless_row_index": 52317, "chip": "cyton", "sd_line_number": 435769, "sd_counter": 54},
    ]


def _mutate_marker(value):
    value["markers"]["unambiguous"] = False


def _mutate_sync(value):
    value["synchronization_evidence"]["epoch_boundaries_unambiguous"] = False


def _mutate_sequence(value):
    value["epochs"][0]["condition_hz"], value["epochs"][2]["condition_hz"] = (
        value["epochs"][2]["condition_hz"], value["epochs"][0]["condition_hz"]
    )


def _mutate_screenshot(value):
    value["refresh_evidence"]["screenshots_present"] = False


def _mutate_post_start(value):
    value["refresh_evidence"]["no_post_start_operations"] = False


def _mutate_retained_adherence(value):
    value["refresh_evidence"]["retained_adherence_complete"] = False


def _mutate_overlay_hidden_ack(value):
    # G6 (Main QC v6): an epoch without the headset's evidence-panel hide confirmation.
    value["refresh_evidence"]["evidence_overlay_hidden_acknowledged"] = False


def _mutate_pre_impedance(value):
    scan = value["phantom_impedance_scans"]["preflight"]
    scan["channel_transactions"][13]["layer_a"]["compatibility_estimate_kohm"] = 600.0
    reseal_phantom_scan(scan)


def _mutate_post_impedance(value):
    scan = value["phantom_impedance_scans"]["postflight"]
    scan["channel_transactions"][13]["layer_a"]["compatibility_estimate_kohm"] = 600.0
    reseal_phantom_scan(scan)


def _mutate_source_identity(value):
    value["identity"]["acquisition_core_identity"] = None


@pytest.mark.parametrize(
    "mutation",
    [
        _mutate_95, _mutate_balance, _mutate_wireless_low, _mutate_wireless_high,
        _mutate_sd_low, _mutate_sd_high, _mutate_channel, _mutate_nonfinite,
        _mutate_packet_gap, _mutate_sd_gap, _mutate_rail, _mutate_live_corrupt_copy, _mutate_marker, _mutate_sync,
        _mutate_sequence, _mutate_screenshot, _mutate_post_start, _mutate_retained_adherence, _mutate_overlay_hidden_ack,
        _mutate_pre_impedance, _mutate_post_impedance, _mutate_source_identity,
    ],
    ids=[
        "95-epochs", "condition-imbalance", "wireless-1249", "wireless-1251",
        "sd-2499", "sd-2501", "missing-channel", "nonfinite", "packet-gap",
        "sd-row-gap", "rail", "live-copy-of-corrupt-card-row", "marker-ambiguity", "synchronization-ambiguity", "wrong-sequence",
        "missing-screenshot", "post-start-command", "retained-adherence", "overlay-hidden-ack-missing",
        "preflight-impedance",
        "postflight-impedance", "missing-source-identity",
    ],
)
def test_each_hard_invariant_failure_wins_over_missing_thresholds(mutation):
    slot = FrozenAllocationRuntime().slot(1)
    evidence = complete_evidence(slot)
    mutation(evidence)
    result = evaluate(evidence, slot)
    assert result["overall_status"] == "failed"
    assert result["blocking_failures"]


def test_threshold_authority_has_no_default_and_rejects_unapproved_units_and_production_use():
    with pytest.raises(ThresholdAuthorityError, match="absent"):
        validate_operational_threshold_authority(None)
    with pytest.raises(ThresholdAuthorityError, match="must use seconds"):
        validate_operational_threshold_authority(
            threshold_authority(bad_units=True), allow_test_only=True, isolated_test=True
        )
    with pytest.raises(ThresholdAuthorityError, match="forbidden in production"):
        validate_operational_threshold_authority(threshold_authority())
    wrong_direction = json.loads(json.dumps(threshold_authority()))
    wrong_direction["thresholds"]["residual_rms_max_s"]["comparison"] = "ge"
    unsigned = {key: value for key, value in wrong_direction.items() if key != "authority_digest"}
    wrong_direction["authority_digest"] = canonical_json_sha256(unsigned)
    with pytest.raises(ThresholdAuthorityError, match="inconsistent with its fixed direction"):
        validate_operational_threshold_authority(
            wrong_direction, allow_test_only=True, isolated_test=True
        )

    inverted_sd_rate_range = json.loads(json.dumps(threshold_authority()))
    inverted_sd_rate_range["thresholds"]["effective_sd_rate_min_hz"]["value"] = 252.0
    unsigned = {
        key: value
        for key, value in inverted_sd_rate_range.items()
        if key != "authority_digest"
    }
    inverted_sd_rate_range["authority_digest"] = canonical_json_sha256(unsigned)
    with pytest.raises(ThresholdAuthorityError, match="minimum effective SD rate"):
        validate_operational_threshold_authority(
            inverted_sd_rate_range, allow_test_only=True, isolated_test=True
        )


def test_approved_test_fixture_exercises_pass_and_threshold_failures_only_in_isolation():
    slot = FrozenAllocationRuntime().slot(1)
    authority = threshold_authority()
    passed = evaluate(complete_evidence(slot), slot, authority)
    assert passed["overall_status"] == "passed"
    failed_evidence = complete_evidence(slot)
    failed_evidence["threshold_metrics"]["residual_rms_s"] = 0.011
    failed = evaluate(failed_evidence, slot, authority)
    assert failed["overall_status"] == "failed"
    assert "Approved threshold failed: residual_rms_max_s" in failed["blocking_failures"]
    drift_evidence = complete_evidence(slot)
    drift_evidence["threshold_metrics"]["absolute_drift_ppm"] = 101.0
    drift_failed = evaluate(drift_evidence, slot, authority)
    assert drift_failed["overall_status"] == "failed"
    assert "Approved threshold failed: absolute_drift_max_ppm" in drift_failed["blocking_failures"]


def test_publication_is_immutable_sealed_and_corruption_fails(tmp_path):
    slot = FrozenAllocationRuntime().slot(1)
    evidence = complete_evidence(slot)
    published = publish_main_run_operational_qc(
        evidence=evidence, expected_slot=slot, data_root=tmp_path,
        phantom_impedance_authority=phantom_authority(),
        impedance_method_authority=approved_test_method_authority(),
        allow_test_only_phantom_policy=True, allow_test_only_impedance_method=True,
        isolated_test=True,
    )
    assert published["result"]["overall_status"] == "blocked_pending_thresholds"
    assert published["phantom_impedance_authority"]["status"] == "approved"
    assert published["result"]["phantom_contact_policy"]["digest"] == (
        published["phantom_impedance_authority"]["digest"]
    )
    assert published["seal"]["seal_digest"].startswith("sha256:")
    reused = publish_main_run_operational_qc(
        evidence=evidence, expected_slot=slot, data_root=tmp_path,
        phantom_impedance_authority=phantom_authority(),
        impedance_method_authority=approved_test_method_authority(),
        allow_test_only_phantom_policy=True, allow_test_only_impedance_method=True,
        isolated_test=True,
    )
    assert reused["manifest"]["publication_id"] == published["manifest"]["publication_id"]
    result_path = published["path"] + "/qc_result.v1.json"
    value = json.loads(Path(result_path).read_text(encoding="utf-8"))
    value["overall_status"] = "passed"
    Path(result_path).write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(MainRunOperationalQCError, match="verification failed"):
        verify_main_run_operational_qc(published["path"])


def _freeze(store: Experiment1StudyState) -> None:
    store.transition("technical_validation", reason="test", software_commit=COMMIT, record_refs={})
    store.transition(
        "preregistration_frozen", reason="test freeze", software_commit=COMMIT,
        record_refs=frozen_record_refs(COMMIT, frozen_at="2026-08-02T00:00:00Z"),
    )


def _purpose():
    return {"purpose": "MAIN_EXPERIMENT", "required_report_markings": [], "scientific_analysis_allowed": True, "main_experiment_slot_eligible": True}


def test_pass_does_not_advance_then_atomic_acceptance_advances_once(tmp_path):
    data = tmp_path / "data"
    study = Experiment1StudyState(data)
    _freeze(study)
    allocation = FrozenAllocationRuntime()
    registry = AttemptRegistry(data, study_state=study)
    attempt = registry.reserve(allocation.execution_snapshot(1, AcquisitionPurpose.MAIN_EXPERIMENT), _purpose())
    add_simple_raw(registry, attempt)
    evidence = complete_evidence(
        allocation.slot(1), run_id=attempt["run_id"], attempt_id=attempt["attempt_id"]
    )
    published = publish_main_run_operational_qc(
        evidence=evidence, expected_slot=allocation.slot(1), data_root=data,
        threshold_authority=threshold_authority(), allow_test_only_authority=True,
        phantom_impedance_authority=phantom_authority(),
        impedance_method_authority=approved_test_method_authority(),
        allow_test_only_phantom_policy=True,
        allow_test_only_impedance_method=True,
        isolated_test=True,
    )
    with pytest.raises(MainRunOperationalQCError, match="verification failed"):
        verify_main_run_operational_qc(published["path"])
    assert registry.recommended_main_experiment_slot() == 1
    progression = MainRunProgression(
        attempt_registry=registry, frozen_allocation=allocation, study_state=study
    )
    def accept_once(index):
        try:
            return progression.accept(
                run_id=attempt["run_id"], qc_publication_path=published["path"],
                operator_identity=f"isolated-test-{index}", reason="test acceptance",
                allow_test_only_authority=True, allow_test_only_phantom_policy=True,
                allow_test_only_impedance_method=True,
                isolated_test=True,
            )
        except MainRunOperationalQCError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(accept_once, range(2)))
    assert sum(isinstance(value, dict) for value in outcomes) == 1
    assert sum(isinstance(value, MainRunOperationalQCError) for value in outcomes) == 1
    accepted = next(value for value in outcomes if isinstance(value, dict))
    assert accepted["acceptance_status"] == "pending_partner"
    assert accepted["accepted_runs"] == 0
    assert accepted["next_slot"] == 2


def test_blocked_qc_preserves_slot_and_cannot_be_accepted(tmp_path):
    data = tmp_path / "data"
    study = Experiment1StudyState(data)
    _freeze(study)
    allocation = FrozenAllocationRuntime()
    registry = AttemptRegistry(data, study_state=study)
    attempt = registry.reserve(allocation.execution_snapshot(1, AcquisitionPurpose.MAIN_EXPERIMENT), _purpose())
    add_simple_raw(registry, attempt)
    published = publish_main_run_operational_qc(
        evidence=complete_evidence(
            allocation.slot(1), run_id=attempt["run_id"], attempt_id=attempt["attempt_id"]
        ),
        expected_slot=allocation.slot(1), data_root=data,
        phantom_impedance_authority=phantom_authority(),
        impedance_method_authority=approved_test_method_authority(),
        allow_test_only_phantom_policy=True, allow_test_only_impedance_method=True,
        isolated_test=True,
    )
    assert registry.recommended_main_experiment_slot() == 1
    with pytest.raises(MainRunOperationalQCError, match="Only passed"):
        MainRunProgression(
            attempt_registry=registry, frozen_allocation=allocation, study_state=study
        ).accept(
            run_id=attempt["run_id"], qc_publication_path=published["path"],
            operator_identity="test", reason="must fail",
            allow_test_only_phantom_policy=True,
            allow_test_only_impedance_method=True,
            isolated_test=True,
        )


def test_phantom_failure_preserves_evidence_and_retries_same_slot_with_new_attempt(tmp_path):
    data = tmp_path / "data"
    study = Experiment1StudyState(data)
    _freeze(study)
    allocation = FrozenAllocationRuntime()
    registry = AttemptRegistry(data, study_state=study)
    attempt = registry.reserve(
        allocation.execution_snapshot(1, AcquisitionPurpose.MAIN_EXPERIMENT),
        _purpose(),
    )
    add_simple_raw(registry, attempt)
    evidence = complete_evidence(
        allocation.slot(1), run_id=attempt["run_id"], attempt_id=attempt["attempt_id"]
    )
    failed_scan = evidence["phantom_impedance_scans"]["postflight"]
    failed_scan["channel_transactions"][0]["layer_a"]["compatibility_estimate_kohm"] = 4736.0
    reseal_phantom_scan(failed_scan)
    published = publish_main_run_operational_qc(
        evidence=evidence,
        expected_slot=allocation.slot(1),
        data_root=data,
        threshold_authority=threshold_authority(),
        allow_test_only_authority=True,
        phantom_impedance_authority=phantom_authority(),
        impedance_method_authority=approved_test_method_authority(),
        allow_test_only_phantom_policy=True,
        allow_test_only_impedance_method=True,
        isolated_test=True,
    )
    assert published["result"]["overall_status"] == "failed"
    assert published["result"]["phantom_impedance_qc"]["channels_removed"] == []
    assert published["result"]["phantom_impedance_qc"]["whole_run_disposition"] == (
        "preserve_evidence_keep_slot_retry_new_attempt"
    )
    assert Path(published["path"]).name == "qc.json"
    assert registry.recommended_main_experiment_slot() == 1
    retry = registry.reserve(
        allocation.execution_snapshot(1, AcquisitionPurpose.MAIN_EXPERIMENT),
        _purpose(),
    )
    assert retry["run_number"] == 1
    assert retry["run_id"] == attempt["run_id"]
    assert retry["attempt_id"] != attempt["attempt_id"]
    assert retry["run_attempt_number"] == 2


@pytest.mark.parametrize("completion_blocked", [False, True])
def test_slot_24_acceptance_is_unambiguous_and_never_double_advances(
    tmp_path, monkeypatch, completion_blocked
):
    data = tmp_path / "data"
    study = Experiment1StudyState(data)
    _freeze(study)
    allocation = FrozenAllocationRuntime()
    registry = AttemptRegistry(data, study_state=study)
    for number in range(1, 24):
        attempt = registry.reserve(
            allocation.execution_snapshot(number, AcquisitionPurpose.MAIN_EXPERIMENT),
            _purpose(),
        )
        add_simple_raw(registry, attempt)
        published_prior = publish_main_run_operational_qc(
            evidence=complete_evidence(
                allocation.slot(number), run_id=attempt["run_id"],
                attempt_id=attempt["attempt_id"],
            ),
            expected_slot=allocation.slot(number), data_root=data,
            threshold_authority=threshold_authority(), allow_test_only_authority=True,
            phantom_impedance_authority=phantom_authority(),
            impedance_method_authority=approved_test_method_authority(),
            allow_test_only_phantom_policy=True,
            allow_test_only_impedance_method=True, isolated_test=True,
        )
        registry.provenance.accept(
            attempt["run_dir"], operator_identity="isolated-test",
            reason="prepare final-slot test",
            required_authorities=published_prior["qc"]["required_authorities"],
        )
    final_attempt = registry.reserve(
        allocation.execution_snapshot(24, AcquisitionPurpose.MAIN_EXPERIMENT), _purpose()
    )
    add_simple_raw(registry, final_attempt)
    evidence = complete_evidence(
        allocation.slot(24), run_id=final_attempt["run_id"],
        attempt_id=final_attempt["attempt_id"],
    )
    published = publish_main_run_operational_qc(
        evidence=evidence, expected_slot=allocation.slot(24), data_root=data,
        threshold_authority=threshold_authority(), allow_test_only_authority=True,
        phantom_impedance_authority=phantom_authority(),
        impedance_method_authority=approved_test_method_authority(),
        allow_test_only_phantom_policy=True,
        allow_test_only_impedance_method=True,
        isolated_test=True,
    )
    progression = MainRunProgression(
        attempt_registry=registry, frozen_allocation=allocation, study_state=study
    )
    if completion_blocked:
        monkeypatch.setattr(
            registry,
            "reconcile_collection_completion",
            lambda: {
                "status": "blocked",
                "reason": "injected collection-completion blocker",
            },
        )
    result = progression.accept(
        run_id=final_attempt["run_id"], qc_publication_path=published["path"],
        operator_identity="isolated-test", reason="final isolated acceptance",
        allow_test_only_authority=True, allow_test_only_phantom_policy=True,
        allow_test_only_impedance_method=True,
        isolated_test=True,
    )
    assert result["acceptance_status"] == "accepted"
    assert result["accepted_runs"] == 24
    assert result["next_slot"] is None
    assert result["collection_completion"]["status"] == (
        "blocked" if completion_blocked else "reconciled"
    )
    assert result["collection_state"] == (
        "collection_active" if completion_blocked else "collection_complete"
    )
    assert result["analysis_lock"] is True
    with pytest.raises(MainRunOperationalQCError, match="Accepted pair replay conflicts"):
        progression.accept(
            run_id=final_attempt["run_id"],
            qc_publication_path=published["path"],
            operator_identity="isolated-test",
            reason="repeated acceptance must not advance",
            allow_test_only_authority=True,
            allow_test_only_phantom_policy=True,
            allow_test_only_impedance_method=True,
            isolated_test=True,
        )
    assert len(registry.provenance.accepted_index()["accepted"]) == 24
