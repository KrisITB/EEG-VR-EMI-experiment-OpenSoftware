"""Artifact identity and canonical inventory contracts."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from .canonical_json import canonical_json_sha256, normalize_relative_path


@dataclass(frozen=True)
class ArtifactIdentity:
    artifact_id: str
    artifact_type: str
    schema_version: str
    relative_path: str
    byte_size: int
    byte_sha256: str
    canonical_json_sha256: str | None

    def to_dict(self) -> dict:
        if not self.artifact_id or not self.artifact_type or not self.schema_version:
            raise ValueError("artifact identity fields cannot be empty")
        if self.byte_size < 0:
            raise ValueError("byte_size cannot be negative")
        if not self.byte_sha256.startswith("sha256:"):
            raise ValueError("byte_sha256 must use the sha256:<hex> representation")
        if self.canonical_json_sha256 is not None and not self.canonical_json_sha256.startswith("sha256:"):
            raise ValueError("canonical_json_sha256 must use the sha256:<hex> representation")
        value = asdict(self)
        value["relative_path"] = normalize_relative_path(self.relative_path)
        return value


@dataclass(frozen=True)
class ArtifactInventory:
    inventory_id: str
    experiment_id: str
    run_id: str | None
    artifacts: tuple[ArtifactIdentity, ...]
    schema_version: str = "artifact_inventory.v1"

    def to_dict(self) -> dict:
        items = sorted((item.to_dict() for item in self.artifacts), key=lambda item: item["relative_path"])
        paths = [item["relative_path"] for item in items]
        ids = [item["artifact_id"] for item in items]
        if len(paths) != len(set(paths)) or len(ids) != len(set(ids)):
            raise ValueError("artifact inventory paths and identities must be unique")
        return {
            "schema_version": self.schema_version,
            "inventory_id": self.inventory_id,
            "experiment_id": self.experiment_id,
            "run_id": self.run_id,
            "artifacts": items,
        }

    @property
    def digest(self) -> str:
        return canonical_json_sha256(self.to_dict())
