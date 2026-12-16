"""CLI commands for academic & provenance exports: ``ri export ...``."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result
from research_intel.core.io_utils import sha256_file, write_json, write_text_utf8
from research_intel.core.provenance import (
    export_ai_disclosure,
    export_prov_jsonld,
    record_event,
)
from research_intel.core.workspace import Workspace
from research_intel.export.bib_csl import (
    export_bibtex,
    export_csl_json,
    format_citations,
)
from research_intel.export.md_to_docx import build_docx
from research_intel.export.pdf_render import render_docx_to_pdf
from research_intel.export.xlsx_matrix import export_workspace_matrix_xlsx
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


def _try_open_workspace(explicit: str | None) -> tuple[Workspace | None, str | None]:
    if explicit is not None:
        try:
            return Workspace.open(explicit), None
        except FileNotFoundError as exc:
            return None, str(exc)
    root = Workspace.find_root()
    return (Workspace(root), None) if root is not None else (None, None)


def _missing_subcommand(args: argparse.Namespace) -> int:
    return emit_result(
        "ri export",
        ok=False,
        exit_code=ExitCode.USAGE_ERROR,
        as_json=bool(getattr(args, "json", False)),
        errors=[
            CliMessage(
                code="MISSING_SUBCOMMAND",
                message=(
                    "Specify an export subcommand: 'bib', 'csl', 'citations', 'table', "
                    "'docx', 'pdf', 'ai-disclosure', or 'prov-jsonld'."
                ),
            )
        ],
    )


def handle_export_bib(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, err_code = _open_ws_or_error(args, "ri export bib")
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    cfg = ws.load_config()
    catalog = ws.load_catalog()
    include_blocked = bool(args.include_blocked)
    content = export_bibtex(catalog, include_blocked=include_blocked)

    out_path = Path(args.out).resolve() if args.out else ws.library_bib_path
    write_text_utf8(out_path, content)
    digest = sha256_file(out_path)
    entry_count = content.count("\n@") + (1 if content.lstrip().startswith("@") else 0)

    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri export bib",
        output_sha256=digest,
        summary_note=f"Exported {entry_count} BibTeX entries to {out_path.name}.",
    )
    return emit_result(
        "ri export bib",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=prov.prov_id,
        data={
            "output_path": str(out_path),
            "entries_count": entry_count,
            "sha256": digest,
        },
    )


def handle_export_csl(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, err_code = _open_ws_or_error(args, "ri export csl")
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    cfg = ws.load_config()
    catalog = ws.load_catalog()
    items = export_csl_json(catalog, include_blocked=bool(args.include_blocked))

    out_path = (
        Path(args.out).resolve()
        if args.out
        else (ws.outputs_dir / "references.csl.json").resolve()
    )
    write_json(out_path, items)
    digest = sha256_file(out_path)

    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri export csl",
        output_sha256=digest,
        summary_note=f"Exported {len(items)} CSL-JSON items to {out_path.name}.",
    )
    return emit_result(
        "ri export csl",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=prov.prov_id,
        data={
            "output_path": str(out_path),
            "entries_count": len(items),
            "sha256": digest,
        },
    )


def handle_export_citations(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, err_code = _open_ws_or_error(args, "ri export citations")
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    cfg = ws.load_config()
    catalog = ws.load_catalog()
    entries = format_citations(
        catalog,
        style=args.style,
        locale=cfg.locale,
        include_blocked=bool(args.include_blocked),
    )
    out_written: str | None = None
    if args.out:
        out_path = Path(args.out).resolve()
        write_text_utf8(out_path, "\n".join(entries) + ("\n" if entries else ""))
        out_written = str(out_path)

    return emit_result(
        "ri export citations",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        human_text="\n".join(entries) if not as_json else None,
        data={
            "style": args.style,
            "count": len(entries),
            "entries": entries,
            "output_path": out_written,
        },
    )


def handle_export_table(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, err_code = _open_ws_or_error(args, "ri export table")
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    cfg = ws.load_config()
    if args.format != "xlsx":
        return emit_result(
            "ri export table",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="UNSUPPORTED_TABLE_FORMAT",
                    message=f"Unsupported table export format {args.format!r}; expected 'xlsx'.",
                )
            ],
        )

    info = export_workspace_matrix_xlsx(ws, out_path=args.out)
    digest = sha256_file(info["output_path"])
    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri export table",
        output_sha256=digest,
        summary_note=(
            f"Exported one-way Excel matrix ({info['sources_count']} sources, "
            f"{info['evidence_count']} evidence units)."
        ),
    )
    info["sha256"] = digest
    return emit_result(
        "ri export table",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=prov.prov_id,
        data=info,
    )


def handle_export_docx(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, ws_err = _try_open_workspace(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            "ri export docx",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_NOT_FOUND", message=ws_err)],
        )

    try:
        info = build_docx(
            args.md,
            args.out_docx,
            workspace=ws,
            citation_style=args.style,
            locale=args.locale,
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri export docx",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="EXPORT_DOCX_ERROR", message=str(exc))],
        )

    ws_id: str | None = None
    locale = None
    prov_id: str | None = None
    digest = sha256_file(info["output_docx"])
    info["sha256"] = digest

    if ws is not None:
        cfg = ws.load_config()
        ws_id = cfg.workspace_id
        locale = cfg.locale
        prov = record_event(
            ws,
            activity_type="export_artifact",
            tool_name="ri export docx",
            output_sha256=digest,
            summary_note=(
                f"Built DOCX ({info['tables_count']} tables, {info['figures_count']} figures, "
                f"{info['references_count']} references)."
            ),
        )
        prov_id = prov.prov_id

    return emit_result(
        "ri export docx",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        provenance_event_id=prov_id,
        warnings=[CliMessage(code="DOCX_WARNING", message=w) for w in info.get("warnings", [])],
        data=info,
    )


def handle_export_pdf(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, ws_err = _try_open_workspace(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            "ri export pdf",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_NOT_FOUND", message=ws_err)],
        )

    try:
        result = render_docx_to_pdf(args.docx, args.pdf)
    except (FileNotFoundError, RuntimeError) as exc:
        return emit_result(
            "ri export pdf",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="EXPORT_PDF_ERROR", message=str(exc))],
        )

    digest = sha256_file(result.pdf_path)
    ws_id: str | None = None
    locale = None
    prov_id: str | None = None
    if ws is not None:
        cfg = ws.load_config()
        ws_id = cfg.workspace_id
        locale = cfg.locale
        prov = record_event(
            ws,
            activity_type="export_artifact",
            tool_name="ri export pdf",
            output_sha256=digest,
            summary_note=(
                f"Rendered PDF via {result.engine} "
                f"(pages={result.page_count}, pdfa={result.pdfa_guaranteed})."
            ),
        )
        prov_id = prov.prov_id

    return emit_result(
        "ri export pdf",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        provenance_event_id=prov_id,
        warnings=[CliMessage(code="PDF_RENDER_WARNING", message=w) for w in result.warnings],
        data={
            "docx_path": str(result.docx_path),
            "pdf_path": str(result.pdf_path),
            "engine": result.engine,
            "page_count": result.page_count,
            "pdfa_guaranteed": result.pdfa_guaranteed,
            "sha256": digest,
        },
    )


def handle_export_ai_disclosure(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, err_code = _open_ws_or_error(args, "ri export ai-disclosure")
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    cfg = ws.load_config()
    try:
        text = export_ai_disclosure(ws, fmt=args.format)
    except ValueError as exc:
        return emit_result(
            "ri export ai-disclosure",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code="INVALID_DISCLOSURE_FORMAT", message=str(exc))],
        )

    out_written: str | None = None
    if args.out:
        out_path = Path(args.out).resolve()
        write_text_utf8(out_path, text)
        out_written = str(out_path)

    return emit_result(
        "ri export ai-disclosure",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        human_text=text if not as_json else None,
        data={
            "format": args.format,
            "content": text,
            "output_path": out_written,
        },
    )


def handle_export_prov_jsonld(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, err_code = _open_ws_or_error(args, "ri export prov-jsonld")
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    cfg = ws.load_config()
    graph_doc: dict[str, Any] = export_prov_jsonld(ws)

    out_written: str | None = None
    if args.out:
        out_path = Path(args.out).resolve()
        write_json(out_path, graph_doc)
        out_written = str(out_path)

    return emit_result(
        "ri export prov-jsonld",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        data={
            "node_count": len(graph_doc.get("@graph", [])),
            "output_path": out_written,
            "jsonld": graph_doc,
        },
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri export ...`` commands."""
    p_export = subparsers.add_parser(
        "export",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export bibliography, Excel matrix, DOCX, PDF, AI disclosure, and PROV-O JSON-LD.",
    )
    p_export.set_defaults(handler=_missing_subcommand)
    sub = p_export.add_subparsers(
        dest="export_action",
        metavar="<bib|csl|citations|table|docx|pdf|ai-disclosure|prov-jsonld>",
    )

    p_bib = sub.add_parser(
        "bib",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export sources/catalog.json to BibTeX (default: sources/library.bib).",
    )
    p_bib.add_argument("--out", default=None, help="Output .bib path.")
    p_bib.add_argument(
        "--include-blocked",
        action="store_true",
        help="Include blocked sources in export (default: skip blocked).",
    )
    p_bib.set_defaults(handler=handle_export_bib)

    p_csl = sub.add_parser(
        "csl",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export sources/catalog.json to standard CSL-JSON.",
    )
    p_csl.add_argument("--out", default=None, help="Output .csl.json path.")
    p_csl.add_argument("--include-blocked", action="store_true")
    p_csl.set_defaults(handler=handle_export_csl)

    p_cites = sub.add_parser(
        "citations",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export formatted citation entries in TÜBİTAK or APA 7 style.",
    )
    p_cites.add_argument("--style", choices=["tubitak", "apa"], default="tubitak")
    p_cites.add_argument("--out", default=None, help="Optional output text file.")
    p_cites.add_argument("--include-blocked", action="store_true")
    p_cites.set_defaults(handler=handle_export_citations)

    p_tbl = sub.add_parser(
        "table",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export one-way derived literature matrix spreadsheet (--format xlsx).",
    )
    p_tbl.add_argument("--format", choices=["xlsx"], default="xlsx")
    p_tbl.add_argument("--out", default=None, help="Output .xlsx path.")
    p_tbl.set_defaults(handler=handle_export_table)

    p_docx = sub.add_parser(
        "docx",
        parents=[GLOBAL_PARENT_PARSER],
        help="Build academic Word DOCX from Markdown (neutral RI styles).",
    )
    p_docx.add_argument("md", help="Input Markdown file.")
    p_docx.add_argument("out_docx", help="Output DOCX file.")
    p_docx.add_argument("--style", choices=["tubitak", "apa"], default="tubitak")
    p_docx.add_argument("--locale", choices=["tr", "en"], default=None)
    p_docx.set_defaults(handler=handle_export_docx)

    p_pdf = sub.add_parser(
        "pdf",
        parents=[GLOBAL_PARENT_PARSER],
        help="Render DOCX to PDF via Word COM (Windows) or LibreOffice fallback.",
    )
    p_pdf.add_argument("docx", help="Input DOCX file.")
    p_pdf.add_argument("pdf", nargs="?", default=None, help="Optional output PDF path.")
    p_pdf.set_defaults(handler=handle_export_pdf)

    p_ai = sub.add_parser(
        "ai-disclosure",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export AI/ÜYZ usage disclosure statement from logs/provenance.jsonl.",
    )
    p_ai.add_argument(
        "--format",
        choices=["tubitak-uyz", "ieee", "elsevier", "generic"],
        default="tubitak-uyz",
    )
    p_ai.add_argument("--out", default=None, help="Optional output Markdown path.")
    p_ai.set_defaults(handler=handle_export_ai_disclosure)

    p_prov = sub.add_parser(
        "prov-jsonld",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export W3C PROV-O JSON-LD provenance graph from logs/provenance.jsonl.",
    )
    p_prov.add_argument("--out", default=None, help="Optional output JSON-LD path.")
    p_prov.set_defaults(handler=handle_export_prov_jsonld)
