"""Arm orchestration --.

Implements the "one button: Arm" design
(``docs/coordination/ARM_SEQUENCE_DESIGN_2026-09-11.md``) on top of the
already-merged mechanisms:

- The signed refresh-settling line (step 6, ``refresh_settling``) --
  the one path for every source (retired the boundary-calibration step
  and its record; hardware and emulator Arm both read the signed line).
- the 25-checkpoint pair-state machine (``eeg.pair_state_machine``).
- the virtual clock ("both", ``eeg.contracts.virtual_clock``).
- The one-door Continue admission (``eeg.acquisition.continue_readiness``). This module never opens a second admission path into
  Continue/Resume: ``evaluate_resume_readiness`` below calls
  ``evaluate_continue_readiness`` exactly once and folds one *additional*
  check (frozen-manifest rig-identity re-verification) alongside it.

**What this module does not decide.** It wires existing, already-settled
mechanisms together in the sequence and retry shape the design doc states
(design doc section 2, section 9, section 10). It invents no QC threshold,
no settling value of its own (step 6 only reads the signed line).

**Steps 3 (impedance/contact) and 5 (digest reverify) -- now REQUIRED, fail
closed (AUD15-01 fix
``coordination/knowledge/specialists/codex-independent-audit/
AUDIT_2026-09-15_CONFIG_ARM_HARDWARE.md``).** An earlier
revision of this module took ``impedance_check``/``digest_reverify_check``
as optional, injected callables and recorded ``passed=True`` whenever the
caller passed ``None`` -- meaning Arm could reach ``ArmState.ARMED`` while
these two steps had never actually run. The audit reproduced this against a
real ``attempt_arm`` call with both emulators activated and found exactly
that: Armed with two required checks unevaluated, each carrying an honest
"not evaluated" message but ``passed=True``. That is fail-open, not
fail-closed, and Armed must never mean anything less than "every step ran
and passed." ``impedance_check``/``digest_reverify_check`` remain optional
*parameters* (``None`` is still accepted, so a caller in a context with no
wiring at all -- a narrow unit test -- does not have to construct one), but
a ``None`` value (or any step with no evaluator/no evidence) is now recorded
as a **failed** step, with a plain-English message naming the step, exactly
like an unwired required step (gate 7/eeg_preflight) already does -- never
``passed=True``. ``eeg/routes_arm.py`` wires real evaluators for both: step
3 reuses the exact same contact-qualification evaluator EEG preflight's own
impedance sub-check uses (``eeg.eeg_preflight._contact_qualification_check``,
checked against the approved phantom-contact policy via
``config/study_config.yaml``), and step 5 reuses the canonical
full-digest-vs-disk re-verification (``eeg.contracts.digest_reverification.
full_digest_reverification``) at its ``pre_run_gate`` scheduled checkpoint --
the same evaluator ``continue_readiness``'s own digest re-verification uses,
not a new or independent digest check.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

from eeg.arm_timing_log import timed_step
from eeg.investigator_validation import REFRESH_SETTLING_DIRECT_APPROVAL_SOURCES
from eeg.runtime_fingerprint import is_known_fingerprint, runtime_currency_matches

#: ARM-03 (design doc section 9): "the full check ... may be attempted at
#: most 3 times", reusing ``PRE_CHECK_MAX_ATTEMPTS`` (``eeg.pair_state_
#: machine``)'s own the rule rather than inventing a second number.
ARM_MAX_ATTEMPTS = 3

#: stage 1 (docs/coordination/STUDY_CONFIG_DESIGN_2026-09-12.md, §d/§h)
#: bumped.v1 to.v2 in the same commit that adds
#: ``SessionManifest.config_fingerprint`` -- a schema-versioned frozen
#: manifest gaining a field without a version bump is itself a defect.
ARM_SESSION_MANIFEST_SCHEMA_VERSION = "arm_session_manifest.v2"

#: fail closed: the ``software_runtime`` row's text (also the run-check
#: ``software_runtime``'s refusal, ``eeg.routes_arm.software_runtime_refusal``).
SOFTWARE_RUNTIME_UNKNOWN_MESSAGE = (
    "The software runtime fingerprint could not be computed "
    "(git unavailable), so the version this session runs "
    "cannot be frozen. The pre-run checks do not pass."
)

#: Order follows the design doc's section 2 table (steps 1-8), with steps 3
#: (impedance) and 5 (digest reverify) as the two named insertions.
_ORDERED_STEP_NAMES = (
    "connections",
    "device_liveness",
    "impedance",
    "policy_approvals",
    "digest_reverify",
    "refresh_settling",
    "eeg_preflight",
    "protocol_readiness",
)

#: AUD15-01 fix: the explicit FAILURE row recorded for
#: any step (required or step 3/5) whose check callable is ``None`` -- see
#: ``run_arm_sequence``. Previously an unwired
#: step 3/5 recorded ``passed=True`` with ``detail={"available": False}``,
#: on the theory that these two steps were merely optional. The independent
#: audit (AUDIT_2026-09-15_CONFIG_ARM_HARDWARE.md, AUD15-01) found this is
#: fail-open: Arm reached ``ArmState.ARMED`` with two required checks never
#: evaluated. A step with no evaluator/no evidence is now always recorded
#: as a FAILURE (``passed=False``), never ``passed=True`` -- ``detail.
#: available is False`` still marks "this step never ran" for a renderer,
#: but ``passed`` itself is honest too, and blocks the attempt like any
#: other failed required step.
_STEP_NOT_WIRED_MESSAGES: Mapping[str, str] = {
    "impedance": (
        "Impedance/electrode-contact checking has no evaluator wired for "
        "this pre-run checks attempt -- this required step cannot be evaluated, so "
        "the pre-run checks do not pass."
    ),
    "digest_reverify": (
        "Digest reverification has no evaluator wired for this pre-run "
        "checks attempt -- this required step cannot be evaluated, so the "
        "pre-run checks do not pass."
    ),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _freeze_mapping_recursively(value: Mapping) -> MappingProxyType:
    """(2nd fix round) ``MappingProxyType`` on its own only
    seals the top level of a mapping -- a ``dict`` nested inside one of its
    values can still be mutated in place (the reviewer proved
    ``m.configuration["nested"]["k"] =...`` succeeding against the
    top-level-only wrap shipped). This wraps every nested ``dict`` in its
    own ``MappingProxyType`` too, recursively, so item assignment at any
    depth raises ``TypeError``. Non-dict values (including lists) are left
    as-is -- today's manifest fields never nest a list, and sealing list
    contents is a different, unneeded mechanism (``tuple`` conversion) this
    module does not need to reach.
    """

    return MappingProxyType(
        {
            key: _freeze_mapping_recursively(val) if isinstance(val, dict) else val
            for key, val in dict(value).items()
        }
    )


def _thaw_mapping_recursively(value: Mapping) -> dict:
    """The inverse of :func:`_freeze_mapping_recursively`, used by
    ``to_dict()``: returns a plain, mutable, JSON-shaped ``dict`` with every
    nested ``MappingProxyType`` unwrapped back to a plain ``dict`` -- a
    caller reading ``to_dict()`` output gets ordinary dicts throughout, and
    mutating the caller's copy never reaches back into the frozen manifest
    (each nested dict is rebuilt fresh, not a live reference)."""

    return {
        key: _thaw_mapping_recursively(val) if isinstance(val, MappingProxyType) else deepcopy(val)
        for key, val in dict(value).items()
    }


class ArmState(str, Enum):
    IDLE = "idle"
    ARMED = "armed"
    EXHAUSTED = "exhausted"


class SessionNotArmed(RuntimeError):
    """Raised by :func:`transition_armed_to_running` when no frozen session
    manifest exists yet -- Start is not reachable until Arm has gone
    all-green (design doc section 10, "Armed -> Running: operator presses
    Start")."""


class ArmAttemptsExhausted(RuntimeError):
    """Raised by :meth:`ArmAttemptBudget.consume` when a 4th full Arm press
    is attempted after the ARM-03 retry budget (3 full presses, design doc
    section 9: "each time Arm is pressed from the top... consumes one of
    the 3") is already spent -- the 4th press is refused **without even
    attempting** a fresh full sequence."""


class SessionManifestAlreadyFrozen(RuntimeError):
    """Raised by :meth:`SessionManifestStore.freeze` when a manifest is
    already frozen for this session. Session parameters "never change for
    the rest of the session once frozen" (design doc section 10) -- the
    store enforces that as a hard invariant, not a convention a caller must
    remember."""


@dataclass(frozen=True)
class ArmStepResult:
    name: str
    passed: bool
    message: str = ""
    detail: Mapping = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "passed": self.passed,
            "message": self.message,
            "detail": deepcopy(dict(self.detail)),
        }


@dataclass(frozen=True)
class ArmAttemptResult:
    attempt: int
    steps: tuple[ArmStepResult, ...]
    passed: bool

    def to_dict(self) -> dict:
        return {
            "attempt": self.attempt,
            "passed": self.passed,
            "steps": [step.to_dict() for step in self.steps],
        }

    def first_failed_step(self) -> ArmStepResult | None:
        for step in self.steps:
            if not step.passed:
                return step
        return None


@dataclass(frozen=True)
class SessionManifest:
    """Session parameters frozen on an all-green Arm (design doc section 10:
    "freezes session parameters into the manifest: the settle boundary
    (the signed refresh-settling window), timing model, device identities (board and
    Quest serials), and configuration").

    Every field is a plain, already-resolved value (never a live callable or
    a reference to a caller-owned mutable object) copied in at freeze time
    via :func:`freeze_session_manifest` -- this is what makes the manifest a
    true snapshot: mutating whatever live state originally produced these
    values after freezing cannot change what is recorded here, and this
    dataclass being frozen (``@dataclass(frozen=True)``) additionally
    prevents any caller from reassigning a field post-freeze.
    """

    settle_boundary: Mapping
    timing_model: Mapping
    board_identity: str | None
    quest_serial: str | None
    firmware_version: str | None
    commit_sha: str | None
    configuration: Mapping
    frozen_at_utc: str
    schema_version: str = ARM_SESSION_MANIFEST_SCHEMA_VERSION
    #: stage 1 (§d) the whole-document canonical fingerprint of
    #: config/study_config.yaml at Arm-completion time (eeg.study_config.
    #: fingerprint), or "" when the caller supplies none (e.g. a direct
    #: freeze_session_manifest call in a test that predates this field).
    #: Resume recomputes the live file's fingerprint and compares by exact
    #: hash equality against this frozen value.
    config_fingerprint: str = ""
    #: the runtime fingerprint Arm froze. ``commit_sha`` above is
    #: provenance; Resume judges the software by this. ``None`` on a manifest
    #: frozen before (read back = no longer current).
    runtime_fingerprint: str | None = None
    #: the signed methodology digest and the protocol signature id
    #: the session was Armed under, frozen so every Run can carry them. ``None``
    #: when no current signature existed at Arm (or on a manifest).
    methodology_digest: str | None = None
    signature_id: str | None = None

    def __post_init__(self) -> None:
        # (fix round) ``@dataclass(frozen=True)`` only
        # blocks reassigning a field on this object -- it does nothing to
        # stop a caller mutating a *mapping* field's contents in place
        # (``m.configuration["purpose"] = "MAIN_EXPERIMENT"`` mutated the
        # "frozen" manifest and ``to_dict`` then returned the mutated
        # value). Every mapping field is wrapped in ``MappingProxyType``
        # here, at construction time, so any such item assignment raises
        # ``TypeError`` instead of silently succeeding -- this holds
        # regardless of whether the manifest was built by
        # :func:`freeze_session_manifest` (which already deep-copies) or
        # constructed directly (e.g. in a test).
        #
        # (2nd fix round) wrap only sealed the TOP
        # level of each mapping -- a ``dict`` nested inside one of these
        # values (e.g. ``configuration["nested"]``) could still be mutated
        # in place, since a ``MappingProxyType`` view over a dict does not
        # itself freeze that dict's own values. ``_freeze_mapping_
        # recursively`` wraps every nested dict too, so item assignment at
        # any depth raises ``TypeError``. ``settle_boundary`` is flat in
        # every caller today (this route's own refresh-settling ``detail``
        # dict never nests a dict inside it), so this is currently latent
        # for that field, but the same helper is used for all three fields
        # so none of them silently regains the top-level-only gap if a
        # future caller starts nesting.
        #
        # KNOWN LATENT CONSEQUENCE (documented, not fixed here, per the
        # reviewer's own finding) because ``MappingProxyType`` cannot be
        # pickled, ``copy.deepcopy(manifest)`` (and anything else that
        # pickles a ``SessionManifest``, e.g. ``pickle.dumps``) raises
        # ``TypeError: cannot pickle 'mappingproxy' object`` -- this was
        # already true before this fix (top-level wrap alone triggers
        # it) and remains true after it; nothing in this codebase does that
        # today. Use :meth:`to_dict` (which returns plain, picklable dicts)
        # for anything that needs a copyable/serialisable snapshot.
        object.__setattr__(
            self, "settle_boundary", _freeze_mapping_recursively(self.settle_boundary)
        )
        object.__setattr__(
            self, "timing_model", _freeze_mapping_recursively(self.timing_model)
        )
        object.__setattr__(
            self, "configuration", _freeze_mapping_recursively(self.configuration)
        )

    def to_dict(self) -> dict:
        return {
            "settle_boundary": _thaw_mapping_recursively(self.settle_boundary),
            "timing_model": _thaw_mapping_recursively(self.timing_model),
            "board_identity": self.board_identity,
            "quest_serial": self.quest_serial,
            "firmware_version": self.firmware_version,
            "commit_sha": self.commit_sha,
            "configuration": _thaw_mapping_recursively(self.configuration),
            "frozen_at_utc": self.frozen_at_utc,
            "schema_version": self.schema_version,
            "config_fingerprint": self.config_fingerprint,
            "runtime_fingerprint": self.runtime_fingerprint,
            "methodology_digest": self.methodology_digest,
            "signature_id": self.signature_id,
        }


def freeze_session_manifest(
    *,
    settle_boundary: Mapping,
    timing_model: Mapping,
    board_identity: str | None,
    quest_serial: str | None,
    firmware_version: str | None,
    commit_sha: str | None,
    configuration: Mapping,
    config_fingerprint: str = "",
    runtime_fingerprint: str | None = None,
    methodology_digest: str | None = None,
    signature_id: str | None = None,
    clock: Callable[[], str] = _utc_now_iso,
) -> SessionManifest:
    """Build a :class:`SessionManifest` snapshot. Deep-copies every mapping
    argument so the manifest never retains a live reference the caller could
    later mutate out from under it.

    ``config_fingerprint`` (stage 1, §d) defaults to ``""`` so existing
    callers that predate the config-file design keep working unchanged; a
    real caller (``eeg/routes_arm.py``) supplies ``eeg.study_config.
    fingerprint``.
    """

    return SessionManifest(
        settle_boundary=deepcopy(dict(settle_boundary)),
        timing_model=deepcopy(dict(timing_model)),
        board_identity=board_identity,
        quest_serial=quest_serial,
        firmware_version=firmware_version,
        commit_sha=commit_sha,
        configuration=deepcopy(dict(configuration)),
        frozen_at_utc=clock(),
        config_fingerprint=str(config_fingerprint),
        runtime_fingerprint=runtime_fingerprint,
        methodology_digest=methodology_digest,
        signature_id=signature_id,
    )


class SessionManifestStore:
    """Holds at most one frozen :class:`SessionManifest` per session.

    A thin, testable seam, not a persistence mechanism of its own (a durable
    on-disk copy is a separate, later concern -- this store's job here is the
    in-session immutability invariant Resume/Restart both depend on).
    """

    def __init__(self) -> None:
        self._manifest: SessionManifest | None = None
        # Sibling of the manifest, deliberately OUTSIDE the frozen/hashed
        # manifest field set: machine-readable Arm warnings (e.g.
        # ``firmware_identity_unknown``) recorded at the Arm that froze it.
        self._warnings: tuple[dict, ...] = ()
        # sibling (also outside the manifest) the ``headset_preparation``
        # block recorded at the Arm that froze it.
        self._headset_preparation: dict | None = None

    def headset_preparation(self) -> dict | None:
        return None if self._headset_preparation is None else dict(self._headset_preparation)

    def set_headset_preparation(self, block) -> None:
        self._headset_preparation = None if block is None else dict(block)

    def warnings(self) -> list[dict]:
        return [dict(w) for w in self._warnings]

    def set_warnings(self, warnings) -> None:
        self._warnings = tuple(dict(w) for w in warnings)

    def current(self) -> SessionManifest | None:
        return self._manifest

    def freeze(self, manifest: SessionManifest) -> SessionManifest:
        if self._manifest is not None:
            raise SessionManifestAlreadyFrozen(
                "a session manifest is already frozen for this session -- "
                "session parameters never change once frozen (design "
                "section 10); Restart is required before the pre-run checks can "
                "freeze a new one"
            )
        self._manifest = manifest
        return manifest

    def snapshot(self) -> tuple:
        """everything a failed re-arm must put back (manifest + siblings)."""

        return (self._manifest, self._warnings, self._headset_preparation)

    def restore(self, snapshot: tuple) -> None:
        """put a :meth:`snapshot` back after a re-arm that did not pass."""

        self._manifest, self._warnings, self._headset_preparation = snapshot

    def clear_for_restart(self) -> None:
        """Restart clears the frozen manifest so a fresh Arm is required
        (design section 10: "frozen parameters are not carried forward
        across a Restart"). This clears the in-memory slot only -- it never
        deletes any durable data (``CLAUDE.md`` section 2 rule 6).

        (2nd fix round) this docstring previously said
        archiving partial data was "the caller's own ``archive_fn``" --
        that was already inaccurate after (``routes_arm.py``'s
        restart route passes a pair-state-machine reset callback, not an
        archival mechanism; no file-archival mechanism exists anywhere in
        this codebase today, per ``routes_arm.py``'s own OPEN GAP note).
        :func:`restart_session`'s corresponding parameter is named
        ``on_restart_fn`` and its docstring is the accurate description of
        what that callback actually is and does."""

        self._manifest = None
        self._warnings = ()
        self._headset_preparation = None


class ArmAttemptBudget:
    """ARM-03's 3-full-press retry budget (design doc section 9), tracked
    ACROSS separate ``POST /api/arm`` calls -- not the per-call attempt loop
    :func:`run_arm_sequence` runs internally.

    (fix round) the earlier wiring reset an attempt counter
    on every ``run_arm_sequence``/``POST /api/arm`` call, which meant the
    3-attempt budget reset every press and a 4th, 5th... press was never
    refused. This object is the caller's (route's) own persistent counter,
    meant to be held on long-lived state (e.g. ``AppState``, alongside
    :class:`SessionManifestStore`) so it survives across separate presses.
    A caller presses Arm by calling :meth:`consume` **before** running a
    fresh full sequence -- ``consume`` raises :class:`ArmAttemptsExhausted`
    on a 4th press so the 4th press is refused without even attempting a
    full sequence. :meth:`reset` clears the counter back to zero, for the
    two cases the design names: an Arm press that reaches
    :class:`ArmState.ARMED`, and a Restart clearing the frozen manifest.
    """

    def __init__(self, max_attempts: int = ARM_MAX_ATTEMPTS) -> None:
        self._max_attempts = max_attempts
        self._attempts_used = 0

    @property
    def attempts_used(self) -> int:
        return self._attempts_used

    @property
    def max_attempts(self) -> int:
        return self._max_attempts

    @property
    def exhausted(self) -> bool:
        return self._attempts_used >= self._max_attempts

    def consume(self) -> None:
        if self.exhausted:
            raise ArmAttemptsExhausted(
                f"The pre-run checks have run {self._attempts_used} time(s) and "
                f"all {self._max_attempts} attempts are used -- a reset is "
                "required before they may run again. A campaign Start or a "
                "Resume resets the count."
            )
        self._attempts_used += 1

    def reset(self) -> None:
        self._attempts_used = 0


def run_arm_sequence(
    *,
    connections_check: Callable[[], Mapping],
    liveness_check: Callable[[], Mapping],
    policy_check: Callable[[], Mapping],
    eeg_preflight_check: Callable[[], Mapping],
    protocol_readiness_check: Callable[[], Mapping],
    setup_identity: Mapping[str, str | None],
    timing_model: Mapping,
    configuration: Mapping,
    config_fingerprint: str = "",
    impedance_check: Callable[[], Mapping] | None = None,
    digest_reverify_check: Callable[[], Mapping] | None = None,
    fixed_settling_approval: Mapping[str, object] | None = None,
    signed_protocol: Mapping[str, object] | None = None,
    manifest_store: SessionManifestStore | None = None,
    max_attempts: int = ARM_MAX_ATTEMPTS,
    clock: Callable[[], str] = _utc_now_iso,
) -> "ArmSequenceResult":
    """Run the Arm sequence: design doc section 2's eight steps, with the
    signed refresh-settling line at step 6 (``refresh_settling``
    retired the boundary-calibration step), up to ``max_attempts`` full
    attempts (ARM-03, section 9). On an all-green attempt, freezes session
    parameters into ``manifest_store`` (section 10) and returns
    :class:`ArmState.ARMED`. If every attempt fails, returns
    :class:`ArmState.EXHAUSTED` with no manifest frozen -- Arm may be pressed
    again (a fresh call to this function; the retry-budget-exhaustion UI
    state itself, section 9's "Refresh-settling/readiness checks have failed
    on all 3 attempts", is a front-end/operator-facing concern this function
    does not render).

    All eight steps are required (AUD15-01 fix; see the
    module docstring). A step whose evaluator is ``None`` (steps 3 and 5) is
    recorded as a FAILURE row naming it, never a silent pass.

    ``fixed_settling_approval`` (step 6) the caller passes the
    current, live ``"refresh_settling"`` investigator approval record whose
    ``"source"`` is ``"headset_response_check"``. **One path for every
    source:** hardware and emulator Arm both run
    :func:`_run_fixed_settling_step` on that signed line; an absent, unsigned
    or wrong-source record fails the step with a plain-English message
    rather than inventing a value (see that function, which re-checks the
    ``"source"`` field itself rather than trusting the caller's filtering).

    A step failing stops the *attempt* there (later steps are "not yet
    reached", per section 5) -- it does not stop the whole sequence; the
    next attempt (if any remain) starts again from step 1, per section 9's
    "a fresh Arm press starts every step over".
    """

    ordered_checks: dict[str, Callable[[], Mapping] | None] = {
        "connections": connections_check,
        "device_liveness": liveness_check,
        "impedance": impedance_check,
        "policy_approvals": policy_check,
        "digest_reverify": digest_reverify_check,
        "eeg_preflight": eeg_preflight_check,
        "protocol_readiness": protocol_readiness_check,
    }

    attempts: list[ArmAttemptResult] = []

    for attempt_no in range(1, max_attempts + 1):
        steps: list[ArmStepResult] = []
        attempt_passed = True

        for name in _ORDERED_STEP_NAMES:
            if not attempt_passed:
                break

            if name == "refresh_settling":
                with timed_step(name) as _outcome:
                    step = _run_fixed_settling_step(approval=fixed_settling_approval)
                    _outcome["passed"] = step.passed
                steps.append(step)
                if not step.passed:
                    attempt_passed = False
                continue

            fn = ordered_checks[name]
            if fn is None:
                # AUD15-01 fix: a step with no evaluator
                # wired is now recorded as a FAILURE, never `passed=True`.
                # The prior fail-open shape (`passed=True`, `detail.
                # available=False`) let Arm reach ARMED with steps 3/5
                # never actually evaluated -- exactly what the independent
                # audit reproduced against a real attempt_arm call. All
                # eight steps are required now (module docstring); a
                # missing callable for any of them refuses the attempt with
                # a plain-English message naming the step.
                steps.append(
                    ArmStepResult(
                        name=name,
                        passed=False,
                        message=_STEP_NOT_WIRED_MESSAGES.get(
                            name,
                            f"{name} has no evaluator wired for this pre-run checks "
                            "attempt -- this required step cannot be "
                            "evaluated, so the pre-run checks do not pass.",
                        ),
                        detail={"available": False, "reason": "not_wired"},
                    )
                )
                attempt_passed = False
                continue

            with timed_step(name) as _outcome:
                result = dict(fn() or {})
                passed = bool(result.get("passed"))
                _outcome["passed"] = passed
            steps.append(
                ArmStepResult(
                    name=name,
                    passed=passed,
                    message=str(result.get("message") or ""),
                    detail=dict(result.get("detail") or {}),
                )
            )
            if not passed:
                attempt_passed = False

        attempts.append(
            ArmAttemptResult(attempt=attempt_no, steps=tuple(steps), passed=attempt_passed)
        )

        if attempt_passed and not is_known_fingerprint(setup_identity.get("runtime_fingerprint")):
            # fail-closed: never freeze a manifest without a known
            # runtime fingerprint (git could not answer at boot).
            steps.append(
                ArmStepResult(
                    name="software_runtime",
                    passed=False,
                    message=SOFTWARE_RUNTIME_UNKNOWN_MESSAGE,
                    detail={"available": False, "reason": "runtime_fingerprint_unknown"},
                )
            )
            attempt_passed = False
            attempts[-1] = ArmAttemptResult(attempt=attempt_no, steps=tuple(steps), passed=False)

        if attempt_passed:
            settling_step = next(
                (s for s in steps if s.name == "refresh_settling"), None
            )
            manifest = freeze_session_manifest(
                settle_boundary=(settling_step.detail if settling_step else {}),
                timing_model=timing_model,
                board_identity=setup_identity.get("board_identity"),
                quest_serial=setup_identity.get("quest_serial"),
                firmware_version=setup_identity.get("firmware_version"),
                commit_sha=setup_identity.get("commit_sha"),
                configuration=configuration,
                config_fingerprint=config_fingerprint,
                runtime_fingerprint=setup_identity.get("runtime_fingerprint"),
                methodology_digest=(signed_protocol or {}).get("methodology_digest"),
                signature_id=(signed_protocol or {}).get("signature_id"),
                clock=clock,
            )
            if manifest_store is not None:
                manifest_store.freeze(manifest)
            return ArmSequenceResult(
                state=ArmState.ARMED, attempts=tuple(attempts), manifest=manifest
            )

    return ArmSequenceResult(state=ArmState.EXHAUSTED, attempts=tuple(attempts), manifest=None)


def _run_fixed_settling_step(*, approval: Mapping[str, object] | None) -> ArmStepResult:
    """Arm step 6, signed-
    approval path. Refuses outright (a FAILURE row, never a crash --
    AUD15-01) unless ``approval`` is a genuinely signed, current
    ``"refresh_settling"`` investigator approval whose ``"source"`` is
    ``"headset_response_check"``, the only kind
    ``eeg.investigator_validation.InvestigatorValidationService.
    current_approval`` re-validates (see that module's own
    ``REFRESH_SETTLING_DIRECT_APPROVAL_SOURCES``); the fixed window is
    retired (written by the atomic Protocol-signing flow,
    ``eeg/protocol_signing.py``). A source-less line of the retired
    empirical shape (Workflow 5's writer, deleted in P6) can still be on
    disk and is never current; this function re-checks the ``"source"``
    field itself rather than trusting the caller's own filtering, the same
    "never trust a stale/wrong-shaped approval" discipline the step
    and the Main-lock readers already apply to their own evidence.

    the ``record_id`` and ``candidate_digest`` -- the headset-response-
    check record this approval was signed against -- are recorded into the
    manifest detail alongside the approved value, so a -armed
    attempt's manifest names exactly which headset-response-check record
    it rests on.
    """

    if (
        not isinstance(approval, Mapping)
        or approval.get("source") not in REFRESH_SETTLING_DIRECT_APPROVAL_SOURCES
    ):
        return ArmStepResult(
            name="refresh_settling",
            passed=False,
            message=(
                "A signed refresh-settling approval from the headset "
                "response check is required and was not found. Run the "
                "headset response check on Preparation (step 4), then review "
                "and sign the protocol."
            ),
            detail={"reason": "fixed_settling_approval_not_signed"},
        )
    try:
        approved_value_s = float(approval["approved_value_s"])
    except (KeyError, TypeError, ValueError):
        return ArmStepResult(
            name="refresh_settling",
            passed=False,
            message="The signed refresh-settling approval has no usable approved value.",
            detail={"reason": "fixed_settling_approval_malformed"},
        )
    source = approval.get("source")
    decision = "D-50"
    label = "signed headset-response-check settling approval"
    detail: dict[str, object] = {
        "source": source,
        "decision": decision,
        "approved_value_s": approved_value_s,
        "approval_id": approval.get("approval_id"),
    }
    # evidentiary pinning: the exact headset-response-check record
    # this approval was signed against (see this function's docstring),
    # not merely the approved value.
    detail["record_id"] = approval.get("record_id")
    detail["digest"] = approval.get("candidate_digest")
    return ArmStepResult(
        name="refresh_settling",
        passed=True,
        message=(
            f"Refresh-settling window is fixed at {approved_value_s} s "
            f"({decision}, {label})."
        ),
        detail=detail,
    )


@dataclass(frozen=True)
class ArmSequenceResult:
    state: ArmState
    attempts: tuple[ArmAttemptResult, ...]
    manifest: SessionManifest | None = None

    def to_dict(self) -> dict:
        return {
            "state": self.state.value,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "manifest": self.manifest.to_dict() if self.manifest is not None else None,
        }

    @property
    def exhausted(self) -> bool:
        return self.state is ArmState.EXHAUSTED


def transition_armed_to_running(manifest_store: SessionManifestStore) -> SessionManifest:
    """Armed -> Running (design doc section 10: "operator presses Start").

    Raises :class:`SessionNotArmed` if no manifest has been frozen yet --
    Start has nothing to build on without a successful Arm. Returns the
    frozen manifest so the caller (the route/service that actually starts
    the protocol) can read the settled parameters back out.
    """

    manifest = manifest_store.current()
    if manifest is None:
        raise SessionNotArmed(
            "Start is not available -- the pre-run checks have not passed "
            "yet (no frozen pre-run checks session)."
        )
    return manifest


def verify_rig_identity_against_manifest(
    manifest: SessionManifest,
    *,
    board_identity: str | None,
    quest_serial: str | None,
    firmware_version: str | None = None,
    commit_sha: str | None = None,
    runtime_fingerprint: str | None = None,
) -> dict:
    """``commit_sha`` is accepted for provenance/back-compat but never
    compared; the software is judged by ``runtime_fingerprint`` (a live one
    that is known must equal the frozen one; a manifest frozen without one
    reads as no longer current).

    Re-verify current rig identity against the FROZEN manifest -- never
    against live state re-derived some other way (requirement 4, this
    task's brief). The manifest's own fields are the sole reference point;
    this function takes no live snapshot itself, only the caller-resolved
    current values to compare against what Arm actually froze.
    """

    from eeg.device_state import board_identity_kind

    reasons: list[str] = []
    # (operator) the board identity is the
    # serial port path; the manifest keeps it, but only its kind is compared, so
    # the same board on another port resumes. Absent or emulator still refuses.
    if board_identity_kind(manifest.board_identity) != board_identity_kind(board_identity):
        reasons.append(
            "EEG board identity does not match the identity frozen by the pre-run checks"
        )
    if manifest.quest_serial != quest_serial:
        reasons.append(
            "Quest headset serial does not match the identity frozen by the pre-run checks"
        )
    if (
        firmware_version is not None
        and manifest.firmware_version is not None
        and manifest.firmware_version != firmware_version
    ):
        reasons.append(
            "EEG firmware identity does not match the identity frozen by the pre-run checks"
        )
    if not runtime_currency_matches(manifest.runtime_fingerprint, runtime_fingerprint):
        reasons.append(
            "Software runtime does not match the runtime frozen by the pre-run checks"
        )
    return {"passed": not reasons, "reasons": reasons}


#: Sentinel distinguishing "caller did not pass current_config_fingerprint at
#: all" (a pre-/AUD15-02 direct unit-test call site -- the fingerprint
#: check is skipped entirely, unchanged behaviour) from "caller explicitly
#: passed a value, including an empty/None one" (the production Resume route
#: always does this now -- an empty/None value there means the live
#: configuration fingerprint could not be resolved, and IS evaluated as
#: "missing", per AUD15-02's closure criterion).
_CONFIG_FINGERPRINT_NOT_SUPPLIED = object()


def verify_config_fingerprint_against_manifest(
    manifest: SessionManifest,
    *,
    live_config_fingerprint: str | None,
) -> dict:
    """AUD15-02: exact-equality comparison of the live configuration
    fingerprint against ``manifest.config_fingerprint``, the one frozen at
    Arm time. Required by
    ``docs/coordination/STUDY_CONFIG_DESIGN_2026-09-12.md`` §d ("Resume
    verifies the live file still matches the frozen one").

    - No fingerprint was frozen at Arm time (``manifest.config_fingerprint``
      is falsy -- an older manifest shape, or a test fixture that does not
      care about fingerprints) nothing to compare against, so this
      check is a no-op pass. Ensuring every manifest carries a fingerprint
      is AUD15-08's closure, not this function's.
    - A fingerprint WAS frozen, but ``live_config_fingerprint`` is falsy
      (the live configuration could not be read/fingerprinted, for example
      an invalid on-disk YAML) refused -- a missing live fingerprint can
      never be asserted equal to a frozen one.
    - Both present but not exactly equal: refused, with a message naming
      both values, per this task's closure criterion wording.
    - Both present and exactly equal: passed.
    """

    if not manifest.config_fingerprint:
        return {"passed": True, "reasons": []}
    if not live_config_fingerprint:
        return {
            "passed": False,
            "reasons": [
                "Configuration changed since the pre-run checks (frozen "
                f"{manifest.config_fingerprint} / live <unavailable>) -- "
                "run the pre-run checks again"
            ],
        }
    if live_config_fingerprint != manifest.config_fingerprint:
        return {
            "passed": False,
            "reasons": [
                "Configuration changed since the pre-run checks (frozen "
                f"{manifest.config_fingerprint} / live "
                f"{live_config_fingerprint}) -- run the pre-run checks again"
            ],
        }
    return {"passed": True, "reasons": []}


def evaluate_resume_readiness(
    *,
    manifest: SessionManifest,
    current_board_identity: str | None,
    current_quest_serial: str | None,
    connections_check: Callable[[], Mapping],
    liveness_check: Callable[[], Mapping],
    policy_check: Callable[[], Mapping],
    link_readiness_check: Callable[[], Mapping] | None = None,
    current_firmware_version: str | None = None,
    current_commit_sha: str | None = None,
    current_runtime_fingerprint: str | None = None,
    current_config_fingerprint: str | None = _CONFIG_FINGERPRINT_NOT_SUPPLIED,
    pair_binding: Mapping,
    clock: Callable[[], str] | None = None,
) -> dict:
    """Resume readiness: the one-door Continue admission
    (``eeg.acquisition.continue_readiness.evaluate_continue_readiness``)
    PLUS the frozen-manifest rig-identity re-verification this
    task requires, PLUS the AUD15-02 frozen-manifest configuration-fingerprint
    re-verification -- never a second, competing admission path. This
    function calls that one door exactly once; the frozen-manifest checks
    are evaluated separately (they need the manifest, which the door itself
    does not take an argument) and their results are folded into the
    return value alongside the door's own evidence, not substituted for it.

    ``current_config_fingerprint`` defaults to a private sentinel, not
    ``None``, so a pre-AUD15-02 direct call site (a unit test exercising
    identity/door behaviour only) that never passes this argument at all
    gets the unchanged, pre-existing behaviour (fingerprint check skipped).
    The production Resume route (``eeg.routes_arm.register_arm_routes``)
    always passes it explicitly -- including ``None``/``""`` when the live
    configuration could not be fingerprinted, which
    ``verify_config_fingerprint_against_manifest`` then evaluates as
    "missing" and refuses, per this task's closure criterion.
    """

    from eeg.acquisition.continue_readiness import evaluate_continue_readiness

    identity_result = verify_rig_identity_against_manifest(
        manifest,
        board_identity=current_board_identity,
        quest_serial=current_quest_serial,
        firmware_version=current_firmware_version,
        commit_sha=current_commit_sha,
        runtime_fingerprint=current_runtime_fingerprint,
    )
    fingerprint_supplied = current_config_fingerprint is not _CONFIG_FINGERPRINT_NOT_SUPPLIED
    if fingerprint_supplied:
        fingerprint_result = verify_config_fingerprint_against_manifest(
            manifest,
            live_config_fingerprint=current_config_fingerprint,
        )
    else:
        fingerprint_result = {"passed": True, "reasons": []}
    door_result = evaluate_continue_readiness(
        connections_check=connections_check,
        liveness_check=liveness_check,
        policy_check=policy_check,
        link_readiness_check=link_readiness_check,
        pair_binding=pair_binding,
        clock=clock,
    )

    passed = (
        bool(door_result["passed"])
        and bool(identity_result["passed"])
        and bool(fingerprint_result["passed"])
    )
    reasons = list(door_result["reasons"])
    if not identity_result["passed"]:
        reasons.extend(
            f"frozen_manifest_identity: {reason}" for reason in identity_result["reasons"]
        )
    if not fingerprint_result["passed"]:
        reasons.extend(fingerprint_result["reasons"])

    checks = list(door_result["checks"]) + [
        {
            "name": "frozen_manifest_identity",
            "passed": identity_result["passed"],
            "message": "; ".join(identity_result["reasons"])
            or "Rig identity matches the frozen session manifest.",
            "detail": identity_result,
        }
    ]
    if fingerprint_supplied:
        checks.append(
            {
                "name": "frozen_manifest_config_fingerprint",
                "passed": fingerprint_result["passed"],
                "message": "; ".join(fingerprint_result["reasons"])
                or "Live configuration fingerprint matches the frozen session manifest.",
                "detail": fingerprint_result,
            }
        )

    return {
        "passed": passed,
        "reasons": reasons,
        "checks": checks,
        "continue_door_evidence": door_result["evidence"],
        "frozen_manifest_identity": identity_result,
        "frozen_manifest_config_fingerprint": fingerprint_result,
    }


def restart_session(
    *,
    manifest_store: SessionManifestStore,
    on_restart_fn: Callable[[], None],
) -> None:
    """Restart: run the caller's own Restart-time side effect, then clear
    the frozen manifest so a fresh Arm is required (design section 10:
    frozen parameters do not carry forward across a Restart, unlike a
    Resume). ``on_restart_fn`` runs BEFORE the manifest is cleared, so it
    can still read the frozen manifest (e.g. to label whatever it does)
    if it needs to.

    (2nd fix round) this parameter was named ``archive_fn``
    and documented as "the caller's own archival mechanism" -- that was
    already inaccurate as of (this task's previous fix round)
    ``routes_arm.py``'s Restart route passes a callback that resets the
    pair-state machine's own Restart path
    (``ProtocolRunManager.restart_pair_state``), not a data-archival
    function, because no file-archival mechanism for partial session data
    exists anywhere in this codebase today (see that route's own OPEN GAP
    note). This function invents no archival behaviour of its own either --
    it is a generic "run this before the manifest clears" hook, and
    ``on_restart_fn`` is the accurate name for what it actually is. Whether
    partial session data gets archived (``CLAUDE.md`` section 2 rule 6) is
    entirely up to what the caller's ``on_restart_fn`` does; this function
    does not itself archive or delete anything.
    """

    on_restart_fn()
    manifest_store.clear_for_restart()


__all__ = [
    "ARM_MAX_ATTEMPTS",
    "ARM_SESSION_MANIFEST_SCHEMA_VERSION",
    "ArmState",
    "ArmStepResult",
    "ArmAttemptResult",
    "ArmSequenceResult",
    "SessionManifest",
    "SessionManifestStore",
    "SessionManifestAlreadyFrozen",
    "SessionNotArmed",
    "ArmAttemptBudget",
    "ArmAttemptsExhausted",
    "freeze_session_manifest",
    "run_arm_sequence",
    "transition_armed_to_running",
    "verify_rig_identity_against_manifest",
    "verify_config_fingerprint_against_manifest",
    "evaluate_resume_readiness",
    "restart_session",
]
