"""``ProtocolRunManager`` -- OOP protocol facade for Sprint 1 routes and
continuous logs.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed. Not
split further: ``ProtocolRunManager`` is one class, and a class body is
not divided across files any more than a function's is -- see the split
PR's own non-negotiable rules (same convention used for
``ProtocolConductor``). It is, as a direct consequence, the largest
resulting file in this package.

Two names this file reads (``full_digest_reverification`` and
``impedance_exclusion_reasons``) are monkeypatched directly on the
``eeg.protocols`` package by ``tests/test_routes_pair_state.py``,
``tests/test_continue_readiness.py``, ``tests/test_railing_retry_report_emulator.py``,
``tests/test_pair_state_continue_precheck.py`` and ``tests/test_pair_state_wiring.py`` (via
``monkeypatch.setattr("eeg.protocols.full_digest_reverification"...)`` and
``monkeypatch.setattr("eeg.protocols.impedance_exclusion_reasons"...)``).
Because Python's bare-name lookup inside a function body resolves against
that function's *own* module globals -- not the package's -- this module
reads both names through the live ``eeg.protocols`` package object
(``_protocols.<NAME>``) at their exact call sites, instead of importing a
frozen copy of the name. This mirrors the technique
``eeg/protocol_execution/conductor.py`` already uses for its own
monkeypatched constants (see that file's module docstring).
"""

from __future__ import annotations

import asyncio
import csv
import functools
import json
import logging
import math
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from urllib.parse import urlencode

from eeg.acquisition.io import append_jsonl, atomic_write_json, json_payload_bytes
from eeg.acquisition.sealing import AcquisitionCoreSealer
from eeg.aliasing_sequence import ALIASING_EPOCH_COUNT, ALIASING_HYPOTHESIS, ALIASING_REFRESH_STABILIZATION_S, AliasingSequenceTracker
from eeg.contracts.approval import is_approved
from eeg.contracts.digest_reverification import DigestMismatchError
from eeg.contracts.operator_mode import OperatorModeError, operator_mode_record
from eeg.contracts.purpose import (
    RUN_IDENTITY_PLACEHOLDER,
    PhysicalStartProfile,
    physical_start_profile,
    physical_start_profile_for_session,
)
from eeg.contracts.run_timing import EXPERIMENT1_RUN_TIMING
from eeg.contracts.virtual_clock import resolve_virtual_clock, scaled_duration_s
from eeg.protocols.sd_span import physical_sd_presets
from eeg.protocols.manifest_writer import OrderedManifestWriter
from eeg.impedance_artifacts import IMPEDANCE_BASELINES_CSV, write_impedance_baseline_csv
from eeg.impedance_method_authority import (
    ImpedanceMethodAuthorityError,
    load_active_impedance_method_authority,
    validate_impedance_method_authority,
)
from eeg.mains_frequency_provenance import (
    EPOCHS_FILENAME as MAINS_FREQUENCY_EPOCHS_FILENAME,
    SUMMARY_FILENAME as MAINS_FREQUENCY_SUMMARY_FILENAME,
    MainsFrequencyProvenanceRecorder,
    export_mains_frequency_provenance,
    observation_epoch_context,
)
from eeg.operator_guidance import failed_electrodes_from_impedance
from eeg.pair_state_machine import (
    PairState,
    PairStateMachine,
    PairStateMachineError,
    RunOutcome,
    StopContext,
)
from eeg.phantom_impedance_policy import (
    active_phantom_policy_status,
    applied_phantom_limit,
    normalize_impedance_input_type,
    phase_absolute_max_kohm,
)
from eeg.preregistration_qc import mark_manifest_preregistration_invalid
from eeg.research_provenance import ResearchProvenanceError, is_simple_run_manifest, parse_attempt_id, same_folder
from eeg.sd_card import SD_COMMANDS
from eeg.technical_validation.refresh_settling import METHOD_ID as REFRESH_SETTLING_METHOD_ID

import eeg.protocols as _protocols

from .continuous_writer import ContinuousRunWriter
from .definitions import (
    ADB_STABILIZATION_BUFFER_MS,
    DEFAULT_PROTOCOL_BLOCK_DURATION_S,
    DEFAULT_SD_DURATION,
    DRILL_PROTOCOL_BLOCK_DURATION_S,
    PROTOCOL_KEYS,
    PROTOCOL_REGISTRY,
    PRNG_ALGORITHM,
    TIMING_QC_CSV,
    TIMING_QC_FIELDNAMES,
    TIMING_QC_JOURNAL,
    TIMING_QC_JSON,
    ExperimentProtocol,
    recommended_sd_duration,
)
from .manifest_utils import (
    _deep_update,
    _format_number,
    _json_safe,
    _now,
    _protocol_intervals_from_manifest,
    _sync_manifest_provenance,
    sequence_payload_hash,
)
from .marker_tracker import ProtocolMarkerTracker
from .provenance import RunProvenanceBuilder
from .run_record import ProtocolRun
from .sd_attach import attach_sd_file_to_run
from .sd_campaign_closure import CampaignClosureReader
from .sd_ingest import SDIngestService
from .sd_session_record import write_sd_session_record

logger = logging.getLogger("eeg-vr-emi.protocols")


def _on_event_loop_thread() -> bool:
    """True when an asyncio event loop is running on the calling thread (P7b).

    Any running loop counts, not only the server's: a worker thread that runs
    its own ``asyncio.run`` loop (the synthetic runtime, tests) also has its
    in-Run manifest writes queued without waiting. That is
    safe because the per-Run failure record below, not the calling thread,
    decides what a failed queued write means.
    """

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _sync_write_state(manager) -> threading.local:
    """The per-THREAD depth of synchronous manifest writes.

    Per thread, so a ``stop`` on one thread never makes another thread's
    queued writes synchronous, or the reverse."""

    local = getattr(manager, "_manifest_sync_local", None)
    if local is None:
        local = threading.local()
        manager._manifest_sync_local = local
    return local


#: P7c: the reason code of a start refused because an earlier Run is
#: still active but not recording (its stop never completed). Never retried by a
#: campaign (``eeg.campaign_auto_retry.NEVER_RETRIED_PAUSE_CODES``) the campaign
#: pauses until the operator finalises that Run with Stop.
RUN_STOP_INCOMPLETE_REASON_CODE = "run_stop_incomplete"


#: P7c fix round: active-Run statuses an ordinary stop ends as asked (the Run is
#: still recording, or waits for its post-flight impedance and then ends normally).
_ORDINARY_STOP_STATUSES = frozenset({"recording", "post_impedance_required"})


class RunStopIncompleteError(RuntimeError):
    """P7c: start refused while an earlier Run is active but not recording."""

    reason_code = RUN_STOP_INCOMPLETE_REASON_CODE

    def __init__(self, message: str, *, run_id: str = "") -> None:
        super().__init__(message)
        self.run_id = run_id


def _synchronous_manifest_writes(method):
    """Every manifest write inside ``method`` waits for its own write (P7b).

    ``start()`` and ``stop()`` keep today's error behaviour and order exactly: a
    failed write raises at that call, and every earlier queued write is on disk
    before their first write, the stop-time raw listing and the hashing.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.synchronous_manifest_writes():
            return method(self, *args, **kwargs)

    return wrapper


def _merge_radio_link_recoveries(existing: object, payload: object) -> dict | None:
    """/: compact summary of the radio-link recoveries
    (``eeg.board.BrainFlowManager.recover_radio_link`` records, which carry
    ``kind == "radio_link_recovery"``) found anywhere in an event payload,
    merged into the Run's existing summary. The same record seen in two
    events (same context and detection time) counts once. ``None`` when the
    Run has no recovery at all. The full records stay in the events."""

    found: list[dict] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("kind") == "radio_link_recovery":
                found.append(node)
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(payload)
    recoveries = list((existing or {}).get("recoveries") or []) if isinstance(existing, dict) else []
    seen = {(item.get("context"), item.get("detected_at")) for item in recoveries}
    for record in found:
        key = (record.get("context"), record.get("detected_at"))
        if key in seen:
            continue
        seen.add(key)
        detection = record.get("detection") if isinstance(record.get("detection"), dict) else {}
        recoveries.append({
            "context": record.get("context"),
            "outcome": record.get("outcome"),
            "detected_at": record.get("detected_at"),
            "completed_at": record.get("completed_at"),
            "burst_count": len(record.get("bursts") or []),
            "failure_code": record.get("failure_code"),
            **(
                {"sd_close_outcome": record["sd_close_outcome"]}
                if record.get("sd_close_outcome") else {}
            ),
            # what the close reply that triggered the recovery looked like
            # (silent, or cut off after N bytes) and, once the second `j` was
            # answered, the whole reply sequence.
            **(
                {
                    "reply_shape": detection["reply_shape"],
                    "reply_bytes": int(detection.get("reply_bytes") or 0),
                }
                if detection.get("reply_shape") else {}
            ),
            **{
                field: record[field]
                for field in (
                    "sd_close_reply_shapes",
                    "sd_close_reply_bytes",
                    "reply_sequence_inconsistent_with_firmware_rule",
                )
                if field in record
            },
        })
    if not recoveries:
        return None
    outcomes = {item.get("outcome") for item in recoveries}
    reply_lost = sum(1 for item in recoveries if item.get("sd_close_outcome") == "closed_reply_lost")
    inconsistent = sum(
        1 for item in recoveries if item.get("reply_sequence_inconsistent_with_firmware_rule")
    )
    return {
        # a close whose reply was lost is named here as well (technical trace).
        **({"closed_reply_lost_count": reply_lost} if reply_lost else {}),
        # a close-reply sequence that contradicts the firmware rule.
        **({"reply_sequence_inconsistent_count": inconsistent} if inconsistent else {}),
        "schema_version": "run_radio_link_recoveries.v1",
        "count": len(recoveries),
        "contexts": list(dict.fromkeys(str(item.get("context")) for item in recoveries)),
        "outcome": (
            "failed" if "failed" in outcomes
            else "recovered" if outcomes == {"recovered"}
            else "incomplete"
        ),
        "recoveries": recoveries,
    }


def _hardware_purpose_refusal(purpose: str) -> str:
    """Plain-English refusal for a hardware-source Run whose acquisition
    purpose has no physical board path (OPTION 1)."""

    if purpose == "PIPELINE_TEST":
        return (
            "This Run is a pipeline test (rehearsal), and a pipeline test does not record on "
            "the real EEG board: only a hardware system test (TECHNICAL_VALIDATION) or a Main "
            "Run does. Use the EEG emulator for a rehearsal, or run the pre-run checks for a hardware system test. "
            "Nothing was sent to the EEG board."
        )
    return (
        f"This Run has no recognised acquisition purpose ({purpose or 'none'}), so it cannot "
        "record on the real EEG board: a Run on the real board must be a hardware system test "
        "(TECHNICAL_VALIDATION) or a Main Run. Nothing was sent to the EEG board."
    )



def _t246_method_approved(method_authority, investigator_method_approval, method_id) -> bool:
    """fix round: the impedance method is approved
    for this scan when its authority record is itself approved, or when an
    investigator approval names the scan's method id AND was given for the live
    method record (``candidate_digest`` == live digest), as
    ``eeg.operational_qc.main_run._approval_matches`` requires. Id alone no
    longer suffices."""

    if method_authority is not None and is_approved(method_authority.get("status")):
        return True
    if not investigator_method_approval or investigator_method_approval.get("method_id") != method_id:
        return False
    try:
        live_digest = load_active_impedance_method_authority().get("digest")
    except ImpedanceMethodAuthorityError:
        return False
    return bool(live_digest) and investigator_method_approval.get("candidate_digest") == live_digest


def _t246_with_method_exclusion(exclusion_reasons, summary) -> list:
    """fix round (decision, fail closed) a legacy-method (diagnostic
    only) or scan never passes a baseline, whatever its values."""

    from eeg.impedance_methods import stored_method_refusal_text

    reasons = list(exclusion_reasons)
    refusal = stored_method_refusal_text(summary or {})
    if refusal is not None:
        reasons.append(f"Impedance method: {refusal}")
    return reasons

def stamp_pre_run_checks(manifest: dict, run_config: dict) -> None:
    """Run-check redesign B, phase 6: put the pre-run checks made at this Run's
    own start (``run_config["pre_run_checks"]``, ``eeg.run_start_checks``)
    top-level in the Run's manifest, as a copy. Additive: a Run without a
    non-empty record (rehearsal, or a caller that made none) records nothing."""

    record = run_config.get("pre_run_checks")
    if isinstance(record, dict) and record:
        manifest["pre_run_checks"] = json.loads(json.dumps(record, default=str))


#: D-WALK-1 (PM pm156, Option 2): the one workflow whose own 25 s recording starts on a
#: physical board with no technical-validation attempt record -- Preparation step 3b, the
#: Cyton-Daisy timing check. Its session identity is
#: ``TECHNICAL_VALIDATION:diagnostic:<workflow_id>``; the workflow id must name the open
#: timing-check record in the server's technical-workflow store.
DIAGNOSTIC_TIMING_WORKFLOW_PROFILE = "technical_validation_cyton_daisy_timing.v1"
#: pm235: the separate 10-minute clock-timing INFORMATION recording that follows step 3b.
#: Same rules as the timing check; its workflow id must name an open record in its OWN
#: store (``information_workflow_store``), never the timing-check store.
DIAGNOSTIC_INFORMATION_WORKFLOW_PROFILE = "technical_validation_clock_timing_information.v1"
_DIAGNOSTIC_WORKFLOW_PROFILES = frozenset({
    DIAGNOSTIC_TIMING_WORKFLOW_PROFILE, DIAGNOSTIC_INFORMATION_WORKFLOW_PROFILE,
})
DIAGNOSTIC_IDENTITY_TAG = "diagnostic"
_DIAGNOSTIC_OPEN_STATES = frozenset({"queued", "running"})
_DIAGNOSTIC_NOTHING_SENT = "Nothing was sent to the EEG board."


def _diagnostic_workflow_id(run_config: dict) -> str:
    """The timing-check workflow id ``start`` stored for this Run, or ``""``."""

    session = run_config.get("diagnostic_session")
    if not isinstance(session, dict):
        return ""
    if session.get("workflow_profile") not in _DIAGNOSTIC_WORKFLOW_PROFILES:
        return ""
    return str(session.get("workflow_id") or "").strip()


class ProtocolRunManager:
    """
    OOP protocol facade for Sprint 1 routes and continuous logs.

    This manager orchestrates the lifecycle of a protocol run, from
    initialization and SD card trigger commands to sequence planning,
    continuous recording, and termination.
    """

    # Engineering staleness bound for `_pending_preflight_record` -- not a QC threshold. See
    # `consume_pending_preflight_record`.
    PENDING_PREFLIGHT_RECORD_MAX_AGE_S = 600.0

    _SD_OPERATOR_FILE_STATES = {
        "not_acknowledged": "not acknowledged",
        "file_open_acknowledged": "file open acknowledged",
        "closed_import_pending": "closed — import pending",
        "content_verified": "content verified",
    }

    @classmethod
    def _sd_operator_file_state(cls, state: str) -> dict:
        """Return one explicit, UI-ready per-Run SD-file lifecycle state."""

        if state not in cls._SD_OPERATOR_FILE_STATES:
            raise ValueError(f"Unknown SD operator file state {state!r}")
        return {
            "state": state,
            "label": cls._SD_OPERATOR_FILE_STATES[state],
            "file_open_acknowledged": state == "file_open_acknowledged",
            "closed_import_pending": state == "closed_import_pending",
            "content_verified": state == "content_verified",
        }

    def _record_physical_sd_close(
        self, board_manager, *, attempt_identity: str, technical_session_identity: str = ""
    ) -> bool:
        """Copy this Run's confirmed board close into its durable SD record.

        A session binds by the identity its own purpose profile names (Main: the
        formal attempt identity; technical-validation: its own technical
        session identity, never a formal one).
        """

        if getattr(board_manager, "source_mode", None) != "hardware":
            return False
        session = dict(getattr(board_manager, "physical_sd_session", {}) or {})
        profile = physical_start_profile_for_session(session)
        identity = {
            "attempt_identity": attempt_identity,
            "technical_session_identity": technical_session_identity,
        }[profile.close_identity_argument]
        bound = bool(identity and session.get(profile.identity_field) == identity)
        if not (
            bound
            and session.get("open_state") == "closed_awaiting_sd"
            and session.get("final_state") == "awaiting_sd"
        ):
            return False
        self._manifest["sd_card"].update({
            "status": "awaiting_sd",
            "open_state": "closed_awaiting_sd",
            "sd_close_confirmed": session.get("sd_close_confirmed"),
            **(
                {"sd_close_outcome": session["sd_close_outcome"]}
                if session.get("sd_close_outcome") else {}
            ),
            "operator_file_state": self._sd_operator_file_state(
                "closed_import_pending"
            ),
        })
        return True

    def __init__(
        self,
        *,
        base_dir: Path = Path("data"),
        definitions: Optional[dict[str, ExperimentProtocol]] = None,
        sd_ingest: Optional[SDIngestService] = None,
        provenance_builder: Optional[RunProvenanceBuilder] = None,
        allocation_runtime=None,
        attempt_registry=None,
        purpose_controller=None,
        manifest_writer: Optional[OrderedManifestWriter] = None,
    ) -> None:
        """
        Initializes the ProtocolRunManager.

        Parameters
        ----------
        base_dir: Path, optional
            The root directory for saving data, by default Path("data").
        definitions: dict[str, ExperimentProtocol], optional
            A registry of available protocols, by default PROTOCOL_REGISTRY.
        sd_ingest: SDIngestService, optional
            Service for handling SD card recordings, by default a new SDIngestService.
        provenance_builder: RunProvenanceBuilder, optional
            Builder for run metadata, by default a new RunProvenanceBuilder.
        manifest_writer: OrderedManifestWriter, optional
            P7b: when given, in-Run rewrites of ``protocol_runtime.json``
            made on the event loop are encoded there and written by this one
            ordered writer thread (``_write_manifest``). None (the default)
            writes synchronously, as before.
        """
        self.base_dir = Path(base_dir)
        self.definitions = definitions or PROTOCOL_REGISTRY
        self.sd_ingest = sd_ingest or SDIngestService()
        self.marker_tracker = ProtocolMarkerTracker()
        self.provenance_builder = provenance_builder or RunProvenanceBuilder()
        self.allocation_runtime = allocation_runtime
        self.attempt_registry = attempt_registry
        # pm622: a resume re-verification outcome computed off the loop, consumed by the next Continue only.
        self._resume_reverification_given: dict | Exception | None = None
        self.purpose_controller = purpose_controller
        # M1 item 4: returns {quest_serial, quest_build, source}; None = no headset wiring.
        self.headset_identity_provider: Optional[Callable[[], dict]] = None
        # D-WALK-1: the server's technical-workflow store (wired by AppState). A
        # timing-check diagnostic start is refused unless its workflow id names an
        # open timing-check record here; None refuses every diagnostic start.
        self.technical_workflow_store = None
        # pm235: the clock-timing information recording's own store (wired by AppState);
        # None refuses every information-recording start.
        self.information_workflow_store = None
        self.active_run: Optional[ProtocolRun] = None
        self._writer: Optional[ContinuousRunWriter] = None
        self._mains_frequency_recorder: Optional[MainsFrequencyProvenanceRecorder] = None
        self._manifest: dict = {}
        self._simple_raw_inventory_finalized = False
        # deferred_manifest_write: span depth and whether a write was skipped.
        self._manifest_write_defer_depth = 0
        self._manifest_write_defer_thread: Optional[int] = None
        self._manifest_write_pending = False
        # record_manifest_event_held: an event is in memory but not on disk yet.
        self._manifest_held_write_pending = False
        # P7b: the ordered writer thread, and the depth of start/stop calls
        # in which every manifest write is synchronous (waits for its own write).
        self.manifest_writer = manifest_writer
        self._manifest_sync_local = threading.local()
        # P7b fix round (eeg) a queued write of THIS Run's manifest that
        # failed on the writer thread (KeptFailure), held until stop ends
        # the Run aborted. Per Run: cleared at start and at the end of stop.
        self._run_manifest_write_failure = None
        # P7c: the active Run's stop that raised after setting its
        # status (run id, error, the status/reason it carried), until a later
        # stop finalises that Run aborted. start is refused meanwhile.
        self._incomplete_stop: Optional[dict] = None
        # P7c fix round: the Run whose raw inventory stop recorded (write-once from then).
        self._raw_inventory_run_id: Optional[str] = None
        self.integrity_failure_callback = None
        self.core_sealer = AcquisitionCoreSealer()
        # the pair state machine and digest
        # re-verification, wired into the live acquisition path. This
        # instance is driven in "push mode" -- see
        # eeg.pair_state_machine.PairStateMachine.enter_run_collection /
        # report_run_outcome -- by ProtocolConductor (pre-flight impedance
        # success) and by EEGStreamService's stream-loss watchdog
        # (eeg/app_runtime.py), not by PairStateMachine.run_pair's own
        # pull-mode loop. precheck_fn/run_fn/postcheck_fn are therefore
        # never called and are simply not implemented in this instance.
        self.pair_state_machine = self._new_pair_state_machine()
        # 1: the signed pre-flight record a
        # passed Continue resume check produced, awaiting the next start
        # for this pair -- see cache_resume_preflight_record/
        # consume_pending_preflight_record below.
        self._pending_preflight_record: Optional[dict] = None

    def _new_pair_state_machine(self) -> PairStateMachine:
        def _pull_mode_unsupported(*_args, **_kwargs):
            raise PairStateMachineError(
                "run_pair() pull-mode driving is not used by the live "
                "watchdog-driven integration (D-16 tranche 2, item 60a) -- "
                "see PairStateMachine.enter_run_collection()/"
                "report_run_outcome()"
            )

        return PairStateMachine(
            precheck_fn=_pull_mode_unsupported,
            run_fn=_pull_mode_unsupported,
            postcheck_fn=_pull_mode_unsupported,
            digest_reverify_fn=self._digest_reverify_for_pair_resume,
            on_stream_loss=self._record_pair_state_stop,
        )

    def _pair_state_session_log(self, entry_type: str, payload: dict) -> None:
        """Durable, session-level (not per-run) log for pair-state events
        that must survive independently of whichever run manifest happens
        to be current or absent -- e.g. `continue_after_pair_stop` always
        runs after the failed run's own `stop` has already cleared
        `active_run`, so `record_manifest_event` either lands on the
        wrong (already-sealed/aborted) run's manifest or, on the
        simple-manifest path, is silently dropped by `_write_manifest`'s
        `active_run is None and _simple_raw_inventory_finalized` early
        return. Written under the same
        `ResearchProvenanceStore` root the digest re-verification itself
        reads, not under any one run's directory.
        """
        store = getattr(self.attempt_registry, "provenance", None)
        if store is None:
            logger.error(
                "Could not durably record pair-state session event %s -- no "
                "ResearchProvenanceStore is wired",
                entry_type,
            )
            return
        try:
            append_jsonl(
                Path(store.root) / "pair_state_session_log.jsonl",
                _json_safe({"type": entry_type, "local_time": _now(), **payload}),
            )
        except Exception:
            logger.exception(
                "Could not durably record pair-state session event %s", entry_type
            )

    def _digest_reverify_for_pair_resume(self) -> None:
        """The `Stopped -> Continue` scheduled full re-verification.

        Called by `PairStateMachine.continue_` before Run collection may
        resume (plan S4). Raises `DigestMismatchError` on the first mismatch
        found -- never swallowed here, the hard-stop rule; the
        caller (`continue_after_pair_stop`) lets it propagate.

the mismatch itself -- the single most
        consequential event on this path, latching the session `invalid` --
        used to write NOTHING durable (only a passing reverification logged
        anything). A mismatch now writes its own
        ``digest_reverification_resume_mismatch`` session-log entry, with
        the run/attempt/check/reason `DigestMismatchError` itself carries,
        before re-raising -- the exception still propagates unchanged.
        """
        outcome = getattr(self, "_resume_reverification_given", None)
        self._resume_reverification_given = None
        if outcome is None:
            outcome = self.resume_reverification_outcome()
        if isinstance(outcome, BaseException):
            if isinstance(outcome, DigestMismatchError):
                self._pair_state_session_log(
                    "digest_reverification_resume_mismatch", outcome.to_dict()
                )
            raise outcome
        self._pair_state_session_log("digest_reverification_resume", outcome)

    def resume_reverification_outcome(self) -> dict | Exception:
        """pm622: the read half of the resume re-verification -- the full ``resume`` pass
        (``full_digest_reverification``, with its one recorded re-read after a read error) -- returned, never
        raised: its result dict (any ``read_error_retries`` evidence included) or the exception it raised.
        It reads files and writes nothing, so it may run on a worker thread; the decision, the session log and
        the ``invalid`` latch are ``continue_after_pair_stop(reverification_outcome=...)``'s, on the caller's
        thread, exactly as when the pass runs inline."""

        store = getattr(self.attempt_registry, "provenance", None)
        if store is None:
            return DigestMismatchError(
                run_id="unknown",
                attempt_id="unknown",
                check="provenance_store_available",
                reason="No ResearchProvenanceStore is wired (attempt_registry.provenance is None)",
            )
        try:
            return _protocols.full_digest_reverification(store, checkpoint="resume")
        except Exception as exc:  # noqa: BLE001 - returned to the deciding thread, re-raised there unchanged
            return exc

    def _record_pair_state_stop(self, stop_context: StopContext) -> None:
        """PairStateMachine.on_stream_loss hook: persist stop fields (plan S4).

        Runs synchronously inside `report_run_outcome`, while the Run that
        just lost its stream is still `active_run`. This must land before
        `ProtocolRunManager.stop` clears `active_run` -- once that
        happens, `record_manifest_event`/`_write_manifest` either write to
        the wrong run's manifest or silently no-op (see
        `_pair_state_session_log`'s docstring;).
        On the phase7A1 simple-manifest path this manifest *is*
        `raw/host_events/protocol_runtime.json`, which `record_raw_files`
        checksums during `stop` (:3479ish) -- landing before that call is
        what keeps these fields inside the checksummed record, not any
        claim about a sealed digest (`run_manifest.json` itself is excluded
        from the acquisition-core seal, `eeg/acquisition/sealing.py:54`).
        """
        if self.active_run is None:
            logger.error(
                "Pair state stop context lost: no active run to record it "
                "against (reason_code=%s)",
                stop_context.reason_code,
            )
            return
        context = stop_context.to_dict()
        if context.get("reason_code") in ("stream_loss", "link_loss"):
            # use the watchdog's own detection reading
            # (threaded through via `detail`), not this StopContext's own
            # wall-clock `_clock` timestamp -- both would otherwise share
            # the `stream_loss_detected_at` name across two clock domains.
            self._manifest["stream_loss_detected_at"] = (context.get("detail") or {}).get(
                "detected_at"
            )
        # a display-only field for now, not tied to the
        # provenance store's own pair-generation "superseded" state
        # (eeg/research_provenance.py) -- that integration is 60b/60c
        # territory, not built here.
        self._manifest["supersession_reason"] = context.get("reason_code")
        self._manifest["pair_state_stop_context"] = context
        self._write_manifest()

    def continue_after_pair_stop(
        self,
        *,
        precheck_fn: Optional[Callable[[int], bool]] = None,
        reverification_outcome: dict | Exception | None = None,
    ) -> dict:
        """Operator "Continue": resume at the failed pair after re-verification.

        A `DigestMismatchError` from the scheduled re-verification is a hard
        stop -- this method does not catch it; the pair state machine is
        latched `invalid` by `PairStateMachine.continue_` itself and the
        exception propagates to the caller.

        Item 63 (this slice) pass ``precheck_fn`` to also
        re-run the automatic impedance pre-check (<=3 attempts,
        `PairStateMachine.continue_with_precheck`) before Run collection
        may resume, exactly the retry loop "Known limitations"
        flagged as deliberately not built there ("real behavioural change
... needs its own dispatch/review, not folded in here"). Omitting
        ``precheck_fn`` keeps the behaviour (resume straight to
        Pre-check, no probe) for any caller that does not want the probe --
        e.g. a test exercising digest re-verification alone.

        `eeg/routes_pair_state.py`'s `POST /api/protocols/pair-state/continue`
        is the HTTP route that calls this with a real ``precheck_fn`` wired
        to `AppProtocolRuntime.run_preflight_impedance` -- see that module
        for the operator-warning-ack gate this method itself does
        not enforce (that is a route-level, not a state-machine-level,
        concern).

        pm622: ``reverification_outcome`` is a ``resume_reverification_outcome()`` already computed (on a
        worker, so the full pass does not hold the event loop). The re-verification step of this Continue then
        consumes it instead of reading the files again: a result dict is logged as ``digest_reverification_resume``
        (its retry evidence included); an exception is re-raised inside ``PairStateMachine.continue_``, so the
        ``invalid`` latch and the ``digest_reverification_resume_mismatch`` entry happen at the same point as
        before. Omitted, the pass runs here, inline.
        """
        self._resume_reverification_given = reverification_outcome
        try:
            if precheck_fn is None:
                new_state = self.pair_state_machine.continue_()
                return {"pair_state": new_state.value}
            new_state = self.pair_state_machine.continue_with_precheck(precheck_fn)
        finally:
            self._resume_reverification_given = None
        self._pair_state_session_log(
            "pair_state_continue_precheck",
            {
                "result_state": new_state.value,
                "precheck_attempts": self.pair_state_machine.precheck_attempts,
            },
        )
        return {
            "pair_state": new_state.value,
            "precheck_attempts": self.pair_state_machine.precheck_attempts,
        }

    def pause_pair_state(self) -> dict:
        """Operator "Pause": suspend the pair state machine
        whichever mid-pair state it is currently in (Pre-check, Run
        collection, Post-check or Immediate pair retry -- the same states
        `PairStateMachine.pause` itself accepts; Stopped/Paired-complete
        are rejected there, not re-validated here).

        This is a state-machine bookkeeping call only -- it does not stop
        an in-flight Run's acquisition loop; a caller pausing mid-Run still
        needs its own `ProtocolConductor.stop`/equivalent to actually halt
        hardware I/O. `eeg/routes_pair_state.py` documents that ordering for
        the HTTP route.

a pending signed pre-flight record from a
        since-superseded Continue is discarded here too, not only on
        Restart (`restart_pair_state` already did this) -- otherwise a
        Pause/Continue cycle could carry a stale passed pre-flight
        across into the next `start` within the 600 s cache window.
        """
        prior_state = self.pair_state_machine.state
        new_state = self.pair_state_machine.pause()
        self._pending_preflight_record = None
        # an operator Pause ends
        # boundary-scan sharing (INVALIDATION_EVENTS "pause") -- a
        # scan taken before a pause is not offered as the next Run's
        # pre-scan without a fresh measurement, matching what sibling
        # fix does for ProtocolConductor.stop's "abort" path below.
        #
        # Deferred import: same circular-import concern documented on
        # resolve_boundary_contact_block (eeg.protocol_execution's package
        # __init__ imports from eeg.protocols, this module's own package).
        from eeg.protocol_execution import boundary_contact

        #  second (MINOR) this call sits
        # after pair_state_machine.pause has already transitioned state
        # above. boundary_contact.invalidate fails CLOSED on a corrupt/
        # unreadable schedule state file
        # that must not leave pair state paused with the
        # exception propagating out of an operator Pause action. Record the
        # read failure to the session log (surfacing it, per the fail-
        # closed convention this area uses) rather than letting it raise
        # here; the same corrupt file is independently caught, fail-closed,
        # by the next Run's own pre-phase read of it.
        try:
            boundary_contact.invalidate(self.base_dir, reason="pause")
        except boundary_contact.BoundaryContactStateError as exc:
            self._pair_state_session_log(
                "boundary_contact_invalidate_failed", {"reason": "pause", "error": str(exc)}
            )
        self._pair_state_session_log("pair_state_pause", {"from_state": prior_state.value})
        return {"pair_state": new_state.value}

    def restart_pair_state(self) -> dict:
        """Operator "Restart": resets to a fresh Pre-check from Stopped/Paused.

this does **not** yet implement.5's
        multi-step confirmation guard, and does not mark the prior session
        incomplete in the durable attempt-registry ledger the way plan S3's
        "guarded whole-session restart" describes -- `_pair_state_session_log`
        below records that a restart happened (session-level, durable) as a
        partial substitute, but is not the attempt-registry integration
         calls. Full guard/ledger-marking is left to a
        later slice; do not read this method name as providing either yet.
        """
        prior_state = self.pair_state_machine.state
        new_state = self.pair_state_machine.restart()
        # A Restart discards the failed pair's resume path (docstring
        # above) -- any pending signed pre-flight record from a since-
        # superseded Continue must not survive into the fresh session.
        self._pending_preflight_record = None
        self._pair_state_session_log(
            "pair_state_restart", {"from_state": prior_state.value}
        )
        return {"pair_state": new_state.value}

    def list_protocols(self) -> list[dict]:
        """
        Returns a dictionary representation of all registered protocols.

        Returns
        -------
        list[dict]
            A list of serialized protocol definitions.
        """
        values = [self.definitions[key].to_dict() for key in PROTOCOL_KEYS]
        provider = getattr(self, "approved_stabilization_provider", None)
        approved = provider() if callable(provider) else None
        stabilization_s = (
            float(approved) if approved is not None
            else float(ALIASING_REFRESH_STABILIZATION_S)
        )
        for value in values:
            if value.get("hypothesis_name") != ALIASING_HYPOTHESIS:
                continue
            config = {"refresh_stabilization_s": stabilization_s}
            protocol = self.definitions[ALIASING_HYPOTHESIS]
            recommendation = recommended_sd_duration(protocol, config)
            boundaries = int(value.get("inter_epoch_stabilization_count") or 0)
            value.update(
                refresh_reset_buffer_s=stabilization_s,
                planned_reset_duration_s=round(boundaries * stabilization_s, 3),
                estimated_duration_s=recommendation["estimated_duration_s"],
                recommended_sd_duration=recommendation["duration"],
                recommended_sd_duration_label=recommendation["label"],
                physical_sd_presets=physical_sd_presets(),
                recommended_sd_duration_reason=recommendation["reason"],
                refresh_stabilization_approval_status=(
                    "approved" if approved is not None else "candidate_default_not_approved"
                ),
            )
        return values

    def get_protocol(self, hypothesis_name: str) -> ExperimentProtocol:
        """
        Retrieves a protocol definition by its hypothesis name.

        Parameters
        ----------
        hypothesis_name : str
            The identifier of the protocol.

        Returns
        -------
        ExperimentProtocol
            The matching protocol definition.

        Raises
        ------
        ValueError
            If the requested hypothesis name is not in the registry.
        """
        try:
            return self.definitions[hypothesis_name]
        except KeyError as exc:
            raise ValueError(f"Unknown protocol '{hypothesis_name}'") from exc

    def lingering_run_refusal(self) -> Optional[dict]:
        """P7c: why a new Run may not start now, or None.

        A Run whose stop raised after setting its status stays the active Run
        but no longer records (a stop that completes always clears ``active_run``,
        so "active and not recording" means its stop never completed). Starting
        another Run then would silently replace it and its attempt would never
        reach a final state. The operator finalises it with Stop first
        (:meth:`stop`, which ends it aborted with its own reason recorded).
        A RECORDING Run is not covered here: it is refused as before.

        ``error``/``message`` are plain operator text (no internal names or ids);
        ``run_id``, ``run_status`` and ``technical_detail`` carry the internals.
        """

        run = self.active_run
        if run is None or getattr(run, "status", None) == "recording":
            return None
        run_id = str(getattr(run, "run_id", "") or "")
        status = str(getattr(run, "status", "") or "unknown")
        record = getattr(self, "_incomplete_stop", None)
        if record is not None and record.get("run_id") != run_id:
            record = None
        failed_stops = int((record or {}).get("failed_stops") or 0)
        if failed_stops >= 2:
            message = (
                "The previous Run has not finished stopping, so a new Run cannot start. "
                f"Stop was pressed again but could not finish either ({record.get('last_plain')}). "
                "Restart the server. If this message comes back, stop here and note the time; "
                "everything recorded so far is kept."
            )
        elif failed_stops == 1:
            message = (
                "The previous Run has not finished stopping, so a new Run cannot start. "
                f"Its stop could not finish ({record.get('last_plain')}). "
                "Press Stop to end it as aborted (its recorded data are kept), then start again."
            )
        else:
            message = (
                "The previous Run stopped recording but was never stopped, so a new Run cannot "
                "start. Press Stop to end it as aborted (its recorded data are kept), then start again."
            )
        return {
            "reason_code": RUN_STOP_INCOMPLETE_REASON_CODE,
            "error": message,
            "message": message,
            "run_id": run_id,
            "run_status": status,
            "failed_stops": failed_stops,
            "technical_detail": (
                {"first_error": record.get("error"), "latest_error": record.get("last_error")}
                if record is not None else None
            ),
        }

    def _refuse_start_while_a_run_lingers(self) -> None:
        """P7c: raise :class:`RunStopIncompleteError` when :meth:`lingering_run_refusal` says so."""

        refusal = self.lingering_run_refusal()
        if refusal is not None:
            raise RunStopIncompleteError(refusal["error"], run_id=refusal["run_id"])

    @staticmethod
    def _plain_stop_error(exc: BaseException) -> str:
        """The stop failure in plain words for the operator (the exception stays in the logs)."""

        errno_value = getattr(exc, "errno", None)
        text = str(exc).lower()
        if errno_value == 28 or "no space left" in text:
            return "the disk is full"
        if errno_value == 5 or "i/o error" in text:
            return "the disk could not be read or written"
        if isinstance(exc, OSError) or "write-once raw file changed" in text:
            return "a file of the Run could not be written"
        return "an unexpected internal error"

    def _lingering_stop_reason(self, record: dict, abort_reason: Optional[str]) -> str:
        """The finalised Run's own abort reason: what its failed stop carried, why that
        stop did not complete (first and latest error), and the stop that finalised it."""

        parts: list[str] = []
        own = record.get("abort_reason")
        if own:
            parts.append(str(own))
        detail = str(record["error"])
        if record.get("last_error") and record.get("last_error") != record["error"]:
            detail = f"{detail}; latest: {record['last_error']}"
        parts.append(
            f"{RUN_STOP_INCOMPLETE_REASON_CODE}: the earlier stop of this Run did not complete "
            f"({detail})"
        )
        if abort_reason and str(abort_reason) not in parts:
            parts.append(f"finalised by: {abort_reason}")
        else:
            parts.append("finalised by a later Stop")
        return "; ".join(parts)

    def _note_failed_stop(self, run, exc: BaseException, record: Optional[dict], attempted: dict) -> None:
        """Record (or update) the active Run's stop that raised; the latest error is kept too."""

        error = f"{type(exc).__name__}: {exc}"
        # The failure that started it (e.g. the disk-full write behind a failed
        # error-branch transition) is named too, and decides the plain words.
        chain, cause = [], exc.__context__
        while cause is not None and len(chain) < 3:
            chain.append(cause)
            cause = cause.__context__
        if chain:
            error += "".join(f" [after {type(c).__name__}: {c}]" for c in chain)
        plain_from = next((c for c in [exc, *chain] if isinstance(c, OSError)), exc)
        plain = self._plain_stop_error(plain_from)
        inventoried = bool(
            getattr(self, "_simple_raw_inventory_finalized", False)
            and getattr(self, "_raw_inventory_run_id", None) == getattr(run, "run_id", None)
        )
        if record is None:
            self._incomplete_stop = {
                "run_id": getattr(run, "run_id", None),
                "error": error,
                "plain": plain,
                "last_error": error,
                "last_plain": plain,
                "status": attempted["status"],
                "abort_reason": attempted["abort_reason"],
                "failed_stops": 1,
                "raw_inventory_recorded": inventoried,
            }
        else:
            record["failed_stops"] = int(record.get("failed_stops") or 1) + 1
            record["last_error"] = error
            record["last_plain"] = plain
            record["raw_inventory_recorded"] = bool(record.get("raw_inventory_recorded") or inventoried)
        logger.error("Run %s: stop did not complete: %s", getattr(run, "run_id", None), error)

    def _finalise_after_raw_inventory(self, board_manager, run, abort_reason: str) -> dict:
        """finalise a lingering Run whose raw inventory is already recorded.

        ``raw/host_events/protocol_runtime.json`` is hashed and write-once once the
        inventory exists, so it is NOT rewritten: the Run's final state and its own
        reason go to the attempt's provenance (``status_details``) and to a separate,
        non-inventoried derived record. Digests stay correct."""

        run.status = "aborted"
        run.stopped_at = getattr(run, "stopped_at", None) or _now()
        run.abort_reason = abort_reason
        self._manifest["status"] = "aborted"  # in memory only: the inventoried file stays as hashed
        self._manifest["abort_reason"] = abort_reason
        record = dict(getattr(self, "_incomplete_stop", None) or {})
        try:
            (run.run_dir / "derived").mkdir(parents=True, exist_ok=True)
            atomic_write_json(
                run.run_dir / "derived" / "run_stop_finalisation.json",
                {
                    "schema_version": "run_stop_finalisation.v1",
                    "run_id": run.run_id,
                    "status": "aborted",
                    "abort_reason": abort_reason,
                    "first_stop_error": record.get("error"),
                    "latest_stop_error": record.get("last_error"),
                    "failed_stops": record.get("failed_stops"),
                    "raw_inventory_rewritten": False,
                    "finalised_at": _now(),
                },
                canonical=True,
            )
        except OSError as exc:  # the provenance transition below still records the reason
            logger.error("Could not write the Run stop finalisation record: %s", exc)
        attempt = run.config.get("phase7a1_attempt") or {}
        if attempt and self.attempt_registry is not None:
            try:
                self.attempt_registry.transition(run.run_dir, "ABORTED", abort_reason=abort_reason)
            finally:
                if self.purpose_controller is not None:
                    self.purpose_controller.finish_attempt(run.run_id)
        if self._writer is not None:
            self._writer.close()
        if self._mains_frequency_recorder is not None:
            self._mains_frequency_recorder.close()
        self.active_run = None
        self._writer = None
        self._mains_frequency_recorder = None
        self._write_sd_session_record_best_effort(run.run_dir)
        result = {
            **run.to_dict(),
            "sd_ingest": {
                "status": "skipped",
                "reason": "Run ended aborted after a stop that did not complete; its raw files were already inventoried.",
            },
        }
        if isinstance(self._manifest.get("files"), dict):
            result["files"] = dict(self._manifest["files"])
        return result

    @_synchronous_manifest_writes
    def start(
        self,
        hypothesis_name: str,
        *,
        board_manager,
        config: Optional[dict] = None,
        headset_identity: Optional[dict] = None,
        diagnostic_session: Optional[dict] = None,
    ) -> dict:
        """
        Initializes and starts a new experimental run.

        Parameters
        ----------
        hypothesis_name : str
            The protocol to run.
        board_manager : object
            The hardware manager controlling the EEG board.
        config : dict, optional
            Run-specific overrides and configuration.
        headset_identity : dict, optional
            The headset identity snapshot read BEFORE this call (F2, eeg-review
            of PR #745): the live start route reads it off the loop and outside
            the board's stream claim and locks, which ``run_start_off_the_loop``
            holds around this call. ``None`` falls back to
            ``headset_identity_provider`` (a direct caller holding no locks).
        diagnostic_session : dict, optional
            KEYWORD-ONLY, passed ONLY by the Cyton-Daisy timing collector
            (D-WALK-1, PM pm156): ``{"workflow_profile":
            "technical_validation_cyton_daisy_timing.v1", "workflow_id": ...}``.
            ``start`` validates it against the open timing-check record and
            stores it in the Run's config itself; a copy arriving inside
            ``config`` is dropped. It lets that one technical-validation Run
            start on a physical board without an attempt record, under the
            session identity ``TECHNICAL_VALIDATION:diagnostic:<workflow_id>``.

        Returns
        -------
        dict
            A status dictionary representing the initialized run state.

        Raises
        ------
        RuntimeError
            If a run is already active.
        """
        if bool(getattr(board_manager, "_impedance_running", False)):
            raise RuntimeError("Protocol acquisition is blocked during an impedance transaction")
        # defence in depth behind the route guard.
        from eeg.board import diagnostics_capture_busy_reason

        diagnostics_busy = diagnostics_capture_busy_reason(board_manager)
        if diagnostics_busy is not None:
            raise RuntimeError(f"{diagnostics_busy} -- a Run cannot start until it finishes")
        ensure_acquisition_allowed = getattr(board_manager, "ensure_acquisition_allowed", None)
        if callable(ensure_acquisition_allowed):
            ensure_acquisition_allowed()
        if self.active_run is not None and self.active_run.status == "recording":
            raise RuntimeError("A protocol run is already active")
        # --- P7c lingering Run refusal: insertion only ---
        # An earlier Run that is active but not recording (its stop never
        # completed) is never silently replaced: refused until Stop finalises it.
        self._refuse_start_while_a_run_lingers()
        # --- end P7c lingering Run refusal ---
        if self.pair_state_machine.state in (PairState.STOPPED, PairState.PAUSED):
            # Stopped/Paused only ever resolves through an
            # explicit operator Continue (continue_after_pair_stop, which
            # runs the digest re-verification first) or Restart
            # (restart_pair_state) -- never a silent next start "as if
            # nothing happened" (plan S5).
            raise PairStateMachineError(
                "Cannot start a new Run while the pair state machine is "
                f"{self.pair_state_machine.state.value} -- call "
                "continue_after_pair_stop() or restart_pair_state() first"
            )

        protocol = self.get_protocol(hypothesis_name)
        run_config = dict(config or {})
        # --- D-WALK-1 diagnostic session: insertion only ---
        # Only the keyword can carry a diagnostic session; a copy in config (any
        # route, service or campaign) is dropped, never honoured.
        run_config.pop("diagnostic_session", None)
        if diagnostic_session is not None:
            run_config["diagnostic_session"] = self._validated_diagnostic_session(
                diagnostic_session, run_config
            )
        # --- end D-WALK-1 diagnostic session ---

        # operator_mode is a design-authority
        # parameter (eeg.contracts.operator_mode) -- "live" (unchanged
        # default; a human operator supplies every ack) or "synthetic" (a
        # headless campaign auto-satisfies operator-ack semantics and every
        # manifest this run produces carries an unmistakable emulated-data
        # marker). operator_mode_record is the one place the
        # mode and its auto_operator_ack/emulated_data/marker triple are
        # paired -- a caller cannot request a mismatched combination.
        try:
            operator_mode = operator_mode_record(run_config.get("operator_mode"))
        except OperatorModeError as exc:
            raise ValueError(f"Invalid operator_mode: {exc}") from exc
        if (
            operator_mode.emulated_data
            and run_config.get("scientific_purpose") == "MAIN_EXPERIMENT"
        ):
            # Hard stop, never silent: Main collection must never run under
            # synthetic auto-ack semantics, regardless of how operator_mode
            # was set on the incoming config. Main is unauthorised in any
            # case (CLAUDE.md Sec 2 rule 4) -- this is a second, independent
            # guard specific to this contract, not a substitute for that.
            raise RuntimeError(
                "operator_mode=synthetic cannot be combined with "
                "scientific_purpose=MAIN_EXPERIMENT -- Main collection must "
                "always run under real operator acknowledgement"
            )
        run_config["operator_mode"] = operator_mode.to_dict()
        run_config.setdefault("adb_stabilization_ms", ADB_STABILIZATION_BUFFER_MS)

        # AUD15-08(c): the live Start path (eeg/protocol_start_service.py)
        # sets require_config_fingerprint=True and always threads a
        # config_fingerprint (from the frozen Arm session manifest, or
        # freshly from eeg.study_config.fingerprint when none is frozen
        # yet); reaching here with neither means that caller's own
        # fail-closed guard was bypassed. Checked here, before any run
        # side-effects (directories, writer, active_run) are created, so a
        # refusal leaves no partial run behind -- callers that have not yet
        # frozen an Arm session (e.g. eeg/testing/synthetic_runtime.py's
        # intentionally-optional threading) never set
        # require_config_fingerprint and are unaffected.
        if run_config.get("require_config_fingerprint") and not run_config.get(
            "config_fingerprint"
        ):
            raise ValueError(
                "config_fingerprint is required for this Run "
                "(require_config_fingerprint=True) but was not supplied -- "
                "refusing to start a Run whose manifest would have no "
                "config_fingerprint (AUD15-08(c))."
            )
        main_approved_refresh_stabilization_s = None
        if (
            protocol.hypothesis_name == ALIASING_HYPOTHESIS
            and run_config.get("scientific_purpose") == "MAIN_EXPERIMENT"
        ):
            frozen_authorities = (
                (run_config.get("purpose_snapshot") or {}).get(
                    "operational_authorities"
                )
                or {}
            )
            approved = frozen_authorities.get("approved_refresh_stabilization_s")
            if (
                approved is None
                or frozen_authorities.get("refresh_settling_method_id")
                != REFRESH_SETTLING_METHOD_ID
            ):
                raise RuntimeError(
                    "Main Experiment current-method refresh-settling approval is absent"
                )
            main_approved_refresh_stabilization_s = float(approved)
        
        # For the ALIASING hypothesis, request the next pre-planned sequence 
        if protocol.hypothesis_name == ALIASING_HYPOTHESIS and run_config.get("phase7a1_attempt"):
            allocation = run_config.get("frozen_allocation") or {}
            sequence = list(allocation.get("flat_sequence") or [])
            permutations = allocation.get("permutation_order") or []
            if len(sequence) != ALIASING_EPOCH_COUNT or len(permutations) != 24:
                raise ValueError("Phase 7A1 execution requires one complete frozen allocation slot")
            run_config.pop("prng_seed", None)
            run_config.update({
                "aliasing_sequence": {
                    "run_number": int(allocation["run_number"]),
                    "type": "Frozen Experiment 1 Allocation",
                    "method": "Frozen allocation stored-sequence authority",
                    "base_seed": str(allocation.get("assigned_seed") or ""),
                    "sequence": sequence,
                    "permutation_order": permutations,
                    "block_duration_s": float(
                        run_config.get("block_duration_s") or DEFAULT_PROTOCOL_BLOCK_DURATION_S
                    ),
                    "stabilization_s": float(
                        run_config.get("refresh_stabilization_s")
                        or ALIASING_REFRESH_STABILIZATION_S
                    ),
                    "generated_at": "",
                    "notes": ["Stored allocation sequence is authoritative; seed is provenance only."],
                },
                "aliasing_sequence_method": "Frozen allocation stored-sequence authority",
                "aliasing_sequence_type": "Frozen Experiment 1 Allocation",
                "aliasing_sequence_run_number": int(allocation["run_number"]),
                "aliasing_sequence_seed": str(allocation.get("assigned_seed") or ""),
                "presentation_order_method": "Frozen allocation stored-sequence authority",
                "presentation_order_rates": sequence,
            })
        elif protocol.hypothesis_name == ALIASING_HYPOTHESIS:
            run_config.pop("prng_seed", None)
            # The sequence preview always carries real-timing metadata
            # (AliasingSequencePlan's own defaults); preserve an explicit
            # caller override, or apply the drill-timing default, rather than
            # letting the preview's real-timing default silently win.
            explicit_stabilization_s = run_config.get("refresh_stabilization_s")
            drill_timing = bool(run_config.get("drill_timing", False))
            raw_clock_scale = run_config.get("clock_scale")
            sequence_plan = AliasingSequenceTracker(self.base_dir).preview_next(
                run_index=run_config.get("aliasing_run_index")
            )
            run_config.update(sequence_plan.start_config())
            if explicit_stabilization_s is not None:
                run_config["refresh_stabilization_s"] = float(explicit_stabilization_s)
            elif raw_clock_scale is not None:
                # "both": the uniform clock_scale takes priority over
                # the older asymmetric drill_timing literal, same ordering
                # as eeg/protocol_execution.py::build_execution_plan.
                run_config["refresh_stabilization_s"] = scaled_duration_s(
                    ALIASING_REFRESH_STABILIZATION_S, resolve_virtual_clock(raw_clock_scale)
                )
            elif drill_timing:
                run_config["refresh_stabilization_s"] = float(
                    EXPERIMENT1_RUN_TIMING.drill_transition_duration_s
                )

        # Sequence planning carries historical/default preview timing. Main
        # attempt authority is the exact frozen purpose snapshot and must win
        # after sequence metadata has been resolved.
        if main_approved_refresh_stabilization_s is not None:
            run_config.update({
                "refresh_stabilization_s": main_approved_refresh_stabilization_s,
                "approved_refresh_stabilization_s": main_approved_refresh_stabilization_s,
                "refresh_settling_method_id": REFRESH_SETTLING_METHOD_ID,
                "main_refresh_adherence_enabled": True,
                "phase6b_nonformal_enabled": False,
                "quest_refresh_policy": "experiment1_main_refresh_adherence",
            })
            if isinstance(run_config.get("aliasing_sequence"), dict):
                run_config["aliasing_sequence"] = {
                    **run_config["aliasing_sequence"],
                    "stabilization_s": main_approved_refresh_stabilization_s,
                }
            
        # Determine how long the SD card needs to record
        sd_recommendation = recommended_sd_duration(protocol, run_config)
        if not run_config.get("sd_duration"):
            run_config["sd_duration"] = sd_recommendation["duration"]
            run_config["sd_duration_auto"] = True
            run_config["sd_duration_auto_reason"] = sd_recommendation["reason"]
        else:
            run_config["sd_duration_auto"] = False
        # --- physical SD preset (item B): insertion only ---
        # A physical (hardware) Run opens its purpose profile's SD preset, sized
        # for Cyton+Daisy capacity against the whole SD-open-to-close span
        # (eeg/protocols/sd_span.py); never the auto recommendation, which
        # counts only the epochs and boundaries and assumes 8 channels.
        physical_sd_duration = self._physical_sd_duration(board_manager, run_config)
        if physical_sd_duration is not None:
            run_config["sd_duration"] = physical_sd_duration
            run_config["sd_duration_auto"] = False
            run_config.pop("sd_duration_auto_reason", None)
        # --- end physical SD preset ---
            
        run_config["estimated_protocol_duration_s"] = sd_recommendation["estimated_duration_s"]
        run_config["recommended_sd_duration"] = sd_recommendation["duration"]
        
        # Create run identifiers and directory layout
        attempt = run_config.get("phase7a1_attempt") or {}
        run_id = str(attempt.get("run_id") or self._new_run_id(protocol.hypothesis_name))
        run_dir = Path(attempt.get("run_dir")) if attempt.get("run_dir") else (
            self.base_dir / protocol.hypothesis_name / run_id
        )
        (run_dir / "sd_card").mkdir(parents=True, exist_ok=True)
        (run_dir / "screenshots").mkdir(parents=True, exist_ok=True)

        # Prepare continuous writing handles
        writer = ContinuousRunWriter(run_dir, failure_callback=self._on_integrity_failure)
        writer.open()
        self._writer = writer
        self._simple_raw_inventory_finalized = False
        # --- P7b run manifest-failure reset: insertion only ---
        # A new Run starts with no failed-manifest-write record (a previous
        # Run's record never reaches this Run's stop).
        self._run_manifest_write_failure = None
        # --- end P7b run manifest-failure reset ---

        # Initialize the run state object and manifest
        started_at = _now()
        run = ProtocolRun(run_id=run_id, protocol=protocol, run_dir=run_dir, started_at=started_at, config=run_config)
        self.active_run = run
        self._manifest = self._initial_manifest(run, board_manager)
        # top-level, not just nested
        # "config", so the emulated-data marker is trivially greppable/
        # visible in every manifest a synthetic campaign produces without
        # having to know to look inside "config" first.
        self._manifest["operator_mode"] = operator_mode.to_dict()
        #  fix round: clock_scale/virtual_clock landed
        # only under manifest["config"] (raw/host_events/protocol_runtime.json),
        # never top-level -- same greppability reasoning as operator_mode
        # above. Resolved fresh from run_config
        # here (not merely echoed) so this is correct even for a caller that
        # set "clock_scale" without also setting "virtual_clock".
        resolved_virtual_clock = resolve_virtual_clock(run_config.get("clock_scale"))
        self._manifest["clock_scale"] = resolved_virtual_clock.clock_scale
        self._manifest["virtual_clock"] = resolved_virtual_clock.to_dict()
        # (Dry Run 3 gap) the
        # Arm-time ``config_fingerprint`` (``eeg.study_config.fingerprint``
        # frozen into ``SessionManifest`` by ``eeg/arm_sequence.py`` at Arm)
        # is threaded onto ``run_config`` by callers that hold the Arm
        # session manifest (``eeg/testing/synthetic_runtime.py`` for a
        # rehearsal/pipeline-test campaign; a live operator Run threads it
        # the same way once its own caller sets it). Stamped top-level here
        # for the same greppability reasoning as operator_mode/virtual_clock
        # above, so it survives into ``run_manifest.json`` even for a Run
        # whose config dict is otherwise never persisted verbatim.
        config_fingerprint = run_config.get("config_fingerprint")
        if config_fingerprint:
            self._manifest["config_fingerprint"] = str(config_fingerprint)
        if is_simple_run_manifest(run_dir) and self.attempt_registry is not None:
            #  fix: the assignment above only reaches
            # ProtocolRunManager's own in-memory/run_parameters.json manifest,
            # never the canonical run_manifest.json ResearchProvenanceStore
            # owns for a "simple" (ordinary/pipeline_test) Run -- the file the
            # ordinary-pipeline stages and a operator actually read.
            # Without this, the "unmistakable emulated data" marker
            # never reached the manifest that matters. See
            # ResearchProvenanceStore.record_operator_mode.
            self.attempt_registry.provenance.record_operator_mode(
                run_dir, operator_mode.to_dict()
            )
            # same fix, same reasoning, for the resolved virtual clock --
            # see ResearchProvenanceStore.record_virtual_clock.
            self.attempt_registry.provenance.record_virtual_clock(
                run_dir, resolved_virtual_clock.to_dict()
            )
            # same fix, same reasoning, for the Arm-bound
            # config fingerprint -- see
            # ResearchProvenanceStore.record_config_fingerprint.
            if config_fingerprint:
                self.attempt_registry.provenance.record_config_fingerprint(
                    run_dir, str(config_fingerprint)
                )
        # the Arm-frozen runtime fingerprint, signed methodology
        # digest and signature id, stamped the same way as config_fingerprint
        # (top-level here; write-once into the canonical run_manifest.json).
        frozen_identity = {
            key: str(run_config[key])
            for key in ("runtime_fingerprint", "methodology_digest", "signature_id")
            if run_config.get(key)
        }
        self._manifest.update(frozen_identity)
        if (
            frozen_identity
            and is_simple_run_manifest(run_dir)
            and self.attempt_registry is not None
        ):
            self.attempt_registry.provenance.record_frozen_software_and_protocol_identity(
                run_dir, frozen_identity
            )
        # Run-check redesign B, phase 6: the pre-run checks made at this Run's start.
        stamp_pre_run_checks(self._manifest, run_config)
        self._manifest["webxr"] = self._webxr_launch_config(run)
        if protocol.hypothesis_name == ALIASING_HYPOTHESIS:
            attempt_id = str(attempt.get("attempt_id") or run_id)
            self._mains_frequency_recorder = MainsFrequencyProvenanceRecorder(
                run_dir,
                run_id=run_id,
                attempt_id=attempt_id,
                workflow_identity=(
                    f"{protocol.hypothesis_name}:"
                    f"{str(run_config.get('scientific_purpose') or 'UNSPECIFIED')}"
                ),
                software_git_commit=(self._manifest.get("provenance") or {}).get("git_hash"),
            )
            mains_history = self._mains_frequency_recorder.path.relative_to(run_dir).as_posix()
            self._manifest.setdefault("files", {})["mains_frequency_history"] = mains_history
        
        # Write state to disk and start hardware recording
        self._write_parameters(run)
        self._write_manifest()
        if attempt and self.attempt_registry is not None:
            identity_provider = getattr(board_manager, "hardware_identity", None)
            if callable(identity_provider):
                self.attempt_registry.provenance.record_hardware_identity(
                    run_dir,
                    identity_provider(),
                )
            # --- M1 headset identity (item 4): insertion only ---
            # M1 item 4: the headset identity (Quest serial + build) beside the
            # EEG identity, for every attempt-backed Run (Main and technical
            # validation alike). Wired by the application state; a headless
            # runtime without a headset leaves it unset and records nothing.
            if headset_identity is None and callable(self.headset_identity_provider):
                headset_identity = self.headset_identity_provider()
            if headset_identity is not None:
                self.attempt_registry.provenance.record_headset_identity(
                    run_dir,
                    headset_identity,
                )
            # --- end M1 headset identity ---
        try:
            self._start_sd_recording(board_manager, run_config)
        except Exception as exc:
            self._manifest["status"] = "start_failed"
            self._manifest["abort_reason"] = f"physical_acquisition_start_failed:{exc}"
            if self._writer is not None:
                self._writer.close()
                self._manifest["recording_integrity"] = self._writer.integrity_summary
            # An aliasing Run opened its mains-frequency history file above; close it here as
            # the stop paths do, so a failed start does not leave the handle to garbage collection.
            if self._mains_frequency_recorder is not None:
                self._mains_frequency_recorder.close()
            self._write_manifest()
            if attempt and self.attempt_registry is not None:
                try:
                    self.attempt_registry.transition(
                        run_dir,
                        "ABORTED",
                        **self.start_failure_abort_details(
                            self._manifest.get("sd_card"), self._manifest["abort_reason"]
                        ),
                    )
                finally:
                    if self.purpose_controller is not None:
                        self.purpose_controller.finish_attempt(run_id)
            self.active_run = None
            self._writer = None
            self._mains_frequency_recorder = None
            raise
        self._write_manifest()
        if attempt and self.attempt_registry is not None:
            self.attempt_registry.transition(run_dir, "RECORDING")
        
        return run.to_dict() | {
            "files": dict(self._manifest["files"]),
            "sd_card": dict(self._manifest["sd_card"]),
            "webxr": dict(self._manifest["webxr"]),
        }

    @_synchronous_manifest_writes
    def stop(
        self,
        *,
        board_manager=None,
        status: str = "stopped",
        abort_reason: Optional[str] = None,
        restore_stream: bool = False,
    ) -> dict:
        """
        Terminates the current active run.

        Parameters
        ----------
        board_manager : object, optional
            The hardware manager, used to command the SD card to stop recording.
        restore_stream : bool, optional
            D-WALK-4 (PM pm157): ask the physical SD close to restart the stream as
            its own last step. Only the Cyton-Daisy timing collector passes True (so a
            diagnostic leaves the board as it found it); every other caller keeps the
            unrestored close (default False).
        status : str, optional
            The final state, typically 'stopped' or 'aborted', by default "stopped".
        abort_reason : str, optional
            Explanation if the run was aborted prematurely.

        Returns
        -------
        dict
            The final state of the run, including ingest status.
        """
        if self.active_run is None:
            return {"status": "already_stopped", "active_run": None}
        # P7b fix round (eeg) every queued write of this Run is on disk (or
        # failed) before any state changes. A failed queued write ends the Run
        # aborted with that error as the reason (as the main path's failed write
        # did before); a Run already stopped with another reason keeps it.
        self.drain_manifest_writes()
        failure = self._take_background_manifest_failure()
        if failure is not None and status != "aborted":
            status = "aborted"
            abort_reason = abort_reason or str(failure.error)
        # P7c: a Run whose earlier stop raised after setting its status is
        # finalised here, by the operator's Stop (or any later stop call) it ends
        # ABORTED with its own reason recorded; its manifest and warnings are kept.
        run = self.active_run
        record = getattr(self, "_incomplete_stop", None)
        if record is not None and record.get("run_id") != getattr(run, "run_id", None):
            record = None
            self._incomplete_stop = None
        attempted = {"status": status, "abort_reason": abort_reason}
        if record is not None:
            status = "aborted"
            abort_reason = self._lingering_stop_reason(record, abort_reason)
        elif (
            run is not None
            and getattr(run, "status", None) not in _ORDINARY_STOP_STATUSES
            and status != "aborted"
        ):
            # P7c fix round: an active Run that already stopped recording for a
            # reason of its own (e.g. a recording-integrity failure) and has no failed
            # stop on record ends ABORTED keeping that reason -- an ordinary Stop
            # never turns it into a "stopped" Run with no reason.
            own = getattr(run, "abort_reason", None)
            status = "aborted"
            if own and abort_reason and str(abort_reason) != str(own):
                abort_reason = f"{own}; finalised by: {abort_reason}"
            else:
                abort_reason = own or abort_reason
        try:
            if record is not None and record.get("raw_inventory_recorded"):
                # the raw inventory (protocol_runtime.json hashed, write-once) is
                # already recorded; finalise through provenance without rewriting it.
                result = self._finalise_after_raw_inventory(board_manager, run, abort_reason)
            else:
                result = self._stop_run(
                    board_manager=board_manager, status=status, abort_reason=abort_reason,
                    restore_stream=restore_stream,
                )
        except BaseException as exc:
            if self.active_run is run and run is not None:
                self._note_failed_stop(run, exc, record, attempted)
            raise
        self._incomplete_stop = None
        # Recorded in this Run's manifest and outcome: never carried to the next Run.
        # (If stop raises, the record stays for a retried stop; start clears it.)
        self._run_manifest_write_failure = None
        return result

    def _stop_run(
        self, *, board_manager, status: str, abort_reason: Optional[str], restore_stream: bool = False,
    ) -> dict:

        if self.pair_state_machine.state is PairState.RUN_COLLECTION:
            # This Run is ending (normal completion, or a non-stream-loss
            # abort) without the watchdog ever having called
            # report_run_outcome -- item 60a does not drive Post-check
            # itself yet (see PairStateMachine.enter_run_collection's
            # docstring), so there is no Post-check result to transition on.
            # A stream-loss stop already moved the state machine to Stopped
            # (report_run_outcome runs before this stop call in
            # EEGStreamService._handle_stream_loss_detected) and is left
            # alone here -- only a still-mid-collection instance is reset,
            # fresh, for the next Run/pair boundary.
            self.pair_state_machine = self._new_pair_state_machine()

        # Finalize the active run state
        run = self.active_run
        run.status = status
        run.stopped_at = _now()
        run.abort_reason = abort_reason
        self._manifest["status"] = status
        self._manifest["stopped_at"] = run.stopped_at
        self._manifest["abort_reason"] = abort_reason
        
        # Export analytical summaries
        self._write_interval_exports(run)
        self._write_timing_qc_exports(run)
        if self._mains_frequency_recorder is not None:
            self._mains_frequency_recorder.close()
            try:
                intervals = _protocol_intervals_from_manifest(self._manifest)
                attempt_id = str((run.config.get("phase7a1_attempt") or {}).get("attempt_id") or run.run_id)
                summary = export_mains_frequency_provenance(
                    run.run_dir,
                    run_id=run.run_id,
                    attempt_id=attempt_id,
                    retained_intervals=intervals,
                    attempt_status=status,
                    expected_retained_epoch_count=(
                        ALIASING_EPOCH_COUNT
                        if run.protocol.hypothesis_name == ALIASING_HYPOTHESIS
                        else None
                    ),
                )
                prefix = "derived/mains_frequency/" if is_simple_run_manifest(run.run_dir) else ""
                self._manifest.setdefault("files", {}).update({
                    "mains_frequency_epochs": prefix + MAINS_FREQUENCY_EPOCHS_FILENAME,
                    "mains_frequency_summary": prefix + MAINS_FREQUENCY_SUMMARY_FILENAME,
                })
                self._manifest["mains_frequency_context"] = {
                    "schema_version": summary["schema_version"],
                    "scientific_role": summary["scientific_role"],
                    "run_summary": summary["run_summary"],
                    "summary_file": self._manifest["files"]["mains_frequency_summary"],
                }
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                logger.error("Could not finalize descriptive mains-frequency provenance: %s", exc)
                self._manifest.setdefault("warnings", []).append({
                    "code": "mains_frequency_summary_unavailable",
                    "message": str(exc),
                })
        
        if self._writer is not None:
            self._writer.close()
            self._manifest["recording_integrity"] = self._writer.integrity_summary
        # The physical close owner runs before this stop boundary.  Copy its
        # generation- and attempt-bound result into this Run's durable record;
        # otherwise the UI can only ever see the earlier open acknowledgement.
        self._record_physical_sd_close(
            board_manager,
            attempt_identity=str(
                (run.config.get("phase7a1_attempt") or {}).get("attempt_key") or ""
            ),
            technical_session_identity=self._marked_chain_session_identity(run.config),
        )
        if run.config.get("tv_main_refresh_procedure"):
            # Rows 10-15 are scored with the pure Main evaluator and REPORTED only. The score
            # is derived, so it goes to its own derived file (not the raw-inventoried record);
            # the record carries only a reference to it.
            try:
                from eeg.operational_qc.tv_refresh_rows import score_tv_refresh_rows

                rows_report = score_tv_refresh_rows(
                    self._manifest, float(run.config["approved_refresh_stabilization_s"])
                )
            except Exception as exc:  # reporting must never break the Run's close
                logger.error("Could not score TV refresh rows 10-15: %s", exc)
                rows_report = {
                    "schema_version": "tv_refresh_rows_10_16.v1",
                    "overall": "not_evaluable",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            rows_relative = "derived/tv_refresh_rows_10_16.v1.json"
            try:
                (run.run_dir / "derived").mkdir(parents=True, exist_ok=True)
                atomic_write_json(run.run_dir / rows_relative, rows_report, canonical=True)
                self._manifest.setdefault("files", {})["tv_refresh_rows_10_16"] = rows_relative
            except OSError as exc:
                logger.error("Could not write TV refresh rows 10-16: %s", exc)
        attempt = run.config.get("phase7a1_attempt") or {}
        if attempt and self.attempt_registry is not None:
            # pm256 (F): the Run's measured display rates against the declared rates,
            # before raw/ is listed (a failure is a warning in this manifest).
            self._record_display_rates(run)
        self._write_manifest()

        if attempt and self.attempt_registry is not None:
            try:
                self._write_nonformal_phase6b_summary(run)
                if is_simple_run_manifest(run.run_dir):
                    self._manifest["research_provenance"] = {
                        "format": "simple_manifest",
                        "run_manifest": "run_manifest.json",
                        "sd_status": "awaiting_sd",
                    }
                    self._write_manifest()
                    # P7b: nothing of this Run's manifest may still be queued or
                    # in flight (its temporary file sits in raw/host_events)
                    # when raw/ is listed and protocol_runtime.json is hashed.
                    # (Never raises; every write in stop is synchronous.)
                    self.drain_manifest_writes()
                    raw_files = [
                        (self._raw_role(path), path)
                        for path in sorted((run.run_dir / "raw").rglob("*"))
                        if path.is_file()
                    ]
                    self.attempt_registry.provenance.record_raw_files(run.run_dir, raw_files)
                    # P7c fix round: from here protocol_runtime.json is hashed and
                    # write-once; nothing (the seal-failure branch below, a later stop)
                    # may rewrite it, even before the attempt transition succeeds.
                    self._raw_inventory_run_id = run.run_id
                    self._simple_raw_inventory_finalized = True
                    self.attempt_registry.transition(
                        run.run_dir,
                        "ABORTED" if status == "aborted" else "AWAITING_SD",
                        abort_reason=abort_reason,
                    )
                    self._simple_raw_inventory_finalized = True
                else:
                    completed_state = self.attempt_registry.transition(
                        run.run_dir,
                        "ACQUISITION_COMPLETE" if status != "aborted" else "ABORTED",
                        abort_reason=abort_reason,
                    )
                    core_seal = self.core_sealer.seal(
                        run.run_dir,
                        manifest=self._manifest,
                        attempt_state=completed_state,
                    )
                    self.attempt_registry.transition(
                        run.run_dir,
                        "CORE_SEALED",
                        acquisition_core_seal_id=core_seal["seal_id"],
                        sd_status="awaiting_sd",
                    )
                    self._manifest["acquisition_core"] = {
                        "seal_id": core_seal["seal_id"],
                        "seal_digest": core_seal["seal_digest"],
                        "sd_status": "awaiting_sd",
                        "bundle_revision_id": None,
                    }
                    self._write_manifest()
            except Exception as exc:
                reason = f"acquisition_core_seal_failed:{type(exc).__name__}:{exc}"
                self._manifest["status"] = "integrity_failed"
                self._manifest["abort_reason"] = reason
                self._write_manifest()
                self.attempt_registry.transition(
                    run.run_dir,
                    "CORE_SEAL_FAILED",
                    abort_reason=reason,
                )
            finally:
                if self.purpose_controller is not None:
                    self.purpose_controller.finish_attempt(run.run_id)

        # Command the SD recording to stop and queue ingest
        sd_status = {"status": "skipped", "reason": "No board manager supplied"}
        if attempt:
            sd_status = {
                "status": "awaiting_sd",
                "phase": "awaiting_sd",
                "reason": (
                    "Raw acquisition checksums recorded; import the original SD file."
                    if is_simple_run_manifest(run.run_dir)
                    else "Phase 7A1 acquisition core sealed; attach SD through the immutable evidence transaction."
                ),
            }
        elif board_manager is not None:
            sd_status = self.sd_ingest.start_job(
                run_dir=run.run_dir,
                run_id=run.run_id,
                board_manager=board_manager,
                manifest_callback=self._make_sd_status_callback(run.run_dir),
                # passed only when asked, so SD-ingest doubles keep their signature
                **({"restore_stream": True} if restore_stream else {}),
            )

        self.active_run = None
        self._writer = None
        self._mains_frequency_recorder = None

        self._write_sd_session_record_best_effort(run.run_dir)

        result = {**run.to_dict(), "sd_ingest": sd_status}
        if isinstance(self._manifest.get("timing_qc"), dict):
            result["timing_qc"] = dict(self._manifest["timing_qc"])
        if isinstance(self._manifest.get("files"), dict):
            result["files"] = dict(self._manifest["files"])
        return result

    @staticmethod
    def _raw_role(path: Path) -> str:
        parts = path.as_posix().split("/raw/", 1)[-1].split("/")
        if len(parts) > 1 and parts[0] == "wireless" and parts[1] == "recording_integrity":
            return "wireless_integrity"
        return parts[0] if parts else "raw"

    def _write_nonformal_phase6b_summary(self, run: ProtocolRun) -> None:
        """Seal an explicit non-result when Phase 6B was not exercised."""

        purpose = str(run.config.get("scientific_purpose") or "").upper()
        if purpose not in {
            "PIPELINE_TEST", "TECHNICAL_VALIDATION", "TECHNICAL_PILOT",
        }:
            return
        if bool(run.config.get("phase6b_nonformal_enabled")):
            return
        path = run.run_dir / "phase6b_summary.v1.json"
        if path.exists():
            return
        atomic_write_json(
            path,
            {
                "schema_version": "phase6b_nonformal_summary.v1",
                "status": "not_evaluable",
                "evidence_status": "not_evaluable",
                "policy_id": "phase6b_not_exercised_in_nonformal_run",
                "hardware_interface_status": "provisional",
                "scientific_validity": "invalid",
                "scientific_purpose": purpose,
                "reason": "Phase 6B refresh verification was not exercised for this non-formal acquisition.",
                "created_at": _now(),
            },
            canonical=True,
        )

    def emit_protocol_stop_marker(self, board_manager, *, status: str = "complete", abort_reason: Optional[str] = None) -> Optional[str]:
        """
        Pushes a structural PROTOCOL_STOP marker to the LSL stream via hardware.

        Parameters
        ----------
        board_manager : object
            The hardware board manager used to push markers.
        status : str, optional
            The completion status, by default "complete".
        abort_reason : str, optional
            If aborted, the reason why.

        Returns
        -------
        str or None
            The marker string pushed, or None if unsuccessful.
        """
        if self.active_run is None or board_manager is None:
            return None
            
        plan = self._manifest.get("execution_plan") or {}
        webxr = self._manifest.get("webxr") or {}
        
        # Assemble the compact marker payload
        payload = {
            "marker_schema": "h1_compact_v1",
            "hypothesis_name": self.active_run.protocol.hypothesis_name,
            "run_id": self.active_run.run_id,
            "session_id": self.active_run.run_id,
            "headset_model": plan.get("headset_model"),
            "vr_backend": plan.get("vr_backend"),
            "prng_seed": plan.get("prng_seed"),
            "prng_algorithm": plan.get("prng_algorithm"),
            "sequence_file": plan.get("sequence_file") or webxr.get("sequence_file"),
            "sequence_hash": plan.get("sequence_hash") or webxr.get("sequence_hash"),
            "status": status,
        }
        if abort_reason:
            payload["abort_reason"] = abort_reason
            
        marker = f"PROTOCOL_STOP:{json.dumps(_json_safe(payload), separators=(',', ':'))}"
        board_manager.push_marker(marker)
        return marker

    def status(self) -> dict:
        """
        Retrieves the current state of the manager and any active run.

        Returns
        -------
        dict
            State representing active run, impedance readiness, and configuration.
        """
        active_run = self.active_run.to_dict() if self.active_run else None
        
        if active_run is not None and isinstance(self._manifest.get("timing_qc"), dict):
            active_run["timing_qc"] = dict(self._manifest["timing_qc"])
            
        if active_run is not None:
            active_run["preflight_impedance"] = self._preflight_impedance_status()
            active_run.setdefault("impedance_check_running", False)
            
        return {
            "active_run": active_run,
            "running": self.active_run is not None and self.active_run.status == "recording",
            "base_dir": str(self.base_dir),
            "protocol_count": len(self.definitions),
        }

    def _preflight_impedance_status(self) -> dict:
        """
        Checks if a pre-flight impedance baseline was recorded.

        Returns
        -------
        dict
            A status dictionary indicating completion and any warnings.
        """
        baseline = self._manifest.get("impedance_baseline_pre")
        if not isinstance(baseline, dict):
            provenance = self._manifest.get("provenance") if isinstance(self._manifest.get("provenance"), dict) else {}
            baselines = provenance.get("impedance_baselines") if isinstance(provenance.get("impedance_baselines"), dict) else {}
            baseline = baselines.get("pre")
            
        if not isinstance(baseline, dict):
            return {"status": "pending", "complete": False}
            
        warnings = baseline.get("quality_warnings") if isinstance(baseline.get("quality_warnings"), list) else []
        return {
            "status": "complete",
            "complete": True,
            "recorded_at": baseline.get("recorded_at"),
            "warning_cutoff_kohm": baseline.get("warning_cutoff_kohm"),
            "quality_warning_count": len(warnings),
        }

    def next_aliasing_sequence(self, run_index: Optional[int] = None) -> dict:
        """
        Previews the next planned ALIASING sequence.

        Parameters
        ----------
        run_index : int, optional
            A specific run index to query, by default the next available.

        Returns
        -------
        dict
            The sequence planning metadata.
        """
        if self.allocation_runtime is not None:
            entry = self.allocation_runtime.slot(int(run_index or 1))
            return {
                **{key: value for key, value in entry.items() if key not in {"flat_sequence", "permutation_order"}},
                "schema_version": "frozen_allocation_preview.v1",
                "sequence_length": len(entry["flat_sequence"]),
                "preview_authority": "stored_frozen_allocation",
                "deprecated_legacy_route": True,
                "pending_state_written": False,
            }
        tracker = AliasingSequenceTracker(self.base_dir)
        payload = tracker.preview_next(run_index=run_index).metadata(include_sequence=False)
        payload.update(tracker.run_index_state())
        return payload

    def aliasing_stimulus_payload(self, run_index: Optional[int] = None) -> dict:
        """
        Retrieves the full stimulus payload for the ALIASING sequence.

        Parameters
        ----------
        run_index : int, optional
            A specific run index to query.

        Returns
        -------
        dict
            The structural sequence configuration to be sent to the VR headset.
        """
        active_config = None
        if (
            run_index is None
            and self.active_run is not None
            and self.active_run.protocol.hypothesis_name == ALIASING_HYPOTHESIS
        ):
            active_config = self.active_run.config
            
        if self.allocation_runtime is not None and active_config is None:
            entry = self.allocation_runtime.slot(int(run_index or 1))
            return {
                "schema_version": "frozen_allocation_stimulus_payload.v1",
                "run_number": entry["run_number"],
                "run_slot_id": entry["run_slot_id"],
                "allocation_id": entry["allocation_id"],
                "allocation_digest": entry["allocation_digest"],
                "allocation_slot_entry_digest": entry["allocation_slot_entry_digest"],
                "presentation_order_rates": entry["flat_sequence"],
                "sequence": entry["flat_sequence"],
                "permutation_order": entry["permutation_order"],
                "sequence_length": 96,
                "stored_sequence_authority": True,
                "deprecated_legacy_route": True,
                "pending_state_written": False,
            }
        return AliasingSequenceTracker(self.base_dir).stimulus_payload(
            active_config=active_config,
            run_index=run_index,
        )

    def aliasing_sequence_cycle(self, run_count: int = 24) -> dict:
        """
        Generates a summary of an entire aliasing sequence cycle.

        Parameters
        ----------
        run_count : int, optional
            The number of runs in the cycle, by default 24.

        Returns
        -------
        dict
            The cycle summary.
        """
        if self.allocation_runtime is not None:
            if int(run_count) < 1 or int(run_count) > 24:
                raise ValueError("Frozen Experiment 1 sequence cycle contains 1 through 24 slots")
            slots = self.allocation_runtime.list_slots()[: int(run_count)]
            return {
                "schema_version": "frozen_allocation_cycle.v1",
                "allocation_id": self.allocation_runtime.allocation["allocation_id"],
                "allocation_digest": self.allocation_runtime.allocation["allocation_digest"],
                "run_count": len(slots),
                "runs": slots,
                "stored_sequence_authority": True,
                "deprecated_legacy_route": True,
                "pending_state_written": False,
            }
        return AliasingSequenceTracker(self.base_dir).sequence_cycle(run_count=run_count)

    def write_sample(
        self,
        ts: float,
        sample: list[float],
        *,
        source_sample_identity: str | None = None,
        packet_counter: int | None = None,
    ) -> bool:
        """
        Pass-through to write an EEG sample to the continuous CSV.

        Parameters
        ----------
        ts : float
            LSL timestamp.
        sample : list[float]
            List of channel values.
        """
        if self._writer is not None:
            return self._writer.write_sample(
                ts,
                sample,
                source_sample_identity=source_sample_identity,
                packet_counter=packet_counter,
            )
        return True

    def write_chunk_read_time(self, **chunk: object) -> None:
        """(record only) pass one live chunk's read time and sample count to the sidecar."""
        if self._writer is not None:
            self._writer.write_chunk_read_time(**chunk)

    def record_mains_frequency_observation(
        self,
        tracker_snapshot: dict,
        *,
        acquisition_time_s: float,
    ) -> dict | None:
        """Persist one already-computed authoritative 50-Hz tracker update."""

        if self.active_run is None or self._mains_frequency_recorder is None:
            return None
        context = observation_epoch_context(
            self._manifest.get("events") or [],
            float(acquisition_time_s),
        )
        return self._mains_frequency_recorder.record(
            tracker_snapshot,
            acquisition_time_s=float(acquisition_time_s),
            epoch_context=context,
        )

    def write_wireless_marker_observation(
        self,
        observation: object,
        *,
        host_observation_timestamp_s: float | None = None,
        host_clock_domain: str | None = None,
    ) -> bool:
        if self._writer is not None and hasattr(self._writer, "submit_marker_observation"):
            return self._writer.submit_marker_observation(
                observation,
                host_observation_timestamp_s=host_observation_timestamp_s,
                host_clock_domain=host_clock_domain,
            )
        return True

    def _on_integrity_failure(self, reason: str) -> None:
        if self.active_run is not None:
            self.active_run.status = "integrity_failed"
            self.active_run.abort_reason = f"recording_integrity:{reason}"
            self._manifest["status"] = "integrity_failed"
            self._manifest["abort_reason"] = self.active_run.abort_reason
        if self.integrity_failure_callback is not None:
            self.integrity_failure_callback(f"recording_integrity:{reason}")

    def write_marker(self, ts: float, marker: str) -> None:
        """
        Pass-through to write a marker to the continuous CSV and manifest tracker.

        Parameters
        ----------
        ts : float
            LSL timestamp.
        marker : str
            Marker payload string.
        """
        if self._writer is not None:
            self._writer.write_marker(ts, marker)
        # The marker CSV is flushed synchronously by ContinuousRunWriter and is
        # therefore the crash-recovery journal.  Updating the in-memory manifest
        # here is cheap, but serializing the complete, growing manifest at every
        # CONDITION_END used to run directly on the next boundary's deadline.
        # The canonical manifest is written by later untimed checkpoints and at
        # run finalization.
        if self.active_run is not None:
            self.marker_tracker.record(self._manifest, ts=ts, marker=marker)

    def recorded_pair_input_config(self) -> tuple[Optional[str], Optional[str]]:
        """The ``input_type``/``scientific_purpose`` actually recorded for
        the pair a Continue is about to resume.

        `stop` clears `self.active_run` but leaves `self._manifest`
        untouched until the next `start` overwrites it, and `pause`
        (`pause_pair_state`) does not touch either -- so
        ``self._manifest["config"]`` (set verbatim from `run.config` in
        `_initial_manifest`) survives exactly the Stopped/Paused window a
        Continue resumes from, for both the Stopped-by-stream-loss and the
        operator-Paused case. This is the pair's own recorded declaration,
        not something a Continue request body should be trusted to restate
        correctly -- `eeg/routes_pair_state.py` uses this to verify (not
        merely default) the resume acceptance criteria.

        Returns
        -------
        tuple[str | None, str | None]
            ``(input_type, scientific_purpose)``, or ``(None, None)`` if no
            run has ever populated `self._manifest` (e.g. a pair state
            machine driven directly in a unit test without `start`).
        """
        config = self._manifest.get("config") if isinstance(self._manifest, dict) else None
        if not isinstance(config, dict):
            return None, None
        input_type = config.get("input_type")
        scientific_purpose = config.get("scientific_purpose")
        return (
            str(input_type) if input_type is not None else None,
            str(scientific_purpose) if scientific_purpose is not None else None,
        )

    def evaluate_impedance_acceptance(
        self,
        phase: str,
        summary: dict,
        *,
        input_type: str,
        scientific_purpose: str = "",
    ) -> dict:
        """
        The canonical impedance acceptance decision -- what `record_impedance_baseline`
        persists, minus the run-scoped persistence fields (``recorded_at``,
        ``operator_notes``), and without requiring an active Run.

        This is the QC/acceptance-decision core flagged as
        reimplemented (not reused) by `eeg/routes_pair_state.py`'s
        Continue pre-check -- extracted so a caller
        that needs the SAME decision before (or without) a Run existing
        (the resume/Continue path;) can get it without duplicating
        any of the phantom-contact quality-warning layer, the impedance
        method-authority check, or the numeric-ceiling policy lookup.
        `record_impedance_baseline` below calls this and adds only the
        two fields that need an active Run's ``run_dir``/manifest context.

        Parameters
        ----------
        phase: str
            Either 'pre' or 'post' flight.
        summary: dict
            The output structure from the impedance check task.
        input_type: str
            The declared acquisition input (``watermelon_phantom``,
            ``dummy_load``, ``human_or_other``, or anything else, which
            normalizes to ``synthetic_fixture`` -- see
            `normalize_impedance_input_type`). For a fresh start this is
            ``self.active_run.config["input_type"]``; for a Continue resume
            it is the operator-declared ``input_type`` for the pair being
            resumed (there is no active Run yet to read it).
        scientific_purpose: str, optional
            The declared ``scientific_purpose`` (``MAIN_EXPERIMENT``,
            ``TECHNICAL_VALIDATION``...), upper-cased; empty/absent is
            treated as non-formal, non-Main -- the safe default.

        Returns
        -------
        dict
            ``schema_version``, ``phase``, ``summary`` (json-safe copy),
            ``railed_channels``, ``input_type``, ``impedance_policy_status``,
            ``measurement_method``, ``all_channels_evaluable``,
            ``warning_cutoff_kohm``, ``quality_warnings`` and
            ``exclusion_reasons`` -- everything `record_impedance_baseline`
            persists except ``recorded_at``/``operator_notes``.

        Raises
        ------
        ValueError
            If the phase is unrecognized.
        """
        normalized_phase = str(phase or "").strip().lower()
        if normalized_phase not in {"pre", "post"}:
            raise ValueError("Impedance baseline phase must be 'pre' or 'post'")

        purpose = str(scientific_purpose or "").upper()
        channels = (summary or {}).get("channels") if isinstance(summary, dict) else {}
        railed_channels = []
        if isinstance(channels, dict):
            for channel_name, result in channels.items():
                if not isinstance(result, dict):
                    continue
                status = str(result.get("status") or "").strip().upper()
                if status in {"RAILED", "SKIPPED_RAILED"} or bool(result.get("railed")):
                    railed_channels.append(
                        {
                            "channel": str(channel_name),
                            "status": status or "RAILED",
                            "replacement_policy": "reject_entire_run",
                            "warning": "RAILED CHANNEL: THE PREREGISTERED RUN IS INVALID AND MUST BE REPEATED; CHANNEL RECONSTRUCTION IS PROHIBITED.",
                        }
                    )

        # Construct the acceptance entry, automatically determining warning counts
        input_type = normalize_impedance_input_type(input_type)
        formal_impedance_path = purpose in {"TECHNICAL_VALIDATION", "MAIN_EXPERIMENT"}
        method_status = str((summary or {}).get("method_status") or "absent")
        method_id = (summary or {}).get("method_id")
        method_approved = False
        investigator_method_approval = None
        investigator_phantom_approval = None
        if getattr(self, "investigator_validation", None) is not None:
            investigator_method_approval = self.investigator_validation.current_approval(
                "impedance_method"
            )
            investigator_phantom_approval = self.investigator_validation.current_approval(
                "phantom_contact_policy"
            )
        try:
            method_authority = validate_impedance_method_authority(
                load_active_impedance_method_authority(),
                require_approved=purpose == "MAIN_EXPERIMENT",
            )
            method_approved = is_approved(method_authority["status"])
        except ImpedanceMethodAuthorityError:
            method_authority = None
        if (
            investigator_method_approval
            and investigator_method_approval.get("method_id") == method_id
        ):
            method_approved = True
        # --- approval digest: insertion only ---
        method_approved = _t246_method_approved(
            method_authority, investigator_method_approval, method_id
        )
        # --- end approval digest ---
        phantom_warnings = []
        phantom_limits = None
        phantom_policy_status = None
        absolute_limit = None
        median_ratio_limit = None
        if input_type == "watermelon_phantom":
            # Recorded decisi: the versioned policy record owns these
            # numbers on the acquisition path too, exactly as it does in the
            # analysis-stage QC. An investigator approval may deliberately
            # replace a value and is applied when it does; a divergence between
            # the two authorities is logged, never absorbed silently.
            phantom_limits = {
                "absolute_max_kohm": applied_phantom_limit(
                    f"{normalized_phase}flight_absolute_max",
                    investigator_approval=investigator_phantom_approval,
                ),
                "within_scan_max_to_median_ratio": applied_phantom_limit(
                    "within_scan_max_to_median_ratio",
                    investigator_approval=investigator_phantom_approval,
                ),
            }
            absolute_limit = phantom_limits["absolute_max_kohm"]["limit"]
            median_ratio_limit = phantom_limits["within_scan_max_to_median_ratio"]["limit"]
            # the lifecycle stamped into the manifest is read from the same
            # authority record the limits come. It was hard-coded here, so a
            # manifest could have claimed a lifecycle the policy no longer held.
            phantom_policy_status = active_phantom_policy_status()
        if input_type == "watermelon_phantom" and isinstance(channels, dict):
            valid_values = []
            for channel_name, result in channels.items():
                result = result if isinstance(result, dict) else {}
                measurement_record = result.get("measurement_record")
                layer_b = result.get("layer_b") if isinstance(result.get("layer_b"), dict) else {}
                v2_record = (
                    isinstance(measurement_record, dict)
                    and measurement_record.get("schema_version") == "experiment1_impedance_measurement.v2"
                )
                evaluable = result.get("evaluable") is True and layer_b.get("evaluable") is True
                try:
                    z_kohm = float(result.get("z_kohm"))
                except (TypeError, ValueError):
                    z_kohm = None
                failed = (
                    (formal_impedance_path and (not v2_record or not evaluable))
                    or z_kohm is None or not math.isfinite(z_kohm) or z_kohm <= 0
                    or z_kohm > absolute_limit or bool(result.get("railed"))
                    or bool(result.get("saturated"))
                )
                if evaluable and z_kohm is not None and math.isfinite(z_kohm) and z_kohm > 0:
                    valid_values.append(z_kohm)
                if failed:
                    phantom_warnings.append({
                        "channel": str(channel_name),
                        "reason": (
                            "Impedance measurement is non-evaluable; preserve evidence and recover the "
                            "known channel configuration before retrying"
                            if formal_impedance_path and (not v2_record or not evaluable)
                            else (
                                "Phantom contact value is invalid, above "
                                f"{absolute_limit:g} kOhm, railed, or saturated"
                            )
                        ),
                    })
            if len(valid_values) == 16:
                ordered = sorted(valid_values)
                median = (ordered[7] + ordered[8]) / 2.0
                if max(valid_values) / median > median_ratio_limit:
                    phantom_warnings.append({
                        "channel": "all",
                        "reason": (
                            "Maximum phantom impedance exceeds "
                            f"{median_ratio_limit:g}x the 16-channel median"
                        ),
                    })
            else:
                phantom_warnings.append({
                    "channel": "all", "reason": "Exactly 16 valid phantom channels are required",
                })
            if purpose == "MAIN_EXPERIMENT" and not method_approved:
                phantom_warnings.append({
                    "channel": "all",
                    "reason": "Approved impedance measurement method is absent",
                })
        exclusion_reasons = (
            [str(item["reason"]) for item in phantom_warnings]
            if input_type == "watermelon_phantom"
            else [] if input_type == "dummy_load"
            else ["Human or other input is unsupported for formal Experiment 1 collection"]
            if input_type == "human_or_other" and purpose == "MAIN_EXPERIMENT"
            # Recorded decisi: single-source policy limit, not a constant.
            else _protocols.impedance_exclusion_reasons(
                summary or {},
                normalized_phase,
                limit_kohm=phase_absolute_max_kohm(normalized_phase),
            )
        )
        # --- legacy diagnostic only: insertion only ---
        exclusion_reasons = _t246_with_method_exclusion(exclusion_reasons, summary)
        # --- end legacy diagnostic only ---
        return {
            "schema_version": "experiment1_impedance_baseline.v2" if formal_impedance_path else "impedance_baseline.v1",
            "phase": normalized_phase,
            "summary": _json_safe(summary),
            "exclusion_reasons": list(exclusion_reasons),
            "railed_channels": _json_safe(railed_channels),
            "input_type": input_type,
            "impedance_policy_status": (
                phantom_policy_status if input_type == "watermelon_phantom"
                else "not_applicable" if input_type == "dummy_load"
                else "unsupported" if input_type == "human_or_other"
                else "synthetic_fixture"
            ),
            "measurement_method": {
                "method_id": method_id,
                "status": method_status,
                "approved_for_main": method_approved,
                "authority_digest": method_authority.get("digest") if method_authority else None,
            },
            "all_channels_evaluable": bool((summary or {}).get("all_channels_evaluable"))
            and len(channels) == 16,
            # the published cutoff is the same number the loop above
            # applied, resolved once from the policy record.
            # the synthetic-fixture branch resolves from that same record
            # too. It used to publish the superseded wet-scalp warning, so a
            # synthetic run wrote one ceiling here and was excluded against a
            # different one by `impedance_exclusion_reasons` below.
            "warning_cutoff_kohm": (
                absolute_limit if input_type == "watermelon_phantom"
                else None if input_type in {"dummy_load", "human_or_other"}
                else phase_absolute_max_kohm(normalized_phase)
            ),
            "quality_warnings": _json_safe(
                phantom_warnings if input_type == "watermelon_phantom"
                else [] if input_type in {"dummy_load", "human_or_other"}
                else failed_electrodes_from_impedance(
                    summary, cutoff_kohm=phase_absolute_max_kohm(normalized_phase)
                )
            ),
        }

    def record_impedance_baseline(
        self,
        phase: str,
        summary: dict,
        *,
        operator_notes: Optional[str] = None,
    ) -> dict:
        """
        Persists a safe pre/post-flight impedance baseline on the active run.

        The acceptance decision itself (what is excluded, what the phantom-
        contact/method-authority layer says, the applied ceiling) is
        `evaluate_impedance_acceptance` above -- this method reads
        ``input_type``/``scientific_purpose`` off the active Run's config,
        gets that decision, and adds only the two run-scoped fields
        (``recorded_at``, ``operator_notes``) before persisting to the
        manifest/provenance/CSV. Do not reimplement any part of the
        acceptance decision here --.

        Parameters
        ----------
        phase: str
            Either 'pre' or 'post' flight.
        summary: dict
            The output structure from the impedance check task.
        operator_notes: str, optional
            Human-provided context.

        Returns
        -------
        dict
            The generated baseline entry dictionary.

        Raises
        ------
        RuntimeError
            If no protocol run is active.
        ValueError
            If the phase is unrecognized.
        """
        if self.active_run is None:
            raise RuntimeError("No active protocol run for impedance baseline")

        acceptance = self.evaluate_impedance_acceptance(
            phase,
            summary,
            input_type=self.active_run.config.get("input_type"),
            scientific_purpose=self.active_run.config.get("scientific_purpose"),
        )
        normalized_phase = acceptance["phase"]
        entry = {
            **acceptance,
            "recorded_at": _now(),
            "operator_notes": operator_notes,
        }

        self._manifest[f"impedance_baseline_{normalized_phase}"] = entry
        exclusion_reasons = entry["exclusion_reasons"]
        if exclusion_reasons:
            mark_manifest_preregistration_invalid(self._manifest, exclusion_reasons)
        provenance = self._manifest.setdefault("provenance", {})
        provenance.setdefault("impedance_baselines", {"pre": None, "post": None})
        provenance["impedance_baselines"][normalized_phase] = entry

        if is_simple_run_manifest(self.active_run.run_dir) and self.attempt_registry is not None:
            self.attempt_registry.provenance.record_impedance_evidence(
                self.active_run.run_dir,
                normalized_phase,
                entry,
            )

        formal_impedance_path = entry["schema_version"] == "experiment1_impedance_baseline.v2"
        # Write to a structured CSV and record it in the file tracking dict
        if self.active_run is not None and not formal_impedance_path:
            if write_impedance_baseline_csv(self.active_run.run_dir, self._manifest) is not None:
                self._manifest.setdefault("files", {})["impedance_baselines"] = IMPEDANCE_BASELINES_CSV

        self._write_manifest()
        return entry

    def get_impedance_baseline(self, phase: str) -> Optional[dict]:
        """The already-recorded ``record_impedance_baseline`` entry for
        ``phase`` ('pre' or 'post') on the active run's manifest, or
        ``None`` if that phase has not been recorded yet.

        Added for: the post
        role's boundary-contact drift check needs this Run's OWN pre-role
        summary (not a different Run's), and this is the one place it is
        already durably recorded (``self._manifest[f"impedance_baseline_
        {phase}"]``) -- reading it back here avoids the post-phase caller
        having to carry the pre-phase summary across two separate
        ``ProtocolConductor._run_automatic_impedance`` invocations itself.
        """

        normalized_phase = str(phase or "").strip().lower()
        entry = self._manifest.get(f"impedance_baseline_{normalized_phase}")
        return dict(entry) if isinstance(entry, dict) else None

    def evaluate_boundary_post_role_acceptance(
        self,
        *,
        post_summary: dict,
        pre_summary: Optional[dict],
        input_type: str,
    ) -> dict:
        """/OF-08: judge a
        boundary scan's POST role by its own rule -- which, for the input
        type that already has one, includes the post/pre drift ratio
        (``postflight_to_preflight_max_ratio``, frozen 2.0x,
        ``config/study_config.yaml``) that ``evaluate_impedance_
        acceptance`` above has no term for at all (that method's only
        phase-dependence is the absolute ceiling, and the frozen policy
        sets the pre and post absolute ceilings to the same 500 kOhm, so a
        drift-only failure could never be caught through it).

        This reuses the already-approved two-role judge, ``eeg.
        operational_qc.contact_record.evaluate_contact_record`` -- no new threshold or acceptance rule is
        invented here (CLAUDE.md Sec 2 rule 2 / Sec 5).

        Scope -- do not extend without a recorded QC-policy decision: only
        the phantom contact policy path has a post/pre drift rule anywhere
        in this codebase today, keyed by ``input_type`` normalizing to
        ``"watermelon_phantom"`` (``normalize_impedance_input_type``). For
        every other declared input type (``synthetic_fixture``,
        ``dummy_load``...) this method falls back to the plain
        ``evaluate_impedance_acceptance("post"...)`` unchanged --
        inventing a drift rule for those inputs would itself be a
        CLAUDE.md Sec 5 category-1 QC-policy decision, which no engineering role
        may make (left unresolved here).

        Returns
        -------
        dict
            ``{"exclusion_reasons": [...], "failed_channels": [...] or
            None, "channel_values": {...} or None, "pair_checked": bool,
            "verdict_source": "evaluate_impedance_acceptance" |
            "evaluate_contact_record"}``. ``failed_channels``/
            ``channel_values`` are only populated when the phantom path
            ran (the plain-acceptance fallback path leaves them ``None``
            so the caller keeps deriving them exactly as it already does).
        """

        normalized_input = normalize_impedance_input_type(input_type)
        if normalized_input != "watermelon_phantom":
            acceptance = self.evaluate_impedance_acceptance(
                "post", post_summary, input_type=input_type,
            )
            return {
                "exclusion_reasons": list(acceptance.get("exclusion_reasons") or []),
                "failed_channels": None,
                "channel_values": None,
                "pair_checked": False,
                "verdict_source": "evaluate_impedance_acceptance",
            }

        # Deferred import: same circular-import concern documented on
        # resolve_boundary_contact_block below (eeg.protocol_execution's
        # package __init__ imports from eeg.protocols, this module's own
        # package).
        from eeg.operational_qc.contact_record import (
            channel_kohm_from_summary,
            evaluate_contact_record,
        )
        from eeg.phantom_impedance_policy import PhantomImpedancePolicyError

        def _record_from_summary(summary: dict, record_phase: str) -> dict:
            # Same minimal record shape write_contact_record persists
            # (schema, board identity and digest omitted -- this record is
            # never written to disk, only judged in-memory): channel_count/
            # scan_status are what contact_record_scan_completed/
            # find_pre_scan_for's pairability check read to decide the
            # pre-scan is a genuine completed 16-channel scan, not merely
            # present.
            return {
                "phase": record_phase,
                "channels": channel_kohm_from_summary(summary),
                "channel_count": (summary or {}).get("channel_count"),
                "scan_status": (summary or {}).get("scan_status"),
                # fix round: the method, so evaluate_contact_record
                # refuses legacy scans and unpairs a different-method pre.
                "method_id": (summary or {}).get("method_id"),
                "method_parameters": (summary or {}).get("method_parameters"),
            }

        post_record = _record_from_summary(post_summary, "post")
        pre_record = (
            _record_from_summary(pre_summary, "pre") if pre_summary is not None else None
        )
        #  second (MAJOR) every other
        # caller of evaluate_contact_record (eeg_preflight.py:675-677
        # operational_qc/contact_record.py:335-336) passes
        # investigator_approval, and evaluate_impedance_acceptance above
        # resolves the same "phantom_contact_policy" approval the same way
        # (investigator_validation.current_approval(...)) before applying
        # any phantom limit, including postflight_to_preflight_max_ratio
        # itself (approval-overridable -- tests/test_contact_record.py:465,
        # 476-480). Without this, a recorded, approved override to that
        # ratio would be honoured by the pre-phase gate and silently
        # ignored by this post-role gate -- exactly the "one acceptance
        # decision, not two that can drift" rule this module's own comment
        # already states (conductor.py). No
        # new threshold: this only restores an existing, already-approved
        # value onto an existing call path.
        investigator_phantom_approval = None
        if getattr(self, "investigator_validation", None) is not None:
            investigator_phantom_approval = self.investigator_validation.current_approval(
                "phantom_contact_policy"
            )
        try:
            verdict = evaluate_contact_record(
                post_record,
                pre_record=pre_record,
                investigator_approval=investigator_phantom_approval,
            )
        except PhantomImpedancePolicyError as exc:
            # Fail closed (matches the eeg_preflight.py/contact_record.py
            # convention this area already uses): a policy
            # that cannot be read or validated cannot confirm the post role
            # passed, so it is a failure here, not a silently-skipped check.
            return {
                "exclusion_reasons": [
                    f"boundary contact post-role policy could not be evaluated: {exc}"
                ],
                "failed_channels": None,
                "channel_values": None,
                "pair_checked": False,
                "verdict_source": "evaluate_contact_record",
            }
        failed_channels = list(verdict["failed_channels"])
        return {
            "exclusion_reasons": [str(failure["text"]) for failure in verdict["failures"]],
            "failed_channels": failed_channels,
            "channel_values": {
                str(name): value
                for name, value in verdict["channels"].items()
                if str(name) in failed_channels
            },
            "pair_checked": bool(verdict["policy"]["pair_checked"]),
            "verdict_source": "evaluate_contact_record",
        }

    def cache_resume_preflight_record(
        self,
        *,
        phase: str,
        summary: dict,
        input_type: str,
        scientific_purpose: str = "",
        hypothesis_name: str,
    ) -> None:
        """Stash the signed pre-flight impedance record a passed
        Continue resume check just produced (18:40 Dublin, " --
        confirmed"), so the next `start` for this pair consumes it
        instead of running a second, unretried hardware transaction.

        `record_impedance_baseline` needs an active Run to persist to
        which does not exist yet when the Continue route runs this check
        (the route resumes the pair *before* the operator starts the
        next Run). This is the deliberately narrow cache that closes that
        gap: one record, one use. `consume_pending_preflight_record`
        pops it the moment it is read, whether or not it matches -- a
        mismatched, stale, or already-consumed record is never reused, and
        a genuinely fresh `start` not preceded by a passed Continue always
        runs its own check exactly as before this existed.

        Only the raw measured ``summary`` is cached, not a pre-computed
        acceptance verdict -- `_run_automatic_impedance` (`eeg/protocol_
        execution.py`) still calls `record_impedance_baseline` on the
        cache-hit path, so the SAME acceptance decision and the SAME
        persistence/signing path run for a resumed pair as for a fresh one;
        only the hardware transaction itself (`runtime.run_preflight_
        impedance`) is skipped, per the rule's "no shortcuts around the
        record rules."
        """
        self._pending_preflight_record = {
            "phase": str(phase or "").strip().lower(),
            "summary": summary,
            "input_type": normalize_impedance_input_type(input_type),
            "scientific_purpose": str(scientific_purpose or "").upper(),
            "hypothesis_name": str(hypothesis_name),
            "cached_at_monotonic": time.monotonic(),
            "cached_at": _now(),
        }

    def consume_pending_preflight_record(
        self,
        *,
        hypothesis_name: str,
        input_type: str,
        scientific_purpose: str = "",
        phase: str = "pre",
    ) -> Optional[dict]:
        """Pop and return the cached resume pre-flight record if it matches
        and is still fresh; ``None`` otherwise. Always consumes (pops) any
        record present, matched or not, so a stale or mismatched record can
        never be read twice -- see `cache_resume_preflight_record`.

        ``PENDING_PREFLIGHT_RECORD_MAX_AGE_S`` is a bounded-staleness
        engineering safeguard against reusing a much older hardware reading
        across an abandoned/interrupted operator flow -- it is not a QC
        threshold or acceptance criterion (those are unchanged; see
        `evaluate_impedance_acceptance`), and is not authority for any
        scientific decision.

every discard path (expired, mismatched on
        any field, or already popped by an unrelated `start`) used to
        write NOTHING -- the caller's fallback to a second, unretried
        hardware check was silent. A record that WAS present but is
        discarded here now writes a ``pending_preflight_record_discarded``
        session-log entry naming which field(s) did not match (or that it
        was stale) before returning ``None``, so that fallback is never
        silent. The 600 s bound itself is unchanged -- an engineering
        safeguard, not a QC threshold (see the docstring above) -- only its
        silence on discard is the defect being fixed.
        """
        record = self._pending_preflight_record
        self._pending_preflight_record = None
        if record is None:
            return None
        requested_phase = str(phase or "").strip().lower()
        requested_input_type = normalize_impedance_input_type(input_type)
        requested_purpose = str(scientific_purpose or "").upper()
        age_s = time.monotonic() - record["cached_at_monotonic"]
        reasons = []
        if record["phase"] != requested_phase:
            reasons.append("phase_mismatch")
        if record["hypothesis_name"] != str(hypothesis_name):
            reasons.append("hypothesis_name_mismatch")
        if record["input_type"] != requested_input_type:
            reasons.append("input_type_mismatch")
        if record["scientific_purpose"] != requested_purpose:
            reasons.append("scientific_purpose_mismatch")
        if age_s > self.PENDING_PREFLIGHT_RECORD_MAX_AGE_S:
            reasons.append("stale")
        if reasons:
            self._pair_state_session_log(
                "pending_preflight_record_discarded",
                {
                    "reasons": reasons,
                    "cached_for": {
                        "phase": record["phase"],
                        "hypothesis_name": record["hypothesis_name"],
                        "input_type": record["input_type"],
                        "scientific_purpose": record["scientific_purpose"],
                        "cached_at": record["cached_at"],
                    },
                    "requested": {
                        "phase": requested_phase,
                        "hypothesis_name": str(hypothesis_name),
                        "input_type": requested_input_type,
                        "scientific_purpose": requested_purpose,
                        "age_s": round(age_s, 3),
                    },
                },
            )
            return None
        return record

    def discard_pending_preflight_record(self, *, reason: str) -> bool:
        """Pop the cached Continue resume record unread (D-158 one Resume, C2).

        The Resume that clears a contact block must leave the repeated Run no
        reuse path: its start scan is a fresh hardware transaction. Writes the
        same ``pending_preflight_record_discarded`` session-log entry as
        :meth:`consume_pending_preflight_record`, with ``reasons=[reason]``.
        Returns whether a record was present.
        """

        record = self._pending_preflight_record
        self._pending_preflight_record = None
        if record is None:
            return False
        self._pair_state_session_log(
            "pending_preflight_record_discarded",
            {
                "reasons": [str(reason)],
                "cached_for": {
                    "phase": record["phase"],
                    "hypothesis_name": record["hypothesis_name"],
                    "input_type": record["input_type"],
                    "scientific_purpose": record["scientific_purpose"],
                    "cached_at": record["cached_at"],
                },
            },
        )
        return True

    def resolve_boundary_contact_block(
        self,
        summary: dict,
        *,
        input_type: str,
        scientific_purpose: str = "",
        before_clear=None,
    ) -> dict:
        """Resolve a boundary-contact block (OF-08/J2) with a fresh scan.

        This is the distinct operator/recovery action requires --
        "no epoch of the next Run is retained until the operator has
        re-gelled/reseated and a fresh scan passes" -- separate from a
        normal Run start (``ProtocolConductor._run_automatic_impedance``
        refuses outright, before any measurement, while a block is active;
        see that method and ``eeg.protocol_execution.boundary_contact``).

        Evaluates ``summary`` under the same canonical acceptance decision
        (``evaluate_impedance_acceptance``, phase ``"pre"`` -- the role the
        next Run's boundary scan would occupy) used everywhere else in this
        module, so this recovery scan is judged by no new rule. If it
        passes, the block is cleared and the schedule is left clean for the
        next Run to (re)start; if it still fails, the block stays active
        with this attempt's channels/values recorded.

        ``before_clear`` (FR-01, optional) called with the active block only
        when the scan passed, before the block is cleared; an exception it
        raises propagates and leaves the block active. Default ``None`` leaves
        this method's behaviour unchanged.

        Returns
        -------
        dict
            ``{"resolved": bool, "verdict": <acceptance decision>,
            "block": <the block that was active, or None>}``.
        """

        # Deferred import: eeg.protocol_execution's package __init__ imports
        # from eeg.protocols (this module's own package), so a top-of-file
        # import here would risk a circular import during package
        # initialization. By the time this method is actually called (a
        # live route/test invocation, long after both packages finished
        # importing), the cycle risk is gone.
        from eeg.protocol_execution import boundary_contact

        verdict = self.evaluate_impedance_acceptance(
            "pre",
            summary,
            input_type=input_type,
            scientific_purpose=scientific_purpose,
        )
        passed = not (verdict.get("exclusion_reasons") or [])
        if passed and before_clear is not None:
            # FR-01: the caller's pair-generation supersession must be durable
            # BEFORE the block is cleared. If it raises, the block stays active
            # (fail closed) and the recovery can simply be retried.
            active = boundary_contact.active_block(self.base_dir)
            if active is not None:
                before_clear(active)
        cleared_block = boundary_contact.resolve_block_with_scan(
            self.base_dir, passed=passed
        )
        return {"resolved": bool(passed and cleared_block), "verdict": verdict, "block": cleared_block}

    def record_baseline_epoch(
        self,
        phase: str,
        *,
        start_marker: str,
        end_marker: str,
        start_lsl_timestamp: Optional[float],
        end_lsl_timestamp: Optional[float],
        planned_duration_s: float,
        actual_duration_s: float,
        headset_state: str,
    ) -> dict:
        """
        Persist a master-wrapper sleep-baseline epoch on the active run manifest.

        Parameters
        ----------
        phase : str
            Either 'pre' or 'post'.
        start_marker : str
            Exact LSL marker emitted at baseline start.
        end_marker : str
            Exact LSL marker emitted at baseline end.
        start_lsl_timestamp : float, optional
            LSL timestamp returned for the start marker.
        end_lsl_timestamp : float, optional
            LSL timestamp returned for the end marker.
        planned_duration_s : float
            Intended baseline duration in seconds.
        actual_duration_s : float
            Measured marker-to-marker duration in seconds.
        headset_state : str
            Expected headset display state during the epoch.

        Returns
        -------
        dict
            The stored baseline epoch entry.
        """
        if self.active_run is None:
            raise RuntimeError("No active protocol run for baseline epoch")

        normalized_phase = str(phase or "").strip().lower()
        if normalized_phase not in {"pre", "post"}:
            raise ValueError("Baseline epoch phase must be 'pre' or 'post'")

        entry = {
            "phase": normalized_phase,
            "recorded_at": _now(),
            "start_marker": str(start_marker),
            "end_marker": str(end_marker),
            "start_lsl_timestamp": start_lsl_timestamp,
            "end_lsl_timestamp": end_lsl_timestamp,
            "planned_duration_s": round(float(planned_duration_s), 6),
            "actual_duration_s": round(float(actual_duration_s), 6),
            "headset_state": str(headset_state or ""),
            "source": "continuous_eeg",
        }
        master = self._manifest.setdefault(
            "master_sequence",
            {
                "schema": "h1_master_operational_wrapper_v1",
                "baselines": {"pre": None, "post": None},
            },
        )
        master.setdefault("schema", "h1_master_operational_wrapper_v1")
        master.setdefault("baselines", {"pre": None, "post": None})
        master["baselines"][normalized_phase] = _json_safe(entry)
        self._manifest.setdefault("events", []).append(
            {
                "type": f"baseline_{normalized_phase}_epoch",
                "local_time": _now(),
                "lsl_timestamp": start_lsl_timestamp,
                "payload": _json_safe(entry),
            }
        )
        self._write_manifest()
        return entry

    def record_run_screenshot(self, entry: dict) -> dict:
        """
        Append a captured headset screengrab entry to the run manifest.

        Parameters
        ----------
        entry : dict
            The screengrab entry produced by ``eeg.run_screenshots.save_run_screenshot``
            (filename, sequence_index, condition, refresh_rate_hz, lsl_timestamp,
            validation, ...). A run-relative ``path`` is added here.

        Returns
        -------
        dict
            The stored (path-annotated) screenshot entry.
        """
        if self.active_run is None:
            raise RuntimeError("No active protocol run for screenshot record")
        stored = _json_safe(entry)
        stored["path"] = f"screenshots/{stored['filename']}" if stored.get("filename") else None
        stored["recorded_at"] = _now()
        self._manifest.setdefault("screenshots", []).append(stored)
        self._manifest.setdefault("events", []).append(
            {
                "type": "run_screenshot",
                "local_time": _now(),
                "lsl_timestamp": stored.get("lsl_timestamp"),
                "payload": stored,
            }
        )
        self._write_manifest()
        return stored

    def record_execution_plan(self, plan: dict) -> None:
        """
        Writes the sequence execution plan into the run state.

        Extracts the massive sequence array into a separate JSON file 
        (stimulus_sequence.json) and preserves a compact summary 
        within the root manifest to prevent bloated manifests.

        Parameters
        ----------
        plan : dict
            The execution plan details.
        """
        safe_plan = _json_safe(plan)
        structured_sequence = safe_plan.get("sequence") or []
        phase7a1 = bool(
            self.active_run is not None
            and self.active_run.config.get("phase7a1_attempt")
        )
        sequence = (
            [
                item.get("rate_hz") if isinstance(item, dict) else item
                for item in structured_sequence
            ]
            if phase7a1
            else structured_sequence
        )
        sequence_hash = sequence_payload_hash(sequence)
        sequence_file = "stimulus_sequence.json"

        if self.active_run is not None:
            sequence_payload = {
                "schema": "stimulus_sequence_v1",
                "run_id": self.active_run.run_id,
                "hypothesis_name": self.active_run.protocol.hypothesis_name,
                "created_at": _now(),
                "sequence_hash": sequence_hash,
                "sequence": sequence,
                "blocks": safe_plan.get("blocks") or [],
                "design": safe_plan.get("design") or {},
                "headset_model": safe_plan.get("headset_model"),
                "vr_backend": safe_plan.get("vr_backend"),
                "prng_seed": safe_plan.get("prng_seed"),
                "prng_algorithm": safe_plan.get("prng_algorithm"),
            }
            # Output the separate heavy JSON file
            (self.active_run.run_dir / sequence_file).write_text(
                json.dumps(_json_safe(sequence_payload), indent=2, sort_keys=True),
                encoding="utf-8",
            )
            self._manifest.setdefault("files", {})["stimulus_sequence"] = sequence_file

        # Filter the sequence out of the compact plan
        compact_plan = {
            key: value
            for key, value in safe_plan.items()
            if key not in {"sequence", "blocks"}
        }
        compact_plan["sequence_file"] = sequence_file
        compact_plan["sequence_hash"] = sequence_hash
        compact_plan["sequence_length"] = len(sequence)
        self._manifest["execution_plan"] = compact_plan

        # Ensure webxr provenance points to the correct file instead of embedding the array
        webxr = self._manifest.setdefault("webxr", {})
        webxr.pop("sequence", None)
        webxr["sequence_file"] = sequence_file
        webxr["sequence_hash"] = sequence_hash
        webxr["sequence_length"] = len(sequence)
        webxr["sequence_source"] = "stimulus_sequence_file"

        provenance = self._manifest.setdefault("provenance", {})
        provenance["stimulus_sequence_file"] = sequence_file
        provenance["stimulus_sequence_hash"] = sequence_hash
        if plan.get("headset_model"):
            provenance["headset_model"] = plan.get("headset_model")
        if plan.get("vr_backend"):
            provenance["vr_backend"] = plan.get("vr_backend")
        if plan.get("prng_seed") is not None:
            provenance["prng_seed"] = plan.get("prng_seed")
            
        self._write_manifest()

    def record_manifest_event(self, event_type: str, payload: Optional[dict] = None) -> dict:
        """
        Manually injects an event into the run manifest sequence.

        Parameters
        ----------
        event_type : str
            The type/name of the event.
        payload : dict, optional
            Data associated with the event.

        Returns
        -------
        dict
            The logged event structure.
        """
        entry = self._append_manifest_event(event_type, payload)
        self._write_manifest()
        return entry

    def record_manifest_event_held(self, event_type: str, payload: Optional[dict] = None) -> dict:
        """Record an event like ``record_manifest_event`` but hold the file write.

        The event enters the in-memory manifest at once, at the same point, in
        the same order and with the same content as ``record_manifest_event``;
        only the whole-manifest rewrite is held. The held event reaches disk with
        the next whole-manifest write made for any reason (the next ordinary
        event, ``flush_held_manifest_write``, or the stop write), so the
        final file is byte-identical to writing at once.

        For events recorded between two timing markers that are due at (almost)
        the same instant: the conductor's filter-isolation guard events, whose
        rewrite of a file that grows to several MB per Run held the event loop
        0.4-1.0 s and made REFRESH_STABILIZATION_START late (TV Runs 1-2,
        /09).

        Durability: until that next write the file on disk is the previous
        complete manifest (atomic replace), so a hard crash in the window loses
        only the held events from this file; the markers themselves are already
        in the marker journal.
        """
        entry = self._append_manifest_event(event_type, payload)
        self._manifest_held_write_pending = True
        return entry

    def flush_held_manifest_write(self) -> None:
        """Write the manifest once if a held event has not reached disk yet."""
        if getattr(self, "_manifest_held_write_pending", False):
            self._write_manifest()

    def _append_manifest_event(self, event_type: str, payload: Optional[dict]) -> dict:
        entry = {
            "type": str(event_type),
            "local_time": _now(),
            "lsl_timestamp": None,
            "payload": _json_safe(payload or {}),
        }
        self._manifest.setdefault("events", []).append(entry)
        recoveries = _merge_radio_link_recoveries(
            self._manifest.get("radio_link_recoveries"), entry["payload"]
        )
        if recoveries is not None:
            self._manifest["radio_link_recoveries"] = recoveries
        return entry

    def record_semantic_marker_evidence(self, evidence: dict) -> None:
        if self.active_run is None:
            return
        relative = (
            "raw/host_events/semantic_markers/evidence.v2.jsonl"
            if is_simple_run_manifest(self.active_run.run_dir)
            else "semantic_markers/evidence.v2.jsonl"
        )
        append_jsonl(self.active_run.run_dir / relative, _json_safe(evidence))
        self._manifest.setdefault("files", {})["semantic_marker_evidence"] = relative

    def record_host_condition_event(self, event: dict) -> None:
        if self.active_run is None:
            return
        relative = (
            "raw/host_events/condition_events.v2.jsonl"
            if is_simple_run_manifest(self.active_run.run_dir)
            else "host_events/condition_events.v2.jsonl"
        )
        append_jsonl(self.active_run.run_dir / relative, _json_safe(event))
        self._manifest.setdefault("files", {})["host_condition_events"] = relative

    @staticmethod
    def _frozen_display_rate_limit_hz(run) -> float | None:
        """Decision of 2026-11-29: the display-rate limit this Run's Main attempt froze from the
        signed quality-limits record (``purpose_snapshot.operational_authorities``), else
        ``None`` (a Run that froze no threshold set). Read-only; never raises."""

        try:
            from eeg.operational_qc.thresholds import signed_display_rate_limit

            frozen = (
                ((getattr(run, "config", None) or {}).get("purpose_snapshot") or {}).get("operational_authorities") or {}
            ).get("operational_qc_thresholds")
            entry = signed_display_rate_limit(frozen)
            return float(entry["value"]) if entry is not None else None
        except Exception:  # noqa: BLE001 -- the block is recorded only; it falls back by name
            return None

    def _record_display_rates(self, run) -> None:
        """pm256 (F): judge the Run mean of the verified quest_refresh windows per
        condition against the declared rates and write the ``display_rates`` block
        into the Run manifest (``run_manifest.json``). Never breaks the Run's close:
        a failure to record is kept as a warning on this Run's manifest."""

        try:
            from vr.declared_rate_check import run_display_rates_block

            block = run_display_rates_block(
                str(run.run_id), list(self._manifest.get("quest_refresh_results") or []),
                signed_limit_hz=self._frozen_display_rate_limit_hz(run),
            )
            self.attempt_registry.provenance.record_display_rates(run.run_dir, block)
        except Exception as exc:  # noqa: BLE001 -- recorded, never raised from stop
            logger.error("Could not record the Run's display rates: %s", exc)
            self._manifest.setdefault("warnings", []).append({
                "code": "display_rates_unrecorded",
                "message": f"{type(exc).__name__}: {exc}",
            })

    def record_quest_refresh_result(self, summary: dict) -> None:
        """Upsert an append-compatible Phase 6B result summary by revision."""

        revision = int(summary.get("refresh_revision") or 0)
        items = self._manifest.setdefault("quest_refresh_results", [])
        replacement = _json_safe(summary)
        for index, item in enumerate(items):
            if int(item.get("refresh_revision") or 0) == revision:
                items[index] = replacement
                break
        else:
            items.append(replacement)
        self._write_manifest()

    def record_timing_qc_interval(self, row: dict, summary: dict) -> None:
        """
        Logs a quality control interval representing stimulus precision.

        Parameters
        ----------
        row : dict
            Metrics about a specific time-slice of presentation.
        summary : dict
            Cumulative quality status across all intervals so far.
        """
        if self.active_run is None:
            return
        rows = self._manifest.setdefault("timing_qc_intervals", [])
        safe_row = _json_safe(row)
        rows.append(safe_row)
        self._manifest["timing_qc"] = _json_safe(summary)

        # Persist one bounded append-only row on the timing path.  Rewriting
        # cumulative CSV/JSON exports plus the complete run manifest here made
        # every following refresh-stabilization boundary start late.  The
        # cumulative exports are regenerated once during run finalization.
        append_jsonl(self.active_run.run_dir / TIMING_QC_JOURNAL, safe_row)
        self._manifest.setdefault("files", {})["timing_qc_journal"] = TIMING_QC_JOURNAL

    def _write_timing_qc_exports(self, run: ProtocolRun) -> None:
        """
        Dumps the accumulated timing quality-control data to discrete files.

        Parameters
        ----------
        run : ProtocolRun
            The run being exported.
        """
        rows = [
            item
            for item in (self._manifest.get("timing_qc_intervals") or [])
            if isinstance(item, dict)
        ]
        summary = self._manifest.get("timing_qc") if isinstance(self._manifest.get("timing_qc"), dict) else {}
        if not rows and not summary:
            return

        # Deferred import: eeg.protocol_execution's package imports eeg.protocols.
        from eeg.protocol_execution.shared import TIMING_QC_SCHEMA

        csv_path = run.run_dir / TIMING_QC_CSV
        json_path = run.run_dir / TIMING_QC_JSON
        
        # Write CSV row-based export
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=TIMING_QC_FIELDNAMES)
            writer.writeheader()
            for row in rows:
                writer.writerow({key: row.get(key) for key in TIMING_QC_FIELDNAMES})

        # Write detailed JSON block
        json_path.write_text(
            json.dumps(
                _json_safe(
                    {
                        # v2 records the levels used (summary["levels"]).
                        "schema": TIMING_QC_SCHEMA,
                        "run_id": run.run_id,
                        "hypothesis_name": run.protocol.hypothesis_name,
                        "created_at": _now(),
                        "summary": summary,
                        "intervals": rows,
                    }
                ),
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        
        # Register the files in the manifest
        files = self._manifest.setdefault("files", {})
        files["timing_qc_csv"] = TIMING_QC_CSV
        files["timing_qc_json"] = TIMING_QC_JSON

    def _write_interval_exports(self, run: ProtocolRun) -> None:
        """
        Computes and exports marker-aligned stimulus epoch boundaries.

        Parameters
        ----------
        run : ProtocolRun
            The run being exported.
        """
        # Calculate intervals based on accumulated condition markers
        intervals = _protocol_intervals_from_manifest(self._manifest)
        if not intervals:
            return

        csv_path = run.run_dir / "epoch_intervals.csv"
        json_path = run.run_dir / "epoch_intervals.json"
        
        # Standard schema for the resulting interval table
        fieldnames = [
            "interval_type",
            "analysis_role",
            "exclude_reason",
            "sequence_index",
            "condition_id",
            "visual_state",
            "rate_hz",
            "from_rate_hz",
            "to_rate_hz",
            "boundary_index",
            "rate_changed",
            "start_lsl_timestamp",
            "end_lsl_timestamp",
            "duration_s",
        ]
        
        # Output as CSV
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for interval in intervals:
                writer.writerow({key: interval.get(key) for key in fieldnames})

        # Output as JSON payload
        json_path.write_text(
            json.dumps(_json_safe({"intervals": intervals}), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        
        # Register the outputs in the manifest
        files = self._manifest.setdefault("files", {})
        files["epoch_intervals"] = csv_path.name
        files["epoch_intervals_json"] = json_path.name
        self._manifest["epoch_interval_summary"] = {
            "count": len(intervals),
            "stimulus_epoch_count": sum(1 for item in intervals if item.get("interval_type") == "stimulus_epoch"),
            "excluded_refresh_stabilization_count": sum(
                1 for item in intervals if item.get("interval_type") == "refresh_stabilization"
            ),
            "source": "host_lsl_markers",
        }
    def attach_manual_sd_file(self, run_dir: Path, file_path: Path) -> dict:
        """
        Manually attaches an SD file to a protocol run folder.

        Parameters
        ----------
        run_dir : Path
            The target run directory.
        file_path : Path
            The file to attach.

        Returns
        -------
        dict
            The final attachment status dictionary.
        """
        # (review S2) a Run of an ended campaign takes no card file. Same rule as the
        # drop-zone scan (fail closed); raises CampaignClosedError before anything is written.
        CampaignClosureReader(self.base_dir).refuse_if_closed(Path(run_dir))
        attached = attach_sd_file_to_run(run_dir, file_path, provenance="manual_upload")
        status = {
            "status": "complete",
            "phase": "manual_upload",
            "provenance": "manual_upload",
            "raw_file": attached["raw_file"],
            "parsed_file": attached.get("parsed_file"),
            "marked_file": attached.get("marked_file"),
            "marker_alignment": attached.get("marker_alignment"),
            "size_bytes": attached["size_bytes"],
            "completed_at": _now(),
        }
        self._update_manifest_file_ordered(run_dir, {"sd_card": {"transfer_status": status}})
        SDIngestService._write_status(run_dir, status)
        return status

    def _initial_manifest(self, run: ProtocolRun, board_manager) -> dict:
        """
        Builds the baseline manifest dictionary when a run starts.

        Parameters
        ----------
        run : ProtocolRun
            The initialized run object.
        board_manager : object
            The hardware board manager.

        Returns
        -------
        dict
            The initial manifest structure.
        """
        simple = is_simple_run_manifest(run.run_dir)
        wireless_prefix = "raw/wireless/" if simple else ""
        host_prefix = "raw/host_events/" if simple else ""
        return {
            "run_id": run.run_id,
            "hypothesis_name": run.protocol.hypothesis_name,
            "status": run.status,
            "started_at": run.started_at,
            "stopped_at": None,
            "abort_reason": None,
            "analysis_active": True,
            "protocol": run.protocol.to_dict(),
            "config": run.config,
            "dataset": {
                "active_for_analysis": True,
                "repetition_note": run.config.get("repetition_note") or run.config.get("notes"),
                "operator_label": run.config.get("operator_label"),
                "updated_at": run.started_at,
            },
            "files": {
                "continuous_eeg": f"{wireless_prefix}continuous_eeg.csv",
                "markers": f"{host_prefix}lsl_markers.csv",
                "parameters": f"{host_prefix}run_parameters.json",
                "sd_card_dir": "sd_card",
                "screenshots_dir": "screenshots",
                "quest_refresh_evidence": "quest_refresh/evidence.v1.jsonl",
                "quest_refresh_diagnostics": "quest_refresh/diagnostics.v1.jsonl",
                "recording_integrity_dir": f"{wireless_prefix}recording_integrity",
                "semantic_marker_evidence": f"{host_prefix}semantic_markers/evidence.v2.jsonl",
                "host_condition_events": f"{host_prefix}condition_events.v2.jsonl",
            },
            "sources": {
                "lsl": {
                    "sample_rate_hz": int(getattr(board_manager, "sample_rate", 0) or 0),
                    "source": getattr(board_manager, "source_mode", "unknown"),
                },
                "sd_card": {
                    "sample_rate_hz": int(getattr(board_manager, "sd_sample_rate", 250) or 250),
                    # the synthetic runtime writes a physical v3.1.2 card
                    # and says so; absent for every other source (LSL source decides).
                    **(
                        {
                            "source_kind": board_manager.sd_source_kind,
                            "synthetic": True,
                        }
                        if isinstance(getattr(board_manager, "sd_source_kind", None), str)
                        and board_manager.sd_source_kind
                        else {}
                    ),
                },
            },
            "provenance": self.provenance_builder.build(run, board_manager),
            "sd_card": {
                "status": "not_started",
                "duration": run.config.get("sd_duration"),
                "duration_auto": bool(run.config.get("sd_duration_auto")),
                "duration_auto_reason": run.config.get("sd_duration_auto_reason"),
                "expected_filename": run.config.get("expected_sd_filename"),
                "expected_filenames": list(run.config.get("expected_sd_filenames") or []),
                "transfer_status": None,
                "operator_file_state": self._sd_operator_file_state(
                    "not_acknowledged"
                ),
            },
            "events": [],
            "condition_events": [],
            "quest_refresh_results": [],
            "master_sequence": {
                "schema": "h1_master_operational_wrapper_v1",
                "baselines": {"pre": None, "post": None},
            },
        }

    def _webxr_launch_config(self, run: ProtocolRun) -> dict:
        """
        Generates the WebXR launch parameters needed to start the browser experiment.

        Parameters
        ----------
        run : ProtocolRun
            The run configuration context.

        Returns
        -------
        dict
            A dictionary containing the generated URL and query parameters.
        """
        protocol = run.protocol
        default_duration_s = (
            DRILL_PROTOCOL_BLOCK_DURATION_S
            if bool(run.config.get("drill_timing", False))
            else DEFAULT_PROTOCOL_BLOCK_DURATION_S
        )
        duration_s = float(
            run.config.get("block_duration_s") or run.config.get("duration_s") or default_duration_s
        )
        ordered_rates = list(run.config.get("presentation_order_rates") or protocol.rates)
        primary_rate = int(ordered_rates[0])
        prng_seed = run.config.get("prng_seed") or protocol.prng_seed
        
        # Format the protocol name safely for the URL
        protocol_param = "aliasing" if protocol.hypothesis_name == ALIASING_HYPOTHESIS else protocol.hypothesis_name
        
        # Build URL query arguments
        params = {
            "mode": "protocol",
            "control": "backend",
            "protocol": protocol_param,
            "session": run.run_id,
            "rate": str(primary_rate),
            "rates": ",".join(str(rate) for rate in ordered_rates),
            "colors": ",".join(protocol.visual_states),
            "dur": _format_number(duration_s),
        }
        if prng_seed:
            params["seed"] = prng_seed

        return {
            "mode": "protocol",
            "control": "backend",
            "hypothesis_name": protocol.hypothesis_name,
            "session_id": run.run_id,
            "rate_hz": primary_rate,
            "rates": ordered_rates,
            "visual_states": list(protocol.visual_states),
            "duration_s": duration_s,
            "prng_seed": prng_seed,
            "prng_algorithm": PRNG_ALGORITHM if prng_seed else None,
            "presentation_order_method": run.config.get("presentation_order_method"),
            "presentation_order_rates": list(run.config.get("presentation_order_rates") or []),
            "aliasing_sequence": run.config.get("aliasing_sequence"),
            "stimulus_payload_url": "/api/protocols/aliasing_nyquist_proof/stimulus_payload"
            if protocol.hypothesis_name == ALIASING_HYPOTHESIS
            else None,
            "launch_url": f"vr.html?{urlencode(params)}",
        }

    def _write_parameters(self, run: ProtocolRun) -> None:
        """
        Persists the initial run parameters to a JSON file.

        Parameters
        ----------
        run : ProtocolRun
            The active run context.
        """
        path = (
            run.run_dir / "raw" / "host_events" / "run_parameters.json"
            if is_simple_run_manifest(run.run_dir)
            else run.run_dir / "run_parameters.json"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                _json_safe(
                    {
                        "run_id": run.run_id,
                        "hypothesis_name": run.protocol.hypothesis_name,
                        "created_at": run.started_at,
                        "parameters": run.config,
                        "protocol": run.protocol.to_dict(),
                    }
                ),
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )

    def _start_sd_recording(self, board_manager, run_config: dict) -> None:
        """
        Sends the appropriate character command to start SD card recording.

        Parameters
        ----------
        board_manager : object
            The hardware board manager instance.
        run_config : dict
            Configuration including the SD duration.
        """
        duration = str(
            self._physical_sd_duration(board_manager, run_config)
            or run_config.get("sd_duration")
            or DEFAULT_SD_DURATION
        )
        command = SD_COMMANDS.get(duration)
        if command is None:
            self._manifest["sd_card"].update({"status": "disabled", "reason": f"Invalid SD duration '{duration}'"})
            return

        try:
            # Handle emulator branch safely
            if getattr(board_manager, "is_emulator", False) and hasattr(board_manager, "start_emulated_sd_recording"):
                result = board_manager.start_emulated_sd_recording(
                    duration,
                    run_id=self._manifest.get("run_id"),
                    hypothesis_name=self._manifest.get("hypothesis_name"),
                )
                self._manifest["sd_card"].update({"status": "recording", "command": command, "emulator": result})
                path = result.get("path") or (result.get("emulator") or {}).get("sd_card", {}).get("path")
                if path:
                    self._manifest["sd_card"]["expected_filename"] = Path(path).name
                    self._manifest["sd_card"]["operator_file_state"] = (
                        self._sd_operator_file_state("file_open_acknowledged")
                    )
                return

            # A physical Run's ownership is generation-bound and establishes both
            # marker/AUX mode and the exact SD filename while stopped. The
            # ACQUISITION purpose picks the board path by profile lookup
            # (``eeg.contracts.purpose.PHYSICAL_START_PROFILES``): a purpose with
            # no profile is refused before any board command.
            if getattr(board_manager, "source_mode", None) == "hardware":
                profile = self._physical_profile_for_run(run_config)
                if profile is None:
                    raise RuntimeError(
                        _hardware_purpose_refusal(
                            str(run_config.get("scientific_purpose") or "").strip().upper()
                        )
                    )
                self._start_physical_sd_recording(board_manager, run_config, command, profile)
                return

            # Retain the non-physical test/provisional branch.
            board = getattr(board_manager, "board", None)
            sender = getattr(board_manager, "send_board_command", None)
            if board is not None and callable(sender):
                sender(command, provenance="protocol_sd_start")
                self._manifest["sd_card"].update({"status": "recording", "command": command})
            elif board is not None and hasattr(board, "config_board"):
                board.config_board(command)
                self._manifest["sd_card"].update({"status": "recording", "command": command})
            else:
                self._manifest["sd_card"].update({"status": "unavailable", "reason": "Board is not available"})
        except Exception as exc:
            logger.exception("Could not start SD recording for protocol run.")
            session = dict(getattr(board_manager, "physical_sd_session", {}) or {})
            hardware = getattr(board_manager, "source_mode", None) == "hardware"
            # on a hardware source, copy the board's lifecycle
            # record only when it is THIS Run's (formal identity for Main,
            # technical identity for technical-validation); otherwise this
            # Run's record carries its own refusal and nothing of another Run.
            if not hardware or self._physical_session_belongs_to_run(session, run_config):
                self._manifest["sd_card"].update({
                    "status": "failed",
                    "reason": str(exc),
                    "command": command,
                    "response": session.get("response"),
                    "expected_filename": session.get("expected_filename"),
                    "connection_generation": session.get("connection_generation"),
                    "connection_identity": session.get("connection_identity"),
                    "open_state": session.get("open_state", "unknown"),
                    "marker_mode_command": session.get("marker_mode_command"),
                    "marker_mode_response": session.get("marker_mode_response"),
                    "cleanup_errors": session.get("cleanup_errors", []),
                    "start_path_classification": session.get("start_path_classification"),
                    "formal_attempt_identity": session.get("formal_attempt_identity"),
                    "predecessor_qualification": session.get("predecessor_qualification"),
                    "start_fence_validation": session.get("start_fence_validation"),
                    "sd_card_session_identity": session.get("sd_card_session_identity"),
                    "acknowledged_filename_unique": session.get(
                        "acknowledged_filename_unique"
                    ),
                    "operator_file_state": self._sd_operator_file_state(
                        "not_acknowledged"
                    ),
                })
            else:
                self._manifest["sd_card"].update({
                    "status": "failed",
                    "reason": str(exc),
                    "command": command,
                    "response": None,
                    "expected_filename": None,
                    "connection_generation": None,
                    "connection_identity": None,
                    "open_state": "not_opened_by_this_run",
                    "marker_mode_command": None,
                    "marker_mode_response": None,
                    "cleanup_errors": [],
                    "start_path_classification": None,
                    "formal_attempt_identity": None,
                    "predecessor_qualification": None,
                    "start_fence_validation": None,
                    "sd_card_session_identity": None,
                    "acknowledged_filename_unique": None,
                    "physical_session_owned_by_this_run": False,
                    "operator_file_state": self._sd_operator_file_state(
                        "not_acknowledged"
                    ),
                })
            # methodology: a refused (or failed) reconnect-continuation start
            # keeps the evidence the board judged, reason codes included, in this
            # Run's card record. From the refusal itself (refused before any board
            # command, so the board's lifecycle record is not this Run's), else from
            # this Run's own lifecycle record (a failure inside the start window).
            # Additive: absent for every start that was not a continuation.
            refusal_evidence = getattr(exc, "reconnect_continuation", None)
            if not isinstance(refusal_evidence, dict) and (
                hardware and self._physical_session_belongs_to_run(session, run_config)
            ):
                refusal_evidence = session.get("reconnect_continuation")
            if isinstance(refusal_evidence, dict):
                self._manifest["sd_card"]["reconnect_continuation"] = dict(refusal_evidence)
            # A2: the same for a later attempt of Run 1 (refused before any board
            # command, or a failure inside the window after its authority passed).
            later_evidence = getattr(exc, "run1_later_attempt", None)
            if not isinstance(later_evidence, dict) and (
                hardware and self._physical_session_belongs_to_run(session, run_config)
            ):
                later_evidence = session.get("run1_later_attempt")
            if isinstance(later_evidence, dict):
                self._manifest["sd_card"]["run1_later_attempt"] = dict(later_evidence)
            profile = self._physical_profile_for_run(run_config)
            if hardware and profile is not None and profile.run_label_fields:
                self._manifest["sd_card"].update(
                    self._physical_run_label_fields(profile, run_config)
                )
            if hardware:
                raise

    @staticmethod
    def start_failure_abort_details(sd_card: Any, abort_reason: str) -> dict:
        """The details a failed Run start's ABORTED transition records (``start``).

        A2: ``board_start_window_entered`` says, from the
        Run's own card record written by ``_start_sd_recording``'s failure branch,
        whether the board opened its start window for this Run:

        * ``True``: the card record holds the board's own lifecycle record for this Run
          (a start path is named), which the board makes only once its start authority
          passed and the window opened (the window's first act is the stream stop);
        * ``False``: the card record says the board's lifecycle record was not this
          Run's (``physical_session_owned_by_this_run: False``) refused before any
          board command;
        * ``None``: neither (a non-hardware source, or no card record) unknown.

        The Run 1 later-attempt authority reads it back from the attempt registry: an
        attempt refused before the board never becomes the identity anchor; ``None``
        can be the anchor (fail closed). It is a record, not a limit (no
        campaign-level cap on Run 1 attempts)."""

        entered: bool | None = None
        if isinstance(sd_card, dict):
            if sd_card.get("start_path_classification"):
                entered = True
            elif sd_card.get("physical_session_owned_by_this_run") is False:
                entered = False
        return {"abort_reason": abort_reason, "board_start_window_entered": entered}

    @classmethod
    def _physical_sd_duration(cls, board_manager, run_config: dict) -> str | None:
        """The SD preset a Run on a hardware source must open: its purpose
        profile's ``sd_duration``. ``None`` for every non-physical source (the
        emulator keeps its auto recommendation) and for a purpose with no
        physical profile (refused on hardware before any board command)."""

        if getattr(board_manager, "source_mode", None) != "hardware":
            return None
        profile = cls._physical_profile_for_run(run_config)
        return profile.sd_duration if profile is not None else None

    def _validated_diagnostic_session(self, session, run_config: dict) -> dict:
        """D-WALK-1: the timing check's diagnostic session, checked before any side
        effect. Refused (RuntimeError, nothing sent to the board) unless it is exactly
        ``{workflow_profile, workflow_id}`` for the timing profile, the Run is a
        technical-validation Run with no attempt record and no allocation, and the
        workflow id names an OPEN (queued or running) timing-check record in the
        server's technical-workflow store."""

        information = (
            isinstance(session, dict)
            and session.get("workflow_profile") == DIAGNOSTIC_INFORMATION_WORKFLOW_PROFILE
        )
        label = "clock-timing information recording" if information else "Cyton-Daisy timing check"

        def refuse(reason: str) -> RuntimeError:
            if information:
                return RuntimeError(
                    f"The clock-timing information recording was refused: {reason} "
                    f"{_DIAGNOSTIC_NOTHING_SENT}"
                )
            return RuntimeError(
                f"The Cyton-Daisy timing check's recording was refused: {reason} "
                f"{_DIAGNOSTIC_NOTHING_SENT}"
            )

        if not isinstance(session, dict) or set(session) != {"workflow_profile", "workflow_id"}:
            raise refuse(f"its {label} session is malformed." if information else "its timing check session is malformed.")
        profile_id = session.get("workflow_profile")
        workflow_id = str(session.get("workflow_id") or "").strip()
        if profile_id not in _DIAGNOSTIC_WORKFLOW_PROFILES or not workflow_id:
            raise refuse(f"it does not name a {label}." if information else "it does not name a Cyton-Daisy timing check.")
        # Read from the purpose's physical profile, never a purpose literal: only a
        # purpose whose Runs can never count for Main (technical validation) may
        # carry a diagnostic session.
        purpose_profile = self._physical_profile_for_run(run_config)
        if purpose_profile is None or not purpose_profile.refuses_main_eligible_records:
            raise refuse(
                f"a {label} is always a technical-validation recording." if information
                else "a timing check is always a technical-validation recording."
            )
        if run_config.get("phase7a1_attempt") not in (None, {}):
            raise refuse(
                f"a {label} never carries an attempt record (a Run with one starts "
                "through its own attempt)." if information else
                "a timing check never carries an attempt record (a Run with one starts "
                "through its own attempt)."
            )
        if run_config.get("frozen_allocation") not in (None, {}):
            raise refuse(
                f"a {label} never carries a frozen allocation." if information
                else "a timing check never carries a frozen allocation."
            )
        store = self.information_workflow_store if information else self.technical_workflow_store
        if store is None:
            raise refuse(f"the server has no {label} records to match it against.")
        try:
            record = store.status(workflow_id)
        except Exception:
            record = None
        if not (
            isinstance(record, dict)
            and record.get("workflow_id") == workflow_id
            and record.get("workflow_profile") == profile_id
            and record.get("status") in _DIAGNOSTIC_OPEN_STATES
        ):
            if information:
                raise refuse(f"no open {label} named {workflow_id} is on record.")
            raise refuse(f"no open Cyton-Daisy timing check named {workflow_id} is on record.")
        return {"workflow_profile": profile_id, "workflow_id": workflow_id}

    @staticmethod
    def _physical_profile_for_run(run_config: dict) -> PhysicalStartProfile | None:
        """The Run's physical-start profile, from its declared purpose, or
        ``None`` when that purpose has no physical board path."""

        return physical_start_profile(str(run_config.get("scientific_purpose") or ""))

    @staticmethod
    def _physical_run_identity(profile: PhysicalStartProfile, run_config: dict) -> str:
        """This Run's own session identity under ``profile`` (Main: its attempt
        key; technical-validation: its own attempt directory, unique per attempt
        and per workflow/campaign), or ``""`` when its attempt record has none.

        D-WALK-1: a technical-validation Run with NO attempt record whose config
        carries the timing check's diagnostic session (stored only by ``start``)
        has the identity ``TECHNICAL_VALIDATION:diagnostic:<workflow_id>``. The
        start, the ownership check and the SD close all read this one function."""

        attempt = run_config.get("phase7a1_attempt")
        if not isinstance(attempt, dict):
            workflow_id = _diagnostic_workflow_id(run_config)
            # Only a purpose whose Runs can never count for Main (technical
            # validation) has a diagnostic identity; read from its profile.
            if workflow_id and profile.refuses_main_eligible_records:
                return f"{profile.purpose.value}:{DIAGNOSTIC_IDENTITY_TAG}:{workflow_id}"
            return ""
        value = (
            str(attempt.get(profile.run_identity_attempt_field) or "").strip()
            if isinstance(attempt, dict)
            else ""
        )
        if value and profile.run_identity_purpose_prefixed:
            return f"{profile.purpose.value}:{value}"
        return value

    @staticmethod
    def _marked_chain_session_identity(run_config: dict) -> str:
        """The Run's session identity when its purpose has its own marked
        session chain (technical-validation), else ``""``."""

        profile = ProtocolRunManager._physical_profile_for_run(run_config)
        if profile is None or profile.session_chain_id is None:
            return ""
        return ProtocolRunManager._physical_run_identity(profile, run_config)

    def _physical_session_belongs_to_run(self, session: dict, run_config: dict) -> bool:
        """Whether the board's current lifecycle record is this Run's own."""

        profile = self._physical_profile_for_run(run_config)
        if profile is None:
            return False
        identity = self._physical_run_identity(profile, run_config)
        return bool(
            identity
            and physical_start_profile_for_session(session) is profile
            and session.get(profile.identity_field) == identity
        )

    def _physical_run_label_fields(self, profile: PhysicalStartProfile, run_config: dict) -> dict:
        """The labels this purpose puts on its Run's durable SD record (none for Main)."""

        identity = self._physical_run_identity(profile, run_config) or None
        return {
            key: identity if value == RUN_IDENTITY_PLACEHOLDER else value
            for key, value in profile.run_label_fields
        }

    # ---- physical start fence: shared by every purpose

    @staticmethod
    def _physical_start_evidence(result: dict) -> dict:
        """The next-start fence evidence read back from one physical start."""

        return {
            "next_stream_stop_confirmed": result.get("stream_stop_confirmed") is True,
            "next_host_buffer_drain_confirmed": (
                result.get("start_host_board_buffer_drained") is True
            ),
            "pre_marker_mode_query": result.get("pre_marker_mode_query"),
            "marker_set_acknowledgement_exact": (
                result.get("marker_mode_set_acknowledgement_observed") is True
            ),
            "post_marker_mode_query": result.get("post_marker_mode_query"),
            "sd_open_acknowledgement_exact": bool(
                isinstance(result.get("sd_open_response_evidence"), dict)
                and result["sd_open_response_evidence"].get("sd_open_result")
                == "opened"
                and result["sd_open_response_evidence"].get("obci_filename")
                == result.get("expected_filename")
            ),
            "sd_open_filenames": [result.get("expected_filename")],
            "stream_restart_confirmed": (
                result.get("stream_restart_confirmed") is True
            ),
        }

    @staticmethod
    def _physical_initial_start_fence(
        result: dict,
        start_evidence: dict,
        *,
        classification: str,
        identity_matches: bool,
        reason_prefix: str,
    ) -> dict:
        """Direct one-shot fence for a start with no qualified predecessor."""

        direct_predicates = (
            start_evidence["next_stream_stop_confirmed"],
            start_evidence["next_host_buffer_drain_confirmed"],
            start_evidence["pre_marker_mode_query"] == "default",
            result.get("marker_mode_command_invoked") is True,
            start_evidence["marker_set_acknowledgement_exact"],
            start_evidence["post_marker_mode_query"] == "marker",
            start_evidence["sd_open_acknowledgement_exact"],
            bool(
                len(start_evidence["sd_open_filenames"]) == 1
                and re.fullmatch(
                    r"OBCI_[0-9A-F]{2}\.TXT",
                    str(start_evidence["sd_open_filenames"][0] or ""),
                )
            ),
            start_evidence["stream_restart_confirmed"],
            result.get("qualified_predecessor") is None,
            identity_matches,
        )
        return {
            "schema_version": "experiment1_cyton_initial_start_fence.v1",
            "path_classification": classification,
            "passed": all(direct_predicates),
            "reason_code": (
                f"{reason_prefix}_passed"
                if all(direct_predicates)
                else f"{reason_prefix}_incomplete"
            ),
            "evidence": start_evidence,
        }

    @staticmethod
    def _physical_inter_run_start_fence(
        result: dict, start_evidence: dict, *, classification: str
    ) -> dict:
        """The frozen stopped-boundary (inter-Run) fence for a start that
        entered with the stream already stopped behind a qualified predecessor."""

        predecessor = result.get("qualified_predecessor")
        if not isinstance(predecessor, dict):
            raise RuntimeError("Qualified subsequent start lacks predecessor evidence")
        inter_run_evidence = {
            "previous_j_confirmed": (
                predecessor.get("previous_j_confirmed") is True
            ),
            "previous_j_outcome": predecessor.get("previous_j_outcome"),
            "previous_default_restore_ack_exact": (
                predecessor.get("previous_default_restore_ack_exact") is True
            ),
            **start_evidence,
        }
        from eeg.acquisition.main_collection import (
            validate_inter_run_default_mode_fence,
        )

        fence_validation = validate_inter_run_default_mode_fence(
            inter_run_evidence
        )
        fence_validation["path_classification"] = classification
        return fence_validation

    def _physical_sd_card_open_record(
        self, command: str, result: dict, fence_validation: dict
    ) -> dict:
        """The Run's durable ``sd_card`` record after an acknowledged open.

        methodology: a reconnect-continuation start also keeps the evidence
        the board judged (``reconnect_continuation``: ``previous_connection_source``
        ``process`` or ``registry_checkpoint``, ``release_basis``, the board identity
        compared, the last Main attempt, the claim), so the method record can list
        which Main Runs started on which proof. Additive: absent for an initial or
        subsequent start (readers use ``.get``)."""

        continuation = result.get("reconnect_continuation")
        record = {
            "status": "recording",
            "command": command,
            "response": result.get("response"),
            "expected_filename": result.get("expected_filename"),
            "connection_generation": result.get("connection_generation"),
            "connection_identity": result.get("connection_identity"),
            "open_state": result.get("open_state"),
            "marker_mode_command": result.get("marker_mode_command"),
            "marker_mode_response": result.get("marker_mode_response"),
            "stream_restart_confirmed": result.get("stream_restart_confirmed"),
            "start_path_classification": result.get("start_path_classification"),
            "formal_attempt_identity": result.get("formal_attempt_identity"),
            "predecessor_qualification": result.get("predecessor_qualification"),
            "start_fence_validation": fence_validation,
            "sd_card_session_identity": result.get("sd_card_session_identity"),
            "acknowledged_filename_unique": result.get(
                "acknowledged_filename_unique"
            ),
            "operator_file_state": self._sd_operator_file_state(
                "file_open_acknowledged"
            ),
        }
        if isinstance(continuation, dict):
            record["reconnect_continuation"] = dict(continuation)
        # A2: a later attempt of Run 1 keeps the evidence the board judged
        # (the Run 1 identity anchor, the claim). Additive.
        later_attempt = result.get("run1_later_attempt")
        if isinstance(later_attempt, dict):
            record["run1_later_attempt"] = dict(later_attempt)
        # (a) Design Y: a start on a connection that held a Main record with no
        # qualified predecessor keeps the evidence the board judged (the retained
        # attempt, how its SD file ended). Additive.
        main_authority = result.get("main_start_authority")
        if isinstance(main_authority, dict):
            record["main_start_authority"] = dict(main_authority)
        return record

    # ---- the one physical Run start (profile-driven)

    def _physical_start_context(self, profile: PhysicalStartProfile, run_config: dict) -> dict:
        """Build the start context the purpose's profile requires from the Run's
        frozen records, refusing (before any board command) a Run record that
        breaks the purpose's identity rule."""

        messages = profile.messages
        attempt = run_config.get("phase7a1_attempt")
        allocation = run_config.get("frozen_allocation")
        if profile.refuses_main_eligible_records:
            if bool(run_config.get("main_experiment_slot_eligible")):
                raise RuntimeError(messages["run_slot_eligible"])
            if bool(run_config.get("scientific_analysis_allowed")):
                raise RuntimeError(messages["run_analysis_allowed"])
            if isinstance(allocation, dict) and (
                bool(allocation.get("consumes_formal_slot"))
                or allocation.get("formal_slot_effect") not in (None, "none")
            ):
                raise RuntimeError(messages["run_allocation_slot"])
            identity = self._physical_run_identity(profile, run_config)
            if not isinstance(attempt, dict) and identity:
                # D-WALK-1: the timing check's diagnostic identity stands in
                # for the attempt record (``start`` matched it to the open
                # timing-check record); nothing else is passed through.
                return {
                    profile.context_purpose_key: profile.purpose.value,
                    profile.context_identity_key: identity,
                }
            if not isinstance(attempt, dict) or not identity:
                raise RuntimeError(messages["run_attempt_missing"])
            if (
                str(attempt.get("scientific_purpose") or "").strip().upper()
                != profile.purpose.value
                or bool(attempt.get("consumes_formal_slot"))
                or attempt.get("formal_slot_effect") not in (None, "none")
            ):
                raise RuntimeError(messages["run_attempt_not_technical"])
            context = {
                profile.context_purpose_key: profile.purpose.value,
                profile.context_identity_key: identity,
            }
            sources = {
                "run_id": attempt.get("run_id"),
                "attempt_key": attempt.get("attempt_key"),
                "allocation_run_number": (allocation or {}).get("run_number"),
            }
            for key in profile.passthrough_context_keys:
                if sources.get(key) is not None:
                    context[key] = sources[key]
            return context
        if not isinstance(attempt, dict) or not isinstance(allocation, dict):
            raise RuntimeError(messages["run_context_missing"])
        try:
            run_number = int(attempt["run_number"])
            allocation_run_number = int(allocation["run_number"])
            attempt_number = int(attempt["run_attempt_number"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(messages["run_ordinals_invalid"]) from exc
        if run_number != allocation_run_number:
            raise RuntimeError(messages["run_identity_differs"])
        attempt_identity = self._physical_run_identity(profile, run_config)
        if not attempt_identity:
            raise RuntimeError(messages["run_identity_absent"])
        context = {
            profile.context_purpose_key: str(run_config.get("scientific_purpose") or "").upper(),
            "run_number": run_number,
            "attempt_number": attempt_number,
            profile.context_identity_key: attempt_identity,
            "recollection": bool(
                run_config.get("recollection")
                or run_config.get("pair_recollection")
                or int(run_config.get("pair_recollection_count") or 0) > 0
            ),
        }
        # plan line 2: the attempt registry's continuation claim (built by the
        # start service from the registry on disk) is passed through unchanged; the
        # board judges it together with its own proofs on the connection, and only
        # when no other authority applies.
        if profile.continuation_classification is not None and isinstance(
            run_config.get("main_continuation_claim"), dict
        ):
            context["continuation_claim"] = dict(run_config["main_continuation_claim"])
        return context

    def _start_physical_sd_recording(
        self,
        board_manager,
        run_config: dict,
        command: str,
        profile: PhysicalStartProfile,
    ) -> None:
        """A Run on a hardware source: the ONE physical board path. The purpose's
        profile picks the board entry point, the start context, the fence and
        the labels; the lifecycle and the start fences are shared."""

        scope = profile.scope_label
        prepare = getattr(board_manager, profile.board_entry_method, None)
        if not callable(prepare):
            raise RuntimeError(
                f"Physical board manager lacks the {scope} marker/SD lifecycle authority"
            )
        context = self._physical_start_context(profile, run_config)
        identity = context[profile.context_identity_key]
        result = prepare(command, start_context=context)
        classification = result.get("start_path_classification")
        identity_matches = bool(
            result.get(profile.identity_field) == identity
            and all(result.get(key) == value for key, value in profile.marker_fields)
            and all(result.get(field) is None for field in profile.null_fields)
        )
        start_evidence = self._physical_start_evidence(result)
        if classification == profile.initial_classification:
            fence_validation = self._physical_initial_start_fence(
                result,
                start_evidence,
                classification=classification,
                identity_matches=identity_matches,
                reason_prefix=profile.initial_fence_prefix,
            )
        elif (
            profile.continuation_classification is not None
            and classification == profile.continuation_classification
        ):
            # plan line 2: a fresh-connection start (stream running, stopped by
            # the window) is fenced like a start with no qualified predecessor.
            fence_validation = self._physical_initial_start_fence(
                result,
                start_evidence,
                classification=classification,
                identity_matches=identity_matches,
                reason_prefix=profile.continuation_fence_prefix,
            )
        elif (
            profile.later_attempt_classification is not None
            and classification == profile.later_attempt_classification
        ):
            # A2: a later attempt of Run 1 (stream running, stopped by the
            # window, no qualified predecessor) is fenced like the initial start.
            fence_validation = self._physical_initial_start_fence(
                result,
                start_evidence,
                classification=classification,
                identity_matches=identity_matches,
                reason_prefix=profile.later_attempt_fence_prefix,
            )
        elif classification == profile.subsequent_classification:
            fence_validation = self._physical_inter_run_start_fence(
                result, start_evidence, classification=classification
            )
            if profile.checks_identity_on_subsequent and not identity_matches:
                fence_validation = {
                    **fence_validation,
                    "passed": False,
                    "reason_code": f"{profile.identity_field}_mismatch",
                }
        else:
            raise RuntimeError(f"Physical {scope} start path classification is invalid")
        if fence_validation.get("passed") is not True:
            raise RuntimeError(
                f"Physical {scope} start fence did not pass: "
                f"{fence_validation.get('reason_code')}"
            )
        result["start_fence_validation"] = fence_validation
        board_manager.physical_sd_session = dict(result)
        self._manifest["sd_card"].update({
            **self._physical_sd_card_open_record(command, result, fence_validation),
            **self._physical_run_label_fields(profile, run_config),
        })

    def _write_sd_session_record_best_effort(self, run_dir: Path) -> None:
        """Write ``derived/sd_session_record.v1.json`` for a simple run.

        Consolidates already-durable facts only. Any failure is logged and
        swallowed: it must never block or alter the run's own stop result.
        """
        try:
            if not is_simple_run_manifest(run_dir):
                return
            write_sd_session_record(run_dir)
        except Exception:
            logger.exception("Could not write consolidated SD session record for %s", run_dir)

    def _make_sd_status_callback(self, run_dir: Path) -> Callable[[dict], None]:
        """
        Creates a callback function to accept updates from the SD ingest service.

        Parameters
        ----------
        run_dir : Path
            The run directory bound to the callback.

        Returns
        -------
        Callable
            A callback function that updates the run manifest.
        """
        target_dir = Path(run_dir)

        def callback(status: dict) -> None:
            patch = {"sd_card": {"transfer_status": _json_safe(status)}}
            if "status" in status:
                patch["sd_card"]["transfer"] = status["status"]
                if status["status"] in {"complete", "manual_upload_required", "failed"}:
                    patch["sd_card"]["status"] = status["status"]
                elif status["status"] in {"queued", "running"}:
                    patch["sd_card"]["status"] = "closing"
            if status.get("status") == "complete":
                patch["sd_card"]["operator_file_state"] = (
                    self._sd_operator_file_state("content_verified")
                )
                    
            self._update_manifest_file_ordered(target_dir, patch)

            manifest_run_dir = self._manifest.get("run_dir")
            active_run_dir = str(self.active_run.run_dir) if self.active_run is not None else None
            # If the callback applies to the currently cached manifest in memory, update it
            if any(value and same_folder(Path(value), target_dir) for value in (manifest_run_dir, active_run_dir)):
                _deep_update(self._manifest, patch)
                _sync_manifest_provenance(self._manifest)

        return callback

    @contextmanager
    def deferred_manifest_write(self) -> Iterator[None]:
        """Hold whole-manifest rewrites for one short synchronous span, then write once.

        Inside the span every recorder still updates the in-memory manifest at
        the same point, in the same order and with the same content; only the
        rewrite of the whole file is held, and it is made once when the
        outermost span exits (also when the span raises). The conductor wraps
        the span from the host onset time to the ``CONDITION_START`` send in
        it, so the marker leaves at the onset instead of after two rewrites
        of a file that grows to several MB per Run (TV Run 1).

        Use it only around code with no ``await``: nothing else on the event
        loop can run inside the span, so no reader can see the file between
        the in-memory change and the write, and a crash can lose no more than
        a crash during the first of the held writes could before.

        Around CONDITION_START the marker CSV journal (and the host condition
        row) are now written before the manifest events by one write, so after
        a hard crash in that window the marker may exist on disk without the
        onset events in the manifest.
        """
        owner = threading.get_ident()
        depth = getattr(self, "_manifest_write_defer_depth", 0)
        if depth and getattr(self, "_manifest_write_defer_thread", None) != owner:
            # Another thread's span is open; this one writes immediately, as before.
            yield
            return
        self._manifest_write_defer_thread = owner
        self._manifest_write_defer_depth = depth + 1
        try:
            yield
        finally:
            self._manifest_write_defer_depth -= 1
            if self._manifest_write_defer_depth == 0:
                self._manifest_write_defer_thread = None
                if getattr(self, "_manifest_write_pending", False):
                    self._manifest_write_pending = False
                    self._write_manifest()

    def _write_manifest(self) -> None:
        """
        Dumps the active in-memory manifest state to disk.
        """
        if (
            getattr(self, "_manifest_write_defer_depth", 0) > 0
            and getattr(self, "_manifest_write_defer_thread", None) == threading.get_ident()
        ):
            # Inside deferred_manifest_write on this thread: written once
            # when the span exits. Writes from any other thread stay immediate.
            self._manifest_write_pending = True
            return
        # The simple ordinary Run manifest inventories protocol_runtime.json as
        # write-once raw evidence during stop. Conductor cleanup may still
        # emit operational events after that boundary; those must not mutate
        # an already checksummed raw file.
        if self._simple_raw_inventory_finalized and (
            self.active_run is None
            or getattr(self, "_raw_inventory_run_id", None) == getattr(self.active_run, "run_id", None)
        ):
            # P7c fix round: also while the inventoried Run is still active (its
            # stop raised after the inventory) the hashed file is never rewritten.
            return
        if self.active_run is not None:
            run_dir = self.active_run.run_dir
            path = (
                run_dir / "raw" / "host_events" / "protocol_runtime.json"
                if is_simple_run_manifest(run_dir)
                else run_dir / "run_manifest.json"
            )
        else:
            run_dir = Path(self._manifest.get("run_dir", ""))
            path = (
                run_dir / "raw" / "host_events" / "protocol_runtime.json"
                if run_dir and is_simple_run_manifest(run_dir)
                else run_dir / "run_manifest.json" if run_dir else None
            )
        if path is None:
            return
            
        self._manifest["run_dir"] = str(
            self.active_run.run_dir
            if self.active_run is not None
            else Path(self._manifest.get("run_dir", path.parent))
        )
        _sync_manifest_provenance(self._manifest)
        # Cleared before the snapshot is taken: an event held while this write
        # is in progress sets it again and is written by the next write.
        self._manifest_held_write_pending = False
        writer = getattr(self, "manifest_writer", None)
        if writer is None or path.name != "protocol_runtime.json":
            # Synchronous, as before. run_manifest.json (the legacy layout) is
            # also written by the provenance store, so it never goes to the
            # writer thread; only protocol_runtime.json, which nothing else in
            # the process rewrites during a Run, does.
            atomic_write_json(path, _json_safe(self._manifest))
            return
        # P7b: the snapshot is taken here, on the caller's thread, in order:
        # the same _json_safe + json.dumps call atomic_write_json makes.
        payload = json_payload_bytes(_json_safe(self._manifest))
        if getattr(_sync_write_state(self), "depth", 0) > 0 or not _on_event_loop_thread():
            # start/stop, best-effort sites and callers off the loop wait for
            # their own write, so its error is raised to them (as before) and
            # everything earlier is on disk. A kept failure is NOT raised here.
            writer.write(path, payload)
            return
        kept = self._absorb_background_manifest_failure(path)
        if kept is not None:
            # A queued write of this Run's file failed: the Run's main path gets
            # the same exception it got before (the Run ends aborted with it as
            # the reason); this call writes nothing, as a failed call wrote
            # nothing. Raised ONCE: later writes (the abort handler's) write as
            # before; the Run keeps the record for the checkpoint and stop.
            raise kept.error
        writer.submit(path, payload)

    @contextmanager
    def synchronous_manifest_writes(self) -> Iterator[None]:
        """Inside this span, on this thread, every manifest write waits for its own write.

        Used by start()/stop() and by best-effort recorders (the conductor's
        ``_record_event_best_effort``), so their own write failures stay theirs,
        as before: raised to them, never kept for the Run."""

        local = _sync_write_state(self)
        local.depth = getattr(local, "depth", 0) + 1
        try:
            yield
        finally:
            local.depth -= 1

    def _runtime_manifest_path(self) -> Optional[Path]:
        run = self.active_run
        if run is None:
            return None
        return Path(run.run_dir) / "raw" / "host_events" / "protocol_runtime.json"

    def _absorb_background_manifest_failure(self, path: Optional[Path] = None):
        """Move this Run's kept writer failure (if any) into the Run's own record.

        Records it once in the in-memory manifest (``warnings``, code
        ``manifest_background_write_failed``), so the next successful write and
        the hashed final file carry it. Returns the failure only when THIS call
        took it from the writer (else None)."""

        writer = getattr(self, "manifest_writer", None)
        target = path if path is not None else self._runtime_manifest_path()
        if writer is None or target is None:
            return None
        kept = writer.take_failure(target)
        if kept is None:
            return None
        if getattr(self, "_run_manifest_write_failure", None) is None:
            self._run_manifest_write_failure = kept
            error = kept.error
            self._manifest.setdefault("warnings", []).append({
                "code": "manifest_background_write_failed",
                "errno": getattr(error, "errno", None),
                "error_type": type(error).__name__,
                "message": str(error),
                "failed_at": kept.failed_at,
            })
        return kept

    def _take_background_manifest_failure(self, path: Optional[Path] = None):
        """Absorb any kept writer failure, then return the Run's failure record (or None)."""

        self._absorb_background_manifest_failure(path)
        return getattr(self, "_run_manifest_write_failure", None)

    def raise_background_manifest_write_failure(self) -> None:
        """Drain, then raise this Run's failed queued write, if any (conductor checkpoint).

        The conductor calls this on the main path just before the Run's end
        (after ``master_sequence_complete``), so a failed write that no later
        main-path write reported still ends the Run through the same abort path
        as before, with the same exception as the reason."""

        writer = getattr(self, "manifest_writer", None)
        if writer is None or self.active_run is None:
            return
        writer.drain()
        failure = self._take_background_manifest_failure()
        if failure is not None:
            raise failure.error

    def drain_manifest_writes(self) -> None:
        """Wait until every queued manifest write is on disk (P7b). Never raises a kept failure."""

        writer = getattr(self, "manifest_writer", None)
        if writer is not None:
            writer.drain()

    def _update_manifest_file_ordered(self, run_dir: Path, patch: dict) -> None:
        """``_update_manifest_file`` in order with the writer thread's queued writes (P7b)."""

        writer = getattr(self, "manifest_writer", None)
        target = Path(run_dir)
        if writer is None or not is_simple_run_manifest(target):
            self._update_manifest_file(target, patch)
            return
        # The read-modify-write runs on the writer thread after every write
        # queued before it, exactly where the synchronous sequence put it.
        writer.call(
            target / "raw" / "host_events" / "protocol_runtime.json",
            lambda: ProtocolRunManager._update_manifest_file(target, patch),
        )

    @staticmethod
    def _update_manifest_file(run_dir: Path, patch: dict) -> None:
        """
        Applies a partial update to an inactive manifest file safely.

        Parameters
        ----------
        run_dir : Path
            The directory of the run to update.
        patch : dict
            The deeply nested updates to apply.
        """
        manifest_path = (
            run_dir / "raw" / "host_events" / "protocol_runtime.json"
            if is_simple_run_manifest(run_dir)
            else run_dir / "run_manifest.json"
        )
        manifest = {}
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            
        sd_patch = patch.get("sd_card") if isinstance(patch, dict) else None
        transfer_status = (
            sd_patch.get("transfer_status") if isinstance(sd_patch, dict) else None
        )
        if (
            isinstance(transfer_status, dict)
            and transfer_status.get("status") == "complete"
            and "operator_file_state" not in sd_patch
        ):
            patch = dict(patch)
            patch["sd_card"] = dict(sd_patch)
            patch["sd_card"]["operator_file_state"] = (
                ProtocolRunManager._sd_operator_file_state("content_verified")
            )
        _deep_update(manifest, patch)
        _sync_manifest_provenance(manifest)
        atomic_write_json(manifest_path, _json_safe(manifest))

    @staticmethod
    def _new_run_id(hypothesis_name: str) -> str:
        """
        Generates a unique, sortable run identifier.

        Parameters
        ----------
        hypothesis_name : str
            The protocol name to prefix.

        Returns
        -------
        str
            The formatted run ID.
        """
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return f"{hypothesis_name}-{stamp}-{uuid.uuid4().hex[:8]}"
