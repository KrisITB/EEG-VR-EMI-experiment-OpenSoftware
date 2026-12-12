from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from eeg.research_export.source_archive import (
    build_safe_source_archive,
    verify_source_archive_commit_relationship,
)


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.mark.tier1
def test_source_archive_binds_exact_generation_commit_and_certification_ancestry(tmp_path: Path):
    repository = tmp_path / "repository"
    source = repository / "eeg" / "research_export" / "exporter.py"
    source.parent.mkdir(parents=True)
    source.write_text("VERSION = 1\n", encoding="utf-8")
    (repository / "requirements.txt").write_text("h5py\n", encoding="utf-8")
    _git(repository, "init")
    _git(repository, "config", "user.email", "fixture@example.invalid")
    _git(repository, "config", "user.name", "Fixture")
    _git(repository, "add", "--", "eeg/research_export/exporter.py", "requirements.txt")
    _git(repository, "commit", "-m", "test: certify software readiness for hardware validation")
    certification = _git(repository, "rev-parse", "HEAD")
    source.write_text("VERSION = 2\n", encoding="utf-8")
    _git(repository, "add", "--", "eeg/research_export/exporter.py")
    _git(repository, "commit", "-m", "docs: clarify independent research data interoperability")
    generation = _git(repository, "rev-parse", "HEAD")

    inventory = build_safe_source_archive(tmp_path / "staging", repository)
    relationship = verify_source_archive_commit_relationship(inventory, repository)
    assert inventory["package_generation_commit"] == generation
    assert inventory["software_certification_commit"] == certification
    assert inventory["source_bytes_copied_from_declared_git_commit"] is True
    assert relationship["certification_is_ancestor_of_generation"] is True
    assert (tmp_path / "staging" / "code" / "eeg" / "research_export" / "exporter.py").read_text(encoding="utf-8") == "VERSION = 2\n"

    source.write_text("VERSION = 3\n", encoding="utf-8")
    with pytest.raises(ValueError, match="clean allowlisted source tree"):
        build_safe_source_archive(tmp_path / "dirty-staging", repository)
