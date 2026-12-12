"""``ProtocolRun`` -- the handle for one active or completed protocol run.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .definitions import ExperimentProtocol


@dataclass
class ProtocolRun:
    """
    Represents an active or completed execution of an experimental protocol.

    This class tracks the lifecycle and configuration of a single run, serving
    as a handle for managing data collection and state.

    Parameters
    ----------
    run_id : str
        A unique identifier for this specific execution.
    protocol : ExperimentProtocol
        The associated protocol definition.
    run_dir : Path
        The directory on disk where data for this run is saved.
    started_at : str
        The ISO-8601 timestamp marking the start of the run.
    config : dict
        Run-specific parameters and configuration overrides.
    status : str, optional
        The current state of the run (e.g., 'recording', 'stopped'), by default "recording".
    stopped_at : str, optional
        The ISO-8601 timestamp marking the end of the run, by default None.
    abort_reason : str, optional
        The reason the run was stopped prematurely, if applicable, by default None.
    """
    run_id: str
    protocol: ExperimentProtocol
    run_dir: Path
    started_at: str
    config: dict
    status: str = "recording"
    stopped_at: Optional[str] = None
    abort_reason: Optional[str] = None

    def to_dict(self) -> dict:
        """
        Converts the run instance into a dictionary for serialization.

        Returns
        -------
        dict
            A dictionary containing run state, configuration, and protocol metadata.
        """
        return {
            "run_id": self.run_id,
            "hypothesis_name": self.protocol.hypothesis_name,
            "status": self.status,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "abort_reason": self.abort_reason,
            "run_dir": str(self.run_dir),
            "config": self.config,
            "protocol": self.protocol.to_dict(),
        }


