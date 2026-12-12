"""Read-only Cyton+Daisy ADS1299 register readback (the ``?`` query).

Source of the wire format (no real Cyton+Daisy ``?`` capture exists in this
repository as, so the parser is written against the firmware
source that the repository already pins elsewhere --
``eeg/technical_validation/cyton_daisy_timing.py``)

    OpenBCI/OpenBCI_Cyton_Library @ 24e1c4269b60c3bec6d831bca03cae42f267b3c6
    OpenBCI_32bit_Library.cpp
      * ``case OPENBCI_MISC_QUERY_REGISTER_SETTINGS`` (``'?'``) calls
        ``printAllRegisters`` only ``if (!streaming)`` -- the firmware
        silently ignores ``?`` while the stream runs, so the stream must be
        stopped for the query.
      * ``printAllRegisters`` prints ``"\\n"``, ``"Board ADS Registers"``
        ``printADSregisters(BOARD_ADS)``, then (Daisy present) ``"\\n"``,
        ``"Daisy ADS Registers"``, ``printADSregisters(DAISY_ADS)``, then
        ``"\\n"``, ``"LIS3DH Registers"``, the LIS3DH dump, and ``"$$$"``.
      * ``RREGS`` in verbosity mode prints one line per register:
        ``<NAME>, <addr hex2>, <value hex2>, b7, b6, b5, b4, b3, b2, b1, b0``
        (``printHex`` = lowercase ``itoa(..., HEX)`` zero-padded to 2).
      * ``boardReset`` always calls
        ``configureLeadOffDetection(LOFF_MAG_6NA, LOFF_FREQ_31p2HZ)``, so the
        ``LOFF`` frequency bits read 31.2 Hz on every healthy board. The
        frequency bits alone therefore never mean "excitation on"; excitation
        is on for a channel only when its ``LOFF_SENSP``/``LOFF_SENSN`` bit is
        set (``changeChannelLeadOffDetect``).

Register addresses and bit fields: TI ADS1299 datasheet register map (the
firmware's ``OpenBCI_32bit_Library_Definitions.h`` uses the same addresses).

A dump that is incomplete, inconsistent (value hex disagrees with its own bit
list, address disagrees with its name, duplicate register) or absent is a
parse failure. Callers must report that as *unknown*, never as "off".
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Iterable

from eeg.cyton_settings import (
    ADS1299ChannelSettings,
    CYTON_DAISY_SELECTORS,
    GAIN_TO_ORDINAL,
    INPUT_TYPE_TO_ORDINAL,
)


REGISTER_QUERY_COMMAND = "?"
REGISTER_READBACK_SOURCE = "register_readback"
FIRMWARE_SOURCE_REFERENCE = {
    "repository": "OpenBCI/OpenBCI_Cyton_Library",
    "commit": "24e1c4269b60c3bec6d831bca03cae42f267b3c6",
    "path": "OpenBCI_32bit_Library.cpp",
    "functions": ["printAllRegisters", "printADSregisters", "RREGS", "printRegisterName"],
}

ADS_REGISTER_ADDRESSES: dict[str, int] = {
    "ADS_ID": 0x00,
    "CONFIG1": 0x01,
    "CONFIG2": 0x02,
    "CONFIG3": 0x03,
    "LOFF": 0x04,
    **{f"CH{index}SET": 0x04 + index for index in range(1, 9)},
    "BIAS_SENSP": 0x0D,
    "BIAS_SENSN": 0x0E,
    "LOFF_SENSP": 0x0F,
    "LOFF_SENSN": 0x10,
    "LOFF_FLIP": 0x11,
    "LOFF_STATP": 0x12,
    "LOFF_STATN": 0x13,
    "GPIO": 0x14,
    "MISC1": 0x15,
    "MISC2": 0x16,
    "CONFIG4": 0x17,
}
#: (operator, ledger) the ADS1299 global
#: registers every configuration readback compares, on both chips.
GLOBAL_REGISTER_NAMES: tuple[str, ...] = ("CONFIG1", "CONFIG2", "CONFIG3", "CONFIG4", "LOFF")

#: The values the Experiment 1 Cyton+Daisy configuration requires. The
#: software never writes a global register: it sends only ``x``/``z`` channel
#: commands (which touch CHnSET, BIAS_SENSP/N, MISC1, LOFF_SENSP/N), board-mode
#: and query commands, and never ``~`` (sample rate), test-signal or lead-off
#: magnitude commands (``eeg/board.py`` ``RADIO_LINK_STATE_COVERAGE`` /
#: ``RADIO_LINK_SETTINGS_NEVER_SENT``). So the required values are what
#: firmware v3.1.2 (OpenBCI_Cyton_Library @ 24e1c42) leaves after its soft
#: reset (``v``, sent by BrainFlow at session prepare)
#:   * CONFIG1: ``initialize_ads`` writes 0xB6 to the board chip (250 SPS,
#:     clock output on for the Daisy) when a Daisy is present; the Daisy chip
#:     keeps its datasheet reset value 0x96 (250 SPS, clock output off).
#:   * CONFIG2: never written; ADS1299 datasheet reset 0xC0 (internal test
#:     signal off). 0xD0 would mean the internal test signal is on.
#:   * CONFIG3: ``initialize_ads`` writes 0xEC to both chips (internal
#:     reference buffer on, BIAS reference internal, BIAS buffer on). The
#:     whole byte is compared, including bit 0: that is the read-only
#:     BIAS_STAT bit, which can only assert with BIAS lead-off sensing
#:     (CONFIG3 bit 1) and the lead-off comparators (CONFIG4 bit 1) on --
#:     both are off in the required values, so a strict compare cannot
#:     reject a healthy board (counted 0 of about 210 real
#:     readbacks with it set).
#:   * CONFIG4: never written; datasheet reset 0x00 (continuous conversion,
#:     lead-off comparators off).
#:   * LOFF: ``boardReset`` -> ``configureLeadOffDetection(LOFF_MAG_6NA,
#:     LOFF_FREQ_31p2HZ)`` = 0x02 on both chips (95 % comparator threshold,
#:     6 nA, 31.2 Hz; the impedance method's required values,
#:     ``eeg/impedance.py`` REQUIRED_LEAD_OFF_*).
#: Every real Cyton+Daisy dump in the repository reads exactly these values
#: (``docs/coordination/hardware_session_5/registers/``).
REQUIRED_GLOBAL_REGISTERS: dict[str, dict[str, int]] = {
    "board": {"CONFIG1": 0xB6, "CONFIG2": 0xC0, "CONFIG3": 0xEC, "CONFIG4": 0x00, "LOFF": 0x02},
    "daisy": {"CONFIG1": 0x96, "CONFIG2": 0xC0, "CONFIG3": 0xEC, "CONFIG4": 0x00, "LOFF": 0x02},
}
#: Operator advice for any stop: no ``x``/``z`` command writes these
#: registers, so re-sending the channel settings (configuration recovery)
#: cannot fix them; the board's own reset at power-on does.
#: The same order of steps as the radio-link failure text
#: (``eeg.board.BrainFlowManager._radio_link_failure_message``); the
#: text has extra words (the card recording is safe; Re-arm and resume).
BOARD_POWER_CYCLE_STEPS = (
    "Set EEG to Off in the side panel. Switch the EEG board off and on again. Set EEG back to Real."
)
GLOBAL_REGISTER_POWER_CYCLE_ADVICE = (
    "Re-sending the channel settings cannot fix the board-wide register values named above. "
    + BOARD_POWER_CYCLE_STEPS
)
#: Operator advice for a channel-setting difference only: configuration
#: recovery re-sends the channel settings and proves them with its own ``?``.
CHANNEL_SETTINGS_RECOVERY_ADVICE = (
    "Use Recover frozen channel configuration: it re-sends the channel settings and "
    "reads them back to confirm them."
)
#: Operator text for a ``?`` reply that is missing or cannot be parsed (the
#: parser error is kept in the evidence, never shown here).
UNREADABLE_READBACK_MESSAGE = (
    "The EEG board did not return a readable copy of its settings, so they could not be confirmed. "
    + BOARD_POWER_CYCLE_STEPS
)

#: Operator text when the board's ``?`` reply still carries text after the
#: register dump on the re-read (PM ruling pm339 Q4, plan C1): an unexpected
#: board message means its settings cannot be trusted, so Arm is refused with
#: the power-cycle steps. A refusal to start, not a data rule.
TRAILING_REPLY_MESSAGE = (
    "The EEG board sent an unexpected message after its settings, so they cannot be trusted. "
    + BOARD_POWER_CYCLE_STEPS
)
#: Settle time before the drain and the single re-read when a ``?`` reply has
#: text after the dump (plan C1 fix 1), and before the drain that precedes a
#: ``?`` sent after an ``x``/``z`` burst (plan C1 fix 2). Engineering timing,
#: not a QC threshold.
REGISTER_SETTLE_S = 1.0

GLOBAL_REGISTER_CHIP_LABELS = {
    "board": "Cyton board chip (channels 1-8)",
    "daisy": "Daisy chip (channels 9-16)",
}

BOARD_SECTION = "Board ADS Registers"
DAISY_SECTION = "Daisy ADS Registers"
LIS3DH_SECTION = "LIS3DH Registers"

ORDINAL_TO_GAIN = {int(ordinal): gain for gain, ordinal in GAIN_TO_ORDINAL.items()}
ORDINAL_TO_INPUT_TYPE = {int(ordinal): name for name, ordinal in INPUT_TYPE_TO_ORDINAL.items()}
LOFF_FREQUENCY = {0: "dc", 1: "7.8Hz", 2: "31.2Hz", 3: "fDR/4"}
LOFF_CURRENT = {0: "6nA", 1: "24nA", 2: "6uA", 3: "24uA"}

_LINE = re.compile(
    r"^(?P<name>[A-Z0-9_]+), (?P<addr>[0-9a-fA-F]{2}), (?P<value>[0-9a-fA-F]{2}),"
    r" (?P<bits>[01](?:, [01]){7})$"
)


class RegisterDumpError(ValueError):
    """The ``?`` response could not be parsed into a complete, consistent dump."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _decode(raw: bytes | str) -> str:
    if isinstance(raw, str):
        return raw
    # latin-1 never raises: stray stream bytes stay visible as non-matching
    # characters instead of aborting the whole parse.
    return bytes(raw).decode("latin-1")


def _parse_section(lines: list[str], section: str) -> dict[str, int]:
    registers: dict[str, int] = {}
    for line in lines:
        match = _LINE.match(line)
        if match is None:
            raise RegisterDumpError(f"{section}: unparseable register line {line[:80]!r}")
        name = match.group("name")
        if name not in ADS_REGISTER_ADDRESSES:
            raise RegisterDumpError(f"{section}: unknown register name {name!r}")
        address = int(match.group("addr"), 16)
        value = int(match.group("value"), 16)
        bits = [int(bit) for bit in match.group("bits").split(", ")]
        if address != ADS_REGISTER_ADDRESSES[name]:
            raise RegisterDumpError(f"{section}: {name} reported at address {address:#04x}")
        if value != int("".join(str(bit) for bit in bits), 2):
            raise RegisterDumpError(f"{section}: {name} hex {value:#04x} disagrees with its bit list")
        if name in registers:
            raise RegisterDumpError(f"{section}: duplicate {name}")
        registers[name] = value
    missing = [name for name in ADS_REGISTER_ADDRESSES if name not in registers]
    if missing:
        raise RegisterDumpError(f"{section}: missing registers {', '.join(missing)}")
    return registers


def _split_sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for raw_line in text.replace("\r", "").split("\n"):
        line = raw_line.strip()
        # Tolerate non-ASCII stream residue *before* a section header only.
        header = next(
            (name for name in (BOARD_SECTION, DAISY_SECTION, LIS3DH_SECTION) if line.endswith(name)),
            None,
        )
        if header is not None:
            if header in sections:
                raise RegisterDumpError(f"duplicate section {header!r}")
            sections[header] = []
            current = header
            continue
        if not line or current is None:
            continue
        sections[current].append(line)
    return sections


def _ads_summary(registers: dict[str, int]) -> dict[str, Any]:
    loff = registers["LOFF"]
    config4 = registers["CONFIG4"]
    return {
        "registers_hex": {name: f"{value:02x}" for name, value in registers.items()},
        "ads_id_hex": f"{registers['ADS_ID']:02x}",
        "loff": {
            "raw_hex": f"{loff:02x}",
            "comparator_threshold_code": (loff >> 5) & 0x07,
            "current_magnitude": LOFF_CURRENT[(loff >> 2) & 0x03],
            "frequency": LOFF_FREQUENCY[loff & 0x03],
            "frequency_code": loff & 0x03,
        },
        "config4": {
            "raw_hex": f"{config4:02x}",
            "single_shot": bool(config4 & 0x08),
            "lead_off_comparator_enabled": bool(config4 & 0x02),
        },
        "srb1_connected": bool(registers["MISC1"] & 0x20),
        "loff_flip_hex": f"{registers['LOFF_FLIP']:02x}",
    }


def _channel_summary(channel: int, registers: dict[str, int]) -> dict[str, Any]:
    bit = (channel - 1) % 8
    chset = registers[f"CH{bit + 1}SET"]
    bias_p = bool(registers["BIAS_SENSP"] >> bit & 1)
    bias_n = bool(registers["BIAS_SENSN"] >> bit & 1)
    sense_p = bool(registers["LOFF_SENSP"] >> bit & 1)
    sense_n = bool(registers["LOFF_SENSN"] >> bit & 1)
    return {
        "channel": channel,
        "selector": CYTON_DAISY_SELECTORS[channel - 1],
        "ads": "board" if channel <= 8 else "daisy",
        "chset_hex": f"{chset:02x}",
        "powered_down": bool(chset & 0x80),
        "gain": ORDINAL_TO_GAIN.get((chset >> 4) & 0x07),
        "gain_code": (chset >> 4) & 0x07,
        "input_type": ORDINAL_TO_INPUT_TYPE[chset & 0x07],
        "srb2_connected": bool(chset & 0x08),
        "bias_sensp": bias_p,
        "bias_sensn": bias_n,
        "bias_included": bias_p and bias_n,
        "srb1_connected": bool(registers["MISC1"] & 0x20),
        "lead_off_sensp": sense_p,
        "lead_off_sensn": sense_n,
        "lead_off_flip": bool(registers["LOFF_FLIP"] >> bit & 1),
        "lead_off_statp": bool(registers["LOFF_STATP"] >> bit & 1),
        "lead_off_statn": bool(registers["LOFF_STATN"] >> bit & 1),
        "lead_off_excitation_enabled": sense_p or sense_n,
    }


_SECTION_KEYS = {BOARD_SECTION: "board", DAISY_SECTION: "daisy"}


def register_values_by_section(raw: bytes | str) -> tuple[list[str], dict[str, dict[str, str]]]:
    """Lenient evidence view of a ``?`` reply: never raises, decides nothing.

    Returns the section headers present (in order) and, per ADS section
    (``board`` / ``daisy``), the lower-case two-digit hex value of every
    well-formed register line, first occurrence kept. Used only to make the
    logged register dump readable (``cyton_command_log``); verification still
    goes through the fail-closed ``parse_register_dump``.
    """

    text = _decode(raw).split("$$$")[0]
    headers: list[str] = []
    values: dict[str, dict[str, str]] = {}
    current: str | None = None
    for raw_line in text.replace("\r", "").split("\n"):
        line = raw_line.strip()
        header = next(
            (name for name in (BOARD_SECTION, DAISY_SECTION, LIS3DH_SECTION) if line.endswith(name)),
            None,
        )
        if header is not None:
            headers.append(header)
            current = _SECTION_KEYS.get(header)
            if current is not None:
                values.setdefault(current, {})
            continue
        if current is None:
            continue
        match = _LINE.match(line)
        if match is not None and match.group("name") in ADS_REGISTER_ADDRESSES:
            values[current].setdefault(match.group("name"), match.group("value").lower())
    return headers, values


def parse_register_dump(raw: bytes | str, *, daisy: bool = True) -> dict[str, Any]:
    """Parse a complete Cyton(+Daisy) ``?`` dump or raise ``RegisterDumpError``."""

    text = _decode(raw)
    if "$$$" not in text:
        raise RegisterDumpError("register dump has no $$$ end-of-transmission marker")
    sections = _split_sections(text.split("$$$")[0])
    required = (BOARD_SECTION, DAISY_SECTION) if daisy else (BOARD_SECTION,)
    for name in required:
        if name not in sections:
            raise RegisterDumpError(f"register dump has no {name!r} section")
    board = _parse_section(sections[BOARD_SECTION], "board")
    ads = {"board": _ads_summary(board)}
    channels = [_channel_summary(channel, board) for channel in range(1, 9)]
    if daisy:
        daisy_registers = _parse_section(sections[DAISY_SECTION], "daisy")
        ads["daisy"] = _ads_summary(daisy_registers)
        channels.extend(_channel_summary(channel, daisy_registers) for channel in range(9, 17))
    return {
        "ads": ads,
        "channels": {f"CH{item['channel']:02d}": item for item in channels},
        "lead_off_excitation_enabled_channels": [
            item["channel"] for item in channels if item["lead_off_excitation_enabled"]
        ],
    }


def is_global_register_mismatch(text: str) -> bool:
    """True for a mismatch line produced by ``global_register_mismatches``."""

    return any(str(text).startswith(f"{name} register on the ") for name in GLOBAL_REGISTER_NAMES)


def global_register_mismatches(parsed: dict[str, Any]) -> list[str]:
    """compare CONFIG1-4 and LOFF on both chips with the required values.

    Fail closed: a chip or register absent from the parsed readback is a
    mismatch, never a pass. Each line names the register, the chip, the value
    read and the value required, in plain words (it reaches the operator).
    """

    problems: list[str] = []
    ads = (parsed or {}).get("ads") or {}
    for chip, required in REQUIRED_GLOBAL_REGISTERS.items():
        label = GLOBAL_REGISTER_CHIP_LABELS[chip]
        registers = ((ads.get(chip) or {}).get("registers_hex")) or {}
        for name in GLOBAL_REGISTER_NAMES:
            want = required[name]
            raw = registers.get(name)
            try:
                read = int(str(raw), 16) if raw is not None else None
            except ValueError:
                read = None
            if read is None:
                problems.append(
                    f"{name} register on the {label} was not in the readback; "
                    f"the configuration requires {want:02X}"
                )
            elif read != want:
                problems.append(
                    f"{name} register on the {label} read {read:02X}; "
                    f"the configuration requires {want:02X}"
                )
    return problems


def operator_mismatch_detail(
    mismatches: Iterable[str], *, channel_limit: int, global_limit: int = 3
) -> str:
    """Operator-facing summary of a mismatch list (the evidence keeps all).

    Channel-setting lines come first (at most ``channel_limit``), then at most
    ``global_limit`` global-register lines; anything left over is counted
    (``and N more ...``), so neither kind can push the other out of sight.
    """

    items = [str(text) for text in mismatches]
    glob = [text for text in items if is_global_register_mismatch(text)]
    channel = [text for text in items if not is_global_register_mismatch(text)]
    parts = channel[: max(0, channel_limit)]
    if len(channel) > len(parts):
        parts.append(f"and {len(channel) - len(parts)} more channel differences")
    shown = glob[: max(0, global_limit)]
    parts += shown
    if len(glob) > len(shown):
        parts.append(f"and {len(glob) - len(shown)} more register differences")
    return "; ".join(parts)


#: Run-start refusal when the ``?`` readback inside the run start's stop
#: window (``BrainFlowManager.prepare_run_start``) does not match or cannot be
#: read (run-check redesign B; plan Addendum 6 (2), line 2). ``{register}`` is
#: the operator summary of the differences, or
#: :data:`RUN_START_READBACK_UNREADABLE_DETAIL`.
#:
#: the action named after it is the one
#: advises for that difference (``BrainFlowManager._operator_readback_check``)
#: a power cycle only for a board-wide register difference or an unreadable
#: reply (:data:`RUN_START_POWER_CYCLE_ACTION`); the software recovery for a
#: channel-setting difference only (:data:`RUN_START_CHANNEL_RECOVERY_ACTION`).
#:
#: fix (third option A) the software recovery is named ONLY
#: when the caller says the retry has a qualified predecessor
#: (``qualified_predecessor=True``) -- the recovery does not restart a stream
#: the refusal left stopped, so a start without a predecessor-authorized
#: stopped entry (Main Run 1, and any technical-validation start on its
#: running-stream authority) cannot continue after it. ``False`` or unknown
#: (``None``) gives the power cycle (fail toward the power cycle).
#: ``{resume}`` is the control that continues: "Re-arm and resume" for a
#: technical-validation or Main Run (the campaign page's control for both,
#: ``static/modules/features/pre_run_campaign.js`` ``continue_full_auto``);
#: :data:`RUN_START_RESUME_NEUTRAL` where the purpose is not known.
RUN_START_READBACK_NOT_STARTED = (
    "The EEG board's settings do not match ({register}), so this run was not started. "
)
RUN_START_POWER_CYCLE_ACTION = (
    "Switch EEG Off, switch the board off and on, set EEG back to Real, then {resume}."
)
RUN_START_CHANNEL_RECOVERY_ACTION = CHANNEL_SETTINGS_RECOVERY_ADVICE + " Then {resume}."
RUN_START_READBACK_REFUSAL_TEMPLATE = RUN_START_READBACK_NOT_STARTED + RUN_START_POWER_CYCLE_ACTION
RUN_START_READBACK_CHANNEL_REFUSAL_TEMPLATE = (
    RUN_START_READBACK_NOT_STARTED + RUN_START_CHANNEL_RECOVERY_ACTION
)
RUN_START_READBACK_UNREADABLE_DETAIL = "no readable reply to the settings check"
RUN_START_RESUME_CONTROLS = {
    "TECHNICAL_VALIDATION": "Resume",
    "MAIN_EXPERIMENT": "Resume",
}
RUN_START_RESUME_NEUTRAL = "continue the campaign"


def run_start_resume_control(purpose: Any) -> str:
    """The control that continues after a run-start refusal for ``purpose``
    ("Re-arm and resume" for TV and Main; the neutral text otherwise)."""

    key = str(getattr(purpose, "value", purpose) or "").strip().upper()
    return RUN_START_RESUME_CONTROLS.get(key, RUN_START_RESUME_NEUTRAL)


_run_start_resume_control = run_start_resume_control


def _run_start_channel_settings_only(register_check: dict) -> bool:
    mismatches = list((register_check or {}).get("mismatches") or ())
    return (
        (register_check or {}).get("status") == "mismatch"
        and bool(mismatches)
        and not has_global_register_mismatch(mismatches)
    )


def run_start_readback_action(
    register_check: dict, *, purpose: Any = None, qualified_predecessor: bool | None = None
) -> str | None:
    """The operator action of :func:`run_start_readback_refusal` (its last
    sentence), or ``None`` when the readback matched. The software recovery
    only for a channel-setting difference with ``qualified_predecessor is
    True``; the power cycle otherwise (fix)."""

    if (register_check or {}).get("status") == "matches_expected":
        return None
    template = (
        RUN_START_CHANNEL_RECOVERY_ACTION
        if qualified_predecessor is True and _run_start_channel_settings_only(register_check)
        else RUN_START_POWER_CYCLE_ACTION
    )
    return template.format(resume=run_start_resume_control(purpose))


def run_start_readback_refusal(
    register_check: dict, *, purpose: Any = None, qualified_predecessor: bool | None = None
) -> str | None:
    """The run-start refusal text for a comparison, or ``None`` when it
    matched. Anything other than ``matches_expected`` refuses (fail closed).
    The action is :func:`run_start_readback_action`'s."""

    status = (register_check or {}).get("status")
    if status == "matches_expected":
        return None
    if status == "mismatch" and register_check.get("mismatches"):
        detail = operator_mismatch_detail(register_check["mismatches"], channel_limit=4)
    else:
        detail = RUN_START_READBACK_UNREADABLE_DETAIL
    return RUN_START_READBACK_NOT_STARTED.format(register=detail) + run_start_readback_action(
        register_check, purpose=purpose, qualified_predecessor=qualified_predecessor
    )


def has_global_register_mismatch(mismatches: Iterable[str]) -> bool:
    return any(is_global_register_mismatch(text) for text in mismatches)


def expected_mismatches(
    parsed: dict[str, Any],
    expected: Iterable[ADS1299ChannelSettings],
) -> list[str]:
    """Compare a parsed dump to expected channel settings with lead-off off.

    Every expected channel must match power, gain, input type, SRB2, bias
    (both P and N), and have no lead-off P/N sensing bit set. SRB1 is one
    switch per ADS (``MISC1``) that firmware sets from whichever channel was
    written last, so it is checked once per ADS against the highest-numbered
    expected channel on that ADS (the last one a 1..16 sweep writes).

    the global registers (CONFIG1-4, LOFF) of both chips must also
    hold their required values (``global_register_mismatches``); those lines
    come first and are handled by every caller exactly like a channel-setting
    mismatch: the impedance scan-end check, the radio-link restore
    configuration recovery and the operator register route
    (``BrainFlowManager._operator_readback_check``) all stop board use
    (``require_configuration_recovery``) on either kind.
    """

    problems: list[str] = global_register_mismatches(parsed)
    expected = sorted(expected, key=lambda item: item.channel)
    for ads, channels in (("board", range(1, 9)), ("daisy", range(9, 17))):
        owners = [item for item in expected if item.channel in channels]
        summary = parsed["ads"].get(ads)
        if owners and summary is not None and summary["srb1_connected"] != owners[-1].srb1_connected:
            problems.append(
                f"{ads} ADS: srb1_connected read {summary['srb1_connected']!r}, "
                f"expected {owners[-1].srb1_connected!r}"
            )
    for settings in expected:
        name = f"CH{settings.channel:02d}"
        actual = parsed["channels"].get(name)
        if actual is None:
            problems.append(f"{name}: absent from readback")
            continue
        checks = (
            ("powered_down", not settings.powered),
            ("gain", settings.gain),
            ("input_type", settings.input_type),
            ("srb2_connected", settings.srb2_connected),
            ("bias_included", settings.bias_included),
            ("lead_off_sensp", False),
            ("lead_off_sensn", False),
        )
        for field, want in checks:
            if actual[field] != want:
                problems.append(f"{name}: {field} read {actual[field]!r}, expected {want!r}")
    return problems


def readback_from_raw(
    raw: bytes | str,
    *,
    command_evidence: dict | None = None,
    daisy: bool = True,
) -> dict[str, Any]:
    """Build a readback record; ``status`` is ``parsed`` or ``unknown``."""

    raw_bytes = bytes(raw) if isinstance(raw, (bytes, bytearray)) else str(raw).encode("latin-1", "replace")
    record: dict[str, Any] = {
        "command": REGISTER_QUERY_COMMAND,
        "readback_at": utc_now(),
        "source": REGISTER_READBACK_SOURCE,
        "format_source": FIRMWARE_SOURCE_REFERENCE,
        "status": "unknown",
        "error": None,
        "parsed": None,
        "raw_response_hex": raw_bytes.hex()[:16384],
        # sha256 of the whole reply, so a capped hex is still identifiable
        # against the full ``cyton_port register_dump`` log record (P4).
        "raw_response_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        # plan C1 (gap G0): any text after the dump's first ``$$$``, from the
        # whole reply (the hex above is capped).
        "trailing_text": trailing_reply_after_dump(raw_bytes)[:1024] or None,
    }
    if command_evidence:
        record["native_exit_code"] = command_evidence.get("native_exit_code")
        record["response_length"] = command_evidence.get("response_length")
        record["native_transport"] = command_evidence.get("native_transport")
    try:
        record["parsed"] = parse_register_dump(raw, daisy=daisy)
        record["status"] = "parsed"
    except RegisterDumpError as exc:
        record["error"] = str(exc)
    return record


def query_registers_stopped(board, *, max_attempts: int = 2, daisy: bool = True) -> dict[str, Any]:
    """Send ``?`` once or twice on the owning board handle; stream must be stopped.

    Uses the raw native ``config_board`` boundary (no UTF-8 decode of residual
    binary stream bytes). Bounded: at most ``max_attempts`` sends; a second
    send happens only when the first response does not parse. Each send is
    itself bounded by BrainFlow's native serial read timeout.
    """

    from eeg.cyton_command_response import invoke_raw_config_board

    attempts: list[dict[str, Any]] = []
    record: dict[str, Any] | None = None
    for attempt in range(1, max(1, int(max_attempts)) + 1):
        try:
            evidence = invoke_raw_config_board(board, REGISTER_QUERY_COMMAND)
            raw = bytes(evidence.get("raw_response_bytes") or ())
            record = readback_from_raw(raw, command_evidence=evidence, daisy=daisy)
            if evidence.get("native_exit_code") not in (None, 0):
                record["status"] = "unknown"
                record["parsed"] = None
                record["error"] = f"native config_board exit code {evidence.get('native_exit_code')}"
        except Exception as exc:  # a transport failure is reported, never "off"
            record = readback_from_raw(b"")
            record["error"] = f"{type(exc).__name__}: {exc}"
        attempts.append({"attempt": attempt, "status": record["status"], "error": record["error"]})
        if record["status"] == "parsed":
            break
    assert record is not None
    record["attempts"] = attempts
    record["attempt_count"] = len(attempts)
    return record


def trailing_reply_after_dump(raw: bytes | str) -> str:
    """Text after the dump's first ``$$$`` end marker (plan C1, gap G0).

    The parsers keep only ``text.split("$$$")[0]``, so a board message that
    arrives after the dump (2 Dec 03:41:15: "Success: Configured internal test
    signal.$$$Timeout processing multi byte message...") was never seen.
    Whitespace, NUL and ``$`` are ignored; anything else is returned. A reply
    without ``$$$`` has no trailing text (it is unreadable on other grounds).
    """

    text = _decode(raw)
    if "$$$" not in text:
        return ""
    return text.split("$$$", 1)[1].strip(" \t\r\n\x00$")


def settle_and_drain(board, *, sleep_fn, settle_s: float = REGISTER_SETTLE_S) -> dict[str, Any]:
    """Wait ``settle_s``, then drain the stopped serial line with empty reads.

    Sends no command byte (``drain_cyton_serial_rx_until_cleared``). Anything
    drained is kept as evidence (a late reply fragment shows up here rather
    than after the next dump). Never raises on a transport error: the error is
    recorded and the following ``?`` decides.
    """

    from eeg.cyton_delayed_response import drain_cyton_serial_rx_until_cleared

    sleep_fn(float(settle_s))
    try:
        drain = drain_cyton_serial_rx_until_cleared(board)
    except Exception as exc:  # evidence only; the readback decides
        return {"settle_s": float(settle_s), "serial_rx_cleared": False, "error": f"{type(exc).__name__}: {exc}"}
    drained = b"".join(bytes(read.get("raw_response_bytes") or ()) for read in drain.get("reads") or [])
    return {
        "settle_s": float(settle_s),
        "serial_rx_cleared": bool(drain.get("serial_rx_cleared")),
        "read_count": drain.get("read_count"),
        "total_drained_bytes": drain.get("total_drained_bytes"),
        "drained_hex": drained.hex()[:4096],
    }


def query_registers_checked(
    board,
    *,
    sleep_fn,
    settle_s: float = REGISTER_SETTLE_S,
    daisy: bool = True,
) -> dict[str, Any]:
    """``query_registers_stopped`` plus the trailing-text rule (pm339 Q4, C1).

    If the reply has text after the dump, settle and drain, then re-read once.
    The returned record is the re-read; ``trailing_reply`` records both texts.
    ``trailing_reply["persisted"]`` is True when the re-read still has trailing
    text: callers then refuse with ``TRAILING_REPLY_MESSAGE``. A clean re-read
    is judged by the normal comparison, exactly as any other readback.
    """

    record = query_registers_stopped(board, daisy=daisy)
    first_text = record.get("trailing_text") or ""
    if not first_text:
        record["trailing_reply"] = None
        return record
    first = {
        key: record.get(key)
        for key in ("status", "error", "readback_at", "raw_response_hex", "raw_response_sha256", "attempts")
    }
    drain = settle_and_drain(board, sleep_fn=sleep_fn, settle_s=settle_s)
    record = query_registers_stopped(board, daisy=daisy)
    reread_text = record.get("trailing_text") or ""
    record["trailing_reply"] = {
        "first_text": first_text,
        "first_readback": first,
        "settle_and_drain": drain,
        "reread_text": reread_text or None,
        "persisted": bool(reread_text),
    }
    return record


def trailing_reply_persisted(readback: dict | None) -> bool:
    return bool(((readback or {}).get("trailing_reply") or {}).get("persisted"))


def lead_off_state(readback: dict | None) -> dict[str, Any]:
    """Operator-facing lead-off summary; never ``off`` without a parsed readback."""

    if not readback or readback.get("status") != "parsed" or not readback.get("parsed"):
        return {
            "state": "unknown",
            "excitation_enabled_channels": None,
            "readback_at": (readback or {}).get("readback_at"),
            "source": REGISTER_READBACK_SOURCE,
            "reason": (readback or {}).get("error") or "no successful register readback",
        }
    enabled = list(readback["parsed"]["lead_off_excitation_enabled_channels"])
    return {
        "state": "on" if enabled else "off",
        "excitation_enabled_channels": enabled,
        "readback_at": readback.get("readback_at"),
        "source": REGISTER_READBACK_SOURCE,
        "reason": None,
    }


__all__ = [
    "ADS_REGISTER_ADDRESSES",
    "BOARD_POWER_CYCLE_STEPS",
    "CHANNEL_SETTINGS_RECOVERY_ADVICE",
    "GLOBAL_REGISTER_NAMES",
    "GLOBAL_REGISTER_POWER_CYCLE_ADVICE",
    "REQUIRED_GLOBAL_REGISTERS",
    "REGISTER_QUERY_COMMAND",
    "RUN_START_CHANNEL_RECOVERY_ACTION",
    "RUN_START_POWER_CYCLE_ACTION",
    "RUN_START_READBACK_CHANNEL_REFUSAL_TEMPLATE",
    "RUN_START_READBACK_NOT_STARTED",
    "RUN_START_READBACK_REFUSAL_TEMPLATE",
    "RUN_START_READBACK_UNREADABLE_DETAIL",
    "RUN_START_RESUME_CONTROLS",
    "RUN_START_RESUME_NEUTRAL",
    "run_start_readback_action",
    "UNREADABLE_READBACK_MESSAGE",
    "TRAILING_REPLY_MESSAGE",
    "REGISTER_SETTLE_S",
    "query_registers_checked",
    "settle_and_drain",
    "trailing_reply_after_dump",
    "trailing_reply_persisted",
    "REGISTER_READBACK_SOURCE",
    "RegisterDumpError",
    "expected_mismatches",
    "run_start_readback_refusal",
    "run_start_resume_control",
    "global_register_mismatches",
    "has_global_register_mismatch",
    "operator_mismatch_detail",
    "is_global_register_mismatch",
    "lead_off_state",
    "parse_register_dump",
    "query_registers_stopped",
    "readback_from_raw",
    "register_values_by_section",
]
