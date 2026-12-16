"""Zero-collision pluggable CLI router for ``ri``.

Registration contract for every ``src/research_intel/cli/cmd_*.py`` module::

    def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
        parser = subparsers.add_parser("mycmd", parents=[GLOBAL_PARENT_PARSER], help="...")
        parser.set_defaults(handler=handle_mycmd)

    def handle_mycmd(args: argparse.Namespace) -> int:
        # args.json (bool) and args.workspace (str | None) are always populated.
        return int(ExitCode.OK)
"""

from __future__ import annotations

import argparse
import importlib
import sys
from collections.abc import Sequence

from research_intel import __version__
from research_intel.core.cli_envelope import emit_result
from research_intel.core.io_utils import configure_utf8_stdio
from research_intel.core.security import redact_secrets
from research_intel.schemas.common import CliMessage, ExitCode

# Ordered list of (module_path, fallback_stub_command_names).
# Wave 2 teams add their own cmd_*.py file without ever touching cli/app.py.
COMMAND_MODULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("research_intel.cli.cmd_workspace", ("init", "status", "doctor", "config")),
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
)


def _make_global_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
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
    return parent


GLOBAL_PARENT_PARSER: argparse.ArgumentParser = _make_global_parent()


def _make_stub_handler(cmd_name: str, module_name: str):
    def _stub(args: argparse.Namespace) -> int:
        return emit_result(
            f"ri {cmd_name}",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=bool(getattr(args, "json", False)),
            errors=[
                CliMessage(
                    code="COMMAND_NOT_REGISTERED",
                    message=(
                        f"Command 'ri {cmd_name}' is not yet registered "
                        f"(module '{module_name}' is not present)."
                    ),
                    remediation=(
                        f"Implement {module_name}.register(subparsers) to enable this command."
                    ),
                )
            ],
        )

    return _stub


def _register_stubs(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    module_name: str,
    cmd_names: tuple[str, ...],
) -> None:
    for cmd_name in cmd_names:
        stub_parser = subparsers.add_parser(
            cmd_name,
            parents=[GLOBAL_PARENT_PARSER],
            help=f"[not yet registered] Provided by {module_name.rsplit('.', 1)[-1]}",
        )
        stub_parser.add_argument("remainder", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
        stub_parser.set_defaults(handler=_make_stub_handler(cmd_name, module_name))


def _hoist_global_flags(argv: Sequence[str]) -> list[str]:
    """Allow ``--json`` and ``--workspace`` anywhere before ``--`` across all subcommands."""
    hoisted: list[str] = []
    rest: list[str] = []
    idx = 0
    total = len(argv)
    while idx < total:
        token = argv[idx]
        if token == "--":
            rest.extend(argv[idx:])
            break
        if token == "--json":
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
        rest.append(token)
        idx += 1
    return hoisted + rest


def build_parser() -> argparse.ArgumentParser:
    """Build top-level ``ri`` ArgumentParser and dynamically register available cmd_* modules."""
    parser = argparse.ArgumentParser(
        prog="ri",
        description=(
            "Research Intelligence Kit — deterministic academic research kernel "
            "(zero LLM calls in Layer 1)."
        ),
    )
    parser.add_argument(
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

    subparsers = parser.add_subparsers(dest="command", metavar="<command>")

    for module_name, stub_commands in COMMAND_MODULES:
        try:
            mod = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name == module_name:
                _register_stubs(subparsers, module_name, stub_commands)
                continue
            raise
        register_fn = getattr(mod, "register", None)
        if not callable(register_fn):
            raise RuntimeError(
                f"CLI module {module_name!r} must expose callable register(subparsers)"
            )
        register_fn(subparsers)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning an ``ExitCode`` integer."""
    configure_utf8_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()

    if not raw_argv:
        parser.print_help(sys.stdout)
        return int(ExitCode.USAGE_ERROR)

    args = parser.parse_args(_hoist_global_flags(raw_argv))
    handler = getattr(args, "handler", None)
    if not callable(handler):
        parser.print_help(sys.stdout)
        return int(ExitCode.USAGE_ERROR)

    try:
        return int(handler(args))
    except KeyboardInterrupt:
        return int(ExitCode.ERROR)
    except Exception as exc:  # noqa: BLE001
        cmd = f"ri {args.command}" if getattr(args, "command", None) else "ri"
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.ERROR,
            as_json=bool(getattr(args, "json", False)),
            errors=[
                CliMessage(
                    code="UNEXPECTED_ERROR",
                    message=redact_secrets(f"{type(exc).__name__}: {exc}"),
                )
            ],
        )


if __name__ == "__main__":
    raise SystemExit(main())
