"""Allowlisted source/environment package with protected-material exclusion."""

from __future__ import annotations

import subprocess
from pathlib import Path

from eeg.contracts.canonical_json import file_sha256

from .storage import write_json


PROTECTED_BASENAME = "preregistration_experiment1_revision_log.md"
DIRECTORIES = ("eeg", "emulators", "vr", "experiment_manifests")
FILES = ("requirements.txt", "pytest.ini", "package.json", "package-lock.json")
DOCS = (
    "docs/PHASE7B_SCIENTIFIC_METHOD.md",
    "docs/REPORT_METHODS.md",
    "docs/STUDY_PHASES_AND_DATA_FIREWALL.md",
    "docs/RESEARCH_DATA_EXPORT.md",
    "docs/RESEARCH_DATA_INDEPENDENT_USE_MATRIX.md",
    "docs/SOFTWARE_READINESS_FOR_HARDWARE_VALIDATION.md",
    "docs/HARDWARE_VALIDATION_RUNBOOK.md",
)
CERTIFICATION_SUBJECT = "test: certify software readiness for hardware validation"


def _git(repository_root: Path, *arguments: str, text: bool = True) -> str | bytes:
    result = subprocess.run(
        ["git", *arguments],
        cwd=repository_root,
        check=True,
        capture_output=True,
        text=text,
    )
    return result.stdout


def _source_paths_at_commit(repository_root: Path, commit: str) -> list[str]:
    output = _git(
        repository_root,
        "ls-tree",
        "-r",
        "--name-only",
        "-z",
        commit,
        "--",
        *DIRECTORIES,
        *FILES,
        *DOCS,
        text=False,
    )
    return sorted(item.decode("utf-8") for item in output.split(b"\0") if item)


def _require_clean_allowlisted_source(repository_root: Path) -> None:
    status = _git(
        repository_root,
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--",
        *DIRECTORIES,
        *FILES,
        *DOCS,
    ).strip()
    if status:
        raise ValueError("Safe source archive requires a clean allowlisted source tree")


def verify_source_archive_commit_relationship(inventory: dict, repository_root: Path) -> dict:
    """Verify archive bytes against the declared commit and certification ancestry."""
    generation = str(inventory.get("package_generation_commit") or inventory.get("git_commit") or "")
    certification = str(inventory.get("software_certification_commit") or "")
    if not generation or not certification:
        raise ValueError("Source archive commit relationship is incomplete")
    _git(repository_root, "cat-file", "-e", f"{generation}^{{commit}}")
    _git(repository_root, "cat-file", "-e", f"{certification}^{{commit}}")
    subprocess.run(
        ["git", "merge-base", "--is-ancestor", certification, generation],
        cwd=repository_root,
        check=True,
        capture_output=True,
    )
    for item in inventory.get("files") or []:
        relative = str(item["relative_path"])
        if Path(relative).name == PROTECTED_BASENAME:
            raise ValueError("Protected material cannot appear in a safe source archive")
        committed = _git(repository_root, "show", f"{generation}:{relative}", text=False)
        expected = item.get("sha256")
        from hashlib import sha256
        observed = "sha256:" + sha256(committed).hexdigest()
        if observed != expected:
            raise ValueError(f"Source archive file does not match generation commit: {relative}")
    return {
        "status": "verified",
        "package_generation_commit": generation,
        "software_certification_commit": certification,
        "certification_is_ancestor_of_generation": True,
        "file_count": len(inventory.get("files") or []),
    }


def build_safe_source_archive(staging: Path, repository_root: Path) -> dict:
    destination = staging / "code"
    copied = []
    try:
        commit = str(_git(repository_root, "rev-parse", "HEAD")).strip()
        subject = str(_git(repository_root, "log", "-1", "--format=%s", commit)).strip()
        certification = str(_git(repository_root, "log", "-1", "--format=%H", "--fixed-strings", f"--grep={CERTIFICATION_SUBJECT}")).strip()
        if not certification:
            raise ValueError("Software certification commit was not found")
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", certification, commit],
            cwd=repository_root,
            check=True,
            capture_output=True,
        )
        _require_clean_allowlisted_source(repository_root)
        candidates = _source_paths_at_commit(repository_root, commit)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError("Safe source archive requires an available, certified Git source tree") from exc
    for relative_text in candidates:
        relative = Path(relative_text)
        if relative.name == PROTECTED_BASENAME or "__pycache__" in relative.parts:
            continue
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_git(repository_root, "show", f"{commit}:{relative.as_posix()}", text=False))
        copied.append({"relative_path": relative.as_posix(), "byte_size": target.stat().st_size, "sha256": file_sha256(target)})
    manifest = {
        "schema_version": "research_export_source_archive.v1",
        "git_commit": commit,
        "package_generation_commit": commit,
        "package_generation_commit_subject": subject,
        "software_certification_commit": certification,
        "software_certification_commit_subject": CERTIFICATION_SUBJECT,
        "certification_is_ancestor_of_generation": True,
        "source_bytes_copied_from_declared_git_commit": True,
        "allowlisted_source_tree_clean": True,
        "allowlist_policy_id": "experiment1_safe_reproduction_source_allowlist.v1",
        "files": copied,
        "protected_material_excluded": True,
        "blind_repository_archive_used": False,
    }
    write_json(destination / "source_archive_inventory.v1.json", manifest)
    verify_source_archive_commit_relationship(manifest, repository_root)
    return manifest
