from __future__ import annotations

import binascii
import json
from pathlib import Path

import pytest

from emulators.run_signature_matching import (
    build_host_run_marker_manifest,
    match_condition_events_to_manifest,
)
from emulators.semantic_marker_codec import (
    SEMANTIC_MARKER_PROTOCOL_VERSION,
    ConditionIdentity,
    DecodeDiagnosticKind,
    FrameType,
    SemanticMarkerFrame,
    build_condition_payload,
    decode_marker_bytes,
    encode_frame,
    parse_condition_payload,
)


FIXTURE = Path(__file__).parent / "fixtures" / "phase4a_semantic_frame_goldens.json"
GOLDENS = json.loads(FIXTURE.read_text(encoding="utf-8"))


def _frame(name: str) -> SemanticMarkerFrame:
    row = GOLDENS["frames"][name]
    return SemanticMarkerFrame(
        FrameType(row["frame_type"]),
        GOLDENS["protocol_version"],
        row["event_id"],
        bytes.fromhex(row["payload_hex"]),
    )


def test_protocol_v2_golden_vectors_use_independent_crc_oracle():
    assert SEMANTIC_MARKER_PROTOCOL_VERSION == 2
    for name, golden in GOLDENS["frames"].items():
        encoded = encode_frame(_frame(name))
        assert encoded.raw_bytes.hex() == golden["raw_hex"]
        assert encoded.marker_bytes.decode("ascii") == golden["encoded_ascii"]
        assert encoded.checksum == int(golden["checksum_hex"], 16)
        assert binascii.crc_hqx(encoded.raw_bytes[1:-3], 0xFFFF) == encoded.checksum


def test_compact_condition_does_not_repeat_run_tag_and_recovers_permutation():
    run_tag = bytes.fromhex(GOLDENS["run_tag_hex"])
    payload = build_condition_payload(
        condition_code=3,
        sequence_index=17,
        permutation_index=34,
        position_within_permutation=0,
    )
    assert len(payload) == 6
    assert run_tag not in payload
    assert parse_condition_payload(payload) == ConditionIdentity(3, 17, 34, 0)


def test_position_zero_condition_recovers_permutation_without_board_frame():
    identity = parse_condition_payload(
        build_condition_payload(
            condition_code=7,
            sequence_index=0,
            permutation_index=413,
            position_within_permutation=0,
        )
    )
    assert identity.permutation_index == 413
    assert identity.position_within_permutation == 0
    assert FrameType.PERMUTATION_ONSET not in {
        frame.frame_type for frame in (_frame("run_start"), _frame("condition_onset"), _frame("run_end"))
    }


def test_condition_events_match_uniquely_to_host_manifest():
    manifest = build_host_run_marker_manifest(
        "phase4a-run-one",
        protocol_version=2,
        expected_event_ids=(100, 101, 102),
        expected_conditions=((101, ConditionIdentity(3, 17, 34, 0)),),
    )
    condition = SemanticMarkerFrame(
        FrameType.CONDITION_ONSET,
        2,
        101,
        build_condition_payload(
            condition_code=3,
            sequence_index=17,
            permutation_index=34,
            position_within_permutation=0,
        ),
    )
    result = match_condition_events_to_manifest((condition,), (manifest,))
    assert result.matches == ((condition, manifest),)
    assert result.unmatched == ()
    assert result.ambiguous == ()


def test_codec_version_mismatch_is_explicitly_rejected():
    legacy = json.loads(
        (Path(__file__).parent / "fixtures" / "phase3b_semantic_frame_goldens.json").read_text(
            encoding="utf-8"
        )
    )
    marker_bytes = legacy["frames"]["run_start"]["encoded_ascii"].encode("ascii")
    historical = decode_marker_bytes(marker_bytes)
    assert historical.frames[0].protocol_version == 1
    current_only = decode_marker_bytes(marker_bytes, expected_protocol_version=2)
    assert current_only.frames == ()
    assert current_only.diagnostics[-1].kind is DecodeDiagnosticKind.CODEC_VERSION_MISMATCH


def test_encoder_does_not_generate_superseded_protocol_v1_artifacts():
    frame = SemanticMarkerFrame(FrameType.RUN_START, 1, 7, b"12345678")
    with pytest.raises(ValueError, match="superseded"):
        encode_frame(frame)
