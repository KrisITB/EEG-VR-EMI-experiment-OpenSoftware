"""Sequence planning for the H1 aliasing proof protocol."""

from __future__ import annotations

import itertools
import json
import random
import secrets
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from collections import Counter
from pathlib import Path
from typing import Optional

from eeg.contracts.scientific_design import EXPERIMENT1_DESIGN, REFRESH_RATES_HZ
from eeg.contracts.run_timing import EXPERIMENT1_RUN_TIMING


ALIASING_HYPOTHESIS = "aliasing_nyquist_proof"
ALIASING_REFRESH_RATES: tuple[int, ...] = REFRESH_RATES_HZ
ALIASING_SEQUENCE_METHOD = "Paired-Reversal Exhaustive Counterbalancing with Session-Level Reversal"
ALIASING_NOVEL_TYPE = "Novel Paired-Reversal Exhaustive"
ALIASING_REVERSAL_TYPE = "Session Reversal"
# These three are per-Run quantities read from the design authority, not the
# study-level Run count.  ``permutations_per_run`` is 24 because 4! = 24, and
# ``permutation_pairs_per_run`` is the 12 paired rows *inside* one Run -- both
# numerically equal to, but distinct from, ``formal_run_count`` (24 Runs) and
# ``reversal_pair_count`` (12 odd/even Run pairs).  Reading the field by name is
# what keeps that distinction visible; see tests/test_run_count_single_source.py.
ALIASING_PERMUTATION_COUNT = EXPERIMENT1_DESIGN.permutations_per_run
ALIASING_REVERSE_PAIR_COUNT = EXPERIMENT1_DESIGN.permutation_pairs_per_run
ALIASING_EPOCH_COUNT = EXPERIMENT1_DESIGN.epochs_per_run
# Sourced from the Run-timing design authority (eeg/contracts/run_timing.py)
# rather than re-declared here -- this and protocol_execution.py's
# DEFAULT_BLOCK_DURATION_S / ALIASING_REFRESH_STABILIZATION_S were previously
# independent literals with the same value by coincidence, not by contract.
ALIASING_DEFAULT_BLOCK_DURATION_S = EXPERIMENT1_RUN_TIMING.condition_duration_s
ALIASING_REFRESH_STABILIZATION_S = EXPERIMENT1_RUN_TIMING.transition_duration_s
ALIASING_PLANNED_EPOCH_BOUNDARIES = ALIASING_EPOCH_COUNT - 1
ALIASING_PLANNED_REFRESH_TRANSITIONS = ALIASING_EPOCH_COUNT - 1 - ALIASING_REVERSE_PAIR_COUNT
ALIASING_PENDING_STATE_FILE = ".aliasing_next_sequence.json"


@dataclass(frozen=True)
class AliasingSequencePlan:
    """
    Represents a generated sequence plan for an aliasing protocol run.

    This dataclass holds the complete counterbalanced sequence, metadata about
    the run execution (like timing and sequence rules), and the required provenance
    fields needed to resume or repeat a specific sequence block.

    Attributes
    ----------
    run_number : int
        The sequential index of the run (1-indexed).
    sequence_type : str
        The descriptive type of the sequence (e.g., 'Novel Paired-Reversal Exhaustive').
    base_seed : str
        The hexadecimal PRNG seed used to generate the permutations.
    sequence : list[int]
        The flat list of refresh rates representing the sequential stimulus epochs.
    permutation_order : list[list[int]]
        The structured list of 4-item blocks used to construct the sequence.
    valid_completed_runs : int
        The number of valid historical runs completed when this plan was created.
    auto_run_number : int
        The default next run index determined by the system.
    run_index_override : bool
        True if the user manually overrode the auto_run_number.
    source_run_id : Optional[str]
        If based on a previous run, the original run identifier.
    source_run_number : Optional[int]
        If based on a previous run, the original run's sequence number.
    generated_at : str
        ISO 8601 timestamp of when the plan was created.
    block_duration_s : float
        The length of each stimulus block in seconds.
    stabilization_s : float
        The planned duration of each inter-epoch stabilization interval (refresh-managed, WHITE screen).
    method : str
        The algorithmic method used to generate the sequence.
    notes : list[str]
        Human-readable notes explaining the rationale for this specific sequence.
    """
    run_number: int
    sequence_type: str
    base_seed: str
    sequence: list[int]
    permutation_order: list[list[int]]
    valid_completed_runs: int = 0
    auto_run_number: int = 1
    run_index_override: bool = False
    source_run_id: Optional[str] = None
    source_run_number: Optional[int] = None
    generated_at: str = ""
    block_duration_s: float = ALIASING_DEFAULT_BLOCK_DURATION_S
    stabilization_s: float = ALIASING_REFRESH_STABILIZATION_S
    method: str = ALIASING_SEQUENCE_METHOD
    notes: list[str] = field(default_factory=list)

    @property
    def refresh_transition_count(self) -> int:
        """Count the number of times the adjacent refresh rate changes in the sequence."""
        return count_refresh_transitions(self.sequence)

    @property
    def epoch_boundary_count(self) -> int:
        """Count the number of inter-epoch boundaries in the sequence."""
        return count_epoch_boundaries(self.sequence)

    @property
    def same_rate_boundary_count(self) -> int:
        """Count boundaries where the refresh rate remains exactly the same."""
        return max(0, self.epoch_boundary_count - self.refresh_transition_count)

    @property
    def stimulus_duration_s(self) -> float:
        """Calculate the total duration of the active stimulus presentation in seconds."""
        return len(self.sequence) * float(self.block_duration_s)

    @property
    def stabilization_duration_s(self) -> float:
        """Calculate the total planned duration of the inter-epoch stabilization intervals in seconds."""
        return self.epoch_boundary_count * float(self.stabilization_s)

    @property
    def estimated_duration_s(self) -> float:
        """Calculate the estimated total duration of the sequence in seconds."""
        return self.stimulus_duration_s + self.stabilization_duration_s

    @property
    def estimated_duration_min(self) -> float:
        """Calculate the estimated total duration of the sequence in minutes."""
        return round(self.estimated_duration_s / 60.0, 1)

    def metadata(self, *, include_sequence: bool = False) -> dict:
        """
        Export the plan details to a serializable dictionary.

        Parameters
        ----------
        include_sequence : bool, optional
            Whether to include the raw sequence array in the payload. Defaults to False.

        Returns
        -------
        dict
            The serialized representation of the sequence plan.
        """
        payload = {
            "run_number": int(self.run_number),
            "type": self.sequence_type,
            "method": self.method,
            "base_seed": self.base_seed,
            "sequence_length": len(self.sequence),
            "epoch_count": len(self.sequence),
            "permutation_count": len(self.permutation_order),
            "base_conditions": list(ALIASING_REFRESH_RATES),
            "block_duration_s": float(self.block_duration_s),
            "stabilization_s": float(self.stabilization_s),
            "refresh_transition_count": self.refresh_transition_count,
            "refresh_rate_change_count": self.refresh_transition_count,
            "epoch_boundary_count": self.epoch_boundary_count,
            "inter_epoch_stabilization_count": self.epoch_boundary_count,
            "same_rate_boundary_count": self.same_rate_boundary_count,
            "stimulus_duration_s": round(self.stimulus_duration_s, 3),
            "stabilization_duration_s": round(self.stabilization_duration_s, 3),
            "estimated_duration_s": round(self.estimated_duration_s, 3),
            "estimated_duration_min": self.estimated_duration_min,
            "valid_completed_runs": int(self.valid_completed_runs),
            "auto_run_number": int(self.auto_run_number),
            "run_index_override": bool(self.run_index_override),
            "source_run_id": self.source_run_id,
            "source_run_number": self.source_run_number,
            "generated_at": self.generated_at,
            "notes": list(self.notes),
        }
        if include_sequence:
            payload["sequence"] = list(self.sequence)
            payload["permutation_order"] = [list(order) for order in self.permutation_order]
        return payload

    def start_config(self) -> dict:
        """
        Format the plan into the configuration structure required by the protocol runner.

        Returns
        -------
        dict
            The flattened configuration payload for the protocol launch gate.
        """
        metadata = self.metadata(include_sequence=True)
        return {
            "aliasing_sequence": metadata,
            "aliasing_sequence_method": self.method,
            "aliasing_sequence_type": self.sequence_type,
            "aliasing_sequence_run_number": self.run_number,
            "aliasing_sequence_seed": self.base_seed,
            "presentation_order_method": self.method,
            "presentation_order_rates": list(self.sequence),
            "refresh_stabilization_s": float(self.stabilization_s),
        }


@dataclass(frozen=True)
class AliasingRunRecord:
    """
    Represents a verified, completed protocol run on disk.

    Attributes
    ----------
    run_id : str
        The unique identifier directory name for the run.
    run_number : int
        The sequential index of the run.
    base_seed : str
        The original PRNG seed used for the run.
    sequence_type : str
        The sequence generation type (novel vs reversal).
    sequence : list[int]
        The actual executed sequence.
    permutation_order : list[list[int]]
        The executed permutation chunks.
    manifest_path : Path
        The absolute path to the parsed run manifest file.
    started_at : str
        The ISO 8601 timestamp when the protocol started.
    """
    run_id: str
    run_number: int
    base_seed: str
    sequence_type: str
    sequence: list[int]
    permutation_order: list[list[int]]
    manifest_path: Path
    started_at: str = ""


class AliasingSequenceTracker:
    """Owns H1 sequence generation, pending state, and valid-run history."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = Path(base_dir)
        self.run_root = self.base_dir / ALIASING_HYPOTHESIS
        self.pending_path = self.run_root / ALIASING_PENDING_STATE_FILE

    def preview_next(self, run_index: Optional[int] = None) -> AliasingSequencePlan:
        valid_runs = self.valid_completed_runs()
        auto_run_number = self._auto_run_number(valid_runs)
        run_number = _normalize_run_index(run_index, auto_run_number)
        plan = self._build_plan(
            run_number=run_number,
            valid_runs=valid_runs,
            auto_run_number=auto_run_number,
        )
        self._save_pending(plan)
        return plan

    def stimulus_payload(self, *, active_config: Optional[dict] = None, run_index: Optional[int] = None) -> dict:
        if active_config and run_index is None:
            plan = plan_from_config(active_config)
            if plan is not None:
                return plan.metadata(include_sequence=True)
        return self.preview_next(run_index=run_index).metadata(include_sequence=True)

    def run_index_state(self) -> dict:
        valid_runs = self.valid_completed_runs()
        completed = sorted(
            {record.run_number for record in valid_runs if record.run_number > 0}
        )
        pending = sorted(
            {
                int(run_number)
                for run_number in self._load_pending_store().keys()
                if _int_or_none(run_number) is not None
            }
        )
        return {
            "auto_run_number": self._auto_run_number(valid_runs),
            "completed_run_numbers": completed,
            "pending_run_numbers": pending,
        }

    def sequence_cycle(self, run_count: int = 24) -> dict:
        run_count = int(run_count or 24)
        if run_count < 1 or run_count > 48:
            raise ValueError("H1 sequence cycle preview supports 1 to 48 runs.")

        valid_runs = self.valid_completed_runs()
        auto_run_number = self._auto_run_number(valid_runs)
        records_by_run_number = self._records_by_run_number(valid_runs)
        pending_store = self._load_pending_store()
        generated_at = _now()
        planned: dict[int, AliasingSequencePlan] = {}
        runs: list[dict] = []
        
        # Unrestricted 24-run generation: Generate completely pristine seeds
        # ignoring any history to ensure perfectly unique permutations.
        from eeg.global_sequence_allocator import GlobalSequenceAllocator
        global_odd_seeds = GlobalSequenceAllocator.allocate_perfect_cycle_seeds()

        for run_number in range(1, run_count + 1):
            record = records_by_run_number.get(run_number)
            plan = None
            if record is not None:
                plan = self._plan_from_record(
                    record,
                    valid_runs=valid_runs,
                    auto_run_number=auto_run_number,
                    run_index_override=run_number != auto_run_number,
                )
            else:
                pending_plan = self._plan_from_pending_payload(
                    pending_store.get(str(run_number)),
                    run_number=run_number,
                    valid_runs=valid_runs,
                    auto_run_number=auto_run_number,
                )
                if pending_plan is not None and pending_plan.permutation_order:
                    # Reject pending plan if it duplicates a starting permutation
                    # Since we are using an unrestricted cycle, we expect the pending plan
                    # to EXACTLY match the newly generated pristine seed for this run!
                    expected_seed = global_odd_seeds.get(run_number if run_number % 2 != 0 else run_number - 1)
                    if pending_plan.base_seed != expected_seed:
                        pending_plan = None
                plan = pending_plan

            if plan is not None:
                state_source = "completed_run" if records_by_run_number.get(run_number) else "pending_sequence"
            else:
                if run_number % 2 == 0:
                    source_plan = planned.get(run_number - 1)
                    if source_plan is None:
                        source_plan = self._inspection_odd_plan(
                            run_number=run_number - 1,
                            valid_runs=valid_runs,
                            auto_run_number=auto_run_number,
                            generated_at=generated_at,
                        )
                    sequence = list(reversed(source_plan.sequence))
                    plan = AliasingSequencePlan(
                        run_number=run_number,
                        sequence_type=ALIASING_REVERSAL_TYPE,
                        base_seed=source_plan.base_seed,
                        sequence=sequence,
                        permutation_order=_chunk_permutations(sequence),
                        valid_completed_runs=len(valid_runs),
                        auto_run_number=auto_run_number,
                        run_index_override=run_number != auto_run_number,
                        source_run_id=source_plan.source_run_id,
                        source_run_number=source_plan.run_number,
                        generated_at=generated_at,
                        notes=[
                            "Read-only cycle preview; this does not assign or persist a future run.",
                            "Even session run reverses the preceding odd session sequence.",
                        ],
                    )
                    state_source = "method_preview"
                else:
                    assigned_seed = global_odd_seeds.get(run_number)
                    plan = self._inspection_odd_plan(
                        run_number=run_number,
                        valid_runs=valid_runs,
                        auto_run_number=auto_run_number,
                        generated_at=generated_at,
                        assigned_seed=assigned_seed,
                    )
                    state_source = "method_preview"

            planned[run_number] = plan
            item = plan.metadata(include_sequence=True)
            item["state_source"] = state_source
            item["inspection_only"] = state_source == "method_preview"
            runs.append(item)

        permutation_counts = Counter(
            tuple(order)
            for run in runs
            for order in run.get("permutation_order", [])
        )
        base_order = []
        seen_orders = set()
        
        for run in runs:
            orders = run.get("permutation_order")
            if orders and len(orders) > 0:
                order_tuple = tuple(orders[0])
                if order_tuple not in seen_orders:
                    base_order.append(order_tuple)
                    seen_orders.add(order_tuple)

        for order in itertools.permutations(ALIASING_REFRESH_RATES):
            if order not in seen_orders:
                base_order.append(order)

        distribution = [
            {
                "rates_hz": list(order),
                "count": int(permutation_counts.get(tuple(order), 0)),
            }
            for order in base_order
        ]
        return {
            "method": ALIASING_SEQUENCE_METHOD,
            "run_count": run_count,
            "runs": runs,
            "distribution": {
                "permutation_coverage": distribution,
                "unique_permutation_count": len([item for item in distribution if item["count"] > 0]),
                "expected_count_per_permutation": run_count,
            },
            "notes": [
                "Completed and pending runs use their stored sequence.",
                "Unassigned future runs are shown as deterministic method previews and are not persisted.",
            ],
        }

    def valid_completed_runs(self) -> list[AliasingRunRecord]:
        records: list[AliasingRunRecord] = []
        for manifest_path in sorted(self.run_root.glob("*/run_manifest.json")):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            record = self._record_from_manifest(manifest_path, manifest)
            if record is not None:
                records.append(record)
        records.sort(key=lambda item: (item.started_at, item.run_id))
        return records

    def _build_plan(
        self,
        *,
        run_number: int,
        valid_runs: list[AliasingRunRecord],
        auto_run_number: int,
    ) -> AliasingSequencePlan:
        generated_at = _now()
        run_index_override = run_number != auto_run_number
        records_by_run_number = self._records_by_run_number(valid_runs)
        existing = records_by_run_number.get(run_number)
        if existing is not None:
            return self._plan_from_record(
                existing,
                valid_runs=valid_runs,
                auto_run_number=auto_run_number,
                run_index_override=run_index_override,
            )

        if run_number % 2 == 0:
            source_record = records_by_run_number.get(run_number - 1)
            source_plan = None
            if source_record is not None:
                source_sequence = list(source_record.sequence)
                source_seed = source_record.base_seed
                source_run_id = source_record.run_id
                source_run_number = source_record.run_number
            else:
                source_plan = self._load_pending_plan(
                    run_number - 1,
                    valid_runs=valid_runs,
                    auto_run_number=auto_run_number,
                )
                if source_plan is None:
                    source_plan = self._build_plan(
                        run_number=run_number - 1,
                        valid_runs=valid_runs,
                        auto_run_number=auto_run_number,
                    )
                    self._save_pending(source_plan)
                source_sequence = list(source_plan.sequence)
                source_seed = source_plan.base_seed
                source_run_id = source_plan.source_run_id
                source_run_number = source_plan.run_number
            sequence = list(reversed(source_sequence))
            source_note = (
                "Sequence is the exact reverse of the preceding valid odd H1 run."
                if source_record is not None
                else "Sequence is the exact reverse of the preceding odd run plan for this indexed schedule."
            )
            return AliasingSequencePlan(
                run_number=run_number,
                sequence_type=ALIASING_REVERSAL_TYPE,
                base_seed=source_seed,
                sequence=sequence,
                permutation_order=_chunk_permutations(sequence),
                valid_completed_runs=len(valid_runs),
                auto_run_number=auto_run_number,
                run_index_override=run_index_override,
                source_run_id=source_run_id,
                source_run_number=source_run_number,
                generated_at=generated_at,
                notes=[
                    source_note,
                    "Session-level reversal neutralizes monotonic and exponential impedance drift across paired sessions.",
                ],
            )

        pending = self._load_pending_plan(run_number, valid_runs=valid_runs, auto_run_number=auto_run_number)
        if pending is not None:
            return pending

        seed = secrets.token_hex(4)
        permutation_order = paired_reversal_exhaustive_permutations(seed)
        sequence = flatten_permutations(permutation_order)
        return AliasingSequencePlan(
            run_number=run_number,
            sequence_type=ALIASING_NOVEL_TYPE,
            base_seed=seed,
            sequence=sequence,
            permutation_order=[list(order) for order in permutation_order],
            valid_completed_runs=len(valid_runs),
            auto_run_number=auto_run_number,
            run_index_override=run_index_override,
            generated_at=generated_at,
            notes=[
                "All 24 refresh-rate permutations are presented once as 12 paired rows.",
                "Each even row is the exact reverse of the preceding odd row.",
                "Odd rows are selected with a seeded max-distance rule so each new pair is as positionally different as possible from the previous pair.",
            ],
        )

    def _record_from_manifest(self, manifest_path: Path, manifest: dict) -> Optional[AliasingRunRecord]:
        if manifest.get("hypothesis_name") != ALIASING_HYPOTHESIS:
            return None
        if manifest.get("abort_reason"):
            return None
        if str(manifest.get("status") or "").lower() in {"aborted", "recording"}:
            return None
        dataset = manifest.get("dataset") or {}
        if dataset.get("active_for_analysis") is False or dataset.get("preregistration_valid") is False:
            return None

        aliasing = ((manifest.get("config") or {}).get("aliasing_sequence") or {})
        sequence = _validated_sequence(aliasing.get("sequence") or (manifest.get("config") or {}).get("presentation_order_rates"))
        if sequence is None:
            return None
        condition_events = manifest.get("condition_events") or []
        ended = sum(1 for event in condition_events if event.get("event") == "end")
        if ended < ALIASING_EPOCH_COUNT:
            return None

        run_id = str(manifest.get("run_id") or manifest_path.parent.name)
        run_number = _int_or_none(aliasing.get("run_number")) or 0
        base_seed = str(aliasing.get("base_seed") or (manifest.get("config") or {}).get("aliasing_sequence_seed") or "")
        if not run_number or not base_seed:
            return None
        return AliasingRunRecord(
            run_id=run_id,
            run_number=run_number,
            base_seed=base_seed,
            sequence_type=str(aliasing.get("type") or (manifest.get("config") or {}).get("aliasing_sequence_type") or ""),
            sequence=sequence,
            permutation_order=_chunk_permutations(sequence),
            manifest_path=manifest_path,
            started_at=str(manifest.get("started_at") or ""),
        )

    def _records_by_run_number(self, valid_runs: list[AliasingRunRecord]) -> dict[int, AliasingRunRecord]:
        records: dict[int, AliasingRunRecord] = {}
        for record in valid_runs:
            records[record.run_number] = record
        return records

    @staticmethod
    def _auto_run_number(valid_runs: list[AliasingRunRecord]) -> int:
        completed = {record.run_number for record in valid_runs if record.run_number > 0}
        run_number = 1
        while run_number in completed:
            run_number += 1
        return run_number

    def _plan_from_record(
        self,
        record: AliasingRunRecord,
        *,
        valid_runs: list[AliasingRunRecord],
        auto_run_number: int,
        run_index_override: bool,
    ) -> AliasingSequencePlan:
        sequence_type = record.sequence_type or (
            ALIASING_REVERSAL_TYPE if record.run_number % 2 == 0 else ALIASING_NOVEL_TYPE
        )
        return AliasingSequencePlan(
            run_number=record.run_number,
            sequence_type=sequence_type,
            base_seed=record.base_seed,
            sequence=list(record.sequence),
            permutation_order=[list(order) for order in record.permutation_order],
            valid_completed_runs=len(valid_runs),
            auto_run_number=auto_run_number,
            run_index_override=run_index_override,
            source_run_id=record.run_id,
            source_run_number=record.run_number,
            generated_at=record.started_at,
            notes=[
                "Loaded from completed H1 run history for this selected run index.",
                "Starting this index repeats the stored sequence instead of advancing the schedule.",
            ],
        )

    def _load_pending(self) -> Optional[dict]:
        try:
            payload = json.loads(self.pending_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def _load_pending_store(self) -> dict[str, dict]:
        payload = self._load_pending()
        if not payload:
            return {}
        plans = payload.get("plans")
        if isinstance(plans, dict):
            return {
                str(run_number): plan
                for run_number, plan in plans.items()
                if isinstance(plan, dict) and _pending_payload_is_current(plan)
            }
        run_number = _int_or_none(payload.get("run_number"))
        if run_number is not None and _pending_payload_is_current(payload):
            return {str(run_number): payload}
        return {}

    def _load_pending_plan(
        self,
        run_number: int,
        *,
        valid_runs: list[AliasingRunRecord],
        auto_run_number: int,
    ) -> Optional[AliasingSequencePlan]:
        payload = self._load_pending_store().get(str(run_number))
        return self._plan_from_pending_payload(
            payload,
            run_number=run_number,
            valid_runs=valid_runs,
            auto_run_number=auto_run_number,
        )

    def _plan_from_pending_payload(
        self,
        payload: Optional[dict],
        *,
        run_number: int,
        valid_runs: list[AliasingRunRecord],
        auto_run_number: int,
    ) -> Optional[AliasingSequencePlan]:
        if not payload:
            return None
        try:
            plan = plan_from_payload(payload)
        except ValueError:
            return None
        if plan.method != ALIASING_SEQUENCE_METHOD or not is_paired_reversal_sequence(plan.sequence):
            return None
        return replace(
            plan,
            valid_completed_runs=len(valid_runs),
            auto_run_number=auto_run_number,
            run_index_override=run_number != auto_run_number,
        )


    def _inspection_odd_plan(
        self,
        *,
        run_number: int,
        valid_runs: list[AliasingRunRecord],
        auto_run_number: int,
        generated_at: str,
        assigned_seed: str = None,
    ) -> AliasingSequencePlan:
        seed = assigned_seed if assigned_seed else f"cycle_preview_run_{run_number:02d}"
        permutation_order = paired_reversal_exhaustive_permutations(seed)
        sequence = flatten_permutations(permutation_order)
        return AliasingSequencePlan(
            run_number=run_number,
            sequence_type=ALIASING_NOVEL_TYPE,
            base_seed=seed,
            sequence=sequence,
            permutation_order=[list(order) for order in permutation_order],
            valid_completed_runs=len(valid_runs),
            auto_run_number=auto_run_number,
            run_index_override=run_number != auto_run_number,
            generated_at=generated_at,
            notes=[
                "Read-only cycle preview; this does not assign or persist a future run.",
                "Odd session run uses deterministic preview seed for method inspection.",
            ],
        )

    def _save_pending(self, plan: AliasingSequencePlan) -> None:
        self.run_root.mkdir(parents=True, exist_ok=True)
        plans = self._load_pending_store()
        plans[str(plan.run_number)] = plan.metadata(include_sequence=True)
        sorted_plans = {
            run_number: plans[run_number]
            for run_number in sorted(plans, key=lambda item: (_int_or_none(item) or 0, item))
        }
        self.pending_path.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "updated_at": _now(),
                    "plans": sorted_plans,
                },
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )


def aliasing_base_permutation_table() -> list[dict]:
    """
    Generate the base permutation table for UI display.

    Returns
    -------
    list[dict]
        A list of dictionaries containing 'run', 'label', and 'rates_hz' for each permutation.
    """
    rows = paired_reversal_exhaustive_permutations("method-template")
    return [
        {
            "run": index,
            "label": f"Pair {((index - 1) // 2) + 1} {'odd' if index % 2 else 'reverse'}",
            "rates_hz": list(order),
        }
        for index, order in enumerate(rows, start=1)
    ]


def paired_reversal_exhaustive_permutations(seed: str) -> list[list[int]]:
    """
    Generate an exhaustive, counterbalanced sequence of permutations.

    This algorithm ensures all 24 possible permutations of the 4 refresh rates are
    presented, structured as 12 pairs where the second (even) permutation is the
    exact reverse of the first (odd) one. Odd permutations are selected to maximize
    the Hamming distance from the previous pair.

    Parameters
    ----------
    seed : str
        The PRNG seed to ensure reproducible generation.

    Returns
    -------
    list[list[int]]
        A list of 24 permutations (each a list of 4 integers).
    """
    reverse_pairs = _reverse_pair_keys()
    rng = random.Random(str(seed))
    
    # Assign a random rank to each permutation to break ties later.
    ranks = {
        order: rng.random()
        for pair_key in reverse_pairs
        for order in _pair_orientations(pair_key)
    }
    
    remaining = set(reverse_pairs)
    rows: list[list[int]] = []
    previous_pair: Optional[tuple[tuple[int, ...], tuple[int, ...]]] = None

    # Iteratively select the next optimal pair until all are used.
    while remaining:
        candidates = [
            orientation
            for pair_key in sorted(remaining)
            for orientation in _pair_orientations(pair_key)
        ]
        
        if previous_pair is None:
            # First pair: pick the one with the highest random rank.
            selected = max(candidates, key=lambda order: (ranks[order], order))
        else:
            previous_odd, previous_even = previous_pair
            # Try to avoid repeating the last rate of the previous block as the first rate here.
            non_repeating = [order for order in candidates if previous_even[-1] != order[0]]
            candidate_pool = non_repeating or candidates
            
            # Select the candidate that maximizes the Hamming distance from the previous pair.
            selected = max(
                candidate_pool,
                key=lambda order: _max_distance_pair_score(order, previous_odd, previous_even, ranks),
            )

        reverse_selected = tuple(reversed(selected))
        rows.append(list(selected))
        rows.append(list(reverse_selected))
        
        remaining.remove(_reverse_pair_key(selected))
        previous_pair = (selected, reverse_selected)

    return rows


def flatten_permutations(permutation_order: list[list[int]] | tuple[tuple[int, ...], ...]) -> list[int]:
    """
    Flatten a structured list of permutations into a continuous sequence.

    Parameters
    ----------
    permutation_order : list[list[int]]
        The structured list of 4-item blocks.

    Returns
    -------
    list[int]
        A flat list containing all the individual refresh rates.
    """
    return [int(rate) for order in permutation_order for rate in order]


def count_refresh_transitions(sequence: list[int] | tuple[int, ...]) -> int:
    """
    Count how many times the refresh rate changes between adjacent epochs.

    Parameters
    ----------
    sequence : list[int]
        The sequence of refresh rates.

    Returns
    -------
    int
        The number of transitions where the rate changes.
    """
    return sum(1 for left, right in zip(sequence, sequence[1:]) if int(left) != int(right))


def count_epoch_boundaries(sequence: list[int] | tuple[int, ...]) -> int:
    """
    Count the total number of boundaries between epochs in a sequence.

    Parameters
    ----------
    sequence : list[int]
        The sequence of refresh rates.

    Returns
    -------
    int
        The number of boundaries (always length - 1, or 0 if length < 2).
    """
    return max(0, len(sequence) - 1)


def is_paired_reversal_sequence(sequence: list[int] | tuple[int, ...]) -> bool:
    """
    Check if a flat sequence follows the strict paired-reversal rules.

    Parameters
    ----------
    sequence : list[int]
        The full flat sequence.

    Returns
    -------
    bool
        True if the sequence length matches the expected count and follows the order.
    """
    if len(sequence) != ALIASING_EPOCH_COUNT:
        return False
    return is_paired_reversal_order(_chunk_permutations([int(rate) for rate in sequence]))


def is_paired_reversal_order(permutation_order: list[list[int]] | tuple[tuple[int, ...], ...]) -> bool:
    if len(permutation_order) != ALIASING_PERMUTATION_COUNT:
        return False
    try:
        rows = [tuple(int(rate) for rate in order) for order in permutation_order]
    except (TypeError, ValueError):
        return False
    if any(len(row) != len(ALIASING_REFRESH_RATES) for row in rows):
        return False
    expected = set(itertools.permutations(ALIASING_REFRESH_RATES))
    seen: set[tuple[int, ...]] = set()
    for index in range(0, len(rows), 2):
        odd_row = rows[index]
        even_row = rows[index + 1]
        if even_row != tuple(reversed(odd_row)):
            return False
        seen.add(odd_row)
        seen.add(even_row)
    return seen == expected


def plan_from_config(config: dict) -> Optional[AliasingSequencePlan]:
    aliasing = (config or {}).get("aliasing_sequence") or {}
    if not aliasing:
        return None
    return plan_from_payload(aliasing)


def plan_from_payload(payload: dict) -> AliasingSequencePlan:
    sequence = _validated_sequence(payload.get("sequence"))
    if sequence is None:
        raise ValueError("Invalid H1 aliasing sequence payload.")
    permutation_order = payload.get("permutation_order")
    if not isinstance(permutation_order, list) or len(permutation_order) != ALIASING_PERMUTATION_COUNT:
        permutation_order = _chunk_permutations(sequence)
    return AliasingSequencePlan(
        run_number=int(payload.get("run_number") or 1),
        sequence_type=str(payload.get("type") or ALIASING_NOVEL_TYPE),
        base_seed=str(payload.get("base_seed") or ""),
        sequence=sequence,
        permutation_order=[[int(rate) for rate in order] for order in permutation_order],
        valid_completed_runs=int(payload.get("valid_completed_runs") or 0),
        auto_run_number=int(payload.get("auto_run_number") or payload.get("run_number") or 1),
        run_index_override=bool(payload.get("run_index_override") or False),
        source_run_id=payload.get("source_run_id"),
        source_run_number=_int_or_none(payload.get("source_run_number")),
        generated_at=str(payload.get("generated_at") or ""),
        block_duration_s=float(payload.get("block_duration_s") or ALIASING_DEFAULT_BLOCK_DURATION_S),
        stabilization_s=float(payload.get("stabilization_s") or ALIASING_REFRESH_STABILIZATION_S),
        method=str(payload.get("method") or ALIASING_SEQUENCE_METHOD),
        notes=[str(note) for note in payload.get("notes") or []],
    )


def _chunk_permutations(sequence: list[int]) -> list[list[int]]:
    return [list(sequence[index:index + 4]) for index in range(0, len(sequence), 4)]


def _reverse_pair_keys() -> tuple[tuple[int, ...], ...]:
    return tuple(
        sorted(
            {
                _reverse_pair_key(tuple(order))
                for order in itertools.permutations(ALIASING_REFRESH_RATES)
            }
        )
    )


def _reverse_pair_key(order: tuple[int, ...]) -> tuple[int, ...]:
    reverse_order = tuple(reversed(order))
    return min(tuple(order), reverse_order)


def _pair_orientations(pair_key: tuple[int, ...]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    return (tuple(pair_key), tuple(reversed(pair_key)))


def _max_distance_pair_score(
    candidate: tuple[int, ...],
    previous_odd: tuple[int, ...],
    previous_even: tuple[int, ...],
    ranks: dict[tuple[int, ...], float],
) -> tuple[int, int, float, tuple[int, ...]]:
    odd_distance = _hamming_distance(candidate, previous_odd)
    even_distance = _hamming_distance(candidate, previous_even)
    return (
        min(odd_distance, even_distance),
        odd_distance + even_distance,
        ranks[candidate],
        candidate,
    )


def _hamming_distance(left: tuple[int, ...], right: tuple[int, ...]) -> int:
    return sum(1 for left_rate, right_rate in zip(left, right) if left_rate != right_rate)


def _validated_sequence(value) -> Optional[list[int]]:
    if not isinstance(value, list) or len(value) != ALIASING_EPOCH_COUNT:
        return None
    try:
        sequence = [int(rate) for rate in value]
    except (TypeError, ValueError):
        return None
    allowed = set(ALIASING_REFRESH_RATES)
    if any(rate not in allowed for rate in sequence):
        return None
    return sequence


def _pending_payload_is_current(payload: dict) -> bool:
    sequence = _validated_sequence(payload.get("sequence"))
    if sequence is None:
        return False
    method = str(payload.get("method") or ALIASING_SEQUENCE_METHOD)
    return method == ALIASING_SEQUENCE_METHOD and is_paired_reversal_sequence(sequence)


def _int_or_none(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_run_index(run_index: Optional[int], auto_run_number: int) -> int:
    if run_index is None:
        return int(auto_run_number)
    try:
        normalized = int(run_index)
    except (TypeError, ValueError) as exc:
        raise ValueError("H1 run index must be a positive integer.") from exc
    if normalized < 1:
        raise ValueError("H1 run index must be a positive integer.")
    return normalized


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
