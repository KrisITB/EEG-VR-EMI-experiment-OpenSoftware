"""P19 (D-132, ledger T-292): QC row 5 is the live-stream loss rate, not a clock drift.

Wording only. The internal key ``absolute_drift_max_ppm`` and the unit ppm stay.
"""
from eeg.investigator_validation import THRESHOLD_MEANINGS
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def test_row5_meaning_names_live_stream_loss_not_clock_drift():
    text = THRESHOLD_MEANINGS["absolute_drift_max_ppm"]
    assert "live-stream" in text.lower()
    assert "loss" in text.lower()
    assert "clock drift" not in text.lower()


def test_pipeline_test_mode_visible_fields_do_not_call_row5_clock_drift():
    source = (_ROOT / "eeg" / "routes_testing.py").read_text(encoding="utf-8")
    assert '"clock drift"' not in source
    assert '"live-stream loss rate"' in source
