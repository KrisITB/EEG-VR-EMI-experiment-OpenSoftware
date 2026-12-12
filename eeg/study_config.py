"""Loader/validator for the central study configuration.

Mirrors ``eeg/impedance_method_authority.py``'s validate-then-load shape: a
pure ``validate_study_config`` function that fails closed with a plain-English,
field-naming message (never a bare schema-validator stack trace), and a thin
``load`` that reads ``config/study_config.yaml`` from disk and validates it.

See ``docs/coordination/STUDY_CONFIG_DESIGN_2026-09-12.md`` for the full
design. This module implements Stage 1 (§h) the file, its approvals for
``impedance_measurement_method``/``phantom_contact_policy``, the frozen
``phantom_contact_policy_frozen``/``design`` groups, and the whole-document
fingerprint used by Arm/Resume; plus, as of Stage 2's first slice (the ``calibration.boundary`` record and its
Gate-4 read-path were retired), as, the
``operational_qc_thresholds`` provenance fields (``source``,
``evidence_digest``, ``authored_by``, ``authored_on``) and the Gate-6
threshold-authority read-path (``operational_qc_threshold_authority``,
below). ``operational_qc_thresholds.thresholds`` values themselves stay
``None`` -- no relaxation, no numeric value is authored by this PR; that is
still the operator own act (CLAUDE.md section 5 category 1).

**:** the ``calibration`` section (``calibration.boundary``), its
durable record file and the Gate-4 read-path that used to live here are
retired and deleted; gate 4 is a pass-through that never blocks.

Frozen fields (``phantom_contact_policy_frozen``, ``design``) are validated
against their fixed values here (the same numbers already hard-coded in
``eeg/phantom_impedance_policy.py`` and ``eeg/contracts/scientific_design.py``/
``eeg/contracts/run_timing.py``) so an edited frozen value fails closed at load
time, not just at the (not-yet-built, Stage 3) settings-screen write path.
"""

from __future__ import annotations

import copy
import json
import math
import os
import pickle
import re
import shutil
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import yaml

from eeg import main_test_mode

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.run_timing import EXPERIMENT1_RUN_TIMING
from eeg.contracts.scientific_design import EXPERIMENT1_DESIGN
from eeg.run_count import MAIN_PLANNED_RUN_COUNT_CONFIG_KEY, validate_main_planned_run_count
from eeg.operational_qc.thresholds import REQUIRED_THRESHOLDS
from eeg.phantom_impedance_policy import FROZEN_CONTACT_LIMITS


SCHEMA_VERSION = "study_config.v1"

ACTIVE_CONFIG_PATH = (
    Path(__file__).resolve().parents[1] / "config" / "study_config.yaml"
)
SCHEMA_PATH = (
    Path(__file__).resolve().parents[1]
    / "experiment_manifests"
    / "schemas"
    / "study_config.v1.schema.json"
)

REQUIRED_TOP_LEVEL_KEYS = {
    "schema_version", "refresh_settling_s", "quality_limits_recording_s",
    "operational_qc_thresholds", "phantom_contact_policy_frozen", "design",
    "approvals", "subject", "emulator",
}

REPO_ROOT = Path(__file__).resolve().parents[1]

# eeg/operational_qc/thresholds.py's REQUIRED_THRESHOLDS, single-sourced (fix-
# forward) rather than retyped -- the earlier
# comment here reasoned that re-importing would add "a stage-1 module
# coupling the loader did not need before", but this module already imports
# eeg.contracts.canonical_json, so that reasoning did not hold; a retyped key
# set is an independent copy nothing keeps in step with the real one.
REQUIRED_THRESHOLD_KEYS = frozenset(REQUIRED_THRESHOLDS)

# eeg/phantom_impedance_policy.py's FROZEN_CONTACT_LIMITS is the single owner
# of these frozen numeric limits
# this module used to keep its own `FROZEN_PHANTOM_CONTACT_POLICY = dict(...)`
# copy of that dict under a second name, which read as a second declaration
# site even though its *values* were never retyped. (AUD15-09 consumer census row 3)
# collapses that to one name: everything below references
# `FROZEN_CONTACT_LIMITS` directly, so there is exactly one declared name for
# this frozen policy, not one declaration plus one aliased copy of it.
FROZEN_PHANTOM_CONTACT_POLICY = FROZEN_CONTACT_LIMITS

# eeg/contracts/scientific_design.py's EXPERIMENT1_DESIGN and
# eeg/contracts/run_timing.py's EXPERIMENT1_RUN_TIMING, single-sourced (fix-
# forward) rather than retyped literals --
# Decision B, Option 1.
FROZEN_DESIGN = {
    "refresh_rates_hz": list(EXPERIMENT1_DESIGN.condition_set_hz),
    "formal_run_count": EXPERIMENT1_DESIGN.formal_run_count,
    "epochs_per_run": EXPERIMENT1_DESIGN.epochs_per_run,
    "master_baseline_duration_s": EXPERIMENT1_RUN_TIMING.master_baseline_duration_s,
    "condition_duration_s": EXPERIMENT1_RUN_TIMING.condition_duration_s,
    "transition_duration_s": EXPERIMENT1_RUN_TIMING.transition_duration_s,
    "drill_condition_duration_s": EXPERIMENT1_RUN_TIMING.drill_condition_duration_s,
    "drill_transition_duration_s": EXPERIMENT1_RUN_TIMING.drill_transition_duration_s,
    "drill_master_baseline_duration_s": EXPERIMENT1_RUN_TIMING.drill_master_baseline_duration_s,
}

# (operator) the refresh-settling exclusion window is a FIXED value, not a measured one --
# see the provenance comment beside `refresh_settling_s` in config/study_config.yaml for
# the derivation (50% above the slowest headset-reported settle observed in hardware
# session 1) and the retirement this replaces. A genuinely new decision, not
# derived from an existing design/timing contract constant (unlike FROZEN_DESIGN above),
# so it is its own literal here -- there is nothing else in the codebase to single-source
# it.
FROZEN_REFRESH_SETTLING_S = 1.5

# (operator, recorded) the Pre-run
# quality-limits recording is FIXED at 30 s. It is a frozen configuration value shown as
# static text, not an operator input, and the server alone decides the length (no client
# duration is read). Whether 30 s yields at least ``sync_anchors_min_count`` anchors on the
# real rig is confirmed in the human-present rig session; the value is not changed without a
# new decision.
FROZEN_QUALITY_LIMITS_RECORDING_S = 30

PROVENANCE_SOURCES = frozenset({"diagnostics", "manual", "emulator"})

# the hardware
# `operational_qc_thresholds.source` field's own authoritative legal value -- narrower
# than, and no longer drawn from, the shared PROVENANCE_SOURCES vocabulary above (that
# vocabulary is unchanged for every other field still using it). Explicit rename of
# what this field's old `diagnostics` value already meant in practice ("from an
# attended TV session"). Only this value satisfies
# :func:`operational_qc_threshold_authority` -- see
# OPERATIONAL_QC_THRESHOLD_PLACEHOLDER_SOURCE below for the one other legal value this
# field may hold, which deliberately never satisfies it.
OPERATIONAL_QC_THRESHOLD_SOURCE = "technical_validation"

# The hardware `thresholds` block may also be tagged
# `assumed` -- a same-method PLACEHOLDER set (derived like the `rehearsal` block, never
# from a hardware measurement), explicitly NOT authoritative. Joins
# OPERATIONAL_QC_THRESHOLD_SOURCE as the field's only other legal value
# (OPERATIONAL_QC_THRESHOLD_SOURCES, both enforced by :func:`validate_study_config`);
# :func:`operational_qc_threshold_authority` refuses it unconditionally, the same
# refusal shape already applied to `emulator`/`pending`-tagged values elsewhere in this
# schema (see eeg/routes_pre_run.py's `policy_check` for the plain-English refusal
# line a caller surfaces for it).
OPERATIONAL_QC_THRESHOLD_PLACEHOLDER_SOURCE = "assumed"

OPERATIONAL_QC_THRESHOLD_SOURCES = frozenset(
    {OPERATIONAL_QC_THRESHOLD_SOURCE, OPERATIONAL_QC_THRESHOLD_PLACEHOLDER_SOURCE}
)

class StudyConfigError(ValueError):
    """Raised when the study configuration is absent or malformed.

    The message always names the offending field in plain English -- this is
    what the operator (zero-code policy, CLAUDE.md section 1) sees if
    the file is ever hand-edited into an invalid shape; it is never a bare
    schema-validator stack trace.
    """


def _require_mapping(value: Any, field: str) -> dict:
    if not isinstance(value, Mapping):
        raise StudyConfigError(f"'{field}' must be a mapping")
    return dict(value)


def _require_frozen_field(group: Mapping[str, Any], name: str, expected: Any, group_name: str) -> Any:
    if name not in group:
        raise StudyConfigError(f"'{group_name}.{name}' is missing")
    entry = group[name]
    if not isinstance(entry, Mapping) or set(entry) != {"value", "frozen"}:
        raise StudyConfigError(f"'{group_name}.{name}' must be an object with exactly 'value' and 'frozen'")
    if entry["frozen"] is not True:
        raise StudyConfigError(f"'{group_name}.{name}' must be marked frozen: true")
    value = entry["value"]
    if isinstance(expected, list):
        if list(value) != list(expected):
            raise StudyConfigError(
                f"'{group_name}.{name}' is frozen at {expected!r} and may not be changed"
            )
    elif value != expected:
        raise StudyConfigError(
            f"'{group_name}.{name}' is frozen at {expected!r} and may not be changed"
        )
    return value


def _require_main_planned_run_count(design: Mapping[str, Any]) -> int | None:
    """The optional Main planned Run count (PM pm162): ``design.main_planned_run_count:
    {value: N}``, N an even whole number from 2 to 24 (the read rule). ``None`` when absent (Main plans 24).
    The first Main booking refuses a value below 8 (PM pm247, D-150), so a value below 8 here is never booked.
    Not frozen: the human researcher sets it in this file; the first Main booking records it
    in the study state, and from then on the record is the authority (eeg/run_count.py)."""

    if MAIN_PLANNED_RUN_COUNT_CONFIG_KEY not in design:
        return None
    field = f"design.{MAIN_PLANNED_RUN_COUNT_CONFIG_KEY}"
    entry = design[MAIN_PLANNED_RUN_COUNT_CONFIG_KEY]
    if not isinstance(entry, Mapping) or set(entry) != {"value"}:
        raise StudyConfigError(
            f"'{field}' must be an object with exactly 'value', for example {{value: 24}}"
        )
    try:
        return validate_main_planned_run_count(entry["value"])
    except ValueError as exc:
        raise StudyConfigError(
            f"'{field}' must be an even whole number from 2 to {EXPERIMENT1_DESIGN.formal_run_count} "
            f"(got {entry['value']!r})"
        ) from exc


def _require_approval_line(approvals: Mapping[str, Any], kind: str, *, needs_record_ref: bool) -> dict:
    if kind not in approvals:
        raise StudyConfigError(f"'approvals.{kind}' is missing")
    entry = approvals[kind]
    required = {"approved", "by", "date"} | (
        {"record_ref", "record_digest"} if needs_record_ref else set()
    )
    if not isinstance(entry, Mapping) or set(entry) != required:
        raise StudyConfigError(f"'approvals.{kind}' schema is incomplete")
    if not isinstance(entry["approved"], bool):
        raise StudyConfigError(f"'approvals.{kind}.approved' must be true or false")
    if entry["approved"]:
        if not isinstance(entry["by"], str) or not entry["by"].strip():
            raise StudyConfigError(f"'approvals.{kind}.by' is required once approved")
        if not isinstance(entry["date"], str) or not entry["date"].strip():
            raise StudyConfigError(f"'approvals.{kind}.date' is required once approved")
    else:
        if entry["by"] is not None or entry["date"] is not None:
            raise StudyConfigError(f"'approvals.{kind}' must not carry a signer while unapproved")
    if needs_record_ref:
        if not isinstance(entry["record_ref"], str) or not entry["record_ref"].strip():
            raise StudyConfigError(f"'approvals.{kind}.record_ref' is required")
        # G1: the digest the
        # underlying record carried at the moment this approval line was authored, pinned
        # here so a later edit to the record can be detected by comparing against it --
        # see eeg.investigator_validation._config_backed_approval, which is the reader.
        if not isinstance(entry["record_digest"], str) or not entry["record_digest"].strip():
            raise StudyConfigError(f"'approvals.{kind}.record_digest' is required")
    return dict(entry)


def _require_operational_qc_record(value: Any, *, field: str) -> dict | None:
    """Validate an ``operational_qc_thresholds[.rehearsal].record`` pointer
    (stage 2) -- ``{path, digest}``, both null together
    or both non-empty strings. Does not read the referenced file or
    verify the digest -- see :func:`operational_qc_threshold_authority` for
    that (the "re-run the technical-validation session" gate check) shape
    validation here, live-file verification there.
    """

    if not isinstance(value, Mapping) or set(value) != {"path", "digest"}:
        raise StudyConfigError(f"'{field}' must be an object with exactly 'path' and 'digest'")
    path = value["path"]
    digest = value["digest"]
    if path is None and digest is None:
        return None
    if not isinstance(path, str) or not path.strip():
        raise StudyConfigError(f"'{field}.path' is required once the record is set")
    if not isinstance(digest, str) or not digest.strip():
        raise StudyConfigError(f"'{field}.digest' is required once the record is set")
    return {"path": path, "digest": digest}


def _require_harmonic_amplitudes_uv(raw: Any, field: str) -> list[float]:
    if not isinstance(raw, list) or len(raw) != 3:
        raise StudyConfigError(f"'{field}' must be a list of exactly three amplitudes")
    values: list[float] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or item < 0:
            raise StudyConfigError(f"'{field}' entries must be nonnegative numbers")
        values.append(float(item))
    return values


def _require_positive_number(value: Any, field: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StudyConfigError(f"'{field}' must be a number")
    if allow_zero and value < 0:
        raise StudyConfigError(f"'{field}' must be nonnegative")
    if not allow_zero and value <= 0:
        raise StudyConfigError(f"'{field}' must be positive")
    return float(value)


def _require_emulator_config(value: Any) -> dict:
    """Validate the ``emulator`` block ("the emulator mirrors the rig").

    Emulator-only source/board fidelity parameters and the emulator model
    version, previously hardcoded in ``emulators/openbci.py``. Structurally
    validated exactly like every other section of this document -- a
    malformed value fails closed with a plain-English ``StudyConfigError``
    -- and, because this whole document is what ``eeg.study_config.
    fingerprint`` hashes, any edit here changes the fingerprint an Arm
    freezes, the same as every other section.
    """

    emulator = _require_mapping(value, "emulator")
    if set(emulator) != {
        "model_version", "sample_rates_hz", "mains", "refresh",
    }:
        raise StudyConfigError("'emulator' schema is incomplete")

    model_version = emulator["model_version"]
    if not isinstance(model_version, str) or not model_version.strip():
        raise StudyConfigError("'emulator.model_version' must be a nonempty string")

    rates = _require_mapping(emulator["sample_rates_hz"], "emulator.sample_rates_hz")
    if set(rates) != {"authoritative_hz", "wireless_hz"}:
        raise StudyConfigError("'emulator.sample_rates_hz' schema is incomplete")
    authoritative_hz = _require_positive_number(
        rates["authoritative_hz"], "emulator.sample_rates_hz.authoritative_hz"
    )
    wireless_hz = _require_positive_number(
        rates["wireless_hz"], "emulator.sample_rates_hz.wireless_hz"
    )
    if wireless_hz > authoritative_hz:
        raise StudyConfigError(
            "'emulator.sample_rates_hz.wireless_hz' must not exceed 'authoritative_hz'"
        )

    mains = _require_mapping(emulator["mains"], "emulator.mains")
    if set(mains) != {"harmonic_amplitudes_uv", "drift"}:
        raise StudyConfigError("'emulator.mains' schema is incomplete")
    mains_amplitudes = _require_harmonic_amplitudes_uv(
        mains["harmonic_amplitudes_uv"], "emulator.mains.harmonic_amplitudes_uv"
    )
    drift = _require_mapping(mains["drift"], "emulator.mains.drift")
    if set(drift) != {"enabled", "amplitude_hz", "period_s"}:
        raise StudyConfigError("'emulator.mains.drift' schema is incomplete")
    if not isinstance(drift["enabled"], bool):
        raise StudyConfigError("'emulator.mains.drift.enabled' must be boolean")
    drift_amplitude_hz = _require_positive_number(
        drift["amplitude_hz"], "emulator.mains.drift.amplitude_hz", allow_zero=True
    )
    drift_period_s = _require_positive_number(
        drift["period_s"], "emulator.mains.drift.period_s"
    )

    refresh = _require_mapping(emulator["refresh"], "emulator.refresh")
    if set(refresh) != {"harmonic_amplitudes_uv", "transition"}:
        raise StudyConfigError("'emulator.refresh' schema is incomplete")
    refresh_amplitudes = _require_harmonic_amplitudes_uv(
        refresh["harmonic_amplitudes_uv"], "emulator.refresh.harmonic_amplitudes_uv"
    )
    transition = _require_mapping(refresh["transition"], "emulator.refresh.transition")
    if set(transition) != {"min_settle_s", "max_settle_s", "model"}:
        raise StudyConfigError("'emulator.refresh.transition' schema is incomplete")
    min_settle_s = _require_positive_number(
        transition["min_settle_s"], "emulator.refresh.transition.min_settle_s"
    )
    max_settle_s = _require_positive_number(
        transition["max_settle_s"], "emulator.refresh.transition.max_settle_s"
    )
    if min_settle_s > max_settle_s:
        raise StudyConfigError(
            "'emulator.refresh.transition.min_settle_s' must not exceed 'max_settle_s'"
        )
    if transition["model"] != "linear":
        raise StudyConfigError(
            "'emulator.refresh.transition.model' must be 'linear' -- no other "
            "transition model is implemented"
        )

    return {
        "model_version": model_version,
        "sample_rates_hz": {
            "authoritative_hz": authoritative_hz,
            "wireless_hz": wireless_hz,
        },
        "mains": {
            "harmonic_amplitudes_uv": mains_amplitudes,
            "drift": {
                "enabled": bool(drift["enabled"]),
                "amplitude_hz": drift_amplitude_hz,
                "period_s": drift_period_s,
            },
        },
        "refresh": {
            "harmonic_amplitudes_uv": refresh_amplitudes,
            "transition": {
                "min_settle_s": min_settle_s,
                "max_settle_s": max_settle_s,
                "model": transition["model"],
            },
        },
    }


def validate_study_config(document: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate one parsed study-configuration document.

    Fails closed with a plain-English, field-naming ``StudyConfigError`` on
    any structural problem or on an attempt to change a frozen field's value.
    Returns the validated document (a plain nested-dict copy) on success.
    """

    if not isinstance(document, Mapping):
        raise StudyConfigError("study configuration document is absent or not a mapping")
    value = dict(document)
    if set(value) != REQUIRED_TOP_LEVEL_KEYS:
        missing = sorted(REQUIRED_TOP_LEVEL_KEYS - set(value))
        extra = sorted(set(value) - REQUIRED_TOP_LEVEL_KEYS)
        detail = ", ".join([*(f"missing '{item}'" for item in missing), *(f"unknown '{item}'" for item in extra)])
        raise StudyConfigError(f"study configuration top-level schema is incomplete: {detail}")
    if value["schema_version"] != SCHEMA_VERSION:
        raise StudyConfigError(
            f"'schema_version' must be '{SCHEMA_VERSION}', got {value['schema_version']!r}"
        )

    refresh_settling_s = _require_frozen_field(
        value, "refresh_settling_s", FROZEN_REFRESH_SETTLING_S, "study_config"
    )
    quality_limits_recording_s = _require_frozen_field(
        value, "quality_limits_recording_s", FROZEN_QUALITY_LIMITS_RECORDING_S, "study_config"
    )

    qc = _require_mapping(value["operational_qc_thresholds"], "operational_qc_thresholds")
    if set(qc) != {"source", "record", "thresholds", "rehearsal"}:
        raise StudyConfigError("'operational_qc_thresholds' schema is incomplete")
    if qc["source"] not in OPERATIONAL_QC_THRESHOLD_SOURCES:
        allowed = ", ".join(repr(s) for s in sorted(OPERATIONAL_QC_THRESHOLD_SOURCES))
        raise StudyConfigError(
            f"'operational_qc_thresholds.source' must be one of {allowed}"
        )
    # (stage 2, operator recorded category-1
    # decision resolving the scope note) `evidence_digest`/
    # `authored_by`/`authored_on` are retired -- provenance for the hardware
    # `thresholds` block is now a `{path, digest}` pointer to a durable
    # technical-validation session record living outside this file
    # (see _require_operational_qc_record below). Required and
    # digest-checked whenever `source == "technical_validation"`; both `path`
    # and `digest` must be null together otherwise.
    record = _require_operational_qc_record(qc["record"], field="operational_qc_thresholds.record")
    if qc["source"] == OPERATIONAL_QC_THRESHOLD_SOURCE and record is None:
        raise StudyConfigError(
            "'operational_qc_thresholds.record' is required once source is 'technical_validation'"
        )
    thresholds = _require_mapping(qc["thresholds"], "operational_qc_thresholds.thresholds")
    if set(thresholds) != REQUIRED_THRESHOLD_KEYS:
        missing = sorted(REQUIRED_THRESHOLD_KEYS - set(thresholds))
        extra = sorted(set(thresholds) - REQUIRED_THRESHOLD_KEYS)
        detail = ", ".join([*(f"missing '{item}'" for item in missing), *(f"unknown '{item}'" for item in extra)])
        raise StudyConfigError(f"'operational_qc_thresholds.thresholds' key set is wrong: {detail}")
    for name, raw in thresholds.items():
        if raw is not None and (isinstance(raw, bool) or not isinstance(raw, (int, float))):
            raise StudyConfigError(f"'operational_qc_thresholds.thresholds.{name}' must be numeric or null")

    # Rehearsal-only QC thresholds -- an emulator-only, always-populated
    # sibling of the (still null/hardware) `thresholds` block above. Unlike
    # that block, every value here is required to be a real, present number:
    # there is no "not authored yet" state for the rehearsal set, since it is
    # derived from the emulator's own fixed, already-known characteristics
    # rather than an attended technical-validation session. It carries its
    # own `record` field for schema symmetry with the hardware set -- always
    # null, since a rehearsal set is never `source: technical_validation`.
    rehearsal = _require_mapping(qc["rehearsal"], "operational_qc_thresholds.rehearsal")
    if set(rehearsal) != {"source", "record", "thresholds"}:
        raise StudyConfigError("'operational_qc_thresholds.rehearsal' schema is incomplete")
    if rehearsal["source"] != "emulator":
        raise StudyConfigError("'operational_qc_thresholds.rehearsal.source' must be 'emulator'")
    if _require_operational_qc_record(
        rehearsal["record"], field="operational_qc_thresholds.rehearsal.record"
    ) is not None:
        raise StudyConfigError("'operational_qc_thresholds.rehearsal.record' must be null")
    rehearsal_thresholds = _require_mapping(
        rehearsal["thresholds"], "operational_qc_thresholds.rehearsal.thresholds"
    )
    if set(rehearsal_thresholds) != REQUIRED_THRESHOLD_KEYS:
        missing = sorted(REQUIRED_THRESHOLD_KEYS - set(rehearsal_thresholds))
        extra = sorted(set(rehearsal_thresholds) - REQUIRED_THRESHOLD_KEYS)
        detail = ", ".join([*(f"missing '{item}'" for item in missing), *(f"unknown '{item}'" for item in extra)])
        raise StudyConfigError(
            f"'operational_qc_thresholds.rehearsal.thresholds' key set is wrong: {detail}"
        )
    for name, raw in rehearsal_thresholds.items():
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise StudyConfigError(
                f"'operational_qc_thresholds.rehearsal.thresholds.{name}' must be numeric"
            )
        if raw < 0:
            raise StudyConfigError(
                f"'operational_qc_thresholds.rehearsal.thresholds.{name}' must be nonnegative"
            )
        if name == "sync_anchors_min_count" and not isinstance(raw, int):
            raise StudyConfigError(
                f"'operational_qc_thresholds.rehearsal.thresholds.{name}' must be an integer count"
            )
    if (
        rehearsal_thresholds["effective_sd_rate_min_hz"]
        > rehearsal_thresholds["effective_sd_rate_max_hz"]
    ):
        raise StudyConfigError(
            "'operational_qc_thresholds.rehearsal.thresholds' minimum effective SD rate "
            "must not exceed the maximum effective SD rate"
        )

    phantom_frozen = _require_mapping(
        value["phantom_contact_policy_frozen"], "phantom_contact_policy_frozen"
    )
    if set(phantom_frozen) != set(FROZEN_PHANTOM_CONTACT_POLICY):
        raise StudyConfigError("'phantom_contact_policy_frozen' key set does not match the frozen policy")
    for name, expected in FROZEN_PHANTOM_CONTACT_POLICY.items():
        _require_frozen_field(phantom_frozen, name, expected, "phantom_contact_policy_frozen")

    design = _require_mapping(value["design"], "design")
    if set(design) - {MAIN_PLANNED_RUN_COUNT_CONFIG_KEY} != set(FROZEN_DESIGN):
        raise StudyConfigError("'design' key set does not match the frozen design constants")
    for name, expected in FROZEN_DESIGN.items():
        _require_frozen_field(design, name, expected, "design")
    planned = _require_main_planned_run_count(design)

    approvals = _require_mapping(value["approvals"], "approvals")
    if set(approvals) != {
        "impedance_measurement_method", "phantom_contact_policy", "operational_qc_thresholds",
    }:
        raise StudyConfigError("'approvals' key set is incomplete")
    validated_approvals = {
        "impedance_measurement_method": _require_approval_line(
            approvals, "impedance_measurement_method", needs_record_ref=True
        ),
        "phantom_contact_policy": _require_approval_line(
            approvals, "phantom_contact_policy", needs_record_ref=True
        ),
        "operational_qc_thresholds": _require_approval_line(
            approvals, "operational_qc_thresholds", needs_record_ref=False
        ),
    }

    subject = _require_mapping(value["subject"], "subject")
    if set(subject) != {"kind"}:
        raise StudyConfigError("'subject' schema is incomplete")
    if subject["kind"] != "phantom":
        raise StudyConfigError("'subject.kind' must be 'phantom' -- this study never runs on a human")

    emulator = _require_emulator_config(value["emulator"])

    return {
        "schema_version": value["schema_version"],
        "refresh_settling_s": {"value": refresh_settling_s, "frozen": True},
        "quality_limits_recording_s": {"value": quality_limits_recording_s, "frozen": True},
        "operational_qc_thresholds": {
            "source": qc["source"],
            "record": dict(record) if record is not None else None,
            "thresholds": dict(thresholds),
            "rehearsal": {
                "source": rehearsal["source"],
                "record": None,
                "thresholds": dict(rehearsal_thresholds),
            },
        },
        "phantom_contact_policy_frozen": {
            name: dict(phantom_frozen[name]) for name in FROZEN_PHANTOM_CONTACT_POLICY
        },
        "design": {
            name: {
                "value": (
                    list(design[name]["value"])
                    if isinstance(design[name]["value"], list)
                    else design[name]["value"]
                ),
                "frozen": True,
            }
            for name in FROZEN_DESIGN
        } | (
            # Only when present: an absent key leaves the validated document, and so the
            # fingerprint, byte-identical to before the key existed.
            {MAIN_PLANNED_RUN_COUNT_CONFIG_KEY: {"value": planned}} if planned is not None else {}
        ),
        "approvals": validated_approvals,
        "subject": dict(subject),
        "emulator": emulator,
    }


def load(path: str | Path = ACTIVE_CONFIG_PATH) -> dict[str, Any]:
    """Load and validate the active study configuration from disk.

    Fails closed with :class:`StudyConfigError` (never a bare YAML/parser
    traceback) when the file is missing, is not valid YAML, or fails
    :func:`validate_study_config`.
    """

    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise StudyConfigError(f"study configuration is unavailable at {path}") from exc
    return pickle.loads(_parsed_for_text(path, raw)[0])


#: fix 3 (PM pm385/pm389): the validated document per config file, keyed on the file's exact
#: text. Pure-Python ``yaml.safe_load`` was 79 % of the Pre-run validation worker's CPU and
#: dominated the signing content; the file itself is still read on every call (a few kB), and
#: the parse and validation are reused only when the text is byte-for-byte the same, so an
#: edit is seen at once (a size/mtime/inode key alone can miss a same-size in-place rewrite
#: within one coarse filesystem timestamp tick). Each caller gets its own copy
#: (``pickle.loads``), so no caller can change another's. A file that fails to parse or
#: validate is never kept: the error is raised again on every call, exactly as before.
_PARSED_CACHE: dict[str, tuple[str, bytes, list]] = {}
_PARSED_CACHE_LOCK = threading.Lock()
_PARSED_CACHE_MAX = 16


def _parsed_for_text(path: str | Path, raw: str) -> tuple[bytes, list]:
    """``(pickled validated document, [fingerprint or None])`` for this exact ``raw`` text."""

    cache_key = os.path.abspath(str(path))
    with _PARSED_CACHE_LOCK:
        hit = _PARSED_CACHE.get(cache_key)
        if hit is not None and hit[0] == raw:
            return hit[1], hit[2]
    try:
        document = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise StudyConfigError("study configuration is not valid YAML") from exc
    validated = validate_study_config(document)
    blob = pickle.dumps(validated, protocol=pickle.HIGHEST_PROTOCOL)
    slot: list = [None]
    with _PARSED_CACHE_LOCK:
        if len(_PARSED_CACHE) >= _PARSED_CACHE_MAX and cache_key not in _PARSED_CACHE:
            _PARSED_CACHE.clear()
        _PARSED_CACHE[cache_key] = (raw, blob, slot)
    return blob, slot


def clear_load_cache() -> None:
    """Forget every parsed configuration (tests; never needed for correctness)."""

    with _PARSED_CACHE_LOCK:
        _PARSED_CACHE.clear()


def fixed_refresh_settling_s(config: Mapping[str, Any]) -> float:
    """the fixed refresh-settling exclusion window
    from an already-validated ``config``'s ``refresh_settling_s.value``
    (see :func:`validate_study_config`/:func:`load`). Callers that want the
    live config value -- Arm step 6's fixed-window check and the
    ``approve_fixed_refresh_settling`` route -- read it through this one
    accessor rather than indexing ``config["refresh_settling_s"]["value"]``
    directly at each call site."""

    return float(config["refresh_settling_s"]["value"])


def quality_limits_recording_s(config: Mapping[str, Any]) -> float:
    """the fixed quality-limits recording length (seconds) from an
    already-validated ``config``. The only source the server uses for the
    Pre-run quality-limits capture; no client-supplied duration is read."""

    return float(config["quality_limits_recording_s"]["value"])


def fingerprint(path: str | Path = ACTIVE_CONFIG_PATH) -> str:
    """Return the whole-document canonical fingerprint of the active config.

    This is the same ``canonical_json_sha256`` primitive already used by
    ``eeg/impedance_method_authority.py`` and ``eeg/investigator_validation.py``
    (design doc section d), applied to the *loaded and validated* document --
    comments, key order and formatting-independent, since YAML parsing has
    already discarded all three before canonicalisation runs. Arm freezes this
    value into ``SessionManifest.config_fingerprint``; Resume recomputes it
    and compares by exact hash equality.
    """

    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise StudyConfigError(f"study configuration is unavailable at {path}") from exc
    blob, slot = _parsed_for_text(path, raw)
    if slot[0] is None:
        # Same value as ``canonical_json_sha256(load(path))``, computed once per text.
        slot[0] = canonical_json_sha256(pickle.loads(blob))
    return slot[0]


def load_schema(path: str | Path = SCHEMA_PATH) -> dict[str, Any]:
    """Return the parsed JSON Schema document (structural reference only;
    this loader's own hand-written validation, not the jsonschema library,
    is what actually enforces the shape -- matching every other authority
    module in this codebase, e.g. eeg/impedance_method_authority.py)."""

    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Stage 3 -- the settings screen's write path.
#
# See docs/coordination/STUDY_CONFIG_DESIGN_2026-09-12.md, section (e). The
# settings screen (`static/settings.html`/`.js`, `eeg/routes_settings.py`)
# is the only caller of `apply_edits` below; it writes the parsed
# structure back through `validate_study_config` (never raw text) so a bad
# edit -- including one that names a `frozen: true` field directly, bypassing
# whatever the UI renders -- is caught before it ever touches disk. This is
# the API-layer half of the "tested lock" the design doc's own §(e) note
# describes; see tests/test_study_config.py for the enforcement tests.
# ---------------------------------------------------------------------------

# Every dotted field path a `frozen: true` group carries. Checked BEFORE any
# edit is even attempted, against the field's own declared frozen-ness, not
# against what the UI happened to render -- a crafted write naming one of
# these paths directly is refused here regardless of client intent.
FROZEN_FIELD_PATHS = frozenset(
    {f"phantom_contact_policy_frozen.{name}" for name in FROZEN_PHANTOM_CONTACT_POLICY}
    | {f"design.{name}" for name in FROZEN_DESIGN}
    | {"refresh_settling_s", "quality_limits_recording_s"}
)

# The three approval kinds the settings screen lists (design doc §e/§g; its
# Approve control and the ``approve`` writer behind it were retired, so
# nothing writes them from software; the other two InvestigatorValidationService kinds,
# refresh_settling and technical_validation_set, stay on their existing
# separate panels per §f and are untouched by this module).
APPROVAL_KINDS_SETTINGS_SCREEN = (
    "impedance_measurement_method", "phantom_contact_policy", "operational_qc_thresholds",
)

# who may sign is the lab's procedure, not the software's. Any text of
# 1..SIGNER_NAME_MAX_LENGTH characters is accepted and recorded EXACTLY as typed
# (no stripping, no normalising). Only a blank name is refused; "blank" means
# empty or made up solely of whitespace (str.isspace on every character).
SIGNER_NAME_MAX_LENGTH = 200


def validate_signer_name(name: Any) -> str:
    """Return ``name`` unchanged if it is a valid signer/approver name.

    Raises :class:`ValueError` when it is not text, is blank (empty or
    whitespace only) or is longer than :data:`SIGNER_NAME_MAX_LENGTH`
    characters. The returned value is the very string passed in.
    """

    if not isinstance(name, str):
        raise ValueError("A name is required.")
    if not name or name.isspace():
        raise ValueError("A name is required.")
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate cannot be stored in the UTF-8 JSON/YAML records.
        raise ValueError("The name contains a character that is not valid text (a lone surrogate).") from None
    if len(name) > SIGNER_NAME_MAX_LENGTH:
        raise ValueError(f"The name must be at most {SIGNER_NAME_MAX_LENGTH} characters.")
    return name


_FIELD_NAME_PATTERN = re.compile(r"^'([^']+)'")


def error_field(exc: StudyConfigError) -> str | None:
    """Best-effort extraction of the leading quoted field name from a
    :class:`StudyConfigError` message, e.g. ``"'design.formal_run_count' is
    frozen..."`` -> ``"design.formal_run_count"``. Returns ``None`` when the
    message does not start with a quoted field name (a handful of
    document-level messages do not name one field). The settings screen's
    write endpoint uses this to show "the field and the reason in one plain
    sentence" without re-deriving field names
    the message text a second time.
    """

    match = _FIELD_NAME_PATTERN.match(str(exc))
    return match.group(1) if match else None


def _load_raw_document(path: str | Path) -> dict[str, Any]:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise StudyConfigError(f"study configuration is unavailable at {path}") from exc
    try:
        document = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise StudyConfigError("study configuration is not valid YAML") from exc
    if not isinstance(document, dict):
        raise StudyConfigError("study configuration document is absent or not a mapping")
    return document


_PLAIN_STRING_PATTERN = re.compile(r"^[A-Za-z0-9_./-]+$")
_YAML_UNSAFE_CHARS = re.compile("[\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff\ud800-\udfff]")


def _render_scalar(value: Any, old_token: str) -> str:
    """Render ``value`` as one YAML scalar, echoing the existing token's style
    (``yes``/``no`` vs ``true``/``false``; quoted vs plain) where it has one."""

    if value is None:
        return "null"
    if isinstance(value, bool):
        if old_token in ("yes", "no"):
            return "yes" if value else "no"
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        value = float(value)  # numpy floats repr as np.float64(...)
        for candidate in (repr(value), format(value, "f")):
            if yaml.safe_load(candidate) == value and isinstance(yaml.safe_load(candidate), float):
                return candidate
        raise StudyConfigError(f"cannot render {value!r} as a YAML number")
    if isinstance(value, str):
        was_quoted = old_token[:1] in ('"', "'")
        if (
            not was_quoted
            and _PLAIN_STRING_PATTERN.match(value)
            and yaml.safe_load(value) == value
        ):
            return value
        # A JSON string is a valid YAML double-quoted scalar. json.dumps leaves
        # some characters YAML treats as non-printable or as line breaks (DEL,
        # C1 controls such as U+0085, U+2028/9, BOM, lone surrogates); escape
        # them so any text round-trips exactly.
        return _YAML_UNSAFE_CHARS.sub(
            lambda m: "\\u%04x" % ord(m.group()), json.dumps(value, ensure_ascii=False)
        )
    raise StudyConfigError(f"cannot write a {type(value).__name__} value in place")


def _render_flow_mapping(value: Mapping[str, Any]) -> str:
    parts = []
    for key, item in value.items():
        if not isinstance(item, (str, int, float, bool, type(None))):
            raise StudyConfigError("a flow mapping can only be rewritten with scalar members")
        parts.append(f"{key}: {_render_scalar(item, '')}")
    return "{" + ", ".join(parts) + "}"


def _split_value_token(rest: str) -> tuple[str, str]:
    """Split the text after ``key:`` into (leading space, value token, tail).
    The tail keeps the padding and any inline comment untouched."""

    stripped = rest.lstrip(" ")
    lead = rest[: len(rest) - len(stripped)]
    if not stripped or stripped.startswith("#"):
        return lead, "", stripped
    first = stripped[0]
    if first in ('"', "'"):
        end = 1
        while end < len(stripped):
            if first == '"' and stripped[end] == "\\":
                end += 2
                continue
            if stripped[end] == first:
                if first == "'" and stripped[end + 1 : end + 2] == "'":
                    end += 2
                    continue
                break
            end += 1
        else:
            raise StudyConfigError("unterminated quoted value")
        return lead, stripped[: end + 1], stripped[end + 1 :]
    if first in "{[":
        close = "}" if first == "{" else "]"
        end = stripped.find(close)
        if end < 0:
            raise StudyConfigError("unterminated flow value")
        return lead, stripped[: end + 1], stripped[end + 1 :]
    cut = stripped.find(" #")
    if cut < 0:
        token, tail = stripped.rstrip(), stripped[len(stripped.rstrip()) :]
    else:
        token = stripped[:cut].rstrip()
        tail = stripped[len(token) :]
    return lead, token, tail


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_content(line: str) -> bool:
    body = line.strip()
    return bool(body) and not body.startswith("#")


def _locate_key_line(lines: list[str], start: int, end: int, key: str, field_path: str) -> int:
    child_indent = None
    for i in range(start, end):
        if _is_content(lines[i]):
            child_indent = _indent_of(lines[i])
            break
    if child_indent is None:
        raise StudyConfigError(f"'{field_path}' could not be located in the configuration file")
    pattern = re.compile(r"^ {%d}(?:%s|\"%s\"|'%s') *:(?: |$)" % (
        child_indent, re.escape(key), re.escape(key), re.escape(key)))
    hits = [i for i in range(start, end)
            if _is_content(lines[i]) and _indent_of(lines[i]) == child_indent
            and pattern.match(lines[i].rstrip("\r\n"))]
    if len(hits) != 1:
        raise StudyConfigError(
            f"'{field_path}' matched {len(hits)} lines in the configuration file; "
            "refusing to write (in-place edit must be unambiguous)"
        )
    return hits[0]


def _block_end(lines: list[str], line_no: int) -> int:
    indent = _indent_of(lines[line_no])
    for i in range(line_no + 1, len(lines)):
        if _is_content(lines[i]) and _indent_of(lines[i]) <= indent:
            return i
    return len(lines)


def _patch_leaf(lines: list[str], field_path: str, value: Any, note: str | None = None) -> None:
    parts = _split_field_path(field_path)
    start, end = 0, len(lines)
    line_no = -1
    for depth, part in enumerate(parts):
        line_no = _locate_key_line(lines, start, end, part, field_path)
        if depth < len(parts) - 1:
            start, end = line_no + 1, _block_end(lines, line_no)
    raw = lines[line_no]
    body = raw.rstrip("\r\n")
    newline = raw[len(body):]
    colon = body.index(":", _indent_of(body))
    head, rest = body[: colon + 1], body[colon + 1 :]
    lead, token, tail = _split_value_token(rest)

    if isinstance(value, Mapping):
        if token.startswith("{"):
            rendered = _render_flow_mapping(value)
        elif token == "":
            end_block = _block_end(lines, line_no)
            for sub_key, sub_value in value.items():
                _patch_leaf_in_range(lines, line_no + 1, end_block, parts, sub_key, sub_value, field_path, note)
            return
        else:
            raise StudyConfigError(f"'{field_path}' is a scalar in the file; cannot write a mapping")
    else:
        if token == "" or token.startswith(("{", "[")):
            raise StudyConfigError(
                f"'{field_path}' is not a scalar line in the file; cannot write a scalar in place"
            )
        try:
            existing = yaml.safe_load(token)
        except yaml.YAMLError:
            existing = object()
        if type(existing) is type(value) and existing == value:
            return  # already holds this value: leave the line untouched
        rendered = _render_scalar(value, token)

    if note and tail.lstrip().startswith("#"):
        # the value was rewritten, so the old inline comment (e.g. "ASSUMED --
        # NOT MEASURED") is stale: replace it with where the value came from
        pad = tail[: len(tail) - len(tail.lstrip())]
        lines[line_no] = head + lead + rendered + pad + "# " + note + newline
        return
    # keep the comment column where the original had it, when it still fits
    if tail.lstrip().startswith("#") and len(rendered) <= len(token):
        tail = " " * (len(token) - len(rendered)) + tail
    lines[line_no] = head + lead + rendered + tail + newline


def _patch_leaf_in_range(lines, start, end, parent_parts, key, value, field_path, note=None):
    # a mapping-valued edit over a block mapping: patch each member by its own
    # full path (the member must already exist -- same rule as _set_at_path)
    _patch_leaf(lines, ".".join([*parent_parts, key]), value, note)


def _patch_document_text(raw: str, edits: Mapping[str, Any], note: str | None = None) -> str:
    """Return ``raw`` with only the ``edits`` targets rewritten, in place.

    Every other line is returned byte for byte (comments, quoting, yes/no,
    inline ``{...}`` layout). Fails closed (:class:`StudyConfigError`) if a
    target line cannot be located unambiguously -- never falls back to
    re-dumping the document. This repository's pinned runtime carries no
    comment-preserving YAML library (CLAUDE.md section 8), hence targeted
    text edits.
    """

    lines = raw.splitlines(keepends=True)
    for field_path, value in edits.items():
        _patch_leaf(lines, field_path, value, note)
    return "".join(lines)


def _write_edits_in_place(
    path: str | Path, edits: Mapping[str, Any], intended: Mapping[str, Any], note: str | None = None
) -> None:
    target = Path(path)
    if target.is_symlink():
        # os.replace would swap the link itself for a regular file and
        # silently orphan the real target. Refuse rather than guess.
        raise StudyConfigError(
            f"the study configuration path {target} is a symbolic link; "
            "nothing was written. Point the settings at the real file "
            "(not a link to it) and try again."
        )
    try:
        raw = target.read_bytes().decode("utf-8")
    except OSError as exc:
        raise StudyConfigError(f"study configuration is unavailable at {path}") from exc
    patched = _patch_document_text(raw, edits, note) if note else _patch_document_text(raw, edits)
    try:
        parsed = yaml.safe_load(patched)
    except yaml.YAMLError as exc:
        raise StudyConfigError("in-place edit produced invalid YAML; nothing was written") from exc
    # Canonical-JSON comparison, the same primitive fingerprint uses. It
    # tells bool from int (True != 1) but NOT int from float: RFC 8785 writes
    # 7.0 as 7, so 7 and 7.0 compare equal here.
    try:
        same = canonical_json_sha256(parsed) == canonical_json_sha256(dict(intended))
    except (TypeError, ValueError) as exc:
        raise StudyConfigError("in-place edit could not be verified; nothing was written") from exc
    if not same:
        raise StudyConfigError(
            "in-place edit did not reproduce the intended document; nothing was written"
        )
    validate_study_config(parsed)
    try:
        _atomic_write_bytes(target, patched.encode("utf-8"))
    except OSError as exc:
        # unwritable directory, full disk, etc. -- plain English, and
        # _atomic_write_bytes has already removed its temp file.
        raise StudyConfigError(
            f"could not save the study configuration file {target} "
            f"({exc.strerror or exc.__class__.__name__}); nothing was written and the "
            "existing configuration file is unchanged. Check that the folder is "
            "writable and the disk is not full, then try again."
        ) from exc


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Write via a sibling temp file + fsync + os.replace, keeping the mode."""

    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copymode(target, tmp_name)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(str(target.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _split_field_path(field_path: str) -> list[str]:
    parts = [part for part in str(field_path).split(".")]
    if not parts or any(not part for part in parts):
        raise StudyConfigError(f"'{field_path}' is not a valid field path")
    return parts


def _set_at_path(document: dict, field_path: str, value: Any) -> None:
    parts = _split_field_path(field_path)
    node: Any = document
    for part in parts[:-1]:
        if not isinstance(node, Mapping) or part not in node:
            raise StudyConfigError(f"'{field_path}' does not name an existing configuration field")
        node = node[part]
    last = parts[-1]
    if not isinstance(node, Mapping) or last not in node:
        raise StudyConfigError(f"'{field_path}' does not name an existing configuration field")
    node[last] = value


_COUNT_KEYS = ("sync_anchors_min_count",)


def _normalise_count_edits(edits: Mapping[str, Any]) -> dict[str, Any]:
    """Counts are written as integers (``26``, never ``26.0``): an integral
    float for a count key is converted, wherever it sits in the edit."""

    def fix(key: str, value: Any) -> Any:
        if key in _COUNT_KEYS and isinstance(value, float) and not isinstance(value, bool) \
                and math.isfinite(value) and value == int(value):
            return int(value)
        if isinstance(value, Mapping):
            return {k: fix(k, v) for k, v in value.items()}
        return value

    return {path: fix(path.rsplit(".", 1)[-1], value) for path, value in edits.items()}


def _provenance_note(edits: Mapping[str, Any]) -> str | None:
    """Short inline-comment text naming the source record, when the edit set
    carries one (the quality-limits press): record id, digest prefix, date."""

    record = edits.get("operational_qc_thresholds.record")
    if not isinstance(record, Mapping) or not record.get("path"):
        return None
    record_id = Path(str(record["path"])).name
    digest = str(record.get("digest") or "")
    short = digest[: len("sha256:") + 12] if digest else "no digest"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return f"measured; record {record_id} ({short}), written {today}"


def apply_edits(
    edits: Mapping[str, Any],
    path: str | Path = ACTIVE_CONFIG_PATH,
    *,
    _quality_limits_press: bool = False,
) -> dict[str, Any]:
    """Apply one or more field edits to the on-disk study configuration.

    ``edits`` maps a dotted field path (e.g.
    ``"operational_qc_thresholds.thresholds.minimum_effective_sd_rate"``) to
    its new value. Every edit is validated through :func:`validate_study_config`
    -- the same function :func:`load` uses at startup -- before anything is
    written to disk; on any violation this raises :class:`StudyConfigError`
    naming the offending field and the on-disk file is left untouched.

    Refused unconditionally, before validation is even attempted:

    - any path under :data:`FROZEN_FIELD_PATHS` (the tested lock's API-layer
      half, design doc §e) -- refused regardless of what the client sent,
      independent of whatever the settings screen's own UI renders;
    - any path under ``approvals.`` -- no software path writes an approval
      line from this module (the former ``approve`` writer was deleted before
      the freeze); approval lines are set by hand in the file by the human
      researcher and confirmed by the Protocol-page signature, never written
      as a side effect of a plain field edit.

    Returns the freshly re-loaded, re-validated document on success (the
    brief's "then re-validates" step) -- read back from the file that was
    just written, not the in-memory working copy, so a caller sees exactly
    what the next load (Arm, a Gate, this same endpoint) will see.
    """

    # Main test mode (pm160): config/study_config.yaml is anchored to the repository,
    # not the test root, so it is never written in test mode.
    main_test_mode.refuse_repository_write("config/study_config.yaml")
    if not edits:
        raise StudyConfigError("no edits were supplied")
    for field_path in edits:
        if field_path in FROZEN_FIELD_PATHS:
            raise StudyConfigError(
                f"'{field_path}' is frozen and cannot be changed from this screen"
            )
        if field_path == "approvals" or field_path.startswith("approvals."):
            raise StudyConfigError(
                f"'{field_path}' is an approval line: it cannot be changed from this "
                "screen; it is confirmed by the Protocol-page signature. Stop here and "
                "note the time; everything recorded so far is kept."
            )
        if not _quality_limits_press and (
            field_path in (
            "operational_qc_thresholds",
            "operational_qc_thresholds.source",
            "operational_qc_thresholds.record",
        ) or field_path.startswith("operational_qc_thresholds.record.")):
            raise StudyConfigError(
                f"'{field_path}' is written only by the Set recording-quality limits press on Preparation (step 3)"
            )

    edits = _normalise_count_edits(edits)
    note = _provenance_note(edits)
    document = _load_raw_document(path)
    working = copy.deepcopy(document)
    for field_path, value in edits.items():
        _set_at_path(working, field_path, value)

    # Validate the FULL document (never just the touched fields) through the
    # same loader path startup uses -- a structurally-sound-looking edit that
    # breaks a cross-field invariant elsewhere in the document is caught here.
    validate_study_config(working)

    _write_edits_in_place(path, edits, working, note)
    return load(path)


def operational_qc_threshold_authority(
    config: Mapping[str, Any], *, eeg_source: str | None = None,
    live_identity: Mapping[str, Any] | None = None,
) -> dict | None:
    """Gate 6 threshold-authority read -- reads ``config/study_config.yaml``'s
    ``operational_qc_thresholds`` block from an already-loaded, already-
    validated study-configuration document and nothing else.

    (stage 2, operator recorded category-1
    decision resolving the scope note) this function's own success
    condition now includes the ``record`` fingerprint check
    (:func:`_operational_qc_record_check`) -- the ``evidence_digest``/
    ``authored_by``/``authored_on`` provenance triple added is
    retired in favour of the ``{path, digest}`` pointer to a durable
    technical-validation session record.

    (AUD15-03 closure, ``codex-independent-audit/
    AUDIT_2026-09-15_CONFIG_ARM_HARDWARE.md``) the record fingerprint check
    now also opens and validates the referenced record's own CONTENT --
    schema, source, status and device identity -- via
    :func:`eeg.operational_qc.qc_record.validate_qc_threshold_record`, not
    only its digest. ``eeg_source`` (``"hardware"`` or ``"emulator"``, the
    same value Gate 3/Gate 6's own callers already compute) lets this
    function refuse a record whose own declared ``source`` field does not
    match what the live setup's device category actually is -- an
    emulator-derived record can never satisfy a hardware session's
    authority, and vice versa, regardless of what the outer YAML label
    says.

    ** (Opus):** the
    ``eeg_source`` check above only compares the record's *declared*
    ``source`` string against the live device category -- it does nothing
    to stop a record whose ``source`` field has itself been relabelled
    ``technical_validation`` inside the record file (digest recomputed to
    match) while its own ``device_identity.board_identity`` still reads
    ``emulator:...``. ``live_identity`` -- a
    :data:`eeg.operational_qc.qc_record.DEVICE_IDENTITY_FIELDS` mapping of
    what the live setup's board/Quest/firmware/commit/rate/channel facts
    actually are right now (see
    :func:`eeg.operational_qc.qc_record.live_device_identity`) -- is now
    threaded through to :func:`~eeg.operational_qc.qc_record.
    validate_qc_threshold_record`'s own ``live_identity`` comparison, so a
    record's *device identity*, not only its declared ``source`` label, is
    checked against the live setup. A caller with no live identity to
    compare (``live_identity=None``, the default) gets the declared-source
    check alone, unchanged from before this.

    Returns ``None`` -- Gate 6's "absent" state -- whenever ``source`` is not
    exactly ``OPERATIONAL_QC_THRESHOLD_SOURCE`` (``"technical_validation"``),
    the ``record`` pointer is missing, its digest no longer matches the live
    file it names, that file's own content is unsuitable (AUD15-03), its
    declared ``source`` or its ``device_identity`` (when ``live_identity``
    is supplied) does not match the live setup, its own ``thresholds`` do
    not match the fifteen configured raw values (rows 1-15 of the sixteen quality limits)
    this config file itself carries
    (a record can no longer be satisfied by ANY live
    threshold set, including one an operator has since edited to something
    the record never measured), or any individual hardware threshold value
    is still null. **No relaxation**: nothing in this codebase writes a
    ``technical_validation``-sourced ``record`` here yet -- it is authored
    by the operator, from an attended technical-validation session
    and only then.

    Returns a small summary dict on success (the reference, not the whole
    document) ``{"source", "record"}``. Callers
    needing the actual threshold values read
    ``config["operational_qc_thresholds"]["thresholds"]`` directly, or build
    the fixed-direction/unit evaluated set via
    :func:`eeg.operational_qc.thresholds.build_threshold_set` -- this
    function only answers "is a real, authored hardware threshold set on
    record".
    """

    qc = config.get("operational_qc_thresholds") if isinstance(config, Mapping) else None
    if not isinstance(qc, Mapping) or qc.get("source") != OPERATIONAL_QC_THRESHOLD_SOURCE:
        return None
    ok, _reason = _operational_qc_record_check(
        config, eeg_source=eeg_source, live_identity=live_identity,
    )
    if not ok:
        return None
    thresholds = qc.get("thresholds")
    if not isinstance(thresholds, Mapping) or any(value is None for value in thresholds.values()):
        return None
    return {
        "source": qc.get("source"),
        "record": dict(qc["record"]) if qc.get("record") is not None else None,
    }


# A durable, authored `technical_validation` record stays valid evidence
# regardless of what the EEG device source happens to be at the moment
# Gate 3/Gate 6/Main-attempt admission is re-checked (measuring hardware
# once does not un-measure it just because the board is off right now) --
# so this asymmetric rule only ever refuses in ONE direction: an
# EMULATOR-derived record can never satisfy a live HARDWARE session's
# authority (AUD15-03(c) "an emulator sample must yield source: emulator"
# and that tag must never be laundered into hardware evidence). It never
# refuses a `technical_validation` record just because the live source is
# currently emulator -- that combination is unusual, not unsafe, and
# pre-existing tests rely on an authored
# record satisfying Gate 6 independent of momentary connection state.
_EEG_SOURCES_REQUIRING_TECHNICAL_VALIDATION = frozenset({"hardware"})


def _operational_qc_record_check(
    config: Mapping[str, Any] | None, *, eeg_source: str | None = None,
    live_identity: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """(stage 2) ``technical_validation`` requires a
    valid ``record`` pointer whose digest matches the live file it names --
    the record fingerprint guard.

    (AUD15-03 closure) now also validates the referenced
    record's own content (schema/source/status/device identity/thresholds/
    derivations shape) via
    :func:`eeg.operational_qc.qc_record.validate_qc_threshold_record`, and,
    when ``eeg_source`` is supplied, refuses a record whose own declared
    ``source`` field does not match what that live setup is entitled to
    accept (see :data:`_EEG_SOURCES_REQUIRING_TECHNICAL_VALIDATION`). This
    is the ONE validator used identically at Gate 3 (via
    :func:`operational_qc_threshold_record_refusal`), Gate 6 (via
    :func:`operational_qc_threshold_authority`) and Main-attempt admission
    (``eeg.acquisition.main_experiment``'s ``MainExperimentAuthority.status``
    calls ``operational_qc_threshold_authority`` with the same
    ``eeg_source``) -- all three route through this one function.

    ** (Opus):** relabelling
    an emulator-derived record's own ``source`` field to
    ``technical_validation`` and recomputing its digest previously cleared
    every check above -- the ``eeg_source`` comparison only ever looked at
    the record's *declared* ``source`` string, never at whether the
    record's own ``device_identity`` (``board_identity`` etc.) actually
    matches the live setup. ``live_identity`` is now threaded through to
    :func:`~eeg.operational_qc.qc_record.validate_qc_threshold_record`,
    which refuses the record outright when any live-identity field it was
    given disagrees with the record's own ``device_identity`` -- a forged
    ``source`` label can no longer paper over a real device-identity
    mismatch.

    ** (same):** the fifteen configured threshold VALUES (rows 1-15 of 16) this
    config file's own ``operational_qc_thresholds.thresholds`` block
    actually puts into force are now compared against the record's own
    ``thresholds`` -- an operator (or an attacker with config-write access)
    can no longer point a valid, correctly-identified record at an
    arbitrary live threshold set the record never measured. A mismatch on
    even one of the fifteen configured keys refuses the whole record.

    Returns ``(True, None)`` when the requirement does not apply (``source``
    is not ``"technical_validation"``) or is satisfied; otherwise ``(False,
    <plain-English reason>)`` -- the reason is what
    :func:`eeg.routes_pre_run`'s Gate 3 surfaces to the operator instead of
    the generic "absent" message.
    """

    qc = config.get("operational_qc_thresholds") if isinstance(config, Mapping) else None
    if not isinstance(qc, Mapping):
        return False, None
    # `source` must be the one authoritative value -- a
    # placeholder (`assumed`) threshold set never satisfies this authority,
    # regardless of what its other fields hold.
    if qc.get("source") != OPERATIONAL_QC_THRESHOLD_SOURCE:
        return True, None
    record = qc.get("record")
    if not isinstance(record, Mapping) or not record.get("path") or not record.get("digest"):
        return False, (
            "Operational QC threshold record is missing — re-run the "
            "technical-validation session."
        )
    try:
        raw = json.loads((REPO_ROOT / str(record["path"])).read_text(encoding="utf-8"))
        live_digest = canonical_json_sha256(raw)
    except (OSError, json.JSONDecodeError):
        return False, (
            "Operational QC threshold record does not match its recorded "
            "fingerprint — re-run the technical-validation session."
        )
    if live_digest != record["digest"]:
        return False, (
            "Operational QC threshold record does not match its recorded "
            "fingerprint — re-run the technical-validation session."
        )
    #  (Opus) when a
    # caller DOES supply a live_identity snapshot (all five real route
    # call sites now do, post-fix) but that snapshot's own
    # ``board_identity`` is ``None`` (an unavailable/all-None live
    # snapshot -- for example queried before the board has been opened),
    # ``validate_qc_threshold_record``'s per-field comparison loop treats
    # a ``None`` live value as "nothing to compare" and skips it, which
    # let a hardware session's record through with NO device-identity
    # comparison at all. When ``eeg_source`` is ``"hardware"`` AND a
    # live_identity snapshot was supplied but its board_identity is
    # unknown, that is refused outright rather than silently skipped. A
    # caller that passes no live_identity at all (``None``, the
    # pre-existing "declared-source check only" contract documented on
    # :func:`eeg.operational_qc.qc_record.validate_qc_threshold_record`)
    # is unaffected by this guard -- only an actually-supplied-but-empty
    # snapshot triggers it.
    if (
        eeg_source is not None
        and str(eeg_source).lower() in _EEG_SOURCES_REQUIRING_TECHNICAL_VALIDATION
        and live_identity is not None
        and live_identity.get("board_identity") is None
    ):
        return False, (
            "Live EEG board identity is unavailable — a hardware session's "
            "operational QC threshold record cannot be verified against an "
            "unknown device identity. Re-run the technical-validation "
            "session with the device actually connected."
        )
    # AUD15-03: the digest matching is NOT proof the referenced file's own
    # content is suitable evidence -- open it and validate its schema,
    # source, status, device identity and threshold/derivation shape.
    from eeg.operational_qc.qc_record import validate_qc_threshold_record

    content_ok, content_reason = validate_qc_threshold_record(
        raw, live_identity=live_identity, repo_root=REPO_ROOT,
    )
    if not content_ok:
        # PM pm106 (2026-11-23): the operator's fix for an unsuitable record
        # (for example one made on an earlier software runtime) is the press
        # that writes a new one -- name that press, not a "technical-validation
        # session". Wording only: the refusal itself is unchanged.
        return False, (
            "Operational QC threshold record content is unsuitable — "
            f"{content_reason} — press Record and calculate limits "
            "(Preparation, step 3)."
        )
    if (
        eeg_source is not None
        and str(eeg_source).lower() in _EEG_SOURCES_REQUIRING_TECHNICAL_VALIDATION
        and raw.get("source") != "technical_validation"
    ):
        return False, (
            "Operational QC threshold record's own source "
            f"({raw.get('source')!r}) cannot satisfy a hardware EEG "
            "session's authority — re-run the technical-validation "
            "session with the device actually connected."
        )
    # the record's own content being suitable is not proof
    # that the fifteen configured VALUES (rows 1-15 of 16) actually in force in this config file are the
    # ones the record measured -- compare them directly.
    live_thresholds = qc.get("thresholds")
    record_thresholds = raw.get("thresholds")
    if (
        not isinstance(live_thresholds, Mapping)
        or not isinstance(record_thresholds, Mapping)
        or set(live_thresholds) != set(REQUIRED_THRESHOLDS)
        or any(
            live_thresholds.get(name) != record_thresholds.get(name)
            for name in REQUIRED_THRESHOLDS
        )
    ):
        return False, (
            "Operational QC threshold values in config/study_config.yaml "
            "do not match the values in their own referenced record — "
            "re-run the technical-validation session."
        )
    return True, None


def operational_qc_threshold_record_refusal(
    config: Mapping[str, Any] | None, *, eeg_source: str | None = None,
    live_identity: Mapping[str, Any] | None = None,
) -> str | None:
    """The plain-English reason :func:`operational_qc_threshold_authority`
    refused a ``source: technical_validation`` record specifically because
    its digest, content or device identity does not clear
    :func:`_operational_qc_record_check` (or the record is missing) --
    ``None`` in every other case, including "not technical_validation at
    all" (that refusal already has its own, different, plain-English line at
    the caller -- see ``eeg/routes_pre_run.py``'s ``policy_check``).

    ``live_identity`` is passed straight through to
    :func:`_operational_qc_record_check`; see that function's own
    docstring."""

    if not isinstance(config, Mapping):
        return None
    qc = config.get("operational_qc_thresholds")
    if not isinstance(qc, Mapping) or qc.get("source") != OPERATIONAL_QC_THRESHOLD_SOURCE:
        return None
    _ok, reason = _operational_qc_record_check(
        config, eeg_source=eeg_source, live_identity=live_identity,
    )
    return reason


__all__ = [
    "ACTIVE_CONFIG_PATH", "APPROVAL_KINDS_SETTINGS_SCREEN", "SIGNER_NAME_MAX_LENGTH", "validate_signer_name",
    "FROZEN_DESIGN",
    "FROZEN_FIELD_PATHS", "FROZEN_REFRESH_SETTLING_S", "fixed_refresh_settling_s",
    "FROZEN_QUALITY_LIMITS_RECORDING_S", "quality_limits_recording_s",
    "FROZEN_PHANTOM_CONTACT_POLICY",
    "OPERATIONAL_QC_THRESHOLD_SOURCE",
    "OPERATIONAL_QC_THRESHOLD_PLACEHOLDER_SOURCE", "OPERATIONAL_QC_THRESHOLD_SOURCES",
    "PROVENANCE_SOURCES",
    "REQUIRED_THRESHOLD_KEYS", "REQUIRED_TOP_LEVEL_KEYS", "SCHEMA_PATH",
    "SCHEMA_VERSION", "StudyConfigError", "apply_edits",
    "error_field",
    "fingerprint", "load", "load_schema", "operational_qc_threshold_authority",
    "operational_qc_threshold_record_refusal",
    "validate_study_config",
]
