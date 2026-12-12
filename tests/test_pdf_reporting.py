from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import shutil
import subprocess

import pytest
from pypdf import PdfReader
from reportlab.pdfgen import canvas

from eeg.reports.contracts import ReportError
from eeg.reports.pdf import compile_tex_report, convert_svg_figures, export_html_report


def _one_page_pdf(path: Path) -> None:
    document = canvas.Canvas(str(path))
    document.drawString(72, 720, "compiled report")
    document.save()


def test_svg_figure_conversion_is_valid_and_hash_traced(tmp_path: Path):
    figures = tmp_path / "figures"
    figures.mkdir()
    (figures / "primary.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80">'
        '<rect width="120" height="80" fill="#fff"/>'
        '<circle cx="60" cy="40" r="12" fill="#2563eb"/>'
        "</svg>",
        encoding="utf-8",
    )

    traces = convert_svg_figures(tmp_path)

    assert traces == [
        {
            "figure_id": "primary",
            "source_svg_relative_path": "figures/primary.svg",
            "source_svg_sha256": traces[0]["source_svg_sha256"],
            "pdf_relative_path": "figures_pdf/primary.pdf",
            "pdf_sha256": traces[0]["pdf_sha256"],
        }
    ]
    assert len(traces[0]["source_svg_sha256"]) == 64
    assert len(traces[0]["pdf_sha256"]) == 64
    assert len(PdfReader(tmp_path / "figures_pdf/primary.pdf").pages) == 1


def test_tex_compilation_uses_bounded_argument_array_and_cleans_auxiliary_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "report.tex").write_text(
        "\\documentclass{article}\\begin{document}ok\\end{document}",
        encoding="utf-8",
    )
    calls: list[tuple[list[str], dict]] = []

    monkeypatch.setattr(
        "eeg.reports.pdf.shutil.which",
        lambda name: "C:/MiKTeX/pdflatex.exe" if name == "pdflatex" else None,
    )

    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append((command, kwargs))
        _one_page_pdf(tmp_path / "report.pdf")
        for suffix in ("aux", "log", "toc", "out"):
            (tmp_path / f"report.{suffix}").write_text("temporary", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="pdfTeX 4.23", stderr="")

    monkeypatch.setattr("eeg.reports.pdf.subprocess.run", fake_run)

    result = compile_tex_report(tmp_path, timeout_seconds=17)

    assert len(calls) == 3
    assert calls[0][0] == ["C:/MiKTeX/pdflatex.exe", "--version"]
    assert calls[1][0] == [
        "C:/MiKTeX/pdflatex.exe",
        "-interaction=nonstopmode",
        "-halt-on-error",
        "-file-line-error",
        "-no-shell-escape",
        "report.tex",
    ]
    assert calls[1][1]["cwd"] == tmp_path
    assert calls[1][1]["timeout"] == 17
    assert calls[1][1]["shell"] is False
    assert "-shell-escape" not in calls[1][0]
    assert "-no-shell-escape" in calls[1][0]
    assert result["page_count"] == 1
    assert result["compiler_path"] == "C:/MiKTeX/pdflatex.exe"
    assert result["compiler_capability"] == "pdflatex"
    assert result["compiler_version"] == "4.23"
    assert not any((tmp_path / f"report.{suffix}").exists() for suffix in ("aux", "log", "toc", "out"))


def test_missing_pdf_compiler_fails_with_report_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "report.tex").write_text("source", encoding="utf-8")
    monkeypatch.setattr("eeg.reports.pdf.shutil.which", lambda _: None)
    with pytest.raises(ReportError, match="pdflatex"):
        compile_tex_report(tmp_path)


def test_tex_compilation_rejects_runtime_package_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "report.tex").write_text("source", encoding="utf-8")
    monkeypatch.setattr(
        "eeg.reports.pdf.shutil.which",
        lambda name: "pdflatex" if name == "pdflatex" else None,
    )
    calls = 0

    def fake_run(*_: object, **__: object) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "pdfTeX 4.23"
                if calls == 1
                else "Installing package during compiler execution"
            ),
            stderr="",
        )

    monkeypatch.setattr("eeg.reports.pdf.subprocess.run", fake_run)
    with pytest.raises(ReportError, match="package installation"):
        compile_tex_report(tmp_path)


def test_canonical_html_exports_to_text_bearing_a4_chromium_pdf(tmp_path: Path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    capability = subprocess.run(
        [node, "-e", "require('playwright');process.stdout.write('ok')"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    if capability.returncode != 0:
        pytest.skip("Playwright Chromium is unavailable")
    (tmp_path / "report.html").write_text(
        "<!doctype html><html><head><meta charset='utf-8'><style>"
        "@page{size:A4 portrait;margin:14mm}body{font:11pt Arial}"
        "</style></head><body><h1>Experiment 1 report export check</h1>"
        "<p>This canonical HTML remains selectable text in the PDF.</p>"
        "</body></html>",
        encoding="utf-8",
    )

    result = export_html_report(tmp_path, "report_20260817_999")

    assert result["compiler_capability"] == "playwright_chromium_print_to_pdf"
    assert result["export_policy_id"] == "experiment1_html_chromium_pdf_export.v1"
    assert result["page_count"] == result["text_page_count"] == 1
    assert result["blank_page_count"] == 0
    assert result["page_dimensions_points"] == [[594.96, 841.92]]
    assert (tmp_path / "report.pdf").is_file()
