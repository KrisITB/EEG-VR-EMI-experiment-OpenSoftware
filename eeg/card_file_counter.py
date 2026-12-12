"""Prediction of the coming card file names, for a WARNING ONLY before recordings (PM pm406 item 2).

Cyton firmware v3.1.2 (``OpenBCI_Cyton_Library`` tag v3.1.2, ``SD_Card_Stuff.ino``; ledger T-101)
keeps the SD file counter in EEPROM: two hex digits, plus 1 every time an SD file is opened,
after ``FF`` the next name is ``OBCI_01`` (``00`` is never used). Before it writes, the board
deletes an existing card file of the same name. The software learns the name only from the
board's reply, after the file is opened (``eeg.board``, per connection); by then an old file of
that name is already gone.

This module predicts the next names from the last name the board reported, and looks ahead over
the card files the next collection (planned Runs plus a stated margin for re-records and retries)
and Preparation (its two recordings) will open. It warns when any of those names was used before
or when the counter restarts at OBCI_01 during the collection; strongly when an earlier card file
of such a name was never imported (the only copy may be on the card). It is a PREDICTION
(:func:`prediction_caveat` says when it is wrong).

Display only. Nothing here is read by a gate, a Start door, QC, a signature or a record writer;
it writes nothing. Whether a warning may ever block a Run is the human researcher's call.

Where the names come from (read only):

* every Run folder of the SD drop-folder matcher (:func:`eeg.protocols.sd_dropzone.run_record_paths`,
  one definition): Main and technical-validation attempts, and the flat layout the 25-second
  timing check and the 10-minute recording use; plus attempt folders that keep only their
  consolidated SD record (the Main test root's seeded copies). The name counts when the board itself reported
  it: the ``sd_session_record`` / :func:`board_acknowledged_filename` authority, or, for a start
  that failed after the board opened its file, the board's own SD-open reply in the record
  (``sd_card.response``) parsed with :func:`eeg.cyton_command_response.parse_sd_open_response`
  (counting only). An emulator's name never counts. ``run_card_filename`` is not used because it
  takes the SD-close name without that authority (an emulator's name would pass) and never reads
  a failed start's reply; ``campaign_attempt_table.attempt_sd_file`` is not used because it
  falls back to the imported file's name, which is not the board's report;
* in a real-mode server, also the Main test root's Run folders (recordings made in Main test
  mode use the same board and card). A record copied into the test root without its card file
  (not stamped ``main_test_mode``) counts with its import status "not known here", so a test-mode
  server never calls such a file "never imported" when the real store imported it;
* the timing workflow stores' saved card name (``expected_sd_filename``) when the workflow ran on
  the real board and its Run folder is not on disk (Main test mode seeds workflow records without
  their recordings);
* the name the board acknowledged last in this server process (in memory).
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Hashable, Iterable, Optional, Sequence

from eeg.acquisition.run_artifacts import sd_source_kind_of
from eeg.campaign_attempt_table import SD_RECORD_RELATIVE, STATE_FILENAME, _epoch
from eeg.cyton_command_response import NATIVE_OK, parse_sd_open_response
from eeg.page_snapshot import path_identity
from eeg.protocols.sd_session_record import (
    FILENAME_AUTHORITY_BOARD_ACK,
    FILENAME_AUTHORITY_EMULATOR,
    board_acknowledged_filename,
)

#: The firmware's counter: two hex digits; 00 is never written (after FF comes 01).
FIRST_COUNTER = 0x01
LAST_COUNTER = 0xFF
PHYSICAL_SD_KIND = "physical_openbci_cyton_daisy"
_CARD_NAME_RE = re.compile(r"^OBCI_([0-9A-F]{2})\.TXT$", re.IGNORECASE)

#: Card files one Preparation opens (from the code): the 25-second timing check (step 3b,
#: ``CytonDaisyTimingCollector``) and the 10-minute clock-timing information recording
#: (``ClockTimingInformationCollector``). The quality-limits recording opens none.
PREPARATION_CARD_FILES = 2
#: Display only, not a QC rule: the look-ahead adds this share of the planned Runs (rounded up)
#: for re-records, aborted attempts and automatic retries.
RETRY_MARGIN_SHARE = 0.5
#: Campaign states with Runs still to record (``campaign_state.json``).
ACTIVE_CAMPAIGN_STATES = frozenset({"running", "paused", "stopping", "pausing"})
MAX_LISTED = 5

LEVEL_NONE = "none"
LEVEL_INFO = "info"
LEVEL_WARNING = "warning"
LEVEL_STRONG = "strong_warning"
_LEVEL_ORDER = (LEVEL_NONE, LEVEL_INFO, LEVEL_WARNING, LEVEL_STRONG)


def prediction_caveat(*, test_mode: bool = False) -> str:
    seen = (
        "Recordings made by the server in normal (not test) mode are not seen in Main test mode."
        if test_mode else
        "Recordings made in Main test mode are counted."
    )
    return (
        "This is a prediction from the records this software keeps. It is wrong if the card or the "
        "board was used outside this software, or after the board or the card was replaced. Card "
        f"files opened by the Diagnostics SD captures are not counted. {seen}"
    )


PREDICTION_CAVEAT = prediction_caveat()


def parse_card_counter(name: Any) -> Optional[int]:
    """``OBCI_XX.TXT`` (hex, any case) -> the counter ``0xXX``; anything else -> ``None``."""

    if not isinstance(name, str):
        return None
    match = _CARD_NAME_RE.match(name.strip())
    return int(match.group(1), 16) if match else None


def card_file_name(counter: int) -> str:
    return f"OBCI_{int(counter):02X}.TXT"


def next_card_counter(counter: int) -> int:
    """The counter the board writes on its next SD open: +1; after FF (and from 00) it is 01."""

    counter = int(counter)
    return counter + 1 if FIRST_COUNTER <= counter < LAST_COUNTER else FIRST_COUNTER


def names_left_before_restart(counter: int) -> int:
    """How many SD opens after ``counter`` still get a new name before the counter restarts at 01
    (the next name included). 0 when ``counter`` is FF: the next open writes OBCI_01."""

    return max(0, LAST_COUNTER - int(counter))


def retry_margin(planned_runs: int) -> int:
    return int(math.ceil(max(0, int(planned_runs)) * RETRY_MARGIN_SHARE))


@dataclass(frozen=True)
class CardFileUse:
    """One card file name the board reported for one recording. ``imported``: True attached to
    its recording, False not attached, None not known here (a record copied into the Main test
    root without its card file)."""

    name: str
    started_at: Optional[str]
    imported: Optional[bool]
    where: str
    #: A start that sent the SD-open command but has no reply naming a file (``open_state``
    #: ``open_invoked_outcome_uncertain``, or ``sd_open_command_invoked`` with no name): the board
    #: may have opened one more file. ``name`` is "" then (eeg-review N4).
    uncertain: bool = False


def _when(value: Optional[str]) -> str:
    epoch = _epoch(value)
    if epoch is None:
        return "at an unrecorded time"
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def merge_uses(uses: Iterable[CardFileUse]) -> list[CardFileUse]:
    """One use per (name, start time): the same recording read from two places (the Main test
    root's copy of a record, a workflow store) counts once; imported if any copy says so, not
    imported if any copy says so, else unknown."""

    merged: dict[tuple, CardFileUse] = {}
    for use in uses:
        key = (use.name, _epoch(use.started_at) if use.started_at else use.where)
        held = merged.get(key)
        if held is None:
            merged[key] = use
            continue
        flags = {held.imported, use.imported}
        imported = True if True in flags else (False if False in flags else None)
        merged[key] = replace(held, imported=imported)
    return list(merged.values())


def _latest_use(uses: Sequence[CardFileUse], counter: int) -> Optional[CardFileUse]:
    """The most recent earlier use of ``counter``'s name (the file of that name on the card now);
    undated uses are the oldest."""

    same = [u for u in uses if parse_card_counter(u.name) == counter]
    return max(same, key=lambda u: _epoch(u.started_at) or float("-inf")) if same else None


def _use_view(use: CardFileUse) -> dict:
    return {"name": use.name, "started_at": use.started_at, "imported": use.imported, "where": use.where}


def _imported_words(use: CardFileUse) -> str:
    if use.imported is True:
        return "imported"
    if use.imported is False:
        return "NEVER IMPORTED"
    return "import not known here"


def _look_ahead(uses: Sequence[CardFileUse], last_counter: int, opens: int) -> tuple[list[str], list[dict]]:
    names: list[str] = []
    collisions: list[dict] = []
    counter = last_counter
    seen: set[int] = set()
    for _ in range(max(0, int(opens))):
        counter = next_card_counter(counter)
        if counter in seen:
            break
        seen.add(counter)
        name = card_file_name(counter)
        names.append(name)
        previous = _latest_use(uses, counter)
        if previous is not None:
            collisions.append({"name": name, "previous_use": _use_view(previous)})
    return names, collisions


def _collision_level(collisions: list[dict], wraps: bool) -> str:
    if any(c["previous_use"]["imported"] is False for c in collisions):
        return LEVEL_STRONG
    if collisions or wraps:
        return LEVEL_WARNING
    return LEVEL_INFO


def _collision_words(collisions: list[dict]) -> str:
    listed = ", ".join(
        f"{c['name']} ({c['previous_use']['where']}, {_when(c['previous_use']['started_at'])}, "
        f"{_imported_words(CardFileUse(**c['previous_use']))})"
        for c in collisions[:MAX_LISTED]
    )
    more = f", and {len(collisions) - MAX_LISTED} more" if len(collisions) > MAX_LISTED else ""
    count = len(collisions)
    never = sum(1 for c in collisions if c["previous_use"]["imported"] is False)
    text = (
        f"{count} of these names {'were' if count != 1 else 'was'} used before, and the board deletes the "
        f"card file of {'each such name' if count != 1 else 'that name'} when it opens the new one: {listed}{more}."
    )
    if never:
        text += (
            f" {never} of those earlier files {'were' if never != 1 else 'was'} NEVER IMPORTED: the "
            f"card may hold the only {'copies' if never != 1 else 'copy'}. Copy "
            f"{'them' if never != 1 else 'it'} off the card before starting."
        )
    return text


def _block(level: str, text: str, **fields) -> dict:
    return {"level": level, "text": text, **fields}


def predict(
    uses: Iterable[CardFileUse],
    *,
    planned_runs: Optional[int] = None,
    planned_source: str = "",
    preparation_files: int = PREPARATION_CARD_FILES,
    caveat: str = PREDICTION_CAVEAT,
) -> dict:
    """The display blocks. ``start`` is shown beside Start (the next collection: ``planned_runs``
    plus :func:`retry_margin`), ``preparation`` on Preparation step 3b. Pure."""

    uses = list(uses)
    named = merge_uses(u for u in uses if not u.uncertain and parse_card_counter(u.name) is not None)
    dated = [u for u in named if _epoch(u.started_at) is not None]
    if not dated:
        text = (
            "Card file names: no stored record names a card file the board reported, so the next "
            f"names cannot be predicted. {caveat}"
        )
        none = _block(LEVEL_NONE, text)
        return {
            "status": "no_history", "level": LEVEL_NONE, "last_name": None, "next_name": None,
            "names_left": None, "previous_use": None, "uncertain_open": None, "text": text,
            "caveat": caveat, "start": none, "preparation": dict(none),
        }
    last = max(dated, key=lambda u: _epoch(u.started_at))
    last_counter = parse_card_counter(last.name)
    next_name = card_file_name(next_card_counter(last_counter))
    left = names_left_before_restart(last_counter)
    previous = _latest_use(named, next_card_counter(last_counter))
    restart = (
        "the board's counter restarts at OBCI_01.TXT on the next recording"
        if left == 0 else
        f"{left} name{'s are' if left != 1 else ' is'} left ({next_name} to OBCI_FF.TXT) before the "
        "board's counter restarts at OBCI_01.TXT"
    )
    base = (
        f"Card file names (prediction): the next recording should write {next_name} (last name the "
        f"board reported: {last.name}, {_when(last.started_at)}); {restart}."
    )
    later = [u for u in uses if u.uncertain and (_epoch(u.started_at) or float("-inf")) > _epoch(last.started_at)]
    uncertain = max(later, key=lambda u: _epoch(u.started_at) or float("-inf")) if later else None
    extra = 1 if uncertain is not None else 0
    uncertain_words = "" if uncertain is None else (
        f"A later start ({uncertain.where}, {_when(uncertain.started_at)}) sent the card-open command "
        "but no reply named a file: the board may have opened one more card file, so each name here "
        f"may be one later (the next recording may write {card_file_name(next_card_counter(next_card_counter(last_counter)))})."
    )

    # Start: the next collection.
    if planned_runs is None:
        start_opens, ahead = 1, "Planned Runs are not known here, so only the next name is checked."
        wraps = margin_wraps = False
    else:
        margin = retry_margin(planned_runs)
        start_opens = max(1, int(planned_runs) + margin)  # Start opens at least one card file
        wraps = int(planned_runs) > left
        margin_wraps = not wraps and start_opens + extra > left
        source = f" ({planned_source})" if planned_source else ""
        ahead = (
            f"Looking ahead over {start_opens} card file{'s' if start_opens != 1 else ''}: {planned_runs} planned "
            f"Run{'s' if planned_runs != 1 else ''}{source} plus {margin} for re-records and retries."
        )
        if wraps:
            ahead += (
                f" The {planned_runs} planned Run{'s need' if planned_runs != 1 else ' needs'} more names than "
                f"the {left} left, so the counter restarts at OBCI_01.TXT during this collection."
            )
        elif margin_wraps:
            ahead += (
                f" The planned Runs fit in the {left} name{'s' if left != 1 else ''} left, but with re-records "
                "and retries they do not: re-records and retries may restart the counter at OBCI_01.TXT "
                "over earlier files."
            )
    start_names, _ = _look_ahead(named, last_counter, start_opens)
    _, start_collisions = _look_ahead(named, last_counter, start_opens + extra)
    start_level = _collision_level(start_collisions, wraps or margin_wraps or bool(extra))
    start_text = " ".join(filter(None, (
        "WARNING:" if start_level in (LEVEL_WARNING, LEVEL_STRONG) else "",
        base, uncertain_words, ahead,
        _collision_words(start_collisions) if start_collisions else "None of these names was used before.",
        caveat,
    )))

    # Preparation: its recordings.
    prep_names, _ = _look_ahead(named, last_counter, preparation_files)
    _, prep_collisions = _look_ahead(named, last_counter, preparation_files + extra)
    prep_level = _collision_level(prep_collisions, bool(extra))
    prep_text = " ".join(filter(None, (
        "WARNING:" if prep_level in (LEVEL_WARNING, LEVEL_STRONG) else "",
        base, uncertain_words,
        f"Preparation makes {preparation_files} card files (the 25-second timing check and the "
        f"10-minute recording): {' and '.join(prep_names)}.",
        _collision_words(prep_collisions) if prep_collisions else "Neither name was used before.",
        caveat,
    )))
    level = max((start_level, prep_level), key=_LEVEL_ORDER.index)
    return {
        "status": "predicted", "level": level, "last_name": last.name, "next_name": next_name,
        "names_left": left, "previous_use": _use_view(previous) if previous else None,
        "uncertain_open": _use_view(uncertain) if uncertain else None,
        "text": start_text, "caveat": caveat,
        "start": _block(start_level, start_text, planned_runs=planned_runs,
                        margin=None if planned_runs is None else retry_margin(planned_runs),
                        opens=start_opens, names=start_names, wraps=wraps, margin_wraps=margin_wraps,
                        collisions=start_collisions),
        "preparation": _block(prep_level, prep_text, opens=preparation_files, names=prep_names,
                              collisions=prep_collisions),
    }


def _status_block(status: str, text: str, caveat: str) -> dict:
    block = _block(LEVEL_NONE, text)
    return {
        "status": status, "level": LEVEL_NONE, "last_name": None, "next_name": None,
        "names_left": None, "previous_use": None, "uncertain_open": None, "text": text,
        "caveat": caveat, "start": block, "preparation": dict(block),
    }


def unavailable_block(reason: str, caveat: str = PREDICTION_CAVEAT) -> dict:
    return _status_block("unavailable", f"Card file names: the next names could not be predicted ({reason}).", caveat)


def reading_block(caveat: str = PREDICTION_CAVEAT) -> dict:
    return _status_block("reading", "Card file names: still reading the stored records; shown on the next refresh.", caveat)


# ------------------------------------------------------------------ stored records


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def board_reply_card_name(reply: Any) -> Optional[str]:
    """The card file name in the board's own SD-open reply text (``sd_card.response``), parsed
    with the start path's own parser. Counting only: it proves the board opened (and named) a
    file, nothing else."""

    if not isinstance(reply, str) or not reply:
        return None
    evidence = {
        "raw_response_bytes": reply.encode("latin-1", "replace"),
        "native_exit_code": NATIVE_OK,
        "response_length_valid": True,
    }
    try:
        return parse_sd_open_response(evidence).get("obci_filename")
    except Exception:  # noqa: BLE001 -- counting only
        return None


#: Beyond the matcher's patterns: an attempt folder that keeps its consolidated SD record but no
#: runtime record (the Main test root seeds attempt records without their recordings).
_SESSION_RECORD_PATTERNS = (
    "experiment1/*/run_*/attempt_*/" + "/".join(SD_RECORD_RELATIVE),
    "experiment1/*/*/run_*/attempt_*/" + "/".join(SD_RECORD_RELATIVE),
)


def _run_folders(data_root: Path) -> list[Path]:
    """The drop-folder matcher's Run folders (one definition, ``run_record_paths``), as folders,
    plus attempt folders found by their consolidated SD record."""

    from eeg.protocols.sd_dropzone import run_record_paths  # lazy: the matcher imports a lot

    folders = set()
    for record in run_record_paths(data_root):
        folders.add(record.parents[2] if record.name == "protocol_runtime.json" else record.parent)
    for pattern in _SESSION_RECORD_PATTERNS:
        folders.update(record.parents[1] for record in data_root.glob(pattern))
    return sorted(folders)


def _imported(run_dir: Path, sd_card: dict) -> bool:
    """The card file was attached to this Run (its own records): transfer status complete, or a
    file under its ``raw/sd`` folder."""

    try:
        if _read_json(run_dir / "sd_card" / "transfer_status.json").get("status") == "complete":
            return True
    except (OSError, ValueError, AttributeError):
        pass
    if ((sd_card or {}).get("transfer_status") or {}).get("status") == "complete":
        return True
    try:
        return any(p.is_file() for p in (run_dir / "raw" / "sd").iterdir())
    except OSError:
        return False


#: The Run's own ``sd_card`` record carries these (a ``sources.sd_card`` block does not).
_SD_CARD_KEYS = ("open_state", "response", "start_fence_validation", "expected_filename", "sd_open_command_invoked")
_COLON_OBJECT = re.compile(r"\s*:\s*(?=\{)")


def _largest_object(text: str, key: str, shape: tuple[str, ...]) -> Optional[dict]:
    """The value of ``"key": {...}`` with one of ``shape``'s keys, decoded alone (the record's
    copies in its event log are smaller than the record itself, so the largest one wins)."""

    decoder = json.JSONDecoder()
    needle = f'"{key}"'
    best: Optional[dict] = None
    pos = text.find(needle)
    while pos != -1:
        match = _COLON_OBJECT.match(text, pos + len(needle))
        if match:
            try:
                value, _end = decoder.raw_decode(text, match.end())
            except ValueError:
                value = None
            if isinstance(value, dict) and any(k in value for k in shape) and (
                best is None or len(value) > len(best)
            ):
                best = value
        pos = text.find(needle, pos + 1)
    return best


def _runtime_record(run_dir: Path) -> tuple[dict, Optional[dict]]:
    """``(runtime fields, simple-layout Run manifest or None)``: the same two files
    ``read_runtime_manifest`` reads. The simple layout's runtime record is 4-8 MB (mostly its event
    log) and parsing it whole costs about 0.2 s per Run (eeg-review F7, measured), so only the
    ``sd_card`` and ``sources`` objects are decoded, and the start time comes from the small Run
    manifest. No checksum: display only (a Run cut off before its record was finalised fails that
    checksum, and its name still counts); the board-acknowledgement authority still applies.
    The legacy layout's ``run_manifest.json`` is itself the runtime record and is read whole."""

    from eeg.research_provenance import RUN_MANIFEST_SCHEMA

    authority = _read_json(run_dir / "run_manifest.json")
    if authority.get("schema_version") != RUN_MANIFEST_SCHEMA:
        return authority, None
    text = (run_dir / "raw" / "host_events" / "protocol_runtime.json").read_text(encoding="utf-8")
    runtime = {
        "sources": _largest_object(text, "sources", ("lsl",)) or {},
        "sd_card": _largest_object(text, "sd_card", _SD_CARD_KEYS) or {},
        "started_at": (authority.get("operational_metadata") or {}).get("started_at"),
    }
    return runtime, authority


def _open_uncertain(record: Any) -> bool:
    """The start sent the SD-open command and nothing proves the board did not open a file
    (``eeg/board.py``: "Invocation itself is the side-effect boundary")."""

    return isinstance(record, dict) and (
        record.get("open_state") == "open_invoked_outcome_uncertain" or record.get("sd_open_command_invoked") is True
    )


def _run_use(run_dir: Path, data_root: Path, *, test_root: bool, label: str) -> Optional[CardFileUse]:
    try:
        where = label + run_dir.relative_to(data_root).as_posix()
    except ValueError:
        where = label + str(run_dir)
    record_path = run_dir.joinpath(*SD_RECORD_RELATIVE)
    sd_card: dict = {}
    manifest: Optional[dict] = None
    if record_path.is_file():
        record = _read_json(record_path)
        open_record = record
        authority = record.get("board_filename_authority")
        if authority == FILENAME_AUTHORITY_BOARD_ACK:
            name = record.get("board_reported_filename")
        elif authority == FILENAME_AUTHORITY_EMULATOR or record.get("sd_source_kind") != PHYSICAL_SD_KIND:
            return None
        else:
            name = board_reply_card_name(record.get("board_reply_text"))
        started = record.get("host_start_time")
        if not started or test_root:
            manifest = _read_json(run_dir / "run_manifest.json")
            started = started or (manifest.get("operational_metadata") or {}).get("started_at")
    else:
        runtime, provenance = _runtime_record(run_dir)
        manifest = provenance if provenance is not None else runtime
        if str(((runtime.get("sources") or {}).get("lsl") or {}).get("source") or "") == "emulator":
            return None
        if sd_source_kind_of(runtime, provenance) != PHYSICAL_SD_KIND:
            return None
        sd_card = runtime.get("sd_card") if isinstance(runtime.get("sd_card"), dict) else {}
        open_record = sd_card
        found = board_acknowledged_filename(sd_card, PHYSICAL_SD_KIND)
        name = found["filename"] if found["authority"] == FILENAME_AUTHORITY_BOARD_ACK else (
            board_reply_card_name(sd_card.get("response"))
        )
        started = runtime.get("started_at")
    if parse_card_counter(name) is None:
        if not _open_uncertain(open_record):
            return None
        return CardFileUse(name="", started_at=str(started) if started else None, imported=None,
                           where=where, uncertain=True)
    imported: Optional[bool] = _imported(run_dir, sd_card)
    if test_root and not imported:
        from eeg.main_test_mode import is_stamped

        if not (is_stamped(manifest) or is_stamped((manifest or {}).get("operational_metadata"))):
            imported = None  # copied into the test root without its card file: not known here
    return CardFileUse(
        name=card_file_name(parse_card_counter(name)),
        started_at=str(started) if started else None,
        imported=imported,
        where=where,
    )


_WATCHED = (
    ("run_manifest.json",),
    ("raw", "host_events", "protocol_runtime.json"),
    SD_RECORD_RELATIVE,
    ("sd_card", "transfer_status.json"),
    ("raw", "sd"),
)


def _is_test_root(data_root: Path) -> bool:
    from eeg.main_test_mode import data_says_test_mode

    return data_says_test_mode(data_root)


class CardFileHistory:
    """Every card file name the board reported in stored records. Each Run folder is read again
    only when one of its record files (or its ``raw/sd`` folder) changed (stat calls)."""

    def __init__(self) -> None:
        self._memo: dict[Path, tuple[tuple, Optional[CardFileUse]]] = {}

    def collect(
        self,
        data_root: str | Path,
        *,
        extra_roots: Sequence[str | Path] = (),
        workflow_states: Optional[Callable[[], Iterable[dict]]] = None,
        live_uses: Optional[Callable[[], Iterable[CardFileUse]]] = None,
    ) -> list[CardFileUse]:
        root = Path(data_root)
        uses: list[CardFileUse] = []
        seen_dirs: set[Path] = set()
        for index, base in enumerate((root, *(Path(r) for r in extra_roots))):
            test_root = _is_test_root(base)
            label = "" if index == 0 else ("Main test mode: " if test_root else f"{base}: ")
            for run_dir in _run_folders(base):
                seen_dirs.add(run_dir.resolve(strict=False))
                identity = tuple(path_identity(run_dir.joinpath(*parts)) for parts in _WATCHED)
                cached = self._memo.get(run_dir)
                if cached is not None and cached[0] == identity:
                    use = cached[1]
                else:
                    try:
                        use = _run_use(run_dir, base, test_root=test_root, label=label)
                    except (OSError, ValueError, KeyError, TypeError, AttributeError):
                        use = None
                    self._memo[run_dir] = (identity, use)
                if use is not None:
                    uses.append(use)
        if workflow_states is not None:
            uses.extend(_workflow_uses(workflow_states(), root, seen_dirs))
        uses = merge_uses(uses)
        if live_uses is not None:
            dated = [u for u in uses if not u.uncertain and _epoch(u.started_at) is not None]
            latest = max(dated, key=lambda u: _epoch(u.started_at)).name if dated else None
            # The name the board acknowledged last in this process counts only when the stored
            # records do not already end with it (then it is that same recording).
            uses.extend(u for u in live_uses() if parse_card_counter(u.name) is not None and u.name != latest)
        return uses


def _workflow_uses(states: Iterable[dict], data_root: Path, seen_dirs: set[Path]) -> list[CardFileUse]:
    out: list[CardFileUse] = []
    for state in states or ():
        if not isinstance(state, dict):
            continue
        name = state.get("expected_sd_filename")
        equipment = state.get("equipment") if isinstance(state.get("equipment"), dict) else {}
        if parse_card_counter(name) is None or equipment.get("real_eeg") is not True:
            continue  # only a name recorded from the physical board counts
        session = state.get("collector_session") if isinstance(state.get("collector_session"), dict) else {}
        run_dir = session.get("run_dir")
        if run_dir:
            candidates = {Path(run_dir).resolve(strict=False), (data_root.parent / run_dir).resolve(strict=False)}
            if candidates & seen_dirs:
                continue  # read from the Run folder itself
        out.append(CardFileUse(
            name=card_file_name(parse_card_counter(name)),
            started_at=str(state.get("created_at") or "") or None,
            imported=state.get("status") == "complete",
            where=f"workflow {state.get('workflow_id')}",
        ))
    return out


def planned_remaining_runs(data_root: str | Path) -> tuple[Optional[int], str]:
    """``(Runs still to record, where that number comes from)`` for the Start look-ahead: the
    active campaign's remaining Runs and queued re-records (``campaign_state.json``), else Main's
    planned Run count (``eeg.run_count.main_planned_run_count``). ``(None, "")`` when neither
    can be read. Reads only."""

    root = Path(data_root)
    try:
        saved = _read_json(root / STATE_FILENAME)
        if isinstance(saved, dict) and saved.get("state") in ACTIVE_CAMPAIGN_STATES and saved.get("run_count"):
            remaining = max(0, int(saved["run_count"]) - int(saved.get("completed_runs") or 0))
            remaining += len(saved.get("rerecord_slots") or [])
            return remaining, "still to record in the current campaign"
    except (OSError, ValueError, TypeError):
        pass
    try:
        from eeg.run_count import main_planned_run_count

        return int(main_planned_run_count(root)), "Main's planned count"
    except Exception:  # noqa: BLE001 -- display only
        return None, ""


def _as_of(block: dict) -> dict:
    """A previous block served while the records are read again says when it was made
    (eeg-review N5). The time changes with every read, so each part also keeps its words
    without the note in ``key_text``: the page writes its console line once per change."""

    epoch = _epoch(block.get("as_of"))
    if epoch is None:
        return dict(block)
    note = (
        f"(Shown as of {datetime.fromtimestamp(epoch, tz=timezone.utc).strftime('%H:%M:%S UTC')}; "
        "the stored records are being read again.)"
    )
    out = dict(block, text=f"{block['text']} {note}", stale=True)
    for part in ("start", "preparation"):
        if isinstance(block.get(part), dict):
            text = block[part]["text"]
            out[part] = dict(block[part], text=f"{text} {note}", key_text=text)
    return out


class CardFilePredictor:
    """One prediction shared by every client, never waited for. A call returns at once: the
    current block when it is fresh (same ``key``, younger than ``max_age_s``); otherwise it starts
    one background scan (if none is running) and returns the previous block, or a "still
    reading" block before the first scan finished (the page's next build shows the result).
    ``generation`` counts finished scans. Never raises."""

    def __init__(self, *, max_age_s: float = 15.0) -> None:
        self.max_age_s = float(max_age_s)
        self._history = CardFileHistory()
        self._lock = threading.Lock()
        self._cached: Optional[tuple[Hashable, float, dict]] = None
        self._scanning: Optional[threading.Thread] = None
        self.generation = 0

    def current(self, data_root: str | Path, *, key: Hashable = None, **sources) -> dict:
        full_key = (str(Path(data_root)), key)
        with self._lock:
            cached = self._cached
            fresh = cached is not None and cached[0] == full_key and time.monotonic() - cached[1] < self.max_age_s
            if fresh:
                return dict(cached[2])
            if self._scanning is None:
                self._scanning = threading.Thread(
                    target=self._scan, args=(full_key, data_root), kwargs=sources,
                    name="card-file-prediction", daemon=True,
                )
                self._scanning.start()
            if cached is not None and cached[0][0] == full_key[0]:
                return _as_of(cached[2])
            caveat = sources.get("caveat") or PREDICTION_CAVEAT
            return reading_block(caveat)

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Tests and tools: wait for a running scan (never called on a page read)."""

        thread = self._scanning
        if thread is not None:
            thread.join(timeout)
        return self._scanning is None

    def _scan(self, full_key: Hashable, data_root, *, caveat: str = PREDICTION_CAVEAT,
              planned: Optional[Callable[[], tuple[Optional[int], str]]] = None, **sources) -> None:
        try:
            uses = self._history.collect(data_root, **sources)
            planned_runs, planned_source = planned() if planned is not None else (None, "")
            block = predict(uses, planned_runs=planned_runs, planned_source=planned_source, caveat=caveat)
        except Exception as exc:  # noqa: BLE001 -- display only: a failed scan shows a line, never an error
            block = unavailable_block(str(exc) or type(exc).__name__, caveat)
        block["as_of"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            self._cached = (full_key, time.monotonic(), block)
            self._scanning = None
            self.generation += 1


__all__ = [
    "CardFileHistory",
    "CardFilePredictor",
    "CardFileUse",
    "PREDICTION_CAVEAT",
    "PREPARATION_CARD_FILES",
    "RETRY_MARGIN_SHARE",
    "board_reply_card_name",
    "card_file_name",
    "merge_uses",
    "names_left_before_restart",
    "next_card_counter",
    "parse_card_counter",
    "planned_remaining_runs",
    "predict",
    "prediction_caveat",
    "reading_block",
    "retry_margin",
    "unavailable_block",
]
