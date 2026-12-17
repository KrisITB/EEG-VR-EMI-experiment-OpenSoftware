"""``python -m tools.registration_export`` (pm661, lane REGEXPORT).

The export reads the saved FROZEN study-state record and every record it binds, and writes
into a folder the user names: a short plain-language PDF, byte-for-byte copies of the JSON
records, and ``SHA256SUMS``. These tests build a SYNTHETIC frozen state in a temp dir
through the real study-state transitions (``tests.freeze_record_helpers``).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from eeg.acquisition.study_state import Experiment1StudyState
from eeg.analysis.declared_rates import RECORD_PATH as DECLARED_RATES_PATH, load_declared_rates
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.study_state import StudyPhase
from eeg.impedance_method_authority import ACTIVE_AUTHORITY_PATH, load_active_impedance_method_authority
from eeg.investigator_validation import SCHEMA_VERSION as VALIDATION_SCHEMA
from eeg.operational_qc.thresholds import (
    DISPLAY_RATE_LIMIT_COMPARISON,
    DISPLAY_RATE_LIMIT_UNIT,
    THRESHOLD_TABLE,
)
from eeg.phantom_impedance_policy import ACTIVE_POLICY_PATH, load_active_phantom_impedance_policy
from eeg.runtime_fingerprint import RUNTIME_PATHSPECS
from tests.freeze_record_helpers import frozen_record_refs, write_study_state_freeze

from tools.registration_export import main as export_main

REPO = Path(__file__).resolve().parents[1]
BASE_COMMIT = "3e0e034e"
LANE_COMMIT = "3788c03d"
COMMIT = "e" * 40
QC_RECORD_REL = "eeg/operational_qc/records/operational_qc_thresholds_record.json"
TV_APPROVAL = "technical_validation_set_approval:test"
SIGNER = "Test Signer"
SIGNED_AT = "2026-07-31T12:00:00+00:00"
SETTLING_S = 2.25
#: Distinct, recognisable values for the fifteen configured limits.
THRESHOLD_VALUES = {name: round(10.0 + index * 1.25, 3) for index, name in enumerate(THRESHOLD_TABLE)}
DISPLAY_LIMIT = 0.15


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _rig(tmp_path: Path, *, phase: str | None = "preregistration_frozen", data_dir: Path | None = None) -> dict:
    """A synthetic repository root (bound records), validation store and data root."""

    repo = tmp_path / "repo"
    declared = load_declared_rates()
    qc_record = {
        "schema": "operational_qc_thresholds_record.v1",
        "source": "technical_validation",
        "status": "complete",
        "thresholds": dict(THRESHOLD_VALUES),
        "display_rate_limit": {
            "value": DISPLAY_LIMIT,
            "unit": DISPLAY_RATE_LIMIT_UNIT,
            "comparison": DISPLAY_RATE_LIMIT_COMPARISON,
            "taken_from": {
                "path": "experiment_manifests/experiment1_declared_display_rates.v1.json",
                "field": "refusal_limit_hz",
                "record_id": declared.record_id,
                "record_digest": declared.record_digest,
            },
        },
        "derived_at": "2026-07-30T10:00:00Z",
    }
    # Indented on purpose: the copy must be the file's bytes, not a re-serialisation.
    _write(repo / QC_RECORD_REL, json.dumps(qc_record, indent=2).encode("utf-8"))
    for source in (DECLARED_RATES_PATH, ACTIVE_AUTHORITY_PATH, ACTIVE_POLICY_PATH):
        _write(repo / source.relative_to(REPO), source.read_bytes())
    method = load_active_impedance_method_authority()
    phantom = load_active_phantom_impedance_policy()

    validation = repo / ".w" / "investigator_validation"
    store = {
        "schema_version": VALIDATION_SCHEMA,
        "software_applicability": [],
        "result_applicability": [],
        "approvals": [
            {"kind": "technical_validation_set", "approval_id": TV_APPROVAL, "current": True,
             "approved_by": SIGNER, "approved_timestamp": SIGNED_AT},
            {"kind": "refresh_settling", "approval_id": "refresh_settling_approval:test", "current": True,
             "source": "headset_response_check", "approved_value_s": SETTLING_S,
             "approved_by": SIGNER, "approved_timestamp": SIGNED_AT},
        ],
        "protocol_signatures": [
            {"signature_id": "protocol_signature:test", "snapshot_id": "snapshot:test", "snapshot": {},
             "name": SIGNER, "at": SIGNED_AT,
             "approval_ids": [TV_APPROVAL, "refresh_settling_approval:test"],
             "signature_scope": "main", "emulator_sourced": False, "current": True,
             "invalidation_reason": None},
        ],
        "updated_at": SIGNED_AT,
    }
    _write(validation / "investigator_validation.v1.json", json.dumps(store, indent=1).encode("utf-8"))

    data = data_dir if data_dir is not None else tmp_path / "data"
    facts = {
        "frozen_technical_thresholds": f"{QC_RECORD_REL}@{canonical_json_sha256(qc_record)}",
        "technical_validation_set": {"current": True, "approval_record": TV_APPROVAL},
        "impedance_contact": {
            "method_id": method["method_id"], "method_digest": method["digest"],
            "phantom_id": phantom["policy_id"], "phantom_digest": phantom["digest"],
        },
        "declared_display_rates": {
            "valid": True, "record_id": declared.record_id, "status": declared.status,
            "record_digest": declared.record_digest,
        },
    }
    refs = frozen_record_refs(COMMIT, facts=facts)
    if phase is not None:
        write_study_state_freeze(data, refs, phase=phase)
    else:
        Experiment1StudyState(data).transition(
            StudyPhase.TECHNICAL_VALIDATION, reason="test", software_commit=COMMIT, record_refs={},
        )
    return {"repo": repo, "data": data, "validation": validation, "refs": refs, "declared": declared}


def _run(rig: dict, out: Path) -> int:
    return export_main([
        "--data-root", str(rig["data"]),
        "--repository-root", str(rig["repo"]),
        "--validation-root", str(rig["validation"]),
        "--out", str(out),
    ])


def _pdf_text(path: Path) -> str:
    from pypdf import PdfReader

    return "".join(page.extract_text() or "" for page in PdfReader(path).pages)


def _squash(text: str) -> str:
    return "".join(text.split())


@pytest.fixture
def exported(tmp_path):
    rig = _rig(tmp_path)
    out = tmp_path / "export"
    assert _run(rig, out) == 0
    return rig, out


NOT_FROZEN_SENTENCE = (
    "This study has not been frozen yet; press Freeze for Main in the software first, "
    "then run this command again."
)


def test_refuses_and_writes_nothing_when_the_study_is_not_frozen(tmp_path, capsys):
    rig = _rig(tmp_path, phase=None)
    out = tmp_path / "export"
    assert _run(rig, out) == 2
    assert not out.exists()
    # pm665: one plain sentence saying what to do, nothing else.
    assert capsys.readouterr().err.strip() == NOT_FROZEN_SENTENCE


def test_refuses_and_writes_nothing_when_no_study_state_exists(tmp_path, capsys):
    rig = _rig(tmp_path)
    rig["data"] = tmp_path / "empty"
    out = tmp_path / "export"
    assert _run(rig, out) == 2
    assert not out.exists()
    assert capsys.readouterr().err.strip() == NOT_FROZEN_SENTENCE


# --- pm665: the user's own step; with only --out it finds the real roots by itself ----------------

def test_defaults_resolve_to_the_repository_its_data_and_its_validation_folder(tmp_path, monkeypatch):
    import tools.registration_export as export_module

    seen: dict = {}

    def capture(data_root, *, repository_root=None, validation_root=None):
        seen.update(data_root=Path(data_root), repository_root=Path(repository_root),
                    validation_root=Path(validation_root))
        raise export_module.ExportRefused("captured")

    monkeypatch.setattr(export_module, "collect", capture)
    assert export_main(["--out", str(tmp_path / "export")]) == 2
    assert export_module.DEFAULT_REPOSITORY_ROOT == REPO
    assert seen == {
        "data_root": REPO / "data",
        "repository_root": REPO,
        "validation_root": REPO / ".w" / "investigator_validation",
    }
    assert not (tmp_path / "export").exists()


def test_an_unusual_repository_root_moves_the_data_and_validation_defaults_with_it(tmp_path, monkeypatch):
    import tools.registration_export as export_module

    seen: dict = {}

    def capture(data_root, *, repository_root=None, validation_root=None):
        seen.update(data_root=Path(data_root), validation_root=Path(validation_root))
        raise export_module.ExportRefused("captured")

    monkeypatch.setattr(export_module, "collect", capture)
    other = tmp_path / "elsewhere"
    assert export_main(["--out", str(tmp_path / "export"), "--repository-root", str(other)]) == 2
    assert seen == {"data_root": other / "data", "validation_root": other / ".w" / "investigator_validation"}


def _synthetic_repository(tmp_path: Path) -> Path:
    """A repository layout: the export's own code under tools/, the bound records, data/ and .w/."""

    rig = _rig(tmp_path, data_dir=tmp_path / "repo" / "data")
    repo = rig["repo"]
    package = repo / "tools" / "registration_export"
    package.mkdir(parents=True)
    shutil.copy2(REPO / "tools" / "__init__.py", repo / "tools" / "__init__.py")
    for source in (REPO / "tools" / "registration_export").glob("*.py"):
        shutil.copy2(source, package / source.name)
    return repo


def test_out_alone_works_from_a_synthetic_repository_root(tmp_path):
    import os
    import sys

    repo = _synthetic_repository(tmp_path)
    env = {**os.environ, "PYTHONPATH": str(REPO)}  # eeg/ from this checkout; tools/ from the synthetic one
    result = subprocess.run(
        [sys.executable, "-m", "tools.registration_export", "--out", "for_osf"],
        cwd=repo, env=env, capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    names = {path.name for path in (repo / "for_osf").iterdir()}
    assert "SHA256SUMS" in names and "protocol_signature_store.json" in names
    assert any(name.startswith("FREEZE_RECORD_") and name.endswith(".pdf") for name in names)
    assert (repo / "for_osf" / "study_state_current.v1.json").read_bytes() == (
        Experiment1StudyState(repo / "data").current_path.read_bytes()
    )


def test_out_alone_refuses_with_the_sentence_when_the_synthetic_repository_is_not_frozen(tmp_path):
    import os
    import sys

    repo = _synthetic_repository(tmp_path)
    shutil.rmtree(repo / "data")
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    result = subprocess.run(
        [sys.executable, "-m", "tools.registration_export", "--out", "for_osf"],
        cwd=repo, env=env, capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 2
    assert result.stderr.strip() == NOT_FROZEN_SENTENCE
    assert not (repo / "for_osf").exists()


def test_refuses_a_bound_record_that_changed_after_the_freeze(tmp_path, capsys):
    rig = _rig(tmp_path)
    path = rig["repo"] / QC_RECORD_REL
    record = json.loads(path.read_text(encoding="utf-8"))
    record["thresholds"]["residual_rms_max_s"] = 99.0
    path.write_text(json.dumps(record), encoding="utf-8")
    out = tmp_path / "export"
    assert _run(rig, out) != 0
    assert not out.exists()
    assert "quality-limits" in capsys.readouterr().err


def test_refuses_to_overwrite_and_leaves_existing_files_alone(tmp_path, exported):
    rig, out = exported
    before = {path.name: path.read_bytes() for path in out.iterdir()}
    assert _run(rig, out) != 0
    assert {path.name: path.read_bytes() for path in out.iterdir()} == before


def test_creates_a_missing_folder_and_writes_the_expected_files(exported):
    rig, out = exported
    names = sorted(path.name for path in out.iterdir())
    date = rig["refs"]["frozen_at"][:10]
    assert f"FREEZE_RECORD_{date}.pdf" in names
    assert "SHA256SUMS" in names
    assert "freeze_event.json" in names


def test_json_copies_are_byte_identical_to_the_files_on_disk(exported):
    rig, out = exported
    study = Experiment1StudyState(rig["data"])
    pairs = {
        "study_state_current.v1.json": study.current_path,
        "study_state_transitions.v1.jsonl": study.journal_path,
        "quality_limits_record.json": rig["repo"] / QC_RECORD_REL,
        "declared_display_rates.json": rig["repo"] / DECLARED_RATES_PATH.relative_to(REPO),
        "impedance_measurement_method.json": rig["repo"] / ACTIVE_AUTHORITY_PATH.relative_to(REPO),
        "phantom_contact_policy.json": rig["repo"] / ACTIVE_POLICY_PATH.relative_to(REPO),
        "protocol_signature_store.json": rig["validation"] / "investigator_validation.v1.json",
    }
    for name, source in pairs.items():
        assert (out / name).read_bytes() == source.read_bytes(), name
    # The freeze event is the journal's own line, byte for byte.
    lines = study.journal_path.read_bytes().splitlines()
    assert (out / "freeze_event.json").read_bytes() in lines
    event = json.loads((out / "freeze_event.json").read_bytes())
    assert event["new_state"] == "preregistration_frozen"
    assert event["operator_supplied_record_references"]["freeze_record_digest"] == rig["refs"]["freeze_record_digest"]


def test_pdf_prints_the_freeze_record_digest_the_reports_cite(exported):
    from eeg.contracts.report_authority import freeze_citation
    from eeg.extraction.report_authority import load_freeze_record

    rig, out = exported
    text = _squash(_pdf_text(next(out.glob("FREEZE_RECORD_*.pdf"))))
    # Appendix C's bindings end with freeze_citation(<the dataset's digest>), and the dataset
    # digest is load_freeze_record(data_root)["freeze_record_digest"].
    digest = load_freeze_record(rig["data"])["freeze_record_digest"]
    assert digest == rig["refs"]["freeze_record_digest"]
    assert _squash(freeze_citation(digest)) in text


def test_pdf_lists_all_sixteen_limits_and_the_four_declared_rates(exported):
    rig, out = exported
    pdf = next(out.glob("FREEZE_RECORD_*.pdf"))
    text = _squash(_pdf_text(pdf))
    for value in THRESHOLD_VALUES.values():
        assert _squash(repr(float(value))) in text, value
    assert _squash(f"{DISPLAY_LIMIT!r}") in text
    for nominal, rate in rig["declared"].rates_hz.items():
        assert f"{nominal}Hz" in text
        assert _squash(repr(float(rate))) in text, rate
    assert _squash(repr(float(rig["declared"].refusal_limit_hz))) in text
    for digest in (
        rig["refs"]["runtime_fingerprint"], rig["refs"]["dependency_lock_digest"],
        rig["refs"]["impedance_contact"]["method_digest"],
    ):
        assert _squash(digest) in text
    assert SIGNER in _pdf_text(pdf)
    assert _squash(repr(SETTLING_S)) in text


def test_pdf_leaves_out_the_preregistration_digest_and_says_the_json_holds_more(exported):
    """pm666 item 3: preregistration_digest is the project's internal working copy, not part of
    the registration; the PDF never prints it. The JSON copies stay exact, so they still hold it."""

    rig, out = exported
    raw = _pdf_text(next(out.glob("FREEZE_RECORD_*.pdf")))
    text = _squash(raw)
    recorded = rig["refs"]["preregistration_digest"]
    assert recorded
    assert _squash(recorded) not in text
    assert recorded.split(":", 1)[-1] not in text
    lowered = text.lower()
    assert "preregistrationdigest" not in lowered
    assert "preregistrationfile" not in lowered
    assert _squash("The attached JSON files hold internal fields beyond those printed here.") in text
    current = json.loads((out / "study_state_current.v1.json").read_bytes())
    assert "preregistration_digest" in json.dumps(current)


def test_pdf_is_a_few_a4_pages(exported):
    from eeg.reports.pdf import inspect_pdf

    _rig_unused, out = exported
    measured = inspect_pdf(next(out.glob("FREEZE_RECORD_*.pdf")))
    assert 1 <= measured["page_count"] <= 5, measured


def test_sha256sums_lists_and_verifies_every_written_file(exported):
    _rig_unused, out = exported
    lines = (out / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    listed = {}
    for line in lines:
        digest, name = line.split("  ", 1)
        listed[name] = digest
    assert set(listed) == {path.name for path in out.iterdir()} - {"SHA256SUMS"}
    for name, digest in listed.items():
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == digest
    if shutil.which("sha256sum"):
        result = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=out, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr


def test_this_lane_changes_no_runtime_fingerprint_path():
    """#879's own change (LANE_COMMIT, single parent BASE_COMMIT) touches no runtime path.

    The export is outside the runtime fingerprint: no new Preparation + Sign. This guards
    #879's own diff only, not HEAD, so later runtime-changing commits do not trip it.
    """

    for commit in (BASE_COMMIT, LANE_COMMIT):
        known = subprocess.run(
            ["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=REPO, capture_output=True,
        )
        if known.returncode != 0:
            pytest.skip(f"commit {commit} is not in this clone")
    changed = subprocess.run(
        ["git", "diff", "--name-only", f"{BASE_COMMIT}..{LANE_COMMIT}", "--", *RUNTIME_PATHSPECS],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout.split()
    assert changed == []


# --- fix-forward round (eeg-review): signature timing, settling line, single read ---------------

def _store_path(rig: dict) -> Path:
    return rig["validation"] / "investigator_validation.v1.json"


def _edit_store(rig: dict, edit) -> None:
    path = _store_path(rig)
    store = json.loads(path.read_text(encoding="utf-8"))
    edit(store)
    path.write_text(json.dumps(store, indent=1), encoding="utf-8")


def _later_signature(store: dict, *, at: str, name: str, settling_s: float) -> None:
    store["approvals"].append(
        {"kind": "refresh_settling", "approval_id": "refresh_settling_approval:later", "current": True,
         "source": "headset_response_check", "approved_value_s": settling_s,
         "approved_by": name, "approved_timestamp": at}
    )
    store["protocol_signatures"].append(
        {"signature_id": "protocol_signature:later", "snapshot_id": "snapshot:later", "snapshot": {},
         "name": name, "at": at, "approval_ids": [TV_APPROVAL, "refresh_settling_approval:later"],
         "signature_scope": "main", "emulator_sourced": False, "current": True, "invalidation_reason": None}
    )


def test_a_re_signature_after_the_freeze_is_not_the_one_printed(tmp_path):
    from datetime import datetime, timedelta

    rig = _rig(tmp_path)
    frozen = datetime.fromisoformat(rig["refs"]["frozen_at"].replace("Z", "+00:00"))
    after = (frozen + timedelta(days=3)).isoformat()
    _edit_store(rig, lambda s: _later_signature(s, at=after, name="Later Signer", settling_s=61.0625))
    out = tmp_path / "export"
    assert _run(rig, out) == 0
    text = _pdf_text(next(out.glob("FREEZE_RECORD_*.pdf")))
    assert SIGNER in text
    assert "Later Signer" not in text
    assert after not in _squash(text)
    assert _squash(repr(SETTLING_S)) in _squash(text)
    assert "61.0625" not in _squash(text)


def test_the_latest_signature_at_or_before_the_freeze_is_printed(tmp_path):
    from datetime import datetime, timedelta

    rig = _rig(tmp_path)
    frozen = datetime.fromisoformat(rig["refs"]["frozen_at"].replace("Z", "+00:00"))
    earlier = (frozen - timedelta(hours=1)).isoformat()
    # The original signature is moved to long before; a second one just before the freeze wins.
    _edit_store(rig, lambda s: (s["protocol_signatures"][0].update(at="2000-01-01T00:00:00+00:00"),
                                _later_signature(s, at=earlier, name="Closer Signer", settling_s=3.5)))
    out = tmp_path / "export"
    assert _run(rig, out) == 0
    text = _pdf_text(next(out.glob("FREEZE_RECORD_*.pdf")))
    assert "Closer Signer" in text


def test_refuses_when_the_only_matching_signature_is_later_than_the_freeze(tmp_path, capsys):
    from datetime import datetime, timedelta

    rig = _rig(tmp_path)
    frozen = datetime.fromisoformat(rig["refs"]["frozen_at"].replace("Z", "+00:00"))
    after = (frozen + timedelta(days=1)).isoformat()
    _edit_store(rig, lambda s: s["protocol_signatures"][0].update(at=after))
    out = tmp_path / "export"
    assert _run(rig, out) == 2
    assert not out.exists()
    assert "at or before the freeze" in capsys.readouterr().err


def test_refuses_when_the_signature_has_no_settling_line(tmp_path, capsys):
    rig = _rig(tmp_path)
    _edit_store(rig, lambda s: s.update(approvals=[a for a in s["approvals"] if a["kind"] != "refresh_settling"]))
    out = tmp_path / "export"
    assert _run(rig, out) == 2
    assert not out.exists()
    assert "refresh-settling" in capsys.readouterr().err


def test_each_bound_file_is_read_once_and_the_checked_bytes_are_the_written_bytes(tmp_path, monkeypatch):
    import importlib

    collect_module = importlib.import_module("tools.registration_export.collect")

    rig = _rig(tmp_path)
    original = collect_module._read_bytes
    reads: dict[Path, int] = {}

    def once_only(path):
        key = Path(path)
        reads[key] = reads.get(key, 0) + 1
        data = original(path)
        return data if reads[key] == 1 else b"SECOND READ DIFFERS"

    monkeypatch.setattr(collect_module, "_read_bytes", once_only)
    out = tmp_path / "export"
    assert _run(rig, out) == 0
    assert reads and all(count == 1 for count in reads.values()), reads
    assert (out / "quality_limits_record.json").read_bytes() == (rig["repo"] / QC_RECORD_REL).read_bytes()
    assert (out / "protocol_signature_store.json").read_bytes() == _store_path(rig).read_bytes()
    assert b"SECOND READ DIFFERS" not in b"".join(path.read_bytes() for path in out.glob("*.json"))
