"""Whether an attempt's campaign (or Main collection) is closed to card files (read-only).

The: "given that it is terminated already and
nothing we can do with it, no analysis, nothing, I see no point linking files to old campaign that was
ended". The drop-zone scan, its preview, a drop-zone upload, the explicit attach and the per-Run upload
routes (``.../sd/finalize-upload``, ``.../sd/finalize-upload-stream``, the legacy ``.../sd/upload`` and
``ProtocolRunManager.attach_manual_sd_file``; review S2) therefore attach a card file only to an
attempt whose campaign is still open. This module decides that from durable records on disk only -- never
from live state -- and writes nothing. The scan classifies each attempt with
:meth:`CampaignClosureReader.closure_for`; a per-Run entry point that names one Run folder uses
:meth:`CampaignClosureReader.refuse_if_closed`, which reads that folder's own record the same way the scan
does (:func:`attempt_purpose`), so both apply one rule.

The rule (fail closed)

* **Technical validation / rehearsal** (any non-Main attempt whose own record carries a campaign id that
  is not a ``single-run-*`` scope). ``data/campaign_state.json`` describes the CURRENT campaign only; no
  durable per-campaign "ended" record exists for an older campaign. So the attempt is open only when its
  campaign id equals the current campaign's id AND that campaign is not ``ended``. An attempt of any other
  campaign id is closed (an earlier campaign: ended, or finished and replaced by a newer Start; either way
  nothing more can be done with it).
* **Campaign state unknown: fail closed** ("No ``campaign_state.json``: make it
  STRICT"). When the current campaign's ended or not-ended state cannot be read -- the state file is
  ABSENT, UNREADABLE, or MALFORMED (not an object, no ``state`` text, a ``campaign_id`` that is not text)
  -- every such campaign attempt is closed with reason code ``campaign_state_unknown`` and the message
  "campaign state unknown: not attached". (Superseded: the first draft of this module let a data root
  with NO state file close nothing, and named an unreadable one ``campaign_state_unreadable``.)
* **Main** (``MAIN_EXPERIMENT`` attempts). The collection controller's durable state
  (``experiment1/main/collection_controller/controller_state.v1.json``) and its append-only End log
  (``collection_end_log.v1.jsonl``) decide: ``collection_ended`` (or any End-log line) and
  ``collection_complete`` close every Main attempt; any other state (running, paused for the night, idle)
  leaves the current collection's waiting Runs open, so the morning-after import still attaches. An
  unreadable state closes every Main attempt, and so does an End log that exists but cannot be read (not
  UTF-8 text, a directory, a dangling link; review S1/S6). No controller state at all closes nothing (Main is decided by
  its own controller records only, as specified; the technical-validation strictness above does not apply).
* An attempt outside any campaign (no campaign id, or a ``single-run-*`` scope) is never closed by this
  rule.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

#: Written by :class:`eeg.campaign.CampaignOrchestrator` (``CAMPAIGN_STATE_FILENAME``) in the data root.
TV_STATE_FILENAME = "campaign_state.json"
TV_ENDED_STATE = "ended"
#: The id scope a Run outside any campaign takes (``eeg.protocol_start_service._semantic_campaign_scope``).
SINGLE_RUN_SCOPE_PREFIX = "single-run-"
#: Written by :class:`eeg.acquisition.main_collection.MainCollectionController`.
MAIN_CONTROLLER_RELATIVE_DIR = ("experiment1", "main", "collection_controller")
MAIN_STATE_FILENAME = "controller_state.v1.json"
MAIN_END_LOG_FILENAME = "collection_end_log.v1.jsonl"
MAIN_ENDED_STATE = "collection_ended"
MAIN_COMPLETE_STATE = "collection_complete"
MAIN_FINISHED_STATES = frozenset({MAIN_ENDED_STATE, MAIN_COMPLETE_STATE})
MAIN_PURPOSE = "MAIN_EXPERIMENT"

ACTION = "ended_campaign"
#: -11-16: the campaign's ended / not-ended state cannot be read -> fail closed.
CAMPAIGN_STATE_UNKNOWN = "campaign_state_unknown"
CAMPAIGN_STATE_UNKNOWN_MESSAGE = "campaign state unknown: not attached"

_RUN_NUMBER = re.compile(r"run[_-]0*(\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class CampaignClosure:
    """Why a card file may not be attached to this attempt's campaign."""

    reason_code: str
    campaign_id: Optional[str]
    run_label: str
    message: str

    def to_dict(self) -> dict:
        return {
            "reason_code": self.reason_code,
            "campaign_id": self.campaign_id,
            "run": self.run_label,
            "message": self.message,
        }


class CampaignClosedError(ValueError):
    """An attach refused: the attempt's campaign is ended, or its state is unknown. Nothing was written.

    A ``ValueError`` for older callers; every route catches it BEFORE ``ValueError`` and answers 409 with
    :func:`campaign_closed_response`.
    """

    def __init__(self, closure: CampaignClosure) -> None:
        super().__init__(closure.message)
        self.closure = closure
        self.reason_code = closure.reason_code


def run_label(run_id: object) -> str:
    """``Run 7`` for ``run_007`` (or the id itself when it has no Run number)."""

    match = _RUN_NUMBER.search(str(run_id or ""))
    return f"Run {int(match.group(1))}" if match else f"Run {run_id}"


def _message(campaign_id: Optional[str], label: str, *, why: str = "") -> str:
    who = f"ended campaign {campaign_id}" if campaign_id else "an ended campaign"
    return f"Belongs to {who} {label}: not attached{why}"


def _well_formed(value: object) -> bool:
    """A campaign state object the closure can be decided from: a ``state`` text and a text-or-null id."""

    if not isinstance(value, dict):
        return False
    state = value.get("state")
    campaign_id = value.get("campaign_id")
    return isinstance(state, str) and bool(state.strip()) and (campaign_id is None or isinstance(campaign_id, str))


class CampaignClosureReader:
    """One read of the durable campaign/collection records, reused for every attempt of one scan."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self._tv: Optional[tuple] = None
        self._main: Optional[tuple] = None

    # -- the durable records (read once, lazily)
    def _tv_state(self) -> tuple:
        """``("absent"|"unreadable"|"malformed", None)`` or ``("ok", state_dict)``.

        Only ``"ok"`` lets an attempt be judged open; every other kind is "campaign state unknown".
        """

        if self._tv is None:
            path = self.data_dir / TV_STATE_FILENAME
            try:
                if not path.exists():
                    self._tv = ("absent", None)
                else:
                    value = json.loads(path.read_text(encoding="utf-8"))
                    self._tv = ("ok", value) if _well_formed(value) else ("malformed", None)
            except (OSError, ValueError):
                self._tv = ("unreadable", None)
        return self._tv

    def _main_state(self) -> tuple:
        """``("absent"|"unreadable"|"ended"|"finished"|"open", state_name)``."""

        if self._main is None:
            root = self.data_dir.joinpath(*MAIN_CONTROLLER_RELATIVE_DIR)
            end_log = root / MAIN_END_LOG_FILENAME
            try:
                # Anything at the End-log path is read; whatever cannot be read as text (a directory, a
                # dangling link, bytes that are not UTF-8 -> UnicodeDecodeError, a ValueError) fails closed.
                ended_by_log = (end_log.exists() or end_log.is_symlink()) and any(
                    line.strip() for line in end_log.read_text(encoding="utf-8").splitlines()
                )
            except (OSError, ValueError):
                ended_by_log = True  # an End log that exists but cannot be read: fail closed
            path = root / MAIN_STATE_FILENAME
            if ended_by_log:
                self._main = ("ended", MAIN_ENDED_STATE)
            elif not path.exists():
                self._main = ("absent", None)
            else:
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    value = None
                state = value.get("state") if isinstance(value, dict) else None
                if not isinstance(state, str) or not state:
                    self._main = ("unreadable", None)
                elif state == MAIN_ENDED_STATE:
                    self._main = ("ended", state)
                elif state in MAIN_FINISHED_STATES:
                    self._main = ("finished", state)
                else:
                    self._main = ("open", state)
        return self._main

    # -- the decision
    def closure_for(
        self, *, purpose: Optional[str], campaign_id: Optional[str], run_id: object
    ) -> Optional[CampaignClosure]:
        """The closure for one attempt, or ``None`` when a card file may be attached to it."""

        label = run_label(run_id)
        if str(purpose or "").upper() == MAIN_PURPOSE:
            kind, _state = self._main_state()
            if kind == "ended":
                return CampaignClosure(
                    "main_collection_ended", None, label,
                    f"Belongs to the ended Main collection, {label}: not attached",
                )
            if kind == "finished":
                return CampaignClosure(
                    "main_collection_finished", None, label,
                    f"Belongs to the finished Main collection, {label}: not attached",
                )
            if kind == "unreadable":
                return CampaignClosure(
                    "main_collection_state_unreadable", None, label,
                    f"The Main collection's state cannot be read, so {label} is treated as ended: not attached",
                )
            return None
        cid = str(campaign_id or "").strip()
        if not cid or cid.startswith(SINGLE_RUN_SCOPE_PREFIX):
            return None  # not a campaign Run: this rule does not apply
        kind, state = self._tv_state()
        if kind != "ok":
            # -11-16 (STRICT) absent, unreadable or malformed -> fail closed.
            return CampaignClosure(CAMPAIGN_STATE_UNKNOWN, cid, label, CAMPAIGN_STATE_UNKNOWN_MESSAGE)
        current = str(state.get("campaign_id") or "").strip()
        if cid != current:
            return CampaignClosure(
                "campaign_not_current", cid, label,
                _message(cid, label, why=" (it is not the current campaign)"),
            )
        if state.get("state") == TV_ENDED_STATE:
            return CampaignClosure("campaign_ended", cid, label, _message(cid, label))
        return None

    def closure_for_run_dir(self, run_dir: Path) -> Optional[CampaignClosure]:
        """The closure for the attempt recorded in ``run_dir``, read the way the drop-zone scan reads it.

        Two record layouts, as in ``SDDropzoneService._load_runs``: a current attempt keeps its runtime record
        at ``raw/host_events/protocol_runtime.json`` and its identity (campaign id, purpose) in its own
        ``run_manifest.json``; an older Run keeps both in ``run_manifest.json``. A folder with no readable
        record gives no campaign id and no purpose, so this rule does not close it (exactly as the scan,
        which cannot offer such a Run at all); a Main attempt is still recognised by its place under
        ``experiment1/main/``.
        """

        root = Path(run_dir)
        runtime_path = root / "raw" / "host_events" / "protocol_runtime.json"
        simple = runtime_path.is_file()
        manifest = _read_object(runtime_path if simple else root / "run_manifest.json")
        record = _read_object(root / "run_manifest.json") if simple else manifest
        campaign_id = (record.get("operational_metadata") or {}).get("semantic_campaign_id")
        try:
            relative_parts = root.resolve(strict=False).relative_to(self.data_dir.resolve(strict=False)).parts
        except ValueError:
            relative_parts = ()
        return self.closure_for(
            purpose=attempt_purpose(record, manifest, relative_parts),
            campaign_id=campaign_id,
            run_id=manifest.get("run_id") or root.name,
        )

    def refuse_if_closed(self, run_dir: Path) -> None:
        """Raise :class:`CampaignClosedError` when ``run_dir``'s campaign is closed. Reads only; writes nothing."""

        closure = self.closure_for_run_dir(run_dir)
        if closure is not None:
            raise CampaignClosedError(closure)


def _read_object(path: Path) -> dict:
    """A JSON object from ``path``, or ``{}`` when it is absent, unreadable or not an object."""

    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def attempt_purpose(record: dict, manifest: dict, relative_parts: tuple) -> Optional[str]:
    """An attempt's purpose as the closure rule reads it (one definition for the scan and the per-Run gate).

    ``record`` is the attempt's identity record (its ``run_manifest.json``), ``manifest`` the record the
    scan globbed (the runtime record for a current attempt, else the same ``run_manifest.json``), and
    ``relative_parts`` that record's path below the data root: a record under ``experiment1/main/`` is Main.
    """

    return (
        ((record or {}).get("scientific_identity") or {}).get("purpose")
        or (manifest or {}).get("scientific_purpose")
        or (((manifest or {}).get("scientific_identity") or {}).get("purpose"))
        or (MAIN_PURPOSE if tuple(relative_parts[:2]) == ("experiment1", "main") else None)
    )


def campaign_closed_response(exc: CampaignClosedError) -> dict:
    """The 409 body every attach route answers a closed campaign with (review S5)."""

    return {
        "reason_code": exc.reason_code,
        "error": str(exc),
        "campaign_closure": exc.closure.to_dict(),
    }


__all__ = [
    "ACTION",
    "CAMPAIGN_STATE_UNKNOWN",
    "CAMPAIGN_STATE_UNKNOWN_MESSAGE",
    "CampaignClosedError",
    "CampaignClosure",
    "CampaignClosureReader",
    "MAIN_COMPLETE_STATE",
    "MAIN_CONTROLLER_RELATIVE_DIR",
    "MAIN_END_LOG_FILENAME",
    "MAIN_ENDED_STATE",
    "MAIN_FINISHED_STATES",
    "MAIN_STATE_FILENAME",
    "SINGLE_RUN_SCOPE_PREFIX",
    "TV_ENDED_STATE",
    "TV_STATE_FILENAME",
    "attempt_purpose",
    "campaign_closed_response",
    "run_label",
]
