"""Reading order inside one report section.

By default a section prints its narrative, subsections, paragraphs, tables and figures in
that fixed order. Item 2 of first review needs a few sections in a
different order (the flow diagram at the top of section 5; the six family tables straight
after the Results intro, with the scan tables last). A section may therefore carry
``blocks``: an ordered list of entries naming what to print next. This is presentation
only; it never changes a table, a number or a figure, so no analysis has to be re-run.

Entry forms (each a one-key dict)

* ``{"subsection": i}`` / ``{"paragraph": i}``: the i-th item of the section's own list;
* ``{"table": table_id}`` / ``{"figure": figure_id}``: one named table or figure;
* ``{"subsections": "all"}``, ``{"paragraphs": "all"}``, ``{"tables": "all"}``: every
  item of that kind not already printed;
* ``{"figures": "rest"}``: every figure of the section not already printed.

Anything a section holds that no entry names is printed at the end, so an item can never
disappear silently.
"""

from __future__ import annotations

from .table_layout import is_part_of


def resolve_blocks(section: dict, section_figure_ids: list[str]) -> list[tuple[str, object]]:
    """Return ``[(kind, payload), ...]`` in print order; kinds: subsection, paragraph,
    unavailable, table, figure. ``section_figure_ids`` are this section's figures in
    inventory order."""

    subsections = list(section.get("subsections") or [])
    paragraphs = list(section.get("paragraphs") or [])
    tables = {table["table_id"]: table for table in section.get("tables") or []}
    table_order = [table["table_id"] for table in section.get("tables") or []]
    used_sub: set[int] = set()
    used_par: set[int] = set()
    used_tab: set[str] = set()
    used_fig: set[str] = set()
    out: list[tuple[str, object]] = []
    if section.get("availability") != "available":
        out.append(("unavailable", None))

    def add_sub(index: int) -> None:
        if index not in used_sub and 0 <= index < len(subsections):
            used_sub.add(index)
            out.append(("subsection", subsections[index]))

    def add_par(index: int) -> None:
        if index not in used_par and 0 <= index < len(paragraphs):
            used_par.add(index)
            out.append(("paragraph", paragraphs[index]))

    def add_tab(table_id: str) -> None:
        if table_id in tables and table_id not in used_tab:
            used_tab.add(table_id)
            out.append(("table", tables[table_id]))
            # PM pm446: the parts of a split table print together (eeg/reports/table_layout.py).
            for other in table_order:
                if is_part_of(other, table_id):
                    add_tab(other)

    def add_fig(figure_id: str) -> None:
        if figure_id in section_figure_ids and figure_id not in used_fig:
            used_fig.add(figure_id)
            out.append(("figure", figure_id))

    for entry in section.get("blocks") or []:
        (key, value), = entry.items()
        if key == "subsection":
            add_sub(int(value))
        elif key == "paragraph":
            add_par(int(value))
        elif key == "table":
            add_tab(str(value))
        elif key == "figure":
            add_fig(str(value))
        elif key == "subsections":
            for index in range(len(subsections)):
                add_sub(index)
        elif key == "paragraphs":
            for index in range(len(paragraphs)):
                add_par(index)
        elif key == "tables":
            for table_id in table_order:
                add_tab(table_id)
        elif key == "figures":
            for figure_id in section_figure_ids:
                add_fig(figure_id)
        else:
            raise ValueError(f"unknown section block {key!r}")
    for index in range(len(subsections)):
        add_sub(index)
    for index in range(len(paragraphs)):
        add_par(index)
    for table_id in table_order:
        add_tab(table_id)
    for figure_id in section_figure_ids:
        add_fig(figure_id)
    return out


__all__ = ["resolve_blocks"]
