"""Neutral mutable discovery catalog for immutable Phase 7A1 bundle refs."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .bundle_verification import BundleVerificationError, verify_bundle_publication
from .canonical_json import canonical_json_sha256
from .registry_lock import atomic_json_replace, registry_write_lock


class BundleCatalogError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Phase7A1BundleCatalog:
    """Discovery only; readers must still verify every immutable artifact."""

    def __init__(self, data_root: str | Path = "data") -> None:
        self.data_root = Path(data_root).resolve(strict=False)
        self.path = self.data_root / "library_metadata" / "phase7a1_bundle_catalog.v1.json"

    def load(self) -> dict:
        if not self.path.exists():
            return {"schema_version": "phase7a1_bundle_catalog.v1", "entries": [], "updated_at": None}
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if value.get("schema_version") != "phase7a1_bundle_catalog.v1":
            raise BundleCatalogError("unsupported_input_contract", "Unsupported Phase 7A1 bundle catalog schema")
        return value

    def register(self, run_dir: str | Path, revision_dir: str | Path) -> dict:
        try:
            verified = verify_bundle_publication(self.data_root, run_dir, revision_dir)
        except BundleVerificationError as exc:
            raise BundleCatalogError(exc.code, str(exc)) from exc
        run_root = verified.run_dir
        revision_root = verified.revision_dir
        seal = verified.bundle_seal
        manifest = verified.bundle_manifest
        revision = verified.revision
        identity = {
            "run_id": revision["run_id"], "bundle_revision_id": revision["bundle_revision_id"],
            "bundle_seal_id": seal["seal_id"], "bundle_seal_digest": seal["seal_digest"],
        }
        entry_id = "bundle-entry-" + canonical_json_sha256(identity).split(":", 1)[1][:24]
        entry = {
            "schema_version": "phase7a1_bundle_catalog_entry.v1", "bundle_catalog_entry_id": entry_id,
            **identity, "scientific_purpose": manifest["scientific_purpose"],
            "run_relative_path": run_root.relative_to(self.data_root).as_posix(),
            "revision_relative_path": revision_root.relative_to(self.data_root).as_posix(),
            "registered_at": _now(),
        }
        with registry_write_lock(self.path):
            catalog = self.load()
            matches = [item for item in catalog["entries"] if item["bundle_catalog_entry_id"] == entry_id]
            if matches:
                for key in (*identity, "bundle_catalog_entry_id"):
                    if matches[0].get(key) != entry.get(key):
                        raise BundleCatalogError("identity_conflict", "Bundle catalog identity conflict")
                return matches[0]
            catalog["entries"].append(entry)
            catalog["entries"].sort(key=lambda item: (item["run_id"], item["bundle_revision_id"]))
            catalog["updated_at"] = _now()
            atomic_json_replace(self.path, catalog)
        return entry

    def resolve(self, ref) -> tuple[dict, Path, Path]:
        wanted = ref.to_dict()
        matches = [item for item in self.load()["entries"] if item.get("bundle_catalog_entry_id") == ref.bundle_catalog_entry_id]
        if len(matches) != 1:
            raise BundleCatalogError("bundle_reference_not_found", "Exact bundle catalog entry was not found")
        entry = matches[0]
        for key, expected in wanted.items():
            if entry.get(key) != expected:
                code = "seal_mismatch" if key in {"bundle_seal_id", "bundle_seal_digest"} else "bundle_reference_not_found"
                raise BundleCatalogError(code, f"Catalog {key} does not match the immutable request")
        run_dir = (self.data_root / entry["run_relative_path"]).absolute()
        revision_dir = (self.data_root / entry["revision_relative_path"]).absolute()
        resolved_run = run_dir.resolve(strict=False)
        resolved_revision = revision_dir.resolve(strict=False)
        if self.data_root not in resolved_run.parents or resolved_run not in resolved_revision.parents:
            raise BundleCatalogError("bundle_reference_not_found", "Catalog path escapes the configured data root")
        return entry, run_dir, revision_dir
