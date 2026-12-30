"""Core workspace CLI commands: ``ri init``, ``ri status``, ``ri doctor``, ``ri config``,
``ri quickstart``.
"""

from __future__ import annotations

import argparse
from typing import Any, cast

from research_intel.cli.app import GLOBAL_PARENT_PARSER, INITIAL_STDOUT_ENCODING
from research_intel.core.doctor import (
    _API_KEY_ENV_VARS as _API_KEY_ENV_VARS,
)
from research_intel.core.doctor import (
    _CORE_DISTRIBUTIONS as _CORE_DISTRIBUTIONS,
)
from research_intel.core.doctor import (
    _FORBIDDEN_MODULES as _FORBIDDEN_MODULES,
)
from research_intel.core.doctor import (
    _OPTIONAL_EXTRAS as _OPTIONAL_EXTRAS,
)
from research_intel.core.doctor import (
    _check_dist_or_module as _check_dist_or_module,
)
from research_intel.core.doctor import (
    _emit_doctor_fallback as _emit_doctor_fallback,
)
from research_intel.core.doctor import (
    _safe_console_cp as _safe_console_cp,
)
from research_intel.core.quickstart import build_next_steps as _build_next_steps


def _deep_merge(target: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    merged = dict(target)
    for raw_key, value in updates.items():
        if "." in raw_key:
            parts = [p for p in raw_key.split(".") if p]
            if not parts:
                raise ValueError(f"Invalid empty dotted config key: {raw_key!r}")
            cursor = merged
            for part in parts[:-1]:
                existing = cursor.get(part)
                if not isinstance(existing, dict):
                    existing = {}
                else:
                    existing = dict(existing)
                cursor[part] = existing
                cursor = existing
            cursor[parts[-1]] = value
        elif isinstance(value, dict) and isinstance(merged.get(raw_key), dict):
            merged[raw_key] = _deep_merge(merged[raw_key], value)
        else:
            merged[raw_key] = value
    return merged


_DEFAULT_PROJECT_TYPE_BY_PACK: dict[str, str] = {
    "literature-review": "systematic_review",
    "tubitak-2209a": "empirical_study",
    "journal-article": "empirical_study",
    "thesis": "empirical_study",
    "grant-proposal": "empirical_study",
}


def handle_init(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.core.cli_envelope import emit_result, render_gates_table, render_kv
    from research_intel.core.io_utils import load_structured_input
    from research_intel.core.workspace import Workspace
    from research_intel.packs.registry import get_pack
    from research_intel.schemas.common import (
        CliMessage,
        ExitCode,
        Locale,
        SkillDistributionMode,
    )
    from research_intel.schemas.workspace import ProjectType

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    payload: dict[str, Any] = {}
    if getattr(args, "input", None) is not None or bool(getattr(args, "stdin", False)):
        try:
            loaded = load_structured_input(args.input, args.stdin)
        except (FileNotFoundError, ValueError) as exc:
            return emit_result(
                "ri init",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message=str(exc),
                        remediation="Pass valid UTF-8 JSON/YAML via '--input <file>' or '--stdin'.",
                    )
                ],
            )
        if not isinstance(loaded, dict):
            return emit_result(
                "ri init",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="Init structured payload must be a JSON object.",
                        remediation="Provide a JSON object such as '{\"title\": \"...\"}'.",
                    )
                ],
            )
        payload = loaded

    target_dir = args.path or payload.get("path") or getattr(args, "workspace", None) or "."
    pack_id = args.pack or payload.get("pack_id") or payload.get("pack") or "tubitak-2209a"
    locale = args.locale or payload.get("locale") or "tr"
    title = args.title or payload.get("title")
    workspace_id = args.workspace_id or payload.get("workspace_id")
    default_project_type = _DEFAULT_PROJECT_TYPE_BY_PACK.get(pack_id, "empirical_study")
    project_type = args.project_type or payload.get("project_type") or default_project_type
    pack_version = args.pack_version or payload.get("pack_version")
    rules_file = args.rules_file or payload.get("rules_file")
    skill_mode = args.skill_mode or payload.get("skill_distribution_mode") or "global"
    pack_config = payload.get("pack_config") if isinstance(payload.get("pack_config"), dict) else {}
    with_templates = bool(getattr(args, "with_templates", False))

    try:
        ws = Workspace.init_workspace(
            target_dir,
            pack_id=pack_id,
            locale=cast(Locale, locale),
            title=title,
            workspace_id=workspace_id,
            project_type=cast(ProjectType, project_type),
            pack_version=pack_version,
            rules_file=rules_file,
            skill_distribution_mode=cast(SkillDistributionMode, skill_mode),
            pack_config=pack_config,
            force=bool(args.force),
            with_templates=False,
        )
    except (FileExistsError, ValidationError, ValueError) as exc:
        remediation = (
            "Pass '--force' to overwrite an existing workspace."
            if isinstance(exc, FileExistsError)
            else "Run 'ri pack list' to view valid Domain Packs and check arguments."
        )
        return emit_result(
            "ri init",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="INIT_FAILED", message=str(exc), remediation=remediation)],
        )

    copied_templates = (
        ws.copy_pack_templates(force=bool(args.force)) if with_templates else []
    )

    config = ws.load_config()
    state = ws.load_state()
    manifest = get_pack(config.active_pack.pack_id, workspace_root=ws.root)

    warnings: list[CliMessage] = []
    if config.locale not in manifest.supported_locales:
        warnings.append(
            CliMessage(
                code="LOCALE_MISMATCH",
                message=(
                    f"Workspace locale {config.locale!r} is not in pack "
                    f"{manifest.pack_id!r} supported_locales {manifest.supported_locales}."
                ),
                remediation=(
                    f"Use '--locale {manifest.supported_locales[0]}' or switch packs via "
                    "'ri pack enable <pack_id>'."
                ),
            )
        )

    from pathlib import Path

    first_stage = state.pack_stage.current_stage if state.pack_stage else None
    ws_dir_arg: str | None = None
    if ws.root != Path.cwd().resolve():
        ws_dir_arg = str(target_dir) if target_dir and str(target_dir) != "." else str(ws.root)
    next_steps = _build_next_steps(
        config.active_pack.pack_id,
        locale=config.locale,
        first_stage=first_stage,
        workspace_dir=ws_dir_arg,
    )
    gates_dict = state.capability_gates.as_status_dict()

    human_text: str | None = None
    if not as_json:
        lines = [
            f"[OK] ri init ({config.workspace_id})",
            render_kv(
                [
                    ("workspace_root", str(ws.root)),
                    ("title", config.title),
                    ("locale", config.locale),
                    ("pack", f"{config.active_pack.pack_id} v{config.active_pack.pack_version}"),
                    ("rules_file", config.active_pack.rules_file),
                    ("pack_stage", first_stage or "-"),
                    ("skill_mode", config.skill_distribution_mode),
                ]
            ),
            "  Capability Gates:",
            render_gates_table(gates_dict, indent="    "),
        ]
        if copied_templates:
            lines.append("  Copied Templates:")
            for rel in copied_templates:
                lines.append(f"    - {rel}")
        lines.append("  Next Steps:")
        for idx, step in enumerate(next_steps, start=1):
            lines.append(f"    {idx}. {step}")
        human_text = "\n".join(lines)

    return emit_result(
        "ri init",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=config.workspace_id,
        locale=config.locale,
        capability_gates=gates_dict,
        warnings=warnings,
        human_text=human_text,
        quiet=quiet,
        data={
            "workspace_root": str(ws.root),
            "workspace_id": config.workspace_id,
            "title": config.title,
            "locale": config.locale,
            "active_pack": config.active_pack.model_dump(mode="json"),
            "pack_stage": (
                state.pack_stage.model_dump(mode="json") if state.pack_stage is not None else None
            ),
            "skill_distribution_mode": config.skill_distribution_mode,
            "copied_templates": copied_templates,
            "next_steps": next_steps,
        },
    )


_PACK_CG5_SKILL: dict[str, str] = {
    "tubitak-2209a": "tubitak-2209a-prepare-proposal",
    "literature-review": "literature-review-run-prisma",
    "journal-article": "journal-article-prepare-manuscript",
    "thesis": "thesis-prepare-dissertation",
    "grant-proposal": "grant-proposal-prepare-application",
}


def _resolve_cg5_skill(pack_id: str, stage_label: str) -> str:
    if pack_id == "tubitak-2209a" and stage_label in {"final_report", "final-report"}:
        return "tubitak-2209a-prepare-final-report"
    return _PACK_CG5_SKILL.get(pack_id, "audit-and-review-research")


def _build_status_next_actions(
    gates_dict: dict[str, str],
    *,
    live_counts: dict[str, int],
    pack_id: str,
    stage_label: str,
    locale: str,
) -> list[dict[str, Any]]:
    """Build prioritized deterministic next actions for ``ri status`` and ``ri status --next``."""
    done_states = {"passed", "waived_with_human_approval"}
    is_tr = locale == "tr"
    actions: list[dict[str, Any]] = []

    def _add(gate: str, reason_tr: str, reason_en: str, command: str, skill: str) -> None:
        actions.append(
            {
                "priority": len(actions) + 1,
                "gate": gate,
                "reason": reason_tr if is_tr else reason_en,
                "command": command,
                "skill": skill,
            }
        )

    if gates_dict.get("CG1_WORKSPACE_VALID") not in done_states:
        _add(
            "CG1_WORKSPACE_VALID",
            "Çalışma alanı yapılandırması veya durum şeması doğrulama/onarım gerektiriyor.",
            "Workspace configuration or workflow state requires validation/repair.",
            "ri doctor --fix --json",
            "init-research-workspace",
        )

    if gates_dict.get("CG2_SOURCES_VERIFIED") not in done_states:
        if live_counts.get("catalog_sources", 0) > 0:
            _add(
                "CG2_SOURCES_VERIFIED",
                "Katalogdaki kaynaklar Layer A doğrulamasından geçmelidir.",
                "Catalog sources require Layer A bibliographic and retraction verification.",
                "ri verify catalog --json",
                "verify-academic-sources",
            )
        else:
            query_ph = "<konu>" if is_tr else "<topic>"
            _add(
                "CG2_SOURCES_VERIFIED",
                "Katalog boş; önce akademik literatür tarayıp aday kaynakları kaydedin.",
                "Catalog is empty; discover and save candidate literature first.",
                f'ri discover search "{query_ph}" --save --json',
                "discover-academic-sources",
            )

    if gates_dict.get("CG3_EVIDENCE_LINKED") not in done_states:
        if live_counts.get("evidence_units", 0) == 0:
            _add(
                "CG3_EVIDENCE_LINKED",
                "Henüz çapalı kanıt birimi yok; PDF/JATS tam metni ayrıştırıp kanıt ekleyin.",
                "No anchored evidence units yet; ingest PDF/JATS full text and add evidence.",
                "ri ingest pdf <file.pdf> --source-id <src-id> --json",
                "extract-paper-evidence",
            )
        else:
            _add(
                "CG3_EVIDENCE_LINKED",
                "Mevcut kanıt birimlerinin kaynak çapalarını CG3 kapısıyla doğrulayın.",
                "Verify source-to-evidence anchoring for registered evidence units.",
                "ri check gates --gate CG3_EVIDENCE_LINKED --json",
                "extract-paper-evidence",
            )

    if gates_dict.get("CG4_CLAIMS_AUDITED") not in done_states:
        if live_counts.get("claims", 0) == 0:
            _add(
                "CG4_CLAIMS_AUDITED",
                "Henüz kayıtlı iddia yok; kanıtlara bağlı atomik iddialar kaydedin.",
                "No registered claims yet; synthesize evidence into linked atomic claims.",
                "ri claim add --input <claim.json> --json",
                "synthesize-literature-claims",
            )
        else:
            _add(
                "CG4_CLAIMS_AUDITED",
                "Kayıtlı iddialar için izole Layer B gerektirme denetimi hazırlanmalıdır.",
                "Registered claims require isolated Layer B entailment verification.",
                "ri audit prepare-entailment --json",
                "audit-and-review-research",
            )

    if gates_dict.get("CG5_PACK_VALIDATED") not in done_states:
        pack_cmd = (
            f"ri pack check --stage {stage_label} --strict --json"
            if stage_label and stage_label != "-"
            else "ri check all --strict --json"
        )
        _add(
            "CG5_PACK_VALIDATED",
            "Aktif Domain Pack kuralları, gizlilik taraması ve AI/ÜYZ beyanı doğrulanmalıdır.",
            "Active Domain Pack rules, privacy scan, and AI disclosure must be validated.",
            pack_cmd,
            _resolve_cg5_skill(pack_id, stage_label),
        )

    if not actions:
        _add(
            "READY",
            "Tüm CG1..CG5 kalite kapıları geçti; teslim öncesi tam strict denetimi çalıştırın.",
            "All CG1..CG5 capability gates passed; run final strict pre-submission audit.",
            "ri check all --strict --json",
            "audit-and-review-research",
        )

    return actions


def _status_next_step_hint(
    gates_dict: dict[str, str],
    *,
    live_counts: dict[str, int],
    stage_label: str,
    locale: str,
) -> str | None:
    """Return a crisp 1-line next-step command pointer when any CG1..CG5 gate is pending/failed."""
    done_states = {"passed", "waived_with_human_approval"}
    if gates_dict.get("CG1_WORKSPACE_VALID") not in done_states:
        return "ri doctor --fix"
    if gates_dict.get("CG2_SOURCES_VERIFIED") not in done_states:
        if live_counts.get("catalog_sources", 0) > 0:
            return "ri verify catalog --json"
        query_ph = "<konu>" if locale == "tr" else "<topic>"
        return f'ri discover search "{query_ph}" --save --json'
    if gates_dict.get("CG3_EVIDENCE_LINKED") not in done_states:
        return "ri ingest pdf <file.pdf> --source-id <src-id> --json"
    if gates_dict.get("CG4_CLAIMS_AUDITED") not in done_states:
        return "ri audit prepare-entailment --json"
    if gates_dict.get("CG5_PACK_VALIDATED") not in done_states:
        if stage_label and stage_label != "-":
            return f"ri pack check --stage {stage_label} --strict --json"
        return "ri check all --strict --json"
    return None


def handle_status(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.core.cli_envelope import (
        emit_result,
        render_gates_table,
        render_kv,
        render_table,
    )
    from research_intel.core.cli_helpers import open_workspace_and_config
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    next_only = bool(getattr(args, "next", False))
    ws, config, err_code = open_workspace_and_config(args, "ri status")
    if err_code is not None or ws is None or config is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    try:
        state = ws.load_state()
        catalog = ws.load_catalog()
    except (FileNotFoundError, ValidationError, ValueError) as exc:
        return emit_result(
            "ri status",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=config.workspace_id,
            locale=config.locale,
            errors=[
                CliMessage(
                    code="WORKSPACE_SCHEMA_ERROR",
                    message=str(exc),
                    remediation="Run 'ri doctor --fix' to inspect or repair workspace files.",
                )
            ],
        )

    live_counts = {
        "catalog_sources": len(catalog.sources),
        "evidence_units": ws.count_evidence(),
        "claims": ws.count_claims(),
        "provenance_events": ws.count_provenance(),
    }
    gates_dict = state.capability_gates.as_status_dict()
    stage_label = state.pack_stage.current_stage if state.pack_stage else "-"
    next_actions = _build_status_next_actions(
        gates_dict,
        live_counts=live_counts,
        pack_id=config.active_pack.pack_id,
        stage_label=stage_label,
        locale=config.locale,
    )
    top_action = next_actions[0] if next_actions else None

    human_text: str | None = None
    if not as_json:
        if next_only and top_action is not None:
            human_text = "\n".join(
                [
                    f"[NEXT] ri status ({config.workspace_id})",
                    render_kv(
                        [
                            ("priority", top_action["priority"]),
                            ("gate", top_action["gate"]),
                            ("skill", top_action["skill"]),
                            ("reason", top_action["reason"]),
                            ("command", top_action["command"]),
                        ]
                    ),
                ]
            )
        else:
            lines = [
                f"[OK] ri status ({config.workspace_id})",
                render_kv(
                    [
                        ("workspace_root", str(ws.root)),
                        ("title", config.title),
                        ("locale / type", f"{config.locale} / {config.project_type}"),
                        (
                            "active_pack",
                            f"{config.active_pack.pack_id} ({config.active_pack.rules_file})",
                        ),
                        ("pack_stage", stage_label),
                        ("skill_mode", config.skill_distribution_mode),
                    ]
                ),
                "  Capability Gates (CG1..CG5):",
                render_gates_table(gates_dict, indent="    "),
                "  Live Counts:",
                render_table(
                    ["Store", "Count"],
                    [
                        ["Catalog sources", live_counts["catalog_sources"]],
                        ["Evidence units", live_counts["evidence_units"]],
                        ["Claims", live_counts["claims"]],
                        ["Provenance events", live_counts["provenance_events"]],
                    ],
                    indent="    ",
                ),
            ]
            next_hint = _status_next_step_hint(
                gates_dict,
                live_counts=live_counts,
                stage_label=stage_label,
                locale=config.locale,
            )
            if next_hint:
                lines.append(f"  Next Step: {next_hint}  (or run 'ri quickstart')")
            human_text = "\n".join(lines)

    status_data: dict[str, Any] = {
        "workspace_root": str(ws.root),
        "title": config.title,
        "project_type": config.project_type,
        "active_pack": config.active_pack.model_dump(mode="json"),
        "skill_distribution_mode": config.skill_distribution_mode,
        "pack_stage": (
            state.pack_stage.model_dump(mode="json") if state.pack_stage is not None else None
        ),
        "counters": state.counters.model_dump(mode="json"),
        "live_counts": live_counts,
        "next_actions": next_actions,
    }
    if next_only:
        status_data["next_action"] = top_action

    return emit_result(
        "ri status",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=config.workspace_id,
        locale=config.locale,
        capability_gates=gates_dict,
        human_text=human_text,
        quiet=quiet,
        data=status_data,
    )


def handle_doctor(args: argparse.Namespace) -> int:
    from research_intel.core.doctor import format_doctor_human, run_doctor

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    do_fix = bool(getattr(args, "fix", False))
    explicit_ws = getattr(args, "workspace", None)

    report = run_doctor(
        workspace=explicit_ws,
        fix=do_fix,
        initial_stdout_encoding=INITIAL_STDOUT_ENCODING,
    )
    if not report.core_schemas_available:
        return _emit_doctor_fallback(
            ok=report.ok,
            exit_code=report.exit_code,
            as_json=as_json,
            checks=report.checks,
            warnings=report.warnings,
            errors=report.errors,
            fixes_applied=report.fixes_applied,
        )

    from research_intel.core.cli_envelope import emit_result
    from research_intel.schemas.common import CliMessage, ExitCode, Locale

    warnings = [CliMessage(**w) for w in report.warnings]
    errors = [CliMessage(**e) for e in report.errors]
    human_text = None if as_json else format_doctor_human(report)
    resolved_locale = cast("Locale", report.locale) if report.locale in ("tr", "en") else None

    return emit_result(
        "ri doctor",
        ok=report.ok,
        exit_code=ExitCode.OK if report.ok else ExitCode.USAGE_ERROR,
        as_json=as_json,
        workspace_id=report.workspace_id,
        locale=resolved_locale,
        capability_gates=report.capability_gates,
        warnings=warnings,
        errors=errors,
        human_text=human_text,
        quiet=quiet,
        data={
            "engine_version": report.engine_version,
            "checks": report.checks,
            "fixes_applied": report.fixes_applied,
        },
    )


def handle_quickstart(args: argparse.Namespace) -> int:
    """Display guided non-interactive workflow steps tailored to workspace & Domain Pack."""
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.quickstart import format_quickstart_human, run_quickstart
    from research_intel.schemas.common import CliMessage, ExitCode, Locale

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))

    report = run_quickstart(
        workspace=getattr(args, "workspace", None),
        pack=getattr(args, "pack", None),
        locale=getattr(args, "locale", None),
    )
    if not report.ok:
        return emit_result(
            "ri quickstart",
            ok=False,
            exit_code=ExitCode(report.exit_code),
            as_json=as_json,
            errors=[CliMessage(**e) for e in report.errors],
        )

    human_text = None if as_json else format_quickstart_human(report)
    resolved_locale = cast("Locale", report.locale) if report.locale in ("tr", "en") else None
    return emit_result(
        "ri quickstart",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=report.workspace_id,
        locale=resolved_locale,
        capability_gates=report.capability_gates,
        human_text=human_text,
        quiet=quiet,
        data={
            "pack_id": report.pack_id,
            "display_name": report.display_name,
            "default_rules": report.default_rules,
            "locale": report.locale,
            "workspace_detected": report.workspace_detected,
            "workspace_root": report.workspace_root,
            "stages": report.stages,
            "current_stage": report.current_stage,
            "templates": report.templates,
            "steps": report.steps,
        },
    )


def handle_config_show(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import open_workspace_and_config
    from research_intel.schemas.common import ExitCode

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, config, err_code = open_workspace_and_config(args, "ri config show")
    if err_code is not None or ws is None or config is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    return emit_result(
        "ri config show",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=config.workspace_id,
        locale=config.locale,
        quiet=quiet,
        data=config.model_dump(mode="json"),
    )


def handle_config_set(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import open_workspace_and_config
    from research_intel.core.io_utils import load_structured_input
    from research_intel.schemas.common import CliMessage, ExitCode, utc_now_iso
    from research_intel.schemas.workspace import WorkspaceConfig

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, current, err_code = open_workspace_and_config(args, "ri config set")
    if err_code is not None or ws is None or current is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    try:
        updates = load_structured_input(args.input, args.stdin)
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri config set",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=current.workspace_id,
            locale=current.locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message=str(exc),
                    remediation="Provide a UTF-8 JSON/YAML file via '--input <file>' or '--stdin'.",
                )
            ],
        )

    if not isinstance(updates, dict) or not updates:
        return emit_result(
            "ri config set",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=current.workspace_id,
            locale=current.locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="Config update payload must be a non-empty JSON object.",
                    remediation="Pass a non-empty JSON object such as '{\"title\": \"...\"}'.",
                )
            ],
        )

    try:
        merged = _deep_merge(current.model_dump(mode="json"), updates)
    except ValueError as exc:
        return emit_result(
            "ri config set",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=current.workspace_id,
            locale=current.locale,
            errors=[
                CliMessage(
                    code="INVALID_CONFIG_KEY",
                    message=str(exc),
                    remediation="Use non-empty dotted keys such as 'pack_config.call_year'.",
                )
            ],
        )

    merged["updated_at"] = utc_now_iso()

    try:
        validated = WorkspaceConfig.model_validate(merged)
    except ValidationError as exc:
        return emit_result(
            "ri config set",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=current.workspace_id,
            locale=current.locale,
            errors=[
                CliMessage(
                    code="CONFIG_VALIDATION_ERROR",
                    message="Config update rejected by WorkspaceConfig schema; file not modified.",
                    remediation=(
                        "Run 'ri config show --json' to inspect valid WorkspaceConfig fields."
                    ),
                    details={"validation_errors": exc.errors(include_url=False)},
                )
            ],
        )

    ws.save_config(validated)
    return emit_result(
        "ri config set",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=validated.workspace_id,
        locale=validated.locale,
        quiet=quiet,
        data=validated.model_dump(mode="json"),
    )


def _make_config_missing_subcommand_handler(parser: argparse.ArgumentParser):
    def _handler(args: argparse.Namespace) -> int:
        from research_intel.core.cli_helpers import make_missing_subcommand_handler

        return make_missing_subcommand_handler(
            parser,
            "ri config",
            valid_subcommands=("show", "set"),
        )(args)

    return _handler


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``init``, ``status``, ``doctor``, ``config``, and ``quickstart`` commands."""
    p_init = subparsers.add_parser(
        "init",
        parents=[GLOBAL_PARENT_PARSER],
        help="Initialize a clean Research Intelligence workspace.",
    )
    p_init.add_argument("path", nargs="?", default=None, help="Target workspace directory.")
    p_init.add_argument("--pack", default=None, help="Domain pack ID (default: tubitak-2209a).")
    p_init.add_argument(
        "--pack-version",
        default=None,
        help="Domain pack semver (default: pack manifest version).",
    )
    p_init.add_argument("--rules-file", default=None, help="Pack rules file path override.")
    p_init.add_argument("--locale", choices=["tr", "en"], default=None, help="Primary locale.")
    p_init.add_argument("--title", default=None, help="Research project title.")
    p_init.add_argument("--workspace-id", default=None, help="Kebab-case workspace identifier.")
    p_init.add_argument("--project-type", default=None, help="Research project type enum.")
    p_init.add_argument(
        "--skill-mode",
        choices=["global", "local"],
        default=None,
        help="Skill distribution mode (default: global).",
    )
    p_init.add_argument("--input", default=None, help="UTF-8 JSON/YAML init payload file.")
    p_init.add_argument("--stdin", action="store_true", help="Read UTF-8 JSON payload from stdin.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing workspace.json.")
    p_init.add_argument(
        "--with-templates",
        action="store_true",
        help="Copy starter templates from the selected Domain Pack into outputs/.",
    )
    p_init.set_defaults(handler=handle_init)

    p_status = subparsers.add_parser(
        "status",
        parents=[GLOBAL_PARENT_PARSER],
        help="Show workspace metadata, capability gates (CG1..CG5), and live counters.",
    )
    p_status.add_argument(
        "--next",
        action="store_true",
        help="Show the single highest-priority deterministic next action for this workspace.",
    )
    p_status.set_defaults(handler=handle_status)

    p_doctor = subparsers.add_parser(
        "doctor",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Verify Python runtime, MIT-clean dependencies, tools, UTF-8 stdio, "
            "and workspace schemas."
        ),
    )
    p_doctor.add_argument(
        "--fix",
        action="store_true",
        help=(
            "Safely repair missing workspace directories, .gitignore, .gitattributes, "
            "and rules_file."
        ),
    )
    p_doctor.set_defaults(handler=handle_doctor)

    p_quickstart = subparsers.add_parser(
        "quickstart",
        parents=[GLOBAL_PARENT_PARSER],
        help="Show guided next steps for the active workspace or selected Domain Pack.",
    )
    p_quickstart.add_argument(
        "--pack",
        default=None,
        help=(
            "Optional Domain Pack ID to display guidance for "
            "(defaults to active pack, journal-article for en, or tubitak-2209a for tr)."
        ),
    )
    p_quickstart.add_argument(
        "--locale",
        choices=["tr", "en"],
        default=None,
        help="Language for guided steps (defaults to active workspace locale or tr).",
    )
    p_quickstart.set_defaults(handler=handle_quickstart)

    p_config = subparsers.add_parser(
        "config",
        parents=[GLOBAL_PARENT_PARSER],
        help="Inspect or safely update workspace.json.",
    )
    p_config.set_defaults(handler=_make_config_missing_subcommand_handler(p_config))
    cfg_sub = p_config.add_subparsers(dest="config_action", metavar="<show|set>")

    p_cfg_show = cfg_sub.add_parser(
        "show",
        parents=[GLOBAL_PARENT_PARSER],
        help="Show validated workspace.json.",
    )
    p_cfg_show.set_defaults(handler=handle_config_show)

    p_cfg_set = cfg_sub.add_parser(
        "set",
        parents=[GLOBAL_PARENT_PARSER],
        help="Apply schema-validated updates to workspace.json via --input or --stdin.",
    )
    p_cfg_set.add_argument("--input", default=None, help="UTF-8 JSON/YAML update file.")
    p_cfg_set.add_argument(
        "--stdin", action="store_true", help="Read UTF-8 JSON update payload from stdin."
    )
    p_cfg_set.set_defaults(handler=handle_config_set)
