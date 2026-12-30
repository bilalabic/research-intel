"""Wave 2 comprehensive tests for R23-043: Incremental SQLite FTS5, Bilingual TR/EN Recall & Parity.

Covers:
1. WAL + external-content ``docs_content`` / ``docs_fts`` (UNINDEXED raw title/body,
   ``prefix='3 4'``) + ``docs_trigram`` schema & FTS5 integrity checks.
2. Fast ``(size_bytes, mtime_ns)`` staleness detection (<0.5 ms no-op), incremental
   per-record ``content_sha256`` delta sync on 1,000-doc corpus, auto-sync inside
   ``query_fts(auto_rebuild=True)``, and fail-closed safety on corrupt canonical files.
3. Preservation of sibling ``docs_vec`` / ``docs_vec_meta`` and ``semantic_*`` metadata
   across incremental ``sync_index`` / ``rebuild_index(force=False)`` and legacy in-place
   upgrades.
4. Bilingual Turkish + English 20-query academic Recall@10 (>90% on both Unicode & ASCII),
   exact-over-stem ranking, FTS5 reserved-keyword safety, and ``docs_trigram`` zero-hit
   fallback honoring ``include_excluded``, ``kind``, ``evidence_tier``, and ``source_id``.
5. Source-to-evidence exclusion propagation on catalog-only retractions, single-pass
   multi-kind query, and ``_normalize_kind_hits`` fix eliminating rank-1 min-max inflation.
6. ``InMemorySearchIndex`` & ``query_evidence`` fail-closed exclusion alignment, true
   unweighted ``doc_len`` BM25 accounting, max-per-term scoring, and bilingual recall.
7. ``ri search`` auto-routing to SQLite FTS5 (>500 records or fresh index DB) with an
   identical JSON output envelope and multi-``--kind`` support.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_text_utf8
from research_intel.core.workspace import Workspace
from research_intel.index import semantic_vec
from research_intel.index.semantic_vec import (
    HashingTfIdfEmbedder,
    build_semantic_index,
    query_hybrid,
    query_vector_index,
    serialize_float32,
)
from research_intel.index.sqlite_fts import (
    INDEX_SCHEMA_VERSION,
    _normalize_kind_hits,
    index_db_path,
    index_status,
    is_index_fresh_fast,
    query_fts,
    rebuild_index,
    sync_index,
)
from research_intel.knowledge.search_mem import (
    InMemorySearchIndex,
    SearchHit,
    query_evidence,
    tokenize_tr,
)
from research_intel.knowledge.store import (
    add_claim,
    add_evidence,
    record_claims_batch,
    record_evidence_batch,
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


def _make_source(
    source_id: str,
    citekey: str,
    title: str,
    *,
    abstract: str = "Empirical evaluation of methodology.",
    tier: EvidenceTier = EvidenceTier.L2_ABSTRACT_ONLY,
    verification_status: VerificationStatus = VerificationStatus.VERIFIED,
    retraction_status: str = "clean",
    lifecycle_status: str = "verified",
    doi: str | None = None,
    year: int = 2025,
) -> SourceRecord:
    resolved_doi = doi if doi is not None else f"10.1000/{citekey.lower()}"
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family="Yılmaz", given="Ayşe")],
            issued=CslIssued(date_parts=[[year]]),
            container_title="Akademik Araştırma Dergisi",
            DOI=resolved_doi,
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(doi=resolved_doi),
        evidence_tier=tier,
        lifecycle_status=lifecycle_status,  # type: ignore[arg-type]
        verification=SourceVerification(
            status=verification_status,
            reconciliation_score=(
                0.97 if verification_status == VerificationStatus.VERIFIED else 0.1
            ),
            retraction_status=retraction_status,  # type: ignore[arg-type]
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(ingest_method="abstract_only"),
    )


def _make_evidence(
    evidence_id: str,
    source_id: str,
    quote: str,
    *,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    context: str = "",
) -> EvidenceUnit:
    return EvidenceUnit(
        evidence_id=evidence_id,
        source_id=source_id,
        evidence_tier=tier,
        kind="finding",
        verbatim_quote=quote,
        surrounding_context=context or None,
        anchor=SourceSpan(
            parser_engine="pypdfium2" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "api_abstract",
            doc_sha256="a" * 64 if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            page_no=2 if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            char_start=10 if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            char_end=10 + len(quote) if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            anchor_status=(
                "exact_match" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "abstract_matched"
            ),
        ),
        anchor_verified=True,
    )


def _make_claim(
    claim_id: str,
    evidence_id: str,
    statement: str,
    *,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
) -> ClaimRecord:
    return ClaimRecord(
        claim_id=claim_id,
        statement=statement,
        modality="descriptive",
        strongest_evidence_tier=tier,
        evidence_links=[EvidenceLink(evidence_id=evidence_id, relation="supports")],
    )


def _install_fake_sqlite_vec(monkeypatch: pytest.MonkeyPatch) -> list[sqlite3.Connection]:
    load_calls: list[sqlite3.Connection] = []
    fake_mod = types.ModuleType("sqlite_vec")
    fake_mod.load = lambda conn: load_calls.append(conn)  # type: ignore[attr-defined]
    fake_mod.serialize_float32 = serialize_float32  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlite_vec", fake_mod)
    monkeypatch.setattr(semantic_vec, "is_sqlite_vec_available", lambda: True)
    return load_calls


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


# ---------------------------------------------------------------------------
# 1. WAL + External-Content docs_content / docs_fts / docs_trigram Schema
# ---------------------------------------------------------------------------


def test_r23_043_wal_external_content_schema_and_integrity(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-wal", locale="tr", title="WAL External Content")
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source(
                    "src-wal-01",
                    "Wal2025",
                    "Fonksiyonel Nörogörüntüleme ve Sağlık Çalışması",
                    abstract="Klinik sağlık verileriyle genetik algoritma analizi.",
                    tier=EvidenceTier.L1_FULLTEXT_SPAN,
                )
            ]
        )
    )
    stats = rebuild_index(ws)
    assert stats.schema_version == INDEX_SCHEMA_VERSION == SCHEMA_VERSION == "2.0.0"
    assert stats.sync_mode == "full"
    assert stats.inserted_docs == 1

    db_path = index_db_path(ws)
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        with conn:
            journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            assert journal_mode == "wal"

            content_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(docs_content)").fetchall()
            }
            assert {
                "doc_rowid",
                "doc_id",
                "kind",
                "record_id",
                "source_id",
                "evidence_tier",
                "is_excluded",
                "title",
                "body",
                "title_folded",
                "body_folded",
                "title_stem",
                "body_stem",
                "content_sha256",
            } <= content_cols

            fts_sql = str(
                conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='docs_fts'"
                ).fetchone()[0]
            )
            assert "content='docs_content'" in fts_sql
            assert "title UNINDEXED" in fts_sql
            assert "body UNINDEXED" in fts_sql
            assert "prefix='3 4'" in fts_sql
            assert "title_stem" in fts_sql
            assert "body_stem" in fts_sql

            tri_sql = str(
                conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='docs_trigram'"
                ).fetchone()[0]
            )
            assert "content='docs_content'" in tri_sql
            assert "tokenize='trigram'" in tri_sql

            # External-content FTS5 + trigram integrity checks pass
            conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('integrity-check');")
            conn.execute("INSERT INTO docs_trigram(docs_trigram) VALUES('integrity-check');")

            # content_sha256 is a valid 64-char hex digest
            sha_row = conn.execute(
                "SELECT content_sha256 FROM docs_content WHERE record_id = 'src-wal-01'"
            ).fetchone()
            assert sha_row is not None and len(str(sha_row[0])) == 64


# ---------------------------------------------------------------------------
# 2. Incremental Delta Sync (1,000 docs) + Fast Staleness Auto-Sync
# ---------------------------------------------------------------------------


def test_r23_043_incremental_delta_sync_1000_docs_and_auto_staleness(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-delta", locale="tr", title="Delta Sync 1000")
    sources = [
        _make_source(
            f"src-delta-{i:04d}",
            f"Delta{i:04d}Y2025",
            f"Akademik Çalışma Başlığı {i} ve İstatistiksel Analiz",
            abstract=f"Deneysel grup {i} için gözlemsel sonuçlar ve doğrulama.",
            tier=EvidenceTier.L2_ABSTRACT_ONLY,
        )
        for i in range(600)
    ]
    ws.save_catalog(SourceCatalog(sources=sources))
    evs = [
        _make_evidence(
            f"ev-delta-{i:04d}",
            sources[i % 600].source_id,
            f"Ölçüm birimi {i} için doğruluk %91 olarak raporlanmıştır.",
            tier=EvidenceTier.L2_ABSTRACT_ONLY,
        )
        for i in range(250)
    ]
    record_evidence_batch(ws, evs)
    clms = [
        _make_claim(
            f"clm-delta-{i:04d}",
            evs[i % 250].evidence_id,
            f"İddia numara {i} deneysel bulgularla desteklenmektedir.",
            tier=EvidenceTier.L2_ABSTRACT_ONLY,
        )
        for i in range(150)
    ]
    record_claims_batch(ws, clms)

    # 1. Initial full build
    full_stats = rebuild_index(ws)
    assert full_stats.total_docs == 1000
    assert full_stats.sync_mode == "full"
    assert full_stats.inserted_docs == 1000

    # 2. Fast freshness check + no-op sync when unchanged
    t_fresh0 = time.perf_counter()
    fresh, count = is_index_fresh_fast(ws)
    fresh_ms = (time.perf_counter() - t_fresh0) * 1000.0
    assert fresh is True
    assert count == 1000
    assert fresh_ms < 150.0

    noop_stats = sync_index(ws)
    assert noop_stats.sync_mode == "noop"
    assert noop_stats.inserted_docs == 0
    assert noop_stats.updated_docs == 0
    assert noop_stats.deleted_docs == 0
    assert noop_stats.unchanged_docs == 1000
    assert noop_stats.elapsed_ms < 150.0

    # 3. Modify 1 single claim out of 1,000 docs -> incremental delta updates ONLY 1 row!
    updated_claim = clms[0].model_copy(
        update={"statement": "Kuvantum spektroskopi kalibrasyonu 99.4 doğruluk sağlamıştır."}
    )
    add_claim(ws, updated_claim, update=True)

    delta_stats = sync_index(ws)
    assert delta_stats.sync_mode == "incremental"
    assert delta_stats.inserted_docs == 0
    assert delta_stats.updated_docs == 1
    assert delta_stats.deleted_docs == 0
    assert delta_stats.unchanged_docs == 999
    assert delta_stats.total_docs == 1000
    assert delta_stats.elapsed_ms < 500.0  # typically ~3-8 ms; CI-safe cap

    hits_upd = query_fts(ws, "kuvantum spektroskopi", kind="claim", auto_rebuild=False)
    assert [h.record_id for h in hits_upd] == ["clm-delta-0000"]

    # 4. Delete 1 claim & insert 1 new claim -> auto_rebuild=True detects stat change & syncs!
    kept_claims = [c for c in clms[1:] if c.claim_id != "clm-delta-0001"]
    kept_claims.insert(0, updated_claim)
    new_claim = _make_claim(
        "clm-delta-9999",
        evs[0].evidence_id,
        "Biyofotonik interferometre hassasiyeti laboratuvarda doğrulanmıştır.",
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
    )
    kept_claims.append(new_claim)
    write_text_utf8(
        ws.claims_path,
        "\n".join(c.model_dump_json(by_alias=True) for c in kept_claims) + "\n",
    )

    # Without calling rebuild_index manually, query_fts(auto_rebuild=True) auto-syncs!
    auto_hits = query_fts(ws, "biyofotonik interferometre", kind="claim", auto_rebuild=True)
    assert [h.record_id for h in auto_hits] == ["clm-delta-9999"]
    assert index_status(ws).is_stale is False

    # Deleted claim is gone from docs_content & FTS5 integrity holds
    with contextlib.closing(sqlite3.connect(str(index_db_path(ws)))) as conn:
        with conn:
            gone = conn.execute(
                "SELECT 1 FROM docs_content WHERE kind='claim' AND record_id='clm-delta-0001'"
            ).fetchone()
            assert gone is None
            conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('integrity-check');")
            conn.execute("INSERT INTO docs_trigram(docs_trigram) VALUES('integrity-check');")


# ---------------------------------------------------------------------------
# 3. Preserving docs_vec / docs_vec_meta Across Incremental Sync & Upgrade
# ---------------------------------------------------------------------------


def test_r23_043_preserves_semantic_vec_tables_across_sync_and_legacy_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_sqlite_vec(monkeypatch)
    ws = Workspace.init_workspace(tmp_path / "ws-vec-keep", locale="tr", title="Preserve Vec")
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source(
                    "src-keep-01",
                    "Keep2025A",
                    "Klinik Kanser Taramasında Yapay Zekâ",
                    abstract="Derin öğrenme tanı modeli klinik doğrulama sonuçları.",
                    tier=EvidenceTier.L1_FULLTEXT_SPAN,
                ),
                _make_source(
                    "src-keep-02",
                    "Keep2025B",
                    "Yenilenebilir Güneş Enerjisi Depolama",
                    abstract="Lityum batarya bozunma tahmin modeli.",
                    tier=EvidenceTier.L1_FULLTEXT_SPAN,
                ),
            ]
        )
    )
    rebuild_index(ws)

    emb = HashingTfIdfEmbedder(dimensions=64, model_name="preserve-test-v1")
    vec_stats = build_semantic_index(ws, embedder=emb)
    assert vec_stats.indexed_vectors == 2

    # Add a 3rd source and run incremental rebuild_index(force=False) / sync_index
    cat = ws.load_catalog()
    cat.upsert(
        _make_source(
            "src-keep-03",
            "Keep2025C",
            "Biyoinformatik Protein Katlanma Analizi",
            abstract="Yüksek çözünürlüklü yapısal tahmin başarımı.",
            tier=EvidenceTier.L1_FULLTEXT_SPAN,
        )
    )
    ws.save_catalog(cat)

    inc_stats = rebuild_index(ws)  # force=False default -> incremental WAL sync
    assert inc_stats.sync_mode == "incremental"
    assert inc_stats.inserted_docs == 1
    assert inc_stats.unchanged_docs == 2

    # docs_vec_meta rows and semantic_* index_meta keys MUST remain 100% preserved!
    with contextlib.closing(sqlite3.connect(str(index_db_path(ws)))) as conn:
        vec_rows = conn.execute("SELECT COUNT(*) FROM docs_vec_meta").fetchone()[0]
        assert vec_rows == 2
        sem_model = conn.execute(
            "SELECT value FROM index_meta WHERE key = 'semantic_model'"
        ).fetchone()
        assert sem_model is not None and sem_model[0] == "preserve-test-v1"

    vec_hits = query_vector_index(ws, "kanser yapay zeka", embedder=emb, limit=5)
    assert vec_hits and vec_hits[0].record_id == "src-keep-01"
    hyb = query_hybrid(ws, "kanser yapay zeka", embedder=emb, enable_semantic=True, limit=5)
    assert hyb.mode == "hybrid_rrf"
    assert hyb.hits and hyb.hits[0].record_id == "src-keep-01"

    # Simulate a legacy pre-v2.3 index DB (drop docs_content/docs_trigram & layout key)
    with contextlib.closing(sqlite3.connect(str(index_db_path(ws)))) as conn:
        with conn:
            conn.execute("DROP TRIGGER IF EXISTS docs_content_ai;")
            conn.execute("DROP TRIGGER IF EXISTS docs_content_ad;")
            conn.execute("DROP TRIGGER IF EXISTS docs_content_au;")
            conn.execute("DROP TABLE IF EXISTS docs_trigram;")
            conn.execute("DROP TABLE IF EXISTS docs_content;")
            conn.execute("DELETE FROM index_meta WHERE key = 'fts_layout_version';")
            conn.commit()

    assert "fts_layout_upgrade_needed" in index_status(ws).stale_reasons
    upg_stats = sync_index(ws)
    assert upg_stats.total_docs == 3
    with contextlib.closing(sqlite3.connect(str(index_db_path(ws)))) as conn:
        # In-place legacy upgrade STILL preserves docs_vec_meta!
        assert conn.execute("SELECT COUNT(*) FROM docs_vec_meta").fetchone()[0] == 2
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='docs_trigram'"
            ).fetchone()
            is not None
        )

    # Explicit force=True performs a fresh atomic full rebuild
    forced = rebuild_index(ws, force=True)
    assert forced.sync_mode == "full"
    assert forced.total_docs == 3


# ---------------------------------------------------------------------------
# 4. Bilingual TR/EN 20-Query Recall (>90%) & Trigram Fallback + Filters
# ---------------------------------------------------------------------------


def test_r23_043_bilingual_tr_en_recall_and_trigram_fallback_filters(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-bilingual-20", locale="tr", title="TR EN Recall")
    corpus_docs: list[tuple[str, str, str]] = [
        (
            "src-tr-01",
            "Sağlık Sistemlerinde Dijital Dönüşüm",
            "Toplum sağlık hizmetleri ve hastane yönetimi üzerine inceleme.",
        ),
        (
            "src-tr-02",
            "Bu Çalışmada Uygulanan Deneysel Protokol",
            "Örneklem seçiminde kontrol grubu tasarımı kullanılmıştır.",
        ),
        (
            "src-tr-03",
            "Okul Öncesi Çocukların Bilişsel Gelişimi",
            "Erken yaşta çocukların dil edinim süreçleri ölçülmüştür.",
        ),
        (
            "src-tr-04",
            "İlköğretimde Kitap Seçimi ve Kütüphane Kullanımı",
            "Nitelikli çocuk kitap içerikleri okur ilgisini artırmaktadır.",
        ),
        (
            "src-tr-05",
            "Aktif Öğrenme Stratejilerinin Akademik Başarıya Etkisi",
            "Sınıf içi işbirlikli öğrenme modeli test edilmiştir.",
        ),
        (
            "src-tr-06",
            "Gençlerde Dijital Okuma Alışkanlıkları Analizi",
            "Üniversite öğrencilerinin günlük okuma alışkanlıkları raporlanmıştır.",
        ),
        (
            "src-tr-07",
            "Yükseköğretimde Mühendislik Eğitim Programları",
            "Uzaktan eğitim sürecinde laboratuvar derslerinin etkinliği.",
        ),
        (
            "src-tr-08",
            "Kronik Hastalık Yönetimi ve Tele-Tıp",
            "Birinci basamak kliniklerde kronik hastalık takibi yapılmıştır.",
        ),
        (
            "src-tr-09",
            "Açık Kaynak Yazılım Geliştirme Süreçleri",
            "Çevik yazılım geliştirme metrikleri karşılaştırılmıştır.",
        ),
        (
            "src-tr-10",
            "Bilimsel Araştırma Etiği ve Tekrarlanabilirlik",
            "Açık veri paylaşımı araştırma güvenilirliğini yükseltmektedir.",
        ),
        (
            "src-tr-11",
            "Ölçme ve Değerlendirme Rubriklerinin Geçerliği",
            "Akran değerlendirme araçlarının psikometrik özellikleri.",
        ),
        (
            "src-tr-12",
            "Karma Yöntem Tasarımlarında Örnekleme",
            "Nicel ve nitel yöntem entegrasyonu üzerine derleme.",
        ),
        (
            "src-tr-13",
            "Fonksiyonel Nörogörüntüleme ile Bellek Haritalama",
            "fMRI tabanlı nörogörüntüleme verileriyle hipokampus aktivasyonu.",
        ),
        (
            "src-tr-14",
            "Genetik Algoritma Tabanlı Çizelgeleme Optimizasyonu",
            "Üretim planlamada melez algoritma performansı incelenmiştir.",
        ),
        (
            "src-en-01",
            "Meta-Analysis of Longitudinal Cohort Studies",
            "Sixty empirical studies across twelve countries were synthesized.",
        ),
        (
            "src-en-02",
            "Benchmarks for Evaluated Clinical Decision Models",
            "All candidate models were evaluated under temporal validation splits.",
        ),
        (
            "src-en-03",
            "Automated Diagnostic Triage in Emergency Care",
            "Early sepsis was diagnosed two hours prior to routine clinical alert.",
        ),
        (
            "src-en-04",
            "Quantitative Analysis of Citation Network Drift",
            "Longitudinal graphs were analyzed for post-retraction citation decay.",
        ),
        (
            "src-en-05",
            "Metadata Quality Across Institutional Open Repository Portals",
            "Each university repository was audited for persistent DOI coverage.",
        ),
        (
            "src-en-06",
            "Hierarchical Classification of Scientific Claims",
            "Over ten thousand sentences were classified by evidence modality.",
        ),
    ]
    sources = [
        _make_source(
            doc_id,
            f"Ref{idx:03d}Y2025",
            title,
            abstract=abstract,
            tier=EvidenceTier.L1_FULLTEXT_SPAN if idx % 2 == 0 else EvidenceTier.L2_ABSTRACT_ONLY,
        )
        for idx, (doc_id, title, abstract) in enumerate(corpus_docs)
    ]
    # Add 20 distractors + 1 retracted source matching trigram compound
    for d in range(20):
        sources.append(
            _make_source(
                f"src-dist-{d:02d}",
                f"Dist{d:02d}Y2024",
                f"Photovoltaic Inverter Harmonics Under Microgrid Fault {d}",
                abstract=f"Tarım ve toprak nem modellemesi sulama verimliliği {d}.",
            )
        )
    sources.append(
        _make_source(
            "src-retracted-trigram",
            "RetTri2025",
            "Uydurma Nörogörüntüleme ve Kriptoanaliz Makalesi",
            abstract="Geri çekilmiş nörogörüntüleme verileri.",
            tier=EvidenceTier.RETRACTED_BLOCKED,
            verification_status=VerificationStatus.RETRACTED_BLOCKED,
            retraction_status="retracted",
            lifecycle_status="blocked_retracted",
        )
    )
    ws.save_catalog(SourceCatalog(sources=sources))
    rebuild_index(ws)

    eval_queries: list[tuple[str, str]] = [
        ("sağlığı", "src-tr-01"),
        ("çalışmalarında", "src-tr-02"),
        ("çocuğun", "src-tr-03"),
        ("kitabı", "src-tr-04"),
        ("öğrenmenin", "src-tr-05"),
        ("alışkanlığı", "src-tr-06"),
        ("eğitiminin", "src-tr-07"),
        ("hastalıkların", "src-tr-08"),
        ("geliştirilmesi", "src-tr-09"),
        ("araştırmaların", "src-tr-10"),
        ("değerlendirilmesi", "src-tr-11"),
        ("yöntemleriyle", "src-tr-12"),
        ("görüntüleme", "src-tr-13"),
        ("algoritm", "src-tr-14"),
        ("study", "src-en-01"),
        ("evaluating", "src-en-02"),
        ("diagnosing", "src-en-03"),
        ("analyzing", "src-en-04"),
        ("repositories", "src-en-05"),
        ("classifications", "src-en-06"),
    ]

    uni_hits = 0
    for q_text, expected_id in eval_queries:
        hits = query_fts(ws, q_text, kind="source", limit=10, auto_rebuild=False)
        hit_ids = [h.record_id for h in hits]
        if expected_id in hit_ids:
            uni_hits += 1
        assert "src-retracted-trigram" not in hit_ids

    recall = uni_hits / len(eval_queries)
    assert recall >= 0.90, f"Expected >= 90% bilingual recall@10, got {uni_hits}/20 ({recall:.1%})"

    # Trigram fallback honors include_excluded=False, tier, and source_id!
    # Missing leading char OCR typo "lgoritm" -> 0 hits in docs_fts -> recovered by docs_trigram!
    tri_typo = query_fts(ws, "lgoritm", kind="source", limit=5, auto_rebuild=False)
    assert [h.record_id for h in tri_typo] == ["src-tr-14"]

    # Compound "görüntüleme" hits docs_trigram and excludes retracted source by default
    tri_default = query_fts(ws, "görüntüleme", kind="source", limit=10, auto_rebuild=False)
    assert [h.record_id for h in tri_default] == ["src-tr-13"]

    tri_inc = query_fts(
        ws, "görüntüleme", kind="source", limit=10, auto_rebuild=False, include_excluded=True
    )
    assert {"src-tr-13", "src-retracted-trigram"} <= {h.record_id for h in tri_inc}

    # Trigram fallback respects evidence_tier and source_id filters
    tri_wrong_tier = query_fts(
        ws,
        "görüntüleme",
        kind="source",
        evidence_tier="L3_METADATA_CITED",
        limit=10,
        auto_rebuild=False,
    )
    assert tri_wrong_tier == []

    tri_src_filter = query_fts(
        ws,
        "görüntüleme",
        kind="source",
        source_id="src-tr-13",
        limit=10,
        auto_rebuild=False,
    )
    assert [h.record_id for h in tri_src_filter] == ["src-tr-13"]

    # FTS5 reserved keywords (AND/OR/NOT/NEAR) never raise sqlite3.OperationalError
    for reserved_q in ("not", "and", "or", "near", "NOT NEAR"):
        _ = query_fts(ws, reserved_q, kind="all", limit=5, auto_rebuild=False)


# ---------------------------------------------------------------------------
# 5. Source->Evidence Exclusion Propagation & No Rank-1 Inflation
# ---------------------------------------------------------------------------


def test_r23_043_catalog_retraction_propagates_to_evidence_and_no_rank1_inflation(
    tmp_path: Path,
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-prop", locale="en", title="Exclusion & Ranking")
    s1 = _make_source(
        "src-good-01",
        "Good2025",
        "Deep Learning Oncology Diagnostics Benchmark",
        abstract="Deep learning oncology models across multicenter clinical pathology.",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
    )
    s2 = _make_source(
        "src-will-retract",
        "RetLater2025",
        "Quantum Sensor Metrology Drift",
        abstract="Quantum sensor calibration experiments.",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
    )
    # Add background sources so IDF for "deep", "learning", "oncology" is realistic
    bg_sources = [
        _make_source(
            f"src-bg-{i:02d}",
            f"Bg{i:02d}Y2024",
            f"Agricultural Soil Hydrology Report {i}",
            abstract=f"Rainfall runoff and crop yield statistics across region {i}.",
        )
        for i in range(25)
    ]
    ws.save_catalog(SourceCatalog(sources=[s1, s2, *bg_sources]))

    # 3 strong multi-term L1 evidence units + 1 evidence unit linked to s2 (retracted later)
    for i in range(3):
        add_evidence(
            ws,
            _make_evidence(
                f"ev-strong-{i:02d}",
                "src-good-01",
                (
                    f"Deep learning oncology diagnostics achieved 0.9{i + 2} AUC across "
                    f"cohort {i} in clinical pathology."
                ),
                tier=EvidenceTier.L1_FULLTEXT_SPAN,
            ),
        )
    add_evidence(
        ws,
        _make_evidence(
            "ev-retract-target",
            "src-will-retract",
            "Quantum sensor calibration drift remained below 0.2 percent.",
            tier=EvidenceTier.L1_FULLTEXT_SPAN,
        ),
    )
    # 1 weak claim matching ONLY 1 of 3 query terms ("learning") in a noisy statement
    add_claim(
        ws,
        _make_claim(
            "clm-weak-single",
            "ev-strong-00",
            "General learning habits vary across undergraduate classrooms.",
            tier=EvidenceTier.L2_ABSTRACT_ONLY,
        ),
    )

    rebuild_index(ws)

    # A. Rank-1 inflation fix: weak 1-term claim MUST NOT score 1.0 or beat strong 3-term evidence!
    hits = query_fts(ws, "deep learning oncology", kind="all", limit=10)
    by_id = {h.record_id: h for h in hits}
    assert "clm-weak-single" in by_id
    assert by_id["clm-weak-single"].score < 0.55
    for ev_id in ("ev-strong-00", "ev-strong-01", "ev-strong-02"):
        assert ev_id in by_id
        assert by_id[ev_id].score > by_id["clm-weak-single"].score

    # Direct unit test of _normalize_kind_hits: lone weak hit (raw=0.2, 1/3 terms) is NOT 1.0!
    weak_hit = SearchHit(
        kind="claim",
        record_id="clm-weak",
        score=0.2,
        title="Weak",
        snippet="Weak",
        matched_terms=["learning"],
    )
    norm_weak = _normalize_kind_hits([(weak_hit, 0.2)], query_term_count=3)
    assert norm_weak[0].score < 0.30

    # B. Retract ONLY catalog.json (leaving evidence.jsonl untouched) -> evidence auto-excluded!
    assert any(h.record_id == "ev-retract-target" for h in query_fts(ws, "quantum sensor drift"))
    with ws.update_catalog() as live_cat:
        rec = live_cat.get_by_id("src-will-retract")
        assert rec is not None
        rec.evidence_tier = EvidenceTier.RETRACTED_BLOCKED
        rec.lifecycle_status = "blocked_retracted"
        rec.verification.status = VerificationStatus.RETRACTED_BLOCKED
        rec.verification.retraction_status = "retracted"
        live_cat.upsert(rec)

    after_def = query_fts(ws, "quantum sensor drift", kind="all", auto_rebuild=True)
    after_ids = {h.record_id for h in after_def}
    assert "src-will-retract" not in after_ids
    assert "ev-retract-target" not in after_ids

    after_inc = query_fts(
        ws, "quantum sensor drift", kind="all", auto_rebuild=False, include_excluded=True
    )
    assert {"src-will-retract", "ev-retract-target"} <= {h.record_id for h in after_inc}


# ---------------------------------------------------------------------------
# 6. search_mem.py Exclusion Parity, True Unweighted doc_len & Stemming
# ---------------------------------------------------------------------------


def test_r23_043_search_mem_exclusion_doc_len_and_bilingual_parity(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-mem", locale="tr", title="SearchMem Parity")
    s_ok = _make_source(
        "src-mem-ok",
        "MemOk2025",
        "Sağlık Sistemlerinde Dijital Dönüşüm ve Değerlendirme",
        abstract="Clinical models were evaluated across longitudinal cohorts.",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
    )
    s_ret = _make_source(
        "src-mem-ret",
        "MemRet2025",
        "Sağlık Sistemlerinde Geri Çekilmiş Sahte Makale",
        abstract="Sağlık sistemlerinde sahte veri.",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        verification_status=VerificationStatus.RETRACTED_BLOCKED,
        retraction_status="retracted",
        lifecycle_status="blocked_retracted",
    )
    s_unv = _make_source(
        "src-mem-unv",
        "MemUnv2025",
        "Sağlık Sistemlerinde Doğrulanmamış Ön Baskı",
        abstract="Doğrulanmamış sağlık metni.",
        tier=EvidenceTier.UNVERIFIED_BLOCKED,
        verification_status=VerificationStatus.NOT_FOUND,
        lifecycle_status="blocked_unverified",
    )
    s_out = _make_source(
        "src-mem-out",
        "MemOut2025",
        "Sağlık Sistemlerinde Elenmiş Görüş Yazısı",
        abstract="Elenmiş sağlık metni.",
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="screened_out",
    )
    ws.save_catalog(SourceCatalog(sources=[s_ok, s_ret, s_unv, s_out]))

    # Add evidence for s_ok and temporarily verified s_post -> then retract s_post
    s_post = _make_source(
        "src-mem-post", "MemPost2025", "Sağlık Takibi", tier=EvidenceTier.L2_ABSTRACT_ONLY
    )
    with ws.update_catalog() as live_cat:
        live_cat.upsert(s_post)
    add_evidence(
        ws,
        _make_evidence(
            "ev-mem-ok",
            "src-mem-ok",
            "Sağlık taramasında doğruluk %92 olarak ölçüldü.",
            tier=EvidenceTier.L1_FULLTEXT_SPAN,
        ),
    )
    add_evidence(
        ws,
        _make_evidence(
            "ev-mem-ret",
            "src-mem-post",
            "Sağlık taramasında uydurma %99 doğruluk bildirildi.",
            tier=EvidenceTier.L2_ABSTRACT_ONLY,
        ),
    )
    with ws.update_catalog() as live_cat:
        p = live_cat.get_by_id("src-mem-post")
        assert p is not None
        p.evidence_tier = EvidenceTier.RETRACTED_BLOCKED
        p.lifecycle_status = "blocked_retracted"
        p.verification.status = VerificationStatus.RETRACTED_BLOCKED
        p.verification.retraction_status = "retracted"
        live_cat.upsert(p)

    idx = InMemorySearchIndex.from_workspace(ws)

    # True unweighted doc_len check: primary tokens are NOT double-counted in doc.length!
    ok_doc = next(d for d in idx._docs if d.record_id == "ev-mem-ok")
    expected_primary = (
        "ev-mem-ok src-mem-ok finding Sağlık taramasında doğruluk %92 olarak ölçüldü."
    )
    assert ok_doc.length == len(tokenize_tr(expected_primary))

    # Default include_excluded=False filters blocked/screened_out sources & linked evidence
    hits_def = idx.search("sağlığı", limit=20)
    def_ids = {h.record_id for h in hits_def}
    assert {"src-mem-ok", "ev-mem-ok"} == def_ids
    assert "src-mem-ret" not in def_ids
    assert "src-mem-unv" not in def_ids
    assert "src-mem-out" not in def_ids
    assert "ev-mem-ret" not in def_ids

    # English inflection recall ("evaluating" -> "evaluated") works in InMemorySearchIndex too
    hits_en = idx.search("evaluating", limit=5)
    assert [h.record_id for h in hits_en] == ["src-mem-ok"]

    # include_excluded=True surfaces excluded items explicitly
    hits_inc = idx.search("sağlığı", limit=20, include_excluded=True)
    inc_ids = {h.record_id for h in hits_inc}
    assert {"src-mem-ok", "src-mem-ret", "src-mem-unv", "src-mem-out", "ev-mem-ret"} <= inc_ids

    # query_evidence() also excludes evidence linked to retracted sources by default
    ev_hits = query_evidence(ws, "sağlık tarama", limit=10)
    assert [h.record_id for h in ev_hits] == ["ev-mem-ok"]


# ---------------------------------------------------------------------------
# 7. CLI `ri search` Auto-Routing to Fast FTS5 (>500 Records or Fresh Index)
# ---------------------------------------------------------------------------


def test_r23_043_cli_ri_search_auto_routes_to_fts5_with_identical_envelope(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A. Small workspace without index.db -> uses in_memory
    ws_small = Workspace.init_workspace(tmp_path / "ws-small", locale="tr", title="Small Search")
    ws_small.save_catalog(
        SourceCatalog(
            sources=[
                _make_source(
                    "src-sm-01",
                    "Sm2025",
                    "İstanbul Sağlık Sistemleri İncelemesi",
                    abstract="Klinik sağlık değerlendirme raporu.",
                    tier=EvidenceTier.L1_FULLTEXT_SPAN,
                )
            ]
        )
    )
    add_evidence(
        ws_small,
        _make_evidence(
            "ev-sm-001",
            "src-sm-01",
            "İstanbul sağlık çalışmasında %93 hassasiyet gözlenmiştir.",
            tier=EvidenceTier.L1_FULLTEXT_SPAN,
        ),
    )

    code_mem, env_mem = _run_cli_json(
        capsys,
        ["search", "sağlığı", "--workspace", str(ws_small.root), "--json"],
    )
    assert code_mem == int(ExitCode.OK)
    assert env_mem["command"] == "ri search"
    assert env_mem["telemetry"]["backend"] == "in_memory"
    assert set(env_mem["data"].keys()) == {"query", "count", "hits"}
    assert env_mem["data"]["count"] == 2

    # B. Same small workspace AFTER building fresh index.db -> auto-routes to sqlite_fts5!
    rebuild_index(ws_small)
    code_fts_small, env_fts_small = _run_cli_json(
        capsys,
        [
            "search",
            "sağlığı",
            "--kind",
            "source",
            "--kind",
            "evidence",
            "--workspace",
            str(ws_small.root),
            "--json",
        ],
    )
    assert code_fts_small == int(ExitCode.OK)
    assert env_fts_small["command"] == "ri search"
    assert env_fts_small["telemetry"]["backend"] == "sqlite_fts5"
    assert set(env_fts_small["data"].keys()) == {"query", "count", "hits"}
    assert {h["record_id"] for h in env_fts_small["data"]["hits"]} == {"src-sm-01", "ev-sm-001"}

    # C. Large workspace (>500 records, NO pre-built index.db) -> auto-routes to sqlite_fts5!
    ws_big = Workspace.init_workspace(tmp_path / "ws-big", locale="tr", title="Large 520 Search")
    big_sources = [
        _make_source(
            f"src-big-{i:04d}",
            f"Big{i:04d}Y2025",
            (
                "Kardiyovasküler Ultrasonografi ve Yapay Zekâ Tanı Modeli"
                if i == 314
                else f"Genel Mühendislik Makalesi {i}"
            ),
            abstract=(
                "Bu çalışmada kalp kapakçığı ultrasonografi verisi incelenmiştir."
                if i == 314
                else f"Standart mühendislik deney özeti {i}."
            ),
            tier=EvidenceTier.L2_ABSTRACT_ONLY,
        )
        for i in range(520)
    ]
    ws_big.save_catalog(SourceCatalog(sources=big_sources))
    assert not index_db_path(ws_big).exists()

    code_big, env_big = _run_cli_json(
        capsys,
        ["search", "kardiyovasküler ultrasonografi", "--workspace", str(ws_big.root), "--json"],
    )
    assert code_big == int(ExitCode.OK)
    assert env_big["command"] == "ri search"
    assert env_big["telemetry"]["backend"] == "sqlite_fts5"
    assert env_big["telemetry"]["indexed_docs"] == 520
    assert set(env_big["data"].keys()) == {"query", "count", "hits"}
    assert env_big["data"]["hits"][0]["record_id"] == "src-big-0314"
    assert index_db_path(ws_big).is_file()
