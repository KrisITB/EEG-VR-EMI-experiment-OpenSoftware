"""Single research-export service shared by library, CLI, API, and UI."""

from __future__ import annotations

import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from eeg import main_test_mode
from eeg.contracts.registry_lock import registry_write_lock

from .authority import verify_export_sources
from .contracts import (
    MANIFEST_SCHEMA, RELEASE_METADATA_SCHEMA, SOURCE_MAP_SCHEMA,
    SYNTHETIC_WARNING, ExportProfile, EvidenceClass, ProgressCallback,
    ResearchExportConfig, ResearchExportError, ResearchExportRequest,
    ResearchExportResult,
)
from .independent_use import CROSS_ENGINE_REPLICATION_GOAL, INTEROPERABILITY_GOAL
from .storage import (
    VERIFICATION_NAME, atomic_publish, utc_now, validate_workspace,
    verify_export_publication, write_json, write_ordinary_inventory, write_text,
)


def _emit(progress: ProgressCallback | None, stage: str, **details) -> None:
    if progress:
        progress({"schema_version": "research_export_progress.v1", "stage": stage, **details})


def estimate_export_size(request: ResearchExportRequest, verified_sources: list[dict]) -> dict:
    source_bytes = sum(item["byte_size"] for item in verified_sources)
    factor = {
        ExportProfile.ANALYSIS_READY: 0.12,
        ExportProfile.SYNTHETIC_VALIDATION: 0.25,
        ExportProfile.FULL_REPRODUCTION: 1.10,
        ExportProfile.TECHNICAL_VALIDATION_QC: 1.10,
    }[request.profile]
    final = max(1024 * 1024, int(source_bytes * factor))
    return {
        "schema_version": "research_export_size_estimate.v1",
        "source_bytes": source_bytes,
        "estimated_final_output_bytes": final,
        "estimated_staging_output_bytes": final,
        "estimated_archive_overhead_bytes": final if request.archive_part_threshold_bytes else 0,
    }


def host_free_disk_bytes(path: Path) -> int:
    """Return the production host's current free bytes for an export target."""

    return int(shutil.disk_usage(path).free)


def available_export_bytes(config: ResearchExportConfig, output: Path) -> int:
    """Resolve capacity through the injected boundary, failing closed."""

    provider = config.disk_capacity_provider or host_free_disk_bytes
    try:
        free = int(provider(output))
    except (OSError, TypeError, ValueError) as exc:
        raise ResearchExportError(
            "disk_capacity_unavailable",
            "Research export disk capacity could not be determined",
        ) from exc
    if free < 0:
        raise ResearchExportError(
            "disk_capacity_invalid",
            "Research export disk capacity cannot be negative",
        )
    return free


def _allocate_export_id(output: Path) -> str:
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    packages = output / "packages"
    packages.mkdir(parents=True, exist_ok=True)
    lock_target = output / ".export-allocation"
    with registry_write_lock(lock_target):
        used = {
            int(path.name.rsplit("_", 1)[-1])
            for path in packages.glob(f"export_{today}_[0-9][0-9][0-9]")
            if path.name.rsplit("_", 1)[-1].isdigit()
        }
        number = next(value for value in range(1, 1000) if value not in used)
        return f"export_{today}_{number:03d}"


def _base_payload(staging: Path, export_id: str, request: ResearchExportRequest, verified: list[dict], estimate: dict) -> None:
    warning = SYNTHETIC_WARNING if request.evidence_class is EvidenceClass.PIPELINE_TEST_SYNTHETIC else ""
    readme = ["# Experiment 1 research-data release", ""]
    # Main test mode (pm160): labelled from the sources' data folder, a stamped source
    # record, or a test-mode server; nothing changes for real data in real mode.
    test_mode_label = main_test_mode.stamp(
        {},
        data_root=next((item.get("root") for item in verified if item.get("root")), None),
        sources=[item.get("manifest") for item in verified],
    )
    readme.extend(main_test_mode.banner_lines(test_mode_label))
    if warning:
        readme.extend([warning, ""])
    readme.extend([
        f"Evidence class: `{request.evidence_class.value}`", f"Export profile: `{request.profile.value}`", "",
        "This package serializes and organizes values from explicit upstream sources.",
        "The exporter does not perform preprocessing, spectral analysis, aggregation, model fitting, or inference.", "",
    ])
    write_text(staging / "README.md", "\n".join(readme))
    status_lines = ["# Release status", ""]
    if warning:
        status_lines.extend([warning, ""])
    status_lines.extend(["validation_ready: yes", "public_release_ready: no", "release_metadata_status: investigator_required", "privacy_review_status: investigator_required", "license_status: investigator_required", "raw_human_data_release_decision: investigator_required", "native_spss_execution_required: no", "native_matlab_execution_required: no", ""])
    write_text(staging / "RELEASE_STATUS.md", "\n".join(status_lines))
    authority = {
        "schema_version": SOURCE_MAP_SCHEMA,
        "evidence_class": request.evidence_class.value,
        "synthetic_warning": warning or None,
        "sources": [
            {
                "source_kind": item["source_kind"],
                "source_id": item["publication_id"],
                "scientific_purpose": item["scientific_purpose"],
                "provenance_model": item.get("provenance_model", "ordinary_explicit_sources"),
                "explicit_ids": item.get("explicit_ids"),
                "artifact_count": item["artifact_count"],
                "byte_size": item["byte_size"],
            }
            for item in verified
        ],
    }
    manifest = {
        "schema_version": MANIFEST_SCHEMA, "export_id": export_id,
        "provenance_model": "ordinary_explicit_sources_and_external_file_inventory",
        "evidence_class": request.evidence_class.value, "profile": request.profile.value,
        "selected_formats": sorted(set(request.formats)), "synthetic_warning": warning or None,
        "validation_status": "validation_ready", "public_release_ready": False,
        "release_metadata_status": request.release_metadata_status,
        "privacy_review_status": request.privacy_review_status, "license_status": request.license_status,
        "raw_human_data_release_decision": "investigator_required",
        "interoperability_goal": INTEROPERABILITY_GOAL,
        "cross_engine_replication_goal": CROSS_ENGINE_REPLICATION_GOAL,
        "native_spss_execution_required": False,
        "native_matlab_execution_required": False,
        "software_neutral_structural_verification": "passed_during_package_assembly",
        "size_estimate": estimate,
        **test_mode_label,
    }
    metadata = {
        "schema_version": RELEASE_METADATA_SCHEMA, "status": "investigator_required",
        "title": "", "authors": [], "orcids": [], "ethics_identifier": "", "consent_terms": "",
        "license": "", "doi": "", "osf_project_url": "", "contact": "",
        "synthetic_warning": warning or None,
    }
    write_json(staging / "release_manifest.v1.json", manifest)
    write_json(staging / "source_authority.v1.json", authority)
    write_json(staging / "release_metadata.template.json", metadata)


def create_research_export(request: ResearchExportRequest, config: ResearchExportConfig, *, progress: ProgressCallback | None = None) -> ResearchExportResult:
    request.validate()
    _emit(progress, "source_authority_verification")
    verified = verify_export_sources(request.sources, config.source_data_root)
    estimate = estimate_export_size(request, verified)
    output = validate_workspace(config.output_root, config.source_data_root, config.production_data_root)
    free = available_export_bytes(config, output)
    required = estimate["estimated_final_output_bytes"] + estimate["estimated_staging_output_bytes"] + estimate["estimated_archive_overhead_bytes"] + config.safety_reserve_bytes
    if free < required:
        raise ResearchExportError("insufficient_disk_space", "Research export disk reserve is insufficient", details={"free_bytes": free, "required_free_bytes": required, **estimate})
    export_id = _allocate_export_id(output)
    destination = output / "packages" / export_id / "experiment1_release"
    staging_parent = output / ".staging"
    staging = staging_parent / f"{export_id}-{uuid.uuid4().hex}" / "experiment1_release"
    try:
        staging.mkdir(parents=True, exist_ok=False)
        _emit(progress, "package_assembly")
        _base_payload(staging, export_id, request, verified, estimate)
        # Rich format projection is a separate serializer module.  Keeping this
        # hook here preserves one service boundary for every transport.
        from .serializers import assemble_interoperable_payload
        assemble_interoperable_payload(staging, request, verified, config)
        _emit(progress, "file_inventory")
        write_ordinary_inventory(staging, export_id)
        atomic_publish(staging.parent, destination.parent)
        publication = verify_export_publication(destination, export_id)
        verification = {
            "schema_version": "research_export_verification.v1", "export_id": export_id,
            "verification_status": "verified", "verified_at": utc_now(),
            "artifact_count": len(publication["inventory"]["artifacts"]),
            "scientific_calculations_performed": False,
            "tested_file_inventory": "file_inventory.json",
        }
        write_json(destination / VERIFICATION_NAME, verification)
    except Exception:
        if staging.parent.exists():
            shutil.rmtree(staging.parent, ignore_errors=True)
        raise
    _emit(progress, "complete", export_id=export_id, outcome="newly_created")
    return ResearchExportResult(export_id, str(destination), "newly_created", request.evidence_class.value, request.profile.value, "verified")


def list_research_exports(output_root: str | Path) -> list[dict]:
    packages = Path(output_root) / "packages"
    if not packages.is_dir():
        return []
    values = []
    for root in sorted(packages.glob("*/experiment1_release")):
        try:
            verified = verify_export_publication(root)
        except ResearchExportError as exc:
            values.append({"path": str(root), "verification_status": "failed", "reason_code": exc.code})
        else:
            manifest = verified["manifest"]
            values.append({"export_id": manifest["export_id"], "path": str(root), "profile": manifest["profile"], "evidence_class": manifest["evidence_class"], "verification_status": "verified", "provenance_model": manifest.get("provenance_model", "ordinary_explicit_sources_and_external_file_inventory")})
    return values


def inspect_research_export(path: str | Path) -> dict:
    verified = verify_export_publication(path)
    return {"manifest": verified["manifest"], "source_authority": verified["authority"], "file_inventory": verified["inventory"], "verification_status": "verified"}
