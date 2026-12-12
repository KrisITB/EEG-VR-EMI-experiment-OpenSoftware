"""Strict BIDS-EEG dataset builder for the PUBLISH step (temporary folder -> zip -> delete folder).

Design decisions
* Built only at publish time: ``build_bids_dataset`` writes the tree into ``workdir``, writes the
  zip, verifies it (readable, member list and sizes match) and only then removes ``workdir``. If the
  zip fails the folder is left in place and the result says so. ``workdir`` must not exist yet (or be
  empty); nothing outside it is ever removed.
* Only FINAL accepted attempts are exported (``bids_selection.select_final_attempts``); superseded,
  aborted and replaced attempts are listed with reasons in the README but not exported.
* Two recordings per Run, each at its own rate and on its own clock: ``acq-sd`` (250 Hz, card counts) and
  ``acq-live`` (125 Hz, wireless stream counts). Both are BDF files holding the board's OWN integer ADC
  counts with the exact scale (uV per count = 4.5/(2^23-1)/24*1e6) in eeg.json and the BDF header.
* SD: counts as recorded by the repository's stock parser (``parse_openbci_cyton_daisy_sd``); NO repair.
  Rows the scanner flags as corrupt stay in the BDF unchanged and are listed in events.tsv
  (``sd_corrupt_row``). Sample-counter breaks are listed as ``sd_counter_break``. The firmware's final
  partial row (cut by the v3.1.2 close) is not a data row and is not exported. Marker bytes in AUX1 are
  decoded into ONE row per de-duplicated semantic frame (see ``_sd_marker_events``), not aligned to host time.
* Live: counts = round(CSV microvolts / scale) (the CSV values are exact integer counts x scale). Samples
  are written contiguously in arrival order WITHOUT resampling or interpolation. Each loss (a timestamp
  step larger than 1.5 periods) is an events.tsv row ``live_gap``: onset = time of the last sample before
  the gap on the file timeline, duration = missing time from the LSL timestamps (step minus one period),
  value = missing samples (rounded). File time therefore runs behind true time after a gap; the LSL
  timestamp of every event row carries the true time. Host events (condition events, LSL markers) are
  placed on the live recording by the nearest sample at or after their LSL timestamp; events outside the
  recording are not placed (their count is in the companion's ``Comments``) and remain in sourcedata.
* Absolute start: live = first-sample LSL time converted to local clock time via the first marker's
  (lsl_timestamp, local_time) pair when parseable, else the run's started_at; SD = the run's started_at
  (no first-sample clock exists on the card). Cross-clock alignment (SD vs live) is NOT part of this export.
* Electrode positions are not recorded, so no electrodes/coordsystem files are written. Reference/ground
  wiring is not in the run record: eeg.json says so rather than inventing it.
* sourcedata/ is streamed into the zip from the original files in chunks, never copied to workdir.
* eeg.json holds standard BIDS keys only (bids-validator 1.15.0 rejects additional properties in the EEG
  sidecar schema). Every non-standard field (``EXTRA_EEG_JSON_KEYS``: sample count, scaling, file format
  acquisition path, Run directory, Comments, gap/flag/marker counts) is written, unchanged, to a companion
  ``<stem>_eeg-extra.json`` next to each ``<stem>_eeg.json``; the dataset's ``.bidsignore`` lists the companion
  pattern and the README says what it holds and why.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

import numpy as np

from eeg.acquisition.openbci_sd import (
    OPENBCI_ADS1299_SCALE_UV,
    OPENBCI_SD_SAMPLE_RATE_HZ,
    parse_openbci_cyton_daisy_sd,
)
from eeg.extraction.sd_corrupt_rows import scan_sd_file
from emulators.semantic_marker_codec import (
    DecodeDiagnosticKind,
    FrameType,
    decode_marker_bytes,
    deduplicate_valid_frames,
    encode_frame,
    parse_condition_payload,
)

from .bdf import read_bdf_header, write_bdf
from .bids_selection import select_final_attempts

BIDS_VERSION = "1.9.0"
LIVE_RATE_HZ = 125
SD_RATE_HZ = int(OPENBCI_SD_SAMPLE_RATE_HZ)
CHANNELS = [f"CH{i}" for i in range(1, 17)]
EVENT_COLUMNS = ["onset", "duration", "trial_type", "value", "sample", "source",
                 "condition_id", "epoch_id", "sequence_index", "lsl_timestamp"]
_NA = "n/a"  # events.tsv cells only (BIDS missing-value token); never used in eeg.json

# Montage wording is the repository's own: docs/CYTON_IMPEDANCE_MEASUREMENT_METHOD.md ("The normal Experiment 1
# assumption is powered on, gain 24, normal input, BIAS included, SRB2 included, SRB1 disconnected and lead-off
# disabled") and eeg/impedance_methods.py (SRB2 connected / bias settings).  The repository does not state the
# physical placement of the reference or ground, so the text points to the README, which says so.
EEG_REFERENCE_TEXT = ("SRB2 (Cyton/Daisy on-board reference, included on all 16 channels, SRB1 disconnected); "
                      "physical placement as in the protocol, see README")
EEG_GROUND_TEXT = ("BIAS (driven-ground output, included on all 16 channels); "
                   "physical placement as in the protocol, see README")

# Fields that are not standard BIDS eeg.json keys.  They are written to the companion file ``<stem>_eeg-extra.json``
# (never to eeg.json, whose schema rejects them) and each is described in the README ("Companion files").
COMPANION_SUFFIX = "_eeg-extra.json"
BIDSIGNORE_PATTERN = "*" + COMPANION_SUFFIX
EXTRA_EEG_JSON_KEYS = {
    "SampleCount": "true number of samples stored per channel (the BDF may carry zero padding in its last 1 s record)",
    "ADCResolutionBits": "ADC word size of the stored counts (24)",
    "MicrovoltsPerCount": "exact scale: microvolts per ADC count = 4.5/(2^23-1)/24 x 1e6",
    "FileFormat": "how BDF digital values map to physical values",
    "AcquisitionPath": "SD card or wireless live stream",
    "RunDirectory": "Run and attempt the recording came from (see sourcedata)",
    "Comments": "free-text notes on gaps, flagged rows, ignored marker bytes and the start-time source",
    "LiveGapCount": "number of loss gaps listed in events.tsv (live recordings)",
    "CorruptRowFlags": "number of D-96 corrupt-row flags listed in events.tsv (SD recordings)",
    "CounterBreaks": "number of sample-counter breaks listed in events.tsv (SD recordings)",
    "MarkerFramesDecoded": "number of de-duplicated semantic marker frames decoded from AUX1, per frame type (SD recordings)",
    "MarkerDecodeErrors": "number of AUX1 decode diagnostics listed as sd_marker_decode_error/note rows (SD recordings)",
    "MarkerEventMode": "frames (decoded semantic frames, the default) or all (one row per raw AUX1 nibble; not for publication)",
}
_CHUNK = 1 << 20


# --------------------------------------------------------------------------- helpers
def _git_head() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parent,
                             capture_output=True, text=True, timeout=10)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _find_key(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        if obj.get(key) not in (None, ""):
            return obj[key]
        for v in obj.values():
            found = _find_key(v, key)
            if found not in (None, ""):
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_key(v, key)
            if found not in (None, ""):
                return found
    return None


def _parse_dt(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(float(value))
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    try:
        dt = datetime.fromisoformat(str(value))
        return dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt
    except ValueError:
        return None


def _fmt(x: float) -> str:
    return f"{x:.6f}"


def _tsv(columns: list[str], rows: list[list[Any]]) -> str:
    def cell(c: Any) -> str:
        return re.sub(r"[\t\r\n]+", " ", str(c))

    lines = ["\t".join(columns)] + ["\t".join(cell(c) for c in r) for r in rows]
    return "\n".join(lines) + "\n"


def _write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=False) + "\n", encoding="utf-8")


def _read_live(path: Path) -> tuple[np.ndarray, np.ndarray]:
    """Return (lsl timestamps float64, counts int32 channels x samples)."""
    with open(path, "r", newline="") as fh:
        header = next(csv.reader(fh))
    if header[0] != "lsl_timestamp" or header[1:17] != CHANNELS:
        raise ValueError(f"unexpected live CSV header in {path}: {header[:3]}...")
    arr = np.loadtxt(path, delimiter=",", skiprows=1, ndmin=2, dtype=np.float64)
    if arr.size == 0:
        return np.zeros(0), np.zeros((16, 0), dtype=np.int32)
    counts = np.rint(arr[:, 1:17] / OPENBCI_ADS1299_SCALE_UV)
    return arr[:, 0].copy(), np.ascontiguousarray(counts.T.astype(np.int32))


def _read_markers(path: Optional[Path]) -> list[dict]:
    if path is None:
        return []
    with open(path, "r", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _read_conditions(path: Optional[Path]) -> list[dict]:
    if path is None:
        return []
    out = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                out.append(json.loads(line))
    return out


# --------------------------------------------------------------------------- recordings
def _live_recording(entry: dict, workdir_eeg: Path, stem: str, meta: dict, hw: dict) -> dict:
    ts, counts = _read_live(entry["live_csv_path"])
    n = counts.shape[1]
    period = 1.0 / LIVE_RATE_HZ
    events: list[list[Any]] = []
    gaps = 0
    if n > 1:
        dt = np.diff(ts)
        for i in np.nonzero(dt > 1.5 * period)[0]:
            missing_s = float(dt[i] - period)
            gaps += 1
            events.append([_fmt(i / LIVE_RATE_HZ), _fmt(missing_s), "live_gap", int(round(missing_s / period)),
                           int(i), "live_stream", _NA, _NA, _NA, _fmt(float(ts[i]))])
        for i in np.nonzero(dt <= 0)[0]:
            events.append([_fmt(i / LIVE_RATE_HZ), "0.000000", "live_timestamp_not_increasing", _fmt(float(dt[i])),
                           int(i), "live_stream", _NA, _NA, _NA, _fmt(float(ts[i]))])
    markers = _read_markers(entry["markers_csv_path"])
    conds = _read_conditions(entry["condition_events_path"])
    unplaced = 0

    def place(t: float) -> Optional[int]:
        if n == 0 or t < ts[0] - 1e-9 or t > ts[-1] + period:
            return None
        return int(min(np.searchsorted(ts, t - 1e-9, side="left"), n - 1))

    for m in markers:
        try:
            t = float(m["lsl_timestamp"])
        except (KeyError, TypeError, ValueError):
            unplaced += 1
            continue
        idx = place(t)
        if idx is None:
            unplaced += 1
            continue
        events.append([_fmt(idx / LIVE_RATE_HZ), "0.000000", "lsl_marker", m.get("marker", _NA), idx,
                       "lsl_markers.csv", _NA, _NA, _NA, _fmt(t)])
    for c in conds:
        try:
            t = float(c["lsl_timestamp"])
        except (KeyError, TypeError, ValueError):
            unplaced += 1
            continue
        idx = place(t)
        if idx is None:
            unplaced += 1
            continue
        seq = c.get("sequence_index", c.get("sequence_number", _NA))
        events.append([_fmt(idx / LIVE_RATE_HZ), "0.000000", str(c.get("event_type", "condition_event")),
                       c.get("condition_id", _NA), idx, "condition_events.v2.jsonl",
                       c.get("condition_id", _NA), c.get("epoch_id", _NA), seq, _fmt(t)])
    events.sort(key=lambda r: (float(r[0]), int(r[4])))
    start = None
    for m in markers:  # local clock <-> LSL pair
        try:
            local = _parse_dt(m.get("local_time"))
            if local is not None and n:
                start = local.timestamp() + (float(ts[0]) - float(m["lsl_timestamp"]))
                start = datetime.fromtimestamp(start)
                break
        except (KeyError, TypeError, ValueError):
            continue
    source = "first-sample LSL time converted through the first marker's local_time pair"
    if start is None:
        start = _parse_dt(entry.get("started_at")) or datetime(1985, 1, 1)
        source = "run started_at (no usable local_time/LSL pair)"
    comments = (
        f"Live wireless stream, {LIVE_RATE_HZ} Hz, counts = CSV microvolts / scale (exact). Samples are written "
        f"contiguously in arrival order with NO resampling or interpolation; {gaps} loss gap(s) are listed as "
        f"live_gap rows in events.tsv (onset = last sample before the gap on the file timeline, duration = missing "
        f"time from the LSL timestamps). File time runs behind true time after a gap; use the lsl_timestamp column. "
        f"{unplaced} host event(s) fell outside the recording and are not placed (see sourcedata). "
        f"Start time source: {source}."
    )
    return _finish(entry, workdir_eeg, stem, counts, LIVE_RATE_HZ, start, events, meta, hw, comments, "live",
                   {"LiveGapCount": gaps})


def _sd_marker_events(rows, mode: str) -> tuple[list[list[Any]], dict, int]:
    """AUX1 events for an SD recording: (event rows, {frame type: count}, number of decode diagnostics).

    Frame layout relied on: emulators/semantic_marker_codec.py -- encode_frame (start 0xA5, type, protocol version,
    4-byte event id, payload length, payload, CRC-16, end 0x5A; nibble-encoded onto SAFE_MARKER_ALPHABET, line ~28),
    decode_marker_bytes + deduplicate_valid_frames; the payload of CONDITION_ONSET is parse_condition_payload
    (condition_code, sequence_index, permutation_index, position).  The stream is the non-zero AUX1 bytes in file
    order (the same use as the repository's own SD marker reading); each byte remembers its row index.
    """

    nz = [(r.frame_index, r.marker_byte) for r in rows if r.marker_byte]
    out: list[list[Any]] = []
    if mode == "all":
        for i, (idx, b) in enumerate(nz):
            out.append([_fmt(idx / SD_RATE_HZ), _fmt(1 / SD_RATE_HZ), "sd_marker_byte", b, idx, "sd_card_aux1",
                        _NA, _NA, _NA, _NA])
        return out, {}, 0
    stream = bytes(b for _, b in nz)
    decoded = decode_marker_bytes(stream)
    dedup = deduplicate_valid_frames(decoded.frames)

    def row_of(offset: int) -> int:
        return nz[min(max(offset, 0), len(nz) - 1)][0]

    by_type: dict[str, int] = {}
    for frame in dedup.events:
        pattern = encode_frame(frame).marker_bytes
        at = stream.find(pattern)
        if at < 0:
            at = stream.find(pattern[:-1])  # SHORT_FRAME_RECOVERED: one byte short, last byte shared
        name = frame.frame_type.name
        by_type[name] = by_type.get(name, 0) + 1
        if at < 0:
            out.append([_fmt(0), _fmt(0), "sd_marker_decode_error", "frame_position_not_found", 0, "sd_card_aux1",
                        _NA, _NA, _NA, _NA])
            continue
        idx = row_of(at)
        cond = seq = _NA
        if frame.frame_type == FrameType.CONDITION_ONSET:
            ident = parse_condition_payload(frame.payload)
            value = f"{ident.condition_code}:{ident.sequence_index}:{ident.permutation_index}:{ident.position_within_permutation}"
            cond, seq = ident.condition_code, ident.sequence_index
        else:
            value = frame.payload.hex()
        out.append([_fmt(idx / SD_RATE_HZ), "0.000000", name, value, idx, "sd_card_aux1", cond, _NA, seq, _NA])
    errors = 0
    for d in decoded.diagnostics:
        errors += 1
        note = d.kind == DecodeDiagnosticKind.SHORT_FRAME_RECOVERED
        idx = row_of(d.marker_offset) if nz else 0
        out.append([_fmt(idx / SD_RATE_HZ), "0.000000", "sd_marker_decode_note" if note else "sd_marker_decode_error",
                    d.kind.name, idx, "sd_card_aux1", _NA, _NA, _NA, _NA])
    for c in dedup.conflicts:
        errors += 1
        out.append([_fmt(0), "0.000000", "sd_marker_decode_error", "CONFLICTING_DUPLICATE_FRAMES", 0, "sd_card_aux1",
                    _NA, _NA, _NA, _NA])
    return out, by_type, errors


def _sd_recording(entry: dict, workdir_eeg: Path, stem: str, meta: dict, hw: dict) -> dict:
    mode = meta.get("marker_event_mode", "frames")
    path = entry["sd_raw_path"]
    rows = parse_openbci_cyton_daisy_sd(path)
    n = len(rows)
    vals = np.array([r.channel_values_uv for r in rows], dtype=np.float64).reshape(n, 16)
    counts = np.ascontiguousarray(np.rint(vals / OPENBCI_ADS1299_SCALE_UV).astype(np.int32).T)
    by_line = {r.source_line_number: r.frame_index for r in rows}
    events: list[list[Any]] = []
    flagged = scan_sd_file(path).flagged
    for f in flagged:
        idx = by_line.get(f.line_number)
        if idx is None:
            continue
        events.append([_fmt(idx / SD_RATE_HZ), "0.000000", "sd_corrupt_row", f"{f.chip}:{f.arm}", idx, "sd_card",
                       _NA, _NA, _NA, _NA])
    breaks = 0
    prev = None
    for r in rows:
        if prev is not None and r.continuous_from_previous is False:
            breaks += 1
            events.append([_fmt(r.frame_index / SD_RATE_HZ), "0.000000", "sd_counter_break",
                           f"{prev.board_sample_counter}->{r.board_sample_counter}", r.frame_index, "sd_card",
                           _NA, _NA, _NA, _NA])
        prev = r
    marker_events, frames_by_type, decode_errors = _sd_marker_events(rows, mode)
    events.extend(marker_events)
    events.sort(key=lambda r: (float(r[0]), int(r[4])))
    start = _parse_dt(entry.get("started_at")) or datetime(1985, 1, 1)
    comments = (
        f"SD card recording, {SD_RATE_HZ} Hz, counts exactly as recorded by the stock parser; NO repair. "
        f"{len(flagged)} row/chip flag(s) from the D-96 corrupt-row scanner (sd_corrupt_row) and {breaks} sample-counter "
        f"break(s) (sd_counter_break) are listed in events.tsv; the flagged rows remain in the data unchanged. "
        + (f"AUX1 marker bytes are nibbles of multi-byte semantic frames (each sent twice); events.tsv has one row per "
           f"de-duplicated decoded frame (RUN_START, CONDITION_ONSET, RUN_END), onset = first row of the frame, "
           f"not aligned to host time. Decoded frames: {json.dumps(frames_by_type, sort_keys=True)}; "
           f"{decode_errors} decode diagnostic(s) listed as sd_marker_decode_error/note rows. The raw AUX1 bytes remain "
           f"in the SD file in sourcedata. " if mode == "frames" else
           f"RAW MODE (not for publication): one sd_marker_byte row per non-zero AUX1 row (a nibble, not an event). ") +

        f"The firmware's final partial row, cut by the v3.1.2 close, is not a data row and is not exported. "
        f"Start time is the run's started_at (the card has no first-sample clock); it is approximate."
    )
    return _finish(entry, workdir_eeg, stem, counts, SD_RATE_HZ, start, events, meta, hw, comments, "sd",
                   {"CorruptRowFlags": len(flagged), "CounterBreaks": breaks,
                    "MarkerFramesDecoded": frames_by_type, "MarkerDecodeErrors": decode_errors,
                    "MarkerEventMode": mode})


def _finish(entry, eeg_dir: Path, stem: str, counts: np.ndarray, rate: int, start: datetime,
            events: list[list[Any]], meta: dict, hw: dict, comments: str, kind: str, extra: dict) -> dict:
    n = counts.shape[1]
    write_bdf(eeg_dir / f"{stem}_eeg.bdf", counts, rate, CHANNELS, OPENBCI_ADS1299_SCALE_UV, start)
    sidecar = {
        "TaskName": meta["task"],
        "TaskDescription": "Recording during the preregistered VR display refresh-rate conditions (EMI aliasing study).",
        "SamplingFrequency": rate,
        "EEGReference": EEG_REFERENCE_TEXT,
        "EEGGround": EEG_GROUND_TEXT,
        "PowerLineFrequency": 50,
        "SoftwareFilters": {"none applied": {"Description": "the BDF holds unfiltered ADC counts"}},
        "HardwareFilters": {"none recorded": {
            "Description": "the run record states no hardware filter; ADS1299 gain 24, normal input"}},
        "EEGChannelCount": 16,
        "EOGChannelCount": 0, "ECGChannelCount": 0, "EMGChannelCount": 0, "MiscChannelCount": 0,
        "TriggerChannelCount": 0,
        "RecordingType": "continuous",
        "RecordingDuration": n / rate,
        "Manufacturer": "OpenBCI",
        "ManufacturersModelName": "Cyton + Daisy",
        "SoftwareVersions": f"Cyton firmware {hw['firmware']}; commit {hw['commit']}; runtime fingerprint {hw['fingerprint']}",
    }
    companion = {
        "SampleCount": n,
        "ADCResolutionBits": 24,
        "MicrovoltsPerCount": OPENBCI_ADS1299_SCALE_UV,
        "FileFormat": "BDF (24-bit counts; digital -8388608..8388607 = physical x scale, uV)",
        "AcquisitionPath": "SD card" if kind == "sd" else "wireless live stream",
        "RunDirectory": entry["run_id"] + "/" + entry["attempt_id"],
        "Comments": comments,
    }
    companion.update(extra)
    unknown = sorted(set(companion) - set(EXTRA_EEG_JSON_KEYS))
    if unknown:  # every companion field must be documented in the README
        raise ValueError(f"undocumented companion keys: {unknown}")
    _write_json(eeg_dir / f"{stem}_eeg.json", sidecar)
    _write_json(eeg_dir / f"{stem}{COMPANION_SUFFIX}", companion)
    (eeg_dir / f"{stem}_channels.tsv").write_text(
        _tsv(["name", "type", "units", "sampling_frequency", "status"],
             [[c, "EEG", "uV", rate, "good"] for c in CHANNELS]), encoding="utf-8")
    (eeg_dir / f"{stem}_events.tsv").write_text(_tsv(EVENT_COLUMNS, events), encoding="utf-8")
    _write_json(eeg_dir / f"{stem}_events.json", {
        "onset": {"Description": "Seconds from the first sample of THIS recording on its file timeline", "Units": "s"},
        "duration": {"Description": "Event duration (gaps: missing time from LSL timestamps)", "Units": "s"},
        "trial_type": {"Description": "Event type"},
        "value": {"Description": "Marker text, condition id, missing sample count or counter break"},
        "sample": {"Description": "0-based sample index in this recording"},
        "source": {"Description": "Where the event came from"},
        "condition_id": {"Description": "Condition identifier (host condition events)"},
        "epoch_id": {"Description": "Epoch identifier (host condition events)"},
        "sequence_index": {"Description": "Sequence index (host condition events)"},
        "lsl_timestamp": {"Description": "Original LSL timestamp (true time on the live clock)", "Units": "s"},
    })
    return {"stem": stem, "samples": n, "events": len(events), "start": start.isoformat()}


# --------------------------------------------------------------------------- dataset
def _readme(sel: dict, subject: str, task: str, citation: Optional[str], recs: list[dict], hw: dict) -> str:
    L = [f"# Experiment 1: EEG x VR EMI aliasing ({task}) - phantom recordings",
         "",
         "## Provenance",
         (f"Source tree: Main experiment. Only the ACCEPTED attempt of each Run (the accepted-attempt index) is exported."
          if sel.get("tree") == "main" else
          f"Source tree: technical validation (test data), campaign `{sel['campaign_id']}`. Only the newest completed, "
          f"not superseded attempt of each Run slot is exported (pair re-records from pair_attempts.json are honoured).")
         + f" Acquisition software commit(s): {hw['commit']}; runtime fingerprint(s): {hw['fingerprint']}. "
         f"Board: OpenBCI Cyton + Daisy, firmware {hw['firmware']}. "
         + ("Recordings are of a phantom, not a person." if subject.startswith("phantom") else f"Subject: {subject}."),
         "",
         "## Two recordings per Run",
         "- `acq-sd`: the SD card file, 250 Hz, the board's own integer counts exactly as recorded (no repair). "
         "Corrupt rows flagged by the D-96 scanner stay in the data and are listed in events.tsv.",
         "- `acq-live`: the wireless live stream, 125 Hz, counts recovered exactly from the CSV microvolts. "
         "The live stream loses some samples. Samples are written contiguously in arrival order, with NO "
         "resampling or interpolation; every loss is a `live_gap` row in events.tsv (onset = last sample before the "
         "gap, duration = missing time from the LSL timestamps). After a gap, file time runs behind true time: use "
         "the `lsl_timestamp` column of events.tsv for true time.",
         "- The two recordings are on different clocks. Each recording's onsets are measured from its own first "
         "sample. Alignment between the SD and live clocks is NOT part of this export (limitation).",
         "- Units: BDF stores 24-bit integer counts; physical value (uV) = count x 4.5/(2^23-1)/24 x 1e6. "
         "A partial final data record is zero-padded; the true sample count is in the companion "
         f"`{COMPANION_SUFFIX}` (`SampleCount`) and the BDF header.",
         "- No electrode positions were recorded, so no electrodes/coordsystem files exist.",
         "",
         "## Montage",
         f"Reference: {EEG_REFERENCE_TEXT}. Ground: {EEG_GROUND_TEXT}. Wording from the study's own method record "
         "(docs/CYTON_IMPEDANCE_MEASUREMENT_METHOD.md: 'powered on, gain 24, normal input, BIAS included, SRB2 "
         "included, SRB1 disconnected and lead-off disabled'; eeg/impedance_methods.py). The repository records no "
         "physical placement of the reference or ground and no electrode positions; refer to the study protocol.",
         "",
         "## Companion files (`*_eeg-extra.json`)",
         f"Next to every `*_eeg.json` there is a companion file with the same name ending `{COMPANION_SUFFIX}` "
         f"(for example `sub-{subject}_task-{task}_acq-live_run-01{COMPANION_SUFFIX}`). It holds the fields the BIDS "
         "EEG sidecar does not allow (the official bids-validator rejects additional keys in `*_eeg.json`), so that "
         "nothing is lost: the true sample count (`SampleCount`), the exact scaling from counts to microvolts "
         "(`ADCResolutionBits`, `MicrovoltsPerCount`, `FileFormat`), whether the recording came from the SD card or the "
         "wireless live stream (`AcquisitionPath`), the source Run and attempt folder (`RunDirectory`, path in "
         "sourcedata), and `Comments`, which states the number of live loss gaps (`LiveGapCount`), that live samples "
         "are written with no resampling or interpolation, the SD corrupt-row flags and counter breaks, and the start-time "
         f"source. The companion is listed in `.bidsignore` (`{BIDSIGNORE_PATTERN}`), so BIDS tools skip it; read it "
         "with any JSON reader. Every field: "
         + "; ".join(f"`{k}` = {v}" for k, v in EXTRA_EEG_JSON_KEYS.items()) + ".",
         "Extra events.tsv columns (`source`, `condition_id`, `epoch_id`, `sequence_index`, `lsl_timestamp`) are "
         "described in each recording's `_events.json`. Event types: `live_gap`, `live_timestamp_not_increasing`, "
         "`lsl_marker`, host condition events (their `event_type`), `sd_corrupt_row`, `sd_counter_break`, "
         "`sd_marker_frame` rows are the trial_type `RUN_START`, `CONDITION_ONSET`, `RUN_END` (one per de-duplicated "
        "decoded AUX1 frame; value = `condition_code:sequence_index:permutation_index:position` for CONDITION_ONSET, "
        "the 8-byte run tag in hex for RUN_START/RUN_END), `sd_marker_decode_error`, `sd_marker_decode_note`, and in "
        "the raw mode only (not for publication) `sd_marker_byte`.",
         "- `sourcedata/` holds the original SD TXT, live CSV, marker files and run manifest, byte-identical.",
         "",
         "## Exported attempts"]
    for e in sel["final"]:
        L.append(f"- run-{e['slot']:02d}: {e['run_id']}/{e['attempt_id']} ({e['status']}; started {e['started_at']}, "
                 f"stopped {e['stopped_at']})")
    L += ["", "## Attempts NOT exported", ""]
    if sel["excluded"]:
        L += ["| run | attempt | reason code | reason |", "|---|---|---|---|"]
        for x in sel["excluded"]:
            L.append(f"| {x['run_id']} | {x['attempt_id']} | {x['reason_code']} | {str(x['reason_text']).replace('|', '/')} |")
    else:
        L.append("None.")
    L += ["", "## License", "CC0 1.0.", "", "## Please cite",
          citation or "[CITATION - to be completed by the authors before publication]", ""]
    return "\n".join(L)


def build_bids_dataset(data_root, campaign_id, workdir, zip_path, *, subject="phantom01", task="aliasing",
                       licence="CC0", citation=None, authors=None, tree=None, validate_accepted_index=True,
                       marker_event_mode="frames") -> dict:
    """Build the BIDS-EEG dataset in ``workdir``, zip it with streamed sourcedata, verify, delete ``workdir``.

    Returns a summary dict: ``ok``, ``zip_path``, ``zip_sha256``, ``zip_size``, ``files`` (name -> size),
    ``workdir_removed``, ``exported``, ``excluded``, ``message``.
    """

    work = Path(workdir)
    zpath = Path(zip_path)
    if work.exists() and any(work.iterdir()):
        raise ValueError(f"workdir {work} must not exist or be empty")
    if marker_event_mode not in ("frames", "all"):
        raise ValueError("marker_event_mode must be 'frames' (decoded, default) or 'all' (raw nibbles, not for publication)")
    sel = select_final_attempts(data_root, campaign_id, tree=tree, validate_accepted_index=validate_accepted_index)
    work.mkdir(parents=True, exist_ok=True)
    sub = f"sub-{subject}"
    eeg_dir = work / sub / "eeg"
    eeg_dir.mkdir(parents=True)

    commits, prints, firmwares = set(), set(), set()
    for e in sel["final"]:
        man = json.loads(e["run_manifest_path"].read_text(encoding="utf-8")) if e["run_manifest_path"] else {}
        e["_firmware"] = str(_find_key(man, "firmware_version") or "")
        if e["_firmware"]:
            firmwares.add(e["_firmware"])
        if e.get("commit"):
            commits.add(e["commit"])
        if e.get("runtime_fingerprint"):
            prints.add(e["runtime_fingerprint"])
    hw = {"firmware": ", ".join(sorted(firmwares)) or "unknown (not in the run record)",
          "commit": ", ".join(sorted(commits)) or "unknown", "fingerprint": ", ".join(sorted(prints)) or "unknown"}
    meta = {"task": task, "marker_event_mode": marker_event_mode}

    _write_json(work / "dataset_description.json", {
        "Name": "EEG x VR EMI aliasing, Experiment 1 (phantom recordings)",
        "BIDSVersion": BIDS_VERSION,
        "DatasetType": "raw",
        "License": licence,
        "Authors": list(authors) if authors else ["[AUTHORS]"],
        "GeneratedBy": [
            {"Name": "EEG-VR-EMI-experiment1 acquisition", "Version": hw["commit"],
             "Description": f"Runtime fingerprint(s): {hw['fingerprint']}"},
            {"Name": "eeg.research_export.bids", "Version": _git_head(),
             "Description": "BIDS publish-step exporter (BDF counts, exact scaling)"},
        ],
    })
    (work / "participants.tsv").write_text(_tsv(["participant_id", "species", "type"], [[sub, "n/a", "phantom" if subject.startswith("phantom") else "participant"]]),
                                           encoding="utf-8")
    _write_json(work / "participants.json", {
        "participant_id": {"Description": "Participant identifier"},
        "species": {"Description": "Not applicable: the subject is an electrical phantom"},
        "type": {"Description": "Kind of subject recorded"},
    })

    recs: list[dict] = []
    sourcedata: list[tuple[str, Path]] = []
    for e in sel["final"]:
        rn = f"{e['slot']:02d}"
        hwe = dict(hw, firmware=e["_firmware"] or hw["firmware"])
        base = f"{sub}_task-{task}"
        if e["sd_raw_path"]:
            stem = f"{base}_acq-sd_run-{rn}"
            recs.append(_sd_recording(e, eeg_dir, stem, meta, hwe))
        if e["live_csv_path"]:
            stem = f"{base}_acq-live_run-{rn}"
            recs.append(_live_recording(e, eeg_dir, stem, meta, hwe))
        sd = f"sourcedata/{sub}/run-{rn}"
        for arc, key in ((f"{sd}/sd/", "sd_raw_path"), (f"{sd}/live/", "live_csv_path"),
                         (f"{sd}/host_events/", "markers_csv_path"), (f"{sd}/host_events/", "condition_events_path"),
                         (f"{sd}/", "run_manifest_path")):
            if e[key]:
                sourcedata.append((arc + e[key].name, e[key]))
    (work / "README").write_text(_readme(sel, subject, task, citation, recs, hw), encoding="utf-8")
    (work / ".bidsignore").write_text(BIDSIGNORE_PATTERN + "\n", encoding="utf-8")

    tree = sorted(p for p in work.rglob("*") if p.is_file())
    expected: dict[str, int] = {p.relative_to(work).as_posix(): p.stat().st_size for p in tree}
    for arc, src in sourcedata:
        expected[arc] = src.stat().st_size

    zpath.parent.mkdir(parents=True, exist_ok=True)
    result = {"ok": False, "zip_path": str(zpath), "files": expected, "exported": [
        {"run_id": e["run_id"], "attempt_id": e["attempt_id"]} for e in sel["final"]],
        "excluded": sel["excluded"], "workdir_removed": False, "recordings": recs}
    try:
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            for p in tree:
                zf.write(p, p.relative_to(work).as_posix())
            for arc, src in sourcedata:
                info = zipfile.ZipInfo.from_file(src, arc)
                info.compress_type = zipfile.ZIP_DEFLATED
                with open(src, "rb") as fin, zf.open(info, "w", force_zip64=True) as fout:
                    shutil.copyfileobj(fin, fout, _CHUNK)
        with zipfile.ZipFile(zpath) as zf:
            bad = zf.testzip()
            sizes = {i.filename: i.file_size for i in zf.infolist()}
        if bad is not None or sizes != expected:
            raise RuntimeError(f"zip verification failed (bad member: {bad}; "
                               f"member/size mismatch: {sorted(set(sizes.items()) ^ set(expected.items()))[:5]})")
    except Exception as exc:  # leave workdir in place
        result["message"] = f"zip failed: {exc}; workdir {work} left in place"
        return result
    digest = hashlib.sha256()
    with open(zpath, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    shutil.rmtree(work)
    result.update(ok=True, zip_sha256=digest.hexdigest(), zip_size=zpath.stat().st_size, workdir_removed=True,
                  message="ok")
    return result


# --------------------------------------------------------------------------- structure checker
_NAME_RE = re.compile(
    r"^(sub-[A-Za-z0-9]+)(_ses-[A-Za-z0-9]+)?(_task-[A-Za-z0-9]+)(_acq-[A-Za-z0-9]+)?(_run-[0-9]+)?"
    r"_(eeg-extra|eeg|channels|events)\.(bdf|json|tsv)$")
_SUFFIX_EXT = {"eeg": {"bdf", "json"}, "channels": {"tsv"}, "events": {"tsv", "json"}, "eeg-extra": {"json"}}


def _read_tsv(path: Path) -> tuple[list[str], list[list[str]]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines:
        return [], []
    return lines[0].split("\t"), [ln.split("\t") for ln in lines[1:]]


def _num(s: str) -> Optional[float]:
    try:
        return float(s)
    except ValueError:
        return None


def check_bids_structure(root) -> list[str]:
    """Return a list of problems (empty = structure OK) for the BIDS-EEG rules this export relies on."""

    root = Path(root)
    errs: list[str] = []
    dd = root / "dataset_description.json"
    if not dd.is_file():
        errs.append("dataset_description.json missing")
    else:
        try:
            d = json.loads(dd.read_text(encoding="utf-8"))
        except ValueError:
            d = {}
            errs.append("dataset_description.json is not valid JSON")
        for k in ("Name", "BIDSVersion", "License", "DatasetType"):
            if not isinstance(d.get(k), str) or not d.get(k):
                errs.append(f"dataset_description.json: {k} missing or not a string")
        if d.get("DatasetType") not in (None, "raw", "derivative"):
            errs.append("dataset_description.json: DatasetType must be raw or derivative")
        if "Authors" in d and not (isinstance(d["Authors"], list) and all(isinstance(a, str) for a in d["Authors"])):
            errs.append("dataset_description.json: Authors must be a list of strings")
        if "GeneratedBy" in d and not (isinstance(d["GeneratedBy"], list)
                                       and all(isinstance(g, dict) and "Name" in g for g in d["GeneratedBy"])):
            errs.append("dataset_description.json: GeneratedBy must be a list of objects with Name")
    if not (root / "README").is_file() and not (root / "README.md").is_file():
        errs.append("README missing")
    pt = root / "participants.tsv"
    if not pt.is_file():
        errs.append("participants.tsv missing")
    else:
        cols, rows = _read_tsv(pt)
        if not cols or cols[0] != "participant_id":
            errs.append("participants.tsv: first column must be participant_id")
        for r in rows:
            if not r or not r[0].startswith("sub-"):
                errs.append("participants.tsv: participant_id must start with sub-")
    if not (root / "participants.json").is_file():
        errs.append("participants.json missing")

    ignore_file = root / ".bidsignore"
    ignored = ignore_file.read_text(encoding="utf-8").split() if ignore_file.is_file() else []
    subs = sorted(p for p in root.glob("sub-*") if p.is_dir())
    n_companion = 0
    if not subs:
        errs.append("no sub-* directory")
    n_bdf = 0
    for sdir in subs:
        eeg = sdir / "eeg"
        if not eeg.is_dir():
            errs.append(f"{sdir.name}: eeg directory missing")
            continue
        for f in sorted(eeg.iterdir()):
            m = _NAME_RE.match(f.name)
            if not m or m.group(1) != sdir.name or f.suffix[1:] not in _SUFFIX_EXT[m.group(6)]:
                errs.append(f"{f.name}: file name does not follow sub-ses?-task-acq?-run?-suffix order/pattern")
            elif m.group(6) == "eeg-extra":
                n_companion += 1
                if not (eeg / (f.name[: -len(COMPANION_SUFFIX)] + "_eeg.bdf")).is_file():
                    errs.append(f"{f.name}: no matching *_eeg.bdf recording")
        for bdf in sorted(eeg.glob("*_eeg.bdf")):
            n_bdf += 1
            stem = bdf.name[: -len("_eeg.bdf")]
            try:
                h = read_bdf_header(bdf)
            except (ValueError, OSError) as exc:
                errs.append(f"{bdf.name}: unreadable BDF header ({exc})")
                continue
            for suffix in ("_eeg.json", "_channels.tsv", "_events.tsv", COMPANION_SUFFIX):
                if not (eeg / (stem + suffix)).is_file():
                    errs.append(f"{stem}{suffix} missing")
            if set(h["dimensions"]) != {"uV"}:
                errs.append(f"{bdf.name}: BDF physical dimension must be uV, got {sorted(set(h['dimensions']))}")
            js = eeg / f"{stem}_eeg.json"
            if js.is_file():
                try:
                    j = json.loads(js.read_text(encoding="utf-8"))
                except ValueError:
                    j = {}
                    errs.append(f"{js.name}: not valid JSON")
                for k, typ in (("TaskName", str), ("EEGReference", str), ("PowerLineFrequency", (int, float, str)),
                               ("SamplingFrequency", (int, float)), ("EEGChannelCount", int),
                               ("SoftwareFilters", (str, dict))):
                    if k not in j:
                        errs.append(f"{js.name}: required key {k} missing")
                    elif isinstance(j[k], bool) or not isinstance(j[k], typ):
                        errs.append(f"{js.name}: {k} has the wrong type")
                for k in sorted(set(j) & set(EXTRA_EEG_JSON_KEYS)):
                    errs.append(f"{js.name}: {k} belongs in the companion {stem}{COMPANION_SUFFIX}, not in eeg.json")
                if j.get("RecordingType") not in (None, "continuous", "epoched", "discontinuous"):
                    errs.append(f"{js.name}: RecordingType invalid")
                if isinstance(j.get("SamplingFrequency"), (int, float)) and j["SamplingFrequency"] != h["sampling_rate_hz"]:
                    errs.append(f"{js.name}: SamplingFrequency {j['SamplingFrequency']} != BDF header {h['sampling_rate_hz']}")
                if isinstance(j.get("EEGChannelCount"), int) and j["EEGChannelCount"] != h["n_channels"]:
                    errs.append(f"{js.name}: EEGChannelCount {j['EEGChannelCount']} != BDF channels {h['n_channels']}")
            ch = eeg / f"{stem}_channels.tsv"
            if ch.is_file():
                cols, rows = _read_tsv(ch)
                for c in ("name", "type", "units"):
                    if c not in cols:
                        errs.append(f"{ch.name}: required column {c} missing")
                if len(rows) != h["n_channels"]:
                    errs.append(f"{ch.name}: {len(rows)} rows but BDF has {h['n_channels']} channels")
                if "name" in cols and [r[cols.index('name')] for r in rows] != h["labels"]:
                    errs.append(f"{ch.name}: channel names differ from the BDF header")
                if "units" in cols and any(r[cols.index("units")] != "uV" for r in rows):
                    errs.append(f"{ch.name}: units must be uV")
                if "sampling_frequency" in cols and any(
                        _num(r[cols.index("sampling_frequency")]) != h["sampling_rate_hz"] for r in rows):
                    errs.append(f"{ch.name}: sampling_frequency differs from the BDF header")
            ev = eeg / f"{stem}_events.tsv"
            if ev.is_file():
                cols, rows = _read_tsv(ev)
                if cols[:2] != ["onset", "duration"]:
                    errs.append(f"{ev.name}: first columns must be onset, duration")
                else:
                    onsets = [_num(r[0]) for r in rows]
                    if any(o is None or o < 0 for o in onsets):
                        errs.append(f"{ev.name}: onset must be numeric and non-negative")
                    elif onsets != sorted(onsets):
                        errs.append(f"{ev.name}: onsets are not sorted")
                    for r in rows:
                        if len(r) != len(cols):
                            errs.append(f"{ev.name}: a row has {len(r)} cells, expected {len(cols)}")
                            break
                        d = r[1]
                        if d != "n/a" and (_num(d) is None or _num(d) < 0):
                            errs.append(f"{ev.name}: duration must be n/a or non-negative")
                            break
    if n_companion and BIDSIGNORE_PATTERN not in ignored:
        errs.append(f".bidsignore does not list {BIDSIGNORE_PATTERN} (the companion files would fail the validator)")
    if subs and n_bdf == 0:
        errs.append("no *_eeg.bdf recordings found")
    return errs
