"""headset response check and derived exclusion window (human
researcher, recorded).

Replaces the fixed 1.5 s refresh-settling exclusion window. itself
was already derived from a one-off manual observation -- "the headset's own
self-report" of its settle, over ADB
 see ``docs/PREREGISTRATION_ALIGNMENT.md``'s
entry and ``config/study_config.yaml``'s ``refresh_settling_s``. makes
that same method (drive a refresh-rate change, read the headset's own
self-report of when it settled) a routine **pre-run** step instead of a
one-off measurement frozen into a config constant: every Pre-run drives the
twelve-change sequence and reads back the browser/headset's own reported
settle for each change, exactly as
:func:`vr.browser_devtools.BrowserDevTools.set_target_rate` already does --
it POSTs ``setTargetRate(hz)`` to the page and bound-polls the page's own
``xr_state`` until it reports ``frameRate == hz``, returning
``(t_command_host_s, t_ack_host_s)``. This module treats
``t_ack - t_command`` as one measured settle value; nothing here is an
EEG-observed settle (its own caveat still applies -- this is the
headset's self-report, not a measurement of the physical display or of the
EEG channel).

**The twelve-change sequence.** Every directed transition between
72, 80, 90 and 120 Hz exactly once (``72->80->72->90->72->120->80->90->80->120
->90->120->72``; the earlier seven-change sequence is superseded; its EEG
calibration module was retired) is defined here as
:data:`HEADSET_RESPONSE_CHECK_SEQUENCE_HZ`, so this
headset-only check has no dependency on any EEG module -- it never
touches the EEG board at all.

**The rule (preregistered; the value is data):**

* twelve measured settle values, one per transition;
* ``derived_window_s = max(values) * 1.5`` (the same 50% margin used
  now applied to a live measurement instead of a frozen constant);
* **blocks** when ``max(values) > 2.0`` (equivalently, the derived window
  would exceed 3.0 s) -- :data:`SETTLE_BLOCK_THRESHOLD_S`.

**The record.** :func:`write_headset_response_check_record` persists one
durable ``headset_response_check.v1`` JSON record per headset, digest-
verified on read like ``eeg.operational_qc.contact_record``'s contact
record (the model this module follows). It carries the twelve measured
values, the derived window, pass/blocked, and is bound to **headset
identity + software identity + config fingerprint only** -- explicitly
**not** board identity ("The contact scan binds to board identity
software identity and configuration only... no headset field on the
contact record" -- the two records are deliberately disjoint on which
device identity they bind to; this resolves, "no headset field on the
contact record, no ordering rule").

**What the DevTools report format can actually measure.** The brief for the real-headset fix asked for three timestamps
per transition -- command time, reported-*visible* time, reported-*steady*
time. ``BrowserDevTools.set_target_rate`` does not, and cannot without a
protocol change, distinguish those: it bound-polls the page's own
``xr_state`` and returns the *first* poll at which ``frameRate == hz`` is
observed, as a single ``t_ack``. There is no second, later "steady" report
in the page's ``xr_state`` payload for this to read -- ``frameRate``
transitions directly from the old value to the new one in that state, with
no intermediate "visible but not yet steady" value the polling loop could
distinguish. This is a real limitation of what the page reports today, not
something this module chooses not to use: adding a genuine visible/steady
distinction would need a change to ``static/vr.html``'s own reported state
(out of scope for this fix, and outside `vr/browser_devtools.py`, which
this task is explicitly not to touch) or a caller-side heuristic invented
on top of a single ack (which would not be a real measurement, just a
guess dressed up as one). This module therefore continues to measure
exactly what its own hardware-session-1 method measured: one settle
value per transition (command time to the ack that the page itself
reports), never a fabricated second or third timestamp.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from eeg.runtime_carryover import record_runtime_current
from eeg.runtime_fingerprint import is_known_fingerprint
from vr.quest_preparation import TRACKING_MESSAGE_REASON

SCHEMA_VERSION = "headset_response_check.v1"

DEFAULT_RECORD_ROOT = Path("data") / "operational_qc" / "headset_response_checks"

#: all twelve directed transitions between 72, 80, 90 and
#: 120 Hz, every ordered pair exactly once (an Eulerian circuit; 13 entries,
#: 12 transitions). Replaces the seven-change sequence
#: ``72,120,80,90,72,90,120,80`` (its EEG calibration module was retired); this headset-only check owns the sequence now.
HEADSET_RESPONSE_CHECK_SEQUENCE_HZ: tuple[int, ...] = (
    72, 80, 72, 90, 72, 120, 80, 90, 80, 120, 90, 120, 72,
)

#: the derived exclusion window is the slowest measured settle times
#: this margin.
SETTLE_MARGIN = 1.5

#: the check blocks when the slowest measured settle exceeds this many
#: seconds (equivalently, when the derived window would exceed 3.0 s).
SETTLE_BLOCK_THRESHOLD_S = 2.0


class HeadsetResponseCheckError(RuntimeError):
    """The headset response check could not be run, evaluated, or trusted
    as read."""


class HeadsetResponseCheckBlocked(HeadsetResponseCheckError):
    """The slowest measured settle exceeded :data:`SETTLE_BLOCK_THRESHOLD_S`
 raised only by :func:`ensure_not_blocked`, never by
    :func:`run_headset_response_check` itself, which always writes and
    returns the record (blocked or not) so a blocked attempt is still
    evidence, exactly as a failing contact scan is still a written contact
    record (``eeg.operational_qc.contact_record``)."""


#:  (real-headset fix) known plain-English failure
#: sites of the real ``transition_driver`` (``vr.quest_control.
#: QuestService.set_page_refresh_rate`` / ``vr.browser_devtools.
#: BrowserDevTools.set_target_rate``), matched by substring against the
#: raised exception's own message -- never invented, only the sites those
#: two functions' own docstrings/source actually raise. Order matters:
#: first match wins, most specific first.
_KNOWN_FAILURE_STAGES: tuple[tuple[str, str], ...] = (
    ("immersive session changed during the check", "immersive session changed during the check"),
    ("no verified immersive session", "no verified immersive session"),
    ("No authorized USB ADB headset found", "no authorized USB headset"),
    ("Could not forward the Oculus Browser DevTools socket", "DevTools forward setup failed"),
    ("DevTools forward setup failed", "DevTools forward setup failed"),
    ("did not acknowledge target rate", "no report within the bounded window"),
    ("ack deadline already elapsed", "no report within the bounded window"),
    ("did not reply", "no report within the bounded window"),
    ("failed on the page", "setTargetRate failed on the page"),
    ("DevTools WebSocket transport failed", "DevTools transport failed"),
    ("DevTools socket did not reply", "no report within the bounded window"),
)


def _classify_failure_stage(exc: BaseException) -> str:
    """A plain-English stage label for a failing ``transition_driver`` call,
    classified by substring match against known failure sites (see
    :data:`_KNOWN_FAILURE_STAGES`) -- never a stage this check cannot
    actually reach. Falls back to the exception's own class name and
    message when nothing known matches, rather than inventing a label."""

    message = str(exc)
    for needle, stage in _KNOWN_FAILURE_STAGES:
        if needle in message:
            return stage
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


#: Plain-English names of the stages of one run. The running stage
#: is exposed by the server (:class:`D50Progress`) and the same words name a
#: failure on the Pre-run row and in the Pre-run console.
STAGE_PREPARING = "preparing the headset"
STAGE_ENTERING = "entering the immersive view"
STAGE_WHITE = "checking the screen is white"
STAGE_CHANGES = "making the twelve refresh-rate changes"
STAGE_LEAVING = "leaving the immersive view"
D50_STAGES = (STAGE_PREPARING, STAGE_ENTERING, STAGE_WHITE, STAGE_CHANGES, STAGE_LEAVING)
TOTAL_CHANGES = len(HEADSET_RESPONSE_CHECK_SEQUENCE_HZ) - 1


class D50Progress:
    """Server-held progress of the run that is executing right now
the running stage and how many of the twelve changes are
    done. It lives on the server so a reloaded or second browser sees the
    same thing the pressing browser sees. Thread-safe: the worker thread
    updates it, request handlers read it."""

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self._lock = threading.Lock()
        self._monotonic = monotonic
        self._wall = wall
        self._active = False
        self._stage: str | None = None
        self._changes_done = 0
        self._started_mono = 0.0
        self._started_wall = 0.0

    def start(self) -> None:
        with self._lock:
            self._active = True
            self._stage = STAGE_PREPARING
            self._changes_done = 0
            self._started_mono = self._monotonic()
            self._started_wall = self._wall()

    def set_stage(self, stage: str) -> None:
        with self._lock:
            if self._active:
                self._stage = stage

    def set_changes_done(self, done: int) -> None:
        with self._lock:
            if self._active:
                self._changes_done = max(0, min(int(done), TOTAL_CHANGES))

    def end(self) -> None:
        with self._lock:
            self._active = False
            self._stage = None

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def snapshot(self, estimated_total_s: float | None = None) -> dict[str, Any] | None:
        """``None`` when no run is executing, else the running stage
        ``changes_done`` of ``changes_total``, the start time, the elapsed
        seconds and - when ``estimated_total_s`` (the duration of the last
        successful check) is known - the estimated remaining seconds and
        finish time. ``estimated_total_s`` ``None`` means "no estimate yet"."""
        with self._lock:
            if not self._active:
                return None
            elapsed = max(0.0, self._monotonic() - self._started_mono)
            snap: dict[str, Any] = {
                "stage": self._stage,
                "changes_done": self._changes_done,
                "changes_total": TOTAL_CHANGES,
                "started_at": datetime.fromtimestamp(self._started_wall, timezone.utc).isoformat(),
                "elapsed_s": round(elapsed, 1),
                "estimated_total_s": None,
                "estimated_remaining_s": None,
                "estimated_finish_at": None,
            }
            if estimated_total_s is not None and estimated_total_s > 0:
                remaining = max(0.0, float(estimated_total_s) - elapsed)
                snap["estimated_total_s"] = round(float(estimated_total_s), 1)
                snap["estimated_remaining_s"] = round(remaining, 1)
                snap["estimated_finish_at"] = datetime.fromtimestamp(
                    self._wall() + remaining, timezone.utc
                ).isoformat()
            return snap


class ImmersiveSessionChanged(RuntimeError):
    """review: another immersive entry (Start, a sandbox launch
    the flight-deck Enter immersive, Diagnostics calibration) recorded its
    own needle while the self-contained check was running. Raised by
    the check's bound driver BEFORE the next refresh-rate change is sent, so
    no change ever reaches a page the check did not open."""


class HeadsetResponseSequenceFailed(HeadsetResponseCheckError):
    """Raised by :func:`drive_headset_response_sequence` when
    ``transition_driver`` fails partway through the sequence (typically
    :class:`vr.browser_devtools.DevToolsError`, itself a ``RuntimeError``).

    Carries everything needed to write a partial, explicitly-incomplete
    record and to explain the failure in plain English without re-deriving
    it: ``partial_measurements`` (the transitions that succeeded before the
    failure), ``failed_transition`` (``{"from_hz", "to_hz"}`` of the
    transition that failed), ``failed_stage`` (a plain-English stage label,
    see :func:`_classify_failure_stage`), and ``error`` (the underlying
    exception's own message text, unmodified). ``partial_record`` is set
    after the caller (``run_headset_response_check``) has written the
    partial record, so a route handler can return it without re-reading
    disk."""

    def __init__(
        self,
        message: str,
        *,
        partial_measurements: list[dict[str, Any]],
        failed_transition: dict[str, Any],
        failed_stage: str,
        error: str,
    ) -> None:
        super().__init__(message)
        self.partial_measurements = partial_measurements
        self.failed_transition = failed_transition
        self.failed_stage = failed_stage
        self.error = error
        self.partial_record: dict[str, Any] | None = None
        #: Set when the partial record could not be persisted (e.g. OSError);
        #: the measurements are still on ``partial_measurements``.
        self.partial_record_error: str | None = None


def _canonical_json_sha256(body: Mapping[str, Any]) -> str:
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _headset_identity(state: Any) -> dict[str, Any]:
    """The one -style identity fact this record binds to on the headset
    side: the Quest's own ``hardware_identifier``, read from live VR device
    state (``state.vr_device.state.hardware_identifier``) -- the same field
    ``eeg.operational_qc.qc_record.live_device_identity`` reads as
    ``quest_serial``. ``None`` when ``state`` is not supplied or the field
    is not currently known -- a check run with no identity available cannot
    be written (see :func:`write_headset_response_check_record`)."""

    quest_serial = None
    try:
        quest_serial = state.vr_device.state.hardware_identifier
    except AttributeError:
        quest_serial = None
    identity: dict[str, Any] = {"quest_serial": quest_serial}
    if is_emulated(state):
        if not quest_serial:
            identity["quest_serial"] = _emulator_serial(state)
        identity["emulated"] = True
    return identity


def is_emulated(state: Any) -> bool:
    """True only when the Quest emulator is demonstrably the source (strict
    ``is True`` so a fake/unset attribute never marks a real record)."""

    try:
        if state.quest.is_emulator_enabled is True:
            return True
    except AttributeError:
        pass
    try:
        return state.vr_device.state.emulated is True
    except AttributeError:
        return False


def _emulator_serial(state: Any) -> str | None:
    try:
        serial = state.quest.emulator.serial
    except AttributeError:
        return None
    return serial if isinstance(serial, str) and serial else None


def source_of_state(state: Any) -> str:
    """``"emulator"`` or ``"hardware"``: THE one source determination, shared by
    the record writer (``emulated`` flag), Arm's immersive requirement and the
    Pre-run routes."""

    return "emulator" if is_emulated(state) else "hardware"


#: Public name: the Pre-run route checks the SAME identity the record will
#: bind to before it drives the headset at all.
headset_identity = _headset_identity


def _software_identity(state: Any) -> dict[str, Any]:
    """The same ``commit_sha`` fact ``eeg.operational_qc.qc_record.
    live_device_identity`` reads as software identity
    (``state.backend_boot_identity.boot_source_commit``)."""

    commit_sha = None
    runtime_fingerprint = None
    try:
        commit_sha = state.backend_boot_identity.boot_source_commit
    except AttributeError:
        commit_sha = None
    try:
        value = state.backend_boot_identity.boot_runtime_fingerprint
        runtime_fingerprint = value if is_known_fingerprint(value) else None
    except AttributeError:
        runtime_fingerprint = None
    # ``commit_sha`` is provenance; currency is judged by
    # ``runtime_fingerprint`` (``eeg.runtime_fingerprint``).
    return {"commit_sha": commit_sha, "runtime_fingerprint": runtime_fingerprint}


def _live_config_fingerprint() -> str | None:
    try:
        from eeg.study_config import fingerprint

        return fingerprint()
    except Exception:
        return None


def drive_headset_response_sequence(
    transition_driver: Callable[[int], tuple[float, float]],
    *,
    sequence_hz: Sequence[int] = HEADSET_RESPONSE_CHECK_SEQUENCE_HZ,
) -> list[dict[str, Any]]:
    """Drive every transition of ``sequence_hz`` through ``transition_driver``
    (the lane-B calibration driver interface: ``Callable[[int], tuple[float,
    float]]`` returning ``(t_command_host_s, t_ack_host_s)`` -- the same
    signature ``vr.browser_devtools.BrowserDevTools.set_target_rate`` and
    ``vr.quest_control.QuestService.set_page_refresh_rate`` already use).

    The first rate in ``sequence_hz`` is commanded first (a pre-roll, not a
    measured transition -- there is no "from" rate before it), then every
    subsequent rate is one measured transition. Returns one dict per
    transition: ``{"from_hz", "to_hz", "settle_s"}``, where ``settle_s`` is
    ``t_ack - t_command`` for that transition, never negative (clamped to
    ``0.0`` if a driver's clock skew would otherwise make it appear so).

    Raises :class:`HeadsetResponseSequenceFailed` if ``transition_driver``
    fails partway through (typically on a real headset:
    :class:`vr.browser_devtools.DevToolsError`) -- this function drives the
    sequence, it does not swallow a transition failure, but it never
    discards the measurements collected before the failure: they are
    carried on the raised exception as ``partial_measurements`` so a caller
    (:func:`run_headset_response_check`) can still write them as evidence."""

    if len(sequence_hz) < 2:
        raise HeadsetResponseCheckError(
            "A headset response check sequence needs at least one transition "
            f"(two rates); got {list(sequence_hz)!r}."
        )
    measurements: list[dict[str, Any]] = []
    current_rate = int(sequence_hz[0])
    try:
        transition_driver(current_rate)
    except Exception as exc:
        raise HeadsetResponseSequenceFailed(
            f"Headset response check failed before any transition could be "
            f"measured, commanding the pre-roll rate {current_rate} Hz "
            f"({_classify_failure_stage(exc)}): {exc}",
            partial_measurements=[],
            failed_transition={"from_hz": None, "to_hz": current_rate},
            failed_stage=_classify_failure_stage(exc),
            error=str(exc),
        ) from exc
    for to_hz in sequence_hz[1:]:
        from_hz = current_rate
        try:
            t_command, t_ack = transition_driver(int(to_hz))
        except Exception as exc:
            raise HeadsetResponseSequenceFailed(
                f"Headset response check failed on transition {from_hz}->"
                f"{int(to_hz)} Hz ({_classify_failure_stage(exc)}): {exc} "
                f"-- {len(measurements)} of "
                f"{len(HEADSET_RESPONSE_CHECK_SEQUENCE_HZ) - 1} transitions "
                f"measured before the failure.",
                partial_measurements=measurements,
                failed_transition={"from_hz": from_hz, "to_hz": int(to_hz)},
                failed_stage=_classify_failure_stage(exc),
                error=str(exc),
            ) from exc
        settle_s = max(0.0, float(t_ack) - float(t_command))
        measurements.append({
            "from_hz": int(from_hz),
            "to_hz": int(to_hz),
            "settle_s": round(settle_s, 6),
        })
        current_rate = int(to_hz)
    return measurements


def evaluate_headset_response_measurements(values: Sequence[float]) -> dict[str, Any]:
    """The rule applied to the twelve measured settle values: derived
    window = slowest * 1.5, blocked when slowest > 2.0 s. Raises
    :class:`HeadsetResponseCheckError` if ``values`` is not exactly the
    twelve the sequence produces -- this evaluator never silently
    judges a partial or padded set."""

    values = list(values)
    expected = len(HEADSET_RESPONSE_CHECK_SEQUENCE_HZ) - 1
    if len(values) != expected:
        raise HeadsetResponseCheckError(
            f"Headset response check needs exactly {expected} measured settle "
            f"values (one per transition), got {len(values)}."
        )
    numeric = [float(v) for v in values]
    slowest = max(numeric)
    window = round(slowest * SETTLE_MARGIN, 6)
    blocked = slowest > SETTLE_BLOCK_THRESHOLD_S
    message = None
    if blocked:
        message = (
            f"Headset response check BLOCKED: slowest measured settle "
            f"{slowest:.3f} s exceeds the {SETTLE_BLOCK_THRESHOLD_S:.1f} s cap "
            f"(derived window would be {window:.3f} s at x{SETTLE_MARGIN:g} margin)."
        )
    return {
        "measured_settle_s": [round(v, 6) for v in numeric],
        "slowest_settle_s": round(slowest, 6),
        "derived_window_s": window,
        "margin": SETTLE_MARGIN,
        "block_threshold_s": SETTLE_BLOCK_THRESHOLD_S,
        "blocked": blocked,
        "block_message": message,
    }


def ensure_not_blocked(record: Mapping[str, Any]) -> None:
    """Raise :class:`HeadsetResponseCheckBlocked` (message names the
    measured value) if ``record`` is blocked; otherwise a no-op.
    Callers that want fail-closed behaviour (rather than reading
    ``record["blocked"]`` themselves) use this."""

    if record.get("blocked"):
        raise HeadsetResponseCheckBlocked(
            str(record.get("block_message") or "Headset response check blocked.")
        )


def write_headset_response_check_record(
    measurements: Sequence[Mapping[str, Any]],
    evaluation: Mapping[str, Any] | None = None,
    *,
    state: Any = None,
    data_root: str | Path | None = None,
    timestamp: str | None = None,
    complete: bool = True,
    failed_stage: str | None = None,
    error: str | None = None,
    failed_transition: Mapping[str, Any] | None = None,
    immersive_session: Mapping[str, Any] | None = None,
    headset_preparation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Write one durable headset response check record, bound to headset
    identity + software identity + config fingerprint -- never board
    identity (see module docstring). Raises :class:`HeadsetResponseCheckError`
    if no headset identity (``quest_serial``) is currently known: a record
    with nothing to bind it to could never be read back correctly, exactly
    as ``eeg.operational_qc.contact_record.write_contact_record`` refuses to
    write with no ``connection_identity``.

     (real-headset fix) when a real ``transition_driver``
    fails partway through the twelve-change sequence, the caller
    (:func:`run_headset_response_check`) still needs to write whatever
    measurements were collected before the failure, so that evidence is not
    silently lost -- pass ``complete=False`` with ``evaluation=None`` and the
    ``failed_stage``/``error``/``failed_transition`` triple in that case. The
    written record then carries ``"complete": False`` plus those three
    fields instead of the evaluation-derived fields (``measured_settle_s``,
    ``slowest_settle_s``, ``derived_window_s``, ``margin``,
    ``block_threshold_s``, ``blocked``, ``block_message``), which do not
    apply to a set of measurements shorter than the full twelve. ``complete``
    and ``evaluation`` must agree (``complete=True`` needs an ``evaluation``;
    ``complete=False`` must not be given one) -- this function refuses a
    call that would otherwise write a record no reader could interpret.

    Hardware session 7: ``immersive_session`` (optional, additive) is the
    provenance of the immersive session the check itself entered and left
    (:func:`run_headset_response_check_in_immersive`) -- check id, entry
    stage, exit outcome and the timed steps. Written as-is under
    ``"immersive_session"``; absent when not supplied (older records and the
    bare :func:`run_headset_response_check` primitive)."""

    headset_identity = _headset_identity(state)
    quest_serial = headset_identity["quest_serial"]
    if not quest_serial:
        raise HeadsetResponseCheckError(
            "Cannot write a headset response check record: no headset "
            "identity (quest_serial) is available from live VR device state."
        )
    if complete and evaluation is None:
        raise HeadsetResponseCheckError(
            "write_headset_response_check_record: a complete record needs "
            "an evaluation (pass complete=False for a partial/incomplete "
            "record)."
        )
    if not complete and evaluation is not None:
        raise HeadsetResponseCheckError(
            "write_headset_response_check_record: an incomplete record "
            "(complete=False) must not carry an evaluation."
        )

    measured_at = timestamp or datetime.now(timezone.utc).isoformat()
    body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "measured_at": measured_at,
        "headset_identity": headset_identity,
        "software_identity": _software_identity(state),
        "config_fingerprint": _live_config_fingerprint(),
        "sequence_hz": list(HEADSET_RESPONSE_CHECK_SEQUENCE_HZ),
        "measurements": [dict(m) for m in measurements],
        "complete": bool(complete),
    }
    if complete:
        body.update({
            "measured_settle_s": evaluation["measured_settle_s"],
            "slowest_settle_s": evaluation["slowest_settle_s"],
            "derived_window_s": evaluation["derived_window_s"],
            "margin": evaluation["margin"],
            "block_threshold_s": evaluation["block_threshold_s"],
            "blocked": evaluation["blocked"],
            "block_message": evaluation["block_message"],
        })
    else:
        body.update({
            "failed_stage": failed_stage,
            "error": error,
            "failed_transition": dict(failed_transition) if failed_transition else None,
        })
    if immersive_session is not None:
        body["immersive_session"] = dict(immersive_session)
    if headset_preparation is not None:
        # additive: the headset's preparation state at the check.
        body["headset_preparation"] = dict(headset_preparation)
    if headset_identity.get("emulated"):
        # Emulator-sourced: settle values are synthetic, never hardware
        # evidence. Real records carry none of these keys (unchanged).
        body["emulated"] = True
        body["source"] = "quest_headset_emulator"
    digest = _canonical_json_sha256(body)
    record = {**body, "record_digest": digest}

    root = Path(data_root) if data_root is not None else DEFAULT_RECORD_ROOT
    directory = root / str(quest_serial)
    directory.mkdir(parents=True, exist_ok=True)
    safe_timestamp = measured_at.replace(":", "").replace("+00:00", "Z")
    path = directory / f"{safe_timestamp}.json"
    temp = directory / f".{safe_timestamp}.json.tmp"
    temp.write_text(json.dumps(record, sort_keys=True, indent=2), encoding="utf-8")
    temp.replace(path)
    return record


def run_headset_response_check(
    quest: Any,
    *,
    state: Any = None,
    transition_driver: Callable[[int], tuple[float, float]] | None = None,
    data_root: str | Path | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Drive the twelve-change sequence, evaluate it, and write the
    durable record -- the one call a Pre-run route (or a test) needs.

    ``transition_driver`` defaults to ``quest.set_page_refresh_rate`` (the
    real headset path, over DevTools/ADB); a test supplies a synthetic one
    with injected ``(t_command, t_ack)`` pairs. This function never raises
    on a blocked result -- it always writes and returns the record (see
    :class:`HeadsetResponseCheckBlocked`'s own docstring); a caller that
    wants fail-closed behaviour calls :func:`ensure_not_blocked` on the
    returned record.

     (real-headset fix) if ``transition_driver``
    fails partway through the sequence (typically a real headset raising
    :class:`vr.browser_devtools.DevToolsError` -- no verified immersive
    session, a DevTools forward failure, or no report within the bounded
    window), the transitions measured so far are never silently discarded.
    This function writes them as an explicit, incomplete
    (``"complete": False``) record -- naming the failed stage and the
    underlying error -- before re-raising
    :class:`HeadsetResponseSequenceFailed` with that written record attached
    as ``exc.partial_record``, so a caller (the Pre-run route) can return
    both the plain-English failure and the evidence in one response instead
    of a bare 500."""

    driver = transition_driver if transition_driver is not None else quest.set_page_refresh_rate
    try:
        measurements = drive_headset_response_sequence(driver)
    except HeadsetResponseSequenceFailed as exc:
        try:
            exc.partial_record = write_headset_response_check_record(
                exc.partial_measurements,
                None,
                state=state,
                data_root=data_root,
                timestamp=timestamp,
                complete=False,
                failed_stage=exc.failed_stage,
                error=exc.error,
                failed_transition=exc.failed_transition,
            )
        except (HeadsetResponseCheckError, OSError) as write_exc:
            # No headset identity available, another write-time refusal, or
            # a filesystem failure (OSError). The original sequence failure
            # is still the thing to report; do not mask it behind a
            # secondary write error, and say plainly that the partial
            # evidence was not saved (it remains on the exception).
            exc.partial_record = None
            exc.partial_record_error = str(write_exc)
            if isinstance(write_exc, OSError):
                exc.args = (
                    f"{exc} -- the partial record could not be saved: {write_exc}",
                )
        raise
    evaluation = evaluate_headset_response_measurements(
        [m["settle_s"] for m in measurements]
    )
    return write_headset_response_check_record(
        measurements, evaluation, state=state, data_root=data_root, timestamp=timestamp,
    )


def _preparation_block(quest: Any) -> dict[str, Any] | None:
    """The additive ``headset_preparation`` block for the check record
    ``None`` when this quest object has no preparation service."""
    try:
        return quest.preparation.record_block()
    except Exception:  # noqa: BLE001 -- a record block must never break the check
        return None


def _tracking_dialog_reason(quest: Any) -> str | None:
    """The plain tracking-message reason when the Guardian tracking dialog is
    up, else ``None`` (never raises)."""
    try:
        return TRACKING_MESSAGE_REASON if quest.preparation.dialog_visible() else None
    except Exception:  # noqa: BLE001
        return None


def run_headset_response_check_in_immersive(
    quest: Any,
    *,
    state: Any = None,
    send_exit: Callable[[str], int],
    transition_driver: Callable[[int], tuple[float, float]] | None = None,
    data_root: str | Path | None = None,
    timestamp: str | None = None,
    exit_confirm_timeout_s: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    progress: "D50Progress | None" = None,
) -> dict[str, Any]:
    """The self-contained Pre-run run (, human
    researcher: "Pre-run should be self-contained"; folds the
    old separate "Headset immersive check" into it).

    On the real Quest a refresh-rate change needs a verified immersive
    session (``QuestService.set_page_refresh_rate`` refuses with "no
    verified immersive session" otherwise), and nothing else on Pre-run
    leaves one open. So this check provides its own, using only sequences
    that already exist -- NO new entry path:

    1. the headset-prepared verification (read-only: the preparation
       is applied once at connect and is never applied or restored here), USB
       debugging authorised, reverse tunnel for 127.0.0.1:8000
       (:func:`vr.immersive_check.prepare_headset_for_entry`);
    2. ``quest.launch_and_enter_immersive(check page, relaunch=True)`` -- the
       same call ``eeg/app_runtime/protocol_bridge.py``
       ``enter_immersive_for_experiment`` makes for every Run -- confirmed
       by the same predicate the conductor uses
       (:func:`vr.quest_control.immersive_entry_confirmed`). Ledger:
       this caller passes ``allow_browser_recovery`` as a LIVE check that no
       Run is recording (:func:`vr.quest_control.run_recording_in_progress`
       on ``state``; no ``state`` counts as recording), so a page that loads
       but never answers is cleared by ONE browser force-stop and ONE
       re-entry -- never while a Run's SD session is open;
    3. the white-screen check: a screen-grab judged by ``is_white_scene``
       with the named pass marks in ``vr.immersive_check_settings``
       (:func:`vr.immersive_check.judge_white_scene`);
    4. the twelve-change sequence
       (:func:`drive_headset_response_sequence`, default driver
       ``quest.set_page_refresh_rate``);
    5. the page-level exit (``xrSession.end``), confirmed by the page's own
       report, re-sent once; the browser is never force-stopped and no extra
       ``am start`` is issued
       (:func:`vr.immersive_check.leave_immersive_page_level`).

    The record is written exactly as :func:`run_headset_response_check`
    writes it (complete pass / complete blocked / incomplete with the failed
    stage), plus an additive ``immersive_session`` block that carries
    ``entry_verified``, ``white`` (``seen`` and the measured values) and
    ``duration_s``. Arm's immersive requirement reads that block
    (:func:`immersive_requirement_refusal_text`) there is no second record
    type. When preparation, entry or the white-screen check fails, no
    refresh-rate change is sent and the incomplete record's ``failed_stage``
    names that stage plainly. An exit that cannot be confirmed does not change
    the verdict (the measurement was taken inside a verified session); it
    is recorded as ``exit: "unconfirmed"``.

    ``progress`` (optional) is told the running stage and the number of
    changes done, for the server-held progress the Pre-run row shows.

    Raises :class:`HeadsetResponseSequenceFailed` (with ``partial_record``
    attached) for every failure, including an unexpected exception, so the
    route never answers a bare 500. No marker is written to any EEG stream
    and no sandbox session is created: the check page is addressed by its own
    id on the WebSocket only."""

    from vr.immersive_check import (
        EXIT_CONFIRM_TIMEOUT_S,
        check_page_url,
        judge_white_scene,
        leave_immersive_page_level,
        prepare_headset_for_entry,
    )
    from vr.immersive_check_settings import STIMULUS_DISPLAY_COLOUR
    from vr.quest_control import immersive_entry_confirmed

    check_id = f"d50check-{uuid.uuid4().hex[:12]}"
    steps: list[dict[str, Any]] = []
    t_start = clock()
    session: dict[str, Any] = {
        "check_id": check_id,
        "entry_stage": None,
        "entry_message": None,
        "entry_verified": False,
        "white": None,
        "exit": "not_entered",
        "steps": steps,
    }

    def note_stage(stage: str) -> None:
        if progress is not None:
            progress.set_stage(stage)

    def step(name: str, result: str, detail: Any, t0: float) -> None:
        steps.append(
            {"step": name, "result": result, "detail": detail, "duration_s": round(clock() - t0, 3)}
        )

    def failed(stage: str, reason: str) -> HeadsetResponseSequenceFailed:
        return HeadsetResponseSequenceFailed(
            f"Headset response check stopped before any refresh-rate change ({stage}): {reason}",
            partial_measurements=[],
            failed_transition=None,
            failed_stage=stage,
            error=reason,
        )

    if progress is not None:
        progress.start()
    driver = transition_driver
    entered = False
    measurements: list[dict[str, Any]] | None = None
    failure: HeadsetResponseSequenceFailed | None = None
    try:
        note_stage(STAGE_PREPARING)
        blocked = prepare_headset_for_entry(quest, step, clock=clock)
        if blocked is not None:
            failure = failed(*blocked)
        else:
            note_stage(STAGE_ENTERING)
            t0 = clock()
            if quest.is_emulator_enabled:
                quest.update_emulator_condition(visual_state=STIMULUS_DISPLAY_COLOUR)
            quest.clear_page_report()
            from vr.quest_control import run_recording_in_progress

            entry = quest.launch_and_enter_immersive(
                check_page_url(check_id), relaunch=True, attempt=1,
                # Ledger: evaluated at the moment of the force-stop.
                allow_browser_recovery=lambda: not run_recording_in_progress(state),
            )
            entered = immersive_entry_confirmed(entry)
            if not entered:
                dialog = _tracking_dialog_reason(quest)
                if dialog is not None:
                    entry = {**entry, "message": dialog}
            session["entry_verified"] = bool(entered)
            session["entry_stage"] = entry.get("stage")
            session["entry_message"] = entry.get("message")
            step("enter_immersive", "ok" if entered else "error", entry.get("message") or entry.get("stage"), t0)
            if not entered:
                stage = entry.get("stage") or entry.get("status") or "unknown"
                failure = failed(
                    f"immersive entry failed at stage {stage!r}",
                    entry["message"] if entry.get("message") == TRACKING_MESSAGE_REASON else
                    "no verified immersive session -- the headset did not enter immersive mode "
                    "through the experiment's own entry sequence "
                    f"(stage {stage!r}): {entry.get('message') or 'no detail'}",
                )
            else:
                # review: bind every refresh-rate change to THIS
                # check's page. The needle recorded by the verified entry is
                # captured now; each change is sent to it explicitly, and
                # fails closed (before anything is sent) if any other entry
                # has since recorded a different needle -- the sequence then
                # ends as an incomplete record, never a complete pass.
                captured_needle = getattr(quest, "_immersive_needle", None)
                session["needle"] = captured_needle

                # the white-screen check, before any change.
                note_stage(STAGE_WHITE)
                serial = _headset_identity(state).get("quest_serial") or "unidentified_headset"
                root = Path(data_root) if data_root is not None else DEFAULT_RECORD_ROOT
                try:
                    white = judge_white_scene(
                        quest, check_id=check_id, directory=root / str(serial), step=step, clock=clock,
                    )
                except Exception as exc:
                    step("white_scene", "error", f"{type(exc).__name__}: {exc}", clock())
                    white = {
                        "seen": False, "fraction_white": None, "mean_brightness": None,
                        "screenshot_path": None,
                        "reason": f"The headset screen could not be judged: {type(exc).__name__}: {exc}",
                    }
                reason = white.pop("reason", None)
                session["white"] = white
                if not white["seen"]:
                    failure = failed("white-screen check", reason or "the headset did not show the white stimulus")
                else:
                    inner = driver
                    if inner is None:
                        if captured_needle:
                            def inner(hz: int) -> tuple[float, float]:
                                return quest.set_page_refresh_rate(hz, needle=captured_needle)
                        else:
                            inner = quest.set_page_refresh_rate

                    calls = {"n": 0}

                    def driver(hz: int) -> tuple[float, float]:
                        current = getattr(quest, "_immersive_needle", None)
                        if current != captured_needle:
                            raise ImmersiveSessionChanged(
                                "immersive session changed during the check: another immersive entry "
                                "(Start, a sandbox launch, Enter immersive or Diagnostics) took over the "
                                f"headset, so no further refresh-rate change was sent (check page needle "
                                f"{captured_needle!r}, now {current!r})"
                            )
                        result = inner(hz)
                        calls["n"] += 1
                        if progress is not None:
                            # The first call is the pre-roll rate, not a change.
                            progress.set_changes_done(calls["n"] - 1)
                        return result

                    note_stage(STAGE_CHANGES)
                    try:
                        measurements = drive_headset_response_sequence(driver)
                    except HeadsetResponseSequenceFailed as exc:
                        failure = exc
    except Exception as exc:  # never a bare 500: recorded as an incomplete check
        step("unexpected_error", "error", f"{type(exc).__name__}: {exc}", clock())
        failure = HeadsetResponseSequenceFailed(
            f"Headset response check stopped on an unexpected error: {type(exc).__name__}: {exc}",
            partial_measurements=list(measurements or []),
            failed_transition=None,
            failed_stage=f"unexpected error ({type(exc).__name__})",
            error=str(exc),
        )
    finally:
        if entered:
            note_stage(STAGE_LEAVING)
            exit_kwargs: dict[str, Any] = {"clock": clock, "sleep": sleep}
            exit_kwargs["exit_confirm_timeout_s"] = (
                EXIT_CONFIRM_TIMEOUT_S if exit_confirm_timeout_s is None else exit_confirm_timeout_s
            )
            # The exit goes to the check's own page (addressed by check_id);
            # the needle is cleared only if it is still the check's own --
            # never one a later entry recorded (review).
            exit_kwargs["owned_needle"] = session.get("needle")
            try:
                confirmed = leave_immersive_page_level(quest, check_id, send_exit, step, **exit_kwargs)
            except Exception as exc:  # pragma: no cover - defensive
                step("exit_immersive_error", "error", f"{type(exc).__name__}: {exc}", clock())
                confirmed = False
            last = steps[-1]["result"] if steps else None
            session["exit"] = "emulated" if (confirmed and last == "emulated") else (
                "confirmed" if confirmed else "unconfirmed"
            )
        session["duration_s"] = round(clock() - t_start, 1)
        if progress is not None:
            progress.end()

    preparation_block = _preparation_block(quest)
    if failure is not None:
        try:
            failure.partial_record = write_headset_response_check_record(
                failure.partial_measurements,
                None,
                state=state,
                data_root=data_root,
                timestamp=timestamp,
                complete=False,
                failed_stage=failure.failed_stage,
                error=failure.error,
                failed_transition=failure.failed_transition,
                immersive_session=session,
                headset_preparation=preparation_block,
            )
        except (HeadsetResponseCheckError, OSError) as write_exc:
            failure.partial_record = None
            failure.partial_record_error = str(write_exc)
            if isinstance(write_exc, OSError):
                failure.args = (
                    f"{failure} -- the partial record could not be saved: {write_exc}",
                )
        raise failure

    evaluation = evaluate_headset_response_measurements(
        [m["settle_s"] for m in measurements or []]
    )
    return write_headset_response_check_record(
        measurements or [], evaluation, state=state, data_root=data_root, timestamp=timestamp,
        immersive_session=session, headset_preparation=preparation_block,
    )


# ---------------------------------------------------------------------------
# Newest-record readers: Arm's immersive requirement, the "last
# failure" a reloaded browser shows, and the duration estimate.
# ---------------------------------------------------------------------------


def _record_source(record: Mapping[str, Any]) -> str:
    """``"emulator"`` for an emulator-sourced record, else ``"hardware"``
    (the same strict ``emulated`` flag :func:`write_headset_response_check_record`
    writes; real records carry no such key)."""
    return "emulator" if record.get("emulated") is True else "hardware"


def _verified_records_newest_first(
    quest_serial: str | None, data_root: str | Path | None
) -> list[dict[str, Any]]:
    if not quest_serial:
        return []
    root = Path(data_root) if data_root is not None else DEFAULT_RECORD_ROOT
    directory = root / str(quest_serial)
    if not directory.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in reversed(sorted(p for p in directory.glob("*.json") if not p.name.startswith("."))):
        try:
            out.append(_read_verified_record(path, str(quest_serial)))
        except HeadsetResponseCheckError:
            continue
    return out


def _newest_record_file_unverifiable(
    quest_serial: str | None, data_root: str | Path | None
) -> str | None:
    """Fail-closed helper: the file name of the newest record
    file for ``quest_serial`` if it cannot be read / fails its digest, serial or
    schema check, else ``None``. Arm refuses on it rather than silently falling
    back to an older passing record."""
    if not quest_serial:
        return None
    root = Path(data_root) if data_root is not None else DEFAULT_RECORD_ROOT
    directory = root / str(quest_serial)
    if not directory.is_dir():
        return None
    files = sorted(p for p in directory.glob("*.json") if not p.name.startswith("."))
    if not files:
        return None
    try:
        _read_verified_record(files[-1], str(quest_serial))
    except HeadsetResponseCheckError:
        return files[-1].name
    return None


def find_latest_attempt(
    quest_serial: str | None, *, data_root: str | Path | None = None
) -> dict[str, Any] | None:
    """The newest digest-verified record of ANY completeness (complete
    blocked or incomplete) for ``quest_serial``, or ``None``."""
    records = _verified_records_newest_first(quest_serial, data_root)
    return records[0] if records else None


def last_successful_duration_s(
    quest_serial: str | None, *, data_root: str | Path | None = None
) -> float | None:
    """How long the last successful (complete, not blocked) run took
    from its ``immersive_session.duration_s``; ``None`` when there is none
    ("no estimate yet")."""
    for record in _verified_records_newest_first(quest_serial, data_root):
        if record.get("complete", True) is not True or record.get("blocked"):
            continue
        duration = (record.get("immersive_session") or {}).get("duration_s")
        if isinstance(duration, (int, float)) and duration > 0:
            return float(duration)
    return None


def immersive_requirement_satisfied(record: Mapping[str, Any] | None) -> bool:
    """a record satisfies Arm's immersive requirement when its
    immersive session shows the entry verified AND the white stimulus seen.
    Records written before carry neither and therefore do not satisfy it."""
    session = (record or {}).get("immersive_session")
    if not isinstance(session, Mapping):
        return False
    white = session.get("white")
    return session.get("entry_verified") is True and isinstance(white, Mapping) and white.get("seen") is True


def immersive_requirement_refusal_text(
    headset_serial: str | None, source: str, *, data_root: str | Path | None = None
) -> str | None:
    """The headset response requirement (replacing the retired separate Headset
    immersive check record) ``None`` when the NEWEST record for this
    headset serial and source (``"hardware"`` or ``"emulator"``) shows the
    immersive entry verified and the white screen seen, otherwise a
    plain-English refusal that names the fix. Identity-bound like
    deliberately no expiry. A later run that stopped at entry or at the
    white-screen check withdraws an earlier pass (the newest record decides)."""
    if not headset_serial:
        return (
            "The pre-run checks do not pass: no headset identity (serial) is known yet, so there is no "
            "headset response check on record. Fix: connect the headset (Preparation step 2), run the "
            "headset response check (step 4), then press Start or Resume again."
        )
    unverifiable = _newest_record_file_unverifiable(headset_serial, data_root)
    if unverifiable is not None:
        return (
            "The pre-run checks do not pass: the newest headset response check record for this headset could not be "
            f"read or failed its digest check ({unverifiable}), so an older passing record is not "
            "trusted. Fix: press the headset response check on Preparation (step 4) again, wait for it "
            "to pass, then press Start or Resume again."
        )
    latest = None
    for record in _verified_records_newest_first(headset_serial, data_root):
        if _record_source(record) == source:
            latest = record
            break
    if latest is not None and immersive_requirement_satisfied(latest):
        return None
    if latest is None:
        why = " No headset response check has been run for it."
    elif isinstance(latest.get("immersive_session"), Mapping) and "white" in latest["immersive_session"]:
        stage = latest.get("failed_stage")
        why = (
            f" The last headset response check stopped at: {stage}."
            if stage else " The last headset response check did not show a verified immersive entry and a white screen."
        )
    else:
        why = " The last headset response check on record predates the combined check; run it again."
    return (
        f"The pre-run checks do not pass: there is no headset response check on record for this {source} headset "
        f"showing the immersive view entered and the white screen seen.{why} "
        "Fix: press the headset response check on Preparation (step 4), wait for it to pass, "
        "then press Start or Resume again."
    )


def _read_verified_record(path: Path, quest_serial: str) -> dict[str, Any]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HeadsetResponseCheckError(
            f"Headset response check record {path} could not be read: {exc}"
        ) from exc
    body = {k: v for k, v in record.items() if k != "record_digest"}
    expected = _canonical_json_sha256(body)
    if record.get("record_digest") != expected:
        raise HeadsetResponseCheckError(
            f"Headset response check record {path} failed its own digest "
            f"check -- refusing to use it."
        )
    record_serial = (record.get("headset_identity") or {}).get("quest_serial")
    if record_serial != str(quest_serial):
        raise HeadsetResponseCheckError(
            f"Headset response check record {path} is bound to headset "
            f"{record_serial!r}, not the requested {str(quest_serial)!r} -- "
            f"refusing to use it."
        )
    if record.get("schema_version") != SCHEMA_VERSION:
        raise HeadsetResponseCheckError(
            f"Headset response check record {path} has schema_version "
            f"{record.get('schema_version')!r}, expected {SCHEMA_VERSION!r} "
            f"-- refusing to use it."
        )
    return record


def find_latest_headset_response_check(
    quest_serial: str | None,
    *,
    software_identity: Mapping[str, Any] | None = None,
    config_fingerprint: str | None = None,
    data_root: str | Path | None = None,
    carry_runtimes: Any = None,
) -> dict[str, Any] | None:
    """The most recently written headset response check record for
    ``quest_serial``, or ``None`` if none exists or none currently matches.

    binds a check's applicability to headset + software + config
    identity together: when ``software_identity``/``config_fingerprint``
    are supplied and the STORED record carries a non-``None`` value that
    disagrees, that record is skipped in favour of an older one (or
    ``None``) -- the same "a key ``None`` on either side is nothing to
    compare, never a mismatch" convention
    ``eeg.operational_qc.contact_record.find_latest_contact_record_by_identity``
    already uses. Every candidate is digest- and identity-verified before
    being trusted.

    ``carry_runtimes``: the runtimes of a PAUSED hardware-system-test
    campaign whose re-arm/re-sign may use a check made on one of them (see
    ``eeg.runtime_carryover``). ``None`` = exact."""

    if not quest_serial:
        return None
    root = Path(data_root) if data_root is not None else DEFAULT_RECORD_ROOT
    directory = root / str(quest_serial)
    if not directory.is_dir():
        return None
    files = sorted(p for p in directory.glob("*.json") if not p.name.startswith("."))
    for path in reversed(files):
        try:
            record = _read_verified_record(path, str(quest_serial))
        except HeadsetResponseCheckError:
            continue
        # A partial (failed-partway) record is evidence, never a usable
        # check: only an explicitly complete record may be selected.
        # Records written before the ``complete`` key existed were always
        # complete, so an absent key counts as complete.
        if record.get("complete", True) is not True:
            continue
        if software_identity:
            # currency is the runtime fingerprint, not the commit. A
            # legacy record without one reads as no longer current.
            # a paused technical-validation campaign may carry a check made
            # on its own earlier runtime (eeg.runtime_carryover; exact otherwise).
            if not record_runtime_current(
                (record.get("software_identity") or {}).get("runtime_fingerprint"),
                software_identity.get("runtime_fingerprint"),
                extra=carry_runtimes,
            ):
                continue
        if config_fingerprint is not None:
            stored_fp = record.get("config_fingerprint")
            if stored_fp is not None and stored_fp != config_fingerprint:
                continue
        return record
    return None


__all__ = [
    "D50Progress",
    "D50_STAGES",
    "DEFAULT_RECORD_ROOT",
    "TOTAL_CHANGES",
    "HEADSET_RESPONSE_CHECK_SEQUENCE_HZ",
    "SCHEMA_VERSION",
    "SETTLE_BLOCK_THRESHOLD_S",
    "SETTLE_MARGIN",
    "HeadsetResponseCheckBlocked",
    "HeadsetResponseCheckError",
    "HeadsetResponseSequenceFailed",
    "ImmersiveSessionChanged",
    "drive_headset_response_sequence",
    "ensure_not_blocked",
    "evaluate_headset_response_measurements",
    "find_latest_attempt",
    "find_latest_headset_response_check",
    "immersive_requirement_refusal_text",
    "immersive_requirement_satisfied",
    "last_successful_duration_s",
    "headset_identity",
    "run_headset_response_check",
    "run_headset_response_check_in_immersive",
    "write_headset_response_check_record",
]
