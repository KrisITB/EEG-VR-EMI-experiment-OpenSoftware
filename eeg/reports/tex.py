"""Deterministic, paper-aware TeX renderer for saved-result reports."""

from __future__ import annotations

from .formatting import report_mode_words
from . import polish
from .contracts import ReportError
from .markings import tex_marking_comment
from .placeholders import split_placeholders
from .section_blocks import resolve_blocks
from .table_layout import content_widths, group_starts, parent_table_id

_TEX = {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "$": r"\$", "&": r"\&", "#": r"\#", "%": r"\%", "_": r"\_", "^": r"\textasciicircum{}", "~": r"\textasciitilde{}"}
_UNICODE = {
    "–": "--", "—": "---", "−": "-", "‑": "-", "“": "``", "”": "''",
    "‘": "`", "’": "'", " ": " ", " ": " ", "·": r"$\cdot$", "•": r"\textbullet{}",
    "●": r"$\bullet$", "→": r"$\rightarrow$", "²": r"\textsuperscript{2}",
    "⁻": r"\textsuperscript{-}", "⁰": r"\textsuperscript{0}", "¹": r"\textsuperscript{1}",
    "³": r"\textsuperscript{3}", "⁴": r"\textsuperscript{4}", "⁵": r"\textsuperscript{5}",
    "⁶": r"\textsuperscript{6}", "⁷": r"\textsuperscript{7}", "⁸": r"\textsuperscript{8}",
    "⁹": r"\textsuperscript{9}", "≥": r"$\geq$", "≤": r"$\leq$", "×": r"$\times$",
    "μ": r"$\mu$", "µ": r"$\mu$", "Δ": r"$\Delta$", "χ": r"$\chi$",
    "ε": r"$\epsilon$", "η": r"$\eta$", "α": r"$\alpha$", "±": r"$\pm$",
}
_LANDSCAPE_TABLES = {
    "primary-contrasts",
    "cluster-map-summary",
    "wilcoxon-summary-fundamental",
    "wilcoxon-summary-second-harmonic",
    "wilcoxon-summary-third-harmonic",
}


def _escape_plain(value: object) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ")
    rendered: list[str] = []
    for char in text:
        token = _UNICODE.get(char, _TEX.get(char, char))
        if ord(char) > 127 and char not in _UNICODE:
            raise ReportError(
                "report_tex_unsupported_unicode",
                f"TeX content contains unsupported Unicode U+{ord(char):04X}",
            )
        if char in {"_", "/"}:
            token += r"\allowbreak{}"
        rendered.append(token)
    return "".join(rendered)


def _escape(value: object) -> str:
    """TeX-escape prose; a labelled placeholder is set bold red."""

    return "".join(
        r"\textcolor{red}{\textbf{" + _escape_plain(segment) + "}}"
        if is_placeholder
        else _escape_plain(segment)
        for is_placeholder, segment in split_placeholders(str(value))
    )


def render_tex_marking_cover(marking: dict) -> str:
    return r"\fbox{\begin{minipage}{0.88\textwidth}\centering\bfseries " + _escape(marking["full_text"]) + r"\end{minipage}}"


def render_tex_marking_header(marking: dict) -> str:
    return r"\fancyhead[C]{\footnotesize\color{red!65!black} " + _escape(marking["compact_text"]) + "}"


def _table_spec(table_id: str, count: int, table: dict | None = None) -> str:
    known = {
        "dataset-summary": [0.28, 0.64],
        "mains-summary": [0.34, 0.58],
        "reproducibility-summary": [0.27, 0.65],
        "key-results": [0.06, 0.13, 0.10, 0.12, 0.16, 0.08, 0.09, 0.16],
        "primary-contrasts": [0.12, 0.09, 0.11, 0.09, 0.11, 0.15, 0.09, 0.08, 0.10, 0.12],
        "wilcoxon-summary-fundamental": [0.10, 0.12, 0.10, 0.15, 0.16, 0.10, 0.09, 0.11],
        "wilcoxon-summary-second-harmonic": [0.10, 0.12, 0.10, 0.15, 0.16, 0.10, 0.09, 0.11],
        "wilcoxon-summary-third-harmonic": [0.10, 0.12, 0.10, 0.15, 0.16, 0.10, 0.09, 0.11],
        "run-qc-summary": [0.10, 0.15, 0.17, 0.13, 0.14, 0.20],
        "map-summary": [0.17, 0.09, 0.12, 0.20, 0.12, 0.12, 0.11],
    }
    table_id = parent_table_id(table_id)  # a split part keeps its parent's rules
    widths = known.get(table_id)
    if widths is None or len(widths) != count:
        widths = (
            content_widths(table["columns"], table.get("rows") or [])
            if polish.CONTENT_COLUMN_WIDTHS and table is not None
            else [1.0 / count] * count
        )
    target_width = 0.86 if table_id in _LANDSCAPE_TABLES else 0.84
    scale = target_width / sum(widths)
    widths = [width * scale for width in widths]
    return "".join(r">{\raggedright\arraybackslash}p{" + f"{width:.3f}" + r"\linewidth}" for width in widths)


#: The confidence-interval columns a "not saved ..." cell is shortened in (found by name, so a
#: split part, whose columns are a subset, finds the same column).
_CI_COLUMNS = frozenset({"95% CI", "95% confidence interval"})


def _table_cell(table_id: str, column: str, value: object) -> str:
    text = str(value)
    if parent_table_id(table_id) == "primary-contrasts" and column in _CI_COLUMNS and text.casefold().startswith("not saved"):
        return "Not saved"
    return _escape(value)


def _render_table(table: dict, number: int) -> list[str]:
    table_id = table["table_id"]
    landscape = parent_table_id(table_id) in _LANDSCAPE_TABLES
    font = r"\footnotesize" if landscape else r"\small"
    lines = [r"\begin{landscape}"] if landscape else []
    header = " & ".join(r"\textbf{" + _escape(value) + "}" for value in table["columns"]) + r" \\"
    lines.extend([font, r"\setlength{\tabcolsep}{3pt}", r"\setlength{\LTleft}{0pt}\setlength{\LTright}{0pt}", r"\begin{longtable}{" + _table_spec(table_id, len(table["columns"]), table) + "}", r"\caption{" + _escape(table["title"]) + r"}\\", r"\toprule", header, r"\midrule", r"\endfirsthead", r"\toprule", header, r"\midrule", r"\endhead"])
    if table["rows"]:
        starts = group_starts(table) if polish.GROUP_RULES else set()
        for position, row in enumerate(table["rows"]):
            if position in starts:
                lines.append(r"\midrule[1.2pt]")
            lines.append(" & ".join(_table_cell(table_id, column, value) for column, value in zip(table["columns"], row)) + " \\\\")
    else:
        lines.append(_escape("No result was available for this table.") + " &" * (len(table["columns"]) - 1) + " \\\\")
    lines.extend([r"\bottomrule", r"\end{longtable}", r"\normalsize"])
    for note in table.get("notes", []):
        lines.append(r"\noindent\footnotesize\textit{Note.} " + _escape(note) + r"\normalsize\par")
    if landscape:
        lines.append(r"\end{landscape}")
    return lines


def render_tex(model: dict, *, pdf_figures: bool = True) -> str:
    presentation = model["presentation"]
    title = presentation["title"]
    figures = {
        item["figure_id"]: item for item in presentation["figure_inventory"]
    }
    marking = model["markings"][0] if model["markings"] else None
    analysis_id = (model.get("analysis_reference") or {}).get("analysis_id", "not recorded")
    report_mode = (model.get("report_finality") or {}).get("mode", "UNRESOLVED")
    lines = [r"\documentclass[11pt,a4paper]{article}", r"\usepackage[T1]{fontenc}", r"\usepackage[utf8]{inputenc}", r"\usepackage[a4paper,left=18mm,right=18mm,top=24mm,bottom=18mm,headheight=16pt,headsep=8mm,footskip=24pt]{geometry}", r"\usepackage{amsmath}", r"\usepackage{graphicx}", r"\usepackage{xcolor}", r"\usepackage{array}", r"\usepackage{booktabs}", r"\usepackage{longtable}", r"\usepackage{pdflscape}", r"\usepackage{fancyhdr}", r"\setlength{\parindent}{0pt}\setlength{\parskip}{0.45em}", r"\pagestyle{fancy}\fancyhf{}", r"\fancyfoot[L]{\footnotesize " + _escape(model["report_id"]) + "}", r"\fancyfoot[C]{\thepage}"]
    if marking:
        lines.extend([tex_marking_comment(marking["directive_id"], "header"), render_tex_marking_header(marking)])
    lines.extend([r"\begin{document}", r"\begin{titlepage}\thispagestyle{empty}\centering\vspace*{0.10\textheight}"])
    if marking:
        lines.extend([tex_marking_comment(marking["directive_id"], "cover"), render_tex_marking_cover(marking), r"\par\vspace{3em}"])
    front = presentation["front_matter"]
    lines.extend([r"{\Huge\bfseries " + _escape(title) + r"\par}", r"\vspace{1.5em}", r"{\Large " + _escape(presentation["subtitle"]) + r"\par}", r"\vspace{1.0em}", r"{\large\bfseries Report: " + _escape(report_mode_words(report_mode)) + r"\par}", r"\vspace{1.0em}", r"{\large Report \texttt{" + _escape(model["report_id"]) + r"}\par}", r"\vspace{0.7em}{\large Analysis \texttt{" + _escape(analysis_id) + r"}\par}", *([r"\vspace{1.2em}\fbox{\begin{minipage}{0.86\textwidth}\textbf{Planned and collected Runs.} " + _escape(front["run_count_banner"]) + r"\end{minipage}}\par"] if front.get("run_count_banner") else []), r"\vfill", r"\begin{minipage}{0.88\textwidth}\textbf{" + _escape(front["question_title"]) + r"}\par " + _escape(front["question"]) + r"\par " + (r"\begin{enumerate}" + "".join(r"\item " + _escape(item) for item in front.get("hypotheses") or []) + r"\end{enumerate}" if front.get("hypotheses") else "") + _escape(front["confirmatory_rule"]) + r"\end{minipage}", r"\end{titlepage}", r"\tableofcontents", r"\clearpage"])

    def append_equations(items: list[dict]) -> None:
        for item in items:
            lines.extend([
                r"\begin{equation}", item["tex"],
                r"\tag*{\text{" + _escape(item["label"]) + r"}}",
                r"\end{equation}",
            ])

    for section in model["sections"]:
        if section["print_break_before"]:
            lines.append(r"\clearpage")
        lines.append(r"\section{" + _escape(section["title"]) + "}")
        if section["narrative"]:
            lines.append(_escape(section["narrative"]))
        append_equations(section.get("equations", []))
        def tex_subsection(subsection: dict) -> None:
            lines.append(r"\subsection{" + _escape(subsection["title"]) + "}")
            for paragraph in subsection.get("paragraphs", []):
                lines.append(_escape(paragraph))
            append_equations(subsection.get("equations", []))

        def tex_table(table: dict) -> None:
            lines.extend(_render_table(table, next(
                item["number"] for item in presentation["table_inventory"]
                if item["table_id"] == table["table_id"]
            )))

        def tex_figure(figure: dict) -> None:
            if pdf_figures:
                lines.extend([r"\begin{figure}[p]\centering", r"\includegraphics[width=\textwidth,height=0.72\textheight,keepaspectratio]{\detokenize{" + figure["relative_pdf_path"] + r"}}", r"\caption{" + _escape(figure["caption"]["title"]) + ". " + _escape(figure["caption_text"]) + "}", r"\end{figure}"])
            else:
                raise ReportError(
                    "report_tex_figure_embedding_required",
                    "Final TeX generation requires report-local PDF figure derivatives",
                )

        section_figures = [
            figure for figure in presentation["figure_inventory"]
            if figure["section_id"] == section["section_id"]
        ]
        if section.get("blocks"):
            by_id = {figure["figure_id"]: figure for figure in section_figures}
            for kind, payload in resolve_blocks(section, [figure["figure_id"] for figure in section_figures]):
                if kind == "subsection":
                    tex_subsection(payload)
                elif kind == "paragraph":
                    lines.append(_escape(payload))
                elif kind == "unavailable":
                    lines.append(r"\textbf{Not available.} No source was available for this section.")
                elif kind == "table":
                    tex_table(payload)
                else:
                    tex_figure(by_id[payload])
            continue
        for subsection in section.get("subsections", []):
            tex_subsection(subsection)
        for paragraph in section.get("paragraphs", []):
            lines.append(_escape(paragraph))
        if section["availability"] != "available":
            lines.append(r"\textbf{Not available.} No source was available for this section.")
        for table in section.get("tables", []):
            tex_table(table)
        for figure in section_figures:
            tex_figure(figure)
    lines.extend([r"\end{document}", ""])
    return "\n".join(lines)
