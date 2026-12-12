"""runtime fingerprint: what "the software is still the same" means.

Pre-run records keep ``commit_sha`` for provenance, but whether a record is
still *current* is judged by this fingerprint instead of by commit, so a
docs-only or test-only commit does not expire hours of setup work.

The fingerprint is a sha256 over the sorted ``(path, content-hash)`` pairs of
the **tracked** files (``git ls-files``) under ``eeg/``, ``vr/``, ``static/``,
``emulators/`` and ``experiment_manifests/`` (amendment), plus ``main.py``, ``requirements*.lock.txt`` and
``.python-version``. Content is the WORKING-TREE content, so an uncommitted
edit to a runtime file counts; ``runtime_dirty`` records whether any of those
files differs from ``HEAD``. Untracked files, ``config/``, ``docs/``,
``coordination/``, ``tests/`` and anything else outside those paths are not
part of it. A repository where git cannot answer yields ``not_recorded``,
which never matches anything (fail-closed, in every currency check).
"""

from __future__ import annotations

import hashlib
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

UNKNOWN_FINGERPRINT = "not_recorded"

RUNTIME_PATHSPECS = (
    "eeg",
    "vr",
    "static",
    "emulators",
    "main.py",
    "experiment_manifests",
    ":(glob)requirements*.lock.txt",
    ".python-version",
)


@dataclass(frozen=True)
class RuntimeFingerprint:
    fingerprint: str
    dirty: bool

    @property
    def known(self) -> bool:
        return is_known_fingerprint(self.fingerprint)


def is_known_fingerprint(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value != UNKNOWN_FINGERPRINT


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", *args], cwd=root, capture_output=True, check=False, shell=False
        )
    except OSError:
        return None


def read_runtime_fingerprint(repository: Path) -> RuntimeFingerprint:
    root = Path(repository).resolve()
    listing = _git(root, "ls-files", "-z", "--", *RUNTIME_PATHSPECS)
    if listing is None or listing.returncode != 0:
        return RuntimeFingerprint(UNKNOWN_FINGERPRINT, False)
    names = sorted(n for n in listing.stdout.decode("utf-8", "surrogateescape").split("\0") if n)
    if not names:
        return RuntimeFingerprint(UNKNOWN_FINGERPRINT, False)
    digest = hashlib.sha256()
    for name in names:
        try:
            content = hashlib.sha256((root / name).read_bytes()).hexdigest()
        except OSError:
            content = "missing"
        digest.update(f"{name}\0{content}\n".encode("utf-8", "surrogateescape"))
    status = _git(root, "status", "--porcelain", "--untracked-files=no", "--", *RUNTIME_PATHSPECS)
    dirty = bool(status is None or status.returncode != 0 or status.stdout.strip())
    return RuntimeFingerprint(digest.hexdigest(), dirty)


_CACHE: dict[str, RuntimeFingerprint] = {}
_LOCK = threading.Lock()


def cached_runtime_fingerprint(repository: Path) -> RuntimeFingerprint:
    """Computed once per process per repository root (server start), then reused."""

    key = str(Path(repository).resolve())
    with _LOCK:
        if key not in _CACHE:
            _CACHE[key] = read_runtime_fingerprint(Path(key))
        return _CACHE[key]


def normalize_runtime_fingerprint(value: RuntimeFingerprint | Mapping) -> RuntimeFingerprint:
    if isinstance(value, RuntimeFingerprint):
        return value
    return RuntimeFingerprint(
        str(value.get("fingerprint") or value.get("runtime_fingerprint") or UNKNOWN_FINGERPRINT),
        bool(value.get("dirty", value.get("runtime_dirty", False))),
    )


def runtime_currency_matches(stored: Any, live: Any) -> bool:
    """currency rule, fail-closed. Both fingerprints must be known and
    equal. An unknown live fingerprint (git could not answer at boot) never
    matches anything, and a legacy record without one never matches either, so
    a stale or record can never read as current."""

    if not is_known_fingerprint(live) or not is_known_fingerprint(stored):
        return False
    return stored == live


__all__ = [
    "RUNTIME_PATHSPECS",
    "RuntimeFingerprint",
    "UNKNOWN_FINGERPRINT",
    "cached_runtime_fingerprint",
    "is_known_fingerprint",
    "normalize_runtime_fingerprint",
    "read_runtime_fingerprint",
    "runtime_currency_matches",
]
