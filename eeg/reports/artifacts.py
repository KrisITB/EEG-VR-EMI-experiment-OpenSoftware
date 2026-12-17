"""Opaque current-report artifact resolution and immediate verification."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from .contracts import ReportError


# media type -> the dispositions the report writer may declare for it (eeg/reports/ordinary.py
# _OUTPUT_MEDIA): report.pdf is "inline", the figure PDFs and the JSON summary are "attachment".
_ORDINARY_MEDIA = {
    "text/html; charset=utf-8": {"inline"},
    "text/markdown; charset=utf-8": {"attachment"},
    "application/x-tex; charset=utf-8": {"attachment"},
    "image/svg+xml; charset=utf-8": {"attachment"},
    "application/json": {"attachment"},
    "application/pdf": {"inline", "attachment"},
}


def resolve_report_artifact(report: dict, artifact_key: str) -> tuple[dict, Path]:
    """Resolve one ordinary report artifact role without accepting a path."""

    if report.get("schema_version") != "experiment1_report_manifest.v4":
        raise ReportError(
            "unsupported_input_contract", "Report artifact schema is not supported"
        )
    matches = [
        item
        for item in report.get("artifacts") or []
        if item.get("role") == artifact_key
    ]
    if not matches:
        raise ReportError(
            "artifact_key_not_found", "Ordinary report artifact role was not found"
        )
    if len(matches) != 1:
        raise ReportError(
            "artifact_key_ambiguous", "Ordinary report artifact role is ambiguous"
        )
    item = matches[0]
    media_type = item.get("media_type")
    if (
        media_type not in _ORDINARY_MEDIA
        or item.get("disposition") not in _ORDINARY_MEDIA[media_type]
    ):
        raise ReportError(
            "artifact_path_invalid", "Ordinary report media contract is invalid"
        )
    relative = item.get("relative_path")
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise ReportError(
            "artifact_path_invalid", "Ordinary report artifact path is invalid"
        )
    pure = PurePosixPath(relative)
    if (
        pure.is_absolute()
        or Path(relative).is_absolute()
        or (pure.parts and pure.parts[0].endswith(":"))
        or any(part in {"", ".", ".."} for part in pure.parts)
    ):
        raise ReportError(
            "artifact_path_invalid",
            "Ordinary report artifact path is not normalized",
        )
    root = Path(report["path"]).resolve(strict=False)
    cursor = root
    for part in pure.parts:
        cursor = cursor / part
        if cursor.is_symlink() or (
            callable(getattr(cursor, "is_junction", None)) and cursor.is_junction()
        ):
            raise ReportError(
                "artifact_path_invalid", "Ordinary report artifact traverses a link"
            )
    path = root.joinpath(*pure.parts).resolve(strict=False)
    if root not in path.parents or not path.is_file():
        raise ReportError(
            "source_artifact_mismatch", "Ordinary report artifact is missing"
        )
    return item, path
