"""Layer A deterministic verification: Retraction Watch, reconciliation, VoR, Tiered Evidence."""

from __future__ import annotations

from research_intel.verify.reconcile import (
    DOI_HANDLES_API,
    TITLE_MATCH_THRESHOLD,
    ReconciliationResult,
    author_matches,
    doi_resolves,
    reconcile_source,
)
from research_intel.verify.retraction import (
    RETRACTION_CACHE_FILENAME,
    RETRACTION_WATCH_ATTRIBUTION,
    RETRACTION_WATCH_CSV_URL,
    RetractionCheckResult,
    RetractionRecord,
    RetractionSyncResult,
    RetractionWatchIndex,
    check_retraction,
    default_retraction_cache_path,
    load_retraction_watch_cache,
    parse_retraction_watch_csv,
    sync_retraction_watch,
)
from research_intel.verify.service import (
    VerifyCatalogResult,
    VerifySourceResult,
    classify_evidence_tier,
    verify_catalog,
    verify_source,
)

__all__ = [
    "DOI_HANDLES_API",
    "RETRACTION_CACHE_FILENAME",
    "RETRACTION_WATCH_ATTRIBUTION",
    "RETRACTION_WATCH_CSV_URL",
    "TITLE_MATCH_THRESHOLD",
    "ReconciliationResult",
    "RetractionCheckResult",
    "RetractionRecord",
    "RetractionSyncResult",
    "RetractionWatchIndex",
    "VerifyCatalogResult",
    "VerifySourceResult",
    "author_matches",
    "check_retraction",
    "classify_evidence_tier",
    "default_retraction_cache_path",
    "doi_resolves",
    "load_retraction_watch_cache",
    "parse_retraction_watch_csv",
    "reconcile_source",
    "sync_retraction_watch",
    "verify_catalog",
    "verify_source",
]
