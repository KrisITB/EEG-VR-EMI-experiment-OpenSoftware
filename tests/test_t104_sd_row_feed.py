"""T-104: the operator panel's "SD Recording" row is fed the physical SD preset
and its real Cyton+Daisy capacity by ``GET /api/protocols``.

The numbers come from the one shared table (``eeg/protocols/sd_span.py``) and
the purpose profiles (``eeg/contracts/purpose.py``); this test pins that the
feed is derived from them, not a second copy. No hardware.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from eeg.contracts.purpose import PHYSICAL_START_PROFILES
from eeg.protocols import sd_span
from eeg.protocols.run_manager import ProtocolRunManager

pytestmark = pytest.mark.tier1


def _aliasing_payload() -> dict:
    manager = ProtocolRunManager(base_dir=Path("unused"))
    return next(
        item for item in manager.list_protocols()
        if item["hypothesis_name"] == "aliasing_nyquist_proof"
    )


def test_payload_carries_one_physical_sd_entry_per_physical_purpose():
    presets = _aliasing_payload()["physical_sd_presets"]
    assert set(presets) == {purpose.value for purpose in PHYSICAL_START_PROFILES}


def test_each_entry_is_the_profile_preset_with_capacity_from_the_shared_table():
    presets = _aliasing_payload()["physical_sd_presets"]
    for purpose, profile in PHYSICAL_START_PROFILES.items():
        entry = presets[purpose.value]
        assert entry["preset"] == profile.sd_duration
        assert entry["capacity_s"] == pytest.approx(sd_span.capacity_s(profile.sd_duration))
        assert entry["capacity_min"] == math.floor(sd_span.capacity_s(profile.sd_duration) / 60)
        assert entry["channels"] == sd_span.CYTON_DAISY_CHANNELS == 16


def test_main_physical_preset_is_two_hours_holding_about_68_minutes():
    entry = _aliasing_payload()["physical_sd_presets"]["MAIN_EXPERIMENT"]
    assert entry["preset"] == "2hr"
    assert entry["capacity_min"] == 68


def test_auto_recommendation_is_left_unchanged_for_non_physical_runs():
    assert _aliasing_payload()["recommended_sd_duration"] == "30min"
