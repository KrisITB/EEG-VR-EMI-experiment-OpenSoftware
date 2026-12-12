"""D-134 and D-135 at the Main QC evaluator (unit level; no files, no hardware).

D-134 (human researcher, 2026-11-12, "q02 - a"): a lost condition-onset marker
is fine for linking the SD file (D-103 (1)) but fails Main QC with its own plain
sentence and reason code, so the pair is re-recorded.

D-135 (human researcher, 2026-11-12, "q01 - a"): what the extraction would
refuse (D-98 / D-116 (1) placement) and the D-96 floor are hard checks of Main
QC, before acceptance, each with a reason code.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from eeg.acquisition.allocation_runtime import FrozenAllocationRuntime
from eeg.operational_qc.main_run import (
    EXTRACTION_FEASIBILITY_ABSENT_REASON_CODE,
    LOST_ONSET_NOT_ATTACHABLE_REASON_CODE,
    LOST_ONSET_REASON_CODE,
    SD_EPOCH_FLOOR_ABSENT_REASON_CODE,
    SD_EPOCH_FLOOR_REASON_CODE,
    without_decision_numbers,
)
from tests.test_main_run_operational_qc import complete_evidence, evaluate, feasible_block

GENERIC = "Run signature is incomplete or ambiguous"


def _slot() -> dict:
    return FrozenAllocationRuntime().slot(1)


def _same_condition_indices(slot: dict, count: int) -> frozenset[int]:
    first = slot["flat_sequence"][0]
    return frozenset([i for i, rate in enumerate(slot["flat_sequence"]) if rate == first][:count])


def test_clean_fixture_passes_both_new_checks():
    slot = _slot()
    result = evaluate(complete_evidence(slot), slot)
    assert result["blocking_failures"] == []
    assert result["hard_invariant_checks"]["run_signature"]["status"] == "passed"
    assert result["hard_invariant_checks"]["extraction_feasibility"] == {"status": "passed", "reason": None}
    assert result["hard_invariant_checks"]["sd_epoch_floor"] == {"status": "passed", "reason": None}


# ------------------------------------------------------------------- D-134


@pytest.mark.parametrize("lost", [1, 3])
def test_d134_lost_onset_fails_main_qc_with_its_own_sentence_and_reason_code(lost):
    slot = _slot()
    evidence = complete_evidence(slot)
    evidence.update(
        run_signature_complete=False, run_signature_unambiguous=False,
        run_signature_state="matched_incomplete", lost_condition_onset_count=lost,
        lost_onset_attachable=True,
    )
    result = evaluate(evidence, slot)
    check = result["hard_invariant_checks"]["run_signature"]
    assert result["overall_status"] == "failed"
    assert check["status"] == "failed"
    assert check["reason_code"] == LOST_ONSET_REASON_CODE == "lost_onset_attach_only"
    assert check["reason"].startswith(f"Lost onset: {lost} of the 96 condition-onset markers")
    assert "A lost onset is allowed for linking the SD file only, so this Run does not pass and its pair is re-recorded" in check["reason"]
    # Operator text carries no decision number (standing rule); the decision is its own field.
    assert check["decision"] == "D-134" and "D-1" not in check["reason"]
    # P20 / T-263: plain sentence first, reason code after.
    assert check["reason"].endswith(f"(reason code: {LOST_ONSET_REASON_CODE})")
    assert check["reason"] in result["blocking_failures"]
    # The old generic wording is replaced for this case.
    assert not any(GENERIC in item for item in result["blocking_failures"])


def test_d134_a_signature_that_fails_for_another_reason_keeps_the_generic_wording():
    slot = _slot()
    evidence = complete_evidence(slot)
    evidence.update(run_signature_unambiguous=False)
    result = evaluate(evidence, slot)
    check = result["hard_invariant_checks"]["run_signature"]
    assert check == {"status": "failed", "reason": GENERIC}


@pytest.mark.parametrize("lost", [4, 96])
def test_d134_a_loss_the_attach_refuses_does_not_say_it_is_allowed_for_linking(lost):
    """More than 3 lost onsets (or the first or last) is refused at attach (D-103 (1)), so the
    "allowed for linking the SD file" sentence would be false for it."""

    slot = _slot()
    evidence = complete_evidence(slot)
    evidence.update(
        run_signature_complete=False, run_signature_unambiguous=False,
        run_signature_state="matched_incomplete", lost_condition_onset_count=lost,
        lost_onset_attachable=False,
    )
    result = evaluate(evidence, slot)
    check = result["hard_invariant_checks"]["run_signature"]
    assert result["overall_status"] == "failed" and check["status"] == "failed"
    assert check["reason_code"] == LOST_ONSET_NOT_ATTACHABLE_REASON_CODE == "lost_onset_not_attachable"
    assert check["reason"].startswith(f"Lost onset: {lost} of the 96 condition-onset markers are missing")
    assert "allowed for linking" not in check["reason"]
    assert "is not accepted for linking either" in check["reason"]
    assert "its pair is re-recorded" in check["reason"]
    assert check["decision"] == "D-103" and "D-1" not in check["reason"]
    assert check["reason"].endswith(f"(reason code: {LOST_ONSET_NOT_ATTACHABLE_REASON_CODE})")


def test_d134_lost_onsets_without_the_attach_verdict_keep_the_generic_wording():
    """Evidence that does not say whether the attach allows the loss claims nothing about it."""

    slot = _slot()
    evidence = complete_evidence(slot)
    evidence.update(
        run_signature_complete=False, run_signature_unambiguous=False,
        run_signature_state="matched_incomplete", lost_condition_onset_count=1,
    )
    result = evaluate(evidence, slot)
    assert result["overall_status"] == "failed"
    assert result["hard_invariant_checks"]["run_signature"] == {"status": "failed", "reason": GENERIC}


def test_d134_lost_onset_wording_never_passes_a_run():
    """The sentence is chosen by the state; the verdict still comes from the signature flags."""

    slot = _slot()
    evidence = complete_evidence(slot)
    evidence.update(run_signature_state="matched_incomplete", lost_condition_onset_count=1, lost_onset_attachable=True)
    evidence.update(run_signature_complete=False)
    assert evaluate(evidence, slot)["overall_status"] == "failed"


# ------------------------------------------------------------------- D-135


def _refused(slot: dict, code: str, message: str) -> dict:
    evidence = complete_evidence(slot)
    block = feasible_block(slot)
    block.update(extractable=False, feasible=False, sd_epoch_floor=None,
                 refusal={"reason_code": code, "message": message, "details": {}})
    evidence["extraction_feasibility"] = block
    return evidence


@pytest.mark.parametrize(
    "code",
    ["d98_slice_placement_unplaceable", "host_send_times_missing", "host_send_times_unmatched",
     "sd_slice_outside_fit_stretch"],
)
def test_d135_a_run_the_extraction_would_refuse_fails_main_qc_with_the_extraction_reason_code(code):
    slot = _slot()
    result = evaluate(_refused(slot, code, "1 epoch(s) cannot be placed (D-98)"), slot)
    check = result["hard_invariant_checks"]["extraction_feasibility"]
    assert result["overall_status"] == "failed"
    assert check["status"] == "failed" and check["reason_code"] == code
    assert check["reason"].startswith("The Run cannot be extracted for analysis")
    assert "its pair is re-recorded: 1 epoch(s) cannot be placed (reason code" in check["reason"]
    assert check["decision"] == "D-135" and "D-" not in check["reason"]
    assert check["reason"].endswith(f"(reason code: {code})")
    assert check["reason"] in result["blocking_failures"]
    # No slices were placed, so the floor is not counted (and adds no second reason).
    assert result["hard_invariant_checks"]["sd_epoch_floor"]["status"] == "not_evaluable"


def test_d135_two_sd_windows_lost_in_one_condition_fail_the_d96_floor_at_main_qc():
    slot = _slot()
    evidence = complete_evidence(slot)
    evidence["extraction_feasibility"] = feasible_block(slot, lost=_same_condition_indices(slot, 2))
    result = evaluate(evidence, slot)
    check = result["hard_invariant_checks"]["sd_epoch_floor"]
    assert result["overall_status"] == "failed"
    assert result["hard_invariant_checks"]["extraction_feasibility"]["status"] == "passed"
    assert check["status"] == "failed" and check["reason_code"] == SD_EPOCH_FLOOR_REASON_CODE
    assert "more than 1 of its 24 SD windows" in check["reason"]
    assert f'{slot["flat_sequence"][0]} Hz: 2' in check["reason"]
    assert "so the Run does not count and its pair is re-recorded" in check["reason"]
    assert check["decision"] == "D-135" and "D-" not in check["reason"]


def test_d135_one_sd_window_lost_in_each_condition_is_within_the_d96_floor():
    slot = _slot()
    one_each = frozenset(slot["flat_sequence"].index(rate) for rate in (72, 80, 90, 120))
    evidence = complete_evidence(slot)
    evidence["extraction_feasibility"] = feasible_block(slot, lost=one_each)
    result = evaluate(evidence, slot)
    assert result["blocking_failures"] == []
    assert result["hard_invariant_checks"]["sd_epoch_floor"]["status"] == "passed"


def test_d135_evidence_without_the_feasibility_block_fails_closed():
    slot = _slot()
    evidence = complete_evidence(slot)
    del evidence["extraction_feasibility"]
    result = evaluate(evidence, slot)
    check = result["hard_invariant_checks"]["extraction_feasibility"]
    assert result["overall_status"] == "failed"
    assert check["reason_code"] == EXTRACTION_FEASIBILITY_ABSENT_REASON_CODE


def test_d135_an_extractable_block_without_the_floor_count_fails_closed():
    slot = _slot()
    evidence = complete_evidence(slot)
    evidence["extraction_feasibility"]["sd_epoch_floor"] = None
    result = evaluate(evidence, slot)
    assert result["overall_status"] == "failed"
    assert result["hard_invariant_checks"]["sd_epoch_floor"]["reason_code"] == SD_EPOCH_FLOOR_ABSENT_REASON_CODE


def test_d135_a_floor_verdict_cannot_be_overridden_by_the_feasible_flag():
    slot = _slot()
    evidence = complete_evidence(slot)
    block = feasible_block(slot, lost=_same_condition_indices(slot, 2))
    block["feasible"] = True
    evidence["extraction_feasibility"] = block
    assert evaluate(evidence, slot)["overall_status"] == "failed"


# ------------------------------------------- D-135: operator text of every refusal in the block

_ROOT = Path(__file__).resolve().parents[1]
#: Every module whose refusal can reach Main QC through ``assess_run_feasibility``.
_REFUSAL_SOURCES = (
    "eeg/extraction/feasibility.py",
    "eeg/extraction/slice_policy.py",
    "eeg/extraction/host_placement.py",
    "eeg/extraction/sd_selection.py",
    "eeg/extraction/live_selection.py",
    "eeg/acquisition/openbci_sd.py",
)
_DECISION_NUMBER = re.compile(r"D-\d")


def _literal(node) -> str | None:
    """A string literal as written, with every f-string placeholder replaced by ``0``."""

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value if isinstance(part, ast.Constant) else "0" for part in node.values
        )
    return None


def _tagged_message_literals() -> list[tuple[str, str]]:
    """Every non-docstring string literal in the refusal sources that names a decision number."""

    found = []
    for relative in _REFUSAL_SOURCES:
        tree = ast.parse((_ROOT / relative).read_text(encoding="utf-8"))
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef))
            and node.body and isinstance(node.body[0], ast.Expr)
        }
        inside_fstring = {
            id(part) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for part in node.values
        }
        for node in ast.walk(tree):
            if id(node) in docstrings or id(node) in inside_fstring:
                continue
            text = _literal(node)
            if text and _DECISION_NUMBER.search(text):
                found.append((relative, text))
    return found


def test_d135_every_refusal_message_in_the_block_loses_its_decision_number():
    """Operator text carries no decision number, whatever form the extraction wrote it in:
    "(D-98)", "(D-76 b)", "(D-76 b; change time from ...)"."""

    literals = _tagged_message_literals()
    # The scan is not empty: the placement, stretch and both same-rate-guard messages are in it.
    assert len(literals) >= 8
    assert sum("(D-76 b" in text for _source, text in literals) == 2
    for source, text in literals:
        plain = without_decision_numbers(text)
        assert not _DECISION_NUMBER.search(plain), (source, text, plain)
        assert "()" not in plain and "( " not in plain and "  " not in plain, (source, text, plain)


def _guard_messages() -> list[str]:
    from eeg.extraction.contracts import ExtractionError
    from eeg.extraction.slice_policy import enforce_condition_guard

    selection = {"status": "selected", "last_sample_time": 100.0}
    messages = []
    for boundary in (
        {"sequence_index": 4},
        {"sequence_index": 4, "next_change_time": 101.0, "next_change_source": "the recorded guard end"},
    ):
        with pytest.raises(ExtractionError) as raised:
            enforce_condition_guard(boundary, selection, source="sd")
        messages.append(str(raised.value))
    return messages


def test_d135_both_same_rate_guard_refusals_reach_the_operator_without_a_decision_number():
    slot = _slot()
    missing, short = _guard_messages()
    assert "(D-76 b)" in missing and "(D-76 b; change time from" in short
    for message, code in ((missing, "slice_guard_evidence_missing"), (short, "slice_guard_shortfall")):
        result = evaluate(_refused(slot, code, message), slot)
        check = result["hard_invariant_checks"]["extraction_feasibility"]
        assert check["status"] == "failed" and check["decision"] == "D-135"
        assert not _DECISION_NUMBER.search(check["reason"]), check["reason"]
    assert without_decision_numbers(missing).endswith("slice cannot be proved")
    assert without_decision_numbers(short).endswith("short by 500.000 ms (change time from the recorded guard end)")


@pytest.mark.parametrize(
    "message, plain",
    [
        ("cannot be placed (D-98)", "cannot be placed"),
        ("leave the fitted unbroken stretch [0, 9) (D-76)", "leave the fitted unbroken stretch [0, 9)"),
        ("cannot be proved (D-76 b)", "cannot be proved"),
        ("short by 1.000 ms (D-76 b; change time from the guard)", "short by 1.000 ms (change time from the guard)"),
        ("kept as placed (D-116 (1))", "kept as placed"),
        ("refused under D-98 here", "refused under here"),
        ("no decision number at all (reason)", "no decision number at all (reason)"),
    ],
)
def test_without_decision_numbers(message, plain):
    assert without_decision_numbers(message) == plain
