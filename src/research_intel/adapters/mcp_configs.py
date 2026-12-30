"""Single-source 3-host MCP 2026-07-28 configuration generator (ADR-006).

Generates deterministic, pure-LF, zero-symlink MCP client configurations for all
three supported agent hosts from a single canonical specification:

1. **Claude Code** (``<out_root>/.mcp.json``)
   - Explicit ``"type": "stdio" | "http"`` (required for remote URLs in Claude Code).
   - Uses ``${OPENALEX_API_KEY:-}`` / ``${S2_API_KEY:-}`` default-safe env expansion.
2. **Google Antigravity** (``<out_root>/.agents/mcp_config.json``)
   - Stdio ``command``/``args`` OR Streamable HTTP ``serverUrl``.
   - Includes explicit ``_note`` and omits OS ``${VAR}`` placeholders to avoid
     plugin manifest expansion pitfalls (``AGY-04``).
3. **OpenAI Codex** (``<out_root>/.codex/mcp_research_intel.toml``)
   - Stdlib ``tomllib.loads()``-verified TOML defining ``[mcp_servers.research_intel]``
     with ``command``/``args`` (or ``url``), ``env_vars`` allowlist, and
     ``startup_timeout_sec = 30``.

Zero legacy 2024-11-05 SSE transport is permitted or emitted anywhere.
"""

from __future__ import annotations

import json
import tomllib
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from research_intel.core.io_utils import sha256_bytes, write_text_utf8
from research_intel.core.security import SENSITIVE_QUERY_PARAMS

MCP_PROTOCOL_VERSION = "2026-07-28"
SERVER_KEY_JSON = "research-intel"
SERVER_KEY_TOML = "research_intel"
DEFAULT_HTTP_SERVER_URL = "http://127.0.0.1:8765/mcp"
DEFAULT_STARTUP_TIMEOUT_SEC = 30
CODEX_ENV_VARS_ALLOWLIST: tuple[str, ...] = ("OPENALEX_API_KEY", "S2_API_KEY")
MCP_AUTH_TOKEN_ENV_VAR = "RI_MCP_AUTH_TOKEN"

TransportKind = Literal["stdio", "http"]
StdioLauncher = Literal["ri", "uv-run"]
DEFAULT_STDIO_LAUNCHER: StdioLauncher = "ri"
_ALLOWED_TRANSPORTS: frozenset[str] = frozenset({"stdio", "http"})


def _validate_launcher(launcher: str) -> StdioLauncher:
    normalized = str(launcher).strip().lower()
    if normalized == "ri":
        return "ri"
    if normalized == "uv-run":
        return "uv-run"
    raise ValueError(
        f"Unsupported MCP stdio launcher {launcher!r}; expected 'ri' or 'uv-run'."
    )


def _validate_transport(transport: str) -> TransportKind:
    normalized = str(transport).strip().lower()
    if normalized == "sse":
        raise ValueError(
            "Legacy 2024-11-05 SSE transport is forbidden under MCP 2026-07-28 (ADR-006); "
            "use 'stdio' or Streamable HTTP ('http')."
        )
    if normalized not in _ALLOWED_TRANSPORTS:
        raise ValueError(
            f"Unsupported MCP transport {transport!r}; expected 'stdio' or 'http'."
        )
    return normalized  # type: ignore[return-value]


def _validate_http_url(server_url: str | None) -> str:
    resolved = (server_url or DEFAULT_HTTP_SERVER_URL).strip()
    if not resolved:
        raise ValueError("Streamable HTTP transport requires a non-empty http(s) server_url.")
    parts = urllib.parse.urlsplit(resolved)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError(
            f"Invalid Streamable HTTP server_url {resolved!r}; expected http(s)://host[:port]/path."
        )
    if "@" in parts.netloc:
        raise ValueError("Streamable HTTP server_url must not embed credentials in netloc.")
    if parts.path.rstrip("/").lower().endswith("/sse"):
        raise ValueError(
            f"Legacy '/sse' endpoint {resolved!r} is forbidden under MCP 2026-07-28; "
            "use a Streamable HTTP endpoint such as '/mcp'."
        )
    if parts.query:
        for key, _val in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
            if key.lower() in SENSITIVE_QUERY_PARAMS:
                raise ValueError(
                    f"Sensitive query parameter {key!r} must not be embedded in MCP config URL."
                )
    return resolved


def _assert_not_symlink(path: Path, *, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Symlink forbidden for MCP config ({label}): {path}")


def _assert_ancestors_no_symlink(dst_path: Path, stop_at: Path) -> None:
    stop_resolved = stop_at.resolve()
    cur = dst_path
    while True:
        _assert_not_symlink(cur, label=cur.name or "root")
        if cur == stop_resolved or cur.parent == cur:
            break
        cur = cur.parent


def _stdio_command_and_args(
    workspace_posix: str | None,
    *,
    launcher: StdioLauncher = DEFAULT_STDIO_LAUNCHER,
) -> tuple[str, list[str]]:
    if launcher == "uv-run":
        args = ["run", "ri", "mcp", "serve", "--transport", "stdio"]
        if workspace_posix is not None:
            args.extend(["--workspace-root", workspace_posix])
        return "uv", args
    args = ["mcp", "serve", "--transport", "stdio"]
    if workspace_posix is not None:
        args.extend(["--workspace-root", workspace_posix])
    return "ri", args


def _toml_string(value: str) -> str:
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        raise ValueError(f"TOML config value must be single-line without NUL bytes: {value!r}")
    return json.dumps(value, ensure_ascii=False)


def _toml_array(values: Sequence[str]) -> str:
    return "[" + ", ".join(_toml_string(item) for item in values) + "]"


def _render_claude_config(
    transport: TransportKind,
    *,
    workspace_posix: str | None,
    resolved_url: str | None,
    launcher: StdioLauncher = DEFAULT_STDIO_LAUNCHER,
) -> str:
    if transport == "stdio":
        command, args = _stdio_command_and_args(workspace_posix, launcher=launcher)
        server_entry: dict[str, Any] = {
            "type": "stdio",
            "command": command,
            "args": args,
            "env": {
                "OPENALEX_API_KEY": "${OPENALEX_API_KEY:-}",
                "S2_API_KEY": "${S2_API_KEY:-}",
            },
        }
    else:
        if resolved_url is None:
            raise ValueError("resolved_url is required for HTTP transport.")
        server_entry = {
            "type": "http",
            "url": resolved_url,
            "headers": {
                "Authorization": f"Bearer ${{{MCP_AUTH_TOKEN_ENV_VAR}:-}}",
            },
        }

    payload = {
        "mcpServers": {
            SERVER_KEY_JSON: server_entry,
        }
    }
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    parsed = json.loads(rendered)
    if parsed["mcpServers"][SERVER_KEY_JSON]["type"] != transport:
        raise ValueError("Rendered Claude Code .mcp.json failed round-trip integrity check.")
    return rendered


def _render_antigravity_config(
    transport: TransportKind,
    *,
    workspace_posix: str | None,
    resolved_url: str | None,
    launcher: StdioLauncher = DEFAULT_STDIO_LAUNCHER,
) -> str:
    if transport == "stdio":
        command, args = _stdio_command_and_args(workspace_posix, launcher=launcher)
        note = (
            f"Generated by research-intel (MCP {MCP_PROTOCOL_VERSION}, stdio transport). "
            "Per AGY-04, Antigravity plugin mcp_config.json does not expand OS environment "
            "variables; provide OPENALEX_API_KEY or S2_API_KEY through the host environment "
            "rather than dollar-brace placeholders."
        )
        server_entry: dict[str, Any] = {
            "command": command,
            "args": args,
        }
    else:
        if resolved_url is None:
            raise ValueError("resolved_url is required for HTTP transport.")
        note = (
            f"Generated by research-intel (MCP {MCP_PROTOCOL_VERSION}, Streamable HTTP). "
            "Per AGY-04, Antigravity plugin mcp_config.json does not expand OS environment "
            "variables; configure OAuth 2.1 Bearer credentials in Antigravity MCP settings "
            "rather than dollar-brace placeholders."
        )
        server_entry = {
            "serverUrl": resolved_url,
        }

    payload = {
        "_note": note,
        "mcpServers": {
            SERVER_KEY_JSON: server_entry,
        },
    }
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    parsed = json.loads(rendered)
    if SERVER_KEY_JSON not in parsed.get("mcpServers", {}):
        raise ValueError("Rendered Antigravity mcp_config.json failed round-trip integrity check.")
    return rendered


def _render_codex_config(
    transport: TransportKind,
    *,
    workspace_posix: str | None,
    resolved_url: str | None,
    launcher: StdioLauncher = DEFAULT_STDIO_LAUNCHER,
) -> str:
    lines: list[str] = [
        f"# Generated by research-intel (MCP {MCP_PROTOCOL_VERSION}, {transport} transport).",
        "# Merge into trusted .codex/config.toml (do not hand-edit).",
        "",
        f"[mcp_servers.{SERVER_KEY_TOML}]",
    ]
    if transport == "stdio":
        command, args = _stdio_command_and_args(workspace_posix, launcher=launcher)
        lines.append(f"command = {_toml_string(command)}")
        lines.append(f"args = {_toml_array(args)}")
    else:
        if resolved_url is None:
            raise ValueError("resolved_url is required for HTTP transport.")
        lines.append(f"url = {_toml_string(resolved_url)}")
        lines.append(f"bearer_token_env_var = {_toml_string(MCP_AUTH_TOKEN_ENV_VAR)}")

    lines.append(f"env_vars = {_toml_array(CODEX_ENV_VARS_ALLOWLIST)}")
    lines.append(f"startup_timeout_sec = {DEFAULT_STARTUP_TIMEOUT_SEC}")
    rendered = "\n".join(lines) + "\n"

    parsed = tomllib.loads(rendered)
    server_tbl = parsed.get("mcp_servers", {}).get(SERVER_KEY_TOML)
    if not isinstance(server_tbl, dict):
        raise ValueError("Rendered Codex TOML missing [mcp_servers.research_intel] table.")
    if server_tbl.get("env_vars") != list(CODEX_ENV_VARS_ALLOWLIST):
        raise ValueError("Rendered Codex TOML env_vars allowlist mismatch.")
    if server_tbl.get("startup_timeout_sec") != DEFAULT_STARTUP_TIMEOUT_SEC:
        raise ValueError("Rendered Codex TOML startup_timeout_sec mismatch.")
    if transport == "http" and server_tbl.get("url") != resolved_url:
        raise ValueError("Rendered Codex TOML Streamable HTTP url mismatch.")
    return rendered


def generate_mcp_configs(
    out_root: Path | str,
    *,
    workspace_root: Path | None = None,
    transport: str = "stdio",
    server_url: str | None = None,
    launcher: str = DEFAULT_STDIO_LAUNCHER,
    check: bool = False,
) -> dict[str, Any]:
    """Generate or drift-check deterministic 3-host MCP 2026-07-28 configs under ``out_root``.

    Args:
        out_root: Target root directory receiving ``.mcp.json``,
            ``.agents/mcp_config.json``, and ``.codex/mcp_research_intel.toml``.
        workspace_root: Optional workspace directory passed via ``--workspace-root``
            in ``stdio`` transport configurations.
        transport: ``"stdio"`` or ``"http"`` (Streamable HTTP). Legacy ``"sse"`` is rejected.
        server_url: Optional Streamable HTTP endpoint URL (defaults to
            ``http://127.0.0.1:8765/mcp`` when ``transport="http"``).
        launcher: Stdio command launcher (``"ri"`` default for global installs, or ``"uv-run"``).
        check: When ``True``, performs zero writes and verifies byte-for-byte freshness
            of all 3 config files on disk.

    Returns:
        Structured report dictionary including ``ok``, ``transport``, ``files``,
        ``drifted``, ``missing``, ``written``, and per-host ``targets`` metadata.
    """
    transport_kind = _validate_transport(transport)
    launcher_kind = _validate_launcher(launcher)
    resolved_url = _validate_http_url(server_url) if transport_kind == "http" else None
    ws_posix = Path(workspace_root).resolve().as_posix() if workspace_root is not None else None

    raw_out = Path(out_root)
    _assert_not_symlink(raw_out, label="out_root")
    target_root = raw_out.resolve()

    rendered_targets: tuple[tuple[str, str, Path, str], ...] = (
        (
            "claude_code",
            "json",
            target_root / ".mcp.json",
            _render_claude_config(
                transport_kind,
                workspace_posix=ws_posix,
                resolved_url=resolved_url,
                launcher=launcher_kind,
            ),
        ),
        (
            "antigravity",
            "json",
            target_root / ".agents" / "mcp_config.json",
            _render_antigravity_config(
                transport_kind,
                workspace_posix=ws_posix,
                resolved_url=resolved_url,
                launcher=launcher_kind,
            ),
        ),
        (
            "codex",
            "toml",
            target_root / ".codex" / "mcp_research_intel.toml",
            _render_codex_config(
                transport_kind,
                workspace_posix=ws_posix,
                resolved_url=resolved_url,
                launcher=launcher_kind,
            ),
        ),
    )

    files: list[str] = []
    drifted: list[str] = []
    missing: list[str] = []
    written: list[str] = []
    unchanged: list[str] = []
    targets: list[dict[str, Any]] = []

    for host, fmt, dst_path, expected_text in rendered_targets:
        rel_posix = dst_path.relative_to(target_root).as_posix()
        files.append(rel_posix)
        expected_bytes = expected_text.encode("utf-8")
        expected_sha = sha256_bytes(expected_bytes)

        _assert_ancestors_no_symlink(dst_path, target_root)

        if check:
            if not dst_path.is_file():
                missing.append(rel_posix)
                status = "missing"
            else:
                actual_bytes = dst_path.read_bytes()
                if actual_bytes != expected_bytes:
                    drifted.append(rel_posix)
                    status = "drifted"
                else:
                    unchanged.append(rel_posix)
                    status = "fresh"
        else:
            existed = dst_path.is_file()
            if existed and dst_path.read_bytes() == expected_bytes:
                unchanged.append(rel_posix)
                status = "unchanged"
            else:
                write_text_utf8(dst_path, expected_text, atomic=True)
                written.append(rel_posix)
                status = "updated" if existed else "created"

        targets.append(
            {
                "host": host,
                "format": fmt,
                "relative_path": rel_posix,
                "path": str(dst_path),
                "sha256": expected_sha,
                "status": status,
            }
        )

    ok = (len(drifted) == 0 and len(missing) == 0) if check else True
    return {
        "ok": ok,
        "transport": transport_kind,
        "launcher": launcher_kind if transport_kind == "stdio" else None,
        "protocol_version": MCP_PROTOCOL_VERSION,
        "server_url": resolved_url,
        "workspace_root": ws_posix,
        "out_root": str(target_root),
        "check": check,
        "files": files,
        "drifted": drifted,
        "missing": missing,
        "written": written,
        "unchanged": unchanged,
        "targets": targets,
    }


__all__ = [
    "CODEX_ENV_VARS_ALLOWLIST",
    "DEFAULT_HTTP_SERVER_URL",
    "DEFAULT_STARTUP_TIMEOUT_SEC",
    "DEFAULT_STDIO_LAUNCHER",
    "MCP_AUTH_TOKEN_ENV_VAR",
    "MCP_PROTOCOL_VERSION",
    "SERVER_KEY_JSON",
    "SERVER_KEY_TOML",
    "StdioLauncher",
    "generate_mcp_configs",
]
