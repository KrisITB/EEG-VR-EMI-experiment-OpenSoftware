"""Strict read-only verification of current ordinary export inputs."""

from __future__ import annotations

import json
from pathlib import Path

from eeg.contracts.canonical_json import file_sha256
from eeg.contracts.path_authority import PathAuthorityError, authorize_path

from .contracts import OrdinaryExportSourceRef, ResearchExportError, block_d84_export


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ResearchExportError(
            "ordinary_source_corrupt", f"Invalid JSON: {path.name}"
        ) from exc
    if not isinstance(value, dict):
        raise ResearchExportError(
            "ordinary_source_corrupt", f"Expected an object in {path.name}"
        )
    return value


def _ordinary_inventory(root: Path, paths: list[Path]) -> dict:
    artifacts = []
    seen = set()
    for path in sorted(paths, key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix()
        if relative in seen or not path.is_file():
            raise ResearchExportError(
                "ordinary_source_corrupt",
                "Ordinary source file inventory is incomplete or ambiguous",
            )
        seen.add(relative)
        artifacts.append(
            {
                "relative_path": relative,
                "byte_size": path.stat().st_size,
                "byte_sha256": file_sha256(path),
            }
        )
    return {
        "schema_version": "ordinary_export_source_file_list.v1",
        "artifacts": artifacts,
    }


def verify_ordinary_source(
    ref: OrdinaryExportSourceRef, source_data_root: str | Path
) -> dict:
    """Resolve one ordinary explicit ID without accepting a client path."""

    ref.validate()
    data_root = Path(source_data_root).resolve(strict=False)
    kind = ref.source_kind
    if kind == "analysis":
        from eeg.analysis.scientific_service import verify_ordinary_analysis

        root = data_root / "analyses" / "experiment1" / str(ref.analysis_id)
        verified = verify_ordinary_analysis(root, expected_analysis_id=ref.analysis_id)
        manifest = verified["manifest"]
        manifest_path = root / "analysis_manifest.json"
        paths = [manifest_path] + [
            root / row["relative_path"] for row in manifest.get("output_files") or []
        ]
        purpose = str(manifest.get("purpose") or "")
        block_d84_export((manifest.get("source_metadata") or {}).get("source_type"))
    elif kind == "report":
        from eeg.reports.ordinary import verify_ordinary_report

        root = data_root / "reports" / "experiment1" / str(ref.report_id)
        verified = verify_ordinary_report(root, expected_report_id=ref.report_id)
        manifest = verified["manifest"]
        manifest_path = root / "report_manifest.json"
        paths = [manifest_path] + [
            root / row["relative_path"] for row in manifest.get("output_files") or []
        ]
        purpose = str((manifest.get("analysis") or {}).get("analysis_purpose") or "")
        analysis_id = (manifest.get("analysis") or {}).get("analysis_id")
        if analysis_id:
            from eeg.reports.ordinary import resolve_ordinary_analysis

            try:
                resolved = resolve_ordinary_analysis(data_root, str(analysis_id))
            except Exception:  # noqa: BLE001 -- an unresolvable analysis is refused below
                resolved = None
            if resolved is not None:
                block_d84_export((resolved["manifest"].get("source_metadata") or {}).get("source_type"))
                block_d84_export(((resolved.get("dataset") or {}).get("manifest") or {}).get("source_type"))
    elif kind == "dataset":
        from eeg.extraction.dataset import verify_experiment_dataset

        root = data_root / "derived" / "experiment1" / "datasets" / str(ref.dataset_id)
        verified = verify_experiment_dataset(root, data_root=data_root)
        manifest = verified["manifest"]
        manifest_path = root / "experiment_dataset_manifest.json"
        paths = [manifest_path]
        purpose = str(manifest.get("purpose") or "")
        block_d84_export(manifest.get("source_type"))
    else:
        from eeg.research_provenance import (
            ResearchProvenanceStore,
            validate_qc_record,
            verify_raw_inventory,
        )

        root = data_root / "experiment1" / "main" / str(ref.run_id) / str(ref.attempt_id)
        store = ResearchProvenanceStore(data_root)
        try:
            manifest = store.load(root)
            raw = verify_raw_inventory(root, manifest, trust_unchanged_files=False)
            validate_qc_record(_read_json(root / "qc.json"), manifest=manifest)
        except Exception as exc:
            raise ResearchExportError("ordinary_source_corrupt", str(exc)) from exc
        manifest_path = root / "run_manifest.json"
        paths = [manifest_path, root / "qc.json"] + [
            root / row["relative_path"] for row in raw
        ]
        purpose = str((manifest.get("scientific_identity") or {}).get("purpose") or "")
    if purpose != ref.scientific_purpose:
        raise ResearchExportError(
            "source_purpose_mismatch",
            "Ordinary source purpose does not match its explicit reference",
        )
    try:
        authorized = authorize_path(data_root, root).resolved_candidate
    except PathAuthorityError as exc:
        raise ResearchExportError("source_authority_path_violation", str(exc)) from exc
    if not authorized.is_dir():
        raise ResearchExportError(
            "ordinary_source_missing", "Explicit ordinary source does not exist"
        )
    inventory = _ordinary_inventory(root, paths)
    return {
        "source_kind": kind,
        "publication_id": ref.publication_id,
        "explicit_ids": ref.to_dict(),
        "scientific_purpose": purpose,
        "root": root,
        "artifact_root": root,
        "manifest_path": manifest_path,
        "manifest": manifest,
        "inventory": inventory,
        "artifact_count": len(inventory["artifacts"]),
        "byte_size": sum(row["byte_size"] for row in inventory["artifacts"]),
        "provenance_model": "ordinary_explicit_ids",
    }


def verify_export_sources(
    refs: tuple[OrdinaryExportSourceRef, ...],
    source_data_root: str | Path,
) -> list[dict]:
    verified = [verify_ordinary_source(ref, source_data_root) for ref in refs]
    keys = [(item["source_kind"], item["publication_id"]) for item in verified]
    if len(keys) != len(set(keys)):
        raise ResearchExportError(
            "duplicate_source_reference", "Export source references must be unique"
        )
    return verified
