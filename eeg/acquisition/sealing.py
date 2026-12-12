"""Immutable acquisition-core sealing and awaiting-SD state."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from eeg.contracts.artifacts import ArtifactIdentity, ArtifactInventory
from eeg.contracts.acquisition import DEFAULT_SEMANTIC_FRAME_RETRY_POLICY
from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256
from eeg.contracts.seals import ImmutableSeal

from .io import atomic_write_json


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def artifact_identity(
    run_dir: Path,
    path: Path,
    artifact_type: str = "acquisition_evidence",
    *,
    relative_path: str | None = None,
) -> ArtifactIdentity:
    relative = relative_path or path.relative_to(run_dir).as_posix()
    canonical_digest = None
    if path.suffix.lower() == ".json":
        try:
            canonical_digest = canonical_json_sha256(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            canonical_digest = None
    return ArtifactIdentity(
        artifact_id=f"artifact-{canonical_json_sha256(relative).split(':', 1)[1][:20]}",
        artifact_type=artifact_type,
        schema_version="sealed_file_artifact.v1",
        relative_path=relative,
        byte_size=path.stat().st_size,
        byte_sha256=file_sha256(path),
        canonical_json_sha256=canonical_digest,
    )


def acquisition_artifact_paths(run_dir: Path) -> list[Path]:
    excluded_roots = {
        "acquisition_core",
        "attempt_state",
        "bundle_revisions",
        "sd_card",
    }
    excluded_files = {"run_manifest.json", "run_lifecycle.v1.json"}
    paths = []
    for path in run_dir.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(run_dir)
        if relative.parts[0] in excluded_roots or path.name in excluded_files:
            continue
        paths.append(path)
    return sorted(paths)


class AcquisitionCoreSealer:
    def seal(self, run_dir: str | Path, *, manifest: dict, attempt_state: dict) -> dict:
        root = Path(run_dir)
        if attempt_state.get("scientific_purpose") == "FORMAL":
            raise RuntimeError(
                "Historical FORMAL is read-only; new acquisition records must use MAIN_EXPERIMENT"
            )
        core_dir = root / "acquisition_core"
        seal_path = core_dir / "acquisition_core_seal.v1.json"
        if seal_path.exists():
            return json.loads(seal_path.read_text(encoding="utf-8"))
        core_dir.mkdir(parents=True, exist_ok=True)

        source_artifacts = tuple(artifact_identity(root, path) for path in acquisition_artifact_paths(root))
        source_inventory = ArtifactInventory(
            f"{attempt_state['run_id']}-acquisition-source-inventory",
            "experiment1.v1",
            attempt_state["run_id"],
            source_artifacts,
        )
        journal_path = root / "attempt_state" / "events.v1.jsonl"
        journal_at_seal = []
        if journal_path.exists():
            for line in journal_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    journal_at_seal.append(json.loads(line))
        core_manifest = {
            "schema_version": "acquisition_core_manifest.v1",
            "experiment_id": "experiment1.v1",
            "run_id": attempt_state["run_id"],
            "run_status": manifest.get("status"),
            "abort_reason": manifest.get("abort_reason"),
            "scientific_purpose": attempt_state["scientific_purpose"],
            "scientific_analysis_allowed": bool((attempt_state.get("purpose_snapshot") or {}).get("scientific_analysis_allowed", False)),
            "main_experiment_slot_eligible": bool((attempt_state.get("purpose_snapshot") or {}).get("main_experiment_slot_eligible", False)),
            "confirmatory_eligible": bool((attempt_state.get("purpose_snapshot") or {}).get("main_experiment_slot_eligible", False)),
            "formal_readiness": False,
            "required_report_markings": (attempt_state.get("purpose_snapshot") or {}).get("required_report_markings", []),
            "allocation_slot_ref": attempt_state["allocation_slot_ref"],
            "allocation_slot_entry_digest": attempt_state["allocation_slot_entry_digest"],
            "consumes_formal_slot": bool(attempt_state.get("consumes_formal_slot", False)),
            "formal_slot_effect": attempt_state.get("formal_slot_effect", "none"),
            "attempt_state_at_seal": attempt_state,
            "attempt_journal_at_seal": journal_at_seal,
            "attempt_journal_at_seal_digest": canonical_json_sha256(journal_at_seal),
            "sd_status": "awaiting_sd",
            "source_artifact_inventory": source_inventory.to_dict(),
            "source_artifact_inventory_digest": source_inventory.digest,
            "semantic_frame_retry_policy": DEFAULT_SEMANTIC_FRAME_RETRY_POLICY.to_dict(),
            "sealed_at": _now(),
        }
        manifest_path = core_dir / "acquisition_core_manifest.v1.json"
        atomic_write_json(manifest_path, core_manifest, canonical=True)
        final_artifacts = source_artifacts + (artifact_identity(root, manifest_path, "acquisition_core_manifest"),)
        inventory = ArtifactInventory(
            f"{attempt_state['run_id']}-acquisition-core-inventory",
            "experiment1.v1",
            attempt_state["run_id"],
            final_artifacts,
        )
        failed = manifest.get("status") in {"aborted", "integrity_failed", "crashed"}
        seal = ImmutableSeal(
            schema_version="acquisition_core_seal.v1",
            seal_id=f"{attempt_state['run_id']}-acquisition-core-seal",
            experiment_id="experiment1.v1",
            run_id=attempt_state["run_id"],
            artifact_inventory=inventory.to_dict(),
            artifact_inventory_digest=inventory.digest,
            seal_status="sealed_incomplete" if failed else "sealed_complete",
            scientific_validity="invalid",
            created_at=_now(),
        ).to_dict()
        atomic_write_json(seal_path, seal, canonical=True)
        lifecycle = {
            "schema_version": "run_evidence_lifecycle.v1",
            "run_id": attempt_state["run_id"],
            "state": "awaiting_sd",
            "sd_status": "awaiting_sd",
            "acquisition_core_seal_id": seal["seal_id"],
            "latest_bundle_revision_id": None,
            "preferred_bundle_revision_id": None,
            "updated_at": _now(),
        }
        atomic_write_json(root / "run_lifecycle.v1.json", lifecycle)
        data_root = next(
            (parent.parent for parent in root.parents if parent.name == "acquisition"),
            root.parent,
        )
        atomic_write_json(data_root / "library_metadata" / f"{attempt_state['run_id']}.json", {
            "schema_version": "library_metadata.v2",
            "run_id": attempt_state["run_id"],
            "scientific_purpose": attempt_state["scientific_purpose"],
            "latest_bundle_revision_id": None,
            "preferred_bundle_revision_id": None,
            "lifecycle_state": "awaiting_sd",
            "sd_status": "awaiting_sd",
            "display_name": None,
            "tags": [],
            "notes": None,
            "updated_at": _now(),
        })
        return seal
