"""T-352 (follow-up of PR #664): the display-only drift advisory is removed.

Since PR #664 ``signature_readiness`` judges signature currency live (non-mutating), so a setup change since
signing already arrives as ``pre_run_signature_not_current``. The separate advisory (``_drift_advisory`` and
the ``drift_detected`` field of ``GET /api/pre-run/readiness-signature``) and its two static readers are gone.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.tier1

ROOT = Path(__file__).resolve().parents[1]


def test_the_drift_advisory_helper_is_gone():
    from eeg import routes_run_page

    assert not hasattr(routes_run_page, "_drift_advisory")
    assert "drift_detected" not in (ROOT / "eeg" / "routes_run_page.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("rel", [
    "static/modules/features/pre_run_checklist.js",
    "static/modules/features/pre_run_shared_state.js",
    "static/index.html",
])
def test_no_static_reader_of_the_drift_advisory_remains(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert "drift_detected" not in text
    assert "runPageGateDrift" not in text


@pytest.mark.real_prerun_signature_gate
def test_readiness_signature_answer_has_no_drift_field(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import main

    st = main.state
    monkeypatch.setattr(st.attempt_registry, "data_root", tmp_path / "attempts")
    monkeypatch.setattr(st.protocols, "base_dir", tmp_path / "protocols")
    monkeypatch.setattr(st.investigator_validation, "latest_protocol_signature", lambda: None)
    with TestClient(main.app) as client:
        body = client.get("/api/pre-run/readiness-signature").json()
    assert "drift_detected" not in body
