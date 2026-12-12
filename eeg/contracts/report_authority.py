"""Shared identities for the six report-authority slots.

The dataset binder (``eeg.extraction.report_authority``) writes the slots and the
report finality gate (``eeg.reports.finality``) reads them; both take the slot
ids, the placeholder words and the freeze-citation form from here so the two
sides cannot drift.
"""

from __future__ import annotations

import re
from typing import Any

from eeg.device_state import board_identity_kind


REPORT_AUTHORITY_SLOT_IDS = (
    "FINAL_METHODOLOGY_AUTHORITY",
    "APPROVED_SETTLING_DURATION",
    "FINAL_IMPEDANCE_CONTACT_AUTHORITY",
    "FINAL_HARDWARE_IDENTITIES",
    "FINAL_SOFTWARE_SOURCE_DEPENDENCY_FREEZE",
    "DEFERRED_SD_OVERNIGHT_COLLECTION_METHODOLOGY",
)

FROZEN = "FROZEN"
UNBOUND = "UNBOUND"

#: A hardware identity the software cannot read and records honestly as such
#: (pm137 (A), review F4): never blocks, never compared.
NOT_AVAILABLE = "not_available"
DONGLE_FIRMWARE_NOT_AVAILABLE_REASON = (
    "The software has no read of the OpenBCI USB dongle's own firmware version "
    "(the board's firmware query 'V' answers for the Cyton, not the dongle); "
    "recorded as not available, never compared"
)

#: A binding containing any of these (case-insensitive substring) is not a binding.
PLACEHOLDER_TOKENS = ("NOT_YET", "PENDING", "TODO", "TBD")

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


#: What each freeze-record ``hardware_identities`` field means on a Run manifest:
#: ``operational_metadata.devices.<block>.<field>``. The ONE place both sides of the
#: comparison are defined (M1 integration).
#:
#: - ``board_id`` is the EEG board identity the protocol signature recorded
#:   (``device_identity.board_identity`` = the live ``eeg_device`` hardware identifier,
#:   i.e. the serial port path, ``EMULATOR`` for the emulator). Its Run-side twin is the
#:   port the board was opened on, ``devices.eeg.serial_port`` -- never the BrainFlow
#:   board id. Both are compared by kind only (``eeg.device_state.board_identity_kind``:
#:   connected board vs emulator), the same rule as the signature's own currency check.
#:   The dongle USB serial, compared exactly, pins the USB DONGLE, not the board: a
#:   different Cyton paired with the same dongle and running the same firmware cannot
#:   be told apart by any of these fields (``eeg.board`` ``_continuation_board_identity``
#:   says the same: it proves the board id, firmware and dongle, not the Cyton).
#: - ``firmware``/``dongle_usb_serial`` come from the board manager on both sides
#:   (``firmware_identity.identity`` and ``hardware_identity()["dongle_usb_serial"]``).
#: - ``quest_serial``/``quest_build`` come from the live VR device identifier and the
#:   one bounded ``getprop ro.build.fingerprint`` on both sides.
#: - ``quest_browser_version`` (pm137 (A), review F4) is the ``com.oculus.browser``
#:   versionName (one bounded ``dumpsys package``) on both sides, compared exactly.
#: - ``dongle_firmware`` is ``not_available`` (with ``dongle_firmware_reason``) on both
#:   sides and is deliberately NOT in this table: it is never compared.
FREEZE_HARDWARE_RUN_FIELDS = {
    "board_id": ("eeg", "serial_port"),
    "firmware": ("eeg", "firmware_version"),
    "dongle_usb_serial": ("eeg", "dongle_usb_serial"),
    "quest_serial": ("headset", "quest_serial"),
    "quest_build": ("headset", "quest_build"),
    "quest_browser_version": ("headset", "quest_browser_version"),
}


def compared_hardware_identity(field: str, value: Any) -> str | None:
    """A hardware identity value as it is COMPARED (freeze record vs live, freeze
    record vs Run manifest). ``None`` when absent or empty."""

    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    if field == "board_id":
        return board_identity_kind(text)
    return text


def is_digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def binding_has_placeholder(binding: object) -> bool:
    if not isinstance(binding, str) or not binding.strip():
        return True
    upper = binding.upper()
    return any(token in upper for token in PLACEHOLDER_TOKENS)


def freeze_citation(freeze_record_digest: str) -> str:
    """The suffix every bound slot's binding ends with."""

    return f"freeze {freeze_record_digest}"


__all__ = [
    "DONGLE_FIRMWARE_NOT_AVAILABLE_REASON",
    "FREEZE_HARDWARE_RUN_FIELDS",
    "NOT_AVAILABLE",
    "FROZEN",
    "PLACEHOLDER_TOKENS",
    "REPORT_AUTHORITY_SLOT_IDS",
    "UNBOUND",
    "binding_has_placeholder",
    "compared_hardware_identity",
    "freeze_citation",
    "is_digest",
]
