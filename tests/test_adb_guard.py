"""Unit test of the no-real-ADB guard (``tests/adb_guard.py``).  Fakes only:
the process-spawning layer is replaced by a recorder that raises ``SPAWNED`` -- no
real process, and never a real ``adb``, is started by any test here."""

from __future__ import annotations

import asyncio
import os
import subprocess

import pytest

from tests.adb_guard import ATTEMPTS, RealAdbBlocked, install_adb_guard


class SpawnAttempt(Exception):
    """The fake spawn layer was reached: a process WOULD have started."""


@pytest.fixture
def fake_spawn(monkeypatch):
    attempts: list = []

    class FakePopen:
        def __init__(self, args, *a, **kw):
            attempts.append(args)
            raise SpawnAttempt(f"SPAWNED {args!r}")

    monkeypatch.setattr(subprocess, "Popen", FakePopen)

    async def fake_exec(program, *args, **kw):
        attempts.append([program, *args])
        raise SpawnAttempt("SPAWNED")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    def fake_os(name):
        def _fake(*a, **kw):
            attempts.append([name, *a])
            raise SpawnAttempt(f"SPAWNED os.{name}")
        return _fake

    for name in ("system", "popen", "posix_spawn", "posix_spawnp"):
        monkeypatch.setattr(os, name, fake_os(name))
    return attempts


def _runner():
    from vr.quest_control import SubprocessCommandRunner

    return SubprocessCommandRunner(adb_executable="/usr/bin/adb")


def test_premise_without_guard_the_fake_spawn_is_reached(fake_spawn):
    """RED shape: with no guard installed the runner reaches the spawn layer."""
    with pytest.raises(SpawnAttempt):
        _runner().run(["adb", "shell", "input", "keyevent", "26"])
    with pytest.raises(SpawnAttempt):
        subprocess.run(["adb", "devices"])
    assert len(fake_spawn) == 2


def test_runner_command_blocked_naming_argv_without_spawning(monkeypatch, fake_spawn):
    install_adb_guard(monkeypatch)
    with pytest.raises(RealAdbBlocked) as exc:
        _runner().run(["adb", "shell", "input", "keyevent", "26"])
    assert "REAL ADB BLOCKED" in str(exc.value) and "keyevent" in str(exc.value)
    assert fake_spawn == []


def test_direct_subprocess_adb_blocked_without_spawning(monkeypatch, fake_spawn):
    install_adb_guard(monkeypatch)
    for call in (subprocess.run, subprocess.check_output, subprocess.call):
        with pytest.raises(RealAdbBlocked) as exc:
            call(["/usr/bin/adb", "devices", "-l"])
        assert "devices" in str(exc.value)
    with pytest.raises(RealAdbBlocked):
        subprocess.Popen(["adb", "get-state"])
    with pytest.raises(RealAdbBlocked):
        subprocess.run("adb shell dumpsys power", shell=True)
    assert fake_spawn == []


def test_asyncio_and_os_adb_blocked_without_spawning(monkeypatch, fake_spawn):
    install_adb_guard(monkeypatch)
    with pytest.raises(RealAdbBlocked):
        asyncio.run(asyncio.create_subprocess_exec("adb", "devices"))
    with pytest.raises(RealAdbBlocked):
        os.system("adb devices")
    with pytest.raises(RealAdbBlocked):
        os.posix_spawn("/usr/bin/adb", ["adb", "devices"], {})
    assert fake_spawn == []


def test_non_adb_subprocess_is_not_blocked(monkeypatch, fake_spawn):
    """Rule: only argv naming ``adb`` is refused; ``git`` etc. reach the spawn layer."""
    install_adb_guard(monkeypatch)
    with pytest.raises(SpawnAttempt):
        subprocess.run(["git", "status"])
    assert fake_spawn == [["git", "status"]]


def test_guard_cannot_be_swallowed_by_except_exception(monkeypatch, fake_spawn):
    """Production wraps device calls in ``except Exception``; the guard must get through
    that, and also leave a record so a fixture can assert on it."""
    install_adb_guard(monkeypatch)
    with pytest.raises(RealAdbBlocked):
        try:
            _runner().run(["adb", "devices"])
        except Exception:  # noqa: BLE001 -- what screenshot_png() does
            pytest.fail("guard exception was swallowed by `except Exception`")
    assert ATTEMPTS and ATTEMPTS[-1][0] == "adb"
