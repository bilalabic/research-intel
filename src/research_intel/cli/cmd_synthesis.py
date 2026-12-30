"""First-class CLI commands for Argument & Contradiction Synthesis Graphs:
``ri synthesis validate|render|analyze``.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from pydantic import ValidationError

from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result, render_kv
from research_intel.core.cli_helpers import (
    emit_permission_error,
    make_missing_subcommand_handler,
    open_workspace_and_config,
)
from research_intel.core.io_utils import load_structured_input, write_text_utf8
from research_intel.schemas.common import CliMessage, ExitCode


def handle_synthesis_validate(args: argparse.Namespace) -> int:
    from research_intel.knowledge.store import OrphanReferenceError
    from research_intel.knowledge.synthesis_graph import (
        _validate_and_save_graph_with_prov,
        build_workspace_node_labels,
        render_contradiction_matrix_md,
    )

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri synthesis validate")
    if err_code is not None or ws is None or cfg is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    try:
        payload = load_structured_input(
            getattr(args, "input", None),
            bool(getattr(args, "stdin", False)),
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri synthesis validate",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message=str(exc),
                    remediation=(
                        "Pass a UTF-8 JSON/YAML graph payload via '--input <file>' or '--stdin'."
                    ),
                )
            ],
        )

    if not isinstance(payload, dict):
        return emit_result(
            "ri synthesis validate",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="SynthesisGraph payload must be a JSON object.",
                    remediation="Provide a SynthesisGraph object with themes, edges, and gaps.",
                )
            ],
        )

    try:
        graph, prov, graph_path = _validate_and_save_graph_with_prov(
            ws,
            payload,
            llm_involved=bool(getattr(args, "llm_involved", False)),
            model_id=getattr(args, "model_id", None),
            host_platform=getattr(args, "host_platform", None),
        )
    except OrphanReferenceError as exc:
        return emit_result(
            "ri synthesis validate",
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code=exc.code,
                    message=str(exc),
                    remediation=(
                        "Verify all referenced claim_id and evidence_id entries exist in "
                        "knowledge/claims.jsonl and knowledge/evidence.jsonl."
                    ),
                )
            ],
        )
    except (ValidationError, ValueError) as exc:
        return emit_result(
            "ri synthesis validate",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="SYNTHESIS_GRAPH_VALIDATION_ERROR",
                    message=str(exc),
                    remediation="Fix schema/field errors in the synthesis graph payload and retry.",
                )
            ],
        )

    rendered_md_path: str | None = None
    out_arg = getattr(args, "out", None)
    if out_arg is not None:
        md_content = render_contradiction_matrix_md(
            graph,
            locale=args.locale,
            node_labels=build_workspace_node_labels(ws),
        )
        try:
            out_md = write_text_utf8(Path(out_arg).resolve(), md_content)
        except PermissionError as exc:
            return emit_permission_error(
                "ri synthesis validate",
                exc,
                path=out_arg,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
            )
        rendered_md_path = str(out_md)

    contradictions_count = sum(1 for e in graph.edges if e.relation == "CONTRADICTS")
    qualifies_count = sum(1 for e in graph.edges if e.relation == "QUALIFIES")

    human_text: str | None = None
    if not as_json:
        human_text = "\n".join(
            [
                f"[OK] ri synthesis validate ({cfg.workspace_id})",
                render_kv(
                    [
                        ("graph_path", str(graph_path)),
                        ("rendered_md_path", rendered_md_path or "-"),
                        ("themes", len(graph.themes)),
                        (
                            "edges",
                            f"{len(graph.edges)} "
                            f"(contradictions={contradictions_count}, "
                            f"qualifies={qualifies_count})",
                        ),
                        ("gaps", len(graph.gaps)),
                        ("provenance_event_id", prov.prov_id),
                    ]
                ),
            ]
        )

    return emit_result(
        "ri synthesis validate",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=prov.prov_id,
        human_text=human_text,
        quiet=quiet,
        data={
            "graph_path": str(graph_path),
            "rendered_md_path": rendered_md_path,
            "themes_count": len(graph.themes),
            "edges_count": len(graph.edges),
            "contradictions_count": contradictions_count,
            "qualifies_count": qualifies_count,
            "gaps_count": len(graph.gaps),
            "graph": graph.model_dump(mode="json", by_alias=True),
        },
    )


def handle_synthesis_render(args: argparse.Namespace) -> int:
    from research_intel.knowledge.store import OrphanReferenceError
    from research_intel.knowledge.synthesis_graph import (
        SynthesisGraph,
        _validate_graph_references,
        build_workspace_node_labels,
        load_synthesis_graph,
        render_contradiction_matrix_md,
        synthesis_graph_path,
    )

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri synthesis render")
    if err_code is not None or ws is None or cfg is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    graph_path = synthesis_graph_path(ws)
    has_input = getattr(args, "input", None) is not None or bool(getattr(args, "stdin", False))

    if has_input:
        try:
            payload = load_structured_input(
                getattr(args, "input", None),
                bool(getattr(args, "stdin", False)),
            )
            if not isinstance(payload, dict):
                raise ValueError("SynthesisGraph payload must be a JSON object.")
            graph = SynthesisGraph.model_validate(payload)
        except (FileNotFoundError, ValidationError, ValueError) as exc:
            return emit_result(
                "ri synthesis render",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message=str(exc),
                        remediation=(
                            "Pass a valid SynthesisGraph JSON/YAML file or omit '--input' "
                            "to render the saved graph."
                        ),
                    )
                ],
            )
    else:
        existing = load_synthesis_graph(ws)
        if existing is None:
            return emit_result(
                "ri synthesis render",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[
                    CliMessage(
                        code="SYNTHESIS_GRAPH_NOT_FOUND",
                        message=f"No saved synthesis graph found at {graph_path}.",
                        remediation=(
                            "Run 'ri synthesis validate --input <graph.json>' first, or pass "
                            "'--input <graph.json>' directly to 'ri synthesis render'."
                        ),
                    )
                ],
            )
        graph = existing

    try:
        _validate_graph_references(ws, graph)
    except OrphanReferenceError as exc:
        return emit_result(
            "ri synthesis render",
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code=exc.code,
                    message=str(exc),
                    remediation=(
                        "Verify all referenced claim_id and evidence_id entries exist in "
                        "knowledge/claims.jsonl and knowledge/evidence.jsonl and are non-retracted."
                    ),
                )
            ],
        )

    md_content = render_contradiction_matrix_md(
        graph,
        locale=args.locale,
        node_labels=build_workspace_node_labels(ws),
    )
    rendered_md_path: str | None = None
    out_arg = getattr(args, "out", None)
    if out_arg is not None:
        try:
            out_md = write_text_utf8(Path(out_arg).resolve(), md_content)
        except PermissionError as exc:
            return emit_permission_error(
                "ri synthesis render",
                exc,
                path=out_arg,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
            )
        rendered_md_path = str(out_md)

    contradictions_count = sum(1 for e in graph.edges if e.relation == "CONTRADICTS")
    qualifies_count = sum(1 for e in graph.edges if e.relation == "QUALIFIES")

    human_text: str | None = None
    if not as_json:
        if rendered_md_path is not None:
            human_text = "\n".join(
                [
                    f"[OK] ri synthesis render ({cfg.workspace_id})",
                    render_kv(
                        [
                            ("rendered_md_path", rendered_md_path),
                            ("locale", args.locale),
                            ("themes", len(graph.themes)),
                            ("edges", len(graph.edges)),
                            ("gaps", len(graph.gaps)),
                        ]
                    ),
                ]
            )
        else:
            human_text = md_content

    return emit_result(
        "ri synthesis render",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        human_text=human_text,
        quiet=quiet,
        data={
            "graph_path": str(graph_path),
            "rendered_md_path": rendered_md_path,
            "locale": args.locale,
            "themes_count": len(graph.themes),
            "edges_count": len(graph.edges),
            "contradictions_count": contradictions_count,
            "qualifies_count": qualifies_count,
            "gaps_count": len(graph.gaps),
            "markdown": md_content,
        },
    )


def handle_synthesis_analyze(args: argparse.Namespace) -> int:
    from research_intel.knowledge.store import OrphanReferenceError
    from research_intel.knowledge.synthesis_graph import (
        SynthesisGraph,
        _validate_graph_references,
        analyze_synthesis_graph,
        load_synthesis_graph,
        synthesis_graph_path,
    )

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri synthesis analyze")
    if err_code is not None or ws is None or cfg is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    top_n = getattr(args, "top", 10)
    if top_n is not None and (isinstance(top_n, bool) or int(top_n) < 1):
        return emit_result(
            "ri synthesis analyze",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="INVALID_ARGUMENT",
                    message=f"--top must be a positive integer >= 1 (got {top_n!r}).",
                    remediation="Pass a positive integer such as '--top 10'.",
                )
            ],
        )
    resolved_top = int(top_n) if top_n is not None else None

    graph_path = synthesis_graph_path(ws)
    has_input = getattr(args, "input", None) is not None or bool(getattr(args, "stdin", False))

    if has_input:
        try:
            payload = load_structured_input(
                getattr(args, "input", None),
                bool(getattr(args, "stdin", False)),
            )
            if not isinstance(payload, dict):
                raise ValueError("SynthesisGraph payload must be a JSON object.")
            graph = SynthesisGraph.model_validate(payload)
        except (FileNotFoundError, ValidationError, ValueError) as exc:
            return emit_result(
                "ri synthesis analyze",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message=str(exc),
                        remediation=(
                            "Pass a valid SynthesisGraph JSON/YAML file or omit '--input' "
                            "to analyze the saved graph."
                        ),
                    )
                ],
            )
    else:
        existing = load_synthesis_graph(ws)
        if existing is None:
            return emit_result(
                "ri synthesis analyze",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[
                    CliMessage(
                        code="SYNTHESIS_GRAPH_NOT_FOUND",
                        message=f"No saved synthesis graph found at {graph_path}.",
                        remediation=(
                            "Run 'ri synthesis validate --input <graph.json>' first, or pass "
                            "'--input <graph.json>' directly to 'ri synthesis analyze'."
                        ),
                    )
                ],
            )
        graph = existing

    try:
        _validate_graph_references(ws, graph)
    except OrphanReferenceError as exc:
        return emit_result(
            "ri synthesis analyze",
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code=exc.code,
                    message=str(exc),
                    remediation=(
                        "Verify all referenced claim_id and evidence_id entries exist in "
                        "knowledge/claims.jsonl and knowledge/evidence.jsonl and are non-retracted."
                    ),
                )
            ],
        )

    analysis = analyze_synthesis_graph(graph, workspace=ws, top_n=resolved_top)
    summary = analysis["summary"]
    frustrated = analysis["frustrated_triangles"]
    leaderboard = analysis["retraction_spof_leaderboard"]

    cli_warnings: list[CliMessage] = []
    if frustrated:
        chains = ", ".join(str(t["chain"]) for t in frustrated[:3])
        cli_warnings.append(
            CliMessage(
                code="UNRESOLVED_TRANSITIVE_CONFLICT",
                message=(
                    f"Detected {len(frustrated)} frustrated signed triangle(s) "
                    f"(A->B->C with A CONTRADICTS C): {chains}."
                ),
                remediation=(
                    "Reconcile transitive contradiction chains with explicit QUALIFIES edges "
                    "or scope caveats before final synthesis."
                ),
            )
        )

    human_text: str | None = None
    if not as_json:
        top_spof = (
            f"{leaderboard[0]['source_id']} (score={leaderboard[0]['blast_radius_score']}, "
            f"collapsed={leaderboard[0]['collapsed_count']}, "
            f"degraded={leaderboard[0]['degraded_count']})"
            if leaderboard
            else "-"
        )
        human_text = "\n".join(
            [
                f"[OK] ri synthesis analyze ({cfg.workspace_id})",
                render_kv(
                    [
                        ("graph_path", str(graph_path)),
                        ("nodes", summary["nodes_count"]),
                        ("edges", summary["edges_count"]),
                        ("contested_index", f"{summary['contested_index']:.4f}"),
                        ("frustrated_triangles", summary["frustrated_triangles_count"]),
                        ("sources_analyzed", summary["sources_analyzed"]),
                        ("spof_sources", summary["spof_sources_count"]),
                        ("top_spof", top_spof),
                    ]
                ),
            ]
        )

    return emit_result(
        "ri synthesis analyze",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        warnings=cli_warnings,
        human_text=human_text,
        quiet=quiet,
        data={
            "graph_path": str(graph_path),
            "top": resolved_top,
            **analysis,
        },
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri synthesis validate|render|analyze`` commands."""
    p_synth = subparsers.add_parser(
        "synthesis",
        parents=[GLOBAL_PARENT_PARSER],
        help="Validate, persist, render, and analyze Argument & Contradiction Synthesis Graphs.",
    )
    p_synth.set_defaults(
        handler=make_missing_subcommand_handler(
            p_synth,
            "ri synthesis",
            valid_subcommands=("validate", "render", "analyze"),
        )
    )
    synth_sub = p_synth.add_subparsers(
        dest="synthesis_action", metavar="<validate|render|analyze>"
    )

    p_val = synth_sub.add_parser(
        "validate",
        parents=[GLOBAL_PARENT_PARSER],
        help="Validate a SynthesisGraph against workspace evidence/claims and persist it.",
    )
    p_val.add_argument(
        "--input",
        default=None,
        help="UTF-8 JSON/YAML synthesis graph payload file (or '-' for stdin).",
    )
    p_val.add_argument(
        "--stdin",
        action="store_true",
        help="Read UTF-8 JSON/YAML synthesis graph payload from stdin.",
    )
    p_val.add_argument(
        "--out",
        default=None,
        help="Optional Markdown output path for Contradiction Matrix + HTML-free Mermaid diagram.",
    )
    p_val.add_argument(
        "--locale",
        choices=["bilingual", "tr", "en"],
        default="bilingual",
        help="Markdown report language mode when --out is set (default: bilingual).",
    )
    p_val.add_argument(
        "--llm-involved",
        action="store_true",
        help="Record llm_involved=True in logs/provenance.jsonl (default: False).",
    )
    p_val.add_argument(
        "--model-id",
        default=None,
        help="Optional LLM model identifier recorded in provenance when --llm-involved is set.",
    )
    p_val.add_argument(
        "--host-platform",
        choices=["claude_code", "openai_codex", "google_antigravity", "cli_local"],
        default=None,
        help="Optional host platform recorded in provenance.",
    )
    p_val.set_defaults(handler=handle_synthesis_validate)

    p_ren = synth_sub.add_parser(
        "render",
        parents=[GLOBAL_PARENT_PARSER],
        help="Render a Markdown Contradiction Matrix + HTML-free Mermaid flowchart.",
    )
    p_ren.add_argument(
        "--input",
        default=None,
        help=(
            "Optional UTF-8 JSON/YAML synthesis graph file "
            "(defaults to saved synthesis_graph.json)."
        ),
    )
    p_ren.add_argument(
        "--stdin",
        action="store_true",
        help="Read UTF-8 JSON/YAML synthesis graph payload from stdin.",
    )
    p_ren.add_argument(
        "--out",
        default=None,
        help="Optional Markdown output file path (prints to stdout in human mode if omitted).",
    )
    p_ren.add_argument(
        "--locale",
        choices=["bilingual", "tr", "en"],
        default="bilingual",
        help="Markdown report language mode (default: bilingual).",
    )
    p_ren.set_defaults(handler=handle_synthesis_render)

    p_ana = synth_sub.add_parser(
        "analyze",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Compute Brandes betweenness, Support PageRank, contested_index, frustrated "
            "triangles, and Retraction SPOF blast-radius rankings."
        ),
    )
    p_ana.add_argument(
        "--input",
        default=None,
        help=(
            "Optional UTF-8 JSON/YAML synthesis graph file "
            "(defaults to saved synthesis_graph.json)."
        ),
    )
    p_ana.add_argument(
        "--stdin",
        action="store_true",
        help="Read UTF-8 JSON/YAML synthesis graph payload from stdin.",
    )
    p_ana.add_argument(
        "--top",
        type=int,
        default=10,
        help="Maximum entries to return in top bridge/support/SPOF leaderboards (default: 10).",
    )
    p_ana.set_defaults(handler=handle_synthesis_analyze)


__all__ = ["register"]
