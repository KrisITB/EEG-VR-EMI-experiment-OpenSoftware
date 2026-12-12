"""The operator's live data root, read from the application state (no other imports, so any route module
can use it without an import cycle)."""

from __future__ import annotations

from pathlib import Path


def live_data_root_for(state) -> Path:
    """The operator's live data root for the S3 guard: the registry's ``data_root``, else the protocols base
    dir. The guard returns silently on ``None``, so ``None`` must never reach it (review F-1)."""

    return getattr(state.attempt_registry, "data_root", None) or state.protocols.base_dir


__all__ = ["live_data_root_for"]
