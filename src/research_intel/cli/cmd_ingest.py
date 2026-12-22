"""CLI commands for document ingestion: ``ri ingest pdf|jats|draft``."""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result
from research_intel.core.io_utils import atomic_replace, workspace_file_lock, write_json
from research_intel.core.provenance import record_event
from research_intel.core.security import is_windows_reserved_name, resolve_safe_path
from research_intel.core.workspace import Workspace
from research_intel.schemas.catalog import SourceRecord
from research_intel.schemas.common import (
    CliMessage,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
)

_PROMOTABLE_TIERS: frozenset[EvidenceTier] = frozenset(
    {EvidenceTier.L2_ABSTRACT_ONLY, EvidenceTier.L3_METADATA_CITED}
)
_PROMOTABLE_VERIFICATION_STATUSES: frozenset[VerificationStatus] = frozenset(
    {
        VerificationStatus.VERIFIED,
        VerificationStatus.PARTIAL,
        VerificationStatus.MANUAL_HITL_VERIFIED,
    }
)


def _promote_verified_source_to_l1(rec: SourceRecord, *, has_text: bool) -> bool:
    """Promote an already-verified, non-retracted L2/L3 source to L1 upon full-text ingest.

    Fail-closed: ``UNVERIFIED_BLOCKED``, ``RETRACTED_BLOCKED``, and retracted records are
    never promoted.
    """
    if not has_text:
        return False
    if rec.evidence_tier in {EvidenceTier.RETRACTED_BLOCKED, EvidenceTier.UNVERIFIED_BLOCKED}:
        return False
    if rec.lifecycle_status in {"blocked_retracted", "blocked_unverified"}:
        return False
    if rec.verification.retraction_status == "retracted":
        return False
    if rec.verification.status not in _PROMOTABLE_VERIFICATION_STATUSES:
        return False
    if rec.evidence_tier not in _PROMOTABLE_TIERS:
        if rec.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN and rec.lifecycle_status not in {
            "synthesized",
            "cited",
        }:
            rec.lifecycle_status = "full_text_parsed"
        return False
    rec.evidence_tier = EvidenceTier.L1_FULLTEXT_SPAN
    if rec.lifecycle_status not in {"synthesized", "cited"}:
        rec.lifecycle_status = "full_text_parsed"
    return True


def _try_open_workspace(explicit: str | None) -> tuple[Workspace | None, str | None]:
    if explicit is not None:
        try:
            return Workspace.open(explicit), None
        except FileNotFoundError as exc:
            return None, str(exc)
    root = Workspace.find_root()
    return (Workspace(root), None) if root is not None else (None, None)


def _confine_source_file(
    ws: Workspace,
    src_path: Path,
    *,
    subdir: Path,
    default_ext: str,
    source_id: str | None = None,
) -> str:
    """Return workspace-relative POSIX path, copying external files safely into ``subdir``."""
    resolved = src_path.resolve()
    try:
        rel_posix = resolved.relative_to(ws.root).as_posix()
        ws.safe_path(rel_posix)
        return rel_posix
    except ValueError:
        subdir.mkdir(parents=True, exist_ok=True)
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", resolved.stem).strip("._ ")
        if not stem or is_windows_reserved_name(stem):
            stem = "document"
        if source_id:
            sid_clean = re.sub(r"[^A-Za-z0-9._-]+", "_", source_id).strip("._ ")
            if sid_clean and not stem.lower().startswith(sid_clean.lower()):
                stem = f"{sid_clean}-{stem}"
        ext = resolved.suffix.lower() or default_ext
        dest_name = f"{stem[:96]}{ext}"
        dest_path = resolve_safe_path(subdir, dest_name)
        tmp_dest = dest_path.with_suffix(f"{ext}.tmp")
        try:
            shutil.copy2(resolved, tmp_dest)
            atomic_replace(tmp_dest, dest_path)
        except BaseException:
            tmp_dest.unlink(missing_ok=True)
            raise
        return dest_path.relative_to(ws.root).as_posix()


def _load_ws_config_safe(
    ws: Workspace, command: str, as_json: bool
) -> tuple[Any | None, int | None]:
    try:
        return ws.load_config(), None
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
                    remediation="Run 'ri doctor' or repair workspace.json schema fields.",
                )
            ],
        )
        return None, code


def _missing_subcommand(args: argparse.Namespace) -> int:
    return emit_result(
        "ri ingest",
        ok=False,
        exit_code=ExitCode.USAGE_ERROR,
        as_json=bool(getattr(args, "json", False)),
        errors=[
            CliMessage(
                code="MISSING_SUBCOMMAND",
                message="Specify an ingest subcommand: 'pdf', 'jats', or 'draft'.",
            )
        ],
    )


def handle_ingest_pdf(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, ws_err = _try_open_workspace(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            "ri ingest pdf",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_NOT_FOUND", message=ws_err)],
        )

    from research_intel.ingest.pdf_light import parse_pdf

    src_path = Path(args.file)
    try:
        doc = parse_pdf(src_path, source_id=args.source_id)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        return emit_result(
            "ri ingest pdf",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="INGEST_PDF_ERROR", message=str(exc))],
        )
    except PermissionError as exc:
        return emit_result(
            "ri ingest pdf",
            ok=False,
            exit_code=ExitCode.ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="PERMISSION_ERROR",
                    message=f"File access denied: {exc}",
                    remediation=(
                        "Close any application (e.g. Adobe/Excel/Word) "
                        "locking the file and retry."
                    ),
                )
            ],
        )

    out_written: str | None = None
    if args.out:
        out_path = Path(args.out).resolve()
        write_json(out_path, doc)
        out_written = str(out_path)

    warnings: list[CliMessage] = []
    if doc.low_text_density_warning:
        warnings.append(
            CliMessage(
                code="LOW_TEXT_DENSITY",
                message=(
                    doc.warnings[0]
                    if doc.warnings
                    else "Low text density detected; PDF may be scanned."
                ),
                source_id=args.source_id,
            )
        )

    ws_id: str | None = None
    locale = None
    prov_id: str | None = None
    catalog_updated = False
    tier_promoted = False

    if ws is not None:
        cfg, cfg_err = _load_ws_config_safe(ws, "ri ingest pdf", as_json)
        if cfg is None:
            return cfg_err or int(ExitCode.USAGE_ERROR)
        ws_id = cfg.workspace_id
        locale = cfg.locale
        if args.source_id and not bool(getattr(args, "no_catalog_update", False)):
            try:
                with workspace_file_lock(ws.catalog_path):
                    catalog = ws.load_catalog()
                    rec = catalog.get_by_id(args.source_id)
                    if rec is not None:
                        rec.files.local_pdf_path = _confine_source_file(
                            ws,
                            src_path,
                            subdir=ws.pdfs_dir,
                            default_ext=".pdf",
                            source_id=args.source_id,
                        )
                        rec.files.pdf_sha256 = doc.doc_sha256
                        if rec.files.ingest_method in {"metadata_only", "abstract_only"}:
                            rec.files.ingest_method = "manual_hitl_upload"
                        tier_promoted = _promote_verified_source_to_l1(
                            rec, has_text=bool(doc.full_text.strip())
                        )
                        catalog.upsert(rec)
                        ws.save_catalog(catalog)
                        catalog_updated = True
            except (ValidationError, ValueError) as exc:
                return emit_result(
                    "ri ingest pdf",
                    ok=False,
                    exit_code=ExitCode.USAGE_ERROR,
                    as_json=as_json,
                    workspace_id=ws_id,
                    locale=locale,
                    errors=[
                        CliMessage(
                            code="CATALOG_SCHEMA_ERROR",
                            message=f"Invalid sources/catalog.json: {exc}",
                            source_id=args.source_id,
                            remediation="Run 'ri doctor' or repair sources/catalog.json schema.",
                        )
                    ],
                )
            except TimeoutError as exc:
                return emit_result(
                    "ri ingest pdf",
                    ok=False,
                    exit_code=ExitCode.ERROR,
                    as_json=as_json,
                    workspace_id=ws_id,
                    locale=locale,
                    errors=[
                        CliMessage(
                            code="FILE_LOCK_TIMEOUT",
                            message=str(exc),
                            source_id=args.source_id,
                            remediation=(
                                "Retry or pass --no-catalog-update for parallel read-only workers."
                            ),
                        )
                    ],
                )
        prov = record_event(
            ws,
            activity_type="document_parse",
            tool_name="ri ingest pdf",
            used_entity_ids=[args.source_id] if args.source_id else [],
            generated_entity_ids=[doc.doc_id],
            input_sha256=doc.doc_sha256,
            summary_note=(
                f"Parsed PDF ({doc.page_count} pages, backend={doc.parser_backend}, "
                f"low_density={doc.low_text_density_warning})."
            ),
        )
        prov_id = prov.prov_id

    data: dict[str, Any] = {
        "doc_id": doc.doc_id,
        "source_id": doc.source_id,
        "doc_sha256": doc.doc_sha256,
        "parser_backend": doc.parser_backend,
        "page_count": doc.page_count,
        "section_count": len(doc.sections),
        "table_count": len(doc.tables),
        "char_count": len(doc.full_text),
        "low_text_density_warning": doc.low_text_density_warning,
        "catalog_updated": catalog_updated,
        "tier_promoted_to_l1": tier_promoted,
        "output_path": out_written,
    }
    return emit_result(
        "ri ingest pdf",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        provenance_event_id=prov_id,
        warnings=warnings,
        data=data,
    )


def handle_ingest_jats(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, ws_err = _try_open_workspace(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            "ri ingest jats",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_NOT_FOUND", message=ws_err)],
        )

    from research_intel.ingest.jats import parse_jats_file

    src_path = Path(args.file)
    try:
        doc = parse_jats_file(src_path, source_id=args.source_id)
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri ingest jats",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="INGEST_JATS_ERROR", message=str(exc))],
        )
    except PermissionError as exc:
        return emit_result(
            "ri ingest jats",
            ok=False,
            exit_code=ExitCode.ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="PERMISSION_ERROR",
                    message=f"File access denied: {exc}",
                    remediation="Close any application locking the file and retry.",
                )
            ],
        )

    out_written: str | None = None
    if args.out:
        out_path = Path(args.out).resolve()
        write_json(out_path, doc)
        out_written = str(out_path)

    ws_id: str | None = None
    locale = None
    prov_id: str | None = None
    catalog_updated = False
    tier_promoted = False

    if ws is not None:
        cfg, cfg_err = _load_ws_config_safe(ws, "ri ingest jats", as_json)
        if cfg is None:
            return cfg_err or int(ExitCode.USAGE_ERROR)
        ws_id = cfg.workspace_id
        locale = cfg.locale
        if args.source_id and not bool(getattr(args, "no_catalog_update", False)):
            try:
                with workspace_file_lock(ws.catalog_path):
                    catalog = ws.load_catalog()
                    rec = catalog.get_by_id(args.source_id)
                    if rec is not None:
                        rec.files.jats_xml_path = _confine_source_file(
                            ws,
                            src_path,
                            subdir=ws.sources_dir / "jats",
                            default_ext=".xml",
                            source_id=args.source_id,
                        )
                        rec.files.jats_sha256 = doc.doc_sha256
                        rec.files.ingest_method = "jats_xml"
                        tier_promoted = _promote_verified_source_to_l1(
                            rec, has_text=bool(doc.full_text.strip())
                        )
                        catalog.upsert(rec)
                        ws.save_catalog(catalog)
                        catalog_updated = True
            except (ValidationError, ValueError) as exc:
                return emit_result(
                    "ri ingest jats",
                    ok=False,
                    exit_code=ExitCode.USAGE_ERROR,
                    as_json=as_json,
                    workspace_id=ws_id,
                    locale=locale,
                    errors=[
                        CliMessage(
                            code="CATALOG_SCHEMA_ERROR",
                            message=f"Invalid sources/catalog.json: {exc}",
                            source_id=args.source_id,
                            remediation="Run 'ri doctor' or repair sources/catalog.json schema.",
                        )
                    ],
                )
            except TimeoutError as exc:
                return emit_result(
                    "ri ingest jats",
                    ok=False,
                    exit_code=ExitCode.ERROR,
                    as_json=as_json,
                    workspace_id=ws_id,
                    locale=locale,
                    errors=[
                        CliMessage(
                            code="FILE_LOCK_TIMEOUT",
                            message=str(exc),
                            source_id=args.source_id,
                            remediation=(
                                "Retry or pass --no-catalog-update for parallel read-only workers."
                            ),
                        )
                    ],
                )
        prov = record_event(
            ws,
            activity_type="document_parse",
            tool_name="ri ingest jats",
            used_entity_ids=[args.source_id] if args.source_id else [],
            generated_entity_ids=[doc.doc_id],
            input_sha256=doc.doc_sha256,
            summary_note=(
                f"Parsed JATS XML ({len(doc.sections)} sections, {len(doc.tables)} tables)."
            ),
        )
        prov_id = prov.prov_id

    return emit_result(
        "ri ingest jats",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        provenance_event_id=prov_id,
        data={
            "doc_id": doc.doc_id,
            "source_id": doc.source_id,
            "doc_sha256": doc.doc_sha256,
            "parser_backend": doc.parser_backend,
            "title": doc.title,
            "page_count": doc.page_count,
            "section_count": len(doc.sections),
            "sections": [
                {"title": s.title, "level": s.level, "xpath": s.xpath}
                for s in doc.sections
            ],
            "table_count": len(doc.tables),
            "char_count": len(doc.full_text),
            "low_text_density_warning": doc.low_text_density_warning,
            "catalog_updated": catalog_updated,
            "tier_promoted_to_l1": tier_promoted,
            "output_path": out_written,
        },
    )


def handle_ingest_draft(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    ws, ws_err = _try_open_workspace(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            "ri ingest draft",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_NOT_FOUND", message=ws_err)],
        )

    from research_intel.ingest.draft import import_draft, summarize_draft

    try:
        result = import_draft(args.file, out_path=args.out, force=bool(args.force))
    except (FileNotFoundError, FileExistsError, ValueError) as exc:
        return emit_result(
            "ri ingest draft",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="INGEST_DRAFT_ERROR", message=str(exc))],
        )
    except PermissionError as exc:
        return emit_result(
            "ri ingest draft",
            ok=False,
            exit_code=ExitCode.ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="PERMISSION_ERROR",
                    message=f"File access denied: {exc}",
                    remediation=(
                        "Close any application (e.g. Microsoft Word) "
                        "locking the file and retry."
                    ),
                )
            ],
        )

    ws_id: str | None = None
    locale = None
    prov_id: str | None = None
    if ws is not None:
        cfg, cfg_err = _load_ws_config_safe(ws, "ri ingest draft", as_json)
        if cfg is None:
            return cfg_err or int(ExitCode.USAGE_ERROR)
        ws_id = cfg.workspace_id
        locale = cfg.locale
        prov = record_event(
            ws,
            activity_type="document_parse",
            tool_name="ri ingest draft",
            input_sha256=result.source_sha256,
            summary_note=(
                f"Imported {result.source_format} draft "
                f"({result.word_count} words, {len(result.headings)} headings)."
            ),
        )
        prov_id = prov.prov_id

    data = summarize_draft(result)
    if args.out is None:
        data["markdown"] = result.markdown

    return emit_result(
        "ri ingest draft",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        provenance_event_id=prov_id,
        warnings=[
            CliMessage(code="DRAFT_IMPORT_WARNING", message=w) for w in result.warnings
        ],
        data=data,
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri ingest pdf|jats|draft`` commands."""
    p_ingest = subparsers.add_parser(
        "ingest",
        parents=[GLOBAL_PARENT_PARSER],
        help="Parse PDF, JATS XML, or existing drafts into canonical structures.",
    )
    p_ingest.set_defaults(handler=_missing_subcommand)
    sub = p_ingest.add_subparsers(dest="ingest_action", metavar="<pdf|jats|draft>")

    p_pdf = sub.add_parser(
        "pdf",
        parents=[GLOBAL_PARENT_PARSER],
        help="Parse a local PDF using MIT/Apache-clean pypdfium2 + pdfplumber.",
    )
    p_pdf.add_argument("file", help="Path to local PDF file.")
    p_pdf.add_argument("--source-id", default=None, help="Catalog source_id to associate.")
    p_pdf.add_argument("--out", default=None, help="Write CanonicalDocument JSON to this path.")
    p_pdf.add_argument(
        "--no-catalog-update",
        action="store_true",
        help="Skip mutating sources/catalog.json (safe for parallel read-only workers).",
    )
    p_pdf.set_defaults(handler=handle_ingest_pdf)

    p_jats = sub.add_parser(
        "jats",
        parents=[GLOBAL_PARENT_PARSER],
        help="Parse Europe PMC / PMC JATS XML with section XPath anchors.",
    )
    p_jats.add_argument("file", help="Path to local JATS XML file.")
    p_jats.add_argument("--source-id", default=None, help="Catalog source_id to associate.")
    p_jats.add_argument("--out", default=None, help="Write CanonicalDocument JSON to this path.")
    p_jats.add_argument(
        "--no-catalog-update",
        action="store_true",
        help="Skip mutating sources/catalog.json (safe for parallel read-only workers).",
    )
    p_jats.set_defaults(handler=handle_ingest_jats)

    p_draft = sub.add_parser(
        "draft",
        parents=[GLOBAL_PARENT_PARSER],
        help="Import an existing DOCX, PDF, or Markdown draft into clean Markdown.",
    )
    p_draft.add_argument("file", help="Path to draft (.docx, .pdf, .md, .txt).")
    p_draft.add_argument("--out", default=None, help="Destination Markdown file path.")
    p_draft.add_argument("--force", action="store_true", help="Overwrite existing output file.")
    p_draft.set_defaults(handler=handle_ingest_draft)
