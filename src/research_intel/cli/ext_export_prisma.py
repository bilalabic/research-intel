"""Wave B pluggable CLI extension for ``ri export prisma-flow``."""

from __future__ import annotations

import argparse
from pathlib import Path


def _write_outputs(
    out_arg: str | None,
    default_dir: Path,
    fmt: str,
    res: dict[str, object],
) -> dict[str, str]:
    from research_intel.core.io_utils import write_text_utf8

    written: dict[str, str] = {}
    if out_arg:
        target = Path(out_arg).resolve()
        if fmt != "both" and target.suffix.lower() in {".mmd", ".md", ".svg", ".json"}:
            content = (
                res["mermaid"]
                if fmt == "mermaid"
                else res["svg"]
                if fmt == "svg"
                else res["json"]
            )
            if not isinstance(content, str):
                raise RuntimeError(f"Expected string payload for PRISMA flow format {fmt!r}.")
            write_text_utf8(target, content)
            written[fmt] = str(target)
            return written
        out_dir = target
    else:
        out_dir = default_dir

    out_dir.mkdir(parents=True, exist_ok=True)
    mermaid_text = res.get("mermaid")
    if fmt in ("mermaid", "both") and isinstance(mermaid_text, str):
        p = out_dir / "prisma-flow.mmd"
        write_text_utf8(p, mermaid_text)
        written["mermaid"] = str(p)
    svg_text = res.get("svg")
    if fmt in ("svg", "both") and isinstance(svg_text, str):
        p = out_dir / "prisma-flow.svg"
        write_text_utf8(p, svg_text)
        written["svg"] = str(p)
    json_text = res.get("json")
    if fmt == "json" and isinstance(json_text, str):
        p = out_dir / "prisma-flow.json"
        write_text_utf8(p, json_text)
        written["json"] = str(p)
    return written


def handle_export_prisma_flow(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import emit_permission_error, open_workspace_and_config
    from research_intel.core.io_utils import sha256_file
    from research_intel.core.provenance import record_event
    from research_intel.export.prisma_flow import PrismaFlowError, export_prisma_flow
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri export prisma-flow"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err = open_workspace_and_config(args, cmd)
    if ws is None or cfg is None:
        return err or int(ExitCode.USAGE_ERROR)

    fmt = str(getattr(args, "format", "both"))
    locale_arg = str(getattr(args, "locale", "auto"))
    strict = bool(getattr(args, "strict", False))
    auto_adv = bool(getattr(args, "auto_advance_uncertain", False)) or None

    try:
        res = export_prisma_flow(
            ws,
            fmt=fmt,
            locale=locale_arg,
            strict=strict,
            auto_advance_uncertain=auto_adv,
        )
    except (PrismaFlowError, ValueError) as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code="PRISMA_FLOW_ERROR", message=str(exc))],
        )

    warnings = [
        CliMessage(code="PRISMA_FLOW_WARNING", message=str(w)) for w in res.get("warnings", [])
    ]
    if not res["ok"]:
        errors = [
            CliMessage(
                code="PRISMA_FLOW_INVALID",
                message=str(e),
                remediation="Resolve screening conflicts or fix PRISMA counts before exporting.",
            )
            for e in res.get("errors", [])
        ]
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.GATE_BLOCKED,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            warnings=warnings,
            errors=errors,
            quiet=quiet,
            data={"counts": res["counts"], "format": fmt},
        )

    try:
        written = _write_outputs(
            getattr(args, "out", None),
            ws.outputs_dir / "prisma",
            fmt,
            res,
        )
    except PermissionError as exc:
        return emit_permission_error(
            cmd,
            exc,
            path=getattr(args, "out", None) or (ws.outputs_dir / "prisma"),
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
        )

    primary_path = next(iter(written.values()), None)
    output_sha = sha256_file(primary_path) if primary_path else res["counts_sha256"]
    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name=cmd,
        output_sha256=output_sha,
        summary_note=(
            f"Exported PRISMA 2020 flow diagram ({fmt}) with counts_sha256="
            f"{res['counts_sha256']}."
        ),
    )

    human_text: str | None = None
    if not as_json:
        lines = [
            f"[OK] {cmd}",
            f"  workspace: {cfg.workspace_id}",
            f"  format: {fmt}",
            f"  locale: {res['locale']}",
            f"  counts_sha256: {res['counts_sha256']}",
        ]
        if written:
            lines.append("  output_paths:")
            for kind, out_path in written.items():
                lines.append(f"    {kind}: {out_path}")
        if isinstance(res.get("mermaid"), str):
            lines.append(f"  mermaid_bytes: {len(res['mermaid'].encode('utf-8'))}")
        if isinstance(res.get("svg"), str):
            lines.append(f"  svg_bytes: {len(res['svg'].encode('utf-8'))}")
        human_text = "\n".join(lines)

    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=prov.prov_id,
        warnings=warnings,
        human_text=human_text,
        quiet=quiet,
        data={
            "format": fmt,
            "locale": res["locale"],
            "counts": res["counts"],
            "counts_sha256": res["counts_sha256"],
            "generated_at": res["generated_at"],
            "output_paths": written,
            "mermaid": res["mermaid"],
            "svg": res["svg"],
        },
    )


def register_subcommands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    global_parent: argparse.ArgumentParser,
) -> None:
    """Register ``ri export prisma-flow`` on the ``export`` command group."""
    p = subparsers.add_parser(
        "prisma-flow",
        parents=[global_parent],
        help="Export deterministic dual-branch PRISMA 2020 flow diagrams (Mermaid + pure SVG).",
    )
    p.add_argument(
        "--format",
        choices=["mermaid", "svg", "both", "json"],
        default="both",
        help="Output format (default: both).",
    )
    p.add_argument(
        "--locale",
        choices=["auto", "tr", "en"],
        default="auto",
        help="Diagram label language: auto (workspace locale), tr, or en (default: auto).",
    )
    p.add_argument(
        "--out",
        default=None,
        metavar="PATH",
        help="Output directory (or file path for single-format export).",
    )
    p.add_argument(
        "--strict",
        action="store_true",
        help="Fail closed (exit 4) if any PRISMA flow warning is present.",
    )
    p.add_argument(
        "--auto-advance-uncertain",
        action="store_true",
        help="Treat title_abstract conflicts/uncertain records as advanced to full_text.",
    )
    p.set_defaults(handler=handle_export_prisma_flow)


__all__ = ["handle_export_prisma_flow", "register_subcommands"]
