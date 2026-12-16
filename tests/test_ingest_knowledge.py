"""Comprehensive Wave 2 Team 2 tests for ingest, knowledge store/search, exporters, and CLIs."""

from __future__ import annotations

import io
import json
import math
import time
import zipfile
from pathlib import Path
from typing import Any

import matplotlib
import pytest
from docx import Document
from matplotlib.backends.backend_pdf import PdfPages
from openpyxl import load_workbook

matplotlib.use("Agg")
import matplotlib.pyplot as plt

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json, write_text_utf8
from research_intel.core.provenance import load_events, record_event
from research_intel.core.workspace import Workspace
from research_intel.export.bib_csl import (
    check_citations,
    export_bibtex,
    export_csl_json,
    format_entry_apa,
    format_entry_tubitak,
)
from research_intel.export.docx_writer import (
    STYLE_BODY,
    STYLE_CAPTION,
    STYLE_NOTE,
    STYLE_REFERENCE,
    SectionWriter,
    ensure_styles,
)
from research_intel.export.figstyle import (
    DEFAULT_SYNTHETIC_WATERMARK,
    turkish_decimal,
)
from research_intel.export.figstyle import apply as apply_figstyle
from research_intel.export.figstyle import save as save_figure
from research_intel.export.md_to_docx import build_docx
from research_intel.export.pdf_check import check_pdf
from research_intel.export.pdf_render import render_docx_to_pdf, word_script_path
from research_intel.export.stats import (
    association_test,
    cohen_kappa,
    holm,
    mcnemar_test,
    prf1,
    wilson_ci,
    worst_case_margin,
)
from research_intel.export.xlsx_matrix import export_workspace_matrix_xlsx
from research_intel.ingest.draft import import_draft
from research_intel.ingest.jats import parse_jats
from research_intel.ingest.pdf_light import anchor_quote, parse_pdf
from research_intel.knowledge.search_mem import InMemorySearchIndex, tokenize_tr
from research_intel.knowledge.store import (
    AnchorVerificationError,
    OrphanReferenceError,
    SourceBlockedError,
    TierTransparencyError,
    add_claim,
    add_evidence,
    list_claims,
    list_evidence,
)
from research_intel.schemas import (
    ClaimEntailment,
    ClaimRecord,
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EntailmentStatus,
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
    UserAttestation,
    VerificationStatus,
)

SAMPLE_JATS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<article article-type="research-article">
  <front>
    <journal-meta>
      <journal-title-group>
        <journal-title>Journal of Open Evidence Systems</journal-title>
      </journal-title-group>
    </journal-meta>
    <article-meta>
      <article-id pub-id-type="doi">10.1000/joes.2025.001</article-id>
      <article-id pub-id-type="pmc">PMC9876543</article-id>
      <title-group>
        <article-title>Deterministic Grounding for Scientific Literature Review</article-title>
      </title-group>
      <pub-date pub-type="epub"><year>2025</year></pub-date>
      <abstract id="abs-1">
        <p>This study evaluates deterministic span anchoring across 120 biomedical articles.</p>
      </abstract>
    </article-meta>
  </front>
  <body>
    <sec id="sec-intro">
      <title>1. Introduction</title>
      <p>Hallucinated citations undermine reproducibility in automated literature reviews.</p>
    </sec>
    <sec id="sec-methods">
      <title>2. Methods</title>
      <p>We evaluated exact and normalized matching over JATS XML and PDF full texts.</p>
      <sec id="sec-sample">
        <title>2.1 Sample Design</title>
        <p>The stratified corpus contained 120 peer-reviewed open-access papers.</p>
      </sec>
      <table-wrap id="tbl-1">
        <label>Table 1</label>
        <caption><p>Anchor accuracy by parser tier.</p></caption>
        <table>
          <thead>
            <tr><th>Tier</th><th>Precision</th><th>Recall</th></tr>
          </thead>
          <tbody>
            <tr><td>JATS XML</td><td>0.99</td><td>0.98</td></tr>
            <tr><td>PDF Light</td><td>0.96</td><td>0.94</td></tr>
          </tbody>
        </table>
      </table-wrap>
    </sec>
  </body>
</article>
"""


def _make_sample_pdf(path: Path, pages_lines: list[list[str]], *, a4: bool = True) -> Path:
    """Create a real multi-page vector PDF via matplotlib PdfPages (zero binary fixtures)."""
    figsize = (8.27, 11.69) if a4 else (6.0, 6.0)
    with PdfPages(str(path)) as pdf:
        for lines in pages_lines:
            fig = plt.figure(figsize=figsize)
            y = 0.88
            for line in lines:
                fig.text(0.14, y, line, fontsize=11, family="DejaVu Sans")
                y -= 0.055
            pdf.savefig(fig)
            plt.close(fig)
    return path


def _make_source(
    source_id: str,
    citekey: str,
    title: str,
    *,
    family: str = "Cohen",
    given: str = "Jacob",
    literal: str | None = None,
    year: int = 1960,
    doi: str | None = "10.1177/001316446002000104",
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    verification_status: VerificationStatus = VerificationStatus.VERIFIED,
    retraction_status: str = "clean",
    lifecycle_status: str = "verified",
    abstract: str | None = None,
    container_title: str = "Educational and Psychological Measurement",
    csl_type: str = "article-journal",
    local_pdf_path: str | None = None,
) -> SourceRecord:
    author = [CslAuthor(literal=literal)] if literal else [CslAuthor(family=family, given=given)]
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type=csl_type,  # type: ignore[arg-type]
            title=title,
            author=author,
            issued=CslIssued(date_parts=[[year]]),
            container_title=container_title,
            volume=20 if csl_type == "article-journal" else None,
            issue=1 if csl_type == "article-journal" else None,
            page="37-46" if csl_type == "article-journal" else None,
            DOI=doi,
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(doi=doi),
        evidence_tier=tier,
        lifecycle_status=lifecycle_status,  # type: ignore[arg-type]
        verification=SourceVerification(
            status=verification_status,
            reconciliation_score=(
                0.98 if verification_status == VerificationStatus.VERIFIED else 0.1
            ),
            retraction_status=retraction_status,  # type: ignore[arg-type]
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(
            local_pdf_path=local_pdf_path,
            ingest_method="oa_api" if local_pdf_path else "metadata_only",
        ),
        user_attestation=(
            UserAttestation(attested_by="lead", reason="paywalled_paper")
            if tier == EvidenceTier.L3_METADATA_CITED
            else None
        ),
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
# 1. Document Ingestion (Tier 0 JATS XML, Tier 1 PDF + anchor_quote, Draft)
# ---------------------------------------------------------------------------


def test_jats_xml_ingestion_and_xpath_anchoring(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = parse_jats(SAMPLE_JATS_XML, source_id="src-joes-2025")
    assert doc.parser_backend == "jats_xml"
    assert doc.source_id == "src-joes-2025"
    assert len(doc.doc_sha256) == 64
    assert doc.title == "Deterministic Grounding for Scientific Literature Review"
    assert doc.low_text_density_warning is False
    assert doc.page_count == 1
    assert len(doc.sections) == 4  # Abstract, 1. Intro, 2. Methods, 2.1 Sample Design
    assert all(sec.xpath and sec.xpath.startswith("/article/") for sec in doc.sections)
    assert any(sec.level == 2 and sec.title == "2.1 Sample Design" for sec in doc.sections)
    assert len(doc.tables) == 1
    assert doc.tables[0].headers == ["Tier", "Precision", "Recall"]
    assert doc.tables[0].rows[0] == ["JATS XML", "0.99", "0.98"]
    assert doc.tables[0].xpath and "table-wrap" in doc.tables[0].xpath

    # Anchor quote directly against JATS CanonicalDocument -> populates xpath & section_path
    span = anchor_quote(
        doc, "The stratified corpus contained 120 peer-reviewed open-access papers."
    )
    assert span.anchor_verified is True
    assert span.anchor_status == "exact_match"
    assert span.doc_sha256 == doc.doc_sha256
    assert span.xpath is not None and "/sec" in span.xpath
    assert span.section_path == "2.1 Sample Design"

    # CLI ri ingest jats round-trip
    ws = Workspace.init_workspace(tmp_path / "jats-ws", title="JATS Test Workspace")
    jats_file = tmp_path / "sample.xml"
    write_text_utf8(jats_file, SAMPLE_JATS_XML)
    out_json = tmp_path / "jats_doc.json"

    code, res = _run_cli_json(
        capsys,
        [
            "ingest",
            "jats",
            str(jats_file),
            "--source-id",
            "src-joes-2025",
            "--out",
            str(out_json),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert res["ok"] is True
    assert res["data"]["section_count"] == 4
    assert res["data"]["table_count"] == 1
    assert out_json.is_file()


def test_pdf_light_ingestion_anchor_quote_and_low_density(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pdf_path = _make_sample_pdf(
        tmp_path / "study.pdf",
        [
            [
                "1. Introduction",
                "Inter-rater reliability uses Cohen kappa across nominal scales.",
                "Our benchmark evaluates 240 annotated pairs under blind double coding.",
            ],
            [
                "2. Results",
                "Observed agreement reached 0.89 with kappa of 0.81 across raters.",
                "All confidence intervals used Wilson score intervals at ninety-five percent.",
            ],
        ],
    )

    doc = parse_pdf(pdf_path, source_id="src-study-2026")
    assert doc.parser_backend in {"pypdfium2", "pdfplumber"}
    assert doc.page_count == 2
    assert len(doc.doc_sha256) == 64
    assert doc.low_text_density_warning is False
    assert "Cohen kappa" in doc.pages[0].text
    assert "kappa of 0.81" in doc.pages[1].text

    # Exact quote match on page 2
    quote = "Observed agreement reached 0.89 with kappa of 0.81 across raters."
    span = anchor_quote(doc, quote)
    assert span.anchor_verified is True
    assert span.anchor_status == "exact_match"
    assert span.page_no == 2
    assert span.doc_sha256 == doc.doc_sha256
    assert span.charspan is not None
    c_start, c_end = span.charspan
    assert doc.pages[1].text[c_start:c_end] == quote

    # Whitespace-normalized match
    varied_quote = "Observed   agreement\nreached 0.89   with kappa of 0.81"
    norm_span = anchor_quote(doc, varied_quote)
    assert norm_span.anchor_verified is True
    assert norm_span.anchor_status == "normalized_match"
    assert norm_span.page_no == 2
    assert norm_span.charspan is not None

    # Non-existent quote fails deterministically (anchor_verified=False)
    bad_span = anchor_quote(doc, "This fabricated sentence never appeared anywhere in the PDF.")
    assert bad_span.anchor_verified is False
    assert bad_span.anchor_status == "mismatch"
    assert bad_span.page_no is None
    assert bad_span.charspan is None

    # Low-text-density / scanned-like PDF triggers warning
    sparse_pdf = _make_sample_pdf(tmp_path / "scanned.pdf", [["scan"]])
    sparse_doc = parse_pdf(sparse_pdf)
    assert sparse_doc.low_text_density_warning is True
    assert sparse_doc.warnings

    # CLI ri ingest pdf round-trip
    ws = Workspace.init_workspace(tmp_path / "pdf-ws", title="PDF Test Workspace")
    out_doc = tmp_path / "parsed.json"
    code, res = _run_cli_json(
        capsys,
        [
            "ingest",
            "pdf",
            str(pdf_path),
            "--source-id",
            "src-study-2026",
            "--out",
            str(out_doc),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert res["ok"] is True
    assert res["data"]["page_count"] == 2
    assert res["data"]["doc_sha256"] == doc.doc_sha256
    assert out_doc.is_file()


def test_draft_importer_docx_pdf_and_markdown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Build a sample DOCX draft with headings, bullets, and a table
    docx_src = tmp_path / "draft.docx"
    d = Document()
    d.add_heading("Research Proposal Draft", level=1)
    d.add_paragraph("Background paragraph explaining the study problem.")
    d.add_heading("Methods", level=2)
    d.add_paragraph("Stratified sampling across cohorts.", style="List Bullet")
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Metric"
    tbl.cell(0, 1).text = "Target"
    tbl.cell(1, 0).text = "Kappa"
    tbl.cell(1, 1).text = ">= 0.75"
    d.save(str(docx_src))

    out_md = tmp_path / "imported.md"
    result = import_draft(docx_src, out_path=out_md)
    assert out_md.is_file()
    assert "# Research Proposal Draft" in result.markdown
    assert "## Methods" in result.markdown
    assert "| Metric | Target |" in result.markdown
    assert result.table_count == 1
    assert len(result.headings) == 2

    # CLI ri ingest draft on PDF
    pdf_draft = _make_sample_pdf(
        tmp_path / "draft.pdf",
        [
            [
                "1. Overview",
                "Structured experimental evaluation of reproducible academic pipelines.",
                "2. Methods",
                "Controlled comparison of exact versus normalized span verification.",
            ]
        ],
    )
    pdf_out = tmp_path / "from_pdf.md"
    code, res = _run_cli_json(
        capsys,
        ["ingest", "draft", str(pdf_draft), "--out", str(pdf_out), "--json"],
    )
    assert code == int(ExitCode.OK)
    assert res["ok"] is True
    assert pdf_out.is_file()
    assert "1. Overview" in pdf_out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 2. Fail-Closed Knowledge Store (Evidence + Claims) & CLI
# ---------------------------------------------------------------------------


def test_knowledge_store_fail_closed_evidence_and_claims(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ks-ws", title="Fail-Closed Store Test")

    pdf_file = _make_sample_pdf(
        ws.pdfs_dir / "cohen1960.pdf",
        [
            [
                "The coefficient kappa is the proportion of agreement beyond chance.",
                "Upper bound of kappa equals one under complete agreement between judges.",
            ]
        ],
    )
    parsed_pdf = parse_pdf(pdf_file, source_id="src-cohen-1960")

    src_l1 = _make_source(
        "src-cohen-1960",
        "Cohen1960",
        "A Coefficient of Agreement for Nominal Scales",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
        local_pdf_path="sources/pdfs/cohen1960.pdf",
    )
    src_l2 = _make_source(
        "src-abstract-2024",
        "Demir2024",
        "İstanbul Üniversitesi Makine Öğrenmesi İncelemesi",
        family="Demir",
        given="Ayşe",
        year=2024,
        doi="10.1000/demir.2024",
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
        abstract="Bu özet yalnızca soyut düzeyde bulguları içerir.",
    )
    src_l3 = _make_source(
        "src-book-2020",
        "Yilmaz2020",
        "Araştırma Yöntemleri El Kitabı",
        family="Yılmaz",
        given="Mehmet",
        year=2020,
        doi=None,
        tier=EvidenceTier.L3_METADATA_CITED,
        csl_type="book",
    )
    src_retracted = _make_source(
        "src-retracted-2022",
        "BadPaper2022",
        "Retracted Study With Fabricated Metrics",
        family="Bad",
        given="Author",
        year=2022,
        doi="10.1000/retracted.2022",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        verification_status=VerificationStatus.RETRACTED_BLOCKED,
        retraction_status="retracted",
        lifecycle_status="blocked_retracted",
    )
    src_unverified = _make_source(
        "src-unverified-2025",
        "Ghost2025",
        "Hallucinated Paper Never Published",
        family="Ghost",
        given="Writer",
        year=2025,
        doi="10.1000/ghost.2025",
        tier=EvidenceTier.UNVERIFIED_BLOCKED,
        verification_status=VerificationStatus.NOT_FOUND,
        lifecycle_status="blocked_unverified",
    )
    catalog = SourceCatalog(sources=[src_l1, src_l2, src_l3, src_retracted, src_unverified])
    ws.save_catalog(catalog)

    # 1. Valid L1 evidence anchored against real PDF
    ev_l1 = EvidenceUnit(
        evidence_id="ev-cohen-001",
        source_id="src-cohen-1960",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="quote",
        verbatim_quote="The coefficient kappa is the proportion of agreement beyond chance.",
        anchor=SourceSpan(parser_engine="pypdfium2", anchor_status="exact_match"),
        anchor_verified=True,
    )
    saved_l1 = add_evidence(ws, ev_l1, document=parsed_pdf)
    assert saved_l1.anchor_verified is True
    assert saved_l1.anchor.page_no == 1
    assert saved_l1.anchor.doc_sha256 == parsed_pdf.doc_sha256
    assert saved_l1.anchor.charspan is not None

    # 2. Fail-closed on L1 quote not present in local PDF
    ev_bad_quote = EvidenceUnit(
        evidence_id="ev-cohen-fake",
        source_id="src-cohen-1960",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="quote",
        verbatim_quote="This quote was hallucinated and does not exist in the PDF.",
        anchor=SourceSpan(parser_engine="pypdfium2", anchor_status="exact_match"),
        anchor_verified=True,
    )
    with pytest.raises(AnchorVerificationError) as exc_anchor:
        add_evidence(ws, ev_bad_quote, document=parsed_pdf)
    assert exc_anchor.value.exit_code == ExitCode.GATE_BLOCKED

    # 3. Fail-closed on missing source_id (orphan evidence)
    ev_orphan = EvidenceUnit(
        evidence_id="ev-orphan-001",
        source_id="src-does-not-exist",
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        kind="abstract_summary",
        verbatim_quote="Orphan quote.",
        anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
        anchor_verified=True,
    )
    with pytest.raises(OrphanReferenceError) as exc_orphan:
        add_evidence(ws, ev_orphan)
    assert exc_orphan.value.exit_code == ExitCode.GATE_BLOCKED

    # 4. Fail-closed on RETRACTED_BLOCKED and UNVERIFIED_BLOCKED sources
    for blocked_sid, ev_id in (
        ("src-retracted-2022", "ev-retracted-01"),
        ("src-unverified-2025", "ev-unverified-01"),
    ):
        ev_blocked = EvidenceUnit(
            evidence_id=ev_id,
            source_id=blocked_sid,
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            kind="finding",
            verbatim_quote="Should never be stored.",
            anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
            anchor_verified=True,
        )
        with pytest.raises(SourceBlockedError) as exc_blk:
            add_evidence(ws, ev_blocked)
        assert exc_blk.value.exit_code == ExitCode.GATE_BLOCKED

    # 5. L2 & L3 transparency enforcement
    ev_l2 = add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-demir-001",
            source_id="src-abstract-2024",
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            kind="abstract_summary",
            verbatim_quote="Bu özet yalnızca soyut düzeyde bulguları içerir.",
            anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
            anchor_verified=True,
        ),
    )
    assert ev_l2.structured_values["full_text_read"] is False

    with pytest.raises(TierTransparencyError):
        add_evidence(
            ws,
            EvidenceUnit(
                evidence_id="ev-demir-false",
                source_id="src-abstract-2024",
                evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
                kind="abstract_summary",
                verbatim_quote="False full_text_read claim.",
                structured_values={"full_text_read": True},
                anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
                anchor_verified=True,
            ),
        )

    ev_l3 = add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-yilmaz-001",
            source_id="src-book-2020",
            evidence_tier=EvidenceTier.L3_METADATA_CITED,
            kind="metadata_attestation",
            verbatim_quote="Cited printed textbook chapter verified manually.",
            anchor=SourceSpan(
                parser_engine="metadata_attestation", anchor_status="metadata_attested"
            ),
            anchor_verified=True,
        ),
    )
    assert ev_l3.structured_values["full_text_read"] is False
    assert ev_l3.structured_values["span_verified"] is False

    # 6. Claims: valid L1 claim, fail-closed orphan claim, fail-closed tier overclaim
    clm_ok = add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-kappa-001",
            statement=(
                "Cohen kappa quantifies inter-rater agreement beyond chance on nominal scales."
            ),
            modality="methodological",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-cohen-001", relation="supports")],
            entailment=ClaimEntailment(status=EntailmentStatus.SUPPORTED),
        ),
    )
    assert clm_ok.evidence_links[0].evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN

    # Zero orphan claims!
    with pytest.raises(OrphanReferenceError) as exc_orphan_clm:
        add_claim(
            ws,
            ClaimRecord(
                claim_id="clm-orphan-001",
                statement="This claim links to a nonexistent evidence identifier.",
                modality="descriptive",
                strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                evidence_links=[EvidenceLink(evidence_id="ev-missing-999", relation="supports")],
            ),
        )
    assert exc_orphan_clm.value.exit_code == ExitCode.GATE_BLOCKED

    # Tier overclaim: L1 claimed on L2-only evidence -> fail closed
    with pytest.raises(TierTransparencyError) as exc_over:
        add_claim(
            ws,
            ClaimRecord(
                claim_id="clm-overclaim-01",
                statement="Claim overstating abstract-only evidence as full-text grounded.",
                modality="descriptive",
                strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                evidence_links=[EvidenceLink(evidence_id="ev-demir-001", relation="supports")],
            ),
        )
    assert exc_over.value.exit_code == ExitCode.GATE_BLOCKED

    # Causal modality on L3-only evidence -> fail closed
    with pytest.raises(TierTransparencyError):
        add_claim(
            ws,
            ClaimRecord(
                claim_id="clm-l3-causal-01",
                statement="Causal claim inappropriately derived from metadata-only book citation.",
                modality="causal",
                strongest_evidence_tier=EvidenceTier.L3_METADATA_CITED,
                evidence_links=[EvidenceLink(evidence_id="ev-yilmaz-001", relation="supports")],
            ),
        )

    # Valid L2 claim added via CLI --stdin (with UTF-8 BOM simulation)
    l2_claim_payload = {
        "claim_id": "clm-demir-001",
        "statement": (
            "Özet düzeyindeki inceleme makine öğrenmesi yaklaşımlarını kategorize etmektedir."
        ),
        "modality": "descriptive",
        "strongest_evidence_tier": "L2_ABSTRACT_ONLY",
        "scope_caveats": ["Abstract-only source; full text not read."],
        "evidence_links": [{"evidence_id": "ev-demir-001", "relation": "supports"}],
    }
    raw_bom = b"\xef\xbb\xbf" + json.dumps(l2_claim_payload, ensure_ascii=False).encode("utf-8")

    class _FakeStdin:
        buffer = io.BytesIO(raw_bom)

    monkeypatch.setattr("sys.stdin", _FakeStdin())
    code, res = _run_cli_json(
        capsys, ["claim", "add", "--stdin", "--workspace", str(ws.root), "--json"]
    )
    assert code == int(ExitCode.OK)
    assert res["data"]["added_count"] == 1
    assert res["provenance_event_id"] is not None

    # CLI blocked exit code 4 on retracted source evidence add
    bad_ev_file = tmp_path / "bad_ev.json"
    write_json(
        bad_ev_file,
        {
            "evidence_id": "ev-cli-retracted",
            "source_id": "src-retracted-2022",
            "evidence_tier": "L2_ABSTRACT_ONLY",
            "kind": "finding",
            "verbatim_quote": "Blocked quote.",
            "anchor": {"parser_engine": "api_abstract", "anchor_status": "abstract_matched"},
            "anchor_verified": True,
        },
    )
    code, err_res = _run_cli_json(
        capsys,
        ["evidence", "add", "--input", str(bad_ev_file), "--workspace", str(ws.root), "--json"],
    )
    assert code == int(ExitCode.GATE_BLOCKED)
    assert err_res["ok"] is False
    assert err_res["errors"][0]["code"] == "SOURCE_RETRACTED_BLOCKED"

    # CLI evidence list, claim list --unverified
    code, ev_list = _run_cli_json(
        capsys, ["evidence", "list", "--workspace", str(ws.root), "--json"]
    )
    assert code == int(ExitCode.OK)
    assert ev_list["data"]["count"] == 3
    assert len(list_evidence(ws)) == 3

    code, clm_unv = _run_cli_json(
        capsys, ["claim", "list", "--unverified", "--workspace", str(ws.root), "--json"]
    )
    assert code == int(ExitCode.OK)
    assert clm_unv["data"]["count"] == 1
    assert clm_unv["data"]["claims"][0]["claim_id"] == "clm-demir-001"
    assert len(list_claims(ws)) == 2

    # Provenance events logged cleanly
    events = load_events(ws)
    assert any(e.activity_type == "evidence_extract" for e in events)
    assert any(e.activity_type == "claim_synthesize" for e in events)


# ---------------------------------------------------------------------------
# 3. Turkish İ/i/I/ı In-Memory Search (<5 ms for <500 sources)
# ---------------------------------------------------------------------------


def test_turkish_folding_search_accuracy_and_speed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert tokenize_tr("İstanbul'un Işığı İstatistiksel Çalışması") == [
        "istanbul",
        "un",
        "isigi",
        "istatistiksel",
        "calismasi",
    ]

    # Build 450 sources (<500) to benchmark <5 ms latency
    sources: list[SourceRecord] = [
        _make_source(
            "src-istanbul-2026",
            "Istanbul2026",
            "İstanbul'un Işığı ve İstatistiksel Sınıflandırma Çalışması",
            family="Işık",
            given="İbrahim",
            year=2026,
            doi="10.1000/istanbul.2026",
            abstract="Türkçe tıbbi metinlerde ıslak laboratuvar verisi ile çapraz doğrulama.",
        )
    ]
    for idx in range(449):
        sources.append(
            _make_source(
                f"src-bench-{idx:04d}",
                f"Bench{idx:04d}",
                f"Empirical Evaluation of Pipeline Module {idx} on Benchmark Corpus",
                family=f"Author{idx}",
                given="Test",
                year=2015 + (idx % 12),
                doi=f"10.1000/bench.{idx:04d}",
                abstract=(
                    f"Baseline quantitative comparison across cohort {idx} with accuracy 0.85."
                ),
            )
        )

    index = InMemorySearchIndex(sources=sources)
    assert index.document_count == 450

    # Verify Turkish İ/i/I/ı case/diacritic folding & agglutinative prefix matching
    for query in (
        "istanbul isik",
        "ISTANBUL İSTATİSTİK",
        "ışık siniflandirma calisma",
        "tıbbi islak dogrulama",
    ):
        t0 = time.perf_counter()
        hits = index.search(query, limit=5)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert hits, f"Expected hit for query {query!r}"
        assert hits[0].record_id == "src-istanbul-2026"
        assert elapsed_ms < 5.0, f"Search took {elapsed_ms:.2f} ms (expected < 5 ms)"

    # End-to-end CLI ri search & ri evidence query
    ws = Workspace.init_workspace(tmp_path / "search-ws", title="Arama Testi")
    ws.save_catalog(SourceCatalog(sources=sources[:10]))
    add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-istanbul-001",
            source_id="src-istanbul-2026",
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            kind="finding",
            verbatim_quote="İstanbul ışık yoğunluğu ölçümü %94 duyarlılık sağlamıştır.",
            anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
            anchor_verified=True,
        ),
    )

    code, s_res = _run_cli_json(
        capsys, ["search", "ISTANBUL ISIK", "--workspace", str(ws.root), "--json"]
    )
    assert code == int(ExitCode.OK)
    assert s_res["data"]["count"] >= 2
    assert s_res["telemetry"]["elapsed_ms"] < 50.0

    code, eq_res = _run_cli_json(
        capsys, ["evidence", "query", "duyarlilik isik", "--workspace", str(ws.root), "--json"]
    )
    assert code == int(ExitCode.OK)
    assert eq_res["data"]["hits"][0]["record_id"] == "ev-istanbul-001"


# ---------------------------------------------------------------------------
# 4. BibTeX / CSL / APA / TÜBİTAK Export & XLSX Matrix Export
# ---------------------------------------------------------------------------


def test_bib_csl_apa_tubitak_and_xlsx_matrix_export(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = Workspace.init_workspace(tmp_path / "exp-ws", title="Export Test Workspace")
    cfg = ws.load_config()
    cfg.institution_aliases = {"dsö": ["Dünya Sağlık Örgütü", "DSÖ"]}
    ws.save_config(cfg)

    src1 = _make_source(
        "src-cohen-1960",
        "Cohen1960",
        "A Coefficient of Agreement for Nominal Scales",
        family="Cohen",
        given="Jacob",
        year=1960,
        doi="10.1177/001316446002000104",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
    )
    src2 = _make_source(
        "src-who-2018",
        "WHO2018",
        "Global Health Guidelines & Standards 100%",
        literal="Dünya Sağlık Örgütü",
        year=2018,
        doi=None,
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
        csl_type="report",
        container_title="World Health Organization",
    )
    src_blocked = _make_source(
        "src-ret-2021",
        "Retracted2021",
        "Should Be Excluded From BibTeX",
        family="Skip",
        given="Me",
        year=2021,
        doi="10.1000/skip.2021",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        verification_status=VerificationStatus.RETRACTED_BLOCKED,
        retraction_status="retracted",
        lifecycle_status="blocked_retracted",
    )
    catalog = SourceCatalog(sources=[src1, src2, src_blocked])
    ws.save_catalog(catalog)

    add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-cohen-m01",
            source_id="src-cohen-1960",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote="Kappa accounts for chance agreement.",
            anchor=SourceSpan(
                parser_engine="pypdfium2", page_no=1, charspan=(0, 36), anchor_status="exact_match"
            ),
            anchor_verified=True,
        ),
    )
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-cohen-m01",
            statement="Chance-corrected agreement is measured by Cohen kappa.",
            modality="methodological",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-cohen-m01", relation="supports")],
        ),
    )

    # BibTeX skips blocked by default and escapes & / %
    bib_text = export_bibtex(catalog)
    assert "@article{Cohen1960," in bib_text
    assert r"Global Health Guidelines \& Standards 100\%" in bib_text
    assert "Retracted2021" not in bib_text

    # CSL-JSON export
    csl_items = export_csl_json(catalog)
    assert len(csl_items) == 2
    assert any(
        item["id"] == "Cohen1960" and item["DOI"] == "10.1177/001316446002000104"
        for item in csl_items
    )

    # TÜBİTAK & APA formatting
    tub_line = format_entry_tubitak(src1)
    assert "Cohen, J. 1960." in tub_line
    assert "“A Coefficient of Agreement for Nominal Scales”" in tub_line
    assert "20 (1), 37–46." in tub_line
    assert "https://doi.org/10.1177/001316446002000104" in tub_line

    apa_tr = format_entry_apa(src1, locale="tr")
    assert "Cohen, J. (1960)." in apa_tr
    assert "20(1), 37–46." in apa_tr

    # Citation checker with institution_aliases
    prose = (
        "Cohen'in (1960) katsayısı ve Dünya Sağlık Örgütü (2018) rehberi kullanılmıştır. "
        "Ayrıca UnknownAuthor (2023) ve Skip (2021) eklendi."
    )
    chk = check_citations(prose, catalog, institution_aliases=cfg.institution_aliases)
    assert chk["ok"] is False
    assert "src-cohen-1960" in chk["matched_sources"]
    assert "src-who-2018" in chk["matched_sources"]
    assert any(
        u["author"] == "unknownauthor" and u["year"] == "2023"
        for u in chk["uncataloged_citations"]
    )
    assert any(b["source_id"] == "src-ret-2021" for b in chk["blocked_citations"])

    # CLI ri export bib & ri export csl
    code, bib_res = _run_cli_json(
        capsys, ["export", "bib", "--workspace", str(ws.root), "--json"]
    )
    assert code == int(ExitCode.OK)
    assert bib_res["data"]["entries_count"] == 2
    assert ws.library_bib_path.is_file()

    code, csl_res = _run_cli_json(
        capsys, ["export", "csl", "--workspace", str(ws.root), "--json"]
    )
    assert code == int(ExitCode.OK)
    assert csl_res["data"]["entries_count"] == 2

    # One-way derived Excel matrix export via CLI & direct API
    xlsx_out = tmp_path / "matrix.xlsx"
    code, tbl_res = _run_cli_json(
        capsys,
        [
            "export",
            "table",
            "--format",
            "xlsx",
            "--out",
            str(xlsx_out),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert tbl_res["data"]["one_way_derived"] is True
    assert xlsx_out.is_file()

    wb = load_workbook(xlsx_out)
    assert wb.sheetnames == ["Literature Matrix", "Evidence Units", "Metadata"]
    mat_ws = wb["Literature Matrix"]
    assert mat_ws.max_row == 4  # header + 3 catalog rows
    meta_text = "\n".join(
        str(cell.value or "") for row in wb["Metadata"].iter_rows() for cell in row
    )
    assert "ONE-WAY DERIVED EXPORT" in meta_text
    wb.close()

    direct_info = export_workspace_matrix_xlsx(ws)
    assert Path(direct_info["output_path"]).is_file()


# ---------------------------------------------------------------------------
# 5. OOXML DOCX Engine, Markdown->DOCX, PDF Render/Check, Stats & Figstyle
# ---------------------------------------------------------------------------


def test_docx_writer_instance_counters_neutral_styles_and_md_to_docx(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Instance-scoped SEQ counters: doc A does NOT leak into doc B!
    doc_a = Document()
    ensure_styles(doc_a)
    doc_a.add_paragraph()
    w_a = SectionWriter(doc_a, doc_a.paragraphs[-1]._p)
    w_a.table([{"Metric": "Kappa", "Value": 0.81}], "First Table")
    w_a.table([{"Metric": "F1", "Value": 0.92}], "Second Table")
    assert w_a.counters["Tablo"] == 2

    doc_b = Document()
    ensure_styles(doc_b)
    doc_b.add_paragraph()
    w_b = SectionWriter(doc_b, doc_b.paragraphs[-1]._p)
    w_b.table([{"Metric": "Precision", "Value": 0.95}], "Fresh Doc Table")
    assert w_b.counters["Tablo"] == 1  # Zero global leak!

    style_names = {s.name for s in doc_a.styles}
    assert {STYLE_BODY, STYLE_CAPTION, STYLE_REFERENCE, STYLE_NOTE}.issubset(style_names)
    assert not any(name.startswith("KL ") for name in style_names)

    # Full Markdown -> DOCX with figure, table, TOC, note, institution_aliases, [[KAYNAKCA]]
    ws = Workspace.init_workspace(tmp_path / "docx-ws", title="DOCX Build Workspace")
    cfg = ws.load_config()
    cfg.institution_aliases = {"dsö": ["Dünya Sağlık Örgütü", "DSÖ"]}
    ws.save_config(cfg)
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source(
                    "src-who-2018",
                    "WHO2018",
                    "Sağlık Veri Rehberi",
                    literal="Dünya Sağlık Örgütü",
                    year=2018,
                    doi=None,
                    csl_type="report",
                    container_title="DSÖ",
                )
            ]
        )
    )

    # Create a quick figure PNG via figstyle (synthetic=True) to embed in Markdown
    apply_figstyle()
    fig, ax = plt.subplots(figsize=(5, 3))
    ax.bar(["A", "B"], [0.75, 0.88])
    turkish_decimal(ax, axis="y", decimals=2)
    fig_dir = tmp_path / "figs"
    fig_meta = save_figure(
        fig,
        "demo_synth",
        [{"group": "A", "score": 0.75}, {"group": "B", "score": 0.88}],
        caption="Sentetik ön test grafiği",
        script="test_ingest_knowledge.py",
        synthetic=True,
        output_dir=fig_dir,
    )
    assert fig_meta["synthetic_data"] is True
    assert fig_meta["watermark_applied"] is True
    assert fig_meta["data_origin"] == "synthetic_demo"
    for fname in ("demo_synth.png", "demo_synth.svg", "demo_synth.csv", "demo_synth.json"):
        assert (fig_dir / fname).is_file()
    svg_text = (fig_dir / "demo_synth.svg").read_text(encoding="utf-8")
    assert "SENTET" in svg_text or DEFAULT_SYNTHETIC_WATERMARK in svg_text

    # Non-synthetic figure has NO watermark
    fig2, ax2 = plt.subplots(figsize=(5, 3))
    ax2.plot([1, 2], [0.5, 0.9])
    real_meta = save_figure(
        fig2,
        "demo_real",
        (["x", "y"], [[1, 0.5], [2, 0.9]]),
        caption="Gerçek ölçüm grafiği",
        script="test_ingest_knowledge.py",
        synthetic=False,
        output_dir=fig_dir,
    )
    assert real_meta["synthetic_data"] is False
    assert real_meta["watermark_applied"] is False
    assert real_meta["data_origin"] == "real_measured"

    md_file = tmp_path / "proposal.md"
    rel_png = Path("figs/demo_synth.png").as_posix()
    write_text_utf8(
        md_file,
        f"""---
title: Akademik Rapor Örneği
subtitle: Deterministik Kanıt Zinciri
meta: **Yürütücü:** Test Araştırmacı
---
[[TOC]]
[[PAGEBREAK]]
# 1. Giriş

Bu çalışma Dünya Sağlık Örgütü (2018) rehberini **doğrudan** esas alır ve *tutarlı* ölçüm üretir.

> Not: Tüm sayısal bulgular doğrulanmış kanıt kayıtlarından türetilir.

Tablo: Özet ölçütler
| Ölçüt | Değer |
| --- | ---: |
| Kappa | 0,81 |
| F1 | 0,90 |

![Sentetik test şekli]({rel_png}){{width=12}}

- Birinci madde
1. Numaralı adım

## Kaynakça
[[KAYNAKCA]]
""",
    )

    out_docx = tmp_path / "proposal.docx"
    code, res = _run_cli_json(
        capsys,
        [
            "export",
            "docx",
            str(md_file),
            str(out_docx),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert res["data"]["tables_count"] == 1
    assert res["data"]["figures_count"] == 1
    assert res["data"]["references_count"] == 1
    assert out_docx.is_file()

    # Inspect raw OOXML XML inside DOCX: zero KL styles, RI styles present, SEQ fields present
    with zipfile.ZipFile(out_docx) as zf:
        styles_xml = zf.read("word/styles.xml").decode("utf-8")
        doc_xml = zf.read("word/document.xml").decode("utf-8")
    assert "KL Body" not in styles_xml
    assert "KL Caption" not in styles_xml
    assert "KL Reference" not in styles_xml
    assert "RI Body" in styles_xml
    assert "RI Caption" in styles_xml
    assert "RI Reference" in styles_xml
    assert "SEQ Tablo" in doc_xml
    assert "SEQ Şekil" in doc_xml
    assert "Sağlık Veri Rehberi" in doc_xml

    # Also test direct build_docx API outside workspace
    standalone_out = tmp_path / "standalone.docx"
    standalone = build_docx(md_file, standalone_out, locale="en")
    assert standalone["output_docx"] == str(standalone_out.resolve())


def test_pdf_script_crlf_pdf_render_mock_and_pdf_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Verify bundled docx_to_pdf.ps1 is pure CRLF UTF-8 no BOM
    ps1 = word_script_path()
    assert ps1.is_file()
    raw = ps1.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in raw
    assert b"\n" not in raw.replace(b"\r\n", b"")

    # Mocked LibreOffice fallback render test (fast, deterministic, zero Word COM launch)
    fake_docx = tmp_path / "sample.docx"
    Document().save(str(fake_docx))
    sample_pdf = _make_sample_pdf(
        tmp_path / "rendered_source.pdf",
        [["1. Giriş", "Bu sayfa A4 düzeninde yeterli mürekkep yoğunluğuna sahip örnek metindir."]],
        a4=True,
    )

    class _FakeCompleted:
        returncode = 0
        stdout = "converted"
        stderr = ""

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _FakeCompleted:
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        (outdir / f"{fake_docx.stem}.pdf").write_bytes(sample_pdf.read_bytes())
        return _FakeCompleted()

    monkeypatch.setattr("research_intel.export.pdf_render.find_powershell", lambda: None)
    monkeypatch.setattr("research_intel.export.pdf_render.find_soffice", lambda: "soffice")
    monkeypatch.setattr("research_intel.export.pdf_render.subprocess.run", _fake_run)

    target_pdf = tmp_path / "custom_out.pdf"
    res = render_docx_to_pdf(fake_docx, target_pdf)
    assert res.engine == "libreoffice"
    assert res.pdf_path == target_pdf.resolve()
    assert res.page_count == 1
    assert res.pdfa_guaranteed is False

    # CLI ri export pdf
    cli_pdf = tmp_path / "cli_out.pdf"
    code, payload = _run_cli_json(
        capsys, ["export", "pdf", str(fake_docx), str(cli_pdf), "--json"]
    )
    assert code == int(ExitCode.OK)
    assert payload["data"]["engine"] == "libreoffice"
    assert payload["data"]["page_count"] == 1

    # pdf_check on A4 PDF vs non-A4 blank PDF
    chk_ok = check_pdf(sample_pdf, render_pages=True, outdir=tmp_path / "pages_ok")
    assert chk_ok["page_count"] == 1
    assert (tmp_path / "pages_ok" / "page-01.png").is_file()

    blank_non_a4 = _make_sample_pdf(tmp_path / "bad.pdf", [[]], a4=False)
    chk_bad = check_pdf(blank_non_a4, render_pages=False)
    assert chk_bad["ok"] is False
    assert any("non-A4" in p for p in chk_bad["problems"])
    assert any("blank" in p for p in chk_bad["problems"])


def test_stats_pure_scipy_numerical_accuracy() -> None:
    # Wilson CI (exact analytical benchmark for 50/100 at 95%)
    prop = wilson_ci(50, 100, confidence=0.95)
    assert math.isclose(prop.estimate, 0.5, rel_tol=1e-9)
    assert math.isclose(prop.low, 0.4038315, abs_tol=1e-5)
    assert math.isclose(prop.high, 0.5961685, abs_tol=1e-5)
    assert wilson_ci(0, 20).low == 0.0
    assert wilson_ci(20, 20).high == 1.0

    # Worst-case margin at n=100 is ~0.098
    assert math.isclose(worst_case_margin(100), 0.097998, abs_tol=1e-4)

    # Holm-Bonferroni step-down
    h = holm([0.001, 0.04, 0.03, 0.50], alpha=0.05)
    assert [row["reject"] for row in h] == [True, False, False, False]
    assert math.isclose(h[0]["p_holm"], 0.004, abs_tol=1e-9)
    assert math.isclose(h[2]["p_holm"], 0.09, abs_tol=1e-9)
    assert math.isclose(h[1]["p_holm"], 0.09, abs_tol=1e-9)  # monotonicity enforced

    # McNemar exact (<25 discordant) and asymptotic (>=25 discordant)
    mc_exact = mcnemar_test(40, 12, 2, 46)
    assert mc_exact["exact"] is True
    assert mc_exact["p"] < 0.02

    mc_asymp = mcnemar_test(50, 30, 10, 50)
    assert mc_asymp["exact"] is False
    assert math.isclose(mc_asymp["statistic"], (19.0**2) / 40.0, rel_tol=1e-9)
    assert mc_asymp["p"] < 0.01

    # Cohen's kappa (perfect and partial agreement)
    perfect = cohen_kappa(["a", "b", "c", "a"], ["a", "b", "c", "a"])
    assert math.isclose(perfect["kappa"], 1.0, abs_tol=1e-9)
    assert perfect["kappa_ci95"] == (1.0, 1.0)

    partial = cohen_kappa(
        ["yes", "yes", "yes", "yes", "no", "no", "no", "no", "yes", "no"],
        ["yes", "yes", "yes", "no", "no", "no", "no", "yes", "yes", "no"],
    )
    assert math.isclose(partial["raw_agreement"], 0.8, abs_tol=1e-9)
    assert math.isclose(partial["kappa"], 0.6, abs_tol=1e-9)
    assert partial["kappa_ci95"][0] < partial["kappa"] < partial["kappa_ci95"][1]

    # Precision / Recall / F1
    metrics = prf1(tp=45, fp=5, fn=10)
    assert math.isclose(metrics["precision"], 0.9, rel_tol=1e-9)
    assert math.isclose(metrics["recall"], 45 / 55, rel_tol=1e-9)
    assert "precision_ci95" in metrics and "recall_ci95" in metrics

    # Association test: chi2 vs sparse 2x2 Fisher exact
    dense = association_test([[30, 10], [10, 30]])
    assert dense["method"] == "chi2"
    assert dense["sparse"] is False
    assert dense["p"] < 0.001

    sparse = association_test([[1, 8], [7, 1]])
    assert sparse["method"] == "fisher_exact"
    assert sparse["sparse"] is True
    assert sparse["p"] < 0.02


# ---------------------------------------------------------------------------
# 6. CLI `ri export ai-disclosure` (all 4 formats) & `ri export prov-jsonld`
# ---------------------------------------------------------------------------


def test_cli_export_ai_disclosure_all_four_formats_and_prov_jsonld(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "prov-cli-ws",
        pack_id="tubitak-2209a",
        locale="tr",
        title="ÜYZ ve Köken Dışa Aktarım Testi",
    )
    record_event(
        ws,
        activity_type="source_verify",
        tool_name="ri verify catalog",
        used_entity_ids=["src-cohen-1960"],
        generated_entity_ids=["src-cohen-1960"],
        llm_involved=False,
        disclosure_category="none",
        human_verified=True,
        summary_note="Verified catalog entries deterministically.",
    )
    record_event(
        ws,
        activity_type="language_edit",
        tool_name="host-agent",
        agent_kind="llm_model",
        agent_id="claude-editor",
        host_platform="claude_code",
        model_id="claude-sonnet-4-6",
        used_entity_ids=["ev-cohen-001"],
        generated_entity_ids=["art-draft-01"],
        was_derived_from=["ev-cohen-001"],
        llm_involved=True,
        disclosure_category="language_editing",
        human_verified=True,
        summary_note="Academic proofreading verified by lead researcher.",
    )

    expected_markers = {
        "tubitak-uyz": "TÜBİTAK",
        "ieee": "IEEE",
        "elsevier": "Declaration of Generative AI",
        "generic": "Yapay Zekâ Kullanım Şeffaflık Özeti",
    }
    for fmt, marker in expected_markers.items():
        out_md = tmp_path / f"disclosure-{fmt}.md"
        code, res = _run_cli_json(
            capsys,
            [
                "export",
                "ai-disclosure",
                "--format",
                fmt,
                "--out",
                str(out_md),
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert code == int(ExitCode.OK)
        assert res["ok"] is True
        assert res["data"]["format"] == fmt
        assert marker in res["data"]["content"]
        assert "claude-sonnet-4-6" in res["data"]["content"]
        assert out_md.is_file()
        assert marker in out_md.read_text(encoding="utf-8")

    # PROV-O JSON-LD export
    prov_out = tmp_path / "provenance.jsonld"
    code, prov_res = _run_cli_json(
        capsys,
        [
            "export",
            "prov-jsonld",
            "--out",
            str(prov_out),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert prov_res["ok"] is True
    assert prov_res["data"]["node_count"] >= 4
    assert prov_res["data"]["jsonld"]["@context"]["prov"] == "http://www.w3.org/ns/prov#"
    assert prov_out.is_file()
    disk_jsonld = json.loads(prov_out.read_text(encoding="utf-8"))
    assert "@graph" in disk_jsonld


def test_ingest_pdf_and_jats_tier_promotion_and_blocked_fail_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = Workspace.init_workspace(tmp_path / "promo-ws", title="Tier Promotion Guard")

    src_l2_pdf = _make_source(
        "src-l2-pdf-2025",
        "Demir2025",
        "Verified L2 Source For PDF Full-Text Upgrade",
        family="Demir",
        given="Elif",
        year=2025,
        doi="10.1000/demir.2025",
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
        verification_status=VerificationStatus.VERIFIED,
        lifecycle_status="verified",
    )
    src_l2_jats = _make_source(
        "src-l2-jats-2025",
        "Kaya2025",
        "Verified L2 Source For JATS Full-Text Upgrade",
        family="Kaya",
        given="Can",
        year=2025,
        doi="10.1000/kaya.2025",
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
        verification_status=VerificationStatus.PARTIAL,
        lifecycle_status="verified",
    )
    src_retracted = _make_source(
        "src-ret-2024",
        "Retracted2024",
        "Retracted Source Must Never Promote",
        family="Bad",
        given="Paper",
        year=2024,
        doi="10.1000/ret.2024",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        verification_status=VerificationStatus.RETRACTED_BLOCKED,
        retraction_status="retracted",
        lifecycle_status="blocked_retracted",
    )
    src_unverified = _make_source(
        "src-unv-2024",
        "Unverified2024",
        "Unverified Source Must Never Promote",
        family="Ghost",
        given="Paper",
        year=2024,
        doi="10.1000/unv.2024",
        tier=EvidenceTier.UNVERIFIED_BLOCKED,
        verification_status=VerificationStatus.NOT_FOUND,
        lifecycle_status="blocked_unverified",
    )
    ws.save_catalog(
        SourceCatalog(sources=[src_l2_pdf, src_l2_jats, src_retracted, src_unverified])
    )

    pdf_file = _make_sample_pdf(
        ws.pdfs_dir / "fulltext.pdf",
        [
            [
                "1. Introduction",
                "Verified full-text paragraph demonstrating reproducible span anchoring.",
            ]
        ],
    )
    jats_file = ws.sources_dir / "article.xml"
    write_text_utf8(jats_file, SAMPLE_JATS_XML)

    # 1. Verified L2_ABSTRACT_ONLY -> promoted to L1_FULLTEXT_SPAN + full_text_parsed on PDF ingest
    code, res = _run_cli_json(
        capsys,
        [
            "ingest",
            "pdf",
            str(pdf_file),
            "--source-id",
            "src-l2-pdf-2025",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert res["data"]["tier_promoted_to_l1"] is True
    updated = ws.load_catalog().get_by_id("src-l2-pdf-2025")
    assert updated is not None
    assert updated.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN
    assert updated.lifecycle_status == "full_text_parsed"

    # 2. Verified L2_ABSTRACT_ONLY -> promoted to L1_FULLTEXT_SPAN + full_text_parsed on JATS ingest
    code, res = _run_cli_json(
        capsys,
        [
            "ingest",
            "jats",
            str(jats_file),
            "--source-id",
            "src-l2-jats-2025",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert res["data"]["tier_promoted_to_l1"] is True
    updated_jats = ws.load_catalog().get_by_id("src-l2-jats-2025")
    assert updated_jats is not None
    assert updated_jats.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN
    assert updated_jats.lifecycle_status == "full_text_parsed"

    # 3. RETRACTED_BLOCKED and UNVERIFIED_BLOCKED are NEVER promoted on PDF or JATS ingest
    for subcmd, path, sid, expected_tier, expected_lc in (
        (
            "pdf",
            pdf_file,
            "src-ret-2024",
            EvidenceTier.RETRACTED_BLOCKED,
            "blocked_retracted",
        ),
        (
            "jats",
            jats_file,
            "src-ret-2024",
            EvidenceTier.RETRACTED_BLOCKED,
            "blocked_retracted",
        ),
        (
            "pdf",
            pdf_file,
            "src-unv-2024",
            EvidenceTier.UNVERIFIED_BLOCKED,
            "blocked_unverified",
        ),
        (
            "jats",
            jats_file,
            "src-unv-2024",
            EvidenceTier.UNVERIFIED_BLOCKED,
            "blocked_unverified",
        ),
    ):
        code, res = _run_cli_json(
            capsys,
            [
                "ingest",
                subcmd,
                str(path),
                "--source-id",
                sid,
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert code == int(ExitCode.OK)
        assert res["data"]["tier_promoted_to_l1"] is False
        rec = ws.load_catalog().get_by_id(sid)
        assert rec is not None
        assert rec.evidence_tier == expected_tier
        assert rec.lifecycle_status == expected_lc

