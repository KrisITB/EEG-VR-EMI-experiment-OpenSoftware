"""F5 fix-forward (`eeg-review` on PR #194): eeg/operational_qc/thresholds.py's
own module docstring cited ``tests/test_operational_qc_thresholds.py``, a
file that does not exist. ``tests/test_study_config.py`` already pins the
THRESHOLD_TABLE key SET (``REQUIRED_THRESHOLD_KEYS == frozenset(REQUIRED_THRESHOLDS)``),
but nothing previously pinned the table's DIRECTION assignment itself (which
key is ``ge`` vs ``le``) -- a wrong direction for one key would pass that
key-set-only check silently. This file is the module docstring's corrected
citation, and pins THRESHOLD_TABLE's actual content: unit and comparison per
key, checked against the fixed vocabulary the module's own docstring
describes (a ``_min_`` name is ``ge``, a ``_max_`` name is ``le``).
"""

from __future__ import annotations

from eeg.operational_qc.thresholds import REQUIRED_THRESHOLDS, THRESHOLD_TABLE

import pytest

pytestmark = pytest.mark.tier1

# The exact key -> {unit, comparison} pairing THRESHOLD_TABLE is required to
# hold. Written out explicitly (not derived from a naming heuristic at test
# time) so a change to THRESHOLD_TABLE's content -- not just its key set --
# is caught, including the direction of each individual key.
EXPECTED_TABLE = {
    "sync_anchors_min_count": {"unit": "count", "comparison": "ge"},
    "anchor_temporal_span_min_s": {"unit": "seconds", "comparison": "ge"},
    "effective_sd_rate_min_hz": {"unit": "hertz", "comparison": "ge"},
    "effective_sd_rate_max_hz": {"unit": "hertz", "comparison": "le"},
    "absolute_drift_max_ppm": {"unit": "ppm", "comparison": "le"},
    "residual_rms_max_s": {"unit": "seconds", "comparison": "le"},
    "median_absolute_residual_max_s": {"unit": "seconds", "comparison": "le"},
    "p95_absolute_residual_max_s": {"unit": "seconds", "comparison": "le"},
    "absolute_residual_max_s": {"unit": "seconds", "comparison": "le"},
    "changed_rate_boundary_timeout_max_s": {"unit": "seconds", "comparison": "le"},
    "same_rate_boundary_timeout_max_s": {"unit": "seconds", "comparison": "le"},
    "adb_verification_timeout_max_s": {"unit": "seconds", "comparison": "le"},
    "screenshot_timeout_max_s": {"unit": "seconds", "comparison": "le"},
    "marker_timestamp_readiness_timeout_max_s": {"unit": "seconds", "comparison": "le"},
    "post_restoration_settling_interval_min_s": {"unit": "seconds", "comparison": "ge"},
}


def test_threshold_table_key_set_matches_expected():
    assert set(THRESHOLD_TABLE) == set(EXPECTED_TABLE)


def test_threshold_table_content_pinned_per_key():
    """Direction/unit content, not just the key set -- a `ge`/`le` swap on
    any single key must fail this test even though the key set is
    unaffected."""
    for key, expected in EXPECTED_TABLE.items():
        assert THRESHOLD_TABLE[key] == expected, key


def test_threshold_table_direction_matches_its_own_key_naming_convention():
    """The module docstring's own stated convention: a `_min_` name is
    `ge`, a `_max_` name is `le`. Every key in THRESHOLD_TABLE names its own
    direction this way (`<measure>_min_<unit>` / `<measure>_max_<unit>`),
    so this is checked directly against the table, not just against the
    hand-written EXPECTED_TABLE above."""
    for key, entry in THRESHOLD_TABLE.items():
        if "_min_" in key:
            assert entry["comparison"] == "ge", key
        elif "_max_" in key:
            assert entry["comparison"] == "le", key
        else:
            pytest.fail(f"threshold key {key!r} names neither _min_ nor _max_")


def test_required_thresholds_unit_map_matches_threshold_table():
    assert REQUIRED_THRESHOLDS == {name: entry["unit"] for name, entry in THRESHOLD_TABLE.items()}
