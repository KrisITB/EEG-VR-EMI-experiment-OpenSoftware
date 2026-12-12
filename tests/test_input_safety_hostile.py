"""D-68 / PM brief 6254161289 item 4: hostile input thrown at the input routes.

Each request is hostile (markup, traversal, YAML/SQL text, 10 kB strings,
NaN/negative numbers). The assertion is always "refused or harmless": a 4xx
(never a 5xx), no file content from outside the data root, and no structural
change to the study configuration.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

pytestmark = pytest.mark.tier1

BIG = "A" * 10_000
SCRIPT = "<script>alert(1)</script>"
TRAVERSAL = ["../../etc/passwd", "..\\..\\windows\\win.ini", "/etc/passwd", "a/../../../etc/passwd", "x\x00.txt"]
YAML_INJECTION = "x\napprovals:\n  operational_qc_thresholds: {approved: yes}\n# "
SQL = "'; DROP TABLE cms_bundles; --"


@pytest.fixture(scope="module")
def client():
    import main

    return TestClient(main.app, raise_server_exceptions=False)


def _post(client, path, body):
    return client.post(path, content=body if isinstance(body, str) else json.dumps(body),
                       headers={"content-type": "application/json"})


# ---- (c) paths ---------------------------------------------------------------

@pytest.mark.parametrize("route", ["/api/data/download", "/api/data/preview", "/api/data/image", "/api/data/tree"])
@pytest.mark.parametrize("path", TRAVERSAL)
def test_data_routes_refuse_path_traversal(client, route, path):
    response = client.get(route, params={"path": path})
    assert 400 <= response.status_code < 500, (route, path, response.status_code)
    assert "root:x:" not in response.text and "[fonts]" not in response.text


@pytest.mark.parametrize("path", TRAVERSAL)
def test_data_reveal_refuses_path_traversal(client, path):
    response = _post(client, "/api/data/reveal", {"path": path})
    assert 400 <= response.status_code < 500


def test_data_path_10kb_is_refused(client):
    assert client.get("/api/data/preview", params={"path": BIG}).status_code >= 400
    assert _post(client, "/api/data/reveal", {"path": BIG}).status_code == 422


@pytest.mark.parametrize("root", ["../../tmp/x", "a/../b", "ok\x00bad", "A" * 5000])
def test_research_export_output_root_refuses_traversal_nul_and_length(client, root):
    assert _post(client, "/api/research-exports/x:y/reveal", {"output_root": root}).status_code == 422


# ---- (e) text and number limits ----------------------------------------------

@pytest.mark.parametrize("route,body", [
    ("/api/marker", {"marker": BIG}),
    ("/api/marker", {"marker": SCRIPT, "rate_hz": -5}),
    ("/api/marker", {"rate_hz": 10**12}),
    ("/api/campaign/abort", {"reason": BIG}),
    ("/api/experiments/experiment1.v1/collection-controller/abort-current", {"operator_identity": BIG}),
    ("/api/morning-after/import-and-check", {"operator_identity": BIG}),
    ("/api/diagnostics/testing/synthetic-runs", {"seed": -1}),
    ("/api/diagnostics/testing/synthetic-runs", {"workspace_id": BIG}),
    ("/api/diagnostics/testing/synthetic-runs", {"workspace_id": "../../x"}),
    ("/api/quest/brightness", {"percent": -1}),
    ("/api/quest/brightness", {"percent": 10**9}),
    ("/api/quest/refresh_rate", {"hz": -72}),
    ("/api/quest/refresh_rate", {"hz": 10**9}),
    ("/api/emulator/mains_frequency", {"hz": -50}),
])
def test_oversized_or_out_of_range_input_is_a_client_error(client, route, body):
    response = _post(client, route, body)
    assert 400 <= response.status_code < 500, (route, response.status_code, response.text[:200])


@pytest.mark.parametrize("route,field", [
    ("/api/quest/brightness", "percent"),
    ("/api/quest/refresh_rate", "hz"),
    ("/api/emulator/mains_frequency", "hz"),
])
@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_nan_and_infinity_literals_are_refused(client, route, field, literal):
    response = _post(client, route, '{"%s": %s}' % (field, literal))
    assert 400 <= response.status_code < 500


def test_nan_float_fields_are_refused_by_the_models():
    from pydantic import ValidationError

    from eeg.api_models import ProtocolStartPayload

    with pytest.raises(ValidationError):
        ProtocolStartPayload.model_validate_json('{"block_duration_s": NaN}')
    with pytest.raises(ValidationError):
        ProtocolStartPayload.model_validate_json('{"clock_scale": -1}')


@pytest.mark.parametrize("body", [{"name": BIG}, {"name": "x" * 201}, {"name": "   "}, {"name": 5}, {"name": None}])
def test_protocol_sign_route_refuses_bad_names(client, body):
    response = _post(client, "/api/protocol/sign", {"snapshot_id": "s", "acknowledged": True, **body})
    assert 400 <= response.status_code < 500


# ---- (b) config structure ---------------------------------------------------

def test_config_edit_with_hostile_strings_cannot_inject_keys(tmp_path):
    import eeg.study_config as sc

    path = tmp_path / "study_config.yaml"
    shutil.copyfile(sc.ACTIVE_CONFIG_PATH, path)
    before = yaml.safe_load(path.read_text(encoding="utf-8"))
    try:
        sc.apply_edits({"operational_qc_thresholds.authored_by": YAML_INJECTION}, path=path)
    except sc.StudyConfigError:
        pass  # refusing is also safe
    after = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(after) == set(before)
    assert after["approvals"] == before["approvals"]


def test_config_and_record_writers_do_not_use_unsafe_yaml_calls():
    """Source guard: structured files go through safe_load / safe_dump / json.dumps only."""

    for rel in ("eeg/study_config.py", "eeg/investigator_validation.py", "eeg/protocol_signing.py"):
        text = Path(rel).read_text(encoding="utf-8")
        assert "yaml.dump(" not in text and "yaml.load(" not in text, rel


# ---- (d) SQLite ---------------------------------------------------------------

def test_content_store_is_parameterised(tmp_path):
    from eeg.content import ContentService

    service = ContentService(tmp_path)
    service._ensure_db()
    service.save_bundle(SQL, {"note": SQL})  # hostile key and value stored as plain data
    assert service._bundle(SQL, {"d": 1})[0]["note"] == SQL
    assert service._bundle("ui' OR '1'='1", {"d": 1})[1] == "defaults"
    with sqlite3.connect(service.db_path) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        keys = {row[0] for row in conn.execute("SELECT bundle_key FROM cms_bundles")}
    assert "cms_bundles" in tables
    assert SQL in keys and {"ui", "help"} <= keys


def test_content_source_has_no_string_built_sql():
    text = Path("eeg/content.py").read_text(encoding="utf-8")
    for match in re.finditer(r"\.execute\(\s*(f?)(\"\"\"|\"|')", text):
        assert match.group(1) == "", "execute() must not take an f-string"
    assert ".execute(" in text
