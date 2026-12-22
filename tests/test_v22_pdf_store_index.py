"""v2.2.0 regression tests for PDF layout/anchoring, atomic Knowledge Store, ingest locking & FTS5.

Covers:
- V22-004 (PDF-01, FRIC-04): TrueType DejaVuSans Turkish diacritics, Y-band line bucketing,
  floating hyphen repair & Stage-2 anchor tolerance.
- V22-005 (PDF-05): Boilerplate-before-XY-Cut++, density-valley gutter histogram &
  ``xycut_fallback_1col`` reporting.
- V22-017 (PDF-03): Single-line heading height & no EOL-merged typographic heading promotion.
- V22-020 (PDF-06): Turkish academic prefix compounds, hyphen-insensitive Stage-2 match &
  cross-column ``bbox`` capping.
- V22-012 (FRIC-12, STORE-01): Optional ``EvidenceUnit.anchor`` default, atomic batch rollback,
  surfaced Stage-4 ``fuzzy_match`` diagnostics, and ``--update`` hint.
- V22-015 (FRIC-11, STATS-01): ``workspace_file_lock``, ``--no-catalog-update`` on PDF/JATS
  ingest, and ``CATALOG_SCHEMA_ERROR`` (exit 2).
- V22-018 (FRIC-18): Verified-first default filtering, ``--include-excluded``, and per-kind
  BM25 normalization in ``ri index query``.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import (
    sha256_file,
    workspace_file_lock,
    write_json,
    write_text_utf8,
)
from research_intel.core.workspace import Workspace
from research_intel.index.sqlite_fts import query_fts, rebuild_index
from research_intel.ingest.models import CanonicalDocument, DocumentPage
from research_intel.ingest.pdf_light import (
    _find_x_gutters,
    _join_boxes_with_line_spans_meta,
    _merge_inline_boxes,
    _TextBox,
    anchor_quote,
    parse_pdf,
)
from research_intel.knowledge.store import (
    add_claim,
    add_evidence,
    list_claims,
    list_evidence,
)
from research_intel.schemas import (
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
from tests.conftest import make_text_pdf
from tests.test_ingest_knowledge import SAMPLE_JATS_XML
from tests.test_pdf_layout_v21 import _make_positioned_pdf


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _make_source(
    source_id: str,
    citekey: str,
    title: str,
    *,
    tier: EvidenceTier = EvidenceTier.L2_ABSTRACT_ONLY,
    verification_status: VerificationStatus = VerificationStatus.VERIFIED,
    retraction_status: str = "clean",
    lifecycle_status: str = "verified",
    abstract: str | None = None,
    doi: str | None = "10.1000/v22.2026.001",
    local_pdf_path: str | None = None,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family="Yılmaz", given="Ayşe")],
            issued=CslIssued(date_parts=[[2026]]),
            container_title="Türk Eğitim Araştırmaları Dergisi",
            DOI=doi,
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(doi=doi),
        evidence_tier=tier,
        lifecycle_status=lifecycle_status,  # type: ignore[arg-type]
        verification=SourceVerification(
            status=verification_status,
            reconciliation_score=(
                0.97 if verification_status == VerificationStatus.VERIFIED else 0.10
            ),
            retraction_status=retraction_status,  # type: ignore[arg-type]
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(
            local_pdf_path=local_pdf_path,
            ingest_method="oa_api" if local_pdf_path else "abstract_only",
        ),
    )


# ---------------------------------------------------------------------------
# 1. V22-004 (PDF-01, FRIC-04): TrueType Turkish Diacritics & Floating Hyphens
# ---------------------------------------------------------------------------


def test_v22_pdf01_truetype_dejavu_turkish_diacritics_and_2col_boilerplate(
    tmp_path: Path, make_truetype_pdf: Callable[..., Path]
) -> None:
    """Real Matplotlib Type-42 DejaVuSans Turkish 2-col PDF must not tear ğ/ı/ş/İ or collapse."""
    page1 = [
        # <58%-width running header + centered footer in top/bottom 10%
        (0.08, 0.965, 8.5, "Yılmaz ve Kaya — Türk Eğitim Dergisi"),
        (0.45, 0.045, 8.5, "Sayfa 1 / 2"),
        # Full-width Turkish title with ğ, ı, ş, İ
        (0.08, 0.90, 13.0, "Lisans Öğrencilerinde Öz-Düzenleme ve İstatistiksel İlişki"),
        # Left column
        (0.08, 0.82, 10.0, "1. Giriş"),
        (0.08, 0.78, 8.5, "Öğrencilerin ışık ve çağdaş"),
        (0.08, 0.75, 8.5, "eğitim ortamlarında çalışması"),
        (0.08, 0.72, 8.5, "istatistiksel başarıyı artırır."),
        (0.08, 0.69, 8.5, "İstanbul örnekleminde N = 64."),
        # Right column
        (0.55, 0.82, 10.0, "2. Yöntem"),
        (0.55, 0.78, 8.5, "Araştırma yarı-"),
        (0.55, 0.75, 8.5, "deneysel ön-"),
        (0.55, 0.72, 8.5, "test son-test desenindedir."),
        (0.55, 0.69, 8.5, "Ölçek güvenilirliği 0,86 oldu."),
    ]
    page2 = [
        (0.08, 0.965, 8.5, "Yılmaz ve Kaya — Türk Eğitim Dergisi"),
        (0.45, 0.045, 8.5, "Sayfa 2 / 2"),
        (0.08, 0.86, 10.0, "3. Bulgular"),
        (0.08, 0.82, 8.5, "Ön-testten son-teste anlamlı"),
        (0.08, 0.79, 8.5, "gelişim gözlenmiştir (p = 0,006)."),
        (0.08, 0.76, 8.5, "Korelasyon r(62) = 0,46 bulundu."),
        (0.08, 0.73, 8.5, "Alt grup sonuçları raporlandı."),
        (0.55, 0.86, 10.0, "4. Tartışma"),
        (0.55, 0.82, 8.5, "Bulgular yalnızca tek üniversite"),
        (0.55, 0.79, 8.5, "örneklemi için geçerlidir."),
        (0.55, 0.76, 8.5, "Çok merkezli çalışmalar önerilir."),
        (0.55, 0.73, 8.5, "Çıkar çatışması bulunmamaktadır."),
    ]
    pdf_path = make_truetype_pdf(tmp_path / "tr_truetype_2col.pdf", [page1, page2])
    doc = parse_pdf(pdf_path, extract_tables=False)

    # Boilerplate stripped BEFORE XY-Cut++ so BOTH pages preserve 2-column reading order
    assert doc.metadata["layout_modes"]["1"] == "xycut_multicolumn"
    assert doc.metadata["layout_modes"]["2"] == "xycut_multicolumn"
    assert "Yılmaz ve Kaya" not in doc.full_text
    assert "Sayfa 1 / 2" not in doc.full_text
    assert "Sayfa 2 / 2" not in doc.full_text

    # Zero torn Turkish diacritic lines or fake single-letter headings
    assert "\nğ\n" not in doc.full_text
    assert "\nİ\n" not in doc.full_text
    assert "\n-\n" not in doc.full_text
    assert not any(sec.title.strip() in {"İ", "ğ", "ş", "ı"} for sec in doc.sections)

    # Full Turkish title & compound quotes anchor cleanly
    title_span = anchor_quote(
        doc, "Lisans Öğrencilerinde Öz-Düzenleme ve İstatistiksel İlişki"
    )
    assert title_span.anchor_verified is True
    assert title_span.page_no == 1

    col1_span = anchor_quote(
        doc,
        "Öğrencilerin ışık ve çağdaş eğitim ortamlarında çalışması istatistiksel başarıyı artırır.",
    )
    assert col1_span.anchor_verified is True
    assert col1_span.section_path == "1. Giriş"
    assert col1_span.bbox is not None and col1_span.bbox[2] < 320.0

    # Turkish academic prefix compounds preserved at EOL + hyphen-insensitive match works
    assert "yarı-deneysel" in doc.pages[0].text
    assert "ön-test" in doc.pages[0].text
    col2_hyphen = anchor_quote(doc, "Araştırma yarı-deneysel ön-test son-test desenindedir.")
    col2_joined = anchor_quote(doc, "Araştırma yarıdeneysel öntest sontest desenindedir.")
    assert col2_hyphen.anchor_verified is True
    assert col2_hyphen.section_path == "2. Yöntem"
    assert col2_joined.anchor_verified is True
    assert col2_joined.anchor_status == "normalized_match"
    assert col2_joined.section_path == "2. Yöntem"


def test_v22_fric04_yband_line_bucketing_overlap_dedup_and_stage2_floating_hyphens() -> None:
    """Verify Y-band bucketing fixes out-of-order diacritics/hyphens & Stage-2 tolerates \\n-\\n."""
    # Synthetic boxes replicating exact PDF-01 / FRIC-04 geometry:
    # 'ğ' has slightly smaller top than 'Y'; '—' has 0.6pt height centered on band;
    # '6, 778' overlaps 'Cilt: 20 Sayı: 46,' horizontally.
    boxes = [
        _TextBox(x0=152.3, top=31.1, x1=156.5, bottom=39.6, text="ğ"),
        _TextBox(x0=47.6, top=31.6, x1=52.9, bottom=37.9, text="Y"),
        _TextBox(x0=53.6, top=33.1, x1=54.4, bottom=37.9, text="ı"),
        _TextBox(x0=56.0, top=31.3, x1=111.3, bottom=39.6, text="lmaz ve Kaya"),
        _TextBox(x0=115.2, top=35.2, x1=122.8, bottom=35.8, text="—"),
        _TextBox(x0=125.9, top=31.3, x1=151.3, bottom=38.0, text="Türk E"),
        _TextBox(x0=158.0, top=31.3, x1=180.0, bottom=39.6, text="itim"),
        # Second line: shifted Word hyphen + duplicate overlap read
        _TextBox(x0=50.0, top=60.0, x1=90.0, bottom=68.0, text="English"),
        _TextBox(x0=90.8, top=63.8, x1=93.2, bottom=64.5, text="-"),
        _TextBox(x0=93.8, top=60.0, x1=130.0, bottom=68.0, text="medium 46,"),
        _TextBox(x0=126.0, top=60.0, x1=148.0, bottom=68.0, text="6, 778"),
    ]
    merged = _merge_inline_boxes(boxes)
    assert len(merged) == 2
    assert merged[0].text == "Yılmaz ve Kaya — Türk Eğitim"
    assert merged[1].text == "English-medium 46, 778"

    # Stage-2 anchor_quote() on pre-existing .doc.json carrying standalone floating hyphen lines
    legacy_doc = CanonicalDocument(
        doc_id="doc-legacy-fric04",
        source_id="src-legacy-01",
        doc_sha256="b" * 64,
        parser_backend="pypdfium2",
        page_count=1,
        pages=[
            DocumentPage(
                page_no=1,
                text=(
                    "Students from English medium\n-\nand four colleges showed over reliance\n"
                    "- -\naccuracy in yarıdeneysel trials (effect = -0.45, range 10-20)."
                ),
                char_count=135,
                char_start=0,
                char_end=135,
            )
        ],
        full_text=(
            "Students from English medium\n-\nand four colleges showed over reliance\n"
            "- -\naccuracy in yarıdeneysel trials (effect = -0.45, range 10-20)."
        ),
    )

    s_float1 = anchor_quote(legacy_doc, "Students from English medium and four colleges")
    assert s_float1.anchor_verified is True
    assert s_float1.anchor_status == "normalized_match"

    s_float2 = anchor_quote(legacy_doc, "over reliance accuracy in yarı-deneysel trials")
    assert s_float2.anchor_verified is True
    assert s_float2.anchor_status == "normalized_match"

    # Numeric signs/ranges MUST NOT be stripped by alphabetic hyphen tolerance!
    s_neg_tampered = anchor_quote(
        legacy_doc, "yarıdeneysel trials (effect = 0.45, range 10-20)."
    )
    assert s_neg_tampered.anchor_verified is False


# ---------------------------------------------------------------------------
# 2. V22-005 (PDF-05) & V22-017 (PDF-03) & V22-020 (PDF-06)
# ---------------------------------------------------------------------------


def test_v22_pdf05_valley_histogram_and_xycut_fallback_1col(tmp_path: Path) -> None:
    """Verify density-valley histogram tolerates <=1 bridging box and logs xycut_fallback_1col."""
    # Single-page 2-column PDF with 1 centered footer bridging the central gutter (not stripped
    # because n_pages == 1): density-valley histogram MUST still find the gutter!
    p_single_bridged: list[tuple[float, float, float, str]] = [
        (54, 750, 10, "1. Introduction"),
        (315, 750, 10, "2. Methods"),
        (54, 734, 10, "Left column alpha line one"),
        (315, 734, 10, "Right column beta line one"),
        (54, 718, 10, "Left column alpha line two"),
        (315, 718, 10, "Right column beta line two"),
        (54, 702, 10, "Left column alpha line three"),
        (315, 702, 10, "Right column beta line three"),
        (260, 40, 9, "Centered Footer 1"),  # bridges x=260..340 across central gutter
    ]
    pdf_bridged = _make_positioned_pdf(tmp_path / "single_bridged.pdf", [p_single_bridged])
    doc_b = parse_pdf(pdf_bridged, extract_tables=False)
    assert doc_b.metadata["layout_modes"]["1"] == "xycut_multicolumn"
    t = doc_b.pages[0].text
    assert t.index("Left column alpha line three") < t.index("Right column beta line one")

    # Direct _find_x_gutters check: 2 bridging boxes collapse the valley cleanly -> []
    boxes_2bridge = [
        _TextBox(50, 100, 240, 110, "L1"),
        _TextBox(50, 120, 240, 130, "L2"),
        _TextBox(50, 140, 240, 150, "L3"),
        _TextBox(320, 100, 520, 110, "R1"),
        _TextBox(320, 120, 520, 130, "R2"),
        _TextBox(320, 140, 520, 150, "R3"),
        _TextBox(180, 160, 400, 170, "Bridge One"),
        _TextBox(180, 180, 400, 190, "Bridge Two"),
    ]
    assert _find_x_gutters(boxes_2bridge, 50.0, 520.0, 595.0) == []

    # Page where _is_multicolumn_page is True, yet 2 medium-width (<58%) boxes bridge both
    # columns across the central gutter -> must record layout_modes["1"] == "xycut_fallback_1col"
    p_fallback: list[tuple[float, float, float, str]] = [
        (54, 750, 10, "ColA row one text span"),
        (320, 750, 10, "ColB row one text span"),
        (54, 734, 10, "ColA row two text span"),
        (320, 734, 10, "ColB row two text span"),
        (54, 718, 10, "ColA row three text span"),
        (320, 718, 10, "ColB row three text span"),
        (110, 680, 10, "First medium width bridge line spanning center cols"),
        (110, 664, 10, "Second medium width bridge line spanning center cols"),
    ]
    pdf_fb = _make_positioned_pdf(tmp_path / "fallback_1col.pdf", [p_fallback])
    doc_fb = parse_pdf(pdf_fb, extract_tables=False)
    assert doc_fb.metadata["layout_modes"]["1"] == "xycut_fallback_1col"


def test_v22_pdf03_and_pdf06_eol_heading_guard_and_cross_col_bbox_cap(tmp_path: Path) -> None:
    """2-line EOL-merged sentences never become Level-1 headings; cross-col bbox stays capped."""
    # 1. PDF-03: 2-line EOL-merged short body sentence (<=10 words, capitalized) must NOT be
    # promoted to a typographic heading despite multi-line union height > 2x median line height.
    p_eol: list[tuple[float, float, float, str]] = [
        (54, 760, 10, "1. Bulgular"),
        (54, 740, 10, "Sosyo-"),
        (54, 726, 10, "ekonomik düzey farkı saptandı"),
        (54, 708, 10, "Katılımcıların üst-"),
        (54, 694, 10, "biliş ve psiko-"),
        (54, 680, 10, "sosyal puanları ölçüldü."),
        (54, 662, 10, "Eş-"),
        (54, 648, 10, "zamanlı çok-"),
        (54, 634, 10, "katmanlı tek-"),
        (54, 620, 10, "gruplu analiz tamamlandı."),
    ]
    pdf = _make_positioned_pdf(tmp_path / "tr_compounds.pdf", [p_eol])
    doc = parse_pdf(pdf, extract_tables=False)

    sec_titles = [s.title for s in doc.sections]
    assert sec_titles == ["1. Bulgular"]
    assert "Sosyo-ekonomik düzey farkı saptandı" in doc.full_text
    assert "üst-biliş" in doc.full_text
    assert "psiko-sosyal" in doc.full_text
    assert "Eş-zamanlı" in doc.full_text
    assert "çok-katmanlı" in doc.full_text
    assert "tek-gruplu" in doc.full_text

    # 2. PDF-06: cross-column EOL hyphen merge caps bbox to primary column & single-line height
    col1_bot = _TextBox(x0=42.0, top=330.0, x1=155.0, bottom=338.0, text="istatistik-")
    col2_top = _TextBox(x0=318.0, top=140.0, x1=490.0, bottom=148.0, text="sel muhakeme puanı")
    text, spans, single_heights, merged_offsets = _join_boxes_with_line_spans_meta(
        [col1_bot, col2_top]
    )
    assert text == "istatistiksel muhakeme puanı"
    assert len(spans) == 1
    _, _, x0, top, x1, bottom = spans[0]
    assert x0 == 42.0 and x1 == 155.0  # capped to Col 1 (NOT 490.0!)
    assert top == 330.0 and bottom == 338.0  # capped to Col 1 (NOT 140.0..338.0!)
    assert single_heights[0] == 8.0
    assert 0 in merged_offsets


# ---------------------------------------------------------------------------
# 3. V22-012 (FRIC-12, STORE-01): Optional Anchor, Atomic Batch & Fuzzy Diags
# ---------------------------------------------------------------------------


def test_v22_012_optional_anchor_atomic_batch_rollback_and_fuzzy_diagnostics(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify optional anchor default, atomic rollback, fuzzy_match details & --update hint."""
    # 1. Schema default: anchor & anchor_verified optional, default unverified & fail-closed
    ev_default = EvidenceUnit(
        evidence_id="ev-default-001",
        source_id="src-study-2026",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="finding",
        verbatim_quote="Observed agreement reached 0.89 across 240 paired items.",
    )
    assert ev_default.anchor.anchor_status == "unverified"
    assert ev_default.anchor_verified is False

    with pytest.raises(ValidationError):
        EvidenceUnit(
            evidence_id="ev-default-bad",
            source_id="src-study-2026",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote="Cannot verify unverified anchor.",
            anchor=SourceSpan(anchor_status="unverified"),
            anchor_verified=True,
        )

    # 2. Setup workspace + real PDF
    ws = Workspace.init_workspace(tmp_path / "ws-atomic", locale="tr", title="Atomic Batch Test")
    pdf_path = make_text_pdf(
        ws.pdfs_dir / "study.pdf",
        [
            [
                "1. Results",
                "Observed agreement reached 0.89 with Cohen kappa of 0.81 across 240 paired items.",
                "Secondary subgroup accuracy reached 0.92 across 120 blind evaluations.",
                "All confidence intervals used Wilson score intervals at ninety-five percent.",
            ]
        ],
    )
    doc = parse_pdf(pdf_path, source_id="src-study-2026", extract_tables=False)
    doc_json = tmp_path / "study.doc.json"
    write_json(doc_json, doc)

    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source(
                    "src-study-2026",
                    "Study2026",
                    "Atomic Batch Study",
                    tier=EvidenceTier.L1_FULLTEXT_SPAN,
                    local_pdf_path="sources/pdfs/study.pdf",
                )
            ]
        )
    )

    # 3. 3-item batch WITHOUT anchor/anchor_verified fields where item #2 has a 1-char typo ->
    #    triggers Stage-4 fuzzy_match, exits 4 with full diagnostics, and writes ZERO rows!
    batch_bad = tmp_path / "batch_bad.json"
    write_json(
        batch_bad,
        [
            {
                "evidence_id": "ev-batch-001",
                "source_id": "src-study-2026",
                "evidence_tier": "L1_FULLTEXT_SPAN",
                "kind": "finding",
                "verbatim_quote": (
                    "Observed agreement reached 0.89 with Cohen kappa of 0.81 "
                    "across 240 paired items."
                ),
            },
            {
                "evidence_id": "ev-batch-002",
                "source_id": "src-study-2026",
                "evidence_tier": "L1_FULLTEXT_SPAN",
                "kind": "finding",
                # Minor typo "subgrup" -> Stage-4 fuzzy_match (fail-closed)
                "verbatim_quote": (
                    "Secondary subgrup accuracy reached 0.92 across 120 blind evaluations."
                ),
            },
            {
                "evidence_id": "ev-batch-003",
                "source_id": "src-study-2026",
                "evidence_tier": "L1_FULLTEXT_SPAN",
                "kind": "method_detail",
                "verbatim_quote": (
                    "All confidence intervals used Wilson score intervals at ninety-five percent."
                ),
            },
        ],
    )
    code, err_env = _run_cli_json(
        capsys,
        [
            "evidence",
            "add",
            "--input",
            str(batch_bad),
            "--doc",
            str(doc_json),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.GATE_BLOCKED)
    assert err_env["ok"] is False
    err0 = err_env["errors"][0]
    assert err0["code"] == "ANCHOR_VERIFICATION_FAILED"
    assert "fuzzy_match" in err0["message"]
    assert "mismatch" not in err0["message"]
    assert err0["details"]["anchor_status"] == "fuzzy_match"
    assert err0["details"]["page_no"] == 1
    assert err0["details"]["bbox"] is not None
    assert err0["details"]["match_score"] >= 0.92
    excerpt = err0["details"]["match_diagnostics"]["candidate_excerpt"]
    assert "Secondary subgroup accuracy" in excerpt
    # 100% atomic rollback: ZERO evidence units persisted!
    assert list_evidence(ws) == []

    # 4. Fix item #2 and retry the SAME 3-item batch -> commits all 3 cleanly!
    fixed_items = json.loads(batch_bad.read_text(encoding="utf-8"))
    fixed_items[1]["verbatim_quote"] = (
        "Secondary subgroup accuracy reached 0.92 across 120 blind evaluations."
    )
    batch_ok = tmp_path / "batch_ok.json"
    write_json(batch_ok, fixed_items)
    code_ok, ok_env = _run_cli_json(
        capsys,
        [
            "evidence",
            "add",
            "--input",
            str(batch_ok),
            "--doc",
            str(doc_json),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_ok == int(ExitCode.OK)
    assert ok_env["data"]["added_count"] == 3
    assert len(list_evidence(ws)) == 3
    assert all(ev.anchor_verified for ev in list_evidence(ws))

    # 5. Re-running without --update reports CLI '--update' hint (never Python 'update=True')
    code_dup, dup_env = _run_cli_json(
        capsys,
        [
            "evidence",
            "add",
            "--input",
            str(batch_ok),
            "--doc",
            str(doc_json),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_dup == int(ExitCode.USAGE_ERROR)
    assert dup_env["errors"][0]["code"] == "DUPLICATE_EVIDENCE_ID"
    assert "--update" in dup_env["errors"][0]["message"]
    assert "update=True" not in dup_env["errors"][0]["message"]

    # 6. Atomic claim batch rollback: valid claim #1 + orphan claim #2 -> ZERO claims written
    claims_bad = tmp_path / "claims_bad.json"
    write_json(
        claims_bad,
        [
            {
                "claim_id": "clm-batch-001",
                "statement": "Observed inter-rater agreement reached 0.89 across 240 items.",
                "modality": "descriptive",
                "strongest_evidence_tier": "L1_FULLTEXT_SPAN",
                "evidence_links": [{"evidence_id": "ev-batch-001", "relation": "supports"}],
            },
            {
                "claim_id": "clm-batch-002",
                "statement": "Orphan claim referencing a nonexistent evidence unit.",
                "modality": "descriptive",
                "strongest_evidence_tier": "L1_FULLTEXT_SPAN",
                "evidence_links": [{"evidence_id": "ev-missing-999", "relation": "supports"}],
            },
        ],
    )
    code_cb, cb_env = _run_cli_json(
        capsys,
        ["claim", "add", "--input", str(claims_bad), "--workspace", str(ws.root), "--json"],
    )
    assert code_cb == int(ExitCode.GATE_BLOCKED)
    assert cb_env["errors"][0]["code"] == "ORPHAN_CLAIM_EVIDENCE_MISSING"
    assert list_claims(ws) == []

    # Valid claim add then duplicate claim -> '--update' message (never 'update=True')
    claim_one = tmp_path / "claim_one.json"
    write_json(claim_one, json.loads(claims_bad.read_text(encoding="utf-8"))[0])
    code_c1, _ = _run_cli_json(
        capsys,
        ["claim", "add", "--input", str(claim_one), "--workspace", str(ws.root), "--json"],
    )
    assert code_c1 == int(ExitCode.OK)
    code_cdup, cdup_env = _run_cli_json(
        capsys,
        ["claim", "add", "--input", str(claim_one), "--workspace", str(ws.root), "--json"],
    )
    assert code_cdup == int(ExitCode.USAGE_ERROR)
    assert cdup_env["errors"][0]["code"] == "DUPLICATE_CLAIM_ID"
    assert "--update" in cdup_env["errors"][0]["message"]
    assert "update=True" not in cdup_env["errors"][0]["message"]


# ---------------------------------------------------------------------------
# 4. V22-015 (FRIC-11, STATS-01): File Lock, --no-catalog-update & Exit 2
# ---------------------------------------------------------------------------


def test_v22_015_workspace_file_lock_no_catalog_update_and_catalog_schema_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify cross-platform lock exclusion, --no-catalog-update, and CATALOG_SCHEMA_ERROR."""
    # 1. Cross-platform workspace_file_lock mutual exclusion + timeout
    target_data = tmp_path / "catalog.json"
    target_data.write_text("{}", encoding="utf-8")
    holder_ready = threading.Event()
    release_holder = threading.Event()
    timeout_hit = threading.Event()

    def _hold() -> None:
        with workspace_file_lock(target_data, timeout_sec=2.0) as lf:
            assert lf.suffix == ".lock"
            assert lf.is_file()
            holder_ready.set()
            release_holder.wait(timeout=5.0)

    t = threading.Thread(target=_hold)
    t.start()
    try:
        assert holder_ready.wait(timeout=2.0)
        with pytest.raises(TimeoutError):
            with workspace_file_lock(target_data, timeout_sec=0.12):
                pass
        timeout_hit.set()
    finally:
        release_holder.set()
        t.join(timeout=5.0)
    assert timeout_hit.is_set()

    # After release, re-acquiring succeeds immediately
    with workspace_file_lock(target_data, timeout_sec=1.0):
        pass

    # 2. --no-catalog-update leaves sources/catalog.json untouched for BOTH pdf and jats
    ws = Workspace.init_workspace(tmp_path / "ws-ingest", locale="tr", title="Ingest Lock Test")
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source(
                    "src-pdf-01",
                    "Pdf2026",
                    "PDF Source",
                    tier=EvidenceTier.L2_ABSTRACT_ONLY,
                ),
                _make_source(
                    "src-jats-01",
                    "Jats2026",
                    "JATS Source",
                    tier=EvidenceTier.L2_ABSTRACT_ONLY,
                ),
            ]
        )
    )
    pdf_src = make_text_pdf(
        tmp_path / "ext_paper.pdf",
        [["1. Intro", "Sufficient empirical content across methods and results sections."]],
    )
    jats_src = tmp_path / "ext_paper.xml"
    write_text_utf8(jats_src, SAMPLE_JATS_XML)

    cat_sha_before = sha256_file(ws.catalog_path)

    code_p, res_p = _run_cli_json(
        capsys,
        [
            "ingest",
            "pdf",
            str(pdf_src),
            "--source-id",
            "src-pdf-01",
            "--no-catalog-update",
            "--out",
            str(tmp_path / "p.doc.json"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_p == int(ExitCode.OK)
    assert res_p["data"]["catalog_updated"] is False
    assert res_p["data"]["tier_promoted_to_l1"] is False
    assert sha256_file(ws.catalog_path) == cat_sha_before

    code_j, res_j = _run_cli_json(
        capsys,
        [
            "ingest",
            "jats",
            str(jats_src),
            "--source-id",
            "src-jats-01",
            "--no-catalog-update",
            "--out",
            str(tmp_path / "j.doc.json"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_j == int(ExitCode.OK)
    assert res_j["data"]["catalog_updated"] is False
    assert res_j["data"]["tier_promoted_to_l1"] is False
    assert sha256_file(ws.catalog_path) == cat_sha_before

    # Without --no-catalog-update, updates catalog cleanly under lock and promotes to L1
    code_p2, res_p2 = _run_cli_json(
        capsys,
        [
            "ingest",
            "pdf",
            str(pdf_src),
            "--source-id",
            "src-pdf-01",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_p2 == int(ExitCode.OK)
    assert res_p2["data"]["catalog_updated"] is True
    assert res_p2["data"]["tier_promoted_to_l1"] is True

    # 3. Malformed catalog.json -> ExitCode.USAGE_ERROR (2), CATALOG_SCHEMA_ERROR (NOT exit 1!)
    write_text_utf8(ws.catalog_path, '{"schema_version": "2.0.0", "sources": [{"bad": true}]}\n')
    for subcmd, fpath, sid in (
        ("pdf", pdf_src, "src-pdf-01"),
        ("jats", jats_src, "src-jats-01"),
    ):
        code_err, env_err = _run_cli_json(
            capsys,
            [
                "ingest",
                subcmd,
                str(fpath),
                "--source-id",
                sid,
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert code_err == int(ExitCode.USAGE_ERROR)
        assert env_err["ok"] is False
        assert env_err["errors"][0]["code"] == "CATALOG_SCHEMA_ERROR"


# ---------------------------------------------------------------------------
# 5. V22-018 (FRIC-18): Verified-First Index Filtering & Per-Kind BM25 Norm
# ---------------------------------------------------------------------------


def test_v22_018_index_query_verified_first_and_per_kind_bm25_normalization(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exclude blocked/screened_out sources by default and prevent catalog BM25 drowning L1 ev."""
    ws = Workspace.init_workspace(tmp_path / "ws-idx", locale="tr", title="Verified-First Index")
    sources = [
        _make_source(
            "src-verified-l1",
            "Verified2026",
            "Formative feedback writing study",
            tier=EvidenceTier.L1_FULLTEXT_SPAN,
            lifecycle_status="full_text_parsed",
            abstract="Higher education empirical study with controlled pretest-posttest.",
            doi="10.1000/v22.verified",
        ),
        _make_source(
            "src-unverified-01",
            "Unver2026",
            "Formative feedback writing formative feedback writing formative feedback",
            tier=EvidenceTier.UNVERIFIED_BLOCKED,
            verification_status=VerificationStatus.NOT_FOUND,
            lifecycle_status="blocked_unverified",
            abstract="Formative feedback writing formative feedback writing.",
            doi="10.1000/v22.unverified",
        ),
        _make_source(
            "src-retracted-01",
            "Retr2026",
            "Formative feedback writing retracted paper",
            tier=EvidenceTier.RETRACTED_BLOCKED,
            verification_status=VerificationStatus.RETRACTED_BLOCKED,
            retraction_status="retracted",
            lifecycle_status="blocked_retracted",
            abstract="Formative feedback writing retracted results.",
            doi="10.1000/v22.retracted",
        ),
        _make_source(
            "src-screenedout-01",
            "Out2026",
            "Formative feedback writing screened out review",
            tier=EvidenceTier.L2_ABSTRACT_ONLY,
            lifecycle_status="screened_out",
            abstract="Formative feedback writing secondary opinion piece.",
            doi="10.1000/v22.screenedout",
        ),
    ]
    # Add 20 verified catalog sources packed with query terms so raw BM25 would swamp evidence
    for idx in range(20):
        sources.append(
            _make_source(
                f"src-bulk-{idx:02d}",
                f"Bulk{idx:02d}Y2025",
                f"Formative feedback writing rubric {idx}",
                tier=EvidenceTier.L2_ABSTRACT_ONLY,
                lifecycle_status="verified",
                abstract="Formative feedback writing formative feedback writing study.",
                doi=f"10.1000/v22.bulk.{idx:02d}",
            )
        )
    ws.save_catalog(SourceCatalog(sources=sources))

    add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-verified-001",
            source_id="src-verified-l1",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote=(
                "Formative feedback improved academic writing scores across 64 undergraduates."
            ),
            anchor=SourceSpan(
                parser_engine="pypdfium2",
                doc_sha256="c" * 64,
                page_no=2,
                char_start=10,
                char_end=88,
                anchor_status="exact_match",
            ),
            anchor_verified=True,
        ),
    )
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-verified-001",
            statement="Formative feedback is associated with improved writing outcomes.",
            modality="correlational",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-verified-001", relation="supports")],
        ),
    )
    rebuild_index(ws)

    # 1. Default query excludes UNVERIFIED_BLOCKED, RETRACTED_BLOCKED, screened_out
    #    AND per-kind BM25 normalization ranks verified L1 evidence at the top (not #20!)
    hits_default = query_fts(ws, "formative feedback writing", kind="all", limit=10)
    ids_default = [h.record_id for h in hits_default]
    assert "src-unverified-01" not in ids_default
    assert "src-retracted-01" not in ids_default
    assert "src-screenedout-01" not in ids_default
    assert hits_default[0].kind == "evidence"
    assert hits_default[0].record_id == "ev-verified-001"
    assert "clm-verified-001" in ids_default[:3]

    # 2. CLI default vs --include-excluded
    code_def, env_def = _run_cli_json(
        capsys,
        [
            "index",
            "query",
            "formative feedback writing",
            "--limit",
            "10",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_def == int(ExitCode.OK)
    assert env_def["data"].get("include_excluded", False) is False
    cli_ids_def = [h["record_id"] for h in env_def["data"]["hits"]]
    assert "src-unverified-01" not in cli_ids_def
    assert "src-retracted-01" not in cli_ids_def
    assert "src-screenedout-01" not in cli_ids_def
    assert env_def["data"]["hits"][0]["record_id"] == "ev-verified-001"

    code_inc, env_inc = _run_cli_json(
        capsys,
        [
            "index",
            "query",
            "formative feedback writing",
            "--kind",
            "source",
            "--limit",
            "30",
            "--include-excluded",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_inc == int(ExitCode.OK)
    assert env_inc["data"]["include_excluded"] is True
    cli_ids_inc = {h["record_id"] for h in env_inc["data"]["hits"]}
    assert {"src-unverified-01", "src-retracted-01", "src-screenedout-01"} <= cli_ids_inc
