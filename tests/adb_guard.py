"""No-real-ADB guard for tests that walk the app (operator walk).

The real Quest 2 may be plugged into the host.  A test that walks the app with a
real ``QuestService`` would run real ``adb``.  ``install_adb_guard`` makes that
impossible: any ADB command is refused with an ``AssertionError`` naming argv
BEFORE any process is spawned.

Rule: a command is "ADB" when any argv element (or, for a shell string, any
whitespace token) has basename ``adb`` / ``adb.exe``, or when the runner is
``vr.quest_control.SubprocessCommandRunner`` (every command it runs is ADB by
construction).  Non-ADB subprocesses (``git``, ...) are passed through untouched.

Covered entry points: ``SubprocessCommandRunner.run``, ``subprocess.Popen`` (and so
``run``/``call``/``check_call``/``check_output``), ``asyncio.create_subprocess_exec``
and ``create_subprocess_shell``, ``os.system``, ``os.popen``, ``os.posix_spawn[p]``,
``os.execv*`` and ``os.spawn*``.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
from pathlib import PurePath
from typing import Any, Iterable


def _tokens(command: Any) -> list[str]:
    if isinstance(command, (str, bytes, os.PathLike)):
        text = os.fsdecode(command)
        try:
            return shlex.split(text)
        except ValueError:
            return text.split()
    try:
        return [os.fsdecode(part) for part in command]
    except TypeError:
        return [str(command)]


def is_adb_command(command: Any) -> bool:
    for token in _tokens(command):
        if PurePath(token).name.lower() in ("adb", "adb.exe"):
            return True
    return False


class RealAdbBlocked(BaseException):
    """Raised instead of spawning ``adb``.  Deliberately a ``BaseException``: production
    code wraps device calls in ``except Exception`` (e.g. ``screenshot_png``) and would
    swallow an ``AssertionError`` -- the guard must fail the test immediately."""


ATTEMPTS: list[list[str]] = []  # every blocked attempt; a walk fixture asserts it stayed empty


def _refuse(entry: str, command: Any) -> None:
    ATTEMPTS.append(_tokens(command))
    raise RealAdbBlocked(
        f"REAL ADB BLOCKED by tests/adb_guard.py ({entry}): argv={_tokens(command)!r} -- "
        "a test must never send a command to the real headset; back the Quest with the emulator"
    )


def _check(entry: str, command: Any) -> None:
    if is_adb_command(command):
        _refuse(entry, command)


def install_adb_guard(monkeypatch) -> None:
    """Install the guard with ``monkeypatch`` (undone at teardown).  Returns the list
    of blocked attempts (empty unless something tried to run ``adb``)."""
    from vr import quest_control

    ATTEMPTS.clear()

    # --- the app's own runner: refuse every command, whatever its argv
    def guarded_run(self, args):
        _refuse("SubprocessCommandRunner.run", list(args))

    monkeypatch.setattr(quest_control.SubprocessCommandRunner, "run", guarded_run)

    # --- subprocess.Popen (run / call / check_* all pass through it)
    real_popen = subprocess.Popen
    if isinstance(real_popen, type):
        class GuardedPopen(real_popen):  # type: ignore[misc, valid-type]
            def __init__(self, args, *a, **kw):
                _check("subprocess.Popen", args)
                super().__init__(args, *a, **kw)
        monkeypatch.setattr(subprocess, "Popen", GuardedPopen)
    else:
        def guarded_popen(args, *a, **kw):
            _check("subprocess.Popen", args)
            return real_popen(args, *a, **kw)
        monkeypatch.setattr(subprocess, "Popen", guarded_popen)

    # --- asyncio
    real_exec = asyncio.create_subprocess_exec
    real_shell = asyncio.create_subprocess_shell

    async def guarded_exec(program, *args, **kw):
        _check("asyncio.create_subprocess_exec", [program, *args])
        return await real_exec(program, *args, **kw)

    async def guarded_shell(cmd, *a, **kw):
        _check("asyncio.create_subprocess_shell", cmd)
        return await real_shell(cmd, *a, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", guarded_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", guarded_shell)

    # --- os-level
    def wrap_command(name: str, extract) -> None:
        original = getattr(os, name, None)
        if original is None:
            return

        def guarded(*a, **kw):
            _check(f"os.{name}", extract(a))
            return original(*a, **kw)

        monkeypatch.setattr(os, name, guarded)

    wrap_command("system", lambda a: a[0])
    wrap_command("popen", lambda a: a[0])
    wrap_command("posix_spawn", lambda a: [a[0], *(a[1] if len(a) > 1 else [])])
    wrap_command("posix_spawnp", lambda a: [a[0], *(a[1] if len(a) > 1 else [])])
    for name in ("execv", "execve", "execvp", "execvpe"):
        wrap_command(name, lambda a: [a[0], *(a[1] if len(a) > 1 else [])])
    for name in ("spawnv", "spawnve", "spawnvp", "spawnvpe"):
        wrap_command(name, lambda a: [a[1], *(a[2] if len(a) > 2 else [])])
    for name in ("spawnl", "spawnle", "spawnlp", "spawnlpe"):
        wrap_command(name, lambda a: list(a[1:]))
    return ATTEMPTS


__all__ = ["ATTEMPTS", "RealAdbBlocked", "install_adb_guard", "is_adb_command"]
