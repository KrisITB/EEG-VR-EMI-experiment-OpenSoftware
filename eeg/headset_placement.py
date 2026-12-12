"""the experimenter's signed headset-placement confirmation for a technical test.

Nothing about the headset is entered or measured. The experimenter confirms one fixed
statement (:data:`PLACEMENT_CONFIRMATION_STATEMENT`) by name. Each confirmation is one
append-only file beside the technical-validation campaign it is bound to
(``experiment1/technical_validation/<context>/headset_placement/``), so the dataset step
reads it from disk (stage isolation: no live state). The server generates the time and the
id; the client supplies only the name.

Every confirmation is bound to a ``campaign_id``. A confirmation is consumed by exactly one
campaign start or one re-arm-and-resume (the orchestrator counts them, see
``eeg.campaign``); this module only stores and counts them.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from eeg.analysis.technical_validation_pipeline import (
    PLACEMENT_CONFIRMATION_STATEMENT,
    TV_SOURCE,
)

CONFIRMATION_SCHEMA = "d84_headset_placement_confirmation.v1"
PLACEMENT_DIRNAME = "headset_placement"
#: Context under which a live (operator-run) technical test stores its attempts
#: (``eeg.research_provenance._purpose_root``: no context id means "unassigned").
LIVE_CAMPAIGN_CONTEXT = "unassigned"
MAX_NAME_LENGTH = 200

_CONTEXT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")  # no '.', '..', separators


class HeadsetPlacementInvalid(ValueError):
    """The confirmation cannot be recorded or read."""


class HeadsetPlacementUnreadable(HeadsetPlacementInvalid):
    """The newest saved confirmation cannot be read; nothing older is used instead."""


def build_confirmation(confirmed_by, campaign_id) -> dict:
    """The record to store. Time and id are generated here (never by the client)."""

    if not isinstance(confirmed_by, str) or not confirmed_by.strip():
        raise HeadsetPlacementInvalid("Your name is required to confirm the headset placement.")
    name = confirmed_by.strip()
    if len(name) > MAX_NAME_LENGTH:
        raise HeadsetPlacementInvalid(f"The name is too long (at most {MAX_NAME_LENGTH} characters).")
    if not isinstance(campaign_id, str) or not _CONTEXT_PATTERN.fullmatch(campaign_id):
        raise HeadsetPlacementInvalid("The campaign id is missing or unsafe.")
    return {
        "statement": PLACEMENT_CONFIRMATION_STATEMENT,
        "confirmed_by": name,
        "confirmed_at": datetime.now(timezone.utc).isoformat(),
        "campaign_id": campaign_id,
        "confirmation_id": uuid.uuid4().hex,
    }


def _campaign_dir(data_root: str | Path, context_id: str) -> Path:
    if not isinstance(context_id, str) or not _CONTEXT_PATTERN.fullmatch(context_id):
        raise HeadsetPlacementInvalid("campaign context id is unsafe")
    return Path(data_root) / "experiment1" / TV_SOURCE / context_id / PLACEMENT_DIRNAME


def save_for_campaign(data_root: str | Path, context_id: str, confirmation: dict) -> Path:
    """Append one confirmation (own timestamped file; earlier ones are never touched)."""

    directory = _campaign_dir(data_root, context_id)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc)
    body = {"schema_version": CONFIRMATION_SCHEMA, "confirmation": dict(confirmation)}
    for counter in range(1000):
        path = directory / f"entry_{stamp.strftime('%Y%m%dT%H%M%S%fZ')}_{counter:03d}.json"
        try:
            with open(path, "x", encoding="utf-8") as handle:  # exclusive: never overwrite
                handle.write(json.dumps(body, sort_keys=True))
            return path
        except FileExistsError:
            continue
    raise HeadsetPlacementInvalid("could not allocate a confirmation file")


def _read_entry(path: Path) -> dict:
    body = json.loads(path.read_text(encoding="utf-8"))
    if body.get("schema_version") != CONFIRMATION_SCHEMA or not isinstance(body.get("confirmation"), dict):
        raise ValueError("not a placement confirmation")
    return dict(body["confirmation"])


def _all_for_campaign(data_root: str | Path, context_id: str, campaign_id: str) -> list[dict]:
    """Every readable confirmation bound to ``campaign_id``, newest first.

    The NEWEST file in the directory must be readable, otherwise this refuses
    (:class:`HeadsetPlacementUnreadable`); an older unreadable file is skipped.
    A confirmation bound to another campaign never applies.
    """

    directory = _campaign_dir(data_root, context_id)
    if not directory.is_dir():
        return []
    files = sorted(directory.glob("entry_*.json"), reverse=True)
    if not files:
        return []
    try:
        _read_entry(files[0])
    except (OSError, ValueError, TypeError) as exc:
        raise HeadsetPlacementUnreadable(
            f"the newest headset placement confirmation ({files[0].name}) cannot be read; "
            "no older confirmation is used instead"
        ) from exc
    entries = []
    for path in files:
        try:
            entries.append(_read_entry(path))
        except (OSError, ValueError, TypeError):
            continue
    return [e for e in entries if e.get("campaign_id") == campaign_id]


def load_for_campaign(data_root: str | Path, context_id: str, campaign_id: str | None) -> dict | None:
    """The newest confirmation bound to ``campaign_id``, or None = "not recorded"."""

    if not campaign_id:
        return None
    mine = _all_for_campaign(data_root, context_id, campaign_id)
    return mine[0] if mine else None


def count_for_campaign(data_root: str | Path, context_id: str, campaign_id: str | None) -> int:
    """How many confirmations are bound to ``campaign_id`` (used by the start/resume gate)."""

    if not campaign_id:
        return 0
    return len(_all_for_campaign(data_root, context_id, campaign_id))
