"""MCP 2026-07-28 transports: local Stdio (stderr trust warning) & Streamable HTTP (OAuth 2.1).

Strictly adheres to ADR-006:
- Local ``stdio`` prints an explicit zero-sandbox OS trust-boundary warning to ``stderr`` ONLY
  and never corrupts line-delimited UTF-8 JSON-RPC 2.0 frames on ``stdout``.
- Streamable HTTP serves ``POST /mcp`` returning ``application/json`` JSON-RPC 2.0 with ZERO
  deprecated ``2024-11-05`` SSE endpoints and constant-time OAuth 2.1 Bearer authentication.
"""

from __future__ import annotations

import hmac
import io
import ipaddress
import json
import os
import socket
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol, TextIO

from research_intel.mcp.protocol import (
    HEADER_MISMATCH_ERROR,
    MCP_PROTOCOL_VERSION,
    META_PROTOCOL_VERSION_KEY,
    PARSE_ERROR,
    UNSUPPORTED_PROTOCOL_VERSION_ERROR,
    _extract_request_meta,
    _is_valid_jsonrpc_id,
    dumps_json_strict,
    exceeds_json_depth,
    jsonrpc_error,
)

DEFAULT_AUTH_TOKEN_ENV = "RI_MCP_AUTH_TOKEN"
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765
DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_STDIO_LINE_BYTES = DEFAULT_MAX_BODY_BYTES
DEFAULT_HTTP_TIMEOUT_SEC = 15.0
DEFAULT_MAX_CONNECTIONS = 32

OAUTH_PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"
OAUTH_BEARER_METHODS_SUPPORTED: tuple[str, ...] = ("header",)
OAUTH_SCOPES_SUPPORTED: tuple[str, ...] = (
    "research-intel:read",
    "research-intel:write",
)

_LOOPBACK_HOSTNAMES: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_WILDCARD_HOSTS: frozenset[str] = frozenset({"0.0.0.0", "::", "*", ""})

STDIO_TRUST_WARNING_PREFIX = (
    "[SECURITY WARNING] research-intel MCP stdio transport runs with local OS user "
    "privileges and NO process sandbox (ADR-006 / MCP Local Server Security). "
    "Workspace access is strictly locked to allowed_workspace_root="
)


def is_loopback_host(host: str) -> bool:
    """Return True iff ``host`` resolves statically to a local loopback address/hostname."""
    cleaned = str(host).strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return False
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _normalize_allowed_host(host: str) -> str:
    cleaned = str(host).strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    return cleaned


def _parse_host_header(raw_host: str) -> tuple[str, int | None] | None:
    """Parse an HTTP ``Host`` header into ``(hostname_lower, port)`` or ``None`` if malformed."""
    val = raw_host.strip()
    if not val or any(ch in val for ch in ("/", "\\", "@", " ", "\t", "\r", "\n", "?", "#")):
        return None
    try:
        parsed = urllib.parse.urlsplit(f"http://{val}")
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not hostname or parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path or parsed.query or parsed.fragment:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    return hostname.lower(), port


def _parse_origin_header(raw_origin: str) -> tuple[str, str] | None:
    """Parse an HTTP ``Origin`` header into ``(hostname_lower, normalized_origin)`` or ``None``."""
    val = raw_origin.strip()
    if not val or val.lower() == "null":
        return None
    if any(ch in val for ch in (" ", "\t", "\r", "\n")):
        return None
    try:
        parsed = urllib.parse.urlsplit(val)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path or parsed.query or parsed.fragment:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    host_lower = parsed.hostname.lower()
    host_fmt = f"[{host_lower}]" if ":" in host_lower else host_lower
    normalized = f"{scheme}://{host_fmt}:{port}" if port is not None else f"{scheme}://{host_fmt}"
    return host_lower, normalized


def _is_valid_json_content_type(raw_ct: str) -> bool:
    """Validate ``Content-Type`` is strictly ``application/json`` (optional UTF-8 charset)."""
    parts = [segment.strip() for segment in raw_ct.split(";")]
    if not parts or parts[0].lower() != "application/json":
        return False
    for param in parts[1:]:
        if not param:
            continue
        if "=" not in param:
            return False
        key, val = param.split("=", 1)
        if key.strip().lower() == "charset":
            charset = val.strip().strip('"').strip("'").lower()
            if charset not in {"utf-8", "utf8"}:
                return False
    return True


def _reconfigure_utf8_stream(stream: Any) -> None:
    """Safely reconfigure a text stream (including Windows 11 ``sys.stdin``) to UTF-8."""
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError, AttributeError):
            pass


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


def _read_bounded_stdio_line(
    in_stream: TextIO,
    max_line_bytes: int,
) -> tuple[str | None, bool]:
    """Read one line enforcing a byte-safe UTF-8 cap without buffering 4x multi-byte chars.

    Returns ``(line_or_None_at_eof, oversized)``. When ``oversized`` is True, the remainder
    of the physical line up to ``\\n`` or EOF has already been drained and discarded.
    """
    chunk_chars = max(1, min(4096, (max_line_bytes // 4) or 1))
    chunks: list[str] = []
    total_bytes = 0

    while True:
        chunk = in_stream.readline(chunk_chars)
        if chunk == "":
            if not chunks:
                return None, False
            return "".join(chunks), False

        total_bytes += len(chunk.encode("utf-8", errors="replace"))
        if total_bytes > max_line_bytes:
            if not chunk.endswith("\n"):
                drain_size = max(chunk_chars, 4096)
                while True:
                    discarded = in_stream.readline(drain_size)
                    if not discarded or discarded.endswith("\n"):
                        break
            return "", True

        chunks.append(chunk)
        if chunk.endswith("\n"):
            return "".join(chunks), False


def serve_stdio(
    server: McpRequestHandler,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    max_line_bytes: int = DEFAULT_MAX_STDIO_LINE_BYTES,
) -> int:
    """Serve line-delimited UTF-8 JSON-RPC 2.0 over ``stdin``/``stdout`` until EOF.

    Always reconfigures default OS stdio streams to UTF-8 (Windows 11 safe) and emits an
    explicit local zero-sandbox trust-boundary warning to ``stderr`` ONLY.
    """
    if max_line_bytes < 1:
        raise ValueError(f"max_line_bytes must be >= 1, got {max_line_bytes}.")

    if stdin is None:
        _reconfigure_utf8_stream(sys.stdin)
    if stdout is None:
        _reconfigure_utf8_stream(sys.stdout)
    if stderr is None:
        _reconfigure_utf8_stream(sys.stderr)

    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr

    err_stream.write(format_stdio_trust_warning(server.allowed_workspace_root))
    err_stream.flush()

    try:
        while True:
            raw_line, oversized = _read_bounded_stdio_line(in_stream, max_line_bytes)
            if raw_line is None:
                break
            if oversized:
                err_resp = jsonrpc_error(
                    None,
                    PARSE_ERROR,
                    f"Stdio JSON-RPC frame exceeds limit of {max_line_bytes} bytes.",
                )
                out_stream.write(dumps_json_strict(err_resp, separators=(",", ":")) + "\n")
                out_stream.flush()
                continue
            stripped = raw_line.strip()
            if not stripped:
                continue
            response = server.handle_raw(stripped)
            if response is not None:
                out_stream.write(dumps_json_strict(response, separators=(",", ":")) + "\n")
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


def _normalize_public_base_url(raw_url: str) -> str:
    """Validate and normalize an RFC 9728 ``public_base_url`` (http/https, no query/fragment)."""
    raw_str = str(raw_url)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_str):
        raise ValueError(f"Invalid public_base_url: {raw_url!r}")
    val = raw_str.strip()
    if not val or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in val):
        raise ValueError(f"Invalid public_base_url: {raw_url!r}")
    try:
        parsed = urllib.parse.urlsplit(val)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid public_base_url: {raw_url!r}") from exc
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(
            f"public_base_url must use 'http' or 'https' scheme, got {raw_url!r}."
        )
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError(
            f"public_base_url must specify a clean host without credentials: {raw_url!r}"
        )
    if parsed.query or parsed.fragment:
        raise ValueError(f"public_base_url must not contain query or fragment: {raw_url!r}")
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Invalid port in public_base_url: {raw_url!r}")
    host_lower = parsed.hostname.lower()
    host_fmt = f"[{host_lower}]" if ":" in host_lower else host_lower
    authority = f"{host_fmt}:{port}" if port is not None else host_fmt
    clean_path = parsed.path.rstrip("/")
    return f"{scheme}://{authority}{clean_path}"


def _normalize_authorization_servers(raw_servers: Iterable[str]) -> tuple[str, ...]:
    """Validate and deduplicate RFC 9728 OAuth 2.1 ``authorization_servers`` issuer URLs."""
    seen: set[str] = set()
    normalized: list[str] = []
    for entry in raw_servers:
        raw_entry = str(entry)
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_entry):
            raise ValueError(f"Invalid authorization_servers entry: {entry!r}")
        val = raw_entry.strip()
        if not val or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in val):
            raise ValueError(f"Invalid authorization_servers entry: {entry!r}")
        try:
            parsed = urllib.parse.urlsplit(val)
            port = parsed.port
        except ValueError as exc:
            raise ValueError(f"Invalid authorization_servers entry: {entry!r}") from exc
        scheme = parsed.scheme.lower()
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError(f"Invalid authorization_servers host: {entry!r}")
        if parsed.query or parsed.fragment:
            raise ValueError(
                f"authorization_servers issuer must not include query or fragment: {entry!r}"
            )
        if port is not None and not (1 <= port <= 65535):
            raise ValueError(f"Invalid port in authorization_servers entry: {entry!r}")
        if scheme == "https":
            pass
        elif scheme == "http" and is_loopback_host(parsed.hostname):
            pass
        else:
            raise ValueError(
                "authorization_servers entries must use https:// (or http:// on loopback): "
                f"{entry!r}"
            )
        host_lower = parsed.hostname.lower()
        host_fmt = f"[{host_lower}]" if ":" in host_lower else host_lower
        authority = f"{host_fmt}:{port}" if port is not None else host_fmt
        clean_path = parsed.path.rstrip("/")
        canon = f"{scheme}://{authority}{clean_path}"
        if canon not in seen:
            seen.add(canon)
            normalized.append(canon)
    return tuple(normalized)


class StreamableHttpMcpServer(ThreadingHTTPServer):
    """Stdlib ``ThreadingHTTPServer`` carrying hardened MCP Streamable HTTP configuration."""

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
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        request_timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
        allowed_hosts: Iterable[str] | None = None,
        allowed_origins: Iterable[str] | None = None,
        public_base_url: str | None = None,
        authorization_servers: Iterable[str] | None = None,
    ) -> None:
        bind_host = str(server_address[0]).strip()
        if max_body_bytes < 1:
            raise ValueError(f"max_body_bytes must be >= 1, got {max_body_bytes}.")
        if max_connections < 1:
            raise ValueError(f"max_connections must be >= 1, got {max_connections}.")
        if request_timeout <= 0.0:
            raise ValueError(f"request_timeout must be > 0, got {request_timeout}.")

        self.mcp_server = mcp_server
        self.require_auth = bool(require_auth)
        self.auth_token_env = str(auth_token_env)
        self.expected_token = expected_token
        self.max_body_bytes = int(max_body_bytes)
        self.max_connections = int(max_connections)
        self.request_timeout = float(request_timeout)
        self.public_base_url: str | None = (
            _normalize_public_base_url(public_base_url) if public_base_url is not None else None
        )
        self.authorization_servers: tuple[str, ...] = (
            _normalize_authorization_servers(authorization_servers)
            if authorization_servers is not None
            else ()
        )

        # Fail closed: non-loopback binds MUST require OAuth 2.1 Bearer auth with a token
        if not is_loopback_host(bind_host):
            if not self.require_auth:
                raise ValueError(
                    f"Binding Streamable HTTP MCP to non-loopback host {bind_host!r} "
                    "requires require_auth=True (OAuth 2.1 Bearer)."
                )
            if not self.resolve_expected_token():
                raise ValueError(
                    f"Binding Streamable HTTP MCP to non-loopback host {bind_host!r} "
                    "requires a non-empty Bearer token in expected_token or "
                    f"{self.auth_token_env!r}."
                )

        if allowed_hosts is not None:
            normalized_hosts = {
                _normalize_allowed_host(h) for h in allowed_hosts if _normalize_allowed_host(h)
            }
            if not normalized_hosts:
                raise ValueError("allowed_hosts must contain at least one non-empty hostname.")
            self.allowed_hosts: frozenset[str] = frozenset(normalized_hosts)
        else:
            host_set = set(_LOOPBACK_HOSTNAMES)
            bind_norm = _normalize_allowed_host(bind_host)
            if bind_norm and bind_norm not in _WILDCARD_HOSTS:
                host_set.add(bind_norm)
            self.allowed_hosts = frozenset(host_set)

        if allowed_origins is not None:
            norm_origins: set[str] = set()
            for origin in allowed_origins:
                parsed = _parse_origin_header(str(origin))
                if parsed is None:
                    raise ValueError(f"Invalid allowed_origins entry: {origin!r}")
                norm_origins.add(parsed[1])
            self.allowed_origins: frozenset[str] | None = frozenset(norm_origins)
        else:
            self.allowed_origins = None

        self._conn_semaphore = threading.BoundedSemaphore(self.max_connections)
        super().__init__(server_address, handler_class)

    def resolve_expected_token(self) -> str:
        """Resolve the active Bearer token (explicit override or environment variable)."""
        if self.expected_token is not None:
            return self.expected_token.strip()
        return (os.environ.get(self.auth_token_env) or "").strip()

    def process_request(self, request: Any, client_address: Any) -> None:
        """Enforce bounded concurrent connection handling (anti-Slowloris / thread cap)."""
        if not self._conn_semaphore.acquire(blocking=False):
            try:
                body = json.dumps(
                    {
                        "error": "server_busy",
                        "message": "Maximum concurrent HTTP connections exceeded.",
                    },
                    separators=(",", ":"),
                ).encode("utf-8")
                resp = (
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    b"Cache-Control: no-store\r\n"
                    b"Connection: close\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )
                request.settimeout(2.0)
                request.sendall(resp)
                try:
                    request.shutdown(socket.SHUT_WR)
                    request.settimeout(0.1)
                    request.recv(4096)
                except OSError:
                    pass
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return

        try:
            thread = threading.Thread(
                target=self._process_request_thread_bounded,
                args=(request, client_address),
                daemon=self.daemon_threads,
            )
            thread.start()
        except BaseException:
            self._conn_semaphore.release()
            self.shutdown_request(request)
            raise

    def _process_request_thread_bounded(self, request: Any, client_address: Any) -> None:
        try:
            self.process_request_thread(request, client_address)
        finally:
            self._conn_semaphore.release()


class _DeadlineSocketIO(io.RawIOBase):
    """Non-owning raw socket reader enforcing a monotonic wall-clock request deadline.

    Prevents Slowloris attacks that trickle 1 byte before each per-``recv()`` timeout by
    shrinking ``sock.settimeout(deadline - time.monotonic())`` prior to every read.
    """

    def __init__(
        self,
        sock: socket.socket,
        get_deadline: Callable[[], float],
    ) -> None:
        super().__init__()
        self._sock = sock
        self._get_deadline = get_deadline
        self.bytes_read: int = 0
        self.timed_out: bool = False

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        while True:
            remaining = self._get_deadline() - time.monotonic()
            if remaining <= 0.0:
                self.timed_out = True
                raise TimeoutError("HTTP request wall-clock deadline exceeded.")
            self._sock.settimeout(remaining)
            try:
                n = self._sock.recv_into(b)
            except InterruptedError:
                continue
            except TimeoutError:
                self.timed_out = True
                raise
            if n > 0:
                self.bytes_read += n
            return n


def _make_streamable_http_handler(
    *,
    request_timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
) -> type[BaseHTTPRequestHandler]:
    class _McpStreamableHttpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = float(request_timeout)

        @property
        def _app(self) -> StreamableHttpMcpServer:
            return self.server  # type: ignore[return-value]

        def setup(self) -> None:
            super().setup()
            self._request_deadline: float = time.monotonic() + self._app.request_timeout
            self._deadline_raw = _DeadlineSocketIO(
                self.connection,
                lambda: self._request_deadline,
            )
            self._response_sent: bool = False
            self._validated_origin: str | None = None
            self.request_version = self.protocol_version
            old_rfile = self.rfile
            self.rfile = io.BufferedReader(self._deadline_raw, buffer_size=8192)
            try:
                old_rfile.close()
            except OSError:
                pass

        def handle_one_request(self) -> None:
            self._request_deadline = time.monotonic() + self._app.request_timeout
            self._deadline_raw.timed_out = False
            self._response_sent = False
            self._validated_origin = None
            self.request_version = self.protocol_version
            start_bytes = self._deadline_raw.bytes_read
            super().handle_one_request()
            if self._deadline_raw.timed_out and not self._response_sent:
                self.close_connection = True
                if self._deadline_raw.bytes_read > start_bytes:
                    self._send_json(
                        HTTPStatus.REQUEST_TIMEOUT,
                        {
                            "error": "request_timeout",
                            "message": (
                                "HTTP request exceeded total wall-clock timeout deadline."
                            ),
                        },
                        close_connection=True,
                    )

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Suppress unredacted stdlib HTTP access logs so tokens never leak to stderr.
            return

        def _read_exact_body(self, content_length: int) -> bytes:
            """Read exactly ``content_length`` bytes bounded by ``self._request_deadline``."""
            if content_length <= 0:
                return b""
            chunks: list[bytes] = []
            remaining_bytes = content_length
            while remaining_bytes > 0:
                if self._request_deadline - time.monotonic() <= 0.0:
                    self._deadline_raw.timed_out = True
                    raise TimeoutError("HTTP request wall-clock deadline exceeded.")
                chunk = self.rfile.read(min(remaining_bytes, 65536))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining_bytes -= len(chunk)
            return b"".join(chunks)

        def _send_json(
            self,
            status: HTTPStatus,
            payload: dict[str, Any] | None,
            *,
            extra_headers: dict[str, str] | None = None,
            close_connection: bool = False,
        ) -> None:
            self._response_sent = True
            try:
                self.connection.settimeout(max(1.0, min(5.0, self._app.request_timeout)))
            except OSError:
                pass
            body = (
                dumps_json_strict(payload, separators=(",", ":")).encode("utf-8")
                if payload is not None
                else b""
            )
            if close_connection:
                self.close_connection = True
            self.send_response(int(status))
            self.send_header("MCP-Protocol-Version", MCP_PROTOCOL_VERSION)
            self.send_header("Cache-Control", "no-store")
            if payload is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if close_connection:
                self.send_header("Connection", "close")
            if extra_headers:
                for key, val in extra_headers.items():
                    self.send_header(key, val)
            try:
                self.end_headers()
                if body:
                    self.wfile.write(body)
            except OSError:
                self.close_connection = True

        def _check_host_and_origin(self) -> bool:
            self._validated_origin = None
            # 1. Strict Host header allowlist (anti-DNS-rebinding)
            host_headers = self.headers.get_all("Host") or []
            if len(host_headers) != 1:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {
                        "error": "forbidden_host",
                        "message": "Request must include exactly one valid Host header.",
                    },
                    close_connection=True,
                )
                return False

            parsed_host = _parse_host_header(host_headers[0])
            if parsed_host is None or parsed_host[0] not in self._app.allowed_hosts:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {
                        "error": "forbidden_host",
                        "message": "Request Host header is not in the server allowlist.",
                    },
                    close_connection=True,
                )
                return False

            # 2. Strict Origin validation when present (anti-CSRF & browser DNS rebinding)
            origin_headers = self.headers.get_all("Origin") or []
            if len(origin_headers) > 1:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {
                        "error": "forbidden_origin",
                        "message": "Multiple Origin headers are not permitted.",
                    },
                    close_connection=True,
                )
                return False

            if len(origin_headers) == 1:
                parsed_origin = _parse_origin_header(origin_headers[0])
                if parsed_origin is None:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {
                            "error": "forbidden_origin",
                            "message": "Invalid or disallowed Origin header.",
                        },
                        close_connection=True,
                    )
                    return False
                origin_host, origin_norm = parsed_origin
                if self._app.allowed_origins is not None:
                    allowed = origin_norm in self._app.allowed_origins
                else:
                    allowed = is_loopback_host(origin_host)
                if not allowed:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {
                            "error": "forbidden_origin",
                            "message": "Origin header is not permitted by this MCP server.",
                        },
                        close_connection=True,
                    )
                    return False
                self._validated_origin = origin_norm

            return True

        def _check_content_type(self) -> bool:
            ct_headers = self.headers.get_all("Content-Type") or []
            if len(ct_headers) != 1 or not _is_valid_json_content_type(ct_headers[0]):
                self._send_json(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {
                        "error": "unsupported_media_type",
                        "message": "POST /mcp requires 'Content-Type: application/json'.",
                    },
                    close_connection=True,
                )
                return False
            return True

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
                    close_connection=True,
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
                    close_connection=True,
                )
                return False
            return True

        def _parse_sep2243_headers(
            self,
        ) -> tuple[bool, str | None, str | None, str | None]:
            """Validate SEP-2243 HTTP routing headers when provided (pre-body)."""
            proto_headers = self.headers.get_all("MCP-Protocol-Version") or []
            if len(proto_headers) > 1:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    jsonrpc_error(
                        None,
                        HEADER_MISMATCH_ERROR,
                        "Duplicate MCP-Protocol-Version headers rejected.",
                        data={"header": "MCP-Protocol-Version"},
                    ),
                    close_connection=True,
                )
                return False, None, None, None

            hdr_proto: str | None = None
            if len(proto_headers) == 1:
                hdr_proto = proto_headers[0].strip()
                if hdr_proto != MCP_PROTOCOL_VERSION:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        jsonrpc_error(
                            None,
                            UNSUPPORTED_PROTOCOL_VERSION_ERROR,
                            (
                                f"Unsupported MCP-Protocol-Version header {hdr_proto!r}; "
                                f"supported version is {MCP_PROTOCOL_VERSION!r}."
                            ),
                            data={
                                "header": "MCP-Protocol-Version",
                                "received": hdr_proto,
                                "supportedProtocolVersions": [MCP_PROTOCOL_VERSION],
                            },
                        ),
                        close_connection=True,
                    )
                    return False, None, None, None

            method_headers = self.headers.get_all("Mcp-Method") or []
            if len(method_headers) > 1:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    jsonrpc_error(
                        None,
                        HEADER_MISMATCH_ERROR,
                        "Duplicate Mcp-Method headers rejected.",
                        data={"header": "Mcp-Method"},
                    ),
                    close_connection=True,
                )
                return False, None, None, None
            hdr_method: str | None = None
            if len(method_headers) == 1:
                hdr_method = method_headers[0].strip()
                if not hdr_method:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        jsonrpc_error(
                            None,
                            HEADER_MISMATCH_ERROR,
                            "Empty Mcp-Method header rejected.",
                            data={"header": "Mcp-Method"},
                        ),
                        close_connection=True,
                    )
                    return False, None, None, None

            name_headers = self.headers.get_all("Mcp-Name") or []
            if len(name_headers) > 1:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    jsonrpc_error(
                        None,
                        HEADER_MISMATCH_ERROR,
                        "Duplicate Mcp-Name headers rejected.",
                        data={"header": "Mcp-Name"},
                    ),
                    close_connection=True,
                )
                return False, None, None, None
            hdr_name: str | None = None
            if len(name_headers) == 1:
                hdr_name = name_headers[0].strip()
                if not hdr_name:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        jsonrpc_error(
                            None,
                            HEADER_MISMATCH_ERROR,
                            "Empty Mcp-Name header rejected.",
                            data={"header": "Mcp-Name"},
                        ),
                        close_connection=True,
                    )
                    return False, None, None, None

            return True, hdr_proto, hdr_method, hdr_name

        def _validate_sep2243_body_equality(
            self,
            parsed_json: Any,
            *,
            hdr_proto: str | None,
            hdr_method: str | None,
            hdr_name: str | None,
        ) -> bool:
            """Verify SEP-2243 routing headers strictly equal JSON-RPC body fields."""
            if hdr_proto is None and hdr_method is None and hdr_name is None:
                return True

            req_id = (
                parsed_json.get("id")
                if isinstance(parsed_json, dict) and _is_valid_jsonrpc_id(parsed_json.get("id"))
                else None
            )
            body_method = parsed_json.get("method") if isinstance(parsed_json, dict) else None
            raw_params = parsed_json.get("params") if isinstance(parsed_json, dict) else None
            body_params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

            if hdr_proto is not None and isinstance(parsed_json, dict):
                body_meta = _extract_request_meta(parsed_json, body_params)
                for candidate in (
                    body_meta.get(META_PROTOCOL_VERSION_KEY),
                    body_meta.get("protocolVersion"),
                    body_params.get("protocolVersion"),
                ):
                    if isinstance(candidate, str) and candidate.strip():
                        if candidate.strip() != hdr_proto:
                            self._send_json(
                                HTTPStatus.BAD_REQUEST,
                                jsonrpc_error(
                                    req_id,
                                    HEADER_MISMATCH_ERROR,
                                    (
                                        f"MCP-Protocol-Version header {hdr_proto!r} does not "
                                        f"match body protocolVersion {candidate.strip()!r}."
                                    ),
                                    data={
                                        "header": "MCP-Protocol-Version",
                                        "headerValue": hdr_proto,
                                        "bodyValue": candidate.strip(),
                                    },
                                ),
                                close_connection=True,
                            )
                            return False

            if hdr_method is not None:
                if not isinstance(body_method, str) or hdr_method != body_method:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        jsonrpc_error(
                            req_id,
                            HEADER_MISMATCH_ERROR,
                            (
                                f"Mcp-Method header {hdr_method!r} does not match "
                                f"JSON-RPC method {body_method!r}."
                            ),
                            data={
                                "header": "Mcp-Method",
                                "headerValue": hdr_method,
                                "bodyValue": body_method,
                            },
                        ),
                        close_connection=True,
                    )
                    return False

            if hdr_name is not None:
                expected_name: Any = None
                if body_method in {"tools/call", "prompts/get", "skills/get"}:
                    expected_name = body_params.get("name")
                elif body_method == "resources/read":
                    expected_name = body_params.get("uri")
                elif body_method in {"tasks/get", "tasks/cancel"}:
                    expected_name = body_params.get("taskId")
                if not isinstance(expected_name, str) or hdr_name != expected_name:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        jsonrpc_error(
                            req_id,
                            HEADER_MISMATCH_ERROR,
                            (
                                f"Mcp-Name header {hdr_name!r} does not match "
                                f"JSON-RPC target name {expected_name!r}."
                            ),
                            data={
                                "header": "Mcp-Name",
                                "headerValue": hdr_name,
                                "bodyValue": expected_name,
                            },
                        ),
                        close_connection=True,
                    )
                    return False

            return True

        def _build_oauth_protected_resource_metadata(self) -> dict[str, Any]:
            """Build RFC 9728 OAuth 2.1 Protected Resource Metadata from config or Host."""
            if self._app.public_base_url:
                base = self._app.public_base_url
                resource_url = base if base.endswith("/mcp") else f"{base}/mcp"
            else:
                host_header = (self.headers.get("Host") or "").strip()
                parsed_host = _parse_host_header(host_header)
                if parsed_host is not None:
                    hostname, port = parsed_host
                    host_fmt = f"[{hostname}]" if ":" in hostname else hostname
                    authority = f"{host_fmt}:{port}" if port is not None else host_fmt
                else:
                    raw_host, bound_port = self._app.server_address[:2]
                    bound_str = (
                        raw_host.decode("utf-8", errors="replace")
                        if isinstance(raw_host, (bytes, bytearray))
                        else str(raw_host)
                    )
                    host_fmt = f"[{bound_str}]" if ":" in bound_str else bound_str
                    authority = f"{host_fmt}:{bound_port}"
                resource_url = f"http://{authority}/mcp"

            metadata: dict[str, Any] = {
                "resource": resource_url,
                "bearer_methods_supported": list(OAUTH_BEARER_METHODS_SUPPORTED),
                "scopes_supported": list(OAUTH_SCOPES_SUPPORTED),
                "resource_name": "Research Intelligence Kit MCP Server",
                "mcp_protocol_version": MCP_PROTOCOL_VERSION,
            }
            if self._app.authorization_servers:
                metadata["authorization_servers"] = list(self._app.authorization_servers)
            return metadata

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_host_and_origin():
                return

            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path in {
                OAUTH_PROTECTED_RESOURCE_PATH,
                f"{OAUTH_PROTECTED_RESOURCE_PATH}/mcp",
            }:
                cors_headers: dict[str, str] | None = None
                if self._validated_origin is not None:
                    cors_headers = {
                        "Access-Control-Allow-Origin": self._validated_origin,
                        "Vary": "Origin",
                    }
                self._send_json(
                    HTTPStatus.OK,
                    self._build_oauth_protected_resource_metadata(),
                    extra_headers=cors_headers,
                )
                return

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
                    close_connection=True,
                )
                return
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": "not_found", "message": f"Unknown endpoint {parsed.path!r}."},
                close_connection=True,
            )

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._check_host_and_origin():
                return

            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path in {"/mcp", "/sse", "/messages"}:
                self._send_json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    {
                        "error": "method_not_allowed",
                        "message": (
                            f"Stateless MCP {MCP_PROTOCOL_VERSION} server maintains no sessions; "
                            "DELETE /mcp is not supported. Use Streamable HTTP POST /mcp."
                        ),
                    },
                    extra_headers={"Allow": "POST"},
                    close_connection=True,
                )
                return
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": "not_found", "message": f"Unknown endpoint {parsed.path!r}."},
                close_connection=True,
            )

        def do_OPTIONS(self) -> None:  # noqa: N802
            if not self._check_host_and_origin():
                return

            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/mcp":
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "not_found", "message": f"Unknown endpoint {parsed.path!r}."},
                    close_connection=True,
                )
                return

            headers: dict[str, str] = {
                "Allow": "POST, OPTIONS",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": (
                    "Authorization, Content-Type, MCP-Protocol-Version, Mcp-Method, Mcp-Name"
                ),
                "Access-Control-Max-Age": "600",
            }
            if self._validated_origin is not None:
                headers["Access-Control-Allow-Origin"] = self._validated_origin
                headers["Vary"] = "Origin"
            self._send_json(HTTPStatus.NO_CONTENT, None, extra_headers=headers)

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_host_and_origin():
                return

            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/mcp":
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "not_found", "message": "Only POST /mcp is served."},
                    close_connection=True,
                )
                return

            if not self._check_auth(parsed):
                return

            if not self._check_content_type():
                return

            sep_ok, hdr_proto, hdr_method, hdr_name = self._parse_sep2243_headers()
            if not sep_ok:
                return

            # Reject Transfer-Encoding (including chunked / CL.TE smuggling) with 411 + close
            te_headers = [h.strip() for h in (self.headers.get_all("Transfer-Encoding") or []) if h]
            if te_headers:
                self._send_json(
                    HTTPStatus.LENGTH_REQUIRED,
                    {
                        "error": "length_required",
                        "message": (
                            "Transfer-Encoding is not supported; send an explicit "
                            "Content-Length header."
                        ),
                    },
                    close_connection=True,
                )
                return

            cl_headers = self.headers.get_all("Content-Length") or []
            if len(cl_headers) == 0:
                self._send_json(
                    HTTPStatus.LENGTH_REQUIRED,
                    {
                        "error": "length_required",
                        "message": "POST /mcp requires an explicit Content-Length header.",
                    },
                    close_connection=True,
                )
                return
            if len(cl_headers) > 1:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    jsonrpc_error(None, PARSE_ERROR, "Duplicate Content-Length headers rejected."),
                    close_connection=True,
                )
                return

            raw_len = cl_headers[0].strip()
            if raw_len.startswith("-"):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    jsonrpc_error(None, PARSE_ERROR, "Negative Content-Length header."),
                    close_connection=True,
                )
                return
            if not raw_len or not raw_len.isascii() or not raw_len.isdigit():
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    jsonrpc_error(None, PARSE_ERROR, "Invalid Content-Length header."),
                    close_connection=True,
                )
                return

            content_length = int(raw_len)
            if content_length > self._app.max_body_bytes:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {
                        "error": "payload_too_large",
                        "message": (
                            f"Request body exceeds limit of {self._app.max_body_bytes} bytes."
                        ),
                    },
                    close_connection=True,
                )
                return

            try:
                raw_body = self._read_exact_body(content_length)
            except (TimeoutError, OSError):
                self._send_json(
                    HTTPStatus.REQUEST_TIMEOUT,
                    {
                        "error": "request_timeout",
                        "message": "Timed out while reading HTTP request body.",
                    },
                    close_connection=True,
                )
                return

            if len(raw_body) != content_length:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    jsonrpc_error(None, PARSE_ERROR, "Incomplete HTTP request body."),
                    close_connection=True,
                )
                return

            try:
                decoded = raw_body.decode("utf-8-sig")
                if exceeds_json_depth(decoded):
                    raise RecursionError("JSON nesting depth exceeded")
                parsed_json = json.loads(decoded)
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    jsonrpc_error(
                        None,
                        PARSE_ERROR,
                        "Invalid or excessively nested UTF-8 JSON request body.",
                    ),
                    close_connection=True,
                )
                return

            if not self._validate_sep2243_body_equality(
                parsed_json,
                hdr_proto=hdr_proto,
                hdr_method=hdr_method,
                hdr_name=hdr_name,
            ):
                return

            handle_req = getattr(self._app.mcp_server, "handle_request", None)
            if callable(handle_req):
                response = handle_req(parsed_json)
            else:
                response = self._app.mcp_server.handle_raw(decoded)

            cors_headers: dict[str, str] | None = None
            if self._validated_origin is not None:
                cors_headers = {
                    "Access-Control-Allow-Origin": self._validated_origin,
                    "Access-Control-Expose-Headers": "MCP-Protocol-Version",
                    "Vary": "Origin",
                }

            if response is None:
                self._send_json(HTTPStatus.ACCEPTED, None, extra_headers=cors_headers)
                return

            self._send_json(HTTPStatus.OK, response, extra_headers=cors_headers)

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
    max_connections: int = DEFAULT_MAX_CONNECTIONS,
    request_timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
    allowed_hosts: Iterable[str] | None = None,
    allowed_origins: Iterable[str] | None = None,
    public_base_url: str | None = None,
    authorization_servers: Iterable[str] | None = None,
) -> StreamableHttpMcpServer:
    """Create a configured stdlib Streamable HTTP ``POST /mcp`` server instance."""
    handler_cls = _make_streamable_http_handler(request_timeout=request_timeout)
    return StreamableHttpMcpServer(
        (host, int(port)),
        handler_cls,
        mcp_server=server,
        require_auth=require_auth,
        auth_token_env=auth_token_env,
        expected_token=expected_token,
        max_body_bytes=max_body_bytes,
        max_connections=max_connections,
        request_timeout=request_timeout,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
        public_base_url=public_base_url,
        authorization_servers=authorization_servers,
    )


def serve_streamable_http(
    server: McpRequestHandler,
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
    public_base_url: str | None = None,
    authorization_servers: Iterable[str] | None = None,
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
        max_body_bytes=max_body_bytes,
        max_connections=max_connections,
        request_timeout=request_timeout,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
        public_base_url=public_base_url,
        authorization_servers=authorization_servers,
    )
    raw_host, bound_port = httpd.server_address[:2]
    bound_host = (
        raw_host.decode("utf-8", errors="replace")
        if isinstance(raw_host, (bytes, bytearray))
        else str(raw_host)
    )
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
    "DEFAULT_HTTP_TIMEOUT_SEC",
    "DEFAULT_MAX_BODY_BYTES",
    "DEFAULT_MAX_CONNECTIONS",
    "DEFAULT_MAX_STDIO_LINE_BYTES",
    "McpRequestHandler",
    "OAUTH_BEARER_METHODS_SUPPORTED",
    "OAUTH_PROTECTED_RESOURCE_PATH",
    "OAUTH_SCOPES_SUPPORTED",
    "STDIO_TRUST_WARNING_PREFIX",
    "StreamableHttpMcpServer",
    "create_streamable_http_app",
    "format_stdio_trust_warning",
    "is_loopback_host",
    "serve_stdio",
    "serve_streamable_http",
]
