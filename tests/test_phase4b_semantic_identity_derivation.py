"""Phase 4B must rebuild the host Run identity the acquisition actually emitted.

Regression cover for the extraction-stage defect in which
``RunBundleFinalizer._phase4b_result`` always rebuilt the host marker manifest
with the historical run-derived compact tag. Acquisition emits an
*attempt*-derived tag in the RUN_START/RUN_END payload whenever the semantic
evidence records the attempt-derived identity, so the rebuilt manifest
disagreed with every boundary payload. ``align_normalized_events`` then failed
with "A run boundary payload conflicts with the host Run identity", the primary
fit was never produced, and every SD epoch selection came back
``alignment_fit_invalid`` -- surfacing at the stage boundary as
``extract_run`` blocked with ``continuous_span_unavailable``.

``test_seeded_attempt_derived_run_finalizes_with_the_emitted_identity`` is the
case that owns the regression: it seeds a minimal Run directory on disk and
drives the real ``_phase4b_result`` through ``evaluate_sd_alignment``. Deleting
the ``attempt_key``/``identity_derivation_version`` arguments from the
``build_host_run_marker_manifest`` call fails it. The unit cases below it own
the fallback *policy* for ambiguous evidence, which the seeded case cannot
reach.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from eeg.acquisition.semantic_markers import (
    SemanticMarkerTransmitter,
    attempt_semantic_event_id_int,
)
from eeg.evidence.bundle_finalization import RunBundleFinalizer
from emulators.provisional_sd import (
    PROVISIONAL_SD_COLUMNS,
    PROVISIONAL_SD_FORMAT_VERSION,
)
from emulators.run_signature_matching import build_host_run_marker_manifest
from emulators.semantic_marker_codec import (
    ATTEMPT_IDENTITY_DERIVATION_VERSION,
    CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION,
    HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
    FrameType,
    SemanticMarkerFrame,
    build_condition_payload,
    compact_attempt_tag,
    compact_campaign_attempt_tag,
    compact_run_tag,
    encode_frame,
)

pytestmark = pytest.mark.tier1

RUN_ID = "run_001"
ATTEMPT_KEY = "run_001/attempt_01"
MARKER_TRANSPORT = "phase3a_raw_aux_marker_v1"
HOST_CLOCK_DOMAIN = "host_monotonic_v1"
SD_SAMPLE_PERIOD_S = 1.0 / 125.0
IDENTITY_CONFLICT = "A run boundary payload conflicts with the host Run identity."


CAMPAIGN_ID = "campaign-0001"


def _v2_frames(attempt_key: str):
    """The attempt-only (v2) frames of a Run recorded before D-106.

    The transmitter no longer emits v2 (a new Run is always campaign+attempt, v3),
    so the v2 form is built from the codec directly.
    """

    tag = compact_attempt_tag(attempt_key, protocol_version=2)
    return (
        SemanticMarkerFrame(
            FrameType.RUN_START, 2,
            attempt_semantic_event_id_int(attempt_key, "RUN_START", None), tag),
        SemanticMarkerFrame(
            FrameType.CONDITION_ONSET, 2,
            attempt_semantic_event_id_int(attempt_key, "CONDITION_ONSET", 0),
            build_condition_payload(
                condition_code=1, sequence_index=0, permutation_index=0,
                position_within_permutation=0)),
        SemanticMarkerFrame(
            FrameType.RUN_END, 2,
            attempt_semantic_event_id_int(attempt_key, "RUN_END", None), tag),
    )


def _emitted_boundary_payload(attempt_key: str | None, campaign_id: str | None = None) -> bytes:
    """The payload acquisition puts in RUN_START/RUN_END for this identity."""

    return bytes(_run_frames(attempt_key, campaign_id)[0].payload)


def _run_frames(attempt_key: str | None, campaign_id: str | None = None):
    """The three boundary/condition frames acquisition emits for one Run."""

    if attempt_key is not None and campaign_id is None:
        return _v2_frames(attempt_key)
    return (
        SemanticMarkerTransmitter.build_run_frame(
            RUN_ID, "RUN_START", attempt_key=attempt_key, campaign_id=campaign_id
        ),
        SemanticMarkerTransmitter.build_condition_frame(
            run_id=RUN_ID,
            attempt_key=attempt_key,
            campaign_id=campaign_id,
            sequence_index=0,
            rate_hz=72,
            permutation_index=0,
            position_in_permutation=0,
        ),
        SemanticMarkerTransmitter.build_run_frame(
            RUN_ID, "RUN_END", attempt_key=attempt_key, campaign_id=campaign_id
        ),
    )


def _seed_run_directory(
    root: Path, attempt_key: str | None, campaign_id: str | None = None
) -> Path:
    """Write the smallest Run directory ``_phase4b_result`` can finalize.

    The SD file, the wireless observations and the semantic evidence all carry
    the *same* frames acquisition would have emitted for ``attempt_key``, so
    the only thing under test is the identity Phase 4B rebuilds for them.
    """

    derivation = (
        CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION
        if campaign_id is not None
        else ATTEMPT_IDENTITY_DERIVATION_VERSION
        if attempt_key is not None
        else HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
    )
    marker_byte_by_frame_index: dict[int, int] = {}
    evidence: list[dict] = []
    cursor = 10
    for frame in _run_frames(attempt_key, campaign_id):
        marker_bytes = encode_frame(frame).marker_bytes
        start = cursor
        for offset, byte in enumerate(marker_bytes):
            marker_byte_by_frame_index[start + offset] = int(byte)
        end = start + len(marker_bytes) - 1
        cursor = end + 5
        evidence.append({
            "semantic_event_id_uint32": frame.semantic_event_id,
            "frame_type": frame.frame_type.name,
            "semantic_identity_derivation_version": derivation,
            "attempt_key": attempt_key,
            "campaign_id": campaign_id,
            "attempts": [{
                "attempt_number": 1,
                "scheduled_start_frame_index": start,
                "scheduled_end_frame_index": end,
            }],
        })
    frame_count = cursor + 5

    root.mkdir(parents=True, exist_ok=True)
    semantic_path = root / "semantic_markers" / "evidence.v2.jsonl"
    semantic_path.parent.mkdir(parents=True, exist_ok=True)
    semantic_path.write_text(
        "".join(json.dumps(item) + "\n" for item in evidence), encoding="utf-8"
    )

    integrity_dir = root / "recording_integrity"
    integrity_dir.mkdir(parents=True, exist_ok=True)
    observations = [
        {
            "authoritative_frame_index": frame_index,
            "marker_byte": marker_byte_by_frame_index[frame_index],
            "wireless_packet_index": position,
            "wireless_packet_counter": frame_index % 256,
            "host_observation_timestamp_s": 100.0 + frame_index * SD_SAMPLE_PERIOD_S,
            "host_clock_domain": HOST_CLOCK_DOMAIN,
        }
        for position, frame_index in enumerate(sorted(marker_byte_by_frame_index))
    ]
    (integrity_dir / "wireless_marker_observations.v1.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in observations), encoding="utf-8"
    )

    sd_path = root / "sd_card" / "recording.csv"
    sd_path.parent.mkdir(parents=True, exist_ok=True)
    with sd_path.open("w", newline="", encoding="utf-8") as stream:
        stream.write("%Synthetic OpenBCI SD Card = true\n")
        stream.write(f"%SD Format = {PROVISIONAL_SD_FORMAT_VERSION}\n")
        stream.write("%Hardware Interface Status = provisional\n")
        stream.write(f"%Marker Transport = {MARKER_TRANSPORT}\n")
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(PROVISIONAL_SD_COLUMNS)
        for frame_index in range(frame_count):
            writer.writerow((
                frame_index,
                frame_index % 256,
                *(("0.0",) * 16),
                marker_byte_by_frame_index.get(frame_index, 0),
                0, 0, 0, 0, 0,
            ))

    (root / "run_manifest.json").write_text(
        json.dumps({
            "run_id": RUN_ID,
            **(
                {"operational_metadata": {"semantic_campaign_id": campaign_id}}
                if campaign_id is not None
                else {}
            ),
            "files": {
                "semantic_marker_evidence": "semantic_markers/evidence.v2.jsonl",
                "recording_integrity_dir": "recording_integrity",
            },
            "sources": {"lsl": {"source": "emulator"}},
            "sd_card": {"transfer_status": {"raw_file": "sd_card/recording.csv"}},
        }),
        encoding="utf-8",
    )
    return sd_path


def _finalize_seeded_run(
    tmp_path: Path, monkeypatch, attempt_key: str | None, campaign_id: str | None = None
):
    """Run the real Phase 4B path and capture the manifest it rebuilt."""

    root = tmp_path / RUN_ID
    sd_path = _seed_run_directory(root, attempt_key, campaign_id)

    rebuilt = []
    real_builder = build_host_run_marker_manifest

    def _spy(*args, **kwargs):
        manifest = real_builder(*args, **kwargs)
        rebuilt.append(manifest)
        return manifest

    monkeypatch.setattr(
        "eeg.evidence.bundle_finalization.build_host_run_marker_manifest", _spy
    )
    result = RunBundleFinalizer(tmp_path).evaluate_sd_alignment(root, sd_path)
    assert len(rebuilt) == 1
    return result, rebuilt[0]


def test_seeded_attempt_derived_run_finalizes_with_the_emitted_identity(
    tmp_path, monkeypatch
):
    """The regression case: Phase 4B on disk, attempt-derived acquisition.

    Removing ``attempt_key``/``identity_derivation_version`` from the
    ``build_host_run_marker_manifest`` call in ``_phase4b_result`` makes every
    assertion below fail.
    """

    result, manifest = _finalize_seeded_run(tmp_path, monkeypatch, ATTEMPT_KEY)

    # The rebuilt host identity is the payload acquisition actually emitted.
    assert bytes(manifest.compact_run_tag) == _emitted_boundary_payload(ATTEMPT_KEY)
    assert bytes(manifest.compact_run_tag) == compact_attempt_tag(
        ATTEMPT_KEY, protocol_version=2
    )
    assert bytes(manifest.compact_run_tag) != compact_run_tag(
        RUN_ID, protocol_version=2
    )
    assert manifest.attempt_key == ATTEMPT_KEY
    assert manifest.identity_derivation_version == ATTEMPT_IDENTITY_DERIVATION_VERSION

    # ...and the consequences the defect had at the stage boundary are absent.
    assert result["run_match"]["state"] == "matched_complete"
    assert result["alignment_error"] is None
    assert IDENTITY_CONFLICT not in result["alignment"]["failure_reasons"]
    assert result["alignment"]["failure_reasons"] == []
    assert result["alignment"]["fit_available"] is True
    assert result["alignment"]["run_complete"] is True
    assert result["evidence_status"] == "alignment_complete"


def test_seeded_campaign_attempt_run_finalizes_with_the_emitted_v3_identity(
    tmp_path, monkeypatch
):
    """D-106: a new Run's evidence names its campaign; Phase 4B rebuilds the v3 tag."""

    result, manifest = _finalize_seeded_run(tmp_path, monkeypatch, ATTEMPT_KEY, CAMPAIGN_ID)

    assert bytes(manifest.compact_run_tag) == _emitted_boundary_payload(ATTEMPT_KEY, CAMPAIGN_ID)
    assert bytes(manifest.compact_run_tag) == compact_campaign_attempt_tag(
        CAMPAIGN_ID, ATTEMPT_KEY, protocol_version=2
    )
    assert manifest.campaign_id == CAMPAIGN_ID
    assert manifest.identity_derivation_version == CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION
    assert result["run_match"]["state"] == "matched_complete"
    assert result["run_match"]["d103"]["lost_condition_onset_count"] == 0
    assert result["evidence_status"] == "alignment_complete"


def test_v3_evidence_naming_two_campaigns_does_not_pick_one():
    assert (
        RunBundleFinalizer._semantic_identity_derivation(
            {CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION},
            {ATTEMPT_KEY},
            {CAMPAIGN_ID, "campaign-0002"},
        )
        == HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
    )
    assert (
        RunBundleFinalizer._semantic_identity_derivation(
            {CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION}, {ATTEMPT_KEY}, {None}
        )
        == HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
    )
    assert (
        RunBundleFinalizer._semantic_identity_derivation(
            {CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION}, {ATTEMPT_KEY}, {CAMPAIGN_ID}
        )
        == CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION
    )


def test_seeded_historical_run_finalizes_with_the_run_derived_identity(
    tmp_path, monkeypatch
):
    """A legacy Run whose evidence records no attempt is unchanged by the fix."""

    result, manifest = _finalize_seeded_run(tmp_path, monkeypatch, None)

    assert bytes(manifest.compact_run_tag) == _emitted_boundary_payload(None)
    assert bytes(manifest.compact_run_tag) == compact_run_tag(
        RUN_ID, protocol_version=2
    )
    assert manifest.attempt_key is None
    assert (
        manifest.identity_derivation_version
        == HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
    )
    assert result["alignment"]["failure_reasons"] == []
    assert result["evidence_status"] == "alignment_complete"


def _rebuilt_manifest_tag(derivations, attempt_keys) -> bytes:
    derivation = RunBundleFinalizer._semantic_identity_derivation(
        set(derivations), set(attempt_keys)
    )
    manifest = build_host_run_marker_manifest(
        RUN_ID,
        attempt_key=(
            next(iter(attempt_keys))
            if derivation == ATTEMPT_IDENTITY_DERIVATION_VERSION
            else None
        ),
        identity_derivation_version=derivation,
        protocol_version=2,
        expected_event_ids=(),
    )
    return bytes(manifest.compact_run_tag)


def test_attempt_derived_evidence_rebuilds_the_emitted_attempt_tag():
    tag = _rebuilt_manifest_tag(
        {ATTEMPT_IDENTITY_DERIVATION_VERSION}, {ATTEMPT_KEY}
    )
    assert tag == compact_attempt_tag(ATTEMPT_KEY, protocol_version=2)
    assert tag == _emitted_boundary_payload(ATTEMPT_KEY)
    assert tag != compact_run_tag(RUN_ID, protocol_version=2)


def test_historical_evidence_rebuilds_the_emitted_run_tag():
    tag = _rebuilt_manifest_tag(
        {HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION}, {None}
    )
    assert tag == compact_run_tag(RUN_ID, protocol_version=2)
    assert tag == _emitted_boundary_payload(None)


@pytest.mark.parametrize(
    "derivations, attempt_keys",
    [
        # Mixed derivations across the recorded semantic events.
        (
            {
                ATTEMPT_IDENTITY_DERIVATION_VERSION,
                HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
            },
            {ATTEMPT_KEY, None},
        ),
        # Attempt-derived, but the evidence names more than one attempt.
        ({ATTEMPT_IDENTITY_DERIVATION_VERSION}, {ATTEMPT_KEY, "run_001/attempt_02"}),
        # Attempt-derived, but no attempt key was recorded.
        ({ATTEMPT_IDENTITY_DERIVATION_VERSION}, {None}),
        # No semantic evidence at all.
        (set(), set()),
    ],
)
def test_inconsistent_evidence_falls_back_to_the_run_derived_tag(
    derivations, attempt_keys
):
    """Fail closed: ambiguous evidence must not pick one candidate silently.

    The run-derived tag is the conservative choice -- if the emitted payloads
    were attempt-derived the Run-identity check still rejects the alignment,
    which is the behaviour we want for inconsistent evidence.
    """

    assert (
        RunBundleFinalizer._semantic_identity_derivation(
            set(derivations), set(attempt_keys)
        )
        == HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
    )


def test_v3_evidence_without_the_record_campaign_id_is_a_named_mismatch_not_a_downgrade(
    tmp_path, monkeypatch
):
    """F4: a v3 Run whose own record carries no campaign id is not silently re-read as v1."""

    root = tmp_path / RUN_ID
    sd_path = _seed_run_directory(root, ATTEMPT_KEY, CAMPAIGN_ID)
    manifest_path = root / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("operational_metadata")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = RunBundleFinalizer(tmp_path).evaluate_sd_alignment(root, sd_path)

    assert result["run_match"]["state"] == "identity_mismatch"
    assert result["run_match"]["reason_code"] == "evidence_identity_mismatch"
    assert result["evidence_status"] != "alignment_complete"
