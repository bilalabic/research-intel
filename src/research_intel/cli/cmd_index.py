"""CLI commands for disposable SQLite + FTS5 derived index: ``ri index rebuild|query|status``."""

from __future__ import annotations

import argparse
import time

from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result
from research_intel.core.cli_helpers import (
    make_missing_subcommand_handler,
    open_workspace_and_config,
)
from research_intel.schemas.common import CliMessage, ExitCode


def handle_index_rebuild(args: argparse.Namespace) -> int:
    from research_intel.index.sqlite_fts import rebuild_index

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri index rebuild")
    if err_code is not None or ws is None or cfg is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    stats = rebuild_index(ws)
    return emit_result(
        "ri index rebuild",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        quiet=quiet,
        telemetry={"elapsed_ms": stats.elapsed_ms, "total_docs": stats.total_docs},
        data=stats.model_dump(mode="json"),
    )


def handle_index_query(args: argparse.Namespace) -> int:
    from research_intel.index.semantic_vec import HybridSearchResult, query_hybrid
    from research_intel.index.sqlite_fts import query_fts

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    include_excluded = bool(getattr(args, "include_excluded", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri index query")
    if err_code is not None or ws is None or cfg is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    t0 = time.perf_counter()
    try:
        if not bool(args.semantic):
            fts_hits = query_fts(
                ws,
                args.text,
                kind=args.kind,
                evidence_tier=args.tier,
                limit=args.limit,
                auto_rebuild=not bool(args.no_auto_rebuild),
                include_excluded=include_excluded,
            )
            hybrid = HybridSearchResult(
                query=args.text,
                mode="fts5_only",
                semantic_requested=False,
                semantic_used=False,
                fts_count=len(fts_hits),
                vec_count=0,
                hits=fts_hits,
            )
        else:
            hybrid = query_hybrid(
                ws,
                args.text,
                enable_semantic=True,
                kind=args.kind,
                evidence_tier=args.tier,
                limit=args.limit,
                auto_rebuild=not bool(args.no_auto_rebuild),
            )
            if include_excluded and not hybrid.semantic_used:
                fts_hits = query_fts(
                    ws,
                    args.text,
                    kind=args.kind,
                    evidence_tier=args.tier,
                    limit=args.limit,
                    auto_rebuild=not bool(args.no_auto_rebuild),
                    include_excluded=True,
                )
                hybrid = hybrid.model_copy(
                    update={"fts_count": len(fts_hits), "hits": fts_hits}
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
            errors=[
                CliMessage(
                    code="INVALID_INDEX_QUERY",
                    message=str(exc),
                    remediation="Provide a non-empty search query and valid --kind/--tier filters.",
                )
            ],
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

    result_data: dict[str, object] = {
        "query": args.text,
        "kind": args.kind,
        "evidence_tier": args.tier,
        "mode": hybrid.mode,
        "semantic_requested": hybrid.semantic_requested,
        "semantic_used": hybrid.semantic_used,
        "count": len(hybrid.hits),
        "hits": [h.model_dump(mode="json") for h in hybrid.hits],
    }
    if include_excluded:
        result_data["include_excluded"] = True

    return emit_result(
        "ri index query",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        quiet=quiet,
        telemetry={"elapsed_ms": elapsed_ms, "mode": hybrid.mode},
        warnings=warnings,
        data=result_data,
    )


def handle_index_status(args: argparse.Namespace) -> int:
    from research_intel.index.sqlite_fts import index_status

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri index status")
    if err_code is not None or ws is None or cfg is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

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
        quiet=quiet,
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
    p_index.set_defaults(
        handler=make_missing_subcommand_handler(
            p_index,
            "ri index",
            valid_subcommands=("rebuild", "query", "status"),
        )
    )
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
    p_query.add_argument(
        "--include-excluded",
        action="store_true",
        help="Include UNVERIFIED_BLOCKED, RETRACTED_BLOCKED, and screened_out catalog records.",
    )
    p_query.set_defaults(handler=handle_index_query)

    p_status = sub.add_parser(
        "status",
        parents=[GLOBAL_PARENT_PARSER],
        help="Report record counts, scale thresholds (>500 / >2000), and index staleness.",
    )
    p_status.set_defaults(handler=handle_index_status)
