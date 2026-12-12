from __future__ import annotations

import json
from pathlib import Path

import pytest

from eeg.acquisition import AttemptRegistry, FrozenAllocationRuntime
from eeg.acquisition.semantic_markers import semantic_event_id_int
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.protocol_execution import build_execution_plan
from eeg.protocols import AliasingSequenceTracker, ProtocolRunManager


class _Board:
    is_streaming = True
    is_emulator = False
    sample_rate = 125
    sd_sample_rate = 250
    source_mode = "test"
    mains_freq = 50
    board_id = "CYTON_DAISY_BOARD"
    serial_port = "AUDIT"

    def __init__(self):
        self.board = self

    def config_board(self, _command):
        return ""


def _purpose_snapshot(purpose: AcquisitionPurpose) -> dict:
    pipeline = purpose is AcquisitionPurpose.PIPELINE_TEST
    return {
        "schema_version": "acquisition_purpose_snapshot.v1",
        "purpose": purpose.value,
        "selected_at": "2026-01-01T00:00:00+00:00",
        "revision": 1,
        "policy": {},
        "scientific_purpose": purpose.value,
        "confirmatory_eligible": False,
        "formal_readiness": False,
        "required_report_markings": ["pipeline_test_non_scientific_v1"] if pipeline else [],
    }


@pytest.mark.tier3
def test_all_24_slots_and_both_nonformal_purposes_use_only_stored_allocation(
    tmp_path: Path, monkeypatch
):
    runtime = FrozenAllocationRuntime()
    registry = AttemptRegistry(tmp_path)

    def legacy_authority_forbidden(*_args, **_kwargs):
        raise AssertionError("legacy/random sequence authority was consulted")

    monkeypatch.setattr(AliasingSequenceTracker, "preview_next", legacy_authority_forbidden)

    for purpose in (AcquisitionPurpose.TECHNICAL_VALIDATION, AcquisitionPurpose.PIPELINE_TEST):
        for run_number in range(1, 25):
            slot = runtime.slot(run_number)
            expected = list(slot["flat_sequence"])
            expected_digest = slot["allocation_slot_entry_digest"]
            snapshot = runtime.execution_snapshot(run_number, purpose)
            # D-106: production passes the campaign scope at allocation
            # (eeg/protocol_start_service.py); the attempt record carries it.
            attempt = registry.reserve(
                snapshot,
                _purpose_snapshot(purpose),
                semantic_campaign_id="audit-campaign-1",
            )
            manager = ProtocolRunManager(
                base_dir=tmp_path,
                allocation_runtime=runtime,
                attempt_registry=registry,
            )

            preview = manager.next_aliasing_sequence(run_number)
            browser_payload = manager.aliasing_stimulus_payload(run_number)
            assert preview["allocation_slot_entry_digest"] == expected_digest
            assert browser_payload["sequence"] == expected
            assert browser_payload["allocation_slot_entry_digest"] == expected_digest
            assert snapshot["flat_sequence"] == expected
            assert snapshot["allocation_slot_entry_digest"] == expected_digest
            assert attempt["allocation_snapshot"]["flat_sequence"] == expected
            assert attempt["allocation_slot_entry_digest"] == expected_digest

            started = manager.start(
                "aliasing_nyquist_proof",
                board_manager=_Board(),
                config={
                    "phase7a1_attempt": attempt,
                    "frozen_allocation": snapshot,
                    "scientific_purpose": purpose.value,
                    "prng_seed": "forged-random-authority",
                    "presentation_order_rates": [120] * 96,
                    "aliasing_sequence": {"sequence": [72] * 96},
                    "require_vr_ack": False,
                },
            )
            assert started["config"]["presentation_order_rates"] == expected
            assert "prng_seed" not in started["config"]
            plan = build_execution_plan(
                manager.get_protocol("aliasing_nyquist_proof"),
                run_id=started["run_id"],
                config=started["config"],
            )
            assert [block.rate_hz for block in plan.blocks] == expected
            assert plan.design["allocation_slot_entry_digest"] == expected_digest
            manager.record_execution_plan(plan.to_dict())

            run_dir = Path(started["run_dir"])
            stimulus = json.loads((run_dir / "stimulus_sequence.json").read_text(encoding="utf-8"))
            manifest = json.loads((run_dir / "run_manifest.json").read_text(encoding="utf-8"))
            protocol_runtime = json.loads(
                (run_dir / "raw" / "host_events" / "protocol_runtime.json").read_text(
                    encoding="utf-8"
                )
            )
            assert stimulus["sequence"] == expected
            assert [block["rate_hz"] for block in stimulus["blocks"]] == expected
            assert stimulus["design"]["allocation_slot_entry_digest"] == expected_digest
            assert manifest["scientific_identity"]["condition_sequence"] == expected
            assert manifest["scientific_identity"]["allocation_slot_entry_digest"] == expected_digest
            assert protocol_runtime["config"]["presentation_order_rates"] == expected
            assert protocol_runtime["config"]["frozen_allocation"]["allocation_slot_entry_digest"] == expected_digest

            semantic_ids = [
                semantic_event_id_int(started["run_id"], "CONDITION_ONSET", index)
                for index in range(96)
            ]
            assert len(set(semantic_ids)) == 96
            assert semantic_ids == [
                semantic_event_id_int(started["run_id"], "CONDITION_ONSET", index)
                for index in range(96)
            ]

            manager._writer.close()
            manager._writer = None
            manager.active_run = None
