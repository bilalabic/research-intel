"""DOCX -> PDF renderer: single-pass Word COM (timeout=120s) + LibreOffice fallback."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

WORD_TIMEOUT = 120
SOFFICE_TIMEOUT = 120

SETUP_HINT = (
    "A PDF rendering engine is required:\n"
    "  - Windows: Microsoft Word installed (single-pass COM via docx_to_pdf.ps1), or\n"
    "  - LibreOffice (`soffice` / `libreoffice` in PATH or standard install location)."
)

_SOFFICE_CANDIDATES: dict[str, tuple[str, ...]] = {
    "darwin": ("/Applications/LibreOffice.app/Contents/MacOS/soffice",),
    "linux": ("/usr/bin/soffice", "/usr/lib/libreoffice/program/soffice"),
    "win32": (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    ),
}


@dataclass(frozen=True)
class PdfRenderResult:
    """Structured result of rendering a DOCX file to PDF."""

    docx_path: Path
    pdf_path: Path
    engine: Literal["word", "libreoffice"]
    page_count: int | None
    pdfa_guaranteed: bool
    warnings: list[str] = field(default_factory=list)


def word_script_path() -> Path:
    """Return path to the bundled pure-CRLF single-pass Word COM PowerShell script."""
    return Path(__file__).resolve().parent / "scripts" / "docx_to_pdf.ps1"


def find_powershell() -> str | None:
    """Locate ``pwsh`` or ``powershell`` executable on PATH."""
    return shutil.which("pwsh") or shutil.which("powershell")


def find_soffice() -> str | None:
    """Locate LibreOffice ``soffice`` executable on PATH or standard OS install paths."""
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if found:
        return found
    for cand in _SOFFICE_CANDIDATES.get(sys.platform, ()):
        if Path(cand).exists():
            return cand
    return None


def read_pdf_page_count(pdf: Path) -> int | None:
    """Read actual page count from a generated PDF via ``pypdf``."""
    try:
        import pypdf

        return len(pypdf.PdfReader(str(pdf)).pages)
    except Exception:  # noqa: BLE001
        return None


def convert_with_word(
    docx: Path,
    pdf: Path,
    *,
    timeout: int = WORD_TIMEOUT,
) -> PdfRenderResult:
    """Render DOCX to PDF/A-1 via single-pass Microsoft Word COM (Windows)."""
    ps = find_powershell()
    if not ps:
        raise RuntimeError("PowerShell executable not found.")
    script = word_script_path()
    if not script.is_file():
        raise FileNotFoundError(f"Word COM script not found: {script}")

    cmd = [
        ps,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
        str(docx),
        "-Pdf",
        str(pdf),
    ]
    try:
        res = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Word PDF conversion timed out after {timeout}s.") from exc

    if res.returncode != 0 or not pdf.exists():
        detail = res.stderr.strip() or res.stdout.strip() or "Word produced no PDF output"
        raise RuntimeError(f"Word PDF conversion failed: {detail}")

    return PdfRenderResult(
        docx_path=docx,
        pdf_path=pdf,
        engine="word",
        page_count=read_pdf_page_count(pdf),
        pdfa_guaranteed=True,
    )


def convert_with_soffice(
    docx: Path,
    pdf: Path,
    soffice: str,
    *,
    timeout: int = SOFFICE_TIMEOUT,
) -> PdfRenderResult:
    """Render DOCX to PDF via headless LibreOffice ``soffice``."""
    cmd = [
        soffice,
        "--headless",
        "--convert-to",
        "pdf",
        "--outdir",
        str(pdf.parent),
        str(docx),
    ]
    try:
        res = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"LibreOffice PDF conversion timed out after {timeout}s.") from exc

    produced = pdf.parent / f"{docx.stem}.pdf"
    if res.returncode != 0 or not produced.exists():
        detail = res.stderr.strip() or res.stdout.strip() or "soffice produced no PDF output"
        raise RuntimeError(f"LibreOffice PDF conversion failed: {detail}")

    if produced.resolve() != pdf.resolve():
        if pdf.exists():
            pdf.unlink()
        produced.rename(pdf)

    return PdfRenderResult(
        docx_path=docx,
        pdf_path=pdf,
        engine="libreoffice",
        page_count=read_pdf_page_count(pdf),
        pdfa_guaranteed=False,
        warnings=[
            "Rendered with LibreOffice (PDF/A-1 compliance is not guaranteed; "
            "use Microsoft Word on Windows when PDF/A is required)."
        ],
    )


def render_docx_to_pdf(
    docx_path: Path | str,
    pdf_path: Path | str | None = None,
    *,
    timeout: int = WORD_TIMEOUT,
    prefer_libreoffice: bool = False,
) -> PdfRenderResult:
    """Convert DOCX to PDF using Word COM on Windows with automatic LibreOffice fallback."""
    docx = Path(docx_path).resolve()
    if not docx.is_file():
        raise FileNotFoundError(f"DOCX file not found: {docx}")

    pdf = (Path(pdf_path) if pdf_path is not None else docx.with_suffix(".pdf")).resolve()
    pdf.parent.mkdir(parents=True, exist_ok=True)

    word_error: RuntimeError | None = None
    if not prefer_libreoffice and os.name == "nt" and find_powershell():
        try:
            return convert_with_word(docx, pdf, timeout=timeout)
        except RuntimeError as exc:
            word_error = exc

    soffice = find_soffice()
    if soffice:
        result = convert_with_soffice(docx, pdf, soffice, timeout=timeout)
        if word_error is not None:
            result.warnings.insert(
                0, f"Word COM unavailable; fell back to LibreOffice ({word_error})."
            )
        return result

    if word_error is not None:
        raise RuntimeError(f"{word_error}\n{SETUP_HINT}") from word_error
    raise RuntimeError(SETUP_HINT)
