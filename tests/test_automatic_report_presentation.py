from __future__ import annotations

import pytest

from eeg.reports.contracts import ORDINARY_REPORT_POLICY_ID
from eeg.reports.html import render_html
from eeg.reports.markdown import render_markdown
from eeg.reports.policies import report_policy
from eeg.reports.results_summary import _decision_label, _table
from eeg.reports.results_summary import _primary_family_sentence
from eeg.reports.finality import AUTHORITY_SLOT_DEFINITIONS, resolve_report_finality
from eeg.reports.contracts import ReportError
from eeg.reports.tex import render_tex
from eeg.reports.validation import validate_cross_format_semantic_parity


def _ordinary_model(decisions: list[str]) -> dict:
    return {
        "report_id": "report_20260815_999",
        "analysis_reference": {"analysis_id": "analysis_20260815_999"},
        "markings": [],
        "charts": [],
        "policy_trace": {
            "report_policy_id": ORDINARY_REPORT_POLICY_ID
        },
        "presentation": {
            "title": "Test report",
            "subtitle": "Experiment 1 Scientific Report",
            "front_matter": {
                "question_title": "Research question",
                "question": "Test question?",
                "confirmatory_rule": "Test rule.",
            },
            "table_inventory": [
                {"table_id": "key-results", "number": 1, "title": "Main H1–H3 results at a glance", "section_id": "key-results-at-a-glance"}
            ],
            "figure_inventory": [],
            "equation_inventory": [],
            "official_pdf_route": "HTML_CHROMIUM",
        },
        "sections": [
            {
                "section_id": "key-results-at-a-glance",
                "number": 1,
                "title": "Key Results at a Glance",
                "print_break_before": False,
                "narrative": (
                    "Decision refers to the preregistered multiplicity-adjusted "
                    "hypothesis test. Failure to reject means the adjusted criterion "
                    "was not met and cannot demonstrate no effect or practical sameness."
                ),
                "availability": "available",
                "equations": [],
                "subsections": [],
                "paragraphs": [],
                "fields": [],
                "tables": [
                    {
                        "table_id": "key-results",
                        "title": "Main H1–H3 results at a glance",
                        "columns": ["Hypothesis", "Decision"],
                        "rows": [
                            [f"H{index % 3 + 1}", decision]
                            for index, decision in enumerate(decisions)
                        ],
                        "source_set": "#/source_sets/key_results",
                    }
                ],
            }
        ],
    }


@pytest.mark.parametrize(
    ("frozen", "statuses", "reject_count", "fail_count", "not_evaluable_count"),
    [
        ([True] * 6 + [False] * 6, ["complete"] * 12, 6, 6, 0),
        ([True] * 12, ["complete"] * 12, 12, 0, 0),
        ([False] * 12, ["complete"] * 12, 0, 12, 0),
        ([None] * 12, ["not_evaluable_model_failed"] * 12, 0, 0, 12),
    ],
    ids=["mixed", "strong-positive", "global-null", "full-raw"],
)
def test_frozen_holm_states_have_deterministic_reader_facing_decisions(
    frozen: list[bool | None], statuses: list[str], reject_count: int,
    fail_count: int, not_evaluable_count: int,
) -> None:
    labels = [_decision_label(value, status) for value, status in zip(frozen, statuses)]

    assert labels.count("Reject H0") == reject_count
    assert labels.count("Fail to reject H0") == fail_count
    assert labels.count("Not evaluable") == not_evaluable_count
    assert len(labels) == 12


def test_non_evaluable_state_is_not_coerced_to_a_hypothesis_decision() -> None:
    assert _decision_label(None, "not_evaluable: insufficient saved Runs") == (
        "Not evaluable"
    )
    assert _decision_label(False, "not_evaluable") == "Not evaluable"


def test_human_table_p_values_use_the_frozen_small_p_display_threshold() -> None:
    table = _table(
        "key-results",
        "Main results",
        ["SD confirmatory p", "Holm-adjusted p-value", "Estimate (dB)"],
        [[0.0, 6.7818880871801084e-76, 0.0]],
        [],
    )

    # pm574 C2: one p format, three decimals or "< 0.001".
    assert table["rows"] == [["< 0.001", "< 0.001", "0.0000"]]


def test_reader_facing_formats_share_decisions_and_cautious_terminology() -> None:
    decisions = ["Reject H0"] * 6 + ["Fail to reject H0"] * 6
    model = _ordinary_model(decisions)
    rendered = {
        "html": render_html(model, {}),
        "markdown": render_markdown(model),
        "tex": render_tex(model),
    }

    for output in rendered.values():
        assert "Reject H0" in output
        assert "Fail to reject H0" in output
        lower = output.casefold()
        for forbidden in (
            "accept h0",
            "accepted h0",
            "h0 is true",
            "proved absent",
            "equivalent",
        ):
            assert forbidden not in lower


def test_cross_format_semantic_validator_detects_table_value_drift() -> None:
    model = _ordinary_model(["Reject H0"] * 12)
    outputs = {
        "html": render_html(model, {}),
        "markdown": render_markdown(model),
        "tex": render_tex(model),
    }
    validate_cross_format_semantic_parity(model, {
        "report.html": outputs["html"],
        "report.md": outputs["markdown"],
        "report.tex": outputs["tex"],
    })
    with pytest.raises(ReportError, match="drifted"):
        validate_cross_format_semantic_parity(model, {
            "report.html": outputs["html"].replace("Reject H0", "Changed", 1),
            "report.md": outputs["markdown"],
            "report.tex": outputs["tex"],
        })


def test_current_v7_policy_is_a_fixed_human_readable_scientific_report() -> None:
    policy = report_policy(ORDINARY_REPORT_POLICY_ID)
    assert policy["report_title"] == (
        "Refresh-Rate-Related Electrical Interference in Dual-Path OpenBCI "
        "Recordings: A 24-Run Phantom Study"
    )
    # Round-29 item 1(b)/1(c) fix-forward (PR #256): section order/titles now
    # follow the twelve-section manifest (eeg/reports/report_structure.py)
    # plus a thirteenth "Appendices" section.
    assert [item["title"] for item in policy["section_policy"]["sections"]] == [
        "Summary",
        "Background in plain words",
        "The experiment",
        "Reading guide",
        "How the analysis works",
        "Results",
        "Robustness",
        "What this means for EEG + VR experiments",
        "Appendices",
    ]
    narrative = str(policy["section_policy"])
    for anchor in (
        "250 samples per second",
        "125 samples per second",
        "folded back (aliased)",
        "safe control",
        "one-sided one-sample t test",
        "Holm's correction",
    ):
        assert anchor in narrative
    equations = policy["equations"]
    assert equations["primary_t_test"]["tex"].startswith(r"t=\frac{\bar{D}}{s_D/\sqrt{n}}")
    # R6 (2026-12-12): the sample-size clause is one plain-text segment, so "df = 23" has spaces.
    assert "df = 23" in equations["primary_t_test"]["tex"] and "df = 11" in equations["primary_t_test"]["tex"]
    # D-78: the D-42 "pathway_conjunction" equation was removed with the SD-card-decides rule.
    assert "pathway_conjunction" not in equations


# D-28 (validators over approvals): the `_legacy_v6_policy_expectations`
# helper that used to sit here was dead code -- defined but never called by
# any test in this file -- and asserted the pre-D-42
# max(p_SD, p_Wireless) equation. Round-29 part 2 item 1(a) deletes it here
# rather than updating an orphan (CLAUDE.md §5, D-28: "legacy or orphaned
# code and docs are deleted in the same PR as the change that passes
# through them").


def test_human_renderers_keep_trace_and_internal_status_in_machine_outputs_only() -> None:
    model = _ordinary_model(["Not evaluable"] * 12)
    model["markings"] = [
        {
            "directive_id": "pipeline_test_non_scientific_v1",
            "full_text": "PIPELINE TEST — NON-SCIENTIFIC DATA",
            "compact_text": "PIPELINE TEST — NON-SCIENTIFIC",
        }
    ]
    model["sections"][0]["availability"] = "not_available_in_saved_source"
    rendered = {
        "html": render_html(model, {}),
        "markdown": render_markdown(model),
        "tex": render_tex(model),
    }

    forbidden = (
        "not_available_in_sealed_source",
        "not_available_in_saved_source",
        "not_evaluable_model_failed",
        "not_evaluable_incomplete_pathway_pair",
        "report_summary.v4.json#/source_sets/",
        "Trace:",
    )
    for output in rendered.values():
        for token in forbidden:
            assert token not in output
    assert rendered["html"].count("PIPELINE TEST — NON-SCIENTIFIC") == 2
    assert rendered["markdown"].count("PIPELINE TEST — NON-SCIENTIFIC") == 1
    assert "a4paper" in rendered["tex"]
    assert r"\tableofcontents" in rendered["tex"]
    assert r"\fancyfoot[L]" in rendered["tex"]
    assert r"\fancyhead[R]" not in rendered["tex"]
    assert r"\par\vspace{3em}" in rendered["tex"]


def test_pipeline_authority_slots_render_unresolved_but_final_empirical_fails_closed() -> None:
    pipeline = resolve_report_finality({"purpose": "PIPELINE_TEST"})
    assert pipeline["mode"] == "PIPELINE_TEST"
    assert pipeline["required_authorities_frozen"] is False
    assert {row["slot_id"] for row in pipeline["authority_slots"]} == {
        row[0] for row in AUTHORITY_SLOT_DEFINITIONS
    }
    with pytest.raises(ReportError) as error:
        resolve_report_finality({"purpose": "MAIN_EXPERIMENT"})
    assert error.value.code == "final_empirical_authority_incomplete"


def test_final_empirical_authorities_require_explicit_frozen_bindings(tmp_path) -> None:
    """FINAL only over slots the binder built from a REAL freeze record on file."""

    from tests.freeze_record_helpers import seed_main_report_authority

    data = tmp_path / "data"
    accepted = [
        {"formal_run_number": number, "run_id": f"run_{number:03d}", "attempt_id": "attempt_01"}
        for number in range(1, 25)
    ]
    bound = seed_main_report_authority(data, accepted)
    slots = bound["report_authority_slots"]
    dataset = {**bound, "purpose": "MAIN_EXPERIMENT", "accepted_inputs": accepted, "run_count": 24}
    analysis = {"purpose": "MAIN_EXPERIMENT", "source_metadata": {"report_authority_slots": slots}}
    finality = resolve_report_finality(analysis, dataset_manifest=dataset, data_root=data)
    assert finality["mode"] == "FINAL_EMPIRICAL_REPORT"
    assert finality["required_authorities_frozen"] is True
    # Negative: the same slots without the dataset's freeze digest fail closed.
    with pytest.raises(ReportError) as error:
        resolve_report_finality(analysis)
    assert error.value.code == "final_empirical_authority_incomplete"
    # Negative: hand-typed FROZEN rows citing a made-up digest, with the dataset and
    # the analysis agreeing, are refused against the freeze record on file.
    digest = "sha256:" + "f" * 64
    typed = {
        row[0]: {"state": "FROZEN", "binding": f"bound authority {index}; freeze {digest}", "freeze_record_digest": digest}
        for index, row in enumerate(AUTHORITY_SLOT_DEFINITIONS, 1)
    }
    with pytest.raises(ReportError) as error:
        resolve_report_finality(
            {"purpose": "MAIN_EXPERIMENT", "source_metadata": {"report_authority_slots": typed}},
            dataset_manifest={**dataset, "report_authority_slots": typed, "report_authority_freeze_record_digest": digest},
            data_root=data,
        )
    assert error.value.code == "final_empirical_authority_incomplete"


def test_report_boundary_non_evaluable_family_wording_remains_fail_closed() -> None:
    rows = [
        {"active_refresh_hz": refresh, "decision": decision}
        for refresh, decision in zip(
            (72, 80, 90, 120),
            ("Reject H0", "Fail to reject H0", "Not evaluable", "Not evaluable"),
        )
    ]
    sentence = _primary_family_sentence("H2", rows)
    assert "72 Hz rejected H0" in sentence
    assert "80 Hz failed to reject H0" in sentence
    assert "90 Hz and 120 Hz were Not evaluable" in sentence
