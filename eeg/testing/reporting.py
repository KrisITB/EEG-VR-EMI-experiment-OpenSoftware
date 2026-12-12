"""Standalone, printable reports for the seven guided Diagnostic workflows."""

from __future__ import annotations

import re
from html import escape
from typing import Any, Mapping, Sequence

from eeg.contracts.canonical_json import canonical_json_sha256

from .contracts import SYNTHETIC_WARNING_FULL, WORKFLOW_PROFILES


REPORT_CSS = """
:root{--ink:#172033;--muted:#5c677d;--line:#ccd5e2;--panel:#f6f8fb;--ok:#176b45;--bad:#a12a2a;--warn:#8b1e1e;--warn-bg:#fff0f0}
*{box-sizing:border-box}body{margin:0;color:var(--ink);background:#fff;font:14px/1.45 system-ui,sans-serif}main{max-width:1120px;margin:auto;padding:24px}
.marking{padding:18px;border:4px solid var(--warn);background:var(--warn-bg);color:var(--warn);font-weight:800;text-align:center;white-space:pre-line}.cover{padding:24px;margin:20px 0;border:1px solid var(--line);background:var(--panel)}
h1,h2,h3{line-height:1.2}h2{margin-top:32px;padding-bottom:7px;border-bottom:2px solid var(--line)}.facts{display:grid;grid-template-columns:minmax(170px,240px) 1fr;gap:6px 14px}.facts dt{font-weight:700}.facts dd{margin:0;overflow-wrap:anywhere}
table{width:100%;border-collapse:collapse;font-size:12px}th,td{padding:7px;border:1px solid var(--line);text-align:left;vertical-align:top;overflow-wrap:anywhere}th{background:var(--panel)}.table-wrap{overflow-x:auto}.pass{color:var(--ok);font-weight:700}.fail{color:var(--bad);font-weight:700}.muted{color:var(--muted)}code{overflow-wrap:anywhere}.print-note{padding:10px 12px;border-left:4px solid #2563eb;background:#eef5ff}.synthetic-header{position:fixed;top:0;left:0;right:0;display:none;padding:4px 12px;font-size:10px;font-weight:700;letter-spacing:.02em;color:var(--muted);background:#fff;border-bottom:1px solid var(--line);z-index:5}.page-section{break-inside:avoid-page}details{margin:12px 0}pre{padding:12px;background:var(--panel);white-space:pre-wrap;overflow-wrap:anywhere}
@page{size:A4 landscape;margin:14mm 12mm 16mm}@media print{main{max-width:none;padding:0}.print-note{display:none}.synthetic-header{display:block}.table-wrap{overflow:visible}thead{display:table-header-group}tr{break-inside:avoid}.cover{break-after:page}h2{break-after:avoid}.marking{break-inside:avoid}details:not([open]){display:none}}
""".strip()


PIPELINE_STEPS = (
    ("Generate deterministic source", "Create seeded Wireless, SD, marker, and condition evidence inside the isolated test workspace."),
    ("Acquire recording evidence", "Exercise the recording conductor with the selected accelerated clock while retaining real-time-equivalent sample counts."),
    ("Finalize the Run", "Match SD evidence and create a verified immutable Run bundle without consuming a Main Experiment slot."),
    ("Extract the Run", "Verify the sealed 96-epoch Run extraction and its sample contracts."),
    ("Build experiment extraction", "Project the exact saved Run set into the Experiment 1 extraction authority."),
    ("Build Run features", "Create protected Run-feature publications at the independent processing boundary."),
    ("Run scientific analysis", "Execute the configured analysis from sealed synthetic inputs; results remain non-empirical."),
    ("Render and verify report", "Render the synthetic-marked report and verify its sealed publication."),
)


def _text(value: Any, fallback: str = "Not recorded") -> str:
    if value is None or value == "":
        return fallback
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value)


def _li(values: Sequence[Any]) -> str:
    rows = "".join(f"<li>{escape(_text(value))}</li>" for value in values)
    return f"<ul>{rows}</ul>" if rows else '<p class="muted">None recorded.</p>'


def _facts(rows: Sequence[tuple[str, Any]]) -> str:
    return '<dl class="facts">' + "".join(
        f"<dt>{escape(label)}</dt><dd>{escape(_text(value))}</dd>" for label, value in rows
    ) + "</dl>"


def _procedure(profile_id: str, profile: Mapping[str, Any]) -> str:
    if profile_id in {"synthetic_single_run.v1", "synthetic_full_campaign.v1"}:
        repeated = (
            '<p>The eight boundaries below are executed once for the selected Run. '
            'For the complete campaign, recording through Run extraction is repeated for each of the 24 frozen Run slots before the experiment-level stages.</p>'
        )
        if profile_id == "synthetic_full_campaign.v1":
            repeated += (
                '<p>After the complete campaign is published, the workflow resolves the protected experiment extraction, Run features, analysis, and report again and requires verified reuse.</p>'
            )
        steps = PIPELINE_STEPS
    elif profile_id == "synthetic_failure_scenarios.v1":
        repeated = (
            '<p>Each requested fault is bound to a fixed repository-owned regression selector. '
            'The selector injects the malformed condition at the owning production boundary, and the test passes only when that detector fails closed without advancing formal state.</p>'
        )
        steps = (
            ("Select fixed scenario", "Resolve the scenario ID to its immutable regression-test selector; browser-supplied paths are never accepted."),
            ("Create isolated test authority", "Use a short workspace-local temporary directory so Windows permissions and path length cannot bypass the detector."),
            ("Exercise detector", "Run the production-boundary regression and retain its exit status and bounded subprocess evidence."),
            ("Verify safety effects", "Confirm evidence preservation, no Main Experiment slot effect, and no synthetic scientific promotion."),
        )
    elif profile_id == "cyton_aux_clock_marker_probe.v1":
        repeated = '<p>The bounded A–H matrix changes only the stock-board clock/marker mode needed by each case and preserves raw AUX evidence for review.</p>'
        steps = (
            ("Preflight", "Require a real Cyton serial authority and stop the BrainFlow stream before opening the stock-firmware probe."),
            ("Run selected cases", "Exercise marker-only, timestamp, ordering, repeated pulse, mode-switch continuity, and optional Daisy parity cases."),
            ("Classify capability", "Compare observed AUX bytes, timestamps, markers, packet continuity, and optional SD evidence with the fixed probe policy."),
            ("Publish QC evidence", "Seal the capability record and QC-only report; no scientific or threshold authority is created."),
        )
    else:
        repeated = '<p>The workflow uses explicit real-hardware confirmations, a 1× clock, and nonformal TECHNICAL_VALIDATION acquisition authority.</p>'
        steps = (
            ("Confirm equipment", "Verify the required Cyton/Daisy, SD, Quest, ADB/WebXR, and dummy-load or phantom setup."),
            ("Record bounded evidence", "Run the exact nonformal sequence while preserving marker, timing, refresh, impedance, screenshot, and file evidence."),
            ("Assess QC", "Apply the workflow-specific QC policy to saved evidence without calculating scientific outcomes."),
            ("Publish candidate", "Publish a QC-only result for investigator review; no Main Experiment slot or automatic approval is created."),
        )
    body = "".join(
        f"<li><strong>{escape(title)}</strong><br>{escape(detail)}</li>" for title, detail in steps
    )
    return repeated + f"<ol>{body}</ol>" + _facts([
        ("Prerequisites", "; ".join(profile.get("prerequisites") or []) or "None"),
        ("Equipment/input", profile.get("input_type")),
        ("Clock", profile.get("clock_requirement")),
        ("Expected scope", profile.get("estimated_scope")),
    ])


def _check_table(row: Mapping[str, Any]) -> str:
    passed = list(row.get("what_passed") or [])
    failed = list(row.get("what_failed") or [])
    checks = [("Passed", item) for item in passed] + [("Failed", item) for item in failed]
    if not checks:
        return '<p class="muted">No individual check projection was recorded.</p>'
    return '<div class="table-wrap"><table><thead><tr><th>Status</th><th>Observed result</th></tr></thead><tbody>' + "".join(
        f'<tr><td class="{"pass" if status == "Passed" else "fail"}">{status}</td><td>{escape(_text(detail))}</td></tr>'
        for status, detail in checks
    ) + "</tbody></table></div>"


def _run_table(state: Mapping[str, Any]) -> str:
    runs = list(state.get("completed_run_results") or [])
    result = state.get("result") or {}
    if not runs and result.get("run_id"):
        runs = [result]
    if not runs:
        return '<p class="muted">No completed Run inventory was recorded.</p>'
    def run_order(item: Mapping[str, Any]) -> int:
        for value in (item.get("run_number"), item.get("run_slot")):
            if value in (None, ""):
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                match = re.search(r"(\d+)$", str(value))
                if match:
                    return int(match.group(1))
        return 0

    rows = []
    for run in sorted(runs, key=run_order):
        finalization = run.get("finalization") or {}
        bundle = run.get("bundle_revision") or finalization.get("bundle_revision") or {}
        extraction = run.get("run_extraction") or {}
        conditions = list(run.get("condition_sequence") or [])
        counts = ", ".join(f"{hz} Hz × {conditions.count(hz)}" for hz in sorted(set(conditions)))
        rows.append(
            "<tr>"
            f"<td>{escape(_text(run.get('run_number') or run.get('run_slot')))}</td>"
            f"<td><code>{escape(_text(run.get('run_id')))}</code></td>"
            f"<td>{escape(_text(run.get('reversal_pair_id')))}</td>"
            f"<td>{escape(_text(run.get('epoch_count')))}</td>"
            f"<td>{escape(counts or 'Not recorded')}</td>"
            f"<td>{escape(_text(finalization.get('verification_status') or bundle.get('bundle_revision_id')))}</td>"
            f"<td>{escape(_text(extraction.get('outcome') or run.get('run_extraction_resolution_outcome')))}</td>"
            "</tr>"
        )
    return '<div class="table-wrap"><table><thead><tr><th>Slot</th><th>Run ID</th><th>Reversal pair</th><th>Epochs</th><th>Conditions</th><th>Bundle</th><th>Extraction</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></div>"


def _scenario_table(state: Mapping[str, Any]) -> str:
    result = state.get("result") or {}
    scenarios = list(result.get("failure_scenario_results") or state.get("failure_scenario_partial_results") or [])
    if not scenarios:
        return '<p class="muted">No fault-scenario results were recorded.</p>'
    rows = "".join(
        "<tr>"
        f"<td>{escape(_text(item.get('title') or item.get('scenario_id')))}</td>"
        f"<td class=\"{'pass' if item.get('status') == 'pass' else 'fail'}\">{escape(_text(item.get('status')))}</td>"
        f"<td><code>{escape(_text(item.get('detector_contract')))}</code></td>"
        f"<td><code>{escape(_text(item.get('test_selector')))}</code></td>"
        f"<td>{escape(_text(item.get('failure_summary'), 'Detector exercised successfully.'))}</td>"
        "</tr>"
        for item in scenarios
    )
    return '<div class="table-wrap"><table><thead><tr><th>Injected case</th><th>Status</th><th>Owning detector</th><th>Fixed regression</th><th>Observed result</th></tr></thead><tbody>' + rows + "</tbody></table></div>"


def _case_table(state: Mapping[str, Any]) -> str:
    cases = state.get("case_outcomes") or {}
    if not isinstance(cases, Mapping) or not cases:
        return '<p class="muted">No case outcomes were recorded.</p>'
    rows = "".join(
        f"<tr><td>{escape(_text(case_id))}</td><td>{escape(_text(value.get('status') if isinstance(value, Mapping) else value))}</td><td>{escape(_text(value.get('classification') if isinstance(value, Mapping) else None))}</td><td>{escape(_text(value.get('reason') if isinstance(value, Mapping) else None))}</td></tr>"
        for case_id, value in sorted(cases.items())
    )
    return '<div class="table-wrap"><table><thead><tr><th>Case</th><th>Status</th><th>Classification</th><th>Reason</th></tr></thead><tbody>' + rows + "</tbody></table></div>"


def _timing_tables(result: Mapping[str, Any]) -> str:
    documented = result.get("documented_transport") or {}
    model_rows = "".join(
        "<tr>"
        f"<td>{escape(_text(model))}</td>"
        f"<td>{escape(_text(metrics.get('daisy_minus_cyton_ms')))} ms</td>"
        f"<td>{escape(_text((metrics.get('cyton') or {}).get('summary', {}).get('median_normalized_rmse')))}</td>"
        f"<td>{escape(_text((metrics.get('daisy') or {}).get('summary', {}).get('median_normalized_rmse')))}</td>"
        "</tr>"
        for model, metrics in (result.get("per_model_metrics") or {}).items()
    ) or '<tr><td colspan="4">No evaluable model metrics.</td></tr>'
    channel_rows = "".join(
        "<tr>"
        f"<td>{escape(_text(channel))}</td>"
        f"<td>{escape(_text((models.get('brainflow_5_22_2_even_daisy_then_odd_cyton.v1') or {}).get('normalized_rmse')))}</td>"
        f"<td>{escape(_text((models.get('daisy_previous_wireless_row.v1') or {}).get('normalized_rmse')))}</td>"
        f"<td>{escape(_text((models.get('daisy_following_wireless_row.v1') or {}).get('normalized_rmse')))}</td>"
        "</tr>"
        for channel, models in (result.get("per_channel_metrics") or {}).items()
    ) or '<tr><td colspan="4">No per-channel metrics.</td></tr>'
    return _facts([
        ("Documented model", documented.get("model")),
        ("Documented Daisy - Cyton", documented.get("documented_expected_daisy_minus_cyton_ms")),
        ("Observed model", result.get("observed_best_model")),
        ("Observed Daisy - Cyton (ms)", result.get("observed_daisy_minus_cyton_ms")),
        ("Classification", result.get("classification")),
        ("Correction applied", result.get("correction_applied")),
    ]) + (
        '<h3>Fixed-model agreement</h3><div class="table-wrap"><table><thead><tr><th>Model</th><th>Daisy - Cyton</th><th>Cyton median NRMSE</th><th>Daisy median NRMSE</th></tr></thead><tbody>'
        + model_rows + '</tbody></table></div>'
        '<h3>Per-channel normalized residuals</h3><div class="table-wrap"><table><thead><tr><th>Channel</th><th>Documented</th><th>Daisy previous row</th><th>Daisy following row</th></tr></thead><tbody>'
        + channel_rows + '</tbody></table></div>'
    )


def _reuse_display(profile_id: str, result: Mapping[str, Any]) -> str:
    reuse = result.get("reuse_verification")
    if isinstance(reuse, Mapping) and reuse:
        recorded = "; ".join(
            f"{str(key).replace('_', ' ')}: {_text(value)}"
            for key, value in reuse.items()
        )
        if all(value == "reused_verified" for value in reuse.values()):
            return f"Reuse verified — {recorded}"
        return f"Reuse result unavailable — recorded outcomes: {recorded}"
    if profile_id == "synthetic_single_run.v1":
        return "Reuse not requested — the one-Run workflow does not request protected-result reuse."
    if profile_id == "synthetic_full_campaign.v1":
        return "Reuse result unavailable — this saved campaign contains no recorded reuse outcome."
    return "Reuse not applicable — this workflow has no protected-result reuse stage."


def _next_action(profile_id: str, profile: Mapping[str, Any], saved_result: Mapping[str, Any]) -> str:
    recorded = saved_result.get("next_recommended_action")
    if recorded:
        return str(recorded)
    next_profile_id = profile.get("next_workflow")
    if next_profile_id:
        next_profile = WORKFLOW_PROFILES.get(str(next_profile_id)) or {}
        title = next_profile.get("operator_title") or next_profile_id
        return f"Review this result, then continue to: {title}."
    if profile_id == "synthetic_full_campaign.v1":
        return "Review the saved software evidence. Start hardware checks only when the required real equipment and investigator approvals are available."
    if str(profile.get("purpose")) == "TECHNICAL_VALIDATION":
        return "Review this QC-only result; it does not grant an approval or enable Main collection."
    return "Review the saved result and resolve any failed checks before continuing."


def render_diagnostic_test_report(
    profile_id: str,
    state: Mapping[str, Any],
    saved_result: Mapping[str, Any],
    *,
    workflow_report_url: str | None = None,
    scientific_report_url: str | None = None,
) -> str:
    """Render a top-level human review report without nesting another document."""

    profile = WORKFLOW_PROFILES.get(profile_id) or {}
    identity = state.get("workspace_id") or state.get("workflow_id") or saved_result.get("result_id") or "unknown"
    report_id = canonical_json_sha256({
        "schema_version": "diagnostic_test_report.v1",
        "identity": identity,
        "profile_id": profile_id,
        "updated_at": state.get("updated_at"),
        "status": state.get("status"),
    })
    synthetic = str(profile.get("purpose")) == "PIPELINE_TEST"
    # stamp the
    # session's purpose onto the cover page and a repeated per-page header,
    # as plain descriptive text. This is NOT a resolve_markings directive:
    # it does not touch policies.py, markings.py or report_model.py.
    # Making REHEARSAL a resolve_markings marking-axis directive is a
    # post-freeze follow-up, not done here.
    #
    # An audit found this purpose derived from the
    # workflow-profile string (``profile.get("purpose")``), with this very
    # comment deferring a REHEARSAL marking -- never from the admitted Arm
    # session that actually gated this campaign/single-Run
    # (``eeg.testing.arm_gate.require_rehearsal_arm`` ->
    # ``eeg.routes_arm.attempt_arm``, whose frozen manifest is threaded
    # through into this saved result as ``state["arm_manifest"]``, see
    # ``eeg.testing.service._acquisition_purpose_for_arm_manifest`` and its
    # two call sites). The purpose (and, below, the fingerprint) are now
    # read from that admitted session when one is recorded -- Arm's own
    # vocabulary is lowercase (``"rehearsal"``); this report displays it
    # uppercase (``REHEARSAL``), matching the marking-axis convention this
    # module already uses elsewhere (``SYNTHETIC_WARNING_FULL``,
    # "TECHNICAL VALIDATION -- QC ONLY").
    admitted_arm_manifest = state.get("arm_manifest") or {}
    arm_configuration = admitted_arm_manifest.get("configuration") or {}
    arm_purpose = arm_configuration.get("purpose")
    arm_fingerprint = str(admitted_arm_manifest.get("config_fingerprint") or "")
    if arm_purpose:
        purpose_label = str(arm_purpose).upper()
    else:
        # No admitted Arm session is recorded against this saved result
        # (a report type this harness never Arms for, e.g.
        # cyton_aux_clock_marker_probe.v1, or a legacy saved result from
        # before this field existed) -- fall back to the workflow-profile
        # string, matching this function's behaviour for
        # those callers.
        purpose_label = _text(profile.get("purpose") or state.get("purpose"))
    marking = SYNTHETIC_WARNING_FULL if synthetic else (
        "TECHNICAL VALIDATION — QC ONLY\n\nTHIS REPORT DOES NOT CONTAIN SCIENTIFIC RESULTS AND DOES NOT APPROVE MAIN EXPERIMENT COLLECTION."
    )
    execution = saved_result.get("execution_summary") or {}
    result = state.get("result") or {}
    stage_timings = state.get("stage_timings_s") or result.get("stage_timings_s") or {}
    stage_rows = "".join(
        f"<tr><td>{escape(str(stage).replace('_', ' '))}</td><td>{escape(_text(seconds))} s</td></tr>"
        for stage, seconds in stage_timings.items()
    ) or '<tr><td colspan="2">No stage timing breakdown was recorded.</td></tr>'
    analysis = result.get("analysis") or {}
    report = result.get("report") or {}
    extra = ""
    if profile_id in {"synthetic_single_run.v1", "synthetic_full_campaign.v1"}:
        extra += '<h2>Run-by-Run Evidence</h2>' + _run_table(state)
    if profile_id == "synthetic_failure_scenarios.v1":
        extra += '<h2>Injected Fault Results</h2>' + _scenario_table(state)
    if profile_id == "cyton_aux_clock_marker_probe.v1":
        extra += '<h2>Probe Case Results</h2>' + _case_table(state)
    if profile_id == "technical_validation_cyton_daisy_timing.v1":
        extra += '<h2>Cyton-Daisy Timing Reconstruction</h2>' + _timing_tables(result)
    if profile_id.startswith("technical_validation_"):
        extra += '<h2>Hardware Evidence and Candidate Result</h2>' + _facts([
            ("Completed Run IDs", "; ".join(state.get("completed_run_ids") or [])),
            ("Input", state.get("input_type")),
            ("Equipment", state.get("equipment")),
            ("Candidate result", result.get("status")),
            ("Candidate recommendations", result.get("candidate_recommendations")),
            ("Approval status", result.get("approval_status") or "No automatic approval"),
            ("Formal slot effect", state.get("formal_slot_effect")),
        ])
    reuse_display = _reuse_display(profile_id, result)

    scientific_parts = [
        '<h3>Printable diagnostic summary</h3>',
        '<p>This top-level document is the printable diagnostic summary. It explains the test procedure, saved checks, limits, safety effects, and technical authorities.</p>',
        '<h3>Separate synthetic scientific-format report</h3>',
    ]
    if workflow_report_url and report.get("report_id"):
        scientific_parts.append(
            f'<p><a href="{escape(workflow_report_url, quote=True)}">Open the separate sealed synthetic scientific-format report</a>. '
            'This is the workflow publication verified by the report-production check. It remains synthetic and non-empirical.</p>'
        )
    elif profile_id in {"synthetic_single_run.v1", "synthetic_full_campaign.v1"}:
        scientific_parts.append(
            '<p class="muted">No separate synthetic scientific-format report reference is recorded for this saved test. The printable diagnostic summary is the only available report.</p>'
        )
    if profile_id == "synthetic_full_campaign.v1":
        scientific_parts.append(
            (
                f'<h3>Additional current-format synthetic review report</h3><p><a href="{escape(scientific_report_url, quote=True)}">Open the generated current-policy 24-Run experiment-format review report</a>. '
                'This optional document is for inspecting the current report content and formatting; it remains synthetic/non-scientific.</p>'
            )
            if scientific_report_url else
            '<h3>Additional current-format synthetic review report</h3><p class="muted">This optional 24-Run report has not been generated. Use “Generate synthetic experiment report” on Test 2 to create it.</p>'
        )
    elif not synthetic:
        scientific_parts.append(
            '<p class="muted">This QC-only workflow does not create a scientific report.</p>'
        )
    scientific = "".join(scientific_parts)
    return "\n".join([
        '<!doctype html><html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f'<title>{escape(profile.get("operator_title") or profile_id)} — Diagnostic report</title>',
        f'<style>{REPORT_CSS}</style></head><body><main>',
        f'<div class="synthetic-header">{escape(profile.get("operator_title") or profile_id)} — Session purpose: {escape(purpose_label)}</div>',
        f'<div class="marking">{escape(marking)}</div>',
        '<p class="print-note">Print this top-level document, not the Diagnostic page. Browser Print → Save to PDF includes the complete report.</p>',
        f'<section class="cover"><h1>{escape(profile.get("operator_title") or profile_id)}</h1><p>{escape(profile.get("operator_summary") or "")}</p>',
        _facts([
            ("Test name", profile.get("operator_title") or profile_id),
            ("Session purpose", purpose_label),
            ("Plain-language purpose", profile.get("operator_summary")),
            ("Status", saved_result.get("status") or state.get("status")),
            ("Equipment/input", profile.get("input_type")),
            ("Evidence type", "Software-only synthetic evidence" if synthetic else "Real-hardware QC evidence; not an approval"),
            ("Requested", state.get("created_at")), ("Started", execution.get("started_at") or state.get("started_at")),
            ("Finished", execution.get("completed_at") or state.get("completed_at") or state.get("updated_at")),
            ("Elapsed wall time", f"{_text(execution.get('elapsed_wall_time_s') or state.get('elapsed_wall_time_s'))} s"),
            ("Clock/speed", execution.get("clock_mode") or state.get("clock_mode")),
            ("Main Experiment slot effect", profile.get("formal_slot_effect")),
            ("Production eligibility", result.get("production_eligible", state.get("production_eligibility", profile.get("production_eligible")))),
        ]) + '</section>',
        '<h2>Test Procedure</h2>', _procedure(profile_id, profile),
        '<h2>What Was Checked</h2>', _li(profile.get("what_it_checks") or []),
        '<h2>Result Summary</h2>', f'<p>{escape(_text(saved_result.get("result_summary")))}</p>', _check_table(saved_result),
        '<h3>What this test does not prove</h3>', _li(saved_result.get("does_not_prove") or profile.get("what_it_does_not_check") or []),
        '<h3>Next recommended action</h3>', f'<p>{escape(_next_action(profile_id, profile, saved_result))}</p>',
        extra,
        '<h2>Execution Timings</h2><div class="table-wrap"><table><thead><tr><th>Stage</th><th>Wall time</th></tr></thead><tbody>' + stage_rows + '</tbody></table></div>',
        '<details><summary>Technical details</summary><h2>Protected Output Authorities and Provenance</h2>', _facts([
            ("Diagnostic report ID", report_id), ("Test identity", identity),
            ("Profile", profile_id), ("Purpose/evidence class", f"{profile.get('purpose')} / {profile.get('evidence_class')}"),
            # AUD15-06 fix: the admitted Arm session's own
            # purpose and fingerprint, not a re-derivation -- "not recorded"
            # when this saved result has no admitted Arm session at all
            # (see purpose_label's own AUD15-06 comment above).
            ("Admitted pre-run checks session purpose", arm_purpose or "No pre-run checks session is recorded for this saved result"),
            ("Admitted pre-run checks session fingerprint", arm_fingerprint or "No pre-run checks session is recorded for this saved result"),
            # step (4) the emulator model version, stamped by
            # eeg.testing.service on every synthetic/emulator campaign
            # state -- "Not recorded" for a report type with no emulator
            # session (e.g. a real-hardware technical-validation report).
            ("Emulator model version", state.get("emulator_model_version") or "Not recorded (not an emulator session)"),
            ("Expectation status", result.get("expectation_status")),
            ("Analysis ID", analysis.get("analysis_id")), ("Analysis seal", analysis.get("analysis_seal_digest")),
            ("Workflow-produced sealed report ID", report.get("report_id")), ("Protected-result reuse", reuse_display),
            ("Production eligible", result.get("production_eligible", state.get("production_eligibility"))),
        ]), '</details>',
        '<h2>Report Outputs</h2>', scientific,
        '</main></body></html>',
    ])


__all__ = ["render_diagnostic_test_report"]
