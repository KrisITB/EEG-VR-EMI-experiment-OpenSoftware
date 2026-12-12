"""Stable testing-profile, clock, and warning contracts."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum


SYNTHETIC_WARNING_COMPACT = "Synthetic data — software validation only"
SYNTHETIC_WARNING_FULL = (
    "Synthetic data — software validation only\n\n"
    "This output tests mathematical and software recovery.\n"
    "It is not empirical experiment evidence."
)


class ClockMode(str, Enum):
    REAL_TIME = "1x"
    ACCELERATED_10X = "10x"
    VIRTUAL = "virtual"

    @property
    def wall_time_scale(self) -> float:
        return {
            ClockMode.REAL_TIME: 1.0,
            ClockMode.ACCELERATED_10X: 0.1,
            # Keep the virtual clock bounded so progress, cancellation and
            # operator feedback remain observable instead of completing in a
            # single event-loop turn.
            ClockMode.VIRTUAL: 0.01,
        }[self]


NO_HARDWARE = {
    "real_eeg_required": False,
    "daisy_required": False,
    "sd_required": False,
    "real_quest_required": False,
    "adb_required": False,
    "webxr_required": False,
    "dummy_load_required": False,
    "phantom_required": False,
    "real_time_only": False,
}


def _hardware_requirements(**overrides) -> dict:
    return {**NO_HARDWARE, **overrides}


WORKFLOW_PROFILES = {
    "synthetic_single_run.v1": {
        "title": "Synthetic Pipeline Test — Complete One-Run Workflow",
        "operator_title": "Check one simulated Run",
        "operator_summary": (
            "Runs one complete 96-epoch synthetic session through recording, file "
            "matching, extraction, analysis and reporting."
        ),
        "what_it_checks": [
            "complete recording-to-report software path",
            "exact Wireless and SD sample contracts",
            "verified extraction, analysis and reporting reuse",
        ],
        "what_it_does_not_check": ["real equipment", "empirical EEG effects"],
        "purpose": "PIPELINE_TEST",
        "evidence_class": "PIPELINE_TEST_SYNTHETIC",
        "eeg_device_mode": "emulator",
        "vr_device_mode": "emulator",
        "hardware_requirements": _hardware_requirements(),
        "input_type": "Synthetic",
        "clock_requirement": "1x, 10x, or 100x max virtual",
        "estimated_scope": "1 simulated Run; 96 epochs",
        "production_eligible": False,
        "scientific_output_allowed": True,
        "formal_slot_effect": "none",
        "prerequisites": [],
        "recommended_previous_workflow": None,
        "next_workflow": "synthetic_failure_scenarios.v1",
        "advanced_only": False,
        "executable": True,
        "run_count": 1,
    },
    "synthetic_full_campaign.v1": {
        "title": "Synthetic Full Experiment — 24 Runs",
        "operator_title": "Check the complete 24-Run experiment",
        "operator_summary": (
            "Runs the complete simulated study, including all 24 frozen Runs, "
            "analysis, reporting and restart/reuse checks."
        ),
        "what_it_checks": [
            "all frozen Runs and reversal pairs",
            "complete experiment extraction and analysis",
            "sealed publication and reuse behavior",
        ],
        "what_it_does_not_check": ["real equipment", "empirical EEG effects"],
        "purpose": "PIPELINE_TEST",
        "evidence_class": "PIPELINE_TEST_SYNTHETIC",
        "eeg_device_mode": "emulator",
        "vr_device_mode": "emulator",
        "hardware_requirements": _hardware_requirements(),
        "input_type": "Synthetic",
        "clock_requirement": "1x, 10x, or 100x max virtual",
        "estimated_scope": "24 simulated Runs; slow milestone test",
        "production_eligible": False,
        "scientific_output_allowed": True,
        "formal_slot_effect": "none",
        "prerequisites": ["ordinary focused tests should pass first"],
        "recommended_previous_workflow": "synthetic_single_run.v1",
        "next_workflow": None,
        "advanced_only": False,
        "executable": True,
        "run_count": 24,
    },
    "synthetic_failure_scenarios.v1": {
        "title": "Synthetic Failure Scenarios",
        "operator_title": "Check that bad data are rejected safely",
        "operator_summary": (
            "Runs prepared faults to confirm that missing samples, damaged markers, "
            "corrupt results and other failures are detected safely."
        ),
        "what_it_checks": [
            "fail-closed detection and evidence preservation",
            "same-slot retry and no formal-state advancement",
            "safe recovery of corrupt protected results",
        ],
        "what_it_does_not_check": ["real equipment", "scientific outcomes"],
        "purpose": "PIPELINE_TEST",
        "evidence_class": "PIPELINE_TEST_SYNTHETIC",
        "eeg_device_mode": "emulator",
        "vr_device_mode": "emulator",
        "hardware_requirements": _hardware_requirements(),
        "input_type": "Synthetic faults",
        "clock_requirement": "100x max deterministic virtual execution",
        "estimated_scope": "prepared safety scenarios",
        "production_eligible": False,
        "scientific_output_allowed": False,
        "formal_slot_effect": "none",
        "prerequisites": [],
        "recommended_previous_workflow": "synthetic_single_run.v1",
        "next_workflow": None,
        "advanced_only": False,
        "executable": True,
        "run_count": 0,
    },
    "cyton_impedance_passive_fixture_validation.v1": {
        "title": "Technical Validation - Cyton Impedance Passive Fixture",
        "operator_title": "Validate Cyton impedance estimator with passive resistors",
        "operator_summary": (
            "A supervised, battery-isolated engineering comparison at provisional passive-resistor "
            "test points. The scaffold is intentionally blocked until the investigator supplies the design."
        ),
        "what_it_checks": [
            "candidate estimator response at provisional 100 kOhm, 220 kOhm, 470 kOhm, 1 MOhm, and open-circuit points",
            "CH1, CH4, CH8, CH9, CH12, and CH16 transaction parity",
            "repeatability, evaluability, restoration, and uncertainty evidence",
        ],
        "what_it_does_not_check": [
            "watermelon contact policy", "scientific EEG effects", "automatic method approval",
        ],
        "purpose": "TECHNICAL_VALIDATION",
        "evidence_class": "TECHNICAL_VALIDATION_QC",
        "eeg_device_mode": "real",
        "vr_device_mode": "not_required",
        "hardware_requirements": _hardware_requirements(
            real_eeg_required=True, daisy_required=True, real_time_only=True,
        ),
        "input_type": "Passive resistor fixture",
        "clock_requirement": "1x real time only; battery-only isolated setup",
        "estimated_scope": "provisional engineering points on six representative channels",
        "production_eligible": False,
        "scientific_output_allowed": False,
        "formal_slot_effect": "none",
        "prerequisites": [
            "recorded Cyton firmware identity backed by GUI or board-console evidence",
            "exact resistor values and tolerances",
            "independent meter measurements",
            "investigator-approved N-input/reference/BIAS topology",
            "repeat count and order design",
            "uncertainty-based acceptance criteria",
        ],
        "blocking_reasons": [
            "Investigator fixture design is incomplete",
            "No uncertainty-based acceptance criteria are approved",
            "Cyton firmware identity must be recorded before execution",
        ],
        "recommended_previous_workflow": "synthetic_failure_scenarios.v1",
        "next_workflow": "cyton_impedance_pinned_gui_comparison.v1",
        "advanced_only": False,
        "executable": False,
        "run_count": 0,
    },
    "cyton_impedance_pinned_gui_comparison.v1": {
        "title": "Technical Validation - Pinned OpenBCI GUI Comparison",
        "operator_title": "Compare repaired estimator with pinned OpenBCI GUI",
        "operator_summary": (
            "A blocked comparison scaffold for the same board, channel, resistor and topology using "
            "OpenBCI GUI v6.0.0-beta.1 with explicitly matched filter settings."
        ),
        "what_it_checks": [
            "command and configuration parity", "numerical comparison and repeatability",
            "separate restoration evidence with alternating tool order",
        ],
        "what_it_does_not_check": [
            "a correction curve", "watermelon confirmation", "automatic method approval",
        ],
        "purpose": "TECHNICAL_VALIDATION",
        "evidence_class": "TECHNICAL_VALIDATION_QC",
        "eeg_device_mode": "real",
        "vr_device_mode": "not_required",
        "hardware_requirements": _hardware_requirements(
            real_eeg_required=True, daisy_required=True, real_time_only=True,
        ),
        "input_type": "Approved passive resistor fixture",
        "clock_requirement": "1x real time only; battery-only isolated setup",
        "estimated_scope": "repeated alternating-tool comparison after fixture validation",
        "production_eligible": False,
        "scientific_output_allowed": False,
        "formal_slot_effect": "none",
        "prerequisites": [
            "passive-fixture workflow completed and reviewed",
            "OpenBCI GUI v6.0.0-beta.1",
            "explicit GUI filter settings matching the fixed method",
            "same board, channel, resistor and topology",
            "alternating tool order and repeated measurements",
        ],
        "blocking_reasons": [
            "Passive-fixture workflow is not complete",
            "Pinned-GUI comparison design has not been approved for execution",
        ],
        "recommended_previous_workflow": "cyton_impedance_passive_fixture_validation.v1",
        "next_workflow": "cyton_aux_clock_marker_probe.v1",
        "advanced_only": False,
        "executable": False,
        "run_count": 0,
    },
    "cyton_aux_clock_marker_probe.v1": {
        "title": "Technical Validation — Cyton AUX Clock/Marker Probe",
        "operator_title": "Board Clock & Marker Check",
        "operator_summary": (
            "Checks whether the Cyton board clock and Run/event markers are "
            "preserved in Wireless and SD recordings."
        ),
        "what_it_checks": [
            "stock-firmware board timestamp behavior",
            "event-marker transport",
            "Wireless and optional SD packet evidence",
        ],
        "what_it_does_not_check": [
            "Quest behavior", "scientific EEG effects", "automatic synchronization promotion",
        ],
        "purpose": "TECHNICAL_VALIDATION",
        "evidence_class": "TECHNICAL_VALIDATION_QC",
        "eeg_device_mode": "real",
        "vr_device_mode": "not_required",
        "hardware_requirements": _hardware_requirements(
            real_eeg_required=True, real_time_only=True,
        ),
        "input_type": "Dummy load recommended",
        "clock_requirement": "1x real time only",
        "estimated_scope": "one bounded stock-firmware probe matrix",
        "production_eligible": False,
        "scientific_output_allowed": False,
        "formal_slot_effect": "none",
        "prerequisites": ["real Cyton selected", "BrainFlow stream stopped"],
        "recommended_previous_workflow": "synthetic_single_run.v1",
        "next_workflow": "technical_validation_cyton_daisy_timing.v1",
        "advanced_only": False,
        "executable": True,
        "run_count": 0,
    },
    "technical_validation_cyton_daisy_timing.v1": {
        "title": "Technical Validation - Cyton-Daisy Wireless Timing",
        "operator_title": "Measure Cyton-Daisy Wireless timing",
        "operator_summary": (
            "Compares each Wireless channel group with values reconstructed from the same "
            "group's simultaneous physical SD samples."
        ),
        "what_it_checks": [
            "source-pinned OpenBCI averaging and BrainFlow 5.22.2 packet pairing",
            "Cyton CH1-8 and Daisy CH9-16 value-level SD250-to-Wireless125 agreement",
            "documented, previous-row, and following-row fixed timing models",
        ],
        "what_it_does_not_check": [
            "scientific condition effects", "TESTSIG cross-chip phase", "automatic timing correction",
        ],
        "purpose": "TECHNICAL_VALIDATION",
        "evidence_class": "TECHNICAL_VALIDATION_QC",
        "eeg_device_mode": "real",
        "vr_device_mode": "not_required",
        "hardware_requirements": _hardware_requirements(
            real_eeg_required=True, daisy_required=True, sd_required=True,
            dummy_load_required=False, real_time_only=True,
        ),
        "input_type": "Electrodes on the phantom, live traces vary (not flat, not railed); no extra device is needed",
        "clock_requirement": "1x real time only",
        "estimated_scope": "25 s simultaneous Wireless125 and physical SD250",
        "production_eligible": False,
        "scientific_output_allowed": False,
        "formal_slot_effect": "none",
        "prerequisites": [
            "real Cyton+Daisy selected", "physical SD card ready",
            "electrodes on the phantom with live traces that vary (not flat, not railed)",
        ],
        "recommended_previous_workflow": "cyton_aux_clock_marker_probe.v1",
        "next_workflow": None,
        "advanced_only": False,
        "executable": True,
        "run_count": 0,
    },
}


@dataclass(frozen=True)
class TestingWorkflowConfig:
    profile_id: str = "synthetic_single_run.v1"
    clock_mode: ClockMode = ClockMode.ACCELERATED_10X
    run_slot: int = 1
    seed: int = 20260716
    workspace_id: str | None = None
    validation_scope: str | None = None
    # Synthetic display channel pattern (pm242 ruling 4, Tier 4 small check).
    # Set only by ``python -m eeg.testing single --vr-spatial-profile``; no
    # operator route sets it, and anything but "default" is refused outside the
    # single synthetic Run.
    vr_spatial_profile: str = "default"

    def validate(self) -> None:
        profile = WORKFLOW_PROFILES.get(self.profile_id)
        if profile is None:
            raise ValueError(f"Unknown testing workflow profile: {self.profile_id}")
        if not 1 <= int(self.run_slot) <= 24:
            raise ValueError("run_slot must be from 1 through 24")
        if profile["eeg_device_mode"] == "real" and self.clock_mode is not ClockMode.REAL_TIME:
            raise ValueError("Real-device technical validation requires the 1x real-time clock")
        if profile["purpose"] == "PIPELINE_TEST" and profile["production_eligible"]:
            raise ValueError("Synthetic PIPELINE_TEST profiles can never be production eligible")
        if self.validation_scope not in {None, "software release-candidate validation only"}:
            raise ValueError("Unknown synthetic validation scope")
        from emulators.openbci import DEFAULT_VR_SPATIAL_PROFILE_ID, vr_spatial_multipliers

        vr_spatial_multipliers(self.vr_spatial_profile)  # unknown names fail closed
        if self.vr_spatial_profile != DEFAULT_VR_SPATIAL_PROFILE_ID and (
            self.profile_id != "synthetic_single_run.v1"
            or profile["eeg_device_mode"] != "emulator"
            or self.validation_scope is not None
        ):
            raise ValueError(
                "A non-default synthetic display spatial profile is allowed only on "
                "the single synthetic Run"
            )

    def to_dict(self) -> dict:
        self.validate()
        value = asdict(self)
        value["clock_mode"] = self.clock_mode.value
        value["profile"] = dict(WORKFLOW_PROFILES[self.profile_id])
        if value["vr_spatial_profile"] == "default":
            # keep every default configuration record byte-identical
            value.pop("vr_spatial_profile")
        return value


def public_profile_catalog() -> list[dict]:
    return [{"profile_id": key, **value} for key, value in WORKFLOW_PROFILES.items()]
