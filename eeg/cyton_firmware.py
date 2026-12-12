"""Prepared-session Cyton firmware identity query helpers."""

from __future__ import annotations

import re
import time
from typing import Callable

from eeg.cyton_command_log import logged_config_board


# HUMAN RESEARCHER DECISION (category 1) there is NO manual
# firmware-evidence fallback. When the automatic firmware query cannot
# establish exactly one semantic version, the firmware identity is recorded
# automatically as the literal UNKNOWN, and impedance evaluability does NOT
# mark estimates not-evaluable merely because firmware is UNKNOWN. Impedance
# thresholds and all other QC policy are unchanged.
FIRMWARE_UNKNOWN = "UNKNOWN"
FIRMWARE_STATUS_DEFAULTED_UNKNOWN = "defaulted_unknown"
FIRMWARE_QUERY_COMMAND = "V"
FIRMWARE_QUERY_MAX_ATTEMPTS = 3
FIRMWARE_QUERY_RETRY_DELAY_S = 0.1
_VERSION_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])v(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?![\d.])",
    re.IGNORECASE,
)


def parsed_firmware_versions(raw_response: object) -> set[str]:
    """Return the unique semantic firmware versions present in a response."""

    raw = "" if raw_response is None else str(raw_response)
    return {
        f"v{int(match.group('major'))}.{int(match.group('minor'))}.{int(match.group('patch'))}"
        for match in _VERSION_PATTERN.finditer(raw)
    }


def query_prepared_cyton_firmware(
    board,
    *,
    max_attempts: int = FIRMWARE_QUERY_MAX_ATTEMPTS,
    retry_delay_s: float = FIRMWARE_QUERY_RETRY_DELAY_S,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Query firmware through an already-prepared, stopped BrainFlow BoardShim."""

    attempts = max(1, min(int(max_attempts), FIRMWARE_QUERY_MAX_ATTEMPTS))
    delay_s = max(0.0, min(float(retry_delay_s), FIRMWARE_QUERY_RETRY_DELAY_S))
    raw_responses: list[str] = []
    query_errors: list[str | None] = []
    outcome_reason = "no_parseable_version"

    for attempt in range(1, attempts + 1):
        try:
            response = logged_config_board(board, FIRMWARE_QUERY_COMMAND)
            raw = "" if response is None else str(response)
            error = None
        except Exception as exc:  # A firmware identity failure must not reset or abort the board.
            raw = ""
            error = f"{type(exc).__name__}: {exc}"
        raw_responses.append(raw)
        query_errors.append(error)
        versions = parsed_firmware_versions(raw)

        if len(versions) == 1:
            identity = next(iter(versions))
            return {
                "status": "established",
                "firmware_query_status": "established",
                "identity": identity,
                "source_reference": "prepared BoardShim config_board('V') response",
                "recorded_by": "automatic_connection_setup",
                "physical_query_performed": True,
                "query_command": FIRMWARE_QUERY_COMMAND,
                "query_attempts": attempt,
                "raw_response": raw,
                "raw_responses": raw_responses,
                "query_errors": query_errors,
                "outcome_reason": "one_unique_semantic_version",
            }

        if len(versions) > 1:
            outcome_reason = "conflicting_versions"
            break

        outcome_reason = "empty_response" if not raw else "no_parseable_version"
        if attempt < attempts:
            sleep(delay_s)

    return {
        "status": "not_established",
        "firmware_query_status": "not_established",
        "identity": None,
        "source_reference": "prepared BoardShim config_board('V') response",
        "recorded_by": "automatic_connection_setup",
        "physical_query_performed": True,
        "query_command": FIRMWARE_QUERY_COMMAND,
        "query_attempts": len(raw_responses),
        "raw_response": raw_responses[-1] if raw_responses else "",
        "raw_responses": raw_responses,
        "query_errors": query_errors,
        "outcome_reason": outcome_reason,
    }


def default_unknown_firmware_identity(result: dict) -> dict:
    """Return ``result`` unchanged if established, else the automatic UNKNOWN record.

    ``firmware_query_status`` keeps the truthful query outcome (``not_established``);
    ``status`` becomes ``defaulted_unknown`` and ``identity`` the literal UNKNOWN.
    """

    if result.get("status") == "established":
        return result
    return {
        **result,
        "status": FIRMWARE_STATUS_DEFAULTED_UNKNOWN,
        "identity": FIRMWARE_UNKNOWN,
        "recorded_by": "automatic_default_unknown",
    }


__all__ = [
    "FIRMWARE_UNKNOWN",
    "FIRMWARE_STATUS_DEFAULTED_UNKNOWN",
    "default_unknown_firmware_identity",
    "FIRMWARE_QUERY_COMMAND",
    "FIRMWARE_QUERY_MAX_ATTEMPTS",
    "FIRMWARE_QUERY_RETRY_DELAY_S",
    "parsed_firmware_versions",
    "query_prepared_cyton_firmware",
]
