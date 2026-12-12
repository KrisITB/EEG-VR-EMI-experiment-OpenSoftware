"""The freeze record as a short A4 PDF, readable without the software.

Drawn with reportlab, already pinned in ``requirements-pdf.lock.txt`` and used by
``eeg.reports.pdf``. The report's own PDF path (``eeg.reports.pdf.export_html_document``) is
not reused: it prints a whole saved report through a headless browser, which a 3-page table
of recorded values does not need.

pm666 item 3: the freeze record's ``preregistration_digest`` (and its reason) is the project's
internal working copy, not part of the registration, so it is never printed here; the attached
JSON copies stay exact byte copies and still hold it.
"""

from __future__ import annotations

from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from eeg.contracts.report_authority import freeze_citation
from eeg.extraction.report_authority import SETTLING_RULE_TEXT
from eeg.investigator_validation import THRESHOLD_MEANINGS
from eeg.operational_qc.thresholds import (
    DISPLAY_RATE_LIMIT_COMPARISON,
    DISPLAY_RATE_LIMIT_UNIT,
    THRESHOLD_TABLE,
)

from .collect import FreezeExport

_COMPARISON = {"ge": "at least", "le": "at most"}
_DISPLAY_LIMIT_LABEL = (
    "Largest permitted departure of the headset's measured display rate from its declared rate"
)
_HARDWARE_LABELS = (
    ("board_id", "EEG board (port at the freeze)"),
    ("firmware", "EEG board firmware"),
    ("dongle_usb_serial", "EEG USB dongle serial"),
    ("dongle_firmware", "EEG USB dongle firmware"),
    ("quest_serial", "Headset serial"),
    ("quest_build", "Headset system build"),
    ("quest_browser_version", "Headset browser version"),
)


def _styles():
    sheet = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=sheet["BodyText"], fontSize=9, leading=11.5)
    return {
        "title": ParagraphStyle("title", parent=sheet["Title"], fontSize=16, leading=20),
        "h": ParagraphStyle("h", parent=sheet["Heading2"], fontSize=11.5, leading=14, spaceBefore=8, spaceAfter=3),
        "body": body,
        "cell": ParagraphStyle("cell", parent=body, fontSize=8.5, leading=10.5),
        "mono": ParagraphStyle("mono", parent=body, fontName="Courier", fontSize=7.5, leading=9.5),
    }


def _value(value) -> str:
    if value is None:
        return "not recorded"
    if isinstance(value, float):
        return repr(value)
    return str(value)


class _Builder:
    def __init__(self) -> None:
        self.s = _styles()
        self.story: list = []

    def heading(self, text: str) -> None:
        self.story.append(Paragraph(escape(text), self.s["h"]))

    def para(self, text: str) -> None:
        self.story.append(Paragraph(escape(text), self.s["body"]))

    def table(self, rows: list[tuple], *, header: tuple | None = None, widths=None, mono_cols=(1,)) -> None:
        data = []
        if header:
            data.append([Paragraph(f"<b>{escape(h)}</b>", self.s["cell"]) for h in header])
        for row in rows:
            data.append([
                Paragraph(escape(_value(cell)), self.s["mono"] if index in mono_cols else self.s["cell"])
                for index, cell in enumerate(row)
            ])
        widths = widths or [58 * mm, 117 * mm]
        table = Table(data, colWidths=widths, hAlign="LEFT")
        style = [
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ]
        if header:
            style.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8e8e8")))
        table.setStyle(TableStyle(style))
        self.story.append(table)
        self.story.append(Spacer(1, 2 * mm))


def build_pdf(export: FreezeExport) -> bytes:
    refs = export.refs
    digest = refs["freeze_record_digest"]
    b = _Builder()
    b.story.append(Paragraph("Experiment 1: the preregistration freeze record", b.s["title"]))

    b.heading("1. What this is")
    b.para(
        "This document prints the study's saved freeze record: the values the software recorded, "
        "once and for good, when Freeze for Main was pressed. Nothing here was typed for this "
        "document; every value is copied from the records on disk listed in section 9, and those "
        "files are attached alongside it as exact copies with a SHA256SUMS list. The attached "
        "JSON files hold internal fields beyond those printed here."
    )
    b.table([
        ("Frozen at (UTC, set by the server)", refs.get("frozen_at")),
        ("Study phase when exported", export.study_phase),
        ("Freeze record digest", digest),
        ("As cited by the results report (Appendix C)", freeze_citation(digest)),
    ])
    b.para(
        "Every bound line of a Main results report's provenance appendix ends with the citation "
        "above; the two must match."
    )

    b.heading("2. Software and release")
    b.table([
        ("Release version", refs.get("release_version")),
        ("Software commit", refs.get("software_head")),
        ("Runtime fingerprint", refs.get("runtime_fingerprint")),
        ("Dependency lock digest", refs.get("dependency_lock_digest")),
        ("Sequence allocation identity", refs.get("frozen_allocation_identity")),
    ])

    b.heading("3. Devices")
    hardware = refs.get("hardware_identities") or {}
    b.table([(label, hardware.get(key)) for key, label in _HARDWARE_LABELS])

    b.heading("4. The sixteen quality limits")
    b.para(
        "From the signed quality-limits record (section 9). Rows 1-15 are the limits the "
        "record holds; row 16 is the display-rate limit the same record carries."
    )
    thresholds = export.quality_limits.get("thresholds") or {}
    rows = []
    for number, (key, entry) in enumerate(THRESHOLD_TABLE.items(), start=1):
        rows.append((
            str(number), THRESHOLD_MEANINGS.get(key, key),
            _COMPARISON.get(entry["comparison"], entry["comparison"]),
            _value(thresholds.get(key)), entry["unit"],
        ))
    rows.append(("16", _DISPLAY_LIMIT_LABEL, _COMPARISON.get(DISPLAY_RATE_LIMIT_COMPARISON, DISPLAY_RATE_LIMIT_COMPARISON),
                 _value(export.display_rate_limit), DISPLAY_RATE_LIMIT_UNIT))
    b.table(
        rows, header=("#", "Limit", "Rule", "Value", "Unit"),
        widths=[8 * mm, 100 * mm, 17 * mm, 30 * mm, 20 * mm], mono_cols=(3,),
    )

    b.heading("5. Declared display rates")
    declared = export.declared
    b.table(
        [(f"{nominal} Hz", _value(float(rate))) for nominal, rate in sorted(declared.rates_hz.items())]
        + [
            ("Refusal limit (Hz)", _value(float(declared.refusal_limit_hz))),
            ("Record status", declared.status),
            ("Record identity", declared.record_id),
            ("Record digest", declared.record_digest),
        ],
        header=("Condition", "Declared rate (Hz)"),
    )

    b.heading("6. Contact (impedance) policy")
    method, phantom = export.method, export.phantom
    b.table([
        ("Impedance measurement method", method.get("method_id")),
        ("Method record digest", method.get("digest")),
        ("Phantom contact policy", phantom.get("policy_id")),
        ("Policy record digest", phantom.get("digest")),
        ("Largest contact impedance before a Run (kOhm)", _value(export.contact_limits_kohm.get("pre"))),
        ("Largest contact impedance after a Run (kOhm)", _value(export.contact_limits_kohm.get("post"))),
    ])

    b.heading("7. Settling")
    settling = export.settling
    b.table([
        ("Settling rule", SETTLING_RULE_TEXT),
        ("Approved settling value (s)", _value(settling.get("approved_value_s"))),
        ("Source of the value", settling.get("source")),
    ])

    b.heading("8. Signature")
    signature = export.signature
    b.table([
        ("Signed by (as recorded)", signature.get("name")),
        ("Signed at (as recorded)", signature.get("at")),
        ("Signature identity", signature.get("signature_id")),
        ("Signature scope", signature.get("signature_scope")),
        ("Technical-validation approval it signed", refs.get("technical_validation_approval_record")),
    ])

    b.heading("9. Every digest")
    archives = refs.get("source_archive_digests") or {}
    impedance = refs.get("impedance_contact") or {}
    rates = refs.get("declared_display_rates") or {}
    thresholds_ref = str(refs.get("frozen_technical_thresholds") or "")
    path, _, limits_digest = thresholds_ref.rpartition("@")
    b.table([
        ("Freeze record", digest),
        ("Runtime fingerprint", refs.get("runtime_fingerprint")),
        ("Dependency lock", refs.get("dependency_lock_digest")),
        *((f"Source archive: {stage}", archives.get(stage)) for stage in archives),
        (f"Quality-limits record ({path})", limits_digest),
        ("Declared display-rate record", rates.get("record_digest")),
        ("Impedance method record", impedance.get("method_digest")),
        ("Phantom contact policy record", impedance.get("phantom_digest")),
    ])
    b.para(
        "Three attached copies, the current study state, its journal and the protocol signature "
        "store, show the state at the time of export; no freeze digest covers them. The signature "
        "store holds the whole approval and signature history."
    )
    policies = refs.get("policy_and_schema_identities") or []
    if policies:
        b.para("Policy and schema identities recorded at the freeze:")
        b.table([(str(number), item) for number, item in enumerate(policies, start=1)],
                widths=[10 * mm, 165 * mm])

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=17 * mm, rightMargin=17 * mm, topMargin=15 * mm, bottomMargin=15 * mm,
        title="Experiment 1 freeze record", author="", subject=digest, invariant=1,
    )

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.drawString(17 * mm, 8 * mm, f"Freeze record {digest}")
        canvas.drawRightString(A4[0] - 17 * mm, 8 * mm, f"Page {document.page}")
        canvas.restoreState()

    doc.build(b.story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()
