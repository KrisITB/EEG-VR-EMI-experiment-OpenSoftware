"""Markdown-only technical summary for Experiment 1 Results Reports."""

from __future__ import annotations

import json

from .radio_link_trace import radio_link_trace_lines
from .continuation_trace import reconnect_continuation_trace_lines


def _safe(value: object) -> str:
    if isinstance(value, (dict, list)):
        value = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("|", "\\|")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _table(headers: list[str], rows: list[list[object]]) -> list[str]:
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    lines.extend(
        "| " + " | ".join(_safe(value) for value in row) + " |"
        for row in rows
    )
    return lines


def _measure_label(key: str, d84: bool) -> str:
    # the counted attempts include any that failed QC, so they are not "accepted".
    if d84 and key == "accepted_run_count":
        return "Counted Run Count (accepted or failed QC)"
    return key.replace("_", " ").title()


def _dataset_rows(summary: dict, d84: bool) -> list[list[object]]:
    """Dataset/QC measures, each key once (the design block wins over the QC block)."""

    rows: list[list[object]] = []
    seen: set[str] = set()
    for block in ("dataset_design_completeness", "qc_summary"):
        for key, value in (summary.get(block) or {}).items():
            if key in seen:
                continue
            seen.add(key)
            rows.append([_measure_label(key, d84), value])
    return rows


def _continuation_section_lines(summary: dict) -> list[str]:
    """one plain line per Main Run continued after a reconnect or a server
    restart; also shown when a Run record could not be read (status unknown); no section
    at all when no Run was continued and every record was read."""

    lines = reconnect_continuation_trace_lines(summary.get("reconnect_continuations"))
    if not lines:
        return []
    return ["", "## Runs continued after a reconnect or restart (technical trace only)", "", *lines]


def render_technical_summary(
    summary: dict,
    *,
    supplemental_artifacts: dict[str, dict] | None = None,
) -> str:
    """Render a bounded engineering overview with drill-down navigation."""

    _mode = summary.get("pipeline_test_mode")
    # real technical-validation recordings read in pipeline-test mode; not synthetic.
    d84 = (
        isinstance(_mode, dict)
        and summary.get("source_purpose") == "PIPELINE_TEST"
        and _mode.get("mode") == "PIPELINE_TEST"
        and _mode.get("source") == "technical_validation"
    )
    synthetic = (
        summary.get("source_purpose") == "PIPELINE_TEST"
        or (summary.get("source_metadata") or {}).get("source_type")
        == "synthetic_report_fixture"
    ) and not d84
    identity = summary.get("identity") or {}
    authority = summary.get("authority") or {}
    producer = summary.get("producer") or {}
    diagnostics = summary.get("model_diagnostics") or summary.get(
        "diagnostics_summary"
    ) or {}
    lines = [
        "# Experiment 1 Technical Summary",
        "",
        (
            "> **PIPELINE TEST — TECHNICAL-VALIDATION RECORDINGS (D-84), NOT A RESULT.** "
            + str(_mode.get("headset_placement_statement") or "Headset placement (D-84): not recorded.")
            + " This summary has no Main, production, participant or scientific authority."
            if d84
            else "> **SYNTHETIC / PIPELINE TEST — NON-SCIENTIFIC.** This summary has "
            "no Main, production, participant, scientific, or technical-validation authority."
            if synthetic
            else "> **TECHNICAL / REPRODUCIBILITY REFERENCE.** This accompanies the "
            "human Results Report and is not a second scientific-results narrative."
        ),
        "",
        "This bounded summary describes identities, procedures, diagnostics, and artifact "
        "groups. `report_summary.v4.json` is the structured AI/audit entry point; "
        "`analysis_manifest.json` owns the exhaustive canonical inventory.",
        "",
        "## Identity and authority",
        "",
        *_table(
            ["Item", "Value"],
            [
                ["Report ID", identity.get("report_id", summary.get("report_id"))],
                ["Analysis ID", identity.get("analysis_id", summary.get("analysis_id"))],
                ["Dataset ID", identity.get("dataset_id")],
                ["Source purpose", identity.get("source_purpose", summary.get("source_purpose"))],
                ["Source analysis status", identity.get("source_analysis_execution_status", summary.get("source_analysis_execution_status"))],
                ["Summary schema", summary.get("schema_version")],
                ["Summary role", summary.get("summary_role")],
                ["Scientific authority", authority.get("scientific_authority", summary.get("scientific_authority"))],
                ["New inference performed", authority.get("inference_performed", summary.get("inference_performed"))],
            ],
        ),
        "",
        "## Software, dependencies, and configuration",
        "",
        *_table(
            ["Item", "Value"],
            [
                ["Summary producer", producer.get("module")],
                ["Report software version", producer.get("software_version")],
                ["Report Git commit", producer.get("git_commit")],
                ["Report configuration", producer.get("report_configuration")],
                ["Analysis configuration", summary.get("analysis_configuration")],
                ["Dependency versions", summary.get("dependency_versions")],
            ],
        ),
        "",
        "## Dataset, QC, and diagnostics",
        "",
        *_table(
            ["Measure", "Saved/presentation summary"],
            [
                *_dataset_rows(summary, d84),
                *[
                    [key.replace("_", " ").title(), value]
                    for key, value in diagnostics.items()
                    if key != "flagged_models"
                ],
            ],
        ),
        "",
        "## Analysis procedures represented",
        "",
        "- Primary saved 24-Run contrasts with separate H1/H2/H3 Holm-family status.",
        "- Wilcoxon/Hodges–Lehmann, repeated-measures ANOVA, and Friedman summaries.",
        "- Saved model diagnostics and leave-one-Run-out influence summaries.",
        "- Cluster-permutation and pointwise-FDR map summaries.",
        "- Run/QC and retained-epoch mains-frequency context.",
        "",
        "No model fit, test, multiplicity adjustment, or scientific inference is performed "
        "by the reporting layer.",
        "",
        "## Warnings, deviations, and unavailable material",
        "",
    ]
    flagged = diagnostics.get("flagged_models") or []
    lines.extend(
        [
            f"- Model `{_safe(item.get('component'))}` — status "
            f"`{_safe(item.get('status'))}`; warnings: {_safe(item.get('warnings') or 'none')}"
            for item in flagged
        ]
        or ["- No flagged saved model diagnostics."]
    )
    lines.extend(
        [f"- {_safe(item)}" for item in summary.get("missing_or_unavailable") or []]
        or ["- No missing/unavailable reporting inputs recorded."]
    )
    if "radio_link_recoveries" in summary:
        # one plain line per Run with a radio-link recovery.
        lines.extend(["", "## Radio-link recoveries (technical trace only)", ""])
        lines.extend(radio_link_trace_lines(summary["radio_link_recoveries"]))
    lines.extend(_continuation_section_lines(summary))

    mode = summary.get("pipeline_test_mode")
    if (
        isinstance(mode, dict)
        and summary.get("source_purpose") == "PIPELINE_TEST"
        and mode.get("mode") == "PIPELINE_TEST"
        and mode.get("source") == "technical_validation"
    ):
        # separate from, and in addition to, the fixed pipeline-test marking.
        lines.extend(
            [
                "",
                "## Pipeline-test mode (D-84)",
                "",
                "This pipeline-test report was built from a technical-validation campaign "
                f"(campaign context `{_safe(mode.get('campaign_context'))}`"
                + (f", campaign `{_safe(mode['campaign_id'])}`" if mode.get("campaign_id") else "")
                + "). It is never cited as a "
                "result and its data never join Main.",
                "",
                str(mode.get("headset_placement_statement") or "Headset placement (D-84): not recorded."),
                "",
            ]
        )
        slot_rows = [row for row in mode.get("slot_attempts") or [] if isinstance(row, dict)]
        if slot_rows:
            lines.extend(
                [
                    "Per slot, the newest completed attempt is used, including one that failed QC "
                    "(a never-cited pipeline-test inclusion rule, not a QC rule):",
                    "",
                ]
                + [
                    f"- Slot {_safe(row.get('slot'))}: attempt `{_safe(row.get('attempt_id'))}` — "
                    f"{_safe(row.get('qc_outcome'))}"
                    for row in slot_rows
                ]
                + [""]
            )

    if synthetic:
        fixture = summary.get("synthetic_fixture") or {}
        lines.extend(
            [
                "",
                "## Synthetic scope",
                "",
                *_table(
                    ["Item", "Value"],
                    [
                        ["Profile", fixture.get("profile")],
                        ["Seed", fixture.get("seed")],
                        ["Declared null effects", fixture.get("declared_null_effects")],
                        ["Upstream limitations", fixture.get("upstream_limitations")],
                        ["Coverage authority", "report_summary.v4.json#/synthetic_fixture/coverage"],
                    ],
                ),
                "",
            ]
        )

    lines.extend(["## Artifact groups", ""])
    group_rows = []
    for name, group in sorted((summary.get("artifact_groups") or {}).items()):
        counts = {
            key: value
            for key, value in group.items()
            if key.endswith("_count")
            or key in {"saved_count", "component_ids", "map_ids"}
        }
        location = group.get("root") or group.get("root_pattern") or "saved analysis root"
        group_rows.append(
            [name.replace("_", " ").title(), counts, location, group.get("full_inventory")]
        )
    lines.extend(_table(["Group", "Counts/identities", "Location", "Full inventory"], group_rows))
    lines.extend(
        [
            "",
            "## Source sets and important artifacts",
            "",
            "Each source set is a compact traceability bridge. Exact artifact paths, schemas, "
            "sizes, and SHA-256 identities are stored under the corresponding JSON pointer.",
            "",
        ]
    )
    source_rows = []
    for name, source_set in sorted((summary.get("source_sets") or {}).items()):
        artifacts = source_set.get("artifacts") or []
        representative = (artifacts[0] if artifacts else {}).get("artifact", "unavailable")
        source_rows.append(
            [
                name,
                source_set.get("description"),
                len(artifacts),
                representative,
                f"report_summary.v4.json#/source_sets/{name}",
            ]
        )
    lines.extend(
        _table(
            ["Source set", "Purpose", "Artifacts", "Representative artifact", "JSON pointer"],
            source_rows,
        )
    )

    if supplemental_artifacts:
        lines.extend(["", "Synthetic fixture authority files:", ""])
        lines.extend(
            _table(
                ["Authority", "Path", "Schema", "SHA-256"],
                [
                    [name, item.get("relative_path"), item.get("schema_version"), item.get("byte_sha256")]
                    for name, item in sorted(supplemental_artifacts.items())
                ],
            )
        )

    lines.extend(
        [
            "",
            "## Reproduction and drill-down",
            "",
            "1. Start with `report_summary.v4.json` for current state and source-set pointers.",
            "2. Select the smallest named canonical artifact needed for the question.",
            "3. Verify its SHA-256 from the source set.",
            "4. Use `analysis_manifest.json` only when an exhaustive inventory is required.",
            "",
            "Full covariance matrices, dynamic-programming support, condition sequences, "
            "cluster/FDR arrays, and Run-feature payloads remain only in canonical saved artifacts.",
            "",
        ]
    )
    return "\n".join(lines)


__all__ = ["render_technical_summary"]
