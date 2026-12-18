"""OpenAlex API client with Bearer secret hygiene, per_page=100, select, and cost telemetry.

Implements ADR-010 & ADR-012 (BUG-02 fix):
- ``OPENALEX_API_KEY`` is loaded via ``SecretStr`` and transmitted ONLY in the
  ``Authorization: Bearer <key>`` header (never in URL query parameters).
- Singleton DOI/work lookups cost $0 and work cleanly with or without a key.
- Works search uses ``per_page=100`` and ``select=...`` to minimize credit spend,
  and degrades gracefully when keyless.
"""

from __future__ import annotations

import urllib.parse
from typing import Any

from pydantic import SecretStr

from research_intel.core.text import normalize_doi
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    FetchResult,
    ProviderRecord,
    clean_doi_for_schema,
    clean_openalex_id,
    clean_pmcid,
    clean_pmid,
    get_openalex_api_key,
    split_author_name,
)
from research_intel.schemas.catalog import CslAuthor, CslType, RetractionStatus, VorStatus

OPENALEX_API_BASE = "https://api.openalex.org"

DEFAULT_SELECT_FIELDS = (
    "id,doi,title,display_name,publication_year,type,authorships,"
    "primary_location,best_oa_location,locations,abstract_inverted_index,"
    "is_retracted,ids,referenced_works,cited_by_count,biblio"
)

_OPENALEX_TYPE_MAP: dict[str, CslType] = {
    "article": "article-journal",
    "journal-article": "article-journal",
    "review": "article-journal",
    "proceedings-article": "paper-conference",
    "preprint": "article",
    "book": "book",
    "book-chapter": "chapter",
    "dissertation": "thesis",
    "report": "report",
    "dataset": "dataset",
    "standard": "standard",
}


def reconstruct_abstract(inverted_index: dict[str, list[int]] | None) -> str | None:
    """Reconstruct plain-text abstract from OpenAlex ``abstract_inverted_index``."""
    if not inverted_index or not isinstance(inverted_index, dict):
        return None
    positioned: list[tuple[int, str]] = []
    for word, positions in inverted_index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and pos >= 0:
                positioned.append((pos, str(word)))
    if not positioned:
        return None
    positioned.sort(key=lambda pair: pair[0])
    text = " ".join(word for _, word in positioned).strip()
    return text or None


def _extract_authors(item: dict[str, Any]) -> list[CslAuthor]:
    authors: list[CslAuthor] = []
    for authorship in item.get("authorships") or []:
        if not isinstance(authorship, dict):
            continue
        author_obj = authorship.get("author") or {}
        name = (
            (author_obj.get("display_name") if isinstance(author_obj, dict) else None)
            or authorship.get("raw_author_name")
        )
        if isinstance(name, str) and name.strip():
            authors.append(split_author_name(name))
    return authors


def _detect_vor_and_preprint(
    item: dict[str, Any],
    doi: str | None,
) -> tuple[bool, VorStatus, str | None, bool | None]:
    raw_type = str(item.get("type") or "").strip().lower()
    primary = item.get("primary_location") if isinstance(item.get("primary_location"), dict) else {}
    primary_source = primary.get("source") if isinstance(primary.get("source"), dict) else {}
    primary_src_type = str(primary_source.get("type") or "").strip().lower()
    primary_version = str(primary.get("version") or "").strip().lower()

    is_preprint = raw_type == "preprint" or primary_src_type == "repository" and (
        primary_version in ("submittedversion", "")
    )

    # Check locations for a published Version of Record
    published_doi: str | None = None
    has_published_journal = False
    for loc in item.get("locations") or []:
        if not isinstance(loc, dict):
            continue
        loc_version = str(loc.get("version") or "").strip().lower()
        loc_src = loc.get("source") if isinstance(loc.get("source"), dict) else {}
        loc_src_type = str(loc_src.get("type") or "").strip().lower()
        loc_doi = clean_doi_for_schema(loc.get("doi"))
        if loc_version == "publishedversion" or loc_src_type == "journal":
            has_published_journal = True
            if loc_doi and loc_doi != doi:
                published_doi = loc_doi

    if is_preprint and published_doi:
        return True, "superseded_by_vor", published_doi, False
    if is_preprint:
        return True, "preprint_only", None, False
    if has_published_journal or raw_type in ("article", "journal-article", "review"):
        return False, "vor", None, True
    if raw_type in ("book", "dissertation", "report", "dataset", "standard"):
        return False, "not_applicable", None, None
    return False, "unknown", None, None


def parse_openalex_work(item: dict[str, Any]) -> ProviderRecord | None:
    """Convert a raw OpenAlex Work JSON object into a normalized ``ProviderRecord``."""
    title = str(item.get("title") or item.get("display_name") or "").strip()
    if not title:
        return None

    ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
    doi = clean_doi_for_schema(item.get("doi") or ids.get("doi"))
    openalex_id = clean_openalex_id(item.get("id") or ids.get("openalex"))
    pmid = clean_pmid(ids.get("pmid"))
    pmcid = clean_pmcid(ids.get("pmcid"))

    primary = item.get("primary_location") if isinstance(item.get("primary_location"), dict) else {}
    primary_source = primary.get("source") if isinstance(primary.get("source"), dict) else {}
    venue = (
        str(primary_source.get("display_name")).strip()
        if primary_source.get("display_name")
        else None
    )

    best_oa = item.get("best_oa_location") if isinstance(item.get("best_oa_location"), dict) else {}
    oa_pdf_url = best_oa.get("pdf_url") or primary.get("pdf_url")
    content_license = best_oa.get("license") or primary.get("license")

    biblio = item.get("biblio") if isinstance(item.get("biblio"), dict) else {}
    first_page = biblio.get("first_page")
    last_page = biblio.get("last_page")
    page: str | None = None
    if first_page and last_page and first_page != last_page:
        page = f"{first_page}-{last_page}"
    elif first_page:
        page = str(first_page)

    raw_type = str(item.get("type") or "").strip().lower()
    csl_type: CslType = _OPENALEX_TYPE_MAP.get(raw_type, "article-journal")

    is_preprint, vor_status, vor_doi, peer_reviewed = _detect_vor_and_preprint(item, doi)

    is_retracted = bool(item.get("is_retracted", False))
    retraction_status: RetractionStatus = "retracted" if is_retracted else "clean"
    retraction_reason = "OpenAlex is_retracted=true" if is_retracted else None

    referenced_oa_ids: list[str] = []
    for ref_url in item.get("referenced_works") or []:
        rid = clean_openalex_id(str(ref_url))
        if rid and rid not in referenced_oa_ids:
            referenced_oa_ids.append(rid)

    abstract = reconstruct_abstract(item.get("abstract_inverted_index"))
    if not abstract and isinstance(item.get("abstract"), str) and item["abstract"].strip():
        abstract = item["abstract"].strip()

    year = item.get("publication_year")
    if isinstance(year, str) and year.isdigit():
        year = int(year)
    elif not isinstance(year, int):
        year = None

    return ProviderRecord(
        provider="openalex",
        title=title,
        year=year,
        authors=_extract_authors(item),
        venue=venue,
        csl_type=csl_type,
        volume=biblio.get("volume"),
        issue=biblio.get("issue"),
        page=page,
        doi=doi,
        url=item.get("id") or (f"https://doi.org/{doi}" if doi else None),
        language=item.get("language"),
        abstract=abstract,
        openalex_id=openalex_id,
        pmid=pmid,
        pmcid=pmcid,
        oa_pdf_url=oa_pdf_url,
        content_license=content_license,
        is_preprint=is_preprint,
        vor_status=vor_status,
        vor_doi=vor_doi,
        peer_reviewed=peer_reviewed,
        retraction_status=retraction_status,
        retraction_reason=retraction_reason,
        referenced_openalex_ids=referenced_oa_ids,
        cited_by_count=item.get("cited_by_count"),
    )


def _resolve_secret(api_key: SecretStr | None) -> SecretStr | None:
    return api_key if api_key is not None else get_openalex_api_key()


def lookup_doi(
    http: AcademicHttpClient,
    doi: str,
    *,
    api_key: SecretStr | None = None,
) -> tuple[ProviderRecord | None, FetchResult]:
    """Singleton OpenAlex DOI lookup ($0 credit cost; Bearer header if key present)."""
    norm = normalize_doi(doi)
    if not norm:
        return None, FetchResult(
            status_code=None,
            payload=None,
            not_found=True,
            error_message="Empty or invalid DOI",
        )
    secret = _resolve_secret(api_key)
    url = f"{OPENALEX_API_BASE}/works/doi:{urllib.parse.quote(norm, safe='/')}"
    res = http.get_json(
        url,
        params={"include_pulled": "true"},
        provider="openalex",
        cost_tier="lookup",
        bearer_secret=secret,
    )
    if not res.ok or not isinstance(res.payload, dict):
        return None, res
    return parse_openalex_work(res.payload), res


def lookup_work_id(
    http: AcademicHttpClient,
    openalex_id: str,
    *,
    api_key: SecretStr | None = None,
) -> tuple[ProviderRecord | None, FetchResult]:
    """Singleton OpenAlex Work ID lookup (e.g. ``W2100000001``, $0 credit cost)."""
    clean_id = clean_openalex_id(openalex_id)
    if not clean_id:
        return None, FetchResult(
            status_code=None,
            payload=None,
            not_found=True,
            error_message=f"Invalid OpenAlex ID: {openalex_id!r}",
        )
    secret = _resolve_secret(api_key)
    url = f"{OPENALEX_API_BASE}/works/{clean_id}"
    res = http.get_json(
        url,
        params={"include_pulled": "true"},
        provider="openalex",
        cost_tier="lookup",
        bearer_secret=secret,
    )
    if not res.ok or not isinstance(res.payload, dict):
        return None, res
    return parse_openalex_work(res.payload), res


def search_works(
    http: AcademicHttpClient,
    query: str,
    *,
    limit: int = 25,
    per_page: int = 100,
    select: str = DEFAULT_SELECT_FIELDS,
    api_key: SecretStr | None = None,
) -> tuple[list[ProviderRecord], FetchResult]:
    """Search OpenAlex works with ``per_page=100``, ``select=...``, and Bearer auth when keyed."""
    secret = _resolve_secret(api_key)
    params: dict[str, Any] = {
        "search": query,
        "per_page": max(1, min(per_page, 200)),
        "select": select,
        "include_pulled": "true",
    }
    res = http.get_json(
        f"{OPENALEX_API_BASE}/works",
        params=params,
        provider="openalex",
        cost_tier="search",
        bearer_secret=secret,
    )
    if not res.ok or not isinstance(res.payload, dict):
        return [], res
    results = res.payload.get("results") or []
    records: list[ProviderRecord] = []
    for raw in results:
        if isinstance(raw, dict):
            parsed = parse_openalex_work(raw)
            if parsed is not None:
                records.append(parsed)
    return records[:limit], res


def get_cited_by(
    http: AcademicHttpClient,
    openalex_id: str,
    *,
    limit: int = 25,
    per_page: int = 100,
    select: str = DEFAULT_SELECT_FIELDS,
    api_key: SecretStr | None = None,
) -> tuple[list[ProviderRecord], FetchResult]:
    """Fetch works citing ``openalex_id`` (forward snowballing)."""
    clean_id = clean_openalex_id(openalex_id)
    if not clean_id:
        return [], FetchResult(status_code=None, payload=None, not_found=True)
    secret = _resolve_secret(api_key)
    params: dict[str, Any] = {
        "filter": f"cites:{clean_id}",
        "per_page": max(1, min(per_page, 200)),
        "select": select,
        "include_pulled": "true",
    }
    res = http.get_json(
        f"{OPENALEX_API_BASE}/works",
        params=params,
        provider="openalex",
        cost_tier="list",
        bearer_secret=secret,
    )
    if not res.ok or not isinstance(res.payload, dict):
        return [], res
    records: list[ProviderRecord] = []
    for raw in res.payload.get("results") or []:
        if isinstance(raw, dict):
            parsed = parse_openalex_work(raw)
            if parsed is not None:
                records.append(parsed)
    return records[:limit], res


def get_works_by_ids(
    http: AcademicHttpClient,
    openalex_ids: list[str],
    *,
    limit: int = 25,
    select: str = DEFAULT_SELECT_FIELDS,
    api_key: SecretStr | None = None,
) -> tuple[list[ProviderRecord], FetchResult]:
    """Batch-fetch OpenAlex works by ID list (used for backward reference snowballing)."""
    clean_ids = [cid for rid in openalex_ids if (cid := clean_openalex_id(rid))][: min(limit, 50)]
    if not clean_ids:
        return [], FetchResult(status_code=200, payload={"results": []})
    secret = _resolve_secret(api_key)
    params: dict[str, Any] = {
        "filter": f"openalex:{'|'.join(clean_ids)}",
        "per_page": 100,
        "select": select,
        "include_pulled": "true",
    }
    res = http.get_json(
        f"{OPENALEX_API_BASE}/works",
        params=params,
        provider="openalex",
        cost_tier="list",
        bearer_secret=secret,
    )
    if not res.ok or not isinstance(res.payload, dict):
        return [], res
    records: list[ProviderRecord] = []
    for raw in res.payload.get("results") or []:
        if isinstance(raw, dict):
            parsed = parse_openalex_work(raw)
            if parsed is not None:
                records.append(parsed)
    return records[:limit], res
