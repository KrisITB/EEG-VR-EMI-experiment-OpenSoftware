"""Run Data Library: archive flag for campaigns (a presentation flag only).

Archiving hides a campaign's records from the default Run Data Library view. It never touches, moves or
deletes any Run, campaign, SD or evidence file -- the only thing written is
``<data root>/data_library_campaign_archive.json``, an append-only event history (each change adds one
event; the current archived set is derived from it) written atomically.

Hardware technical-validation records are evidence: they can only be archived, never deleted.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from eeg.acquisition.io import atomic_write_json

ARCHIVE_FILENAME = "data_library_campaign_archive.json"
SCHEMA = "data_library_campaign_archive.v1"
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,63}$")
_OPEN_END_STATES = frozenset({"complete", "ended", "idle", ""})
_LOCK = threading.RLock()


class CampaignArchiveError(ValueError):
    def __init__(self, message: str, *, reason_code: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.status_code = status_code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _path(data_root: str | Path) -> Path:
    return Path(data_root) / ARCHIVE_FILENAME


def _events(data_root: str | Path) -> list[dict]:
    path = _path(data_root)
    if not path.is_file():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    events = value.get("events") if isinstance(value, dict) else None
    return [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []


def archived_list(data_root: str | Path) -> list[dict]:
    """The current archived set, derived from the event history (last event per campaign wins)."""

    current: dict[str, dict] = {}
    for event in _events(data_root):
        cid = str(event.get("campaign_id") or "")
        if not cid:
            continue
        if event.get("archived") is True:
            current[cid] = {
                "campaign_id": cid,
                "archived_at": event.get("at"),
                "archived_by": event.get("archived_by"),
            }
        else:
            current.pop(cid, None)
    return sorted(current.values(), key=lambda r: (str(r["archived_at"] or ""), r["campaign_id"]))


def archived_ids(data_root: str | Path) -> set[str]:
    return {row["campaign_id"] for row in archived_list(data_root)}


def current_open_campaign_id(data_root: str | Path) -> Optional[str]:
    """Id of the campaign whose durable state is neither complete, ended nor idle, else None."""

    try:
        state = json.loads((Path(data_root) / "campaign_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    campaign_id = state.get("campaign_id")
    if not campaign_id or str(state.get("state") or "").lower() in _OPEN_END_STATES:
        return None
    return str(campaign_id)


def set_archived(
    data_root: str | Path,
    *,
    campaign_id: str,
    archived_by: str,
    archived: bool,
    open_campaign_id: Optional[str] = None,
) -> list[dict]:
    """Record one archive/unarchive event; returns the new current archived list."""

    cid = str(campaign_id or "").strip()
    if not _ID.match(cid):
        raise CampaignArchiveError("The campaign id is not valid.", reason_code="campaign_id_invalid")
    who = str(archived_by or "").strip()
    if not who:
        raise CampaignArchiveError("Say who is archiving this campaign.", reason_code="archived_by_required")
    if archived is True:
        open_id = open_campaign_id if open_campaign_id is not None else current_open_campaign_id(data_root)
        if open_id and open_id == cid:
            raise CampaignArchiveError(
                "This is the campaign that is open right now, so it cannot be archived. End it first.",
                reason_code="campaign_is_current",
                status_code=409,
            )
    with _LOCK:
        events = _events(data_root)
        events.append({"campaign_id": cid, "archived": bool(archived), "archived_by": who, "at": _now()})
        atomic_write_json(_path(data_root), {"schema_version": SCHEMA, "events": events})
    return archived_list(data_root)
