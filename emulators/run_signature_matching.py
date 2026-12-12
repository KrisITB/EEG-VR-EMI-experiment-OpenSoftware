"""Host manifest identity and SD-file matching for Phase 3B run signatures."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Iterable

from emulators.provisional_sd import parse_provisional_sd_file
from emulators.semantic_marker_codec import (
    ATTEMPT_IDENTITY_DERIVATION_VERSION,
    CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION,
    HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
    ConditionIdentity,
    DecodeDiagnosticKind,
    DecodeResult,
    DeduplicationResult,
    FrameType,
    SemanticMarkerFrame,
    compact_attempt_tag,
    compact_campaign_attempt_tag,
    compact_run_tag,
    decode_marker_bytes,
    deduplicate_valid_frames,
    parse_condition_payload,
)


HISTORICAL_RUN_SIGNATURE_MATCHING_VERSION = "experiment1_sd_host_run_match_v2"
RUN_SIGNATURE_MATCHING_VERSION = "experiment1_sd_host_attempt_match_v3"
# matching for the campaign+attempt-derived (v3) identity.
CAMPAIGN_RUN_SIGNATURE_MATCHING_VERSION = "experiment1_sd_host_campaign_attempt_match_v4"
# at most this many of a Run's condition onsets may be lost (never
# the first or the last; Run-start and Run-end must be present).
D103_MAX_LOST_CONDITION_ONSETS = 3

D103_REFUSAL_RUN_END_MISSING = "run_end_missing"
D103_REFUSAL_FIRST_ONSET_LOST = "first_onset_lost"
D103_REFUSAL_LAST_ONSET_LOST = "last_onset_lost"
D103_REFUSAL_TOO_MANY_ONSETS_LOST = "too_many_onsets_lost"
D103_REFUSAL_NOT_IDENTIFIED = "not_identified"


def matching_version_for(derivation: str) -> str:
    if derivation == HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION:
        return HISTORICAL_RUN_SIGNATURE_MATCHING_VERSION
    if derivation == CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION:
        return CAMPAIGN_RUN_SIGNATURE_MATCHING_VERSION
    return RUN_SIGNATURE_MATCHING_VERSION


class RunMatchState(Enum):
    MATCHED_COMPLETE = "matched_complete"
    MATCHED_INCOMPLETE = "matched_incomplete"
    UNIDENTIFIED = "unidentified"
    AMBIGUOUS = "ambiguous"
    CORRUPT_SIGNATURE = "corrupt_signature"
    CONFLICTING_SIGNATURES = "conflicting_signatures"


@dataclass(frozen=True)
class HostRunMarkerManifest:
    canonical_run_id: str
    compact_run_tag: bytes
    protocol_version: int
    semantic_event_ids: tuple[int, ...]
    expected_frame_sequence: tuple[FrameType, ...]
    expected_conditions: tuple[tuple[int, ConditionIdentity], ...] = ()
    attempt_key: str | None = None
    identity_derivation_version: str = HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
    campaign_id: str | None = None

    def __post_init__(self) -> None:
        if not str(self.canonical_run_id).strip():
            raise ValueError("canonical_run_id must be nonempty")
        attempt = self.attempt_key
        if attempt is not None:
            attempt = str(attempt).strip()
            if not attempt:
                raise ValueError("attempt_key must be nonempty when supplied")
        object.__setattr__(self, "attempt_key", attempt)
        campaign = self.campaign_id
        if campaign is not None:
            campaign = str(campaign).strip()
            if not campaign:
                raise ValueError("campaign_id must be nonempty when supplied")
        object.__setattr__(self, "campaign_id", campaign)
        supported_derivations = {
            HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
            ATTEMPT_IDENTITY_DERIVATION_VERSION,
            CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION,
        }
        derivation = str(self.identity_derivation_version)
        if derivation not in supported_derivations:
            raise ValueError("Unsupported semantic identity derivation version")
        if derivation == ATTEMPT_IDENTITY_DERIVATION_VERSION and attempt is None:
            raise ValueError("Attempt-derived identity requires attempt_key")
        if derivation == CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION and (
            attempt is None or campaign is None
        ):
            raise ValueError("Campaign-attempt identity requires campaign_id and attempt_key")
        if derivation != CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION and campaign is not None:
            raise ValueError("Only the campaign-attempt identity carries a campaign_id")
        if (
            derivation == HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
            and attempt is not None
        ):
            raise ValueError("Historical formal-Run identity forbids attempt_key")
        object.__setattr__(self, "identity_derivation_version", derivation)
        tag = bytes(self.compact_run_tag)
        if len(tag) != 8:
            raise ValueError("compact_run_tag must contain eight bytes")
        object.__setattr__(self, "compact_run_tag", tag)
        if not 1 <= int(self.protocol_version) <= 255:
            raise ValueError("protocol_version must be a nonzero unsigned byte")
        event_ids = tuple(int(value) for value in self.semantic_event_ids)
        if any(not 0 <= value <= 0xFFFFFFFF for value in event_ids):
            raise ValueError("semantic event IDs must be unsigned 32-bit integers")
        object.__setattr__(self, "semantic_event_ids", event_ids)
        object.__setattr__(
            self,
            "expected_frame_sequence",
            tuple(FrameType(value) for value in self.expected_frame_sequence),
        )
        conditions = tuple(
            (int(event_id), identity)
            for event_id, identity in self.expected_conditions
        )
        if any(not isinstance(identity, ConditionIdentity) for _, identity in conditions):
            raise TypeError("expected condition identities must be ConditionIdentity values")
        object.__setattr__(self, "expected_conditions", conditions)

    def to_metadata(self) -> dict:
        return {
            "manifest_schema": "phase4a_host_marker_manifest_v3",
            "canonical_run_id": self.canonical_run_id,
            "attempt_key": self.attempt_key,
            "campaign_id": self.campaign_id,
            "identity_derivation_version": self.identity_derivation_version,
            "matching_version": matching_version_for(self.identity_derivation_version),
            "compact_run_tag": self.compact_run_tag.hex(),
            "protocol_version": self.protocol_version,
            "semantic_event_ids": list(self.semantic_event_ids),
            "expected_frame_sequence": [
                value.name.lower() for value in self.expected_frame_sequence
            ],
            "expected_conditions": [
                {
                    "semantic_event_id": event_id,
                    "condition_code": identity.condition_code,
                    "sequence_index": identity.sequence_index,
                    "permutation_index": identity.permutation_index,
                    "position_within_permutation": identity.position_within_permutation,
                }
                for event_id, identity in self.expected_conditions
            ],
        }


@dataclass(frozen=True)
class ConditionManifestMatchResult:
    matches: tuple[tuple[SemanticMarkerFrame, HostRunMarkerManifest], ...]
    unmatched: tuple[SemanticMarkerFrame, ...]
    ambiguous: tuple[SemanticMarkerFrame, ...]


@dataclass(frozen=True)
class SemanticPathOutcomes:
    sd: DecodeResult
    wireless: DecodeResult
    sd_events: DeduplicationResult
    wireless_events: DeduplicationResult


@dataclass(frozen=True)
class SemanticIdentityMatchResult:
    matching_version: str
    state: RunMatchState
    canonical_run_id: str | None
    attempt_key: str | None
    identity_derivation_version: str | None
    compact_run_tag: bytes | None
    protocol_version: int | None
    decoded: DecodeResult
    semantic_events: DeduplicationResult
    matched_semantic_event_ids: tuple[int, ...]
    reason: str
    campaign_id: str | None = field(default=None, kw_only=True)
    # how many condition onsets the Run's host record expects.
    expected_condition_onset_count: int = field(default=0, kw_only=True)
    # an EVENT is lost only when NEITHER of its two transmitted card
    # copies decodes (every marker frame is sent twice); counted per event.
    lost_condition_onset_count: int = field(default=0, kw_only=True)
    run_end_lost: bool = field(default=False, kw_only=True)
    lost_condition_onsets: tuple = field(default=(), kw_only=True)  # (sequence_index, event_id)
    frames_missing: int = field(default=0, kw_only=True)  # diagnostic only
    lost_condition_onset_event_ids: tuple[int, ...] = field(default=(), kw_only=True)
    # True when the file may be attached: complete, or incomplete only with. ``d103_refusal`` names why not (one of D103_REFUSAL_*).
    d103_attachable: bool = field(default=False, kw_only=True)
    d103_refusal: str | None = field(default=None, kw_only=True)

    def d103_record(self) -> dict:
        return {
            "rule": "D-103(1)",
            "max_lost_condition_onsets": D103_MAX_LOST_CONDITION_ONSETS,
            "expected_condition_onset_count": self.expected_condition_onset_count,
            # counted per EVENT; lost = neither card copy decodes.
            "lost_condition_onset_count": self.lost_condition_onset_count,
            "lost_condition_onsets": [
                {"sequence_index": index, "semantic_event_id": event_id}
                for index, event_id in self.lost_condition_onsets
            ],
            "frames_missing_diagnostic": self.frames_missing,
            "run_end_lost": self.run_end_lost,
            "lost_condition_onset_event_ids": list(self.lost_condition_onset_event_ids),
            "attachable": self.d103_attachable,
            "refusal": self.d103_refusal,
        }


@dataclass(frozen=True)
class RunMatchResult(SemanticIdentityMatchResult):
    filename_diagnostic: str
    file_size_diagnostic: int
    modified_time_diagnostic: float


def build_host_run_marker_manifest(
    canonical_run_id: str,
    *,
    attempt_key: str | None = None,
    identity_derivation_version: str | None = None,
    campaign_id: str | None = None,
    protocol_version: int,
    expected_event_ids: Iterable[int],
    expected_frame_sequence: Iterable[FrameType] = (
        FrameType.RUN_START,
        FrameType.CONDITION_ONSET,
        FrameType.RUN_END,
    ),
    expected_conditions: Iterable[tuple[int, ConditionIdentity]] = (),
) -> HostRunMarkerManifest:
    derivation = identity_derivation_version or (
        CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION
        if campaign_id is not None
        else ATTEMPT_IDENTITY_DERIVATION_VERSION
        if attempt_key is not None
        else HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
    )
    if derivation == CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION:
        if attempt_key is None or campaign_id is None:
            raise ValueError("Campaign-attempt identity requires campaign_id and attempt_key")
        tag = compact_campaign_attempt_tag(
            campaign_id, attempt_key, protocol_version=protocol_version
        )
    elif derivation == ATTEMPT_IDENTITY_DERIVATION_VERSION:
        if attempt_key is None:
            raise ValueError("Attempt-derived identity requires attempt_key")
        tag = compact_attempt_tag(attempt_key, protocol_version=protocol_version)
    elif derivation == HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION:
        tag = compact_run_tag(canonical_run_id, protocol_version=protocol_version)
    else:
        raise ValueError("Unsupported semantic identity derivation version")
    return HostRunMarkerManifest(
        canonical_run_id=str(canonical_run_id),
        compact_run_tag=tag,
        protocol_version=int(protocol_version),
        semantic_event_ids=tuple(expected_event_ids),
        expected_frame_sequence=tuple(expected_frame_sequence),
        expected_conditions=tuple(expected_conditions),
        attempt_key=attempt_key,
        identity_derivation_version=derivation,
        campaign_id=campaign_id,
    )


def _manifest_collision_reason(
    manifests: Iterable[HostRunMarkerManifest],
) -> str | None:
    candidates = tuple(manifests)
    for index, first in enumerate(candidates):
        for second in candidates[index + 1 :]:
            same_host_identity = (
                first.canonical_run_id == second.canonical_run_id
                and first.attempt_key == second.attempt_key
                and first.campaign_id == second.campaign_id
                and first.identity_derivation_version
                == second.identity_derivation_version
            )
            if same_host_identity:
                return "The active candidate set repeats one host semantic identity."
            if (
                first.protocol_version == second.protocol_version
                and first.compact_run_tag == second.compact_run_tag
            ):
                return "The active candidate set contains a derived Run-tag collision."
            overlapping_ids = set(first.semantic_event_ids) & set(second.semantic_event_ids)
            if first.protocol_version == second.protocol_version and overlapping_ids:
                return "The active candidate set contains a derived semantic event-ID collision."
    return None


def validate_manifest_identity_uniqueness(
    manifests: Iterable[HostRunMarkerManifest],
) -> None:
    """Reject any active host set whose derived identity is not unique."""

    reason = _manifest_collision_reason(manifests)
    if reason is not None:
        raise ValueError(f"derived semantic identity collision: {reason}")


def match_condition_events_to_manifest(
    frames: Iterable[SemanticMarkerFrame],
    manifests: Iterable[HostRunMarkerManifest],
) -> ConditionManifestMatchResult:
    """Match compact v2 condition events through event ID plus host expectations."""

    candidates = tuple(manifests)
    matches: list[tuple[SemanticMarkerFrame, HostRunMarkerManifest]] = []
    unmatched: list[SemanticMarkerFrame] = []
    ambiguous: list[SemanticMarkerFrame] = []
    for frame in frames:
        if frame.frame_type is not FrameType.CONDITION_ONSET:
            unmatched.append(frame)
            continue
        identity = parse_condition_payload(frame.payload)
        owners = tuple(
            manifest
            for manifest in candidates
            if manifest.protocol_version == frame.protocol_version
            and (frame.semantic_event_id, identity) in manifest.expected_conditions
        )
        if len(owners) == 1:
            matches.append((frame, owners[0]))
        elif owners:
            ambiguous.append(frame)
        else:
            unmatched.append(frame)
    return ConditionManifestMatchResult(tuple(matches), tuple(unmatched), tuple(ambiguous))


def decode_semantic_paths(
    *, sd_marker_bytes: bytes, wireless_marker_bytes: bytes
) -> SemanticPathOutcomes:
    sd = decode_marker_bytes(sd_marker_bytes)
    wireless = decode_marker_bytes(wireless_marker_bytes)
    return SemanticPathOutcomes(
        sd=sd,
        wireless=wireless,
        sd_events=deduplicate_valid_frames(sd.frames),
        wireless_events=deduplicate_valid_frames(wireless.frames),
    )


def _identity_result(
    *,
    state: RunMatchState,
    decoded: DecodeResult,
    semantic_events: DeduplicationResult,
    reason: str,
    manifest: HostRunMarkerManifest | None = None,
    compact_tag: bytes | None = None,
    protocol_version: int | None = None,
    d103: dict | None = None,
) -> SemanticIdentityMatchResult:
    d103 = d103 or {}
    return SemanticIdentityMatchResult(
        matching_version=(
            matching_version_for(manifest.identity_derivation_version)
            if manifest is not None
            else RUN_SIGNATURE_MATCHING_VERSION
        ),
        campaign_id=manifest.campaign_id if manifest else None,
        expected_condition_onset_count=int(d103.get("expected", 0)),
        lost_condition_onset_count=int(d103.get("lost_count", 0)),
        lost_condition_onsets=tuple(d103.get("lost_onsets", ())),
        frames_missing=int(d103.get("frames_missing", 0)),
        run_end_lost=bool(d103.get("run_end_lost", False)),
        lost_condition_onset_event_ids=tuple(d103.get("lost_ids", ())),
        d103_attachable=bool(d103.get("attachable", False)),
        d103_refusal=d103.get("refusal", D103_REFUSAL_NOT_IDENTIFIED if not d103 else None),
        state=state,
        canonical_run_id=manifest.canonical_run_id if manifest else None,
        attempt_key=manifest.attempt_key if manifest else None,
        identity_derivation_version=(
            manifest.identity_derivation_version if manifest else None
        ),
        compact_run_tag=(manifest.compact_run_tag if manifest else compact_tag),
        protocol_version=(manifest.protocol_version if manifest else protocol_version),
        decoded=decoded,
        semantic_events=semantic_events,
        matched_semantic_event_ids=tuple(
            frame.semantic_event_id for frame in semantic_events.events
        ),
        reason=reason,
    )


def d103_assessment(
    manifest: HostRunMarkerManifest,
    semantic: DeduplicationResult,
    *,
    boundary_complete: bool,
) -> dict:
    """applied to one identified file's own markers.

    At most three condition onsets lost, never the first or the last, with the
    Run-start (the file was identified by it) and the matching Run-end present.
    A marker counts as lost here when this file does not carry it.
    """

    sequence = manifest.expected_frame_sequence
    ids = manifest.semantic_event_ids
    if len(sequence) != len(ids):
        return {"attachable": False, "refusal": D103_REFUSAL_NOT_IDENTIFIED,
                "expected": 0, "lost_count": 0, "lost_ids": ()}
    condition_ids = [
        event_id for frame_type, event_id in zip(sequence, ids)
        if frame_type is FrameType.CONDITION_ONSET
    ]
    # One event = its (up to) two transmitted card copies, already merged by the
    # semantic de-duplication: an event is present if at least one copy decoded.
    seen = {
        frame.semantic_event_id
        for frame in semantic.events
        if frame.frame_type is FrameType.CONDITION_ONSET
    }
    lost_pairs = [
        (index, event_id)
        for index, event_id in enumerate(condition_ids)
        if event_id not in seen
    ]
    lost = [event_id for _, event_id in lost_pairs]
    copies = {key[2]: count for key, count in semantic.duplicate_counts.items()}
    frames_missing = 2 * len(lost_pairs) + sum(
        max(0, 2 - copies.get(frame.semantic_event_id, 1))
        for frame in semantic.events
        if frame.semantic_event_id in set(ids)
    )
    refusal = None
    if not boundary_complete:
        refusal = D103_REFUSAL_RUN_END_MISSING
    elif condition_ids and condition_ids[0] in lost:
        refusal = D103_REFUSAL_FIRST_ONSET_LOST
    elif condition_ids and condition_ids[-1] in lost:
        refusal = D103_REFUSAL_LAST_ONSET_LOST
    elif len(lost) > D103_MAX_LOST_CONDITION_ONSETS:
        refusal = D103_REFUSAL_TOO_MANY_ONSETS_LOST
    return {
        "attachable": refusal is None,
        "refusal": refusal,
        "expected": len(condition_ids),
        "lost_count": len(lost),
        "lost_ids": tuple(lost),
        "lost_onsets": tuple(lost_pairs),
        "run_end_lost": not boundary_complete,
        "frames_missing": frames_missing,
    }


def _match_decoded_to_host_run(
    decoded: DecodeResult,
    manifests: Iterable[HostRunMarkerManifest],
) -> SemanticIdentityMatchResult:
    semantic = deduplicate_valid_frames(decoded.frames)
    manifest_candidates = tuple(manifests)

    collision_reason = _manifest_collision_reason(manifest_candidates)
    if collision_reason is not None:
        return _identity_result(
            state=RunMatchState.AMBIGUOUS,
            decoded=decoded,
            semantic_events=semantic,
            reason=collision_reason,
        )

    conflict_types = {
        int(conflict.frame_type) for conflict in semantic.conflicts
    }
    if int(FrameType.RUN_START) in conflict_types or int(FrameType.RUN_END) in conflict_types:
        return _identity_result(
            state=RunMatchState.CONFLICTING_SIGNATURES,
            decoded=decoded,
            semantic_events=semantic,
            reason="A semantic event ID has conflicting valid run-signature payloads.",
        )

    starts = tuple(
        frame for frame in semantic.events if frame.frame_type is FrameType.RUN_START
    )
    if not starts:
        corrupt_kinds = {
            DecodeDiagnosticKind.INVALID_LENGTH,
            DecodeDiagnosticKind.INVALID_CHECKSUM,
            DecodeDiagnosticKind.INVALID_END_DELIMITER,
            DecodeDiagnosticKind.INCOMPLETE_FRAME,
        }
        state = (
            RunMatchState.CORRUPT_SIGNATURE
            if any(item.kind in corrupt_kinds for item in decoded.diagnostics)
            else RunMatchState.UNIDENTIFIED
        )
        return _identity_result(
            state=state,
            decoded=decoded,
            semantic_events=semantic,
            reason=(
                "Run-start candidate was present but invalid."
                if state is RunMatchState.CORRUPT_SIGNATURE
                else "No checksum-valid run-start signature was found."
            ),
        )

    signature_keys = {
        (frame.protocol_version, frame.payload) for frame in starts
    }
    if len(signature_keys) != 1:
        return _identity_result(
            state=RunMatchState.CONFLICTING_SIGNATURES,
            decoded=decoded,
            semantic_events=semantic,
            reason="Multiple different checksum-valid run-start signatures were found.",
        )
    protocol_version, run_tag = next(iter(signature_keys))
    candidates = tuple(
        manifest
        for manifest in manifest_candidates
        if manifest.protocol_version == protocol_version
        and manifest.compact_run_tag == run_tag
    )
    if len(candidates) > 1:
        return _identity_result(
            state=RunMatchState.AMBIGUOUS,
            decoded=decoded,
            semantic_events=semantic,
            reason="The compact tag is not unique among candidate host manifests.",
            compact_tag=run_tag,
            protocol_version=protocol_version,
        )
    if not candidates:
        return _identity_result(
            state=RunMatchState.UNIDENTIFIED,
            decoded=decoded,
            semantic_events=semantic,
            reason="The valid run-start tag has no matching host manifest.",
            compact_tag=run_tag,
            protocol_version=protocol_version,
        )

    manifest = candidates[0]
    expected_ids = set(manifest.semantic_event_ids)
    unexpected_ids = tuple(
        frame.semantic_event_id
        for frame in semantic.events
        if frame.semantic_event_id not in expected_ids
    )
    expected_pairs = (
        set(zip(manifest.expected_frame_sequence, manifest.semantic_event_ids))
        if len(manifest.expected_frame_sequence) == len(manifest.semantic_event_ids)
        else set()
    )
    unexpected_pairs = tuple(
        (frame.frame_type, frame.semantic_event_id)
        for frame in semantic.events
        if expected_pairs
        and (frame.frame_type, frame.semantic_event_id) not in expected_pairs
    )
    if unexpected_ids or unexpected_pairs:
        return _identity_result(
            state=RunMatchState.UNIDENTIFIED,
            decoded=decoded,
            semantic_events=semantic,
            reason=(
                "The valid Run tag is paired with semantic event IDs that do not "
                "belong to its host attempt manifest."
            ),
            compact_tag=run_tag,
            protocol_version=protocol_version,
        )
    own_conflicts = tuple(
        conflict for conflict in semantic.conflicts
        if conflict.semantic_event_id in expected_ids
    )
    if own_conflicts:
        # An event of THIS Run with two checksum-valid but different payloads is
        # a conflict, not a lost marker (counts only absent events).
        return _identity_result(
            state=RunMatchState.CONFLICTING_SIGNATURES,
            decoded=decoded,
            semantic_events=semantic,
            reason="A semantic event of this Run has conflicting valid payloads.",
            manifest=manifest,
        )
    ends = tuple(
        frame
        for frame in semantic.events
        if frame.frame_type is FrameType.RUN_END
    )
    conflicting_end = any(
        frame.protocol_version != protocol_version or frame.payload != run_tag
        for frame in ends
    )
    if conflicting_end:
        return _identity_result(
            state=RunMatchState.CONFLICTING_SIGNATURES,
            decoded=decoded,
            semantic_events=semantic,
            reason="A valid run-end signature conflicts with the identified run-start.",
        )
    boundary_complete = any(
        frame.protocol_version == protocol_version and frame.payload == run_tag
        for frame in ends
    )
    observed_ids = tuple(frame.semantic_event_id for frame in semantic.events)
    observed_types = tuple(frame.frame_type for frame in semantic.events)
    expected_attempt_sequence_complete = (
        observed_ids == manifest.semantic_event_ids
        and observed_types == manifest.expected_frame_sequence
    )
    d103 = d103_assessment(manifest, semantic, boundary_complete=boundary_complete)
    complete = boundary_complete and (
        # Historical (run-derived) form: no exact attempt sequence is required,
        # but a lost condition onset still makes the file incomplete, so decides it (Astra R-02b: it was ``matched_complete`` before).
        (
            manifest.identity_derivation_version
            == HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
            and int(d103.get("lost_count", 0)) == 0
        )
        or expected_attempt_sequence_complete
    )
    return _identity_result(
        state=(
            RunMatchState.MATCHED_COMPLETE
            if complete
            else RunMatchState.MATCHED_INCOMPLETE
        ),
        decoded=decoded,
        semantic_events=semantic,
        reason=(
            (
                "Valid matching run-start and run-end signatures were found."
                if manifest.identity_derivation_version
                == HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
                else (
                    "Valid matching Run boundaries and the complete expected "
                    "attempt event set were found."
                )
            )
            if complete else (
                "A valid Run start identified the attempt, but its matching Run end or "
                "complete expected attempt event set was not found."
            )
        ),
        manifest=manifest,
        d103=d103,
    )


def match_marker_bytes_to_host_run(
    marker_bytes: bytes | bytearray | Iterable[int],
    manifests: Iterable[HostRunMarkerManifest],
) -> SemanticIdentityMatchResult:
    """Resolve one decoded Wireless/raw-AUX marker path to one host attempt."""

    return _match_decoded_to_host_run(
        decode_marker_bytes(marker_bytes), tuple(manifests)
    )


def match_sd_file_to_host_run(
    path: Path,
    manifests: Iterable[HostRunMarkerManifest],
    *,
    parsed_rows: Iterable[object] | None = None,
) -> RunMatchResult:
    """Match solely from checksum-valid semantic signatures in parsed SD AUX."""

    source = Path(path)
    rows = tuple(parsed_rows) if parsed_rows is not None else parse_provisional_sd_file(source)
    # Stock physical rows legitimately omit AUX between accelerometer/marker
    # samples.  ``None`` means no AUX word exists; it is not a marker byte.
    marker_stream = bytes(
        row.marker_byte
        for row in rows
        if row.marker_byte not in {None, 0}
    )
    identity = _match_decoded_to_host_run(
        decode_marker_bytes(marker_stream), tuple(manifests)
    )
    stat = source.stat()
    return RunMatchResult(
        matching_version=identity.matching_version,
        state=identity.state,
        canonical_run_id=identity.canonical_run_id,
        attempt_key=identity.attempt_key,
        identity_derivation_version=identity.identity_derivation_version,
        compact_run_tag=identity.compact_run_tag,
        protocol_version=identity.protocol_version,
        decoded=identity.decoded,
        semantic_events=identity.semantic_events,
        matched_semantic_event_ids=identity.matched_semantic_event_ids,
        reason=identity.reason,
        campaign_id=identity.campaign_id,
        expected_condition_onset_count=identity.expected_condition_onset_count,
        lost_condition_onset_count=identity.lost_condition_onset_count,
        lost_condition_onsets=identity.lost_condition_onsets,
        frames_missing=identity.frames_missing,
        run_end_lost=identity.run_end_lost,
        lost_condition_onset_event_ids=identity.lost_condition_onset_event_ids,
        d103_attachable=identity.d103_attachable,
        d103_refusal=identity.d103_refusal,
        filename_diagnostic=source.name,
        file_size_diagnostic=stat.st_size,
        modified_time_diagnostic=stat.st_mtime,
    )


__all__ = [
    "CAMPAIGN_RUN_SIGNATURE_MATCHING_VERSION",
    "D103_MAX_LOST_CONDITION_ONSETS",
    "d103_assessment",
    "matching_version_for",
    "HISTORICAL_RUN_SIGNATURE_MATCHING_VERSION",
    "RUN_SIGNATURE_MATCHING_VERSION",
    "RunMatchState",
    "HostRunMarkerManifest",
    "ConditionManifestMatchResult",
    "SemanticPathOutcomes",
    "SemanticIdentityMatchResult",
    "RunMatchResult",
    "build_host_run_marker_manifest",
    "match_condition_events_to_manifest",
    "decode_semantic_paths",
    "match_marker_bytes_to_host_run",
    "match_sd_file_to_host_run",
    "validate_manifest_identity_uniqueness",
]
