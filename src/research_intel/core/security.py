"""Security, secret redaction, provenance privacy, SSRF, OOXML, and path traversal guards."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import sys
import urllib.parse
import zipfile
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any


class PathEscapeError(ValueError):
    """Raised when a path escapes its root or uses unsafe OS/NTFS constructs."""


WINDOWS_RESERVED_DEVICE_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![/\\])")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_OOXML_XML_SUFFIXES: tuple[str, ...] = (".xml", ".rels", ".vml")
_FORBIDDEN_XML_TOKENS: tuple[bytes, ...] = (b"<!doctype", b"<!entity")
_XML_BOMS: tuple[bytes, ...] = (
    b"\xff\xfe\x00\x00",
    b"\x00\x00\xfe\xff",
    b"\xef\xbb\xbf",
    b"\xff\xfe",
    b"\xfe\xff",
)

SENSITIVE_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "key",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "session_token",
        "client_secret",
        "private_key",
        "auth",
        "bearer",
        "secret",
        "password",
        "passwd",
        "x-api-key",
        "mailto",
        "signature",
        "sig",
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
_ELEVEN_DIGITS_RE = re.compile(r"(?<![A-Za-z0-9])([1-9]\d{10})(?![A-Za-z0-9])")


def is_windows_reserved_name(name: str) -> bool:
    """Return True if ``name`` (or its pre-dot/pre-colon stem) is a Windows reserved device."""
    cleaned = name.strip().rstrip(". ")
    if not cleaned:
        return False
    stem = cleaned.split(":", 1)[0].split(".", 1)[0].upper()
    return stem in WINDOWS_RESERVED_DEVICE_NAMES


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


def _scrub_fragment(fragment: str, blocked: frozenset[str]) -> str:
    if not fragment:
        return ""
    if "?" in fragment:
        frag_path, frag_query = fragment.split("?", 1)
        pairs = urllib.parse.parse_qsl(frag_query, keep_blank_values=True)
        filtered = [(k, v) for k, v in pairs if k.lower() not in blocked]
        clean_qs = urllib.parse.urlencode(filtered, doseq=True)
        return f"{frag_path}?{clean_qs}" if clean_qs else frag_path
    if "=" in fragment:
        pairs = urllib.parse.parse_qsl(fragment, keep_blank_values=True)
        if pairs:
            filtered = [(k, v) for k, v in pairs if k.lower() not in blocked]
            return urllib.parse.urlencode(filtered, doseq=True)
    return fragment


def sanitize_url(url: str, *, extra_params: Iterable[str] = ()) -> str:
    """Strip credentials and sensitive query/fragment parameters from a URL for cache/logs."""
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

    clean_fragment = _scrub_fragment(parts.fragment, blocked)
    return urllib.parse.urlunsplit(
        (parts.scheme, netloc, parts.path, clean_query, clean_fragment)
    )


def _redact_pem_private_keys(text: str) -> str:
    """Redact full PEM private-key blocks and lone BEGIN headers in strict O(N) time."""
    if "PRIVATE KEY-----" not in text:
        return text
    out: list[str] = []
    pos = 0
    no_more_end = False
    while True:
        begin_m = _PEM_BEGIN_RE.search(text, pos)
        if begin_m is None:
            out.append(text[pos:])
            break
        out.append(text[pos : begin_m.start()])
        if not no_more_end:
            end_m = _PEM_END_RE.search(text, begin_m.end())
            if end_m is not None:
                out.append("[REDACTED]")
                pos = end_m.end()
                continue
            no_more_end = True
        out.append("[REDACTED]")
        pos = begin_m.end()
    return "".join(out)


def _has_user_assistant_transcript(text: str) -> bool:
    """Detect multi-line ``user: ...\\nassistant: ...`` prompt dumps in strict O(N) time."""
    user_m = _USER_TURN_LINE_RE.search(text)
    if user_m is None:
        return False
    nl = text.find("\n", user_m.end())
    if nl == -1:
        return False
    return _ASSISTANT_TURN_LINE_RE.search(text, nl + 1) is not None


def _strip_xml_bom(raw: bytes) -> bytes:
    for bom in _XML_BOMS:
        if raw.startswith(bom):
            return raw[len(bom) :]
    return raw


def redact_secrets(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """Mask API keys, bearer/basic/cookie headers, URL creds/params, PEM/JWT, and env secrets."""
    redacted = _URL_CRED_RE.sub(r"\1[REDACTED]@", text)
    redacted = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _HEADER_SECRET_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _COOKIE_HEADER_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _redact_pem_private_keys(redacted)
    for pat in _KNOWN_KEY_PATTERNS:
        redacted = pat.sub("[REDACTED]", redacted)

    base_literals = [
        *_active_env_secrets(),
        *(s.strip() for s in extra_secrets if s and len(s.strip()) >= 6),
    ]
    literals: set[str] = set(base_literals)
    for secret in base_literals:
        encoded = urllib.parse.quote(secret, safe="")
        if encoded != secret and len(encoded) >= 6:
            literals.add(encoded)

    for secret in sorted(literals, key=len, reverse=True):
        if secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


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
        _is_valid_tckn(m.group(1)) for m in _ELEVEN_DIGITS_RE.finditer(text)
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


def _validate_relative_segment(segment: str) -> None:
    if not segment or segment in {".", ".."}:
        return
    if ":" in segment:
        raise PathEscapeError("Path contains forbidden NTFS stream character ':'")
    if segment != segment.rstrip(". \t\r\n"):
        raise PathEscapeError("Path component ends with forbidden trailing dot or whitespace")
    if is_windows_reserved_name(segment):
        raise PathEscapeError("Path component uses forbidden Windows reserved device name")


def resolve_safe_path(root: Path | str, rel: Path | str) -> Path:
    """Resolve ``rel`` strictly inside ``root``, rejecting traversal, UNC, ADS, and Win devices."""
    rel_str = str(rel)
    if "\x00" in rel_str:
        raise PathEscapeError("Path contains null byte")
    if rel_str.startswith(("\\\\", "//")):
        raise PathEscapeError("UNC or network path is not allowed")
    if _DRIVE_RELATIVE_RE.match(rel_str):
        raise PathEscapeError("Drive-relative path is not allowed")
    if sys.platform != "win32" and rel_str.startswith("\\"):
        raise PathEscapeError("Windows root-relative path is not allowed")

    root_path = Path(root)
    root_resolved = root_path.resolve()
    # Normalize Windows backslash separators on POSIX before Path() construction so
    # traversal payloads like "..\\outside.txt" fail closed consistently across all OSes.
    norm_rel_str = rel_str.replace("\\", "/") if sys.platform != "win32" else rel_str
    rel_path = Path(norm_rel_str)

    # Validate raw lexical path components BEFORE Path.resolve() so Windows does not
    # silently strip trailing dots/spaces or map reserved names / ADS streams.
    if not rel_path.is_absolute():
        for seg in re.split(r"[/\\]+", norm_rel_str):
            _validate_relative_segment(seg)
    else:
        raw_anchor = rel_path.anchor
        raw_tail = norm_rel_str[len(raw_anchor) :] if raw_anchor else norm_rel_str
        # Determine portion relative to root (case-insensitive prefix match on Windows)
        rel_segments: list[str] | None = None
        for base in (root_resolved, root_path):
            try:
                rel_segments = list(rel_path.relative_to(base).parts)
                break
            except ValueError:
                pass
        if rel_segments is not None:
            for seg in rel_segments:
                _validate_relative_segment(seg)
        else:
            # Even if lexical prefix differs (e.g. symlinked root), check tail segments
            tail_parts = [p for p in re.split(r"[/\\]+", raw_tail) if p]
            if tail_parts:
                _validate_relative_segment(tail_parts[-1])
                for seg in tail_parts:
                    if ":" in seg:
                        raise PathEscapeError("Path contains forbidden NTFS stream character ':'")

    candidate = (
        rel_path.resolve() if rel_path.is_absolute() else (root_resolved / rel_path).resolve()
    )

    if not candidate.is_relative_to(root_resolved):
        raise PathEscapeError("Path escapes root directory")

    for part in candidate.relative_to(root_resolved).parts:
        _validate_relative_segment(part)

    return candidate


def validate_ooxml_zip(
    path: Path | str,
    *,
    max_compressed_bytes: int = 50_000_000,
    max_uncompressed_bytes: int = 100_000_000,
    max_entries: int = 2000,
    max_ratio: float = 100.0,
) -> None:
    """Zero-dependency OOXML ZIP-bomb and XML DTD/ENTITY (XXE) guard for DOCX/XLSX files."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"OOXML file not found: {target.name}")

    compressed_size = target.stat().st_size
    if compressed_size > max_compressed_bytes:
        raise ValueError(
            f"OOXML archive exceeds maximum compressed size "
            f"({compressed_size} > {max_compressed_bytes} bytes)."
        )

    try:
        zf = zipfile.ZipFile(target, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Invalid OOXML ZIP archive: {exc}") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise ValueError(
                f"OOXML archive exceeds maximum entry count ({len(infos)} > {max_entries})."
            )

        declared_total = sum(max(0, info.file_size) for info in infos)
        if declared_total > max_uncompressed_bytes:
            raise ValueError(
                f"OOXML archive declared uncompressed size exceeds limit "
                f"({declared_total} > {max_uncompressed_bytes} bytes)."
            )

        actual_total = 0
        for info in infos:
            raw_name = info.filename
            if (
                "\x00" in raw_name
                or raw_name.startswith(("/", "\\"))
                or _DRIVE_PREFIX_RE.match(raw_name) is not None
                or any(part == ".." for part in re.split(r"[/\\]+", raw_name))
            ):
                raise ValueError(
                    f"OOXML archive contains unsafe member path: {info.filename!r}"
                )
            if info.is_dir():
                continue

            if info.file_size > 0 and info.compress_size <= 0:
                raise ValueError(
                    f"OOXML member {info.filename!r} declares zero compressed size "
                    f"with {info.file_size} uncompressed bytes."
                )

            lower_name = raw_name.lower()
            is_xml_member = lower_name.endswith(_OOXML_XML_SUFFIXES)
            entry_actual = 0
            tail = b""
            sniffed = False

            try:
                with zf.open(info, "r") as member_fh:
                    while True:
                        chunk = member_fh.read(65536)
                        if not chunk:
                            break
                        entry_actual += len(chunk)
                        actual_total += len(chunk)
                        if actual_total > max_uncompressed_bytes:
                            raise ValueError(
                                f"OOXML archive exceeds maximum uncompressed size "
                                f"({max_uncompressed_bytes} bytes)."
                            )
                        if entry_actual >= 4096:
                            if info.compress_size <= 0:
                                raise ValueError(
                                    f"OOXML member {info.filename!r} declares zero compressed "
                                    f"size with {entry_actual} uncompressed bytes."
                                )
                            if (entry_actual / info.compress_size) > max_ratio:
                                raise ValueError(
                                    f"OOXML member {info.filename!r} exceeds maximum "
                                    f"decompression ratio ({max_ratio:.1f}x)."
                                )

                        chunk_for_xml = chunk
                        if not sniffed:
                            sniffed = True
                            chunk_for_xml = _strip_xml_bom(chunk)
                            if not is_xml_member:
                                sniff_norm = (
                                    chunk_for_xml.replace(b"\x00", b"").lstrip().lower()
                                )
                                if sniff_norm.startswith(
                                    (b"<?xml", b"<!doctype", b"<!entity", b"<!--")
                                ):
                                    is_xml_member = True

                        if is_xml_member:
                            # Strip NUL bytes to catch UTF-16/UTF-32 encoded <!DOCTYPE / <!ENTITY
                            normalized_chunk = chunk_for_xml.replace(b"\x00", b"").lower()
                            window = tail + normalized_chunk
                            for tok in _FORBIDDEN_XML_TOKENS:
                                if tok in window:
                                    raise ValueError(
                                        f"Disallowed XML DTD/ENTITY declaration in OOXML "
                                        f"member {info.filename!r}."
                                    )
                            tail = window[-32:]
            except zipfile.BadZipFile as exc:
                raise ValueError(f"Invalid OOXML ZIP archive: {exc}") from exc

        if (
            actual_total >= 4096
            and compressed_size > 0
            and (actual_total / compressed_size) > max_ratio
        ):
            raise ValueError(
                f"OOXML archive exceeds maximum overall decompression ratio ({max_ratio:.1f}x)."
            )


def is_public_ip(ip_str: str) -> bool:
    """Return True iff ``ip_str`` parses as a globally routable public IP address."""
    cleaned = ip_str.strip().strip("[]").split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _parse_obfuscated_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    cleaned = host.strip().strip("[]").split("%", 1)[0]
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        pass
    # Catch integer, hex, octal, or shorthand IPv4 literals (e.g. 2130706433, 0x7f000001, 127.1)
    v4_candidate = cleaned
    if cleaned.lower().startswith("::ffff:"):
        v4_candidate = cleaned[7:]
    if re.fullmatch(r"[0-9a-fA-FxX.]+", v4_candidate):
        try:
            packed = socket.inet_aton(v4_candidate)
            return ipaddress.IPv4Address(packed)
        except OSError:
            pass
    return None


def is_forbidden_host_literal(hostname: str) -> bool:
    """Return True if ``hostname`` is a local/internal name or non-public IP literal."""
    lower = hostname.strip().lower().rstrip(".")
    if not lower:
        return True
    if lower in {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}:
        return True
    if lower.endswith((".localhost", ".local", ".internal")):
        return True
    parsed_ip = _parse_obfuscated_ip(lower)
    if parsed_ip is not None:
        return not is_public_ip(str(parsed_ip))
    return False


def _is_loopback_ip(ip_str: str) -> bool:
    """Return True iff ``ip_str`` parses as a loopback IP address (127.0.0.0/8 or ::1)."""
    cleaned = ip_str.strip().strip("[]").split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_loopback)


def _canonical_ip_literal(ip_str: str) -> str | None:
    """Return canonical IP literal string (unwrapping IPv4-mapped IPv6), or None if invalid."""
    cleaned = ip_str.strip().strip("[]").split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip)


def resolve_and_validate_public_ips(
    host: str,
    port: int,
    *,
    allow_loopback: bool = False,
    dns_resolver: Callable[..., Any] | None = None,
) -> list[str]:
    """Resolve ``host`` once and verify EVERY returned A/AAAA IP is public (or loopback if allowed).

    Returns a deduplicated list of validated canonical IP literal strings suitable for direct
    IP-pinned TCP connections (eliminating DNS #1 vs DNS #2 rebinding TOCTOU). Raises
    ``ValueError`` fail-closed if the host literal or ANY resolved address is private,
    link-local, multicast, reserved, unspecified, or IPv4-mapped private.
    """
    raw_host = host.strip().strip("[]").lower().rstrip(".")
    if not raw_host:
        raise ValueError("Outbound host must not be empty.")
    try:
        port_num = int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid outbound port {port!r}.") from exc
    if port_num < 1 or port_num > 65535:
        raise ValueError(f"Invalid outbound port {port_num}; expected 1..65535.")

    parsed_literal = _parse_obfuscated_ip(raw_host)
    if parsed_literal is not None:
        literal_str = str(parsed_literal)
        allowed = is_public_ip(literal_str) or (allow_loopback and _is_loopback_ip(literal_str))
        if not allowed:
            raise ValueError(
                f"Blocked non-public or local outbound host {raw_host!r} (SSRF protection)."
            )
        canonical = _canonical_ip_literal(literal_str)
        if canonical is None:
            raise ValueError(
                f"Blocked non-public or local outbound host {raw_host!r} (SSRF protection)."
            )
        return [canonical]

    is_localhost_name = raw_host in {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    } or raw_host.endswith(".localhost")
    if is_localhost_name and not allow_loopback:
        raise ValueError(
            f"Blocked non-public or local outbound host {raw_host!r} (SSRF protection)."
        )
    if raw_host.endswith((".local", ".internal")):
        raise ValueError(
            f"Blocked non-public or local outbound host {raw_host!r} (SSRF protection)."
        )

    resolver = dns_resolver or socket.getaddrinfo
    try:
        infos = resolver(raw_host, port_num, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(
            f"DNS resolution failed for outbound host {raw_host!r}: {type(exc).__name__}"
        ) from exc
    if not infos:
        raise ValueError(f"DNS resolution returned no addresses for host {raw_host!r}.")

    verified_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        ip_val = str(sockaddr[0])
        allowed = is_public_ip(ip_val) or (allow_loopback and _is_loopback_ip(ip_val))
        if not allowed:
            raise ValueError(
                f"Blocked outbound host {raw_host!r}: resolved to non-public IP address "
                "(SSRF protection)."
            )
        canonical = _canonical_ip_literal(ip_val)
        if canonical is None:
            raise ValueError(
                f"Blocked outbound host {raw_host!r}: resolved to non-public IP address "
                "(SSRF protection)."
            )
        if canonical not in seen:
            seen.add(canonical)
            verified_ips.append(canonical)

    if not verified_ips:
        raise ValueError(f"DNS resolution returned no addresses for host {raw_host!r}.")
    return verified_ips


def validate_public_http_url(
    url: str,
    *,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
    check_dns: bool = True,
    dns_resolver: Callable[..., Any] | None = None,
) -> str:
    """Validate an outbound HTTP(S) URL against SSRF, embedded credentials, and non-public IPs."""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("Outbound URL must not be empty.")
    parts = urllib.parse.urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in allowed_schemes:
        raise ValueError(
            f"Disallowed URL scheme {parts.scheme!r}; expected one of {allowed_schemes}."
        )
    if parts.username is not None or parts.password is not None:
        raise ValueError("Outbound URL must not contain embedded user credentials.")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Outbound URL is missing a valid hostname.")
    if is_forbidden_host_literal(host):
        raise ValueError(
            f"Blocked non-public or local outbound host {host!r} (SSRF protection)."
        )

    if check_dns:
        port = parts.port or (443 if scheme == "https" else 80)
        resolve_and_validate_public_ips(
            host,
            port,
            allow_loopback=False,
            dns_resolver=dns_resolver,
        )
    return cleaned


def is_mocked_httpx_client(client: Any) -> bool:
    """Return True if an ``httpx.Client`` uses ``MockTransport`` or an active ``respx`` mock."""
    transport = getattr(client, "_transport", None)
    if transport is None:
        return False
    if type(transport).__name__ == "MockTransport":
        return True
    if getattr(type(transport), "__module__", "").startswith("respx"):
        return True
    handle_req = getattr(transport, "handle_request", None)
    if getattr(handle_req, "__module__", "").startswith("respx"):
        return True
    pool = getattr(transport, "_pool", None)
    if pool is not None:
        pool_handle = getattr(pool, "handle_request", None)
        if getattr(pool_handle, "__module__", "").startswith("respx"):
            return True
    return False


def has_xml_dtd_or_entity(payload: str | bytes) -> bool:
    """Return True if an XML payload declares ``<!DOCTYPE`` or ``<!ENTITY``."""
    raw = payload.encode("utf-8", errors="ignore") if isinstance(payload, str) else payload
    normalized = _strip_xml_bom(raw).replace(b"\x00", b"").lower()
    return any(tok in normalized for tok in _FORBIDDEN_XML_TOKENS)
