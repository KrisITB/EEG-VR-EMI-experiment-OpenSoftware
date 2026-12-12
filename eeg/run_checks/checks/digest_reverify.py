"""Run check ``digest_reverify``: Arm step 5, the full-digest
re-verification of the accepted data at its ``pre_run_gate`` checkpoint.

Wraps ``eeg.routes_arm.digest_reverify_gate`` (texts unchanged; any error
fails closed inside it). Every Run, every purpose; a failure refuses the Run
(reason code ``"digest_reverify"``).

Read errors: a plain ``OSError`` while reading the accepted ledger or a raw file
is re-read once, immediately (researcher's decision, "one re-read on read
error"); the retry is recorded in the check's evidence (``read_error_retried``,
``read_error_retries``: file name, first error class, whether the second read
succeeded). A missing file, a digest mismatch, bad JSON, a schema or
consistency error and any other exception are never retried and still refuse
the Run; so does a second read error. See
``eeg.contracts.digest_reverification``.
"""

from __future__ import annotations

import eeg.routes_arm as routes_arm
from eeg.run_checks.contract import (
    ALL_PURPOSES,
    CheckResult,
    DeclaredCheck,
    OnFail,
    RunCheckContext,
    Scope,
    StreamNeed,
)

NAME = "digest_reverify"


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    return CheckResult.from_gate_mapping(routes_arm.digest_reverify_gate(ctx.state), reason_code=NAME)


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.EITHER,
    on_fail=OnFail.REFUSE_RUN,
    evaluate=_evaluate,
)
