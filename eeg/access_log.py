"""Access-log filters for noisy but expected browser polling endpoints."""

from __future__ import annotations

import logging
from dataclasses import dataclass


DEFAULT_QUIET_ACCESS_PATHS = (
    "/api/devices/state",
    "/api/status",
    "/api/serial/detect",
    "/api/board/configuration",
    "/api/quest/adb_status",
    "/api/quest/refresh_rate",
    "/api/quest/brightness",
    "/api/quest/power_status",
    "/api/quest/refresh-verification",
    "/api/quest/vr_telemetry",
    "/api/emulator/status",
    "/api/protocols/status",
    "/api/data/runs",
    "/api/data/bin",
    "/api/data/tree",
    "/api/protocols/aliasing_nyquist_proof/next_sequence",
    "/api/protocols/aliasing_nyquist_proof/stimulus_payload",
    "/api/diagnostics/testing/cyton-aux-probe",
    "/api/diagnostics/testing/cyton-sd-production-contract",
    "/api/pre-run-validation",
    "/api/quest/link_status",
)

DEFAULT_QUIET_ACCESS_PREFIXES = (
    "/api/diagnostics/testing/workspaces/",
    "/api/diagnostics/testing/technical-workflows/",
)


@dataclass(frozen=True)
class QuietSuccessfulAccessPathFilter(logging.Filter):
    """Suppress successful Uvicorn access records for known polling routes."""

    quiet_paths: tuple[str, ...] = DEFAULT_QUIET_ACCESS_PATHS
    quiet_prefixes: tuple[str, ...] = DEFAULT_QUIET_ACCESS_PREFIXES

    def filter(self, record: logging.LogRecord) -> bool:
        method, path, status_code = self._access_record_parts(record)
        if method != "GET" or path is None or status_code is None:
            return True
        if status_code >= 400:
            return True
        is_quiet_path = any(
            path == quiet_path or path.startswith(f"{quiet_path}?")
            for quiet_path in self.quiet_paths
        )
        is_quiet_prefix = any(path.startswith(prefix) for prefix in self.quiet_prefixes)
        return not (is_quiet_path or is_quiet_prefix)

    @staticmethod
    def _access_record_parts(record: logging.LogRecord) -> tuple[str | None, str | None, int | None]:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5:
            method = str(args[1]).upper()
            path = str(args[2])
            status_code = _safe_int(args[4])
            return method, path, status_code
        if isinstance(args, dict):
            method = str(args.get("method", "")).upper() or None
            path = args.get("path") or args.get("raw_path")
            status_code = _safe_int(args.get("status_code") or args.get("status"))
            return method, str(path) if path is not None else None, status_code
        return None, None, None


def configure_access_log_filters() -> None:
    access_logger = logging.getLogger("uvicorn.access")
    if any(isinstance(filter_, QuietSuccessfulAccessPathFilter) for filter_ in access_logger.filters):
        return
    access_logger.addFilter(QuietSuccessfulAccessPathFilter())


def _safe_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
