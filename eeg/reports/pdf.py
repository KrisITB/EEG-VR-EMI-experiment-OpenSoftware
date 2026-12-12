"""PDF export helpers for ordinary saved-result reports."""

from __future__ import annotations

import importlib.metadata
import re
import shutil
import subprocess
import warnings
import json
import os
from pathlib import Path

from eeg.contracts.canonical_json import file_sha256_hex

from .contracts import ReportError
from .contracts import PDF_EXPORT_POLICY_ID


_AUXILIARY_SUFFIXES = ("aux", "log", "toc", "out", "fls", "fdb_latexmk", "synctex.gz")
_TEX_COMPILER_ORDER = ("latexmk", "pdflatex", "lualatex", "xelatex", "tectonic")


def _valid_pdf(path: Path) -> int:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ReportError(
            "report_pdf_tooling_unavailable",
            "Optional pypdf dependency is not installed",
        ) from exc
    try:
        reader = PdfReader(path)
        if reader.is_encrypted or not reader.pages:
            raise ValueError("PDF is encrypted or has no pages")
        return len(reader.pages)
    except Exception as exc:
        raise ReportError(
            "report_pdf_invalid", f"Generated PDF is unreadable: {exc}"
        ) from exc


def inspect_pdf(path: str | Path) -> dict:
    """Validate an A4 text PDF and return deterministic QA measurements."""

    path = Path(path)
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ReportError(
            "report_pdf_tooling_unavailable", "Optional pypdf dependency is not installed"
        ) from exc
    try:
        reader = PdfReader(path)
        if reader.is_encrypted or not reader.pages:
            raise ValueError("PDF is encrypted or has no pages")
        dimensions = []
        text_page_count = 0
        blank_page_count = 0
        for page in reader.pages:
            width = round(float(page.mediabox.width), 2)
            height = round(float(page.mediabox.height), 2)
            dimensions.append([width, height])
            text_value = (page.extract_text() or "").strip()
            if text_value:
                text_page_count += 1
            if len(text_value) < 20:
                blank_page_count += 1
        if any(abs(width - 595.28) > 1.0 or abs(height - 841.89) > 1.0 for width, height in dimensions):
            raise ValueError("one or more pages are not A4 portrait")
        if text_page_count != len(reader.pages) or blank_page_count:
            raise ValueError("PDF contains a blank or text-inaccessible page")
        return {
            "page_count": len(reader.pages),
            "page_dimensions_points": dimensions,
            "text_page_count": text_page_count,
            "blank_page_count": blank_page_count,
        }
    except ReportError:
        raise
    except Exception as exc:
        raise ReportError("report_pdf_invalid", f"Generated PDF failed QA: {exc}") from exc


def append_appendix_pages(report_pdf: str | Path, appendix_pdf: str | Path, compiler: dict) -> dict:
    """pm574 A1: the appendices in the same PDF as the report.

    The appendix document's pages are appended after the report's own, and the compiler record's
    page measurements, digest and size are re-read from the combined file with :func:`inspect_pdf`
    (the same QA as a single export). ``report_appendix.pdf`` is left as it is. Presentation only:
    no text is changed, only pages are joined.
    """

    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError as exc:
        raise ReportError("report_pdf_tooling_unavailable", "Optional pypdf dependency is not installed") from exc
    report_pdf, appendix_pdf = Path(report_pdf), Path(appendix_pdf)
    writer = PdfWriter()
    for source in (report_pdf, appendix_pdf):
        for page in PdfReader(source).pages:
            writer.add_page(page)
    combined = report_pdf.with_name(report_pdf.name + ".combined")
    with combined.open("wb") as handle:
        writer.write(handle)
    combined.replace(report_pdf)
    return {
        **compiler,
        **inspect_pdf(report_pdf),
        "pdf_sha256": file_sha256_hex(report_pdf),
        "pdf_bytes": report_pdf.stat().st_size,
    }


def validate_pdf_semantic_parity(path: str | Path, model: dict, diagnostics: dict) -> None:
    """Confirm that the official PDF retains canonical report headings and summaries."""

    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ReportError("report_pdf_tooling_unavailable", "Optional pypdf dependency is not installed") from exc
    reader = PdfReader(Path(path))
    text = re.sub(
        r"\s+", " ", " ".join((page.extract_text() or "") for page in reader.pages)
    ).strip()
    normalized_text = re.sub(r"[^a-z0-9]+", "", text.casefold())
    required = [
        model["presentation"]["title"],
        *[section["title"] for section in model["sections"]],
        *[item["title"] for item in model["presentation"]["table_inventory"]],
        *[item["caption"]["title"] for item in model["presentation"]["figure_inventory"]],
    ]
    for section in model["sections"]:
        if section["section_id"] == "interpretation-limitations":
            required.extend(
                paragraph for paragraph in section.get("paragraphs", [])
                if paragraph.startswith("Primary conclusion:")
            )
    if model.get("markings"):
        required.append(model["markings"][0]["compact_text"])
    missing = [
        value for value in required
        if re.sub(r"[^a-z0-9]+", "", value.casefold()) not in normalized_text
    ]
    if missing:
        raise ReportError(
            "report_pdf_semantic_parity_failure",
            f"Official PDF is missing canonical text: {missing[0]}",
            details={
                "expected_normalized": re.sub(r"[^a-z0-9]+", "", missing[0].casefold()),
                "extracted_prefix_normalized": normalized_text[:400],
            },
        )
    expected_figures = len(model["presentation"]["figure_inventory"])
    expected_tables = len(model["presentation"]["table_inventory"])
    if (
        diagnostics.get("figureCount") != expected_figures
        or diagnostics.get("tableCount") != expected_tables
    ):
        raise ReportError("report_pdf_semantic_parity_failure", "PDF source DOM count differs from the report model")


def export_html_document(
    report_root: str | Path,
    document_id: str,
    *,
    html_name: str = "report.html",
    pdf_name: str = "report.pdf",
    timeout_seconds: int = 120,
) -> dict:
    """Print one canonical self-contained HTML document to an A4 PDF."""

    root = Path(report_root).resolve(strict=True)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", document_id):
        raise ReportError("report_pdf_export_failure", "Document ID is not filename-safe")
    if Path(html_name).name != html_name or Path(pdf_name).name != pdf_name:
        raise ReportError("report_pdf_export_failure", "HTML/PDF names must be plain filenames")
    html_path = root / html_name
    pdf_path = root / pdf_name
    script = Path(__file__).with_name("html_to_pdf.js").resolve(strict=True)
    node = shutil.which("node")
    if not node:
        raise ReportError("report_pdf_tooling_unavailable", "Node.js was not found on PATH")
    if not html_path.is_file():
        raise ReportError("report_pdf_export_failure", "Canonical report.html is missing")
    environment = os.environ.copy()
    environment["TZ"] = "UTC"
    environment["CHROME_LOG_FILE"] = os.devnull
    browser_debug_log = root / "debug.log"
    if browser_debug_log.exists():
        raise ReportError("report_pdf_export_failure", "Report staging already contains debug.log")
    try:
        completed = subprocess.run(
            [node, str(script), str(html_path), str(pdf_path), document_id],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            shell=False,
            env=environment,
        )
    except subprocess.TimeoutExpired as exc:
        raise ReportError("report_pdf_export_failure", "Chromium PDF export timed out") from exc
    finally:
        if browser_debug_log.is_file():
            browser_debug_log.unlink()
    if completed.returncode != 0:
        raise ReportError(
            "report_pdf_export_failure",
            f"Chromium PDF export failed: {(completed.stderr or completed.stdout)[-2000:]}",
        )
    try:
        capability = json.loads(completed.stdout)
    except Exception as exc:
        raise ReportError("report_pdf_export_failure", "Chromium export identity was unreadable") from exc
    qa = inspect_pdf(pdf_path)
    diagnostics = capability.get("diagnostics") or {}
    if diagnostics.get("scrollWidth", 0) > diagnostics.get("clientWidth", 0) + 2:
        raise ReportError("report_pdf_layout_failure", "Canonical HTML has horizontal print overflow")
    return {
        "compiler_path": node,
        "compiler_capability": "playwright_chromium_print_to_pdf",
        "compiler_identity": f"Chromium {capability['chromiumVersion']} via Playwright {capability['playwrightVersion']}",
        "compiler_version": capability["chromiumVersion"],
        "distribution": "Playwright Chromium",
        "distribution_version": capability["playwrightVersion"],
        "passes": 1,
        "timeout_seconds_per_pass": timeout_seconds,
        "shell_escape_used": False,
        "network_package_install_used": False,
        **qa,
        "pdf_sha256": file_sha256_hex(pdf_path),
        "pdf_bytes": pdf_path.stat().st_size,
        "export_policy_id": PDF_EXPORT_POLICY_ID,
        "html_layout_diagnostics": diagnostics,
    }


def export_html_report(report_root: str | Path, report_id: str, *, timeout_seconds: int = 120) -> dict:
    """Print canonical report.html to report.pdf with Playwright Chromium."""

    return export_html_document(
        report_root, report_id, timeout_seconds=timeout_seconds
    )


def browser_converter_versions(compiler: dict) -> dict[str, str]:
    return {
        "node": compiler["compiler_identity"].split(" via ", 1)[0],
        "playwright": compiler["distribution_version"],
        "chromium": compiler["compiler_version"],
        "pypdf": importlib.metadata.version("pypdf"),
    }


def convert_svg_figures(
    report_root: str | Path,
    *,
    source_directory: str = "figures",
    destination_directory: str = "figures_pdf",
    allow_existing_destination: bool = False,
    skip_existing_pdfs: bool = False,
) -> list[dict]:
    """Convert the report's generated SVG figures to validated one-page PDFs."""

    try:
        from reportlab.graphics import renderPDF
        from svglib.svglib import svg2rlg
    except ImportError as exc:
        raise ReportError(
            "report_pdf_tooling_unavailable",
            "Optional SVG-to-PDF dependencies are not installed",
        ) from exc
    root = Path(report_root).resolve(strict=True)
    if Path(source_directory).name != source_directory or Path(destination_directory).name != destination_directory:
        raise ReportError("report_pdf_conversion_failure", "Figure directories must be plain names")
    figures = root / source_directory
    if not figures.is_dir():
        raise ReportError("report_pdf_conversion_failure", "Report figure directory is missing")
    sources = sorted(figures.glob("*.svg"), key=lambda path: path.name)
    if not sources:
        raise ReportError("report_pdf_conversion_failure", "Report has no SVG figures to convert")
    destination = root / destination_directory
    destination.mkdir(exist_ok=allow_existing_destination)
    traces: list[dict] = []
    for source in sources:
        if source.is_symlink() or source.resolve(strict=True).parent != figures.resolve(strict=True):
            raise ReportError("report_pdf_conversion_failure", "SVG figure path escapes the report figure directory")
        output = destination / f"{source.stem}.pdf"
        if skip_existing_pdfs and output.is_file():
            if _valid_pdf(output) != 1:
                raise ReportError(
                    "report_pdf_conversion_failure",
                    f"Existing figure PDF is invalid for {source.name}",
                )
            traces.append(
                {
                    "figure_id": source.stem,
                    "source_svg_relative_path": f"{source_directory}/{source.name}",
                    "source_svg_sha256": file_sha256_hex(source),
                    "pdf_relative_path": f"{destination_directory}/{output.name}",
                    "pdf_sha256": file_sha256_hex(output),
                }
            )
            continue
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                drawing = svg2rlg(str(source))
                if drawing is None or float(drawing.width or 0) <= 0 or float(drawing.height or 0) <= 0:
                    raise ValueError("converter returned no positive-size drawing")
                renderPDF.drawToFile(drawing, str(output))
            if caught:
                detail = "; ".join(str(item.message) for item in caught)
                raise ValueError(f"converter warning: {detail}")
            if _valid_pdf(output) != 1:
                raise ValueError("converted figure PDF is not one page")
        except ReportError:
            raise
        except Exception as exc:
            raise ReportError(
                "report_pdf_conversion_failure",
                f"SVG-to-PDF conversion failed for {source.name}: {exc}",
            ) from exc
        traces.append(
            {
                "figure_id": source.stem,
                "source_svg_relative_path": f"{source_directory}/{source.name}",
                "source_svg_sha256": file_sha256_hex(source),
                "pdf_relative_path": f"{destination_directory}/{output.name}",
                "pdf_sha256": file_sha256_hex(output),
            }
        )
    return traces


def compile_tex_report(
    report_root: str | Path, *, timeout_seconds: int = 90
) -> dict:
    """Compile ``report.tex`` twice without shell escape and validate the PDF."""

    root = Path(report_root).resolve(strict=True)
    tex = root / "report.tex"
    if not tex.is_file():
        raise ReportError("report_pdf_compilation_failure", "report.tex is missing")
    compiler_name = next(
        (name for name in _TEX_COMPILER_ORDER if shutil.which(name)), None
    )
    compiler = shutil.which(compiler_name) if compiler_name else None
    if not compiler or not compiler_name:
        raise ReportError(
            "report_pdf_compilation_failure",
            "No supported TeX compiler was found on PATH (latexmk, pdflatex, lualatex, xelatex, tectonic)",
        )
    if compiler_name == "latexmk":
        command = [compiler, "-pdf", "-interaction=nonstopmode", "-halt-on-error", "-file-line-error", "-no-shell-escape", "report.tex"]
    elif compiler_name == "tectonic":
        command = [compiler, "--only-cached", "--keep-logs", "report.tex"]
    else:
        command = [
            compiler,
            "-interaction=nonstopmode",
            "-halt-on-error",
            "-file-line-error",
            "-no-shell-escape",
            "report.tex",
        ]
    outputs: list[str] = []
    try:
        try:
            version_result = subprocess.run(
                [compiler, "-v" if compiler_name == "latexmk" else "--version"],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=min(timeout_seconds, 30),
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ReportError(
                "report_pdf_compilation_failure", f"{compiler_name} version query timed out"
            ) from exc
        version_text = "\n".join(
            part for part in (version_result.stdout, version_result.stderr) if part
        )
        version_line = next(
            (line.strip() for line in version_text.splitlines() if line.strip()),
            f"{compiler_name} identity unavailable",
        )
        version_match = re.search(
            r"^(\S+)\s+(\S+)(?:\s+\((\S+)(?:\s+([^)]+))?\))?",
            version_line,
        )
        for pass_number in (1, 2):
            try:
                completed = subprocess.run(
                    command,
                    cwd=root,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    check=False,
                    shell=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise ReportError(
                    "report_pdf_compilation_failure",
                    f"{compiler_name} pass {pass_number} exceeded {timeout_seconds} seconds",
                ) from exc
            combined = "\n".join(part for part in (completed.stdout, completed.stderr) if part)
            outputs.append(combined)
            lowered = combined.casefold()
            if any(
                marker in lowered
                for marker in (
                    "installing package",
                    "package will be installed",
                    "downloading package",
                )
            ):
                raise ReportError(
                    "report_pdf_package_install_detected",
                    "TeX attempted a package installation during report rendering",
                )
            if completed.returncode != 0:
                tail = combined[-2000:].replace("\x00", "")
                raise ReportError(
                    "report_pdf_compilation_failure",
                    f"{compiler_name} pass {pass_number} failed with exit {completed.returncode}: {tail}",
                )
        pdf = root / "report.pdf"
        if not pdf.is_file():
            raise ReportError("report_pdf_compilation_failure", f"{compiler_name} did not create report.pdf")
        page_count = _valid_pdf(pdf)
        compiler_output = "\n".join(outputs)
        return {
            "compiler_path": compiler,
            "compiler_capability": compiler_name,
            "compiler_identity": version_line,
            "compiler_version": version_match.group(2) if version_match else "not_recorded",
            "distribution": (
                version_match.group(3)
                if version_match and version_match.group(3)
                else "not_recorded"
            ),
            "distribution_version": (
                version_match.group(4)
                if version_match and version_match.group(4)
                else "not_recorded"
            ),
            "passes": 2,
            "timeout_seconds_per_pass": timeout_seconds,
            "shell_escape_used": False,
            "network_package_install_used": False,
            "page_count": page_count,
            "pdf_sha256": file_sha256_hex(pdf),
            "pdf_bytes": pdf.stat().st_size,
            "overfull_hbox_count": len(
                re.findall(r"Overfull \\hbox", compiler_output)
            ),
            "underfull_hbox_count": len(
                re.findall(r"Underfull \\hbox", compiler_output)
            ),
            "undefined_reference_count": len(
                re.findall(r"undefined references?", compiler_output, re.IGNORECASE)
            ),
            "missing_figure_count": len(
                re.findall(r"(?:File .* not found|LaTeX Error: File .* not found)", compiler_output)
            ),
        }
    finally:
        for suffix in _AUXILIARY_SUFFIXES:
            auxiliary = root / f"report.{suffix}"
            if auxiliary.is_file():
                auxiliary.unlink()


__all__ = [
    "browser_converter_versions",
    "compile_tex_report",
    "convert_svg_figures",
    "export_html_report",
    "export_html_document",
    "inspect_pdf",
    "validate_pdf_semantic_parity",
]
