"""CLI commands for the Thin Dual-Surface MCP 2026-07-28 Server: ``ri mcp ...``."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result, render_kv, render_table
from research_intel.core.io_utils import load_structured_input
from research_intel.core.security import redact_secrets
from research_intel.core.workspace import Workspace
from research_intel.mcp.mcp_server import ResearchIntelMcpServer
from research_intel.mcp.tools import TOOL_NAMES
from research_intel.mcp.transports import (
    DEFAULT_AUTH_TOKEN_ENV,
    DEFAULT_HTTP_HOST,
    DEFAULT_HTTP_PORT,
    is_loopback_host,
)
from research_intel.schemas.common import CliMessage, ExitCode, Locale


def _resolve_workspace_root(
    explicit_root: str | None = None,
    global_workspace: str | None = None,
) -> Path:
    if explicit_root is not None:
        return Path(explicit_root).resolve()
    if global_workspace is not None:
        return Path(global_workspace).resolve()
    found = Workspace.find_root()
    if found is not None:
        return found.resolve()
    return Path.cwd().resolve()


def _optional_workspace_meta(
    ws_root: Path,
) -> tuple[str | None, Locale | None, dict[str, str] | None]:
    if not (ws_root / "workspace.json").is_file():
        return None, None, None
    ws = Workspace(ws_root)
    ws_id: str | None = None
    locale: Locale | None = None
    gates: dict[str, str] | None = None
    try:
        cfg = ws.load_config()
        ws_id = cfg.workspace_id
        locale = cfg.locale
    except (FileNotFoundError, ValueError):
        pass
    try:
        gates = ws.load_state().capability_gates.as_status_dict()
    except (FileNotFoundError, ValueError):
        pass
    return ws_id, locale, gates


def _format_mcp_discover_human(discovery: dict[str, Any]) -> str:
    """Format MCP ``server/discover`` payload as a crisp, ASCII-aligned human summary table."""
    server_info = discovery.get("serverInfo") or {}
    caps = discovery.get("capabilities") or {}
    extensions = caps.get("extensions") if isinstance(caps, dict) else {}
    ext_keys = sorted(extensions.keys()) if isinstance(extensions, dict) else []
    cap_keys = (
        [k for k in sorted(caps.keys()) if k != "extensions"]
        if isinstance(caps, dict)
        else []
    )

    tools = list(discovery.get("tools") or [])
    prompts = list(discovery.get("prompts") or [])
    templates = list(discovery.get("resourceTemplates") or [])
    resources = list(discovery.get("resources") or [])
    skills = list(discovery.get("skills") or [])

    ui_resources = [r for r in resources if str(r.get("uri", "")).startswith("ui://")]
    skill_resources = [r for r in resources if str(r.get("uri", "")).startswith("skill://")]

    lines = [
        "[OK] ri mcp discover",
        render_kv(
            [
                (
                    "server",
                    f"{server_info.get('name', 'research-intel')} "
                    f"v{server_info.get('version', '-')}",
                ),
                ("protocol", discovery.get("protocolVersion", "-")),
                (
                    "cache",
                    f"{discovery.get('cacheScope', '-')} (ttl={discovery.get('ttlMs', '-')} ms)",
                ),
                ("capabilities", ", ".join(cap_keys) if cap_keys else "-"),
                ("extensions", ", ".join(ext_keys) if ext_keys else "-"),
            ]
        ),
        f"  Tools ({len(tools)}):",
        render_table(
            ["Tool", "Title", "ReadOnly", "Description"],
            [
                [
                    t.get("name", ""),
                    t.get("title", "-"),
                    bool((t.get("annotations") or {}).get("readOnlyHint", False)),
                    t.get("description", ""),
                ]
                for t in tools
            ],
            indent="    ",
            max_col_width=46,
        ),
    ]

    if prompts:
        lines.append(f"  Prompts ({len(prompts)}):")
        prompt_rows = []
        for pr in prompts:
            arg_names = [
                f"{a.get('name', '')}{'*' if a.get('required') else ''}"
                for a in (pr.get("arguments") or [])
                if isinstance(a, dict)
            ]
            prompt_rows.append(
                [
                    pr.get("name", ""),
                    ", ".join(arg_names) if arg_names else "-",
                    pr.get("description", ""),
                ]
            )
        lines.append(
            render_table(
                ["Prompt", "Arguments", "Description"],
                prompt_rows,
                indent="    ",
                max_col_width=46,
            )
        )

    if templates:
        lines.append(f"  Resource Templates ({len(templates)}):")
        lines.append(
            render_table(
                ["URI Template", "MIME Type", "Description"],
                [
                    [
                        tpl.get("uriTemplate", ""),
                        tpl.get("mimeType", "-"),
                        tpl.get("description", ""),
                    ]
                    for tpl in templates
                ],
                indent="    ",
                max_col_width=46,
            )
        )

    lines.append(
        f"  Resources ({len(resources)} total: {len(ui_resources)} UI, "
        f"{len(skill_resources)} skills / {len(skills)} SEP-2640):"
    )
    if ui_resources:
        lines.append(
            render_table(
                ["URI", "MIME Type", "Name"],
                [
                    [r.get("uri", ""), r.get("mimeType", "-"), r.get("name", "-")]
                    for r in ui_resources
                ],
                indent="    ",
                max_col_width=48,
            )
        )
    return "\n".join(lines)


def handle_mcp_root(args: argparse.Namespace) -> int:
    return emit_result(
        "ri mcp",
        ok=False,
        exit_code=ExitCode.USAGE_ERROR,
        as_json=bool(getattr(args, "json", False)),
        errors=[
            CliMessage(
                code="MISSING_SUBCOMMAND",
                message="Specify an MCP subcommand: discover, call, serve, or generate-configs.",
                remediation="Run 'ri mcp --help' to view available MCP subcommands.",
            )
        ],
    )


def handle_mcp_discover(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws_root = _resolve_workspace_root(None, getattr(args, "workspace", None))
    ws_id, locale, gates = _optional_workspace_meta(ws_root)

    server = ResearchIntelMcpServer(allowed_workspace_root=ws_root)
    discovery = server.discover()

    return emit_result(
        "ri mcp discover",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        human_text=None if as_json else _format_mcp_discover_human(discovery),
        quiet=quiet,
        data=discovery,
    )


def handle_mcp_call(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    tool_name = str(args.tool_name)
    command = f"ri mcp call {tool_name}"

    arguments: dict[str, Any] = {}
    has_input = getattr(args, "input", None) is not None or bool(getattr(args, "stdin", False))
    if has_input:
        try:
            loaded = load_structured_input(args.input, bool(args.stdin))
        except (FileNotFoundError, ValueError) as exc:
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[CliMessage(code="INVALID_INPUT", message=redact_secrets(str(exc)))],
            )
        if not isinstance(loaded, dict):
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="MCP tool call input payload must be a JSON/YAML object.",
                    )
                ],
            )
        arguments = loaded

    allowed_root = _resolve_workspace_root(None, getattr(args, "workspace", None))
    server = ResearchIntelMcpServer(allowed_workspace_root=allowed_root)

    rpc_response = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "cli-call",
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": arguments,
            },
        }
    )

    if not isinstance(rpc_response, dict) or "error" in rpc_response:
        err = rpc_response.get("error", {}) if isinstance(rpc_response, dict) else {}
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="MCP_RPC_ERROR",
                    message=str(err.get("message") or "MCP RPC invocation failed."),
                    details=dict(err.get("data") or {}),
                )
            ],
        )

    result = rpc_response.get("result", {})
    structured = result.get("structuredContent", {})
    return emit_result(
        str(structured.get("command") or command),
        ok=bool(structured.get("ok", False)),
        exit_code=int(structured.get("exit_code", ExitCode.ERROR)),
        as_json=as_json,
        workspace_id=structured.get("workspace_id"),
        locale=structured.get("locale"),
        capability_gates=structured.get("capability_gates"),
        data=structured.get("data"),
        warnings=structured.get("warnings"),
        errors=structured.get("errors"),
        provenance_event_id=structured.get("provenance_event_id"),
        telemetry=structured.get("telemetry"),
    )


def handle_mcp_serve(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws_root = _resolve_workspace_root(
        getattr(args, "workspace_root", None),
        getattr(args, "workspace", None),
    )
    server = ResearchIntelMcpServer(allowed_workspace_root=ws_root)

    if args.transport == "stdio":
        return server.serve_stdio()

    host = str(args.host).strip()
    require_auth = bool(getattr(args, "require_auth", False))
    auth_env = str(getattr(args, "auth_token_env", DEFAULT_AUTH_TOKEN_ENV))

    if not is_loopback_host(host) and not require_auth:
        return emit_result(
            "ri mcp serve",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="NON_LOOPBACK_AUTH_REQUIRED",
                    message=(
                        f"Binding Streamable HTTP MCP to non-loopback host {host!r} "
                        "is forbidden without --require-auth."
                    ),
                    remediation=(
                        f"Bind to 127.0.0.1 or pass --require-auth with a strong {auth_env}."
                    ),
                )
            ],
        )

    if require_auth and not (os.environ.get(auth_env) or "").strip():
        return emit_result(
            "ri mcp serve",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="MISSING_AUTH_TOKEN",
                    message=(
                        f"--require-auth is enabled but environment variable "
                        f"{auth_env!r} is unset or empty."
                    ),
                    remediation=f"Set {auth_env} to a strong Bearer secret before starting.",
                )
            ],
        )

    try:
        return server.serve_http(
            host=host,
            port=int(args.port),
            require_auth=require_auth,
            auth_token_env=auth_env,
        )
    except ValueError as exc:
        return emit_result(
            "ri mcp serve",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="INVALID_HTTP_CONFIG", message=redact_secrets(str(exc)))],
        )


def handle_mcp_generate_configs(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    out_root = (
        Path(args.out_root).resolve()
        if getattr(args, "out_root", None)
        else _resolve_workspace_root(None, getattr(args, "workspace", None))
    )
    explicit_ws = getattr(args, "workspace", None)
    ws_root: Path | None = (
        Path(explicit_ws).resolve() if explicit_ws is not None else Workspace.find_root()
    )

    try:
        from research_intel.adapters.mcp_configs import generate_mcp_configs
    except ModuleNotFoundError as exc:
        if exc.name == "research_intel.adapters.mcp_configs":
            return emit_result(
                "ri mcp generate-configs",
                ok=False,
                exit_code=ExitCode.ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="MCP_CONFIGS_UNAVAILABLE",
                        message="Module 'research_intel.adapters.mcp_configs' is not available.",
                    )
                ],
            )
        raise

    try:
        result = generate_mcp_configs(
            out_root,
            workspace_root=ws_root,
            transport=str(args.transport),
            server_url=getattr(args, "url", None),
            launcher=str(getattr(args, "launcher", "ri")),
            check=bool(getattr(args, "check", False)),
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri mcp generate-configs",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="MCP_CONFIG_ERROR", message=redact_secrets(str(exc)))],
        )

    ok = bool(result.get("ok", True))
    errors: list[CliMessage] = []
    if not ok:
        for missing_path in result.get("missing") or []:
            errors.append(
                CliMessage(
                    code="MCP_CONFIG_MISSING",
                    message=f"Missing generated MCP config: {missing_path}",
                )
            )
        for drifted_path in result.get("drifted") or []:
            errors.append(
                CliMessage(
                    code="MCP_CONFIG_DRIFT",
                    message=f"Drifted generated MCP config: {drifted_path}",
                )
            )
        if not errors:
            errors.append(
                CliMessage(
                    code="MCP_CONFIG_CHECK_FAILED",
                    message="Generated MCP host configuration check failed.",
                )
            )

    return emit_result(
        "ri mcp generate-configs",
        ok=ok,
        exit_code=ExitCode.OK if ok else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        errors=errors,
        data=result,
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri mcp discover|call|serve|generate-configs`` subcommands."""
    p_mcp = subparsers.add_parser(
        "mcp",
        parents=[GLOBAL_PARENT_PARSER],
        help="Thin Dual-Surface MCP 2026-07-28 server, discovery, tool parity, and host configs.",
    )
    p_mcp.set_defaults(handler=handle_mcp_root)
    sub = p_mcp.add_subparsers(
        dest="mcp_action",
        metavar="<discover|call|serve|generate-configs>",
    )

    p_discover = sub.add_parser(
        "discover",
        parents=[GLOBAL_PARENT_PARSER],
        help="Emit MCP 2026-07-28 server/discover JSON manifest (tools, resources, capabilities).",
    )
    p_discover.set_defaults(handler=handle_mcp_discover)

    p_call = sub.add_parser(
        "call",
        parents=[GLOBAL_PARENT_PARSER],
        help="Invoke an MCP tool directly through ResearchIntelMcpServer (CLI parity).",
    )
    p_call.add_argument(
        "tool_name",
        metavar="TOOL_NAME",
        help=f"MCP tool name ({', '.join(TOOL_NAMES)}).",
    )
    p_call.add_argument(
        "--input",
        default=None,
        metavar="FILE",
        help="UTF-8 JSON/YAML file containing tool arguments.",
    )
    p_call.add_argument(
        "--stdin",
        action="store_true",
        help="Read UTF-8 JSON tool arguments from stdin.",
    )
    p_call.set_defaults(handler=handle_mcp_call)

    p_serve = sub.add_parser(
        "serve",
        parents=[GLOBAL_PARENT_PARSER],
        help="Start the MCP 2026-07-28 server over local stdio or OAuth 2.1 Streamable HTTP.",
    )
    p_serve.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="Transport protocol (default: stdio; zero deprecated 2024-11-05 SSE).",
    )
    p_serve.add_argument(
        "--workspace-root",
        default=None,
        metavar="DIR",
        help="Pinned allowed_workspace_root boundary for all tool and resource calls.",
    )
    p_serve.add_argument(
        "--host",
        default=DEFAULT_HTTP_HOST,
        help=f"Bind host for Streamable HTTP transport (default: {DEFAULT_HTTP_HOST}).",
    )
    p_serve.add_argument(
        "--port",
        type=int,
        default=DEFAULT_HTTP_PORT,
        help=f"Bind port for Streamable HTTP transport (default: {DEFAULT_HTTP_PORT}).",
    )
    p_serve.add_argument(
        "--require-auth",
        action="store_true",
        help="Require OAuth 2.1 Bearer authentication on POST /mcp.",
    )
    p_serve.add_argument(
        "--auth-token-env",
        default=DEFAULT_AUTH_TOKEN_ENV,
        metavar="ENV",
        help=f"Environment variable holding the Bearer token (default: {DEFAULT_AUTH_TOKEN_ENV}).",
    )
    p_serve.set_defaults(handler=handle_mcp_serve)

    p_gen = sub.add_parser(
        "generate-configs",
        parents=[GLOBAL_PARENT_PARSER],
        help="Generate or check 3-host MCP configs (Claude Code, Antigravity, OpenAI Codex).",
    )
    p_gen.add_argument(
        "--out-root",
        default=None,
        metavar="DIR",
        help="Output root directory for generated host config files.",
    )
    p_gen.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="Target transport in generated configs (default: stdio).",
    )
    p_gen.add_argument(
        "--url",
        default=None,
        metavar="URL",
        help="Streamable HTTP endpoint URL (used when --transport http).",
    )
    p_gen.add_argument(
        "--launcher",
        choices=["ri", "uv-run"],
        default="ri",
        help="Stdio launcher executable for generated configs (default: ri; optional: uv-run).",
    )
    p_gen.add_argument(
        "--check",
        action="store_true",
        help="Verify generated configs on disk without writing (fail closed on drift).",
    )
    p_gen.set_defaults(handler=handle_mcp_generate_configs)


__all__ = ["register"]
