"""Opt-in ``--extra semantic`` (``sqlite-vec``) hybrid vector + FTS5 RRF retrieval (ADR-008).

CRITICAL: ``sqlite_vec`` is NEVER imported at module load time so core ``research-intel``
stays zero-ML-dependency and 100% Python 3.14 compatible. When ``sqlite-vec`` or an
embedder is unavailable, ``query_hybrid`` gracefully falls back to SQLite FTS5 BM25 with
a structured ``SEMANTIC_FALLBACK_FTS5`` warning.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import math
import os
import sqlite3
import struct
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from research_intel.core.io_utils import atomic_replace, sha256_bytes
from research_intel.core.text import fold_tr
from research_intel.core.workspace import Workspace
from research_intel.index.sqlite_fts import (
    IndexKind,
    index_db_path,
    query_fts,
    rebuild_index,
)
from research_intel.knowledge.search_mem import SearchHit, SearchKind, tokenize_tr
from research_intel.schemas.common import EvidenceTier, utc_now_iso

SEMANTIC_DOC_THRESHOLD = 2000
SEMANTIC_PASSAGE_THRESHOLD = 50_000
DEFAULT_RRF_K = 60
SEMANTIC_FALLBACK_CODE = "SEMANTIC_FALLBACK_FTS5"
_SEMANTIC_SCHEMA_VERSION = "2"

HybridMode = Literal["fts5_only", "hybrid_rrf", "fts5_fallback"]
SemanticBackendKind = Literal["sqlite_vec_vec0", "sqlite_vec_blob_compat"]

_VALID_KINDS: frozenset[str] = frozenset({"all", "source", "evidence", "claim"})
_EXCLUDED_SOURCE_TIERS: tuple[str, ...] = ("UNVERIFIED_BLOCKED", "RETRACTED_BLOCKED")
_EXCLUDED_LIFECYCLE_STATUSES: tuple[str, ...] = (
    "screened_out",
    "blocked_unverified",
    "blocked_retracted",
    "excluded_pre_screening",
)
SQLITE_BUSY_TIMEOUT_MS = 5000


def _connect_sqlite(db_path: Any) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0)
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS};")
    return conn


class OptionalSemanticDependencyError(ImportError):
    """Raised when opt-in ``--extra semantic`` (``sqlite-vec``) is required but missing."""

    def __init__(
        self,
        package: str = "sqlite-vec",
        *,
        remediation: str | None = None,
    ) -> None:
        self.package = package
        self.remediation = remediation or (
            "Install optional semantic retrieval support with: uv sync --extra semantic"
        )
        super().__init__(
            f"Optional dependency {package!r} is not installed. {self.remediation}"
        )


def is_sqlite_vec_available() -> bool:
    """Return True if ``sqlite_vec`` is importable without importing it at module load."""
    return importlib.util.find_spec("sqlite_vec") is not None


@runtime_checkable
class Embedder(Protocol):
    """Pluggable text-to-vector protocol for local or external embedding backends."""

    @property
    def dimensions(self) -> int:
        """Fixed embedding dimensionality."""

    @property
    def model_name(self) -> str:
        """Stable identifier of the embedding model or algorithm."""

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Encode ``texts`` into fixed-dimension float vectors (one per input text)."""


class HashingTfIdfEmbedder:
    """Deterministic, zero-weight hashing TF-IDF embedder for offline tests & baselines.

    Applies Turkish ``İ/i/I/ı`` ASCII folding via ``tokenize_tr``, optional character
    n-grams, optional bilingual concept aliases, and process-independent ``blake2b``
    signed feature hashing with L2 unit normalization.
    """

    def __init__(
        self,
        *,
        dimensions: int = 128,
        ngram_range: tuple[int, int] = (3, 4),
        concept_aliases: dict[str, str] | None = None,
        concept_weight: float = 3.0,
        model_name: str = "hashing-tfidf-local-v1",
    ) -> None:
        if dimensions <= 0:
            raise ValueError("dimensions must be > 0.")
        self._dimensions = int(dimensions)
        self._ngram_range = ngram_range
        self._concept_weight = float(concept_weight)
        self._concept_aliases: dict[str, str] = {
            fold_tr(k, ascii_fold=True): fold_tr(v, ascii_fold=True)
            for k, v in (concept_aliases or {}).items()
            if k and v
        }
        self._concept_targets: frozenset[str] = frozenset(self._concept_aliases.values())
        self._model_name = model_name
        self._idf: dict[str, float] = {}

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def model_name(self) -> str:
        return self._model_name

    def _extract_features(self, text: str) -> Counter[str]:
        counts: Counter[str] = Counter()
        tokens = tokenize_tr(text)
        lo, hi = self._ngram_range
        for tok in tokens:
            counts[f"w:{tok}"] += 1
            mapped = self._concept_aliases.get(tok)
            if mapped:
                counts[f"c:{mapped}"] += 1
            elif tok in self._concept_targets:
                counts[f"c:{tok}"] += 1
            if lo >= 2 and hi >= lo and len(tok) >= lo:
                padded = f"^{tok}$"
                for n in range(lo, hi + 1):
                    for idx in range(0, max(0, len(padded) - n + 1)):
                        counts[f"g:{padded[idx : idx + n]}"] += 1
        return counts

    def fit(self, corpus: Sequence[str]) -> HashingTfIdfEmbedder:
        """Fit smoothed IDF weights deterministically over ``corpus``."""
        n_docs = len(corpus)
        if n_docs == 0:
            self._idf = {}
            return self
        df: Counter[str] = Counter()
        for doc in corpus:
            for feat in self._extract_features(doc):
                df[feat] += 1
        self._idf = {
            feat: math.log((n_docs + 1.0) / (freq + 1.0)) + 1.0 for feat, freq in df.items()
        }
        return self

    def _hash_feature(self, feature: str) -> tuple[int, float]:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "little") % self._dimensions
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        return bucket, sign

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Deterministically encode ``texts`` into L2-normalized float vectors."""
        out: list[list[float]] = []
        for text in texts:
            vec = np.zeros(self._dimensions, dtype=np.float32)
            feats = self._extract_features(text)
            for feat, tf in feats.items():
                base_w = (1.0 + math.log(tf)) * self._idf.get(feat, 1.0)
                if feat.startswith("c:"):
                    weight = base_w * self._concept_weight
                elif feat.startswith("g:"):
                    weight = base_w * 0.5
                else:
                    weight = base_w
                bucket, sign = self._hash_feature(feat)
                vec[bucket] += np.float32(sign * weight)
            norm = float(np.linalg.norm(vec))
            if norm > 0.0:
                vec /= np.float32(norm)
            out.append([float(v) for v in vec])
        return out


class CallableEmbedder:
    """Adapter wrapping any external/local embedding callable as an ``Embedder``."""

    def __init__(
        self,
        fn: Callable[[Sequence[str]], Sequence[Sequence[float]]],
        *,
        dimensions: int,
        model_name: str = "custom-hook-embedder",
    ) -> None:
        if dimensions <= 0:
            raise ValueError("dimensions must be > 0.")
        self._fn = fn
        self._dimensions = int(dimensions)
        self._model_name = model_name

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def model_name(self) -> str:
        return self._model_name

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        raw = self._fn(texts)
        vectors: list[list[float]] = []
        for row in raw:
            vec = [float(x) for x in row]
            if len(vec) != self._dimensions:
                raise ValueError(
                    f"Embedder {self._model_name!r} returned {len(vec)} dims; "
                    f"expected {self._dimensions}."
                )
            vectors.append(vec)
        if len(vectors) != len(texts):
            raise ValueError(
                f"Embedder {self._model_name!r} returned {len(vectors)} vectors for "
                f"{len(texts)} input texts."
            )
        return vectors


class TruncatedSvdLsaEmbedder:
    """Zero-new-dependency Tier S0 Truncated-SVD / LSA embedder (``numpy`` + ``scipy``).

    Builds a Turkish-folded word + character n-gram TF-IDF matrix and projects documents
    and queries into a deterministic low-dimensional latent semantic space via
    ``scipy.sparse.linalg.svds`` (with deterministic dense SVD fallback on tiny matrices),
    persisted safely as pickle-free ``.npz`` under ``.research/lsa_model.npz``.
    """

    def __init__(
        self,
        *,
        target_dimensions: int = 128,
        ngram_range: tuple[int, int] = (3, 4),
        max_features: int = 8192,
        model_name: str = "lsa-svd-s0-v1",
    ) -> None:
        if target_dimensions <= 0:
            raise ValueError("target_dimensions must be > 0.")
        self._target_dimensions = int(target_dimensions)
        self._dimensions = int(target_dimensions)
        self._ngram_range = ngram_range
        self._max_features = int(max_features)
        self._model_name = model_name
        self._vocab: dict[str, int] = {}
        self._idf: np.ndarray = np.zeros(0, dtype=np.float32)
        self._components: np.ndarray = np.zeros((0, 0), dtype=np.float32)
        self._corpus_sha256: str = ""

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def corpus_sha256(self) -> str:
        return self._corpus_sha256

    def _extract_features(self, text: str) -> Counter[str]:
        counts: Counter[str] = Counter()
        tokens = tokenize_tr(text)
        lo, hi = self._ngram_range
        for tok in tokens:
            counts[f"w:{tok}"] += 1
            if lo >= 2 and hi >= lo and len(tok) >= lo:
                padded = f"^{tok}$"
                for n in range(lo, hi + 1):
                    for idx in range(0, max(0, len(padded) - n + 1)):
                        counts[f"g:{padded[idx : idx + n]}"] += 1
        return counts

    def fit(
        self,
        corpus: Sequence[str],
        *,
        corpus_sha256: str = "",
    ) -> TruncatedSvdLsaEmbedder:
        """Deterministically fit TF-IDF + Truncated SVD over ``corpus`` (requires >= 4 docs)."""
        n_docs = len(corpus)
        if n_docs < 4:
            raise ValueError("TruncatedSvdLsaEmbedder requires at least 4 documents to fit.")

        doc_feats: list[Counter[str]] = [self._extract_features(doc) for doc in corpus]
        df: Counter[str] = Counter()
        for feats in doc_feats:
            for feat in feats:
                df[feat] += 1

        if len(df) < 3:
            raise ValueError("Corpus vocabulary too small for Truncated SVD.")

        selected = sorted(df.items(), key=lambda kv: (-kv[1], kv[0]))[: self._max_features]
        vocab_terms = sorted(feat for feat, _ in selected)
        vocab: dict[str, int] = {feat: idx for idx, feat in enumerate(vocab_terms)}
        n_feats = len(vocab_terms)
        idf = np.array(
            [math.log((n_docs + 1.0) / (df[feat] + 1.0)) + 1.0 for feat in vocab_terms],
            dtype=np.float64,
        )

        rows: list[int] = []
        cols: list[int] = []
        vals: list[float] = []
        for row_idx, feats in enumerate(doc_feats):
            row_cols: list[int] = []
            row_vals: list[float] = []
            norm_sq = 0.0
            for feat, tf in feats.items():
                col_idx = vocab.get(feat)
                if col_idx is None:
                    continue
                scale = 0.5 if feat.startswith("g:") else 1.0
                w = (1.0 + math.log(tf)) * float(idf[col_idx]) * scale
                row_cols.append(col_idx)
                row_vals.append(w)
                norm_sq += w * w
            if norm_sq > 0.0:
                inv_norm = 1.0 / math.sqrt(norm_sq)
                for col_idx, w in zip(row_cols, row_vals, strict=True):
                    rows.append(row_idx)
                    cols.append(col_idx)
                    vals.append(w * inv_norm)

        if not vals:
            raise ValueError("Corpus produced an empty TF-IDF matrix.")

        from scipy.sparse import csr_matrix
        from scipy.sparse.linalg import svds

        mat = csr_matrix((vals, (rows, cols)), shape=(n_docs, n_feats), dtype=np.float64)
        min_dim = min(n_docs, n_feats)
        k = min(self._target_dimensions, min_dim - 1)
        if k < 2:
            raise ValueError("Truncated SVD rank < 2.")

        vt: np.ndarray
        if min_dim > k + 1 and min_dim > 32:
            try:
                rng = np.random.default_rng(42)
                v0 = rng.standard_normal(min_dim)
                _, singular_vals, vt_raw = svds(mat, k=k, v0=v0)
                order = np.argsort(singular_vals)[::-1]
                vt = np.asarray(vt_raw[order], dtype=np.float64)
            except Exception:  # noqa: BLE001
                _, _, vt_full = np.linalg.svd(mat.toarray(), full_matrices=False)
                vt = np.asarray(vt_full[:k], dtype=np.float64)
        else:
            _, _, vt_full = np.linalg.svd(mat.toarray(), full_matrices=False)
            vt = np.asarray(vt_full[:k], dtype=np.float64)

        # Canonicalize eigenvector signs so projections are 100% deterministic across platforms.
        for comp_idx in range(vt.shape[0]):
            row_vec = vt[comp_idx]
            pivot = int(np.argmax(np.abs(row_vec)))
            if row_vec[pivot] < 0.0:
                vt[comp_idx] = -row_vec

        self._vocab = vocab
        self._idf = idf.astype(np.float32)
        self._components = vt.T.astype(np.float32)  # shape: (n_feats, k)
        self._dimensions = int(vt.shape[0])
        self._corpus_sha256 = corpus_sha256
        return self

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Project ``texts`` into L2-normalized latent semantic float vectors."""
        if not self._vocab or self._components.size == 0:
            raise ValueError("TruncatedSvdLsaEmbedder must be fitted before calling embed().")
        out: list[list[float]] = []
        dims = self._dimensions
        for text in texts:
            feats = self._extract_features(text)
            idx_list: list[int] = []
            w_list: list[float] = []
            for feat, tf in feats.items():
                col_idx = self._vocab.get(feat)
                if col_idx is None:
                    continue
                scale = 0.5 if feat.startswith("g:") else 1.0
                w_list.append((1.0 + math.log(tf)) * float(self._idf[col_idx]) * scale)
                idx_list.append(col_idx)
            if not idx_list:
                out.append([0.0] * dims)
                continue
            weights = np.asarray(w_list, dtype=np.float32)
            proj = weights @ self._components[idx_list]
            norm = float(np.linalg.norm(proj))
            if norm > 0.0 and math.isfinite(norm):
                proj = proj / np.float32(norm)
            else:
                proj = np.zeros(dims, dtype=np.float32)
            out.append([float(v) for v in proj])
        return out

    def save(self, path: Path) -> Path:
        """Persist fitted LSA vocabulary, IDF, and SVD components atomically (pickle-free)."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        ordered_vocab = [term for term, _ in sorted(self._vocab.items(), key=lambda kv: kv[1])]
        vocab_bytes = np.frombuffer(
            json.dumps(ordered_vocab, ensure_ascii=False).encode("utf-8"), dtype=np.uint8
        )
        meta_bytes = np.frombuffer(
            json.dumps(
                {
                    "model_name": self._model_name,
                    "dimensions": self._dimensions,
                    "target_dimensions": self._target_dimensions,
                    "ngram_range": list(self._ngram_range),
                    "corpus_sha256": self._corpus_sha256,
                },
                ensure_ascii=False,
            ).encode("utf-8"),
            dtype=np.uint8,
        )
        fd, tmp_name = tempfile.mkstemp(prefix=".ri_lsa_", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                np.savez_compressed(
                    fh,
                    vocab_utf8=vocab_bytes,
                    meta_utf8=meta_bytes,
                    idf=self._idf,
                    components=self._components,
                )
                fh.flush()
                os.fsync(fh.fileno())
            atomic_replace(tmp_path, target)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return target

    @classmethod
    def load(cls, path: Path) -> TruncatedSvdLsaEmbedder:
        """Load a persisted LSA model strictly with ``allow_pickle=False``."""
        with np.load(str(path), allow_pickle=False) as data:
            meta = json.loads(bytes(data["meta_utf8"].tobytes()).decode("utf-8"))
            vocab_list = json.loads(bytes(data["vocab_utf8"].tobytes()).decode("utf-8"))
            idf = np.asarray(data["idf"], dtype=np.float32)
            components = np.asarray(data["components"], dtype=np.float32)

        ngram = meta.get("ngram_range", [3, 4])
        inst = cls(
            target_dimensions=int(meta.get("target_dimensions", components.shape[1])),
            ngram_range=(int(ngram[0]), int(ngram[1])),
            model_name=str(meta.get("model_name", "lsa-svd-s0-v1")),
        )
        inst._vocab = {str(term): idx for idx, term in enumerate(vocab_list)}
        inst._idf = idf
        inst._components = components
        inst._dimensions = int(components.shape[1])
        inst._corpus_sha256 = str(meta.get("corpus_sha256", ""))
        return inst


class SemanticThresholdAdvice(BaseModel):
    """ADR-008 opt-in decision advice for enabling ``--extra semantic`` (``sqlite-vec``)."""

    model_config = ConfigDict(extra="forbid")

    recommended: bool
    doc_count: int = Field(..., ge=0)
    passage_count: int = Field(..., ge=0)
    cross_lingual_gap: bool
    doc_threshold: int = SEMANTIC_DOC_THRESHOLD
    passage_threshold: int = SEMANTIC_PASSAGE_THRESHOLD
    reasons: list[str] = Field(default_factory=list)
    sqlite_vec_available: bool
    remediation: str | None = None


class SemanticIndexBuildStats(BaseModel):
    """Summary metrics produced by ``build_semantic_index``."""

    model_config = ConfigDict(extra="forbid")

    db_path: str
    backend: SemanticBackendKind
    embedder_model: str
    dimensions: int = Field(..., ge=1)
    indexed_vectors: int = Field(..., ge=0)
    built_at: str
    elapsed_ms: float = Field(..., ge=0.0)


class HybridSearchResult(BaseModel):
    """Structured result returned by ``query_hybrid`` (hybrid RRF or FTS5 fallback)."""

    model_config = ConfigDict(extra="forbid")

    query: str
    mode: HybridMode
    semantic_requested: bool
    semantic_used: bool
    fts_count: int = Field(default=0, ge=0)
    vec_count: int = Field(default=0, ge=0)
    rrf_k: int = Field(default=DEFAULT_RRF_K, ge=1)
    warning_code: str | None = None
    warning_message: str | None = None
    remediation: str | None = None
    hits: list[SearchHit] = Field(default_factory=list)


def should_enable_semantic(
    doc_count: int,
    passage_count: int = 0,
    cross_lingual_gap: bool = False,
) -> SemanticThresholdAdvice:
    """Advise whether ``--extra semantic`` (``sqlite-vec``) should be enabled (ADR-008).

    Enforces the locked v2.0 opt-in triggers:
    - ``doc_count > 2,000`` documents, OR
    - ``passage_count > 50,000`` passages, OR
    - explicit ``cross_lingual_gap=True`` (e.g. TR<->EN conceptual retrieval gap).
    """
    if doc_count < 0 or passage_count < 0:
        raise ValueError("doc_count and passage_count must be non-negative.")

    reasons: list[str] = []
    if doc_count > SEMANTIC_DOC_THRESHOLD:
        reasons.append(f"doc_count_exceeded ({doc_count} > {SEMANTIC_DOC_THRESHOLD})")
    if passage_count > SEMANTIC_PASSAGE_THRESHOLD:
        reasons.append(f"passage_count_exceeded ({passage_count} > {SEMANTIC_PASSAGE_THRESHOLD})")
    if cross_lingual_gap:
        reasons.append("cross_lingual_gap_declared")

    recommended = bool(reasons)
    if not recommended:
        reasons.append("below_thresholds_use_fts5_or_in_memory")

    available = is_sqlite_vec_available()
    remediation = (
        "Install optional semantic retrieval via `uv sync --extra semantic`."
        if (recommended and not available)
        else None
    )
    return SemanticThresholdAdvice(
        recommended=recommended,
        doc_count=doc_count,
        passage_count=passage_count,
        cross_lingual_gap=cross_lingual_gap,
        reasons=reasons,
        sqlite_vec_available=available,
        remediation=remediation,
    )


def serialize_float32(vector: Sequence[float]) -> bytes:
    """Pack a float vector as little-endian float32 bytes compatible with ``sqlite-vec``."""
    return struct.pack(f"<{len(vector)}f", *(float(v) for v in vector))


def deserialize_float32(blob: bytes) -> np.ndarray:
    """Unpack little-endian float32 bytes into a 1D numpy float32 array."""
    return np.frombuffer(blob, dtype="<f4")


def cosine_similarity(
    vec_a: np.ndarray | Sequence[float],
    vec_b: np.ndarray | Sequence[float],
) -> float:
    """Compute cosine similarity in ``[-1.0, 1.0]`` safely (returns 0.0 for zero/non-finite)."""
    arr_a = np.asarray(vec_a, dtype=np.float64)
    arr_b = np.asarray(vec_b, dtype=np.float64)
    if arr_a.size == 0 or arr_a.shape != arr_b.shape:
        return 0.0
    if not (np.all(np.isfinite(arr_a)) and np.all(np.isfinite(arr_b))):
        return 0.0
    norm_a = float(np.linalg.norm(arr_a))
    norm_b = float(np.linalg.norm(arr_b))
    if not (math.isfinite(norm_a) and math.isfinite(norm_b)) or norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    denom = norm_a * norm_b
    if not math.isfinite(denom) or denom == 0.0:
        return 0.0
    dot_val = float(np.dot(arr_a, arr_b))
    if not math.isfinite(dot_val):
        return 0.0
    sim = dot_val / denom
    if not math.isfinite(sim):
        return 0.0
    return max(-1.0, min(1.0, sim))


def reciprocal_rank_fusion(
    fts_hits: Sequence[SearchHit],
    vec_hits: Sequence[SearchHit],
    k: int = DEFAULT_RRF_K,
    *,
    limit: int | None = None,
) -> list[SearchHit]:
    """Deterministically fuse FTS5 BM25 hits and cosine vector hits via RRF (Cormack et al., 2009).

    Score: ``sum(1 / (k + rank_i))`` for 1-based rank ``rank_i`` across all input lists,
    with deterministic tie-breaking by ``(-rrf_score, record_id, kind)``.
    """
    if k < 1:
        raise ValueError("RRF smoothing constant k must be >= 1.")
    if limit is not None and limit <= 0:
        return []

    scores: dict[tuple[SearchKind, str], float] = {}
    merged: dict[tuple[SearchKind, str], SearchHit] = {}
    terms_by_key: dict[tuple[SearchKind, str], set[str]] = {}

    for hit_list in (fts_hits, vec_hits):
        seen_in_list: set[tuple[SearchKind, str]] = set()
        rank = 0
        for hit in hit_list:
            key = (hit.kind, hit.record_id)
            if key in seen_in_list:
                continue
            seen_in_list.add(key)
            rank += 1
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)

            if key not in merged:
                merged[key] = hit
                terms_by_key[key] = set(hit.matched_terms)
            else:
                terms_by_key[key].update(hit.matched_terms)
                prev = merged[key]
                # Preserve non-empty snippet / source_id / evidence_tier if one side lacked them
                if (not prev.snippet and hit.snippet) or (
                    prev.evidence_tier is None and hit.evidence_tier is not None
                ):
                    merged[key] = prev.model_copy(
                        update={
                            "snippet": prev.snippet or hit.snippet,
                            "source_id": prev.source_id or hit.source_id,
                            "evidence_tier": prev.evidence_tier or hit.evidence_tier,
                        }
                    )

    ordered = sorted(
        scores.items(),
        key=lambda item: (-item[1], item[0][1], item[0][0]),
    )
    if limit is not None:
        ordered = ordered[:limit]

    fused: list[SearchHit] = []
    for key, rrf_score in ordered:
        base = merged[key]
        fused.append(
            SearchHit(
                kind=base.kind,
                record_id=base.record_id,
                score=round(rrf_score, 8),
                title=base.title,
                snippet=base.snippet,
                source_id=base.source_id,
                evidence_tier=base.evidence_tier,
                matched_terms=sorted(terms_by_key[key]),
            )
        )
    return fused


def _load_sqlite_vec(conn: sqlite3.Connection) -> Any:
    """Lazy-import and load ``sqlite_vec`` extension into an open SQLite connection."""
    if not is_sqlite_vec_available():
        raise OptionalSemanticDependencyError("sqlite-vec")
    try:
        import sqlite_vec  # type: ignore[import-not-found]
    except ImportError as exc:
        raise OptionalSemanticDependencyError("sqlite-vec") from exc

    enable_ext = getattr(conn, "enable_load_extension", None)
    if callable(enable_ext):
        enable_ext(True)
    try:
        load_fn = getattr(sqlite_vec, "load", None)
        if callable(load_fn):
            load_fn(conn)
    finally:
        if callable(enable_ext):
            enable_ext(False)
    return sqlite_vec


def _encode_vector_blob(sqlite_vec_mod: Any, vec: Sequence[float]) -> bytes:
    ser_fn = getattr(sqlite_vec_mod, "serialize_float32", None)
    if callable(ser_fn):
        raw = ser_fn(list(vec))
        if isinstance(raw, (bytes, bytearray)):
            return bytes(raw)
    return serialize_float32(vec)


def _load_index_documents_for_embedding(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT
            d.kind,
            d.record_id,
            COALESCE(sm.record_id, em.source_id) AS source_id,
            COALESCE(
                sm.evidence_tier, em.evidence_tier, cm.strongest_evidence_tier
            ) AS evidence_tier,
            COALESCE(sm.title, em.title, cm.title, d.title) AS display_title,
            COALESCE(sm.snippet, em.snippet, cm.snippet, '') AS snippet,
            d.title,
            d.body,
            COALESCE(sm.evidence_tier, em_sm.evidence_tier) AS eff_source_tier,
            COALESCE(sm.lifecycle_status, em_sm.lifecycle_status) AS eff_lifecycle_status
        FROM docs_fts d
        LEFT JOIN sources_meta sm
            ON d.kind = 'source' AND d.record_id = sm.record_id
        LEFT JOIN evidence_meta em
            ON d.kind = 'evidence' AND d.record_id = em.record_id
        LEFT JOIN sources_meta em_sm
            ON d.kind = 'evidence' AND em.source_id = em_sm.record_id
        LEFT JOIN claims_meta cm
            ON d.kind = 'claim' AND d.record_id = cm.record_id
        ORDER BY d.kind ASC, d.record_id ASC
        """
    ).fetchall()
    docs: list[dict[str, Any]] = []
    for row in rows:
        ev_tier = str(row[3]) if row[3] is not None else None
        eff_source_tier = str(row[8]) if row[8] is not None else None
        eff_lifecycle = str(row[9]) if row[9] is not None else None
        is_excluded = int(
            (ev_tier in _EXCLUDED_SOURCE_TIERS)
            or (eff_source_tier in _EXCLUDED_SOURCE_TIERS)
            or (eff_lifecycle in _EXCLUDED_LIFECYCLE_STATUSES)
        )
        docs.append(
            {
                "kind": str(row[0]),
                "record_id": str(row[1]),
                "source_id": str(row[2]) if row[2] is not None else None,
                "evidence_tier": ev_tier,
                "display_title": str(row[4]),
                "snippet": str(row[5]),
                "embed_text": f"{row[6]} {row[7]}".strip(),
                "is_excluded": is_excluded,
            }
        )
    return docs


def lsa_model_path(ws: Workspace) -> Path:
    """Return the path to the persisted Tier S0 LSA model ``.research/lsa_model.npz``."""
    return ws.research_dir / "lsa_model.npz"


def resolve_default_embedder(
    ws: Workspace,
    *,
    target_dimensions: int = 128,
    min_lsa_docs: int = 4,
    auto_rebuild: bool = True,
) -> Embedder:
    """Resolve the zero-new-dep Tier S0 embedder for ``ws`` (persisted SVD/LSA or Hashing TF-IDF).

    - When the workspace index has ``>= min_lsa_docs`` eligible documents, fits (or reloads
      cached ``.research/lsa_model.npz``) a deterministic ``TruncatedSvdLsaEmbedder``.
    - When the corpus has fewer than ``min_lsa_docs`` documents (or degenerate vocabulary),
      falls back deterministically to a corpus-fitted ``HashingTfIdfEmbedder``.
    """
    db_path = index_db_path(ws)
    if not db_path.is_file():
        if not auto_rebuild:
            raise FileNotFoundError(
                f"Derived index not found at {db_path}; run 'ri index rebuild' first."
            )
        rebuild_index(ws)

    with contextlib.closing(_connect_sqlite(db_path)) as conn:
        docs = _load_index_documents_for_embedding(conn)

    # Prefer fitting LSA basis strictly on non-excluded documents so retracted/unverified
    # spam cannot distort latent semantic axes; fall back to all docs only if too few.
    eligible_texts = [d["embed_text"] for d in docs if not d["is_excluded"] and d["embed_text"]]
    corpus_texts = (
        eligible_texts
        if len(eligible_texts) >= min_lsa_docs
        else [d["embed_text"] for d in docs if d["embed_text"]]
    )
    corpus_sha = sha256_bytes("\n".join(corpus_texts).encode("utf-8"))

    if len(corpus_texts) >= min_lsa_docs:
        model_file = lsa_model_path(ws)
        if model_file.is_file():
            try:
                loaded = TruncatedSvdLsaEmbedder.load(model_file)
                if loaded.corpus_sha256 == corpus_sha and loaded.dimensions >= 2:
                    return loaded
            except Exception:  # noqa: BLE001
                pass
        try:
            lsa = TruncatedSvdLsaEmbedder(
                target_dimensions=target_dimensions,
                model_name=f"lsa-svd-s0-{corpus_sha[:12]}",
            ).fit(corpus_texts, corpus_sha256=corpus_sha)
            try:
                lsa.save(model_file)
            except OSError:
                pass
            return lsa
        except ValueError:
            pass

    fallback = HashingTfIdfEmbedder(
        dimensions=min(max(target_dimensions, 16), 128),
        model_name=f"hashing-tfidf-s0-{corpus_sha[:12]}",
    )
    if corpus_texts:
        fallback.fit(corpus_texts)
    return fallback


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name});").fetchall()
    return {str(row[1]) for row in rows}


def build_semantic_index(
    ws: Workspace,
    *,
    embedder: Embedder,
    rebuild_fts_first: bool = False,
) -> SemanticIndexBuildStats:
    """Build ``sqlite-vec`` vector tables alongside FTS5 inside ``.research/index.db``."""
    if not is_sqlite_vec_available():
        raise OptionalSemanticDependencyError("sqlite-vec")

    t0 = time.perf_counter()
    db_path = index_db_path(ws)
    if rebuild_fts_first or not db_path.is_file():
        rebuild_index(ws)

    dims = int(embedder.dimensions)
    if dims <= 0:
        raise ValueError("embedder.dimensions must be > 0.")

    built_at = utc_now_iso()
    with contextlib.closing(_connect_sqlite(db_path)) as conn:
        sqlite_vec_mod = _load_sqlite_vec(conn)
        docs = _load_index_documents_for_embedding(conn)
        texts = [d["embed_text"] for d in docs]
        vectors = embedder.embed(texts) if texts else []

        # Validate all vector dimensions & encode blobs BEFORE mutating existing DB tables
        # so an error never wipes an existing semantic index (AUD-041).
        if len(vectors) != len(docs):
            raise ValueError(
                f"Embedder returned {len(vectors)} vector(s) for {len(docs)} document(s)."
            )
        encoded_rows: list[tuple[int, dict[str, Any], bytes]] = []
        for row_id, (doc, vec) in enumerate(zip(docs, vectors, strict=True), start=1):
            if len(vec) != dims:
                raise ValueError(
                    f"Vector dimensionality mismatch: expected {dims}, got {len(vec)}."
                )
            if not all(math.isfinite(float(x)) for x in vec):
                raise ValueError(
                    f"Non-finite vector component detected for document {doc['record_id']!r}."
                )
            encoded_rows.append((row_id, doc, _encode_vector_blob(sqlite_vec_mod, vec)))

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS docs_vec_meta (
                vec_rowid INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                record_id TEXT NOT NULL,
                source_id TEXT,
                evidence_tier TEXT,
                is_excluded INTEGER NOT NULL DEFAULT 0,
                title TEXT NOT NULL,
                snippet TEXT NOT NULL,
                embedding_f32 BLOB NOT NULL,
                UNIQUE(kind, record_id)
            );
            """
        )
        if "is_excluded" not in _table_columns(conn, "docs_vec_meta"):
            conn.execute(
                "ALTER TABLE docs_vec_meta ADD COLUMN is_excluded INTEGER NOT NULL DEFAULT 0;"
            )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_docs_vec_meta_kind ON docs_vec_meta(kind);")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_docs_vec_meta_tier ON docs_vec_meta(evidence_tier);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_docs_vec_meta_excl ON docs_vec_meta(is_excluded);"
        )

        backend: SemanticBackendKind = "sqlite_vec_vec0"
        vec0_schema = "none"
        has_vec0 = False
        conn.execute("DROP TABLE IF EXISTS docs_vec;")
        try:
            # Prefer sqlite-vec >= 0.1.6 native partition key + metadata columns so filters
            # run INSIDE KNN search with zero post-filter starvation (R23-006 / R23-031).
            conn.execute(
                f"CREATE VIRTUAL TABLE docs_vec USING vec0("
                f"kind TEXT PARTITION KEY, "
                f"evidence_tier TEXT, "
                f"is_excluded INTEGER, "
                f"embedding float[{dims}] distance_metric=cosine);"
            )
            has_vec0 = True
            vec0_schema = "partitioned_v1"
        except sqlite3.OperationalError:
            try:
                conn.execute(
                    f"CREATE VIRTUAL TABLE docs_vec USING vec0("
                    f"embedding float[{dims}] distance_metric=cosine);"
                )
                has_vec0 = True
                vec0_schema = "legacy_v0"
            except sqlite3.OperationalError:
                backend = "sqlite_vec_blob_compat"
                vec0_schema = "none"

        meta_params = [
            (
                row_id,
                doc["kind"],
                doc["record_id"],
                doc["source_id"],
                doc["evidence_tier"],
                int(doc["is_excluded"]),
                doc["display_title"],
                doc["snippet"],
                blob,
            )
            for row_id, doc, blob in encoded_rows
        ]

        with conn:
            conn.execute("DELETE FROM docs_vec_meta;")
            conn.executemany(
                """
                INSERT INTO docs_vec_meta (
                    vec_rowid, kind, record_id, source_id, evidence_tier,
                    is_excluded, title, snippet, embedding_f32
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                meta_params,
            )
            if has_vec0:
                if vec0_schema == "partitioned_v1":
                    conn.executemany(
                        "INSERT INTO docs_vec(rowid, kind, evidence_tier, is_excluded, embedding) "
                        "VALUES (?, ?, ?, ?, ?)",
                        [
                            (
                                row_id,
                                doc["kind"],
                                doc["evidence_tier"] or "",
                                int(doc["is_excluded"]),
                                blob,
                            )
                            for row_id, doc, blob in encoded_rows
                        ],
                    )
                else:
                    conn.executemany(
                        "INSERT INTO docs_vec(rowid, embedding) VALUES (?, ?)",
                        [(row_id, blob) for row_id, _, blob in encoded_rows],
                    )

            conn.executemany(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                [
                    ("semantic_backend", backend),
                    ("semantic_vec0_schema", vec0_schema),
                    ("semantic_schema_version", _SEMANTIC_SCHEMA_VERSION),
                    ("semantic_model", embedder.model_name),
                    ("semantic_dimensions", str(dims)),
                    ("semantic_count", str(len(docs))),
                    ("semantic_built_at", built_at),
                ],
            )
        conn.commit()

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return SemanticIndexBuildStats(
        db_path=str(db_path),
        backend=backend,
        embedder_model=embedder.model_name,
        dimensions=dims,
        indexed_vectors=len(docs),
        built_at=built_at,
        elapsed_ms=elapsed_ms,
    )


def _has_compatible_semantic_table(conn: sqlite3.Connection, embedder: Embedder) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='docs_vec_meta'"
    ).fetchone()
    if row is None:
        return False
    if "is_excluded" not in _table_columns(conn, "docs_vec_meta"):
        return False
    meta_rows = conn.execute(
        "SELECT key, value FROM index_meta WHERE key IN ("
        "'semantic_model', 'semantic_dimensions', 'semantic_schema_version')"
    ).fetchall()
    meta = {str(k): str(v) for k, v in meta_rows}
    return (
        meta.get("semantic_model") == embedder.model_name
        and meta.get("semantic_dimensions") == str(embedder.dimensions)
        and meta.get("semantic_schema_version") == _SEMANTIC_SCHEMA_VERSION
    )


def _legacy_exclusion_filter_sql(alias: str = "m") -> tuple[str, list[str]]:
    """Fail-closed SQL exclusion clause for legacy ``docs_vec_meta`` tables lacking is_excluded."""
    tier_ph = ", ".join("?" for _ in _EXCLUDED_SOURCE_TIERS)
    lc_ph = ", ".join("?" for _ in _EXCLUDED_LIFECYCLE_STATUSES)
    sql = (
        f"({alias}.evidence_tier IS NULL OR {alias}.evidence_tier NOT IN ({tier_ph})) "
        f"AND NOT EXISTS ("
        f"SELECT 1 FROM sources_meta sm_ex "
        f"WHERE sm_ex.record_id = COALESCE({alias}.source_id, {alias}.record_id) "
        f"AND (sm_ex.evidence_tier IN ({tier_ph}) OR sm_ex.lifecycle_status IN ({lc_ph}))"
        f")"
    )
    params = [*_EXCLUDED_SOURCE_TIERS, *_EXCLUDED_SOURCE_TIERS, *_EXCLUDED_LIFECYCLE_STATUSES]
    return sql, params


def query_vector_index(
    ws: Workspace,
    query: str,
    *,
    embedder: Embedder,
    kind: IndexKind = "all",
    evidence_tier: EvidenceTier | str | None = None,
    limit: int = 20,
    min_score: float = 1e-6,
    include_excluded: bool = False,
) -> list[SearchHit]:
    """Query ``sqlite-vec`` embeddings in ``.research/index.db`` ranked by cosine similarity.

    Fail-closed by default (``include_excluded=False``): excludes ``RETRACTED_BLOCKED``,
    ``UNVERIFIED_BLOCKED``, and ``screened_out`` records (including linked evidence).
    """
    if kind not in _VALID_KINDS:
        raise ValueError(
            f"Unsupported index query kind {kind!r}; expected one of {sorted(_VALID_KINDS)}."
        )
    if not query.strip() or limit <= 0:
        return []
    if not is_sqlite_vec_available():
        raise OptionalSemanticDependencyError("sqlite-vec")

    db_path = index_db_path(ws)
    if not db_path.is_file():
        raise FileNotFoundError(
            f"Derived index not found at {db_path}; run 'ri index rebuild' first."
        )

    tier_val: str | None = None
    if evidence_tier is not None:
        tier_val = (
            evidence_tier.value
            if isinstance(evidence_tier, EvidenceTier)
            else str(evidence_tier).strip()
        ) or None

    q_vecs = embedder.embed([query])
    if not q_vecs:
        return []
    q_arr = np.asarray(q_vecs[0], dtype=np.float32)

    with contextlib.closing(_connect_sqlite(db_path)) as conn:
        sqlite_vec_mod = _load_sqlite_vec(conn)
        has_meta = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='docs_vec_meta'"
        ).fetchone()
        if has_meta is None:
            return []

        has_is_excluded_col = "is_excluded" in _table_columns(conn, "docs_vec_meta")
        has_vec0 = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='docs_vec'"
        ).fetchone()
        vec0_schema_row = conn.execute(
            "SELECT value FROM index_meta WHERE key = 'semantic_vec0_schema'"
        ).fetchone()
        vec0_schema = str(vec0_schema_row[0]) if vec0_schema_row is not None else "legacy_v0"

        if has_vec0 is not None:
            q_blob = _encode_vector_blob(sqlite_vec_mod, q_vecs[0])
            clauses: list[str] = []
            if vec0_schema == "partitioned_v1":
                candidate_k = max(int(limit), 20)
                params: list[Any] = [q_blob, candidate_k]
                if kind != "all":
                    clauses.append("v.kind = ?")
                    params.append(kind)
                if tier_val is not None:
                    clauses.append("v.evidence_tier = ?")
                    params.append(tier_val)
                if not include_excluded:
                    clauses.append("v.is_excluded = 0")
            else:
                candidate_k = max(int(limit) * 8, 80)
                params = [q_blob, candidate_k]
                if kind != "all":
                    clauses.append("m.kind = ?")
                    params.append(kind)
                if tier_val is not None:
                    clauses.append("m.evidence_tier = ?")
                    params.append(tier_val)
                if not include_excluded:
                    if has_is_excluded_col:
                        clauses.append("m.is_excluded = 0")
                    else:
                        ex_sql, ex_params = _legacy_exclusion_filter_sql("m")
                        clauses.append(ex_sql)
                        params.extend(ex_params)

            where_extra = (" AND " + " AND ".join(clauses)) if clauses else ""
            rows = conn.execute(
                f"""
                SELECT
                    m.kind,
                    m.record_id,
                    m.source_id,
                    m.evidence_tier,
                    m.title,
                    m.snippet,
                    (1.0 - v.distance) AS cosine_sim
                FROM docs_vec v
                INNER JOIN docs_vec_meta m ON m.vec_rowid = v.rowid
                WHERE v.embedding MATCH ? AND k = ?{where_extra}
                ORDER BY v.distance ASC, m.record_id ASC
                LIMIT ?
                """,
                [*params, int(limit)],
            ).fetchall()
            hits: list[SearchHit] = []
            for r_kind, rec_id, src_id, ev_tier, title, snippet, sim in rows:
                score = float(sim)
                if score < min_score:
                    continue
                hit_kind: SearchKind = r_kind
                hits.append(
                    SearchHit(
                        kind=hit_kind,
                        record_id=str(rec_id),
                        score=round(score, 6),
                        title=str(title),
                        snippet=str(snippet),
                        source_id=str(src_id) if src_id is not None else None,
                        evidence_tier=str(ev_tier) if ev_tier is not None else None,
                        matched_terms=[],
                    )
                )
            return hits

        # Blob-backed cosine scan (used when sqlite_vec is mocked without a native vec0 binary)
        clauses = []
        params = []
        if kind != "all":
            clauses.append("m.kind = ?")
            params.append(kind)
        if tier_val is not None:
            clauses.append("m.evidence_tier = ?")
            params.append(tier_val)
        if not include_excluded:
            if has_is_excluded_col:
                clauses.append("m.is_excluded = 0")
            else:
                ex_sql, ex_params = _legacy_exclusion_filter_sql("m")
                clauses.append(ex_sql)
                params.extend(ex_params)
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"""
            SELECT m.kind, m.record_id, m.source_id, m.evidence_tier,
                   m.title, m.snippet, m.embedding_f32
            FROM docs_vec_meta m{where_sql}
            """,
            params,
        ).fetchall()

    scored: list[tuple[float, str, SearchKind, dict[str, Any]]] = []
    for r_kind, rec_id, src_id, ev_tier, title, snippet, blob in rows:
        doc_arr = deserialize_float32(bytes(blob))
        if doc_arr.size != q_arr.size:
            continue
        sim = cosine_similarity(q_arr, doc_arr)
        if sim < min_score:
            continue
        scored.append(
            (
                sim,
                str(rec_id),
                r_kind,
                {
                    "source_id": str(src_id) if src_id is not None else None,
                    "evidence_tier": str(ev_tier) if ev_tier is not None else None,
                    "title": str(title),
                    "snippet": str(snippet),
                },
            )
        )

    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [
        SearchHit(
            kind=r_kind,
            record_id=rec_id,
            score=round(sim, 6),
            title=meta["title"],
            snippet=meta["snippet"],
            source_id=meta["source_id"],
            evidence_tier=meta["evidence_tier"],
            matched_terms=[],
        )
        for sim, rec_id, r_kind, meta in scored[:limit]
    ]


def query_hybrid(
    ws: Workspace,
    query: str,
    *,
    embedder: Embedder | None = None,
    enable_semantic: bool = False,
    kind: IndexKind = "all",
    evidence_tier: EvidenceTier | str | None = None,
    limit: int = 20,
    rrf_k: int = DEFAULT_RRF_K,
    auto_rebuild: bool = True,
    auto_build_vectors: bool = True,
    include_excluded: bool = False,
) -> HybridSearchResult:
    """Execute FTS5-only or hybrid FTS5 + ``sqlite-vec`` RRF search with graceful fallback.

    - ``enable_semantic=False`` (default): runs ``query_fts`` directly (zero semantic overhead).
    - ``enable_semantic=True``: if ``sqlite-vec`` or embeddings are unavailable, gracefully
      falls back to ``query_fts`` with ``warning_code='SEMANTIC_FALLBACK_FTS5'``.
    - ``include_excluded=False`` (default): fail-closed exclusion of ``RETRACTED_BLOCKED``,
      ``UNVERIFIED_BLOCKED``, and ``screened_out`` sources across BOTH FTS5 and vector results.
    """
    if kind not in _VALID_KINDS:
        raise ValueError(
            f"Unsupported index query kind {kind!r}; expected one of {sorted(_VALID_KINDS)}."
        )

    if not enable_semantic:
        fts_hits = query_fts(
            ws,
            query,
            kind=kind,
            evidence_tier=evidence_tier,
            limit=limit,
            auto_rebuild=auto_rebuild,
            include_excluded=include_excluded,
        )
        return HybridSearchResult(
            query=query,
            mode="fts5_only",
            semantic_requested=False,
            semantic_used=False,
            fts_count=len(fts_hits),
            vec_count=0,
            rrf_k=rrf_k,
            hits=fts_hits,
        )

    candidate_limit = max(limit * 3, 30) if limit > 0 else 0
    fts_hits = query_fts(
        ws,
        query,
        kind=kind,
        evidence_tier=evidence_tier,
        limit=candidate_limit,
        auto_rebuild=auto_rebuild,
        include_excluded=include_excluded,
    )

    if not is_sqlite_vec_available():
        return HybridSearchResult(
            query=query,
            mode="fts5_fallback",
            semantic_requested=True,
            semantic_used=False,
            fts_count=len(fts_hits[:limit]),
            vec_count=0,
            rrf_k=rrf_k,
            warning_code=SEMANTIC_FALLBACK_CODE,
            warning_message=(
                "Optional dependency 'sqlite-vec' is not installed; "
                "falling back to SQLite FTS5 BM25 search."
            ),
            remediation="Install optional semantic search via `uv sync --extra semantic`.",
            hits=fts_hits[:limit],
        )

    if embedder is None:
        return HybridSearchResult(
            query=query,
            mode="fts5_fallback",
            semantic_requested=True,
            semantic_used=False,
            fts_count=len(fts_hits[:limit]),
            vec_count=0,
            rrf_k=rrf_k,
            warning_code=SEMANTIC_FALLBACK_CODE,
            warning_message=(
                "No semantic embedder or vector index is configured; "
                "falling back to SQLite FTS5 BM25 search."
            ),
            remediation=(
                "Pass a configured Embedder (or resolve_default_embedder(ws)) to "
                "build_semantic_index()/query_hybrid() to enable sqlite-vec hybrid RRF retrieval."
            ),
            hits=fts_hits[:limit],
        )

    db_path = index_db_path(ws)
    needs_build = True
    if db_path.is_file():
        with contextlib.closing(_connect_sqlite(db_path)) as conn:
            needs_build = not _has_compatible_semantic_table(conn, embedder)

    if needs_build:
        if not auto_build_vectors:
            return HybridSearchResult(
                query=query,
                mode="fts5_fallback",
                semantic_requested=True,
                semantic_used=False,
                fts_count=len(fts_hits[:limit]),
                vec_count=0,
                rrf_k=rrf_k,
                warning_code=SEMANTIC_FALLBACK_CODE,
                warning_message=(
                    "Semantic vector embeddings have not been built for this embedder; "
                    "falling back to SQLite FTS5 BM25 search."
                ),
                remediation="Run build_semantic_index(ws, embedder=...) to populate vectors.",
                hits=fts_hits[:limit],
            )
        build_semantic_index(ws, embedder=embedder, rebuild_fts_first=False)

    vec_hits = query_vector_index(
        ws,
        query,
        embedder=embedder,
        kind=kind,
        evidence_tier=evidence_tier,
        limit=candidate_limit,
        include_excluded=include_excluded,
    )
    if not vec_hits and not fts_hits:
        return HybridSearchResult(
            query=query,
            mode="hybrid_rrf",
            semantic_requested=True,
            semantic_used=True,
            fts_count=0,
            vec_count=0,
            rrf_k=rrf_k,
            hits=[],
        )

    fused = reciprocal_rank_fusion(fts_hits, vec_hits, k=rrf_k, limit=limit)
    return HybridSearchResult(
        query=query,
        mode="hybrid_rrf",
        semantic_requested=True,
        semantic_used=True,
        fts_count=len(fts_hits),
        vec_count=len(vec_hits),
        rrf_k=rrf_k,
        hits=fused,
    )
