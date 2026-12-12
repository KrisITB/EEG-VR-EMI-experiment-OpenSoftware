"""Decision-ID fields hold decision IDs only (repairs the PM doc merge #495)."""

from __future__ import annotations

import re

import pytest

from eeg.reports.decision_index import load_decision_registry


@pytest.mark.tier1
def test_amended_by_and_superseded_by_hold_only_ids_that_exist_in_the_registry() -> None:
    registry = load_decision_registry()
    bad = []
    for decision_id, entry in registry.items():
        for field in ("amended_by", "superseded_by"):
            for value in entry.get(field) or []:
                if not (isinstance(value, str) and re.fullmatch(r"D-\d+", value) and value in registry):
                    bad.append((decision_id, field, value))
    assert bad == []
