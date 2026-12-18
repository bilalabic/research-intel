"""Zero-collision pluggable lazy CLI router for ``ri``.

Registration contract for every ``src/research_intel/cli/cmd_*.py`` module::

    def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
        parser = subparsers.add_parser("mycmd", parents=[GLOBAL_PARENT_PARSER], help="...")
        parser.set_defaults(handler=handle_mycmd)

    def handle_mycmd(args: argparse.Namespace) -> int:
        # args.json (bool), args.workspace (str | None), args.quiet, args.verbose, args.no_color
        # are always populated.
        return int(ExitCode.OK)

Top-level imports stay strictly stdlib-only so ``ri --version`` and ``ri --help`` execute
in <250ms and ``ri doctor`` runs cleanly even when third-party dependencies are missing.
"""

from __future__ import annotations

import argparse
import importlib
import sys
import traceback
from collections.abc import Sequence
from typing import Any, NoReturn

from research_intel import __version__

# Capture initial stdout encoding before UTF-8 reconfiguration so ``ri doctor`` can report it.
INITIAL_STDOUT_ENCODING: str = getattr(sys.stdout, "encoding", "") or ""

# Ordered list of (module_path, command_names).
# Wave A & Wave B teams add pluggable command modules without colliding on cli/app.py.
COMMAND_MODULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("research_intel.cli.cmd_workspace", ("init", "status", "doctor", "config", "quickstart")),
    ("research_intel.cli.cmd_discover", ("discover",)),
    ("research_intel.cli.cmd_verify", ("verify",)),
    ("research_intel.cli.cmd_ingest", ("ingest",)),
    ("research_intel.cli.cmd_knowledge", ("evidence", "claim", "search")),
    ("research_intel.cli.cmd_export", ("export",)),
    ("research_intel.cli.cmd_audit", ("check", "audit")),
    ("research_intel.cli.cmd_pack", ("pack",)),
    ("research_intel.cli.cmd_migrate", ("migrate-legacy",)),
    ("research_intel.cli.cmd_adapters", ("install-skills", "sync-adapters")),
    # Phase 2 pluggable command modules.
    ("research_intel.cli.cmd_discover_tr", ("tr-discover",)),
    ("research_intel.cli.cmd_index", ("index",)),
    ("research_intel.cli.cmd_stats", ("stats",)),
    ("research_intel.cli.cmd_interop", ("interop",)),
    ("research_intel.cli.cmd_roles_plugins", ("compile-roles", "build-plugins")),
    ("research_intel.cli.cmd_eval", ("eval",)),
    # Phase 3 pluggable command modules.
    ("research_intel.cli.cmd_mcp", ("mcp",)),
    ("research_intel.cli.cmd_batch", ("batch",)),
    # v2.1 pluggable command modules (Wave A synthesis + Wave B screening slot).
    ("research_intel.cli.cmd_synthesis", ("synthesis",)),
    ("research_intel.cli.cmd_screen", ("screen",)),
)

# Lightweight stdlib command summaries used for fast lazy ``ri --help``.
_COMMAND_HELP: dict[str, str] = {
    "init": "Initialize a clean v2.0 Research Intelligence workspace.",
    "status": "Show workspace metadata, capability gates (CG1..CG5), and live counters.",
    "doctor": "Diagnose Python runtime, dependencies, tools, UTF-8 stdio, and workspace health.",
    "config": "Inspect or safely update workspace.json.",
    "quickstart": "Show guided next steps for the active workspace or chosen Domain Pack.",
    "discover": "Search academic APIs, snowball citations, and import BibTeX/RIS.",
    "verify": "Verify sources/catalogs against Crossref, OpenAlex, Europe PMC, and retractions.",
    "ingest": "Ingest JATS XML, PDFs, or existing drafts into structured canonical formats.",
    "evidence": "Add, query, and list anchored evidence units (L1/L2/L3).",
    "claim": "Add and list evidence-linked scientific claims.",
    "search": "Fast Turkish-folded in-memory search across sources, evidence, and claims.",
    "export": "Export BibTeX, CSL-JSON, citations, XLSX matrix, DOCX, PDF, and disclosures.",
    "check": "Run deterministic capability gates, writing lint, consistency, report, and privacy.",
    "audit": "Layer B context-isolated entailment and citation-context verification bridges.",
    "pack": "Manage and validate declarative Domain Packs (e.g. tubitak-2209a, journal-article).",
    "migrate-legacy": "Safely migrate a legacy v0.1 tubitak-2209a-kit workspace to v2.0.",
    "install-skills": "Install portable Agent Skills (and optional roles) with zero symlinks.",
    "sync-adapters": "Synchronize and audit 3-host skill mirrors and CI portability gates.",
    "tr-discover": "Discover Turkish literature via DergiPark, TR Dizin, and YOK HITL workflows.",
    "index": "Manage and query the disposable SQLite + FTS5 derived search index.",
    "stats": "Run deterministic statistical tests (Wilson, Holm, McNemar, Kappa, t-test, ANOVA).",
    "interop": "Interoperate with Zotero, Better BibTeX, Obsidian vaults, and Pandoc bundles.",
    "compile-roles": "Compile declarative role specs into Claude Code, Codex, and Antigravity.",
    "build-plugins": "Build portable dual-host Claude/Codex plugin bundles with zero symlinks.",
    "eval": "Run deterministic MAST trace scans, 3-host parity checks, and eval suites.",
    "mcp": "Serve or inspect the local Research Intelligence MCP server and host configs.",
    "batch": "Validate and execute deterministic resumable batch workflow manifests.",
    "synthesis": "Validate, persist, and render Argument & Contradiction Synthesis Graphs.",
    "screen": "Run PRISMA 2020 isolated dual-screener workflows and agreement statistics.",
}

# Known value-taking options across CLI subcommands so _hoist_global_flags never steals values.
_VALUE_TAKING_OPTIONS: frozenset[str] = frozenset(
    {
        "--alpha",
        "--attested-by",
        "--auth-token-env",
        "--author",
        "--base-url",
        "--batch-size",
        "--cache-dir",
        "--checks",
        "--claims",
        "--collection",
        "--csl",
        "--csv",
        "--dataset",
        "--direction",
        "--doc",
        "--docs",
        "--doi",
        "--fields",
        "--format",
        "--from-date",
        "--gate",
        "--home",
        "--host",
        "--host-platform",
        "--ids",
        "--input",
        "--items",
        "--keywords",
        "--kind",
        "--lang",
        "--limit",
        "--locale",
        "--max-failure-rate",
        "--max-pages",
        "--max-spread",
        "--model-id",
        "--notes",
        "--out",
        "--out-root",
        "--pack",
        "--pack-version",
        "--packs",
        "--page",
        "--port",
        "--project-type",
        "--providers",
        "--reason",
        "--render-md",
        "--report-md",
        "--rollback",
        "--rounding",
        "--rules-file",
        "--run-id",
        "--save-id",
        "--scope",
        "--set",
        "--skill-mode",
        "--slot",
        "--source-id",
        "--spec",
        "--stage",
        "--style",
        "--task-id",
        "--template",
        "--thesis-types",
        "--tier",
        "--title",
        "--traces-dir",
        "--transport",
        "--until-date",
        "--url",
        "--workspace",
        "--workspace-id",
        "--workspace-root",
        "--year",
        "--year-from",
        "--year-to",
    }
)

_GLOBAL_BOOL_FLAGS: frozenset[str] = frozenset(
    {"--json", "-q", "--quiet", "-v", "--verbose", "--no-color"}
)

# Module-level flag toggled inside main() when --json is active so argparse errors emit JSON.
_ARGPARSE_ERROR_AS_EXCEPTION: bool = False

# Read-only parser cache keyed by (eager, target_module, COMMAND_MODULES, extension_fingerprint).
_PARSER_CACHE: dict[
    tuple[
        bool,
        str | None,
        tuple[tuple[str, tuple[str, ...]], ...],
        tuple[tuple[str, ...], ...],
    ],
    argparse.ArgumentParser,
] = {}


def _extension_fingerprint() -> tuple[tuple[str, ...], ...]:
    """Capture active extension-hook tuples from loaded modules so monkeypatches stay cache-safe."""
    fp: list[tuple[str, ...]] = []
    for mod_name, attr_names in (
        ("research_intel.cli.cmd_audit", ("CHECK_EXTENSION_MODULES", "AUDIT_EXTENSION_MODULES")),
        ("research_intel.cli.cmd_export", ("EXPORT_EXTENSION_MODULES",)),
    ):
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        for attr in attr_names:
            val = getattr(mod, attr, None)
            if isinstance(val, (tuple, list)):
                fp.append((mod_name, attr, *(str(x) for x in val)))
    return tuple(fp)


class _ArgparseUsageError(Exception):
    """Internal exception raised when argparse detects a usage error in --json mode."""

    def __init__(self, prog: str, message: str) -> None:
        super().__init__(message)
        self.prog = prog
        self.message = message


class _ResearchIntelArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass that allows ``main()`` to emit JSON envelopes on usage errors."""

    def error(self, message: str) -> NoReturn:
        if _ARGPARSE_ERROR_AS_EXCEPTION:
            raise _ArgparseUsageError(self.prog, message)
        super().error(message)


def _configure_utf8_stdio() -> None:
    """Configure stdin/stdout/stderr to UTF-8 safely without importing heavy packages."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _make_global_parent() -> argparse.ArgumentParser:
    parent = _ResearchIntelArgumentParser(add_help=False)
    parent.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit structured CliEnvelope JSON output.",
    )
    parent.add_argument(
        "--workspace",
        default=argparse.SUPPRESS,
        metavar="DIR",
        help="Explicit workspace root directory (defaults to nearest workspace.json).",
    )
    parent.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Suppress non-essential human-mode output.",
    )
    parent.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Show verbose diagnostics and tracebacks on unexpected errors.",
    )
    parent.add_argument(
        "--no-color",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable ANSI color output in human mode.",
    )
    return parent


GLOBAL_PARENT_PARSER: argparse.ArgumentParser = _make_global_parent()


def clear_parser_cache() -> None:
    """Clear cached ArgumentParser instances (useful after dynamic plugin/module changes)."""
    _PARSER_CACHE.clear()


def _emit_cli_error(
    command: str,
    *,
    code: str,
    message: str,
    exit_code: int = 2,
    as_json: bool = False,
    remediation: str | None = None,
    details: dict[str, Any] | None = None,
) -> int:
    """Emit a CliEnvelope error with stdlib JSON fallback if core/pydantic is unavailable."""
    try:
        from research_intel.core.cli_envelope import emit_result
        from research_intel.schemas.common import CliMessage

        return emit_result(
            command,
            ok=False,
            exit_code=exit_code,
            as_json=as_json,
            errors=[
                CliMessage(
                    code=code,
                    message=message,
                    remediation=remediation,
                    details=dict(details or {}),
                )
            ],
        )
    except Exception:  # noqa: BLE001
        import json

        if as_json:
            fallback = {
                "schema_version": "2.0.0",
                "command": command,
                "ok": False,
                "exit_code": exit_code,
                "workspace_id": None,
                "locale": None,
                "capability_gates": None,
                "data": {},
                "warnings": [],
                "errors": [
                    {
                        "code": code,
                        "message": message,
                        "source_id": None,
                        "remediation": remediation,
                        "details": dict(details or {}),
                    }
                ],
                "provenance_event_id": None,
                "telemetry": {},
            }
            print(json.dumps(fallback, ensure_ascii=False, indent=2), file=sys.stdout)
            sys.stdout.flush()
        else:
            print(f"[ERROR ({exit_code})] {command}", file=sys.stdout)
            sys.stdout.flush()
            print(f"  [ERR {code}] {message}", file=sys.stderr)
            if remediation:
                print(f"    -> Remediation: {remediation}", file=sys.stderr)
            sys.stderr.flush()
        return exit_code


def _make_stub_handler(cmd_name: str, module_name: str):
    def _stub(args: argparse.Namespace) -> int:
        return _emit_cli_error(
            f"ri {cmd_name}",
            code="COMMAND_NOT_REGISTERED",
            message=(
                f"Command 'ri {cmd_name}' is not yet registered "
                f"(module '{module_name}' is not present)."
            ),
            exit_code=2,
            as_json=bool(getattr(args, "json", False)),
            remediation=f"Implement {module_name}.register(subparsers) to enable this command.",
        )

    return _stub


def _register_stubs(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    module_name: str,
    cmd_names: tuple[str, ...],
    *,
    lazy_preview: bool = False,
) -> None:
    for cmd_name in cmd_names:
        help_text = (
            _COMMAND_HELP.get(cmd_name, f"Provided by {module_name.rsplit('.', 1)[-1]}")
            if lazy_preview
            else f"[not yet registered] Provided by {module_name.rsplit('.', 1)[-1]}"
        )
        stub_parser = subparsers.add_parser(
            cmd_name,
            parents=[GLOBAL_PARENT_PARSER],
            help=help_text,
        )
        stub_parser.add_argument("remainder", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
        stub_parser.set_defaults(handler=_make_stub_handler(cmd_name, module_name))


def _hoist_global_flags(argv: Sequence[str]) -> list[str]:
    """Allow global flags anywhere before ``--`` without stealing option argument values."""
    hoisted: list[str] = []
    rest: list[str] = []
    idx = 0
    total = len(argv)
    while idx < total:
        token = argv[idx]
        if token == "--":
            rest.extend(argv[idx:])
            break
        if token in _GLOBAL_BOOL_FLAGS:
            hoisted.append(token)
            idx += 1
            continue
        if token == "--workspace" and idx + 1 < total:
            hoisted.extend((token, argv[idx + 1]))
            idx += 2
            continue
        if token.startswith("--workspace="):
            hoisted.append(token)
            idx += 1
            continue
        # Preserve option values verbatim so tokens like `--title --json` are never stolen.
        if token in _VALUE_TAKING_OPTIONS and idx + 1 < total:
            rest.extend((token, argv[idx + 1]))
            idx += 2
            continue
        if token == "--save" and idx + 1 < total and not argv[idx + 1].startswith("-"):
            rest.extend((token, argv[idx + 1]))
            idx += 2
            continue
        rest.append(token)
        idx += 1
    return hoisted + rest


def _extract_target_command(hoisted_argv: Sequence[str]) -> str | None:
    """Identify the first top-level command token from hoisted argv, or None."""
    idx = 0
    total = len(hoisted_argv)
    while idx < total:
        token = hoisted_argv[idx]
        if token == "--":
            return None
        if token in _GLOBAL_BOOL_FLAGS:
            idx += 1
            continue
        if token == "--workspace":
            idx += 2
            continue
        if token.startswith("--workspace="):
            idx += 1
            continue
        if token.startswith("-"):
            return None
        return token
    return None


def _has_hoisted_json_flag(hoisted_argv: Sequence[str]) -> bool:
    """Return True if ``--json`` appears in the hoisted global flag prefix."""
    idx = 0
    total = len(hoisted_argv)
    while idx < total:
        token = hoisted_argv[idx]
        if token == "--json":
            return True
        if token in _GLOBAL_BOOL_FLAGS:
            idx += 1
            continue
        if token == "--workspace":
            idx += 2
            continue
        if token.startswith("--workspace="):
            idx += 1
            continue
        break
    return False


def _find_module_for_command(cmd_name: str) -> tuple[str, tuple[str, ...]] | None:
    for module_name, cmd_names in COMMAND_MODULES:
        if cmd_name in cmd_names:
            return module_name, cmd_names
    return None


def _register_module(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    module_name: str,
    stub_commands: tuple[str, ...],
) -> None:
    try:
        mod = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name == module_name:
            _register_stubs(subparsers, module_name, stub_commands, lazy_preview=False)
            return
        raise
    register_fn = getattr(mod, "register", None)
    if not callable(register_fn):
        raise RuntimeError(
            f"CLI module {module_name!r} must expose callable register(subparsers)"
        )
    register_fn(subparsers)


def _create_root_parser() -> tuple[
    _ResearchIntelArgumentParser, argparse._SubParsersAction[argparse.ArgumentParser]
]:
    parser = _ResearchIntelArgumentParser(
        prog="ri",
        description=(
            "Research Intelligence Kit - deterministic academic research kernel "
            "(zero LLM calls in Layer 1)."
        ),
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"research-intel {__version__}",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit structured CliEnvelope JSON output.",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        metavar="DIR",
        help="Explicit workspace root directory (defaults to nearest workspace.json).",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=False,
        help="Suppress non-essential human-mode output.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=False,
        help="Show verbose diagnostics and tracebacks on unexpected errors.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        default=False,
        help="Disable ANSI color output in human mode.",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="<command>")
    return parser, subparsers


def build_parser(
    eager: bool = False,
    *,
    command: str | None = None,
) -> argparse.ArgumentParser:
    """Build top-level ``ri`` ArgumentParser with lazy or eager module registration.

    - ``eager=False`` (default): registers lightweight stubs without importing ``cmd_*`` modules
      unless ``command`` is specified, in which case ONLY the owning ``cmd_*`` module is imported.
    - ``eager=True``: imports and registers every module in ``COMMAND_MODULES`` (used by CI-G9
      grammar verification and full CLI introspection).
    """
    target_entry = _find_module_for_command(command) if command else None
    target_module = target_entry[0] if target_entry is not None else None
    cache_key = (bool(eager), target_module, COMMAND_MODULES, _extension_fingerprint())
    cached = _PARSER_CACHE.get(cache_key)
    if cached is not None:
        return cached

    parser, subparsers = _create_root_parser()

    if eager:
        for module_name, stub_commands in COMMAND_MODULES:
            _register_module(subparsers, module_name, stub_commands)
    elif target_entry is not None:
        module_name, stub_commands = target_entry
        _register_module(subparsers, module_name, stub_commands)
    else:
        for module_name, stub_commands in COMMAND_MODULES:
            _register_stubs(subparsers, module_name, stub_commands, lazy_preview=True)

    _PARSER_CACHE[(bool(eager), target_module, COMMAND_MODULES, _extension_fingerprint())] = parser
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning an ``ExitCode`` integer."""
    global _ARGPARSE_ERROR_AS_EXCEPTION

    _configure_utf8_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    if not raw_argv:
        build_parser(eager=False).print_help(sys.stdout)
        sys.stdout.flush()
        return 2

    hoisted_argv = _hoist_global_flags(raw_argv)
    as_json_hint = _has_hoisted_json_flag(hoisted_argv)
    target_cmd = _extract_target_command(hoisted_argv)

    # Handle bare global flags with no command (e.g. `ri --json`).
    if target_cmd is None and not any(
        tok in {"-h", "--help", "-V", "--version"} for tok in hoisted_argv
    ):
        non_global_exists = any(
            tok not in _GLOBAL_BOOL_FLAGS and not tok.startswith("--workspace")
            for idx, tok in enumerate(hoisted_argv)
            if not (idx > 0 and hoisted_argv[idx - 1] == "--workspace")
        )
        if not non_global_exists:
            if as_json_hint:
                return _emit_cli_error(
                    "ri",
                    code="MISSING_SUBCOMMAND",
                    message="Specify a command for 'ri'.",
                    exit_code=2,
                    as_json=True,
                    remediation="Run 'ri --help' to list available commands.",
                )
            build_parser(eager=False).print_help(sys.stdout)
            sys.stdout.flush()
            return 2

    try:
        parser = build_parser(eager=False, command=target_cmd)
    except ModuleNotFoundError as exc:
        cmd_label = f"ri {target_cmd}" if target_cmd else "ri"
        return _emit_cli_error(
            cmd_label,
            code="MISSING_DEPENDENCY",
            message=f"Missing required Python module '{exc.name}' while loading '{cmd_label}'.",
            exit_code=2,
            as_json=as_json_hint,
            remediation="Run 'uv sync --group dev' and verify your environment with 'ri doctor'.",
        )

    prev_capture = _ARGPARSE_ERROR_AS_EXCEPTION
    _ARGPARSE_ERROR_AS_EXCEPTION = as_json_hint
    try:
        args = parser.parse_args(hoisted_argv)
    except _ArgparseUsageError as exc:
        return _emit_cli_error(
            exc.prog,
            code="ARGPARSE_ERROR",
            message=exc.message,
            exit_code=2,
            as_json=True,
            remediation=f"Run '{exc.prog} --help' to inspect valid subcommands and options.",
        )
    except SystemExit as exc:
        if exc.code is None:
            return 0
        return int(exc.code) if isinstance(exc.code, int) else 1
    finally:
        _ARGPARSE_ERROR_AS_EXCEPTION = prev_capture

    handler = getattr(args, "handler", None)
    if not callable(handler):
        cmd_label = f"ri {args.command}" if getattr(args, "command", None) else "ri"
        if bool(getattr(args, "json", False)):
            return _emit_cli_error(
                cmd_label,
                code="MISSING_SUBCOMMAND",
                message=f"Specify a subcommand for '{cmd_label}'.",
                exit_code=2,
                as_json=True,
                remediation=f"Run '{cmd_label} --help' to list valid subcommands.",
            )
        parser.print_help(sys.stdout)
        sys.stdout.flush()
        return 2

    try:
        return int(handler(args))
    except KeyboardInterrupt:
        return 1
    except Exception as exc:  # noqa: BLE001
        cmd = f"ri {args.command}" if getattr(args, "command", None) else "ri"
        as_json = bool(getattr(args, "json", False))
        verbose = bool(getattr(args, "verbose", False))
        try:
            from research_intel.core.security import redact_secrets

            msg = redact_secrets(f"{type(exc).__name__}: {exc}")
            tb_text = redact_secrets(traceback.format_exc()) if verbose else None
        except Exception:  # noqa: BLE001
            msg = f"{type(exc).__name__}: {exc}"
            tb_text = traceback.format_exc() if verbose else None

        if verbose and tb_text and not as_json:
            print(tb_text, file=sys.stderr)
            sys.stderr.flush()

        return _emit_cli_error(
            cmd,
            code="UNEXPECTED_ERROR",
            message=msg,
            exit_code=1,
            as_json=as_json,
            remediation="Re-run with '--verbose' for a traceback or run 'ri doctor'.",
            details={"traceback": tb_text} if (verbose and tb_text and as_json) else None,
        )


__all__ = [
    "COMMAND_MODULES",
    "GLOBAL_PARENT_PARSER",
    "INITIAL_STDOUT_ENCODING",
    "build_parser",
    "clear_parser_cache",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
