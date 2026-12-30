"""CLI commands for Layer A verification: ``ri verify source|catalog|retractions``."""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING, Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER

if TYPE_CHECKING:
    from research_intel.core.workspace import Workspace
    from research_intel.schemas.common import CliMessage, Locale

_DEFAULT_RETRACTION_WATCH_CSV_URL = (
    "https://gitlab.com/crossref/retraction-watch-data/-/raw/main/retraction_watch.csv"
)


def _open_workspace(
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
    except (ValidationError, ValueError) as exc:
        return (
            None,
            None,
            None,
            None,
            CliMessage(
                code="WORKSPACE_SCHEMA_ERROR",
                message=f"Invalid workspace.json at {ws.config_path}: {exc}",
                remediation=(
                    "Inspect workspace.json for invalid JSON/fields or run 'ri doctor --fix'."
                ),
            ),
        )
    except FileNotFoundError:
        pass
    try:
        gates = ws.load_state().capability_gates.as_status_dict()
    except (FileNotFoundError, ValueError):
        pass
    return ws, ws_id, locale, gates, None


def handle_verify_root(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.schemas.common import CliMessage, ExitCode

    return emit_result(
        "ri verify",
        ok=False,
        exit_code=ExitCode.USAGE_ERROR,
        as_json=bool(getattr(args, "json", False)),
        errors=[
            CliMessage(
                code="MISSING_SUBCOMMAND",
                message="Specify a verification subcommand: source, catalog, or retractions.",
                remediation="Run 'ri verify source --doi <DOI>' or 'ri verify --help'.",
            )
        ],
    )


def handle_verify_source(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.io_utils import load_structured_input
    from research_intel.schemas.common import CliMessage, ExitCode
    from research_intel.verify.service import verify_source

    as_json = bool(getattr(args, "json", False))
    payload: dict[str, Any] = {}
    if getattr(args, "input", None) is not None or bool(getattr(args, "stdin", False)):
        try:
            loaded = load_structured_input(args.input, args.stdin)
        except (FileNotFoundError, ValueError) as exc:
            return emit_result(
                "ri verify source",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
            )
        if not isinstance(loaded, dict):
            return emit_result(
                "ri verify source",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="Structured verify input must be a JSON/YAML object.",
                    )
                ],
            )
        payload = loaded

    doi = args.doi or payload.get("doi")
    title = args.title or payload.get("title")
    year = args.year if args.year is not None else payload.get("year")
    author = args.author or payload.get("author")
    arxiv_id = args.arxiv_id or payload.get("arxiv_id")
    save_id = args.save or payload.get("save") or payload.get("save_id")
    allow_retracted = bool(
        args.allow_retracted_as_subject or payload.get("allow_retracted_as_subject", False)
    )

    if not doi and not title and not arxiv_id:
        return emit_result(
            "ri verify source",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="MISSING_QUERY",
                    message=(
                        "Provide --doi DOI, --title TITLE, and/or --arxiv-id ID "
                        "(or --input/--stdin)."
                    ),
                )
            ],
        )

    ws, ws_id, locale, gates, ws_err = _open_workspace(
        getattr(args, "workspace", None),
        required=bool(save_id),
    )
    if ws_err is not None:
        return emit_result(
            "ri verify source",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[ws_err],
        )

    res = verify_source(
        ws,
        doi=doi,
        title=title,
        year=int(year) if year is not None else None,
        author=author,
        arxiv_id=arxiv_id,
        save_id=save_id,
        allow_retracted_as_subject=allow_retracted,
    )

    if ws is not None:
        try:
            gates = ws.load_state().capability_gates.as_status_dict()
        except (FileNotFoundError, ValueError):
            pass

    return emit_result(
        "ri verify source",
        ok=res.ok,
        exit_code=res.exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        errors=res.errors,
        provenance_event_id=res.provenance_event_id,
        telemetry=res.telemetry,
        data=res.to_data_dict(),
    )


def handle_verify_catalog(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.schemas.common import CliMessage, ExitCode
    from research_intel.verify.service import verify_catalog

    as_json = bool(getattr(args, "json", False))
    ws, ws_id, locale, _, ws_err = _open_workspace(
        getattr(args, "workspace", None),
        required=True,
    )
    if ws_err is not None or ws is None:
        return emit_result(
            "ri verify catalog",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                ws_err or CliMessage(code="WORKSPACE_NOT_FOUND", message="Workspace required.")
            ],
        )

    res = verify_catalog(
        ws,
        strict=bool(args.strict),
        recheck=bool(args.recheck),
        offline=bool(args.offline),
    )
    gates: dict[str, str] | None = None
    try:
        gates = ws.load_state().capability_gates.as_status_dict()
    except (FileNotFoundError, ValueError):
        pass

    return emit_result(
        "ri verify catalog",
        ok=res.ok,
        exit_code=res.exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        errors=res.errors,
        provenance_event_id=res.provenance_event_id,
        telemetry=res.telemetry,
        data={
            "total_sources": res.total_sources,
            "tier_counts": res.tier_counts,
            "blocked_source_ids": res.blocked_source_ids,
            "retracted_source_ids": res.retracted_source_ids,
            "unverified_source_ids": res.unverified_source_ids,
            "transient_error_source_ids": res.transient_error_source_ids,
            "strict_violation_source_ids": res.strict_violation_source_ids,
            "cg2_status": res.gate_status.value,
        },
    )


def handle_verify_retractions(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.security import redact_secrets
    from research_intel.schemas.common import CliMessage, ExitCode
    from research_intel.verify.retraction import sync_retraction_watch

    as_json = bool(getattr(args, "json", False))
    ws, ws_id, locale, gates, ws_err = _open_workspace(
        getattr(args, "workspace", None),
        required=True,
    )
    if ws_err is not None or ws is None:
        return emit_result(
            "ri verify retractions",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                ws_err or CliMessage(code="WORKSPACE_NOT_FOUND", message="Workspace required.")
            ],
        )

    try:
        res = sync_retraction_watch(ws, csv_path=args.csv, url=args.url)
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri verify retractions",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="RETRACTION_CSV_INVALID", message=redact_secrets(str(exc)))],
        )
    except RuntimeError as exc:
        return emit_result(
            "ri verify retractions",
            ok=False,
            exit_code=ExitCode.TRANSIENT_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(code="RETRACTION_SYNC_FAILED", message=redact_secrets(str(exc)))
            ],
        )

    return emit_result(
        "ri verify retractions",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        provenance_event_id=res.provenance_event_id,
        data={
            "cache_path": str(res.cache_path),
            "record_count": res.record_count,
            "doi_index_count": res.doi_index_count,
            "source_origin": res.source_origin,
            "attribution": res.attribution,
            "synced_at": res.synced_at,
        },
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri verify`` and its ``source``, ``catalog``, and ``retractions`` subcommands."""
    p_verify = subparsers.add_parser(
        "verify",
        parents=[GLOBAL_PARENT_PARSER],
        help="Layer A deterministic source verification, Retraction Watch, and Tiered Evidence.",
    )
    p_verify.set_defaults(handler=handle_verify_root)
    sub = p_verify.add_subparsers(dest="verify_action", metavar="<source|catalog|retractions>")

    p_src = sub.add_parser(
        "source",
        parents=[GLOBAL_PARENT_PARSER],
        help="Verify a source by --doi and/or --title and classify its Tiered Evidence level.",
    )
    p_src.add_argument("--doi", default=None, help="DOI to reconcile and verify at doi.org.")
    p_src.add_argument("--title", default=None, help="Source title for multi-source verification.")
    p_src.add_argument("--year", type=int, default=None, help="Expected publication year.")
    p_src.add_argument("--author", default=None, help="Expected author surname (Turkish-folded).")
    p_src.add_argument(
        "--arxiv-id",
        default=None,
        help="arXiv identifier for deterministic preprint reconciliation (e.g., 2409.13740v1).",
    )
    p_src.add_argument(
        "--save",
        "--save-id",
        dest="save",
        metavar="ID",
        default=None,
        help="Save verification result into sources/catalog.json under this source ID.",
    )
    p_src.add_argument(
        "--allow-retracted-as-subject",
        action="store_true",
        help="Explicitly allow a retracted paper as a meta-research subject (avoids exit 4).",
    )
    p_src.add_argument("--input", default=None, help="UTF-8 JSON/YAML verify query file.")
    p_src.add_argument("--stdin", action="store_true", help="Read verify query JSON from stdin.")
    p_src.set_defaults(handler=handle_verify_source)

    p_cat = sub.add_parser(
        "catalog",
        parents=[GLOBAL_PARENT_PARSER],
        help="Verify all sources in catalog.json (exit 4 on RETRACTED_BLOCKED/UNVERIFIED_BLOCKED).",
    )
    p_cat.add_argument(
        "--strict",
        action="store_true",
        help="Fail closed (exit 4) also on superseded preprints or expressions of concern.",
    )
    p_cat.add_argument(
        "--recheck",
        action="store_true",
        help="Re-query remote bibliographic authorities for already-verified sources.",
    )
    p_cat.add_argument(
        "--offline",
        action="store_true",
        help="Run offline Retraction Watch and Tiered Evidence checks without network requests.",
    )
    p_cat.set_defaults(handler=handle_verify_catalog)

    p_ret = sub.add_parser(
        "retractions",
        parents=[GLOBAL_PARENT_PARSER],
        help="Update or load offline Retraction Watch CSV (.research/cache/retraction_watch.csv).",
    )
    p_ret.add_argument(
        "--csv",
        default=None,
        help="Optional local Retraction Watch CSV file to import into the workspace cache.",
    )
    p_ret.add_argument(
        "--url",
        default=_DEFAULT_RETRACTION_WATCH_CSV_URL,
        help="Remote Retraction Watch CSV URL (defaults to Crossref GitLab CSV).",
    )
    p_ret.set_defaults(handler=handle_verify_retractions)
