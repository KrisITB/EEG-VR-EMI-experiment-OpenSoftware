"""Current Experiment 1 ordinary-attempt authority."""

from __future__ import annotations

import threading
from pathlib import Path

from eeg import pair_rerecord
from eeg.contracts.canonical_json import canonical_json_sha256, always_full_rehash, hash_each_file_once
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.contracts.registry_lock import registry_write_lock
from eeg.run_count import main_planned_run_count, main_slot_pool_count
from eeg.research_provenance import (
    RETRYABLE_DISPOSITIONS,
    AnalysisStartedProvenanceError,
    ResearchProvenanceError,
    ResearchProvenanceStore,
    attempt_key as provenance_attempt_key,
    human_run_id,
    parse_attempt_id,
)


class PairRestartAnalysisStartedError(RuntimeError):
    """The pair interruption rule could not be applied because the first statistical analysis exists.

    Nothing is superseded after analysis start, and the second Run must never be recorded alone, so the
    caller fails closed (the collection stays paused)."""

    reason_code = "pair_restart_refused_analysis_started"


#: plan line 2: the schema of ``AttemptRegistry.main_continuation_claim``.
MAIN_CONTINUATION_CLAIM_SCHEMA = "experiment1_main_continuation_claim.v1"


def unavailable_main_continuation_claim(attempt: dict | None, error: BaseException) -> dict:
    """the claim the start service passes when the registry's
    claim could not be built. Ineligible, naming ``unavailable`` and the error, so a
    refusal carries a reason code (``continuation_claim_unavailable``) instead of only
    a log warning. Grants nothing."""

    attempt = dict(attempt or {})
    return {
        "schema_version": MAIN_CONTINUATION_CLAIM_SCHEMA,
        "source": "attempt_registry",
        "scientific_purpose": AcquisitionPurpose.MAIN_EXPERIMENT.value,
        "attempt_key": attempt.get("attempt_key"),
        "run_number": attempt.get("run_number"),
        "run_attempt_number": attempt.get("run_attempt_number"),
        "eligible": False,
        "reasons": ["unavailable"],
        "error": f"{type(error).__name__}: {error}",
    }


class AttemptRegistry:
    """Current ordinary-attempt projection over server-owned provenance."""

    MAIN_RETRYABLE_STATUSES = frozenset({"ABORTED", "REJECTED", "QC_FAILED"})
    MAIN_ACCEPTED_STATUSES = frozenset({"ACCEPTED"})
    #: PM pm158 F1: the slot label after a refused/ABORTED start that recorded nothing.
    MAIN_START_REFUSED_LABEL = "Start refused, nothing recorded; press Start again"
    MAIN_SAFELY_ACQUIRED_STATUSES = frozenset(
        {
            "ACQUISITION_COMPLETE",
            "AWAITING_SD",
            "SD_ATTACHED",
            "QC_RUNNING",
            "QC_PASSED",
            "QC_NOT_EVALUABLE",
            "ACCEPTED",
        }
    )
    MAIN_PENDING_SD_STATUSES = frozenset({"ACQUISITION_COMPLETE", "AWAITING_SD"})
    MAIN_PENDING_QC_STATUSES = frozenset(
        {"SD_ATTACHED", "QC_RUNNING", "QC_PASSED", "QC_NOT_EVALUABLE"}
    )

    def __init__(self, data_root: str | Path = "data", *, study_state=None) -> None:
        self.data_root = Path(data_root)
        self.provenance = ResearchProvenanceStore(self.data_root)
        self.root = self.provenance.root
        self.registry_path = self.provenance.accepted_path
        self._lock = threading.RLock()
        self.study_state = study_state

    def planned_main_run_count(self) -> int:
        """The Main planned Run count (PM pm162), read through ``eeg.run_count.main_planned_run_count``.

        Slots 1..N (pairs 1..N/2) are the collection; the pool stays 1..24 for lookups.
        Without a study-state authority, or when the configured count cannot be read before
        the first booking (the booking itself then refuses), the slot pool (24)."""

        if self.study_state is None:
            return main_slot_pool_count()
        try:
            return main_planned_run_count(self.study_state)
        except Exception:  # noqa: BLE001 -- pre-booking read only; the booking refuses by code
            if self.study_state.current().get("study_phase") in {
                "collection_active", "collection_complete", "analysis_unlocked",
            }:
                raise
            return main_slot_pool_count()

    @always_full_rehash
    def reserve(
        self,
        allocation_snapshot: dict,
        purpose_snapshot: dict,
        *,
        semantic_campaign_id: str | None = None,
    ) -> dict:
        purpose = AcquisitionPurpose(purpose_snapshot["purpose"])
        if self.study_state is not None:
            self.study_state.enter_for_first_reservation(
                purpose, allocation_slot_ref=str(allocation_snapshot["run_slot_id"])
            )
        run_number = int(allocation_snapshot["run_number"])
        with self._lock:
            if purpose is AcquisitionPurpose.MAIN_EXPERIMENT:
                self.provenance.reconcile_committed_qc_failures(
                    str(allocation_snapshot["reversal_pair_id"])
                )
                expected = self.recommended_main_experiment_slot()
                if expected is None:
                    raise RuntimeError(
                        f"All {self.planned_main_run_count()} planned main-experiment allocation slots "
                        "are already accepted"
                    )
                if run_number != expected:
                    raise RuntimeError(
                        f"Main-experiment slot {expected:02d} must be accepted before slot {run_number:02d}"
                    )
                unresolved = self.unresolved_main_experiment_attempt(run_number)
                if unresolved is not None:
                    raise RuntimeError(
                        f"Main-experiment slot {run_number:02d} already has unresolved "
                        f"attempt {unresolved.get('attempt_id') or unresolved['run_id']} "
                        f"({unresolved['status']})"
                    )
            try:
                return self.provenance.allocate(
                    allocation_snapshot,
                    purpose_snapshot,
                    operator_id=purpose_snapshot.get("operator_id"),
                    context_id=purpose_snapshot.get("context_id"),
                    semantic_campaign_id=semantic_campaign_id,
                )
            except ResearchProvenanceError as exc:
                raise RuntimeError(str(exc)) from exc

    @always_full_rehash
    def reserve_provisional(
        self,
        allocation_snapshot: dict,
        purpose_snapshot: dict,
        *,
        semantic_campaign_id: str | None = None,
    ) -> dict:
        """Reserve exactly the server-derived provisional acquisition cursor.

        This is deliberately separate from :meth:`reserve`, whose Main path
        remains tied to the first-unaccepted formal slot.  It does not accept a
        prior attempt and it cannot skip an active/uncertain attempt.
        """

        purpose = AcquisitionPurpose(purpose_snapshot["purpose"])
        if purpose is not AcquisitionPurpose.MAIN_EXPERIMENT:
            raise RuntimeError("Provisional reservation is Main-experiment only")
        if self.study_state is not None:
            self.study_state.enter_for_first_reservation(
                purpose,
                allocation_slot_ref=str(allocation_snapshot["run_slot_id"]),
            )
        run_number = int(allocation_snapshot["run_number"])
        with self._lock:
            projection = self.provisional_acquisition_projection()
            expected = projection["acquisition_cursor_slot"]
            if expected is None:
                raise RuntimeError(
                    f"All {self.planned_main_run_count()} planned initial Main slots are already safely acquired"
                )
            if run_number != expected:
                raise RuntimeError(
                    f"Main provisional acquisition slot {expected:02d} must be safely acquired "
                    f"before slot {run_number:02d}"
                )
            unresolved = self.unresolved_main_experiment_attempt(run_number)
            if unresolved is not None:
                raise RuntimeError(
                    f"Main provisional slot {run_number:02d} already has unresolved "
                    f"attempt {unresolved.get('attempt_key') or unresolved['run_id']} "
                    f"({unresolved['status']})"
                )
            try:
                return self.provenance.allocate(
                    allocation_snapshot,
                    purpose_snapshot,
                    operator_id=purpose_snapshot.get("operator_id"),
                    context_id=purpose_snapshot.get("context_id"),
                    semantic_campaign_id=semantic_campaign_id,
                )
            except ResearchProvenanceError as exc:
                raise RuntimeError(str(exc)) from exc

    def transition(self, run_dir: str | Path, status: str, **details) -> dict:
        path = Path(run_dir)
        try:
            return self.provenance.transition(path, status, **details)
        except ResearchProvenanceError as exc:
            raise RuntimeError(str(exc)) from exc

    def accepted_main_experiment_slots(self) -> list[str]:
        accepted_numbers = {
            int(run_id.rsplit("_", 1)[1])
            for run_id in self.provenance.accepted_index()["accepted"]
        }
        return [f"experiment1.v1-run-{number:02d}" for number in sorted(accepted_numbers)]

    def accepted_main_experiment_attempt_records(self) -> list[dict]:
        records = []
        index = self.provenance.accepted_index()["accepted"]
        for run, entry in sorted(index.items()):
            number = int(run.rsplit("_", 1)[1])
            records.append({
                "run_slot_id": f"experiment1.v1-run-{number:02d}",
                "run_id": run,
                "attempt_id": entry["attempt_id"],
                "acceptance_evidence_digest": entry.get("acceptance_evidence_digest"),
                "run_manifest_ref": entry["run_manifest_ref"],
            })
        return sorted(records, key=lambda item: item["run_slot_id"])

    @always_full_rehash
    def decide_main_experiment_attempt(
        self,
        run_id: str,
        *,
        decision: str,
        operator_identity: str,
        reason: str,
        qc_publication_ref: str,
    ) -> dict:
        path = self._find_main_attempt(run_id)
        normalized = str(decision).upper()
        if normalized == "ACCEPTED":
            raise RuntimeError("Current Main acceptance requires the atomic accepted-attempt transaction")
        if normalized != "REJECTED":
            raise ValueError("Decision must be ACCEPTED or REJECTED")
        return self.transition(
            path, "REJECTED", operator_identity=operator_identity,
            reason=reason, qc_publication_ref=qc_publication_ref,
        )

    def main_experiment_attempt_state(self, run_id: str) -> dict:
        path = self._find_main_attempt(run_id)
        return self.provenance.state(path)

    @hash_each_file_once()  # pm622: one validated accepted index for every attempt's state(), not one each
    def slot_attempt_history(self) -> dict[str, dict]:
        history: dict[str, dict] = {}
        main_root = self.root / "main"
        manifest_paths = []
        # The whole slot pool (1..24) for lookups, whatever the planned count (PM pm162).
        for run_number in range(1, main_slot_pool_count() + 1):
            run_root = main_root / human_run_id(run_number)
            manifest_paths.extend(path / "run_manifest.json" for path in self._ordinary_attempt_dirs(run_root))
        for manifest_path in manifest_paths:
            state = self.provenance.state(manifest_path.parent)
            slot = state["allocation_slot_ref"]
            item = history.setdefault(slot, self._empty_slot())
            item["main_experiment_attempts"].append(self._history_item(state))
        for item in history.values():
            for key in ("main_experiment_attempts", "technical_validation_attempts", "pipeline_test_attempts"):
                item[key].sort(key=lambda value: (int(value.get("run_attempt_number") or 0), str(value.get("run_id") or "")))
        return history

    def main_experiment_attempts(self, run_number: int) -> list[dict]:
        slot = f"experiment1.v1-run-{int(run_number):02d}"
        return list(self.slot_attempt_history().get(slot, {}).get("main_experiment_attempts", []))

    @staticmethod
    def _is_superseded_generation(item: dict, pair_states: dict) -> bool:
        """Whether an attempt belongs to a superseded odd/even pair generation.

        Under the complete odd/even pair-recollection rule a technically invalid member
        supersedes its *whole* pair generation, including an otherwise valid partner.
        A superseded attempt is preserved in provenance for ever, but it can never be
        accepted and it never satisfies its formal slot -- the pair is recollected
        together as a new generation.
        """

        pair_id = item.get("reversal_pair_id")
        state = pair_states.get(pair_id)
        if state is None:
            return False
        return int(item.get("pair_generation") or 0) < int(state["active_generation"])

    def main_slot_is_rerecord(self, run_number: int) -> bool:
        """Read only, display: whether this Main slot already has an attempt in a superseded pair
        generation, i.e. its pair was set aside and this recording is a re-record."""

        pair_states = self.provenance.accepted_index()["pair_states"]
        return any(
            self._is_superseded_generation(item, pair_states)
            for item in self.main_experiment_attempts(run_number)
        )

    @classmethod
    def _active_generation_attempts(
        cls, attempts: list[dict], pair_states: dict
    ) -> list[dict]:
        return [
            item for item in attempts if not cls._is_superseded_generation(item, pair_states)
        ]

    def unresolved_main_experiment_attempt(self, run_number: int) -> dict | None:
        attempts = self._active_generation_attempts(
            self.main_experiment_attempts(run_number),
            self.provenance.accepted_index()["pair_states"],
        )
        unresolved = [
            item for item in attempts
            if str(item.get("status") or "").upper() not in self.MAIN_RETRYABLE_STATUSES | self.MAIN_ACCEPTED_STATUSES
        ]
        return unresolved[-1] if unresolved else None

    def formal_slot_status(self, run_number: int) -> str:
        attempts = self.main_experiment_attempts(run_number)
        statuses = {str(item.get("status") or "").upper() for item in attempts}
        if statuses & self.MAIN_ACCEPTED_STATUSES:
            return "Accepted"
        # PM pm158 F1: the latest attempt was refused or aborted before it recorded
        # anything (no write-once ``recording_started_at``): no QC ran, so never
        # "QC failed". An attempt that recorded and failed QC keeps that label.
        latest = attempts[-1] if attempts else None
        if (
            latest is not None
            and str(latest.get("status") or "").upper() == "ABORTED"
            and not latest.get("recording_started_at")
        ):
            return self.MAIN_START_REFUSED_LABEL
        mapping = (
            ("QC_PASSED", "QC passed — awaiting acceptance"),
            ("QC_BLOCKED_PENDING_THRESHOLDS", "QC blocked — approved thresholds absent"),
            ("QC_FAILED", "QC failed — retry required"),
            ("QC_RUNNING", "Running QC"),
            ("EXTRACTING", "Extracting"),
            ("FINALIZING", "Finalizing"),
            ("SD_ATTACHED", "SD attached"),
            ("AWAITING_SD", "Awaiting SD"),
            ("ACQUISITION_COMPLETE", "Awaiting SD"),
            ("RECORDING", "Acquiring"),
            ("RESERVED", "Acquiring"),
        )
        for status, label in mapping:
            if status in statuses:
                return label
        current = self.recommended_main_experiment_slot()
        if current == int(run_number):
            return "QC failed — retry required" if statuses & self.MAIN_RETRYABLE_STATUSES else "Current"
        return "Pending"

    @hash_each_file_once()
    def recommended_main_experiment_slot(self) -> int | None:
        # Validate every current Main attempt before reasoning from the accepted
        # index. An unreadable current attempt is authority corruption, not absence.
        self.slot_attempt_history()
        index = self.provenance.accepted_index()
        accepted_numbers = {
            int(run_id.rsplit("_", 1)[1]) for run_id in index["accepted"]
        }
        planned = self.planned_main_run_count()
        pending = list(index["pending_pair_acceptance"].values())
        if len(pending) > 1:
            raise RuntimeError("Multiple pending pair acceptances block progression")
        if pending:
            first = int(pending[0]["formal_run_number"])
            partner = first + 1
            if (
                first % 2 != 1
                or partner > planned
                or first in accepted_numbers
                or partner in accepted_numbers
                or accepted_numbers != set(range(1, first))
            ):
                raise RuntimeError(
                    "Pending pair acceptance contradicts strict formal-slot ordering"
                )
            return partner
        for number in range(1, planned + 1):
            if number not in accepted_numbers:
                return number
        if self.study_state is not None:
            self.reconcile_collection_completion()
        return None

    @hash_each_file_once()
    def provisional_acquisition_projection(self) -> dict:
        """Derive the overnight acquisition cursor and deferred backlog.

        Ordinary immutable attempt manifests remain the only attempt truth.
        No scalar cursor or second accepted-attempt registry is written.

        Superseded pair generations are excluded. A technically invalid member
        supersedes its whole odd/even pair generation, so a preserved partner from that
        generation is *not* a satisfied slot: the complete pair is recollected together.
        Counting a superseded partner as acquired would advance the acquisition cursor
        past a slot that still needs recording, leaving the acquisition cursor asking for
        a single-slot repeat while the acceptance cursor asks for a complete pair.
        """

        history = self.slot_attempt_history()
        accepted_slots = set(self.accepted_main_experiment_slots())
        pair_states = self.provenance.accepted_index()["pair_states"]
        safely_acquired: list[int] = []
        pending_sd: list[str] = []
        pending_qc: list[str] = []
        active_or_uncertain: list[str] = []
        acquisition_cursor = None
        set_aside: list[int] = []
        for number in range(1, self.planned_main_run_count() + 1):
            slot_id = f"experiment1.v1-run-{number:02d}"
            every_attempt = list(history.get(slot_id, {}).get("main_experiment_attempts", []))
            attempts = self._active_generation_attempts(every_attempt, pair_states)
            if every_attempt and not attempts and slot_id not in accepted_slots:
                # T-451: recorded before, but its pair generation was set aside (failed QC,
                # card unusable, repeat-the-pair) and nothing is recorded in the new one yet.
                set_aside.append(number)
            latest = attempts[-1] if attempts else None
            latest_status = str((latest or {}).get("status") or "").upper()
            acquired = slot_id in accepted_slots or latest_status in self.MAIN_SAFELY_ACQUIRED_STATUSES
            if acquired:
                safely_acquired.append(number)
                attempt_key = str((latest or {}).get("attempt_key") or slot_id)
                if latest_status in self.MAIN_PENDING_SD_STATUSES:
                    pending_sd.append(attempt_key)
                elif latest_status in self.MAIN_PENDING_QC_STATUSES:
                    pending_qc.append(attempt_key)
                continue
            if acquisition_cursor is None:
                acquisition_cursor = number
                if latest_status and latest_status not in self.MAIN_RETRYABLE_STATUSES:
                    active_or_uncertain.append(
                        str((latest or {}).get("attempt_key") or slot_id)
                    )

        # Two distinct quantities, kept separate on purpose: how many pair attempts have
        # been superseded in total, and how many of the 12 frozen pair allocations have
        # needed recollection at least once. A pair that fails twice contributes 2 and 1
        # respectively. The controller's existing `pair_recollection_count` field is fed
        # by the first; nothing previously produced either.
        superseded_generations = 0
        recollected_allocations = 0
        for state in pair_states.values():
            superseded = sum(
                1
                for generation in state["generations"].values()
                if generation["state"] == "superseded"
            )
            superseded_generations += superseded
            if superseded:
                recollected_allocations += 1

        return {
            "schema_version": "experiment1_main_acquisition_projection.v1",
            "acquisition_cursor_slot": acquisition_cursor,
            "acceptance_cursor_slot": self.recommended_main_experiment_slot(),
            "pair_recollection_count": superseded_generations,
            "pair_recollection_allocations": recollected_allocations,
            "provisional_acquired_slots": safely_acquired,
            "provisional_acquired_count": len(safely_acquired),
            "pending_sd_attempt_keys": pending_sd,
            "pending_sd_count": len(pending_sd),
            "pending_qc_attempt_keys": pending_qc,
            "pending_qc_count": len(pending_qc),
            "active_or_uncertain_attempt_keys": active_or_uncertain,
            "initial_acquisition_complete": acquisition_cursor is None,
            # T-451: slots whose pair was set aside and not yet recorded again (ascending, so
            # each pair's odd Run comes first). Read only.
            "set_aside_slots": set_aside,
        }

    @always_full_rehash
    def reconcile_collection_completion(self) -> dict:
        """Idempotently close collection after all new-format Runs are accepted."""

        if self.study_state is None:
            return {"status": "not_configured", "reason": "Study-state authority is unavailable"}
        with self._lock, registry_write_lock(self.study_state.current_path):
            return self._reconcile_collection_completion_locked()

    def _reconcile_collection_completion_locked(self) -> dict:
        current = self.study_state.current()
        if current["study_phase"] != "collection_active":
            return {
                "status": "no_op",
                "reason": f"Study phase is already {current['study_phase']}",
                "study_phase": current["study_phase"],
            }
        index = self.provenance.accepted_index()
        accepted = index["accepted"]
        planned = self.planned_main_run_count()
        expected_runs = {human_run_id(number) for number in range(1, planned + 1)}
        if set(accepted) != expected_runs:
            return {
                "status": "not_ready",
                "reason": (
                    f"Collection completion requires {planned} validated new-format accepted Runs "
                    f"(the planned count); planned {planned}, collected {len(accepted)}"
                ),
                "accepted_runs": len(accepted),
                "planned_run_count": planned,
            }

        accepted_records = self.accepted_main_experiment_attempt_records()
        if len(accepted_records) != planned:
            raise RuntimeError(
                f"Current acceptance projection disagrees with its {planned} validated entries"
            )

        unresolved = []
        pair_states = index["pair_states"]
        for run_number in range(1, planned + 1):
            run = human_run_id(run_number)
            accepted_attempt = str(accepted[run]["attempt_id"])
            for attempt_dir in self._ordinary_attempt_dirs(self.root / "main" / run):
                manifest = self.provenance.load(attempt_dir)
                attempt = str(manifest["scientific_identity"]["attempt_id"])
                disposition = str(manifest["operational_metadata"]["disposition"])
                if attempt == accepted_attempt:
                    continue
                if self._is_superseded_generation(self._history_item(self.provenance.state(attempt_dir)), pair_states):
                    # T-451: an attempt of a set-aside (superseded) pair generation -- for example the
                    # partner of a Run that failed QC, still awaiting its card or QC-passed -- is kept
                    # for ever but can never be accepted; it does not hold the completion open.
                    continue
                if disposition not in RETRYABLE_DISPOSITIONS:
                    unresolved.append(f"{run}/{attempt}:{disposition}")
        if unresolved:
            return {
                "status": "blocked",
                "reason": "Collection completion is blocked by unresolved Main attempts",
                "unresolved_attempts": sorted(unresolved),
            }

        accepted_bindings = []
        reversal_bindings = []
        for run in sorted(accepted):
            entry = accepted[run]
            manifest = self.provenance.load(
                self.provenance.root / "main" / run / str(entry["attempt_id"])
            )
            identity = manifest["scientific_identity"]
            accepted_bindings.append({
                "run_id": run,
                "attempt_id": entry["attempt_id"],
                "run_manifest_ref": entry["run_manifest_ref"],
                "run_manifest_sha256": entry["run_manifest_sha256"],
                "sequence_digest": identity.get("sequence_digest"),
            })
            reversal_bindings.append({
                "run_id": run,
                "reversal_pair_id": identity.get("reversal_pair_id"),
                "reversal_role": identity.get("reversal_role"),
            })
        record_refs = {
            "accepted_main_experiment_slots": [
                f"experiment1.v1-run-{number:02d}" for number in range(1, planned + 1)
            ],
            "collection_completion_record": str(self.provenance.accepted_path),
            # Audit A row 9: no extraction placeholder here; the analysis unlock
            # records the computed completed extraction (study_state.build_unlock_record).
            "unresolved_current_slot_attempt": False,
            "accepted_main_experiment_attempt_records": accepted_records,
            "odd_even_reversal_verification": canonical_json_sha256(reversal_bindings),
            "frozen_sequence_verification": canonical_json_sha256(accepted_bindings),
            "required_seal_verification": "not_required_simple_manifest",
        }
        status = self.study_state.transition(
            "collection_complete",
            reason=f"Reconciled {planned} validated new-format Main acceptances after interrupted completion",
            software_commit=str(current["software_commit"]),
            methodology_digest=current.get("methodology_digest"),
            record_refs=record_refs,
        )
        return {
            "status": "reconciled",
            "reason": f"All {planned} validated accepted entries were reconciled to collection_complete",
            "study_phase": status["study_phase"],
            "analysis_lock": status["analysis_lock"],
        }

    def active_main_acquisition_slot(self) -> int | None:
        """The Main slot the conductor is actually acquiring right now.

        B1
        :meth:`recommended_main_experiment_slot` is the *acceptance* cursor
        -- the earliest slot still awaiting hand-acceptance -- and can sit
        far behind whichever slot is actually RECORDING right now. On a real
        Cyton overnight campaign every finished Run sits at ``AWAITING_SD``
        (not yet hand-accepted) until morning; if Run 3 is currently
        RECORDING while Runs 1-2 wait at ``AWAITING_SD``,
        ``recommended_main_experiment_slot`` still returns 1. Using that
        as an Abort target would terminate Run 1's already safely-acquired
        evidence instead of the Run actually in flight.

        This is instead the *acquisition* cursor
        (:meth:`provisional_acquisition_projection`'s
        ``acquisition_cursor_slot``) the earliest slot NOT YET in
        :data:`MAIN_SAFELY_ACQUIRED_STATUSES`. Because a provisional Main
        reservation (:meth:`reserve_provisional`, the real-hardware
        overnight-collection path) only ever admits slot N once slot N-1 is
        safely acquired, this is always exactly the slot currently
        RECORDING (or otherwise still in flight) -- never an earlier,
        already safely-acquired slot.
        """

        return self.provisional_acquisition_projection()["acquisition_cursor_slot"]

    @always_full_rehash
    def abort_active_main_attempt(self, reason: str) -> dict | None:
        """Transition the currently-acquiring Main attempt to ABORTED.

        Targets :meth:`active_main_acquisition_slot`, never an earlier,
        already safely-acquired slot (B1). A no-op (returns ``None``) when
        there is no unresolved attempt at that slot -- for example because
        the conductor's own stop path already applied the same terminal
        disposition to it.
        """

        slot = self.active_main_acquisition_slot()
        if slot is None:
            return None
        unresolved = self.unresolved_main_experiment_attempt(slot)
        if unresolved is None:
            return None
        run_dir = self.find_attempt_dir(
            str(unresolved.get("attempt_key") or unresolved["run_id"])
        )
        return self.transition(run_dir, "ABORTED", reason=reason)

    # ------------------------------------------------------------------ pair interruption rule
    def half_recorded_pairs(self) -> list[dict]:
        """Every pair whose FIRST (odd) Run is safely acquired in its active generation and whose SECOND (even)
        Run is not, anywhere in the sequence (not only at the cursor: an earlier pair superseded while the
        collection was paused moves the cursor back, but leaves a later half-recorded pair in place).

        Called only after an interruption (a pause of any kind, a Stop, a backend restart) or at a start, so a
        pair found here was interrupted between the end of its first Run and the end of its second. Read-only.
        """

        history = self.slot_attempt_history()
        pair_states = self.provenance.accepted_index()["pair_states"]

        def latest(number: int) -> dict | None:
            slot_id = f"experiment1.v1-run-{number:02d}"
            attempts = self._active_generation_attempts(
                list(history.get(slot_id, {}).get("main_experiment_attempts", [])), pair_states
            )
            return attempts[-1] if attempts else None

        found: list[dict] = []
        for odd in range(1, 25, 2):
            even = odd + 1
            latest_odd = latest(odd)
            odd_status = str((latest_odd or {}).get("status") or "").upper()
            if latest_odd is None or odd_status not in self.MAIN_SAFELY_ACQUIRED_STATUSES or odd_status == "ACCEPTED":
                continue
            latest_even = latest(even)
            even_status = str((latest_even or {}).get("status") or "").upper()
            if even_status in self.MAIN_SAFELY_ACQUIRED_STATUSES:
                continue
            found.append({
                "odd_slot": odd,
                "even_slot": even,
                "pair_id": latest_odd.get("reversal_pair_id"),
                "generation": latest_odd.get("pair_generation"),
                "odd_attempt_key": latest_odd.get("attempt_key"),
                "odd_run_id": latest_odd.get("run_id"),
                "odd_status": odd_status,
                "even_attempt_key": (latest_even or {}).get("attempt_key"),
                "even_status": even_status or None,
            })
        return found

    MAIN_CONTINUATION_CLAIM_SCHEMA = MAIN_CONTINUATION_CLAIM_SCHEMA

    @hash_each_file_once()
    def main_continuation_claim(self, attempt: dict) -> dict:
        """plan line 2: the registry's claim, read from the attempt records on
        disk, that the Main attempt just reserved continues a Main collection that
        was already running: the attempt is on disk as RESERVED at the acquisition
        cursor, at least one earlier Main attempt exists, and no pair is left
        half-recorded (the pair rule has been applied). Read-only. The board judges
        the claim together with its own proofs on the connection; it replaces only
        the old connection's predecessor chain, never a device proof. The
        sitting verdict is not part of it."""

        return self._main_continuation_claim(attempt, hypothetical=False)

    def next_main_attempt(self, run_number: int) -> dict:
        """PM pm158 (Main start preflight): the ordinals and key the NEXT Main
        reservation of ``run_number`` would get, computed exactly as
        ``ResearchProvenanceStore._allocate_locked`` numbers it (the highest
        ``attempt_*`` directory of that Run, plus one). Read-only: creates nothing."""

        run_number = int(run_number)
        run_root = self.root / "main" / human_run_id(run_number)
        existing: list[int] = []
        if run_root.is_dir():
            for path in run_root.glob("attempt_*"):
                if not path.is_dir():
                    continue
                try:
                    existing.append(parse_attempt_id(path.name))
                except ResearchProvenanceError:
                    continue
        number = max(existing, default=0) + 1
        return {
            "run_number": run_number,
            "run_attempt_number": number,
            "attempt_key": provenance_attempt_key(run_number, number),
        }

    def hypothetical_main_continuation_claim(self, attempt: dict) -> dict:
        """PM pm158: the claim ``main_continuation_claim`` would build for
        ``attempt`` (``next_main_attempt``) once reserved, built BEFORE the
        reservation: the same facts, except that the attempt's own on-disk RESERVED
        record (which the reservation would create) is assumed. Read-only."""

        return self._main_continuation_claim(attempt, hypothetical=True)

    def _main_continuation_claim(self, attempt: dict, *, hypothetical: bool) -> dict:
        attempt = dict(attempt or {})
        key = str(attempt.get("attempt_key") or "")
        reasons: list[str] = []
        with self._lock:
            history = self.slot_attempt_history()
            attempts = [
                item
                for slot in history.values()
                for item in slot.get("main_experiment_attempts", [])
            ]
            this = [item for item in attempts if key and item.get("attempt_key") == key]
            prior = [item for item in attempts if item.get("attempt_key") != key]
            half = self.half_recorded_pairs()
            cursor = self.provisional_acquisition_projection()["acquisition_cursor_slot"]
        try:
            run_number = int(attempt.get("run_number"))
            run_attempt_number = int(attempt.get("run_attempt_number"))
        except (TypeError, ValueError):
            run_number = run_attempt_number = None
            reasons.append("attempt_ordinals_invalid")
        if hypothetical:
            # the reservation that follows creates exactly this record, RESERVED
            if this:
                reasons.append("attempt_not_uniquely_on_disk")
        elif len(this) != 1:
            reasons.append("attempt_not_uniquely_on_disk")
        elif str(this[0].get("status") or "").upper() != "RESERVED":
            reasons.append("attempt_not_reserved")
        if run_number is not None and cursor != run_number:
            reasons.append("attempt_not_at_acquisition_cursor")
        if not prior:
            reasons.append("no_prior_main_attempt")
        if half:
            reasons.append("half_recorded_pair_present")
        # restart continuation: read-only, adds nothing to ``reasons`` (the
        # in-process path's eligibility is unchanged); the board judges it.
        last_main_attempt = self._last_main_attempt_checkpoint(prior)
        # A2 (a later attempt of Run 1) read-only facts, add nothing to
        # ``reasons``; the board judges them (``_run1_later_attempt_authority``).
        run1_prior = self._run1_earlier_attempts(history, key)
        run1_reach = [self._run1_start_window(item) for item in run1_prior]
        return {
            "schema_version": self.MAIN_CONTINUATION_CLAIM_SCHEMA,
            "source": "attempt_registry",
            "scientific_purpose": AcquisitionPurpose.MAIN_EXPERIMENT.value,
            "attempt_key": key or None,
            "run_number": run_number,
            "run_attempt_number": run_attempt_number,
            "acquisition_cursor_slot": cursor,
            "prior_main_attempt_count": len(prior),
            "half_recorded_pairs": [dict(item) for item in half],
            "last_main_attempt": last_main_attempt,
            # A2: how many earlier Main attempts entered RECORDING (the store's
            # write-once ``recording_started_at``, or RECORDING now); the earlier Run 1
            # attempts, each with whether the board opened its start window for it
            # (``start_window``: entered / not_entered / unknown); and the identity
            # recorded for the EARLIEST Run 1 attempt the board opened its start window
            # for (never moves to a later, refused attempt; never an attempt refused
            # before any board command).
            "entered_recording_count": sum(
                1 for item in prior
                if item.get("recording_started_at")
                or str(item.get("status") or "").upper() == "RECORDING"
            ),
            "run1_earlier_attempts": [
                {
                    "attempt_key": item.get("attempt_key"),
                    "run_attempt_number": item.get("run_attempt_number"),
                    "status": str(item.get("status") or "").upper() or None,
                    "terminal": self._is_terminal_main_status(item),
                    "recording_started": bool(item.get("recording_started_at")),
                    "start_window": reach,
                }
                for item, (reach, _entry) in zip(run1_prior, run1_reach)
            ],
            "run1_identity_anchor": self._run1_identity_anchor(run1_prior, run1_reach),
            "eligible": not reasons,
            "reasons": reasons,
        }

    #: The frozen allocation's slot id of Run 1 (``slot_attempt_history`` keys).
    RUN1_SLOT_ID = "experiment1.v1-run-01"

    def _run1_earlier_attempts(self, history: dict, key: str) -> list[dict]:
        """A2: the Main attempts of Run 1 other than ``key``, in attempt order."""

        items = [
            item
            for item in history.get(self.RUN1_SLOT_ID, {}).get("main_experiment_attempts", [])
            if item.get("attempt_key") != key
        ]

        def order(item: dict) -> tuple:
            try:
                number = int(item.get("run_attempt_number"))
            except (TypeError, ValueError):
                number = 0
            return (number, str(item.get("created_at") or ""), str(item.get("attempt_key") or ""))

        return sorted(items, key=order)

    @classmethod
    def _is_terminal_main_status(cls, item: dict) -> bool:
        status = str(item.get("status") or "").upper()
        return bool(status) and status not in cls.MAIN_IN_FLIGHT_STATUSES

    def _run1_start_window(self, item: dict) -> tuple[str, dict | None]:
        """A2: whether the board opened its start window
        for one earlier Run 1 attempt, from the records on disk, and (when read) its
        identity entry. Read-only.

        * ``"entered"``: it entered RECORDING once (``recording_started_at``), or its
          failed start recorded ``board_start_window_entered: True`` (the run manager
          read the Run's own card record: the board's start authority passed and the
          window opened);
        * ``"not_entered"``: its failed start recorded ``board_start_window_entered:
          False`` (refused before any board command), or its manifest holds no EEG
          identity (``ProtocolRunManager.start`` records the identity before every SD
          start, so an attempt without one never reached ``_start_sd_recording``);
        * ``"unknown"``: neither -- e.g. an attempt the restart reconciliation aborted
          while RESERVED, or an unreadable manifest. Treated as entered (fail closed)."""

        if item.get("recording_started_at"):
            return "entered", None
        flag = item.get("board_start_window_entered")
        if flag is True:
            return "entered", None
        if flag is False:
            return "not_entered", None
        entry = self._attempt_identity_entry(item)
        if not entry.get("identity_read_error") and not entry.get("identity_recorded"):
            return "not_entered", entry
        return "unknown", entry

    def _run1_identity_anchor(
        self, run1_prior: list[dict], run1_reach: list[tuple[str, dict | None]]
    ) -> dict | None:
        """A2: the identity Run 1's later attempts are compared with -- the board
        id, firmware and dongle recorded (``run_manifest.json`` ``devices.eeg``) for the
        EARLIEST earlier Run 1 attempt the board opened its start window for
        (``_run1_start_window``: entered, or unknown, fail closed). An attempt refused
        before any board command is never the anchor, even though its identity was
        recorded (``record_hardware_identity`` runs before the SD start, so it records
        whatever connection the refusal happened on:). The anchor
        never moves to a later attempt either. An
        unreadable or identity-less anchor is returned as is (``identity_read_error`` /
        ``identity_recorded: False``: the board refuses; fail closed). ``None``: the board
        opened its start window for no earlier Run 1 attempt. Read-only."""

        for item, (reach, entry) in zip(run1_prior, run1_reach):
            if reach == "not_entered":
                continue
            return entry if entry is not None else self._attempt_identity_entry(item)
        return None

    #: Statuses of a Main attempt that is still in flight (not terminal for the
    #: restart checkpoint): the reconciliation after a restart ABORTS one of these.
    MAIN_IN_FLIGHT_STATUSES = frozenset({"RESERVED", "RECORDING"})

    def _last_main_attempt_checkpoint(self, prior: list[dict]) -> dict | None:
        """restart continuation: the durable checkpoint a Main start reads after
        a server restart (no journal: the attempt registry on disk is the checkpoint).

        The latest earlier Main attempt by ``created_at`` (ties broken by attempt key)
        that is either still in flight (RESERVED/RECORDING: named so the board refuses
        it as not terminal) or entered RECORDING at some point (``recording_started_at``,
        stamped once by the store). a TERMINAL attempt that never entered
        RECORDING -- e.g. refused before the board, ABORTED with
        ``physical_acquisition_start_failed`` -- is skipped: its manifest carries the
        identity of the very connection that was refused (``ProtocolRunManager.start``
        writes it before ``_start_sd_recording``), so it must never be the baseline.
        Then: whether it is terminal (not RESERVED/RECORDING), and the EEG board identity
        written into its ``run_manifest.json`` (``operational_metadata.devices.eeg``)
        by ``record_hardware_identity`` at its Run start: the BrainFlow board id, the
        serial port, the firmware version and its query status, and the dongle's USB
        serial only when the manifest has it. ``identity_recorded`` is False when the
        manifest holds no identity (or cannot be read: ``identity_read_error``); the
        board then refuses. ``None`` when there is no such earlier Main attempt (none at
        all, or only attempts that never reached RECORDING) the board then refuses
        (``continuation_restart_checkpoint_absent``). The manifest is found by attempt
        key only (no ``run_id`` fallback, which could resolve another
        attempt of the same Run); no key fails closed. Read-only."""

        candidates = [item for item in prior if self._reached_recording_or_in_flight(item)]
        if not candidates:
            return None
        last = max(
            candidates,
            key=lambda item: (str(item.get("created_at") or ""), str(item.get("attempt_key") or "")),
        )
        return self._attempt_identity_entry(last)

    def _attempt_identity_entry(self, last: dict) -> dict:
        """One earlier Main attempt and the EEG identity recorded in its
        ``run_manifest.json`` (shared by the restart checkpoint and the A2 Run 1
        anchor). Read-only; never raises (an unreadable manifest names
        ``identity_read_error``)."""

        status = str(last.get("status") or "").upper()
        entry: dict = {
            "attempt_key": last.get("attempt_key"),
            "run_id": last.get("run_id"),
            "attempt_id": last.get("attempt_id"),
            "run_attempt_number": last.get("run_attempt_number"),
            "status": status or None,
            "created_at": last.get("created_at"),
            "terminal": bool(status) and status not in self.MAIN_IN_FLIGHT_STATUSES,
            "identity_recorded": False,
        }
        key = str(last.get("attempt_key") or "")
        if not key:
            entry["identity_read_error"] = "attempt_key_missing"
            return entry
        try:
            path = self.find_attempt_dir(key)
            manifest = self.provenance.load(path)
            identity = ((manifest.get("operational_metadata") or {}).get("devices") or {}).get("eeg")
        except Exception as exc:  # noqa: BLE001 -- fail closed: the board refuses
            entry["identity_read_error"] = f"{type(exc).__name__}: {exc}"
            return entry
        if not isinstance(identity, dict) or not identity:
            return entry
        entry.update({
            "identity_recorded": True,
            "board_id": identity.get("brainflow_board_id"),
            "serial_port": identity.get("serial_port"),
            "firmware_version": identity.get("firmware_version"),
            "firmware_query_status": identity.get("firmware_query_status"),
        })
        if "dongle_usb_serial" in identity:
            entry["dongle_usb_serial"] = identity.get("dongle_usb_serial")
        return entry

    @classmethod
    def _reached_recording_or_in_flight(cls, item: dict) -> bool:
        """whether an earlier Main attempt may be the restart
        checkpoint. Still in flight (RESERVED/RECORDING), or it entered RECORDING once
        (the store's write-once ``recording_started_at``: the board start returned).
        A terminal attempt that never entered RECORDING never reached a started board
        (refused before the board, or a RESERVED attempt the reconciliation aborted)."""

        status = str(item.get("status") or "").upper()
        return status in cls.MAIN_IN_FLIGHT_STATUSES or bool(item.get("recording_started_at"))

    def pair_interrupted_after_first_run(self) -> dict | None:
        """The first half-recorded pair (see ``half_recorded_pairs``), or None. Read-only."""

        found = self.half_recorded_pairs()
        return found[0] if found else None

    @always_full_rehash
    def restart_pair_after_interruption(self, interruption: dict | None = None) -> list[dict]:
        """Apply the interruption rule to EVERY half-recorded pair: supersede it, keep its first Run.

        Each first Run's attempt is kept as a superseded attempt with reason ``pair_interrupted_restart``
        (content-addressed evidence + the pair ledger), so both Runs of each pair are recorded again in order.
        An interrupted FIRST Run is never found here (re-run alone). Idempotent (a superseded pair no longer
        matches). A ledger row lost earlier (the supersession committed, the row write failed) is back-filled
        first. Raises ``PairRestartAnalysisStartedError`` once the analysis exists (nothing is superseded) and
        ``pair_rerecord.PairRestartRecordIncompleteError`` when a supersession committed but its ledger row could
        not be written; the caller keeps the collection paused in both cases. Returns the pairs restarted now.
        """

        main = Path(self.provenance.root) / "main"
        ledger = pair_rerecord.AttemptLedger(main / pair_rerecord.PAIR_ATTEMPTS_FILENAME)
        guard = pair_rerecord.AnalysisStartGuard(main / pair_rerecord.ANALYSIS_STARTED_FILENAME)
        interruption = dict(interruption or {})
        restarted: list[dict] = []
        with self._lock:
            pair_rerecord.backfill_ledger(ledger, main, pair_rerecord.MAIN_SCOPE)
            for item in self.half_recorded_pairs():
                odd_dir = self.find_attempt_dir(str(item["odd_attempt_key"]))
                try:
                    pair_rerecord.record_pair_restart(
                        scope=pair_rerecord.MAIN_SCOPE,
                        ledger=ledger,
                        guard=guard,
                        evidence_dir=main / pair_rerecord.PAIR_RESTART_EVIDENCE_DIRNAME,
                        supersede=lambda ref, digest, d=odd_dir: self.provenance.supersede_pair_generation_for_interruption(
                            d, technical_evidence_ref=ref, technical_evidence_digest=digest
                        ),
                        pair_id=str(item["pair_id"]),
                        generation=int(item["generation"]),
                        attempt_key=str(item["odd_attempt_key"]),
                        run_id=str(item["odd_run_id"]),
                        observed={
                            "interrupted_slot": item["even_slot"],
                            "kept_partner_slot": item["odd_slot"],
                            "kept_partner_attempt_key": item["odd_attempt_key"],
                            "kept_partner_status": item["odd_status"],
                            "second_run_attempt_key": item["even_attempt_key"],
                            "second_run_status": item["even_status"],
                            "interruption_reason_code": interruption.get("reason_code"),
                            "interruption_reason": interruption.get("reason"),
                            "interruption_state": interruption.get("state"),
                        },
                    )
                except (pair_rerecord.AnalysisStartedError, AnalysisStartedProvenanceError) as exc:
                    # Nothing is superseded once the analysis has started; the caller fails closed rather than
                    # recording the second Run alone.
                    raise PairRestartAnalysisStartedError(str(exc)) from exc
                restarted.append(item)
        return restarted

    def recommended_formal_slot(self) -> int | None:
        return self.recommended_main_experiment_slot()

    def find_attempt_dir(self, identifier: str) -> Path:
        """Resolve one attempt without accepting an arbitrary filesystem path."""

        value = str(identifier)
        try:
            return self._find_main_attempt(value)
        except RuntimeError:
            pass
        matches = []
        for manifest in self.root.glob("*/*/run_*/attempt_*/run_manifest.json"):
            try:
                parse_attempt_id(manifest.parent.name)
            except ResearchProvenanceError:
                continue
            state = self.provenance.state(manifest.parent)
            if value in {state["run_id"], state["attempt_key"]}:
                matches.append((state, manifest.parent))
        if matches:
            unresolved = [item for item in matches if item[0]["status"] not in self.MAIN_RETRYABLE_STATUSES | self.MAIN_ACCEPTED_STATUSES]
            selected = unresolved or matches
            return sorted(selected, key=lambda item: item[0]["run_attempt_number"])[-1][1]
        raise RuntimeError("Attempt is not uniquely identifiable")

    def _find_main_attempt(self, identifier: str) -> Path:
        # Human Run IDs intentionally repeat across attempts. Resolve only the
        # unresolved/latest attempt unless an explicit attempt key was supplied.
        value = str(identifier)
        if "_attempt_" in value:
            run, suffix = value.split("_attempt_", 1)
            attempt = f"attempt_{suffix}"
            try:
                parse_attempt_id(attempt)
            except ResearchProvenanceError as exc:
                raise RuntimeError("Main-experiment attempt is not uniquely identifiable") from exc
            candidate = self.root / "main" / run / attempt
            if candidate.is_dir():
                return candidate
        if value.startswith("run_"):
            candidates = self._ordinary_attempt_dirs(self.root / "main" / value)
            if candidates:
                states = [(self.provenance.state(path), path) for path in candidates]
                unresolved = [item for item in states if item[0]["status"] not in self.MAIN_RETRYABLE_STATUSES | self.MAIN_ACCEPTED_STATUSES]
                selected = unresolved or states
                return sorted(selected, key=lambda item: item[0]["run_attempt_number"])[-1][1]
        raise RuntimeError("Main-experiment attempt is not uniquely identifiable")

    @staticmethod
    def _ordinary_attempt_dirs(run_root: Path) -> list[Path]:
        if not run_root.is_dir():
            return []
        candidates = []
        for path in run_root.glob("attempt_*"):
            try:
                parse_attempt_id(path.name)
            except ResearchProvenanceError:
                continue
            if path.is_dir():
                candidates.append(path)
        return sorted(candidates, key=lambda path: parse_attempt_id(path.name))

    @staticmethod
    def _empty_slot() -> dict:
        return {
            "main_experiment_slot_status": "available",
            "main_experiment_attempts": [],
            "technical_validation_attempts": [],
            "pipeline_test_attempts": [],
        }

    @staticmethod
    def _history_item(state: dict) -> dict:
        details = state.get("status_details") or {}
        return {
            "run_id": state.get("run_id"),
            "attempt_id": state.get("attempt_id"),
            "attempt_key": state.get("attempt_key"),
            "run_attempt_number": state.get("run_attempt_number"),
            "status": state.get("status"),
            "created_at": state.get("created_at"),
            "formal_slot_effect": state.get("formal_slot_effect"),
            "consumes_formal_slot": bool(state.get("consumes_formal_slot", False)),
            "acceptance_evidence_digest": details.get("acceptance_evidence_digest"),
            "qc_publication_ref": details.get("qc_publication_ref"),
            "qc_overall_status": details.get("qc_overall_status"),
            "reversal_pair_id": (state.get("allocation_snapshot") or {}).get(
                "reversal_pair_id"
            ),
            "reversal_role": (state.get("allocation_snapshot") or {}).get(
                "reversal_role"
            ),
            "pair_generation": state.get("pair_generation"),
            # the restart checkpoint skips a terminal attempt
            # that never entered RECORDING (``_last_main_attempt_checkpoint``).
            "recording_started_at": state.get("recording_started_at"),
            # A2: whether the board opened its start
            # window for a failed start (``ProtocolRunManager.start_failure_abort_details``)
            # True / False, or None when nothing recorded it.
            "board_start_window_entered": details.get("board_start_window_entered"),
        }
