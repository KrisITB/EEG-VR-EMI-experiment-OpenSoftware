"""unified 25-scan boundary contact schedule (J3, round brief comment
job board ``coordination/knowledge/specialists/devops-pm/
WORK_SPLIT_2026-09-22.md``, job J3; spec: OF-06,
``coordination/knowledge/specialists/codex-independent-audit/operator-flow-
/OPERATOR_FLOW_SPEC.md``, checklist).

(operator, verbatim -- see the dispatch brief and
``docs/operator/collection-and-recovery.md`` S2) one contact-scan schedule
25 scans, for an uninterrupted 24-Run campaign -- one before Run 1, one at
each of the 23 Run boundaries, one after Run 24. A boundary scan is the
preceding Run's post-scan and, if still applicable, the following Run's
pre-scan: one immutable measurement with two explicit roles, each judged by
its own rule -- the existing pre-phase policy, including the within-scan
ratio, for the following Run (``ProtocolRunManager.
evaluate_impedance_acceptance``); and, for the preceding Run's post role,
the existing post-phase policy PLUS the post/pre drift ratio itself
names, for the one input type that rule already exists for
(``watermelon_phantom`` -- ``ProtocolRunManager.
evaluate_boundary_post_role_acceptance``, which routes a phantom post role
through the already-approved ``eeg.operational_qc.contact_record.
evaluate_contact_record`` rather than inventing a new threshold
fixed forward). Every role's judgement is
made by ``ProtocolRunManager``, never by this module -- CLAUDE.md S2 rule
2/S5 forbid this module from deciding QC policy, and this module still
decides none: it only calls the existing, already-approved judges and
stores their verdicts. A pause, reconnect, gel/electrode change, failed
scan, abort or retry ends the sharing and forces a fresh scan. The same
schedule applies to a fresh start and to Resume/Restart.

This supersedes the old 48-scan behaviour in
``ProtocolConductor._run_automatic_impedance`` (a fresh measurement at every
Run's pre AND post, with only a narrower Continue-resume cache --
``ProtocolRunManager.cache_resume_preflight_record``/
``consume_pending_preflight_record`` -- reusing one specific in-process
measurement). That cache is marked superseded, not deleted, at its call
site: it still exists for whatever else may read it, but the campaign/live
collection flow now checks this module's disk-durable schedule first.

Storage (D-175): an append-only JSON Lines log,
``<base_dir>/boundary_contact_schedule.v2.jsonl`` (see the storage notes below;
the v1 whole-file ``boundary_contact_schedule.json`` is converted once and then
kept untouched as a sealed archive), alongside the rest of ``ProtocolRunManager.base_dir``'s durable per-workspace
state -- not in-process/live state, so it survives a fresh
``ProtocolConductor``/``ProtocolRunManager`` per Run (the synthetic campaign
harness, ``eeg.testing.synthetic_runtime``, builds a fresh pair of both per
Run; the live route path is not different in this respect). This keeps the
schedule itself inside the pipeline-stage-isolation rule (CLAUDE.md S1) it
is acquisition-stage durable state, read from disk by the next Run, never
carried only in memory.

Identity binding (OF-06 closure: "Bind both Run identities, connection,
policy/config identity, chronology, all 16 channels and restorations") is
implemented here at MVP scope only: hypothesis, ``config_fingerprint`` (when
bound), declared input type and scientific purpose. The exact board/wireless
connection identity is EEG/METHODOLOGY territory per the spec's own closure
note ("EEG/METHODOLOGY/SOFTWARE agree how one immutable scan has two
explicit roles") and is flagged, not decided, here -- see this job's
handback report.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

BOUNDARY_SCHEDULE_SCHEMA = "d47_boundary_contact_schedule.v1"
#: The v1 whole-file schedule. Since D-175 it is only read, once, by
#: :func:`convert_legacy_schedule`, and then kept untouched as a sealed archive.
BOUNDARY_STATE_FILENAME = "boundary_contact_schedule.json"
#: D-175: the append-only JSON Lines log that holds the schedule now.
BOUNDARY_LOG_SCHEMA = "d47_boundary_contact_schedule_log.v2"
BOUNDARY_LOG_FILENAME = "boundary_contact_schedule.v2.jsonl"

# Events that end dual-role sharing (docs/operator/collection-and-
# recovery.md S2.3). Not a QC threshold -- these are schedule-applicability
# events, not measurement policy.
#
# Wiring status: "pause" is
# called from ProtocolRunManager.pause_pair_state; "abort" is called
# ProtocolConductor.stop (the operator/emergency-stop path); "failed_scan"
# was already called from this Run's own post-role failure path
# (ProtocolConductor._run_automatic_impedance). "reconnect"
# "gel_electrode_change" and "retry" have no call site within this job's
# owned files (boundary_contact.py/conductor.py/run_manager.py) to hook
# into without adding a new route/UI surface, which is out of this job's
# scope -- they remain available API, invoked explicitly (as the tests
# here do) until a route-owning role wires a real call site.
INVALIDATION_EVENTS = frozenset(
    {"pause", "reconnect", "gel_electrode_change", "failed_scan", "abort", "retry",
     # A post-Run scan taken while the board required configuration recovery
     # (register verification failed) not a contact measurement, so it is
     # neither shared forward nor judged as a contact failure (Run 6).
     "scan_not_valid"}
)


class BoundaryContactStateError(RuntimeError):
    """The durable boundary-contact schedule state could not be read.

a corrupt/truncated state file used to
    be treated the same as "no state file yet" (``_empty_state``), which
    silently dropped an active OF-08 block. This module fails CLOSED on an
    unreadable/invalid state file instead, matching the convention already
    used elsewhere in this area (``eeg/eeg_preflight.py``: "A policy or
    approval that cannot be read fails closed"; ``contact_record.py``
    raises ``PhantomImpedancePolicyError`` and its callers fail closed) --
    a missing file (nothing has ever been written here) is NOT an error and
    still returns the empty state; only an existing-but-unreadable/invalid
    file raises.
    """


def _scan_key(run_id: str, attempt_id: Optional[str], purpose: Optional[str] = None) -> str:
    # ``purpose`` (final review M-2): run_001/attempt_01 exists per purpose
    # (TECHNICAL_VALIDATION, MAIN_EXPERIMENT, ...) under one base_dir.
    base = f"{run_id}::{attempt_id or ''}"
    return f"{base}::{str(purpose).upper()}" if purpose else base


def _legacy_path(base_dir: Path) -> Path:
    """The v1 whole-file schedule: read once by the conversion, then a sealed archive."""

    return Path(base_dir) / BOUNDARY_STATE_FILENAME


def _state_path(base_dir: Path) -> Path:
    """The append-only schedule log (D-175)."""

    return Path(base_dir) / BOUNDARY_LOG_FILENAME


def _empty_state() -> dict:
    return {
        "schema_version": BOUNDARY_SCHEDULE_SCHEMA,
        "pending": None,
        "block": None,
        "history": [],
        # full post-scan records keyed by
        # "<run_id>::<attempt_id>" -- survive ``pending`` being consumed.
        "post_scans": {},
        # Written only by older code: a Run whose post-Run scan was not valid
        # waited here for an end-of-Run contact re-check. The re-check is gone
        # server startup turns a waiting one into the
        # "post_scan_not_valid" block (eeg.protocol_execution.post_scan_not_valid
        # .migrate_waiting_recheck). None when none waits.
        "recheck": None,
    }


# ---------------------------------------------------------------------------
# Storage (D-175, PM pm367/pm368): an append-only JSON Lines log.
#
# ``<base_dir>/boundary_contact_schedule.v2.jsonl``. Line 1 is a header
# (``op: "header"``, schema, and -- for a converted workspace -- the sealed v1
# file's name, size and sha256). Every later line is ONE delta (``op: "delta"``)
# written by one save or one :func:`transaction`: the top-level keys it set or
# removed, the ``post_scans`` entries it set or removed, and the ``history``
# entries it appended. A line is written with one append (O_APPEND), flushed and
# fsynced; no earlier line is ever rewritten. The state is the replay of every
# complete line, in order, over :func:`_empty_state`.
#
# Atomicity is the line: a save that today was one ``os.replace`` of the whole
# file is now one line. A crash mid-append leaves a last line with no newline
# (torn): it is never applied, it is reported (warning log, :func:`log_status`),
# and before the next append its bytes are kept in a sidecar JSON record
# ``boundary_contact_schedule.v2.torn-<ns>.json`` and cut from the log, so
# the next line starts on a clean boundary. A complete (newline-terminated) line
# that does not parse, an unknown operation, or a missing/foreign header fails
# CLOSED (:class:`BoundaryContactStateError`), as a corrupt v1 file did.
#
# The parsed state is cached per path and kept current INCREMENTALLY: after the
# first full replay, a read parses only the bytes appended since (checked against
# the file's device/inode and the last bytes it already consumed; anything else
# -- a replaced, shrunk or rewritten file -- forces a full replay). Load-mutate-
# save writers get a private copy built from that snapshot (top-level dict,
# ``history`` list and ``post_scans`` dict are new; the scalar keys are deep
# copies; the large post-scan records are shared read-only and never mutated by a
# writer), so a save no longer re-parses the file. The cached snapshot is never
# handed out and never mutated; public readers return private deep copies.
# ---------------------------------------------------------------------------
_LOG = logging.getLogger(__name__)
_CACHE_LOCK = threading.RLock()
_CACHE: "OrderedDict[str, _LogView]" = OrderedDict()
_CACHE_MAX_ENTRIES = 4
_TAIL_CHECK_BYTES = 256
_MISSING = object()
_DELTA_FIELDS = frozenset(
    {"op", "at", "set", "unset", "set_ref", "history_append", "post_scans_set", "post_scans_unset"}
)


class _LogView:
    """What has been replayed from one log file (cache entry)."""

    __slots__ = ("identity", "offset", "tail", "lines", "state", "header", "torn", "legacy_ok", "legacy_bad")

    def __init__(self) -> None:
        self.identity: Optional[tuple] = None
        self.offset = 0
        self.tail = b""
        self.lines = 0
        self.state: dict = {}
        self.header: dict = {}
        self.torn: Optional[dict] = None
        self.legacy_ok: Optional[tuple] = None
        self.legacy_bad: Optional[tuple] = None


class _StateCopy(dict):
    """A writer's private copy; remembers the snapshot it was made from (the delta base)."""

    __slots__ = ("_base",)


def _file_identity(st: os.stat_result) -> tuple:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _json_copy(value: Any) -> Any:
    """Deep copy of a parsed-JSON value (dicts, lists and immutable scalars)."""

    if isinstance(value, dict):
        return {key: _json_copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_copy(item) for item in value]
    return value


def _refusal(path: Path, why: str) -> BoundaryContactStateError:
    return BoundaryContactStateError(
        f"Boundary contact schedule state at {path} exists but could "
        f"not be read ({why}); refusing to treat this as 'nothing "
        "pending/blocked' -- see BoundaryContactStateError."
    )


def _line_bytes(record: dict) -> bytes:
    """One log line. ``default=str`` as the v1 writer, so the content is the same."""

    return (json.dumps(record, sort_keys=True, default=str, separators=(",", ":")) + "\n").encode("utf-8")


def _header(converted_from: Optional[dict]) -> dict:
    return {
        "op": "header",
        "schema_version": BOUNDARY_LOG_SCHEMA,
        "created_at": time.time(),
        "converted_from": converted_from,
    }


def _parse_line(path: Path, raw: bytes, lineno: int) -> dict:
    try:
        record = json.loads(raw)
    except ValueError as exc:
        raise _refusal(path, f"line {lineno} is not JSON: {exc}") from exc
    if not isinstance(record, dict):
        raise _refusal(path, f"line {lineno} is not a JSON object")
    return record


def _apply(path: Path, state: dict, record: dict, lineno: int) -> None:
    """Apply one delta line to ``state`` in place (fail closed on anything unexpected)."""

    if record.get("op") != "delta" or not set(record) <= _DELTA_FIELDS:
        raise _refusal(path, f"line {lineno} is not a schedule delta ({sorted(record)[:8]})")
    try:
        for key in record.get("unset") or []:
            state.pop(key, None)
        for key, value in (record.get("set") or {}).items():
            state[key] = value
        scans_unset = record.get("post_scans_unset") or []
        scans_set = record.get("post_scans_set") or {}
        if scans_unset or scans_set:
            scans = state.get("post_scans")
            if not isinstance(scans, dict):
                raise TypeError("post_scans is not an object")
            for key in scans_unset:
                scans.pop(key, None)
            added = any(key not in scans for key in scans_set)
            scans.update(scans_set)
            if added:
                # The v1 file was written with sort_keys, so every read after a
                # save returned post_scans in key order; keep that.
                state["post_scans"] = dict(sorted(scans.items()))
        appended = record.get("history_append") or []
        if appended:
            if not isinstance(state.get("history"), list):
                raise TypeError("history is not a list")
            state["history"].extend(appended)
        for key, ref in (record.get("set_ref") or {}).items():
            if not (isinstance(ref, list) and len(ref) == 2 and ref[0] == "post_scans"):
                raise TypeError(f"bad reference {ref!r}")
            state[key] = state["post_scans"][ref[1]]
    except (TypeError, KeyError, AttributeError) as exc:
        raise _refusal(path, f"line {lineno} cannot be applied: {exc}") from exc


def _shallow_snapshot(state: dict) -> dict:
    """A new snapshot sharing the records but not the containers a delta changes."""

    copy = dict(state)
    if isinstance(copy.get("history"), list):
        copy["history"] = list(copy["history"])
    if isinstance(copy.get("post_scans"), dict):
        copy["post_scans"] = dict(copy["post_scans"])
    return copy


def _replay_lines(path: Path, lines, view: _LogView, *, first_line: int, on_record=None) -> None:
    """Consume complete lines from ``lines`` (an iterator of raw byte lines) into
    ``view``; a final line with no newline is recorded as torn, never applied.
    ``on_record(lineno, record)`` (optional) sees each applied delta line."""

    lineno = first_line
    tail = view.tail
    for raw in lines:
        if not raw.endswith(b"\n"):
            view.torn = {"offset": view.offset, "bytes": len(raw)}
            _LOG.warning(
                "boundary contact schedule log %s ends with an incomplete line "
                "(%d bytes at offset %d, an interrupted append); it is ignored",
                path, len(raw), view.offset,
            )
            break
        lineno += 1
        record = _parse_line(path, raw, lineno)
        if lineno == 1:
            if record.get("op") != "header" or record.get("schema_version") != BOUNDARY_LOG_SCHEMA:
                raise _refusal(path, "line 1 is not a boundary schedule log header")
            view.header = record
            view.state = _empty_state()
        else:
            _apply(path, view.state, record, lineno)
            if on_record is not None:
                on_record(lineno, record)
        view.offset += len(raw)
        tail = (tail + raw[-_TAIL_CHECK_BYTES:])[-_TAIL_CHECK_BYTES:]
    view.tail = tail
    view.lines = lineno
    if view.lines == 0:
        raise _refusal(path, "the log has no header line")


def _refresh(base_dir: Path, *, after_own_append: bool = False) -> Optional[_LogView]:
    """Bring the cached view of the log up to date (call under ``_CACHE_LOCK``).

    ``None`` when the log does not exist. A view is reused only while the file's
    full identity (device, inode, size, mtime_ns, ctime_ns) is the one recorded
    when it was read; any other change -- a replace, a truncation, an in-place
    rewrite, growth by anything else -- forces a full replay. Only right after
    this module's own append (``after_own_append``, under the same lock) are just
    the new bytes read, and only when the bytes already consumed still end as
    recorded. A failed read is never cached; a read during which the file changed
    is used once but not cached.
    """

    path = _state_path(base_dir)
    key = os.path.realpath(path)
    try:
        handle = open(path, "rb")
    except FileNotFoundError:
        _CACHE.pop(key, None)
        return None
    except OSError as exc:
        raise _refusal(path, str(exc)) from exc
    try:
        with handle:
            st = os.fstat(handle.fileno())
            cached = _CACHE.get(key)
            if cached is not None and cached.identity == _file_identity(st):
                _CACHE.move_to_end(key)
                return cached
            view = None
            if (
                after_own_append
                and cached is not None
                and cached.identity is not None
                and cached.identity[:2] == (st.st_dev, st.st_ino)
                and st.st_size >= cached.offset
            ):
                handle.seek(cached.offset - len(cached.tail))
                if handle.read(len(cached.tail)) == cached.tail:
                    view = _LogView()
                    view.offset, view.tail = cached.offset, cached.tail
                    view.header, view.legacy_ok, view.legacy_bad = cached.header, cached.legacy_ok, cached.legacy_bad
                    view.state = _shallow_snapshot(cached.state)
                    _replay_lines(path, handle, view, first_line=cached.lines)
            if view is None:
                _CACHE.pop(key, None)
                handle.seek(0)
                view = _LogView()
                _replay_lines(path, handle, view, first_line=0)
            after = _file_identity(os.fstat(handle.fileno()))
    except OSError as exc:
        raise _refusal(path, str(exc)) from exc
    if after == _file_identity(st) or after_own_append:
        # (After our own append the lock is held, so growth since the fstat
        # above can only be ours; record what the file is now.)
        view.identity = after
        _store(key, view)
    else:
        _CACHE.pop(key, None)
    return view


def _store(key: str, view: _LogView) -> None:
    _CACHE[key] = view
    _CACHE.move_to_end(key)
    while len(_CACHE) > _CACHE_MAX_ENTRIES:
        _CACHE.popitem(last=False)


#: The documented way out of a v1/log mismatch (named in every such refusal).
RECONVERT_COMMAND = (
    "python -m eeg.protocol_execution.boundary_contact reconvert-after-rollback --base-dir <data dir>"
)


def _legacy_refusal(path: Path, why: str) -> BoundaryContactStateError:
    return _refusal(
        path,
        f"{why}. This happens when an older build wrote the v1 file after the "
        "conversion (a rollback). STOP and get help before going on: re-converting "
        "makes the v1 file the live schedule, so every block, pending scan, resume "
        "gate, re-check and history entry this build recorded after the conversion "
        "would leave the live contact check (they stay only in the superseded log). "
        f"With the server stopped, `{RECONVERT_COMMAND}` lists them and refuses; "
        "only with --drop-post-conversion-records does it keep this log as a "
        "superseded file and convert the v1 file again",
    )


#: The top-level keys that gate the next Run (what a re-conversion can take away).
_LIVE_CHECK_KEYS = ("block", "pending", "resume_gate", "recheck")


def _describe(key: str, value: Any) -> str:
    """A short, human-readable line for one live-check value."""

    if value is None:
        return "cleared"
    if not isinstance(value, dict):
        return f"set: {value!r}"[:120]
    if key == "block":
        return f"set: {value.get('blocked_after_run_id')} {value.get('blocked_after_attempt_id')}"
    if key == "pending":
        return f"set: {value.get('scan_id')}"
    if key == "resume_gate":
        return f"set: after {value.get('blocked_after_run_id')} {value.get('blocked_after_attempt_id')}"
    return f"set: {value.get('run_id')} {value.get('attempt_id')}"


def post_conversion_records(base_dir: Path) -> dict:
    """What this build recorded in the log after its conversion (read only).

    Change lines are the deltas this module's writers appended (they carry
    ``at``; the conversion's own lines do not). Lists every change to a
    live-check key (:data:`_LIVE_CHECK_KEYS`) with its line and time, counts the
    post-scans set and history entries appended, and gives the log's final value
    of each live-check key. Reads the log only (no v1 check, no conversion).
    """

    path = _state_path(base_dir)
    changes: list[dict] = []
    counts = {"change_lines": 0, "post_scans_set": 0, "history_appended": 0}
    scan_keys: list[str] = []

    def note(lineno: int, record: dict) -> None:
        if "at" not in record:
            return
        counts["change_lines"] += 1
        scans = record.get("post_scans_set") or {}
        counts["post_scans_set"] += len(scans)
        scan_keys.extend(scans)
        counts["history_appended"] += len(record.get("history_append") or [])
        sets = record.get("set") or {}
        refs = record.get("set_ref") or {}
        for key in _LIVE_CHECK_KEYS:
            if key in sets:
                value = _describe(key, sets[key])
            elif key in refs:
                value = _describe(key, scans.get(refs[key][1]))
            elif key in (record.get("unset") or []):
                value = "removed"
            else:
                continue
            changes.append({"line": lineno, "at": record.get("at"), "key": key, "value": value})

    view = _LogView()
    try:
        with open(path, "rb") as handle:
            _replay_lines(path, handle, view, first_line=0, on_record=note)
    except FileNotFoundError as exc:
        raise BoundaryContactStateError(f"no schedule log at {path}") from exc
    except OSError as exc:
        raise _refusal(path, str(exc)) from exc
    return {
        "log": path.name,
        **counts,
        "post_scans_keys": scan_keys,
        "live_check_changes": changes,
        "final": {key: _describe(key, view.state.get(key)) for key in _LIVE_CHECK_KEYS},
        "torn_last_line": view.torn,
    }


def _check_legacy(base_dir: Path, view: _LogView) -> None:
    """Fail closed unless the sealed v1 file is exactly the one the log was converted
    from (sha256 checked once per change of its stat identity; a failed check is
    remembered for that identity, so a poll does not re-hash), or -- for a log that
    was not converted -- no v1 file exists beside it."""

    path = _state_path(base_dir)
    legacy = _legacy_path(base_dir)
    source = view.header.get("converted_from")
    try:
        st = os.stat(legacy)
    except FileNotFoundError:
        if source:
            raise _refusal(path, f"the sealed v1 file {legacy.name} it was converted from is missing")
        return
    except OSError as exc:
        raise _refusal(path, f"the sealed v1 file cannot be checked ({exc})") from exc
    if not source:
        raise _legacy_refusal(path, f"a v1 file {legacy.name} exists beside a log that was not converted from it")
    identity = _file_identity(st)
    if view.legacy_ok == identity:
        return
    if view.legacy_bad == identity:
        raise _legacy_refusal(path, f"the sealed v1 file {legacy.name} no longer matches its conversion record")
    from eeg.contracts.canonical_json import file_sha256_hex

    if st.st_size != source.get("bytes") or file_sha256_hex(legacy) != source.get("sha256"):
        view.legacy_bad = identity
        raise _legacy_refusal(path, f"the sealed v1 file {legacy.name} no longer matches its conversion record")
    view.legacy_ok = identity


def reconvert_after_rollback(base_dir: Path, *, drop_post_conversion_records: bool = False) -> dict:
    """The way out after a rollback wrote the v1 file again (run with the server stopped).

    Only when the log exists and the v1 file no longer matches its conversion
    record (or the log was never converted from it): the log is renamed -- kept,
    never deleted -- to ``boundary_contact_schedule.v2.superseded-<ns>.jsonl``,
    and the v1 file is converted again (:func:`convert_legacy_schedule`). The new
    header names the superseded log (file, bytes, sha256). Records only the
    superseded log holds (written by this build before the rollback) stay in that
    file; they are not merged into the new state, so they leave the live contact
    check. Refuses when there is nothing to recover from (no log, no v1 file, or
    the two still match), and refuses -- listing them (:func:`post_conversion_records`)
    -- while the log holds any change this build recorded after its conversion,
    unless ``drop_post_conversion_records`` is given (eeg-review, #798). The result
    carries that list as ``dropped`` either way.
    """

    from eeg.contracts.canonical_json import file_sha256_hex

    with _CACHE_LOCK:
        path = _state_path(base_dir)
        legacy = _legacy_path(base_dir)
        if not path.exists():
            raise BoundaryContactStateError(f"no schedule log at {path}; nothing to reconvert")
        if not legacy.exists():
            raise BoundaryContactStateError(f"no v1 file at {legacy}; nothing to reconvert from")
        _forget(base_dir)
        try:
            convert_legacy_schedule(base_dir)
        except BoundaryContactStateError:
            pass
        else:
            raise BoundaryContactStateError(
                f"the v1 file at {legacy} still matches the log's conversion record; nothing to do"
            )
        dropped = post_conversion_records(base_dir)
        if dropped["change_lines"] and not drop_post_conversion_records:
            listed = "; ".join(
                f"line {item['line']} {item['key']} {item['value']}" for item in dropped["live_check_changes"]
            ) or "no block/pending/resume gate/re-check change"
            raise BoundaryContactStateError(
                f"{dropped['change_lines']} change line(s) this build recorded after the conversion "
                f"({dropped['post_scans_set']} post-scan(s), {dropped['history_appended']} history "
                f"entr(y/ies); {listed}; final: {dropped['final']}) would leave the live contact "
                "check. Refusing: stop and get help. Only with --drop-post-conversion-records "
                "are they dropped from the live schedule (they stay in the superseded log)."
            )
        superseded = path.with_name(f"boundary_contact_schedule.v2.superseded-{time.time_ns()}.jsonl")
        record = {"file": superseded.name, "bytes": path.stat().st_size, "sha256": file_sha256_hex(path)}
        os.rename(path, superseded)
        _fsync_dir(path.parent)
        _forget(base_dir)
        converted = convert_legacy_schedule(base_dir, supersedes=record)
        _LOG.warning("boundary contact schedule reconverted after a rollback; superseded log kept as %s", superseded.name)
        return {"superseded": record, "converted_from": converted, "dropped": dropped}


def convert_legacy_schedule(base_dir: Path, *, supersedes: Optional[dict] = None) -> Optional[dict]:
    """One-time conversion of the v1 ``boundary_contact_schedule.json`` into the log.

    Idempotent: when the log already exists, only checks that the v1 file still
    matches the conversion record and returns that record. When neither exists,
    returns ``None``. Otherwise writes, in the v1 file's own order and with its
    content unchanged, one line per ``post_scans`` entry, one line with the whole
    ``history``, and one line with every other top-level key; verifies BEFORE
    writing that replaying exactly those bytes gives back the v1 state (and, when
    the v1 file is the v1 writer's own output, the v1 bytes themselves); then
    writes the log atomically (temp file + ``os.replace``). The v1 file is never
    modified. Any mismatch refuses (:class:`BoundaryContactStateError`).
    """

    from eeg.acquisition.io import atomic_write_bytes

    with _CACHE_LOCK:
        path = _state_path(base_dir)
        legacy = _legacy_path(base_dir)
        if path.exists():
            view = _refresh(base_dir)
            if view is None:
                return None
            _check_legacy(base_dir, view)
            return _json_copy(view.header.get("converted_from"))
        try:
            before = _file_identity(os.stat(legacy))
            raw = legacy.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _refusal(legacy, str(exc)) from exc
        try:
            loaded = json.loads(raw)
        except ValueError as exc:
            raise _refusal(legacy, str(exc)) from exc
        if not isinstance(loaded, dict):
            raise BoundaryContactStateError(
                f"Boundary contact schedule state at {legacy} is not a JSON "
                f"object ({type(loaded).__name__}); refusing to treat this as "
                "'nothing pending/blocked' -- see BoundaryContactStateError."
            )
        sha256 = hashlib.sha256(raw).hexdigest()
        # What every v1 reader returned: the file's keys over the empty-state defaults.
        merged = _empty_state()
        merged.update(loaded)
        canonical_v1 = json.dumps(merged, indent=2, sort_keys=True, default=str)
        del merged
        byte_identical = canonical_v1.encode("utf-8") == raw
        body: list[bytes] = []
        rest = {}
        for key, value in loaded.items():
            if key == "post_scans" and isinstance(value, dict):
                body.append(_line_bytes({"op": "delta", "set": {"post_scans": {}}}))
                for scan_key, scan in value.items():
                    body.append(_line_bytes({"op": "delta", "post_scans_set": {scan_key: scan}}))
            elif key == "history" and isinstance(value, list):
                body.append(_line_bytes({"op": "delta", "set": {"history": []}, "history_append": value}))
            else:
                rest[key] = value
        body.append(_line_bytes({"op": "delta", "set": rest}))
        record = {
            "file": BOUNDARY_STATE_FILENAME,
            "bytes": len(raw),
            "sha256": sha256,
            "post_scans": len(loaded.get("post_scans") or {}) if isinstance(loaded.get("post_scans"), dict) else None,
            "history": len(loaded.get("history") or []) if isinstance(loaded.get("history"), list) else None,
            "keys": list(loaded),
            "byte_identical_reserialisation": byte_identical,
            "converted_at": time.time(),
            "supersedes": supersedes,
        }
        del loaded
        payload = _line_bytes(_header(record)) + b"".join(body)
        del body
        # Round trip of the exact bytes about to be written.
        check = _LogView()
        _replay_lines(path, iter(payload.splitlines(keepends=True)), check, first_line=0)
        if check.torn is not None:
            raise _refusal(legacy, "conversion produced an incomplete line")
        replayed = json.dumps(check.state, indent=2, sort_keys=True, default=str)
        if replayed != canonical_v1:
            raise _refusal(legacy, "conversion round trip does not reproduce the v1 records")
        del replayed
        if _file_identity(os.stat(legacy)) != before:
            raise _refusal(legacy, "the v1 file changed during conversion")
        atomic_write_bytes(path, payload)
        _fsync_dir(path.parent)
        # The verified replay is the cache entry (no second parse of the new log).
        st = os.stat(path)
        if st.st_size == len(payload):
            check.identity, check.legacy_ok = _file_identity(st), before
            _store(os.path.realpath(path), check)
        _LOG.warning(
            "boundary contact schedule converted to %s (%d post-scans, %d bytes from %s, sha256 %s)",
            path, record["post_scans"] or 0, record["bytes"], legacy.name, sha256,
        )
        return _json_copy(record)


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _cached_state(base_dir: Path) -> dict:
    """The shared replayed state for readers. NEVER returned outside this module
    and never mutated: callers copy the part they hand out (``_json_copy``)."""

    with _CACHE_LOCK:
        path = _state_path(base_dir)
        if not path.exists():
            if not _legacy_path(base_dir).exists():
                _CACHE.pop(os.path.realpath(path), None)
                return _empty_state()
            convert_legacy_schedule(base_dir)
        view = _refresh(base_dir)
        if view is None:
            return _empty_state()
        _check_legacy(base_dir, view)
        return view.state


def _private_copy(snapshot: dict) -> dict:
    copy = _StateCopy()
    for key, value in snapshot.items():
        if key == "history" and isinstance(value, list):
            copy[key] = list(value)
        elif key == "post_scans" and isinstance(value, dict):
            copy[key] = dict(value)
        else:
            copy[key] = _json_copy(value)
    copy._base = snapshot
    return copy


def _load(base_dir: Path) -> dict:
    """A private copy for the load-mutate-save writers (see the storage notes)."""

    tx = _open_transaction(base_dir)
    if tx is not None:
        # Inside :func:`transaction`: every writer mutates the one private
        # state that transaction will write once, at its end.
        return tx
    return _private_copy(_cached_state(base_dir))


def _forget(base_dir: Path) -> None:
    with _CACHE_LOCK:
        _CACHE.pop(os.path.realpath(_state_path(base_dir)), None)


def warm_cache(base_dir: Path) -> None:
    """Bring the cached replay up to date now (for ``asyncio.to_thread``).

    Best effort: an unreadable file is left for the caller's own read to
    report exactly as before.
    """

    try:
        _cached_state(base_dir)
    except BoundaryContactStateError:
        pass


def read_view(base_dir: Path, *keys: str) -> dict:
    """Private deep copies of the named top-level keys of the schedule.

    The one read accessor for modules outside this one that need raw schedule
    parts (missing file: the empty-state defaults; unreadable file:
    :class:`BoundaryContactStateError`, as every reader here).
    """

    state = _cached_state(base_dir)
    return {key: _json_copy(state.get(key)) for key in keys}


def last_log_record(base_dir: Path) -> Optional[dict]:
    """The last complete line of the log, reading only the file's tail.

    ``None`` when there is no log. A torn last line (an interrupted append) is
    skipped -- it is reported by :func:`log_status`, never returned or merged.
    An unparsable complete last line raises :class:`BoundaryContactStateError`.
    """

    path = _state_path(base_dir)
    try:
        handle = open(path, "rb")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _refusal(path, str(exc)) from exc
    with handle:
        size = os.fstat(handle.fileno()).st_size
        chunk = 1 << 16
        data = b""
        position = size
        while position > 0:
            step = min(chunk, position)
            position -= step
            handle.seek(position)
            data = handle.read(step) + data
            end = data.rfind(b"\n")
            if end < 0:
                continue
            start = data.rfind(b"\n", 0, end)
            if start >= 0 or position == 0:
                return _parse_line(path, data[start + 1 : end + 1], -1)
            chunk *= 2
    return None


def log_status(base_dir: Path) -> dict:
    """Where the log is and what has been replayed: path, bytes, complete lines,
    a torn last line (if any), and the conversion record."""

    if not _state_path(base_dir).exists():
        # Read only: never converts (the CLI's ``status``).
        return {"path": str(_state_path(base_dir)), "exists": False,
                "v1_exists": _legacy_path(base_dir).exists()}
    with _CACHE_LOCK:
        state = _cached_state(base_dir)  # noqa: F841 - brings the view up to date / fails closed
        view = _CACHE.get(os.path.realpath(_state_path(base_dir)))
        if view is None:
            return {"path": str(_state_path(base_dir)), "exists": False}
        return {
            "path": str(_state_path(base_dir)),
            "exists": True,
            "bytes_consumed": view.offset,
            "lines": view.lines,
            "torn_last_line": _json_copy(view.torn),
            "converted_from": _json_copy(view.header.get("converted_from")),
        }


# risk 5: several writers can be made ONE atomic state
# write. Inside ``with transaction(base_dir):`` every load-mutate-save writer of
# this module works on one private copy and nothing reaches the file until the
# block ends without an exception; then the copy's changes are appended as ONE
# log line (:func:`_write_state`). An exception (a crash) inside the block leaves
# the file exactly as it was. Per thread; never nested.
_TX = threading.local()


def _open_transaction(base_dir: Path) -> Optional[dict]:
    key = getattr(_TX, "key", None)
    if key is None or key != os.path.realpath(_state_path(base_dir)):
        return None
    return _TX.state


@contextmanager
def transaction(base_dir: Path):
    """Group this module's writers into one atomic append to the schedule log."""

    if getattr(_TX, "key", None) is not None:
        raise RuntimeError("boundary_contact.transaction cannot be nested")
    state = _load(base_dir)
    _TX.key, _TX.state = os.path.realpath(_state_path(base_dir)), state
    try:
        yield
        final = _TX.state
    finally:
        _TX.key = None
        _TX.state = None
    # Reached only when the block raised nothing.
    _write_state(base_dir, final, base=getattr(state, "_base", None))


def _save(base_dir: Path, state: dict) -> None:
    """Append the state's changes (see :func:`_write_state`); inside an open
    :func:`transaction` for ``base_dir`` the write is deferred to its end."""

    if _open_transaction(base_dir) is not None:
        _TX.state = state
        return
    _write_state(base_dir, state, base=getattr(state, "_base", None))


def _delta(base: dict, new: dict) -> Optional[dict]:
    """The one log line that turns ``base`` into ``new``; ``None`` when equal."""

    sets: dict = {}
    scans_set: dict = {}
    scans_unset: list = []
    appended: list = []
    for key, value in new.items():
        old = base.get(key, _MISSING)
        if (
            key == "history"
            and isinstance(value, list)
            and isinstance(old, list)
            and len(value) >= len(old)
            and all(a is b or a == b for a, b in zip(value, old))
        ):
            appended = value[len(old):]
            continue
        if key == "post_scans" and isinstance(value, dict) and isinstance(old, dict):
            for scan_key, scan in value.items():
                prior = old.get(scan_key, _MISSING)
                if prior is _MISSING or (scan is not prior and scan != prior):
                    scans_set[scan_key] = scan
            scans_unset = [scan_key for scan_key in old if scan_key not in value]
            continue
        if old is _MISSING or old != value:
            sets[key] = value
    unset = [key for key in base if key not in new]
    refs = {}
    pending = sets.get("pending")
    if isinstance(pending, dict):
        for scan_key, scan in scans_set.items():
            if scan is pending:
                # record_post_scan stores one record as both ``pending`` and its
                # post_scans entry: write it once, point at it.
                refs["pending"] = ["post_scans", scan_key]
                del sets["pending"]
                break
    record: dict = {"op": "delta", "at": time.time()}
    for name, value in (
        ("unset", unset), ("set", sets), ("post_scans_unset", scans_unset),
        ("post_scans_set", scans_set), ("history_append", appended), ("set_ref", refs),
    ):
        if value:
            record[name] = value
    return record if len(record) > 2 else None


def _write_state(base_dir: Path, state: dict, *, base: Optional[dict] = None) -> None:
    """Append ``state``'s changes against ``base`` (default: the current replay) as
    ONE line: one O_APPEND write, flushed and fsynced. Nothing earlier is rewritten."""

    with _CACHE_LOCK:
        if base is None:
            base = _cached_state(base_dir)
        record = _delta(base, state)
        if record is None:
            return
        _append_line(base_dir, _line_bytes(record))


def _append_line(base_dir: Path, line: bytes) -> None:
    """Append one complete line to the log (create or convert it first if needed).

    Not :func:`eeg.acquisition.io.append_jsonl`: that writer serialises with
    ``canonical_json_bytes`` (a different encoding from the v1 file's
    ``json.dumps(default=str)``, so record content could change) and does not cut
    a torn tail first.
    """

    from eeg.acquisition.io import atomic_write_bytes

    path = _state_path(base_dir)
    with _CACHE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            if _legacy_path(base_dir).exists():
                convert_legacy_schedule(base_dir)
            else:
                atomic_write_bytes(path, _line_bytes(_header(None)))
                _fsync_dir(path.parent)
        fd = os.open(path, os.O_RDWR | os.O_APPEND)
        try:
            _cut_torn_tail(path, fd)
            view = memoryview(line)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        # Bring the cache up to date here (often a worker thread), so the next
        # reader on the loop finds nothing new to parse.
        _refresh(base_dir, after_own_append=True)


def _cut_torn_tail(path: Path, fd: int) -> None:
    """Before an append: keep a torn last line's bytes in a sidecar and cut them."""

    from eeg.acquisition.io import atomic_write_bytes

    def _pread(length: int, offset: int) -> bytes:
        os.lseek(fd, offset, os.SEEK_SET)
        chunks = []
        while length > 0:
            chunk = os.read(fd, length)
            if not chunk:
                break
            chunks.append(chunk)
            length -= len(chunk)
        return b"".join(chunks)

    size = os.fstat(fd).st_size
    if size == 0 or _pread(1, size - 1) == b"\n":
        return
    position = size
    keep = -1
    while position > 0 and keep < 0:
        step = min(1 << 20, position)
        position -= step
        found = _pread(step, position).rfind(b"\n")
        if found >= 0:
            keep = position + found + 1
    if keep <= 0:
        raise _refusal(path, "the log has no complete header line")
    fragment = _pread(size - keep, keep)
    # A small JSON record (so the End evidence manifest and the Main test-mode seed,
    # which take *.json/*.jsonl, carry it) holding the fragment's exact bytes.
    sidecar = path.with_name(f"boundary_contact_schedule.v2.torn-{time.time_ns()}.json")
    atomic_write_bytes(sidecar, json.dumps({
        "schema_version": "d47_boundary_contact_schedule_torn_tail.v1",
        "log": path.name,
        "offset": keep,
        "bytes": len(fragment),
        "sha256": hashlib.sha256(fragment).hexdigest(),
        "fragment_base64": base64.b64encode(fragment).decode("ascii"),
        "cut_at": time.time(),
        "note": "an incomplete last line (an interrupted append); never applied to the schedule",
    }, indent=2, sort_keys=True).encode("utf-8"))
    os.ftruncate(fd, keep)
    os.fsync(fd)
    _LOG.warning(
        "boundary contact schedule log %s: an incomplete last line (%d bytes, never "
        "applied) was moved to %s before appending", path, len(fragment), sidecar.name,
    )


def connection_identity(plan) -> dict:
    """The identity a boundary scan is bound to.

    Sharing across a Run boundary is only offered when the following Run's
    identity matches the identity the preceding Run's post-scan was recorded
    under -- see module docstring for the MVP scope of this binding.
    """

    design = plan.design or {}
    return {
        "hypothesis_name": plan.hypothesis_name,
        "config_fingerprint": design.get("config_fingerprint"),
        "input_type": design.get("input_type"),
        "scientific_purpose": str(design.get("scientific_purpose") or "").upper(),
    }


def reversal_pair_context(plan) -> dict:
    """Best-effort reversal-pair identity for the recovery record.

    Read-only lookup of whatever the frozen allocation already carries
    (``eeg.acquisition.attempts``/``frozen_allocation`` snapshot) -- this
    module does not compute or invent pairing, only cites it.
    """

    design = plan.design or {}
    frozen_allocation = design.get("frozen_allocation") or {}
    if not isinstance(frozen_allocation, dict):
        frozen_allocation = {}
    return {
        "reversal_pair_id": frozen_allocation.get("reversal_pair_id"),
        "run_slot_id": frozen_allocation.get("run_slot_id"),
    }


def record_post_scan(
    base_dir: Path,
    *,
    run_id: str,
    connection: dict,
    summary: dict,
    post_role_verdict: dict,
    attempt_id: Optional[str] = None,
) -> dict:
    """Store this Run's post-scan as the pending shared boundary scan.

    Called only when the post-role verdict passed (or was purpose-bypassed)
    -- a failing post-role scan goes through :func:`invalidate` and
    :func:`record_block` instead, never through here.

    ``attempt_id``: the closing attempt's ``attempt_id`` (``eeg.research_provenance``
    form, e.g. ``attempt_01``), recorded alongside ``produced_by_run_id``
    so a later caller -- after SD ingest, possibly working from a different
    in-memory attempt object for what is logically the same Run -- can look
    up "the post-scan this specific attempt_id produced" precisely, not
    only by ``run_id``. Optional and best-effort: a caller that has no
    attempt identity available (a synthetic/non-attempt-backed Run) records
    ``None``, and every reader of this field must treat that as "unknown",
    never as a mismatch.
    """

    state = _load(base_dir)
    record = {
        "scan_id": f"{run_id}-post-{int(time.time() * 1000)}",
        "produced_by_run_id": run_id,
        "produced_by_attempt_id": str(attempt_id) if attempt_id else None,
        "connection": connection,
        "summary": summary,
        "roles": {
            "post": {
                "run_id": run_id,
                "rule": "postflight_policy",
                "verdict": post_role_verdict,
            },
            "pre": None,
        },
        "recorded_at": time.time(),
    }
    state["pending"] = record
    state.setdefault("history", []).append(record["scan_id"])
    state.setdefault("post_scans", {})[
        _scan_key(run_id, attempt_id, (connection or {}).get("scientific_purpose"))
    ] = record
    _save(base_dir, state)
    return record


def pending_shared_scan(base_dir: Path, *, connection: dict) -> Optional[dict]:
    """The pending shared boundary scan for ``connection``, or ``None``.

    ``None`` covers every case that forces a fresh scan: nothing pending yet
    (Run 1's pre-scan, or sharing already consumed/invalidated), or a
    connection-identity mismatch.
    """

    pending = _cached_state(base_dir).get("pending")
    if not isinstance(pending, dict):
        return None
    if pending.get("connection") != connection:
        return None
    if not pending_scan_method_qualifies(pending):
        # fix round: a legacy-method or scan never feeds the
        # next Run's pre role; the caller takes the fresh-measurement path.
        return None
    return _json_copy(pending)


def pending_scan_method_qualifies(pending: dict | None) -> bool:
    """Whether a pending shared scan's summary is of a qualifying impedance
    method (``eeg.impedance_methods.stored_method_qualifies``)."""

    from eeg.impedance_methods import stored_method_qualifies

    return stored_method_qualifies(((pending or {}).get("summary")) or {})


def consume_as_pre_scan(
    base_dir: Path,
    *,
    run_id: str,
    connection: dict,
    pre_role_verdict: dict,
) -> dict:
    """Bind the pending shared scan's pre-role for ``run_id`` and retire it.

    Both roles are now recorded on the one immutable scan; it is retired
    from ``pending`` (a scan is shared across exactly one boundary, never
    reused a second time) but kept in ``history``.
    """

    state = _load(base_dir)
    pending = state.get("pending")
    if (
        not isinstance(pending, dict)
        or pending.get("connection") != connection
        or not pending_scan_method_qualifies(pending)
    ):
        raise ValueError(
            "no shared boundary scan is pending for this connection -- "
            "caller must take the fresh-measurement path instead"
        )
    pending = dict(pending)
    pending["roles"] = dict(pending["roles"])
    pending["roles"]["pre"] = {
        "run_id": run_id,
        "rule": "preflight_policy_and_within_scan_ratio",
        "verdict": pre_role_verdict,
    }
    state["pending"] = None
    state.setdefault("history", []).append(f"{pending['scan_id']}-consumed-by-{run_id}")
    key = _scan_key(
        str(pending.get("produced_by_run_id") or ""),
        pending.get("produced_by_attempt_id"),
        (pending.get("connection") or {}).get("scientific_purpose"),
    )
    if key in (state.get("post_scans") or {}):
        state["post_scans"][key] = pending
    _save(base_dir, state)
    return pending


def invalidate(base_dir: Path, *, reason: str) -> None:
    """End dual-role sharing for whatever scan is currently pending.

    ``reason`` must be one of :data:`INVALIDATION_EVENTS` (pause
    reconnect, gel/electrode change, failed scan, abort, retry). The next
    Run's pre-phase check finds nothing pending and takes the fresh-
    measurement path.
    """

    if reason not in INVALIDATION_EVENTS:
        raise ValueError(f"unknown boundary-sharing invalidation reason {reason!r}")
    state = _load(base_dir)
    pending = state.get("pending")
    if isinstance(pending, dict):
        state.setdefault("history", []).append(
            {"invalidated_scan_id": pending.get("scan_id"), "reason": reason, "at": time.time()}
        )
    state["pending"] = None
    _save(base_dir, state)


# ------------------------------------------------ the words for a contact block
#: D-158 (one Resume): the remedy of a contact failure, in every operator-visible text and as
#: the pair-recovery action label. A not-valid end-of-Run check keeps "Repeat the pair".
CONTACT_REMEDY_TEXT = "Re-gel the named electrode and press Resume"


def failed_electrodes(block: dict) -> list[dict]:
    """The failed-electrode message parts kept on the page: channel, value, rule."""

    values = block.get("values") or {}
    return [
        {"channel": channel, "value": values.get(channel), "rule": block.get("rule")}
        for channel in (block.get("channels") or [])
    ]


def failed_electrodes_text(block: dict) -> str:
    """The failed electrodes in words: "CH03 812.0 (rule postflight_policy)", comma separated."""

    parts = []
    for item in failed_electrodes(block or {}):
        value = item.get("value")
        parts.append(
            f"{item.get('channel')}"
            + (f" {value}" if value is not None else "")
            + f" (rule {item.get('rule')})"
        )
    return ", ".join(parts) or f"channels {(block or {}).get('channels')}, rule {(block or {}).get('rule')}"


def record_block(
    base_dir: Path,
    *,
    run_id: str,
    channels: list,
    values: dict,
    rule: str,
    next_action: str,
    reversal_pair: Optional[dict] = None,
    attempt_id: Optional[str] = None,
    pair_generation: Optional[int] = None,
    scientific_purpose: Optional[str] = None,
    campaign_id: Optional[str] = None,
    diagnosis: Optional[str] = None,
    kind: Optional[str] = None,
) -> dict:
    """Record a durable boundary-contact block after a failed post-role scan.

    ``kind``: ``None`` for a contact failure (the ordinary block)
    ``"post_scan_not_valid"`` when the end-of-Run contact check was not valid (a
    board fault, ``eeg.protocol_execution.post_scan_not_valid``). Every reader of
    the block's text branches on it; the pair-repeat path is the same.

    ``campaign_id``: the one-press campaign that was running when
    the block was recorded, or ``None`` outside a campaign. A block with no
    campaign id (legacy, or a plain Run) belongs to NO open campaign, so a
    campaign's End/Start archives it rather than letting it pause a new one.

    ``attempt_id``/``pair_generation``  the
    blocked attempt's identity. ``run_id`` alone is shared by every attempt
    and pair generation of a slot, so it cannot tell the failed attempt from
    its correctly repeated replacement. Both are optional (legacy callers,
    synthetic Runs); an entry without ``attempt_id`` is treated as applying
    to EVERY attempt of that ``run_id`` (fail closed).

    OF-08/J2: "no epoch of the next Run is retained until the operator has
    re-gelled/reseated and a fresh scan passes." This block is checked by
    the very next Run's pre-phase (``ProtocolConductor._run_automatic_
    impedance``) before any measurement or epoch-producing work happens, and
    never cleared by a Run's own pre-check happening to pass on an unrelated
    metric (the exact gap OF-08 names: "a post-only drift failure could be
    known now even if the next absolute pre-check passes"). D-158 replaces
    OF-08/FR-01's "only a separate fresh passing scan clears it": the
    operator's one Resume after re-gel/reseat supersedes the pair and clears
    it (:func:`clear_block_at_resume`), and the repeated odd Run's own fresh
    start scan is the gate. An automatic retry never clears it. The older
    measured-recovery clear (:func:`resolve_block_with_scan`) remains for the
    old engine's route.
    """

    state = _load(base_dir)
    block = {
        "blocked_after_run_id": run_id,
        "blocked_after_attempt_id": str(attempt_id) if attempt_id else None,
        "pair_generation": pair_generation,
        "scientific_purpose": str(scientific_purpose).upper() if scientific_purpose else None,
        "campaign_id": str(campaign_id) if campaign_id else None,
        "channels": list(channels),
        "values": dict(values),
        "rule": rule,
        # Likely cause (e.g. a dead board); not a rule, never read by one.
        "diagnosis": str(diagnosis) if diagnosis else None,
        "next_action": next_action,
        "reversal_pair": dict(reversal_pair) if reversal_pair else None,
        "kind": str(kind) if kind else None,
        "recorded_at": time.time(),
    }
    state["block"] = block
    _save(base_dir, state)
    return block


def active_block(base_dir: Path) -> Optional[dict]:
    """The currently active boundary-contact block, or ``None``."""

    block = _cached_state(base_dir).get("block")
    return _json_copy(block) if isinstance(block, dict) else None


def archive_block(
    base_dir: Path, *, campaign_id: Optional[str], reason: str
) -> Optional[dict]:
    """Move the active block into ``history`` and clear it (nothing is deleted).

    Used when the campaign that owned the block ends (or a new campaign finds
    a block no open campaign owns). Returns the archived block, or ``None``
    when nothing was blocked. The entry keeps the full block.
    """

    state = _load(base_dir)
    block = state.get("block")
    if not isinstance(block, dict):
        return None
    state["block"] = None
    state.setdefault("history", []).append(
        {
            "block_archived": block.get("blocked_after_run_id"),
            "campaign_id": campaign_id,
            "reason": reason,
            "block": dict(block),
            "at": time.time(),
        }
    )
    _save(base_dir, state)
    return block


def resolve_block_with_scan(
    base_dir: Path, *, passed: bool, history_extra: Optional[dict] = None
) -> Optional[dict]:
    """Clear the active block only if the operator's fresh scan passed.

    Returns the cleared block (for the caller's own record-keeping) when
    ``passed`` is true and a block was active; returns the still-active
    block, unchanged, when ``passed`` is false (a second failed recovery
    scan stays blocked); returns ``None`` if nothing was blocked.
    """

    state = _load(base_dir)
    block = state.get("block")
    if not isinstance(block, dict):
        return None
    if not passed:
        return block
    state["block"] = None
    state.setdefault("history", []).append(_resolution_entry(block, history_extra))
    _save(base_dir, state)
    return block


def _resolution_entry(block: dict, history_extra: Optional[dict] = None) -> dict:
    """The history entry of a cleared block (read by :func:`find_block_history_for_run`)."""

    return {
        "block_resolved": block.get("blocked_after_run_id"),
        "block_resolved_attempt_id": block.get("blocked_after_attempt_id"),
        "pair_generation": block.get("pair_generation"),
        "scientific_purpose": block.get("scientific_purpose"),
        "channels": block.get("channels"),
        "rule": block.get("rule"),
        "diagnosis": block.get("diagnosis"),
        "reversal_pair": block.get("reversal_pair"),
        "kind": block.get("kind"),
        "at": time.time(),
        # Provenance only (E2): how the block was cleared, when not by a scan.
        **_json_copy(history_extra or {}),
    }


# ---------------------------------------------------------------------
# D-158 "one Resume" (replaces OF-08/FR-01's separate passing scan). The
# operator's Resume, after re-gel/reseat, supersedes the failed pair generation
# (caller, eeg.pair_recovery.resume_clears_contact_block) and then clears the
# block HERE in one atomic write that also (a) ends any shared boundary scan and
# (b) arms the start-scan gate: the repeated odd Run's own pre-phase must take a
# FRESH hardware scan (no shared scan, no cached Continue record), judged by the
# existing pre-run policy before any condition. The clear is recorded as
# ``resolved_by: "resume_start_scan_gate"`` with ``scan_taken: False``: it is
# never a passing scan, and the blocked Run stays never accepted
# (:func:`find_block_history_for_run` reads this entry like any other).
# Methodology conditions C1-C6 (pm293 section 1, accepted by the PM).
# ---------------------------------------------------------------------
RESUME_START_SCAN_GATE = "resume_start_scan_gate"


def clear_block_at_resume(
    base_dir: Path, *, expected_block: dict, resume_record: Optional[dict] = None
) -> Optional[dict]:
    """Clear ``expected_block`` for the one Resume and arm the start-scan gate.

    One atomic write (:func:`transaction`): the shared scan is invalidated
    (``gel_electrode_change``), the block moves to history with
    ``resolved_by: "resume_start_scan_gate"``, and ``resume_gate`` is set. Returns
    the cleared block; ``None`` when no block is active or the active block is
    not ``expected_block`` (it changed since the caller superseded its pair:
    nothing is cleared).
    """

    with transaction(base_dir):
        state = _load(base_dir)
        block = state.get("block")
        if not isinstance(block, dict) or any(
            block.get(key) != expected_block.get(key)
            for key in ("blocked_after_run_id", "blocked_after_attempt_id", "recorded_at")
        ):
            return None
        record = _json_copy(resume_record or {})
        invalidate(base_dir, reason="gel_electrode_change")
        state = _load(base_dir)
        state["block"] = None
        state.setdefault("history", []).append(
            _resolution_entry(
                block,
                {**record, "resolved_by": RESUME_START_SCAN_GATE, "scan_taken": False},
            )
        )
        state["resume_gate"] = {
            "blocked_after_run_id": block.get("blocked_after_run_id"),
            "blocked_after_attempt_id": block.get("blocked_after_attempt_id"),
            "block_recorded_at": block.get("recorded_at"),
            "block_kind": block.get("kind"),
            "scientific_purpose": block.get("scientific_purpose"),
            "campaign_id": block.get("campaign_id"),
            "resume_pressed_at": record.get("resume_pressed_at"),
            "cleared_at": time.time(),
        }
        _save(base_dir, state)
    return block


def resume_gate_pending(base_dir: Path) -> Optional[dict]:
    """The armed start-scan gate (D-158), or ``None``.

    While armed, the next Run's pre-phase takes a fresh hardware scan and records
    its outcome (:func:`record_resume_gate_scan`); only a passing one disarms it, so
    every retry of the repeated Run after a failed or not-valid start scan is fresh too.
    """

    gate = _cached_state(base_dir).get("resume_gate")
    return _json_copy(gate) if isinstance(gate, dict) else None


def record_resume_gate_scan(
    base_dir: Path,
    *,
    run_id: str,
    passed: bool,
    reason: Optional[str] = None,
    scan_started_at: Optional[float] = None,
) -> None:
    """Record the gate scan's outcome; a pass disarms the gate, a failure keeps it."""

    state = _load(base_dir)
    gate = state.get("resume_gate")
    if not isinstance(gate, dict):
        return
    state.setdefault("history", []).append(
        {
            "resume_gate_scan": run_id,
            "passed": bool(passed),
            "reason": reason,
            "scan_started_at": scan_started_at,
            "resume_pressed_at": gate.get("resume_pressed_at"),
            "blocked_after_run_id": gate.get("blocked_after_run_id"),
            "blocked_after_attempt_id": gate.get("blocked_after_attempt_id"),
            "at": time.time(),
        }
    )
    if passed:
        state["resume_gate"] = None
    _save(base_dir, state)


PAIR_REPEAT_NO_SCAN = "pair_repeat_no_scan"


def clear_block_for_pair_repeat(
    base_dir: Path, *, board_state: Optional[dict] = None
) -> Optional[dict]:
    """Clear the active block for a pair repeat that takes no scan of its own.

    Only a ``kind == "post_scan_not_valid"`` block (a board fault) is cleared this
    way; the repeated odd Run's own start scan is the contact gate. The history
    entry is the same as :func:`resolve_block_with_scan`'s, so the block's Run is
    still never accepted (:func:`find_block_history_for_run`), plus ``resolved_by: "pair_repeat_no_scan"`` and
    ``board_state_at_press`` (the board's state when the press was made, e.g.
    ``recovery_required``), so the record says that no scan was taken. Returns
    the cleared block, or ``None`` when no such block is active.
    """

    block = _cached_state(base_dir).get("block")
    if not isinstance(block, dict) or block.get("kind") != "post_scan_not_valid":
        return None
    return resolve_block_with_scan(
        base_dir,
        passed=True,
        history_extra={
            "resolved_by": PAIR_REPEAT_NO_SCAN,
            "board_state_at_press": dict(board_state or {}),
        },
    )


def find_block_history_for_run(
    base_dir: Path,
    *,
    run_id: str,
    attempt_id: Optional[str] = None,
    scientific_purpose: Optional[str] = None,
) -> Optional[dict]:
    """Whether ``run_id`` (attempt ``attempt_id``) was ever the origin of a block.

    True whether the block is still active or has since been cleared by a
    fresh passing scan (:func:`resolve_block_with_scan`) -- (confirmed by the operator)
    "A Run whose own post-scan failed is never offered for hand acceptance;
    both Runs of the reversal pair are repeated (/OF-08)." Clearing the
    block only unblocks the NEXT Run's pre-phase (module docstring); it does
    not retroactively make this Run's own failed post-scan acceptable.

    Matching  when ``attempt_id`` is given, an entry that
    recorded its own ``attempt_id`` matches only that attempt, so the
    correctly repeated replacement attempt of the same ``run_id`` is not
    refused. An entry with no recorded ``attempt_id`` (legacy) fails CLOSED:
    it applies to every attempt of the run. ``attempt_id=None`` (caller has
    no attempt identity) matches any entry for the run, as before.

    Returns a dict with at least ``blocked_after_run_id`` and
    ``reversal_pair`` (so a caller can name the pair that must be repeated),
    reconstructed from the resolved-history entry when the block has since
    been cleared; returns ``None`` if there is no applicable entry.

    ``scientific_purpose`` (final review M-2) when given, an entry that
    recorded a different purpose does not apply (a TECHNICAL_VALIDATION
    ``run_001/attempt_01`` block never refuses a Main ``run_001/attempt_01``).
    An entry with no recorded purpose (legacy) fails closed, as for attempt_id.
    """

    def _purpose_applies(recorded) -> bool:
        if not scientific_purpose or not recorded:
            return True
        return str(recorded).upper() == str(scientific_purpose).upper()

    def _applies(recorded_attempt) -> bool:
        if not attempt_id or not recorded_attempt:
            return True
        return str(recorded_attempt) == str(attempt_id)

    state = _cached_state(base_dir)
    block = state.get("block")
    if (
        isinstance(block, dict)
        and str(block.get("blocked_after_run_id") or "") == run_id
        and _applies(block.get("blocked_after_attempt_id"))
        and _purpose_applies(block.get("scientific_purpose"))
    ):
        return _json_copy(block)
    for entry in state.get("history", []):
        # A block archived by End/Start (``block_archived``) keeps the full block
        # nested; it enforces the same the rule as a resolved one and fails closed
        # by the same rules.
        archived = entry.get("block") if isinstance(entry, dict) and entry.get("block_archived") is not None else None
        if (
            isinstance(archived, dict)
            and str(archived.get("blocked_after_run_id") or "") == run_id
            and _applies(archived.get("blocked_after_attempt_id"))
            and _purpose_applies(archived.get("scientific_purpose"))
        ):
            return _json_copy(
                {**archived, "archived_at": entry.get("at"), "archive_reason": entry.get("reason")}
            )
        if (
            isinstance(entry, dict)
            and str(entry.get("block_resolved") or "") == run_id
            and _applies(entry.get("block_resolved_attempt_id"))
            and _purpose_applies(entry.get("scientific_purpose"))
        ):
            return _json_copy({
                "blocked_after_run_id": run_id,
                "blocked_after_attempt_id": entry.get("block_resolved_attempt_id"),
                "pair_generation": entry.get("pair_generation"),
                "scientific_purpose": entry.get("scientific_purpose"),
                "channels": entry.get("channels"),
                "rule": entry.get("rule"),
                "reversal_pair": entry.get("reversal_pair"),
                "kind": entry.get("kind"),
                "resolved_at": entry.get("at"),
            })
    return None


def post_scan_for_attempt(
    base_dir: Path,
    *,
    run_id: str,
    attempt_id: Optional[str],
    scientific_purpose: Optional[str] = None,
) -> Optional[dict]:
    """The full post-scan record ``(run_id, attempt_id)`` produced, or ``None``.

    Survives the next Run's pre-phase consuming ``pending``
    (the record then carries the consuming Run's pre role), so the morning
    SD-ingest -> acceptance flow finds its own post-scan. A record stored
    without an ``attempt_id`` (synthetic/non-attempt-backed Run) is returned
    as the run-level fallback; a record for a *different* attempt never is.
    """

    scans = _cached_state(base_dir).get("post_scans") or {}
    if not isinstance(scans, dict):
        return None
    record = scans.get(_scan_key(run_id, attempt_id, scientific_purpose))
    if record is None and not scientific_purpose:
        record = scans.get(_scan_key(run_id, attempt_id))
    if record is None:
        record = scans.get(_scan_key(run_id, None, scientific_purpose))
    return _json_copy(record) if isinstance(record, dict) else None


def latest_post_verdict(base_dir: Path) -> Optional[dict]:
    """Public read-only view of the pending scan's post-role verdict."""

    pending = _cached_state(base_dir).get("pending")
    if not isinstance(pending, dict):
        return None
    return _json_copy((pending.get("roles") or {}).get("post", {}).get("verdict"))


def latest_post_scan(base_dir: Path) -> Optional[dict]:
    """Read-only copy of the pending scan record (auto-accept evidence), or ``None``.

    Present only while a passing post-role scan is pending: a failing scan
    goes through :func:`invalidate`/:func:`record_block` and never here.
    """

    pending = _cached_state(base_dir).get("pending")
    return _json_copy(pending) if isinstance(pending, dict) else None


def has_pending_scan(base_dir: Path) -> bool:
    """Whether any shared boundary scan is currently pending."""

    return isinstance(_cached_state(base_dir).get("pending"), dict)


# ---------------------------------------------------------------------
# End-of-Run contact re-check store (Run 6). The re-check itself is
# gone (reset the board, the pair is
# recorded again). These functions remain only for records older code left in the
# ``recheck`` key, which server startup turns into the "post_scan_not_valid"
# block (eeg.protocol_execution.post_scan_not_valid.migrate_waiting_recheck)
# ``active_recheck`` and ``archive_recheck`` (the migration) and
# ``record_recheck_required`` (tests seed a waiting re-check with it). The
# re-check verdict helpers were deleted (software review S1).
# ---------------------------------------------------------------------


def record_recheck_required(base_dir: Path, record: dict) -> dict:
    """Store the end-of-Run contact re-check this Run now waits."""

    state = _load(base_dir)
    value = {**dict(record), "recorded_at": time.time(), "not_valid_rechecks": []}
    state["recheck"] = value
    state.setdefault("history", []).append(
        {"recheck_required": value.get("run_id"), "attempt_id": value.get("attempt_id"),
         "scientific_purpose": value.get("scientific_purpose"), "at": value["recorded_at"]}
    )
    _save(base_dir, state)
    return _json_copy(value)


def active_recheck(base_dir: Path) -> Optional[dict]:
    """The end-of-Run contact re-check still waiting for a verdict, or ``None``."""

    record = _cached_state(base_dir).get("recheck")
    return _json_copy(record) if isinstance(record, dict) else None


def archive_recheck(base_dir: Path, *, campaign_id: Optional[str], reason: str) -> Optional[dict]:
    """Move the active re-check into ``history`` without a verdict (the owning
    campaign ended). Returns the archived record, or ``None``."""

    state = _load(base_dir)
    current = state.get("recheck")
    if not isinstance(current, dict):
        return None
    state["recheck"] = None
    state.setdefault("history", []).append(
        {"recheck_archived": current.get("run_id"), "campaign_id": campaign_id, "reason": reason,
         "recheck": dict(current), "at": time.time()}
    )
    _save(base_dir, state)
    return _json_copy(current)


def _main(argv: Optional[list] = None) -> int:
    """``python -m eeg.protocol_execution.boundary_contact convert|reconvert-after-rollback|status``."""

    import argparse

    parser = argparse.ArgumentParser(prog="python -m eeg.protocol_execution.boundary_contact")
    parser.add_argument("command", choices=("convert", "reconvert-after-rollback", "status"))
    parser.add_argument("--base-dir", required=True, help="the data directory holding the schedule")
    parser.add_argument(
        "--drop-post-conversion-records", action="store_true",
        help="reconvert even though this build recorded changes after the conversion "
             "(they leave the live contact check; they stay in the superseded log)",
    )
    args = parser.parse_args(argv)
    base = Path(args.base_dir)
    if args.command == "status":
        try:
            result = log_status(base)
        except BoundaryContactStateError as exc:
            print(f"REFUSED: {exc}")
            return 2
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0
    from eeg.research_provenance import acquire_backend_instance_lock

    # A write only while no backend server holds the data folder (the lock main.py takes).
    lock = acquire_backend_instance_lock(base)
    if lock is None:
        print(f"REFUSED: a backend server holds {base / '.backend_instance.lock'}; stop it first")
        return 2
    try:
        if args.command == "convert":
            result = convert_legacy_schedule(base)
        else:
            if _state_path(base).exists():
                # Printed whether or not the reconversion goes ahead.
                try:
                    listing = post_conversion_records(base)
                except BoundaryContactStateError as exc:
                    listing = {"unreadable": str(exc)}
                print(json.dumps({"post_conversion_records": listing}, indent=2, sort_keys=True, default=str))
            result = reconvert_after_rollback(
                base, drop_post_conversion_records=args.drop_post_conversion_records
            )
    except BoundaryContactStateError as exc:
        print(f"REFUSED: {exc}")
        return 2
    finally:
        lock.close()
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
