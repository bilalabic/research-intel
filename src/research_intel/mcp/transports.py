"""MCP 2026-07-28 transports: local Stdio (stderr trust warning) & Streamable HTTP (OAuth 2.1).

Strictly adheres to ADR-006:
- Local ``stdio`` prints an explicit zero-sandbox OS trust-boundary warning to ``stderr`` ONLY
  and never corrupts line-delimited UTF-8 JSON-RPC 2.0 frames on ``stdout``.
- Streamable HTTP serves ``POST /mcp`` returning ``application/json`` JSON-RPC 2.0 with ZERO
  deprecated ``2024-11-05`` SSE endpoints and constant-time OAuth 2.1 Bearer authentication.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol, TextIO

from research_intel.mcp.protocol import (
    MCP_PROTOCOL_VERSION,
    PARSE_ERROR,
    jsonrpc_error,
)

DEFAULT_AUTH_TOKEN_ENV = "RI_MCP_AUTH_TOKEN"
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765
DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024

STDIO_TRUST_WARNING_PREFIX = (
    "[SECURITY WARNING] research-intel MCP stdio transport runs with local OS user "
    "privileges and NO process sandbox (ADR-006 / MCP Local Server Security). "
    "Workspace access is strictly locked to allowed_workspace_root="
)


class McpRequestHandler(Protocol):
    """Minimal protocol implemented by ``ResearchIntelMcpServer`` and ``McpProtocolDispatcher``."""

    allowed_workspace_root: Path

    def handle_raw(self, raw_payload: str | bytes) -> dict[str, Any] | None:
        """Parse and dispatch a raw JSON-RPC 2.0 message."""


def format_stdio_trust_warning(allowed_workspace_root: Path) -> str:
    """Return the single-line stderr security warning for local stdio transport."""
    return (
        f"{STDIO_TRUST_WARNING_PREFIX}{allowed_workspace_root} "
        f"(MCP {MCP_PROTOCOL_VERSION}, stateless).\n"
    )


def serve_stdio(
    server: McpRequestHandler,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Serve line-delimited UTF-8 JSON-RPC 2.0 over ``stdin``/``stdout`` until EOF.

    Always emits an explicit local zero-sandbox trust-boundary warning to ``stderr`` ONLY.
    """
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr

    err_stream.write(format_stdio_trust_warning(server.allowed_workspace_root))
    err_stream.flush()

    try:
        while True:
            raw_line = in_stream.readline()
            if raw_line == "":
                break
            stripped = raw_line.strip()
            if not stripped:
                continue
            response = server.handle_raw(stripped)
            if response is not None:
                out_stream.write(
                    json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n"
                )
                out_stream.flush()
    except KeyboardInterrupt:
        return 0
    return 0


def _verify_bearer_token(
    auth_header: str | None,
    expected_token: str,
) -> tuple[bool, str, str]:
    """Constant-time OAuth 2.1 Bearer verification using ``hmac.compare_digest``.

    Returns:
        ``(ok, error_code, www_authenticate_header)``
    """
    if not expected_token:
        return (
            False,
            "server_auth_unconfigured",
            'Bearer realm="research-intel", error="invalid_token"',
        )

    if not auth_header or not auth_header.strip():
        return (
            False,
            "unauthorized",
            'Bearer realm="research-intel"',
        )

    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return (
            False,
            "invalid_token",
            'Bearer realm="research-intel", error="invalid_token"',
        )

    provided = parts[1].strip()
    if not provided:
        return (
            False,
            "invalid_token",
            'Bearer realm="research-intel", error="invalid_token"',
        )

    if not hmac.compare_digest(provided.encode("utf-8"), expected_token.encode("utf-8")):
        return (
            False,
            "invalid_token",
            'Bearer realm="research-intel", error="invalid_token"',
        )

    return True, "", ""


class StreamableHttpMcpServer(ThreadingHTTPServer):
    """Stdlib ``ThreadingHTTPServer`` carrying MCP Streamable HTTP configuration."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        mcp_server: McpRequestHandler,
        require_auth: bool = False,
        auth_token_env: str = DEFAULT_AUTH_TOKEN_ENV,
        expected_token: str | None = None,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        self.mcp_server = mcp_server
        self.require_auth = bool(require_auth)
        self.auth_token_env = str(auth_token_env)
        self.expected_token = expected_token
        self.max_body_bytes = int(max_body_bytes)
        super().__init__(server_address, handler_class)

    def resolve_expected_token(self) -> str:
        """Resolve the active Bearer token (explicit override or environment variable)."""
        if self.expected_token is not None:
            return self.expected_token.strip()
        return (os.environ.get(self.auth_token_env) or "").strip()


def _make_streamable_http_handler() -> type[BaseHTTPRequestHandler]:
    class _McpStreamableHttpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        @property
        def _app(self) -> StreamableHttpMcpServer:
            return self.server  # type: ignore[return-value]

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Suppress unredacted stdlib HTTP access logs so tokens never leak to stderr.
            return

        def _send_json(
            self,
            status: HTTPStatus,
            payload: dict[str, Any] | None,
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = (
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                if payload is not None
                else b""
            )
            self.send_response(int(status))
            self.send_header("MCP-Protocol-Version", MCP_PROTOCOL_VERSION)
            self.send_header("Cache-Control", "no-store")
            if payload is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for key, val in extra_headers.items():
                    self.send_header(key, val)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _check_auth(self, parsed_url: urllib.parse.SplitResult) -> bool:
            if not self._app.require_auth:
                return True

            # OAuth 2.1 forbids passing bearer credentials in query parameters
            query_keys = {k.lower() for k, _ in urllib.parse.parse_qsl(parsed_url.query)}
            if query_keys & {"access_token", "token", "bearer"}:
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {
                        "error": "invalid_request",
                        "message": "OAuth 2.1 prohibits Bearer tokens in URL query parameters.",
                    },
                    extra_headers={
                        "WWW-Authenticate": 'Bearer realm="research-intel", error="invalid_request"'
                    },
                )
                return False

            expected = self._app.resolve_expected_token()
            ok, err_code, challenge = _verify_bearer_token(
                self.headers.get("Authorization"),
                expected,
            )
            if not ok:
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {
                        "error": err_code,
                        "message": "Valid OAuth 2.1 Bearer token required for POST /mcp.",
                    },
                    extra_headers={"WWW-Authenticate": challenge},
                )
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path in {"/mcp", "/sse", "/messages"}:
                self._send_json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    {
                        "error": "method_not_allowed",
                        "message": (
                            "Deprecated 2024-11-05 SSE transport is disabled in MCP "
                            f"{MCP_PROTOCOL_VERSION}; use Streamable HTTP POST /mcp."
                        ),
                    },
                    extra_headers={"Allow": "POST"},
                )
                return
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": "not_found", "message": f"Unknown endpoint {parsed.path!r}."},
            )

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/mcp":
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "not_found", "message": "Only POST /mcp is served."},
                )
                return

            if not self._check_auth(parsed):
                return

            raw_len = self.headers.get("Content-Length")
            try:
                content_length = int(raw_len) if raw_len is not None else 0
            except ValueError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    jsonrpc_error(None, PARSE_ERROR, "Invalid Content-Length header."),
                )
                return

            if content_length < 0:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    jsonrpc_error(None, PARSE_ERROR, "Negative Content-Length header."),
                )
                return

            if content_length > self._app.max_body_bytes:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {
                        "error": "payload_too_large",
                        "message": (
                            f"Request body exceeds limit of {self._app.max_body_bytes} bytes."
                        ),
                    },
                )
                return

            raw_body = self.rfile.read(content_length) if content_length > 0 else b""
            try:
                decoded = raw_body.decode("utf-8-sig")
                parsed_json = json.loads(decoded)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    jsonrpc_error(None, PARSE_ERROR, f"Invalid UTF-8 JSON body: {exc}"),
                )
                return

            response = self._app.mcp_server.handle_raw(json.dumps(parsed_json, ensure_ascii=False))
            if response is None:
                self._send_json(HTTPStatus.ACCEPTED, None)
                return

            self._send_json(HTTPStatus.OK, response)

    return _McpStreamableHttpHandler


def create_streamable_http_app(
    server: McpRequestHandler,
    *,
    host: str = DEFAULT_HTTP_HOST,
    port: int = DEFAULT_HTTP_PORT,
    require_auth: bool = False,
    auth_token_env: str = DEFAULT_AUTH_TOKEN_ENV,
    expected_token: str | None = None,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
) -> StreamableHttpMcpServer:
    """Create a configured stdlib Streamable HTTP ``POST /mcp`` server instance."""
    handler_cls = _make_streamable_http_handler()
    return StreamableHttpMcpServer(
        (host, int(port)),
        handler_cls,
        mcp_server=server,
        require_auth=require_auth,
        auth_token_env=auth_token_env,
        expected_token=expected_token,
        max_body_bytes=max_body_bytes,
    )


def serve_streamable_http(
    server: McpRequestHandler,
    *,
    host: str = DEFAULT_HTTP_HOST,
    port: int = DEFAULT_HTTP_PORT,
    require_auth: bool = False,
    auth_token_env: str = DEFAULT_AUTH_TOKEN_ENV,
    expected_token: str | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the Streamable HTTP ``POST /mcp`` server until interrupted."""
    err_stream = stderr if stderr is not None else sys.stderr
    httpd = create_streamable_http_app(
        server,
        host=host,
        port=port,
        require_auth=require_auth,
        auth_token_env=auth_token_env,
        expected_token=expected_token,
    )
    bound_host, bound_port = httpd.server_address[:2]
    auth_label = f"OAuth2.1-Bearer(env={auth_token_env})" if require_auth else "disabled"
    err_stream.write(
        f"[research-intel] Streamable HTTP MCP {MCP_PROTOCOL_VERSION} listening on "
        f"http://{bound_host}:{bound_port}/mcp (auth={auth_label}, "
        f"workspace={server.allowed_workspace_root})\n"
    )
    err_stream.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        httpd.server_close()
    return 0


__all__ = [
    "DEFAULT_AUTH_TOKEN_ENV",
    "DEFAULT_HTTP_HOST",
    "DEFAULT_HTTP_PORT",
    "DEFAULT_MAX_BODY_BYTES",
    "McpRequestHandler",
    "STDIO_TRUST_WARNING_PREFIX",
    "StreamableHttpMcpServer",
    "create_streamable_http_app",
    "format_stdio_trust_warning",
    "serve_stdio",
    "serve_streamable_http",
]
