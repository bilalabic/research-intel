"""CLI commands for the 3-target role compiler and dual plugin packager:

``ri compile-roles [--out-root DIR] [--check]``
``ri build-plugins --out DIR [--packs ID ...]``
"""

from __future__ import annotations

import argparse
from pathlib import Path

from research_intel.adapters.plugins import PluginBuildError, build_plugins
from research_intel.adapters.roles import RoleCompilationError, compile_roles, find_roles_root
from research_intel.adapters.sync import find_engine_root
from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result
from research_intel.schemas.common import CliMessage, ExitCode


def _resolve_repo_root(explicit_workspace: str | None, *, prefer_roles_dir: bool = False) -> Path:
    if explicit_workspace is not None:
        return Path(explicit_workspace)
    cwd = Path.cwd().resolve()
    if prefer_roles_dir:
        if (cwd / "specs" / "roles").is_dir():
            return cwd
        try:
            return find_roles_root(cwd)
        except FileNotFoundError:
            pass
    if (cwd / ".agents" / "skills").is_dir() and (cwd / "packs").is_dir():
        return cwd
    try:
        return find_engine_root(cwd)
    except FileNotFoundError:
        return cwd


def handle_compile_roles(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    repo_root = _resolve_repo_root(getattr(args, "workspace", None), prefer_roles_dir=True)
    out_root = getattr(args, "out_root", None)
    check_only = bool(getattr(args, "check", False))

    try:
        report = compile_roles(
            repo_root,
            out_root=out_root,
            check=check_only,
        )
    except RoleCompilationError as exc:
        return emit_result(
            "ri compile-roles",
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            errors=[
                CliMessage(
                    code=exc.code,
                    message=str(exc),
                    details=exc.details,
                )
            ],
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri compile-roles",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="COMPILE_ROLES_USAGE_ERROR", message=str(exc))],
        )

    errors = [CliMessage(code="CI-G7", message=msg) for msg in report.violations]
    return emit_result(
        "ri compile-roles",
        ok=report.ok,
        exit_code=ExitCode.OK if report.ok else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        errors=errors,
        data=report.to_dict(),
    )


def handle_build_plugins(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    repo_root = _resolve_repo_root(getattr(args, "workspace", None), prefer_roles_dir=False)
    out_dir = getattr(args, "out", None)
    pack_ids: list[str] | None = getattr(args, "packs", None)

    if not out_dir:
        return emit_result(
            "ri build-plugins",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="MISSING_OUT_DIR",
                    message="Specify --out DIR for plugin bundle output.",
                )
            ],
        )

    try:
        report = build_plugins(
            repo_root,
            out_dir,
            pack_ids=pack_ids,
        )
    except PluginBuildError as exc:
        return emit_result(
            "ri build-plugins",
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            errors=[
                CliMessage(
                    code=exc.code,
                    message=str(exc),
                    details=exc.details,
                )
            ],
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri build-plugins",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="BUILD_PLUGINS_ERROR", message=str(exc))],
        )

    return emit_result(
        "ri build-plugins",
        ok=report.ok,
        exit_code=ExitCode.OK if report.ok else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        data=report.to_dict(),
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``compile-roles`` and ``build-plugins`` CLI commands."""
    p_roles = subparsers.add_parser(
        "compile-roles",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Compile specs/roles/*.yaml deterministically into Claude Code (.claude/agents), "
            "Google Antigravity (.agents/agents), and OpenAI Codex (.codex/agents)."
        ),
    )
    p_roles.add_argument(
        "--out-root",
        default=None,
        metavar="DIR",
        help="Optional target root directory for compiled agent files (defaults to repo root).",
    )
    p_roles.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Verify compiled targets are fresh byte-for-byte without writing files (fail-closed).",
    )
    p_roles.set_defaults(handler=handle_compile_roles)

    p_plugins = subparsers.add_parser(
        "build-plugins",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Build dual zero-symlink plugin bundles: Agent Plugins v1.0.0 (Antigravity + Codex) "
            "and Claude Code Plugin (.claude-plugin/)."
        ),
    )
    p_plugins.add_argument(
        "--out",
        required=True,
        metavar="DIR",
        help="Output directory for agent-plugin/, claude-plugin/, and manifest.sha256.json.",
    )
    p_plugins.add_argument(
        "--packs",
        nargs="+",
        default=None,
        metavar="ID",
        help="Explicit domain pack IDs to include alongside Core skills (defaults to all packs).",
    )
    p_plugins.set_defaults(handler=handle_build_plugins)


__all__ = ["handle_build_plugins", "handle_compile_roles", "register"]
