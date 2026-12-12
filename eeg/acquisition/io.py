"""Small atomic and append-only persistence helpers."""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from eeg.contracts.canonical_json import canonical_json_bytes


def atomic_write_bytes(path: str | Path, payload: bytes) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".tmp-{uuid.uuid4().hex[:8]}")
    try:
        with temporary.open("wb") as handle:
            handle.write(bytes(payload))
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(6):
            try:
                os.replace(temporary, destination)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                # Windows readers and indexers may briefly deny replacement.
                # Keep the operation atomic and retry the exact same payload.
                time.sleep(0.01 * (attempt + 1))
    finally:
        temporary.unlink(missing_ok=True)


def json_payload_bytes(value: Any, *, canonical: bool = False) -> bytes:
    """The exact bytes ``atomic_write_json`` writes for ``value`` (shared by the P7b manifest writer)."""

    return canonical_json_bytes(value) if canonical else json.dumps(
        value, indent=2, sort_keys=True, ensure_ascii=False
    ).encode("utf-8")


def atomic_write_json(path: str | Path, value: Any, *, canonical: bool = False) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = json_payload_bytes(value, canonical=canonical)
    atomic_write_bytes(destination, payload)


def append_jsonl(path: str | Path, value: Any) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("ab") as handle:
        handle.write(canonical_json_bytes(value) + b"\n")
        handle.flush()
        os.fsync(handle.fileno())
