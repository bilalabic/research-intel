"""Zero-Key Day-1 academic discovery providers, HTTP client, snowballing, and local import."""

from __future__ import annotations

from research_intel.discovery import arxiv, crossref, europe_pmc, openalex
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    FetchResult,
    OpenAlexTelemetry,
    ProviderRecord,
    cache_key_for_url,
    canonical_cache_url,
    get_openalex_api_key,
    make_citekey,
    make_source_id,
    provider_record_to_source_record,
)
from research_intel.discovery.orchestrator import (
    SUPPORTED_PROVIDERS,
    ZERO_KEY_PROVIDERS,
    DiscoverySearchResult,
    ImportResult,
    SnowballDirection,
    SnowballResult,
    deduplicate_provider_records,
    import_metadata,
    search_literature,
    snowball,
)

__all__ = [
    "SUPPORTED_PROVIDERS",
    "ZERO_KEY_PROVIDERS",
    "AcademicHttpClient",
    "DiscoverySearchResult",
    "FetchResult",
    "ImportResult",
    "OpenAlexTelemetry",
    "ProviderRecord",
    "SnowballDirection",
    "SnowballResult",
    "arxiv",
    "cache_key_for_url",
    "canonical_cache_url",
    "crossref",
    "deduplicate_provider_records",
    "europe_pmc",
    "get_openalex_api_key",
    "import_metadata",
    "make_citekey",
    "make_source_id",
    "openalex",
    "provider_record_to_source_record",
    "search_literature",
    "snowball",
]
