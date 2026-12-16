"""Offline tests for opt-in sqlite-vec hybrid RRF semantic search (ADR-008)."""

from __future__ import annotations

import json
import math
import sqlite3
import sys
import types
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from research_intel.cli.app import main as cli_main
from research_intel.core.workspace import Workspace
from research_intel.index import (
    DEFAULT_RRF_K,
    SEMANTIC_DOC_THRESHOLD,
    SEMANTIC_FALLBACK_CODE,
    SEMANTIC_PASSAGE_THRESHOLD,
    CallableEmbedder,
    Embedder,
    HashingTfIdfEmbedder,
    OptionalSemanticDependencyError,
    build_semantic_index,
    cosine_similarity,
    deserialize_float32,
    index_db_path,
    is_sqlite_vec_available,
    query_fts,
    query_hybrid,
    query_vector_index,
    rebuild_index,
    reciprocal_rank_fusion,
    semantic_vec,
    serialize_float32,
    should_enable_semantic,
)
from research_intel.knowledge.search_mem import SearchHit
from research_intel.schemas import (
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EvidenceTier,
    ExitCode,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    VerificationStatus,
)


def _make_source(
    source_id: str,
    citekey: str,
    title: str,
    *,
    abstract: str,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    year: int = 2025,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family="Yilmaz", given="A.")],
            issued=CslIssued(date_parts=[[year]]),
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(doi=f"10.1000/{citekey.lower()}"),
        evidence_tier=tier,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            reconciliation_score=0.98,
            retraction_status="clean",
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


def _build_bilingual_workspace(tmp_path: Path) -> Workspace:
    ws = Workspace.init_workspace(tmp_path / "ws-bilingual", locale="tr", title="TR-EN Hibrit")
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source(
                    "src-en-oncology",
                    "Smith2025Oncology",
                    "Deep Learning Transformers for Clinical Oncology Diagnostics",
                    abstract=(
                        "Artificial intelligence deep learning models detect early cancer "
                        "lesions across clinical pathology slides with high sensitivity."
                    ),
                    tier=EvidenceTier.L1_FULLTEXT_SPAN,
                ),
                _make_source(
                    "src-tr-bilingual",
                    "Demir2025Kanser",
                    "Klinik Kanser Taramasında Yapay Zekâ ve Derin Öğrenme",
                    abstract=(
                        "İstanbul hastane verilerinde derin öğrenme ile kanser tanı başarımı "
                        "değerlendirilmiştir."
                    ),
                    tier=EvidenceTier.L1_FULLTEXT_SPAN,
                ),
                _make_source(
                    "src-tr-decoy",
                    "Kaya2024Deniz",
                    "Derin Deniz Oşinografi Ölçümleri ve Akıntı Modellemesi",
                    abstract="Derin su katmanlarında tuzluluk ve sıcaklık profili incelenmiştir.",
                    tier=EvidenceTier.L1_FULLTEXT_SPAN,
                ),
                _make_source(
                    "src-en-solar",
                    "Brown2024Solar",
                    "Grid-Scale Photovoltaic Storage Dispatch Optimization",
                    abstract="Battery degradation models for renewable solar microgrids.",
                    tier=EvidenceTier.L2_ABSTRACT_ONLY,
                ),
            ]
        )
    )
    rebuild_index(ws)
    return ws


# ---------------------------------------------------------------------------
# 1. Lazy Import & Threshold Advisor (ADR-008)
# ---------------------------------------------------------------------------


def test_sqlite_vec_lazy_import_and_threshold_advisor(monkeypatch: pytest.MonkeyPatch) -> None:
    # Core import MUST never load sqlite_vec eagerly
    assert "sqlite_vec" not in sys.modules
    monkeypatch.setattr(semantic_vec, "is_sqlite_vec_available", lambda: False)
    assert is_sqlite_vec_available() in {True, False}

    # Below thresholds -> stay on FTS5 / in-memory
    low = should_enable_semantic(500, 10_000, cross_lingual_gap=False)
    assert low.recommended is False
    assert low.doc_threshold == SEMANTIC_DOC_THRESHOLD == 2000
    assert low.passage_threshold == SEMANTIC_PASSAGE_THRESHOLD == 50_000
    assert low.remediation is None

    # Exact boundary (2000 docs, 50_000 passages) -> still NOT exceeded (strict >)
    boundary = should_enable_semantic(2000, 50_000, cross_lingual_gap=False)
    assert boundary.recommended is False

    # >2,000 docs triggers opt-in recommendation
    over_docs = should_enable_semantic(2001, 0, cross_lingual_gap=False)
    assert over_docs.recommended is True
    assert any("doc_count_exceeded" in r for r in over_docs.reasons)
    assert over_docs.remediation is not None and "uv sync --extra semantic" in over_docs.remediation

    # >50,000 passages triggers opt-in recommendation
    over_passages = should_enable_semantic(120, 50_001, cross_lingual_gap=False)
    assert over_passages.recommended is True
    assert any("passage_count_exceeded" in r for r in over_passages.reasons)

    # Explicit TR<->EN cross-lingual conceptual gap triggers opt-in even on small corpus
    xling = should_enable_semantic(80, 1200, cross_lingual_gap=True)
    assert xling.recommended is True
    assert "cross_lingual_gap_declared" in xling.reasons

    with pytest.raises(ValueError, match="non-negative"):
        should_enable_semantic(-1, 0)


# ---------------------------------------------------------------------------
# 2. Pluggable Embedder Protocol & Float32 Serialization
# ---------------------------------------------------------------------------


def test_embedder_protocol_hashing_determinism_and_callable_hook() -> None:
    emb = HashingTfIdfEmbedder(dimensions=64)
    assert isinstance(emb, Embedder)
    assert emb.dimensions == 64

    emb.fit(["İstanbul derin öğrenme", "Ankara istatistik çalışması"])
    v1 = emb.embed(["İstanbul Öğrenme"])[0]
    v2 = emb.embed(["istanbul ogrenme"])[0]
    assert len(v1) == 64
    # Turkish İ/i/I/ı ASCII folding makes vectors bit-for-bit identical
    assert v1 == v2
    assert math.isclose(float(np.linalg.norm(v1)), 1.0, abs_tol=1e-5)

    # Float32 serialization round-trip + cosine self-similarity == 1.0
    blob = serialize_float32(v1)
    assert len(blob) == 64 * 4
    arr = deserialize_float32(blob)
    assert math.isclose(cosine_similarity(arr, arr), 1.0, abs_tol=1e-6)

    # Custom external/local hook via CallableEmbedder
    def _custom_fn(texts: Sequence[str]) -> list[list[float]]:
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    hook = CallableEmbedder(_custom_fn, dimensions=4, model_name="custom-test-v1")
    assert isinstance(hook, Embedder)
    assert hook.embed(["a", "b"]) == [[1.0, 0.0, 0.0, 0.0], [1.0, 0.0, 0.0, 0.0]]

    bad_hook = CallableEmbedder(lambda ts: [[1.0, 2.0] for _ in ts], dimensions=4)
    with pytest.raises(ValueError, match="expected 4"):
        bad_hook.embed(["a"])


# ---------------------------------------------------------------------------
# 3. Deterministic Reciprocal Rank Fusion (RRF)
# ---------------------------------------------------------------------------


def test_reciprocal_rank_fusion_exact_math_and_tie_determinism() -> None:
    def _hit(rec_id: str, score: float, terms: list[str] | None = None) -> SearchHit:
        return SearchHit(
            kind="source",
            record_id=rec_id,
            score=score,
            title=f"Title {rec_id}",
            snippet=f"Snippet {rec_id}",
            source_id=rec_id,
            evidence_tier="L1_FULLTEXT_SPAN",
            matched_terms=list(terms or []),
        )

    fts_hits = [_hit("src-a", 4.2, ["istanbul"]), _hit("src-b", 3.1, ["derin"]), _hit("src-c", 2.0)]
    vec_hits = [_hit("src-b", 0.95), _hit("src-d", 0.91), _hit("src-a", 0.85)]

    fused = reciprocal_rank_fusion(fts_hits, vec_hits, k=DEFAULT_RRF_K)
    # Exact analytical RRF scores (k=60):
    # src-b: FTS #2 (1/62) + Vec #1 (1/61) = 0.03252247...
    # src-a: FTS #1 (1/61) + Vec #3 (1/63) = 0.03226646...
    # src-d: Vec #2 (1/62) = 0.01612903...
    # src-c: FTS #3 (1/63) = 0.01587302...
    assert [h.record_id for h in fused] == ["src-b", "src-a", "src-d", "src-c"]
    assert math.isclose(fused[0].score, 1 / 62 + 1 / 61, abs_tol=1e-7)
    assert math.isclose(fused[1].score, 1 / 61 + 1 / 63, abs_tol=1e-7)
    assert math.isclose(fused[2].score, 1 / 62, abs_tol=1e-7)
    assert math.isclose(fused[3].score, 1 / 63, abs_tol=1e-7)
    assert fused[0].matched_terms == ["derin"]
    assert fused[1].matched_terms == ["istanbul"]

    # Deterministic tie-breaking: src-x (#1 in FTS only) and src-y (#1 in Vec only) tie at 1/61
    tied = reciprocal_rank_fusion([_hit("src-y", 2.0)], [_hit("src-x", 0.9)], k=60)
    assert [h.record_id for h in tied] == ["src-x", "src-y"]
    assert tied[0].score == tied[1].score

    # Limit and validation
    assert len(reciprocal_rank_fusion(fts_hits, vec_hits, k=60, limit=2)) == 2
    with pytest.raises(ValueError, match="k must be >= 1"):
        reciprocal_rank_fusion(fts_hits, vec_hits, k=0)


# ---------------------------------------------------------------------------
# 4. Graceful Fallback When sqlite-vec Is Missing
# ---------------------------------------------------------------------------


def test_query_hybrid_graceful_fallback_when_sqlite_vec_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _build_bilingual_workspace(tmp_path)
    monkeypatch.setattr(semantic_vec, "is_sqlite_vec_available", lambda: False)

    # Direct build raises clear OptionalSemanticDependencyError
    with pytest.raises(OptionalSemanticDependencyError, match="uv sync --extra semantic"):
        build_semantic_index(ws, embedder=HashingTfIdfEmbedder(dimensions=32))

    # enable_semantic=False -> clean FTS5-only mode, zero warnings
    fts_only = query_hybrid(ws, "kanser derin öğrenme", enable_semantic=False)
    assert fts_only.mode == "fts5_only"
    assert fts_only.semantic_requested is False
    assert fts_only.semantic_used is False
    assert fts_only.warning_code is None
    assert fts_only.hits and fts_only.hits[0].record_id == "src-tr-bilingual"

    # enable_semantic=True without sqlite-vec -> graceful fallback to FTS5 with structured warning
    fb = query_hybrid(ws, "kanser derin öğrenme", enable_semantic=True)
    assert fb.mode == "fts5_fallback"
    assert fb.semantic_requested is True
    assert fb.semantic_used is False
    assert fb.warning_code == SEMANTIC_FALLBACK_CODE
    assert fb.remediation is not None and "uv sync --extra semantic" in fb.remediation
    assert [h.record_id for h in fb.hits] == [h.record_id for h in fts_only.hits]


# ---------------------------------------------------------------------------
# 5. Mocked sqlite-vec Hybrid Ranking Improvement on TR<->EN Synonym Query
# ---------------------------------------------------------------------------


def test_mocked_sqlite_vec_hybrid_improves_tr_en_synonym_retrieval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _build_bilingual_workspace(tmp_path)

    # Inject a lightweight mocked sqlite_vec module (zero external wheel required on Py 3.14)
    load_calls: list[sqlite3.Connection] = []
    fake_sqlite_vec = types.ModuleType("sqlite_vec")
    fake_sqlite_vec.load = lambda conn: load_calls.append(conn)  # type: ignore[attr-defined]
    fake_sqlite_vec.serialize_float32 = serialize_float32  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlite_vec", fake_sqlite_vec)
    monkeypatch.setattr(semantic_vec, "is_sqlite_vec_available", lambda: True)

    bilingual_embedder = HashingTfIdfEmbedder(
        dimensions=128,
        ngram_range=(3, 4),
        concept_aliases={
            "derin": "deep",
            "ogrenme": "learning",
            "kanser": "cancer",
            "oncology": "cancer",
            "klinik": "clinical",
            "yapay": "artificial",
            "zeka": "intelligence",
            "taramasinda": "diagnostics",
        },
        model_name="bilingual-tr-en-hash-v1",
    )

    # Baseline FTS5-only on Turkish query "kanser yapay zeka" (zero English lexical overlap):
    # retrieves only the Turkish paper and completely misses the English oncology paper!
    fts_baseline = query_fts(ws, "kanser yapay zeka", kind="source", limit=10)
    fts_ids = [h.record_id for h in fts_baseline]
    assert fts_ids == ["src-tr-bilingual"]
    assert "src-en-oncology" not in fts_ids

    # Build vector index and run hybrid RRF query
    vec_stats = build_semantic_index(ws, embedder=bilingual_embedder)
    assert vec_stats.indexed_vectors == 4
    assert vec_stats.dimensions == 128
    assert vec_stats.embedder_model == "bilingual-tr-en-hash-v1"
    assert len(load_calls) >= 1
    assert index_db_path(ws).is_file()

    # Pure vector query bridges TR<->EN concepts and ranks BOTH oncology papers in top 2
    vec_hits = query_vector_index(
        ws,
        "derin öğrenme kanser",
        embedder=bilingual_embedder,
        kind="source",
        limit=5,
    )
    vec_ids = [h.record_id for h in vec_hits]
    assert set(vec_ids[:2]) == {"src-tr-bilingual", "src-en-oncology"}

    # Hybrid RRF improves TR<->EN recall from 1/2 (FTS5) to 2/2 (top-2 both oncology papers!)
    hybrid = query_hybrid(
        ws,
        "kanser yapay zeka",
        embedder=bilingual_embedder,
        enable_semantic=True,
        kind="source",
        evidence_tier="L1_FULLTEXT_SPAN",
        limit=5,
    )
    assert hybrid.mode == "hybrid_rrf"
    assert hybrid.semantic_used is True
    assert hybrid.warning_code is None
    assert hybrid.vec_count >= 2

    hybrid_ids = [h.record_id for h in hybrid.hits]
    assert hybrid_ids[:2] == ["src-tr-bilingual", "src-en-oncology"]
    # L2_ABSTRACT_ONLY solar paper filtered out by SQL evidence_tier filter
    assert "src-en-solar" not in hybrid_ids
    # Oceanography decoy is never ahead of the English oncology paper
    if "src-tr-decoy" in hybrid_ids:
        assert hybrid_ids.index("src-en-oncology") < hybrid_ids.index("src-tr-decoy")

    # When sqlite_vec is available but no embedder is passed -> graceful fallback
    no_emb_fb = query_hybrid(ws, "derin öğrenme kanser", embedder=None, enable_semantic=True)
    assert no_emb_fb.mode == "fts5_fallback"
    assert no_emb_fb.warning_code == SEMANTIC_FALLBACK_CODE


# ---------------------------------------------------------------------------
# 6. CLI Round-Trip: `ri index query --semantic --json`
# ---------------------------------------------------------------------------


def test_cli_index_query_semantic_flag_roundtrip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _build_bilingual_workspace(tmp_path)
    monkeypatch.setattr(semantic_vec, "is_sqlite_vec_available", lambda: False)

    # Default (no --semantic) stays FTS5-only with zero warnings
    code, fts_resp = _run_cli_json(
        capsys,
        [
            "index",
            "query",
            "kanser derin öğrenme",
            "--kind",
            "source",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert fts_resp["data"]["mode"] == "fts5_only"
    assert fts_resp["data"]["semantic_requested"] is False
    assert fts_resp["data"]["semantic_used"] is False
    assert fts_resp["warnings"] == []
    assert fts_resp["data"]["hits"][0]["record_id"] == "src-tr-bilingual"

    # With --semantic when sqlite-vec missing -> exit 0, graceful fallback + structured warning
    code, sem_resp = _run_cli_json(
        capsys,
        [
            "index",
            "query",
            "kanser derin öğrenme",
            "--kind",
            "source",
            "--semantic",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert sem_resp["ok"] is True
    assert sem_resp["data"]["mode"] == "fts5_fallback"
    assert sem_resp["data"]["semantic_requested"] is True
    assert sem_resp["data"]["semantic_used"] is False
    assert any(w["code"] == SEMANTIC_FALLBACK_CODE for w in sem_resp["warnings"])
    assert sem_resp["data"]["hits"][0]["record_id"] == "src-tr-bilingual"
