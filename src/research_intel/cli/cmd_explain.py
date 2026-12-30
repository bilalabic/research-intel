"""Offline diagnostic code explainer CLI command: ``ri explain <CODE>``.

Top-level imports stay strictly stdlib-only (plus ``GLOBAL_PARENT_PARSER``) so
``register(subparsers)`` adds zero cold-start overhead.
"""

from __future__ import annotations

import argparse

from research_intel.cli.app import GLOBAL_PARENT_PARSER


def _resolve_explain_locale(args: argparse.Namespace) -> tuple[str, str | None]:
    explicit = getattr(args, "locale", None)
    ws_id: str | None = None
    ws_locale: str | None = None

    try:
        from pathlib import Path

        from research_intel.core.workspace import Workspace

        ws_arg = getattr(args, "workspace", None)
        ws_root = Path(ws_arg).resolve() if ws_arg else Workspace.find_root()
        if ws_root is not None and (ws_root / "workspace.json").is_file():
            cfg = Workspace(ws_root).load_config()
            ws_id = cfg.workspace_id
            ws_locale = cfg.locale
    except Exception:  # noqa: BLE001
        pass

    if explicit in ("tr", "en"):
        return str(explicit), ws_id
    if ws_locale in ("tr", "en"):
        return str(ws_locale), ws_id
    return "en", ws_id


def handle_explain(args: argparse.Namespace) -> int:
    """Explain an exit code, CG1..CG5 gate, evidence tier, or forensic code offline."""
    from typing import cast

    from research_intel.core.cli_envelope import emit_result, render_kv, render_table
    from research_intel.core.explain import (
        explain_code,
        list_explain_codes,
        list_explain_entries,
        suggest_explain_codes,
    )
    from research_intel.schemas.common import CliMessage, ExitCode, Locale

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    show_list = bool(getattr(args, "list", False))
    raw_code = getattr(args, "code", None)

    locale_str, ws_id = _resolve_explain_locale(args)
    locale_typed = cast(Locale, locale_str)

    if show_list or not raw_code or not str(raw_code).strip():
        entries = list_explain_entries(locale=locale_str)
        human_text: str | None = None
        if not as_json:
            rows = [
                [e["code"], e["category"], e["title"], e["fix_command"]]
                for e in entries
            ]
            human_text = "\n".join(
                [
                    f"[OK] ri explain --list ({locale_str}, {len(entries)} codes)",
                    render_table(
                        ["Code", "Category", "Title", "Fix Command"],
                        rows,
                        max_col_width=48,
                    ),
                ]
            )
        return emit_result(
            "ri explain",
            ok=True,
            exit_code=ExitCode.OK,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale_typed,
            human_text=human_text,
            quiet=quiet,
            data={
                "locale": locale_str,
                "count": len(entries),
                "codes": [e["code"] for e in entries],
                "entries": entries,
            },
        )

    code_text = str(raw_code).strip()
    explained = explain_code(code_text, locale=locale_str)
    if explained is None:
        suggestions = suggest_explain_codes(code_text)
        remediation = (
            f"Did you mean: {', '.join(suggestions)}? Run 'ri explain --list' for all codes."
            if suggestions
            else "Run 'ri explain --list' to inspect all supported diagnostic codes."
        )
        return emit_result(
            "ri explain",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale_typed,
            quiet=quiet,
            errors=[
                CliMessage(
                    code="UNKNOWN_EXPLAIN_CODE",
                    message=f"Unknown diagnostic code {code_text!r}.",
                    remediation=remediation,
                    details={
                        "code": code_text,
                        "suggestions": suggestions,
                        "available_codes": list_explain_codes(),
                    },
                )
            ],
        )

    human_detail: str | None = None
    if not as_json:
        pairs: list[tuple[str, object]] = [
            ("code", explained["code"]),
            ("category", explained["category"]),
            ("locale", explained["locale"]),
            ("title", explained["title"]),
            ("summary", explained["summary"]),
            ("remediation", explained["remediation"]),
            ("fix_command", explained["fix_command"]),
        ]
        if explained.get("related_skill"):
            pairs.append(("related_skill", explained["related_skill"]))
        if explained.get("reference"):
            pairs.append(("reference", explained["reference"]))
        human_detail = "\n".join(
            [
                f"[OK] ri explain {explained['code']}",
                render_kv(pairs),
            ]
        )

    return emit_result(
        "ri explain",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale_typed,
        human_text=human_detail,
        quiet=quiet,
        data=explained,
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``ri explain`` subcommand with pure stdlib argparse."""
    p_explain = subparsers.add_parser(
        "explain",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Explain exit codes (0..4), CG1..CG5 gates, evidence tiers, and forensic "
            "codes offline in TR/EN."
        ),
    )
    p_explain.add_argument(
        "code",
        nargs="?",
        default=None,
        metavar="CODE",
        help=(
            "Diagnostic code to explain (e.g. 4, CG2, L1_FULLTEXT_SPAN, RETRACTED_BLOCKED, "
            "GRIM, A-GRIMMER, SPRITE, CLOSURE, PORT, CARLISLE, STATCHECK, Z_CURVE)."
        ),
    )
    p_explain.add_argument(
        "--locale",
        choices=["tr", "en"],
        default=None,
        help="Explanation language (tr or en; defaults to active workspace locale or en).",
    )
    p_explain.add_argument(
        "--list",
        action="store_true",
        help="List all supported offline diagnostic codes.",
    )
    p_explain.set_defaults(handler=handle_explain)


__all__ = ["handle_explain", "register"]
