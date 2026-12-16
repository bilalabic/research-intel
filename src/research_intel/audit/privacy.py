"""Workspace privacy & secret-leak scanner for provenance, outputs, and cache."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from docx import Document
from docx.oxml.ns import qn
from pydantic import ValidationError

from research_intel.core.security import (
    ENV_SECRET_NAMES,
    detect_provenance_violations,
    redact_secrets,
)
from research_intel.core.workspace import Workspace
from research_intel.schemas.provenance import ProvenanceEvent

VALID_PRIVACY_SCOPES: tuple[str, ...] = ("provenance", "outputs", "cache")

_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".md",
        ".txt",
        ".json",
        ".jsonl",
        ".csv",
        ".tsv",
        ".yaml",
        ".yml",
        ".html",
        ".htm",
        ".xml",
        ".tex",
        ".bib",
        ".log",
        ".ini",
        ".cfg",
        ".env",
        ".py",
        ".r",
    }
)

_ENV_NAMES_GROUP = "|".join(re.escape(name) for name in ENV_SECRET_NAMES)
_ENV_ASSIGNMENT_RE = re.compile(
    rf"(?i)\b(?:{_ENV_NAMES_GROUP})\b\s*(?:[\"']?\s*[:=]\s*[\"']?)([^\s'\"<>}},;\]]{{6,}})"
)
_SAFE_PLACEHOLDER_VALUES: frozenset[str] = frozenset(
    {
        "[redacted]",
        "redacted",
        "your_api_key",
        "your-api-key",
        "changeme",
        "replace_me",
        "placeholder",
        "example",
        "secret_here",
        "<redacted>",
        "<your_key>",
    }
)

_MAX_SCAN_BYTES = 10 * 1024 * 1024  # 10 MB per file safety bound


def _has_env_secret_assignment(text: str) -> bool:
    for match in _ENV_ASSIGNMENT_RE.finditer(text):
        candidate = match.group(1).strip().strip("\"'`")
        lowered = candidate.lower()
        if lowered in _SAFE_PLACEHOLDER_VALUES:
            continue
        if candidate.startswith(("<", "${", "$env:", "os.environ")):
            continue
        return True
    return False


def scan_text_privacy(text: str) -> list[str]:
    """Return deduplicated privacy/secret violation codes detected in ``text``.

    Never returns raw secret or PII substrings.
    """
    codes: list[str] = []
    for raw in detect_provenance_violations(text):
        code = raw.split(": ", 1)[-1] if ": " in raw else raw
        if code not in codes:
            codes.append(code)
    if _has_env_secret_assignment(text) and "env_secret_assignment_detected" not in codes:
        codes.append("env_secret_assignment_detected")
    return codes


def _finding(
    *,
    scope: str,
    rel_file: str,
    code: str,
    message: str,
    line: int | None = None,
    severity: str = "error",
) -> dict[str, Any]:
    return {
        "scope": scope,
        "file": rel_file,
        "line": line,
        "code": code,
        "severity": severity,
        "message": redact_secrets(message),
    }


def _relative_posix(ws: Workspace, path: Path) -> str:
    try:
        return path.resolve().relative_to(ws.root).as_posix()
    except ValueError:
        return path.as_posix()


def _extract_docx_lines(path: Path) -> list[str]:
    doc = Document(str(path))
    lines: list[str] = []
    for para in doc.element.body.iter(qn("w:p")):
        text = "".join(t.text or "" for t in para.iter(qn("w:t")))
        if text.strip():
            lines.append(text)
    return lines


def _scan_text_lines(
    ws: Workspace,
    path: Path,
    *,
    scope: str,
) -> list[dict[str, Any]]:
    rel_file = _relative_posix(ws, path)
    findings: list[dict[str, Any]] = []

    try:
        if path.stat().st_size > _MAX_SCAN_BYTES:
            return findings
    except OSError:
        return findings

    if path.suffix.lower() == ".docx":
        try:
            lines = _extract_docx_lines(path)
        except Exception as exc:  # noqa: BLE001
            findings.append(
                _finding(
                    scope=scope,
                    rel_file=rel_file,
                    code="unreadable_docx",
                    message=f"Could not inspect DOCX for privacy scan: {type(exc).__name__}",
                    severity="warning",
                )
            )
            return findings
        for idx, line in enumerate(lines, start=1):
            for code in scan_text_privacy(line):
                findings.append(
                    _finding(
                        scope=scope,
                        rel_file=rel_file,
                        line=idx,
                        code=code,
                        message=f"Privacy/secret violation ({code}) in {rel_file} paragraph {idx}.",
                    )
                )
        return findings

    try:
        raw_bytes = path.read_bytes()
    except OSError:
        return findings

    if b"\x00" in raw_bytes[:4096]:
        return findings

    text = raw_bytes.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        for code in scan_text_privacy(line):
            findings.append(
                _finding(
                    scope=scope,
                    rel_file=rel_file,
                    line=line_no,
                    code=code,
                    message=f"Privacy/secret violation ({code}) in {rel_file}:{line_no}.",
                )
            )
    return findings


def scan_provenance(ws: Workspace) -> dict[str, Any]:
    """Scan ``logs/provenance.jsonl`` for leaked secrets, PII, prompt dumps, or invalid rows."""
    prov_path = ws.provenance_path
    rel_file = _relative_posix(ws, prov_path)
    findings: list[dict[str, Any]] = []

    if not prov_path.is_file():
        return {
            "ok": True,
            "scanned_files": 0,
            "events_checked": 0,
            "findings": [],
            "errors": [],
            "warnings": [],
        }

    raw_text = prov_path.read_text(encoding="utf-8-sig", errors="replace")
    lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    events_checked = 0

    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        events_checked += 1

        line_codes = scan_text_privacy(stripped)
        for code in line_codes:
            findings.append(
                _finding(
                    scope="provenance",
                    rel_file=rel_file,
                    line=line_no,
                    code=code,
                    message=f"Provenance privacy violation ({code}) at {rel_file}:{line_no}.",
                )
            )

        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            findings.append(
                _finding(
                    scope="provenance",
                    rel_file=rel_file,
                    line=line_no,
                    code="malformed_provenance_json",
                    message=f"Malformed JSON in {rel_file}:{line_no}: {exc.msg}",
                )
            )
            continue

        if not isinstance(obj, dict):
            findings.append(
                _finding(
                    scope="provenance",
                    rel_file=rel_file,
                    line=line_no,
                    code="invalid_provenance_record",
                    message=f"Provenance line {line_no} is not a JSON object.",
                )
            )
            continue

        try:
            ProvenanceEvent.model_validate(obj)
        except ValidationError as exc:
            if not line_codes:
                first_msg = exc.errors(include_url=False)[0].get("msg", "validation failed")
                findings.append(
                    _finding(
                        scope="provenance",
                        rel_file=rel_file,
                        line=line_no,
                        code="invalid_provenance_record",
                        message=(
                            f"Invalid ProvenanceEvent at {rel_file}:{line_no}: "
                            f"{redact_secrets(str(first_msg))}"
                        ),
                    )
                )

    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] != "error"]
    return {
        "ok": len(errors) == 0,
        "scanned_files": 1,
        "events_checked": events_checked,
        "findings": findings,
        "errors": errors,
        "warnings": warnings,
    }


def _iter_scannable_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    files: list[Path] = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix in _TEXT_EXTENSIONS or suffix == ".docx" or path.name.startswith(".env"):
            files.append(path)
    return files


def scan_workspace_privacy(
    ws: Workspace,
    *,
    scopes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Scan workspace provenance, outputs, and cache for secrets, tokens, emails, and PII."""
    selected = tuple(scopes) if scopes is not None else VALID_PRIVACY_SCOPES
    invalid = [s for s in selected if s not in VALID_PRIVACY_SCOPES]
    if invalid:
        raise ValueError(
            f"Unknown privacy scan scope(s): {invalid}; valid scopes are {VALID_PRIVACY_SCOPES}."
        )

    all_findings: list[dict[str, Any]] = []
    scope_reports: dict[str, dict[str, Any]] = {}
    total_scanned = 0

    if "provenance" in selected:
        prov_res = scan_provenance(ws)
        all_findings.extend(prov_res["findings"])
        total_scanned += prov_res["scanned_files"]
        scope_reports["provenance"] = {
            "ok": prov_res["ok"],
            "scanned_files": prov_res["scanned_files"],
            "events_checked": prov_res["events_checked"],
            "findings_count": len(prov_res["findings"]),
        }

    for scope_name, target_dir in (("outputs", ws.outputs_dir), ("cache", ws.cache_dir)):
        if scope_name not in selected:
            continue
        files = _iter_scannable_files(target_dir)
        scope_findings: list[dict[str, Any]] = []
        for fpath in files:
            scope_findings.extend(_scan_text_lines(ws, fpath, scope=scope_name))
        all_findings.extend(scope_findings)
        total_scanned += len(files)
        scope_errors = [f for f in scope_findings if f["severity"] == "error"]
        scope_reports[scope_name] = {
            "ok": len(scope_errors) == 0,
            "scanned_files": len(files),
            "findings_count": len(scope_findings),
        }

    errors = [f for f in all_findings if f["severity"] == "error"]
    warnings = [f for f in all_findings if f["severity"] != "error"]
    return {
        "ok": len(errors) == 0,
        "scanned_files": total_scanned,
        "findings": all_findings,
        "errors": errors,
        "warnings": warnings,
        "scopes": scope_reports,
    }


__all__ = [
    "VALID_PRIVACY_SCOPES",
    "scan_provenance",
    "scan_text_privacy",
    "scan_workspace_privacy",
]
