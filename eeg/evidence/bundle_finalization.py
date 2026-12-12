"""SD attachment, Phase 4B/5 finalization, and bundle revisions."""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from eeg.acquisition.io import atomic_write_json
from eeg.acquisition.sealing import artifact_identity
from eeg.acquisition.recording_integrity import build_sd_integrity_artifacts
from eeg.acquisition.openbci_sd import (
    inspect_openbci_cyton_daisy_sd,
    normalize_openbci_sd_events,
    sd_unbroken_stretches,
    select_run_fit_stretch,
)
from eeg.acquisition.run_artifacts import resolve_run_artifacts
from eeg.contracts.path_authority import filesystem_path
from eeg.contracts.artifacts import ArtifactInventory
from eeg.contracts.canonical_json import file_sha256
from eeg.contracts.seals import BundleRevision, ImmutableSeal
from eeg.contracts.bundle_catalog import Phase7A1BundleCatalog
from eeg.research_provenance import ResearchProvenanceStore, is_simple_run_manifest
from emulators.run_signature_matching import (
    FrameType,
    build_host_run_marker_manifest,
    match_sd_file_to_host_run,
)
from emulators.semantic_marker_codec import (
    ATTEMPT_IDENTITY_DERIVATION_VERSION,
    CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION,
    HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
)
from emulators.provisional_sd import (
    normalize_provisional_sd_events,
    parse_provisional_sd_file,
)
from emulators.semantic_event_normalization import (
    MarkerByteObservation,
    SourcePath,
    normalize_marker_observations,
)
from emulators.sd_host_alignment import align_normalized_events


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()



def run_hardware_interface_status(sd_source_kind: str, lsl_source: str) -> str:
    """Provenance label for a finalized Run.

    The SD decoder choice (physical layout) is separate from provenance: a Run
    whose LSL source is the emulator is never ``physical_stock_firmware``,
    even when its synthetic card is written in the physical v3.1.2 layout.
    """

    if str(lsl_source) == "emulator":
        return (
            "emulator_physical_layout"
            if sd_source_kind == "physical_openbci_cyton_daisy"
            else "emulator_provisional"
        )
    if sd_source_kind == "physical_openbci_cyton_daisy":
        return "physical_stock_firmware"
    return "emulator_provisional"


#: Review finding Q-06: the errors the SD matcher and the affine alignment raise for a malformed
#: or unmatched recording; these become a recorded verdict (``parse_failed`` / ``alignment_error``).
#: Any other error (out of memory, a full disk, an I/O fault, a software defect) propagates, so
#: it is never stored as a fact about the Run.
_RECORDING_ERRORS = (ValueError, KeyError, IndexError, TypeError)

class RunBundleFinalizer:
    def __init__(
        self,
        data_root: str | Path = "data",
        *,
        allow_legacy_test_writer: bool = False,
    ) -> None:
        self.data_root = Path(data_root)
        self._allow_legacy_test_writer = bool(allow_legacy_test_writer)

    def _assert_legacy_test_writer(self) -> None:
        if not self._allow_legacy_test_writer:
            raise RuntimeError(
                "Historical sealed attempts are read-only; new finalization uses simple provenance"
            )

    def evaluate_sd_alignment(self, run_dir: str | Path, sd_path: str | Path) -> dict:
        """Expose the existing Phase 4B match/affine authority without publishing a bundle."""

        return self._phase4b_result(Path(run_dir), Path(sd_path))

    def finalize_without_sd(
        self,
        run_dir: str | Path,
        *,
        operator_identity: str,
        reason: str,
        confirmation: bool,
        idempotency_key: str,
    ) -> dict:
        root = Path(run_dir)
        if not confirmation or not operator_identity or not reason or not idempotency_key:
            raise ValueError("explicit confirmation, operator, reason, and idempotency key are required")
        if is_simple_run_manifest(root):
            store = ResearchProvenanceStore(self.data_root)
            state = store.transition(
                root,
                "QC_NOT_EVALUABLE",
                operator_identity=operator_identity,
                reason=reason,
                idempotency_key=idempotency_key,
                sd_status="finalized_without_sd",
            )
            return {
                "schema_version": "experiment1_run_finalization.v1",
                "status": "complete",
                "format": "simple_manifest",
                "sd_status": "finalized_without_sd",
                "run_id": state["run_id"],
                "attempt_id": state["attempt_id"],
                "run_manifest": str(root / "run_manifest.json"),
                "path": str(root),
            }
        self._assert_legacy_test_writer()
        self._core_manifest(root)
        lifecycle = self._lifecycle(root)
        existing = self._transaction_result(root, idempotency_key)
        if existing is not None:
            return existing
        if lifecycle["state"] != "awaiting_sd":
            raise RuntimeError("finalize_without_sd requires an awaiting-SD acquisition core")
        result = self._publish_revision(
            root,
            sd_status="finalized_without_sd",
            seal_status="sealed_incomplete",
            reason=reason,
            parent_revision_id=None,
            evidence_files=[],
            operator_identity=operator_identity,
        )
        self._record_transaction(root, idempotency_key, result)
        return result

    def attach_sd(
        self,
        run_dir: str | Path,
        source_file: str | Path,
        *,
        operator_identity: str,
        idempotency_key: str,
        offered_name: str | None = None,
        fingerprint_verified: bool = False,
    ) -> dict:
        root = Path(run_dir)
        source = filesystem_path(Path(source_file).absolute())
        if not source.is_file():
            raise FileNotFoundError(source)
        if not operator_identity or not idempotency_key:
            raise ValueError("operator identity and idempotency key are required")
        # a full card file is unusable on every attach path
        # including the Data-page uploads; refused before either branch below.
        from eeg.protocols.sd_card_full import reject_if_card_file_full

        reject_if_card_file_full(source)
        # the file name the board reported when it opened the file must
        # also match (own reason code, same refusal path as the full-file check).
        from eeg.protocols.sd_filename_gate import check_board_filename

        check_board_filename(root, offered_name or source.name)
        if is_simple_run_manifest(root):
            if not fingerprint_verified:
                # a per-Run upload names the Run itself, so the
                # file must carry THIS Run's own fingerprint (campaign, Run, attempt
                # from its record) and stay within before it takes the Run's
                # single SD slot. The dropzone has already matched and passes True.
                from eeg.protocols.sd_run_match import verify_card_file_matches_run

                verify_card_file_matches_run(root, source)
            return ResearchProvenanceStore(self.data_root).import_sd(
                root,
                source,
                provenance=f"sd_import:{operator_identity}:{idempotency_key}",
            ) | {"path": str(root)}
        self._assert_legacy_test_writer()
        self._core_manifest(root)
        existing = self._transaction_result(root, idempotency_key)
        if existing is not None:
            return existing
        lifecycle = self._lifecycle(root)
        if lifecycle["state"] not in {"awaiting_sd", "finalized_without_sd"}:
            raise RuntimeError("SD can attach only to awaiting-SD or explicitly no-SD Runs")
        digest = file_sha256(source)
        recovered = self._recover_published_attachment(root, lifecycle, digest)
        if recovered is not None:
            self._record_transaction(root, idempotency_key, recovered)
            return recovered
        revision_number = self._next_revision_number(root)
        staging = filesystem_path(self._staging_dir(root).absolute())
        try:
            evidence_dir = staging / "evidence"
            evidence_dir.mkdir(parents=True, exist_ok=False)
            safe_suffix = source.suffix.lower() if source.suffix.lower() in {".txt", ".csv"} else ".bin"
            sd_path = evidence_dir / f"sd-{digest.split(':', 1)[1][:20]}{safe_suffix}"
            shutil.copy2(source, sd_path)
            if file_sha256(sd_path) != digest:
                raise RuntimeError("SD attachment digest verification failed")

            sd_integrity_dir = evidence_dir / "recording_integrity"
            source_kind = resolve_run_artifacts(root).sd_source_kind
            build_sd_integrity_artifacts(
                sd_path,
                sd_integrity_dir,
                source_kind=source_kind,
            )

            phase4b = self._phase4b_result(root, sd_path)
            phase5 = self._phase5_result(root, phase4b)
            phase4b_path = evidence_dir / "phase4b_finalization.v1.json"
            phase5_path = evidence_dir / "phase5_finalization.v1.json"
            atomic_write_json(phase4b_path, phase4b)
            atomic_write_json(phase5_path, phase5)
            complete = (
                phase4b.get("evidence_status") == "alignment_complete"
                and phase5.get("evidence_status") == "barcode_complete"
            )
            parent = lifecycle.get("latest_bundle_revision_id")
            result = self._publish_revision(
                root,
                sd_status="attached",
                seal_status="sealed_complete" if complete else "sealed_incomplete",
                reason="SD evidence attached and Phase 4B/5 finalized",
                parent_revision_id=parent,
                evidence_files=[
                    sd_path,
                    *sorted(path for path in sd_integrity_dir.rglob("*") if path.is_file()),
                    phase4b_path,
                    phase5_path,
                ],
                operator_identity=operator_identity,
                prepared_staging=staging,
                revision_number=revision_number,
            )
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            self._remove_empty_staging_parent(staging)
            raise
        self._record_transaction(root, idempotency_key, result)
        return result

    def _recover_published_attachment(
        self,
        root: Path,
        lifecycle: dict,
        source_digest: str,
    ) -> dict | None:
        """Register an immutable attachment revision published before a prior failure.

        Publication precedes mutable catalog/lifecycle updates. If catalog
        registration fails or the process exits in that window, a retry must
        recover the exact revision instead of creating a second SD copy.
        """

        revisions_root = root / "bundle_revisions"
        if not revisions_root.is_dir():
            return None
        candidates = sorted(
            (
                path for path in revisions_root.glob("r[0-9]*")
                if path.is_dir() and path.name[1:].isdigit()
            ),
            key=lambda path: int(path.name[1:]),
        )
        for revision_dir in candidates:
            manifest_path = revision_dir / "sealed_run_bundle_manifest.v1.json"
            revision_path = revision_dir / "bundle_revision.v1.json"
            seal_path = revision_dir / "run_bundle_seal.v1.json"
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                revision = json.loads(revision_path.read_text(encoding="utf-8"))
                seal = json.loads(seal_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if (
                manifest.get("run_id") != root.name
                or manifest.get("sd_status") != "attached"
                or revision.get("bundle_revision_id")
                != manifest.get("bundle_revision_id")
            ):
                continue
            sd_files = sorted(
                path for path in (revision_dir / "evidence").glob("sd-*")
                if path.is_file()
            )
            if len(sd_files) != 1 or file_sha256(sd_files[0]) != source_digest:
                continue
            expected_parent = lifecycle.get("latest_bundle_revision_id")
            if revision.get("parent_bundle_revision_id") != expected_parent:
                raise RuntimeError(
                    "Published attachment revision has an unexpected parent; "
                    "automatic recovery stopped"
                )
            Phase7A1BundleCatalog(self.data_root).register(root, revision_dir)
            lifecycle.update({
                "state": "bundle_sealed",
                "sd_status": "attached",
                "latest_bundle_revision_id": revision["bundle_revision_id"],
                "updated_at": _now(),
            })
            atomic_write_json(root / "run_lifecycle.v1.json", lifecycle)
            self._update_library_metadata(root, lifecycle)
            return {
                "revision": revision,
                "seal": seal,
                "manifest": manifest,
                "path": str(revision_dir),
                "outcome": "recovered_published_revision",
            }
        return None

    @staticmethod
    def _semantic_identity_derivation(
        derivations: set[str],
        attempt_keys: set[str | None],
        campaign_ids: set[str | None] | None = None,
    ) -> str:
        """Return the identity derivation the recorded semantic evidence proves.

        Attempt-derived identity is used only when every recorded semantic event
        agrees on it and names exactly one nonempty attempt key. Anything else --
        mixed derivations, a missing key, several keys -- falls back to the
        historical run-derived tag, so inconsistent evidence still fails the
        Run-identity check in ``align_normalized_events`` instead of silently
        selecting one of the candidates.
        """

        if derivations == {CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION}:
            # campaign + attempt; every event must name the same one of each.
            if len(attempt_keys) != 1 or next(iter(attempt_keys)) is None:
                return HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
            if not campaign_ids or len(campaign_ids) != 1 or next(iter(campaign_ids)) is None:
                return HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
            return CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION
        if derivations != {ATTEMPT_IDENTITY_DERIVATION_VERSION}:
            return HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
        if len(attempt_keys) != 1 or next(iter(attempt_keys)) is None:
            return HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
        return ATTEMPT_IDENTITY_DERIVATION_VERSION

    def _phase4b_result(self, run_dir: Path, sd_path: Path) -> dict:
        artifacts = resolve_run_artifacts(run_dir)
        runtime_manifest = artifacts.runtime_manifest
        semantic_path = artifacts.semantic_evidence
        expected = []
        expected_types = []
        attempt_by_frame_index = {}
        derivations: set[str] = set()
        attempt_keys: set[str | None] = set()
        campaign_ids: set[str | None] = set()
        if semantic_path is not None and semantic_path.exists():
            for line in semantic_path.read_text(encoding="utf-8").splitlines():
                try:
                    event = json.loads(line)
                    expected.append(int(event["semantic_event_id_uint32"]))
                    expected_types.append(FrameType[str(event["frame_type"])])
                    derivations.add(
                        str(
                            event.get("semantic_identity_derivation_version")
                            or HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
                        )
                    )
                    key = event.get("attempt_key")
                    attempt_keys.add(str(key) if key else None)
                    campaign = event.get("campaign_id")
                    campaign_ids.add(str(campaign) if campaign else None)
                    for attempt in event.get("attempts", []):
                        number = int(attempt.get("attempt_number") or 1)
                        start = attempt.get("scheduled_start_frame_index")
                        end = attempt.get("scheduled_end_frame_index")
                        if start is not None and end is not None:
                            for frame_index in range(int(start), int(end) + 1):
                                attempt_by_frame_index[frame_index] = number
                except (KeyError, ValueError, json.JSONDecodeError):
                    continue
        # The emitted RUN_START/RUN_END payload is derived from the attempt key
        # whenever acquisition recorded the attempt-derived identity. Rebuilding
        # the host manifest with the historical run-derived tag makes every
        # boundary payload conflict with the host Run identity, which collapses
        # the primary fit and leaves every SD epoch unselectable.
        derivation = self._semantic_identity_derivation(
            derivations, attempt_keys, campaign_ids
        )
        identity_mismatch = None
        if derivations == {CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION}:
            # the Run's own record is the authority for its campaign id and
            # it is REQUIRED for a v3 Run. A missing record id or an event naming
            # another campaign is a named evidence_identity_mismatch, not a quiet
            # downgrade: the alignment still cannot run, and the payload says why.
            from eeg.protocols.sd_identity import IdentityMismatch, resolve_manifest_identity

            record_campaign = (
                ((artifacts.provenance_manifest or {}).get("operational_metadata") or {})
                .get("semantic_campaign_id")
                or (runtime_manifest.get("operational_metadata") or {}).get("semantic_campaign_id")
            )
            try:
                resolve_manifest_identity(
                    run_id=str(runtime_manifest.get("run_id") or run_dir.name),
                    record_attempt_key=(
                        next(iter(attempt_keys)) if len(attempt_keys) == 1 else None
                    ),
                    record_campaign_id=record_campaign,
                    derivations=derivations,
                    evidence_attempt_keys=attempt_keys,
                    evidence_campaign_ids=campaign_ids,
                    evidence_run_ids=[str(runtime_manifest.get("run_id") or run_dir.name)],
                )
            except IdentityMismatch as mismatch:
                identity_mismatch = mismatch
                derivation = HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
        manifest = build_host_run_marker_manifest(
            str(runtime_manifest.get("run_id") or run_dir.name),
            attempt_key=(
                next(iter(attempt_keys))
                if derivation
                in {
                    ATTEMPT_IDENTITY_DERIVATION_VERSION,
                    CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION,
                }
                else None
            ),
            campaign_id=(
                next(iter(campaign_ids))
                if derivation == CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION
                else None
            ),
            identity_derivation_version=derivation,
            protocol_version=2,
            expected_event_ids=expected,
            expected_frame_sequence=expected_types,
        )
        source_kind = artifacts.sd_source_kind
        lsl_source = str(
            (((artifacts.runtime_manifest.get("sources") or {}).get("lsl") or {}).get("source") or "")
        )
        synthetic = lsl_source == "emulator"
        # the SD-to-host line is fitted only inside the one unbroken card
        # stretch that holds the Run's slices. The provisional emulator format is
        # one continuous count by construction (no stream stamps), so it has a
        # single stretch and no restriction applies.
        stretch_selection: dict = {
            "status": "not_applicable",
            "reason": "emulator_provisional SD is one continuous count",
            "stretch": None,
        }
        sd_stretches: list[dict] = []
        if source_kind == "emulator_provisional":
            sd_rows = parse_provisional_sd_file(sd_path)
            sd_normalized = normalize_provisional_sd_events(
                sd_rows,
                transmission_attempt_by_frame_index=attempt_by_frame_index,
            )
        elif source_kind == "physical_openbci_cyton_daisy":
            inspection = inspect_openbci_cyton_daisy_sd(sd_path)
            sd_rows = inspection.rows
            sd_normalized = normalize_openbci_sd_events(
                sd_rows,
                transmission_attempt_by_frame_index=attempt_by_frame_index,
            )
            stretches = sd_unbroken_stretches(inspection)
            sd_stretches = [item.to_dict() for item in stretches]
            stretch_selection = select_run_fit_stretch(stretches, sd_normalized.events)
        else:
            raise ValueError(f"Unsupported authoritative SD source kind: {source_kind}")
        try:
            match = match_sd_file_to_host_run(sd_path, (manifest,), parsed_rows=sd_rows)
            match_payload = {
                "state": match.state.value,
                "canonical_run_id": match.canonical_run_id,
                "protocol_version": match.protocol_version,
                "reason": match.reason,
                "campaign_id": match.campaign_id,
                # the loss count is recorded with the match.
                "d103": match.d103_record(),
                "filename_diagnostic": match.filename_diagnostic,
                "file_size_diagnostic": match.file_size_diagnostic,
                "decoded_frame_count": len(match.decoded.frames),
                "decode_diagnostic_count": len(match.decoded.diagnostics),
            }
            matched = match.state.value in {"matched_complete", "matched_incomplete"}
        except _RECORDING_ERRORS as exc:
            match_payload = {"state": "parse_failed", "reason": str(exc)}
            matched = False
        if identity_mismatch is not None:
            match_payload = {
                "state": "identity_mismatch",
                "reason_code": identity_mismatch.code,
                "reason": identity_mismatch.reason,
            }
            matched = False
        alignment_payload = None
        alignment_error = None
        observation_path = artifacts.wireless_marker_observations
        try:
            wireless_observations = []
            if observation_path is not None and observation_path.exists():
                for position, line in enumerate(observation_path.read_text(encoding="utf-8").splitlines()):
                    item = json.loads(line)
                    frame_index = int(item["authoritative_frame_index"])
                    wireless_observations.append(MarkerByteObservation(
                        marker_byte=int(item["marker_byte"]),
                        source_path=SourcePath.WIRELESS,
                        source_position=position,
                        wireless_packet_index=int(item["wireless_packet_index"]),
                        wireless_package_counter=int(item["wireless_packet_counter"]),
                        host_observation_time=item.get("host_observation_timestamp_s"),
                        host_clock_domain=item.get("host_clock_domain"),
                        transmission_attempt=attempt_by_frame_index.get(frame_index),
                    ))
            wireless_normalized = normalize_marker_observations(wireless_observations)
            if stretch_selection["status"] == "failed":
                raise ValueError(stretch_selection["reason"])
            fit_stretch = stretch_selection.get("stretch")
            alignment = align_normalized_events(
                (*sd_normalized.events, *wireless_normalized.events),
                manifest,
                enable_sensitivity_fit=True,
                normalization_diagnostics=(
                    *sd_normalized.diagnostics,
                    *wireless_normalized.diagnostics,
                ),
                fit_sd_index_range=(
                    (fit_stretch["first_row"], fit_stretch["end_row"])
                    if fit_stretch
                    else None
                ),
                fit_range_reason=(
                    "SD sample index outside the unbroken SD stretch "
                    f"{fit_stretch['index']} [{fit_stretch['first_row']}, "
                    f"{fit_stretch['end_row']}) that holds the Run's slices (D-76)"
                    if fit_stretch
                    else "SD sample index outside the fit range"
                ),
            )
            alignment_payload = alignment.to_dict()
            for item in alignment_payload.get("fit_excluded_anchors") or []:
                row = int(item["sd_sample_index"])
                item["stretch_index"] = next(
                    (
                        stretch["index"]
                        for stretch in sd_stretches
                        if stretch["first_row"] <= row < stretch["end_row"]
                    ),
                    None,
                )
        except _RECORDING_ERRORS as exc:
            alignment_error = f"{type(exc).__name__}: {exc}"
        alignment_complete = bool(
            matched
            and alignment_payload
            and alignment_payload.get("fit_available")
            and alignment_payload.get("run_complete")
        )
        return {
            "schema_version": "phase4b_production_finalization.v1",
            "status": "finalized",
            "evidence_status": (
                "alignment_complete" if alignment_complete else
                "matched_without_affine_fit" if matched else
                "run_match_incomplete"
            ),
            "run_match": match_payload,
            "alignment": alignment_payload,
            "alignment_error": alignment_error,
            "primary_fit": (
                alignment_payload.get("primary_fit") if alignment_payload else
                {"status": "not_evaluable", "reason": "wireless board-path observations unavailable or unmatched"}
            ),
            "sensitivity_fit": (
                alignment_payload.get("sensitivity_fit") if alignment_payload else
                {"status": "not_evaluable", "kept_separate": True}
            ),
            "sd_source_kind": source_kind,
            "sd_stretch_selection": stretch_selection,
            "sd_stretches": sd_stretches,
            # every short, dropped or rejected marker frame, named, with row.
            "sd_marker_decode_diagnostics": [
                item.to_dict() for item in sd_normalized.diagnostics
            ],
            "sd_layout": "physical_v312" if source_kind == "physical_openbci_cyton_daisy" else "provisional",
            "synthetic": synthetic,
            "hardware_interface_status": run_hardware_interface_status(
                source_kind, lsl_source
            ),
            "finalized_at": _now(),
        }

    def _phase5_result(self, run_dir: Path, phase4b: dict) -> dict:
        manifest_path = run_dir / "run_manifest.json"
        legacy = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
        pre = legacy.get("impedance_baseline_pre")
        post = legacy.get("impedance_baseline_post")
        return {
            "schema_version": "phase5_production_finalization.v1",
            "status": "finalized",
            "evidence_status": "barcode_incomplete",
            "pre_impedance_present": isinstance(pre, dict),
            "post_impedance_present": isinstance(post, dict),
            "alignment_reference_status": phase4b.get("evidence_status"),
            "primary_and_sensitivity_fits_separate": True,
            "threshold_status": "unconfigured_provisional",
            "scientific_validity": "invalid",
            "hardware_interface_status": "provisional",
            "finalized_at": _now(),
        }

    def _publish_revision(
        self,
        root: Path,
        *,
        sd_status: str,
        seal_status: str,
        reason: str,
        parent_revision_id: str | None,
        evidence_files: list[Path],
        operator_identity: str,
        prepared_staging: Path | None = None,
        revision_number: int | None = None,
    ) -> dict:
        core_seal_path = root / "acquisition_core" / "acquisition_core_seal.v1.json"
        if not core_seal_path.exists():
            raise RuntimeError("an acquisition-core seal is required before bundle finalization")
        core_manifest = self._core_manifest(root)
        number = revision_number or self._next_revision_number(root)
        revision_id = f"{root.name}-bundle-r{number}"
        staging = prepared_staging or self._staging_dir(root)
        staging.mkdir(parents=True, exist_ok=True)
        files = [core_seal_path, *evidence_files]
        final_prefix = f"bundle_revisions/r{number}"

        def revision_artifact(path: Path, artifact_type: str = "bundle_evidence"):
            if path == core_seal_path:
                return artifact_identity(root, path, artifact_type)
            relative_inside = path.relative_to(staging).as_posix()
            return artifact_identity(
                root,
                path,
                artifact_type,
                relative_path=f"{final_prefix}/{relative_inside}",
            )

        inventory = ArtifactInventory(
            f"{revision_id}-inventory",
            "experiment1.v1",
            root.name,
            tuple(revision_artifact(path) for path in files),
        )
        bundle_manifest = {
            "schema_version": "sealed_run_bundle_manifest.v1",
            "bundle_revision_id": revision_id,
            "revision_number": number,
            "run_id": root.name,
            "parent_bundle_revision_id": parent_revision_id,
            "acquisition_core_seal_id": json.loads(core_seal_path.read_text(encoding="utf-8"))["seal_id"],
            "sd_status": sd_status,
            "seal_status": seal_status,
            "scientific_validity": "invalid",
            "scientific_purpose": core_manifest["scientific_purpose"],
            "scientific_analysis_allowed": bool(core_manifest.get("scientific_analysis_allowed", False)),
            "main_experiment_slot_eligible": bool(core_manifest.get("main_experiment_slot_eligible", False)),
            "confirmatory_eligible": bool(core_manifest["confirmatory_eligible"]),
            "formal_readiness": bool(core_manifest["formal_readiness"]),
            "required_report_markings": list(core_manifest["required_report_markings"]),
            "operator_identity": operator_identity,
            "reason": reason,
            "artifact_inventory": inventory.to_dict(),
            "artifact_inventory_digest": inventory.digest,
            "created_at": _now(),
        }
        manifest_path = staging / "sealed_run_bundle_manifest.v1.json"
        atomic_write_json(manifest_path, bundle_manifest, canonical=True)
        final_inventory = ArtifactInventory(
            f"{revision_id}-sealed-inventory",
            "experiment1.v1",
            root.name,
            tuple(revision_artifact(path) for path in files)
            + (revision_artifact(manifest_path, "run_bundle_manifest"),),
        )
        seal = ImmutableSeal(
            "run_bundle_seal.v1",
            f"{revision_id}-seal",
            "experiment1.v1",
            root.name,
            final_inventory.to_dict(),
            final_inventory.digest,
            seal_status,
            "invalid",
            _now(),
            parent_seal_id=None,
        ).to_dict()
        atomic_write_json(staging / "run_bundle_seal.v1.json", seal, canonical=True)
        revision = BundleRevision(
            revision_id,
            root.name,
            number,
            seal["seal_id"],
            parent_revision_id,
            reason,
            _now(),
        ).to_dict()
        atomic_write_json(staging / "bundle_revision.v1.json", revision, canonical=True)
        destination = root / "bundle_revisions" / f"r{number}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._publish_staging(staging, destination)
        self._remove_empty_staging_parent(staging)
        # Mutable discovery metadata is written only after the immutable
        # revision is complete.  Extractors still verify every sealed byte.
        Phase7A1BundleCatalog(self.data_root).register(root, destination)
        lifecycle = self._lifecycle(root)
        lifecycle.update({
            "state": "finalized_without_sd" if sd_status == "finalized_without_sd" else "bundle_sealed",
            "sd_status": sd_status,
            "latest_bundle_revision_id": revision_id,
            "updated_at": _now(),
        })
        atomic_write_json(root / "run_lifecycle.v1.json", lifecycle)
        self._update_library_metadata(root, lifecycle)
        return {"revision": revision, "seal": seal, "manifest": bundle_manifest, "path": str(destination)}

    def _update_library_metadata(self, root: Path, lifecycle: dict) -> None:
        path = self.data_root / "library_metadata" / f"{root.name}.json"
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        current.update({
            "schema_version": "library_metadata.v2",
            "run_id": root.name,
            "latest_bundle_revision_id": lifecycle.get("latest_bundle_revision_id"),
            "preferred_bundle_revision_id": current.get("preferred_bundle_revision_id"),
            "lifecycle_state": lifecycle["state"],
            "sd_status": lifecycle["sd_status"],
            "updated_at": _now(),
        })
        atomic_write_json(path, current)

    @staticmethod
    def _lifecycle(root: Path) -> dict:
        path = root / "run_lifecycle.v1.json"
        if not path.exists():
            raise RuntimeError("Run has no acquisition-core lifecycle record")
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _core_manifest(root: Path) -> dict:
        path = root / "acquisition_core" / "acquisition_core_manifest.v1.json"
        if not path.exists():
            raise RuntimeError("an acquisition-core manifest is required before bundle finalization")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if manifest.get("scientific_purpose") == "FORMAL":
            raise RuntimeError(
                "Historical FORMAL is read-only; new evidence must use MAIN_EXPERIMENT"
            )
        return manifest

    @staticmethod
    def _next_revision_number(root: Path) -> int:
        revisions = root / "bundle_revisions"
        numbers = [int(path.name[1:]) for path in revisions.glob("r[0-9]*") if path.name[1:].isdigit()]
        return max(numbers, default=0) + 1

    @staticmethod
    def _staging_dir(root: Path) -> Path:
        """Use a private short namespace so Windows acquisition paths stay bounded."""

        return root / "bundle_revisions" / ".s" / uuid.uuid4().hex[:12]

    @staticmethod
    def _remove_empty_staging_parent(staging: Path) -> None:
        parent = staging.parent
        if parent.name != ".s":
            return
        try:
            parent.rmdir()
        except OSError:
            pass

    @staticmethod
    def _publish_staging(staging: Path, destination: Path) -> None:
        """Publish once, tolerating only transient Windows directory locks."""

        if destination.exists():
            raise FileExistsError(destination)
        for attempt in range(20):
            try:
                staging.rename(destination)
                return
            except PermissionError:
                if destination.exists() or attempt == 19:
                    raise
                time.sleep(0.01 * (attempt + 1))

    @staticmethod
    def _transaction_path(root: Path, key: str) -> Path:
        safe = uuid.uuid5(uuid.NAMESPACE_URL, str(key)).hex
        return root / "evidence_transactions" / f"{safe}.json"

    def _transaction_result(self, root: Path, key: str) -> dict | None:
        path = self._transaction_path(root, key)
        return json.loads(path.read_text(encoding="utf-8"))["result"] if path.exists() else None

    def _record_transaction(self, root: Path, key: str, result: dict) -> None:
        atomic_write_json(self._transaction_path(root, key), {
            "schema_version": "evidence_transaction.v1",
            "idempotency_key": key,
            "result": result,
            "recorded_at": _now(),
        })
