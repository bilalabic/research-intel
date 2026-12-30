"""CLI commands for 3-platform skill distribution and CI portability gates:

``ri install-skills`` and ``ri sync-adapters``.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from research_intel.adapters.roles import RoleCompilationError
from research_intel.adapters.sync import (
    find_engine_root,
    install_skills_global,
    sync_adapters,
)
from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import CliMessage, ExitCode


def _resolve_target_root(explicit_workspace: str | None) -> Path:
    if explicit_workspace is not None:
        return Path(explicit_workspace)
    cwd = Path.cwd().resolve()
    if (cwd / ".agents" / "skills").is_dir() or (cwd / "packs").is_dir():
        return cwd
    ws_root = Workspace.find_root(cwd)
    if ws_root is not None:
        return ws_root
    try:
        return find_engine_root(cwd)
    except FileNotFoundError:
        return cwd


def handle_install_skills(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    use_local = bool(getattr(args, "local", False))
    pack_ids: list[str] | None = getattr(args, "packs", None)
    check_only = bool(getattr(args, "check", False))
    include_roles = bool(getattr(args, "include_roles", False))
    dry_run = bool(getattr(args, "dry_run", False))

    if use_local:
        target = _resolve_target_root(getattr(args, "workspace", None))
        try:
            report = sync_adapters(
                target,
                local=True,
                check=check_only,
                pack_ids=pack_ids,
                include_roles=include_roles,
                dry_run=dry_run,
            )
        except RoleCompilationError as exc:
            return emit_result(
                "ri install-skills",
                ok=False,
                exit_code=exc.exit_code,
                as_json=as_json,
                errors=[CliMessage(code=exc.code, message=str(exc), details=exc.details)],
            )
        except (FileNotFoundError, ValueError) as exc:
            return emit_result(
                "ri install-skills",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[CliMessage(code="INSTALL_SKILLS_ERROR", message=str(exc))],
            )

        errors: list[CliMessage | dict[str, object]] = [
            CliMessage(code=gid, message=msg) for gid, msg in report.suite.all_violations()
        ]
        return emit_result(
            "ri install-skills",
            ok=report.ok,
            exit_code=ExitCode.OK if report.ok else ExitCode.GATE_BLOCKED,
            as_json=as_json,
            errors=errors,
            data={"mode": "local", **report.to_dict()},
        )

    home_dir = getattr(args, "home", None)
    try:
        g_report = install_skills_global(
            home_dir=home_dir,
            pack_ids=pack_ids,
            check=check_only,
            include_roles=include_roles,
            dry_run=dry_run,
        )
    except RoleCompilationError as exc:
        return emit_result(
            "ri install-skills",
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            errors=[CliMessage(code=exc.code, message=str(exc), details=exc.details)],
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri install-skills",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="INSTALL_SKILLS_ERROR", message=str(exc))],
        )

    global_errors: list[CliMessage | dict[str, object]] = [
        CliMessage(code=gid, message=msg)
        for gid, gate in g_report.gates.items()
        for msg in gate.violations
    ]
    return emit_result(
        "ri install-skills",
        ok=g_report.ok,
        exit_code=ExitCode.OK if g_report.ok else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        errors=global_errors,
        data={"mode": "global", **g_report.to_dict()},
    )


def handle_sync_adapters(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    target = _resolve_target_root(getattr(args, "workspace", None))
    pack_ids: list[str] | None = getattr(args, "packs", None)
    check_only = bool(getattr(args, "check", False))

    try:
        report = sync_adapters(
            target,
            local=True,
            check=check_only,
            pack_ids=pack_ids,
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri sync-adapters",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="SYNC_ADAPTERS_ERROR", message=str(exc))],
        )

    errors: list[CliMessage | dict[str, object]] = [
        CliMessage(code=gid, message=msg) for gid, msg in report.suite.all_violations()
    ]
    return emit_result(
        "ri sync-adapters",
        ok=report.ok,
        exit_code=ExitCode.OK if report.ok else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        errors=errors,
        data=report.to_dict(),
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``install-skills`` and ``sync-adapters`` CLI commands."""
    p_install = subparsers.add_parser(
        "install-skills",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Install 16 flat portable skills physically into ~/.agents/skills/ and "
            "~/.claude/skills/ (--global default) or workspace (--local) with zero symlinks."
        ),
    )
    mode_group = p_install.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--global",
        dest="global_mode",
        action="store_true",
        default=True,
        help="Install into user home (~/.agents/skills + ~/.claude/skills) [default].",
    )
    mode_group.add_argument(
        "--local",
        action="store_true",
        default=False,
        help="Install physically into the current workspace (.agents/skills + .claude/skills).",
    )
    p_install.add_argument(
        "--home",
        default=None,
        metavar="DIR",
        help="Override target home directory for --global installation.",
    )
    p_install.add_argument(
        "--packs",
        nargs="+",
        default=None,
        metavar="ID",
        help="Explicit domain pack IDs whose skills to install (defaults to all available packs).",
    )
    p_install.add_argument(
        "--include-roles",
        "--with-roles",
        dest="include_roles",
        action="store_true",
        default=False,
        help=(
            "Also compile and install all 6 3-host subagent roles (~/.claude/agents, "
            "~/.gemini/config/agents, ~/.codex/agents globally; .claude/agents, "
            ".agents/agents, .codex/agents locally) into the target root."
        ),
    )
    p_install.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview planned skill and role installations/updates without writing files.",
    )
    p_install.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Verify installation parity and gates without writing files.",
    )
    p_install.set_defaults(handler=handle_install_skills)

    p_sync = subparsers.add_parser(
        "sync-adapters",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Materialize pack skills into .agents/skills/, mirror physically to .claude/skills/, "
            "and verify portability and grammar gates CI-G1..CI-G9."
        ),
    )
    p_sync.add_argument(
        "--local",
        action="store_true",
        default=True,
        help="Synchronize local repository/workspace adapters (default).",
    )
    p_sync.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Run CI-G1..CI-G9 verification without modifying any files (fail-closed).",
    )
    p_sync.add_argument(
        "--packs",
        nargs="+",
        default=None,
        metavar="ID",
        help="Filter pack IDs to materialize/verify (defaults to all discovered packs).",
    )
    p_sync.set_defaults(handler=handle_sync_adapters)
