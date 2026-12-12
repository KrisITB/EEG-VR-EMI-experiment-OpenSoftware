"""Main test mode: run the frozen build as real Main, in a separate folder, labelled as a test.

The human researcher's ruling (PM pm160, category 1): one switch, chosen when the server
starts (``./start.sh --main-test-mode`` sets ``EEG_MAIN_TEST_MODE=1``), off by default.
Everything else runs as real Main. This module is the ONLY place the switch is read.

How the separation works (no Main code path is changed):

* Every runtime store is cwd-relative (``data/``, ``.w/``, ``logs/``; see
  ``eeg/app_runtime/state.py`` and ``conftest.py``'s live-state guard). In test mode the
  server process runs with its working directory set to ONE separate folder, the *test
  root* (default ``<repo>/main_test_root/``, gitignored). Its ``data/`` and ``.w/`` hold a
  selective COPY of the real ones made once by :func:`seed_test_root`: only the records Main
  admission reads (:data:`SEED_RULES`), never recordings, SD files, extraction outputs,
  reports or logs, and NEVER the real study state (PM pm248: the real study state is never
  read for permission, written or changed by test mode; the test root starts with its own,
  empty study state and the researcher presses a throwaway freeze inside it); every other top-level
  entry is a symlink to the repository, exactly like the pytest workspace. So study
  state, the attempt registry, the Main folders, reports and logs are all written there,
  and the real store is never opened by the test-mode server.
* :func:`boot` reads the switch once, when ``main.py`` is imported, and refuses to start
  when the switch and the working directory disagree (test mode outside the marked test
  root, or real mode inside it).
* Records written in test mode carry ``main_test_mode: true`` (:func:`stamp`), placed in
  the record before its digest is computed. Downstream stages (extraction, report,
  export) also stamp from the DATA (:func:`data_says_test_mode`), so a test-mode record
  is labelled wherever it is later read, even by a real-mode process.

What is read from the real repository, and when (eeg-review, a1bca753):

* At seed time only: the files :data:`SEED_RULES` selects, each read once to be copied byte
  for byte. ``data/acquisition/`` (the real study state) and ``data/experiment1/main/`` are
  never listed, opened or copied.
* While the test-mode server runs: the program files and the repository-tracked configuration
  through the root's links (``config/``, ``eeg/`` including ``eeg/operational_qc/records``,
  ``experiment_manifests/``, ``static/``, ``vr/``, the preregistration text) and git metadata --
  the frozen build, never the real ``data/`` or ``.w/`` store. Copied records that hold an
  absolute path into the source store are read from the root instead (the timing-check
  publication: ``TechnicalValidationWorkflowService.result_authority``); the SD matcher
  derives every Run folder from where the record lies, not from a stored ``run_dir``.

The test freeze (pressed inside the root) is built by the same code as the real one; the
``main_test_mode: true`` label sits on the study-state record and its journal event, OUTSIDE
``record_refs`` and so outside the freeze record's own digest, which is computed exactly as
in real mode (eeg-review E5: documented, the digest is not changed).

Nothing here changes admission, the attempt registry, slots, the Main start preflight,
QC or the Main campaign engine. One rule reads the switch elsewhere (PM pm348 item 1): the
smallest Main planned count is 2 in test mode instead of 8 (``eeg.run_count.main_planned_minimum_runs``).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

MAIN_TEST_MODE_ENV = "EEG_MAIN_TEST_MODE"
MAIN_TEST_ROOT_ENV = "EEG_MAIN_TEST_ROOT"
BANNER_TEXT = "MAIN TEST MODE: technical validation, not study data"
STAMP_FIELD = "main_test_mode"
DEFAULT_ROOT_NAME = "main_test_root"
CLEANUP_SCRIPT = "tools/data_cleanup/cleanup_main_test_root.sh"
ROOT_MARKER_NAME = ".main_test_root.json"
SEED_MANIFEST_NAME = ".main_test_root_seed.json"
DATA_MARKER_NAME = "MAIN_TEST_MODE_DATA.json"
ROOT_MARKER_SCHEMA = "main_test_root.v1"
DATA_MARKER_SCHEMA = "main_test_mode_data.v1"

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

#: Runtime folders the test root owns as real directories (never symlinks to the repo).
#: ``data`` and ``.w`` hold the selective copy (:data:`SEED_RULES`); the rest start empty.
COPIED_STATE_DIRS = ("data", ".w")
FRESH_STATE_DIRS = ("logs", ".artifacts", "retained", "local_review", "tmp", "runtime", "temp", "archive")
#: Repository entries never linked into the test root.
NEVER_LINKED = frozenset({".git", DEFAULT_ROOT_NAME, ".pytest_cache"})

_ON = frozenset({"1", "true", "yes", "on"})
_OFF = frozenset({"", "0", "false", "no", "off"})


class MainTestModeError(RuntimeError):
    """The switch, the working directory or the test root disagree; nothing is started."""


@dataclass(frozen=True)
class MainTestMode:
    """The boot-time value. Frozen: nothing can change it after the server starts."""

    enabled: bool
    root: str | None = None

    def to_status(self) -> dict:
        return {
            STAMP_FIELD: self.enabled,
            "banner_text": BANNER_TEXT if self.enabled else None,
            "test_root": self.root,
            "chosen_at": "server start (command line); never changed at runtime",
        }


DISABLED = MainTestMode(enabled=False, root=None)
_BOOT_LOCK = threading.Lock()
_BOOTED: MainTestMode | None = None


def parse_switch(value: str | None) -> bool:
    text = str(value or "").strip().lower()
    if text in _ON:
        return True
    if text in _OFF:
        return False
    raise MainTestModeError(
        f"{MAIN_TEST_MODE_ENV}={value!r} is not understood; use 1 (test mode) or leave it unset"
    )


def configured_root(environ: Mapping[str, str] | None = None, repository_root: Path = REPOSITORY_ROOT) -> Path:
    """The one test root: ``<repo>/main_test_root`` unless ``EEG_MAIN_TEST_ROOT`` names another
    folder INSIDE the repository (used by the tests). Never the repository itself or a live store."""

    env = os.environ if environ is None else environ
    repo = Path(repository_root).resolve()
    raw = str(env.get(MAIN_TEST_ROOT_ENV) or "").strip()
    root = (Path(raw) if raw else repo / DEFAULT_ROOT_NAME).resolve()
    if root == repo or repo not in root.parents:
        raise MainTestModeError(f"The Main test root must be a folder inside the repository: {root}")
    for live in ("data", ".w", "config", "eeg", "static", "logs", ".git"):
        live_path = repo / live
        if root == live_path or live_path in root.parents:
            raise MainTestModeError(f"The Main test root must not be inside the live {live}/ folder: {root}")
    return root


def read_root_marker(root: Path) -> dict | None:
    try:
        value = json.loads((Path(root) / ROOT_MARKER_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("schema_version") != ROOT_MARKER_SCHEMA:
        return None
    return value


def resolve(
    environ: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    repository_root: Path = REPOSITORY_ROOT,
) -> MainTestMode:
    """Decide the mode from the environment and the working directory. Pure; writes nothing."""

    env = os.environ if environ is None else environ
    here = Path(cwd if cwd is not None else Path.cwd()).resolve()
    enabled = parse_switch(env.get(MAIN_TEST_MODE_ENV))
    if not enabled:
        if (here / ROOT_MARKER_NAME).exists() or (here / "data" / DATA_MARKER_NAME).exists():
            raise MainTestModeError(
                f"This folder is the Main test root ({here}); a real-mode server never runs on it. "
                "Start with ./start.sh --main-test-mode, or start from the repository folder."
            )
        return DISABLED
    root = configured_root(env, repository_root)
    if here != root:
        raise MainTestModeError(
            f"Main test mode must run inside its test root {root}, not {here}. "
            "Start it with ./start.sh --main-test-mode."
        )
    if read_root_marker(root) is None or not (root / "data" / DATA_MARKER_NAME).is_file():
        raise MainTestModeError(
            f"{root} is not a seeded Main test root (marker missing). "
            "Run: python -m eeg.main_test_mode seed"
        )
    return MainTestMode(enabled=True, root=str(root))


def boot(environ: Mapping[str, str] | None = None, cwd: Path | None = None) -> MainTestMode:
    """Read the switch ONCE for this process. A second call returns the same value, or
    refuses if it would differ: the mode cannot change while the server runs."""

    global _BOOTED
    value = resolve(environ, cwd)
    with _BOOT_LOCK:
        if _BOOTED is None:
            _BOOTED = value
        elif _BOOTED != value:
            raise MainTestModeError("Main test mode was already chosen at server start and cannot change")
        return _BOOTED


def ensure_drop_zone(mode: MainTestMode) -> Path | None:
    """Item B3 (4-5 Dec sitting): in test mode, create the test root's own SD drop-zone folder
    (``<test root>/data/sd_dropzone``, the folder the test-mode server reads card files from) at
    startup, so it exists to be found before the first import. Idempotent; real mode: nothing, ``None``."""

    if not mode.enabled or not mode.root:
        return None
    # eeg-review F5: the drop-zone service's own path rule (``SDDropzoneService.dropzone_dir``), not a copy.
    from eeg.protocols.sd_dropzone import SDDropzoneService

    folder = SDDropzoneService(data_dir=Path(mode.root) / "data").dropzone_dir
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def current() -> MainTestMode:
    """The boot value, or real mode when this process never booted the server (CLI, tests)."""

    return _BOOTED if _BOOTED is not None else DISABLED


# --- stamping -----------------------------------------------------------------------------


def data_says_test_mode(data_root: str | Path | None) -> bool:
    """True when ``data_root`` is (inside) a Main test root's data folder."""

    if data_root is None:
        return False
    try:
        start = Path(data_root).resolve()
    except OSError:
        return False
    for folder in (start, *start.parents):
        if (folder / DATA_MARKER_NAME).is_file():
            return True
    return False


def records_say_test_mode(records: Iterable[Any]) -> bool:
    return any(isinstance(item, Mapping) and item.get(STAMP_FIELD) is True for item in records)


def applies(*, data_root: str | Path | None = None, sources: Iterable[Any] = ()) -> bool:
    """The one stamping rule: this server is in test mode, OR the data folder is a test
    root's, OR any source record already carries the stamp."""

    return current().enabled or data_says_test_mode(data_root) or records_say_test_mode(sources)


def stamp(record: dict, *, data_root: str | Path | None = None, sources: Iterable[Any] = ()) -> dict:
    """Add ``main_test_mode: true`` to ``record`` (in place, returned) when :func:`applies`.
    In real mode with real data the record is returned unchanged, byte for byte."""

    if applies(data_root=data_root, sources=sources):
        record[STAMP_FIELD] = True
    return record


def is_stamped(record: Any) -> bool:
    return isinstance(record, Mapping) and record.get(STAMP_FIELD) is True


def banner_html(record: Mapping[str, Any]) -> str:
    """The report/export header line for a stamped record; '' otherwise."""

    if not is_stamped(record):
        return ""
    return (
        '<div class="main-test-mode-banner" role="alert" style="background:#7a0000;color:#fff;'
        'font-weight:700;padding:8px 12px;text-align:center">' + BANNER_TEXT + "</div>"
    )


def banner_lines(record: Mapping[str, Any]) -> list[str]:
    return [f"**{BANNER_TEXT}**", ""] if is_stamped(record) else []


# --- write guards for files outside the test root -----------------------------------------


def refuse_repository_write(what: str) -> None:
    """The few writers anchored to the repository (not the working directory) refuse in test
    mode, so the frozen build's own files are never changed by a test."""

    if current().enabled:
        raise MainTestModeError(
            f"MAIN TEST MODE: {what} is part of the frozen build and is never changed in test mode"
        )


# --- static pages --------------------------------------------------------------------------

#: The headset stimulus page is served byte-identical to real Main: what the headset shows
#: is the thing under test.
UNBANNERED_PAGES = frozenset({"vr.html"})
_PAGE_BANNER = (
    '<div id="main-test-mode-banner" role="alert" style="position:fixed;top:0;left:0;right:0;'
    'z-index:2147483647;background:#7a0000;color:#fff;font:700 15px/1.4 sans-serif;'
    'text-align:center;padding:6px 8px;pointer-events:none">' + BANNER_TEXT + "</div>"
    '<div style="height:32px" aria-hidden="true"></div>'
)


def page_with_banner(name: str, html: str) -> str:
    if not current().enabled or name in UNBANNERED_PAGES:
        return html
    lower = html.lower()
    index = lower.find("<body")
    if index < 0:
        return _PAGE_BANNER + html
    end = lower.find(">", index)
    return html[: end + 1] + _PAGE_BANNER + html[end + 1 :]


# --- seeding -------------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


#: What a real Main admission reads, and so the ONLY things the seed copies (PM pm160 follow-up:
#: never raw recordings, SD files, extraction outputs, reports, analyses or logs). Each rule is
#: (path under the repository, mode):
#:   "tree"     every regular file under it (small record stores);
#:   "files"    only the regular files directly in that folder (not its sub-folders);
#:   "json"     only *.json directly in that folder;
#:   "records"  every *.json / *.jsonl below it, except inside raw/, sd_card/, screenshots/,
#:              extraction/ and extractions/ folders (attempt manifests, QC and SD-session
#:              records, campaign records; never recordings or derived arrays).
#: Who reads what: study state + freeze record (data/acquisition, Experiment1StudyState);
#: signature, approvals, technical-validation set, timing-check workflows (.w/
#: investigator_validation, .w/technical_validation_workflows, InvestigatorValidationService,
#: protocol_signing); contact, headset-response-check, impedance and quality-limits sample
#: records (data/operational_qc, protocol_signing, eeg.operational_qc.contact_record,
#: vr.refresh_response_check); boundary/pair-repeat state, campaign state and headset health
#: (data/*.json[l], eeg.protocol_execution.boundary_contact); the headset preparation marker
#: (data/vr_diagnostics/headset_preparation.json); the attempt registry and the TV attempts'
#: records (data/experiment1, ResearchProvenanceStore, technical_validation_workflows).
SEED_RULES: tuple[tuple[str, str], ...] = (
    (".w", "tree"),
    # pm248: NOT data/acquisition (the real study state, its journal, set-aside copies and the
    # planned-count choice): never listed, opened or copied. NOT data/experiment1/main (real Main
    # Runs belong to the real study state, which the test root does not share).
    ("data/operational_qc", "tree"),
    ("data/_cms", "tree"),
    ("data", "files"),
    ("data/vr_diagnostics", "json"),
    ("data/experiment1", "files"),
    ("data/experiment1/technical_validation", "records"),
)
#: Named so the operator page and the report can say what is NOT copied.
NOT_SEEDED = (
    "data/acquisition/ (the real study state: never read, pm248)",
    "data/experiment1/main/ (real Main Runs)",
    "data/experiment1/*/**/raw/ (recordings)", "data/sd_dropzone/ (SD files)",
    "**/derived/extraction/ (extraction outputs)", "data/experiment1/pipeline_test/",
    "data/reports/", "data/analyses/", "data/derived/", "data/hardware_session_*/",
    "data/diagnostics_calibration/", "data/vr_diagnostics/ screenshots and ADB log",
    "logs/",
)
_SKIPPED_DIRS = frozenset({"raw", "sd_card", "screenshots", "extraction", "extractions"})
_RECORD_SUFFIXES = frozenset({".json", ".jsonl"})
_NEVER_COPIED = frozenset({".backend_instance.lock"})
REAL_STUDY_STATE_NOTE = "not read, not copied (pm248)"


def seed_selection(repository_root: Path) -> list[tuple[str, int]]:
    """``(path relative to the repository, size)`` for every file the seed copies. Reads names
    and sizes only (no file content)."""

    repo = Path(repository_root)
    chosen: dict[str, int] = {}

    def take(path: Path) -> None:
        if path.is_symlink() or not path.is_file() or path.name in _NEVER_COPIED or path.name.endswith(".lock"):
            return
        chosen[path.relative_to(repo).as_posix()] = path.lstat().st_size

    for rel, mode in SEED_RULES:
        base = repo / rel
        if base.is_symlink() or not base.is_dir():
            continue
        if mode in {"files", "json"}:
            for entry in base.iterdir():
                if mode == "files" or entry.suffix == ".json":
                    take(entry)
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            if mode == "records":
                dirnames[:] = [name for name in dirnames if name not in _SKIPPED_DIRS]
            dirnames[:] = [name for name in dirnames if not (Path(dirpath) / name).is_symlink()]
            for name in filenames:
                if mode == "records" and Path(name).suffix not in _RECORD_SUFFIXES:
                    continue
                take(Path(dirpath) / name)
    return sorted(chosen.items())


def seed_test_root(
    *,
    repository_root: Path = REPOSITORY_ROOT,
    root: Path | None = None,
    environ: Mapping[str, str] | None = None,
    reserve_bytes: int = 2 * 1024**3,
    free_bytes: int | None = None,
) -> dict:
    """Create the test root by COPYING only the records Main admission reads
    (:data:`SEED_RULES`), linking every source entry, and writing the markers and the seed
    manifest. The real study state is never read (pm248): whatever phase the real store is in
    makes no difference; the test root has no study state (development) until the researcher
    presses the (throwaway) freeze inside it. Refuses, writing nothing, if the root already
    exists or free disk is below the copy size + 2 GiB."""

    repo = Path(repository_root).resolve()
    target = Path(root).resolve() if root is not None else configured_root(environ, repo)
    if target.exists() or target.is_symlink():
        raise MainTestModeError(f"{target} already exists; clean it up first ({CLEANUP_SCRIPT})")
    selection = seed_selection(repo)
    needed = sum(size for _rel, size in selection)
    available = shutil.disk_usage(repo).free if free_bytes is None else free_bytes
    if available < needed + reserve_bytes:
        raise MainTestModeError(
            f"Not enough free disk to copy the Main admission records: need {needed + reserve_bytes} "
            f"bytes ({needed} + 2 GiB reserve), have {available}"
        )
    target.mkdir(parents=False)
    linked: list[str] = []
    try:
        for name in ("data", ".w", *FRESH_STATE_DIRS):
            (target / name).mkdir(exist_ok=True)
        for rel, _size in selection:
            destination = target / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(repo / rel, destination)  # copy, never move, never link
        skip = set(COPIED_STATE_DIRS) | set(FRESH_STATE_DIRS) | NEVER_LINKED | {target.name}
        for entry in sorted(repo.iterdir(), key=lambda p: p.name):
            if entry.name in skip or entry.name.startswith(".t") or entry.resolve() == target:
                continue
            (target / entry.name).symlink_to(entry)
            linked.append(entry.name)
        created_at = _now()
        seed_manifest = {
            "schema_version": "main_test_root_seed.v1",
            "created_at": created_at,
            "repository_root": str(repo),
            "rules": [{"path": rel, "mode": mode} for rel, mode in SEED_RULES],
            "not_seeded": list(NOT_SEEDED),
            "file_count": len(selection),
            "byte_count": needed,
            "files": [{"path": rel, "byte_size": size} for rel, size in selection],
        }
        (target / SEED_MANIFEST_NAME).write_text(json.dumps(seed_manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        marker = {
            "schema_version": ROOT_MARKER_SCHEMA,
            STAMP_FIELD: True,
            "text": BANNER_TEXT,
            "created_at": created_at,
            "repository_root": str(repo),
            "test_root": str(target),
            "copied_from_real_store": {"files": len(selection), "bytes": needed, "manifest": SEED_MANIFEST_NAME},
            "real_study_state": REAL_STUDY_STATE_NOTE,
            "study_state": "own, inside the test root; starts empty (development); any freeze in it is a test freeze",
            "linked_read_only_entries": linked,
        }
        (target / "data" / DATA_MARKER_NAME).write_text(
            json.dumps({"schema_version": DATA_MARKER_SCHEMA, STAMP_FIELD: True, "text": BANNER_TEXT,
                        "created_at": created_at}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (target / ROOT_MARKER_NAME).write_text(json.dumps(marker, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except Exception:
        # Only what this call created: links are unlinked, never followed.
        for entry in target.iterdir():
            if entry.is_symlink():
                entry.unlink()
        shutil.rmtree(target, ignore_errors=True)
        raise
    return marker


# --- D-157 test-mode End (port of febe0959 to the current Main engine, Option 1 pm302) ----------------------------------------
#
# P:81: the test sitting (of up to 8 Runs)'s results are deleted when the test is complete and the
# stamped test-mode report is kept. P:111: a person may end a PAUSED Main collection. PM pm348 item 1 and
# pm349 (replacing methodology pm293 s3's 8-Run rule): test mode allows any even planned count from 2 to 8;
# the stamped End report is attachable to the registration whatever the count; it is titled complete when
# every planned Run is accepted and INCOMPLETE, with the planned and accepted counts, when the sitting was
# stopped before its planned count; the evidence copy is operational records only (no recordings, spectra
# or analysis outputs); the L77 board-rate re-check runs before clean-up.
# End never deletes: it writes the stamped End report, the evidence manifest and a clean-up request;
# the clean-up (tools/data_cleanup/cleanup_main_test_root.sh) runs after the server has stopped.

TEST_END_SCHEMA = "main_test_mode_end.v1"
TEST_END_DIRNAME = "main_test_end"
CLEANUP_REQUEST_NAME = "main_test_cleanup_request.json"
EVIDENCE_MANIFEST_NAME = "evidence_manifest.json"
END_REPORT_NAME = "end_report.json"
#: P:81: the registered test sitting is of up to 8 Runs (pm349: test mode allows any even planned count
#: from 2 to 8; eeg.run_count.main_planned_maximum_runs reads this).
PREREGISTERED_TEST_RUN_COUNT = 8
DECLARED_RATES_CHECK_LOG = "logs/declared_rates_check.log"
#: The End-availability rule (P:111 real Main only while paused; D-157 a test collection also
#: when complete) lives with the engine: ``MainCollectionController.end_collection``
#: (``allow_complete``) on the current Main engine (Option 1, pm302).
#: Never part of the evidence copy (recordings, card files, spectra, analysis and report outputs).
_NOT_EVIDENCE_DIRS = _SKIPPED_DIRS | frozenset({"analysis", "spectra", "features", "reports", "report", TEST_END_DIRNAME})
_EVIDENCE_SUFFIXES = _RECORD_SUFFIXES | frozenset({".log", ".csv"})


def test_end_outcome(*, planned: int, accepted: int) -> dict:
    """The ended test sitting's title and attach flag (PM pm348 item 1, pm349 F1).

    Attachable to the registration whatever the planned count (test mode allows 2 to 8). Titled complete
    when every planned Run is accepted; titled INCOMPLETE, with the planned and accepted counts, when the
    sitting was stopped before its planned count. A record planned above 8 (not bookable in test mode) is
    not attached, and its title says why."""

    planned, accepted = int(planned), int(accepted)
    complete = planned > 0 and accepted >= planned
    attach = 0 < planned <= PREREGISTERED_TEST_RUN_COUNT
    if complete:
        title = (f"MAIN TEST MODE: complete test sitting, all {planned} planned Runs accepted "
                 "(technical validation, not study data)")
    else:
        title = (
            f"MAIN TEST MODE: INCOMPLETE test sitting ({accepted} of {planned} planned Runs accepted; "
            "stopped before its planned count). Technical validation, not study data."
        )
    if planned > PREREGISTERED_TEST_RUN_COUNT:
        title += (f" More than {PREREGISTERED_TEST_RUN_COUNT} Runs were planned, so this sitting is not "
                  "attached to the registration.")
    return {
        "test_sitting_complete": complete,
        "attach_to_registration": attach,
        "title": title,
        "planned_run_count": planned,
        "accepted_runs": accepted,
    }


def operational_evidence(data_root: Path) -> list[dict]:
    """Operational records under ``data_root`` (attempt records, logs, contact history, QC verdicts,
    End records): record/log files only, never under recording, card, spectra, analysis or report
    folders. Each with its sha256 and size."""

    from eeg.contracts.canonical_json import file_sha256

    root = Path(data_root)
    items = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if path.is_symlink() or not path.is_file() or path.suffix not in _EVIDENCE_SUFFIXES:
            continue
        if any(part in _NOT_EVIDENCE_DIRS for part in relative.parts[:-1]):
            continue
        items.append({"path": relative.as_posix(), "bytes": path.stat().st_size, "sha256": file_sha256(path)})
    return items


def write_test_end_package(
    data_root: str | Path,
    *,
    end_record: Mapping[str, Any],
    planned: int,
    accepted: int,
    attempts: Iterable[Mapping[str, Any]] = (),
) -> dict:
    """D-157: at a test-mode End, write the stamped End report, the operational evidence manifest
    and the clean-up request. Refuses (writes nothing) unless ``data_root`` is a test root's data
    folder. Deletes nothing; returns the paths written."""

    data_root = Path(data_root)
    if not data_says_test_mode(data_root):
        raise MainTestModeError("Test-mode End refused: this data folder is not a Main test root's.")
    outcome = test_end_outcome(planned=planned, accepted=accepted)
    folder = data_root / TEST_END_DIRNAME / _now().replace(":", "").replace("-", "")
    folder.mkdir(parents=True, exist_ok=False)
    evidence = operational_evidence(data_root)
    manifest = {"schema_version": TEST_END_SCHEMA, STAMP_FIELD: True, "operational_records_only": True,
                "files": evidence}
    report = {
        "schema_version": TEST_END_SCHEMA,
        STAMP_FIELD: True,
        "technical_validation": True,
        "report_kind": "operational_test_report",
        **outcome,
        "end_record": dict(end_record),
        "attempts": [dict(item) for item in attempts],
        "written_at": _now(),
    }
    request = {
        "schema_version": TEST_END_SCHEMA,
        STAMP_FIELD: True,
        "requested_at": _now(),
        "end_report": (folder / END_REPORT_NAME).relative_to(data_root).as_posix(),
        "evidence_manifest": (folder / EVIDENCE_MANIFEST_NAME).relative_to(data_root).as_posix(),
        "test_sitting_complete": outcome["test_sitting_complete"],
        "before_clean_up": [
            f"the board-rate re-check (python -m tools.declared_rates check) is captured to "
            f"{DECLARED_RATES_CHECK_LOG} and says WITHIN (P:77)",
            "the End report and every file in the evidence manifest are copied out with verified sha256",
        ],
        "clean_up_by": CLEANUP_SCRIPT,
        "runs_inside_server": False,
    }
    for name, value in ((EVIDENCE_MANIFEST_NAME, manifest), (END_REPORT_NAME, report)):
        (folder / name).write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
    (data_root / CLEANUP_REQUEST_NAME).write_text(json.dumps(request, indent=2, sort_keys=True), encoding="utf-8")
    return {
        "end_report": str(folder / END_REPORT_NAME),
        "evidence_manifest": str(folder / EVIDENCE_MANIFEST_NAME),
        "clean_up_request": str(data_root / CLEANUP_REQUEST_NAME),
        **outcome,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m eeg.main_test_mode")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("seed", help="create the Main test root by copying only the Main admission records")
    sub.add_parser("where", help="print the configured Main test root")
    sub.add_parser("plan", help="print what the seed would copy (names and sizes only; copies nothing)")
    args = parser.parse_args(argv)
    try:
        if args.command == "where":
            print(configured_root())
            return 0
        if args.command == "plan":
            selection = seed_selection(REPOSITORY_ROOT)
            print(json.dumps({"file_count": len(selection), "byte_count": sum(s for _r, s in selection),
                              "rules": [list(rule) for rule in SEED_RULES], "not_seeded": list(NOT_SEEDED)}, indent=2))
            return 0
        marker = seed_test_root()
    except MainTestModeError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({key: marker[key] for key in ("test_root", "copied_from_real_store", "real_study_state")}, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
