"""Pre-run validation: the six-gate sealed pre-run sequence.

This copies the refuse-and-stop sealing pattern already used by the
Main-experiment readiness block (checkpoint 29, ``MainExperimentAuthority``
in ``eeg/acquisition/main_experiment.py``) rather than inventing a new
gating mechanism, per the build condition on the pre-run flow proposal
(``docs/coordination/PRE_RUN_FLOW_PROPOSAL_2026-09-06.md``).

Each gate is evaluated only once every earlier gate has sealed (passed); a
gate that has not sealed locks every gate after it, so the operator can
never skip ahead. **Gate 4 is RETIRED:** the boundary-calibration
gate no longer exists. The row keeps its number so the six server gate keys
do not renumber (gate 6 stays gate 6), but it is a pass-through that never
blocks, never calls a check, and is not shown on the operator page. Gate 5
(EEG preflight including battery) has no implementing check unless a
caller injects one and is otherwise rendered as a fixed "not yet run"
placeholder rather than calling a check that does not exist.

This module is deliberately dependency-injected (the same shape as
``MainExperimentAuthority``) it knows nothing about HTTP, hardware, or the
FastAPI app. The wiring that supplies real checks lives in
``eeg/routes_pre_run.py``.

The optional ``d16_preflight_check`` constructor argument (gate 5)
built by ``eeg/acquisition/link_readiness.py``, gives gate 5 a real,
re-derived-every-poll check; a caller that does not supply it keeps gate 5 as
the fixed "not yet run" placeholder.
"""

from __future__ import annotations

from typing import Callable, Mapping, Sequence

SCHEMA_VERSION = "pre_run_validation.v1"

GATE_NAMES: tuple[str, ...] = (
    "Connections",
    "Device liveness",
    "Policy loaded & approved",
    "Retired step",
    "EEG preflight (battery)",
    "Protocol readiness",
)

#: gate 4 (the former boundary-calibration gate) is retired. It keeps
#: its server key and number so nothing renumbers, and is a pass-through.
RETIRED_STEPS = frozenset({4})
RETIRED_STATUS = "retired"
RETIRED_MESSAGE = (
    "Retired: this step no longer exists and never blocks."
)

# Steps with no implementing check anywhere in the codebase yet.
# Rendered as a fixed "not yet run" placeholder rather than calling a check.
PLACEHOLDER_STEPS = frozenset({5})

PLACEHOLDER_MESSAGES: Mapping[int, str] = {
    5: (
        "EEG preflight checks, including battery and electrode contact, "
        "are not yet available in this version."
    ),
}


def _locked_row(step: int, name: str, waiting_on: int) -> dict:
    return {
        "step": step,
        "name": name,
        "status": "locked",
        # Item 6: name the gate, never its internal number -- the operator
        # sees one step numbering (the Pre-run checklist's), not these keys.
        "message": f"Locked until {GATE_NAMES[waiting_on - 1]} passes.",
        "action": None,
        "detail": {},
    }


class PreRunValidation:
    """Evaluate the six-gate Pre-run validation sequence.

    ``connections_check``, ``liveness_check``, ``policy_check`` and
    ``protocol_readiness_check`` are each a zero-argument callable
    returning a mapping with at least ``passed`` (bool) and ``message``
    (str); optionally ``action`` (str) and ``detail`` (mapping). Gate 4 is a
    retired pass-through. Gate 5 is rendered as a "not yet run"
    placeholder whenever no check is supplied for it — the default, unless a
    caller injects ``d16_preflight_check``. Nothing after a placeholder or
    blocked gate can seal until it does.
    """

    def __init__(
        self,
        *,
        connections_check: Callable[[], Mapping],
        liveness_check: Callable[[], Mapping],
        policy_check: Callable[[], Mapping],
        protocol_readiness_check: Callable[[], Mapping],
        d16_preflight_check: Callable[[], Mapping] | None = None,
    ) -> None:
        self._checks: dict[int, Callable[[], Mapping]] = {
            1: connections_check,
            2: liveness_check,
            3: policy_check,
            6: protocol_readiness_check,
        }
        if d16_preflight_check is not None:
            self._checks[5] = d16_preflight_check
        self._placeholder_steps = frozenset(PLACEHOLDER_STEPS - self._checks.keys())

    def status(self) -> dict:
        rows: list[dict] = []
        sealed_through = 0
        blocked_at: int | None = None

        for step, name in enumerate(GATE_NAMES, start=1):
            if step in RETIRED_STEPS:
                # a retired pass-through. Never blocks, never calls a
                # check, and is never "locked": it reads the same whether or
                # not an earlier gate blocked. It counts as satisfied so the
                # chain continues past it.
                rows.append(
                    {
                        "step": step,
                        "name": name,
                        "status": RETIRED_STATUS,
                        "message": RETIRED_MESSAGE,
                        "action": None,
                        "detail": {"retired": True, "decision": "D-61"},
                    }
                )
                if blocked_at is None:
                    sealed_through = step
                continue

            if blocked_at is not None:
                rows.append(_locked_row(step, name, blocked_at))
                continue

            if step in self._placeholder_steps:
                rows.append(
                    {
                        "step": step,
                        "name": name,
                        "status": "not_yet_run",
                        "message": PLACEHOLDER_MESSAGES[step],
                        "action": None,
                        "detail": {},
                    }
                )
                blocked_at = step
                continue

            result = dict(self._checks[step]() or {})
            passed = bool(result.get("passed"))
            rows.append(
                {
                    "step": step,
                    "name": name,
                    "status": "passed" if passed else "blocked",
                    "message": str(result.get("message") or ""),
                    "action": (result.get("action") if not passed else None),
                    "detail": dict(result.get("detail") or {}),
                }
            )
            if passed:
                sealed_through = step
            else:
                blocked_at = step

        ready = sealed_through == len(GATE_NAMES)
        return {
            "schema_version": SCHEMA_VERSION,
            "gates": rows,
            "ready": ready,
            "next_action": self._next_action(rows, ready),
        }

    @staticmethod
    def _next_action(rows: Sequence[Mapping], ready: bool) -> str:
        if ready:
            return "All checks passed — Run is unlocked."
        for row in rows:
            if row["status"] in {"blocked", "not_yet_run"}:
                if row["status"] == "not_yet_run":
                    return f"Next: {row['name']} has not run yet."
                return f"Next: fix {row['name']}."
        return "Preparation validation has not started."
