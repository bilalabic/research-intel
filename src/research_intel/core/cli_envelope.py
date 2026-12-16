"""Unified JSON and human-readable CLI output emitter."""

from __future__ import annotations

import json
import sys
from typing import Any

from research_intel.schemas.common import CliEnvelope, CliMessage, ExitCode, Locale


def _normalize_messages(
    items: list[CliMessage | dict[str, Any]] | None,
) -> list[CliMessage]:
    if not items:
        return []
    out: list[CliMessage] = []
    for item in items:
        if isinstance(item, CliMessage):
            out.append(item)
        else:
            out.append(CliMessage.model_validate(item))
    return out


def emit_result(
    command: str,
    ok: bool,
    exit_code: int | ExitCode,
    *,
    data: dict[str, Any] | None = None,
    warnings: list[CliMessage | dict[str, Any]] | None = None,
    errors: list[CliMessage | dict[str, Any]] | None = None,
    as_json: bool = True,
    workspace_id: str | None = None,
    locale: Locale | None = None,
    capability_gates: dict[str, str] | None = None,
    provenance_event_id: str | None = None,
    telemetry: dict[str, Any] | None = None,
    human_text: str | None = None,
) -> int:
    """Validate and emit a ``CliEnvelope`` (JSON or text) and return ``int(exit_code)``."""
    code_int = int(exit_code)
    envelope = CliEnvelope(
        command=command,
        ok=ok,
        exit_code=code_int,
        workspace_id=workspace_id,
        locale=locale,
        capability_gates=capability_gates,
        data=dict(data or {}),
        warnings=_normalize_messages(warnings),
        errors=_normalize_messages(errors),
        provenance_event_id=provenance_event_id,
        telemetry=dict(telemetry or {}),
    )

    if as_json:
        print(
            json.dumps(envelope.model_dump(mode="json"), ensure_ascii=False, indent=2),
            file=sys.stdout,
        )
    elif human_text is not None:
        print(human_text, file=sys.stdout)
    else:
        status_label = "OK" if envelope.ok else f"ERROR ({code_int})"
        print(f"[{status_label}] {envelope.command}", file=sys.stdout)
        if envelope.workspace_id:
            print(f"  workspace: {envelope.workspace_id}", file=sys.stdout)
        for key, value in envelope.data.items():
            print(f"  {key}: {value}", file=sys.stdout)
        for warn in envelope.warnings:
            print(f"  [WARN {warn.code}] {warn.message}", file=sys.stdout)
        for err in envelope.errors:
            print(f"  [ERR {err.code}] {err.message}", file=sys.stderr)

    return code_int
