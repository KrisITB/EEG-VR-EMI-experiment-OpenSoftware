"""Small policies and primitives for bounded uploads and operator file inspection."""

from __future__ import annotations

import base64
import binascii
import errno
import os
import tempfile
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Mapping

from eeg.contracts.path_authority import PathAuthorityError, authorize_path


MIB = 1024 * 1024
# A complete 96-epoch emulator recording is approximately 130 MiB.  Keep the
# upload bounded while leaving enough headroom for one operational Run.
DEFAULT_MAX_DECODED_SD_FILE_BYTES = 256 * MIB
MAX_CONFIGURED_SD_FILE_BYTES = 2 * 1024 * MIB
REQUEST_JSON_OVERHEAD_BYTES = 1 * MIB
MAX_SD_FILENAME_LENGTH = 128
SD_UPLOAD_LIMIT_ENV = "EEG_SD_UPLOAD_MAX_BYTES"
ALLOWED_SD_SUFFIXES = frozenset({".csv", ".txt"})
ALLOWED_CONTENT_ENCODINGS = ("base64", "text")

PREVIEW_MAX_BYTES = 256 * 1024
PREVIEW_SUFFIXES = frozenset({".csv", ".json", ".jsonl", ".log", ".md", ".txt"})
INLINE_IMAGE_TYPES = {
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
TREE_MAX_DEPTH = 16
TREE_MAX_ENTRIES = 1000


class FileManagementPolicyError(ValueError):
    def __init__(
        self,
        reason: str,
        *,
        status_code: int = 422,
        configured_limit: int | None = None,
        observed_size: int | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code
        self.configured_limit = configured_limit
        self.observed_size = observed_size

    def to_dict(self) -> dict:
        value = {"error": self.reason, "reason": self.reason}
        if self.configured_limit is not None:
            value["configured_limit_bytes"] = self.configured_limit
        if self.observed_size is not None:
            value["observed_size_bytes"] = self.observed_size
        return value


@dataclass(frozen=True)
class SDUploadPolicy:
    max_request_body_bytes: int
    max_decoded_file_bytes: int
    max_filename_length: int = MAX_SD_FILENAME_LENGTH
    allowed_filename_suffixes: tuple[str, ...] = tuple(sorted(ALLOWED_SD_SUFFIXES))
    allowed_content_encodings: tuple[str, ...] = ALLOWED_CONTENT_ENCODINGS

    def to_dict(self) -> dict:
        return asdict(self)


def load_sd_upload_policy(environ: Mapping[str, str] | None = None) -> SDUploadPolicy:
    source = os.environ if environ is None else environ
    raw = source.get(SD_UPLOAD_LIMIT_ENV)
    if raw is None:
        decoded_limit = DEFAULT_MAX_DECODED_SD_FILE_BYTES
    else:
        try:
            decoded_limit = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{SD_UPLOAD_LIMIT_ENV} must be a positive integer") from exc
        if not 0 < decoded_limit <= MAX_CONFIGURED_SD_FILE_BYTES:
            raise ValueError(
                f"{SD_UPLOAD_LIMIT_ENV} must be between 1 and "
                f"{MAX_CONFIGURED_SD_FILE_BYTES} bytes"
            )
    encoded_limit = 4 * ((decoded_limit + 2) // 3)
    return SDUploadPolicy(
        max_request_body_bytes=encoded_limit + REQUEST_JSON_OVERHEAD_BYTES,
        max_decoded_file_bytes=decoded_limit,
    )


def validate_sd_filename(filename: object, policy: SDUploadPolicy) -> str:
    if not isinstance(filename, str):
        raise FileManagementPolicyError("SD upload filename must be a string")
    name = filename.strip()
    windows = PureWindowsPath(name)
    if (
        not name
        or len(name) > policy.max_filename_length
        or "\x00" in name
        or any(ord(character) < 32 or ord(character) == 127 for character in name)
        or "/" in name
        or "\\" in name
        or windows.drive
        or windows.is_absolute()
        or PurePosixPath(name).is_absolute()
        or Path(name).name != name
    ):
        raise FileManagementPolicyError(
            "SD upload filename must be a bounded basename without traversal or drive syntax",
            configured_limit=policy.max_filename_length,
            observed_size=len(name),
        )
    if Path(name).suffix.lower() not in ALLOWED_SD_SUFFIXES:
        raise FileManagementPolicyError(
            "SD upload filename must end in .txt or .csv",
            configured_limit=policy.max_filename_length,
            observed_size=len(name),
        )
    return name


def decode_sd_upload(
    *,
    content_base64: object,
    content_text: object,
    policy: SDUploadPolicy,
) -> bytes:
    supplied = int(content_base64 is not None) + int(content_text is not None)
    if supplied != 1:
        raise FileManagementPolicyError(
            "Exactly one supported SD upload encoding is required: content_base64 or content_text",
            configured_limit=policy.max_decoded_file_bytes,
        )
    if content_base64 is not None:
        if not isinstance(content_base64, str):
            raise FileManagementPolicyError("content_base64 must be a string")
        encoded_length = len(content_base64)
        maximum_encoded = 4 * ((policy.max_decoded_file_bytes + 2) // 3)
        if encoded_length > maximum_encoded:
            raise FileManagementPolicyError(
                "Base64 SD upload exceeds the decoded-file limit before decoding",
                status_code=413,
                configured_limit=policy.max_decoded_file_bytes,
                observed_size=encoded_length,
            )
        try:
            encoded = content_base64.encode("ascii")
            decoded = base64.b64decode(encoded, validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
            raise FileManagementPolicyError(
                "SD upload contains invalid base64",
                configured_limit=policy.max_decoded_file_bytes,
                observed_size=encoded_length,
            ) from exc
    else:
        if not isinstance(content_text, str):
            raise FileManagementPolicyError("content_text must be a string")
        decoded = content_text.encode("utf-8")
    if len(decoded) > policy.max_decoded_file_bytes:
        raise FileManagementPolicyError(
            "Decoded SD upload exceeds the configured file limit",
            status_code=413,
            configured_limit=policy.max_decoded_file_bytes,
            observed_size=len(decoded),
        )
    return decoded


def operator_relative_parts(relative_path: object, *, allow_root: bool = False) -> tuple[str, ...]:
    if not isinstance(relative_path, str):
        raise FileManagementPolicyError("Operator file path must be a string")
    raw = relative_path.strip()
    if raw in {"", "."}:
        if allow_root:
            return ()
        raise FileManagementPolicyError("Operator file path must identify an item below the data root")
    windows = PureWindowsPath(raw)
    normalized = raw.replace("\\", "/")
    posix = PurePosixPath(normalized)
    if (
        windows.drive
        or windows.is_absolute()
        or posix.is_absolute()
        or normalized.startswith("//")
        or any(part in {"", ".", ".."} for part in posix.parts)
        or any(":" in part for part in posix.parts)
        or any(ord(character) < 32 or ord(character) == 127 for character in raw)
    ):
        raise FileManagementPolicyError("Operator file path is absolute, drive-qualified, or traversing")
    if len(posix.parts) > TREE_MAX_DEPTH:
        raise FileManagementPolicyError(
            "Operator file path exceeds the configured directory depth",
            configured_limit=TREE_MAX_DEPTH,
            observed_size=len(posix.parts),
        )
    return posix.parts


def authorize_operator_path(
    data_root: str | Path,
    relative_path: object,
    *,
    allow_root: bool = False,
    require_exists: bool = True,
) -> Path:
    root = Path(data_root).resolve(strict=False)
    parts = operator_relative_parts(relative_path, allow_root=allow_root)
    if not parts:
        target = root
    else:
        try:
            target = authorize_path(root, root.joinpath(*parts)).resolved_candidate
        except PathAuthorityError as exc:
            raise FileManagementPolicyError(str(exc)) from exc
    if require_exists and not target.exists():
        raise FileManagementPolicyError("Operator file path does not exist", status_code=404)
    return target


def atomic_write_new_bytes(destination: str | Path, payload: bytes) -> None:
    """Publish complete bytes without ever replacing an existing final file."""

    final_path = Path(destination)
    final_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = final_path.with_name(f".upload-{uuid.uuid4().hex[:12]}.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, final_path)
        except FileExistsError:
            raise
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                raise FileExistsError(final_path) from exc
            raise
    finally:
        temporary.unlink(missing_ok=True)


def private_zip_path() -> Path:
    descriptor, raw_path = tempfile.mkstemp(prefix="eeg-operator-download-", suffix=".zip")
    os.close(descriptor)
    return Path(raw_path)


def safe_response_filename(name: str, *, fallback: str = "artifact") -> str:
    cleaned = "".join(
        character if 32 <= ord(character) < 127 and character not in {'"', "\\", "/"} else "_"
        for character in Path(name).name
    ).strip(" .")
    return (cleaned or fallback)[:MAX_SD_FILENAME_LENGTH]


__all__ = [
    "ALLOWED_CONTENT_ENCODINGS",
    "ALLOWED_SD_SUFFIXES",
    "DEFAULT_MAX_DECODED_SD_FILE_BYTES",
    "FileManagementPolicyError",
    "INLINE_IMAGE_TYPES",
    "MAX_SD_FILENAME_LENGTH",
    "PREVIEW_MAX_BYTES",
    "PREVIEW_SUFFIXES",
    "SDUploadPolicy",
    "SD_UPLOAD_LIMIT_ENV",
    "TREE_MAX_DEPTH",
    "TREE_MAX_ENTRIES",
    "atomic_write_new_bytes",
    "authorize_operator_path",
    "decode_sd_upload",
    "load_sd_upload_policy",
    "operator_relative_parts",
    "private_zip_path",
    "safe_response_filename",
    "validate_sd_filename",
]
