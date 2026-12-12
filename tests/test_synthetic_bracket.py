"""Round-29 item 3(d): SYNTHETIC REHEARSAL ONLY bracketing and rehearsal status."""

from __future__ import annotations

from eeg.reports.synthetic_bracket import (
    SYNTHETIC_REHEARSAL_END,
    SYNTHETIC_REHEARSAL_START,
    bracket_synthetic_paragraphs,
    bracket_synthetic_table_note,
    rehearsal_status_block,
)


def test_bracket_synthetic_paragraphs_wraps_when_synthetic():
    result = bracket_synthetic_paragraphs(["a", "b"], is_synthetic=True)
    assert result[0] == SYNTHETIC_REHEARSAL_START
    assert result[-1] == SYNTHETIC_REHEARSAL_END
    assert result[1:-1] == ["a", "b"]


def test_bracket_synthetic_paragraphs_untouched_when_not_synthetic():
    result = bracket_synthetic_paragraphs(["a", "b"], is_synthetic=False)
    assert result == ["a", "b"]


def test_bracket_synthetic_paragraphs_empty_input_never_bracketed():
    assert bracket_synthetic_paragraphs([], is_synthetic=True) == []


def test_markers_are_bold_capitals_start_end():
    assert SYNTHETIC_REHEARSAL_START.startswith("**")
    assert "START" in SYNTHETIC_REHEARSAL_START
    assert SYNTHETIC_REHEARSAL_END.startswith("**")
    assert "END" in SYNTHETIC_REHEARSAL_END


def test_bracket_synthetic_table_note_empty_when_not_synthetic():
    assert bracket_synthetic_table_note(is_synthetic=False) == []


def test_bracket_synthetic_table_note_present_when_synthetic():
    notes = bracket_synthetic_table_note(is_synthetic=True)
    assert len(notes) == 1
    assert "SYNTHETIC REHEARSAL ONLY" in notes[0]


def test_rehearsal_status_block_none_when_not_synthetic():
    assert rehearsal_status_block(
        is_synthetic=False, fixture_profile=None, recovered_from_prior_run=None
    ) is None


def test_rehearsal_status_block_covers_generated_recovered_unverified_no_physical_measurement():
    block = rehearsal_status_block(
        is_synthetic=True,
        fixture_profile="mixed",
        recovered_from_prior_run=False,
        unverified_items=["example caveat"],
    )
    assert block is not None
    text = " ".join(block["paragraphs"])
    assert "Generated" in text
    assert "mixed" in text
    assert "Recovered from a prior run" in text
    assert "no" in text.split("Recovered from a prior run:")[1][:10]
    assert "Unverified" in text
    assert "example caveat" in text
    assert "No physical electromagnetic interference was actually measured" in text


def test_rehearsal_status_block_recovered_none_is_reported_as_not_evaluated_not_guessed():
    block = rehearsal_status_block(
        is_synthetic=True, fixture_profile=None, recovered_from_prior_run=None
    )
    text = " ".join(block["paragraphs"])
    assert "Recovered from a prior run: not evaluated" in text


def test_rehearsal_status_block_recovered_true():
    block = rehearsal_status_block(
        is_synthetic=True, fixture_profile=None, recovered_from_prior_run=True
    )
    text = " ".join(block["paragraphs"])
    assert "Recovered from a prior run: yes" in text


def test_rehearsal_status_block_no_unverified_items_still_states_something():
    block = rehearsal_status_block(
        is_synthetic=True, fixture_profile=None, recovered_from_prior_run=False, unverified_items=[]
    )
    text = " ".join(block["paragraphs"])
    assert "Unverified:" in text
