"""Minimal BioSemi BDF (24-bit) writer and reader for the BIDS export (stdlib + numpy only).

Design decisions
* The file stores the board's OWN integer ADC counts, 24-bit little-endian two's complement,
  digital min/max -8388608/8388607.  Physical min/max = digital limits x ``scale`` (uV per
  count).  The 8-character header fields cannot hold more digits, so the header gain
  (pmax-pmin)/(dmax-dmin) equals the true scale only to ~1e-8 relative; the EXACT scale is
  also written in the recording-identification field (``SCALE_UV_PER_COUNT=``) and the
  counts themselves are exact, so physical = count x exact scale is always recoverable.
* Data record duration is 1 s; samples per record = sampling rate (an integer number of Hz).
* MNE reads physical = count x (header gain); the 8-character limit makes that differ from the exact
  scale by at most about half a count (0.011 uV at full scale).  Counts are exact either way.
* The 16 EEG channels only.  No status/annotation channel (events live in events.tsv).
* A partial last record is padded with the digital value 0 (a constant, never a copy or an
  interpolation of real data).  The TRUE sample count is stored in the recording-identification
  field (``TRUE_SAMPLES=``); ``read_bdf_counts`` returns only the true samples.  Readers that
  ignore the field (MNE) see the padding, so callers also record the true count in
  eeg.json (``RecordingDuration``) and the companion ``*_eeg-extra.json`` (``SampleCount``).
* The header start date/time is the local wall-clock time passed in (dd.mm.yy hh.mm.ss).
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Sequence

import numpy as np

DIGITAL_MIN = -8388608
DIGITAL_MAX = 8388607
PAD_VALUE = 0
_RECORDS_PER_CHUNK = 60


def _field(text: str, width: int) -> bytes:
    raw = str(text).encode("ascii", "replace")
    if len(raw) > width:
        raise ValueError(f"header field {text!r} longer than {width} bytes")
    return raw.ljust(width, b" ")


def _num8(value: float) -> str:
    """Shortest faithful ASCII rendering of ``value`` that fits 8 characters."""

    for digits in range(6, -1, -1):
        text = f"{value:.{digits}f}"
        if len(text) <= 8:
            return text.rstrip(".") if "." in text and digits == 0 else text
    raise ValueError(f"cannot fit {value!r} into 8 characters")


def write_bdf(
    path: str | Path,
    counts: np.ndarray,
    sampling_rate_hz: float,
    channel_names: Sequence[str],
    physical_scale_uv_per_count: float,
    start_datetime: datetime,
    *,
    transducer: str = "Active electrode",
    patient_id: str = "X",
    prefilter: str = "",
) -> dict:
    """Write ``counts`` (int, channels x samples) to ``path``; return a summary dict."""

    arr = np.asarray(counts)
    if arr.ndim != 2:
        raise ValueError("counts must be a 2-D array (channels x samples)")
    if not np.issubdtype(arr.dtype, np.integer):
        raise ValueError("counts must be integers (ADC counts)")
    n_ch, n_samples = arr.shape
    if n_ch != len(channel_names):
        raise ValueError("channel_names length does not match the channel dimension")
    if n_samples and (int(arr.min()) < DIGITAL_MIN or int(arr.max()) > DIGITAL_MAX):
        raise ValueError("counts outside the 24-bit range")
    rate = float(sampling_rate_hz)
    if rate <= 0 or rate != int(rate):
        raise ValueError("sampling rate must be a positive whole number of Hz (1 s data records)")
    spr = int(rate)
    scale = float(physical_scale_uv_per_count)
    n_records = max(1, -(-n_samples // spr))
    pmin, pmax = DIGITAL_MIN * scale, DIGITAL_MAX * scale

    recid = f"EEGVR-BDF TRUE_SAMPLES={n_samples} SCALE_UV_PER_COUNT={scale!r} PAD=0"
    head = b"\xffBIOSEMI"
    head += _field(patient_id, 80) + _field(recid, 80)
    head += _field(start_datetime.strftime("%d.%m.%y"), 8) + _field(start_datetime.strftime("%H.%M.%S"), 8)
    head += _field(str(256 * (n_ch + 1)), 8) + _field("24BIT", 44)
    head += _field(str(n_records), 8) + _field("1", 8) + _field(str(n_ch), 4)
    for col in (
        [_field(n, 16) for n in channel_names],
        [_field(transducer, 80)] * n_ch,
        [_field("uV", 8)] * n_ch,
        [_field(_num8(pmin), 8)] * n_ch,
        [_field(_num8(pmax), 8)] * n_ch,
        [_field(str(DIGITAL_MIN), 8)] * n_ch,
        [_field(str(DIGITAL_MAX), 8)] * n_ch,
        [_field(prefilter, 80)] * n_ch,
        [_field(str(spr), 8)] * n_ch,
        [_field("", 32)] * n_ch,
    ):
        head += b"".join(col)
    assert len(head) == 256 * (n_ch + 1)

    with open(path, "wb") as fh:
        fh.write(head)
        for r0 in range(0, n_records, _RECORDS_PER_CHUNK):
            r1 = min(n_records, r0 + _RECORDS_PER_CHUNK)
            nrec = r1 - r0
            block = np.full((n_ch, nrec * spr), PAD_VALUE, dtype="<i4")
            lo, hi = r0 * spr, min(n_samples, r1 * spr)
            if hi > lo:
                block[:, : hi - lo] = arr[:, lo:hi]
            # record-major, channel-major inside a record
            rec = block.reshape(n_ch, nrec, spr).transpose(1, 0, 2)
            raw = np.ascontiguousarray(rec).view(np.uint8).reshape(-1, 4)[:, :3]
            fh.write(raw.tobytes())
    return {"path": str(path), "n_channels": n_ch, "n_samples": n_samples, "n_records": n_records,
            "sampling_rate_hz": spr, "padded_samples": n_records * spr - n_samples,
            "scale_uv_per_count": scale}


def _parse_header(data: bytes) -> dict:
    if data[:8] != b"\xffBIOSEMI":
        raise ValueError("not a BDF file (bad magic)")
    txt = lambda a, b: data[a:b].decode("ascii").strip()  # noqa: E731
    recid = txt(88, 168)
    header_bytes, n_records, rec_dur, n_ch = int(txt(184, 192)), int(txt(236, 244)), float(txt(244, 252)), int(txt(252, 256))
    off = 256

    def col(width: int) -> list[str]:
        nonlocal off
        out = [txt(off + i * width, off + (i + 1) * width) for i in range(n_ch)]
        off += n_ch * width
        return out

    labels, _trans, dims, pmin, pmax, dmin, dmax, _pre, nspr, _res = (
        col(16), col(80), col(8), col(8), col(8), col(8), col(8), col(80), col(8), col(32))
    if off != header_bytes:
        raise ValueError("header length mismatch")
    spr = [int(x) for x in nspr]
    if len(set(spr)) != 1:
        raise ValueError("this reader needs one sampling rate for all channels")
    m = re.search(r"TRUE_SAMPLES=(\d+)", recid)
    s = re.search(r"SCALE_UV_PER_COUNT=(\S+)", recid)
    total = n_records * spr[0]
    true_n = int(m.group(1)) if m else total
    return {
        "labels": labels, "dimensions": dims, "sampling_rate_hz": spr[0] / rec_dur,
        "n_channels": n_ch, "n_records": n_records, "record_duration_s": rec_dur,
        "samples_per_record": spr[0], "header_bytes": header_bytes,
        "true_samples": true_n, "padded_samples": total - true_n,
        "scale_uv_per_count": float(s.group(1)) if s else None,
        "physical_min": [float(x) for x in pmin], "physical_max": [float(x) for x in pmax],
        "digital_min": [int(x) for x in dmin], "digital_max": [int(x) for x in dmax],
        "start_date": txt(168, 176), "start_time": txt(176, 184), "recording_id": recid,
    }


def read_bdf_header(path: str | Path) -> dict:
    """Header information only (cheap); same keys as the info dict of ``read_bdf_counts``."""

    with open(path, "rb") as fh:
        first = fh.read(256)
        n_ch = int(first[252:256].decode("ascii").strip())
        return _parse_header(first + fh.read(256 * n_ch))


def read_bdf_counts(path: str | Path) -> tuple[np.ndarray, dict]:
    """Read ``path``; return (int32 counts channels x TRUE samples, header info dict)."""

    data = Path(path).read_bytes()
    info = _parse_header(data)
    n_ch, n_records, spr0 = info["n_channels"], info["n_records"], info["samples_per_record"]
    payload = np.frombuffer(data, dtype=np.uint8, offset=info["header_bytes"])
    if payload.size != n_records * n_ch * spr0 * 3:
        raise ValueError("data size does not match the header")
    b = payload.reshape(-1, 3).astype(np.int32)
    vals = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
    vals = np.where(vals >= 1 << 23, vals - (1 << 24), vals).astype(np.int32)
    counts = vals.reshape(n_records, n_ch, spr0).transpose(1, 0, 2).reshape(n_ch, n_records * spr0)
    return np.ascontiguousarray(counts[:, : info["true_samples"]]), info
