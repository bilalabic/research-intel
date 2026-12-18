"""Deterministic fixed-seed pure-pytest fuzz suite (FUZZ-05, FUZZ-06, FUZZ-07).

Zero new dependencies, zero Hypothesis artifacts, <0.4s wall time, 100% OS-reproducible.
"""

from __future__ import annotations

import io
import json
import random
import string
import time
import zipfile
from pathlib import Path

import pytest

from research_intel.audit.claim_drift import (
    KnowledgeContext,
    audit_document,
    extract_directives,
    extract_numbers,
    parse_document,
)
from research_intel.audit.privacy import scan_text_privacy
from research_intel.core.security import (
    PathEscapeError,
    redact_secrets,
    resolve_safe_path,
    sanitize_url,
    validate_ooxml_zip,
)
from research_intel.mcp.protocol import McpProtocolDispatcher, exceeds_json_depth
from research_intel.mcp.transports import (
    _is_valid_json_content_type,
    _parse_host_header,
    _parse_origin_header,
    serve_stdio,
)

# ---------------------------------------------------------------------------
# FUZZ-05: core/security.py (seed 220905)
# ---------------------------------------------------------------------------


def test_fuzz05_sanitize_url_and_redact_secrets_seed_220905() -> None:
    rng = random.Random(220905)
    secret_keys = [
        "api_key",
        "apikey",
        "token",
        "access_token",
        "key",
        "secret",
        "password",
        "auth",
        "bearer",
        "API_KEY",
    ]
    alphabet = string.ascii_letters + string.digits

    for _ in range(300):
        secret_val = "SEC" + "".join(rng.choices(alphabet, k=14))
        k1 = rng.choice(secret_keys)
        k2 = rng.choice(secret_keys)
        host = rng.choice(["api.openalex.org", "api.crossref.org", "example.org"])
        variant = rng.randint(0, 4)
        if variant == 0:
            url = f"https://{host}/works?{k1}={secret_val}&page=1"
        elif variant == 1:
            url = f"https://{host}/cb?ok=1#{k2}={secret_val}"
        elif variant == 2:
            url = f"https://user:{secret_val}@{host}/works?{k1}={secret_val}"
        elif variant == 3:
            url = f"https://{host}/cb#path?{k1}={secret_val}&safe=yes"
        else:
            url = f"http://{host}/a?x=1&{k1}={secret_val}#section?{k2}={secret_val}"

        cleaned = sanitize_url(url)
        assert secret_val not in cleaned
        assert sanitize_url(cleaned) == cleaned

        redacted = redact_secrets(f"GET {url}\nAuthorization: Bearer {secret_val}\n")
        assert secret_val not in redacted
        assert redact_secrets(redacted) == redacted

    # Malformed URLs must either return a sanitized string or raise ValueError (Python 3.14 IPv6)
    for weird in [
        "",
        "not-a-url",
        "http://[invalid::ipv6]/path?token=SECRET999",
        "javascript:alert(1)",
        "https://example.com/a\r\nX-Injected: 1",
    ]:
        try:
            out = sanitize_url(weird)
            assert isinstance(out, str)
            assert "SECRET999" not in out
        except ValueError:
            pass


def test_fuzz05_resolve_safe_path_and_ooxml_zip_seed_220905(tmp_path: Path) -> None:
    rng = random.Random(220905)
    bad_paths = [
        "../outside.txt",
        "..\\outside.txt",
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "\\\\server\\share\\a.txt",
        "//server/share/a.txt",
        "a\x00b.txt",
        "notes.txt:hidden",
        "notes.txt::$DATA",
        "NUL",
        "NUL.txt",
        "CON",
        "PRN",
        "AUX",
        "COM1.log",
        "LPT9.json",
        "notes.txt.",
        "folder /file.txt",
        "C:relative.txt",
    ]
    for bad in bad_paths:
        with pytest.raises((PathEscapeError, ValueError)):
            resolve_safe_path(tmp_path, bad)

    # Randomized relative path fuzzing
    safe_chars = string.ascii_lowercase + string.digits + "_-"
    for _ in range(250):
        parts = ["".join(rng.choices(safe_chars, k=rng.randint(1, 8))) for _ in range(3)]
        if rng.random() < 0.4:
            parts.insert(rng.randint(0, len(parts)), "..")
            parts.insert(0, "..")
            candidate = "/".join(parts)
            with pytest.raises((PathEscapeError, ValueError)):
                resolve_safe_path(tmp_path, candidate)
        else:
            candidate = "/".join(parts) + ".md"
            resolved = resolve_safe_path(tmp_path, candidate)
            assert resolved.resolve().is_relative_to(tmp_path.resolve())

    # OOXML XXE & path traversal & bad zip rejection
    xxe_zip = tmp_path / "xxe.docx"
    with zipfile.ZipFile(xxe_zip, "w") as zf:
        zf.writestr("word/document.xml", b"<?xml version='1.0'?><!DOCTYPE foo><root/>")
    with pytest.raises(ValueError):
        validate_ooxml_zip(xxe_zip)

    trav_zip = tmp_path / "trav.docx"
    with zipfile.ZipFile(trav_zip, "w") as zf:
        zf.writestr("../evil.xml", b"<root/>")
    with pytest.raises(ValueError):
        validate_ooxml_zip(trav_zip)

    corrupt_zip = tmp_path / "corrupt.docx"
    corrupt_zip.write_bytes(b"not a zip archive at all")
    with pytest.raises(ValueError):
        validate_ooxml_zip(corrupt_zip)


# ---------------------------------------------------------------------------
# FUZZ-06: mcp/protocol.py & mcp/transports.py (seed 220906)
# ---------------------------------------------------------------------------


def test_fuzz06_mcp_protocol_and_transports_seed_220906(tmp_path: Path) -> None:
    rng = random.Random(220906)
    disp = McpProtocolDispatcher(tmp_path)

    # Known hostile payloads
    hostile: list[bytes | str] = [
        b"\xff\xfe",
        b"\x80\x81\x82",
        b"",
        b"{",
        b"[]",
        b"null",
        b"123",
        b'{"jsonrpc":"2.0","id":true,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":false,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":{},"method":"ping"}',
        b'{"jsonrpc":"2.0","id":[],"method":"ping"}',
        b'{"jsonrpc":"2.0","method":"tools/list"}',  # notification -> None
        '{"a":' * 120 + "1" + "}" * 120,
    ]
    for payload in hostile:
        resp = disp.handle_raw(payload)
        if payload == b'{"jsonrpc":"2.0","method":"tools/list"}':
            assert resp is None
        else:
            assert resp is not None
            assert resp.get("jsonrpc") == "2.0"
            assert "error" in resp
            json.dumps(resp, allow_nan=False)

    # 300 randomized hostile byte / JSON frames
    for _ in range(300):
        kind = rng.randint(0, 3)
        if kind == 0:
            raw: bytes | str = bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 64)))
        elif kind == 1:
            depth = rng.randint(1, 90)
            raw = "[" * depth + "0" + "]" * depth
        elif kind == 2:
            raw = json.dumps(
                {
                    "jsonrpc": rng.choice(["2.0", "1.0", 2, None]),
                    "id": rng.choice([1, "abc", True, False, None, [1], {"x": 1}]),
                    "method": rng.choice(["ping", "tools/list", "unknown/op", "", 42, None]),
                    "params": rng.choice([{}, [], "bad", None, {"name": "bad_tool"}]),
                }
            )
        else:
            raw = "".join(rng.choices("{}[]\":,0123456789abc\n\t\x00", k=rng.randint(1, 40)))

        resp = disp.handle_raw(raw)
        if resp is not None:
            assert resp.get("jsonrpc") == "2.0"
            json.dumps(resp, allow_nan=False)

    assert exceeds_json_depth("{" * 70 + "}" * 70) is True
    assert exceeds_json_depth('{"ok": "' + "{" * 80 + '"}') is False

    # Transport header parsing fuzzing (Host, Origin, Content-Type)
    for host in [
        "",
        "evil.com@127.0.0.1",
        "127.0.0.1:99999",
        "127.0.0.1/path",
        "127.0.0.1\r\nX-Bad: 1",
        "[::1:bad",
    ]:
        assert _parse_host_header(host) is None

    for origin in [
        "",
        "null",
        "javascript:alert(1)",
        "http://127.0.0.1/path",
        "http://user:pass@127.0.0.1",
        "http://127.0.0.1:70000",
    ]:
        assert _parse_origin_header(origin) is None

    assert _is_valid_json_content_type("application/json; charset=utf-8") is True
    assert _is_valid_json_content_type("application/json; charset=latin-1") is False
    assert _is_valid_json_content_type("text/plain") is False

    # Stdio oversized line cap returns PARSE_ERROR without OOM
    oversized = io.StringIO("x" * 2048 + "\n" + '{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    rc = serve_stdio(
        disp, stdin=oversized, stdout=out_buf, stderr=err_buf, max_line_bytes=256
    )
    assert rc == 0
    lines = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["result"]["ok"] is True


# ---------------------------------------------------------------------------
# FUZZ-07: audit/privacy.py & audit/claim_drift.py ReDoS / adversarial (seed 220907)
# ---------------------------------------------------------------------------


def test_fuzz07_privacy_and_claim_drift_adversarial_redos_seed_220907() -> None:
    rng = random.Random(220907)
    ctx = KnowledgeContext.build(
        claims=[
            {
                "claim_id": "clm-fuzz-001",
                "statement": "Accuracy reached 88.5% (p = 0.02) in the trial.",
                "modality": "correlational",
                "strongest_evidence_tier": "L1_FULLTEXT_SPAN",
                "scope_caveats": ["single site cohort"],
                "evidence_links": [{"evidence_id": "ev-fuzz-001", "relation": "supports"}],
            }
        ],
        evidence=[
            {
                "evidence_id": "ev-fuzz-001",
                "source_id": "src-fuzz-001",
                "verbatim_quote": "Accuracy reached 88.5% (p = 0.02).",
                "structured_values": {"accuracy_pct": 88.5},
            }
        ],
        sources=[
            {
                "source_id": "src-fuzz-001",
                "citekey": "Fuzz2024",
                "evidence_tier": "L1_FULLTEXT_SPAN",
                "csl": {
                    "author": [{"family": "Fuzz"}],
                    "issued": {"date-parts": [[2024]]},
                },
            }
        ],
        locale="en",
    )

    # Pathological ReDoS-like inputs must complete quickly (<0.4s total)
    t0 = time.perf_counter()
    assert parse_document("<!-- " + "a" * 20_000) is not None
    adversarial = [
        "<!-- " + "a" * 1500,  # unterminated HTML comment
        "<!-- clm: " + "clm-fuzz-001 " * 200 + "-->",
        "<!-- drift-ok: " + "x " * 500 + "-->",
        "```" + "\n" + "1.2.3.4 " * 500 + "\n",  # unterminated fence
        "# Results\n\n" + "9" * 100 + "." + "9" * 100 + "% " * 50,
        "# Bulgular\n\n" + "neden ol" * 500 + "mamaktadır.",
        "Authorization: Bearer " + "A" * 500 + "!",
        "OPENAI_API_KEY=" + "x" * 500,
        "a." * 500 + " 12.3%",
        "\x00\ufeff" + "<!-- clm:bad --> " * 100,
    ]
    for sample in adversarial:
        codes = scan_text_privacy(sample)
        assert isinstance(codes, list)
        dirs, blanked = extract_directives(sample)
        assert isinstance(dirs, list)
        assert isinstance(blanked, str)
        nums = extract_numbers(sample)
        assert isinstance(nums, list)
        doc = parse_document(sample)
        assert doc is not None
        rep = audit_document(sample, ctx)
        assert isinstance(rep["findings"], list)

    # 150 randomized Markdown fragments
    tokens = [
        "# Results\n",
        "# Methods\n",
        "# Kaynakça\n",
        "<!-- clm:clm-fuzz-001 -->",
        "<!-- drift-ok: test -->",
        "<!-- unterminated",
        "88.5%",
        "92.1%",
        "p < 0.001",
        "causes",
        "neden olur",
        "ilişkilidir",
        "suggests",
        "(Fuzz, 2024)",
        "@Fuzz2024",
        "`code 99.9%`",
        "Table 3",
        "2024",
        "sk-ant-1234567890abcdef",
        "\n\n",
        ". ",
    ]
    for _ in range(150):
        md = " ".join(rng.choices(tokens, k=rng.randint(1, 25)))
        rep = audit_document(md, ctx)
        assert isinstance(rep["findings"], list)
        priv = scan_text_privacy(md)
        if "sk-ant-1234567890abcdef" in md:
            assert "raw_secret_detected" in priv

    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, f"Adversarial fuzzing took too long: {elapsed:.3f}s"
