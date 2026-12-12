"""Signed settling-window provenance text (PM 6904252283, ruling (b)).

The headset response check is run on the Preparation page, not on every
Pre-run, so the signed ``fixed_settling_rule.provenance`` sentence must say
so. The sentence is inside the digested protocol content, so this wording
change makes older signatures stale (accepted: the deploy needs a fresh Sign).
"""
from __future__ import annotations

import inspect

import eeg.protocol_signing as protocol_signing

NEW_PROVENANCE = (
    "Derived from the headset's own reported settle across the twelve "
    "refresh-rate changes in the headset response check: window = slowest "
    "measured settle x1.5, checked live over ADB/DevTools when the headset "
    "response check is run on the Preparation page -- "
    "not an EEG-measured calibration, and no longer the old fixed 1.5 s "
    "constant."
)
OLD_FRAGMENT = "checked live over ADB/DevTools every Pre-run"


def test_signed_content_carries_the_preparation_page_provenance_exactly():
    import main

    content = main.state.protocol_signing.content()
    provenance = content["fixed_settling_rule"]["provenance"]
    assert provenance == NEW_PROVENANCE
    assert OLD_FRAGMENT not in provenance
    assert "every Pre-run" not in provenance


def test_old_every_pre_run_wording_is_gone_from_the_signing_module():
    source = inspect.getsource(protocol_signing)
    assert OLD_FRAGMENT not in source
    assert "ADB/DevTools every Pre-run" not in source
