"""Structured Markdown -> academic DOCX builder (neutral RI styles, fixed institution_aliases)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from research_intel.core.io_utils import read_text_utf8
from research_intel.core.workspace import Workspace
from research_intel.export.bib_csl import (
    CitationStyle,
    format_entry_apa,
    format_entry_tubitak,
    match_cited_sources,
)
from research_intel.export.docx_writer import (
    FONT,
    STYLE_BODY,
    STYLE_REFERENCE,
    TEXT_WIDTH_CM,
    SectionWriter,
    add_inline_runs,
    ensure_styles,
)
from research_intel.schemas.catalog import SourceCatalog
from research_intel.schemas.common import Locale

_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.*)$")
_FIGURE_RE = re.compile(r"^!\[(.+)\]\((.+?)\)(?:\{width=([\d.]+)\})?$")
_BULLET_RE = re.compile(r"^[-*]\s+(.*)$")
_NUMBERED_RE = re.compile(r"^(\d+)\.\s+(.*)$")


def _add_complex_field(paragraph: Any, instr: str, placeholder: str = "") -> None:
    """Insert a Word complex field (e.g., ``TOC``, ``PAGE``)."""
    run = paragraph.add_run()
    for kind, text in (
        ("begin", None),
        ("instr", instr),
        ("separate", None),
        ("text", placeholder),
        ("end", None),
    ):
        if kind == "instr":
            el = OxmlElement("w:instrText")
            el.set(qn("xml:space"), "preserve")
            el.text = text
            run._r.append(el)
        elif kind == "text":
            t = OxmlElement("w:t")
            t.text = text
            run._r.append(t)
        else:
            el = OxmlElement("w:fldChar")
            el.set(qn("w:fldCharType"), kind)
            run._r.append(el)


def setup_document(doc: Any, *, font: str = FONT) -> None:
    """Configure A4 layout, 2.5 cm margins, neutral RI styles, clean fonts, and footer page no."""
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
    for side in ("top_margin", "bottom_margin", "left_margin", "right_margin"):
        setattr(sec, side, Cm(2.5))

    normal = doc.styles["Normal"]
    normal.font.name, normal.font.size = font, Pt(11)
    normal.element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), font)

    ensure_styles(doc, font=font)

    sizes = {"Heading 1": 14, "Heading 2": 12, "Heading 3": 11}
    for name, size in sizes.items():
        st = doc.styles[name]
        st.font.name, st.font.size, st.font.bold = font, Pt(size), True
        st.font.color.rgb = RGBColor(0x1F, 0x3A, 0x5F)
        rf = st.element.get_or_add_rPr().get_or_add_rFonts()
        for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
            rf.set(qn(attr), font)
        pf = st.paragraph_format
        pf.space_before = Pt(14 if name == "Heading 1" else 10)
        pf.space_after = Pt(6)
        pf.keep_with_next = True

    for name in ("List Bullet", "List Number"):
        st = doc.styles[name]
        st.font.name, st.font.size = font, Pt(11)
        st.paragraph_format.space_after = Pt(3)

    # Strip theme font overrides so Arial renders consistently across Word and LibreOffice
    styles_root = doc.styles.element
    for rf in styles_root.iter(qn("w:rFonts")):
        for attr in list(rf.attrib):
            if "theme" in attr.lower():
                del rf.attrib[attr]
        for attr in ("w:ascii", "w:hAnsi", "w:cs"):
            if rf.get(qn(attr)) is None:
                rf.set(qn(attr), font)

    footer = sec.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _add_complex_field(footer, " PAGE ", "1")


def _render_cover(doc: Any, meta: dict[str, Any]) -> None:
    for _ in range(6):
        doc.add_paragraph()
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run(str(meta.get("title", "")))
    r.bold, r.font.size = True, Pt(18)
    r.font.color.rgb = RGBColor(0x1F, 0x3A, 0x5F)
    if meta.get("subtitle"):
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(12)
        p.add_run(str(meta["subtitle"])).font.size = Pt(13)
    for _ in range(8):
        doc.add_paragraph()
    for line in meta.get("meta", []):
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_after = Pt(2)
        add_inline_runs(p, str(line))
    doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)


def parse_frontmatter(lines: list[str]) -> tuple[dict[str, Any], list[str]]:
    """Parse optional YAML-like ``---`` cover frontmatter block."""
    if not lines or lines[0].strip() != "---":
        return {}, lines
    meta: dict[str, Any] = {"meta": []}
    idx = 1
    while idx < len(lines) and lines[idx].strip() != "---":
        key, _, val = lines[idx].partition(":")
        k = key.strip()
        if k == "meta":
            meta["meta"].append(val.strip())
        elif k:
            meta[k] = val.strip()
        idx += 1
    if idx >= len(lines):
        return {}, lines
    return meta, lines[idx + 1 :]


def _parse_pipe_table_block(lines: list[str]) -> tuple[list[str], list[list[str]]]:
    raw_rows: list[list[str]] = []
    for ln in lines:
        if _TABLE_SEP_RE.match(ln):
            continue
        stripped = ln.strip()
        if stripped.startswith("|"):
            stripped = stripped[1:]
        if stripped.endswith("|") and not stripped.endswith(r"\|"):
            stripped = stripped[:-1]
        cells = [
            c.replace(r"\|", "|").strip()
            for c in re.split(r"(?<!\\)\|", stripped)
        ]
        raw_rows.append(cells)
    if not raw_rows:
        return [], []
    headers = raw_rows[0]
    width = len(headers)
    rows = [
        (r + [""] * (width - len(r)))[:width]
        for r in raw_rows[1:]
    ]
    return headers, rows


def _compute_col_widths(
    headers: list[str], rows: list[list[str]], *, total: float = TEXT_WIDTH_CM
) -> list[float]:
    if not headers:
        return []
    lens: list[int] = []
    for j, col in enumerate(headers):
        col_max = max(
            [len(str(col))] + [len(str(r[j])) if j < len(r) else 0 for r in rows]
        )
        lens.append(min(max(col_max, 6), 60))
    total_len = sum(lens) or 1
    raw = [max(total * n / total_len, 1.6) for n in lens]
    scale = total / sum(raw)
    return [int(r * scale * 100) / 100 for r in raw]


def _resolve_references(
    body_text: str,
    *,
    catalog: SourceCatalog | None,
    institution_aliases: dict[str, list[str]] | dict[str, str] | None,
    style: CitationStyle,
    locale: Locale,
) -> list[str]:
    if catalog is None:
        return []
    matched = match_cited_sources(
        body_text,
        catalog,
        institution_aliases=institution_aliases,
        include_blocked=False,
    )
    if style == "apa":
        return [format_entry_apa(rec, locale=locale) for rec in matched]
    return [format_entry_tubitak(rec) for rec in matched]


def build_docx(
    md_path: Path | str,
    out_path: Path | str,
    *,
    workspace: Workspace | None = None,
    catalog: SourceCatalog | None = None,
    institution_aliases: dict[str, list[str]] | dict[str, str] | None = None,
    citation_style: CitationStyle = "tubitak",
    locale: Locale | None = None,
) -> dict[str, Any]:
    """Convert structured Markdown into an academic Word DOCX using neutral ``RI`` styles."""
    src = Path(md_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Markdown source not found: {src}")
    out = Path(out_path).resolve()

    resolved_locale: Locale = locale or "tr"
    resolved_catalog = catalog
    resolved_aliases = institution_aliases
    if workspace is not None:
        cfg = workspace.load_config()
        if locale is None:
            resolved_locale = cfg.locale
        if resolved_catalog is None:
            resolved_catalog = workspace.load_catalog()
        if resolved_aliases is None:
            resolved_aliases = cfg.institution_aliases

    raw = read_text_utf8(src)
    meta, lines = parse_frontmatter(raw.splitlines())
    body_text = "\n".join(lines)

    doc = Document()
    setup_document(doc)
    if meta:
        _render_cover(doc, meta)
    if not doc.paragraphs:
        doc.add_paragraph()

    writer = SectionWriter(doc, doc.paragraphs[-1]._p, locale=resolved_locale)
    break_next = False
    pending_caption: str | None = None
    para_buf: list[str] = []
    warnings: list[str] = []
    ref_count = 0

    def flush() -> None:
        if para_buf:
            p = writer._para(STYLE_BODY)
            add_inline_runs(p, " ".join(s.strip() for s in para_buf))
            para_buf.clear()

    def emit_heading(level: int, text: str) -> None:
        nonlocal break_next
        para = writer.heading(text, level=level)
        if break_next:
            para.paragraph_format.page_break_before = True
            break_next = False

    i = 0
    total_lines = len(lines)
    while i < total_lines:
        s = lines[i].strip()
        if not s:
            flush()
        elif s == "[[TOC]]":
            flush()
            toc_title = "İçindekiler" if resolved_locale == "tr" else "Table of Contents"
            toc_note = (
                "İçindekiler PDF dönüşümünde güncellenir."
                if resolved_locale == "tr"
                else "Table of contents updates upon Word/PDF rendering."
            )
            t = writer._para(STYLE_BODY)
            t.paragraph_format.space_after = Pt(12)
            r = t.add_run(toc_title)
            r.bold, r.font.size = True, Pt(14)
            r.font.color.rgb = RGBColor(0x1F, 0x3A, 0x5F)
            p = writer._para(STYLE_BODY)
            _add_complex_field(p, ' TOC \\o "1-3" \\h \\z \\u ', toc_note)
        elif s == "[[PAGEBREAK]]":
            flush()
            nxt = next((x.strip() for x in lines[i + 1 :] if x.strip()), "")
            if nxt.startswith("#"):
                break_next = True
            else:
                writer.page_break()
        elif s in {"[[KAYNAKCA]]", "[[REFERENCES]]"}:
            flush()
            entries = _resolve_references(
                body_text,
                catalog=resolved_catalog,
                institution_aliases=resolved_aliases,
                style=citation_style,
                locale=resolved_locale,
            )
            if not entries and resolved_catalog is None:
                warnings.append(
                    f"{s} placeholder encountered without a loaded source catalog; "
                    "references skipped."
                )
            for entry in entries:
                writer._para(STYLE_REFERENCE).add_run(entry)
                ref_count += 1
        elif m := _HEADING_RE.match(s):
            flush()
            emit_heading(len(m.group(1)), m.group(2))
        elif s.startswith("Tablo:"):
            flush()
            pending_caption = s[len("Tablo:") :].strip()
        elif s.startswith("Table:"):
            flush()
            pending_caption = s[len("Table:") :].strip()
        elif s.startswith("|"):
            flush()
            block: list[str] = []
            while i < total_lines and lines[i].strip().startswith("|"):
                block.append(lines[i])
                i += 1
            headers, rows = _parse_pipe_table_block(block)
            if headers:
                widths = _compute_col_widths(headers, rows)
                writer.table((headers, rows), pending_caption or "", col_widths_cm=widths)
            pending_caption = None
            continue
        elif m := _FIGURE_RE.match(s):
            flush()
            img = (src.parent / m.group(2)).resolve()
            if not img.is_file():
                raise FileNotFoundError(f"Figure image not found: {img}")
            width = float(m.group(3) or 15.0)
            writer.figure(img, m.group(1), width_cm=width)
        elif m := _BULLET_RE.match(s):
            flush()
            add_inline_runs(writer._para("List Bullet"), m.group(1))
        elif m := _NUMBERED_RE.match(s):
            flush()
            p = writer._para(STYLE_BODY)
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT
            pf = p.paragraph_format
            pf.left_indent, pf.first_line_indent, pf.space_after = Cm(0.75), Cm(-0.5), Pt(3)
            pf.tab_stops.add_tab_stop(Cm(0.75))
            add_inline_runs(p, f"{m.group(1)}.\t{m.group(2)}")
        elif s.startswith(">"):
            flush()
            writer.note(s.lstrip("> ").strip())
        else:
            para_buf.append(s)
        i += 1

    flush()
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out))
    return {
        "source_md": str(src),
        "output_docx": str(out),
        "locale": resolved_locale,
        "tables_count": writer.counters.get("Tablo", 0) + writer.counters.get("Table", 0),
        "figures_count": writer.counters.get("Şekil", 0) + writer.counters.get("Figure", 0),
        "references_count": ref_count,
        "warnings": warnings,
    }
