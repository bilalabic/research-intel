"""Optional Tier 2 IBM Docling ONNX PDF adapter (ADR-011, ``--extra parse``).

CRITICAL: ``docling`` is NEVER imported at module load time so core ``research-intel``
stays lightweight and 100% Python 3.14 compatible. Pure dict mapping via
``convert_docling_dict`` allows complete offline unit testing of ``page_no``, ``bbox``,
and ``charspan`` provenance without requiring ``docling`` installed.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any

from research_intel.core.io_utils import sha256_file
from research_intel.core.text import fold_tr
from research_intel.ingest.models import (
    CanonicalDocument,
    DocumentPage,
    DocumentSection,
    ExtractedTable,
)
from research_intel.ingest.pdf_light import (
    LOW_TEXT_DENSITY_CHARS_PER_PAGE,
    MAX_PDF_BYTES,
    MAX_PDF_PAGES,
)
from research_intel.schemas.evidence import SourceSpan

_WHITESPACE_RE = re.compile(r"\s+")
_HEADING_LABELS: frozenset[str] = frozenset({"section_header", "title"})
_ABSTRACT_TITLES: frozenset[str] = frozenset({"abstract", "özet", "ozet"})
_SKIP_BODY_LABELS: frozenset[str] = frozenset({"page_header", "page_footer"})
MAX_DOCLING_TABLE_ROWS: int = 2000
MAX_DOCLING_TABLE_COLS: int = 200
MAX_DOCLING_TABLE_CELLS: int = 100_000


class OptionalDependencyMissingError(ImportError):
    """Raised when an optional dependency extra (e.g. ``--extra parse``) is unavailable."""

    def __init__(
        self,
        package: str = "docling",
        *,
        extra: str = "parse",
        remediation: str | None = None,
    ) -> None:
        self.package = package
        self.extra = extra
        self.remediation = remediation or (
            f"Install optional parser support with `uv sync --extra {extra}` "
            "(note: IBM Docling ONNX wheels currently require Python <3.14)."
        )
        super().__init__(
            f"Optional dependency {package!r} is not installed. {self.remediation}"
        )


def is_docling_available() -> bool:
    """Return True if ``docling`` is importable in the current environment without importing it."""
    return importlib.util.find_spec("docling") is not None


def _clean_text(raw: object) -> str:
    if raw is None:
        return ""
    return _WHITESPACE_RE.sub(" ", str(raw)).strip()


def _parse_bbox(raw: Any) -> tuple[tuple[float, float, float, float] | None, str | None]:
    """Normalize Docling ``bbox`` dict ``{l,t,r,b}`` or 4-sequence into a 4-tuple of floats."""
    if raw is None:
        return None, None
    if isinstance(raw, dict):
        if all(k in raw for k in ("l", "t", "r", "b")):
            coords = (float(raw["l"]), float(raw["t"]), float(raw["r"]), float(raw["b"]))
            origin = str(raw["coord_origin"]) if raw.get("coord_origin") is not None else None
            return coords, origin
        if all(k in raw for k in ("x0", "y0", "x1", "y1")):
            coords = (float(raw["x0"]), float(raw["y0"]), float(raw["x1"]), float(raw["y1"]))
            origin = str(raw["coord_origin"]) if raw.get("coord_origin") is not None else None
            return coords, origin
        return None, None
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        return (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])), None
    return None, None


def _parse_charspan(raw: Any) -> tuple[int, int] | None:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        start, end = int(raw[0]), int(raw[1])
        if start >= 0 and end >= start:
            return (start, end)
    return None


def _extract_first_prov(item: dict[str, Any]) -> dict[str, Any]:
    prov_list = item.get("prov")
    if not isinstance(prov_list, list) or not prov_list:
        return {
            "page_no": None,
            "bbox": None,
            "coord_origin": None,
            "charspan": None,
        }
    first = prov_list[0]
    if not isinstance(first, dict):
        return {
            "page_no": None,
            "bbox": None,
            "coord_origin": None,
            "charspan": None,
        }
    raw_page = first.get("page_no")
    page_no: int | None = None
    if raw_page is not None:
        try:
            candidate = int(raw_page)
            if candidate >= 1:
                page_no = candidate
        except (TypeError, ValueError):
            page_no = None
    bbox, coord_origin = _parse_bbox(first.get("bbox"))
    charspan = _parse_charspan(first.get("charspan"))
    return {
        "page_no": page_no,
        "bbox": bbox,
        "coord_origin": coord_origin,
        "charspan": charspan,
    }


def _extract_page_sizes(doc_dict: dict[str, Any]) -> dict[int, tuple[float | None, float | None]]:
    sizes: dict[int, tuple[float | None, float | None]] = {}
    pages_raw = doc_dict.get("pages")
    entries: list[dict[str, Any]] = []
    if isinstance(pages_raw, dict):
        for key, val in pages_raw.items():
            if isinstance(val, dict):
                entry = dict(val)
                entry.setdefault("page_no", key)
                entries.append(entry)
    elif isinstance(pages_raw, list):
        for idx, val in enumerate(pages_raw, start=1):
            if isinstance(val, dict):
                entry = dict(val)
                entry.setdefault("page_no", idx)
                entries.append(entry)

    for entry in entries:
        raw_pno = entry.get("page_no")
        try:
            pno = int(raw_pno)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if pno < 1:
            continue
        raw_size = entry.get("size")
        size: dict[str, Any] = raw_size if isinstance(raw_size, dict) else {}
        w_raw = size.get("width", entry.get("width_pt"))
        h_raw = size.get("height", entry.get("height_pt"))
        width_pt = round(float(w_raw), 2) if w_raw is not None else None
        height_pt = round(float(h_raw), 2) if h_raw is not None else None
        sizes[pno] = (width_pt, height_pt)
    return sizes


def _normalize_bbox_topdown(
    bbox: tuple[float, float, float, float],
    coord_origin: str | None,
    page_height: float | None,
) -> tuple[float, float, float, float]:
    """Normalize Docling bbox into top-down PDF coordinates ``(x0, top, x1, bottom)``."""
    left, y_a, right, y_b = bbox
    x0 = round(min(left, right), 2)
    x1 = round(max(left, right), 2)
    origin_norm = (coord_origin or "").strip().upper()
    is_bottom_left = origin_norm == "BOTTOMLEFT" or (origin_norm == "" and y_a > y_b)
    if is_bottom_left and page_height is not None and page_height > 0:
        top = round(max(0.0, page_height - max(y_a, y_b)), 2)
        bottom = round(max(top, page_height - min(y_a, y_b)), 2)
        return (x0, top, x1, bottom)
    top = round(min(y_a, y_b), 2)
    bottom = round(max(y_a, y_b), 2)
    return (x0, top, x1, bottom)


def _extract_table_grid(table_item: dict[str, Any]) -> tuple[list[str], list[list[str]]]:
    data = table_item.get("data")
    if isinstance(data, dict):
        grid = data.get("grid")
        if isinstance(grid, list) and grid:
            if len(grid) > MAX_DOCLING_TABLE_ROWS:
                raise ValueError(
                    "Docling table row count exceeds safety limit "
                    f"({len(grid)} > {MAX_DOCLING_TABLE_ROWS})."
                )
            max_grid_cols = max((len(r) for r in grid if isinstance(r, list)), default=0)
            if (
                max_grid_cols > MAX_DOCLING_TABLE_COLS
                or len(grid) * max_grid_cols > MAX_DOCLING_TABLE_CELLS
            ):
                raise ValueError(
                    "Docling table dimensions exceed safety limits "
                    f"({len(grid)}x{max_grid_cols}; "
                    f"max {MAX_DOCLING_TABLE_ROWS}x{MAX_DOCLING_TABLE_COLS}, "
                    f"{MAX_DOCLING_TABLE_CELLS} cells)."
                )
            parsed_rows: list[list[str]] = []
            header_flags: list[bool] = []
            for row in grid:
                if not isinstance(row, list):
                    continue
                cells: list[str] = []
                is_hdr = True
                has_hdr_flag = False
                for cell in row:
                    if isinstance(cell, dict):
                        cells.append(_clean_text(cell.get("text", "")))
                        if "column_header" in cell:
                            has_hdr_flag = True
                            if not bool(cell.get("column_header")):
                                is_hdr = False
                    else:
                        cells.append(_clean_text(cell))
                        is_hdr = False
                if any(cells):
                    parsed_rows.append(cells)
                    header_flags.append(has_hdr_flag and is_hdr)
            if parsed_rows:
                if any(header_flags):
                    headers = next(
                        r for r, flag in zip(parsed_rows, header_flags, strict=True) if flag
                    )
                    rows = [
                        r for r, flag in zip(parsed_rows, header_flags, strict=True) if not flag
                    ]
                    return headers, rows
                return parsed_rows[0], parsed_rows[1:]

        table_cells = data.get("table_cells")
        if isinstance(table_cells, list) and table_cells:
            cell_bounds: list[tuple[int, int, int, int, dict[str, Any]]] = []
            for cell in table_cells:
                if not isinstance(cell, dict):
                    continue
                r0 = int(cell.get("start_row_offset_idx", 0))
                c0 = int(cell.get("start_col_offset_idx", 0))
                raw_r1 = cell.get("end_row_offset_idx")
                raw_c1 = cell.get("end_col_offset_idx")
                r1 = int(raw_r1) if raw_r1 is not None else (r0 + 1)
                c1 = int(raw_c1) if raw_c1 is not None else (c0 + 1)
                if r0 < 0 or c0 < 0 or r1 < r0 or c1 < c0:
                    raise ValueError("Docling sparse table indices must be non-negative.")
                r1 = max(r1, r0 + 1)
                c1 = max(c1, c0 + 1)
                cell_bounds.append((r0, r1, c0, c1, cell))
            if not cell_bounds:
                return [], []
            n_rows = max(b[1] for b in cell_bounds)
            n_cols = max(b[3] for b in cell_bounds)
            if (
                n_rows > MAX_DOCLING_TABLE_ROWS
                or n_cols > MAX_DOCLING_TABLE_COLS
                or (n_rows * n_cols) > MAX_DOCLING_TABLE_CELLS
            ):
                raise ValueError(
                    f"Docling sparse table dimensions exceed safety limits "
                    f"({n_rows}x{n_cols}; max {MAX_DOCLING_TABLE_ROWS}x{MAX_DOCLING_TABLE_COLS}, "
                    f"{MAX_DOCLING_TABLE_CELLS} cells)."
                )
            matrix = [["" for _ in range(n_cols)] for _ in range(n_rows)]
            header_rows: set[int] = set()
            for r0, r1, c0, c1, cell in cell_bounds:
                text = _clean_text(cell.get("text", ""))
                is_col_hdr = bool(cell.get("column_header"))
                for rr in range(r0, r1):
                    if is_col_hdr:
                        header_rows.add(rr)
                    for cc in range(c0, c1):
                        if rr == r0 and cc == c0:
                            matrix[rr][cc] = text
                        elif not matrix[rr][cc]:
                            matrix[rr][cc] = text if is_col_hdr else ""
            non_empty = [
                (r_idx, row) for r_idx, row in enumerate(matrix) if any(cell for cell in row)
            ]
            if non_empty:
                if header_rows:
                    hdr_candidates = [row for r_idx, row in non_empty if r_idx in header_rows]
                    headers = hdr_candidates[-1] if hdr_candidates else non_empty[0][1]
                    rows = [row for r_idx, row in non_empty if r_idx not in header_rows]
                    return headers, rows
                return non_empty[0][1], [row for _, row in non_empty[1:]]

    # Fallback simple structure: {"headers": [...], "rows": [[...]]}
    raw_headers = table_item.get("headers")
    raw_rows = table_item.get("rows")
    headers = [_clean_text(c) for c in raw_headers] if isinstance(raw_headers, list) else []
    rows = (
        [[_clean_text(c) for c in row] for row in raw_rows if isinstance(row, list)]
        if isinstance(raw_rows, list)
        else []
    )
    return headers, rows


def _resolve_table_caption(
    table_item: dict[str, Any],
    ref_to_text: dict[str, str],
) -> str | None:
    if isinstance(table_item.get("caption"), str) and table_item["caption"].strip():
        return _clean_text(table_item["caption"])
    captions = table_item.get("captions")
    if isinstance(captions, list):
        parts: list[str] = []
        for cap in captions:
            if isinstance(cap, str) and cap.strip():
                parts.append(_clean_text(cap))
            elif isinstance(cap, dict):
                ref = cap.get("$ref") or cap.get("cref")
                if isinstance(ref, str) and ref in ref_to_text:
                    parts.append(ref_to_text[ref])
                elif isinstance(cap.get("text"), str) and cap["text"].strip():
                    parts.append(_clean_text(cap["text"]))
        if parts:
            return " ".join(parts)
    return None


def convert_docling_dict(
    doc_dict: dict[str, Any],
    *,
    source_id: str | None = None,
    doc_sha256: str,
    doc_id: str | None = None,
    low_text_density_threshold: int = LOW_TEXT_DENSITY_CHARS_PER_PAGE,
    max_pages: int = MAX_PDF_PAGES,
) -> CanonicalDocument:
    """Convert an IBM Docling ``export_to_dict()`` payload into a ``CanonicalDocument``.

    Preserves native Docling provenance (``page_no``, ``bbox``, ``charspan``) for every
    text item and table in ``metadata["item_provenance"]`` / ``metadata["table_provenance"]``
    AND emits compact top-down ``metadata["page_line_spans"]`` so ``anchor_quote()`` produces
    exact ``SourceSpan.bbox`` coordinates across all parser tiers.
    """
    if not isinstance(doc_dict, dict):
        raise ValueError("doc_dict must be a dictionary exported from DoclingDocument.")

    page_limit = max(1, int(max_pages))
    page_sizes = _extract_page_sizes(doc_dict)
    raw_texts = doc_dict.get("texts") or []
    raw_tables = doc_dict.get("tables") or []

    ref_to_text: dict[str, str] = {}
    for item in raw_texts:
        if isinstance(item, dict) and isinstance(item.get("self_ref"), str):
            ref_to_text[item["self_ref"]] = _clean_text(item.get("text") or item.get("orig") or "")

    # Extract tables with provenance
    all_tables: list[ExtractedTable] = []
    tables_by_page: dict[int, list[ExtractedTable]] = {}
    table_provenance: list[dict[str, Any]] = []

    for tbl_idx, tbl_item in enumerate(raw_tables):
        if not isinstance(tbl_item, dict):
            continue
        prov = _extract_first_prov(tbl_item)
        pno = prov["page_no"] or 1
        headers, rows = _extract_table_grid(tbl_item)
        caption = _resolve_table_caption(tbl_item, ref_to_text)
        xpath = tbl_item.get("self_ref") if isinstance(tbl_item.get("self_ref"), str) else None
        ext_table = ExtractedTable(
            page_no=pno,
            table_index=tbl_idx,
            headers=headers,
            rows=rows,
            caption=caption,
            xpath=xpath,
        )
        all_tables.append(ext_table)
        tables_by_page.setdefault(pno, []).append(ext_table)
        table_provenance.append(
            {
                "table_index": tbl_idx,
                "self_ref": xpath,
                "page_no": prov["page_no"],
                "bbox": list(prov["bbox"]) if prov["bbox"] is not None else None,
                "coord_origin": prov["coord_origin"],
                "charspan": list(prov["charspan"]) if prov["charspan"] is not None else None,
                "caption": caption,
            }
        )

    # Walk text items, tracking exact per-page items + section ownership for deterministic offsets
    # Each entry: (text, bbox, coord_origin, section_idx_or_none, is_heading)
    page_items: dict[
        int,
        list[tuple[str, tuple[float, float, float, float] | None, str | None, int | None, bool]],
    ] = {}
    item_provenance: list[dict[str, Any]] = []
    doc_title: str | None = (
        _clean_text(doc_dict.get("title")) if isinstance(doc_dict.get("title"), str) else None
    )

    section_builders: list[dict[str, Any]] = []
    active_section_idx: int | None = None

    for idx, item in enumerate(raw_texts):
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "text").strip().lower()
        text = _clean_text(item.get("text") or item.get("orig") or "")
        if not text:
            continue

        prov = _extract_first_prov(item)
        pno = prov["page_no"] or 1
        self_ref = item.get("self_ref") if isinstance(item.get("self_ref"), str) else None

        if label == "title" and not doc_title:
            doc_title = text

        is_heading = label in _HEADING_LABELS
        if is_heading:
            raw_level = item.get("level", 1)
            try:
                level = min(max(int(raw_level), 1), 6)
            except (TypeError, ValueError):
                level = 1
            active_section_idx = len(section_builders)
            section_builders.append(
                {
                    "section_id": self_ref or f"sec-{active_section_idx + 1}",
                    "title": text,
                    "level": level,
                    "xpath": self_ref,
                    "page_no": pno,
                    "body_parts": [],
                    "char_start": None,
                    "char_end": None,
                    "native_charspan": prov["charspan"],
                    "native_bbox": prov["bbox"],
                }
            )
        elif label not in _SKIP_BODY_LABELS and active_section_idx is not None:
            section_builders[active_section_idx]["body_parts"].append(text)

        if label not in _SKIP_BODY_LABELS:
            page_items.setdefault(pno, []).append(
                (text, prov["bbox"], prov["coord_origin"], active_section_idx, is_heading)
            )

        active_title = (
            section_builders[active_section_idx]["title"]
            if active_section_idx is not None
            else None
        )
        item_provenance.append(
            {
                "item_index": idx,
                "self_ref": self_ref,
                "label": label,
                "text": text,
                "page_no": prov["page_no"],
                "bbox": list(prov["bbox"]) if prov["bbox"] is not None else None,
                "coord_origin": prov["coord_origin"],
                "charspan": list(prov["charspan"]) if prov["charspan"] is not None else None,
                "char_start": prov["charspan"][0] if prov["charspan"] is not None else None,
                "char_end": prov["charspan"][1] if prov["charspan"] is not None else None,
                "section_path": active_title,
            }
        )

    if not doc_title and isinstance(doc_dict.get("name"), str) and doc_dict["name"].strip():
        doc_title = _clean_text(doc_dict["name"])

    # Determine full page range (union of declared pages, text pages, and table pages)
    page_numbers = sorted(set(page_sizes) | set(page_items) | set(tables_by_page))
    if len(page_numbers) > page_limit:
        raise ValueError(
            f"Docling document has {len(page_numbers)} pages, exceeding guardrail of {page_limit}."
        )
    pages: list[DocumentPage] = []
    full_chunks: list[str] = []
    page_line_spans: dict[str, list[list[float | int]]] = {}
    cursor = 0
    non_ws_total = 0

    for pno in page_numbers:
        if full_chunks:
            cursor += 2  # "\n\n" page separator
        page_start = cursor
        width_pt, height_pt = page_sizes.get(pno, (None, None))
        entries = page_items.get(pno, [])

        local_parts: list[str] = []
        local_spans: list[list[float | int]] = []
        local_cursor = 0
        for text, raw_bbox, coord_origin, sec_idx, is_heading in entries:
            if local_parts:
                local_cursor += 1  # "\n" separator within page
            item_local_start = local_cursor
            item_local_end = item_local_start + len(text)
            local_parts.append(text)
            local_cursor = item_local_end

            if raw_bbox is not None:
                x0, top, x1, bottom = _normalize_bbox_topdown(raw_bbox, coord_origin, height_pt)
                local_spans.append([item_local_start, item_local_end, x0, top, x1, bottom])

            if sec_idx is not None:
                sec_rec = section_builders[sec_idx]
                g_start = page_start + item_local_start
                g_end = page_start + item_local_end
                if is_heading or sec_rec["char_start"] is None:
                    sec_rec["char_start"] = g_start
                    sec_rec["page_no"] = pno
                if sec_rec["char_end"] is None or g_end > sec_rec["char_end"]:
                    sec_rec["char_end"] = g_end

        page_text = "\n".join(local_parts)
        full_chunks.append(page_text)
        cursor = page_start + len(page_text)
        non_ws_total += len(re.sub(r"\s+", "", page_text))
        if local_spans:
            page_line_spans[str(pno)] = local_spans

        pages.append(
            DocumentPage(
                page_no=pno,
                text=page_text,
                char_count=len(page_text),
                char_start=page_start,
                char_end=cursor,
                width_pt=width_pt,
                height_pt=height_pt,
                tables=tables_by_page.get(pno, []),
            )
        )

    full_text = "\n\n".join(full_chunks)

    # Build DocumentSections from exact tracked offsets
    sections: list[DocumentSection] = []
    abstract_text: str | None = None

    for sec in section_builders:
        sec_title: str = sec["title"]
        sec_body = "\n".join(sec["body_parts"])
        if (
            abstract_text is None
            and fold_tr(sec_title.strip(), ascii_fold=False) in _ABSTRACT_TITLES
            and sec_body
        ):
            abstract_text = sec_body

        sections.append(
            DocumentSection(
                section_id=sec["section_id"],
                title=sec_title,
                level=sec["level"],
                text=sec_body,
                xpath=sec["xpath"],
                page_no=sec["page_no"],
                char_start=sec["char_start"],
                char_end=sec["char_end"],
            )
        )

    page_count = len(pages)
    avg_chars = (non_ws_total / page_count) if page_count > 0 else 0.0
    low_density = page_count == 0 or avg_chars < low_text_density_threshold
    warnings: list[str] = []
    if low_density:
        warnings.append(
            f"Low text density detected ({avg_chars:.1f} non-whitespace chars/page across "
            f"{page_count} page(s)); PDF may be scanned and require OCR."
        )

    resolved_doc_id = doc_id or f"doc-docling-{doc_sha256[:12]}"
    return CanonicalDocument(
        doc_id=resolved_doc_id,
        source_id=source_id,
        doc_sha256=doc_sha256,
        parser_backend="docling",
        page_count=page_count,
        pages=pages,
        sections=sections,
        full_text=full_text,
        low_text_density_warning=low_density,
        title=doc_title,
        abstract=abstract_text,
        tables=all_tables,
        metadata={
            "avg_non_ws_chars_per_page": round(avg_chars, 2),
            "item_provenance": item_provenance,
            "table_provenance": table_provenance,
            "page_line_spans": page_line_spans,
        },
        warnings=warnings,
    )


def extract_docling_source_spans(doc: CanonicalDocument) -> list[SourceSpan]:
    """Build validated ``SourceSpan`` objects from Docling item provenance metadata."""
    spans: list[SourceSpan] = []
    raw_items = doc.metadata.get("item_provenance")
    if not isinstance(raw_items, list):
        return spans

    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        raw_bbox = entry.get("bbox")
        bbox: tuple[float, float, float, float] | None = None
        if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
            bbox = (float(raw_bbox[0]), float(raw_bbox[1]), float(raw_bbox[2]), float(raw_bbox[3]))
        raw_cs = entry.get("charspan")
        char_start: int | None = None
        char_end: int | None = None
        if isinstance(raw_cs, (list, tuple)) and len(raw_cs) == 2:
            char_start, char_end = int(raw_cs[0]), int(raw_cs[1])

        spans.append(
            SourceSpan(
                parser_engine="docling",
                doc_sha256=doc.doc_sha256,
                page_no=entry.get("page_no"),
                bbox=bbox,
                char_start=char_start,
                char_end=char_end,
                section_path=entry.get("section_path"),
                xpath=entry.get("self_ref"),
                anchor_status="exact_match",
            )
        )
    return spans


def _export_docling_document(doc_obj: Any) -> dict[str, Any]:
    export_fn = getattr(doc_obj, "export_to_dict", None)
    if callable(export_fn):
        exported = export_fn()
        if isinstance(exported, dict):
            return exported
    model_dump = getattr(doc_obj, "model_dump", None)
    if callable(model_dump):
        exported = model_dump(mode="json")
        if isinstance(exported, dict):
            return exported
    if isinstance(doc_obj, dict):
        return doc_obj
    raise TypeError(f"Unsupported Docling document object: {type(doc_obj).__name__}")


def _check_pdf_file_guardrails(target: Path, *, max_bytes: int, max_pages: int) -> None:
    """Enforce fail-closed file size and PDF page-count bounds before Docling ingestion."""
    byte_limit = max(1, int(max_bytes))
    page_limit = max(1, int(max_pages))
    file_size = target.stat().st_size
    if file_size == 0:
        raise ValueError(f"PDF file is empty: {target.name}")
    if file_size > byte_limit:
        raise ValueError(
            f"PDF file {target.name!r} exceeds maximum allowed size "
            f"({file_size} bytes > {byte_limit} bytes)."
        )

    import pypdfium2 as pdfium

    pdf_doc: Any | None = None
    try:
        pdf_doc = pdfium.PdfDocument(str(target))
        n_pages = len(pdf_doc)
    except Exception:  # noqa: BLE001
        return
    finally:
        if pdf_doc is not None:
            pdf_doc.close()

    if n_pages > page_limit:
        raise ValueError(
            f"PDF {target.name!r} has {n_pages} pages, exceeding guardrail of {page_limit}."
        )


def parse_pdf_docling(
    pdf_path: Path | str,
    *,
    source_id: str | None = None,
    ocr_for_scanned_only: bool = True,
    doc_id: str | None = None,
    max_bytes: int = MAX_PDF_BYTES,
    max_pages: int = MAX_PDF_PAGES,
) -> CanonicalDocument:
    """Parse a PDF using optional Tier 2 IBM Docling ONNX (lazy-imported).

    When ``ocr_for_scanned_only=True`` (default), configures ``PdfPipelineOptions(do_ocr=False)``
    for born-digital PDFs and automatically retries with ``do_ocr=True`` only if low text
    density is detected.
    """
    target = Path(pdf_path)
    if target.is_file():
        _check_pdf_file_guardrails(target, max_bytes=max_bytes, max_pages=max_pages)

    if not is_docling_available():
        raise OptionalDependencyMissingError("docling", extra="parse")

    if not target.is_file():
        raise FileNotFoundError(f"PDF file not found: {target}")

    try:
        from docling.datamodel.base_models import InputFormat  # type: ignore[import-not-found]
        from docling.datamodel.pipeline_options import (  # type: ignore[import-not-found]
            PdfPipelineOptions,
        )
        from docling.document_converter import (  # type: ignore[import-not-found]
            DocumentConverter,
            PdfFormatOption,
        )
    except ImportError as exc:
        raise OptionalDependencyMissingError("docling", extra="parse") from exc

    digest = sha256_file(target)

    def _run_conversion(*, do_ocr: bool) -> CanonicalDocument:
        pipeline_options = PdfPipelineOptions(do_ocr=do_ocr)
        converter = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options),
            }
        )
        result = converter.convert(str(target))
        doc_dict = _export_docling_document(result.document)
        parsed = convert_docling_dict(
            doc_dict,
            source_id=source_id,
            doc_sha256=digest,
            doc_id=doc_id,
            max_pages=max_pages,
        )
        parsed.metadata["filename"] = target.name
        parsed.metadata["ocr_enabled"] = do_ocr
        return parsed

    if ocr_for_scanned_only:
        doc = _run_conversion(do_ocr=False)
        doc.metadata["ocr_fallback_triggered"] = False
        if doc.low_text_density_warning:
            ocr_doc = _run_conversion(do_ocr=True)
            ocr_doc.metadata["ocr_fallback_triggered"] = True
            if len(ocr_doc.full_text.strip()) >= len(doc.full_text.strip()):
                return ocr_doc
            doc.metadata["ocr_fallback_triggered"] = True
        return doc

    doc = _run_conversion(do_ocr=True)
    doc.metadata["ocr_fallback_triggered"] = False
    return doc
