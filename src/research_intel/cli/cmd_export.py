"""CLI commands for academic & provenance exports: ``ri export ...``.

Exposes the Wave B zero-collision extension slot:
- ``EXPORT_EXTENSION_MODULES``: plugged into ``ri export <subcommand>``
"""

from __future__ import annotations

import argparse
import importlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result
from research_intel.core.cli_helpers import (
    emit_permission_error,
    make_missing_subcommand_handler,
    open_workspace_and_config,
)
from research_intel.core.io_utils import sha256_file, write_json, write_text_utf8
from research_intel.core.provenance import (
    export_ai_disclosure,
    export_prov_jsonld,
    record_event,
)
from research_intel.schemas.common import CliMessage, ExitCode

# Wave B zero-collision pluggable extension hook (RT-03).
EXPORT_EXTENSION_MODULES: tuple[str, ...] = (
    "research_intel.cli.ext_export_prisma",
)


def _load_extension_subcommands(
    module_names: Sequence[str],
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    global_parent: argparse.ArgumentParser,
) -> None:
    """Load optional Wave B export extension modules via ``register_subcommands(...)``."""
    for module_name in module_names:
        try:
            mod = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name == module_name:
                continue
            raise
        register_fn = getattr(mod, "register_subcommands", None)
        if not callable(register_fn):
            raise RuntimeError(
                f"CLI export extension module {module_name!r} must expose callable "
                "register_subcommands(subparsers, global_parent)"
            )
        register_fn(subparsers, global_parent)


def handle_export_bib(args: argparse.Namespace) -> int:
    from research_intel.export.bib_csl import export_bibtex, is_source_blocked

    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri export bib")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    catalog = ws.load_catalog()
    include_blocked = bool(args.include_blocked)
    blocked_count = sum(1 for rec in catalog.sources if is_source_blocked(rec))
    content = export_bibtex(catalog, include_blocked=include_blocked)

    out_path = Path(args.out).resolve() if args.out else ws.library_bib_path
    try:
        write_text_utf8(out_path, content)
    except PermissionError as exc:
        return emit_permission_error(
            "ri export bib",
            exc,
            path=out_path,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
        )
    digest = sha256_file(out_path)
    entry_count = content.count("\n@") + (1 if content.lstrip().startswith("@") else 0)

    warnings: list[CliMessage] = []
    if include_blocked and blocked_count > 0:
        warnings.append(
            CliMessage(
                code="BLOCKED_SOURCES_INCLUDED",
                message=(
                    f"Exported BibTeX includes {blocked_count} blocked "
                    "(retracted/unverified) source(s) via --include-blocked."
                ),
                remediation="Do not cite blocked sources in submission deliverables.",
            )
        )

    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri export bib",
        output_sha256=digest,
        summary_note=(
            f"Exported {entry_count} BibTeX entries to {out_path.name}"
            f"{' (include_blocked=True)' if include_blocked else ''}."
        ),
    )
    return emit_result(
        "ri export bib",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=prov.prov_id,
        warnings=warnings,
        data={
            "output_path": str(out_path),
            "entries_count": entry_count,
            "include_blocked": include_blocked,
            "sha256": digest,
        },
    )


def handle_export_csl(args: argparse.Namespace) -> int:
    from research_intel.export.bib_csl import export_csl_json, is_source_blocked

    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri export csl")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    catalog = ws.load_catalog()
    include_blocked = bool(args.include_blocked)
    blocked_count = sum(1 for rec in catalog.sources if is_source_blocked(rec))
    items = export_csl_json(catalog, include_blocked=include_blocked)

    out_path = (
        Path(args.out).resolve()
        if args.out
        else (ws.outputs_dir / "references.csl.json").resolve()
    )
    try:
        write_json(out_path, items)
    except PermissionError as exc:
        return emit_permission_error(
            "ri export csl",
            exc,
            path=out_path,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
        )
    digest = sha256_file(out_path)

    warnings: list[CliMessage] = []
    if include_blocked and blocked_count > 0:
        warnings.append(
            CliMessage(
                code="BLOCKED_SOURCES_INCLUDED",
                message=(
                    f"Exported CSL-JSON includes {blocked_count} blocked "
                    "(retracted/unverified) source(s) via --include-blocked."
                ),
                remediation="Do not cite blocked sources in submission deliverables.",
            )
        )

    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri export csl",
        output_sha256=digest,
        summary_note=(
            f"Exported {len(items)} CSL-JSON items to {out_path.name}"
            f"{' (include_blocked=True)' if include_blocked else ''}."
        ),
    )
    return emit_result(
        "ri export csl",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=prov.prov_id,
        warnings=warnings,
        data={
            "output_path": str(out_path),
            "entries_count": len(items),
            "include_blocked": include_blocked,
            "sha256": digest,
        },
    )


def handle_export_citations(args: argparse.Namespace) -> int:
    from research_intel.export.bib_csl import format_citations, is_source_blocked

    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri export citations")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    catalog = ws.load_catalog()
    include_blocked = bool(args.include_blocked)
    blocked_count = sum(1 for rec in catalog.sources if is_source_blocked(rec))
    entries = format_citations(
        catalog,
        style=args.style,
        locale=cfg.locale,
        include_blocked=include_blocked,
    )
    out_written: str | None = None
    prov_id: str | None = None
    if args.out:
        out_path = Path(args.out).resolve()
        try:
            write_text_utf8(out_path, "\n".join(entries) + ("\n" if entries else ""))
        except PermissionError as exc:
            return emit_permission_error(
                "ri export citations",
                exc,
                path=out_path,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
            )
        out_written = str(out_path)
        prov = record_event(
            ws,
            activity_type="export_artifact",
            tool_name="ri export citations",
            output_sha256=sha256_file(out_path),
            summary_note=(
                f"Exported {len(entries)} formatted {args.style} citations to {out_path.name}"
                f"{' (include_blocked=True)' if include_blocked else ''}."
            ),
        )
        prov_id = prov.prov_id

    warnings: list[CliMessage] = []
    if include_blocked and blocked_count > 0:
        warnings.append(
            CliMessage(
                code="BLOCKED_SOURCES_INCLUDED",
                message=(
                    f"Formatted citations include {blocked_count} blocked "
                    "(retracted/unverified) source(s) via --include-blocked."
                ),
                remediation="Do not cite blocked sources in submission deliverables.",
            )
        )

    return emit_result(
        "ri export citations",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=prov_id,
        warnings=warnings,
        human_text="\n".join(entries) if not as_json else None,
        data={
            "style": args.style,
            "count": len(entries),
            "entries": entries,
            "include_blocked": include_blocked,
            "output_path": out_written,
        },
    )


def handle_export_table(args: argparse.Namespace) -> int:
    from research_intel.export.xlsx_matrix import export_workspace_matrix_xlsx

    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri export table")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)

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

    try:
        info = export_workspace_matrix_xlsx(ws, out_path=args.out)
    except PermissionError as exc:
        return emit_permission_error(
            "ri export table",
            exc,
            path=args.out,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
        )
    except ValueError as exc:
        return emit_result(
            "ri export table",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code="EXPORT_TABLE_ERROR", message=str(exc))],
        )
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
    from research_intel.export.md_to_docx import build_docx

    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri export docx", allow_missing=True)
    if err_code is not None:
        return err_code

    try:
        info = build_docx(
            args.md,
            args.out_docx,
            workspace=ws,
            citation_style=args.style,
            locale=args.locale,
            template_path=getattr(args, "template", None),
        )
    except PermissionError as exc:
        return emit_permission_error(
            "ri export docx",
            exc,
            path=args.out_docx,
            as_json=as_json,
            workspace_id=cfg.workspace_id if cfg else None,
            locale=cfg.locale if cfg else None,
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri export docx",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id if cfg else None,
            locale=cfg.locale if cfg else None,
            errors=[CliMessage(code="EXPORT_DOCX_ERROR", message=str(exc))],
        )

    ws_id: str | None = cfg.workspace_id if cfg else None
    locale = cfg.locale if cfg else None
    prov_id: str | None = None
    digest = sha256_file(info["output_docx"])
    info["sha256"] = digest

    if ws is not None:
        tpl_suffix = (
            f", template={Path(info['template_path']).name}"
            if info.get("template_path")
            else ""
        )
        prov = record_event(
            ws,
            activity_type="export_artifact",
            tool_name="ri export docx",
            output_sha256=digest,
            summary_note=(
                f"Built DOCX ({info['tables_count']} tables, {info['figures_count']} figures, "
                f"{info['references_count']} references{tpl_suffix})."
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
    from research_intel.export.pdf_render import render_docx_to_pdf

    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri export pdf", allow_missing=True)
    if err_code is not None:
        return err_code

    try:
        result = render_docx_to_pdf(args.docx, args.pdf)
    except PermissionError as exc:
        return emit_permission_error(
            "ri export pdf",
            exc,
            path=args.pdf or args.docx,
            as_json=as_json,
            workspace_id=cfg.workspace_id if cfg else None,
            locale=cfg.locale if cfg else None,
        )
    except (FileNotFoundError, RuntimeError) as exc:
        return emit_result(
            "ri export pdf",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id if cfg else None,
            locale=cfg.locale if cfg else None,
            errors=[CliMessage(code="EXPORT_PDF_ERROR", message=str(exc))],
        )

    digest = sha256_file(result.pdf_path)
    ws_id: str | None = cfg.workspace_id if cfg else None
    locale = cfg.locale if cfg else None
    prov_id: str | None = None
    if ws is not None:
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
    ws, cfg, err_code = open_workspace_and_config(args, "ri export ai-disclosure")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)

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
        disk_text = (
            text
            if text.lstrip("\ufeff").lstrip().startswith("<!-- ri-generated-report -->")
            else f"<!-- ri-generated-report -->\n{text}"
        )
        try:
            write_text_utf8(out_path, disk_text)
        except PermissionError as exc:
            return emit_permission_error(
                "ri export ai-disclosure",
                exc,
                path=out_path,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
            )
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
    ws, cfg, err_code = open_workspace_and_config(args, "ri export prov-jsonld")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    graph_doc: dict[str, Any] = export_prov_jsonld(ws)

    out_written: str | None = None
    if args.out:
        out_path = Path(args.out).resolve()
        try:
            write_json(out_path, graph_doc)
        except PermissionError as exc:
            return emit_permission_error(
                "ri export prov-jsonld",
                exc,
                path=out_path,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
            )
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


def handle_export_ris(args: argparse.Namespace) -> int:
    from research_intel.export.bib_csl import export_ris, is_source_blocked

    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri export ris")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    catalog = ws.load_catalog()
    include_blocked = bool(args.include_blocked)
    blocked_count = sum(1 for rec in catalog.sources if is_source_blocked(rec))
    content = export_ris(catalog, include_blocked=include_blocked)

    out_path = (
        Path(args.out).resolve()
        if args.out
        else (ws.outputs_dir / "references.ris").resolve()
    )
    try:
        write_text_utf8(out_path, content)
    except PermissionError as exc:
        return emit_permission_error(
            "ri export ris",
            exc,
            path=out_path,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
        )
    digest = sha256_file(out_path)
    entry_count = sum(1 for line in content.splitlines() if line.startswith("TY  - "))

    warnings: list[CliMessage] = []
    if include_blocked and blocked_count > 0:
        warnings.append(
            CliMessage(
                code="BLOCKED_SOURCES_INCLUDED",
                message=(
                    f"Exported RIS includes {blocked_count} blocked "
                    "(retracted/unverified) source(s) via --include-blocked."
                ),
                remediation="Do not cite blocked sources in submission deliverables.",
            )
        )

    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri export ris",
        output_sha256=digest,
        summary_note=(
            f"Exported {entry_count} RIS entries to {out_path.name}"
            f"{' (include_blocked=True)' if include_blocked else ''}."
        ),
    )
    return emit_result(
        "ri export ris",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=prov.prov_id,
        warnings=warnings,
        data={
            "output_path": str(out_path),
            "entries_count": entry_count,
            "include_blocked": include_blocked,
            "sha256": digest,
        },
    )


def handle_export_report_html(args: argparse.Namespace) -> int:
    from research_intel.export.html_dossier import export_html_dossier

    as_json = bool(getattr(args, "json", False))
    ws, cfg, err_code = open_workspace_and_config(args, "ri export report-html")
    if ws is None or cfg is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    try:
        info = export_html_dossier(
            ws,
            out_path=args.out,
            meta_input=args.meta_input,
            locale=args.locale,
            record_provenance=False,
        )
    except PermissionError as exc:
        return emit_permission_error(
            "ri export report-html",
            exc,
            path=args.out or (ws.outputs_dir / "evidence-dossier.html"),
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri export report-html",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code="EXPORT_HTML_DOSSIER_ERROR", message=str(exc))],
        )

    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri export report-html",
        output_sha256=str(info["sha256"]),
        summary_note=(
            f"Exported single-file offline HTML5 Evidence Dossier to "
            f"{Path(str(info['output_path'])).name} ({len(info['sections'])} sections)."
        ),
    )
    warnings = [
        CliMessage(code="HTML_DOSSIER_WARNING", message=str(w))
        for w in info.get("warnings", [])
    ]
    return emit_result(
        "ri export report-html",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=prov.prov_id,
        warnings=warnings,
        data=info,
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri export ...`` commands."""
    p_export = subparsers.add_parser(
        "export",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Export BibTeX, CSL-JSON, RIS, citations, Excel matrix, DOCX, PDF, "
            "offline HTML Evidence Dossier, PRISMA 2020 flow, AI disclosure, and PROV-O JSON-LD."
        ),
    )
    p_export.set_defaults(
        handler=make_missing_subcommand_handler(
            p_export,
            "ri export",
            valid_subcommands=(
                "bib",
                "csl",
                "ris",
                "citations",
                "table",
                "docx",
                "pdf",
                "report-html",
                "ai-disclosure",
                "prov-jsonld",
                "prisma-flow",
            ),
        )
    )
    sub = p_export.add_subparsers(
        dest="export_action",
        metavar="<bib|csl|ris|citations|table|docx|pdf|report-html|ai-disclosure|prov-jsonld|prisma-flow>",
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
    p_csl.add_argument(
        "--include-blocked",
        action="store_true",
        help="Include blocked sources in CSL-JSON export (default: skip blocked).",
    )
    p_csl.set_defaults(handler=handle_export_csl)

    p_ris = sub.add_parser(
        "ris",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export sources/catalog.json to standard RIS (default: outputs/references.ris).",
    )
    p_ris.add_argument("--out", default=None, help="Output .ris path.")
    p_ris.add_argument(
        "--include-blocked",
        action="store_true",
        help="Include blocked sources in RIS export (default: skip blocked).",
    )
    p_ris.set_defaults(handler=handle_export_ris)

    p_cites = sub.add_parser(
        "citations",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export formatted citation entries in TÜBİTAK or APA 7 style.",
    )
    p_cites.add_argument(
        "--style",
        choices=["tubitak", "apa"],
        default="tubitak",
        help="Reference formatting style ('tubitak' or 'apa').",
    )
    p_cites.add_argument("--out", default=None, help="Optional output text file.")
    p_cites.add_argument(
        "--include-blocked",
        action="store_true",
        help="Include blocked sources in formatted citations (default: skip blocked).",
    )
    p_cites.set_defaults(handler=handle_export_citations)

    p_tbl = sub.add_parser(
        "table",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export one-way derived literature matrix spreadsheet (--format xlsx).",
    )
    p_tbl.add_argument(
        "--format",
        choices=["xlsx"],
        default="xlsx",
        help="Spreadsheet export format ('xlsx').",
    )
    p_tbl.add_argument("--out", default=None, help="Output .xlsx path.")
    p_tbl.set_defaults(handler=handle_export_table)

    p_docx = sub.add_parser(
        "docx",
        parents=[GLOBAL_PARENT_PARSER],
        help="Build academic Word DOCX from Markdown (neutral RI styles or --template DOCX).",
    )
    p_docx.add_argument("md", help="Input Markdown file.")
    p_docx.add_argument("out_docx", help="Output DOCX file.")
    p_docx.add_argument(
        "--template",
        default=None,
        help="Optional Word DOCX template path (e.g., official TÜBİTAK T07 template).",
    )
    p_docx.add_argument(
        "--style",
        choices=["tubitak", "apa"],
        default="tubitak",
        help="Citation formatting style for [[KAYNAKCA]]/[[REFERENCES]] ('tubitak' or 'apa').",
    )
    p_docx.add_argument(
        "--locale",
        choices=["tr", "en"],
        default=None,
        help="Document locale override ('tr' or 'en').",
    )
    p_docx.set_defaults(handler=handle_export_docx)

    p_pdf = sub.add_parser(
        "pdf",
        parents=[GLOBAL_PARENT_PARSER],
        help="Render DOCX to PDF via Word COM (Windows) or LibreOffice fallback.",
    )
    p_pdf.add_argument("docx", help="Input DOCX file.")
    p_pdf.add_argument("pdf", nargs="?", default=None, help="Optional output PDF path.")
    p_pdf.set_defaults(handler=handle_export_pdf)

    p_html = sub.add_parser(
        "report-html",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Export a single-file offline interactive HTML5 Evidence Dossier "
            "(strict CSP, zero CDN, PRISMA SVG, Synthesis Graph, Appraisal/GRADE, "
            "optional Meta-Analysis, 1-click Traceability Drawer, Provenance SHA-256)."
        ),
    )
    p_html.add_argument(
        "--out",
        default=None,
        metavar="PATH",
        help="Output HTML file path (default: outputs/evidence-dossier.html).",
    )
    p_html.add_argument(
        "--meta-input",
        default=None,
        metavar="FILE",
        help="Optional meta-analysis JSON/YAML studies input or precomputed result file.",
    )
    p_html.add_argument(
        "--locale",
        choices=["auto", "tr", "en"],
        default="auto",
        help="Dossier UI language: auto (workspace locale), tr, or en (default: auto).",
    )
    p_html.set_defaults(handler=handle_export_report_html)

    p_ai = sub.add_parser(
        "ai-disclosure",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export AI/ÜYZ usage disclosure statement from logs/provenance.jsonl.",
    )
    p_ai.add_argument(
        "--format",
        choices=["tubitak-uyz", "ieee", "elsevier", "generic", "raise-2025"],
        default="tubitak-uyz",
        help=(
            "AI disclosure statement format "
            "('tubitak-uyz', 'ieee', 'elsevier', 'generic', or 'raise-2025')."
        ),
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

    _load_extension_subcommands(EXPORT_EXTENSION_MODULES, sub, GLOBAL_PARENT_PARSER)
