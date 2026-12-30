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


_TEX_DOCUMENT_RE = re.compile(r"\\begin\{document\}(.*?)\\end\{document\}", re.DOTALL)
_FORMULA_TAGS: frozenset[str] = frozenset({"disp-formula", "inline-formula"})
_MML_SKIP_TAGS: frozenset[str] = frozenset({"annotation", "annotation-xml"})
_MML_SPACED_OPS: frozenset[str] = frozenset(
    {
        "=",
        "+",
        "-",
        "\u2212",
        "<",
        ">",
        "\u2264",
        "\u2265",
        "\u2260",
        "\u2248",
        "\u00b1",
        "\u00d7",
        "\u00f7",
        "\u2192",
        "\u2190",
        "\u2194",
        "\u2208",
        "\u2209",
        "\u2282",
        "\u2286",
        "\u2229",
        "\u222a",
        "\u223c",
        "\u221d",
    }
)
_MML_NO_SPACE_BEFORE: frozenset[str] = frozenset({")", "]", "}", ",", ";", ".", ":", "!", "%"})
_MML_NO_SPACE_AFTER: frozenset[str] = frozenset({"(", "[", "{"})
_MAX_MML_DEPTH = 64
_MAX_SERIALIZE_DEPTH = 128


def _clean_tex_math(tex_el: etree._Element) -> str:
    """Extract clean LaTeX from ``<tex-math>``, stripping optional ``\\begin{document}`` wrapper."""
    raw = "".join(tex_el.itertext())
    if not raw or not raw.strip():
        return ""
    m = _TEX_DOCUMENT_RE.search(raw)
    body = m.group(1) if m is not None else raw
    return _clean_text(body)


def _wrap_mml_arg(text: str) -> str:
    return f"({text})" if " " in text else text


def _join_mml_tokens(tokens: list[tuple[str, str]]) -> str:
    """Join MathML presentation tokens with clean spacing around operators and punctuation."""
    if not tokens:
        return ""
    parts: list[str] = []
    prev_tag = ""
    prev_tok = ""
    prev_prev_tok = ""

    for cur_tag, tok in tokens:
        if not tok:
            continue
        if not parts:
            parts.append(tok)
        else:
            needs_space = True
            if tok in _MML_NO_SPACE_BEFORE:
                needs_space = False
            elif prev_tok in _MML_NO_SPACE_AFTER:
                needs_space = False
            elif tok in _MML_SPACED_OPS:
                needs_space = True
            elif prev_tok in _MML_SPACED_OPS:
                is_unary_minus = prev_tok in {"-", "\u2212"} and (
                    not prev_prev_tok
                    or prev_prev_tok in _MML_NO_SPACE_AFTER
                    or prev_prev_tok in _MML_SPACED_OPS
                    or prev_prev_tok in {",", ";"}
                )
                needs_space = not is_unary_minus
            elif prev_tok in {",", ";"}:
                needs_space = True
            elif cur_tag == "mo" and tok in _MML_NO_SPACE_AFTER and prev_tag == "mi":
                needs_space = False
            elif prev_tag == "mtext" or cur_tag == "mtext":
                needs_space = True
            elif (
                prev_tag == "mi"
                and len(prev_tok) == 1
                and cur_tag in {"mi", "msup", "msub", "msubsup"}
                and tok[0].isalpha()
            ):
                needs_space = False
            elif prev_tag == "mn" and cur_tag in {"mi", "msup", "msub", "msubsup"}:
                needs_space = False

            if needs_space:
                parts.append(" ")
            parts.append(tok)

        prev_prev_tok = prev_tok
        prev_tag = cur_tag
        prev_tok = tok

    return _clean_text("".join(parts))


def _render_mml_node(node: etree._Element, *, depth: int = 0) -> str:
    """Recursively normalize a MathML presentation subtree while skipping annotations."""
    if depth >= _MAX_MML_DEPTH:
        return _clean_text("".join(node.itertext()))
    lname = _local_name(node.tag)
    if lname in _MML_SKIP_TAGS:
        return ""

    children = [
        ch
        for ch in node
        if isinstance(ch.tag, str) and _local_name(ch.tag) not in _MML_SKIP_TAGS
    ]

    if lname == "mfrac" and len(children) >= 2:
        num = _render_mml_node(children[0], depth=depth + 1)
        den = _render_mml_node(children[1], depth=depth + 1)
        if num and den:
            return f"{_wrap_mml_arg(num)}/{_wrap_mml_arg(den)}"
        return num or den

    if lname == "msup" and len(children) >= 2:
        base = _render_mml_node(children[0], depth=depth + 1)
        exp = _render_mml_node(children[1], depth=depth + 1)
        if base and exp:
            return f"{base}^{_wrap_mml_arg(exp)}"
        return base or exp

    if lname == "msub" and len(children) >= 2:
        base = _render_mml_node(children[0], depth=depth + 1)
        sub = _render_mml_node(children[1], depth=depth + 1)
        if base and sub:
            return f"{base}_{_wrap_mml_arg(sub)}"
        return base or sub

    if lname == "msubsup" and len(children) >= 3:
        base = _render_mml_node(children[0], depth=depth + 1)
        sub = _render_mml_node(children[1], depth=depth + 1)
        sup = _render_mml_node(children[2], depth=depth + 1)
        out = base
        if sub:
            out = f"{out}_{_wrap_mml_arg(sub)}" if out else sub
        if sup:
            out = f"{out}^{_wrap_mml_arg(sup)}" if out else sup
        return out

    if lname == "munder" and len(children) >= 2:
        base = _render_mml_node(children[0], depth=depth + 1)
        sub = _render_mml_node(children[1], depth=depth + 1)
        if base and sub:
            return f"{base}_{_wrap_mml_arg(sub)}"
        return base or sub

    if lname == "mover" and len(children) >= 2:
        base = _render_mml_node(children[0], depth=depth + 1)
        over = _render_mml_node(children[1], depth=depth + 1)
        if base and over:
            return f"{base}^{_wrap_mml_arg(over)}"
        return base or over

    if lname == "munderover" and len(children) >= 3:
        base = _render_mml_node(children[0], depth=depth + 1)
        sub = _render_mml_node(children[1], depth=depth + 1)
        sup = _render_mml_node(children[2], depth=depth + 1)
        out = base
        if sub:
            out = f"{out}_{_wrap_mml_arg(sub)}" if out else sub
        if sup:
            out = f"{out}^{_wrap_mml_arg(sup)}" if out else sup
        return out

    if lname == "msqrt":
        inner_tokens: list[tuple[str, str]] = [
            (_local_name(ch.tag), _render_mml_node(ch, depth=depth + 1)) for ch in children
        ]
        inner = _join_mml_tokens(inner_tokens) if inner_tokens else _clean_text(node.text)
        return f"sqrt({inner})" if inner else ""

    if lname == "mroot" and len(children) >= 2:
        base = _render_mml_node(children[0], depth=depth + 1)
        idx = _render_mml_node(children[1], depth=depth + 1)
        if base and idx:
            return f"root({idx}, {base})"
        return base or idx

    if lname == "mfenced":
        open_ch = node.get("open", "(")
        close_ch = node.get("close", ")")
        sep_raw = (node.get("separators") or ",").strip()
        rendered_items = [_render_mml_node(ch, depth=depth + 1) for ch in children]
        rendered_items = [item for item in rendered_items if item]
        if not rendered_items:
            return f"{open_ch}{close_ch}"
        if not sep_raw:
            return f"{open_ch}{' '.join(rendered_items)}{close_ch}"
        pieces: list[str] = [rendered_items[0]]
        for idx_i, item in enumerate(rendered_items[1:]):
            sep_ch = sep_raw[min(idx_i, len(sep_raw) - 1)]
            pieces.append(f"{sep_ch} {item}")
        return f"{open_ch}{''.join(pieces)}{close_ch}"

    if not children:
        return _clean_text(node.text)

    tokens: list[tuple[str, str]] = []
    lead = _clean_text(node.text)
    if lead:
        tokens.append((lname, lead))
    for ch in children:
        ch_txt = _render_mml_node(ch, depth=depth + 1)
        if ch_txt:
            tokens.append((_local_name(ch.tag), ch_txt))
        tail = _clean_text(ch.tail)
        if tail:
            tokens.append(("text", tail))
    return _join_mml_tokens(tokens)


def _normalize_mml_math(mml_el: etree._Element) -> str:
    """Normalize a MathML ``<mml:math>`` subtree into clean readable equation text."""
    return _render_mml_node(mml_el, depth=0)


def _extract_formula_representation(
    formula_el: etree._Element,
) -> tuple[str, str, str | None, str | None]:
    """Return ``(eq_text, format, latex_text, label_text)`` for a JATS formula element.

    Prefers ``<tex-math>`` when present (skipping any sibling/alternative ``<mml:math>`` to
    prevent duplicated formula text); falls back to normalized ``<mml:math>``, then plain text.
    """
    label_txt: str | None = None
    for ch in formula_el:
        if _local_name(ch.tag) == "label":
            cand = _clean_text("".join(ch.itertext()))
            if cand:
                label_txt = cand
                break

    tex_el = _find_first_by_local(formula_el, "tex-math")
    if tex_el is not None:
        tex_clean = _clean_tex_math(tex_el)
        if tex_clean:
            return tex_clean, "latex", tex_clean, label_txt

    mml_el = _find_first_by_local(formula_el, "math")
    if mml_el is not None:
        mml_clean = _normalize_mml_math(mml_el)
        if mml_clean:
            return mml_clean, "mathml", None, label_txt

    # Plain-text fallback (e.g. legacy <inline-formula>χ<sup>2</sup></inline-formula>)
    plain_parts: list[str] = []

    def _collect_plain(el: etree._Element, *, is_root: bool = False) -> None:
        ln = _local_name(el.tag)
        if not is_root and ln in {"label", "graphic", "media", "object-id", "tex-math", "math"}:
            if el.tail:
                plain_parts.append(el.tail)
            return
        if el.text:
            plain_parts.append(el.text)
        for sub in el:
            if isinstance(sub.tag, str):
                _collect_plain(sub, is_root=False)
            elif sub.tail:
                plain_parts.append(sub.tail)
        if not is_root and el.tail:
            plain_parts.append(el.tail)

    _collect_plain(formula_el, is_root=True)
    return _clean_text("".join(plain_parts)), "text", None, label_txt


def _elem_edge_whitespace(elem: etree._Element) -> tuple[bool, bool]:
    """Return ``(starts_with_ws, ends_with_ws)`` for raw text fragments inside ``elem``."""
    first_chunk: str | None = None
    last_chunk: str | None = None
    for chunk in elem.itertext():
        if chunk:
            if first_chunk is None:
                first_chunk = chunk
            last_chunk = chunk
    return (
        bool(first_chunk and first_chunk[0].isspace()),
        bool(last_chunk and last_chunk[-1].isspace()),
    )


def _serialize_elem(
    elem: etree._Element,
    *,
    tree: etree._ElementTree | None = None,
    section_title: str | None = None,
    equations_out: list[dict[str, Any]] | None = None,
    citations_out: list[tuple[str, str, int]] | None = None,
) -> str:
    """Serialize an XML element with formula preservation and exact ``<xref>`` offsets."""
    out: list[str] = []
    out_len = 0
    pending_space = False

    def emit_text(raw: str | None) -> None:
        nonlocal out_len, pending_space
        if not raw:
            return
        if raw.isspace():
            if out_len > 0:
                pending_space = True
            return
        starts_ws = raw[0].isspace()
        ends_ws = raw[-1].isspace()
        collapsed = _WHITESPACE_RE.sub(" ", raw.strip())
        if (pending_space or starts_ws) and out_len > 0:
            out.append(" ")
            out_len += 1
        out.append(collapsed)
        out_len += len(collapsed)
        pending_space = ends_ws

    def emit_formula(formula_el: etree._Element) -> None:
        nonlocal out_len, pending_space
        lname = _local_name(formula_el.tag)
        eq_text, fmt, latex_txt, label_txt = _extract_formula_representation(formula_el)
        if equations_out is not None and eq_text:
            equations_out.append(
                {
                    "equation_id": formula_el.get("id"),
                    "kind": "display" if lname == "disp-formula" else "inline",
                    "label": label_txt,
                    "format": fmt,
                    "latex": latex_txt,
                    "text": eq_text,
                    "section": section_title,
                    "xpath": tree.getpath(formula_el) if tree is not None else None,
                }
            )
        rendered = (
            f"{eq_text} {label_txt}".strip()
            if (lname == "disp-formula" and label_txt)
            else eq_text
        )
        if not rendered:
            return
        if lname == "disp-formula":
            if out_len > 0:
                out.append(" ")
                out_len += 1
            out.append(rendered)
            out_len += len(rendered)
            pending_space = True
        else:
            starts_ws, ends_ws = _elem_edge_whitespace(formula_el)
            if (pending_space or starts_ws) and out_len > 0:
                out.append(" ")
                out_len += 1
            out.append(rendered)
            out_len += len(rendered)
            pending_space = ends_ws

    def walk(node: etree._Element, *, is_root: bool, depth: int) -> None:
        nonlocal out_len, pending_space
        if depth >= _MAX_SERIALIZE_DEPTH:
            emit_text("".join(node.itertext()))
            return
        lname = _local_name(node.tag)
        if lname in _FORMULA_TAGS:
            emit_formula(node)
            if not is_root and node.tail:
                emit_text(node.tail)
            return
        if lname == "math":
            mml_txt = _normalize_mml_math(node)
            if mml_txt:
                starts_ws, ends_ws = _elem_edge_whitespace(node)
                if (pending_space or starts_ws) and out_len > 0:
                    out.append(" ")
                    out_len += 1
                out.append(mml_txt)
                out_len += len(mml_txt)
                pending_space = ends_ws
            if not is_root and node.tail:
                emit_text(node.tail)
            return

        if (
            citations_out is not None
            and lname == "xref"
            and (node.get("ref-type") or "").strip().lower() == "bibr"
        ):
            rids = (node.get("rid") or "").split()
            label = _serialize_elem(
                node,
                tree=tree,
                section_title=section_title,
                equations_out=equations_out,
                citations_out=None,
            )
            starts_ws, ends_ws = _elem_edge_whitespace(node)
            if label:
                if (pending_space or starts_ws) and out_len > 0:
                    out.append(" ")
                    out_len += 1
                cit_offset = out_len
                out.append(label)
                out_len += len(label)
                pending_space = ends_ws
            else:
                cit_offset = out_len
            for rid in rids:
                citations_out.append((rid, label, cit_offset))
            if not is_root and node.tail:
                emit_text(node.tail)
            return

        if node.text:
            emit_text(node.text)
        for ch in node:
            if isinstance(ch.tag, str):
                walk(ch, is_root=False, depth=depth + 1)
            elif ch.tail:
                emit_text(ch.tail)
        if not is_root and node.tail:
            emit_text(node.tail)

    walk(elem, is_root=True, depth=0)
    return "".join(out)


def _elem_text(elem: etree._Element) -> str:
    return _serialize_elem(elem)


def _find_first_by_local(root: etree._Element, local: str) -> etree._Element | None:
    for elem in root.iter():
        if _local_name(elem.tag) == local:
            return elem
    return None


def _direct_children_by_local(parent: etree._Element, local: str) -> list[etree._Element]:
    return [child for child in parent if _local_name(child.tag) == local]


def _extract_section_body_with_annotations(
    sec_elem: etree._Element,
    *,
    tree: etree._ElementTree | None = None,
    section_title: str | None = None,
    equations_out: list[dict[str, Any]] | None = None,
) -> tuple[str, list[tuple[str, str, int]]]:
    """Extract section body text, preserving formulas and tracking inline ``<xref>`` offsets."""
    blocks: list[str] = []
    local_citations: list[tuple[str, str, int]] = []
    block_offset = 0
    for child in sec_elem:
        lname = _local_name(child.tag)
        if lname in {"title", "label", "sec", "table-wrap", "fig"}:
            continue
        child_cits: list[tuple[str, str, int]] = []
        text = _serialize_elem(
            child,
            tree=tree,
            section_title=section_title,
            equations_out=equations_out,
            citations_out=child_cits,
        )
        if text:
            if blocks:
                block_offset += 1  # "\n" separator between blocks
            for rid, label, c_off in child_cits:
                local_citations.append((rid, label, block_offset + c_off))
            blocks.append(text)
            block_offset += len(text)
    return "\n".join(blocks), local_citations


def _extract_section_body_text(sec_elem: etree._Element) -> str:
    """Extract paragraph/list text belonging directly to a section (excluding child ``<sec>``)."""
    text, _ = _extract_section_body_with_annotations(sec_elem)
    return text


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
                    "ref_id": ref.get("id")
                    or ref.get("{http://www.w3.org/XML/1998/namespace}id"),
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

    equations: list[dict[str, Any]] = []
    inline_citations: list[dict[str, Any]] = []

    abstract_el = _find_first_by_local(meta_scope, "abstract")
    if abstract_el is None:
        abstract_el = _find_first_by_local(root, "abstract")
    abstract_cits: list[tuple[str, str, int]] = []
    abstract_text = (
        _serialize_elem(
            abstract_el,
            tree=tree,
            section_title="Abstract",
            equations_out=equations,
            citations_out=abstract_cits,
        )
        if abstract_el is not None
        else None
    )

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
        local_citations: list[tuple[str, str, int]] | None = None,
    ) -> None:
        nonlocal cursor
        clean_title = sec_title.strip() or "Untitled Section"
        block = f"{clean_title}\n{sec_text}".strip() if sec_text else clean_title
        if text_chunks:
            cursor += 2  # "\n\n" separator
        start = cursor
        text_chunks.append(block)
        cursor += len(block)
        if local_citations and sec_text:
            body_base = start + len(clean_title) + 1
            for rid, label, local_off in local_citations:
                inline_citations.append(
                    {
                        "rid": rid,
                        "label": label,
                        "section": clean_title,
                        "char_offset": body_base + local_off,
                    }
                )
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
            local_citations=abstract_cits,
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
            clean_sec_title = sec_title.strip() or "Untitled Section"
            sec_body, sec_cits = _extract_section_body_with_annotations(
                sec_el,
                tree=tree,
                section_title=clean_sec_title,
                equations_out=equations,
            )
            append_section(
                sec_title=sec_title,
                sec_text=sec_body,
                level=level,
                xpath=tree.getpath(sec_el),
                section_id=sec_el.get("id"),
                local_citations=sec_cits,
            )
            for child_sec in _direct_children_by_local(sec_el, "sec"):
                walk_sec(child_sec, level + 1)

        if top_secs:
            for sec in top_secs:
                walk_sec(sec, 1)
        else:
            direct_body, direct_cits = _extract_section_body_with_annotations(
                body_el,
                tree=tree,
                section_title="Body",
                equations_out=equations,
            )
            if direct_body:
                append_section(
                    sec_title="Body",
                    sec_text=direct_body,
                    level=1,
                    xpath=tree.getpath(body_el),
                    section_id="body",
                    local_citations=direct_cits,
                )

    if equations:
        metadata["equations"] = equations
    if inline_citations:
        metadata["inline_citations"] = inline_citations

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
