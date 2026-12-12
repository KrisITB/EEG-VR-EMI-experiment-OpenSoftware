"""D-51 auto-accept against the REAL ``AttemptRegistry`` + ``MainRunProgression``.

Same seam as ``test_t006_r2_pair_coherence.py`` (authority validators and the
QC re-verification patched, everything else real): the pair-acceptance
transaction, the accepted index and the Main slot executor's QC_PASSED helper
are production code.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import eeg.operational_qc.main_run as main_run_module
from eeg.acquisition import AttemptRegistry, FrozenAllocationRuntime
from eeg.main_auto_accept import AUTO_ACCEPT_IDENTITY, auto_accept_main_run
from eeg.operational_qc.main_run import MainRunProgression
from eeg.protocol_execution import boundary_contact
from eeg.routes_protocols import auto_accept_qc_passed_attempt

from tests.test_t006_r2_pair_coherence import _reserve, _write_qc


def _setup(tmp_path, monkeypatch):
    registry = AttemptRegistry(tmp_path / "data")
    study = SimpleNamespace(status=lambda: {"study_phase": "collection_active", "analysis_lock": True})
    progression = MainRunProgression(
        attempt_registry=registry, frozen_allocation=FrozenAllocationRuntime(), study_state=study
    )
    for name in (
        "validate_operational_threshold_authority",
        "validate_phantom_impedance_policy",
        "validate_impedance_method_authority",
    ):
        monkeypatch.setattr(main_run_module, name, lambda *a, **k: None)
    monkeypatch.setattr(
        main_run_module, "evaluate_main_run_operational_qc", lambda evidence, **kw: evidence["result"]
    )
    state = SimpleNamespace(
        attempt_registry=registry,
        frozen_allocation=FrozenAllocationRuntime(),
        experiment1_study_state=study,
        protocols=SimpleNamespace(base_dir=tmp_path / "boundary"),
    )
    return registry, progression, state


def _verified(monkeypatch, attempt: dict) -> Path:
    qc_path = Path(attempt["run_dir"]) / "qc.json"
    qc = json.loads(qc_path.read_text(encoding="utf-8"))
    result = {"overall_status": "passed", "run_id": attempt["run_id"], "attempt_id": attempt["attempt_id"]}
    monkeypatch.setattr(
        main_run_module,
        "verify_main_run_operational_qc",
        lambda *a, **k: {
            "format": "simple_manifest", "result": result, "evidence": {"result": result}, "qc": qc,
            "threshold_authority": {}, "phantom_impedance_authority": {},
            "impedance_method_authority": {}, "phantom_policy_approval": None,
            "impedance_method_approval": None, "attempt_authorities": None,
        },
    )
    return qc_path


def _attempt_dict(attempt: dict, qc_path: Path) -> dict:
    return {
        "run_id": attempt["run_id"], "attempt_id": attempt["attempt_id"],
        "status": "QC_PASSED", "qc_publication_ref": str(qc_path),
    }


def _scan(state, attempt):
    boundary_contact.record_post_scan(
        state.protocols.base_dir, run_id=attempt["run_id"], connection={"scientific_purpose": "MAIN_EXPERIMENT"}, summary={}, post_role_verdict={},
    )


def _phase_sink():
    phases = []

    async def phase_changed(phase, details):
        phases.append(phase)

    return phases, phase_changed


def test_pair_run1_pending_partner_then_run2_commits_with_automatic_identity(tmp_path, monkeypatch):
    registry, progression, state = _setup(tmp_path, monkeypatch)

    first = _reserve(registry, 1)
    _write_qc(registry.provenance, first)
    qc1 = _verified(monkeypatch, first)
    _scan(state, first)
    staged = auto_accept_main_run(
        progression=progression, base_dir=state.protocols.base_dir, attempt=_attempt_dict(first, qc1)
    )
    assert staged["status"] == "accepted" and staged["accepted_count"] == 0  # pending_partner
    assert len(registry.accepted_main_experiment_slots()) == 0

    second = _reserve(registry, 2)
    _write_qc(registry.provenance, second)
    qc2 = _verified(monkeypatch, second)
    _scan(state, second)
    phases, phase_changed = _phase_sink()
    outcome = asyncio.run(
        auto_accept_qc_passed_attempt(state, _attempt_dict(second, qc2), {"run_id": second["run_id"]}, phase_changed)
    )
    assert phases == ["accepting"]
    assert outcome["status"] == "accepted" and outcome["accepted_count"] == 2

    accepted = registry.provenance.accepted_index()["accepted"]
    for run in (first, second):
        record = accepted[run["run_id"]]
        assert record["operator_identity"] == AUTO_ACCEPT_IDENTITY
        assert "D-51" in record["reason"]
        assert str(tmp_path) not in record["reason"], "no absolute host path in the durable reason"
        assert "qc.json" in record["reason"]


def test_manual_accept_first_makes_the_automatic_one_refused_without_a_duplicate(tmp_path, monkeypatch):
    registry, progression, state = _setup(tmp_path, monkeypatch)
    first = _reserve(registry, 1)
    _write_qc(registry.provenance, first)
    qc1 = _verified(monkeypatch, first)
    progression.accept(
        run_id=first["run_id"], qc_publication_path=qc1, operator_identity="human-operator", reason="manual"
    )
    before = json.dumps(registry.provenance.accepted_index(), sort_keys=True)

    _scan(state, first)
    outcome = auto_accept_main_run(
        progression=progression, base_dir=state.protocols.base_dir, attempt=_attempt_dict(first, qc1)
    )

    assert outcome["status"] == "auto_accept_refused"
    assert outcome["next_action"] == "accept_run_and_advance"
    assert json.dumps(registry.provenance.accepted_index(), sort_keys=True) == before
    assert AUTO_ACCEPT_IDENTITY not in before and "human-operator" in before


def test_unreadable_boundary_state_fails_closed_with_a_readable_reason(tmp_path):
    base = tmp_path / "boundary"
    base.mkdir()
    for candidate in ("boundary_contact_state.json",):
        (base / candidate).write_text("{not json", encoding="utf-8")
    state_file = boundary_contact._state_path(base)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text("{not json", encoding="utf-8")

    class Boom:
        def accept(self, **kw):  # pragma: no cover - must never be reached
            raise AssertionError("accepted despite unreadable boundary state")

    outcome = auto_accept_main_run(
        progression=Boom(), base_dir=base,
        attempt={"run_id": "run_x", "status": "QC_PASSED", "qc_publication_ref": "run_x/qc.json"},
    )
    assert outcome["status"] == "boundary_blocked"
    assert outcome["reason_code"] == "boundary_state_unreadable"
    assert "could not be read" in outcome["reason"]
    assert outcome["next_action"] == "resolve_boundary_contact_scan_then_resume"
