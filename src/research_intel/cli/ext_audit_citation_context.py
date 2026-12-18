"""Wave B pluggable CLI extension for ``ri audit prepare/record-citation-context``."""

from __future__ import annotations

import argparse
from typing import Any

from pydantic import ValidationError

from research_intel.core.cli_envelope import emit_result
from research_intel.core.cli_helpers import open_workspace_and_config
from research_intel.core.io_utils import load_structured_input
from research_intel.schemas.common import CliMessage, ExitCode


def _to_cli_messages(items: list[dict[str, Any]], *, default_code: str) -> list[CliMessage]:
    out: list[CliMessage] = []
    for item in items:
        code = str(item.get("code") or default_code)
        msg = str(item.get("message") or code)
        source_id = item.get("source_id")
        remediation = item.get("remediation")
        details = {
            k: v
            for k, v in item.items()
            if k not in {"code", "message", "source_id", "remediation"} and v is not None
        }
        out.append(
            CliMessage(
                code=code,
                message=msg,
                source_id=str(source_id) if source_id is not None else None,
                remediation=str(remediation) if remediation is not None else None,
                details=details,
            )
        )
    return out


def handle_audit_prepare_citation_context(args: argparse.Namespace) -> int:
    from research_intel.audit.citation_context import (
        CitationContextError,
        prepare_citation_context,
    )

    cmd = "ri audit prepare-citation-context"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err = open_workspace_and_config(args, cmd)
    if ws is None or cfg is None:
        return err or int(ExitCode.USAGE_ERROR)

    try:
        res = prepare_citation_context(
            ws,
            docs=getattr(args, "docs", None),
            batch_size=getattr(args, "batch_size", None),
        )
    except CitationContextError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code=exc.code, message=str(exc), details=exc.details)],
        )
    except (ValidationError, ValueError) as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code="PREPARE_CITATION_CONTEXT_ERROR", message=str(exc))],
        )

    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        quiet=quiet,
        data=res,
    )


def handle_audit_record_citation_context(args: argparse.Namespace) -> int:
    from research_intel.audit.citation_context import (
        CitationContextError,
        record_citation_context,
    )

    cmd = "ri audit record-citation-context"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err = open_workspace_and_config(args, cmd)
    if ws is None or cfg is None:
        return err or int(ExitCode.USAGE_ERROR)

    try:
        payload = load_structured_input(
            getattr(args, "input", None),
            bool(getattr(args, "stdin", False)),
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message=str(exc),
                    remediation="Pass the label JSON via '--input FILE' or '--stdin'.",
                )
            ],
        )

    if not isinstance(payload, dict):
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="Citation context label payload must be a JSON object.",
                )
            ],
        )

    try:
        res = record_citation_context(
            ws,
            payload,
            strict=bool(getattr(args, "strict", False)),
        )
    except ValidationError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="CITATION_CONTEXT_SCHEMA_ERROR",
                    message="CitationContextResultPayload validation failed.",
                    details={"validation_errors": exc.errors(include_url=False)},
                )
            ],
        )
    except CitationContextError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code=exc.code,
                    message=str(exc),
                    remediation="Re-run 'ri audit prepare-citation-context' if the packet changed.",
                    details=exc.details,
                )
            ],
        )

    return emit_result(
        cmd,
        ok=res["ok"],
        exit_code=res["exit_code"],
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=res["provenance_event_id"],
        warnings=_to_cli_messages(res["warnings"], default_code="CITATION_CONTEXT_WARNING"),
        errors=_to_cli_messages(res["errors"], default_code="CITATION_CONTEXT_ERROR"),
        quiet=quiet,
        data={
            k: v
            for k, v in res.items()
            if k not in {"ok", "exit_code", "warnings", "errors"}
        },
    )


def register_subcommands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    global_parent: argparse.ArgumentParser,
) -> None:
    """Register ``prepare-citation-context`` and ``record-citation-context`` on ``ri audit``."""
    p_prep = subparsers.add_parser(
        "prepare-citation-context",
        parents=[global_parent],
        help="Build a SHA-256 citation-context batch packet in .research/citation_context/.",
    )
    p_prep.add_argument(
        "--docs",
        nargs="+",
        default=None,
        metavar="FILE",
        help="Specific Markdown document path(s) to scan (defaults to outputs/**/*.md).",
    )
    p_prep.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="Maximum number of citation contexts to include in this batch.",
    )
    p_prep.set_defaults(handler=handle_audit_prepare_citation_context)

    p_rec = subparsers.add_parser(
        "record-citation-context",
        parents=[global_parent],
        help="Validate and record 4-class citation context labels and run polarity checks.",
    )
    p_rec.add_argument("--input", default=None, help="UTF-8 JSON label payload file.")
    p_rec.add_argument("--stdin", action="store_true", help="Read JSON label payload from stdin.")
    p_rec.add_argument(
        "--strict",
        action="store_true",
        help="Fail with exit code 4 on CITATION_POLARITY_CONFLICT.",
    )
    p_rec.set_defaults(handler=handle_audit_record_citation_context)


__all__ = [
    "handle_audit_prepare_citation_context",
    "handle_audit_record_citation_context",
    "register_subcommands",
]
