"""Runtime-neutral generation and validation of the frozen Experiment 1 allocation.

Formal execution is intentionally not wired to this module in the Foundation
Gate.  A loaded artifact's stored sequences are authoritative; its seeds and
generator metadata are provenance and audit inputs only.
"""

from __future__ import annotations

import argparse
import itertools
import json
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from eeg.aliasing_sequence import flatten_permutations, paired_reversal_exhaustive_permutations
from eeg.contracts.canonical_json import canonical_json_bytes, canonical_json_sha256, sha256_bytes
from eeg.contracts.scientific_design import EXPERIMENT1_DESIGN
from eeg.contracts.stage_errors import StageError, StructuredStageFailure


ALLOCATION_SCHEMA_VERSION = "experiment_sequence_allocation.v1"
ALLOCATOR_VERSION = "finite_candidate_global_run_start_allocator.v1"
WITHIN_RUN_ALGORITHM_VERSION = "paired_reversal_hamming_walk.python_random.v1"
ALLOCATION_ID = "experiment1.sequence_allocation.v1"
OPERATOR_METHOD_NAME = "Randomized Exhaustive Counterbalanced Palindrome"
TECHNICAL_METHOD_NAME = (
    "Paired-Reversal Exhaustive Counterbalancing with Session-Level Reversal "
    "and Globally Allocated Run Starts"
)
DEFAULT_CANDIDATE_POOL_DEFINITION = {
    "schema_version": "sequence_candidate_pool.v1",
    "kind": "formatted_integer_range",
    "prefix": "alloc_",
    "start_inclusive": 0,
    "stop_exclusive": 1000,
    "ordering": "ascending_integer",
}


class AllocationValidationError(ValueError):
    pass


def candidate_seeds(definition: dict[str, Any] | None = None) -> tuple[str, ...]:
    definition = deepcopy(definition or DEFAULT_CANDIDATE_POOL_DEFINITION)
    if definition.get("schema_version") != "sequence_candidate_pool.v1":
        raise AllocationValidationError("unsupported candidate pool schema")
    if definition.get("kind") != "formatted_integer_range" or definition.get("ordering") != "ascending_integer":
        raise AllocationValidationError("candidate pool must be an ascending formatted integer range")
    start = int(definition["start_inclusive"])
    stop = int(definition["stop_exclusive"])
    if start < 0 or stop <= start:
        raise AllocationValidationError("candidate pool bounds are invalid")
    prefix = str(definition["prefix"])
    return tuple(f"{prefix}{index}" for index in range(start, stop))


def candidate_pool_digest(definition: dict[str, Any] | None = None) -> str:
    definition = deepcopy(definition or DEFAULT_CANDIDATE_POOL_DEFINITION)
    payload = {"definition": definition, "ordered_seeds": list(candidate_seeds(definition))}
    return canonical_json_sha256(payload)


def _allocation_failure(pool_size: int) -> StructuredStageFailure:
    return StructuredStageFailure(StageError(
        stage="sequence_allocation",
        code="allocation_unsatisfied",
        status="failed",
        message="No complete 24-Run allocation was found in the configured candidate pool.",
        diagnostics_ref="allocation_diagnostics.json",
        partial_allocation_persisted=False,
        details={"candidate_count": pool_size, "required_odd_run_seeds": 12},
    ))


def select_odd_run_seeds(
    definition: dict[str, Any] | None = None,
    generator: Callable[[str], list[list[int]]] = paired_reversal_exhaustive_permutations,
) -> tuple[str, ...]:
    """Deterministically search a finite, versioned pool; fail atomically."""
    seeds = candidate_seeds(definition)
    pool: list[tuple[str, tuple[int, ...], tuple[int, ...]]] = []
    for seed in seeds:
        rows = generator(seed)
        odd_flat = flatten_permutations(rows)
        even_flat = list(reversed(odd_flat))
        pool.append((seed, tuple(odd_flat[:4]), tuple(even_flat[:4])))

    required = EXPERIMENT1_DESIGN.reversal_pair_count

    def solve(index: int, used: frozenset[tuple[int, ...]], path: tuple[str, ...]) -> tuple[str, ...] | None:
        if index == required:
            return path
        for seed, odd_start, even_start in pool:
            if odd_start == even_start or odd_start in used or even_start in used:
                continue
            solution = solve(index + 1, used | {odd_start, even_start}, path + (seed,))
            if solution is not None:
                return solution
        return None

    selected = solve(0, frozenset(), ())
    if selected is None or len(selected) != required:
        raise _allocation_failure(len(pool))
    return selected


def _sequence_digest(value: list[Any]) -> str:
    return canonical_json_sha256(value)


def _pair_record(pair_number: int, seed: str, rows: list[list[int]]) -> dict[str, Any]:
    odd_run_number = pair_number * 2 - 1
    odd_order = [[int(rate) for rate in row] for row in rows]
    odd_flat = flatten_permutations(odd_order)
    even_flat = list(reversed(odd_flat))
    even_order = [even_flat[index:index + 4] for index in range(0, len(even_flat), 4)]
    return {
        "reversal_pair_id": f"experiment1.v1-pair-{pair_number:02d}",
        "odd_run_number": odd_run_number,
        "even_run_number": odd_run_number + 1,
        "odd_run_slot_id": f"experiment1.v1-run-{odd_run_number:02d}",
        "even_run_slot_id": f"experiment1.v1-run-{odd_run_number + 1:02d}",
        "assigned_seed": seed,
        "seed_provenance": {
            "role": "generator_audit_only",
            "execution_authority": False,
            "candidate_pool_member": True,
        },
        "odd_permutation_order": odd_order,
        "odd_flat_sequence": odd_flat,
        "even_permutation_order": even_order,
        "even_flat_sequence": even_flat,
        "odd_starting_permutation": odd_flat[:4],
        "even_starting_permutation": even_flat[:4],
        "odd_permutation_order_digest": _sequence_digest(odd_order),
        "even_permutation_order_digest": _sequence_digest(even_order),
        "odd_flat_sequence_digest": _sequence_digest(odd_flat),
        "even_flat_sequence_digest": _sequence_digest(even_flat),
        "within_run_validation": {"odd": "valid", "even": "valid"},
        "session_reversal_valid": True,
    }


def allocation_digest_payload(allocation: dict[str, Any]) -> dict[str, Any]:
    payload = deepcopy(allocation)
    payload.pop("allocation_digest", None)
    return payload


def compute_allocation_digest(allocation: dict[str, Any]) -> str:
    return canonical_json_sha256(allocation_digest_payload(allocation))


def generate_candidate_allocation(
    *,
    experiment_id: str = EXPERIMENT1_DESIGN.experiment_id,
    candidate_pool_definition: dict[str, Any] | None = None,
    generated_at: str | None = None,
    generator: Callable[[str], list[list[int]]] = paired_reversal_exhaustive_permutations,
) -> dict[str, Any]:
    definition = deepcopy(candidate_pool_definition or DEFAULT_CANDIDATE_POOL_DEFINITION)
    seeds = select_odd_run_seeds(definition, generator)
    if len(seeds) != EXPERIMENT1_DESIGN.reversal_pair_count:
        raise _allocation_failure(len(candidate_seeds(definition)))
    records = [_pair_record(index, seed, generator(seed)) for index, seed in enumerate(seeds, 1)]
    starts = [start for record in records for start in (
        record["odd_starting_permutation"], record["even_starting_permutation"]
    )]
    allocation = {
        "schema_version": ALLOCATION_SCHEMA_VERSION,
        "allocation_id": ALLOCATION_ID,
        "experiment_id": experiment_id,
        "allocation_status": "awaiting_investigator_approval",
        "allocation_method": "deterministic_finite_candidate_search",
        "operator_facing_method_name": OPERATOR_METHOD_NAME,
        "technical_method_name": TECHNICAL_METHOD_NAME,
        "allocator_version": ALLOCATOR_VERSION,
        "within_run_algorithm_version": WITHIN_RUN_ALGORITHM_VERSION,
        "candidate_pool_definition": definition,
        "candidate_pool_digest": candidate_pool_digest(definition),
        "condition_set": list(EXPERIMENT1_DESIGN.condition_set_hz),
        "formal_run_count": EXPERIMENT1_DESIGN.formal_run_count,
        "reversal_pair_count": EXPERIMENT1_DESIGN.reversal_pair_count,
        "epochs_per_run": EXPERIMENT1_DESIGN.epochs_per_run,
        "permutations_per_run": EXPERIMENT1_DESIGN.permutations_per_run,
        "runs": records,
        "run_start_permutations": starts,
        "validation": {
            "status": "validated",
            "validator_version": "experiment_sequence_allocation_validator.v1",
            "complete_allocation": True,
            "stored_sequences_are_execution_authority": True,
        },
        "source_identity": {
            "baseline_commit": "1afcb2db43ea1287e71da840365354e66875c282",
            "generator_module": "eeg/sequence_allocation.py",
            "design_schema_version": EXPERIMENT1_DESIGN.schema_version,
        },
        "generated_at": generated_at or datetime.now(timezone.utc).isoformat(),
        "approved_at": None,
        "approved_by": None,
    }
    allocation["allocation_digest"] = compute_allocation_digest(allocation)
    validate_complete_allocation(allocation)
    return allocation


def _validate_run_order(order: Any, flat: Any, conditions: tuple[int, ...], label: str) -> None:
    if not isinstance(order, list) or len(order) != 24:
        raise AllocationValidationError(f"{label} must contain exactly 24 permutation rows")
    normalized = [tuple(int(rate) for rate in row) for row in order]
    expected = set(itertools.permutations(conditions))
    if set(normalized) != expected or len(set(normalized)) != 24:
        raise AllocationValidationError(f"{label} must contain every permutation exactly once")
    for index in range(0, EXPERIMENT1_DESIGN.permutations_per_run, 2):
        if normalized[index + 1] != tuple(reversed(normalized[index])):
            raise AllocationValidationError(f"{label} row pairs must be exact reversals")
    expected_flat = [rate for row in normalized for rate in row]
    if list(flat) != expected_flat or len(flat) != EXPERIMENT1_DESIGN.epochs_per_run:
        raise AllocationValidationError(f"{label} flat sequence does not match its stored rows")
    counts = Counter(int(rate) for rate in flat)
    if counts != Counter({rate: EXPERIMENT1_DESIGN.epochs_per_condition_per_run for rate in conditions}):
        raise AllocationValidationError(f"{label} must contain each condition 24 times")


def validate_complete_allocation(allocation: dict[str, Any]) -> None:
    design = EXPERIMENT1_DESIGN
    if allocation.get("schema_version") != ALLOCATION_SCHEMA_VERSION:
        raise AllocationValidationError("unsupported allocation schema")
    if allocation.get("allocation_id") != ALLOCATION_ID or allocation.get("experiment_id") != design.experiment_id:
        raise AllocationValidationError("allocation and experiment identities disagree")
    expected_scalars = {
        "formal_run_count": design.formal_run_count, "reversal_pair_count": design.reversal_pair_count,
        "epochs_per_run": design.epochs_per_run, "permutations_per_run": design.permutations_per_run,
    }
    for key, expected in expected_scalars.items():
        if allocation.get(key) != expected:
            raise AllocationValidationError(f"{key} must be {expected}")
    if tuple(allocation.get("condition_set", ())) != design.condition_set_hz:
        raise AllocationValidationError("condition set disagrees with the scientific design")
    if allocation.get("candidate_pool_digest") != candidate_pool_digest(allocation.get("candidate_pool_definition")):
        raise AllocationValidationError("candidate pool digest mismatch")
    records = allocation.get("runs")
    if not isinstance(records, list) or len(records) != design.reversal_pair_count:
        raise AllocationValidationError("allocation must contain exactly 12 reversal pairs")
    seen_numbers: set[int] = set()
    starts: list[tuple[int, ...]] = []
    for pair_index, record in enumerate(records, 1):
        odd_number = pair_index * 2 - 1
        even_number = odd_number + 1
        if record.get("odd_run_number") != odd_number or record.get("even_run_number") != even_number:
            raise AllocationValidationError(
                f"Run numbers must be exactly 1 through {design.formal_run_count} in pair order"
            )
        expected_pair_id = f"{design.experiment_id}-pair-{pair_index:02d}"
        if record.get("reversal_pair_id") != expected_pair_id:
            raise AllocationValidationError("reversal pair identity mismatch")
        seen_numbers.update((odd_number, even_number))
        _validate_run_order(record.get("odd_permutation_order"), record.get("odd_flat_sequence"), design.condition_set_hz, "odd Run")
        _validate_run_order(record.get("even_permutation_order"), record.get("even_flat_sequence"), design.condition_set_hz, "even Run")
        if record["even_flat_sequence"] != list(reversed(record["odd_flat_sequence"])):
            raise AllocationValidationError("even Run must be the complete reverse of its odd partner")
        if record["odd_starting_permutation"] != record["odd_flat_sequence"][:4]:
            raise AllocationValidationError("odd starting permutation mismatch")
        if record["even_starting_permutation"] != record["even_flat_sequence"][:4]:
            raise AllocationValidationError("even starting permutation mismatch")
        digest_fields = {
            "odd_permutation_order_digest": "odd_permutation_order",
            "even_permutation_order_digest": "even_permutation_order",
            "odd_flat_sequence_digest": "odd_flat_sequence",
            "even_flat_sequence_digest": "even_flat_sequence",
        }
        for digest_field, value_field in digest_fields.items():
            if record.get(digest_field) != _sequence_digest(record[value_field]):
                raise AllocationValidationError(f"{digest_field} mismatch")
        if record.get("seed_provenance", {}).get("execution_authority") is not False:
            raise AllocationValidationError("seed must be provenance rather than execution authority")
        if record.get("within_run_validation") != {"odd": "valid", "even": "valid"} or record.get("session_reversal_valid") is not True:
            raise AllocationValidationError("stored validation status mismatch")
        starts.extend((tuple(record["odd_starting_permutation"]), tuple(record["even_starting_permutation"])))
    if seen_numbers != set(range(1, 25)):
        raise AllocationValidationError("allocation has missing or duplicate Run assignments")
    expected_starts = set(itertools.permutations(design.condition_set_hz))
    if len(starts) != 24 or set(starts) != expected_starts:
        raise AllocationValidationError("Run starts must cover all 24 permutations exactly once")
    if [list(start) for start in starts] != allocation.get("run_start_permutations"):
        raise AllocationValidationError("run_start_permutations does not match stored Runs")
    if allocation.get("allocation_digest") != compute_allocation_digest(allocation):
        raise AllocationValidationError("allocation digest mismatch")


def serialize_canonical_allocation(allocation: dict[str, Any]) -> bytes:
    validate_complete_allocation(allocation)
    return canonical_json_bytes(allocation)


def load_allocation(path: str | Path) -> dict[str, Any]:
    payload = Path(path).read_bytes()
    if payload.startswith(b"\xef\xbb\xbf"):
        raise AllocationValidationError("canonical allocation must be UTF-8 without a BOM")

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise AllocationValidationError(f"duplicate JSON member {key!r}")
            result[key] = value
        return result

    try:
        allocation = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=lambda value: (_ for _ in ()).throw(AllocationValidationError(f"nonfinite number {value}")),
        )
    except UnicodeDecodeError as exc:
        raise AllocationValidationError("allocation is not valid UTF-8") from exc
    validate_complete_allocation(allocation)
    if payload != canonical_json_bytes(allocation):
        raise AllocationValidationError("allocation file is not canonical JSON")
    return allocation


def verify_allocation_digest(allocation: dict[str, Any]) -> bool:
    try:
        validate_complete_allocation(allocation)
    except (AllocationValidationError, KeyError, TypeError, ValueError):
        return False
    return True


def lookup_run_entry(allocation: dict[str, Any], run_number: int) -> dict[str, Any]:
    validate_complete_allocation(allocation)
    if not 1 <= run_number <= 24:
        raise KeyError(f"Run slot {run_number} is outside 1..24")
    record = allocation["runs"][(run_number - 1) // 2]
    odd = run_number % 2 == 1
    prefix = "odd" if odd else "even"
    return {
        "allocation_id": allocation["allocation_id"],
        "allocation_digest": allocation["allocation_digest"],
        "experiment_id": allocation["experiment_id"],
        "reversal_pair_id": record["reversal_pair_id"],
        "run_number": run_number,
        "run_slot_id": record[f"{prefix}_run_slot_id"],
        "reversal_role": "odd_primary" if odd else "even_session_reversal",
        "reversal_source_run_slot_id": None if odd else record["odd_run_slot_id"],
        "permutation_order": deepcopy(record[f"{prefix}_permutation_order"]),
        "flat_sequence": list(record[f"{prefix}_flat_sequence"]),
        "starting_permutation": list(record[f"{prefix}_starting_permutation"]),
        "sequence_digest": record[f"{prefix}_flat_sequence_digest"],
        "stored_sequence_authority": True,
        "assigned_seed": record["assigned_seed"],
        "seed_execution_authority": False,
    }


def write_generated_artifact(path: str | Path, *, generated_at: str | None = None) -> None:
    """Development/audit CLI only; never called by formal execution."""
    allocation = generate_candidate_allocation(generated_at=generated_at)
    payload = serialize_canonical_allocation(allocation)
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(payload)
    digest_record = {
        "schema_version": "canonical_artifact_digests.v1",
        "artifact": destination.name,
        "byte_sha256": sha256_bytes(payload),
        "canonical_json_sha256": canonical_json_sha256(allocation),
    }
    destination.with_suffix(destination.suffix + ".digests.json").write_bytes(canonical_json_bytes(digest_record))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--generated-at")
    args = parser.parse_args()
    write_generated_artifact(args.output, generated_at=args.generated_at)


if __name__ == "__main__":
    main()
