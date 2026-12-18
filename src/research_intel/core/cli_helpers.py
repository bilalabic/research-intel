"""Shared CLI helpers for workspace/schema error handling, remediation, and runtime probing."""

from __future__ import annotations

import argparse
import ctypes
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

import research_intel
from research_intel.core.cli_envelope import emit_result
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import CliMessage, ExitCode, Locale

if TYPE_CHECKING:
    from research_intel.schemas.workspace import WorkspaceConfig


def bundled_assets_root() -> Path | None:
    """Return ``research_intel/_bundled`` path when packaged inside a non-editable wheel."""
    pkg_dir = Path(research_intel.__file__).resolve().parent
    bundled = pkg_dir / "_bundled"
    return bundled if bundled.is_dir() else None


def get_console_output_cp() -> int | None:
    """Return Windows console output codepage via Win32 GetConsoleOutputCP (None elsewhere)."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = getattr(ctypes, "windll", None)
        if kernel32 is None:
            return None
        cp = int(kernel32.kernel32.GetConsoleOutputCP())
        return cp if cp > 0 else None
    except (AttributeError, OSError, ValueError):
        return None


def open_workspace_and_config(
    args: argparse.Namespace,
    command: str,
    *,
    allow_missing: bool = False,
) -> tuple[Workspace | None, WorkspaceConfig | None, int | None]:
    """Open workspace and validate ``workspace.json`` with consistent exit-2 diagnostics.

    When ``--workspace`` is explicitly provided, a missing ``workspace.json`` NEVER falls back
    silently even if ``allow_missing=True`` (closes AUD-051).
    """
    as_json = bool(getattr(args, "json", False))
    explicit_ws = getattr(args, "workspace", None)

    try:
        ws = Workspace.open(explicit_ws)
    except FileNotFoundError as exc:
        if allow_missing and explicit_ws is None:
            return None, None, None
        code = emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="WORKSPACE_NOT_FOUND",
                    message=str(exc),
                    remediation=(
                        "Verify '--workspace <dir>' or initialize one with 'ri init <dir>'."
                    ),
                )
            ],
        )
        return None, None, code

    try:
        cfg = ws.load_config()
    except (ValidationError, ValueError, FileNotFoundError) as exc:
        code = emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="WORKSPACE_SCHEMA_ERROR",
                    message=f"Invalid workspace.json at {ws.config_path}: {exc}",
                    remediation=(
                        "Inspect workspace.json for invalid JSON/fields or run 'ri doctor --fix'."
                    ),
                )
            ],
        )
        return None, None, code

    return ws, cfg, None


def emit_permission_error(
    command: str,
    exc: PermissionError,
    *,
    path: Path | str | None = None,
    as_json: bool = False,
    workspace_id: str | None = None,
    locale: Locale | None = None,
) -> int:
    """Emit a Windows-friendly PermissionError envelope with actionable remediation."""
    target = f" ({path})" if path is not None else ""
    return emit_result(
        command,
        ok=False,
        exit_code=ExitCode.ERROR,
        as_json=as_json,
        workspace_id=workspace_id,
        locale=locale,
        errors=[
            CliMessage(
                code="FILE_PERMISSION_ERROR",
                message=f"Permission denied accessing file{target}: {exc}",
                remediation=(
                    "Close the file if it is open in Excel, Word, or a PDF viewer, "
                    "verify write permissions, and retry."
                ),
            )
        ],
    )


def make_missing_subcommand_handler(
    parser: argparse.ArgumentParser,
    command_label: str,
    *,
    valid_subcommands: Sequence[str] | None = None,
) -> Callable[[argparse.Namespace], int]:
    """Create a uniform handler when a command group is invoked without a subcommand."""
    remediation = (
        f"Run '{command_label} <{'|'.join(valid_subcommands)}>' or '{command_label} --help'."
        if valid_subcommands
        else f"Run '{command_label} --help' to list valid subcommands."
    )

    def _handler(args: argparse.Namespace) -> int:
        if bool(getattr(args, "json", False)):
            return emit_result(
                command_label,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=True,
                errors=[
                    CliMessage(
                        code="MISSING_SUBCOMMAND",
                        message=f"Specify a subcommand for '{command_label}'.",
                        remediation=remediation,
                    )
                ],
            )
        parser.print_help(sys.stdout)
        print(f"\n  -> Remediation: {remediation}", file=sys.stdout)
        sys.stdout.flush()
        return int(ExitCode.USAGE_ERROR)

    return _handler


__all__ = [
    "bundled_assets_root",
    "emit_permission_error",
    "get_console_output_cp",
    "make_missing_subcommand_handler",
    "open_workspace_and_config",
]
