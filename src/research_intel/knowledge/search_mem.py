"""Fast Phase 1 in-memory BM25 search with Turkish İ/i/I/ı folding (<5 ms for <500 sources)."""

from __future__ import annotations

import bisect
import functools
import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from research_intel.core.text import fold_tr, stem_tr_en
from research_intel.core.workspace import Workspace
from research_intel.knowledge.store import load_claims, load_evidence
from research_intel.schemas.catalog import SourceRecord
from research_intel.schemas.claims import ClaimRecord
from research_intel.schemas.evidence import EvidenceUnit

SearchKind = Literal["source", "evidence", "claim"]

EXCLUDED_SOURCE_TIERS: tuple[str, ...] = ("UNVERIFIED_BLOCKED", "RETRACTED_BLOCKED")
EXCLUDED_LIFECYCLE_STATUSES: tuple[str, ...] = (
    "screened_out",
    "blocked_unverified",
    "blocked_retracted",
    "excluded_pre_screening",
)
_EXCLUDED_SOURCE_TIERS_SET: frozenset[str] = frozenset(EXCLUDED_SOURCE_TIERS)
_EXCLUDED_LIFECYCLE_SET: frozenset[str] = frozenset(EXCLUDED_LIFECYCLE_STATUSES)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_UNICODE_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_TR_PASSIVE_VERBAL_NOUN_MAP: tuple[tuple[str, str], ...] = (
    ("ilme", "me"),
    ("ilma", "ma"),
    ("ulme", "me"),
    ("ulma", "ma"),
)


def tokenize_tr(text: str | None) -> list[str]:
    """Tokenize text with deterministic Turkish ``İ/i/I/ı`` ASCII folding."""
    if not text:
        return []
    folded = fold_tr(text, ascii_fold=True)
    return _TOKEN_RE.findall(folded)


@functools.lru_cache(maxsize=8192)
def stem_search_token(raw_token: str) -> str:
    """Stem one raw Unicode or ASCII token for bilingual TR/EN retrieval.

    Wraps ``stem_tr_en`` and additionally normalizes Turkish passive verbal-noun
    chains (``-ilme/-ilma/-ulme/-ulma`` -> ``-me/-ma``, e.g. ``geliştirilmesi`` ->
    ``gelistirme``, ``değerlendirilmesi`` -> ``degerlendirme``) with zero English FP.
    """
    stem = stem_tr_en(raw_token)
    if len(stem) >= 8 and stem.isalpha():
        for suf, rep in _TR_PASSIVE_VERBAL_NOUN_MAP:
            if stem.endswith(suf) and len(stem) - len(suf) >= 4:
                return stem[: -len(suf)] + rep
    return stem


def extract_query_term_pairs(query: str | None) -> list[tuple[str, str]]:
    """Extract deduplicated ``(folded_term, stemmed_term)`` pairs preserving Turkish chars."""
    if not query:
        return []
    seen: set[str] = set()
    pairs: list[tuple[str, str]] = []
    for raw_tok in _UNICODE_TOKEN_RE.findall(query):
        folded_parts = tokenize_tr(raw_tok)
        if not folded_parts:
            continue
        if len(folded_parts) == 1:
            ft = folded_parts[0]
            if ft not in seen:
                seen.add(ft)
                st_parts = tokenize_tr(stem_search_token(raw_tok))
                st = st_parts[0] if st_parts else ft
                pairs.append((ft, st))
        else:
            for ft in folded_parts:
                if ft not in seen:
                    seen.add(ft)
                    st_parts = tokenize_tr(stem_search_token(ft))
                    st = st_parts[0] if st_parts else ft
                    pairs.append((ft, st))
    return pairs


def stem_text_tokens(text: str | None) -> list[str]:
    """Extract stemmed ASCII-folded tokens from Unicode text preserving TR morphology."""
    if not text:
        return []
    stems: list[str] = []
    for raw_tok in _UNICODE_TOKEN_RE.findall(text):
        st = stem_search_token(raw_tok)
        if not st:
            continue
        for sub in _TOKEN_RE.findall(st):
            stems.append(sub)
    return stems


class SearchHit(BaseModel):
    """Ranked search match returned by ``InMemorySearchIndex``."""

    model_config = ConfigDict(extra="forbid")

    kind: SearchKind
    record_id: str
    score: float
    title: str
    snippet: str
    source_id: str | None = None
    evidence_tier: str | None = None
    matched_terms: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class _IndexedDoc:
    doc_idx: int
    kind: SearchKind
    record_id: str
    title: str
    snippet: str
    source_id: str | None
    evidence_tier: str | None
    length: int
    is_excluded: bool = False


def _truncate(text: str, max_len: int = 220) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


def _format_authors(src: SourceRecord) -> str:
    if not src.csl.author:
        return ""
    names: list[str] = []
    for author in src.csl.author:
        if author.literal:
            names.append(author.literal)
        else:
            parts = [p for p in (author.family, author.given) if p]
            if parts:
                names.append(" ".join(parts))
    return ", ".join(names)


def _source_is_excluded(src: SourceRecord) -> bool:
    return (
        src.evidence_tier.value in _EXCLUDED_SOURCE_TIERS_SET
        or src.lifecycle_status in _EXCLUDED_LIFECYCLE_SET
    )


class InMemorySearchIndex:
    """Okapi BM25 inverted index across sources, evidence units, and claims."""

    def __init__(
        self,
        *,
        sources: list[SourceRecord] | None = None,
        evidence: list[EvidenceUnit] | None = None,
        claims: list[ClaimRecord] | None = None,
        excluded_source_ids: Iterable[str] | None = None,
        k1: float = 1.5,
        b: float = 0.75,
    ) -> None:
        self._k1 = k1
        self._b = b
        self._docs: list[_IndexedDoc] = []
        self._postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self._stem_postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self._sorted_vocab: list[str] = []
        self._idf: dict[str, float] = {}
        self._stem_idf: dict[str, float] = {}
        self._avgdl: float = 1.0

        self._build(
            sources or [],
            evidence or [],
            claims or [],
            set(excluded_source_ids) if excluded_source_ids is not None else set(),
        )

    @classmethod
    def from_workspace(cls, ws: Workspace) -> InMemorySearchIndex:
        """Build an in-memory index directly from a workspace's canonical stores."""
        catalog = ws.load_catalog()
        evidence = load_evidence(ws)
        claims = load_claims(ws)
        return cls(sources=catalog.sources, evidence=evidence, claims=claims)

    @property
    def document_count(self) -> int:
        return len(self._docs)

    def _add_doc(
        self,
        *,
        kind: SearchKind,
        record_id: str,
        title: str,
        snippet: str,
        source_id: str | None,
        evidence_tier: str | None,
        primary_text: str,
        secondary_text: str = "",
        is_excluded: bool = False,
    ) -> None:
        # Boost title/key terms (weight 2) relative to secondary body/abstract terms (weight 1),
        # while keeping doc_len equal to the true unweighted token count (BM25F accounting).
        tf: Counter[str] = Counter()
        primary_tokens = tokenize_tr(primary_text)
        secondary_tokens = tokenize_tr(secondary_text)
        for tok in primary_tokens:
            tf[tok] += 2
        for tok in secondary_tokens:
            tf[tok] += 1

        stem_tf: Counter[str] = Counter()
        for tok in stem_text_tokens(primary_text):
            stem_tf[tok] += 2
        for tok in stem_text_tokens(secondary_text):
            stem_tf[tok] += 1

        doc_len = len(primary_tokens) + len(secondary_tokens)
        doc_idx = len(self._docs)
        self._docs.append(
            _IndexedDoc(
                doc_idx=doc_idx,
                kind=kind,
                record_id=record_id,
                title=title,
                snippet=snippet,
                source_id=source_id,
                evidence_tier=evidence_tier,
                length=doc_len,
                is_excluded=is_excluded,
            )
        )
        for term, freq in tf.items():
            self._postings[term].append((doc_idx, freq))
        for sterm, sfreq in stem_tf.items():
            self._stem_postings[sterm].append((doc_idx, sfreq))

    def _build(
        self,
        sources: list[SourceRecord],
        evidence: list[EvidenceUnit],
        claims: list[ClaimRecord],
        pre_excluded_source_ids: set[str],
    ) -> None:
        excluded_source_ids = set(pre_excluded_source_ids)
        for src in sources:
            if _source_is_excluded(src):
                excluded_source_ids.add(src.source_id)

        for src in sources:
            authors = _format_authors(src)
            year = ""
            if src.csl.issued and src.csl.issued.date_parts and src.csl.issued.date_parts[0]:
                year = str(src.csl.issued.date_parts[0][0])
            primary = " ".join(
                p
                for p in (
                    src.source_id,
                    src.citekey,
                    src.csl.title,
                    authors,
                    year,
                    src.identifiers.doi or src.csl.DOI or "",
                    " ".join(src.tags),
                )
                if p
            )
            secondary = " ".join(
                p
                for p in (
                    src.csl.container_title or "",
                    src.csl.abstract or "",
                )
                if p
            )
            snippet_src = src.csl.abstract or f"{authors} ({year}) {src.csl.container_title or ''}"
            self._add_doc(
                kind="source",
                record_id=src.source_id,
                title=src.csl.title,
                snippet=_truncate(snippet_src),
                source_id=src.source_id,
                evidence_tier=src.evidence_tier.value,
                primary_text=primary,
                secondary_text=secondary,
                is_excluded=src.source_id in excluded_source_ids,
            )

        for ev in evidence:
            struct_text = " ".join(
                f"{k} {v}" for k, v in ev.structured_values.items() if v is not None
            )
            primary = f"{ev.evidence_id} {ev.source_id} {ev.kind} {ev.verbatim_quote}"
            secondary = (
                f"{ev.surrounding_context or ''} {struct_text} {ev.anchor.section_path or ''}"
            )
            ev_excluded = (
                ev.evidence_tier.value in _EXCLUDED_SOURCE_TIERS_SET
                or ev.source_id in excluded_source_ids
            )
            self._add_doc(
                kind="evidence",
                record_id=ev.evidence_id,
                title=f"[{ev.kind}] {ev.source_id}",
                snippet=_truncate(ev.verbatim_quote),
                source_id=ev.source_id,
                evidence_tier=ev.evidence_tier.value,
                primary_text=primary,
                secondary_text=secondary,
                is_excluded=ev_excluded,
            )

        for clm in claims:
            ev_ids = " ".join(link.evidence_id for link in clm.evidence_links)
            primary = f"{clm.claim_id} {clm.modality} {clm.statement}"
            secondary = " ".join(
                [*clm.scope_caveats, ev_ids, clm.entailment.rationale or ""]
            )
            clm_excluded = clm.strongest_evidence_tier.value in _EXCLUDED_SOURCE_TIERS_SET
            self._add_doc(
                kind="claim",
                record_id=clm.claim_id,
                title=f"[{clm.modality}] {clm.claim_id}",
                snippet=_truncate(clm.statement),
                source_id=None,
                evidence_tier=clm.strongest_evidence_tier.value,
                primary_text=primary,
                secondary_text=secondary,
                is_excluded=clm_excluded,
            )

        total_docs = len(self._docs)
        self._sorted_vocab = sorted(self._postings.keys())
        if total_docs > 0:
            total_len = sum(d.length for d in self._docs)
            self._avgdl = max(total_len / total_docs, 1.0)
            for term, plist in self._postings.items():
                df = len(plist)
                # Standard Lucene/BM25+ non-negative IDF
                self._idf[term] = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
            for sterm, splist in self._stem_postings.items():
                sdf = len(splist)
                self._stem_idf[sterm] = math.log(1.0 + (total_docs - sdf + 0.5) / (sdf + 0.5))

    def search(
        self,
        query: str,
        *,
        kinds: Sequence[str] | set[SearchKind] | None = None,
        limit: int = 20,
        prefix_fallback: bool = True,
        evidence_tier: str | None = None,
        include_excluded: bool = False,
    ) -> list[SearchHit]:
        """Score and rank matching documents using Turkish-folded + stemmed BM25.

        By default (``include_excluded=False``), ``RETRACTED_BLOCKED``,
        ``UNVERIFIED_BLOCKED``, and ``screened_out`` sources (plus evidence linked
        to them) are excluded, matching ``sqlite_fts.query_fts`` fail-closed semantics.
        """
        query_pairs = extract_query_term_pairs(query)
        if not query_pairs or not self._docs or limit <= 0:
            return []

        kinds_filter = set(kinds) if kinds is not None else None
        tier_filter = (
            getattr(evidence_tier, "value", evidence_tier)
            if evidence_tier is not None
            else None
        )
        if isinstance(tier_filter, str):
            tier_filter = tier_filter.strip() or None

        scores: dict[int, float] = defaultdict(float)
        matched_map: dict[int, set[str]] = defaultdict(set)
        k1 = self._k1
        b = self._b
        avgdl = self._avgdl
        sorted_vocab = self._sorted_vocab
        vocab_len = len(sorted_vocab)

        for qterm, qstem in query_pairs:
            # Take best contribution per (query_term, doc) so multiple morphological variants
            # of one query word never double-count inside the same document.
            term_best: dict[int, float] = {}

            exact_postings = self._postings.get(qterm)
            if exact_postings:
                idf = self._idf[qterm]
                for doc_idx, tf in exact_postings:
                    doc = self._docs[doc_idx]
                    if not include_excluded and doc.is_excluded:
                        continue
                    if kinds_filter is not None and doc.kind not in kinds_filter:
                        continue
                    if tier_filter is not None and doc.evidence_tier != tier_filter:
                        continue
                    denom = tf + k1 * (1.0 - b + b * (doc.length / avgdl))
                    contrib = idf * (tf * (k1 + 1.0) / denom)
                    if contrib > term_best.get(doc_idx, 0.0):
                        term_best[doc_idx] = contrib

            # Support Turkish agglutinative suffixes via O(log |V|) bisect prefix range
            if prefix_fallback and len(qterm) >= 4:
                pos = bisect.bisect_left(sorted_vocab, qterm)
                while pos < vocab_len:
                    vocab_term = sorted_vocab[pos]
                    if not vocab_term.startswith(qterm):
                        break
                    pos += 1
                    if vocab_term == qterm:
                        continue
                    idf = self._idf[vocab_term] * 0.65
                    for doc_idx, tf in self._postings[vocab_term]:
                        doc = self._docs[doc_idx]
                        if not include_excluded and doc.is_excluded:
                            continue
                        if kinds_filter is not None and doc.kind not in kinds_filter:
                            continue
                        if tier_filter is not None and doc.evidence_tier != tier_filter:
                            continue
                        denom = tf + k1 * (1.0 - b + b * (doc.length / avgdl))
                        contrib = idf * (tf * (k1 + 1.0) / denom)
                        if contrib > term_best.get(doc_idx, 0.0):
                            term_best[doc_idx] = contrib

            # Bilingual TR/EN stemmed match (exact & prefix outrank stem-only hits)
            if len(qstem) >= 3:
                stem_postings = self._stem_postings.get(qstem)
                if stem_postings:
                    sidf = self._stem_idf[qstem] * 0.55
                    for doc_idx, tf in stem_postings:
                        doc = self._docs[doc_idx]
                        if not include_excluded and doc.is_excluded:
                            continue
                        if kinds_filter is not None and doc.kind not in kinds_filter:
                            continue
                        if tier_filter is not None and doc.evidence_tier != tier_filter:
                            continue
                        denom = tf + k1 * (1.0 - b + b * (doc.length / avgdl))
                        contrib = sidf * (tf * (k1 + 1.0) / denom)
                        if contrib > term_best.get(doc_idx, 0.0):
                            term_best[doc_idx] = contrib

            for doc_idx, best_contrib in term_best.items():
                scores[doc_idx] += best_contrib
                matched_map[doc_idx].add(qterm)

        ranked = sorted(
            scores.items(),
            key=lambda kv: (-kv[1], self._docs[kv[0]].record_id),
        )[:limit]

        hits: list[SearchHit] = []
        for doc_idx, score in ranked:
            doc = self._docs[doc_idx]
            hits.append(
                SearchHit(
                    kind=doc.kind,
                    record_id=doc.record_id,
                    score=round(score, 6),
                    title=doc.title,
                    snippet=doc.snippet,
                    source_id=doc.source_id,
                    evidence_tier=doc.evidence_tier,
                    matched_terms=sorted(matched_map[doc_idx]),
                )
            )
        return hits


def search_workspace(
    ws: Workspace,
    query: str,
    *,
    kinds: Sequence[str] | set[SearchKind] | None = None,
    limit: int = 20,
    evidence_tier: str | None = None,
    include_excluded: bool = False,
) -> list[SearchHit]:
    """Run a unified Turkish-folded BM25 search across a workspace."""
    index = InMemorySearchIndex.from_workspace(ws)
    return index.search(
        query,
        kinds=kinds,
        limit=limit,
        evidence_tier=evidence_tier,
        include_excluded=include_excluded,
    )


def query_evidence(
    ws: Workspace,
    query: str,
    *,
    limit: int = 20,
    evidence_tier: str | None = None,
    include_excluded: bool = False,
) -> list[SearchHit]:
    """Run a Turkish-folded BM25 search restricted to ``knowledge/evidence.jsonl``."""
    excluded_source_ids = {
        src.source_id for src in ws.load_catalog().sources if _source_is_excluded(src)
    }
    index = InMemorySearchIndex(
        evidence=load_evidence(ws),
        excluded_source_ids=excluded_source_ids,
    )
    return index.search(
        query,
        kinds={"evidence"},
        limit=limit,
        evidence_tier=evidence_tier,
        include_excluded=include_excluded,
    )
