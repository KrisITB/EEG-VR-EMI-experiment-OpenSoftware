"""Coordinator for protocol operator gates.

The FastAPI layer should not know the gate state machine. This service keeps
pre-flight gates and conductor resume logic in one testable place.
"""

from __future__ import annotations

import asyncio
from typing import Callable, Mapping

# ``_admit_preflight``'s marker for "no readiness check is wired" (never a check's
# own return value, so a check that returns ``None`` still fails closed).
_NO_READINESS_CHECK = object()


class ProtocolOperatorFlowError(RuntimeError):
    """
    Exception raised when there is an error in the protocol operator flow.

    Parameters
    ----------
    message : str
        The error message describing what went wrong.
    status_code : int, optional
        The HTTP status code to return, by default 409 (Conflict).
    content : dict | None, optional
        Additional dictionary content providing details about the error, by default None.
    """
    def __init__(self, message: str, *, status_code: int = 409, content: dict | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        # Default to a simple dictionary containing the error message if no content is provided
        self.content = content or {"error": message}


class ProtocolOperatorFlow:
    """
    Coordinates the state machine for operator gates and protocol execution.

    This class serves as the interface between the API endpoints and the underlying 
    managers (gate, conductor, protocol), ensuring that state transitions and business 
    rules are enforced before a protocol is started or continued.

    Parameters
    ----------
    gate_manager : object
        The manager responsible for tracking the pre-flight gate state.
    protocol_conductor : object
        The manager responsible for starting and stopping protocol blocks.
    protocol_manager : object
        The overarching manager for the protocol run, responsible for recording events.
    """
    def __init__(
        self,
        *,
        gate_manager,
        protocol_conductor,
        protocol_manager,
        readiness_check: Callable[[Mapping], dict] | None = None,
    ) -> None:
        self.gate_manager = gate_manager
        self.protocol_conductor = protocol_conductor
        self.protocol_manager = protocol_manager
        # Item 3 (.1, "one door, real brake", CON/
        # CON) the same canonical Continue-admission readiness check
        # eeg/routes_pair_state.py's Continue door calls
        # (eeg.acquisition.continue_readiness.evaluate_continue_readiness,
        # built from the shared eeg.routes_pre_run.build_readiness_checks).
        # Optional so existing direct callers (protocol_start_service.py,
        # routes_board.py, eeg/testing/synthetic_runtime.py, and their
        # tests) that construct ProtocolOperatorFlow for the *fresh-start*
        # pre-flight-gate flow keep working unchanged -- this door's own
        # pair-state guard below (which needs no injected dependency) is
        # what actually closes CON, unconditionally, regardless of
        # whether a readiness_check was supplied.
        self._readiness_check = readiness_check

    def start_preflight(self, *, run_id: str, hypothesis_name: str, plan, protocol: dict) -> dict:
        """
        Starts the pre-flight sequence, initializing the gate and recording the event.

        Parameters
        ----------
        run_id : str
            The unique identifier for the current run.
        hypothesis_name : str
            The hypothesis or experiment name.
        plan : object
            The execution plan for the protocol.
        protocol : dict
            The protocol configuration metadata.

        Returns
        -------
        dict
            The status of the newly created pre-flight gate.
        """
        # Initialize the preflight gate with the necessary configuration
        gate = self.gate_manager.start_preflight(
            run_id=run_id,
            hypothesis_name=hypothesis_name,
            plan=plan,
            protocol=protocol,
        )
        # Log this state transition in the protocol manifest for auditing/provenance
        self.protocol_manager.record_manifest_event("operator_preflight_gate", gate)
        return gate

    def record_impedance_result(self, summary: dict, *, phase: str = "pre") -> dict:
        """
        Records the result of an impedance check into the active gate.

        Parameters
        ----------
        summary : dict
            The summary of the impedance check.
        phase : str, optional
            The phase of the experiment ('pre' or 'post'), by default "pre".

        Returns
        -------
        dict
            The updated gate status, or a dictionary indicating inactivity if no gate is active.
        """
        gate = self.gate_manager.status()
        # Only record impedance if a gate is currently waiting on it
        if gate.get("active"):
            return self.gate_manager.record_impedance_result(summary, phase=phase)

        # Return a simple inactive status if no gate is running
        return {"active": False}

    def auto_continue_preflight(
        self,
        *,
        impedance_summary: dict,
        operator_mode_record,
        run_id: str,
        hypothesis_name: str,
        phase: str = "pre",
    ) -> dict:
        """
        Drive the real preflight gate to completion without an operator, for a
        headless (``operator_mode=synthetic``) campaign only.

        This is the single sanctioned choke point through which
        ``eeg.contracts.operator_mode``'s ``auto_operator_ack`` field actually
        takes effect against the real ``ProtocolOperatorGateManager``. It records the impedance summary
        into the same gate a live operator's scan would populate, then calls
        the same ``continue_protocol`` a live "Continue" click would call --
        the gate's own ``can_continue`` check still runs for real, so a
        synthetic campaign that produced a failing impedance summary still
        cannot auto-advance past this gate.

        Parameters
        ----------
        impedance_summary: dict
            The preflight impedance summary to record into the gate.
        operator_mode_record: eeg.contracts.operator_mode.OperatorModeRecord
            The exact operator_mode record for this Run. Must declare
            ``auto_operator_ack=True`` -- ``operator_mode_record`` only ever
            sets that for ``operator_mode=synthetic``, so a live Run can never
            reach this method with auto-clear semantics.
        run_id: str
            The run identifier the gate is being opened.
        hypothesis_name: str
            The hypothesis/protocol name.
        phase: str, optional
            The impedance phase, by default "pre".

        Returns
        -------
        dict
            The status of the conductor and gate after auto-continuing.

        Raises
        ------
        ProtocolOperatorFlowError
            If ``operator_mode_record`` does not declare ``auto_operator_ack``,
            or if the gate's own real check (``can_continue``) rejects the
            recorded impedance summary.
        """
        if not bool(getattr(operator_mode_record, "auto_operator_ack", False)):
            raise ProtocolOperatorFlowError(
                "auto_continue_preflight requires operator_mode.auto_operator_ack "
                "(eeg.contracts.operator_mode) -- a live Run must never auto-clear "
                "the preflight operator gate",
                status_code=400,
            )
        self.protocol_manager.record_manifest_event(
            "operator_preflight_gate_auto_operator_ack",
            {
                "message": (
                    "operator_mode=synthetic auto-satisfied the preflight "
                    "operator gate via auto_operator_ack (D-16 tranche 2, "
                    "item 60b/60c)."
                ),
                "run_id": run_id,
                "hypothesis_name": hypothesis_name,
                "operator_mode": operator_mode_record.to_dict(),
            },
        )
        self.record_impedance_result(impedance_summary, phase=phase)
        return self.continue_protocol()

    def continue_protocol(self) -> dict:
        """
        Continues the protocol execution if the current gate allows it.

        Returns
        -------
        dict
            A status dictionary showing the state of the conductor and gate.

        Raises
        ------
        ProtocolOperatorFlowError
            If no gate is waiting or the conductor fails to start.
        """
        gate = self.gate_manager.status()
        # If there is an active gate, try to clear it and move to the next phase
        if gate.get("active"):
            return self._continue_preflight(gate=gate)

        # If no gate is active, we cannot continue anything
        conductor = self.protocol_conductor.status()

        raise ProtocolOperatorFlowError(
            "No protocol operator gate is waiting",
            content={"error": "No protocol operator gate is waiting", "conductor": conductor},
        )

    async def continue_protocol_async(self) -> dict:
        """
        ``continue_protocol`` for an ``async def`` route (``POST /api/protocols/continue``).

        Event-loop safety (review) the injected readiness check is the
        canonical full-readiness evaluation, whose gate 2 is
        ``state.quest.vr_focus_status`` -- two ADB commands plus any wait on the
        process-wide ``_ADB_LOCK`` with a real headset. Only that read-only call
        runs on a worker thread. Everything else -- the gate check, the pair-state
        guard, recording the readiness evidence, clearing the gate and starting the
        conductor -- runs on the caller's loop in exactly the order
        ``continue_protocol`` uses, with the same results and errors. After the
        readiness await the gate and the pair-state guard are both checked again,
        before anything is recorded: a Stop that cleared the gate, or a Stop plus a
        new Start whose own gate is now waiting, gets the same "No protocol
        operator gate is waiting" answer it would have got had it landed first
        (nothing recorded, the new gate untouched), and a Pause or Stop of the
        pair is refused by the guard (fail closed).
        """
        gate = self.gate_manager.status()
        if not gate.get("active"):
            return self.continue_protocol()  # raises "No protocol operator gate is waiting"
        self._require_pre_check_pair_state()
        readiness = _NO_READINESS_CHECK
        if self._readiness_check is not None:
            readiness = await asyncio.to_thread(
                self._readiness_check, {"stage": "operator_flow_continue"}
            )
            self._require_same_gate_waiting(gate)
            self._require_pre_check_pair_state()
        return self._admit_preflight(readiness)

    def _require_same_gate_waiting(self, gate: dict) -> None:
        """The gate this Continue checked readiness for must still be the one waiting."""
        current = self.gate_manager.status()
        if current.get("active") and all(
            current.get(key) == gate.get(key) for key in ("run_id", "hypothesis_name")
        ):
            return
        raise ProtocolOperatorFlowError(
            "No protocol operator gate is waiting",
            content={
                "error": "No protocol operator gate is waiting",
                "conductor": self.protocol_conductor.status(),
            },
        )

    def _continue_preflight(self, *, gate: dict) -> dict:
        """
        Internal method to handle the transition from preflight to active execution.

        Parameters
        ----------
        gate : dict
            The current gate status dictionary.

        Returns
        -------
        dict
            A dictionary containing the continued status, conductor status, and operator gate.

        Raises
        ------
        ProtocolOperatorFlowError
            If the gate manager rejects the continuation or the conductor fails to start.
        """
        # Item 3 / CON (tightened, round #2) this door has no pair-state awareness of
        # its own -- it only ever checks the operator gate's own cached
        # `can_continue` flag. The ONLY pair state this door is legitimately
        # entitled to dispatch a fresh `protocol_conductor.start` from is
        # `pre_check` -- the fresh-start pre-flight-gate flow this door
        # actually serves (`eeg/routes_board.py`'s impedance-triggered
        # auto-continue for a pair that has never yet entered Run
        # collection; see that module and `operator_flow.py`'s own
        # docstring above). Every other pair state is refused by default
        # (fail-closed allowlist, not a denylist of just the two states the
        # first reproduction happened to name)
        #
        # - `stopped`/`paused` (per the pair state machine's own state
        #   table, `eeg/pair_state_machine.py` module docstring §3, these
        #   are the two states an operator Continue legitimately resumes
        # must resume only through the pair-state Continue door
        #   (`POST /api/protocols/pair-state/continue`/)
        #   which re-runs digest re-verification and the <=3-attempt
        #   full-readiness gate -- refused here with a message pointing at
        #   that door.
        # - `run_collection`/`post_check`/`immediate_pair_retry`/
        #   `pair_complete` are all mid-flight or terminal states driven by
        #   the pair state machine's own transitions; this door has no
        #   business dispatching into `protocol_conductor.start` for any
        #   of them either. `immediate_pair_retry` specifically is
        #   reachable right after a failed Continue attempt (per the state
        #   table) -- a stale cached `can_continue=True` reaching this door
        #   in that state must be refused exactly as much as Stopped/Paused
        #   is; refused here generically.
        #
        # This guard fires unconditionally, even when no `readiness_check`
        # was injected, since it needs nothing but `protocol_manager`,
        # which every caller already supplies.
        self._require_pre_check_pair_state()
        readiness = _NO_READINESS_CHECK
        if self._readiness_check is not None:
            readiness = self._readiness_check({"stage": "operator_flow_continue"})
        return self._admit_preflight(readiness)

    def _require_pre_check_pair_state(self) -> None:
        """The CON fail-closed pair-state guard (see ``_continue_preflight``)."""
        pair_state_machine = getattr(self.protocol_manager, "pair_state_machine", None)
        _CONTINUE_ELIGIBLE_PAIR_STATES = ("pre_check",)
        _CONTINUE_ELSEWHERE_STATES = ("stopped", "paused")
        if (
            pair_state_machine is not None
            and pair_state_machine.state.value not in _CONTINUE_ELIGIBLE_PAIR_STATES
        ):
            state_value = pair_state_machine.state.value
            if state_value in _CONTINUE_ELSEWHERE_STATES:
                raise ProtocolOperatorFlowError(
                    "Cannot continue via the operator preflight gate while the "
                    f"pair state machine is {state_value} -- "
                    "use POST /api/protocols/pair-state/continue instead, which "
                    "re-checks the recorded files' checksums and the full readiness "
                    "gate before resuming.",
                    status_code=409,
                    content={
                        "error": (
                            "Continue is not available on this door while the "
                            f"pair state machine is {state_value}"
                        ),
                        "pair_state": state_value,
                        "use_instead": "/api/protocols/pair-state/continue",
                    },
                )
            raise ProtocolOperatorFlowError(
                "Cannot continue via the operator preflight gate while the "
                f"pair state machine is {state_value} -- this door only "
                "admits a pair that has not yet entered Run collection.",
                status_code=409,
                content={
                    "error": (
                        "Continue is not available on this door while the "
                        f"pair state machine is {state_value}"
                    ),
                    "pair_state": state_value,
                },
            )

    def _admit_preflight(self, readiness) -> dict:
        """Record and enforce the readiness result (when a check is wired), then
        clear the gate and start the conductor -- the rest of ``_continue_preflight``."""
        if readiness is not _NO_READINESS_CHECK:
            self.protocol_manager.record_manifest_event(
                "operator_flow_continue_readiness", readiness.get("evidence", readiness)
            )
            if not readiness.get("passed"):
                raise ProtocolOperatorFlowError(
                    "Continue readiness check failed: "
                    + "; ".join(readiness.get("reasons") or ["not ready"]),
                    status_code=409,
                    content={
                        "error": "Continue readiness check failed",
                        "reasons": readiness.get("reasons"),
                        "evidence": readiness.get("evidence"),
                    },
                )

        try:
            # Tell the gate manager to proceed; it will raise a RuntimeError if conditions are not met
            result = self.gate_manager.continue_preflight()
        except RuntimeError as exc:
            raise ProtocolOperatorFlowError(
                str(exc),
                content={"error": str(exc), "operator_gate": self.gate_manager.status()},
            ) from exc

        try:
            # Once the gate clears, begin executing the planned protocol blocks
            self.protocol_conductor.start(result.plan)
        except RuntimeError as exc:
            raise ProtocolOperatorFlowError(
                str(exc),
                status_code=400,
                content={"error": str(exc), "operator_gate": self.gate_manager.status()},
            ) from exc

        return {
            "status": "continued",
            "conductor": self.protocol_conductor.status(),
            "operator_gate": self.gate_manager.status(),
        }
