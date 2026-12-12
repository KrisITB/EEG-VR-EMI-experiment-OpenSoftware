"""Run-check redesign B, phase 7 step (b): the remaining server texts that named
Arm / Armed / Re-arm / Un-arm (PM ruling 2026-11-18: "make nothing
operator-visible say Arm"; code identifiers stay).

Step (a)'s pin (``tests/test_b_phase7a_operator_texts.py``) covered the first
batch. This file pins the second batch the same way:

1. every reworded text classifies exactly as the old one under the D-90
   automatic-retry rules (``_verdicts`` from the step (a) pin, every reason code
   there, inside a retryable abort text too);
2. the new text is in the file and the old one is gone;
3. a sweep: no string constant in ``eeg/`` (docstrings and logger calls aside)
   says Arm, except the few listed below on purpose (a legacy text kept so an
   older body or a saved pause is still recognised, a log step name).
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

import pytest

from tests.test_b_phase7a_operator_texts import REASON_CODES, _verdicts

pytestmark = pytest.mark.tier1

ROOT = Path(__file__).resolve().parents[1]

REWORDED_7B = (
    ('eeg/acquisition/main_collection.py',
     'An ended collection cannot be resumed, re-armed, continued or started again.',
     'An ended collection cannot be resumed, continued or started again.'),
    ('eeg/arm_sequence.py',
     'required before Arm may be pressed again. Press Restart on the Run page to reset Arm.',
     'required before they may run again. A campaign Start or a Resume resets the count.'),
    ('eeg/arm_sequence.py',
     'Start is not available -- Arm has not completed successfully yet (no frozen session manifest).',
     'Start is not available -- the pre-run checks have not passed yet (no frozen pre-run checks session).'),
    ('eeg/arm_sequence.py',
     'section 10); Restart is required before a fresh Arm can freeze a new one',
     'section 10); Restart is required before the pre-run checks can freeze a new one'),
    ('eeg/campaign.py',
     '); there is nothing to re-arm.',
     '); there is nothing to resume.'),
    ('eeg/campaign.py',
     ' Re-arm and resume works once the pair has been set to repeat.',
     ' Resume works once the pair has been set to repeat.'),
    ('eeg/routes_campaign.py',
     ' Re-arm and resume works once the pair has been set to repeat.',
     ' Resume works once the pair has been set to repeat.'),
    ('eeg/routes_campaign.py',
     'Restart is refused: a campaign is running. Un-arm and reset would discard the pre-run checks session',
     'Restart is refused: a campaign is running. Restarting would discard the pre-run checks session'),
    ('eeg/routes_campaign.py',
     'Restart is refused: the Main collection is running. Un-arm and reset would discard the pre-run checks session',
     'Restart is refused: the Main collection is running. Restarting would discard the pre-run checks session'),
    ('eeg/eeg_preflight.py',
     'Stream-loss monitor is armed.',
     'Stream-loss monitor is on.'),
    ('eeg/eeg_preflight.py',
     'Stream-loss monitor is not armed: ',
     'A loss of the EEG stream was already detected on this connection'),
    ('eeg/eeg_preflight.py',
     'EEG preflight passed: board streaming, stream-loss monitor armed; marker ',
     'EEG preflight passed: board streaming, stream-loss monitor on; marker '),
    ('eeg/eeg_preflight.py',
     'EEG preflight: board streaming, stream-loss monitor armed; electrode ',
     'EEG preflight: board streaming, stream-loss monitor on; electrode '),
    ('eeg/eeg_preflight.py',
     'EEG preflight passed: board streaming, stream-loss monitor armed, marker/AUX path live; ',
     'EEG preflight passed: board streaming, stream-loss monitor on, marker/AUX path live; '),
    ('eeg/protocol_start_service.py',
     'This session was armed for a rehearsal. A rehearsal Run is started with the ',
     "This session's pre-run checks were made for a rehearsal. A rehearsal Run is started with the "),
    ('eeg/routes_arm.py',
     'A headset response check is running -- wait for it to finish, then press Arm again.',
     'A headset response check is running -- wait for it to finish, then press Resume again.'),
    ('eeg/routes_arm.py',
     'Arm is already Armed for this session -- Restart is required before pressing Arm again.',
     'The pre-run checks have already passed for this session -- there is nothing to run again.'),
    ('eeg/routes_arm.py',
     ' attempts. A reset is required before Arm may be pressed again.',
     ' attempts. A reset is required before they may run again; a campaign Start or a Resume resets the count.'),
    ('eeg/routes_arm.py',
     'Resume is not available -- no session is currently Armed (no frozen session manifest).',
     'Resume is not available -- no pre-run checks session is frozen.'),
    ('eeg/routes_arm.py',
     'Restart discards the frozen session manifest and requires a fresh Arm.',
     'Restart discards the frozen session manifest and requires a fresh run of the pre-run checks.'),
    ('eeg/run_start_purpose.py',
     'Nothing was changed. Press Restart on the Run page, then run the pre-run checks for a matching purpose.',
     'Nothing was changed. A campaign Start for the matching purpose replaces the earlier pre-run checks session.'),
    ('eeg/run_start_purpose.py',
     'Nothing was changed. Press Restart on the Run page, then run the pre-run checks again.',
     'Nothing was changed. A campaign Start replaces the earlier pre-run checks session.'),
    ('eeg/testing/arm_gate.py',
     'Arm did not reach Armed for this rehearsal session.',
     'The pre-run checks did not pass for this rehearsal session.'),
    ('eeg/testing/arm_gate.py',
     'Arm reported Armed but no session manifest was frozen.',
     'The pre-run checks reported a pass but no session was frozen.'),
    ('eeg/testing/reporting.py',
     'Admitted Arm session purpose',
     'Admitted pre-run checks session purpose'),
    ('eeg/testing/reporting.py',
     'Admitted Arm session fingerprint',
     'Admitted pre-run checks session fingerprint'),
    ('eeg/testing/reporting.py',
     'No Arm session is recorded for this saved result',
     'No pre-run checks session is recorded for this saved result'),
    ('eeg/testing/service.py',
     'Unexpected Arm session purpose ',
     'Unexpected pre-run checks session purpose '),
)

ARM_WORDS = re.compile(r"\bArm\b|\bArmed\b|\bArms\b|Re-arm|re-arm|Un-arm|un-arm|\barmed\b|re-Arm")

#: Kept on purpose (file, exact constant): each is matched or shown only for an
#: older body, a saved pause, a log line, or is stripped before it is shown.
ALLOWED = {
    # A pause saved before step (a) still carries this; it is recognised, not shown afresh.
    ("eeg/campaign_auto_retry.py",
     "The board needs a power cycle before anything else: switch EEG Off, switch the board "
     "off and on, set EEG back to Real, then press Re-arm and resume. The app does not retry "
     "this by itself."),
    # The lock-busy text of an older server (no reason code) is still recognised.
    ("eeg/campaign_auto_recovery.py", "Arm is"),
    # The headset response check's text (vr/, [VR]) starts with this prefix; it is
    # stripped before the advisory is shown (``_headset_response_advisory``).
    ("eeg/routes_arm.py", "Arm is refused: "),
}


def _string_constants(path: str) -> list[str]:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8-sig"))
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


@pytest.mark.parametrize(("path", "old", "new"), REWORDED_7B, ids=[f"{i}:{r[0]}" for i, r in enumerate(REWORDED_7B)])
def test_the_new_text_is_in_the_file_and_the_old_one_is_gone(path, old, new):
    constants = _string_constants(path)
    assert any(new in c for c in constants), new
    assert not any(old in c for c in constants), old


@pytest.mark.parametrize(("path", "old", "new"), REWORDED_7B, ids=[f"{i}:{r[0]}" for i, r in enumerate(REWORDED_7B)])
@pytest.mark.parametrize("code", REASON_CODES)
def test_a_reworded_text_classifies_exactly_as_the_old_one(path, old, new, code):
    assert _verdicts(code, new) == _verdicts(code, old)
    for lead in ("EEG stream lost. ", "Cyton SD filename acknowledgement was missing. ",
                 "Board configuration not yet confirmed. "):
        assert _verdicts(code, lead + new) == _verdicts(code, lead + old)


def _is_logger_call(node: ast.AST) -> bool:
    """``logger.x(...)``, ``self._log.x(...)`` or a ``log_...(...)`` helper: a
    server log line (or a log step name), never shown on a page."""
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Name):
        return node.func.id.lower().startswith("log")
    if not isinstance(node.func, ast.Attribute):
        return False
    owner = node.func.value
    name = owner.id if isinstance(owner, ast.Name) else (owner.attr if isinstance(owner, ast.Attribute) else "")
    return "log" in name.lower()


def _operator_constants(path: str) -> list[tuple[int, str]]:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8-sig"))
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                skip.add(id(body[0].value))
        if _is_logger_call(node):
            for sub in ast.walk(node):
                skip.add(id(sub))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            value = node.value
            if re.fullmatch(r"[a-z0-9_.:/-]*", value):
                continue  # a code, a key or a route, never shown as text
            out.append((node.lineno, value))
    return out


def test_no_operator_text_in_eeg_says_arm():
    files = subprocess.run(
        ["git", "ls-files", "eeg/*.py", "eeg/**/*.py"], cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.split()
    assert files
    offending = []
    for path in files:
        for line, value in _operator_constants(path):
            if ARM_WORDS.search(value) and (path, value) not in ALLOWED:
                offending.append(f"{path}:{line}: {value[:120]!r}")
    assert offending == []
