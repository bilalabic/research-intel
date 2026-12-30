"""CLI commands for Declarative Domain Packs: ``ri pack list|validate|enable|check|watch``."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER

_DEFAULT_PACK_ID = "tubitak-2209a"


def _resolve_optional_workspace_root(
    args: argparse.Namespace,
    command: str,
) -> tuple[Path | None, int | None]:
    """Resolve ``--workspace`` (failing closed if missing) or detect cwd workspace gracefully."""
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.workspace import Workspace
    from research_intel.schemas.common import CliMessage, ExitCode

    explicit_ws = getattr(args, "workspace", None)
    ws_root = Workspace.find_root(explicit_ws)
    if explicit_ws is not None and ws_root is None:
        return None, emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=bool(getattr(args, "json", False)),
            errors=[
                CliMessage(
                    code="WORKSPACE_NOT_FOUND",
                    message=f"No workspace.json found at or above {Path(explicit_ws).resolve()}",
                    remediation="Verify '--workspace <dir>' or omit '--workspace'.",
                )
            ],
        )
    return ws_root, None


def handle_pack_list(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.core.cli_envelope import emit_result, render_table
    from research_intel.core.pack_registry import list_packs
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws_root, err_code = _resolve_optional_workspace_root(args, "ri pack list")
    if err_code is not None:
        return err_code
    try:
        manifests = list_packs(workspace_root=ws_root)
    except (ValidationError, ValueError, OSError) as exc:
        return emit_result(
            "ri pack list",
            ok=False,
            exit_code=ExitCode.ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="PACK_DISCOVERY_ERROR",
                    message=str(exc),
                    remediation="Run 'ri doctor' or check RESEARCH_INTEL_PACKS_DIR.",
                )
            ],
        )

    items: list[dict[str, Any]] = [
        {
            "pack_id": m.pack_id,
            "display_name": m.display_name,
            "version": m.version,
            "supported_locales": list(m.supported_locales),
            "default_rules": m.default_rules,
            "skills": [s.materialized_name for s in m.skills],
            "validators": [v.id for v in m.validators],
            "workflow_mode": m.workflow_stages.mode if m.workflow_stages else None,
            "workflow_stages": (
                [s.id for s in m.workflow_stages.stages] if m.workflow_stages else []
            ),
        }
        for m in manifests
    ]

    human_text: str | None = None
    if not as_json:
        rows = [
            [
                m.pack_id,
                m.version,
                ",".join(m.supported_locales),
                m.default_rules,
                (
                    ", ".join(s.id for s in m.workflow_stages.stages)
                    if m.workflow_stages and m.workflow_stages.stages
                    else "-"
                ),
            ]
            for m in manifests
        ]
        human_text = "\n".join(
            [
                f"[OK] ri pack list ({len(items)} installed)",
                render_table(
                    ["Pack ID", "Version", "Locales", "Default Rules", "Stages"],
                    rows,
                    indent="  ",
                    max_col_width=52,
                ),
            ]
        )

    return emit_result(
        "ri pack list",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        human_text=human_text,
        quiet=quiet,
        data={"count": len(items), "packs": items},
    )


def handle_pack_validate(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import open_workspace_and_config
    from research_intel.core.pack_registry import validate_pack_manifest
    from research_intel.core.workspace import Workspace
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    pack_id: str | None = getattr(args, "pack_id", None)
    explicit_ws = getattr(args, "workspace", None)
    ws_id: str | None = None
    ws_root: Path | None = None
    locale = None

    if not pack_id:
        if explicit_ws is not None:
            ws, cfg, err_code = open_workspace_and_config(args, "ri pack validate")
            if err_code is not None or ws is None or cfg is None:
                return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)
            pack_id = cfg.active_pack.pack_id
            ws_id = cfg.workspace_id
            ws_root = ws.root
            locale = cfg.locale
        else:
            try:
                ws = Workspace.open(None)
                cfg = ws.load_config()
                pack_id = cfg.active_pack.pack_id
                ws_id = cfg.workspace_id
                ws_root = ws.root
                locale = cfg.locale
            except FileNotFoundError:
                pack_id = _DEFAULT_PACK_ID
    else:
        ws_root, err_code = _resolve_optional_workspace_root(args, "ri pack validate")
        if err_code is not None:
            return err_code

    report = validate_pack_manifest(
        pack_id,
        workspace_root=ws_root,
        require_skills=bool(getattr(args, "require_skills", False)),
    )
    ok = bool(report["ok"])
    warnings = [CliMessage(code="PACK_WARNING", message=w) for w in report.get("warnings", [])]
    errors = [
        CliMessage(
            code="PACK_VALIDATION_ERROR",
            message=e,
            remediation=(
                "Run 'ri pack list' to inspect valid packs and verify pack manifest hashes."
            ),
        )
        for e in report.get("errors", [])
    ]

    exit_code = ExitCode.OK if ok else ExitCode.GATE_BLOCKED
    if not ok and any("not found" in e.message.lower() for e in errors):
        exit_code = ExitCode.USAGE_ERROR

    return emit_result(
        "ri pack validate",
        ok=ok,
        exit_code=exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        warnings=warnings,
        errors=errors,
        quiet=quiet,
        data={
            "pack_id": report["pack_id"],
            "version": report.get("version"),
            "checks": report.get("checks", {}),
        },
    )


def handle_pack_enable(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import open_workspace_and_config
    from research_intel.core.pack_registry import get_pack
    from research_intel.schemas.common import CliMessage, ExitCode, utc_now_iso
    from research_intel.schemas.state import PackStageState
    from research_intel.schemas.workspace import ActivePackRef

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    pack_id = str(args.pack_id).strip()

    ws, config, err_code = open_workspace_and_config(args, "ri pack enable")
    if err_code is not None or ws is None or config is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    try:
        manifest = get_pack(pack_id, workspace_root=ws.root)
    except (FileNotFoundError, ValidationError, ValueError) as exc:
        return emit_result(
            "ri pack enable",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=config.workspace_id,
            locale=config.locale,
            errors=[
                CliMessage(
                    code="PACK_NOT_FOUND",
                    message=str(exc),
                    remediation="Run 'ri pack list' to view installed Domain Packs.",
                )
            ],
        )

    warnings: list[CliMessage] = []
    if config.locale not in manifest.supported_locales:
        warnings.append(
            CliMessage(
                code="LOCALE_MISMATCH",
                message=(
                    f"Workspace locale {config.locale!r} is not in pack supported_locales "
                    f"{manifest.supported_locales}."
                ),
                remediation=(
                    f"Update workspace.json locale to one of {manifest.supported_locales}."
                ),
            )
        )

    rules_file = getattr(args, "rules_file", None) or manifest.default_rules
    config.active_pack = ActivePackRef(
        pack_id=manifest.pack_id,
        pack_version=manifest.version,
        rules_file=rules_file,
    )
    config.updated_at = utc_now_iso()
    ws.save_config(config)

    gates: dict[str, str] | None = None
    if ws.state_path.is_file():
        state = ws.load_state()
        if manifest.workflow_stages and manifest.workflow_stages.stages:
            if state.pack_stage is None or state.pack_stage.pack_id != manifest.pack_id:
                state.pack_stage = PackStageState(
                    pack_id=manifest.pack_id,
                    current_stage=manifest.workflow_stages.stages[0].id,
                    completed_stages=[],
                )
        else:
            state.pack_stage = None
        state.updated_at = utc_now_iso()
        ws.save_state(state)
        gates = state.capability_gates.as_status_dict()

    return emit_result(
        "ri pack enable",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=config.workspace_id,
        locale=config.locale,
        capability_gates=gates,
        warnings=warnings,
        quiet=quiet,
        data={
            "active_pack": config.active_pack.model_dump(mode="json"),
            "supported_locales": list(manifest.supported_locales),
        },
    )


def handle_pack_check(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import open_workspace_and_config
    from research_intel.packs.runner import validate_active_pack
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, config, err_code = open_workspace_and_config(args, "ri pack check")
    if err_code is not None or ws is None or config is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    stage = getattr(args, "stage", None)
    strict = bool(getattr(args, "strict", False))
    result = validate_active_pack(ws, stage=stage, strict=strict)
    ok = bool(result["ok"])

    gates = ws.load_state().capability_gates.as_status_dict() if ws.state_path.is_file() else None
    warnings = [CliMessage(code="PACK_CHECK_WARNING", message=w) for w in result["warnings"]]
    errors = [
        CliMessage(
            code="PACK_CHECK_FAILED",
            message=e,
            remediation=(
                "Run 'ri pack list' for valid stages or fix the missing/invalid deliverable."
            ),
        )
        for e in result["errors"]
    ]

    return emit_result(
        "ri pack check",
        ok=ok,
        exit_code=ExitCode.OK if ok else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        workspace_id=config.workspace_id,
        locale=config.locale,
        capability_gates=gates,
        warnings=warnings,
        errors=errors,
        quiet=quiet,
        data={
            "pack_id": result["pack_id"],
            "stage": stage,
            "strict": strict,
            "checks": result["checks"],
        },
    )


def handle_pack_watch(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.pack_registry import get_pack
    from research_intel.core.workspace import Workspace
    from research_intel.packs.tubitak_2209a import PACK_ID as TUBITAK_2209A_PACK_ID
    from research_intel.packs.tubitak_2209a import watch_call_sources
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    pack_id = str(args.pack_id).strip()
    cache_arg = getattr(args, "cache_dir", None)
    cache_dir = Path(cache_arg).resolve() if cache_arg else None

    ws_root, err_code = _resolve_optional_workspace_root(args, "ri pack watch")
    if err_code is not None:
        return err_code

    if cache_dir is None and ws_root is not None:
        cache_dir = Workspace(ws_root).cache_dir / "pack-watch" / pack_id

    try:
        get_pack(pack_id, workspace_root=ws_root)
    except (FileNotFoundError, ValidationError, ValueError) as exc:
        return emit_result(
            "ri pack watch",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="PACK_NOT_FOUND",
                    message=str(exc),
                    remediation="Run 'ri pack list' to view installed Domain Packs.",
                )
            ],
        )

    if pack_id != TUBITAK_2209A_PACK_ID:
        return emit_result(
            "ri pack watch",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="WATCH_NOT_SUPPORTED",
                    message=f"Pack {pack_id!r} does not declare call watch sources.",
                    remediation="Currently only 'tubitak-2209a' declares official call watch URLs.",
                )
            ],
        )

    report: dict[str, Any] = watch_call_sources(
        pack_id=pack_id,
        cache_dir=cache_dir,
        workspace_root=ws_root,
    )
    ok = bool(report["ok"]) and report.get("unreachable_count", 0) == 0

    warnings: list[CliMessage] = []
    errors: list[CliMessage] = []
    for item in report.get("results", []):
        st = item.get("status")
        if st == "CHANGED":
            errors.append(
                CliMessage(
                    code="CALL_SOURCE_CHANGED",
                    message=(
                        f"{item['id']} SHA-256 changed: "
                        f"recorded={item.get('recorded_sha256_16')} "
                        f"computed={item.get('computed_sha256_16')}"
                    ),
                    remediation=(
                        "Review the updated official document and update pack rules SHA-256."
                    ),
                )
            )
        elif st == "BLOCKED":
            errors.append(
                CliMessage(
                    code="REDIRECT_BLOCKED",
                    message=f"{item['id']}: {item.get('note', 'redirect blocked')}",
                    remediation="Inspect the redirected domain against the pack allowlist.",
                )
            )
        elif st == "UNREACHABLE":
            warnings.append(
                CliMessage(
                    code="SOURCE_UNREACHABLE",
                    message=f"{item['id']}: {item.get('note', 'unreachable')}",
                    remediation="Check network connectivity and retry 'ri pack watch'.",
                )
            )

    if report.get("blocked_count", 0) > 0 or report.get("changed_count", 0) > 0:
        exit_code = ExitCode.GATE_BLOCKED
    elif report.get("unreachable_count", 0) > 0:
        exit_code = ExitCode.TRANSIENT_ERROR
    else:
        exit_code = ExitCode.OK

    return emit_result(
        "ri pack watch",
        ok=ok,
        exit_code=exit_code,
        as_json=as_json,
        warnings=warnings,
        errors=errors,
        quiet=quiet,
        data=report,
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri pack`` and subcommands (list, validate, enable, check, watch)."""
    p_pack = subparsers.add_parser(
        "pack",
        parents=[GLOBAL_PARENT_PARSER],
        help="Manage and validate declarative Domain Packs (e.g., tubitak-2209a).",
    )

    def _missing_pack_subcommand(args: argparse.Namespace) -> int:
        from research_intel.core.cli_helpers import make_missing_subcommand_handler

        return make_missing_subcommand_handler(
            p_pack,
            "ri pack",
            valid_subcommands=("list", "validate", "enable", "check", "watch"),
        )(args)

    p_pack.set_defaults(handler=_missing_pack_subcommand)
    pack_sub = p_pack.add_subparsers(
        dest="pack_action",
        metavar="<list|validate|enable|check|watch>",
    )

    p_list = pack_sub.add_parser(
        "list",
        parents=[GLOBAL_PARENT_PARSER],
        help="List all installed Domain Packs and their manifests.",
    )
    p_list.set_defaults(handler=handle_pack_list)

    p_val = pack_sub.add_parser(
        "validate",
        parents=[GLOBAL_PARENT_PARSER],
        help="Validate a Domain Pack manifest, rules/template SHA-256 hashes, and entry points.",
    )
    p_val.add_argument(
        "pack_id",
        nargs="?",
        default=None,
        help="Pack ID to validate (defaults to active workspace pack or tubitak-2209a).",
    )
    p_val.add_argument(
        "--require-skills",
        action="store_true",
        help="Treat missing pack skill files as validation errors.",
    )
    p_val.set_defaults(handler=handle_pack_validate)

    p_enable = pack_sub.add_parser(
        "enable",
        parents=[GLOBAL_PARENT_PARSER],
        help="Enable an installed Domain Pack in the active workspace.",
    )
    p_enable.add_argument("pack_id", help="Installed Domain Pack ID to enable.")
    p_enable.add_argument(
        "--rules-file",
        default=None,
        help="Optional override rules file inside the pack (defaults to pack default_rules).",
    )
    p_enable.set_defaults(handler=handle_pack_enable)

    p_check = pack_sub.add_parser(
        "check",
        parents=[GLOBAL_PARENT_PARSER],
        help="Run the active Domain Pack validators against workspace deliverables.",
    )
    p_check.add_argument(
        "--stage",
        default=None,
        metavar="STAGE",
        help=(
            "Optional pack workflow stage validated dynamically against the active pack manifest "
            "(run 'ri pack list' to view stages for each pack)."
        ),
    )
    p_check.add_argument(
        "--strict",
        action="store_true",
        help="Fail closed on warnings and missing stage deliverables.",
    )
    p_check.set_defaults(handler=handle_pack_check)

    p_watch = pack_sub.add_parser(
        "watch",
        parents=[GLOBAL_PARENT_PARSER],
        help="Check official call documents for SHA-256 drift (allowlisted domains only).",
    )
    p_watch.add_argument("pack_id", help="Installed Domain Pack ID to watch.")
    p_watch.add_argument(
        "--cache-dir",
        default=None,
        help="Optional directory to cache downloaded call documents.",
    )
    p_watch.set_defaults(handler=handle_pack_watch)
