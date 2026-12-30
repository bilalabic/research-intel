"""Resilient keyless-cached HTTP client, OpenAlex telemetry, and shared provider records.

Implements v2.0 secret hygiene (ADR-010, ADR-012 / BUG-02 fix):
- ``OPENALEX_API_KEY`` is loaded via ``pydantic.SecretStr`` and transmitted ONLY in the
  ``Authorization: Bearer <key>`` header — never in URLs, never in ``.research/cache/*.json``,
  and never in ``stderr`` or logs.
- Disk cache keys are computed strictly from the canonical keyless URL via
  ``core.security.sanitize_url()``, guaranteeing cache-key invariance across key rotation.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import ssl
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpcore
import httpx
from pydantic import SecretStr

from research_intel import __version__
from research_intel.core.io_utils import atomic_replace, read_json, write_text_utf8
from research_intel.core.security import (
    is_mocked_httpx_client,
    redact_secrets,
    resolve_and_validate_public_ips,
    sanitize_url,
    validate_public_http_url,
)
from research_intel.core.text import fold_tr, norm_words, normalize_doi
from research_intel.schemas.catalog import (
    AuthoritySource,
    CslAuthor,
    CslIssued,
    CslItem,
    CslType,
    RetractionStatus,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    VorStatus,
)
from research_intel.schemas.common import DOI_PATTERN, EvidenceTier, utc_now_iso

DEFAULT_USER_AGENT = f"research-intel/{__version__} (https://research-intel.local)"
MAX_RETRY_AFTER_SEC: float = 60.0
MAX_RESPONSE_BYTES: int = 25 * 1024 * 1024  # 25 MiB streaming cap
MAX_REDIRECT_HOPS: int = 5
DEFAULT_LOOKUP_CACHE_TTL_SECONDS: float = 7.0 * 24.0 * 3600.0  # 7 days
DEFAULT_SEARCH_CACHE_TTL_SECONDS: float = 24.0 * 3600.0  # 24 hours
DEFAULT_NEGATIVE_CACHE_TTL_SECONDS: float = 3600.0  # 1 hour for 404/410 misses
DEFAULT_MAX_CACHE_ENTRIES: int = 5000
DEFAULT_MAX_CACHE_BYTES: int = 100 * 1024 * 1024  # 100 MiB
_SENSITIVE_REDIRECT_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "zotero-api-key",
        "cookie",
        "set-cookie",
        "x-auth-token",
        "x-access-token",
        "private-token",
    }
)
_SECRET_HEADER_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "zotero-api-key",
        "cookie",
        "x-auth-token",
        "x-access-token",
        "private-token",
    }
)
_UNSAFE_RESPONSE_HEADERS: frozenset[str] = _SENSITIVE_REDIRECT_HEADERS
_DOI_RE = re.compile(DOI_PATTERN)
_DOI_PREFIX_HARDENED_RE = re.compile(
    r"^(?:https?://(?:(?:dx|www)\.)?doi\.org/|urn:doi:|doi:\s*)",
    re.IGNORECASE,
)
_PCT_ENCODED_RE = re.compile(r"%[0-9a-fA-F]{2}")
_OPENALEX_ID_RE = re.compile(r"(W[0-9]+)$")
_PMID_RE = re.compile(r"([0-9]+)$")
_PMCID_RE = re.compile(r"(PMC[0-9]+)", re.IGNORECASE)
_SHA256_CACHE_FILE_RE = re.compile(r"^[0-9a-f]{64}\.json$")

# OpenAlex 2026 usage-based credit estimates (USD per request; ADR-010)
OPENALEX_COST_PER_REQUEST: dict[str, float] = {
    "lookup": 0.0,
    "list": 0.0001,
    "search": 0.001,
    "pdf": 0.01,
    "grobid_xml": 0.01,
    "content": 0.01,
}


def get_openalex_api_key() -> SecretStr | None:
    """Read ``OPENALEX_API_KEY`` from environment wrapped in ``SecretStr``."""
    raw = (os.environ.get("OPENALEX_API_KEY") or "").strip()
    return SecretStr(raw) if raw else None


def canonical_cache_url(url: str) -> str:
    """Return a canonical keyless URL with sorted query parameters for cache indexing."""
    sanitized = sanitize_url(url)
    parts = urllib.parse.urlsplit(sanitized)
    if not parts.query:
        return sanitized
    pairs = sorted(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    query = urllib.parse.urlencode(pairs, doseq=True)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def cache_key_for_url(url: str) -> str:
    """Compute a deterministic SHA-256 hex key strictly from the canonical keyless URL."""
    clean = canonical_cache_url(url)
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()


def _parse_retry_after(header_value: str | None) -> float | None:
    """Parse HTTP ``Retry-After`` (seconds or HTTP-date) into bounded delay seconds."""
    if not header_value:
        return None
    stripped = header_value.strip()
    if not stripped:
        return None
    try:
        delay = float(stripped)
        if delay != delay:  # NaN
            return None
        return min(max(0.0, delay), MAX_RETRY_AFTER_SEC)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(stripped)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return min(max(0.0, delta), MAX_RETRY_AFTER_SEC)
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_int_header(headers: httpx.Headers, *names: str) -> int | None:
    for name in names:
        val = headers.get(name)
        if val is not None:
            try:
                return int(float(val.strip()))
            except ValueError:
                continue
    return None


@dataclass
class FetchResult:
    """Explicit structured HTTP response separating 404 from transient network/server errors."""

    status_code: int | None
    payload: Any
    not_found: bool = False
    transient_error: bool = False
    error_message: str | None = None
    from_cache: bool = False
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return (
            not self.not_found
            and not self.transient_error
            and self.payload is not None
            and (self.status_code is None or 200 <= self.status_code < 300)
        )


@dataclass
class OpenAlexTelemetry:
    """Usage, estimated cost, and rate-limit telemetry for OpenAlex requests."""

    requests_count: int = 0
    cache_hits: int = 0
    cost_usd_est: float = 0.0
    x_ratelimit_remaining: int | None = None
    key_configured: bool = False

    def record_request(
        self,
        *,
        cost_tier: str = "lookup",
        from_cache: bool = False,
        ratelimit_remaining: int | None = None,
        key_configured: bool = False,
    ) -> None:
        self.key_configured = self.key_configured or key_configured
        if from_cache:
            self.cache_hits += 1
            return
        self.requests_count += 1
        self.cost_usd_est = round(
            self.cost_usd_est + OPENALEX_COST_PER_REQUEST.get(cost_tier, 0.0001),
            6,
        )
        if ratelimit_remaining is not None:
            self.x_ratelimit_remaining = ratelimit_remaining

    def to_dict(self) -> dict[str, Any]:
        return {
            "requests_count": self.requests_count,
            "cache_hits": self.cache_hits,
            "cost_usd_est": self.cost_usd_est,
            "x_ratelimit_remaining": self.x_ratelimit_remaining,
            "key_configured": self.key_configured,
        }


def is_cache_entry_fresh(
    cached: dict[str, Any],
    ttl_seconds: float | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True if ``cached['fetched_utc']`` is within ``ttl_seconds`` of ``now``."""
    if ttl_seconds is None:
        return True
    if ttl_seconds <= 0:
        return False
    raw_ts = cached.get("fetched_utc")
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return False
    try:
        parsed = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    ref_now = now if now is not None else datetime.now(UTC)
    age_seconds = (ref_now - parsed).total_seconds()
    return age_seconds <= ttl_seconds


def _clean_cache_validator_header(
    raw: str | None,
    *,
    extra_secrets: tuple[str, ...] = (),
) -> str | None:
    """Normalize an HTTP cache validator header (``ETag`` / ``Last-Modified``) safely."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.replace("\r", "").replace("\n", "").strip()
    if not cleaned:
        return None
    safe = redact_secrets(cleaned[:512], extra_secrets=extra_secrets).strip()
    return safe or None


class PinnedPublicBackend(httpcore.SyncBackend):
    """``httpcore.SyncBackend`` enforcing single-lookup DNS validation and IP-pinned TCP connect.

    Eliminates DNS-rebinding TOCTOU (DNS #1 validation vs DNS #2 socket connect):
    - Resolves ``host`` once via ``resolve_and_validate_public_ips()`` inside ``connect_tcp()``.
    - Connects directly to the verified canonical IP literal(s) (no second hostname lookup).
    - ``httpcore.HTTPConnection._connect()`` still executes ``start_tls(..., server_hostname=...)``
      and sends ``Host: <origin.host>`` using the original hostname, preserving HTTPS SNI and
      certificate hostname verification.
    """

    def __init__(
        self,
        *,
        allow_loopback: bool = False,
        dns_resolver: Callable[..., Any] | None = None,
        inner_backend: httpcore.SyncBackend | None = None,
    ) -> None:
        super().__init__()
        self._allow_loopback = allow_loopback
        self._dns_resolver = dns_resolver
        self._inner_backend = inner_backend

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        verified_ips = resolve_and_validate_public_ips(
            host,
            port,
            allow_loopback=self._allow_loopback,
            dns_resolver=self._dns_resolver,
        )
        last_exc: Exception | None = None
        for ip_literal in verified_ips:
            try:
                if self._inner_backend is not None:
                    return self._inner_backend.connect_tcp(
                        host=ip_literal,
                        port=port,
                        timeout=timeout,
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                return super().connect_tcp(
                    host=ip_literal,
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
                continue
        assert last_exc is not None
        raise last_exc


_DEFAULT_HTTP_LIMITS = httpx.Limits(
    max_connections=20,
    max_keepalive_connections=10,
    keepalive_expiry=30.0,
)


class PinnedPublicTransport(httpx.HTTPTransport):
    """``httpx.HTTPTransport`` backed by ``httpcore.ConnectionPool`` with ``PinnedPublicBackend``.

    Keeps a real ``httpcore.ConnectionPool`` on ``self._pool`` so ``respx.mock`` interception,
    ``is_mocked_httpx_client()``, and pool limits work identically while live TCP sockets always
    connect to DNS-validated pinned IP literals with TLS SNI and ``Host`` headers preserved.
    """

    def __init__(
        self,
        *,
        verify: ssl.SSLContext | str | bool = True,
        cert: Any = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits | None = None,
        local_address: str | None = None,
        retries: int = 0,
        socket_options: Iterable[Any] | None = None,
        allow_loopback: bool = False,
        dns_resolver: Callable[..., Any] | None = None,
        network_backend: httpcore.SyncBackend | None = None,
    ) -> None:
        effective_limits = limits if limits is not None else _DEFAULT_HTTP_LIMITS
        self._pinned_backend = network_backend or PinnedPublicBackend(
            allow_loopback=allow_loopback,
            dns_resolver=dns_resolver,
        )
        super().__init__(
            verify=verify,
            cert=cert,
            trust_env=trust_env,
            http1=http1,
            http2=http2,
            limits=effective_limits,
            proxy=None,
            uds=None,
            local_address=local_address,
            retries=retries,
            socket_options=socket_options,
        )
        existing_pool: Any = getattr(self, "_pool", None)
        ssl_context = getattr(existing_pool, "_ssl_context", None)
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context,
            max_connections=effective_limits.max_connections,
            max_keepalive_connections=effective_limits.max_keepalive_connections,
            keepalive_expiry=effective_limits.keepalive_expiry,
            http1=http1,
            http2=http2,
            retries=retries,
            local_address=local_address,
            network_backend=self._pinned_backend,
            socket_options=socket_options,
        )


class AcademicHttpClient:
    """Synchronous ``httpx.Client`` wrapper with keyless disk cache, backoff, and secret hygiene."""

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        timeout: float = 20.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        sleep_fn: Callable[[float], None] | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        client: httpx.Client | None = None,
        use_cache: bool = True,
        cache_ttl_seconds: float | None = None,
        cache_negative: bool = True,
        negative_cache_ttl_seconds: float = DEFAULT_NEGATIVE_CACHE_TTL_SECONDS,
        max_cache_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
        max_cache_bytes: int = DEFAULT_MAX_CACHE_BYTES,
        jitter: bool = True,
        jitter_fn: Callable[[float, float], float] | None = None,
        emit_stderr_warnings: bool = True,
        max_redirects: int = MAX_REDIRECT_HOPS,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        check_dns: bool | None = None,
        dns_resolver: Callable[..., Any] | None = None,
        allow_loopback: bool = False,
    ) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self.backoff_base = backoff_base
        self.sleep_fn = sleep_fn
        self.user_agent = user_agent
        self.use_cache = use_cache
        self.cache_ttl_seconds = (
            float(cache_ttl_seconds) if cache_ttl_seconds is not None else None
        )
        self.cache_negative = bool(cache_negative)
        self.negative_cache_ttl_seconds = max(0.0, float(negative_cache_ttl_seconds))
        self.max_cache_entries = max(1, int(max_cache_entries))
        self.max_cache_bytes = max(1024, int(max_cache_bytes))
        self.jitter = bool(jitter)
        self._jitter_fn = jitter_fn
        self.emit_stderr_warnings = emit_stderr_warnings
        self.max_redirects = max(0, int(max_redirects))
        self.max_response_bytes = max(1024, int(max_response_bytes))
        self._dns_resolver = dns_resolver
        self._allow_loopback = bool(allow_loopback)
        self._owns_client = client is None
        if client is not None:
            self._client = client
        else:
            default_limits = httpx.Limits(
                max_connections=20,
                max_keepalive_connections=10,
                keepalive_expiry=30.0,
            )
            pinned_transport = PinnedPublicTransport(
                limits=default_limits,
                allow_loopback=self._allow_loopback,
                dns_resolver=dns_resolver,
            )
            self._client = httpx.Client(
                timeout=timeout,
                follow_redirects=False,
                transport=pinned_transport,
                headers={"User-Agent": user_agent},
            )
        self._check_dns_override = check_dns
        self.openalex_telemetry = OpenAlexTelemetry(
            key_configured=get_openalex_api_key() is not None
        )
        self.provider_requests: dict[str, int] = {}
        self._state_lock = threading.Lock()
        self._cache_lock = threading.Lock()

    def _uses_pinned_live_transport(self) -> bool:
        transport = getattr(self._client, "_transport", None)
        return isinstance(transport, PinnedPublicTransport) and not is_mocked_httpx_client(
            self._client
        )

    def _should_check_dns(self) -> bool:
        if self._uses_pinned_live_transport():
            # PinnedPublicBackend.connect_tcp resolves & validates DNS once on socket connect
            # (eliminating DNS #1 vs DNS #2 TOCTOU).
            return False
        if self._check_dns_override is not None:
            return self._check_dns_override
        if self._dns_resolver is not None:
            return True
        return not is_mocked_httpx_client(self._client)

    def _sleep(self, delay: float) -> None:
        (self.sleep_fn or time.sleep)(min(max(0.0, float(delay)), MAX_RETRY_AFTER_SEC))

    def _resolve_cache_ttl(
        self,
        cost_tier: str = "lookup",
        override: float | None = None,
    ) -> float:
        if override is not None:
            return float(override)
        if self.cache_ttl_seconds is not None:
            return self.cache_ttl_seconds
        if cost_tier in ("search", "list"):
            return DEFAULT_SEARCH_CACHE_TTL_SECONDS
        return DEFAULT_LOOKUP_CACHE_TTL_SECONDS

    def _compute_backoff(self, attempt: int, prev_delay: float) -> float:
        """Compute bounded exponential or decorrelated-jitter retry delay."""
        base = max(0.0, float(self.backoff_base))
        if base <= 0.0:
            return 0.0
        exp_delay = min(base * (2**attempt), MAX_RETRY_AFTER_SEC)
        if not self.jitter:
            return exp_delay
        upper = min(MAX_RETRY_AFTER_SEC, max(base, prev_delay * 3.0))
        raw = (self._jitter_fn or random.uniform)(base, upper)
        return min(max(0.0, float(raw)), MAX_RETRY_AFTER_SEC)

    def __enter__(self) -> AcademicHttpClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _warn(self, message: str, *, extra_secrets: tuple[str, ...] = ()) -> None:
        if not self.emit_stderr_warnings:
            return
        safe_msg = redact_secrets(message, extra_secrets=extra_secrets)
        print(f"[research-intel warning] {safe_msg}", file=sys.stderr)

    def _cache_file(self, url: str) -> Path | None:
        if self.cache_dir is None:
            return None
        key = cache_key_for_url(url)
        return self.cache_dir / f"{key}.json"

    @staticmethod
    def _negative_entry_status(cached: dict[str, Any]) -> int | None:
        neg_status = cached.get("negative_status")
        if isinstance(neg_status, int) and neg_status in (404, 410):
            return neg_status
        status_code = cached.get("status_code")
        if isinstance(status_code, int) and status_code in (404, 410):
            return status_code
        if bool(cached.get("negative")):
            return 404
        return None

    def _read_cache_record(
        self,
        url: str,
        expect_json: bool,
    ) -> tuple[Path, dict[str, Any]] | None:
        path = self._cache_file(url)
        if path is None or path.is_symlink() or not path.is_file():
            return None
        try:
            cached = read_json(path)
        except (OSError, ValueError):
            return None
        if not isinstance(cached, dict):
            return None
        if self._negative_entry_status(cached) is not None:
            return path, cached
        content_type = cached.get("content_type")
        if expect_json and content_type != "json":
            return None
        if not expect_json and content_type != "text":
            return None
        return path, cached

    @staticmethod
    def _extract_cached_payload(cached: dict[str, Any]) -> Any:
        if "body" in cached:
            return cached["body"]
        return cached.get("payload")

    def _read_cache(
        self,
        url: str,
        expect_json: bool,
        *,
        ttl_seconds: float | None = None,
        negative_ttl_seconds: float | None = None,
        allow_negative: bool = True,
    ) -> FetchResult | None:
        loaded = self._read_cache_record(url, expect_json)
        if loaded is None:
            return None
        path, cached = loaded
        neg_status = self._negative_entry_status(cached)
        if neg_status is not None:
            if not allow_negative:
                return None
            eff_neg_ttl = (
                float(negative_ttl_seconds)
                if negative_ttl_seconds is not None
                else self.negative_cache_ttl_seconds
            )
            if not is_cache_entry_fresh(cached, eff_neg_ttl):
                return None
            try:
                os.utime(path, None)
            except OSError:
                pass
            clean = str(cached.get("url") or canonical_cache_url(url))
            return FetchResult(
                status_code=neg_status,
                payload=None,
                not_found=True,
                transient_error=False,
                error_message=f"HTTP {neg_status} (cached) for {clean}",
                from_cache=True,
                url=clean,
            )

        effective_ttl = (
            ttl_seconds
            if ttl_seconds is not None
            else self._resolve_cache_ttl("lookup")
        )
        if not is_cache_entry_fresh(cached, effective_ttl):
            return None
        try:
            os.utime(path, None)
        except OSError:
            pass
        headers: dict[str, str] = {}
        raw_etag = cached.get("etag")
        if isinstance(raw_etag, str) and raw_etag.strip():
            headers["etag"] = raw_etag.strip()
        raw_lm = cached.get("last_modified")
        if isinstance(raw_lm, str) and raw_lm.strip():
            headers["last-modified"] = raw_lm.strip()
        return FetchResult(
            status_code=int(cached.get("status_code", 200)),
            payload=self._extract_cached_payload(cached),
            not_found=False,
            transient_error=False,
            error_message=None,
            from_cache=True,
            url=str(cached.get("url") or canonical_cache_url(url)),
            headers=headers,
        )

    def has_fresh_cache(
        self,
        url: str,
        *,
        expect_json: bool = True,
        cost_tier: str = "lookup",
        cache_ttl_seconds: float | None = None,
        allow_negative: bool | None = None,
    ) -> bool:
        """Return True if ``url`` currently has a fresh unexpired entry in disk cache."""
        if not self.use_cache:
            return False
        ttl = self._resolve_cache_ttl(cost_tier, cache_ttl_seconds)
        eff_allow_negative = self.cache_negative if allow_negative is None else allow_negative
        return self._read_cache(
            canonical_cache_url(url),
            expect_json=expect_json,
            ttl_seconds=ttl,
            allow_negative=eff_allow_negative,
        ) is not None

    def evict_cache(self, *, protect_name: str | None = None) -> dict[str, int]:
        """Enforce bounded LRU cache limits on SHA-256 ``*.json`` cache files safely."""
        if (
            self.cache_dir is None
            or self.cache_dir.is_symlink()
            or not self.cache_dir.is_dir()
        ):
            return {
                "evicted_count": 0,
                "evicted_bytes": 0,
                "remaining_entries": 0,
                "remaining_bytes": 0,
            }
        with self._cache_lock:
            entries: list[tuple[int, str, int, Path]] = []
            total_bytes = 0
            try:
                with os.scandir(self.cache_dir) as it:
                    for dirent in it:
                        if not _SHA256_CACHE_FILE_RE.match(dirent.name):
                            continue
                        try:
                            if dirent.is_symlink() or not dirent.is_file(follow_symlinks=False):
                                continue
                            st = dirent.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        entries.append((st.st_mtime_ns, dirent.name, st.st_size, Path(dirent.path)))
                        total_bytes += st.st_size
            except OSError:
                return {
                    "evicted_count": 0,
                    "evicted_bytes": 0,
                    "remaining_entries": 0,
                    "remaining_bytes": 0,
                }

            remaining_count = len(entries)
            if remaining_count <= self.max_cache_entries and total_bytes <= self.max_cache_bytes:
                return {
                    "evicted_count": 0,
                    "evicted_bytes": 0,
                    "remaining_entries": remaining_count,
                    "remaining_bytes": total_bytes,
                }

            entries.sort(key=lambda item: (item[0], item[1]))
            evicted_count = 0
            evicted_bytes = 0
            for _mtime_ns, name, size, fpath in entries:
                if (
                    remaining_count <= self.max_cache_entries
                    and total_bytes <= self.max_cache_bytes
                ):
                    break
                if protect_name is not None and name == protect_name:
                    continue
                try:
                    if fpath.is_symlink():
                        continue
                    fpath.unlink(missing_ok=True)
                except OSError:
                    continue
                evicted_count += 1
                evicted_bytes += size
                remaining_count -= 1
                total_bytes = max(0, total_bytes - size)

            return {
                "evicted_count": evicted_count,
                "evicted_bytes": evicted_bytes,
                "remaining_entries": remaining_count,
                "remaining_bytes": total_bytes,
            }

    def _write_cache(
        self,
        url: str,
        payload: Any,
        *,
        status_code: int,
        expect_json: bool,
        extra_secrets: tuple[str, ...] = (),
        etag: str | None = None,
        last_modified: str | None = None,
        negative_status: int | None = None,
    ) -> None:
        path = self._cache_file(url)
        if path is None:
            return
        clean_url = canonical_cache_url(url)
        record: dict[str, Any] = {
            "url": redact_secrets(clean_url, extra_secrets=extra_secrets),
            "fetched_utc": utc_now_iso(),
            "status_code": status_code,
            "content_type": "json" if expect_json else "text",
            "body": payload,
        }
        clean_etag = _clean_cache_validator_header(etag, extra_secrets=extra_secrets)
        if clean_etag:
            record["etag"] = clean_etag
        clean_lm = _clean_cache_validator_header(last_modified, extra_secrets=extra_secrets)
        if clean_lm:
            record["last_modified"] = clean_lm
        if negative_status is not None:
            record["negative_status"] = int(negative_status)
        compact = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        write_text_utf8(path, compact)
        self.evict_cache(protect_name=path.name)

    def _compose_url(self, url: str, params: dict[str, Any] | None) -> str:
        if not params:
            return url
        parts = urllib.parse.urlsplit(url)
        existing = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        for k, v in params.items():
            if v is None:
                continue
            # Never allow api_key to leak into query parameters (ADR-010 / BUG-02)
            if k.lower() in {"api_key", "apikey"}:
                continue
            existing.append((k, str(v)))
        query = urllib.parse.urlencode(existing, doseq=True)
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, query, parts.fragment)
        )

    def _extract_secret_values(
        self,
        headers: dict[str, str] | None,
        secret_key: SecretStr | None,
    ) -> tuple[str, ...]:
        secrets: list[str] = []
        if secret_key is not None:
            val = secret_key.get_secret_value().strip()
            if val:
                secrets.append(val)
        if headers:
            for k, v in headers.items():
                kl = k.lower()
                if kl in _SECRET_HEADER_NAMES and v:
                    raw = v.strip()
                    secrets.append(raw)
                    lowered = raw.lower()
                    for prefix in ("bearer ", "basic ", "digest ", "token "):
                        if lowered.startswith(prefix):
                            secrets.append(raw[len(prefix) :].strip())
                            break
                    if kl == "cookie":
                        for pair in raw.split(";"):
                            if "=" in pair:
                                _, cval = pair.split("=", 1)
                                cval_s = cval.strip()
                                if cval_s:
                                    secrets.append(cval_s)
        return tuple(dict.fromkeys(s for s in secrets if len(s) >= 6))

    def _validate_hop(
        self,
        target_url: str,
        *,
        url_validator: Callable[[str], Any] | None = None,
    ) -> None:
        if self._allow_loopback:
            cleaned = target_url.strip()
            if not cleaned:
                raise ValueError("Outbound URL must not be empty.")
            parts = urllib.parse.urlsplit(cleaned)
            scheme = parts.scheme.lower()
            if scheme not in ("http", "https"):
                raise ValueError(
                    f"Disallowed URL scheme {parts.scheme!r}; expected one of ('http', 'https')."
                )
            if parts.username is not None or parts.password is not None:
                raise ValueError("Outbound URL must not contain embedded user credentials.")
            host = (parts.hostname or "").strip().lower().rstrip(".")
            if not host:
                raise ValueError("Outbound URL is missing a valid hostname.")
            if self._should_check_dns():
                port = parts.port or (443 if scheme == "https" else 80)
                resolve_and_validate_public_ips(
                    host,
                    port,
                    allow_loopback=True,
                    dns_resolver=self._dns_resolver,
                )
        else:
            validate_public_http_url(
                target_url,
                allowed_schemes=("http", "https"),
                check_dns=self._should_check_dns(),
                dns_resolver=self._dns_resolver,
            )
        if url_validator is not None:
            url_validator(target_url)

    def _get_with_safe_redirects(
        self,
        start_url: str,
        headers: dict[str, str],
        *,
        url_validator: Callable[[str], Any] | None = None,
    ) -> tuple[int, httpx.Headers, bytes]:
        current_url = start_url
        current_headers = dict(headers)
        for _hop in range(self.max_redirects + 1):
            self._validate_hop(current_url, url_validator=url_validator)
            with self._client.stream(
                "GET",
                current_url,
                headers=current_headers,
                follow_redirects=False,
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        raise ValueError(
                            f"Redirect response ({resp.status_code}) missing Location header."
                        )
                    next_url = urllib.parse.urljoin(current_url, location)
                    self._validate_hop(next_url, url_validator=url_validator)
                    cur_parts = urllib.parse.urlsplit(current_url)
                    nxt_parts = urllib.parse.urlsplit(next_url)
                    if cur_parts.scheme.lower() == "https" and nxt_parts.scheme.lower() == "http":
                        raise ValueError(
                            "Blocked insecure HTTPS-to-HTTP downgrade redirect from "
                            f"{sanitize_url(current_url)} to {sanitize_url(next_url)}."
                        )
                    cur_origin = (
                        cur_parts.scheme.lower(),
                        (cur_parts.hostname or "").lower(),
                        cur_parts.port,
                    )
                    nxt_origin = (
                        nxt_parts.scheme.lower(),
                        (nxt_parts.hostname or "").lower(),
                        nxt_parts.port,
                    )
                    if cur_origin != nxt_origin:
                        current_headers = {
                            k: v
                            for k, v in current_headers.items()
                            if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
                        }
                    current_url = next_url
                    continue

                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > self.max_response_bytes:
                        raise ValueError(
                            f"Response body exceeded maximum allowed size "
                            f"({self.max_response_bytes} bytes)."
                        )
                    chunks.append(chunk)
                return resp.status_code, resp.headers, b"".join(chunks)

        raise ValueError(
            f"Exceeded maximum redirects ({self.max_redirects}) for {sanitize_url(start_url)}."
        )

    def fetch(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        expect_json: bool = True,
        provider: str | None = None,
        cost_tier: str = "lookup",
        use_cache: bool | None = None,
        cache_ttl_seconds: float | None = None,
        cache_negative: bool | None = None,
        bearer_secret: SecretStr | None = None,
        url_validator: Callable[[str], Any] | None = None,
    ) -> FetchResult:
        """Execute GET with keyless cache, ETag/304 refresh, negative 404 cache, and SSRF safety."""
        full_url = self._compose_url(url, params)
        # Strip any accidental secret params from the wire URL too when bearer auth is used
        wire_url = sanitize_url(full_url) if bearer_secret is not None else full_url
        clean_url = canonical_cache_url(wire_url)

        req_headers: dict[str, str] = {"User-Agent": self.user_agent}
        if headers:
            req_headers.update(headers)
        if bearer_secret is not None:
            token = bearer_secret.get_secret_value().strip()
            if token:
                req_headers["Authorization"] = f"Bearer {token}"

        extra_secrets = self._extract_secret_values(req_headers, bearer_secret)
        effective_cache = self.use_cache if use_cache is None else use_cache
        effective_cache_negative = (
            self.cache_negative if cache_negative is None else cache_negative
        )
        effective_ttl = self._resolve_cache_ttl(cost_tier, cache_ttl_seconds)

        stale_entry: dict[str, Any] | None = None
        stale_etag: str | None = None
        stale_last_modified: str | None = None

        if effective_cache:
            cached = self._read_cache(
                clean_url,
                expect_json=expect_json,
                ttl_seconds=effective_ttl,
                allow_negative=effective_cache_negative,
            )
            if cached is not None:
                if provider == "openalex":
                    with self._state_lock:
                        self.openalex_telemetry.record_request(
                            cost_tier=cost_tier,
                            from_cache=True,
                            key_configured=bearer_secret is not None,
                        )
                return cached

            # Stale positive entry with ETag / Last-Modified -> conditional revalidation
            loaded_stale = self._read_cache_record(clean_url, expect_json=expect_json)
            if loaded_stale is not None:
                _, cand_stale = loaded_stale
                if self._negative_entry_status(cand_stale) is None:
                    raw_etag = cand_stale.get("etag")
                    raw_lm = cand_stale.get("last_modified")
                    has_etag = isinstance(raw_etag, str) and bool(raw_etag.strip())
                    has_lm = isinstance(raw_lm, str) and bool(raw_lm.strip())
                    if has_etag or has_lm:
                        stale_entry = cand_stale
                        lower_req_headers = {k.lower() for k in req_headers}
                        if has_etag:
                            stale_etag = str(raw_etag).strip()
                            if "if-none-match" not in lower_req_headers:
                                req_headers["If-None-Match"] = stale_etag
                        if has_lm:
                            stale_last_modified = str(raw_lm).strip()
                            if "if-modified-since" not in lower_req_headers:
                                req_headers["If-Modified-Since"] = stale_last_modified

        if provider:
            with self._state_lock:
                self.provider_requests[provider] = self.provider_requests.get(provider, 0) + 1

        last_result: FetchResult | None = None
        prev_backoff = max(0.0, float(self.backoff_base))
        for attempt in range(self.max_retries):
            try:
                status, resp_headers, raw_body = self._get_with_safe_redirects(
                    wire_url,
                    req_headers,
                    url_validator=url_validator,
                )
            except ValueError as exc:
                safe_err = redact_secrets(str(exc), extra_secrets=extra_secrets)
                self._warn(f"{clean_url} -> {safe_err}", extra_secrets=extra_secrets)
                return FetchResult(
                    status_code=None,
                    payload=None,
                    not_found=False,
                    transient_error=False,
                    error_message=safe_err,
                    url=clean_url,
                )
            except (httpx.TimeoutException, httpx.TransportError, OSError) as exc:
                safe_err = redact_secrets(
                    f"{type(exc).__name__}: {exc}",
                    extra_secrets=extra_secrets,
                )
                last_result = FetchResult(
                    status_code=None,
                    payload=None,
                    not_found=False,
                    transient_error=True,
                    error_message=safe_err,
                    url=clean_url,
                )
                if attempt < self.max_retries - 1:
                    delay = self._compute_backoff(attempt, prev_backoff)
                    prev_backoff = delay
                    self._sleep(delay)
                    continue
                self._warn(f"{clean_url} -> {safe_err}", extra_secrets=extra_secrets)
                return last_result

            rl_remaining = _parse_int_header(
                resp_headers,
                "x-ratelimit-remaining",
                "x-openalex-credits-remaining",
                "ratelimit-remaining",
            )
            if provider == "openalex":
                with self._state_lock:
                    self.openalex_telemetry.record_request(
                        cost_tier=cost_tier,
                        from_cache=False,
                        ratelimit_remaining=rl_remaining,
                        key_configured=bearer_secret is not None,
                    )

            if status == 304 and stale_entry is not None:
                stale_payload = self._extract_cached_payload(stale_entry)
                cached_status = int(stale_entry.get("status_code", 200))
                if cached_status < 200 or cached_status >= 300:
                    cached_status = 200
                refreshed_etag = resp_headers.get("etag") or stale_etag
                refreshed_lm = resp_headers.get("last-modified") or stale_last_modified
                if effective_cache:
                    self._write_cache(
                        clean_url,
                        stale_payload,
                        status_code=cached_status,
                        expect_json=expect_json,
                        extra_secrets=extra_secrets,
                        etag=refreshed_etag,
                        last_modified=refreshed_lm,
                    )
                safe_headers = {
                    k.lower(): v
                    for k, v in resp_headers.items()
                    if k.lower() not in _UNSAFE_RESPONSE_HEADERS
                }
                if refreshed_etag and "etag" not in safe_headers:
                    safe_headers["etag"] = refreshed_etag
                if refreshed_lm and "last-modified" not in safe_headers:
                    safe_headers["last-modified"] = refreshed_lm
                safe_headers["x-cache-revalidated"] = "304"
                return FetchResult(
                    status_code=cached_status,
                    payload=stale_payload,
                    not_found=False,
                    transient_error=False,
                    error_message=None,
                    from_cache=True,
                    url=clean_url,
                    headers=safe_headers,
                )

            if status in (404, 410):
                if effective_cache:
                    if effective_cache_negative:
                        self._write_cache(
                            clean_url,
                            None,
                            status_code=status,
                            expect_json=expect_json,
                            extra_secrets=extra_secrets,
                            negative_status=status,
                        )
                    elif stale_entry is not None:
                        stale_path = self._cache_file(clean_url)
                        if stale_path is not None:
                            stale_path.unlink(missing_ok=True)
                return FetchResult(
                    status_code=status,
                    payload=None,
                    not_found=True,
                    transient_error=False,
                    error_message=f"HTTP {status} for {clean_url}",
                    url=clean_url,
                )

            if status == 429 or 500 <= status < 600:
                retry_after = _parse_retry_after(resp_headers.get("Retry-After"))
                if retry_after is not None:
                    delay = retry_after
                else:
                    delay = self._compute_backoff(attempt, prev_backoff)
                    prev_backoff = delay
                msg = redact_secrets(
                    f"HTTP {status} (transient) for {clean_url}",
                    extra_secrets=extra_secrets,
                )
                last_result = FetchResult(
                    status_code=status,
                    payload=None,
                    not_found=False,
                    transient_error=True,
                    error_message=msg,
                    url=clean_url,
                )
                if attempt < self.max_retries - 1:
                    self._sleep(delay)
                    continue
                self._warn(msg, extra_secrets=extra_secrets)
                return last_result

            resp_text = raw_body.decode("utf-8", errors="replace")
            if status < 200 or status >= 300:
                body_snippet = redact_secrets(
                    resp_text[:200],
                    extra_secrets=extra_secrets,
                )
                msg = redact_secrets(
                    f"HTTP {status} for {clean_url}: {body_snippet}".strip(": "),
                    extra_secrets=extra_secrets,
                )
                self._warn(msg, extra_secrets=extra_secrets)
                # Auth/quota errors (401/403) must NOT be misclassified as bibliographic conflict
                return FetchResult(
                    status_code=status,
                    payload=None,
                    not_found=False,
                    transient_error=status in (401, 403, 408),
                    error_message=msg,
                    url=clean_url,
                )

            # 2xx success
            if expect_json:
                try:
                    payload = json.loads(resp_text)
                except (json.JSONDecodeError, ValueError) as exc:
                    safe_err = redact_secrets(
                        f"Invalid JSON from {clean_url}: {exc}",
                        extra_secrets=extra_secrets,
                    )
                    self._warn(safe_err, extra_secrets=extra_secrets)
                    return FetchResult(
                        status_code=status,
                        payload=None,
                        not_found=False,
                        transient_error=True,
                        error_message=safe_err,
                        url=clean_url,
                    )
            else:
                payload = resp_text

            if effective_cache:
                self._write_cache(
                    clean_url,
                    payload,
                    status_code=status,
                    expect_json=expect_json,
                    extra_secrets=extra_secrets,
                    etag=resp_headers.get("etag"),
                    last_modified=resp_headers.get("last-modified"),
                )

            safe_headers = {
                k.lower(): v
                for k, v in resp_headers.items()
                if k.lower() not in _UNSAFE_RESPONSE_HEADERS
            }
            return FetchResult(
                status_code=status,
                payload=payload,
                not_found=False,
                transient_error=False,
                error_message=None,
                from_cache=False,
                url=clean_url,
                headers=safe_headers,
            )

        return last_result or FetchResult(
            status_code=None,
            payload=None,
            not_found=False,
            transient_error=True,
            error_message=f"Exhausted retries for {clean_url}",
            url=clean_url,
        )

    def get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        provider: str | None = None,
        cost_tier: str = "lookup",
        use_cache: bool | None = None,
        cache_ttl_seconds: float | None = None,
        cache_negative: bool | None = None,
        bearer_secret: SecretStr | None = None,
        url_validator: Callable[[str], Any] | None = None,
    ) -> FetchResult:
        return self.fetch(
            url,
            params=params,
            headers=headers,
            expect_json=True,
            provider=provider,
            cost_tier=cost_tier,
            use_cache=use_cache,
            cache_ttl_seconds=cache_ttl_seconds,
            cache_negative=cache_negative,
            bearer_secret=bearer_secret,
            url_validator=url_validator,
        )

    def get_text(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        provider: str | None = None,
        cost_tier: str = "lookup",
        use_cache: bool | None = None,
        cache_ttl_seconds: float | None = None,
        cache_negative: bool | None = None,
        bearer_secret: SecretStr | None = None,
        url_validator: Callable[[str], Any] | None = None,
    ) -> FetchResult:
        return self.fetch(
            url,
            params=params,
            headers=headers,
            expect_json=False,
            provider=provider,
            cost_tier=cost_tier,
            use_cache=use_cache,
            cache_ttl_seconds=cache_ttl_seconds,
            cache_negative=cache_negative,
            bearer_secret=bearer_secret,
            url_validator=url_validator,
        )

    def download_to_file(
        self,
        url: str,
        dest_path: Path | str,
        *,
        max_bytes: int = 250 * 1024 * 1024,
        etag: str | None = None,
        headers: dict[str, str] | None = None,
        provider: str | None = None,
        url_validator: Callable[[str], Any] | None = None,
    ) -> tuple[Path, str | None, bool]:
        """Stream a remote resource directly to ``dest_path`` with SSRF & size guards.

        Supports conditional ``If-None-Match`` requests (returning ``not_modified=True``
        on HTTP 304 without rewriting ``dest_path``), redirect-safe SSRF validation on
        every hop, bounded streaming writes to a sibling temp file, and ``atomic_replace``.

        Returns:
            ``(written_path, new_etag, not_modified)``
        """
        dest = Path(dest_path)
        bound = max(1, int(max_bytes))
        dest.parent.mkdir(parents=True, exist_ok=True)
        clean_url = canonical_cache_url(url)

        req_headers: dict[str, str] = {"User-Agent": self.user_agent}
        if headers:
            req_headers.update(headers)
        if etag and etag.strip():
            req_headers["If-None-Match"] = etag.strip()
        extra_secrets = self._extract_secret_values(req_headers, None)

        if provider:
            with self._state_lock:
                self.provider_requests[provider] = self.provider_requests.get(provider, 0) + 1

        last_err: str | None = None
        prev_backoff = max(0.0, float(self.backoff_base))
        for attempt in range(self.max_retries):
            current_url = url
            current_headers = dict(req_headers)
            retry_delay: float | None = None
            try:
                for _hop in range(self.max_redirects + 1):
                    self._validate_hop(current_url, url_validator=url_validator)
                    with self._client.stream(
                        "GET",
                        current_url,
                        headers=current_headers,
                        follow_redirects=False,
                    ) as resp:
                        status = resp.status_code
                        if status in (301, 302, 303, 307, 308):
                            location = resp.headers.get("location")
                            if not location:
                                raise ValueError(
                                    f"Redirect response ({status}) missing Location header."
                                )
                            next_url = urllib.parse.urljoin(current_url, location)
                            self._validate_hop(next_url, url_validator=url_validator)
                            cur_parts = urllib.parse.urlsplit(current_url)
                            nxt_parts = urllib.parse.urlsplit(next_url)
                            if (
                                cur_parts.scheme.lower() == "https"
                                and nxt_parts.scheme.lower() == "http"
                            ):
                                raise ValueError(
                                    "Blocked insecure HTTPS-to-HTTP downgrade redirect from "
                                    f"{sanitize_url(current_url)} to {sanitize_url(next_url)}."
                                )
                            cur_origin = (
                                cur_parts.scheme.lower(),
                                (cur_parts.hostname or "").lower(),
                                cur_parts.port,
                            )
                            nxt_origin = (
                                nxt_parts.scheme.lower(),
                                (nxt_parts.hostname or "").lower(),
                                nxt_parts.port,
                            )
                            if cur_origin != nxt_origin:
                                current_headers = {
                                    k: v
                                    for k, v in current_headers.items()
                                    if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
                                }
                            current_url = next_url
                            continue

                        if status == 304:
                            new_etag = resp.headers.get("etag") or (etag.strip() if etag else None)
                            return dest, new_etag, True

                        if status == 429 or 500 <= status < 600:
                            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                            if retry_after is not None:
                                retry_delay = retry_after
                            else:
                                retry_delay = self._compute_backoff(attempt, prev_backoff)
                                prev_backoff = retry_delay
                            last_err = redact_secrets(
                                f"HTTP {status} (transient) downloading {clean_url}",
                                extra_secrets=extra_secrets,
                            )
                            break

                        if status < 200 or status >= 300:
                            msg = redact_secrets(
                                f"HTTP {status} downloading {clean_url}",
                                extra_secrets=extra_secrets,
                            )
                            self._warn(msg, extra_secrets=extra_secrets)
                            raise RuntimeError(msg)

                        content_len = _parse_int_header(resp.headers, "content-length")
                        if content_len is not None and content_len > bound:
                            raise ValueError(
                                f"Response body exceeded maximum allowed size ({bound} bytes)."
                            )

                        fd, tmp_name = tempfile.mkstemp(prefix=".ri_dl_", dir=str(dest.parent))
                        tmp_path = Path(tmp_name)
                        total = 0
                        try:
                            with os.fdopen(fd, "wb") as fh:
                                for chunk in resp.iter_bytes(chunk_size=65536):
                                    if not chunk:
                                        continue
                                    total += len(chunk)
                                    if total > bound:
                                        raise ValueError(
                                            "Response body exceeded maximum allowed size "
                                            f"({bound} bytes)."
                                        )
                                    fh.write(chunk)
                            atomic_replace(tmp_path, dest)
                        except BaseException:
                            tmp_path.unlink(missing_ok=True)
                            raise

                        new_etag = resp.headers.get("etag")
                        return dest, (new_etag.strip() if new_etag else None), False
                else:
                    raise ValueError(
                        f"Exceeded maximum redirects ({self.max_redirects}) for "
                        f"{sanitize_url(url)}."
                    )
            except ValueError as exc:
                safe_err = redact_secrets(str(exc), extra_secrets=extra_secrets)
                self._warn(f"{clean_url} -> {safe_err}", extra_secrets=extra_secrets)
                raise ValueError(safe_err) from exc
            except (httpx.TimeoutException, httpx.TransportError, OSError) as exc:
                last_err = redact_secrets(
                    f"{type(exc).__name__}: {exc}",
                    extra_secrets=extra_secrets,
                )
                if attempt < self.max_retries - 1:
                    delay = self._compute_backoff(attempt, prev_backoff)
                    prev_backoff = delay
                    self._sleep(delay)
                    continue
                self._warn(f"{clean_url} -> {last_err}", extra_secrets=extra_secrets)
                raise RuntimeError(last_err) from exc

            if retry_delay is not None:
                if attempt < self.max_retries - 1:
                    self._sleep(retry_delay)
                    continue
                self._warn(
                    last_err or f"Download failed for {clean_url}",
                    extra_secrets=extra_secrets,
                )
                raise RuntimeError(last_err or f"Download failed for {clean_url}")

        raise RuntimeError(last_err or f"Exhausted retries downloading {clean_url}")


# ---------------------------------------------------------------------------
# Shared Normalized Provider Record & SourceRecord Conversion Helpers
# ---------------------------------------------------------------------------


@dataclass
class ProviderRecord:
    """Normalized bibliographic & integrity metadata extracted from an academic API."""

    provider: AuthoritySource
    title: str
    year: int | None = None
    authors: list[CslAuthor] = field(default_factory=list)
    venue: str | None = None
    csl_type: CslType = "article-journal"
    volume: str | int | None = None
    issue: str | int | None = None
    page: str | None = None
    doi: str | None = None
    isbn: str | None = None
    url: str | None = None
    language: str | None = None
    abstract: str | None = None
    openalex_id: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    arxiv_id: str | None = None
    oa_pdf_url: str | None = None
    content_license: str | None = None
    jats_xml_available: bool = False
    jats_xml_url: str | None = None
    has_grobid_xml: bool = False
    grobid_xml_url: str | None = None
    landing_page_url: str | None = None
    is_preprint: bool = False
    vor_status: VorStatus = "unknown"
    vor_doi: str | None = None
    preprint_dois: list[str] = field(default_factory=list)
    peer_reviewed: bool | None = None
    retraction_status: RetractionStatus = "unchecked"
    retraction_reason: str | None = None
    referenced_dois: list[str] = field(default_factory=list)
    referenced_openalex_ids: list[str] = field(default_factory=list)
    cited_by_count: int | None = None

    def author_display_names(self) -> list[str]:
        names: list[str] = []
        for a in self.authors:
            if a.family and a.given:
                names.append(f"{a.given} {a.family}")
            elif a.family:
                names.append(a.family)
            elif a.literal:
                names.append(a.literal)
            elif a.given:
                names.append(a.given)
        return names


def normalize_doi_strict(raw: str | None) -> str | None:
    """Normalize a DOI (``www.doi.org``, ``urn:doi:``, ``%2F``, ``?utm_``, balanced parens)."""
    if not raw:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    # Strip enclosing angle brackets, quotes, and spaces (preserve inner parens until balance check)
    cleaned = cleaned.strip("<>\"' ")
    if not cleaned:
        return None
    # Strip resolver URL / URN / doi: prefixes (repeated in case of nested prefixes)
    for _ in range(3):
        updated = _DOI_PREFIX_HARDENED_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    if not cleaned:
        return None
    # Drop URL query strings (?utm_source=...) and fragments (#...)
    cleaned = re.split(r"[?#]", cleaned, maxsplit=1)[0].strip()
    if not cleaned:
        return None
    # Percent-decode encoded slashes / punctuation such as %2F, %3A, %28, %29
    if _PCT_ENCODED_RE.search(cleaned):
        cleaned = urllib.parse.unquote(cleaned).strip()
        cleaned = re.split(r"[?#]", cleaned, maxsplit=1)[0].strip()
    # Converge: strip trailing punctuation, unbalanced trailing )], and enclosing (...) wrappers
    while cleaned:
        before = cleaned
        if cleaned[-1] in ".,;":
            cleaned = cleaned[:-1].rstrip()
        elif cleaned[-1] == ")" and cleaned.count(")") > cleaned.count("("):
            cleaned = cleaned[:-1].rstrip()
        elif cleaned[-1] == "]" and cleaned.count("]") > cleaned.count("["):
            cleaned = cleaned[:-1].rstrip()
        elif (
            cleaned.startswith("(")
            and cleaned.endswith(")")
            and cleaned.count("(") == cleaned.count(")")
        ):
            inner = cleaned[1:-1].strip()
            if inner.lower().startswith(("10.", "http://", "https://", "doi:", "urn:doi:")):
                cleaned = inner
                for _ in range(3):
                    updated = _DOI_PREFIX_HARDENED_RE.sub("", cleaned).strip()
                    if updated == cleaned:
                        break
                    cleaned = updated
        if cleaned == before:
            break
    if not cleaned:
        return None
    return cleaned.lower()


def clean_doi_for_schema(raw: str | None) -> str | None:
    """Normalize a DOI and return it only if it satisfies the locked ``DOI_PATTERN``."""
    norm = normalize_doi_strict(raw) or normalize_doi(raw)
    if norm and _DOI_RE.match(norm):
        return norm
    return None


def clean_openalex_id(raw: str | None) -> str | None:
    if not raw:
        return None
    m = _OPENALEX_ID_RE.search(raw.strip().rstrip("/").upper())
    return m.group(1) if m else None


def clean_pmid(raw: str | None) -> str | None:
    if not raw:
        return None
    m = _PMID_RE.search(str(raw).strip().rstrip("/"))
    return m.group(1) if m else None


def clean_pmcid(raw: str | None) -> str | None:
    if not raw:
        return None
    m = _PMCID_RE.search(str(raw).strip())
    return m.group(1).upper() if m else None


def split_author_name(full_name: str) -> CslAuthor:
    """Split a full author string into a ``CslAuthor`` entry."""
    cleaned = re.sub(r"\s+", " ", full_name).strip()
    if not cleaned:
        return CslAuthor(literal="Unknown")
    if "," in cleaned:
        family_part, given_part = [p.strip() for p in cleaned.split(",", 1)]
        if family_part:
            return CslAuthor(family=family_part, given=given_part or None)
    tokens = cleaned.split(" ")
    if len(tokens) == 1:
        return CslAuthor(literal=tokens[0])
    return CslAuthor(family=tokens[-1], given=" ".join(tokens[:-1]))


def make_citekey(
    authors: list[CslAuthor],
    year: int | None,
    title: str,
    existing: set[str] | None = None,
) -> str:
    """Build a schema-valid CSL citekey (``^[A-Za-z][A-Za-z0-9_:-]{2,64}$``)."""
    first = "Anon"
    if authors:
        raw_name = authors[0].family or authors[0].literal or authors[0].given or "Anon"
        folded = fold_tr(raw_name, ascii_fold=True)
        tokens = re.findall(r"[a-zA-Z]+", folded)
        if tokens:
            first = tokens[0].capitalize()
    year_str = str(year) if year else "nd"
    title_words = [w for w in norm_words(title).split() if len(w) >= 3 and w[0].isalpha()]
    keyword = title_words[0].capitalize() if title_words else "Work"
    base = f"{first}{year_str}{keyword}"[:58]
    if not base or not base[0].isalpha():
        base = f"Ref{base}"
    while len(base) < 3:
        base += "x"

    if existing is None or base not in existing:
        if existing is not None:
            existing.add(base)
        return base

    for suffix_idx in range(2, 1000):
        candidate = f"{base[:58]}_{suffix_idx}"
        if candidate not in existing:
            existing.add(candidate)
            return candidate
    digest = hashlib.sha256(f"{base}:{title}".encode()).hexdigest()[:6]
    fallback = f"{base[:55]}_{digest}"
    existing.add(fallback)
    return fallback


def make_source_id(
    *,
    doi: str | None = None,
    arxiv_id: str | None = None,
    openalex_id: str | None = None,
    title: str = "",
    year: int | None = None,
    first_author: str | None = None,
    explicit_id: str | None = None,
) -> str:
    """Build a deterministic schema-valid ``source_id`` (``^src-[a-z0-9_-]{4,64}$``)."""
    if explicit_id:
        folded = fold_tr(explicit_id, ascii_fold=True)
        slug = re.sub(r"[^a-z0-9_-]+", "-", folded).strip("-_")
        if slug.startswith("src-"):
            slug = slug[4:]
        if len(slug) < 4:
            slug = f"{slug}-ref" if slug else "record"
        return f"src-{slug[:64]}"

    seed = (
        doi
        or arxiv_id
        or openalex_id
        or f"{norm_words(title)}|{year or ''}|{first_author or ''}"
    )
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:10]
    author_slug = re.sub(r"[^a-z0-9]+", "", fold_tr(first_author or "work", ascii_fold=True))[:16]
    if not author_slug:
        author_slug = "work"
    year_part = f"-{year}" if year else ""
    body = f"{author_slug}{year_part}-{digest}"[:64]
    return f"src-{body}"


def provider_record_to_source_record(
    rec: ProviderRecord,
    *,
    existing_citekeys: set[str] | None = None,
    explicit_source_id: str | None = None,
    evidence_tier: EvidenceTier = EvidenceTier.UNVERIFIED_BLOCKED,
) -> SourceRecord:
    """Convert a normalized ``ProviderRecord`` into a schema-validated ``SourceRecord``."""
    doi = clean_doi_for_schema(rec.doi)
    first_author = (
        (rec.authors[0].family or rec.authors[0].literal or rec.authors[0].given)
        if rec.authors
        else None
    )
    source_id = make_source_id(
        doi=doi,
        arxiv_id=rec.arxiv_id,
        openalex_id=rec.openalex_id,
        title=rec.title,
        year=rec.year,
        first_author=first_author,
        explicit_id=explicit_source_id,
    )
    citekey = make_citekey(rec.authors, rec.year, rec.title, existing=existing_citekeys)

    issued = CslIssued(date_parts=[[rec.year]]) if rec.year else None
    csl = CslItem(
        id=citekey,
        type=rec.csl_type,
        title=rec.title.strip() or "Untitled",
        author=rec.authors or None,
        issued=issued,
        container_title=rec.venue,
        volume=rec.volume,
        issue=rec.issue,
        page=rec.page,
        DOI=doi,
        ISBN=rec.isbn,
        URL=rec.url,
        language=rec.language,
        abstract=rec.abstract,
    )
    identifiers = SourceIdentifiers(
        doi=doi,
        openalex_id=clean_openalex_id(rec.openalex_id),
        pmid=clean_pmid(rec.pmid),
        pmcid=clean_pmcid(rec.pmcid),
        arxiv_id=rec.arxiv_id,
        isbn=rec.isbn,
    )
    tags: list[str] = []
    if rec.jats_xml_available:
        tags.append("jats_xml_available")
    if rec.is_preprint:
        tags.append("preprint")

    vor_status = rec.vor_status
    if vor_status == "unknown":
        if rec.vor_doi and rec.vor_doi != doi:
            vor_status = "superseded_by_vor"
        elif rec.is_preprint:
            vor_status = "preprint_only"

    verification = SourceVerification(
        retraction_status=rec.retraction_status,
        retraction_reason=rec.retraction_reason,
        vor_status=vor_status,
        superseded_by_doi=clean_doi_for_schema(rec.vor_doi),
        peer_reviewed=rec.peer_reviewed,
        sources_consulted=[rec.provider],
    )
    files = SourceFiles(
        oa_pdf_url=rec.oa_pdf_url,
        content_license=rec.content_license,
        ingest_method="abstract_only" if rec.abstract else "metadata_only",
    )
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=csl,
        identifiers=identifiers,
        evidence_tier=evidence_tier,
        lifecycle_status="candidate",
        verification=verification,
        files=files,
        tags=tags,
    )
