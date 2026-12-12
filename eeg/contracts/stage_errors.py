"""Structured, persistable stage failure contracts."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class StageError:
    stage: str
    code: str
    status: str
    message: str
    diagnostics_ref: str | None = None
    partial_allocation_persisted: bool | None = None
    details: dict[str, Any] = field(default_factory=dict)
    schema_version: str = "stage_error.v1"

    def to_dict(self) -> dict:
        if self.status != "failed":
            raise ValueError("stage error status must be failed")
        if not self.stage or not self.code or not self.message:
            raise ValueError("stage, code, and message are required")
        return asdict(self)


class StructuredStageFailure(RuntimeError):
    def __init__(self, error: StageError):
        self.error = error
        super().__init__(error.message)
