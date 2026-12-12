"""Application runtime services for WebSocket streaming and protocol execution.

This package is the move-only split of the former single-file
``eeg/app_runtime.py`` ((a), comment
template and rules matched to the identical-shaped
split of ``eeg/protocol_execution.py`` -> package). No logic
changed: every class and function moved intact into one of four cohesive
submodules --

- ``eeg.app_runtime.shared`` -- the module logger, the default-value
  constants (``DEFAULT_POLL_INTERVAL_S``, ``DEFAULT_MAX_WS_CLIENTS``), and the
  one small generic helper (``_without_binary_content``). The former
  ``DEFAULT_WS_SEND_TIMEOUT_S`` (1 s) was removed: sends are
  queued per client and bounded by ``ws_manager.WS_DASHBOARD_STALL_S`` /
  ``WS_VR_STALL_S``.
- ``eeg.app_runtime.ws_manager`` -- ``WSClientInfo`` and ``WSClientManager``,
  the registry of connected WebSocket clients with per-client, non-blocking
  outbound queues.
- ``eeg.app_runtime.stream_service`` -- ``EEGStreamService``, the
  background board-polling task. Not split further: a class body is not
  divided across files any more than a function's is, the same rule
  ``eeg/protocol_execution/conductor.py`` applied to
  ``ProtocolConductor``. It is, as a direct consequence, the largest
  resulting file.
- ``eeg.app_runtime.protocol_bridge`` -- ``ProtocolAckRouter`` and
  ``AppProtocolRuntime``, which adapts the protocol conductor to WebSocket,
  Quest and board services. Kept together because ``AppProtocolRuntime`` is
  the sole user of ``ProtocolAckRouter``.
- ``eeg.app_runtime.state`` -- ``AppState``, the composition root that
  wires together every other service.

This ``__init__.py`` is a thin re-export shim: every name the original
single-file module exposed at its top level is re-exported here unchanged,
so every existing ``from eeg.app_runtime import X`` and
``import eeg.app_runtime; eeg.app_runtime.X`` call site elsewhere in the
codebase keeps working without modification.

AUD15-11 (``coordination/knowledge/specialists/codex-independent-audit/
AUDIT_2026-09-15_CONFIG_ARM_HARDWARE.md``) the shim as first written after
the split re-exported only the seven names *defined* in the original file
(the four classes plus three constants/helpers named above) and dropped
every name the original file merely *imported* and made available at its
own top level -- most importantly ``BrainFlowManager`` and
``ProtocolRunManager``, which this docstring's own "every name" claim did
not actually hold. ``__all__`` below is now the explicit, enumerated
export surface, restoring every one of those imported names so
``from eeg.app_runtime import BrainFlowManager`` (or any of its siblings)
resolves exactly as it did before the split.

The only names from the original file's top level *not* re-exported here
are the bare interpreter/stdlib/third-party bindings that were pulled in
purely as local implementation detail, never as part of this module's own
domain surface: ``asyncio``, ``csv``, ``json``, ``logging`` (the module
*object*, not this shim's own ``logger``, which is still exported),
``math``, ``os``, ``time``, ``dataclass``, ``field``, ``datetime``,
``timezone``, ``Path``, ``Awaitable``, ``Callable``, ``Optional``,
``parse_qs``, ``urlparse``, ``np`` and the re-exported-but-unused-here
``WebSocket``. This is the same normalization the module docstring above
already applied to the original file's unused ``import time`` -- dropping a
generic language/stdlib import that nothing in this codebase ever consumed
as ``eeg.app_runtime.<stdlib name>`` is not a behavioural change to this
package's actual API, and re-exporting a bare ``os``/``json``/``math``
module as this package's own "export" would document noise, not surface.
``tests/test_aud1511_shim_export_surface.py`` imports every name in
``__all__`` from the live package and asserts each resolves to the correct
object identity/type -- the "shim runtime import compatibility test" the
audit marked NOT VERIFIED for this package.

``tests/test_pipeline_runtime_sync.py`` monkeypatches
``eeg.app_runtime.local_clock`` directly to control the EEG stream loop's
clock read. Because Python's bare-name lookup inside a function body
resolves against that function's *own* module globals -- not the
package's -- ``eeg.app_runtime.stream_service`` reads ``local_clock``
through the live ``eeg.app_runtime`` package object (``_ar.local_clock``)
at its one call site inside ``EEGStreamService._run``, instead of
importing a frozen copy of the name -- the same pattern
``scheduler.py``/``conductor.py`` used for their own monkeypatched
constants. This is the one place this split could not be perfectly
mechanical; see ``stream_service.py``'s own module docstring.

The original module also carried an unused top-level ``import time`` (dead
code: nothing in the file called ``time.<anything>``, only a code comment
mentioning ``time.sleep``). It is not carried forward into any submodule --
dropping an import nothing referenced has no behavioural effect and is not
a logic change.
"""

from __future__ import annotations

from fastapi import WebSocket
from pylsl import local_clock

# --- shared.py: logger, constants, generic helper -------------------------
from eeg.app_runtime.shared import (
    logger,
    DEFAULT_POLL_INTERVAL_S,
    DEFAULT_MAX_WS_CLIENTS,
    _without_binary_content,
)

# --- ws_manager.py: WebSocket client registry ------------------------------
from eeg.app_runtime.ws_manager import WSClientInfo, WSClientManager

# --- stream_service.py: EEGStreamService -----------------------------------
from eeg.app_runtime.stream_service import EEGStreamService

# --- protocol_bridge.py: ProtocolAckRouter, AppProtocolRuntime -------------
from eeg.app_runtime.protocol_bridge import ProtocolAckRouter, AppProtocolRuntime

# --- state.py: AppState -----------------------------------------------------
from eeg.app_runtime.state import AppState

# --- AUD15-11: names the original single-file module imported for its own
# use and exposed at its top level, dropped by this shim's first draft.
# Re-imported here, unchanged, from the exact same source modules the
# original top-of-file import block named. -----------------------------
from eeg.board import (
    BOARD_ID,
    NUM_EEG_CHANNELS,
    SAMPLE_RATE,
    BoardShim,
    BrainFlowManager,
    find_openbci_port,
)
from eeg.acquisition import (
    AcquisitionPurposeController,
    AttemptRegistry,
    Experiment1StudyState,
    FrozenAllocationRuntime,
)
from eeg.arm_sequence import ArmAttemptBudget, SessionManifestStore
from eeg.acquisition.semantic_markers import cyton_daisy_marker_observations
from eeg.device_state import DeviceMode, normalize_mode
from eeg.dashboard_stream import (
    DEFAULT_POLAR_FILTER_MODE,
    DEFAULT_SPECTROGRAM_FILTER_MODE,
    DEFAULT_STREAM_WINDOW_MS,
    DEFAULT_UI_DISPLAY_SAMPLE_RATE_HZ,
    STREAM_HISTORY_MAX_SAMPLES,
    STREAM_SOURCE_EMULATOR_SD,
    STREAM_SOURCE_LIVE,
    build_dashboard_display_chunk,
    build_eeg_chunk_payload,
    chunk_sample_timestamps,
    dashboard_display_downsample_factor,
    normalize_stream_source,
    normalize_stream_window_ms,
)
from eeg.eeg_device import EEGDeviceFacade
from eeg.emulator_test_data import EmulatorTestDataRecorder
from eeg.filters import OPENBCI_GUI_ENV_NOISE_MODE, StreamingDisplayFilter
from eeg.impedance import measure_all
from eeg.rail_detection import (
    RAIL_DETECTION_POLICY_ID,
    RAILED_UV_THRESHOLD,
    rail_channel_labels,
    rail_channel_mask,
    rail_channels_from_mask,
)
from eeg.coherent_frequency import (
    CoherentFrequencyLockController,
    TRACKER_UPDATE_HZ,
    TRACKER_WINDOW_SECONDS,
    estimate_coherent_frequencies,
)
from eeg.operator_guidance import ProtocolOperatorGateManager
from eeg.operational_notifications import OperationalNotificationService
from eeg.pair_state_machine import PairState, RunOutcome
from eeg.phase import (
    PHASE_WINDOW_SECONDS,
    TARGET_DIAGNOSTIC_UPDATE_HZ,
    build_phase_diagnostic_snapshot,
    normalize_live_frequency_hz,
)
from eeg.protocol_execution import ProtocolConductor
from eeg.protocols import ProtocolRunManager, SDDropzoneService, SDIngestService
from eeg.sandbox import SandboxMarkerService, SandboxSessionManager
from eeg.source_identity import capture_backend_boot_identity
from emulators.quest_refresh import QuestSyntheticDisplayAdapter
from vr.quest_control import QuestService, SubprocessCommandRunner
from vr.refresh_verification import QuestRefreshCoordinator
from vr.vr_device import VRDeviceFacade

__all__ = [
    # shared.py
    "logger",
    "DEFAULT_POLL_INTERVAL_S",
    "DEFAULT_MAX_WS_CLIENTS",
    # ws_manager.py
    "WSClientInfo",
    "WSClientManager",
    # stream_service.py
    "EEGStreamService",
    # protocol_bridge.py
    "ProtocolAckRouter",
    "AppProtocolRuntime",
    # state.py
    "AppState",
    # pylsl
    "local_clock",
    # AUD15-11 restored re-exports
    "BOARD_ID",
    "NUM_EEG_CHANNELS",
    "SAMPLE_RATE",
    "BoardShim",
    "BrainFlowManager",
    "find_openbci_port",
    "AcquisitionPurposeController",
    "AttemptRegistry",
    "Experiment1StudyState",
    "FrozenAllocationRuntime",
    "ArmAttemptBudget",
    "SessionManifestStore",
    "cyton_daisy_marker_observations",
    "DeviceMode",
    "normalize_mode",
    "DEFAULT_POLAR_FILTER_MODE",
    "DEFAULT_SPECTROGRAM_FILTER_MODE",
    "DEFAULT_STREAM_WINDOW_MS",
    "DEFAULT_UI_DISPLAY_SAMPLE_RATE_HZ",
    "STREAM_HISTORY_MAX_SAMPLES",
    "STREAM_SOURCE_EMULATOR_SD",
    "STREAM_SOURCE_LIVE",
    "build_dashboard_display_chunk",
    "build_eeg_chunk_payload",
    "chunk_sample_timestamps",
    "dashboard_display_downsample_factor",
    "normalize_stream_source",
    "normalize_stream_window_ms",
    "EEGDeviceFacade",
    "EmulatorTestDataRecorder",
    "OPENBCI_GUI_ENV_NOISE_MODE",
    "StreamingDisplayFilter",
    "measure_all",
    "RAIL_DETECTION_POLICY_ID",
    "RAILED_UV_THRESHOLD",
    "rail_channel_labels",
    "rail_channel_mask",
    "rail_channels_from_mask",
    "CoherentFrequencyLockController",
    "TRACKER_UPDATE_HZ",
    "TRACKER_WINDOW_SECONDS",
    "estimate_coherent_frequencies",
    "ProtocolOperatorGateManager",
    "OperationalNotificationService",
    "PairState",
    "RunOutcome",
    "PHASE_WINDOW_SECONDS",
    "TARGET_DIAGNOSTIC_UPDATE_HZ",
    "build_phase_diagnostic_snapshot",
    "normalize_live_frequency_hz",
    "ProtocolConductor",
    "ProtocolRunManager",
    "SDDropzoneService",
    "SDIngestService",
    "SandboxMarkerService",
    "SandboxSessionManager",
    "capture_backend_boot_identity",
    "QuestSyntheticDisplayAdapter",
    "QuestService",
    "SubprocessCommandRunner",
    "QuestRefreshCoordinator",
    "VRDeviceFacade",
]
