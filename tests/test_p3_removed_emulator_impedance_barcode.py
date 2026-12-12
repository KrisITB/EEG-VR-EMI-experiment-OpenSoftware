"""P3 fix round (EEG F1, pre-freeze removal, D-28): the dormant Phase 5
synthetic impedance-barcode source is gone.

Its only caller was the impedance-barcode test suite deleted in P3 cluster 2b.
With it go the emulator hook on ``SyntheticOpenBCIBoard`` and the two
emulator modules only that hook used (``emulators/impedance_signal.py``,
``emulators/impedance_schedule.py``). The emulator's live impedance path does
not use them.
"""

from __future__ import annotations

import importlib.util

from emulators.openbci import SyntheticOpenBCIBoard


def test_the_synthetic_impedance_barcode_hook_is_deleted():
    for name in ("configure_synthetic_impedance_barcode", "clear_synthetic_impedance_barcode"):
        assert not hasattr(SyntheticOpenBCIBoard, name), name


def test_the_hook_only_modules_are_deleted():
    for module in ("emulators.impedance_signal", "emulators.impedance_schedule"):
        assert importlib.util.find_spec(module) is None, module
