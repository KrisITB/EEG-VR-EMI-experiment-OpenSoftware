"""A failure-scenario regression run must not leave links in its workspace.

``eeg.testing.failure_scenarios._execute_one`` runs a registered regression
test in a child ``pytest`` whose ``--basetemp`` lives inside the diagnostic
workspace.  Workspace clean-up (``TestingWorkspaceManager.inspect_cleanup_candidate``)
refuses any workspace containing a link or reparse point, deliberately and
for all links.  The root ``conftest.py`` autouse ``_vr_adb_command_log_redirected``
fixture used ``tmp_path_factory.mktemp("vr_diagnostics")`` per test, and pytest
answers a numbered ``mktemp`` with a ``vr_diagnosticscurrent`` symlink to the
latest numbered directory -- which made the E2E workspace undeletable after the
"runs one real fault-injection regression" dashboard test.  The application
never created that link; the test fixture did.  The fix removes the cause (no
numbered ``mktemp`` in the autouse fixture); the clean-up guard stays strict.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
CHEAP_SELECTOR = "tests/test_semantic_marker_codec.py::test_invalid_checksum_is_reported"


def test_child_pytest_basetemp_contains_no_links(tmp_path: Path) -> None:
    temp_root = tmp_path / "t"
    temp_root.mkdir()
    basetemp = temp_root / "child"
    environment = dict(os.environ)
    environment.pop("PYTEST_ADDOPTS", None)
    for key in ("TMP", "TEMP", "TMPDIR"):
        environment[key] = str(temp_root)
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", CHEAP_SELECTOR, "--tb=short",
         "--disable-warnings", "-p", "no:cacheprovider", "--basetemp", str(basetemp)],
        cwd=ROOT, capture_output=True, text=True, timeout=180, env=environment,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    links = sorted(
        os.path.relpath(os.path.join(directory, name), temp_root)
        for directory, names, files in os.walk(temp_root)
        for name in (*names, *files)
        if os.path.islink(os.path.join(directory, name))
    )
    assert links == [], f"child pytest left links in the workspace: {links}"
