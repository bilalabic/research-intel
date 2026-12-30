"""Leak-free ASReview-style active-learning priority screening & SAFE stopping telemetry.

Pure ``numpy`` + ``scipy`` implementation (ZERO ``scikit-learn``, ZERO LLM calls):

1. **Deterministic Bilingual TR/EN TF-IDF CSR Matrix Builder:**
   - Combines ``fold_tr`` ASCII/diacritic folding, ``stem_tr_en`` Turkish/English stemming,
     word unigrams, stemmed unigrams, word/stemmed bigrams, and character 4-grams.
   - Clean dense alphabetical vocabulary indexing (``0..V-1``), smooth IDF, sublinear TF,
     per-field weights (title 2.0x, abstract/full-text excerpt 1.0x, venue 0.5x), and L2 row
     normalization.
2. **Three-Stage Deterministic Active-Learning Ranker (Boetje & van de Schoot 2024 SAFE):**
   - **Cold-start (Phase 1 — 0 finalized includes or 0 finalized excludes):** Cosine similarity
     against the workspace screening rubric (research question, workspace title, inclusion vs.
     exclusion criteria).
   - **Early active learning (Phase 2 — >=1 include AND >=1 exclude, <10 includes or <50 total):**
     Dynamic-Balanced Complement Naive Bayes (Rennie et al. 2003; SAFE Phase 2).
   - **Mature active learning (Phase 3 — >=10 includes AND >=50 finalized, or explicit
     ``ranker="logreg"``):** Class-balanced L2-regularized Logistic Regression solved with
     ``scipy.optimize.minimize(..., method="L-BFGS-B", jac=True)`` and exact analytic gradient.
   - **Slot A<->B Isolation Guarantee:** Trains strictly on consensus-finalized decisions
     (``include`` / ``exclude``) over the full non-blocked stage pool sorted by ``source_id``,
     with deterministic ``source_id`` tie-breaking so Slot A and Slot B receive identical
     prioritized batches with 0% cross-slot leakage.
3. **SAFE 4-Criterion Tracker & Callaghan & Müller-Hansen (2020) Hypergeometric Stopping:**
   - Uses ``scipy.stats.hypergeom.cdf`` to compute the conservative p-value for target recall
     (default ``0.95``) from the consecutive-irrelevant streak and exact multi-window minimum,
     alongside the four SAFE readiness criteria (``min_screened_pct``, ``consecutive_irrelevant``,
     ``model_switched``, ``key_papers_found``). Strictly advisory — never auto-excludes records.
"""

from __future__ import annotations

import collections
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy import optimize, sparse, special
from scipy.stats import hypergeom

from research_intel.core.stats_primitives import wilson_ci
from research_intel.core.text import fold_tr, stem_tr_en

VALID_RANKERS: tuple[str, ...] = ("auto", "cnb", "logreg", "rubric")

PHASE_COLD_START = "cold_start_rubric"
PHASE_EARLY_CNB = "phase2_cnb"
PHASE_MATURE_LOGREG = "phase3_logreg"

PHASE3_MIN_INCLUDES: int = 10
PHASE3_MIN_FINALIZED: int = 50

DEFAULT_MAX_FEATURES: int = 25_000
DEFAULT_TARGET_RECALL: float = 0.95
DEFAULT_STOPPING_ALPHA: float = 0.05
DEFAULT_SAFE_MIN_SCREENED_PCT: float = 0.10
DEFAULT_SAFE_MIN_CONSECUTIVE_IRRELEVANT: int = 50
DEFAULT_SAFE_CONSECUTIVE_PCT: float = 0.05

KEY_PAPER_TAGS: frozenset[str] = frozenset({"key_paper", "safe_key_paper", "seed_relevant"})

_RAW_TOKEN_RE = re.compile(r"[0-9A-Za-z\u00C0-\u024F\u1E00-\u1EFF]{2,}")
_ASCII_ALNUM_RE = re.compile(r"[a-z0-9]{2,}")
_SCORE_TIE_DECIMALS = 12


@dataclass(frozen=True)
class WeightedDocument:
    """Bibliographic text fields for a single screening pool source."""

    source_id: str
    title: str
    abstract: str = ""
    venue: str = ""
    fulltext_excerpt: str = ""


@dataclass(frozen=True)
class RankedCandidate:
    """Single deterministically ranked screening candidate."""

    source_id: str
    score: float
    rank: int


@dataclass(frozen=True)
class PriorityRankingResult:
    """Complete deterministic output of active-learning candidate prioritization."""

    requested_ranker: str
    effective_ranker: str
    phase: str
    fallback_reason: str | None
    n_train_included: int
    n_train_excluded: int
    n_train_total: int
    pool_size: int
    vocab_size: int
    ranked: list[RankedCandidate]


# ---------------------------------------------------------------------------
# 1. Bilingual TR/EN feature extraction & pure-SciPy TF-IDF CSR builder
# ---------------------------------------------------------------------------


def extract_bilingual_features(text: str | None, *, include_char_ngrams: bool = True) -> list[str]:
    """Extract deterministic bilingual TR/EN lexical, stemmed, bigram, and char 4-gram tokens."""
    if not text:
        return []
    words: list[str] = []
    stems: list[str] = []
    for raw in _RAW_TOKEN_RE.findall(text):
        folded = fold_tr(raw, ascii_fold=True)
        for piece in _ASCII_ALNUM_RE.findall(folded):
            words.append(piece)
            stem = stem_tr_en(raw if folded == piece else piece)
            stems.append(stem if len(stem) >= 2 else piece)

    feats: list[str] = []
    for word, stem in zip(words, stems, strict=True):
        feats.append(f"w:{word}")
        if len(stem) >= 3:
            feats.append(f"s:{stem}")
        if include_char_ngrams and len(word) >= 5:
            for idx in range(len(word) - 3):
                feats.append(f"g4:{word[idx : idx + 4]}")

    for idx in range(len(words) - 1):
        feats.append(f"b:{words[idx]}_{words[idx + 1]}")
        if stems[idx] != words[idx] or stems[idx + 1] != words[idx + 1]:
            feats.append(f"sb:{stems[idx]}_{stems[idx + 1]}")
    return feats


class BilingualTfidfVectorizer:
    """Deterministic sublinear L2-normalized bilingual TF-IDF CSR builder (zero scikit-learn)."""

    def __init__(
        self,
        *,
        min_df: int | None = None,
        max_features: int = DEFAULT_MAX_FEATURES,
        include_char_ngrams: bool = True,
    ) -> None:
        if min_df is not None and min_df < 1:
            raise ValueError("min_df must be >= 1 when specified.")
        if max_features < 1:
            raise ValueError("max_features must be >= 1.")
        self.min_df = min_df
        self.max_features = max_features
        self.include_char_ngrams = include_char_ngrams
        self.vocab: dict[str, int] = {}
        self.idf: np.ndarray = np.empty(0, dtype=np.float64)
        self.min_df_used: int = 1

    def _fit_from_weighted_rows(
        self, weighted_rows: Sequence[Mapping[str, float]]
    ) -> sparse.csr_matrix:
        n_docs = len(weighted_rows)
        if n_docs == 0:
            self.vocab = {}
            self.idf = np.empty(0, dtype=np.float64)
            self.min_df_used = 1
            return sparse.csr_matrix((0, 0), dtype=np.float64)

        df: collections.Counter[str] = collections.Counter()
        for row in weighted_rows:
            for tok in row:
                df[tok] += 1

        effective_min_df = self.min_df if self.min_df is not None else (2 if n_docs >= 20 else 1)
        eligible = [tok for tok, cnt in df.items() if cnt >= effective_min_df]
        if not eligible and effective_min_df > 1:
            effective_min_df = 1
            eligible = list(df.keys())
        self.min_df_used = effective_min_df

        if len(eligible) > self.max_features:
            eligible.sort(key=lambda tok: (-df[tok], tok))
            eligible = eligible[: self.max_features]

        # Clean dense alphabetical indexing 0..V-1 ensures 100% platform determinism.
        ordered_tokens = sorted(eligible)
        self.vocab = {tok: idx for idx, tok in enumerate(ordered_tokens)}
        n_feat = len(self.vocab)
        self.idf = np.array(
            [math.log((1.0 + n_docs) / (1.0 + df[tok])) + 1.0 for tok in ordered_tokens],
            dtype=np.float64,
        )
        return self._rows_to_csr(weighted_rows, n_feat=n_feat)

    def _rows_to_csr(
        self,
        weighted_rows: Sequence[Mapping[str, float]],
        *,
        n_feat: int,
    ) -> sparse.csr_matrix:
        n_docs = len(weighted_rows)
        if n_docs == 0 or n_feat == 0:
            return sparse.csr_matrix((n_docs, n_feat), dtype=np.float64)

        vocab = self.vocab
        idf = self.idf
        indptr: list[int] = [0]
        indices: list[int] = []
        data: list[float] = []

        for row in weighted_rows:
            pairs: list[tuple[int, float]] = []
            norm_sq = 0.0
            for tok, tf_val in row.items():
                ci = vocab.get(tok)
                if ci is None or tf_val <= 0.0:
                    continue
                val = tf_val * float(idf[ci])
                pairs.append((ci, val))
                norm_sq += val * val
            if not pairs or norm_sq <= 0.0:
                indptr.append(len(indices))
                continue
            pairs.sort(key=lambda item: item[0])
            inv_norm = 1.0 / math.sqrt(norm_sq)
            for ci, val in pairs:
                indices.append(ci)
                data.append(val * inv_norm)
            indptr.append(len(indices))

        return sparse.csr_matrix(
            (
                np.asarray(data, dtype=np.float64),
                np.asarray(indices, dtype=np.int32),
                np.asarray(indptr, dtype=np.int32),
            ),
            shape=(n_docs, n_feat),
        )

    def _weighted_fields_to_tf(self, fields: Sequence[tuple[str, float]]) -> dict[str, float]:
        combined: dict[str, float] = {}
        for text, weight in fields:
            if not text or weight <= 0.0:
                continue
            counts = collections.Counter(
                extract_bilingual_features(text, include_char_ngrams=self.include_char_ngrams)
            )
            for tok, cnt in counts.items():
                combined[tok] = combined.get(tok, 0.0) + weight * (1.0 + math.log(cnt))
        return combined

    def fit_transform_texts(self, texts: Sequence[str]) -> sparse.csr_matrix:
        """Fit vocabulary/IDF on plain text strings and return L2-normalized CSR matrix."""
        rows = [self._weighted_fields_to_tf([(text, 1.0)]) for text in texts]
        return self._fit_from_weighted_rows(rows)

    def fit_transform_documents(self, docs: Sequence[WeightedDocument]) -> sparse.csr_matrix:
        """Fit vocabulary/IDF on weighted bibliographic documents (title 2x, abs 1x, venue 0.5x)."""
        rows = [
            self._weighted_fields_to_tf(
                [
                    (doc.title, 2.0),
                    (doc.abstract, 1.0),
                    (doc.fulltext_excerpt, 1.0),
                    (doc.venue, 0.5),
                ]
            )
            for doc in docs
        ]
        return self._fit_from_weighted_rows(rows)

    def transform_texts(self, texts: Sequence[str]) -> sparse.csr_matrix:
        """Project plain text strings into the fitted TF-IDF space."""
        rows = [self._weighted_fields_to_tf([(text, 1.0)]) for text in texts]
        return self._rows_to_csr(rows, n_feat=len(self.vocab))

    def transform_weighted_fields(self, fields: Sequence[tuple[str, float]]) -> sparse.csr_matrix:
        """Project weighted ``(text, weight)`` pairs into a single-row L2-normalized CSR vector."""
        row = self._weighted_fields_to_tf(fields)
        return self._rows_to_csr([row], n_feat=len(self.vocab))


def build_tfidf_matrix(
    texts: Sequence[str],
    *,
    min_df: int | None = None,
    max_features: int = DEFAULT_MAX_FEATURES,
    include_char_ngrams: bool = True,
) -> tuple[sparse.csr_matrix, BilingualTfidfVectorizer]:
    """Convenience builder returning ``(X_csr, fitted_vectorizer)`` for plain texts."""
    vec = BilingualTfidfVectorizer(
        min_df=min_df,
        max_features=max_features,
        include_char_ngrams=include_char_ngrams,
    )
    return vec.fit_transform_texts(texts), vec


# ---------------------------------------------------------------------------
# 2. Three-stage active-learning rankers (Rubric Cosine -> Dynamic CNB -> L2 LogReg)
# ---------------------------------------------------------------------------


def score_rubric_cosine(
    X_pool: sparse.csr_matrix,
    q_pos: sparse.csr_matrix,
    q_neg: sparse.csr_matrix | None = None,
    *,
    neg_weight: float = 0.35,
) -> np.ndarray:
    """Cold-start Phase 1 ranker: cosine similarity against positive minus negative rubric."""
    n_pool = int(X_pool.shape[0])
    if n_pool == 0 or int(X_pool.shape[1]) == 0:
        return np.zeros(n_pool, dtype=np.float64)

    if q_pos.nnz > 0:
        q_pos_vec = np.asarray(q_pos.toarray(), dtype=np.float64).ravel()
        s_pos = np.asarray(X_pool @ q_pos_vec, dtype=np.float64).ravel()
    else:
        s_pos = np.zeros(n_pool, dtype=np.float64)

    if q_neg is not None and q_neg.nnz > 0 and neg_weight > 0.0:
        q_neg_vec = np.asarray(q_neg.toarray(), dtype=np.float64).ravel()
        s_neg = np.asarray(X_pool @ q_neg_vec, dtype=np.float64).ravel()
        return np.asarray(s_pos - neg_weight * s_neg, dtype=np.float64)
    return s_pos


def score_complement_nb(
    X_train: sparse.csr_matrix,
    y_train: np.ndarray,
    X_pool: sparse.csr_matrix,
    *,
    alpha: float = 1.0,
    dynamic_balance_beta: float = 0.15,
) -> np.ndarray:
    """SAFE Phase 2: Dynamic-Balanced Complement Naive Bayes (Rennie et al. 2003)."""
    n_pool = int(X_pool.shape[0])
    if n_pool == 0 or int(X_pool.shape[1]) == 0:
        return np.zeros(n_pool, dtype=np.float64)

    y_arr = np.asarray(y_train, dtype=np.int32).ravel()
    pos_mask = y_arr == 1
    neg_mask = y_arr == 0
    n_pos = int(np.sum(pos_mask))
    n_neg = int(np.sum(neg_mask))
    if n_pos < 1 or n_neg < 1:
        raise ValueError("score_complement_nb requires >= 1 positive and >= 1 negative example.")
    if alpha <= 0.0 or not math.isfinite(alpha):
        raise ValueError("alpha must be finite and > 0.")

    if dynamic_balance_beta > 0.0:
        ratio = n_neg / n_pos
        pos_scale = (ratio**dynamic_balance_beta) if ratio > 1.0 else 1.0
        neg_scale = ((1.0 / ratio) ** dynamic_balance_beta) if ratio < 1.0 else 1.0
    else:
        pos_scale = 1.0
        neg_scale = 1.0

    neg_raw = np.asarray(X_train[neg_mask].sum(axis=0), dtype=np.float64).ravel()
    pos_raw = np.asarray(X_train[pos_mask].sum(axis=0), dtype=np.float64).ravel()
    neg_sum = neg_raw * neg_scale + alpha
    pos_sum = pos_raw * pos_scale + alpha

    w_pos = -np.log(neg_sum / float(neg_sum.sum()))
    w_pos /= float(np.sum(np.abs(w_pos))) + 1e-12
    w_neg = -np.log(pos_sum / float(pos_sum.sum()))
    w_neg /= float(np.sum(np.abs(w_neg))) + 1e-12

    s_pos = np.asarray(X_pool @ w_pos, dtype=np.float64).ravel()
    s_neg = np.asarray(X_pool @ w_neg, dtype=np.float64).ravel()
    return np.asarray(s_pos - s_neg, dtype=np.float64)


def _logreg_loss_and_grad(
    params: np.ndarray,
    X_train: sparse.csr_matrix,
    y_f: np.ndarray,
    sample_w: np.ndarray,
    lam: float,
) -> tuple[float, np.ndarray]:
    """Exact class-balanced L2 logistic loss and analytic gradient (overflow-free)."""
    w = params[:-1]
    b = float(params[-1])
    z = np.asarray(X_train @ w, dtype=np.float64).ravel() + b
    loss_vec = np.logaddexp(0.0, z) - y_f * z
    loss = float(np.dot(sample_w, loss_vec) + 0.5 * lam * float(np.dot(w, w)))
    probs = special.expit(z)
    diff = sample_w * (probs - y_f)
    grad = np.empty_like(params)
    grad[:-1] = np.asarray(X_train.T @ diff, dtype=np.float64).ravel() + lam * w
    grad[-1] = float(np.sum(diff))
    return loss, grad


def score_l2_logreg(
    X_train: sparse.csr_matrix,
    y_train: np.ndarray,
    X_pool: sparse.csr_matrix,
    *,
    C: float = 4.0,
    max_iter: int = 100,
) -> np.ndarray:
    """SAFE Phase 3: Class-balanced L2 Logistic Regression via SciPy L-BFGS-B."""
    n_pool = int(X_pool.shape[0])
    n_feat = int(X_train.shape[1])
    if n_pool == 0 or n_feat == 0:
        return np.zeros(n_pool, dtype=np.float64)

    y_arr = np.asarray(y_train, dtype=np.int32).ravel()
    n_samples = int(y_arr.shape[0])
    n_pos = int(np.sum(y_arr == 1))
    n_neg = int(np.sum(y_arr == 0))
    if n_pos < 1 or n_neg < 1:
        raise ValueError("score_l2_logreg requires >= 1 positive and >= 1 negative example.")
    if C <= 0.0 or not math.isfinite(C):
        raise ValueError("C must be finite and > 0.")

    sample_w = np.where(
        y_arr == 1,
        n_samples / (2.0 * n_pos),
        n_samples / (2.0 * n_neg),
    ).astype(np.float64)
    y_f = (y_arr == 1).astype(np.float64)
    lam = 1.0 / C

    init = np.zeros(n_feat + 1, dtype=np.float64)
    res = optimize.minimize(
        _logreg_loss_and_grad,
        init,
        args=(X_train, y_f, sample_w, lam),
        method="L-BFGS-B",
        jac=True,
        options={"maxiter": max_iter, "ftol": 1e-9},
    )
    w_opt = res.x[:-1]
    b_opt = float(res.x[-1])
    # Return linear log-odds margin (monotone with probability, avoids float64 sigmoid saturation).
    return np.asarray(X_pool @ w_opt, dtype=np.float64).ravel() + b_opt


def select_ranker_model(
    requested_ranker: str,
    *,
    n_included: int,
    n_excluded: int,
) -> tuple[str, str, str | None]:
    """Select active-learning stage/model deterministically (SAFE Phase 1 -> 2 -> 3)."""
    if requested_ranker not in VALID_RANKERS:
        raise ValueError(
            f"Unknown ranker {requested_ranker!r}; expected one of {', '.join(VALID_RANKERS)}."
        )
    has_both = n_included >= 1 and n_excluded >= 1
    n_total = n_included + n_excluded

    if requested_ranker == "rubric":
        return "rubric", PHASE_COLD_START, None
    if requested_ranker == "auto":
        if not has_both:
            return "rubric", PHASE_COLD_START, None
        if n_included >= PHASE3_MIN_INCLUDES and n_total >= PHASE3_MIN_FINALIZED:
            return "logreg", PHASE_MATURE_LOGREG, None
        return "cnb", PHASE_EARLY_CNB, None
    if requested_ranker == "cnb":
        if not has_both:
            return "rubric", PHASE_COLD_START, "insufficient_finalized_classes_for_cnb"
        return "cnb", PHASE_EARLY_CNB, None
    # requested_ranker == "logreg"
    if not has_both:
        return "rubric", PHASE_COLD_START, "insufficient_finalized_classes_for_logreg"
    return "logreg", PHASE_MATURE_LOGREG, None


def _canonical_sort_score(raw: float) -> float:
    if not math.isfinite(raw):
        return 0.0
    rounded = round(float(raw), _SCORE_TIE_DECIMALS)
    return 0.0 if rounded == 0.0 else rounded


def rank_screening_candidates(
    *,
    pool_documents: Sequence[WeightedDocument],
    candidate_ids: Sequence[str],
    consensus_labels: Mapping[str, str],
    rubric_positive_fields: Sequence[tuple[str, float]],
    rubric_negative_fields: Sequence[tuple[str, float]] = (),
    ranker: str = "auto",
    min_df: int | None = None,
    max_features: int = DEFAULT_MAX_FEATURES,
) -> PriorityRankingResult:
    """Rank unscreened candidates deterministically using consensus-only training labels.

    Slot A<->B isolation invariant:
    - The TF-IDF space is built over all non-blocked ``pool_documents`` sorted by ``source_id``,
      so vocabulary/IDF never depends on which slot is requesting a batch.
    - Training uses strictly ``consensus_labels[sid] in ("include", "exclude")`` sorted by
      ``source_id``; pending single-slot votes and unresolved conflicts are ignored.
    - Final candidate ordering breaks ties deterministically by ``source_id``.
    """
    # Deduplicate and sort pool deterministically by source_id.
    doc_by_id: dict[str, WeightedDocument] = {doc.source_id: doc for doc in pool_documents}
    sorted_pool_ids = sorted(doc_by_id)
    sorted_pool_docs = [doc_by_id[sid] for sid in sorted_pool_ids]
    pool_index = {sid: idx for idx, sid in enumerate(sorted_pool_ids)}

    # Strictly filter to consensus-finalized include/exclude decisions inside the stage pool.
    train_ids: list[str] = []
    train_labels: list[int] = []
    for sid in sorted_pool_ids:
        decision = consensus_labels.get(sid)
        if decision == "include":
            train_ids.append(sid)
            train_labels.append(1)
        elif decision == "exclude":
            train_ids.append(sid)
            train_labels.append(0)

    n_inc = sum(train_labels)
    n_exc = len(train_labels) - n_inc
    effective_ranker, phase, fallback_reason = select_ranker_model(
        ranker, n_included=n_inc, n_excluded=n_exc
    )

    ordered_candidates = sorted(sid for sid in dict.fromkeys(candidate_ids) if sid in pool_index)
    if not ordered_candidates:
        return PriorityRankingResult(
            requested_ranker=ranker,
            effective_ranker=effective_ranker,
            phase=phase,
            fallback_reason=fallback_reason,
            n_train_included=n_inc,
            n_train_excluded=n_exc,
            n_train_total=len(train_labels),
            pool_size=len(sorted_pool_docs),
            vocab_size=0,
            ranked=[],
        )

    vec = BilingualTfidfVectorizer(min_df=min_df, max_features=max_features)
    X_all = vec.fit_transform_documents(sorted_pool_docs)

    if effective_ranker == "rubric":
        q_pos = vec.transform_weighted_fields(rubric_positive_fields)
        if q_pos.nnz == 0 and vec.min_df_used > 1 and min_df is None:
            # Rare rubric terms may appear in only 1 candidate; refit with min_df=1.
            vec = BilingualTfidfVectorizer(min_df=1, max_features=max_features)
            X_all = vec.fit_transform_documents(sorted_pool_docs)
            q_pos = vec.transform_weighted_fields(rubric_positive_fields)
        q_neg = (
            vec.transform_weighted_fields(rubric_negative_fields)
            if rubric_negative_fields
            else None
        )
        cand_idx = [pool_index[sid] for sid in ordered_candidates]
        scores = score_rubric_cosine(X_all[cand_idx], q_pos, q_neg)
    else:
        train_idx = [pool_index[sid] for sid in train_ids]
        cand_idx = [pool_index[sid] for sid in ordered_candidates]
        X_train = X_all[train_idx]
        y_train = np.asarray(train_labels, dtype=np.int32)
        X_pool = X_all[cand_idx]
        if effective_ranker == "logreg":
            scores = score_l2_logreg(X_train, y_train, X_pool)
        else:
            scores = score_complement_nb(X_train, y_train, X_pool)

    scored_pairs = [
        (sid, _canonical_sort_score(float(scores[idx])))
        for idx, sid in enumerate(ordered_candidates)
    ]
    scored_pairs.sort(key=lambda pair: (-pair[1], pair[0]))

    ranked = [
        RankedCandidate(source_id=sid, score=round(score, 8), rank=rank_no)
        for rank_no, (sid, score) in enumerate(scored_pairs, start=1)
    ]
    return PriorityRankingResult(
        requested_ranker=ranker,
        effective_ranker=effective_ranker,
        phase=phase,
        fallback_reason=fallback_reason,
        n_train_included=n_inc,
        n_train_excluded=n_exc,
        n_train_total=len(train_labels),
        pool_size=len(sorted_pool_docs),
        vocab_size=len(vec.vocab),
        ranked=ranked,
    )


# ---------------------------------------------------------------------------
# 3. SAFE 4-Criterion Tracker + Callaghan & Müller-Hansen (2020) Hypergeometric Stopping
# ---------------------------------------------------------------------------


def _min_missed_under_h0(included_count: int, target_recall: float) -> int:
    """Minimum number of missed relevant records required for actual recall < target_recall."""
    min_total_h0 = int(math.floor((included_count / target_recall) + 1e-12)) + 1
    return max(1, min_total_h0 - included_count)


def hypergeometric_stopping_p_value(
    *,
    total_pool_size: int,
    screened_count: int,
    included_count: int,
    consecutive_irrelevant: int,
    target_recall: float = DEFAULT_TARGET_RECALL,
) -> tuple[float, int]:
    """Conservative Callaghan & Müller-Hansen (2020) hypergeometric p-value on trailing streak.

    Tests ``H0: recall < target_recall`` given ``consecutive_irrelevant`` trailing consensus
    exclusions (``k_w = 0`` relevant hits in the trailing streak window) out of
    ``M = remaining + consecutive_irrelevant`` records remaining at the start of the streak.

    Returns ``(p_value, k_missed_under_h0)``.
    """
    if not math.isfinite(target_recall) or not (0.0 < target_recall < 1.0):
        raise ValueError("target_recall must be finite and strictly within (0, 1).")
    if total_pool_size < 0:
        raise ValueError("total_pool_size must be >= 0.")
    if screened_count < 0 or screened_count > total_pool_size:
        raise ValueError("screened_count must satisfy 0 <= screened_count <= total_pool_size.")
    if included_count < 0 or included_count > screened_count:
        raise ValueError("included_count must satisfy 0 <= included_count <= screened_count.")
    max_streak = screened_count - included_count
    if consecutive_irrelevant < 0 or consecutive_irrelevant > max_streak:
        raise ValueError(
            "consecutive_irrelevant must satisfy 0 <= consecutive_irrelevant <= excluded_count."
        )

    k_missed = _min_missed_under_h0(included_count, target_recall)
    if total_pool_size == 0:
        return 1.0, k_missed

    remaining = total_pool_size - screened_count
    if remaining == 0 or k_missed > remaining:
        # Even if every remaining record were relevant, recall >= target_recall is guaranteed.
        return 0.0, k_missed
    if consecutive_irrelevant == 0:
        return 1.0, k_missed

    urn_size = remaining + consecutive_irrelevant
    raw_p = float(hypergeom.cdf(0, urn_size, k_missed, consecutive_irrelevant))
    return max(0.0, min(1.0, raw_p)), k_missed


def hypergeometric_window_min_p_value(
    finalized_outcomes: Sequence[int],
    *,
    total_pool_size: int,
    target_recall: float = DEFAULT_TARGET_RECALL,
) -> dict[str, Any]:
    """Exact Callaghan & Müller-Hansen (2020) minimum p-value across all trailing windows.

    Exploits exact monotonicity of ``hypergeom.cdf(k_w, remaining + n_w, k_missed + k_w, n_w)``
    with respect to ``n_w`` at fixed ``k_w``: the global minimum over ``n_w in 1..screened``
    can only occur at ``n_w = screened`` or immediately before each ``include`` going backwards.
    """
    if not math.isfinite(target_recall) or not (0.0 < target_recall < 1.0):
        raise ValueError("target_recall must be finite and strictly within (0, 1).")
    screened = len(finalized_outcomes)
    if total_pool_size < 0 or screened > total_pool_size:
        raise ValueError("Require 0 <= len(finalized_outcomes) <= total_pool_size.")
    if any(y not in (0, 1) for y in finalized_outcomes):
        raise ValueError("finalized_outcomes must contain only 0 (exclude) and 1 (include).")

    included = sum(finalized_outcomes)
    k_missed = _min_missed_under_h0(included, target_recall)
    remaining = total_pool_size - screened

    if total_pool_size == 0 or screened == 0:
        return {
            "p_value": 1.0,
            "best_window_size": 0,
            "best_window_relevant": 0,
            "k_missed_h0": k_missed,
        }
    if remaining == 0 or k_missed > remaining:
        return {
            "p_value": 0.0,
            "best_window_size": screened,
            "best_window_relevant": included,
            "k_missed_h0": k_missed,
        }

    # Candidate window lengths (exact jump points right before each include + full screened length).
    candidate_windows: list[tuple[int, int]] = []
    running_rel = 0
    for offset in range(1, screened + 1):
        val = finalized_outcomes[screened - offset]
        if val == 1:
            nw_before = offset - 1
            if nw_before >= 1:
                candidate_windows.append((nw_before, running_rel))
            running_rel += 1
    candidate_windows.append((screened, running_rel))

    best_p = 1.0
    best_nw = 0
    best_kw = 0
    for nw, kw in candidate_windows:
        raw_p = float(hypergeom.cdf(kw, remaining + nw, k_missed + kw, nw))
        p_val = max(0.0, min(1.0, raw_p))
        if p_val < best_p or (p_val == best_p and nw > best_nw):
            best_p = p_val
            best_nw = nw
            best_kw = kw

    return {
        "p_value": best_p,
        "best_window_size": best_nw,
        "best_window_relevant": best_kw,
        "k_missed_h0": k_missed,
    }


def estimate_unbiased_prevalence(
    *,
    total_pool_size: int,
    random_sample_size: int = 0,
    random_sample_included: int = 0,
    ht_observations: Sequence[tuple[int, float]] | None = None,
    capture_n1: int | None = None,
    capture_n2: int | None = None,
    capture_m2: int | None = None,
    al_screened_count: int | None = None,
    al_included_count: int | None = None,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Estimate unbiased pool prevalence under active-learning screening (zero LLM).

    In active-learning screening, the naive inclusion rate ``included / screened * N``
    overestimates true corpus prevalence by 3-10x because relevant records are intentionally
    surfaced first. This estimator provides three bias-corrected methods:

    1. **Horvitz-Thompson (1952)** inverse-probability estimator over observations ``(y_i, pi_i)``
       (combining certainty prioritized strata ``pi_i = 1.0`` and random calibration probes
       ``pi_i = k / N_rem``) with stratified Wilson 95% CI.
    2. **Simple Random Calibration Sample** (uniform random sample ``random_sample_size`` with
       ``random_sample_included`` relevant) with exact Wilson (1927) 95% CI.
    3. **Capture-Recapture** Chapman (1951) bias-corrected Lincoln-Petersen and Chao (1987)
       heterogeneity-robust lower-bound estimators from two independent lists ``(n1, n2, m2)``.
    """
    from statistics import NormalDist

    if total_pool_size < 0:
        raise ValueError("total_pool_size must be >= 0.")
    if not math.isfinite(confidence) or not (0.0 < confidence < 1.0):
        raise ValueError("confidence must be finite and strictly within (0, 1).")
    if random_sample_size < 0 or random_sample_included < 0:
        raise ValueError("random_sample_size and random_sample_included must be >= 0.")
    if random_sample_included > random_sample_size:
        raise ValueError("random_sample_included cannot exceed random_sample_size.")

    capture_args = (capture_n1, capture_n2, capture_m2)
    has_capture = any(x is not None for x in capture_args)
    if has_capture:
        if capture_n1 is None or capture_n2 is None or capture_m2 is None:
            raise ValueError("Provide all three of capture_n1, capture_n2, and capture_m2.")
        if capture_n1 < 0 or capture_n2 < 0 or capture_m2 < 0:
            raise ValueError("capture_n1, capture_n2, and capture_m2 must be >= 0.")
        if capture_m2 > min(capture_n1, capture_n2):
            raise ValueError("capture_m2 cannot exceed min(capture_n1, capture_n2).")

    z_crit = float(NormalDist().inv_cdf(0.5 + confidence / 2.0))

    srs_block: dict[str, Any] | None = None
    if random_sample_size > 0:
        prop = wilson_ci(random_sample_included, random_sample_size, confidence=confidence)
        est_total_raw = prop.estimate * total_pool_size
        est_total_int = (
            min(total_pool_size, math.ceil(est_total_raw)) if total_pool_size > 0 else 0
        )
        fpc = (
            max(0.0, (total_pool_size - random_sample_size) / max(1, total_pool_size - 1))
            if total_pool_size > 1
            else 0.0
        )
        srs_block = {
            "method": "random_calibration_sample",
            "sample_size": random_sample_size,
            "sample_included": random_sample_included,
            "prevalence": round(prop.estimate, 6),
            "wilson_ci95": [round(prop.low, 6), round(prop.high, 6)],
            "estimated_total_relevant_raw": round(est_total_raw, 4),
            "estimated_total_relevant": est_total_int,
            "total_relevant_ci95": [
                round(prop.low * total_pool_size, 4),
                round(prop.high * total_pool_size, 4),
            ],
            "finite_population_correction": round(fpc, 6),
        }

    ht_block: dict[str, Any] | None = None
    if ht_observations is not None and len(ht_observations) > 0:
        obs_list: list[tuple[int, float]] = []
        for y_val, pi_val in ht_observations:
            if y_val not in (0, 1):
                raise ValueError("ht_observations outcomes must be 0 or 1.")
            if not math.isfinite(pi_val) or not (0.0 < pi_val <= 1.0):
                raise ValueError("ht_observations inclusion probabilities must be in (0, 1].")
            obs_list.append((int(y_val), float(pi_val)))

        obs_inc = sum(y for y, _ in obs_list)
        r_hat_raw = sum(y / pi for y, pi in obs_list)
        r_hat = (
            min(float(total_pool_size), max(float(obs_inc), r_hat_raw))
            if total_pool_size > 0
            else 0.0
        )
        p_hat = (r_hat / total_pool_size) if total_pool_size > 0 else 0.0
        var_ht = sum(((1.0 - pi) / (pi * pi)) * y for y, pi in obs_list)
        se_ht = math.sqrt(max(0.0, var_ht))

        # Split certainty stratum (pi == 1.0) vs probabilistic calibration stratum (pi < 1.0).
        cert_obs = [(y, pi) for y, pi in obs_list if pi >= 1.0 - 1e-12]
        rand_obs = [(y, pi) for y, pi in obs_list if pi < 1.0 - 1e-12]
        n_cert = len(cert_obs)
        inc_cert = sum(y for y, _ in cert_obs)
        n_rand = len(rand_obs)
        inc_rand = sum(y for y, _ in rand_obs)

        norm_r_lo = max(float(obs_inc), r_hat - z_crit * se_ht)
        norm_r_hi = min(float(total_pool_size), r_hat + z_crit * se_ht) if total_pool_size else 0.0

        if n_rand > 0 and total_pool_size > 0:
            rand_pis = [pi for _, pi in rand_obs]
            uniform_rand_pi = (max(rand_pis) - min(rand_pis)) <= 1e-9
            if uniform_rand_pi:
                # Exact stratified Wilson interval: known certainty count + Wilson CI on remainder.
                n_rem = max(0, total_pool_size - n_cert)
                w_rand = wilson_ci(inc_rand, n_rand, confidence=confidence)
                r_lo = max(float(obs_inc), float(inc_cert) + w_rand.low * n_rem)
                r_hi = min(float(total_pool_size), float(inc_cert) + w_rand.high * n_rem)
                wilson_p_ci = [
                    round(r_lo / total_pool_size, 6),
                    round(r_hi / total_pool_size, 6),
                ]
                ci_method = "stratified_wilson_ht"
            else:
                # Kish effective sample size Wilson CI combined with HT normal interval.
                weights = [1.0 / pi for _, pi in obs_list]
                w_sum = sum(weights)
                w_sq_sum = sum(w * w for w in weights)
                n_eff = max(1, int(round((w_sum * w_sum) / w_sq_sum))) if w_sq_sum > 0 else 1
                k_eff = min(n_eff, max(0, int(round(p_hat * n_eff))))
                w_eff = wilson_ci(k_eff, n_eff, confidence=confidence)
                r_lo = max(float(obs_inc), min(norm_r_lo, w_eff.low * total_pool_size))
                r_hi = min(float(total_pool_size), max(norm_r_hi, w_eff.high * total_pool_size))
                wilson_p_ci = [
                    round(r_lo / total_pool_size, 6),
                    round(r_hi / total_pool_size, 6),
                ]
                ci_method = "kish_wilson_ht"
        else:
            r_lo = norm_r_lo
            r_hi = norm_r_hi
            if total_pool_size > 0:
                w_all = wilson_ci(min(total_pool_size, obs_inc), total_pool_size, confidence)
                wilson_p_ci = [round(w_all.low, 6), round(w_all.high, 6)]
            else:
                wilson_p_ci = [0.0, 0.0]
            ci_method = "certainty_census"

        ht_block = {
            "method": "horvitz_thompson",
            "n_observations": len(obs_list),
            "n_certainty_stratum": n_cert,
            "included_certainty_stratum": inc_cert,
            "n_probabilistic_stratum": n_rand,
            "included_probabilistic_stratum": inc_rand,
            "prevalence": round(p_hat, 6),
            "wilson_ci95": wilson_p_ci,
            "ci_method": ci_method,
            "estimated_total_relevant_raw": round(r_hat_raw, 4),
            "estimated_total_relevant": (
                min(total_pool_size, math.ceil(r_hat)) if total_pool_size > 0 else 0
            ),
            "se_total_relevant": round(se_ht, 6),
            "total_relevant_ci95": [round(r_lo, 4), round(r_hi, 4)],
        }

    cap_block: dict[str, Any] | None = None
    if has_capture and capture_n1 is not None and capture_n2 is not None and capture_m2 is not None:
        s_obs = capture_n1 + capture_n2 - capture_m2
        chapman_r = ((capture_n1 + 1) * (capture_n2 + 1)) / (capture_m2 + 1) - 1.0
        chapman_var = (
            (capture_n1 + 1)
            * (capture_n2 + 1)
            * (capture_n1 - capture_m2)
            * (capture_n2 - capture_m2)
        ) / (((capture_m2 + 1) ** 2) * (capture_m2 + 2))
        chapman_se = math.sqrt(max(0.0, chapman_var))
        chapman_r_bounded = (
            min(float(total_pool_size), max(float(s_obs), chapman_r))
            if total_pool_size > 0
            else max(float(s_obs), chapman_r)
        )
        r_lo_cap = max(float(s_obs), chapman_r_bounded - z_crit * chapman_se)
        r_hi_cap = (
            min(float(total_pool_size), chapman_r_bounded + z_crit * chapman_se)
            if total_pool_size > 0
            else chapman_r_bounded + z_crit * chapman_se
        )

        f1 = (capture_n1 - capture_m2) + (capture_n2 - capture_m2)
        f2 = capture_m2
        chao_r = float(s_obs) + (f1 * max(0, f1 - 1)) / (2.0 * (f2 + 1))
        chao_r_bounded = (
            min(float(total_pool_size), chao_r) if total_pool_size > 0 else chao_r
        )

        cap_prev = (chapman_r_bounded / total_pool_size) if total_pool_size > 0 else None
        cap_wilson_ci: list[float] | None = None
        if total_pool_size > 0:
            k_cap = min(total_pool_size, max(0, int(round(chapman_r_bounded))))
            w_cap = wilson_ci(k_cap, total_pool_size, confidence=confidence)
            cap_wilson_ci = [
                round(min(w_cap.low, r_lo_cap / total_pool_size), 6),
                round(max(w_cap.high, r_hi_cap / total_pool_size), 6),
            ]
        cap_block = {
            "method": "capture_recapture_chapman_chao",
            "n1": capture_n1,
            "n2": capture_n2,
            "m2": capture_m2,
            "observed_union": s_obs,
            "chapman_estimated_total_relevant": round(chapman_r_bounded, 4),
            "chapman_se": round(chapman_se, 6),
            "chapman_total_ci95": [round(r_lo_cap, 4), round(r_hi_cap, 4)],
            "chao_lower_bound_relevant": round(chao_r_bounded, 4),
            "prevalence": round(cap_prev, 6) if cap_prev is not None else None,
            "wilson_ci95": cap_wilson_ci,
            "estimated_total_relevant": (
                min(total_pool_size, math.ceil(chapman_r_bounded))
                if total_pool_size > 0
                else math.ceil(chapman_r_bounded)
            ),
        }

    # Select primary unbiased estimator
    primary_method = "none"
    primary_prevalence: float | None = None
    primary_ci95: list[float] | None = None
    primary_total: int | None = None
    if ht_block is not None:
        primary_method = "horvitz_thompson"
        primary_prevalence = float(ht_block["prevalence"])
        primary_ci95 = list(ht_block["wilson_ci95"])
        primary_total = int(ht_block["estimated_total_relevant"])
    elif srs_block is not None:
        primary_method = "random_calibration_sample"
        primary_prevalence = float(srs_block["prevalence"])
        primary_ci95 = list(srs_block["wilson_ci95"])
        primary_total = int(srs_block["estimated_total_relevant"])
    elif cap_block is not None:
        primary_method = "capture_recapture_chapman"
        primary_prevalence = cap_block["prevalence"]
        primary_ci95 = cap_block["wilson_ci95"]
        primary_total = int(cap_block["estimated_total_relevant"])

    naive_comparison: dict[str, Any] | None = None
    if (
        al_screened_count is not None
        and al_included_count is not None
        and al_screened_count > 0
    ):
        naive_rate = al_included_count / al_screened_count
        naive_total = math.ceil(naive_rate * total_pool_size) if total_pool_size > 0 else 0
        bias_factor: float | None = None
        if primary_prevalence is not None and primary_prevalence > 0.0:
            bias_factor = round(naive_rate / primary_prevalence, 4)
        naive_comparison = {
            "al_screened_count": al_screened_count,
            "al_included_count": al_included_count,
            "naive_inclusion_rate": round(naive_rate, 6),
            "naive_estimated_total_relevant": naive_total,
            "naive_upward_bias_factor": bias_factor,
            "bias_warning": True,
        }

    advisory = (
        None
        if primary_method != "none"
        else (
            "No random calibration sample or capture-recapture data supplied; raw active-learning "
            "inclusion rate is upwardly biased (typically 3-10x). Run "
            "'ri screen prepare --stage <stage> --slot <a|b> --random-sample K' to calibrate."
        )
    )
    return {
        "calibrated": primary_method != "none",
        "primary_method": primary_method,
        "pool_size": total_pool_size,
        "confidence": confidence,
        "prevalence": primary_prevalence,
        "wilson_ci95": primary_ci95,
        "estimated_total_relevant": primary_total,
        "safe_double_r_hat_threshold": (2 * primary_total) if primary_total is not None else None,
        "random_calibration": srs_block,
        "horvitz_thompson": ht_block,
        "capture_recapture": cap_block,
        "naive_comparison": naive_comparison,
        "advisory": advisory,
    }


def compute_stopping_telemetry(
    *,
    finalized_outcomes: Sequence[int],
    total_pool_size: int,
    finalized_included_ids: Iterable[str] = (),
    key_source_ids: Sequence[str] = (),
    target_recall: float = DEFAULT_TARGET_RECALL,
    alpha: float = DEFAULT_STOPPING_ALPHA,
    min_screened_pct: float = DEFAULT_SAFE_MIN_SCREENED_PCT,
    consecutive_irrelevant_threshold: int | None = None,
    model_switched: bool | None = None,
    random_sample_size: int = 0,
    random_sample_included: int = 0,
    ht_observations: Sequence[tuple[int, float]] | None = None,
    capture_n1: int | None = None,
    capture_n2: int | None = None,
    capture_m2: int | None = None,
) -> dict[str, Any]:
    """Compute advisory SAFE 4-criterion + Callaghan & Müller-Hansen hypergeometric telemetry.

    Strictly advisory: never silently drops or excludes unscreened records without explicit
    human sign-off.
    """
    if not math.isfinite(target_recall) or not (0.0 < target_recall < 1.0):
        raise ValueError("target_recall must be finite and strictly within (0, 1).")
    if not math.isfinite(alpha) or not (0.0 < alpha < 1.0):
        raise ValueError("alpha must be finite and strictly within (0, 1).")
    if not math.isfinite(min_screened_pct) or not (0.0 <= min_screened_pct <= 1.0):
        raise ValueError("min_screened_pct must be finite and within [0, 1].")
    if any(y not in (0, 1) for y in finalized_outcomes):
        raise ValueError("finalized_outcomes must contain only 0 (exclude) and 1 (include).")

    screened_count = len(finalized_outcomes)
    effective_pool = max(total_pool_size, screened_count)
    included_count = sum(finalized_outcomes)
    excluded_count = screened_count - included_count
    remaining_count = effective_pool - screened_count
    screened_pct = (screened_count / effective_pool) if effective_pool > 0 else 0.0

    # Trailing streak of consecutive consensus exclusions since the last include.
    consecutive_irrelevant = 0
    for val in reversed(finalized_outcomes):
        if val == 0:
            consecutive_irrelevant += 1
        else:
            break

    streak_p, k_missed = hypergeometric_stopping_p_value(
        total_pool_size=effective_pool,
        screened_count=screened_count,
        included_count=included_count,
        consecutive_irrelevant=consecutive_irrelevant,
        target_recall=target_recall,
    )
    win_res = hypergeometric_window_min_p_value(
        finalized_outcomes,
        total_pool_size=effective_pool,
        target_recall=target_recall,
    )

    k_stop = (
        consecutive_irrelevant_threshold
        if consecutive_irrelevant_threshold is not None
        else max(
            DEFAULT_SAFE_MIN_CONSECUTIVE_IRRELEVANT,
            math.ceil(DEFAULT_SAFE_CONSECUTIVE_PCT * effective_pool),
        )
    )
    if k_stop < 1:
        raise ValueError("consecutive_irrelevant_threshold must be >= 1.")

    rec_ranker, active_phase, _ = select_ranker_model(
        "auto", n_included=included_count, n_excluded=excluded_count
    )
    auto_switched = (
        included_count >= PHASE3_MIN_INCLUDES and screened_count >= PHASE3_MIN_FINALIZED
    )
    is_model_switched = auto_switched if model_switched is None else bool(model_switched)

    included_id_set = set(finalized_included_ids)
    key_ids_unique = sorted(set(key_source_ids))
    found_key_ids = [sid for sid in key_ids_unique if sid in included_id_set]
    missing_key_ids = [sid for sid in key_ids_unique if sid not in included_id_set]
    key_configured = bool(key_ids_unique)
    key_met: bool | None = (len(found_key_ids) == len(key_ids_unique)) if key_configured else None

    all_screened = effective_pool > 0 and remaining_count == 0
    min_screened_met = effective_pool > 0 and (all_screened or screened_pct >= min_screened_pct)
    streak_met = effective_pool > 0 and (all_screened or consecutive_irrelevant >= k_stop)

    applicable_flags: list[bool] = [min_screened_met, streak_met, is_model_switched]
    if key_configured and key_met is not None:
        applicable_flags.append(key_met)
    safe_ready = bool(effective_pool > 0 and all(applicable_flags))

    has_unbiased_inputs = (
        random_sample_size > 0
        or bool(ht_observations)
        or (capture_n1 is not None and capture_n2 is not None and capture_m2 is not None)
    )
    unbiased_prev: dict[str, Any] | None = None
    if has_unbiased_inputs:
        unbiased_prev = estimate_unbiased_prevalence(
            total_pool_size=effective_pool,
            random_sample_size=random_sample_size,
            random_sample_included=random_sample_included,
            ht_observations=ht_observations,
            capture_n1=capture_n1,
            capture_n2=capture_n2,
            capture_m2=capture_m2,
            al_screened_count=screened_count if screened_count > 0 else None,
            al_included_count=included_count if screened_count > 0 else None,
        )

    prevalence: dict[str, Any] | None = None
    if screened_count > 0:
        prop = wilson_ci(included_count, screened_count)
        est_total_rel = math.ceil(prop.estimate * effective_pool)
        prevalence = {
            "observed_inclusion_rate": round(prop.estimate, 6),
            "wilson_ci95": [round(prop.low, 6), round(prop.high, 6)],
            "estimated_total_relevant": est_total_rel,
            "safe_double_r_hat_threshold": 2 * est_total_rel,
            "double_r_hat_met": screened_count >= 2 * est_total_rel,
            "naive_bias_warning": True,
            "naive_bias_note": (
                "Raw active-learning inclusion rate (included/screened * N) is typically 3-10x "
                "upwardly biased; calibrate with '--random-sample K' for unbiased prevalence."
            ),
            "unbiased_prevalence": unbiased_prev,
        }
    elif unbiased_prev is not None:
        prevalence = {
            "observed_inclusion_rate": None,
            "wilson_ci95": None,
            "estimated_total_relevant": unbiased_prev["estimated_total_relevant"],
            "safe_double_r_hat_threshold": unbiased_prev["safe_double_r_hat_threshold"],
            "double_r_hat_met": False,
            "naive_bias_warning": False,
            "unbiased_prevalence": unbiased_prev,
        }

    hypergeom_met = effective_pool > 0 and streak_p < alpha
    window_met = effective_pool > 0 and win_res["p_value"] < alpha

    if effective_pool == 0:
        advisory_status = "no_pool"
    elif all_screened:
        advisory_status = "all_screened"
    elif safe_ready and hypergeom_met:
        advisory_status = "advisory_stop_ready"
    else:
        advisory_status = "continue_screening"

    return {
        "advisory_only": True,
        "never_auto_excludes": True,
        "human_signoff_required": True,
        "status": advisory_status,
        "all_screened": all_screened,
        "pool_size": effective_pool,
        "finalized_screened": screened_count,
        "finalized_included": included_count,
        "finalized_excluded": excluded_count,
        "remaining_unscreened": remaining_count,
        "screened_pct": round(screened_pct, 6),
        "consecutive_irrelevant": consecutive_irrelevant,
        "prevalence_estimate": prevalence,
        "unbiased_prevalence": unbiased_prev,
        "hypergeometric": {
            "method": "callaghan_muller_hansen_2020",
            "target_recall": target_recall,
            "alpha": alpha,
            "k_missed_under_h0": k_missed,
            "p_value": round(streak_p, 8),
            "recall_stopping_criterion_met": hypergeom_met,
            "window_min_p_value": round(float(win_res["p_value"]), 8),
            "best_window_size": int(win_res["best_window_size"]),
            "best_window_relevant": int(win_res["best_window_relevant"]),
            "window_stopping_criterion_met": window_met,
        },
        "safe_criteria": {
            "method": "boetje_van_de_schoot_2024",
            "min_screened_pct": {
                "threshold": min_screened_pct,
                "observed": round(screened_pct, 6),
                "met": min_screened_met,
            },
            "consecutive_irrelevant": {
                "threshold": k_stop,
                "observed": consecutive_irrelevant,
                "met": streak_met,
            },
            "model_switched": {
                "phase3_min_includes": PHASE3_MIN_INCLUDES,
                "phase3_min_finalized": PHASE3_MIN_FINALIZED,
                "active_phase": active_phase,
                "recommended_ranker": rec_ranker,
                "met": is_model_switched,
            },
            "key_papers_found": {
                "configured": key_configured,
                "total": len(key_ids_unique),
                "found": len(found_key_ids),
                "missing_source_ids": missing_key_ids,
                "met": key_met,
            },
            "criteria_met_count": sum(1 for flag in applicable_flags if flag),
            "criteria_total_applicable": len(applicable_flags),
            "all_applicable_met": safe_ready,
        },
    }


__all__ = [
    "DEFAULT_MAX_FEATURES",
    "DEFAULT_SAFE_CONSECUTIVE_PCT",
    "DEFAULT_SAFE_MIN_CONSECUTIVE_IRRELEVANT",
    "DEFAULT_SAFE_MIN_SCREENED_PCT",
    "DEFAULT_STOPPING_ALPHA",
    "DEFAULT_TARGET_RECALL",
    "KEY_PAPER_TAGS",
    "PHASE3_MIN_FINALIZED",
    "PHASE3_MIN_INCLUDES",
    "PHASE_COLD_START",
    "PHASE_EARLY_CNB",
    "PHASE_MATURE_LOGREG",
    "VALID_RANKERS",
    "BilingualTfidfVectorizer",
    "PriorityRankingResult",
    "RankedCandidate",
    "WeightedDocument",
    "build_tfidf_matrix",
    "compute_stopping_telemetry",
    "estimate_unbiased_prevalence",
    "extract_bilingual_features",
    "hypergeometric_stopping_p_value",
    "hypergeometric_window_min_p_value",
    "rank_screening_candidates",
    "score_complement_nb",
    "score_l2_logreg",
    "score_rubric_cosine",
    "select_ranker_model",
]
