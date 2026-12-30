"""CLI commands for disposable HTTP cache management: ``ri cache status|prune``.

Reads and prunes ``.research/cache/*.json`` directly using ``core/workspace.py``,
``core/security.resolve_safe_path``, and Python stdlib ONLY (zero imports from
``discovery/http_client.py``), preserving non-cache files such as
``retraction_watch.csv``, ``retraction_watch.csv.etag``, subdirectories, and
unrecognized JSON documents.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result, render_kv
from research_intel.core.cli_helpers import (
    extract_workspace_meta,
    make_missing_subcommand_handler,
    try_open_workspace,
)
from research_intel.core.io_utils import _is_retryable_io_error, retry_win_io
from research_intel.core.security import PathEscapeError, resolve_safe_path
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import CliMessage, ExitCode

DEFAULT_PRUNE_OLDER_THAN_DAYS: float = 7.0
MAX_PRUNE_OLDER_THAN_DAYS: float = 365_000.0
MAX_PRUNE_BYTES: int = 1 << 60
_HEX_SHA256_JSON_RE = re.compile(r"^[0-9a-f]{64}\.json$", re.IGNORECASE)
_CACHE_SCHEMA_KEYS: frozenset[str] = frozenset(
    {
        "url",
        "body",
        "status_code",
        "content_type",
        "papers",
        "items",
        "etag",
        "negative",
        "negative_status",
    }
)


@dataclass(frozen=True)
class CacheEntryInfo:
    """Metadata for a single verified disposable cache JSON entry."""

    path: Path
    name: str
    size_bytes: int
    timestamp: datetime
    corrupt: bool = False
    negative: bool = False
    has_etag: bool = False


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _scan_cache_directory(
    ws: Workspace,
) -> tuple[Path, bool, list[CacheEntryInfo], int, int]:
    """Scan ``.research/cache`` safely using ``resolve_safe_path`` without following symlinks.

    Returns ``(cache_dir, exists, cache_entries, non_cache_files_count, symlinks_skipped)``.
    """
    raw_research_dir = ws.root / ".research"
    if raw_research_dir.is_symlink():
        raise PathEscapeError(f"Symlinked research directory rejected: {raw_research_dir}")
    raw_cache_dir = raw_research_dir / "cache"
    if raw_cache_dir.is_symlink():
        raise PathEscapeError(f"Symlinked cache directory rejected: {raw_cache_dir}")
    cache_dir = resolve_safe_path(ws.root, ".research/cache")
    if not cache_dir.is_dir():
        return cache_dir, False, [], 0, 0

    entries: list[CacheEntryInfo] = []
    non_cache_files = 0
    symlinks_skipped = 0

    for child in sorted(cache_dir.iterdir(), key=lambda p: p.name):
        if child.is_symlink():
            symlinks_skipped += 1
            continue
        if not child.is_file():
            continue
        if child.name.startswith(".ri_tmp_"):
            non_cache_files += 1
            continue

        confined = resolve_safe_path(cache_dir, child.name)
        if confined.suffix.lower() != ".json":
            non_cache_files += 1
            continue

        try:
            st = confined.stat()
        except OSError:
            continue

        mtime_dt = datetime.fromtimestamp(st.st_mtime, tz=UTC)
        is_hex_cache_name = bool(_HEX_SHA256_JSON_RE.match(confined.name))

        def _read_entry(target_path: Path = confined) -> str:
            return target_path.read_text(encoding="utf-8")

        try:
            raw_text = retry_win_io(_read_entry)
        except FileNotFoundError:
            # Concurrently evicted/pruned between iterdir() and read_text().
            continue
        except UnicodeDecodeError:
            if is_hex_cache_name:
                entries.append(
                    CacheEntryInfo(
                        path=confined,
                        name=confined.name,
                        size_bytes=int(st.st_size),
                        timestamp=mtime_dt,
                        corrupt=True,
                    )
                )
            else:
                non_cache_files += 1
            continue
        except OSError as exc:
            if _is_retryable_io_error(exc) or isinstance(exc, PermissionError):
                # Live file transiently locked by another writer/AV; never mark as corrupt.
                continue
            if is_hex_cache_name:
                entries.append(
                    CacheEntryInfo(
                        path=confined,
                        name=confined.name,
                        size_bytes=int(st.st_size),
                        timestamp=mtime_dt,
                        corrupt=True,
                    )
                )
            else:
                non_cache_files += 1
            continue

        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            if is_hex_cache_name:
                entries.append(
                    CacheEntryInfo(
                        path=confined,
                        name=confined.name,
                        size_bytes=int(st.st_size),
                        timestamp=mtime_dt,
                        corrupt=True,
                    )
                )
            else:
                non_cache_files += 1
            continue

        if not isinstance(parsed, dict):
            if is_hex_cache_name:
                entries.append(
                    CacheEntryInfo(
                        path=confined,
                        name=confined.name,
                        size_bytes=int(st.st_size),
                        timestamp=mtime_dt,
                        corrupt=True,
                    )
                )
            else:
                non_cache_files += 1
            continue

        has_cache_schema = "fetched_utc" in parsed and bool(
            _CACHE_SCHEMA_KEYS.intersection(parsed.keys())
        )
        if not is_hex_cache_name and not has_cache_schema:
            non_cache_files += 1
            continue

        ts = (
            _parse_iso_utc(parsed.get("fetched_utc"))
            or _parse_iso_utc(parsed.get("last_accessed_utc"))
            or mtime_dt
        )
        status_code = parsed.get("status_code")
        is_negative = (
            parsed.get("negative_status") is not None
            or bool(parsed.get("negative"))
            or (isinstance(status_code, int) and status_code in {404, 410})
        )
        has_etag = isinstance(parsed.get("etag"), str) and bool(parsed["etag"].strip())
        entries.append(
            CacheEntryInfo(
                path=confined,
                name=confined.name,
                size_bytes=int(st.st_size),
                timestamp=ts,
                corrupt=False,
                negative=is_negative,
                has_etag=has_etag,
            )
        )

    return cache_dir, True, entries, non_cache_files, symlinks_skipped


def inspect_cache_status(
    ws: Workspace,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Inspect ``.research/cache/*.json`` statistics without mutating disk."""
    ref_now = (now or datetime.now(UTC)).astimezone(UTC)
    cache_dir, exists, entries, non_cache_files, symlinks_skipped = _scan_cache_directory(ws)

    total_bytes = sum(e.size_bytes for e in entries)
    valid_count = sum(1 for e in entries if not e.corrupt)
    corrupt_count = sum(1 for e in entries if e.corrupt)
    negative_count = sum(1 for e in entries if e.negative)
    etag_count = sum(1 for e in entries if e.has_etag)

    lt_24h = 0
    d1_to_7d = 0
    gt_7d = 0
    for entry in entries:
        age_sec = max(0.0, (ref_now - entry.timestamp).total_seconds())
        if age_sec < 86_400.0:
            lt_24h += 1
        elif age_sec <= 7.0 * 86_400.0:
            d1_to_7d += 1
        else:
            gt_7d += 1

    oldest_utc = _format_utc(min(e.timestamp for e in entries)) if entries else None
    newest_utc = _format_utc(max(e.timestamp for e in entries)) if entries else None

    return {
        "cache_dir": str(cache_dir),
        "exists": exists,
        "entry_count": len(entries),
        "valid_entries": valid_count,
        "corrupt_entries": corrupt_count,
        "negative_entries": negative_count,
        "etag_entries": etag_count,
        "non_cache_files": non_cache_files,
        "symlinks_skipped": symlinks_skipped,
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024.0 * 1024.0), 4),
        "oldest_utc": oldest_utc,
        "newest_utc": newest_utc,
        "age_buckets": {
            "lt_24h": lt_24h,
            "d1_to_7d": d1_to_7d,
            "gt_7d": gt_7d,
        },
    }


def prune_cache(
    ws: Workspace,
    *,
    older_than_days: float | None = None,
    max_mb: float | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Safely prune ``.research/cache/*.json`` entries matching age or size budgets."""
    if older_than_days is not None:
        if (
            not math.isfinite(older_than_days)
            or older_than_days < 0.0
            or older_than_days > MAX_PRUNE_OLDER_THAN_DAYS
            or not math.isfinite(older_than_days * 86_400.0)
        ):
            raise ValueError(
                f"--older-than-days must be a finite number between 0 and "
                f"{int(MAX_PRUNE_OLDER_THAN_DAYS)}."
            )
    max_bytes_limit: int | None = None
    if max_mb is not None:
        max_bytes_float = max_mb * 1_048_576.0 if math.isfinite(max_mb) else math.inf
        if (
            not math.isfinite(max_mb)
            or max_mb < 0.0
            or not math.isfinite(max_bytes_float)
            or max_bytes_float > float(MAX_PRUNE_BYTES)
        ):
            raise ValueError(
                "--max-mb must be a finite non-negative number within the safe size ceiling."
            )
        max_bytes_limit = int(max_bytes_float)

    effective_older_days = (
        DEFAULT_PRUNE_OLDER_THAN_DAYS
        if older_than_days is None and max_mb is None
        else older_than_days
    )
    prune_corrupt_default = older_than_days is None and max_mb is None

    ref_now = (now or datetime.now(UTC)).astimezone(UTC)
    cache_dir, exists, entries, non_cache_files, symlinks_skipped = _scan_cache_directory(ws)

    # Sort oldest-first deterministically so age and max-mb pruning evict oldest first.
    ordered = sorted(entries, key=lambda e: (e.timestamp, e.name))
    selected: dict[str, tuple[CacheEntryInfo, str]] = {}

    if effective_older_days is not None:
        cutoff_sec = effective_older_days * 86_400.0
        for entry in ordered:
            age_sec = (ref_now - entry.timestamp).total_seconds()
            if effective_older_days == 0.0 or age_sec >= cutoff_sec:
                selected[entry.name] = (entry, "older_than_days")

    if prune_corrupt_default:
        for entry in ordered:
            if entry.corrupt and entry.name not in selected:
                selected[entry.name] = (entry, "corrupt")

    remaining_after_age = [e for e in ordered if e.name not in selected]
    remaining_bytes = sum(e.size_bytes for e in remaining_after_age)

    if max_bytes_limit is not None:
        for entry in remaining_after_age:
            if remaining_bytes <= max_bytes_limit:
                break
            selected[entry.name] = (entry, "max_mb")
            remaining_bytes -= entry.size_bytes

    reasons: dict[str, int] = {"older_than_days": 0, "max_mb": 0, "corrupt": 0}
    pruned_files: list[str] = []
    locked_skipped_files: list[str] = []
    reclaimed_bytes = 0

    raw_research_dir = ws.root / ".research"
    raw_cache_dir = raw_research_dir / "cache"
    for name in sorted(selected.keys()):
        entry, reason = selected[name]
        # Verify directory & entry are NOT symlinks BEFORE resolve_safe_path() and unlink().
        if raw_research_dir.is_symlink() or raw_cache_dir.is_symlink() or cache_dir.is_symlink():
            raise PathEscapeError(f"Symlinked cache directory rejected: {cache_dir}")
        raw_entry = cache_dir / entry.name
        if raw_entry.is_symlink():
            symlinks_skipped += 1
            continue
        confined = resolve_safe_path(cache_dir, entry.name)
        if raw_entry.is_symlink() or confined.is_symlink() or not confined.is_file():
            continue
        if not dry_run:
            def _unlink_entry(target_path: Path = raw_entry) -> None:
                target_path.unlink()

            try:
                retry_win_io(_unlink_entry)
            except FileNotFoundError:
                continue
            except PermissionError:
                locked_skipped_files.append(entry.name)
                continue
            except OSError as exc:
                if _is_retryable_io_error(exc):
                    locked_skipped_files.append(entry.name)
                    continue
                raise
        pruned_files.append(entry.name)
        reclaimed_bytes += entry.size_bytes
        reasons[reason] = reasons.get(reason, 0) + 1

    final_remaining_entries = len(entries) - len(pruned_files)
    final_remaining_bytes = max(0, sum(e.size_bytes for e in entries) - reclaimed_bytes)

    return {
        "cache_dir": str(cache_dir),
        "exists": exists,
        "dry_run": bool(dry_run),
        "older_than_days": effective_older_days,
        "max_mb": max_mb,
        "scanned_entries": len(entries),
        "pruned_count": len(pruned_files),
        "reclaimed_bytes": reclaimed_bytes,
        "reclaimed_mb": round(reclaimed_bytes / (1024.0 * 1024.0), 4),
        "remaining_entries": final_remaining_entries,
        "remaining_bytes": final_remaining_bytes,
        "remaining_mb": round(final_remaining_bytes / (1024.0 * 1024.0), 4),
        "non_cache_files_preserved": non_cache_files,
        "symlinks_skipped": symlinks_skipped,
        "locked_skipped": len(locked_skipped_files),
        "pruned_files": pruned_files,
        "reasons": reasons,
    }


def handle_cache_status(args: argparse.Namespace) -> int:
    command = "ri cache status"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, err_code = try_open_workspace(args, command)
    if err_code is not None or ws is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    ws_id, locale, gates = extract_workspace_meta(ws)
    try:
        status = inspect_cache_status(ws)
    except PathEscapeError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.GATE_BLOCKED,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[CliMessage(code="CACHE_BOUNDARY_VIOLATION", message=str(exc))],
        )

    human_text: str | None = None
    if not as_json:
        human_text = "\n".join(
            [
                f"[OK] {command} ({ws_id or ws.root.name})",
                render_kv(
                    [
                        ("cache_dir", status["cache_dir"]),
                        ("exists", status["exists"]),
                        ("entries", status["entry_count"]),
                        ("valid_entries", status["valid_entries"]),
                        ("corrupt_entries", status["corrupt_entries"]),
                        ("negative_entries", status["negative_entries"]),
                        ("etag_entries", status["etag_entries"]),
                        ("non_cache_files", status["non_cache_files"]),
                        ("total_size", f"{status['total_mb']:.4f} MB ({status['total_bytes']} B)"),
                        ("oldest_utc", status["oldest_utc"] or "-"),
                        ("newest_utc", status["newest_utc"] or "-"),
                    ],
                    indent="  ",
                ),
            ]
        )

    return emit_result(
        command,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        quiet=quiet,
        human_text=human_text,
        data=status,
    )


def handle_cache_prune(args: argparse.Namespace) -> int:
    command = "ri cache prune"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, err_code = try_open_workspace(args, command)
    if err_code is not None or ws is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    ws_id, locale, gates = extract_workspace_meta(ws)
    older_than_days = getattr(args, "older_than_days", None)
    max_mb = getattr(args, "max_mb", None)
    dry_run = bool(getattr(args, "dry_run", False))

    try:
        report = prune_cache(
            ws,
            older_than_days=older_than_days,
            max_mb=max_mb,
            dry_run=dry_run,
        )
    except ValueError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[CliMessage(code="INVALID_PRUNE_OPTION", message=str(exc))],
        )
    except PathEscapeError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.GATE_BLOCKED,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[CliMessage(code="CACHE_BOUNDARY_VIOLATION", message=str(exc))],
        )

    human_text: str | None = None
    if not as_json:
        action_label = "Would prune" if dry_run else "Pruned"
        human_text = "\n".join(
            [
                f"[OK] {command} ({ws_id or ws.root.name})",
                render_kv(
                    [
                        ("dry_run", report["dry_run"]),
                        ("action", f"{action_label} {report['pruned_count']} cache file(s)"),
                        (
                            "reclaimed",
                            f"{report['reclaimed_mb']:.4f} MB ({report['reclaimed_bytes']} B)",
                        ),
                        (
                            "remaining",
                            f"{report['remaining_entries']} file(s), "
                            f"{report['remaining_mb']:.4f} MB",
                        ),
                        ("non_cache_preserved", report["non_cache_files_preserved"]),
                    ],
                    indent="  ",
                ),
            ]
        )

    warnings: list[CliMessage] = []
    if report.get("locked_skipped", 0) > 0:
        warnings.append(
            CliMessage(
                code="CACHE_LOCKED_FILES_SKIPPED",
                message=(
                    f"Skipped {report['locked_skipped']} locked cache file(s) currently in use; "
                    "re-run 'ri cache prune' once concurrent operations finish."
                ),
            )
        )

    return emit_result(
        command,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        quiet=quiet,
        human_text=human_text,
        warnings=warnings,
        data=report,
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri cache status|prune`` subcommands."""
    p_cache = subparsers.add_parser(
        "cache",
        parents=[GLOBAL_PARENT_PARSER],
        help="Inspect status and safely prune disposable HTTP cache entries (.research/cache/).",
    )
    p_cache.set_defaults(
        handler=make_missing_subcommand_handler(
            p_cache,
            "ri cache",
            valid_subcommands=("status", "prune"),
        )
    )
    sub = p_cache.add_subparsers(dest="cache_action", metavar="<status|prune>")

    p_status = sub.add_parser(
        "status",
        parents=[GLOBAL_PARENT_PARSER],
        help="Show entry counts, disk usage, and age distribution of .research/cache/*.json.",
    )
    p_status.set_defaults(handler=handle_cache_status)

    p_prune = sub.add_parser(
        "prune",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Safely prune old or oversized .research/cache/*.json entries "
            "without touching non-cache files."
        ),
    )
    p_prune.add_argument(
        "--older-than-days",
        type=float,
        default=None,
        metavar="N",
        help="Delete cache JSON entries older than N days (default 7 when no limit is given).",
    )
    p_prune.add_argument(
        "--max-mb",
        type=float,
        default=None,
        metavar="M",
        help="Evict oldest cache JSON entries until total cache size is <= M MiB.",
    )
    p_prune.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview entries that would be pruned without deleting any files.",
    )
    p_prune.set_defaults(handler=handle_cache_prune)


__all__ = [
    "DEFAULT_PRUNE_OLDER_THAN_DAYS",
    "CacheEntryInfo",
    "handle_cache_prune",
    "handle_cache_status",
    "inspect_cache_status",
    "prune_cache",
    "register",
]
