"""Wave 3 tests for R23-050 & R23-062:
- Graphical-Rule Fast Gate skipping pure-prose pages in ``pdf_light.py``
- Two-Pass Academic Booktabs (3-line APA/IEEE) Table Extractor (0% -> 100% recall)
- Bilingual Table/Figure Caption extraction & table-caption linking
- Bottom-band geometric Footnote detachment preserving body reading order
- Backward compatibility of additive ``ingest/models.py`` fields with ``SCHEMA_VERSION="2.0.0"``
- Pure-Python Synthesis Graph Analytics (Brandes betweenness, Support PageRank,
  ``contested_index``, frustrated-triangle detection, and Retraction SPOF Blast-Radius leaderboard)
- First-class CLI ``ri synthesis analyze [--input FILE] [--workspace DIR] [--top N] [--json]``
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pdfplumber
import pytest

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json
from research_intel.core.workspace import Workspace
from research_intel.ingest.models import CanonicalDocument, DocumentPage, ExtractedTable
from research_intel.ingest.pdf_light import (
    _page_has_table_geometry,
    anchor_quote,
    parse_pdf,
)
from research_intel.knowledge.store import add_claim, add_evidence
from research_intel.knowledge.synthesis_graph import (
    ResearchGap,
    SynthesisEdge,
    SynthesisGraph,
    analyze_synthesis_graph,
    validate_and_save_graph,
)
from research_intel.schemas import (
    SCHEMA_VERSION,
    ClaimRecord,
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EvidenceLink,
    EvidenceTier,
    EvidenceUnit,
    ExitCode,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceSpan,
    SourceVerification,
    VerificationStatus,
)
from tests.test_pdf_layout_v21 import _make_positioned_pdf


def _line_op(x0: float, y0: float, x1: float, y1: float, *, lw: float = 0.75) -> str:
    return f"0 0 0 RG {lw:.2f} w {x0:.2f} {y0:.2f} m {x1:.2f} {y1:.2f} l S"


def _rect_fill_op(
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    rgb: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> str:
    r, g, b = rgb
    return f"{r:.2f} {g:.2f} {b:.2f} rg {x:.2f} {y:.2f} {w:.2f} {h:.2f} re f"


def _make_verified_source(
    source_id: str,
    citekey: str,
    title: str,
    *,
    year: int = 2025,
    retracted: bool = False,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family="Yılmaz", given="Ayşe")],
            issued=CslIssued(date_parts=[[year]]),
            container_title="Journal of Deterministic Synthesis",
            DOI=f"10.1000/{citekey}",
        ),
        identifiers=SourceIdentifiers(doi=f"10.1000/{citekey}"),
        evidence_tier=(
            EvidenceTier.RETRACTED_BLOCKED if retracted else EvidenceTier.L1_FULLTEXT_SPAN
        ),
        lifecycle_status="blocked_retracted" if retracted else "verified",
        verification=SourceVerification(
            status=(
                VerificationStatus.RETRACTED_BLOCKED if retracted else VerificationStatus.VERIFIED
            ),
            reconciliation_score=0.98,
            retraction_status="retracted" if retracted else "clean",
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(ingest_method="oa_api"),
    )


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


# ---------------------------------------------------------------------------
# 1. R23-050 & R23-062: PDF Booktabs Tables, Fast Gate, Captions & Footnotes
# ---------------------------------------------------------------------------


def test_r23_062_booktabs_three_line_table_recovery_from_zero_baseline(tmp_path: Path) -> None:
    """Standard 3-line APA/IEEE booktabs table goes from 0% baseline pdfplumber -> 100% recovery."""
    page_ops: list[tuple[float, float, float, str] | str] = [
        (54, 775, 9.5, "Table 1. Comparative Diagnostic Accuracy Across Validation Cohorts"),
        _line_op(54, 762, 540, 762, lw=1.2),  # toprule
        (60, 748, 9.0, "Model"),
        (195, 748, 9.0, "Cohort N"),
        (320, 748, 9.0, "Sensitivity"),
        (445, 748, 9.0, "F1 Score"),
        _line_op(54, 740, 540, 740, lw=0.7),  # midrule
        (60, 724, 9.0, "Baseline BM25"),
        (195, 724, 9.0, "480"),
        (320, 724, 9.0, "0.812"),
        (445, 724, 9.0, "0.794"),
        (60, 708, 9.0, "Turkish Stemmed"),
        (195, 708, 9.0, "480"),
        (320, 708, 9.0, "0.918"),
        (445, 708, 9.0, "0.903"),
        (60, 692, 9.0, "Hybrid RRF"),
        (195, 692, 9.0, "480"),
        (320, 692, 9.0, "0.942"),
        (445, 692, 9.0, "0.931"),
        (60, 676, 9.0, "Deep Referee"),
        (195, 676, 9.0, "480"),
        (320, 676, 9.0, "0.956"),
        (445, 676, 9.0, "0.948"),
        _line_op(54, 668, 540, 668, lw=1.2),  # bottomrule
        (54, 635, 9.5, "Body prose below table confirms experimental validity across cohorts."),
    ]
    pdf_path = _make_positioned_pdf(tmp_path / "booktabs_3line.pdf", [page_ops])

    # Confirm 0% baseline on default gridded pdfplumber.extract_tables()
    with pdfplumber.open(str(pdf_path)) as pdf:
        assert (pdf.pages[0].extract_tables() or []) == []

    # Two-pass booktabs extractor recovers 100% of rows, unclipped headers, and linked caption
    doc = parse_pdf(pdf_path, source_id="src-bt-01", extract_tables=True)
    assert len(doc.tables) == 1
    assert len(doc.pages[0].tables) == 1
    tbl = doc.tables[0]
    assert tbl.page_no == 1
    assert tbl.strategy == "booktabs"
    assert tbl.bbox is not None
    assert tbl.headers == ["Model", "Cohort N", "Sensitivity", "F1 Score"]
    assert tbl.rows == [
        ["Baseline BM25", "480", "0.812", "0.794"],
        ["Turkish Stemmed", "480", "0.918", "0.903"],
        ["Hybrid RRF", "480", "0.942", "0.931"],
        ["Deep Referee", "480", "0.956", "0.948"],
    ]
    assert tbl.caption == "Table 1. Comparative Diagnostic Accuracy Across Validation Cohorts"
    assert doc.metadata["table_extraction"]["booktabs_tables"] == 1
    assert doc.metadata["table_extraction"]["gridded_tables"] == 0


def test_r23_062_booktabs_latex_thin_rects_stacked_tables_and_banner_guard(tmp_path: Path) -> None:
    """Thin filled LaTeX rects recover two stacked Turkish tables; tall dark banner is ignored."""
    page_tables: list[tuple[float, float, float, str] | str] = [
        (54, 780, 9.5, "Tablo 1. Birinci Deney Sonuçları"),
        _rect_fill_op(54, 766, 486, 1.0),  # thin toprule rect
        (60, 752, 9.0, "Yöntem"),
        (230, 752, 9.0, "Örneklem"),
        (390, 752, 9.0, "Doğruluk"),
        _rect_fill_op(54, 744, 486, 0.6),  # thin midrule rect
        (60, 728, 9.0, "Kontrol"),
        (230, 728, 9.0, "120"),
        (390, 728, 9.0, "0.78"),
        (60, 712, 9.0, "Deney"),
        (230, 712, 9.0, "120"),
        (390, 712, 9.0, "0.91"),
        _rect_fill_op(54, 704, 486, 1.0),  # thin bottomrule rect
        # Stacked second booktabs table lower on the same page
        (54, 520, 9.5, "Tablo 2. İkinci Kohort Özeti"),
        _rect_fill_op(54, 506, 486, 1.0),
        (60, 492, 9.0, "Kohort"),
        (230, 492, 9.0, "Medyan"),
        (390, 492, 9.0, "p-değeri"),
        _rect_fill_op(54, 484, 486, 0.6),
        (60, 468, 9.0, "Ankara"),
        (230, 468, 9.0, "42.5"),
        (390, 468, 9.0, "0.004"),
        (60, 452, 9.0, "İstanbul"),
        (230, 452, 9.0, "44.1"),
        (390, 452, 9.0, "0.002"),
        _rect_fill_op(54, 444, 486, 1.0),
    ]
    # Page 2: single tall dark header banner (must NOT be misread as a 2-rule booktabs table)
    page_banner: list[tuple[float, float, float, str] | str] = [
        _rect_fill_op(54, 740, 486, 36.0, rgb=(0.1, 0.1, 0.2)),
        "1 1 1 rg BT /F1 12.0 Tf 64.00 754.00 Td (Banner Header Text) Tj ET",
        "0 0 0 rg BT /F1 9.5 Tf 54.00 700.00 Td (Regular prose paragraph beneath banner.) Tj ET",
    ]
    pdf_path = _make_positioned_pdf(tmp_path / "stacked_booktabs.pdf", [page_tables, page_banner])
    doc = parse_pdf(pdf_path, extract_tables=True)

    assert len(doc.pages[0].tables) == 2
    assert len(doc.pages[1].tables) == 0
    t1, t2 = doc.pages[0].tables
    assert t1.strategy == "booktabs"
    assert t2.strategy == "booktabs"
    assert t1.caption == "Tablo 1. Birinci Deney Sonuçları"
    assert t2.caption == "Tablo 2. İkinci Kohort Özeti"
    assert t1.headers == ["Yöntem", "Örneklem", "Doğruluk"]
    assert len(t1.rows) == 2
    assert t2.headers == ["Kohort", "Medyan", "p-değeri"]
    assert len(t2.rows) == 2


def test_r23_062_gridded_table_pass1_and_caption_linking(tmp_path: Path) -> None:
    """Fully gridded tables still succeed on Pass 1 with strategy='gridded' and linked caption."""
    xs = [54.0, 200.0, 340.0, 540.0]
    ys = [762.0, 742.0, 722.0, 702.0]
    ops: list[tuple[float, float, float, str] | str] = [
        (54, 775, 9.5, "Table 2. Gridded Runtime Summary"),
    ]
    for yy in ys:
        ops.append(_line_op(xs[0], yy, xs[-1], yy, lw=0.75))
    for xx in xs:
        ops.append(_line_op(xx, ys[0], xx, ys[-1], lw=0.75))
    grid_rows = [
        ("Stage", "Latency", "Status"),
        ("PDF Parse", "145.2", "PASS"),
        ("FTS5 Query", "2.1", "PASS"),
    ]
    for r_i, (a, b, c) in enumerate(grid_rows):
        ty = ys[r_i] - 14.0
        ops.extend([(xs[0] + 6, ty, 9.0, a), (xs[1] + 6, ty, 9.0, b), (xs[2] + 6, ty, 9.0, c)])

    pdf_path = _make_positioned_pdf(tmp_path / "gridded.pdf", [ops])
    doc = parse_pdf(pdf_path, extract_tables=True)
    assert len(doc.tables) == 1
    tbl = doc.tables[0]
    assert tbl.strategy == "gridded"
    assert tbl.headers == ["Stage", "Latency", "Status"]
    assert tbl.rows == [["PDF Parse", "145.2", "PASS"], ["FTS5 Query", "2.1", "PASS"]]
    assert tbl.caption == "Table 2. Gridded Runtime Summary"


def test_r23_050_graphical_rule_fast_gate_skips_pure_prose_pages(tmp_path: Path) -> None:
    """Pure-prose pages with 0 horizontal/vertical ruling geometry bypass slow extract_tables()."""
    prose_page: list[tuple[float, float, float, str] | str] = [
        (54, 760, 10.0, "1 Introduction"),
        (54, 740, 9.5, "Pure prose paragraph without any horizontal or vertical graphical rules."),
        (54, 724, 9.5, "No lines, no rectangles, and no tabular border primitives exist here."),
    ]
    table_page: list[tuple[float, float, float, str] | str] = [
        (54, 775, 9.5, "Table 1. Compact Summary"),
        _line_op(54, 762, 540, 762, lw=1.0),
        (60, 748, 9.0, "Metric"),
        (300, 748, 9.0, "Value"),
        _line_op(54, 740, 540, 740, lw=0.7),
        (60, 724, 9.0, "Precision"),
        (300, 724, 9.0, "0.94"),
        (60, 708, 9.0, "Recall"),
        (300, 708, 9.0, "0.91"),
        _line_op(54, 700, 540, 700, lw=1.0),
    ]
    pages = [prose_page, prose_page, table_page, prose_page, prose_page]
    pdf_path = _make_positioned_pdf(tmp_path / "fast_gate_5p.pdf", pages)

    doc = parse_pdf(pdf_path, extract_tables=True)
    assert doc.page_count == 5
    assert len(doc.tables) == 1
    assert doc.tables[0].page_no == 3
    assert doc.metadata["table_extraction"]["fast_gate_skipped_pages"] == 4
    assert doc.metadata["table_extraction"]["booktabs_tables"] == 1

    # Direct unit test of _page_has_table_geometry fast-gate predicate
    empty_page = MagicMock()
    empty_page.lines = []
    empty_page.rects = []
    empty_page.edges = []
    assert _page_has_table_geometry(empty_page, 595.0) is False

    ruled_page = MagicMock()
    ruled_page.lines = [{"x0": 54.0, "x1": 540.0, "top": 100.0, "bottom": 100.0}]
    ruled_page.rects = []
    ruled_page.edges = []
    assert _page_has_table_geometry(ruled_page, 595.0) is True

    # Mocked pure-prose pdfplumber page must NEVER invoke extract_tables/find_tables,
    # while still calling flush_cache().
    fake_prose = MagicMock()
    fake_prose.lines = []
    fake_prose.rects = []
    fake_prose.edges = []
    fake_prose.width = 595.28
    fake_prose.height = 841.89
    fake_pdf = MagicMock()
    fake_pdf.__enter__.return_value.pages = [fake_prose]
    single_prose = _make_positioned_pdf(tmp_path / "single_prose.pdf", [prose_page])
    with patch("research_intel.ingest.pdf_light.pdfplumber.open", return_value=fake_pdf):
        parse_pdf(single_prose, extract_tables=True)
    fake_prose.extract_tables.assert_not_called()
    fake_prose.find_tables.assert_not_called()
    fake_prose.flush_cache.assert_called_once()


def test_r23_062_bilingual_table_figure_captions_and_prose_false_positive_guard(
    tmp_path: Path,
) -> None:
    """Extract EN/TR Table & Figure captions without flagging inline prose mentions."""
    page_ops: list[tuple[float, float, float, str] | str] = [
        (54, 770, 9.5, "Table 1. Primary clinical accuracy metrics across hospitals."),
        (54, 740, 9.5, "Tablo 1. Türk üniversite hastanelerinde doğrulama bulguları."),
        (54, 710, 9.5, "Figure 2. Architecture of the deterministic three-tier pipeline."),
        (54, 680, 9.5, "Şekil 2. Çift aşamalı tablo çıkarma akışı."),
        (54, 650, 9.5, "Fig. 3: Precision-recall curve on balanced evaluation split."),
        # Inline prose reference WITHOUT caption punctuation delimiter -> must NOT be a caption
        (54, 610, 9.5, "Table 1 shows that precision increased significantly in all arms."),
        (54, 590, 9.5, "Figure 2 illustrates the core data flow cleanly."),
    ]
    pdf_path = _make_positioned_pdf(tmp_path / "bilingual_captions.pdf", [page_ops])
    doc = parse_pdf(pdf_path, extract_tables=False)

    assert len(doc.captions) == 5
    assert len(doc.pages[0].captions) == 5
    labels = [(c["kind"], c["label"]) for c in doc.captions]
    assert labels == [
        ("table", "Table 1"),
        ("table", "Tablo 1"),
        ("figure", "Figure 2"),
        ("figure", "Şekil 2"),
        ("figure", "Fig. 3"),
    ]
    assert all("shows that precision" not in c["text"] for c in doc.captions)
    assert all("illustrates the core" not in c["text"] for c in doc.captions)
    # Body reading order & quote anchoring remain completely intact
    sp = anchor_quote(doc, "Table 1 shows that precision increased significantly in all arms.")
    assert sp.anchor_verified is True


def test_r23_062_geometric_footnotes_detached_without_corrupting_body_reading_order(
    tmp_path: Path,
) -> None:
    """Detach bottom-band smaller-font and rule-separated footnotes without breaking 2-col prose."""
    # Page 1: 2-column layout where left-column sentence continues cleanly into right column,
    # while a smaller-font (7.0pt vs 9.5pt) footnote sits at top >= 0.80 * 841.89 (y <= 168).
    p1: list[tuple[float, float, float, str] | str] = [
        (54, 760, 10.0, "1. Methods"),
        (310, 760, 10.0, "across all participating Turkish"),
        (54, 740, 9.5, "Left column narrative introduces"),
        (310, 740, 9.5, "university hospitals seamlessly."),
        (54, 720, 9.5, "the randomized controlled protocol"),
        (310, 720, 9.5, "Secondary outcomes matched primary"),
        (54, 700, 9.5, "and confirms steady improvement"),
        (310, 700, 9.5, "pre-registered effect thresholds."),
        # Bottom-band smaller-font footnote in left column (y=110 -> top ~ 725 = 0.86 * 841.89)
        (54, 110, 7.0, "1 Ethics committee approval granted under ITU-2026-42."),
    ]
    # Page 2: Short horizontal footnote separator rule at y=135 (top ~ 707 = 0.84 * 841.89)
    p2: list[tuple[float, float, float, str] | str] = [
        (54, 760, 10.0, "2. Results"),
        (54, 738, 9.5, "Main body text on page two reports validated metrics cleanly."),
        _line_op(54, 135, 210, 135, lw=0.6),  # short footnote separator rule
        (54, 118, 7.5, "* Corresponding author: Research Intelligence Lab, Istanbul."),
        (54, 108, 7.5, "Data availability statement registered on Zenodo."),
    ]
    # Page 3: Normal 9.5pt body lines reaching bottom band WITHOUT separator rule or smaller font
    p3: list[tuple[float, float, float, str] | str] = [
        (54, 760, 10.0, "3. Discussion"),
        (54, 738, 9.5, "Regular discussion prose continues through the entire page."),
        (54, 120, 9.5, "Final full-size body sentence sitting near the lower margin."),
    ]

    pdf_path = _make_positioned_pdf(tmp_path / "footnotes_3p.pdf", [p1, p2, p3])
    doc = parse_pdf(pdf_path, extract_tables=False)

    # Page 1 footnote detached -> cross-column sentence remains unbroken!
    assert len(doc.pages[0].footnotes) == 1
    assert "ITU-2026-42" in doc.pages[0].footnotes[0]
    assert "ITU-2026-42" not in doc.pages[0].text
    cross_col = anchor_quote(
        doc,
        "and confirms steady improvement across all participating Turkish university hospitals "
        "seamlessly.",
    )
    assert cross_col.anchor_verified is True
    assert cross_col.page_no == 1

    # Page 2 rule-separated multi-line footnote joined cleanly
    assert len(doc.pages[1].footnotes) == 1
    assert "Corresponding author" in doc.pages[1].footnotes[0]
    assert "Zenodo" in doc.pages[1].footnotes[0]
    assert "Corresponding author" not in doc.pages[1].text

    # Page 3 full-size bottom prose NOT misclassified as footnote
    assert doc.pages[2].footnotes == []
    assert "Final full-size body sentence" in doc.pages[2].text

    # Document-level aggregation
    assert len(doc.footnotes) == 2


def test_r23_062_models_backward_compat_v20_doc_json() -> None:
    """Legacy v2.0 .doc.json payloads without captions/footnotes/bbox/strategy still validate."""
    assert SCHEMA_VERSION == "2.0.0"
    legacy_payload: dict[str, Any] = {
        "doc_id": "doc-legacy-v20",
        "source_id": "src-legacy",
        "doc_sha256": "a" * 64,
        "parser_backend": "pypdfium2",
        "page_count": 1,
        "pages": [
            {
                "page_no": 1,
                "text": "Legacy page text.",
                "char_count": 17,
                "char_start": 0,
                "char_end": 17,
                "tables": [
                    {
                        "page_no": 1,
                        "table_index": 0,
                        "headers": ["A", "B"],
                        "rows": [["1", "2"]],
                    }
                ],
            }
        ],
        "sections": [],
        "full_text": "Legacy page text.",
        "tables": [
            {
                "page_no": 1,
                "table_index": 0,
                "headers": ["A", "B"],
                "rows": [["1", "2"]],
            }
        ],
        "metadata": {},
        "warnings": [],
    }
    doc = CanonicalDocument.model_validate(legacy_payload)
    assert isinstance(doc.pages[0], DocumentPage)
    assert isinstance(doc.tables[0], ExtractedTable)
    assert doc.captions == []
    assert doc.footnotes == []
    assert doc.pages[0].captions == []
    assert doc.pages[0].footnotes == []
    assert doc.tables[0].bbox is None
    assert doc.tables[0].strategy is None


# ---------------------------------------------------------------------------
# 2. R23-062: Pure-Python Synthesis Graph Analytics & Retraction SPOF Engine
# ---------------------------------------------------------------------------


def test_r23_062_brandes_betweenness_exact_undirected_and_directed() -> None:
    """Verify exact Brandes (2001) normalized betweenness centrality on path & bridge topologies."""
    # 3-node path: ev-a -> clm-b -> clm-c
    path_graph = SynthesisGraph(
        edges=[
            SynthesisEdge(
                edge_id="e1",
                from_id="ev-a",
                to_id="clm-b",
                relation="SUPPORTS",
                reason="Direct support",
            ),
            SynthesisEdge(
                edge_id="e2",
                from_id="clm-b",
                to_id="clm-c",
                relation="EXTENDS",
                reason="Extension",
            ),
        ]
    )
    res_path = analyze_synthesis_graph(path_graph)
    assert res_path["betweenness_centrality"] == {"clm-b": 1.0, "clm-c": 0.0, "ev-a": 0.0}
    assert res_path["directed_betweenness_centrality"] == {"clm-b": 0.5, "clm-c": 0.0, "ev-a": 0.0}

    # 5-node star/bridge: ev-1, ev-2 -> clm-bridge -> clm-left, clm-right
    # Undirected shortest paths through clm-bridge: all C(4,2) = 6 pairs;
    # normalization = (5-1)*(5-2)/2 = 6 -> 1.0.
    # Directed shortest paths through clm-bridge: (ev-1, clm-left), (ev-1, clm-right),
    # (ev-2, clm-left), (ev-2, clm-right) = 4; norm = 4*3 = 12 -> 4/12 = 0.333333
    bridge_graph = SynthesisGraph(
        edges=[
            SynthesisEdge(
                edge_id="eb1", from_id="ev-1", to_id="clm-bridge", relation="SUPPORTS", reason="s1"
            ),
            SynthesisEdge(
                edge_id="eb2", from_id="ev-2", to_id="clm-bridge", relation="SUPPORTS", reason="s2"
            ),
            SynthesisEdge(
                edge_id="eb3",
                from_id="clm-bridge",
                to_id="clm-left",
                relation="SUPPORTS",
                reason="s3",
            ),
            SynthesisEdge(
                edge_id="eb4",
                from_id="clm-bridge",
                to_id="clm-right",
                relation="EXTENDS",
                reason="s4",
            ),
        ]
    )
    res_bridge = analyze_synthesis_graph(bridge_graph)
    assert res_bridge["betweenness_centrality"]["clm-bridge"] == 1.0
    assert res_bridge["directed_betweenness_centrality"]["clm-bridge"] == pytest.approx(
        1.0 / 3.0, abs=1e-6
    )
    assert res_bridge["top_bridge_nodes"][0]["node_id"] == "clm-bridge"


def test_r23_062_support_pagerank_deterministic_and_excludes_contradicts() -> None:
    """Support PageRank concentrates mass along SUPPORTS/EXTENDS and ignores CONTRADICTS edges."""
    graph = SynthesisGraph(
        edges=[
            SynthesisEdge(
                edge_id="s1", from_id="ev-1", to_id="clm-hub", relation="SUPPORTS", reason="r1"
            ),
            SynthesisEdge(
                edge_id="s2", from_id="ev-2", to_id="clm-hub", relation="SUPPORTS", reason="r2"
            ),
            SynthesisEdge(
                edge_id="s3", from_id="ev-3", to_id="clm-hub", relation="SUPPORTS", reason="r3"
            ),
            SynthesisEdge(
                edge_id="s4",
                from_id="clm-hub",
                to_id="clm-apex",
                relation="EXTENDS",
                reason="r4",
            ),
            SynthesisEdge(
                edge_id="c1",
                from_id="clm-contra",
                to_id="clm-hub",
                relation="CONTRADICTS",
                reason="conflict",
                difference_axis="sample",
            ),
        ]
    )
    res1 = analyze_synthesis_graph(graph)
    res2 = analyze_synthesis_graph(graph)
    assert res1 == res2  # 100% deterministic

    pr = res1["support_pagerank"]
    assert sum(pr.values()) == pytest.approx(1.0, abs=1e-4)
    # clm-apex inherits transitive support from 3 evidence nodes via clm-hub -> highest PageRank
    assert pr["clm-apex"] > pr["clm-hub"] > pr["ev-1"]
    # CONTRADICTS node receives zero incoming support -> equals leaf baseline
    assert pr["clm-contra"] == pytest.approx(pr["ev-1"], abs=1e-6)
    assert res1["top_supported_nodes"][0]["node_id"] == "clm-apex"


def test_r23_062_contested_index_and_frustrated_triangle_detection() -> None:
    """Compute exact global/claim contested_index and detect A->B->C with A CONTRADICTS C."""
    graph = SynthesisGraph(
        edges=[
            SynthesisEdge(
                edge_id="e-ab",
                from_id="clm-a",
                to_id="clm-b",
                relation="SUPPORTS",
                reason="A supports B",
            ),
            SynthesisEdge(
                edge_id="e-bc",
                from_id="clm-b",
                to_id="clm-c",
                relation="EXTENDS",
                reason="B extends C",
            ),
            SynthesisEdge(
                edge_id="e-ac",
                from_id="clm-a",
                to_id="clm-c",
                relation="CONTRADICTS",
                reason="A contradicts C",
                difference_axis="method",
            ),
            SynthesisEdge(
                edge_id="e-xd",
                from_id="ev-x",
                to_id="clm-d",
                relation="SUPPORTS",
                reason="Independent uncontested claim",
            ),
        ]
    )
    res = analyze_synthesis_graph(graph)

    # Global: 1 CONTRADICTS out of 4 total epistemic edges = 0.25
    assert res["contested_index"] == 0.25
    assert res["summary"]["contested_index"] == 0.25
    assert res["summary"]["explained_contradiction_ratio"] == 1.0

    # Claim-level contested_index
    cci = res["claim_contested_index"]
    assert cci["clm-a"] == 0.5  # 1 contradicts / 2 incident edges
    assert cci["clm-c"] == 0.5  # 1 contradicts / 2 incident edges
    assert cci["clm-b"] == 0.0  # 0 contradicts / 2 incident edges
    assert cci["clm-d"] == 0.0  # 0 contradicts / 1 incident edge

    # Frustrated triangle: clm-a -> clm-b -> clm-c with clm-a CONTRADICTS clm-c
    tris = res["frustrated_triangles"]
    assert len(tris) == 1
    assert tris[0]["nodes"] == ["clm-a", "clm-b", "clm-c"]
    assert tris[0]["positive_edges"] == ["e-ab", "e-bc"]
    assert tris[0]["contradiction_edge"] == "e-ac"
    assert tris[0]["code"] == "UNRESOLVED_TRANSITIVE_CONFLICT"


def _seed_spof_workspace(tmp_path: Path) -> tuple[Workspace, SynthesisGraph]:
    """Create a rich workspace testing SPOF collapse, multi-hop degradation, shared & contra."""
    ws = Workspace.init_workspace(tmp_path / "ws-spof", title="SPOF Blast Radius Test", locale="en")
    catalog = SourceCatalog(
        sources=[
            _make_verified_source("src-spof", "spof2024", "Load-Bearing Pillar Trial", year=2024),
            _make_verified_source("src-indep", "indep2025", "Independent Replication", year=2025),
            _make_verified_source("src-shared", "shared2025", "Secondary Cohort", year=2025),
            _make_verified_source("src-contra", "contra2026", "Null Critique Study", year=2026),
        ]
    )
    ws.save_catalog(catalog)

    def _ev(ev_id: str, src_id: str, quote: str) -> EvidenceUnit:
        return EvidenceUnit(
            evidence_id=ev_id,
            source_id=src_id,
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote=quote,
            anchor=SourceSpan(
                parser_engine="jats_xml",
                doc_sha256="b" * 64,
                section_path="Results",
                anchor_status="exact_match",
            ),
            anchor_verified=True,
        )

    add_evidence(ws, _ev("ev-spof01", "src-spof", "Primary effect d = 0.85 across 300 sites."))
    add_evidence(ws, _ev("ev-indep1", "src-indep", "Independent replication d = 0.62."))
    add_evidence(ws, _ev("ev-share1", "src-shared", "Corroborating regional cohort d = 0.58."))
    add_evidence(ws, _ev("ev-contr1", "src-contra", "No effect found in small pilot (n = 18)."))

    # clm-root: solely supported by ev-spof01
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-root01",
            statement="Primary intervention produces large clinical reduction.",
            modality="correlational",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[
                EvidenceLink(evidence_id="ev-spof01", relation="supports"),
                EvidenceLink(evidence_id="ev-contr1", relation="contradicts"),
            ],
        ),
    )
    # clm-chain1: solely supported by ev-spof01 + clm-root01 (BOTH collapse if src-spof retracts!)
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-chain1",
            statement="Downstream protocol scaling inherits primary efficacy.",
            modality="correlational",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-spof01", relation="supports")],
        ),
    )
    # clm-chain2: extends clm-chain1 AND has independent ev-indep1 (DEGRADES if src-spof retracts!)
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-chain2",
            statement="Extended multicenter deployment remains effective.",
            modality="correlational",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-indep1", relation="supports")],
        ),
    )
    # clm-shared: backed by BOTH ev-indep1 and ev-share1 (DEGRADES if either retracts!)
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-shared",
            statement="Cross-regional consistency is corroborated by two cohorts.",
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[
                EvidenceLink(evidence_id="ev-indep1", relation="supports"),
                EvidenceLink(evidence_id="ev-share1", relation="supports"),
            ],
        ),
    )
    # clm-contra: solely backed by ev-contr1
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-contra",
            statement="Small pilot showed null effect.",
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-contr1", relation="supports")],
        ),
    )

    graph = SynthesisGraph(
        themes=[
            {
                "theme_id": "thm-core",
                "title": "Primary Efficacy & Scaling",
                "claim_ids": ["clm-root01", "clm-chain1", "clm-chain2", "clm-shared"],
            }
        ],
        edges=[
            SynthesisEdge(
                edge_id="ed-01",
                from_id="ev-spof01",
                to_id="clm-root01",
                relation="SUPPORTS",
                reason="Direct pillar evidence",
                evidence_ids=["ev-spof01"],
            ),
            SynthesisEdge(
                edge_id="ed-02",
                from_id="clm-root01",
                to_id="clm-chain1",
                relation="SUPPORTS",
                reason="Scaling depends on root efficacy",
                evidence_ids=["ev-spof01"],
            ),
            SynthesisEdge(
                edge_id="ed-03",
                from_id="clm-chain1",
                to_id="clm-chain2",
                relation="EXTENDS",
                reason="Multicenter extension builds on scaling claim",
                evidence_ids=["ev-spof01", "ev-indep1"],
            ),
            SynthesisEdge(
                edge_id="ed-04",
                from_id="ev-indep1",
                to_id="clm-shared",
                relation="SUPPORTS",
                reason="Independent cohort supports consistency",
                evidence_ids=["ev-indep1"],
            ),
            SynthesisEdge(
                edge_id="ed-05",
                from_id="ev-share1",
                to_id="clm-shared",
                relation="SUPPORTS",
                reason="Secondary cohort supports consistency",
                evidence_ids=["ev-share1"],
            ),
            SynthesisEdge(
                edge_id="ed-06",
                from_id="clm-contra",
                to_id="clm-root01",
                relation="CONTRADICTS",
                reason="Small pilot reports null result",
                difference_axis="sample",
                evidence_ids=["ev-contr1"],
            ),
        ],
        gaps=[
            ResearchGap(
                gap_id="gap-01",
                statement="Long-term 24-month follow-up is missing.",
                supporting_evidence_ids=["ev-spof01"],
                priority="high",
            )
        ],
    )
    return ws, graph


def test_r23_062_retraction_spof_blast_radius_leaderboard_propagation(tmp_path: Path) -> None:
    """Proactive retraction simulation traces evidence -> claims -> SUPPORTS/EXTENDS accurately."""
    ws, graph = _seed_spof_workspace(tmp_path)
    res = analyze_synthesis_graph(graph, workspace=ws)

    lb = res["retraction_spof_leaderboard"]
    assert len(lb) == 4
    by_src = {row["source_id"]: row for row in lb}

    # Ranked descending by blast_radius_score -> src-spof MUST be #1 SPOF
    scores = [row["blast_radius_score"] for row in lb]
    assert scores == sorted(scores, reverse=True)
    assert lb[0]["source_id"] == "src-spof"

    # src-spof collapses clm-root01 + clm-chain1 and degrades clm-chain2
    spof = by_src["src-spof"]
    assert spof["is_spof"] is True
    assert spof["collapsed_claims"] == ["clm-chain1", "clm-root01"]
    assert spof["degraded_claims"] == ["clm-chain2"]
    assert spof["affected_gaps"] == ["gap-01"]
    assert {"ed-01", "ed-02", "ed-03", "ed-06"} <= set(spof["orphaned_edges"])
    assert spof["blast_radius_score"] > by_src["src-shared"]["blast_radius_score"]

    # src-shared only degrades clm-shared (zero collapses -> not a SPOF)
    shared = by_src["src-shared"]
    assert shared["is_spof"] is False
    assert shared["collapsed_claims"] == []
    assert shared["degraded_claims"] == ["clm-shared"]

    # src-contra collapses its own claim clm-contra, but NEVER collapses/degrades clm-root01
    # (where ev-contr1 is only a 'contradicts' link!)
    contra = by_src["src-contra"]
    assert contra["collapsed_claims"] == ["clm-contra"]
    assert "clm-root01" not in contra["collapsed_claims"]
    assert "clm-root01" not in contra["degraded_claims"]


def test_r23_062_cli_ri_synthesis_analyze_json_top_human_and_fail_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """End-to-end test of ``ri synthesis analyze`` (saved graph, --input, --top, human, errors)."""
    ws, graph = _seed_spof_workspace(tmp_path)
    validate_and_save_graph(ws, graph)

    # 1. Default saved graph with --json
    code, env = _run_cli_json(
        capsys, ["synthesis", "analyze", "--workspace", str(ws.root), "--json"]
    )
    assert code == int(ExitCode.OK)
    assert env["ok"] is True
    data = env["data"]
    assert data["summary"]["nodes_count"] == 8
    assert data["summary"]["edges_count"] == 6
    assert data["summary"]["sources_analyzed"] == 4
    assert data["retraction_spof_leaderboard"][0]["source_id"] == "src-spof"
    assert "betweenness_centrality" in data
    assert "support_pagerank" in data
    assert "contested_index" in data
    assert "frustrated_triangles" in data

    # 2. --input FILE + --top 2 limits leaderboard and top_bridge_nodes cleanly
    custom_file = tmp_path / "custom_graph.json"
    # Add a frustrated triangle: clm-root01 -> clm-chain1 -> clm-chain2
    # closed by clm-root01 CONTRADICTS clm-chain2.
    tri_payload = graph.model_dump(mode="json")
    tri_payload["edges"].append(
        {
            "edge_id": "ed-frust",
            "from_id": "clm-root01",
            "to_id": "clm-chain2",
            "relation": "CONTRADICTS",
            "reason": "Direct contradiction closing frustrated triangle",
            "difference_axis": "geography",
            "evidence_ids": ["ev-spof01", "ev-indep1"],
        }
    )
    write_json(custom_file, tri_payload)

    code_top, env_top = _run_cli_json(
        capsys,
        [
            "synthesis",
            "analyze",
            "--workspace",
            str(ws.root),
            "--input",
            str(custom_file),
            "--top",
            "2",
            "--json",
        ],
    )
    assert code_top == int(ExitCode.OK)
    assert len(env_top["data"]["retraction_spof_leaderboard"]) == 2
    assert len(env_top["data"]["top_bridge_nodes"]) == 2
    assert len(env_top["data"]["frustrated_triangles"]) == 1
    assert any(w["code"] == "UNRESOLVED_TRANSITIVE_CONFLICT" for w in env_top["warnings"])

    # 3. Human-readable output mode (no --json)
    code_h = cli_main(["synthesis", "analyze", "--workspace", str(ws.root)])
    out_h = capsys.readouterr().out
    assert code_h == int(ExitCode.OK)
    assert "[OK] ri synthesis analyze" in out_h
    assert "src-spof" in out_h

    # 4. Invalid --top 0 fails cleanly with USAGE_ERROR (exit 2)
    code_bad_top, env_bad_top = _run_cli_json(
        capsys,
        ["synthesis", "analyze", "--workspace", str(ws.root), "--top", "0", "--json"],
    )
    assert code_bad_top == int(ExitCode.USAGE_ERROR)
    assert env_bad_top["ok"] is False
    assert env_bad_top["errors"][0]["code"] == "INVALID_ARGUMENT"

    # 5. Fail-closed GATE_BLOCKED (exit 4) when --input references fabricated claim/evidence
    bad_file = tmp_path / "orphan_graph.json"
    bad_payload = graph.model_dump(mode="json")
    bad_payload["edges"][0]["evidence_ids"].append("ev-fabricated404")
    write_json(bad_file, bad_payload)
    code_orphan, env_orphan = _run_cli_json(
        capsys,
        [
            "synthesis",
            "analyze",
            "--workspace",
            str(ws.root),
            "--input",
            str(bad_file),
            "--json",
        ],
    )
    assert code_orphan == int(ExitCode.GATE_BLOCKED)
    assert env_orphan["ok"] is False
    assert env_orphan["errors"][0]["code"] == "ORPHAN_SYNTHESIS_REFERENCE"


def test_r23_062_analyze_empty_graph_and_graph_only_mode() -> None:
    """Empty graphs and workspace-free graph-only analytics return deterministic zeroed payloads."""
    empty_res = analyze_synthesis_graph(SynthesisGraph())
    assert empty_res["summary"]["nodes_count"] == 0
    assert empty_res["summary"]["edges_count"] == 0
    assert empty_res["contested_index"] == 0.0
    assert empty_res["betweenness_centrality"] == {}
    assert empty_res["support_pagerank"] == {}
    assert empty_res["frustrated_triangles"] == []
    assert empty_res["retraction_spof_leaderboard"] == []

    with pytest.raises(ValueError, match="damping"):
        analyze_synthesis_graph(SynthesisGraph(), damping=1.0)
    with pytest.raises(ValueError, match="top_n"):
        analyze_synthesis_graph(SynthesisGraph(), top_n=0)
