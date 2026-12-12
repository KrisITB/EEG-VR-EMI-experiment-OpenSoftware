"""Repository test timing controls used by the documented test tiers."""

from __future__ import annotations

import itertools
import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path

import pytest

# pm224: the test-wide default is BOTH start options ON (``--tv-mode``,
# ``--allow-freeze``), so existing tests keep testing what they test. Set here, at
# import, before any test imports ``main`` (which reads them once). A test of the
# shipped default switches one OFF explicitly with ``eeg.tv_mode.override_for_tests``
# / ``eeg.allow_freeze.override_for_tests``.
os.environ["EEG_TV_MODE"] = "1"
os.environ["EEG_ALLOW_FREEZE"] = "1"

# Set by ``pytest_configure`` and re-asserted before every single test.
LOG_ARCHIVE_DIR_ENV = "EEGVR_LOG_ARCHIVE_DIR"
_TEST_LOG_ARCHIVE_ROOT: Path | None = None

# tests/knowledge_graph/** needs SQLite >= 3.38 (JSON/FTS5 behaviour the
# knowledge-graph index relies on). This host's uv-provisioned CPython 3.13.7
# links the *system* SQLite, not a bundled newer one -- a confirmed
# host-environment limitation, not a code defect (round-18 PM brief,
# 2026-09-14; see docs/UV_PYTHON_SQLITE_MIGRATION_RUNBOOK.md S0). The
# knowledge-graph SQLite index and its Obsidian projection are derived and
# rebuildable (CLAUDE.md S6), so this directory is skipped rather than
# failed on an old-SQLite host, keeping Tier 1/2 honestly green.
#
# This gate lives here, in the root conftest.py, rather than as a second
# tests/knowledge_graph/conftest.py: a plain ``import conftest`` elsewhere in
# the suite (see tests/test_log_archive_not_delete.py) resolves against
# whichever module named "conftest" pytest's legacy (no-__init__.py) import
# mode happened to load first, and a second same-named conftest.py collides
# with it -- verified by reproducing that collision locally before choosing
# this approach instead.
_KG_MIN_SQLITE_VERSION = (3, 38, 0)
_KG_TEST_DIR = str(Path(__file__).parent / "tests" / "knowledge_graph")


def shard_of(nodeid: str, total: int) -> int:
    """1-based shard of a test id: a stable hash of its FILE path (never of the test), so a file
    is never split across shards and the assignment does not change when tests are added."""
    import zlib

    return zlib.crc32(nodeid.split("::", 1)[0].encode("utf-8")) % total + 1


def _parse_shard(value: str) -> tuple[int, int]:
    try:
        index_text, total_text = value.split("/")
        index, total = int(index_text), int(total_text)
    except ValueError:
        raise pytest.UsageError(f"--shard must look like K/N (for example 1/2), got {value!r}")
    if total < 1 or not 1 <= index <= total:
        raise pytest.UsageError(f"--shard K/N needs 1 <= K <= N, got {value!r}")
    return index, total


def pytest_collection_modifyitems(config, items):
    # Optional file-level shard (Tier 2 parts; docs/TEST_TIERS.md).  Applied after the marker
    # selection, so ``-m <expr> --shard 1/2`` and ``-m <expr> --shard 2/2`` partition exactly the
    # ``-m <expr>`` set.  Without --shard nothing changes.
    shard = config.getoption("shard", default=None)
    if shard:
        index, total = _parse_shard(shard)
        other = [item for item in items if shard_of(item.nodeid, total) != index]
        if other:
            config.hook.pytest_deselected(items=other)
            items[:] = [item for item in items if shard_of(item.nodeid, total) == index]
    # The operator-walk release gate runs ONLY when asked for by name (``-m operator_walk``):
    # no other marker expression -- Tier 2, either half of Tier 3, a bare ``pytest`` -- may
    # select it.  docs/TEST_TIERS.md, "Pre-session operator-walk gate".
    if "operator_walk" not in (config.getoption("markexpr", default="") or ""):
        walk = [item for item in items if item.get_closest_marker("operator_walk") is not None]
        if walk:
            config.hook.pytest_deselected(items=walk)
            items[:] = [item for item in items if item not in walk]
    # Optional-tool checks (BIDS export): run only when asked for by name, like the walk gate.
    for opt_marker in ("bids_validator", "real_records"):
        if opt_marker not in (config.getoption("markexpr", default="") or ""):
            opt = [item for item in items if item.get_closest_marker(opt_marker) is not None]
            if opt:
                config.hook.pytest_deselected(items=opt)
                items[:] = [item for item in items if item not in opt]
    if sqlite3.sqlite_version_info >= _KG_MIN_SQLITE_VERSION:
        return
    skip_marker = pytest.mark.skip(
        reason=(
            f"requires SQLite >= 3.38 (host: {sqlite3.sqlite_version}); "
            "knowledge-graph index is derived and rebuildable"
        )
    )
    for item in items:
        if str(item.fspath).startswith(_KG_TEST_DIR + os.sep):
            item.add_marker(skip_marker)


# --- Live-state guard (item 5, 2026-10-13) ---------------------------------
# A test run must never create, modify or delete anything under the
# repository's live ``data/`` or ``.w/``.  Runtime paths are cwd-relative
# (``Path(".w")`` in eeg/app_runtime/state.py), so there is no single env var
# that redirects them for in-process tests; the guarantee is therefore
# *detection*: snapshot (path, size, mtime_ns) at session start and fail the
# session at teardown if anything differs.  Browser tests get a real temporary
# workspace instead (tests/e2e/webserver_isolated.py).
_REPO_ROOT = Path(__file__).resolve().parent


def live_state_roots() -> list[Path]:
    # ``data/vr_diagnostics`` is already inside ``data`` but is named
    # explicitly: the Quest control layer appends every ADB command to
    # ``adb_command_log.txt`` there, and a test must never write it (item 4(c)).
    return [_REPO_ROOT / "data", _REPO_ROOT / ".w", _REPO_ROOT / "data" / "vr_diagnostics"]


def snapshot_live_state(roots) -> dict[str, tuple]:
    """Map every file/dir under ``roots`` to ``(size, mtime_ns)`` (dirs: ``("dir",)``)."""

    snap: dict[str, tuple] = {}
    for root in roots:
        root = Path(root)
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            for name in dirnames:
                snap[str(Path(dirpath) / name)] = ("dir",)
            for name in filenames:
                full = Path(dirpath) / name
                try:
                    st = full.lstat()
                except OSError:
                    continue
                snap[str(full)] = (st.st_size, st.st_mtime_ns)
    return snap


def diff_live_state(before: dict, after: dict) -> list[str]:
    changes = []
    for path in sorted(after.keys() - before.keys()):
        changes.append(f"created: {path}")
    for path in sorted(before.keys() - after.keys()):
        changes.append(f"deleted: {path}")
    for path in sorted(before.keys() & after.keys()):
        if before[path] != after[path]:
            changes.append(f"modified: {path}")
    return changes


_LIVE_STATE_BEFORE: dict[str, tuple] | None = None
_TRACKED_BEFORE: dict[str, str] | None = None
# Source trees are NOT protected by the workspace redirect: the top-level
# entries in the throwaway cwd are symlinks to the real repository, so a test
# writing "config/x" through a relative path still writes the real tree.  This
# fingerprint is detection only, for tracked-file edits and the QC records dir.
_WATCHED_FILES = ("config/study_config.yaml",)
_WATCHED_DIRS = ("eeg/operational_qc/records",)


def tracked_tree_fingerprint(repo_root: Path) -> dict[str, str]:
    import hashlib
    import subprocess

    out: dict[str, str] = {}
    status = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=no"],
        cwd=repo_root, capture_output=True, text=True,
    )
    out["git-status"] = status.stdout
    for rel in _WATCHED_FILES:
        f = repo_root / rel
        out[rel] = hashlib.sha256(f.read_bytes()).hexdigest() if f.is_file() else "absent"
    for rel in _WATCHED_DIRS:
        out[rel] = repr(sorted(snapshot_live_state([repo_root / rel]).items()))
    # Content of every tracked-modified file, so re-editing an already-dirty file is seen.
    for line in status.stdout.splitlines():
        rel = line[3:].strip()
        f = repo_root / rel
        if f.is_file():
            out["content:" + rel] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


def diff_tracked_fingerprint(before: dict, after: dict) -> list[str]:
    return [
        f"changed: {key}" for key in sorted(before.keys() | after.keys())
        if before.get(key) != after.get(key)
    ]


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sweep_dead_pytest_workspaces(parent: Path) -> list[str]:
    """Remove ``pytest-<pid>-*`` workspaces whose pytest process is gone."""

    import re
    import shutil

    removed = []
    if not parent.is_dir():
        return removed
    for entry in parent.iterdir():
        m = re.fullmatch(r"pytest-(\d+)-.*", entry.name)
        if m and not _pid_alive(int(m.group(1))) and entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry.name)
    return removed
_RUNTIME_STATE_DIRS = ("data", ".w", "logs", ".artifacts")
_PYTEST_WORKSPACE: Path | None = None


def create_pytest_workspace(repo_root: Path, parent: Path) -> Path:
    """Build a throwaway cwd for the test run.

    ``data/``, ``.w/``, ``logs/`` and ``.artifacts/`` are fresh, real, empty
    directories (children of the repo's tracked ``data/`` are linked in
    read-only-by-convention so fixtures stay readable); every other top-level
    repository entry is symlinked so cwd-relative reads of source files keep
    working.  Runtime state written through cwd-relative paths lands here, not
    in the live directories.
    """

    workspace = Path(tempfile.mkdtemp(prefix=f"pytest-{os.getpid()}-", dir=parent))
    skip = set(_RUNTIME_STATE_DIRS) | {".git", "local_review", ".t", ".pytest_cache"}
    for entry in repo_root.iterdir():
        if entry.name in skip:
            continue
        (workspace / entry.name).symlink_to(entry)
    for name in _RUNTIME_STATE_DIRS:
        (workspace / name).mkdir()
    live_data = repo_root / "data"
    if live_data.is_dir():
        for child in live_data.iterdir():
            tracked = child.name == "reports"
            if tracked:
                (workspace / "data" / child.name).symlink_to(child)
    return workspace


def pytest_unconfigure(config) -> None:
    global _PYTEST_WORKSPACE
    workspace, _PYTEST_WORKSPACE = _PYTEST_WORKSPACE, None
    if workspace is None:
        return
    os.chdir(_REPO_ROOT)
    parent = (_REPO_ROOT / "local_review" / "pytest-workspaces").resolve()
    if workspace.resolve().parent == parent:
        # Symlinks are unlinked, never followed; runtime dirs are throwaway.
        for entry in workspace.iterdir():
            if entry.is_symlink():
                entry.unlink()
        import shutil

        shutil.rmtree(workspace, ignore_errors=True)


def pytest_sessionstart(session) -> None:
    global _LIVE_STATE_BEFORE, _TRACKED_BEFORE
    _STAGE_TIMINGS.clear()
    _TRACKED_BEFORE = tracked_tree_fingerprint(_REPO_ROOT)
    _LIVE_STATE_BEFORE = snapshot_live_state(live_state_roots())


@pytest.fixture(scope="session", autouse=True)
def _live_data_and_w_untouched_by_the_test_run():
    yield
    if _LIVE_STATE_BEFORE is None:
        return
    changes = diff_live_state(_LIVE_STATE_BEFORE, snapshot_live_state(live_state_roots()))
    if _TRACKED_BEFORE is not None:
        changes += diff_tracked_fingerprint(_TRACKED_BEFORE, tracked_tree_fingerprint(_REPO_ROOT))
    assert not changes, (
        "the test run changed the live data/ or .w/ workspace "
        f"({len(changes)} change(s)); first 20:\n" + "\n".join(changes[:20])
    )


def _real_archive_root() -> Path:
    """The researcher's real archive area, which tests must never write to."""

    return Path.home() / "archive"


def enforce_test_log_archive_dir() -> Path:
    """Point log archiving at this test run's scratch area, and prove it.

    Log rotation archives a file instead of deleting it (CLAUDE.md section 2
    rule 6 — logs are archived, never deleted).  The archive location defaults
    to the researcher's real ``~/archive/logs`` directory, so a test that
    rotated a log far enough would otherwise deposit test rubbish there.

    This is called once at startup and again before every test, so a test that
    clears or rewrites the environment variable cannot leave a later test
    pointing at a real archive path.  The assertion is the actual guarantee:
    setting the variable is not proof, resolving it and checking is.
    """

    global _TEST_LOG_ARCHIVE_ROOT
    if _TEST_LOG_ARCHIVE_ROOT is None:
        _TEST_LOG_ARCHIVE_ROOT = Path(
            tempfile.mkdtemp(prefix="eegvr-test-log-archive-")
        )
    _TEST_LOG_ARCHIVE_ROOT.mkdir(parents=True, exist_ok=True)
    os.environ[LOG_ARCHIVE_DIR_ENV] = str(_TEST_LOG_ARCHIVE_ROOT)

    from eeg.custom_logging import default_log_archive_dir

    resolved = default_log_archive_dir().resolve()
    real_archive = _real_archive_root().resolve()
    assert resolved != real_archive and real_archive not in resolved.parents, (
        f"test log archiving resolved to {resolved}, which is inside the "
        f"researcher's real archive at {real_archive}"
    )
    return resolved


def pytest_configure(config) -> None:
    global _TEST_LOG_ARCHIVE_ROOT
    config.addinivalue_line(
        "markers",
        "real_immersive_requirement: exercise Arm's real Headset-immersive-check requirement "
        "(opts out of the conftest stand-in)",
    )
    basetemp = getattr(config.option, "basetemp", None)
    if basetemp:
        # Resolve against the invocation directory *before* the chdir below.
        config.option.basetemp = str(Path(basetemp).resolve())
        _TEST_LOG_ARCHIVE_ROOT = Path(basetemp).resolve() / "log-archive"
    global _PYTEST_WORKSPACE
    if os.environ.get("EEGVR_PYTEST_NO_WORKSPACE") != "1":
        parent = _REPO_ROOT / "local_review" / "pytest-workspaces"
        parent.mkdir(parents=True, exist_ok=True)
        sweep_dead_pytest_workspaces(parent)
        _PYTEST_WORKSPACE = create_pytest_workspace(_REPO_ROOT, parent)
        os.chdir(_PYTEST_WORKSPACE)
    enforce_test_log_archive_dir()


@pytest.fixture(autouse=True)
def _boundary_schedule_cache_cleared():
    """T-245: ``boundary_contact`` keeps a module-global parsed-schedule cache.
    It is keyed on the real path and re-checked against the file's stat identity,
    so a stale entry can only cost a re-parse; but the pytest workspace (and so a
    cwd-relative ``data/``) is shared by the whole session, so clear it before and
    after every test to keep one test's cache out of the next one's counts."""

    try:
        from eeg.protocol_execution import boundary_contact as bc
    except Exception:  # pragma: no cover - import problems surface in their own tests
        yield
        return
    with bc._CACHE_LOCK:
        bc._CACHE.clear()
    yield
    with bc._CACHE_LOCK:
        bc._CACHE.clear()


@pytest.fixture(autouse=True)
def _log_archive_stays_out_of_the_real_archive():
    """Re-assert the archive redirection before every test."""

    enforce_test_log_archive_dir()
    yield


# 2026-11-20 (PM ruling): no test may open a real serial port through BrainFlow. A prepare on a real serial
# target (``/dev/tty*`` or ``COMn``) is refused and recorded, and the test FAILS at teardown even when the code
# under test swallowed the refusal. ``@pytest.mark.hardware`` tests (never in Tiers 1-3) are exempt.
_REAL_SERIAL_TARGET = re.compile(r"^(?:/dev/tty\S+|COM\d+)$", re.IGNORECASE)


def is_real_serial_target(input_json) -> bool:
    """True when a BoardShim ``input_json`` names a real serial device (``/dev/tty*`` or ``COMn``)."""

    if isinstance(input_json, (bytes, bytearray)):
        input_json = input_json.decode("utf-8", "replace")
    try:
        port = str((json.loads(input_json) or {}).get("serial_port") or "").strip()
    except (TypeError, ValueError):
        return False
    return bool(_REAL_SERIAL_TARGET.match(port))


class RealPortGuard:
    def __init__(self) -> None:
        self.violations: list[str] = []

    def record(self, port: str) -> None:
        self.violations.append(str(port))

    def assert_clean(self) -> None:
        if self.violations:
            ports = ", ".join(self.violations)
            self.violations = list(self.violations)
            pytest.fail(
                f"a test tried BoardShim.prepare_session on a real serial port ({ports}); "
                "tests must use fakes (the live server may hold the dongle)",
                pytrace=False,
            )


@pytest.fixture(autouse=True)
def _real_port_guard(request, monkeypatch):
    guard = RealPortGuard()
    if request.node.get_closest_marker("hardware") is not None:
        yield guard
        return
    try:
        from brainflow.board_shim import BoardShim
    except Exception:  # pragma: no cover - no BrainFlow installed: nothing to guard
        yield guard
        return
    original = BoardShim.prepare_session

    def guarded_prepare_session(self, *args, **kwargs):
        if is_real_serial_target(getattr(self, "input_json", "")):
            try:
                port = json.loads(getattr(self, "input_json", "") or "{}").get("serial_port", "")
            except (TypeError, ValueError):
                port = "?"
            guard.record(port)
            raise RuntimeError(
                f"pytest guard: BoardShim.prepare_session on a real serial port ({port}) is not allowed in tests"
            )
        return original(self, *args, **kwargs)

    monkeypatch.setattr(BoardShim, "prepare_session", guarded_prepare_session)
    yield guard
    guard.assert_clean()


_VR_DIAGNOSTICS_COUNTER = itertools.count()


@pytest.fixture(autouse=True)
def _vr_adb_command_log_redirected(monkeypatch, tmp_path_factory):
    """Polish item 4(c): ``vr.quest_control`` logs every ADB command to a
    cwd-relative ``data/vr_diagnostics/adb_command_log.txt``. Point both the
    diagnostics dir and the log at an absolute per-test temporary directory so
    no test can append to the live file."""

    try:
        import vr.quest_control as quest_control
    except Exception:  # pragma: no cover - import problems surface in their own tests
        yield
        return
    # numbered=False on purpose: a numbered mktemp makes pytest drop a
    # ``vr_diagnosticscurrent`` symlink in basetemp, which made a failure-scenario
    # child run's diagnostic workspace undeletable (cleanup refuses any link).
    diag = tmp_path_factory.mktemp(f"vr_diagnostics_{next(_VR_DIAGNOSTICS_COUNTER)}", numbered=False)
    monkeypatch.setattr(quest_control, "VR_DIAGNOSTICS_DIR", diag)
    monkeypatch.setattr(quest_control, "VR_ADB_COMMAND_LOG_PATH", diag / "adb_command_log.txt")
    yield


@pytest.fixture(autouse=True)
def _arm_headset_immersive_requirement_supplied(request, monkeypatch):
    """Arm now needs a passing Pre-run Headset immersive check record for the
    current headset and source (hardware_system_test / main). The many
    existing Arm tests drive bare state doubles with no headset serial and
    are about other gates, so by default this fixture supplies that
    requirement as satisfied (the record check is replaced by a stand-in
    that reports "a passing record exists"). A test that exercises the
    requirement itself opts out with
    ``@pytest.mark.real_immersive_requirement`` and writes real records."""

    if request.node.get_closest_marker("real_immersive_requirement") is not None:
        yield
        return
    try:
        import eeg.routes_arm as routes_arm
    except Exception:  # pragma: no cover - import problems surface in their own tests
        yield
        return
    monkeypatch.setattr(routes_arm, "immersive_arm_refusal_text", lambda *a, **k: None)
    yield


@pytest.fixture(autouse=True)
def _prerun_signature_gate_supplied(request, monkeypatch):
    """D-57: every Arm/Start door refuses unless Pre-run is complete (a
    current, valid protocol signature). The many existing door tests are
    about other gates and drive bare state doubles, so by default this
    fixture reports the signature as present (the readiness function is
    replaced by a stand-in returning ``complete``). A test that exercises the
    gate itself opts out with ``@pytest.mark.real_prerun_signature_gate`` and
    seeds a real or fake signature record."""

    if request.node.get_closest_marker("real_prerun_signature_gate") is not None:
        yield
        return
    import eeg.pre_run_readiness as pre_run_readiness

    monkeypatch.setattr(
        pre_run_readiness,
        "signature_readiness",
        lambda state, purpose: {
            "complete": True, "purpose": purpose, "digest": "testdigest00",
            "signature_id": "test", "signed_at": "2026-01-01T00:00:00+00:00",
            "signed_by": "test", "reason_code": None, "reason": None, "link_message": None,
        },
    )
    yield


@pytest.fixture(autouse=True)
def _arm_step6_signed_settling_stand_in(request, monkeypatch):
    """D-61: Arm step 6 (``refresh_settling``) reads the current signed D-50
    line for EVERY source, hardware and emulator alike. The many existing
    Arm / campaign / harness tests are about other gates and drive bare state
    doubles or the in-process synthetic harness (a private ``AppState`` with no
    Pre-run page and no human signature), so by default this fixture reports a
    signed line as present, exactly as ``_prerun_signature_stand_in`` above
    does for the D-57 signature gate. A test that exercises the signed-line
    reader or step 6 itself opts out with
    ``@pytest.mark.real_signed_settling_line``."""

    if request.node.get_closest_marker("real_signed_settling_line") is not None:
        yield
        return
    import eeg.routes_arm as routes_arm

    line = {
        "source": "headset_response_check", "decision": "D-50", "purpose": "main",
        "candidate_value_s": 2.3, "approved_value_s": 2.3,
        "record_id": "2026-10-10T01:00:00+00:00",
        "candidate_digest": "sha256:" + "2" * 64, "approval_id": "TEST-D50-LINE",
    }
    monkeypatch.setattr(routes_arm, "_signed_settling_approval", lambda state, purpose: dict(line))
    yield


@pytest.fixture(autouse=True)
def _run_start_pre_run_checks_stand_in(request, monkeypatch):
    """Run-check redesign B, phase 5: every technical-validation or Main Run
    start runs the pre-run checks (``eeg.run_start_checks.run_start_refusal``),
    and a campaign Start with no frozen session makes it itself
    (``ensure_pre_run_session``). The many existing Start / campaign / Main
    tests drive state doubles about other gates (they freeze or stand in a
    session, as Arm did before), so by default this fixture reports the
    per-Run checks as passed and no session to make, exactly as the D-57 and
    step-6 stand-ins above do. A test that exercises them opts out with
    ``@pytest.mark.real_pre_run_checks``."""

    if request.node.get_closest_marker("real_pre_run_checks") is not None:
        yield
        return
    import eeg.run_start_checks as run_start_checks

    monkeypatch.setattr(run_start_checks, "run_start_refusal", lambda *a, **k: None)
    monkeypatch.setattr(run_start_checks, "needs_pre_run_session", lambda *a, **k: False)
    yield


@pytest.fixture(autouse=True)
def _failure_scenarios_never_default_to_live_w_t(monkeypatch, tmp_path_factory):
    """``eeg.testing.failure_scenarios._execute_one`` defaults its pytest temp
    root to ``<repository>/.w/.t/<pid>`` (an absolute path, so the cwd
    redirection above cannot catch it).  Supply a per-session temp root so the
    live ``.w/`` is not written (found by the live-state guard, item 5)."""

    import eeg.testing.failure_scenarios as failure_scenarios

    original = failure_scenarios._execute_one
    root = tmp_path_factory.getbasetemp() / "failure-scenario-temp"

    def execute_one(spec, *, temp_root=None):
        return original(spec, temp_root=temp_root if temp_root is not None else root)

    monkeypatch.setattr(failure_scenarios, "_execute_one", execute_one)
    yield


@pytest.fixture(autouse=True)
def _shared_readiness_cache_starts_empty():
    """fix 3: the polled page reads share one display snapshot for a few seconds
    (``eeg.page_snapshot``). Each test starts with none held, so one test's stand-ins never
    answer for the next."""

    import sys

    # fix 3: the shared page snapshots (eeg.page_snapshot) live on the app for the whole
    # session (main.app); each test starts with none held.
    snapshots = sys.modules.get("eeg.page_snapshot")
    if snapshots is not None:
        snapshots.reset_all()
    yield


@pytest.fixture(autouse=True)
def _app_asyncio_locks_start_unbound():
    """Each ``TestClient(main.app)`` block serves the app on its own event loop, but
    ``main.bfm`` and ``main.state`` live for the whole session. An ``asyncio.Lock``
    binds to the first loop it is contended on and then refuses every other loop
    ("is bound to a different event loop"), so one test's contention broke a later
    test's board stop (realign gate, 4 Dec: the pm343 Q8 operator-Stop release made
    the contention reachable). The live server has one loop for its lifetime; each
    test starts with fresh, unbound locks, as that server does.

    The same holds for the headset refresh evidence queue on ``main.state``
    (pm352 gate, 4 Dec: an earlier walk that received evidence bound it to its loop,
    and a later walk's evidence worker died on it, raising at server shutdown)."""

    import asyncio
    import sys

    module = sys.modules.get("main")
    if module is not None:
        refresh = getattr(getattr(module, "state", None), "refresh_coordinator", None)
        store = getattr(refresh, "_store", None)
        if isinstance(getattr(store, "_queue", None), asyncio.Queue):
            # the worker and byte count belong to the queue being dropped
            store._queue = asyncio.Queue(maxsize=store._queue.maxsize)
            store._worker, store._pending_bytes = None, 0
        owners = (
            (getattr(module, "bfm", None), ("_lock", "_impedance_lock")),
            (getattr(getattr(module, "state", None), "eeg_device", None), ("_lock",)),
            (getattr(module, "state", None), ("_device_state_lock", "eeg_reconnect_lock")),
            (refresh, ("_lock",)),
            (store, ("_diagnostic_write_lock",)),
        )
        for owner, names in owners:
            for name in names:
                if isinstance(getattr(owner, name, None), asyncio.Lock):
                    setattr(owner, name, asyncio.Lock())
    yield


def pytest_addoption(parser) -> None:
    group = parser.getgroup("experiment1-timing")
    group.addoption(
        "--shard",
        action="store",
        default=None,
        help="Run only file-level shard K of N (K/N, e.g. 1/2); the shards of one selection partition it exactly.",
    )
    group.addoption(
        "--slow-report-count",
        action="store",
        type=int,
        default=0,
        help="Report the N slowest test call stages after the run.",
    )
    group.addoption(
        "--stage-timing-json",
        action="store",
        default=None,
        help="Optional explicit path for a machine-readable test-stage timing report.",
    )


def pytest_runtest_logreport(report) -> None:
    if report.when != "call":
        return
    _STAGE_TIMINGS.append(
        {
            "nodeid": report.nodeid,
            "stage": report.when,
            "duration_s": round(float(report.duration), 6),
            "outcome": report.outcome,
        }
    )


_STAGE_TIMINGS: list[dict] = []


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:
    ordered = sorted(
        _STAGE_TIMINGS,
        key=lambda item: (-item["duration_s"], item["nodeid"]),
    )
    count = max(0, int(config.getoption("--slow-report-count") or 0))
    if count:
        terminalreporter.section(f"slowest {min(count, len(ordered))} test call stages")
        for item in ordered[:count]:
            terminalreporter.write_line(
                f"{item['duration_s']:9.3f}s {item['outcome']:7s} {item['nodeid']}"
            )
    destination = config.getoption("--stage-timing-json")
    if destination:
        path = Path(destination).resolve(strict=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": "experiment1_test_stage_timings.v1",
            "exit_status": int(exitstatus),
            "record_count": len(ordered),
            "records": ordered,
        }
        path.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
