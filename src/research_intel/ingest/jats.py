"""Tier 0 Europe PMC / PMC JATS XML parser with deterministic XPath section anchors."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from lxml import etree

from research_intel.core.io_utils import retry_win_io, sha256_bytes
from research_intel.core.security import has_xml_dtd_or_entity
from research_intel.ingest.models import (
    CanonicalDocument,
    DocumentPage,
    DocumentSection,
    ExtractedTable,
)

MAX_JATS_BYTES: int = 50 * 1024 * 1024  # 50 MiB safety bound
_WHITESPACE_RE = re.compile(r"\s+")
_ENTITY_DECL_RE = re.compile(rb"<!\s*entity\b", re.IGNORECASE)
_XML_BOMS: tuple[bytes, ...] = (
    b"\xff\xfe\x00\x00",
    b"\x00\x00\xfe\xff",
    b"\xef\xbb\xbf",
    b"\xff\xfe",
    b"\xfe\xff",
)


def _has_xml_entity_decl(raw: bytes) -> bool:
    """Return True if raw XML bytes contain a ``<!ENTITY`` declaration (UTF-8/16/32 safe)."""
    stripped = raw
    for bom in _XML_BOMS:
        if stripped.startswith(bom):
            stripped = stripped[len(bom) :]
            break
    return _ENTITY_DECL_RE.search(stripped.replace(b"\x00", b"")) is not None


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


def _extract_section_body_text(sec_elem: etree._Element) -> str:
    """Extract paragraph/list text belonging directly to a section (excluding child ``<sec>``)."""
    blocks: list[str] = []
    for child in sec_elem:
        lname = _local_name(child.tag)
        if lname in {"title", "label", "sec", "table-wrap", "fig"}:
            continue
        text = _elem_text(child)
        if text:
            blocks.append(text)
    return "\n".join(blocks)


_MAX_TABLE_SPAN = 50
_YEAR_RE = re.compile(r"\b((?:18|19|20)\d{2})\b")


def _safe_span_attr(elem: etree._Element, name: str) -> int:
    raw = (elem.get(name) or "").strip()
    if raw.isdigit():
        return min(max(int(raw), 1), _MAX_TABLE_SPAN)
    return 1


def _expand_jats_table_rows(tr_list: list[etree._Element]) -> list[list[str]]:
    """Expand JATS ``<tr>`` rows honoring ``colspan`` and ``rowspan`` attributes safely."""
    grid: list[list[str]] = []
    # active_rowspans[col_idx] = (remaining_rows, cell_text)
    active_rowspans: dict[int, tuple[int, str]] = {}

    def _flush_pending(target_row: list[str], start_col: int) -> int:
        c = start_col
        while c in active_rowspans:
            rem, txt = active_rowspans[c]
            target_row.append(txt)
            if rem <= 1:
                del active_rowspans[c]
            else:
                active_rowspans[c] = (rem - 1, txt)
            c += 1
        return c

    for tr in tr_list:
        cell_els = [c for c in tr if _local_name(c.tag) in {"td", "th"}]
        if not cell_els and not active_rowspans:
            continue
        row: list[str] = []
        col = 0

        for cell in cell_els:
            col = _flush_pending(row, col)
            text = _elem_text(cell)
            colspan = _safe_span_attr(cell, "colspan")
            rowspan = _safe_span_attr(cell, "rowspan")
            for c_off in range(colspan):
                row.append(text if c_off == 0 else "")
                if rowspan > 1:
                    active_rowspans[col + c_off] = (rowspan - 1, text if c_off == 0 else "")
            col += colspan

        col = _flush_pending(row, col)
        if any(row):
            grid.append(row)

    if not grid:
        return []
    width = max(len(r) for r in grid)
    return [r + [""] * (width - len(r)) for r in grid]


def _extract_tables(root: etree._Element, tree: etree._ElementTree) -> list[ExtractedTable]:
    tables: list[ExtractedTable] = []
    idx = 0
    for elem in root.iter():
        if _local_name(elem.tag) != "table-wrap":
            continue
        xpath = tree.getpath(elem)
        caption_parts: list[str] = []
        label_el = _find_first_by_local(elem, "label")
        if label_el is not None:
            label_txt = _elem_text(label_el)
            if label_txt:
                caption_parts.append(label_txt)
        cap_el = _find_first_by_local(elem, "caption")
        if cap_el is not None:
            cap_txt = _elem_text(cap_el)
            if cap_txt:
                caption_parts.append(cap_txt)
        caption = " — ".join(caption_parts) if caption_parts else None

        table_el = _find_first_by_local(elem, "table")
        headers: list[str] = []
        rows: list[list[str]] = []
        if table_el is not None:
            thead = _find_first_by_local(table_el, "thead")
            thead_trs: set[etree._Element] = set(thead.iter()) if thead is not None else set()
            if thead is not None:
                tr_list = [e for e in thead.iter() if _local_name(e.tag) == "tr"]
                if tr_list:
                    expanded_hdrs = _expand_jats_table_rows(tr_list)
                    if len(expanded_hdrs) == 1:
                        headers = expanded_hdrs[0]
                    elif expanded_hdrs:
                        # Combine multi-row parent/child header labels cleanly
                        width = len(expanded_hdrs[0])
                        combined: list[str] = []
                        for col_i in range(width):
                            parts: list[str] = []
                            for r in expanded_hdrs:
                                val = r[col_i].strip()
                                if val and (not parts or parts[-1] != val):
                                    parts.append(val)
                            combined.append(" / ".join(parts))
                        headers = combined

            tbody = _find_first_by_local(table_el, "tbody")
            row_container = tbody if tbody is not None else table_el
            body_trs: list[etree._Element] = []
            for tr in row_container.iter():
                if _local_name(tr.tag) != "tr":
                    continue
                if tr in thead_trs:
                    continue
                body_trs.append(tr)

            if not headers and body_trs:
                first_cells = [c for c in body_trs[0] if _local_name(c.tag) in {"td", "th"}]
                if first_cells and all(_local_name(c.tag) == "th" for c in first_cells):
                    hdr_expanded = _expand_jats_table_rows([body_trs[0]])
                    if hdr_expanded:
                        headers = hdr_expanded[0]
                    body_trs = body_trs[1:]

            rows = _expand_jats_table_rows(body_trs)

        tables.append(
            ExtractedTable(
                page_no=1,
                table_index=idx,
                headers=headers,
                rows=rows,
                caption=caption,
                xpath=xpath,
            )
        )
        idx += 1
    return tables


def _extract_figure_captions(
    root: etree._Element, tree: etree._ElementTree
) -> list[dict[str, Any]]:
    """Extract structured ``<fig>`` captions (id, label, caption, xpath)."""
    figs: list[dict[str, Any]] = []
    for elem in root.iter():
        if _local_name(elem.tag) != "fig":
            continue
        label_el = _find_first_by_local(elem, "label")
        cap_el = _find_first_by_local(elem, "caption")
        label_txt = _elem_text(label_el) if label_el is not None else ""
        cap_txt = _elem_text(cap_el) if cap_el is not None else ""
        combined = " — ".join(p for p in (label_txt, cap_txt) if p)
        if not combined:
            continue
        figs.append(
            {
                "fig_id": elem.get("id"),
                "label": label_txt or None,
                "caption": cap_txt or None,
                "text": combined,
                "xpath": tree.getpath(elem),
            }
        )
    return figs


def _extract_ref_list(root: etree._Element) -> list[dict[str, Any]]:
    """Extract structured bibliography entries from ``<back><ref-list>``."""
    refs: list[dict[str, Any]] = []
    back = next((ch for ch in root if _local_name(ch.tag) == "back"), None)
    search_root = back if back is not None else root
    for ref_list in search_root.iter():
        if _local_name(ref_list.tag) != "ref-list":
            continue
        for ref in _direct_children_by_local(ref_list, "ref"):
            raw = _elem_text(ref)
            if not raw:
                continue
            label_el = _find_first_by_local(ref, "label")
            title_el = _find_first_by_local(ref, "article-title")
            if title_el is None:
                title_el = _find_first_by_local(ref, "source")
            year_el = _find_first_by_local(ref, "year")
            year_val: int | None = None
            if year_el is not None:
                ym = _YEAR_RE.search(_elem_text(year_el))
                if ym:
                    year_val = int(ym.group(1))
            if year_val is None:
                ym = _YEAR_RE.search(raw)
                if ym:
                    year_val = int(ym.group(1))

            doi: str | None = None
            pmid: str | None = None
            for pid in ref.iter():
                if _local_name(pid.tag) != "pub-id":
                    continue
                ptype = (pid.get("pub-id-type") or "").strip().lower()
                pval = _elem_text(pid)
                if ptype == "doi" and pval and doi is None:
                    doi = pval
                elif ptype == "pmid" and pval and pmid is None:
                    pmid = pval

            surname_el = _find_first_by_local(ref, "surname")
            first_author = _elem_text(surname_el) if surname_el is not None else None
            refs.append(
                {
                    "ref_id": ref.get("id"),
                    "label": _elem_text(label_el) if label_el is not None else None,
                    "title": _elem_text(title_el) if title_el is not None else None,
                    "year": year_val,
                    "doi": doi,
                    "pmid": pmid,
                    "first_author": first_author or None,
                    "raw": raw,
                }
            )
    return refs


def _find_front_and_article_meta(
    root: etree._Element,
) -> tuple[etree._Element | None, etree._Element | None]:
    front = next((ch for ch in root if _local_name(ch.tag) == "front"), None)
    if front is None:
        front = _find_first_by_local(root, "front")
    if front is not None:
        article_meta = next((ch for ch in front if _local_name(ch.tag) == "article-meta"), None)
        if article_meta is None:
            article_meta = _find_first_by_local(front, "article-meta")
        return front, article_meta
    return None, _find_first_by_local(root, "article-meta")


def _extract_metadata(root: etree._Element, tree: etree._ElementTree) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    front, article_meta = _find_front_and_article_meta(root)
    meta_scope = (
        article_meta if article_meta is not None else (front if front is not None else root)
    )

    for aid in meta_scope.iter():
        if _local_name(aid.tag) == "article-id":
            id_type = (aid.get("pub-id-type") or "").strip().lower()
            val = _elem_text(aid)
            if id_type and val and id_type not in meta:
                meta[id_type] = val

    journal_scope = front if front is not None else root
    journal_meta = _find_first_by_local(journal_scope, "journal-meta")
    journal = _find_first_by_local(
        journal_meta if journal_meta is not None else journal_scope,
        "journal-title",
    )
    if journal is not None:
        jtext = _elem_text(journal)
        if jtext:
            meta["journal_title"] = jtext

    for pub_date in meta_scope.iter():
        if _local_name(pub_date.tag) != "pub-date":
            continue
        year_el = _find_first_by_local(pub_date, "year")
        if year_el is not None:
            ytext = _elem_text(year_el)
            if ytext.isdigit():
                meta["year"] = int(ytext)
                break

    if article_meta is not None:
        authors: list[str] = []
        for contrib in article_meta.iter():
            if _local_name(contrib.tag) != "contrib":
                continue
            ctype = (contrib.get("contrib-type") or "author").strip().lower()
            if ctype != "author":
                continue
            surname_el = _find_first_by_local(contrib, "surname")
            given_el = _find_first_by_local(contrib, "given-names")
            collab_el = _find_first_by_local(contrib, "collab")
            if surname_el is not None or given_el is not None:
                full = " ".join(
                    p
                    for p in (
                        _elem_text(given_el) if given_el is not None else "",
                        _elem_text(surname_el) if surname_el is not None else "",
                    )
                    if p
                )
                if full:
                    authors.append(full)
            elif collab_el is not None:
                cname = _elem_text(collab_el)
                if cname:
                    authors.append(cname)
        if authors:
            meta["authors"] = authors

    fig_captions = _extract_figure_captions(root, tree)
    if fig_captions:
        meta["figure_captions"] = fig_captions

    parsed_refs = _extract_ref_list(root)
    if parsed_refs:
        meta["parsed_references"] = parsed_refs

    return meta


def parse_jats_bytes(
    raw_bytes: bytes,
    *,
    source_id: str | None = None,
    doc_id: str | None = None,
    max_bytes: int = MAX_JATS_BYTES,
    reject_dtd: bool = False,
) -> CanonicalDocument:
    """Parse raw Europe PMC / PMC JATS XML bytes into a ``CanonicalDocument``."""
    if not raw_bytes or not raw_bytes.strip():
        raise ValueError("JATS XML payload is empty.")
    byte_limit = max(1, int(max_bytes))
    if len(raw_bytes) > byte_limit:
        raise ValueError(
            f"JATS XML payload exceeds maximum allowed size "
            f"({len(raw_bytes)} > {byte_limit} bytes)."
        )
    if _has_xml_entity_decl(raw_bytes):
        raise ValueError(
            "Disallowed XML ENTITY declaration in JATS XML payload "
            "(XXE/billion-laughs protection)."
        )
    if reject_dtd and has_xml_dtd_or_entity(raw_bytes):
        raise ValueError(
            "Disallowed XML DTD or ENTITY declaration in JATS XML payload "
            "(XXE/billion-laughs protection)."
        )

    digest = sha256_bytes(raw_bytes)
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        remove_comments=True,
        huge_tree=False,
    )
    try:
        root = etree.fromstring(raw_bytes, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"Invalid JATS XML: {exc}") from exc

    tree = etree.ElementTree(root)
    metadata = _extract_metadata(root, tree)
    _front, article_meta = _find_front_and_article_meta(root)
    meta_scope = article_meta if article_meta is not None else root

    title_el = _find_first_by_local(meta_scope, "article-title")
    if title_el is None:
        title_el = _find_first_by_local(root, "article-title")
    title = _elem_text(title_el) if title_el is not None else None

    abstract_el = _find_first_by_local(meta_scope, "abstract")
    if abstract_el is None:
        abstract_el = _find_first_by_local(root, "abstract")
    abstract_text = _elem_text(abstract_el) if abstract_el is not None else None

    tables = _extract_tables(root, tree)

    sections: list[DocumentSection] = []
    text_chunks: list[str] = []
    cursor = 0

    def append_section(
        *,
        sec_title: str,
        sec_text: str,
        level: int,
        xpath: str,
        section_id: str | None = None,
    ) -> None:
        nonlocal cursor
        clean_title = sec_title.strip() or "Untitled Section"
        block = f"{clean_title}\n{sec_text}".strip() if sec_text else clean_title
        if text_chunks:
            cursor += 2  # "\n\n" separator
        start = cursor
        text_chunks.append(block)
        cursor += len(block)
        sections.append(
            DocumentSection(
                section_id=section_id,
                title=clean_title,
                level=min(max(level, 1), 6),
                text=sec_text,
                xpath=xpath,
                page_no=1,
                char_start=start,
                char_end=cursor,
            )
        )

    if abstract_el is not None and abstract_text:
        append_section(
            sec_title="Abstract",
            sec_text=abstract_text,
            level=1,
            xpath=tree.getpath(abstract_el),
            section_id=abstract_el.get("id") or "abstract",
        )

    body_el = _find_first_by_local(root, "body")
    if body_el is not None:
        top_secs = _direct_children_by_local(body_el, "sec")

        def walk_sec(sec_el: etree._Element, level: int) -> None:
            title_child = None
            for ch in sec_el:
                if _local_name(ch.tag) == "title":
                    title_child = ch
                    break
            sec_title = _elem_text(title_child) if title_child is not None else (
                sec_el.get("sec-type") or "Section"
            )
            sec_body = _extract_section_body_text(sec_el)
            append_section(
                sec_title=sec_title,
                sec_text=sec_body,
                level=level,
                xpath=tree.getpath(sec_el),
                section_id=sec_el.get("id"),
            )
            for child_sec in _direct_children_by_local(sec_el, "sec"):
                walk_sec(child_sec, level + 1)

        if top_secs:
            for sec in top_secs:
                walk_sec(sec, 1)
        else:
            direct_body = _extract_section_body_text(body_el)
            if direct_body:
                append_section(
                    sec_title="Body",
                    sec_text=direct_body,
                    level=1,
                    xpath=tree.getpath(body_el),
                    section_id="body",
                )

    full_text = "\n\n".join(text_chunks)
    low_density = len(full_text.strip()) < 50
    warnings: list[str] = []
    if low_density:
        warnings.append("JATS XML yielded very low text content (<50 chars).")

    pages: list[DocumentPage] = []
    if full_text or tables:
        pages.append(
            DocumentPage(
                page_no=1,
                text=full_text,
                char_count=len(full_text),
                char_start=0,
                char_end=len(full_text),
                tables=tables,
            )
        )

    resolved_doc_id = doc_id or f"doc-jats-{digest[:12]}"
    return CanonicalDocument(
        doc_id=resolved_doc_id,
        source_id=source_id,
        doc_sha256=digest,
        parser_backend="jats_xml",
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


def parse_jats(
    xml_or_path: str | bytes | Path,
    *,
    source_id: str | None = None,
    doc_id: str | None = None,
    max_bytes: int = MAX_JATS_BYTES,
    reject_dtd: bool = False,
) -> CanonicalDocument:
    """Parse JATS XML from a filesystem path, raw XML string, or raw XML bytes."""
    if isinstance(xml_or_path, bytes):
        return parse_jats_bytes(
            xml_or_path,
            source_id=source_id,
            doc_id=doc_id,
            max_bytes=max_bytes,
            reject_dtd=reject_dtd,
        )
    if isinstance(xml_or_path, Path):
        return parse_jats_file(
            xml_or_path,
            source_id=source_id,
            doc_id=doc_id,
            max_bytes=max_bytes,
            reject_dtd=reject_dtd,
        )
    stripped = xml_or_path.lstrip()
    if stripped.startswith("<"):
        return parse_jats_bytes(
            xml_or_path.encode("utf-8"),
            source_id=source_id,
            doc_id=doc_id,
            max_bytes=max_bytes,
            reject_dtd=reject_dtd,
        )
    return parse_jats_file(
        Path(xml_or_path),
        source_id=source_id,
        doc_id=doc_id,
        max_bytes=max_bytes,
        reject_dtd=reject_dtd,
    )


def parse_jats_file(
    path: Path | str,
    *,
    source_id: str | None = None,
    doc_id: str | None = None,
    max_bytes: int = MAX_JATS_BYTES,
    reject_dtd: bool = False,
) -> CanonicalDocument:
    """Read and parse a local JATS XML file into a ``CanonicalDocument``."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"JATS XML file not found: {target}")
    byte_limit = max(1, int(max_bytes))
    file_size = target.stat().st_size
    if file_size > byte_limit:
        raise ValueError(
            f"JATS XML file {target.name!r} exceeds maximum allowed size "
            f"({file_size} > {byte_limit} bytes)."
        )
    raw = retry_win_io(target.read_bytes)
    return parse_jats_bytes(
        raw,
        source_id=source_id,
        doc_id=doc_id or f"doc-jats-{target.stem[:32]}",
        max_bytes=byte_limit,
        reject_dtd=reject_dtd,
    )
