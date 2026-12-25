"""Core workspace CLI commands: ``ri init``, ``ri status``, ``ri doctor``, ``ri config``,
``ri quickstart``.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, cast

from research_intel import __version__
from research_intel.cli.app import GLOBAL_PARENT_PARSER, INITIAL_STDOUT_ENCODING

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

# Optional extras declared in pyproject.toml.
_OPTIONAL_EXTRAS: tuple[tuple[str, str, str], ...] = (
    ("parse", "docling", "docling"),
    ("semantic", "sqlite-vec", "sqlite_vec"),
    ("eval", "inspect-ai", "inspect_ai"),
    ("batch", "prefect", "prefect"),
)

# Full 10-entry forbidden dependency blocklist matching adapters/ci_gates.py (CI-G8 / ADR-011).
_FORBIDDEN_MODULES: tuple[tuple[str, str, str], ...] = (
    ("pymupdf", "fitz", "PyMuPDF (AGPL-3.0) is forbidden in MIT-clean core"),
    ("fitz", "fitz", "PyMuPDF/fitz (AGPL-3.0) is forbidden in MIT-clean core"),
    ("mineru", "mineru", "MinerU (non-OSI commercial-threshold license) is forbidden in core"),
    ("magic-pdf", "magic_pdf", "MinerU/magic-pdf is forbidden in MIT-clean core"),
    ("marker-pdf", "marker", "marker-pdf (GPL-3.0) is forbidden in MIT-clean core"),
    ("langgraph", "langgraph", "LangGraph agent framework is forbidden in zero-framework core"),
    ("crewai", "crewai", "CrewAI agent framework is forbidden in zero-framework core"),
    ("langchain", "langchain", "LangChain framework is forbidden in zero-framework core"),
    ("autogen", "autogen", "AutoGen framework is forbidden in zero-framework core"),
    ("pyautogen", "autogen", "pyautogen framework is forbidden in zero-framework core"),
)

_API_KEY_ENV_VARS: tuple[str, ...] = (
    "OPENALEX_API_KEY",
    "CROSSREF_MAILTO",
    "S2_API_KEY",
    "ZOTERO_API_KEY",
    "RI_MCP_AUTH_TOKEN",
)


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


def _build_next_steps(
    pack_id: str,
    *,
    locale: str = "tr",
    first_stage: str | None = None,
    workspace_dir: str | None = None,
) -> list[str]:
    ws_flag = f" --workspace {workspace_dir}" if workspace_dir else ""
    stage_flag = f" --stage {first_stage}" if first_stage else ""
    if pack_id == "literature-review":
        query_ph = "<konu>" if locale == "tr" else "<topic>"
        return [
            f"ri status{ws_flag}",
            f'ri discover search "{query_ph}" --save{ws_flag} --json',
            f"ri verify catalog{ws_flag} --json",
            f"ri screen prepare --stage title_abstract --slot a{ws_flag} --json",
            f"ri export prisma-flow --format both --locale {locale}{ws_flag} --json",
            f"ri pack check{stage_flag}{ws_flag}",
        ]
    if locale == "tr":
        return [
            f"ri status{ws_flag}",
            f'ri discover search "<konu>" --save{ws_flag} --json',
            f"ri verify catalog{ws_flag} --json",
            f"ri pack check{stage_flag}{ws_flag}",
        ]
    return [
        f"ri status{ws_flag}",
        f'ri discover search "<topic>" --save{ws_flag} --json',
        f"ri verify catalog{ws_flag} --json",
        f"ri pack check{stage_flag}{ws_flag}",
    ]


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
    manifest = get_pack(config.active_pack.pack_id)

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

    first_stage = state.pack_stage.current_stage if state.pack_stage else None
    next_steps = _build_next_steps(
        config.active_pack.pack_id,
        locale=config.locale,
        first_stage=first_stage,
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

    human_text: str | None = None
    if not as_json:
        stage_label = state.pack_stage.current_stage if state.pack_stage else "-"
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
        human_text = "\n".join(lines)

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
            "live_counts": live_counts,
        },
    )


def _check_dist_or_module(dist_name: str, mod_name: str) -> tuple[bool, str | None]:
    present = importlib.util.find_spec(mod_name) is not None
    version: str | None = None
    if present:
        try:
            version = importlib.metadata.version(dist_name)
        except importlib.metadata.PackageNotFoundError:
            version = "installed"
    else:
        try:
            version = importlib.metadata.version(dist_name)
            present = True
        except importlib.metadata.PackageNotFoundError:
            pass
    return present, version


def _safe_console_cp() -> int | None:
    try:
        from research_intel.core.cli_helpers import get_console_output_cp

        return get_console_output_cp()
    except Exception:  # noqa: BLE001
        return None


def _emit_doctor_fallback(
    *,
    ok: bool,
    exit_code: int,
    as_json: bool,
    checks: dict[str, Any],
    warnings: list[dict[str, Any]],
    errors: list[dict[str, Any]],
    fixes_applied: list[str],
) -> int:
    """Stdlib-only output fallback when pydantic/core schemas are not installed."""
    if as_json:
        payload = {
            "schema_version": "2.0.0",
            "command": "ri doctor",
            "ok": ok,
            "exit_code": exit_code,
            "workspace_id": None,
            "locale": None,
            "capability_gates": None,
            "data": {
                "engine_version": __version__,
                "checks": checks,
                "fixes_applied": fixes_applied,
            },
            "warnings": warnings,
            "errors": errors,
            "provenance_event_id": None,
            "telemetry": {},
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stdout)
        sys.stdout.flush()
    else:
        status_label = "OK" if ok else f"ERROR ({exit_code})"
        print(f"[{status_label}] ri doctor (engine {__version__})", file=sys.stdout)
        for w in warnings:
            print(f"  [WARN {w['code']}] {w['message']}", file=sys.stdout)
            if w.get("remediation"):
                print(f"    -> Remediation: {w['remediation']}", file=sys.stdout)
        sys.stdout.flush()
        for e in errors:
            print(f"  [ERR {e['code']}] {e['message']}", file=sys.stderr)
            if e.get("remediation"):
                print(f"    -> Remediation: {e['remediation']}", file=sys.stderr)
        sys.stderr.flush()
    return exit_code


def handle_doctor(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    do_fix = bool(getattr(args, "fix", False))
    checks: dict[str, Any] = {}
    raw_warnings: list[dict[str, Any]] = []
    raw_errors: list[dict[str, Any]] = []
    fixes_applied: list[str] = []

    # 1. Python version check
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 11)
    checks["python"] = {"version": py_ver, "ok": py_ok}
    if not py_ok:
        raw_errors.append(
            {
                "code": "PYTHON_TOO_OLD",
                "message": f"Python >=3.11 required, found {py_ver}.",
                "remediation": "Install Python 3.11+ and recreate the virtual environment.",
            }
        )

    # 2. Core 11 dependencies
    dep_status: dict[str, dict[str, Any]] = {}
    missing_deps: list[str] = []
    for dist_name, mod_name in _CORE_DISTRIBUTIONS:
        present, version = _check_dist_or_module(dist_name, mod_name)
        if not present:
            missing_deps.append(dist_name)
        dep_status[dist_name] = {"installed": present, "version": version}
    checks["dependencies"] = dep_status
    if missing_deps:
        raw_errors.append(
            {
                "code": "MISSING_DEPENDENCIES",
                "message": f"Missing core dependencies: {', '.join(missing_deps)}",
                "remediation": "Run 'uv sync --group dev' (or 'pip install -e .').",
            }
        )

    # 3. Optional extras (including Python 3.14 docling compatibility note)
    extras_status: dict[str, dict[str, Any]] = {}
    for extra_name, dist_name, mod_name in _OPTIONAL_EXTRAS:
        present, version = _check_dist_or_module(dist_name, mod_name)
        note: str | None = None
        if extra_name == "parse" and sys.version_info >= (3, 14) and not present:
            note = "docling is gated to python_version < 3.14; core PDF Tier 1 works natively."
        extras_status[extra_name] = {
            "package": dist_name,
            "installed": present,
            "version": version,
            "note": note,
        }
    checks["optional_extras"] = extras_status

    # 4. License hygiene (full 10/10 forbidden dependency list)
    forbidden_found: list[str] = []
    seen_forbidden: set[str] = set()
    for dist_name, mod_name, reason in _FORBIDDEN_MODULES:
        present, _ = _check_dist_or_module(dist_name, mod_name)
        if present and dist_name not in seen_forbidden:
            seen_forbidden.add(dist_name)
            forbidden_found.append(dist_name)
            raw_warnings.append(
                {
                    "code": "FORBIDDEN_DEPENDENCY",
                    "message": reason,
                    "remediation": f"Remove forbidden package '{dist_name}' from this environment.",
                }
            )
    checks["license_hygiene"] = {
        "ok": not forbidden_found,
        "checked_count": len(_FORBIDDEN_MODULES),
        "forbidden_found": forbidden_found,
    }

    # 5. Real UTF-8 stdio & Windows OEM console codepage diagnostics
    stdout_enc = getattr(sys.stdout, "encoding", "") or ""
    utf8_ok = "utf" in stdout_enc.lower()
    console_cp = _safe_console_cp()
    checks["utf8_stdio"] = {
        "encoding": stdout_enc,
        "initial_encoding": INITIAL_STDOUT_ENCODING or stdout_enc,
        "console_output_cp": console_cp,
        "ok": utf8_ok,
    }
    if not utf8_ok:
        raw_warnings.append(
            {
                "code": "NON_UTF8_STDIO",
                "message": f"stdout encoding is {stdout_enc!r} instead of UTF-8.",
                "remediation": "Set PYTHONUTF8=1 in your shell environment.",
            }
        )
    if sys.platform == "win32" and console_cp is not None and console_cp != 65001:
        raw_warnings.append(
            {
                "code": "NON_UTF8_CONSOLE_CP",
                "message": (
                    f"Windows console output codepage is CP{console_cp} (not CP65001 UTF-8); "
                    "Turkish characters may appear garbled in interactive terminals."
                ),
                "remediation": (
                    "Run 'chcp 65001' or set '$OutputEncoding = [Console]::OutputEncoding = "
                    "[Text.UTF8Encoding]::new()' in PowerShell 5.1."
                ),
            }
        )

    # 6. External tools (pure shutil.which - zero subprocess overhead)
    ext_tools: dict[str, dict[str, Any]] = {}
    for tool_name, candidates in (
        ("ri", ("ri",)),
        ("uv", ("uv",)),
        ("git", ("git",)),
        ("pandoc", ("pandoc",)),
        ("soffice", ("soffice", "libreoffice")),
        ("powershell", ("powershell", "pwsh")),
    ):
        found_path: str | None = None
        for cand in candidates:
            found_path = shutil.which(cand)
            if found_path:
                break
        ext_tools[tool_name] = {"available": found_path is not None, "path": found_path}
    checks["external_tools"] = ext_tools

    # 7. Environment API key presence (booleans ONLY - never values!)
    checks["api_env_keys"] = {
        name: bool((os.environ.get(name) or "").strip()) for name in _API_KEY_ENV_VARS
    }

    # 8. Global skills, compiled 3-host roles & installed packs diagnostics
    home_dir = Path.home()
    agents_skills_dir = home_dir / ".agents" / "skills"
    claude_skills_dir = home_dir / ".claude" / "skills"
    agents_count = (
        sum(1 for p in agents_skills_dir.iterdir() if p.is_dir())
        if agents_skills_dir.is_dir()
        else 0
    )
    claude_count = (
        sum(1 for p in claude_skills_dir.iterdir() if p.is_dir())
        if claude_skills_dir.is_dir()
        else 0
    )
    claude_roles_dir = home_dir / ".claude" / "agents"
    antigravity_roles_dir = home_dir / ".gemini" / "config" / "agents"
    codex_roles_dir = home_dir / ".codex" / "agents"
    claude_roles_count = (
        sum(1 for p in claude_roles_dir.iterdir() if p.is_file() and p.suffix == ".md")
        if claude_roles_dir.is_dir()
        else 0
    )
    antigravity_roles_count = (
        sum(1 for p in antigravity_roles_dir.iterdir() if p.is_file() and p.suffix == ".md")
        if antigravity_roles_dir.is_dir()
        else 0
    )
    codex_roles_count = (
        sum(1 for p in codex_roles_dir.iterdir() if p.is_file() and p.suffix == ".toml")
        if codex_roles_dir.is_dir()
        else 0
    )
    packs_count = 0
    packs_ids: list[str] = []
    try:
        from research_intel.packs.registry import list_packs

        manifests = list_packs()
        packs_ids = [m.pack_id for m in manifests]
        packs_count = len(packs_ids)
    except Exception:  # noqa: BLE001
        pass
    checks["skills_and_packs"] = {
        "packs_count": packs_count,
        "packs": packs_ids,
        "global_agents_skills_count": agents_count,
        "global_claude_skills_count": claude_count,
        "global_roles": {
            "claude_agents_dir": str(claude_roles_dir),
            "claude_roles_count": claude_roles_count,
            "antigravity_agents_dir": str(antigravity_roles_dir),
            "antigravity_roles_count": antigravity_roles_count,
            "codex_agents_dir": str(codex_roles_dir),
            "codex_roles_count": codex_roles_count,
            "all_hosts_present": (
                claude_roles_count > 0
                and antigravity_roles_count > 0
                and codex_roles_count > 0
            ),
        },
    }

    # 9. Workspace checks (and safe --fix repairs when requested)
    ws_id: str | None = None
    locale = None
    gates: dict[str, str] | None = None
    explicit_ws = getattr(args, "workspace", None)

    try:
        from pydantic import ValidationError

        from research_intel.core.cli_envelope import (
            emit_result,
            render_kv,
            render_table,
        )
        from research_intel.core.io_utils import read_text_utf8, write_text_utf8
        from research_intel.core.provenance import load_events, verify_provenance_chain
        from research_intel.core.security import PathEscapeError, resolve_safe_path
        from research_intel.core.workspace import (
            _WORKSPACE_GITATTRIBUTES,
            _WORKSPACE_GITIGNORE,
            Workspace,
        )
        from research_intel.schemas.common import CliMessage, ExitCode, utc_now_iso
        from research_intel.schemas.state import PackStageState
    except ImportError:
        ok = len(raw_errors) == 0
        return _emit_doctor_fallback(
            ok=ok,
            exit_code=0 if ok else 2,
            as_json=as_json,
            checks=checks,
            warnings=raw_warnings,
            errors=raw_errors,
            fixes_applied=fixes_applied,
        )

    ws_root = (
        Workspace.find_root(explicit_ws)
        if explicit_ws is None
        else (
            Path(explicit_ws).resolve()
            if (Path(explicit_ws).resolve() / "workspace.json").is_file()
            else Workspace.find_root(explicit_ws)
        )
    )

    if explicit_ws is not None and ws_root is None:
        raw_errors.append(
            {
                "code": "WORKSPACE_NOT_FOUND",
                "message": f"Explicit --workspace path has no workspace.json: {explicit_ws}",
                "remediation": "Verify '--workspace <dir>' or run 'ri init <dir>'.",
            }
        )
    elif ws_root is not None:
        ws = Workspace(ws_root)
        ws_checks: dict[str, Any] = {"root": str(ws.root)}

        # Safe --fix step A: recreate missing canonical & .research subdirectories
        required_dirs = (
            ws.state_dir,
            ws.sources_dir,
            ws.pdfs_dir,
            ws.knowledge_dir,
            ws.synthesis_dir,
            ws.analysis_dir,
            ws.outputs_dir,
            ws.logs_dir,
            ws.cache_dir,
            ws.entailment_dir,
            ws.research_dir / "screening",
            ws.research_dir / "citation_context",
            ws.research_dir / "drift",
            ws.traces_dir,
            ws.tmp_dir,
        )
        missing_dirs = [d for d in required_dirs if not d.is_dir()]
        if do_fix and missing_dirs:
            for d in missing_dirs:
                d.mkdir(parents=True, exist_ok=True)
                rel_d = d.relative_to(ws.root).as_posix()
                fixes_applied.append(f"Created missing directory: {rel_d}")
            missing_dirs = []
        ws_checks["research_subdirs_ok"] = len(missing_dirs) == 0
        if missing_dirs:
            raw_warnings.append(
                {
                    "code": "MISSING_WORKSPACE_DIRS",
                    "message": (
                        "Missing workspace directories: "
                        + ", ".join(d.relative_to(ws.root).as_posix() for d in missing_dirs)
                    ),
                    "remediation": "Run 'ri doctor --fix' to recreate missing directories safely.",
                }
            )

        config = None
        try:
            config = ws.load_config()
            ws_id = config.workspace_id
            locale = config.locale
            ws_checks["workspace_json"] = {"ok": True}
        except (ValidationError, ValueError, FileNotFoundError) as exc:
            ws_checks["workspace_json"] = {"ok": False, "error": str(exc)}
            raw_errors.append(
                {
                    "code": "INVALID_WORKSPACE_JSON",
                    "message": str(exc),
                    "remediation": "Fix syntax/schema errors in workspace.json.",
                }
            )

        # Safe --fix step B: verify & repair active_pack.rules_file (confined inside pack root)
        if config is not None:
            try:
                from research_intel.packs.registry import get_pack, pack_root

                manifest = get_pack(config.active_pack.pack_id)
                p_root = pack_root(manifest.pack_id)
                rules_escaped = False
                try:
                    rules_path = resolve_safe_path(p_root, config.active_pack.rules_file)
                    rules_ok = rules_path.is_file()
                except (PathEscapeError, ValueError):
                    rules_escaped = True
                    rules_ok = False
                if not rules_ok and do_fix:
                    default_path = resolve_safe_path(p_root, manifest.default_rules)
                    if default_path.is_file():
                        old_rules = config.active_pack.rules_file
                        config.active_pack.rules_file = manifest.default_rules
                        config.updated_at = utc_now_iso()
                        ws.save_config(config)
                        rules_ok = True
                        rules_escaped = False
                        fixes_applied.append(
                            f"Repaired active_pack.rules_file: {old_rules!r} "
                            f"-> {manifest.default_rules!r}"
                        )
                ws_checks["active_pack_rules"] = {
                    "ok": rules_ok,
                    "pack_id": config.active_pack.pack_id,
                    "rules_file": config.active_pack.rules_file,
                    "path_escape": rules_escaped,
                }
                if rules_escaped:
                    raw_errors.append(
                        {
                            "code": "PACK_RULES_PATH_ESCAPE",
                            "message": (
                                f"Configured rules_file {config.active_pack.rules_file!r} escapes "
                                f"pack directory {config.active_pack.pack_id!r}."
                            ),
                            "remediation": (
                                f"Run 'ri doctor --fix' to restore '{manifest.default_rules}'."
                            ),
                        }
                    )
                elif not rules_ok:
                    raw_warnings.append(
                        {
                            "code": "INVALID_PACK_RULES_FILE",
                            "message": (
                                f"Configured rules_file {config.active_pack.rules_file!r} was not "
                                f"found in pack {config.active_pack.pack_id!r}."
                            ),
                            "remediation": (
                                f"Run 'ri doctor --fix' to restore '{manifest.default_rules}'."
                            ),
                        }
                    )
            except (FileNotFoundError, ValueError) as exc:
                ws_checks["active_pack_rules"] = {"ok": False, "error": str(exc)}
                raw_warnings.append(
                    {
                        "code": "PACK_MANIFEST_UNAVAILABLE",
                        "message": str(exc),
                        "remediation": (
                            "Run 'ri pack list' and select a valid pack via "
                            "'ri pack enable <pack_id>'."
                        ),
                    }
                )

        try:
            state = ws.load_state()
            if (
                do_fix
                and config is not None
                and state.pack_stage is None
            ):
                try:
                    from research_intel.packs.registry import get_pack

                    manifest = get_pack(config.active_pack.pack_id)
                    if manifest.workflow_stages and manifest.workflow_stages.stages:
                        first_stage = manifest.workflow_stages.stages[0].id
                        state.pack_stage = PackStageState(
                            pack_id=manifest.pack_id,
                            current_stage=first_stage,
                            completed_stages=[],
                        )
                        state.updated_at = utc_now_iso()
                        ws.save_state(state)
                        fixes_applied.append(
                            f"Initialized state.pack_stage to {manifest.pack_id}:{first_stage}"
                        )
                except Exception:  # noqa: BLE001
                    pass
            gates = state.capability_gates.as_status_dict()
            ws_checks["workflow_state"] = {"ok": True}
        except (ValidationError, ValueError, FileNotFoundError) as exc:
            ws_checks["workflow_state"] = {"ok": False, "error": str(exc)}
            raw_errors.append(
                {
                    "code": "INVALID_WORKFLOW_STATE",
                    "message": str(exc),
                    "remediation": "Inspect state/workflow.json or re-run 'ri check gates'.",
                }
            )

        try:
            ws.load_catalog()
            ws_checks["catalog"] = {"ok": True}
        except (ValidationError, ValueError) as exc:
            ws_checks["catalog"] = {"ok": False, "error": str(exc)}
            raw_errors.append(
                {
                    "code": "INVALID_CATALOG",
                    "message": str(exc),
                    "remediation": "Validate sources/catalog.json against SourceCatalog schema.",
                }
            )

        try:
            events = load_events(ws)
            chain_rep = verify_provenance_chain(ws)
            ws_checks["provenance"] = {
                "ok": bool(chain_rep["ok"]),
                "events": len(events),
                "chain_ok": bool(chain_rep["ok"]),
                "chained_events": chain_rep["chained_events"],
                "legacy_unchained_events": chain_rep["legacy_unchained_events"],
            }
            for cerr in chain_rep["errors"]:
                raw_errors.append(
                    {
                        "code": str(cerr.get("code") or "PROVENANCE_CHAIN_ERROR"),
                        "message": str(cerr.get("message") or "Provenance hash-chain error."),
                        "remediation": cerr.get("remediation"),
                    }
                )
        except (ValidationError, ValueError) as exc:
            ws_checks["provenance"] = {"ok": False, "error": str(exc)}
            raw_errors.append(
                {
                    "code": "INVALID_PROVENANCE",
                    "message": str(exc),
                    "remediation": "Inspect logs/provenance.jsonl for malformed lines or secrets.",
                }
            )

        # Safe --fix step C: repair missing/incomplete .gitignore & .gitattributes
        gitignore_path = ws.root / ".gitignore"
        gi_ok = gitignore_path.is_file() and ".research/" in read_text_utf8(gitignore_path)
        if not gi_ok and do_fix:
            if gitignore_path.is_file():
                existing_gi = read_text_utf8(gitignore_path).rstrip("\n")
                write_text_utf8(
                    gitignore_path,
                    f"{existing_gi}\n\n# Research Intelligence disposable cache\n.research/\n",
                )
                fixes_applied.append("Appended '.research/' to existing .gitignore")
            else:
                write_text_utf8(gitignore_path, _WORKSPACE_GITIGNORE)
                fixes_applied.append("Created missing .gitignore with '.research/' isolation")
            gi_ok = True
        ws_checks["gitignore_research_isolated"] = gi_ok
        if not gi_ok:
            raw_warnings.append(
                {
                    "code": "MISSING_RESEARCH_GITIGNORE",
                    "message": "Workspace .gitignore does not explicitly ignore '.research/'.",
                    "remediation": "Run 'ri doctor --fix' to add '.research/' to .gitignore.",
                }
            )

        gitattributes_path = ws.root / ".gitattributes"
        ga_ok = gitattributes_path.is_file()
        if not ga_ok and do_fix:
            write_text_utf8(gitattributes_path, _WORKSPACE_GITATTRIBUTES)
            fixes_applied.append("Created missing .gitattributes (pure LF hygiene)")
            ga_ok = True
        ws_checks["gitattributes_present"] = ga_ok

        checks["workspace"] = ws_checks
    else:
        checks["workspace"] = {"present": False}

    warnings = [CliMessage(**w) for w in raw_warnings]
    errors = [CliMessage(**e) for e in raw_errors]
    ok = len(errors) == 0

    human_text: str | None = None
    if not as_json:
        status_label = "OK" if ok else f"ERROR ({int(ExitCode.USAGE_ERROR)})"
        lines = [
            f"[{status_label}] ri doctor (engine {__version__})",
            render_kv(
                [
                    ("python", f"{py_ver} ({'OK' if py_ok else 'FAIL'})"),
                    (
                        "core_deps",
                        f"{len(_CORE_DISTRIBUTIONS) - len(missing_deps)}/"
                        f"{len(_CORE_DISTRIBUTIONS)} installed",
                    ),
                    (
                        "license_hygiene",
                        f"{'OK' if not forbidden_found else 'WARN'} "
                        f"({len(_FORBIDDEN_MODULES)} checked)",
                    ),
                    (
                        "utf8_stdio",
                        f"{stdout_enc} (initial={INITIAL_STDOUT_ENCODING or stdout_enc}"
                        + (f", CP{console_cp}" if console_cp else "")
                        + ")",
                    ),
                    ("packs_discovered", f"{packs_count} ({', '.join(packs_ids) or 'none'})"),
                    ("global_skills", f".agents={agents_count}, .claude={claude_count}"),
                    (
                        "global_roles",
                        f"claude={claude_roles_count}, "
                        f"antigravity(~/.gemini/config/agents)={antigravity_roles_count}, "
                        f"codex={codex_roles_count}",
                    ),
                ]
            ),

            "  External Tools:",
            render_table(
                ["Tool", "Available", "Path"],
                [
                    [name, "yes" if info["available"] else "no", info["path"] or "-"]
                    for name, info in ext_tools.items()
                ],
                indent="    ",
                max_col_width=48,
            ),
            "  Optional Extras:",
            render_table(
                ["Extra", "Package", "Installed", "Note"],
                [
                    [
                        name,
                        info["package"],
                        info["version"] if info["installed"] else "no",
                        info["note"] or "-",
                    ]
                    for name, info in extras_status.items()
                ],
                indent="    ",
                max_col_width=52,
            ),
        ]
        if ws_root is not None:
            ws_c = checks["workspace"]
            lines.append("  Workspace Checks:")
            lines.append(
                render_table(
                    ["Check", "Status"],
                    [
                        [
                            "workspace.json",
                            "OK" if ws_c.get("workspace_json", {}).get("ok") else "FAIL",
                        ],
                        [
                            "workflow.json",
                            "OK" if ws_c.get("workflow_state", {}).get("ok") else "FAIL",
                        ],
                        ["catalog.json", "OK" if ws_c.get("catalog", {}).get("ok") else "FAIL"],
                        [
                            "provenance.jsonl",
                            "OK" if ws_c.get("provenance", {}).get("ok") else "FAIL",
                        ],
                        [
                            ".gitignore (.research/)",
                            "OK" if ws_c.get("gitignore_research_isolated") else "WARN",
                        ],
                        ["research_subdirs", "OK" if ws_c.get("research_subdirs_ok") else "WARN"],
                        [
                            "active_pack.rules_file",
                            "OK" if ws_c.get("active_pack_rules", {}).get("ok") else "WARN",
                        ],
                    ],
                    indent="    ",
                )
            )
        if fixes_applied:
            lines.append("  Fixes Applied (--fix):")
            for fix in fixes_applied:
                lines.append(f"    + {fix}")
        human_text = "\n".join(lines)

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
        human_text=human_text,
        quiet=quiet,
        data={
            "engine_version": __version__,
            "checks": checks,
            "fixes_applied": fixes_applied,
        },
    )


def handle_quickstart(args: argparse.Namespace) -> int:
    """Display guided non-interactive workflow steps tailored to workspace & Domain Pack."""
    from research_intel.core.cli_envelope import (
        emit_result,
        render_gates_table,
        render_kv,
        render_table,
    )
    from research_intel.core.workspace import Workspace
    from research_intel.packs.registry import get_pack, list_packs
    from research_intel.schemas.common import CliMessage, ExitCode, Locale

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    explicit_ws = getattr(args, "workspace", None)

    ws: Workspace | None = None
    ws_id: str | None = None
    gates: dict[str, str] | None = None
    detected_pack: str | None = None
    detected_locale: str | None = None
    current_stage: str | None = None

    if explicit_ws is not None:
        try:
            ws = Workspace.open(explicit_ws)
        except FileNotFoundError as exc:
            return emit_result(
                "ri quickstart",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="WORKSPACE_NOT_FOUND",
                        message=str(exc),
                        remediation=(
                            "Run 'ri init <dir>' or omit '--workspace' for general setup steps."
                        ),
                    )
                ],
            )
    else:
        found = Workspace.find_root()
        if found is not None:
            ws = Workspace(found)

    if ws is not None:
        try:
            cfg = ws.load_config()
            ws_id = cfg.workspace_id
            detected_pack = cfg.active_pack.pack_id
            detected_locale = cfg.locale
            state = ws.load_state()
            gates = state.capability_gates.as_status_dict()
            if state.pack_stage is not None:
                current_stage = state.pack_stage.current_stage
        except Exception:  # noqa: BLE001
            pass

    pack_id = getattr(args, "pack", None) or detected_pack or "tubitak-2209a"
    locale = getattr(args, "locale", None) or detected_locale or "tr"

    try:
        manifest = get_pack(pack_id)
    except (FileNotFoundError, ValueError) as exc:
        avail = ", ".join(m.pack_id for m in list_packs())
        return emit_result(
            "ri quickstart",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="PACK_NOT_FOUND",
                    message=str(exc),
                    remediation=(
                        f"Choose a valid pack with '--pack <id>'. Installed packs: {avail}."
                    ),
                )
            ],
        )

    stages = [s.id for s in manifest.workflow_stages.stages] if manifest.workflow_stages else []
    first_stage = current_stage or (stages[0] if stages else None)
    templates = [t.path for t in manifest.templates]

    is_prisma = manifest.pack_id == "literature-review"
    query_token = "<sorgu>" if locale == "tr" else "<query>"

    if ws is None:
        steps = [
            {
                "step": 1,
                "goal": (
                    "Initialize workspace" if locale == "en" else "Çalışma alanını oluştur"
                ),
                "command": (
                    f"ri init ./my-study --pack {manifest.pack_id} "
                    f"--locale {locale} --with-templates"
                ),
            },
            {
                "step": 2,
                "goal": (
                    "Verify environment & tools" if locale == "en" else "Ortam sağlığını doğrula"
                ),
                "command": "ri doctor --workspace ./my-study",
            },
            {
                "step": 3,
                "goal": (
                    "Discover & verify sources (CG2)"
                    if locale == "en"
                    else "Kaynak tara ve doğrula (CG2)"
                ),
                "command": (
                    f'ri discover search "{query_token}" --save --workspace ./my-study --json'
                ),
            },
        ]
        if is_prisma:
            steps.extend(
                [
                    {
                        "step": 4,
                        "goal": (
                            "Run PRISMA 2020 dual screening"
                            if locale == "en"
                            else "PRISMA 2020 çift tarama yürüt"
                        ),
                        "command": (
                            "ri screen prepare --stage title_abstract --slot a "
                            "--workspace ./my-study --json"
                        ),
                    },
                    {
                        "step": 5,
                        "goal": (
                            "Export PRISMA 2020 flow & validate pack (CG5)"
                            if locale == "en"
                            else "PRISMA 2020 akış şemasını dışa aktar ve paketi denetle (CG5)"
                        ),
                        "command": (
                            f"ri export prisma-flow --format both --locale {locale} "
                            "--workspace ./my-study --json"
                        ),
                    },
                ]
            )
        else:
            steps.append(
                {
                    "step": 4,
                    "goal": (
                        "Run capability gates & pack check"
                        if locale == "en"
                        else "Kapıları ve paket kurallarını denetle"
                    ),
                    "command": (
                        f"ri pack check --stage {first_stage} --workspace ./my-study"
                        if first_stage
                        else "ri check gates --workspace ./my-study"
                    ),
                }
            )
    elif is_prisma:
        steps = [
            {
                "step": 1,
                "goal": (
                    "Check workspace & gates" if locale == "en" else "Durumu ve kapıları görüntüle"
                ),
                "command": "ri status",
            },
            {
                "step": 2,
                "goal": (
                    "Discover sources & log search (CG2)"
                    if locale == "en"
                    else "Kaynak tara ve tarama günlüğünü kaydet (CG2)"
                ),
                "command": f'ri discover search "{query_token}" --save --json',
            },
            {
                "step": 3,
                "goal": (
                    "Verify catalog sources (CG2)"
                    if locale == "en"
                    else "Katalog kaynaklarını doğrula (CG2)"
                ),
                "command": "ri verify catalog --json",
            },
            {
                "step": 4,
                "goal": (
                    "Run PRISMA dual screening (Slot A/B + human tie-break)"
                    if locale == "en"
                    else "PRISMA çift tarama yürüt (Slot A/B + insan hakem)"
                ),
                "command": "ri screen prepare --stage title_abstract --slot a --json",
            },
            {
                "step": 5,
                "goal": (
                    "Export PRISMA 2020 flow diagram"
                    if locale == "en"
                    else "PRISMA 2020 akış diyagramını dışa aktar"
                ),
                "command": f"ri export prisma-flow --format both --locale {locale} --json",
            },
            {
                "step": 6,
                "goal": (
                    "Validate PRISMA Domain Pack (CG5)"
                    if locale == "en"
                    else "PRISMA paket kurallarını doğrula (CG5)"
                ),
                "command": (
                    f"ri pack check --stage {first_stage}" if first_stage else "ri pack check"
                ),
            },
        ]
    else:
        steps = [
            {
                "step": 1,
                "goal": (
                    "Check workspace & gates" if locale == "en" else "Durumu ve kapıları görüntüle"
                ),
                "command": "ri status",
            },
            {
                "step": 2,
                "goal": (
                    "Discover & save candidate sources (CG2)"
                    if locale == "en"
                    else "Aday kaynakları tara ve kaydet (CG2)"
                ),
                "command": f'ri discover search "{query_token}" --save --json',
            },
            {
                "step": 3,
                "goal": (
                    "Verify catalog sources (CG2)"
                    if locale == "en"
                    else "Katalog kaynaklarını doğrula (CG2)"
                ),
                "command": "ri verify catalog --json",
            },
            {
                "step": 4,
                "goal": (
                    "Ingest PDF/JATS & link evidence (CG3)"
                    if locale == "en"
                    else "Tam metin al ve kanıt bağla (CG3)"
                ),
                "command": "ri ingest pdf <file.pdf> --source-id <src-id> --json",
            },
            {
                "step": 5,
                "goal": (
                    "Audit claims & synthesis graph (CG4)"
                    if locale == "en"
                    else "İddia ve sentez grafını denetle (CG4)"
                ),
                "command": "ri synthesis validate --input <graph.json> --out outputs/synthesis.md",
            },
            {
                "step": 6,
                "goal": (
                    "Validate active Domain Pack (CG5)"
                    if locale == "en"
                    else "Aktif paket kurallarını doğrula (CG5)"
                ),
                "command": (
                    f"ri pack check --stage {first_stage}" if first_stage else "ri pack check"
                ),
            },
        ]

    human_text: str | None = None
    if not as_json:
        header = (
            f"[OK] ri quickstart - {manifest.display_name} ({manifest.pack_id})"
        )
        lines = [
            header,
            render_kv(
                [
                    ("workspace", str(ws.root) if ws is not None else "(not initialized yet)"),
                    ("pack_id", f"{manifest.pack_id} v{manifest.version}"),
                    ("default_rules", manifest.default_rules),
                    ("locale", locale),
                    ("stages", " -> ".join(stages) if stages else "-"),
                    ("templates", ", ".join(templates) if templates else "-"),
                ]
            ),
        ]
        if gates:
            lines.append("  Current Capability Gates:")
            lines.append(render_gates_table(gates, indent="    "))
        lines.append("  Guided Steps:")
        lines.append(
            render_table(
                ["#", "Goal", "Command"],
                [[s["step"], s["goal"], s["command"]] for s in steps],
                indent="    ",
                max_col_width=72,
            )
        )
        human_text = "\n".join(lines)

    resolved_locale = cast("Locale", locale) if locale in ("tr", "en") else None
    return emit_result(
        "ri quickstart",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=resolved_locale,
        capability_gates=gates,
        human_text=human_text,
        quiet=quiet,
        data={
            "pack_id": manifest.pack_id,
            "display_name": manifest.display_name,
            "default_rules": manifest.default_rules,
            "locale": locale,
            "workspace_detected": ws is not None,
            "workspace_root": str(ws.root) if ws is not None else None,
            "stages": stages,
            "current_stage": first_stage,
            "templates": templates,
            "steps": steps,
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
        help="Initialize a clean v2.0 Research Intelligence workspace.",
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
            "(defaults to active pack or tubitak-2209a)."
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
