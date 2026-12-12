"""A small synthetic data root laid out like the real technical-validation campaign (same file layout, tiny files).

It is the stand-in used by the validator test and by a dry run of the real-records checks; the generator is the only
thing in this file besides a smoke test of the whole export on it.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from eeg.acquisition.openbci_sd import OPENBCI_ADS1299_SCALE_UV

SYNTH_CAMPAIGN = "4fa97f2e712a482abb87813fcf9e9201"
LSL_T0 = 1_000_000.0


def _hex_row(counter: int, counts: list[int], aux=(0, 0, 0)) -> str:
    return ",".join([f"{counter % 256:02X}"] + [f"{v & 0xFFFFFF:06X}" for v in counts] + [f"{a:04X}" for a in aux]) + "\n"


def _aux_stream(slot: int) -> bytes:
    """One RUN_START, 96 CONDITION_ONSET and one RUN_END frame, each sent twice, as the card's AUX1 bytes (one nibble per row)."""
    from emulators.semantic_marker_codec import FrameType, SemanticMarkerFrame, build_condition_payload, encode_frame

    def frame(kind, eid, payload):
        return encode_frame(SemanticMarkerFrame(kind, 2, eid, payload)).marker_bytes * 2

    out = frame(FrameType.RUN_START, 1, bytes(range(slot, slot + 8)))
    for k in range(96):
        out += frame(FrameType.CONDITION_ONSET, 10 + k, build_condition_payload(condition_code=1 + k % 4, sequence_index=k, permutation_index=k // 4, position_within_permutation=k % 4))
    return out + frame(FrameType.RUN_END, 999, bytes(range(slot, slot + 8)))


def make_synthetic_root(root: Path, *, slots=(1, 2, 3, 4, 5, 6), sd_rows=9000, live_rows=700, seed=11) -> Path:
    """Write ``root/experiment1/technical_validation/unassigned/run_00N/attempt_04`` for each slot.

    Slots 5 and 6 are superseded by a pair redo (ledger row, pair 3) and Run 6 has no card file, like the real campaign.
    """
    rng = np.random.default_rng(seed)
    base = root / "experiment1" / "technical_validation" / "unassigned"
    for slot in slots:
        d = base / f"run_{slot:03d}" / "attempt_04"
        for sub in ("raw/sd", "raw/wireless", "raw/host_events"):
            (d / sub).mkdir(parents=True)
        superseded = slot in (5, 6)
        meta = {
            "started_at": f"2026-11-12T0{slot}:00:00+00:00", "completed_at": f"2026-11-12T0{slot}:10:00+00:00",
            "disposition": "excluded" if superseded else "sd_attached", "campaign_id": SYNTH_CAMPAIGN,
            "semantic_campaign_id": SYNTH_CAMPAIGN, "purpose_snapshot": {"campaign_id": SYNTH_CAMPAIGN}, "status_details": {"abort_reason": None},
        }
        (d / "run_manifest.json").write_text(json.dumps({"operational_metadata": meta, "runtime_fingerprint": "f" * 64}), encoding="utf-8")
        if slot != 6:
            base_counts = [100_000 * (c + 1) for c in range(16)]
            lines, counter = ["%STOP AT\n", "01B579D2\n"], 0
            aux = _aux_stream(slot)
            assert len(aux) + 20 < sd_rows
            for i in range(sd_rows):
                a1 = aux[i - 10] if 10 <= i < 10 + len(aux) else 0
                lines.append(_hex_row(counter, [b + int(rng.integers(-50, 50)) for b in base_counts], (a1, 0, 0)))
                counter += 1
            lines += ["%START AT\n", "01DC9066\n", "%STOP AT\n", "01DCB19C\n"]
            for _ in range(100):
                lines.append(_hex_row(counter, [b + int(rng.integers(-50, 50)) for b in base_counts]))
                counter += 1
            text = "".join(lines).encode() + b"97,15D7ED,054" + b"\x00" * 40
            (d / "raw" / "sd" / f"OBCI_{0x80 + slot:02X}.TXT").write_bytes(text)
        # live stream: 125 Hz, one gap of 5 samples after sample 300, values are exact counts x scale
        ts = LSL_T0 + np.arange(live_rows) * 0.008
        ts[300:] += 5 * 0.008
        rows = ["lsl_timestamp," + ",".join(f"CH{i}" for i in range(1, 17))]
        for t in ts:
            counts = [100_000 * (c + 1) + int(rng.integers(-50, 50)) for c in range(16)]
            rows.append(repr(float(t)) + "," + ",".join(repr(float(v * OPENBCI_ADS1299_SCALE_UV)) for v in counts))
        (d / "raw" / "wireless" / "continuous_eeg.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        (d / "raw" / "host_events" / "lsl_markers.csv").write_text(
            "lsl_timestamp,local_time,marker\n"
            f"{LSL_T0 + 0.01!r},2026-11-12T0{slot}:00:01.000000,PROTOCOL_START\n"
            f"{LSL_T0 + 0.1!r},2026-11-12T0{slot}:00:01.090000,BASELINE_PRE_START\n", encoding="utf-8")
        events = []
        for k in range(96):
            t = LSL_T0 + 0.2 + k * 0.04
            for kind, extra in (("CONDITION_START", 0.0), ("CONDITION_END", 0.02)):
                events.append({"condition_id": f"cond-{k:03d}", "epoch_id": f"run_{slot:03d}-epoch-{k:03d}", "event_type": kind,
                               "lsl_timestamp": t + extra, "sequence_index": k, "run_id": f"run_{slot:03d}"})
        (d / "raw" / "host_events" / "condition_events.v2.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    (base / "pair_attempts.json").write_text(json.dumps({"schema_version": "pair_attempt_ledger.v1", "rows": [{
        "attempt_key": "run_006_attempt_04", "pair_id": f"{SYNTH_CAMPAIGN}/experiment1.v1-pair-03", "reason_code": "sd_file_full",
        "reason_text": "SD file is full", "run_id": "run_006", "scope": "technical_validation", "generation": 1}]}), encoding="utf-8")
    return root


def test_synthetic_root_exports_and_passes_structure_check(tmp_path):
    from eeg.research_export.bids import build_bids_dataset, check_bids_structure
    import zipfile

    root = make_synthetic_root(tmp_path / "data")
    result = build_bids_dataset(root, SYNTH_CAMPAIGN, tmp_path / "work", tmp_path / "out.zip")
    assert result["ok"], result.get("message")
    assert not (tmp_path / "work").exists()
    with zipfile.ZipFile(tmp_path / "out.zip") as archive:
        archive.extractall(tmp_path / "unzipped")
    assert check_bids_structure(tmp_path / "unzipped") == []
