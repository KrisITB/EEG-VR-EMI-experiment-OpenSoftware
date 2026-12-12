"""``python -m tools.registration_export --out DIR`` (pm661): the freeze record for the registration.

Reads the saved FROZEN study-state record and every record it binds (read-only; see
:mod:`tools.registration_export.collect`) and writes, into ``--out`` only:

* ``FREEZE_RECORD_<date>.pdf`` -- a short A4 document in plain words (``<date>`` is the
  freeze day), printing the freeze record digest the results report cites in Appendix C;
* byte-for-byte copies of the study-state record, its journal, the journal's freeze event
  line, and each bound record (quality limits, declared display rates, impedance method,
  phantom contact policy, protocol signature store);
* ``SHA256SUMS`` (``sha256sum -c`` format) over every file written.

With ``--out`` alone it finds the real roots itself: the repository holding this ``tools/``
folder, its ``data`` folder and its ``.w/investigator_validation`` folder (pm665: the user's own
step; the other options are for unusual layouts). Refuses, writes nothing and exits 2 when the
study is not frozen (one plain sentence saying what to do), a bound record is missing
or differs from what the freeze recorded, or any output file already exists. Outside the
runtime fingerprint (``tools/`` is not in ``eeg.runtime_fingerprint.RUNTIME_PATHSPECS``).
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

from .collect import DEFAULT_VALIDATION_SUBPATH, ExportRefused, FreezeExport, StudyNotFrozen, collect

#: The repository that holds this ``tools/`` folder: the real roots are found from here, so
#: ``--out`` alone is enough, from any working folder (pm665).
DEFAULT_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
#: The server's data root (``data`` in the repository folder ``start.sh`` runs from).
DEFAULT_DATA_SUBPATH = Path("data")

EXIT_OK = 0
EXIT_REFUSED = 2
SUMS_NAME = "SHA256SUMS"


def export_files(export: FreezeExport) -> dict[str, bytes]:
    """Every output file's name and bytes, in the order written. Pure."""

    from .pdf import build_pdf

    date = str(export.refs.get("frozen_at") or "")[:10] or "undated"
    files: dict[str, bytes] = {f"FREEZE_RECORD_{date}.pdf": build_pdf(export)}
    files["freeze_event.json"] = export.freeze_event_bytes
    for name, source in export.copies.items():
        files[name] = bytes(source)
    files[SUMS_NAME] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items()
    ).encode("ascii")
    return files


def write_export(files: dict[str, bytes], out: Path) -> None:
    existing = [name for name in files if (out / name).exists()]
    if existing:
        raise ExportRefused(f"{out} already holds {', '.join(existing)}; nothing was written (choose an empty folder)")
    out.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        with open(out / name, "xb") as handle:
            handle.write(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.registration_export",
        description="Write the saved freeze record (PDF, exact JSON copies, SHA256SUMS) for the registration.",
    )
    parser.add_argument("--out", required=True, type=Path, help="folder to write into (created if missing)")
    parser.add_argument(
        "--data-root", default=None, type=Path,
        help="the data root (default: <repository root>/data)",
    )
    parser.add_argument(
        "--repository-root", type=Path, default=None,
        help="where the bound records' paths resolve (default: the repository holding this tools/ folder)",
    )
    parser.add_argument(
        "--validation-root", type=Path, default=None,
        help="the protocol signature store folder (default: <repository root>/.w/investigator_validation)",
    )
    args = parser.parse_args(argv)
    repository_root = args.repository_root if args.repository_root is not None else DEFAULT_REPOSITORY_ROOT
    data_root = args.data_root if args.data_root is not None else repository_root / DEFAULT_DATA_SUBPATH
    validation_root = (
        args.validation_root if args.validation_root is not None else repository_root / DEFAULT_VALIDATION_SUBPATH
    )
    try:
        export = collect(data_root, repository_root=repository_root, validation_root=validation_root)
        files = export_files(export)
        write_export(files, args.out)
    except StudyNotFrozen as exc:
        print(exc, file=sys.stderr)  # one plain sentence saying what to do (pm665)
        return EXIT_REFUSED
    except ExportRefused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    print(f"Wrote {len(files)} files to {args.out}")
    for name in files:
        print(f"  {name}")
    print(f"Freeze record digest: {export.refs['freeze_record_digest']}")
    return EXIT_OK


__all__ = [
    "DEFAULT_REPOSITORY_ROOT", "EXIT_OK", "EXIT_REFUSED", "ExportRefused", "StudyNotFrozen", "collect",
    "export_files", "main", "write_export",
]
