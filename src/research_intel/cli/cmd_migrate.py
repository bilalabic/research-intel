"""CLI command for lossless v0.1 -> v2.0 workspace migration: ``ri migrate-legacy``."""

from __future__ import annotations

import argparse

from research_intel.cli.app import GLOBAL_PARENT_PARSER


def handle_migrate_legacy(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.migrate.legacy import migrate_legacy
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    legacy_dir = getattr(args, "legacy_dir", None)
    out_dir = getattr(args, "out", None)
    in_place = bool(getattr(args, "in_place", False))
    dry_run = bool(getattr(args, "dry_run", False))
    rollback_manifest = getattr(args, "rollback", None)
    allow_dirty = bool(getattr(args, "allow_dirty", False))
    force = bool(getattr(args, "force", False))

    try:
        report = migrate_legacy(
            source_dir=legacy_dir,
            out_dir=out_dir,
            in_place=in_place,
            dry_run=dry_run,
            rollback_manifest=rollback_manifest,
            allow_dirty=allow_dirty,
            force=force,
        )
    except (ValueError, FileNotFoundError) as exc:
        return emit_result(
            "ri migrate-legacy",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="MIGRATE_USAGE_ERROR",
                    message=str(exc),
                    remediation="Run 'ri migrate-legacy --help' to inspect valid options.",
                )
            ],
        )

    ok = bool(report.get("ok", False))
    warnings = [CliMessage(code="MIGRATE_WARNING", message=w) for w in report.get("warnings", [])]
    errors = [CliMessage(code="MIGRATE_ERROR", message=e) for e in report.get("errors", [])]

    return emit_result(
        "ri migrate-legacy",
        ok=ok,
        exit_code=ExitCode.OK if ok else ExitCode.USAGE_ERROR,
        as_json=as_json,
        workspace_id=report.get("workspace_id"),
        locale="tr" if report.get("workspace_id") else None,
        warnings=warnings,
        errors=errors,
        data=report,
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri migrate-legacy`` command."""
    p_mig = subparsers.add_parser(
        "migrate-legacy",
        parents=[GLOBAL_PARENT_PARSER],
        help="Losslessly migrate a legacy v0.1 tubitak-2209a-kit workspace to v2.0.",
    )
    p_mig.add_argument(
        "legacy_dir",
        nargs="?",
        default=None,
        help="Path to the legacy v0.1 tubitak-2209a-kit directory (omit with --rollback).",
    )
    p_mig.add_argument(
        "--out",
        default=None,
        metavar="DIR",
        help="Target directory for side-by-side lossless v2.0 workspace output.",
    )
    p_mig.add_argument(
        "--in-place",
        action="store_true",
        help="Migrate in place after creating a SHA-256 verified rollback backup.",
    )
    p_mig.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow --in-place migration on a git repository with uncommitted changes.",
    )
    p_mig.add_argument(
        "--force",
        action="store_true",
        help="Allow overwriting an existing v2.0 workspace in the --out target directory.",
    )
    p_mig.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview conversion and validate schemas without writing any files.",
    )
    p_mig.add_argument(
        "--rollback",
        default=None,
        metavar="MANIFEST",
        help=(
            "Restore an --in-place migration byte-for-byte from a backup directory "
            "or manifest.sha256.json."
        ),
    )
    p_mig.set_defaults(handler=handle_migrate_legacy)
