"""Thin Dual-Surface MCP 2026-07-28 Server package (ADR-006).

Note: ``apps_ui`` (Evidence Explorer ``ui://``) is intentionally lazy-imported inside
protocol handlers to preserve clean module boundaries with zero eager side effects.
"""

from __future__ import annotations

from research_intel.mcp.mcp_server import ResearchIntelMcpServer
from research_intel.mcp.protocol import (
    DEFAULT_CACHE_SCOPE,
    DEFAULT_DISCOVER_TTL_MS,
    DEFAULT_UI_RESOURCE_MIME,
    DEFAULT_UI_RESOURCE_URI,
    DEPRECATED_METHODS,
    MCP_PROTOCOL_VERSION,
    McpProtocolDispatcher,
    build_confirmation_elicitation,
    build_form_elicitation,
)
from research_intel.mcp.tools import (
    TOOL_NAMES,
    WorkspaceBoundaryError,
    audit_workspace,
    discover_sources,
    execute_tool,
    export_artifact,
    get_tool_definitions,
    query_evidence,
    resolve_confined_output_path,
    validate_workspace_path,
    verify_catalog,
)
from research_intel.mcp.transports import (
    DEFAULT_AUTH_TOKEN_ENV,
    DEFAULT_HTTP_HOST,
    DEFAULT_HTTP_PORT,
    STDIO_TRUST_WARNING_PREFIX,
    StreamableHttpMcpServer,
    create_streamable_http_app,
    format_stdio_trust_warning,
    serve_stdio,
    serve_streamable_http,
)

__all__ = [
    "DEFAULT_AUTH_TOKEN_ENV",
    "DEFAULT_CACHE_SCOPE",
    "DEFAULT_DISCOVER_TTL_MS",
    "DEFAULT_HTTP_HOST",
    "DEFAULT_HTTP_PORT",
    "DEFAULT_UI_RESOURCE_MIME",
    "DEFAULT_UI_RESOURCE_URI",
    "DEPRECATED_METHODS",
    "MCP_PROTOCOL_VERSION",
    "McpProtocolDispatcher",
    "ResearchIntelMcpServer",
    "STDIO_TRUST_WARNING_PREFIX",
    "StreamableHttpMcpServer",
    "TOOL_NAMES",
    "WorkspaceBoundaryError",
    "audit_workspace",
    "build_confirmation_elicitation",
    "build_form_elicitation",
    "create_streamable_http_app",
    "discover_sources",
    "execute_tool",
    "export_artifact",
    "format_stdio_trust_warning",
    "get_tool_definitions",
    "query_evidence",
    "resolve_confined_output_path",
    "serve_stdio",
    "serve_streamable_http",
    "validate_workspace_path",
    "verify_catalog",
]
