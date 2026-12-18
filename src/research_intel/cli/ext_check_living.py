"""``ri check living-watch`` CLI extension (Wave B slot, V21-043).

Registered through ``research_intel.cli.cmd_audit.CHECK_EXTENSION_MODULES`` via
``register_subcommands(subparsers, global_parent)``.
"""

from __future__ import annotations

import argparse
from typing import Any

from research_intel.core.cli_envelope import emit_result, render_table
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import CliMessage, ExitCode, Locale

COMMAND = "ri check living-watch"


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
                code=str(item.get("code") or "LIVING_WATCH"),
                message=str(item.get("message") or item.get("code") or "living-watch finding"),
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
    counters = rep["counters"]
    lines = [
        f"[{status}] {COMMAND} ({rep['mode']}, baseline={'yes' if rep['baseline_run'] else 'no'})",
        f"  sources={counters['sources_checked']} deltas={counters['deltas']} "
        f"blocking={counters['blocking']} collapsed={counters['claims_collapsed']} "
        f"degraded={counters['claims_degraded']} reverify={counters['claims_reverify']} "
        f"locations={counters['output_locations']}",
    ]
    if rep["deltas"]:
        lines.append("  Status changes (hop 1):")
        lines.append(
            render_table(
                ["Code", "Severity", "Source", "Prev", "Current", "Blocking"],
                [
                    [
                        d["code"],
                        d["severity"],
                        d["citekey"],
                        d["previous_status"],
                        d["current_status"],
                        d["blocking"],
                    ]
                    for d in rep["deltas"]
                ],
                indent="    ",
            )
        )
    if rep["impact"]["claims"]:
        lines.append("  Claim impact (hop 3):")
        lines.append(
            render_table(
                ["Claim", "Impact", "Lost", "Remaining"],
                [
                    [
                        c["claim_id"],
                        c["impact"],
                        len(c["lost_evidence_ids"]),
                        len(c["remaining_supporting_evidence_ids"]),
                    ]
                    for c in rep["impact"]["claims"]
                ],
                indent="    ",
            )
        )
    outputs = rep["impact"]["outputs"]
    if outputs:
        lines.append("  Manuscript locations (hop 5):")
        lines.append(
            render_table(
                ["File", "Line", "Section", "Match"],
                [[o["file"], o["line"], o["section"], o["match_kind"]] for o in outputs[:25]],
                indent="    ",
            )
        )
        if len(outputs) > 25:
            lines.append(f"    ... ({len(outputs) - 25} more)")
    if rep.get("report_md"):
        lines.append(f"  report: {rep['report_md']}")
    return "\n".join(lines)


def handle_check_living_watch(args: argparse.Namespace) -> int:
    from research_intel.audit.living_watch import LivingWatchError, run_living_watch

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
        rep = run_living_watch(
            ws,
            strict=bool(getattr(args, "strict", False)),
            all_flagged=bool(getattr(args, "all_flagged", False)),
            sync_retractions=bool(getattr(args, "sync_retractions", False)),
            online=bool(getattr(args, "online", False)),
            report_md=getattr(args, "report_md", None),
        )
    except LivingWatchError as exc:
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
                    remediation=(
                        "Pass a workspace-relative '.md' path, e.g. outputs/living-watch.md."
                    ),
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
                    code="LIVING_WATCH_INPUT_ERROR",
                    message=str(exc)[:500],
                    remediation="Validate sources/catalog.json and knowledge/*.jsonl.",
                )
            ],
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
        warnings=_to_messages(rep["warnings"]),
        errors=_to_messages(rep["errors"]),
        human_text=None if as_json else _human_text(rep),
        quiet=quiet,
        data=data,
    )


def register_subcommands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    global_parent: argparse.ArgumentParser,
) -> None:
    """Register ``ri check living-watch`` (Wave B RT-03 extension contract)."""
    p = subparsers.add_parser(
        "living-watch",
        parents=[global_parent],
        help=(
            "Living retraction/EoC/correction/VoR watch with 5-hop impact trace "
            "(catalog -> evidence -> claims -> synthesis graph -> outputs)."
        ),
        description=(
            "Compare sources/catalog.json against the PII-free state/living_watch_snapshot.json, "
            "classify RETRACTED_NEW (exit 4 unless allow_retracted_as_subject), EOC_NEW and "
            "VOR_PUBLISHED (exit 4 with --strict), CORRECTION_NEW and REINSTATED, and trace the "
            "impact down to exact outputs/**/*.md lines. Zero network unless --online."
        ),
    )
    p.add_argument(
        "--sync-retractions",
        action="store_true",
        help=(
            "Overlay the offline Retraction Watch cache (.research/cache/retraction_watch.csv); "
            "with --online, download a fresh copy first."
        ),
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--online",
        dest="online",
        action="store_true",
        help="Allow network re-checks via verify/service.py (read-only; catalog is not modified).",
    )
    mode.add_argument(
        "--offline",
        dest="online",
        action="store_false",
        help="Strictly offline, zero-network mode (default).",
    )
    p.set_defaults(online=False)
    p.add_argument(
        "--strict",
        action="store_true",
        help="Also fail closed (exit 4) on EOC_NEW and VOR_PUBLISHED.",
    )
    p.add_argument(
        "--all-flagged",
        action="store_true",
        help="Trace every currently flagged source, not only new status changes.",
    )
    p.add_argument(
        "--report-md",
        default=None,
        metavar="PATH",
        help="Write a PRISMA-LSR living-watch Markdown report (must stay inside the workspace).",
    )
    p.set_defaults(handler=handle_check_living_watch)


__all__ = ["handle_check_living_watch", "register_subcommands"]
