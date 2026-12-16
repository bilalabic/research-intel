"""Security, secret redaction, provenance privacy, and path traversal guards."""

from __future__ import annotations

import os
import re
import urllib.parse
from collections.abc import Iterable
from pathlib import Path
from typing import Any

SENSITIVE_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "key",
        "token",
        "access_token",
        "auth",
        "secret",
        "password",
        "passwd",
        "x-api-key",
        "mailto",
    }
)

ENV_SECRET_NAMES: tuple[str, ...] = (
    "OPENALEX_API_KEY",
    "S2_API_KEY",
    "NCBI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "CORE_API_KEY",
    "ZOTERO_API_KEY",
)

_QUERY_SECRET_RE = re.compile(
    r"([?&](?:api_key|apikey|token|access_token|secret|password|passwd|mailto|x-api-key|key)=)"
    r"[^&\s'\"<>]+",
    re.IGNORECASE,
)

_HEADER_SECRET_RE = re.compile(
    r"((?:authorization\s*:\s*bearer|x-api-key\s*:|api-key\s*:)\s*)[^\s'\"<>]+",
    re.IGNORECASE,
)

_BEARER_TOKEN_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}\b")

_KNOWN_KEY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pou]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

_PROMPT_DUMP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:system|user|assistant)\s+prompt\s*:", re.IGNORECASE),
    re.compile(r"</?(?:system|user_request|system_prompt)>", re.IGNORECASE),
    re.compile(r"\b(?:BEGIN|RAW)\s+PROMPT\b", re.IGNORECASE),
    re.compile(r"```prompt\b", re.IGNORECASE),
    re.compile(r"(?is)(?:^|\n)\s*user\s*:.+?\n\s*assistant\s*:"),
)

_TCKN_EXPLICIT_RE = re.compile(
    r"\b(?:tckn|tc\s*kimlik(?:\s*no)?)\s*[:=#]?\s*\d{11}\b",
    re.IGNORECASE,
)
_ELEVEN_DIGITS_RE = re.compile(r"(?<!\d)([1-9]\d{10})(?!\d)")


def _active_env_secrets() -> list[str]:
    secrets: list[str] = []
    for name in ENV_SECRET_NAMES:
        val = (os.environ.get(name) or "").strip()
        if len(val) >= 6:
            secrets.append(val)
    return secrets


def _is_valid_tckn(digits: str) -> bool:
    if len(digits) != 11 or digits[0] == "0" or not digits.isdigit():
        return False
    nums = [int(c) for c in digits]
    d10 = ((sum(nums[0:9:2]) * 7) - sum(nums[1:8:2])) % 10
    d11 = sum(nums[:10]) % 10
    return nums[9] == d10 and nums[10] == d11


def sanitize_url(url: str, *, extra_params: Iterable[str] = ()) -> str:
    """Strip credentials and sensitive query parameters from a URL for cache/logs."""
    parts = urllib.parse.urlsplit(url)
    blocked = SENSITIVE_QUERY_PARAMS | {p.lower() for p in extra_params}

    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[-1]

    clean_query = parts.query
    if parts.query:
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        filtered = [(k, v) for k, v in pairs if k.lower() not in blocked]
        clean_query = urllib.parse.urlencode(filtered, doseq=True)

    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, clean_query, parts.fragment))


def redact_secrets(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """Mask API keys, bearer tokens, sensitive URL params, and active env secrets."""
    redacted = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", text)
    redacted = _HEADER_SECRET_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", redacted)
    for pat in _KNOWN_KEY_PATTERNS:
        redacted = pat.sub("[REDACTED]", redacted)

    literals = [
        *_active_env_secrets(),
        *(s.strip() for s in extra_secrets if s and len(s.strip()) >= 6),
    ]
    for secret in sorted(set(literals), key=len, reverse=True):
        if secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _scan_text_for_violations(text: str, field_path: str, out: list[str]) -> None:
    def add(code: str) -> None:
        entry = f"{field_path}: {code}" if field_path else code
        if entry not in out:
            out.append(entry)

    if (
        _QUERY_SECRET_RE.search(text)
        or _HEADER_SECRET_RE.search(text)
        or _BEARER_TOKEN_RE.search(text)
        or any(pat.search(text) for pat in _KNOWN_KEY_PATTERNS)
        or any(secret in text for secret in _active_env_secrets())
    ):
        add("raw_secret_detected")

    if _EMAIL_RE.search(text):
        add("raw_email_detected")

    if any(pat.search(text) for pat in _PROMPT_DUMP_PATTERNS):
        add("raw_prompt_dump_detected")

    if _TCKN_EXPLICIT_RE.search(text) or any(
        _is_valid_tckn(m.group(1)) for m in _ELEVEN_DIGITS_RE.finditer(text)
    ):
        add("pii_tckn_detected")


def detect_provenance_violations(payload: Any, *, _prefix: str = "") -> list[str]:
    """Recursively scan a provenance payload for secrets, emails, TCKN, or prompt dumps."""
    violations: list[str] = []

    def walk(value: Any, path: str) -> None:
        if value is None or isinstance(value, (bool, int, float)):
            return
        if isinstance(value, str):
            _scan_text_for_violations(value, path, violations)
            return
        if isinstance(value, dict):
            for k, v in value.items():
                sub = f"{path}.{k}" if path else str(k)
                walk(v, sub)
            return
        if isinstance(value, (list, tuple, set)):
            for idx, item in enumerate(value):
                sub = f"{path}[{idx}]" if path else f"[{idx}]"
                walk(item, sub)
            return
        if hasattr(value, "model_dump") and callable(value.model_dump):
            walk(value.model_dump(mode="python"), path)
            return
        _scan_text_for_violations(str(value), path, violations)

    walk(payload, _prefix)
    return violations


def assert_clean_provenance(payload: Any) -> None:
    """Raise ValueError if payload contains raw secrets, emails, PII, or prompt dumps."""
    violations = detect_provenance_violations(payload)
    if violations:
        raise ValueError(
            "Provenance privacy/security violation: " + "; ".join(violations)
        )


def resolve_safe_path(root: Path | str, rel: Path | str) -> Path:
    """Resolve `rel` strictly inside `root`, rejecting traversal, UNC, and null-byte escapes."""
    rel_str = str(rel)
    if "\x00" in rel_str:
        raise ValueError("Path contains null byte")
    if rel_str.startswith(("\\\\", "//")):
        raise ValueError(f"UNC or network path is not allowed: {rel!r}")

    root_resolved = Path(root).resolve()
    rel_path = Path(rel)
    candidate = (
        rel_path.resolve() if rel_path.is_absolute() else (root_resolved / rel_path).resolve()
    )

    if not candidate.is_relative_to(root_resolved):
        raise ValueError(f"Path {rel!r} escapes root {root_resolved}")
    return candidate
