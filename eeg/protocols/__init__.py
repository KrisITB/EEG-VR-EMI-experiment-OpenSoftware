"""Protocol-owned registry and continuous run recording.

This package is the move-only split of the former single-file
``eeg/protocols.py`` ((b), comment
sibling of the same round's move-only split #2
``eeg/app_runtime.py`` -> ``eeg/app_runtime/``, done in a different
worktree). No logic changed: every class and function moved intact into
one of twelve cohesive submodules --

- ``eeg.protocols.manifest_utils`` -- the dependency leaf: ``_now``,
  ``_json_safe``, timestamp/number coercion, and the manifest/provenance
  block helpers (``_protocol_intervals_from_manifest``,
  ``_sync_manifest_provenance``, ``sequence_payload_hash``...).
- ``eeg.protocols.definitions`` -- ``ExperimentProtocol``,
  ``PROTOCOL_REGISTRY``, the module's header constants, and the
  protocol-duration/block/boundary-count planning functions.
- ``eeg.protocols.run_record`` -- ``ProtocolRun``.
- ``eeg.protocols.continuous_writer`` -- ``ContinuousRunWriter``.
- ``eeg.protocols.marker_tracker`` -- ``ProtocolMarkerTracker``.
- ``eeg.protocols.provenance`` -- ``RunProvenanceBuilder``.
- ``eeg.protocols.sd_text_parse`` -- ``parse_sd_text_to_csv`` and the raw
  OpenBCI hex/row decoding helpers.
- ``eeg.protocols.sd_analysis_csv`` -- ``create_sd_marked_analysis_csv`` and
  the run-manifest / sync-event / interval helpers it uses.
- ``eeg.protocols.sd_attach`` -- ``attach_sd_file_to_run``, the shared entry
  point ``sd_ingest``, ``sd_dropzone`` and ``run_manager`` all call.
- ``eeg.protocols.sd_ingest`` -- ``SDIngestService``.
- ``eeg.protocols.sd_dropzone`` -- ``SDDropzoneCandidate`` and
  ``SDDropzoneService``.
- ``eeg.protocols.run_manager`` -- ``ProtocolRunManager``. Not split
  further: a class body is not divided across files any more than a
  function's is (same convention used for ``ProtocolConductor``)
  it is, as a direct consequence, the largest resulting file.

This ``__init__.py`` is a thin re-export shim: every name the original
single-file module exposed at its top level is re-exported here unchanged,
so every existing ``from eeg.protocols import X`` and
``import eeg.protocols; eeg.protocols.X`` call site elsewhere in the
codebase keeps working without modification.

Two names (``full_digest_reverification`` and ``impedance_exclusion_reasons``)
are monkeypatched directly on this module by
``tests/test_routes_pair_state.py``, ``tests/test_continue_readiness.py``,
``tests/test_railing_retry_report_emulator.py``,
``tests/test_pair_state_continue_precheck.py`` and ``tests/test_pair_state_wiring.py``.
Because Python's bare-name
lookup inside a function body resolves against that function's *own* module
globals -- not the package's -- ``run_manager.py`` reads both names through
the live ``eeg.protocols`` package object (``_protocols.<NAME>``) at its
exact call sites, instead of importing a frozen copy of the name. See that
file's own module docstring; this is the same technique
``eeg/protocol_execution/conductor.py`` already uses for its own
monkeypatched constants.
"""

from __future__ import annotations

# --- names the original module imported for its own use and re-exported
# unchanged at module scope (unrelated to the split -- these come from the
# same source files the original top-of-file import block named) ----------
from eeg.aliasing_sequence import (
    ALIASING_EPOCH_COUNT,
    ALIASING_HYPOTHESIS,
    ALIASING_PLANNED_EPOCH_BOUNDARIES,
    ALIASING_PLANNED_REFRESH_TRANSITIONS,
    ALIASING_REFRESH_STABILIZATION_S,
    ALIASING_SEQUENCE_METHOD,
    AliasingSequenceTracker,
    aliasing_base_permutation_table,
    count_epoch_boundaries,
    count_refresh_transitions,
    plan_from_config,
)
from eeg.contracts.run_timing import EXPERIMENT1_RUN_TIMING
from eeg.contracts.virtual_clock import resolve_virtual_clock, scaled_duration_s
from eeg.acquisition.recording_integrity import RecordingIntegrityWriter
from eeg.acquisition.semantic_markers import (
    ATTEMPT_IDENTITY_DERIVATION_VERSION,
    HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
)
from eeg.acquisition.openbci_sd import (
    OPENBCI_ADS1299_GAIN,
    OPENBCI_ADS1299_SCALE_UV,
    OPENBCI_ADS1299_VREF_V,
    OPENBCI_SD_SAMPLE_RATE_HZ,
    parse_openbci_cyton_daisy_sd,
)
from eeg.acquisition.run_artifacts import resolve_run_artifacts
from eeg.acquisition.io import append_jsonl, atomic_write_json
from eeg.acquisition.sealing import AcquisitionCoreSealer
from eeg.contracts.approval import is_approved
from eeg.contracts.canonical_json import file_sha256
from eeg.evidence.bundle_finalization import RunBundleFinalizer
from eeg.file_management import (
    FileManagementPolicyError,
    atomic_write_new_bytes,
    load_sd_upload_policy,
    validate_sd_filename,
)
from eeg.technical_validation.refresh_settling import METHOD_ID as REFRESH_SETTLING_METHOD_ID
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
from eeg.contracts.operator_mode import (
    OperatorModeError,
    operator_mode_record,
)
from eeg.operator_guidance import failed_electrodes_from_impedance
from eeg.phantom_impedance_policy import (
    active_phantom_policy_status,
    applied_phantom_limit,
    normalize_impedance_input_type,
    phase_absolute_max_kohm,
)
from eeg.preregistration_qc import impedance_exclusion_reasons, mark_manifest_preregistration_invalid
from eeg.research_provenance import ResearchProvenanceError, is_simple_run_manifest, parse_attempt_id
from eeg.pair_state_machine import (
    PairState,
    PairStateMachine,
    PairStateMachineError,
    RunOutcome,
    StopContext,
)
from eeg.contracts.digest_reverification import (
    DigestMismatchError,
    full_digest_reverification,
)
from eeg.sd_card import SD_COMMANDS
from emulators.openbci import display_profile_for_headset
from emulators.provisional_sd import parse_provisional_sd_file
from emulators.run_signature_matching import (
    FrameType,
    RunMatchState,
    build_host_run_marker_manifest,
    match_sd_file_to_host_run,
)
from vr.backends import vr_backend_for_headset

import logging

logger = logging.getLogger("eeg-vr-emi.protocols")

# --- definitions.py: ExperimentProtocol, registry, header constants,
# planning functions -------------------------------------------------------
from eeg.protocols.definitions import (
    NUM_EEG_CHANNELS,
    ADB_STABILIZATION_BUFFER_MS,
    PRNG_ALGORITHM,
    DEFAULT_PROTOCOL_BLOCK_DURATION_S,
    DRILL_PROTOCOL_BLOCK_DURATION_S,
    DEFAULT_SD_DURATION,
    TIMING_QC_CSV,
    TIMING_QC_JSON,
    TIMING_QC_JOURNAL,
    TIMING_QC_FIELDNAMES,
    SD_DURATION_SECONDS,
    PROTOCOL_KEYS,
    ExperimentProtocol,
    PROTOCOL_REGISTRY,
    estimate_protocol_duration_s,
    refresh_rate_reset_buffer_s,
    planned_refresh_transition_count,
    planned_stabilization_boundary_count,
    _h1_refresh_rate_sequence,
    planned_protocol_block_count,
    recommended_sd_duration,
    _sd_duration_label,
)

# --- run_record.py: ProtocolRun --------------------------------------------
from eeg.protocols.run_record import ProtocolRun

# --- continuous_writer.py: ContinuousRunWriter -----------------------------
from eeg.protocols.continuous_writer import ContinuousRunWriter

# --- marker_tracker.py: ProtocolMarkerTracker ------------------------------
from eeg.protocols.marker_tracker import ProtocolMarkerTracker

# --- provenance.py: RunProvenanceBuilder -----------------------------------
from eeg.protocols.provenance import RunProvenanceBuilder

# --- sd_text_parse.py: parse_sd_text_to_csv and hex decoding helpers ------
from eeg.protocols.sd_text_parse import (
    parse_sd_text_to_csv,
    _inspect_sd_rows,
    _parse_sample_rate,
    _row_timestamp_s,
    _openbci_hex_sd_row,
    _openbci_hex_sd_row_with_counts,
    _is_hex_token,
    _openbci_24bit_hex_to_uv,
    _openbci_16bit_hex_to_int,
)

# --- sd_analysis_csv.py: create_sd_marked_analysis_csv and its helpers ----
from eeg.protocols.sd_analysis_csv import (
    create_sd_marked_analysis_csv,
    _load_run_manifest,
    _sd_sync_events_from_csv,
    _split_sd_sync_events,
    _parse_sd_sync_event,
    _sd_intervals_from_sync_events,
    _csv_column_index,
    _row_value_float,
    _interval_for_sd_time,
    _analysis_marker_label,
)

# --- sd_attach.py: attach_sd_file_to_run -----------------------------------
from eeg.protocols.sd_attach import attach_sd_file_to_run, _safe_sd_filename

# --- sd_ingest.py: SDIngestService ------------------------------------------
from eeg.protocols.sd_ingest import SDIngestService

# --- sd_dropzone.py: SDDropzoneCandidate, SDDropzoneService ----------------
from eeg.protocols.sd_dropzone import SDDropzoneCandidate, SDDropzoneService

# --- run_manager.py: ProtocolRunManager ------------------------------------
from eeg.protocols.run_manager import ProtocolRunManager

# --- manifest_utils.py: generic manifest/provenance/JSON-safety helpers ---
from eeg.protocols.manifest_utils import (
    _protocol_intervals_from_manifest,
    _parse_datetime,
    _sync_manifest_provenance,
    _optional_int,
    _optional_float,
    _normalize_enum_value,
    _looks_like_git_hash,
    _deep_update,
    sequence_payload_hash,
    _json_safe,
    _format_number,
    _now,
)
