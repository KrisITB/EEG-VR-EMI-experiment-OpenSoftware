"""D-75: decision references in the results report are IDs only; a decision
index file in the report bundle lists every cited decision (ID and text, no
dates) with a clickable table of contents; a D-74 radio-link recovery appears
as one plain line per Run in the technical trace, never in the scientific
results. Unfilled values carry one of the four D-75 (c) labels, left untouched
by the decision linking.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from eeg.reports import OrdinaryReportConfig, ReportError, generate_ordinary_report


REPO = Path(__file__).resolve().parents[1]
REPORTS = REPO / "eeg" / "reports"
ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
DECISION_ID = re.compile(r"(?<![A-Za-z0-9])D-(\d{2,3})(?!\d)")
# "(D-42, 2026-09-20)", "D-42 (2026-09-20)", "D-36 (human researcher, 2026-09-18"
DATED_REFERENCE = re.compile(
    r"(?<![A-Za-z0-9])D-\d{2,3}(?!\d)\s*(?:,|\()\s*(?:human researcher,\s*)?\d{4}-\d{2}-\d{2}"
)


def _rendered_string_constants() -> dict[str, list[str]]:
    """Every non-docstring string literal in eeg/reports (what can render)."""

    found: dict[str, list[str]] = {}
    for path in sorted(REPORTS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                body = getattr(node, "body", [])
                if (
                    body
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)
                ):
                    docstrings.add(id(body[0].value))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
            ):
                found.setdefault(f"{path.name}:{node.lineno}", []).append(node.value)
    return found


# ---------------------------------------------------------------- registry


@pytest.mark.tier1
def test_registry_is_the_one_source_of_decision_texts_without_dates():
    from eeg.reports.decision_index import load_decision_registry

    registry = load_decision_registry()
    assert {"D-74", "D-75"}.issubset(registry)
    for decision_id, entry in registry.items():
        assert DECISION_ID.fullmatch(decision_id), decision_id
        assert entry["id"] == decision_id
        assert entry["title"].strip()
        assert entry["source"].strip(), f"{decision_id} has no unrendered source"
        rendered = entry["title"] + " " + (entry["text"] or "")
        assert not ISO_DATE.search(rendered), f"{decision_id} renders a date"
        if entry["text"] is None:
            assert entry["text_status"] == "not_recorded"
        else:
            assert entry["text_status"] == "recorded"


@pytest.mark.tier1
def test_every_decision_the_report_code_can_cite_is_in_the_registry():
    from eeg.reports.decision_index import load_decision_registry

    registry = load_decision_registry()
    missing = {
        f"D-{match.group(1)}": location
        for location, values in _rendered_string_constants().items()
        for value in values
        for match in DECISION_ID.finditer(value)
        if f"D-{match.group(1)}" not in registry
    }
    assert not missing, f"cited decision IDs missing from the registry: {missing}"


@pytest.mark.tier1
def test_no_report_string_attaches_a_date_to_a_decision_reference():
    dated = {
        location: value
        for location, values in _rendered_string_constants().items()
        for value in values
        if DATED_REFERENCE.search(value)
    }
    assert not dated, f"dated decision references in rendered strings: {sorted(dated)}"


# ---------------------------------------------------------------- linking


@pytest.mark.tier1
def test_in_text_references_link_to_the_index_and_unlink_exactly():
    from eeg.reports.decision_index import (
        link_html,
        link_markdown,
        unlink_html,
        unlink_markdown,
    )

    text = "the SD rail decides (D-42); see D-44/D-54 and pre-D-42 wording"
    html = link_html(text)
    assert '<a class="decision-ref" href="decision_index.html#d-42">D-42</a>' in html
    assert 'href="decision_index.html#d-44"' in html and 'href="decision_index.html#d-54"' in html
    assert unlink_html(html) == text
    markdown = link_markdown(text)
    assert "[D-42](decision_index.md#d-42)" in markdown
    assert unlink_markdown(markdown) == text
    # Labelled placeholders are never touched.
    marker = "[SET AT FREEZE: the settling duration] and [DETAIL MISSING: cap; source: guide] (D-42)"
    assert unlink_markdown(link_markdown(marker)) == marker
    assert "[SET AT FREEZE: the settling duration]" in link_markdown(marker)


@pytest.mark.tier1
def test_renderers_link_only_when_asked_and_labelled_placeholders_stay():
    from eeg.reports import html as html_renderer
    from eeg.reports import markdown as markdown_renderer

    value = "Rule (D-42). [SET AT FREEZE: the settling duration]"
    plain_html = html_renderer._rich_text(value)
    assert "decision_index.html" not in plain_html
    linked_html = html_renderer._rich_text(value, decision_links=True)
    assert 'href="decision_index.html#d-42"' in linked_html
    assert 'data-unresolved="true">[SET AT FREEZE: the settling duration]</strong>' in linked_html
    assert markdown_renderer._prose(value) == "Rule (D-42). **[SET AT FREEZE: the settling duration]**"
    assert markdown_renderer._prose(value, decision_links=True) == (
        "Rule ([D-42](decision_index.md#d-42)). **[SET AT FREEZE: the settling duration]**"
    )


# ---------------------------------------------------------------- index files


@pytest.mark.tier1
def test_decision_index_lists_cited_ids_with_text_toc_and_no_dates():
    from eeg.reports.decision_index import build_decision_index, load_decision_registry

    registry = load_decision_registry()
    outputs = {
        "report.html": "<p>SD rail decides (D-42); sensitivity D-44/D-54.</p>",
        "report.md": "SD rail decides (D-42).",
        "technical_summary.md": "- Run 7: radio link recovered (D-74).",
    }
    files = build_decision_index(outputs)
    assert set(files) == {"decision_index.html", "decision_index.md"}
    html = files["decision_index.html"]
    markdown = files["decision_index.md"]
    for decision_id in ("D-42", "D-44", "D-54", "D-74", "D-75"):
        anchor = decision_id.lower()
        assert f'id="{anchor}"' in html
        assert f'href="#{anchor}"' in html
        assert f"(#{anchor})" in markdown
        assert f'<a id="{anchor}"></a>' in markdown
        text = registry[decision_id]["text"]
        assert text and text.split()[0] in html and text.split()[0] in markdown
    # Not cited, not listed. (D-36 is now reached through the amendment chain
    # D-42 -> amended by D-78 -> cites D-53 -> cites D-36, so an unrelated,
    # unreachable decision is the example here.)
    assert 'id="d-76"' not in html and "(#d-76)" not in markdown
    assert 'id="d-78"' in html  # D-42 is amended by D-78 and D-81
    assert 'id="d-81"' in html
    assert not ISO_DATE.search(re.sub(r"<[^>]+>", " ", html))
    assert not ISO_DATE.search(markdown)
    # Only in-document links in the index itself.
    assert all(href.startswith("#") for href in re.findall(r'href="([^"]+)"', html))


@pytest.mark.tier1
def test_decision_index_refuses_a_cited_id_missing_from_the_registry():
    from eeg.reports.decision_index import build_decision_index

    with pytest.raises(ReportError) as caught:
        build_decision_index({"report.md": "an unknown rule (D-999)"})
    assert caught.value.code == "report_decision_index_incomplete"
    assert "D-999" in caught.value.message


@pytest.mark.tier1
def test_a_not_recorded_decision_fails_the_index_never_prints_placeholder_text(monkeypatch):
    import eeg.reports.decision_index as decision_index

    registry = dict(decision_index.load_decision_registry())
    registry["D-98"] = {
        "id": "D-98", "title": "Unrecorded test decision", "text": None,
        "text_status": "not_recorded", "source": "test", "amended_by": [],
    }
    monkeypatch.setattr(decision_index, "load_decision_registry", lambda: registry)
    with pytest.raises(ReportError) as caught:
        decision_index.build_decision_index({"report.md": "x (D-98)"})
    assert caught.value.code == "report_decision_text_not_recorded"
    assert "D-98" in caught.value.message


# ---------------------------------------------------------------- validators


@pytest.mark.tier1
def test_generated_text_validator_allows_only_index_links_and_refuses_dates():
    from eeg.reports.validation import validate_generated_text

    ok = '<p>x <a class="decision-ref" href="decision_index.html#d-42">D-42</a></p>'
    validate_generated_text({"report.html": ok})
    with pytest.raises(ReportError, match="non-internal link"):
        validate_generated_text({"report.html": '<p><a href="https://example.org/">x</a></p>'})
    with pytest.raises(ReportError, match="non-internal link"):
        validate_generated_text({"report.html": '<p><a href="decision_index.html#evil">x</a></p>'})
    with pytest.raises(ReportError, match="dated decision reference"):
        validate_generated_text({"report.md": "rule (D-42, 2026-09-20)"})


# ---------------------------------------------------------------- bundle


def _add_run_manifest_refs(analysis: Path, data: Path, refs: dict[int, str]) -> None:
    manifest_path = analysis / "analysis_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dataset_path = data / manifest["experiment_dataset"]["manifest_ref"]
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    for container in (manifest, dataset):
        for row in container["accepted_inputs"]:
            if row["formal_run_number"] in refs:
                row["run_manifest_ref"] = refs[row["formal_run_number"]]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    dataset_path.write_text(json.dumps(dataset), encoding="utf-8")


RECOVERY_BLOCK = {
    "schema_version": "run_radio_link_recoveries.v1",
    "count": 1,
    "contexts": ["physical_main_close_before_sd_close"],
    "outcome": "recovered",
    "recoveries": [
        {
            "context": "physical_main_close_before_sd_close",
            "outcome": "recovered",
            "detected_at": "2026-10-25T10:00:00+00:00",
            "completed_at": "2026-10-25T10:00:07+00:00",
            "burst_count": 1,
            "failure_code": None,
        }
    ],
}


def trace_before_strip(analysis_id: str, data: Path, tmp_path: Path) -> str:
    """The report and appendix text as rendered before the decision IDs are taken out."""

    import eeg.reports.ordinary as ordinary

    captured: list[str] = []
    real = ordinary.strip_model_decision_references

    def keep(model):
        from eeg.reports.html import render_html
        from eeg.reports.markdown import render_markdown

        captured.append(render_markdown(model))
        captured.append(render_html(model, {}))
        return real(model)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ordinary, "strip_model_decision_references", keep)
        ordinary.generate_ordinary_report(analysis_id, OrdinaryReportConfig(data))
    assert len(captured) == 4  # report and appendix, Markdown and HTML each
    return "\n".join(captured)


def _index_ids(root: Path) -> list[str]:
    return re.findall(r'id="(d-\d+)"', (root / "decision_index.html").read_text(encoding="utf-8"))


def test_decision_index_lists_the_same_decisions_as_before_the_report_dropped_its_ids(tmp_path: Path):
    """pm446 takes the IDs out of the report's display text only; the bundle's index must
    list exactly what the unstripped text cites (plus the governing decision and the IDs
    entries refer to), as it did before the polish (stats-review E1)."""

    import eeg.reports.ordinary as ordinary
    from eeg.reports.decision_index import GOVERNING_DECISION, load_decision_registry, _listed_ids
    from tests.test_wave3a_reporting_provenance import seed_ordinary_analysis

    analysis = seed_ordinary_analysis(tmp_path)
    data = tmp_path / "data"
    text = trace_before_strip(analysis.name, data, tmp_path)
    cited = sorted({f"D-{n}" for n in DECISION_ID.findall(text)}, key=lambda d: int(d[2:]))
    expected = [d.lower() for d in _listed_ids(cited, load_decision_registry())]
    result = ordinary.generate_ordinary_report(analysis.name, OrdinaryReportConfig(data))
    listed = _index_ids(Path(result.path))
    assert len(cited) > 8, cited
    assert GOVERNING_DECISION.lower() in listed
    assert sorted(set(expected)) == sorted(set(listed))


def test_ordinary_report_bundle_has_decision_index_and_trace_line(tmp_path: Path, monkeypatch):
    from eeg.research_provenance import RUN_MANIFEST_SCHEMA, ResearchProvenanceStore
    from tests.test_wave3a_reporting_provenance import seed_ordinary_analysis

    analysis = seed_ordinary_analysis(tmp_path)
    # The legacy-shaped manifest below (no schema_version) predates the store's Run
    # manifest schema, so the store's validated read of the accepted index refuses it;
    # since the Main seed writes a real index (second stats-review of #745) this test,
    # which covers only the trace wording, reads the index plainly.
    def plain_index(self, **kwargs):
        assert kwargs == {"trust_unchanged_files": False}  # D-19: the report build is a decision point
        return {**json.loads(self.accepted_path.read_text(encoding="utf-8")), "pair_states": {}}

    monkeypatch.setattr(ResearchProvenanceStore, "accepted_index", plain_index)
    data = tmp_path / "data"
    simple = data / "experiment1" / "main" / "run_007" / "attempt_01"
    (simple / "raw" / "host_events").mkdir(parents=True, exist_ok=True)
    from tests.freeze_record_helpers import merge_into_run_manifest

    # Merged over the seeded Main manifest, so the report's on-file slot re-check
    # still finds the identities the slots were bound from.
    merge_into_run_manifest(simple / "run_manifest.json", {"schema_version": RUN_MANIFEST_SCHEMA})
    (simple / "raw" / "host_events" / "protocol_runtime.json").write_text(
        json.dumps({"radio_link_recoveries": RECOVERY_BLOCK}), encoding="utf-8"
    )
    legacy = data / "experiment1" / "main" / "run_012" / "attempt_01"
    legacy.mkdir(parents=True, exist_ok=True)
    failed = json.loads(json.dumps(RECOVERY_BLOCK))
    failed.update({"count": 1, "outcome": "failed"})
    failed["recoveries"][0].update({"outcome": "failed", "failure_code": "link_not_restored"})
    merge_into_run_manifest(
        legacy / "run_manifest.json", {"radio_link_recoveries": failed}, drop=("schema_version",)
    )
    _add_run_manifest_refs(
        analysis,
        data,
        {
            7: "experiment1/main/run_007/attempt_01/run_manifest.json",
            12: "experiment1/main/run_012/attempt_01/run_manifest.json",
        },
    )

    result = generate_ordinary_report(analysis.name, OrdinaryReportConfig(data))
    root = Path(result.path)
    names = {path.name for path in root.iterdir()}
    assert {"decision_index.html", "decision_index.md"}.issubset(names)
    manifest = json.loads((root / "report_manifest.json").read_text(encoding="utf-8"))
    roles = {item["role"] for item in manifest["output_files"]}
    assert {"decision_index_html", "decision_index_markdown"}.issubset(roles)

    report_html = (root / "report.html").read_text(encoding="utf-8")
    report_md = (root / "report.md").read_text(encoding="utf-8")
    report_tex = (root / "report.tex").read_text(encoding="utf-8")
    index_html = (root / "decision_index.html").read_text(encoding="utf-8")
    for content in (report_html, report_md, report_tex):
        assert not DATED_REFERENCE.search(content)
    # PM pm446: the report prints no decision reference and offers no index link (the link
    # resolved to an artifact role that does not exist); the index stays in the bundle.
    for content in (report_html, report_md, report_tex):
        assert "decision_index" not in content
        assert not re.search(r"(?<![A-Za-z0-9])D-\d{2,3}(?!\d)", re.sub(r"<[^>]+>", " ", content))
    assert 'id="d-75"' in index_html
    # The index still lists every decision the report's text cites before the IDs are
    # taken out of the display (stats-review of the pm446 polish, E1).
    listed = set(re.findall(r'id="(d-\d+)"', index_html))
    cited = {f"d-{n}" for n in DECISION_ID.findall(trace_before_strip(analysis.name, data, tmp_path))}
    assert cited, "the unstripped report text cites no decision"
    for anchor in sorted(cited):
        assert anchor in listed, f"{anchor} is cited in the report text but has no index entry"

    trace = (root / "technical_summary.md").read_text(encoding="utf-8")
    lines = [line for line in trace.splitlines() if "radio link" in line.lower() and "run_0" in line]
    assert len(lines) == 2
    assert any("run_007" in line and "recovered" in line for line in lines)
    assert any("run_012" in line and "failed" in line for line in lines)
    # Never in the scientific results.
    for content in (report_html, report_md, report_tex):
        assert "radio link" not in content.lower()
        assert "radio-link" not in content.lower()
    summary = json.loads((root / "report_summary.v4.json").read_text(encoding="utf-8"))
    assert [row["run_id"] for row in summary["radio_link_recoveries"]["runs"]] == [
        "run_007", "run_012",
    ]


def test_trace_without_recoveries_says_none(tmp_path: Path):
    from tests.test_wave3a_reporting_provenance import seed_ordinary_analysis

    analysis = seed_ordinary_analysis(tmp_path)
    result = generate_ordinary_report(analysis.name, OrdinaryReportConfig(tmp_path / "data"))
    trace = (Path(result.path) / "technical_summary.md").read_text(encoding="utf-8")
    assert "No radio-link recovery (D-74) is recorded" in trace
