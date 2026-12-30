"""Shared SSRF-safe DNS-pinning HTTP transport and client builder.

CRITICAL: This module MUST NEVER be imported from ``research_intel.core.__init__`` so cold
CLI startup never eagerly imports ``httpx`` or ``httpcore``.
"""

from __future__ import annotations

import ipaddress
import ssl
import urllib.parse
from collections.abc import Callable, Iterable
from typing import Any

import httpcore
import httpx

from research_intel.core.security import (
    SsrfBlockedError,
    is_mocked_httpx_client,
    resolve_and_validate_public_ips,
)

DEFAULT_PINNED_HTTP_LIMITS = httpx.Limits(
    max_connections=20,
    max_keepalive_connections=10,
    keepalive_expiry=30.0,
)


def is_loopback_url(url: str) -> bool:
    """Return True iff ``url`` targets an explicit loopback host (``localhost``, 127/8, ``::1``)."""
    cleaned = (url or "").strip()
    if not cleaned:
        return False
    parts = urllib.parse.urlsplit(cleaned)
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}:
        return True
    if host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host.strip("[]").split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_loopback)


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
        if last_exc is None:
            raise RuntimeError(
                f"Pinned TCP connection failed for {host!r}:{port} with no captured exception."
            )
        raise last_exc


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
        effective_limits = limits if limits is not None else DEFAULT_PINNED_HTTP_LIMITS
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


def uses_pinned_live_transport(client: httpx.Client) -> bool:
    """Return True if ``client`` uses an active (non-mocked) ``PinnedPublicTransport``."""
    transport = getattr(client, "_transport", None)
    return isinstance(transport, PinnedPublicTransport) and not is_mocked_httpx_client(client)


def build_pinned_httpx_client(
    *,
    allow_loopback: bool = False,
    timeout: float | httpx.Timeout = 20.0,
    follow_redirects: bool = False,
    limits: httpx.Limits | None = None,
    headers: dict[str, str] | None = None,
    trust_env: bool = False,
    dns_resolver: Callable[..., Any] | None = None,
    network_backend: httpcore.SyncBackend | None = None,
    verify: ssl.SSLContext | str | bool = True,
    retries: int = 0,
) -> httpx.Client:
    """Construct an ``httpx.Client`` pinned via ``PinnedPublicTransport`` (``trust_env=False``)."""
    transport = PinnedPublicTransport(
        verify=verify,
        trust_env=trust_env,
        limits=limits,
        retries=retries,
        allow_loopback=allow_loopback,
        dns_resolver=dns_resolver,
        network_backend=network_backend,
    )
    return httpx.Client(
        timeout=timeout,
        follow_redirects=follow_redirects,
        transport=transport,
        headers=headers,
        trust_env=trust_env,
    )


__all__ = [
    "DEFAULT_PINNED_HTTP_LIMITS",
    "PinnedPublicBackend",
    "PinnedPublicTransport",
    "SsrfBlockedError",
    "build_pinned_httpx_client",
    "is_loopback_url",
    "uses_pinned_live_transport",
]
