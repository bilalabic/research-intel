"""High-level facade for the Thin Dual-Surface MCP 2026-07-28 Server (ADR-006)."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any, TextIO

from research_intel.discovery.http_client import AcademicHttpClient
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
from research_intel.verify.retraction import RetractionWatchIndex


class ResearchIntelMcpServer:
    """Thin dual-surface MCP 2026-07-28 server wrapping the deterministic ``research-intel`` core.

    Pins ``allowed_workspace_root`` at startup so every tool call and UI resource read
    is strictly confined inside that boundary.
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
        self._http = http
        self._rw_index = rw_index
        self.dispatcher = McpProtocolDispatcher(
            self.allowed_workspace_root,
            discover_ttl_ms=discover_ttl_ms,
            cache_scope=cache_scope,
            http=http,
            rw_index=rw_index,
        )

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
            http=self._http,
            rw_index=self._rw_index,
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
        return serve_stdio(
            self,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            max_line_bytes=max_line_bytes,
        )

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


__all__ = ["ResearchIntelMcpServer"]
