"""DOCX -> PDF renderer: single-pass Word COM (timeout=120s) + LibreOffice fallback."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from research_intel.core.io_utils import atomic_replace
from research_intel.core.security import validate_ooxml_zip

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


def _is_windows() -> bool:
    """Return True when running on Windows (isolated for safe cross-OS unit testing)."""
    return sys.platform == "win32" or os.name == "nt"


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
    """Render DOCX to PDF/A-1 via single-pass Microsoft Word COM (Windows) atomically."""
    validate_ooxml_zip(docx)
    ps = find_powershell()
    if not ps:
        raise RuntimeError("PowerShell executable not found.")
    script = word_script_path()
    if not script.is_file():
        raise FileNotFoundError(f"Word COM script not found: {script}")

    pdf.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".tmp-word-out-", dir=str(pdf.parent)) as out_dir:
        tmp_pdf = Path(out_dir) / f"{docx.stem}.pdf"
        cmd = [
            ps,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Docx",
            str(docx),
            "-Pdf",
            str(tmp_pdf),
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

        if res.returncode != 0 or not tmp_pdf.exists() or tmp_pdf.stat().st_size == 0:
            detail = res.stderr.strip() or res.stdout.strip() or "Word produced no PDF output"
            raise RuntimeError(f"Word PDF conversion failed: {detail}")

        atomic_replace(tmp_pdf, pdf)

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
    """Render DOCX to PDF via isolated headless LibreOffice ``soffice`` atomically."""
    validate_ooxml_zip(docx)
    pdf.parent.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(prefix="ri-lo-profile-") as profile_dir,
        tempfile.TemporaryDirectory(prefix=".tmp-lo-out-", dir=str(pdf.parent)) as out_dir,
    ):
        work_outdir = Path(out_dir)
        profile_uri = Path(profile_dir).resolve().as_uri()
        cmd = [
            soffice,
            f"-env:UserInstallation={profile_uri}",
            "--headless",
            "--convert-to",
            "pdf",
            "--outdir",
            str(work_outdir),
            "--",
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

        produced = work_outdir / f"{docx.stem}.pdf"
        if res.returncode != 0 or not produced.exists() or produced.stat().st_size == 0:
            detail = res.stderr.strip() or res.stdout.strip() or "soffice produced no PDF output"
            raise RuntimeError(f"LibreOffice PDF conversion failed: {detail}")

        atomic_replace(produced, pdf)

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
    validate_ooxml_zip(docx)

    pdf = (Path(pdf_path) if pdf_path is not None else docx.with_suffix(".pdf")).resolve()
    pdf.parent.mkdir(parents=True, exist_ok=True)

    word_error: RuntimeError | None = None
    if not prefer_libreoffice and _is_windows() and find_powershell():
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
