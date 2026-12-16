"""TÜBİTAK 2209-A T07 resmî sonuç raporu şablonu altyapı testi (kurgusal ÖRNEK DOCX).

Bu betik gerçek bir proje sonucu üretmez; yalnızca T07 şablonu, neutral RI stilleri,
Word SEQ numaralı şekil/tablo başlıkları ve kaynakça doğrulama hattını sınamak için
kurgusal ('ÖRNEK') bir DOCX üretir. Geçici PNG her koşulda silinir (BUG-09 kapalı).

Kullanım:
    uv run python packs/tubitak-2209a/fixtures/sample_report.py [--broken] [--out PATH]
"""

from __future__ import annotations

import argparse
import copy
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from docx.table import Table
from docx.text.paragraph import Paragraph

FONT = "Arial"
TEXT_WIDTH_CM = 16.0
TITLE = "ÖRNEK (kurgusal): Akademik Rapor Biçim ve Atıf Altyapısının Sınanması"
PLACEHOLDER = "(koyu harflerle yazılacak)"

T07_SECTIONS: dict[str, str] = {
    "intro": "Proje konusu hakkında kısa bilgi",
    "work": "Rapor dönemlerinde yapılan çalışmalar",
    "result": "Sonuç",
    "outputs": "Çıktılar",
    "expenses": "Proje ile ilgili harcama kalemleri",
}
HEADING_LABELS: list[str] = [
    "Giriş",
    "Rapor dönemlerinde yapılan çalışmalar",
    "Sonuç",
    "Çıktılar",
    "Proje ile ilgili harcama kalemleri",
]
GENERAL_INFO_ROWS: list[str] = ["subject", "lead", "advisor", "dates"]

REFERENCES: list[str] = [
    "Demir, A. 2019. “Örnek yöntem üzerine bir inceleme”, Örnek Dergisi, 12 (3), 45–60.",
    "Kaya, B., Yıldız, C. 2021. “Kurgusal ölçüm yaklaşımı”, Örnek Konferans Bildirileri, 101–110.",
    "Yılmaz, D. 2023. “Örnek veri analizi”, Örnek Bilim Dergisi, 5 (1), 7–20.",
]
CITATIONS: list[tuple[str, str]] = [("Demir", "2019"), ("Kaya", "2021"), ("Yılmaz", "2023")]

SUMMARY_HEADERS: list[str] = ["Grup", "n", "Oran", "Alt sınır", "Üst sınır"]
SUMMARY_ROWS: list[list[Any]] = [
    ["Grup A", 30, 0.62, 0.44, 0.77],
    ["Grup B", 28, 0.55, 0.37, 0.72],
    ["Grup C", 31, 0.71, 0.53, 0.84],
]


def default_template_path() -> Path:
    """Return the bundled official T07 DOCX template path inside packs/tubitak-2209a."""
    return Path(__file__).resolve().parents[1] / "templates" / "official-report-template.docx"


def _tr_upper(text: str) -> str:
    return text.replace("i", "İ").replace("ı", "I").upper()


def _set_outline(ppr: Any, level: int) -> None:
    for old in ppr.findall(qn("w:outlineLvl")):
        ppr.remove(old)
    el = OxmlElement("w:outlineLvl")
    el.set(qn("w:val"), str(level))
    ppr.append(el)


def _is_label(text: str, label: str) -> bool:
    stripped = text.strip()
    if not stripped.startswith(label):
        return False
    rest = stripped[len(label) :].strip()
    return rest == "" or rest[0] in ":(" or len(label) > 15


def _ensure_styles(doc: Any) -> None:
    styles = doc.styles
    names = {s.name for s in styles}
    if "RI Body" not in names:
        st = styles.add_style("RI Body", WD_STYLE_TYPE.PARAGRAPH)
        st.base_style = styles["Normal"]
        st.font.name, st.font.size = FONT, Pt(11)
        pf = st.paragraph_format
        pf.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        pf.space_after, pf.line_spacing = Pt(6), 1.15
        pf.widow_control = True
    if "Heading 2" not in names:
        st = styles.add_style("Heading 2", WD_STYLE_TYPE.PARAGRAPH)
        st.base_style = styles["Normal"]
        st.font.name, st.font.size, st.font.bold = FONT, Pt(11), True
        pf = st.paragraph_format
        pf.space_before, pf.space_after = Pt(10), Pt(4)
        pf.keep_with_next = True
        _set_outline(st.element.get_or_add_pPr(), 1)
    if "RI Caption" not in names:
        st = styles.add_style("RI Caption", WD_STYLE_TYPE.PARAGRAPH)
        st.base_style = styles["Normal"]
        st.font.name, st.font.size = FONT, Pt(10)
        pf = st.paragraph_format
        pf.alignment = WD_ALIGN_PARAGRAPH.CENTER
        pf.space_before, pf.space_after = Pt(4), Pt(8)
    if "RI Reference" not in names:
        st = styles.add_style("RI Reference", WD_STYLE_TYPE.PARAGRAPH)
        st.base_style = styles["Normal"]
        st.font.name, st.font.size = FONT, Pt(10)
        pf = st.paragraph_format
        pf.left_indent, pf.first_line_indent = Cm(1.0), Cm(-1.0)
        pf.space_after = Pt(4)
    for style in styles:
        if style.type == WD_STYLE_TYPE.PARAGRAPH and style.name in (
            "RI Body",
            "Heading 2",
            "RI Caption",
            "RI Reference",
        ):
            rfonts = style.element.get_or_add_rPr().get_or_add_rFonts()
            for attr in ("w:ascii", "w:hAnsi", "w:cs"):
                rfonts.set(qn(attr), FONT)


def _append_run(p: Any, text: str, *, bold: bool = False) -> None:
    runs = p.findall(qn("w:r"))
    new = copy.deepcopy(runs[-1]) if runs else OxmlElement("w:r")
    for child in list(new):
        if child.tag != qn("w:rPr"):
            new.remove(child)
    rpr = new.find(qn("w:rPr"))
    if bold and rpr is not None and rpr.find(qn("w:b")) is None:
        rpr.append(OxmlElement("w:b"))
    t = OxmlElement("w:t")
    t.set(qn("xml:space"), "preserve")
    t.text = text
    new.append(t)
    p.append(new)


def _fill_cover(doc: Any, title: str, lead_name: str, advisor: str) -> None:
    body = doc.element.body
    paras = body.findall(".//" + qn("w:txbxContent") + "//" + qn("w:p"))
    for p in paras:
        text = "".join(t.text or "" for t in p.iter(qn("w:t")))
        if "BAŞLIĞI" in text:
            for t in p.iter(qn("w:t")):
                if PLACEHOLDER in (t.text or ""):
                    t.text = t.text.replace(PLACEHOLDER, "")
            _append_run(p, " " + _tr_upper(title), bold=True)
        elif "YÜRÜTÜCÜSÜNÜN" in text:
            _append_run(p, " " + lead_name)
        elif "DANIŞMANININ" in text:
            _append_run(p, " " + advisor)


def _fill_general_info(doc: Any, values: dict[str, str]) -> None:
    table = doc.tables[0]
    for row, key in zip(table.rows, GENERAL_INFO_ROWS, strict=False):
        if key in values:
            cell = row.cells[1]
            run = cell.paragraphs[-1].add_run(values[key])
            run.font.name = FONT


def _fill_date(doc: Any, date_text: str) -> None:
    for p in doc.paragraphs:
        if p.text.strip().startswith("Tarih"):
            p.add_run(" " + date_text).font.name = FONT
            return


def _section_anchor(doc: Any, key: str) -> Paragraph:
    label = T07_SECTIONS[key]
    for p in doc.paragraphs:
        if _is_label(p.text, label):
            return p
    raise KeyError(f"Şablonda bölüm etiketi bulunamadı: {label!r}")


def _signature_table(doc: Any) -> Table:
    for tbl in doc.tables:
        if "İMZA" in tbl.rows[0].cells[0].text:
            return tbl
    raise KeyError("İmza tablosu bulunamadı")


def _seq_field(para: Paragraph, kind: str, cached: int) -> None:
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
) -> None:
    para = cell.paragraphs[0]
    para.alignment = align
    para.paragraph_format.space_after = Pt(0)
    run = para.add_run(text)
    run.font.name, run.font.size, run.bold = FONT, Pt(9.5), bold


def _table_borders(tbl: Table) -> None:
    tblpr = tbl._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "4")
        el.set(qn("w:color"), "000000")
        borders.append(el)
    tblpr.append(borders)


class _SampleSectionWriter:
    """Instance-scoped T07 section writer (zero shared global counters)."""

    def __init__(self, doc: Any, anchor_element: Any, counters: dict[str, int]) -> None:
        self.doc = doc
        self.cursor = anchor_element
        self.counters = counters

    @classmethod
    def at_section(cls, doc: Any, key: str, counters: dict[str, int]) -> _SampleSectionWriter:
        return cls(doc, _section_anchor(doc, key)._p, counters)

    @classmethod
    def before_signature(cls, doc: Any, counters: dict[str, int]) -> _SampleSectionWriter:
        tbl = _signature_table(doc)._tbl
        prev = tbl.getprevious()
        while prev is not None and prev.tag == qn("w:p") and not "".join(prev.itertext()).strip():
            prev = prev.getprevious()
        return cls(doc, prev, counters)

    def _place(self, element: Any) -> None:
        self.cursor.addnext(element)
        self.cursor = element

    def _para(self, style: str) -> Paragraph:
        p = OxmlElement("w:p")
        self._place(p)
        para = Paragraph(p, self.doc._body)
        para.style = self.doc.styles[style]
        return para

    def heading(self, text: str) -> Paragraph:
        para = self._para("Heading 2")
        para.add_run(text)
        return para

    def text(self, text: str) -> Paragraph:
        para = self._para("RI Body")
        for part in re.split(r"(\*\*[^*]+\*\*|\*[^*]+\*)", text):
            if not part:
                continue
            if part.startswith("**"):
                para.add_run(part[2:-2]).bold = True
            elif part.startswith("*"):
                para.add_run(part[1:-1]).italic = True
            else:
                para.add_run(part)
        return para

    def bullets(self, items: list[str]) -> None:
        for item in items:
            para = self.text("•\t" + item)
            para.paragraph_format.left_indent = Cm(0.75)
            para.paragraph_format.first_line_indent = Cm(-0.5)
            para.paragraph_format.space_after = Pt(2)

    def caption(self, kind: str, text: str) -> Paragraph:
        self.counters[kind] += 1
        n = self.counters[kind]
        para = self._para("RI Caption")
        if kind == "Tablo":
            para.paragraph_format.keep_with_next = True
        para.add_run(f"{kind} ").bold = True
        _seq_field(para, kind, n)
        para.add_run(". ").bold = True
        para.add_run(text)
        return para

    def table(
        self,
        headers: list[str],
        rows: list[list[Any]],
        caption: str,
        *,
        col_widths_cm: list[float] | None = None,
    ) -> Table:
        self.caption("Tablo", caption)
        cols = len(headers)
        tbl = self.doc.add_table(rows=len(rows) + 1, cols=cols)
        self._place(tbl._tbl)
        tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        _table_borders(tbl)
        widths = col_widths_cm or [TEXT_WIDTH_CM / cols] * cols
        for j, name in enumerate(headers):
            _cell_text(tbl.cell(0, j), name, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)
        trpr = tbl.rows[0]._tr.get_or_add_trPr()
        el = OxmlElement("w:tblHeader")
        el.set(qn("w:val"), "true")
        trpr.append(el)
        for i, row in enumerate(rows, start=1):
            for j, val in enumerate(row):
                numeric = isinstance(val, (int, float)) and not isinstance(val, bool)
                shown = f"{val:.2f}".replace(".", ",") if isinstance(val, float) else str(val)
                _cell_text(
                    tbl.cell(i, j),
                    shown,
                    align=WD_ALIGN_PARAGRAPH.RIGHT if numeric else WD_ALIGN_PARAGRAPH.LEFT,
                )
        for row in tbl.rows:
            row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
            for j, cell in enumerate(row.cells):
                cell.width = Cm(widths[j])
        self._para("RI Body").paragraph_format.space_after = Pt(2)
        return tbl

    def figure(self, image: Path, caption: str, *, width_cm: float = 14.0) -> None:
        para = self._para("RI Caption")
        para.paragraph_format.keep_with_next = True
        para.add_run().add_picture(str(image), width=Cm(width_cm))
        self.caption("Şekil", caption)

    def references(self, entries: list[str], *, title: str = "Kaynaklar") -> None:
        self.heading(title)
        for entry in entries:
            para = self._para("RI Reference")
            para.add_run(entry)


def _add_dummy_figure(writer: _SampleSectionWriter) -> None:
    """Create a temporary synthetic chart PNG and delete it unconditionally in finally."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(4, 2.4), dpi=100)
    tmp_path: Path | None = None
    try:
        groups = [row[0] for row in SUMMARY_ROWS]
        rates = [row[2] for row in SUMMARY_ROWS]
        ax.bar(groups, rates, color="#1F3A5F")
        ax.set_ylabel("Oran")
        ax.set_title("ÖRNEK (kurgusal)")
        fig.tight_layout()
        fd, name = tempfile.mkstemp(prefix="ri_sample_figure_", suffix=".png")
        os.close(fd)
        tmp_path = Path(name)
        fig.savefig(tmp_path)
        writer.figure(tmp_path, "ÖRNEK (kurgusal) şekil", width_cm=9.0)
    finally:
        plt.close(fig)
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def build(
    broken: bool = False,
    out: Path | None = None,
    *,
    template_path: Path | None = None,
) -> Path:
    """Build a synthetic T07 sample report DOCX (valid when broken=False, invalid when True)."""
    tpl = template_path or default_template_path()
    doc = Document(str(tpl))
    _ensure_styles(doc)
    for p in doc.paragraphs:
        if any(_is_label(p.text, lb) for lb in HEADING_LABELS):
            _set_outline(p._p.get_or_add_pPr(), 0)

    counters: dict[str, int] = {"Şekil": 0, "Tablo": 0}
    _fill_cover(doc, TITLE, "ÖRNEK", "ÖRNEK")
    _fill_general_info(
        doc,
        {
            "subject": "Kurgusal örnek konu (altyapı testi)",
            "lead": "ÖRNEK",
            "advisor": "ÖRNEK",
            "dates": "Proje başlamadı — örnek belge",
        },
    )
    _fill_date(doc, "01.01.2026 (örnek)")

    w = _SampleSectionWriter.at_section(doc, "intro", counters)
    w.text(
        "**Bu belge kurgusal bir ÖRNEK ve altyapı testidir; gerçek proje sonucu içermez.** "
        "Tablo ve şekildeki değerler tamamen kurgusaldır."
    )
    w.text(
        "Benzer bir yaklaşım daha önce örnek bir çalışmada ele alınmıştır (Demir, 2019). "
        "Ölçüm yöntemi için kurgusal bir öneri de bulunmaktadır (Kaya ve Yıldız, 2021)."
    )

    w = _SampleSectionWriter.at_section(doc, "work", counters)
    w.heading("Kurgusal veriyle biçim testi")
    w.text("Gruplara göre kurgusal oranlar Tablo 1'de, aynı değerler Şekil 1'de özetlenmiştir.")
    w.table(
        SUMMARY_HEADERS,
        SUMMARY_ROWS,
        "ÖRNEK (kurgusal): gruplara göre oran ve %95 güven aralığı",
        col_widths_cm=[3.0, 2.0, 3.0, 3.0, 3.0],
    )
    _add_dummy_figure(w)
    w.text("Analiz ayrıntıları önceki örnek çalışmayla tutarlıdır (Yılmaz, 2023).")
    if broken:
        w.text("Ek ayrıntılar Tablo 2'de yer almaktadır (Öztürk, 2020). [DOĞRULANMADI]")

    w = _SampleSectionWriter.at_section(doc, "result", counters)
    w.text(
        "Örnek belgede şablon bölümleri, gerçek başlık düzeyleri, SEQ alanlı şekil/tablo "
        "başlıkları ve kaynakça birlikte üretilmiştir."
    )
    w = _SampleSectionWriter.at_section(doc, "outputs", counters)
    w.bullets(["Yayın, sunum veya başka çıktı yoktur (örnek belge)."])
    w = _SampleSectionWriter.at_section(doc, "expenses", counters)
    w.text("Harcama yoktur (örnek belge).")

    _SampleSectionWriter.before_signature(doc, counters).references(REFERENCES)

    target = out or (
        Path(tempfile.gettempdir())
        / ("sample-report-broken.docx" if broken else "sample-report.docx")
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(target))
    return target


def main() -> int:
    ap = argparse.ArgumentParser(description="Build synthetic TÜBİTAK 2209-A T07 fixture DOCX.")
    ap.add_argument(
        "--broken",
        action="store_true",
        help="Inject deliberate citation/placeholder errors.",
    )
    ap.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Target DOCX path (defaults to temp dir).",
    )
    args = ap.parse_args()
    print(build(broken=args.broken, out=args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
