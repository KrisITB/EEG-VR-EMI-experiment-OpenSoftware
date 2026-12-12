"""Nonrecursive immutable scientific-report publication primitives."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .contracts import ReportError


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")


def write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    path.write_text(normalized, encoding="utf-8", newline="\n")


def write_binary(path: Path, value: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value)


def publish(staging: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise ReportError("report_publication_failure", "Report destination already exists")
    try:
        os.replace(staging, destination)
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise ReportError("report_publication_failure", "Atomic report publication failed") from exc
