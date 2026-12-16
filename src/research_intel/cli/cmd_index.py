"""CLI commands for disposable SQLite + FTS5 derived index: ``ri index rebuild|query|status``."""

from __future__ import annotations

import argparse
import time

from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result
from research_intel.core.workspace import Workspace
from research_intel.index.semantic_vec import query_hybrid
from research_intel.index.sqlite_fts import index_status, rebuild_index
from research_intel.schemas.common import CliMessage, ExitCode


def _open_ws_or_error(
    args: argparse.Namespace, command: str
) -> tuple[Workspace | None, int | None]:
    as_json = bool(getattr(args, "json", False))
    try:
        return Workspace.open(getattr(args, "workspace", None)), None
    except FileNotFoundError as exc:
        code = emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="WORKSPACE_NOT_FOUND",
                    message=str(exc),
                    remediation="Run 'ri init' or pass '--workspace <dir>'.",
                )
            ],
        )
        return None, code


def _missing_subcommand(args: argparse.Namespace) -> int:
    return emit_result(
        "ri index",
        ok=False,
        exit_code=ExitCode.USAGE_ERROR,
        as_json=bool(getattr(args, "json", False)),
        errors=[
            CliMessage(
                code="MISSING_SUBCOMMAND",
                message="Specify an index subcommand: 'rebuild', 'query', or 'status'.",
            )
        ],
    )


def handle_index_rebuild(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, err_code = _open_ws_or_error(args, "ri index rebuild")
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    cfg = ws.load_config()
    stats = rebuild_index(ws)
    return emit_result(
        "ri index rebuild",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        telemetry={"elapsed_ms": stats.elapsed_ms, "total_docs": stats.total_docs},
        data=stats.model_dump(mode="json"),
    )


def handle_index_query(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, err_code = _open_ws_or_error(args, "ri index query")
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    cfg = ws.load_config()
    t0 = time.perf_counter()
    try:
        hybrid = query_hybrid(
            ws,
            args.text,
            enable_semantic=bool(args.semantic),
            kind=args.kind,
            evidence_tier=args.tier,
            limit=args.limit,
            auto_rebuild=not bool(args.no_auto_rebuild),
        )
    except FileNotFoundError as exc:
        return emit_result(
            "ri index query",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="INDEX_NOT_FOUND",
                    message=str(exc),
                    remediation="Run 'ri index rebuild' to build .research/index.db.",
                )
            ],
        )
    except ValueError as exc:
        return emit_result(
            "ri index query",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code="INVALID_INDEX_QUERY", message=str(exc))],
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    warnings: list[CliMessage] = []
    if hybrid.warning_code and hybrid.warning_message:
        warnings.append(
            CliMessage(
                code=hybrid.warning_code,
                message=hybrid.warning_message,
                remediation=hybrid.remediation,
            )
        )

    return emit_result(
        "ri index query",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        telemetry={"elapsed_ms": elapsed_ms, "mode": hybrid.mode},
        warnings=warnings,
        data={
            "query": args.text,
            "kind": args.kind,
            "evidence_tier": args.tier,
            "mode": hybrid.mode,
            "semantic_requested": hybrid.semantic_requested,
            "semantic_used": hybrid.semantic_used,
            "count": len(hybrid.hits),
            "hits": [h.model_dump(mode="json") for h in hybrid.hits],
        },
    )


def handle_index_status(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, err_code = _open_ws_or_error(args, "ri index status")
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    cfg = ws.load_config()
    status = index_status(ws)
    warnings: list[CliMessage] = []
    if status.is_stale:
        warnings.append(
            CliMessage(
                code="INDEX_STALE",
                message=(
                    "Derived index .research/index.db is missing or stale "
                    f"({', '.join(status.stale_reasons)})."
                ),
                remediation="Run 'ri index rebuild' to synchronize .research/index.db.",
            )
        )
    if status.semantic_threshold_exceeded:
        warnings.append(
            CliMessage(
                code="SEMANTIC_THRESHOLD_EXCEEDED",
                message=(
                    f"Workspace has {status.total_docs} records (>{status.semantic_optin_threshold}"
                    " threshold); optional `--extra semantic` (sqlite-vec) hybrid retrieval "
                    "is recommended."
                ),
                remediation="Install optional semantic retrieval via `uv sync --extra semantic`.",
            )
        )

    return emit_result(
        "ri index status",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        warnings=warnings,
        data=status.model_dump(mode="json"),
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri index rebuild|query|status`` commands."""
    p_index = subparsers.add_parser(
        "index",
        parents=[GLOBAL_PARENT_PARSER],
        help="Manage and query disposable SQLite + FTS5 derived index (.research/index.db).",
    )
    p_index.set_defaults(handler=_missing_subcommand)
    sub = p_index.add_subparsers(dest="index_action", metavar="<rebuild|query|status>")

    p_rebuild = sub.add_parser(
        "rebuild",
        parents=[GLOBAL_PARENT_PARSER],
        help="Deterministically rebuild .research/index.db from canonical workspace stores.",
    )
    p_rebuild.set_defaults(handler=handle_index_rebuild)

    p_query = sub.add_parser(
        "query",
        parents=[GLOBAL_PARENT_PARSER],
        help="BM25 full-text query over .research/index.db with Turkish folding and SQL JOINs.",
    )
    p_query.add_argument("text", help="Search query text.")
    p_query.add_argument(
        "--kind",
        choices=["all", "source", "evidence", "claim"],
        default="all",
        help="Record type filter (default: all).",
    )
    p_query.add_argument(
        "--tier",
        default=None,
        help="Evidence tier filter (e.g. L1_FULLTEXT_SPAN, L2_ABSTRACT_ONLY, L3_METADATA_CITED).",
    )
    p_query.add_argument("--limit", type=int, default=20, help="Max ranked hits to return.")
    p_query.add_argument(
        "--semantic",
        action="store_true",
        default=False,
        help="Opt-in sqlite-vec hybrid RRF search (gracefully falls back to FTS5 if unavailable).",
    )
    p_query.add_argument(
        "--no-auto-rebuild",
        action="store_true",
        help="Fail instead of automatically rebuilding .research/index.db when missing.",
    )
    p_query.set_defaults(handler=handle_index_query)

    p_status = sub.add_parser(
        "status",
        parents=[GLOBAL_PARENT_PARSER],
        help="Report record counts, scale thresholds (>500 / >2000), and index staleness.",
    )
    p_status.set_defaults(handler=handle_index_status)
