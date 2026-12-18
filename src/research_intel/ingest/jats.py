"""Tier 0 Europe PMC / PMC JATS XML parser with deterministic XPath section anchors."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from lxml import etree

from research_intel.core.io_utils import sha256_bytes
from research_intel.ingest.models import (
    CanonicalDocument,
    DocumentPage,
    DocumentSection,
    ExtractedTable,
)

_WHITESPACE_RE = re.compile(r"\s+")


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
            if thead is not None:
                tr_list = [e for e in thead.iter() if _local_name(e.tag) == "tr"]
                if tr_list:
                    headers = [
                        _elem_text(cell)
                        for cell in tr_list[-1]
                        if _local_name(cell.tag) in {"th", "td"}
                    ]
            tbody = _find_first_by_local(table_el, "tbody")
            row_container = tbody if tbody is not None else table_el
            for tr in row_container.iter():
                if _local_name(tr.tag) != "tr":
                    continue
                if thead is not None and tr in thead.iter():
                    continue
                cells = [
                    _elem_text(cell)
                    for cell in tr
                    if _local_name(cell.tag) in {"td", "th"}
                ]
                if not cells:
                    continue
                is_header_row = all(
                    _local_name(c.tag) == "th"
                    for c in tr
                    if _local_name(c.tag) in {"td", "th"}
                )
                if not headers and is_header_row:
                    headers = cells
                else:
                    rows.append(cells)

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


def _extract_metadata(root: etree._Element) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    for aid in root.iter():
        if _local_name(aid.tag) == "article-id":
            id_type = (aid.get("pub-id-type") or "").strip().lower()
            val = _elem_text(aid)
            if id_type and val:
                meta[id_type] = val
    journal = _find_first_by_local(root, "journal-title")
    if journal is not None:
        jtext = _elem_text(journal)
        if jtext:
            meta["journal_title"] = jtext
    pub_date = _find_first_by_local(root, "pub-date")
    if pub_date is not None:
        year_el = _find_first_by_local(pub_date, "year")
        if year_el is not None and _elem_text(year_el).isdigit():
            meta["year"] = int(_elem_text(year_el))
    return meta


def parse_jats_bytes(
    raw_bytes: bytes,
    *,
    source_id: str | None = None,
    doc_id: str | None = None,
) -> CanonicalDocument:
    """Parse raw Europe PMC / PMC JATS XML bytes into a ``CanonicalDocument``."""
    if not raw_bytes or not raw_bytes.strip():
        raise ValueError("JATS XML payload is empty.")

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
    metadata = _extract_metadata(root)

    title_el = _find_first_by_local(root, "article-title")
    title = _elem_text(title_el) if title_el is not None else None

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
) -> CanonicalDocument:
    """Parse JATS XML from a filesystem path, raw XML string, or raw XML bytes."""
    if isinstance(xml_or_path, bytes):
        return parse_jats_bytes(xml_or_path, source_id=source_id, doc_id=doc_id)
    if isinstance(xml_or_path, Path):
        return parse_jats_file(xml_or_path, source_id=source_id, doc_id=doc_id)
    stripped = xml_or_path.lstrip()
    if stripped.startswith("<"):
        return parse_jats_bytes(xml_or_path.encode("utf-8"), source_id=source_id, doc_id=doc_id)
    return parse_jats_file(Path(xml_or_path), source_id=source_id, doc_id=doc_id)


def parse_jats_file(
    path: Path | str,
    *,
    source_id: str | None = None,
    doc_id: str | None = None,
) -> CanonicalDocument:
    """Read and parse a local JATS XML file into a ``CanonicalDocument``."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"JATS XML file not found: {target}")
    raw = target.read_bytes()
    return parse_jats_bytes(
        raw,
        source_id=source_id,
        doc_id=doc_id or f"doc-jats-{target.stem[:32]}",
    )
