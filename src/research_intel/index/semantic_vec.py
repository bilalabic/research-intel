"""Opt-in ``--extra semantic`` (``sqlite-vec``) hybrid vector + FTS5 RRF retrieval (ADR-008).

CRITICAL: ``sqlite_vec``, ``model2vec``, and ``fastembed`` are NEVER imported at module load
time so core ``research-intel`` stays zero-ML-dependency and 100% Python 3.14 compatible.
When ``sqlite-vec`` or an embedder is unavailable, ``query_hybrid`` gracefully falls back to
SQLite FTS5 BM25 with a structured ``SEMANTIC_FALLBACK_FTS5`` warning.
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
from typing import Any, Literal, Protocol, cast, runtime_checkable

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_intel.core.io_utils import (
    _is_retryable_replace_error,
    atomic_replace,
    read_json,
    sha256_bytes,
    workspace_file_lock,
)
from research_intel.core.security import resolve_safe_path
from research_intel.core.text import fold_tr
from research_intel.core.workspace import Workspace
from research_intel.index.sqlite_fts import (
    IndexKind,
    _connect_sqlite,
    index_db_path,
    is_index_fresh_fast,
    query_fts,
    rebuild_index,
    sync_index,
)
from research_intel.knowledge.search_mem import SearchHit, SearchKind, tokenize_tr
from research_intel.schemas.common import EvidenceTier, utc_now_iso

SEMANTIC_DOC_THRESHOLD = 2000
SEMANTIC_PASSAGE_THRESHOLD = 50_000
DEFAULT_RRF_K = 60
SEMANTIC_FALLBACK_CODE = "SEMANTIC_FALLBACK_FTS5"
SEMANTIC_EMBEDDER_FALLBACK_CODE = "SEMANTIC_EMBEDDER_FALLBACK"
DEFAULT_MODEL2VEC_MODEL = "minishlab/potion-multilingual-128M"
DEFAULT_FASTEMBED_MODEL = "intfloat/multilingual-e5-small"
_SEMANTIC_SCHEMA_VERSION = "2"

HybridMode = Literal["fts5_only", "hybrid_rrf", "fts5_fallback"]
SemanticBackendKind = Literal["sqlite_vec_vec0", "sqlite_vec_blob_compat"]
SemanticKind = Literal["source", "evidence", "claim", "passage"]
SemanticIndexKind = Literal["all", "source", "evidence", "claim", "passage"]

_VALID_KINDS: frozenset[str] = frozenset({"all", "source", "evidence", "claim", "passage"})
_VALID_EMBEDDER_PREFERENCES: frozenset[str] = frozenset(
    {"auto", "lsa", "hashing", "model2vec", "fastembed"}
)
_EXCLUDED_SOURCE_TIERS: tuple[str, ...] = ("UNVERIFIED_BLOCKED", "RETRACTED_BLOCKED")
_EXCLUDED_LIFECYCLE_STATUSES: tuple[str, ...] = (
    "screened_out",
    "blocked_unverified",
    "blocked_retracted",
    "excluded_pre_screening",
)


class OptionalSemanticDependencyError(ImportError):
    """Raised when an opt-in semantic dep (``sqlite-vec``/``model2vec``/``fastembed``) is absent."""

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


def _is_optional_package_available(module_name: str) -> bool:
    """Return True if ``module_name`` is importable without importing it eagerly."""
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def is_sqlite_vec_available() -> bool:
    """Return True if ``sqlite_vec`` is importable without importing it at module load."""
    return _is_optional_package_available("sqlite_vec")


def is_model2vec_available() -> bool:
    """Return True if optional ``model2vec`` is importable without importing it at module load."""
    return _is_optional_package_available("model2vec")


def is_fastembed_available() -> bool:
    """Return True if optional ``fastembed`` is importable without importing it at module load."""
    return _is_optional_package_available("fastembed")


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
    def load(
        cls,
        path: Path,
        *,
        max_attempts: int = 5,
        base_delay_sec: float = 0.02,
    ) -> TruncatedSvdLsaEmbedder:
        """Load a persisted LSA model strictly with ``allow_pickle=False``."""
        attempts = max(1, int(max_attempts))
        delay = max(0.0, float(base_delay_sec))
        for attempt in range(attempts):
            try:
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
            except OSError as exc:
                if attempt + 1 >= attempts or not _is_retryable_replace_error(exc):
                    raise
                time.sleep(delay * (2**attempt))
        raise RuntimeError(f"Failed to load persisted LSA model from {path}.")  # pragma: no cover


LsaTfIdfEmbedder = TruncatedSvdLsaEmbedder


def _validate_positive_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer (> 0).")
    return int(value)


def _extract_model_dim_hint(model: Any) -> int | None:
    """Inspect common static dimension attributes on a dense embedding model object."""
    for attr in ("dim", "dimensions", "embedding_dim", "embedding_size"):
        raw = getattr(model, attr, None)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return int(raw)
    emb_matrix = getattr(model, "embedding", None)
    shape = getattr(emb_matrix, "shape", None)
    if isinstance(shape, tuple) and len(shape) == 2:
        col_dim = shape[1]
        if isinstance(col_dim, int) and not isinstance(col_dim, bool) and col_dim > 0:
            return int(col_dim)
    inner = getattr(model, "model", None)
    if inner is not None and inner is not model:
        return _extract_model_dim_hint(inner)
    return None


def _validate_and_normalize_vectors(
    raw_vectors: Any,
    *,
    expected_count: int,
    expected_dimensions: int | None,
    model_name: str,
) -> tuple[list[list[float]], int]:
    """Validate fixed finite dimensionality and L2-normalize embedding vectors."""
    if expected_count == 0:
        return [], expected_dimensions or 0

    if isinstance(raw_vectors, np.ndarray):
        if raw_vectors.ndim != 2:
            raise ValueError(
                f"Embedder {model_name!r} returned a {raw_vectors.ndim}D array; expected 2D."
            )
        rows: list[Any] = [raw_vectors[i] for i in range(raw_vectors.shape[0])]
    else:
        rows = list(raw_vectors)

    if len(rows) != expected_count:
        raise ValueError(
            f"Embedder {model_name!r} returned {len(rows)} vector(s) for "
            f"{expected_count} input text(s)."
        )

    dims = expected_dimensions
    normalized: list[list[float]] = []
    for row in rows:
        arr = np.asarray(row, dtype=np.float64)
        if arr.ndim != 1 or arr.size == 0:
            raise ValueError(
                f"Embedder {model_name!r} returned invalid vector shape {arr.shape}; "
                "expected non-empty 1D vector."
            )
        row_dim = int(arr.size)
        if dims is None:
            dims = row_dim
        elif row_dim != dims:
            raise ValueError(
                f"Embedder {model_name!r} returned {row_dim} dims; expected {dims}."
            )
        if not np.all(np.isfinite(arr)):
            raise ValueError(
                f"Non-finite (NaN/Inf) embedding component returned by {model_name!r}."
            )
        max_abs = float(np.max(np.abs(arr)))
        if max_abs > 0.0:
            scaled = arr / max_abs
            norm = float(np.linalg.norm(scaled))
            if not math.isfinite(norm) or norm == 0.0:
                raise ValueError(f"Non-finite L2 norm returned by {model_name!r}.")
            unit = scaled / norm
            if not np.all(np.isfinite(unit)):
                raise ValueError(
                    f"Non-finite normalized vector produced by {model_name!r}."
                )
            normalized.append([float(v) for v in unit])
        else:
            normalized.append([0.0] * dims)

    if dims is None or dims <= 0:
        raise ValueError(f"Embedder {model_name!r} produced zero-dimensional vectors.")
    return normalized, dims


class Model2VecEmbedder:
    """Lazy optional wrapper around ``model2vec.StaticModel.from_pretrained(...)``.

    NEVER imports ``model2vec`` at module load time. Accepts an optional pre-loaded
    ``model`` (implementing ``.encode(texts)``) for deterministic offline unit tests,
    enforces fixed finite dimensionality, rejects NaN/Inf, and L2-normalizes outputs.
    """

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL2VEC_MODEL,
        *,
        model: Any | None = None,
        dimensions: int | None = None,
    ) -> None:
        if not isinstance(model_name, str) or not model_name.strip():
            raise ValueError("model_name must be a non-empty string.")
        self._model_name = model_name.strip()
        self._dimensions: int | None = (
            _validate_positive_int(dimensions, "dimensions") if dimensions is not None else None
        )
        if model is None and not is_model2vec_available():
            raise OptionalSemanticDependencyError(
                "model2vec",
                remediation="Install optional dense embeddings with: uv pip install model2vec",
            )
        if model is not None:
            if not callable(getattr(model, "encode", None)):
                raise TypeError("Pre-loaded model2vec model must provide a callable .encode().")
            hint = _extract_model_dim_hint(model)
            if self._dimensions is None and hint is not None:
                self._dimensions = hint
        self._model: Any | None = model

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        if not is_model2vec_available():
            raise OptionalSemanticDependencyError(
                "model2vec",
                remediation="Install optional dense embeddings with: uv pip install model2vec",
            )
        try:
            import model2vec  # type: ignore[import-not-found]
        except ImportError as exc:
            raise OptionalSemanticDependencyError(
                "model2vec",
                remediation="Install optional dense embeddings with: uv pip install model2vec",
            ) from exc
        static_cls = getattr(model2vec, "StaticModel", None)
        from_pretrained = getattr(static_cls, "from_pretrained", None)
        if not callable(from_pretrained):
            raise OptionalSemanticDependencyError(
                "model2vec",
                remediation=(
                    "Install a compatible 'model2vec' package providing "
                    "StaticModel.from_pretrained()."
                ),
            )
        loaded = from_pretrained(self._model_name)
        if not callable(getattr(loaded, "encode", None)):
            raise TypeError("Loaded model2vec StaticModel does not expose callable .encode().")
        self._model = loaded
        if self._dimensions is None:
            hint = _extract_model_dim_hint(loaded)
            if hint is not None:
                self._dimensions = hint
        return loaded

    @property
    def dimensions(self) -> int:
        if self._dimensions is not None:
            return self._dimensions
        model = self._ensure_model()
        if self._dimensions is not None:
            return self._dimensions
        raw = model.encode(["dimension probe"])
        _, dims = _validate_and_normalize_vectors(
            raw,
            expected_count=1,
            expected_dimensions=None,
            model_name=self._model_name,
        )
        self._dimensions = dims
        return dims

    @property
    def model_name(self) -> str:
        return self._model_name

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Encode ``texts`` into fixed-dimension L2-normalized float vectors."""
        if not texts:
            return []
        model = self._ensure_model()
        raw = model.encode(list(texts))
        vectors, dims = _validate_and_normalize_vectors(
            raw,
            expected_count=len(texts),
            expected_dimensions=self._dimensions,
            model_name=self._model_name,
        )
        if self._dimensions is None:
            self._dimensions = dims
        return vectors


class FastEmbedEmbedder:
    """Lazy optional wrapper around ``fastembed.TextEmbedding(...)``.

    NEVER imports ``fastembed`` at module load time. Accepts an optional pre-loaded
    ``model`` (implementing ``.embed(texts)``) for deterministic offline unit tests,
    enforces fixed finite dimensionality, rejects NaN/Inf, and L2-normalizes outputs.
    """

    def __init__(
        self,
        model_name: str = DEFAULT_FASTEMBED_MODEL,
        *,
        model: Any | None = None,
        dimensions: int | None = None,
    ) -> None:
        if not isinstance(model_name, str) or not model_name.strip():
            raise ValueError("model_name must be a non-empty string.")
        self._model_name = model_name.strip()
        self._dimensions: int | None = (
            _validate_positive_int(dimensions, "dimensions") if dimensions is not None else None
        )
        if model is None and not is_fastembed_available():
            raise OptionalSemanticDependencyError(
                "fastembed",
                remediation="Install optional dense embeddings with: uv pip install fastembed",
            )
        if model is not None:
            if not callable(getattr(model, "embed", None)):
                raise TypeError("Pre-loaded fastembed model must provide a callable .embed().")
            hint = _extract_model_dim_hint(model)
            if self._dimensions is None and hint is not None:
                self._dimensions = hint
        self._model: Any | None = model

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        if not is_fastembed_available():
            raise OptionalSemanticDependencyError(
                "fastembed",
                remediation="Install optional dense embeddings with: uv pip install fastembed",
            )
        try:
            import fastembed  # type: ignore[import-not-found]
        except ImportError as exc:
            raise OptionalSemanticDependencyError(
                "fastembed",
                remediation="Install optional dense embeddings with: uv pip install fastembed",
            ) from exc
        text_emb_cls = getattr(fastembed, "TextEmbedding", None)
        if not callable(text_emb_cls):
            raise OptionalSemanticDependencyError(
                "fastembed",
                remediation=(
                    "Install a compatible 'fastembed' package providing TextEmbedding()."
                ),
            )
        loaded = text_emb_cls(model_name=self._model_name)
        if not callable(getattr(loaded, "embed", None)):
            raise TypeError("Loaded fastembed TextEmbedding does not expose callable .embed().")
        self._model = loaded
        if self._dimensions is None:
            hint = _extract_model_dim_hint(loaded)
            if hint is not None:
                self._dimensions = hint
        return loaded

    @property
    def dimensions(self) -> int:
        if self._dimensions is not None:
            return self._dimensions
        model = self._ensure_model()
        if self._dimensions is not None:
            return self._dimensions
        raw = model.embed(["dimension probe"])
        _, dims = _validate_and_normalize_vectors(
            raw,
            expected_count=1,
            expected_dimensions=None,
            model_name=self._model_name,
        )
        self._dimensions = dims
        return dims

    @property
    def model_name(self) -> str:
        return self._model_name

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Encode ``texts`` into fixed-dimension L2-normalized float vectors."""
        if not texts:
            return []
        model = self._ensure_model()
        raw = model.embed(list(texts))
        vectors, dims = _validate_and_normalize_vectors(
            raw,
            expected_count=len(texts),
            expected_dimensions=self._dimensions,
            model_name=self._model_name,
        )
        if self._dimensions is None:
            self._dimensions = dims
        return vectors


def _build_tier_s0_embedder(
    corpus: Sequence[str] | None,
    *,
    dimensions: int,
    prefer_lsa: bool = True,
    model_name: str | None = None,
) -> Embedder:
    """Build deterministic zero-download Tier S0 embedder (LSA when possible, else Hashing)."""
    non_empty = [str(text) for text in (corpus or ()) if str(text).strip()]
    corpus_sha = sha256_bytes("\n".join(non_empty).encode("utf-8")) if non_empty else ""
    if prefer_lsa and len(non_empty) >= 4:
        try:
            lsa_name = model_name or f"lsa-svd-s0-{corpus_sha[:12]}"
            return LsaTfIdfEmbedder(
                target_dimensions=dimensions,
                model_name=lsa_name,
            ).fit(non_empty, corpus_sha256=corpus_sha)
        except ValueError:
            pass
    hash_name = model_name or (
        f"hashing-tfidf-s0-{corpus_sha[:12]}" if corpus_sha else "hashing-tfidf-local-v1"
    )
    hashing = HashingTfIdfEmbedder(dimensions=dimensions, model_name=hash_name)
    if non_empty:
        hashing.fit(non_empty)
    return hashing


def resolve_embedder(
    preference: str = "auto",
    *,
    corpus: Sequence[str] | None = None,
    dimensions: int = 128,
    model_name: str | None = None,
    strict: bool = False,
) -> tuple[Embedder, list[dict[str, Any]]]:
    """Resolve a pluggable ``Embedder`` with zero-download deterministic Tier S0 defaults.

    Supported ``preference`` values:
    - ``"auto"``: prefers zero-download Tier S0 ``LsaTfIdfEmbedder`` when ``corpus`` has
      ``>= 4`` non-empty documents (else ``HashingTfIdfEmbedder``); never triggers network
      downloads or imports optional ML packages.
    - ``"lsa"``: fits ``LsaTfIdfEmbedder`` (raises ``ValueError`` if ``strict=True`` and
      corpus cannot fit, else falls back to ``HashingTfIdfEmbedder`` with warning).
    - ``"hashing"``: returns ``HashingTfIdfEmbedder`` (fitted if ``corpus`` is non-empty).
    - ``"model2vec"`` / ``"fastembed"``: instantiates the lazy optional dense embedder when
      installed; when absent, raises ``OptionalSemanticDependencyError`` if ``strict=True``,
      or falls back deterministically to Tier S0 with a ``SEMANTIC_EMBEDDER_FALLBACK`` warning.
    """
    pref = preference.strip().lower()
    if pref not in _VALID_EMBEDDER_PREFERENCES:
        raise ValueError(
            f"Unsupported embedder preference {preference!r}; "
            f"expected one of {sorted(_VALID_EMBEDDER_PREFERENCES)}."
        )
    dims = _validate_positive_int(dimensions, "dimensions")

    if pref == "auto":
        return (
            _build_tier_s0_embedder(
                corpus, dimensions=dims, prefer_lsa=True, model_name=model_name
            ),
            [],
        )

    if pref == "hashing":
        return (
            _build_tier_s0_embedder(
                corpus, dimensions=dims, prefer_lsa=False, model_name=model_name
            ),
            [],
        )

    if pref == "lsa":
        non_empty = [str(text) for text in (corpus or ()) if str(text).strip()]
        corpus_sha = sha256_bytes("\n".join(non_empty).encode("utf-8")) if non_empty else ""
        default_lsa_name = f"lsa-svd-s0-{corpus_sha[:12]}" if corpus_sha else "lsa-svd-s0-v1"
        try:
            lsa = LsaTfIdfEmbedder(
                target_dimensions=dims,
                model_name=model_name or default_lsa_name,
            ).fit(non_empty, corpus_sha256=corpus_sha)
            return lsa, []
        except ValueError as exc:
            if strict:
                raise
            fallback = _build_tier_s0_embedder(corpus, dimensions=dims, prefer_lsa=False)
            return (
                fallback,
                [
                    {
                        "code": SEMANTIC_EMBEDDER_FALLBACK_CODE,
                        "requested": "lsa",
                        "fallback": fallback.model_name,
                        "fallback_backend": "hashing",
                        "message": (
                            f"Could not fit Tier S0 LSA embedder ({exc}); "
                            f"falling back deterministically to {fallback.model_name}."
                        ),
                        "remediation": (
                            "Provide at least 4 non-empty documents with distinct vocabulary "
                            "to fit LsaTfIdfEmbedder."
                        ),
                    }
                ],
            )

    if pref == "model2vec":
        if is_model2vec_available():
            return Model2VecEmbedder(model_name=model_name or DEFAULT_MODEL2VEC_MODEL), []
        remediation = "Install optional dense embeddings with: uv pip install model2vec"
        if strict:
            raise OptionalSemanticDependencyError("model2vec", remediation=remediation)
        fallback = _build_tier_s0_embedder(corpus, dimensions=dims, prefer_lsa=True)
        fb_backend = "lsa" if isinstance(fallback, TruncatedSvdLsaEmbedder) else "hashing"
        return (
            fallback,
            [
                {
                    "code": SEMANTIC_EMBEDDER_FALLBACK_CODE,
                    "requested": "model2vec",
                    "fallback": fallback.model_name,
                    "fallback_backend": fb_backend,
                    "message": (
                        "Optional dense embedder 'model2vec' is not installed; "
                        f"falling back deterministically to Tier S0 ({fallback.model_name})."
                    ),
                    "remediation": remediation,
                }
            ],
        )

    # pref == "fastembed"
    if is_fastembed_available():
        return FastEmbedEmbedder(model_name=model_name or DEFAULT_FASTEMBED_MODEL), []
    remediation = "Install optional dense embeddings with: uv pip install fastembed"
    if strict:
        raise OptionalSemanticDependencyError("fastembed", remediation=remediation)
    fallback = _build_tier_s0_embedder(corpus, dimensions=dims, prefer_lsa=True)
    fb_backend = "lsa" if isinstance(fallback, TruncatedSvdLsaEmbedder) else "hashing"
    return (
        fallback,
        [
            {
                "code": SEMANTIC_EMBEDDER_FALLBACK_CODE,
                "requested": "fastembed",
                "fallback": fallback.model_name,
                "fallback_backend": fb_backend,
                "message": (
                    "Optional dense embedder 'fastembed' is not installed; "
                    f"falling back deterministically to Tier S0 ({fallback.model_name})."
                ),
                "remediation": remediation,
            }
        ],
    )


class PassageChunk(BaseModel):
    """Exact character-offset slice of a source full text for passage-level retrieval."""

    model_config = ConfigDict(extra="forbid")

    passage_id: str = Field(..., min_length=1)
    source_id: str = Field(..., min_length=1)
    chunk_index: int = Field(..., ge=0)
    char_start: int = Field(..., ge=0)
    char_end: int = Field(..., ge=1)
    text: str = Field(..., min_length=1)

    @model_validator(mode="after")
    def _validate_span_integrity(self) -> PassageChunk:
        if self.char_end <= self.char_start:
            raise ValueError("char_end must be strictly greater than char_start.")
        if len(self.text) != (self.char_end - self.char_start):
            raise ValueError(
                f"Passage text length ({len(self.text)}) must equal "
                f"char_end - char_start ({self.char_end - self.char_start})."
            )
        return self


class PassageSearchHit(BaseModel):
    """Ranked full-text passage hit returned by ``query_vector_index(..., kind='passage')``."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["passage"] = "passage"
    record_id: str
    score: float
    title: str
    snippet: str
    source_id: str | None = None
    evidence_tier: str | None = None
    matched_terms: list[str] = Field(default_factory=list)
    chunk_index: int | None = None
    char_start: int | None = None
    char_end: int | None = None


SemanticSearchHit = SearchHit | PassageSearchHit


def _trim_right_ws(text: str, start: int, end: int) -> int:
    trimmed = end
    while trimmed > start and text[trimmed - 1].isspace():
        trimmed -= 1
    return trimmed


def _choose_chunk_end(text: str, start: int, hard_end: int, min_break: int) -> int:
    """Prefer paragraph -> sentence -> newline -> whitespace breaks while preserving bounds."""
    n = len(text)
    if hard_end >= n:
        return _trim_right_ws(text, start, n)

    # 1. Paragraph break (\n\n)
    search_hi = min(hard_end + 1, n)
    para_pos = text.rfind("\n\n", start, search_hi)
    while para_pos != -1 and para_pos >= min_break:
        trimmed = _trim_right_ws(text, start, para_pos)
        if trimmed >= min_break:
            return trimmed
        para_pos = text.rfind("\n\n", start, para_pos)

    # 2. Sentence boundary ([.!?] followed by whitespace or EOF)
    for pos in range(hard_end - 1, min_break - 2, -1):
        if pos < start:
            break
        if text[pos] in ".!?" and (pos + 1 == n or text[pos + 1].isspace()):
            cand = pos + 1
            if cand >= min_break:
                return cand

    # 3. Single newline boundary (\n)
    nl_pos = text.rfind("\n", start, search_hi)
    while nl_pos != -1 and nl_pos >= min_break:
        trimmed = _trim_right_ws(text, start, nl_pos)
        if trimmed >= min_break:
            return trimmed
        nl_pos = text.rfind("\n", start, nl_pos)

    # 4. Word / whitespace boundary (including clean cut right before whitespace at hard_end)
    if text[hard_end].isspace():
        trimmed = _trim_right_ws(text, start, hard_end)
        if trimmed >= min_break:
            return trimmed
    for pos in range(hard_end - 1, min_break - 1, -1):
        if text[pos].isspace():
            trimmed = _trim_right_ws(text, start, pos)
            if trimmed >= min_break:
                return trimmed

    # 5. Hard cut fallback (e.g. unbroken token exceeding window)
    trimmed = _trim_right_ws(text, start, hard_end)
    return trimmed if trimmed > start else hard_end


def chunk_fulltext_passages(
    source_id: str,
    text: str,
    *,
    chunk_chars: int = 1200,
    overlap_chars: int = 200,
    max_chunks: int = 256,
) -> list[PassageChunk]:
    """Deterministically slice ``text`` into traceable full-text ``PassageChunk`` windows.

    Guarantees:
    - ``chunk_chars >= 100``, ``0 <= overlap_chars < chunk_chars``, ``max_chunks >= 1``.
    - Exact slice traceability: ``text[c.char_start:c.char_end] == c.text`` (zero character edits,
      preserving Turkish diacritics ``İ/ı/Ş/ş/Ğ/ğ/Ö/ö/Ü/ü/Ç/ç`` verbatim).
    - Strictly monotonic ``char_start``, deterministic ``passage_id = f"{source_id}::p{i:04d}"``,
      and bounded chunk count ``<= max_chunks``.
    """
    if not isinstance(source_id, str) or not source_id.strip():
        raise ValueError("source_id must be a non-empty string.")
    if isinstance(chunk_chars, bool) or not isinstance(chunk_chars, int) or chunk_chars < 100:
        raise ValueError("chunk_chars must be an integer >= 100.")
    if (
        isinstance(overlap_chars, bool)
        or not isinstance(overlap_chars, int)
        or overlap_chars < 0
        or overlap_chars >= chunk_chars
    ):
        raise ValueError("overlap_chars must satisfy 0 <= overlap_chars < chunk_chars.")
    if isinstance(max_chunks, bool) or not isinstance(max_chunks, int) or max_chunks < 1:
        raise ValueError("max_chunks must be an integer >= 1.")

    clean_source_id = source_id.strip()
    n = len(text)
    if n == 0:
        return []

    cursor = 0
    while cursor < n and text[cursor].isspace():
        cursor += 1
    if cursor >= n:
        return []

    chunks: list[PassageChunk] = []
    while cursor < n and len(chunks) < max_chunks:
        hard_end = min(cursor + chunk_chars, n)
        min_break = min(hard_end, max(cursor + overlap_chars + 1, cursor + (chunk_chars // 2)))
        end = _choose_chunk_end(text, cursor, hard_end, min_break)
        if end <= cursor:
            end = hard_end

        chunk_idx = len(chunks)
        chunks.append(
            PassageChunk(
                passage_id=f"{clean_source_id}::p{chunk_idx:04d}",
                source_id=clean_source_id,
                chunk_index=chunk_idx,
                char_start=cursor,
                char_end=end,
                text=text[cursor:end],
            )
        )

        # Check whether any non-whitespace content remains after this chunk's end.
        rem = end
        while rem < n and text[rem].isspace():
            rem += 1
        if rem >= n:
            break

        if overlap_chars == 0:
            next_cursor = rem
        else:
            raw_next = max(cursor + 1, end - overlap_chars)
            if raw_next < end:
                if (
                    raw_next > cursor + 1
                    and not text[raw_next].isspace()
                    and not text[raw_next - 1].isspace()
                ):
                    probe = raw_next
                    while probe < end and not text[probe].isspace():
                        probe += 1
                    while probe < end and text[probe].isspace():
                        probe += 1
                    if cursor < probe < end:
                        raw_next = probe
                elif text[raw_next].isspace():
                    while raw_next < n and text[raw_next].isspace():
                        raw_next += 1
            next_cursor = raw_next

        if next_cursor <= cursor:
            next_cursor = cursor + 1
        while next_cursor < n and text[next_cursor].isspace():
            next_cursor += 1
        if next_cursor < rem and next_cursor + chunk_chars <= rem:
            next_cursor = rem
        cursor = next_cursor

    return chunks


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
    """Summary metrics produced by ``build_semantic_index`` and ``index_passages_semantic``."""

    model_config = ConfigDict(extra="forbid")

    db_path: str
    backend: SemanticBackendKind
    embedder_model: str
    dimensions: int = Field(..., ge=1)
    indexed_vectors: int = Field(..., ge=0)
    indexed_passages: int = Field(default=0, ge=0)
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
    hits: Sequence[SemanticSearchHit] = Field(default_factory=list)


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
    fts_hits: Sequence[SemanticSearchHit],
    vec_hits: Sequence[SemanticSearchHit],
    k: int = DEFAULT_RRF_K,
    *,
    limit: int | None = None,
) -> list[SemanticSearchHit]:
    """Deterministically fuse FTS5 BM25 hits and cosine vector hits via RRF (Cormack et al., 2009).

    Score: ``sum(1 / (k + rank_i))`` for 1-based rank ``rank_i`` across all input lists,
    with deterministic tie-breaking by ``(-rrf_score, record_id, kind)``.
    """
    if k < 1:
        raise ValueError("RRF smoothing constant k must be >= 1.")
    if limit is not None and limit <= 0:
        return []

    scores: dict[tuple[SemanticKind, str], float] = {}
    merged: dict[tuple[SemanticKind, str], SemanticSearchHit] = {}
    terms_by_key: dict[tuple[SemanticKind, str], set[str]] = {}

    for hit_list in (fts_hits, vec_hits):
        seen_in_list: set[tuple[SemanticKind, str]] = set()
        rank = 0
        for hit in hit_list:
            key: tuple[SemanticKind, str] = (hit.kind, hit.record_id)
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

    fused: list[SemanticSearchHit] = []
    for key, rrf_score in ordered:
        base = merged[key]
        if isinstance(base, PassageSearchHit):
            fused.append(
                PassageSearchHit(
                    kind="passage",
                    record_id=base.record_id,
                    score=round(rrf_score, 8),
                    title=base.title,
                    snippet=base.snippet,
                    source_id=base.source_id,
                    evidence_tier=base.evidence_tier,
                    matched_terms=sorted(terms_by_key[key]),
                    chunk_index=base.chunk_index,
                    char_start=base.char_start,
                    char_end=base.char_end,
                )
            )
        else:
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


def _compact_snippet(text: str, max_len: int = 240) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        is not None
    )


def _load_index_documents_for_embedding(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    has_ret_col = _has_table(conn, "sources_meta") and (
        "retraction_status" in _table_columns(conn, "sources_meta")
    )
    ret_select = (
        "COALESCE(sm.retraction_status, em_sm.retraction_status)"
        if has_ret_col
        else "NULL"
    )
    rows = conn.execute(
        f"""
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
            COALESCE(sm.lifecycle_status, em_sm.lifecycle_status) AS eff_lifecycle_status,
            {ret_select} AS eff_retraction_status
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
        eff_retraction = str(row[10]).strip().lower() if row[10] is not None else ""
        is_excluded = int(
            (ev_tier in _EXCLUDED_SOURCE_TIERS)
            or (eff_source_tier in _EXCLUDED_SOURCE_TIERS)
            or (eff_lifecycle in _EXCLUDED_LIFECYCLE_STATUSES)
            or (eff_retraction == "retracted")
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
                "chunk_index": None,
                "char_start": None,
                "char_end": None,
            }
        )
    return docs


def _load_source_meta_map(
    ws: Workspace,
    conn: sqlite3.Connection,
) -> dict[str, dict[str, Any]]:
    """Build fail-closed source metadata map from ``sources_meta`` and live ``catalog.json``."""
    by_id: dict[str, dict[str, Any]] = {}
    if _has_table(conn, "sources_meta"):
        has_ret_col = "retraction_status" in _table_columns(conn, "sources_meta")
        ret_expr = "retraction_status" if has_ret_col else "NULL"
        rows = conn.execute(
            f"SELECT record_id, title, evidence_tier, lifecycle_status, {ret_expr} "
            "FROM sources_meta"
        ).fetchall()
        for rec_id, title, ev_tier, lifecycle, ret_status in rows:
            tier_s = str(ev_tier) if ev_tier is not None else None
            lc_s = str(lifecycle) if lifecycle is not None else None
            ret_s = str(ret_status).strip().lower() if ret_status is not None else ""
            excluded = (
                (tier_s in _EXCLUDED_SOURCE_TIERS)
                or (lc_s in _EXCLUDED_LIFECYCLE_STATUSES)
                or (ret_s == "retracted")
            )
            by_id[str(rec_id)] = {
                "title": str(title) if title is not None else str(rec_id),
                "evidence_tier": tier_s,
                "lifecycle_status": lc_s,
                "is_excluded": int(excluded),
            }

    if ws.catalog_path.is_file():
        catalog = ws.load_catalog()
        live_ids: set[str] = set()
        for src in catalog.sources:
            live_ids.add(src.source_id)
            tier_s = src.evidence_tier.value
            lc_s = str(src.lifecycle_status)
            live_excluded = (
                (tier_s in _EXCLUDED_SOURCE_TIERS)
                or (lc_s in _EXCLUDED_LIFECYCLE_STATUSES)
                or (src.verification.retraction_status == "retracted")
            )
            prev = by_id.get(src.source_id)
            prev_excluded = bool(prev["is_excluded"]) if prev is not None else False
            by_id[src.source_id] = {
                "title": src.csl.title or src.citekey or src.source_id,
                "evidence_tier": tier_s,
                "lifecycle_status": lc_s,
                "is_excluded": int(live_excluded or prev_excluded),
            }
        # Any stale row removed from live catalog.json is fail-closed excluded.
        for rec_id, info in by_id.items():
            if rec_id not in live_ids:
                info["is_excluded"] = 1
                info["evidence_tier"] = "UNVERIFIED_BLOCKED"

    return by_id


def _load_parsed_fulltext_for_source(ws: Workspace, src: Any) -> str | None:
    """Safely read ``full_text`` from an already-ingested ``.doc.json`` inside ``.research/``."""
    candidates: list[tuple[Path, str]] = []
    files = getattr(src, "files", None)
    for sha_attr in ("jats_sha256", "pdf_sha256"):
        sha_val = getattr(files, sha_attr, None) if files is not None else None
        if isinstance(sha_val, str) and sha_val.strip():
            candidates.append((ws.parsed_dir, f"{sha_val.strip()}.doc.json"))
    source_id = getattr(src, "source_id", None)
    if isinstance(source_id, str) and source_id.strip():
        candidates.append((ws.parsed_dir, f"{source_id.strip()}.doc.json"))
        candidates.append((ws.tmp_dir, f"{source_id.strip()}.doc.json"))

    for base_dir, rel_name in candidates:
        try:
            target = resolve_safe_path(base_dir, rel_name)
        except ValueError:
            continue
        if not target.is_file():
            continue
        try:
            raw = read_json(target)
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        full_text = raw.get("full_text")
        if isinstance(full_text, str) and full_text.strip():
            return full_text
    return None


def _collect_workspace_passage_chunks(
    ws: Workspace,
    *,
    chunk_chars: int = 1200,
    overlap_chars: int = 200,
    max_chunks: int = 256,
) -> list[PassageChunk]:
    """Collect passage chunks from ingested ``.doc.json`` files for catalog sources."""
    if not ws.catalog_path.is_file():
        return []
    catalog = ws.load_catalog()
    chunks: list[PassageChunk] = []
    for src in sorted(catalog.sources, key=lambda item: item.source_id):
        full_text = _load_parsed_fulltext_for_source(ws, src)
        if not full_text:
            continue
        chunks.extend(
            chunk_fulltext_passages(
                src.source_id,
                full_text,
                chunk_chars=chunk_chars,
                overlap_chars=overlap_chars,
                max_chunks=max_chunks,
            )
        )
    return chunks


def _passages_to_embedding_docs(
    ws: Workspace,
    conn: sqlite3.Connection,
    passages: Sequence[PassageChunk],
) -> list[dict[str, Any]]:
    """Convert ``PassageChunk`` records into embedding rows with fail-closed source exclusion."""
    source_meta = _load_source_meta_map(ws, conn)
    seen_ids: set[str] = set()
    docs: list[dict[str, Any]] = []
    for chunk in passages:
        if not isinstance(chunk, PassageChunk):
            raise TypeError(f"Expected PassageChunk, got {type(chunk).__name__}.")
        if chunk.passage_id in seen_ids:
            raise ValueError(f"Duplicate passage_id in batch: {chunk.passage_id!r}.")
        seen_ids.add(chunk.passage_id)

        meta = source_meta.get(chunk.source_id)
        if meta is None:
            # Fail-closed: passages whose source is absent from catalog/sources_meta are blocked.
            is_excluded = 1
            ev_tier: str | None = "UNVERIFIED_BLOCKED"
            title = chunk.source_id
        else:
            is_excluded = int(meta["is_excluded"])
            ev_tier = meta["evidence_tier"]
            title = str(meta["title"])

        docs.append(
            {
                "kind": "passage",
                "record_id": chunk.passage_id,
                "source_id": chunk.source_id,
                "evidence_tier": ev_tier,
                "display_title": title,
                "snippet": _compact_snippet(chunk.text),
                "embed_text": chunk.text,
                "is_excluded": is_excluded,
                "chunk_index": int(chunk.chunk_index),
                "char_start": int(chunk.char_start),
                "char_end": int(chunk.char_end),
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

    with contextlib.closing(_connect_sqlite(db_path, enable_wal=False)) as conn:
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


def _ensure_docs_vec_meta_table(conn: sqlite3.Connection) -> None:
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
            chunk_index INTEGER,
            char_start INTEGER,
            char_end INTEGER,
            UNIQUE(kind, record_id)
        );
        """
    )
    cols = _table_columns(conn, "docs_vec_meta")
    if "is_excluded" not in cols:
        conn.execute(
            "ALTER TABLE docs_vec_meta ADD COLUMN is_excluded INTEGER NOT NULL DEFAULT 0;"
        )
    if "chunk_index" not in cols:
        conn.execute("ALTER TABLE docs_vec_meta ADD COLUMN chunk_index INTEGER;")
    if "char_start" not in cols:
        conn.execute("ALTER TABLE docs_vec_meta ADD COLUMN char_start INTEGER;")
    if "char_end" not in cols:
        conn.execute("ALTER TABLE docs_vec_meta ADD COLUMN char_end INTEGER;")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_docs_vec_meta_kind ON docs_vec_meta(kind);")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_docs_vec_meta_tier ON docs_vec_meta(evidence_tier);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_docs_vec_meta_excl ON docs_vec_meta(is_excluded);"
    )


def _create_docs_vec_table(
    conn: sqlite3.Connection,
    dims: int,
) -> tuple[SemanticBackendKind, str, bool]:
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
    return backend, vec0_schema, has_vec0


def _encode_doc_vectors(
    docs: Sequence[dict[str, Any]],
    *,
    embedder: Embedder,
    dims: int,
    sqlite_vec_mod: Any,
    start_rowid: int = 1,
) -> list[tuple[int, dict[str, Any], bytes]]:
    texts = [str(d["embed_text"]) for d in docs]
    vectors = embedder.embed(texts) if texts else []
    if len(vectors) != len(docs):
        raise ValueError(
            f"Embedder returned {len(vectors)} vector(s) for {len(docs)} document(s)."
        )
    encoded_rows: list[tuple[int, dict[str, Any], bytes]] = []
    for row_id, (doc, vec) in enumerate(zip(docs, vectors, strict=True), start=start_rowid):
        if len(vec) != dims:
            raise ValueError(
                f"Vector dimensionality mismatch: expected {dims}, got {len(vec)}."
            )
        if not all(math.isfinite(float(x)) for x in vec):
            raise ValueError(
                f"Non-finite vector component detected for document {doc['record_id']!r}."
            )
        encoded_rows.append((row_id, doc, _encode_vector_blob(sqlite_vec_mod, vec)))
    return encoded_rows


def build_semantic_index(
    ws: Workspace,
    *,
    embedder: Embedder,
    rebuild_fts_first: bool = False,
    include_passages: bool = False,
    passages: Sequence[PassageChunk] | None = None,
    passage_chunk_chars: int = 1200,
    passage_overlap_chars: int = 200,
    passage_max_chunks: int = 256,
) -> SemanticIndexBuildStats:
    """Build ``sqlite-vec`` vector tables alongside FTS5 inside ``.research/index.db``.

    Pass ``include_passages=True`` (or explicit ``passages=[...]``) to also index
    full-text ``kind='passage'`` chunks with fail-closed source exclusion enforcement.
    """
    if not is_sqlite_vec_available():
        raise OptionalSemanticDependencyError("sqlite-vec")

    dims = int(embedder.dimensions)
    if dims <= 0:
        raise ValueError("embedder.dimensions must be > 0.")

    t0 = time.perf_counter()
    db_path = index_db_path(ws)
    built_at = utc_now_iso()
    with workspace_file_lock(db_path, timeout_sec=10.0):
        if rebuild_fts_first or not db_path.is_file():
            rebuild_index(ws)

        with contextlib.closing(_connect_sqlite(db_path, enable_wal=True)) as conn:
            sqlite_vec_mod = _load_sqlite_vec(conn)
            docs = _load_index_documents_for_embedding(conn)

            passage_docs: list[dict[str, Any]] = []
            if passages is not None:
                passage_docs = _passages_to_embedding_docs(ws, conn, passages)
            elif include_passages:
                discovered = _collect_workspace_passage_chunks(
                    ws,
                    chunk_chars=passage_chunk_chars,
                    overlap_chars=passage_overlap_chars,
                    max_chunks=passage_max_chunks,
                )
                passage_docs = _passages_to_embedding_docs(ws, conn, discovered)

            all_docs = [*docs, *passage_docs]

            # Validate all vector dimensions & encode blobs BEFORE mutating existing DB tables
            # so an error never wipes an existing semantic index (AUD-041).
            encoded_rows = _encode_doc_vectors(
                all_docs,
                embedder=embedder,
                dims=dims,
                sqlite_vec_mod=sqlite_vec_mod,
                start_rowid=1,
            )

            _ensure_docs_vec_meta_table(conn)
            backend, vec0_schema, has_vec0 = _create_docs_vec_table(conn, dims)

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
                    doc.get("chunk_index"),
                    doc.get("char_start"),
                    doc.get("char_end"),
                )
                for row_id, doc, blob in encoded_rows
            ]

            with conn:
                conn.execute("DELETE FROM docs_vec_meta;")
                conn.executemany(
                    """
                    INSERT INTO docs_vec_meta (
                        vec_rowid, kind, record_id, source_id, evidence_tier,
                        is_excluded, title, snippet, embedding_f32,
                        chunk_index, char_start, char_end
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    meta_params,
                )
                if has_vec0:
                    if vec0_schema == "partitioned_v1":
                        conn.executemany(
                            "INSERT INTO docs_vec(rowid, kind, evidence_tier, is_excluded, "
                            "embedding) VALUES (?, ?, ?, ?, ?)",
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
                        ("semantic_count", str(len(all_docs))),
                        ("semantic_passage_count", str(len(passage_docs))),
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
        indexed_vectors=len(all_docs),
        indexed_passages=len(passage_docs),
        built_at=built_at,
        elapsed_ms=elapsed_ms,
    )


def index_passages_semantic(
    ws: Workspace,
    passages: Sequence[PassageChunk],
    *,
    embedder: Embedder,
    replace_existing: bool = True,
    rebuild_fts_first: bool = False,
) -> SemanticIndexBuildStats:
    """Index full-text ``PassageChunk`` slices into ``docs_vec_meta`` / ``docs_vec``.

    Stores rows with ``kind='passage'``, preserves existing non-passage
    (``source``/``evidence``/``claim``) vector rows when dimensionality matches
    ``embedder.dimensions``, and strictly enforces fail-closed ``is_excluded`` /
    ``RETRACTED_BLOCKED`` / ``UNVERIFIED_BLOCKED`` source isolation.
    """
    if not is_sqlite_vec_available():
        raise OptionalSemanticDependencyError("sqlite-vec")

    dims = int(embedder.dimensions)
    if dims <= 0:
        raise ValueError("embedder.dimensions must be > 0.")

    t0 = time.perf_counter()
    db_path = index_db_path(ws)
    built_at = utc_now_iso()
    with workspace_file_lock(db_path, timeout_sec=10.0):
        if rebuild_fts_first or not db_path.is_file():
            rebuild_index(ws)
        elif ws.catalog_path.is_file() and not is_index_fresh_fast(ws)[0]:
            sync_index(ws)

        with contextlib.closing(_connect_sqlite(db_path, enable_wal=True)) as conn:
            sqlite_vec_mod = _load_sqlite_vec(conn)
            passage_docs = _passages_to_embedding_docs(ws, conn, passages)

            has_meta = _has_table(conn, "docs_vec_meta")
            existing_non_passage_count = 0
            existing_passage_count = 0
            existing_kept_count = 0
            if has_meta:
                existing_non_passage_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM docs_vec_meta WHERE kind != 'passage'"
                    ).fetchone()[0]
                )
                existing_passage_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM docs_vec_meta WHERE kind = 'passage'"
                    ).fetchone()[0]
                )
                existing_kept_count = existing_non_passage_count + (
                    0 if replace_existing else existing_passage_count
                )
                meta_rows = conn.execute(
                    "SELECT key, value FROM index_meta "
                    "WHERE key IN "
                    "('semantic_dimensions', 'semantic_backend', 'semantic_vec0_schema')"
                ).fetchall()
                meta = {str(k): str(v) for k, v in meta_rows}
                existing_dims_raw = meta.get("semantic_dimensions")
                if (
                    existing_kept_count > 0
                    and existing_dims_raw is not None
                    and existing_dims_raw != str(dims)
                ):
                    raise ValueError(
                        f"Semantic index dimension mismatch: existing index has "
                        f"{existing_dims_raw} dims, embedder has {dims}."
                    )
            else:
                meta = {}

            # Encode & validate all passage vectors BEFORE mutating any DB table (AUD-041).
            next_rowid = 1
            if has_meta:
                max_row = conn.execute(
                    "SELECT COALESCE(MAX(vec_rowid), 0) FROM docs_vec_meta"
                ).fetchone()
                next_rowid = int(max_row[0]) + 1 if max_row is not None else 1

            encoded_rows = _encode_doc_vectors(
                passage_docs,
                embedder=embedder,
                dims=dims,
                sqlite_vec_mod=sqlite_vec_mod,
                start_rowid=next_rowid,
            )

            _ensure_docs_vec_meta_table(conn)
            has_vec0 = _has_table(conn, "docs_vec")
            vec0_schema = meta.get("semantic_vec0_schema", "none")
            backend_raw = meta.get("semantic_backend", "sqlite_vec_blob_compat")
            backend: SemanticBackendKind = (
                "sqlite_vec_vec0" if backend_raw == "sqlite_vec_vec0" else "sqlite_vec_blob_compat"
            )
            if existing_kept_count == 0 and (
                not has_vec0 or meta.get("semantic_dimensions") != str(dims)
            ):
                backend, vec0_schema, has_vec0 = _create_docs_vec_table(conn, dims)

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
                    doc.get("chunk_index"),
                    doc.get("char_start"),
                    doc.get("char_end"),
                )
                for row_id, doc, blob in encoded_rows
            ]

            with conn:
                if replace_existing:
                    old_rowids = [
                        int(r[0])
                        for r in conn.execute(
                            "SELECT vec_rowid FROM docs_vec_meta WHERE kind = 'passage'"
                        ).fetchall()
                    ]
                    if has_vec0 and old_rowids:
                        conn.executemany(
                            "DELETE FROM docs_vec WHERE rowid = ?",
                            [(rid,) for rid in old_rowids],
                        )
                    conn.execute("DELETE FROM docs_vec_meta WHERE kind = 'passage';")
                elif encoded_rows:
                    rec_ids = [doc["record_id"] for _, doc, _ in encoded_rows]
                    ph = ", ".join("?" for _ in rec_ids)
                    old_rowids = [
                        int(r[0])
                        for r in conn.execute(
                            f"SELECT vec_rowid FROM docs_vec_meta "
                            f"WHERE kind = 'passage' AND record_id IN ({ph})",
                            rec_ids,
                        ).fetchall()
                    ]
                    if has_vec0 and old_rowids:
                        conn.executemany(
                            "DELETE FROM docs_vec WHERE rowid = ?",
                            [(rid,) for rid in old_rowids],
                        )
                    conn.execute(
                        f"DELETE FROM docs_vec_meta WHERE kind = 'passage' AND record_id IN ({ph})",
                        rec_ids,
                    )

                if meta_params:
                    conn.executemany(
                        """
                        INSERT INTO docs_vec_meta (
                            vec_rowid, kind, record_id, source_id, evidence_tier,
                            is_excluded, title, snippet, embedding_f32,
                            chunk_index, char_start, char_end
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        meta_params,
                    )
                    if has_vec0:
                        if vec0_schema == "partitioned_v1":
                            conn.executemany(
                                "INSERT INTO docs_vec(rowid, kind, evidence_tier, is_excluded, "
                                "embedding) VALUES (?, ?, ?, ?, ?)",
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

                total_rows = int(conn.execute("SELECT COUNT(*) FROM docs_vec_meta").fetchone()[0])
                total_passages = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM docs_vec_meta WHERE kind = 'passage'"
                    ).fetchone()[0]
                )
                meta_updates = [
                    ("semantic_backend", backend),
                    ("semantic_vec0_schema", vec0_schema),
                    ("semantic_schema_version", _SEMANTIC_SCHEMA_VERSION),
                    ("semantic_dimensions", str(dims)),
                    ("semantic_count", str(total_rows)),
                    ("semantic_passage_count", str(total_passages)),
                    ("semantic_built_at", built_at),
                ]
                if existing_kept_count == 0:
                    meta_updates.append(("semantic_model", embedder.model_name))
                conn.executemany(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                    meta_updates,
                )
            conn.commit()

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return SemanticIndexBuildStats(
        db_path=str(db_path),
        backend=backend,
        embedder_model=embedder.model_name,
        dimensions=dims,
        indexed_vectors=len(encoded_rows),
        indexed_passages=len(encoded_rows),
        built_at=built_at,
        elapsed_ms=elapsed_ms,
    )


def _has_compatible_semantic_table(conn: sqlite3.Connection, embedder: Embedder) -> bool:
    if not _has_table(conn, "docs_vec_meta"):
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


def _legacy_exclusion_filter_sql(
    alias: str = "m",
    *,
    has_retraction_status_col: bool = False,
) -> tuple[str, list[str]]:
    """Fail-closed SQL exclusion clause checking ``sources_meta`` for blocked/retracted records."""
    tier_ph = ", ".join("?" for _ in _EXCLUDED_SOURCE_TIERS)
    lc_ph = ", ".join("?" for _ in _EXCLUDED_LIFECYCLE_STATUSES)
    ex_ret_sql = (
        " OR LOWER(COALESCE(sm_ex.retraction_status, '')) = 'retracted'"
        if has_retraction_status_col
        else ""
    )
    p_ret_sql = (
        " AND LOWER(COALESCE(sm_p.retraction_status, '')) != 'retracted'"
        if has_retraction_status_col
        else ""
    )
    sql = (
        f"({alias}.evidence_tier IS NULL OR {alias}.evidence_tier NOT IN ({tier_ph})) "
        f"AND NOT EXISTS ("
        f"SELECT 1 FROM sources_meta sm_ex "
        f"WHERE sm_ex.record_id = COALESCE({alias}.source_id, {alias}.record_id) "
        f"AND (sm_ex.evidence_tier IN ({tier_ph}) OR sm_ex.lifecycle_status IN ({lc_ph})"
        f"{ex_ret_sql})"
        f") "
        f"AND ({alias}.kind != 'passage' OR EXISTS ("
        f"SELECT 1 FROM sources_meta sm_p "
        f"WHERE sm_p.record_id = {alias}.source_id "
        f"AND (sm_p.evidence_tier IS NULL OR sm_p.evidence_tier NOT IN ({tier_ph})) "
        f"AND (sm_p.lifecycle_status IS NULL OR sm_p.lifecycle_status NOT IN ({lc_ph}))"
        f"{p_ret_sql}"
        f"))"
    )
    params = [
        *_EXCLUDED_SOURCE_TIERS,
        *_EXCLUDED_SOURCE_TIERS,
        *_EXCLUDED_LIFECYCLE_STATUSES,
        *_EXCLUDED_SOURCE_TIERS,
        *_EXCLUDED_LIFECYCLE_STATUSES,
    ]
    return sql, params


def _build_hit_from_row(
    *,
    r_kind: str,
    rec_id: str,
    score: float,
    title: str,
    snippet: str,
    source_id: str | None,
    evidence_tier: str | None,
    chunk_index: int | None = None,
    char_start: int | None = None,
    char_end: int | None = None,
) -> SemanticSearchHit:
    if r_kind == "passage":
        return PassageSearchHit(
            kind="passage",
            record_id=rec_id,
            score=round(score, 6),
            title=title,
            snippet=snippet,
            source_id=source_id,
            evidence_tier=evidence_tier,
            matched_terms=[],
            chunk_index=int(chunk_index) if chunk_index is not None else None,
            char_start=int(char_start) if char_start is not None else None,
            char_end=int(char_end) if char_end is not None else None,
        )
    hit_kind: SearchKind = cast(SearchKind, r_kind)
    return SearchHit(
        kind=hit_kind,
        record_id=rec_id,
        score=round(score, 6),
        title=title,
        snippet=snippet,
        source_id=source_id,
        evidence_tier=evidence_tier,
        matched_terms=[],
    )


def query_vector_index(
    ws: Workspace,
    query: str,
    *,
    embedder: Embedder,
    kind: SemanticIndexKind = "all",
    evidence_tier: EvidenceTier | str | None = None,
    limit: int = 20,
    min_score: float = 1e-6,
    include_excluded: bool = False,
) -> list[SemanticSearchHit]:
    """Query ``sqlite-vec`` embeddings in ``.research/index.db`` ranked by cosine similarity.

    Fail-closed by default (``include_excluded=False``): excludes ``RETRACTED_BLOCKED``,
    ``UNVERIFIED_BLOCKED``, and ``screened_out`` records (including linked evidence and
    ``kind='passage'`` full-text chunks, even after post-index catalog retractions).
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

    # Keep sources_meta synchronized with catalog.json so post-index retractions are
    # blocked fail-closed without touching sibling docs_vec* tables.
    if not include_excluded and ws.catalog_path.is_file():
        fresh, _ = is_index_fresh_fast(ws)
        if not fresh:
            sync_index(ws)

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
    if not np.all(np.isfinite(q_arr)):
        raise ValueError("Query embedding contains non-finite (NaN/Inf) components.")

    with contextlib.closing(_connect_sqlite(db_path, enable_wal=False)) as conn:
        sqlite_vec_mod = _load_sqlite_vec(conn)
        if not _has_table(conn, "docs_vec_meta"):
            return []

        meta_cols = _table_columns(conn, "docs_vec_meta")
        has_is_excluded_col = "is_excluded" in meta_cols
        has_passage_span_cols = {"chunk_index", "char_start", "char_end"} <= meta_cols
        has_sources_meta = _has_table(conn, "sources_meta")
        has_sources_meta_retraction = (
            has_sources_meta and "retraction_status" in _table_columns(conn, "sources_meta")
        )
        span_select_sql = (
            "m.chunk_index, m.char_start, m.char_end"
            if has_passage_span_cols
            else "NULL AS chunk_index, NULL AS char_start, NULL AS char_end"
        )
        has_vec0 = _has_table(conn, "docs_vec")
        vec0_schema_row = conn.execute(
            "SELECT value FROM index_meta WHERE key = 'semantic_vec0_schema'"
        ).fetchone()
        vec0_schema = str(vec0_schema_row[0]) if vec0_schema_row is not None else "legacy_v0"

        if has_vec0:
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
                    if has_sources_meta:
                        ex_sql, ex_params = _legacy_exclusion_filter_sql(
                            "m",
                            has_retraction_status_col=has_sources_meta_retraction,
                        )
                        clauses.append(ex_sql)
                        params.extend(ex_params)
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
                    if has_sources_meta:
                        ex_sql, ex_params = _legacy_exclusion_filter_sql(
                            "m",
                            has_retraction_status_col=has_sources_meta_retraction,
                        )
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
                    {span_select_sql},
                    (1.0 - v.distance) AS cosine_sim
                FROM docs_vec v
                INNER JOIN docs_vec_meta m ON m.vec_rowid = v.rowid
                WHERE v.embedding MATCH ? AND k = ?{where_extra}
                ORDER BY v.distance ASC, m.record_id ASC
                LIMIT ?
                """,
                [*params, int(limit)],
            ).fetchall()
            hits: list[SemanticSearchHit] = []
            for (
                r_kind,
                rec_id,
                src_id,
                ev_tier,
                title,
                snippet,
                c_idx,
                c_start,
                c_end,
                sim,
            ) in rows:
                score = float(sim)
                if score < min_score:
                    continue
                hits.append(
                    _build_hit_from_row(
                        r_kind=str(r_kind),
                        rec_id=str(rec_id),
                        score=score,
                        title=str(title),
                        snippet=str(snippet),
                        source_id=str(src_id) if src_id is not None else None,
                        evidence_tier=str(ev_tier) if ev_tier is not None else None,
                        chunk_index=c_idx,
                        char_start=c_start,
                        char_end=c_end,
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
            if has_sources_meta:
                ex_sql, ex_params = _legacy_exclusion_filter_sql(
                    "m",
                    has_retraction_status_col=has_sources_meta_retraction,
                )
                clauses.append(ex_sql)
                params.extend(ex_params)
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"""
            SELECT m.kind, m.record_id, m.source_id, m.evidence_tier,
                   m.title, m.snippet, {span_select_sql}, m.embedding_f32
            FROM docs_vec_meta m{where_sql}
            """,
            params,
        ).fetchall()

    scored: list[tuple[float, str, SemanticKind, dict[str, Any]]] = []
    for (
        r_kind,
        rec_id,
        src_id,
        ev_tier,
        title,
        snippet,
        c_idx,
        c_start,
        c_end,
        blob,
    ) in rows:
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
                cast(SemanticKind, str(r_kind)),
                {
                    "source_id": str(src_id) if src_id is not None else None,
                    "evidence_tier": str(ev_tier) if ev_tier is not None else None,
                    "title": str(title),
                    "snippet": str(snippet),
                    "chunk_index": c_idx,
                    "char_start": c_start,
                    "char_end": c_end,
                },
            )
        )

    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [
        _build_hit_from_row(
            r_kind=r_kind,
            rec_id=rec_id,
            score=sim,
            title=meta["title"],
            snippet=meta["snippet"],
            source_id=meta["source_id"],
            evidence_tier=meta["evidence_tier"],
            chunk_index=meta["chunk_index"],
            char_start=meta["char_start"],
            char_end=meta["char_end"],
        )
        for sim, rec_id, r_kind, meta in scored[:limit]
    ]


def query_hybrid(
    ws: Workspace,
    query: str,
    *,
    embedder: Embedder | None = None,
    enable_semantic: bool = False,
    kind: SemanticIndexKind = "all",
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

    db_path = index_db_path(ws)
    if not enable_semantic:
        if kind == "passage":
            if auto_rebuild:
                if not db_path.is_file():
                    rebuild_index(ws)
                elif ws.catalog_path.is_file() and not is_index_fresh_fast(ws)[0]:
                    sync_index(ws)
            return HybridSearchResult(
                query=query,
                mode="fts5_only",
                semantic_requested=False,
                semantic_used=False,
                fts_count=0,
                vec_count=0,
                rrf_k=rrf_k,
                hits=[],
            )
        fts_kind_only: IndexKind = kind
        fts_hits = query_fts(
            ws,
            query,
            kind=fts_kind_only,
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
    if kind == "passage":
        if auto_rebuild:
            if not db_path.is_file():
                rebuild_index(ws)
            elif ws.catalog_path.is_file() and not is_index_fresh_fast(ws)[0]:
                sync_index(ws)
        fts_hits = []
    else:
        fts_kind_hyb: IndexKind = kind
        fts_hits = query_fts(
            ws,
            query,
            kind=fts_kind_hyb,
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

    needs_build = True
    if db_path.is_file():
        with contextlib.closing(_connect_sqlite(db_path, enable_wal=False)) as conn:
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
        build_semantic_index(
            ws,
            embedder=embedder,
            rebuild_fts_first=False,
            include_passages=(kind == "passage"),
        )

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
