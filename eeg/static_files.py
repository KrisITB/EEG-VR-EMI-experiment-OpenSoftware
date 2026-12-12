"""Static-file serving that never lets a browser run a stale cached script.

Every static response carries ``Cache-Control: no-cache`` (the browser keeps
its copy but revalidates it with the server before use). The VR protocol page,
``vr.html``, is served with each of its own local scripts referenced as
``name.js?v=<first 12 hex of the file's sha256>``, computed when the page is
served, so a changed script has a new URL and is always refetched.

The page also reports its refresh-evidence client version (``CLIENT_VERSION``
in ``static/vr_refresh.js``) when it registers; a missing or different version
is logged as a plain warning. It never refuses anything.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from pathlib import Path
from typing import Optional

from starlette.responses import Response
from starlette.staticfiles import StaticFiles

from eeg import main_test_mode

logger = logging.getLogger("eeg-vr-emi")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
VERSIONED_SCRIPT_PAGES = frozenset({"vr.html"})
_LOCAL_SCRIPT_SRC = re.compile(r'src="([A-Za-z0-9_.-]+\.js)"')
_CLIENT_VERSION = re.compile(r"CLIENT_VERSION = '([^']+)'")


def _content_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def versioned_page_html(page: Path) -> str:
    """Return the page text with its local script URLs carrying content hashes."""

    text = page.read_text(encoding="utf-8")
    directory = page.parent

    def replace(match: re.Match) -> str:
        name = match.group(1)
        script = directory / name
        if not script.is_file():
            return match.group(0)
        return f'src="{name}?v={_content_hash(script)}"'

    return _LOCAL_SCRIPT_SRC.sub(replace, text)


class NoCacheStaticFiles(StaticFiles):
    """``StaticFiles`` with ``no-cache`` on every response and versioned VR scripts."""

    def file_response(self, full_path, stat_result, scope, status_code: int = 200) -> Response:
        name = os.path.basename(str(full_path))
        if status_code == 200 and name in VERSIONED_SCRIPT_PAGES:
            response: Response = Response(
                versioned_page_html(Path(full_path)), media_type="text/html"
            )
        elif status_code == 200 and name.endswith(".html") and main_test_mode.current().enabled:
            # Main test mode: the fixed banner on every operator page (never vr.html, above).
            response = Response(
                main_test_mode.page_with_banner(name, Path(full_path).read_text(encoding="utf-8")),
                media_type="text/html",
            )
        else:
            response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = "no-cache"
        return response


def expected_refresh_evidence_client_version(static_dir: Path = STATIC_DIR) -> Optional[str]:
    """The ``CLIENT_VERSION`` the current ``vr_refresh.js`` declares."""

    try:
        match = _CLIENT_VERSION.search((static_dir / "vr_refresh.js").read_text(encoding="utf-8"))
    except OSError:
        return None
    return match.group(1) if match else None


def refresh_evidence_client_version_status(register: dict) -> str:
    """Log the VR page's reported client version; return current, stale or missing."""

    reported = register.get("refresh_evidence_client_version")
    expected = expected_refresh_evidence_client_version()
    if not reported:
        logger.warning(
            "VR page registered without a refresh-evidence client version: the headset "
            "browser is probably running an old cached vr_refresh.js. Reload the page "
            "(expected %s).", expected,
        )
        return "missing"
    if reported != expected:
        logger.warning(
            "VR page refresh-evidence client version %s is not the current %s: the headset "
            "browser is probably running an old cached vr_refresh.js. Reload the page.",
            reported, expected,
        )
        return "stale"
    logger.info("VR page refresh-evidence client version %s (current)", reported)
    return "current"
