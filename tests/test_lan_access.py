from __future__ import annotations

from pathlib import Path

from starlette.requests import Request

from eeg.routes_sandbox import resolve_wireless_launch_base_url


ROOT = Path(__file__).resolve().parents[1]


def test_launchers_default_to_lan_and_advertise_remote_operator_url():
    powershell = (ROOT / "start.ps1").read_text(encoding="utf-8")
    shell = (ROOT / "start.sh").read_text(encoding="utf-8")

    assert 'else { "0.0.0.0" }' in powershell
    assert 'EEG_HOST="${EEG_HOST:-0.0.0.0}"' in shell
    assert 'Write-Host "LAN access:   http://$($lanHost):$Port"' in powershell
    assert 'echo "LAN access:   http://${lan_host}:${EEG_PORT}"' in shell
    assert "Run, Diagnostic, and both Flightdecks use it" in powershell
    assert "Run, Diagnostic, and both Flightdecks use it" in shell


def test_launchers_do_not_cache_an_automatically_detected_vr_ip():
    powershell = (ROOT / "start.ps1").read_text(encoding="utf-8")
    shell = (ROOT / "start.sh").read_text(encoding="utf-8")

    assert '$env:VR_LAUNCH_BASE_URL = "http://' not in powershell
    assert 'export VR_LAUNCH_BASE_URL="http://' not in shell
    assert '[string]$VrLaunchBaseUrl = ""' in powershell
    assert "Remove-Item Env:VR_LAUNCH_BASE_URL" in powershell
    assert "follows the operator page origin dynamically" in powershell
    assert "follows the operator page origin dynamically" in shell


def _request_from_origin(origin: str) -> Request:
    scheme, authority = origin.split("://", maxsplit=1)
    host, port_text = authority.split(":", maxsplit=1)
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": scheme,
            "path": "/api/sandbox/headset_launch",
            "raw_path": b"/api/sandbox/headset_launch",
            "query_string": b"",
            "headers": [(b"host", authority.encode("ascii"))],
            "client": ("192.168.0.9", 43806),
            "server": (host, int(port_text)),
        }
    )


def test_wireless_vr_url_tracks_each_operator_request_origin(monkeypatch):
    monkeypatch.delenv("VR_LAUNCH_BASE_URL", raising=False)

    assert resolve_wireless_launch_base_url(_request_from_origin("http://192.168.0.10:8000")) == (
        "http://192.168.0.10:8000"
    )
    assert resolve_wireless_launch_base_url(_request_from_origin("http://192.168.0.25:8000")) == (
        "http://192.168.0.25:8000"
    )


def test_wireless_vr_url_allows_an_explicit_override(monkeypatch):
    monkeypatch.setenv("VR_LAUNCH_BASE_URL", "https://eeg-console.test:8443/")

    assert resolve_wireless_launch_base_url(_request_from_origin("http://192.168.0.10:8000")) == (
        "https://eeg-console.test:8443"
    )


def test_windows_firewall_opening_is_explicit_and_private_profile_only():
    powershell = (ROOT / "start.ps1").read_text(encoding="utf-8")

    assert "[switch]$OpenFirewall" in powershell
    assert "if ($OpenFirewall)" in powershell
    assert "-Direction Inbound" in powershell
    assert "-Protocol TCP" in powershell
    assert "-Profile Private" in powershell
    assert "cannot be combined with a loopback-only HostAddress" in powershell


def test_remote_pages_keep_api_and_websocket_traffic_on_page_origin():
    stream = (ROOT / "static/modules/features/eeg_stream.js").read_text(encoding="utf-8")
    vr_page = (ROOT / "static/vr.html").read_text(encoding="utf-8")

    same_origin_socket = "${location.host}/ws/eeg"
    assert same_origin_socket in stream
    assert same_origin_socket in vr_page
    assert "ws://localhost" not in stream
    assert "ws://localhost" not in vr_page
