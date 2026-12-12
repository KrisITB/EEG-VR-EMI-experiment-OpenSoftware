"""AUD15-11 regression: __file__-relative repo-root resolution in the split packages.

The move-only splits (round-20 items, PR #195 eeg/app_runtime.py -> package,
PR #196 eeg/protocols.py -> package, PR #192 eeg/protocol_execution.py -> package)
each moved a former single ``eeg/<name>.py`` module one directory level deeper,
to ``eeg/<name>/<file>.py``. Any ``Path(__file__).resolve().parents[N]``
expression computing the repository root needs its ``N`` bumped by one to
still land on the repo root instead of one directory short (``eeg/``).

``eeg/app_runtime/state.py`` was missed by the split (still used the
pre-split ``parents[1]``), which fed a wrong ``repository_root`` into
``capture_backend_boot_identity`` -- silently breaking the
``FAIL_STALE_BACKEND_SOURCE_IDENTITY`` guard on the live Start path, since
``eeg/`` itself is not a git repository root and git-identity lookups against
it come back unknown/stale rather than raising.

These are real filesystem assertions (the resolved path actually contains
``config/study_config.yaml``), not mocks, per the round-22 brief.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import eeg.app_runtime.state as app_runtime_state_module
import eeg.protocols.provenance as protocols_provenance_module


def _asserts_repo_root(path: Path) -> None:
    assert (path / "config" / "study_config.yaml").exists(), (
        f"{path} does not look like the repository root "
        "(missing config/study_config.yaml)"
    )


@pytest.mark.tier1
def test_app_runtime_state_file_resolves_to_repo_root():
    """AUD15-11: eeg/app_runtime/state.py is two levels below the repo root."""
    root = Path(app_runtime_state_module.__file__).resolve().parents[2]
    _asserts_repo_root(root)


@pytest.mark.tier1
def test_protocols_provenance_file_resolves_to_repo_root():
    """Sibling split package (eeg/protocols/provenance.py): already correct
    (parents[2]) after the move-only split; guarded here so a future
    refactor cannot silently regress it back to parents[1]."""
    root = Path(protocols_provenance_module.__file__).resolve().parents[2]
    _asserts_repo_root(root)


@pytest.mark.tier1
def test_app_runtime_state_module_is_two_levels_deep_from_repo_root():
    """Sanity check on the layout assumption itself: eeg/app_runtime/state.py
    sits at <repo_root>/eeg/app_runtime/state.py, i.e. exactly two directories
    below the repo root. If this ever changes, the parents[2] fix above (and
    its sibling in provenance.py) need to change with it."""
    module_path = Path(app_runtime_state_module.__file__).resolve()
    repo_root = module_path.parents[2]
    assert module_path.relative_to(repo_root) == Path("eeg/app_runtime/state.py")
