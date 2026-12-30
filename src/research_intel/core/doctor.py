"""Environment & workspace diagnostics engine powering ``ri doctor [--fix]``.

Stdlib-only at import time so diagnostics remain functional even when core or optional
dependencies (e.g. ``pydantic``) are missing or broken in a user environment.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from research_intel import __version__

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


@dataclass
class DoctorReport:
    """Structured diagnostic result returned by :func:`run_doctor`."""

    ok: bool
    exit_code: int
    engine_version: str = __version__
    workspace_id: str | None = None
    locale: str | None = None
    capability_gates: dict[str, str] | None = None
    checks: dict[str, Any] = field(default_factory=dict)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    fixes_applied: list[str] = field(default_factory=list)
    workspace_root: Path | None = None
    core_schemas_available: bool = True


def _check_dist_or_module(dist_name: str, mod_name: str) -> tuple[bool, str | None]:
    from importlib import metadata as importlib_metadata

    present = importlib.util.find_spec(mod_name) is not None
    version: str | None = None
    if present:
        try:
            version = importlib_metadata.version(dist_name)
        except importlib_metadata.PackageNotFoundError:
            version = "installed"
    else:
        try:
            version = importlib_metadata.version(dist_name)
            present = True
        except importlib_metadata.PackageNotFoundError:
            pass
    return present, version


def _safe_console_cp() -> int | None:
    try:
        from research_intel.core.cli_helpers import get_console_output_cp

        return get_console_output_cp()
    except Exception:  # noqa: BLE001
        return None


_RESEARCH_GITIGNORE_PATTERNS: frozenset[str] = frozenset(
    {
        ".research",
        ".research/",
        "/.research",
        "/.research/",
        "./.research",
        "./.research/",
        ".research/*",
        "/.research/*",
        "**/.research",
        "**/.research/",
    }
)


def _gitignore_ignores_research(text: str) -> bool:
    """Return True if a non-comment, non-negated .gitignore line ignores ``.research``."""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        if line in _RESEARCH_GITIGNORE_PATTERNS:
            return True
    return False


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


def run_doctor(
    *,
    workspace: Path | str | None = None,
    fix: bool = False,
    initial_stdout_encoding: str | None = None,
) -> DoctorReport:
    """Run environment, dependency, license-hygiene, stdio, and workspace diagnostics."""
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
        "initial_encoding": initial_stdout_encoding or stdout_enc,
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
        from research_intel.core.pack_registry import list_packs

        doctor_ws_root: Path | None = None
        if workspace is not None:
            ws_cand = Path(workspace).resolve()
            if (ws_cand / "workspace.json").is_file():
                doctor_ws_root = ws_cand
            else:
                try:
                    from research_intel.core.workspace import Workspace as _DoctorWs

                    doctor_ws_root = _DoctorWs.find_root(ws_cand)
                except Exception:  # noqa: BLE001
                    doctor_ws_root = None
        if workspace is None or doctor_ws_root is not None:
            manifests = list_packs(workspace_root=doctor_ws_root)
            packs_ids = [m.pack_id for m in manifests]
            packs_count = len(packs_ids)
    except Exception:  # noqa: BLE001
        pass
    all_roles_present = (
        claude_roles_count > 0 and antigravity_roles_count > 0 and codex_roles_count > 0
    )
    global_install_incomplete = agents_count == 0 or claude_count == 0 or not all_roles_present
    global_install_hint = (
        "Run 'ri install-skills --global --include-roles' to install portable Agent Skills "
        "and compiled 3-host roles globally."
        if global_install_incomplete
        else None
    )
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
            "all_hosts_present": all_roles_present,
        },
        "global_install_hint": global_install_hint,
    }
    if global_install_hint is not None:
        raw_warnings.append(
            {
                "code": "GLOBAL_SKILLS_OR_ROLES_NOT_INSTALLED",
                "message": (
                    "Global Agent Skills or compiled 3-host roles are absent or incomplete "
                    f"(.agents={agents_count}, .claude={claude_count}, "
                    f"roles claude={claude_roles_count}/"
                    f"antigravity={antigravity_roles_count}/codex={codex_roles_count})."
                ),
                "remediation": global_install_hint,
            }
        )

    # 9. Workspace checks (and safe --fix repairs when requested)
    ws_id: str | None = None
    locale: str | None = None
    gates: dict[str, str] | None = None

    try:
        from pydantic import ValidationError

        from research_intel.core.io_utils import read_text_utf8, write_text_utf8
        from research_intel.core.provenance import load_events, verify_provenance_chain
        from research_intel.core.security import PathEscapeError, resolve_safe_path
        from research_intel.core.workspace import (
            _WORKSPACE_GITATTRIBUTES,
            _WORKSPACE_GITIGNORE,
            Workspace,
        )
        from research_intel.schemas.common import utc_now_iso
        from research_intel.schemas.state import PackStageState
    except ImportError:
        ok = len(raw_errors) == 0
        return DoctorReport(
            ok=ok,
            exit_code=0 if ok else 2,
            checks=checks,
            warnings=raw_warnings,
            errors=raw_errors,
            fixes_applied=fixes_applied,
            core_schemas_available=False,
        )

    ws_root = (
        Workspace.find_root(workspace)
        if workspace is None
        else (
            Path(workspace).resolve()
            if (Path(workspace).resolve() / "workspace.json").is_file()
            else Workspace.find_root(workspace)
        )
    )

    if workspace is not None and ws_root is None:
        raw_errors.append(
            {
                "code": "WORKSPACE_NOT_FOUND",
                "message": f"Explicit --workspace path has no workspace.json: {workspace}",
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
        if fix and missing_dirs:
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
                from research_intel.core.pack_registry import get_pack, pack_root

                manifest = get_pack(config.active_pack.pack_id, workspace_root=ws.root)
                p_root = pack_root(manifest.pack_id, workspace_root=ws.root)
                rules_escaped = False
                try:
                    rules_path = resolve_safe_path(p_root, config.active_pack.rules_file)
                    rules_ok = rules_path.is_file()
                except (PathEscapeError, ValueError):
                    rules_escaped = True
                    rules_ok = False
                if not rules_ok and fix:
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
            if fix and config is not None and state.pack_stage is None:
                try:
                    from research_intel.core.pack_registry import get_pack

                    manifest = get_pack(config.active_pack.pack_id, workspace_root=ws.root)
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
        gi_ok = gitignore_path.is_file() and _gitignore_ignores_research(
            read_text_utf8(gitignore_path)
        )
        if not gi_ok and fix:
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
        if not ga_ok and fix:
            write_text_utf8(gitattributes_path, _WORKSPACE_GITATTRIBUTES)
            fixes_applied.append("Created missing .gitattributes (pure LF hygiene)")
            ga_ok = True
        ws_checks["gitattributes_present"] = ga_ok
        if not ga_ok:
            raw_warnings.append(
                {
                    "code": "MISSING_GITATTRIBUTES",
                    "message": (
                        "Workspace is missing '.gitattributes' (pure LF line-ending hygiene)."
                    ),
                    "remediation": "Run 'ri doctor --fix' to create '.gitattributes'.",
                }
            )

        checks["workspace"] = ws_checks
    else:
        checks["workspace"] = {"present": False}

    ok = len(raw_errors) == 0
    return DoctorReport(
        ok=ok,
        exit_code=0 if ok else 2,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        checks=checks,
        warnings=raw_warnings,
        errors=raw_errors,
        fixes_applied=fixes_applied,
        workspace_root=ws_root,
        core_schemas_available=True,
    )


def format_doctor_human(report: DoctorReport) -> str:
    """Format a :class:`DoctorReport` into clean human-readable CLI tables."""
    from research_intel.core.cli_envelope import render_kv, render_table

    checks = report.checks
    py_info = checks.get("python", {})
    py_ver = str(py_info.get("version", ""))
    py_ok = bool(py_info.get("ok", False))
    dep_status = checks.get("dependencies", {})
    installed_core = sum(
        1 for v in dep_status.values() if isinstance(v, dict) and v.get("installed")
    )
    lic_info = checks.get("license_hygiene", {})
    utf8_info = checks.get("utf8_stdio", {})
    stdout_enc = str(utf8_info.get("encoding", ""))
    init_enc = str(utf8_info.get("initial_encoding", stdout_enc))
    console_cp = utf8_info.get("console_output_cp")
    sp_info = checks.get("skills_and_packs", {})
    packs_count = sp_info.get("packs_count", 0)
    packs_ids = sp_info.get("packs", [])
    agents_count = sp_info.get("global_agents_skills_count", 0)
    claude_count = sp_info.get("global_claude_skills_count", 0)
    gr = sp_info.get("global_roles", {})
    ext_tools = checks.get("external_tools", {})
    extras_status = checks.get("optional_extras", {})

    status_label = "OK" if report.ok else f"ERROR ({report.exit_code})"
    lines = [
        f"[{status_label}] ri doctor (engine {report.engine_version})",
        render_kv(
            [
                ("python", f"{py_ver} ({'OK' if py_ok else 'FAIL'})"),
                ("core_deps", f"{installed_core}/{len(_CORE_DISTRIBUTIONS)} installed"),
                (
                    "license_hygiene",
                    f"{'OK' if lic_info.get('ok') else 'WARN'} "
                    f"({lic_info.get('checked_count', len(_FORBIDDEN_MODULES))} checked)",
                ),
                (
                    "utf8_stdio",
                    f"{stdout_enc} (initial={init_enc}"
                    + (f", CP{console_cp}" if console_cp else "")
                    + ")",
                ),
                ("packs_discovered", f"{packs_count} ({', '.join(packs_ids) or 'none'})"),
                ("global_skills", f".agents={agents_count}, .claude={claude_count}"),
                (
                    "global_roles",
                    f"claude={gr.get('claude_roles_count', 0)}, "
                    f"antigravity(~/.gemini/config/agents)={gr.get('antigravity_roles_count', 0)}, "
                    f"codex={gr.get('codex_roles_count', 0)}",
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
    if report.workspace_root is not None:
        ws_c = checks.get("workspace", {})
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
                    [
                        ".gitattributes",
                        "OK" if ws_c.get("gitattributes_present") else "WARN",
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
    install_hint = sp_info.get("global_install_hint")
    if install_hint:
        lines.append(f"  [HINT GLOBAL_SKILLS_OR_ROLES_NOT_INSTALLED] {install_hint}")
    if report.fixes_applied:
        lines.append("  Fixes Applied (--fix):")
        for fix_msg in report.fixes_applied:
            lines.append(f"    + {fix_msg}")
    return "\n".join(lines)


__all__ = [
    "DoctorReport",
    "_API_KEY_ENV_VARS",
    "_CORE_DISTRIBUTIONS",
    "_FORBIDDEN_MODULES",
    "_OPTIONAL_EXTRAS",
    "_check_dist_or_module",
    "_emit_doctor_fallback",
    "_safe_console_cp",
    "format_doctor_human",
    "run_doctor",
]
