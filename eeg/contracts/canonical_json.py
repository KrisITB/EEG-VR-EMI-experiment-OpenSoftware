"""RFC 8785-style canonical JSON and SHA-256 helpers.

Inputs are restricted to interoperable JSON values. Integers outside the exact
IEEE-754 range and non-finite floats are rejected instead of being silently
rounded. Object member names are ordered by UTF-16 code units as required by
the JSON Canonicalization Scheme (JCS).
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import json
import math
import re
import threading
from collections import OrderedDict
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any, Iterable


MAX_SAFE_INTEGER = 9_007_199_254_740_991


class CanonicalJSONError(ValueError):
    pass


def normalize_relative_path(value: str | Path) -> str:
    text = str(value).replace("\\", "/")
    path = PurePosixPath(text)
    if path.is_absolute() or re.match(r"^[A-Za-z]:/", text) or ".." in path.parts:
        raise CanonicalJSONError("artifact paths must be normalized relative paths")
    normalized = path.as_posix()
    if normalized in {"", "."} or normalized.startswith("./"):
        raise CanonicalJSONError("artifact path must identify a relative file")
    return normalized


def ordered_collection(values: Iterable[Any]) -> list[Any]:
    """Sort a schema-declared unordered collection by canonical representation."""
    return sorted(values, key=canonical_json_bytes)


def _quote(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise CanonicalJSONError("JSON strings must contain valid Unicode") from exc
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _utf16_key(value: str) -> bytes:
    try:
        return value.encode("utf-16-be")
    except UnicodeEncodeError as exc:
        raise CanonicalJSONError("JSON member names must contain valid Unicode") from exc


def _number(value: int | float) -> str:
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise CanonicalJSONError("integer is outside the exact IEEE-754 range")
        return str(value)
    if not math.isfinite(value):
        raise CanonicalJSONError("NaN and infinity are not canonical JSON values")
    if value == 0.0:
        return "0"
    negative = value < 0
    magnitude = -value if negative else value
    shortest = repr(magnitude).lower()
    # ECMAScript emits decimal notation for [1e-6, 1e21).
    if 1e-6 <= magnitude < 1e21:
        if "e" in shortest:
            rendered = format(Decimal(shortest), "f")
        else:
            rendered = shortest
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
    else:
        if "e" not in shortest:
            shortest = format(magnitude, ".15e")
        mantissa, exponent = shortest.split("e", 1)
        mantissa = mantissa.rstrip("0").rstrip(".")
        exponent_value = int(exponent)
        rendered = f"{mantissa}e{'+' if exponent_value >= 0 else ''}{exponent_value}"
    return f"-{rendered}" if negative else rendered


def _serialize(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return _number(value)
    if isinstance(value, str):
        return _quote(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_serialize(item) for item in value) + "]"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise CanonicalJSONError("JSON object keys must be strings")
        keys = sorted(value, key=_utf16_key)
        return "{" + ",".join(f"{_quote(key)}:{_serialize(value[key])}" for key in keys) + "}"
    raise CanonicalJSONError(f"unsupported canonical JSON value: {type(value).__name__}")


def canonical_json_bytes(value: Any) -> bytes:
    return _serialize(value).encode("utf-8")


def canonical_json_text(value: Any) -> str:
    return canonical_json_bytes(value).decode("utf-8")


def sha256_bytes(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def canonical_json_sha256(value: Any) -> str:
    return sha256_bytes(canonical_json_bytes(value))


def file_sha256_hex(path: str | Path) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of one file."""

    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_sha256(path: str | Path) -> str:
    return "sha256:" + file_sha256_hex(path)


# ---------------------------------------------------------------------------------------------
# D-19 read cache: "verify once at acceptance, ledger-trust on read, full re-verify at pre-run /
# start / resume" (decision D-19; ``eeg/contracts/digest_reverification.py`` lines 9-20 names the gap:
# ordinary reads re-hashed every file on every call). A DISPLAY-ONLY read may trust the digest it
# computed earlier for a file whose identity is unchanged. Opt-in: nothing uses this unless the caller
# asks (``trust_unchanged_files=True``) or runs inside :func:`trusting_unchanged_files`. Every decision
# point (acceptance, pre-run, start, resume, extraction, unlock, analysis, report, freeze, export)
# keeps :func:`file_sha256`, a full re-hash, and never reads this cache. In memory only, empty after a
# server start, bounded, thread-safe.
#
# pm622 (loop hash): within ONE computation (a decision point, a registry write, one display read, one
# Run start) each raw file is hashed at most once and a validated accepted index is reused while every
# file it was computed from keeps its identity -- the call memo below (:func:`hash_each_file_once`). It
# dies with the computation; a decision point still hashes every accepted raw file from disk once. A
# write's immutability guard ("is this attempt accepted?") is not a D-19 point: it reads the ledger
# trusting unchanged files (:func:`trusting_unchanged_files_for_write_guard`); a changed file is still
# re-hashed there and a mismatch still raises.
# ---------------------------------------------------------------------------------------------
READ_HASH_CACHE_MAX_ENTRIES = 4096
_read_cache: "OrderedDict[tuple, str]" = OrderedDict()
_read_cache_lock = threading.Lock()
_trust_reads: contextvars.ContextVar[bool] = contextvars.ContextVar("d19_trust_unchanged_files", default=False)
_force_full: contextvars.ContextVar[bool] = contextvars.ContextVar("d19_force_full_rehash", default=False)


class CallMemo:
    """One computation's memo (pm622). ``digests``: full SHA-256 digests keyed by file identity, so a raw
    file is read once per computation; ``values``: results a caller keys itself (the validated accepted index,
    stored with the identities of every file it was computed from). Thread-safe: a computation may span the
    worker threads an async Run start hands off to (the context, and so this object, is copied to them).
    Closed when its computation ends: a task or thread that inherited the context (a Run's conductor task
    created inside a Run start) then sees no memo, so nothing outlives the computation.

    Residual (the same as #855's read cache, whose identity key this reuses): the key is (path, dev, inode,
    size, mtime_ns, ctime_ns). A same-size rewrite of a file inside one coarse filesystem-timestamp tick of the
    hash that read it keeps the key, so within this one computation the earlier digest would be reused. The memo
    lives for one computation (seconds), the accepted raw files are write-once and last written long before,
    and any later decision point re-hashes from disk."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._digests: dict[tuple, str] = {}
        self._values: dict[Any, Any] = {}
        self.closed = False

    def close(self) -> None:
        with self._lock:
            self.closed = True
            self._digests.clear()
            self._values.clear()

    def digest(self, key: tuple) -> str | None:
        with self._lock:
            return self._digests.get(key)

    def remember_digest(self, key: tuple, digest: str) -> None:
        with self._lock:
            if self.closed:  # a worker finishing after its computation ended keeps nothing
                return
            self._digests[key] = digest

    def value(self, key: Any) -> Any:
        with self._lock:
            return self._values.get(key)

    def remember_value(self, key: Any, value: Any) -> None:
        with self._lock:
            if self.closed:
                return
            self._values[key] = value


_call_memo: contextvars.ContextVar[CallMemo | None] = contextvars.ContextVar("d19_call_memo", default=None)


def current_call_memo() -> CallMemo | None:
    """The memo of the computation in progress, or None outside :func:`hash_each_file_once`."""

    memo = _call_memo.get()
    return None if memo is None or memo.closed else memo


@contextlib.contextmanager
def hash_each_file_once():
    """One computation: each raw file hashed at most once inside it (pm622). Re-entrant: an inner scope joins
    the outermost one. Usable as a decorator (``@hash_each_file_once()``) or around an async body."""

    if current_call_memo() is not None:
        yield
        return
    memo = CallMemo()
    token = _call_memo.set(memo)
    try:
        yield
    finally:
        memo.close()
        _call_memo.reset(token)


def reads_trust_unchanged() -> bool:
    """True inside :func:`trusting_unchanged_files` (a display-only read); False everywhere else."""

    return _trust_reads.get() and not _force_full.get()


@contextlib.contextmanager
def trusting_unchanged_files():
    """Run display-only reads with ``trust_unchanged_files`` on (the context follows the thread-pool hand-off)."""

    token = _trust_reads.set(True)
    try:
        with hash_each_file_once():
            yield
    finally:
        _trust_reads.reset(token)


@contextlib.contextmanager
def full_rehash_scope():
    """Force the read context off for the duration (restored on exit): a decision point or a registry write.
    The outermost one is also one computation (:func:`hash_each_file_once`): a raw file is hashed once in it."""

    token = _trust_reads.set(False)
    forced = _force_full.set(True)
    try:
        with hash_each_file_once():
            yield
    finally:
        _force_full.reset(forced)
        _trust_reads.reset(token)


@contextlib.contextmanager
def trusting_unchanged_files_for_write_guard():
    """A write's immutability guard (``Accepted attempts are immutable``) reads the accepted ledger trusting
    unchanged files, even inside a registry write lock or a decision point (pm622). It is not a D-19 point:
    the guard only asks whether the attempt being written is accepted; the full re-verification stays at
    pre-run, Run start (the reservation) and resume. A file whose identity changed is re-hashed and a mismatch
    still raises. Restored on exit, so the write around it stays forced."""

    token = _trust_reads.set(True)
    forced = _force_full.set(False)
    try:
        yield
    finally:
        _force_full.reset(forced)
        _trust_reads.reset(token)


def full_rehash_forced() -> bool:
    """True inside :func:`full_rehash_scope`: there even an explicit ``trust_unchanged_files=True`` re-hashes in full."""

    return _force_full.get()


def always_full_rehash(function):
    """Decorator for a decision point (acceptance, supersede, QC publish, reconciliation): inside it the read
    context is forced off, so even if a display read's context reached it every digest is re-hashed in full."""

    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        with full_rehash_scope():
            return function(*args, **kwargs)

    return wrapper


def run_trusting_unchanged_files(function, *args, **kwargs):
    """Call ``function`` with the read cache on; for ``run_in_threadpool(run_trusting_unchanged_files, fn, ...)``."""

    with trusting_unchanged_files():
        return function(*args, **kwargs)


def clear_read_hash_cache() -> None:
    with _read_cache_lock:
        _read_cache.clear()


def _file_identity(path: Path) -> tuple:
    # eeg.page_snapshot.path_identity / eeg.sd_problem._digest are not reused: contracts/ must not import the
    # FastAPI layer or sd_problem. ctime_ns and dev are included because userspace cannot reset them.
    status = path.stat()
    return (str(path.resolve(strict=False)), status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns)


def file_sha256_for_read(path: str | Path) -> str:
    """Like :func:`file_sha256`, but a file whose (resolved path, dev, inode, size, mtime_ns, ctime_ns) is unchanged since it was
    last hashed returns the digest then computed. Any change re-hashes. A file stat'ed again after hashing that
    changed meanwhile is not cached.

    Residual risk, stated: a small file rewritten at the same size within the same coarse kernel timestamp tick as
    its previous write, with a display read in between, keeps the same key; media corruption that changes none of
    the identity fields is invisible to a read. Both are mitigated by the immutability of accepted records and by
    the full re-hash at every decision point."""

    target = Path(path)
    key = _file_identity(target)
    with _read_cache_lock:
        digest = _read_cache.get(key)
        if digest is not None:
            _read_cache.move_to_end(key)
            return digest
    digest = file_sha256(target)
    if _file_identity(target) == key:
        _remember_for_reads(key, digest)
    return digest


def _remember_for_reads(key: tuple, digest: str) -> None:
    with _read_cache_lock:
        _read_cache[key] = digest
        _read_cache.move_to_end(key)
        while len(_read_cache) > READ_HASH_CACHE_MAX_ENTRIES:
            _read_cache.popitem(last=False)


def file_sha256_once(path: str | Path) -> str:
    """A full re-hash (:func:`file_sha256`), at most once per file inside one computation
    (:func:`hash_each_file_once`); outside one, exactly :func:`file_sha256`. Same identity key as the read cache,
    so a file changed meanwhile is re-hashed. The digest also serves later display reads of the unchanged file
    (the read cache): it was just computed from the file's bytes. A decision point never reads the read cache.
    Residual: a same-size rewrite within one coarse timestamp tick keeps the identity key (see :class:`CallMemo`)."""

    memo = current_call_memo()
    if memo is None:
        return file_sha256(path)
    target = Path(path)
    key = _file_identity(target)
    digest = memo.digest(key)
    if digest is not None:
        return digest
    digest = file_sha256(target)
    if _file_identity(target) == key:
        memo.remember_digest(key, digest)
        _remember_for_reads(key, digest)
    return digest


def file_identity_or_none(path: str | Path) -> tuple | None:
    """:func:`_file_identity`, or None for a missing file (for a memo's input list)."""

    try:
        return _file_identity(Path(path))
    except OSError:
        return None
