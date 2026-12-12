"""Load the live (wireless, 125 Hz) EEG of one Run from the sidecar into an MNE Raw.

Needs only numpy, pandas and mne; runs outside the repository.  The live CSV is ALREADY in
microvolts (columns lsl_timestamp, CH1..CH16); MNE stores volts, so the values are multiplied
by 1e-6 here.  Markers (``lsl_markers.csv``: lsl_timestamp, local_time, marker) become
annotations, onset = marker lsl_timestamp - first live lsl_timestamp (same LSL clock).

Usage::

    raw = load_live("manifest.json", "run_001", data_root="/path/to/data")
"""

from __future__ import annotations

import json
from pathlib import Path

LIVE_RATE_HZ = 125.0


def _find(manifest_path, run_id, role, data_root):
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    root = Path(data_root or manifest.get("data_root_hint") or ".")
    for row in manifest["files"]:
        if row["run_id"] == run_id and row["role"] == role:
            return root / row["path"]
    return None


def load_live(manifest_path, run_id, data_root=None, with_markers=True):
    import mne
    import pandas as pd

    live = _find(manifest_path, run_id, "live_csv", data_root)
    if live is None:
        raise KeyError(f"no live_csv for {run_id} in {manifest_path}")
    frame = pd.read_csv(live)
    channels = [c for c in frame.columns if c != "lsl_timestamp"]
    data_v = frame[channels].to_numpy(dtype=float).T * 1e-6
    info = mne.create_info(channels, LIVE_RATE_HZ, "eeg")
    raw = mne.io.RawArray(data_v, info, verbose="ERROR")
    markers = _find(manifest_path, run_id, "markers", data_root) if with_markers else None
    if markers is not None and len(frame):
        marks = pd.read_csv(markers)
        t0 = float(frame["lsl_timestamp"].iloc[0])
        duration = len(frame) / LIVE_RATE_HZ
        onsets, labels = [], []
        for stamp, text in zip(marks["lsl_timestamp"], marks["marker"]):
            onset = float(stamp) - t0
            if 0.0 <= onset <= duration:
                onsets.append(onset)
                labels.append(str(text).split(":", 1)[0][:60])
        raw.set_annotations(mne.Annotations(onsets, [0.0] * len(onsets), labels))
    return raw
