"""Zero-collision pluggable lazy CLI router for ``ri``.

Registration contract for every ``src/research_intel/cli/cmd_*.py`` module::

    def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
        parser = subparsers.add_parser("mycmd", parents=[GLOBAL_PARENT_PARSER], help="...")
        parser.set_defaults(handler=handle_mycmd)

    def handle_mycmd(args: argparse.Namespace) -> int:
        # args.json (bool), args.workspace (str | None), args.quiet, args.verbose
        # are always populated.
        return int(ExitCode.OK)

Top-level imports stay strictly stdlib-only so ``ri --version`` and ``ri --help`` execute
in <250ms and ``ri doctor`` runs cleanly even when third-party dependencies are missing.
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import difflib
import importlib
import io
import json
import re
import sys
import threading
import time
import traceback
from collections.abc import Iterator, Sequence
from typing import Any, NoReturn, cast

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
    # v2.3 pluggable command modules (Wave 4 critical appraisal & GRADE).
    ("research_intel.cli.cmd_appraisal", ("appraisal",)),
    # v2.3 pluggable command modules (Wave 5 DX: shell completions & cache management).
    ("research_intel.cli.cmd_completion", ("completion",)),
    ("research_intel.cli.cmd_cache", ("cache",)),
    # v2.4 pluggable command modules (Wave 3 DX: offline explain & 60-second demo).
    ("research_intel.cli.cmd_explain", ("explain",)),
    ("research_intel.cli.cmd_demo", ("demo",)),
)

# Lightweight stdlib command summaries used for fast lazy ``ri --help``.
_COMMAND_HELP: dict[str, str] = {
    "init": "Initialize a clean Research Intelligence workspace.",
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
    "export": (
        "Export BibTeX, CSL-JSON, RIS, citations, XLSX matrix, DOCX, PDF, PRISMA 2020 flow, "
        "HTML dossier, AI disclosure, and PROV-O JSON-LD."
    ),
    "check": (
        "Run capability gates, stats integrity, living watch, claim drift, consistency, "
        "writing lint, report, and privacy."
    ),
    "audit": "Layer B context-isolated entailment and citation-context verification bridges.",
    "pack": "Manage and validate declarative Domain Packs (e.g. tubitak-2209a, journal-article).",
    "migrate-legacy": "Safely migrate a legacy v0.1 tubitak-2209a-kit workspace to v2.0.",
    "install-skills": "Install portable Agent Skills (and optional roles) with zero symlinks.",
    "sync-adapters": "Synchronize and audit 3-host skill mirrors and CI portability gates.",
    "tr-discover": "Discover Turkish literature via DergiPark, TR Dizin, and YOK HITL workflows.",
    "index": "Manage and query the disposable SQLite + FTS5 derived search index.",
    "stats": (
        "Run statistical tests (Wilson, Holm, McNemar, Kappa, t-test, ANOVA) and "
        "FE/RE meta-analysis with Forest/Funnel plots."
    ),
    "interop": "Interoperate with Zotero, Better BibTeX, Obsidian vaults, Pandoc, and Quarto.",
    "compile-roles": "Compile declarative role specs into Claude Code, Codex, and Antigravity.",
    "build-plugins": "Build portable dual-host Claude/Codex plugin bundles with zero symlinks.",
    "eval": "Run deterministic MAST trace scans, 3-host parity checks, and eval suites.",
    "mcp": "Serve or inspect the local Research Intelligence MCP server and host configs.",
    "batch": "Validate and execute deterministic resumable batch workflow manifests.",
    "synthesis": (
        "Validate, persist, analyze (centrality/SPOF), and render Argument & Contradiction "
        "Synthesis Graphs."
    ),
    "screen": (
        "Run PRISMA 2020 isolated dual-screener workflows, SAFE priority screening "
        "(--prioritize), and agreement statistics."
    ),
    "appraisal": (
        "Run critical appraisal (RoB 2, ROBINS-I v2, QUADAS-2, INSPECT-SR), GRADE certainty, "
        "bilingual SoF tables, and Okabe-Ito plots."
    ),
    "completion": "Generate bash, zsh, or PowerShell completion scripts from the live CLI parser.",
    "cache": "Inspect status and safely prune disposable HTTP cache entries (.research/cache/).",
    "explain": (
        "Explain exit codes (0..4), CG1..CG5 gates, evidence tiers, and forensic codes "
        "offline in TR/EN."
    ),
    "demo": (
        "Create a 60-second offline synthetic_demo workspace with PRISMA SVG, Synthesis Graph, "
        "forensic checks, and interactive HTML Evidence Dossier."
    ),
}

# Unconditionally value-taking options across CLI subcommands (fallback when parser isn't loaded).
_VALUE_TAKING_OPTIONS: frozenset[str] = frozenset(
    {
        "--alpha",
        "--arxiv-id",
        "--attested-by",
        "--auth-token-env",
        "--author",
        "--base-url",
        "--batch-size",
        "--binary-method",
        "--bubble-out",
        "--cache-dir",
        "--checks",
        "--ci",
        "--cluster-col",
        "--collection",
        "--compare-input",
        "--csl",
        "--csv",
        "--dataset",
        "--direction",
        "--doc",
        "--docs",
        "--doi",
        "--estimator",
        "--fields",
        "--forest-out",
        "--format",
        "--from-date",
        "--funnel-out",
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
        "--launcher",
        "--limit",
        "--locale",
        "--max-failure-rate",
        "--max-mb",
        "--max-pages",
        "--max-spread",
        "--measure",
        "--meta-input",
        "--model-id",
        "--moderators",
        "--notes",
        "--older-than-days",
        "--out",
        "--out-root",
        "--pack",
        "--pack-version",
        "--packs",
        "--page",
        "--port",
        "--project-type",
        "--providers",
        "--random-sample",
        "--ranker",
        "--reason",
        "--report-md",
        "--rho",
        "--rollback",
        "--rounding",
        "--rules-file",
        "--run-id",
        "--save-id",
        "--scale-max",
        "--scale-min",
        "--scope",
        "--set",
        "--skill-mode",
        "--skip",
        "--slot",
        "--sof-out",
        "--source-id",
        "--spec",
        "--stage",
        "--style",
        "--subgroup-col",
        "--suite",
        "--summary-out",
        "--target-recall",
        "--task-id",
        "--template",
        "--thesis-types",
        "--tier",
        "--title",
        "--tool",
        "--top",
        "--traces-dir",
        "--traffic-light-out",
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

# Options whose value-taking polarity depends on the command path (R23-029).
_COMMAND_SCOPED_VALUE_OPTIONS: dict[str, frozenset[tuple[str, ...]]] = {
    "--claims": frozenset({("audit", "prepare-entailment")}),
    "--save": frozenset({("verify", "source")}),
}

_GLOBAL_BOOL_FLAGS: frozenset[str] = frozenset(
    {"--json", "-q", "--quiet", "-v", "--verbose"}
)

# Thread/async-safe ContextVar toggled inside main() when --json is active so argparse errors
# emit structured JSON envelopes without mutating module-global state (R23-056).
_ARGPARSE_ERROR_AS_EXCEPTION_VAR: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ri_argparse_error_as_exception",
    default=False,
)
_ACTIVE_ARGV_VAR: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "ri_active_argv",
    default=(),
)
_INVALID_CHOICE_RE = re.compile(r"invalid choice:\s*'([^']+)'")
_CHOOSE_FROM_RE = re.compile(r"\(choose from ([^)]+)\)")

# Thread/context-isolated stdout capture used by main() to uniformly attach telemetry.duration_ms
# and honor --quiet across all non-streaming CLI commands without modifying core/cli_envelope.py.
_STDOUT_CAPTURE_VAR: contextvars.ContextVar[io.StringIO | None] = contextvars.ContextVar(
    "ri_stdout_capture",
    default=None,
)
_STDOUT_DISPATCH_LOCK = threading.Lock()
_STDOUT_DISPATCH_DEPTH: int = 0
_STDOUT_ORIG: Any = None
_STDOUT_PROXY: _ThreadLocalStdoutProxy | None = None


class _ThreadLocalStdoutProxy:
    """ContextVar-backed stdout proxy preserving real stream attributes (e.g. ``encoding``)."""

    def __init__(self, fallback: Any) -> None:
        self._fallback = fallback

    def _target(self) -> Any:
        buf = _STDOUT_CAPTURE_VAR.get()
        return buf if buf is not None else self._fallback

    def write(self, data: str) -> int:
        return int(self._target().write(data))

    def writelines(self, lines: Any) -> None:
        self._target().writelines(lines)

    def flush(self) -> None:
        self._target().flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._fallback, name)


@contextlib.contextmanager
def _capture_thread_stdout() -> Iterator[tuple[io.StringIO, Any]]:
    """Capture ``sys.stdout`` strictly for the current thread/context while staying capsys-safe."""
    global _STDOUT_DISPATCH_DEPTH, _STDOUT_ORIG, _STDOUT_PROXY

    buf = io.StringIO()
    with _STDOUT_DISPATCH_LOCK:
        if _STDOUT_DISPATCH_DEPTH == 0:
            _STDOUT_ORIG = sys.stdout
            _STDOUT_PROXY = _ThreadLocalStdoutProxy(_STDOUT_ORIG)
            sys.stdout = _STDOUT_PROXY  # type: ignore[assignment]
        _STDOUT_DISPATCH_DEPTH += 1
        real_stdout = _STDOUT_ORIG

    token = _STDOUT_CAPTURE_VAR.set(buf)
    try:
        yield buf, real_stdout
    finally:
        _STDOUT_CAPTURE_VAR.reset(token)
        with _STDOUT_DISPATCH_LOCK:
            _STDOUT_DISPATCH_DEPTH -= 1
            if _STDOUT_DISPATCH_DEPTH == 0:
                if sys.stdout is _STDOUT_PROXY:
                    sys.stdout = _STDOUT_ORIG
                _STDOUT_PROXY = None
                _STDOUT_ORIG = None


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


def _find_active_subparser(
    parser: argparse.ArgumentParser,
    argv: Sequence[str],
) -> argparse.ArgumentParser:
    """Walk ``parser`` down recognized command tokens in ``argv`` to locate the active node."""
    cur = parser
    cmd_path = _extract_command_path(argv, max_depth=3)
    for tok in cmd_path:
        sub_actions = [a for a in cur._actions if isinstance(a, argparse._SubParsersAction)]
        if not sub_actions:
            break
        choices = sub_actions[0].choices
        if not isinstance(choices, dict) or tok not in choices:
            break
        nxt = choices[tok]
        if not isinstance(nxt, argparse.ArgumentParser):
            break
        cur = nxt
    return cur


def _collect_parser_choices_and_flags(
    base_parser: argparse.ArgumentParser,
    active_parser: argparse.ArgumentParser,
) -> tuple[list[str], list[str]]:
    subcommands: list[str] = []
    for action in active_parser._actions:
        if isinstance(action, argparse._SubParsersAction) and isinstance(action.choices, dict):
            subcommands.extend(str(k) for k in action.choices)

    flags: set[str] = set()
    for node in (base_parser, active_parser):
        for action in node._actions:
            for opt in action.option_strings:
                flags.add(opt)

    return sorted(set(subcommands)), sorted(flags)


def _suggest_argparse_corrections(
    parser: argparse.ArgumentParser,
    error_message: str,
    argv: Sequence[str] | None = None,
) -> list[str]:
    """Compute stdlib ``difflib.get_close_matches`` suggestions for unknown commands or flags."""
    active = _find_active_subparser(parser, argv or ())
    subcommands, flags = _collect_parser_choices_and_flags(parser, active)
    suggestions: list[str] = []
    seen: set[str] = set()

    def _extend(items: Sequence[str]) -> None:
        for item in items:
            if item not in seen:
                seen.add(item)
                suggestions.append(item)

    choice_match = _INVALID_CHOICE_RE.search(error_message)
    if choice_match is not None:
        bad_token = choice_match.group(1).strip()
        msg_choices: list[str] = []
        cf_match = _CHOOSE_FROM_RE.search(error_message)
        if cf_match is not None:
            for raw_item in cf_match.group(1).split(","):
                cleaned = raw_item.strip().strip("'\"")
                if cleaned:
                    msg_choices.append(cleaned)
        candidates = msg_choices or subcommands
        if bad_token and candidates:
            _extend(difflib.get_close_matches(bad_token, candidates, n=3, cutoff=0.55))

    unrec_marker = "unrecognized arguments:"
    if unrec_marker in error_message:
        tail = error_message.split(unrec_marker, 1)[1].strip()
        for raw_tok in tail.split():
            if raw_tok.startswith("-"):
                flag_tok = raw_tok.split("=", 1)[0]
                _extend(difflib.get_close_matches(flag_tok, flags, n=3, cutoff=0.6))
            elif subcommands:
                _extend(difflib.get_close_matches(raw_tok, subcommands, n=3, cutoff=0.55))

    return suggestions[:5]


class _ArgparseUsageError(Exception):
    """Internal exception raised when argparse detects a usage error in --json mode."""

    def __init__(self, prog: str, message: str) -> None:
        super().__init__(message)
        self.prog = prog
        self.message = message


class _ResearchIntelArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass that allows ``main()`` to emit JSON envelopes on usage errors."""

    def error(self, message: str) -> NoReturn:
        if _ARGPARSE_ERROR_AS_EXCEPTION_VAR.get():
            raise _ArgparseUsageError(self.prog, message)
        suggestions = _suggest_argparse_corrections(self, message, _ACTIVE_ARGV_VAR.get())
        if suggestions:
            hint = ", ".join(suggestions)
            super().error(f"{message}\nDid you mean: {hint}?")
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
    return parent


GLOBAL_PARENT_PARSER: argparse.ArgumentParser = _make_global_parent()


def clear_parser_cache() -> None:
    """Clear cached ArgumentParser instances (useful after dynamic plugin/module changes)."""
    _PARSER_CACHE.clear()


def _elapsed_ms(start_perf: float) -> float:
    return round(max(0.0, (time.perf_counter() - start_perf) * 1000.0), 3)


def _emit_cli_error(
    command: str,
    *,
    code: str,
    message: str,
    exit_code: int = 2,
    as_json: bool = False,
    remediation: str | None = None,
    details: dict[str, Any] | None = None,
    source_id: str | None = None,
    duration_ms: float | None = None,
) -> int:
    """Emit a CliEnvelope error with stdlib JSON fallback if core/pydantic is unavailable."""
    telemetry: dict[str, Any] = {}
    if duration_ms is not None:
        telemetry["duration_ms"] = duration_ms
    try:
        from research_intel.core.cli_envelope import emit_result
        from research_intel.schemas.common import CliMessage

        return emit_result(
            command,
            ok=False,
            exit_code=exit_code,
            as_json=as_json,
            telemetry=telemetry,
            errors=[
                CliMessage(
                    code=code,
                    message=message,
                    source_id=source_id,
                    remediation=remediation,
                    details=dict(details or {}),
                )
            ],
        )
    except Exception:  # noqa: BLE001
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
                        "source_id": source_id,
                        "remediation": remediation,
                        "details": dict(details or {}),
                    }
                ],
                "provenance_event_id": None,
                "telemetry": telemetry,
            }
            print(
                json.dumps(fallback, ensure_ascii=False, indent=2, allow_nan=False),
                file=sys.stdout,
            )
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


def _extract_command_path(argv: Sequence[str], *, max_depth: int = 2) -> tuple[str, ...]:
    """Extract up to ``max_depth`` leading command/subcommand tokens ignoring global flags."""
    path: list[str] = []
    idx = 0
    total = len(argv)
    while idx < total and len(path) < max_depth:
        token = argv[idx]
        if token == "--":
            break
        if token in _GLOBAL_BOOL_FLAGS:
            idx += 1
            continue
        if token == "--workspace" and idx + 1 < total:
            idx += 2
            continue
        if token.startswith("--workspace="):
            idx += 1
            continue
        if token.startswith("-"):
            break
        path.append(token)
        idx += 1
    return tuple(path)


def _action_takes_value(action: argparse.Action) -> bool:
    return not (
        action.nargs == 0
        or isinstance(
            action,
            (
                argparse._StoreConstAction,
                argparse._AppendConstAction,
                argparse._CountAction,
                argparse._HelpAction,
                argparse._VersionAction,
                argparse.BooleanOptionalAction,
            ),
        )
    )


def _is_stub_parser(parser: argparse.ArgumentParser) -> bool:
    return any(
        action.dest == "remainder" and action.nargs == argparse.REMAINDER
        for action in parser._actions
    )


def _resolve_parser_value_options(
    parser: argparse.ArgumentParser,
    cmd_path: tuple[str, ...],
) -> frozenset[str] | None:
    """Introspect live ``argparse`` actions along ``cmd_path`` to get exact value-taking flags."""
    if not cmd_path:
        return None
    cur: argparse.ArgumentParser = parser
    matched_any = False
    for tok in cmd_path:
        sub_actions = [
            a for a in cur._actions if isinstance(a, argparse._SubParsersAction)
        ]
        if not sub_actions:
            break
        choices = sub_actions[0].choices
        if not isinstance(choices, dict) or tok not in choices:
            break
        nxt = choices[tok]
        if not isinstance(nxt, argparse.ArgumentParser):
            break
        cur = nxt
        matched_any = True
    if not matched_any or _is_stub_parser(cur):
        return None

    value_opts: set[str] = set()
    for action in cur._actions:
        if not action.option_strings:
            continue
        if _action_takes_value(action):
            for opt in action.option_strings:
                if opt != "--workspace":
                    value_opts.add(opt)
    return frozenset(value_opts)


def _static_value_options_for_path(cmd_path: tuple[str, ...]) -> frozenset[str]:
    extras: set[str] = set()
    for opt, paths in _COMMAND_SCOPED_VALUE_OPTIONS.items():
        if cmd_path in paths or (cmd_path[:1] in paths):
            extras.add(opt)
    return _VALUE_TAKING_OPTIONS | extras if extras else _VALUE_TAKING_OPTIONS


def _hoist_global_flags(
    argv: Sequence[str],
    *,
    parser: argparse.ArgumentParser | None = None,
) -> list[str]:
    """Allow global flags anywhere before ``--`` without stealing option argument values.

    Command-aware: resolves polarity collisions (such as ``--claims`` on
    ``check stats-integrity`` vs ``audit prepare-entailment`` and ``--save`` on
    ``verify source`` vs discovery commands) using either the loaded ``parser`` or
    the command-scoped option table.
    """
    cmd_path = _extract_command_path(argv)
    live_opts = _resolve_parser_value_options(parser, cmd_path) if parser is not None else None
    value_options = live_opts if live_opts is not None else _static_value_options_for_path(cmd_path)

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
        if token in value_options and idx + 1 < total:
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
            "(zero LLM calls in Layer 0)."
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
    subparsers = cast(
        "argparse._SubParsersAction[argparse.ArgumentParser]",
        parser.add_subparsers(dest="command", metavar="<command>"),
    )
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


def _is_streaming_command(args: argparse.Namespace) -> bool:
    return getattr(args, "command", None) == "mcp" and getattr(args, "mcp_action", None) == "serve"


def _emit_postprocessed_stdout(
    captured: str,
    out_stream: Any,
    *,
    as_json: bool,
    quiet: bool,
    exit_code: int,
    duration_ms: float,
) -> None:
    """Attach centralized ``telemetry.duration_ms`` (JSON) and honor ``--quiet`` (human mode)."""
    if not captured:
        return
    if as_json:
        stripped = captured.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = None
            if (
                isinstance(parsed, dict)
                and parsed.get("schema_version") == "2.0.0"
                and isinstance(parsed.get("telemetry"), dict)
            ):
                parsed["telemetry"].setdefault("duration_ms", duration_ms)
                out_stream.write(
                    json.dumps(parsed, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
                )
                out_stream.flush()
                return
        out_stream.write(captured)
        out_stream.flush()
        return

    if quiet and exit_code == 0:
        return
    out_stream.write(captured)
    out_stream.flush()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning an ``ExitCode`` integer."""
    t0 = time.perf_counter()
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
                    duration_ms=_elapsed_ms(t0),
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
            duration_ms=_elapsed_ms(t0),
        )

    # Re-hoist with live target subparser introspection so custom/new options never collide.
    hoisted_argv = _hoist_global_flags(raw_argv, parser=parser)
    as_json_hint = _has_hoisted_json_flag(hoisted_argv)

    token = _ARGPARSE_ERROR_AS_EXCEPTION_VAR.set(as_json_hint)
    argv_token = _ACTIVE_ARGV_VAR.set(tuple(hoisted_argv))
    try:
        args = parser.parse_args(hoisted_argv)
    except _ArgparseUsageError as exc:
        suggestions = _suggest_argparse_corrections(parser, exc.message, hoisted_argv)
        remediation = (
            f"Did you mean: {', '.join(suggestions)}? "
            f"Run '{exc.prog} --help' to inspect valid subcommands and options."
            if suggestions
            else f"Run '{exc.prog} --help' to inspect valid subcommands and options."
        )
        return _emit_cli_error(
            exc.prog,
            code="ARGPARSE_ERROR",
            message=exc.message,
            exit_code=2,
            as_json=True,
            remediation=remediation,
            details={"suggestions": suggestions} if suggestions else None,
            duration_ms=_elapsed_ms(t0),
        )
    except SystemExit as exc:
        if exc.code is None:
            return 0
        return int(exc.code) if isinstance(exc.code, int) else 1
    finally:
        _ACTIVE_ARGV_VAR.reset(argv_token)
        _ARGPARSE_ERROR_AS_EXCEPTION_VAR.reset(token)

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
                duration_ms=_elapsed_ms(t0),
            )
        parser.print_help(sys.stdout)
        sys.stdout.flush()
        return 2

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    streaming = _is_streaming_command(args)

    try:
        if streaming:
            return int(handler(args))
        with _capture_thread_stdout() as (captured_buf, real_stdout):
            rc = int(handler(args))
        _emit_postprocessed_stdout(
            captured_buf.getvalue(),
            real_stdout,
            as_json=as_json,
            quiet=quiet,
            exit_code=rc,
            duration_ms=_elapsed_ms(t0),
        )
        return rc
    except KeyboardInterrupt:
        return 1
    except Exception as exc:  # noqa: BLE001
        cmd = f"ri {args.command}" if getattr(args, "command", None) else "ri"
        verbose = bool(getattr(args, "verbose", False))

        # Structured ResearchIntelError subclasses carry deterministic exit codes & redaction.
        try:
            from research_intel.core.errors import ResearchIntelError

            if isinstance(exc, ResearchIntelError):
                cli_msg = exc.to_cli_message()
                return _emit_cli_error(
                    cmd,
                    code=cli_msg.code,
                    message=cli_msg.message,
                    exit_code=int(exc.exit_code),
                    as_json=as_json,
                    source_id=cli_msg.source_id,
                    remediation=cli_msg.remediation,
                    details=cli_msg.details or None,
                    duration_ms=_elapsed_ms(t0),
                )
        except Exception:  # noqa: BLE001
            pass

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
            duration_ms=_elapsed_ms(t0),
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
