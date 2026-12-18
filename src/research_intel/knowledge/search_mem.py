"""Fast Phase 1 in-memory BM25 search with Turkish İ/i/I/ı folding (<5 ms for <500 sources)."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from research_intel.core.text import fold_tr
from research_intel.core.workspace import Workspace
from research_intel.knowledge.store import load_claims, load_evidence
from research_intel.schemas.catalog import SourceRecord
from research_intel.schemas.claims import ClaimRecord
from research_intel.schemas.evidence import EvidenceUnit

SearchKind = Literal["source", "evidence", "claim"]

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def tokenize_tr(text: str | None) -> list[str]:
    """Tokenize text with deterministic Turkish ``İ/i/I/ı`` ASCII folding."""
    if not text:
        return []
    folded = fold_tr(text, ascii_fold=True)
    return _TOKEN_RE.findall(folded)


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


class InMemorySearchIndex:
    """Okapi BM25 inverted index across sources, evidence units, and claims."""

    def __init__(
        self,
        *,
        sources: list[SourceRecord] | None = None,
        evidence: list[EvidenceUnit] | None = None,
        claims: list[ClaimRecord] | None = None,
        k1: float = 1.5,
        b: float = 0.75,
    ) -> None:
        self._k1 = k1
        self._b = b
        self._docs: list[_IndexedDoc] = []
        self._postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self._idf: dict[str, float] = {}
        self._avgdl: float = 1.0

        self._build(sources or [], evidence or [], claims or [])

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
    ) -> None:
        # Boost title/key terms (weight 2) relative to secondary body/abstract terms (weight 1)
        tf: Counter[str] = Counter()
        primary_tokens = tokenize_tr(primary_text)
        secondary_tokens = tokenize_tr(secondary_text)
        for tok in primary_tokens:
            tf[tok] += 2
        for tok in secondary_tokens:
            tf[tok] += 1

        doc_len = sum(tf.values())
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
            )
        )
        for term, freq in tf.items():
            self._postings[term].append((doc_idx, freq))

    def _build(
        self,
        sources: list[SourceRecord],
        evidence: list[EvidenceUnit],
        claims: list[ClaimRecord],
    ) -> None:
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
            )

        for ev in evidence:
            struct_text = " ".join(
                f"{k} {v}" for k, v in ev.structured_values.items() if v is not None
            )
            primary = f"{ev.evidence_id} {ev.source_id} {ev.kind} {ev.verbatim_quote}"
            secondary = (
                f"{ev.surrounding_context or ''} {struct_text} {ev.anchor.section_path or ''}"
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
            )

        for clm in claims:
            ev_ids = " ".join(link.evidence_id for link in clm.evidence_links)
            primary = f"{clm.claim_id} {clm.modality} {clm.statement}"
            secondary = " ".join(
                [*clm.scope_caveats, ev_ids, clm.entailment.rationale or ""]
            )
            self._add_doc(
                kind="claim",
                record_id=clm.claim_id,
                title=f"[{clm.modality}] {clm.claim_id}",
                snippet=_truncate(clm.statement),
                source_id=None,
                evidence_tier=clm.strongest_evidence_tier.value,
                primary_text=primary,
                secondary_text=secondary,
            )

        total_docs = len(self._docs)
        if total_docs > 0:
            total_len = sum(d.length for d in self._docs)
            self._avgdl = max(total_len / total_docs, 1.0)
            for term, plist in self._postings.items():
                df = len(plist)
                # Standard Lucene/BM25+ non-negative IDF
                self._idf[term] = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))

    def search(
        self,
        query: str,
        *,
        kinds: Sequence[str] | set[SearchKind] | None = None,
        limit: int = 20,
        prefix_fallback: bool = True,
        evidence_tier: str | None = None,
    ) -> list[SearchHit]:
        """Score and rank matching documents using Turkish-folded BM25."""
        query_terms = list(dict.fromkeys(tokenize_tr(query)))
        if not query_terms or not self._docs or limit <= 0:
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

        for qterm in query_terms:
            exact_postings = self._postings.get(qterm)
            if exact_postings:
                idf = self._idf[qterm]
                for doc_idx, tf in exact_postings:
                    doc = self._docs[doc_idx]
                    if kinds_filter is not None and doc.kind not in kinds_filter:
                        continue
                    if tier_filter is not None and doc.evidence_tier != tier_filter:
                        continue
                    denom = tf + k1 * (1.0 - b + b * (doc.length / avgdl))
                    scores[doc_idx] += idf * (tf * (k1 + 1.0) / denom)
                    matched_map[doc_idx].add(qterm)

            # Support Turkish agglutinative suffixes (e.g. "calisma" -> "calismasi")
            if prefix_fallback and len(qterm) >= 4:
                for vocab_term, plist in self._postings.items():
                    if vocab_term == qterm or not vocab_term.startswith(qterm):
                        continue
                    idf = self._idf[vocab_term] * 0.65
                    for doc_idx, tf in plist:
                        doc = self._docs[doc_idx]
                        if kinds_filter is not None and doc.kind not in kinds_filter:
                            continue
                        if tier_filter is not None and doc.evidence_tier != tier_filter:
                            continue
                        denom = tf + k1 * (1.0 - b + b * (doc.length / avgdl))
                        scores[doc_idx] += idf * (tf * (k1 + 1.0) / denom)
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
) -> list[SearchHit]:
    """Run a unified Turkish-folded BM25 search across a workspace."""
    index = InMemorySearchIndex.from_workspace(ws)
    return index.search(query, kinds=kinds, limit=limit, evidence_tier=evidence_tier)


def query_evidence(
    ws: Workspace,
    query: str,
    *,
    limit: int = 20,
    evidence_tier: str | None = None,
) -> list[SearchHit]:
    """Run a Turkish-folded BM25 search restricted to ``knowledge/evidence.jsonl``."""
    index = InMemorySearchIndex(evidence=load_evidence(ws))
    return index.search(query, kinds={"evidence"}, limit=limit, evidence_tier=evidence_tier)
