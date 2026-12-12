"""digest_reverify pre-run check: ONE immediate re-read on a read error.

Researcher's decision ("One re-read on read error"): a plain ``OSError`` while
reading the accepted ledger or a raw file is retried exactly once, at once (no
sleep, no second retry). Nothing else is retried: ``FileNotFoundError``, a
missing raw file, a digest mismatch, bad JSON, a schema/consistency error and
any other exception stay fail-closed exactly as before. The retry is recorded
in the evidence (``read_error_retried``, ``read_error_retries``).
"""

from __future__ import annotations

import errno
from pathlib import Path
from types import SimpleNamespace

from eeg.acquisition import FrozenAllocationRuntime  # noqa: F401  (imported first: breaks the existing eeg.acquisition <-> eeg.research_provenance import cycle, as test_digest_reverification.py does)

import pytest

import eeg.contracts.digest_reverification as dr
from eeg.contracts.digest_reverification import DigestMismatchError, full_digest_reverification
from eeg.research_provenance import ResearchProvenanceStore
from eeg.routes_arm import digest_reverify_gate
from tests.test_digest_reverification import _accept_pair

pytestmark = pytest.mark.tier1


def _flaky_verify(monkeypatch, exc, *, fail_times):
    calls = []
    real = dr.verify_raw_inventory

    def fake(attempt_dir, manifest=None, **kwargs):  # D-19: the checkpoint passes trust_unchanged_files=False
        calls.append(str(attempt_dir))
        if len(calls) <= fail_times:
            raise exc
        return real(attempt_dir, manifest, **kwargs)

    monkeypatch.setattr(dr, "verify_raw_inventory", fake)
    return calls


def _flaky_ledger_read(monkeypatch, store, exc, *, fail_times):
    calls = []
    real = Path.read_text

    def fake(self, *args, **kwargs):
        if self == store.accepted_path:
            calls.append(1)
            if len(calls) <= fail_times:
                raise exc
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake)
    return calls


def _eio():
    return OSError(errno.EIO, "input/output error", "continuous_eeg.csv")


def test_raw_file_oserror_once_then_success_passes_with_evidence(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)
    calls = _flaky_verify(monkeypatch, _eio(), fail_times=1)

    result = full_digest_reverification(store, checkpoint="pre_run_gate")

    assert result["status"] == "verified"
    assert result["accepted_entries_checked"] == 2
    assert len(calls) == 3  # first entry read twice, second entry once
    assert result["read_error_retried"] is True
    assert result["read_error_retries"] == [
        {"path_name": "continuous_eeg.csv", "first_error_class": "OSError", "second_read_succeeded": True}
    ]


def test_raw_file_oserror_twice_refuses_with_evidence_and_no_third_read(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)
    calls = _flaky_verify(monkeypatch, _eio(), fail_times=99)

    with pytest.raises(DigestMismatchError) as excinfo:
        full_digest_reverification(store, checkpoint="pre_run_gate")

    assert len(calls) == 2
    assert excinfo.value.check == "raw_data_digest"
    as_dict = excinfo.value.to_dict()
    assert as_dict["read_error_retried"] is True
    assert as_dict["read_error_retries"][0]["second_read_succeeded"] is False
    assert as_dict["read_error_retries"][0]["first_error_class"] == "OSError"


def test_raw_file_not_found_is_not_retried(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)
    calls = _flaky_verify(monkeypatch, FileNotFoundError(errno.ENOENT, "gone", "continuous_eeg.csv"), fail_times=99)

    with pytest.raises(DigestMismatchError) as excinfo:
        full_digest_reverification(store, checkpoint="pre_run_gate")

    assert len(calls) == 1
    assert "read_error_retried" not in excinfo.value.to_dict()


def test_missing_raw_file_on_disk_is_not_retried(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    pair = _accept_pair(store)
    (Path(pair["odd"]["run_dir"]) / "raw" / "wireless" / "continuous_eeg.csv").unlink()
    calls = _flaky_verify(monkeypatch, _eio(), fail_times=0)

    with pytest.raises(DigestMismatchError) as excinfo:
        full_digest_reverification(store, checkpoint="pre_run_gate")

    assert len(calls) == 1
    assert "read_error_retried" not in excinfo.value.to_dict()


def test_digest_mismatch_is_not_retried(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    pair = _accept_pair(store)
    (Path(pair["odd"]["run_dir"]) / "raw" / "wireless" / "continuous_eeg.csv").write_bytes(b"corrupted")
    calls = _flaky_verify(monkeypatch, _eio(), fail_times=0)

    with pytest.raises(DigestMismatchError) as excinfo:
        full_digest_reverification(store, checkpoint="pre_run_gate")

    assert len(calls) == 1
    assert excinfo.value.check == "raw_data_digest"
    assert "read_error_retried" not in excinfo.value.to_dict()


def test_ledger_oserror_once_then_success_passes_with_evidence(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)
    calls = _flaky_ledger_read(monkeypatch, store, OSError(errno.EIO, "input/output error"), fail_times=1)

    result = full_digest_reverification(store, checkpoint="pre_run_gate")

    assert result["status"] == "verified"
    assert len(calls) >= 2
    assert result["read_error_retried"] is True
    assert result["read_error_retries"][0] == {
        "path_name": "accepted_attempts.json",
        "first_error_class": "OSError",
        "second_read_succeeded": True,
    }


def test_ledger_oserror_twice_refuses_with_evidence(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)
    calls = _flaky_ledger_read(monkeypatch, store, OSError(errno.EIO, "input/output error"), fail_times=99)

    with pytest.raises(DigestMismatchError) as excinfo:
        full_digest_reverification(store, checkpoint="pre_run_gate")

    assert len(calls) == 2
    assert excinfo.value.check == "ledger_readable"
    assert excinfo.value.to_dict()["read_error_retries"][0]["second_read_succeeded"] is False


def test_ledger_file_not_found_is_not_retried(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)
    calls = _flaky_ledger_read(monkeypatch, store, FileNotFoundError(errno.ENOENT, "gone"), fail_times=99)

    with pytest.raises(DigestMismatchError) as excinfo:
        full_digest_reverification(store, checkpoint="pre_run_gate")

    assert len(calls) == 1
    assert excinfo.value.check == "ledger_readable"
    assert "read_error_retried" not in excinfo.value.to_dict()


def test_ledger_bad_json_is_not_retried(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)
    store.accepted_path.write_text("{not json", encoding="utf-8")
    calls = _flaky_ledger_read(monkeypatch, store, OSError(errno.EIO, "x"), fail_times=0)

    with pytest.raises(DigestMismatchError) as excinfo:
        full_digest_reverification(store, checkpoint="pre_run_gate")

    assert len(calls) == 1
    assert excinfo.value.check == "ledger_readable"
    assert "read_error_retried" not in excinfo.value.to_dict()


def test_other_exception_is_not_retried(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)
    calls = _flaky_verify(monkeypatch, RuntimeError("boom"), fail_times=99)

    with pytest.raises(RuntimeError):
        full_digest_reverification(store, checkpoint="pre_run_gate")

    assert len(calls) == 1


def test_gate_passes_with_retry_evidence_and_plain_text(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)
    _flaky_verify(monkeypatch, _eio(), fail_times=1)
    state = SimpleNamespace(attempt_registry=SimpleNamespace(provenance=store))

    gate = digest_reverify_gate(state)

    assert gate["passed"] is True
    assert gate["detail"]["read_error_retried"] is True
    assert "Arm" not in gate["message"]


def test_gate_refusal_when_second_read_also_fails_carries_evidence(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)
    _flaky_verify(monkeypatch, _eio(), fail_times=99)
    state = SimpleNamespace(attempt_registry=SimpleNamespace(provenance=store))

    gate = digest_reverify_gate(state)

    assert gate["passed"] is False
    assert gate["detail"]["read_error_retried"] is True
    assert gate["detail"]["read_error_retries"][0]["second_read_succeeded"] is False
    assert "Arm" not in gate["message"]
