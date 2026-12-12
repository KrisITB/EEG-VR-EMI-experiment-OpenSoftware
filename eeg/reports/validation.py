"""Semantic and security validation for current scientific-report outputs."""

from __future__ import annotations

import re
from html import escape
from html import unescape

from .contracts import ORDINARY_REPORT_POLICY_ID, ReportError
from .decision_index import (
    DATED_DECISION_REFERENCE,
    DECISION_INDEX_HREF,
    unlink_html,
    unlink_markdown,
)
from .markdown import markdown_text
from .placeholders import malformed_placeholders
from .markings import (
    MANDATORY_PLACEMENTS,
    TECHNICAL_VALIDATION_MARKING,
    TEX_MARKING_COMMENT_PREFIX,
    tex_marking_comment,
)
from .policies import regional_from_trace, report_policy
from .tex import (
    _escape as tex_escape,
    _table_cell as tex_table_cell,
    render_tex_marking_cover,
    render_tex_marking_header,
)


TRACE_FIELDS = {
    "field_id", "saved_source_value", "display_formatted_value", "source_artifact_key",
    "source_field_or_json_pointer", "source_status",
}
POLICY_SOURCE_FIELDS = {"source_artifact_key", "source_field_or_json_pointer"}
RESULTS_TABLE_FIELDS = {
    "table_id", "title", "columns", "rows", "sources", "source_set", "notes",
}
RESULTS_SOURCE_FIELDS = {"artifact", "schema", "sha256", "byte_size"}


def _validate_policy_source(value: object) -> None:
    if not isinstance(value, dict) or set(value) != POLICY_SOURCE_FIELDS or not all(value.values()):
        raise ReportError("report_publication_failure", "Renderer-owned report-model value lacks exact policy traceability")


def _validate_traceable_value(value: object) -> None:
    if not isinstance(value, dict) or not TRACE_FIELDS.issubset(value) or "source_artifact_digest" in value:
        raise ReportError("report_publication_failure", "Report model contains an untraced scientific value")
    if value["source_status"] not in {
        "available_in_saved_source", "not_available_in_saved_source",
        "source_invalid", "source_ambiguous",
    }:
        raise ReportError("report_publication_failure", "Report model contains an invalid source status")


def _reject_partial_trace(value: object) -> None:
    if isinstance(value, dict):
        if set(value) == POLICY_SOURCE_FIELDS:
            return
        present = TRACE_FIELDS.intersection(value)
        if present and not TRACE_FIELDS.issubset(value):
            raise ReportError("report_publication_failure", "Nested report-model value has only a partial scientific trace")
        for item in value.values():
            _reject_partial_trace(item)
    elif isinstance(value, list):
        for item in value:
            _reject_partial_trace(item)


def _validate_results_table(value: object) -> None:
    if not isinstance(value, dict) or set(value) != RESULTS_TABLE_FIELDS:
        raise ReportError("report_publication_failure", "Results Report table contract is invalid")
    columns = value.get("columns")
    rows = value.get("rows")
    sources = value.get("sources")
    source_set = value.get("source_set")
    notes = value.get("notes")
    if (
        not isinstance(value.get("table_id"), str)
        or not value["table_id"]
        or not isinstance(value.get("title"), str)
        or not value["title"]
        or not isinstance(columns, list)
        or not columns
        or not all(isinstance(item, str) and item for item in columns)
        or not isinstance(rows, list)
        or any(
            not isinstance(row, list)
            or len(row) != len(columns)
            or not all(isinstance(item, str) for item in row)
            for row in rows
        )
        or not isinstance(sources, list)
        or not isinstance(source_set, str)
        or not re.fullmatch(r"#/source_sets/[a-z0-9_]+", source_set)
        or not isinstance(notes, list)
        or not all(isinstance(note, str) for note in notes)
    ):
        raise ReportError("report_publication_failure", "Results Report table content is invalid")
    for source in sources:
        allowed = RESULTS_SOURCE_FIELDS | {"component"}
        if (
            not isinstance(source, dict)
            or (
                set(source) != RESULTS_SOURCE_FIELDS
                and set(source) != allowed
            )
            or not all(source.get(key) for key in RESULTS_SOURCE_FIELDS)
            or not isinstance(source["byte_size"], int)
            or source["byte_size"] < 0
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", source["sha256"])
        ):
            raise ReportError("report_publication_failure", "Results Report source note is invalid")


def validate_report_model(model: dict) -> None:
    report_policy_id = model.get("policy_trace", {}).get(
        "report_policy_id"
    )
    policy = report_policy(
        report_policy_id, model.get("run_count"),
        regional=regional_from_trace(model.get("policy_trace")),
    )
    sections = policy["section_policy"]["sections"]
    if set(model) != {"schema_version", "report_id", "run_count", "pair_count", "completed_run_count", "analysis_reference", "sections", "markings", "charts", "policy_trace", "scientific_purpose", "dataset_id", "report_finality", "presentation"}:
        raise ReportError("report_publication_failure", "Report model contains an unsupported top-level value")
    if model.get("completed_run_count") != model.get("run_count"):
        # Q7 (PM pm162): a Main with fewer Runs collected than planned stays unanalysable.
        raise ReportError(
            "report_publication_failure",
            f"planned {model.get('run_count')}, collected {model.get('completed_run_count')}; "
            "analysis needs all planned runs",
        )
    finality = model.get("report_finality")
    if (
        not isinstance(finality, dict)
        or set(finality) != {"mode", "required_authorities_frozen", "authority_slots"}
        or finality.get("mode") not in {"PIPELINE_TEST", "FINAL_EMPIRICAL_REPORT"}
        or not isinstance(finality.get("required_authorities_frozen"), bool)
        or not isinstance(finality.get("authority_slots"), list)
    ):
        raise ReportError("report_publication_failure", "Report finality contract is invalid")
    if [row["section_id"] for row in model.get("sections", [])] != [row["id"] for row in sections]:
        raise ReportError("report_publication_failure", "Report section order is invalid")
    for section in model["sections"]:
        expected_section_fields = {
            "section_id", "number", "title", "print_break_before", "narrative",
            "equations", "policy_source", "fields",
            "availability",
            "tables", "paragraphs", "subsections",
        }
        if set(section) - {"blocks"} != expected_section_fields:
            raise ReportError("report_publication_failure", "Report section contains an unsupported value")
        _validate_policy_source(section["policy_source"])
        for field in section.get("fields", []):
            _validate_traceable_value(field)
        for table in section.get("tables", []):
            _validate_results_table(table)
        for subsection in section.get("subsections", []):
            if (
                not isinstance(subsection, dict)
                or not set(subsection).issubset({"title", "paragraphs", "role", "equations"})
                or not isinstance(subsection.get("title"), str)
                or not isinstance(subsection.get("paragraphs"), list)
                or not isinstance(subsection.get("equations"), list)
                or not all(isinstance(value, str) for value in subsection["paragraphs"])
            ):
                raise ReportError(
                    "report_publication_failure",
                    "Report subsection contains an unsupported value",
                )
    presentation = model.get("presentation")
    if (
        not isinstance(presentation, dict)
        or set(presentation) != {
            "title", "subtitle", "front_matter", "table_inventory",
            "figure_inventory", "equation_inventory", "official_pdf_route",
        }
        or presentation.get("official_pdf_route") != "HTML_CHROMIUM"
        or [item.get("number") for item in presentation.get("table_inventory", [])]
        != list(range(1, len(presentation.get("table_inventory", [])) + 1))
        or [item.get("number") for item in presentation.get("figure_inventory", [])]
        != list(range(1, len(presentation.get("figure_inventory", [])) + 1))
    ):
        raise ReportError("report_publication_failure", "Canonical presentation inventory is invalid")
    for marking in model.get("markings", []):
        _validate_policy_source(marking.get("policy_source"))
        directive = marking.get("directive_id")
        expected = policy["marking_policy"].get(directive)
        if (
            isinstance(expected, dict)
            and directive == TECHNICAL_VALIDATION_MARKING
            and marking.get("placement_statement")
        ):
            # technical-validation marking: policy text + the saved placement line.
            expected = {
                **expected,
                "full_text": expected["full_text"] + "\n\n" + str(marking["placement_statement"]),
            }
        if (
            not isinstance(expected, dict)
            or any(marking.get(key) != value for key, value in expected.items())
            or marking.get("verified_placement_records") != MANDATORY_PLACEMENTS
        ):
            raise ReportError("report_publication_failure", "Mandatory marking identity, text, or placement is incomplete")
    allowed_chart_keys = {
        "chart_id", "status", "chart_specification_id", "display_domain_db", "data",
        "policy_source", "chart_identity", "display_scaling", "display_quantiles_db",
        "pathway_nyquist_hz", "target_symbol", "control_symbol", "pathway",
        "display_frequency_domain_hz", "svg_dimensions",
        # pm574 B2: the caption sentence a figure writes from its own traced data (the Runs
        # beyond the box-plot whiskers); every value in it is read from the chart's data.
        "caption_addendum",
    }
    for chart in model.get("charts", []):
        if not isinstance(chart, dict) or not set(chart).issubset(allowed_chart_keys):
            raise ReportError("report_publication_failure", "Chart contains an unsupported or untraced value")
        _validate_policy_source(chart.get("policy_source"))
        for datum in chart.get("data", []):
            _validate_traceable_value(datum)
    _reject_partial_trace(model)


def _plain_text_of(name: str, content: str) -> str:
    """Visible text of one generated file, for the placeholder scan."""

    if name.endswith(".html"):
        return unescape(re.sub(r"<[^>]+>", "", content))
    if name.endswith(".tex"):
        text = content.replace(r"\allowbreak{}", "")
        for escaped, plain in ((r"\_", "_"), (r"\&", "&"), (r"\%", "%"), (r"\#", "#"), (r"\$", "$")):
            text = text.replace(escaped, plain)
        return text
    return content


def validate_generated_text(
    outputs: dict[str, str],
    report_policy_id: str = ORDINARY_REPORT_POLICY_ID,
) -> None:
    forbidden = report_policy(report_policy_id)[
        "terminology_policy"
    ]["forbidden_active_terms"]
    for name, content in outputs.items():
        lowered = content.lower()
        for term in forbidden:
            if re.search(rf"(?<![a-z0-9]){re.escape(term.lower())}(?![a-z0-9])", lowered):
                raise ReportError("report_publication_failure", f"Forbidden active terminology in {name}: {term}")
        # decision references are IDs only, never "".
        if DATED_DECISION_REFERENCE.search(content):
            raise ReportError(
                "report_publication_failure",
                f"Report contains a dated decision reference in {name}",
            )
        # every unfilled value carries one of the four labelled forms.
        bad_placeholders = malformed_placeholders(_plain_text_of(name, content))
        if bad_placeholders:
            raise ReportError(
                "report_publication_failure",
                f"Report contains an unlabelled or empty placeholder in {name}: {bad_placeholders[0]}",
            )
    html = outputs.get("report.html", "")
    security_html = re.sub(
        r'href=["\']data:image/png;base64,[A-Za-z0-9+/=\s]+["\']',
        'href="embedded-publication-raster"',
        html,
    )
    security_html = re.sub(
        r'url\(#[A-Za-z0-9_.:-]+\)',
        'internal-paint-reference',
        security_html,
    )
    if re.search(
        r"<\s*script|<[^>]+\son[a-z]+\s*=|<\s*(?:img|object|embed|iframe|link|foreignObject)\b|(?:href|src)\s*=\s*[\"']?\s*data:",
        security_html,
        re.IGNORECASE,
    ):
        raise ReportError("report_publication_failure", "HTML contains executable or external-resource markup")
    # The only non-"#" link allowed is a decision reference into the
    # bundle's own decision_index.html (checked against it at generation).
    if any(
        not href.startswith("#") and not DECISION_INDEX_HREF.fullmatch(href)
        for href in re.findall(r'<a[^>]+href="([^"]+)"', html, re.IGNORECASE)
    ):
        raise ReportError("report_publication_failure", "HTML contains a non-internal link")
    if re.search(r"<[^>]+\bsrc\s*=|url\s*\(", security_html, re.IGNORECASE):
        raise ReportError("report_publication_failure", "HTML contains an external-resource locator")
    hrefs = re.findall(r'<a[^>]+href="#([^"]+)"', html)
    id_values = re.findall(r'id="([^"]+)"', html)
    ids = set(id_values)
    if len(id_values) != len(ids):
        raise ReportError("report_publication_failure", "HTML contains duplicate IDs")
    if any(target not in ids for target in hrefs):
        raise ReportError("report_publication_failure", "HTML contains an unverified internal anchor")
    figures = re.findall(r"<figure\b.*?</figure>", html, re.IGNORECASE | re.DOTALL)
    if any("<figcaption>" not in figure or "<svg" not in figure for figure in figures):
        raise ReportError("report_publication_failure", "HTML figure caption or image content is missing")
    figure_numbers = [int(value) for value in re.findall(r"<strong>Figure (\d+)\.", html)]
    table_numbers = [int(value) for value in re.findall(r"<h3>Table (\d+)\.", html)]
    if figure_numbers != list(range(1, len(figure_numbers) + 1)):
        raise ReportError("report_publication_failure", "HTML figure numbering is inconsistent")
    if table_numbers != list(range(1, len(table_numbers) + 1)):
        raise ReportError("report_publication_failure", "HTML table numbering is inconsistent")
    table_columns = [
        len(re.findall(r"<th\b", head, re.IGNORECASE))
        for head in re.findall(r"<thead>.*?</thead>", html, re.IGNORECASE | re.DOTALL)
    ]
    if any(count < 1 or count > 12 for count in table_columns):
        raise ReportError("report_publication_failure", "HTML contains an unsupported very-wide table")
    visible_html = re.sub(r"<head\b.*?</head>", " ", html, flags=re.IGNORECASE | re.DOTALL)
    visible_html = re.sub(r"<metadata\b.*?</metadata>", " ", visible_html, flags=re.IGNORECASE | re.DOTALL)
    visible_text = unescape(re.sub(r"<[^>]+>", " ", visible_html))
    if re.search(r"\b(?:TODO|FIXME|TBD)\b", visible_text, re.IGNORECASE):
        raise ReportError("report_publication_failure", "HTML contains unfinished placeholder text")
    visible_element_markup = re.findall(
            r"<(?:td|th|p|li|h[1-6])\b[^>]*>(.*?)</(?:td|th|p|li|h[1-6])>",
            visible_html,
            re.IGNORECASE | re.DOTALL,
        )
    visible_elements = [
        unescape(re.sub(r"<[^>]+>", "", value)).strip()
        for value in visible_element_markup
    ]
    accidental_nulls = [
        raw for raw, value in zip(visible_element_markup, visible_elements)
        if value in {"NaN", "None", "null"}
    ]
    if accidental_nulls:
        raise ReportError(
            "report_publication_failure",
            f"HTML accidentally displays a null-like value: {accidental_nulls[0][:200]}",
        )
    if re.search(r"(?<![\d.])-0(?:\.0+)?(?![\d.])", visible_text):
        raise ReportError("report_publication_failure", "HTML accidentally displays negative zero")
    for stale in (
        r"\b1(?:\.0)?-s analytical crop\b",
        r"\b8(?:\.0)?-s retained (?:interval|window)\b",
    ):
        if re.search(stale, visible_text, re.IGNORECASE):
            raise ReportError("report_publication_failure", "Report contains stale trimming wording")
    if re.search(r"0\.75-s[^.]{0,80}(?:approved )?refresh settling", visible_text, re.IGNORECASE):
        raise ReportError("report_publication_failure", "Filter isolation is confused with refresh settling")

    tex = outputs.get("report.tex", "")
    unsupported = sorted({char for char in tex if ord(char) > 127})
    if unsupported:
        raise ReportError(
            "report_publication_failure",
            f"TeX contains unsupported raw Unicode: U+{ord(unsupported[0]):04X}",
        )
    if "Figure file:" in tex or re.search(r"\\sqrt\{\}\s*\d", tex):
        raise ReportError("report_publication_failure", "TeX contains placeholder or malformed mathematics")
    if any(token in tex.casefold() for token in ("shell-escape", "tlmgr", "miktex packages", "wget ", "curl ")):
        raise ReportError("report_publication_failure", "TeX contains a forbidden runtime directive")
    environments = re.findall(r"\\(begin|end)\{([^}]+)\}", tex)
    stack: list[str] = []
    for operation, environment in environments:
        if operation == "begin":
            stack.append(environment)
        elif not stack or stack.pop() != environment:
            raise ReportError("report_publication_failure", "TeX environments are unbalanced")
    if stack:
        raise ReportError("report_publication_failure", "TeX environments are unbalanced")
    if tex.count(r"\includegraphics[") != len(figure_numbers):
        raise ReportError("report_publication_failure", "TeX figure count differs from HTML")
    if tex.count(r"\begin{longtable}") != len(table_numbers):
        raise ReportError("report_publication_failure", "TeX table count differs from HTML")


def validate_cross_format_semantic_parity(model: dict, outputs: dict[str, str]) -> None:
    """Require each human renderer to project the same canonical model content."""

    # decision links are presentation only: parity is judged on the text.
    html = unlink_html(outputs["report.html"])
    markdown = unlink_markdown(outputs["report.md"])
    tex = outputs["report.tex"]
    presentation = model["presentation"]

    for value in (presentation["title"], presentation["subtitle"]):
        if escape(value) not in html or value not in markdown or tex_escape(value) not in tex:
            raise ReportError("report_semantic_parity_failure", "Front-matter content drifted across formats")

    positions = {"html": [], "markdown": [], "tex": []}
    for section in model["sections"]:
        title = section["title"]
        positions["html"].append(html.index(escape(title)))
        positions["markdown"].append(markdown.index(title))
        positions["tex"].append(tex.index(r"\section{" + tex_escape(title) + "}"))
        for subsection in section.get("subsections", []):
            subtitle = subsection["title"]
            if (
                escape(subtitle) not in html
                or subtitle not in markdown
                or (r"\subsection{" + tex_escape(subtitle) + "}") not in tex
            ):
                raise ReportError("report_semantic_parity_failure", "Subsection content drifted across formats")
    if any(values != sorted(values) for values in positions.values()):
        raise ReportError("report_semantic_parity_failure", "Section order drifted across formats")

    for section in model["sections"]:
        for table in section.get("tables", []):
            number = next(
                item["number"] for item in presentation["table_inventory"]
                if item["table_id"] == table["table_id"]
            )
            if (
                f"Table {number}. {escape(table['title'])}" not in html
                or f"Table {number}. {table['title']}" not in markdown
                or (r"\caption{" + tex_escape(table["title"]) + r"}\\") not in tex
            ):
                raise ReportError("report_semantic_parity_failure", "Table title or order drifted across formats")
            table_html_match = re.search(
                rf'<table[^>]+data-table-id="{re.escape(table["table_id"])}"[^>]*>(.*?)</table>',
                html,
                re.DOTALL,
            )
            if table_html_match is None:
                raise ReportError("report_semantic_parity_failure", "HTML table is missing")
            html_cells = [
                unescape(re.sub(r"<[^>]+>", "", value)).strip()
                for value in re.findall(r"<(?:th|td)\b[^>]*>(.*?)</(?:th|td)>", table_html_match.group(1), re.DOTALL)
            ]
            expected_cells = table["columns"] + (
                [cell for row in table["rows"] for cell in row]
                if table["rows"]
                else ["No result was available for this table."]
            )
            if html_cells != expected_cells:
                first_difference = next(
                    (
                        (index, actual, expected_cells[index] if index < len(expected_cells) else "<missing>")
                        for index, actual in enumerate(html_cells)
                        if index >= len(expected_cells) or actual != expected_cells[index]
                    ),
                    (min(len(html_cells), len(expected_cells)), "<missing>", "<missing>"),
                )
                raise ReportError(
                    "report_semantic_parity_failure",
                    f"HTML table values drifted from the model: {table['table_id']} {first_difference}",
                    details={"actual": html_cells, "expected": expected_cells},
                )
            for row in table["rows"]:
                markdown_row = "| " + " | ".join(
                    markdown_text(value)
                    for value in row
                ) + " |"
                tex_row = " & ".join(
                    tex_table_cell(table["table_id"], column, value)
                    for column, value in zip(table["columns"], row)
                ) + r" \\"
                if markdown_row not in markdown or tex_row not in tex:
                    raise ReportError("report_semantic_parity_failure", "Table row drifted across formats")
            for note in table.get("notes", []):
                if escape(note) not in html or note not in markdown or tex_escape(note) not in tex:
                    raise ReportError("report_semantic_parity_failure", "Table note drifted across formats")

    for figure in presentation["figure_inventory"]:
        title = figure["caption"]["title"]
        text = figure["caption_text"]
        number = figure["number"]
        if (
            f"Figure {number}. {escape(title)}" not in html
            or f"Figure {number}. {title}." not in markdown
            or (r"\caption{" + tex_escape(title) + ". " + tex_escape(text) + "}") not in tex
        ):
            raise ReportError("report_semantic_parity_failure", "Figure caption drifted across formats")

    for equation in presentation["equation_inventory"]:
        if (
            equation.get("mathml", escape(equation["plain"])) not in html
            or equation.get("markdown", equation["plain"]) not in markdown
            or equation["tex"] not in tex
        ):
            raise ReportError("report_semantic_parity_failure", "Equation semantics drifted across formats")

    warning = model["markings"][0]["full_text"] if model.get("markings") else None
    if warning and (warning not in html or warning not in markdown or tex_escape(warning) not in tex):
        raise ReportError("report_semantic_parity_failure", "PIPELINE_TEST warning drifted across formats")


def validate_svg(
    chart: dict,
    svg: str,
    report_policy_id: str = ORDINARY_REPORT_POLICY_ID,
) -> None:
    spec = report_policy(report_policy_id)["svg_policy"]
    publication = spec.get("publication_visualizations") or {}
    primary_ids = {
        item.get("chart_id") for item in (spec.get("primary_figures") or {}).values()
    }
    if chart.get("chart_id") in primary_ids:
        width = spec["width"]
        height = spec.get("primary_height", spec["height"])
        view_box = f"0 0 {width} {height}"
    elif chart.get("chart_id") in set(publication.get("chart_ids") or []):
        dimensions = chart.get("svg_dimensions") or {}
        width = dimensions.get("width")
        height = dimensions.get("height")
        view_box = dimensions.get("view_box")
        if not (
            isinstance(width, int)
            and isinstance(height, int)
            and width == 720
            and 300 <= height <= 900
            and view_box == f"0 0 {width} {height}"
        ):
            raise ReportError(
                "report_publication_failure",
                "Publication SVG dimensions are missing or outside the fixed v7 bounds",
            )
    else:
        width, height, view_box = spec["width"], spec["height"], spec["view_box"]
    opening = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
        f'height="{height}" viewBox="{view_box}"'
    )
    if not svg.startswith(opening):
        raise ReportError("report_publication_failure", "SVG dimensions or viewBox differ from fixed policy")
    security_svg = re.sub(
        r'href=["\']data:image/png;base64,[A-Za-z0-9+/=\s]+["\']',
        'href="embedded-publication-raster"',
        svg,
    )
    security_svg = re.sub(
        r'href=["\']#[A-Za-z0-9_.:-]+["\']',
        'internal-reference="allowed"',
        security_svg,
    )
    security_svg = re.sub(
        r'url\(#[A-Za-z0-9_.:-]+\)', 'internal-paint-reference', security_svg
    ).replace('href="embedded-publication-raster"', 'embedded-raster="allowed"')
    if re.search(r"<\s*script|\son[a-z]+\s*=|foreignObject|\b(?:href|src)\s*=|\bdata:|url\s*\(", security_svg, re.IGNORECASE):
        raise ReportError("report_publication_failure", "SVG contains executable or external-resource content")
    identity = chart.get("chart_identity")
    if not identity or f'data-chart-identity="{identity}"' not in svg:
        raise ReportError("report_publication_failure", "SVG chart identity is missing")
    for datum in chart.get("data", []):
        source_attribute = (
            f'data-source-digest="{escape(datum["source_artifact_digest"], quote=True)}"'
            if datum.get("source_artifact_digest")
            else f'data-source-file="{escape(datum["source_artifact_key"], quote=True)}"'
        )
        if (
            f'data-source-field="{escape(datum["source_field_or_json_pointer"], quote=True)}"' not in svg
            or source_attribute not in svg
        ):
            raise ReportError("report_publication_failure", "SVG datum lacks source traceability metadata")


def validate_marking_placement(model: dict, outputs: dict[str, str]) -> None:
    if not model.get("markings"):
        return
    marking = model["markings"][0]
    full = marking["full_text"]
    compact = marking["compact_text"]
    directive = marking["directive_id"]
    html = outputs.get("report.html", "")
    body = html.split("<body>", 1)[-1].lstrip()
    if (
        html.count('class="mandatory-warning"') != 1
        or html.count('class="section-warning"') != 0
        or html.count('class="print-warning"') != 1
    ):
        raise ReportError("report_publication_failure", "HTML mandatory marking placement is incomplete")
    markdown = outputs.get("report.md", "")
    if not markdown.startswith(full + "\n\n# ") or markdown.count(full) != 1 or compact in markdown[len(full):]:
        raise ReportError("report_publication_failure", "Markdown mandatory marking placement is incomplete")
    tex = outputs.get("report.tex", "")
    lines = tex.splitlines()
    try:
        begin = lines.index(r"\begin{document}")
    except ValueError as exc:
        raise ReportError("report_publication_failure", "TeX document start is missing") from exc
    cover_marker = tex_marking_comment(directive, "cover")
    header_marker = tex_marking_comment(directive, "header")
    expected_markers = {cover_marker, header_marker}
    cover_positions = [index for index, line in enumerate(lines) if line == cover_marker]
    header_positions = [index for index, line in enumerate(lines) if line == header_marker]
    if (
        len(cover_positions) != 1
        or len(header_positions) != 1
        or cover_positions[0] <= begin
        or cover_positions[0] + 1 >= len(lines)
        or lines[cover_positions[0] + 1] != render_tex_marking_cover(marking)
        or header_positions[0] + 1 >= len(lines)
        or lines[header_positions[0] + 1] != render_tex_marking_header(marking)
    ):
        raise ReportError("report_publication_failure", "TeX mandatory marking placement is incomplete")
    actual_markers = {
        line for line in lines if line.startswith(TEX_MARKING_COMMENT_PREFIX)
    }
    if actual_markers != expected_markers or sum(
        line.startswith(TEX_MARKING_COMMENT_PREFIX) for line in lines
    ) != 2:
        raise ReportError("report_publication_failure", "TeX mandatory marking placement is incomplete")
