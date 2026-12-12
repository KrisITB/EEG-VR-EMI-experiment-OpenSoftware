"""Stable Phase 7B engine and dependency provenance."""

from __future__ import annotations

import hashlib
import importlib.metadata
import platform
import subprocess
from pathlib import Path

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.canonical_json import file_sha256


DEPENDENCIES = ("numpy", "scipy", "pandas", "patsy", "statsmodels", "brainflow")
REQUIRED_IDENTITIES = {"statsmodels": "0.14.6", "brainflow": "5.22.2"}
SCIENTIFIC_DEPENDENCIES = ("numpy", "scipy", "pandas", "statsmodels", "mne")
SCIENTIFIC_REQUIRED_IDENTITIES = {
    "numpy": "2.4.6",
    "scipy": "1.18.0",
    "pandas": "3.0.3",
    "statsmodels": "0.14.6",
    "mne": "1.12.1",
}
SCIENTIFIC_PYTHON_IDENTITY = "3.13.7"


def dependency_snapshot() -> dict:
    packages = {name: importlib.metadata.version(name) for name in DEPENDENCIES}
    mismatches = {name: {"required": required, "installed": packages.get(name)} for name, required in REQUIRED_IDENTITIES.items() if packages.get(name) != required}
    if mismatches:
        raise RuntimeError(f"Phase 7B dependency identity mismatch: {mismatches}")
    value = {
        "schema_version": "phase7b_dependency_snapshot.v1",
        "python": platform.python_version(),
        "packages": packages,
        "required_identities": REQUIRED_IDENTITIES,
    }
    value["dependency_snapshot_digest"] = canonical_json_sha256(value)
    return value


def scientific_dependency_snapshot() -> dict:
    packages = {
        name: importlib.metadata.version(name)
        for name in SCIENTIFIC_DEPENDENCIES
    }
    mismatches = {
        name: {"required": required, "installed": packages.get(name)}
        for name, required in SCIENTIFIC_REQUIRED_IDENTITIES.items()
        if packages.get(name) != required
    }
    if mismatches:
        raise RuntimeError(
            f"Experiment 1 scientific dependency identity mismatch: {mismatches}"
        )
    if platform.python_version() != SCIENTIFIC_PYTHON_IDENTITY:
        raise RuntimeError(
            "Experiment 1 scientific Python identity mismatch: "
            f"required {SCIENTIFIC_PYTHON_IDENTITY}, "
            f"installed {platform.python_version()}"
        )
    value = {
        "schema_version": "experiment1_scientific_dependency_snapshot.v1",
        "python": platform.python_version(),
        "required_python": SCIENTIFIC_PYTHON_IDENTITY,
        "packages": packages,
        "required_identities": SCIENTIFIC_REQUIRED_IDENTITIES,
    }
    value["dependency_snapshot_digest"] = canonical_json_sha256(value)
    return value


def scientific_dependency_lock_provenance() -> dict:
    root = Path(__file__).resolve().parents[2]
    paths = [
        root / "requirements.txt",
        root
        / "experiment_manifests"
        / "experiment1_scientific_analysis_dependencies.v1.json",
    ]
    value = {
        "schema_version": (
            "experiment1_scientific_dependency_lock_provenance.v1"
        ),
        "files": [
            {
                "relative_path": path.relative_to(root).as_posix(),
                "byte_sha256": file_sha256(path),
            }
            for path in paths
        ],
    }
    value["dependency_lock_digest"] = canonical_json_sha256(value)
    return value


def engine_source_digest() -> str:
    package = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(package.glob("*.py")):
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def source_archive_provenance() -> dict:
    package = Path(__file__).resolve().parent
    files = [
        {"relative_path": path.name, "byte_sha256": file_sha256(path), "byte_size": path.stat().st_size}
        for path in sorted(package.glob("*.py"))
    ]
    value = {"schema_version": "phase7b_source_archive.v1", "files": files}
    value["source_archive_digest"] = canonical_json_sha256(value)
    return value


def dependency_lock_provenance() -> dict:
    root = Path(__file__).resolve().parents[2]
    paths = [
        root / "requirements.txt",
        root
        / "experiment_manifests"
        / "experiment1_run_feature_dependencies.v3.json",
    ]
    value = {
        "schema_version": "phase7b_dependency_lock_provenance.v1",
        "files": [{"relative_path": path.relative_to(root).as_posix(), "byte_sha256": file_sha256(path)} for path in paths],
    }
    value["dependency_lock_digest"] = canonical_json_sha256(value)
    return value


def schema_provenance() -> dict:
    root = Path(__file__).resolve().parents[2]
    schema_root = root / "experiment_manifests" / "schemas" / "phase7b"
    paths = [
        *sorted(schema_root.glob("*.schema.json")),
        root
        / "experiment_manifests"
        / "schemas"
        / "research_provenance"
        / "experiment1_run_level_analysis_manifest.v2.schema.json",
    ]
    value = {
        "schema_version": "experiment1_analysis_schema_provenance.v2",
        "files": [{"relative_path": path.relative_to(root).as_posix(), "byte_sha256": file_sha256(path)} for path in paths],
    }
    value["schema_set_digest"] = canonical_json_sha256(value)
    return value


def git_provenance(worktree: str | Path | None = None) -> dict:
    root = Path(worktree or Path(__file__).resolve().parents[2])

    def run(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=root, text=True, capture_output=True, check=True,
        ).stdout.strip()

    try:
        commit = run("rev-parse", "HEAD")
        describe = run("describe", "--always", "--dirty")
        dirty_paths = [line[3:] for line in run("status", "--porcelain", "--untracked-files=no").splitlines() if line]
    except (OSError, subprocess.CalledProcessError):
        commit, describe, dirty_paths = "unavailable", "unavailable", []
    value = {
        "schema_version": "phase7b_git_provenance.v1",
        "commit": commit,
        "describe": describe,
        "tracked_worktree_dirty": bool(dirty_paths),
        "tracked_dirty_paths": sorted(dirty_paths),
        "engine_source_digest": engine_source_digest(),
        "source_archive": source_archive_provenance(),
        "dependency_lock": dependency_lock_provenance(),
        "schemas": schema_provenance(),
    }
    value["provenance_digest"] = canonical_json_sha256(value)
    return value
