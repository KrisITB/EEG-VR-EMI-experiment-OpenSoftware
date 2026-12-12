"""Bounded production storage authority for one Experiment 1 Main Run."""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable


MAIN_RUN_STORAGE_CHECK_SCHEMA = "experiment1_main_run_storage_check.v1"
MAIN_RUN_STORAGE_POLICY_ID = "experiment1.production_main_run_host_storage.v1"

# (operator) before every Run, Main and technical
# validation alike, at least 2 GiB must be free; below that the Run does not
# start. This is one total, not an estimate plus a reserve. There is no check
# during a Run (a disk that fills mid-Run stops the Run and closes its card file).
MAIN_RUN_TOTAL_REQUIRED_FREE_BYTES = 2 * 1024**3


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _filesystem_probe_path(data_root: Path) -> Path:
    """Return the nearest existing path on the data root's filesystem."""

    candidate = data_root.resolve(strict=False)
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            raise OSError("No existing filesystem ancestor owns the production data root")
        candidate = parent
    return candidate


def _free_bytes(usage: object) -> int:
    value = getattr(usage, "free", None)
    if value is None and isinstance(usage, dict):
        value = usage.get("free")
    available = int(value)
    if available < 0:
        raise ValueError("Filesystem free capacity cannot be negative")
    return available


def check_main_run_storage(
    data_root: str | Path,
    *,
    disk_usage_provider: Callable[[Path], object] = shutil.disk_usage,
    clock: Callable[[], str] = _now,
) -> dict:
    """Check capacity directly on the filesystem owning ``data_root``.

    The check performs no directory traversal and never deletes data.  Failure
    to resolve or query the filesystem is returned as a fail-closed result.
    """

    root = Path(data_root).resolve(strict=False)
    checked_at = clock()
    base = {
        "schema_version": MAIN_RUN_STORAGE_CHECK_SCHEMA,
        "policy_id": MAIN_RUN_STORAGE_POLICY_ID,
        "data_root": str(root),
        "total_required_free_bytes": MAIN_RUN_TOTAL_REQUIRED_FREE_BYTES,
        "checked_at": checked_at,
    }
    try:
        probe = _filesystem_probe_path(root)
        available = _free_bytes(disk_usage_provider(probe))
    except (OSError, TypeError, ValueError) as exc:
        return {
            **base,
            "filesystem_path_checked": None,
            "available_bytes": None,
            "passed": False,
            "status": "not_evaluable",
            "reason_code": "production_storage_capacity_not_evaluable",
            "human_reason": f"Production Main-Run storage capacity could not be evaluated: {exc}",
        }

    passed = available >= MAIN_RUN_TOTAL_REQUIRED_FREE_BYTES
    return {
        **base,
        "filesystem_path_checked": str(probe),
        "available_bytes": available,
        "passed": passed,
        "status": "pass" if passed else "blocked_insufficient_storage",
        "reason_code": (
            None if passed else "production_storage_capacity_insufficient"
        ),
        "human_reason": (
            "Production Main-Run storage capacity passed."
            if passed
            else (
                "Production Main-Run storage is insufficient: "
                f"available {available} bytes; required "
                f"{MAIN_RUN_TOTAL_REQUIRED_FREE_BYTES} bytes. Free space without "
                "deleting evidence, then use Continue Full Auto."
            )
        ),
    }


__all__ = [
    "MAIN_RUN_STORAGE_CHECK_SCHEMA",
    "MAIN_RUN_STORAGE_POLICY_ID",
    "MAIN_RUN_TOTAL_REQUIRED_FREE_BYTES",
    "check_main_run_storage",
]
