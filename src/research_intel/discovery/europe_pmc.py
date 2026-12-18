"""Europe PMC REST API client (Zero-Key Day-1 discovery + Tier 0 JATS XML availability)."""

from __future__ import annotations

import re
from typing import Any

from research_intel.core.text import normalize_doi
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    FetchResult,
    ProviderRecord,
    clean_doi_for_schema,
    clean_pmcid,
    clean_pmid,
    split_author_name,
)
from research_intel.schemas.catalog import CslAuthor, CslType, VorStatus

EUROPE_PMC_API_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest"
_TAG_RE = re.compile(r"<[^>]+>")


def jats_xml_url(pmcid: str) -> str:
    """Return the canonical Europe PMC full-text JATS XML endpoint URL for a PMCID."""
    clean = clean_pmcid(pmcid) or pmcid.strip().upper()
    return f"{EUROPE_PMC_API_BASE}/{clean}/fullTextXML"


def _strip_tags(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = re.sub(r"\s+", " ", _TAG_RE.sub(" ", text)).strip()
    return cleaned or None


def _extract_authors(item: dict[str, Any]) -> list[CslAuthor]:
    authors: list[CslAuthor] = []
    author_list = (item.get("authorList") or {}).get("author")
    if isinstance(author_list, list):
        for entry in author_list:
            if not isinstance(entry, dict):
                continue
            family = (entry.get("lastName") or "").strip() or None
            given = (entry.get("firstName") or entry.get("initials") or "").strip() or None
            literal = (entry.get("collectiveName") or "").strip() or None
            if family or given or literal:
                authors.append(CslAuthor(family=family, given=given, literal=literal))
            elif entry.get("fullName"):
                authors.append(split_author_name(str(entry["fullName"])))
        if authors:
            return authors

    author_str = item.get("authorString")
    if isinstance(author_str, str) and author_str.strip():
        for chunk in author_str.rstrip(".").split(","):
            piece = chunk.strip()
            if piece:
                authors.append(split_author_name(piece))
    return authors


def _check_jats_and_pdf(
    item: dict[str, Any],
    pmcid: str | None,
) -> tuple[bool, str | None, str | None]:
    is_oa = str(item.get("isOpenAccess") or "").strip().upper() == "Y"
    raw_has_xml = item.get("hasFullTextXML")
    if raw_has_xml is not None:
        has_xml_flag = (
            raw_has_xml
            if isinstance(raw_has_xml, bool)
            else str(raw_has_xml).strip().upper() == "Y"
        )
    else:
        has_xml_flag = bool(pmcid) and (
            is_oa
            or (
                str(item.get("inEPMC") or "").strip().upper() == "Y"
                and str(item.get("openAccess") or "").strip().upper() in ("Y", "TRUE")
            )
        )
    oa_pdf_url: str | None = None
    url_list = (item.get("fullTextUrlList") or {}).get("fullTextUrl")
    if isinstance(url_list, list):
        for entry in url_list:
            if not isinstance(entry, dict):
                continue
            style = str(entry.get("documentStyle") or "").strip().lower()
            avail = str(entry.get("availabilityCode") or "").strip().upper()
            url_val = str(entry.get("url") or "").strip()
            if style == "xml" and (avail == "OA" or is_oa):
                has_xml_flag = True
            if style == "pdf" and url_val and oa_pdf_url is None:
                oa_pdf_url = url_val

    xml_available = bool(pmcid and has_xml_flag)
    xml_endpoint = jats_xml_url(pmcid) if xml_available and pmcid else None
    return xml_available, xml_endpoint, oa_pdf_url


def parse_europe_pmc_item(item: dict[str, Any]) -> ProviderRecord | None:
    """Convert a Europe PMC search result entry into a normalized ``ProviderRecord``."""
    raw_title = _strip_tags(item.get("title"))
    if not raw_title:
        return None
    title = raw_title.rstrip(".")

    doi = clean_doi_for_schema(item.get("doi"))
    pmid = clean_pmid(item.get("pmid"))
    pmcid = clean_pmcid(item.get("pmcid"))

    pub_year_raw = item.get("pubYear")
    year = (
        int(pub_year_raw)
        if isinstance(pub_year_raw, str) and pub_year_raw.isdigit()
        else (pub_year_raw if isinstance(pub_year_raw, int) else None)
    )

    source_code = str(item.get("source") or "").strip().upper()
    pub_type = str(item.get("pubType") or "").strip().lower()
    is_preprint = source_code == "PPR" or "preprint" in pub_type
    csl_type: CslType = "article" if is_preprint else "article-journal"
    vor_status: VorStatus = "preprint_only" if is_preprint else "vor"
    peer_reviewed = False if is_preprint else True

    journal_info = item.get("journalInfo") if isinstance(item.get("journalInfo"), dict) else {}
    raw_journal = journal_info.get("journal")
    journal_obj = raw_journal if isinstance(raw_journal, dict) else {}
    venue = item.get("journalTitle") or journal_obj.get("title")

    jats_available, jats_endpoint, oa_pdf_url = _check_jats_and_pdf(item, pmcid)

    url = (
        f"https://europepmc.org/article/{source_code}/{item.get('id')}"
        if source_code and item.get("id")
        else (f"https://doi.org/{doi}" if doi else None)
    )

    return ProviderRecord(
        provider="europe_pmc",
        title=title,
        year=year,
        authors=_extract_authors(item),
        venue=str(venue).strip() if venue else None,
        csl_type=csl_type,
        volume=item.get("journalVolume") or journal_info.get("volume"),
        issue=item.get("issue") or journal_info.get("issue"),
        page=item.get("pageInfo"),
        doi=doi,
        url=url,
        language=item.get("language"),
        abstract=_strip_tags(item.get("abstractText")),
        pmid=pmid,
        pmcid=pmcid,
        oa_pdf_url=oa_pdf_url,
        jats_xml_available=jats_available,
        jats_xml_url=jats_endpoint,
        is_preprint=is_preprint,
        vor_status=vor_status,
        peer_reviewed=peer_reviewed,
        cited_by_count=item.get("citedByCount"),
    )


def search_works(
    http: AcademicHttpClient,
    query: str,
    *,
    limit: int = 20,
    result_type: str = "core",
) -> tuple[list[ProviderRecord], FetchResult]:
    """Search Europe PMC REST API (Zero-Key Day-1)."""
    params = {
        "query": query,
        "format": "json",
        "resultType": result_type,
        "pageSize": max(1, min(limit, 100)),
    }
    res = http.get_json(f"{EUROPE_PMC_API_BASE}/search", params=params, provider="europe_pmc")
    if not res.ok or not isinstance(res.payload, dict):
        return [], res
    items = (res.payload.get("resultList") or {}).get("result") or []
    records: list[ProviderRecord] = []
    for raw in items:
        if isinstance(raw, dict):
            parsed = parse_europe_pmc_item(raw)
            if parsed is not None:
                records.append(parsed)
    return records[:limit], res


def lookup_doi(
    http: AcademicHttpClient,
    doi: str,
) -> tuple[ProviderRecord | None, FetchResult]:
    """Look up a single paper in Europe PMC by DOI."""
    norm = normalize_doi(doi)
    if not norm:
        return None, FetchResult(status_code=None, payload=None, not_found=True)
    records, res = search_works(http, f'DOI:"{norm}"', limit=3)
    if not records:
        return None, res
    for rec in records:
        if rec.doi == norm:
            return rec, res
    return records[0], res
