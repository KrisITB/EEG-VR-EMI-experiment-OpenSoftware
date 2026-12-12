"""Report polish of PM pm446 (the human researcher's display requests, 2026-12-06).

Presentation only: no number, test, decision, threshold or method changes, and nothing here
reads analysis data. Each switch turns one display change on.

Not every pm446 change has a switch. These happen regardless:

* Item 1, the decision IDs are taken out of the report and appendix display text
  (``eeg/reports/ordinary.py``, ``strip_model_decision_references``); the decision index in
  the bundle still lists every decision the unstripped text cites.
* Item 1, the appendix letters in three sentences (the card row-loss limitation note and the
  appendices overview: "three appendices", B Glossary, C Data accounting) are edited text in
  ``report_text.py`` and ``scientific_report.py``, not switched.

The byte-identity test (``tests/test_pcount_decision_floor_and_report.py``,
``_without_pm446``) turns every switch off and restores those three sentences by hand, and
then shows the former pinned model renders unchanged. It renders the models directly, so the
ID strip (applied only in the ordinary report pipeline) is outside that test; it is covered by
``tests/test_report_no_decision_references.py`` and ``tests/test_d75_decision_index.py``.
"""

from __future__ import annotations

#: Item 1: the appendix has no decision-index section (Appendix B); the glossary and the
#: data-accounting appendix become B and C. The decision index stays in the report bundle.
APPENDIX_WITHOUT_DECISION_INDEX: bool = True

#: Item 3: tables wider than nine columns are split into parts that repeat the key columns;
#: a column with the same long text on every row moves into a note (eeg/reports/table_layout.py).
SPLIT_WIDE_TABLES: bool = True

#: Item 3: TeX column widths follow the content instead of equal shares.
CONTENT_COLUMN_WIDTHS: bool = True

#: Item 4: a heavier rule above the first row of each new family or region.
GROUP_RULES: bool = True

#: Item 9: the methods text counts the families as four confirmatory and two exploratory.
FAMILY_COUNT_WORDING: bool = True

#: Item 5: the live stream before the SD card -- in figure pairs and in table rows that differ
#: only in the recording.
LIVE_BEFORE_SD: bool = True

#: Item 2: formulas written in ASCII inside the text are said in words (the formulas themselves
#: are the rendered equations in Appendix A).
FORMULAS_IN_WORDS: bool = True

#: Item 6: the Run-by-Run spectra draw one column per saved Run, not 24 slots.
RUN_AXIS_FROM_SAVED_RUNS: bool = True

#: Item 7: below three Runs a leave-one-Run-out figure is a plain "needs at least 3 Runs" panel.
LEAVE_ONE_OUT_MINIMUM_PANEL: bool = True

#: Item 8: the mains-frequency figure's caption is in plain words.
PLAIN_MAINS_CAPTION: bool = True

__all__ = [
    "FORMULAS_IN_WORDS",
    "LEAVE_ONE_OUT_MINIMUM_PANEL",
    "PLAIN_MAINS_CAPTION",
    "RUN_AXIS_FROM_SAVED_RUNS",
    "LIVE_BEFORE_SD",
    "FAMILY_COUNT_WORDING",
    "APPENDIX_WITHOUT_DECISION_INDEX",
    "CONTENT_COLUMN_WIDTHS",
    "GROUP_RULES",
    "SPLIT_WIDE_TABLES",
]
