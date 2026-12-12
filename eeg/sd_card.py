"""OpenBCI Cyton SD-recording command authority."""

from __future__ import annotations


# Cyton accepts these single-character commands for fixed recording durations.
# ProtocolRunManager owns command dispatch and all host-side attachment handling.
SD_COMMANDS = {
    "5min": "A",
    "15min": "S",
    "30min": "F",
    "1hr": "G",
    "2hr": "H",
    "4hr": "J",
    "12hr": "K",
    "24hr": "L",
    "test": "a",  # 14 seconds
}


__all__ = ["SD_COMMANDS"]
