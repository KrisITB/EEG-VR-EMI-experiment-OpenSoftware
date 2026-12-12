"""The pair state machine (§3; run-level
checkpoints, `docs/coordination/ARM_SEQUENCE_DESIGN_2026-09-11.md` §10).

Pure pair-level orchestration. This module owns no acquisition-layer detail
-- port re-resolution, retry-on-open, the impedance transaction itself, and
stream-loss/link-loss *detection* are the slice (`eeg/acquisition/`
`eeg/board.py`, `eeg/cyton_impedance_transaction.py`, and the
`EEGStreamService` watchdog proposed in
`docs/coordination/D16_DESIGN_TO_CODE_PLAN_2026-09-08.md` §1) and the VR
link-loss half is the (§1a). This class is driven by injected callables
so it can be exercised at unit level against synthetic events (Tier 1) and
against simulated executor callbacks (Tier 2), independent of whichever
acquisition backend is wired.

State table (plan §3), extended by the 25-checkpoint rule:

    Pre-check (<=3 attempts) -> Run collection (Run 1) | attempt<3: retry, attempt==3: Stopped
                                  -- SKIPPED (zero attempts consumed) when
                                  ``carry_forward_precheck=True``: the prior
                                  pair's own Post-check stands in for this
                                  pair's Pre-check on an uninterrupted
                                  consecutive pair boundary (ARM_SEQUENCE
                                  §10) -- the caller (a session-level
                                  driver) decides eligibility, this class only
                                  honours the flag once.
    Run collection (Run 1) -> Mid-pair checkpoint | stream-loss/link-loss: Stopped (no retry, §5.4)
                                  a NEW checkpoint adds where none
                                  existed before: one measurement serving as
                                  both post of Run 1 and pre of Run 2.
    Mid-pair checkpoint -> Run collection (Run 2) | fail: Immediate pair retry (shared budget with Post-check)
    Run collection (Run 2) -> Post-check | stream-loss/link-loss: Stopped (no retry)
    Post-check -> pair complete -> next pair | fail: Immediate pair retry
    Immediate pair retry -> Pre-check (same pair, ALWAYS a fresh full
                                  check -- carry-forward is a one-shot flag,
                                  never reapplied within a pair)
                                                              | fails again: retried again, NO limit
                                                                ((5) the former "one retry, then
                                                                Stopped" stop is removed; the Pre-check keeps
                                                                its own <=3-attempt bound)
    Stopped -> operator Continue (after a full digest-vs-disk
                                  re-verification, see eeg/contracts/digest_reverification.py)
                                  or Restart (guarded, whole session)
    Paused (operator) -> operator Continue (same re-verification as Stopped
                                  18:40
                                  Dublin, " -- confirmed": no shortened readiness
                                  check on any resume path) | Restart

(ARM_SEQUENCE §10) a full 24-Run/12-pair session has exactly 25
checkpoints -- one before Run 1, one at every one of the 23 run boundaries
in between (12 mid-pair + 11 merged inter-pair), and one after Run 24. This
class is scoped to one pair; the merge decision at an inter-pair boundary
(construct the next pair's machine with ``carry_forward_precheck=True`` only
when the two pairs are genuinely back-to-back with no pause/stop in between)
is the session-level driver's call, not this class's -- see
``tests/test_pair_state_machine.py``'s session-level 25-checkpoint test for
how the 12 instances are meant to be chained. **Any pause or interruption
always goes through Resume, never a plain continuation** (ARM_SEQUENCE §10)
Resume re-runs the checkpoint fully (no shortened path, ever) and restarts the interrupted PAIR from its own
beginning, not merely the interrupted Run -- see ``continue_``'s docstring.

**Pause timing:** ``pause`` itself always flips ``state`` to
``PAUSED`` immediately and observably -- the live push-mode Pause route
depends on that immediacy. What "takes effect at the next boundary, not
immediately" means is that a Pause requested while a Run (Run 1 or Run 2)
is actually in flight does not abort that Run: the Run itself keeps running
to completion (`run_fn` is never interrupted mid-call -- this is a
synchronous class, it has no way to interrupt a callable it has already
invoked), and `run_pair`'s own loop, once that Run returns, checks for an
already-PAUSED state and stops there instead of blindly overwriting it with
the next checkpoint the Run's own successful outcome would otherwise
advance into. The same is true of the three checkpoint calls themselves
(`precheck_fn`, `midcheck_fn`, `postcheck_fn`) a Pause landing while one of
them is actually in flight does not abort it -- it runs to completion, and
`run_pair`'s loop checks for an already-PAUSED state right after each of
the three returns, exactly the same way it does after a Run, so a Pause
mid-checkpoint is never silently overwritten by the loop continuing on to
the next state as if nothing had happened. (an earlier
version of this loop performed that check only after a Run, not after a
checkpoint call, so a Pause landing inside `precheck_fn`/`midcheck_fn`/
`postcheck_fn` was silently dropped and the pair proceeded to
PAIR_COMPLETE looking uninterrupted -- fixed here.) A Pause requested while
the pair is sitting idle, already AT a checkpoint state between calls (e.g.
before that checkpoint's own probe has even been invoked), is a different,
simpler case: it is already at a boundary, so there is nothing to defer.
See ``pause`` and ``_paused_mid_run`` below.

`PRE_CHECK_MAX_ATTEMPTS = 3` is recorded in
`D16_PAIR_RECOVERY_DESIGN.md` §10 -- not re-derived or second-guessed here.

**Push-mode scope note:** the push-mode surface below (`enter_run_collection`/
`report_run_outcome`) is the live single-Run-granularity integration
(`eeg/app_runtime.py`'s `EEGStreamService` watchdog, `eeg/protocol_execution.py`,
`eeg/protocols.py`) and is UNCHANGED by -- it still only drives Pre-check
-> Run collection -> (stream-loss: Stopped) and does not yet drive Post-check,
the mid-pair checkpoint, or Run 2 live (this was already true:
`enter_run_collection`'s own docstring). Wiring the mid-pair checkpoint and
the two-Run-per-pair split into that live watchdog path is 's
follow-up work (the same " campaign driver" gap
`tests/test_pair_state_wiring.py`'s own header already documents as out of
scope) -- this PR implements the full state table in the pull-mode
(`run_pair`) surface only, which is what a session-level driver would call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Callable, Optional

PRE_CHECK_MAX_ATTEMPTS = 3


class PairState(str, Enum):
    PRE_CHECK = "pre_check"
    RUN_COLLECTION = "run_collection"
    MID_PAIR_CHECK = "mid_pair_check"
    RUN_COLLECTION_2 = "run_collection_2"
    POST_CHECK = "post_check"
    IMMEDIATE_PAIR_RETRY = "immediate_pair_retry"
    STOPPED = "stopped"
    PAUSED = "paused"
    PAIR_COMPLETE = "pair_complete"


class RunOutcome(str, Enum):
    """The only outcomes `run_fn` may report for one Run collection window."""

    OK = "ok"
    STREAM_LOSS = "stream_loss"
    LINK_LOSS = "link_loss"


class PairStateMachineError(RuntimeError):
    """An operation was requested from a state that does not support it."""


@dataclass
class StopContext:
    reason_code: str
    detected_at: str
    from_state: str
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "reason_code": self.reason_code,
            "detected_at": self.detected_at,
            "from_state": self.from_state,
            "detail": dict(self.detail),
        }


def _default_clock() -> str:
    return datetime.now(timezone.utc).isoformat()


def _midcheck_unsupported() -> bool:
    """Default ``midcheck_fn`` when a caller supplies none.

the old default (``lambda: True``) made the
    mid-pair checkpoint fail OPEN -- always pass, no real measurement --
    for any caller that omitted ``midcheck_fn``, while ``precheck_fn``/
    ``run_fn``/``postcheck_fn`` are all required with no such fallback.
    This mirrors the raising not-yet-wired-up stub pattern
    `eeg/protocols.py`'s push-mode `PairStateMachine` instance already uses
    for those three (`_pull_mode_unsupported`) safe as a default because a
    caller that never drives `run_pair` as far as the mid-pair checkpoint
    never invokes it, and loud -- ``PairStateMachineError``, not a fake QC
    pass -- for any caller that does reach it without supplying a real one.
    """

    raise PairStateMachineError(
        "midcheck_fn was not supplied to this PairStateMachine -- the "
        "D-24 mid-pair checkpoint has no silent pass-through default "
        "(eeg-review F2): a caller driving run_pair() as far as the "
        "mid-pair checkpoint must supply a real midcheck_fn, the same way "
        "precheck_fn/run_fn/postcheck_fn are already required."
    )


class PairStateMachine:
    """Drives one odd/even pair through Pre-check -> Run -> Post-check.

    Parameters
    ----------
    precheck_fn:
        Called with the 1-based attempt number; returns ``True`` on a
        passed pre-Run impedance check, ``False`` on a failed reading.
        Never called at all when ``carry_forward_precheck=True`` consumes
        the pair's first Pre-check (merge, see below).
    run_fn:
        Called with the 1-based Run index within this pair (``1`` or ``2``)
        and returns a :class:`RunOutcome` for that Run collection window.
    midcheck_fn:
        The mid-pair checkpoint: one measurement taken between the
        pair's two Runs, serving as post of Run 1 and pre of Run 2. Returns
        ``True``/``False``; a failure retries the pair like ``postcheck_fn``
        does, with no limit. Optional only in the sense that a caller may omit it --
        the default is NOT a silent pass (a
        ``lambda: True`` default made the mid-pair checkpoint fail OPEN,
        taking no real measurement, for any caller that forgot to supply
        one). Omitting it installs the same kind of raising
        not-yet-wired-up stub `eeg/protocols.py`'s push-mode instance
        already uses for `precheck_fn`/`run_fn`/`postcheck_fn`
        (`_pull_mode_unsupported`) -- safe there because that instance never
        drives `run_pair` far enough to reach this checkpoint, and loud
        (raises ``PairStateMachineError``) for any caller that does reach it
        without supplying a real ``midcheck_fn``.
    postcheck_fn:
        Runs the post-Run 2 impedance check; returns ``True``/``False``.
    carry_forward_precheck:
         merge (ARM_SEQUENCE §10) when ``True``, this pair's
        first Pre-check is treated as already passed -- zero
        ``precheck_fn`` calls, zero attempts consumed -- because the prior
        pair's own Post-check result stands in for it (the two pairs ran
        back-to-back with no pause/stop in between). This is a **one-shot**
        flag: it is consumed by the very first Pre-check this instance
        performs and never reapplies, so an Immediate-pair-retry or a
        post-interruption Resume within this same pair always runs a real,
        full Pre-check -- exactly what ARM_SEQUENCE §10 requires ("if there
        WAS an interruption... it goes through Resume instead... which
        re-runs the checkpoint fully"). Deciding *whether* two pairs are
        genuinely back-to-back is the session-level driver's job, not this
        class's -- it only honours the flag it is given.
    digest_reverify_fn:
        Called on every ``Stopped -> Continue`` or ``Paused -> Continue``
        transition, before Run collection may restart (plan §4; no
        skip on the Paused path -- 18:40 Dublin). Must raise on a mismatch
        (see ``eeg.contracts.digest_reverification.DigestMismatchError``);
        a plain return is success. Defaults to a no-op only so this class
        is usable standalone in a unit test that is not exercising at
        all -- a real deployment must always pass a real reverification.
    on_stream_loss / on_supersede / on_restart:
        Optional observation hooks for the caller's own ledger bookkeeping
        (e.g. ``record_stream_loss_detected`` / marking a pair generation
        superseded / marking a prior session incomplete). This class does
        not touch provenance itself.
    """

    def __init__(
        self,
        *,
        precheck_fn: Callable[[int], bool],
        run_fn: Callable[[int], RunOutcome],
        postcheck_fn: Callable[[], bool],
        midcheck_fn: Optional[Callable[[], bool]] = None,
        carry_forward_precheck: bool = False,
        digest_reverify_fn: Optional[Callable[[], None]] = None,
        on_stream_loss: Optional[Callable[[StopContext], None]] = None,
        on_supersede: Optional[Callable[[str], None]] = None,
        on_restart: Optional[Callable[[], None]] = None,
        clock: Callable[[], str] = _default_clock,
    ) -> None:
        self._precheck_fn = precheck_fn
        self._run_fn = run_fn
        self._postcheck_fn = postcheck_fn
        self._midcheck_fn = midcheck_fn or _midcheck_unsupported
        self._digest_reverify_fn = digest_reverify_fn or (lambda: None)
        self._on_stream_loss = on_stream_loss
        self._on_supersede = on_supersede
        self._on_restart = on_restart
        self._clock = clock

        self.state: PairState = PairState.PRE_CHECK
        self.precheck_attempts = 0
        self.pair_retry_used = False  # True once any pair retry has happened (no limit)
        self.pair_retry_count = 0
        self.stop_context: Optional[StopContext] = None
        # hard-stop latch: once True, this instance refuses to resume.
        # It is a terminal, sticky flag -- it is never cleared by Continue
        # or Restart, because a mismatch means the experiment is invalid,
        # not that this one attempt failed.
        self.invalid = False
        self._paused_from: Optional[PairState] = None
        # merge flag (ARM_SEQUENCE §10) -- one-shot, see the
        # class docstring's `carry_forward_precheck` parameter doc.
        self._carry_forward_precheck = carry_forward_precheck

    # -- driving the pair through its states --------------------------

    def run_pair(self) -> PairState:
        """Drive Pre-check -> Run 1 -> Mid-pair checkpoint -> Run 2 ->
        Post-check to completion, Stopped, or Paused (ARM_SEQUENCE
        §10)."""

        if self.invalid:
            raise PairStateMachineError("This session is marked invalid (a recorded file no longer matches its checksum)")
        if self.state not in (PairState.PRE_CHECK, PairState.IMMEDIATE_PAIR_RETRY):
            raise PairStateMachineError(f"run_pair called from unexpected state {self.state}")
        while True:
            self.state = PairState.PRE_CHECK
            if not self._do_precheck():
                return self.state  # STOPPED; stop_context already set
            if self._paused_mid_run():
                # a Pause landing WHILE precheck_fn's own
                # probe was in flight must not be overwritten by proceeding
                # into Run 1 -- see _paused_mid_run's docstring.
                return self.state  # PAUSED

            self.state = PairState.RUN_COLLECTION
            outcome = self._run_fn(1)
            if outcome is not RunOutcome.OK:
                self._stop(reason_code=outcome.value, from_state=PairState.RUN_COLLECTION.value)
                if self._on_stream_loss is not None:
                    self._on_stream_loss(self.stop_context)
                return self.state
            if self._paused_mid_run():
                return self.state  # PAUSED -- see _paused_mid_run's docstring

            self.state = PairState.MID_PAIR_CHECK
            midcheck_passed = self._midcheck_fn()
            if self._paused_mid_run():
                # a Pause landing WHILE midcheck_fn's own
                # measurement was in flight must not be overwritten by
                # proceeding into Run 2 (or a retry), regardless of the
                # measurement's own result.
                return self.state  # PAUSED
            if not midcheck_passed:
                if not self._retry_pair(
                    from_state=PairState.MID_PAIR_CHECK,
                    supersede_reason="midcheck_failed_pair_retry",
                ):
                    return self.state
                continue

            self.state = PairState.RUN_COLLECTION_2
            outcome = self._run_fn(2)
            if outcome is not RunOutcome.OK:
                self._stop(reason_code=outcome.value, from_state=PairState.RUN_COLLECTION_2.value)
                if self._on_stream_loss is not None:
                    self._on_stream_loss(self.stop_context)
                return self.state
            if self._paused_mid_run():
                return self.state  # PAUSED -- see _paused_mid_run's docstring

            self.state = PairState.POST_CHECK
            postcheck_passed = self._postcheck_fn()
            if self._paused_mid_run():
                #  (BLOCKER) a Pause landing WHILE
                # postcheck_fn's own probe was in flight must not be
                # overwritten by reporting PAIR_COMPLETE -- an interrupted
                # final checkpoint must never look like an uninterrupted
                # completed pair to the session driver (which could then
                # wrongly carry the merge forward into the next pair,
                # skipping its mandatory full Pre-check -- human
                # researcher's the rule, 18:40 Dublin).
                return self.state  # PAUSED
            if postcheck_passed:
                self.state = PairState.PAIR_COMPLETE
                return self.state
            if not self._retry_pair(
                from_state=PairState.POST_CHECK,
                supersede_reason="postcheck_failed_pair_retry",
            ):
                return self.state
            continue

    def _retry_pair(self, *, from_state: PairState, supersede_reason: str) -> bool:
        """Shared checkpoint-failure handling for the mid-pair checkpoint
        and Post-check ((5)) a pair that fails a checkpoint is
        re-recorded, with NO limit -- the former "one immediate retry, then
        Stopped" stop (``immediate_pair_retry_failed``) is removed. Each retry
        starts with a fresh full Pre-check (which keeps its own <=3-attempt
        bound), and the operator can Pause or Stop at any time. Always returns
        ``True`` (loop back to a fresh Pre-check, ``IMMEDIATE_PAIR_RETRY``)."""

        self.pair_retry_used = True
        self.pair_retry_count += 1
        if self._on_supersede is not None:
            self._on_supersede(supersede_reason)
        self.state = PairState.IMMEDIATE_PAIR_RETRY
        # A fresh pre-check attempt budget for the one retry pair (plan §3:
        # "Immediate pair retry (1 attempt) -> Pre-check for the same pair"
        # -- the retry pair gets its own <=3 pre-checks, and this is always
        # a REAL pre-check: carry_forward_precheck is a one-shot flag
        # already consumed (or never set) by the time a retry can happen).
        self.precheck_attempts = 0
        return True

    # -- external ("push-mode") driving --------------------------------
    #
    # `run_pair` above is *pull-mode*: it owns the whole Pre-check retry
    # loop itself, calling `precheck_fn`/`run_fn`/`postcheck_fn` directly.
    # A live, watchdog-driven caller (
    # `eeg/app_runtime.py`'s `EEGStreamService` watchdog and
    # `eeg/protocol_execution.py`'s `ProtocolConductor`) does not drive that
    # loop: it observes the *existing* pre-flight impedance result and the
    # watchdog's own stream-loss event out-of-band, asynchronously, and only
    # needs to record the same state transitions `run_pair` makes
    # internally. Item 60a does not build a live pre-check retry loop or a
    # live post-check/immediate-pair-retry loop of its own (see the PR description for what remains for a later slice) -- these two
    # methods expose exactly the Run-collection edge of the existing state
    # table for a caller that is not driving the whole loop, and nothing
    # else. `run_pair` itself is untouched and still available to a
    # future full pull-mode driver.

    def enter_run_collection(self) -> PairState:
        """Push-mode: record that Pre-check has passed, Run collection begins.

        Accepts PRE_CHECK (a fresh pair) and IMMEDIATE_PAIR_RETRY (the one
        retry pair after a Post-check/QC fail, plan S3) -- the same two
        states run_pair's own loop enters Run collection from at :146.
        Item 60a's live callers only ever reach this from PRE_CHECK today
        (Post-check/immediate-pair-retry are not driven yet -- see the PR
        description); IMMEDIATE_PAIR_RETRY is accepted here so a future
        caller that does drive it is not silently refused.
        """

        if self.invalid:
            raise PairStateMachineError("This session is marked invalid (a recorded file no longer matches its checksum)")
        if self.state not in (PairState.PRE_CHECK, PairState.IMMEDIATE_PAIR_RETRY):
            raise PairStateMachineError(
                f"enter_run_collection() called from unexpected state {self.state}"
            )
        self.precheck_attempts = max(self.precheck_attempts, 1)
        self.state = PairState.RUN_COLLECTION
        return self.state

    def report_run_outcome(
        self, outcome: RunOutcome, *, detail: Optional[dict] = None
    ) -> PairState:
        """Push-mode: report one Run collection window's outcome.

        Same semantics as the Run-collection edge inside `run_pair`:
        stream-loss/link-loss -> Stopped, no retry.
        `outcome=RunOutcome.OK` is accepted for completeness (-> Post-check)
        even though item 60a does not yet drive post-check itself.
        """

        if self.invalid:
            raise PairStateMachineError("This session is marked invalid (a recorded file no longer matches its checksum)")
        if self.state is not PairState.RUN_COLLECTION:
            raise PairStateMachineError(
                f"report_run_outcome() called from unexpected state {self.state}"
            )
        if outcome is RunOutcome.OK:
            self.state = PairState.POST_CHECK
            return self.state
        self._stop(
            reason_code=outcome.value,
            from_state=PairState.RUN_COLLECTION.value,
            detail=detail,
        )
        if self._on_stream_loss is not None:
            self._on_stream_loss(self.stop_context)
        return self.state

    def _do_precheck(self) -> bool:
        if self._carry_forward_precheck:
            # merge (ARM_SEQUENCE §10) the prior pair's own
            # Post-check result stands in for this pair's Pre-check -- zero
            # precheck_fn calls, zero attempts consumed. One-shot: cleared
            # immediately so any later Pre-check this instance performs
            # (Immediate-pair-retry, or a Resume after this pair itself is
            # later interrupted) is always a real, full check.
            self._carry_forward_precheck = False
            return True
        while self.precheck_attempts < PRE_CHECK_MAX_ATTEMPTS:
            self.precheck_attempts += 1
            if self._precheck_fn(self.precheck_attempts):
                return True
        self._stop(reason_code="precheck_exhausted", from_state=PairState.PRE_CHECK.value)
        return False

    def _paused_mid_run(self) -> bool:
        """ (widened) checked right after each
        of the five callables `run_pair`'s loop invokes and can act on --
        `_do_precheck` (wrapping `precheck_fn`), `run_fn` (Run 1)
        `midcheck_fn`, `run_fn` (Run 2), and `postcheck_fn` -- before the
        loop would otherwise overwrite ``self.state`` with whatever comes
        next.

        ``pause`` itself always takes effect immediately (unchanged --
        see its own docstring) a caller external to this synchronous call
        (an HTTP route, in the live system) can call it at any moment one of
        those five callables has already returned control, and its
        state-flip must be observable right away for the live Pause
        route/panel (the push-mode surface calls the same
        ``pause`` and depends on this). What actually
        requires -- "Pause pressed mid-run takes effect at the NEXT
        boundary, not immediately" -- is that *this pull-mode loop* must
        never clobber a Pause that landed while one of those five was
        executing by blindly continuing on to the next state. This check is
        that: if ``self.state`` is already ``PAUSED`` (set by a ``pause``
        call from inside/alongside the callable that just returned), the
        loop stops here and reports PAUSED, instead of overwriting it with
        the next checkpoint or Run state that callable's own successful
        outcome would otherwise advance into. None of the five is ever
        aborted mid-call -- each already ran to completion; only the pair's
        *further* progress is held at the boundary that follows it.

         (BLOCKER, this PR) an earlier version of `run_pair`
        called this check only after each of the two Runs, never after
        `_do_precheck`, the mid-check call, or `postcheck_fn` -- so a
        Pause landing during any of the three checkpoints was silently
        dropped and the pair proceeded as if uninterrupted, up to and
        including reporting PAIR_COMPLETE after a Pause taken during
        `postcheck_fn`. That could have let a session-level driver wrongly
        treat the pair as an uninterrupted back-to-back completion and set
        `carry_forward_precheck=True` for the next pair, skipping its
        mandatory full Pre-check -- directly against that Resume never takes a shortcut. All three checkpoint calls now check this exactly
        the same way the two Run calls always did.
        """

        return self.state is PairState.PAUSED

    def _stop(self, *, reason_code: str, from_state: str, detail: Optional[dict] = None) -> None:
        self.state = PairState.STOPPED
        self.stop_context = StopContext(
            reason_code=reason_code,
            detected_at=self._clock(),
            from_state=from_state,
            detail=dict(detail or {}),
        )

    # -- operator commands ---------------------------------------------

    def pause(self) -> PairState:
        """Request a Pause -- always takes effect immediately.

        This call's own state-flip is unchanged: it is observable
        right away, from any active state, because the live push-mode
        Pause route/panel depends on that immediacy and calls
        this exact method. The "takes effect at the next
        boundary, not immediately" is about a different thing --
        `run_pair`'s own pull-mode loop not clobbering a Pause that
        landed while a Run was in flight by blindly continuing on to the
        next checkpoint once that Run returns. See ``_paused_mid_run``.
        """

        if self.invalid:
            raise PairStateMachineError("This session is marked invalid (a recorded file no longer matches its checksum)")
        if self.state in (PairState.STOPPED, PairState.PAUSED, PairState.PAIR_COMPLETE):
            raise PairStateMachineError(f"cannot pause from {self.state}")
        self._paused_from = self.state
        self.state = PairState.PAUSED
        return self.state

    def continue_(self) -> PairState:
        """Stopped -> Continue, or Paused -> Continue.

        Both paths always run the full digest-vs-disk re-verification
        first, with no exception for Paused. This was corrected, 18:40
        Dublin (" -- confirmed") "Resume" means the session
        continues from the paused/interrupted pair -- it never means a
        shortened or different readiness check; every pause/interruption is
        followed by the SAME pre-run readiness gate a fresh start uses,
        same criteria, same evidence, same records. The prior version of
        this method skipped re-verification specifically for a Paused
        resume (on the theory that "no durable-state interruption occurred,
        unlike a Stop") -- the rule explicitly forbids that skip, so it no
        longer exists; a Paused resume and a Stopped resume both reverify.
        A mismatch is a hard stop either way: this instance is latched
        ``invalid`` and the exception propagates -- it is never swallowed
        here.

restoring a Paused instance straight back
        into whichever mid-pair state it was paused from (Run collection or
        Post-check) resumed the pair with ZERO impedance pre-check attempts
        run -- the rule is explicit that "every pause and every
        interruption... is followed by the complete pre-run readiness
        check... at the start of the affected pair", not a restore mid-Run.
        A Pause taken from Pre-check (or the one Immediate-pair-retry) is
        unaffected -- that state IS the readiness gate, restoring into it
        directly (with its spent-attempt budget preserved, not reset) is
        exactly "the same gate, still in progress". A Pause taken from Run
        collection (either Run), the mid-pair checkpoint, or Post-check has
        no readiness gate for THIS resume at all, so Continue now routes it
        through a fresh Pre-check instead -- which is also
        (ARM_SEQUENCE §10), how the whole interrupted PAIR restarts from its
        own beginning rather than just the interrupted Run: both of this
        pair's Runs, and its mid-pair checkpoint, run again from scratch.
        """

        if self.invalid:
            raise PairStateMachineError("This session is marked invalid (a recorded file no longer matches its checksum)")
        if self.state not in (PairState.STOPPED, PairState.PAUSED):
            raise PairStateMachineError("Continue is only valid from Stopped or Paused")
        try:
            self._digest_reverify_fn()
        except Exception:
            self.invalid = True
            raise
        if self.state is PairState.PAUSED:
            resumed_from = self._paused_from
            self._paused_from = None
            if resumed_from in (PairState.PRE_CHECK, PairState.IMMEDIATE_PAIR_RETRY):
                self.state = resumed_from  # type: ignore[assignment]
                return self.state
            # Paused from Run collection (either Run), the mid-pair
            # checkpoint, or Post-check: no readiness gate was run for this
            # resume -- fall through to the same fresh Pre-check reset the
            # Stopped path uses, below. This is always a REAL, full
            # Pre-check: carry_forward_precheck is a one-shot flag that, if
            # it applied at all, was already consumed on this pair's first
            # Pre-check.
        # Resume at the failed pair's Pre-check with a fresh attempt budget.
        self.precheck_attempts = 0
        self.pair_retry_used = False
        self.pair_retry_count = 0
        self.stop_context = None
        self.state = PairState.PRE_CHECK
        return self.state

    def continue_with_precheck(self, precheck_fn: Callable[[int], bool]) -> PairState:
        """Operator "Continue", item 63: re-run the automatic impedance
        pre-check (<=3 attempts, the same `PRE_CHECK_MAX_ATTEMPTS` budget
        `run_pair`'s own loop uses) before Run collection may resume.

        This is `continue_` (digest re-verification first, same
        Stopped/Paused gating and the same hard-stop-on-mismatch semantics)
        followed by a fresh `_do_precheck` pass using `precheck_fn` --
        every attempt is durable operator-visible state, never a silent
        retry. Three outcomes:

        - digest mismatch: propagates, same as `continue_` alone (this
          instance is latched `invalid`; `precheck_fn` is never called).
        - re-verification passes but the pre-check itself fails 3 times:
          returns ``PairState.STOPPED`` (this instance's own `_stop` has
          already set `stop_context` to `reason_code="precheck_exhausted"`)
          -- Continue is refused, the pair stays Stopped, and the caller
          must retry Continue again or Restart.
        - re-verification and pre-check both pass: returns
          ``PairState.RUN_COLLECTION`` via `enter_run_collection`, so the
          caller can proceed straight into a Run.

        `precheck_fn` is swapped in only for the duration of this call and
        restored afterwards -- the live instance's own placeholder
        `precheck_fn` (`_pull_mode_unsupported` in `eeg/protocols.py`) is
        otherwise never invoked by push-mode driving (see that module's
        `_new_pair_state_machine`).
        """

        new_state = self.continue_()
        if new_state is not PairState.PRE_CHECK:
            # Defensive: continue_ only ever returns PRE_CHECK (from
            # Stopped) or the state Paused was entered from (which item 63's
            # HTTP route restricts to Stopped for this path -- see
            # eeg/routes_pair_state.py). Surfaced as-is rather than forcing
            # a precheck the caller did not ask.
            return new_state
        prior_fn = self._precheck_fn
        self._precheck_fn = precheck_fn
        try:
            if self._do_precheck():
                return self.enter_run_collection()
            return self.state  # STOPPED; stop_context already set by _do_precheck
        finally:
            self._precheck_fn = prior_fn

    def precheck_attempt(self, passed: bool) -> PairState:
        """Push-mode: record one Pre-check attempt's pass/fail result.

        For a caller that cannot supply a synchronous `precheck_fn` to
        `continue_with_precheck()`/`run_pair()` -- e.g. an async HTTP route
        driving a real, awaited impedance probe one attempt at a time
        (`eeg/routes_pair_state.py`, item 63). Must be called only while
        `state` is PRE_CHECK or IMMEDIATE_PAIR_RETRY -- i.e. after
        `continue_()`'s own digest re-verification has already run and
        transitioned Stopped/Paused into PRE_CHECK; this method does not run
        that re-verification itself, unlike `continue_with_precheck()`.
        Same `PRE_CHECK_MAX_ATTEMPTS` budget and the same
        `reason_code="precheck_exhausted"` stop as `_do_precheck()`'s own
        pull-mode loop -- this is the same policy, driven one attempt at a
        time instead of inside a single synchronous call.
        """

        if self.invalid:
            raise PairStateMachineError("This session is marked invalid (a recorded file no longer matches its checksum)")
        if self.state not in (PairState.PRE_CHECK, PairState.IMMEDIATE_PAIR_RETRY):
            raise PairStateMachineError(
                f"precheck_attempt() called from unexpected state {self.state}"
            )
        if self.precheck_attempts >= PRE_CHECK_MAX_ATTEMPTS:
            raise PairStateMachineError(
                "precheck attempt budget already exhausted for this pair"
            )
        self.precheck_attempts += 1
        if passed:
            return self.enter_run_collection()
        if self.precheck_attempts >= PRE_CHECK_MAX_ATTEMPTS:
            self._stop(reason_code="precheck_exhausted", from_state=PairState.PRE_CHECK.value)
        return self.state

    def restart(self) -> PairState:
        """Guarded whole-session restart, from Stopped or Paused.

        The caller's `on_restart` hook is responsible for marking the prior
        session incomplete in the durable ledger (plan §3); this class only
        resets its own in-memory transition state. A Restart is never
        eligible for the merge -- frozen session parameters are not
        carried forward across a Restart either (ARM_SEQUENCE §10), so any
        `carry_forward_precheck` this instance was constructed with is
        cleared here too, and the next Pre-check is always a real one.
        """

        if self.invalid:
            raise PairStateMachineError("This session is marked invalid (a recorded file no longer matches its checksum)")
        if self.state not in (PairState.STOPPED, PairState.PAUSED):
            raise PairStateMachineError("Restart is only valid from Stopped or Paused")
        if self._on_restart is not None:
            self._on_restart()
        self.precheck_attempts = 0
        self.pair_retry_used = False
        self.pair_retry_count = 0
        self.stop_context = None
        self._paused_from = None
        self._carry_forward_precheck = False
        self.state = PairState.PRE_CHECK
        return self.state


__all__ = [
    "PRE_CHECK_MAX_ATTEMPTS",
    "PairState",
    "RunOutcome",
    "PairStateMachineError",
    "StopContext",
    "PairStateMachine",
]
