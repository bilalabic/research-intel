"""Workspace privacy & secret-leak scanner for provenance, outputs, cache, and traces."""

from __future__ import annotations

import json
import os
import re
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from docx import Document
from docx.oxml.ns import qn
from lxml import etree as lxml_etree
from pydantic import ValidationError

from research_intel.core.security import (
    ENV_SECRET_NAMES,
    redact_secrets,
    validate_ooxml_zip,
)
from research_intel.core.workspace import Workspace
from research_intel.schemas.provenance import ProvenanceEvent

VALID_PRIVACY_SCOPES: tuple[str, ...] = ("provenance", "outputs", "cache", "traces")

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
        ".ris",
        ".csl",
        ".toml",
        ".log",
        ".ini",
        ".cfg",
        ".env",
        ".py",
        ".r",
        ".sh",
        ".ps1",
        ".bat",
        ".sql",
    }
)

_ENV_NAMES_GROUP = "|".join(re.escape(name) for name in ENV_SECRET_NAMES)
_ENV_ASSIGNMENT_RE = re.compile(
    rf"(?i)\b(?:{_ENV_NAMES_GROUP})\b\s*+[\"']?\s*+[:=]\s*+[\"']?([^\s'\"<>}},;\]]{{6,}})"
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

_URL_CRED_RE = re.compile(
    r"([a-z][a-z0-9+.-]*://)(?!\[REDACTED\]@)([^/\s@:'\"<>]+):([^/\s@'\"<>]+)@",
    re.IGNORECASE,
)
_QUERY_SECRET_RE = re.compile(
    r"([?&#](?:api_key|apikey|token|access_token|refresh_token|id_token|session_token|"
    r"client_secret|private_key|auth|bearer|secret|password|passwd|mailto|x-api-key|"
    r"key|signature|sig)=)(?!\[REDACTED\])[^&#\s'\"<>]+",
    re.IGNORECASE,
)
_HEADER_SECRET_RE = re.compile(
    r"((?:(?:proxy-)?authorization\s*+:\s*+(?:bearer|basic|token|digest|api[-_]?key)[ \t]++|"
    r"(?:zotero-api-key|x-api-key|api-key|x-auth-token|x-access-token|private-token)\s*+:[ \t]*+))"
    r"(?![ \t]*\[REDACTED\])[^\s'\"<>]+",
    re.IGNORECASE,
)
_COOKIE_HEADER_RE = re.compile(
    r"(\b(?:set-)?cookie\s*+:[ \t]*+)(?![ \t]*\[REDACTED\](?:[\r\n'\"<>]|$))[^\r\n'\"<>]+",
    re.IGNORECASE,
)
_BEARER_TOKEN_RE = re.compile(
    r"\b(Bearer[ \t]++)(?![ \t]*\[REDACTED\])[A-Za-z0-9._~+/=-]{12,}(?![A-Za-z0-9._~+/=-])",
    re.IGNORECASE,
)
_KNOWN_KEY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN\s++(?:[A-Z0-9 ]+\s++)?PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
)
_SECRET_ONLY_PATTERNS: tuple[re.Pattern[str], ...] = (
    _URL_CRED_RE,
    _QUERY_SECRET_RE,
    _HEADER_SECRET_RE,
    _COOKIE_HEADER_RE,
    _BEARER_TOKEN_RE,
    *_KNOWN_KEY_PATTERNS,
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PROMPT_DUMP_LINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:system|user|assistant)\s++prompt\s*+:", re.IGNORECASE),
    re.compile(r"</?(?:system|user_request|system_prompt)>", re.IGNORECASE),
    re.compile(r"\b(?:BEGIN|RAW)\s++PROMPT\b", re.IGNORECASE),
    re.compile(r"```prompt\b", re.IGNORECASE),
)
_USER_LINE_RE = re.compile(r"(?im)^[ \t]*+user[ \t]*+:")
_ASSISTANT_LINE_RE = re.compile(r"(?im)^[ \t]*+assistant[ \t]*+:")

_TCKN_EXPLICIT_RE = re.compile(
    r"\b(?:tckn|tc\s++kimlik(?:\s++no)?)\s*+[:=#]?\s*+\d{11}\b",
    re.IGNORECASE,
)
_ELEVEN_DIGITS_RE = re.compile(r"(?<![A-Za-z0-9])([1-9]\d{10})(?![A-Za-z0-9])")

_MAX_SCAN_BYTES = 10 * 1024 * 1024  # 10 MB per file safety bound
_CHUNK_MAX_CHARS = 256 * 1024
_CHUNK_OVERLAP_LINES = 20
_CACHE_SECRET_CODES: frozenset[str] = frozenset(
    {"raw_secret_detected", "env_secret_assignment_detected"}
)


def _snapshot_env_secrets() -> tuple[str, ...]:
    """Snapshot active environment secrets once per scan (incl. URL-encoded forms)."""
    values: list[str] = []
    seen: set[str] = set()
    for name in ENV_SECRET_NAMES:
        val = (os.environ.get(name) or "").strip()
        if len(val) >= 6 and val not in seen:
            seen.add(val)
            values.append(val)
            encoded = urllib.parse.quote(val, safe="")
            if len(encoded) >= 6 and encoded not in seen:
                seen.add(encoded)
                values.append(encoded)
    return tuple(values)


def _is_valid_tckn(digits: str) -> bool:
    if len(digits) != 11 or digits[0] == "0" or not digits.isdigit():
        return False
    nums = [int(c) for c in digits]
    d10 = ((sum(nums[0:9:2]) * 7) - sum(nums[1:8:2])) % 10
    d11 = sum(nums[:10]) % 10
    return nums[9] == d10 and nums[10] == d11


def _has_multiline_prompt_dump(text: str) -> int | None:
    """Return character offset of ``user: ... \\n assistant:`` prompt dump in O(N), else None."""
    user_match = _USER_LINE_RE.search(text)
    if user_match is None:
        return None
    nl_pos = text.find("\n", user_match.end())
    if nl_pos == -1:
        return None
    if _ASSISTANT_LINE_RE.search(text, nl_pos + 1) is not None:
        return user_match.start()
    return None


def _has_raw_secret(text: str, env_secrets: Sequence[str]) -> bool:
    for secret in env_secrets:
        if secret in text:
            return True
    for pat in _SECRET_ONLY_PATTERNS:
        if pat.search(text):
            return True
    return False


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


def scan_text_privacy(
    text: str,
    *,
    secrets_only: bool = False,
    _env_secrets: Sequence[str] | None = None,
) -> list[str]:
    """Return deduplicated privacy/secret violation codes detected in ``text``.

    Never returns raw secret or PII substrings. When ``secrets_only=True`` (used for
    third-party bibliographic API caches under ``.research/cache/``), only secret, API-key,
    token, and env-assignment leaks are reported, bypassing email/PII/prompt regexes.
    """
    env_secrets = _snapshot_env_secrets() if _env_secrets is None else _env_secrets
    codes: list[str] = []

    if _has_raw_secret(text, env_secrets):
        codes.append("raw_secret_detected")
    if _has_env_secret_assignment(text):
        codes.append("env_secret_assignment_detected")
    if secrets_only:
        return codes

    if _EMAIL_RE.search(text):
        codes.append("raw_email_detected")
    if (
        any(pat.search(text) for pat in _PROMPT_DUMP_LINE_PATTERNS)
        or _has_multiline_prompt_dump(text) is not None
    ):
        codes.append("raw_prompt_dump_detected")
    if _TCKN_EXPLICIT_RE.search(text) or any(
        _is_valid_tckn(m.group(1)) for m in _ELEVEN_DIGITS_RE.finditer(text)
    ):
        codes.append("pii_tckn_detected")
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


def _extract_xml_paragraph_texts(element: Any) -> list[str]:
    lines: list[str] = []
    for para in element.iter(qn("w:p")):
        text = "".join(t.text or "" for t in para.iter(qn("w:t")))
        if text.strip():
            lines.append(text)
    return lines


def _extract_docx_lines(path: Path) -> list[str]:
    validate_ooxml_zip(path)
    doc = Document(str(path))
    lines: list[str] = []
    lines.extend(_extract_xml_paragraph_texts(doc.element.body))

    # Store lxml _Element proxies directly (not id(el)) so CPython cannot free
    # transient proxies between parts and collide on reused addresses.
    seen_parts: set[Any] = set()
    for section in doc.sections:
        for container in (
            section.header,
            section.first_page_header,
            section.even_page_header,
            section.footer,
            section.first_page_footer,
            section.even_page_footer,
        ):
            if container is None:
                continue
            el = getattr(container, "_element", None)
            if el is None or el in seen_parts:
                continue
            seen_parts.add(el)
            lines.extend(_extract_xml_paragraph_texts(el))

    # Inspect comments, footnotes, and endnotes XML parts (both via python-docx and raw OOXML zip)
    import zipfile

    safe_xml_parser = lxml_etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
    )
    seen_partnames: set[str] = set()
    for part in getattr(doc.part.package, "parts", ()):
        partname = str(getattr(part, "partname", "")).lstrip("/").lower()
        if any(token in partname for token in ("comment", "footnote", "endnote")):
            seen_partnames.add(partname)
            el = getattr(part, "element", None)
            if el is None:
                blob = getattr(part, "blob", None)
                if isinstance(blob, (bytes, bytearray)) and blob:
                    try:
                        el = lxml_etree.fromstring(bytes(blob), parser=safe_xml_parser)
                    except lxml_etree.XMLSyntaxError:
                        el = None
            if el is not None and el not in seen_parts:
                seen_parts.add(el)
                lines.extend(_extract_xml_paragraph_texts(el))

    with zipfile.ZipFile(path, "r") as zf:
        for info in zf.infolist():
            member_low = info.filename.lstrip("/").lower()
            if (
                member_low.endswith(".xml")
                and member_low not in seen_partnames
                and any(token in member_low for token in ("comment", "footnote", "endnote"))
            ):
                seen_partnames.add(member_low)
                try:
                    xml_bytes = zf.read(info)
                    el = lxml_etree.fromstring(xml_bytes, parser=safe_xml_parser)
                except (OSError, zipfile.BadZipFile, lxml_etree.XMLSyntaxError):
                    el = None
                if el is not None:
                    lines.extend(_extract_xml_paragraph_texts(el))

    # Inspect core document metadata properties
    core = doc.core_properties
    for attr in (
        "author",
        "title",
        "subject",
        "keywords",
        "comments",
        "last_modified_by",
        "category",
        "content_status",
        "identifier",
        "version",
    ):
        val = getattr(core, attr, None)
        if isinstance(val, str) and val.strip():
            lines.append(val)

    return lines


def _extract_xlsx_lines(path: Path) -> list[tuple[str, int, str]]:
    import openpyxl

    validate_ooxml_zip(path)
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    entries: list[tuple[str, int, str]] = []
    try:
        props = getattr(wb, "properties", None)
        if props is not None:
            for attr in (
                "creator",
                "title",
                "description",
                "subject",
                "keywords",
                "lastModifiedBy",
                "category",
            ):
                val = getattr(props, attr, None)
                if isinstance(val, str) and val.strip():
                    entries.append(("metadata", 0, val))

        for sheet_name in wb.sheetnames:
            sheet = wb[sheet_name]
            for row_idx, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                cells = [
                    str(cell).strip()
                    for cell in row
                    if cell is not None and str(cell).strip()
                ]
                if cells:
                    entries.append((sheet_name, row_idx, " | ".join(cells)))
    finally:
        wb.close()
    return entries


def _iter_sliding_line_chunks(
    lines: list[str],
    *,
    max_chars: int = _CHUNK_MAX_CHARS,
    overlap_lines: int = _CHUNK_OVERLAP_LINES,
) -> list[tuple[int, int]]:
    """Partition ``lines`` into overlapping ``(start_idx, end_idx)`` chunks bounded by size."""
    total = len(lines)
    if total == 0:
        return []
    chunks: list[tuple[int, int]] = []
    start = 0
    while start < total:
        end = start
        size = 0
        while end < total:
            ln_len = len(lines[end]) + 1
            if end > start and size + ln_len > max_chars:
                break
            size += ln_len
            end += 1
        chunks.append((start, end))
        if end >= total:
            break
        start = max(start + 1, end - overlap_lines)
    return chunks


def _scan_text_lines(
    ws: Workspace,
    path: Path,
    *,
    scope: str,
    env_secrets: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    rel_file = _relative_posix(ws, path)
    findings: list[dict[str, Any]] = []
    active_secrets = _snapshot_env_secrets() if env_secrets is None else env_secrets

    try:
        file_size = path.stat().st_size
    except OSError:
        return findings

    if file_size > _MAX_SCAN_BYTES:
        findings.append(
            _finding(
                scope=scope,
                rel_file=rel_file,
                code="file_too_large_skipped",
                message=(
                    f"Skipped {rel_file} ({file_size} bytes > {_MAX_SCAN_BYTES} byte scan cap); "
                    "manually verify no secrets/PII are present."
                ),
                severity="warning",
            )
        )
        return findings

    secrets_only = scope == "cache"
    suffix = path.suffix.lower()
    if suffix == ".docx":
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
        emitted_codes: set[str] = set()
        for idx, line in enumerate(lines, start=1):
            for code in scan_text_privacy(
                line, secrets_only=secrets_only, _env_secrets=active_secrets
            ):
                emitted_codes.add(code)
                findings.append(
                    _finding(
                        scope=scope,
                        rel_file=rel_file,
                        line=idx,
                        code=code,
                        message=f"Privacy/secret violation ({code}) in {rel_file} item {idx}.",
                    )
                )
        if not secrets_only and "raw_prompt_dump_detected" not in emitted_codes and lines:
            joined = "\n".join(lines)
            ml_offset = _has_multiline_prompt_dump(joined)
            if ml_offset is not None:
                ml_item = joined.count("\n", 0, ml_offset) + 1
                findings.append(
                    _finding(
                        scope=scope,
                        rel_file=rel_file,
                        line=ml_item,
                        code="raw_prompt_dump_detected",
                        message=(
                            f"Privacy/secret violation (raw_prompt_dump_detected) in "
                            f"{rel_file} item {ml_item}."
                        ),
                    )
                )
        return findings

    if suffix == ".xlsx":
        try:
            xlsx_entries = _extract_xlsx_lines(path)
        except Exception as exc:  # noqa: BLE001
            findings.append(
                _finding(
                    scope=scope,
                    rel_file=rel_file,
                    code="unreadable_xlsx",
                    message=f"Could not inspect XLSX for privacy scan: {type(exc).__name__}",
                    severity="warning",
                )
            )
            return findings
        for sheet_name, row_idx, line in xlsx_entries:
            for code in scan_text_privacy(
                line, secrets_only=secrets_only, _env_secrets=active_secrets
            ):
                findings.append(
                    _finding(
                        scope=scope,
                        rel_file=rel_file,
                        line=row_idx if row_idx > 0 else None,
                        code=code,
                        message=(
                            f"Privacy/secret violation ({code}) in {rel_file} "
                            f"[{sheet_name} row {row_idx}]."
                        ),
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
    lines = text.splitlines()
    seen_hits: set[tuple[int, str]] = set()
    for start_idx, end_idx in _iter_sliding_line_chunks(lines):
        chunk_text = "\n".join(lines[start_idx:end_idx])
        if not chunk_text.strip():
            continue
        chunk_codes = scan_text_privacy(
            chunk_text, secrets_only=secrets_only, _env_secrets=active_secrets
        )
        if not chunk_codes:
            continue

        chunk_line_codes: set[str] = set()
        for offset_i in range(start_idx, end_idx):
            line = lines[offset_i]
            if not line.strip():
                continue
            line_no = offset_i + 1
            for code in scan_text_privacy(
                line, secrets_only=secrets_only, _env_secrets=active_secrets
            ):
                chunk_line_codes.add(code)
                hit_key = (line_no, code)
                if hit_key in seen_hits:
                    continue
                seen_hits.add(hit_key)
                findings.append(
                    _finding(
                        scope=scope,
                        rel_file=rel_file,
                        line=line_no,
                        code=code,
                        message=f"Privacy/secret violation ({code}) in {rel_file}:{line_no}.",
                    )
                )

        # Catch multi-line violations (e.g. "user: ...\nassistant: ...") invisible per-line
        if (
            not secrets_only
            and "raw_prompt_dump_detected" in chunk_codes
            and "raw_prompt_dump_detected" not in chunk_line_codes
        ):
            ml_offset = _has_multiline_prompt_dump(chunk_text)
            ml_line = start_idx + 1 + (chunk_text.count("\n", 0, ml_offset) if ml_offset else 0)
            hit_key = (ml_line, "raw_prompt_dump_detected")
            if hit_key not in seen_hits:
                seen_hits.add(hit_key)
                findings.append(
                    _finding(
                        scope=scope,
                        rel_file=rel_file,
                        line=ml_line,
                        code="raw_prompt_dump_detected",
                        message=(
                            f"Privacy/secret violation (raw_prompt_dump_detected) in "
                            f"{rel_file}:{ml_line}."
                        ),
                    )
                )

    return findings


def scan_provenance(
    ws: Workspace,
    *,
    _env_secrets: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Scan ``logs/provenance.jsonl`` for leaked secrets, PII, prompt dumps, or invalid rows."""
    prov_path = ws.provenance_path
    rel_file = _relative_posix(ws, prov_path)
    findings: list[dict[str, Any]] = []
    active_secrets = _snapshot_env_secrets() if _env_secrets is None else _env_secrets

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

        line_codes = scan_text_privacy(stripped, _env_secrets=active_secrets)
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
    dir_resolved = directory.resolve()
    files: list[Path] = []
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            try:
                if not path.resolve().is_relative_to(dir_resolved):
                    continue
            except OSError:
                continue
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if (
            suffix in _TEXT_EXTENSIONS
            or suffix in {".docx", ".xlsx"}
            or path.name.startswith(".env")
        ):
            files.append(path)
    return files


def scan_workspace_privacy(
    ws: Workspace,
    *,
    scopes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Scan workspace provenance, outputs, cache, and traces for secrets, tokens, emails, PII."""
    selected = tuple(scopes) if scopes is not None else VALID_PRIVACY_SCOPES
    invalid = [s for s in selected if s not in VALID_PRIVACY_SCOPES]
    if invalid:
        raise ValueError(
            f"Unknown privacy scan scope(s): {invalid}; valid scopes are {VALID_PRIVACY_SCOPES}."
        )

    all_findings: list[dict[str, Any]] = []
    scope_reports: dict[str, dict[str, Any]] = {}
    total_scanned = 0
    env_secrets = _snapshot_env_secrets()

    if "provenance" in selected:
        prov_res = scan_provenance(ws, _env_secrets=env_secrets)
        all_findings.extend(prov_res["findings"])
        total_scanned += prov_res["scanned_files"]
        scope_reports["provenance"] = {
            "ok": prov_res["ok"],
            "scanned_files": prov_res["scanned_files"],
            "events_checked": prov_res["events_checked"],
            "findings_count": len(prov_res["findings"]),
        }

    dir_scopes = (
        ("outputs", ws.outputs_dir),
        ("cache", ws.cache_dir),
        ("traces", ws.traces_dir),
    )
    for scope_name, target_dir in dir_scopes:
        if scope_name not in selected:
            continue
        files = _iter_scannable_files(target_dir)
        scope_findings: list[dict[str, Any]] = []
        for fpath in files:
            scope_findings.extend(
                _scan_text_lines(ws, fpath, scope=scope_name, env_secrets=env_secrets)
            )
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
