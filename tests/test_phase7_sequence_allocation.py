from __future__ import annotations

import itertools
import json
from copy import deepcopy
from pathlib import Path

import pytest

import eeg.sequence_allocation as sequence_allocation
from eeg.contracts.canonical_json import canonical_json_bytes, file_sha256
from eeg.contracts.stage_errors import StructuredStageFailure
from eeg.sequence_allocation import (
    AllocationValidationError,
    candidate_pool_digest,
    candidate_seeds,
    generate_candidate_allocation,
    load_allocation,
    lookup_run_entry,
    select_odd_run_seeds,
    serialize_canonical_allocation,
    validate_complete_allocation,
    verify_allocation_digest,
)


ROOT = Path(__file__).parents[1]
ALLOCATION_PATH = ROOT / "experiment_manifests" / "experiment1.v1" / "experiment_sequence_allocation.v1.json"


@pytest.fixture(scope="module")
def frozen_allocation() -> dict:
    return load_allocation(ALLOCATION_PATH)


def test_candidate_pool_is_finite_versioned_deterministic_and_identified():
    seeds = candidate_seeds()
    assert len(seeds) == 1000
    assert seeds[0] == "alloc_0" and seeds[-1] == "alloc_999"
    assert candidate_pool_digest() == candidate_pool_digest()
    assert candidate_pool_digest().startswith("sha256:")


def test_finite_search_selects_exactly_twelve_odd_run_seeds():
    assert select_odd_run_seeds() == (
        "alloc_0", "alloc_1", "alloc_2", "alloc_4", "alloc_5", "alloc_6",
        "alloc_21", "alloc_25", "alloc_27", "alloc_74", "alloc_95", "alloc_421",
    )


def test_unsatisfied_candidate_pool_raises_structured_atomic_failure(tmp_path: Path):
    definition = {
        "schema_version": "sequence_candidate_pool.v1", "kind": "formatted_integer_range",
        "prefix": "only_", "start_inclusive": 0, "stop_exclusive": 1, "ordering": "ascending_integer",
    }
    output = tmp_path / "partial-allocation.json"
    with pytest.raises(StructuredStageFailure) as caught:
        select_odd_run_seeds(definition)
    error = caught.value.error.to_dict()
    assert error["code"] == "allocation_unsatisfied"
    assert error["partial_allocation_persisted"] is False
    assert not output.exists()


def test_frozen_allocation_has_all_24_complete_stored_runs(frozen_allocation: dict):
    validate_complete_allocation(frozen_allocation)
    entries = [lookup_run_entry(frozen_allocation, number) for number in range(1, 25)]
    assert len(entries) == 24
    assert {entry["run_number"] for entry in entries} == set(range(1, 25))
    assert all(len(entry["flat_sequence"]) == 96 for entry in entries)
    assert all(len(entry["permutation_order"]) == 24 for entry in entries)


def test_every_stored_run_contains_all_permutations_and_balanced_conditions(frozen_allocation: dict):
    expected = set(itertools.permutations((72, 80, 90, 120)))
    for run_number in range(1, 25):
        entry = lookup_run_entry(frozen_allocation, run_number)
        assert set(map(tuple, entry["permutation_order"])) == expected
        assert {rate: entry["flat_sequence"].count(rate) for rate in (72, 80, 90, 120)} == {72: 24, 80: 24, 90: 24, 120: 24}
        for index in range(0, 24, 2):
            assert entry["permutation_order"][index + 1] == list(reversed(entry["permutation_order"][index]))


def test_even_runs_are_complete_reversals_of_odd_runs(frozen_allocation: dict):
    for odd_number in range(1, 24, 2):
        odd = lookup_run_entry(frozen_allocation, odd_number)
        even = lookup_run_entry(frozen_allocation, odd_number + 1)
        assert even["flat_sequence"] == list(reversed(odd["flat_sequence"]))
        assert even["starting_permutation"] == even["flat_sequence"][:4]
        assert even["reversal_source_run_slot_id"] == odd["run_slot_id"]


def test_run_starts_cover_all_24_permutations_exactly_once(frozen_allocation: dict):
    starts = [tuple(lookup_run_entry(frozen_allocation, number)["starting_permutation"]) for number in range(1, 25)]
    assert len(set(starts)) == 24
    assert set(starts) == set(itertools.permutations((72, 80, 90, 120)))


def test_seed_is_provenance_and_stored_sequence_is_authority(frozen_allocation: dict):
    entry = lookup_run_entry(frozen_allocation, 1)
    assert entry["stored_sequence_authority"] is True
    assert entry["seed_execution_authority"] is False
    assert frozen_allocation["validation"]["stored_sequences_are_execution_authority"] is True


def test_loaded_sequence_remains_usable_if_generator_changes(monkeypatch: pytest.MonkeyPatch, frozen_allocation: dict):
    expected = lookup_run_entry(frozen_allocation, 1)["flat_sequence"]
    monkeypatch.setattr(sequence_allocation, "paired_reversal_exhaustive_permutations", lambda seed: (_ for _ in ()).throw(RuntimeError("changed")))
    assert lookup_run_entry(frozen_allocation, 1)["flat_sequence"] == expected


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: value["runs"].pop(),
        lambda value: value["runs"][0]["odd_flat_sequence"].pop(),
        lambda value: value["runs"][0].update(even_flat_sequence=value["runs"][0]["odd_flat_sequence"]),
        lambda value: value["runs"][0].update(odd_flat_sequence_digest="sha256:" + "0" * 64),
        lambda value: value.update(experiment_id="other-experiment"),
    ],
)
def test_incomplete_conflicting_or_digest_invalid_allocations_are_rejected(frozen_allocation: dict, mutation):
    changed = deepcopy(frozen_allocation)
    mutation(changed)
    with pytest.raises((AllocationValidationError, KeyError)):
        validate_complete_allocation(changed)
    assert verify_allocation_digest(changed) is False


def test_generated_candidate_validates_atomically_and_matches_frozen_sequences(frozen_allocation: dict):
    regenerated = generate_candidate_allocation(generated_at=frozen_allocation["generated_at"])
    validate_complete_allocation(regenerated)
    assert regenerated == frozen_allocation


def test_frozen_allocation_file_is_canonical_utf8_without_bom(frozen_allocation: dict):
    payload = ALLOCATION_PATH.read_bytes()
    assert not payload.startswith(b"\xef\xbb\xbf")
    assert payload == serialize_canonical_allocation(frozen_allocation)
    digest_record = json.loads(ALLOCATION_PATH.with_suffix(".json.digests.json").read_text(encoding="utf-8"))
    assert digest_record["byte_sha256"] == file_sha256(ALLOCATION_PATH)
    assert digest_record["canonical_json_sha256"] == file_sha256(ALLOCATION_PATH)


def test_all_stored_sequence_digests_and_allocation_digest_validate(frozen_allocation: dict):
    assert verify_allocation_digest(frozen_allocation) is True
    assert frozen_allocation["allocation_digest"].startswith("sha256:")
    assert all(record["odd_flat_sequence_digest"].startswith("sha256:") for record in frozen_allocation["runs"])


def test_draft_manifest_references_exact_frozen_allocation_digest(frozen_allocation: dict):
    manifest = json.loads((ROOT / "experiment_manifests" / "experiment1.v1.json").read_text(encoding="utf-8"))
    assert manifest["sequence_allocation"]["allocation_digest"] == frozen_allocation["allocation_digest"]
    assert manifest["formal_readiness"] == "blocked"
    assert frozen_allocation["approved_at"] is None
    assert frozen_allocation["approved_by"] is None
    assert frozen_allocation["allocation_status"] == "awaiting_investigator_approval"
