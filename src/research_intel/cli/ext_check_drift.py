"""``ri check claim-drift`` CLI extension (Wave B slot, V21-044).

Registered through ``research_intel.cli.cmd_audit.CHECK_EXTENSION_MODULES`` via
``register_subcommands(subparsers, global_parent)``.
"""

from __future__ import annotations

import argparse
from typing import Any

from research_intel.core.cli_envelope import emit_result, render_table
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import CliMessage, ExitCode, Locale

COMMAND = "ri check claim-drift"


def _to_messages(items: list[dict[str, Any]]) -> list[CliMessage]:
    out: list[CliMessage] = []
    for item in items:
        details = {
            k: v
            for k, v in item.items()
            if k not in {"code", "message", "source_id", "remediation"} and v is not None
        }
        out.append(
            CliMessage(
                code=str(item.get("code") or "CLAIM_DRIFT"),
                message=str(item.get("message") or item.get("code") or "claim-drift finding"),
                source_id=item.get("source_id"),
                remediation=item.get("remediation"),
                details=details,
            )
        )
    return out


def _ws_meta(ws: Workspace) -> tuple[str | None, Locale | None, dict[str, str] | None]:
    ws_id: str | None = None
    locale: Locale | None = None
    gates: dict[str, str] | None = None
    try:
        cfg = ws.load_config()
        ws_id, locale = cfg.workspace_id, cfg.locale
    except Exception:  # noqa: BLE001
        pass
    try:
        gates = ws.load_state().capability_gates.as_status_dict()
    except Exception:  # noqa: BLE001
        pass
    return ws_id, locale, gates


def _human_text(rep: dict[str, Any]) -> str:
    status = "OK" if rep["ok"] else f"ERROR ({rep['exit_code']})"
    c = rep["counters"]
    lines = [
        f"[{status}] {COMMAND} (strict={'yes' if rep['strict'] else 'no'})",
        f"  docs={len(rep['docs_checked'])} sentences={rep['sentences_analyzed']} "
        f"errors={c['errors']} warnings={c['warnings']} info={c['info']} waived={c['waived']}",
    ]
    actionable = [f for f in rep["findings"] if f["severity"] in {"ERROR", "WARNING"}]
    if actionable:
        lines.append("  Findings:")
        lines.append(
            render_table(
                ["Severity", "Code", "File", "Line", "Claim"],
                [
                    [f["severity"], f["code"], f["file"], f["line"], f.get("claim_id") or "-"]
                    for f in actionable[:25]
                ],
                indent="    ",
            )
        )
        if len(actionable) > 25:
            lines.append(f"    ... ({len(actionable) - 25} more)")
    if rep.get("packet_path"):
        lines.append(f"  drift packet: {rep['packet_path']} ({rep['batch_id']})")
    return "\n".join(lines)


def handle_check_claim_drift(args: argparse.Namespace) -> int:
    from research_intel.audit.claim_drift import ClaimDriftError, run_claim_drift

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    try:
        ws = Workspace.open(getattr(args, "workspace", None))
    except FileNotFoundError as exc:
        return emit_result(
            COMMAND,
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

    ws_id, locale, gates = _ws_meta(ws)
    try:
        rep = run_claim_drift(
            ws,
            docs=getattr(args, "docs", None),
            strict=bool(getattr(args, "strict", False)),
            prepare_drift_packet=bool(getattr(args, "prepare_drift_packet", False)),
        )
    except ClaimDriftError as exc:
        return emit_result(
            COMMAND,
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code=exc.code,
                    message=str(exc),
                    remediation="Pass valid Markdown paths inside the workspace via '--docs'.",
                )
            ],
        )
    except (OSError, ValueError) as exc:
        return emit_result(
            COMMAND,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="CLAIM_DRIFT_ERROR",
                    message=str(exc)[:500],
                    remediation="Verify knowledge/claims.jsonl and Markdown files are readable.",
                )
            ],
        )

    errors_msgs = _to_messages(rep["errors"])
    warnings_msgs = _to_messages(rep["warnings"])
    if rep.get("strict_failed") and not errors_msgs:
        errors_msgs.append(
            CliMessage(
                code="CLAIM_DRIFT_STRICT_FAILED",
                message=(
                    f"Claim drift audit failed in --strict mode with "
                    f"{rep['counters']['warnings']} warning(s)."
                ),
                remediation=(
                    "Resolve warnings or add justified '<!-- drift-ok: reason -->' waivers."
                ),
            )
        )

    data = {k: v for k, v in rep.items() if k not in {"errors", "warnings", "provenance_event_id"}}
    return emit_result(
        COMMAND,
        ok=bool(rep["ok"]),
        exit_code=int(rep["exit_code"]),
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        provenance_event_id=rep.get("provenance_event_id"),
        warnings=warnings_msgs,
        errors=errors_msgs,
        human_text=None if as_json else _human_text(rep),
        quiet=quiet,
        data=data,
    )


def register_subcommands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    global_parent: argparse.ArgumentParser,
) -> None:
    """Register ``ri check claim-drift`` (Wave B RT-03 extension contract)."""
    p = subparsers.add_parser(
        "claim-drift",
        parents=[global_parent],
        help=(
            "Zero-LLM draft-vs-claim provenance drift audit "
            "(numeric drift, modality escalation, caveat drop, unanchored statistics)."
        ),
        description=(
            "Audit Markdown manuscripts against knowledge/claims.jsonl and evidence.jsonl "
            "using 3-tier sentence-to-claim matching and 6 false-positive guardrails. "
            "Fails closed (exit 4) on CLAIM_NUMERIC_DRIFT and CLAIM_MODALITY_ESCALATION "
            "(and on warnings when --strict is set)."
        ),
    )
    p.add_argument(
        "--docs",
        nargs="+",
        default=None,
        metavar="FILE",
        help="Explicit workspace Markdown document(s) to audit (defaults to outputs/**/*.md).",
    )
    p.add_argument(
        "--strict",
        action="store_true",
        help="Fail closed (exit 4) on warnings (caveat drop, tier overclaim, unanchored stats).",
    )
    p.add_argument(
        "--prepare-drift-packet",
        action="store_true",
        help="Write a compact JSON review packet under .research/drift/ for semantic follow-up.",
    )
    p.set_defaults(handler=handle_check_claim_drift)


__all__ = ["handle_check_claim_drift", "register_subcommands"]
