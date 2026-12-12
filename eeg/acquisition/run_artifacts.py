"""Resolve current Run artifacts from their explicit manifest references."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eeg.contracts.canonical_json import file_sha256
from eeg.research_provenance import RUN_MANIFEST_SCHEMA


@dataclass(frozen=True)
class ResolvedRunArtifacts:
    run_dir: Path
    runtime_manifest: dict[str, Any]
    provenance_manifest: dict[str, Any] | None
    semantic_evidence: Path | None
    wireless_marker_observations: Path | None
    sd_source: Path | None
    sd_source_kind: str


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Run artifact authority is not an object: {path}")
    return value


def _contained(root: Path, relative: str | None) -> Path | None:
    if not relative:
        return None
    candidate = (root / str(relative)).resolve(strict=False)
    resolved_root = root.resolve(strict=False)
    if candidate != resolved_root and resolved_root not in candidate.parents:
        raise ValueError("Run artifact reference escapes its Run")
    return candidate


def read_runtime_manifest(
    run_dir: str | Path,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
    """``(runtime manifest, simple-layout Run manifest or None, its raw-file inventory)``.

    Reads the two small JSON files only; the card file is never opened or hashed.
    """

    root = Path(run_dir).resolve(strict=False)
    authority = _read_json(root / "run_manifest.json")
    if authority.get("schema_version") != RUN_MANIFEST_SCHEMA:
        return authority, None, {}
    runtime_path = root / "raw" / "host_events" / "protocol_runtime.json"
    runtime = _read_json(runtime_path)
    inventory = {
        str(item.get("relative_path")): item
        for item in ((authority.get("operational_metadata") or {}).get("raw_files") or [])
    }
    runtime_relative = runtime_path.relative_to(root).as_posix()
    runtime_item = inventory.get(runtime_relative)
    if runtime_item is None or file_sha256(runtime_path) != runtime_item.get("sha256"):
        raise ValueError("Current protocol runtime is not the checksummed Run-manifest artifact")
    return runtime, authority, inventory


def sd_source_kind_of(runtime: dict[str, Any], provenance: dict[str, Any] | None) -> str:
    """Which card decoder (and file-name authority) this Run's record declares."""

    source_mode = str((((runtime.get("sources") or {}).get("lsl") or {}).get("source") or ""))
    declared_sd_kind = str((((runtime.get("sources") or {}).get("sd_card") or {}).get("source_kind") or ""))
    if declared_sd_kind == "physical_openbci_cyton_daisy":
        # an emulated Run whose card is written in the physical v3.1.2
        # layout declares it; the physical decoder is then authoritative.
        return "physical_openbci_cyton_daisy"
    elif source_mode == "emulator":
        return "emulator_provisional"
    elif source_mode:
        return "physical_openbci_cyton_daisy"
    elif provenance is None:
        # Historical manifests predate an explicit LSL source discriminator;
        # their retained SD representation is the provisional emulator shape.
        return "emulator_provisional"
    else:
        # Current/simple Runs must not silently choose either decoder.
        return "source_unspecified"


def resolve_run_artifacts(run_dir: str | Path) -> ResolvedRunArtifacts:
    """Resolve current/simple references, retaining legacy layout read compatibility."""

    root = Path(run_dir).resolve(strict=False)
    runtime, provenance, inventory = read_runtime_manifest(root)
    if provenance is not None:
        sd_items = [item for item in inventory.values() if item.get("role") == "sd"]
        if len(sd_items) > 1:
            raise ValueError("Current Run manifest identifies multiple original SD sources")
        sd_source = _contained(root, sd_items[0].get("relative_path")) if sd_items else None
        if sd_source is not None and (
            not sd_source.is_file() or file_sha256(sd_source) != sd_items[0].get("sha256")
        ):
            raise ValueError("Original SD source disagrees with the Run-manifest checksum")
    else:
        transfer = (runtime.get("sd_card") or {}).get("transfer_status") or {}
        sd_source = _contained(root, transfer.get("raw_file"))

    files = runtime.get("files") or {}
    semantic_reference = files.get("semantic_marker_evidence")
    integrity_reference = files.get("recording_integrity_dir")
    if provenance is None:
        # Read-only historical compatibility. Current/simple Runs must use the
        # explicit protocol-runtime references above.
        semantic_reference = semantic_reference or "semantic_markers/evidence.v2.jsonl"
        integrity_reference = integrity_reference or "recording_integrity"
    semantic = _contained(root, semantic_reference)
    integrity_dir = _contained(root, integrity_reference)
    observations = (
        integrity_dir / "wireless_marker_observations.v1.jsonl"
        if integrity_dir is not None
        else None
    )
    source_kind = sd_source_kind_of(runtime, provenance)
    return ResolvedRunArtifacts(
        run_dir=root,
        runtime_manifest=runtime,
        provenance_manifest=provenance,
        semantic_evidence=semantic,
        wireless_marker_observations=observations,
        sd_source=sd_source,
        sd_source_kind=source_kind,
    )


__all__ = ["ResolvedRunArtifacts", "read_runtime_manifest", "resolve_run_artifacts", "sd_source_kind_of"]
