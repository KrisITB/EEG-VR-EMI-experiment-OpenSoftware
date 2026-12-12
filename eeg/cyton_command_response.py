"""Fail-closed raw response handling for stopped-state Cyton commands.

BrainFlow 5.22.2 decodes the complete 4096-byte native response buffer before
slicing it to the returned response length.  This module owns the smaller
boundary needed by acknowledgement-bearing Cyton commands and never decodes
bytes which the native call did not report.
"""

from __future__ import annotations

import re
import time
from typing import Callable

import numpy
from brainflow.board_shim import BoardControllerDLL
from brainflow.exit_codes import BrainFlowExitCodes

from eeg.cyton_command_log import log_config_board


RAW_RESPONSE_CAPACITY = 4096
NATIVE_OK = BrainFlowExitCodes.STATUS_OK.value
MODE_NAMES = ("default", "debug", "analog", "digital", "marker", "BLE")

ACK_EXACT_CLEAN = "exact_frame_clean"
ACK_EXACT_CONTAMINATED = "exact_frame_with_contamination"
ACK_FRAME_MISSING = "complete_frame_missing"
ACK_FRAME_AMBIGUOUS = "complete_frame_ambiguous"
ACK_NATIVE_ERROR = "native_brainflow_error"

SD_OPEN_RESULT_OPENED = "opened"
SD_OPEN_RESULT_NOT_OPENED_FAT_PARTITION_UNAVAILABLE = (
    "not_opened_fat_partition_unavailable"
)


class CytonStoppedCommandError(RuntimeError):
    """Stopped-command failure carrying the raw evidence available so far."""

    def __init__(self, message: str, *, classification: str, evidence: dict) -> None:
        super().__init__(message)
        self.classification = classification
        self.evidence = evidence


def _raw_result(exit_code: int, raw: bytes, response_length: int, transport: str) -> dict:
    length = int(response_length)
    exact = bytes(raw[: max(0, length)])
    length_valid = 0 <= length <= RAW_RESPONSE_CAPACITY and len(exact) == length
    return {
        "command": None,
        "native_exit_code": int(exit_code),
        "response_length": length,
        "response_length_valid": length_valid,
        "raw_response_bytes": list(exact),
        "raw_response_hex": exact.hex(),
        "native_transport": transport,
        "parsed_ascii_frame": None,
        "contamination_before_frame": False,
        "contamination_before_frame_count": 0,
        "contamination_after_frame": False,
        "contamination_after_frame_count": 0,
        "acknowledgement_classification": (
            ACK_NATIVE_ERROR if int(exit_code) != NATIVE_OK else ACK_FRAME_MISSING
        ),
    }


def invoke_raw_config_board(board, command: str) -> dict:
    """Invoke BrainFlow's native config boundary and retain its exact raw bytes.

    Real ``BoardShim`` instances expose ``board_id`` and ``input_json``.  The
    small ``config_board_raw`` protocol is supported for deterministic test
    doubles.  The final fallback preserves compatibility with existing pure
    Python board doubles; it is never selected for a real BoardShim.
    """

    token = str(command)
    started = time.monotonic()
    try:
        result = _invoke_raw_config_board(board, token)
    except BaseException as exc:
        log_config_board(token, None, started_mono=started, transport="raw_config_board", error=exc)
        raise
    log_config_board(
        token,
        bytes(result["raw_response_bytes"]),
        started_mono=started,
        transport=result["native_transport"],
    )
    return result


def _invoke_raw_config_board(board, token: str) -> dict:
    if hasattr(board, "config_board_raw"):
        supplied = board.config_board_raw(token)
        if isinstance(supplied, dict):
            exit_code = int(supplied.get("native_exit_code", NATIVE_OK))
            raw = bytes(supplied.get("raw_response", b""))
            length = int(supplied.get("response_length", len(raw)))
        else:
            values = tuple(supplied)
            if len(values) == 2:
                exit_code, raw = values
                length = len(raw)
            elif len(values) == 3:
                exit_code, raw, length = values
            else:
                raise ValueError("config_board_raw must return 2 or 3 values")
            exit_code, raw, length = int(exit_code), bytes(raw), int(length)
        result = _raw_result(exit_code, raw, length, "board_test_raw_protocol")
    elif hasattr(board, "board_id") and hasattr(board, "input_json"):
        response = numpy.zeros(RAW_RESPONSE_CAPACITY).astype(numpy.ubyte)
        response_length = numpy.zeros(1).astype(numpy.int32)
        exit_code = BoardControllerDLL.get_instance().config_board(
            token.encode("utf-8"),
            response,
            response_length,
            response.size,
            board.board_id,
            board.input_json,
        )
        length = int(response_length[0])
        # Slice first.  In particular, never reproduce BoardShim 5.22.2's
        # ``response.tobytes.decode(...)[0:length]`` ordering.
        raw = response[: max(0, min(length, response.size))].tobytes()
        result = _raw_result(exit_code, raw, length, "brainflow_native_config_board")
    else:
        response = board.config_board(token)
        if response is None:
            raw = b""
        elif isinstance(response, bytes):
            raw = response
        else:
            raw = str(response).encode("utf-8")
        result = _raw_result(NATIVE_OK, raw, len(raw), "python_board_test_fallback")
    result["command"] = token
    return result


def reply_ends_with_terminator(raw: bytes | bytearray | None) -> bool:
    """True only when a `//` reply is a real board answer: its bytes end `$$$`.

    One definition shared by the SD-close probe (``board.py``) and the
    impedance residue sync. Stream residue (``0xA0`` frames) never ends `$$$`.
    """

    return bytes(raw or b"").rstrip(b"\r\n \x00").endswith(b"$$$")


def _raw_bytes(evidence: dict) -> bytes:
    return bytes(evidence.get("raw_response_bytes") or ())


def _classify_matches(evidence: dict, matches: list[tuple[int, int, bytes]]) -> dict:
    result = dict(evidence)
    if result["native_exit_code"] != NATIVE_OK or not result["response_length_valid"]:
        result["acknowledgement_classification"] = ACK_NATIVE_ERROR
        return result
    if not matches:
        result["acknowledgement_classification"] = ACK_FRAME_MISSING
        return result
    if len(matches) != 1:
        result["acknowledgement_classification"] = ACK_FRAME_AMBIGUOUS
        return result

    start, end, frame = matches[0]
    raw = _raw_bytes(result)
    before = start
    after = len(raw) - end
    result.update({
        "parsed_ascii_frame": frame.decode("ascii"),
        "contamination_before_frame": before > 0,
        "contamination_before_frame_count": before,
        "contamination_after_frame": after > 0,
        "contamination_after_frame_count": after,
        "acknowledgement_classification": (
            ACK_EXACT_CONTAMINATED if before or after else ACK_EXACT_CLEAN
        ),
    })
    return result


def _is_response_ascii_byte(value: int) -> bool:
    return value in (9, 10, 13) or 32 <= value <= 126


def _has_strict_frame_boundaries(raw: bytes, start: int, end: int) -> bool:
    """Allow only non-ASCII stream residue before one terminal ASCII frame."""

    return end == len(raw) and all(
        not _is_response_ascii_byte(value) for value in raw[:start]
    )


def _mode_matches(
    raw: bytes,
    documented_prefix: bytes,
    allowed_modes: tuple[str, ...],
) -> list[tuple[int, int, bytes, bytes]]:
    """Find complete mode frames without extracting them from ASCII substrings."""

    names = b"|".join(re.escape(name.encode("ascii")) for name in allowed_modes)
    pattern = re.compile(
        rb"(?:Success: |"
        + re.escape(documented_prefix)
        + rb")(?P<mode>"
        + names
        + rb")\$\$\$"
    )
    found = []
    for start, end, frame in _ascii_terminated_runs(raw):
        match = pattern.fullmatch(frame)
        if match is not None:
            found.append((start, end, frame, match.group("mode")))
    if len(found) == 1 and not _has_strict_frame_boundaries(
        raw, found[0][0], found[0][1]
    ):
        return []
    return found


def _parse_mode_response(
    evidence: dict,
    documented_prefix: bytes,
    allowed_modes: tuple[str, ...],
) -> dict:
    found = _mode_matches(_raw_bytes(evidence), documented_prefix, allowed_modes)
    result = _classify_matches(
        evidence,
        [(start, end, frame) for start, end, frame, _mode in found],
    )
    result["board_mode"] = (
        found[0][3].decode("ascii") if len(found) == 1 else None
    )
    return result


def parse_mode_query_response(evidence: dict) -> dict:
    return _parse_mode_response(evidence, b"Board mode is ", MODE_NAMES)


def parse_marker_set_response(evidence: dict) -> dict:
    return _parse_mode_response(evidence, b"Board mode set to ", ("marker",))


def parse_default_set_response(evidence: dict) -> dict:
    return _parse_mode_response(evidence, b"Board mode set to ", ("default",))


def _parse_sd_open_known_failure(frame: bytes) -> str | None:
    """Recognize source-defined v3.1.2 failures that prove no SD file opened."""

    text = frame.decode("ascii").removesuffix("$$$")
    lines = text.splitlines()
    fat_line = (
        "Could not find FAT16/FAT32 partition. Make sure you've formatted the card"
    )
    if lines == [fat_line] or lines == [
        "initialization failed. Things to check:",
        "* is a card is inserted?",
        fat_line,
    ]:
        return SD_OPEN_RESULT_NOT_OPENED_FAT_PARTITION_UNAVAILABLE
    return None


def parse_sd_open_response(evidence: dict) -> dict:
    raw = _raw_bytes(evidence)
    matches = []
    filenames = []
    open_results = []
    pattern = re.compile(
        rb"(?m)^Corresponding SD file "
        rb"(?P<filename>OBCI_[0-9A-F]{2}\.TXT)\r?$"
    )
    for start, end, frame in _ascii_terminated_runs(raw):
        found = list(pattern.finditer(frame.removesuffix(b"$$$")))
        known_failure = _parse_sd_open_known_failure(frame)
        if len(found) == 1 and _has_strict_frame_boundaries(raw, start, end):
            matches.append((start, end, frame))
            filenames.append(found[0].group("filename"))
            open_results.append(SD_OPEN_RESULT_OPENED)
        elif len(found) > 1:
            # Preserve ambiguity even though it occurs within one complete frame.
            matches.extend((start, end, frame) for _match in found)
        elif known_failure is not None and _has_strict_frame_boundaries(raw, start, end):
            matches.append((start, end, frame))
            open_results.append(known_failure)
    result = _classify_matches(evidence, matches)
    result["sd_open_result"] = (
        open_results[0] if len(matches) == 1 and len(open_results) == 1 else None
    )
    result["obci_filename"] = (
        filenames[0].decode("ascii")
        if result["sd_open_result"] == SD_OPEN_RESULT_OPENED and len(filenames) == 1
        else None
    )
    return result


def _ascii_terminated_runs(raw: bytes) -> list[tuple[int, int, bytes]]:
    """Return maximal valid-ASCII runs terminated by ``$$$`` without deletion."""

    runs: list[tuple[int, int, bytes]] = []
    start: int | None = None
    index = 0
    while index < len(raw):
        if not _is_response_ascii_byte(raw[index]):
            start = None
            index += 1
            continue
        if start is None:
            start = index
        if raw[index:index + 3] == b"$$$":
            end = index + 3
            runs.append((start, end, raw[start:end]))
            start = end
            index = end
            continue
        index += 1
    return runs


def _parse_sd_close_frame(frame: bytes) -> tuple[str, dict | None] | None:
    text = frame.decode("ascii").removesuffix("$$$")
    if re.fullmatch(r"No open file to close(?:\r?\n)?", text) is not None:
        return "no_open_file", None

    lines = text.splitlines()
    if len(lines) < 4:
        return None
    required = (
        re.fullmatch(r"Total Elapsed Time: ([0-9]+) mS", lines[0]),
        re.fullmatch(r"Max write time: ([0-9]+) uS", lines[1]),
        re.fullmatch(r"Min write time: ([0-9]+) uS", lines[2]),
        re.fullmatch(r"Overruns: ([0-9]+)", lines[3]),
    )
    if any(match is None for match in required):
        return None

    elapsed, maximum, minimum, overruns = (
        int(match.group(1)) for match in required if match is not None
    )
    overrun_rows: list[dict[str, int]] = []
    if len(lines) > 4:
        if lines[4] != "fileBlock,micros" or len(lines) == 5:
            return None
        for row in lines[5:]:
            match = re.fullmatch(r"([0-9]+),([0-9]+)", row)
            if match is None:
                return None
            overrun_rows.append({
                "file_block": int(match.group(1)),
                "micros": int(match.group(2)),
            })
        if overruns == 0 or len(overrun_rows) != min(overruns, 20):
            return None

    return "closed_with_statistics", {
        "total_elapsed_ms": elapsed,
        "max_write_us": maximum,
        "min_write_us": minimum,
        "overruns": overruns,
        "overrun_rows": overrun_rows,
    }


def parse_sd_close_response(evidence: dict) -> dict:
    raw = _raw_bytes(evidence)
    matches = []
    parsed = []
    for start, end, frame in _ascii_terminated_runs(raw):
        close = _parse_sd_close_frame(frame)
        if close is not None and _has_strict_frame_boundaries(raw, start, end):
            matches.append((start, end, frame))
            parsed.append(close)
    result = _classify_matches(evidence, matches)
    result["close_result"] = parsed[0][0] if len(parsed) == 1 else None
    result["close_statistics"] = parsed[0][1] if len(parsed) == 1 else None
    return result


SD_CLOSE_STATISTICS_HEADER = b"Total Elapsed Time: "

# One template per line of the firmware's close-statistics reply: literal text
# and ``None`` for an unsigned decimal field.
_SD_CLOSE_HEADER_TEMPLATES: tuple[tuple[str | None, ...], ...] = (
    ("Total Elapsed Time: ", None, " mS"),
    ("Max write time: ", None, " uS"),
    ("Min write time: ", None, " uS"),
    ("Overruns: ", None),
)
_SD_CLOSE_OVERRUN_TITLE = ("fileBlock,micros",)
_SD_CLOSE_OVERRUN_ROW = (None, ",", None)


def _line_fits_template(line: str, template: tuple[str | None, ...], *, partial: bool) -> bool:
    """True when ``line`` is the whole template (or, if ``partial``, a prefix of it)."""

    position = 0
    for part in template:
        if position == len(line):
            return partial
        if part is None:
            digits = re.match(r"[0-9]+", line[position:])
            if digits is None:
                return False
            position += digits.end()
            if position == len(line) and partial:
                return True
        else:
            rest = line[position:]
            if rest.startswith(part):
                position += len(part)
            elif partial and part.startswith(rest):
                return True
            else:
                return False
    return position == len(line)


def _sd_close_partial_reply(evidence: dict | None) -> tuple[list[str], str, bool, int | None] | None:
    """The unframed `j` reply split into its valid complete lines and its last line.

    None unless the transport itself succeeded (no invocation error, native OK,
    length valid), no frame was found (``complete_frame_missing``), and the raw
    bytes are ASCII, contain no ``$$$``, START with the complete
    ``Total Elapsed Time: `` label, and every COMPLETE line is valid and in order.
    Returns ``(lines, tail, tail_unfinished, overruns)``.
    """

    if not isinstance(evidence, dict) or evidence.get("invocation_error"):
        return None
    if int(evidence.get("native_exit_code", NATIVE_OK) or 0) != NATIVE_OK:
        return None
    if evidence.get("response_length_valid") is False:
        return None
    if evidence.get("acknowledgement_classification") != ACK_FRAME_MISSING:
        return None
    raw = _raw_bytes(evidence)
    if not raw.startswith(SD_CLOSE_STATISTICS_HEADER) or b"$$$" in raw:
        return None
    if not all(_is_response_ascii_byte(value) for value in raw):
        return None
    pieces = raw.decode("ascii").split("\n")
    complete, tail = pieces[:-1], pieces[-1]
    # A CR on the unfinished last line is the firmware's line ending with its
    # LF lost: allowed ONLY after a complete line (never after a partial one,
    # and never after a partial `$$$`). Otherwise the bytes are not a
    # byte-exact prefix of a valid reply.
    tail_has_cr = tail.endswith("\r")
    tail = tail.removesuffix("\r")
    lines = [line.removesuffix("\r") for line in complete]
    if any("\r" in line for line in lines) or "\r" in tail:
        return None

    overruns: int | None = None
    for number, line in enumerate(lines):
        if number < len(_SD_CLOSE_HEADER_TEMPLATES):
            if not _line_fits_template(line, _SD_CLOSE_HEADER_TEMPLATES[number], partial=False):
                return None
            if number == 3:
                overruns = int(line.removeprefix("Overruns: "))
        elif number == 4:
            if not overruns or line != _SD_CLOSE_OVERRUN_TITLE[0]:
                return None
        else:
            if not _line_fits_template(line, _SD_CLOSE_OVERRUN_ROW, partial=False):
                return None
            if number - 4 > min(int(overruns or 0), 20):
                return None
    return lines, tail, not tail_has_cr, overruns


def _sd_close_tail_fits(next_line: int, tail: str, partial: bool, overruns: int | None) -> bool:
    """True when ``tail`` is (a prefix of) the line expected after ``next_line`` complete lines."""

    if next_line < len(_SD_CLOSE_HEADER_TEMPLATES):
        return _line_fits_template(tail, _SD_CLOSE_HEADER_TEMPLATES[next_line], partial=partial)
    # ``$$$`` itself is rejected above, so a CR after a terminator prefix never fits.
    terminator_prefix = partial and "$$$".startswith(tail)
    if next_line == 4:
        if not overruns:
            return terminator_prefix
        return _line_fits_template(tail, _SD_CLOSE_OVERRUN_TITLE, partial=partial)
    rows_seen = next_line - 5
    rows_expected = min(int(overruns or 0), 20)
    if rows_seen >= rows_expected:
        return terminator_prefix
    return _line_fits_template(tail, _SD_CLOSE_OVERRUN_ROW, partial=partial)


def sd_close_reply_cut_off_statistics(evidence: dict | None) -> bool:
    """PROPOSED extension: a `j` reply cut off inside a valid close-statistics frame.

    True only when the transport itself succeeded (no invocation error, native
    OK, length valid), no frame was found (``complete_frame_missing``), and the
    raw bytes are ASCII, contain no ``$$$``, START with the complete
    ``Total Elapsed Time: `` label, and are a byte-exact prefix of a frame
    ``_parse_sd_close_frame`` would accept (every complete line valid in order,
    the last partial line a prefix of the next valid line or of ``$$$``).
    Silence, a framed reply, a native error and any other bytes are NOT a
    cut-off. A cut-off reply is never a confirmed close.
    """

    parts = _sd_close_partial_reply(evidence)
    if parts is None:
        return False
    lines, tail, partial, overruns = parts
    return _sd_close_tail_fits(len(lines), tail, partial, overruns)


# Printable ASCII a single damaged byte is compared against (CR/LF excluded:
# a damaged line ending is never repaired into a line break).
_SD_CLOSE_REPAIR_CHARACTERS = "".join(chr(code) for code in range(0x20, 0x7F))


def sd_close_reply_cut_off_corrupted_statistics(evidence: dict | None) -> bool:
    """a `j` reply cut off AND with ONE damaged byte in its last, unfinished line.

    The (Run 4) such a reply
    takes the same lost-reply path as a silent or cut-off one. True only
    when every condition of ``sd_close_reply_cut_off_statistics`` holds for the
    transport, the header and every COMPLETE line, the last line is unfinished
    (no CR), it is NOT a valid prefix itself, and replacing exactly one of its
    characters makes it a valid prefix of the expected line (never a completed
    ``$$$`` frame). Damage inside an earlier complete line, two damaged bytes,
    non-ASCII bytes, a framed reply, a native error or a reply that does not
    start with the header are NOT this shape. Never a confirmed close.
    """

    parts = _sd_close_partial_reply(evidence)
    if parts is None:
        return False
    lines, tail, partial, overruns = parts
    if not partial or not tail or _sd_close_tail_fits(len(lines), tail, partial, overruns):
        return False
    for position, damaged in enumerate(tail):
        for candidate in _SD_CLOSE_REPAIR_CHARACTERS:
            if candidate == damaged:
                continue
            repaired = tail[:position] + candidate + tail[position + 1:]
            if "$$$" in repaired:
                continue
            if _sd_close_tail_fits(len(lines), repaired, partial, overruns):
                return True
    return False


# The board's radio-buffer overflow handler wrote this text into the `j` reply
# instead of the close statistics (seen 2026-12-06, twice; board firmware text).
SD_CLOSE_OVERFLOW_RESET_TEXT = (
    b"Failure: Board RFduino buffer overflowed. Soft reset command sent to Board.$$$"
)


def sd_close_reply_overflow_reset(evidence: dict | None) -> bool:
    """a `j` reply that STARTS with the board's buffer-overflow / soft-reset text.

    True only when the transport itself succeeded (no invocation error, native
    OK, length valid), the reply is not a framed one, and the raw bytes are
    ASCII and START with the exact overflow text ``SD_CLOSE_OVERFLOW_RESET_TEXT``.
    Whatever follows it (nothing, or part of the close statistics) is not
    judged. Silence, a framed reply, a native error and any other bytes are NOT
    this shape. It is never a confirmed close.
    """

    if not isinstance(evidence, dict) or evidence.get("invocation_error"):
        return False
    if int(evidence.get("native_exit_code", NATIVE_OK) or 0) != NATIVE_OK:
        return False
    if evidence.get("response_length_valid") is False:
        return False
    if evidence.get("acknowledgement_classification") in {
        ACK_EXACT_CLEAN,
        ACK_EXACT_CONTAMINATED,
        ACK_NATIVE_ERROR,
    }:
        return False
    raw = _raw_bytes(evidence)
    if not raw.startswith(SD_CLOSE_OVERFLOW_RESET_TEXT):
        return False
    return all(_is_response_ascii_byte(value) for value in raw)


PARSERS: dict[str, Callable[[dict], dict]] = {
    "mode_query": parse_mode_query_response,
    "marker_set": parse_marker_set_response,
    "default_set": parse_default_set_response,
    "sd_open": parse_sd_open_response,
    "sd_close": parse_sd_close_response,
}


def capture_stopped_response(board, command: str, response_kind: str) -> dict:
    try:
        parser = PARSERS[response_kind]
    except KeyError as exc:
        raise ValueError(f"Unsupported stopped-response kind: {response_kind}") from exc
    return parser(invoke_raw_config_board(board, command))


def response_is_framed(evidence: dict) -> bool:
    return evidence.get("acknowledgement_classification") in {
        ACK_EXACT_CLEAN,
        ACK_EXACT_CONTAMINATED,
    }
