"""Protocol definitions, the protocol registry, and planning-duration
calculations.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed: this
module owns ``ExperimentProtocol``, ``PROTOCOL_REGISTRY``, the header
constants the original module defined immediately above ``ExperimentProtocol``
(``NUM_EEG_CHANNELS`` through ``PROTOCOL_KEYS``), and the free functions that
estimate a protocol's planned duration, block count, refresh-transition
count and stabilization-boundary count from its definition and an optional
run config. These constants and functions are also consumed by
``eeg.protocols.run_manager`` and ``eeg.protocols.sd_text_parse``, which
import them from here rather than redefining them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from eeg.aliasing_sequence import (
    ALIASING_EPOCH_COUNT,
    ALIASING_HYPOTHESIS,
    ALIASING_PLANNED_EPOCH_BOUNDARIES,
    ALIASING_PLANNED_REFRESH_TRANSITIONS,
    ALIASING_REFRESH_STABILIZATION_S,
    ALIASING_SEQUENCE_METHOD,
    aliasing_base_permutation_table,
    count_epoch_boundaries,
    count_refresh_transitions,
    plan_from_config,
)
from eeg.contracts.run_timing import EXPERIMENT1_RUN_TIMING
from eeg.contracts.virtual_clock import resolve_virtual_clock, scaled_duration_s

from .manifest_utils import _json_safe

NUM_EEG_CHANNELS = 16
ADB_STABILIZATION_BUFFER_MS = 2000
PRNG_ALGORITHM = "xmur3_mulberry32"
# Sourced from the Run-timing design authority (eeg/contracts/run_timing.py);
# see estimate_protocol_duration_s / refresh_rate_reset_buffer_s below for
# where a config's ``drill_timing`` flag is applied to these estimates.
DEFAULT_PROTOCOL_BLOCK_DURATION_S = EXPERIMENT1_RUN_TIMING.condition_duration_s
DRILL_PROTOCOL_BLOCK_DURATION_S = EXPERIMENT1_RUN_TIMING.drill_condition_duration_s
DEFAULT_SD_DURATION = "1hr"
TIMING_QC_CSV = "timing_qc.csv"
TIMING_QC_JSON = "timing_qc.json"
TIMING_QC_JOURNAL = "timing_qc.intervals.jsonl"
TIMING_QC_FIELDNAMES = [
    "interval_type",
    "sequence_index",
    "boundary_index",
    "condition_id",
    "visual_state",
    "rate_hz",
    "from_rate_hz",
    "to_rate_hz",
    "scheduled_start_monotonic",
    "scheduled_end_monotonic",
    "actual_start_monotonic",
    "actual_end_monotonic",
    "scheduled_duration_s",
    "actual_duration_s",
    "start_lateness_ms",
    "end_lateness_ms",
    "duration_error_ms",
    "cumulative_sequence_error_ms",
    "qc_level",
    # (h1_timing_qc_v2) the WARN / CRITICAL thresholds this row was rated against.
    "qc_warning_threshold_ms",
    "qc_critical_threshold_ms",
]
SD_DURATION_SECONDS = {
    "5min": 5 * 60,
    "15min": 15 * 60,
    "30min": 30 * 60,
    "1hr": 60 * 60,
    "2hr": 2 * 60 * 60,
    "4hr": 4 * 60 * 60,
    "12hr": 12 * 60 * 60,
    "24hr": 24 * 60 * 60,
}
PROTOCOL_KEYS = (
    "aliasing_nyquist_proof",
)


@dataclass(frozen=True)
class ExperimentProtocol:
    """
    Defines the parameters and metadata for a specific experimental protocol.

    This class serves as a canonical representation of a protocol's design,
    including its hypothesis, equipment requirements, and stimulus configurations.
    It is used by the Flightdeck, Data Management, and Analysis workspaces.

    Parameters
    ----------
    hypothesis_name : str
        The unique identifier for the hypothesis being tested.
    display_name : str
        A human-readable name for the protocol.
    headset : str
        The target VR headset model (e.g., 'Quest 2').
    route_behavior : str
        A description of how the protocol routes and executes.
    rates : list[int]
        The set of display refresh rates (in Hz) used in the protocol.
    visual_states : list[str]
        The visual stimuli states (e.g., 'WHITE', 'BLACK') presented.
    description : str
        A general overview of the protocol's purpose and methodology.
    hypothesis : str
        The specific scientific hypothesis being tested.
    research_question : str
        The primary research question the protocol addresses.
    modulated_parameters : list[str]
        The experimental variables that are intentionally changed.
    measurement_focus : list[str]
        The primary metrics or phenomena being recorded and analyzed.
    conditions : list[str], optional
        Detailed descriptions of the experimental conditions, by default empty.
    randomization_method : str, optional
        How trials or stimuli are randomized, by default "".
    analysis_method : list[str], optional
        The planned approach for analyzing the collected data, by default empty.
    specific_targets : list[str], optional
        Specific expected outcomes or target metrics, by default empty.
    quality_control : list[str], optional
        Steps taken to ensure data quality, by default empty.
    presentation_order_method : str, optional
        The strategy used to order the stimuli, by default "".
    presentation_order_table : list[dict], optional
        A structured table of the presentation order, by default empty.
    prng_seed : str, optional
        A seed for the pseudo-random number generator to ensure reproducibility, by default None.
    adb_stabilization_ms : int, optional
        The time in milliseconds to wait for the Android Debug Bridge (ADB) to stabilize, by default ADB_STABILIZATION_BUFFER_MS.
    """
    hypothesis_name: str
    display_name: str
    headset: str
    route_behavior: str
    rates: list[int]
    visual_states: list[str]
    description: str
    hypothesis: str
    research_question: str
    modulated_parameters: list[str]
    measurement_focus: list[str]
    conditions: list[str] = field(default_factory=list)
    randomization_method: str = ""
    analysis_method: list[str] = field(default_factory=list)
    specific_targets: list[str] = field(default_factory=list)
    quality_control: list[str] = field(default_factory=list)
    presentation_order_method: str = ""
    presentation_order_table: list[dict] = field(default_factory=list)
    prng_seed: Optional[str] = None
    adb_stabilization_ms: int = ADB_STABILIZATION_BUFFER_MS

    def to_dict(self) -> dict:
        """
        Converts the protocol definition into a dictionary for serialization.

        This is useful for exporting the protocol details to JSON manifests
        or other storage formats. It also calculates derived properties like
        estimated duration and boundary counts.

        Returns
        -------
        dict
            A dictionary representation of the protocol, including computed
            properties like planned block counts and estimated durations.
        """
        # Calculate derived properties needed for planning and execution
        sd_recommendation = recommended_sd_duration(self)
        planned_blocks = planned_protocol_block_count(self)
        refresh_transition_count = planned_refresh_transition_count(self)
        stabilization_boundary_count = planned_stabilization_boundary_count(self)
        refresh_reset_buffer_s = refresh_rate_reset_buffer_s()
        
        # Compute the total planned reset duration if boundary count is known
        planned_reset_duration_s = (
            round(stabilization_boundary_count * refresh_reset_buffer_s, 3)
            if stabilization_boundary_count is not None
            else None
        )
        
        # Construct and return the comprehensive dictionary representation
        return {
            "hypothesis_name": self.hypothesis_name,
            "display_name": self.display_name,
            "headset": self.headset,
            "route_behavior": self.route_behavior,
            "rates": list(self.rates),
            "visual_states": list(self.visual_states),
            "description": self.description,
            "hypothesis": self.hypothesis,
            "research_question": self.research_question,
            "modulated_parameters": list(self.modulated_parameters),
            "measurement_focus": list(self.measurement_focus),
            "conditions": list(self.conditions),
            "randomization_method": self.randomization_method,
            "analysis_method": list(self.analysis_method),
            "specific_targets": list(self.specific_targets),
            "quality_control": list(self.quality_control),
            "presentation_order_method": self.presentation_order_method,
            "presentation_order_table": _json_safe(list(self.presentation_order_table)),
            "prng_seed": self.prng_seed,
            "adb_stabilization_ms": self.adb_stabilization_ms,
            "estimated_duration_s": sd_recommendation["estimated_duration_s"],
            "planned_block_count": planned_blocks,
            "block_duration_s": DEFAULT_PROTOCOL_BLOCK_DURATION_S,
            "refresh_transition_count": refresh_transition_count,
            "refresh_rate_change_count": refresh_transition_count,
            "epoch_boundary_count": stabilization_boundary_count,
            "inter_epoch_stabilization_count": stabilization_boundary_count,
            "same_rate_boundary_count": (
                max(0, stabilization_boundary_count - refresh_transition_count)
                if stabilization_boundary_count is not None and refresh_transition_count is not None
                else None
            ),
            "refresh_reset_buffer_s": refresh_reset_buffer_s if stabilization_boundary_count is not None else None,
            "planned_reset_duration_s": planned_reset_duration_s,
            "planned_stimulus_duration_s": (
                round(planned_blocks * DEFAULT_PROTOCOL_BLOCK_DURATION_S, 3)
                if planned_blocks is not None
                else None
            ),
            "recommended_sd_duration": sd_recommendation["duration"],
            "recommended_sd_duration_label": sd_recommendation["label"],
            "recommended_sd_duration_reason": sd_recommendation["reason"],
        }


PROTOCOL_REGISTRY: dict[str, ExperimentProtocol] = {
    "aliasing_nyquist_proof": ExperimentProtocol(
        hypothesis_name="aliasing_nyquist_proof",
        display_name="Aliasing Nyquist Proof",
        headset="Quest 2",
        route_behavior="Quest 2 continuous white screen with refresh-rate sweep.",
        rates=[72, 80, 90, 120],
        visual_states=["WHITE"],
        description="Continuous white-screen refresh sweep to demonstrate display-frequency aliasing.",
        hypothesis=(
            "Stimulus-linked energy above the 125 Hz live-stream Nyquist limit will fold into "
            "the streamed spectrum while the 250 Hz SD-card path preserves the true higher-frequency component."
        ),
        research_question=(
            "Can simultaneous 125 Hz live and 250 Hz SD recordings prove display-frequency aliasing "
            "during Quest 2 refresh sweeps?"
        ),
        modulated_parameters=[
            "Quest 2 refresh rate: 72, 80, 90, and 120 Hz",
            "Visual state held constant at full white",
            "Frozen 96-epoch paired-reversal exhaustive sequence per formal Run and 10 s default epoch duration",
        ],
        measurement_focus=[
            "Live LSL 125 Hz spectrum versus SD-card 250 Hz spectrum",
            "Expected aliased peak location per refresh rate below 62.5 Hz",
            "Marker-aligned condition epochs and SD availability",
        ],
        conditions=[
            "The independent variable is Quest 2 screen refresh rate at 72, 80, 90, and 120 Hz; the visual stimulus remains full white.",
            "The complete H1 experiment executes 24 separate formal Runs. Every Run contains all 24 four-rate permutations exactly once, yielding 96 retained epochs and 24 epochs per refresh condition per Run; across the experiment there are 2,304 epochs and 576 per condition.",
            "At all 95 inter-epoch boundaries, including same-rate joins, the excluded boundary prepares destination refresh manipulation-adherence evidence while the retained state is WHITE, restores pure WHITE after any evidence overlay, and waits the investigator-approved global duration before retained acquisition. The same preparation before epoch 1 is separately excluded initial conditioning, not a 96th inter-epoch boundary.",
            "Impedance is checked before and after each run, not between epochs.",
        ],
        randomization_method=(
            "Within each run, the 24 refresh-rate permutations are partitioned into 12 reverse pairs. "
            "Rows 1, 3, 5, and so on are seeded max-distance representative permutations; each following even row is the exact reverse of the row before it. "
            "Even-numbered valid session runs reuse the preceding odd session seed and present the exact 96-epoch sequence in reverse order, providing session-level reversal against monotonic and exponential impedance drift."
        ),
        analysis_method=[
            "Marker-aligned epochs are grouped by refresh rate after trimming transition edges. The 125 Hz live stream and simultaneous 250 Hz SD recording are summarized spectrally for each condition.",
            "The aliasing claim is evaluated by comparing physical refresh peaks in the SD recording with the predicted folded peaks in the live stream, while preserving the backend seed, permutation index, serial position, and session-reversal pairing as audit variables.",
        ],
        specific_targets=[
            "Target SD peaks are 72, 80, 90, and 120 Hz. The corresponding 125 Hz live-stream aliases are 53, 45, 35, and 5 Hz with a 62.5 Hz Nyquist limit.",
            "Within each complete 96-epoch Run sequence, all 24 permutation rows occur exactly once as 12 immediate row/reverse-row pairs. Across paired acquisition Runs, the even Run reverses the odd Run's full sequence to neutralize time-variant impedance decay.",
        ],
        quality_control=[
            "Pre- and post-protocol impedance baselines are recorded for setup quality and drift context.",
            "H1 does not use impedance-based epoch exclusion because impedance is not sampled between epochs.",
        ],
        presentation_order_method=ALIASING_SEQUENCE_METHOD,
        presentation_order_table=aliasing_base_permutation_table(),
    ),
}


def estimate_protocol_duration_s(protocol: ExperimentProtocol, config: Optional[dict] = None) -> Optional[float]:
    """
    Estimates the total duration of the protocol in seconds.

    This function calculates the expected runtime by summing the duration
    of all planned stimulus blocks and any stabilization buffers required
    between them.

    Parameters
    ----------
    protocol : ExperimentProtocol
        The protocol definition containing hypothesis details.
    config : dict, optional
        A configuration dictionary overriding default duration parameters.

    Returns
    -------
    float or None
        The estimated duration in seconds, or None if the duration cannot
        be determined for the given hypothesis.
    """
    config = dict(config or {})
    drill_timing = bool(config.get("drill_timing", False))
    default_block_duration_s = (
        DRILL_PROTOCOL_BLOCK_DURATION_S if drill_timing else DEFAULT_PROTOCOL_BLOCK_DURATION_S
    )
    # Determine the duration of a single block, checking config overrides first
    block_duration_s = float(
        config.get("block_duration_s")
        or config.get("duration_s")
        or default_block_duration_s
    )
    
    # Specific calculation for the ALIASING_HYPOTHESIS which includes resets
    if protocol.hypothesis_name == ALIASING_HYPOTHESIS:
        reset_buffer_s = refresh_rate_reset_buffer_s(config)
        planned_blocks = planned_protocol_block_count(protocol, config) or 0
        boundary_count = planned_stabilization_boundary_count(protocol, config) or 0
        # Total time is the sum of active block times and reset buffer times
        return (planned_blocks * block_duration_s) + (boundary_count * reset_buffer_s)

    return None


def refresh_rate_reset_buffer_s(config: Optional[dict] = None) -> float:
    """
    Retrieves the refresh rate reset buffer duration in seconds.

    This buffer provides time for the VR headset's display to stabilize
    after a refresh rate change before presenting the next stimulus.

    Parameters
    ----------
    config : dict, optional
        A configuration dictionary containing potential overrides.

    Returns
    -------
    float
        The reset buffer duration in seconds.
    """
    config = dict(config or {})
    if config.get("refresh_stabilization_s") is not None:
        return float(config["refresh_stabilization_s"])
    # Convert from milliseconds in the config to seconds for timing logic
    if config.get("refresh_rate_reset_buffer_ms") is not None:
        return float(config["refresh_rate_reset_buffer_ms"]) / 1000.0
    raw_clock_scale = config.get("clock_scale")
    if raw_clock_scale is not None:
        return scaled_duration_s(ALIASING_REFRESH_STABILIZATION_S, resolve_virtual_clock(raw_clock_scale))
    if bool(config.get("drill_timing", False)):
        return float(EXPERIMENT1_RUN_TIMING.drill_transition_duration_s)
    return float(ALIASING_REFRESH_STABILIZATION_S)


def planned_refresh_transition_count(protocol: ExperimentProtocol, config: Optional[dict] = None) -> Optional[int]:
    """
    Calculates the number of planned refresh rate transitions.

    A transition occurs whenever the required refresh rate changes
    between consecutive blocks in the sequence.

    Parameters
    ----------
    protocol : ExperimentProtocol
        The protocol definition to analyze.
    config : dict, optional
        Run-specific configuration overriding the default sequence.

    Returns
    -------
    int or None
        The number of transitions, or None if not applicable to the protocol.
    """
    if protocol.hypothesis_name != ALIASING_HYPOTHESIS:
        return None
        
    sequence = _h1_refresh_rate_sequence(protocol, config)
    if not sequence:
        # Fallback to the statically planned count if no sequence is found
        return ALIASING_PLANNED_REFRESH_TRANSITIONS
    # Calculate transitions dynamically based on the actual sequence
    return count_refresh_transitions(sequence)


def planned_stabilization_boundary_count(protocol: ExperimentProtocol, config: Optional[dict] = None) -> Optional[int]:
    """
    Calculates the total number of stabilization boundaries.

    Boundaries are the points between blocks where a stabilization
    buffer is applied, regardless of whether the refresh rate changed.

    Parameters
    ----------
    protocol : ExperimentProtocol
        The protocol definition.
    config : dict, optional
        Run-specific configuration.

    Returns
    -------
    int or None
        The number of boundaries, or None if not applicable.
    """
    if protocol.hypothesis_name != ALIASING_HYPOTHESIS:
        return None
        
    sequence = _h1_refresh_rate_sequence(protocol, config)
    if not sequence:
        # Fallback to statically defined boundaries
        return ALIASING_PLANNED_EPOCH_BOUNDARIES
    # Count the boundaries within the sequence using the helper
    return count_epoch_boundaries(sequence)


def _h1_refresh_rate_sequence(protocol: ExperimentProtocol, config: Optional[dict] = None) -> list[int]:
    """
    Retrieves the planned sequence of refresh rates for the ALIASING protocol.

    This function inspects the config to either generate the planned sequence
    via the aliasing tracker or extract an explicit order provided.

    Parameters
    ----------
    protocol : ExperimentProtocol
        The protocol definition.
    config : dict, optional
        Run-specific configuration.

    Returns
    -------
    list[int]
        The list of refresh rates defining the sequence.
    """
    config = dict(config or {})
    # First try to get the full generated plan based on tracking
    aliasing_plan = plan_from_config(config)
    if aliasing_plan is not None:
        return list(aliasing_plan.sequence)
        
    # If no plan exists, check if the rates were explicitly specified
    explicit_order = config.get("presentation_order_rates")
    if explicit_order:
        return [int(rate) for rate in explicit_order]
    return []


def planned_protocol_block_count(protocol: ExperimentProtocol, config: Optional[dict] = None) -> Optional[int]:
    """
    Determines the total number of blocks (epochs) planned for the protocol.

    Parameters
    ----------
    protocol : ExperimentProtocol
        The protocol definition.
    config : dict, optional
        Run-specific configuration.

    Returns
    -------
    int or None
        The total number of blocks, or None if not deterministic or applicable.
    """
    if protocol.hypothesis_name == ALIASING_HYPOTHESIS:
        sequence = _h1_refresh_rate_sequence(protocol, config)
        # The number of blocks corresponds to the length of the refresh rate sequence
        return len(sequence) if sequence else ALIASING_EPOCH_COUNT

    return None


def recommended_sd_duration(protocol: ExperimentProtocol, config: Optional[dict] = None) -> dict:
    """
    Recommends the appropriate SD card recording duration limit.

    Since SD recording has preset duration limits, this function selects
    the smallest preset that safely encompasses the estimated protocol duration.

    Parameters
    ----------
    protocol : ExperimentProtocol
        The protocol definition.
    config : dict, optional
        Run-specific configuration.

    Returns
    -------
    dict
        A dictionary containing the recommended duration key, a human-readable
        label, the estimated duration, and the reason for the recommendation.
    """
    estimated_duration_s = estimate_protocol_duration_s(protocol, config)
    
    # If duration can't be estimated (e.g. operator-driven protocols), default to 1 hour
    if estimated_duration_s is None:
        return {
            "duration": DEFAULT_SD_DURATION,
            "label": "1 Hour",
            "estimated_duration_s": None,
            "reason": "Experiment duration includes operator-gated steps, so SD recording defaults to 1 hour.",
        }

    # Iterate through standard SD duration presets to find the best fit
    for duration, seconds in SD_DURATION_SECONDS.items():
        if estimated_duration_s <= seconds:
            return {
                "duration": duration,
                "label": _sd_duration_label(duration),
                "estimated_duration_s": round(float(estimated_duration_s), 3),
                "reason": (
                    f"Estimated protocol time is {round(float(estimated_duration_s), 3)} s; "
                    f"{_sd_duration_label(duration)} is the shortest SD setting that covers it."
                ),
            }

    # If the protocol exceeds all shorter presets, use the maximum available
    return {
        "duration": "24hr",
        "label": "24 Hours",
        "estimated_duration_s": round(float(estimated_duration_s), 3),
        "reason": "Estimated protocol time exceeds shorter SD presets; using the longest supported SD setting.",
    }


def _sd_duration_label(duration: str) -> str:
    """
    Converts an SD duration key into a human-readable label.

    Parameters
    ----------
    duration : str
        The short key for the duration (e.g., '15min', '2hr').

    Returns
    -------
    str
        The formatted human-readable label.
    """
    return {
        "5min": "5 Minutes",
        "15min": "15 Minutes",
        "30min": "30 Minutes",
        "1hr": "1 Hour",
        "2hr": "2 Hours",
        "4hr": "4 Hours",
        "12hr": "12 Hours",
        "24hr": "24 Hours",
    }.get(duration, duration)

