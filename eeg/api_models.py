"""FastAPI request and response models for the EEG-VR EMI backend."""

from __future__ import annotations

from typing import Literal, Optional

from pathlib import PurePath

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _reject_unsafe_path_text(value: str) -> str:
    """input safety: no NUL bytes and no ``..`` segment in a user-supplied path."""

    if "\x00" in value:
        raise ValueError("path must not contain a NUL byte")
    if ".." in PurePath(value.replace("\\", "/")).parts:
        raise ValueError("path must not contain '..' segments")
    return value

class MarkerRequest(BaseModel):
    marker: Optional[str] = Field(default=None, max_length=200)
    session_id: Optional[str] = Field(default=None, max_length=200)
    rate_hz: Optional[int] = Field(default=None, ge=1, le=1000)
    visual_state: Optional[str] = Field(default=None, max_length=200)

class BoardStatus(BaseModel):
    streaming: bool
    serial_port: Optional[str]
    board_id: int
    sample_rate: int
    sd_sample_rate: int
    num_channels: int
    source: str
    mains_freq_hz: int
    filter_mode: str
    filter_profile: str
    env_noise_mode: str
    configuration_state: Optional[dict] = None
    recovery_required: bool = False
    recovery_reason: Optional[str] = Field(default=None, max_length=2000)
    firmware_identity: Optional[dict] = None
    hardware_identity: Optional[dict] = None


class DeviceModePayload(BaseModel):
    selected_mode: Literal["emulator", "off", "real"]
    selected_by: Optional[str] = Field(default="dashboard", max_length=200)
    request_id: Optional[str] = Field(default=None, max_length=200)
    expected_revision: Optional[int] = Field(default=None, ge=0)


class EEGDeviceActivationPayload(BaseModel):
    serial_port: Optional[str] = Field(default=None, max_length=4096)
    selected_by: Optional[str] = Field(default="dashboard", max_length=200)
    request_id: Optional[str] = Field(default=None, max_length=200)
    expected_revision: Optional[int] = Field(default=None, ge=0)

class SandboxCommandPayload(BaseModel):
    session_id: Optional[str] = Field(default=None, max_length=200)
    action: str = Field(max_length=200)
    color: Optional[str] = Field(default=None, max_length=200)
    rate_hz: Optional[int] = Field(default=None, ge=1, le=1000)

class SandboxEndPayload(BaseModel):
    """Body for POST /api/sandbox/end and /api/sandbox/exit_immersive."""

    session_id: Optional[str] = Field(default=None, max_length=200)

class QuestBrightnessPayload(BaseModel):
    percent: int = Field(ge=0, le=100)

class QuestRefreshRatePayload(BaseModel):
    hz: int = Field(ge=1, le=1000)

class MainsFrequencyPayload(BaseModel):
    hz: int = Field(ge=1, le=1000)

class SandboxConditionPayload(BaseModel):
    session_id: Optional[str] = Field(default=None, max_length=200)
    color: str = Field(default="WHITE", max_length=200)
    rate_hz: int = Field(default=90, ge=1, le=1000)

class SandboxHeadsetLaunchPayload(BaseModel):
    color: str = Field(default="WHITE", max_length=200)
    rate_hz: int = Field(default=90, ge=1, le=1000)
    duration_s: int = Field(default=3600, ge=1, le=86400)
    connection_mode: str = Field(default="usb", max_length=200)
    continue_without_tracking: bool = True
    restart_browser: bool = True
    exit_link: bool = True
    enter_immersive: bool = True
    immersive_delay_ms: int = Field(default=2500, ge=0, le=60000)

class ProtocolStartPayload(BaseModel):
    operator_label: Optional[str] = Field(default=None, max_length=200)
    sd_duration: Optional[str] = Field(default=None, max_length=200)
    expected_sd_filename: Optional[str] = Field(default=None, max_length=255)
    use_emulators: bool = False
    notes: Optional[str] = Field(default=None, max_length=5000)
    repetition_note: Optional[str] = Field(default=None, max_length=5000)
    headset_model: Optional[str] = Field(default=None, max_length=200)
    vr_backend: Optional[str] = Field(default=None, max_length=200)
    refresh_rate_hz: Optional[int] = Field(default=None, ge=1)
    brightness: Optional[str] = Field(default=None, max_length=200)
    brightness_percent: Optional[int] = Field(default=None, ge=0, le=100)
    adb_serial: Optional[str] = Field(default=None, max_length=200)
    auto_execute: bool = True
    # None means "use the design authority's default for this Run's
    # drill_timing setting" (eeg/contracts/run_timing.py); an explicit value
    # here always wins over that default. See drill_timing below.
    block_duration_s: Optional[float] = Field(default=None, ge=0.001)
    # Rehearsal/drill mode: scales the condition, transition and baseline
    # durations down per the Run-timing design authority instead of running
    # at real timing. Never overrides an explicit block_duration_s (or other
    # explicit duration override) above -- only changes what the *default* is.
    drill_timing: bool = False
    # "both" (virtual clock) a single scale factor applied to BOTH the
    # run schedule AND the acquisition sample clock together, never one
    # alone (eeg/contracts/virtual_clock.py). None/1.0 is unity (real
    # timing). This is the newer, uniform mechanism; drill_timing above is
    # kept only as a smoke-test alias into it (see protocol_start_service).
    clock_scale: Optional[float] = Field(default=None, gt=0)
    prng_seed: Optional[str] = Field(default=None, max_length=200)
    aliasing_run_index: Optional[int] = Field(default=None, ge=1)
    # Set only by the campaign executor: more Runs follow this one, so a
    # NORMAL end leaves the board streaming (the campaign releases it).
    more_runs_follow: bool = False
    require_vr_ack: bool = True
    vr_ack_timeout_s: float = Field(default=20.0, ge=0.1, le=120.0)
    operator_gated: bool = True
    acquisition_mode: Literal[
        "formal",
        "technical_pilot",
        "emulator_validation",
        "sandbox",
        "nonformal",
    ] = "nonformal"
    phase6b_nonformal_enabled: bool = False
    input_type: Optional[Literal[
        "dummy_load", "watermelon_phantom", "human_or_other", "synthetic_fixture"
    ]] = None
    quest_refresh_policy: Optional[Literal[
        "synthetic_test_strict",
        "technical_pilot_provisional",
        "descriptive_only",
    ]] = None


class MockExperimentRunStartPayload(BaseModel):
    """Operator inputs for an emulator-only, non-scientific Run rehearsal."""

    model_config = ConfigDict(extra="forbid")
    operator_label: Optional[str] = Field(default=None, max_length=200)
    sd_duration: Optional[str] = Field(default=None, max_length=200)
    expected_sd_filename: Optional[str] = Field(default=None, max_length=255)
    notes: Optional[str] = Field(default=None, max_length=5000)
    repetition_note: Optional[str] = Field(default=None, max_length=5000)
    headset_model: Optional[str] = Field(default=None, max_length=200)
    vr_backend: Optional[str] = Field(default=None, max_length=200)
    refresh_rate_hz: Optional[int] = Field(default=None, ge=1)
    brightness_percent: Optional[int] = Field(default=None, ge=0, le=100)
    adb_serial: Optional[str] = Field(default=None, max_length=200)
    require_vr_ack: bool = True
    vr_ack_timeout_s: float = Field(default=20.0, ge=0.1, le=120.0)
    mock_epoch_duration_s: float = Field(default=1.0, ge=0.25, le=10.0)


class MainRunAcceptancePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operator_identity: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=5000)
    qc_publication_path: str = Field(min_length=1, max_length=4096)


class MainCollectionStartPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["full_auto", "single_run"]
    operator_identity: str = Field(min_length=1, max_length=200)


class MainCollectionContinuePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operator_identity: str = Field(min_length=1, max_length=200)


class MainCollectionAbortPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operator_identity: str = Field(min_length=1, max_length=200)
    reason: str = Field(default="operator_abort", min_length=1, max_length=2000)


class BoundaryContactResolvePayload(BaseModel):
    """B2 (independent review, brief) the
    production route that clears a boundary-contact block. Requires a
    fresh *measured* contact scan -- never a caller-supplied "just mark it
    resolved" -- so ``operator_identity`` is the only field this payload
    accepts. ``input_type`` is deliberately NOT a caller-supplied field
the route fixes it to
    ``watermelon_phantom`` server-side, the same constant every Main start
    path already uses, so the caller cannot pick a lenient rule (for
    example ``dummy_load``, which always accepts) to judge its own
    recovery scan. The scan itself is taken live from the board through
    the same measurement path every other pre/post scan uses.
    """

    model_config = ConfigDict(extra="forbid")
    operator_identity: str = Field(min_length=1, max_length=200)


class AcquisitionPurposeSelectPayload(BaseModel):
    purpose: Literal["PIPELINE_TEST", "TECHNICAL_VALIDATION", "MAIN_EXPERIMENT"]


class StudyStateTransitionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    new_phase: Literal[
        "technical_validation",
        "preregistration_frozen",
        "collection_active",
        "collection_complete",
        "analysis_unlocked",
    ]
    reason: str = Field(min_length=1, max_length=5000)
    software_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    # pm154: optional, recorded in the journal only; never compared or required.
    methodology_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    record_refs: dict


class PipelineTestPurposeConfirmPayload(BaseModel):
    confirmation_token: str = Field(min_length=1, max_length=200)

class ProtocolContinuePayload(BaseModel):
    """The preregistered continuation endpoint accepts no impedance override."""

    model_config = ConfigDict(extra="forbid")


class PairStatePausePayload(BaseModel):
    """Item 63: operator Pause. No fields -- pause never takes an override."""

    model_config = ConfigDict(extra="forbid")


class PairStateContinuePayload(BaseModel):
    """Item 63: operator Continue after a Stopped/Paused pair.

    ``ack_warning`` is the "no silent retry" gate -- required
    ``True`` or the route refuses the request outright (400) before doing
    anything else, never a silent default-to-proceed. ``hypothesis_name``
    is required explicitly rather than inferred from whatever manifest
    state happens to be left over from the stopped Run, for the same
    reason ``POST /api/protocols/{hypothesis_name}/start`` takes it
    explicitly -- the operator names what they are resuming.

    ``scientific_purpose`` matches the same
    field a fresh ``start`` config carries -- the resume check needs it to
    run the SAME canonical acceptance decision a fresh start uses
    (``ProtocolRunManager.evaluate_impedance_acceptance``, e.g. whether
    the impedance-method-authority check must be approved).

``input_type``/``scientific_purpose`` default
    to ``None`` (not a value), so the route can tell "the operator did not
    say" apart from "the operator explicitly said `synthetic_fixture`".
    When absent, the route derives both from the pair's own recorded
    config (`ProtocolRunManager.recorded_pair_input_config`) instead of
    silently applying the numeric-ceiling-weakest default; when present,
    the route refuses the Continue (409) if either disagrees with that
    recorded config, rather than letting the caller pick a weaker
    criterion than the pair it is resuming was declared.
    """

    model_config = ConfigDict(extra="forbid")
    hypothesis_name: str = Field(min_length=1, max_length=200)
    ack_warning: bool = False
    input_type: Optional[str] = Field(default=None, max_length=200)
    scientific_purpose: Optional[str] = Field(default=None, max_length=200)


class PairStateRestartPayload(BaseModel):
    """Item 63: operator Restart (guarded whole-session reset).

    ``ack_warning`` is this slice's confirmation guard -- a lighter,
    single-step stand-in.5's full multi-step confirmation
    UX, which is not built here (see eeg/routes_pair_state.py's module
    docstring for what is deferred and why).
    """

    model_config = ConfigDict(extra="forbid")
    ack_warning: bool = False


class ArmSequencePayload(BaseModel):
    """operator
    presses the single Arm button (``ARM_SEQUENCE_DESIGN_2026-09-11.md``).
    ``configuration`` is frozen into the session manifest verbatim on an
    all-green Arm (design section 10) -- it is not interpreted by this
    route, only carried through to ``eeg.arm_sequence.run_arm_sequence``.
    ``drill_timing`` selects the virtual-clock-scaled timing model
    ("both", ``eeg.contracts.virtual_clock``); it never applies to a
    hardware-bound run (``eeg.contracts.run_timing``'s own guard).

    ``purpose`` declares which readiness contract Arm step 8
    (``protocol_readiness``) applies: ``"main"`` (default -- byte-for-byte
    the behaviour, the full Main lock), ``"rehearsal"``
    (emulator-only, rehearsal-tagged thresholds, a sealed emulator
    calibration record -- never the Main lock), or ``"hardware_system_test"``
    (wired -- real hardware on both sources
    development/technical_validation study phase only, never Main-eligible,
    via ``eeg.routes_pre_run.build_step8_protocol_readiness_check``'s
    hardware_system_test branch). This is deliberately a
    separate, Arm-local dial from ``eeg.contracts.purpose.AcquisitionPurpose``
    -- see ``eeg/routes_arm.py``'s module docstring for the mapping. The
    resolved value always overwrites any ``"purpose"`` key the caller put
    inside ``configuration`` before the session manifest is frozen, so the
    manifest's stamp reflects what Arm actually enforced, never whatever a
    caller separately wrote into the free-form ``configuration`` dict.
    """

    model_config = ConfigDict(extra="forbid")
    configuration: dict = Field(default_factory=dict)
    drill_timing: bool = False
    purpose: Literal["main", "rehearsal", "hardware_system_test"] = "main"


class ArmRestartPayload(BaseModel):
    """session-level Restart: resets the pair-state machine and clears
    the frozen session manifest, requiring a fresh Arm. ``ack_warning``
    matches the same single-step confirmation gate ``PairStateRestartPayload``
    already uses for the pair-level Restart route.

    (fix round) this does not yet archive any run-data files
    to durable storage (``CLAUDE.md`` section 2 rule 6 requires it; no such
    mechanism exists in this codebase today) -- see ``eeg/routes_arm.py``'s
    own module docstring for the flagged gap.
    """

    model_config = ConfigDict(extra="forbid")
    ack_warning: bool = False


class SDDropzoneScanPayload(BaseModel):
    auto_attach: bool = True


class SDDropzoneManualAttachPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1, max_length=255)
    run_id: str = Field(min_length=1, max_length=200)
    operator_identity: str = Field(min_length=1, max_length=200)
    confirmation: bool


class SDDropzoneSessionMatchPayload(BaseModel):
    """Match a dropzone file to one already-stopped SD session record.

    Identifies by the board-reported filename and the semantic marker
    sequence recorded for the run under ``run_dir`` --
    never by date, mtime or dropzone arrival order. See
    ``eeg.protocols.sd_dropzone_export``.
    """

    model_config = ConfigDict(extra="forbid")
    run_dir: str = Field(min_length=1, max_length=4096)
    export: bool = True


class SDManualUploadPayload(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_base64: Optional[str] = None
    content_text: Optional[str] = None


class Phase7A1SDFinalizePayload(SDManualUploadPayload):
    operator_identity: str = Field(min_length=1, max_length=200)
    idempotency_key: str = Field(min_length=1, max_length=200)


class OrdinaryRunExtractionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(pattern=r"^run_[0-9]{3}$")
    attempt_id: str = Field(pattern=r"^attempt_[0-9]{2,}$")
    extraction_config_id: str = Field(min_length=1, max_length=200)
    regenerate: bool = False


class ExperimentDatasetPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    accepted_main_inventory: Literal["server"] = "server"
    dataset_config_id: str = Field(default="experiment1_accepted_main_v1", max_length=200)
    extraction_config_id: str = Field(default="experiment1_continuous_primary_v2", max_length=200)


class OrdinaryAnalysisPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_id: str = Field(pattern=r"^dataset_[0-9]{8}_[0-9]{3,}$")
    analysis_config_id: str = Field(default="experiment1_run_level_scientific_analysis_v2", max_length=200)
    feature_config_id: str = Field(default="experiment1_continuous_full_10s_features_v3", max_length=200)
    repeats_analysis_id: str | None = Field(default=None, max_length=200)


class OrdinaryReportPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    analysis_id: str = Field(pattern=r"^analysis_[0-9]{8}_[0-9]{3}$")
    report_config_id: Literal[
        "experiment1_scientific_report.v7"
    ] = "experiment1_scientific_report.v7"
    renderer_id: Literal[
        "experiment1_scientific_report_renderer.v7"
    ] = "experiment1_scientific_report_renderer.v7"
    repeats_report_id: str | None = Field(
        default=None, pattern=r"^report_[0-9]{8}_[0-9]{3}$"
    )
    include_pdf: bool = False


class IndependentStagePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    upstream_ref: dict
    config: dict = Field(default_factory=dict)


class ResearchExportPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_class: Literal[
        "MAIN_EXPERIMENT", "PIPELINE_TEST_SYNTHETIC", "TECHNICAL_VALIDATION_QC"
    ]
    profile: Literal[
        "experiment1_export_analysis_ready.v1",
        "experiment1_export_full_reproduction.v1",
        "experiment1_export_synthetic_validation.v1",
        "experiment1_export_technical_validation_qc.v1",
    ]
    sources: list[dict] = Field(min_length=1)
    formats: list[Literal["csv", "spss", "matlab", "osf", "code", "report", "raw"]] = Field(default_factory=lambda: ["csv", "spss", "matlab", "osf"])
    include_raw_evidence: bool = False
    include_report: bool = False
    include_safe_code_archive: bool = False
    output_root: str = Field(min_length=1, max_length=4096)
    privacy_review_status: str = Field(default="investigator_required", max_length=200)
    release_metadata_status: str = Field(default="investigator_required", max_length=200)
    license_status: str = Field(default="investigator_required", max_length=200)
    study_phase: str = Field(default="technical_validation", max_length=200)
    archive_part_threshold_bytes: int | None = Field(default=None, ge=1)

    @field_validator("output_root")
    @classmethod
    def _output_root_is_safe(cls, value: str) -> str:
        return _reject_unsafe_path_text(value)


class ResearchExportLocationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    output_root: str = Field(min_length=1, max_length=4096)

    @field_validator("output_root")
    @classmethod
    def _output_root_is_safe(cls, value: str) -> str:
        return _reject_unsafe_path_text(value)


class MainExperimentAttemptDecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["REJECTED"]
    operator_identity: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=5000)
    qc_publication_ref: str = Field(min_length=1, max_length=4096)

class DataPathPayload(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
