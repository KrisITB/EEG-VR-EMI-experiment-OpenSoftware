"""P6 (pre-freeze batch, inventory cluster 5): the Main settling reader fails
closed for anything but the signed D-50 headset-response-check line.

Retired Workflow 5 (the empirical refresh-settling collector) used to be able to
satisfy Main's settling requirement through a SOURCE-LESS ``refresh_settling``
approval bound to a selected ``technical_validation_refresh_settling.v1``
result. That collector, its approval writer and its evidence path are deleted;
a record of that shape still on disk must never be current for Main, whatever
evidence selection or result eligibility says. The signed D-50 line (Pre-run
step 4, recorded by the Protocol signature at step 5) is the only settling
approval Main reads.

Both Main readers (``MainExperimentAuthority.status`` and
``_attempt_authority_snapshot``) consume exactly
``current_approval("refresh_settling")`` and
``approved_refresh_stabilization_duration()``, so these service-level
assertions cover what Main reads.
"""

from __future__ import annotations

import pytest

from eeg.investigator_validation import InvestigatorValidationService
from eeg.technical_validation.refresh_settling import METHOD_ID, RESULT_SCHEMA
from _d50_approval_helpers import seed_signed_d50_line

COMMIT = "c" * 40
SETTLING_PROFILE = "technical_validation_refresh_settling.v1"


def _service(tmp_path):
    return InvestigatorValidationService(tmp_path / "decisions", commit_provider=lambda: COMMIT)


def _seed_empirical_main_line(decisions, *, purpose="main", value_s=2.5):
    """Write the record shape the retired empirical writer produced (no
    ``source``), Main-scoped, with its selected evidence in place."""

    state = decisions.load()
    state["result_applicability"].append({
        "kind": SETTLING_PROFILE, "decision_id": "evidence_decision_test",
        "result_id": "settling-1", "produced_git_commit": COMMIT,
        "current_git_commit": COMMIT, "investigator_action": "use",
        "rationale": "", "timestamp": "2026-11-10T00:00:00+00:00", "current": True,
    })
    decisions._save(state)
    fields = {
        "source_settling_result_id": "settling-1",
        "source_result_git_commit": COMMIT,
        "refresh_settling_method_id": METHOD_ID,
        "refresh_settling_result_schema": RESULT_SCHEMA,
        "candidate_value_s": value_s,
        "approved_value_s": value_s,
    }
    if purpose is not None:
        fields["purpose"] = purpose
    return decisions._approve("refresh_settling", fields, rationale="retired empirical shape")


@pytest.mark.parametrize("resolver_eligible", [None, True])
def test_empirical_settling_line_is_never_current_for_main(tmp_path, resolver_eligible):
    decisions = _service(tmp_path)
    if resolver_eligible is not None:
        decisions.result_resolver = lambda result_id: {
            "result_id": result_id, "workflow_profile": SETTLING_PROFILE,
            "eligible": resolver_eligible,
        }
    _seed_empirical_main_line(decisions)

    assert decisions.current_approval("refresh_settling") is None
    assert decisions.approved_refresh_stabilization_duration() is None
    snapshot = decisions.snapshot()
    assert snapshot["current_approvals"]["refresh_settling"] is None
    assert snapshot["approved_refresh_stabilization_s"] is None


def test_empirical_settling_line_is_never_current_for_hardware_system_test(tmp_path):
    decisions = _service(tmp_path)
    _seed_empirical_main_line(decisions, purpose="rehearsal_or_hardware_system_test")

    assert decisions.current_hardware_system_test_signed_refresh_settling_approval() is None
    assert decisions.approved_hardware_system_test_refresh_settling_duration() is None


def test_signed_d50_line_is_still_the_main_settling_value(tmp_path):
    decisions = _service(tmp_path)
    line = seed_signed_d50_line(decisions, value_s=2.3)

    current = decisions.current_approval("refresh_settling")
    assert current is not None and current["approval_id"] == line["approval_id"]
    assert decisions.approved_refresh_stabilization_duration() == 2.3


def test_d50_line_carrying_empirical_fields_reads_only_its_signed_value(tmp_path):
    """The direct-approval branch reads the D-50 value; extra empirical fields
    on the line never route it through an evidence check."""

    decisions = _service(tmp_path)
    seed_signed_d50_line(
        decisions, value_s=2.3,
        source_settling_result_id="settling-1",
        refresh_settling_method_id=METHOD_ID,
        refresh_settling_result_schema=RESULT_SCHEMA,
    )
    decisions.result_resolver = lambda result_id: {"eligible": False}

    assert decisions.approved_refresh_stabilization_duration() == 2.3


def test_stale_d50_line_has_no_empirical_fallback(tmp_path):
    """A stale D-50 signature leaves Main without settling; writing a selected,
    eligible empirical (Workflow 5) line over it does not give Main one back."""

    decisions = _service(tmp_path)
    seed_signed_d50_line(decisions, value_s=2.3)
    # The live headset-response-check record moved on: the signature is stale.
    decisions.protocol_snapshot_provider = lambda: {"content": {"fixed_settling_rule": {
        "source": "headset_response_check", "decision": "D-50", "value_s": 2.4,
        "record_id": "another", "digest": "sha256:" + "3" * 64, "blocked": False,
    }}}
    assert decisions.current_approval("refresh_settling") is None
    assert decisions.approved_refresh_stabilization_duration() is None

    decisions.result_resolver = lambda result_id: {
        "result_id": result_id, "workflow_profile": SETTLING_PROFILE, "eligible": True,
    }
    _seed_empirical_main_line(decisions, value_s=2.5)
    assert decisions.current_approval("refresh_settling") is None
    assert decisions.approved_refresh_stabilization_duration() is None


def test_empirical_writer_is_gone():
    assert not hasattr(InvestigatorValidationService, "approve_refresh_settling")


@pytest.mark.parametrize("action", ["use", "supersede", "revalidation_required"])
def test_a_settling_result_decision_never_retires_the_signed_d50_line(tmp_path, action):
    """Before P6, any use/supersede/revalidation decision on a
    ``technical_validation_refresh_settling.v1`` result retired every current
    ``refresh_settling`` approval not bound to that result -- including the
    signed D-50 line, which is bound to no result. That coupling to the
    retired workflow is deleted."""

    decisions = _service(tmp_path)
    line = seed_signed_d50_line(decisions, value_s=2.3)
    decisions.decide_result_applicability(
        result_id="settling-1", workflow_profile=SETTLING_PROFILE,
        produced_commit=COMMIT, action=action,
    )

    current = decisions.current_approval("refresh_settling")
    assert current is not None and current["approval_id"] == line["approval_id"]
    assert decisions.approved_refresh_stabilization_duration() == 2.3
