"""CLI commands for academic discovery: ``ri discover search|snowball|import``."""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING, Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER

if TYPE_CHECKING:
    from research_intel.core.workspace import Workspace
    from research_intel.schemas.common import CliMessage, Locale


def _open_optional_workspace(
    explicit_ws: str | None,
    *,
    required: bool = False,
) -> tuple[Workspace | None, str | None, Locale | None, dict[str, str] | None, CliMessage | None]:
    from pydantic import ValidationError

    from research_intel.core.workspace import Workspace
    from research_intel.schemas.common import CliMessage

    ws: Workspace | None = None
    try:
        if explicit_ws is not None:
            ws = Workspace.open(explicit_ws)
        else:
            root = Workspace.find_root()
            if root is not None:
                ws = Workspace(root)
            elif required:
                raise FileNotFoundError("No workspace.json found at or above current directory.")
    except FileNotFoundError as exc:
        return (
            None,
            None,
            None,
            None,
            CliMessage(
                code="WORKSPACE_NOT_FOUND",
                message=str(exc),
                remediation="Run 'ri init' or pass '--workspace <dir>'.",
            ),
        )

    if ws is None:
        return None, None, None, None, None

    ws_id: str | None = None
    locale: Locale | None = None
    gates: dict[str, str] | None = None
    try:
        cfg = ws.load_config()
        ws_id = cfg.workspace_id
        locale = cfg.locale
    except (ValueError, ValidationError) as exc:
        if required or explicit_ws is not None:
            return (
                None,
                None,
                None,
                None,
                CliMessage(
                    code="WORKSPACE_SCHEMA_ERROR",
                    message=f"Invalid workspace.json: {exc}",
                    remediation="Run 'ri doctor' or repair workspace.json.",
                ),
            )
    except FileNotFoundError:
        pass
    try:
        gates = ws.load_state().capability_gates.as_status_dict()
    except (FileNotFoundError, ValueError):
        pass
    return ws, ws_id, locale, gates, None


def _parse_provider_list(raw_values: list[str] | None) -> list[str] | None:
    if not raw_values:
        return None
    out: list[str] = []
    for item in raw_values:
        for piece in item.split(","):
            cleaned = piece.strip()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out or None


def handle_discover_root(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.schemas.common import CliMessage, ExitCode

    return emit_result(
        "ri discover",
        ok=False,
        exit_code=ExitCode.USAGE_ERROR,
        as_json=bool(getattr(args, "json", False)),
        errors=[
            CliMessage(
                code="MISSING_SUBCOMMAND",
                message="Specify a discovery subcommand: search, snowball, or import.",
                remediation="Run 'ri discover search <query>' or 'ri discover --help'.",
            )
        ],
    )


def handle_discover_search(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.io_utils import load_structured_input
    from research_intel.discovery.orchestrator import search_literature
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    payload: dict[str, Any] = {}
    if getattr(args, "input", None) is not None or bool(getattr(args, "stdin", False)):
        try:
            loaded = load_structured_input(args.input, args.stdin)
        except (FileNotFoundError, ValueError) as exc:
            return emit_result(
                "ri discover search",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
            )
        if not isinstance(loaded, dict):
            return emit_result(
                "ri discover search",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="Structured discovery input must be a JSON/YAML object.",
                    )
                ],
            )
        payload = loaded

    query = args.query or payload.get("query")
    if not isinstance(query, str) or not query.strip():
        return emit_result(
            "ri discover search",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="MISSING_QUERY",
                    message=(
                        "Provide a search query argument or {'query': '...'} "
                        "via --input/--stdin."
                    ),
                )
            ],
        )

    save = bool(args.save or payload.get("save", False))
    ws, ws_id, locale, gates, ws_err = _open_optional_workspace(
        getattr(args, "workspace", None),
        required=save,
    )
    if ws_err is not None:
        return emit_result(
            "ri discover search",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[ws_err],
        )

    providers = _parse_provider_list(args.providers)
    if providers is None and isinstance(payload.get("providers"), list):
        providers = [str(p) for p in payload["providers"] if p]
    limit = int(args.limit if args.limit is not None else payload.get("limit", 20))

    res = search_literature(
        ws,
        query,
        providers=providers,
        limit=limit,
        save=save,
    )

    if not res.providers_succeeded and res.providers_queried:
        return emit_result(
            "ri discover search",
            ok=False,
            exit_code=ExitCode.TRANSIENT_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            warnings=res.warnings,
            errors=[
                CliMessage(
                    code="ALL_PROVIDERS_UNAVAILABLE",
                    message="All discovery providers failed or were unreachable.",
                )
            ],
            provenance_event_id=res.provenance_event_id,
            telemetry=res.telemetry,
            data={
                "query": res.query,
                "count": 0,
                "saved_count": 0,
                "candidates": [],
            },
        )

    return emit_result(
        "ri discover search",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        provenance_event_id=res.provenance_event_id,
        telemetry=res.telemetry,
        data={
            "query": res.query,
            "providers_queried": res.providers_queried,
            "providers_succeeded": res.providers_succeeded,
            "count": len(res.candidates),
            "saved_count": res.saved_count,
            "limit_truncated_count": res.limit_truncated_count,
            "candidates": [c.model_dump(mode="json", by_alias=True) for c in res.candidates],
        },
    )


def handle_discover_snowball(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.discovery.orchestrator import snowball
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    ws, ws_id, locale, gates, ws_err = _open_optional_workspace(
        getattr(args, "workspace", None),
        required=True,
    )
    if ws_err is not None or ws is None:
        return emit_result(
            "ri discover snowball",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                ws_err or CliMessage(code="WORKSPACE_NOT_FOUND", message="Workspace required.")
            ],
        )

    try:
        res = snowball(
            ws,
            args.source_id,
            direction=args.direction,
            limit=args.limit,
            save=bool(args.save),
        )
    except KeyError as exc:
        return emit_result(
            "ri discover snowball",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[CliMessage(code="SOURCE_NOT_FOUND", message=str(exc))],
        )

    return emit_result(
        "ri discover snowball",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        provenance_event_id=res.provenance_event_id,
        telemetry=res.telemetry,
        data={
            "seed_source_id": res.seed_source_id,
            "direction": res.direction,
            "cited_by_count": res.cited_by_count,
            "references_count": res.references_count,
            "count": len(res.candidates),
            "saved_count": res.saved_count,
            "limit_truncated_count": res.limit_truncated_count,
            "candidates": [c.model_dump(mode="json", by_alias=True) for c in res.candidates],
        },
    )


def handle_discover_import(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.security import redact_secrets
    from research_intel.discovery.orchestrator import import_metadata
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    ws, ws_id, locale, gates, ws_err = _open_optional_workspace(
        getattr(args, "workspace", None),
        required=True,
    )
    if ws_err is not None or ws is None:
        return emit_result(
            "ri discover import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                ws_err or CliMessage(code="WORKSPACE_NOT_FOUND", message="Workspace required.")
            ],
        )

    if not args.input and not args.stdin:
        return emit_result(
            "ri discover import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="MISSING_INPUT",
                    message="Specify --input <file> (BibTeX, RIS, or JSON) or --stdin.",
                )
            ],
        )

    raw_text: str | None = None
    input_path = args.input
    if args.stdin or (input_path == "-"):
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            raw_text = buf.read().decode("utf-8-sig")
        else:
            raw_text = sys.stdin.read().lstrip("\ufeff")
        input_path = None

    try:
        res = import_metadata(
            ws,
            input_path=input_path,
            raw_text=raw_text,
            fmt=args.format,
            attested_by=args.attested_by,
            attestation_reason=args.reason,
            notes=args.notes,
            save=True,
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri discover import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="IMPORT_FAILED", message=redact_secrets(str(exc)))],
        )

    return emit_result(
        "ri discover import",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        provenance_event_id=res.provenance_event_id,
        data={
            "format": res.detected_format,
            "imported_count": len(res.imported),
            "evidence_tier": "L3_METADATA_CITED",
            "span_verified": False,
            "sources": [r.model_dump(mode="json", by_alias=True) for r in res.imported],
        },
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri discover`` and its ``search``, ``snowball``, and ``import`` subcommands."""
    p_discover = subparsers.add_parser(
        "discover",
        parents=[GLOBAL_PARENT_PARSER],
        help="Zero-Key Day-1 academic search, citation snowballing, and local metadata import.",
    )
    p_discover.set_defaults(handler=handle_discover_root)
    sub = p_discover.add_subparsers(dest="discover_action", metavar="<search|snowball|import>")

    p_search = sub.add_parser(
        "search",
        parents=[GLOBAL_PARENT_PARSER],
        help="Search OpenAlex, Crossref, Europe PMC, and arXiv (Zero-Key Day-1 ready).",
    )
    p_search.add_argument("query", nargs="?", default=None, help="Search query text.")
    p_search.add_argument(
        "--providers",
        action="append",
        default=None,
        help="Comma-separated or repeated providers (openalex, crossref, europe_pmc, arxiv).",
    )
    p_search.add_argument("--limit", type=int, default=None, help="Maximum deduplicated results.")
    p_search.add_argument(
        "--save",
        action="store_true",
        help="Save discovered candidates into sources/catalog.json.",
    )
    p_search.add_argument("--input", default=None, help="UTF-8 JSON/YAML search spec file.")
    p_search.add_argument("--stdin", action="store_true", help="Read search spec JSON from stdin.")
    p_search.set_defaults(handler=handle_discover_search)

    p_snow = sub.add_parser(
        "snowball",
        parents=[GLOBAL_PARENT_PARSER],
        help="Expand citation graph (cited_by and/or references) from a catalog source.",
    )
    p_snow.add_argument("source_id", help="Seed source_id, citekey, or DOI in catalog.json.")
    p_snow.add_argument(
        "--direction",
        choices=["both", "cited_by", "references"],
        default="both",
        help="Snowball direction (default: both).",
    )
    p_snow.add_argument("--limit", type=int, default=25, help="Maximum candidate works.")
    p_snow.add_argument(
        "--save",
        action="store_true",
        help="Save snowballed candidates into sources/catalog.json.",
    )
    p_snow.set_defaults(handler=handle_discover_snowball)

    p_imp = sub.add_parser(
        "import",
        parents=[GLOBAL_PARENT_PARSER],
        help="Import local BibTeX, RIS, or JSON metadata as L3_METADATA_CITED (YÖK/book/paywall).",
    )
    p_imp.add_argument("--input", default=None, help="Path to .bib, .ris, or .json metadata file.")
    p_imp.add_argument("--stdin", action="store_true", help="Read metadata text from stdin.")
    p_imp.add_argument(
        "--format",
        choices=["auto", "bibtex", "ris", "json"],
        default="auto",
        help="Input metadata format (default: auto-detect).",
    )
    p_imp.add_argument(
        "--attested-by",
        default="researcher",
        help="Human attester role or identifier (default: researcher).",
    )
    p_imp.add_argument(
        "--reason",
        choices=[
            "paywalled_paper",
            "printed_book",
            "legal_or_technical_standard",
            "yok_thesis_awaiting_pdf",
            "institutional_report",
        ],
        default="paywalled_paper",
        help="Default UserAttestation reason (auto-specialized for books/theses/standards).",
    )
    p_imp.add_argument("--notes", default=None, help="Optional attestation note.")
    p_imp.set_defaults(handler=handle_discover_import)
