"""Shared constants, small generic helpers and data models for protocol execution.

Split out of the former single-file ``eeg/protocol_execution.py`` (move-only).
Holds everything ``scheduler.py``, ``markers.py`` and
``conductor.py`` need in common: the module logger, the timing/QC/screenshot
constants, the ``TimedProtocolInterval`` / ``ProtocolBlock`` /
``ProtocolExecutionPlan`` / ``ProtocolExecutionRuntime`` data model, the
``ProtocolExecutionError`` exception, and two tiny numeric helpers
(``_round_optional``, ``_optional_float``) plus ``_strip_content``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional, Protocol

from eeg.contracts.run_timing import EXPERIMENT1_RUN_TIMING
from eeg.protocols import ADB_STABILIZATION_BUFFER_MS

logger = logging.getLogger("eeg.protocol_execution")


# Real-timing (drill timing off) Run durations -- sourced from the Run-timing
# design authority (eeg/contracts/run_timing.py) rather than declared here as
# independent literals. The module-level names are kept so existing readers
# (including tests that monkeypatch ``eeg.protocol_execution.<NAME>``) are
# unaffected; see tests/test_run_timing_design_authority.py for the snapshot
# proof these values did not move.
DEFAULT_BLOCK_DURATION_S = EXPERIMENT1_RUN_TIMING.condition_duration_s
MASTER_BASELINE_DURATION_S = EXPERIMENT1_RUN_TIMING.master_baseline_duration_s
# Drill-timing counterparts -- used as the default (never an override of an
# explicit config value) whenever a Run's config sets ``drill_timing: True``.
DRILL_BLOCK_DURATION_S = EXPERIMENT1_RUN_TIMING.drill_condition_duration_s
DRILL_REFRESH_STABILIZATION_S = EXPERIMENT1_RUN_TIMING.drill_transition_duration_s
DRILL_BASELINE_DURATION_S = EXPERIMENT1_RUN_TIMING.drill_master_baseline_duration_s
DEFAULT_ACK_TIMEOUT_S = 20.0
# Timing QC levels. Implementation choices, not preregistered (checkpoint v0_12 lists
# "Operational timing and synchronization thresholds" as not yet frozen).
# Stimulus-epoch and filter-isolation-guard intervals: fixed WARN / CRITICAL levels in ms.
TIMING_QC_DURATION_WARNING_MS = 30.0
TIMING_QC_DURATION_CRITICAL_MS = 100.0
TIMING_QC_SEQUENCE_WARNING_MS = 100.0
# (operator) refresh-stabilization (settling) intervals are
# WARN when the duration error exceeds 50 % and CRITICAL when it exceeds 80 % of the
# Run's approved refresh settling duration (the attempt-frozen signed value).
TIMING_QC_SETTLING_WARNING_FRACTION = 0.5
TIMING_QC_SETTLING_CRITICAL_FRACTION = 0.8
# v2: the summary records the levels used per interval type; v1 had one flat
# pair of levels for every interval.
TIMING_QC_SCHEMA = "h1_timing_qc_v2"
MASTER_SEQUENCE_SCHEMA = "h1_master_operational_wrapper_v1"
MASTER_HARDWARE_SETTLE_S = 3.0
MASTER_IMMERSIVE_SETTLE_S = 8.0
MASTER_IMMERSIVE_PROBE_SETTLE_S = 3.0
MASTER_IMMERSIVE_FINAL_SETTLE_S = 2.0
MASTER_IMMERSIVE_MAX_ATTEMPTS = 3
SCREENSHOT_EXPECTED_BRIGHTNESS_PERCENT = 100
SCREENSHOT_STIMULUS_RANDOM_FRACTION = 0.10
BASELINE_PRE_START = "BASELINE_PRE_START"
BASELINE_PRE_END = "BASELINE_PRE_END"
BASELINE_POST_START = "BASELINE_POST_START"
BASELINE_POST_END = "BASELINE_POST_END"


def _strip_content(result: dict) -> dict:
    """Return a screencap result without the binary ``content`` payload."""
    if not isinstance(result, dict):
        return {"status": "error", "message": "non-dict screencap result"}
    return {key: value for key, value in result.items() if key != "content"}


@dataclass(frozen=True)
class TimedProtocolInterval:
    """
    Represents a specific timed interval within a protocol's execution sequence.

    Parameters
    ----------
    interval_type : str
        The type of the interval (e.g., 'stimulus_epoch', 'refresh_stabilization').
    offset_start_s : float
        The start time of the interval relative to the sequence start, in seconds.
    offset_end_s : float
        The end time of the interval relative to the sequence start, in seconds.
    duration_s : float
        The expected duration of the interval, in seconds.
    block : ProtocolBlock | None, optional
        The associated protocol block, by default None.
    next_block : ProtocolBlock | None, optional
        The next protocol block in the sequence, by default None.
    """
    interval_type: str
    offset_start_s: float
    offset_end_s: float
    duration_s: float
    block: Optional["ProtocolBlock"] = None
    next_block: Optional["ProtocolBlock"] = None

    @property
    def sequence_index(self) -> Optional[int]:
        """
        Optional[int]: The index of the block if this is a stimulus epoch.
        """
        # Return the block index if the interval is for a stimulus epoch
        return (
            self.block.index
            if self.block is not None
            and self.interval_type in {"stimulus_epoch", "filter_isolation_guard"}
            else None
        )

    @property
    def boundary_index(self) -> Optional[int]:
        """
        Optional[int]: The boundary index (current index + 1) if this is a stabilization interval.
        """
        # Return the index of the boundary block if it's a stabilization interval
        return self.block.index + 1 if self.block is not None and self.interval_type == "refresh_stabilization" else None


@dataclass(frozen=True)
class ProtocolBlock:
    """
    Represents a single executable condition block within an experiment protocol.

    Parameters
    ----------
    index : int
        The zero-based index of this block within the execution sequence.
    condition_id : str
        A unique identifier for the specific condition.
    visual_state : str
        The state of the visual stimulus (e.g., 'WHITE', 'BLACK').
    rate_hz : int
        The refresh rate for the condition, in Hz.
    duration_s : float
        The planned duration of the condition, in seconds.
    condition : str
        A label describing the condition (e.g., 'WHITE_120HZ').
    requires_vr_ack : bool, optional
        Whether the conductor must wait for the VR headset to acknowledge the block, by default True.
    headset_model : str | None, optional
        The specific VR headset model being used, by default None.
    vr_backend : str | None, optional
        The VR integration backend, by default None.
    position_in_order : int | None, optional
        The 1-based order index, by default None.
    presentation_order : tuple[int, ...], optional
        The complete sequence of rates or conditions, by default ().
    aliasing_sequence_run_number : int | None, optional
        The run number for aliasing sequences, by default None.
    aliasing_sequence_type : str | None, optional
        The type of the aliasing sequence, by default None.
    aliasing_sequence_seed : str | None, optional
        The PRNG seed used for generating the aliasing sequence, by default None.
    permutation_index : int | None, optional
        The index of the permutation being used, by default None.
    position_in_permutation : int | None, optional
        The 1-based position within the current permutation block, by default None.
    permutation : tuple[int, ...], optional
        The current permutation block sequence, by default ().
    expected_sd_peak_hz : float | None, optional
        The expected peak frequency in the screen photodiode data, by default None.
    expected_lsl_alias_hz : float | None, optional
        The expected aliased frequency captured via LSL, by default None.
    """
    index: int
    condition_id: str
    visual_state: str
    rate_hz: int
    duration_s: float
    condition: str
    requires_vr_ack: bool = True
    headset_model: Optional[str] = None
    vr_backend: Optional[str] = None
    position_in_order: Optional[int] = None
    presentation_order: tuple[int, ...] = ()
    aliasing_sequence_run_number: Optional[int] = None
    aliasing_sequence_type: Optional[str] = None
    aliasing_sequence_seed: Optional[str] = None
    permutation_index: Optional[int] = None
    position_in_permutation: Optional[int] = None
    permutation: tuple[int, ...] = ()
    expected_sd_peak_hz: Optional[float] = None
    expected_lsl_alias_hz: Optional[float] = None

    def condition_payload(self) -> dict:
        """
        Creates a structured dictionary describing the core condition properties.

        Returns
        -------
        dict
            A payload representing the condition.
        """
        payload = {
            "index": self.index,
            "condition_id": self.condition_id,
            "condition": self.condition,
            "visual_state": self.visual_state,
            "rate_hz": self.rate_hz,
            "duration_s": self.duration_s,
        }
        # Add optional metadata fields if they are populated
        if self.headset_model is not None:
            payload["headset_model"] = self.headset_model
        if self.vr_backend is not None:
            payload["vr_backend"] = self.vr_backend
        if self.position_in_order is not None:
            payload["position_in_order"] = self.position_in_order
        if self.presentation_order:
            payload["presentation_order"] = list(self.presentation_order)
        if self.aliasing_sequence_run_number is not None:
            payload["aliasing_sequence_run_number"] = self.aliasing_sequence_run_number
        if self.aliasing_sequence_type is not None:
            payload["aliasing_sequence_type"] = self.aliasing_sequence_type
        if self.aliasing_sequence_seed is not None:
            payload["aliasing_sequence_seed"] = self.aliasing_sequence_seed
        if self.permutation_index is not None:
            payload["permutation_index"] = self.permutation_index
        if self.position_in_permutation is not None:
            payload["position_in_permutation"] = self.position_in_permutation
        if self.permutation:
            payload["permutation"] = list(self.permutation)
        if self.expected_sd_peak_hz is not None:
            payload["expected_sd_peak_hz"] = self.expected_sd_peak_hz
        if self.expected_lsl_alias_hz is not None:
            payload["expected_lsl_alias_hz"] = self.expected_lsl_alias_hz
        return payload

    def marker_condition_payload(self) -> dict:
        """
        Creates a slightly simplified dictionary used specifically for LSL marker emission.

        Returns
        -------
        dict
            A payload meant to be embedded into LSL markers.
        """
        payload = {
            "index": self.index,
            "condition_id": self.condition_id,
            "condition": self.condition,
            "visual_state": self.visual_state,
            "rate_hz": self.rate_hz,
            "duration_s": self.duration_s,
        }
        if self.position_in_order is not None:
            payload["position_in_order"] = self.position_in_order
        if self.aliasing_sequence_run_number is not None:
            payload["aliasing_sequence_run_number"] = self.aliasing_sequence_run_number
        if self.aliasing_sequence_type is not None:
            payload["aliasing_sequence_type"] = self.aliasing_sequence_type
        if self.aliasing_sequence_seed is not None:
            payload["aliasing_sequence_seed"] = self.aliasing_sequence_seed
        if self.permutation_index is not None:
            payload["permutation_index"] = self.permutation_index
        if self.position_in_permutation is not None:
            payload["position_in_permutation"] = self.position_in_permutation
        if self.expected_sd_peak_hz is not None:
            payload["expected_sd_peak_hz"] = self.expected_sd_peak_hz
        if self.expected_lsl_alias_hz is not None:
            payload["expected_lsl_alias_hz"] = self.expected_lsl_alias_hz
        return payload

    def to_dict(self) -> dict:
        """
        Converts the entire protocol block into a JSON-serializable dictionary.

        Returns
        -------
        dict
            A dictionary containing all standard condition fields and execution flags.
        """
        return {
            **self.condition_payload(),
            "requires_vr_ack": self.requires_vr_ack,
        }


@dataclass(frozen=True)
class ProtocolExecutionPlan:
    """
    Defines the complete execution sequence and configuration for an experiment run.

    Parameters
    ----------
    run_id: str
        The unique identifier for the experiment run.
    hypothesis_name: str
        The name of the hypothesis being tested.
    blocks: tuple[ProtocolBlock...]
        A tuple of all protocol blocks that must be executed.
    headset_model: str | None, optional
        The specific VR headset hardware being used, by default None.
    vr_backend: str, optional
        The communication backend to interact with VR (e.g., 'quest_adb'), by default 'quest_adb'.
    prng_seed: str | None, optional
        The pseudo-random number generator seed used to generate the sequence, by default None.
    prng_algorithm: str | None, optional
        The PRNG algorithm used, by default None.
    require_vr_ack: bool, optional
        Whether the conductor requires VR acknowledgment for each block, by default True.
    ack_timeout_s: float, optional
        The timeout duration in seconds to wait for VR acknowledgment, by default DEFAULT_ACK_TIMEOUT_S.
    adb_stabilization_ms: int, optional
        The stabilization buffer duration in milliseconds, by default ADB_STABILIZATION_BUFFER_MS.
    design: dict, optional
        Additional experiment design metadata, by default an empty dictionary.
    full_readiness_evidence: dict | None, optional
        the canonical Continue
        evaluator's evidence record
        (``eeg.acquisition.continue_readiness.evaluate_continue_readiness``),
        computed and bound onto this plan by every supported caller before
        the conductor is ever started -- ``eeg.protocol_start_service`` for
        live Start/Continue (with a required frozen Arm manifest for every
        non-``PIPELINE_TEST`` purpose), and
        ``eeg.testing.synthetic_runtime`` for the synthetic single-Run and
        campaign harness (a synthetic-appropriate check set, no Arm
        manifest required, the rehearsal precedent). ``ProtocolConductor.
        _run`` refuses to enter Run collection unconditionally when this
        field is missing, not a passing dict, not bound to this plan's own
        ``run_id``/``hypothesis_name``, when any individual check in
        ``checks`` did not itself pass (not merely the aggregate ``passed``
        flag), or when the evaluator's own ``evidence_digest`` does not
        recompute and match against the rest of the evidence dict via
        ``eeg.acquisition.continue_readiness.verify_evidence_digest`` --
        a bare truthy ``evidence_digest`` string is no longer sufficient
that check only proved a
        non-empty string was present, not that the dict was genuinely this
        evaluator's own unmodified output. There is no caller exempt from
        this check any more (closure of AUD15-05(b)'s remaining
        "no evidence attached at all" gap, tightened by 's

        (rail) removes the prior
        "staleness is caller-enforced, not guard-enforced, and this guard
        may not invent a threshold" language this docstring used to carry
        for ``checked_at``: staleness is no longer the mechanism at all.
        ``admission_token`` (below) replaces it with call-identity binding
        that needs no clock -- see that field's own docstring.
        ``config_fingerprint`` remains a caller-enforced property where a
        caller's own ``pair_binding`` carries it (not every caller's
        does); it is unaffected by this change.
    admission_token: str | None, optional
         (rail) a fresh
        single-use value generated by the SAME call that computed
        ``full_readiness_evidence`` (``eeg.protocol_start_service.
        _require_full_readiness_before_collection`` for live Start/
        Continue, ``eeg.testing.synthetic_runtime`` for the synthetic
        harness), copied onto this field from that call's own local
        variable -- never derived from ``full_readiness_evidence`` itself,
        so a hand-built or replayed evidence dict cannot forge it.
        ``ProtocolConductor._run``'s execution-boundary guard requires
        this field to equal the token embedded in
        ``full_readiness_evidence["pair_binding"]["admission_token"]``.
        Because each admission call generates a new random token, a
        readiness result that is otherwise genuinely passing and correctly
        pair-bound (``run_id``/``hypothesis_name``) and fingerprint-bound,
        but was computed by an *earlier* call, carries that earlier call's
        token -- which cannot match this call's freshly generated one --
        and is refused. This is a call-identity check, not a time-based
        one: there is no age threshold anywhere in this mechanism.
    """
    run_id: str
    hypothesis_name: str
    blocks: tuple[ProtocolBlock, ...]
    headset_model: Optional[str] = None
    vr_backend: str = "quest_adb"
    prng_seed: Optional[str] = None
    prng_algorithm: Optional[str] = None
    require_vr_ack: bool = True
    ack_timeout_s: float = DEFAULT_ACK_TIMEOUT_S
    adb_stabilization_ms: int = ADB_STABILIZATION_BUFFER_MS
    design: dict = field(default_factory=dict)
    full_readiness_evidence: Optional[dict] = None
    admission_token: Optional[str] = None
    # Campaign-set: more Runs follow this one on the same connection. A normal
    # end then restores the stream (SD close restore_stream=True) and skips
    # stop_eeg_stream; the campaign releases the board. False = single Run.
    more_runs_follow: bool = False

    @property
    def planned_blocks(self) -> int:
        """
        int: The total number of blocks defined in the execution plan.
        """
        return len(self.blocks)

    def sequence(self) -> list[dict]:
        """
        Generates a simplified payload list of all blocks in the sequence.

        Returns
        -------
        list[dict]
            A list of dictionary payloads describing the planned condition sequence.
        """
        return [block.condition_payload() for block in self.blocks]

    def to_dict(self) -> dict:
        """
        Serializes the execution plan to a dictionary.

        Returns
        -------
        dict
            The complete JSON-serializable execution plan representation.
        """
        return {
            "run_id": self.run_id,
            "hypothesis_name": self.hypothesis_name,
            "headset_model": self.headset_model,
            "vr_backend": self.vr_backend,
            "planned_blocks": self.planned_blocks,
            "prng_seed": self.prng_seed,
            "prng_algorithm": self.prng_algorithm,
            "require_vr_ack": self.require_vr_ack,
            "ack_timeout_s": self.ack_timeout_s,
            "adb_stabilization_ms": self.adb_stabilization_ms,
            "design": self.design,
            "sequence": self.sequence(),
            "blocks": [block.to_dict() for block in self.blocks],
        }


class ProtocolExecutionRuntime(Protocol):
    """
    Interface definition for the execution runtime connecting the conductor to hardware APIs.
    """
    async def send_vr_visual_state(self, run_id: str, block: ProtocolBlock, plan: ProtocolExecutionPlan) -> int:
        """Apply the block's visual state only (no rate), before its refresh verification.

        A refresh-managed Run refuses to start its first verification without it.
        """
        ...

    async def send_vr_condition(self, run_id: str, block: ProtocolBlock, plan: ProtocolExecutionPlan) -> int:
        """
        Sends the specific condition block commands to the VR headset.

        Parameters
        ----------
        run_id : str
            The identifier of the active run.
        block : ProtocolBlock
            The block containing the condition properties to display.
        plan : ProtocolExecutionPlan
            The overall execution plan.

        Returns
        -------
        int
            A status code or confirmation identifier.
        """
        ...

    async def send_vr_black(self, run_id: str, reason: str) -> int:
        """
        Forces the VR headset display to go black (the pre- and post-baseline blackout, headset asleep).

        Parameters
        ----------
        run_id : str
            The identifier of the active run.
        reason : str
            The justification for turning the screen black ('pre_baseline' or 'post_baseline').

        Returns
        -------
        int
            A status code or confirmation identifier.
        """
        ...

    async def show_vr_evidence_overlay(self, run_id: str, evidence: dict) -> int:
        """Display the excluded white-scene evidence overlay."""
        ...

    async def restore_vr_pure_white(self, run_id: str) -> int:
        """Remove the evidence overlay and restore the pure-white scene."""
        ...

    async def read_quest_active_mode_pre_request(self) -> dict:
        """one read-only ADB active-mode read before the first refresh request."""
        ...

    async def prepare_quest_refresh(
        self,
        run_id: str,
        block: ProtocolBlock,
        *,
        same_rate: bool,
        policy_name: Optional[str] = None,
        evidence_same_rate: bool = False,
        same_rate_basis: Optional[str] = None,
    ) -> dict:
        """Apply and verify one purpose-labelled refresh revision."""
        ...

    async def post_epoch_quest_refresh_audit(self, refresh_revision: int) -> dict:
        """Finalize retained adherence before the next refresh revision."""
        ...

    async def attach_quest_refresh_screenshot(
        self, refresh_revision: int, screenshot: dict
    ) -> dict:
        """Attach excluded screenshot evidence to a refresh revision."""
        ...

    async def start_quest_refresh_retained(
        self, refresh_revision: int, marker_linkage: dict
    ) -> dict:
        """Activate retained adherence before CONDITION_START."""
        ...

    async def set_vr_refresh_rate(self, hz: int) -> dict:
        """
        Set the provisional Quest refresh configuration. The command outcome
        alone is not evidence of the active physical display mode.
        """
        ...

    async def prepare_vr_ack(self, run_id: str, condition_id: str) -> None:
        """
        Prepares the runtime to receive an acknowledgment for a given condition.

        Parameters
        ----------
        run_id : str
            The identifier of the active run.
        condition_id : str
            The ID of the condition being acknowledged.
        """
        ...

    async def wait_for_vr_ack(self, run_id: str, condition_id: str, timeout_s: float) -> Optional[dict]:
        """
        Waits for the VR headset to acknowledge that it has applied the condition.

        Parameters
        ----------
        run_id : str
            The identifier of the active run.
        condition_id : str
            The ID of the condition.
        timeout_s : float
            Maximum seconds to wait before giving up.

        Returns
        -------
        dict | None
            The acknowledgment payload if successful, or None if it timed out.
        """
        ...

    async def vr_ack_source_ready(self, run_id: str) -> bool:
        """
        Whether a condition sent for ``run_id`` will actually be acknowledged
        (VR emulator enabled, or a real headset browser registered under this
        run's session). Lets the conductor avoid skipping immersive entry when
        the visible page belongs to a different session.
        """
        ...

    async def sleep(self, seconds: float) -> None:
        """
        Provides an asynchronous sleep utility.

        Parameters
        ----------
        seconds : float
            The amount of time to pause execution.
        """
        ...

    async def disable_screen_timeout_for_experiment(self) -> dict:
        """
        Applies the long screen timeout required for headset-off experiment operation.

        Returns
        -------
        dict
            The ADB/backend operation result.
        """
        ...

    async def restore_screen_timeout_default(self) -> dict:
        """
        Restores the normal Quest screen timeout after protocol cleanup.

        Returns
        -------
        dict
            The ADB/backend operation result.
        """
        ...

    async def force_vr_sleep(self) -> dict:
        """
        Forces the headset display into the configured sleep state.

        Returns
        -------
        dict
            The ADB/backend operation result.
        """
        ...

    async def force_vr_wake(self) -> dict:
        """
        Forces the headset display into the configured awake state.

        Returns
        -------
        dict
            The ADB/backend operation result.
        """
        ...

    async def dim_display_for_baseline(self) -> dict:
        """
        Dim the headset display for sleep-baseline recording.

        On real hardware this sets brightness to 1 (OLED pixels off) instead
        of using KEYCODE_SLEEP, because the Quest's clearactivity guard that
        appears after a sleep/wake cycle blocks all browser re-entry. On the
        emulator this calls ``force_vr_sleep`` to model the display as off
        for the EMI signal model.

        Returns
        -------
        dict
            The ADB/backend operation result.
        """
        ...

    async def restore_display_from_baseline(self) -> dict:
        """
        Restore the headset display after sleep-baseline recording.

        On real hardware this restores brightness to 100%. On the emulator
        this calls ``force_vr_wake`` to model the display as on.

        Returns
        -------
        dict
            The ADB/backend operation result.
        """
        ...

    async def run_preflight_impedance(self, run_id: str, hypothesis_name: str) -> dict:
        """
        Triggers an automated pre-flight impedance check before the timed protocol.

        Parameters
        ----------
        run_id : str
            The identifier of the active run.
        hypothesis_name : str
            The name of the hypothesis being tested.

        Returns
        -------
        dict
            The impedance summary payload.
        """
        ...

    async def run_postflight_impedance(self, run_id: str, hypothesis_name: str) -> dict:
        """
        Triggers an automated post-flight impedance check at the end of the timed protocol.

        Parameters
        ----------
        run_id : str
            The identifier of the active run.
        hypothesis_name : str
            The name of the hypothesis being tested.

        Returns
        -------
        dict
            The impedance summary payload.
        """
        ...

    async def enter_immersive_for_experiment(
        self,
        launch_url: Optional[str] = None,
        *,
        relaunch: bool = True,
        attempt: int = 1,
    ) -> dict:
        """
        One immersive-VR entry attempt after the headset wakes.

        Used by the conductor after pre-flight impedance, before the first
        stimulus epoch. When ``launch_url`` is provided the verified DevTools
        entry opens it (``launch_and_enter_immersive``; a fresh browser only
        when ``relaunch`` is true); when ``launch_url`` is None
        ``enter_immersive_verified`` re-confirms the page already loaded on
        the headset. A failure is reported in the returned dict, never raised
        (the conductor also treats a raise as a failed attempt). The conductor
        retries, and aborts the Run with ``immersive_entry_unconfirmed`` when
        no attempt is confirmed.

        Returns
        -------
        dict
            The ADB/backend operation result.
        """
        ...

    async def capture_screenshot(self) -> dict:
        """
        Capture a single PNG screengrab of the headset display.

        Returns
        -------
        dict
            ``{"status": "ok", "content": <png bytes>, ...}`` on success, or
            ``{"status": "error", "message": ...}`` on failure.
        """
        ...

    async def stop_eeg_stream(self) -> dict:
        """
        Stops the OpenBCI stream after protocol files have been finalized.

        Returns
        -------
        dict
            The board stop status.
        """
        ...

    async def broadcast_event(self, message: dict) -> None:
        """
        Broadcasts an event message (e.g., via WebSockets) to update UI clients.

        Parameters
        ----------
        message : dict
            The event dictionary to broadcast.
        """
        ...


class ProtocolExecutionError(RuntimeError):
    """
    Exception raised when there is an error during protocol execution.
    """
    pass


def _round_optional(value: Optional[float], digits: int = 6) -> Optional[float]:
    """
    Utility to safely round a float value that might be None.

    Parameters
    ----------
    value : float | None
        The float to round.
    digits : int, optional
        The number of decimal digits to retain, by default 6.

    Returns
    -------
    float | None
        The rounded value, or None if the input was None.
    """
    if value is None:
        return None
    return round(float(value), digits)


def _optional_float(value) -> Optional[float]:
    """
    Utility to safely cast a value to a float, returning None on failure.

    Parameters
    ----------
    value : Any
        The value to cast.

    Returns
    -------
    float | None
        The cast value, or None if it could not be cast.
    """
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
