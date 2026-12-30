"""OpenAlex API client with Bearer secret hygiene, per_page=100, select, and cost telemetry.

Implements ADR-010 & ADR-012 (BUG-02 fix):
- ``OPENALEX_API_KEY`` is loaded via ``SecretStr`` and transmitted ONLY in the
  ``Authorization: Bearer <key>`` header (never in URL query parameters).
- Singleton DOI/work lookups cost $0 and work cleanly with or without a key.
- Works search uses ``per_page=100`` and ``select=...`` to minimize credit spend,
  and degrades gracefully when keyless.
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Any

from pydantic import SecretStr

from research_intel.discovery.http_client import (
    OPENALEX_COST_PER_REQUEST,
    AcademicHttpClient,
    FetchResult,
    ProviderRecord,
    clean_doi_for_schema,
    clean_openalex_id,
    clean_pmcid,
    clean_pmid,
    get_openalex_api_key,
    normalize_doi_strict,
    split_author_name,
)
from research_intel.ingest.grobid_adapter import parse_grobid_tei_bytes
from research_intel.ingest.models import CanonicalDocument
from research_intel.schemas.catalog import CslAuthor, CslType, RetractionStatus, VorStatus

OPENALEX_API_BASE = "https://api.openalex.org"
OPENALEX_CONTENT_BASE = "https://content.openalex.org"
OPENALEX_FREE_DAILY_BUDGET_USD: float = 1.0
OPENALEX_MAX_QUERY_BYTES: int = 8192

DEFAULT_SELECT_FIELDS = (
    "id,doi,title,display_name,publication_year,type,authorships,"
    "primary_location,best_oa_location,locations,abstract_inverted_index,"
    "is_retracted,ids,referenced_works,cited_by_count,biblio,has_content"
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

_ARXIV_URL_RE = re.compile(
    r"arxiv\.org/(?:abs|pdf)/"
    r"([0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?|[a-z-]+/[0-9]{7}(?:v[0-9]+)?)",
    re.IGNORECASE,
)
_ARXIV_DOI_RE = re.compile(r"^10\.48550/arxiv\.(.+)$", re.IGNORECASE)
_DOI_IN_URL_RE = re.compile(
    r"https?://(?:(?:dx|www)\.)?doi\.org/(10\.[0-9]{4,9}/[^\s\"'<>?#]+)",
    re.IGNORECASE,
)
_PREPRINT_DOI_PREFIXES: tuple[str, ...] = (
    "10.48550/arxiv.",
    "10.1101/",
    "10.21203/",
    "10.31219/",
    "10.31234/",
    "10.2139/ssrn.",
    "10.20944/preprints",
    "10.26434/chemrxiv",
    "10.31222/osf.io/",
)
_PREPRINT_VENUE_MARKERS: tuple[str, ...] = (
    "arxiv",
    "biorxiv",
    "medrxiv",
    "chemrxiv",
    "psyarxiv",
    "socarxiv",
    "osf preprints",
    "ssrn",
    "research square",
    "preprints.org",
)


def _extract_arxiv_from_text(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    m_url = _ARXIV_URL_RE.search(s)
    if m_url:
        return m_url.group(1)
    norm_d = clean_doi_for_schema(s)
    if norm_d:
        m_doi = _ARXIV_DOI_RE.match(norm_d)
        if m_doi:
            return m_doi.group(1)
    if s.lower().startswith("arxiv:"):
        return s[6:].strip() or None
    return None


def _extract_doi_from_location(loc: dict[str, Any]) -> str | None:
    direct = clean_doi_for_schema(loc.get("doi"))
    if direct:
        return direct
    for url_key in ("landing_page_url", "pdf_url"):
        u = loc.get(url_key)
        if isinstance(u, str) and u.strip():
            m = _DOI_IN_URL_RE.search(u)
            if m:
                parsed = clean_doi_for_schema(m.group(1))
                if parsed:
                    return parsed
    return None


def _is_preprint_doi(doi: str | None) -> bool:
    if not doi:
        return False
    low = doi.lower()
    return any(low.startswith(pref) for pref in _PREPRINT_DOI_PREFIXES)


def _is_preprint_venue(name: str | None) -> bool:
    if not name:
        return False
    low = name.strip().lower()
    return any(marker in low for marker in _PREPRINT_VENUE_MARKERS)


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


_ORCID_RE = re.compile(
    r"^(?:https?://(?:www\.)?orcid\.org/)?([0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9Xx])/?$",
    re.IGNORECASE,
)
_ROR_RE = re.compile(
    r"^(?:https?://(?:www\.)?ror\.org/)?(0[0-9a-z]{6}[0-9]{2})/?$",
    re.IGNORECASE,
)


def normalize_orcid(raw: Any) -> str | None:
    """Normalize an ORCID identifier or URL to canonical ``https://orcid.org/XXXX-XXXX-XXXX-XXXX``."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    match = _ORCID_RE.match(cleaned)
    if not match:
        return None
    return f"https://orcid.org/{match.group(1).upper()}"


def normalize_ror(raw: Any) -> str | None:
    """Normalize a ROR identifier or URL to canonical ``https://ror.org/0xxxxxxxx``."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    match = _ROR_RE.match(cleaned)
    if not match:
        return None
    return f"https://ror.org/{match.group(1).lower()}"


def _extract_authors(item: dict[str, Any]) -> list[CslAuthor]:
    authors: list[CslAuthor] = []
    for authorship in item.get("authorships") or []:
        if not isinstance(authorship, dict):
            continue
        raw_author = authorship.get("author")
        author_obj: dict[str, Any] = raw_author if isinstance(raw_author, dict) else {}
        name = author_obj.get("display_name") or authorship.get("raw_author_name")
        if not (isinstance(name, str) and name.strip()):
            continue
        base = split_author_name(name)
        extras: dict[str, Any] = {}

        orcid = normalize_orcid(author_obj.get("orcid"))
        if orcid is not None:
            extras["orcid"] = orcid

        rors: list[str] = []
        raw_insts = authorship.get("institutions")
        if isinstance(raw_insts, list):
            for inst in raw_insts:
                if not isinstance(inst, dict):
                    continue
                ror = normalize_ror(inst.get("ror"))
                if ror is not None and ror not in rors:
                    rors.append(ror)
        if rors:
            extras["ror"] = rors[0]
            extras["rors"] = rors

        if extras:
            authors.append(CslAuthor.model_validate({**base.model_dump(mode="python"), **extras}))
        else:
            authors.append(base)
    return authors


def _detect_vor_and_preprint(
    item: dict[str, Any],
    doi: str | None,
) -> tuple[bool, VorStatus, str | None, bool | None, str | None, list[str]]:
    raw_type = str(item.get("type") or "").strip().lower()
    raw_primary = item.get("primary_location")
    primary: dict[str, Any] = raw_primary if isinstance(raw_primary, dict) else {}
    raw_primary_source = primary.get("source")
    primary_source: dict[str, Any] = (
        raw_primary_source if isinstance(raw_primary_source, dict) else {}
    )
    primary_src_type = str(primary_source.get("type") or "").strip().lower()
    primary_src_name = str(primary_source.get("display_name") or "").strip()
    primary_version = str(primary.get("version") or "").strip().lower()

    raw_ids = item.get("ids")
    ids: dict[str, Any] = raw_ids if isinstance(raw_ids, dict) else {}
    arxiv_id: str | None = _extract_arxiv_from_text(ids.get("arxiv")) or _extract_arxiv_from_text(
        doi
    )
    preprint_dois: list[str] = []

    all_locations: list[dict[str, Any]] = []
    for key in ("primary_location", "best_oa_location"):
        cand = item.get(key)
        if isinstance(cand, dict):
            all_locations.append(cand)
    raw_locs = item.get("locations")
    if isinstance(raw_locs, list):
        all_locations.extend(loc for loc in raw_locs if isinstance(loc, dict))

    # Check locations for arXiv IDs, preprint DOIs, and published Version of Record
    published_doi: str | None = None
    has_published_journal = False
    for loc in all_locations:
        loc_version = str(loc.get("version") or "").strip().lower()
        raw_loc_src = loc.get("source")
        loc_src: dict[str, Any] = raw_loc_src if isinstance(raw_loc_src, dict) else {}
        loc_src_type = str(loc_src.get("type") or "").strip().lower()
        loc_src_name = str(loc_src.get("display_name") or "").strip()
        loc_doi = _extract_doi_from_location(loc)

        for url_key in ("landing_page_url", "pdf_url"):
            if arxiv_id is None:
                arxiv_id = _extract_arxiv_from_text(loc.get(url_key))
        if arxiv_id is None and loc_doi:
            arxiv_id = _extract_arxiv_from_text(loc_doi)

        loc_is_preprint = (
            loc_src_type == "repository"
            or _is_preprint_venue(loc_src_name)
            or _is_preprint_doi(loc_doi)
            or loc_version == "submittedversion"
        )
        if loc_is_preprint and loc_doi and loc_doi != doi and loc_doi not in preprint_dois:
            preprint_dois.append(loc_doi)

        if (
            not loc_is_preprint
            and (loc_version == "publishedversion" or loc_src_type == "journal")
        ):
            has_published_journal = True
            if loc_doi and loc_doi != doi and not _is_preprint_doi(loc_doi):
                published_doi = loc_doi

    if arxiv_id:
        arx_base = re.sub(r"v[0-9]+$", "", arxiv_id, flags=re.IGNORECASE)
        arx_doi = f"10.48550/arxiv.{arx_base.lower()}"
        if arx_doi != doi and arx_doi not in preprint_dois:
            preprint_dois.append(arx_doi)

    primary_is_preprint_repo = (
        primary_src_type == "repository"
        or _is_preprint_venue(primary_src_name)
        or _is_preprint_doi(doi)
    )
    is_preprint = (
        raw_type == "preprint"
        or (primary_is_preprint_repo and not has_published_journal)
        or (
            primary_src_type == "repository"
            and primary_version in ("submittedversion", "")
        )
    )

    if is_preprint and published_doi:
        return True, "superseded_by_vor", published_doi, False, arxiv_id, preprint_dois
    if is_preprint:
        return True, "preprint_only", None, False, arxiv_id, preprint_dois
    if has_published_journal or (
        raw_type in ("article", "journal-article", "review") and not primary_is_preprint_repo
    ):
        return False, "vor", None, True, arxiv_id, preprint_dois
    if raw_type in ("book", "dissertation", "report", "dataset", "standard"):
        return False, "not_applicable", None, None, arxiv_id, preprint_dois
    return False, "unknown", None, None, arxiv_id, preprint_dois


def parse_openalex_work(item: dict[str, Any]) -> ProviderRecord | None:
    """Convert a raw OpenAlex Work JSON object into a normalized ``ProviderRecord``."""
    title = str(item.get("title") or item.get("display_name") or "").strip()
    if not title:
        return None

    raw_ids = item.get("ids")
    ids: dict[str, Any] = raw_ids if isinstance(raw_ids, dict) else {}
    doi = clean_doi_for_schema(item.get("doi") or ids.get("doi"))
    openalex_id = clean_openalex_id(item.get("id") or ids.get("openalex"))
    pmid = clean_pmid(ids.get("pmid"))
    pmcid = clean_pmcid(ids.get("pmcid"))

    raw_primary = item.get("primary_location")
    primary: dict[str, Any] = raw_primary if isinstance(raw_primary, dict) else {}
    raw_primary_source = primary.get("source")
    primary_source: dict[str, Any] = (
        raw_primary_source if isinstance(raw_primary_source, dict) else {}
    )
    venue = (
        str(primary_source.get("display_name")).strip()
        if primary_source.get("display_name")
        else None
    )

    raw_best_oa = item.get("best_oa_location")
    best_oa: dict[str, Any] = raw_best_oa if isinstance(raw_best_oa, dict) else {}
    oa_pdf_url = best_oa.get("pdf_url") or primary.get("pdf_url")
    content_license = best_oa.get("license") or primary.get("license")
    raw_landing = primary.get("landing_page_url") or best_oa.get("landing_page_url")
    landing_page_url = (
        str(raw_landing).strip() if isinstance(raw_landing, str) and raw_landing.strip() else None
    )

    raw_has_content = item.get("has_content")
    has_grobid_xml = bool(
        isinstance(raw_has_content, dict) and raw_has_content.get("grobid_xml")
    )
    grobid_xml_url = openalex_grobid_xml_url(item) if has_grobid_xml else None

    raw_biblio = item.get("biblio")
    biblio: dict[str, Any] = raw_biblio if isinstance(raw_biblio, dict) else {}
    first_page = biblio.get("first_page")
    last_page = biblio.get("last_page")
    page: str | None = None
    if first_page and last_page and first_page != last_page:
        page = f"{first_page}-{last_page}"
    elif first_page:
        page = str(first_page)

    raw_type = str(item.get("type") or "").strip().lower()
    csl_type: CslType = _OPENALEX_TYPE_MAP.get(raw_type, "article-journal")

    (
        is_preprint,
        vor_status,
        vor_doi,
        peer_reviewed,
        arxiv_id,
        preprint_dois,
    ) = _detect_vor_and_preprint(item, doi)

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
        arxiv_id=arxiv_id,
        oa_pdf_url=oa_pdf_url,
        content_license=content_license,
        has_grobid_xml=has_grobid_xml,
        grobid_xml_url=grobid_xml_url,
        landing_page_url=landing_page_url,
        is_preprint=is_preprint,
        vor_status=vor_status,
        vor_doi=vor_doi,
        preprint_dois=preprint_dois,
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
    use_cache: bool | None = None,
) -> tuple[ProviderRecord | None, FetchResult]:
    """Singleton OpenAlex DOI lookup ($0 credit cost; Bearer header if key present)."""
    norm = normalize_doi_strict(doi)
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
        use_cache=use_cache,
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
    use_cache: bool | None = None,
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
        use_cache=use_cache,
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
    use_cache: bool | None = None,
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
        use_cache=use_cache,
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
    use_cache: bool | None = None,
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
        use_cache=use_cache,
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
    use_cache: bool | None = None,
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
        use_cache=use_cache,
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


def estimate_openalex_query_cost(
    query: str,
    *,
    per_page: int = 25,
    max_pages: int = 1,
    content_downloads: int = 0,
    use_search: bool | None = None,
    filter_only: bool = False,
) -> dict[str, Any]:
    """Offline dry-run cost estimator for OpenAlex 2026 usage-based credit pricing.

    Performs ZERO network calls. Computes estimated USD spend using OpenAlex 2026 rates:
    - singleton ``lookup``: ``$0.00``
    - filtered ``list``: ``$0.0001`` / page
    - full-text ``search``: ``$0.001`` / page
    - hosted content downloads (PDF / GROBID TEI-XML): ``$0.01`` / work
    """
    cleaned_query = (query or "").strip()
    query_bytes = len(cleaned_query.encode("utf-8"))
    eff_per_page = max(1, min(int(per_page), 200))
    eff_max_pages = max(0, int(max_pages))
    eff_downloads = max(0, int(content_downloads))

    if use_search is False or (use_search is None and (filter_only or not cleaned_query)):
        cost_tier = "list"
    else:
        cost_tier = "search"

    per_page_cost = OPENALEX_COST_PER_REQUEST.get(cost_tier, 0.001)
    content_unit_cost = OPENALEX_COST_PER_REQUEST.get("grobid_xml", 0.01)
    query_cost_usd = round(eff_max_pages * per_page_cost, 6)
    content_cost_usd = round(eff_downloads * content_unit_cost, 6)
    total_cost_usd = round(query_cost_usd + content_cost_usd, 6)
    budget_fraction = round(total_cost_usd / OPENALEX_FREE_DAILY_BUDGET_USD, 6)
    within_budget = total_cost_usd <= OPENALEX_FREE_DAILY_BUDGET_USD

    warnings: list[str] = []
    if query_bytes > OPENALEX_MAX_QUERY_BYTES:
        warnings.append(
            f"Query size ({query_bytes} bytes) exceeds OpenAlex 2026 8 KB limit "
            f"({OPENALEX_MAX_QUERY_BYTES} bytes)."
        )
    if eff_per_page < 100 and eff_max_pages > 1:
        warnings.append(
            f"per_page={eff_per_page} across {eff_max_pages} pages incurs extra page requests; "
            "use per_page=100 or 200 to minimize OpenAlex credit usage."
        )
    if not within_budget:
        warnings.append(
            f"Estimated spend (${total_cost_usd:.4f}) exceeds OpenAlex free daily budget "
            f"(${OPENALEX_FREE_DAILY_BUDGET_USD:.2f}/day)."
        )

    return {
        "query": cleaned_query,
        "query_bytes": query_bytes,
        "cost_tier": cost_tier,
        "per_page": eff_per_page,
        "max_pages": eff_max_pages,
        "max_results_estimate": eff_per_page * eff_max_pages,
        "content_downloads": eff_downloads,
        "api_requests_est": eff_max_pages,
        "query_cost_usd": query_cost_usd,
        "content_cost_usd": content_cost_usd,
        "total_cost_usd": total_cost_usd,
        "daily_free_budget_usd": OPENALEX_FREE_DAILY_BUDGET_USD,
        "budget_fraction": budget_fraction,
        "within_free_daily_budget": within_budget,
        "key_configured": get_openalex_api_key() is not None,
        "warnings": warnings,
    }


def _is_trusted_openalex_url(raw: str) -> bool:
    """Return True iff ``raw`` is an ``https://`` URL on ``*.openalex.org`` with no credentials."""
    cleaned = raw.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00", "\\")):
        return False
    if any(ch.isspace() for ch in cleaned):
        return False
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and port != 443:
        return False
    raw_host = parsed.hostname
    if not raw_host:
        return False
    host = raw_host.strip().lower()
    if not host or host.endswith(".") or host.startswith(".") or ".." in host:
        return False
    if host in {"content.openalex.org", "api.openalex.org"}:
        return True
    return host.endswith(".openalex.org") and len(host) > len(".openalex.org")


def openalex_grobid_xml_url(work_or_id: dict[str, Any] | str) -> str | None:
    """Resolve the OpenAlex 2026 hosted GROBID TEI-XML download URL for a work dict or ID."""
    if isinstance(work_or_id, dict):
        raw_urls = work_or_id.get("content_urls")
        if isinstance(raw_urls, dict):
            explicit = raw_urls.get("grobid_xml")
            if isinstance(explicit, str) and _is_trusted_openalex_url(explicit):
                return explicit.strip()
        raw_ids = work_or_id.get("ids")
        ids_dict = raw_ids if isinstance(raw_ids, dict) else {}
        wid = clean_openalex_id(str(work_or_id.get("id") or ids_dict.get("openalex") or ""))
        if wid:
            return f"{OPENALEX_CONTENT_BASE}/works/{wid}.grobid-xml"
        return None
    wid = clean_openalex_id(str(work_or_id))
    if wid:
        return f"{OPENALEX_CONTENT_BASE}/works/{wid}.grobid-xml"
    return None


def fetch_openalex_grobid_xml(
    work_or_id: dict[str, Any] | str,
    client: AcademicHttpClient | None = None,
    *,
    http: AcademicHttpClient | None = None,
    source_id: str | None = None,
    doc_id: str | None = None,
    api_key: SecretStr | None = None,
    use_cache: bool | None = None,
    require_has_content: bool = True,
    reject_dtd: bool = True,
) -> tuple[CanonicalDocument | None, FetchResult]:
    """Fetch OpenAlex 2026 hosted GROBID TEI-XML and parse into a ``CanonicalDocument``.

    Checks ``has_content.grobid_xml`` before downloading (when ``require_has_content=True``),
    sends ``OPENALEX_API_KEY`` strictly via ``Authorization: Bearer`` header, and parses the
    XML through ``ingest/grobid_adapter.py:parse_grobid_tei_bytes()`` with DTD/ENTITY hardening.
    """
    active_http = client or http
    own_http = active_http is None
    if active_http is None:
        active_http = AcademicHttpClient()

    secret = _resolve_secret(api_key)
    try:
        work_payload: dict[str, Any] | None = None
        work_id: str | None = None

        if isinstance(work_or_id, dict):
            work_payload = work_or_id
            raw_ids = work_payload.get("ids")
            ids_dict = raw_ids if isinstance(raw_ids, dict) else {}
            work_id = clean_openalex_id(
                str(work_payload.get("id") or ids_dict.get("openalex") or "")
            )
        else:
            raw_str = str(work_or_id).strip()
            if not raw_str:
                return None, FetchResult(
                    status_code=None,
                    payload=None,
                    not_found=True,
                    error_message="Empty OpenAlex work identifier.",
                )
            work_id = clean_openalex_id(raw_str)
            if work_id:
                _, meta_res = lookup_work_id(
                    active_http,
                    work_id,
                    api_key=secret,
                    use_cache=use_cache,
                )
            else:
                norm_doi = normalize_doi_strict(raw_str)
                if not norm_doi:
                    return None, FetchResult(
                        status_code=None,
                        payload=None,
                        not_found=True,
                        error_message=f"Invalid OpenAlex ID or DOI: {work_or_id!r}",
                    )
                _, meta_res = lookup_doi(
                    active_http,
                    norm_doi,
                    api_key=secret,
                    use_cache=use_cache,
                )
            if not meta_res.ok or not isinstance(meta_res.payload, dict):
                return None, meta_res
            work_payload = meta_res.payload
            raw_ids = work_payload.get("ids")
            ids_dict = raw_ids if isinstance(raw_ids, dict) else {}
            work_id = work_id or clean_openalex_id(
                str(work_payload.get("id") or ids_dict.get("openalex") or "")
            )

        raw_has_content = work_payload.get("has_content")
        has_grobid = bool(
            isinstance(raw_has_content, dict) and raw_has_content.get("grobid_xml")
        )
        if require_has_content and not has_grobid:
            return None, FetchResult(
                status_code=None,
                payload=None,
                not_found=True,
                transient_error=False,
                error_message=(
                    f"OpenAlex work {work_id or '<unknown>'} does not advertise "
                    "has_content.grobid_xml=true."
                ),
            )

        content_url = openalex_grobid_xml_url(work_payload) or (
            openalex_grobid_xml_url(work_id) if work_id else None
        )
        if not content_url or not _is_trusted_openalex_url(content_url):
            return None, FetchResult(
                status_code=None,
                payload=None,
                not_found=True,
                transient_error=False,
                error_message="Cannot determine trusted OpenAlex GROBID TEI-XML content URL.",
            )

        xml_secret = secret if _is_trusted_openalex_url(content_url) else None
        xml_res = active_http.get_text(
            content_url,
            headers={"Accept": "application/xml, text/xml;q=0.9"},
            provider="openalex",
            cost_tier="grobid_xml",
            use_cache=use_cache,
            bearer_secret=xml_secret,
        )
        if not xml_res.ok or not isinstance(xml_res.payload, str):
            return None, xml_res

        doc = parse_grobid_tei_bytes(
            xml_res.payload,
            source_id=source_id,
            doc_id=doc_id,
            reject_dtd=reject_dtd,
        )
        if work_id:
            doc.metadata["openalex_id"] = work_id
        doc.metadata["grobid_source"] = "openalex_content_api"
        return doc, xml_res
    finally:
        if own_http:
            active_http.close()
