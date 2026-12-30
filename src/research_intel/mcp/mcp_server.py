"""High-level facade for the Thin Dual-Surface MCP 2026-07-28 Server (ADR-006)."""

from __future__ import annotations

import threading
import weakref
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from research_intel.mcp.protocol import (
    DEFAULT_CACHE_SCOPE,
    DEFAULT_DISCOVER_TTL_MS,
    MCP_PROTOCOL_VERSION,
    McpProtocolDispatcher,
)
from research_intel.mcp.tools import execute_tool
from research_intel.mcp.transports import (
    DEFAULT_AUTH_TOKEN_ENV,
    DEFAULT_HTTP_HOST,
    DEFAULT_HTTP_PORT,
    DEFAULT_HTTP_TIMEOUT_SEC,
    DEFAULT_MAX_BODY_BYTES,
    DEFAULT_MAX_CONNECTIONS,
    DEFAULT_MAX_STDIO_LINE_BYTES,
    StreamableHttpMcpServer,
    create_streamable_http_app,
    serve_stdio,
    serve_streamable_http,
)
from research_intel.schemas.common import CliEnvelope

if TYPE_CHECKING:
    from research_intel.discovery.http_client import AcademicHttpClient
    from research_intel.verify.retraction import RetractionWatchIndex

_MAX_POOLED_HTTP_CLIENTS = 8
_MAX_CACHED_RW_INDICES = 8


def _close_raw_httpx_client(raw_client: Any) -> None:
    """Close an underlying ``httpx.Client`` safely once its evicted wrapper is unreferenced."""
    try:
        raw_client.close()
    except Exception:  # noqa: BLE001
        pass


def _close_owned_http_clients(
    clients: dict[Path, AcademicHttpClient],
    evicted_refs: list[weakref.ref[AcademicHttpClient]] | None = None,
) -> None:
    """Safely close and clear all server-owned ``AcademicHttpClient`` instances."""
    pending = list(clients.values())
    clients.clear()
    if evicted_refs is not None:
        for ref in evicted_refs:
            evicted = ref()
            if evicted is not None:
                pending.append(evicted)
        evicted_refs.clear()
    for client in pending:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


class ResearchIntelMcpServer:
    """Thin dual-surface MCP 2026-07-28 server wrapping the deterministic ``research-intel`` core.

    Pins ``allowed_workspace_root`` at startup so every tool call and UI resource read
    is strictly confined inside that boundary, and reuses a persistent pooled
    ``AcademicHttpClient`` and mtime-validated ``RetractionWatchIndex`` across calls.
    """

    protocol_version: str = MCP_PROTOCOL_VERSION

    def __init__(
        self,
        allowed_workspace_root: Path | str,
        *,
        discover_ttl_ms: int = DEFAULT_DISCOVER_TTL_MS,
        cache_scope: str = DEFAULT_CACHE_SCOPE,
        http: AcademicHttpClient | None = None,
        rw_index: RetractionWatchIndex | None = None,
    ) -> None:
        self.allowed_workspace_root: Path = Path(allowed_workspace_root).resolve()
        self._explicit_http = http
        self._explicit_rw_index = rw_index
        self._http = http
        self._rw_index = rw_index
        self._pool_lock = threading.Lock()
        self._owned_http_clients: dict[Path, AcademicHttpClient] = {}
        self._evicted_http_clients: list[weakref.ref[AcademicHttpClient]] = []
        self._rw_cache: dict[Path, tuple[int, int, RetractionWatchIndex]] = {}
        self._finalizer = weakref.finalize(
            self,
            _close_owned_http_clients,
            self._owned_http_clients,
            self._evicted_http_clients,
        )
        self.dispatcher = McpProtocolDispatcher(
            self.allowed_workspace_root,
            discover_ttl_ms=discover_ttl_ms,
            cache_scope=cache_scope,
            http=http,
            rw_index=rw_index,
            http_provider=self.get_http_client,
            rw_index_provider=self.get_retraction_index,
        )

    def get_http_client(self, workspace_root: Path | None = None) -> AcademicHttpClient:
        """Return an injected or persistent pooled ``AcademicHttpClient`` for ``workspace_root``."""
        if self._explicit_http is not None:
            return self._explicit_http

        target_ws = (
            Path(workspace_root).resolve()
            if workspace_root is not None
            else self.allowed_workspace_root
        )
        cache_dir = (target_ws / ".research" / "cache").resolve()

        with self._pool_lock:
            existing = self._owned_http_clients.get(cache_dir)
            if existing is not None:
                # Refresh LRU recency so hot workspaces are not evicted prematurely.
                del self._owned_http_clients[cache_dir]
                self._owned_http_clients[cache_dir] = existing
                return existing

            from research_intel.discovery.http_client import AcademicHttpClient

            if len(self._owned_http_clients) >= _MAX_POOLED_HTTP_CLIENTS:
                oldest_key = next(iter(self._owned_http_clients))
                oldest_client = self._owned_http_clients.pop(oldest_key)
                if self._http is oldest_client:
                    self._http = None
                # Defer closing the evicted client until all in-flight callers drop their
                # reference (or explicit server.close()), preventing close-while-in-use races.
                self._evicted_http_clients[:] = [
                    ref for ref in self._evicted_http_clients if ref() is not None
                ]
                raw_client = getattr(oldest_client, "_client", None)
                if getattr(oldest_client, "_owns_client", False) and raw_client is not None:
                    weakref.finalize(oldest_client, _close_raw_httpx_client, raw_client)
                self._evicted_http_clients.append(weakref.ref(oldest_client))

            client = AcademicHttpClient(cache_dir=cache_dir)
            self._owned_http_clients[cache_dir] = client
            if self._http is None:
                self._http = client
            return client

    def get_retraction_index(
        self,
        workspace_root: Path | None = None,
    ) -> RetractionWatchIndex | None:
        """Return an injected or mtime-cached ``RetractionWatchIndex`` for ``workspace_root``."""
        if self._explicit_rw_index is not None:
            return self._explicit_rw_index

        target_ws = (
            Path(workspace_root).resolve()
            if workspace_root is not None
            else self.allowed_workspace_root
        )
        csv_path = (target_ws / ".research" / "cache" / "retraction_watch.csv").resolve()

        try:
            st = csv_path.stat()
        except OSError:
            with self._pool_lock:
                self._rw_cache.pop(csv_path, None)
            return None

        with self._pool_lock:
            cached = self._rw_cache.get(csv_path)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return cached[2]

            from research_intel.verify.retraction import parse_retraction_watch_csv_file

            try:
                index = parse_retraction_watch_csv_file(csv_path)
            except (OSError, ValueError):
                self._rw_cache.pop(csv_path, None)
                return None

            if len(self._rw_cache) >= _MAX_CACHED_RW_INDICES:
                self._rw_cache.pop(next(iter(self._rw_cache)))
            self._rw_cache[csv_path] = (st.st_mtime_ns, st.st_size, index)
            if self._rw_index is None:
                self._rw_index = index
            return index

    def close(self) -> None:
        """Close all server-owned pooled HTTP clients and clear cached retraction indices."""
        pending: list[AcademicHttpClient] = []
        with self._pool_lock:
            pending.extend(self._owned_http_clients.values())
            self._owned_http_clients.clear()
            for ref in self._evicted_http_clients:
                evicted = ref()
                if evicted is not None:
                    pending.append(evicted)
            self._evicted_http_clients.clear()
            self._rw_cache.clear()
            self._http = self._explicit_http
            self._rw_index = self._explicit_rw_index
        for client in pending:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self) -> ResearchIntelMcpServer:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def discover(self, *, request_meta: dict[str, Any] | None = None) -> dict[str, Any]:
        """Return the mandatory MCP 2026-07-28 ``server/discover`` payload."""
        return self.dispatcher.build_discover_payload(request_meta)

    def list_tools(self) -> list[dict[str, Any]]:
        """Return schemas for all 5 coarse-grained dual-surface tools."""
        return self.dispatcher.list_tools()

    def list_resources(self) -> list[dict[str, Any]]:
        """Return MCP Apps ``ui://`` resource descriptors."""
        return self.dispatcher.list_resources()

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> CliEnvelope:
        """Invoke a tool directly within the pinned workspace boundary."""
        return execute_tool(
            name,
            arguments,
            allowed_workspace_root=self.allowed_workspace_root,
            http=self._explicit_http,
            rw_index=self._explicit_rw_index,
            http_provider=self.get_http_client,
            rw_index_provider=self.get_retraction_index,
        )

    def handle_request(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Dispatch a parsed JSON-RPC 2.0 request dictionary statelessly."""
        return self.dispatcher.handle_request(request)

    def handle_raw(self, raw_payload: str | bytes) -> dict[str, Any] | None:
        """Parse and dispatch a raw UTF-8 JSON-RPC 2.0 payload."""
        return self.dispatcher.handle_raw(raw_payload)

    def serve_stdio(
        self,
        *,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
        max_line_bytes: int = DEFAULT_MAX_STDIO_LINE_BYTES,
    ) -> int:
        """Serve line-delimited JSON-RPC 2.0 over stdio with stderr trust-boundary warning."""
        try:
            return serve_stdio(
                self,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                max_line_bytes=max_line_bytes,
            )
        finally:
            self.close()

    def create_http_app(
        self,
        *,
        host: str = DEFAULT_HTTP_HOST,
        port: int = DEFAULT_HTTP_PORT,
        require_auth: bool = False,
        auth_token_env: str = DEFAULT_AUTH_TOKEN_ENV,
        expected_token: str | None = None,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        request_timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
        allowed_hosts: Iterable[str] | None = None,
        allowed_origins: Iterable[str] | None = None,
    ) -> StreamableHttpMcpServer:
        """Create a Streamable HTTP ``POST /mcp`` server instance."""
        return create_streamable_http_app(
            self,
            host=host,
            port=port,
            require_auth=require_auth,
            auth_token_env=auth_token_env,
            expected_token=expected_token,
            max_body_bytes=max_body_bytes,
            max_connections=max_connections,
            request_timeout=request_timeout,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        )

    def serve_http(
        self,
        *,
        host: str = DEFAULT_HTTP_HOST,
        port: int = DEFAULT_HTTP_PORT,
        require_auth: bool = False,
        auth_token_env: str = DEFAULT_AUTH_TOKEN_ENV,
        expected_token: str | None = None,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        request_timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
        allowed_hosts: Iterable[str] | None = None,
        allowed_origins: Iterable[str] | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        """Serve Streamable HTTP ``POST /mcp`` with optional OAuth 2.1 Bearer authentication."""
        try:
            return serve_streamable_http(
                self,
                host=host,
                port=port,
                require_auth=require_auth,
                auth_token_env=auth_token_env,
                expected_token=expected_token,
                max_body_bytes=max_body_bytes,
                max_connections=max_connections,
                request_timeout=request_timeout,
                allowed_hosts=allowed_hosts,
                allowed_origins=allowed_origins,
                stderr=stderr,
            )
        finally:
            self.close()


__all__ = ["ResearchIntelMcpServer"]
