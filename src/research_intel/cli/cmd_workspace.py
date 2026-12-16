"""Core workspace CLI commands: ``ri init``, ``ri status``, ``ri doctor``, ``ri config``."""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from research_intel import __version__
from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result
from research_intel.core.io_utils import load_structured_input, read_text_utf8
from research_intel.core.provenance import load_events
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import CliMessage, ExitCode, utc_now_iso
from research_intel.schemas.workspace import WorkspaceConfig

_CORE_DISTRIBUTIONS: tuple[tuple[str, str], ...] = (
    ("pydantic", "pydantic"),
    ("httpx", "httpx"),
    ("pypdfium2", "pypdfium2"),
    ("pdfplumber", "pdfplumber"),
    ("python-docx", "docx"),
    ("openpyxl", "openpyxl"),
    ("scipy", "scipy"),
    ("numpy", "numpy"),
    ("matplotlib", "matplotlib"),
    ("pypdf", "pypdf"),
    ("PyYAML", "yaml"),
)

_FORBIDDEN_MODULES: tuple[tuple[str, str], ...] = (
    ("fitz", "PyMuPDF (AGPL-3.0) is forbidden in MIT-clean core"),
    ("magic_pdf", "MinerU (non-OSI commercial-threshold license) is forbidden in core"),
    ("mineru", "MinerU (non-OSI commercial-threshold license) is forbidden in core"),
)


def _deep_merge(target: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    merged = dict(target)
    for raw_key, value in updates.items():
        if "." in raw_key:
            parts = [p for p in raw_key.split(".") if p]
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


def handle_init(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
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
                errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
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
                    )
                ],
            )
        payload = loaded

    target_dir = args.path or payload.get("path") or getattr(args, "workspace", None) or "."
    pack_id = args.pack or payload.get("pack_id") or payload.get("pack") or "tubitak-2209a"
    locale = args.locale or payload.get("locale") or "tr"
    title = args.title or payload.get("title") or "Research Intelligence Project"
    workspace_id = args.workspace_id or payload.get("workspace_id")
    project_type = args.project_type or payload.get("project_type") or "empirical_study"
    pack_version = args.pack_version or payload.get("pack_version") or "1.0.0"
    rules_file = args.rules_file or payload.get("rules_file")
    skill_mode = args.skill_mode or payload.get("skill_distribution_mode") or "global"
    pack_config = payload.get("pack_config") if isinstance(payload.get("pack_config"), dict) else {}

    try:
        ws = Workspace.init_workspace(
            target_dir,
            pack_id=pack_id,
            locale=locale,
            title=title,
            workspace_id=workspace_id,
            project_type=project_type,
            pack_version=pack_version,
            rules_file=rules_file,
            skill_distribution_mode=skill_mode,
            pack_config=pack_config,
            force=bool(args.force),
        )
    except (FileExistsError, ValidationError, ValueError) as exc:
        return emit_result(
            "ri init",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="INIT_FAILED", message=str(exc))],
        )

    config = ws.load_config()
    state = ws.load_state()
    return emit_result(
        "ri init",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=config.workspace_id,
        locale=config.locale,
        capability_gates=state.capability_gates.as_status_dict(),
        data={
            "workspace_root": str(ws.root),
            "workspace_id": config.workspace_id,
            "title": config.title,
            "locale": config.locale,
            "active_pack": config.active_pack.model_dump(mode="json"),
            "skill_distribution_mode": config.skill_distribution_mode,
        },
    )


def handle_status(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        ws = Workspace.open(getattr(args, "workspace", None))
    except FileNotFoundError as exc:
        return emit_result(
            "ri status",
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

    try:
        config = ws.load_config()
        state = ws.load_state()
        catalog = ws.load_catalog()
    except (FileNotFoundError, ValidationError, ValueError) as exc:
        return emit_result(
            "ri status",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_SCHEMA_ERROR", message=str(exc))],
        )

    return emit_result(
        "ri status",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=config.workspace_id,
        locale=config.locale,
        capability_gates=state.capability_gates.as_status_dict(),
        data={
            "workspace_root": str(ws.root),
            "title": config.title,
            "project_type": config.project_type,
            "active_pack": config.active_pack.model_dump(mode="json"),
            "skill_distribution_mode": config.skill_distribution_mode,
            "pack_stage": (
                state.pack_stage.model_dump(mode="json") if state.pack_stage is not None else None
            ),
            "counters": state.counters.model_dump(mode="json"),
            "live_counts": {
                "catalog_sources": len(catalog.sources),
                "evidence_units": ws.count_evidence(),
                "claims": ws.count_claims(),
                "provenance_events": ws.count_provenance(),
            },
        },
    )


def handle_doctor(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    checks: dict[str, Any] = {}
    warnings: list[CliMessage] = []
    errors: list[CliMessage] = []

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 11)
    checks["python"] = {"version": py_ver, "ok": py_ok}
    if not py_ok:
        errors.append(
            CliMessage(code="PYTHON_TOO_OLD", message=f"Python >=3.11 required, found {py_ver}.")
        )

    dep_status: dict[str, dict[str, Any]] = {}
    missing_deps: list[str] = []
    for dist_name, mod_name in _CORE_DISTRIBUTIONS:
        present = importlib.util.find_spec(mod_name) is not None
        version: str | None = None
        if present:
            try:
                version = importlib.metadata.version(dist_name)
            except importlib.metadata.PackageNotFoundError:
                version = "installed"
        else:
            missing_deps.append(dist_name)
        dep_status[dist_name] = {"installed": present, "version": version}
    checks["dependencies"] = dep_status
    if missing_deps:
        errors.append(
            CliMessage(
                code="MISSING_DEPENDENCIES",
                message=f"Missing core dependencies: {', '.join(missing_deps)}",
                remediation="Run 'uv sync --group dev'.",
            )
        )

    forbidden_found: list[str] = []
    for mod_name, reason in _FORBIDDEN_MODULES:
        if importlib.util.find_spec(mod_name) is not None:
            forbidden_found.append(mod_name)
            warnings.append(CliMessage(code="FORBIDDEN_DEPENDENCY", message=reason))
    checks["license_hygiene"] = {"ok": not forbidden_found, "forbidden_found": forbidden_found}

    stdout_enc = getattr(sys.stdout, "encoding", "") or ""
    utf8_ok = "utf" in stdout_enc.lower()
    checks["utf8_stdio"] = {"encoding": stdout_enc, "ok": utf8_ok}
    if not utf8_ok:
        warnings.append(
            CliMessage(
                code="NON_UTF8_STDIO",
                message=f"stdout encoding is {stdout_enc!r} instead of UTF-8.",
            )
        )

    ws_id: str | None = None
    locale = None
    gates: dict[str, str] | None = None

    explicit_ws = getattr(args, "workspace", None)
    ws_root = Workspace.find_root(explicit_ws) if explicit_ws is None else (
        Path(explicit_ws).resolve()
        if (Path(explicit_ws).resolve() / "workspace.json").is_file()
        else Workspace.find_root(explicit_ws)
    )

    if explicit_ws is not None and ws_root is None:
        errors.append(
            CliMessage(
                code="WORKSPACE_NOT_FOUND",
                message=f"Explicit --workspace path has no workspace.json: {explicit_ws}",
            )
        )
    elif ws_root is not None:
        ws = Workspace(ws_root)
        ws_checks: dict[str, Any] = {"root": str(ws.root)}
        try:
            config = ws.load_config()
            ws_id = config.workspace_id
            locale = config.locale
            ws_checks["workspace_json"] = {"ok": True}
        except (ValidationError, ValueError, FileNotFoundError) as exc:
            ws_checks["workspace_json"] = {"ok": False, "error": str(exc)}
            errors.append(CliMessage(code="INVALID_WORKSPACE_JSON", message=str(exc)))

        try:
            state = ws.load_state()
            gates = state.capability_gates.as_status_dict()
            ws_checks["workflow_state"] = {"ok": True}
        except (ValidationError, ValueError, FileNotFoundError) as exc:
            ws_checks["workflow_state"] = {"ok": False, "error": str(exc)}
            errors.append(CliMessage(code="INVALID_WORKFLOW_STATE", message=str(exc)))

        try:
            ws.load_catalog()
            ws_checks["catalog"] = {"ok": True}
        except (ValidationError, ValueError) as exc:
            ws_checks["catalog"] = {"ok": False, "error": str(exc)}
            errors.append(CliMessage(code="INVALID_CATALOG", message=str(exc)))

        try:
            events = load_events(ws)
            ws_checks["provenance"] = {"ok": True, "events": len(events)}
        except (ValidationError, ValueError) as exc:
            ws_checks["provenance"] = {"ok": False, "error": str(exc)}
            errors.append(CliMessage(code="INVALID_PROVENANCE", message=str(exc)))

        gitignore_path = ws.root / ".gitignore"
        gi_ok = gitignore_path.is_file() and ".research/" in read_text_utf8(gitignore_path)
        ws_checks["gitignore_research_isolated"] = gi_ok
        if not gi_ok:
            warnings.append(
                CliMessage(
                    code="MISSING_RESEARCH_GITIGNORE",
                    message="Workspace .gitignore does not explicitly ignore '.research/'.",
                )
            )
        checks["workspace"] = ws_checks
    else:
        checks["workspace"] = {"present": False}

    ok = len(errors) == 0
    return emit_result(
        "ri doctor",
        ok=ok,
        exit_code=ExitCode.OK if ok else ExitCode.USAGE_ERROR,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=warnings,
        errors=errors,
        data={"engine_version": __version__, "checks": checks},
    )


def handle_config_show(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        ws = Workspace.open(getattr(args, "workspace", None))
        config = ws.load_config()
    except (FileNotFoundError, ValidationError, ValueError) as exc:
        return emit_result(
            "ri config show",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="CONFIG_LOAD_ERROR", message=str(exc))],
        )

    return emit_result(
        "ri config show",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=config.workspace_id,
        locale=config.locale,
        data=config.model_dump(mode="json"),
    )


def handle_config_set(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        ws = Workspace.open(getattr(args, "workspace", None))
        current = ws.load_config()
    except (FileNotFoundError, ValidationError, ValueError) as exc:
        return emit_result(
            "ri config set",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="CONFIG_LOAD_ERROR", message=str(exc))],
        )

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
            errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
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
                )
            ],
        )

    merged = _deep_merge(current.model_dump(mode="json"), updates)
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
        data=validated.model_dump(mode="json"),
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``init``, ``status``, ``doctor``, and ``config`` commands."""
    p_init = subparsers.add_parser(
        "init",
        parents=[GLOBAL_PARENT_PARSER],
        help="Initialize a clean v2.0 Research Intelligence workspace.",
    )
    p_init.add_argument("path", nargs="?", default=None, help="Target workspace directory.")
    p_init.add_argument("--pack", default=None, help="Domain pack ID (default: tubitak-2209a).")
    p_init.add_argument("--pack-version", default=None, help="Domain pack semver (default: 1.0.0).")
    p_init.add_argument("--rules-file", default=None, help="Pack rules file path.")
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
    p_init.set_defaults(handler=handle_init)

    p_status = subparsers.add_parser(
        "status",
        parents=[GLOBAL_PARENT_PARSER],
        help="Show workspace metadata, capability gates (CG1..CG5), and live counters.",
    )
    p_status.set_defaults(handler=handle_status)

    p_doctor = subparsers.add_parser(
        "doctor",
        parents=[GLOBAL_PARENT_PARSER],
        help="Verify Python runtime, MIT-clean dependencies, UTF-8 stdio, and workspace schemas.",
    )
    p_doctor.set_defaults(handler=handle_doctor)

    p_config = subparsers.add_parser(
        "config",
        parents=[GLOBAL_PARENT_PARSER],
        help="Inspect or safely update workspace.json.",
    )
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
