"""Deterministic PDF layout & quality checker (A4, blank pages, margins, fonts, orphans)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pypdfium2 as pdfium
from pypdf import PdfReader

from research_intel.ingest.pdf_light import MAX_PDF_BYTES, MAX_PDF_PAGES

A4_PT: tuple[float, float] = (595.3, 841.9)
DEFAULT_DPI = 110


def inspect_pdf_fonts(reader: PdfReader) -> list[dict[str, Any]]:
    """Inspect all fonts referenced across PDF pages and verify whether each is embedded."""
    seen: dict[str, bool] = {}
    for page in reader.pages:
        res = page.get("/Resources") or {}
        font_dict = res.get("/Font") or {}
        for font_ref in font_dict.values():
            font_obj = font_ref.get_object()
            name = str(font_obj.get("/BaseFont", "?"))
            desc = font_obj.get("/FontDescriptor")
            if desc is None and "/DescendantFonts" in font_obj:
                descendants = font_obj["/DescendantFonts"]
                if descendants:
                    desc = descendants[0].get_object().get("/FontDescriptor")
            embedded = bool(desc) and any(
                key in desc.get_object() for key in ("/FontFile", "/FontFile2", "/FontFile3")
            )
            seen[name] = seen.get(name, False) or embedded
    return [{"font": name, "embedded": embedded} for name, embedded in sorted(seen.items())]


def check_pdf(
    pdf_path: Path | str,
    *,
    headings: Sequence[str] = (),
    dpi: int = DEFAULT_DPI,
    render_pages: bool = True,
    outdir: Path | str | None = None,
    require_a4: bool = True,
    max_bytes: int = MAX_PDF_BYTES,
    max_pages: int = MAX_PDF_PAGES,
) -> dict[str, Any]:
    """Run layout, font-embedding, blank-page, margin-overflow, and orphan-heading checks."""
    pdf = Path(pdf_path).resolve()
    if not pdf.is_file():
        raise FileNotFoundError(f"PDF file not found: {pdf}")

    byte_limit = max(1, int(max_bytes))
    page_limit = max(1, int(max_pages))
    file_size = pdf.stat().st_size
    if file_size == 0:
        raise ValueError(f"PDF file is empty: {pdf.name}")
    if file_size > byte_limit:
        raise ValueError(
            f"PDF file {pdf.name!r} exceeds maximum allowed size "
            f"({file_size} bytes > {byte_limit} bytes)."
        )

    png_dir = Path(outdir).resolve() if outdir is not None else pdf.with_name(f"{pdf.stem}_pages")
    pages_report: list[dict[str, Any]] = []
    problems: list[str] = []

    doc = pdfium.PdfDocument(str(pdf))
    try:
        total_pages = len(doc)
        if total_pages > page_limit:
            raise ValueError(
                f"PDF {pdf.name!r} has {total_pages} pages, exceeding guardrail of {page_limit}."
            )
        reader = PdfReader(str(pdf))
        if len(reader.pages) > page_limit:
            raise ValueError(
                f"PDF {pdf.name!r} has {len(reader.pages)} pages, "
                f"exceeding guardrail of {page_limit}."
            )
        if render_pages:
            png_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(total_pages):
            page_no = idx + 1
            page = doc[idx]
            try:
                w, h = page.get_size()
                bitmap = page.render(scale=dpi / 72)
                img = bitmap.to_pil()
                bitmap.close()
            finally:
                page.close()

            png_path: str | None = None
            if render_pages:
                png = png_dir / f"page-{page_no:02d}.png"
                img.save(png)
                png_path = str(png)

            gray = np.asarray(img.convert("L"))
            ink = gray < 200
            ink_ratio = float(ink.mean()) if ink.size else 0.0
            margin_px = max(1, int(1.5 / 2.54 * dpi))
            edge_ink = (
                float(ink[:, :margin_px].mean() + ink[:, -margin_px:].mean())
                if ink.ndim == 2 and ink.shape[1] >= margin_px * 2
                else 0.0
            )

            raw_page_text = (
                reader.pages[idx].extract_text() if idx < len(reader.pages) else ""
            )
            text = (raw_page_text or "").strip()
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            last_line = lines[-1] if lines else ""

            pages_report.append(
                {
                    "page": page_no,
                    "size_pt": [round(float(w), 1), round(float(h), 1)],
                    "ink_ratio": round(ink_ratio, 4),
                    "edge_ink": round(edge_ink, 4),
                    "png": png_path,
                }
            )

            if require_a4 and (abs(w - A4_PT[0]) > 2.0 or abs(h - A4_PT[1]) > 2.0):
                problems.append(f"p.{page_no}: non-A4 page size ({w:.0f}x{h:.0f} pt)")
            if ink_ratio < 0.002:
                problems.append(f"p.{page_no}: page appears blank (ink_ratio={ink_ratio:.4f})")
            if edge_ink > 0.002:
                problems.append(f"p.{page_no}: margin overflow detected (edge_ink={edge_ink:.4f})")
            for hd in headings:
                if (
                    last_line
                    and (last_line == hd or last_line.endswith(hd))
                    and page_no < total_pages
                ):
                    problems.append(f"p.{page_no}: orphan heading at page bottom ({hd!r})")
    finally:
        doc.close()

    font_list = inspect_pdf_fonts(reader)
    for font_info in font_list:
        if not font_info["embedded"]:
            problems.append(f"Non-embedded font: {font_info['font']}")

    return {
        "pdf": str(pdf),
        "ok": len(problems) == 0,
        "page_count": len(pages_report),
        "fonts": font_list,
        "pages": pages_report,
        "problems": problems,
        "visual_review_required": True,
    }
