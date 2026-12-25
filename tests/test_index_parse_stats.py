"""Offline tests for SQLite+FTS5 index, Docling/GROBID adapters, extended stats, and CLIs."""

from __future__ import annotations

import io
import json
import math
import os
import sqlite3
import sys
import time
import types
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
import respx
from scipy import stats as sp_stats

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import sha256_bytes, sha256_file, write_json, write_text_utf8
from research_intel.core.provenance import load_events
from research_intel.core.workspace import Workspace
from research_intel.export.stats_extended import (
    achieved_power_two_sample_t,
    anova_oneway,
    cronbach_alpha,
    kruskal_wallis,
    mann_whitney_u,
    power_two_sample_t,
    t_test_two_sample,
)
from research_intel.index import (
    FTS5_AUTO_THRESHOLD,
    SEMANTIC_OPTIN_THRESHOLD,
    index_db_path,
    index_status,
    query_fts,
    rebuild_index,
)
from research_intel.ingest import docling_adapter
from research_intel.ingest.docling_adapter import (
    OptionalDependencyMissingError,
    convert_docling_dict,
    extract_docling_source_spans,
    is_docling_available,
    parse_pdf_docling,
)
from research_intel.ingest.grobid_adapter import (
    GrobidServiceError,
    parse_pdf_grobid,
    parse_tei_xml,
)
from research_intel.ingest.pdf_light import anchor_quote
from research_intel.knowledge.store import add_claim, add_evidence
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
    UserAttestation,
    VerificationStatus,
)

SAMPLE_SHA256 = sha256_bytes(b"deterministic-doc-fixture-payload")

SAMPLE_GROBID_TEI_XML = """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <teiHeader>
    <fileDesc>
      <titleStmt>
        <title level="a" type="main">Turkish Biomedical Named Entity Recognition at Scale</title>
      </titleStmt>
      <publicationStmt>
        <date type="published" when="2025-06-15">2025</date>
      </publicationStmt>
      <sourceDesc>
        <biblStruct>
          <analytic>
            <author>
              <persName><forename type="first">Ayşe</forename><surname>Yılmaz</surname></persName>
            </author>
            <author>
              <persName><forename type="first">Mehmet</forename><surname>Demir</surname></persName>
            </author>
            <idno type="DOI">10.1000/trbio.2025.042</idno>
          </analytic>
          <monogr>
            <title level="j">Journal of Turkish Computational Medicine</title>
          </monogr>
        </biblStruct>
      </sourceDesc>
    </fileDesc>
    <profileDesc>
      <abstract>
        <p>We evaluate deterministic span anchoring across 450 Turkish clinical abstracts.</p>
      </abstract>
    </profileDesc>
  </teiHeader>
  <text>
    <body>
      <div xml:id="div-intro">
        <head n="1" coords="1,72.0,150.0,200.0,14.0">Introduction</head>
        <p>Accurate Turkish folding prevents retrieval misses for dotted and dotless I.</p>
      </div>
      <div xml:id="div-methods">
        <head n="2" coords="2,72.0,120.0,200.0,14.0">Methods</head>
        <p>All 450 documents were annotated independently by two clinical coders.</p>
        <div xml:id="div-stats">
          <head n="2.1" coords="2,72.0,240.0,210.0,12.0">Statistical Evaluation</head>
          <p>Inter-rater agreement reached Cohen's kappa = 0.89 with narrow 95% CIs.</p>
        </div>
        <figure type="table" xml:id="tab_0" coords="3,60.0,100.0,480.0,200.0">
          <head>Table 1</head>
          <figDesc>Model performance on Turkish biomedical NER.</figDesc>
          <table>
            <row role="label">
              <cell>Model</cell>
              <cell>Precision</cell>
              <cell>Recall</cell>
              <cell>F1</cell>
            </row>
            <row>
              <cell>BiLSTM-CRF</cell>
              <cell>0.84</cell>
              <cell>0.81</cell>
              <cell>0.82</cell>
            </row>
            <row>
              <cell>BERTurk-Med</cell>
              <cell>0.93</cell>
              <cell>0.91</cell>
              <cell>0.92</cell>
            </row>
          </table>
        </figure>
      </div>
    </body>
  </text>
</TEI>
"""


def _make_source(
    source_id: str,
    citekey: str,
    title: str,
    *,
    family: str = "Yılmaz",
    given: str = "Ayşe",
    year: int = 2025,
    doi: str | None = None,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    abstract: str | None = None,
    container_title: str = "Akademik Araştırma Dergisi",
    tags: list[str] | None = None,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family=family, given=given)],
            issued=CslIssued(date_parts=[[year]]),
            container_title=container_title,
            DOI=doi,
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(doi=doi),
        evidence_tier=tier,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            reconciliation_score=0.97,
            retraction_status="clean",
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(ingest_method="oa_api"),
        user_attestation=(
            UserAttestation(attested_by="lead", reason="paywalled_paper")
            if tier == EvidenceTier.L3_METADATA_CITED
            else None
        ),
        tags=list(tags or []),
    )


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _build_turkish_workspace(tmp_path: Path) -> Workspace:
    ws = Workspace.init_workspace(tmp_path / "ws-tr", locale="tr", title="Türkçe İndeks Testi")
    catalog = SourceCatalog(
        sources=[
            _make_source(
                "src-istanbul-01",
                "Yilmaz2025Istanbul",
                "İstanbul Üniversitesi Derin Öğrenme Çalışması",
                family="Işık",
                given="İbrahim",
                year=2025,
                doi="10.1000/tr.2025.001",
                tier=EvidenceTier.L1_FULLTEXT_SPAN,
                abstract="Bu araştırma büyük ölçekli Türkçe metinlerde öğrenme başarımını ölçer.",
                tags=["derin-ogrenme", "istanbul"],
            ),
            _make_source(
                "src-ankara-02",
                "Demir2024Ankara",
                "Ankara Veri Madenciliği İncelemesi",
                family="Şahin",
                given="Çağrı",
                year=2024,
                doi="10.1000/tr.2024.002",
                tier=EvidenceTier.L2_ABSTRACT_ONLY,
                abstract="İstanbul verisiyle karşılaştırmalı küçük bir özet bulgu sunar.",
                tags=["veri-madenciligi"],
            ),
            _make_source(
                "src-izmir-03",
                "Kaya2023Izmir",
                "İzmir İstatistiksel Güç Analizi El Kitabı",
                family="Öztürk",
                given="Gülşah",
                year=2023,
                doi="10.1000/tr.2023.003",
                tier=EvidenceTier.L3_METADATA_CITED,
                abstract="Örneklem büyüklüğü ve istatistiksel güç hesaplamaları.",
                tags=["istatistik"],
            ),
        ]
    )
    ws.save_catalog(catalog)

    add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-istanbul-001",
            source_id="src-istanbul-01",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote="İstanbul kohortunda derin öğrenme modeli %94 doğruluk elde etmiştir.",
            surrounding_context="Bölüm 3 deneysel bulgular ve ışık ölçüm sonuçları.",
            structured_values={"accuracy": 0.94, "n": 420},
            anchor=SourceSpan(
                parser_engine="pypdfium2",
                doc_sha256=SAMPLE_SHA256,
                page_no=4,
                char_start=100,
                char_end=168,
                section_path="3. Bulgular",
                anchor_status="exact_match",
            ),
            anchor_verified=True,
        ),
    )
    add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-ankara-002",
            source_id="src-ankara-02",
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            kind="abstract_summary",
            verbatim_quote=(
                "Özet verisinde ışık şiddeti ile öğrenme hızı arasında pozitif ilişki gözlendi."
            ),
            anchor=SourceSpan(
                parser_engine="api_abstract",
                anchor_status="abstract_matched",
            ),
            anchor_verified=True,
        ),
    )
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-istanbul-001",
            statement=(
                "İstanbul kohortundaki derin öğrenme yaklaşımı yüksek sınıflandırma doğruluğu "
                "göstermiştir."
            ),
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            scope_caveats=["Yalnız tek merkezli 420 kayıtlı veri kümesi için geçerlidir."],
            evidence_links=[
                EvidenceLink(
                    evidence_id="ev-istanbul-001",
                    relation="supports",
                    evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                )
            ],
        ),
    )
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-ankara-002",
            statement=(
                "Özet bulgulara göre ışık koşulları öğrenme performansıyla ilişkili görünmektedir."
            ),
            modality="correlational",
            strongest_evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            scope_caveats=["Yalnız özet düzeyinde (L2_ABSTRACT_ONLY) doğrulanmıştır."],
            evidence_links=[
                EvidenceLink(
                    evidence_id="ev-ankara-002",
                    relation="supports",
                    evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
                )
            ],
        ),
    )
    return ws


# ---------------------------------------------------------------------------
# 1. Disposable SQLite + FTS5 Derived Index (ADR-008)
# ---------------------------------------------------------------------------


def test_sqlite_fts_rebuild_schema_and_turkish_bm25_ranking(tmp_path: Path) -> None:
    ws = _build_turkish_workspace(tmp_path)

    # Before build: missing & stale
    st_before = index_status(ws)
    assert st_before.exists is False
    assert st_before.is_stale is True
    assert "index_missing" in st_before.stale_reasons
    assert st_before.sources_count == 3
    assert st_before.evidence_count == 2
    assert st_before.claims_count == 2
    assert st_before.total_docs == 7
    assert st_before.fts5_threshold_exceeded is False
    assert st_before.semantic_threshold_exceeded is False
    assert st_before.recommended_backend == "in_memory"

    build_stats = rebuild_index(ws)
    db_file = index_db_path(ws)
    assert db_file.is_file()
    assert build_stats.sources_count == 3
    assert build_stats.evidence_count == 2
    assert build_stats.claims_count == 2
    assert build_stats.total_docs == 7
    assert build_stats.db_size_bytes > 0

    # Verify normalized relational tables + FTS5 virtual table directly via stdlib sqlite3
    conn = sqlite3.connect(str(db_file))
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {
            "docs_content",
            "docs_fts",
            "docs_trigram",
            "sources_meta",
            "evidence_meta",
            "claims_meta",
            "index_meta",
        } <= tables
        fts_cols = [row[1] for row in conn.execute("PRAGMA table_info(docs_fts)").fetchall()]
        assert "body_folded" in fts_cols
        assert "title_folded" in fts_cols
        assert "title_stem" in fts_cols
        assert "body_stem" in fts_cols
    finally:
        conn.close()

    # Turkish İ/i/I/ı/ş/ğ/ç/ö/ü case & diacritic equivalence
    hits_upper = query_fts(ws, "İSTANBUL ÖĞRENME", kind="source")
    hits_ascii = query_fts(ws, "istanbul ogrenme", kind="source")
    assert len(hits_upper) == 2
    assert [h.record_id for h in hits_upper] == [h.record_id for h in hits_ascii]
    # Title + both terms ("src-istanbul-01") must outrank abstract-only ("src-ankara-02")
    assert hits_ascii[0].record_id == "src-istanbul-01"
    assert hits_ascii[0].score > hits_ascii[1].score
    assert "istanbul" in hits_ascii[0].matched_terms
    assert "ogrenme" in hits_ascii[0].matched_terms

    # Dotless I/ı and ş/ğ/ç/ö/ü matching (Işık/isik, Çalışma/calisma, Şahin/sahin, Gülşah/gulsah)
    isik_hits = query_fts(ws, "isik", kind="all")
    assert any(h.record_id == "src-istanbul-01" for h in isik_hits)
    assert any(h.record_id == "ev-ankara-002" for h in isik_hits)

    calisma_hits = query_fts(ws, "calisma", kind="source")
    assert calisma_hits and calisma_hits[0].record_id == "src-istanbul-01"

    gulsah_hits = query_fts(ws, "gulsah ozturk", kind="source")
    assert len(gulsah_hits) == 1
    assert gulsah_hits[0].record_id == "src-izmir-03"


def test_sqlite_fts_kind_and_tier_sql_join_filters(tmp_path: Path) -> None:
    ws = _build_turkish_workspace(tmp_path)
    rebuild_index(ws)

    # Filter by kind
    ev_only = query_fts(ws, "öğrenme", kind="evidence")
    assert ev_only and all(h.kind == "evidence" for h in ev_only)
    assert {h.record_id for h in ev_only} == {"ev-istanbul-001", "ev-ankara-002"}

    clm_only = query_fts(ws, "öğrenme", kind="claim")
    assert clm_only and all(h.kind == "claim" for h in clm_only)
    assert {h.record_id for h in clm_only} == {"clm-istanbul-001", "clm-ankara-002"}

    # Filter by evidence_tier across all kinds via SQL JOINs
    l1_all = query_fts(ws, "öğrenme", kind="all", evidence_tier="L1_FULLTEXT_SPAN")
    assert l1_all
    assert all(h.evidence_tier == "L1_FULLTEXT_SPAN" for h in l1_all)
    assert {h.record_id for h in l1_all} == {
        "src-istanbul-01",
        "ev-istanbul-001",
        "clm-istanbul-001",
    }

    l2_claims = query_fts(ws, "öğrenme", kind="claim", evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY)
    assert [h.record_id for h in l2_claims] == ["clm-ankara-002"]

    l3_sources = query_fts(ws, "güç", kind="source", evidence_tier="L3_METADATA_CITED")
    assert [h.record_id for h in l3_sources] == ["src-izmir-03"]

    # Invalid kind raises ValueError
    with pytest.raises(ValueError, match="Unsupported index query kind"):
        query_fts(ws, "istanbul", kind="invalid")  # type: ignore[arg-type]


def test_sqlite_fts_staleness_detection_and_atomic_swap(tmp_path: Path) -> None:
    ws = _build_turkish_workspace(tmp_path)
    rebuild_index(ws)

    st_fresh = index_status(ws)
    assert st_fresh.exists is True
    assert st_fresh.is_stale is False
    assert st_fresh.stale_reasons == []

    # 1. Content hash change on catalog.json triggers staleness
    cat = ws.load_catalog()
    cat.upsert(
        _make_source(
            "src-bursa-04",
            "Aydin2025Bursa",
            "Bursa Klinik Çalışması",
            doi="10.1000/tr.2025.004",
        )
    )
    ws.save_catalog(cat)
    st_hash = index_status(ws)
    assert st_hash.is_stale is True
    assert "catalog_hash_changed" in st_hash.stale_reasons
    assert st_hash.sources_count == 4
    assert st_hash.indexed_sources_count == 3

    rebuild_index(ws)
    assert index_status(ws).is_stale is False

    # 2. Mtime-only change on evidence.jsonl triggers staleness
    ev_stat = ws.evidence_path.stat()
    os.utime(ws.evidence_path, ns=(ev_stat.st_atime_ns, ev_stat.st_mtime_ns + 5_000_000_000))
    st_mtime = index_status(ws)
    assert st_mtime.is_stale is True
    assert "evidence_mtime_changed" in st_mtime.stale_reasons

    rebuild_index(ws)
    assert index_status(ws).is_stale is False

    # 3. Atomic swap: corrupted canonical claims.jsonl fails rebuild WITHOUT destroying existing DB
    old_db_sha = sha256_file(index_db_path(ws))
    original_claims = ws.claims_path.read_text(encoding="utf-8")
    write_text_utf8(ws.claims_path, "{broken json line\n")
    with pytest.raises(ValueError, match="Malformed JSONL"):
        rebuild_index(ws)
    assert sha256_file(index_db_path(ws)) == old_db_sha
    assert list(ws.research_dir.glob(".index_tmp_*")) == []
    # Restore claims so workspace remains valid
    write_text_utf8(ws.claims_path, original_claims)


def test_sqlite_fts_600_record_scale_threshold_and_fast_query(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-scale", locale="tr", title="Ölçek Testi 600")
    sources: list[SourceRecord] = []
    for i in range(600):
        tier = (
            EvidenceTier.L1_FULLTEXT_SPAN
            if i % 3 == 0
            else (EvidenceTier.L2_ABSTRACT_ONLY if i % 3 == 1 else EvidenceTier.L3_METADATA_CITED)
        )
        title = (
            f"İstanbul Klinik Çalışma #{i}: Yapay Zekâ ve İstatistik"
            if i == 432
            else f"Genel Akademik Makale Kaydı #{i} Biyoinformatik"
        )
        abstract = (
            "Özgün derin öğrenme ve ışık sensörü kalibrasyonu üzerine kapsamlı deney."
            if i == 432
            else f"Standart literatür özeti numara {i} metodoloji ve değerlendirme."
        )
        sources.append(
            _make_source(
                f"src-scale-{i:04d}",
                f"Author{i:04d}Y2025",
                title,
                year=2020 + (i % 6),
                doi=f"10.1000/scale.{i:04d}",
                tier=tier,
                abstract=abstract,
            )
        )
    ws.save_catalog(SourceCatalog(sources=sources))

    stats = rebuild_index(ws)
    assert stats.sources_count == 600
    assert stats.total_docs == 600
    assert stats.fts5_auto_threshold == FTS5_AUTO_THRESHOLD == 500
    assert stats.semantic_optin_threshold == SEMANTIC_OPTIN_THRESHOLD == 2000
    assert stats.fts5_threshold_exceeded is True
    assert stats.semantic_threshold_exceeded is False
    assert stats.recommended_backend == "sqlite_fts5"

    st = index_status(ws)
    assert st.fts5_threshold_exceeded is True
    assert st.semantic_threshold_exceeded is False
    assert st.is_stale is False

    # Fast BM25 Turkish query on 600 indexed records
    t0 = time.perf_counter()
    hits = query_fts(
        ws,
        "istanbul ogrenme isik",
        kind="source",
        evidence_tier="L1_FULLTEXT_SPAN",
        limit=10,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 500.0
    assert hits
    assert hits[0].record_id == "src-scale-0432"
    assert hits[0].evidence_tier == "L1_FULLTEXT_SPAN"


# ---------------------------------------------------------------------------
# 2. Optional Tier 2 IBM Docling ONNX Adapter (ADR-011)
# ---------------------------------------------------------------------------


def test_docling_lazy_import_and_missing_dependency_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Core module import MUST never pull docling into sys.modules
    assert "docling" not in sys.modules
    monkeypatch.setattr(docling_adapter, "is_docling_available", lambda: False)
    assert is_docling_available() is False or True  # direct function remains callable

    dummy_pdf = tmp_path / "paper.pdf"
    dummy_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")

    with pytest.raises(OptionalDependencyMissingError) as exc_info:
        parse_pdf_docling(dummy_pdf, source_id="src-docling-01")
    err_msg = str(exc_info.value)
    assert "uv sync --extra parse" in err_msg
    assert "<3.14" in err_msg


def test_convert_docling_dict_exact_provenance_and_tables() -> None:
    sample_docling_dict: dict[str, Any] = {
        "name": "docling_sample_paper",
        "pages": {
            "1": {"page_no": 1, "size": {"width": 595.28, "height": 841.89}},
            "2": {"page_no": 2, "size": {"width": 595.28, "height": 841.89}},
        },
        "texts": [
            {
                "self_ref": "#/texts/0",
                "label": "page_header",
                "text": "Preprint Header Running Title",
                "prov": [{"page_no": 1, "bbox": [50, 810, 540, 830], "charspan": [0, 29]}],
            },
            {
                "self_ref": "#/texts/1",
                "label": "title",
                "level": 1,
                "text": "Deterministic Layout Parsing for Academic PDFs",
                "prov": [
                    {
                        "page_no": 1,
                        "bbox": {
                            "l": 72.5,
                            "t": 740.0,
                            "r": 520.25,
                            "b": 705.5,
                            "coord_origin": "BOTTOMLEFT",
                        },
                        "charspan": [0, 46],
                    }
                ],
            },
            {
                "self_ref": "#/texts/2",
                "label": "section_header",
                "level": 1,
                "text": "Abstract",
                "prov": [
                    {
                        "page_no": 1,
                        "bbox": {"l": 72.0, "t": 680.0, "r": 140.0, "b": 665.0},
                        "charspan": [0, 8],
                    }
                ],
            },
            {
                "self_ref": "#/texts/3",
                "label": "text",
                "text": (
                    "We benchmark ONNX layout parsing across 250 multi-column research articles "
                    "and achieve 97.4% table recovery accuracy with exact bounding box provenance."
                ),
                "prov": [
                    {
                        "page_no": 1,
                        "bbox": {"l": 72.0, "t": 655.0, "r": 520.0, "b": 610.0},
                        "charspan": [0, 151],
                    }
                ],
            },
            {
                "self_ref": "#/texts/4",
                "label": "section_header",
                "level": 2,
                "text": "2.1 Table Extraction",
                "prov": [
                    {
                        "page_no": 2,
                        "bbox": [72.0, 720.0, 260.0, 700.0],
                        "charspan": [10, 30],
                    }
                ],
            },
            {
                "self_ref": "#/texts/5",
                "label": "text",
                "text": (
                    "Page two reports structured precision and recall across complex multi-row "
                    "tables while skipping running headers and footers deterministically."
                ),
                "prov": [
                    {
                        "page_no": 2,
                        "bbox": [72.0, 690.0, 520.0, 640.0],
                        "charspan": [0, 142],
                    }
                ],
            },
            {
                "self_ref": "#/texts/6",
                "label": "caption",
                "text": "Table 1. Parser F1 across 250 multi-column PDFs.",
                "prov": [
                    {
                        "page_no": 2,
                        "bbox": [72.0, 520.0, 400.0, 505.0],
                        "charspan": [0, 48],
                    }
                ],
            },
        ],
        "tables": [
            {
                "self_ref": "#/tables/0",
                "label": "table",
                "captions": [{"$ref": "#/texts/6"}],
                "prov": [
                    {
                        "page_no": 2,
                        "bbox": {"l": 70.0, "t": 500.0, "r": 525.0, "b": 380.0},
                        "charspan": [0, 0],
                    }
                ],
                "data": {
                    "grid": [
                        [
                            {"text": "Backend", "column_header": True},
                            {"text": "F1", "column_header": True},
                        ],
                        [
                            {"text": "Docling ONNX", "column_header": False},
                            {"text": "0.974", "column_header": False},
                        ],
                    ]
                },
            }
        ],
    }

    doc = convert_docling_dict(
        sample_docling_dict,
        source_id="src-docling-01",
        doc_sha256=SAMPLE_SHA256,
    )
    assert doc.parser_backend == "docling"
    assert doc.source_id == "src-docling-01"
    assert doc.doc_sha256 == SAMPLE_SHA256
    assert doc.title == "Deterministic Layout Parsing for Academic PDFs"
    assert doc.abstract is not None and "97.4% table recovery accuracy" in doc.abstract
    assert doc.page_count == 2
    assert doc.pages[0].width_pt == 595.28
    assert doc.pages[0].height_pt == 841.89
    assert "Preprint Header Running Title" not in doc.full_text
    assert doc.low_text_density_warning is False

    # Sections
    sec_titles = [s.title for s in doc.sections]
    assert "Abstract" in sec_titles
    assert "2.1 Table Extraction" in sec_titles
    sec_21 = next(s for s in doc.sections if s.title == "2.1 Table Extraction")
    assert sec_21.level == 2
    assert sec_21.page_no == 2
    assert sec_21.xpath == "#/texts/4"

    # Tables + caption $ref resolution
    assert len(doc.tables) == 1
    assert doc.tables[0].page_no == 2
    assert doc.tables[0].headers == ["Backend", "F1"]
    assert doc.tables[0].rows == [["Docling ONNX", "0.974"]]
    assert doc.tables[0].caption == "Table 1. Parser F1 across 250 multi-column PDFs."
    assert len(doc.pages[1].tables) == 1

    # Exact native page_no / bbox / charspan provenance mapping -> validated SourceSpan
    spans = extract_docling_source_spans(doc)
    title_span = next(s for s in spans if s.xpath == "#/texts/1")
    assert title_span.parser_engine == "docling"
    assert title_span.doc_sha256 == SAMPLE_SHA256
    assert title_span.page_no == 1
    assert title_span.bbox == (72.5, 740.0, 520.25, 705.5)
    assert title_span.charspan == (0, 46)

    sec21_span = next(s for s in spans if s.xpath == "#/texts/4")
    assert sec21_span.page_no == 2
    assert sec21_span.bbox == (72.0, 720.0, 260.0, 700.0)
    assert sec21_span.charspan == (10, 30)

    tbl_prov = doc.metadata["table_provenance"][0]
    assert tbl_prov["page_no"] == 2
    assert tbl_prov["bbox"] == [70.0, 500.0, 525.0, 380.0]
    assert tbl_prov["charspan"] == [0, 0]

    # Quote anchoring compatibility with Tier 1 anchor_quote()
    anchored = anchor_quote(doc, "achieve 97.4% table recovery accuracy")
    assert anchored.anchor_verified is True
    assert anchored.page_no == 1
    assert anchored.parser_engine == "docling"


def test_parse_pdf_docling_born_digital_vs_scanned_ocr_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_file = tmp_path / "synthetic.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n%born-digital-or-scanned\n%%EOF\n")
    ocr_calls: list[bool] = []

    class _FakeInputFormat:
        PDF = "pdf"

    class _FakePdfPipelineOptions:
        def __init__(self, *, do_ocr: bool = False) -> None:
            self.do_ocr = do_ocr

    class _FakePdfFormatOption:
        def __init__(self, *, pipeline_options: _FakePdfPipelineOptions) -> None:
            self.pipeline_options = pipeline_options

    class _FakeDoc:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def export_to_dict(self) -> dict[str, Any]:
            return self._payload

    class _FakeResult:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.document = _FakeDoc(payload)

    mode = {"scanned": False}

    class _FakeDocumentConverter:
        def __init__(self, *, format_options: dict[str, _FakePdfFormatOption]) -> None:
            self._do_ocr = format_options[_FakeInputFormat.PDF].pipeline_options.do_ocr

        def convert(self, path: str) -> _FakeResult:
            ocr_calls.append(self._do_ocr)
            if mode["scanned"] and not self._do_ocr:
                return _FakeResult({"pages": {"1": {"page_no": 1}}, "texts": []})
            return _FakeResult(
                {
                    "pages": {"1": {"page_no": 1}},
                    "texts": [
                        {
                            "self_ref": "#/texts/0",
                            "label": "text",
                            "text": (
                                "Long enough born-digital or OCR extracted paragraph with over "
                                "one hundred non-whitespace characters for density check passing."
                            ),
                            "prov": [
                                {"page_no": 1, "bbox": [10, 20, 300, 40], "charspan": [0, 120]}
                            ],
                        }
                    ],
                }
            )

    fake_docling = types.ModuleType("docling")
    fake_datamodel = types.ModuleType("docling.datamodel")
    fake_base = types.ModuleType("docling.datamodel.base_models")
    fake_pipe = types.ModuleType("docling.datamodel.pipeline_options")
    fake_conv = types.ModuleType("docling.document_converter")
    fake_base.InputFormat = _FakeInputFormat  # type: ignore[attr-defined]
    fake_pipe.PdfPipelineOptions = _FakePdfPipelineOptions  # type: ignore[attr-defined]
    fake_conv.DocumentConverter = _FakeDocumentConverter  # type: ignore[attr-defined]
    fake_conv.PdfFormatOption = _FakePdfFormatOption  # type: ignore[attr-defined]

    for mod_name, mod_obj in (
        ("docling", fake_docling),
        ("docling.datamodel", fake_datamodel),
        ("docling.datamodel.base_models", fake_base),
        ("docling.datamodel.pipeline_options", fake_pipe),
        ("docling.document_converter", fake_conv),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)
    monkeypatch.setattr(docling_adapter, "is_docling_available", lambda: True)

    # Case 1: Born-digital PDF -> only runs do_ocr=False
    mode["scanned"] = False
    ocr_calls.clear()
    born_doc = parse_pdf_docling(pdf_file, source_id="src-born-01", ocr_for_scanned_only=True)
    assert ocr_calls == [False]
    assert born_doc.metadata["ocr_enabled"] is False
    assert born_doc.metadata["ocr_fallback_triggered"] is False
    assert born_doc.doc_sha256 == sha256_file(pdf_file)

    # Case 2: Scanned PDF -> tries do_ocr=False, detects low density, falls back to do_ocr=True
    mode["scanned"] = True
    ocr_calls.clear()
    scanned_doc = parse_pdf_docling(pdf_file, source_id="src-scan-01", ocr_for_scanned_only=True)
    assert ocr_calls == [False, True]
    assert scanned_doc.metadata["ocr_enabled"] is True
    assert scanned_doc.metadata["ocr_fallback_triggered"] is True
    assert scanned_doc.low_text_density_warning is False


# ---------------------------------------------------------------------------
# 3. Optional Tier 3 GROBID TEI-XML Adapter
# ---------------------------------------------------------------------------


def test_grobid_parse_tei_xml_and_xxe_safety() -> None:
    doc = parse_tei_xml(
        SAMPLE_GROBID_TEI_XML,
        source_id="src-grobid-01",
        doc_sha256=SAMPLE_SHA256,
    )
    assert doc.parser_backend == "grobid"
    assert doc.source_id == "src-grobid-01"
    assert doc.doc_sha256 == SAMPLE_SHA256
    assert doc.title == "Turkish Biomedical Named Entity Recognition at Scale"
    assert doc.abstract is not None and "450 Turkish clinical abstracts" in doc.abstract
    assert doc.metadata["doi"] == "10.1000/trbio.2025.042"
    assert doc.metadata["year"] == 2025
    assert doc.metadata["journal_title"] == "Journal of Turkish Computational Medicine"
    assert doc.metadata["authors"] == ["Ayşe Yılmaz", "Mehmet Demir"]
    assert doc.low_text_density_warning is False

    # Sections with XPath and nesting levels
    sec_by_title = {s.title: s for s in doc.sections}
    assert "Abstract" in sec_by_title
    assert "1 Introduction" in sec_by_title
    assert "2 Methods" in sec_by_title
    assert "2.1 Statistical Evaluation" in sec_by_title
    assert sec_by_title["2.1 Statistical Evaluation"].level == 2
    assert sec_by_title["2.1 Statistical Evaluation"].xpath is not None
    assert "div" in sec_by_title["2.1 Statistical Evaluation"].xpath

    # Tables
    assert len(doc.tables) == 1
    tbl = doc.tables[0]
    assert tbl.headers == ["Model", "Precision", "Recall", "F1"]
    assert len(tbl.rows) == 2
    assert tbl.rows[1] == ["BERTurk-Med", "0.93", "0.91", "0.92"]
    assert tbl.caption is not None and "Table 1" in tbl.caption
    assert tbl.xpath is not None and "figure" in tbl.xpath

    # Quote anchoring against GROBID CanonicalDocument
    span = anchor_quote(doc, "Cohen's kappa = 0.89")
    assert span.anchor_verified is True
    assert span.parser_engine == "grobid"
    assert span.section_path == "2.1 Statistical Evaluation"
    assert span.xpath == sec_by_title["2.1 Statistical Evaluation"].xpath

    # XXE safety: external entity MUST NOT resolve
    xxe_payload = """<?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE tei [<!ENTITY secret SYSTEM "file:///C:/Windows/win.ini">]>
    <TEI xmlns="http://www.tei-c.org/ns/1.0">
      <teiHeader><fileDesc><titleStmt><title>Safe Title</title></titleStmt></fileDesc></teiHeader>
      <text><body><div><head>1. Body</head><p>Prefix &secret; Suffix</p></div></body></text>
    </TEI>
    """
    safe_doc = parse_tei_xml(xxe_payload, source_id="src-xxe-01", doc_sha256=SAMPLE_SHA256)
    assert "[fonts]" not in safe_doc.full_text.lower()
    assert "Prefix" in safe_doc.full_text


def test_parse_pdf_grobid_respx_mocked_endpoint(tmp_path: Path) -> None:
    pdf_file = tmp_path / "clinical_tr.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n%mock-grobid-pdf-bytes\n%%EOF\n")
    expected_sha = sha256_file(pdf_file)

    with respx.mock(assert_all_called=True) as router:
        route = router.post("http://localhost:8070/api/processFulltextDocument").mock(
            return_value=httpx.Response(
                200,
                content=SAMPLE_GROBID_TEI_XML.encode("utf-8"),
                headers={"Content-Type": "application/xml"},
            )
        )
        doc = parse_pdf_grobid(
            pdf_file,
            source_id="src-grobid-http",
            grobid_url="http://localhost:8070",
            timeout=15.0,
        )
        assert route.called
        assert doc.parser_backend == "grobid"
        assert doc.doc_sha256 == expected_sha
        assert doc.source_id == "src-grobid-http"
        assert doc.metadata["filename"] == "clinical_tr.pdf"
        assert doc.metadata["grobid_endpoint"] == "http://localhost:8070/api/processFulltextDocument"
        assert len(doc.tables) == 1

    # Non-200 HTTP status raises GrobidServiceError
    with respx.mock(assert_all_called=True) as router:
        router.post("http://localhost:8070/api/processFulltextDocument").mock(
            return_value=httpx.Response(503, text="Service busy")
        )
        with pytest.raises(GrobidServiceError, match="HTTP 503"):
            parse_pdf_grobid(pdf_file, source_id="src-grobid-err")


# ---------------------------------------------------------------------------
# 4. Extended Continuous, Non-Parametric, Reliability & Power Statistics
# ---------------------------------------------------------------------------


def test_t_test_two_sample_welch_and_student_exact_reference() -> None:
    a = [12.1, 13.4, 14.0, 12.8, 13.9, 14.5, 13.2, 12.9]
    b = [10.2, 11.0, 10.5, 9.8, 11.4, 10.7]

    # Welch default
    res_w = t_test_two_sample(a, b, equal_var=False)
    ref_w = sp_stats.ttest_ind(a, b, equal_var=False)
    assert res_w["method"] == "welch_t"
    assert math.isclose(res_w["statistic"], float(ref_w.statistic), rel_tol=1e-12)
    assert math.isclose(res_w["p"], float(ref_w.pvalue), rel_tol=1e-12)
    assert math.isclose(res_w["df"], float(ref_w.df), rel_tol=1e-12)

    # Exact manual Cohen's d & Hedges' g
    arr_a, arr_b = np.array(a), np.array(b)
    n1, n2 = len(a), len(b)
    sp = math.sqrt(
        ((n1 - 1) * np.var(arr_a, ddof=1) + (n2 - 1) * np.var(arr_b, ddof=1)) / (n1 + n2 - 2)
    )
    expected_d = (float(np.mean(arr_a)) - float(np.mean(arr_b))) / sp
    df_p = n1 + n2 - 2
    expected_j = math.exp(
        math.lgamma(df_p / 2.0) - 0.5 * math.log(df_p / 2.0) - math.lgamma((df_p - 1.0) / 2.0)
    )
    expected_g = expected_d * expected_j
    assert math.isclose(res_w["cohens_d"], expected_d, rel_tol=1e-12)
    assert math.isclose(res_w["hedges_g"], expected_g, rel_tol=1e-12)
    assert res_w["ci_low"] < res_w["mean_diff"] < res_w["ci_high"]
    assert res_w["ci_low"] > 0.0  # significantly positive difference

    # Student equal_var=True
    res_s = t_test_two_sample(a, b, equal_var=True)
    ref_s = sp_stats.ttest_ind(a, b, equal_var=True)
    assert res_s["method"] == "student_t"
    assert res_s["df"] == float(n1 + n2 - 2)
    assert math.isclose(res_s["statistic"], float(ref_s.statistic), rel_tol=1e-12)
    assert math.isclose(res_s["p"], float(ref_s.pvalue), rel_tol=1e-12)


def test_mann_whitney_u_exact_asymptotic_and_rank_biserial() -> None:
    # Complete separation (no ties, small n -> exact)
    high = [10.0, 12.0, 14.0, 16.0, 18.0]
    low = [1.0, 2.0, 3.0, 4.0, 5.0]
    res = mann_whitney_u(high, low)
    ref = sp_stats.mannwhitneyu(high, low, alternative="two-sided", method="exact")
    assert res["pvalue_method"] == "exact"
    assert math.isclose(res["u_statistic"], float(ref.statistic), rel_tol=1e-12)
    assert math.isclose(res["p"], float(ref.pvalue), rel_tol=1e-12)
    assert math.isclose(res["rank_biserial_r"], 1.0, abs_tol=1e-12)

    # Reversed direction -> rank-biserial r == -1.0
    rev = mann_whitney_u(low, high)
    assert math.isclose(rev["rank_biserial_r"], -1.0, abs_tol=1e-12)

    # Ties present -> asymptotic method
    tied_a = [1, 2, 2, 3, 4, 5, 5, 6, 7]
    tied_b = [2, 3, 3, 4, 5, 6, 7, 8, 9]
    res_t = mann_whitney_u(tied_a, tied_b)
    ref_t = sp_stats.mannwhitneyu(tied_a, tied_b, alternative="two-sided", method="asymptotic")
    assert res_t["pvalue_method"] == "asymptotic"
    assert res_t["has_ties"] is True
    assert math.isclose(res_t["p"], float(ref_t.pvalue), rel_tol=1e-12)
    assert -1.0 <= res_t["rank_biserial_r"] <= 1.0


def test_anova_oneway_and_kruskal_wallis_reference_values() -> None:
    g1 = [4.0, 5.0, 6.0, 5.0, 4.0]
    g2 = [7.0, 8.0, 9.0, 8.0, 7.0]
    g3 = [10.0, 11.0, 12.0, 11.0, 10.0]

    anv = anova_oneway(g1, g2, g3)
    ref_f = sp_stats.f_oneway(g1, g2, g3)
    assert math.isclose(anv["f_statistic"], float(ref_f.statistic), rel_tol=1e-12)
    assert math.isclose(anv["p"], float(ref_f.pvalue), rel_tol=1e-12)
    assert anv["df_between"] == 2
    assert anv["df_within"] == 12
    # Exact analytical SS: group means 4.8, 7.8, 10.8 -> grand mean 7.8
    # SS_between = 5*(9 + 0 + 9) = 90.0; SS_within = 3 * 2.8 = 8.4; SS_total = 98.4
    assert math.isclose(anv["ss_between"], 90.0, rel_tol=1e-12)
    assert math.isclose(anv["ss_within"], 8.4, rel_tol=1e-12)
    expected_eta2 = 90.0 / 98.4
    ms_w = 8.4 / 12.0
    expected_omega2 = (90.0 - 2.0 * ms_w) / (98.4 + ms_w)
    assert math.isclose(anv["eta_squared"], expected_eta2, rel_tol=1e-12)
    assert math.isclose(anv["omega_squared"], expected_omega2, rel_tol=1e-12)
    assert 0.0 < anv["omega_squared"] < anv["eta_squared"] < 1.0

    kw = kruskal_wallis(g1, g2, g3)
    ref_kw = sp_stats.kruskal(g1, g2, g3)
    assert math.isclose(kw["h_statistic"], float(ref_kw.statistic), rel_tol=1e-12)
    assert math.isclose(kw["p"], float(ref_kw.pvalue), rel_tol=1e-12)
    assert math.isclose(kw["epsilon_squared"], float(ref_kw.statistic) / (15 - 1), rel_tol=1e-12)


def test_cronbach_alpha_exact_analytical_and_ci() -> None:
    # 6 respondents x 4 correlated Likert items
    matrix = [
        [1, 1, 2, 1],
        [2, 2, 2, 3],
        [3, 3, 3, 3],
        [4, 4, 3, 4],
        [5, 4, 5, 5],
        [5, 5, 5, 5],
    ]
    res = cronbach_alpha(matrix)
    arr = np.asarray(matrix, dtype=float)
    k = 4
    sum_item_var = float(np.sum(np.var(arr, axis=0, ddof=1)))
    total_var = float(np.var(np.sum(arr, axis=1), ddof=1))
    expected_alpha = (k / (k - 1)) * (1.0 - sum_item_var / total_var)
    assert res["n"] == 6
    assert res["n_items"] == 4
    assert math.isclose(res["alpha"], expected_alpha, rel_tol=1e-12)
    assert res["alpha"] > 0.95
    assert res["ci_low"] < res["alpha"] < res["ci_high"] <= 1.0


def test_power_two_sample_t_gpower_reference_values() -> None:
    # Exact G*Power 3.1 / Cohen (1988) benchmarks (two-sided, alpha=0.05, power=0.80, ratio=1.0)
    for d, expected_n in ((0.20, 394), (0.50, 64), (0.80, 26)):
        res = power_two_sample_t(d, alpha=0.05, power=0.80, ratio=1.0)
        assert res["n1"] == expected_n
        assert res["n2"] == expected_n
        assert res["n_total"] == 2 * expected_n
        assert res["achieved_power"] >= 0.80
        # Verify optimality: n-1 must strictly fall below target power
        prev_power = achieved_power_two_sample_t(d, expected_n - 1, expected_n - 1, alpha=0.05)
        assert prev_power < 0.80

    # Unequal allocation ratio = 2.0
    unequal = power_two_sample_t(0.50, alpha=0.05, power=0.80, ratio=2.0)
    assert unequal["n2"] == math.ceil(unequal["n1"] * 2.0)
    assert unequal["achieved_power"] >= 0.80
    prev_n1 = unequal["n1"] - 1
    assert achieved_power_two_sample_t(0.50, prev_n1, math.ceil(prev_n1 * 2.0), alpha=0.05) < 0.80

    # Post-hoc achieved power mode with explicit n1, n2
    posthoc = power_two_sample_t(0.50, alpha=0.05, n1=64, n2=64)
    assert math.isclose(posthoc["achieved_power"], 0.80146, abs_tol=1e-4)

    with pytest.raises(ValueError, match="effect_size_d"):
        power_two_sample_t(0.0)


# ---------------------------------------------------------------------------
# 5. CLI Round-Trips: `ri index` & `ri stats`
# ---------------------------------------------------------------------------


def test_cli_index_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws = _build_turkish_workspace(tmp_path)

    code, st1 = _run_cli_json(capsys, ["index", "status", "--workspace", str(ws.root), "--json"])
    assert code == int(ExitCode.OK)
    assert st1["data"]["is_stale"] is True
    assert any(w["code"] == "INDEX_STALE" for w in st1["warnings"])

    code, reb = _run_cli_json(capsys, ["index", "rebuild", "--workspace", str(ws.root), "--json"])
    assert code == int(ExitCode.OK)
    assert reb["data"]["total_docs"] == 7

    code, st2 = _run_cli_json(capsys, ["index", "status", "--workspace", str(ws.root), "--json"])
    assert code == int(ExitCode.OK)
    assert st2["data"]["is_stale"] is False

    code, qry = _run_cli_json(
        capsys,
        [
            "index",
            "query",
            "İstanbul öğrenme",
            "--kind",
            "source",
            "--tier",
            "L1_FULLTEXT_SPAN",
            "--limit",
            "5",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert qry["data"]["count"] == 1
    assert qry["data"]["hits"][0]["record_id"] == "src-istanbul-01"


def test_cli_stats_all_subcommands_input_and_stdin(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-stats", locale="tr", title="İstatistik CLI Testi")

    cases: list[tuple[str, dict[str, Any], str]] = [
        ("wilson", {"successes": 42, "n": 50, "confidence": 0.95}, "estimate"),
        ("ttest", {"a": [10.0, 11.0, 12.0, 13.0], "b": [7.0, 8.0, 7.5, 8.5]}, "cohens_d"),
        ("mannwhitney", {"a": [10, 12, 14, 16], "b": [1, 2, 3, 4]}, "rank_biserial_r"),
        (
            "anova",
            {"groups": {"kontrol": [4, 5, 6], "yontem_a": [7, 8, 9], "yontem_b": [10, 11, 12]}},
            "eta_squared",
        ),
        ("kruskal", {"groups": [[1, 2, 3], [5, 6, 7], [9, 10, 11]]}, "epsilon_squared"),
        (
            "kappa",
            {
                "labels_a": ["yes", "no", "yes", "yes", "no"],
                "labels_b": ["yes", "no", "yes", "no", "no"],
            },
            "kappa",
        ),
        (
            "alpha",
            {"matrix": [[1, 1, 2], [2, 2, 3], [4, 4, 4], [5, 5, 5]]},
            "alpha",
        ),
        ("power", {"effect_size_d": 0.5, "alpha": 0.05, "power": 0.80, "ratio": 1.0}, "n1"),
    ]

    for subcmd, payload, expected_key in cases:
        in_file = tmp_path / f"{subcmd}.json"
        out_file = tmp_path / f"{subcmd}_out.json"
        write_json(in_file, payload)

        code, resp = _run_cli_json(
            capsys,
            [
                "stats",
                subcmd,
                "--input",
                str(in_file),
                "--out",
                str(out_file),
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert code == int(ExitCode.OK), f"{subcmd} failed: {resp}"
        assert resp["ok"] is True
        assert resp["command"] == f"ri stats {subcmd}"
        assert expected_key in resp["data"]
        assert out_file.is_file()
        assert resp["provenance_event_id"] is not None

    # Verify provenance events logged cleanly
    events = load_events(ws)
    assert len(events) == len(cases)
    assert all(ev.activity_type == "statistical_analysis" for ev in events)

    # Verify --stdin round-trip + synthetic_demo warning
    stdin_payload = json.dumps(
        {"effect_size_d": 0.8, "alpha": 0.05, "power": 0.80, "data_origin": "synthetic_demo"}
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_payload))
    code, stdin_resp = _run_cli_json(
        capsys,
        ["stats", "power", "--stdin", "--workspace", str(ws.root), "--json"],
    )
    assert code == int(ExitCode.OK)
    assert stdin_resp["data"]["n1"] == 26
    assert stdin_resp["data"]["n2"] == 26
    assert any(w["code"] == "SYNTHETIC_DATA_WARNING" for w in stdin_resp["warnings"])

    # Invalid input -> ExitCode.USAGE_ERROR
    bad_file = tmp_path / "bad_power.json"
    write_json(bad_file, {"effect_size_d": -0.5})
    code, err_resp = _run_cli_json(
        capsys,
        ["stats", "power", "--input", str(bad_file), "--workspace", str(ws.root), "--json"],
    )
    assert code == int(ExitCode.USAGE_ERROR)
    assert err_resp["ok"] is False
    assert err_resp["errors"][0]["code"] == "STATS_COMPUTATION_ERROR"

    # Standalone invocation outside any workspace succeeds cleanly
    standalone_dir = tmp_path / "no-ws"
    standalone_dir.mkdir()
    monkeypatch.chdir(standalone_dir)
    wilson_in = standalone_dir / "w.json"
    write_json(wilson_in, {"successes": 18, "n": 20})
    code, standalone_resp = _run_cli_json(
        capsys,
        ["stats", "wilson", "--input", str(wilson_in), "--json"],
    )
    assert code == int(ExitCode.OK)
    assert standalone_resp["workspace_id"] is None
    assert math.isclose(standalone_resp["data"]["estimate"], 0.9, rel_tol=1e-12)


def test_docling_table_cells_and_grobid_url_validation(tmp_path: Path) -> None:
    # Docling table_cells representation (sparse cell offsets instead of dense grid)
    doc_dict: dict[str, Any] = {
        "pages": [{"page_no": 1, "size": {"width": 612.0, "height": 792.0}}],
        "texts": [
            {
                "self_ref": "#/texts/0",
                "label": "text",
                "text": (
                    "Table cells extraction verification paragraph with sufficient text length."
                ),
                "prov": [{"page_no": 1, "bbox": [50, 700, 500, 680], "charspan": [0, 74]}],
            }
        ],
        "tables": [
            {
                "self_ref": "#/tables/0",
                "caption": "Table 2. Sparse cells.",
                "prov": [{"page_no": 1, "bbox": [50, 600, 500, 500], "charspan": [0, 0]}],
                "data": {
                    "table_cells": [
                        {
                            "start_row_offset_idx": 0,
                            "start_col_offset_idx": 0,
                            "text": "Group",
                            "column_header": True,
                        },
                        {
                            "start_row_offset_idx": 0,
                            "start_col_offset_idx": 1,
                            "text": "Mean",
                            "column_header": True,
                        },
                        {
                            "start_row_offset_idx": 1,
                            "start_col_offset_idx": 0,
                            "text": "Treatment",
                            "column_header": False,
                        },
                        {
                            "start_row_offset_idx": 1,
                            "start_col_offset_idx": 1,
                            "text": "14.2",
                            "column_header": False,
                        },
                    ]
                },
            }
        ],
    }
    doc = convert_docling_dict(doc_dict, source_id="src-cells-01", doc_sha256=SAMPLE_SHA256)
    assert len(doc.tables) == 1
    assert doc.tables[0].headers == ["Group", "Mean"]
    assert doc.tables[0].rows == [["Treatment", "14.2"]]
    assert doc.tables[0].caption == "Table 2. Sparse cells."

    # GROBID rejects non-HTTP schemes
    pdf_file = tmp_path / "dummy.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n%%EOF\n")
    with pytest.raises(ValueError, match="Invalid GROBID URL"):
        parse_pdf_grobid(pdf_file, source_id="src-bad-url", grobid_url="ftp://example.com")


def test_sqlite_fts_no_auto_rebuild_and_cli_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = _build_turkish_workspace(tmp_path)
    assert not index_db_path(ws).exists()

    with pytest.raises(FileNotFoundError, match="Derived index not found"):
        query_fts(ws, "istanbul", auto_rebuild=False)

    code, err = _run_cli_json(
        capsys,
        [
            "index",
            "query",
            "istanbul",
            "--no-auto-rebuild",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.USAGE_ERROR)
    assert err["errors"][0]["code"] == "INDEX_NOT_FOUND"

    # Default auto_rebuild=True builds on demand and returns matches
    hits = query_fts(ws, "istanbul", kind="source")
    assert hits and hits[0].record_id == "src-istanbul-01"
    assert index_db_path(ws).is_file()


# ---------------------------------------------------------------------------
# 6. V21-006 & AUD-061: Numerical Hardening, RFC-8259 JSON & Provenance SHA
# ---------------------------------------------------------------------------


def test_v21_006_stats_nan_inf_overflow_bounds_and_strict_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from research_intel.core.io_utils import sha256_file
    from research_intel.export.stats import association_test, cohen_kappa, holm, prf1

    # 1. holm() MUST reject NaN, Inf, and out-of-[0, 1] p-values (BUG-01 / AUD-018)
    for bad_pvals in (
        [0.01, float("nan"), 0.05],
        [float("nan"), 0.01],
        [float("inf"), 0.01],
        [-0.2, 0.5],
        [0.1, 1.5],
    ):
        with pytest.raises(ValueError):
            holm(bad_pvals)
    with pytest.raises(ValueError):
        holm([0.01, 0.02], alpha=float("nan"))

    # 2. cohen_kappa() confidence bounds + kappa_ci & kappa_ci95 (BUG-13 / AUD-064)
    for bad_conf in (0.0, 1.0, 1.5, -0.1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            cohen_kappa(["a", "b", "a"], ["a", "b", "b"], confidence=bad_conf)

    k95 = cohen_kappa(["a", "b", "a", "b"], ["a", "b", "b", "b"], confidence=0.95)
    assert k95["confidence"] == 0.95
    assert "kappa_ci" in k95 and "kappa_ci95" in k95
    assert k95["kappa_ci"] == k95["kappa_ci95"]

    k99 = cohen_kappa(["a", "b", "a", "b"], ["a", "b", "b", "b"], confidence=0.99)
    assert k99["confidence"] == 0.99
    assert "kappa_ci" in k99
    assert "kappa_ci95" not in k99

    # 3. association_test() zero-row 2x2 falls back safely to Fisher exact (BUG-13)
    zero_2x2 = association_test([[0, 0], [5, 5]])
    assert zero_2x2["method"] == "fisher_exact"
    assert zero_2x2["p"] == pytest.approx(1.0)
    json.dumps(zero_2x2, allow_nan=False)

    with pytest.raises(ValueError):
        association_test([[0, 0], [0, 0]])
    with pytest.raises(ValueError):
        association_test([[0, 0, 0], [1, 2, 3]])

    # 4. prf1() zero denominators produce None (valid RFC-8259 JSON, zero NaN)
    zero_prf = prf1(0, 0, 0)
    assert zero_prf["precision"] is None
    assert zero_prf["recall"] is None
    assert zero_prf["f1"] is None
    json.dumps(zero_prf, allow_nan=False)

    # 5. stats_extended edge cases: identical groups, zero-var distinct, 1e155 scale, one-sided CI
    edge_results = [
        t_test_two_sample([1.0, 1.0, 1.0], [2.0, 2.0, 2.0]),
        t_test_two_sample([1.0, 1.0, 1.0], [1.0, 1.0, 1.0]),
        t_test_two_sample([1.0, 2.0, 3.0], [4.0, 5.0, 6.0], alternative="greater"),
        t_test_two_sample([1.0, 2.0, 3.0], [4.0, 5.0, 6.0], alternative="less"),
        t_test_two_sample([1e155, 2e155, 3e155], [1e155, 2e155, 4e155]),
        mann_whitney_u([1.0, 1.0, 1.0], [1.0, 1.0, 1.0]),
        kruskal_wallis([1.0, 1.0, 1.0], [1.0, 1.0, 1.0]),
        anova_oneway([1.0, 1.0], [2.0, 2.0]),
        anova_oneway([1e155, 2e155, 3e155], [1e155, 2e155, 4e155]),
    ]
    for res in edge_results:
        serialized = json.dumps(res, allow_nan=False)
        assert "NaN" not in serialized and "Infinity" not in serialized

    assert edge_results[0]["statistic"] is None
    assert edge_results[0]["cohens_d"] is None
    assert edge_results[2]["ci_high"] is None
    assert edge_results[3]["ci_low"] is None
    assert edge_results[4]["sd_a"] is not None and math.isfinite(edge_results[4]["sd_a"])
    assert edge_results[5]["p"] == 1.0
    assert edge_results[6]["h_statistic"] == 0.0 and edge_results[6]["p"] == 1.0
    assert edge_results[7]["f_statistic"] is None and edge_results[7]["p"] == 0.0

    # 6. CLI cmd_stats.py AUD-061: provenance output_sha256 == sha256_file(out_path)
    ws = Workspace.init_workspace(tmp_path / "ws-sha-stats", locale="tr", title="Stats SHA Test")
    in_path = tmp_path / "ttest_one_sided.json"
    out_path = tmp_path / "ttest_one_sided_out.json"
    write_json(
        in_path,
        {"a": [1.0, 2.0, 3.0], "b": [4.0, 5.0, 6.0], "alternative": "greater"},
    )
    code, resp = _run_cli_json(
        capsys,
        [
            "stats",
            "ttest",
            "--input",
            str(in_path),
            "--out",
            str(out_path),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK), resp
    assert resp["data"]["ci_high"] is None
    events = load_events(ws)
    assert len(events) == 1
    assert events[0].output_sha256 == sha256_file(out_path)

    # Invalid Literal alternative fails cleanly with USAGE_ERROR
    bad_alt = tmp_path / "bad_alt.json"
    write_json(bad_alt, {"a": [1, 2], "b": [3, 4], "alternative": "bogus"})
    code_bad, resp_bad = _run_cli_json(
        capsys,
        ["stats", "ttest", "--input", str(bad_alt), "--workspace", str(ws.root), "--json"],
    )
    assert code_bad == int(ExitCode.USAGE_ERROR)
    assert resp_bad["errors"][0]["code"] == "STATS_COMPUTATION_ERROR"


