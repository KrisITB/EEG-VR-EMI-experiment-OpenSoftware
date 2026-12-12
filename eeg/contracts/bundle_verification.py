"""Path-based verification for sealed Phase 7A1 bundle publications."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .canonical_json import canonical_json_sha256, file_sha256
from .path_authority import PathAuthorityError, authorize_path
from .seals import compute_seal_digest


class BundleVerificationError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class VerifiedBundlePublication:
    run_dir: Path
    revision_dir: Path
    revision: dict
    bundle_manifest: dict
    bundle_seal: dict
    core_manifest: dict
    core_seal: dict
    artifacts: dict[str, Path]


def _absolute(path: str | Path) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def _read_json(path: Path, code: str = "source_artifact_mismatch") -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleVerificationError(code, f"Cannot read required JSON artifact: {path.name}") from exc


def _read_jsonl(path: Path) -> list[dict]:
    try:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleVerificationError(
            "source_artifact_mismatch", f"Cannot read required JSONL artifact: {path.name}"
        ) from exc


def _reject_symlink_chain(base: Path, target: Path, *, code: str) -> None:
    try:
        authorize_path(base, target)
    except PathAuthorityError as exc:
        raise BundleVerificationError(code, str(exc)) from exc


def _normalized_inventory_path(relative: object, *, code: str) -> PurePosixPath:
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise BundleVerificationError(code, "Artifact inventory path is invalid")
    pure = PurePosixPath(relative)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        raise BundleVerificationError(code, "Artifact inventory path is not normalized")
    return pure


def _verify_inventory(root: Path, inventory: dict, expected_digest: str, *, code: str) -> dict[str, Path]:
    if canonical_json_sha256(inventory) != expected_digest:
        raise BundleVerificationError("inventory_mismatch", "Artifact inventory digest mismatch")
    resolved: dict[str, Path] = {}
    root_resolved = root.resolve(strict=False)
    for item in inventory.get("artifacts", []):
        pure = _normalized_inventory_path(item.get("relative_path"), code=code)
        relative = pure.as_posix()
        if relative in resolved:
            raise BundleVerificationError("inventory_mismatch", "Artifact inventory paths are ambiguous")
        lexical = root.joinpath(*pure.parts)
        _reject_symlink_chain(root, lexical, code=code)
        path = lexical.resolve(strict=False)
        if (
            root_resolved not in path.parents
            or not path.is_file()
            or path.stat().st_size != int(item.get("byte_size", -1))
            or file_sha256(path) != item.get("byte_sha256")
        ):
            raise BundleVerificationError(code, f"Artifact does not match sealed identity: {relative}")
        resolved[relative] = path
    return resolved


def _validate_layout(
    data_root: Path,
    run_dir: Path,
    revision_dir: Path,
) -> tuple[int, str, int]:
    acquisition_root = data_root / "acquisition" / "experiment1.v1"
    try:
        authorize_path(
            acquisition_root,
            run_dir,
            forbidden_names=(".staging", ".s", ".quarantine"),
            forbidden_prefixes=(".quarantine-",),
        )
        authorize_path(
            acquisition_root,
            revision_dir,
            forbidden_names=(".staging", ".s", ".quarantine"),
            forbidden_prefixes=(".quarantine-",),
        )
    except PathAuthorityError as exc:
        raise BundleVerificationError("bundle_reference_not_found", str(exc)) from exc
    try:
        run_parts = run_dir.relative_to(data_root).parts
        revision_parts = revision_dir.relative_to(run_dir).parts
    except ValueError as exc:
        raise BundleVerificationError(
            "bundle_reference_not_found", "Bundle publication escapes the configured data root"
        ) from exc
    if (
        len(run_parts) != 6
        or run_parts[0:2] != ("acquisition", "experiment1.v1")
        or run_parts[2] not in {
            "pipeline-test", "technical-validation", "main-experiment",
            "technical-pilot", "formal",
        }
        or re.fullmatch(r"run-(\d{2})", run_parts[3]) is None
        or run_parts[4] != "attempts"
        or not run_parts[5]
        or len(revision_parts) != 2
        or revision_parts[0] != "bundle_revisions"
        or re.fullmatch(r"r([1-9]\d*)", revision_parts[1]) is None
    ):
        raise BundleVerificationError(
            "bundle_reference_not_found", "Bundle publication does not use the fixed Phase 7A1 layout"
        )
    revision_number = int(revision_parts[1][1:])
    run_number = int(run_parts[3].split("-", 1)[1])
    return revision_number, run_parts[2], run_number


def verify_bundle_publication(
    data_root: str | Path,
    run_dir: str | Path,
    revision_dir: str | Path,
    *,
    expected: dict | None = None,
    seen: set[str] | None = None,
) -> VerifiedBundlePublication:
    """Verify one fixed-layout bundle and its complete immutable authority chain."""

    data_root_path = _absolute(data_root)
    run_root = _absolute(run_dir)
    revision_root = _absolute(revision_dir)
    layout_number, purpose_slug, layout_run_number = _validate_layout(
        data_root_path, run_root, revision_root,
    )
    seal = _read_json(revision_root / "run_bundle_seal.v1.json", "seal_mismatch")
    revision = _read_json(revision_root / "bundle_revision.v1.json")
    manifest = _read_json(revision_root / "sealed_run_bundle_manifest.v1.json")
    run_id = revision.get("run_id")
    revision_id = revision.get("bundle_revision_id")
    if not isinstance(run_id, str) or run_id != run_root.name or not isinstance(revision_id, str):
        raise BundleVerificationError("bundle_reference_not_found", "Bundle revision identity is invalid")
    if (
        revision.get("schema_version") != "bundle_revision.v1"
        or manifest.get("schema_version") != "sealed_run_bundle_manifest.v1"
        or seal.get("schema_version") != "run_bundle_seal.v1"
        or seal.get("experiment_id") != "experiment1.v1"
        or seal.get("run_id") != run_id
        or manifest.get("run_id") != run_id
        or manifest.get("bundle_revision_id") != revision_id
        or int(revision.get("revision_number") or 0) != layout_number
        or int(manifest.get("revision_number") or 0) != layout_number
    ):
        raise BundleVerificationError("bundle_reference_not_found", "Bundle revision identity mismatch")
    if expected:
        for key in ("run_id", "bundle_revision_id", "bundle_seal_id", "bundle_seal_digest"):
            if expected.get(key) is not None:
                actual = {
                    "run_id": run_id,
                    "bundle_revision_id": revision_id,
                    "bundle_seal_id": seal.get("seal_id"),
                    "bundle_seal_digest": seal.get("seal_digest"),
                }[key]
                if actual != expected[key]:
                    code = "seal_mismatch" if key.startswith("bundle_seal") else "bundle_reference_not_found"
                    raise BundleVerificationError(code, f"Bundle {key} does not match the exact request")
    if revision.get("seal_id") != seal.get("seal_id"):
        raise BundleVerificationError("seal_mismatch", "Bundle revision references a different seal")
    if compute_seal_digest(seal) != seal.get("seal_digest"):
        raise BundleVerificationError("seal_mismatch", "Bundle seal digest is invalid")
    bundle_artifacts = _verify_inventory(
        run_root,
        seal.get("artifact_inventory") or {},
        str(seal.get("artifact_inventory_digest") or ""),
        code="source_artifact_mismatch",
    )
    if revision.get("parent_bundle_revision_id") != manifest.get("parent_bundle_revision_id"):
        raise BundleVerificationError("source_artifact_mismatch", "Parent bundle linkage mismatch")
    if (layout_number == 1 and revision.get("parent_bundle_revision_id") is not None) or (
        layout_number > 1 and not revision.get("parent_bundle_revision_id")
    ):
        raise BundleVerificationError("source_artifact_mismatch", "Invalid parent bundle linkage")
    checked = set(seen or ())
    if revision_id in checked:
        raise BundleVerificationError("source_artifact_mismatch", "Bundle parent linkage contains a cycle")
    checked.add(revision_id)
    if layout_number > 1:
        parent = verify_bundle_publication(
            data_root_path,
            run_root,
            run_root / "bundle_revisions" / f"r{layout_number - 1}",
            expected={
                "run_id": run_id,
                "bundle_revision_id": revision["parent_bundle_revision_id"],
            },
            seen=checked,
        )
        if int(parent.revision.get("revision_number") or 0) != layout_number - 1:
            raise BundleVerificationError("source_artifact_mismatch", "Parent revision number is not contiguous")
    core_seal_path = next(
        (path for relative, path in bundle_artifacts.items() if relative.endswith(
            "acquisition_core/acquisition_core_seal.v1.json"
        )),
        None,
    )
    if core_seal_path is None:
        raise BundleVerificationError("source_artifact_mismatch", "Bundle omits its acquisition-core seal")
    core_seal = _read_json(core_seal_path)
    if (
        compute_seal_digest(core_seal) != core_seal.get("seal_digest")
        or core_seal.get("schema_version") != "acquisition_core_seal.v1"
        or core_seal.get("experiment_id") != "experiment1.v1"
        or core_seal.get("run_id") != run_id
        or core_seal.get("seal_id") != manifest.get("acquisition_core_seal_id")
    ):
        raise BundleVerificationError("source_artifact_mismatch", "Acquisition-core seal mismatch")
    core_artifacts = _verify_inventory(
        run_root,
        core_seal.get("artifact_inventory") or {},
        str(core_seal.get("artifact_inventory_digest") or ""),
        code="source_artifact_mismatch",
    )
    core_manifest_path = next(
        (path for relative, path in core_artifacts.items() if relative.endswith(
            "acquisition_core_manifest.v1.json"
        )),
        None,
    )
    if core_manifest_path is None:
        raise BundleVerificationError(
            "source_artifact_mismatch", "Core seal omits the acquisition-core manifest"
        )
    core_manifest = _read_json(core_manifest_path)
    purpose = core_manifest.get("scientific_purpose")
    purpose_alias = {
        "FORMAL": "MAIN_EXPERIMENT",
        "TECHNICAL_PILOT": "TECHNICAL_VALIDATION",
    }.get(purpose, purpose)
    expected_slug = {
        "PIPELINE_TEST": "pipeline-test",
        "TECHNICAL_VALIDATION": (
            "technical-pilot" if purpose == "TECHNICAL_PILOT" else "technical-validation"
        ),
        "MAIN_EXPERIMENT": (
            "formal" if purpose == "FORMAL" else "main-experiment"
        ),
    }.get(purpose_alias)
    main_experiment = purpose_alias == "MAIN_EXPERIMENT"
    if (
        core_manifest.get("schema_version") != "acquisition_core_manifest.v1"
        or core_manifest.get("run_id") != run_id
        or purpose_alias not in {"PIPELINE_TEST", "TECHNICAL_VALIDATION", "MAIN_EXPERIMENT"}
        or purpose_slug != expected_slug
        or manifest.get("scientific_purpose") != purpose
        or bool(core_manifest.get("confirmatory_eligible")) != main_experiment
        or bool(core_manifest.get("formal_readiness"))
        or bool(manifest.get("confirmatory_eligible")) != main_experiment
        or bool(manifest.get("formal_readiness"))
        or manifest.get("scientific_validity") != "invalid"
        or seal.get("scientific_validity") != "invalid"
        or manifest.get("seal_status") != seal.get("seal_status")
        or list(manifest.get("required_report_markings") or [])
        != list(core_manifest.get("required_report_markings") or [])
    ):
        raise BundleVerificationError("unsupported_input_contract", "Unsupported or unsafe acquisition purpose")
    source_inventory = core_manifest.get("source_artifact_inventory") or {}
    source_artifacts = _verify_inventory(
        run_root,
        source_inventory,
        str(core_manifest.get("source_artifact_inventory_digest") or ""),
        code="source_artifact_mismatch",
    )
    attempt = core_manifest.get("attempt_state_at_seal") or {}
    allocation_ref = core_manifest.get("allocation_slot_ref")
    allocation_digest = core_manifest.get("allocation_slot_entry_digest")
    if (
        not allocation_ref
        or not allocation_digest
        or allocation_ref != f"experiment1.v1-run-{layout_run_number:02d}"
        or attempt.get("run_id") != run_id
        or int(attempt.get("run_number") or 0) != layout_run_number
        or attempt.get("allocation_slot_ref") != allocation_ref
        or attempt.get("allocation_slot_entry_digest") != allocation_digest
    ):
        raise BundleVerificationError("source_artifact_mismatch", "Allocation slot snapshot mismatch")
    allocation = attempt.get("allocation_snapshot") or {}
    if allocation:
        if (
            allocation.get("allocation_slot_ref") != allocation_ref
            or allocation.get("allocation_slot_entry_digest") != allocation_digest
        ):
            raise BundleVerificationError("source_artifact_mismatch", "Nested allocation snapshot mismatch")
        digest_input = dict(allocation)
        for key in (
            "schema_version", "allocation_slot_entry_digest", "allocation_slot_ref",
            "scientific_purpose", "consumes_formal_slot", "formal_slot_effect",
        ):
            digest_input.pop(key, None)
        if canonical_json_sha256(digest_input) != allocation_digest:
            raise BundleVerificationError("source_artifact_mismatch", "Allocation slot-entry digest is invalid")
        if allocation.get("flat_sequence") is not None:
            stimulus = _read_json(source_artifacts["stimulus_sequence.json"])
            if stimulus.get("sequence") != allocation.get("flat_sequence"):
                raise BundleVerificationError(
                    "source_artifact_mismatch", "Stimulus sequence differs from the sealed allocation slot"
                )
    purpose_snapshot = attempt.get("purpose_snapshot") or {}
    if (
        purpose_snapshot.get("schema_version") != "acquisition_purpose_snapshot.v1"
        or purpose_snapshot.get("purpose") != purpose
        or bool(purpose_snapshot.get("formal_readiness"))
        or bool(purpose_snapshot.get("confirmatory_eligible")) != main_experiment
        or list(purpose_snapshot.get("required_report_markings") or [])
        != list(core_manifest.get("required_report_markings") or [])
        or bool(attempt.get("consumes_formal_slot")) != main_experiment
        or (
            attempt.get("formal_slot_effect") not in {"reserved", "accepted", "completed"}
            if main_experiment
            else attempt.get("formal_slot_effect") not in {None, "none"}
        )
    ):
        raise BundleVerificationError("source_artifact_mismatch", "Purpose snapshot is unsafe or inconsistent")
    required = (
        "stimulus_sequence.json", "continuous_eeg.csv",
        "recording_integrity/wireless_row_index.v1.csv",
        "recording_integrity/wireless_summary.v1.json",
        "host_events/condition_events.v2.jsonl",
        "semantic_markers/evidence.v2.jsonl",
    )
    if any(name not in source_artifacts for name in required):
        raise BundleVerificationError(
            "unsupported_input_contract", "Bundle is not a complete Phase 7A1 sealed input"
        )
    semantic_rows = _read_jsonl(source_artifacts["semantic_markers/evidence.v2.jsonl"])
    retry_policy = {
        "schema_version": "semantic_frame_retry_policy.v1",
        "max_frame_attempts": 2,
        "byte_retry_allowed": False,
        "reuse_semantic_event_id": True,
    }
    if (
        {row.get("frame_type") for row in semantic_rows} != {"RUN_START", "CONDITION_ONSET", "RUN_END"}
        or sum(row.get("frame_type") == "CONDITION_ONSET" for row in semantic_rows) != 96
        or any(
            row.get("semantic_marker_protocol_version") != 2
            or row.get("retry_policy") != retry_policy
            for row in semantic_rows
        )
    ):
        raise BundleVerificationError(
            "unsupported_input_contract", "Semantic marker evidence is not the exact Phase 7A1 contract"
        )
    host_rows = _read_jsonl(source_artifacts["host_events/condition_events.v2.jsonl"])
    if len(host_rows) != 192 or any(
        row.get("schema_version") != "host_condition_event.v2" for row in host_rows
    ):
        raise BundleVerificationError(
            "unsupported_input_contract", "Host boundary evidence is not the exact Phase 7A1 contract"
        )
    artifacts = {**source_artifacts, **bundle_artifacts}
    if not any(relative.endswith("phase5_finalization.v1.json") for relative in artifacts):
        raise BundleVerificationError(
            "unsupported_input_contract", "Bundle omits required sealed Phase 5 evidence"
        )
    has_phase6b = any(
        relative.endswith("phase6b_summary.v1.json")
        or ("quest_refresh/" in relative and relative.endswith("evidence.v1.jsonl"))
        for relative in artifacts
    )
    has_screenshot = any(
        "screenshot" in Path(relative).name.lower() or Path(relative).suffix.lower() == ".png"
        for relative in artifacts
    )
    incomplete_diagnostic = bool(
        manifest.get("seal_status") == "sealed_incomplete"
        and seal.get("seal_status") == "sealed_incomplete"
        and manifest.get("scientific_validity") == "invalid"
        and seal.get("scientific_validity") == "invalid"
        and purpose_alias in {"PIPELINE_TEST", "TECHNICAL_VALIDATION"}
        and list(manifest.get("required_report_markings") or [])
    )
    if (not has_phase6b or not has_screenshot) and not incomplete_diagnostic:
        raise BundleVerificationError(
            "unsupported_input_contract",
            "Bundle omits required sealed Phase 6B or screenshot evidence",
        )
    sd_status = str(manifest.get("sd_status") or "")
    has_sd = any("/evidence/sd-" in "/" + relative for relative in artifacts)
    has_phase4b = any(relative.endswith("phase4b_finalization.v1.json") for relative in artifacts)
    if sd_status == "finalized_without_sd":
        if has_sd:
            raise BundleVerificationError(
                "source_artifact_mismatch", "Finalized-without-SD bundle unexpectedly contains SD evidence"
            )
    elif not (has_sd and has_phase4b):
        raise BundleVerificationError(
            "unsupported_input_contract", "Bundle omits required sealed SD or Phase 4B evidence"
        )
    return VerifiedBundlePublication(
        run_root, revision_root, revision, manifest, seal,
        core_manifest, core_seal, artifacts,
    )
