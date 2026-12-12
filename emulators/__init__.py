"""Synthetic hardware and headset emulators used for local validation."""

from .openbci import (
    SD_DURATION_COMMANDS,
    SyntheticOpenBCIBoard,
    display_profile_for_headset,
)
from .quest import SyntheticQuestHeadset

__all__ = [
    "EMULATOR_SD_SAMPLE_RATE",
    "EMULATOR_STREAM_SAMPLE_RATE",
    "SD_DURATION_COMMANDS",
    "SyntheticOpenBCIBoard",
    "SyntheticQuestHeadset",
    "display_profile_for_headset",
]

# (#2, Opus) `EMULATOR_SD_SAMPLE_RATE`
# and `EMULATOR_STREAM_SAMPLE_RATE` are config-derived (see
# emulators/openbci.py's own lazy `__getattr__`) -- re-exporting them as a
# plain `from.openbci import...` here would force the eeg.study_config
# load/validate chain to run at `import emulators` time regardless of the
# laziness added in openbci.py itself, since this package's own __init__
# runs on every `import emulators` / `import emulators.<anything>`. This
# module-level `__getattr__` (PEP 562) defers that the same way.
_LAZY_ATTRS = ("EMULATOR_SD_SAMPLE_RATE", "EMULATOR_STREAM_SAMPLE_RATE")


def __getattr__(name: str):
    if name in _LAZY_ATTRS:
        from . import openbci

        return getattr(openbci, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
