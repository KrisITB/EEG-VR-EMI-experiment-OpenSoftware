"""Software-known Cyton+Daisy ADS1299 channel configuration authority.

This module records commands the application has positively acknowledged.  It
does not claim physical register readback.  Ambiguous commands invalidate the
authority until the frozen Experiment 1 configuration is explicitly restored.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Iterable

from eeg.impedance_methods import (
    IMPEDANCE_ACTIVE_SETTINGS_FIELDS,
    LEGACY_IMPEDANCE_ACTIVE_SETTINGS_FIELDS,
    LEGACY_METHOD_ID,
    resolve_method_id,
)


CYTON_DAISY_SELECTORS = tuple("12345678QWERTYUI")
NORMAL_EXPERIMENT1_SETTINGS_FIELDS = "060110"
# IMPEDANCE_ACTIVE_SETTINGS_FIELDS is now the new method's "000010"
# (OpenBCI_GUI 446d51a); the previous "000100" is LEGACY_IMPEDANCE_ACTIVE_SETTINGS_FIELDS.
# Both are defined in eeg/impedance_methods.py and re-exported here.
GAIN_TO_ORDINAL = {1: "0", 2: "1", 4: "2", 6: "3", 8: "4", 12: "5", 24: "6"}
INPUT_TYPE_TO_ORDINAL = {
    "normal": "0",
    "shorted": "1",
    "bias_measure": "2",
    "mvdd": "3",
    "temperature": "4",
    "test_signal": "5",
    "bias_drp": "6",
    "bias_drn": "7",
}


@dataclass(frozen=True)
class ADS1299ChannelSettings:
    """Immutable software-known settings for one OpenBCI channel."""

    channel: int
    selector: str
    powered: bool
    gain: int
    input_type: str
    bias_included: bool
    srb2_connected: bool
    srb1_connected: bool
    lead_off_p: bool
    lead_off_n: bool
    source: str
    configuration_generation: int
    known: bool = True

    def __post_init__(self) -> None:
        if self.channel not in range(1, 17):
            raise ValueError("Cyton+Daisy channel must be between 1 and 16")
        if self.selector != CYTON_DAISY_SELECTORS[self.channel - 1]:
            raise ValueError("Cyton+Daisy channel selector mismatch")
        if self.gain not in GAIN_TO_ORDINAL:
            raise ValueError("Unsupported ADS1299 gain")
        if self.input_type not in INPUT_TYPE_TO_ORDINAL:
            raise ValueError("Unsupported ADS1299 input type")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("Channel settings require source/provenance")
        if self.configuration_generation < 0:
            raise ValueError("Configuration generation cannot be negative")

    @property
    def settings_fields(self) -> str:
        return "".join(
            (
                "0" if self.powered else "1",
                GAIN_TO_ORDINAL[self.gain],
                INPUT_TYPE_TO_ORDINAL[self.input_type],
                "1" if self.bias_included else "0",
                "1" if self.srb2_connected else "0",
                "1" if self.srb1_connected else "0",
            )
        )

    @property
    def settings_command(self) -> str:
        return f"x{self.selector}{self.settings_fields}X"

    @property
    def lead_off_command(self) -> str:
        return f"z{self.selector}{int(self.lead_off_p)}{int(self.lead_off_n)}Z"

    @property
    def compound_command(self) -> str:
        return f"{self.settings_command}{self.lead_off_command}"

    def with_generation(self, generation: int, source: str, **changes) -> "ADS1299ChannelSettings":
        return replace(
            self,
            configuration_generation=int(generation),
            source=str(source),
            known=True,
            **changes,
        )

    def to_dict(self) -> dict:
        return asdict(self) | {
            "settings_fields": self.settings_fields,
            "settings_command": self.settings_command,
            "lead_off_command": self.lead_off_command,
        }


def normal_experiment1_channel_settings(
    channel: int,
    *,
    generation: int,
    source: str = "experiment1_frozen_normal_configuration",
) -> ADS1299ChannelSettings:
    """Return the tracked Experiment 1 normal recording assumption (`060110`)."""

    return ADS1299ChannelSettings(
        channel=int(channel),
        selector=CYTON_DAISY_SELECTORS[int(channel) - 1],
        powered=True,
        gain=24,
        input_type="normal",
        bias_included=True,
        srb2_connected=True,
        srb1_connected=False,
        lead_off_p=False,
        lead_off_n=False,
        source=source,
        configuration_generation=int(generation),
    )


def impedance_active_settings(
    snapshot: ADS1299ChannelSettings,
    *,
    generation: int,
) -> ADS1299ChannelSettings:
    """Return the impedance-check N-side settings of the current method (`000010` + `01`).

    OpenBCI_GUI commit 446d51a (``BoardCyton.pde``
    ``setCheckingImpedanceCyton``) changed the impedance-check channel
    configuration from ``Bias.INCLUDE``/``Srb2.DISCONNECT`` to
    ``Bias.NO_INCLUDE``/``Srb2.CONNECT``. Field order of ``x<ch>...X`` is
    power, gain, input, bias, SRB2, SRB1: power on ``0``, gain x1 ``0``,
    normal input ``0``, bias not included ``0``, SRB2 connected ``1``, SRB1
    disconnected ``0``. Lead-off: P off, N on (``z<ch>01Z``), unchanged.
    """

    settings = snapshot.with_generation(
        generation,
        "openbci_gui_446d51a_impedance_active",
        powered=True,
        gain=1,
        input_type="normal",
        bias_included=False,
        srb2_connected=True,
        srb1_connected=False,
        lead_off_p=False,
        lead_off_n=True,
    )
    if settings.settings_fields != IMPEDANCE_ACTIVE_SETTINGS_FIELDS:
        raise ValueError("Impedance active settings do not match the current method fields")
    return settings


def legacy_impedance_active_settings(
    snapshot: ADS1299ChannelSettings,
    *,
    generation: int,
) -> ADS1299ChannelSettings:
    """Return the legacy pinned GUI v6.0.0-beta.1 N-side settings (`000100` + `01`).

    Unchanged from; selected only by the legacy method id.
    """

    settings = snapshot.with_generation(
        generation,
        "openbci_gui_v6_0_0_beta_1_impedance_active",
        powered=True,
        gain=1,
        input_type="normal",
        bias_included=True,
        srb2_connected=False,
        srb1_connected=False,
        lead_off_p=False,
        lead_off_n=True,
    )
    if settings.settings_fields != LEGACY_IMPEDANCE_ACTIVE_SETTINGS_FIELDS:
        raise ValueError("Impedance active settings do not match the legacy method fields")
    return settings


def impedance_active_settings_for_method(
    snapshot: ADS1299ChannelSettings,
    *,
    generation: int,
    method_id: str | None = None,
) -> ADS1299ChannelSettings:
    """Dispatch on the impedance method id; ``None`` means the current method."""

    if resolve_method_id(method_id) == LEGACY_METHOD_ID:
        return legacy_impedance_active_settings(snapshot, generation=generation)
    return impedance_active_settings(snapshot, generation=generation)


class CytonConfigurationAuthority:
    """Own the acknowledged 16-channel state for one BoardShim session."""

    def __init__(self) -> None:
        self._channels: dict[int, ADS1299ChannelSettings] = {}
        self._generation = 0
        self._known = False
        self._unknown_reason = "board session has not established channel configuration"

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def known(self) -> bool:
        return self._known and len(self._channels) == 16 and all(item.known for item in self._channels.values())

    @property
    def unknown_reason(self) -> str | None:
        return None if self.known else self._unknown_reason

    def next_generation(self) -> int:
        self._generation += 1
        return self._generation

    def establish(self, settings: Iterable[ADS1299ChannelSettings], *, source: str) -> None:
        values = {item.channel: item for item in settings}
        if tuple(sorted(values)) != tuple(range(1, 17)):
            raise ValueError("Configuration authority requires exactly channels 1 through 16")
        if not all(item.known for item in values.values()):
            raise ValueError("Cannot establish authority from unknown settings")
        self._channels = values
        self._generation = max(self._generation, *(item.configuration_generation for item in values.values()))
        self._known = True
        self._unknown_reason = str(source)

    def snapshot(self, channel: int) -> ADS1299ChannelSettings:
        if not self.known:
            raise RuntimeError(f"Cyton configuration state unknown: {self._unknown_reason}")
        try:
            return self._channels[int(channel)]
        except KeyError as exc:
            raise ValueError("Cyton+Daisy channel must be between 1 and 16") from exc

    def active_lead_off(self) -> tuple[ADS1299ChannelSettings, ...]:
        if not self.known:
            return ()
        return tuple(item for item in self._channels.values() if item.lead_off_p or item.lead_off_n)

    def apply_acknowledged(self, settings: ADS1299ChannelSettings) -> ADS1299ChannelSettings:
        generation = self.next_generation()
        value = replace(settings, configuration_generation=generation, known=True)
        self._channels[value.channel] = value
        self._known = len(self._channels) == 16
        self._unknown_reason = ""
        return value

    def mark_unknown(self, reason: str) -> None:
        self._known = False
        self._unknown_reason = str(reason or "ambiguous board configuration")
        self._generation += 1
        self._channels = {
            channel: replace(item, known=False, configuration_generation=self._generation)
            for channel, item in self._channels.items()
        }

    def mark_channel_unknown(self, channel: int, reason: str) -> None:
        """Invalidate one targeted channel after an ambiguous transaction."""

        number = int(channel)
        if number not in self._channels:
            self.mark_unknown(reason)
            return
        self._generation += 1
        self._channels[number] = replace(
            self._channels[number], known=False, configuration_generation=self._generation
        )
        self._known = False
        self._unknown_reason = str(reason or f"CH{number:02d} configuration is ambiguous")

    def status(self) -> dict:
        return {
            "known": self.known,
            "configuration_generation": self._generation,
            "unknown_reason": self.unknown_reason,
            "channels": {
                f"CH{channel:02d}": item.to_dict()
                for channel, item in sorted(self._channels.items())
            },
            "physical_register_readback": False,
            "claim": "software-known state from acknowledged stopped-state commands",
        }


__all__ = [
    "ADS1299ChannelSettings",
    "CYTON_DAISY_SELECTORS",
    "IMPEDANCE_ACTIVE_SETTINGS_FIELDS",
    "LEGACY_IMPEDANCE_ACTIVE_SETTINGS_FIELDS",
    "NORMAL_EXPERIMENT1_SETTINGS_FIELDS",
    "CytonConfigurationAuthority",
    "impedance_active_settings",
    "impedance_active_settings_for_method",
    "legacy_impedance_active_settings",
    "normal_experiment1_channel_settings",
]
