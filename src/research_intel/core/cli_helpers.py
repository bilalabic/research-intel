"""Shared CLI helpers for workspace/schema error handling, remediation, and runtime probing."""

from __future__ import annotations

import argparse
import ctypes
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

import research_intel
from research_intel.core.cli_envelope import emit_result
from research_intel.core.security import redact_secrets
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


def extract_workspace_meta(
    ws: Workspace | None,
) -> tuple[str | None, Locale | None, dict[str, str] | None]:
    """Best-effort extraction of ``(workspace_id, locale, capability_gates)`` for CLI envelopes."""
    if ws is None:
        return None, None, None
    ws_id: str | None = None
    locale: Locale | None = None
    gates: dict[str, str] | None = None
    try:
        cfg = ws.load_config()
        ws_id = cfg.workspace_id
        locale = cfg.locale
    except (FileNotFoundError, ValidationError, ValueError, OSError):
        pass
    try:
        gates = ws.load_state().capability_gates.as_status_dict()
    except (FileNotFoundError, ValidationError, ValueError, OSError):
        pass
    return ws_id, locale, gates


def dicts_to_cli_messages(
    items: Sequence[Mapping[str, Any] | CliMessage],
    *,
    default_code: str = "ERROR",
    redact: bool = False,
) -> list[CliMessage]:
    """Convert audit/warning dicts into ``CliMessage`` objects preserving source_id/remediation."""
    out: list[CliMessage] = []
    for item in items:
        if isinstance(item, CliMessage):
            if not redact:
                out.append(item)
            else:
                out.append(
                    item.model_copy(
                        update={
                            "message": redact_secrets(item.message),
                            "remediation": (
                                redact_secrets(item.remediation)
                                if item.remediation is not None
                                else None
                            ),
                        }
                    )
                )
            continue
        code = str(item.get("code") or item.get("id") or default_code)
        raw_msg = str(item.get("message") or code)
        msg = redact_secrets(raw_msg) if redact else raw_msg
        raw_source_id = item.get("source_id")
        source_id = str(raw_source_id) if raw_source_id is not None else None
        raw_remediation = item.get("remediation")
        remediation = (
            (redact_secrets(str(raw_remediation)) if redact else str(raw_remediation))
            if raw_remediation is not None
            else None
        )
        details = {
            str(k): v
            for k, v in item.items()
            if k not in {"code", "message", "source_id", "remediation"} and v is not None
        }
        out.append(
            CliMessage(
                code=code,
                message=msg,
                source_id=source_id,
                remediation=remediation,
                details=details,
            )
        )
    return out


def try_open_workspace(
    args: argparse.Namespace,
    command: str,
    *,
    allow_missing: bool = False,
) -> tuple[Workspace | None, int | None]:
    """Open workspace root without eagerly validating ``workspace.json``.

    Allows diagnostic commands (such as ``ri check gates`` / ``ri check all``) to still
    evaluate corrupt ``workspace.json`` inside CG1 while emitting a clean exit-2 envelope
    when no workspace exists. Explicit ``--workspace`` never silently falls back (AUD-051).
    """
    as_json = bool(getattr(args, "json", False))
    explicit_ws = getattr(args, "workspace", None)

    try:
        ws = Workspace.open(explicit_ws)
        return ws, None
    except FileNotFoundError as exc:
        if allow_missing and explicit_ws is None:
            return None, None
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
        return None, code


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
    ws, err_code = try_open_workspace(args, command, allow_missing=allow_missing)
    if err_code is not None or ws is None:
        return None, None, err_code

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
    "dicts_to_cli_messages",
    "emit_permission_error",
    "extract_workspace_meta",
    "get_console_output_cp",
    "make_missing_subcommand_handler",
    "open_workspace_and_config",
    "try_open_workspace",
]

