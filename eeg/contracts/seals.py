"""Immutable seal, bundle revision, and mutable library metadata schemas."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any

from .canonical_json import canonical_json_sha256


def seal_digest_payload(seal: dict) -> dict:
    """Return only immutable scientific inventory identity covered by a seal."""
    return {
        "schema_version": seal["schema_version"],
        "seal_id": seal["seal_id"],
        "experiment_id": seal["experiment_id"],
        "run_id": seal["run_id"],
        "artifact_inventory": seal["artifact_inventory"],
        "artifact_inventory_digest": seal["artifact_inventory_digest"],
        "seal_status": seal["seal_status"],
        "scientific_validity": seal["scientific_validity"],
        "created_at": seal["created_at"],
        "parent_seal_id": seal.get("parent_seal_id"),
    }


def compute_seal_digest(seal: dict) -> str:
    return canonical_json_sha256(seal_digest_payload(seal))


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, MappingProxyType):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


@dataclass(frozen=True)
class ImmutableSeal:
    schema_version: str
    seal_id: str
    experiment_id: str
    run_id: str
    artifact_inventory: dict
    artifact_inventory_digest: str
    seal_status: str
    scientific_validity: str
    created_at: str
    parent_seal_id: str | None = None
    seal_digest: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "artifact_inventory", _freeze(deepcopy(self.artifact_inventory)))

    def to_dict(self) -> dict:
        result = {
            "schema_version": self.schema_version,
            "seal_id": self.seal_id,
            "experiment_id": self.experiment_id,
            "run_id": self.run_id,
            "artifact_inventory": _thaw(self.artifact_inventory),
            "artifact_inventory_digest": self.artifact_inventory_digest,
            "seal_status": self.seal_status,
            "scientific_validity": self.scientific_validity,
            "created_at": self.created_at,
            "parent_seal_id": self.parent_seal_id,
            "seal_digest": self.seal_digest,
        }
        expected = compute_seal_digest(result)
        if self.seal_digest is not None and self.seal_digest != expected:
            raise ValueError("seal digest does not match its immutable artifact inventory")
        result["seal_digest"] = expected
        return result


@dataclass(frozen=True)
class BundleRevision:
    bundle_revision_id: str
    run_id: str
    revision_number: int
    seal_id: str
    parent_bundle_revision_id: str | None
    reason: str
    created_at: str
    schema_version: str = "bundle_revision.v1"

    def to_dict(self) -> dict:
        if self.revision_number < 1:
            raise ValueError("revision_number must be positive")
        if self.revision_number > 1 and not self.parent_bundle_revision_id:
            raise ValueError("later bundle revisions must reference their parent")
        if self.revision_number == 1 and self.parent_bundle_revision_id is not None:
            raise ValueError("first bundle revision cannot have a parent revision")
        return asdict(self)


@dataclass(frozen=True)
class LibraryMetadata:
    run_id: str
    latest_bundle_revision_id: str
    display_name: str | None
    tags: tuple[str, ...]
    notes: str | None
    updated_at: str
    schema_version: str = "library_metadata.v1"

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["tags"] = sorted(set(self.tags))
        return result
