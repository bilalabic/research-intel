"""Fail-closed Knowledge Store and Phase 1 Turkish-folded BM25 search."""

from __future__ import annotations

from research_intel.knowledge.search_mem import (
    InMemorySearchIndex,
    SearchHit,
    SearchKind,
    query_evidence,
    search_workspace,
    tokenize_tr,
)
from research_intel.knowledge.store import (
    AnchorVerificationError,
    ClaimWriteResult,
    DuplicateRecordError,
    EvidenceWriteResult,
    KnowledgeStoreError,
    OrphanReferenceError,
    SourceBlockedError,
    TierTransparencyError,
    add_claim,
    add_evidence,
    get_claim,
    get_evidence,
    list_claims,
    list_evidence,
    load_claims,
    load_evidence,
    record_claim,
    record_evidence,
)

__all__ = [
    "AnchorVerificationError",
    "ClaimWriteResult",
    "DuplicateRecordError",
    "EvidenceWriteResult",
    "InMemorySearchIndex",
    "KnowledgeStoreError",
    "OrphanReferenceError",
    "SearchHit",
    "SearchKind",
    "SourceBlockedError",
    "TierTransparencyError",
    "add_claim",
    "add_evidence",
    "get_claim",
    "get_evidence",
    "list_claims",
    "list_evidence",
    "load_claims",
    "load_evidence",
    "query_evidence",
    "record_claim",
    "record_evidence",
    "search_workspace",
    "tokenize_tr",
]
