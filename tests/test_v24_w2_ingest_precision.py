"""Wave 2D Scientific Document Ingestion Precision Tests:
- JATS XML formula preservation (<tex-math> priority without <mml:math> duplication, MathML
  fallback normalization, structured metadata["equations"]) & inline <xref ref-type="bibr">
  citation anchoring (metadata["inline_citations"] cross-referenced with _extract_ref_list)
- PDF multi-page table continuation merging ((continued)/(cont.)/(devamı)/(devam) + implicit
  header overlap, headerless continuation, continued_pages metadata, 0 single-page regression)
- PDF XY-Cut++ wide table/figure bbox pre-masking preserving 2-column reading order without
  splitting wide tables across columns
- PDF structured References / Kaynakça extraction (DOI, arXiv ID, year) under in_references_state
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from research_intel.ingest.jats import parse_jats_bytes
from research_intel.ingest.pdf_light import (
    _MAX_PDF_PARSED_REFERENCES,
    _extract_pdf_references,
    _TextBox,
    _xycut_order_with_status,
    anchor_quote,
    parse_pdf,
)
from tests.conftest import make_text_pdf
from tests.test_pdf_layout_v21 import _make_positioned_pdf


def _line_op(x0: float, y0: float, x1: float, y1: float, *, lw: float = 0.75) -> str:
    return f"0 0 0 RG {lw:.2f} w {x0:.2f} {y0:.2f} m {x1:.2f} {y1:.2f} l S"


def _stroke_rect_op(x: float, y: float, w: float, h: float, *, lw: float = 0.8) -> str:
    return f"0 0 0 RG {lw:.2f} w {x:.2f} {y:.2f} {w:.2f} {h:.2f} re S"


# ---------------------------------------------------------------------------
# 1. JATS XML: <tex-math> + <mml:math> Preservation & <xref ref-type="bibr">
# ---------------------------------------------------------------------------


def test_jats_equation_preservation_tex_math_priority_and_mml_fallback() -> None:
    """<tex-math> is preserved without duplicating sibling <mml:math>; MathML-only normalizes."""
    jats_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<article xmlns:mml="http://www.w3.org/1998/Math/MathML" article-type="research-article">
  <front>
    <article-meta>
      <title-group>
        <article-title>Formula Fidelity in Deterministic JATS Ingestion</article-title>
      </title-group>
      <abstract id="abs-1">
        <p>We evaluate significance at <inline-formula id="if-abs"><alternatives>
          <tex-math>\\alpha = 0.05</tex-math>
          <mml:math><mml:mi>\xce\xb1</mml:mi><mml:mo>=</mml:mo><mml:mn>0.05</mml:mn></mml:math>
        </alternatives></inline-formula> across all trials.</p>
      </abstract>
    </article-meta>
  </front>
  <body>
    <sec id="sec-methods">
      <title>1. Methods</title>
      <p>The empirical mean is defined below without duplicating MathML fallback tokens.</p>
      <disp-formula id="eq-1">
        <label>(1)</label>
        <alternatives>
          <tex-math><![CDATA[
\\documentclass[12pt]{minimal}
\\usepackage{amsmath}
\\begin{document}
\\bar{x} = \\frac{1}{n} \\sum_{i=1}^{n} x_i
\\end{document}
          ]]></tex-math>
          <mml:math>
            <mml:mrow>
              <mml:mover><mml:mi>x</mml:mi><mml:mo>\xc2\xaf</mml:mo></mml:mover>
              <mml:mo>=</mml:mo>
              <mml:mfrac><mml:mn>1</mml:mn><mml:mi>n</mml:mi></mml:mfrac>
              <mml:msubsup><mml:mo>\xe2\x88\x91</mml:mo><mml:mrow><mml:mi>i</mml:mi><mml:mo>=</mml:mo><mml:mn>1</mml:mn></mml:mrow><mml:mi>n</mml:mi></mml:msubsup>
              <mml:msub><mml:mi>x</mml:mi><mml:mi>i</mml:mi></mml:msub>
            </mml:mrow>
          </mml:math>
        </alternatives>
      </disp-formula>
      <p>When LaTeX is absent, pure MathML normalizes cleanly:
        <disp-formula id="eq-2">
          <label>(2)</label>
          <mml:math>
            <mml:semantics>
              <mml:mrow>
                <mml:mi>E</mml:mi><mml:mo>=</mml:mo><mml:mi>m</mml:mi>
                <mml:msup><mml:mi>c</mml:mi><mml:mn>2</mml:mn></mml:msup>
              </mml:mrow>
              <mml:annotation encoding="application/x-tex">DUPLICATE_ANN</mml:annotation>
            </mml:semantics>
          </mml:math>
        </disp-formula>
        and inline threshold <inline-formula id="if-mml">
          <mml:math>
            <mml:mi>p</mml:mi><mml:mo>&lt;</mml:mo><mml:mn>0.001</mml:mn>
          </mml:math>
        </inline-formula> with fraction <inline-formula id="if-frac">
          <mml:math>
            <mml:mfrac>
              <mml:mrow><mml:mi>a</mml:mi><mml:mo>+</mml:mo><mml:mi>b</mml:mi></mml:mrow>
              <mml:mn>2</mml:mn>
            </mml:mfrac>
          </mml:math>
        </inline-formula>.
      </p>
    </sec>
  </body>
</article>
"""
    doc = parse_jats_bytes(jats_xml, source_id="src-jats-eq")

    # 1. LaTeX preserved cleanly; \documentclass stripped; sibling <mml:math> NOT duplicated
    assert r"\alpha = 0.05" in doc.full_text
    assert "\u03b1 = 0.05" not in doc.full_text  # MathML alpha skipped when <tex-math> present
    assert r"\bar{x} = \frac{1}{n} \sum_{i=1}^{n} x_i" in doc.full_text
    assert r"\documentclass" not in doc.full_text
    assert "\u2211" not in doc.full_text  # MathML summation symbol skipped when <tex-math> present

    # 2. MathML-only formulas normalized cleanly without duplicating <mml:annotation>
    assert "E = mc^2" in doc.full_text
    assert "DUPLICATE_ANN" not in doc.full_text
    assert "p < 0.001" in doc.full_text
    assert "(a + b)/2" in doc.full_text

    # 3. Structured metadata["equations"]
    eqs = doc.metadata["equations"]
    assert len(eqs) == 5
    by_id = {e["equation_id"]: e for e in eqs}

    assert by_id["if-abs"]["kind"] == "inline"
    assert by_id["if-abs"]["format"] == "latex"
    assert by_id["if-abs"]["latex"] == r"\alpha = 0.05"
    assert by_id["if-abs"]["section"] == "Abstract"

    assert by_id["eq-1"]["kind"] == "display"
    assert by_id["eq-1"]["label"] == "(1)"
    assert by_id["eq-1"]["format"] == "latex"
    assert by_id["eq-1"]["latex"] == r"\bar{x} = \frac{1}{n} \sum_{i=1}^{n} x_i"
    assert by_id["eq-1"]["section"] == "1. Methods"
    assert by_id["eq-1"]["xpath"] and "disp-formula" in by_id["eq-1"]["xpath"]

    assert by_id["eq-2"]["kind"] == "display"
    assert by_id["eq-2"]["label"] == "(2)"
    assert by_id["eq-2"]["format"] == "mathml"
    assert by_id["eq-2"]["latex"] is None
    assert by_id["eq-2"]["text"] == "E = mc^2"

    assert by_id["if-mml"]["kind"] == "inline"
    assert by_id["if-mml"]["format"] == "mathml"
    assert by_id["if-mml"]["text"] == "p < 0.001"

    assert by_id["if-frac"]["text"] == "(a + b)/2"

    # 4. anchor_quote still works deterministically on formula-containing text
    span = anchor_quote(doc, r"We evaluate significance at \alpha = 0.05 across all trials.")
    assert span.anchor_verified is True
    assert span.anchor_status == "exact_match"
    assert span.section_path == "Abstract"


def test_jats_inline_xref_citations_and_ref_list_cross_reference() -> None:
    """<xref ref-type='bibr'> records exact full_text char_offsets and links to ref-list."""
    jats_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<article article-type="research-article">
  <front>
    <article-meta>
      <title-group><article-title>Inline Citation Linking Benchmark</article-title></title-group>
      <abstract id="abs">
        <p>Agreement metrics build on Cohen <xref ref-type="bibr" rid="r1">[1]</xref>.</p>
      </abstract>
    </article-meta>
  </front>
  <body>
    <sec id="s-intro">
      <title>1. Introduction</title>
      <p>Prior studies <xref ref-type="bibr" rid="r1 r2">[1, 2]</xref> established strict
      reporting guidelines, as depicted in <xref ref-type="fig" rid="fig-1">Figure 1</xref>
      and <xref ref-type="table" rid="tbl-1">Table 1</xref>.</p>
      <p>Re-citing <xref ref-type="bibr" rid="r1">[1]</xref> in a second paragraph and using
      superscript<sup><xref ref-type="bibr" rid="r3">3</xref></sup> preserves exact offsets.</p>
    </sec>
  </body>
  <back>
    <ref-list>
      <ref id="r1">
        <label>1</label>
        <mixed-citation>
          <surname>Cohen</surname>
          <article-title>A coefficient of agreement</article-title>
          <year>1960</year>
          <pub-id pub-id-type="doi">10.1177/001316446002000104</pub-id>
        </mixed-citation>
      </ref>
      <ref id="r2">
        <label>2</label>
        <mixed-citation>
          <surname>Page</surname>
          <article-title>The PRISMA 2020 statement</article-title>
          <year>2021</year>
          <pub-id pub-id-type="doi">10.1136/bmj.n71</pub-id>
        </mixed-citation>
      </ref>
      <ref id="r3">
        <label>3</label>
        <mixed-citation>
          <surname>Vaswani</surname>
          <article-title>Attention is all you need</article-title>
          <year>2017</year>
          <pub-id pub-id-type="doi">10.48550/arXiv.1706.03762</pub-id>
        </mixed-citation>
      </ref>
    </ref-list>
  </back>
</article>
"""
    doc = parse_jats_bytes(jats_xml, source_id="src-jats-xref")
    cits = doc.metadata["inline_citations"]
    refs = {r["ref_id"]: r for r in doc.metadata["parsed_references"]}

    # Non-bibr xrefs (fig-1, tbl-1) must NOT appear in inline_citations
    assert all(c["rid"] not in {"fig-1", "tbl-1"} for c in cits)
    assert [(c["rid"], c["label"], c["section"]) for c in cits] == [
        ("r1", "[1]", "Abstract"),
        ("r1", "[1, 2]", "1. Introduction"),
        ("r2", "[1, 2]", "1. Introduction"),
        ("r1", "[1]", "1. Introduction"),
        ("r3", "3", "1. Introduction"),
    ]

    # Every char_offset points directly to the exact citation label in doc.full_text
    for cit in cits:
        off = cit["char_offset"]
        lbl = cit["label"]
        assert isinstance(off, int)
        assert doc.full_text[off : off + len(lbl)] == lbl
        assert cit["rid"] in refs

    # Repeated "[1]" in Abstract vs 1. Introduction must have strictly increasing distinct offsets
    r1_single_offsets = [c["char_offset"] for c in cits if c["rid"] == "r1" and c["label"] == "[1]"]
    assert len(r1_single_offsets) == 2
    assert r1_single_offsets[0] < r1_single_offsets[1]

    # Cross-reference with _extract_ref_list
    assert refs[cits[0]["rid"]]["doi"] == "10.1177/001316446002000104"
    assert refs[cits[2]["rid"]]["year"] == 2021
    assert refs[cits[-1]["rid"]]["first_author"] == "Vaswani"


def test_jats_xxe_entity_protection_preserved_with_formulas() -> None:
    """XXE <!ENTITY rejection stays fail-closed even when formula/xref tags are present."""
    evil_xml = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE article [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<article><body><sec><title>T</title><p>&xxe;<inline-formula>"
        b"<tex-math>x=1</tex-math></inline-formula></p></sec></body></article>"
    )
    with pytest.raises(ValueError, match="ENTITY"):
        parse_jats_bytes(evil_xml)


# ---------------------------------------------------------------------------
# 2. PDF Multi-Page Table Continuation Merging (EN & TR + Implicit Overlap)
# ---------------------------------------------------------------------------


def test_pdf_multipage_table_merge_english_continued_repeated_header(tmp_path: Path) -> None:
    """2-page booktabs '(continued)' table with repeated headers merges into 1 ExtractedTable."""
    page1: list[tuple[float, float, float, str] | str] = [
        (54, 775, 9.5, "Table 1. Comparative Diagnostic Accuracy Across Cohorts"),
        _line_op(54, 762, 540, 762, lw=1.2),
        (60, 748, 9.0, "Model"),
        (210, 748, 9.0, "Cohort N"),
        (340, 748, 9.0, "Sensitivity"),
        (455, 748, 9.0, "F1 Score"),
        _line_op(54, 740, 540, 740, lw=0.7),
        (60, 724, 9.0, "Baseline BM25"),
        (210, 724, 9.0, "480"),
        (340, 724, 9.0, "0.812"),
        (455, 724, 9.0, "0.794"),
        (60, 708, 9.0, "Turkish Stemmed"),
        (210, 708, 9.0, "480"),
        (340, 708, 9.0, "0.918"),
        (455, 708, 9.0, "0.903"),
        _line_op(54, 700, 540, 700, lw=1.2),
    ]
    page2: list[tuple[float, float, float, str] | str] = [
        (54, 775, 9.5, "Table 1 (continued). Comparative Diagnostic Accuracy Across Cohorts"),
        _line_op(54, 762, 540, 762, lw=1.2),
        (60, 748, 9.0, "Model"),
        (210, 748, 9.0, "Cohort N"),
        (340, 748, 9.0, "Sensitivity"),
        (455, 748, 9.0, "F1 Score"),
        _line_op(54, 740, 540, 740, lw=0.7),
        (60, 724, 9.0, "Hybrid RRF"),
        (210, 724, 9.0, "480"),
        (340, 724, 9.0, "0.942"),
        (455, 724, 9.0, "0.931"),
        (60, 708, 9.0, "Deep Referee"),
        (210, 708, 9.0, "480"),
        (340, 708, 9.0, "0.956"),
        (455, 708, 9.0, "0.948"),
        _line_op(54, 700, 540, 700, lw=1.2),
    ]
    pdf_path = _make_positioned_pdf(tmp_path / "multipage_en_continued.pdf", [page1, page2])
    doc = parse_pdf(pdf_path, extract_tables=True)

    assert len(doc.tables) == 1
    assert len(doc.pages[0].tables) == 1
    assert len(doc.pages[1].tables) == 0

    tbl = doc.tables[0]
    assert tbl.page_no == 1
    assert tbl.table_index == 0
    assert tbl.headers == ["Model", "Cohort N", "Sensitivity", "F1 Score"]
    assert tbl.rows == [
        ["Baseline BM25", "480", "0.812", "0.794"],
        ["Turkish Stemmed", "480", "0.918", "0.903"],
        ["Hybrid RRF", "480", "0.942", "0.931"],
        ["Deep Referee", "480", "0.956", "0.948"],
    ]
    assert tbl.caption == "Table 1. Comparative Diagnostic Accuracy Across Cohorts"
    assert doc.metadata["continued_pages"] == {"0": [2]}
    assert doc.metadata["table_extraction"]["continued_pages"] == {"0": [2]}
    assert doc.metadata["table_extraction"]["merged_multipage_tables"] == 1


def test_pdf_multipage_table_merge_turkish_devami_headerless_continuation(tmp_path: Path) -> None:
    """2-page Turkish table with 'Tablo 1 (devamı)' and no repeated header preserves all rows."""
    page1: list[tuple[float, float, float, str] | str] = [
        (54, 775, 9.5, "Tablo 1. Türkçe Sınıflandırma Performansı"),
        _line_op(54, 762, 540, 762, lw=1.2),
        (60, 748, 9.0, "Yöntem"),
        (240, 748, 9.0, "Örneklem"),
        (400, 748, 9.0, "Doğruluk"),
        _line_op(54, 740, 540, 740, lw=0.7),
        (60, 724, 9.0, "Kontrol"),
        (240, 724, 9.0, "120"),
        (400, 724, 9.0, "0.78"),
        (60, 708, 9.0, "Deney-A"),
        (240, 708, 9.0, "120"),
        (400, 708, 9.0, "0.86"),
        _line_op(54, 700, 540, 700, lw=1.2),
    ]
    # Page 2: standalone Turkish continuation caption + headerless continuation rows
    page2: list[tuple[float, float, float, str] | str] = [
        (54, 775, 9.5, "Tablo 1 (devamı)"),
        _line_op(54, 762, 540, 762, lw=1.2),
        (60, 746, 9.0, "Deney-B"),
        (240, 746, 9.0, "120"),
        (400, 746, 9.0, "0.91"),
        (60, 730, 9.0, "Deney-C"),
        (240, 730, 9.0, "120"),
        (400, 730, 9.0, "0.95"),
        _line_op(54, 722, 540, 722, lw=1.2),
    ]
    # Page 3: 3-page chain with '(devam)' variant
    page3: list[tuple[float, float, float, str] | str] = [
        (54, 775, 9.5, "Tablo 1 (devam)"),
        _line_op(54, 762, 540, 762, lw=1.2),
        (60, 748, 9.0, "Yöntem"),
        (240, 748, 9.0, "Örneklem"),
        (400, 748, 9.0, "Doğruluk"),
        _line_op(54, 740, 540, 740, lw=0.7),
        (60, 724, 9.0, "Deney-D"),
        (240, 724, 9.0, "120"),
        (400, 724, 9.0, "0.97"),
        _line_op(54, 716, 540, 716, lw=1.2),
    ]
    pdf_path = _make_positioned_pdf(tmp_path / "multipage_tr_devami.pdf", [page1, page2, page3])
    doc = parse_pdf(pdf_path, extract_tables=True)

    assert len(doc.tables) == 1
    tbl = doc.tables[0]
    assert tbl.page_no == 1
    assert tbl.headers == ["Yöntem", "Örneklem", "Doğruluk"]
    # Deney-B (headerless p2) + Deney-D (repeated header p3) both merged without loss/dup
    assert tbl.rows == [
        ["Kontrol", "120", "0.78"],
        ["Deney-A", "120", "0.86"],
        ["Deney-B", "120", "0.91"],
        ["Deney-C", "120", "0.95"],
        ["Deney-D", "120", "0.97"],
    ]
    assert doc.metadata["continued_pages"] == {"0": [2, 3]}


def test_pdf_multipage_table_implicit_overlap_and_distinct_table_guards(tmp_path: Path) -> None:
    """Implicit spillover merges; distinct tables, non-adjacent pages & single-page do not."""
    def _gridded_page(
        caption: str | None,
        rows: list[tuple[str, str, str]],
    ) -> list[tuple[float, float, float, str] | str]:
        xs = [54.0, 210.0, 365.0, 540.0]
        ys = [762.0 - 20.0 * k for k in range(len(rows) + 1)]
        ops: list[tuple[float, float, float, str] | str] = []
        if caption:
            ops.append((54, 775, 9.5, caption))
        for yy in ys:
            ops.append(_line_op(xs[0], yy, xs[-1], yy, lw=0.75))
        for xx in xs:
            ops.append(_line_op(xx, ys[0], xx, ys[-1], lw=0.75))
        for r_i, (a, b, c) in enumerate(rows):
            ty = ys[r_i] - 14.0
            ops.extend(
                [(xs[0] + 6, ty, 9.0, a), (xs[1] + 6, ty, 9.0, b), (xs[2] + 6, ty, 9.0, c)]
            )
        return ops

    # Case A: Page 1 captioned + Page 2 uncaptioned with identical headers -> implicit merge
    p1 = _gridded_page(
        "Table 1. Latency Profile",
        [("Stage", "Latency", "Status"), ("Parse", "110.2", "PASS"), ("Index", "14.5", "PASS")],
    )
    p2 = _gridded_page(
        None,
        [("Stage", "Latency", "Status"), ("Verify", "22.1", "PASS"), ("Export", "8.4", "PASS")],
    )
    # Page 3: DISTINCT Table 2 with same headers -> MUST NOT merge into Table 1!
    p3 = _gridded_page(
        "Table 2. Secondary Benchmark",
        [("Stage", "Latency", "Status"), ("Batch", "55.0", "PASS")],
    )
    # Page 4: Table 2 (cont.) -> merges into Table 2!
    p4 = _gridded_page(
        "Table 2 (cont.)",
        [("Stage", "Latency", "Status"), ("Audit", "12.0", "PASS")],
    )
    pdf_path = _make_positioned_pdf(tmp_path / "implicit_and_distinct.pdf", [p1, p2, p3, p4])
    doc = parse_pdf(pdf_path, extract_tables=True)

    assert len(doc.tables) == 2
    assert doc.tables[0].page_no == 1
    assert doc.tables[0].rows == [
        ["Parse", "110.2", "PASS"],
        ["Index", "14.5", "PASS"],
        ["Verify", "22.1", "PASS"],
        ["Export", "8.4", "PASS"],
    ]
    assert doc.tables[1].page_no == 3
    assert doc.tables[1].caption == "Table 2. Secondary Benchmark"
    assert doc.tables[1].rows == [["Batch", "55.0", "PASS"], ["Audit", "12.0", "PASS"]]
    assert doc.metadata["continued_pages"] == {"0": [2], "1": [4]}

    # Case B: Non-consecutive pages (table on p1, prose on p2, same-header table on p3) -> NO merge
    prose_p2: list[tuple[float, float, float, str] | str] = [
        (54, 760, 10.0, "Pure prose page breaking consecutive page adjacency."),
    ]
    gap_pdf = _make_positioned_pdf(tmp_path / "non_adjacent.pdf", [p1, prose_p2, p2])
    gap_doc = parse_pdf(gap_pdf, extract_tables=True)
    assert len(gap_doc.tables) == 2
    assert "continued_pages" not in gap_doc.metadata

    # Case C: Single-page table -> ZERO continued_pages metadata added
    single_pdf = _make_positioned_pdf(tmp_path / "single_table_only.pdf", [p1])
    single_doc = parse_pdf(single_pdf, extract_tables=True)
    assert len(single_doc.tables) == 1
    assert "continued_pages" not in single_doc.metadata
    assert "continued_pages" not in single_doc.metadata["table_extraction"]


# ---------------------------------------------------------------------------
# 3. PDF XY-Cut++ Pre-Masking for Wide Tables & Figures on 2-Column Pages
# ---------------------------------------------------------------------------


def test_pdf_xycut_premasking_wide_table_in_two_column_page(tmp_path: Path) -> None:
    """Wide 4-column table straddling central gutter must NOT break 2-col X-cut or split in half."""
    # Page width 595.28, height 841.89.
    # Left col: x=54..265; Right col: x=320..540; Central gutter: x=265..320 (mid ~292).
    # Wide booktabs table at y=580..480 (top-down top=262..362) has Col 3 at x=275..345 bridging
    # the central gutter! Without pre-masking, Col 3 destroys the X-gutter or splits the table.
    page_ops: list[tuple[float, float, float, str] | str] = [
        # Upper 2-column prose
        (54, 780, 9.5, "1. Introduction"),
        (320, 780, 9.5, "Upper right column line one"),
        (54, 762, 9.5, "Upper left column alpha line"),
        (320, 762, 9.5, "Upper right column line two"),
        (54, 744, 9.5, "Upper left column beta line"),
        (320, 744, 9.5, "Upper right column line three"),
        (54, 726, 9.5, "Upper left column gamma line"),
        (320, 726, 9.5, "Upper right column line four"),
        # Wide table spanning both columns in middle of page
        (54, 648, 9.5, "Table 1. Wide Multi-Column Metrics"),
        _line_op(54, 636, 540, 636, lw=1.2),  # toprule
        (60, 622, 9.0, "Method"),
        (170, 622, 9.0, "Recall"),
        (280, 622, 9.0, "PrecisionScore"),  # bridges central gutter x=280..350!
        (435, 622, 9.0, "LatencyMs"),
        _line_op(54, 614, 540, 614, lw=0.7),  # midrule
        (60, 598, 9.0, "MethodAlpha"),
        (170, 598, 9.0, "0.881"),
        (280, 598, 9.0, "0.902MidBridge"),
        (435, 598, 9.0, "14.2"),
        (60, 582, 9.0, "MethodBeta"),
        (170, 582, 9.0, "0.944"),
        (280, 582, 9.0, "0.951MidBridge"),
        (435, 582, 9.0, "18.7"),
        _line_op(54, 574, 540, 574, lw=1.2),  # bottomrule
        # Lower 2-column prose below wide table
        (54, 510, 9.5, "2. Discussion"),
        (320, 510, 9.5, "Lower right column line one"),
        (54, 492, 9.5, "Lower left column delta line"),
        (320, 492, 9.5, "Lower right column line two"),
        (54, 474, 9.5, "Lower left column epsilon line"),
        (320, 474, 9.5, "Lower right column line three"),
        (54, 456, 9.5, "Lower left column zeta line"),
        (320, 456, 9.5, "Lower right column line four"),
    ]
    pdf_path = _make_positioned_pdf(tmp_path / "twocol_wide_table.pdf", [page_ops])
    doc = parse_pdf(pdf_path, extract_tables=True)

    # 1. XY-Cut++ stayed in multi-column mode (wide table did NOT collapse page to 1-col)
    assert doc.metadata["layout_modes"]["1"] == "xycut_multicolumn"

    txt = doc.pages[0].text
    # 2. Upper-left completes before upper-right; both appear before wide table
    assert txt.index("Upper left column gamma line") < txt.index("Upper right column line one")
    assert txt.index("Upper right column line four") < txt.index("MethodAlpha")

    # 3. Wide table stays intact in row-major order (NOT split into left cells vs right cells)
    assert "MethodAlpha 0.881 0.902MidBridge 14.2" in txt
    assert "MethodBeta 0.944 0.951MidBridge 18.7" in txt
    assert txt.index("MethodAlpha 0.881 0.902MidBridge 14.2") < txt.index(
        "MethodBeta 0.944 0.951MidBridge 18.7"
    )

    # 4. Lower-left completes before lower-right, both after wide table
    assert txt.index("MethodBeta 0.944 0.951MidBridge 18.7") < txt.index("2. Discussion")
    assert txt.index("Lower left column zeta line") < txt.index("Lower right column line one")

    # 5. Structured table extraction and quote anchoring also succeed
    assert len(doc.tables) == 1
    assert doc.tables[0].rows == [
        ["MethodAlpha", "0.881", "0.902MidBridge", "14.2"],
        ["MethodBeta", "0.944", "0.951MidBridge", "18.7"],
    ]
    sp = anchor_quote(doc, "Lower left column epsilon line")
    assert sp.anchor_verified is True


def test_pdf_xycut_premasking_wide_figure_frame_without_table_extractor(tmp_path: Path) -> None:
    """Wide stroked figure frame in a 2-column page is pre-masked even when extract_tables=False."""
    page_ops: list[tuple[float, float, float, str] | str] = [
        (54, 780, 9.5, "Left prose alpha one"),
        (320, 780, 9.5, "Right prose beta one"),
        (54, 762, 9.5, "Left prose alpha two"),
        (320, 762, 9.5, "Right prose beta two"),
        (54, 744, 9.5, "Left prose alpha three"),
        (320, 744, 9.5, "Right prose beta three"),
        # Wide stroked figure box (y=560..660 -> top-down 182..282) with gutter-bridging labels
        _stroke_rect_op(54, 560, 486, 100, lw=0.8),
        (75, 620, 9.0, "InputNode"),
        (265, 620, 9.0, "CenterRouterBox"),
        (445, 620, 9.0, "OutputSink"),
        (54, 500, 9.5, "Lower left prose one"),
        (320, 500, 9.5, "Lower right prose one"),
        (54, 482, 9.5, "Lower left prose two"),
        (320, 482, 9.5, "Lower right prose two"),
        (54, 464, 9.5, "Lower left prose three"),
        (320, 464, 9.5, "Lower right prose three"),
    ]
    pdf_path = _make_positioned_pdf(tmp_path / "twocol_wide_figure.pdf", [page_ops])
    doc = parse_pdf(pdf_path, extract_tables=False)

    assert doc.metadata["layout_modes"]["1"] == "xycut_multicolumn"
    txt = doc.pages[0].text
    assert txt.index("Left prose alpha three") < txt.index("Right prose beta one")
    assert txt.index("Right prose beta three") < txt.index("InputNode CenterRouterBox OutputSink")
    assert txt.index("InputNode CenterRouterBox OutputSink") < txt.index("Lower left prose one")
    assert txt.index("Lower left prose three") < txt.index("Lower right prose one")


def test_xycut_premasking_unit_box_conservation() -> None:
    """Verify _xycut_order_with_status conserves every box when masked_regions are active."""
    boxes = [
        _TextBox(54, 80, 260, 92, "UL1"),
        _TextBox(320, 80, 540, 92, "UR1"),
        _TextBox(54, 100, 260, 112, "UL2"),
        _TextBox(320, 100, 540, 112, "UR2"),
        _TextBox(60, 200, 150, 212, "CellA"),
        _TextBox(270, 200, 350, 212, "CellBridge"),
        _TextBox(430, 200, 520, 212, "CellC"),
        _TextBox(54, 300, 260, 312, "LL1"),
        _TextBox(320, 300, 540, 312, "LR1"),
        _TextBox(54, 320, 260, 332, "LL2"),
        _TextBox(320, 320, 540, 332, "LR2"),
    ]
    ordered, did_xcut = _xycut_order_with_status(
        boxes, 595.28, masked_regions=[(54.0, 195.0, 540.0, 225.0)]
    )
    assert did_xcut is True
    texts = [b.text for b in ordered]
    assert texts == [
        "UL1",
        "UL2",
        "UR1",
        "UR2",
        "CellA CellBridge CellC",
        "LL1",
        "LL2",
        "LR1",
        "LR2",
    ]


# ---------------------------------------------------------------------------
# 4. PDF Structured References Extraction under in_references_state
# ---------------------------------------------------------------------------


def test_pdf_parsed_references_english_doi_arxiv_multiline_and_appendix_stop(
    tmp_path: Path,
) -> None:
    """Extract DOI, arXiv ID, and year under References across pages and stop at Appendix."""
    pdf_path = make_text_pdf(
        tmp_path / "refs_en.pdf",
        [
            [
                "1. Introduction",
                "Body mentions an example identifier 10.9999/body.not.a.ref (2020) inline.",
                "References",
                "[1] Vaswani, A., Shazeer, N., Parmar, N. (2017). Attention is all you need.",
                "Advances in Neural Information Processing Systems. arXiv:1706.03762v5.",
                "[2] Cohen, J. (1960). A coefficient of agreement for nominal scales.",
                "Educational and Psychological Measurement, 20(1), 37-46. "
                "https://doi.org/10.1177/001316446002000104.",
            ],
            [
                "[3] Devlin, J., Chang, M.-W., Lee, K., & Toutanova, K. (2019). BERT pre-training.",
                "NAACL-HLT 2019. doi:10.18653/v1/N19-1423 and https://arxiv.org/abs/1810.04805.",
                "Appendix A",
                "Supplemental table citing 10.8888/appendix.not.a.ref (2025) after references.",
            ],
        ],
    )
    doc = parse_pdf(pdf_path, extract_tables=False)
    refs = doc.metadata["parsed_references"]

    assert len(refs) == 3
    assert all(r["doi"] != "10.9999/body.not.a.ref" for r in refs)
    assert all(r["doi"] != "10.8888/appendix.not.a.ref" for r in refs)

    assert refs[0]["label"] == "1"
    assert refs[0]["year"] == 2017
    assert refs[0]["arxiv_id"] == "1706.03762v5"
    assert refs[0]["doi"] is None
    assert refs[0]["first_author"] == "Vaswani"
    assert refs[0]["page_no"] == 1

    assert refs[1]["label"] == "2"
    assert refs[1]["year"] == 1960
    assert refs[1]["doi"] == "10.1177/001316446002000104"
    assert refs[1]["arxiv_id"] is None
    assert refs[1]["first_author"] == "Cohen"

    assert refs[2]["label"] == "3"
    assert refs[2]["year"] == 2019
    assert refs[2]["doi"] == "10.18653/v1/N19-1423"
    assert refs[2]["arxiv_id"] == "1810.04805"
    assert refs[2]["first_author"] == "Devlin"
    assert refs[2]["page_no"] == 2


def test_pdf_parsed_references_turkish_kaynakca_and_bounded_perf(tmp_path: Path) -> None:
    """Turkish Kaynakça unnumbered APA references parse cleanly and stay bounded & fast."""
    pdf_path = make_text_pdf(
        tmp_path / "refs_tr.pdf",
        [
            [
                "1. Giriş",
                "Bu çalışma Türkçe akademik kaynakça ayrıştırma başarımını ölçmektedir.",
                "Kaynakça",
                "Yılmaz, A., & Kaya, B. (2024). Türkçe bilimsel metinlerde atıf doğrulama.",
                "Türkiye Bilişim Dergisi, 15(2), 101-118. https://doi.org/10.5555/tbd.2024.15",
                "Demir, M. ve Çelik, S. (2023). Açık erişimli literatür sentez yöntemleri.",
                "Ön baskı arXiv:2311.09876v2.",
            ]
        ],
    )
    doc = parse_pdf(pdf_path, extract_tables=False)
    refs = doc.metadata["parsed_references"]

    assert len(refs) == 2
    assert refs[0]["first_author"] == "Yılmaz"
    assert refs[0]["year"] == 2024
    assert refs[0]["doi"] == "10.5555/tbd.2024.15"
    assert refs[0]["arxiv_id"] is None

    assert refs[1]["first_author"] == "Demir"
    assert refs[1]["year"] == 2023
    assert refs[1]["doi"] is None
    assert refs[1]["arxiv_id"] == "2311.09876v2"

    # Boundedness & speed check on huge synthetic reference list
    huge_lines = [
        (1, f"[{i}] Author{i}, A. (2024). Paper title {i}. https://doi.org/10.1000/perf.{i}")
        for i in range(1, 5000)
    ]
    t0 = time.perf_counter()
    bounded_refs = _extract_pdf_references(huge_lines)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert len(bounded_refs) == _MAX_PDF_PARSED_REFERENCES
    assert elapsed_ms < 500.0
