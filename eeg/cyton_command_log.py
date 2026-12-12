"""Port-touch log for the Cyton dongle (amendment to brief).

Every native session open/release and every ``config_board`` call (including
the empty-config RX drains) is logged with the thread name, a monotonic and a
wall-clock timestamp, the command and what came back (length and hex), so the
next silent SD close shows who touched the port and when.

Marker bytes (commands starting with a backtick) arrive in bursts of tens of
pairs; they are logged compactly as one summary line per burst. Every other
command -- ``j``, ``//``, the empty config, ``/0``, ``/4``, SD opens, channel
commands -- is logged in full. Evidence only; nothing here changes behaviour.

The ``cyton_port config_board`` line cuts its hex at ``MAX_LOGGED_HEX_CHARS``
(that line's format is a log-line contract and is unchanged). A ``?`` register
dump is longer than that (2275 bytes on the rig's Cyton+Daisy), so every ``?``
reply is ALSO written, whole, as one separate structured line
``cyton_port register_dump <json>`` (schema ``cyton_register_dump.v1``) the
full reply hex, its length and sha256, the section headers present and the
register values per ADS (board and Daisy). Pre-freeze batch item 8 (P4).
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import datetime

logger = logging.getLogger("eeg-vr-emi.cyton_port")

#: A burst summary is written at least this often even if the burst goes on.
MARKER_BURST_FLUSH_COUNT = 200
#: Hex longer than this is cut on the ``config_board`` line; the length is
#: always given. A ``?`` dump is additionally logged whole (``register_dump``).
MAX_LOGGED_HEX_CHARS = 512
#: The command whose reply is also logged whole as a ``register_dump`` record.
REGISTER_DUMP_COMMAND = "?"
REGISTER_DUMP_SCHEMA_VERSION = "cyton_register_dump.v1"

_lock = threading.Lock()
_burst: dict | None = None


def _stamp() -> tuple[float, str]:
    return time.monotonic(), datetime.now().isoformat(timespec="milliseconds")


def is_marker_command(command: object) -> bool:
    return str(command).startswith("`")


def _flush_locked() -> None:
    global _burst
    burst, _burst = _burst, None
    if not burst:
        return
    logger.info(
        "cyton_port marker_burst count=%d errors=%d first_mono=%.3f last_mono=%.3f "
        "first_wall=%s last_wall=%s threads=%s",
        burst["count"],
        burst["errors"],
        burst["first_mono"],
        burst["last_mono"],
        burst["first_wall"],
        burst["last_wall"],
        ",".join(sorted(burst["threads"])),
    )


def flush_marker_burst() -> None:
    with _lock:
        _flush_locked()


def _response_bytes(response: object) -> bytes:
    if response is None:
        return b""
    if isinstance(response, (bytes, bytearray)):
        return bytes(response)
    return str(response).encode("utf-8", "replace")


def log_config_board(
    command: object,
    response: object,
    *,
    started_mono: float,
    transport: str,
    error: BaseException | None = None,
) -> None:
    """Log one ``config_board`` call (see module docstring)."""

    global _burst
    mono, wall = _stamp()
    thread = threading.current_thread().name
    with _lock:
        if is_marker_command(command):
            if _burst is None:
                _burst = {
                    "count": 0, "errors": 0, "threads": set(),
                    "first_mono": started_mono, "first_wall": wall,
                }
            _burst["count"] += 1
            _burst["errors"] += int(error is not None)
            _burst["threads"].add(thread)
            _burst["last_mono"] = mono
            _burst["last_wall"] = wall
            if _burst["count"] >= MARKER_BURST_FLUSH_COUNT:
                _flush_locked()
            return
        _flush_locked()
    raw = _response_bytes(response)
    hex_text = raw.hex()
    if len(hex_text) > MAX_LOGGED_HEX_CHARS:
        hex_text = hex_text[:MAX_LOGGED_HEX_CHARS] + "..."
    logger.info(
        "cyton_port config_board cmd=%r thread=%s start_mono=%.3f end_mono=%.3f wall=%s "
        "transport=%s len=%d hex=%s%s",
        str(command),
        thread,
        started_mono,
        mono,
        wall,
        transport,
        len(raw),
        hex_text,
        f" error={type(error).__name__}: {error}" if error is not None else "",
    )
    if str(command) == REGISTER_DUMP_COMMAND:
        # Evidence logging must never change command behaviour: a failure here is reported once and swallowed, so the caller
        # never sees an exception after a `?` that already succeeded.
        try:
            _log_register_dump(
                raw,
                thread=thread,
                started_mono=started_mono,
                mono=mono,
                wall=wall,
                transport=transport,
                error=error,
            )
        except Exception as exc:  # noqa: BLE001 -- evidence only
            try:
                logger.warning(
                    # distinct event name: never mistaken for a JSON dump line
                    "cyton_port register_dump_failed error=%s: %s len=%d",
                    type(exc).__name__,
                    exc,
                    len(raw),
                )
            except Exception:  # noqa: BLE001 -- never let logging raise
                pass


def _log_register_dump(
    raw: bytes,
    *,
    thread: str,
    started_mono: float,
    mono: float,
    wall: str,
    transport: str,
    error: BaseException | None,
) -> None:
    """One whole-reply ``register_dump`` line per ``?`` (see module docstring)."""

    if not logger.isEnabledFor(logging.INFO):
        return
    # Imported lazily so this low-level logging module gains no import-time
    # dependency (cyton_registers -> cyton_settings -> impedance_methods).
    from eeg.cyton_registers import register_values_by_section

    sections, registers = register_values_by_section(raw)
    record = {
        "schema_version": REGISTER_DUMP_SCHEMA_VERSION,
        "command": REGISTER_DUMP_COMMAND,
        "thread": thread,
        "start_mono": round(float(started_mono), 3),
        "end_mono": round(float(mono), 3),
        "wall": wall,
        "transport": transport,
        "response_length": len(raw),
        "raw_response_sha256": hashlib.sha256(raw).hexdigest(),
        "end_of_transmission": b"$$$" in raw,
        "sections": sections,
        "registers": registers,
        "error": f"{type(error).__name__}: {error}" if error is not None else None,
        "raw_response_hex": raw.hex(),
    }
    logger.info("cyton_port register_dump %s", json.dumps(record, separators=(",", ":")))


def log_session_event(event: str, *, port: object, board_id: object = None, detail: str = "") -> None:
    """Log a native session open/release (or an attempt and its outcome)."""

    flush_marker_burst()
    mono, wall = _stamp()
    logger.info(
        "cyton_port session_%s port=%s board_id=%s thread=%s mono=%.3f wall=%s%s",
        event,
        port,
        board_id,
        threading.current_thread().name,
        mono,
        wall,
        f" {detail}" if detail else "",
    )


def logged_config_board(board, command: str, *, transport: str = "board_config_board"):
    """``board.config_board(command)`` with the call logged; re-raises errors."""

    started = time.monotonic()
    try:
        response = board.config_board(command)
    except BaseException as exc:
        log_config_board(command, None, started_mono=started, transport=transport, error=exc)
        raise
    log_config_board(command, response, started_mono=started, transport=transport)
    return response


__all__ = [
    "flush_marker_burst",
    "is_marker_command",
    "log_config_board",
    "log_session_event",
    "logged_config_board",
]
