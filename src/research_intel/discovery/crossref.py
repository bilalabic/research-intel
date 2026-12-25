"""Crossref Polite Pool client (Zero-Key Day-1 DOI lookup, works search, relations, references)."""

from __future__ import annotations

import os
import re
import urllib.parse
from typing import Any

from research_intel import __version__
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    FetchResult,
    ProviderRecord,
    clean_doi_for_schema,
    normalize_doi_strict,
    split_author_name,
)
from research_intel.schemas.catalog import CslAuthor, CslType, RetractionStatus, VorStatus

CROSSREF_API_BASE = "https://api.crossref.org"

_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9:_-]*(?:\s+[^<>]*)?/?>")
_JATS_ABSTRACT_TITLE_RE = re.compile(
    r"<\s*(?:[A-Za-z0-9_-]+:)?title\b[^>]*>\s*(?:abstract|summary|özet)\s*:?\s*</\s*(?:[A-Za-z0-9_-]+:)?title\s*>",
    re.IGNORECASE,
)

_CROSSREF_TYPE_MAP: dict[str, CslType] = {
    "journal-article": "article-journal",
    "proceedings-article": "paper-conference",
    "posted-content": "article",
    "book": "book",
    "monograph": "book",
    "edited-book": "book",
    "book-chapter": "chapter",
    "book-section": "chapter",
    "dissertation": "thesis",
    "report": "report",
    "dataset": "dataset",
    "standard": "standard",
}


def resolve_crossref_mailto(explicit_mailto: str | None = None) -> str | None:
    """Resolve Crossref Polite Pool contact email from argument or ``CROSSREF_MAILTO`` env."""
    if explicit_mailto and explicit_mailto.strip():
        return explicit_mailto.strip()
    env_val = (os.environ.get("CROSSREF_MAILTO") or "").strip()
    return env_val or None


def _polite_headers(mailto: str | None) -> dict[str, str]:
    if mailto:
        return {
            "User-Agent": (
                f"research-intel/{__version__} (https://research-intel.local; mailto:{mailto})"
            )
        }
    return {}


def _strip_jats_tags(raw: str | None) -> str | None:
    if not raw:
        return None
    without_heading = _JATS_ABSTRACT_TITLE_RE.sub(" ", raw)
    cleaned = _TAG_RE.sub(" ", without_heading)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or None


def _extract_year(item: dict[str, Any]) -> int | None:
    for key in ("published-print", "published-online", "issued", "published", "created"):
        val = item.get(key)
        if not isinstance(val, dict):
            continue
        parts = val.get("date-parts")
        if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
            first = parts[0][0]
            if isinstance(first, int):
                return first
            if isinstance(first, str) and first.isdigit():
                return int(first)
    return None


def _extract_authors(item: dict[str, Any]) -> list[CslAuthor]:
    authors: list[CslAuthor] = []
    for raw in item.get("author") or []:
        if not isinstance(raw, dict):
            continue
        family = (raw.get("family") or "").strip() or None
        given = (raw.get("given") or "").strip() or None
        literal = (raw.get("name") or raw.get("literal") or "").strip() or None
        if family or given or literal:
            authors.append(CslAuthor(family=family, given=given, literal=literal))
    return authors


def _extract_relation_dois(relation: dict[str, Any], rel_key: str) -> list[str]:
    entries = relation.get(rel_key)
    if not isinstance(entries, list):
        return []
    out: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("id-type", "")).lower() == "doi":
            doi = clean_doi_for_schema(entry.get("id"))
            if doi and doi not in out:
                out.append(doi)
    return out


def _extract_retraction_signals(item: dict[str, Any]) -> tuple[RetractionStatus, str | None]:
    """Inspect Crossref ``update-to``, ``updated-by``, and ``relation`` for retraction notices."""
    updates: list[dict[str, Any]] = []
    for key in ("update-to", "updated-by"):
        raw = item.get(key)
        if isinstance(raw, list):
            updates.extend(u for u in raw if isinstance(u, dict))

    status: RetractionStatus = "clean"
    reasons: list[str] = []

    raw_rel = item.get("relation")
    relation: dict[str, Any] = raw_rel if isinstance(raw_rel, dict) else {}
    retracted_by = _extract_relation_dois(relation, "is-retracted-by")
    if retracted_by:
        status = "retracted"
        reasons.append(f"Crossref is-retracted-by: {', '.join(retracted_by)}")

    for upd in updates:
        upd_type = str(upd.get("type") or "").strip().lower()
        upd_label = str(upd.get("label") or "").strip().lower()
        # Inspect BOTH type and label so {"type": "update", "label": "Retraction"} is never missed.
        combined = f"{upd_type} {upd_label}".strip()
        display_kind = upd_label or upd_type or "update"
        upd_doi = clean_doi_for_schema(upd.get("DOI"))
        detail = f"Crossref {display_kind}" + (f" ({upd_doi})" if upd_doi else "")
        if "retract" in combined or "withdraw" in combined:
            status = "retracted"
            reasons.append(detail)
        elif "concern" in combined:
            if status != "retracted":
                status = "expression_of_concern"
            reasons.append(detail)
        elif any(tok in combined for tok in ("correct", "errat", "corrigend")):
            if status not in ("retracted", "expression_of_concern"):
                status = "corrected_notice"
            reasons.append(detail)

    return status, ("; ".join(reasons) if reasons else None)


def parse_crossref_item(item: dict[str, Any]) -> ProviderRecord | None:
    """Convert a raw Crossref ``message`` work dict into a normalized ``ProviderRecord``."""
    raw_titles = item.get("title")
    title = ""
    if isinstance(raw_titles, list) and raw_titles:
        title = str(raw_titles[0] or "").strip()
    elif isinstance(raw_titles, str):
        title = raw_titles.strip()
    if not title:
        return None

    doi = clean_doi_for_schema(item.get("DOI"))
    raw_type = str(item.get("type") or "").strip().lower()
    subtype = str(item.get("subtype") or "").strip().lower()
    csl_type: CslType = _CROSSREF_TYPE_MAP.get(raw_type, "article")

    is_preprint = raw_type == "posted-content" or subtype == "preprint"
    raw_rel = item.get("relation")
    relation: dict[str, Any] = raw_rel if isinstance(raw_rel, dict) else {}
    is_preprint_of = _extract_relation_dois(relation, "is-preprint-of")
    has_preprint = _extract_relation_dois(relation, "has-preprint")

    vor_doi: str | None = None
    vor_status: VorStatus = "unknown"
    peer_reviewed: bool | None = None

    if is_preprint_of:
        is_preprint = True
        vor_doi = is_preprint_of[0]
        vor_status = "superseded_by_vor" if vor_doi != doi else "vor"
        peer_reviewed = False if vor_status == "superseded_by_vor" else True
    elif is_preprint:
        vor_status = "preprint_only"
        peer_reviewed = False
    elif has_preprint or raw_type in ("journal-article", "proceedings-article"):
        vor_status = "vor"
        peer_reviewed = True
    elif csl_type in ("book", "thesis", "report", "dataset", "standard"):
        vor_status = "not_applicable"

    retraction_status, retraction_reason = _extract_retraction_signals(item)

    container_raw = item.get("container-title")
    venue = (
        str(container_raw[0]).strip()
        if isinstance(container_raw, list) and container_raw and container_raw[0]
        else None
    )
    isbn_raw = item.get("ISBN")
    isbn = str(isbn_raw[0]).strip() if isinstance(isbn_raw, list) and isbn_raw else None

    oa_pdf_url: str | None = None
    for link in item.get("link") or []:
        if (
            isinstance(link, dict)
            and str(link.get("content-type", "")).lower() == "application/pdf"
        ):
            url_val = link.get("URL")
            if isinstance(url_val, str) and url_val.strip():
                oa_pdf_url = url_val.strip()
                break

    content_license: str | None = None
    licenses = item.get("license")
    if isinstance(licenses, list) and licenses and isinstance(licenses[0], dict):
        lic_url = licenses[0].get("URL")
        if isinstance(lic_url, str) and lic_url.strip():
            content_license = lic_url.strip()

    referenced_dois: list[str] = []
    for ref in item.get("reference") or []:
        if isinstance(ref, dict):
            ref_doi = clean_doi_for_schema(ref.get("DOI"))
            if ref_doi and ref_doi not in referenced_dois:
                referenced_dois.append(ref_doi)

    return ProviderRecord(
        provider="crossref",
        title=title,
        year=_extract_year(item),
        authors=_extract_authors(item),
        venue=venue,
        csl_type=csl_type,
        volume=item.get("volume"),
        issue=item.get("issue"),
        page=item.get("page"),
        doi=doi,
        isbn=isbn,
        url=item.get("URL") or (f"https://doi.org/{doi}" if doi else None),
        language=item.get("language"),
        abstract=_strip_jats_tags(item.get("abstract")),
        oa_pdf_url=oa_pdf_url,
        content_license=content_license,
        is_preprint=is_preprint,
        vor_status=vor_status,
        vor_doi=vor_doi,
        preprint_dois=has_preprint,
        peer_reviewed=peer_reviewed,
        retraction_status=retraction_status,
        retraction_reason=retraction_reason,
        referenced_dois=referenced_dois,
        cited_by_count=item.get("is-referenced-by-count"),
    )


def lookup_doi(
    http: AcademicHttpClient,
    doi: str,
    *,
    mailto: str | None = None,
    use_cache: bool | None = None,
) -> tuple[ProviderRecord | None, FetchResult]:
    """Fetch a single work from Crossref by DOI using Polite Pool headers."""
    norm = normalize_doi_strict(doi)
    if not norm:
        return None, FetchResult(
            status_code=None,
            payload=None,
            not_found=True,
            error_message="Empty or invalid DOI",
        )
    resolved_mailto = resolve_crossref_mailto(mailto)
    url = f"{CROSSREF_API_BASE}/works/{urllib.parse.quote(norm, safe='/')}"
    res = http.get_json(
        url,
        headers=_polite_headers(resolved_mailto),
        provider="crossref",
        cost_tier="lookup",
        use_cache=use_cache,
    )
    if not res.ok or not isinstance(res.payload, dict):
        return None, res
    message = res.payload.get("message")
    if not isinstance(message, dict):
        return None, res
    return parse_crossref_item(message), res


def search_works(
    http: AcademicHttpClient,
    query: str,
    *,
    limit: int = 10,
    bibliographic: bool = False,
    mailto: str | None = None,
    use_cache: bool | None = None,
) -> tuple[list[ProviderRecord], FetchResult]:
    """Search Crossref works using ``query`` or ``query.bibliographic``."""
    resolved_mailto = resolve_crossref_mailto(mailto)
    param_key = "query.bibliographic" if bibliographic else "query"
    params: dict[str, Any] = {param_key: query, "rows": max(1, min(limit, 100))}
    res = http.get_json(
        f"{CROSSREF_API_BASE}/works",
        params=params,
        headers=_polite_headers(resolved_mailto),
        provider="crossref",
        cost_tier="search",
        use_cache=use_cache,
    )
    if not res.ok or not isinstance(res.payload, dict):
        return [], res
    items = (res.payload.get("message") or {}).get("items") or []
    records: list[ProviderRecord] = []
    for raw in items:
        if isinstance(raw, dict):
            parsed = parse_crossref_item(raw)
            if parsed is not None:
                records.append(parsed)
    return records[:limit], res


def get_references(
    http: AcademicHttpClient,
    doi: str,
    *,
    limit: int = 25,
    mailto: str | None = None,
    use_cache: bool | None = None,
) -> tuple[list[ProviderRecord], FetchResult]:
    """Extract backward references from Crossref work metadata for snowballing."""
    norm = normalize_doi_strict(doi)
    if not norm:
        return [], FetchResult(status_code=None, payload=None, not_found=True)
    resolved_mailto = resolve_crossref_mailto(mailto)
    url = f"{CROSSREF_API_BASE}/works/{urllib.parse.quote(norm, safe='/')}"
    res = http.get_json(
        url,
        headers=_polite_headers(resolved_mailto),
        provider="crossref",
        cost_tier="lookup",
        use_cache=use_cache,
    )
    if not res.ok or not isinstance(res.payload, dict):
        return [], res
    message = res.payload.get("message")
    if not isinstance(message, dict):
        return [], res

    out: list[ProviderRecord] = []
    for ref in (message.get("reference") or [])[:limit]:
        if not isinstance(ref, dict):
            continue
        ref_doi = clean_doi_for_schema(ref.get("DOI"))
        title = (
            ref.get("article-title")
            or ref.get("volume-title")
            or ref.get("series-title")
            or ref.get("unstructured")
            or (f"Referenced work {ref_doi}" if ref_doi else None)
        )
        if not title:
            continue
        raw_year = ref.get("year")
        year = int(raw_year) if isinstance(raw_year, str) and raw_year.isdigit() else (
            raw_year if isinstance(raw_year, int) else None
        )
        authors = [split_author_name(str(ref["author"]))] if ref.get("author") else []
        out.append(
            ProviderRecord(
                provider="crossref",
                title=str(title).strip(),
                year=year,
                authors=authors,
                venue=ref.get("journal-title"),
                csl_type="article-journal",
                volume=ref.get("volume"),
                page=ref.get("first-page"),
                doi=ref_doi,
                url=f"https://doi.org/{ref_doi}" if ref_doi else None,
            )
        )
    return out, res
