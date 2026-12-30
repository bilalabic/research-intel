"""CLI command for the 60-second offline demo workspace: ``ri demo``."""

from __future__ import annotations

import argparse
from typing import cast

from research_intel.cli.app import GLOBAL_PARENT_PARSER


def handle_demo(args: argparse.Namespace) -> int:
    from research_intel.cli.demo_workspace import (
        DemoPackId,
        create_demo_workspace,
        format_demo_human_summary,
    )
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import emit_permission_error
    from research_intel.schemas.common import CliMessage, ExitCode, Locale

    cmd = "ri demo"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    target_dir = str(getattr(args, "dir", None) or "research-intel-demo")
    pack = cast(DemoPackId, str(getattr(args, "pack", "literature-review")))
    locale = cast(Locale, str(getattr(args, "locale", "tr")))
    force = bool(getattr(args, "force", False))

    try:
        result = create_demo_workspace(
            target_dir,
            pack=pack,
            locale=locale,
            force=force,
        )
    except PermissionError as exc:
        return emit_permission_error(
            cmd,
            exc,
            path=target_dir,
            as_json=as_json,
            locale=locale,
        )
    except (FileExistsError, ValueError) as exc:
        remediation = (
            "Pass '--force' or choose a fresh output directory."
            if isinstance(exc, FileExistsError)
            else "Use --pack literature-review|journal-article|tubitak-2209a and --locale tr|en."
        )
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            locale=locale,
            quiet=quiet,
            errors=[
                CliMessage(
                    code="DEMO_INIT_ERROR",
                    message=str(exc),
                    remediation=remediation,
                )
            ],
        )

    human_text = None if as_json else format_demo_human_summary(result)
    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=str(result["workspace_id"]),
        locale=locale,
        provenance_event_id=str(result["provenance_event_id"]),
        human_text=human_text,
        quiet=quiet,
        data=result,
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register top-level ``ri demo`` command (strictly stdlib/argparse at import time)."""
    p_demo = subparsers.add_parser(
        "demo",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Create a 60-second fully offline SENTETİK/synthetic_demo workspace with PRISMA SVG, "
            "Synthesis Graph, RoB 2, statcheck catch, and interactive HTML Evidence Dossier."
        ),
    )
    p_demo.add_argument(
        "dir",
        nargs="?",
        default="research-intel-demo",
        metavar="DIR",
        help="Target directory for the demo workspace (default: ./research-intel-demo).",
    )
    p_demo.add_argument(
        "--pack",
        choices=["literature-review", "journal-article", "tubitak-2209a"],
        default="literature-review",
        help="Domain Pack for the demo workspace (default: literature-review).",
    )
    p_demo.add_argument(
        "--locale",
        choices=["tr", "en"],
        default="tr",
        help="Demo workspace language: tr or en (default: tr).",
    )
    p_demo.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing demo workspace directory if present.",
    )
    p_demo.set_defaults(handler=handle_demo)


__all__ = ["handle_demo", "register"]
