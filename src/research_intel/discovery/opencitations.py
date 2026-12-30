"""Zero-key OpenCitations Index v2 (CC0) REST client for citation graph snowballing.

Uses the public CC0 OpenCitations Index v2 REST API:
- Forward citations: ``GET https://api.opencitations.net/index/v2/citations/doi:{doi}``
- Backward references: ``GET https://api.opencitations.net/index/v2/references/doi:{doi}``

Designed as a zero-key CC0 fallback for ``orchestrator.snowball()`` whenever OpenAlex
is unavailable or returns zero citation/reference edges. All HTTP traffic flows through
``AcademicHttpClient`` (SSRF IP-pinning, ETag/304 & negative 404 caching, backoff).
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import SecretStr

from research_intel.discovery.http_client import (
    AcademicHttpClient,
    FetchResult,
    ProviderRecord,
    clean_doi_for_schema,
    clean_openalex_id,
    clean_pmcid,
    clean_pmid,
)

OPENCITATIONS_API_BASE = "https://api.opencitations.net/index/v2"
OPENCITATIONS_LICENSE = "CC0-1.0"

OpenCitationsDirection = Literal["citations", "references"]

_YEAR_RE = re.compile(r"\b((?:18|19|20)\d{2})\b")


def _validate_safe_doi(doi: str | None) -> str | None:
    """Validate and normalize a DOI safe for URL path interpolation (no traversal/control chars)."""
    if not doi or not isinstance(doi, str):
        return None
    norm = clean_doi_for_schema(doi)
    if not norm:
        return None
    if "\\" in norm or "?" in norm or "#" in norm:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in norm):
        return None
    segments = norm.split("/")
    if len(segments) < 2:
        return None
    for seg in segments:
        if seg in {"", ".", ".."}:
            return None
        decoded = urllib.parse.unquote(seg)
        if decoded in {"", ".", ".."} or "/" in decoded or "\\" in decoded:
            return None
    return norm


def _encode_doi_path(norm_doi: str) -> str:
    """Percent-encode each validated DOI path segment without permitting dot-segment traversal."""
    return "/".join(urllib.parse.quote(seg, safe="") for seg in norm_doi.split("/"))


def _build_opencitations_endpoint(direction: OpenCitationsDirection, norm_doi: str) -> str:
    """Build a safe OpenCitations Index v2 endpoint URL from a strictly validated DOI."""
    return f"{OPENCITATIONS_API_BASE}/{direction}/doi:{_encode_doi_path(norm_doi)}"


@dataclass(frozen=True)
class OpenCitationsEdge:
    """Single parsed citation edge returned by OpenCitations Index v2."""

    oci: str | None
    citing_raw: str
    cited_raw: str
    citing_doi: str | None
    cited_doi: str | None
    target_doi: str | None
    target_openalex_id: str | None = None
    target_pmid: str | None = None
    target_pmcid: str | None = None
    creation: str | None = None
    creation_year: int | None = None
    timespan: str | None = None
    journal_sc: bool | None = None
    author_sc: bool | None = None


def _parse_yes_no(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if not isinstance(raw, str):
        return None
    val = raw.strip().lower()
    if val in {"yes", "true", "1"}:
        return True
    if val in {"no", "false", "0"}:
        return False
    return None


def _extract_year(raw: Any) -> int | None:
    if isinstance(raw, int) and 1800 <= raw <= 2100:
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    m = _YEAR_RE.search(raw.strip())
    return int(m.group(1)) if m else None


def parse_opencitations_id_field(raw: Any) -> dict[str, str | None]:
    """Parse an OpenCitations v2 identifier string into normalized academic IDs.

    OpenCitations Index v2 encodes space-separated prefixed identifiers such as:
    ``"omid:br/06101801781 doi:10.1000/sample openalex:W123456 pmid:12345"``.
    Also accepts bare DOIs (``"10.1000/sample"``) or resolver URLs.
    """
    out: dict[str, str | None] = {
        "doi": None,
        "openalex_id": None,
        "pmid": None,
        "pmcid": None,
        "omid": None,
    }
    if not isinstance(raw, str) or not raw.strip():
        return out

    tokens = raw.strip().split()
    for tok in tokens:
        lower = tok.lower()
        if lower.startswith("doi:"):
            cand = _validate_safe_doi(tok[4:])
            if cand and out["doi"] is None:
                out["doi"] = cand
        elif lower.startswith("openalex:"):
            cand = clean_openalex_id(tok[9:])
            if cand and out["openalex_id"] is None:
                out["openalex_id"] = cand
        elif lower.startswith("pmid:"):
            cand = clean_pmid(tok[5:])
            if cand and out["pmid"] is None:
                out["pmid"] = cand
        elif lower.startswith("pmcid:"):
            cand = clean_pmcid(tok[6:])
            if cand and out["pmcid"] is None:
                out["pmcid"] = cand
        elif lower.startswith("omid:"):
            val = tok[5:].strip()
            if val and out["omid"] is None:
                out["omid"] = val
        elif out["doi"] is None and (
            lower.startswith("10.") or "doi.org/10." in lower
        ):
            cand = _validate_safe_doi(tok)
            if cand:
                out["doi"] = cand

    if out["doi"] is None:
        fallback = _validate_safe_doi(raw)
        if fallback:
            out["doi"] = fallback
    return out


def parse_opencitations_edge(
    item: dict[str, Any],
    *,
    direction: OpenCitationsDirection,
) -> OpenCitationsEdge | None:
    """Convert one OpenCitations Index v2 JSON object into an ``OpenCitationsEdge``."""
    if not isinstance(item, dict):
        return None
    citing_raw = str(item.get("citing") or "").strip()
    cited_raw = str(item.get("cited") or "").strip()
    if not citing_raw and not cited_raw:
        return None

    citing_ids = parse_opencitations_id_field(citing_raw)
    cited_ids = parse_opencitations_id_field(cited_raw)
    target_ids = citing_ids if direction == "citations" else cited_ids

    if not target_ids["doi"] and not target_ids["openalex_id"] and not target_ids["pmid"]:
        return None

    creation_raw = str(item.get("creation") or "").strip() or None
    timespan_raw = str(item.get("timespan") or "").strip() or None
    oci_raw = str(item.get("oci") or "").strip() or None

    return OpenCitationsEdge(
        oci=oci_raw,
        citing_raw=citing_raw,
        cited_raw=cited_raw,
        citing_doi=citing_ids["doi"],
        cited_doi=cited_ids["doi"],
        target_doi=target_ids["doi"],
        target_openalex_id=target_ids["openalex_id"],
        target_pmid=target_ids["pmid"],
        target_pmcid=target_ids["pmcid"],
        creation=creation_raw,
        creation_year=_extract_year(creation_raw) if direction == "citations" else None,
        timespan=timespan_raw,
        journal_sc=_parse_yes_no(item.get("journal_sc")),
        author_sc=_parse_yes_no(item.get("author_sc")),
    )


def edge_to_provider_record(
    edge: OpenCitationsEdge,
    *,
    direction: OpenCitationsDirection,
) -> ProviderRecord | None:
    """Convert an ``OpenCitationsEdge`` into a schema-valid ``ProviderRecord``.

    Uses ``provider="crossref"`` (canonical DOI authority in ``SCHEMA_VERSION == "2.0.0"``)
    so downstream ``SourceCatalog`` persistence validates cleanly without schema changes.
    """
    safe_target_doi = _validate_safe_doi(edge.target_doi) if edge.target_doi else None
    label_id = safe_target_doi or edge.target_openalex_id or edge.target_pmid
    if not label_id:
        return None
    prefix = "Citing work" if direction == "citations" else "Referenced work"
    url = (
        f"https://doi.org/{_encode_doi_path(safe_target_doi)}"
        if safe_target_doi
        else (
            f"https://openalex.org/{edge.target_openalex_id}"
            if edge.target_openalex_id
            else None
        )
    )
    return ProviderRecord(
        provider="crossref",
        title=f"{prefix} {label_id}",
        year=edge.creation_year,
        csl_type="article-journal",
        doi=safe_target_doi,
        url=url,
        openalex_id=edge.target_openalex_id,
        pmid=edge.target_pmid,
        pmcid=edge.target_pmcid,
        content_license=OPENCITATIONS_LICENSE,
    )


def _fetch_edges(
    http: AcademicHttpClient,
    doi: str,
    *,
    direction: OpenCitationsDirection,
    use_cache: bool | None = None,
    access_token: SecretStr | None = None,
) -> tuple[list[OpenCitationsEdge], FetchResult]:
    norm = _validate_safe_doi(doi)
    if not norm:
        return [], FetchResult(
            status_code=None,
            payload=None,
            not_found=True,
            error_message="Empty or invalid DOI",
        )
    endpoint = _build_opencitations_endpoint(direction, norm)
    res = http.get_json(
        endpoint,
        headers={"Accept": "application/json"},
        provider="opencitations",
        cost_tier="lookup",
        use_cache=use_cache,
        bearer_secret=access_token,
    )
    if not res.ok or not isinstance(res.payload, list):
        return [], res

    edges: list[OpenCitationsEdge] = []
    seen_targets: set[str] = set()
    for raw in res.payload:
        if not isinstance(raw, dict):
            continue
        edge = parse_opencitations_edge(raw, direction=direction)
        if edge is None:
            continue
        if edge.target_doi and edge.target_doi == norm:
            continue
        dedup_key = edge.target_doi or edge.target_openalex_id or edge.target_pmid or ""
        if not dedup_key or dedup_key in seen_targets:
            continue
        seen_targets.add(dedup_key)
        edges.append(edge)
    return edges, res


def fetch_citations_raw(
    http: AcademicHttpClient,
    doi: str,
    *,
    use_cache: bool | None = None,
    access_token: SecretStr | None = None,
) -> tuple[list[OpenCitationsEdge], FetchResult]:
    """Fetch raw forward-citation edges (works citing ``doi``) from OpenCitations Index v2."""
    return _fetch_edges(
        http,
        doi,
        direction="citations",
        use_cache=use_cache,
        access_token=access_token,
    )


def fetch_references_raw(
    http: AcademicHttpClient,
    doi: str,
    *,
    use_cache: bool | None = None,
    access_token: SecretStr | None = None,
) -> tuple[list[OpenCitationsEdge], FetchResult]:
    """Fetch raw backward-reference edges (works cited by ``doi``) from OpenCitations Index v2."""
    return _fetch_edges(
        http,
        doi,
        direction="references",
        use_cache=use_cache,
        access_token=access_token,
    )


def get_citations(
    http: AcademicHttpClient,
    doi: str,
    *,
    limit: int = 25,
    use_cache: bool | None = None,
    access_token: SecretStr | None = None,
) -> tuple[list[ProviderRecord], FetchResult]:
    """Fetch forward citations (works citing ``doi``) via zero-key OpenCitations Index v2."""
    edges, res = fetch_citations_raw(
        http,
        doi,
        use_cache=use_cache,
        access_token=access_token,
    )
    if not res.ok:
        return [], res
    records: list[ProviderRecord] = []
    max_n = max(0, int(limit))
    for edge in edges:
        if len(records) >= max_n:
            break
        rec = edge_to_provider_record(edge, direction="citations")
        if rec is not None:
            records.append(rec)
    return records, res


def get_references(
    http: AcademicHttpClient,
    doi: str,
    *,
    limit: int = 25,
    use_cache: bool | None = None,
    access_token: SecretStr | None = None,
) -> tuple[list[ProviderRecord], FetchResult]:
    """Fetch backward references (works cited by ``doi``) via zero-key OpenCitations Index v2."""
    edges, res = fetch_references_raw(
        http,
        doi,
        use_cache=use_cache,
        access_token=access_token,
    )
    if not res.ok:
        return [], res
    records: list[ProviderRecord] = []
    max_n = max(0, int(limit))
    for edge in edges:
        if len(records) >= max_n:
            break
        rec = edge_to_provider_record(edge, direction="references")
        if rec is not None:
            records.append(rec)
    return records, res
