"""Shared, pre-serialised page snapshots for the polled read routes (fix 3, PM pm385/pm389).

Several browser clients poll the same read routes (Preparation, Campaign, the seals
overview, Diagnostics). Before this module each poll built its answer again and FastAPI
encoded the returned dict (``jsonable_encoder`` + ``json.dumps``) ON the event loop, so the
cost grew with the number of open pages and fell on the loop that also runs the stream.

:class:`SharedSnapshot` serves one answer to every client:

* the answer is built off the event loop (the route's own async builder; its file reads
  already run on worker threads) and **encoded to bytes on a worker thread**; the loop only
  hands out the bytes;
* it is keyed on an input revision (``key``: cheap stat calls and in-memory facts, read on
  the loop) plus the process-wide mutation revision (bumped around every non-GET request,
  :class:`MutationRevisionMiddleware`), and is shared for at most ``share_s`` seconds while
  no Run records, so an input this key does not watch shows within that time;
* **while a Run records it is never rebuilt** (``hold_while_recording``): every client gets
  the held bytes, and the body says so (``page_snapshot.recording_hold``, and
  ``inputs_changed`` when the key moved). The one exception is the first read of each Run
  (each Run has its own identity, :func:`recording_phase`): if an input changed since the
  held answer was built (a press before the Run, such as Sign then Start, or the End of the
  Run before it), that read builds once, so the held answer is the state at that Run's
  start. A read after the Run rebuilds once its inputs moved or ``share_s`` passed;
* when the board's SD session is in an **uncertain** state and no Run is active (a stop or
  release the board did not confirm), the page is held too, but it says the state is
  uncertain (not that a Run records), and each finished press lets the next read rebuild
  once;
* each answer carries an ``ETag`` naming this process (a boot nonce) and this snapshot; a
  poll that sends it back gets ``304`` with no body. A page loaded before a restart never
  gets ``304`` from the new process. The ``X-Page-Snapshot`` header says whether anything
  records (``recording=none|run|uncertain``), so the page can clear its held line from any
  fresh answer;
* only the known ``variants`` (for example the three purposes) are kept; any other value is
  answered from a fresh build and leaves nothing behind.

Display only. No gate reads a snapshot: Sign, Arm, Run start, freeze, End and re-arm keep
calling their own checks fresh at the moment of the press (``eeg.pre_run_readiness``,
``ProtocolSigningService.sign``/``currency``). Outside a Run the body bytes are exactly
what the route returned before (same encoder settings as ``JSONResponse``); the
``page_snapshot`` block is added only when the answer is held or its inputs moved.
"""

from __future__ import annotations

import asyncio
import json
import os
import itertools
import threading
import time
import uuid
import weakref
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Collection, Hashable, NamedTuple, Optional

from fastapi.encoders import jsonable_encoder
from starlette.responses import Response

#: The body field added to a held (or input-changed) answer.
SNAPSHOT_FIELD = "page_snapshot"
#: While no Run records, one built answer is shared by every client for at most this long.
NOT_RECORDING_SHARE_S = 1.0
#: The plain sentence a held answer carries; the page shows it beside the held values.
RECORDING_HOLD_MESSAGE = (
    "A Run is recording, so this page shows what was checked before it started. "
    "It is checked again when the Run ends. Every press, such as Sign or Start, still checks live."
)
INPUTS_CHANGED_MESSAGE = (
    "Something this page shows changed while the Run is recording. It is checked again when the "
    "Run ends; until then the values shown may be out of date. Every press still checks live."
)
#: The sentence of a page held because the board's SD recording state is uncertain (no Run is
#: active, but the board did not confirm the SD file stopped or the board was released).
UNCERTAIN_HOLD_MESSAGE = (
    "The board has not confirmed that its SD recording stopped, so this page shows what was "
    "checked earlier. It is checked again after each press and once the board's state is clear. "
    "Every press, such as Sign or Start, still checks live."
)

#: This process, in every ETag: a restarted server never answers 304 to a page loaded before
#: the restart. (The app state's ``backend_boot_identity`` (pid, start time) is not reachable
#: from here and its pid can repeat after a restart; a random nonce per process cannot.)
PROCESS_NONCE = uuid.uuid4().hex[:12]
_INSTANCES = itertools.count(1)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_MUTATION_LOCK = threading.Lock()
_mutation_revision = 0
_mutations_in_flight = 0


def mutation_revision() -> int:
    """The process-wide count of state-changing requests seen (started and finished)."""

    return _mutation_revision


def mutations_in_flight() -> int:
    """How many state-changing requests are running now."""

    return _mutations_in_flight


def bump_mutation_revision() -> int:
    global _mutation_revision
    with _MUTATION_LOCK:
        _mutation_revision += 1
        return _mutation_revision


def begin_mutation() -> int:
    """A press started: the revision moves and the press is counted as running."""

    global _mutation_revision, _mutations_in_flight
    with _MUTATION_LOCK:
        _mutations_in_flight += 1
        _mutation_revision += 1
        return _mutation_revision


def end_mutation() -> int:
    """A press finished (also on error): the revision moves again."""

    global _mutation_revision, _mutations_in_flight
    with _MUTATION_LOCK:
        _mutations_in_flight = max(0, _mutations_in_flight - 1)
        _mutation_revision += 1
        return _mutation_revision


class MutationRevisionMiddleware:
    """Pure ASGI: moves :func:`mutation_revision` when a non-GET HTTP request starts and again
    when it finishes (also on error). While nothing records, a snapshot built before a press
    is therefore not served after it: a snapshot's key is read before its build starts, so a
    build that overlaps a press is stored under the old revision and is rebuilt on the next
    read. While a Run records, a held answer IS served after a press (that is the hold; the
    body says so); only the first read of a new Run, or a finished press while the recording
    state is uncertain, rebuilds."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("method", "GET") in _SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        begin_mutation()
        try:
            await self.app(scope, receive, send)
        finally:
            end_mutation()


def install_mutation_revision(app) -> None:
    """Add :class:`MutationRevisionMiddleware` to ``app`` once (each route module that builds a
    :class:`SharedSnapshot` calls this, so an app made of only that module's routes gets it)."""

    marker = "_page_snapshot_mutation_revision"
    if getattr(app.state, marker, False):
        return
    app.add_middleware(MutationRevisionMiddleware)
    setattr(app.state, marker, True)


def path_identity(path: Any) -> tuple:
    """``(path, size, mtime_ns, inode, ctime_ns)`` of a file or folder, or ``(path, None, ...)``
    when it is absent or unreadable. A folder's identity moves when an entry is added,
    removed or renamed in it (atomic writes rename), not when a file inside is rewritten.
    (``eeg.routes_run_page._record_identity`` is bound to the signature record attribute and
    ``boundary_contact._file_identity`` is private and takes a stat result, hence this one.)"""

    try:
        info = os.stat(path)
    except (OSError, TypeError, ValueError):
        return (str(path), None, None, None, None)
    return (str(path), info.st_size, info.st_mtime_ns, info.st_ino, info.st_ctime_ns)


def encode_json(content: Any) -> bytes:
    """Exactly the bytes FastAPI sends for a returned ``content``: ``jsonable_encoder`` then
    ``JSONResponse.render``'s ``json.dumps`` settings. Run on a worker thread."""

    return json.dumps(
        jsonable_encoder(content),
        ensure_ascii=False,
        allow_nan=False,
        indent=None,
        separators=(",", ":"),
    ).encode("utf-8")


class RecordingPhase(NamedTuple):
    """What holds the page: ``kind`` is ``"run"`` (a Run records) or ``"uncertain"`` (the
    board's SD session is in a state that cannot be proved stopped, and no Run is active);
    ``identity`` tells one Run (or one uncertain session) from the next."""

    kind: str
    identity: Hashable = None


#: SD session states of a Run's own, confirmed SD recording (``eeg.board``).
_SD_RECORDING_STATES = frozenset({"acknowledged_open"})


def recording_phase(state) -> Optional[RecordingPhase]:
    """``None`` when nothing records, else a :class:`RecordingPhase`. Whether anything records
    is the one existing rule (``vr.quest_control.run_recording_in_progress``: the active Run,
    the conductor, or an SD session in any state but a known not-recording one); this only
    names which kind it is and which Run. Read on the loop (attributes only). A state that
    cannot be read is ``uncertain`` (held, said so, and a press catches up)."""

    from vr.quest_control import run_recording_in_progress

    if not run_recording_in_progress(state):
        return None
    try:
        run = getattr(getattr(state, "protocols", None), "active_run", None)
        if run is not None:
            return RecordingPhase("run", ("run", getattr(run, "run_id", None), getattr(run, "started_at", None)))
        conductor = getattr(state, "protocol_conductor", None)
        if conductor is not None and conductor.is_running():
            # The conductor's task is new for every Run it conducts.
            return RecordingPhase("run", ("conductor", id(getattr(conductor, "_task", None))))
        session = getattr(getattr(state, "bfm", None), "physical_sd_session", None)
        session = session if isinstance(session, dict) else {}
        open_state = str(session.get("open_state") or "")
        identity = ("sd", open_state, session.get("connection_identity"),
                    session.get("acknowledged_filename") or session.get("expected_filename"))
        if open_state in _SD_RECORDING_STATES:
            return RecordingPhase("run", identity)
        return RecordingPhase("uncertain", identity)
    except Exception:  # noqa: BLE001 -- unreadable: held and said so (fail closed)
        return RecordingPhase("uncertain", None)


def recording_now(state) -> bool:
    """Is anything recording right now (:func:`recording_phase` is not ``None``)?"""

    return recording_phase(state) is not None


def _as_phase(value) -> Optional[RecordingPhase]:
    """A ``recording()`` answer as a phase: a bare ``True`` is a Run of unknown identity."""

    if isinstance(value, RecordingPhase):
        return value
    return RecordingPhase("run", None) if value else None


@dataclass(frozen=True)
class _Entry:
    key: Hashable
    status_code: int
    body: bytes
    is_object: bool
    seq: int
    built_at: str
    built_mono: float
    revision: int = 0  # the mutation revision read with the key


class _Unknown:
    """A key that could not be read: equal to nothing, so the answer is rebuilt (fail closed)."""

    __slots__ = ()

    def __eq__(self, other) -> bool:  # pragma: no cover - trivial
        return False

    def __hash__(self) -> int:  # pragma: no cover - trivial
        return id(self)


Builder = Callable[[Hashable], Awaitable[tuple[int, Any]]]


class SharedSnapshot:
    """One shared, pre-serialised answer per ``variant`` (for example a purpose).

    ``build(variant)`` is an async callable returning ``(status_code, content)``; it must
    do its own file reads off the loop (as the routes already do). ``key(variant)`` returns a
    hashable input revision; it runs ON the loop, so it may only stat files and read
    attributes. ``recording()`` returns :func:`recording_phase` (or a bool) on the loop.
    ``variants`` are the only variants kept (default: only ``None``); any other variant is
    answered from a fresh build and kept nowhere."""

    def __init__(
        self,
        name: str,
        build: Builder,
        *,
        key: Optional[Callable[[Hashable], Hashable]] = None,
        recording: Optional[Callable[[], bool]] = None,
        share_s: float = NOT_RECORDING_SHARE_S,
        hold_while_recording: bool = True,
        clock: Callable[[], float] = time.monotonic,
        variants: Collection[Hashable] = (None,),
    ) -> None:
        self.name = name
        self._build = build
        self._key = key
        self._recording = recording
        self.variants = frozenset(variants)
        self._tag = f"{PROCESS_NONCE}.{next(_INSTANCES)}"
        self.share_s = float(share_s)
        self.hold_while_recording = bool(hold_while_recording)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[Hashable, _Entry] = {}
        self._inflight: dict[tuple, tuple[Any, asyncio.Future]] = {}
        self._held_periods: dict = {}  # variant -> the recording period (kind, Run identity) last read
        self._seq = 0
        self.builds = 0  # how many answers were built (tests and diagnostics)
        _ALL.add(self)

    # ------------------------------------------------------------------ keys

    def current_key(self, variant: Hashable = None) -> Hashable:
        try:
            own = self._key(variant) if self._key is not None else None
        except Exception:  # noqa: BLE001 -- an unreadable input is a change (fail closed)
            return _Unknown()
        return (mutation_revision(), own)

    def _held_key_changed(self, entry: _Entry, key: Hashable) -> bool:
        """While held, only this snapshot's own inputs count as a change (a marker press
        during the Run bumps the mutation revision but changes nothing this page shows)."""

        if isinstance(key, _Unknown) or isinstance(entry.key, _Unknown):
            return True
        return key[1] != entry.key[1]

    def _phase(self) -> Optional[RecordingPhase]:
        if self._recording is None:
            return None
        try:
            return _as_phase(self._recording())
        except Exception:  # noqa: BLE001 -- unreadable: hold (fail closed, and said so)
            return RecordingPhase("uncertain", None)

    def invalidate(self, variant: Hashable = None, *, all_variants: bool = False) -> None:
        with self._lock:
            if all_variants:
                self._entries.clear()
                self._held_periods.clear()
            else:
                self._entries.pop(variant, None)
                self._held_periods.pop(variant, None)

    # ------------------------------------------------------------------ build

    async def _run_build(self, variant: Hashable, key: Hashable, seq: int, revision: int) -> _Entry:
        status_code, content = await self._build(variant)
        body = await asyncio.to_thread(encode_json, content)
        entry = _Entry(
            key=key,
            status_code=int(status_code),
            body=body,
            is_object=isinstance(content, dict) and body[:1] == b"{",
            seq=seq,
            built_at=datetime.now(timezone.utc).isoformat(),
            built_mono=self._clock(),
            revision=revision,
        )
        with self._lock:
            self.builds += 1
            current = self._entries.get(variant)
            # A build that started later wins (its key was read later).
            if current is None or current.seq < seq:
                self._entries[variant] = entry
        return entry

    async def _shared_build(self, variant: Hashable, key: Hashable, revision: int) -> _Entry:
        loop = asyncio.get_running_loop()
        flight = (variant, key) if not isinstance(key, _Unknown) else (variant, id(key))
        with self._lock:
            found = self._inflight.get(flight)
            if found is not None and (found[0] is not loop or found[1].done()):
                found = None
            if found is None:
                self._seq += 1
                task = loop.create_task(self._run_build(variant, key, self._seq, revision))
                self._inflight[flight] = (loop, task)

                def _release(done, flight=flight, task=task) -> None:
                    with self._lock:
                        held = self._inflight.get(flight)
                        if held is not None and held[1] is task:
                            del self._inflight[flight]
                    if not done.cancelled():
                        done.exception()  # retrieved: a failure is raised to the awaiting polls

                task.add_done_callback(_release)
                found = (loop, task)
        # shield: one closed page never cancels the build other polls share.
        return await asyncio.shield(found[1])

    async def resolve(self, variant: Hashable = None) -> tuple[_Entry, bool, bool, Optional[RecordingPhase]]:
        """``(entry, held, inputs_changed, phase)``."""

        revision = mutation_revision()
        key = self.current_key(variant)
        phase = self._phase()
        holding = phase if self.hold_while_recording else None
        with self._lock:
            entry = self._entries.get(variant)
            # The first read of each recording period (each Run has its own identity): a
            # change made before it (Sign then Start, or the End of the Run before, with no
            # read in between) is caught up with once, so the held answer is the state at
            # this Run's start, never an older one.
            period = tuple(holding) if holding is not None else None
            first_of_period = holding is not None and self._held_periods.get(variant) != period
            if holding is not None:
                self._held_periods[variant] = period
            else:
                self._held_periods.pop(variant, None)
        if entry is not None:
            if holding is not None:
                catch_up = first_of_period and key != entry.key
                # Uncertain SD state (no Run active): a finished press catches up once.
                # Never during a real Run.
                if holding.kind == "uncertain" and revision != entry.revision and mutations_in_flight() == 0:
                    catch_up = True
                if not catch_up:
                    return entry, True, self._held_key_changed(entry, key), holding
            elif key == entry.key and self._clock() - entry.built_mono < self.share_s:
                return entry, False, False, phase
        return await self._shared_build(variant, key, revision), False, False, phase

    # ------------------------------------------------------------------ serve

    def _etag(self, entry: _Entry, held: bool, changed: bool, phase: Optional[RecordingPhase] = None) -> str:
        kind = (phase.kind[:1] if phase is not None else "n") if held else "-"
        return f'"{self.name}-{self._tag}-{entry.seq}-{int(held)}{int(changed)}{kind}"'

    def _body(self, entry: _Entry, held: bool, changed: bool, phase: Optional[RecordingPhase] = None) -> bytes:
        if not (held or changed) or not entry.is_object:
            return entry.body
        uncertain = phase is not None and phase.kind == "uncertain"
        if uncertain:
            message = UNCERTAIN_HOLD_MESSAGE
        else:
            message = INPUTS_CHANGED_MESSAGE if changed else RECORDING_HOLD_MESSAGE
        block = json.dumps(
            {
                "revision": entry.seq,
                "built_at": entry.built_at,
                "recording_hold": held,
                "inputs_changed": changed,
                "recording_state": phase.kind if phase is not None else "run",
                "message": message,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        rest = entry.body[1:]
        joiner = b"" if rest == b"}" else b","
        return b'{"' + SNAPSHOT_FIELD.encode() + b'":' + block + joiner + rest

    def _header(self, held: bool, phase: Optional[RecordingPhase]) -> str:
        text = f"{self.name}; held={int(held)}"
        if self._recording is not None:
            text += f"; recording={phase.kind if phase is not None else 'none'}"
        return text

    async def _respond_unkept(self, variant: Hashable) -> Response:
        """A variant this snapshot does not keep: built fresh, as the route did before."""

        status_code, content = await self._build(variant)
        body = await asyncio.to_thread(encode_json, content)
        return Response(content=body, status_code=int(status_code), media_type="application/json",
                        headers={"Cache-Control": "no-store", "X-Page-Snapshot": f"{self.name}; held=0; kept=0"})

    async def respond(self, request=None, variant: Hashable = None) -> Response:
        if variant not in self.variants:
            return await self._respond_unkept(variant)
        entry, held, changed, phase = await self.resolve(variant)
        etag = self._etag(entry, held, changed, phase)
        headers = {"ETag": etag, "Cache-Control": "no-cache", "X-Page-Snapshot": self._header(held, phase)}
        if request is not None and etag in _if_none_match(request) and 200 <= entry.status_code < 300:
            return Response(status_code=304, headers=headers)
        return Response(
            content=self._body(entry, held, changed, phase),
            status_code=entry.status_code,
            media_type="application/json",
            headers=headers,
        )


_ALL: "weakref.WeakSet[SharedSnapshot]" = weakref.WeakSet()


def reset_all() -> None:
    """Forget every held answer of every snapshot (each test starts empty; the live server
    never calls this)."""

    for snapshot in list(_ALL):
        snapshot.invalidate(all_variants=True)


def _if_none_match(request) -> set[str]:
    raw = request.headers.get("if-none-match") if request is not None else None
    if not raw:
        return set()
    return {part.strip().removeprefix("W/") for part in raw.split(",") if part.strip()}


__all__ = [
    "INPUTS_CHANGED_MESSAGE",
    "MutationRevisionMiddleware",
    "NOT_RECORDING_SHARE_S",
    "RECORDING_HOLD_MESSAGE",
    "SNAPSHOT_FIELD",
    "SharedSnapshot",
    "bump_mutation_revision",
    "encode_json",
    "install_mutation_revision",
    "mutation_revision",
    "path_identity",
    "recording_now",
    "reset_all",
]
