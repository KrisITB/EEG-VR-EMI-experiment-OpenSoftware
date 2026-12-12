"""Deterministic plain Markdown renderer."""

from __future__ import annotations

from .formatting import report_mode_words
from .decision_index import link_markdown
from .placeholders import split_placeholders
from .section_blocks import resolve_blocks


def _safe(value: object) -> str:
    return str(value).replace("<", "&lt;").replace(">", "&gt;").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def markdown_text(value: object, *, decision_links: bool = False) -> str:
    """Prose with labelled placeholders in bold; with ``decision_links``
 each decision ID links to its entry in the bundle's ``decision_index.md``."""

    parts = []
    for is_placeholder, segment in split_placeholders(str(value)):
        text = _safe(segment)
        if is_placeholder:
            parts.append(f"**{text}**")
        else:
            parts.append(link_markdown(text) if decision_links else text)
    return "".join(parts)


def _prose(value: object, *, decision_links: bool = False) -> str:
    return markdown_text(value, decision_links=decision_links)


def render_markdown(model: dict, *, decision_links: bool = False) -> str:
    def prose(value: object) -> str:
        return _prose(value, decision_links=decision_links)

    def front(value: str) -> str:
        return link_markdown(value) if decision_links else value

    presentation = model["presentation"]
    title = presentation["title"]
    figures = {
        item["figure_id"]: item for item in presentation["figure_inventory"]
    }
    table_numbers = {
        item["table_id"]: item["number"]
        for item in presentation["table_inventory"]
    }
    marking = model["markings"][0] if model["markings"] else None
    lines = []
    if marking:
        lines.extend([marking["full_text"], ""])
    analysis_id = (model.get("analysis_reference") or {}).get("analysis_id", "Not available")
    report_mode = (model.get("report_finality") or {}).get("mode", "UNRESOLVED")
    lines.extend([
        f"# {title}", "", presentation["subtitle"], "",
        f"Report ID: `{model['report_id']}`", "",
        f"Report: {report_mode_words(report_mode)}", "",
        f"Analysis ID: `{analysis_id}`", "",
        *(
            [f"> **Planned and collected Runs.** {front(presentation['front_matter']['run_count_banner'])}", ""]
            if presentation["front_matter"].get("run_count_banner") else []
        ),
        f"## {presentation['front_matter']['question_title']}", "",
        front(presentation["front_matter"]["question"]), "",
        *[
            line for number, item in enumerate(presentation["front_matter"].get("hypotheses") or [], start=1)
            for line in (f"{number}. {front(item)}",)
        ],
        *([""] if presentation["front_matter"].get("hypotheses") else []),
        front(presentation["front_matter"]["confirmatory_rule"]), "", "## Contents", "",
    ])
    for index, section in enumerate(model["sections"], 1):
        lines.append(f"{index}. [{section['title']}](#{section['section_id']})")
    lines.append("")
    def append_equations(items: list[dict]) -> None:
        for item in items:
            lines.extend([f"**{item['label']}:**", "", item.get("markdown", f"`${item['plain']}`"), ""])

    def append_subsection(subsection: dict) -> None:
        lines.extend([f"### {subsection['title']}", ""])
        for paragraph in subsection.get("paragraphs", []):
            lines.extend([prose(paragraph), ""])
        append_equations(subsection.get("equations", []))

    def append_table(table: dict) -> None:
        table_number = table_numbers[table["table_id"]]
        lines.extend([f"### Table {table_number}. {table['title']}", ""])
        lines.extend(
            [
                "| " + " | ".join(_safe(value) for value in table["columns"]) + " |",
                "|" + "|".join("---" for _ in table["columns"]) + "|",
            ]
        )
        if table["rows"]:
            lines.extend(
                "| " + " | ".join(prose(value) for value in row) + " |"
                for row in table["rows"]
            )
        else:
            lines.append(
                "| No result was available for this table. |"
                + " |" * (len(table["columns"]) - 1)
            )
        lines.append("")
        for note in table.get("notes", []):
            lines.extend([f"*Note.* {prose(note)}", ""])

    def append_figure(figure: dict) -> None:
        title_text = figure["caption"]["title"]
        lines.extend(
            [
                f"![{_safe(title_text)}]({_safe(figure['relative_svg_path'])})",
                "",
                f"**Figure {figure['number']}. {_safe(title_text)}.** {_safe(figure['caption_text'])}",
                "",
            ]
        )

    for section in model["sections"]:
        lines.extend([f"## {'' if str(section['title']).startswith('Appendix ') else str(section['number']) + '. '}{section['title']}", ""])
        if section["narrative"]:
            lines.extend([prose(section["narrative"]), ""])
        append_equations(section.get("equations", []))
        section_figures = [
            figure for figure in presentation["figure_inventory"]
            if figure["section_id"] == section["section_id"]
        ]
        if section.get("blocks"):
            by_id = {figure["figure_id"]: figure for figure in section_figures}
            for kind, payload in resolve_blocks(section, [figure["figure_id"] for figure in section_figures]):
                if kind == "subsection":
                    append_subsection(payload)
                elif kind == "paragraph":
                    lines.extend([prose(payload), ""])
                elif kind == "unavailable":
                    lines.extend(["**Not available.** No source was available for this section.", ""])
                elif kind == "table":
                    append_table(payload)
                else:
                    append_figure(by_id[payload])
            lines.append("")
            continue
        for subsection in section.get("subsections", []):
            append_subsection(subsection)
        for paragraph in section.get("paragraphs", []):
            lines.extend([prose(paragraph), ""])
        if section["availability"] != "available":
            lines.extend(["**Not available.** No source was available for this section.", ""])
        for table in section.get("tables", []):
            append_table(table)
        for figure in section_figures:
            append_figure(figure)
        lines.append("")
    lines.append("")
    return "\n".join(lines)
