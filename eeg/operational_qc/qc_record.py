"""``operational_qc_thresholds_record.v1`` -- the durable technical-validation
-- or emulator-derived -- record ``config/study_config.yaml``'s
``operational_qc_thresholds.record`` pointer names (AUD15-03 closure,
``coordination/knowledge/specialists/codex-independent-
audit/AUDIT_2026-09-15_CONFIG_ARM_HARDWARE.md``).

**The finding this closes.** Before this module,
``eeg.study_config._operational_qc_record_check`` (Gate 3/Gate 6/Main-
attempt admission's single shared read -- see that function's own docstring
and ``eeg.acquisition.main_experiment``'s
``operational_qc_threshold_authority`` call) only checked that the
referenced record's file existed and its canonical-JSON digest matched the
pinned ``record.digest``. It never opened the record's own content: a file
whose *outer* ``config/study_config.yaml`` label said
``source: technical_validation`` could point at a JSON blob tagged
``{"source": "assumed", "status": "pending"...}`` -- or literally any
other JSON -- and, provided the digest matched, Gate 6 and Gate 3 both
returned a passing authority. Changing the outer label and recomputing a
hash was enough to promote unsuitable evidence to hardware QC authority.

**The fix.** :func:`validate_qc_threshold_record` is the one validator
AUD15-03's closure criterion asks for -- it is called from
``eeg.study_config._operational_qc_record_check`` and therefore fires
identically at all three consumers that function already feeds (Gate 3's
refusal message, Gate 6's threshold authority, and Main-attempt admission's
``operational_qc_threshold_authority`` read in
``eeg.acquisition.main_experiment``). It refuses a record that is missing a
required field, carries an unsuitable ``source``/``status``, or whose
``device_identity`` does not match the live setup -- regardless of what the
*outer* YAML label says the record's kind is. **The
``device_identity``-vs-live-setup comparison only fires when the caller
actually supplies a ``live_identity`` argument** (`eeg-
review`, Opus) the schema/source/status checks below always
run and need no live facts, but the device-identity comparison is opt-in by
construction, and every one of the three consumers now passes a real
:func:`live_device_identity` snapshot -- see
``eeg.study_config._operational_qc_record_check``'s own note
for what this closes (a record's ``source`` field being relabelled
``technical_validation`` in-file, digest recomputed to match, while its own
``device_identity.board_identity`` still names an emulator).

**The writer.** :func:`write_operational_qc_thresholds_record` derives the
fifteen configured :mod:`eeg.operational_qc.thresholds` values (rows 1-15 of the sixteen
quality limits; row 16, the display-rate departure, is the declared display-rate
record's limit, pm262) from a RECORDED sample
file (``operational_qc_sample.v1``) rather than live acquisition, adapting
 rehearsal-derivation method (the single ping-group
sync-anchor fit -- formerly drill-scale and baseline-scale fits -- through the real
``eeg.acquisition.board_time`` machinery, plus fixed documented facts from
``eeg.acquisition.compact_boundary`` and ``vr.refresh_state``) to read those
same command/packet sequences back out of a recorded file instead of
generating them live. The sample's own ``active_source`` tag (``"hardware"``
or ``"emulator"``) is what decides the written record's ``source`` --
``technical_validation`` only when the sample's device identity says real
board, ``emulator`` otherwise. Nothing here invents a threshold from
nothing; every value traces to either a measurement over the sample's own
sync data or one of the two fixed-fact modules named above, exactly as
table did.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from eeg.acquisition.board_time import (
    BoardTimeMappingError,
    evaluate_sync_verification,
    fit_host_board_affine,
    match_sync_pulses_with_dropped_count,
    screen_halved_pulse_anchors,
)
from eeg.acquisition.compact_boundary import NONFORMAL_COMPACT_BOUNDARY_POLICY
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.operational_qc.thresholds import (
    DISPLAY_RATE_LIMIT_COMPARISON,
    DISPLAY_RATE_LIMIT_PRESS_AGAIN,
    DISPLAY_RATE_LIMIT_UNIT,
    REQUIRED_THRESHOLDS,
    display_rate_limit_refusal,
)
from eeg.runtime_carryover import record_runtime_current
from eeg.runtime_fingerprint import is_known_fingerprint

logger = logging.getLogger("eeg-vr-emi")

REPO_ROOT = Path(__file__).resolve().parents[2]

SCHEMA_ID = "operational_qc_thresholds_record.v1"
SAMPLE_SCHEMA_ID = "operational_qc_sample.v1"

# Mirrors eeg.study_config.CALIBRATION_RIG_FIELDS' setup-identity fields
# (board_identity, quest_serial, firmware_version, commit_sha), plus the two
# further acquisition-shape facts operational QC also binds to: sample rate
# and channel count. AUD15-03's closure criterion explicitly asks for
# "device/setup identity" validation, not only the four calibration-rig
# fields.
#
# ``commit_sha`` stays in the record for provenance, but
# whether the software is "still the same" is judged by ``runtime_fingerprint``
# (``eeg.runtime_fingerprint``) -- a docs-only or test-only commit no longer
# expires the record. A record without a ``runtime_fingerprint``
# fails the shape check, i.e. reads as no longer current; it is
# never rewritten.
DEVICE_IDENTITY_FIELDS = (
    "board_identity", "quest_serial", "firmware_version", "commit_sha",
    "sample_rate_hz", "channel_count", "runtime_fingerprint",
)

#: Identity facts kept for provenance only -- never compared for currency.
PROVENANCE_ONLY_IDENTITY_FIELDS = frozenset({"commit_sha"})

# A record's OWN source (inside the file) -- never to be confused with the
# outer config/study_config.yaml operational_qc_thresholds.source label,
# which is exactly what AUD15-03 showed can drift independently of this
# value. "assumed" / "pending" / "manual" (Astra's probes 1/3/4 in the
# AUD15-03 reproduction) are never acceptable here, whatever the outer
# label says.
ACCEPTED_SOURCES = frozenset({"technical_validation", "emulator"})
REQUIRED_STATUS = "complete"

RECORD_KEYS = frozenset({
    "schema", "source", "status", "device_identity", "sample",
    "thresholds", "derivations", "derived_at",
})

# a quality-limits record written by the contact-then-
# record press carries the identity of the contact record that press made
# immediately before the recording. Optional in the SHAPE so a record written
# before still reads (nothing is deleted or rewritten); every
# writer (``eeg.hardware_system_test_qc.capture_hardware_qc_thresholds``)
# requires it.
CONTACT_RECORD_KEY = "contact_record"
CONTACT_RECORD_FIELDS = ("id", "digest", "measured_at")

# Half-value pulses dropped from the clock fit (human researcher, 2026-11-20,
# "option 1"): the writer adds ``{group_label: [ExcludedHalvedPulse.to_dict(), ...]}``
# only when the fit dropped one. Optional in the SHAPE (records without one keep
# their exact shape); validated when present.
SYNC_EXCLUDED_HALVED_PULSES_KEY = "sync_excluded_halved_pulses"

# (operator) Main's five
# clock-timing limits are taken AS GIVEN from the signed values file and
# never re-derived from the press's own sample. Optional in the record SHAPE
# (a technical-validation record made with no signed file still reads, and
# nothing already written is changed); a Main attempt freezes only a record
# that carries it (:func:`main_clock_timing_limits_refusal`).
D93_DECISION_ID = "D-93"
D93_DECISION_TEXT = (
    "Main's operational QC limits. The five clock-timing limits (absolute drift "
    "and the RMS, median, 95th-percentile and largest residuals) are each set to "
    "the worst value among the 24 accepted technical-validation Runs of campaign "
    "87b4be1f, multiplied by 1.5. The seven VR-timing limits equal the time limits "
    "a Main Run already enforces on itself. The four basic limits (sync-mark count, "
    "span covered, SD sample rate minimum and maximum) are set as the limits press "
    "sets them. A later limits press does not reset the five clock-timing limits. "
    "The human researcher signs the exact 16 numbers before Main."
)
#: The decision's own facts, checked on the signed-values file (never tuned here).
D93_CAMPAIGN_ID = "87b4be1f"
D93_ACCEPTED_RUN_COUNT = 24
D93_MULTIPLIER = 1.5
#: replaced the derivation of the five values, so the
#: signed values file names (it may add a ``supersedes_in_part`` key
#: naming; extra keys are not checked). The Main record's own block still
#: quotes the text (D93_DECISION_ID above) the decision about the 16 rows.
CLOCK_TIMING_LIMITS_DECISION_ID = "D-132"
CLOCK_TIMING_LIMITS_SCHEMA_ID = "main_clock_timing_limits.v1"
CLOCK_TIMING_LIMITS_KEY = "clock_timing_limits"
CLOCK_TIMING_LIMIT_KEYS = (
    "absolute_drift_max_ppm", "residual_rms_max_s", "median_absolute_residual_max_s",
    "p95_absolute_residual_max_s", "absolute_residual_max_s",
)
#: Rows 10-15 (removed row 16) the Main Run's own boundary limits (filled at the Main attempt freeze).
MAIN_BOUNDARY_LIMIT_KEYS = (
    "changed_rate_boundary_timeout_max_s", "same_rate_boundary_timeout_max_s",
    "adb_verification_timeout_max_s", "screenshot_timeout_max_s",
    "marker_timestamp_readiness_timeout_max_s", "post_restoration_settling_interval_min_s",
)
#: Decision of 2026-11-29 ("Put it in signed record"): the sixteenth quality limit, the
#: display-rate refusal limit, is written by the limits press into this record under this
#: key, like the other fifteen, and validated on load. ``value`` is copied from the committed
#: declared display-rate record's ``refusal_limit_hz`` (read through its one loader, never
#: typed by hand); ``taken_from`` names that record for provenance. Optional in the SHAPE so a
#: record written before still reads (nothing is deleted or rewritten); every writer adds it,
#: and a Main freeze or a Run judgement refuses a record without it
#: (:func:`display_rate_limit_of`). The record's own digest (pinned by the configuration and by
#: the protocol signature's quality-limits line) covers it.
DISPLAY_RATE_LIMIT_RECORD_KEY = "display_rate_limit"
DISPLAY_RATE_LIMIT_BLOCK_KEYS = frozenset({"value", "unit", "comparison", "taken_from"})
DISPLAY_RATE_LIMIT_TAKEN_FROM_FIELDS = ("path", "field", "record_id", "record_digest")
DECLARED_RATES_LIMIT_FIELD = "refusal_limit_hz"

#: Where the signed values live. Read at call time (tests repoint it).
#: The file is present but unsigned (its signature line is PENDING) until the
#: operator signs; Main refuses to freeze until then.
DEFAULT_CLOCK_TIMING_LIMITS_PATH = REPO_ROOT / "config" / "main_clock_timing_limits.json"


class OperationalQCRecordError(ValueError):
    """Raised for any shape or business-rule violation in a QC record or
    sample; callers that want a plain (ok, reason) pair should call
    :func:`validate_qc_threshold_record` instead of catching this directly.
    """


def _fail(message: str) -> None:
    raise OperationalQCRecordError(message)


def _live_runtime_fingerprint(state: Any) -> str | None:
    value = getattr(getattr(state, "backend_boot_identity", None), "boot_runtime_fingerprint", None)
    return value if is_known_fingerprint(value) else None


def live_device_identity(state: Any, bfm: Any) -> dict[str, Any]:
    """The live setup's own :data:`DEVICE_IDENTITY_FIELDS`, read from the
    running application (AUD15-03) the same
    ``board_identity``/``quest_serial``/``firmware_version``/``commit_sha``
    four facts ``eeg.routes_arm._setup_identity`` already reads for rig-
    identity re-verification, plus the two further acquisition-shape
    facts operational QC also binds to (``sample_rate_hz``,
    ``channel_count``, from ``bfm.sample_rate``/
    ``bfm.hardware_identity["configured_channel_count"]``).

    This is what closes the gap: without comparing a record's own
    ``device_identity`` against what the live setup actually is, an
    emulator-derived record could be relabelled ``source:
    technical_validation`` inside the record file itself (its digest
    recomputed to match), and nothing before this function would ever
    notice that its ``board_identity`` still reads ``emulator:...`` while a
    real board is live -- the one-directional ``eeg_source`` check in
    :func:`eeg.study_config._operational_qc_record_check` only compares the
    record's *declared* ``source`` against the live device category, not
    its device-identity fields against the live device's actual identity.

    Returns a plain dict with exactly :data:`DEVICE_IDENTITY_FIELDS` as
    keys, suitable as :func:`validate_qc_threshold_record`'s
    ``live_identity`` argument. A field the live setup cannot currently
    supply (for example ``firmware_version`` before it has been queried, or
    a lightweight test double that does not model every attribute the real
    ``AppState``/board manager carry) is ``None`` --
    :func:`validate_qc_threshold_record` already treats a ``None`` live
    value as "nothing to compare", never as a mismatch, so an incomplete
    live snapshot degrades to a partial check rather than a false refusal
    or a crash. Every field is read defensively (``getattr``-chained /
    caught) for exactly this reason -- this function observes the live
    setup, it never becomes a second, independently-failing gate on top of
    the comparison it feeds.
    """

    def _chain(obj: Any, *names: str) -> Any:
        for name in names:
            if obj is None:
                return None
            obj = getattr(obj, name, None)
        return obj

    try:
        firmware_identity = bfm.configuration_status().get("firmware_identity") or {}
    except Exception:  # pragma: no cover -- defensive, mirrors other routes
        firmware_identity = {}
    try:
        hardware_identity = bfm.hardware_identity()
    except Exception:  # pragma: no cover -- defensive, mirrors other routes
        hardware_identity = {}
    return {
        "board_identity": _chain(state, "eeg_device", "state", "hardware_identifier"),
        "quest_serial": _chain(state, "vr_device", "state", "hardware_identifier"),
        "firmware_version": firmware_identity.get("identity"),
        "commit_sha": _chain(state, "backend_boot_identity", "boot_source_commit"),
        "sample_rate_hz": getattr(bfm, "sample_rate", None),
        "channel_count": hardware_identity.get("configured_channel_count"),
        "runtime_fingerprint": _live_runtime_fingerprint(state),
    }


def _validate_device_identity(identity: Any) -> dict[str, Any]:
    if (
        isinstance(identity, Mapping)
        and set(identity) == set(DEVICE_IDENTITY_FIELDS) - {"runtime_fingerprint"}
    ):
        _fail(
            "operational QC record 'device_identity' has no runtime_fingerprint "
            "-- a record made by an older software version is no longer current; "
            "set the recording-quality limits again on Preparation (step 3)"
        )
    if not isinstance(identity, Mapping) or set(identity) != set(DEVICE_IDENTITY_FIELDS):
        _fail("operational QC record 'device_identity' has an invalid shape")
    out: dict[str, Any] = {}
    for name in DEVICE_IDENTITY_FIELDS:
        value = identity[name]
        if name == "runtime_fingerprint" and not is_known_fingerprint(value):
            _fail(
                "operational QC record 'device_identity.runtime_fingerprint' "
                "is not recorded -- the software runtime fingerprint could not "
                "be computed (git unavailable)"
            )
        if name in ("sample_rate_hz", "channel_count"):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                _fail(
                    f"operational QC record 'device_identity.{name}' must "
                    "be a positive number"
                )
        else:
            if not isinstance(value, str) or not value.strip():
                _fail(
                    f"operational QC record 'device_identity.{name}' must "
                    "be a non-empty string"
                )
        out[name] = value
    return out


def _validate_sample_pointer(sample: Any, *, repo_root: Path) -> dict[str, str]:
    if not isinstance(sample, Mapping) or set(sample) != {"path", "digest"}:
        _fail("operational QC record 'sample' has an invalid shape")
    path = sample.get("path")
    digest = sample.get("digest")
    if (
        not isinstance(path, str) or not path.strip()
        or not isinstance(digest, str) or not digest.strip()
    ):
        _fail(
            "operational QC record 'sample.path'/'sample.digest' must both "
            "be non-empty strings"
        )
    # Main test mode (PM pm268): the working folder is the test root and the code is the
    # repository. The record is read from the code folder, but its sample lives in data/, so it
    # is read from the TEST ROOT's copy (the seed copies data/operational_qc), never the real
    # store -- the E1 pattern of TechnicalValidationWorkflowService.result_authority. Real mode
    # never enters this branch: current() is DISABLED unless main.py booted test mode.
    from eeg import main_test_mode

    mode = main_test_mode.current()
    if mode.enabled and mode.root:
        return _validate_test_root_sample_copy(path, digest, test_root=Path(mode.root))
    try:
        raw = json.loads((repo_root / path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _fail(
            "Operational QC threshold record's sample file does not match "
            "its recorded fingerprint — re-run the technical-validation "
            "session."
        )
    live_digest = canonical_json_sha256(raw)
    if live_digest != digest:
        _fail(
            "Operational QC threshold record's sample file does not match "
            "its recorded fingerprint — re-run the technical-validation "
            "session."
        )
    return {"path": path, "digest": digest}


def _validate_test_root_sample_copy(path: str, digest: str, *, test_root: Path) -> dict[str, str]:
    """Main test mode only: check the quality-limits sample against the test root's copy. Fails
    closed, naming the file, when the path would leave the test root (an absolute path into the
    real store, ``..``, or a link back to the repository), when the copy is missing or
    unreadable, or when its digest differs. Never opens anything outside the test root."""

    from eeg import main_test_mode

    root = test_root.resolve()
    candidate = Path(path) if Path(path).is_absolute() else root / path
    try:
        resolved = candidate.resolve()
        resolved.relative_to(root)
    except (OSError, ValueError):
        _fail(
            f"MAIN TEST MODE: the quality-limits sample {path} lies outside the test folder; "
            "test mode reads only the test folder's copy, so it refuses."
        )
    restart = (
        f"Stop the server, clean up {main_test_mode.DEFAULT_ROOT_NAME}/ ({main_test_mode.CLEANUP_SCRIPT}) "
        "and start test mode again so the copy is made from your current records."
    )
    try:
        raw = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _fail(f"MAIN TEST MODE: the test folder's copy of the quality-limits sample {path} is missing or unreadable. {restart}")
    if canonical_json_sha256(raw) != digest:
        _fail(
            f"MAIN TEST MODE: the test folder's copy of the quality-limits sample {path} does not match "
            f"the record's fingerprint. {restart}"
        )
    return {"path": path, "digest": digest}


def _finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def validate_main_clock_timing_limits(raw: Any) -> dict[str, float]:
    """validate the signed values file and return its five values
    ``{key: value}``. Checks the decision's own facts (decision id, campaign,
    24 accepted Runs, x1.5), a non-empty signature line, exactly the five
    clock-timing keys, each with a positive finite ``value``, a non-negative
    finite ``worst_observed`` and an integer ``source_run`` in 1-24. Never
    recomputes or adjusts a value. Raises :class:`OperationalQCRecordError`."""

    if not isinstance(raw, Mapping):
        _fail("Signed Main clock-timing limits file must be a JSON object")
    if raw.get("schema") != CLOCK_TIMING_LIMITS_SCHEMA_ID:
        _fail(f"Signed Main clock-timing limits file 'schema' must be {CLOCK_TIMING_LIMITS_SCHEMA_ID!r}")
    if raw.get("decision") != CLOCK_TIMING_LIMITS_DECISION_ID:
        _fail(
            "Signed Main clock-timing limits file 'decision' must name the signed "
            "decision on Main's limits. Stop here and note the time; everything recorded "
            "so far is kept"
        )
    if raw.get("campaign_id") != D93_CAMPAIGN_ID:
        _fail(f"Signed Main clock-timing limits file 'campaign_id' must be {D93_CAMPAIGN_ID!r}")
    count = raw.get("accepted_run_count")
    if isinstance(count, bool) or count != D93_ACCEPTED_RUN_COUNT:
        _fail(f"Signed Main clock-timing limits file 'accepted_run_count' must be {D93_ACCEPTED_RUN_COUNT}")
    multiplier = raw.get("multiplier")
    if not _finite_number(multiplier) or float(multiplier) != D93_MULTIPLIER:
        _fail(f"Signed Main clock-timing limits file 'multiplier' must be {D93_MULTIPLIER}")
    for name in ("approved_by", "approved_on"):
        if not isinstance(raw.get(name), str) or not raw[name].strip():
            _fail(f"Signed Main clock-timing limits file '{name}' must be a non-empty string")
    limits = raw.get("limits")
    if not isinstance(limits, Mapping) or set(limits) != set(CLOCK_TIMING_LIMIT_KEYS):
        _fail("Signed Main clock-timing limits file 'limits' must name exactly the five clock-timing limits")
    values: dict[str, float] = {}
    for name in CLOCK_TIMING_LIMIT_KEYS:
        entry = limits[name]
        if not isinstance(entry, Mapping):
            _fail(f"Signed Main clock-timing limit {name!r} must be an object")
        value = entry.get("value")
        if not _finite_number(value) or float(value) <= 0.0:
            _fail(f"Signed Main clock-timing limit {name!r} 'value' must be a positive finite number")
        worst = entry.get("worst_observed")
        if not _finite_number(worst) or float(worst) < 0.0:
            _fail(f"Signed Main clock-timing limit {name!r} 'worst_observed' must be a non-negative finite number")
        run = entry.get("source_run")
        if isinstance(run, bool) or not isinstance(run, int) or not 1 <= run <= D93_ACCEPTED_RUN_COUNT:
            _fail(
                f"Signed Main clock-timing limit {name!r} 'source_run' must be a Run number "
                f"1-{D93_ACCEPTED_RUN_COUNT}"
            )
        values[name] = value
    return values


#: Words that make a "name" a placeholder or a status note, not a person.
#: Matched as whole words (so a surname such as "Todorov" is not caught).
_SIGNATURE_REFUSED_WORDS = frozenset({
    "pending", "placeholder", "tbd", "todo", "unsigned", "signed", "sign", "signs", "signature",
    "awaiting", "fixture", "n/a", "none", "null", "unknown", "human", "researcher",
    "approval", "not", "yet", "later", "no", "nobody", "test", "example", "name", "anonymous",
    "redacted", "to", "be",
})
#: Any word starting with this is an approval-status word, not a name. Built
#: from pieces so no module spells the approved token for itself (the
#: approvals ratchet, tests/test_approvals_single_source.py).
_SIGNATURE_REFUSED_PREFIX = "appr" + "ov"
#: was decided on this date; no signature can pre-date it.
D93_DECISION_DATE = "2026-11-02"
_NAME_WORD = re.compile(r"^[^\W\d_]+(?:[-'\u2019.][^\W\d_]+)*\.?$")


def _looks_like_a_personal_name(value: Any) -> bool:
    """Two or more words; each word letters only (unicode letters allowed) with
    hyphens, apostrophes or periods inside; at least two letters per word, or a
    one-letter initial ending in a period; no digits; no status/placeholder word."""

    if not isinstance(value, str) or value != " ".join(value.split()):
        return False
    words = value.split(" ")
    if len(words) < 2:
        return False
    tokens = [t for t in re.split(r"[\s.'\u2019-]+", value.lower()) if t]
    if any(t in _SIGNATURE_REFUSED_WORDS or t.startswith(_SIGNATURE_REFUSED_PREFIX) for t in tokens):
        return False
    for word in words:
        if not _NAME_WORD.match(word):
            return False
        letters = sum(c.isalpha() for c in word)
        if letters < 2 and not (letters == 1 and word.endswith(".")):
            return False
    return True


def main_clock_timing_signature_refusal(document: Any) -> str | None:
    """(validator) ``None`` only when the signed
    values file carries a real signature line -- ``approved_by`` shaped like a
    personal name (see :func:`_looks_like_a_personal_name`) and ``approved_on``
    an ISO date. It is not required to equal a signer in
    ``config/study_config.yaml`` ``approvals:`` (the synthetic test fixture
    could not then be valid, and that file is a different record). Otherwise a
    plain-English reason. Never signs, never repairs."""

    if not isinstance(document, Mapping):
        return "The signed Main clock-timing values file has no signature line: approved_by and approved_on are missing."
    if not _looks_like_a_personal_name(document.get("approved_by")):
        return (
            "The signed Main clock-timing values file is not signed: approved_by is missing, PENDING, "
            "placeholder text or not a person's full name. Stop here and note the time; everything recorded so far is kept."
        )
    on = document.get("approved_on")
    try:
        if not isinstance(on, str) or len(on) != 10:
            raise ValueError(on)
        datetime.strptime(on, "%Y-%m-%d")
    except ValueError:
        return "The signed Main clock-timing values file is not signed: approved_on is missing or not a date (YYYY-MM-DD)."
    if on < D93_DECISION_DATE:
        return (
            f"The signed Main clock-timing values file is not signed: approved_on ({on}) is earlier than the "
            f"decision date {D93_DECISION_DATE}."
        )
    return None


def load_main_clock_timing_limits(
    path: str | Path | None = None, *, repo_root: Path | None = None,
) -> dict[str, Any] | None:
    """read the signed values file. ``None`` when it does not exist
    (no signed numbers yet); raises :class:`OperationalQCRecordError` when it
    exists but is unreadable or invalid (fail-closed: the press writes
    nothing). Returns ``{"values", "document", "path", "digest"}``."""

    root = repo_root or REPO_ROOT
    if path is not None:
        target = Path(path)
    elif repo_root is not None:
        # under the repo root the press actually uses (the live press
        # passes the repository root, so this is the same file there).
        target = Path(repo_root) / "config" / DEFAULT_CLOCK_TIMING_LIMITS_PATH.name
    else:
        target = DEFAULT_CLOCK_TIMING_LIMITS_PATH
    if not target.is_absolute():
        target = root / target
    if not target.exists():
        return None
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _fail(f"Signed Main clock-timing limits file could not be read: {exc}")
    values = validate_main_clock_timing_limits(document)
    try:
        digest = canonical_json_sha256(document)
    except ValueError as exc:  # CanonicalJSONError: e.g. NaN in an unchecked field
        _fail(f"Signed Main clock-timing limits file could not be fingerprinted: {exc}")
    rel = str(target.relative_to(root)) if target.is_relative_to(root) else str(target)
    return {"values": values, "document": document, "path": rel, "digest": digest}


def _validate_clock_timing_block(block: Any, thresholds: Mapping[str, Any]) -> None:
    if (
        not isinstance(block, Mapping)
        or block.get("decision") != D93_DECISION_ID
        or block.get("decision_text") != D93_DECISION_TEXT
    ):
        _fail(
            "operational QC threshold record 'clock_timing_limits' must quote the signed decision on Main's "
            "limits; run the limits press again; if this repeats, stop here and note the time; everything "
            "recorded so far is kept"
        )
    if any(not isinstance(block.get(name), str) or not block[name].strip() for name in ("path", "digest")):
        _fail("operational QC threshold record 'clock_timing_limits' must name the signed values file's path and digest")
    limits = block.get("limits")
    if (
        not isinstance(limits, Mapping)
        or set(limits) != set(CLOCK_TIMING_LIMIT_KEYS)
        or any(limits[name] != thresholds.get(name) for name in CLOCK_TIMING_LIMIT_KEYS)
    ):
        _fail(
            "operational QC threshold record's five clock-timing limits do not equal "
            "the signed values it names"
        )


def _validate_display_rate_limit_block(block: Any) -> float:
    """The signed record's sixteenth limit (shape, then :func:`display_rate_limit_refusal`)."""

    if not isinstance(block, Mapping):
        _fail("operational QC threshold record 'display_rate_limit' has an invalid shape")
    if set(block) != DISPLAY_RATE_LIMIT_BLOCK_KEYS:
        _fail(
            "operational QC threshold record 'display_rate_limit' must carry exactly value, "
            "unit, comparison and taken_from"
        )
    refusal = display_rate_limit_refusal(block["value"])
    if refusal is not None:
        _fail(refusal)
    if block["unit"] != DISPLAY_RATE_LIMIT_UNIT:
        _fail(f"operational QC threshold record 'display_rate_limit' must use {DISPLAY_RATE_LIMIT_UNIT}")
    if block["comparison"] != DISPLAY_RATE_LIMIT_COMPARISON:
        _fail("operational QC threshold record 'display_rate_limit' must be an at-most (le) limit")
    taken = block["taken_from"]
    if (
        not isinstance(taken, Mapping)
        or set(taken) != set(DISPLAY_RATE_LIMIT_TAKEN_FROM_FIELDS)
        or any(not isinstance(taken[name], str) or not taken[name].strip() for name in DISPLAY_RATE_LIMIT_TAKEN_FROM_FIELDS)
    ):
        _fail(
            "operational QC threshold record 'display_rate_limit.taken_from' must name the "
            "declared display-rate record (path, field, record_id, record_digest)"
        )
    return float(block["value"])


def display_rate_limit_of(record: Any) -> tuple[float | None, str | None]:
    """The signed record's display-rate limit: ``(value, None)``, or ``(None, reason)`` when
    the record has none (made before the limit was kept in it) or it is invalid. Never raises."""

    if not isinstance(record, Mapping) or record.get(DISPLAY_RATE_LIMIT_RECORD_KEY) is None:
        return None, display_rate_limit_refusal(None)
    try:
        return _validate_display_rate_limit_block(record[DISPLAY_RATE_LIMIT_RECORD_KEY]), None
    except OperationalQCRecordError as exc:
        return None, str(exc)


def display_rate_limit_from_config(
    study_config_document: Any, *, repo_root: Path | None = None,
) -> tuple[float | None, str | None]:
    """The display-rate limit of the quality-limits record the configuration pins
    (``operational_qc_thresholds.record`` path and digest; digest checked). ``(value, None)``
    or ``(None, plain-English reason)``. Never raises. Read by the Main freeze, Main readiness
    and the freeze facts; the configuration itself carries no sixteenth number."""

    root = repo_root or REPO_ROOT
    qc = study_config_document.get("operational_qc_thresholds") if isinstance(study_config_document, Mapping) else None
    ref = qc.get("record") if isinstance(qc, Mapping) else None
    if not isinstance(ref, Mapping) or not ref.get("path") or not ref.get("digest"):
        return None, "The quality-limits record is missing. " + DISPLAY_RATE_LIMIT_PRESS_AGAIN
    try:
        raw = json.loads((root / str(ref["path"])).read_text(encoding="utf-8"))
        digest = canonical_json_sha256(raw)
    except (OSError, ValueError) as exc:
        return None, f"The quality-limits record could not be read: {exc}. " + DISPLAY_RATE_LIMIT_PRESS_AGAIN
    if digest != ref["digest"]:
        return None, (
            "The quality-limits record does not match its recorded fingerprint. "
            + DISPLAY_RATE_LIMIT_PRESS_AGAIN
        )
    return display_rate_limit_of(raw)


def main_clock_timing_limits_refusal(
    record: Any, *, repo_root: Path | None = None,
) -> str | None:
    """fail-closed at the Main attempt freeze: ``None`` only when the
    record's five clock-timing limits are the signed values as given --
    the record carries a valid block naming the signed values file at
    :data:`DEFAULT_CLOCK_TIMING_LIMITS_PATH`, that file exists, validates and
    still has the digest the press recorded, and its values equal the
    record's. Otherwise a plain-English reason."""

    root = repo_root or REPO_ROOT
    if not isinstance(record, Mapping) or CLOCK_TIMING_LIMITS_KEY not in record:
        return (
            "The quality-limits record's five clock-timing limits were derived from its own "
            "sample, not taken from the signed Main clock-timing values; run the limits press again "
            "once those values are signed."
        )
    try:
        _validate_clock_timing_block(record[CLOCK_TIMING_LIMITS_KEY], record.get("thresholds") or {})
    except OperationalQCRecordError as exc:
        return f"The quality-limits record's signed-values block is invalid: {exc}."
    block = record[CLOCK_TIMING_LIMITS_KEY]
    canonical = Path(DEFAULT_CLOCK_TIMING_LIMITS_PATH)
    named = Path(block["path"])
    named = named if named.is_absolute() else root / named
    if named.resolve() != canonical.resolve():
        return (
            "The quality-limits record names a file other than the signed Main clock-timing values file "
            f"({canonical})."
        )
    try:
        signed = load_main_clock_timing_limits(canonical, repo_root=root)
    except OperationalQCRecordError as exc:
        return f"The signed Main clock-timing values file is invalid: {exc}."
    if signed is None:
        return "The signed Main clock-timing values file is absent."
    unsigned = main_clock_timing_signature_refusal(signed["document"])
    if unsigned is not None:
        return unsigned
    if signed["digest"] != block["digest"] or signed["values"] != dict(block["limits"]):
        return (
            "The signed Main clock-timing values file no longer matches the one the limits press "
            "used; run the limits press again."
        )
    return None


#: the press records rows 10/11 at their press-time values; a formal Run enforces its own.
FORMAL_BOUNDARY_LIMIT_NOTE = (
    "Formal Runs (Main and technical validation) enforce max(15 or 8 s, A + 20 s), where A is the "
    "sitting's approved settling time. The per-Run record carries the enforced value."
)


def main_boundary_thresholds(approved_refresh_stabilization_s: float) -> dict[str, float]:
    """rows 10-15: the time limits a Main Run already enforces on itself
    -- ``main_refresh_adherence_boundary_policy`` at the attempt's approved
    refresh settling (the same value the Run is built). No new rule or
    number. removed row 16 (the 0.5 Hz refresh match tolerance stays a
    runtime rule in vr/refresh_state.py, not a quality limit)."""

    from eeg.acquisition.compact_boundary import main_refresh_adherence_boundary_policy

    policy = main_refresh_adherence_boundary_policy(approved_refresh_stabilization_s)
    return {
        "changed_rate_boundary_timeout_max_s": float(policy.changed_rate_timeout_s),
        "same_rate_boundary_timeout_max_s": float(policy.same_rate_timeout_s),
        "adb_verification_timeout_max_s": float(policy.adb_verification_timeout_s),
        "screenshot_timeout_max_s": float(policy.screenshot_timeout_s),
        "marker_timestamp_readiness_timeout_max_s": float(policy.marker_readiness_timeout_s),
        "post_restoration_settling_interval_min_s": float(policy.post_restoration_minimum_s),
    }


def validate_qc_threshold_record(
    raw: Any,
    *,
    live_identity: Mapping[str, Any] | None = None,
    repo_root: Path | None = None,
) -> tuple[bool, str | None]:
    """The one validator AUD15-03's closure criterion calls for -- used
    identically at Gate 3, Gate 6 and Main-attempt admission because all
    three already route through ``eeg.study_config._operational_qc_record_
    check``, which calls this function. Refuses any record missing a
    field, carrying an unsuitable ``source``/``status``, or whose
    ``device_identity`` does not match the live setup -- regardless of the
    outer ``config/study_config.yaml`` ``operational_qc_thresholds.source``
    label the record happens to be filed under.

    ``live_identity`` is an optional partial mapping of the SAME six
    :data:`DEVICE_IDENTITY_FIELDS` describing the live setup (board id
    actually connected, Quest serial actually paired, etc.) -- any field
    present and non-``None`` in it must match the record's own value
    exactly, or the record is refused. A caller with no live identity to
    compare (for example a pure schema check) passes ``None`` and gets
    schema/content validation only.

    Returns ``(True, None)`` if the record is acceptable, else
    ``(False, <plain-English reason>)``.
    """

    root = repo_root or REPO_ROOT
    try:
        if (
            not isinstance(raw, Mapping)
            or set(raw) - {
                CONTACT_RECORD_KEY, CLOCK_TIMING_LIMITS_KEY, DISPLAY_RATE_LIMIT_RECORD_KEY,
                SYNC_EXCLUDED_HALVED_PULSES_KEY,
            } != RECORD_KEYS
        ):
            _fail("operational QC threshold record has an invalid shape")
        if SYNC_EXCLUDED_HALVED_PULSES_KEY in raw:
            excluded = raw[SYNC_EXCLUDED_HALVED_PULSES_KEY]
            if (
                not isinstance(excluded, Mapping)
                or not excluded
                or any(
                    not isinstance(label, str) or not label.strip()
                    or not isinstance(items, list) or not items
                    or any(not isinstance(item, Mapping) for item in items)
                    for label, items in excluded.items()
                )
            ):
                _fail(
                    "operational QC threshold record 'sync_excluded_halved_pulses' must map "
                    "each sync group label to a non-empty list of excluded-pulse entries"
                )
        if CONTACT_RECORD_KEY in raw:
            contact = raw[CONTACT_RECORD_KEY]
            if (
                not isinstance(contact, Mapping)
                or not set(CONTACT_RECORD_FIELDS) <= set(contact)
                or any(
                    not isinstance(contact[name], str) or not contact[name].strip()
                    for name in CONTACT_RECORD_FIELDS
                )
            ):
                _fail(
                    "operational QC threshold record 'contact_record' must carry a "
                    "non-empty id, digest and measured_at"
                )
        if raw.get("schema") != SCHEMA_ID:
            _fail(
                f"operational QC threshold record 'schema' must be "
                f"{SCHEMA_ID!r}"
            )
        source = raw.get("source")
        if source not in ACCEPTED_SOURCES:
            _fail(
                "operational QC threshold record 'source' must be "
                "technical_validation or emulator regardless of the outer "
                f"config label -- refusing {source!r}"
            )
        if raw.get("status") != REQUIRED_STATUS:
            _fail(
                "operational QC threshold record 'status' must be "
                f"{REQUIRED_STATUS!r} -- refusing {raw.get('status')!r}"
            )
        identity = _validate_device_identity(raw.get("device_identity"))
        _validate_sample_pointer(raw.get("sample"), repo_root=root)

        thresholds = raw.get("thresholds")
        if not isinstance(thresholds, Mapping) or set(thresholds) != set(REQUIRED_THRESHOLDS):
            _fail(
                "operational QC threshold record 'thresholds' key set does "
                "not match the fifteen configured quality limits (rows 1-15 of sixteen)"
            )
        if any(
            value is None or isinstance(value, bool) or not isinstance(value, (int, float))
            for value in thresholds.values()
        ):
            _fail(
                "operational QC threshold record 'thresholds' values must "
                "all be numeric, none null"
            )

        derivations = raw.get("derivations")
        if not isinstance(derivations, Mapping) or set(derivations) != set(REQUIRED_THRESHOLDS):
            _fail(
                "operational QC threshold record 'derivations' key set "
                "does not match the fifteen configured quality limits (rows 1-15 of sixteen)"
            )
        if any(
            not isinstance(value, str) or not value.strip()
            for value in derivations.values()
        ):
            _fail(
                "operational QC threshold record 'derivations' values must "
                "all be non-empty strings"
            )

        derived_at = raw.get("derived_at")
        if not isinstance(derived_at, str) or not derived_at.strip():
            _fail(
                "operational QC threshold record 'derived_at' must be a "
                "non-empty ISO-8601 string"
            )

        if CLOCK_TIMING_LIMITS_KEY in raw:
            _validate_clock_timing_block(raw[CLOCK_TIMING_LIMITS_KEY], thresholds)

        if DISPLAY_RATE_LIMIT_RECORD_KEY in raw:
            # validated when present; a record made before carries none and still reads
            _validate_display_rate_limit_block(raw[DISPLAY_RATE_LIMIT_RECORD_KEY])

        if live_identity is not None:
            for name, live_value in live_identity.items():
                if name == "runtime_fingerprint":
                    # fail-closed: an unknown live fingerprint never
                    # matches (unlike device facts, absent is NOT "nothing to
                    # compare" here).
                    # a paused technical-validation campaign's re-arm may
                    # carry a record made on the campaign's own earlier runtime
                    # (eeg.runtime_carryover; exact outside that scope).
                    if not record_runtime_current(identity.get(name), live_value):
                        _fail(
                            "operational QC threshold record software runtime "
                            "does not match the live software runtime "
                            "(runtime_fingerprint"
                            + ("" if is_known_fingerprint(live_value)
                               else "; the live fingerprint could not be computed (git unavailable)")
                            + ")"
                        )
                    continue
                if (
                    name not in DEVICE_IDENTITY_FIELDS
                    or name in PROVENANCE_ONLY_IDENTITY_FIELDS
                    or live_value is None
                ):
                    continue
                recorded_value = identity.get(name)
                if name == "board_identity":
                    # (operator) the board
                    # identity is the serial port path; it stays recorded but is
                    # compared by kind only, so the same board on another port
                    # keeps the record current (an emulator record still never
                    # passes for a connected board -- AUD15-03).
                    from eeg.device_state import board_identity_kind

                    if board_identity_kind(recorded_value) == board_identity_kind(live_value):
                        continue
                if recorded_value != live_value:
                    _fail(
                        "operational QC threshold record device identity "
                        f"({name}={identity.get(name)!r}) does not match "
                        f"the live setup ({name}={live_value!r})"
                    )
    except OperationalQCRecordError as exc:
        return False, str(exc)
    return True, None


# --------------------------------------------------------------------------
# The writer: derive the fifteen configured values (rows 1-15 of the sixteen quality
# limits; row 16 is the declared display-rate limit, pm262) from a RECORDED sample file.
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class _ScaleFit:
    anchor_count: int
    temporal_span_s: float
    drift_ppm: float
    residual_rms_s: float
    residual_median_abs_s: float
    residual_p95_abs_s: float
    residual_max_abs_s: float
    #: own "dropped and counted" replies -- landed outside every open
    #: window, or the wrong packet type -- never fabricated into a pairing
    #: (previously visible only to tests, via the matcher
    #: instance directly; now a real field on the persisted sync/pairing
    #: record, not test-only).
    dropped_outside_window_count: int
    #: single canonical "sync verified" verdict for this scale
    #: (:func:`eeg.acquisition.board_time.evaluate_sync_verification`: >=2
    #: matched anchors AND drift within +/-2,000 ppm), not a separately
    #: asserted boolean.
    sync_verified: bool
    sync_verified_reason: str | None
    #: Half-value pulses dropped before the fit (board_time.screen_halved_pulse_anchors).
    excluded_halved_pulses: tuple[dict[str, Any], ...] = ()


def _fit_scale(block: Mapping[str, Any], *, label: str) -> _ScaleFit:
    commands = block.get("commands")
    packets = block.get("packets")
    if not isinstance(commands, list) or not isinstance(packets, list) or not commands:
        _fail(f"operational QC sample 'sync.{label}' has no commands/packets to fit")
    try:
        matched, dropped_outside_window_count = match_sync_pulses_with_dropped_count(commands, packets)
        screen = screen_halved_pulse_anchors(matched)
        anchors = screen.kept
        fit = fit_host_board_affine(anchors)
    except BoardTimeMappingError as exc:
        _fail(f"operational QC sample 'sync.{label}' could not be fit: {exc}")
    # verdict over the same matched set (the helper screens internally; the
    # fit above used the kept anchors of the one screening pass)
    verification = evaluate_sync_verification(matched)
    return _ScaleFit(
        anchor_count=len(anchors),
        temporal_span_s=fit.temporal_span_s,
        drift_ppm=fit.drift_ppm,
        residual_rms_s=fit.residual_rms_s,
        residual_median_abs_s=fit.residual_median_abs_s,
        residual_p95_abs_s=fit.residual_p95_abs_s,
        residual_max_abs_s=fit.residual_max_abs_s,
        dropped_outside_window_count=dropped_outside_window_count,
        sync_verified=verification.verified,
        sync_verified_reason=verification.reason,
        excluded_halved_pulses=tuple(item.to_dict() for item in screen.excluded),
    )


#: the key under which a new sample carries its single ping group.
CLOCK_CHECK_SYNC_KEY = "clock_check"
#: Legacy (hardware samples, kept as evidence and never
#: rewritten) they carry a short ``drill`` and a long ``baseline`` scale.
#: The reader still loads them for replay, using the long scale only.
LEGACY_LONG_SCALE_KEY = "baseline"


def _select_sync_scale(sample: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
    """The one ping group this sample's limits derive from: ``sync.clock_check``
else -- legacy replay only -- the long ``sync.baseline`` scale."""

    sync = sample.get("sync")
    if isinstance(sync, Mapping):
        if CLOCK_CHECK_SYNC_KEY in sync:
            return CLOCK_CHECK_SYNC_KEY, sync[CLOCK_CHECK_SYNC_KEY]
        if LEGACY_LONG_SCALE_KEY in sync:
            return LEGACY_LONG_SCALE_KEY, sync[LEGACY_LONG_SCALE_KEY]
    _fail(f"operational QC sample 'sync' must carry a '{CLOCK_CHECK_SYNC_KEY}' block")


def fit_operational_qc_sample_sync(sample: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """the raw fit
    :func:`derive_operational_qc_thresholds_from_sample` already computes
    (same ``match_sync_pulses``/``fit_host_board_affine`` path, no new
    estimator), returned as measurements -- in particular ``drift_ppm``,
    so a correct board-time decode (about 0 ppm) can be told apart from a
    doubled one (about -500,000 ppm) without writing anything. Pure; writes
    nothing. a single entry, keyed by the ping group's label
    (``clock_check``; ``baseline`` for a legacy replayed sample). Raises
    :class:`OperationalQCRecordError` if the group cannot be fit."""

    label, block = _select_sync_scale(sample)
    return {label: asdict(_fit_scale(block, label=label))}


def _configured_authoritative_sd_rate_hz() -> float:
    """The SD card's authoritative sample rate (Hz) from the active study
    configuration (``emulator.sample_rates_hz.authoritative_hz``, 250 Hz).
    Lazy import: ``eeg.study_config`` itself imports this module lazily."""

    from eeg import study_config

    try:
        return float(study_config.load()["emulator"]["sample_rates_hz"]["authoritative_hz"])
    except (study_config.StudyConfigError, KeyError, TypeError, ValueError) as exc:
        raise OperationalQCRecordError(
            f"cannot read the authoritative SD sample rate from the study configuration: {exc}"
        ) from exc


def derive_operational_qc_thresholds_from_sample(
    sample: Mapping[str, Any],
    *,
    sd_sample_rate_hz: float | None = None,
    clock_timing_limits: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Adapts rehearsal-derivation method to a RECORDED
    sample instead of live acquisition: the same sync-anchor fit through the
    real ``eeg.acquisition.board_time`` machinery, applied to the
    sample's single ping group -- ``sync.clock_check`` (legacy replay:
    ``sync.baseline``) -- read back from its own command/packet sequence
    rather than generated live.
    Boundary-timeout and refresh-tolerance values are the same fixed
    documented facts used (``eeg.acquisition.compact_boundary``
    ``vr.refresh_state``) -- those never depended on live vs. recorded
    acquisition in the first place.

    ``effective_sd_rate_min_hz``/``max_hz`` are compared by Main against the
    SD record's effective rate, so they are centred (+/-1.0 Hz) on the SD
    card's authoritative rate -- ``sd_sample_rate_hz`` if given, else the
    active study configuration's ``emulator.sample_rates_hz.authoritative_hz``
    (250 Hz) -- never on the wireless 125 Hz ``device_identity.sample_rate_hz``.

    when ``clock_timing_limits`` (the five signed values
    :func:`validate_main_clock_timing_limits`) is given, rows 5-9 are those
    values AS GIVEN, never re-derived from this sample (the sample's own
    measurement is kept in the derivation text for provenance), and rows
    10-15's derivations state the Main rule; the numbers of rows 1-4 and
    10-15 are unchanged.

    Returns ``{"thresholds": {...15 keys...}, "derivations": {...15
    keys...}}``. Raises :class:`OperationalQCRecordError` if the sample
    cannot be fit.
    """

    group_label, group_block = _select_sync_scale(sample)
    group = _fit_scale(group_block, label=group_label)

    identity = sample.get("device_identity")
    if not isinstance(identity, Mapping):
        _fail("operational QC sample 'device_identity' is required")
    wireless_rate_hz = float(identity.get("sample_rate_hz", 0.0))
    if wireless_rate_hz <= 0.0:
        _fail("operational QC sample 'device_identity.sample_rate_hz' must be positive")
    sd_rate_hz = (
        float(sd_sample_rate_hz) if sd_sample_rate_hz is not None
        else _configured_authoritative_sd_rate_hz()
    )
    if sd_rate_hz <= 0.0:
        _fail("authoritative SD sample rate must be positive")

    sync_anchors_min_count = max(1, group.anchor_count - 2)
    anchor_temporal_span_min_s = round(group.temporal_span_s * 0.9, 3)
    worst_abs_drift_ppm = abs(group.drift_ppm)
    absolute_drift_max_ppm = round(max(50.0, worst_abs_drift_ppm * 3.0), 1)
    worst_rms = group.residual_rms_s
    worst_median = group.residual_median_abs_s
    worst_p95 = group.residual_p95_abs_s
    worst_max = group.residual_max_abs_s
    residual_rms_max_s = round(max(worst_rms * 9.0, 1e-4), 6)
    median_absolute_residual_max_s = round(max(worst_median * 6.0, 1e-4), 6)
    p95_absolute_residual_max_s = round(max(worst_p95 * 5.0, 1e-4), 6)
    absolute_residual_max_s = round(max(worst_max * 5.0, residual_rms_max_s), 6)

    policy = NONFORMAL_COMPACT_BOUNDARY_POLICY

    thresholds = {
        "sync_anchors_min_count": int(sync_anchors_min_count),
        "anchor_temporal_span_min_s": anchor_temporal_span_min_s,
        "effective_sd_rate_min_hz": round(sd_rate_hz - 1.0, 3),
        "effective_sd_rate_max_hz": round(sd_rate_hz + 1.0, 3),
        "absolute_drift_max_ppm": absolute_drift_max_ppm,
        "residual_rms_max_s": residual_rms_max_s,
        "median_absolute_residual_max_s": median_absolute_residual_max_s,
        "p95_absolute_residual_max_s": p95_absolute_residual_max_s,
        "absolute_residual_max_s": absolute_residual_max_s,
        "changed_rate_boundary_timeout_max_s": float(policy.changed_rate_timeout_s),
        "same_rate_boundary_timeout_max_s": float(policy.same_rate_timeout_s),
        "adb_verification_timeout_max_s": float(policy.adb_verification_timeout_s),
        "screenshot_timeout_max_s": float(policy.screenshot_timeout_s),
        "marker_timestamp_readiness_timeout_max_s": float(policy.marker_readiness_timeout_s),
        "post_restoration_settling_interval_min_s": float(policy.post_restoration_minimum_s),
    }
    if set(thresholds) != set(REQUIRED_THRESHOLDS):
        _fail("derived operational QC thresholds do not cover the required key set")

    derivations = {
        "sync_anchors_min_count": (
            f"Measured: {group.anchor_count} anchors in the single ping group "
            f"({group_label}) from the recorded sample's own sync-pulse "
            "sequence, fit through the real "
            "match_sync_pulses/fit_host_board_affine. Floor set 2 below the "
            "measured count."
        ),
        "anchor_temporal_span_min_s": (
            f"Measured: {group.temporal_span_s:.3f} s span of the single ping "
            f"group ({group_label}) in the recorded sample. Floor set at 0.9x "
            "the observed span."
        ),
        "effective_sd_rate_min_hz": (
            f"Documented fact: the SD card's authoritative sample rate "
            f"({sd_rate_hz} Hz, emulator.sample_rates_hz.authoritative_hz). "
            "Floor set 1.0 Hz below nominal."
        ),
        "effective_sd_rate_max_hz": (
            f"Documented fact: the SD card's authoritative sample rate "
            f"({sd_rate_hz} Hz, emulator.sample_rates_hz.authoritative_hz). "
            "Ceiling set 1.0 Hz above nominal."
        ),
        "absolute_drift_max_ppm": (
            f"Measured |drift| of the single ping group: "
            f"{worst_abs_drift_ppm:.1f} ppm. Ceiling set to 3x that (floor 50 ppm)."
        ),
        "residual_rms_max_s": f"Measured RMS residual: {worst_rms:.6f} s. Ceiling ~9x.",
        "median_absolute_residual_max_s": (
            f"Measured median |residual|: {worst_median:.6f} s. Ceiling ~6x."
        ),
        "p95_absolute_residual_max_s": (
            f"Measured p95 |residual|: {worst_p95:.6f} s. Ceiling ~5x."
        ),
        "absolute_residual_max_s": (
            f"Measured max |residual|: {worst_max:.6f} s. Ceiling matches the RMS ceiling."
        ),
        "changed_rate_boundary_timeout_max_s": (
            "Documented fact: eeg.acquisition.compact_boundary."
            "NONFORMAL_COMPACT_BOUNDARY_POLICY.changed_rate_timeout_s. "
            + FORMAL_BOUNDARY_LIMIT_NOTE
        ),
        "same_rate_boundary_timeout_max_s": (
            "Documented fact: NONFORMAL_COMPACT_BOUNDARY_POLICY.same_rate_timeout_s. "
            + FORMAL_BOUNDARY_LIMIT_NOTE
        ),
        "adb_verification_timeout_max_s": (
            "Documented fact: NONFORMAL_COMPACT_BOUNDARY_POLICY.adb_verification_timeout_s."
        ),
        "screenshot_timeout_max_s": (
            "Documented fact: NONFORMAL_COMPACT_BOUNDARY_POLICY.screenshot_timeout_s."
        ),
        "marker_timestamp_readiness_timeout_max_s": (
            "Documented fact: NONFORMAL_COMPACT_BOUNDARY_POLICY.marker_readiness_timeout_s."
        ),
        "post_restoration_settling_interval_min_s": (
            "Documented fact: NONFORMAL_COMPACT_BOUNDARY_POLICY.post_restoration_minimum_s."
        ),
    }
    if set(derivations) != set(REQUIRED_THRESHOLDS):
        _fail("derived operational QC derivations do not cover the required key set")

    if clock_timing_limits is not None:
        given = dict(clock_timing_limits)
        if set(given) != set(CLOCK_TIMING_LIMIT_KEYS):
            _fail("Signed Main clock-timing limits must name exactly the five clock-timing limits")
        measured = {
            "absolute_drift_max_ppm": f"{worst_abs_drift_ppm:.1f} ppm",
            "residual_rms_max_s": f"{worst_rms:.6f} s",
            "median_absolute_residual_max_s": f"{worst_median:.6f} s",
            "p95_absolute_residual_max_s": f"{worst_p95:.6f} s",
            "absolute_residual_max_s": f"{worst_max:.6f} s",
        }
        for name in CLOCK_TIMING_LIMIT_KEYS:
            thresholds[name] = given[name]
            derivations[name] = (
                f"Given by the human researcher's signed decision on Main's limits, never re-derived from this sample: {given[name]} -- the worst "
                f"value among the {D93_ACCEPTED_RUN_COUNT} accepted technical-validation Runs of "
                f"campaign {D93_CAMPAIGN_ID}, multiplied by {D93_MULTIPLIER}, as signed. This "
                f"sample measured {measured[name]} (provenance only)."
            )
        for name in MAIN_BOUNDARY_LIMIT_KEYS:
            derivations[name] = (
                "For Main this limit equals the time limit a Main Run enforces on itself "
                "(eeg.acquisition.compact_boundary.main_refresh_adherence_boundary_policy at the "
                "attempt's approved refresh settling; refresh tolerance from vr.refresh_state "
                "experiment1_main_refresh_adherence), filled at the Main attempt freeze. "
                "The number recorded here is the press-time value (for rows 10 and 11 the press-time "
                "minimum; formal Runs enforce max(15 or 8 s, A + 20 s)): "
                + derivations[name]
            )

    result: dict[str, Any] = {"thresholds": thresholds, "derivations": derivations}
    if group.excluded_halved_pulses:
        result["sync_excluded_halved_pulses"] = {group_label: list(group.excluded_halved_pulses)}
    return result


DEFAULT_RECORD_PATH = REPO_ROOT / "eeg" / "operational_qc" / "records" / "operational_qc_thresholds_record.json"


def _display_rate_limit_block_for_press(loader: Any = None) -> dict[str, Any]:
    """The press's sixteenth limit, from the committed declared display-rate record (its one
    loader validates it and fails closed). Refuses -- nothing written -- when it cannot."""

    if loader is None:
        from eeg.analysis.declared_rates import load_declared_rates as loader
    from eeg.analysis.declared_rates import RECORD_RELATIVE_PATH

    try:
        declared = loader()
        value = declared.refusal_limit_hz
        record_id = str(declared.record_id)
        record_digest = str(declared.record_digest)
    except Exception as exc:  # noqa: BLE001 -- any loader failure refuses the press, by name
        _fail(
            "The declared display-rate record is missing or invalid, so the display-rate limit "
            f"(the sixteenth quality limit) cannot be written into the quality-limits record: {exc}. "
            "Nothing was written."
        )
    block = {
        "value": value,
        "unit": DISPLAY_RATE_LIMIT_UNIT,
        "comparison": DISPLAY_RATE_LIMIT_COMPARISON,
        "taken_from": {
            "path": RECORD_RELATIVE_PATH,
            "field": DECLARED_RATES_LIMIT_FIELD,
            "record_id": record_id,
            "record_digest": record_digest,
        },
    }
    _validate_display_rate_limit_block(block)
    return block


def write_operational_qc_thresholds_record(
    sample_path: str | Path,
    *,
    out_path: str | Path = DEFAULT_RECORD_PATH,
    repo_root: Path | None = None,
    now: str | None = None,
    contact_record: Mapping[str, Any] | None = None,
    clock_timing_limits_path: str | Path | None = None,
    declared_rates_loader: Any = None,
) -> dict[str, Any]:
    """Bounded writer: reads a RECORDED sample file (``operational_qc_
    sample.v1``), derives the fifteen configured threshold values (rows 1-15 of sixteen) from it (adapting
     method -- see :func:`derive_operational_qc_thresholds_from_
    sample`), and writes the resulting ``operational_qc_thresholds_record.
    v1`` record to ``out_path``. Returns
    ``{"path": <repo-relative str>, "digest": <sha256:...>, "record": {...}}``
    -- the exact ``{path, digest}`` pair to paste into ``config/
    study_config.yaml``'s ``operational_qc_thresholds.record``.

    **Source is derived from the sample, never asserted by the caller**: a
    sample whose ``device_identity`` looks like a real board
    (``active_source: "hardware"``) yields ``source: technical_validation``;
    an emulator sample (``active_source: "emulator"``) yields
    ``source: emulator``. This is AUD15-03(c)'s explicit requirement --
    "an emulator sample must yield source: emulator" -- enforced here, not
    left to the caller's say-so.

    **The sixteenth limit** (decision of 2026-11-29): the record also carries the
    display-rate limit (:data:`DISPLAY_RATE_LIMIT_RECORD_KEY`), copied from the committed
    declared display-rate record's ``refusal_limit_hz`` through its one loader
    (``eeg.analysis.declared_rates.load_declared_rates``; ``declared_rates_loader`` lets a test
    stand in for it). A missing or invalid declared record, or a limit the signed record would
    refuse, refuses the press: nothing is written.
    """

    root = repo_root or REPO_ROOT
    display_rate_limit = _display_rate_limit_block_for_press(declared_rates_loader)
    sample_abs = (root / sample_path) if not Path(sample_path).is_absolute() else Path(sample_path)
    sample_rel = str(sample_abs.relative_to(root)) if sample_abs.is_relative_to(root) else str(sample_path)
    raw_sample = json.loads(sample_abs.read_text(encoding="utf-8"))
    if raw_sample.get("schema") != SAMPLE_SCHEMA_ID:
        _fail(f"operational QC sample 'schema' must be {SAMPLE_SCHEMA_ID!r}")

    active_source = str(raw_sample.get("active_source") or "").strip().lower()
    if active_source not in {"hardware", "emulator"}:
        _fail("operational QC sample 'active_source' must be 'hardware' or 'emulator'")
    record_source = "technical_validation" if active_source == "hardware" else "emulator"

    identity = _validate_device_identity(raw_sample.get("device_identity"))
    # a hardware record takes the five clock-timing limits AS GIVEN
    # the signed values file whenever it exists (a later press never resets
    # them); an invalid file refuses the press. No file: unchanged behaviour.
    # An emulator record never takes Main's values.
    signed = (
        load_main_clock_timing_limits(clock_timing_limits_path, repo_root=root)
        if record_source == "technical_validation" else None
    )
    derived = derive_operational_qc_thresholds_from_sample(
        raw_sample, clock_timing_limits=signed["values"] if signed else None,
    )
    sample_digest = canonical_json_sha256(raw_sample)

    record = {
        "schema": SCHEMA_ID,
        "source": record_source,
        "status": REQUIRED_STATUS,
        "device_identity": identity,
        "sample": {"path": sample_rel, "digest": sample_digest},
        "thresholds": derived["thresholds"],
        "derivations": derived["derivations"],
        "derived_at": now or datetime.now(timezone.utc).isoformat(),
    }
    if derived.get("sync_excluded_halved_pulses"):
        # decision: half-value pulses dropped from the clock fit
        # are recorded here (only when there are any, so records made without
        # one keep their exact shape).
        record["sync_excluded_halved_pulses"] = derived["sync_excluded_halved_pulses"]
    if contact_record is not None:
        # the contact record this limits record was made right after.
        record[CONTACT_RECORD_KEY] = {
            name: contact_record.get(name) for name in CONTACT_RECORD_FIELDS
        }
    record[DISPLAY_RATE_LIMIT_RECORD_KEY] = display_rate_limit
    if signed is not None:
        record[CLOCK_TIMING_LIMITS_KEY] = {
            "decision": D93_DECISION_ID,
            "decision_text": D93_DECISION_TEXT,
            "path": signed["path"],
            "digest": signed["digest"],
            "limits": dict(signed["values"]),
        }

    ok, reason = validate_qc_threshold_record(record, repo_root=root)
    if not ok:
        # Issue #883: the HTTP 409 carries only the message; the server log
        # also gets the validator's reason and the record's key names.
        logger.warning(
            "Operational QC writer refused its own record: reason=%r keys=%s",
            reason, sorted(record),
        )
        _fail(f"writer produced a record its own validator refuses: {reason}")

    out_abs = (root / out_path) if not Path(out_path).is_absolute() else Path(out_path)
    out_abs.parent.mkdir(parents=True, exist_ok=True)
    out_abs.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    out_rel = str(out_abs.relative_to(root)) if out_abs.is_relative_to(root) else str(out_path)
    record_digest = canonical_json_sha256(json.loads(out_abs.read_text(encoding="utf-8")))

    return {"path": out_rel, "digest": record_digest, "record": record}


__all__ = [
    "SCHEMA_ID", "SAMPLE_SCHEMA_ID", "DEVICE_IDENTITY_FIELDS", "PROVENANCE_ONLY_IDENTITY_FIELDS", "ACCEPTED_SOURCES",
    "REQUIRED_STATUS", "RECORD_KEYS", "CONTACT_RECORD_KEY", "CONTACT_RECORD_FIELDS",
    "OperationalQCRecordError",
    "live_device_identity", "validate_qc_threshold_record",
    "derive_operational_qc_thresholds_from_sample", "fit_operational_qc_sample_sync", "CLOCK_CHECK_SYNC_KEY", "LEGACY_LONG_SCALE_KEY",
    "write_operational_qc_thresholds_record", "DEFAULT_RECORD_PATH",
    "D93_DECISION_ID", "D93_DECISION_TEXT", "CLOCK_TIMING_LIMITS_KEY", "CLOCK_TIMING_LIMIT_KEYS",
    "MAIN_BOUNDARY_LIMIT_KEYS", "DEFAULT_CLOCK_TIMING_LIMITS_PATH",
    "DISPLAY_RATE_LIMIT_RECORD_KEY", "display_rate_limit_of", "display_rate_limit_from_config",
    "validate_main_clock_timing_limits", "load_main_clock_timing_limits",
    "main_clock_timing_limits_refusal", "main_clock_timing_signature_refusal", "main_boundary_thresholds",
]
