"""The planned Run count: one source for dataset building, the analysis gate, the statistics and the reports.

A campaign records the number of Runs it plans when it is created (``run_count`` in its state; the
technical-validation slot count). Main plans the configured study count, ``EXPERIMENT1_DESIGN.formal_run_count``
(24 by default, as preregistered). Everything downstream reads that one value; none of it holds a literal 24.

The Runs form odd/even reversal pairs, so the count is an even whole number from 2.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from eeg.contracts.scientific_design import EXPERIMENT1_DESIGN

MIN_RUN_COUNT = 2


def study_run_count() -> int:
    """The configured study count (Main plans exactly this many Runs)."""

    return int(EXPERIMENT1_DESIGN.formal_run_count)


def validate_run_count(value) -> int:
    """An even whole number, at least 2; else ``ValueError``."""

    if isinstance(value, bool) or not isinstance(value, int) or value < MIN_RUN_COUNT or value % 2:
        raise ValueError(f"the planned Run count must be an even whole number from {MIN_RUN_COUNT} (got {value!r})")
    return int(value)


def pair_count(run_count: int) -> int:
    """Odd/even reversal pairs in a set of ``run_count`` Runs."""

    return validate_run_count(run_count) // 2


def run_count_of(manifest: Mapping | None, default: int | None = None) -> int:
    """The planned Run count a saved dataset or analysis manifest records (``run_count``)."""

    value = (manifest or {}).get("run_count", default)
    return validate_run_count(value if value is not None else study_run_count())


def slot_ids(run_count: int) -> list[str]:
    """``run_001`` .. ``run_NNN`` for a planned count."""

    return [f"run_{number:03d}" for number in range(1, validate_run_count(run_count) + 1)]


# --- Main planned Run count (PM pm162, step 1) ------------------------------------------
#
# The human researcher: Main is not locked to 24 Runs; 24 is the default; the report states
# how many were set. ``EXPERIMENT1_DESIGN.formal_run_count`` (24) stays the SLOT POOL (12
# odd/even reversal pairs, frozen allocation). Main PLANS a prefix of that pool: slots 1..N,
# pairs 1..N/2, for an even N. Reading a written count accepts 2 to 24
# (validate_main_planned_run_count); booking one needs 8 to 24, 2 to 8 in Main test mode (validate_bookable_main_planned_run_count,
# PM pm247, D-150).
#
# Where the count lives:
#   * before the first Main booking: the optional config key
#     ``design.main_planned_run_count: {value: N}`` in config/study_config.yaml (24 when the
#     key is absent, so every existing config, digest and fingerprint is unchanged);
#   * from the first Main booking on: ``record_refs["planned_main_run_count"]`` in the
#     COLLECTION_ACTIVE study-state record (immutable). A record from before this field
#     existed reads as 24.
#
# :func:`main_planned_run_count` is the single read API. Nothing reads the config key after
# booking except :func:`main_planned_run_count_refusal`, the integrity guard, which refuses
# Main (code ``main_planned_run_count_changed_after_booking``) when the configured value no
# longer equals the recorded one.

#: The optional config key, under ``design``.
MAIN_PLANNED_RUN_COUNT_CONFIG_KEY = "main_planned_run_count"
#: The field the first Main booking writes into the COLLECTION_ACTIVE ``record_refs``.
PLANNED_MAIN_RUN_COUNT_RECORD_KEY = "planned_main_run_count"
#: Review C2: beside it, where the booked count came from -- the operator's Campaign-page choice
#: (T-452) or the configuration. Once booked from an operator choice the recorded count is the only
#: authority: neither the choice file nor the config fallback is compared with it again. A record
#: without this field (a booking from before it existed) keeps the configuration guard.
PLANNED_MAIN_RUN_COUNT_SOURCE_KEY = "planned_main_run_count_source"
PLANNED_COUNT_SOURCE_OPERATOR_CHOICE = "operator_choice"
PLANNED_COUNT_SOURCE_CONFIGURED = "configured"
PLANNED_COUNT_SOURCES = frozenset({PLANNED_COUNT_SOURCE_OPERATOR_CHOICE, PLANNED_COUNT_SOURCE_CONFIGURED})
#: Refusal codes.
MAIN_PLANNED_RUN_COUNT_CHANGED = "main_planned_run_count_changed_after_booking"
MAIN_PLANNED_RUN_COUNT_INVALID = "main_planned_run_count_invalid"
MAIN_PLANNED_RUN_COUNT_CONFIG_UNAVAILABLE = "main_planned_run_count_config_unavailable"
MAIN_PLANNED_RUN_COUNT_IMMUTABLE = "main_planned_run_count_immutable"
MAIN_PLANNED_RUN_COUNT_RECORD_INVALID = "main_planned_run_count_record_invalid"

#: Study phases in which the first Main booking has happened (the record is authoritative).
_BOOKED_PHASES = frozenset({"collection_active", "collection_complete", "analysis_unlocked"})
_EXPERIMENT_ID = EXPERIMENT1_DESIGN.experiment_id


# --- Main planned Run count chosen on the Campaign page (T-452, researcher's ruling pm215) ----
#
# Before the first Main booking the operator picks the count on the Campaign page, like the
# technical-validation Run count: even, from MAIN_PLANNED_MINIMUM_RUNS (8) to the slot pool (24),
# default 24. The Start saves it beside the study state (Experiment1StudyState.
# select_main_planned_run_count); the first booking records it; it is locked afterwards. The config
# key above stays only as the fallback default when no choice was made, and a Start whose planned
# count is below the minimum is refused. In Main test mode only the minimum is 2 (pm348,
# main_planned_minimum_runs) and the maximum 8 (pm349, main_planned_maximum_runs). The real-Main minimum is a module constant so that the count-2 test
# walks can lower it in-process (monkeypatch); nothing an operator, a page, the API or the config
# can supply changes it.

#: The smallest Main planned count an operator may choose (and a Main Start accepts).
MAIN_PLANNED_MINIMUM_RUNS = 8
#: PM pm348 item 1 (Proposal A): in Main TEST MODE only (the server started with --main-test-mode; the
#: switch is read once at boot by eeg.main_test_mode and cannot change while the server runs) the smallest
#: planned count is 2 and (pm349) the largest is 8, so a test sitting of 2, 4, 6 or 8 Runs is chosen before
#: the first Start. Real Main keeps MAIN_PLANNED_MINIMUM_RUNS (8) to the slot pool (24); the even rule is unchanged.
MAIN_TEST_MODE_PLANNED_MINIMUM_RUNS = 2
MAIN_PLANNED_RUN_COUNT_OUT_OF_RANGE = "main_planned_run_count_out_of_range"
MAIN_PLANNED_RUN_COUNT_ODD = "main_planned_run_count_odd"
#: PM pm247: a booked Main record whose recorded count is below the minimum (only an old record from
#: before the floor was enforced at the booking, or a hand-made one) is read as recorded but no further
#: Main Run is collected on it.
MAIN_PLANNED_RUN_COUNT_BELOW_MINIMUM = "main_planned_run_count_below_minimum"


class MainPlannedCountRefused(ValueError):
    """An operator/API Main planned count that is not an even whole number from 8 to 24 (2 to 8 in Main test mode)."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


def main_planned_minimum_runs() -> int:
    """The smallest Main planned count this server accepts: MAIN_PLANNED_MINIMUM_RUNS (8) in real Main,
    MAIN_TEST_MODE_PLANNED_MINIMUM_RUNS (2) when the server was booted in Main test mode (pm348)."""

    from eeg import main_test_mode

    floor = int(MAIN_PLANNED_MINIMUM_RUNS)
    if main_test_mode.current().enabled:
        return min(floor, int(MAIN_TEST_MODE_PLANNED_MINIMUM_RUNS))
    return floor


def main_planned_maximum_runs() -> int:
    """The largest Main planned count this server accepts: the slot pool (24) in real Main; in Main test
    mode the registered test sitting of up to 8 Runs (pm349 F4,
    ``eeg.main_test_mode.PREREGISTERED_TEST_RUN_COUNT``)."""

    from eeg import main_test_mode

    pool = main_slot_pool_count()
    if main_test_mode.current().enabled:
        return min(pool, int(main_test_mode.PREREGISTERED_TEST_RUN_COUNT))
    return pool


def _validate_floor(value, consequence: str) -> int:
    low, high = main_planned_minimum_runs(), main_planned_maximum_runs()
    if isinstance(value, bool) or not isinstance(value, int) or value < low or value > high:
        raise MainPlannedCountRefused(
            f"The Main planned Run count must be an even number of Runs from {low} to {high} "
            f"(got {value!r}). {consequence}",
            MAIN_PLANNED_RUN_COUNT_OUT_OF_RANGE,
        )
    if value % 2:
        raise MainPlannedCountRefused(
            f"The Main planned Run count must be an even number of Runs (pairs): {value} is odd. "
            f"Use {value - 1} or {value + 1}. {consequence}",
            MAIN_PLANNED_RUN_COUNT_ODD,
        )
    return int(value)


def validate_operator_main_planned_run_count(value) -> int:
    """The Main planned count an operator (page or API) may choose: an even whole number from
    :func:`main_planned_minimum_runs` to :func:`main_planned_maximum_runs` (8 to 24; 2 to 8 in Main test mode); else
    :class:`MainPlannedCountRefused`."""

    return _validate_floor(value, "Nothing was started.")


def validate_bookable_main_planned_run_count(value) -> int:
    """THE BOOKING RULE (PM pm247): the only counts the first Main booking may record -- an even whole
    number from 8 to 24 (2 to 8 in Main test mode; :func:`main_planned_minimum_runs`, :func:`main_planned_maximum_runs`), whatever path books (the
    Campaign Start, the typed study-state transition, the attempt registry's reservation); else
    :class:`MainPlannedCountRefused` and nothing is booked. Reading an already-written count uses
    :func:`validate_main_planned_run_count` instead."""

    return _validate_floor(value, "Nothing was booked.")


def main_slot_pool_count() -> int:
    """The Main slot pool: the frozen allocation's slot count (24 = 12 pairs)."""

    return study_run_count()


def validate_main_planned_run_count(value) -> int:
    """THE READ RULE: an even whole number from 2 to the slot pool (24); else ``ValueError`` with a plain
    reason. It checks a count that is already written (a booked record, a saved dataset, a config value
    read before booking, slot/pair ids) and keeps every such record readable. It never authorises a
    booking: the booking applies :func:`validate_bookable_main_planned_run_count` (PM pm247)."""

    pool = main_slot_pool_count()
    if (
        isinstance(value, bool) or not isinstance(value, int)
        or value < MIN_RUN_COUNT or value > pool or value % 2
    ):
        raise ValueError(
            f"the Main planned Run count must be an even whole number from {MIN_RUN_COUNT} to {pool} "
            f"(got {value!r})"
        )
    return int(value)


def configured_main_planned_run_count(config: Mapping | None = None) -> int:
    """The configured Main planned count: ``design.main_planned_run_count.value``, 24 when absent.

    ``config`` is a study-config document (``eeg.study_config.load``); ``None`` loads the
    active config now (raises ``eeg.study_config.StudyConfigError`` when it cannot be read).
    Raises ``ValueError`` when the value is not a valid planned count. Call this only BEFORE
    the first Main booking (or in the integrity guard); afterwards read
    :func:`main_planned_run_count`.
    """

    if config is None:
        from eeg import study_config  # lazy: study_config is a heavier stage-1 module

        config = study_config.load(study_config.ACTIVE_CONFIG_PATH)
    design = (config or {}).get("design") or {}
    entry = design.get(MAIN_PLANNED_RUN_COUNT_CONFIG_KEY)
    if entry is None:
        return main_slot_pool_count()
    if not isinstance(entry, Mapping) or set(entry) != {"value"}:
        raise ValueError("design.main_planned_run_count must be an object with exactly 'value'")
    return validate_main_planned_run_count(entry["value"])


def _state_record(state_or_root) -> dict:
    if isinstance(state_or_root, Mapping):
        return dict(state_or_root)
    current = getattr(state_or_root, "current", None)
    if callable(current):
        return current()
    if isinstance(state_or_root, (str, Path)):
        from eeg.acquisition.study_state import Experiment1StudyState  # lazy: avoids a cycle

        return Experiment1StudyState(state_or_root).current()
    raise TypeError("expected a study-state record, an Experiment1StudyState or a data root path")


def main_booked(state_or_root) -> bool:
    """True once the first Main booking has happened (study phase collection_active or later)."""

    return str(_state_record(state_or_root).get("study_phase")) in _BOOKED_PHASES


def recorded_main_planned_run_count(state_or_root) -> int | None:
    """The count the first Main booking recorded; ``None`` before booking.

    A booked record without the field (written before this field existed) reads as 24.
    Raises ``ValueError`` when a recorded value is not a valid planned count.
    """

    state = _state_record(state_or_root)
    if str(state.get("study_phase")) not in _BOOKED_PHASES:
        return None
    refs = state.get("record_refs") or {}
    if PLANNED_MAIN_RUN_COUNT_RECORD_KEY not in refs:
        return main_slot_pool_count()
    return validate_main_planned_run_count(refs[PLANNED_MAIN_RUN_COUNT_RECORD_KEY])


def booked_from_operator_choice(state_or_root) -> bool:
    """Review C2: True when the first Main booking recorded the operator's Campaign-page choice."""

    refs = _state_record(state_or_root).get("record_refs") or {}
    return refs.get(PLANNED_MAIN_RUN_COUNT_SOURCE_KEY) == PLANNED_COUNT_SOURCE_OPERATOR_CHOICE


def main_planned_run_count(
    state_or_root, *, config: Mapping | None = None, configured: int | None = None
) -> int:
    """THE read API: how many Main Runs are planned.

    ``state_or_root``: a study-state record (dict), an ``Experiment1StudyState`` or a data
    root (the root in use -- the Main test root in Main test mode). Once booked, returns the
    recorded count and never reads the config. Before booking, returns ``configured`` when
    given, else the configured value from ``config`` (or the active config), 24 by default.
    """

    recorded = recorded_main_planned_run_count(state_or_root)
    if recorded is not None:
        return recorded
    if configured is not None:
        return validate_main_planned_run_count(configured)
    return _configured_for(state_or_root, config)


def _configured_for(state_or_root, config: Mapping | None) -> int:
    """The configured count: from ``config`` when given; else the study-state object's own
    configured source (``Experiment1StudyState.configured_main_planned_run_count``); else the
    active config."""

    if config is None:
        source = getattr(state_or_root, "configured_main_planned_run_count", None)
        if callable(source):
            return source()
    return configured_main_planned_run_count(config)


def _is_config_unavailable(exc: Exception) -> bool:
    from eeg.study_config import StudyConfigError  # lazy

    return isinstance(exc, (StudyConfigError, OSError))


def main_planned_run_count_refusal(
    state_or_root, *, config: Mapping | None = None, configured: int | None = None
) -> dict | None:
    """The integrity guard. ``None`` when Main may proceed on the planned count; else a refusal
    ``{"code", "reason", "recorded", "configured"}``.

    Before booking there is nothing recorded, so ``None`` (an invalid configured value is
    refused at config load and by the booking itself). After booking, the configured value
    (``configured``, else from ``config``, else the active config) must equal the recorded one.
    """

    recorded = recorded_main_planned_run_count(state_or_root)
    if recorded is None:
        return None
    if booked_from_operator_choice(state_or_root):
        return None  # review C2: the recorded count is the authority; nothing else is compared
    if configured is None:
        try:
            configured = _configured_for(state_or_root, config)
        except Exception as exc:  # noqa: BLE001 -- refused by code, never raised
            code = getattr(exc, "code", None) or (
                MAIN_PLANNED_RUN_COUNT_CONFIG_UNAVAILABLE if _is_config_unavailable(exc)
                else MAIN_PLANNED_RUN_COUNT_INVALID
            )
            return {"code": code, "reason": str(exc), "recorded": recorded, "configured": None}
    if configured != recorded:
        return {
            "code": MAIN_PLANNED_RUN_COUNT_CHANGED,
            "reason": (
                f"The Main planned Run count was recorded as {recorded} at the first Main booking, "
                f"but the study configuration now says {configured}. The count cannot change after "
                f"the first booking: set design.main_planned_run_count back to {recorded}."
            ),
            "recorded": recorded, "configured": configured,
        }
    return None


def main_slot_ids(count: int) -> list[str]:
    """Main allocation slot ids for a planned count: ``experiment1.v1-run-01`` .. ``-run-NN``."""

    return [f"{_EXPERIMENT_ID}-run-{n:02d}" for n in range(1, validate_main_planned_run_count(count) + 1)]


def main_pair_ids(count: int) -> list[str]:
    """Main reversal pair ids for a planned count: ``experiment1.v1-pair-01`` .. ``-pair-(N/2)``."""

    return [f"{_EXPERIMENT_ID}-pair-{n:02d}" for n in range(1, validate_main_planned_run_count(count) // 2 + 1)]


# --- Decision floor (PM pm162, lane B2) -------------------------------------------------
#
# Below this many analysed Runs the confirmatory families issue NO decision: the tables are
# the same, but each verdict reads "Descriptive only (N runs; decisions need at least 8)".
# 8 is the decided minimum number of planned Runs at which the report issues decisions (researcher
# decision recorded on issue #588 pm165); below it every number is shown with 'Descriptive only'.
# The one place this number lives. At 8 Runs and above (24 included) nothing changes.
MAIN_DECISION_MINIMUM_RUNS = 8
#: The saved decision state of a deciding-family test below the floor.
DESCRIPTIVE_ONLY_DECISION = "descriptive_only_below_decision_minimum"


def decisions_issued_for(run_count: int) -> bool:
    """True when ``run_count`` analysed Runs reach the decision floor (8, the decided minimum)."""

    return int(run_count) >= MAIN_DECISION_MINIMUM_RUNS


def descriptive_only_label(run_count: int | None) -> str:
    """The verdict cell shown instead of a decision below the floor."""

    runs = f"{int(run_count)} runs; " if isinstance(run_count, int) and not isinstance(run_count, bool) else ""
    return f"Descriptive only ({runs}decisions need at least {MAIN_DECISION_MINIMUM_RUNS})"
