"""does this card file belong to THIS Run? (per-Run attach check)

The dropzone matches a file against every pending Run. A per-Run upload (the
Data page's finalize-upload routes) names the Run itself, so it must run the
same check against that one Run's own record before the file takes the Run's
single SD slot: the attempt's own record gives the Run, the attempt and the
campaign id; the Run's marker evidence gives what the computer sent; the card
file must carry the matching Run-start / Run-end fingerprint, and if it is
incomplete it must stay with.

Refusals are named: ``sd_fingerprint_mismatch`` (not this Run's file: another
campaign, Run or attempt, ambiguous, conflicting or unreadable markers),
``sd_fingerprint_unavailable`` (the Run's record cannot say what was sent) and
``sd_markers_beyond_d103`` (identified, but loses more than the rule allows).
"""

from __future__ import annotations

import json
from pathlib import Path

from eeg.acquisition.openbci_sd import parse_openbci_cyton_daisy_sd
from eeg.acquisition.run_artifacts import resolve_run_artifacts
from eeg.acquisition.semantic_markers import HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
from emulators.provisional_sd import parse_provisional_sd_file
from emulators.run_signature_matching import (
    FrameType,
    RunMatchState,
    build_host_run_marker_manifest,
    match_sd_file_to_host_run,
)

from .sd_identity import IdentityMismatch, resolve_manifest_identity

SD_FINGERPRINT_MISMATCH_CODE = "sd_fingerprint_mismatch"
SD_FINGERPRINT_UNAVAILABLE_CODE = "sd_fingerprint_unavailable"
SD_MARKERS_BEYOND_D103_CODE = "sd_markers_beyond_d103"


def card_file_links(state, d103) -> bool:
    """THE linking rule (D-103 (1)), shared by the Scan's link, the per-Run match, the technical-validation
    re-record offer and its acceptance (pm115): a card file identified as the Run's links when it is complete,
    or incomplete within the rule (``d103["attachable"]``: at most 3 condition onsets lost, never the first or
    the last, Run-start and Run-end present). The tolerance itself is assessed once, by
    :func:`emulators.run_signature_matching.d103_assessment`; this only reads its verdict.
    """

    value = state.value if isinstance(state, RunMatchState) else str(state or "")
    if value == RunMatchState.MATCHED_COMPLETE.value:
        return True
    return value == RunMatchState.MATCHED_INCOMPLETE.value and bool((d103 or {}).get("attachable"))


class SDMarkerLossError(ValueError):
    """An incomplete file loses more than allows; carries ``code`` and ``refusal``."""

    code = SD_MARKERS_BEYOND_D103_CODE

    def __init__(self, d103: dict) -> None:
        self.d103 = dict(d103)
        self.refusal = d103.get("refusal")
        super().__init__(
            f"{self.code}: the file loses more than D-103 (1) allows "
            f"({self.refusal}; {d103.get('lost_condition_onset_count')} of "
            f"{d103.get('expected_condition_onset_count')} condition onsets lost; "
            "at most 3 may be lost, never the first or the last, and the Run-start "
            "and Run-end must be present); it is not attached"
        )


class SDFingerprintError(ValueError):
    """The card file is not provably this Run's file."""

    def __init__(self, code: str, message: str, *, state: str | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.state = state


def verify_card_file_matches_run(run_dir: str | Path, path: str | Path) -> dict:
    """Return the file's record, or raise :class:`SDFingerprintError` / :class:`SDMarkerLossError`."""

    root = Path(run_dir)
    try:
        artifacts = resolve_run_artifacts(root)
    except (OSError, ValueError) as exc:
        raise SDFingerprintError(SD_FINGERPRINT_UNAVAILABLE_CODE, f"the Run's record cannot be read ({exc})") from exc
    provenance = artifacts.provenance_manifest or {}
    identity = provenance.get("scientific_identity") or {}
    run_id = identity.get("run_id")
    attempt_key = identity.get("attempt_key")
    campaign_id = (provenance.get("operational_metadata") or {}).get("semantic_campaign_id")
    evidence_path = artifacts.semantic_evidence
    if not run_id or evidence_path is None or not Path(evidence_path).is_file():
        raise SDFingerprintError(
            SD_FINGERPRINT_UNAVAILABLE_CODE, "the Run records no marker evidence of what was sent"
        )
    ids, types, derivations, attempts, campaigns, runs = [], [], [], [], [], []
    try:
        for line in Path(evidence_path).read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            ids.append(int(event["semantic_event_id_uint32"]))
            types.append(FrameType[str(event["frame_type"])])
            derivations.append(
                str(event.get("semantic_identity_derivation_version") or HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION)
            )
            attempts.append(event.get("attempt_key"))
            campaigns.append(event.get("campaign_id"))
            runs.append(str(event.get("run_id") or ""))
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        raise SDFingerprintError(SD_FINGERPRINT_UNAVAILABLE_CODE, f"the Run's marker evidence is unreadable ({exc})") from exc
    if not ids:
        raise SDFingerprintError(SD_FINGERPRINT_UNAVAILABLE_CODE, "the Run's marker evidence is empty")
    try:
        derivation, manifest_attempt, manifest_campaign = resolve_manifest_identity(
            run_id=str(run_id),
            record_attempt_key=attempt_key,
            record_campaign_id=campaign_id,
            derivations=derivations,
            evidence_attempt_keys=attempts,
            evidence_campaign_ids=campaigns,
            evidence_run_ids=runs,
        )
    except IdentityMismatch as mismatch:
        raise SDFingerprintError(SD_FINGERPRINT_UNAVAILABLE_CODE, mismatch.reason) from mismatch
    manifest = build_host_run_marker_manifest(
        str(run_id),
        attempt_key=manifest_attempt,
        campaign_id=manifest_campaign,
        identity_derivation_version=derivation,
        protocol_version=2,
        expected_event_ids=ids,
        expected_frame_sequence=types,
    )
    try:
        if artifacts.sd_source_kind == "physical_openbci_cyton_daisy":
            rows = parse_openbci_cyton_daisy_sd(Path(path))
        elif artifacts.sd_source_kind == "emulator_provisional":
            rows = parse_provisional_sd_file(Path(path))
        else:
            raise SDFingerprintError(
                SD_FINGERPRINT_UNAVAILABLE_CODE, f"the Run's SD source kind {artifacts.sd_source_kind!r} selects no decoder"
            )
        result = match_sd_file_to_host_run(Path(path), (manifest,), parsed_rows=rows)
    except SDFingerprintError:
        raise
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise SDFingerprintError(SD_FINGERPRINT_MISMATCH_CODE, f"the card file cannot be decoded ({exc})") from exc
    if card_file_links(result.state, result.d103_record()):
        return result.d103_record()
    if result.state is RunMatchState.MATCHED_INCOMPLETE:
        raise SDMarkerLossError(result.d103_record())
    raise SDFingerprintError(
        SD_FINGERPRINT_MISMATCH_CODE,
        f"the file's Run-start / Run-end fingerprint is not this Run's ({result.state.value}: {result.reason})",
        state=result.state.value,
    )


__all__ = [
    "SDFingerprintError",
    "SDMarkerLossError",
    "SD_FINGERPRINT_MISMATCH_CODE",
    "SD_FINGERPRINT_UNAVAILABLE_CODE",
    "SD_MARKERS_BEYOND_D103_CODE",
    "card_file_links",
    "verify_card_file_matches_run",
]
