"""Runtime authority for the immutable Experiment 1 allocation."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from eeg.contracts.acquisition import AllocationSlotEffect
from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.run_count import main_slot_pool_count, validate_main_planned_run_count
from eeg.sequence_allocation import load_allocation, lookup_run_entry


EXPECTED_ALLOCATION_BYTE_DIGEST = "sha256:d12829fc310a72f13590a2251446073d991fe2539515a7eb622069ba227f9826"


class FrozenAllocationRuntime:
    def __init__(self, allocation_path: str | Path | None = None) -> None:
        root = Path(__file__).resolve().parents[2]
        self.path = Path(allocation_path) if allocation_path else (
            root / "experiment_manifests" / "experiment1.v1" / "experiment_sequence_allocation.v1.json"
        )
        self.allocation = load_allocation(self.path)
        byte_digest = file_sha256(self.path)
        if byte_digest != EXPECTED_ALLOCATION_BYTE_DIGEST:
            raise RuntimeError("Frozen Experiment 1 allocation byte digest mismatch")
        self.byte_digest = byte_digest

    def slot(self, run_number: int) -> dict[str, Any]:
        entry = lookup_run_entry(self.allocation, int(run_number))
        entry["allocation_byte_digest"] = self.byte_digest
        entry["allocation_slot_entry_digest"] = canonical_json_sha256(entry)
        return entry

    def execution_snapshot(
        self, run_number: int, purpose: AcquisitionPurpose
    ) -> dict[str, Any]:
        entry = self.slot(run_number)
        effect = AllocationSlotEffect(
            allocation_slot_ref=entry["run_slot_id"],
            allocation_slot_entry_digest=entry["allocation_slot_entry_digest"],
            scientific_purpose=purpose,
            consumes_formal_slot=purpose is AcquisitionPurpose.MAIN_EXPERIMENT,
            formal_slot_effect=(
                "reserved" if purpose is AcquisitionPurpose.MAIN_EXPERIMENT else "none"
            ),
        )
        return {
            "schema_version": "frozen_allocation_execution_snapshot.v1",
            **deepcopy(entry),
            **effect.to_dict(),
        }

    def list_slots(self, count: int | None = None) -> list[dict[str, Any]]:
        """The allocation's slots, 1..24 (the pool); with ``count`` (a Main planned Run count,
        PM pm162) only the prefix 1..count, i.e. reversal pairs 1..count/2."""

        last = main_slot_pool_count() if count is None else validate_main_planned_run_count(count)
        return [
            {
                **self.slot(number),
                "main_experiment_slot_status": "awaiting_preregistration_freeze",
                "main_experiment_slot_effect": "none",
            }
            for number in range(1, last + 1)
        ]
