"""Standalone reader for a raw OpenBCI Cyton+Daisy SD card text file (stock firmware v3.1.2).

Runs OUTSIDE the repository with only numpy (and, for ``load_sd_raw``, mne) installed.

The line logic is copied from the repository's own parser, ``eeg/acquisition/openbci_sd.py``
(``inspect_openbci_cyton_daisy_sd``, ``decode_cyton_daisy_sd_tokens``,
``looks_like_v312_terminal_partial``), which this module must stay consistent with:

* blank lines and NUL padding are ignored;
* a ``%START AT`` / ``%STOP AT`` line is followed by ONE eight-HEX millis line; both are
  bookkeeping, not data;
* any other line starting with ``%`` is header/footer text, not data;
* a data line has 17 columns (2-HEX counter + 16 x 6-HEX signed 24-bit EEG words) or 20 columns
  (plus three 4-HEX signed 16-bit AUX words; AUX1 low byte is the marker byte);
* the final line of a card file is usually cut mid-row by the firmware close; when that last
  line is not a complete terminated row it is dropped and counted, never decoded.

uV per count = 4.5 / (2**23 - 1) / 24 * 1e6 (ADS1299 reference 4.5 V, gain 24).
The card has no clock: sample i is at i / 250 s from the first row of the file.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

SD_RATE_HZ = 250.0
N_CHANNELS = 16
SCALE_UV_PER_COUNT = 4.5 / (2 ** 23 - 1) / 24 * 1e6
_STAMPS = ("%START AT", "%STOP AT")
_HEX = frozenset("0123456789abcdefABCDEF")
_WIDTHS = (2,) + (6,) * 16 + (4,) * 3


def _is_hex(text: str, width: int) -> bool:
    return len(text) == width and all(c in _HEX for c in text)


def _signed(text: str, bits: int) -> int:
    value = int(text, 16)
    return value - (1 << bits) if value & (1 << (bits - 1)) else value


def _complete_row(parts: list[str]) -> bool:
    if len(parts) not in (17, 20):
        return False
    return all(_is_hex(p, w) for p, w in zip(parts, _WIDTHS))


def _iter_data_lines(path):
    """Yield ``(parts, terminated)`` for every candidate data line; stamps and ``%`` lines skipped."""
    with open(path, "r", encoding="utf-8", errors="strict", newline="") as handle:
        content = handle.read().rstrip("\x00")
    lines = content.splitlines()
    unterminated_last = len(lines) - 1 if lines and not content.endswith(("\n", "\r")) else None
    skip_value = False
    for index, raw in enumerate(lines):
        line = raw.strip().strip("\x00")
        if skip_value:
            skip_value = False
            continue
        if not line:
            continue
        if line in _STAMPS:
            skip_value = True
            continue
        if line.startswith("%"):
            continue
        yield [p.strip() for p in line.split(",")], index != unterminated_last, index == len(lines) - 1


def count_sd_rows(path) -> int:
    """Number of complete data rows (no decoding of the values)."""
    n = 0
    for parts, terminated, _last in _iter_data_lines(path):
        if terminated and _complete_row(parts):
            n += 1
    return n


def read_sd(path):
    """Return ``(counts, aux, info)``.

    counts : int32 array (n, 16), signed 24-bit ADC counts.  Multiply by SCALE_UV_PER_COUNT for uV.
    aux    : int32 array (n, 3), raw AUX words (zeros for rows without AUX); AUX1 & 0xFF is the marker byte.
    info   : dict with sample_rate_hz, n_rows, dropped_terminal_partial, scale_uv_per_count.
    """
    counts, aux, dropped = [], [], 0
    for parts, terminated, last in _iter_data_lines(path):
        if terminated and _complete_row(parts):
            counts.append([_signed(p, 24) for p in parts[1:17]])
            aux.append([_signed(p, 16) for p in parts[17:20]] if len(parts) == 20 else [0, 0, 0])
        elif last:
            dropped += 1  # firmware close cuts the final row; never decoded
        else:
            raise ValueError(f"invalid SD data row in {path}: {parts[:3]}...")
    if not counts:
        raise ValueError(f"no SD data rows in {path}")
    info = {
        "sample_rate_hz": SD_RATE_HZ,
        "n_rows": len(counts),
        "dropped_terminal_partial": dropped,
        "scale_uv_per_count": SCALE_UV_PER_COUNT,
    }
    return np.asarray(counts, dtype=np.int32), np.asarray(aux, dtype=np.int32), info


def find_manifest_file(manifest_path, run_id, role, data_root=None):
    """Path of the ``role`` file of ``run_id`` listed in manifest.json (paths are relative to the data root)."""
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    root = Path(data_root or manifest.get("data_root_hint") or ".")
    for row in manifest["files"]:
        if row["run_id"] == run_id and row["role"] == role:
            return root / row["path"]
    raise KeyError(f"no {role} file for {run_id} in {manifest_path}")


def load_sd_raw(manifest_path, run_id, data_root=None):
    """mne.io.RawArray (16 EEG channels, 250 Hz, volts) of the SD file of ``run_id``."""
    import mne  # imported here so the parser above works with numpy alone

    path = find_manifest_file(manifest_path, run_id, "sd_raw", data_root)
    counts, _aux, _info = read_sd(path)
    data_v = counts.T.astype(float) * SCALE_UV_PER_COUNT * 1e-6  # MNE stores volts
    info = mne.create_info([f"CH{i}" for i in range(1, N_CHANNELS + 1)], SD_RATE_HZ, "eeg")
    return mne.io.RawArray(data_v, info, verbose="ERROR")
