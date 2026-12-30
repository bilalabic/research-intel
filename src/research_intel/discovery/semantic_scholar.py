"""Semantic Scholar Graph API v1 batch client and polite search fallback.

Implements v2.0 secret hygiene, batch efficiency, and corpus policy (ADR-010, ADR-012):
- Reads ``S2_API_KEY`` via ``pydantic.SecretStr`` from environment and transmits it ONLY in
  the ``x-api-key`` HTTP header — NEVER in URLs, NEVER in ``.research/cache/*.json``, and
  NEVER in ``stderr`` or logs.
- Mandatory ``POST https://api.semanticscholar.org/graph/v1/paper/batch`` chunked up to 500 IDs
  per request with a 1 req/s pacer.
- Polite single-query fallback via ``GET https://api.semanticscholar.org/graph/v1/paper/search``.
- Zero raw corpus redistribution: keyless response caches live strictly inside git-ignored
  ``.research/cache/``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from research_intel.core.http_transport import SsrfBlockedError, build_pinned_httpx_client
from research_intel.core.io_utils import (
    read_json,
    sha256_bytes,
    workspace_file_lock,
    write_text_utf8,
)
from research_intel.core.provenance import record_event
from research_intel.core.security import redact_secrets
from research_intel.core.text import normalize_doi
from research_intel.core.workspace import Workspace
from research_intel.discovery.http_client import (
    DEFAULT_LOOKUP_CACHE_TTL_SECONDS,
    DEFAULT_SEARCH_CACHE_TTL_SECONDS,
    DEFAULT_USER_AGENT,
    MAX_RESPONSE_BYTES,
    MAX_RETRY_AFTER_SEC,
    AcademicHttpClient,
    FetchResult,
    ProviderRecord,
    _parse_retry_after,
    cache_key_for_url,
    canonical_cache_url,
    clean_doi_for_schema,
    clean_pmcid,
    clean_pmid,
    is_cache_entry_fresh,
    make_citekey,
    make_source_id,
    split_author_name,
)
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    CslType,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    VorStatus,
)
from research_intel.schemas.common import (
    CliMessage,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
    utc_now_iso,
)

S2_API_BASE = "https://api.semanticscholar.org/graph/v1"
S2_PAPER_BATCH_URL = f"{S2_API_BASE}/paper/batch"
S2_PAPER_SEARCH_URL = f"{S2_API_BASE}/paper/search"
S2_BATCH_MAX_IDS = 500
S2_MIN_INTERVAL_SEC = 1.0
S2_NEGATIVE_CACHE_TTL_SEC = 3600.0

S2_DEFAULT_FIELDS = (
    "paperId,corpusId,externalIds,url,title,abstract,venue,publicationVenue,"
    "year,referenceCount,citationCount,isOpenAccess,openAccessPdf,"
    "publicationTypes,authors,journal"
)

_S2_KNOWN_PREFIXES: tuple[str, ...] = (
    "DOI:",
    "ARXIV:",
    "MAG:",
    "ACL:",
    "PMID:",
    "PMCID:",
    "CORPUSID:",
    "URL:",
)

_S2_TYPE_MAP: dict[str, CslType] = {
    "journalarticle": "article-journal",
    "review": "article-journal",
    "conference": "paper-conference",
    "book": "book",
    "booksection": "chapter",
    "study": "article-journal",
    "clinicaltrial": "article-journal",
    "metaanalysis": "article-journal",
    "dataset": "dataset",
    "editorial": "article-journal",
    "lettersandcomments": "article-journal",
}


def get_s2_api_key() -> SecretStr | None:
    """Read ``S2_API_KEY`` from environment wrapped in ``pydantic.SecretStr``."""
    raw = (os.environ.get("S2_API_KEY") or "").strip()
    return SecretStr(raw) if raw else None


class S2Pacer:
    """Thread-safe single-concurrency 1 req/s pacer for Semantic Scholar Graph API."""

    def __init__(
        self,
        min_interval_sec: float = S2_MIN_INTERVAL_SEC,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        if min_interval_sec < S2_MIN_INTERVAL_SEC:
            raise ValueError(
                f"Semantic Scholar min_interval_sec must be >= {S2_MIN_INTERVAL_SEC}s "
                f"(ADR-010); got {min_interval_sec!r}."
            )
        self.min_interval_sec = float(min_interval_sec)
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._lock = threading.Lock()
        self._last_request_at: float | None = None
        self.total_slept_sec: float = 0.0

    def wait_if_needed(self, *, sleep_fn: Callable[[float], None] | None = None) -> float:
        with self._lock:
            return self._wait_unlocked(sleep_fn=sleep_fn)

    def _wait_unlocked(self, *, sleep_fn: Callable[[float], None] | None = None) -> float:
        now = self._clock()
        slept = 0.0
        if self._last_request_at is not None:
            elapsed = now - self._last_request_at
            remaining = self.min_interval_sec - elapsed
            if remaining > 0:
                (sleep_fn or self._sleep_fn or time.sleep)(remaining)
                slept = remaining
                self.total_slept_sec += slept
                now = self._clock()
        self._last_request_at = now
        return slept

    @contextmanager
    def request_slot(
        self,
        *,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> Generator[float, None, None]:
        with self._lock:
            slept = self._wait_unlocked(sleep_fn=sleep_fn)
            yield slept


_DEFAULT_S2_PACER = S2Pacer()


@dataclass
class S2BatchResult:
    """Structured result of ``fetch_papers_batch``."""

    requested_count: int
    resolved_count: int
    not_found_ids: list[str] = field(default_factory=list)
    chunks_sent: int = 0
    cache_hits: int = 0
    records: list[SourceRecord] = field(default_factory=list)
    saved_count: int = 0
    ok: bool = True
    exit_code: ExitCode = ExitCode.OK
    warnings: list[CliMessage] = field(default_factory=list)
    errors: list[CliMessage] = field(default_factory=list)
    telemetry: dict[str, Any] = field(default_factory=dict)
    provenance_event_id: str | None = None


@dataclass
class S2SearchResult:
    """Structured result of polite single-query ``search_papers`` fallback."""

    query: str
    total: int = 0
    records: list[SourceRecord] = field(default_factory=list)
    from_cache: bool = False
    saved_count: int = 0
    ok: bool = True
    exit_code: ExitCode = ExitCode.OK
    warnings: list[CliMessage] = field(default_factory=list)
    errors: list[CliMessage] = field(default_factory=list)
    telemetry: dict[str, Any] = field(default_factory=dict)
    provenance_event_id: str | None = None


def normalize_s2_paper_id(raw: str) -> str | None:
    """Normalize a paper identifier into Semantic Scholar's expected batch ID syntax."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    upper = cleaned.upper()
    for prefix in _S2_KNOWN_PREFIXES:
        if upper.startswith(prefix):
            val = cleaned[len(prefix) :].strip()
            if not val:
                return None
            if prefix == "DOI:":
                norm = normalize_doi(val)
                return f"DOI:{norm}" if norm else None
            if prefix == "CORPUSID:":
                return f"CorpusId:{val}"
            return f"{prefix}{val}"
    # Bare DOI or doi.org URL -> DOI:<normalized>
    norm_doi = clean_doi_for_schema(cleaned)
    if norm_doi:
        return f"DOI:{norm_doi}"
    return cleaned


def _canonical_fields(fields: str) -> str:
    parts = [p.strip() for p in fields.split(",") if p.strip()]
    deduped = sorted(set(parts))
    return ",".join(deduped) if deduped else S2_DEFAULT_FIELDS


def _paper_cache_key(fields_canonical: str, paper_id: str) -> str:
    """Compute an order-independent keyless per-paper SHA-256 cache key."""
    fingerprint = json.dumps(
        {
            "method": "POST",
            "url": S2_PAPER_BATCH_URL,
            "fields": fields_canonical,
            "id": paper_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()


def _paper_store_cache_key(fields_canonical: str) -> str:
    fingerprint = json.dumps(
        {
            "kind": "s2_paper_store",
            "method": "POST",
            "url": S2_PAPER_BATCH_URL,
            "fields": fields_canonical,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()


def _read_paper_cache_store(
    cache_dir: Path | None,
    fields_canonical: str,
    paper_ids: Sequence[str],
    *,
    ttl_seconds: float | None = DEFAULT_LOOKUP_CACHE_TTL_SECONDS,
) -> dict[str, tuple[bool, dict[str, Any] | None]]:
    """Read fresh per-paper cached entries keyed by normalized paper ID + canonical fields."""
    if cache_dir is None or not paper_ids:
        return {}
    store_path = cache_dir / f"{_paper_store_cache_key(fields_canonical)}.json"
    if not store_path.is_file():
        return {}
    try:
        raw_store = read_json(store_path)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw_store, dict):
        return {}
    entries = raw_store.get("entries")
    if not isinstance(entries, dict):
        return {}

    hits: dict[str, tuple[bool, dict[str, Any] | None]] = {}
    neg_ttl = (
        min(ttl_seconds, S2_NEGATIVE_CACHE_TTL_SEC)
        if ttl_seconds is not None
        else S2_NEGATIVE_CACHE_TTL_SEC
    )
    for pid in paper_ids:
        pkey = _paper_cache_key(fields_canonical, pid)
        entry = entries.get(pkey)
        if not isinstance(entry, dict):
            continue
        found = bool(entry.get("found", False))
        entry_ttl = ttl_seconds if found else neg_ttl
        if not is_cache_entry_fresh(entry, entry_ttl):
            continue
        body = entry.get("body")
        if found and isinstance(body, dict):
            hits[pid] = (True, body)
        elif not found:
            hits[pid] = (False, None)
    return hits


def _write_paper_cache_store(
    cache_dir: Path | None,
    fields_canonical: str,
    *,
    clean_url: str,
    updates: dict[str, dict[str, Any] | None],
    status_code: int = 200,
    extra_secrets: tuple[str, ...] = (),
) -> None:
    """Persist per-paper S2 batch responses atomically in one compact keyless cache store."""
    if cache_dir is None or not updates:
        return
    store_path = cache_dir / f"{_paper_store_cache_key(fields_canonical)}.json"
    store_path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = utc_now_iso()
    with workspace_file_lock(store_path):
        existing_entries: dict[str, Any] = {}
        if store_path.is_file():
            try:
                raw_existing = read_json(store_path)
                if isinstance(raw_existing, dict) and isinstance(raw_existing.get("entries"), dict):
                    existing_entries = dict(raw_existing["entries"])
            except (OSError, ValueError):
                existing_entries = {}
        for pid, body in updates.items():
            pkey = _paper_cache_key(fields_canonical, pid)
            existing_entries[pkey] = {
                "fetched_utc": now_iso,
                "found": isinstance(body, dict),
                "body": body if isinstance(body, dict) else None,
            }
        record = {
            "url": redact_secrets(clean_url, extra_secrets=extra_secrets),
            "method": "POST",
            "fetched_utc": now_iso,
            "status_code": status_code,
            "content_type": "json",
            "entries": existing_entries,
        }
        compact = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        write_text_utf8(store_path, compact, atomic=True)


def _read_cache_json(
    cache_dir: Path | None,
    key: str,
    *,
    ttl_seconds: float | None = DEFAULT_SEARCH_CACHE_TTL_SECONDS,
) -> Any | None:
    if cache_dir is None:
        return None
    path = cache_dir / f"{key}.json"
    if not path.is_file():
        return None
    try:
        cached = read_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(cached, dict):
        return None
    if not is_cache_entry_fresh(cached, ttl_seconds):
        return None
    if cached.get("content_type") == "json":
        return cached.get("body")
    return None


def _write_cache_json(
    cache_dir: Path | None,
    key: str,
    *,
    clean_url: str,
    method: str,
    payload: Any,
    status_code: int = 200,
    extra_secrets: tuple[str, ...] = (),
) -> None:
    if cache_dir is None:
        return
    path = cache_dir / f"{key}.json"
    record = {
        "url": redact_secrets(clean_url, extra_secrets=extra_secrets),
        "method": method,
        "fetched_utc": utc_now_iso(),
        "status_code": status_code,
        "content_type": "json",
        "body": payload,
    }
    compact = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    write_text_utf8(path, compact, atomic=True)


def _extract_secret_tuple(api_key: SecretStr | None) -> tuple[str, ...]:
    if api_key is None:
        return ()
    raw = api_key.get_secret_value().strip()
    return (raw,) if len(raw) >= 6 else ()


def _warn_stderr(message: str, *, extra_secrets: tuple[str, ...] = (), emit: bool = True) -> None:
    if not emit:
        return
    safe = redact_secrets(message, extra_secrets=extra_secrets)
    print(f"[research-intel warning] {safe}", file=sys.stderr)


def _normalize_pmcid_value(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return f"PMC{text}"
    return clean_pmcid(text)


def parse_s2_paper(item: dict[str, Any]) -> ProviderRecord | None:
    """Convert a Semantic Scholar paper JSON object into a normalized ``ProviderRecord``."""
    title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()
    if not title:
        return None

    raw_ext = item.get("externalIds")
    ext: dict[str, Any] = raw_ext if isinstance(raw_ext, dict) else {}
    doi = clean_doi_for_schema(ext.get("DOI"))
    arxiv_raw = ext.get("ArXiv")
    arxiv_id = str(arxiv_raw).strip() if arxiv_raw else None
    pmid = clean_pmid(ext.get("PubMed"))
    pmcid = _normalize_pmcid_value(ext.get("PubMedCentral"))

    authors: list[CslAuthor] = []
    for raw_author in item.get("authors") or []:
        if isinstance(raw_author, dict):
            name = str(raw_author.get("name") or "").strip()
            if name:
                authors.append(split_author_name(name))
        elif isinstance(raw_author, str) and raw_author.strip():
            authors.append(split_author_name(raw_author))

    year_raw = item.get("year")
    year = (
        int(year_raw)
        if isinstance(year_raw, str) and year_raw.isdigit()
        else (year_raw if isinstance(year_raw, int) else None)
    )

    raw_journal = item.get("journal")
    journal: dict[str, Any] = raw_journal if isinstance(raw_journal, dict) else {}
    raw_pub_venue = item.get("publicationVenue")
    pub_venue: dict[str, Any] = raw_pub_venue if isinstance(raw_pub_venue, dict) else {}
    venue = (
        str(journal.get("name") or pub_venue.get("name") or item.get("venue") or "").strip()
        or None
    )
    volume = journal.get("volume")
    pages = str(journal.get("pages") or "").strip() or None

    pub_types = item.get("publicationTypes") or []
    csl_type: CslType = "article-journal"
    for pt in pub_types if isinstance(pub_types, list) else []:
        mapped = _S2_TYPE_MAP.get(re.sub(r"[^a-z]+", "", str(pt).lower()))
        if mapped:
            csl_type = mapped
            break

    is_preprint = bool(arxiv_id and not doi and csl_type == "article-journal")
    vor_status: VorStatus = (
        "preprint_only"
        if is_preprint
        else ("vor" if csl_type in ("article-journal", "paper-conference") else "not_applicable")
    )
    is_journal = csl_type in ("article-journal", "paper-conference")
    peer_reviewed: bool | None = False if is_preprint else (True if is_journal else None)

    raw_oa_pdf = item.get("openAccessPdf")
    oa_pdf_obj: dict[str, Any] = raw_oa_pdf if isinstance(raw_oa_pdf, dict) else {}
    oa_pdf_url = str(oa_pdf_obj.get("url") or "").strip() or None

    abstract_raw = item.get("abstract")
    abstract = (
        re.sub(r"\s+", " ", abstract_raw).strip()
        if isinstance(abstract_raw, str) and abstract_raw.strip()
        else None
    )

    url = str(item.get("url") or "").strip() or (f"https://doi.org/{doi}" if doi else None)

    return ProviderRecord(
        provider="semantic_scholar",
        title=title,
        year=year,
        authors=authors,
        venue=venue,
        csl_type=csl_type,
        volume=volume,
        page=pages,
        doi=doi,
        url=url,
        abstract=abstract,
        pmid=pmid,
        pmcid=pmcid,
        arxiv_id=arxiv_id,
        oa_pdf_url=oa_pdf_url,
        is_preprint=is_preprint,
        vor_status=vor_status,
        peer_reviewed=peer_reviewed,
        cited_by_count=item.get("citationCount")
        if isinstance(item.get("citationCount"), int)
        else None,
    )


def s2_paper_to_source_record(
    item: dict[str, Any],
    *,
    existing_citekeys: set[str] | None = None,
) -> SourceRecord | None:
    """Convert a Semantic Scholar paper JSON dict into a schema-valid ``SourceRecord``."""
    rec = parse_s2_paper(item)
    if rec is None:
        return None

    s2_paper_id = str(item.get("paperId") or "").strip() or None
    first_author = (
        (rec.authors[0].family or rec.authors[0].literal or rec.authors[0].given)
        if rec.authors
        else None
    )
    explicit_id = (
        f"s2-{s2_paper_id[:24]}"
        if (s2_paper_id and not rec.doi and not rec.arxiv_id)
        else None
    )
    source_id = make_source_id(
        doi=rec.doi,
        arxiv_id=rec.arxiv_id,
        title=rec.title,
        year=rec.year,
        first_author=first_author,
        explicit_id=explicit_id,
    )
    citekey = make_citekey(rec.authors, rec.year, rec.title, existing=existing_citekeys)
    evidence_tier = (
        EvidenceTier.L2_ABSTRACT_ONLY if rec.abstract else EvidenceTier.L3_METADATA_CITED
    )

    tags = ["semantic_scholar"]
    if rec.is_preprint:
        tags.append("preprint")

    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type=rec.csl_type,
            title=rec.title,
            author=rec.authors or None,
            issued=CslIssued(date_parts=[[rec.year]]) if rec.year else None,
            container_title=rec.venue,
            volume=rec.volume,
            page=rec.page,
            DOI=rec.doi,
            URL=rec.url,
            abstract=rec.abstract,
        ),
        identifiers=SourceIdentifiers(
            doi=rec.doi,
            s2_paper_id=s2_paper_id,
            pmid=rec.pmid,
            pmcid=rec.pmcid,
            arxiv_id=rec.arxiv_id,
        ),
        evidence_tier=evidence_tier,
        lifecycle_status="candidate",
        verification=SourceVerification(
            status=VerificationStatus.PARTIAL,
            retraction_status="unchecked",
            vor_status=rec.vor_status,
            peer_reviewed=rec.peer_reviewed,
            sources_consulted=["semantic_scholar"],
        ),
        files=SourceFiles(
            oa_pdf_url=rec.oa_pdf_url,
            ingest_method="abstract_only" if rec.abstract else "metadata_only",
        ),
        tags=tags,
    )


def _save_s2_records(ws: Workspace, records: list[SourceRecord]) -> int:
    with ws.update_catalog() as catalog:
        existing_s2_ids = {
            s.identifiers.s2_paper_id for s in catalog.sources if s.identifiers.s2_paper_id
        }
        saved = 0
        for rec in records:
            dup = (
                catalog.get_by_doi(rec.identifiers.doi)
                if rec.identifiers.doi
                else catalog.get_by_id(rec.source_id)
            )
            if dup is not None:
                continue
            if rec.identifiers.s2_paper_id and rec.identifiers.s2_paper_id in existing_s2_ids:
                continue
            catalog.upsert(rec)
            if rec.identifiers.s2_paper_id:
                existing_s2_ids.add(rec.identifiers.s2_paper_id)
            saved += 1
        return saved


def _make_pooled_s2_client(
    *,
    timeout: float = 20.0,
    user_agent: str = DEFAULT_USER_AGENT,
) -> httpx.Client:
    return build_pinned_httpx_client(
        allow_loopback=False,
        timeout=timeout,
        follow_redirects=False,
        limits=httpx.Limits(
            max_connections=10,
            max_keepalive_connections=5,
            keepalive_expiry=30.0,
        ),
        headers={"User-Agent": user_agent},
        trust_env=False,
    )


def _execute_s2_request(
    *,
    method: str,
    url: str,
    params: dict[str, Any],
    json_body: dict[str, Any] | None,
    api_key: SecretStr | None,
    http: AcademicHttpClient | None,
    httpx_client: httpx.Client | None,
    pacer: S2Pacer,
    max_retries: int = 3,
    backoff_base: float = 0.5,
    timeout: float = 20.0,
    emit_stderr_warnings: bool = True,
) -> FetchResult:
    """Execute a paced S2 HTTP request sending ``S2_API_KEY`` strictly in ``x-api-key``."""
    # Ensure no api_key parameter can ever enter URL query parameters
    safe_params = {
        k: v for k, v in params.items() if k.lower() not in {"api_key", "apikey", "x-api-key"}
    }
    wire_url = canonical_cache_url(str(httpx.URL(url, params=safe_params)))

    user_agent = http.user_agent if http is not None else DEFAULT_USER_AGENT
    raw_sleep_fn = http.sleep_fn if http is not None else pacer._sleep_fn

    def _bounded_sleep(delay: float) -> None:
        (raw_sleep_fn or time.sleep)(min(max(0.0, float(delay)), MAX_RETRY_AFTER_SEC))

    req_headers: dict[str, str] = {
        "User-Agent": user_agent,
        "Accept": "application/json",
    }
    if json_body is not None:
        req_headers["Content-Type"] = "application/json"

    extra_secrets = _extract_secret_tuple(api_key)
    if api_key is not None:
        token = api_key.get_secret_value().strip()
        if token:
            req_headers["x-api-key"] = token

    own_client = False
    client: httpx.Client
    if httpx_client is not None:
        client = httpx_client
    elif http is not None:
        client = http._client
    else:
        client = _make_pooled_s2_client(timeout=timeout, user_agent=user_agent)
        own_client = True

    last_result: FetchResult | None = None
    try:
        for attempt in range(max(1, max_retries)):
            with pacer.request_slot(sleep_fn=raw_sleep_fn):
                try:
                    stream_kwargs: dict[str, Any] = {
                        "headers": req_headers,
                        "follow_redirects": False,
                    }
                    if method.upper() == "POST":
                        stream_kwargs["json"] = json_body
                    with client.stream(method.upper(), wire_url, **stream_kwargs) as resp:
                        status = resp.status_code
                        resp_headers = resp.headers
                        chunks: list[bytes] = []
                        total_bytes = 0
                        for chunk in resp.iter_bytes():
                            total_bytes += len(chunk)
                            if total_bytes > MAX_RESPONSE_BYTES:
                                raise ValueError(
                                    f"Semantic Scholar response exceeded max size "
                                    f"({MAX_RESPONSE_BYTES} bytes)."
                                )
                            chunks.append(chunk)
                        raw_body = b"".join(chunks)
                except SsrfBlockedError as exc:
                    safe_err = redact_secrets(str(exc), extra_secrets=extra_secrets)
                    _warn_stderr(
                        f"Semantic Scholar {method} {wire_url} -> {safe_err}",
                        extra_secrets=extra_secrets,
                        emit=emit_stderr_warnings,
                    )
                    return FetchResult(
                        status_code=None,
                        payload=None,
                        not_found=False,
                        transient_error=False,
                        error_message=safe_err,
                        url=wire_url,
                    )
                except ValueError as exc:
                    safe_err = redact_secrets(str(exc), extra_secrets=extra_secrets)
                    _warn_stderr(
                        f"Semantic Scholar {method} {wire_url} -> {safe_err}",
                        extra_secrets=extra_secrets,
                        emit=emit_stderr_warnings,
                    )
                    return FetchResult(
                        status_code=None,
                        payload=None,
                        transient_error=True,
                        error_message=safe_err,
                        url=wire_url,
                    )
                except (httpx.TimeoutException, httpx.TransportError, OSError) as exc:
                    safe_err = redact_secrets(
                        f"{type(exc).__name__}: {exc}",
                        extra_secrets=extra_secrets,
                    )
                    last_result = FetchResult(
                        status_code=None,
                        payload=None,
                        transient_error=True,
                        error_message=safe_err,
                        url=wire_url,
                    )
                    if attempt < max_retries - 1:
                        _bounded_sleep(backoff_base * (2**attempt))
                        continue
                    _warn_stderr(
                        f"Semantic Scholar {method} {wire_url} -> {safe_err}",
                        extra_secrets=extra_secrets,
                        emit=emit_stderr_warnings,
                    )
                    return last_result

            if 300 <= status < 400:
                msg = redact_secrets(
                    f"HTTP {status} redirect blocked for {wire_url} (x-api-key SSRF protection).",
                    extra_secrets=extra_secrets,
                )
                _warn_stderr(msg, extra_secrets=extra_secrets, emit=emit_stderr_warnings)
                return FetchResult(
                    status_code=status,
                    payload=None,
                    not_found=False,
                    transient_error=False,
                    error_message=msg,
                    url=wire_url,
                )

            if status in (404, 410):
                return FetchResult(
                    status_code=status,
                    payload=None,
                    not_found=True,
                    transient_error=False,
                    error_message=f"HTTP {status} for {wire_url}",
                    url=wire_url,
                )

            resp_text = raw_body.decode("utf-8", errors="replace")
            if status == 429 or 500 <= status < 600:
                retry_after = _parse_retry_after(resp_headers.get("Retry-After"))
                delay = (
                    retry_after
                    if retry_after is not None
                    else min(backoff_base * (2**attempt), MAX_RETRY_AFTER_SEC)
                )
                body_snippet = redact_secrets(resp_text[:160], extra_secrets=extra_secrets)
                msg = redact_secrets(
                    f"HTTP {status} (transient) for {wire_url}: {body_snippet}".strip(": "),
                    extra_secrets=extra_secrets,
                )
                last_result = FetchResult(
                    status_code=status,
                    payload=None,
                    transient_error=True,
                    error_message=msg,
                    url=wire_url,
                )
                if attempt < max_retries - 1:
                    _bounded_sleep(delay)
                    continue
                _warn_stderr(msg, extra_secrets=extra_secrets, emit=emit_stderr_warnings)
                return last_result

            if status < 200 or status >= 300:
                body_snippet = redact_secrets(resp_text[:200], extra_secrets=extra_secrets)
                msg = redact_secrets(
                    f"HTTP {status} for {wire_url}: {body_snippet}".strip(": "),
                    extra_secrets=extra_secrets,
                )
                _warn_stderr(msg, extra_secrets=extra_secrets, emit=emit_stderr_warnings)
                return FetchResult(
                    status_code=status,
                    payload=None,
                    not_found=False,
                    transient_error=status in (401, 403, 408),
                    error_message=msg,
                    url=wire_url,
                )

            try:
                payload = json.loads(resp_text)
            except (json.JSONDecodeError, ValueError) as exc:
                safe_err = redact_secrets(
                    f"Invalid JSON from Semantic Scholar: {exc}",
                    extra_secrets=extra_secrets,
                )
                _warn_stderr(safe_err, extra_secrets=extra_secrets, emit=emit_stderr_warnings)
                return FetchResult(
                    status_code=status,
                    payload=None,
                    transient_error=True,
                    error_message=safe_err,
                    url=wire_url,
                )

            return FetchResult(
                status_code=status,
                payload=payload,
                not_found=False,
                transient_error=False,
                from_cache=False,
                url=wire_url,
            )
    finally:
        if own_client:
            client.close()

    return last_result or FetchResult(
        status_code=None,
        payload=None,
        transient_error=True,
        error_message=f"Exhausted retries for {wire_url}",
        url=wire_url,
    )


def fetch_papers_batch(
    paper_ids: Sequence[str],
    *,
    fields: str = S2_DEFAULT_FIELDS,
    chunk_size: int = S2_BATCH_MAX_IDS,
    ws: Workspace | None = None,
    save: bool = False,
    http: AcademicHttpClient | None = None,
    httpx_client: httpx.Client | None = None,
    api_key: SecretStr | None = None,
    pacer: S2Pacer | None = None,
    cache_dir: Path | None = None,
    use_cache: bool = True,
    cache_ttl_seconds: float | None = None,
    max_retries: int = 3,
    emit_stderr_warnings: bool = True,
) -> S2BatchResult:
    """Fetch up to N papers via chunked ``POST /graph/v1/paper/batch`` (max 500 IDs/chunk)."""
    normalized_ids: list[str] = []
    seen: set[str] = set()
    for raw_id in paper_ids:
        norm = normalize_s2_paper_id(str(raw_id))
        if norm and norm not in seen:
            seen.add(norm)
            normalized_ids.append(norm)

    if not normalized_ids:
        raise ValueError("Provide at least one valid paper ID for Semantic Scholar batch lookup.")

    effective_chunk_size = max(1, min(int(chunk_size), S2_BATCH_MAX_IDS))
    canonical_fields = _canonical_fields(fields)
    secret = api_key if api_key is not None else get_s2_api_key()
    extra_secrets = _extract_secret_tuple(secret)

    resolved_cache_dir = (
        Path(cache_dir)
        if cache_dir is not None
        else (
            ws.cache_dir
            if ws is not None
            else (http.cache_dir if http is not None else None)
        )
    )
    effective_ttl = (
        float(cache_ttl_seconds)
        if cache_ttl_seconds is not None
        else (
            http.cache_ttl_seconds
            if (http is not None and http.cache_ttl_seconds is not None)
            else DEFAULT_LOOKUP_CACHE_TTL_SECONDS
        )
    )
    active_pacer = pacer if pacer is not None else _DEFAULT_S2_PACER

    existing_citekeys: set[str] = set()
    if ws is not None:
        existing_citekeys = {s.citekey for s in ws.load_catalog().sources}

    records: list[SourceRecord] = []
    not_found_ids: list[str] = []
    warnings: list[CliMessage] = []
    errors: list[CliMessage] = []
    chunks_sent = 0
    chunks_succeeded = 0

    clean_batch_url = canonical_cache_url(
        str(httpx.URL(S2_PAPER_BATCH_URL, params={"fields": canonical_fields}))
    )

    # Order-independent per-paper cache lookup with fetched_utc TTL expiry
    cached_hits: dict[str, tuple[bool, dict[str, Any] | None]] = {}
    if use_cache:
        cached_hits = _read_paper_cache_store(
            resolved_cache_dir,
            canonical_fields,
            normalized_ids,
            ttl_seconds=effective_ttl,
        )

    cache_hits = len(cached_hits)
    resolved_payloads: dict[str, dict[str, Any] | None] = {
        pid: body for pid, (_, body) in cached_hits.items()
    }
    missing_ids = [pid for pid in normalized_ids if pid not in cached_hits]
    cache_updates: dict[str, dict[str, Any] | None] = {}

    if missing_ids:
        own_pooled_client = httpx_client is None and http is None
        pooled_client: httpx.Client | None = (
            _make_pooled_s2_client(user_agent=DEFAULT_USER_AGENT)
            if own_pooled_client
            else httpx_client
        )
        try:
            for start in range(0, len(missing_ids), effective_chunk_size):
                chunk = missing_ids[start : start + effective_chunk_size]
                chunks_sent += 1
                res = _execute_s2_request(
                    method="POST",
                    url=S2_PAPER_BATCH_URL,
                    params={"fields": canonical_fields},
                    json_body={"ids": chunk},
                    api_key=secret,
                    http=http,
                    httpx_client=pooled_client,
                    pacer=active_pacer,
                    max_retries=max_retries,
                    emit_stderr_warnings=emit_stderr_warnings,
                )
                if not res.ok or not isinstance(res.payload, list):
                    errors.append(
                        CliMessage(
                            code="S2_BATCH_FAILED",
                            message=redact_secrets(
                                res.error_message
                                or f"Semantic Scholar batch chunk failed (HTTP {res.status_code}).",
                                extra_secrets=extra_secrets,
                            ),
                        )
                    )
                    continue

                chunks_succeeded += 1
                chunk_payload = res.payload
                for idx, req_id in enumerate(chunk):
                    raw_item = chunk_payload[idx] if idx < len(chunk_payload) else None
                    item_dict = raw_item if isinstance(raw_item, dict) else None
                    resolved_payloads[req_id] = item_dict
                    if use_cache:
                        cache_updates[req_id] = item_dict
        finally:
            if own_pooled_client and pooled_client is not None:
                pooled_client.close()

        if use_cache and cache_updates:
            _write_paper_cache_store(
                resolved_cache_dir,
                canonical_fields,
                clean_url=clean_batch_url,
                updates=cache_updates,
                status_code=200,
                extra_secrets=extra_secrets,
            )

    if cache_hits == 0 and chunks_succeeded == 0 and errors:
        return S2BatchResult(
            requested_count=len(normalized_ids),
            resolved_count=0,
            not_found_ids=not_found_ids,
            chunks_sent=chunks_sent,
            cache_hits=cache_hits,
            records=[],
            saved_count=0,
            ok=False,
            exit_code=ExitCode.TRANSIENT_ERROR,
            warnings=warnings,
            errors=errors,
            telemetry={
                "provider": "semantic_scholar",
                "key_configured": secret is not None,
                "chunks_sent": chunks_sent,
                "cache_hits": cache_hits,
                "paper_cache_hits": cache_hits,
                "chunk_size": effective_chunk_size,
                "min_interval_sec": active_pacer.min_interval_sec,
            },
        )

    for req_id in normalized_ids:
        if req_id not in resolved_payloads:
            continue
        raw_item = resolved_payloads[req_id]
        if not isinstance(raw_item, dict):
            not_found_ids.append(req_id)
            continue
        sr = s2_paper_to_source_record(raw_item, existing_citekeys=existing_citekeys)
        if sr is None:
            not_found_ids.append(req_id)
        else:
            records.append(sr)

    if errors:
        warnings.append(
            CliMessage(
                code="S2_PARTIAL_BATCH_FAILURE",
                message=f"{len(errors)} batch chunk(s) failed while {chunks_succeeded} succeeded.",
            )
        )
        for chunk_err in errors:
            warnings.append(
                CliMessage(
                    code="S2_PARTIAL_CHUNK_ERROR",
                    message=chunk_err.message,
                )
            )

    saved_count = 0
    if save and ws is not None and records:
        saved_count = _save_s2_records(ws, records)

    prov_id: str | None = None
    if ws is not None:
        param_hash = sha256_bytes(
            json.dumps(
                {
                    "provider": "semantic_scholar",
                    "endpoint": "paper/batch",
                    "ids_count": len(normalized_ids),
                    "fields": canonical_fields,
                },
                sort_keys=True,
            ).encode("utf-8")
        )
        ev = record_event(
            ws,
            activity_type="api_discovery",
            tool_name="ri tr-discover s2-batch",
            parameters_sha256=param_hash,
            generated_entity_ids=[r.source_id for r in records] if save else [],
            llm_involved=False,
            disclosure_category="none",
            human_verified=False,
            summary_note=redact_secrets(
                f"Semantic Scholar batch lookup: requested={len(normalized_ids)}, "
                f"resolved={len(records)}, not_found={len(not_found_ids)}, "
                f"chunks_sent={chunks_sent}, cache_hits={cache_hits}, saved={saved_count}.",
                extra_secrets=extra_secrets,
            )[:480],
        )
        prov_id = ev.prov_id

    return S2BatchResult(
        requested_count=len(normalized_ids),
        resolved_count=len(records),
        not_found_ids=not_found_ids,
        chunks_sent=chunks_sent,
        cache_hits=cache_hits,
        records=records,
        saved_count=saved_count,
        ok=True,
        exit_code=ExitCode.OK,
        warnings=warnings,
        errors=[],
        telemetry={
            "provider": "semantic_scholar",
            "key_configured": secret is not None,
            "chunks_sent": chunks_sent,
            "cache_hits": cache_hits,
            "paper_cache_hits": cache_hits,
            "chunk_size": effective_chunk_size,
            "min_interval_sec": active_pacer.min_interval_sec,
            "total_slept_sec": round(active_pacer.total_slept_sec, 4),
            "partial_error_count": len(errors),
        },
        provenance_event_id=prov_id,
    )


def search_papers(
    query: str,
    *,
    limit: int = 10,
    fields: str = S2_DEFAULT_FIELDS,
    ws: Workspace | None = None,
    save: bool = False,
    http: AcademicHttpClient | None = None,
    httpx_client: httpx.Client | None = None,
    api_key: SecretStr | None = None,
    pacer: S2Pacer | None = None,
    cache_dir: Path | None = None,
    use_cache: bool = True,
    cache_ttl_seconds: float | None = None,
    max_retries: int = 3,
    emit_stderr_warnings: bool = True,
) -> S2SearchResult:
    """Polite single-query Semantic Scholar ``GET /graph/v1/paper/search`` fallback."""
    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValueError("Semantic Scholar search query must not be empty.")

    bounded_limit = max(1, min(int(limit), 100))
    canonical_fields = _canonical_fields(fields)
    secret = api_key if api_key is not None else get_s2_api_key()
    extra_secrets = _extract_secret_tuple(secret)

    resolved_cache_dir = (
        Path(cache_dir)
        if cache_dir is not None
        else (
            ws.cache_dir
            if ws is not None
            else (http.cache_dir if http is not None else None)
        )
    )
    effective_ttl = (
        float(cache_ttl_seconds)
        if cache_ttl_seconds is not None
        else (
            http.cache_ttl_seconds
            if (http is not None and http.cache_ttl_seconds is not None)
            else DEFAULT_SEARCH_CACHE_TTL_SECONDS
        )
    )
    active_pacer = pacer if pacer is not None else _DEFAULT_S2_PACER

    params = {
        "query": cleaned_query,
        "limit": str(bounded_limit),
        "fields": canonical_fields,
    }
    clean_url = canonical_cache_url(str(httpx.URL(S2_PAPER_SEARCH_URL, params=params)))
    cache_key = cache_key_for_url(clean_url)

    payload: Any | None = None
    from_cache = False
    if use_cache:
        payload = _read_cache_json(resolved_cache_dir, cache_key, ttl_seconds=effective_ttl)
        if payload is not None:
            from_cache = True

    if payload is None:
        res = _execute_s2_request(
            method="GET",
            url=S2_PAPER_SEARCH_URL,
            params=params,
            json_body=None,
            api_key=secret,
            http=http,
            httpx_client=httpx_client,
            pacer=active_pacer,
            max_retries=max_retries,
            emit_stderr_warnings=emit_stderr_warnings,
        )
        if not res.ok or not isinstance(res.payload, dict):
            return S2SearchResult(
                query=cleaned_query,
                ok=False,
                exit_code=ExitCode.TRANSIENT_ERROR,
                errors=[
                    CliMessage(
                        code="S2_SEARCH_FAILED",
                        message=redact_secrets(
                            res.error_message
                            or f"Semantic Scholar search failed (HTTP {res.status_code}).",
                            extra_secrets=extra_secrets,
                        ),
                    )
                ],
                telemetry={
                    "provider": "semantic_scholar",
                    "key_configured": secret is not None,
                    "from_cache": False,
                },
            )
        payload = res.payload
        if use_cache:
            _write_cache_json(
                resolved_cache_dir,
                cache_key,
                clean_url=clean_url,
                method="GET",
                payload=payload,
                status_code=res.status_code or 200,
                extra_secrets=extra_secrets,
            )

    existing_citekeys: set[str] = set()
    if ws is not None:
        existing_citekeys = {s.citekey for s in ws.load_catalog().sources}

    records: list[SourceRecord] = []
    for raw in payload.get("data") or []:
        if isinstance(raw, dict):
            sr = s2_paper_to_source_record(raw, existing_citekeys=existing_citekeys)
            if sr is not None:
                records.append(sr)
        if len(records) >= bounded_limit:
            break

    total = int(payload.get("total", len(records)))
    saved_count = 0
    if save and ws is not None and records:
        saved_count = _save_s2_records(ws, records)

    prov_id: str | None = None
    if ws is not None:
        ev = record_event(
            ws,
            activity_type="api_discovery",
            tool_name="research_intel.discovery.semantic_scholar:search_semantic_scholar",
            generated_entity_ids=[r.source_id for r in records] if save else [],
            llm_involved=False,
            disclosure_category="none",
            human_verified=False,
            summary_note=redact_secrets(
                f"Semantic Scholar search '{cleaned_query[:80]}': {len(records)} candidates "
                f"(from_cache={from_cache}, saved={saved_count}).",
                extra_secrets=extra_secrets,
            )[:480],
        )
        prov_id = ev.prov_id

    return S2SearchResult(
        query=cleaned_query,
        total=total,
        records=records,
        from_cache=from_cache,
        saved_count=saved_count,
        ok=True,
        exit_code=ExitCode.OK,
        telemetry={
            "provider": "semantic_scholar",
            "key_configured": secret is not None,
            "from_cache": from_cache,
            "min_interval_sec": active_pacer.min_interval_sec,
        },
        provenance_event_id=prov_id,
    )
