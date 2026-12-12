"""CLI for creating, verifying, listing, and inspecting research exports."""

from __future__ import annotations

import argparse
import inspect
import json
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

from .contracts import EvidenceClass, ExportProfile, ResearchExportConfig, ResearchExportRequest, source_refs
from .service import create_research_export, inspect_research_export, list_research_exports
from .storage import verify_export_publication


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m eeg.research_export")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create")
    create.add_argument("--request", required=True, type=Path)
    create.add_argument("--source-data-root", required=True, type=Path)
    create.add_argument("--output-root", required=True, type=Path)
    verify = sub.add_parser("verify")
    verify.add_argument("path", type=Path)
    listing = sub.add_parser("list")
    listing.add_argument("--output-root", required=True, type=Path)
    inspect_cmd = sub.add_parser("inspect")
    inspect_cmd.add_argument("path", type=Path)
    bids = sub.add_parser("bids", help="build the BIDS-EEG dataset zip for one campaign")
    bids.add_argument("--campaign", default=None, help="technical-validation campaign id; omit (or use --main) for the Main experiment's accepted attempts")
    bids.add_argument("--main", action="store_true", help="export the Main experiment's accepted attempts (the default when --campaign is omitted)")
    bids.add_argument("--subject", default="phantom01", help="BIDS subject label (default phantom01)")
    bids.add_argument("--out", required=True, type=Path, help="the zip file to create (must not exist)")
    bids.add_argument("--data-root", type=Path, default=Path("data"))
    bids.add_argument("--workdir", type=Path, default=None, help="temporary build folder (default: a new folder under local_review/)")
    sidecar = sub.add_parser("sidecar", help="build the results sidecar (tables and codebook) for one campaign")
    sidecar.add_argument("--campaign", default=None, help="technical-validation campaign id; omit (or use --main) for the Main experiment")
    sidecar.add_argument("--main", action="store_true", help="use the Main experiment's accepted attempts (the default when --campaign is omitted)")
    sidecar.add_argument("--out", required=True, type=Path, help="folder to write into")
    sidecar.add_argument("--data-root", type=Path, default=Path("data"))
    return parser


_RUN_PART = re.compile(r"^(run_\d{3}|attempt_\d{2,})$")


class Refusal(Exception):
    """A plain-language refusal; the CLI prints it and exits 2."""


def _campaign_of(args) -> str | None:
    if args.main and args.campaign:
        raise Refusal("Refused: give either --campaign <id> or --main, not both.")
    return None if args.main else (args.campaign or None)


def _is_inside(path: Path, folder: Path) -> bool:
    path, folder = path.resolve(), folder.resolve()
    return path == folder or folder in path.parents


def _inside_run_folder(path: Path) -> bool:
    return any(_RUN_PART.match(part) for part in path.resolve().parts)


def _refuse_unsafe_destination(path: Path, data_root: Path, what: str) -> None:
    if _is_inside(path, data_root):
        raise Refusal(f"Refused: the {what} {path} lies inside the data folder {data_root}. Choose a place outside it.")
    if _inside_run_folder(path):
        raise Refusal(f"Refused: the {what} {path} lies inside a Run folder. Choose a place outside it.")


def _check_structure_of_zip(zip_path: Path, scratch_parent: Path) -> list[str]:
    """The builder deletes its folder once the zip is verified and has no check-before-zip option, so check the zip itself.

    Only the BIDS tree is extracted (not ``sourcedata/``, which is a byte copy), and each BDF only as far as its header,
    which is all the structural checker reads; the extraction is removed afterwards.
    """
    from .bids import check_bids_structure

    scratch_parent.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="bids-check-", dir=scratch_parent))
    try:
        with zipfile.ZipFile(zip_path) as archive:
            for name in archive.namelist():
                if name.startswith("sourcedata/") or name.endswith("/"):
                    continue
                target = folder / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as handle:
                    target.write_bytes(handle.read(256 * 17) if name.endswith(".bdf") else handle.read())
        return list(check_bids_structure(folder))
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _plain_summary(summary: dict) -> dict:
    """The builder's result without the per-file listing (which can run to hundreds of lines)."""
    summary = dict(summary or {})
    files = summary.pop("files", None)
    if isinstance(files, dict):
        summary["file_count"] = len(files)
    summary.pop("recordings", None)
    excluded = summary.get("excluded") or []
    reasons: dict[str, int] = {}
    for x in excluded:
        if isinstance(x, dict):
            reasons[str(x.get("reason_code"))] = reasons.get(str(x.get("reason_code")), 0) + 1
    summary["excluded_count"] = sum(reasons.values())
    summary["excluded_reason_counts"] = dict(sorted(reasons.items()))
    summary["excluded"] = [{"run": x.get("run_id"), "attempt": x.get("attempt_id"), "reason": x.get("reason_code"), "text": x.get("reason_text")}
                           for x in excluded if isinstance(x, dict)]
    return summary


def _run_bids(args) -> int:
    data_root, out = args.data_root, args.out
    campaign = _campaign_of(args)
    if out.exists():
        raise Refusal(f"Refused: {out} already exists. Choose a new zip path; an existing file is never overwritten.")
    if not data_root.is_dir():
        raise Refusal(f"Refused: the data folder {data_root} does not exist.")
    _refuse_unsafe_destination(out, data_root, "zip path")
    from . import bids as bids_module

    created_workdir = args.workdir is None
    if args.workdir is not None:
        _refuse_unsafe_destination(args.workdir, data_root, "work folder")
        workdir = args.workdir
    else:
        base = Path("local_review")
        base.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(prefix="bids-work-", dir=base))
    out.parent.mkdir(parents=True, exist_ok=True)
    kwargs = {"subject": args.subject}
    builder = bids_module.build_bids_dataset
    accepts_check = "check_before_zip" in inspect.signature(builder).parameters
    if accepts_check:
        kwargs["check_before_zip"] = True
    keep_workdir = False
    try:
        summary = builder(data_root, campaign, workdir, out, **kwargs) or {}
        if summary.get("ok") is False:
            keep_workdir = True
            print(f"The BIDS build did not finish: {summary.get('message', 'unknown reason')}", file=sys.stderr)
            print(json.dumps({"zip": str(out), "summary": _plain_summary(summary)}, sort_keys=True, default=str, indent=2))
            return 1
        if "exported" in summary and not summary["exported"]:
            out.unlink(missing_ok=True)
            print("Nothing to export: no final accepted attempts were found for this selection; no zip was kept.", file=sys.stderr)
            return 1
        problems = list(summary.get("structure_problems") or []) if accepts_check else _check_structure_of_zip(out, workdir.parent if created_workdir else out.parent)
    finally:
        if created_workdir and not keep_workdir and workdir.exists():
            shutil.rmtree(workdir, ignore_errors=True)
    print(json.dumps({"zip": str(out), "summary": _plain_summary(summary), "structure_problems": problems}, sort_keys=True, default=str, indent=2))
    if problems:
        print(f"The structural check found {len(problems)} problem(s); see above.", file=sys.stderr)
        return 1
    return 0


def _run_sidecar(args) -> int:
    if not args.data_root.is_dir():
        raise Refusal(f"Refused: the data folder {args.data_root} does not exist.")
    campaign = _campaign_of(args)
    _refuse_unsafe_destination(args.out, args.data_root, "output folder")
    from . import sidecar as sidecar_module

    summary = sidecar_module.build_sidecar(args.data_root, campaign, args.out)
    print(json.dumps({"out": str(args.out), "summary": summary}, sort_keys=True, default=str, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command in ("bids", "sidecar"):
        try:
            return _run_bids(args) if args.command == "bids" else _run_sidecar(args)
        except Refusal as refusal:
            print(str(refusal), file=sys.stderr)
            return 2
        except (ValueError, OSError, RuntimeError) as error:  # includes the accepted-attempt authority errors; nothing was published
            print(f"Could not build: {error}", file=sys.stderr)
            return 1
    if args.command == "create":
        value = json.loads(args.request.read_text(encoding="utf-8"))
        request = ResearchExportRequest(
            evidence_class=EvidenceClass(value["evidence_class"]), profile=ExportProfile(value["profile"]),
            sources=source_refs(value["sources"]), formats=tuple(value.get("formats") or ("csv", "spss", "matlab", "osf")),
            include_raw_evidence=bool(value.get("include_raw_evidence", False)), include_report=bool(value.get("include_report", False)),
            include_safe_code_archive=bool(value.get("include_safe_code_archive", False)), privacy_review_status=str(value.get("privacy_review_status") or "investigator_required"),
            release_metadata_status=str(value.get("release_metadata_status") or "investigator_required"), license_status=str(value.get("license_status") or "investigator_required"),
            study_phase=str(value.get("study_phase") or "technical_validation"), archive_part_threshold_bytes=value.get("archive_part_threshold_bytes"),
        )
        result = create_research_export(request, ResearchExportConfig(args.source_data_root, args.output_root))
        print(json.dumps(result.to_dict(), sort_keys=True))
    elif args.command == "verify":
        result = verify_export_publication(args.path)
        print(json.dumps({"export_id": result["manifest"]["export_id"], "verification_status": "verified"}, sort_keys=True))
    elif args.command == "list":
        print(json.dumps({"exports": list_research_exports(args.output_root)}, sort_keys=True))
    else:
        print(json.dumps(inspect_research_export(args.path), sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
