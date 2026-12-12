"""Cyton+Daisy ADS1299 register model for emulators and test doubles.

Models only what firmware v3.1.2 does to the ADS registers that the ``x``/``z``
channel commands touch, and dumps them for ``?`` in the firmware's format.
Source: OpenBCI/OpenBCI_Cyton_Library @ 24e1c4269b60c3bec6d831bca03cae42f267b3c6
(``initialize_ads``, ``boardReset``, ``writeChannelSettings(N)``,
``changeChannelLeadOffDetect(N)``, ``printAllRegisters``, ``RREGS``).

Power-on values, per that source: every channel ``CHnSET = 0x68`` (powered,
gain 24, normal input, SRB2 closed), ``BIAS_SENSP/N = 0xff``, ``MISC1 = 0x00``,
``CONFIG3 = 0xec``, ``LOFF = 0x02`` (6 nA, 31.2 Hz -- ``boardReset``),
``CONFIG1 = 0xb6`` board / ``0x96`` daisy at 250 SPS. ``ADS_ID = 0x3e``,
``CONFIG2 = 0xc0`` and ``GPIO = 0x0f`` are ADS1299 datasheet ID/reset values;
the remaining registers are datasheet reset ``0x00`` (the firmware never
writes them). The LIS3DH section of the dump is abbreviated to two lines --
the parser ignores it. None of these values is a claim about a particular
physical board; a real ``?`` capture should replace the test fixture when one
exists.
"""

from __future__ import annotations

from eeg.cyton_registers import ADS_REGISTER_ADDRESSES
from eeg.cyton_settings import CYTON_DAISY_SELECTORS


_POWER_ON_COMMON = {
    "ADS_ID": 0x3E,
    "CONFIG2": 0xC0,
    "CONFIG3": 0xEC,
    "LOFF": 0x02,
    **{f"CH{index}SET": 0x68 for index in range(1, 9)},
    "BIAS_SENSP": 0xFF,
    "BIAS_SENSN": 0xFF,
    "GPIO": 0x0F,
}


def _power_on(config1: int) -> dict[str, int]:
    registers = {name: 0 for name in ADS_REGISTER_ADDRESSES}
    registers.update(_POWER_ON_COMMON)
    registers["CONFIG1"] = config1
    return registers


class CytonRegisterModel:
    """Two ADS1299 register files updated by ``x``/``z`` and dumped by ``?``."""

    def __init__(self) -> None:
        self.ads = {"board": _power_on(0xB6), "daisy": _power_on(0x96)}

    @staticmethod
    def _locate(selector: str) -> tuple[int, str, int]:
        channel = CYTON_DAISY_SELECTORS.index(selector) + 1
        return channel, ("board" if channel <= 8 else "daisy"), (channel - 1) % 8

    @staticmethod
    def _set_bit(value: int, bit: int, on: bool) -> int:
        return (value | (1 << bit)) if on else (value & ~(1 << bit) & 0xFF)

    def apply(self, command: str) -> int | None:
        """Apply one well-formed ``x``/``z`` command; return its channel or None."""

        token = str(command).strip()
        if (
            len(token) == 9 and token[0] == "x" and token[-1] == "X"
            and token[1] in CYTON_DAISY_SELECTORS and token[2:8].isdigit()
        ):
            channel, ads, bit = self._locate(token[1])
            power, gain, mux, bias, srb2, srb1 = (int(ch) for ch in token[2:8])
            if gain > 6 or mux > 7 or max(power, bias, srb2, srb1) > 1:
                return None
            registers = self.ads[ads]
            registers[f"CH{bit + 1}SET"] = (
                (0x80 if power else 0) | (gain << 4) | (0x08 if srb2 else 0) | mux
            )
            registers["BIAS_SENSP"] = self._set_bit(registers["BIAS_SENSP"], bit, bool(bias))
            registers["BIAS_SENSN"] = self._set_bit(registers["BIAS_SENSN"], bit, bool(bias))
            # Firmware: SRB1 is one switch per ADS, set by any channel's field.
            registers["MISC1"] = 0x20 if srb1 else 0x00
            return channel
        if (
            len(token) == 5 and token[0] == "z" and token[-1] == "Z"
            and token[1] in CYTON_DAISY_SELECTORS and token[2] in "01" and token[3] in "01"
        ):
            channel, ads, bit = self._locate(token[1])
            registers = self.ads[ads]
            registers["LOFF_SENSP"] = self._set_bit(registers["LOFF_SENSP"], bit, token[2] == "1")
            registers["LOFF_SENSN"] = self._set_bit(registers["LOFF_SENSN"], bit, token[3] == "1")
            return channel
        return None

    def apply_all_inputs_shorted_test_signal(self) -> None:
        """The stray firmware ``0`` seen on 2 Dec (plan C1): every channel's input
        set to shorted (CHnSET mux bits 001; gain, SRB2 and power kept, so 0x68
        reads 0x69) and CONFIG2 0xC0 -> 0xD0 (internal test signal on) on both chips.

        UNVERIFIED against the firmware source (not vendored here); modelled on the
        observed register state (``docs/coordination/realign_phase0b_20261203/board.md``).
        """

        for chip in ("board", "daisy"):
            registers = self.ads[chip]
            for index in range(1, 9):
                name = f"CH{index}SET"
                registers[name] = (registers[name] & 0xF8) | 0x01
            registers["CONFIG2"] = 0xD0

    @staticmethod
    def _ads_lines(registers: dict[str, int]) -> list[str]:
        lines = []
        for name, address in ADS_REGISTER_ADDRESSES.items():
            value = registers[name]
            bits = ", ".join(str((value >> (7 - index)) & 1) for index in range(8))
            lines.append(f"{name}, {address:02x}, {value:02x}, {bits}")
        return lines

    def dump(self) -> str:
        """Return the ``?`` response text (``printAllRegisters`` layout)."""

        lines = ["", "Board ADS Registers", *self._ads_lines(self.ads["board"])]
        lines += ["", "Daisy ADS Registers", *self._ads_lines(self.ads["daisy"])]
        lines += ["", "LIS3DH Registers", "0x07 00", "0x0f 33", ""]
        return "\n".join(lines) + "\n$$$"


__all__ = ["CytonRegisterModel"]
