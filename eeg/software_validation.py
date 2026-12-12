"""Simple, fail-closed software-validation record reader.

Historical capsule readers remain in :mod:`eeg.release_validation`; new
readiness decisions use only ``software_validation/validation.json``.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path


SCHEMA_VERSION = "experiment1_software_validation.v1"
REQUIRED_FIELDS = {
    "schema_version", "validation_id", "tested_commit", "date", "environment",
    "test_groups", "changed_path_assessment", "known_limitations",
    "hardware_status", "impedance_method_status", "phantom_policy_status",
    "main_status", "analysis_lock_status", "reviewer",
}


class SoftwareValidationError(ValueError):
    pass


def load_software_validation(path: str | Path) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SoftwareValidationError("software validation record is unreadable") from exc
    if not isinstance(value, dict) or set(value) != REQUIRED_FIELDS:
        raise SoftwareValidationError("software validation record fields are invalid")
    if value.get("schema_version") != SCHEMA_VERSION:
        raise SoftwareValidationError("software validation schema is unsupported")
    if not re.fullmatch(r"validation_[0-9]{8}_[0-9]{3}", str(value.get("validation_id") or "")):
        raise SoftwareValidationError("software validation ID is invalid")
    commit = str(value.get("tested_commit") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise SoftwareValidationError("tested commit is invalid")
    groups = value.get("test_groups")
    if not isinstance(groups, list) or not groups:
        raise SoftwareValidationError("software validation test groups are missing")
    for row in groups:
        if (
            not isinstance(row, dict)
            or not {"group", "status", "passed", "failed", "skipped"} <= set(row)
            or row["status"] not in {"pass", "fail", "skip"}
            or any(not isinstance(row[key], int) or row[key] < 0 for key in ("passed", "failed", "skipped"))
            or (row["status"] == "pass" and row["failed"] != 0)
        ):
            raise SoftwareValidationError("software validation test-group result is invalid")
    for field in ("known_limitations", "environment"):
        if not isinstance(value.get(field), (list, dict)):
            raise SoftwareValidationError(f"{field} is invalid")
    expected_states = {
        "hardware_status": "hardware_revalidation_required",
        "main_status": "blocked",
        "analysis_lock_status": "locked_unless_current_study_phase_independently_allows_analysis",
    }
    if any(value.get(key) != expected for key, expected in expected_states.items()):
        raise SoftwareValidationError("software validation safety state is invalid")
    return value


def _git(repository: Path, *args: str) -> str | None:
    try:
        return subprocess.run(
            ["git", *args], cwd=repository, check=True, capture_output=True,
            text=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def validation_only_successor(repository: Path, tested_commit: str, current_commit: str) -> bool:
    if tested_commit == current_commit:
        return True
    parent = _git(repository, "rev-parse", f"{current_commit}^")
    if parent != tested_commit:
        return False
    changed = (_git(repository, "diff", "--name-only", tested_commit, current_commit) or "").splitlines()
    return bool(changed) and set(changed) <= {
        "software_validation/validation.json",
        "software_validation/validation_report.md",
    }


def assess_software_validation(record_path: str | Path, repository_root: str | Path) -> dict:
    repository = Path(repository_root).resolve(strict=False)
    reasons = []
    try:
        record = load_software_validation(record_path)
    except SoftwareValidationError as exc:
        return {"record": None, "software_validation_valid": False, "reasons": [str(exc)]}
    current = _git(repository, "rev-parse", "HEAD")
    tracked = _git(repository, "status", "--porcelain", "--untracked-files=no")
    staged = _git(repository, "diff", "--cached", "--name-only")
    if not current or not validation_only_successor(repository, record["tested_commit"], current):
        reasons.append("tested code does not match the software validation record")
    if tracked is None or tracked:
        reasons.append("tracked or staged changes are present")
    if staged is None or staged:
        reasons.append("staged changes are present")
    if any(row["status"] != "pass" or row["failed"] for row in record["test_groups"]):
        reasons.append("required software tests did not all pass")
    return {
        "record": record,
        "software_validation_valid": not reasons,
        "current_commit": current or "not_available",
        "tracked_worktree_clean": tracked == "",
        "staged_clean": staged == "",
        "reasons": reasons,
    }


__all__ = [
    "SCHEMA_VERSION", "SoftwareValidationError", "assess_software_validation",
    "load_software_validation", "validation_only_successor",
]
