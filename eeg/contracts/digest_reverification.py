"""full digest-vs-disk re-verification.

**Ambiguity found while implementing this, flagged rather than silently
resolved (see the PR description):**
`ResearchProvenanceStore.accepted_index` already recomputes, on *every*
ordinary call, both the manifest digest (`eeg/research_provenance.py`,
inside `accepted_index`'s own per-entry loop) and -- for every
MAIN_EXPERIMENT pair-tracked accepted entry, via
`_validate_pair_index` -> `_validate_acceptance_member` ->
`verify_raw_inventory` -- the *raw-data* digest against what is actually
on disk. That is *stronger* than the "ordinary reads are
ledger-integrity-only, no recompute" rule (plan §4) asks for: today there is
effectively no cheap "ordinary read" of the accepted index at all, every
call already pays for a full re-verification. Rewriting that -- so an
ordinary read trusts the recorded digest and only the three scheduled
checkpoints below pay for a full recompute -- is `ACCEPTED_INDEX_PERFORMANCE_
DESIGN_NOTE`'s job (explicitly out of scope for the plan
text). This module does not change `accepted_index`'s existing behaviour
either way.

What this module supplies is the *checkpoint* half of the rule
regardless of how eventually resolves the *ordinary-read* half: a
named, scheduled full re-verification of every accepted entry's manifest
digest and raw-data digest against disk, callable at the three points
(pre-run gate, session start, every resume -- including the pair state
machine's own Stopped -> Continue transition, see `eeg/pair_state_machine.
py`), that hard-stops with precise run/attempt attribution on the first
mismatch found. If later makes `accepted_index` itself
ledger-integrity-only, this module's checkpoint call is where the full
recompute still requires at those three points continues to live.

**One immediate re-read on a read error (researcher's decision).** A plain
``OSError`` while reading the accepted ledger or a raw file is retried exactly
once, at once (no sleep, no second retry). ``FileNotFoundError`` (a missing
file), bad JSON, a digest mismatch, a schema/consistency error and any other
exception are never retried and stay fail-closed. Every retry is recorded in
the evidence: ``read_error_retried: true`` and ``read_error_retries`` (file
name, class of the first error, whether the second read succeeded). If the
second read also fails the check refuses, with that evidence.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from eeg.contracts.canonical_json import hash_each_file_once
from eeg.research_provenance import (
    ResearchProvenanceError,
    ResearchProvenanceStore,
    verify_raw_inventory,
)

DIGEST_REVERIFICATION_SCHEMA = "experiment1_digest_reverification.v1"

# The three scheduled full-re-verification points. This is a closed set: any new checkpoint needs the same explicit
# review these three had, not a silent fourth value.
SCHEDULED_CHECKPOINTS = frozenset({"pre_run_gate", "session_start", "resume"})


class DigestMismatchError(RuntimeError):
    """Hard stop: a recorded digest does not match what is on disk.

     This is never a warning and it is
    never silently re-accepted. Raising this is the hard stop; the caller
    is responsible for marking the experiment invalid and leaving the
    decision (re-run, discard) to the operator.
    """

    def __init__(
        self, *, run_id: str, attempt_id: str, check: str, reason: str, read_error_retries: list | None = None
    ) -> None:
        self.read_error_retries = list(read_error_retries or [])
        self.run_id = str(run_id)
        self.attempt_id = str(attempt_id)
        self.check = str(check)
        self.reason = str(reason)
        super().__init__(
            f"D-19 digest re-verification failed for {self.run_id}/{self.attempt_id} "
            f"({self.check}): {self.reason}"
        )

    def to_dict(self) -> dict:
        value = {
            "schema_version": DIGEST_REVERIFICATION_SCHEMA,
            "status": "mismatch",
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "check": self.check,
            "reason": self.reason,
        }
        if self.read_error_retries:
            value["read_error_retried"] = True
            value["read_error_retries"] = [dict(item) for item in self.read_error_retries]
        return value


@dataclass(frozen=True)
class ReverificationResult:
    checkpoint: str
    verified_at: str
    accepted_entries_checked: int

    def to_dict(self) -> dict:
        return {
            "schema_version": DIGEST_REVERIFICATION_SCHEMA,
            "status": "verified",
            "checkpoint": self.checkpoint,
            "verified_at": self.verified_at,
            "accepted_entries_checked": self.accepted_entries_checked,
        }


def _retryable(exc: BaseException) -> bool:
    """A plain read error only: ``FileNotFoundError`` is a missing file, not a
    transient read error, so it is never retried."""

    return isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError)


def _path_name(exc: OSError, fallback: str) -> str:
    filename = getattr(exc, "filename", None)
    return Path(str(filename)).name if filename else fallback


def _read_with_one_retry(read, *, fallback_name: str, retries: list):
    """Run ``read``; on a retryable ``OSError`` re-run it once, immediately.

    The retry is appended to ``retries`` (also when the second read fails, in
    which case the second error is raised with the evidence already recorded).
    """

    try:
        return read()
    except OSError as first:
        if not _retryable(first):
            raise
        entry = {
            "path_name": _path_name(first, fallback_name),
            "first_error_class": type(first).__name__,
            "second_read_succeeded": False,
        }
        retries.append(entry)
    value = read()
    entry["second_read_succeeded"] = True
    return value


@hash_each_file_once()  # pm622: one full pass; the closing ledger check reuses each raw digest
def full_digest_reverification(store: ResearchProvenanceStore, *, checkpoint: str) -> dict:
    """Recompute every accepted entry's manifest AND raw-data digest from disk.

    `checkpoint` must name which of the three scheduled points this
    call is for (see `SCHEDULED_CHECKPOINTS`) -- recorded in the result for
    the caller's own audit trail, not interpreted here.

    Raises `DigestMismatchError` on the first mismatch found (hard stop).
    Returns a `ReverificationResult.to_dict` summary on full success.
    """

    if checkpoint not in SCHEDULED_CHECKPOINTS:
        raise ValueError(
            f"checkpoint must be one of {sorted(SCHEDULED_CHECKPOINTS)}, got {checkpoint!r}"
        )
    checked = 0
    retries: list = []
    if store.accepted_path.exists():
        # Read the raw ledger directly, without going through
        # accepted_index's own validation, so a mismatch found below is
        # attributed to the specific run/attempt it belongs to. (Calling
        # accepted_index first and catching its exception loses that
        # attribution -- it raises a single generic error for the whole
        # ledger, and by the time it does, `_validate_pair_index` may
        # already have discovered the very same raw-data mismatch this loop
        # is about to look for, just without saying which entry it was.)
        try:
            raw_index = json.loads(
                _read_with_one_retry(
                    lambda: store.accepted_path.read_text(encoding="utf-8"),
                    fallback_name=store.accepted_path.name,
                    retries=retries,
                )
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise DigestMismatchError(
                run_id="unknown",
                attempt_id="unknown",
                check="ledger_readable",
                reason=str(exc),
                read_error_retries=retries,
            ) from exc
        for run_id, entry in sorted((raw_index.get("accepted") or {}).items()):
            attempt_id = str(entry.get("attempt_id"))
            attempt_dir = store.root / "main" / run_id / attempt_id
            try:
                manifest = store.load(attempt_dir)
                _read_with_one_retry(
                    lambda: verify_raw_inventory(attempt_dir, manifest, trust_unchanged_files=False),
                    fallback_name=attempt_dir.name,
                    retries=retries,
                )
            except (ResearchProvenanceError, OSError) as exc:
                raise DigestMismatchError(
                    run_id=run_id,
                    attempt_id=attempt_id,
                    check="raw_data_digest",
                    reason=str(exc),
                    read_error_retries=retries,
                ) from exc
            checked += 1
    # accepted_index re-verifies the manifest digest for every accepted
    # entry, plus overall pair-state/ledger consistency, as part of its own
    # existing (unmodified) validation -- any inconsistency it finds beyond
    # the per-entry raw-data check above is still a hard stop here.
    try:
        store.accepted_index(trust_unchanged_files=False)
    except ResearchProvenanceError as exc:
        raise DigestMismatchError(
            run_id="unknown",
            attempt_id="unknown",
            check="ledger_consistency",
            reason=str(exc),
            read_error_retries=retries,
        ) from exc
    result = ReverificationResult(
        checkpoint=checkpoint,
        verified_at=datetime.now(timezone.utc).isoformat(),
        accepted_entries_checked=checked,
    )
    value = result.to_dict()
    if retries:
        value["read_error_retried"] = True
        value["read_error_retries"] = [dict(item) for item in retries]
    return value


__all__ = [
    "DIGEST_REVERIFICATION_SCHEMA",
    "SCHEDULED_CHECKPOINTS",
    "DigestMismatchError",
    "ReverificationResult",
    "full_digest_reverification",
]
