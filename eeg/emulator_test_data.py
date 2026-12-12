"""Rolling non-protocol emulator recordings for development diagnostics."""

from __future__ import annotations

import csv
import json
import shutil
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional


class EmulatorTestDataRecorder:
    """Stores emulator-only diagnostics outside the protocol run namespace."""

    def __init__(self, *, data_dir: Path = Path("data"), keep_sessions: int = 3) -> None:
        self.keep_sessions = max(1, int(keep_sessions))
        self._lock = threading.RLock()
        self._data_dir = Path(data_dir).resolve(strict=False)
        self._root = self._data_dir / "_test_data" / "emulator"
        self._session_id: Optional[str] = None
        self._session_dir: Optional[Path] = None
        self._manifest: dict = {}
        self._eeg_file = None
        self._eeg_writer: Optional[csv.writer] = None
        self._marker_file = None
        self._marker_writer: Optional[csv.writer] = None
        self._events_file = None
        self._sample_count = 0
        self._marker_count = 0
        self._event_count = 0

    @property
    def active(self) -> bool:
        return self._session_dir is not None

    def set_data_dir(self, data_dir: Path) -> None:
        with self._lock:
            if self.active:
                return
            self._data_dir = Path(data_dir).resolve(strict=False)
            self._root = self._data_dir / "_test_data" / "emulator"

    def start(self, *, trigger: str, metadata: Optional[dict] = None, data_dir: Optional[Path] = None) -> dict:
        with self._lock:
            if data_dir is not None and not self.active:
                self.set_data_dir(data_dir)
            if self.active:
                self.log_event("session_reused", {"trigger": trigger, "metadata": metadata or {}})
                return self.status()

            self._root.mkdir(parents=True, exist_ok=True)
            self._session_id = self._new_session_id()
            self._session_dir = self._root / self._session_id
            self._session_dir.mkdir(parents=True, exist_ok=False)
            now = self._now()
            self._sample_count = 0
            self._marker_count = 0
            self._event_count = 0
            self._manifest = {
                "schema": "emulator_test_data_v1",
                "session_id": self._session_id,
                "status": "recording",
                "started_at": now,
                "stopped_at": None,
                "trigger": trigger,
                "purpose": "non-protocol emulator diagnostics; not an experiment run",
                "retention": {"keep_last_sessions": self.keep_sessions},
                "metadata": metadata or {},
                "files": {
                    "eeg_live_125hz": "eeg_live_125hz.csv",
                    "markers": "markers.csv",
                    "events": "events.jsonl",
                },
                "counts": {"samples": 0, "markers": 0, "events": 0},
            }
            self._open_files()
            self.log_event("session_start", {"trigger": trigger, "metadata": metadata or {}})
            self._write_manifest()
            self._rotate()
            return self.status()

    def write_eeg_chunk(
        self,
        timestamps: Iterable[float],
        data,
        *,
        sample_rate_hz: int,
        source: str = "live_125hz",
    ) -> None:
        with self._lock:
            if not self.active or self._eeg_writer is None:
                return
            for col, ts in enumerate(timestamps):
                values = [float(data[ch, col]) for ch in range(min(16, data.shape[0]))]
                self._eeg_writer.writerow(
                    [f"{float(ts):.9f}", int(sample_rate_hz), source, *[f"{value:.6f}" for value in values]]
                )
                self._sample_count += 1
            self._flush_data_files()
            self._manifest.setdefault("counts", {})["samples"] = self._sample_count
            self._write_manifest()

    def write_marker(self, timestamp: float, marker: str) -> None:
        with self._lock:
            if not self.active or self._marker_writer is None:
                return
            self._marker_writer.writerow([f"{float(timestamp):.9f}", str(marker)])
            self._marker_count += 1
            self._manifest.setdefault("counts", {})["markers"] = self._marker_count
            self._flush_data_files()
            self._write_manifest()

    def log_event(self, event_type: str, payload: Optional[dict] = None) -> None:
        with self._lock:
            if not self.active or self._events_file is None:
                return
            event = {
                "timestamp": self._now(),
                "type": str(event_type),
                "payload": payload or {},
            }
            self._events_file.write(json.dumps(event, sort_keys=True) + "\n")
            self._events_file.flush()
            self._event_count += 1
            self._manifest.setdefault("counts", {})["events"] = self._event_count
            self._write_manifest()

    def stop(self, *, reason: str = "stopped") -> dict:
        with self._lock:
            if not self.active:
                return self.status()
            self.log_event("session_stop", {"reason": reason})
            self._manifest["status"] = "stopped"
            self._manifest["stopped_at"] = self._now()
            self._write_manifest()
            self._close_files()
            result = self.status()
            self._session_id = None
            self._session_dir = None
            self._manifest = {}
            self._rotate()
            return result

    def status(self) -> dict:
        with self._lock:
            return {
                "active": self.active,
                "session_id": self._session_id,
                "session_dir": str(self._session_dir) if self._session_dir else None,
                "root": str(self._root),
                "keep_sessions": self.keep_sessions,
                "sample_count": self._sample_count,
                "marker_count": self._marker_count,
                "event_count": self._event_count,
            }

    def _open_files(self) -> None:
        assert self._session_dir is not None
        self._eeg_file = (self._session_dir / "eeg_live_125hz.csv").open("w", newline="", encoding="utf-8")
        self._eeg_writer = csv.writer(self._eeg_file)
        self._eeg_writer.writerow(
            ["lsl_timestamp", "sample_rate_hz", "source", *[f"CH{index}" for index in range(1, 17)]]
        )
        self._marker_file = (self._session_dir / "markers.csv").open("w", newline="", encoding="utf-8")
        self._marker_writer = csv.writer(self._marker_file)
        self._marker_writer.writerow(["lsl_timestamp", "marker"])
        self._events_file = (self._session_dir / "events.jsonl").open("w", encoding="utf-8")

    def _close_files(self) -> None:
        for handle_name in ("_eeg_file", "_marker_file", "_events_file"):
            handle = getattr(self, handle_name)
            if handle is not None and not handle.closed:
                handle.close()
            setattr(self, handle_name, None)
        self._eeg_writer = None
        self._marker_writer = None

    def _flush_data_files(self) -> None:
        for handle in (self._eeg_file, self._marker_file, self._events_file):
            if handle is not None and not handle.closed:
                handle.flush()

    def _write_manifest(self) -> None:
        if self._session_dir is None:
            return
        manifest = dict(self._manifest)
        manifest["counts"] = {
            "samples": self._sample_count,
            "markers": self._marker_count,
            "events": self._event_count,
        }
        (self._session_dir / "test_manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def _rotate(self) -> None:
        if not self._root.exists():
            return
        sessions = [path for path in self._root.iterdir() if path.is_dir()]
        sessions.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        keep = {self._session_dir.resolve(strict=False)} if self._session_dir else set()
        kept = 0
        for path in sessions:
            resolved = path.resolve(strict=False)
            if resolved in keep:
                kept += 1
                continue
            kept += 1
            if kept > self.keep_sessions:
                shutil.rmtree(path, ignore_errors=True)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _new_session_id() -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return f"emulator-test-{stamp}-{uuid.uuid4().hex[:8]}"
