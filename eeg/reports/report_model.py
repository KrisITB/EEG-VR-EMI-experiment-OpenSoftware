"""Current Experiment 1 scientific-report model construction."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path

from eeg.run_count import (
    MAIN_DECISION_MINIMUM_RUNS,
    PLANNED_MAIN_RUN_COUNT_RECORD_KEY,
    decisions_issued_for,
    main_slot_pool_count,
    pair_count,
    run_count_of,
)

from . import polish
from .contracts import ORDINARY_REPORT_POLICY_ID, ReportError
from .table_layout import live_before_sd_figures, live_before_sd_rows, split_wide_tables
from .formatting import count_noun, display_units
from .report_text import KEY_FIGURE_CHART_ID, KEY_FIGURE_LEAD
from .markings import resolve_markings, technical_validation_variant
from .policies import (
    FOUR_TEST_SCOPE,
    SIX_FAMILY_SCOPE,
    policy_artifact_name,
    regional_from_trace,
    report_policy,
    six_family_from_trace,
)
from .record_facts import fill_record_facts


#: Fixed reading orders for sections whose layout does not depend on the results. Section 5
#: opens with its flow diagram, which the text says is "below" (.3b, first review).
FIXED_SECTION_BLOCKS: dict[str, list[dict]] = {
    "signal-processing-statistical-methods": [
        {"figure": "analysis_flow_diagram"},
        {"subsections": "all"},
        {"paragraphs": "all"},
        {"tables": "all"},
        {"figures": "rest"},
    ],
}


def referenced_equation_ids(sections: list[dict]) -> set[str]:
    """Equation ids a list of policy sections (and their subsections) actually print."""

    found: set[str] = set()
    for section in sections:
        found.update(section.get("equation_ids") or [])
        for subsection in section.get("subsections") or []:
            found.update(subsection.get("equation_ids") or [])
    return found


#: The section that states the planned and completed Run counts and any procedure the
#: analysis recorded as not evaluable for that count (T-386).
RUN_COUNT_SECTION_ID = "experiment"

#: Plain names for the procedures the analysis may record as ``not_evaluable``.
PROCEDURE_LABELS = {
    "one_sample_t": "One-sample t-test",
    "wilcoxon_hodges_lehmann": "Wilcoxon signed-rank test with Hodges-Lehmann interval",
    "anova_greenhouse_geisser": "Repeated-measures ANOVA (Greenhouse-Geisser)",
    "friedman": "Friedman test",
    "leave_one_out": "Leave-one-out influence check",
    "run_order_lag1": "Run-order (lag-1) check",
}


def planned_run_count(authority: Mapping) -> int:
    """The planned Run count the saved analysis records (``result_states.run_count``)."""

    manifest = authority.get("manifest") or {}
    return run_count_of(authority.get("states") or manifest.get("result_states"))


def completed_run_count(authority: Mapping, planned: int) -> int:
    """Runs the saved analysis actually used: its ordered Run features (the planned count if none are listed)."""

    features = authority.get("run_features")
    if features is None:
        features = (authority.get("manifest") or {}).get("ordered_run_features")
    return planned if features is None else len(features)


def run_count_sentence(planned: int, completed: int) -> str:
    return (
        f"The campaign planned {count_noun(planned, 'Run')} ({count_noun(pair_count(planned), 'reversal pair')}); "
        f"{completed} {'was' if completed == 1 else 'were'} completed."
    )


#: The study-state transition journal (written by ``Experiment1StudyState.transition``).
_STUDY_STATE_JOURNAL = ("acquisition", "experiment1.v1", "study_state", "transitions.v1.jsonl")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def planned_count_booking(data_root) -> dict | None:
    """The first Main booking's record of the planned count: ``{"planned", "recorded_at"}``.

    Read from the append-only study-state journal: the first transition to
    ``collection_active`` whose record references carry ``planned_main_run_count`` (PM pm162,
    step 1). ``None`` when there is no such record (no root, no journal, or a booking written
    before the field existed). Read-only; nothing is inferred.
    """

    if data_root is None:
        return None
    path = Path(data_root).joinpath(*_STUDY_STATE_JOURNAL)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("new_state") != "collection_active":
            continue
        refs = event.get("operator_supplied_record_references")
        if not isinstance(refs, dict) or PLANNED_MAIN_RUN_COUNT_RECORD_KEY not in refs:
            return None
        return {"planned": refs[PLANNED_MAIN_RUN_COUNT_RECORD_KEY], "recorded_at": event.get("timestamp")}
    return None


def run_count_disclosure(
    planned: int, accepted: int, *, purpose: str | None, booking: Mapping | None
) -> str:
    """The planned/collected disclosure (PM pm162, F10), shown as the report's banner.

    Main: "Planned runs: N (registered default 24), fixed on <date> before the first Main run;
    accepted runs: M." The date is the stored booking timestamp; when none is stored the
    sentence says so. Other purposes (technical validation, pipeline tests) state the counts
    only. For N other than 24 the per-family calibration sentence follows; below the decision
    floor (the decided minimum) the descriptive-only statement follows.
    """

    from .report_text import SIMULATED_RUN_COUNT, calibration_pointer

    default = main_slot_pool_count()
    head = f"Planned runs: {planned} (registered default {default})"
    if purpose == "MAIN_EXPERIMENT":
        stamp = str((booking or {}).get("recorded_at") or "")
        if booking and booking.get("planned") == planned and _DATE.match(stamp):
            head += f", fixed on {stamp[:10]} before the first Main run"
        else:
            head += "; the date the count was fixed is not stored in the study-state record"
    parts = [f"{head}; accepted runs: {accepted}."]
    if planned != SIMULATED_RUN_COUNT:
        calibration = calibration_pointer(planned)
        parts.append(calibration[0].upper() + calibration[1:] + ".")
    if not decisions_issued_for(planned):
        parts.append(
            f"Descriptive only: decisions need at least {MAIN_DECISION_MINIMUM_RUNS} runs; "
            f"none is issued for {planned} runs."
        )
    return " ".join(parts)


def _not_evaluable_records(value, found: dict) -> None:
    if isinstance(value, Mapping):
        # R4: a roll-up record that only wraps the per-recording records names no procedure and no
        # count; the wrapped records carry both, so only those are reported.
        if (
            value.get("status") == "not_evaluable" and "minimum_n" in value
            and (value.get("procedure") or value.get("n") is not None)
        ):
            key = (value.get("procedure"), value.get("n"), value.get("minimum_n"))
            found.setdefault(key, value)
        for item in value.values():
            _not_evaluable_records(item, found)
    elif isinstance(value, list):
        for item in value:
            _not_evaluable_records(item, found)


def not_evaluable_sentence(record: Mapping) -> str:
    procedure = record.get("procedure")
    label = PROCEDURE_LABELS.get(procedure, str(procedure or "A procedure").replace("_", " "))
    basis = str(record.get("analysis_basis") or record.get("unit") or "")
    unit = "reversal pairs" if "pair" in basis else ("Runs" if basis else "Runs or reversal pairs")
    count = record.get("n")
    noun = {"Runs": "Run", "reversal pairs": "reversal pair"}.get(unit)
    only = count_noun(count, noun, unit) if noun and count is not None else f"{count} {unit}"
    return f"{label} not evaluated: only {only}, at least {record.get('minimum_n')} needed."


def not_evaluable_sentences(authority: Mapping) -> list[str]:
    """One plain sentence per procedure the saved analysis recorded as ``not_evaluable``.

    Read from the analysis manifest and every saved JSON output it lists; nothing is recomputed.
    """

    found: dict = {}
    _not_evaluable_records(authority.get("manifest") or {}, found)
    seen_paths = set()
    for artifact in (authority.get("artifacts") or {}).values():
        path = artifact.get("path") if isinstance(artifact, Mapping) else None
        if path is None or str(path) in seen_paths or not str(path).endswith(".json"):
            continue
        seen_paths.add(str(path))
        try:
            _not_evaluable_records(json.loads(path.read_text(encoding="utf-8")), found)
        except (OSError, ValueError):
            continue
    return [not_evaluable_sentence(record) for record in found.values()]


def build_report_model(
    report_id: str,
    authority: dict,
    report_policy_id: str = ORDINARY_REPORT_POLICY_ID,
    report_summary: dict | None = None,
) -> dict:
    """Project a verified ordinary saved analysis into the fixed report slots."""
    if (
        report_policy_id != ORDINARY_REPORT_POLICY_ID
        or authority.get("source_kind") != "ordinary"
    ):
        raise ReportError(
            "unsupported_input_contract",
            "The current report model accepts ordinary saved analyses only",
        )
    if report_summary is None:
        from .results_summary import prepare_report_summary

        report_summary = prepare_report_summary(report_id, authority)

    run_count = planned_run_count(authority)
    completed = completed_run_count(authority, run_count)
    manifest = authority["manifest"]
    purpose = manifest.get("purpose")
    disclosure = run_count_disclosure(
        run_count, completed, purpose=purpose,
        booking=planned_count_booking(authority.get("data_root")) if purpose == "MAIN_EXPERIMENT" else None,
    )
    run_count_paragraphs = [
        disclosure, run_count_sentence(run_count, completed), *not_evaluable_sentences(authority),
    ]
    # stats-review F8: an older saved four-test analysis is worded as one.
    four_test = report_summary.get("confirmatory_scope") == FOUR_TEST_SCOPE
    # stats-review S-F6: an older saved six-family (pre-D-178) analysis is worded as one.
    six_family = report_summary.get("third_harmonic_scope") == SIX_FAMILY_SCOPE
    policy = report_policy(report_policy_id, run_count, regional=not four_test, six_family=six_family)
    projected = report_summary.get("trace_fields") or {}
    markings = resolve_markings(
        manifest.get("scientific_purpose", manifest.get("purpose", "")),
        list(authority.get("required_report_markings") or []),
        report_policy_id,
        variant=technical_validation_variant((authority.get("dataset") or {}).get("manifest")),
    )
    sections = []
    table_number = 0
    table_inventory = []
    equations = policy.get("equations") or {}
    print_breaks = set(policy.get("print_break_before_sections") or [])
    # pm577 (d): the current section policy has no "experiment" section, so these paragraphs were
    # dropped. The banner already carries the disclosure; the sentences on procedures the saved
    # analysis could not evaluate go to the supporting analyses instead.
    fallback_not_evaluable = (
        not_evaluable_sentences(authority)
        if RUN_COUNT_SECTION_ID not in {item["id"] for item in policy["section_policy"]["sections"]}
        else []
    )
    for index, section in enumerate(policy["section_policy"]["sections"]):
        # (b)/1(c) a section may declare
        # `merged_ids` (report_structure.py's manifest names no separate slot
        # for some legacy content, e.g. the former standalone
        # "exploratory-acquisition-context" section, which is now folded into
        # "what-the-recordings-look-like"). Tables, subsections, paragraphs and
        # fields are looked up under the section's own id *and* every merged
        # id, in that order, so `results_summary.py`'s existing dicts (still
        # keyed by the original legacy ids) do not need to change.
        lookup_ids = [section["id"], *section.get("merged_ids", [])]
        section_tables = [
            table
            for lookup_id in lookup_ids
            for table in (report_summary.get("tables") or {}).get(lookup_id, [])
        ]
        if polish.LIVE_BEFORE_SD:
            section_tables = [live_before_sd_rows(table) for table in section_tables]
        if polish.SPLIT_WIDE_TABLES:
            section_tables = split_wide_tables(section_tables)
        for table in section_tables:
            table_number += 1
            title = table.get("title")
            columns = table.get("columns")
            # R18-07 / PM4 CRITICAL guard: a table heading is only "present and
            # correct" if it carries real, non-blank text and real column
            # headers. A blank or missing title/column set must fail closed
            # rather than reach the reader as an empty "Table N." heading.
            if not isinstance(title, str) or not title.strip():
                raise ReportError(
                    "report_publication_failure",
                    f"Table {table_number} ({table.get('table_id')}) is missing a "
                    "non-blank heading title",
                )
            if not columns or any(
                not isinstance(column, str) or not column.strip()
                for column in columns
            ):
                raise ReportError(
                    "report_publication_failure",
                    f"Table {table_number} ({table.get('table_id')}) is missing "
                    "non-blank column headings",
                )
            table_inventory.append(
                {
                    "table_id": table["table_id"],
                    "number": table_number,
                    "title": title,
                    "section_id": section["id"],
                }
            )
        section_subsections = []
        for subsection in [
            *list(section.get("subsections") or []),
            *[
                subsection
                for lookup_id in lookup_ids
                for subsection in (report_summary.get("section_subsections") or {}).get(
                    lookup_id, []
                )
            ],
        ]:
            subsection = deepcopy(subsection)
            # audit C1/C2: the setup's record facts, from the saved records.
            subsection["paragraphs"] = [
                fill_record_facts(paragraph, report_summary.get("report_finality"))
                for paragraph in subsection.get("paragraphs") or []
            ]
            subsection["equations"] = [
                {"equation_id": equation_id, **deepcopy(equations[equation_id])}
                for equation_id in subsection.pop("equation_ids", [])
            ]
            section_subsections.append(subsection)
        sections.append(
            {
                "section_id": section["id"],
                "number": index + 1,
                "title": section["title"],
                "print_break_before": section["id"] in print_breaks,
                "policy_source": {
                    "source_artifact_key": policy_artifact_name(report_policy_id),
                    "source_field_or_json_pointer": f"/SECTIONS/{index}",
                },
                "narrative": section["narrative"],
                "equations": [
                    {"equation_id": equation_id, **deepcopy(equations[equation_id])}
                    for equation_id in section.get("equation_ids", [])
                ],
                "subsections": section_subsections,
                "paragraphs": [
                    *list(section.get("paragraphs") or []),
                    *(run_count_paragraphs if section["id"] == RUN_COUNT_SECTION_ID else []),
                    *(fallback_not_evaluable if section["id"] == "supporting-robustness-analyses" else []),
                    *[
                        paragraph
                        for lookup_id in lookup_ids
                        for paragraph in (report_summary.get("section_paragraphs") or {}).get(
                            lookup_id, []
                        )
                    ],
                ],
                "fields": [
                    field
                    for lookup_id in lookup_ids
                    for field in list(projected.get(lookup_id, []))
                ],
                "tables": section_tables,
                "availability": "available",
            }
        )
        # Reading order inside the section (presentation only, see section_blocks.py): the
        # summary may order its own section, else a fixed layout may apply.
        blocks = (report_summary.get("section_layout") or {}).get(section["id"]) or FIXED_SECTION_BLOCKS.get(
            section["id"]
        )
        if blocks:
            sections[-1]["blocks"] = deepcopy(list(blocks))
    # Item 2 no first-use glossary insertions in the main text.
    # Terms are defined in Appendix B (eeg.reports.glossary.GLOSSARY); the text itself uses at
    # most a short plain phrase.
    return {
        "schema_version": "experiment1_scientific_report_model.v7",
        "report_id": report_id,
        "run_count": run_count,
        "pair_count": pair_count(run_count),
        "completed_run_count": completed,
        "analysis_reference": {"analysis_id": manifest["analysis_id"]},
        "sections": sections,
        "markings": markings,
        "charts": [],
        "policy_trace": {
            "report_policy_id": report_policy_id,
            **({"confirmatory_scope": FOUR_TEST_SCOPE} if four_test else {}),
            **({"third_harmonic_scope": SIX_FAMILY_SCOPE} if six_family else {}),
        },
        "scientific_purpose": manifest.get("purpose"),
        "dataset_id": (authority.get("dataset") or {}).get("manifest", {}).get(
            "dataset_id"
        ),
        "report_finality": report_summary.get("report_finality") or {},
        "presentation": {
            "title": policy["report_title"],
            "subtitle": policy["report_subtitle"],
            # PM pm162 (F10): the planned/collected banner heads every format.
            "front_matter": {**deepcopy(policy["front_matter"]), "run_count_banner": disclosure},
            "table_inventory": table_inventory,
            "figure_inventory": [],
            # Only the equations this document actually prints (the rest are printed
            # in the appendix document, which carries its own inventory).
            "equation_inventory": [
                {"equation_id": equation_id, **deepcopy(value)}
                for equation_id, value in equations.items()
                if equation_id in referenced_equation_ids(policy["section_policy"]["sections"])
            ],
            "official_pdf_route": "HTML_CHROMIUM",
        },
    }


def finalize_report_model(model: dict) -> dict:
    """Assign canonical figure placement, captions, order, and numbering once."""

    policy = report_policy(
        model["policy_trace"]["report_policy_id"], model.get("run_count"),
        regional=regional_from_trace(model["policy_trace"]),
        six_family=six_family_from_trace(model["policy_trace"]),
    )
    specs: dict[str, dict] = {}

    def register(chart_id: str | None, section_id: str | None, caption: dict | None,
                 *, placement: str = "before_table", role: str = "DESCRIPTIVE") -> None:
        if chart_id and section_id and caption:
            specs[chart_id] = {
                "figure_id": chart_id,
                "section_id": section_id,
                "placement": placement,
                "caption": deepcopy(caption),
                "scientific_role": caption.get("scientific_role", role),
                "inclusion": caption.get("inclusion", "MAIN_REPORT"),
            }

    svg = policy["svg_policy"]
    primary_figures = svg.get("primary_figures") or {}
    if primary_figures:
        for item in primary_figures.values():
            register(
                item.get("chart_id"), item.get("section_id") or svg.get("section_id"), item.get("caption"),
                role="PRIMARY_CONFIRMATORY",
            )
    else:
        register(
            svg.get("chart_id"), svg.get("section_id"), svg.get("caption"),
            role="PRIMARY_CONFIRMATORY",
        )
    for group_name, role in (
        ("coordinate_maps", "METHOD"),
        ("epoch_frequency_heatmaps", "DESCRIPTIVE"),
    ):
        group = svg.get(group_name) or {}
        for pathway in ("wireless", "sd"):
            item = group.get(pathway) or {}
            register(item.get("chart_id"), group.get("section_id"), item.get("caption"), role=role)
    for chart_id, item in (svg.get("explanatory_figures") or {}).items():
        register(chart_id, item.get("section_id"), item.get("caption"), role="METHOD")
    publication = svg.get("publication_visualizations") or {}
    for chart_id, caption in (publication.get("figures") or {}).items():
        register(chart_id, publication.get("section_id"), caption)
    mains = svg.get("mains_frequency_context") or {}
    register(
        mains.get("chart_id"), mains.get("section_id"), mains.get("caption"),
        placement=mains.get("placement", "before_table"), role="ACQUISITION_CONTEXT",
    )

    order = {figure_id: index for index, figure_id in enumerate(policy["figure_order"])}
    charts = {chart["chart_id"]: chart for chart in model.get("charts", [])}
    unknown = set(charts) - set(specs)
    if unknown:
        raise ReportError(
            "report_publication_failure",
            f"Figure has no canonical presentation definition: {sorted(unknown)[0]}",
        )
    selected = [specs[figure_id] for figure_id in charts if figure_id in specs]
    selected.sort(key=lambda item: order.get(item["figure_id"], len(order)))
    if polish.LIVE_BEFORE_SD:
        selected = live_before_sd_figures(selected)
    for number, item in enumerate(selected, 1):
        item["number"] = number
        item["relative_svg_path"] = f"figures/{item['figure_id']}.svg"
        item["relative_pdf_path"] = f"figures_pdf/{item['figure_id']}.pdf"
        caption = item["caption"]
        # pm574 B2: a figure may name what it flags in the saved data (e.g. the Runs beyond the
        # whiskers); the sentence is the chart's own, placed before the caption's limitation.
        addendum = str((charts.get(item["figure_id"]) or {}).get("caption_addendum") or "")
        item["caption_text"] = display_units(" ".join(
            [
                *(caption[key] for key in ("method", "scope", "units", "stream_condition") if caption.get(key)),
                *([addendum] if addendum else []),
                *([caption["limitation"]] if caption.get("limitation") else []),
            ]
        ))
    model["presentation"]["figure_inventory"] = selected
    # R5: the summary points at its key figure only when that figure is in the report.
    key_figure_present = any(
        item["figure_id"] == KEY_FIGURE_CHART_ID and item["section_id"] == "study-overview" for item in selected
    )
    for section in model.get("sections") or []:
        if section.get("section_id") == "study-overview" and not key_figure_present:
            section["paragraphs"] = [
                paragraph for paragraph in section.get("paragraphs") or []
                if not (isinstance(paragraph, str) and paragraph.startswith(KEY_FIGURE_LEAD))
            ]
    return model


__all__ = ["build_report_model", "finalize_report_model"]
