"""Immutable publication and deterministic verification primitives."""

from __future__ import annotations

import json
import os
import shutil
import stat
import re
from datetime import datetime, timezone
from pathlib import Path

from eeg.contracts.canonical_json import file_sha256
from eeg.contracts.path_authority import PathAuthorityError, authorize_path

from .contracts import ResearchExportError


VERIFICATION_NAME = "research_export_verification.v1.json"
ORDINARY_INVENTORY_NAME = "file_inventory.json"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")


def write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value.replace("\r\n", "\n").replace("\r", "\n"), encoding="utf-8", newline="\n")


def _is_link_or_reparse(path: Path) -> bool:
    info = os.stat(path, follow_symlinks=False)
    reparse = bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return stat.S_ISLNK(info.st_mode) or reparse


def validate_workspace(output_root: Path, source_root: Path, production_root: Path | None) -> Path:
    output = output_root.resolve(strict=False)
    source = source_root.resolve(strict=False)
    protected_roots = [source]
    lowered = tuple(part.lower() for part in output.parts)
    for index, part in enumerate(lowered[:-1]):
        if part == ".w" and lowered[index + 1] in {"d24", "c-failures-all"}:
            raise ResearchExportError("retained_workspace_overlap", "Retained golden and failure workspaces cannot be export targets")
    if production_root is not None:
        protected_roots.append(production_root.resolve(strict=False))
    for protected in protected_roots:
        if output == protected or output in protected.parents or protected in output.parents:
            raise ResearchExportError("export_workspace_overlap", "Export workspace must not overlap a source or production evidence root")
    cursor = output
    while not cursor.exists() and cursor != cursor.parent:
        cursor = cursor.parent
    if cursor.exists() and _is_link_or_reparse(cursor):
        raise ResearchExportError("export_workspace_link_blocked", "Export workspaces cannot traverse links or reparse points")
    output.mkdir(parents=True, exist_ok=True)
    if _is_link_or_reparse(output):
        raise ResearchExportError("export_workspace_link_blocked", "Export workspace cannot be a link or reparse point")
    return output


def build_inventory(root: Path, export_id: str) -> dict:
    artifacts = []
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        if _is_link_or_reparse(path):
            raise ResearchExportError("export_link_blocked", "Release packages cannot contain links or reparse points")
        if path.is_file() and path.name not in {VERIFICATION_NAME, ORDINARY_INVENTORY_NAME}:
            artifacts.append({
                "relative_path": path.relative_to(root).as_posix(),
                "byte_size": path.stat().st_size,
                "byte_sha256": file_sha256(path),
            })
    relative = [item["relative_path"] for item in artifacts]
    if len(relative) != len(set(relative)):
        raise ResearchExportError("duplicate_export_path", "Export inventory paths must be unique")
    return {"schema_version": "research_export_inventory.v1", "export_id": export_id, "artifacts": artifacts}


def write_ordinary_inventory(root: Path, export_id: str) -> dict:
    inventory = build_inventory(root, export_id)
    inventory["schema_version"] = "research_export_file_inventory.v1"
    write_json(root / ORDINARY_INVENTORY_NAME, inventory)
    return inventory


def verify_ordinary_export_publication(root: str | Path, expected_id: str | None = None) -> dict:
    publication = Path(root).resolve(strict=False)
    if not publication.is_dir() or _is_link_or_reparse(publication):
        raise ResearchExportError("export_publication_missing", "Research export publication is missing or unsafe")
    try:
        manifest = json.loads((publication / "release_manifest.v1.json").read_text(encoding="utf-8"))
        authority = json.loads((publication / "source_authority.v1.json").read_text(encoding="utf-8"))
        inventory = json.loads((publication / ORDINARY_INVENTORY_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ResearchExportError("export_publication_incomplete", "Ordinary research export metadata is incomplete") from exc
    export_id = str(manifest.get("export_id") or "")
    if not re.fullmatch(r"export_[0-9]{8}_[0-9]{3}", export_id):
        raise ResearchExportError("export_identity_invalid", "Ordinary export ID is invalid")
    if expected_id is not None and export_id != expected_id:
        raise ResearchExportError("export_identity_mismatch", "Research export identity does not match")
    if (
        manifest.get("schema_version") != "research_export_manifest.v2"
        or authority.get("schema_version") != "research_export_source_map.v2"
        or inventory.get("schema_version") != "research_export_file_inventory.v1"
        or inventory.get("export_id") != export_id
    ):
        raise ResearchExportError("export_identity_invalid", "Ordinary export metadata contract is invalid")
    expected_paths = set()
    for item in inventory.get("artifacts") or []:
        relative = str(item.get("relative_path") or "")
        try:
            path = authorize_path(publication, publication / relative).resolved_candidate
        except PathAuthorityError as exc:
            raise ResearchExportError("export_path_violation", str(exc)) from exc
        if (
            _is_link_or_reparse(path)
            or not path.is_file()
            or path.stat().st_size != int(item["byte_size"])
            or file_sha256(path) != item["byte_sha256"]
        ):
            raise ResearchExportError("export_artifact_corrupt", f"Export artifact failed verification: {relative}")
        expected_paths.add(relative)
    actual_paths = {
        path.relative_to(publication).as_posix() for path in publication.rglob("*")
        if path.is_file() and path.name not in {ORDINARY_INVENTORY_NAME, VERIFICATION_NAME}
    }
    if actual_paths != expected_paths:
        raise ResearchExportError("export_inventory_incomplete", "Ordinary export file inventory is incomplete")
    return {"root": publication, "manifest": manifest, "authority": authority, "inventory": inventory, "provenance_model": "ordinary_explicit_sources"}


def verify_export_publication(root: str | Path, expected_id: str | None = None) -> dict:
    """Verify one current ordinary research export."""

    return verify_ordinary_export_publication(root, expected_id)


def atomic_publish(staging: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise ResearchExportError("export_identity_conflict", "Research export identity already exists")
    try:
        os.replace(staging, destination)
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise ResearchExportError("export_publication_failed", "Atomic research export publication failed") from exc


def cleanup_export_publication(output_root: str | Path, export_id: str) -> dict:
    """Delete one verified export package and no surrounding workspace data."""
    output = Path(output_root).resolve(strict=False)
    token = export_id.split(":", 1)[-1]
    packages = output / "packages"
    publication_parent = packages / token
    publication = publication_parent / "experiment1_release"
    verify_export_publication(publication, export_id)
    try:
        authorized = authorize_path(packages, publication_parent).resolved_candidate
    except PathAuthorityError as exc:
        raise ResearchExportError("export_cleanup_path_violation", str(exc)) from exc
    if _is_link_or_reparse(authorized):
        raise ResearchExportError("export_cleanup_link_blocked", "Export cleanup target is unsafe")
    shutil.rmtree(authorized)
    if authorized.exists():
        raise ResearchExportError("export_cleanup_failed", "Selected export publication was not removed")
    return {"schema_version": "research_export_cleanup.v1", "export_id": export_id, "status": "deleted", "upstream_evidence_changed": False}
