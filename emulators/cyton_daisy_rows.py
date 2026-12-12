"""Emulate how BrainFlow 5.22.2 folds a Cyton/Daisy packet pair into ONE row.

Mirrors ``src/board_controller/openbci/cyton_daisy.cpp`` (tag 5.22.2),
``CytonDaisy::read_thread``: the packet with an even sample number is
stored first, the next (odd) packet completes the row. Per that source:

* the six AUX bytes (``other_channels[1:7]``) are ``(even_byte + odd_byte) / 2``
  -- averaged, never kept separately (cyton_daisy.cpp lines 108-113, 125-136);
* the footer (``other_channels[0]``, ``package[20]``) is the **odd** packet's
  stop byte only (line 137); the even packet's stop byte is never stored in
  the row, so the footer is never averaged and never non-integral;
* the row's counter is the even packet's sample number (line 99).

So a pair where only one half carries a timestamp-set footer (``0xC3``/``0xC5``)
is visible in the row as: odd half flagged -> footer is the flag but the AUX
bytes are a mean of board-time and ordinary bytes (usually non-integral);
even half flagged -> the row footer is the odd partner's stop byte (expected
C4/C6 in timestamp mode, which is board-wide; unverified on hardware), which
is not timestamp-set, so the flag is invisible. Neither half's own AUX bytes
are recoverable from the mean.
"""

from __future__ import annotations

import numpy as np

CYTON_DAISY_STOP_NORMAL = 0xC0
CYTON_DAISY_STOP_TIMESTAMP_SET_ACCEL = 0xC3
CYTON_DAISY_STOP_TIMESTAMP_SET_RAW_AUX = 0xC5
CYTON_DAISY_STOP_TIMESTAMP_ACCEL = 0xC4  # time-carrying, not 'set' (expected partner stop byte)


def brainflow_pair_row(
    *,
    even_aux: tuple[int, ...],
    odd_aux: tuple[int, ...],
    odd_stop: int,
    counter: int,
    wall: float,
    other_channels: tuple[int, ...],
    package_channel: int,
    timestamp_channel: int,
    rows: int,
) -> np.ndarray:
    """One BrainFlow row (``rows`` x 1) built from a Cyton/Daisy pair."""

    column = np.zeros((rows, 1))
    column[package_channel, 0] = counter
    column[other_channels[0], 0] = odd_stop
    for index in range(6):
        column[other_channels[1 + index], 0] = (even_aux[index] + odd_aux[index]) / 2.0
    column[timestamp_channel, 0] = wall
    return column
