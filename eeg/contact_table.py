"""Contact values of the Main Runs, one row per distinct scan (read only).

Source: each attempt's ``raw/impedance/{pre,post}_NN.json`` files, which hold
every check whole, passing or failing. Nothing is written, no board is touched
and nothing here judges a scan: the median is the QC module's own.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from eeg.acquisition.attempts import AttemptRegistry
from eeg.operational_qc.contact_record import REQUIRED_CONTACT_CHANNELS, scan_values_and_median_kohm
from eeg.research_provenance import human_run_id
from eeg.run_count import main_slot_pool_count

SCHEMA_VERSION = "contact_value_table.v1"
CHANNEL_LABELS = tuple(sorted(REQUIRED_CONTACT_CHANNELS))  # CH01..CH16, as every writer names them
_PHASES = ("pre", "post")


def _read_json(path: Path) -> Optional[dict]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _scan_files(attempt_dir: Path, phase: str) -> list[Path]:
    """This attempt's files of one phase, oldest first, including one the manifest names but is gone."""

    folder = attempt_dir / "raw" / "impedance"
    files = set(folder.glob(f"{phase}_*.json"))
    manifest = _read_json(attempt_dir / "run_manifest.json") or {}
    ref = ((manifest.get("operational_metadata") or {}).get("impedance") or {}).get(f"{phase}flight_ref")
    if isinstance(ref, str) and ref:
        # Only a file directly inside this attempt's raw/impedance/ is ever read.
        target = (attempt_dir / ref).resolve()
        if target.parent == folder.resolve():
            files.add(folder / target.name)
    return sorted(files, key=lambda path: (len(path.name), path.name))


def _scan_identity(channels: dict) -> Optional[tuple]:
    """The scan's recorded transaction ids (equal numbers alone never make two scans one)."""

    ids = []
    for label, result in sorted(channels.items()):
        result = result if isinstance(result, dict) else {}
        found = (result.get("measurement_record") or {}).get("transaction_identity") or (
            result.get("transaction") or {}
        ).get("transaction_id")
        if found:
            ids.append((label, str(found)))
    return tuple(ids) or None


def _row(entry: Optional[dict], note: Optional[str] = None) -> dict:
    summary = (entry or {}).get("summary")
    channels = summary.get("channels") if isinstance(summary, dict) else None
    if note is None and not isinstance(channels, dict):
        note = "unreadable"
    row = {"note": note, "recorded_at": (entry or {}).get("recorded_at"), "values": None,
           "median_kohm": None, "identity": None}
    if note is None:
        row["values"], row["median_kohm"] = scan_values_and_median_kohm(summary, CHANNEL_LABELS)
        row["identity"] = _scan_identity(channels)
    return row


def _recorded_and_closed(registry: Any, attempts: list) -> bool:
    """Whether the last of these attempts that started recording is no longer in
    flight. An attempt that never started recording had no scan to lose."""

    for attempt_dir in reversed(attempts):
        try:
            state = registry.provenance.state(attempt_dir)
        except Exception:  # noqa: BLE001 - an unreadable state adds no "not measured" claim
            return False
        if state.get("recording_started_at"):
            return str(state.get("status") or "").upper() not in AttemptRegistry.MAIN_IN_FLIGHT_STATUSES
    return False


def _latest_rows(registry: Any) -> dict:
    """``{(run number, phase): row}``; a later repeat of the same Run and phase replaces the row."""

    main_root = Path(registry.provenance.root) / "main"
    latest: dict = {}
    for number in range(1, main_slot_pool_count() + 1):
        attempts = registry._ordinary_attempt_dirs(main_root / human_run_id(number))
        for attempt_dir in attempts:
            for phase in _PHASES:
                for path in _scan_files(attempt_dir, phase):
                    latest[(number, phase)] = _row(_read_json(path))
        missing = [phase for phase in _PHASES if (number, phase) not in latest]
        if missing and _recorded_and_closed(registry, attempts):
            for phase in missing:
                latest[(number, phase)] = _row(None, "not_measured")
    return latest


def build_contact_table(registry: Any) -> dict:
    """One row per distinct scan, in Run order. A scan shared across a boundary is one row."""

    latest = _latest_rows(registry)
    posts = {row["identity"]: number for (number, phase), row in latest.items()
             if phase == "post" and row["identity"]}
    shared: dict = {}
    for (number, phase), row in latest.items():
        source = posts.get(row["identity"]) if phase == "pre" and row["identity"] else None
        if source is not None and source != number:
            shared[source] = number
    consumed = {(number, "pre") for number in shared.values()}
    rows = []
    for key in sorted(latest, key=lambda item: (item[0], _PHASES.index(item[1]))):
        if key in consumed:
            continue
        number, phase = key
        row = {name: value for name, value in latest[key].items() if name != "identity"}
        if phase == "pre":
            row["label"] = f"Before Run {number}" + (" (new scan)" if number > 1 else "")
        else:
            after = shared.get(number)
            row["label"] = f"After Run {number}" + (f" / before Run {after}" if after else "")
        rows.append(row)
    return {"schema_version": SCHEMA_VERSION, "channels": list(CHANNEL_LABELS), "rows": rows}
