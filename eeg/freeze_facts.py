"""Live facts for the Experiment 1 preregistration freeze record (M1, pm135 item 3).

:func:`collect_freeze_facts` reads, without writing anything, every value the
PREREGISTRATION_FROZEN record computes (``eeg.acquisition.study_state.
build_freeze_record``): the git HEAD, the release version (the committed root
``VERSION`` file, pm148), the preregistration file's sha256 (information only,
pm154; ``None`` when the file is absent), the runtime fingerprint, one source-archive
digest per pipeline component, the dependency-lock digest, the policy and schema
identities, the current signed technical-validation set, the study-config
quality-limits record, the impedance/contact approvals, and the hardware
identities from the current protocol signature and the connected devices.

Every read is defensive: a value the live setup cannot give is ``None`` (the
builder then lists it as missing and refuses), never a guess. Nothing here
touches ``config/``, ``experiment_manifests/`` or ``data/`` for writing.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256
from eeg.contracts.report_authority import DONGLE_FIRMWARE_NOT_AVAILABLE_REASON, NOT_AVAILABLE
from eeg.contracts.study_state import (
    METHODOLOGY_FILE,
    PREREGISTRATION_NOT_PRESENT_REASON,
    STUDY_STATE_POLICY_ID,
)
from eeg.runtime_fingerprint import read_runtime_fingerprint

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

# The sources of each pipeline component the checkpoint lists
# ("acquisition/extraction/analysis/reporting software commit and archive
# digest"). A one-directory component keeps the existing archive shape
# (eeg.analysis.provenance.source_archive_provenance: the package's own *.py
# files by name, + sha256 + size, canonical JSON), so "analysis" equals that
# function. Acquisition (PM ruling pm136) covers eeg/acquisition/, eeg/protocols/
# and eeg/board.py, and (pm137 (B), review F6) eeg/protocol_execution/ (the
# conductor that drives a Run); reporting (pm137 (B)) adds the decision registry
# and the HTML-to-PDF script the report renders with. A multi-source component
# lists its files by repository path.
SOURCE_ARCHIVE_COMPONENT_SOURCES: dict[str, tuple[str, ...]] = {
    "acquisition": ("eeg/acquisition", "eeg/protocols", "eeg/protocol_execution", "eeg/board.py"),
    "extraction": ("eeg/extraction",),
    "analysis": ("eeg/analysis",),
    "reporting": ("eeg/reports", "eeg/reports/decision_registry.yaml", "eeg/reports/html_to_pdf.js"),
}
SOURCE_ARCHIVE_COMPONENT_DIRS = {
    name: sources[0] for name, sources in SOURCE_ARCHIVE_COMPONENT_SOURCES.items() if len(sources) == 1
}

DEPENDENCY_LOCK_GLOBS = ("requirements*.lock.txt", ".python-version")


def _file_row(path: Path, relative_path: str) -> dict:
    return {"relative_path": relative_path, "byte_sha256": file_sha256(path), "byte_size": path.stat().st_size}


def component_source_archive(package_dir: Path) -> dict:
    """The ``phase7b_source_archive.v1`` archive record of one package directory."""

    files = [_file_row(path, path.name) for path in sorted(Path(package_dir).glob("*.py"))]
    value = {"schema_version": "phase7b_source_archive.v1", "files": files}
    value["source_archive_digest"] = canonical_json_sha256(value)
    return value


def component_source_archive_for(repository: Path, sources: tuple[str, ...]) -> dict:
    """The archive record of one component's ``sources`` (directories: their own
    ``*.py``; files: themselves). One directory keeps the phase7b shape; several
    sources list every file by its repository path."""

    root = Path(repository)
    if len(sources) == 1 and (root / sources[0]).is_dir():
        return component_source_archive(root / sources[0])
    paths: set[Path] = set()
    for source in sources:
        target = root / source
        if target.is_dir():
            paths.update(target.glob("*.py"))
        elif target.is_file():
            paths.add(target)
        else:
            raise FileNotFoundError(str(target))
    files = [_file_row(path, path.relative_to(root).as_posix()) for path in sorted(paths)]
    value = {"schema_version": "experiment1_freeze_source_archive.v1", "sources": list(sources), "files": files}
    value["source_archive_digest"] = canonical_json_sha256(value)
    return value


def source_archive_digests(repository: Path = REPOSITORY_ROOT) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for name, sources in SOURCE_ARCHIVE_COMPONENT_SOURCES.items():
        try:
            record = component_source_archive_for(Path(repository), sources)
            out[name] = record["source_archive_digest"] if record["files"] else None
        except OSError:
            out[name] = None
    return out


def dependency_lock_digest(repository: Path = REPOSITORY_ROOT) -> str | None:
    """sha256 (canonical JSON) over the pinned lock files and ``.python-version``."""

    root = Path(repository)
    paths = sorted({path for pattern in DEPENDENCY_LOCK_GLOBS for path in root.glob(pattern)})
    if not paths:
        return None
    try:
        value = {
            "schema_version": "experiment1_freeze_dependency_lock.v1",
            "files": [
                {"relative_path": path.relative_to(root).as_posix(), "byte_sha256": file_sha256(path)}
                for path in paths
            ],
        }
    except OSError:
        return None
    return canonical_json_sha256(value)


def untracked_archive_sources(repository: Path = REPOSITORY_ROOT) -> list[str] | None:
    """Every ``*.py`` an archive would include that is NOT tracked by git
    (untracked or ignored), by repository path; ``None`` when git cannot say.

    The archives are a ``*.py`` glob of the working tree while the runtime
    dirty check reads tracked files only, so such a file would enter the frozen
    digest without being in the commit (F5, eeg-review of PR #745). The freeze
    refuses instead, so an archive always reproduces from the frozen commit
    and keeps the analysis-side ``phase7b_source_archive.v1`` shape."""

    root = Path(repository)
    # A source with a file suffix is a listed file (board.py, decision_registry.yaml,
    # html_to_pdf.js), tracked or not by itself; the rest are directories.
    directories = sorted({
        source for sources in SOURCE_ARCHIVE_COMPONENT_SOURCES.values() for source in sources
        if not Path(source).suffix
    })
    files = sorted({
        source for sources in SOURCE_ARCHIVE_COMPONENT_SOURCES.values() for source in sources
        if Path(source).suffix
    })
    try:
        # The repository must be the git top level itself (a directory inside
        # some other checkout cannot say what ITS commit tracks).
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=root, capture_output=True, text=True, check=False,
        )
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != root.resolve():
            return None
        result = subprocess.run(
            ["git", "ls-files", "--others", "-z", "--", *directories, *files],
            cwd=root, capture_output=True, text=True, check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    stray = []
    for path in filter(None, result.stdout.split("\0")):
        parent, _, name = path.rpartition("/")
        # The archives take each directory's own *.py (not recursive).
        if path in files or (parent in directories and name.endswith(".py")):
            stray.append(path)
    return sorted(stray)


def git_head(repository: Path = REPOSITORY_ROOT) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repository, capture_output=True, text=True, check=False,
        )
    except OSError:
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and len(value) == 40 else None


#: pm148: the release version is the root VERSION file (the human researcher:
#: "I think this should be fetched automatically from some metadata file").
#: Outside the runtime-fingerprint paths (eeg.runtime_fingerprint.RUNTIME_PATHSPECS),
#: so editing it never changes the runtime fingerprint; the freeze record
#: digest is what binds it.
RELEASE_VERSION_FILE = "VERSION"


def _version_text(raw: bytes | None) -> str | None:
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return repr(raw[:80])
    # One trailing line break is the file's own; anything else is kept, so a
    # stray space or a second line fails the shape check instead of being hidden.
    return text[:-2] if text.endswith("\r\n") else text[:-1] if text.endswith("\n") else text


def read_release_version(repository: Path = REPOSITORY_ROOT) -> dict:
    """The release version the freeze records, from the root VERSION file. Read only.

    ``release_version`` is the content committed at HEAD (``git show
    HEAD:./VERSION``; one trailing line break dropped), ``None`` when HEAD has no
    VERSION or git cannot say. ``release_version_uncommitted`` is True when the
    working copy differs from that committed content (edited, deleted, or created
    but not committed): the freeze then refuses (``freeze_version_not_committed``).
    The shape (MAJOR.MINOR.PATCH) is checked by the builder. No git tag is read."""

    root = Path(repository)
    committed: bytes | None = None
    try:
        result = subprocess.run(
            # ``./``: the file in ``repository`` itself (never a parent repository's).
            ["git", "show", f"HEAD:./{RELEASE_VERSION_FILE}"], cwd=root, capture_output=True, check=False,
        )
        if result.returncode == 0:
            committed = result.stdout
    except OSError:
        committed = None
    path = root / RELEASE_VERSION_FILE
    try:
        working = path.read_bytes() if path.is_file() else None
    except OSError:
        working = b""  # unreadable: never equal to a committed file
    return {
        "release_version": _version_text(committed),
        "release_version_uncommitted": working != committed,
    }


def preregistration_digest_facts(repository: Path = REPOSITORY_ROOT) -> dict:
    """The preregistration file's sha256, recorded in the freeze for information only.

    pm154 (the human researcher): the file is a reference the crew files on OSF,
    not part of the build; the software works without it. So this never refuses:
    an absent or unreadable file is ``None`` with the reason ``"file not present"``.
    """

    try:
        digest = file_sha256(Path(repository) / METHODOLOGY_FILE)
    except OSError:
        return {"preregistration_digest": None, "preregistration_digest_reason": PREREGISTRATION_NOT_PRESENT_REASON}
    return {"preregistration_digest": digest, "preregistration_digest_reason": None}


def policy_and_schema_identities(problems: list[str] | None = None) -> list[str]:
    from eeg.analysis.provenance import schema_provenance
    from eeg.analysis.scientific_policy import SCIENTIFIC_ANALYSIS_POLICY_ID
    from eeg.research_provenance import RUN_MANIFEST_SCHEMA
    from eeg.sequence_allocation import ALLOCATION_SCHEMA_VERSION

    identities = [STUDY_STATE_POLICY_ID, ALLOCATION_SCHEMA_VERSION, RUN_MANIFEST_SCHEMA,
                  str(SCIENTIFIC_ANALYSIS_POLICY_ID)]
    try:
        schemas = schema_provenance()
        identities.append(f"{schemas['schema_version']}:{schemas['schema_set_digest']}")
    except OSError as exc:
        # F7: never a silent drop -- the freeze refuses on an unreadable schema set.
        if problems is not None:
            problems.append(f"The schema set could not be read ({type(exc).__name__}: {exc})")
    return identities


def _chain(obj: Any, *names: str) -> Any:
    for name in names:
        if obj is None:
            return None
        obj = getattr(obj, name, None)
    return obj


def _technical_validation_set(validation: Any) -> dict:
    if validation is None:
        return {"current": False, "approval_record": None}
    try:
        record = validation.current_technical_validation_set()
    except Exception:  # noqa: BLE001 -- fail closed
        record = None
    if not isinstance(record, dict):
        return {"current": False, "approval_record": None}
    return {"current": True, "approval_record": record.get("approval_id"),
            "approved_timestamp": record.get("approved_timestamp")}


def _impedance_contact(validation: Any, problems: list[str]) -> dict:
    out = {"method_id": None, "method_digest": None, "phantom_id": None, "phantom_digest": None}
    if validation is None:
        return out
    try:
        method = validation.current_approval("impedance_method")
        phantom = validation.current_approval("phantom_contact_policy")
    except Exception:  # noqa: BLE001
        return out
    if isinstance(method, dict):
        out["method_id"] = method.get("method_id")
        out["method_digest"] = method.get("candidate_digest")
        try:
            from eeg.impedance_method_authority import load_active_impedance_method_authority

            live = load_active_impedance_method_authority()["digest"]
        except Exception:  # noqa: BLE001
            live = None
        if live != out["method_digest"]:
            problems.append("The impedance method record no longer matches its signed approval digest")
    if isinstance(phantom, dict):
        out["phantom_id"] = phantom.get("policy_id")
        out["phantom_digest"] = phantom.get("candidate_digest")
        try:
            from eeg.phantom_impedance_policy import load_active_phantom_impedance_policy

            live = load_active_phantom_impedance_policy()["digest"]
        except Exception:  # noqa: BLE001
            live = None
        if live != out["phantom_digest"]:
            problems.append("The phantom contact policy record no longer matches its signed approval digest")
    return out


def _frozen_technical_thresholds(state: Any, bfm: Any, problems: list[str]) -> str | None:
    """``<record path>@<record digest>`` of the study-config quality-limits record,
    only when that block is ``source: technical_validation`` and its record
    validates against the live setup (Gate 6's own read)."""

    try:
        from eeg.operational_qc.qc_record import live_device_identity
        from eeg.study_config import load as load_study_config, operational_qc_threshold_authority

        document = load_study_config()
    except Exception:  # noqa: BLE001
        problems.append("The study configuration could not be read")
        return None
    block = document.get("operational_qc_thresholds") or {}
    record = block.get("record") or {}
    if block.get("source") != "technical_validation" or not record.get("path") or not record.get("digest"):
        return None
    source = _chain(state, "eeg_device", "state", "active_source")
    source = getattr(source, "value", source)
    try:
        authority = operational_qc_threshold_authority(
            document,
            eeg_source=str(source).lower() if isinstance(source, str) else None,
            live_identity=live_device_identity(state, bfm) if bfm is not None else None,
        )
    except Exception:  # noqa: BLE001
        authority = None
    if authority is None:
        problems.append("The study-config quality-limits record does not validate against the live setup")
        return None
    _display_rate_limit_problem(document, problems)
    return f"{record['path']}@{record['digest']}"


def _display_rate_limit_problem(document: Any, problems: list[str]) -> None:
    """Decision of 2026-11-29: the quality-limits record the freeze binds must carry the
    sixteenth limit (the display-rate limit) the press writes into it; a record made before
    has none and is named here, as the Main freeze names it."""

    try:
        from eeg.operational_qc.qc_record import display_rate_limit_from_config

        _value, refusal = display_rate_limit_from_config(document)
    except Exception as exc:  # noqa: BLE001
        refusal = f"The display-rate limit of the quality-limits record could not be read: {exc}."
    if refusal is not None:
        problems.append(refusal)


def _signature(state: Any, validation: Any) -> tuple[dict, dict]:
    # The same live currency rule the Main gate uses, with require_live=True:
    # with no live check wired the freeze refuses rather than trust the stored flag.
    # F1: currency alone is not Main eligibility -- the Main check
    # (signature_main_refusal: Main scope, hardware sources, nothing emulated) is
    # reported too, and the builder refuses unless it is None. pm154: the
    # preregistration digest the signature recorded is never judged.
    try:
        from eeg import protocol_signing

        latest = validation.latest_protocol_signature() if validation is not None else None
        reason = protocol_signing.live_signature_refusal(validation, latest, state=state, require_live=True)
        current = {"current": reason is None, "reason": reason,
                   "signature": dict(latest) if isinstance(latest, dict) else None}
    except Exception as exc:  # noqa: BLE001 -- fail closed
        current = {"current": False, "reason": f"{type(exc).__name__}", "signature": None}
    signature = current.get("signature") or {}
    content = ((signature.get("snapshot") or {}).get("content") or {}) if isinstance(signature, dict) else {}
    identity = content.get("device_identity") or {}
    try:
        from eeg import protocol_signing

        main_refusal = protocol_signing.signature_main_refusal(content)
    except Exception as exc:  # noqa: BLE001 -- fail closed
        main_refusal = f"The Main signature check failed ({type(exc).__name__})"
    return (
        {"current": current.get("current") is True, "reason": current.get("reason"),
         "signature_id": signature.get("signature_id") if isinstance(signature, dict) else None,
         "main_refusal": main_refusal},
        {"board_id": identity.get("board_identity"), "quest_serial": identity.get("headset_identity")},
    )


def _quest_build(state: Any) -> str | None:
    """``ro.build.fingerprint`` by ONE bounded, read-only getprop (F2): the
    preview must not run ``record_block()`` (it deletes and dumps on the headset)."""

    try:
        from eeg.headset_session import headset_build_fingerprint

        value = headset_build_fingerprint(getattr(state, "quest", None))
    except Exception:  # noqa: BLE001
        return None
    return value if isinstance(value, str) and value.strip() else None


def _quest_browser_version(state: Any) -> str | None:
    """The ``com.oculus.browser`` versionName by ONE bounded read-only
    ``dumpsys package`` (pm137 (A), review F4)."""

    try:
        from eeg import headset_session

        value = headset_session.headset_browser_version(getattr(state, "quest", None))
    except Exception:  # noqa: BLE001
        return None
    return value if isinstance(value, str) and value.strip() else None


def _active_source(device: Any) -> str | None:
    source = _chain(device, "state", "active_source")
    source = getattr(source, "value", source)
    return str(source).strip().lower() if isinstance(source, str) and source.strip() else None


def declared_display_rates_facts() -> dict:
    """pm256 (F): the declared display-rate record the freeze is made on. Read-only.

    Reads the record through its one loader (``eeg.analysis.declared_rates.
    load_declared_rates``, which validates it and fails closed). Returns
    ``{"valid": True, "record_id", "status", "record_digest"}``, or
    ``{"valid": False, "detail"}`` when the loader refuses or cannot be imported (the
    builder then refuses with ``declared_rates_invalid``); never raises.
    """

    try:
        from eeg.analysis.declared_rates import load_declared_rates

        rates = load_declared_rates()
        return {
            "valid": True,
            "record_id": getattr(rates, "record_id"),
            "status": getattr(rates, "status"),
            "record_digest": getattr(rates, "record_digest"),
        }
    except Exception as exc:  # noqa: BLE001 - any failure is a refusal, never a guess
        return {"valid": False, "detail": f"{type(exc).__name__}: {exc}"}


def collect_freeze_facts(state: Any, bfm: Any = None, repository: Path = REPOSITORY_ROOT) -> dict:
    """Read every live fact the freeze record needs. Writes nothing."""

    from eeg import main_test_mode

    problems: list[str] = []
    validation = getattr(state, "investigator_validation", None)
    runtime = read_runtime_fingerprint(Path(repository))
    boot = getattr(state, "backend_boot_identity", None)
    signature, signed = _signature(state, validation)
    try:
        firmware_identity = (bfm.configuration_status().get("firmware_identity") or {}) if bfm else {}
    except Exception:  # noqa: BLE001
        firmware_identity = {}
    firmware = firmware_identity.get("identity")
    stray = untracked_archive_sources(Path(repository))
    if stray is None:
        problems.append("git could not list the untracked files of the source-archive directories")
    elif stray:
        problems.append(
            "Untracked Python files would enter the source archives without being in the commit: "
            + ", ".join(stray)
        )
    try:
        dongle = (bfm.hardware_identity() or {}).get("dongle_usb_serial") if bfm else None
    except Exception:  # noqa: BLE001
        dongle = None
    return {
        "schema_version": "experiment1_freeze_facts.v1",
        "software_head": git_head(Path(repository)),
        # pm148: the release version from the committed root VERSION file.
        **read_release_version(Path(repository)),
        # pm154: recorded for information only; never a refusal.
        **preregistration_digest_facts(Path(repository)),
        "boot_source_commit": getattr(boot, "boot_source_commit", None),
        "runtime_fingerprint": runtime.fingerprint,
        "runtime_dirty": runtime.dirty,
        "boot_runtime_fingerprint": getattr(boot, "boot_runtime_fingerprint", None),
        "source_archive_digests": source_archive_digests(Path(repository)),
        "dependency_lock_digest": dependency_lock_digest(Path(repository)),
        "policy_and_schema_identities": policy_and_schema_identities(problems),
        "signature": signature,
        "technical_validation_set": _technical_validation_set(validation),
        "frozen_technical_thresholds": _frozen_technical_thresholds(state, bfm, problems),
        "impedance_contact": _impedance_contact(validation, problems),
        # F1: "established" only when the firmware query succeeded; a failed
        # query is "defaulted_unknown" with the literal identity UNKNOWN.
        "firmware_status": firmware_identity.get("status"),
        "hardware_identities": {
            "board_id": signed["board_id"],
            "firmware": firmware,
            "dongle_usb_serial": dongle,
            "quest_serial": signed["quest_serial"],
            "quest_build": _quest_build(state),
            "quest_browser_version": _quest_browser_version(state),
            "dongle_firmware": NOT_AVAILABLE,
            "dongle_firmware_reason": DONGLE_FIRMWARE_NOT_AVAILABLE_REASON,
        },
        "live_hardware": {
            "board_id": _chain(state, "eeg_device", "state", "hardware_identifier"),
            "quest_serial": _chain(state, "vr_device", "state", "hardware_identifier"),
            "quest_source": _active_source(getattr(state, "vr_device", None)),
        },
        # pm256 (F), contract R2: the declared display rates and whether this server runs
        # in Main test mode (the placeholder refusal applies outside test mode only).
        "declared_display_rates": declared_display_rates_facts(),
        "main_test_mode": main_test_mode.current().enabled is True,
        "problems": problems,
    }


__all__ = [
    "SOURCE_ARCHIVE_COMPONENT_DIRS", "SOURCE_ARCHIVE_COMPONENT_SOURCES", "collect_freeze_facts",
    "declared_display_rates_facts",
    "component_source_archive", "component_source_archive_for",
    "PREREGISTRATION_NOT_PRESENT_REASON", "RELEASE_VERSION_FILE", "dependency_lock_digest", "git_head",
    "policy_and_schema_identities", "preregistration_digest_facts",
    "read_release_version",
    "source_archive_digests",
    "untracked_archive_sources",
]
