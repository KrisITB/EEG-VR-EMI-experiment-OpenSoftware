"""Headset health capture over USB (ticket, part A).

Reads the Quest's battery level and temperatures with two read-only ADB
commands (``dumpsys battery`` and ``dumpsys thermalservice``) and returns one
JSON-serialisable record. Recorded for information only: a reading never stops,
pauses or excludes a Run (docs/coordination/D124_HEADSET_HEALTH_CAPTURE_2026-11-09.md).

Conditions set, checked by the review:

1. Each ADB call gets a 5 s per-call timeout (``timeout_s``), never the
   runner's 30 s default.
2. ``capture_headset_health`` never raises. Every failure (timeout, non-zero
   exit, missing ``adb``, a runner exception, unparseable output) becomes
   ``status: "partial"`` or ``"failed"`` with ``error`` set, and is logged.
3. Nothing during an active Run. That guard is the caller's (part B, the
   campaign hooks, which refuse while ``protocol_manager.active_run`` is set);
   this module only reads and returns.

The process-wide ``_ADB_LOCK`` is taken by the runner itself; this module adds
no locking. This function is blocking; the caller runs it off the event loop.
"""

from __future__ import annotations

import inspect
import logging
import re
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

logger = logging.getLogger(__name__)

SCHEMA = "headset_health.v1"
PHASES = ("campaign_start", "between_runs", "campaign_end")
DEFAULT_TIMEOUT_S = 5.0
_RAW_TEXT_LIMIT = 64 * 1024  # keep a runaway output from bloating the jsonl
_ERROR_LIMIT = 300

# Android BatteryManager codes, kept as names next to the raw integer.
_BATTERY_STATUS_NAMES = {1: "unknown", 2: "charging", 3: "discharging", 4: "not_charging", 5: "full"}
_BATTERY_HEALTH_NAMES = {
    1: "unknown", 2: "good", 3: "overheat", 4: "dead", 5: "over_voltage",
    6: "unspecified_failure", 7: "cold",
}
_BATTERY_INT_FIELDS = {
    "level": "level",
    "scale": "scale",
    "status": "status",
    "health": "health",
    "voltage": "voltage_mv",
    "temperature": "temperature_tenths_c",
    "charge counter": "charge_counter",
    "max charging current": "max_charging_current",
    "max charging voltage": "max_charging_voltage",
}
_BATTERY_BOOL_FIELDS = {
    "ac powered": "ac_powered",
    "usb powered": "usb_powered",
    "wireless powered": "wireless_powered",
    "dock powered": "dock_powered",
    "present": "present",
}
_TEMPERATURE_RE = re.compile(r"Temperature\{([^}]*)\}")
_KV_RE = re.compile(r"(\w+)=([^,]*)")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _short(text: Any) -> str:
    value = " ".join(str(text).split())
    return value if len(value) <= _ERROR_LIMIT else value[: _ERROR_LIMIT - 3] + "..."


def _to_int(value: str) -> Optional[int]:
    try:
        return int(value.strip())
    except (TypeError, ValueError, AttributeError):
        return None


def _to_float(value: str) -> Optional[float]:
    try:
        number = float(value.strip())
    except (TypeError, ValueError, AttributeError):
        return None
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def _to_bool(value: str) -> Optional[bool]:
    text = str(value).strip().lower()
    if text in ("true", "yes", "1"):
        return True
    if text in ("false", "no", "0"):
        return False
    return None


def parse_battery(text: str) -> dict:
    """Parse ``dumpsys battery`` output defensively.

    Unknown lines are ignored; a field that does not parse is left out.
    Returns an empty dict when nothing recognisable is found.
    """
    parsed: dict = {}
    for line in str(text or "").splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key in _BATTERY_INT_FIELDS:
            number = _to_int(value)
            if number is not None:
                parsed[_BATTERY_INT_FIELDS[key]] = number
        elif key in _BATTERY_BOOL_FIELDS:
            flag = _to_bool(value)
            if flag is not None:
                parsed[_BATTERY_BOOL_FIELDS[key]] = flag
        elif key == "technology" and value:
            parsed["technology"] = value
    if "status" in parsed:
        parsed["status_name"] = _BATTERY_STATUS_NAMES.get(parsed["status"], "other")
    if "health" in parsed:
        parsed["health_name"] = _BATTERY_HEALTH_NAMES.get(parsed["health"], "other")
    if "temperature_tenths_c" in parsed:
        parsed["temperature_c"] = parsed["temperature_tenths_c"] / 10.0
    level, scale = parsed.get("level"), parsed.get("scale")
    if level is not None and scale:
        parsed["level_percent"] = round(100.0 * level / scale, 1)
    return parsed


def _parse_temperature_entry(body: str) -> Optional[dict]:
    fields = {key: value.strip() for key, value in _KV_RE.findall(body)}
    if not fields:
        return None
    entry: dict = {}
    if "mName" in fields:
        entry["name"] = fields["mName"]
    if "mType" in fields and _to_int(fields["mType"]) is not None:
        entry["type"] = _to_int(fields["mType"])
    if "mValue" in fields:
        entry["value_c"] = _to_float(fields["mValue"])
    if "mStatus" in fields and _to_int(fields["mStatus"]) is not None:
        entry["status"] = _to_int(fields["mStatus"])
    return entry or None


def parse_thermal(text: str) -> dict:
    """Parse ``dumpsys thermalservice`` output defensively.

    Collects ``Thermal Status``, ``HAL Ready`` and the ``Temperature{...}``
    entries, split into ``temperatures`` (the "Current temperatures from HAL"
    section) and ``cached_temperatures``. Returns an empty dict when nothing
    recognisable is found.
    """
    parsed: dict = {}
    current: list = []
    cached: list = []
    other: list = []
    section = None
    for line in str(text or "").splitlines():
        stripped = line.strip()
        lowered = stripped.lower()
        if lowered.startswith("thermal status:"):
            number = _to_int(stripped.partition(":")[2])
            if number is not None:
                parsed["thermal_status"] = number
            continue
        if lowered.startswith("hal ready:"):
            flag = _to_bool(stripped.partition(":")[2])
            if flag is not None:
                parsed["hal_ready"] = flag
            continue
        if lowered.startswith("current temperatures from hal"):
            section = "current"
            continue
        if lowered.startswith("cached temperatures"):
            section = "cached"
            continue
        if stripped.endswith(":") and "temperature{" not in lowered:
            section = None
            continue
        for match in _TEMPERATURE_RE.finditer(stripped):
            entry = _parse_temperature_entry(match.group(1))
            if entry is None:
                continue
            {"current": current, "cached": cached}.get(section, other).append(entry)
    if current or other:
        parsed["temperatures"] = current + other
    if cached:
        parsed["cached_temperatures"] = cached
    return parsed


def _runner_accepts_timeout(adb: Any) -> bool:
    try:
        params = inspect.signature(adb.run).parameters
    except (TypeError, ValueError, AttributeError):
        return False
    return "timeout_s" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _run_one(adb: Any, args: Sequence[str], timeout_s: float, parser) -> dict:
    """Run one read-only command; never raises."""
    block: dict = {
        "command": " ".join(args),
        "raw_text": "",
        "stderr": "",
        "return_code": None,
        "timeout_s": timeout_s,
        "timeout_applied": False,
        "duration_s": None,
        "parsed": {},
        "ok": False,
        "error": None,
    }
    started = time.monotonic()
    try:
        if _runner_accepts_timeout(adb):
            block["timeout_applied"] = True
            result = adb.run(list(args), timeout_s=timeout_s)
        else:
            result = adb.run(list(args))
        block["raw_text"] = str(getattr(result, "stdout", "") or "")[:_RAW_TEXT_LIMIT]
        block["stderr"] = str(getattr(result, "stderr", "") or "")[:_RAW_TEXT_LIMIT]
        block["return_code"] = 0  # the runners raise on a non-zero exit (check=True)
    except subprocess.CalledProcessError as exc:
        block["return_code"] = exc.returncode
        block["raw_text"] = str(exc.output or "")[:_RAW_TEXT_LIMIT]
        block["stderr"] = str(exc.stderr or "")[:_RAW_TEXT_LIMIT]
        block["error"] = _short(f"exit {exc.returncode}: {exc.stderr or exc.output or ''}")
    except subprocess.TimeoutExpired as exc:
        block["error"] = _short(f"timed out after {timeout_s:g}s: {exc}")
    except FileNotFoundError as exc:
        block["error"] = _short(f"adb not found: {exc}")
    except Exception as exc:  # noqa: BLE001 -- condition 2: never raise
        block["error"] = _short(f"{type(exc).__name__}: {exc}")
    finally:
        block["duration_s"] = round(time.monotonic() - started, 4)

    if block["error"] is None:
        try:
            block["parsed"] = parser(block["raw_text"])
        except Exception as exc:  # noqa: BLE001
            block["parsed"] = {}
            block["error"] = _short(f"parse error: {type(exc).__name__}: {exc}")
        else:
            if block["parsed"]:
                block["ok"] = True
            else:
                block["error"] = "output had no recognisable fields"
    return block


def _command(serial: Optional[str], *tail: str) -> list:
    prefix = ["adb", "-s", str(serial)] if serial else ["adb"]
    return [*prefix, "shell", *tail]


def capture_headset_health(
    adb: Any,
    phase: str,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    serial: Optional[str] = None,
) -> dict:
    """Read the headset's battery and temperatures; return one record. Never raises.

    Parameters
    ----------
    adb
        The ADB command runner (``SubprocessCommandRunner``, the
        ``QuestService`` logging wrapper, or ``SyntheticAdbRunner``). Its
        ``run(args, *, timeout_s=...)`` is used; a runner without the keyword
        is called without it and ``timeout_applied`` is recorded as false.
    phase
        ``campaign_start``, ``between_runs`` or ``campaign_end``. Any other
        value records ``status: "failed"`` and runs no command.
    timeout_s
        Per-call timeout for each of the two commands (default 5 s).
    serial
        Optional device serial; when given the commands are ``adb -s SERIAL``.

    Returns
    -------
    dict
        ``schema``, ``phase``, ``captured_at`` (UTC ISO), ``monotonic_s``,
        ``status`` (``ok`` | ``partial`` | ``failed``), ``battery``,
        ``thermal`` (each ``raw_text``, ``return_code``, ``parsed`` and
        diagnostics), ``error`` (short text or ``None``).
    """
    record: dict = {
        "schema": SCHEMA,
        "phase": str(phase),
        "captured_at": None,
        "monotonic_s": None,
        "status": "failed",
        "battery": None,
        "thermal": None,
        "error": None,
    }
    try:
        record["captured_at"] = _utc_now_iso()
        record["monotonic_s"] = time.monotonic()
        try:
            timeout = float(timeout_s)
            if not timeout > 0:
                raise ValueError
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT_S
        if phase not in PHASES:
            record["error"] = _short(f"unknown phase {phase!r}; expected one of {', '.join(PHASES)}")
            logger.warning("Headset health capture skipped: %s", record["error"])
            return record
        if adb is None or not callable(getattr(adb, "run", None)):
            record["error"] = "no ADB runner available"
            logger.warning("Headset health capture (%s) failed: %s", phase, record["error"])
            return record

        battery = _run_one(adb, _command(serial, "dumpsys", "battery"), timeout, parse_battery)
        thermal = _run_one(adb, _command(serial, "dumpsys", "thermalservice"), timeout, parse_thermal)
        record["battery"] = battery
        record["thermal"] = thermal
        oks = [battery["ok"], thermal["ok"]]
        record["status"] = "ok" if all(oks) else ("partial" if any(oks) else "failed")
        errors = [f"{name}: {block['error']}" for name, block in (("battery", battery), ("thermal", thermal)) if block["error"]]
        record["error"] = _short("; ".join(errors)) if errors else None
        if record["status"] != "ok":
            logger.warning("Headset health capture (%s) %s: %s", phase, record["status"], record["error"])
    except Exception as exc:  # noqa: BLE001 -- condition 2: never raise
        record["status"] = "failed"
        record["error"] = _short(f"{type(exc).__name__}: {exc}")
        try:
            logger.warning("Headset health capture (%s) failed: %s", phase, record["error"])
        except Exception:  # noqa: BLE001
            pass
    return record
