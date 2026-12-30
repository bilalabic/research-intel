"""arXiv Atom API client (Zero-Key Day-1 preprint discovery, 3s pacing helper, CC0 metadata)."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable

from lxml import etree

from research_intel.core.security import has_xml_dtd_or_entity
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    FetchResult,
    ProviderRecord,
    clean_doi_for_schema,
    split_author_name,
)
from research_intel.schemas.catalog import CslAuthor, VorStatus

ARXIV_API_URL = "https://export.arxiv.org/api/query"
ARXIV_DEFAULT_PACE_SECONDS = 3.0
ARXIV_METADATA_LICENSE = "CC0-1.0 (arXiv metadata; no PDF mirroring)"

_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"
_ARXIV_ID_RE = re.compile(
    r"(?:arxiv\.org/abs/|arxiv:)?"
    r"([0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?|[a-z-]+/[0-9]{7}(?:v[0-9]+)?)$",
    re.IGNORECASE,
)


class ArxivPacer:
    """Thread-safe pacer enforcing arXiv's polite 1-request-per-3-seconds rule."""

    def __init__(
        self,
        min_interval_seconds: float = ARXIV_DEFAULT_PACE_SECONDS,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.min_interval_seconds = max(0.0, min_interval_seconds)
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._lock = threading.Lock()
        self._last_request_at: float | None = None

    def wait_if_needed(self, *, sleep_fn: Callable[[float], None] | None = None) -> float:
        """Sleep only if less than ``min_interval_seconds`` elapsed since the last request."""
        with self._lock:
            now = self._clock()
            slept = 0.0
            if self._last_request_at is not None:
                elapsed = now - self._last_request_at
                remaining = self.min_interval_seconds - elapsed
                if remaining > 0:
                    (sleep_fn or self._sleep_fn or time.sleep)(remaining)
                    slept = remaining
                    now = self._clock()
            self._last_request_at = now
            return slept


_DEFAULT_PACER = ArxivPacer()


def _collapse_ws(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def normalize_arxiv_id(raw: str | None) -> str | None:
    if not raw:
        return None
    m = _ARXIV_ID_RE.search(raw.strip())
    return m.group(1) if m else None


def parse_arxiv_feed(xml_text: str) -> list[ProviderRecord]:
    """Parse an arXiv Atom XML feed string using XXE/DTD-hardened ``lxml.etree``."""
    if not xml_text or not xml_text.strip():
        return []
    if has_xml_dtd_or_entity(xml_text):
        raise ValueError("Disallowed XML DTD/ENTITY declaration in arXiv Atom feed.")
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
        remove_comments=True,
    )
    try:
        root = etree.fromstring(xml_text.encode("utf-8"), parser=parser)
    except etree.XMLSyntaxError:
        return []

    records: list[ProviderRecord] = []
    for entry in root.findall(f"{_ATOM_NS}entry"):
        title = _collapse_ws(entry.findtext(f"{_ATOM_NS}title"))
        entry_id = _collapse_ws(entry.findtext(f"{_ATOM_NS}id"))
        if not title or title.lower() == "error":
            continue

        arxiv_id = normalize_arxiv_id(entry_id)
        summary = _collapse_ws(entry.findtext(f"{_ATOM_NS}summary")) or None
        published = _collapse_ws(entry.findtext(f"{_ATOM_NS}published"))
        year = int(published[:4]) if len(published) >= 4 and published[:4].isdigit() else None

        authors: list[CslAuthor] = []
        for author_el in entry.findall(f"{_ATOM_NS}author"):
            name = _collapse_ws(author_el.findtext(f"{_ATOM_NS}name"))
            if name:
                authors.append(split_author_name(name))

        raw_doi = _collapse_ws(entry.findtext(f"{_ARXIV_NS}doi"))
        vor_doi = clean_doi_for_schema(raw_doi)
        journal_ref = _collapse_ws(entry.findtext(f"{_ARXIV_NS}journal_ref")) or None

        pdf_url: str | None = None
        abs_url: str | None = entry_id or None
        for link in entry.findall(f"{_ATOM_NS}link"):
            href = (link.attrib.get("href") or "").strip()
            rel = (link.attrib.get("rel") or "").strip().lower()
            title_attr = (link.attrib.get("title") or "").strip().lower()
            type_attr = (link.attrib.get("type") or "").strip().lower()
            if not href:
                continue
            if title_attr == "pdf" or type_attr == "application/pdf":
                pdf_url = href
            elif rel == "alternate" and abs_url is None:
                abs_url = href

        vor_status: VorStatus = "superseded_by_vor" if vor_doi else "preprint_only"

        records.append(
            ProviderRecord(
                provider="arxiv",
                title=title,
                year=year,
                authors=authors,
                venue=journal_ref or "arXiv",
                csl_type="article",
                doi=None,
                url=abs_url,
                abstract=summary,
                arxiv_id=arxiv_id,
                oa_pdf_url=pdf_url,
                content_license=ARXIV_METADATA_LICENSE,
                is_preprint=True,
                vor_status=vor_status,
                vor_doi=vor_doi,
                peer_reviewed=False,
            )
        )
    return records


def search_works(
    http: AcademicHttpClient,
    query: str,
    *,
    limit: int = 10,
    pacer: ArxivPacer | None = None,
    use_cache: bool | None = None,
) -> tuple[list[ProviderRecord], FetchResult]:
    """Query arXiv Atom API with shared polite 3-second pacing (skipped on fresh cache hit)."""
    params = {
        "search_query": f"all:{query}",
        "start": 0,
        "max_results": max(1, min(limit, 50)),
    }
    # Check if already freshly cached before invoking pacing delay
    active_pacer = pacer if pacer is not None else _DEFAULT_PACER
    full_url = http._compose_url(ARXIV_API_URL, params)
    effective_cache = http.use_cache if use_cache is None else use_cache
    if not (
        effective_cache
        and http.has_fresh_cache(full_url, expect_json=False, cost_tier="search")
    ):
        active_pacer.wait_if_needed(sleep_fn=http.sleep_fn if pacer is None else None)

    res = http.get_text(
        ARXIV_API_URL,
        params=params,
        provider="arxiv",
        cost_tier="search",
        use_cache=use_cache,
    )
    if not res.ok or not isinstance(res.payload, str):
        return [], res
    return parse_arxiv_feed(res.payload)[:limit], res


def lookup_arxiv_id(
    http: AcademicHttpClient,
    arxiv_id: str,
    *,
    pacer: ArxivPacer | None = None,
    use_cache: bool | None = None,
) -> tuple[ProviderRecord | None, FetchResult]:
    """Fetch a single arXiv preprint record by arXiv ID."""
    clean_id = normalize_arxiv_id(arxiv_id) or arxiv_id.strip()
    if not clean_id:
        return None, FetchResult(status_code=None, payload=None, not_found=True)
    params = {"id_list": clean_id}
    active_pacer = pacer if pacer is not None else _DEFAULT_PACER
    full_url = http._compose_url(ARXIV_API_URL, params)
    effective_cache = http.use_cache if use_cache is None else use_cache
    if not (
        effective_cache
        and http.has_fresh_cache(full_url, expect_json=False, cost_tier="lookup")
    ):
        active_pacer.wait_if_needed(sleep_fn=http.sleep_fn if pacer is None else None)

    res = http.get_text(
        ARXIV_API_URL,
        params=params,
        provider="arxiv",
        cost_tier="lookup",
        use_cache=use_cache,
    )
    if not res.ok or not isinstance(res.payload, str):
        return None, res
    records = parse_arxiv_feed(res.payload)
    return (records[0] if records else None), res
