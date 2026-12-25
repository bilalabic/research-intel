"""TR Dizin official JSON client (strict pacing + fail-closed breaker) and CSV/XLSX importer.

Implements v2.0 Turkish academic ecosystem policy (ADR-010, ADR-012):
- Official JSON endpoint ``https://search.trdizin.gov.tr/api/defaultSearch/publication/``.
- Strict polite pacing (``min_interval_sec >= 2.0``) with single-concurrency lock.
- Canonical keyless disk caching under ``.research/cache/``.
- Fail-closed circuit breaker that opens immediately on HTTP ``403`` or ``429`` (zero retry
  storm) and returns ``ExitCode.TRANSIENT_ERROR (3)`` with offline CSV/XLSX import guidance.
- Offline ``.csv`` and ``.xlsx`` export importer mapping TR Dizin exports into verified-candidate
  CSL-JSON ``SourceRecord`` objects.
"""

from __future__ import annotations

import csv
import io
import json
import re
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import openpyxl

from research_intel.core.io_utils import (
    read_json,
    read_text_utf8,
    sha256_bytes,
    sha256_file,
    workspace_file_lock,
    write_text_utf8,
)
from research_intel.core.provenance import record_event
from research_intel.core.security import redact_secrets, validate_ooxml_zip
from research_intel.core.text import fold_tr
from research_intel.core.workspace import Workspace
from research_intel.discovery.http_client import (
    DEFAULT_SEARCH_CACHE_TTL_SECONDS,
    DEFAULT_USER_AGENT,
    AcademicHttpClient,
    FetchResult,
    cache_key_for_url,
    canonical_cache_url,
    clean_doi_for_schema,
    is_cache_entry_fresh,
    make_citekey,
    make_source_id,
    split_author_name,
)
from research_intel.schemas.catalog import (
    AuthoritySource,
    CslAuthor,
    CslIssued,
    CslItem,
    CslType,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    UserAttestation,
)
from research_intel.schemas.common import (
    CliMessage,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
    utc_now_iso,
)

TRDIZIN_API_URL = "https://search.trdizin.gov.tr/api/defaultSearch/publication/"
TRDIZIN_MIN_INTERVAL_SEC = 2.0
TRDIZIN_DEFAULT_COOLDOWN_SEC = 300.0
TRDIZIN_REMEDIATION_OFFLINE = (
    "TR Dizin rate-limited or blocked automated access. Export results manually from "
    "https://search.trdizin.gov.tr/ as CSV or XLSX and run: "
    "'ri tr-discover trdizin-import --input <export.csv|export.xlsx> --save'."
)

_YEAR_RE = re.compile(r"\b(1[89][0-9]{2}|20[0-9]{2})\b")

_TRDIZIN_TYPE_MAP: dict[str, CslType] = {
    "research_article": "article-journal",
    "research": "article-journal",
    "article": "article-journal",
    "arastirma": "article-journal",
    "arastirma makalesi": "article-journal",
    "makale": "article-journal",
    "review": "article-journal",
    "derleme": "article-journal",
    "case_report": "article-journal",
    "olgu sunumu": "article-journal",
    "short_communication": "article-journal",
    "proceedings": "paper-conference",
    "conference": "paper-conference",
    "bildiri": "paper-conference",
    "book": "book",
    "kitap": "book",
    "chapter": "chapter",
    "kitap bolumu": "chapter",
    "thesis": "thesis",
    "tez": "thesis",
    "report": "report",
    "rapor": "report",
    "project": "report",
    "proje": "report",
}

_LANG_MAP: dict[str, str] = {
    "tur": "tr",
    "tr": "tr",
    "turkish": "tr",
    "turkce": "tr",
    "eng": "en",
    "en": "en",
    "english": "en",
    "ingilizce": "en",
    "deu": "de",
    "ger": "de",
    "fra": "fr",
    "fre": "fr",
}

_CSV_HEADER_ALIASES: dict[str, str] = {
    "id": "trdizin_id",
    "trdizin id": "trdizin_id",
    "tr dizin id": "trdizin_id",
    "trdizin_id": "trdizin_id",
    "yayin id": "trdizin_id",
    "publication id": "trdizin_id",
    "kayit no": "trdizin_id",
    "baslik": "title",
    "makale basligi": "title",
    "yayin basligi": "title",
    "yayin adi": "title",
    "tr baslik": "title",
    "title": "title",
    "publication title": "title",
    "article title": "title",
    "en baslik": "title_alt",
    "english title": "title_alt",
    "yazar": "authors",
    "yazarlar": "authors",
    "yazar adi": "authors",
    "author": "authors",
    "authors": "authors",
    "yil": "year",
    "yayin yili": "year",
    "year": "year",
    "publication year": "year",
    "date": "year",
    "tarih": "year",
    "dergi": "venue",
    "dergi adi": "venue",
    "yayin yeri": "venue",
    "journal": "venue",
    "journal name": "venue",
    "container title": "venue",
    "container-title": "venue",
    "venue": "venue",
    "cilt": "volume",
    "volume": "volume",
    "sayi": "issue",
    "issue": "issue",
    "number": "issue",
    "sayfa": "page",
    "sayfalar": "page",
    "sayfa araligi": "page",
    "pages": "page",
    "page": "page",
    "baslangic sayfasi": "begin_page",
    "begin page": "begin_page",
    "start page": "begin_page",
    "bitis sayfasi": "end_page",
    "end page": "end_page",
    "doi": "doi",
    "oz": "abstract",
    "ozet": "abstract",
    "tr oz": "abstract",
    "tr ozet": "abstract",
    "abstract": "abstract",
    "en abstract": "abstract_alt",
    "dil": "language",
    "yayin dili": "language",
    "language": "language",
    "tur": "pub_type",
    "yayin turu": "pub_type",
    "type": "pub_type",
    "publication type": "pub_type",
    "document type": "pub_type",
    "url": "url",
    "link": "url",
    "baglanti": "url",
    "issn": "issn",
}


class TrDizinPacer:
    """Single-concurrency strict pacer enforcing ``min_interval_sec >= 2.0`` for TR Dizin."""

    def __init__(
        self,
        min_interval_sec: float = TRDIZIN_MIN_INTERVAL_SEC,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        if min_interval_sec < TRDIZIN_MIN_INTERVAL_SEC:
            raise ValueError(
                f"TR Dizin min_interval_sec must be >= {TRDIZIN_MIN_INTERVAL_SEC}s "
                f"(ADR-010); got {min_interval_sec!r}."
            )
        self.min_interval_sec = float(min_interval_sec)
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._lock = threading.Lock()
        self._last_request_at: float | None = None
        self.total_slept_sec: float = 0.0

    def wait_if_needed(self) -> float:
        """Wait under the pacer so consecutive live calls are spaced by ``>= 2.0s``."""
        with self._lock:
            return self._wait_unlocked()

    def _wait_unlocked(self) -> float:
        now = self._clock()
        slept = 0.0
        if self._last_request_at is not None:
            elapsed = now - self._last_request_at
            remaining = self.min_interval_sec - elapsed
            if remaining > 0:
                (self._sleep_fn or time.sleep)(remaining)
                slept = remaining
                self.total_slept_sec += slept
                now = self._clock()
        self._last_request_at = now
        return slept

    @contextmanager
    def request_slot(self) -> Generator[float, None, None]:
        """Serialize live HTTP requests (single concurrency) and enforce pacing."""
        with self._lock:
            slept = self._wait_unlocked()
            yield slept


class TrDizinCircuitBreaker:
    """Fail-closed circuit breaker that trips immediately on HTTP ``403`` or ``429``."""

    def __init__(
        self,
        *,
        cooldown_sec: float = TRDIZIN_DEFAULT_COOLDOWN_SEC,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cooldown_sec = max(0.0, float(cooldown_sec))
        self._clock = clock
        self._lock = threading.Lock()
        self._is_open = False
        self._opened_at: float | None = None
        self.last_status_code: int | None = None
        self.reason: str | None = None

    @property
    def is_open(self) -> bool:
        with self._lock:
            if not self._is_open:
                return False
            if self._opened_at is not None and self.cooldown_sec > 0:
                if (self._clock() - self._opened_at) >= self.cooldown_sec:
                    self._is_open = False
                    self._opened_at = None
                    return False
            return True

    def trip(self, status_code: int, reason: str) -> None:
        """Open the breaker immediately (fail-closed)."""
        with self._lock:
            self._is_open = True
            self._opened_at = self._clock()
            self.last_status_code = status_code
            self.reason = reason

    def reset(self) -> None:
        """Reset the circuit breaker to closed state."""
        with self._lock:
            self._is_open = False
            self._opened_at = None
            self.last_status_code = None
            self.reason = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_open": self.is_open,
            "last_status_code": self.last_status_code,
            "reason": self.reason,
            "cooldown_sec": self.cooldown_sec,
        }


# Process-level default pacer and breaker (single concurrency & shared circuit state).
_DEFAULT_PACER = TrDizinPacer()
_DEFAULT_BREAKER = TrDizinCircuitBreaker()


@dataclass
class TrDizinSearchResult:
    """Structured result of ``search_trdizin``."""

    query: str
    records: list[SourceRecord] = field(default_factory=list)
    total_hits: int = 0
    ok: bool = True
    exit_code: ExitCode = ExitCode.OK
    circuit_open: bool = False
    from_cache: bool = False
    saved_count: int = 0
    warnings: list[CliMessage] = field(default_factory=list)
    errors: list[CliMessage] = field(default_factory=list)
    telemetry: dict[str, Any] = field(default_factory=dict)
    provenance_event_id: str | None = None


@dataclass
class TrDizinImportResult:
    """Structured result of ``import_trdizin_export``."""

    input_path: str
    detected_format: str
    records: list[SourceRecord] = field(default_factory=list)
    saved_count: int = 0
    warnings: list[CliMessage] = field(default_factory=list)
    provenance_event_id: str | None = None


def _collapse_ws(text: Any) -> str:
    if text is None:
        return ""
    return re.sub(r"\s+", " ", str(text)).strip()


def _parse_year(raw: Any) -> int | None:
    if isinstance(raw, int):
        return raw if 1800 <= raw <= 2100 else None
    text = _collapse_ws(raw)
    if not text:
        return None
    m = _YEAR_RE.search(text)
    return int(m.group(1)) if m else None


def _normalize_language(raw: Any) -> str | None:
    key = fold_tr(_collapse_ws(raw), ascii_fold=True)
    if not key:
        return None
    return _LANG_MAP.get(key, key[:8])


def _map_pub_type(raw: Any) -> CslType:
    key = fold_tr(_collapse_ws(raw), ascii_fold=True)
    if not key:
        return "article-journal"
    if key in _TRDIZIN_TYPE_MAP:
        return _TRDIZIN_TYPE_MAP[key]
    for token, mapped in _TRDIZIN_TYPE_MAP.items():
        if token in key:
            return mapped
    return "article-journal"


def _parse_author_list(raw: Any) -> list[CslAuthor]:
    authors: list[CslAuthor] = []
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict):
                full = _collapse_ws(
                    entry.get("inOrderName") or entry.get("name") or entry.get("fullName")
                )
                first = _collapse_ws(entry.get("firstName") or entry.get("given"))
                last = _collapse_ws(entry.get("lastName") or entry.get("family"))
                if last:
                    authors.append(CslAuthor(family=last, given=first or None))
                elif full:
                    authors.append(split_author_name(full))
            elif isinstance(entry, str) and entry.strip():
                authors.append(split_author_name(entry))
        return authors

    text = _collapse_ws(raw)
    if not text:
        return []
    if ";" in text or "|" in text:
        parts = re.split(r"[;|]+", text)
    elif re.search(r"\s+(?:and|ve)\s+", text, flags=re.IGNORECASE):
        parts = re.split(r"\s+(?:and|ve)\s+", text, flags=re.IGNORECASE)
    else:
        # Single author or comma-separated "Surname, Given"
        parts = [text]
    for part in parts:
        cleaned = part.strip()
        if cleaned:
            authors.append(split_author_name(cleaned))
    return authors


def _format_pages(
    pages: Any = None,
    begin_page: Any = None,
    end_page: Any = None,
) -> str | None:
    p = _collapse_ws(pages)
    if p:
        return p
    b = _collapse_ws(begin_page)
    e = _collapse_ws(end_page)
    if b and e and b != e:
        return f"{b}-{e}"
    return b or e or None


def _extract_title_and_abstract(src: dict[str, Any]) -> tuple[str, str | None, str | None]:
    """Extract primary title, abstract, and language from a TR Dizin JSON item."""
    title = _collapse_ws(src.get("title") or src.get("publicationTitle"))
    abstract = _collapse_ws(src.get("abstract")) or None
    lang = _normalize_language(src.get("language"))

    abstracts_list = src.get("abstracts")
    if isinstance(abstracts_list, list) and abstracts_list:
        preferred: dict[str, Any] | None = None
        fallback: dict[str, Any] | None = None
        for item in abstracts_list:
            if not isinstance(item, dict):
                continue
            item_title = _collapse_ws(item.get("title"))
            item_abs = _collapse_ws(item.get("abstract"))
            item_lang = _normalize_language(item.get("language"))
            if fallback is None and (item_title or item_abs):
                fallback = item
            if item_lang == "tr" and (item_title or item_abs):
                preferred = item
                break
        chosen = preferred or fallback
        if chosen is not None:
            if not title:
                title = _collapse_ws(chosen.get("title"))
            if not abstract:
                abstract = _collapse_ws(chosen.get("abstract")) or None
            if not lang:
                lang = _normalize_language(chosen.get("language"))
        # If primary block lacked abstract, look for any non-empty abstract in sibling block
        if not abstract:
            for item in abstracts_list:
                if isinstance(item, dict):
                    cand_abs = _collapse_ws(item.get("abstract"))
                    if cand_abs:
                        abstract = cand_abs
                        break
    return title, abstract, lang


def _build_trdizin_source_record(
    *,
    trdizin_id: str | None,
    title: str,
    authors: list[CslAuthor],
    year: int | None,
    venue: str | None,
    volume: str | int | None,
    issue: str | int | None,
    page: str | None,
    doi: str | None,
    abstract: str | None,
    language: str | None,
    url: str | None,
    csl_type: CslType,
    existing_citekeys: set[str] | None,
    sources_consulted: list[AuthoritySource],
    tags: list[str],
    user_attestation: UserAttestation | None = None,
) -> SourceRecord:
    clean_doi = clean_doi_for_schema(doi)
    first_author = (
        (authors[0].family or authors[0].literal or authors[0].given) if authors else None
    )
    explicit_id = f"trdizin-{trdizin_id}" if (trdizin_id and not clean_doi) else None
    source_id = make_source_id(
        doi=clean_doi,
        title=title,
        year=year,
        first_author=first_author,
        explicit_id=explicit_id,
    )
    citekey = make_citekey(authors, year, title, existing=existing_citekeys)
    resolved_url = (
        url
        or (f"https://doi.org/{clean_doi}" if clean_doi else None)
        or (f"https://search.trdizin.gov.tr/tr/yayin/detay/{trdizin_id}" if trdizin_id else None)
    )
    evidence_tier = (
        EvidenceTier.L2_ABSTRACT_ONLY if abstract else EvidenceTier.L3_METADATA_CITED
    )
    is_journal = csl_type in ("article-journal", "paper-conference")

    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type=csl_type,
            title=title,
            author=authors or None,
            issued=CslIssued(date_parts=[[year]]) if year else None,
            container_title=venue,
            volume=volume,
            issue=issue,
            page=page,
            DOI=clean_doi,
            URL=resolved_url,
            language=language,
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(
            doi=clean_doi,
            trdizin_id=trdizin_id,
        ),
        evidence_tier=evidence_tier,
        user_attestation=user_attestation,
        lifecycle_status="candidate",
        verification=SourceVerification(
            status=VerificationStatus.PARTIAL,
            retraction_status="unchecked",
            vor_status="vor" if is_journal else "not_applicable",
            peer_reviewed=True if is_journal else None,
            sources_consulted=sources_consulted,
        ),
        files=SourceFiles(
            ingest_method="abstract_only" if abstract else "metadata_only",
        ),
        tags=tags,
    )


def parse_trdizin_hit(
    raw: dict[str, Any],
    *,
    existing_citekeys: set[str] | None = None,
) -> SourceRecord | None:
    """Convert a TR Dizin JSON search hit into a schema-valid ``SourceRecord``."""
    src = raw.get("_source") if isinstance(raw.get("_source"), dict) else raw
    if not isinstance(src, dict):
        return None

    title, abstract, lang = _extract_title_and_abstract(src)
    if not title:
        return None

    raw_id = src.get("id") or raw.get("_id") or src.get("publicationId")
    trdizin_id = _collapse_ws(raw_id) or None

    journal_obj = src.get("journal")
    venue: str | None = None
    if isinstance(journal_obj, dict):
        venue = _collapse_ws(journal_obj.get("name") or journal_obj.get("title")) or None
    elif isinstance(journal_obj, str) and journal_obj.strip():
        venue = _collapse_ws(journal_obj)
    if not venue:
        venue = _collapse_ws(src.get("journalName") or src.get("venue")) or None

    authors = _parse_author_list(src.get("authors"))
    year = _parse_year(src.get("publicationYear") or src.get("year"))
    page = _format_pages(src.get("pages"), src.get("beginPage"), src.get("endPage"))
    volume = _collapse_ws(src.get("volume")) or None
    issue = _collapse_ws(src.get("issue")) or None
    doi = _collapse_ws(src.get("doi")) or None
    url = _collapse_ws(src.get("url") or src.get("trdizinLink")) or None
    csl_type = _map_pub_type(src.get("publicationType") or src.get("type"))

    return _build_trdizin_source_record(
        trdizin_id=trdizin_id,
        title=title,
        authors=authors,
        year=year,
        venue=venue,
        volume=volume,
        issue=issue,
        page=page,
        doi=doi,
        abstract=abstract,
        language=lang or "tr",
        url=url,
        csl_type=csl_type,
        existing_citekeys=existing_citekeys,
        sources_consulted=["tr_dizin"],
        tags=["tr_dizin"],
    )


def _extract_trdizin_hits(payload: Any) -> tuple[list[dict[str, Any]], int]:
    if not isinstance(payload, dict):
        return [], 0
    hits_block = payload.get("hits")
    if isinstance(hits_block, dict):
        raw_hits = hits_block.get("hits") or []
        total_raw = hits_block.get("total")
        if isinstance(total_raw, dict):
            total = int(total_raw.get("value", len(raw_hits)))
        elif isinstance(total_raw, int):
            total = total_raw
        else:
            total = len(raw_hits)
        return [h for h in raw_hits if isinstance(h, dict)], total
    if isinstance(hits_block, list):
        items = [h for h in hits_block if isinstance(h, dict)]
        return items, int(payload.get("total", len(items)))
    for key in ("publications", "data", "results"):
        val = payload.get(key)
        if isinstance(val, list):
            items = [h for h in val if isinstance(h, dict)]
            return items, int(payload.get("total", len(items)))
    return [], 0


def _read_trdizin_cache(
    cache_dir: Path | None,
    clean_url: str,
    *,
    ttl_seconds: float | None = DEFAULT_SEARCH_CACHE_TTL_SECONDS,
) -> Any | None:
    if cache_dir is None:
        return None
    cache_path = cache_dir / f"{cache_key_for_url(clean_url)}.json"
    if not cache_path.is_file():
        return None
    try:
        cached = read_json(cache_path)
    except (OSError, ValueError):
        return None
    if not isinstance(cached, dict):
        return None
    if not is_cache_entry_fresh(cached, ttl_seconds):
        return None
    if cached.get("content_type") == "json":
        return cached.get("body")
    return None


def _write_trdizin_cache(
    cache_dir: Path | None,
    clean_url: str,
    payload: Any,
    *,
    status_code: int = 200,
) -> None:
    if cache_dir is None:
        return
    cache_path = cache_dir / f"{cache_key_for_url(clean_url)}.json"
    record = {
        "url": redact_secrets(clean_url),
        "fetched_utc": utc_now_iso(),
        "status_code": status_code,
        "content_type": "json",
        "body": payload,
    }
    compact = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    write_text_utf8(cache_path, compact)


def _save_records_to_workspace(ws: Workspace, records: list[SourceRecord]) -> int:
    with workspace_file_lock(ws.catalog_path):
        catalog = ws.load_catalog()
        existing_trdizin_ids = {
            s.identifiers.trdizin_id for s in catalog.sources if s.identifiers.trdizin_id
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
            if rec.identifiers.trdizin_id and rec.identifiers.trdizin_id in existing_trdizin_ids:
                continue
            catalog.upsert(rec)
            if rec.identifiers.trdizin_id:
                existing_trdizin_ids.add(rec.identifiers.trdizin_id)
            saved += 1
        ws.save_catalog(catalog)
        return saved


def _fetch_trdizin_live(
    clean_url: str,
    *,
    http: AcademicHttpClient | None,
    httpx_client: httpx.Client | None,
    pacer: TrDizinPacer,
    breaker: TrDizinCircuitBreaker,
    timeout: float = 20.0,
) -> FetchResult:
    """Execute a single strictly-paced live GET with SSRF/size caps & 403/429 circuit breaker."""
    if breaker.is_open:
        return FetchResult(
            status_code=breaker.last_status_code,
            payload=None,
            transient_error=True,
            error_message=(
                f"TR Dizin circuit breaker is open (last HTTP {breaker.last_status_code}): "
                f"{breaker.reason or 'rate limited/blocked'}."
            ),
            url=clean_url,
        )

    own_http = False
    active_http: AcademicHttpClient
    user_agent = DEFAULT_USER_AGENT
    if httpx_client is not None:
        active_http = AcademicHttpClient(
            client=httpx_client,
            timeout=timeout,
            max_retries=1,
            use_cache=False,
            emit_stderr_warnings=False,
        )
    elif http is not None:
        active_http = http
        user_agent = http.user_agent
    else:
        active_http = AcademicHttpClient(
            timeout=timeout,
            max_retries=1,
            use_cache=False,
            emit_stderr_warnings=False,
        )
        own_http = True

    try:
        with pacer.request_slot():
            if breaker.is_open:
                return FetchResult(
                    status_code=breaker.last_status_code,
                    payload=None,
                    transient_error=True,
                    error_message="TR Dizin circuit breaker opened prior to request.",
                    url=clean_url,
                )
            try:
                status, _resp_headers, raw_body = active_http._get_with_safe_redirects(
                    clean_url,
                    {
                        "User-Agent": user_agent,
                        "Accept": "application/json",
                    },
                )
            except ValueError as exc:
                return FetchResult(
                    status_code=None,
                    payload=None,
                    not_found=False,
                    transient_error=False,
                    error_message=redact_secrets(str(exc)),
                    url=clean_url,
                )
            except (httpx.TimeoutException, httpx.TransportError, OSError) as exc:
                return FetchResult(
                    status_code=None,
                    payload=None,
                    transient_error=True,
                    error_message=redact_secrets(f"{type(exc).__name__}: {exc}"),
                    url=clean_url,
                )
    finally:
        if own_http:
            active_http.close()

    if status in (403, 429):
        reason = f"HTTP {status} from TR Dizin API ({clean_url})"
        breaker.trip(status, reason)
        return FetchResult(
            status_code=status,
            payload=None,
            transient_error=True,
            error_message=reason,
            url=clean_url,
        )

    if status in (404, 410):
        return FetchResult(
            status_code=status,
            payload=None,
            not_found=True,
            transient_error=False,
            error_message=f"HTTP {status} for {clean_url}",
            url=clean_url,
        )

    if status < 200 or status >= 300:
        return FetchResult(
            status_code=status,
            payload=None,
            transient_error=True,
            error_message=redact_secrets(f"HTTP {status} from TR Dizin API"),
            url=clean_url,
        )

    try:
        payload = json.loads(raw_body.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, ValueError) as exc:
        return FetchResult(
            status_code=status,
            payload=None,
            transient_error=True,
            error_message=f"Invalid JSON from TR Dizin API: {exc}",
            url=clean_url,
        )

    return FetchResult(
        status_code=status,
        payload=payload,
        not_found=False,
        transient_error=False,
        from_cache=False,
        url=clean_url,
    )


def search_trdizin(
    query: str,
    *,
    limit: int = 20,
    page: int = 1,
    order: str = "relevance-DESC",
    ws: Workspace | None = None,
    save: bool = False,
    http: AcademicHttpClient | None = None,
    httpx_client: httpx.Client | None = None,
    pacer: TrDizinPacer | None = None,
    breaker: TrDizinCircuitBreaker | None = None,
    cache_dir: Path | None = None,
    use_cache: bool = True,
    cache_ttl_seconds: float | None = None,
) -> TrDizinSearchResult:
    """Query TR Dizin official JSON API with strict ``>=2.0s`` pacing & fail-closed breaker."""
    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValueError("TR Dizin search query must not be empty.")

    bounded_limit = max(1, min(int(limit), 100))
    bounded_page = max(1, int(page))

    active_pacer = pacer or _DEFAULT_PACER
    active_breaker = breaker or _DEFAULT_BREAKER
    resolved_cache_dir = (
        Path(cache_dir)
        if cache_dir is not None
        else (
            ws.cache_dir
            if ws is not None
            else (http.cache_dir if http is not None else None)
        )
    )
    resolved_ttl = (
        float(cache_ttl_seconds)
        if cache_ttl_seconds is not None
        else (
            http.cache_ttl_seconds
            if http is not None and http.cache_ttl_seconds is not None
            else DEFAULT_SEARCH_CACHE_TTL_SECONDS
        )
    )

    params = {
        "q": cleaned_query,
        "order": order,
        "page": str(bounded_page),
        "limit": str(bounded_limit),
    }
    raw_url = str(httpx.URL(TRDIZIN_API_URL, params=params))
    clean_url = canonical_cache_url(raw_url)

    payload: Any | None = None
    from_cache = False
    if use_cache:
        payload = _read_trdizin_cache(resolved_cache_dir, clean_url, ttl_seconds=resolved_ttl)
        if payload is not None:
            from_cache = True

    if payload is None:
        fetch_res = _fetch_trdizin_live(
            clean_url,
            http=http,
            httpx_client=httpx_client,
            pacer=active_pacer,
            breaker=active_breaker,
        )
        if not fetch_res.ok:
            circuit_tripped = active_breaker.is_open or fetch_res.status_code in (403, 429)
            is_security_block = not fetch_res.transient_error and not fetch_res.not_found
            if circuit_tripped:
                err_code = "TRDIZIN_CIRCUIT_OPEN"
                err_exit = ExitCode.TRANSIENT_ERROR
            elif is_security_block:
                err_code = "TRDIZIN_SECURITY_BLOCKED"
                err_exit = ExitCode.USAGE_ERROR
            else:
                err_code = "TRDIZIN_UNAVAILABLE"
                err_exit = ExitCode.TRANSIENT_ERROR
            err_msg = CliMessage(
                code=err_code,
                message=redact_secrets(
                    fetch_res.error_message or "TR Dizin API request failed."
                ),
                remediation=TRDIZIN_REMEDIATION_OFFLINE,
                details={
                    "status_code": fetch_res.status_code,
                    "circuit_open": circuit_tripped,
                },
            )
            return TrDizinSearchResult(
                query=cleaned_query,
                records=[],
                total_hits=0,
                ok=False,
                exit_code=err_exit,
                circuit_open=circuit_tripped,
                from_cache=False,
                saved_count=0,
                errors=[err_msg],
                telemetry={
                    "provider": "tr_dizin",
                    "from_cache": False,
                    "min_interval_sec": active_pacer.min_interval_sec,
                    "circuit_breaker": active_breaker.to_dict(),
                },
            )
        payload = fetch_res.payload
        if use_cache:
            _write_trdizin_cache(
                resolved_cache_dir,
                clean_url,
                payload,
                status_code=fetch_res.status_code or 200,
            )

    existing_citekeys: set[str] = set()
    if ws is not None:
        existing_citekeys = {s.citekey for s in ws.load_catalog().sources}

    raw_hits, total_hits = _extract_trdizin_hits(payload)
    records: list[SourceRecord] = []
    for hit in raw_hits:
        parsed = parse_trdizin_hit(hit, existing_citekeys=existing_citekeys)
        if parsed is not None:
            records.append(parsed)
        if len(records) >= bounded_limit:
            break

    saved_count = 0
    if save and ws is not None:
        saved_count = _save_records_to_workspace(ws, records)

    prov_id: str | None = None
    if ws is not None:
        param_hash = sha256_bytes(
            json.dumps(
                {
                    "provider": "tr_dizin",
                    "query": cleaned_query,
                    "page": bounded_page,
                    "limit": bounded_limit,
                },
                sort_keys=True,
            ).encode("utf-8")
        )
        ev = record_event(
            ws,
            activity_type="api_discovery",
            tool_name="ri tr-discover trdizin",
            parameters_sha256=param_hash,
            generated_entity_ids=[r.source_id for r in records] if save else [],
            llm_involved=False,
            disclosure_category="none",
            human_verified=False,
            summary_note=redact_secrets(
                f"TR Dizin search '{cleaned_query[:80]}': {len(records)} candidates "
                f"(total_hits={total_hits}, from_cache={from_cache}, saved={saved_count})."
            )[:480],
        )
        prov_id = ev.prov_id

    return TrDizinSearchResult(
        query=cleaned_query,
        records=records,
        total_hits=total_hits,
        ok=True,
        exit_code=ExitCode.OK,
        circuit_open=False,
        from_cache=from_cache,
        saved_count=saved_count,
        telemetry={
            "provider": "tr_dizin",
            "from_cache": from_cache,
            "min_interval_sec": active_pacer.min_interval_sec,
            "total_slept_sec": round(active_pacer.total_slept_sec, 4),
            "circuit_breaker": active_breaker.to_dict(),
        },
        provenance_event_id=prov_id,
    )


def _normalize_row_dict(raw_row: dict[str, Any]) -> dict[str, str]:
    mapped: dict[str, str] = {}
    for raw_key, raw_val in raw_row.items():
        if raw_key is None:
            continue
        norm_key = re.sub(r"[^a-z0-9_-]+", " ", fold_tr(str(raw_key), ascii_fold=True)).strip()
        canonical = _CSV_HEADER_ALIASES.get(norm_key)
        if not canonical:
            continue
        val_str = _collapse_ws(raw_val)
        if val_str and canonical not in mapped:
            mapped[canonical] = val_str
    return mapped


def _load_csv_rows(path: Path) -> list[dict[str, str]]:
    text = read_text_utf8(path)
    if not text.strip():
        return []
    sample = text[:4096]
    delimiter = ","
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        first_line = text.splitlines()[0] if text.splitlines() else ""
        if first_line.count(";") > first_line.count(","):
            delimiter = ";"
        elif first_line.count("\t") > first_line.count(","):
            delimiter = "\t"
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    return [_normalize_row_dict(dict(row)) for row in reader]


def _load_xlsx_rows(path: Path) -> list[dict[str, str]]:
    validate_ooxml_zip(path)
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = wb.active
        if sheet is None:
            return []
        rows_iter = sheet.iter_rows(values_only=True)
        headers: list[str] | None = None
        out: list[dict[str, str]] = []
        for row in rows_iter:
            if headers is None:
                if any(cell is not None and str(cell).strip() for cell in row):
                    headers = [str(cell).strip() if cell is not None else "" for cell in row]
                continue
            if not any(cell is not None and str(cell).strip() for cell in row):
                continue
            raw_dict = {
                headers[idx]: row[idx]
                for idx in range(min(len(headers), len(row)))
                if headers[idx]
            }
            out.append(_normalize_row_dict(raw_dict))
        return out
    finally:
        wb.close()


def import_trdizin_export(
    input_path: Path | str,
    *,
    ws: Workspace | None = None,
    save: bool = False,
    attested_by: str = "researcher",
    notes: str | None = None,
) -> TrDizinImportResult:
    """Import an offline TR Dizin CSV or XLSX export into CSL-JSON ``SourceRecord`` candidates."""
    path = Path(input_path)
    if not path.is_file():
        raise FileNotFoundError(f"TR Dizin export file not found: {path}")

    ext = path.suffix.lower()
    if ext == ".csv":
        detected_format = "csv"
        rows = _load_csv_rows(path)
    elif ext == ".xlsx":
        detected_format = "xlsx"
        rows = _load_xlsx_rows(path)
    else:
        raise ValueError(
            f"Unsupported TR Dizin export extension {ext!r}; expected '.csv' or '.xlsx'."
        )

    existing_citekeys: set[str] = set()
    if ws is not None:
        existing_citekeys = {s.citekey for s in ws.load_catalog().sources}

    records: list[SourceRecord] = []
    warnings: list[CliMessage] = []

    for row_idx, row in enumerate(rows, start=2):
        title = row.get("title") or row.get("title_alt") or ""
        if not title:
            warnings.append(
                CliMessage(
                    code="SKIPPED_UNTITLED_ROW",
                    message=f"Skipped row {row_idx} in {path.name}: missing publication title.",
                )
            )
            continue

        abstract = row.get("abstract") or row.get("abstract_alt") or None
        csl_type = _map_pub_type(row.get("pub_type"))
        attest: UserAttestation | None = None
        if not abstract:
            attest = UserAttestation(
                attested_by=attested_by,
                reason="institutional_report" if csl_type == "report" else "paywalled_paper",
                notes=(
                    notes or f"Offline TR Dizin {detected_format.upper()} export import."
                )[:500],
            )

        rec = _build_trdizin_source_record(
            trdizin_id=row.get("trdizin_id"),
            title=title,
            authors=_parse_author_list(row.get("authors")),
            year=_parse_year(row.get("year")),
            venue=row.get("venue"),
            volume=row.get("volume"),
            issue=row.get("issue"),
            page=_format_pages(row.get("page"), row.get("begin_page"), row.get("end_page")),
            doi=row.get("doi"),
            abstract=abstract,
            language=_normalize_language(row.get("language")) or "tr",
            url=row.get("url"),
            csl_type=csl_type,
            existing_citekeys=existing_citekeys,
            sources_consulted=["tr_dizin", "manual_hitl"],
            tags=["tr_dizin", "offline_import", f"import_{detected_format}"],
            user_attestation=attest,
        )
        records.append(rec)

    saved_count = 0
    if save and ws is not None:
        saved_count = _save_records_to_workspace(ws, records)

    prov_id: str | None = None
    if ws is not None:
        ev = record_event(
            ws,
            activity_type="api_discovery",
            tool_name="ri tr-discover trdizin-import",
            generated_entity_ids=[r.source_id for r in records] if save else [],
            input_sha256=sha256_file(path),
            llm_involved=False,
            disclosure_category="none",
            human_verified=True,
            summary_note=redact_secrets(
                f"Imported {len(records)} TR Dizin {detected_format.upper()} candidate(s) "
                f"from {path.name} (saved={saved_count})."
            )[:480],
        )
        prov_id = ev.prov_id

    return TrDizinImportResult(
        input_path=str(path),
        detected_format=detected_format,
        records=records,
        saved_count=saved_count,
        warnings=warnings,
        provenance_event_id=prov_id,
    )
