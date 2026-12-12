"""Static files revalidate, and the VR page's scripts carry content versions.

Real-Quest evidence (7 Nov 2026, attempts 12-14) is consistent with the Quest
browser running a cached older ``static/vr_refresh.js``. Static files are now
served with ``Cache-Control: no-cache`` and ``vr.html`` references its own
scripts as ``name.js?v=<content hash>``, so a changed script is refetched.
The page reports its refresh-evidence client version on register; the backend
logs a missing or stale version as a plain warning (never a refusal).
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from eeg.static_files import (
    NoCacheStaticFiles,
    expected_refresh_evidence_client_version,
    refresh_evidence_client_version_status,
)

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"
VR_SCRIPTS = ("vr_sequence.js", "vr_refresh.js", "vr_runner.js", "vr_aframe.js")


def _client() -> TestClient:
    app = FastAPI()
    app.mount("/", NoCacheStaticFiles(directory=str(STATIC), html=True), name="static")
    return TestClient(app)


def test_static_files_are_served_no_cache():
    client = _client()
    for path in ("/vr_refresh.js", "/vr.html", "/index.html"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.headers["cache-control"] == "no-cache", path


def test_vr_page_script_urls_carry_the_current_content_hash():
    html = _client().get("/vr.html").text
    for name in VR_SCRIPTS:
        digest = hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:12]
        assert f'src="{name}?v={digest}"' in html, name
    # Unversioned references to the page's own scripts are gone.
    for name in VR_SCRIPTS:
        assert f'src="{name}"' not in html


def test_vr_page_rewrite_leaves_other_content_untouched():
    html = _client().get("/vr.html").text
    original = (STATIC / "vr.html").read_text(encoding="utf-8")
    assert re.sub(r'\?v=[0-9a-f]{12}"', '"', html) == original


def test_main_app_mounts_the_no_cache_static_files():
    import main

    mounts = [route for route in main.app.routes if getattr(route, "name", None) == "static"]
    assert mounts and isinstance(mounts[-1].app, NoCacheStaticFiles)


def test_page_reports_the_client_version_the_backend_expects():
    script = (STATIC / "vr_refresh.js").read_text(encoding="utf-8")
    expected = expected_refresh_evidence_client_version()
    assert expected and f"CLIENT_VERSION = '{expected}'" in script
    html = (STATIC / "vr.html").read_text(encoding="utf-8")
    assert "refresh_evidence_client_version: window.QuestRefreshEvidence.CLIENT_VERSION" in html


def test_missing_or_stale_client_version_is_a_plain_warning(caplog):
    expected = expected_refresh_evidence_client_version()
    with caplog.at_level(logging.INFO, logger="eeg-vr-emi"):
        assert refresh_evidence_client_version_status({"role": "vr"}) == "missing"
        assert refresh_evidence_client_version_status(
            {"role": "vr", "refresh_evidence_client_version": "old"}
        ) == "stale"
        assert refresh_evidence_client_version_status(
            {"role": "vr", "refresh_evidence_client_version": expected}
        ) == "current"
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert all("cached" in record.getMessage() for record in warnings)
