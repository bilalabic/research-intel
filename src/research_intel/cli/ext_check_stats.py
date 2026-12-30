"""Wave B pluggable CLI extension for ``ri check stats-integrity`` (V21-042).

Loaded lazily by ``research_intel.cli.cmd_audit.CHECK_EXTENSION_MODULES`` via
``register_subcommands(subparsers, global_parent)``. Top-level imports stay stdlib-only
so CLI parser construction remains fast and does not eagerly import ``scipy``.
"""

from __future__ import annotations

import argparse
from typing import Any

_VALID_CHECKS: tuple[str, ...] = (
    "statcheck",
    "grim",
    "grimmer",
    "sums",
    "df",
    "claim_numbers",
    "debit",
    "bhatia_davis",
    "group_t",
    "anchor",
    "tortured_phrases",
    "duplicate_stats",
    "sprite",
    "carlisle_stouffer",
    "port",
)
_VALID_LANGS: tuple[str, ...] = ("tr", "en", "auto")
_VALID_ROUNDING: tuple[str, ...] = ("up_or_down", "half_up", "half_even", "half_down")


def _to_cli_messages(items: list[dict[str, Any]]) -> list[Any]:
    from research_intel.schemas.common import CliMessage

    out: list[CliMessage] = []
    for item in items:
        code = str(item.get("code") or "STATS_INTEGRITY_ISSUE")
        message = str(item.get("message") or code)
        remediation = item.get("remediation")
        details = {
            k: v
            for k, v in item.items()
            if k not in {"code", "message", "remediation"} and v is not None
        }
        out.append(
            CliMessage(
                code=code,
                message=message,
                remediation=str(remediation) if remediation is not None else None,
                details=details,
            )
        )
    return out


def _ws_meta(ws: Any) -> tuple[str | None, Any, dict[str, str] | None]:
    if ws is None:
        return None, None, None
    ws_id: str | None = None
    locale: Any = None
    gates: dict[str, str] | None = None
    try:
        cfg = ws.load_config()
        ws_id = cfg.workspace_id
        locale = cfg.locale
    except Exception:  # noqa: BLE001
        pass
    try:
        gates = ws.load_state().capability_gates.as_status_dict()
    except Exception:  # noqa: BLE001
        pass
    return ws_id, locale, gates


def _render_human(rep: dict[str, Any], *, label: str) -> str:
    from research_intel.core.cli_envelope import render_kv, render_table

    summary = rep["summary"]
    status_label = "OK" if rep["ok"] else f"ERROR ({int(rep['exit_code'])})"
    kv_rows: list[tuple[str, Any]] = [
        ("errors", summary["errors"]),
        ("warnings", summary["warnings"]),
        ("infos", summary["infos"]),
        ("statcheck_results", summary["statcheck_results"]),
        ("grim_checked", summary["grim_checked"]),
        ("grimmer_checked", summary["grimmer_checked"]),
        ("tables_checked", summary["tables_checked"]),
        ("claims_checked", summary["claims_checked"]),
        ("claims_updated", summary["claims_updated"]),
    ]
    for extra_key in (
        "debit_checked",
        "bhatia_davis_checked",
        "group_t_checked",
        "anchor_checked",
        "tortured_phrases_found",
        "duplicate_stat_tuples_found",
        "sprite_checked",
        "carlisle_stouffer_checked",
        "port_checked",
    ):
        if summary.get(extra_key):
            kv_rows.append((extra_key, summary[extra_key]))
    lines = [
        f"[{status_label}] ri check stats-integrity ({label})",
        render_kv(kv_rows, indent="  "),
    ]
    findings = rep.get("findings") or []
    if findings:
        rows = [
            [
                f.get("severity", ""),
                f.get("code", ""),
                f.get("doc") or "-",
                f.get("line") if f.get("line") is not None else "-",
                f.get("message", ""),
            ]
            for f in findings[:25]
        ]
        lines.append(
            render_table(
                ["Severity", "Code", "Doc", "Line", "Message"],
                rows,
                indent="  ",
            )
        )
        if len(findings) > 25:
            lines.append(f"  ... ({len(findings) - 25} more finding(s); pass --json for full list)")
    return "\n".join(lines)


def handle_check_stats_integrity(args: argparse.Namespace) -> int:
    """Execute ``ri check stats-integrity`` and emit a strict ``CliEnvelope``."""
    from research_intel.audit.stats_integrity import (
        SEVERITY_ERROR,
        SEVERITY_WARNING,
        run_stats_integrity,
    )
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import open_workspace_and_config
    from research_intel.core.io_utils import load_structured_input
    from research_intel.schemas.common import CliMessage, ExitCode

    command = "ri check stats-integrity"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, _cfg, err_code = open_workspace_and_config(args, command, allow_missing=True)
    if err_code is not None:
        return err_code

    ws_id, locale, gates = _ws_meta(ws)
    try:
        raw_input = getattr(args, "input", None)
        use_stdin = bool(getattr(args, "stdin", False))
        forensics_input: Any = None
        if raw_input is not None and use_stdin:
            raise ValueError("Specify either --input <file> or --stdin, not both.")
        if use_stdin or (raw_input is not None and str(raw_input) == "-"):
            forensics_input = load_structured_input(None, use_stdin=True)
        elif raw_input is not None:
            forensics_input = raw_input

        rep = run_stats_integrity(
            ws,
            docs=getattr(args, "docs", None),
            claims=getattr(args, "claims", None),
            update_claims=bool(getattr(args, "update_claims", False)),
            checks=getattr(args, "checks", None),
            lang=str(getattr(args, "lang", "auto")),
            alpha=float(getattr(args, "alpha", 0.05)),
            rounding=str(getattr(args, "rounding", "up_or_down")),
            items=getattr(args, "items", None),
            strict=bool(getattr(args, "strict", False)),
            scale_min=getattr(args, "scale_min", None),
            scale_max=getattr(args, "scale_max", None),
            binary_asserted=bool(getattr(args, "binary", False)),
            forensics_input=forensics_input,
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="STATS_INTEGRITY_INPUT_ERROR",
                    message=str(exc),
                    remediation=(
                        "Verify '--docs', '--input', '--stdin', '--workspace', '--checks', "
                        "'--alpha', '--items', '--scale-min', and '--scale-max'."
                    ),
                )
            ],
        )

    findings = rep["findings"]
    strict = bool(rep["strict"])
    err_items = [
        f
        for f in findings
        if f["severity"] == SEVERITY_ERROR or (strict and f["severity"] == SEVERITY_WARNING)
    ]
    warn_items = [
        f for f in findings if (not strict and f["severity"] == SEVERITY_WARNING)
    ]
    label = ws_id or (ws.root.name if ws is not None else "standalone")
    human_text = None if as_json else _render_human(rep, label=label)

    return emit_result(
        command,
        ok=bool(rep["ok"]),
        exit_code=ExitCode.OK if rep["ok"] else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        provenance_event_id=rep.get("provenance_event_id"),
        warnings=_to_cli_messages(warn_items),
        errors=_to_cli_messages(err_items),
        human_text=human_text,
        quiet=quiet,
        data=rep,
    )


def register_subcommands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    global_parent: argparse.ArgumentParser,
) -> None:
    """Register ``ri check stats-integrity`` on the ``ri check`` subparser group."""
    p = subparsers.add_parser(
        "stats-integrity",
        parents=[global_parent],
        help=(
            "Audit APA/TR statistical results (statcheck), GRIM/A-GRIMMER, DEBIT, "
            "Bhatia-Davis range-bound SD, group t-recalc/SD-vs-SE, ANCHOR pooled variance, "
            "SPRITE, Carlisle-Stouffer baseline balance, PORT correlation-matrix PSD, "
            "tortured phrases, duplicate table stats, pipe-table sums, df<=N-1, and claims."
        ),
    )
    p.add_argument(
        "--docs",
        nargs="+",
        default=None,
        metavar="FILE",
        help="Explicit Markdown document path(s) to audit (defaults to outputs/*.md).",
    )
    p.add_argument(
        "--input",
        default=None,
        metavar="FILE",
        help=(
            "Optional JSON/YAML forensic payload file for direct SPRITE, Carlisle-Stouffer, "
            "or PORT correlation-matrix audits (PowerShell-safe)."
        ),
    )
    p.add_argument(
        "--stdin",
        action="store_true",
        help="Read structured JSON/YAML forensic payload from stdin instead of --input FILE.",
    )
    p.add_argument(
        "--claims",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable claim-vs-evidence numeric verification.",
    )
    p.add_argument(
        "--update-claims",
        action="store_true",
        help=(
            "Persist deterministic_numbers_ok=False on contradicting claims in "
            "knowledge/claims.jsonl and append a stats_integrity_audit provenance event."
        ),
    )
    p.add_argument(
        "--checks",
        nargs="+",
        default=None,
        metavar="CHECK",
        help=(
            "Subset of checks to run (space- or comma-separated): "
            + ", ".join(_VALID_CHECKS)
            + "."
        ),
    )
    p.add_argument(
        "--lang",
        choices=list(_VALID_LANGS),
        default="auto",
        help="Numeric locale grammar: tr, en, or auto (default: auto).",
    )
    p.add_argument(
        "--alpha",
        type=float,
        default=0.05,
        help="Significance threshold alpha for decision-error detection (default: 0.05).",
    )
    p.add_argument(
        "--rounding",
        choices=list(_VALID_ROUNDING),
        default="up_or_down",
        help="Rounding policy for GRIM/A-GRIMMER/DEBIT/Bhatia-Davis/SPRITE (default: up_or_down).",
    )
    p.add_argument(
        "--items",
        type=int,
        default=None,
        help=(
            "Scale items per respondent for GRIM/A-GRIMMER/SPRITE (default: 1; passing --items "
            "explicitly asserts integer-valued item data and elevates failures to ERROR)."
        ),
    )
    p.add_argument(
        "--scale-min",
        type=float,
        default=None,
        metavar="LOWER",
        help=(
            "Explicit lower scale bound for Bhatia-Davis / SPRITE checks "
            "(must be paired with --scale-max; elevates violations to ERROR)."
        ),
    )
    p.add_argument(
        "--scale-max",
        type=float,
        default=None,
        metavar="UPPER",
        help=(
            "Explicit upper scale bound for Bhatia-Davis / SPRITE checks "
            "(must be paired with --scale-min; elevates violations to ERROR)."
        ),
    )
    p.add_argument(
        "--binary",
        action="store_true",
        help=(
            "Explicitly assert binary {0, 1} variables for DEBIT checks "
            "(elevates inconsistencies to ERROR)."
        ),
    )
    p.add_argument(
        "--strict",
        action="store_true",
        help="Escalate WARNING findings to fail-closed Exit 4.",
    )
    p.set_defaults(handler=handle_check_stats_integrity)


__all__ = ["handle_check_stats_integrity", "register_subcommands"]
