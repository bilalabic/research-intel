"""v2.1 Pure-Python PDF Layout Engine & Fail-Closed Stage-4 Anchoring Tests (V21-032)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from research_intel.ingest.models import CanonicalDocument, DocumentPage, DocumentSection
from research_intel.ingest.pdf_light import (
    anchor_quote,
    normalize_pdf_text,
    parse_pdf,
)
from research_intel.schemas.common import EvidenceTier
from research_intel.schemas.evidence import EvidenceUnit
from tests.conftest import (
    _TOUNICODE_CMAP,
    _TURKISH_CUSTOM_MAP,
    _encode_pdf_hex_line,
    make_text_pdf,
)

# ---------------------------------------------------------------------------
# Pure-Python Positioned PDF 1.4 Helper (supports multi-column, headers, stamps)
# ---------------------------------------------------------------------------


def _make_positioned_pdf(
    path: Path,
    pages_items: Sequence[Sequence[tuple[float, float, float, str] | str]],
    *,
    width_pt: float = 595.28,
    height_pt: float = 841.89,
) -> Path:
    """Write a pure-Python PDF 1.4 with explicit ``(x, y, font_size, text)`` or raw PDF ops."""
    path.parent.mkdir(parents=True, exist_ok=True)
    pages = list(pages_items) if pages_items else [[]]
    first_page_obj = 6
    page_refs = " ".join(f"{first_page_obj + i * 2} 0 R" for i in range(len(pages)))
    diff_parts = " ".join(f"{code} /{glyph}" for code, glyph in _TURKISH_CUSTOM_MAP.values())
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{page_refs}] /Count {len(pages)} >>".encode("ascii"),
        (
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
            b"/Encoding 4 0 R /ToUnicode 5 0 R >>"
        ),
        (
            f"<< /Type /Encoding /BaseEncoding /WinAnsiEncoding /Differences [{diff_parts}] >>"
        ).encode("ascii"),
        (
            f"<< /Length {len(_TOUNICODE_CMAP)} >>\nstream\n".encode("ascii")
            + _TOUNICODE_CMAP
            + b"endstream"
        ),
    ]
    for idx, items in enumerate(pages):
        content_obj_id = first_page_obj + idx * 2 + 1
        ops: list[str] = []
        for item in items:
            if isinstance(item, str):
                ops.append(item)
            else:
                x, y, size, text = item
                hex_str = _encode_pdf_hex_line(text)
                ops.append(f"BT /F1 {size:.1f} Tf {x:.2f} {y:.2f} Td <{hex_str}> Tj ET")
        content_bytes = ("\n".join(ops) + ("\n" if ops else "")).encode("ascii")
        page_dict = (
            f"<< /Type /Page /Parent 2 0 R "
            f"/MediaBox [0 0 {width_pt:.2f} {height_pt:.2f}] "
            f"/Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {content_obj_id} 0 R >>"
        ).encode("ascii")
        content_stream = (
            f"<< /Length {len(content_bytes)} >>\nstream\n".encode("ascii")
            + content_bytes
            + b"endstream"
        )
        objects.append(page_dict)
        objects.append(content_stream)

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj_num, body in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf.extend(f"{obj_num} 0 obj\n".encode("ascii"))
        buf.extend(body)
        buf.extend(b"\nendobj\n")
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    path.write_bytes(bytes(buf))
    return path


def _mk_doc(
    pages_text: Sequence[str],
    *,
    sections: list[DocumentSection] | None = None,
) -> CanonicalDocument:
    pages: list[DocumentPage] = []
    offset = 0
    for idx, txt in enumerate(pages_text, start=1):
        if pages:
            offset += 2
        pages.append(
            DocumentPage(
                page_no=idx,
                text=txt,
                char_count=len(txt),
                char_start=offset,
                char_end=offset + len(txt),
            )
        )
        offset += len(txt)
    return CanonicalDocument(
        doc_id="doc-test-v21",
        source_id="src-test-v21",
        doc_sha256="a" * 64,
        parser_backend="pypdfium2",
        page_count=len(pages),
        pages=pages,
        sections=sections or [],
        full_text="\n\n".join(pages_text),
    )


# ---------------------------------------------------------------------------
# 1. Selective Ligatures, Turkish NFC / OT1, EOL Hyphens & Exact span_map
# ---------------------------------------------------------------------------


def test_selective_ligatures_no_blind_nfkc_and_span_map() -> None:
    raw = (
        "A \ufb01nding on \ufb02ow, o\ufb00set, o\ufb03ce, ba\ufb04e, "
        "\ufb05ring, \ufb06op, \u0132ssel, \u0133s: 10\u00b2 and p < 10\u207b\u2074 (\u00bd)."
    )
    norm, span_map = normalize_pdf_text(raw)
    assert "finding on flow, offset, office, baffle, string, stop, IJssel, ijs:" in norm
    # Superscripts and vulgar fraction MUST NOT be mutated by blind NFKC/NFKD
    assert "10\u00b2" in norm
    assert "10\u207b\u2074" in norm
    assert "\u00bd" in norm
    assert len(norm) == len(span_map)
    for lo, hi in span_map:
        assert 0 <= lo < hi <= len(raw)


def test_turkish_nfc_and_zero_space_ot1_repair_preserves_math() -> None:
    # NFD Turkish I + combining dot above, c + cedilla, plus OT1 spacing accents in words
    raw = (
        "I\u0307stanbul c\u0327alıs\u0327ma u\u00a8niversite "
        "s\u00b8ehir g\u02d8u\u00a8ven I\u02d9lke and math x = \u00a8 2"
    )
    norm, span_map = normalize_pdf_text(raw)
    assert "\u0130stanbul" in norm
    assert "çalışma" in norm
    assert "üniversite" in norm
    assert "şehir" in norm
    assert "ğüven" in norm
    assert "\u0130lke" in norm
    # Math context must NOT be mutated
    assert "x = \u00a8 2" in norm
    assert len(norm) == len(span_map)


def test_context_aware_eol_hyphen_and_bug11_reproducer() -> None:
    lexicon = frozenset({"self-attention"})
    raw = (
        "The micro\ufffearchitecture uses soft\u00adhyphen and 2209-\nA grants "
        "plus COVID-\n19 and UTF-\n8 with self-\nattention for araştır\ufffemacılar."
    )
    norm, span_map = normalize_pdf_text(raw, compound_lexicon=lexicon)
    assert "microarchitecture" in norm
    assert "softhyphen" in norm
    assert "2209-A" in norm
    assert "COVID-19" in norm
    assert "UTF-8" in norm
    assert "self-attention" in norm
    assert "araştırmacılar" in norm
    assert len(norm) == len(span_map)

    # BUG-11 exact reproducer: "self-\nreported fi\u00adnding" + cross-page "alpha beta"
    doc = _mk_doc(["This study reports self-\nreported fi\u00adnding alpha", "beta gamma delta."])
    s1 = anchor_quote(doc, "self-reported")
    s2 = anchor_quote(doc, "finding")
    s3 = anchor_quote(doc, "alpha beta")
    assert s1.anchor_verified is True and s1.anchor_status == "normalized_match"
    assert s2.anchor_verified is True and s2.anchor_status == "normalized_match"
    assert s3.anchor_verified is True and s3.anchor_status == "normalized_match"
    assert s3.page_no == 1
    assert s3.page_end == 2
    assert s3.page_end_char == 4


def test_cid_artifact_warning_in_metadata(tmp_path: Path) -> None:
    pdf = make_text_pdf(
        tmp_path / "cid.pdf",
        [["1. Introduction", "Font glitch (cid:42) and (cid:108) appeared in this paragraph."]],
    )
    doc = parse_pdf(pdf, extract_tables=False)
    assert doc.metadata.get("cid_artifact_count") == 2
    assert any("(cid:N)" in w for w in doc.warnings)


# ---------------------------------------------------------------------------
# 2. XY-Cut++ Multi-Column (1-col, 2-col, 3-col), Boilerplate & Sections
# ---------------------------------------------------------------------------


def test_two_column_xycut_and_three_column_reading_order(tmp_path: Path) -> None:
    # 2-column page with full-width title + row-interleaved left/right columns
    p1: list[tuple[float, float, float, str]] = [
        (54, 790, 14, "A Comprehensive Study of Two-Column Academic Layouts"),
        (54, 750, 10, "1. Introduction"),
        (310, 750, 10, "2. Methodology"),
        (54, 734, 10, "Left column sentence one starts"),
        (310, 734, 10, "Right column paragraph begins"),
        (54, 718, 10, "here and continues smoothly on"),
        (310, 718, 10, "independently with Wilson score"),
        (54, 702, 10, "the third left line cleanly."),
        (310, 702, 10, "intervals at ninety-five percent."),
        (54, 686, 10, "Left fourth line confirms order."),
        (310, 686, 10, "Right fourth line ends column."),
    ]
    pdf_2col = _make_positioned_pdf(tmp_path / "two_col.pdf", [p1])
    doc2 = parse_pdf(pdf_2col, extract_tables=False)
    assert doc2.metadata["layout_modes"]["1"] == "xycut_multicolumn"

    left_span = anchor_quote(
        doc2,
        "Left column sentence one starts here and continues smoothly on the third left line "
        "cleanly.",
    )
    right_span = anchor_quote(
        doc2,
        "Right column paragraph begins independently with Wilson score intervals at ninety-five "
        "percent.",
    )
    assert left_span.anchor_verified is True
    assert right_span.anchor_verified is True
    assert left_span.section_path == "1. Introduction"
    assert right_span.section_path == "2. Methodology"
    assert left_span.bbox is not None and left_span.bbox[0] < 100.0
    assert right_span.bbox is not None and right_span.bbox[0] > 280.0

    # 3-column page
    p3: list[tuple[float, float, float, str]] = []
    y = 760.0
    for k in range(5):
        p3.append((36, y, 9, f"ColOne alpha line {k} text"))
        p3.append((215, y, 9, f"ColTwo beta line {k} text"))
        p3.append((395, y, 9, f"ColThree gamma line {k} text"))
        y -= 15.0
    pdf_3col = _make_positioned_pdf(tmp_path / "three_col.pdf", [p3])
    doc3 = parse_pdf(pdf_3col, extract_tables=False)
    assert doc3.metadata["layout_modes"]["1"] == "xycut_multicolumn"
    t3 = doc3.pages[0].text
    assert t3.index("ColOne alpha line 4") < t3.index("ColTwo beta line 0")
    assert t3.index("ColTwo beta line 4") < t3.index("ColThree gamma line 0")


def test_cross_page_boilerplate_stripping_arxiv_stamp_and_section_path(tmp_path: Path) -> None:
    arxiv_op = (
        "BT /F1 18 Tf 0 1 -1 0 24 220 Tm "
        "(arXiv:2501.01234v2 [cs.CL] 12 Jan 2025) Tj ET"
    )
    page1: list[tuple[float, float, float, str] | str] = [
        (54, 812, 9, "Journal of Deterministic Science 2026"),
        arxiv_op,
        (54, 760, 12, "1.1. Experimental Overview"),
        (54, 735, 10, "Our micro-"),
        (54, 720, 10, "architecture improves optimiza-"),
        (54, 705, 10, "tion under 2209-"),
        (54, 690, 10, "A rules and spans across the page break"),
        (290, 35, 9, "1"),
        (54, 20, 8, "Copyright 2026 Academic Press"),
    ]
    # Add margin line numbers on page 1
    for i, n in enumerate(range(1, 5)):
        page1.append((18, 735 - i * 15, 8, str(n)))

    page2: list[tuple[float, float, float, str] | str] = [
        (54, 812, 9, "Journal of Deterministic Science 2026"),
        (54, 760, 10, "into page two with high reliability."),
        (54, 730, 12, "Yöntem"),
        (54, 710, 10, "Örneklem büyüklüğü 240 katılımcı olarak belirlenmiştir."),
        (290, 35, 9, "2"),
        (54, 20, 8, "Copyright 2026 Academic Press"),
    ]
    page3: list[tuple[float, float, float, str] | str] = [
        (54, 812, 9, "Journal of Deterministic Science 2026"),
        (54, 760, 12, "Results"),
        (54, 740, 10, "Observed agreement reached 0.89 with kappa of 0.81."),
        (290, 35, 9, "3"),
        (54, 20, 8, "Copyright 2026 Academic Press"),
    ]

    pdf = _make_positioned_pdf(tmp_path / "academic_3p.pdf", [page1, page2, page3])
    doc = parse_pdf(pdf, extract_tables=False)

    # Boilerplate audited and stripped
    stripped = doc.metadata["stripped_boilerplate"]
    kinds = {entry["kind"] for entry in stripped}
    assert "arxiv_stamp" in kinds
    assert "margin_line_number" in kinds
    assert "running_header" in kinds
    assert "running_footer" in kinds
    assert "page_number" in kinds
    assert "arXiv:2501.01234v2" not in doc.full_text
    assert "Journal of Deterministic Science 2026" not in doc.full_text
    assert "Copyright 2026 Academic Press" not in doc.full_text

    # EOL hyphenation + 2209-A + cross-page quote + body section_path + bbox
    q_micro = anchor_quote(doc, "microarchitecture improves optimization under 2209-A rules")
    assert q_micro.anchor_verified is True
    assert q_micro.section_path == "1.1. Experimental Overview"
    assert q_micro.bbox is not None

    q_cross = anchor_quote(doc, "spans across the page break into page two with high reliability.")
    assert q_cross.anchor_verified is True
    assert q_cross.page_no == 1
    assert q_cross.page_end == 2
    assert q_cross.page_end_char is not None and q_cross.page_end_char > 0
    assert q_cross.section_path == "1.1. Experimental Overview"

    # Unnumbered Turkish IMRaD ("Yöntem") and English IMRaD ("Results")
    q_tr = anchor_quote(doc, "Örneklem büyüklüğü 240 katılımcı olarak belirlenmiştir.")
    assert q_tr.anchor_verified is True
    assert q_tr.section_path == "Yöntem"
    assert q_tr.bbox is not None

    q_en = anchor_quote(doc, "Observed agreement reached 0.89 with kappa of 0.81.")
    assert q_en.anchor_verified is True
    assert q_en.section_path == "Results"
    assert q_en.bbox is not None


def test_verso_recto_alternating_headers_stripped(tmp_path: Path) -> None:
    pages = []
    for pno in range(1, 5):
        hdr = "Smith et al." if pno % 2 == 0 else "Deterministic PDF Grounding"
        pages.append(
            [
                (54, 810, 9, hdr),
                (54, 740, 10, f"Unique body paragraph content on page {pno} with sufficient text."),
                (290, 35, 9, str(pno)),
            ]
        )
    pdf = _make_positioned_pdf(tmp_path / "verso_recto.pdf", pages)
    doc = parse_pdf(pdf, extract_tables=False)
    kinds = {e["kind"] for e in doc.metadata["stripped_boilerplate"]}
    assert "verso_recto_header" in kinds
    assert "Smith et al." not in doc.full_text
    assert "Deterministic PDF Grounding" not in doc.full_text


# ---------------------------------------------------------------------------
# 3. Stage-4 Fail-Closed fuzzy_match (cap-anchor-fuzzy-fallback)
# ---------------------------------------------------------------------------


def test_stage4_fuzzy_match_strictly_unverified_and_rejects_numeric_or_negation_drift() -> None:
    doc = _mk_doc(
        [
            "1. Results\n"
            "Observed agreement reached 0.89 with Cohen kappa of 0.81 across 240 paired items.\n"
            "The intervention did not produce a statistically significant reduction in error "
            "rate.\n"
            "Yöntemimiz küçük örneklemlerde yüksek hata oranı göstermemiştir ve kararlı değil."
        ],
        sections=[
            DocumentSection(
                section_id="sec-1",
                title="1. Results",
                level=1,
                page_no=1,
                char_start=0,
                char_end=260,
            )
        ],
    )

    # Minor typo in long quote (>=25 chars, >=5 tokens, numeric & negation intact) -> fuzzy_match
    fuzzy = anchor_quote(
        doc,
        "Observed agreenent reached 0.89 with Cohen kappa of 0.81 across 240 paired items.",
    )
    assert fuzzy.anchor_status == "fuzzy_match"
    assert fuzzy.anchor_verified is False  # STRICT fail-closed!
    assert fuzzy.page_no == 1
    assert fuzzy.section_path == "1. Results"
    assert fuzzy.match_score is not None and fuzzy.match_score >= 0.92
    assert fuzzy.match_diagnostics is not None
    assert fuzzy.match_diagnostics["numeric_parity"] is True
    assert fuzzy.match_diagnostics["negation_parity"] is True

    # EvidenceUnit MUST reject anchor_verified=True when anchor_status == 'fuzzy_match'
    with pytest.raises(ValidationError, match="fuzzy_match"):
        EvidenceUnit(
            evidence_id="ev-fuzzy-blocked",
            source_id="src-test-v21",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="quote",
            verbatim_quote=(
                "Observed agreenent reached 0.89 with Cohen kappa of 0.81 across 240 paired items."
            ),
            anchor=fuzzy,
            anchor_verified=True,
        )

    # Numeric divergence (0.81 -> 0.89 or 240 -> 250) MUST be rejected -> mismatch
    bad_num = anchor_quote(
        doc,
        "Observed agreement reached 0.89 with Cohen kappa of 0.89 across 240 paired items.",
    )
    assert bad_num.anchor_status == "mismatch"
    assert bad_num.anchor_verified is False

    # Dropped English negation ("not") MUST be rejected -> mismatch
    bad_neg_en = anchor_quote(
        doc,
        "The intervention did produce a statistically significant reduction in error rate.",
    )
    assert bad_neg_en.anchor_status == "mismatch"
    assert bad_neg_en.anchor_verified is False

    # Dropped Turkish negation ("değil") MUST be rejected -> mismatch
    bad_neg_tr = anchor_quote(
        doc,
        "Yöntemimiz küçük örneklemlerde yüksek hata oranı göstermemiştir ve kararlı.",
    )
    assert bad_neg_tr.anchor_status == "mismatch"
    assert bad_neg_tr.anchor_verified is False

    # Short quote (<25 chars or <5 tokens) MUST NEVER trigger fuzzy_match
    short_typo = anchor_quote(doc, "Cohen kapa of 0.81")
    assert short_typo.anchor_status == "mismatch"


# ---------------------------------------------------------------------------
# 4. Guardrails, flush_cache() & XMOD-09 Formula-Prefix Export Safety
# ---------------------------------------------------------------------------


def test_pdf_guardrails_reject_malformed_and_oversized(tmp_path: Path) -> None:
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        parse_pdf(empty)

    not_pdf = tmp_path / "fake.pdf"
    not_pdf.write_text("This is plain text, not a PDF.", encoding="utf-8")
    with pytest.raises(ValueError, match="%PDF-"):
        parse_pdf(not_pdf)

    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"%PDF-1.4\n%%%corrupted garbage bytes without xref")
    with pytest.raises(ValueError, match="Malformed"):
        parse_pdf(corrupt)

    valid = make_text_pdf(tmp_path / "two_pages.pdf", [["Page one text"], ["Page two text"]])
    with pytest.raises(ValueError, match="maximum allowed size"):
        parse_pdf(valid, max_bytes=10)
    with pytest.raises(ValueError, match="exceeding guardrail"):
        parse_pdf(valid, max_pages=1)
    with pytest.raises(ValueError, match="exceeds guardrail"):
        parse_pdf(valid, max_chars=5)


def test_pdfplumber_flush_cache_and_fast_skip_when_no_tables(tmp_path: Path) -> None:
    pdf = make_text_pdf(
        tmp_path / "flush_test.pdf",
        [["1. Intro", "Sufficient text on page one."], ["2. Next", "Sufficient text on page two."]],
    )
    # When extract_tables=False and pypdfium2 succeeds, pdfplumber.open is NOT called (BUG-V20-03)
    with patch("research_intel.ingest.pdf_light.pdfplumber.open") as mock_open:
        doc = parse_pdf(pdf, extract_tables=False)
        assert doc.page_count == 2
        mock_open.assert_not_called()

    # When extract_tables=True, p_page.flush_cache() MUST be called for every page (AUD-035)
    fake_page_1 = MagicMock()
    fake_page_1.extract_tables.return_value = []
    fake_page_2 = MagicMock()
    fake_page_2.extract_tables.return_value = []
    fake_pdf = MagicMock()
    fake_pdf.__enter__.return_value.pages = [fake_page_1, fake_page_2]
    with patch("research_intel.ingest.pdf_light.pdfplumber.open", return_value=fake_pdf):
        parse_pdf(pdf, extract_tables=True)
    fake_page_1.flush_cache.assert_called_once()
    fake_page_2.flush_cache.assert_called_once()


def test_xmod09_formula_prefix_and_soft_hyphen_quote_anchoring(tmp_path: Path) -> None:
    """Verify PDF quotes starting with formula chars (=, +, -, @) anchor cleanly (XMOD-09)."""
    pdf = make_text_pdf(
        tmp_path / "formula_quote.pdf",
        [
            [
                "1. Metrics",
                "=SUM(A1:A5) equals 42.5 in our benchmark evaluation.",
                "+0.89 correlation observed across 120 samples.",
            ]
        ],
    )
    doc = parse_pdf(pdf, extract_tables=False)
    s1 = anchor_quote(doc, "=SUM(A1:A5) equals 42.5 in our benchmark evaluation.")
    s2 = anchor_quote(doc, "+0.89 correlation observed across 120 samples.")
    assert s1.anchor_verified is True and s1.section_path == "1. Metrics"
    assert s2.anchor_verified is True and s2.section_path == "1. Metrics"
    # Verify optional v2.1 fields are omitted from model_dump when None (v2.0.0 compat)
    dumped = s1.model_dump()
    assert "page_end" not in dumped
    assert "match_score" not in dumped
    assert "match_diagnostics" not in dumped
