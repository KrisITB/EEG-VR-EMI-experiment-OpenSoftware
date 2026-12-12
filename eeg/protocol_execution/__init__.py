"""Backend-owned protocol execution plans and conductors.

This package is the move-only split of the former single-file
``eeg/protocol_execution.py``. No logic changed: every class and function moved intact into
one of four cohesive submodules --

- ``eeg.protocol_execution.shared`` -- the module logger, every constant,
  the ``TimedProtocolInterval`` / ``ProtocolBlock`` / ``ProtocolExecutionPlan``
  / ``ProtocolExecutionRuntime`` data model, ``ProtocolExecutionError``, and
  the small generic helpers ``_strip_content`` / ``_round_optional`` /
  ``_optional_float``.
- ``eeg.protocol_execution.markers`` -- filter-isolation guard validation and
  the per-interval timing QC level/summary calculations.
- ``eeg.protocol_execution.scheduler`` -- builds a ``ProtocolExecutionPlan``
  from an ``ExperimentProtocol`` (block ordering, design metadata, timed
  interval sequencing, operational duration estimation).
- ``eeg.protocol_execution.conductor`` -- ``ProtocolConductor``, which runs
  the plan against a live or emulated runtime. Not split further: a class
  body is not divided across files any more than a function's is, so every
  method -- including the abort/recovery paths (``stop``,
  ``_announce_abort``, ``mark_postflight_complete``,
  ``_close_physical_sd_for_run``) -- stays together in ``conductor.py``. It
  is, as a direct consequence, the largest resulting file.

This ``__init__.py`` is a thin re-export shim: every name the original
single-file module exposed at its top level is re-exported here unchanged,
so every existing ``from eeg.protocol_execution import X`` and
``import eeg.protocol_execution; eeg.protocol_execution.X`` call site
elsewhere in the codebase keeps working without modification.

A handful of constants (``DEFAULT_BLOCK_DURATION_S``,
``MASTER_BASELINE_DURATION_S``, ``MASTER_IMMERSIVE_SETTLE_S``,
``MASTER_IMMERSIVE_PROBE_SETTLE_S``, ``MASTER_IMMERSIVE_FINAL_SETTLE_S``,
``ALIASING_REFRESH_STABILIZATION_S``) are monkeypatched directly on this
module by ``tests/test_aliasing_protocols.py`` (and the original module's
own top-of-file comment already promised this for the first two). Because
Python's bare-name lookup inside a function body resolves against that
function's *own* module globals -- not the package's -- ``scheduler.py``
and ``conductor.py`` read these six constants through the live
``eeg.protocol_execution`` module object (``_pe.<NAME>``) at their exact
call sites, instead of importing a frozen copy of the name. That is the one
place this split could not be perfectly mechanical: see each of those two
files' module docstrings.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional, Protocol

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
from eeg.acquisition.semantic_markers import SemanticMarkerTransmitter, semantic_event_id_int, semantic_event_id_text
from eeg.acquisition.compact_boundary import (
    BoundaryStep,
    CompactEvidenceBoundary,
    NONFORMAL_COMPACT_BOUNDARY_POLICY,
    main_refresh_adherence_boundary_policy,
)
from eeg.contracts.acquisition import HostConditionEvent
from eeg.contracts.timing import (
    FILTER_ISOLATION_CONTEXT_S,
    FILTER_ISOLATION_GUARD_SCHEMA,
)
from eeg.contracts.run_timing import EXPERIMENT1_RUN_TIMING
from eeg.contracts.virtual_clock import resolve_virtual_clock, scaled_duration_s
from eeg.protocols import (
    ADB_STABILIZATION_BUFFER_MS,
    ExperimentProtocol,
    PRNG_ALGORITHM,
    sequence_payload_hash,
)
from eeg.operator_guidance import failed_electrodes_from_impedance
from eeg.pair_state_machine import PairState, PairStateMachineError
from eeg.run_screenshots import detect_immersive_confirmed, save_run_screenshot
from eeg.technical_validation.refresh_settling import METHOD_ID as REFRESH_SETTLING_METHOD_ID
from vr.backends import vr_backend_for_headset
from vr.refresh_state import policy_profile
from emulators.refresh_boundary_budget import phase6b_boundary_budget
from emulators.semantic_marker_codec import (
    SEMANTIC_MARKER_PROTOCOL_VERSION,
    FrameType,
    SemanticMarkerFrame,
)
from emulators.semantic_transmission import (
    DEFAULT_SEMANTIC_TRANSMISSION_TIMING,
    calculate_frame_timing,
)

# --- shared.py: logger, constants, data model, generic helpers -----------
from eeg.protocol_execution.shared import (
    logger,
    DEFAULT_BLOCK_DURATION_S,
    MASTER_BASELINE_DURATION_S,
    DRILL_BLOCK_DURATION_S,
    DRILL_REFRESH_STABILIZATION_S,
    DRILL_BASELINE_DURATION_S,
    DEFAULT_ACK_TIMEOUT_S,
    TIMING_QC_DURATION_WARNING_MS,
    TIMING_QC_DURATION_CRITICAL_MS,
    TIMING_QC_SEQUENCE_WARNING_MS,
    TIMING_QC_SCHEMA,
    MASTER_SEQUENCE_SCHEMA,
    MASTER_HARDWARE_SETTLE_S,
    MASTER_IMMERSIVE_SETTLE_S,
    MASTER_IMMERSIVE_PROBE_SETTLE_S,
    MASTER_IMMERSIVE_FINAL_SETTLE_S,
    MASTER_IMMERSIVE_MAX_ATTEMPTS,
    SCREENSHOT_EXPECTED_BRIGHTNESS_PERCENT,
    SCREENSHOT_STIMULUS_RANDOM_FRACTION,
    BASELINE_PRE_START,
    BASELINE_PRE_END,
    BASELINE_POST_START,
    BASELINE_POST_END,
    _strip_content,
    TimedProtocolInterval,
    ProtocolBlock,
    ProtocolExecutionPlan,
    ProtocolExecutionRuntime,
    ProtocolExecutionError,
    _round_optional,
    _optional_float,
)

# --- markers.py: filter-isolation guard + timing QC -----------------------
from eeg.protocol_execution.markers import (
    validate_filter_isolation_guard,
    timing_qc_level,
    build_timing_qc_summary,
    _max_qc_level,
    _compact_timing_interval,
)

# --- scheduler.py: build_execution_plan and its planning helpers ----------
from eeg.protocol_execution.scheduler import (
    build_execution_plan,
    _planner_for,
    _requires_epoch_boundary_stabilization,
    _timed_sequence_intervals,
    _planned_timed_sequence_duration_s,
    _estimated_operational_duration,
    _design_metadata,
    _aliasing_blocks,
    _alias_frequency,
)

# --- conductor.py: ProtocolConductor ---------------------------------------
from eeg.protocol_execution.conductor import ProtocolConductor
