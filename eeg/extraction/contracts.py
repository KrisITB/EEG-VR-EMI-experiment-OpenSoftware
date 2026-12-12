"""Public contracts for current ordinary extraction."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable


ENGINE_ID = "phase7a2_continuous_extractor.v2"
POLICY_ID = "phase7a2_continuous_scientific_spans.v2"

#: allowance (ms) between a marker byte being sent and the sample that carries it. DECIDED at
#: 0 ms by (measured bound 25-54 ms) each slice starts at the recorded send time. A named extraction
#: configuration value, like the retained sample counts in ``slice_policy``; not a study_config key.
DEFAULT_LATENCY_ALLOWANCE_MS = 0.0
#: slices are placed from the recorded marker send times. ``live_clock_legacy`` is the pre-
#: placement, kept only as an explicit, recorded opt-out for fixtures without send times.
DEFAULT_PLACEMENT_BASIS = "host_send_times"


class ExtractionError(RuntimeError):
    def __init__(self, code: str, message: str, *, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"reason_code": self.code, "message": str(self), "details": self.details}


@dataclass(frozen=True)
class RunExtractionConfig:
    data_root: Path = Path("data")
    extraction_policy_id: str = POLICY_ID
    extraction_config_id: str = "experiment1_continuous_primary_v2"
    extraction_config_version: str = "2"
    latency_allowance_ms: float = DEFAULT_LATENCY_ALLOWANCE_MS
    placement_basis: str = DEFAULT_PLACEMENT_BASIS

    @property
    def effective_extraction_config_id(self) -> str:
        """The id an extraction is stored. a non-default latency allowance is part of it, so
        extractions made at 25 and 54 ms can sit beside the default (0 ms) one."""

        if float(self.latency_allowance_ms) == DEFAULT_LATENCY_ALLOWANCE_MS:
            return self.extraction_config_id
        text = f"{float(self.latency_allowance_ms):g}".replace(".", "p").replace("-", "m")
        return f"{self.extraction_config_id}_lat{text}ms"


@dataclass(frozen=True)
class OrdinaryRunExtractionRef:
    extraction_id: str
    run_id: str
    attempt_id: str
    path: str
    extraction_config_id: str
    scientific_purpose: str
    outcome: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ExperimentDatasetRef:
    dataset_id: str
    path: str
    scientific_purpose: str
    outcome: str

    def to_dict(self) -> dict:
        return asdict(self)


ProgressCallback = Callable[[dict], None]
