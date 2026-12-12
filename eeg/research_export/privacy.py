"""Release-safety scanner for generated package text and filenames."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .storage import write_json


PATTERNS = {
    "absolute_windows_path": re.compile(r"(?i)(?:[A-Z]:\\+Users\\+|[A-Z]:/Users/)[^\s\"']+"),
    "absolute_unix_home_path": re.compile(r"/(?:home|Users)/[^/\s]+/"),
    "email_address": re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I),
    "ipv4_address": re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    "mac_address": re.compile(r"\b(?:[0-9A-F]{2}[:-]){5}[0-9A-F]{2}\b", re.I),
    "serial_port": re.compile(r"\bCOM\d+\b", re.I),
    "access_token": re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|secret)\s*[:=]\s*[^\s,}]+"),
    "private_url": re.compile(r"https?://(?:localhost|127\.0\.0\.1|10\.|192\.168\.)[^\s\"']*", re.I),
    "temporary_path": re.compile(r"(?i)(?:\\AppData\\Local\\Temp\\|/tmp/)[^\s\"']+"),
}
TEXT_SUFFIXES = {".md", ".txt", ".json", ".jsonl", ".csv", ".sps", ".m", ".py", ".js", ".html", ".tex", ".sha256"}
CODE_LITERAL_EXCEPTIONS = {"ipv4_address", "private_url", "serial_port", "temporary_path"}


def scan_text_file(path: Path) -> set[str]:
    """Scan a text file in bounded chunks; return each matched policy class."""
    matched: set[str] = set()
    with path.open("r", encoding="utf-8") as handle:
        while True:
            chunk = handle.read(4 * 1024 * 1024)
            if not chunk:
                break
            for name, pattern in PATTERNS.items():
                if name not in matched and pattern.search(chunk):
                    matched.add(name)
            if len(matched) == len(PATTERNS):
                break
    return matched


def scan_release(root: Path) -> dict:
    findings = []
    code_literal_exceptions = []
    pre_scanned = set()
    copy_log = root / "documentation" / "exact_copy_and_omission_log.v1.json"
    if copy_log.is_file():
        try:
            records = json.loads(copy_log.read_text(encoding="utf-8")).get("records") or []
            pre_scanned = {str(item.get("export_relative_path")) for item in records if item.get("status") == "copied_exact_bytes"}
        except (OSError, UnicodeDecodeError, ValueError, AttributeError):
            pre_scanned = set()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        for name, pattern in PATTERNS.items():
            if pattern.search(relative):
                findings.append({"finding_type": name, "relative_path": relative, "location": "filename"})
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES or path.name == "privacy_scan.v1.json" or relative in pre_scanned:
            continue
        for name in scan_text_file(path):
            if relative.startswith("code/") and name in CODE_LITERAL_EXCEPTIONS:
                code_literal_exceptions.append({"finding_type": name, "relative_path": relative, "disposition": "reviewed_nonpersonal_source_code_literal"})
            else:
                findings.append({"finding_type": name, "relative_path": relative, "location": "content"})
    result = {"schema_version": "research_export_privacy_scan.v1", "status": "pass" if not findings else "blocked", "finding_count": len(findings), "findings": findings, "reviewed_code_literal_exception_count": len(code_literal_exceptions), "reviewed_code_literal_exceptions": code_literal_exceptions, "pre_scanned_exact_copy_file_count": len(pre_scanned), "screenshots_included": any(path.suffix.lower() in {".png", ".jpg", ".jpeg"} for path in root.rglob("*"))}
    write_json(root / "privacy_scan.v1.json", result)
    return result
