"""Operator-facing protocol guidance and readiness gates."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from eeg.phantom_impedance_policy import (
    PhantomImpedancePolicyError,
    normalize_impedance_input_type,
    phase_absolute_max_kohm,
    within_scan_max_to_median_ratio,
)


IMPEDANCE_FAIL_STATUSES = {"BAD", "FAIR", "NO CONTACT", "RAILED"}
IMPEDANCE_GOOD_STATUSES = {"GOOD", "OK"}

# Recorded decisi: the legacy wet-scalp operator warning
# that used to live here as a pre/post pair of constants, and the
# `impedance_warning_cutoff_kohm(phase)` helper that served it, are removed.
# They were the last operative copy of a superseded limit: the synthetic
# acquisition branch resolved its cutoff from them and wrote that number into
# the run manifest, while every other stage had already moved to the versioned
# policy record. There is now exactly one authority for a contact-impedance
# ceiling -- `eeg/phantom_impedance_policy.py` -- and callers name the limit they
# apply rather than inheriting a default.
#
# The superseded values themselves are not lost. They are preserved, annotated
# as historical, in
# `experiment_manifests/experiment1_phantom_contact_impedance_amendment.v1.json`,
# which is the provenance for where the current ceiling came.

CHANNEL_MONTAGE = {
    1: {"channel": "CH01", "electrode": "Fp1", "location": "Left pre-frontal", "wire": "Gray", "board": "Cyton"},
    2: {"channel": "CH02", "electrode": "Fp2", "location": "Right pre-frontal", "wire": "Purple", "board": "Cyton"},
    3: {"channel": "CH03", "electrode": "F7", "location": "Left inferior frontal", "wire": "Blue", "board": "Cyton"},
    4: {"channel": "CH04", "electrode": "F3", "location": "Left mid-frontal", "wire": "Green", "board": "Cyton"},
    5: {"channel": "CH05", "electrode": "Fz", "location": "Midline frontal", "wire": "Yellow", "board": "Cyton"},
    6: {"channel": "CH06", "electrode": "F4", "location": "Right mid-frontal", "wire": "Orange", "board": "Cyton"},
    7: {"channel": "CH07", "electrode": "F8", "location": "Right inferior frontal", "wire": "Red", "board": "Cyton"},
    8: {"channel": "CH08", "electrode": "T3", "location": "Left temporal", "wire": "Brown", "board": "Cyton"},
    9: {"channel": "CH09", "electrode": "C3", "location": "Left central", "wire": "Gray", "board": "Daisy"},
    10: {"channel": "CH10", "electrode": "Cz", "location": "Midline central", "wire": "Purple", "board": "Daisy"},
    11: {"channel": "CH11", "electrode": "C4", "location": "Right central", "wire": "Blue", "board": "Daisy"},
    12: {"channel": "CH12", "electrode": "T4", "location": "Right temporal", "wire": "Green", "board": "Daisy"},
    13: {"channel": "CH13", "electrode": "P3", "location": "Left parietal", "wire": "Yellow", "board": "Daisy"},
    14: {"channel": "CH14", "electrode": "P4", "location": "Right parietal", "wire": "Orange", "board": "Daisy"},
    15: {"channel": "CH15", "electrode": "O1", "location": "Left occipital", "wire": "Red", "board": "Daisy"},
    16: {"channel": "CH16", "electrode": "O2", "location": "Right occipital", "wire": "Brown", "board": "Daisy"},
}


def wiring_montage() -> list[dict]:
    """
    Returns the channel montage configured for the hardware setup as a sorted list.

    Returns
    -------
    list[dict]
        A list of dictionaries containing channel wiring and anatomical location details,
        sorted by the channel number.
    """
    return [dict(CHANNEL_MONTAGE[index]) for index in sorted(CHANNEL_MONTAGE)]


def montage_for_channel(channel_label: str) -> dict:
    """
    Retrieves the montage properties for a specific channel label.

    Parameters
    ----------
    channel_label : str
        The name/label of the channel (e.g., 'CH01').

    Returns
    -------
    dict
        The specific montage dictionary for the provided channel, or a fallback 
        dictionary if the channel is not recognized.
    """
    # Extract only the numeric digits from the channel label (e.g. 'CH01' -> '1')
    digits = "".join(ch for ch in str(channel_label or "") if ch.isdigit())
    index = int(digits or 0)

    # Return a safe fallback if the index is out of bounds or missing
    return dict(CHANNEL_MONTAGE.get(index, {"channel": channel_label, "electrode": channel_label, "wire": "--", "board": "--"}))


def failed_electrodes_from_impedance(
    summary: dict,
    *,
    cutoff_kohm: float,
) -> list[dict]:
    """
    Identifies electrodes that failed the impedance check.

    Parameters
    ----------
    summary: dict
        A dictionary containing impedance test results for each channel.
    cutoff_kohm: float
        The threshold above which impedance is considered failing. Required, and
        deliberately without a default: a caller must name the limit it is
        applying and read it from the policy authority, so that no verdict can be
        produced against a limit nobody chose.

    Returns
    -------
    list[dict]
        A list of dictionaries describing which electrodes failed and suggested
        operator actions for remediation.
    """
    failed = []
    channels = (summary or {}).get("channels") or {}
    
    # Iterate over all tested channels
    for channel_label, result in channels.items():
        status = str(result.get("status") or "").strip().upper()
        try:
            z_kohm = float(result.get("z_kohm"))
        except (TypeError, ValueError):
            z_kohm = None
        
        # If the channel is explicitly good AND below the cutoff, it passes
        if status in IMPEDANCE_GOOD_STATUSES and z_kohm is not None and z_kohm <= cutoff_kohm and not bool(result.get("railed")):
            continue
            
        # Otherwise, if it has a bad status OR exceeds the threshold, flag it
        montage = montage_for_channel(channel_label)
        failed.append(
            {
                **montage,
                "z_kohm": round(z_kohm, 2) if z_kohm is not None else None,
                "status": status or "UNKNOWN",
                "operator_action": (
                    f"Check the {montage.get('wire', '--')} wire on {montage.get('electrode', channel_label)} "
                    "and add gel or reseat the electrode before continuing."
                ),
            }
        )
    present_channels = {
        int(digits)
        for label in channels
        if (digits := "".join(character for character in str(label) if character.isdigit()))
    }
    for channel_number in sorted(set(CHANNEL_MONTAGE) - present_channels):
        montage = montage_for_channel(channel_number)
        failed.append(
            {
                **montage,
                "z_kohm": None,
                "status": "MISSING",
                "operator_action": f"Measure {montage.get('electrode', montage.get('channel'))} before continuing.",
            }
        )
    return failed


def quest_adb_instructions() -> list[str]:
    """
    Provides standard instructions for setting up the Meta Quest 2 headset via ADB.

    Returns
    -------
    list[str]
        A list of instructional strings for the operator.
    """
    return [
        "Connect the Meta/Oculus Quest 2 over USB.",
        "Turn the headset on.",
        "Approve the USB debugging prompt inside the headset so ADB control is authorized.",
        "Launch or keep the WebXR stimulus page available; it will stay black until the backend starts conditions.",
    ]


def protocol_start_instructions(hypothesis_name: str) -> list[str]:
    """
    Generates pre-flight protocol instructions tailored to the hypothesis.

    Parameters
    ----------
    hypothesis_name : str
        The name of the current experiment or hypothesis.

    Returns
    -------
    list[str]
        A list of instructional strings.
    """
    instructions = [
        "Verify the OpenBCI Cyton+Daisy stream is stable before timed epochs.",
        "Confirm every listed wire color is connected to the matching 10-20 electrode.",
    ]
    
    # Append hypothesis-specific headset setup instructions if needed
    if hypothesis_name == "aliasing_nyquist_proof":
        instructions.extend(quest_adb_instructions())
        
    return instructions


@dataclass
class OperatorGateResult:
    """
    Data class representing the result of attempting to clear a protocol gate.

    Parameters
    ----------
    plan : object
        The execution plan being verified.
    """
    plan: object


class ProtocolOperatorGateManager:
    """Tracks the preflight and postflight gates before and after protocol execution."""

    def __init__(self) -> None:
        self._gate: Optional[dict] = None
        self._pending_plan = None

    def start_preflight(self, *, run_id: str, hypothesis_name: str, plan, protocol: dict) -> dict:
        """
        Initializes a new pre-flight gate.

        Parameters
        ----------
        run_id : str
            The identifier for the experiment run.
        hypothesis_name : str
            The hypothesis being tested.
        plan : object
            The execution plan object.
        protocol : dict
            The protocol metadata.

        Returns
        -------
        dict
            The newly created gate status dictionary.
        """
        self._pending_plan = plan
        
        # Initialize the gate with a pending state requiring impedance checks
        self._gate = {
            "active": True,
            "run_id": run_id,
            "hypothesis_name": hypothesis_name,
            "phase": "preflight_impedance_required",
            "title": "Pre-flight readiness check",
            "protocol": protocol,
            "instructions": protocol_start_instructions(hypothesis_name),
            "wiring_montage": wiring_montage(),
            "impedance_summary": None,
            "failed_electrodes": [],
            "can_continue": False,
            "input_type": normalize_impedance_input_type(
                ((getattr(plan, "design", None) or {}).get("input_type"))
            ),
        }
        return self.status()

    def record_impedance_result(self, summary: dict, *, phase: str = "pre") -> dict:
        """
        Records impedance check results into the current active gate and updates its state.

        Parameters
        ----------
        summary : dict
            The dictionary of the summarized impedance results.
        phase : str, optional
            The phase of the experiment ('pre' or 'post'), by default "pre".

        Returns
        -------
        dict
            The updated gate status.
        """
        if not self._gate:
            return {"active": False}
            
        normalized_phase = str(phase or "").strip().lower()
        
        input_type = str(self._gate.get("input_type") or "human_or_other")
        if input_type == "watermelon_phantom":
            channels = (summary or {}).get("channels") or {}
            failed = []
            valid_values = []
            # Recorded decisi: the operator gate reads the same policy
            # record the acquisition and analysis stages read. It keeps no copy
            # of a limit, and if the authority cannot be read it says so rather
            # than comparing the operator's readings against a guessed number.
            try:
                absolute_max_kohm = phase_absolute_max_kohm(normalized_phase)
                median_ratio_limit = within_scan_max_to_median_ratio()
            except PhantomImpedancePolicyError as exc:
                absolute_max_kohm = None
                median_ratio_limit = None
                failed.append({
                    "channel": "all",
                    "z_kohm": None,
                    "reason": f"phantom contact policy authority is unavailable: {exc}",
                })
            v2_summary = (
                (summary or {}).get("schema_version") == "experiment1_impedance_scan_summary.v2"
                and (summary or {}).get("all_channels_evaluable") is True
                and (summary or {}).get("method_status") in {"candidate", "approved"}
                and len(channels) == 16
            )
            if not v2_summary:
                failed.append({
                    "channel": "all",
                    "z_kohm": None,
                    "reason": (
                        "all 16 sealed v2 measurements must be evaluable; preserve evidence "
                        "and recover the known channel configuration before retrying"
                    ),
                })
            for channel, result in channels.items():
                result = result if isinstance(result, dict) else {}
                layer_b = result.get("layer_b") if isinstance(result.get("layer_b"), dict) else {}
                v2_record = result.get("measurement_record")
                try:
                    value = float(result.get("z_kohm"))
                except (TypeError, ValueError):
                    value = None
                evaluable = (
                    result.get("evaluable") is True
                    and layer_b.get("evaluable") is True
                    and isinstance(v2_record, dict)
                    and v2_record.get("schema_version") == "experiment1_impedance_measurement.v2"
                )
                if evaluable and value is not None and value > 0:
                    valid_values.append(value)
                if (
                    not evaluable or value is None or value <= 0
                    or (absolute_max_kohm is not None and value > absolute_max_kohm)
                    or bool(result.get("railed")) or bool(result.get("saturated"))
                ):
                    failed.append({
                        "channel": channel,
                        "z_kohm": value,
                        "reason": (
                            "measurement is non-evaluable"
                            if not evaluable else "phantom contact requirement failed"
                        ),
                    })
            if len(valid_values) == 16:
                ordered = sorted(valid_values)
                median = (ordered[7] + ordered[8]) / 2.0
                if median_ratio_limit is not None and max(valid_values) / median > median_ratio_limit:
                    failed.append({
                        "channel": "all",
                        "reason": f"maximum exceeds {median_ratio_limit:g}x median",
                    })
            elif not failed:
                failed.append({"channel": "all", "reason": "exactly 16 channels are required"})
            pass_message = (
                f"Phantom contact check passed the {absolute_max_kohm:g} kOhm and "
                f"{median_ratio_limit:g}x-median limits."
                if absolute_max_kohm is not None and median_ratio_limit is not None
                else "Phantom contact check could not be evaluated against a policy limit."
            )
            fail_message = "Phantom contact check failed. Preserve evidence and correct the contact before retrying."
        elif input_type == "dummy_load":
            failed = []
            pass_message = "Dummy-load impedance is not evaluated against the phantom criterion."
            fail_message = pass_message
        else:
            # the synthetic fixture branch reads the same single source the
            # phantom branch above and the analysis-stage QC already read. It used
            # to carry the superseded wet-scalp warning, which made one run
            # manifest report two different ceilings.
            failed = failed_electrodes_from_impedance(
                summary,
                cutoff_kohm=phase_absolute_max_kohm(normalized_phase),
            )
            pass_message = "Synthetic impedance fixture passed the contact-impedance policy limit."
            fail_message = "Impedance fixture check failed."

        # Check against postflight specific rules if it's the post phase
        if normalized_phase == "post" and self._gate.get("phase") == "postflight_impedance_required":
            self._gate.update(
                {
                    "phase": "postflight_complete",
                    "impedance_summary": summary,
                    "failed_electrodes": failed,
                    "can_continue": False,
                    "message": (
                        fail_message if failed else pass_message
                    ),
                }
            )
            return self.status()

        # Otherwise evaluate under preflight standards
        # It's okay if nothing failed and the summary actually has content
        ok = not failed and bool(summary)
        
        self._gate.update(
            {
                "phase": "preflight_ready" if ok else "preflight_impedance_failed",
                "impedance_summary": summary,
                "failed_electrodes": failed,
                "can_continue": ok,
                "message": (
                    pass_message if ok else fail_message
                ),
            }
        )
        return self.status()

    def continue_preflight(self) -> OperatorGateResult:
        """
        Attempts to advance the state machine past the pre-flight gate.

        Returns
        -------
        OperatorGateResult
            An object holding the verified plan.

        Raises
        ------
        RuntimeError
            If there is no gate waiting, impedance has not been run, or the
            impedance check failed.
        """
        if not self._gate or self._pending_plan is None:
            raise RuntimeError("No pre-flight operator gate is waiting")
        if not self._gate.get("can_continue"):
            raise RuntimeError("Pre-flight impedance must pass the declared input-specific policy")
            
        plan = self._pending_plan
        result = OperatorGateResult(plan=plan)
        # Once successfully continued, the gate's job is done and we clear it
        self.clear()
        return result

    def clear(self) -> None:
        """
        Clears the active gate state entirely.
        """
        self._gate = None
        self._pending_plan = None

    def status(self) -> dict:
        """
        Returns the current state dictionary of the manager.

        Returns
        -------
        dict
            The gate properties or a dictionary indicating {"active": False}.
        """
        if not self._gate:
            return {"active": False}
        return dict(self._gate)
