"""Unified JSON (RFC 8259 strict) and stdlib human-readable CLI output emitter."""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from research_intel.schemas.common import CliEnvelope, CliMessage, ExitCode, Locale

_GATE_DISPLAY_STATUS: dict[str, str] = {
    "passed": "PASS",
    "pass": "PASS",
    "failed": "FAIL",
    "fail": "FAIL",
    "pending": "PENDING",
    "waived_with_human_approval": "WAIVED",
}


def _normalize_messages(
    items: Sequence[CliMessage | Mapping[str, Any]] | None,
) -> list[CliMessage]:
    if not items:
        return []
    out: list[CliMessage] = []
    for item in items:
        if isinstance(item, CliMessage):
            out.append(item)
        else:
            out.append(CliMessage.model_validate(dict(item)))
    return out


def sanitize_json_value(value: Any) -> Any:
    """Recursively sanitize non-finite floats (NaN/Inf) to None for RFC 8259 JSON compliance."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(v) for v in value]
    return value


def _truncate_cell(text: str, max_width: int) -> str:
    clean = " ".join(text.splitlines()).strip()
    if max_width > 3 and len(clean) > max_width:
        return clean[: max_width - 3] + "..."
    return clean


def _format_scalar(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "-"
        return f"{value:.4f}".rstrip("0").rstrip(".") if abs(value) < 1e6 else f"{value:g}"
    if isinstance(value, (list, tuple)):
        if not value:
            return "(none)"
        if all(not isinstance(item, (dict, list, tuple)) for item in value):
            return ", ".join(_format_scalar(item) for item in value)
        return f"({len(value)} items)"
    if isinstance(value, dict):
        if not value:
            return "(empty)"
        if len(value) <= 4 and all(
            not isinstance(v, (dict, list, tuple)) for v in value.values()
        ):
            return ", ".join(f"{k}={_format_scalar(v)}" for k, v in value.items())
        return f"({len(value)} fields)"
    return str(value)


def render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    indent: str = "  ",
    max_col_width: int = 56,
) -> str:
    """Render a Windows-safe pure-ASCII aligned table using only the Python stdlib."""
    hdrs = [str(h) for h in headers]
    if not hdrs:
        return ""
    str_rows: list[list[str]] = []
    numeric_cols: list[bool] = [True] * len(hdrs)

    for row in rows:
        cells: list[str] = []
        for idx in range(len(hdrs)):
            raw = row[idx] if idx < len(row) else None
            if raw is not None and (isinstance(raw, bool) or not isinstance(raw, (int, float))):
                numeric_cols[idx] = False
            cells.append(_truncate_cell(_format_scalar(raw), max_col_width))
        str_rows.append(cells)

    if not str_rows:
        return f"{indent}(none)"

    widths = [len(h) for h in hdrs]
    for cells in str_rows:
        for idx, cell in enumerate(cells):
            if len(cell) > widths[idx]:
                widths[idx] = len(cell)

    def _fmt_row(cells: Sequence[str], *, align_right: Sequence[bool] | None = None) -> str:
        parts: list[str] = []
        for idx, cell in enumerate(cells):
            if align_right and align_right[idx]:
                parts.append(cell.rjust(widths[idx]))
            else:
                parts.append(cell.ljust(widths[idx]))
        return f"{indent}" + " | ".join(parts)

    lines = [
        _fmt_row(hdrs),
        f"{indent}" + "-+-".join("-" * w for w in widths),
    ]
    for cells in str_rows:
        lines.append(_fmt_row(cells, align_right=numeric_cols))
    return "\n".join(lines)


def render_kv(
    items: Sequence[tuple[str, Any]] | Mapping[str, Any],
    *,
    indent: str = "  ",
) -> str:
    """Render aligned key-value pairs cleanly without Python repr()."""
    pairs = list(items.items()) if isinstance(items, Mapping) else list(items)
    if not pairs:
        return ""
    width = max(len(str(k)) for k, _ in pairs)
    lines: list[str] = []
    for k, v in pairs:
        label = str(k).ljust(width)
        lines.append(f"{indent}{label} : {_format_scalar(v)}")
    return "\n".join(lines)


def render_gates_table(
    capability_gates: Mapping[str, str],
    *,
    indent: str = "  ",
) -> str:
    """Render CG1..CG5 capability gate statuses as a compact stdlib table."""
    if not capability_gates:
        return ""
    rows = [
        (gate_id, _GATE_DISPLAY_STATUS.get(str(status).lower(), str(status).upper()))
        for gate_id, status in capability_gates.items()
    ]
    return render_table(["Gate", "Status"], rows, indent=indent)


def render_messages(
    messages: Sequence[CliMessage],
    *,
    level: str,
    indent: str = "  ",
) -> list[str]:
    """Format warnings/errors with visible remediation lines."""
    lines: list[str] = []
    for msg in messages:
        src_tag = f" ({msg.source_id})" if msg.source_id else ""
        lines.append(f"{indent}[{level} {msg.code}]{src_tag} {msg.message}")
        if msg.remediation:
            lines.append(f"{indent}  -> Remediation: {msg.remediation}")
    return lines


def _format_data_block(data: Mapping[str, Any], *, indent: str = "  ", depth: int = 0) -> list[str]:
    """Recursively render nested payload dicts/lists cleanly (zero raw Python repr())."""
    lines: list[str] = []
    scalar_pairs: list[tuple[str, Any]] = []
    complex_items: list[tuple[str, Any]] = []

    for key, value in data.items():
        if isinstance(value, (dict, list, tuple)):
            complex_items.append((str(key), value))
        else:
            scalar_pairs.append((str(key), value))

    if scalar_pairs:
        lines.append(render_kv(scalar_pairs, indent=indent))

    for key, value in complex_items:
        if isinstance(value, dict):
            if not value:
                lines.append(f"{indent}{key}: (empty)")
                continue
            if all(not isinstance(v, (dict, list, tuple)) for v in value.values()):
                lines.append(f"{indent}{key}:")
                lines.append(render_kv(value, indent=indent + "  "))
            elif all(isinstance(v, dict) for v in value.values()) and depth < 2:
                # Tabulate uniform dict-of-dicts (e.g. gates, checks) when compact.
                sample_keys: list[str] = []
                for sub in value.values():
                    for sk in sub:
                        if sk not in sample_keys and not isinstance(sub[sk], (dict, list)):
                            sample_keys.append(str(sk))
                if 1 <= len(sample_keys) <= 5 and len(value) <= 30:
                    headers = ["Item", *sample_keys]
                    rows = [
                        [sub_key, *(sub_val.get(col) for col in sample_keys)]
                        for sub_key, sub_val in value.items()
                    ]
                    lines.append(f"{indent}{key}:")
                    lines.append(render_table(headers, rows, indent=indent + "  "))
                else:
                    lines.append(f"{indent}{key}:")
                    lines.extend(_format_data_block(value, indent=indent + "  ", depth=depth + 1))
            elif depth < 2:
                lines.append(f"{indent}{key}:")
                lines.extend(_format_data_block(value, indent=indent + "  ", depth=depth + 1))
            else:
                lines.append(f"{indent}{key}: {_format_scalar(value)}")
        elif isinstance(value, (list, tuple)):
            if not value:
                lines.append(f"{indent}{key}: (none)")
            elif all(isinstance(item, dict) for item in value):
                cols: list[str] = []
                for item in value:
                    for col in item:
                        col_s = str(col)
                        if col_s not in cols:
                            cols.append(col_s)
                if len(cols) <= 7:
                    rows = [[item.get(c) for c in cols] for item in value[:25]]
                    lines.append(f"{indent}{key} ({len(value)}):")
                    lines.append(render_table(cols, rows, indent=indent + "  "))
                    if len(value) > 25:
                        lines.append(f"{indent}  ... ({len(value) - 25} more)")
                else:
                    compact_cols = cols[:6]
                    rows = [[item.get(c) for c in compact_cols] for item in value[:25]]
                    lines.append(f"{indent}{key} ({len(value)}):")
                    lines.append(render_table(compact_cols, rows, indent=indent + "  "))
                    if len(value) > 25:
                        lines.append(f"{indent}  ... ({len(value) - 25} more)")
            elif all(not isinstance(item, (dict, list, tuple)) for item in value):
                joined = ", ".join(_format_scalar(item) for item in value)
                if len(value) <= 6 and len(joined) <= 80:
                    lines.append(f"{indent}{key}: {joined}")
                else:
                    lines.append(f"{indent}{key} ({len(value)}):")
                    for item in value[:25]:
                        lines.append(f"{indent}  - {_format_scalar(item)}")
                    if len(value) > 25:
                        lines.append(f"{indent}  ... ({len(value) - 25} more)")
            else:
                lines.append(f"{indent}{key}: ({len(value)} items)")
    return lines


def format_human_envelope(envelope: CliEnvelope) -> tuple[str, str]:
    """Render a ``CliEnvelope`` into deterministic ``(stdout_text, stderr_text)`` blocks."""
    status_label = "OK" if envelope.ok else f"ERROR ({envelope.exit_code})"
    out_lines: list[str] = [f"[{status_label}] {envelope.command}"]
    if envelope.workspace_id:
        out_lines.append(f"  workspace: {envelope.workspace_id}")
    if envelope.capability_gates:
        out_lines.append("  capability_gates:")
        out_lines.append(render_gates_table(envelope.capability_gates, indent="    "))
    if envelope.data:
        out_lines.extend(_format_data_block(envelope.data, indent="  "))
    if envelope.warnings:
        out_lines.extend(render_messages(envelope.warnings, level="WARN", indent="  "))

    err_lines: list[str] = []
    if envelope.errors:
        err_lines.extend(render_messages(envelope.errors, level="ERR", indent="  "))

    return "\n".join(out_lines), "\n".join(err_lines)


def emit_result(
    command: str,
    ok: bool,
    exit_code: int | ExitCode,
    *,
    data: Mapping[str, Any] | None = None,
    warnings: Sequence[CliMessage | Mapping[str, Any]] | None = None,
    errors: Sequence[CliMessage | Mapping[str, Any]] | None = None,
    as_json: bool = True,
    workspace_id: str | None = None,
    locale: Locale | None = None,
    capability_gates: Mapping[str, str] | None = None,
    provenance_event_id: str | None = None,
    telemetry: Mapping[str, Any] | None = None,
    human_text: str | None = None,
    quiet: bool = False,
) -> int:
    """Validate and emit a ``CliEnvelope`` (RFC 8259 JSON or human text) and return exit code."""
    code_int = int(exit_code)
    envelope = CliEnvelope(
        command=command,
        ok=ok,
        exit_code=code_int,
        workspace_id=workspace_id,
        locale=locale,
        capability_gates=dict(capability_gates) if capability_gates is not None else None,
        data=dict(data or {}),
        warnings=_normalize_messages(warnings),
        errors=_normalize_messages(errors),
        provenance_event_id=provenance_event_id,
        telemetry=dict(telemetry or {}),
    )

    if as_json:
        payload = sanitize_json_value(envelope.model_dump(mode="json"))
        print(
            json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False),
            file=sys.stdout,
        )
        sys.stdout.flush()
    elif human_text is not None:
        if not (quiet and envelope.ok):
            print(human_text, file=sys.stdout)
            unshown_warnings = [w for w in envelope.warnings if w.code not in human_text]
            if unshown_warnings:
                print(
                    "\n".join(render_messages(unshown_warnings, level="WARN", indent="  ")),
                    file=sys.stdout,
                )
            sys.stdout.flush()
        unshown_errors = [e for e in envelope.errors if e.code not in human_text]
        if unshown_errors:
            print(
                "\n".join(render_messages(unshown_errors, level="ERR", indent="  ")),
                file=sys.stderr,
            )
            sys.stderr.flush()
    else:
        stdout_text, stderr_text = format_human_envelope(envelope)
        if not (quiet and envelope.ok):
            print(stdout_text, file=sys.stdout)
            sys.stdout.flush()
        if stderr_text:
            print(stderr_text, file=sys.stderr)
            sys.stderr.flush()

    return code_int


__all__ = [
    "emit_result",
    "format_human_envelope",
    "render_gates_table",
    "render_kv",
    "render_messages",
    "render_table",
    "sanitize_json_value",
]
