"""Text-only changes of the preregistration text batch (D-141, D-142), SOFTWARE part."""

from __future__ import annotations

import inspect
import logging

import pytest

from eeg import campaign as campaign_module
from eeg.pre_run_refusal_log import inspect_arm_result
from eeg.protocols.definitions import PROTOCOL_REGISTRY
import yaml

from eeg.reports.decision_index import DECISION_REGISTRY_PATH, load_decision_registry

NEW_CONDITION = "Impedance is checked before and after each run, not between epochs."
NEW_QC = (
    "H1 does not use impedance-based epoch exclusion because impedance is not sampled between epochs."
)


def _all_strings(definition) -> list[str]:
    return [*definition.conditions, *definition.quality_control]


def _definitions():
    return PROTOCOL_REGISTRY.values() if isinstance(PROTOCOL_REGISTRY, dict) else PROTOCOL_REGISTRY


@pytest.mark.tier1
def test_protocol_strings_use_the_locked_naming() -> None:
    strings = [s for d in _definitions() for s in _all_strings(d)]
    assert NEW_CONDITION in strings
    assert NEW_QC in strings
    joined = " ".join(strings)
    assert "refresh-rate blocks" not in joined
    assert "before and after the protocol" not in joined


@pytest.mark.tier1
def test_campaign_persist_warning_names_the_pre_run_checks_not_arm() -> None:
    source = inspect.getsource(campaign_module)
    assert "retried on the next status or the next pre-run checks" in source
    assert "retried on the next status or Arm" not in source


@pytest.mark.tier1
def test_arm_result_without_failed_step_logs_wording_without_arm(caplog) -> None:
    caplog.set_level(logging.WARNING)
    inspect_arm_result("Arm", "POST /api/arm", {"state": "idle", "attempts": []})
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "The pre-run checks did not pass (state='idle')." in text
    assert "did not reach Armed" not in text


@pytest.mark.tier1
def test_d141_and_d142_state_their_final_rules_with_a_separate_applied_as_note() -> None:
    registry = load_decision_registry()
    d141, d142 = registry["D-141"], registry["D-142"]
    assert (
        '"A person may end a paused Main collection (Main End, with the operator\'s name recorded); '
        'its accepted runs are kept, and the analysis still cannot start with fewer than 24 accepted runs."'
    ) in d141["text"]
    for fragment in (
        "the whole known-limitations bullet, including D-138",
        "names the companion files in the Data availability paragraph",
        "The two protocol description strings use the study naming.",
        "Publication covers Main only.",
        "In the preregistration, the study naming is campaign, run, permutation and epoch",
        '"Run" and "slice" are not used, the meaning-sensitive lines use "cut epoch", and a glossary defines the terms.',
    ):
        assert fragment in d142["text"], fragment
    for entry in (d141, d142):
        assert entry["source"] == "Final rule of the study protocol."
    # The loader keeps only the rendered fields; ``applied_as`` (how the text is applied)
    # lives in the raw file and is never inside ``text``.
    raw = {e["id"]: e for e in yaml.safe_load(DECISION_REGISTRY_PATH.read_text(encoding="utf-8"))["decisions"]}
    for key in ("D-141", "D-142"):
        assert raw[key]["applied_as"].strip()
        assert raw[key]["applied_as"].strip() not in raw[key]["text"]
    assert NEW_CONDITION in raw["D-142"]["applied_as"]
