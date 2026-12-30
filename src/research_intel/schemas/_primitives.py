"""Pure-stdlib leaf primitives shared by ``schemas`` and ``core`` (zero internal dependencies).

Keeping DOI normalization and provenance privacy scanning inside ``schemas._primitives``
makes ``research_intel.schemas`` a strict leaf package (zero outgoing imports to ``core``
or any other subpackage) while letting ``core.text`` and ``core.security`` re-export the
canonical implementations.
"""

from __future__ import annotations

import os
import re
import urllib.parse
from typing import Any

# ---------------------------------------------------------------------------
# DOI normalization (canonical implementation re-exported by core.text)
# ---------------------------------------------------------------------------

_DOI_PREFIX_RE = re.compile(
    r"^(?:https?://(?:(?:dx|www)\.)?doi\.org/|urn:doi:\s*|doi:\s*)",
    re.IGNORECASE,
)
_DOI_QUERY_RE = re.compile(r"\?(?:[^#\s]*=[^#\s]*|utm_[^\s]*).*$", re.IGNORECASE)


def normalize_doi(doi: str | None) -> str | None:
    """Normalize a DOI by stripping resolver URLs, prefixes, queries, and unbalanced punctuation."""
    if not doi:
        return None
    cleaned = doi.strip().strip("<>\"' ")
    was_url = bool(re.match(r"^https?://", cleaned, re.IGNORECASE))
    cleaned = _DOI_PREFIX_RE.sub("", cleaned).strip()
    if was_url:
        cleaned = cleaned.split("?", 1)[0].split("#", 1)[0]
    else:
        cleaned = _DOI_QUERY_RE.sub("", cleaned)
    if "%" in cleaned:
        cleaned = urllib.parse.unquote(cleaned)
    cleaned = cleaned.strip()
    while cleaned:
        if cleaned[-1] in ".,;":
            cleaned = cleaned[:-1]
        elif cleaned[-1] == ")" and cleaned.count(")") > cleaned.count("("):
            cleaned = cleaned[:-1]
        elif cleaned[-1] == "]" and cleaned.count("]") > cleaned.count("["):
            cleaned = cleaned[:-1]
        else:
            break
    cleaned = cleaned.strip()
    if not cleaned:
        return None
    return cleaned.lower()


# ---------------------------------------------------------------------------
# Provenance secret / PII / prompt-dump guards (re-exported by core.security)
# ---------------------------------------------------------------------------

ENV_SECRET_NAMES: tuple[str, ...] = (
    "OPENALEX_API_KEY",
    "S2_API_KEY",
    "NCBI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "CORE_API_KEY",
    "ZOTERO_API_KEY",
    "RI_MCP_AUTH_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "AWS_SECRET_ACCESS_KEY",
    "HF_TOKEN",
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
    r"((?:(?:proxy-)?authorization[ \t]*+:[ \t]*+(?:bearer|basic|digest|token|api[-_]?key)[ \t]++|"
    r"(?:zotero-api-key|x-api-key|api-key|x-auth-token|x-access-token|private-token)"
    r"[ \t]*+:[ \t]*+))"
    r"(?![ \t]*\[REDACTED\])[^\s'\"<>]+",
    re.IGNORECASE,
)

_COOKIE_HEADER_RE = re.compile(
    r"(\b(?:set-)?cookie[ \t]*+:[ \t]*+)(?![ \t]*\[REDACTED\](?:[\r\n'\"<>]|$))[^\r\n'\"<>]+",
    re.IGNORECASE,
)

_BEARER_TOKEN_RE = re.compile(
    r"\b(Bearer[ \t]++)(?![ \t]*\[REDACTED\])[A-Za-z0-9._~+/=-]{12,}(?![A-Za-z0-9._~+/=-])",
    re.IGNORECASE,
)

_PEM_BEGIN_RE = re.compile(
    r"-----BEGIN[ \t]++(?:(?!PRIVATE KEY-----)[A-Z0-9]++[ \t]++)*+PRIVATE KEY-----"
)
_PEM_END_RE = re.compile(
    r"-----END[ \t]++(?:(?!PRIVATE KEY-----)[A-Z0-9]++[ \t]++)*+PRIVATE KEY-----"
)

_KNOWN_KEY_PATTERNS: tuple[re.Pattern[str], ...] = (
    _PEM_BEGIN_RE,
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

_PROMPT_DUMP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:system|user|assistant)\s++prompt\s*+:", re.IGNORECASE),
    re.compile(r"</?(?:system|user_request|system_prompt)>", re.IGNORECASE),
    re.compile(r"\b(?:BEGIN|RAW)\s++PROMPT\b", re.IGNORECASE),
    re.compile(r"```prompt\b", re.IGNORECASE),
)
_USER_TURN_LINE_RE = re.compile(r"(?im)^[ \t]*+user[ \t]*+:")
_ASSISTANT_TURN_LINE_RE = re.compile(r"(?im)^[ \t]*+assistant[ \t]*+:")

_TCKN_EXPLICIT_RE = re.compile(
    r"\b(?:tckn|tc\s*+kimlik(?:\s++no)?)\s*+[:=#]?\s*+\d{11}\b",
    re.IGNORECASE,
)
ELEVEN_DIGITS_RE = re.compile(r"(?<![A-Za-z0-9])([1-9]\d{10})(?![A-Za-z0-9])")
_ELEVEN_DIGITS_RE = ELEVEN_DIGITS_RE


def _active_env_secrets() -> list[str]:
    secrets: list[str] = []
    for name in ENV_SECRET_NAMES:
        val = (os.environ.get(name) or "").strip()
        if len(val) >= 6:
            secrets.append(val)
    return secrets


def is_valid_tckn(digits: str) -> bool:
    """Return True if ``digits`` passes the official 11-digit Turkish TCKN checksum."""
    if len(digits) != 11 or digits[0] == "0" or not digits.isdigit():
        return False
    nums = [int(c) for c in digits]
    d10 = ((sum(nums[0:9:2]) * 7) - sum(nums[1:8:2])) % 10
    d11 = sum(nums[:10]) % 10
    return nums[9] == d10 and nums[10] == d11


_is_valid_tckn = is_valid_tckn


def _has_user_assistant_transcript(text: str) -> bool:
    """Detect multi-line ``user: ...\\nassistant: ...`` prompt dumps in strict O(N) time."""
    user_m = _USER_TURN_LINE_RE.search(text)
    if user_m is None:
        return False
    nl = text.find("\n", user_m.end())
    if nl == -1:
        return False
    return _ASSISTANT_TURN_LINE_RE.search(text, nl + 1) is not None


def _scan_text_for_violations(
    text: str,
    field_path: str,
    out: list[str],
    *,
    env_secrets: list[str] | None = None,
) -> None:
    def add(code: str) -> None:
        entry = f"{field_path}: {code}" if field_path else code
        if entry not in out:
            out.append(entry)

    active_secrets = env_secrets if env_secrets is not None else _active_env_secrets()
    if (
        _URL_CRED_RE.search(text)
        or _QUERY_SECRET_RE.search(text)
        or _HEADER_SECRET_RE.search(text)
        or _COOKIE_HEADER_RE.search(text)
        or _BEARER_TOKEN_RE.search(text)
        or any(pat.search(text) for pat in _KNOWN_KEY_PATTERNS)
        or any(secret in text for secret in active_secrets)
    ):
        add("raw_secret_detected")

    if _EMAIL_RE.search(text):
        add("raw_email_detected")

    if any(pat.search(text) for pat in _PROMPT_DUMP_PATTERNS) or _has_user_assistant_transcript(
        text
    ):
        add("raw_prompt_dump_detected")

    if _TCKN_EXPLICIT_RE.search(text) or any(
        is_valid_tckn(m.group(1)) for m in ELEVEN_DIGITS_RE.finditer(text)
    ):
        add("pii_tckn_detected")


def detect_provenance_violations(payload: Any, *, _prefix: str = "") -> list[str]:
    """Recursively scan a provenance payload for secrets, emails, TCKN, or prompt dumps."""
    violations: list[str] = []
    env_secrets = _active_env_secrets()

    def walk(value: Any, path: str) -> None:
        if value is None or isinstance(value, (bool, int, float)):
            return
        if isinstance(value, str):
            _scan_text_for_violations(value, path, violations, env_secrets=env_secrets)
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
        _scan_text_for_violations(str(value), path, violations, env_secrets=env_secrets)

    walk(payload, _prefix)
    return violations


def assert_clean_provenance(payload: Any) -> None:
    """Raise ValueError if payload contains raw secrets, emails, PII, or prompt dumps."""
    violations = detect_provenance_violations(payload)
    if violations:
        raise ValueError(
            "Provenance privacy/security violation: " + "; ".join(violations)
        )


__all__ = [
    "ELEVEN_DIGITS_RE",
    "ENV_SECRET_NAMES",
    "assert_clean_provenance",
    "detect_provenance_violations",
    "is_valid_tckn",
    "normalize_doi",
]
