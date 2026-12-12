"""Standard-library path authority checks for immutable publications."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path


class PathAuthorityError(ValueError):
    pass


def filesystem_path(path: str | Path) -> Path:
    """Use Win32 extended-length syntax for already-authorized local paths."""

    candidate = Path(path)
    value = str(candidate)
    if (
        os.name == "nt"
        and candidate.is_absolute()
        and not value.startswith("\\\\?\\")
    ):
        if value.startswith("\\\\"):
            return Path("\\\\?\\UNC\\" + value.lstrip("\\"))
        return Path("\\\\?\\" + value)
    return candidate


def lexical_path(path: str | Path) -> Path:
    """Return an absolute path without Win32 extended-length decoration."""

    return _absolute(path)


@dataclass(frozen=True)
class AuthorizedPath:
    lexical_stage_root: Path
    lexical_candidate: Path
    resolved_stage_root: Path
    resolved_candidate: Path


def _absolute(path: str | Path) -> Path:
    value = os.path.abspath(os.fspath(path))
    if os.name == "nt" and value.startswith("\\\\?\\UNC\\"):
        value = "\\\\" + value[8:]
    elif os.name == "nt" and value.startswith("\\\\?\\"):
        value = value[4:]
    return Path(value)


def is_link_or_reparse(path: str | Path) -> bool:
    """Return True for symlinks, junctions, and other Windows reparse points."""

    candidate = Path(path)
    if candidate.is_symlink():
        return True
    is_junction = getattr(candidate, "is_junction", None)
    if callable(is_junction) and is_junction():
        return True
    os_is_junction = getattr(os.path, "isjunction", None)
    if callable(os_is_junction) and os_is_junction(candidate):
        return True
    if os.name == "nt":
        try:
            attributes = int(getattr(candidate.lstat(), "st_file_attributes", 0))
        except OSError:
            return False
        reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        return bool(attributes & reparse_flag)
    return False


def authorize_path(
    stage_root: str | Path,
    candidate: str | Path,
    *,
    forbidden_names: tuple[str, ...] = (),
    forbidden_prefixes: tuple[str, ...] = (),
) -> AuthorizedPath:
    """Verify lexical and resolved containment below one configured stage root."""

    lexical_stage = _absolute(stage_root)
    lexical_candidate = _absolute(candidate)
    try:
        relative = lexical_candidate.relative_to(lexical_stage)
    except ValueError as exc:
        raise PathAuthorityError("Publication path escapes its lexical authority root") from exc
    if not relative.parts:
        raise PathAuthorityError("Publication path must be below its authority root")

    forbidden = {name.casefold() for name in forbidden_names}
    prefixes = tuple(prefix.casefold() for prefix in forbidden_prefixes)
    cursor = lexical_stage
    for part in relative.parts:
        if part.casefold() in forbidden or any(part.casefold().startswith(prefix) for prefix in prefixes):
            raise PathAuthorityError("Staging or quarantine path is not a canonical publication")
        cursor = cursor / part
        if is_link_or_reparse(cursor):
            raise PathAuthorityError("Publication path traverses a symlink, junction, or reparse point")

    resolved_stage = lexical_stage.resolve(strict=False)
    resolved_candidate = lexical_candidate.resolve(strict=False)
    if resolved_candidate == resolved_stage or resolved_stage not in resolved_candidate.parents:
        raise PathAuthorityError("Resolved publication path escapes its authority root")
    return AuthorizedPath(
        lexical_stage,
        lexical_candidate,
        filesystem_path(resolved_stage),
        filesystem_path(resolved_candidate),
    )


__all__ = [
    "AuthorizedPath",
    "PathAuthorityError",
    "authorize_path",
    "filesystem_path",
    "is_link_or_reparse",
    "lexical_path",
]
