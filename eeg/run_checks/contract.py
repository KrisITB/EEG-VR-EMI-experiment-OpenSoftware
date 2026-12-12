"""The run-check contract: the only thing a check module imports from this package.

A run check is a small module (``eeg/run_checks/checks/<name>.py``) that
answers one question before a Run starts and returns a :class:`CheckResult`.
The controller (``eeg/run_checks/controller.py``) selects the checks that
apply, runs them in registry order (``eeg/run_checks/registry.py``) and stops
at the first one that refuses or pauses. Adding, dropping or reordering a
check is a registry edit plus that check's own test.

The stream rule is enforced by type: a check receives a :class:`BoardPort`,
which can only *ask* the board manager about its state. It has no method that
stops or starts the stream or touches the SD card, so no check can open a
stream window of its own. Board actions (stream stop and restart, marker
mode, SD open) belong to the board manager and the controller.

A STOPPED check runs only inside the board's own run-start stop window
(``BrainFlowManager.prepare_run_start``), after the ``//`` pre-query has proved
default mode and before ``/4``. It is handed a :class:`StoppedBoardPort`: the
``?`` register readback and the ``//`` board-mode query, nothing else, and the
port refuses every call once the window has closed.
"""

from __future__ import annotations

import enum
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from eeg.contracts.purpose import AcquisitionPurpose


class Scope(enum.Flag):
    """When a check runs. The controller is asked for one occasion; a check
    runs when its own scope contains that occasion."""

    FIRST_RUN = 1  # the first Run of a campaign (Start)
    EVERY_RUN = 2  # each later Run of the campaign
    RESUME = 4  # the first Run after a Resume
    ALWAYS = FIRST_RUN | EVERY_RUN | RESUME


class StreamNeed(enum.Enum):
    """The stream state a check needs. STOPPED checks run only inside the
    board's own stop window (a later phase); RUNNING and EITHER checks run on
    the live stream before anything is stopped."""

    STOPPED = "stopped"
    RUNNING = "running"
    EITHER = "either"


class OnFail(enum.Enum):
    """What a failed check does to the Run."""

    REFUSE_RUN = "refuse_run"
    PAUSE = "pause"
    ADVISORY = "advisory"


#: Every acquisition purpose, for checks that apply to all of them.
ALL_PURPOSES: frozenset[str] = frozenset(purpose.value for purpose in AcquisitionPurpose)

#: ``reason_code`` of a passed check.
PASSED_REASON_CODE = "passed"

#: ``reason_code`` of a check that raised instead of answering (fail closed).
CHECK_COULD_NOT_RUN_REASON_CODE = "check_could_not_run"


def could_not_run_message(name: str, exc: BaseException) -> str:
    """The operator text for a check that raised: the run was not started."""

    return f"Check '{name}' could not run: {type(exc).__name__}: {exc}. The run was not started."


@dataclass(frozen=True)
class CheckResult:
    """One check's answer.

    ``message`` and ``operator_action`` are shown to the operator as they
    are. A check that wraps an existing gate keeps that gate's texts byte for
    byte (auto-retry and the operator page read them). ``evidence`` is what
    goes into the run manifest.
    """

    passed: bool
    message: str
    operator_action: str | None
    reason_code: str
    evidence: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_gate_mapping(cls, mapping: Mapping[str, Any], *, reason_code: str) -> "CheckResult":
        """Build a result from a readiness-gate mapping
        (``{"passed", "message", "action"?, "detail"}``). ``reason_code`` is
        used when the gate failed; a passed gate gets :data:`PASSED_REASON_CODE`."""

        passed = bool(mapping["passed"])
        return cls(
            passed=passed,
            message=mapping["message"],
            operator_action=mapping.get("action"),
            reason_code=PASSED_REASON_CODE if passed else reason_code,
            evidence=mapping.get("detail"),
        )

    def to_gate_mapping(self) -> dict[str, Any]:
        """The readiness-gate mapping this result came from, with the same
        keys in the same order (``action`` only when there is one)."""

        mapping: dict[str, Any] = {"passed": self.passed, "message": self.message}
        if self.operator_action is not None:
            mapping["action"] = self.operator_action
        mapping["detail"] = self.evidence
        return mapping


@runtime_checkable
class BoardPort(Protocol):
    """What a check may ask the board manager: queries only."""

    def configuration_status(self) -> dict: ...

    def hardware_identity(self) -> dict: ...

    @property
    def sample_rate(self) -> Any: ...


class QueryOnlyBoard:
    """A :class:`BoardPort` over the real board manager.

    It forwards the three queries and nothing else, so a check handed this
    object cannot stop or start the stream, send a board command or touch the
    SD card. A query the manager does not have raises ``AttributeError``
    exactly as the manager itself would; ``sample_rate`` reads as ``None``
    when absent, as ``getattr(bfm, "sample_rate", None)`` does.
    """

    __slots__ = ("_bfm",)

    def __init__(self, bfm: Any) -> None:
        object.__setattr__(self, "_bfm", bfm)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("QueryOnlyBoard is read-only")

    def configuration_status(self) -> dict:
        return self._bfm.configuration_status()

    def hardware_identity(self) -> dict:
        return self._bfm.hardware_identity()

    @property
    def sample_rate(self) -> Any:
        return getattr(self._bfm, "sample_rate", None)


#: Board-manager (and board) method names a run check may never call: the
#: stream, SD, command, marker, connection and recovery actions. A
#: :class:`ReadOnlyBoardManager` returns a refusing stand-in for a *callable*
#: attribute with one of these names, or one starting with one of
#: :data:`BOARD_ACTION_PREFIXES` (every private method included), so
#: ``hasattr`` still answers truthfully but a call raises. Plain values
#: (flags, timestamps, identities) are read through unchanged.
BOARD_ACTION_NAMES: frozenset[str] = frozenset({
    "ingest_marker",
    "insert_marker",
    "simulated_impedance",
    "bind_running_loop",
    "reopen",
    "reconnect",
    "disconnect",
    "connect",
})
BOARD_ACTION_PREFIXES: tuple[str, ...] = (
    "stop_", "start_", "prepare_", "close_", "send_", "config_", "set_", "flush_",
    "release_", "recover", "restore_", "open_", "write_", "run_", "begin_", "end_",
    "stopped_window_", "_",
)


def _is_board_action(name: str, value: Any) -> bool:
    return callable(value) and (name in BOARD_ACTION_NAMES or name.startswith(BOARD_ACTION_PREFIXES))


class _RefusedBoardAction:
    """What a :class:`ReadOnlyBoardManager` returns for an action name: it
    exists (``hasattr`` is truthful) but calling it raises."""

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = name

    def __call__(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(f"A run check may not call the board action {self._name!r}")

    def __bool__(self) -> bool:
        return True


class ReadOnlyBoardManager:
    """A read-only view of the board manager for the checks that wrap an
    existing gate evaluator reading board-manager state beyond the three
    :class:`BoardPort` queries (run-check redesign B, phase 4: ``impedance``
    and ``eeg_preflight``, which read stream timestamps, the connection
    identity and the contact-record root).

    Attribute reads are forwarded. A stream, SD, command, marker, connection
    or recovery method (:data:`BOARD_ACTION_NAMES`,
    :data:`BOARD_ACTION_PREFIXES`) is returned as a stand-in that raises when
    called, so a check cannot stop or start the stream, send a board command
    or touch the SD card through it, while a capability probe
    (``hasattr(board, "config_board")``) still answers truthfully. The inner
    ``board`` is wrapped the same way. Writes raise. A name the manager does
    not have raises ``AttributeError`` exactly as the manager would.
    """

    __slots__ = ("_target",)

    def __init__(self, target: Any) -> None:
        object.__setattr__(self, "_target", target)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("ReadOnlyBoardManager is read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("ReadOnlyBoardManager is read-only")

    def __getattr__(self, name: str) -> Any:
        target = object.__getattribute__(self, "_target")
        value = getattr(target, name)  # AttributeError exactly as the target
        if _is_board_action(name, value):
            return _RefusedBoardAction(name)
        if name == "board" and value is not None:
            return ReadOnlyBoardManager(value)
        return value


@runtime_checkable
class StoppedBoardPort(Protocol):
    """What a STOPPED check may do inside the board's stop window: one ``?``
    register readback (compared; the comparison is returned) and one
    ``//`` board-mode query. No stop, start, mode change or SD command."""

    def register_readback(self) -> dict: ...

    def query_board_mode(self) -> dict: ...


class StoppedWindowBoard:
    """A :class:`StoppedBoardPort` over the board manager, valid only while
    the board's run-start stop window is open.

    The board manager creates it when the window opens and calls
    :meth:`close` in the window's ``finally``; every call after that raises.
    It forwards to the manager's window-only methods
    (``stopped_window_register_readback`` / ``stopped_window_mode_query``),
    which refuse on their own as well when no window is open.
    """

    __slots__ = ("_bfm", "_open")

    def __init__(self, bfm: Any) -> None:
        object.__setattr__(self, "_bfm", bfm)
        object.__setattr__(self, "_open", True)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("StoppedWindowBoard is read-only")

    @property
    def is_open(self) -> bool:
        return bool(self._open)

    def close(self) -> None:
        object.__setattr__(self, "_open", False)

    def _require_open(self) -> None:
        if not self._open:
            raise RuntimeError("The stopped-board port was used outside the board's run-start stop window")

    def register_readback(self) -> dict:
        self._require_open()
        return self._bfm.stopped_window_register_readback()

    def query_board_mode(self) -> dict:
        self._require_open()
        return self._bfm.stopped_window_mode_query()


@dataclass(frozen=True)
class StoppedCheckVerdict:
    """One STOPPED check's answer, as the board's stop window reads it.

    ``refuses``: the run must not start (a failed REFUSE_RUN or PAUSE check,
    or a check that could not run). ``board_state_unknown``: the check raised,
    so what reached the wire is not known and the board must not be put back
    into use (configuration recovery). ``message`` is the operator text.
    """

    name: str
    passed: bool
    refuses: bool
    message: str
    reason_code: str
    board_state_unknown: bool = False
    evidence: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class StoppedWindowCheck(Protocol):
    """What the board's stop window runs: named, called once with the port."""

    name: str

    def __call__(self, port: StoppedBoardPort) -> StoppedCheckVerdict: ...


@dataclass(frozen=True)
class RunCheckContext:
    """Read-only facts and narrow ports, built by the controller.

    ``state`` is the application state the existing gate functions already
    read. ``board`` is a :class:`BoardPort`. ``stopped_board`` is a
    :class:`StoppedBoardPort` given only to STOPPED checks inside the board's
    stop window, and is always ``None`` for RUNNING and EITHER checks.

    Phase 4: ``board_state`` is a :class:`ReadOnlyBoardManager` for the two
    checks whose wrapped evaluator reads more board-manager state than the
    three queries (``None`` when the context was built without one; those
    checks then fail closed). ``enforce_prerun_signature`` is ``False`` only
    for the in-process synthetic harness (``eeg.testing.arm_gate``), exactly
    as ``attempt_arm(..., enforce_prerun_signature=False)``: no Pre-run page to
    sign from and no operator headset session.
    """

    purpose: str
    occasion: Scope
    run_index: int
    is_resume: bool
    campaign_id: str | None
    state: Any
    board: BoardPort
    stopped_board: Any = None
    board_state: Any = None
    enforce_prerun_signature: bool = True


class RunCheck(Protocol):
    """A check module's ``CHECK`` object."""

    name: str
    purposes: frozenset[str]
    scope: Scope
    needs_stream: StreamNeed
    on_fail: OnFail

    def run(self, ctx: RunCheckContext) -> CheckResult: ...


@dataclass(frozen=True)
class DeclaredCheck:
    """A :class:`RunCheck` built from its declaration and one function.

    A module writes ``CHECK = DeclaredCheck(name=..., ..., evaluate=_evaluate)``
    so its metadata and its behaviour sit in one place.
    """

    name: str
    purposes: frozenset[str]
    scope: Scope
    needs_stream: StreamNeed
    on_fail: OnFail
    evaluate: Callable[[RunCheckContext], CheckResult]

    def run(self, ctx: RunCheckContext) -> CheckResult:
        return self.evaluate(ctx)
