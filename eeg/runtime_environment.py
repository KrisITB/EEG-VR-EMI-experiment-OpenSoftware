"""Fail-closed verification for the Experiment 1 Python runtime contract."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import platform
from collections.abc import Callable, Mapping
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


RUNTIME_MANIFEST = Path(
    "experiment_manifests/experiment1_python_runtime.v1.json"
)
PYTHON_AUTHORITY = Path(".python-version")


class RuntimeContractError(RuntimeError):
    """The declared or installed runtime does not match repository authority."""


def file_sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def manifest_digest(value: Mapping[str, object]) -> str:
    payload = dict(value)
    payload.pop("manifest_digest", None)
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def expected_python(root: Path) -> str:
    path = root / PYTHON_AUTHORITY
    value = path.read_text(encoding="utf-8").strip()
    if not value or "\n" in value:
        raise RuntimeContractError(f"Invalid Python authority: {path}")
    return value


def direct_requirements(path: Path) -> dict[str, str]:
    requirements: dict[str, str] = {}
    for line_number, raw in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        requirement = Requirement(text)
        specifiers = list(requirement.specifier)
        if (
            requirement.url is not None
            or requirement.marker is not None
            or len(specifiers) != 1
            or specifiers[0].operator != "=="
            or specifiers[0].version.endswith(".*")
        ):
            raise RuntimeContractError(
                f"Direct dependency is not exactly pinned at {path}:{line_number}: "
                f"{text}"
            )
        name = canonicalize_name(requirement.name)
        if name in requirements:
            raise RuntimeContractError(f"Duplicate direct dependency: {name}")
        requirements[name] = specifiers[0].version
    if not requirements:
        raise RuntimeContractError(f"No direct dependencies found in {path}")
    return requirements


def hashed_lock_requirements(path: Path) -> dict[str, str]:
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw and not raw[0].isspace() and not raw.startswith("#"):
            if current is not None:
                blocks.append(current)
            current = [raw]
        elif current is not None:
            current.append(raw)
    if current is not None:
        blocks.append(current)

    requirements: dict[str, str] = {}
    for block in blocks:
        declaration = block[0].removesuffix("\\").strip()
        requirement = Requirement(declaration)
        specifiers = list(requirement.specifier)
        if len(specifiers) != 1 or specifiers[0].operator != "==":
            raise RuntimeContractError(
                f"Lock dependency is not exactly pinned in {path}: {declaration}"
            )
        if not any("--hash=sha256:" in line for line in block):
            raise RuntimeContractError(
                f"Lock dependency has no SHA-256 hash in {path}: {declaration}"
            )
        name = canonicalize_name(requirement.name)
        requirements[name] = specifiers[0].version
    if not requirements:
        raise RuntimeContractError(f"No locked dependencies found in {path}")
    return requirements


def _load_manifest(root: Path) -> dict:
    path = root / RUNTIME_MANIFEST
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("schema_version") != "experiment1_python_runtime.v1":
        raise RuntimeContractError(f"Unsupported runtime manifest schema: {path}")
    if value.get("status") != "t023_verified_runtime_candidate":
        raise RuntimeContractError(
            f"Runtime manifest does not have required T-023 candidate status: {path}"
        )
    if value.get("manifest_digest") != manifest_digest(value):
        raise RuntimeContractError(f"Runtime manifest digest mismatch: {path}")
    return value


def verify_repository(root: str | Path) -> dict:
    repository = Path(root).resolve()
    manifest = _load_manifest(repository)
    required_python = expected_python(repository)
    declared_python = manifest.get("python") or {}
    if declared_python != {
        "implementation": "CPython",
        "version": required_python,
    }:
        raise RuntimeContractError(
            "Runtime manifest Python identity disagrees with .python-version"
        )

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        raise RuntimeContractError("Runtime manifest artifacts are missing")
    for name, record in artifacts.items():
        if not isinstance(record, dict) or not isinstance(record.get("path"), str):
            raise RuntimeContractError(f"Malformed runtime artifact: {name}")
        path = repository / record["path"]
        observed = file_sha256(path)
        if record.get("sha256") != observed:
            raise RuntimeContractError(
                f"Runtime artifact digest mismatch for {record['path']}: "
                f"declared {record.get('sha256')}, observed {observed}"
            )

    direct = direct_requirements(repository / "requirements.txt")
    locked = hashed_lock_requirements(repository / "requirements.lock.txt")
    declared_direct = manifest.get("direct_dependencies")
    if declared_direct != direct:
        raise RuntimeContractError(
            "Runtime manifest direct dependencies disagree with requirements.txt"
        )
    missing_or_changed = {
        name: {"direct": version, "locked": locked.get(name)}
        for name, version in direct.items()
        if locked.get(name) != version
    }
    if missing_or_changed:
        raise RuntimeContractError(
            f"Direct requirements disagree with core lock: {missing_or_changed}"
        )

    for direct_path, lock_path in (
        ("requirements-pdf.txt", "requirements-pdf.lock.txt"),
        ("requirements-tooling.txt", "requirements-tooling.lock.txt"),
    ):
        group_direct = direct_requirements(repository / direct_path)
        group_locked = hashed_lock_requirements(repository / lock_path)
        group_mismatches = {
            name: {"direct": version, "locked": group_locked.get(name)}
            for name, version in group_direct.items()
            if group_locked.get(name) != version
        }
        if group_mismatches:
            raise RuntimeContractError(
                f"{direct_path} disagrees with {lock_path}: {group_mismatches}"
            )

    scientific_path = repository / (
        "experiment_manifests/"
        "experiment1_scientific_analysis_dependencies.v1.json"
    )
    scientific = json.loads(scientific_path.read_text(encoding="utf-8"))
    if scientific.get("python") != required_python:
        raise RuntimeContractError(
            "Scientific Python authority disagrees with .python-version"
        )
    scientific_mismatches = {
        canonicalize_name(name): {
            "scientific": version,
            "direct": direct.get(canonicalize_name(name)),
        }
        for name, version in (scientific.get("packages") or {}).items()
        if direct.get(canonicalize_name(name)) != version
    }
    if scientific_mismatches:
        raise RuntimeContractError(
            f"Scientific dependency authority drift: {scientific_mismatches}"
        )

    return {
        "schema_version": "experiment1_python_runtime_verification.v1",
        "repository_status": "pass",
        "required_python": required_python,
        "direct_dependencies": direct,
        "core_lock_dependencies": len(locked),
        "runtime_manifest_digest": manifest["manifest_digest"],
    }


def verify_installed_runtime(
    root: str | Path,
    *,
    python_version: str | None = None,
    implementation: str | None = None,
    installed_version: Callable[[str], str] = importlib.metadata.version,
) -> dict:
    repository_result = verify_repository(root)
    required_python = repository_result["required_python"]
    observed_python = python_version or platform.python_version()
    observed_implementation = implementation or platform.python_implementation()
    if observed_implementation != "CPython" or observed_python != required_python:
        raise RuntimeContractError(
            "Python runtime identity mismatch: "
            f"required CPython {required_python}, observed "
            f"{observed_implementation} {observed_python}"
        )

    direct_mismatches = {}
    for name, required in repository_result["direct_dependencies"].items():
        try:
            installed = installed_version(name)
        except importlib.metadata.PackageNotFoundError:
            installed = None
        if installed != required:
            direct_mismatches[name] = {
                "required": required,
                "installed": installed,
            }
    if direct_mismatches:
        raise RuntimeContractError(
            "Installed direct dependency identity mismatch: "
            f"{direct_mismatches}"
        )

    repository = Path(root).resolve()
    locked = hashed_lock_requirements(repository / "requirements.lock.txt")
    direct_names = repository_result["direct_dependencies"].keys()
    locked_mismatches = {}
    for name, required in locked.items():
        if name in direct_names:
            continue
        try:
            installed = installed_version(name)
        except importlib.metadata.PackageNotFoundError:
            installed = None
        if installed != required:
            locked_mismatches[name] = {
                "required": required,
                "installed": installed,
            }
    if locked_mismatches:
        raise RuntimeContractError(
            "Installed locked dependency identity mismatch: "
            f"{locked_mismatches}"
        )

    return {
        **repository_result,
        "installed_status": "pass",
        "installed_lock_dependencies": len(locked),
        "unrelated_installed_distributions_allowed": True,
        "implementation": observed_implementation,
        "python": observed_python,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument(
        "--repository-only",
        action="store_true",
        help="verify declarations and digests without installed packages",
    )
    args = parser.parse_args(argv)
    try:
        result = (
            verify_repository(args.root)
            if args.repository_only
            else verify_installed_runtime(args.root)
        )
    except (OSError, ValueError, RuntimeContractError) as exc:
        print(f"RUNTIME_CONTRACT_ERROR: {exc}")
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
