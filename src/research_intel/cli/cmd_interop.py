"""CLI commands for researcher tool interoperability: ``ri interop ...``."""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER

if TYPE_CHECKING:
    from research_intel.core.workspace import Workspace
    from research_intel.schemas.common import Locale

_DEFAULT_ZOTERO_BASE_URL = "http://localhost:23119/api/users/0/items"
_SUPPORTED_CSL_STYLES: tuple[str, ...] = ("apa", "ieee", "vancouver", "tubitak")
_SUPPORTED_OUTPUT_FORMATS: tuple[str, ...] = ("docx", "pdf", "html")


def _open_workspace_or_emit(
    args: argparse.Namespace,
    command: str,
) -> tuple[
    Workspace | None,
    str | None,
    Locale | None,
    dict[str, str] | None,
    int | None,
]:
    from pydantic import ValidationError

    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.workspace import Workspace
    from research_intel.schemas.common import CliMessage, ExitCode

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
        return None, None, None, None, code

    ws_id: str | None = None
    locale: Locale | None = None
    gates: dict[str, str] | None = None
    try:
        cfg = ws.load_config()
        ws_id = cfg.workspace_id
        locale = cfg.locale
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
        return None, None, None, None, code
    except FileNotFoundError:
        pass
    try:
        gates = ws.load_state().capability_gates.as_status_dict()
    except (FileNotFoundError, ValueError):
        pass
    return ws, ws_id, locale, gates, None


def handle_interop_root(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.schemas.common import CliMessage, ExitCode

    return emit_result(
        "ri interop",
        ok=False,
        exit_code=ExitCode.USAGE_ERROR,
        as_json=bool(getattr(args, "json", False)),
        errors=[
            CliMessage(
                code="MISSING_SUBCOMMAND",
                message=(
                    "Specify an interop subcommand: 'zotero-pull', 'zotero-push', "
                    "'bbt-import', 'obsidian-export', 'pandoc-bundle', or 'quarto-bundle'."
                ),
                remediation="Run 'ri interop --help' to view available subcommands.",
            )
        ],
    )


def handle_zotero_pull(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.security import redact_secrets
    from research_intel.interop.zotero import (
        DEFAULT_ZOTERO_BASE_URL,
        ZoteroSecurityError,
        pull_from_zotero,
    )
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri interop zotero-pull"
    as_json = bool(getattr(args, "json", False))
    ws, ws_id, locale, gates, err_code = _open_workspace_or_emit(args, cmd)
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    try:
        res = pull_from_zotero(
            ws,
            base_url=args.base_url,
            collection_key=args.collection,
            save=bool(args.save),
            attested_by=args.attested_by,
        )
    except ZoteroSecurityError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="SSRF_HOST_REJECTED",
                    message=redact_secrets(str(exc)),
                    remediation=(
                        "Use a local loopback Zotero endpoint such as "
                        f"'{DEFAULT_ZOTERO_BASE_URL}'."
                    ),
                )
            ],
        )
    except ValueError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[CliMessage(code="INVALID_ZOTERO_ARGS", message=redact_secrets(str(exc)))],
        )

    return emit_result(
        cmd,
        ok=res.ok,
        exit_code=res.exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        errors=res.errors,
        provenance_event_id=res.provenance_event_id,
        data={
            "endpoint": res.endpoint,
            "status_code": res.status_code,
            "count": len(res.records),
            "new_count": res.new_count,
            "saved_count": res.saved_count,
            "duplicates_skipped": res.duplicates_skipped,
            "skipped_items": res.skipped_items,
            "records": [r.model_dump(mode="json", by_alias=True) for r in res.records],
        },
    )


def handle_zotero_push(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.security import redact_secrets
    from research_intel.interop.zotero import (
        DEFAULT_ZOTERO_BASE_URL,
        ZoteroSecurityError,
        push_to_zotero,
    )
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri interop zotero-push"
    as_json = bool(getattr(args, "json", False))
    ws, ws_id, locale, gates, err_code = _open_workspace_or_emit(args, cmd)
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    try:
        res = push_to_zotero(
            ws,
            base_url=args.base_url,
            confirm_write=bool(args.confirm_write),
            include_blocked=bool(args.include_blocked),
        )
    except ZoteroSecurityError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="SSRF_HOST_REJECTED",
                    message=redact_secrets(str(exc)),
                    remediation=(
                        "Use a local loopback Zotero endpoint such as "
                        f"'{DEFAULT_ZOTERO_BASE_URL}'."
                    ),
                )
            ],
        )

    return emit_result(
        cmd,
        ok=res.ok,
        exit_code=res.exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        errors=res.errors,
        provenance_event_id=res.provenance_event_id,
        data={
            "endpoint": res.endpoint,
            "status_code": res.status_code,
            "pushed_count": res.pushed_count,
            "skipped_blocked_count": res.skipped_blocked_count,
            "failed_count": res.failed_count,
            "pushed_source_ids": res.pushed_source_ids,
        },
    )


def handle_bbt_import(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.io_utils import read_stdin_text, write_text_utf8
    from research_intel.core.security import redact_secrets
    from research_intel.interop.zotero import import_better_bibtex_csl
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri interop bbt-import"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, ws_id, locale, gates, err_code = _open_workspace_or_emit(args, cmd)
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    stdin_flag = bool(getattr(args, "stdin", False))
    raw_input = getattr(args, "input", None)
    use_stdin = stdin_flag or (raw_input is not None and str(raw_input) == "-")

    if raw_input is not None and stdin_flag and str(raw_input) != "-":
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="CONFLICTING_INPUT",
                    message="Specify either --input <file.json> or --stdin, not both.",
                )
            ],
        )

    if not raw_input and not use_stdin:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="MISSING_INPUT",
                    message=(
                        "Specify --input <file.json> or --stdin "
                        "(Better BibTeX CSL-JSON export)."
                    ),
                )
            ],
        )

    if use_stdin:
        try:
            stdin_text = read_stdin_text()
        except ValueError as exc:
            return emit_result(
                cmd,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=locale,
                capability_gates=gates,
                errors=[CliMessage(code="INVALID_CSL_JSON", message=redact_secrets(str(exc)))],
            )
        if not stdin_text.strip():
            return emit_result(
                cmd,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=locale,
                capability_gates=gates,
                errors=[
                    CliMessage(
                        code="INVALID_CSL_JSON",
                        message="Better BibTeX CSL-JSON stdin payload is empty.",
                    )
                ],
            )
        tmp_parent = ws.research_dir / "tmp"
        tmp_parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=tmp_parent, prefix="bbt-stdin-") as tmp_dir:
            staged = Path(tmp_dir) / "stdin-bbt.json"
            write_text_utf8(staged, stdin_text)
            res = import_better_bibtex_csl(
                ws,
                staged,
                save=bool(args.save),
                attested_by=args.attested_by,
            )
        reported_input_path = "stdin"
    else:
        if raw_input is None:
            raise RuntimeError("Input file path is required when not reading from stdin.")
        res = import_better_bibtex_csl(
            ws,
            str(raw_input),
            save=bool(args.save),
            attested_by=args.attested_by,
        )
        reported_input_path = res.input_path

    return emit_result(
        cmd,
        ok=res.ok,
        exit_code=res.exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        errors=res.errors,
        provenance_event_id=res.provenance_event_id,
        quiet=quiet,
        data={
            "input_path": reported_input_path,
            "count": len(res.records),
            "new_count": res.new_count,
            "saved_count": res.saved_count,
            "duplicates_skipped": res.duplicates_skipped,
            "skipped_items": res.skipped_items,
            "records": [r.model_dump(mode="json", by_alias=True) for r in res.records],
        },
    )


def handle_obsidian_export(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.security import redact_secrets
    from research_intel.interop.obsidian import export_obsidian_vault
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri interop obsidian-export"
    as_json = bool(getattr(args, "json", False))
    ws, ws_id, locale, gates, err_code = _open_workspace_or_emit(args, cmd)
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    if not args.out:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="MISSING_OUTPUT_DIR",
                    message="Specify --out <dir> for Obsidian vault export.",
                )
            ],
        )

    try:
        res = export_obsidian_vault(ws, args.out)
    except PermissionError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="PERMISSION_ERROR",
                    message=redact_secrets(f"Cannot write Obsidian vault: {exc}"),
                    remediation=(
                        "Close any program locking target files "
                        "(e.g. Obsidian/Explorer) and retry."
                    ),
                )
            ],
        )
    except ValueError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[CliMessage(code="OBSIDIAN_EXPORT_ERROR", message=redact_secrets(str(exc)))],
        )
    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        provenance_event_id=res.provenance_event_id,
        data={
            "out_dir": str(res.out_dir),
            "sources_exported": res.sources_exported,
            "evidence_exported": res.evidence_exported,
            "claims_exported": res.claims_exported,
            "synthesis_exported": res.synthesis_exported,
            "flagged_warnings_count": res.flagged_warnings_count,
            "files_written_count": len(res.files_written),
            "files_written": res.files_written,
            "canvas_path": res.canvas_path,
            "base_path": res.base_path,
        },
    )


def handle_pandoc_bundle(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.security import redact_secrets
    from research_intel.interop.pandoc import export_pandoc_bundle, run_pandoc_if_available
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri interop pandoc-bundle"
    as_json = bool(getattr(args, "json", False))
    ws, ws_id, locale, gates, err_code = _open_workspace_or_emit(args, cmd)
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    if not args.out:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="MISSING_OUTPUT_DIR",
                    message="Specify --out <dir> for the Pandoc --citeproc bundle.",
                )
            ],
        )

    try:
        bundle = export_pandoc_bundle(
            ws,
            args.md,
            args.out,
            csl_style=args.style,
            output_format=args.format,
            csl_file=args.csl,
        )
    except PermissionError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="PERMISSION_ERROR",
                    message=redact_secrets(f"Cannot write Pandoc bundle: {exc}"),
                    remediation="Close any program locking target files and retry.",
                )
            ],
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[CliMessage(code="PANDOC_BUNDLE_ERROR", message=redact_secrets(str(exc)))],
        )

    exec_res = run_pandoc_if_available(bundle, execute=bool(args.execute))
    all_warnings = [*bundle.warnings, *exec_res.warnings]
    all_errors = list(exec_res.errors)
    ok = exec_res.ok
    exit_code = ExitCode.OK if ok else ExitCode.ERROR

    data: dict[str, Any] = {
        "out_dir": str(bundle.out_dir),
        "source_markdown": str(bundle.source_markdown),
        "normalized_markdown": str(bundle.normalized_markdown),
        "bibliography_path": str(bundle.bibliography_path),
        "manifest_path": str(bundle.manifest_path),
        "output_path": str(bundle.output_path),
        "csl_style": bundle.csl_style,
        "output_format": bundle.output_format,
        "bibliography_entries_count": bundle.bibliography_entries_count,
        "excluded_blocked_count": bundle.excluded_blocked_count,
        "normalized_citations_count": bundle.normalized_citations_count,
        "cited_citekeys": bundle.cited_citekeys,
        "blocked_citekeys": bundle.blocked_citekeys,
        "unknown_citekeys": bundle.unknown_citekeys,
        "command": bundle.command,
        "command_str": bundle.command_str,
        "executed": exec_res.executed,
        "pandoc_available": exec_res.available,
        "pandoc_returncode": exec_res.returncode,
        "rendered_output_path": str(exec_res.output_path) if exec_res.output_path else None,
    }

    return emit_result(
        cmd,
        ok=ok,
        exit_code=exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=all_warnings,
        errors=all_errors,
        provenance_event_id=bundle.provenance_event_id,
        data=data,
    )


def handle_quarto_bundle(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.security import redact_secrets
    from research_intel.interop.quarto import export_quarto_bundle
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri interop quarto-bundle"
    as_json = bool(getattr(args, "json", False))
    ws, ws_id, locale, gates, err_code = _open_workspace_or_emit(args, cmd)
    if ws is None:
        return err_code or int(ExitCode.USAGE_ERROR)

    try:
        bundle = export_quarto_bundle(
            ws,
            out_dir=args.out,
            title=args.title,
            csl_style=args.style,
            include_blocked=bool(args.include_blocked),
        )
    except PermissionError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="PERMISSION_ERROR",
                    message=redact_secrets(f"Cannot write Quarto bundle: {exc}"),
                    remediation="Close any program locking target files and retry.",
                )
            ],
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[CliMessage(code="QUARTO_BUNDLE_ERROR", message=redact_secrets(str(exc)))],
        )

    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=bundle.warnings,
        provenance_event_id=bundle.provenance_event_id,
        data={
            "out_dir": str(bundle.out_dir),
            "quarto_yml_path": str(bundle.quarto_yml_path),
            "index_qmd_path": str(bundle.index_qmd_path),
            "bibliography_path": str(bundle.bibliography_path),
            "figures_dir": str(bundle.figures_dir),
            "figures_copied": bundle.figures_copied,
            "title": bundle.title,
            "locale": bundle.locale,
            "csl_style": bundle.csl_style,
            "bibliography_entries_count": bundle.bibliography_entries_count,
            "excluded_blocked_count": bundle.excluded_blocked_count,
            "claims_count": bundle.claims_count,
            "evidence_count": bundle.evidence_count,
            "manifest_sha256": bundle.manifest_sha256,
        },
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri interop ...`` commands."""
    p_interop = subparsers.add_parser(
        "interop",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Researcher tool interoperability: Zotero Local API, Better BibTeX, "
            "Obsidian vault (with JSON Canvas & Bases), Pandoc --citeproc, and Quarto manuscripts."
        ),
    )
    p_interop.set_defaults(handler=handle_interop_root)
    sub = p_interop.add_subparsers(
        dest="interop_action",
        metavar="<zotero-pull|zotero-push|bbt-import|obsidian-export|pandoc-bundle|quarto-bundle>",
    )

    p_pull = sub.add_parser(
        "zotero-pull",
        parents=[GLOBAL_PARENT_PARSER],
        help="Pull items from Zotero 7-9+ localhost read-only API into honest SourceRecords.",
    )
    p_pull.add_argument(
        "--base-url",
        default=_DEFAULT_ZOTERO_BASE_URL,
        metavar="URL",
        help=f"Loopback Zotero local API URL (default: {_DEFAULT_ZOTERO_BASE_URL}).",
    )
    p_pull.add_argument(
        "--collection",
        default=None,
        metavar="KEY",
        help="Optional Zotero collection key to pull.",
    )
    p_pull.add_argument(
        "--save",
        action="store_true",
        help="Persist deduplicated items into sources/catalog.json.",
    )
    p_pull.add_argument(
        "--attested-by",
        default="researcher",
        help="Human attester label for metadata-only L3 items (default: researcher).",
    )
    p_pull.set_defaults(handler=handle_zotero_pull)

    p_push = sub.add_parser(
        "zotero-push",
        parents=[GLOBAL_PARENT_PARSER],
        help="Push verified catalog sources to Zotero 10+ local write API (fail-closed).",
    )
    p_push.add_argument(
        "--base-url",
        default=_DEFAULT_ZOTERO_BASE_URL,
        metavar="URL",
        help=f"Loopback Zotero local API URL (default: {_DEFAULT_ZOTERO_BASE_URL}).",
    )
    p_push.add_argument(
        "--confirm-write",
        action="store_true",
        help="Explicitly authorize writing to the local Zotero library (required).",
    )
    p_push.add_argument(
        "--include-blocked",
        action="store_true",
        help="Include blocked/unverified sources when pushing (default: skip blocked).",
    )
    p_push.set_defaults(handler=handle_zotero_push)

    p_bbt = sub.add_parser(
        "bbt-import",
        parents=[GLOBAL_PARENT_PARSER],
        help="Import Better BibTeX pull-exported CSL-JSON file offline (or via --stdin).",
    )
    p_bbt.add_argument(
        "--input",
        default=None,
        metavar="FILE",
        help="Path to Better BibTeX CSL-JSON file (.json), or '-' to read from stdin.",
    )
    p_bbt.add_argument(
        "--stdin",
        action="store_true",
        help="Read Better BibTeX CSL-JSON payload from UTF-8 stdin (PowerShell 5.1 safe).",
    )
    p_bbt.add_argument(
        "--save",
        action="store_true",
        help="Persist deduplicated items into sources/catalog.json.",
    )
    p_bbt.add_argument(
        "--attested-by",
        default="researcher",
        help="Human attester label for metadata-only L3 items (default: researcher).",
    )
    p_bbt.set_defaults(handler=handle_bbt_import)

    p_obs = sub.add_parser(
        "obsidian-export",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Export catalog, evidence, claims, synthesis, Synthesis-Graph.canvas, "
            "and Dashboard.base into an Obsidian Markdown vault."
        ),
    )
    p_obs.add_argument(
        "--out",
        default=None,
        metavar="DIR",
        help="Target Obsidian vault output directory.",
    )
    p_obs.set_defaults(handler=handle_obsidian_export)

    p_pandoc = sub.add_parser(
        "pandoc-bundle",
        parents=[GLOBAL_PARENT_PARSER],
        help="Export reproducible Pandoc --citeproc bundle and optionally render.",
    )
    p_pandoc.add_argument("md", help="Input Markdown document path.")
    p_pandoc.add_argument(
        "--out",
        default=None,
        metavar="DIR",
        help="Output bundle directory.",
    )
    p_pandoc.add_argument(
        "--style",
        choices=list(_SUPPORTED_CSL_STYLES),
        default="apa",
        help="CSL citation style identifier (default: apa).",
    )
    p_pandoc.add_argument(
        "--format",
        choices=list(_SUPPORTED_OUTPUT_FORMATS),
        default="docx",
        help="Target Pandoc output format (default: docx).",
    )
    p_pandoc.add_argument(
        "--csl",
        default=None,
        metavar="FILE",
        help="Optional explicit local .csl style file path.",
    )
    p_pandoc.add_argument(
        "--execute",
        action="store_true",
        help="Execute pandoc if installed in PATH (gracefully degrades if absent).",
    )
    p_pandoc.set_defaults(handler=handle_pandoc_bundle)

    p_quarto = sub.add_parser(
        "quarto-bundle",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Export a reproducible Quarto manuscript bundle "
            "(_quarto.yml, index.qmd, CSL-JSON, figures/)."
        ),
    )
    p_quarto.add_argument(
        "--out",
        default=None,
        metavar="DIR",
        help="Target Quarto bundle directory (default: outputs/quarto-manuscript).",
    )
    p_quarto.add_argument(
        "--title",
        default=None,
        help="Optional manuscript title override (default: workspace.json title).",
    )
    p_quarto.add_argument(
        "--style",
        choices=list(_SUPPORTED_CSL_STYLES),
        default="apa",
        help="CSL citation style metadata (default: apa).",
    )
    p_quarto.add_argument(
        "--include-blocked",
        action="store_true",
        help="Include blocked sources in references.csl.json (default: skip blocked).",
    )
    p_quarto.set_defaults(handler=handle_quarto_bundle)
