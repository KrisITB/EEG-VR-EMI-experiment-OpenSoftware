"""Self-contained deterministic HTML renderer."""

from __future__ import annotations

from html import escape
import re

from .formatting import report_mode_words
from . import polish
from .decision_index import link_html
from .table_layout import group_starts, parent_table_id
from .placeholders import split_placeholders
from .section_blocks import resolve_blocks
from .templates import REPORT_CSS


def _rich_text(value: object, *, decision_links: bool = False) -> str:
    """Escape prose while styling labelled placeholders.

    With ``decision_links`` each decision ID links to its entry in the
    bundle's ``decision_index.html``; the placeholder labels are left as they are.
    """

    parts = []
    for is_placeholder, segment in split_placeholders(str(value)):
        rendered = escape(segment)
        if is_placeholder:
            parts.append(
                f'<strong class="unresolved-value" data-unresolved="true">{rendered}</strong>'
            )
        else:
            parts.append(link_html(rendered) if decision_links else rendered)
    return "".join(parts)


def render_html(
    model: dict, inline_svgs: dict[str, str], *, decision_links: bool = False
) -> str:
    def rich(value: object) -> str:
        return _rich_text(value, decision_links=decision_links)

    presentation = model["presentation"]
    title = presentation["title"]
    figures = {
        item["figure_id"]: item for item in presentation["figure_inventory"]
    }
    table_numbers = {
        item["table_id"]: item["number"]
        for item in presentation["table_inventory"]
    }
    def namespace_inline_svg(svg: str, chart_id: str) -> str:
        prefix = f"{chart_id}-"
        identifiers = set(re.findall(r'\bid="([A-Za-z_][A-Za-z0-9_.:-]*)"', svg))
        for identifier in sorted(identifiers, key=len, reverse=True):
            replacement = prefix + identifier
            svg = svg.replace(f'id="{identifier}"', f'id="{replacement}"')
            svg = svg.replace(f'url(#{identifier})', f'url(#{replacement})')
            svg = svg.replace(f'href="#{identifier}"', f'href="#{replacement}"')
        for attribute in ("aria-labelledby", "aria-describedby"):
            svg = re.sub(
                rf'{attribute}="([^"]+)"',
                lambda match: f'{attribute}="' + " ".join(
                    prefix + token if token in identifiers else token
                    for token in match.group(1).split()
                ) + '"',
                svg,
            )
        return svg

    def render_chart(chart_id: str, svg: str) -> str:
        svg = namespace_inline_svg(svg, chart_id)
        figure = figures[chart_id]
        caption = figure["caption"]
        return (
            f'<figure class="figure-panel" data-chart-id="{escape(chart_id, quote=True)}">'
            f'{svg}<figcaption><strong>Figure {figure["number"]}. {escape(caption["title"])}</strong> '
            f'{escape(figure["caption_text"])}</figcaption></figure>'
        )

    def render_results_table(table: dict) -> str:
        table_number = table_numbers[table["table_id"]]
        columns = table["columns"]
        headers = "".join(
            f'<th scope="col">{escape(value)}</th>' for value in columns
        )
        decision_index = (
            columns.index("Decision") if "Decision" in columns else None
        )
        numeric_tokens = ("hz", "db", " p", "p-value", "se ", " z", "runs", "df", "statistic", "epsilon")

        starts = group_starts(table) if polish.GROUP_RULES else set()

        def render_row(row: list[str], position: int = -1) -> str:
            classes = ["group-start"] if position in starts else []
            if decision_index is not None and decision_index < len(row):
                decision = row[decision_index]
                if decision == "Reject H0":
                    classes.append("result-row--reject")
                elif decision == "Fail to reject H0":
                    classes.append("result-row--nonreject")
                elif decision == "Not evaluable":
                    classes.append("result-row--not-evaluable")
            cells = []
            for column, value in zip(columns, row):
                lower = column.casefold()
                cell_classes = []
                if any(token in lower for token in numeric_tokens):
                    cell_classes.append("numeric")
                if column == "Decision":
                    cell_classes.append("decision-cell")
                class_attr = (
                    f' class="{" ".join(cell_classes)}"' if cell_classes else ""
                )
                cells.append(
                    f'<td{class_attr} data-label="{escape(column, quote=True)}">'
                    f"{rich(value)}</td>"
                )
            row_class = f' class="{" ".join(classes)}"' if classes else ""
            if position in starts:
                # PM pm446 item 4: a heavier rule where the family or region changes.
                row_class += ' style="border-top:2.5px solid currentColor"'
            return f"<tr{row_class}>" + "".join(cells) + "</tr>"

        rendered_rows = [render_row(row, position) for position, row in enumerate(table["rows"])]
        if not rendered_rows:
            rendered_rows = [
                f'<tr><td colspan="{len(table["columns"])}" class="muted">'
                "No result was available for this table.</td></tr>"
            ]
        table_id = table["table_id"]
        parent_id = parent_table_id(table_id)  # a split part keeps its parent's row pairing
        if parent_id == "primary-contrasts" or parent_id.startswith("wilcoxon-"):
            row_groups = [
                "<tbody>" + "".join(rendered_rows[index:index + 2]) + "</tbody>"
                for index in range(0, len(rendered_rows), 2)
            ]
            rows = "".join(row_groups)
        else:
            rows = "<tbody>" + "".join(rendered_rows) + "</tbody>"
        notes = "".join(
            f'<p class="table-note"><strong>Note.</strong> {rich(note)}</p>'
            for note in table.get("notes", [])
        )
        return (
            f'<h3>Table {table_number}. {escape(table["title"])}</h3>'
            f'<div class="table-wrap"><table class="results-table results-table--{escape(table["table_id"], quote=True)}" data-table-id="{escape(table["table_id"], quote=True)}">'
            f'<thead><tr>{headers}</tr></thead>{rows}</table></div>{notes}'
        )
    marking = model["markings"][0] if model["markings"] else None
    report_mode = (model.get("report_finality") or {}).get("mode", "UNRESOLVED")
    first = ""
    print_header = f'<div class="print-warning">{escape(marking["compact_text"])}</div>' if marking else ""
    contents = "".join(f'<li><a href="#{escape(section["section_id"], quote=True)}">{escape(section["title"])}</a></li>' for section in model["sections"])
    sections = []
    def render_equations(items: list[dict]) -> str:
        return "".join(
            '<div class="equation" role="math" aria-label="'
            + escape(item["label"], quote=True) + '"><span class="equation-label">'
            + escape(item["label"]) + ':</span> '
            + item.get("mathml", f'<code>{escape(item["plain"])}</code>') + "</div>"
            for item in items
        )

    for section in model["sections"]:
        banner = ""
        unavailable = '<div class="card unavailable">Not available. No source was available for this section.</div>' if section["availability"] != "available" else ""
        table_markup = "".join(
            render_results_table(table) for table in section.get("tables", [])
        )
        charts = ""
        section_chart_ids = [
            figure["figure_id"]
            for figure in presentation["figure_inventory"]
            if figure["figure_id"] in inline_svgs
            and figure["section_id"] == section["section_id"]
        ]
        charts = "".join(
            render_chart(chart_id, inline_svgs[chart_id])
            for chart_id in section_chart_ids
        )
        charts_after_table = bool(section_chart_ids) and all(
            figures[chart_id]["placement"] == "after_table"
            for chart_id in section_chart_ids
        )
        narrative = (
            f'<p class="section-narrative">{rich(section["narrative"])}</p>'
            if section["narrative"]
            else ""
        )
        def render_subsection(item: dict) -> str:
            return (
                f'<aside class="educational-note"><h3>{escape(item["title"])}</h3>'
                + "".join(f'<p>{rich(value)}</p>' for value in item.get("paragraphs", []))
                + render_equations(item.get("equations", []))
                + "</aside>"
                if item.get("role") == "educational_note"
                # Item 2(d) the fenced exploratory-only mixed-model
                # subsection -- a blockquote-styled <aside>, visually and
                # structurally distinct from the surrounding narrative, so
                # the exploratory/non-evaluable status is never blended.
                else f'<aside class="exploratory-fenced-note"><h3>{escape(item["title"])}</h3>'
                + "".join(f'<blockquote><p>{rich(value)}</p></blockquote>' for value in item.get("paragraphs", []))
                + render_equations(item.get("equations", []))
                + "</aside>"
                if item.get("role") == "exploratory_fenced"
                else f'<div class="reader-subsection"><h3>{escape(item["title"])}</h3>'
                + "".join(f'<p>{rich(value)}</p>' for value in item.get("paragraphs", []))
                + render_equations(item.get("equations", []))
                + "</div>"
            )

        subsections = "".join(render_subsection(item) for item in section.get("subsections", []))
        paragraphs = "".join(
            f"<p>{rich(value)}</p>" for value in section.get("paragraphs", [])
        )
        section_modifiers = {
            "key-results-at-a-glance": "report-section--headline",
            "primary-h1-h3-results": "report-section--primary",
            "supporting-robustness-analyses": "report-section--supporting",
            "mne-cluster-maps": "report-section--cluster-map",
            "pointwise-fdr-maps": "report-section--pointwise-fdr-map",
        }
        section_class = "report-section " + section_modifiers.get(
            section["section_id"], ""
        )
        if section["print_break_before"]:
            section_class += " report-section--print-break"
        if section.get("blocks"):
            # Reading order set by the section's own ``blocks`` (presentation only).
            parts = []
            for kind, payload in resolve_blocks(section, section_chart_ids):
                if kind == "subsection":
                    parts.append(render_subsection(payload))
                elif kind == "paragraph":
                    parts.append(f"<p>{rich(payload)}</p>")
                elif kind == "unavailable":
                    parts.append(unavailable)
                elif kind == "table":
                    parts.append(render_results_table(payload))
                else:
                    parts.append(render_chart(payload, inline_svgs[payload]))
            body = "".join(parts)
        else:
            body = (
                f'{subsections}{paragraphs}{unavailable}'
                f'{"" if charts_after_table else charts}'
                f'{table_markup}'
                f'{charts if charts_after_table else ""}'
            )
        sections.append(
            f'<section id="{escape(section["section_id"], quote=True)}" class="{section_class}">{banner}'
            f'<h2>{"" if section["title"].startswith("Appendix ") else str(section["number"]) + ". "}{escape(section["title"])}</h2>{narrative}'
            f'{render_equations(section.get("equations", []))}{body}</section>'
        )
    csp = "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src 'none'; connect-src 'none'; media-src 'none'; object-src 'none'; frame-src 'none'; worker-src 'none'; base-uri 'none'; form-action 'none'"
    return "\n".join([
        "<!doctype html>", '<html lang="en"><head><meta charset="utf-8">',
        f'<meta http-equiv="Content-Security-Policy" content="{escape(csp, quote=True)}">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f'<title>{escape(title)}</title>', f"<style>{REPORT_CSS}</style>", "</head><body>",
        first, print_header,
        '<div class="layout"><nav aria-label="Report sections"><h2>Contents</h2><ol>' + contents + '</ol></nav><main>',
        f'<section class="cover" id="report-cover"><h1>{escape(title)}</h1><p class="subtitle">{escape(presentation["subtitle"])}</p>'
        f'<p class="report-mode">Report: {escape(report_mode_words(report_mode))}</p>'
        + (
            f'<div class="run-count-banner"><strong>Planned and collected Runs.</strong> '
            f'{escape(presentation["front_matter"]["run_count_banner"])}</div>'
            if presentation["front_matter"].get("run_count_banner") else ""
        ) +
        f'<p>Report ID: <code>{escape(model["report_id"])}</code><br>Analysis ID: <code>{escape((model.get("analysis_reference") or {}).get("analysis_id", "Not available"))}</code></p>'
        f'<div class="research-question"><h2>{escape(presentation["front_matter"]["question_title"])}</h2>'
        f'<p>{rich(presentation["front_matter"]["question"])}</p>'
        + (
            '<ol class="hypotheses">' + "".join(f"<li>{rich(item)}</li>" for item in presentation["front_matter"].get("hypotheses") or []) + "</ol>"
            if presentation["front_matter"].get("hypotheses") else ""
        )
        + f'<p>{rich(presentation["front_matter"]["confirmatory_rule"])}</p></div>'
        + (f'<div class="mandatory-warning">{escape(marking["full_text"])}</div>' if marking else '') + '</section>',
        *sections,
        "</main></div></body></html>", "",
    ])
