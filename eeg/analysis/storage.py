"""Persistence helpers shared by current Run features and analysis."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from eeg.contracts.canonical_json import file_sha256

from .contracts import AnalysisError


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")), encoding="utf-8")


def write_jsonl(path: Path, values: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n" for value in values),
        encoding="utf-8",
    )


def write_array(path: Path, value: np.ndarray) -> dict:
    if value.dtype.hasobject:
        raise AnalysisError("object_array_forbidden", "Phase 7B arrays cannot use object dtype")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        np.save(handle, value, allow_pickle=False)
    loaded = np.load(path, allow_pickle=False, mmap_mode="r")
    return {
        "path": path.as_posix(),
        "dtype": loaded.dtype.descr if loaded.dtype.fields else loaded.dtype.str,
        "shape": list(loaded.shape),
        "byte_order": "little_endian",
        "byte_sha256": file_sha256(path),
    }
