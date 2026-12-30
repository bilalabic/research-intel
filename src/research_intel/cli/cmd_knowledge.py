"""CLI commands for Knowledge Store & Search: ``ri evidence``, ``ri claim``, ``ri search``."""

from __future__ import annotations

import argparse
import time
from typing import Any

from pydantic import ValidationError

from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result
from research_intel.core.io_utils import load_structured_input, read_json
from research_intel.core.workspace import Workspace
from research_intel.knowledge.search_mem import (
    InMemorySearchIndex,
    SearchKind,
    query_evidence,
)
from research_intel.knowledge.store import (
    KnowledgeStoreError,
    list_claims,
    list_evidence,
    load_claims,
    load_evidence,
    record_claims_batch,
    record_evidence_batch,
)
from research_intel.schemas.common import CliMessage, ExitCode


def _open_ws_and_config(
    args: argparse.Namespace, command: str
) -> tuple[Workspace | None, Any | None, int | None]:
    as_json = bool(getattr(args, "json", False))
    try:
        ws = Workspace.open(getattr(args, "workspace", None))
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
        return None, None, code

    try:
        cfg = ws.load_config()
    except (ValueError, ValidationError) as exc:
        code = emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="WORKSPACE_SCHEMA_ERROR",
                    message=f"Invalid workspace.json: {exc}",
                    remediation="Run 'ri doctor' or repair workspace.json.",
                )
            ],
        )
        return None, None, code
    except PermissionError as exc:
        code = emit_result(
            command,
            ok=False,
            exit_code=ExitCode.ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="PERMISSION_ERROR",
                    message=f"Cannot read workspace.json: {exc}",
                    remediation="Close any program locking workspace files and retry.",
                )
            ],
        )
        return None, None, code
    return ws, cfg, None


def _missing_action(command: str, choices: str):
    def _handler(args: argparse.Namespace) -> int:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=bool(getattr(args, "json", False)),
            errors=[
                CliMessage(
                    code="MISSING_SUBCOMMAND",
                    message=f"Specify a subcommand for '{command}': {choices}.",
                )
            ],
        )

    return _handler


def handle_evidence_add(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = _open_ws_and_config(args, "ri evidence add")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)
    try:
        payload = load_structured_input(args.input, bool(args.stdin))
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri evidence add",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
        )

    items = payload if isinstance(payload, list) else [payload]
    if not items or not all(isinstance(it, dict) for it in items):
        return emit_result(
            "ri evidence add",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="Evidence payload must be a JSON object or non-empty list of objects.",
                )
            ],
        )

    added: list[dict[str, Any]] = []
    warnings: list[CliMessage] = []
    last_prov_id: str | None = None

    try:
        results = record_evidence_batch(
            ws,
            items,
            local_file=args.doc,
            update=bool(args.update),
        )
        for res in results:
            added.append(res.evidence.model_dump(mode="json"))
            last_prov_id = res.provenance.prov_id
            for msg in res.warnings:
                warnings.append(
                    CliMessage(
                        code="TIER_TRANSPARENCY",
                        message=msg,
                        source_id=res.evidence.source_id,
                    )
                )
    except KnowledgeStoreError as exc:
        remediation: str | None = None
        if exc.code == "ANCHOR_VERIFICATION_FAILED":
            if exc.details.get("anchor_status") == "fuzzy_match":
                remediation = (
                    "Stage-4 fuzzy locator found a near-match; inspect "
                    "details.match_diagnostics.candidate_excerpt and copy the exact verbatim "
                    "quote from the parsed document."
                )
            else:
                remediation = (
                    "Copy the verbatim quote directly from the ingested .doc.json / PDF page "
                    "and retry."
                )
        elif exc.code == "DUPLICATE_EVIDENCE_ID":
            remediation = "Re-run with --update to replace existing evidence_id entries."
        return emit_result(
            "ri evidence add",
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code=exc.code,
                    message=str(exc),
                    source_id=exc.source_id,
                    remediation=remediation,
                    details=exc.details,
                )
            ],
        )
    except (ValidationError, FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri evidence add",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code="EVIDENCE_VALIDATION_ERROR", message=str(exc))],
        )

    return emit_result(
        "ri evidence add",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=last_prov_id,
        warnings=warnings,
        data={"added_count": len(added), "evidence": added},
    )


def handle_evidence_list(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = _open_ws_and_config(args, "ri evidence list")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)
    units = list_evidence(
        ws,
        source_id=args.source_id,
        evidence_tier=args.tier,
        limit=args.limit,
    )
    return emit_result(
        "ri evidence list",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        data={
            "count": len(units),
            "evidence": [u.model_dump(mode="json") for u in units],
        },
    )


def handle_evidence_query(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = _open_ws_and_config(args, "ri evidence query")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)
    t0 = time.perf_counter()
    hits = query_evidence(ws, args.text, limit=args.limit)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return emit_result(
        "ri evidence query",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        telemetry={"elapsed_ms": elapsed_ms},
        data={
            "query": args.text,
            "count": len(hits),
            "hits": [h.model_dump(mode="json") for h in hits],
        },
    )


def handle_claim_add(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = _open_ws_and_config(args, "ri claim add")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)
    try:
        payload = load_structured_input(args.input, bool(args.stdin))
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri claim add",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
        )

    items = payload if isinstance(payload, list) else [payload]
    if not items or not all(isinstance(it, dict) for it in items):
        return emit_result(
            "ri claim add",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="Claim payload must be a JSON object or non-empty list of objects.",
                )
            ],
        )

    added: list[dict[str, Any]] = []
    warnings: list[CliMessage] = []
    last_prov_id: str | None = None

    try:
        results = record_claims_batch(ws, items, update=bool(args.update))
        for res in results:
            added.append(res.claim.model_dump(mode="json"))
            last_prov_id = res.provenance.prov_id
            for msg in res.warnings:
                warnings.append(CliMessage(code="TIER_TRANSPARENCY", message=msg))
    except KnowledgeStoreError as exc:
        remediation: str | None = None
        if exc.code == "DUPLICATE_CLAIM_ID":
            remediation = "Re-run with --update to replace existing claim_id entries."
        return emit_result(
            "ri claim add",
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code=exc.code,
                    message=str(exc),
                    source_id=exc.source_id,
                    remediation=remediation,
                    details=exc.details,
                )
            ],
        )
    except (ValidationError, ValueError) as exc:
        return emit_result(
            "ri claim add",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code="CLAIM_VALIDATION_ERROR", message=str(exc))],
        )

    return emit_result(
        "ri claim add",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=last_prov_id,
        warnings=warnings,
        data={"added_count": len(added), "claims": added},
    )


def handle_claim_list(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = _open_ws_and_config(args, "ri claim list")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)
    claims = list_claims(ws, unverified_only=bool(args.unverified), limit=args.limit)
    return emit_result(
        "ri claim list",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        data={
            "count": len(claims),
            "unverified_only": bool(args.unverified),
            "claims": [c.model_dump(mode="json") for c in claims],
        },
    )


def _estimate_source_count_fast(ws: Workspace) -> int:
    if not ws.catalog_path.is_file():
        return 0
    try:
        raw = read_json(ws.catalog_path)
        if isinstance(raw, dict) and isinstance(raw.get("sources"), list):
            return len(raw["sources"])
    except (ValueError, OSError):
        pass
    return len(ws.load_catalog().sources)


def handle_search(args: argparse.Namespace) -> int:
    from research_intel.index.sqlite_fts import (
        FTS5_AUTO_THRESHOLD,
        is_index_fresh_fast,
        query_fts,
        sync_index,
    )

    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = _open_ws_and_config(args, "ri search")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    kinds: set[SearchKind] | None = set(args.kind) if args.kind else None

    fresh, indexed_docs = is_index_fresh_fast(ws)
    if fresh:
        t0 = time.perf_counter()
        hits = query_fts(ws, args.query, kinds=kinds, limit=args.limit, auto_rebuild=False)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        backend = "sqlite_fts5"
    else:
        ev_count = ws.count_evidence()
        clm_count = ws.count_claims()
        loaded_catalog: Any = None
        if ev_count + clm_count > FTS5_AUTO_THRESHOLD:
            use_fts = True
        elif ws.catalog_path.is_file() and ws.catalog_path.stat().st_size > 200_000:
            src_count = _estimate_source_count_fast(ws)
            use_fts = (src_count + ev_count + clm_count) > FTS5_AUTO_THRESHOLD
        else:
            loaded_catalog = ws.load_catalog()
            use_fts = (len(loaded_catalog.sources) + ev_count + clm_count) > FTS5_AUTO_THRESHOLD

        if use_fts:
            t0 = time.perf_counter()
            build_stats = sync_index(ws)
            hits = query_fts(ws, args.query, kinds=kinds, limit=args.limit, auto_rebuild=False)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            indexed_docs = build_stats.total_docs
            backend = "sqlite_fts5"
        else:
            catalog = loaded_catalog if loaded_catalog is not None else ws.load_catalog()
            index = InMemorySearchIndex(
                sources=catalog.sources,
                evidence=load_evidence(ws),
                claims=load_claims(ws),
            )
            t0 = time.perf_counter()
            hits = index.search(args.query, kinds=kinds, limit=args.limit)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            indexed_docs = index.document_count
            backend = "in_memory"

    return emit_result(
        "ri search",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        telemetry={
            "elapsed_ms": elapsed_ms,
            "indexed_docs": indexed_docs,
            "backend": backend,
        },
        data={
            "query": args.query,
            "count": len(hits),
            "hits": [h.model_dump(mode="json") for h in hits],
        },
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri evidence``, ``ri claim``, and ``ri search`` commands."""
    # evidence
    p_ev = subparsers.add_parser(
        "evidence",
        parents=[GLOBAL_PARENT_PARSER],
        help="Manage and query grounded EvidenceUnits in knowledge/evidence.jsonl.",
    )
    p_ev.set_defaults(handler=_missing_action("ri evidence", "add, list, query"))
    ev_sub = p_ev.add_subparsers(dest="evidence_action", metavar="<add|list|query>")

    p_ev_add = ev_sub.add_parser(
        "add",
        parents=[GLOBAL_PARENT_PARSER],
        help="Validate and add EvidenceUnit(s) via --input FILE or --stdin.",
    )
    p_ev_add.add_argument("--input", default=None, help="UTF-8 JSON/YAML evidence file.")
    p_ev_add.add_argument("--stdin", action="store_true", help="Read UTF-8 JSON from stdin.")
    p_ev_add.add_argument(
        "--doc",
        default=None,
        help="Optional local PDF/JATS/CanonicalDocument JSON for L1 anchor verification.",
    )
    p_ev_add.add_argument("--update", action="store_true", help="Replace existing evidence_id.")
    p_ev_add.set_defaults(handler=handle_evidence_add)

    p_ev_list = ev_sub.add_parser(
        "list",
        parents=[GLOBAL_PARENT_PARSER],
        help="List EvidenceUnits stored in knowledge/evidence.jsonl.",
    )
    p_ev_list.add_argument("--source-id", default=None, help="Filter by source_id.")
    p_ev_list.add_argument("--tier", default=None, help="Filter by evidence_tier.")
    p_ev_list.add_argument("--limit", type=int, default=None, help="Max items to return.")
    p_ev_list.set_defaults(handler=handle_evidence_list)

    p_ev_query = ev_sub.add_parser(
        "query",
        parents=[GLOBAL_PARENT_PARSER],
        help="Turkish-folded BM25 search over knowledge/evidence.jsonl.",
    )
    p_ev_query.add_argument("text", help="Search query text.")
    p_ev_query.add_argument("--limit", type=int, default=20, help="Max hits to return.")
    p_ev_query.set_defaults(handler=handle_evidence_query)

    # claim
    p_clm = subparsers.add_parser(
        "claim",
        parents=[GLOBAL_PARENT_PARSER],
        help="Manage evidence-linked ClaimRecords in knowledge/claims.jsonl.",
    )
    p_clm.set_defaults(handler=_missing_action("ri claim", "add, list"))
    clm_sub = p_clm.add_subparsers(dest="claim_action", metavar="<add|list>")

    p_clm_add = clm_sub.add_parser(
        "add",
        parents=[GLOBAL_PARENT_PARSER],
        help="Validate and add ClaimRecord(s) via --input FILE or --stdin.",
    )
    p_clm_add.add_argument("--input", default=None, help="UTF-8 JSON/YAML claim file.")
    p_clm_add.add_argument("--stdin", action="store_true", help="Read UTF-8 JSON from stdin.")
    p_clm_add.add_argument("--update", action="store_true", help="Replace existing claim_id.")
    p_clm_add.set_defaults(handler=handle_claim_add)

    p_clm_list = clm_sub.add_parser(
        "list",
        parents=[GLOBAL_PARENT_PARSER],
        help="List ClaimRecords stored in knowledge/claims.jsonl.",
    )
    p_clm_list.add_argument(
        "--unverified",
        action="store_true",
        help="Show only claims not yet marked SUPPORTED by entailment verification.",
    )
    p_clm_list.add_argument("--limit", type=int, default=None, help="Max items to return.")
    p_clm_list.set_defaults(handler=handle_claim_list)

    # search
    p_search = subparsers.add_parser(
        "search",
        parents=[GLOBAL_PARENT_PARSER],
        help="Unified Turkish-folded in-memory search across catalog, evidence, and claims.",
    )
    p_search.add_argument("query", help="Search query text.")
    p_search.add_argument(
        "--kind",
        action="append",
        choices=["source", "evidence", "claim"],
        default=None,
        help="Restrict search to one or more record kinds.",
    )
    p_search.add_argument("--limit", type=int, default=20, help="Max hits to return.")
    p_search.set_defaults(handler=handle_search)
