"""Fixed direction/unit knowledge for operational QC thresholds.

stage 2 (operator recorded category-1
decision resolving the scope note) **direction and unit are
fixed knowledge built into this evaluator, not data.** ``config/
study_config.yaml`` carries only the fifteen configured raw numbers (of the sixteen
quality limits; the sixteenth, :data:`DISPLAY_RATE_LIMIT_KEY`, is written by the limits
press into the signed quality-limits record only, decision of 2026-11-29) per threshold set
(``hardware``/``rehearsal``), each key already named to state its own unit
and direction (``<measure>_max_<unit>`` / ``<measure>_min_<unit>``).
:data:`THRESHOLD_TABLE` below is this evaluator's own constant pairing of
each key to ``{unit, comparison}`` -- tested (``tests/test_study_config.py``,
key-set bijection against the schema
``tests/test_operational_qc_thresholds_table.py``, direction/unit content
pinned per key) against the exact key set the config file's schema requires,
never re-derived from a value's name at read time the way the deleted
``eeg.investigator_validation.approve_operational_qc``
used to (``"ge" if name.startswith("minimum_") else "le"``).

This supersedes the old investigator-approved authority-document contract
(``experiment1_operational_qc_thresholds.v1``) an arbitrary
investigator-supplied ``{value, unit, comparison}`` triple per key, frozen
via ``InvestigatorValidationService.approve_operational_qc`` -- deleted in
the same PR as this module (see ``eeg/investigator_validation.py``'s
disposition note and ``eeg/acquisition/main_experiment.py``'s
``_attempt_authority_snapshot``, which now calls :func:`build_threshold_set`
against the live config file instead of reading that stored approval).
:func:`validate_operational_threshold_authority` keeps its name (still
called from ``eeg/operational_qc/main_run.py`` and other pre-existing call
sites) but now validates the NEW bare shape this module builds -- a
``{schema_version, source, config_fingerprint, record, thresholds,
authority_digest}`` object -- not the old investigator-document shape.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from eeg.contracts.canonical_json import canonical_json_sha256


# name -> {unit, comparison}. `comparison` is `ge`/`le`: a `_min_` name means
# the observed value must be >= the floor; a `_max_` name means the observed
# value must be <= the ceiling. This is the ONLY place this knowledge lives
# -- config/study_config.yaml never carries a comparison or unit field of its
# own for any of these fifteen configured keys (rows 1-15 of the sixteen quality limits); the key's own name states both, and this
# table is what actually enforces that statement.
THRESHOLD_TABLE: dict[str, dict[str, str]] = {
    "sync_anchors_min_count": {"unit": "count", "comparison": "ge"},
    "anchor_temporal_span_min_s": {"unit": "seconds", "comparison": "ge"},
    "effective_sd_rate_min_hz": {"unit": "hertz", "comparison": "ge"},
    "effective_sd_rate_max_hz": {"unit": "hertz", "comparison": "le"},
    "absolute_drift_max_ppm": {"unit": "ppm", "comparison": "le"},
    "residual_rms_max_s": {"unit": "seconds", "comparison": "le"},
    "median_absolute_residual_max_s": {"unit": "seconds", "comparison": "le"},
    "p95_absolute_residual_max_s": {"unit": "seconds", "comparison": "le"},
    "absolute_residual_max_s": {"unit": "seconds", "comparison": "le"},
    "changed_rate_boundary_timeout_max_s": {"unit": "seconds", "comparison": "le"},
    "same_rate_boundary_timeout_max_s": {"unit": "seconds", "comparison": "le"},
    "adb_verification_timeout_max_s": {"unit": "seconds", "comparison": "le"},
    "screenshot_timeout_max_s": {"unit": "seconds", "comparison": "le"},
    "marker_timestamp_readiness_timeout_max_s": {"unit": "seconds", "comparison": "le"},
    "post_restoration_settling_interval_min_s": {"unit": "seconds", "comparison": "ge"},
}

# {name: unit} -- kept for callers that only need the key set/unit
# (eeg.study_config's schema key-set check, single-sourced from here exactly
# as before this PR). Same shape the old REQUIRED_THRESHOLDS carried.
REQUIRED_THRESHOLDS = {name: entry["unit"] for name, entry in THRESHOLD_TABLE.items()}

#: pm262 (the human researcher): the headset's departure from its declared display rate is
#: the SIXTEENTH quality limit. Decision of 2026-11-29 ("Put it in signed record"): its value
#: is held in the SIGNED quality-limits record (``eeg.operational_qc.qc_record``, key
#: ``display_rate_limit``), written by the limits press like the other fifteen and validated
#: on load. The press copies it from the committed declared display-rate record's
#: ``refusal_limit_hz`` (never a hand-typed number); the declared record keeps the rates. It
#: is not a config number, so the fifteen configured keys above and the config file keep
#: their exact key set; the config file pins the record's digest, which covers the limit. A
#: Main attempt freezes it into its threshold set (:func:`build_threshold_set`
#: ``display_rate_limit_hz``) and ``main_run`` judges the Run with that frozen value.
#: Observed value: the largest |Run-mean board-clock rate - declared rate| over the
#: conditions; exactly the limit passes (pm261).
DISPLAY_RATE_LIMIT_KEY = "display_rate_departure_max_hz"
DISPLAY_RATE_LIMIT_SOURCE = "signed_quality_limits_record.display_rate_limit"
DISPLAY_RATE_LIMIT_UNIT = "hertz"
DISPLAY_RATE_LIMIT_COMPARISON = "le"
#: The ceiling on the limit: the declared record schema's own (``eeg.analysis.declared_rates.
#: REFUSAL_LIMIT_MAX_HZ``, pm256 answer 3). Restated, not imported: importing the
#: ``eeg.analysis`` package here (``eeg.study_config`` imports this module) would pull the whole
#: analysis service into every config read; a test pins the two equal.
DISPLAY_RATE_LIMIT_MAX_HZ = 0.16
#: The operator's fix whenever the signed limit is absent or unusable.
DISPLAY_RATE_LIMIT_PRESS_AGAIN = "Press Record and calculate limits again (Preparation, step 3)."
#: The sixteen quality limits in row order: rows 1-15 from the threshold set, row 16 above.
QUALITY_LIMITS: dict[str, dict[str, str]] = {
    **{
        name: {**entry, "source": "operational_qc_threshold_set"}
        for name, entry in THRESHOLD_TABLE.items()
    },
    DISPLAY_RATE_LIMIT_KEY: {
        "unit": DISPLAY_RATE_LIMIT_UNIT, "comparison": DISPLAY_RATE_LIMIT_COMPARISON,
        "source": DISPLAY_RATE_LIMIT_SOURCE,
    },
}
QUALITY_LIMIT_COUNT = len(QUALITY_LIMITS)


def display_rate_limit_refusal(value: Any) -> str | None:
    """The one value rule for the sixteenth quality limit (signed record, frozen set, press).

    ``None`` when ``value`` is a finite number above 0 Hz and at most
    :data:`DISPLAY_RATE_LIMIT_MAX_HZ` (0.16 Hz, the declared record schema's own ceiling);
    otherwise a plain-English reason that names the fix."""

    if value is None:
        return (
            "The signed quality-limits record has no display-rate limit (the sixteenth quality "
            "limit): it was made before that limit was kept in the signed record. "
            + DISPLAY_RATE_LIMIT_PRESS_AGAIN
        )
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return (
            "The display-rate limit (the sixteenth quality limit) in the signed quality-limits "
            f"record is not a number ({value!r}). " + DISPLAY_RATE_LIMIT_PRESS_AGAIN
        )
    if not 0.0 < float(value) <= DISPLAY_RATE_LIMIT_MAX_HZ:
        return (
            "The display-rate limit (the sixteenth quality limit) in the signed quality-limits "
            f"record is {float(value):g} Hz; it must be above 0 Hz and at most "
            f"{DISPLAY_RATE_LIMIT_MAX_HZ:g} Hz. " + DISPLAY_RATE_LIMIT_PRESS_AGAIN
        )
    return None


def _validate_display_rate_limit_entry(item: Any) -> None:
    if not isinstance(item, dict) or set(item) != {"value", "unit", "comparison"}:
        raise ThresholdAuthorityError(f"Malformed threshold: {DISPLAY_RATE_LIMIT_KEY}")
    refusal = display_rate_limit_refusal(item["value"])
    if refusal is not None:
        raise ThresholdAuthorityError(refusal)
    if item["unit"] != DISPLAY_RATE_LIMIT_UNIT:
        raise ThresholdAuthorityError(f"Threshold {DISPLAY_RATE_LIMIT_KEY} must use {DISPLAY_RATE_LIMIT_UNIT}")
    if item["comparison"] != DISPLAY_RATE_LIMIT_COMPARISON:
        raise ThresholdAuthorityError(
            f"Threshold {DISPLAY_RATE_LIMIT_KEY} has a comparison inconsistent with its fixed direction"
        )


def signed_display_rate_limit(authority: Mapping[str, Any] | None) -> dict | None:
    """The frozen set's sixteenth entry (``{value, unit, comparison}``), or ``None`` when the
    set was built from a record made before the limit was kept in the signed record. Call
    only on a set :func:`validate_operational_threshold_authority` accepted."""

    thresholds = (authority or {}).get("thresholds") if isinstance(authority, Mapping) else None
    entry = thresholds.get(DISPLAY_RATE_LIMIT_KEY) if isinstance(thresholds, Mapping) else None
    return dict(entry) if isinstance(entry, Mapping) else None

SCHEMA_VERSION = "experiment1_operational_qc_threshold_set.v1"
TEST_ONLY_SCHEMA_VERSION = "experiment1_test_only_operational_qc_threshold_set.v1"
_VALID_SOURCES = frozenset({"hardware", "rehearsal"})


class ThresholdAuthorityError(ValueError):
    pass


def _validate_raw_value(name: str, value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ThresholdAuthorityError(f"Threshold {name} must be finite numeric")
    if value < 0:
        raise ThresholdAuthorityError(f"Threshold {name} must be nonnegative")
    if name == "sync_anchors_min_count" and not isinstance(value, int):
        raise ThresholdAuthorityError(f"Threshold {name} must be an integer count")


def build_threshold_set(
    raw_thresholds: Mapping[str, Any],
    *,
    source: str,
    config_fingerprint: str | None,
    record: Mapping[str, Any] | None = None,
    schema_version: str = SCHEMA_VERSION,
    display_rate_limit_hz: Any = None,
) -> dict:
    """Combine one config-file threshold set's fifteen configured raw numbers with this
    module's own constant :data:`THRESHOLD_TABLE` into one frozen,
    self-digested threshold set. This is the evaluator half of stage
    2's "read the file and its own constant table" design -- the only place
    a raw config number becomes a ``{value, unit, comparison}`` triple.

    ``eeg.acquisition.main_experiment.MainExperimentAuthority.
    _attempt_authority_snapshot`` calls this against the live config file
    (mirroring how it already freezes ``config_fingerprint`` via
    ``eeg.study_config.fingerprint``), replacing the deleted legacy
    snapshot builder that read an investigator-approved authority document.

    ``display_rate_limit_hz`` (decision of 2026-11-29): the sixteenth quality limit as the
    signed quality-limits record holds it. When given it is validated
    (:func:`display_rate_limit_refusal`) and frozen as the sixteenth entry; when omitted the
    set is exactly the fifteen-entry set this function built before (byte-identical).
    """

    if source not in _VALID_SOURCES:
        raise ThresholdAuthorityError("Threshold set source must be 'hardware' or 'rehearsal'")
    if not isinstance(raw_thresholds, Mapping) or set(raw_thresholds) != set(THRESHOLD_TABLE):
        missing = sorted(set(THRESHOLD_TABLE) - set(raw_thresholds)) if isinstance(raw_thresholds, Mapping) else sorted(THRESHOLD_TABLE)
        extra = sorted(set(raw_thresholds) - set(THRESHOLD_TABLE)) if isinstance(raw_thresholds, Mapping) else []
        detail = ", ".join([*(f"missing '{k}'" for k in missing), *(f"unknown '{k}'" for k in extra)])
        raise ThresholdAuthorityError(f"Operational QC threshold set key mismatch: {detail}")
    thresholds: dict[str, dict] = {}
    for name, entry in THRESHOLD_TABLE.items():
        value = raw_thresholds[name]
        _validate_raw_value(name, value)
        thresholds[name] = {"value": value, "unit": entry["unit"], "comparison": entry["comparison"]}
    if thresholds["effective_sd_rate_min_hz"]["value"] > thresholds["effective_sd_rate_max_hz"]["value"]:
        raise ThresholdAuthorityError(
            "Threshold minimum effective SD rate must not exceed maximum effective SD rate"
        )
    if display_rate_limit_hz is not None:
        refusal = display_rate_limit_refusal(display_rate_limit_hz)
        if refusal is not None:
            raise ThresholdAuthorityError(refusal)
        thresholds[DISPLAY_RATE_LIMIT_KEY] = {
            "value": display_rate_limit_hz,
            "unit": DISPLAY_RATE_LIMIT_UNIT,
            "comparison": DISPLAY_RATE_LIMIT_COMPARISON,
        }
    unsigned = {
        "schema_version": schema_version,
        "source": source,
        "config_fingerprint": config_fingerprint,
        "record": dict(record) if record is not None else None,
        "thresholds": thresholds,
    }
    return {**unsigned, "authority_digest": canonical_json_sha256(unsigned)}


def validate_operational_threshold_authority(
    authority: dict,
    *,
    allow_test_only: bool = False,
    isolated_test: bool = False,
) -> dict:
    """Validate an already-built threshold set (:func:`build_threshold_set`'s
    own output, or an equivalent frozen/reloaded copy) against this module's
    fixed :data:`THRESHOLD_TABLE`. Raises :class:`ThresholdAuthorityError` on
    any shape, key-set, unit/comparison or digest mismatch; never re-derives
    direction or unit from a value's name -- that knowledge lives only in
    :data:`THRESHOLD_TABLE`.
    """

    if not isinstance(authority, dict):
        raise ThresholdAuthorityError("Operational QC threshold set is absent")
    schema = authority.get("schema_version")
    test_only = schema == TEST_ONLY_SCHEMA_VERSION
    if schema not in {SCHEMA_VERSION, TEST_ONLY_SCHEMA_VERSION}:
        raise ThresholdAuthorityError("Unsupported operational QC threshold set schema")
    if test_only and not (allow_test_only and isolated_test):
        raise ThresholdAuthorityError("Test-only threshold set is forbidden in production")
    required_keys = {
        "schema_version", "source", "config_fingerprint", "record", "thresholds", "authority_digest",
    }
    if set(authority) != required_keys:
        missing = sorted(required_keys - set(authority))
        extra = sorted(set(authority) - required_keys)
        detail = ", ".join([*(f"missing '{k}'" for k in missing), *(f"unknown '{k}'" for k in extra)])
        raise ThresholdAuthorityError(f"Threshold set is incomplete: {detail}")
    if authority.get("source") not in _VALID_SOURCES:
        raise ThresholdAuthorityError("Threshold set source must be 'hardware' or 'rehearsal'")
    thresholds = authority["thresholds"]
    # Fifteen entries: a set frozen from a record made before the sixteenth limit was kept in
    # the signed record (still readable; ``main_run`` fails such a Run's limit 16 closed).
    # Sixteen: the fifteen plus the signed display-rate limit.
    if not isinstance(thresholds, dict) or set(thresholds) - {DISPLAY_RATE_LIMIT_KEY} != set(THRESHOLD_TABLE):
        raise ThresholdAuthorityError("Threshold set must define the exact required threshold set")
    if DISPLAY_RATE_LIMIT_KEY in thresholds:
        _validate_display_rate_limit_entry(thresholds[DISPLAY_RATE_LIMIT_KEY])
    for name, entry in THRESHOLD_TABLE.items():
        item = thresholds[name]
        if not isinstance(item, dict) or set(item) != {"value", "unit", "comparison"}:
            raise ThresholdAuthorityError(f"Malformed threshold: {name}")
        _validate_raw_value(name, item["value"])
        if item["unit"] != entry["unit"]:
            raise ThresholdAuthorityError(f"Threshold {name} must use {entry['unit']}")
        if item["comparison"] != entry["comparison"]:
            raise ThresholdAuthorityError(
                f"Threshold {name} has a comparison inconsistent with its fixed direction"
            )
    if thresholds["effective_sd_rate_min_hz"]["value"] > thresholds["effective_sd_rate_max_hz"]["value"]:
        raise ThresholdAuthorityError(
            "Threshold minimum effective SD rate must not exceed maximum effective SD rate"
        )
    unsigned = {key: value for key, value in authority.items() if key != "authority_digest"}
    if authority["authority_digest"] != canonical_json_sha256(unsigned):
        raise ThresholdAuthorityError("Threshold set digest mismatch")
    return authority


def threshold_comparison_passes(observed: float, threshold: dict) -> bool:
    expected = float(threshold["value"])
    comparison = threshold["comparison"]
    return {
        "ge": observed >= expected,
        "gt": observed > expected,
        "le": observed <= expected,
        "lt": observed < expected,
    }[comparison]


__all__ = [
    "DISPLAY_RATE_LIMIT_COMPARISON",
    "DISPLAY_RATE_LIMIT_KEY",
    "DISPLAY_RATE_LIMIT_MAX_HZ",
    "DISPLAY_RATE_LIMIT_PRESS_AGAIN",
    "DISPLAY_RATE_LIMIT_SOURCE",
    "DISPLAY_RATE_LIMIT_UNIT",
    "QUALITY_LIMITS",
    "QUALITY_LIMIT_COUNT",
    "REQUIRED_THRESHOLDS",
    "SCHEMA_VERSION",
    "TEST_ONLY_SCHEMA_VERSION",
    "THRESHOLD_TABLE",
    "ThresholdAuthorityError",
    "build_threshold_set",
    "display_rate_limit_refusal",
    "signed_display_rate_limit",
    "threshold_comparison_passes",
    "validate_operational_threshold_authority",
]
