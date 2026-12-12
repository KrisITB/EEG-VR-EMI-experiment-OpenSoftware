"""Cross-process serialization for mutable discovery-registry updates."""

from __future__ import annotations

import errno
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from eeg.contracts.canonical_json import full_rehash_scope


_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}


def _thread_lock(path: Path) -> threading.RLock:
    key = os.path.normcase(str(path.resolve(strict=False)))
    with _LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.RLock())


def _acquire_process_lock(handle) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EDEADLK}:
                    raise
                time.sleep(0.01)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def _release_process_lock(handle) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def registry_write_lock(registry_path: str | Path) -> Iterator[None]:
    """Hold the per-registry thread and process lock for one mutation.

    D-19: every writer validates inside this lock, so the display read context is forced off for the whole
    lock (restored on exit): a mutation never trusts a cached digest. Locking itself is unchanged."""

    registry = Path(registry_path).resolve(strict=False)
    lock_path = registry.with_name(f".{registry.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with full_rehash_scope(), _thread_lock(lock_path):
        with lock_path.open("a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
                os.fsync(handle.fileno())
            _acquire_process_lock(handle)
            try:
                yield
            finally:
                _release_process_lock(handle)


def atomic_json_replace(path: str | Path, value: object) -> None:
    """Write compact JSON and atomically replace the registry path."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".lock-{uuid.uuid4().hex[:12]}.tmp")
    try:
        temporary.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
