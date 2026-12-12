"""Builds a :class:`ProtocolExecutionPlan` from an :class:`ExperimentProtocol`:
block ordering (including aliasing-sequence permutations), design metadata,
timed-interval sequencing and operational-duration estimation.

Split out of the former single-file ``eeg/protocol_execution.py`` (move-only,

Five module-level constants this file reads (``DEFAULT_BLOCK_DURATION_S``,
``MASTER_BASELINE_DURATION_S``, ``MASTER_IMMERSIVE_SETTLE_S`` and
``ALIASING_REFRESH_STABILIZATION_S``) are read through the live
``eeg.protocol_execution`` package object (``_pe.<NAME>``) rather than as
plain imported names, at the exact call sites that read them. This is not a
logic change: it preserves the pre-split behaviour where
``tests/test_aliasing_protocols.py`` (and the module's own top-of-file
comment) monkeypatch ``eeg.protocol_execution.<NAME>`` and expect every
consumer -- conductor and scheduler alike -- to observe the patched value.
A plain ``from eeg.protocol_execution import MASTER_BASELINE_DURATION_S``
would bind a frozen copy in this module's own namespace and silently stop
observing those patches once the class/functions using it lived in a
different module object than the one being patched.
"""

from __future__ import annotations

from typing import Optional

import eeg.protocol_execution as _pe

from eeg.aliasing_sequence import (
    ALIASING_HYPOTHESIS,
    ALIASING_NOVEL_TYPE,
    ALIASING_PERMUTATION_COUNT,
    ALIASING_REVERSE_PAIR_COUNT,
    ALIASING_SEQUENCE_METHOD,
    ALIASING_REFRESH_STABILIZATION_S,
    count_epoch_boundaries,
    count_refresh_transitions,
    flatten_permutations,
    paired_reversal_exhaustive_permutations,
    plan_from_config,
)
from eeg.contracts.timing import (
    FILTER_ISOLATION_CONTEXT_S,
    FILTER_ISOLATION_GUARD_HOLD_S,
    FILTER_ISOLATION_GUARD_SCHEMA,
)
from eeg.contracts.virtual_clock import resolve_virtual_clock, scaled_duration_s
from eeg.protocols import (
    ADB_STABILIZATION_BUFFER_MS,
    ExperimentProtocol,
    PRNG_ALGORITHM,
)
from eeg.technical_validation.refresh_settling import METHOD_ID as REFRESH_SETTLING_METHOD_ID
from vr.backends import vr_backend_for_headset
from vr.refresh_state import policy_profile
from emulators.refresh_boundary_budget import phase6b_boundary_budget
from emulators.semantic_marker_codec import (
    SEMANTIC_MARKER_PROTOCOL_VERSION,
    FrameType,
    SemanticMarkerFrame,
    build_condition_payload,
)
from emulators.semantic_transmission import (
    DEFAULT_SEMANTIC_TRANSMISSION_TIMING,
    calculate_frame_timing,
)

from eeg.protocol_execution.shared import (
    ProtocolBlock,
    ProtocolExecutionPlan,
    TimedProtocolInterval,
    DEFAULT_ACK_TIMEOUT_S,
    DRILL_BASELINE_DURATION_S,
    DRILL_BLOCK_DURATION_S,
    DRILL_REFRESH_STABILIZATION_S,
    MASTER_HARDWARE_SETTLE_S,
    _round_optional,
)


def build_execution_plan(protocol: ExperimentProtocol, *, run_id: str, config: Optional[dict] = None) -> ProtocolExecutionPlan:
    """
    Constructs an execution plan dynamically based on the requested protocol.

    Parameters
    ----------
    protocol : ExperimentProtocol
        The protocol configuration object.
    run_id : str
        The run identifier.
    config : dict | None, optional
        Additional overrides for planning, by default None.

    Returns
    -------
    ProtocolExecutionPlan
        The generated executable sequence plan.
    """
    config = dict(config or {})
    # Drill timing scales the design authority's default durations down for
    # rehearsal/drill Runs; it never overrides an explicit config value --
    # block_duration_s / refresh_stabilization_s / master_baseline_duration_s
    # set explicitly in config still win. See eeg/contracts/run_timing.py.
    drill_timing = bool(config.get("drill_timing", False))
    # "both" (virtual clock) a single clock_scale, when present, scales
    # the block/transition/baseline defaults uniformly and takes priority
    # over the older, asymmetric drill_timing literals below -- it is the
    # newer mechanism; drill_timing is kept only as a smoke-test alias into
    # the same clock (see eeg/protocol_start_service.py::_requested_clock_scale)
    # and is otherwise unchanged here. See eeg/contracts/virtual_clock.py.
    raw_clock_scale = config.get("clock_scale")
    virtual_clock = resolve_virtual_clock(raw_clock_scale) if raw_clock_scale is not None else None
    default_block_duration_s = (
        scaled_duration_s(_pe.DEFAULT_BLOCK_DURATION_S, virtual_clock)
        if virtual_clock is not None
        else (DRILL_BLOCK_DURATION_S if drill_timing else _pe.DEFAULT_BLOCK_DURATION_S)
    )
    block_duration_s = float(config.get("block_duration_s") or config.get("duration_s") or default_block_duration_s)
    require_vr_ack = bool(config.get("require_vr_ack", True))
    ack_timeout_s = float(config.get("vr_ack_timeout_s") or DEFAULT_ACK_TIMEOUT_S)
    stabilization_ms = int(config.get("adb_stabilization_ms") or ADB_STABILIZATION_BUFFER_MS)
    seed = None if protocol.hypothesis_name == ALIASING_HYPOTHESIS else config.get("prng_seed") or protocol.prng_seed
    headset_model = config.get("headset_model") or config.get("headset") or protocol.headset
    vr_backend = config.get("vr_backend") or vr_backend_for_headset(headset_model)
    
    # Resolve the appropriate sequence planner for the given hypothesis
    planner = _planner_for(protocol.hypothesis_name)
    blocks = planner(protocol, block_duration_s=block_duration_s, config=config, require_vr_ack=require_vr_ack)
    phase7a1_attempt = config.get("phase7a1_attempt")
    semantic_attempt_key = (
        phase7a1_attempt.get("attempt_key")
        if isinstance(phase7a1_attempt, dict)
        else None
    )
    ordinary_attempt_shape = (
        isinstance(phase7a1_attempt, dict)
        and any(
            phase7a1_attempt.get(field)
            for field in ("attempt_id", "attempt_key", "run_dir")
        )
    )
    if ordinary_attempt_shape and not semantic_attempt_key:
        raise ValueError("Ordinary Phase 7A1 attempt identity is missing attempt_key")
    # the marker identity of a new Run is made from the campaign id AND the
    # attempt key. The id is read from the attempt's own record (written at
    # allocation, before the card opens); a Run without one does not start.
    semantic_campaign_id = (
        str(phase7a1_attempt.get("campaign_id") or "").strip()
        if isinstance(phase7a1_attempt, dict)
        else ""
    )
    if ordinary_attempt_shape and not semantic_campaign_id:
        raise ValueError(
            "semantic_campaign_id_missing: the attempt's own record carries no "
            "campaign id, so its marker identity cannot be made; the Run does not start"
        )

    default_stabilization_s = (
        scaled_duration_s(_pe.ALIASING_REFRESH_STABILIZATION_S, virtual_clock)
        if virtual_clock is not None
        else (DRILL_REFRESH_STABILIZATION_S if drill_timing else _pe.ALIASING_REFRESH_STABILIZATION_S)
    )
    default_baseline_duration_s = (
        scaled_duration_s(_pe.MASTER_BASELINE_DURATION_S, virtual_clock)
        if virtual_clock is not None
        else (DRILL_BASELINE_DURATION_S if drill_timing else _pe.MASTER_BASELINE_DURATION_S)
    )
    design = {
        **_design_metadata(
            protocol, blocks, block_duration_s=block_duration_s,
            stabilization_s=float(config.get("refresh_stabilization_s") or default_stabilization_s),
        ),
        "drill_timing": drill_timing,
        "clock_scale": float(virtual_clock.clock_scale) if virtual_clock is not None else 1.0,
        "virtual_clock": virtual_clock.to_dict() if virtual_clock is not None else None,
        "master_baseline_duration_s": float(
            config.get("master_baseline_duration_s") or default_baseline_duration_s
        ),
        "acquisition_mode": config.get("acquisition_mode", "nonformal"),
        "vr_selected_mode": config.get("vr_selected_mode"),
        "eeg_selected_mode": config.get("eeg_selected_mode"),
        "phase6b_nonformal_enabled": bool(config.get("phase6b_nonformal_enabled", False)),
        "main_refresh_adherence_enabled": bool(
            config.get("main_refresh_adherence_enabled", False)
        ),
        "quest_refresh_policy": config.get("quest_refresh_policy"),
        "approved_refresh_stabilization_s": config.get(
            "approved_refresh_stabilization_s"
        ),
        "refresh_settling_method_id": config.get("refresh_settling_method_id"),
        "phase7a1_attempt": bool(config.get("phase7a1_attempt")),
        "attempt_key": semantic_attempt_key,
        "campaign_id": semantic_campaign_id or None,
        "filter_isolation_guard_schema": FILTER_ISOLATION_GUARD_SCHEMA,
        "filter_isolation_guard_s": FILTER_ISOLATION_CONTEXT_S,
        "filter_isolation_guard_hold_s": FILTER_ISOLATION_GUARD_HOLD_S,
        "filter_isolation_guard_count": (
            len(blocks) if bool(config.get("phase7a1_attempt")) else 0
        ),
        "filter_isolation_guard_scope": (
            "post_condition_end_same_refresh_pure_white_excluded"
        ),
        "scientific_purpose": config.get("scientific_purpose"),
        "input_type": config.get("input_type") or "synthetic_fixture",
        "allocation_slot_ref": (config.get("frozen_allocation") or {}).get("run_slot_id"),
        "allocation_slot_entry_digest": (config.get("frozen_allocation") or {}).get("allocation_slot_entry_digest"),
        "consumes_formal_slot": bool((config.get("frozen_allocation") or {}).get("consumes_formal_slot", False)),
        "formal_slot_effect": (config.get("frozen_allocation") or {}).get("formal_slot_effect"),
    }
    if (
        protocol.hypothesis_name == ALIASING_HYPOTHESIS
        and design["main_refresh_adherence_enabled"]
    ):
        if str(design.get("scientific_purpose") or "").upper() not in {"MAIN_EXPERIMENT", "TECHNICAL_VALIDATION"}:
            raise ValueError("Main refresh adherence requires MAIN_EXPERIMENT or TECHNICAL_VALIDATION purpose")
        if design.get("quest_refresh_policy") != "experiment1_main_refresh_adherence":
            raise ValueError("Main refresh adherence requires its explicit policy profile")
        if not design.get("phase7a1_attempt"):
            raise ValueError("Main refresh adherence requires current semantic readiness")
        approved_s = design.get("approved_refresh_stabilization_s")
        if approved_s is None or float(approved_s) <= 0.0:
            raise ValueError("Attempt-frozen Main refresh-settling approval is absent")
        if float(design.get("refresh_reset_buffer_s") or 0.0) != float(approved_s):
            raise ValueError("Main refresh-settling plan diverges from frozen approval")
        if design.get("refresh_settling_method_id") != REFRESH_SETTLING_METHOD_ID:
            raise ValueError("Main refresh-settling method authority is absent or obsolete")
        design.update({
            "transition_visual_state": "WHITE",
            "refresh_settling_reference": "pure_white_restored_after_destination_refresh_verification",
            "refresh_stabilization_authority": "attempt_frozen_approved_refresh_stabilization_s",
            "initial_condition_preparation_count": 1,
            "initial_condition_preparation_role": "excluded_pre_first_not_inter_epoch_boundary",
            "retained_epoch_count": len(blocks),
            "inter_epoch_boundary_count": max(0, len(blocks) - 1),
            "retained_epoch_duration_s": float(block_duration_s),
        })
    if protocol.hypothesis_name == ALIASING_HYPOTHESIS and design["phase6b_nonformal_enabled"]:
        policy = policy_profile(design.get("quest_refresh_policy") or "descriptive_only")
        mode = "emulator" if str(design.get("vr_selected_mode")) == "emulator" else "real"
        budgets = {
            "changed": phase6b_boundary_budget(policy, vr_mode=mode, rate_changed=True).to_dict(),
            "same_rate": phase6b_boundary_budget(policy, vr_mode=mode, rate_changed=False).to_dict(),
        }
        # Every retained epoch in this formal Run has one preceding
        # excluded boundary. The first epoch has no predecessor, so its fresh
        # request uses the changed-rate provisional budget. The final post-epoch
        # audit is a separate excluded interval and is measured at runtime.
        boundary_total_s = float(budgets["changed"]["configured_boundary_seconds"])
        changed_boundary_count = 1
        same_rate_boundary_count = 0
        for current, upcoming in zip(blocks, blocks[1:]):
            key = "same_rate" if int(current.rate_hz) == int(upcoming.rate_hz) else "changed"
            boundary_total_s += float(budgets[key]["configured_boundary_seconds"])
            if key == "same_rate":
                same_rate_boundary_count += 1
            else:
                changed_boundary_count += 1
        stimulus_total_s = len(blocks) * float(block_duration_s)
        planned_excluding_final_audit_s = stimulus_total_s + boundary_total_s
        design.update({
            "transition_visual_state": "WHITE",
            "phase6b_boundary_budgets": budgets,
            "pre_first_excluded_boundary_seconds": float(
                budgets["changed"]["configured_boundary_seconds"]
            ),
            "refresh_reset_buffer_s": None,
            "reset_duration_s": round(boundary_total_s, 3),
            "pre_epoch_excluded_boundary_count": len(blocks),
            "changed_rate_pre_epoch_boundary_count": changed_boundary_count,
            "same_rate_pre_epoch_boundary_count": same_rate_boundary_count,
            "pre_epoch_excluded_boundary_duration_s": round(boundary_total_s, 3),
            "final_post_epoch_audit_interval_count": 1,
            "total_excluded_interval_count": len(blocks) + 1,
            "final_post_epoch_audit_duration_s": None,
            "final_post_epoch_audit_duration_semantics": "measured_at_runtime_separate_from_pre_epoch_budget",
            # Compatibility duration excludes the separately measured final
            # audit; its scope is explicit in adjacent persisted fields.
            "planned_total_duration_s": round(planned_excluding_final_audit_s, 3),
            "planned_total_duration_min": round(planned_excluding_final_audit_s / 60.0, 3),
            "planned_total_duration_scope": "single_formal_run_retained_epochs_plus_pre_epoch_boundaries_excludes_final_post_epoch_audit",
            "complete_sequence_duration_formula": (
                f"{round(planned_excluding_final_audit_s, 3):g} + measured_final_post_epoch_audit_duration_s"
            ),
            "formal_run_count": 24,
            "retained_epochs_per_formal_run": len(blocks),
            "complete_experiment_retained_epoch_count": len(blocks) * 24,
            "phase6b_boundary_count_scope": "single_formal_run",
            "adjacent_changed_rate_boundary_count_per_formal_run": max(0, changed_boundary_count - 1),
            "changed_rate_pre_epoch_boundary_count_per_formal_run": changed_boundary_count,
            "same_rate_pre_epoch_boundary_count_per_formal_run": same_rate_boundary_count,
            "pre_epoch_excluded_boundary_count_per_formal_run": len(blocks),
            "final_post_epoch_audit_interval_count_per_formal_run": 1,
            "total_excluded_interval_count_per_formal_run": len(blocks) + 1,
            "changed_rate_pre_epoch_boundary_count_across_experiment": changed_boundary_count * 24,
            "same_rate_pre_epoch_boundary_count_across_experiment": same_rate_boundary_count * 24,
            "pre_epoch_excluded_boundary_count_across_experiment": len(blocks) * 24,
            "final_post_epoch_audit_interval_count_across_experiment": 24,
            "total_excluded_interval_count_across_experiment": (len(blocks) + 1) * 24,
            "pre_epoch_excluded_boundary_duration_across_experiment_s": round(boundary_total_s * 24, 3),
            "retained_acquisition_duration_across_experiment_s": round(stimulus_total_s * 24, 3),
            "planned_total_duration_across_experiment_excluding_final_audits_s": round(
                planned_excluding_final_audit_s * 24, 3
            ),
            "complete_experiment_duration_semantics": "cumulative_across_24_separate_runs_excludes_preparation_impedance_sd_breaks_and_final_audits",
            "screenshot_policy": {
                "session_start_attempts": 1,
                "session_start_attempts_scope": "per_formal_run",
                "retained_epoch_attempts": len(blocks),
                "retained_epoch_attempts_scope": "per_formal_run",
                "condition_attempts_per_formal_run": len(blocks),
                "complete_experiment_condition_attempts": len(blocks) * 24,
                "complete_experiment_session_start_attempts": 24,
                "retained_epoch_capture_interval": "immediately_preceding_excluded_boundary",
            },
        })

    return ProtocolExecutionPlan(
        run_id=run_id,
        hypothesis_name=protocol.hypothesis_name,
        blocks=tuple(blocks),
        headset_model=headset_model,
        vr_backend=vr_backend,
        prng_seed=seed,
        prng_algorithm=PRNG_ALGORITHM if seed else None,
        require_vr_ack=require_vr_ack,
        ack_timeout_s=ack_timeout_s,
        adb_stabilization_ms=stabilization_ms,
        design=design,
    )


def _planner_for(hypothesis_name: str):
    """
    Retrieves the planner function for a specific hypothesis.

    Parameters
    ----------
    hypothesis_name : str
        The name of the hypothesis.

    Returns
    -------
    callable
        The function responsible for building the block sequence.
    """
    planners = {
        "aliasing_nyquist_proof": _aliasing_blocks,
    }
    return planners[hypothesis_name]


def _requires_epoch_boundary_stabilization(plan: ProtocolExecutionPlan, block: ProtocolBlock, next_block: ProtocolBlock) -> bool:
    """
    Evaluates whether the boundary between two blocks requires a stabilization buffer.

    Parameters
    ----------
    plan : ProtocolExecutionPlan
        The current execution plan.
    block : ProtocolBlock
        The preceding block.
    next_block : ProtocolBlock
        The upcoming block.

    Returns
    -------
    bool
        True if stabilization is needed, False otherwise.
    """
    # For aliasing proofs, any transition between rates requires stabilization
    return (
        plan.hypothesis_name == ALIASING_HYPOTHESIS
        and block.rate_hz is not None
        and next_block.rate_hz is not None
    )


def _timed_sequence_intervals(plan: ProtocolExecutionPlan) -> list[TimedProtocolInterval]:
    """
    Transforms a sequential list of blocks into a timed array of intervals, injecting
    stabilization buffers where needed.

    Parameters
    ----------
    plan : ProtocolExecutionPlan
        The execution plan holding the raw blocks.

    Returns
    -------
    list[TimedProtocolInterval]
        A strictly sequenced list of intervals, including metadata about timing boundaries.
    """
    intervals: list[TimedProtocolInterval] = []
    cursor_s = 0.0
    for index, block in enumerate(plan.blocks):
        duration_s = float(block.duration_s)
        intervals.append(
            TimedProtocolInterval(
                interval_type="stimulus_epoch",
                offset_start_s=cursor_s,
                offset_end_s=cursor_s + duration_s,
                duration_s=duration_s,
                block=block,
            )
        )
        cursor_s += duration_s

        if (
            plan.hypothesis_name == ALIASING_HYPOTHESIS
            and bool((plan.design or {}).get("phase7a1_attempt"))
        ):
            intervals.append(
                TimedProtocolInterval(
                    interval_type="filter_isolation_guard",
                    offset_start_s=cursor_s,
                    offset_end_s=cursor_s + FILTER_ISOLATION_GUARD_HOLD_S,
                    duration_s=FILTER_ISOLATION_GUARD_HOLD_S,
                    block=block,
                )
            )
            cursor_s += FILTER_ISOLATION_GUARD_HOLD_S
        
        # Inject stabilization intervals at epoch boundaries
        next_block = plan.blocks[index + 1] if index + 1 < len(plan.blocks) else None
        if next_block is not None and _requires_epoch_boundary_stabilization(plan, block, next_block):
            if bool((plan.design or {}).get("phase6b_nonformal_enabled")):
                policy_name = (plan.design or {}).get("quest_refresh_policy") or "descriptive_only"
                thresholds = policy_profile(policy_name).thresholds
                same_rate = int(block.rate_hz) == int(next_block.rate_hz)
                vr_mode = str((plan.design or {}).get("vr_selected_mode") or "real")
                key = f"{'emulator' if vr_mode == 'emulator' else 'real'}_{'same' if same_rate else 'changed'}_boundary_seconds"
                stabilization_s = float(thresholds[key])
            else:
                stabilization_s = float(
                    (plan.design or {}).get("refresh_reset_buffer_s")
                    or _pe.ALIASING_REFRESH_STABILIZATION_S
                )
            intervals.append(
                TimedProtocolInterval(
                    interval_type="refresh_stabilization",
                    offset_start_s=cursor_s,
                    offset_end_s=cursor_s + stabilization_s,
                    duration_s=stabilization_s,
                    block=block,
                    next_block=next_block,
                )
            )
            cursor_s += stabilization_s
    return intervals


def _planned_timed_sequence_duration_s(plan: ProtocolExecutionPlan) -> float:
    """
    Calculates the total time required to run all blocks and stabilization intervals.

    Parameters
    ----------
    plan : ProtocolExecutionPlan
        The plan to analyze.

    Returns
    -------
    float
        The total duration in seconds.
    """
    intervals = _timed_sequence_intervals(plan)
    return float(intervals[-1].offset_end_s) if intervals else 0.0


def _board_is_real_hardware(board_manager) -> bool:
    """True only when the board manager says plainly it is not the emulator.

    N6 (PM pm157): ``BrainFlowManager.is_emulator`` is a ``@property`` (a bool),
    while some doubles expose a method; both shapes are read. Only an exact
    ``False`` counts as real hardware.
    """

    try:
        is_emulator = getattr(board_manager, "is_emulator", None)
        if callable(is_emulator):
            is_emulator = is_emulator()
    except (TypeError, ValueError, RuntimeError):
        return False
    return is_emulator is False


def _estimated_operational_duration(plan: ProtocolExecutionPlan, board_manager) -> dict:
    """Estimate the complete master wrapper, not only retained intervals."""

    design = dict(plan.design or {})
    phase6b = bool(design.get("phase6b_nonformal_enabled"))
    sequence_s = float(
        design.get("planned_total_duration_s")
        if phase6b and design.get("planned_total_duration_s") is not None
        else _planned_timed_sequence_duration_s(plan)
    )
    final_audit_s = 0.0
    budgets = design.get("phase6b_boundary_budgets") or {}
    if phase6b and budgets:
        final_audit_s = max(
            float((value or {}).get("configured_boundary_seconds") or 0.0)
            for value in budgets.values()
        )
    initial_condition_preparation_s = 0.0
    if bool(design.get("main_refresh_adherence_enabled")):
        initial_condition_preparation_s = float(
            design.get("refresh_reset_buffer_s") or 0.0
        )

    impedance_per_sweep_s = 16.0 * 5.25
    if _board_is_real_hardware(board_manager):
        # Display estimate only: the real board runs the sequential hardware
        # contact sweep, so use that sweep's own operator estimate (the same
        # bound eeg/protocols/sd_span.py plans the SD span with), not the
        # emulator's per-channel delay.
        from eeg.board import NUM_EEG_CHANNELS
        from eeg.cyton_impedance_transaction import estimated_impedance_duration_s

        impedance_per_sweep_s = float(estimated_impedance_duration_s(NUM_EEG_CHANNELS))
    else:
        estimate_impedance = getattr(
            board_manager, "emulator_impedance_estimated_duration_s", None
        )
        if callable(estimate_impedance):
            try:
                impedance_per_sweep_s = float(estimate_impedance())
            except (TypeError, ValueError, RuntimeError):
                pass

    semantic_tail_s = 0.0
    condition_onset_markers_s = 0.0
    if bool(design.get("phase7a1_attempt")):
        # Display estimate only: every condition onset sends one semantic
        # marker frame (with at most one resend) before its stimulus starts,
        # outside the timed intervals counted in timed_sequence_s.
        condition_onset_markers_s = len(plan.blocks) * float(
            calculate_frame_timing(
                SemanticMarkerFrame(
                    frame_type=FrameType.CONDITION_ONSET,
                    protocol_version=SEMANTIC_MARKER_PROTOCOL_VERSION,
                    semantic_event_id=0,
                    payload=build_condition_payload(
                        condition_code=1,
                        sequence_index=0,
                        permutation_index=1,
                        position_within_permutation=1,
                    ),
                ),
                timing=DEFAULT_SEMANTIC_TRANSMISSION_TIMING,
            ).maximum_retry_duration_s
        )
        semantic_tail_s = float(
            calculate_frame_timing(
                SemanticMarkerFrame(
                    frame_type=FrameType.RUN_END,
                    protocol_version=SEMANTIC_MARKER_PROTOCOL_VERSION,
                    semantic_event_id=0,
                    payload=b"\0" * 8,
                ),
                timing=DEFAULT_SEMANTIC_TRANSMISSION_TIMING,
            ).maximum_retry_duration_s
        )

    breakdown = {
        "timed_sequence_s": round(sequence_s, 3),
        "initial_condition_preparation_minimum_s": round(
            initial_condition_preparation_s, 3
        ),
        "final_post_epoch_audit_allowance_s": round(final_audit_s, 3),
        "baseline_s": round(
            float(design.get("master_baseline_duration_s") or _pe.MASTER_BASELINE_DURATION_S) * 2.0, 3
        ),
        "hardware_settle_s": round(MASTER_HARDWARE_SETTLE_S * 3.0, 3),
        "immersive_settle_allowance_s": round(_pe.MASTER_IMMERSIVE_SETTLE_S, 3),
        "impedance_s": round(impedance_per_sweep_s * 2.0, 3),
        "semantic_run_end_tail_s": round(semantic_tail_s, 3),
        "condition_onset_markers_s": round(condition_onset_markers_s, 3),
    }
    return {
        "estimated_total_duration_s": round(sum(breakdown.values()), 3),
        "estimated_impedance_duration_s": round(impedance_per_sweep_s * 2.0, 3),
        "estimated_duration_scope": "complete_master_operational_wrapper",
        "estimated_duration_breakdown": breakdown,
    }


def _design_metadata(
    protocol: ExperimentProtocol,
    blocks: list[ProtocolBlock],
    *,
    block_duration_s: float,
    stabilization_s: float = ALIASING_REFRESH_STABILIZATION_S,
) -> dict:
    """
    Assembles a dictionary of experiment design statistics (counts, permutations, durations).

    Parameters
    ----------
    protocol : ExperimentProtocol
        The original protocol object.
    blocks : list[ProtocolBlock]
        The sequence of assembled blocks.
    block_duration_s : float
        The requested duration per block.

    Returns
    -------
    dict
        A metadata mapping summarizing the entire test design.
    """
    if protocol.hypothesis_name != ALIASING_HYPOTHESIS:
        return {}

    rates = [int(rate) for rate in protocol.rates]
    rate_counts = {str(rate): sum(1 for block in blocks if block.rate_hz == rate) for rate in rates}
    position_counts = {
        str(rate): {
            str(position): sum(
                1
                for block in blocks
                if block.rate_hz == rate and block.position_in_permutation == position
            )
            for position in range(1, len(rates) + 1)
        }
        for rate in rates
    }
    alias_targets = {str(rate): _alias_frequency(rate, 125.0) for rate in rates}
    sequence = [int(block.rate_hz) for block in blocks]
    refresh_transition_count = count_refresh_transitions(sequence)
    epoch_boundary_count = count_epoch_boundaries(sequence)
    refresh_reset_buffer_s = float(stabilization_s)
    stimulus_duration_s = len(blocks) * float(block_duration_s)
    reset_duration_s = epoch_boundary_count * refresh_reset_buffer_s
    run_number = blocks[0].aliasing_sequence_run_number if blocks else None
    sequence_type = blocks[0].aliasing_sequence_type if blocks else None
    base_seed = blocks[0].aliasing_sequence_seed if blocks else None
    
    return {
        "type": "paired_reversal_exhaustive_session_reversal",
        "method": ALIASING_SEQUENCE_METHOD,
        "rates_hz": rates,
        "run_number": run_number,
        "sequence_type": sequence_type,
        "base_seed": base_seed,
        "sequence_length": len(sequence),
        "permutation_count": ALIASING_PERMUTATION_COUNT,
        "reverse_pair_count": ALIASING_REVERSE_PAIR_COUNT,
        "blocks_per_order": len(rates),
        "counterbalancing_scope": "24 formal Runs per complete experiment as 12 immediate reverse pairs; even valid acquisition sessions reverse the preceding odd session sequence",
        "planned_blocks": len(blocks),
        "block_duration_s": float(block_duration_s),
        "stimulus_duration_s": round(stimulus_duration_s, 3),
        "stimulus_duration_min": round(stimulus_duration_s / 60.0, 3),
        "refresh_transition_count": refresh_transition_count,
        "refresh_rate_change_count": refresh_transition_count,
        "epoch_boundary_count": epoch_boundary_count,
        "inter_epoch_stabilization_count": epoch_boundary_count,
        "same_rate_boundary_count": max(0, epoch_boundary_count - refresh_transition_count),
        "refresh_reset_buffer_s": refresh_reset_buffer_s,
        "reset_duration_s": round(reset_duration_s, 3),
        "planned_total_duration_s": round(stimulus_duration_s + reset_duration_s, 3),
        "planned_total_duration_min": round((stimulus_duration_s + reset_duration_s) / 60.0, 3),
        "impedance_policy": "pre_post_only_no_between_block_checks",
        "rate_counts": rate_counts,
        "position_counts": position_counts,
        "expected_sd_peak_targets_hz": {str(rate): float(rate) for rate in rates},
        "expected_live_alias_targets_hz": alias_targets,
    }


def _aliasing_blocks(protocol: ExperimentProtocol, *, block_duration_s: float, config: dict, require_vr_ack: bool) -> list[ProtocolBlock]:
    """
    Builds the specific condition blocks for the 'aliasing_nyquist_proof' hypothesis.

    Parameters
    ----------
    protocol : ExperimentProtocol
        The experimental protocol template.
    block_duration_s : float
        The planned duration per block.
    config : dict
        Additional configuration and overrides.
    require_vr_ack : bool
        Whether to require VR confirmation per block.

    Returns
    -------
    list[ProtocolBlock]
        A structured list of initialized blocks.
    """
    aliasing_plan = plan_from_config(config)
    if aliasing_plan is not None:
        sequence = list(aliasing_plan.sequence)
        run_number = int(aliasing_plan.run_number)
        sequence_type = aliasing_plan.sequence_type
        base_seed = aliasing_plan.base_seed
    else:
        base_seed = str(config.get("aliasing_sequence_seed") or "manual-preview")
        sequence = [int(rate) for rate in config.get("presentation_order_rates") or flatten_permutations(paired_reversal_exhaustive_permutations(base_seed))]
        run_number = int(config.get("aliasing_sequence_run_number") or 1)
        sequence_type = str(config.get("aliasing_sequence_type") or ALIASING_NOVEL_TYPE)
        
    headset_model = config.get("headset_model") or "Meta Quest 2"
    vr_backend = config.get("vr_backend") or vr_backend_for_headset(headset_model)
    blocks = []
    
    # Iterate through the flattened sequence to construct the blocks
    for sequence_position, rate in enumerate(sequence, start=1):
        index = len(blocks)
        permutation_index = ((sequence_position - 1) // 4) + 1
        position_in_permutation = ((sequence_position - 1) % 4) + 1
        permutation_start = (permutation_index - 1) * len(protocol.rates)
        permutation = tuple(int(item) for item in sequence[permutation_start:permutation_start + len(protocol.rates)])
        
        blocks.append(
            ProtocolBlock(
                index=index,
                condition_id=f"{protocol.hypothesis_name}-{index + 1:03d}",
                condition=f"WHITE_{rate}HZ",
                visual_state="WHITE",
                rate_hz=int(rate),
                duration_s=block_duration_s,
                requires_vr_ack=require_vr_ack,
                headset_model=headset_model,
                vr_backend=vr_backend,
                position_in_order=sequence_position,
                aliasing_sequence_run_number=run_number,
                aliasing_sequence_type=sequence_type,
                aliasing_sequence_seed=base_seed,
                permutation_index=permutation_index,
                position_in_permutation=position_in_permutation,
                permutation=permutation,
                expected_sd_peak_hz=float(rate),
                expected_lsl_alias_hz=_alias_frequency(rate, 125.0),
            )
        )
    return blocks


def _alias_frequency(frequency_hz: int | float, sample_rate_hz: int | float) -> float:
    """
    Computes the aliased frequency that will be visible in the downsampled or raw data.

    Parameters
    ----------
    frequency_hz : int | float
        The original signal frequency (e.g., refresh rate).
    sample_rate_hz : int | float
        The sampling rate of the measuring device (e.g., 125 Hz for Cyton Daisy).

    Returns
    -------
    float
        The expected aliased frequency component.
    """
    # Computes the folded frequency centered around the Nyquist frequency
    folded = abs(
        ((float(frequency_hz) + float(sample_rate_hz) / 2.0) % float(sample_rate_hz))
        - float(sample_rate_hz) / 2.0
    )
    return round(folded, 3)

