"""Tier 1 MIT/Apache-clean PDF ingestion (pypdfium2 + pdfplumber) and quote anchoring."""

from __future__ import annotations

import re
from pathlib import Path

import pdfplumber
import pypdfium2 as pdfium

from research_intel.core.io_utils import sha256_file
from research_intel.core.text import fold_tr
from research_intel.ingest.models import (
    CanonicalDocument,
    DocumentPage,
    DocumentSection,
    ExtractedTable,
)
from research_intel.schemas.evidence import ParserEngine, SourceSpan

LOW_TEXT_DENSITY_CHARS_PER_PAGE = 80
_NUMBERED_HEADING_RE = re.compile(r"^\s*((?:\d+\.)+\d*|\d+\.)\s+([A-ZÇĞİÖŞÜ][^\n]{1,90})$")


def _clean_cell(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _detect_page_sections(page_no: int, page_text: str, page_offset: int) -> list[DocumentSection]:
    sections: list[DocumentSection] = []
    pos = 0
    for raw_line in page_text.splitlines(keepends=True):
        stripped = raw_line.strip()
        if stripped and len(stripped) <= 95 and not stripped.endswith((".", ",", ";", ":")):
            m = _NUMBERED_HEADING_RE.match(stripped)
            if m and "http" not in stripped.lower():
                prefix = m.group(1).rstrip(".")
                first_num = int(prefix.split(".")[0])
                if first_num <= 25 and len(m.group(2).split()) <= 12:
                    level = min(prefix.count(".") + 1, 6)
                    sections.append(
                        DocumentSection(
                            section_id=f"sec-{prefix}",
                            title=stripped,
                            level=level,
                            text="",
                            page_no=page_no,
                            char_start=page_offset + pos,
                            char_end=page_offset + pos + len(raw_line),
                        )
                    )
        pos += len(raw_line)
    return sections


def parse_pdf(
    path: Path | str,
    *,
    source_id: str | None = None,
    doc_id: str | None = None,
    extract_tables: bool = True,
) -> CanonicalDocument:
    """Parse a local PDF using MIT/Apache-clean ``pypdfium2`` + ``pdfplumber``."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"PDF file not found: {target}")

    digest = sha256_file(target)
    pages: list[DocumentPage] = []
    all_tables: list[ExtractedTable] = []
    all_sections: list[DocumentSection] = []
    warnings: list[str] = []

    pdfium_texts: list[tuple[str, float, float]] = []
    pdf_doc = pdfium.PdfDocument(str(target))
    try:
        n_pages = len(pdf_doc)
        for idx in range(n_pages):
            page = pdf_doc[idx]
            try:
                width_pt, height_pt = page.get_size()
                textpage = page.get_textpage()
                try:
                    raw_text = textpage.get_text_range() or ""
                finally:
                    textpage.close()
                norm_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
                pdfium_texts.append((norm_text, float(width_pt), float(height_pt)))
            finally:
                page.close()
    finally:
        pdf_doc.close()

    plumber_tables_by_page: dict[int, list[ExtractedTable]] = {}
    plumber_fallback_texts: dict[int, str] = {}
    used_plumber_text = False

    try:
        with pdfplumber.open(str(target)) as plumber_pdf:
            table_idx = 0
            for idx, p_page in enumerate(plumber_pdf.pages, start=1):
                if idx <= len(pdfium_texts) and not pdfium_texts[idx - 1][0].strip():
                    fb = (p_page.extract_text() or "").replace("\r\n", "\n").replace("\r", "\n")
                    if fb.strip():
                        plumber_fallback_texts[idx] = fb
                        used_plumber_text = True
                if extract_tables:
                    raw_tables = p_page.extract_tables() or []
                    page_tbls: list[ExtractedTable] = []
                    for tbl in raw_tables:
                        cleaned_rows = [
                            [_clean_cell(c) for c in row]
                            for row in tbl
                            if row and any(_clean_cell(c) for c in row)
                        ]
                        if not cleaned_rows:
                            continue
                        headers = cleaned_rows[0]
                        data_rows = cleaned_rows[1:] if len(cleaned_rows) > 1 else []
                        ext = ExtractedTable(
                            page_no=idx,
                            table_index=table_idx,
                            headers=headers,
                            rows=data_rows,
                        )
                        page_tbls.append(ext)
                        all_tables.append(ext)
                        table_idx += 1
                    plumber_tables_by_page[idx] = page_tbls
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"pdfplumber table/fallback inspection warning: {exc}")

    cursor = 0
    full_chunks: list[str] = []
    non_ws_total = 0

    for idx, (raw_text, width_pt, height_pt) in enumerate(pdfium_texts, start=1):
        page_text = plumber_fallback_texts.get(idx, raw_text)
        if full_chunks:
            cursor += 2  # "\n\n" separator
        start = cursor
        full_chunks.append(page_text)
        cursor += len(page_text)
        non_ws_total += len(re.sub(r"\s+", "", page_text))
        page_tables = plumber_tables_by_page.get(idx, [])
        pages.append(
            DocumentPage(
                page_no=idx,
                text=page_text,
                char_count=len(page_text),
                char_start=start,
                char_end=cursor,
                width_pt=round(width_pt, 2),
                height_pt=round(height_pt, 2),
                tables=page_tables,
            )
        )
        all_sections.extend(_detect_page_sections(idx, page_text, start))

    full_text = "\n\n".join(full_chunks)
    page_count = len(pages)
    avg_chars = (non_ws_total / page_count) if page_count > 0 else 0.0
    low_density = page_count == 0 or avg_chars < LOW_TEXT_DENSITY_CHARS_PER_PAGE
    if low_density:
        warnings.append(
            f"Low text density detected ({avg_chars:.1f} non-whitespace chars/page across "
            f"{page_count} page(s)); PDF may be scanned and require OCR or manual verification."
        )

    backend: ParserEngine = (
        "pdfplumber"
        if (used_plumber_text and not any(t for t, _, _ in pdfium_texts))
        else "pypdfium2"
    )
    resolved_doc_id = doc_id or f"doc-pdf-{digest[:12]}"

    return CanonicalDocument(
        doc_id=resolved_doc_id,
        source_id=source_id,
        doc_sha256=digest,
        parser_backend=backend,
        page_count=page_count,
        pages=pages,
        sections=all_sections,
        full_text=full_text,
        low_text_density_warning=low_density,
        tables=all_tables,
        metadata={"filename": target.name, "avg_non_ws_chars_per_page": round(avg_chars, 2)},
        warnings=warnings,
    )


def _normalize_with_map(text: str, *, fold_case: bool = False) -> tuple[str, list[int]]:
    """Collapse whitespace & soft line-break hyphens while tracking original char indices."""
    out_chars: list[str] = []
    idx_map: list[int] = []
    n = len(text)
    i = 0

    while i < n:
        ch = text[i]
        # De-hyphenate PDF line breaks: "word-\nnext" -> "wordnext"
        if ch == "-" and i + 1 < n and text[i + 1] in "\r\n":
            j = i + 1
            while j < n and text[j] in "\r\n \t":
                j += 1
            if j < n and text[j].isalnum():
                i = j
                continue

        if ch.isspace():
            if out_chars and out_chars[-1] != " ":
                out_chars.append(" ")
                idx_map.append(i)
            i += 1
            continue

        if fold_case:
            folded = fold_tr(ch, ascii_fold=True)
            for fc in folded:
                out_chars.append(fc)
                idx_map.append(i)
        else:
            out_chars.append(ch)
            idx_map.append(i)
        i += 1

    if out_chars and out_chars[-1] == " ":
        out_chars.pop()
        idx_map.pop()

    return "".join(out_chars), idx_map


def _find_enclosing_section(
    doc: CanonicalDocument,
    *,
    page_no: int,
    full_offset: int,
) -> DocumentSection | None:
    best: DocumentSection | None = None
    best_span_len: int | None = None
    for sec in doc.sections:
        if sec.page_no is not None and sec.page_no != page_no:
            continue
        if sec.char_start is not None and sec.char_end is not None:
            if sec.char_start <= full_offset < sec.char_end:
                span_len = sec.char_end - sec.char_start
                if best_span_len is None or span_len < best_span_len:
                    best = sec
                    best_span_len = span_len
    return best


def anchor_quote(doc: CanonicalDocument, quote: str) -> SourceSpan:
    """Deterministically locate ``quote`` inside ``doc`` and return a ``SourceSpan``.

    Returns ``anchor_status='exact_match'`` or ``'normalized_match'`` (with
    ``anchor_verified=True``) when found, or ``anchor_status='mismatch'``
    (``anchor_verified=False``) when the quote cannot be grounded in ``doc``.
    """
    needle = quote.strip()
    if not needle or not doc.pages:
        return SourceSpan(
            parser_engine=doc.parser_backend,
            doc_sha256=doc.doc_sha256,
            page_no=None,
            char_start=None,
            char_end=None,
            anchor_status="mismatch",
        )

    # 1. Exact substring match per page
    for page in doc.pages:
        idx = page.text.find(needle)
        if idx != -1:
            end_idx = idx + len(needle)
            sec = _find_enclosing_section(
                doc, page_no=page.page_no, full_offset=page.char_start + idx
            )
            return SourceSpan(
                parser_engine=doc.parser_backend,
                doc_sha256=doc.doc_sha256,
                page_no=page.page_no,
                char_start=idx,
                char_end=end_idx,
                section_path=sec.title if sec else None,
                xpath=sec.xpath if sec else None,
                anchor_status="exact_match",
            )

    # 2. Whitespace & line-break normalized match per page (case-sensitive, then Turkish-folded)
    for fold_case in (False, True):
        norm_needle, _ = _normalize_with_map(needle, fold_case=fold_case)
        if not norm_needle:
            continue
        for page in doc.pages:
            norm_page, idx_map = _normalize_with_map(page.text, fold_case=fold_case)
            pos = norm_page.find(norm_needle)
            if pos != -1:
                orig_start = idx_map[pos]
                orig_end = idx_map[pos + len(norm_needle) - 1] + 1
                sec = _find_enclosing_section(
                    doc,
                    page_no=page.page_no,
                    full_offset=page.char_start + orig_start,
                )
                return SourceSpan(
                    parser_engine=doc.parser_backend,
                    doc_sha256=doc.doc_sha256,
                    page_no=page.page_no,
                    char_start=orig_start,
                    char_end=orig_end,
                    section_path=sec.title if sec else None,
                    xpath=sec.xpath if sec else None,
                    anchor_status="normalized_match",
                )

    # 3. Cross-page match on full_text (quote straddling a page break)
    for fold_case in (False, True):
        norm_needle, _ = _normalize_with_map(needle, fold_case=fold_case)
        if not norm_needle:
            continue
        norm_full, idx_map = _normalize_with_map(doc.full_text, fold_case=fold_case)
        pos = norm_full.find(norm_needle)
        if pos != -1:
            full_start = idx_map[pos]
            full_end = idx_map[pos + len(norm_needle) - 1] + 1
            start_page = doc.pages[0]
            for page in doc.pages:
                if page.char_start <= full_start <= page.char_end:
                    start_page = page
                    break
            rel_start = max(0, full_start - start_page.char_start)
            rel_end = min(len(start_page.text), max(rel_start, full_end - start_page.char_start))
            sec = _find_enclosing_section(
                doc, page_no=start_page.page_no, full_offset=full_start
            )
            return SourceSpan(
                parser_engine=doc.parser_backend,
                doc_sha256=doc.doc_sha256,
                page_no=start_page.page_no,
                char_start=rel_start,
                char_end=rel_end,
                section_path=sec.title if sec else None,
                xpath=sec.xpath if sec else None,
                anchor_status="normalized_match",
            )

    return SourceSpan(
        parser_engine=doc.parser_backend,
        doc_sha256=doc.doc_sha256,
        page_no=None,
        char_start=None,
        char_end=None,
        anchor_status="mismatch",
    )
