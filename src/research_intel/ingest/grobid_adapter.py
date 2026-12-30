"""Optional Tier 3 GROBID TEI-XML ingestion adapter (XXE-safe lxml + httpx)."""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from lxml import etree

from research_intel.core.http_transport import (
    build_pinned_httpx_client,
    is_loopback_url,
    uses_pinned_live_transport,
)
from research_intel.core.io_utils import sha256_bytes, sha256_file
from research_intel.core.security import (
    has_xml_dtd_or_entity,
    is_mocked_httpx_client,
    redact_secrets,
    sanitize_url,
    validate_public_http_url,
)
from research_intel.ingest.models import (
    CanonicalDocument,
    DocumentPage,
    DocumentSection,
    ExtractedTable,
)

_WHITESPACE_RE = re.compile(r"\s+")
_YEAR_RE = re.compile(r"\b((?:18|19|20)\d{2})\b")
_LOW_TEXT_MIN_CHARS = 50
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
DEFAULT_MAX_PDF_BYTES: int = 50 * 1024 * 1024  # 50 MiB
DEFAULT_MAX_RESPONSE_BYTES: int = 25 * 1024 * 1024  # 25 MiB


class GrobidServiceError(RuntimeError):
    """Raised when the remote or local GROBID service fails or returns invalid HTTP status."""


def _local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    return _WHITESPACE_RE.sub(" ", raw).strip()


def _elem_text(elem: etree._Element) -> str:
    return _clean_text("".join(elem.itertext()))


def _find_first_by_local(root: etree._Element, local: str) -> etree._Element | None:
    for elem in root.iter():
        if _local_name(elem.tag) == local:
            return elem
    return None


def _direct_children_by_local(parent: etree._Element, local: str) -> list[etree._Element]:
    return [child for child in parent if _local_name(child.tag) == local]


def _parse_grobid_coords(elem: etree._Element) -> dict[int, tuple[float, float, float, float]]:
    """Parse GROBID ``coords="p,x,y,w,h;..."`` into per-page union bboxes ``(x0, top, x1, bot)``."""
    raw = elem.get("coords")
    if not raw:
        return {}
    per_page_boxes: dict[int, list[tuple[float, float, float, float]]] = {}
    for part in raw.split(";"):
        tokens = [tok.strip() for tok in part.split(",")]
        if len(tokens) < 5:
            continue
        if not tokens[0].isdigit():
            continue
        pno = int(tokens[0])
        if pno < 1:
            continue
        try:
            x = float(tokens[1])
            y = float(tokens[2])
            w = float(tokens[3])
            h = float(tokens[4])
        except ValueError:
            continue
        if w < 0 or h < 0:
            continue
        per_page_boxes.setdefault(pno, []).append((x, y, x + w, y + h))

    merged: dict[int, tuple[float, float, float, float]] = {}
    for pno, boxes in per_page_boxes.items():
        merged[pno] = (
            round(min(b[0] for b in boxes), 2),
            round(min(b[1] for b in boxes), 2),
            round(max(b[2] for b in boxes), 2),
            round(max(b[3] for b in boxes), 2),
        )
    return merged


def _extract_coords_page_and_bbox(
    elem: etree._Element | None,
) -> tuple[int | None, tuple[float, float, float, float] | None]:
    if elem is None:
        return None, None
    parsed = _parse_grobid_coords(elem)
    if not parsed:
        # Fallback to page-only integer if partial coords="p" attribute exists
        raw = elem.get("coords")
        if raw:
            first_tok = raw.split(";")[0].split(",")[0].strip()
            if first_tok.isdigit() and int(first_tok) >= 1:
                return int(first_tok), None
        return None, None
    first_page = min(parsed)
    return first_page, parsed[first_page]


def _extract_coords_page(elem: etree._Element) -> int | None:
    page_no, _ = _extract_coords_page_and_bbox(elem)
    return page_no


def _extract_header_metadata(root: etree._Element) -> tuple[str | None, dict[str, Any]]:
    meta: dict[str, Any] = {}
    header = _find_first_by_local(root, "teiHeader")
    if header is None:
        return None, meta

    title: str | None = None
    title_stmt = _find_first_by_local(header, "titleStmt")
    if title_stmt is not None:
        for t_el in title_stmt.iter():
            if _local_name(t_el.tag) == "title":
                cand = _elem_text(t_el)
                if cand:
                    if (t_el.get("type") or "").lower() == "main":
                        title = cand
                        break
                    if title is None:
                        title = cand

    if title is None:
        analytic = _find_first_by_local(header, "analytic")
        if analytic is not None:
            for t_el in analytic.iter():
                if _local_name(t_el.tag) == "title":
                    cand = _elem_text(t_el)
                    if cand:
                        title = cand
                        break

    # Extract authors from analytic/author/persName
    authors: list[str] = []
    analytic_el = _find_first_by_local(header, "analytic")
    search_root = analytic_el if analytic_el is not None else header
    for author_el in search_root.iter():
        if _local_name(author_el.tag) != "author":
            continue
        pers = _find_first_by_local(author_el, "persName")
        if pers is not None:
            forenames = [
                txt
                for el in pers
                if _local_name(el.tag) == "forename" and (txt := _elem_text(el))
            ]
            surnames = [
                txt
                for el in pers
                if _local_name(el.tag) == "surname" and (txt := _elem_text(el))
            ]
            full_name = " ".join([*forenames, *surnames]).strip()
            if full_name:
                authors.append(full_name)
    if authors:
        meta["authors"] = authors

    # Identifiers (<idno type="DOI">, arXiv, PMID, etc.)
    for idno in header.iter():
        if _local_name(idno.tag) != "idno":
            continue
        id_type = (idno.get("type") or "").strip().lower()
        val = _elem_text(idno)
        if id_type and val and id_type not in meta:
            meta[id_type] = val

    # Publication year
    for date_el in header.iter():
        if _local_name(date_el.tag) != "date":
            continue
        when = date_el.get("when") or _elem_text(date_el)
        m = _YEAR_RE.search(when)
        if m:
            meta["year"] = int(m.group(1))
            break

    # Journal / container title (<monogr><title>)
    monogr = _find_first_by_local(header, "monogr")
    if monogr is not None:
        for t_el in monogr:
            if _local_name(t_el.tag) == "title":
                jtitle = _elem_text(t_el)
                if jtitle:
                    meta["journal_title"] = jtitle
                    break

    return title, meta


def _local_xpath(elem: etree._Element) -> str:
    """Build a deterministic local-name XPath (namespace-safe, avoiding lxml ``/*/*``)."""
    parts: list[str] = []
    current: etree._Element | None = elem
    while current is not None:
        lname = _local_name(current.tag)
        parent = current.getparent()
        if parent is None:
            parts.append(lname)
            break
        same_siblings = [ch for ch in parent if _local_name(ch.tag) == lname]
        if len(same_siblings) > 1:
            idx = same_siblings.index(current) + 1
            parts.append(f"{lname}[{idx}]")
        else:
            parts.append(lname)
        current = parent
    return "/" + "/".join(reversed(parts))


def _extract_tei_tables(root: etree._Element) -> list[ExtractedTable]:
    tables: list[ExtractedTable] = []
    idx = 0

    for fig_el in root.iter():
        lname = _local_name(fig_el.tag)
        if lname != "figure":
            continue
        if (fig_el.get("type") or "").strip().lower() != "table":
            continue

        table_el = _find_first_by_local(fig_el, "table")
        if table_el is None:
            continue

        caption_parts: list[str] = []
        for cap_tag in ("label", "head", "figDesc"):
            cap_el = _find_first_by_local(fig_el, cap_tag)
            if cap_el is not None:
                txt = _elem_text(cap_el)
                if txt and txt not in caption_parts:
                    caption_parts.append(txt)
        caption = " — ".join(caption_parts) if caption_parts else None

        headers: list[str] = []
        rows: list[list[str]] = []
        for row_el in table_el.iter():
            if _local_name(row_el.tag) != "row":
                continue
            cell_els = [c for c in row_el if _local_name(c.tag) == "cell"]
            if not cell_els:
                continue
            cells = [_elem_text(c) for c in cell_els]
            if not any(cells):
                continue
            row_is_label = (row_el.get("role") or "").lower() == "label" or all(
                (c.get("role") or "").lower() == "label" for c in cell_els
            )
            if not headers and row_is_label:
                headers = cells
            else:
                rows.append(cells)

        if not headers and rows:
            headers = rows[0]
            rows = rows[1:]

        page_no = _extract_coords_page(table_el) or _extract_coords_page(fig_el) or 1
        tables.append(
            ExtractedTable(
                page_no=page_no,
                table_index=idx,
                headers=headers,
                rows=rows,
                caption=caption,
                xpath=_local_xpath(fig_el),
            )
        )
        idx += 1

    return tables


def _extract_tei_figure_captions(root: etree._Element) -> list[dict[str, Any]]:
    """Extract non-table ``<figure>`` captions from GROBID TEI-XML."""
    figs: list[dict[str, Any]] = []
    for fig_el in root.iter():
        if _local_name(fig_el.tag) != "figure":
            continue
        if (fig_el.get("type") or "").strip().lower() == "table":
            continue
        parts: list[str] = []
        for cap_tag in ("label", "head", "figDesc"):
            cap_el = _find_first_by_local(fig_el, cap_tag)
            if cap_el is not None:
                txt = _elem_text(cap_el)
                if txt and txt not in parts:
                    parts.append(txt)
        if not parts:
            continue
        page_no, bbox = _extract_coords_page_and_bbox(fig_el)
        figs.append(
            {
                "fig_id": fig_el.get("{http://www.w3.org/XML/1998/namespace}id")
                or fig_el.get("id"),
                "page_no": page_no,
                "bbox": list(bbox) if bbox is not None else None,
                "text": " — ".join(parts),
                "xpath": _local_xpath(fig_el),
            }
        )
    return figs


def _extract_tei_references(root: etree._Element) -> list[dict[str, Any]]:
    """Extract structured bibliography entries from ``<back><listBibl><biblStruct>``."""
    refs: list[dict[str, Any]] = []
    back = _find_first_by_local(root, "back")
    if back is None:
        return refs
    for bibl in back.iter():
        if _local_name(bibl.tag) != "biblStruct":
            continue
        raw = _elem_text(bibl)
        if not raw:
            continue
        title_el = None
        analytic = _find_first_by_local(bibl, "analytic")
        if analytic is not None:
            title_el = _find_first_by_local(analytic, "title")
        if title_el is None:
            monogr = _find_first_by_local(bibl, "monogr")
            if monogr is not None:
                title_el = _find_first_by_local(monogr, "title")

        doi: str | None = None
        for idno in bibl.iter():
            if (
                _local_name(idno.tag) == "idno"
                and (idno.get("type") or "").strip().lower() == "doi"
            ):
                val = _elem_text(idno)
                if val:
                    doi = val
                    break

        year: int | None = None
        for date_el in bibl.iter():
            if _local_name(date_el.tag) != "date":
                continue
            when = date_el.get("when") or _elem_text(date_el)
            ym = _YEAR_RE.search(when)
            if ym:
                year = int(ym.group(1))
                break

        surname_el = _find_first_by_local(bibl, "surname")
        first_author = _elem_text(surname_el) if surname_el is not None else None
        refs.append(
            {
                "ref_id": bibl.get("{http://www.w3.org/XML/1998/namespace}id") or bibl.get("id"),
                "title": _elem_text(title_el) if title_el is not None else None,
                "year": year,
                "doi": doi,
                "first_author": first_author or None,
                "raw": raw,
            }
        )
    return refs


def _extract_div_blocks(
    div_el: etree._Element,
) -> list[tuple[str, int | None, tuple[float, float, float, float] | None]]:
    """Extract direct non-head/non-div/non-figure blocks with per-block GROBID ``coords``."""
    blocks: list[tuple[str, int | None, tuple[float, float, float, float] | None]] = []
    for child in div_el:
        lname = _local_name(child.tag)
        if lname in {"head", "div", "figure"}:
            continue
        txt = _elem_text(child)
        if txt:
            pno, bbox = _extract_coords_page_and_bbox(child)
            blocks.append((txt, pno, bbox))
    return blocks


def _heading_level_from_head(head_el: etree._Element | None, fallback_level: int) -> int:
    if head_el is not None:
        num = (head_el.get("n") or "").strip().rstrip(".")
        if num and all(part.isdigit() for part in num.split(".")):
            return min(max(num.count(".") + 1, 1), 6)
    return min(max(fallback_level, 1), 6)


def parse_tei_xml(
    tei_xml: str | bytes,
    *,
    source_id: str | None = None,
    doc_sha256: str | None = None,
    doc_id: str | None = None,
    reject_dtd: bool = False,
) -> CanonicalDocument:
    """Parse GROBID TEI-XML safely (XXE-disabled lxml) into a multi-page CanonicalDocument."""
    raw_bytes = tei_xml.encode("utf-8") if isinstance(tei_xml, str) else tei_xml
    if not raw_bytes or not raw_bytes.strip():
        raise ValueError("GROBID TEI-XML payload is empty.")
    if reject_dtd and has_xml_dtd_or_entity(raw_bytes):
        raise ValueError(
            "Disallowed XML DTD or ENTITY declaration in GROBID TEI-XML payload "
            "(XXE/billion-laughs protection)."
        )

    digest = doc_sha256 or sha256_bytes(raw_bytes)
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        dtd_validation=False,
        load_dtd=False,
        remove_comments=True,
        huge_tree=False,
    )
    try:
        root = etree.fromstring(raw_bytes, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"Invalid GROBID TEI-XML: {exc}") from exc

    title, metadata = _extract_header_metadata(root)
    tables = _extract_tei_tables(root)
    tables_by_page: dict[int, list[ExtractedTable]] = {}
    for tbl in tables:
        tables_by_page.setdefault(tbl.page_no or 1, []).append(tbl)

    fig_captions = _extract_tei_figure_captions(root)
    if fig_captions:
        metadata["figure_captions"] = fig_captions
    parsed_refs = _extract_tei_references(root)
    if parsed_refs:
        metadata["parsed_references"] = parsed_refs

    section_builders: list[dict[str, Any]] = []
    section_coord_pages: dict[str, int] = {}
    # page_items[page_no] = list of (text, bbox, section_idx, is_heading)
    page_items: dict[
        int, list[tuple[str, tuple[float, float, float, float] | None, int, bool]]
    ] = {}

    def register_section(
        *,
        sec_title: str,
        blocks: list[tuple[str, int | None, tuple[float, float, float, float] | None]],
        level: int,
        xpath: str,
        section_id: str | None = None,
        head_page: int | None = None,
        head_bbox: tuple[float, float, float, float] | None = None,
    ) -> None:
        clean_title = sec_title.strip() or "Untitled Section"
        sec_idx = len(section_builders)
        sec_id = section_id or f"sec-{sec_idx + 1}"

        resolved_sec_page = head_page
        if resolved_sec_page is None:
            for _txt, bpno, _bb in blocks:
                if bpno is not None:
                    resolved_sec_page = bpno
                    break
        if resolved_sec_page is not None:
            section_coord_pages[sec_id] = resolved_sec_page
        effective_sec_page = resolved_sec_page or 1

        sec_text = "\n".join(b_txt for b_txt, _p, _bb in blocks)
        section_builders.append(
            {
                "section_id": sec_id,
                "title": clean_title,
                "level": min(max(level, 1), 6),
                "text": sec_text,
                "xpath": xpath,
                "page_no": effective_sec_page,
                "char_start": None,
                "char_end": None,
            }
        )

        # Register heading line on section's page
        page_items.setdefault(effective_sec_page, []).append(
            (clean_title, head_bbox, sec_idx, True)
        )
        # Register each body paragraph on its own coords page (falling back to section page)
        for b_txt, bpno, b_bbox in blocks:
            target_page = bpno or effective_sec_page
            page_items.setdefault(target_page, []).append((b_txt, b_bbox, sec_idx, False))

    # Abstract from <profileDesc><abstract>
    abstract_el = _find_first_by_local(root, "abstract")
    abstract_text: str | None = None
    if abstract_el is not None:
        abs_p_els = [el for el in abstract_el.iter() if _local_name(el.tag) == "p"]
        abs_blocks: list[tuple[str, int | None, tuple[float, float, float, float] | None]] = []
        for p_el in abs_p_els:
            ptxt = _elem_text(p_el)
            if ptxt:
                ppno, pbbox = _extract_coords_page_and_bbox(p_el)
                abs_blocks.append((ptxt, ppno, pbbox))
        if not abs_blocks:
            fallback_abs = _elem_text(abstract_el)
            if fallback_abs:
                apno, abbox = _extract_coords_page_and_bbox(abstract_el)
                abs_blocks.append((fallback_abs, apno, abbox))
        if abs_blocks:
            abstract_text = "\n".join(b[0] for b in abs_blocks)
            abs_head_p, abs_head_bb = _extract_coords_page_and_bbox(abstract_el)
            register_section(
                sec_title="Abstract",
                blocks=abs_blocks,
                level=1,
                xpath=_local_xpath(abstract_el),
                section_id="abstract",
                head_page=abs_head_p,
                head_bbox=abs_head_bb,
            )

    # Body sections from <text><body><div>
    body_el = _find_first_by_local(root, "body")
    if body_el is not None:
        top_divs = _direct_children_by_local(body_el, "div")

        def walk_div(div_el: etree._Element, depth: int) -> None:
            head_el = next((ch for ch in div_el if _local_name(ch.tag) == "head"), None)
            if head_el is not None:
                raw_n = (head_el.get("n") or "").strip()
                head_txt = _elem_text(head_el)
                if raw_n and not head_txt.startswith(raw_n):
                    sec_title = f"{raw_n} {head_txt}".strip()
                else:
                    sec_title = head_txt or raw_n or "Section"
            else:
                sec_title = "Body Section"
            level = _heading_level_from_head(head_el, depth)
            div_blocks = _extract_div_blocks(div_el)
            head_page, head_bbox = _extract_coords_page_and_bbox(head_el)
            if head_page is None:
                div_page, div_bbox = _extract_coords_page_and_bbox(div_el)
                head_page = div_page
                if head_bbox is None:
                    head_bbox = div_bbox

            xml_id = div_el.get("{http://www.w3.org/XML/1998/namespace}id") or div_el.get("id")
            if div_blocks or head_el is not None:
                register_section(
                    sec_title=sec_title,
                    blocks=div_blocks,
                    level=level,
                    xpath=_local_xpath(div_el),
                    section_id=xml_id,
                    head_page=head_page,
                    head_bbox=head_bbox,
                )
            for child_div in _direct_children_by_local(div_el, "div"):
                walk_div(child_div, depth + 1)

        if top_divs:
            for div in top_divs:
                walk_div(div, 1)
        else:
            direct_blocks = _extract_div_blocks(body_el)
            if direct_blocks:
                bp, bb = _extract_coords_page_and_bbox(body_el)
                register_section(
                    sec_title="Body",
                    blocks=direct_blocks,
                    level=1,
                    xpath=_local_xpath(body_el),
                    section_id="body",
                    head_page=bp,
                    head_bbox=bb,
                )

    if section_coord_pages:
        metadata["section_coord_pages"] = section_coord_pages

    # Assemble true per-page DocumentPages and compact page_line_spans for anchor_quote()
    page_numbers = sorted(set(page_items) | set(tables_by_page))
    pages: list[DocumentPage] = []
    full_chunks: list[str] = []
    page_line_spans: dict[str, list[list[float | int]]] = {}
    cursor = 0

    for pno in page_numbers:
        if full_chunks:
            cursor += 2  # "\n\n" page separator
        page_start = cursor
        entries = page_items.get(pno, [])

        local_parts: list[str] = []
        local_spans: list[list[float | int]] = []
        local_cursor = 0
        for txt, bbox, sec_idx, is_heading in entries:
            if local_parts:
                local_cursor += 1  # "\n" block separator within page
            l_start = local_cursor
            l_end = l_start + len(txt)
            local_parts.append(txt)
            local_cursor = l_end

            if bbox is not None:
                local_spans.append([l_start, l_end, bbox[0], bbox[1], bbox[2], bbox[3]])

            sec_rec = section_builders[sec_idx]
            g_start = page_start + l_start
            g_end = page_start + l_end
            if is_heading or sec_rec["char_start"] is None:
                sec_rec["char_start"] = g_start
                sec_rec["page_no"] = pno
            if sec_rec["char_end"] is None or g_end > sec_rec["char_end"]:
                sec_rec["char_end"] = g_end

        page_text = "\n".join(local_parts)
        full_chunks.append(page_text)
        cursor = page_start + len(page_text)
        if local_spans:
            page_line_spans[str(pno)] = local_spans

        pages.append(
            DocumentPage(
                page_no=pno,
                text=page_text,
                char_count=len(page_text),
                char_start=page_start,
                char_end=cursor,
                tables=tables_by_page.get(pno, []),
            )
        )

    if page_line_spans:
        metadata["page_line_spans"] = page_line_spans

    sections: list[DocumentSection] = [
        DocumentSection(
            section_id=sec["section_id"],
            title=sec["title"],
            level=sec["level"],
            text=sec["text"],
            xpath=sec["xpath"],
            page_no=sec["page_no"],
            char_start=sec["char_start"],
            char_end=sec["char_end"],
        )
        for sec in section_builders
    ]

    full_text = "\n\n".join(full_chunks)
    low_density = len(full_text.strip()) < _LOW_TEXT_MIN_CHARS
    warnings: list[str] = []
    if low_density:
        warnings.append("GROBID TEI-XML yielded very low text content (<50 chars).")

    resolved_doc_id = doc_id or f"doc-grobid-{digest[:12]}"
    return CanonicalDocument(
        doc_id=resolved_doc_id,
        source_id=source_id,
        doc_sha256=digest,
        parser_backend="grobid",
        page_count=len(pages),
        pages=pages,
        sections=sections,
        full_text=full_text,
        low_text_density_warning=low_density,
        title=title,
        abstract=abstract_text,
        tables=tables,
        metadata=metadata,
        warnings=warnings,
    )


def parse_grobid_tei_bytes(
    tei_bytes: bytes | str,
    *,
    source_id: str | None = None,
    doc_sha256: str | None = None,
    doc_id: str | None = None,
    reject_dtd: bool = True,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
) -> CanonicalDocument:
    """Parse GROBID TEI-XML bytes into a ``CanonicalDocument`` with DTD/ENTITY hardening.

    Enforces a strict byte-size ceiling and fail-closed ``<!DOCTYPE`` / ``<!ENTITY``
    rejection by default (``reject_dtd=True``) before handing bytes to the XXE-safe
    ``lxml`` parser.
    """
    raw_bytes = tei_bytes.encode("utf-8") if isinstance(tei_bytes, str) else bytes(tei_bytes)
    if not raw_bytes or not raw_bytes.strip():
        raise ValueError("GROBID TEI-XML payload is empty.")
    bound = max(1024, int(max_bytes))
    if len(raw_bytes) > bound:
        raise ValueError(
            f"GROBID TEI-XML payload exceeds maximum allowed size "
            f"({len(raw_bytes)} > {bound} bytes)."
        )
    return parse_tei_xml(
        raw_bytes,
        source_id=source_id,
        doc_sha256=doc_sha256,
        doc_id=doc_id,
        reject_dtd=reject_dtd,
    )


def validate_grobid_url(
    url: str,
    *,
    allow_non_loopback: bool = False,
    check_dns: bool = True,
    dns_resolver: Callable[..., Any] | None = None,
) -> str:
    """Validate GROBID base URL (loopback-only by default, anti-SSRF, no creds/query/fragment)."""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("GROBID URL must not be empty.")
    parts = urllib.parse.urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(
            f"Invalid GROBID URL scheme (expected http:// or https://): {sanitize_url(url)!r}"
        )
    if parts.username is not None or parts.password is not None:
        raise ValueError("GROBID URL must not contain embedded user credentials.")
    if parts.query or parts.fragment or "?" in cleaned or "#" in cleaned:
        raise ValueError("GROBID base URL must not contain query parameters or fragments.")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("GROBID URL is missing a valid hostname.")

    if not allow_non_loopback:
        if host not in _LOOPBACK_HOSTS:
            raise ValueError(
                f"Blocked non-loopback GROBID host {host!r} (SSRF protection). "
                "Use localhost/127.0.0.1/::1 or explicitly set allow_non_loopback=True with HTTPS."
            )
    else:
        if host not in _LOOPBACK_HOSTS:
            if scheme != "https":
                raise ValueError(
                    "Non-loopback GROBID endpoints require HTTPS (allow_non_loopback=True)."
                )
            validate_public_http_url(
                cleaned,
                allowed_schemes=("https",),
                check_dns=check_dns,
                dns_resolver=dns_resolver,
            )

    return urllib.parse.urlunsplit((scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def parse_pdf_grobid(
    pdf_path: Path | str,
    *,
    source_id: str | None = None,
    grobid_url: str = "http://localhost:8070",
    timeout: float = 60.0,
    doc_id: str | None = None,
    consolidate_header: bool = False,
    client: httpx.Client | None = None,
    allow_non_loopback: bool = False,
    max_pdf_bytes: int = DEFAULT_MAX_PDF_BYTES,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    check_dns: bool | None = None,
    dns_resolver: Callable[..., Any] | None = None,
) -> CanonicalDocument:
    """POST a local PDF to GROBID ``/api/processFulltextDocument`` and parse its TEI-XML."""
    # Synchronously validate scheme, credentials, query/fragment, loopback policy, and IP literals.
    base = validate_grobid_url(
        grobid_url,
        allow_non_loopback=allow_non_loopback,
        check_dns=False,
    )

    target = Path(pdf_path)
    if not target.is_file():
        raise FileNotFoundError(f"PDF file not found: {target.name}")
    pdf_size = target.stat().st_size
    if pdf_size > max_pdf_bytes:
        raise ValueError(
            f"PDF file exceeds maximum upload size for GROBID ({pdf_size} > {max_pdf_bytes} bytes)."
        )

    endpoint = f"{base}/api/processFulltextDocument"
    safe_endpoint = sanitize_url(endpoint)
    digest = sha256_file(target)
    pdf_bytes = target.read_bytes()

    files = {"input": (target.name, pdf_bytes, "application/pdf")}
    form_data = {
        "consolidateHeader": "1" if consolidate_header else "0",
        "teiCoordinates": "head,p,table",
    }
    headers = {"Accept": "application/xml"}

    def _maybe_precheck_dns(active_client: httpx.Client) -> None:
        if uses_pinned_live_transport(active_client):
            return
        should_check_dns = (
            check_dns
            if check_dns is not None
            else (dns_resolver is not None or not is_mocked_httpx_client(active_client))
        )
        if should_check_dns:
            validate_grobid_url(
                grobid_url,
                allow_non_loopback=allow_non_loopback,
                check_dns=True,
                dns_resolver=dns_resolver,
            )

    def _post_bounded(http_client: httpx.Client) -> tuple[int, bytes]:
        _maybe_precheck_dns(http_client)
        with http_client.stream(
            "POST",
            endpoint,
            files=files,
            data=form_data,
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
        ) as resp:
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > max_response_bytes:
                    raise GrobidServiceError(
                        f"GROBID response from {safe_endpoint} exceeded maximum size "
                        f"({max_response_bytes} bytes)."
                    )
                chunks.append(chunk)
            return resp.status_code, b"".join(chunks)

    try:
        if client is not None:
            status_code, response_bytes = _post_bounded(client)
        else:
            with build_pinned_httpx_client(
                allow_loopback=is_loopback_url(endpoint),
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
                dns_resolver=dns_resolver,
            ) as http_client:
                status_code, response_bytes = _post_bounded(http_client)
    except httpx.HTTPError as exc:
        raise GrobidServiceError(
            redact_secrets(f"Failed to contact GROBID endpoint {safe_endpoint}: {exc}")
        ) from exc

    if 300 <= status_code < 400:
        raise GrobidServiceError(
            f"GROBID endpoint {safe_endpoint} returned HTTP {status_code} redirect "
            "(redirects are disabled for SSRF safety)."
        )
    if status_code != 200:
        raise GrobidServiceError(
            f"GROBID endpoint {safe_endpoint} returned HTTP {status_code}."
        )

    doc = parse_tei_xml(
        response_bytes,
        source_id=source_id,
        doc_sha256=digest,
        doc_id=doc_id or f"doc-grobid-{digest[:12]}",
    )
    doc.metadata["filename"] = target.name
    doc.metadata["grobid_endpoint"] = safe_endpoint
    return doc
