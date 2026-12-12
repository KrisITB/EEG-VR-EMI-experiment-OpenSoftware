from __future__ import annotations

import binascii
import json
from pathlib import Path

import pytest

from emulators.semantic_marker_codec import (
    SAFE_MARKER_ALPHABET,
    DecodeDiagnosticKind,
    FrameType,
    SemanticMarkerFrame,
    build_condition_payload,
    compact_run_tag,
    decode_marker_bytes,
    deduplicate_valid_frames,
    encode_frame,
)


FIXTURE_PATH = Path(__file__).parent / "fixtures" / "phase3b_semantic_frame_goldens.json"
GOLDENS = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
TEST_ALPHABET = b"9()_oOfghklnNM,."


def _frame(name: str) -> SemanticMarkerFrame:
    golden = GOLDENS["frames"][name]
    return SemanticMarkerFrame(
        frame_type=FrameType(golden["frame_type"]),
        protocol_version=GOLDENS["protocol_version"],
        semantic_event_id=golden["event_id"],
        payload=bytes.fromhex(golden["payload_hex"]),
    )


def _test_nibble_encode(raw: bytes) -> bytes:
    return bytes(value for byte in raw for value in (TEST_ALPHABET[byte >> 4], TEST_ALPHABET[byte & 0x0F]))


def _encoded(name: str) -> bytes:
    return GOLDENS["frames"][name]["encoded_ascii"].encode("ascii")


@pytest.mark.parametrize("name", list(GOLDENS["frames"]))
def test_superseded_phase3b_fixed_golden_vectors_remain_decodable(name):
    golden = GOLDENS["frames"][name]
    decoded = decode_marker_bytes(_encoded(name))
    assert decoded.frames == (_frame(name),)
    assert decoded.diagnostics == ()
    assert bytes.fromhex(golden["raw_hex"])[-3:-1].hex() == golden["checksum_hex"]


@pytest.mark.parametrize("name", list(GOLDENS["frames"]))
def test_checksums_match_independent_binascii_oracle(name):
    golden = GOLDENS["frames"][name]
    raw = bytes.fromhex(golden["raw_hex"])
    independent = binascii.crc_hqx(raw[1:-3], 0xFFFF)
    assert independent == int(golden["checksum_hex"], 16)


@pytest.mark.parametrize("name", list(GOLDENS["frames"]))
def test_superseded_fixture_is_not_regenerated(name):
    with pytest.raises(ValueError, match="superseded"):
        encode_frame(_frame(name))


def test_safe_alphabet_is_exact_printable_sdk_unused_subset():
    assert SAFE_MARKER_ALPHABET == TEST_ALPHABET
    assert len(set(SAFE_MARKER_ALPHABET)) == 16
    reserved = {0, 10, 13, ord("`"), ord("b"), ord("s"), ord("v"), ord("x"), ord("z"), ord("/")}
    assert reserved.isdisjoint(SAFE_MARKER_ALPHABET)
    assert all(33 <= value <= 126 for value in SAFE_MARKER_ALPHABET)


@pytest.mark.parametrize("unsafe", [0, 10, 13, ord("`"), ord("b"), ord("s"), ord("/")])
def test_decoder_reports_reserved_or_unsafe_marker_bytes(unsafe):
    result = decode_marker_bytes(bytes([unsafe]) + _encoded("run_start"))
    assert result.frames == (_frame("run_start"),)
    assert any(item.kind is DecodeDiagnosticKind.UNSAFE_BYTE for item in result.diagnostics)


def test_truncated_frame_is_not_a_semantic_event():
    encoded = _encoded("run_start")[:-4]
    result = decode_marker_bytes(encoded)
    assert result.frames == ()
    assert result.diagnostics[-1].kind is DecodeDiagnosticKind.INCOMPLETE_FRAME


def test_invalid_declared_length_is_reported_and_not_decoded():
    raw = bytearray.fromhex(GOLDENS["frames"]["condition_onset"]["raw_hex"])
    raw[7] = 200
    result = decode_marker_bytes(_test_nibble_encode(raw))
    assert result.frames == ()
    assert any(item.kind is DecodeDiagnosticKind.INVALID_LENGTH for item in result.diagnostics)


def test_invalid_checksum_is_reported():
    raw = bytearray.fromhex(GOLDENS["frames"]["run_start"]["raw_hex"])
    raw[-3] ^= 0x01
    result = decode_marker_bytes(_test_nibble_encode(raw))
    assert result.frames == ()
    assert result.diagnostics[-1].kind is DecodeDiagnosticKind.INVALID_CHECKSUM


def test_invalid_end_delimiter_is_reported():
    raw = bytearray.fromhex(GOLDENS["frames"]["run_start"]["raw_hex"])
    raw[-1] = 0x55
    result = decode_marker_bytes(_test_nibble_encode(raw))
    assert result.frames == ()
    assert result.diagnostics[-1].kind is DecodeDiagnosticKind.INVALID_END_DELIMITER


def test_decoder_resynchronizes_after_corrupt_candidate():
    corrupt = bytearray.fromhex(GOLDENS["frames"]["run_start"]["raw_hex"])
    corrupt[-3] ^= 0x01
    valid = _encoded("run_end")
    result = decode_marker_bytes(_test_nibble_encode(corrupt) + valid)
    assert result.frames == (_frame("run_end"),)
    assert any(item.kind is DecodeDiagnosticKind.INVALID_CHECKSUM for item in result.diagnostics)


def test_multiple_consecutive_valid_frames_decode_independently():
    frames = tuple(_frame(name) for name in GOLDENS["frames"])
    result = decode_marker_bytes(b"".join(_encoded(name) for name in GOLDENS["frames"]))
    assert result.frames == frames


def test_partial_original_followed_by_valid_resend_accepts_resend():
    encoded = _encoded("condition_onset")
    result = decode_marker_bytes(encoded[:20] + encoded)
    assert result.frames == (_frame("condition_onset"),)
    assert any(
        item.kind
        in {
            DecodeDiagnosticKind.INVALID_LENGTH,
            DecodeDiagnosticKind.INCOMPLETE_FRAME,
            DecodeDiagnosticKind.INVALID_CHECKSUM,
            DecodeDiagnosticKind.INVALID_END_DELIMITER,
        }
        for item in result.diagnostics
    )


def test_valid_original_and_resend_deduplicate_to_one_event():
    frame = _frame("run_start")
    decoded = decode_marker_bytes(_encoded("run_start") * 2)
    result = deduplicate_valid_frames(decoded.frames)
    assert result.events == (frame,)
    assert result.duplicate_counts == {(1, 1, 16909060): 2}
    assert result.conflicts == ()


def test_same_event_id_with_different_valid_payload_is_hard_conflict():
    original = _frame("condition_onset")
    conflict = SemanticMarkerFrame(
        frame_type=original.frame_type,
        protocol_version=original.protocol_version,
        semantic_event_id=original.semantic_event_id,
        payload=original.payload[:-1] + bytes((original.payload[-1] ^ 1,)),
    )
    result = deduplicate_valid_frames((original, conflict))
    assert result.events == ()
    assert len(result.conflicts) == 1
    assert result.conflicts[0].hard_conflict is True


def test_compact_payload_builders_are_fixed_width_and_run_tag_is_deterministic():
    tag = compact_run_tag("aliasing_nyquist_proof-run-001", protocol_version=2)
    assert len(tag) == 8
    assert tag == compact_run_tag("aliasing_nyquist_proof-run-001", protocol_version=2)
    assert tag != compact_run_tag("aliasing_nyquist_proof-run-002", protocol_version=2)
    assert len(build_condition_payload(
        condition_code=3,
        sequence_index=17,
        permutation_index=34,
        position_within_permutation=0,
    )) == 6
