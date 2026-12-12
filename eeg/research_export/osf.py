"""Deterministic OSF upload manifest and optional split archives."""

from __future__ import annotations

import csv
import mimetypes
import zipfile
from pathlib import Path

from eeg.contracts.canonical_json import file_sha256

from .csv_tables import write_csv
from .storage import write_text


OSF_CONSTRAINT_SOURCE = "https://help.osf.io/article/387-files"
OSF_CONSTRAINT_ACCESS_DATE = "2026-08-02"
OSF_INDIVIDUAL_FILE_LIMIT = "5 GB (official wording; exact byte boundary not specified)"


def _section(relative: str) -> str:
    return relative.split("/", 1)[0] if "/" in relative else "package_metadata"


def _folder(section: str) -> str:
    return {"analysis_ready": "data/analysis_ready", "statistical_results": "data/statistical_results", "matlab": "interoperability/matlab", "spss": "interoperability/spss", "raw": "data/raw", "synchronized": "data/synchronized", "code": "code", "reports": "reports"}.get(section, "documentation")


def build_osf_package(staging: Path, threshold: int | None = None) -> dict:
    files = [path for path in sorted(staging.rglob("*"), key=lambda item: item.relative_to(staging).as_posix()) if path.is_file() and not path.relative_to(staging).as_posix().startswith("osf_parts/") and path.name not in {"osf_upload_manifest.csv", "checksums.sha256"}]
    rows = []
    for order, path in enumerate(files, 1):
        relative = path.relative_to(staging).as_posix()
        section = _section(relative)
        rows.append({"relative_path": relative, "logical_package_section": section, "byte_size": path.stat().st_size, "sha256": file_sha256(path), "mime_type": mimetypes.guess_type(path.name)[0] or "application/octet-stream", "recommended_osf_folder": _folder(section), "upload_order": order, "optional_archive_part": "", "source_authority": "release_manifest.v1.json"})
    write_csv(staging / "osf_upload_manifest.csv", ["relative_path", "logical_package_section", "byte_size", "sha256", "mime_type", "recommended_osf_folder", "upload_order", "optional_archive_part", "source_authority"], rows)
    write_text(staging / "osf_upload_order.md", "# OSF upload order\n\nCreate the recommended folders first, then upload files in ascending `upload_order`. Do not replace same-named files without checking the release manifest and SHA-256.\n")
    write_text(staging / "osf_release_checklist.md", f"# OSF release checklist\n\n- Constraints status: verified from official OSF Support\n- Source: {OSF_CONSTRAINT_SOURCE}\n- Access date: {OSF_CONSTRAINT_ACCESS_DATE}\n- Individual OSF Storage file limit: {OSF_INDIVIDUAL_FILE_LIMIT}\n- Use the request's configurable archive threshold; no unverified byte conversion is hardcoded.\n- Investigator metadata, privacy review, consent/ethics review, and license remain required.\n- No upload was performed by this exporter.\n")
    parts = []
    if threshold:
        batches, current, size = [], [], 0
        for path in files:
            item_size = path.stat().st_size
            if current and size + item_size > threshold:
                batches.append(current); current, size = [], 0
            current.append(path); size += item_size
        if current:
            batches.append(current)
        parts_root = staging / "osf_parts"
        parts_root.mkdir(exist_ok=True)
        for index, batch in enumerate(batches, 1):
            part = parts_root / f"part-{index:03d}.zip"
            with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, strict_timestamps=True) as archive:
                for path in batch:
                    relative = path.relative_to(staging).as_posix()
                    info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o100644 << 16
                    archive.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
            parts.append({"relative_path": part.relative_to(staging).as_posix(), "byte_size": part.stat().st_size, "sha256": file_sha256(part), "contents": [path.relative_to(staging).as_posix() for path in batch]})
        write_text(parts_root / "RECONSTRUCTION.md", "# Reconstruction\n\nExtract each numbered ZIP part into the same empty directory in ascending part order, then verify `checksums.sha256`. Individual scientific files are never split.\n")
    return {"osf_constraints_status": "verified", "constraint_source": OSF_CONSTRAINT_SOURCE, "constraint_access_date": OSF_CONSTRAINT_ACCESS_DATE, "individual_file_limit": OSF_INDIVIDUAL_FILE_LIMIT, "individual_file_limit_bytes": None, "upload_file_count": len(rows), "archive_parts": parts}
