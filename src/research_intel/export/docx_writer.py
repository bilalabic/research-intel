"""Clean refactored OOXML Word writer (instance-scoped SEQ counters, neutral RI styles)."""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from docx.table import Table
from docx.text.paragraph import Paragraph

from research_intel.core.security import validate_ooxml_zip
from research_intel.schemas.common import Locale

FONT = "Arial"
TEXT_WIDTH_CM = 16.0

STYLE_BODY = "RI Body"
STYLE_CAPTION = "RI Caption"
STYLE_REFERENCE = "RI Reference"
STYLE_NOTE = "RI Note"

DEFAULT_TEMPLATE_SECTIONS: dict[str, str] = {
    "intro": "Proje konusu hakkında kısa bilgi",
    "work": "Rapor dönemlerinde yapılan çalışmalar",
    "result": "Sonuç",
    "outputs": "Çıktılar",
    "expenses": "Proje ile ilgili harcama kalemleri",
}

DEFAULT_HEADING_LABELS: tuple[str, ...] = (
    "Giriş",
    "Rapor dönemlerinde yapılan çalışmalar",
    "Sonuç",
    "Çıktılar",
    "Proje ile ilgili harcama kalemleri",
)

GENERAL_INFO_ROWS: tuple[str, ...] = ("subject", "lead", "advisor", "dates")
COVER_PLACEHOLDER = "(koyu harflerle yazılacak)"

# Single-pass priority inline Markdown tokenizer:
# code spans and math ($...$ / $$...$$) match first so underscores/asterisks inside them
# are NEVER mangled into bold/italic runs.
_INLINE_TOKEN_RE = re.compile(
    r"(?P<code2>``[^`]+``)"
    r"|(?P<code1>`[^`\n]+`)"
    r"|(?P<dmath>\$\$[^$\n]+?\$\$)"
    r"|(?P<imath>(?<!\\)\$(?!\s)(?:[^$\n\\]|\\.)+?(?<!\s)\$(?!\d))"
    r"|(?P<link>\[(?P<link_label>[^\[\]\n]+)\]\((?P<link_url>(?:https?://|mailto:)[^)\s]+)\))"
    r"|(?P<bold_italic>\*\*\*[^*\n]+\*\*\*)"
    r"|(?P<bold>\*\*[^*\n]+\*\*)"
    r"|(?P<ubold>(?<!\w)__[^_\s](?:[^_\n]*?[^_\s])?__(?!\w))"
    r"|(?P<strike>~~[^~\n]+~~)"
    r"|(?P<italic>\*[^*\n]+\*)"
    r"|(?P<uitalic>(?<!\w)_[^_\s](?:[^_\n]*?[^_\s])?_(?!\w))"
)
_INLINE_RE = _INLINE_TOKEN_RE
_CURRENCY_PLAIN_RE = re.compile(r"^\d[\d.,]*(?:\s+[A-Za-zÇĞİÖŞÜçğıöşü]+)+\s*$")
_MATH_OP_CHARS = frozenset("=+-*/^_\\<>|{}[]()")
ALLOWED_SEQ_KINDS: frozenset[str] = frozenset(
    {"Şekil", "Tablo", "Figure", "Table", "Denklem", "Equation"}
)


def tr_upper(text: str) -> str:
    """Turkish-aware uppercase conversion (``i -> İ``, ``ı -> I``)."""
    return text.replace("i", "İ").replace("ı", "I").upper()


def set_outline_level(ppr: Any, level: int) -> None:
    """Attach an OOXML ``w:outlineLvl`` element to a paragraph properties node."""
    for old in ppr.findall(qn("w:outlineLvl")):
        ppr.remove(old)
    el = OxmlElement("w:outlineLvl")
    el.set(qn("w:val"), str(level))
    ppr.append(el)


def ensure_styles(doc: Any, *, font: str = FONT) -> None:
    """Ensure neutral ``RI`` styles and ``Heading 1``..``Heading 6`` exist."""
    styles = doc.styles
    names = {s.name for s in styles}

    if STYLE_BODY not in names:
        st = styles.add_style(STYLE_BODY, WD_STYLE_TYPE.PARAGRAPH)
        st.base_style = styles["Normal"]
        st.font.name, st.font.size = font, Pt(11)
        pf = st.paragraph_format
        pf.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        pf.space_after, pf.line_spacing = Pt(6), 1.15
        pf.widow_control = True

    heading_specs: tuple[tuple[str, float, float, float, int, bool], ...] = (
        ("Heading 1", 14.0, 14.0, 6.0, 0, False),
        ("Heading 2", 11.0, 10.0, 4.0, 1, False),
        ("Heading 3", 11.0, 8.0, 4.0, 2, False),
        ("Heading 4", 10.5, 6.0, 3.0, 3, False),
        ("Heading 5", 10.0, 6.0, 2.0, 4, True),
        ("Heading 6", 10.0, 4.0, 2.0, 5, True),
    )
    for h_name, h_size, sp_before, sp_after, outline_lvl, is_italic in heading_specs:
        if h_name not in names:
            st = styles.add_style(h_name, WD_STYLE_TYPE.PARAGRAPH)
            st.base_style = styles["Normal"]
            st.font.name, st.font.size, st.font.bold = font, Pt(h_size), True
            st.font.italic = is_italic
            pf = st.paragraph_format
            pf.space_before, pf.space_after = Pt(sp_before), Pt(sp_after)
            pf.keep_with_next = True
            set_outline_level(st.element.get_or_add_pPr(), outline_lvl)

    if STYLE_CAPTION not in names:
        st = styles.add_style(STYLE_CAPTION, WD_STYLE_TYPE.PARAGRAPH)
        st.base_style = styles["Normal"]
        st.font.name, st.font.size = font, Pt(10)
        pf = st.paragraph_format
        pf.alignment = WD_ALIGN_PARAGRAPH.CENTER
        pf.space_before, pf.space_after = Pt(4), Pt(8)

    if STYLE_REFERENCE not in names:
        st = styles.add_style(STYLE_REFERENCE, WD_STYLE_TYPE.PARAGRAPH)
        st.base_style = styles["Normal"]
        st.font.name, st.font.size = font, Pt(10)
        pf = st.paragraph_format
        pf.left_indent, pf.first_line_indent = Cm(1.0), Cm(-1.0)
        pf.space_after = Pt(4)

    if STYLE_NOTE not in names:
        st = styles.add_style(STYLE_NOTE, WD_STYLE_TYPE.PARAGRAPH)
        st.base_style = styles[STYLE_BODY]
        st.font.name, st.font.size = font, Pt(10)
        pf = st.paragraph_format
        pf.left_indent, pf.right_indent = Cm(0.4), Cm(0.4)
        pf.space_before, pf.space_after = Pt(6), Pt(8)
        ppr = st.element.get_or_add_pPr()
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear")
        shd.set(qn("w:fill"), "EEF3F8")
        ppr.append(shd)
        bdr = OxmlElement("w:pBdr")
        left = OxmlElement("w:left")
        for attr, val in (
            ("w:val", "single"),
            ("w:sz", "18"),
            ("w:color", "1F3A5F"),
            ("w:space", "6"),
        ):
            left.set(qn(attr), val)
        bdr.append(left)
        ppr.append(bdr)

    managed = {
        STYLE_BODY,
        "Heading 2",
        "Heading 3",
        "Heading 4",
        "Heading 5",
        "Heading 6",
        STYLE_CAPTION,
        STYLE_REFERENCE,
        STYLE_NOTE,
    }
    for s in styles:
        if s.type == WD_STYLE_TYPE.PARAGRAPH and s.name in managed:
            rfonts = s.element.get_or_add_rPr().get_or_add_rFonts()
            for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
                rfonts.set(qn(attr), font)


def is_label(text: str, label: str) -> bool:
    """Match a template section label without colliding with longer header lines."""
    cleaned = text.strip()
    if not cleaned.startswith(label):
        return False
    rest = cleaned[len(label) :].strip()
    return rest == "" or rest[0] in ":(" or len(label) > 15


def open_template(
    template_path: Path | str,
    *,
    heading_labels: Sequence[str] = DEFAULT_HEADING_LABELS,
    font: str = FONT,
) -> Any:
    """Open an existing Word template, install neutral RI styles, and tag top-level headings."""
    path = Path(template_path)
    if not path.is_file():
        raise FileNotFoundError(f"Word template not found: {path}")
    validate_ooxml_zip(path)
    doc = Document(str(path))
    ensure_styles(doc, font=font)
    for para in doc.paragraphs:
        if any(is_label(para.text, lb) for lb in heading_labels):
            set_outline_level(para._p.get_or_add_pPr(), 0)
    return doc


def _append_run(p: Any, text: str, *, bold: bool = False) -> None:
    runs = p.findall(qn("w:r"))
    new = copy.deepcopy(runs[-1]) if runs else OxmlElement("w:r")
    for child in list(new):
        if child.tag != qn("w:rPr"):
            new.remove(child)
    rpr = new.find(qn("w:rPr"))
    if bold:
        if rpr is None:
            rpr = OxmlElement("w:rPr")
            new.insert(0, rpr)
        if rpr.find(qn("w:b")) is None:
            rpr.append(OxmlElement("w:b"))
    t = OxmlElement("w:t")
    t.set(qn("xml:space"), "preserve")
    t.text = text
    new.append(t)
    p.append(new)


def fill_cover(
    doc: Any,
    title: str,
    lead_name: str,
    advisor: str,
    *,
    placeholder: str = COVER_PLACEHOLDER,
) -> None:
    """Populate cover VML text boxes while stripping placeholder text."""
    body = doc.element.body
    paras = body.findall(".//" + qn("w:txbxContent") + "//" + qn("w:p"))
    for p in paras:
        text = "".join(t.text or "" for t in p.iter(qn("w:t")))
        if "BAŞLIĞI" in text:
            for t in p.iter(qn("w:t")):
                if placeholder in (t.text or ""):
                    t.text = t.text.replace(placeholder, "")
            _append_run(p, " " + tr_upper(title), bold=True)
        elif "YÜRÜTÜCÜSÜNÜN" in text:
            _append_run(p, " " + lead_name)
        elif "DANIŞMANININ" in text:
            _append_run(p, " " + advisor)


def fill_general_info(
    doc: Any,
    values: Mapping[str, str],
    *,
    row_keys: Sequence[str] = GENERAL_INFO_ROWS,
    font: str = FONT,
) -> None:
    """Fill key-value cells in the first template metadata table."""
    if not doc.tables:
        raise ValueError("Template document has no tables for general info.")
    table = doc.tables[0]
    for row, key in zip(table.rows, row_keys, strict=False):
        if key in values:
            cell = row.cells[1]
            para = cell.paragraphs[-1]
            run = para.add_run(values[key])
            run.font.name = font


def fill_date(doc: Any, date_text: str, *, label_prefix: str = "Tarih", font: str = FONT) -> None:
    """Fill the date line in a template document."""
    for para in doc.paragraphs:
        if para.text.strip().startswith(label_prefix):
            run = para.add_run(" " + date_text)
            run.font.name = font
            return


def section_anchor(
    doc: Any,
    key: str,
    *,
    sections: Mapping[str, str] = DEFAULT_TEMPLATE_SECTIONS,
) -> Paragraph:
    """Locate the anchor paragraph for a named template section."""
    label = sections[key]
    for para in doc.paragraphs:
        if is_label(para.text, label):
            return para
    raise KeyError(f"Template section label not found: {label!r}")


def signature_table(doc: Any, *, marker: str = "İMZA") -> Table:
    """Locate the signature table in a template document."""
    for tbl in doc.tables:
        if marker in tbl.rows[0].cells[0].text:
            return tbl
    raise KeyError(f"Signature table containing {marker!r} not found.")


def coerce_tabular(data: Any) -> tuple[list[str], list[list[Any]]]:
    """Normalize supported table inputs (no pandas hard dependency) into ``(headers, rows)``."""
    # Duck-typed DataFrame support if caller passes a pandas DataFrame
    if hasattr(data, "columns") and hasattr(data, "iterrows"):
        headers = [str(c) for c in data.columns]
        rows = [[row[c] for c in data.columns] for _, row in data.iterrows()]
        return headers, rows

    if isinstance(data, tuple) and len(data) == 2:
        headers_raw, rows_raw = data
        headers = [str(h) for h in headers_raw]
        rows = [list(r) for r in rows_raw]
        return headers, rows

    if isinstance(data, Mapping):
        headers = [str(k) for k in data.keys()]
        cols = [list(v) for v in data.values()]
        row_count = max((len(c) for c in cols), default=0)
        rows = [
            [cols[j][i] if i < len(cols[j]) else "" for j in range(len(cols))]
            for i in range(row_count)
        ]
        return headers, rows

    if isinstance(data, Sequence) and not isinstance(data, (str, bytes)):
        if not data:
            return [], []
        first = data[0]
        if isinstance(first, Mapping):
            headers = list(dict.fromkeys(str(k) for item in data for k in item.keys()))
            rows = [[item.get(h, "") for h in headers] for item in data]
            return headers, rows
        if isinstance(first, Sequence) and not isinstance(first, (str, bytes)):
            headers = [str(c) for c in first]
            rows = [list(r) for r in data[1:]]
            return headers, rows

    raise TypeError(
        "Unsupported table data type; expected (headers, rows), list[dict], dict[col, list], "
        "list[list], or DataFrame."
    )


class SectionWriter:
    """Appends structured academic OOXML elements after an anchor with instance-scoped SEQ state."""

    def __init__(
        self,
        doc: Any,
        anchor_element: Any,
        *,
        counters: dict[str, int] | None = None,
        locale: Locale = "tr",
        font: str = FONT,
        insert_before: Any | None = None,
    ) -> None:
        if anchor_element is None and insert_before is None:
            raise ValueError("SectionWriter requires anchor_element or insert_before.")
        self.doc = doc
        self.cursor = anchor_element
        self._insert_before = insert_before
        self.locale: Locale = locale
        self.font = font
        # Instance-scoped counters (pass shared dict explicitly if combining multiple writers)
        self.counters: dict[str, int] = (
            counters
            if counters is not None
            else {"Şekil": 0, "Tablo": 0, "Figure": 0, "Table": 0}
        )

    @classmethod
    def at_section(
        cls,
        doc: Any,
        key: str,
        *,
        sections: Mapping[str, str] = DEFAULT_TEMPLATE_SECTIONS,
        counters: dict[str, int] | None = None,
        locale: Locale = "tr",
    ) -> SectionWriter:
        return cls(
            doc,
            section_anchor(doc, key, sections=sections)._p,
            counters=counters,
            locale=locale,
        )

    @classmethod
    def before_signature(
        cls,
        doc: Any,
        *,
        marker: str = "İMZA",
        counters: dict[str, int] | None = None,
        locale: Locale = "tr",
    ) -> SectionWriter:
        tbl = signature_table(doc, marker=marker)._tbl
        prev = tbl.getprevious()
        while prev is not None and prev.tag == qn("w:p") and not "".join(prev.itertext()).strip():
            prev = prev.getprevious()
        if prev is None:
            return cls(doc, None, insert_before=tbl, counters=counters, locale=locale)
        return cls(doc, prev, counters=counters, locale=locale)

    def _place(self, element: Any) -> None:
        if self.cursor is None:
            if self._insert_before is None:
                raise RuntimeError("SectionWriter has neither cursor nor insert_before anchor.")
            self._insert_before.addprevious(element)
            self.cursor = element
            self._insert_before = None
        else:
            self.cursor.addnext(element)
            self.cursor = element

    def _para(self, style: str) -> Paragraph:
        p = OxmlElement("w:p")
        self._place(p)
        para = Paragraph(p, self.doc._body)
        para.style = self.doc.styles[style]
        return para

    def heading(self, text: str, *, level: int = 2) -> Paragraph:
        clamped = min(max(level, 1), 6)
        style_name = f"Heading {clamped}"
        if style_name not in {s.name for s in self.doc.styles}:
            ensure_styles(self.doc, font=self.font)
        para = self._para(style_name)
        add_inline_runs(para, text)
        set_outline_level(para._p.get_or_add_pPr(), clamped - 1)
        return para

    def text(self, text: str) -> Paragraph:
        """Body paragraph supporting inline Markdown (bold/italic/code/math/links)."""
        para = self._para(STYLE_BODY)
        add_inline_runs(para, text)
        return para

    def note(self, text: str) -> Paragraph:
        """Shaded left-bordered callout note paragraph (``RI Note``)."""
        para = self._para(STYLE_NOTE)
        add_inline_runs(para, text)
        return para

    def bullets(self, items: Sequence[str]) -> None:
        for item in items:
            para = self.text("•\t" + item)
            para.paragraph_format.left_indent = Cm(0.75)
            para.paragraph_format.first_line_indent = Cm(-0.5)
            para.paragraph_format.space_after = Pt(2)

    def caption(self, kind: str, text: str) -> Paragraph:
        self.counters[kind] = self.counters.get(kind, 0) + 1
        n = self.counters[kind]
        para = self._para(STYLE_CAPTION)
        if kind in {"Tablo", "Table"}:
            para.paragraph_format.keep_with_next = True
        para.add_run(f"{kind} ").bold = True
        add_seq_field(para, kind, n)
        para.add_run(". ").bold = True
        add_inline_runs(para, text)
        return para

    def table(
        self,
        data: Any,
        caption: str,
        *,
        col_widths_cm: Sequence[float] | None = None,
        col_alignments: Sequence[Any] | None = None,
        number_format: str = "{:.2f}",
        decimal_sep: str | None = None,
        kind: str | None = None,
    ) -> Table:
        headers, rows = coerce_tabular(data)
        if not headers:
            raise ValueError("Cannot render a table with zero columns.")

        caption_kind = kind or ("Tablo" if self.locale == "tr" else "Table")
        sep = decimal_sep if decimal_sep is not None else ("," if self.locale == "tr" else ".")

        cols = len(headers)
        if col_widths_cm is not None:
            widths = [float(w) for w in col_widths_cm]
            if len(widths) != cols:
                raise ValueError(
                    f"col_widths_cm length ({len(widths)}) must match column count ({cols})."
                )
            if any(not math.isfinite(w) or w <= 0.0 for w in widths):
                raise ValueError("col_widths_cm values must be finite positive numbers.")
        else:
            widths = [TEXT_WIDTH_CM / cols] * cols

        if sum(widths) > TEXT_WIDTH_CM + 0.01:
            raise ValueError(
                f"Table width {sum(widths):.2f} cm exceeds {TEXT_WIDTH_CM:.1f} cm text width."
            )

        self.caption(caption_kind, caption)
        tbl = self.doc.add_table(rows=len(rows) + 1, cols=cols)
        self._place(tbl._tbl)
        tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        apply_table_borders(tbl)

        for j, name in enumerate(headers):
            hdr_align = (
                col_alignments[j]
                if (
                    col_alignments is not None
                    and j < len(col_alignments)
                    and col_alignments[j] is not None
                )
                else WD_ALIGN_PARAGRAPH.CENTER
            )
            _cell_text(
                tbl.cell(0, j),
                str(name),
                bold=True,
                align=hdr_align,
                font=self.font,
            )
        repeat_table_header(tbl.rows[0])

        for i, row in enumerate(rows, start=1):
            for j in range(cols):
                val = row[j] if j < len(row) else ""
                numeric = isinstance(val, (int, float)) and not isinstance(val, bool)
                if isinstance(val, float):
                    shown = number_format.format(val).replace(".", sep)
                else:
                    shown = str(val)
                explicit_align = (
                    col_alignments[j]
                    if (col_alignments is not None and j < len(col_alignments))
                    else None
                )
                cell_align = (
                    explicit_align
                    if explicit_align is not None
                    else (WD_ALIGN_PARAGRAPH.RIGHT if numeric else WD_ALIGN_PARAGRAPH.LEFT)
                )
                _cell_text(
                    tbl.cell(i, j),
                    shown,
                    align=cell_align,
                    font=self.font,
                )

        keep_together = len(tbl.rows) <= 15
        for r_i, row in enumerate(tbl.rows):
            prevent_row_split(row)
            for j, cell in enumerate(row.cells):
                cell.width = Cm(widths[j])
                if keep_together and r_i < len(tbl.rows) - 1:
                    for para in cell.paragraphs:
                        para.paragraph_format.keep_with_next = True

        self._para(STYLE_BODY).paragraph_format.space_after = Pt(2)
        return tbl

    def figure(
        self,
        image: Path | str,
        caption: str,
        *,
        width_cm: float = 14.0,
        kind: str | None = None,
    ) -> None:
        if not math.isfinite(width_cm) or width_cm <= 0.0 or width_cm > TEXT_WIDTH_CM:
            raise ValueError(
                f"Figure width {width_cm} cm must be finite and within (0, {TEXT_WIDTH_CM:.1f}] cm."
            )
        caption_kind = kind or ("Şekil" if self.locale == "tr" else "Figure")
        para = self._para(STYLE_CAPTION)
        para.paragraph_format.keep_with_next = True
        para.add_run().add_picture(str(image), width=Cm(width_cm))
        self.caption(caption_kind, caption)

    def references(self, entries: Sequence[str], *, title: str | None = None) -> None:
        heading_title = title or ("Kaynaklar" if self.locale == "tr" else "References")
        self.heading(heading_title, level=2)
        for entry in entries:
            para = self._para(STYLE_REFERENCE)
            para.add_run(entry)

    def page_break(self) -> None:
        self._para(STYLE_BODY).add_run().add_break(WD_BREAK.PAGE)


def _apply_base_style(
    run: Any,
    *,
    base_bold: bool = False,
    font: str | None = None,
    font_size_pt: float | None = None,
) -> None:
    if base_bold:
        run.bold = True
    if font is not None:
        run.font.name = font
    if font_size_pt is not None:
        run.font.size = Pt(font_size_pt)


def _append_hyperlink(
    paragraph: Paragraph,
    label: str,
    url: str,
    *,
    base_bold: bool = False,
    font: str | None = None,
    font_size_pt: float | None = None,
) -> None:
    """Append a clickable OOXML ``w:hyperlink`` run (http/https/mailto only)."""
    part = getattr(paragraph, "part", None)
    if part is not None and hasattr(part, "relate_to"):
        r_id = part.relate_to(url, RT.HYPERLINK, is_external=True)
        hl = OxmlElement("w:hyperlink")
        hl.set(qn("r:id"), r_id)
        r = OxmlElement("w:r")
        rpr = OxmlElement("w:rPr")
        color = OxmlElement("w:color")
        color.set(qn("w:val"), "0563C1")
        rpr.append(color)
        u = OxmlElement("w:u")
        u.set(qn("w:val"), "single")
        rpr.append(u)
        if base_bold:
            rpr.append(OxmlElement("w:b"))
        if font is not None:
            rfonts = OxmlElement("w:rFonts")
            rfonts.set(qn("w:ascii"), font)
            rfonts.set(qn("w:hAnsi"), font)
            rpr.append(rfonts)
        if font_size_pt is not None:
            sz = OxmlElement("w:sz")
            sz.set(qn("w:val"), str(int(round(font_size_pt * 2))))
            rpr.append(sz)
        r.append(rpr)
        t = OxmlElement("w:t")
        t.set(qn("xml:space"), "preserve")
        t.text = label
        r.append(t)
        hl.append(r)
        paragraph._p.append(hl)
        return

    run = paragraph.add_run(label)
    _apply_base_style(run, base_bold=base_bold, font=font, font_size_pt=font_size_pt)
    run.underline = True
    run.font.color.rgb = RGBColor(0x05, 0x63, 0xC1)


def _is_probable_inline_math(inner: str) -> bool:
    """Distinguish LaTeX inline math (``$x_1 + y_2$``) from prose currency (``$100 and $200``)."""
    if not inner:
        return False
    if any(ch in _MATH_OP_CHARS for ch in inner):
        return True
    if _CURRENCY_PLAIN_RE.match(inner):
        return False
    return True


def add_inline_runs(
    paragraph: Paragraph,
    text: str,
    *,
    base_bold: bool = False,
    font: str | None = None,
    font_size_pt: float | None = None,
) -> None:
    """Append runs for inline code, protected math, links, bold, italic, and strikethrough."""
    if not text:
        return
    pos = 0
    for match in _INLINE_TOKEN_RE.finditer(text):
        start, end = match.span()
        if start > pos:
            plain = paragraph.add_run(text[pos:start])
            _apply_base_style(plain, base_bold=base_bold, font=font, font_size_pt=font_size_pt)

        kind = match.lastgroup
        raw = match.group(0)
        if kind in {"code1", "code2"}:
            code_text = raw[2:-2] if kind == "code2" else raw[1:-1]
            run = paragraph.add_run(code_text)
            _apply_base_style(
                run,
                base_bold=base_bold,
                font="Consolas",
                font_size_pt=(font_size_pt - 0.5) if font_size_pt is not None else 9.5,
            )
        elif kind == "dmath":
            run = paragraph.add_run(raw)
            _apply_base_style(
                run,
                base_bold=base_bold,
                font="Cambria Math",
                font_size_pt=font_size_pt,
            )
        elif kind == "imath":
            inner = raw[1:-1]
            if _is_probable_inline_math(inner):
                run = paragraph.add_run(raw)
                _apply_base_style(
                    run,
                    base_bold=base_bold,
                    font="Cambria Math",
                    font_size_pt=font_size_pt,
                )
            else:
                # Re-emit currency text literally without breaking math protection
                plain = paragraph.add_run(raw)
                _apply_base_style(
                    plain, base_bold=base_bold, font=font, font_size_pt=font_size_pt
                )
        elif kind == "link":
            _append_hyperlink(
                paragraph,
                match.group("link_label"),
                match.group("link_url"),
                base_bold=base_bold,
                font=font,
                font_size_pt=font_size_pt,
            )
        elif kind == "bold_italic":
            run = paragraph.add_run(raw[3:-3])
            _apply_base_style(run, base_bold=True, font=font, font_size_pt=font_size_pt)
            run.italic = True
        elif kind in {"bold", "ubold"}:
            run = paragraph.add_run(raw[2:-2])
            _apply_base_style(run, base_bold=True, font=font, font_size_pt=font_size_pt)
        elif kind == "strike":
            run = paragraph.add_run(raw[2:-2])
            _apply_base_style(run, base_bold=base_bold, font=font, font_size_pt=font_size_pt)
            run.font.strike = True
        elif kind in {"italic", "uitalic"}:
            run = paragraph.add_run(raw[1:-1])
            _apply_base_style(run, base_bold=base_bold, font=font, font_size_pt=font_size_pt)
            run.italic = True
        else:
            run = paragraph.add_run(raw)
            _apply_base_style(run, base_bold=base_bold, font=font, font_size_pt=font_size_pt)
        pos = end

    if pos < len(text):
        tail = paragraph.add_run(text[pos:])
        _apply_base_style(tail, base_bold=base_bold, font=font, font_size_pt=font_size_pt)


def add_seq_field(para: Paragraph, kind: str, cached: int) -> None:
    """Insert an OOXML ``w:fldSimple`` SEQ field with bold cached number (allowlisted kind)."""
    if kind not in ALLOWED_SEQ_KINDS:
        raise ValueError(
            f"Disallowed SEQ field kind {kind!r}; expected one of {sorted(ALLOWED_SEQ_KINDS)}."
        )
    fld = OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"), f" SEQ {kind} \\* ARABIC ")
    r = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    rpr.append(OxmlElement("w:b"))
    r.append(rpr)
    t = OxmlElement("w:t")
    t.text = str(cached)
    r.append(t)
    fld.append(r)
    para._p.append(fld)


def _cell_text(
    cell: Any,
    text: str,
    *,
    bold: bool = False,
    align: Any = WD_ALIGN_PARAGRAPH.LEFT,
    font: str = FONT,
) -> None:
    para = cell.paragraphs[0]
    para.alignment = align
    para.paragraph_format.space_after = Pt(0)
    add_inline_runs(para, text, base_bold=bold, font=font, font_size_pt=9.5)


def apply_table_borders(tbl: Table) -> None:
    """Apply clean single black OOXML borders to all six table edges."""
    tblpr = tbl._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "4")
        el.set(qn("w:color"), "000000")
        borders.append(el)
    tblpr.append(borders)


def repeat_table_header(row: Any) -> None:
    """Mark a table header row to repeat across page breaks (``w:tblHeader``)."""
    trpr = row._tr.get_or_add_trPr()
    el = OxmlElement("w:tblHeader")
    el.set(qn("w:val"), "true")
    trpr.append(el)


def prevent_row_split(row: Any) -> None:
    """Prevent a table row from splitting across page boundaries (``w:cantSplit``)."""
    trpr = row._tr.get_or_add_trPr()
    trpr.append(OxmlElement("w:cantSplit"))
