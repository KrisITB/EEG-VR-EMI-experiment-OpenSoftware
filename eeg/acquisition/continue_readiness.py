"""Canonical Continue-admission readiness check (GitHub
round #2 -- "one door, real brake" as
already specified).

 (authorized by the operator; cited here
never executed -- its own reproduction script is not run against production
code paths, and its ``coordination/knowledge/specialists/codex-independent-
audit/`` folder is not touched) demonstrated that neither Continue door
re-checks full readiness before resuming into Run collection:

- **CON**: ``eeg/routes_pair_state.py``'s pair-state Continue door
  reaches Run collection digest re-verification + an impedance
  probe only -- with a disconnected VR device still producing
  ``ready=false`` from the pre-run panel, Continue succeeds with zero
  device-readiness reads.
- **CON**: the generic ``/api/protocols/continue`` door
  (``eeg/operator_flow.py``'s ``ProtocolOperatorFlow.continue_protocol``)
  has no pair-state awareness at all and can dispatch straight into
  ``ProtocolConductor.start`` regardless of what state
  ``PairStateMachine`` is.

This module is the single canonical admission function both doors now call.
It evaluates exactly the same criteria the ``eeg/routes_pre_run.py`` pre-run
panel uses for gates 1/2/3: connections, device liveness, policy approvals
(gate 4 is retired, and is not evaluated here) -- plus the *raw* gate-5
link-readiness fact ("is the EEG node linked, is its stream present, is the
Quest headset linked" -- see
``eeg/acquisition/link_readiness.py:evaluate_link_readiness``), **not**
gate 5's own pre-run-panel wrapper, which is deliberately hard-wired to
never report ``passed: True`` because the battery/electrode-contact
components have no implementing check yet. Reusing that wrapper unchanged
here would mean Continue could never succeed at all, in any state, forever
-- a strictly worse outcome than today's gap, not a fix for it. Using the
raw, honest link-readiness fact instead gives Continue admission on the one
component that *is* real (link presence) without silently claiming a
battery/electrode-contact preflight happened. This tradeoff is documented
here and in the PR description; it is a deliberate scope decision, not an
oversight.

**Gate 6 (``MainExperimentAuthority`` / protocol readiness) is deliberately
NOT in this check set (round
#2).** An earlier revision of this module inherited gate 6 from the
pre-run-panel check set, but gate 6 is a Main-*collection* authorization
gate (real hardware, preregistration freeze, Main phase started) -- it can
never pass in the current environment (Main is unauthorised, `CLAUDE.md`
§2 rule 4) and its inclusion meant every Continue attempt, for every pair,
in every state, always failed: a worse regression than the CON/02 gap
this module exists to close. Continue's job is pair-level readiness (is
this pair's link, impedance, digest and policy approvals genuinely ready to
resume) -- Main-collection authorization is a separate concern, decided
once at the Main-collection boundary, not on every pair-level resume. The
``protocol_readiness_check`` parameter below stays accepted (for any caller
or test that wants to evaluate it explicitly) but is optional and omitted
by both production doors' wiring.

Every check callable is built once, by
``eeg.routes_pre_run.build_readiness_checks(state, bfm)`` -- the exact same
function the pre-run panel itself uses -- so this module and the pre-run
panel can never silently drift apart into two different definitions of
"ready".

Fail-closed by construction: any check callable that raises is treated as
a failed check (never silently skipped, never treated as passed), and the
overall result is ``passed`` only when every supplied check passes.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Callable, Mapping, Sequence

READINESS_SCHEMA_VERSION = "continue_readiness.v1"


def _default_clock() -> str:
    return datetime.now(timezone.utc).isoformat()


def _run_one_check(name: str, fn: Callable[[], Mapping] | None) -> dict | None:
    if fn is None:
        return None
    try:
        result = dict(fn() or {})
    except Exception as exc:  # a check must never crash admission -- fail closed
        return {
            "name": name,
            "passed": False,
            "message": f"{name} check raised {type(exc).__name__}: {exc}",
            "detail": {"exception_type": type(exc).__name__},
        }
    return {
        "name": name,
        "passed": bool(result.get("passed")),
        "message": str(result.get("message") or ""),
        "detail": dict(result.get("detail") or {}),
    }


def _evidence_digest(payload: Mapping) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_evidence_digest(evidence: Mapping) -> bool:
    """Recompute ``evidence``'s digest and compare it against the stored
    ``evidence_digest``.

a truthy ``evidence_digest`` alone
    proves nothing about the dict's contents -- a caller could relabel
    ``pair_binding.run_id`` on a foreign run's evidence, or flip the
    top-level ``passed`` flag on a genuinely-failing record, and both
    would still carry *some* non-empty string in that field. This function
    is the actual integrity check: it rebuilds the exact payload
    ``evaluate_continue_readiness`` digested (every field except
    ``evidence_digest`` itself) and confirms the stored digest still
    matches. A caller (``ProtocolConductor._run``'s execution-boundary
    guard) that trusts only ``bool(evidence.get("evidence_digest"))``
    is not verifying the digest at all -- it is checking that a string
    happens to be non-empty.
    """
    if not isinstance(evidence, Mapping):
        return False
    stored_digest = evidence.get("evidence_digest")
    if not stored_digest:
        return False
    payload = {k: v for k, v in evidence.items() if k != "evidence_digest"}
    return _evidence_digest(payload) == stored_digest


def evaluate_continue_readiness(
    *,
    connections_check: Callable[[], Mapping],
    liveness_check: Callable[[], Mapping],
    policy_check: Callable[[], Mapping],
    protocol_readiness_check: Callable[[], Mapping] | None = None,
    link_readiness_check: Callable[[], Mapping] | None = None,
    pair_binding: Mapping,
    clock: Callable[[], str] | None = None,
) -> dict:
    """Evaluate full Continue-admission readiness and produce bound evidence.

    Parameters
    ----------
    connections_check, liveness_check, policy_check:
        The same gate 1/2/3 checks the pre-run panel uses. Required.
    protocol_readiness_check:
        Gate 6 (``MainExperimentAuthority``, Main-collection authorization).
        Optional and, by design, NOT supplied by either production Continue
        door (see the module docstring) -- Main-collection
        authorization is a different concern from pair-level Continue
        readiness. Accepted only so a caller that genuinely wants it
        evaluated (a unit test, or a future Main-collection-specific door)
        still can.
    link_readiness_check:
        The raw gate-5 link-readiness fact-check (not the pre-run panel's
        never-passes wrapper). Optional only so a caller in a context with
        no device layer at all (a pure unit test) can omit it; production
        wiring always supplies it.
    pair_binding:
        Identifying/configuration fields this evidence is bound to (for
        example ``hypothesis_name``, ``input_type``, ``scientific_purpose``,
        ``precheck_attempt``) -- included verbatim in the evidence record and
        folded into its digest, so the evidence cannot be replayed against a
        different pair/configuration without the digest changing.
    clock:
        Overridable for tests; defaults to real UTC time.

    Returns
    -------
    dict with ``passed`` (bool), ``reasons`` (list[str], one per failed
    check), ``checks`` (list of per-check result dicts), and ``evidence``
    (the integrity-digest record: the checks, the pair binding, ``passed``,
    ``checked_at``, and a ``evidence_digest`` SHA-256 binding all of it
    together -- this project has no asymmetric signing key infrastructure,
    so this is a content-addressed integrity binding an operator or
    reviewer can recompute and compare, not a non-repudiation signature;
    AUD15-02/provenance note: the prior
    "signed-shape" name overstated this as something closer to
    cryptographic signing).
    """

    named_checks: list[tuple[str, Callable[[], Mapping] | None]] = [
        ("connections", connections_check),
        ("device_liveness", liveness_check),
        ("policy_approvals", policy_check),
        ("link_readiness", link_readiness_check),
        ("protocol_readiness", protocol_readiness_check),
    ]

    rows: list[dict] = []
    reasons: list[str] = []
    for name, fn in named_checks:
        row = _run_one_check(name, fn)
        if row is None:
            continue
        rows.append(row)
        if not row["passed"]:
            reasons.append(f"{name}: {row['message'] or 'not ready'}")

    overall_passed = bool(rows) and all(row["passed"] for row in rows)
    checked_at = (clock or _default_clock)()

    evidence_payload = {
        "schema_version": READINESS_SCHEMA_VERSION,
        "pair_binding": dict(pair_binding),
        "checks": [
            {"name": row["name"], "passed": row["passed"], "message": row["message"]}
            for row in rows
        ],
        "passed": overall_passed,
        "checked_at": checked_at,
    }
    evidence = {
        **evidence_payload,
        "evidence_digest": _evidence_digest(evidence_payload),
    }

    return {
        "passed": overall_passed,
        "reasons": reasons,
        "checks": rows,
        "evidence": evidence,
    }


__all__ = [
    "READINESS_SCHEMA_VERSION",
    "evaluate_continue_readiness",
    "verify_evidence_digest",
]
