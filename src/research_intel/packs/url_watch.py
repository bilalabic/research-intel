"""Allowlisted-domain HTTP redirect-safe SHA-256 document watcher.

Generalizes legacy ``call_watch.py``'s ``_StrictRedirectHandler`` onto ``httpx``
(with ``follow_redirects=False`` and hop-by-hop allowlist enforcement) so every
Domain Pack can monitor official call/policy documents safely and offline-testably.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from research_intel import __version__
from research_intel.core.io_utils import sha256_bytes
from research_intel.core.security import redact_secrets, resolve_safe_path, sanitize_url

DEFAULT_USER_AGENT = f"research-intel/{__version__} (allowlisted-url-watch)"
DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_REDIRECTS = 5


class RedirectBlockedError(RuntimeError):
    """Raised when an initial URL or 3xx redirect target leaves the allowlisted domains."""


# Compatibility alias matching legacy call_watch.RedirectBlocked
RedirectBlocked = RedirectBlockedError


def _normalize_domain(domain: str) -> str:
    return domain.strip().lower().lstrip(".").rstrip(".")


def is_domain_allowed(url: str, allowed_domains: Iterable[str]) -> bool:
    """Return True iff ``url`` uses HTTP(S) and targets an exact or subdomain allowlisted host."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    allowed = [_normalize_domain(d) for d in allowed_domains if _normalize_domain(d)]
    return any(host == dom or host.endswith("." + dom) for dom in allowed)


def sha256_prefix16(data: bytes) -> str:
    """Compute the uppercase 16-hex-char SHA-256 prefix matching TÜBİTAK rule catalogs."""
    return sha256_bytes(data)[:16].upper()


def fetch_allowlisted(
    url: str,
    *,
    allowed_domains: Iterable[str],
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    user_agent: str = DEFAULT_USER_AGENT,
) -> tuple[bytes, str]:
    """Fetch ``url`` strictly enforcing ``allowed_domains`` on initial request and every 3xx hop."""
    domains = tuple(_normalize_domain(d) for d in allowed_domains if _normalize_domain(d))
    if not domains:
        raise ValueError("allowed_domains must contain at least one domain")

    if not is_domain_allowed(url, domains):
        raise RedirectBlockedError(
            f"Initial URL outside allowlisted domains ({', '.join(domains)}): {sanitize_url(url)}"
        )

    owns_client = client is None
    active_client = client or httpx.Client(
        follow_redirects=False,
        timeout=timeout,
        headers={"User-Agent": user_agent},
    )

    try:
        current_url = url
        for _hop in range(max_redirects + 1):
            response = active_client.get(
                current_url,
                headers={"User-Agent": user_agent},
                follow_redirects=False,
            )
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    raise RedirectBlockedError(
                        f"Redirect response ({response.status_code}) missing Location header"
                    )
                next_url = urljoin(current_url, location)
                if not is_domain_allowed(next_url, domains):
                    raise RedirectBlockedError(
                        f"Redirect to non-allowlisted domain blocked "
                        f"({', '.join(domains)}): {sanitize_url(next_url)}"
                    )
                current_url = next_url
                continue

            response.raise_for_status()
            final_url = str(response.url) if getattr(response, "url", None) else current_url
            if not is_domain_allowed(final_url, domains):
                raise RedirectBlockedError(
                    f"Final URL outside allowlisted domains: {sanitize_url(final_url)}"
                )
            return response.content, final_url

        raise RedirectBlockedError(
            f"Exceeded max_redirects ({max_redirects}) while fetching {sanitize_url(url)}"
        )
    finally:
        if owns_client:
            active_client.close()


def _safe_cache_filename(url: str, fallback_id: str) -> str:
    raw_name = Path(urlparse(url).path).name or f"{fallback_id}.bin"
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._")
    return cleaned or f"{fallback_id}.bin"


def watch_sources(
    sources: list[dict[str, Any]],
    *,
    allowed_domains: Iterable[str],
    cache_dir: Path | None = None,
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Download allowlisted sources and compare SHA-256 digests against recorded hashes."""
    domains = tuple(_normalize_domain(d) for d in allowed_domains if _normalize_domain(d))
    results: list[dict[str, Any]] = []

    for idx, src in enumerate(sources):
        src_id = str(src.get("id") or f"src-{idx + 1}")
        url = str(src.get("url") or "").strip()
        recorded_16 = src.get("sha256_16")
        recorded_full = src.get("sha256")
        row: dict[str, Any] = {
            "id": src_id,
            "name": src.get("name"),
            "url": sanitize_url(url),
            "recorded_sha256_16": recorded_16,
            "recorded_sha256": recorded_full,
        }

        if not url or not is_domain_allowed(url, domains):
            row["status"] = "SKIPPED"
            row["note"] = f"URL outside allowlisted domains: {', '.join(domains)}"
            results.append(row)
            continue

        try:
            data, final_url = fetch_allowlisted(
                url,
                allowed_domains=domains,
                client=client,
                timeout=timeout,
            )
        except RedirectBlockedError as exc:
            row["status"] = "BLOCKED"
            row["note"] = redact_secrets(str(exc))
            results.append(row)
            continue
        except Exception as exc:  # noqa: BLE001
            row["status"] = "UNREACHABLE"
            row["note"] = redact_secrets(str(exc))
            results.append(row)
            continue

        computed_full = sha256_bytes(data)
        computed_16 = computed_full[:16].upper()
        row["final_url"] = sanitize_url(final_url)
        row["computed_sha256"] = computed_full
        row["computed_sha256_16"] = computed_16
        row["bytes"] = len(data)

        if cache_dir is not None:
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_path = resolve_safe_path(cache_dir, _safe_cache_filename(url, src_id))
            cache_path.write_bytes(data)
            row["cached_path"] = str(cache_path)

        if recorded_full:
            row["status"] = (
                "UNCHANGED" if recorded_full.lower() == computed_full.lower() else "CHANGED"
            )
        elif recorded_16:
            row["status"] = (
                "UNCHANGED" if str(recorded_16).upper() == computed_16 else "CHANGED"
            )
        else:
            row["status"] = "NEW"

        results.append(row)

    changed_count = sum(1 for r in results if r["status"] == "CHANGED")
    blocked_count = sum(1 for r in results if r["status"] == "BLOCKED")
    unreachable_count = sum(1 for r in results if r["status"] == "UNREACHABLE")

    return {
        "ok": changed_count == 0 and blocked_count == 0,
        "allowed_domains": list(domains),
        "results": results,
        "changed_count": changed_count,
        "blocked_count": blocked_count,
        "unreachable_count": unreachable_count,
    }
