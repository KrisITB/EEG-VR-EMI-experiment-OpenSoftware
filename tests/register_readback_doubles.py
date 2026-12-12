"""Test doubles for the run start's enforced ``?`` readback (run-check redesign B).

Since phase 2 every physical run start (``BrainFlowManager.prepare_run_start``)
sends one ``?`` after the ``//`` pre-query and compares the reply as D-125
(global registers on both chips; channel settings while the configuration
authority is known). A board double therefore answers ``?`` with a dump, and a
manager double's configuration authority carries ``generation`` and
``snapshot``. The power-on dump of ``emulators.cyton_registers`` matches the
Experiment 1 normal channel settings (``060110``), so these two together make a
readback that matches. Fakes only; nothing is sent to a device.
"""

from __future__ import annotations

from types import SimpleNamespace

from eeg.cyton_settings import normal_experiment1_channel_settings
from emulators.cyton_registers import CytonRegisterModel


def power_on_register_dump() -> str:
    """The ``?`` reply of a board at power-on (``printAllRegisters`` layout)."""

    return CytonRegisterModel().dump()


def register_dump_with(chip: str, name: str, value: int) -> str:
    """A power-on dump with one register of one chip changed."""

    model = CytonRegisterModel()
    model.ads[chip][name] = value
    return model.dump()


def matching_known_authority(*, mark_unknown=None, generation: int = 1, **extra) -> SimpleNamespace:
    """A known configuration authority whose channel settings match the
    power-on dump. ``mark_unknown`` stays a no-op unless given, as in the
    doubles this replaces."""

    return SimpleNamespace(
        known=True,
        generation=generation,
        snapshot=lambda channel: normal_experiment1_channel_settings(channel, generation=generation),
        mark_unknown=mark_unknown or (lambda _reason: None),
        **extra,
    )
