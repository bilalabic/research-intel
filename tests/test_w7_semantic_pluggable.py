"""Wave 7 offline tests for R23-063: pluggable dense embedders & full-text passage chunking.

Covers:
1. Lazy zero-import hygiene (fresh subprocess verifies ``model2vec``, ``fastembed``, and
   ``sqlite_vec`` are never imported at module load time or by availability probes).
2. ``Model2VecEmbedder`` & ``FastEmbedEmbedder`` adapters: ``Embedder`` protocol parity,
   pre-loaded offline fakes, lazy mocked package loading, L2 normalization, overflow/underflow
   safety, fixed dimensionality enforcement, NaN/Inf rejection, and
   ``OptionalSemanticDependencyError`` when optional packages are absent.
3. ``resolve_embedder()`` across ``auto``, ``lsa``, ``hashing``, ``model2vec``, ``fastembed``,
   strict vs graceful ``SEMANTIC_EMBEDDER_FALLBACK`` warning, and zero surprise downloads.
4. ``PassageChunk`` & ``chunk_fulltext_passages()`` boundary preference, Turkish diacritic
   preservation, exact slice traceability, overlap invariants, ``max_chunks`` cap, and
   invalid-parameter fail-closed validation.
5. ``kind='passage'`` semantic indexing (``index_passages_semantic`` & opt-in
   ``build_semantic_index(..., include_passages=True)``), retrieval via ``query_vector_index``
   and ``query_hybrid``, and strict fail-closed isolation of ``RETRACTED_BLOCKED``,
   ``UNVERIFIED_BLOCKED``, ``screened_out``, unknown sources, and post-index retractions.
"""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
import subprocess
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from pydantic import ValidationError

from research_intel.core.io_utils import write_text_utf8
from research_intel.core.workspace import Workspace
from research_intel.index import semantic_vec
from research_intel.index.semantic_vec import (
    DEFAULT_FASTEMBED_MODEL,
    DEFAULT_MODEL2VEC_MODEL,
    SEMANTIC_EMBEDDER_FALLBACK_CODE,
    Embedder,
    FastEmbedEmbedder,
    HashingTfIdfEmbedder,
    HybridSearchResult,
    LsaTfIdfEmbedder,
    Model2VecEmbedder,
    OptionalSemanticDependencyError,
    PassageChunk,
    PassageSearchHit,
    TruncatedSvdLsaEmbedder,
    build_semantic_index,
    chunk_fulltext_passages,
    index_db_path,
    index_passages_semantic,
    is_fastembed_available,
    is_model2vec_available,
    query_hybrid,
    query_vector_index,
    reciprocal_rank_fusion,
    resolve_embedder,
    serialize_float32,
)
from research_intel.index.sqlite_fts import rebuild_index
from research_intel.knowledge.search_mem import SearchHit
from research_intel.schemas import (
    CslAuthor,
    CslIssued,
    CslItem,
    EvidenceTier,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    VerificationStatus,
)


def _install_fake_sqlite_vec(monkeypatch: pytest.MonkeyPatch) -> list[sqlite3.Connection]:
    load_calls: list[sqlite3.Connection] = []
    fake_mod = types.ModuleType("sqlite_vec")
    fake_mod.load = lambda conn: load_calls.append(conn)  # type: ignore[attr-defined]
    fake_mod.serialize_float32 = serialize_float32  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlite_vec", fake_mod)
    monkeypatch.setattr(semantic_vec, "is_sqlite_vec_available", lambda: True)
    return load_calls


def _make_source(
    source_id: str,
    citekey: str,
    title: str,
    *,
    abstract: str = "Empirical study abstract.",
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    verification_status: VerificationStatus = VerificationStatus.VERIFIED,
    retraction_status: str = "clean",
    lifecycle_status: str = "verified",
    pdf_sha256: str | None = None,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family="Demir", given="E.")],
            issued=CslIssued(date_parts=[[2026]]),
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(doi=f"10.1000/{citekey.lower()}"),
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
            pdf_sha256=pdf_sha256,
            ingest_method="oa_api" if pdf_sha256 else "abstract_only",
        ),
    )


class _DeterministicBagModel:
    """Offline fake dense model projecting keyword axes into non-unit float vectors."""

    def __init__(self, *, dim: int = 4, scale: float = 5.0) -> None:
        self.dim = dim
        self._scale = scale
        self.calls: list[list[str]] = []

    def _vec(self, text: str) -> np.ndarray:
        low = text.casefold()
        v = np.zeros(self.dim, dtype=np.float32)
        if any(k in low for k in ("kanser", "oncology", "tümör", "tumor", "klinik")):
            v[0] += 3.0
        if any(k in low for k in ("genom", "biyobelirteç", "biomarker", "sekans")):
            v[1] += 4.0
        if any(k in low for k in ("güneş", "solar", "batarya", "mikro")):
            v[2] += 3.5
        if any(k in low for k in ("deprem", "sismik", "fay", "seismic")):
            v[3] += 2.5
        if float(np.linalg.norm(v)) == 0.0:
            v[0] = 1.0
        return v * np.float32(self._scale)

    def encode(self, texts: list[str]) -> np.ndarray:
        self.calls.append(list(texts))
        return np.vstack([self._vec(t) for t in texts])

    def embed(self, texts: list[str]) -> Iterator[np.ndarray]:
        self.calls.append(list(texts))
        for text in texts:
            yield self._vec(text)


# ---------------------------------------------------------------------------
# 1. Zero-Import Lazy Hygiene (Subprocess + In-Process)
# ---------------------------------------------------------------------------


def test_lazy_zero_import_of_optional_ml_and_vec_packages() -> None:
    code = (
        "import json, sys\n"
        "import research_intel.index.semantic_vec as sv\n"
        "before = {p: (p in sys.modules) for p in ('model2vec', 'fastembed', 'sqlite_vec')}\n"
        "avail = {\n"
        "    'model2vec': sv.is_model2vec_available(),\n"
        "    'fastembed': sv.is_fastembed_available(),\n"
        "    'sqlite_vec': sv.is_sqlite_vec_available(),\n"
        "}\n"
        "after = {p: (p in sys.modules) for p in ('model2vec', 'fastembed', 'sqlite_vec')}\n"
        "print(json.dumps({'before': before, 'avail': avail, 'after': after}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["before"] == {"model2vec": False, "fastembed": False, "sqlite_vec": False}
    assert payload["after"] == {"model2vec": False, "fastembed": False, "sqlite_vec": False}
    assert all(isinstance(v, bool) for v in payload["avail"].values())


def test_availability_probes_handle_blocked_sys_modules_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "model2vec", None)
    monkeypatch.setitem(sys.modules, "fastembed", None)
    assert is_model2vec_available() is False
    assert is_fastembed_available() is False


# ---------------------------------------------------------------------------
# 2. Model2VecEmbedder & FastEmbedEmbedder Offline Adapters
# ---------------------------------------------------------------------------


def test_model2vec_embedder_fake_normalization_dim_and_nan_inf_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Works completely offline with pre-loaded fake model even when model2vec is uninstalled.
    monkeypatch.setattr(semantic_vec, "is_model2vec_available", lambda: False)
    fake_model = _DeterministicBagModel(dim=4, scale=10.0)
    emb = Model2VecEmbedder(model_name="offline/m2v-test", model=fake_model)
    assert isinstance(emb, Embedder)
    assert emb.model_name == "offline/m2v-test"
    assert emb.dimensions == 4
    assert emb.embed([]) == []

    vecs = emb.embed(["Klinik kanser biyobelirteç", "Güneş batarya optimizasyonu"])
    assert len(vecs) == 2
    for vec in vecs:
        assert len(vec) == 4
        assert math.isclose(float(np.linalg.norm(vec)), 1.0, abs_tol=1e-6)

    # Zero vector stays finite all-zeros; huge scale normalizes without float64 overflow.
    class _EdgeModel:
        def encode(self, texts: list[str]) -> list[list[float]]:
            out: list[list[float]] = []
            for t in texts:
                if t == "zero":
                    out.append([0.0, 0.0, 0.0])
                else:
                    out.append([3e200, 4e200, 0.0])
            return out

    edge_emb = Model2VecEmbedder(model=_EdgeModel(), dimensions=3)
    v_zero, v_huge = edge_emb.embed(["zero", "huge"])
    assert v_zero == [0.0, 0.0, 0.0]
    assert math.isclose(v_huge[0], 0.6, abs_tol=1e-6)
    assert math.isclose(v_huge[1], 0.8, abs_tol=1e-6)

    # Reject NaN, +Inf, -Inf, dimension mismatch, and wrong vector count.
    class _BadModel:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        def encode(self, _texts: list[str]) -> Any:
            return self._payload

    for bad_vec in ([math.nan, 1.0, 0.0], [math.inf, 1.0, 0.0], [-math.inf, 1.0, 0.0]):
        bad_emb = Model2VecEmbedder(model=_BadModel([bad_vec]), dimensions=3)
        with pytest.raises(ValueError, match="Non-finite"):
            bad_emb.embed(["x"])

    dim_mismatch = Model2VecEmbedder(model=_BadModel([[1.0, 2.0]]), dimensions=3)
    with pytest.raises(ValueError, match="expected 3"):
        dim_mismatch.embed(["x"])

    wrong_count = Model2VecEmbedder(model=_BadModel([[1.0, 2.0, 3.0]]), dimensions=3)
    with pytest.raises(ValueError, match="returned 1 vector"):
        wrong_count.embed(["a", "b"])

    # Missing model2vec package raises OptionalSemanticDependencyError cleanly.
    with pytest.raises(OptionalSemanticDependencyError, match="model2vec") as exc_info:
        Model2VecEmbedder()
    assert exc_info.value.package == "model2vec"

    # Validation errors on bad constructor inputs.
    with pytest.raises(ValueError, match="positive integer"):
        Model2VecEmbedder(model=fake_model, dimensions=0)
    with pytest.raises(TypeError, match="encode"):
        Model2VecEmbedder(model=object())


def test_model2vec_lazy_from_pretrained_loads_once_on_first_embed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load_calls: list[str] = []
    fake_instance = _DeterministicBagModel(dim=4, scale=3.0)

    class _FakeStaticModel:
        @staticmethod
        def from_pretrained(name: str) -> _DeterministicBagModel:
            load_calls.append(name)
            return fake_instance

    fake_pkg = types.ModuleType("model2vec")
    fake_pkg.StaticModel = _FakeStaticModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "model2vec", fake_pkg)
    monkeypatch.setattr(semantic_vec, "is_model2vec_available", lambda: True)

    emb = Model2VecEmbedder(model_name="minishlab/test-lazy-m2v")
    # __init__ MUST NOT trigger StaticModel.from_pretrained eagerly!
    assert load_calls == []

    v1 = emb.embed(["Klinik kanser"])
    v2 = emb.embed(["Güneş enerjisi"])
    assert load_calls == ["minishlab/test-lazy-m2v"]
    assert emb.dimensions == 4
    assert len(v1[0]) == 4 and len(v2[0]) == 4


def test_fastembed_embedder_generator_normalization_nan_and_lazy_loading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(semantic_vec, "is_fastembed_available", lambda: False)
    fake_model = _DeterministicBagModel(dim=4, scale=7.0)
    emb = FastEmbedEmbedder(model_name="offline/fe-test", model=fake_model)
    assert isinstance(emb, Embedder)
    assert emb.model_name == "offline/fe-test"
    assert emb.dimensions == 4
    assert emb.embed([]) == []

    vecs = emb.embed(["Deprem sismik analiz", "Genom biyobelirteç"])
    assert len(vecs) == 2
    for vec in vecs:
        assert len(vec) == 4
        assert math.isclose(float(np.linalg.norm(vec)), 1.0, abs_tol=1e-6)

    # Probe-inferred dimensionality when model has no dim attribute.
    class _NoAttrGenModel:
        def embed(self, texts: list[str]) -> Iterator[list[float]]:
            for _ in texts:
                yield [3.0, 4.0]

    probed = FastEmbedEmbedder(model=_NoAttrGenModel())
    assert probed.dimensions == 2
    assert probed.embed(["hi"]) == [[0.6, 0.8]]

    # NaN / Inf & dimension mismatch fail closed.
    class _BadGenModel:
        def __init__(self, vecs_out: list[list[float]]) -> None:
            self._vecs_out = vecs_out

        def embed(self, _texts: list[str]) -> Iterator[list[float]]:
            yield from self._vecs_out

    for bad_vec in ([math.nan, 0.5], [math.inf, 0.5], [-math.inf, 0.5]):
        bad_fe = FastEmbedEmbedder(model=_BadGenModel([bad_vec]), dimensions=2)
        with pytest.raises(ValueError, match="Non-finite"):
            bad_fe.embed(["x"])

    dim_bad = FastEmbedEmbedder(model=_BadGenModel([[1.0, 2.0, 3.0]]), dimensions=2)
    with pytest.raises(ValueError, match="expected 2"):
        dim_bad.embed(["x"])

    # Missing fastembed package raises OptionalSemanticDependencyError cleanly.
    with pytest.raises(OptionalSemanticDependencyError, match="fastembed") as exc_info:
        FastEmbedEmbedder()
    assert exc_info.value.package == "fastembed"

    # Lazy mocked fastembed.TextEmbedding loads once on first embed.
    init_calls: list[str] = []

    class _FakeTextEmbedding:
        def __init__(self, *, model_name: str) -> None:
            init_calls.append(model_name)
            self.embedding_size = 4

        def embed(self, texts: list[str]) -> Iterator[np.ndarray]:
            return fake_model.embed(texts)

    fake_pkg = types.ModuleType("fastembed")
    fake_pkg.TextEmbedding = _FakeTextEmbedding  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", fake_pkg)
    monkeypatch.setattr(semantic_vec, "is_fastembed_available", lambda: True)

    lazy_fe = FastEmbedEmbedder(model_name="BAAI/fake-lazy-fe")
    assert init_calls == []
    out = lazy_fe.embed(["Klinik kanser"])
    assert init_calls == ["BAAI/fake-lazy-fe"]
    assert math.isclose(float(np.linalg.norm(out[0])), 1.0, abs_tol=1e-6)


# ---------------------------------------------------------------------------
# 3. resolve_embedder() Matrix & Graceful Fallback
# ---------------------------------------------------------------------------


def test_resolve_embedder_auto_explicit_fallback_and_strict_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = [
        "Klinik kanser taramasında derin öğrenme ve yapay zekâ modelleri",
        "Tıbbi görüntülemede tümör sınıflandırma ve radyoloji başarımı",
        "Güneş enerjisi depolama ve mikro şebeke batarya optimizasyonu",
        "Rüzgar türbini şebeke entegrasyonu ve yenilenebilir enerji dengesi",
    ]

    # Even if optional ML packages appear installed, preference="auto" MUST stay on
    # deterministic zero-download Tier S0 LSA without triggering downloads!
    monkeypatch.setattr(semantic_vec, "is_model2vec_available", lambda: True)
    monkeypatch.setattr(semantic_vec, "is_fastembed_available", lambda: True)
    auto_emb, auto_warns = resolve_embedder("auto", corpus=corpus, dimensions=16)
    assert isinstance(auto_emb, LsaTfIdfEmbedder)
    assert isinstance(auto_emb, TruncatedSvdLsaEmbedder)
    assert auto_warns == []

    # Empty corpus in "auto" -> HashingTfIdfEmbedder with zero warnings.
    auto_empty, empty_warns = resolve_embedder("auto", corpus=[], dimensions=32)
    assert isinstance(auto_empty, HashingTfIdfEmbedder)
    assert auto_empty.dimensions == 32
    assert empty_warns == []

    # Explicit "hashing" & "lsa".
    h_emb, h_warns = resolve_embedder("hashing", corpus=corpus, dimensions=48)
    assert isinstance(h_emb, HashingTfIdfEmbedder)
    assert h_emb.dimensions == 48
    assert h_warns == []

    lsa_emb, lsa_warns = resolve_embedder("lsa", corpus=corpus, dimensions=16)
    assert isinstance(lsa_emb, LsaTfIdfEmbedder)
    assert lsa_warns == []

    # Explicit "lsa" on empty corpus: strict=False falls back with warning, strict=True raises.
    lsa_fb, lsa_fb_warns = resolve_embedder("lsa", corpus=[], dimensions=16, strict=False)
    assert isinstance(lsa_fb, HashingTfIdfEmbedder)
    assert len(lsa_fb_warns) == 1
    assert lsa_fb_warns[0]["code"] == SEMANTIC_EMBEDDER_FALLBACK_CODE
    with pytest.raises(ValueError, match="at least 4"):
        resolve_embedder("lsa", corpus=[], dimensions=16, strict=True)

    # Explicit "model2vec" / "fastembed" when installed -> returns lazy wrapper, no warnings.
    m2v_avail, m2v_w = resolve_embedder("model2vec")
    assert isinstance(m2v_avail, Model2VecEmbedder)
    assert m2v_avail.model_name == DEFAULT_MODEL2VEC_MODEL
    assert m2v_w == []

    fe_default, fe_def_w = resolve_embedder("fastembed")
    assert isinstance(fe_default, FastEmbedEmbedder)
    assert fe_default.model_name == DEFAULT_FASTEMBED_MODEL
    assert fe_def_w == []

    fe_avail, fe_w = resolve_embedder("fastembed", model_name="custom/e5-small")
    assert isinstance(fe_avail, FastEmbedEmbedder)
    assert fe_avail.model_name == "custom/e5-small"
    assert fe_w == []

    # Explicit "model2vec" / "fastembed" when absent:
    # - strict=False (default): graceful Tier S0 fallback + SEMANTIC_EMBEDDER_FALLBACK warning.
    # - strict=True: raises OptionalSemanticDependencyError.
    monkeypatch.setattr(semantic_vec, "is_model2vec_available", lambda: False)
    monkeypatch.setattr(semantic_vec, "is_fastembed_available", lambda: False)

    fb_m2v, fb_m2v_w = resolve_embedder("model2vec", corpus=corpus, dimensions=16)
    assert isinstance(fb_m2v, LsaTfIdfEmbedder)
    assert len(fb_m2v_w) == 1
    assert fb_m2v_w[0]["code"] == SEMANTIC_EMBEDDER_FALLBACK_CODE
    assert fb_m2v_w[0]["requested"] == "model2vec"
    assert fb_m2v_w[0]["fallback_backend"] == "lsa"

    fb_fe, fb_fe_w = resolve_embedder("fastembed", corpus=None, dimensions=32, strict=False)
    assert isinstance(fb_fe, HashingTfIdfEmbedder)
    assert len(fb_fe_w) == 1
    assert fb_fe_w[0]["code"] == SEMANTIC_EMBEDDER_FALLBACK_CODE
    assert fb_fe_w[0]["requested"] == "fastembed"
    assert fb_fe_w[0]["fallback_backend"] == "hashing"

    with pytest.raises(OptionalSemanticDependencyError, match="model2vec"):
        resolve_embedder("model2vec", strict=True)
    with pytest.raises(OptionalSemanticDependencyError, match="fastembed"):
        resolve_embedder("fastembed", strict=True)

    with pytest.raises(ValueError, match="Unsupported embedder preference"):
        resolve_embedder("unknown-backend")


# ---------------------------------------------------------------------------
# 4. PassageChunk & chunk_fulltext_passages()
# ---------------------------------------------------------------------------


def test_chunk_fulltext_passages_boundaries_turkish_overlap_and_validation() -> None:
    assert chunk_fulltext_passages("src-empty", "") == []
    assert chunk_fulltext_passages("src-ws", "   \n\n\t  ") == []

    # Rich Turkish multi-paragraph text verifying diacritics, paragraph/sentence breaks,
    # exact slice traceability, strictly monotonic char_start, and overlap invariants.
    p1 = (
        "İstanbul Üniversitesi klinik çalışmasında öğrenciler için özelleştirilmiş "
        "biçimlendirici değerlendirme rubriği uygulanmıştır. Ölçüm güvenirliği yüksek bulunmuştur."
    )
    p2 = (
        "Şanlıurfa ve Iğdır örnekleminde ılık mevsim koşullarında gözlemsel tarama yapılmış, "
        "çalışmanın istatistiksel gücü %92 düzeyine ulaşmıştır."
    )
    p3 = (
        "Gümüşhane ve Çankaya merkezlerinde tekrarlanan bağımsız deneyler, "
        "Üsküdar doğrulama kohortuyla tutarlı sonuçlar üretmiştir."
    )
    full_text = f"{p1}\n\n{p2}\n\n{p3}"

    chunks = chunk_fulltext_passages(
        "src-tr-01",
        full_text,
        chunk_chars=210,
        overlap_chars=40,
        max_chunks=16,
    )
    assert len(chunks) >= 2
    for i, chunk in enumerate(chunks):
        assert chunk.passage_id == f"src-tr-01::p{i:04d}"
        assert chunk.source_id == "src-tr-01"
        assert chunk.chunk_index == i
        # Exact slice traceability & verbatim Turkish diacritic preservation
        assert full_text[chunk.char_start : chunk.char_end] == chunk.text
        assert len(chunk.text) <= 210
        if i > 0:
            prev = chunks[i - 1]
            assert chunk.char_start > prev.char_start
            overlap = prev.char_end - chunk.char_start
            assert 0 < overlap <= 40

    # First chunk should terminate cleanly on the paragraph boundary after p1!
    assert chunks[0].text == p1

    # Turkish diacritics survive untouched across reconstructed coverage.
    joined = " ".join(c.text for c in chunks)
    for token in ("İstanbul", "Şanlıurfa", "Iğdır", "ılık", "Gümüşhane", "Çankaya", "Üsküdar"):
        assert token in joined

    # Zero-overlap mode produces disjoint strictly monotonic slices.
    no_ov = chunk_fulltext_passages(
        "src-noov",
        full_text,
        chunk_chars=210,
        overlap_chars=0,
        max_chunks=16,
    )
    assert len(no_ov) >= 2
    for prev, curr in zip(no_ov, no_ov[1:], strict=False):
        assert curr.char_start >= prev.char_end
        assert full_text[curr.char_start : curr.char_end] == curr.text

    # Unbroken token falls back to deterministic hard cuts & respects max_chunks cap.
    unbroken = "A" * 500
    capped = chunk_fulltext_passages(
        "src-cap",
        unbroken,
        chunk_chars=100,
        overlap_chars=20,
        max_chunks=3,
    )
    assert len(capped) == 3
    assert [(c.char_start, c.char_end) for c in capped] == [(0, 100), (80, 180), (160, 260)]

    # Fail-closed parameter validation.
    with pytest.raises(ValueError, match="source_id"):
        chunk_fulltext_passages("   ", full_text)
    with pytest.raises(ValueError, match="chunk_chars"):
        chunk_fulltext_passages("src-1", full_text, chunk_chars=99)
    with pytest.raises(ValueError, match="overlap_chars"):
        chunk_fulltext_passages("src-1", full_text, chunk_chars=120, overlap_chars=-1)
    with pytest.raises(ValueError, match="overlap_chars"):
        chunk_fulltext_passages("src-1", full_text, chunk_chars=120, overlap_chars=120)
    with pytest.raises(ValueError, match="max_chunks"):
        chunk_fulltext_passages("src-1", full_text, max_chunks=0)

    # PassageChunk model_config extra="forbid" & span integrity checks.
    with pytest.raises(ValidationError):
        PassageChunk(
            passage_id="s::p0000",
            source_id="s",
            chunk_index=0,
            char_start=10,
            char_end=10,
            text="x",
        )
    with pytest.raises(ValidationError):
        PassageChunk(
            passage_id="s::p0000",
            source_id="s",
            chunk_index=0,
            char_start=0,
            char_end=5,
            text="abc",
        )
    with pytest.raises(ValidationError):
        PassageChunk.model_validate(
            {
                "passage_id": "s::p0000",
                "source_id": "s",
                "chunk_index": 0,
                "char_start": 0,
                "char_end": 3,
                "text": "abc",
                "unexpected_extra": True,
            }
        )


# ---------------------------------------------------------------------------
# 5. kind="passage" Indexing, Retrieval & Fail-Closed Retraction Exclusion
# ---------------------------------------------------------------------------


def test_passage_semantic_indexing_and_fail_closed_retracted_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_sqlite_vec(monkeypatch)
    ws = Workspace.init_workspace(tmp_path / "ws-passages", locale="tr", title="Passages W7")

    s_ok_1 = _make_source(
        "src-ok-oncology",
        "Demir2026Onco",
        "Klinik Onkoloji Biyobelirteç Çalışması",
        abstract="Klinik kanser kohortunda genomik biyobelirteç doğrulaması.",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
    )
    s_ok_2 = _make_source(
        "src-ok-energy",
        "Kaya2026Solar",
        "Güneş Enerjisi ve Mikro Şebeke Depolama",
        abstract="Lityum batarya ömrü ve güneş enerjisi tahminlemesi.",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
    )
    s_retracted = _make_source(
        "src-retracted-onco",
        "Ret2026Onco",
        "Uydurma Klinik Kanser Biyobelirteç Makalesi",
        abstract="Geri çekilmiş klinik kanser genomik çalışması.",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        verification_status=VerificationStatus.RETRACTED_BLOCKED,
        retraction_status="retracted",
        lifecycle_status="blocked_retracted",
    )
    s_unverified = _make_source(
        "src-unverified-onco",
        "Unv2026Onco",
        "Doğrulanmamış Kanser Ön Baskısı",
        abstract="Doğrulanmamış kanser genomik ön baskı metni.",
        tier=EvidenceTier.UNVERIFIED_BLOCKED,
        verification_status=VerificationStatus.NOT_FOUND,
        lifecycle_status="blocked_unverified",
    )
    s_screened_out = _make_source(
        "src-screened-out",
        "Out2026Onco",
        "Dışlanmış Kanser Editoryal Notu",
        abstract="Tarama aşamasında dışlanan kanser yorum yazısı.",
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="screened_out",
    )
    ws.save_catalog(
        SourceCatalog(sources=[s_ok_1, s_ok_2, s_retracted, s_unverified, s_screened_out])
    )
    rebuild_index(ws)

    # Use offline Model2VecEmbedder adapter end-to-end with sqlite-vec tables.
    m2v_emb = Model2VecEmbedder(model_name="fake/m2v-4d", model=_DeterministicBagModel(dim=4))
    doc_stats = build_semantic_index(ws, embedder=m2v_emb)
    assert doc_stats.indexed_vectors == 5
    assert doc_stats.indexed_passages == 0

    passages = [
        *chunk_fulltext_passages(
            "src-ok-oncology",
            (
                "Giriş bölümünde İstanbul klinik kanser kohortu tanımlanmıştır. "
                "Sonuçlar genomik biyobelirteç panelinin erken tümör saptamada %94 duyarlılık "
                "sağladığını göstermektedir.\n\n"
                "Tartışma bölümünde tümör sekanslama doğrulaması detaylandırılmıştır."
            ),
            chunk_chars=140,
            overlap_chars=30,
        ),
        *chunk_fulltext_passages(
            "src-ok-energy",
            (
                "Güneş enerjisi panelleri ve batarya depolama sistemleri mikro şebeke "
                "kararlılığını artırmaktadır. Güneş ışınımı mevsimsel olarak modellenmiştir."
            ),
            chunk_chars=140,
            overlap_chars=20,
        ),
        *chunk_fulltext_passages(
            "src-retracted-onco",
            (
                "Geri çekilmiş uydurma klinik kanser genomik biyobelirteç sekanslama verileri "
                "kanser tümör tanısında sahte %99.9 başarı iddia etmektedir."
            ),
            chunk_chars=140,
            overlap_chars=20,
        ),
        *chunk_fulltext_passages(
            "src-unverified-onco",
            "Doğrulanmamış klinik kanser genomik biyobelirteç ön baskı bulguları yer alır.",
            chunk_chars=140,
            overlap_chars=20,
        ),
        *chunk_fulltext_passages(
            "src-screened-out",
            "Tarama dışı bırakılan klinik kanser tümör değerlendirme notu.",
            chunk_chars=140,
            overlap_chars=20,
        ),
        *chunk_fulltext_passages(
            "src-ghost-not-in-catalog",
            "Katalogda olmayan bilinmeyen klinik kanser biyobelirteç pasajı.",
            chunk_chars=140,
            overlap_chars=20,
        ),
    ]

    p_stats = index_passages_semantic(ws, passages, embedder=m2v_emb)
    assert p_stats.indexed_passages == len(passages)
    assert p_stats.dimensions == 4

    # Duplicate passage_id in one batch fails closed before mutating DB.
    with pytest.raises(ValueError, match="Duplicate passage_id"):
        index_passages_semantic(ws, [passages[0], passages[0]], embedder=m2v_emb)

    # Incremental upsert (replace_existing=False) preserves other passages intact.
    upd_stats = index_passages_semantic(
        ws, passages[:1], embedder=m2v_emb, replace_existing=False
    )
    assert upd_stats.indexed_passages == 1

    # Dimension mismatch fails closed WITHOUT wiping existing vectors.
    wrong_dim_emb = FastEmbedEmbedder(
        model_name="fake/fe-8d", model=_DeterministicBagModel(dim=8)
    )
    with pytest.raises(ValueError, match="dimension mismatch"):
        index_passages_semantic(ws, passages[:1], embedder=wrong_dim_emb)

    # query_hybrid with enable_semantic=False & kind="passage" returns clean empty fts5_only.
    hyb_off = query_hybrid(
        ws,
        "klinik kanser",
        enable_semantic=False,
        kind="passage",
    )
    assert hyb_off.mode == "fts5_only"
    assert hyb_off.hits == []

    # Query kind="passage": returns ONLY verified oncology passages; NEVER blocked/retracted/ghost!
    p_hits = query_vector_index(
        ws,
        "klinik kanser genomik biyobelirteç",
        embedder=m2v_emb,
        kind="passage",
        limit=20,
    )
    assert p_hits
    assert all(isinstance(h, PassageSearchHit) and h.kind == "passage" for h in p_hits)
    hit_sources = {h.source_id for h in p_hits}
    assert "src-ok-oncology" in hit_sources
    assert "src-retracted-onco" not in hit_sources
    assert "src-unverified-onco" not in hit_sources
    assert "src-screened-out" not in hit_sources
    assert "src-ghost-not-in-catalog" not in hit_sources
    first_p = p_hits[0]
    assert isinstance(first_p, PassageSearchHit)
    assert first_p.source_id == "src-ok-oncology"
    assert first_p.char_start is not None and first_p.char_end is not None
    assert first_p.char_end > first_p.char_start

    # query_hybrid(..., enable_semantic=True, kind="passage") returns verified passages &
    # round-trips cleanly through Pydantic JSON serialization!
    hyb_p = query_hybrid(
        ws,
        "klinik kanser genomik biyobelirteç",
        embedder=m2v_emb,
        enable_semantic=True,
        kind="passage",
        limit=10,
    )
    assert hyb_p.mode == "hybrid_rrf"
    assert hyb_p.semantic_used is True
    assert hyb_p.hits
    assert all(h.kind == "passage" for h in hyb_p.hits)
    assert "src-retracted-onco" not in {h.source_id for h in hyb_p.hits}
    roundtrip = HybridSearchResult.model_validate(hyb_p.model_dump(mode="json"))
    assert len(roundtrip.hits) == len(hyb_p.hits)
    assert roundtrip.hits[0].kind == "passage"

    # Non-passage source rows were preserved intact alongside passages!
    src_hits = query_vector_index(
        ws,
        "klinik kanser biyobelirteç",
        embedder=m2v_emb,
        kind="source",
        limit=10,
    )
    assert all(isinstance(h, SearchHit) and h.kind == "source" for h in src_hits)
    assert "src-ok-oncology" in {h.record_id for h in src_hits}
    assert "src-retracted-onco" not in {h.record_id for h in src_hits}

    # POST-INDEX RETRACTION TEST: retract src-ok-oncology in catalog.json AFTER passages were
    # already indexed with is_excluded=0, WITHOUT calling build_semantic_index again!
    with ws.update_catalog() as live_cat:
        rec = live_cat.get_by_id("src-ok-oncology")
        assert rec is not None
        rec.evidence_tier = EvidenceTier.RETRACTED_BLOCKED
        rec.lifecycle_status = "blocked_retracted"
        rec.verification.status = VerificationStatus.RETRACTED_BLOCKED
        rec.verification.retraction_status = "retracted"
        live_cat.upsert(rec)

    post_ret_hits = query_vector_index(
        ws,
        "klinik kanser genomik biyobelirteç",
        embedder=m2v_emb,
        kind="passage",
        limit=20,
    )
    assert "src-ok-oncology" not in {h.source_id for h in post_ret_hits}

    # Confirm RRF preserves PassageSearchHit fields when fusing mixed hits.
    fused = reciprocal_rank_fusion(
        [
            SearchHit(
                kind="source",
                record_id="src-ok-energy",
                score=1.0,
                title="Energy",
                snippet="Solar",
                source_id="src-ok-energy",
                evidence_tier="L1_FULLTEXT_SPAN",
            )
        ],
        [first_p],
        limit=5,
    )
    assert any(isinstance(h, PassageSearchHit) and h.char_end == first_p.char_end for h in fused)


def test_build_semantic_index_include_passages_opt_in_from_workspace_docs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_sqlite_vec(monkeypatch)
    ws = Workspace.init_workspace(tmp_path / "ws-build-pass", locale="tr", title="Build Passages")

    sha_ok = "a" * 64
    sha_ret = "b" * 64
    s_ok = _make_source(
        "src-parsed-ok",
        "OkParsed2026",
        "Sismik Deprem Dalga Analizi",
        abstract="Fay hattı sismik dalga yayılımı.",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
        pdf_sha256=sha_ok,
    )
    s_ret = _make_source(
        "src-parsed-ret",
        "RetParsed2026",
        "Geri Çekilmiş Deprem Modeli",
        abstract="Geri çekilmiş fay hattı analizi.",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        verification_status=VerificationStatus.RETRACTED_BLOCKED,
        retraction_status="retracted",
        lifecycle_status="blocked_retracted",
        pdf_sha256=sha_ret,
    )
    ws.save_catalog(SourceCatalog(sources=[s_ok, s_ret]))
    rebuild_index(ws)

    # Seed ingested .research/parsed/<sha>.doc.json files
    write_text_utf8(
        ws.parsed_dir / f"{sha_ok}.doc.json",
        json.dumps(
            {
                "doc_id": "doc-ok",
                "source_id": "src-parsed-ok",
                "full_text": (
                    "İstanbul Marmara fay hattında sismik dalga hızları ve deprem erken uyarı "
                    "performansı ölçülmüştür.\n\n"
                    "Deprem ivmeölçer kayıtları yüksek doğrulukla işlenmiştir."
                ),
            },
            ensure_ascii=False,
        ),
    )
    write_text_utf8(
        ws.parsed_dir / f"{sha_ret}.doc.json",
        json.dumps(
            {
                "doc_id": "doc-ret",
                "source_id": "src-parsed-ret",
                "full_text": (
                    "Geri çekilmiş uydurma deprem sismik fay hattı erken uyarı verileri burada."
                ),
            },
            ensure_ascii=False,
        ),
    )

    emb = HashingTfIdfEmbedder(dimensions=64)

    # Default include_passages=False: 0 passages indexed (100% backward compatible).
    default_stats = build_semantic_index(ws, embedder=emb)
    assert default_stats.indexed_passages == 0
    assert default_stats.indexed_vectors == 2

    # Opt-in include_passages=True: discovers & chunks parsed docs, strictly excluding retracted.
    with_pass_stats = build_semantic_index(
        ws,
        embedder=emb,
        include_passages=True,
        passage_chunk_chars=120,
        passage_overlap_chars=20,
    )
    assert with_pass_stats.indexed_passages >= 2
    assert with_pass_stats.indexed_vectors == 2 + with_pass_stats.indexed_passages

    hits = query_vector_index(
        ws,
        "deprem sismik fay hattı",
        embedder=emb,
        kind="passage",
        limit=10,
    )
    assert hits
    assert {h.source_id for h in hits} == {"src-parsed-ok"}
    assert index_db_path(ws).is_file()
    with contextlib.closing(sqlite3.connect(str(index_db_path(ws)))) as conn:
        ret_flags = conn.execute(
            "SELECT is_excluded FROM docs_vec_meta "
            "WHERE kind = 'passage' AND source_id = 'src-parsed-ret'"
        ).fetchall()
        assert ret_flags and all(int(r[0]) == 1 for r in ret_flags)


def test_chunk_fulltext_passages_large_whitespace_gap_no_shrinking_suffix_explosion() -> None:
    """Wide whitespace gaps must jump cleanly to ``rem`` with strictly increasing ``char_end``."""
    gap_text = "a" * 50 + " " * 100 + "b" * 50
    for overlap in (20, 99):
        chunks = chunk_fulltext_passages(
            "s1",
            gap_text,
            chunk_chars=100,
            overlap_chars=overlap,
        )
        assert len(chunks) == 2
        assert [(c.char_start, c.char_end) for c in chunks] == [(0, 50), (150, 200)]
        assert [c.text for c in chunks] == ["a" * 50, "b" * 50]
        for c in chunks:
            assert gap_text[c.char_start : c.char_end] == c.text
        for prev, curr in zip(chunks, chunks[1:], strict=False):
            assert curr.char_start > prev.char_start
            assert curr.char_end > prev.char_end

    # Multiple wide heterogeneous whitespace gaps (newlines/spaces/tabs) stay strictly monotonic.
    multi_gap = "a" * 50 + "\n\n" + " " * 120 + "b" * 50 + "\t" * 110 + "c" * 50
    multi_chunks = chunk_fulltext_passages("s-multi", multi_gap, chunk_chars=100, overlap_chars=40)
    assert len(multi_chunks) == 3
    for prev, curr in zip(multi_chunks, multi_chunks[1:], strict=False):
        assert curr.char_start > prev.char_start
        assert curr.char_end > prev.char_end
    for c in multi_chunks:
        assert multi_gap[c.char_start : c.char_end] == c.text


def test_passage_only_incremental_upsert_rejects_dimension_mismatch_and_keeps_index_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passage-only index must reject mismatched dims on replace_existing=False without mutating."""
    _install_fake_sqlite_vec(monkeypatch)
    ws = Workspace.init_workspace(tmp_path / "ws-passage-dim", locale="tr", title="Passage Dim")

    src = _make_source(
        "src-0001",
        "Demir2026Dim",
        "Klinik Kanser Genomik Çalışması",
        abstract="Klinik kanser genomik biyobelirteç verileri.",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
    )
    ws.save_catalog(SourceCatalog(sources=[src]))
    rebuild_index(ws)

    emb_4d = Model2VecEmbedder(model_name="fake/m2v-4d", model=_DeterministicBagModel(dim=4))
    emb_8d = FastEmbedEmbedder(model_name="fake/fe-8d", model=_DeterministicBagModel(dim=8))

    p4 = PassageChunk(
        passage_id="src-0001::p0000",
        source_id="src-0001",
        chunk_index=0,
        char_start=0,
        char_end=38,
        text="Klinik kanser genomik biyobelirteç 4d.",
    )
    p8 = PassageChunk(
        passage_id="src-0001::p9999",
        source_id="src-0001",
        chunk_index=9999,
        char_start=0,
        char_end=38,
        text="Klinik kanser genomik biyobelirteç 8d.",
    )

    # Passage-only semantic index (no build_semantic_index non-passage rows).
    st4 = index_passages_semantic(ws, [p4], embedder=emb_4d, replace_existing=True)
    assert st4.dimensions == 4
    assert st4.indexed_passages == 1

    # Incremental upsert with mismatched 8-dim embedder MUST fail closed with ValueError.
    with pytest.raises(ValueError, match="dimension mismatch"):
        index_passages_semantic(ws, [p8], embedder=emb_8d, replace_existing=False)

    # Existing 4-dim passage index must remain completely intact (no mixed blobs, dims == '4').
    with contextlib.closing(sqlite3.connect(str(index_db_path(ws)))) as conn:
        dim_row = conn.execute(
            "SELECT value FROM index_meta WHERE key = 'semantic_dimensions'"
        ).fetchone()
        assert dim_row is not None and str(dim_row[0]) == "4"
        rows = conn.execute(
            "SELECT record_id, LENGTH(embedding_f32) FROM docs_vec_meta ORDER BY record_id"
        ).fetchall()
        assert rows == [("src-0001::p0000", 16)]

    hits_4d = query_vector_index(ws, "klinik kanser genomik", embedder=emb_4d, kind="passage")
    assert [h.record_id for h in hits_4d] == ["src-0001::p0000"]

    # Full passage-only replacement (replace_existing=True) may cleanly re-dimension to 8-dim.
    st8 = index_passages_semantic(ws, [p8], embedder=emb_8d, replace_existing=True)
    assert st8.dimensions == 8
    with contextlib.closing(sqlite3.connect(str(index_db_path(ws)))) as conn:
        dim_row = conn.execute(
            "SELECT value FROM index_meta WHERE key = 'semantic_dimensions'"
        ).fetchone()
        assert dim_row is not None and str(dim_row[0]) == "8"
        rows = conn.execute(
            "SELECT record_id, LENGTH(embedding_f32) FROM docs_vec_meta ORDER BY record_id"
        ).fetchall()
        assert rows == [("src-0001::p9999", 32)]


def test_post_index_retraction_status_only_flip_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flipping ONLY verification.retraction_status='retracted' post-index must leak 0 rows."""
    _install_fake_sqlite_vec(monkeypatch)
    ws = Workspace.init_workspace(tmp_path / "ws-ret-only", locale="tr", title="Retraction Only")

    s_target = _make_source(
        "src-flip-ret-only",
        "Flip2026Onco",
        "Klinik Kanser Biyobelirteç Kohortu",
        abstract="Klinik kanser tümör biyobelirteç doğrulama çalışması.",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
    )
    s_clean = _make_source(
        "src-clean-control",
        "Clean2026Onco",
        "Doğrulanmış Klinik Kanser Çalışması",
        abstract="Temiz doğrulanmış klinik kanser genomik biyobelirteç raporu.",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
    )
    ws.save_catalog(SourceCatalog(sources=[s_target, s_clean]))
    rebuild_index(ws)

    emb = Model2VecEmbedder(model_name="fake/m2v-4d", model=_DeterministicBagModel(dim=4))
    build_semantic_index(ws, embedder=emb)
    passages = [
        *chunk_fulltext_passages(
            "src-flip-ret-only",
            "Klinik kanser tümör genomik biyobelirteç kohort sonuçları burada özetlenmiştir.",
            chunk_chars=120,
            overlap_chars=20,
        ),
        *chunk_fulltext_passages(
            "src-clean-control",
            "Temiz doğrulanmış klinik kanser genomik biyobelirteç bulguları sunulmuştur.",
            chunk_chars=120,
            overlap_chars=20,
        ),
    ]
    index_passages_semantic(ws, passages, embedder=emb)

    # Before flip: both sources are returned.
    before_passages = query_vector_index(
        ws, "klinik kanser genomik biyobelirteç", embedder=emb, kind="passage", limit=10
    )
    assert {"src-flip-ret-only", "src-clean-control"} <= {h.source_id for h in before_passages}

    # Flip ONLY verification.retraction_status='retracted' (leave tier/lifecycle untouched).
    with ws.update_catalog() as live_cat:
        rec = live_cat.get_by_id("src-flip-ret-only")
        assert rec is not None
        rec.verification.retraction_status = "retracted"
        live_cat.upsert(rec)

    # Query without rebuilding semantic index: 0 leaks across passage, source, and all kinds!
    for q_kind in ("passage", "source", "all"):
        after_hits = query_vector_index(
            ws,
            "klinik kanser genomik biyobelirteç",
            embedder=emb,
            kind=q_kind,  # type: ignore[arg-type]
            limit=20,
        )
        assert "src-flip-ret-only" not in {h.source_id for h in after_hits}
        assert "src-flip-ret-only" not in {h.record_id for h in after_hits}
        assert "src-clean-control" in {h.source_id or h.record_id for h in after_hits}

