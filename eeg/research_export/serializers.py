"""Interoperability orchestration; serializers only project/copy saved values."""

from __future__ import annotations

import json
import platform
import shutil
import sys
from pathlib import Path

from eeg.contracts.canonical_json import file_sha256

from .contracts import SYNTHETIC_WARNING, ExportProfile, ResearchExportConfig, ResearchExportRequest
from .csv_tables import CORE_TABLE_HEADERS, STATISTICAL_TABLE_HEADERS, build_tables, write_all_tables, write_csv
from .independent_use import write_independent_reanalysis_guide
from .matlab import build_matlab_package
from .osf import build_osf_package
from .privacy import scan_release, scan_text_file
from .source_archive import build_safe_source_archive
from .spss import build_spss_package
from .storage import write_json, write_text
from .verification import verify_interoperable_payload


def _safe_exact_copy(source: Path, destination: Path) -> bool:
    if source.suffix.lower() in {".json", ".jsonl", ".csv", ".txt", ".md", ".html", ".tex", ".py", ".js", ".m", ".sps"}:
        try:
            findings = scan_text_file(source)
        except UnicodeDecodeError:
            return False
        if findings:
            return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    return True


def _copy_optional_exact_artifacts(staging: Path, request: ResearchExportRequest, sources: list[dict]) -> list[dict]:
    records = []
    for source in sources:
        kind = source["source_kind"]
        raw_kinds = {
            "run", "acquisition_core", "run_bundle", "run_extraction",
            "synthetic_source", "synthetic_conformance",
        }
        include_raw = (
            (request.profile is ExportProfile.FULL_REPRODUCTION or request.include_raw_evidence)
            and kind in raw_kinds
        ) or (
            request.profile is ExportProfile.SYNTHETIC_VALIDATION
            and kind in {"synthetic_source", "synthetic_conformance"}
        )
        include_report = request.include_report and kind == "report"
        if not include_raw and not include_report:
            continue
        section = "reports" if include_report else "raw"
        token = source["publication_id"].split(":", 1)[-1][:24]
        for item in source["inventory"].get("artifacts", []):
            relative = str(item.get("relative_path") or "")
            original = source.get("artifact_root", source["root"]) / relative
            destination = staging / section / kind / token / relative
            included = _safe_exact_copy(original, destination)
            records.append({
                "source_kind": kind, "source_publication_id": source["publication_id"],
                "source_artifact": relative, "source_digest": item.get("byte_sha256"),
                "export_relative_path": destination.relative_to(staging).as_posix() if included else "",
                "status": "copied_exact_bytes" if included else "omitted_by_privacy_policy",
            })
    write_json(staging / "documentation" / "exact_copy_and_omission_log.v1.json", {
        "schema_version": "research_export_copy_log.v1", "records": records,
        "source_files_modified": False,
    })
    return records


def _documentation(staging: Path, request: ResearchExportRequest, table_counts: dict[str, int]) -> None:
    documentation = staging / "documentation"
    write_text(documentation / "methodology.md", "# Methodology\n\nThe active methodology remains the Experiment 1 authority. This export performs no filtering, epoch cropping, PSD calculation, target integration, aggregation, model fitting, p-value calculation, or scientific inference.\n")
    write_text(documentation / "provenance_and_processing.md", "# Provenance and processing\n\nEvery table and HDF5 dataset is projected from an explicit saved source. `provenance_map.csv` resolves stable provenance keys to a source ID, source file SHA-256, JSON pointer, or array range. Unavailable fields are represented as `not_available_in_saved_source`; they are never reconstructed from report prose.\n")
    write_text(documentation / "table_relationships.md", "# Table relationships\n\n`run_inventory` identifies Runs by `run_id`. `run_sequence`, `epoch_index`, `epoch_qc`, target-power, and missingness tables additionally join on `sequence_index`. Run-condition and Run-component tables join on `run_id`; model observations add `component_id` and `run_epoch_id`. Statistical tables join by `component_id` or `map_id`. Cluster membership and pointwise-FDR points remain separate families. Every projected value resolves through `provenance_key` to an explicit source ID, file SHA-256, field/JSON pointer, or array range.\n")
    write_csv(documentation / "missing_data_codes.csv", ["code", "meaning"], [
        {"code": "", "meaning": "Missing numeric value; consult explicit status/missingness columns"},
        {"code": "not_available_in_saved_source", "meaning": "The saved sources do not contain this field; exporter did not reconstruct it"},
        {"code": "saved_primary_unavailable", "meaning": "The saved primary availability mask is false"},
    ])
    write_csv(documentation / "channel_map.csv", ["channel_index", "channel_label"], [{"channel_index": index - 1, "channel_label": f"CH{index}"} for index in range(1, 17)])
    write_csv(documentation / "coordinate_mapping.csv", ["condition_hz", "harmonic", "physical_frequency_hz", "path_frequency_hz", "availability_status"], [
        {"condition_hz": condition, "harmonic": harmonic, "physical_frequency_hz": "", "path_frequency_hz": "", "availability_status": "see_component_registry_and_saved_policy"}
        for condition in (72, 80, 90, 120) for harmonic in ("H1", "H2", "H3")
    ])
    dictionary = []
    for section, catalog in (("analysis_ready", CORE_TABLE_HEADERS), ("statistical_results", STATISTICAL_TABLE_HEADERS)):
        for table, headers in catalog.items():
            for column in headers:
                dictionary.append({"table": f"{section}/{table}", "column": column, "description": column.replace("_", " "), "missing_numeric": "blank", "sort_policy": "documented_stable_order"})
    write_csv(documentation / "data_dictionary.csv", ["table", "column", "description", "missing_numeric", "sort_policy"], dictionary)
    shutil.copyfile(staging / "analysis_ready" / "component_control_table.csv", documentation / "component_control_table.csv")
    write_csv(documentation / "package_contents.csv", ["relative_path", "row_count"], [{"relative_path": key, "row_count": value} for key, value in sorted(table_counts.items())])
    write_text(documentation / "SORTING_AND_SERIALIZATION.md", "# Sorting and serialization\n\nCSV uses UTF-8, comma delimiters, one header row, Unix line endings, dot decimals, and Python float `repr`, which is sufficient for exact float64 round-trip. Numeric missing values are blank and accompanied by status/missingness fields. Stable order is Run slot, sequence index, stream (wireless then SD), condition (72, 80, 90, 120), harmonic, CH1-CH16, frequency ascending, then pipeline identity.\n")
    write_independent_reanalysis_guide(staging)


def _checksums(staging: Path) -> None:
    excluded = {"checksums.sha256", "file_inventory.json", "research_export_inventory.v1.json", "research_export_seal.v1.json", "research_export_verification.v1.json"}
    rows = []
    for path in sorted(staging.rglob("*"), key=lambda item: item.relative_to(staging).as_posix()):
        if path.is_file() and path.name not in excluded:
            rows.append(f"{file_sha256(path).split(':', 1)[-1]}  {path.relative_to(staging).as_posix()}")
    write_text(staging / "checksums.sha256", "\n".join(rows) + "\n")


def assemble_interoperable_payload(staging: Path, request: ResearchExportRequest, verified_sources: list[dict], config: ResearchExportConfig) -> None:
    """Assemble all requested formats without performing scientific calculations."""
    core, stats = build_tables(verified_sources)
    table_counts = write_all_tables(staging, core, stats)
    _documentation(staging, request, table_counts)
    spss = build_spss_package(staging, core, stats)
    manifest = json.loads((staging / "release_manifest.v1.json").read_text(encoding="utf-8"))
    matlab = build_matlab_package(staging, request, verified_sources, table_counts, manifest["export_id"])
    _copy_optional_exact_artifacts(staging, request, verified_sources)
    repository_root = (config.repository_root or Path.cwd()).resolve(strict=False)
    source_archive = build_safe_source_archive(staging, repository_root) if request.include_safe_code_archive else None
    write_json(staging / "software_environment.json", {
        "schema_version": "research_export_software_environment.v1",
        "python_implementation": platform.python_implementation(), "python_version": platform.python_version(),
        "platform_system": platform.system(), "dependency_authority": "requirements.txt",
        "local_paths_included": False,
        "synthetic_warning": SYNTHETIC_WARNING if request.evidence_class.value == "PIPELINE_TEST_SYNTHETIC" else None,
    })
    requirements = repository_root / "requirements.txt"
    if requirements.is_file():
        shutil.copyfile(requirements, staging / "requirements.txt")
    write_json(staging / "reproducibility.v1.json", {
        "schema_version": "research_export_reproducibility.v1", "export_id": manifest["export_id"],
        "scientific_calculations_performed": False, "table_row_counts": table_counts,
        "synthetic_warning": SYNTHETIC_WARNING if request.evidence_class.value == "PIPELINE_TEST_SYNTHETIC" else None,
        "spss": spss, "matlab": matlab, "safe_source_archive": source_archive,
    })
    osf = build_osf_package(staging, request.archive_part_threshold_bytes)
    privacy = scan_release(staging)
    if privacy["status"] != "pass":
        raise ValueError("Generated release failed the privacy-safety scan")
    verification = verify_interoperable_payload(staging)
    manifest.update({
        "table_row_counts": table_counts, "spss_status": spss, "matlab_status": matlab,
        "software_neutral_research_data_status": "verified",
        "csv_hdf5_structural_and_round_trip_verification": "passed",
        "native_spss_execution_status": "not_tested_optional",
        "native_matlab_execution_status": "not_tested_optional",
        "osf_status": {key: osf[key] for key in (
            "osf_constraints_status", "constraint_source", "constraint_access_date",
            "individual_file_limit", "individual_file_limit_bytes",
        )}, "privacy_scan_status": privacy,
        "safe_source_archive_included": source_archive is not None,
    })
    write_json(staging / "release_manifest.v1.json", manifest)
    # Rebuild after the final manifest so every listed digest is exact. The
    # upload manifest intentionally does not inventory itself or checksums.
    build_osf_package(staging, request.archive_part_threshold_bytes)
    _checksums(staging)
