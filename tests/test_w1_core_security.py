"""Wave 1 regression tests for P0 security, Cross-OS IO, core text/stemming, and unified errors.

Covers R23-001, R23-002, R23-003, R23-004, R23-007, R23-025, R23-028, R23-035, R23-041,
R23-051, and R23-052.
"""

from __future__ import annotations

import io
import json
import os
import struct
import threading
import time
import types
import zipfile
from pathlib import Path
from typing import Any

import matplotlib
import pytest
from docx import Document

matplotlib.use("Agg")
import matplotlib.pyplot as plt

from research_intel.batch.spec import load_batch_spec
from research_intel.core.cli_envelope import emit_result
from research_intel.core.errors import (
    IntegrityBlockedError,
    OptionalDependencyError,
    ResearchIntelError,
    TransientNetworkError,
    UsageOrSchemaError,
)
from research_intel.core.io_utils import (
    append_jsonl_locked,
    load_structured_input,
    read_jsonl,
    read_stdin_text,
    safe_load_yaml,
    sha256_text,
    workspace_file_lock,
    write_text_utf8,
)
from research_intel.core.security import (
    PathEscapeError,
    detect_provenance_violations,
    is_forbidden_host_literal,
    redact_secrets,
    resolve_safe_path,
    validate_ooxml_zip,
)
from research_intel.core.text import (
    GENERATED_REPORT_MARKER,
    extract_citations,
    fold_tr,
    is_generated_report,
    norm_words,
    normalize_doi,
    stem_tr_en,
    strip_fenced_blocks,
    text_similarity,
)
from research_intel.export import figstyle
from research_intel.export.pdf_render import (
    convert_with_soffice,
    convert_with_word,
    render_docx_to_pdf,
)
from research_intel.schemas.common import CliMessage, ExitCode

# ---------------------------------------------------------------------------
# R23-001: Cross-OS resolve_safe_path backslash traversal
# ---------------------------------------------------------------------------


def test_r23_001_resolve_safe_path_rejects_backslash_traversal_on_all_os(tmp_path: Path) -> None:
    for bad in (
        "..\\outside.txt",
        "sub\\..\\..\\outside.txt",
        "\\etc\\passwd",
        f"{tmp_path}\\..\\outside.txt",
        "C:\\Windows\\win.ini",
        "\\\\server\\share\\file.txt",
    ):
        with pytest.raises(PathEscapeError):
            resolve_safe_path(tmp_path, bad)

    # Benign relative nested path using backslashes resolves safely inside root
    safe = resolve_safe_path(tmp_path, "sources\\nested\\paper.pdf")
    assert safe.is_relative_to(tmp_path.resolve())
    assert safe.name == "paper.pdf"


# ---------------------------------------------------------------------------
# R23-002: YAML Billion Laughs alias bomb, depth cap, bounded stdin, batch/spec
# ---------------------------------------------------------------------------


def _build_billion_laughs_yaml(depth: int = 6, fanout: int = 10) -> str:
    lines = ['a0: &a0 "x"']
    for level in range(1, depth + 1):
        refs = ", ".join(f"*a{level - 1}" for _ in range(fanout))
        lines.append(f"a{level}: &a{level} [{refs}]")
    return "\n".join(lines) + "\n"


def test_r23_002_yaml_alias_bomb_depth_and_batch_spec_blocked(tmp_path: Path) -> None:
    bomb = _build_billion_laughs_yaml(depth=6, fanout=10)
    t0 = time.perf_counter()
    with pytest.raises(ValueError, match="alias"):
        safe_load_yaml(bomb)
    assert time.perf_counter() - t0 < 1.0

    # Deep nesting without aliases also rejected fast
    deep = "[" * 40 + "1" + "]" * 40
    with pytest.raises(ValueError, match="nesting depth"):
        safe_load_yaml(deep)

    # batch/spec.py uses safe_load_yaml instead of raw yaml.safe_load
    bomb_spec = tmp_path / "bomb_batch.yaml"
    bomb_spec.write_text(bomb, encoding="utf-8")
    t1 = time.perf_counter()
    with pytest.raises(ValueError, match="alias"):
        load_batch_spec(bomb_spec)
    assert time.perf_counter() - t1 < 1.0


def test_r23_002_bounded_stdin_read(monkeypatch: pytest.MonkeyPatch) -> None:
    class _SpyBytesBuffer:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload
            self.read_sizes: list[int | None] = []

        def read(self, size: int = -1) -> bytes:
            self.read_sizes.append(size)
            assert size > 0, "stdin buffer.read() must be called with an explicit byte limit"
            return self._payload[:size]

    class _FakeBinaryStdin:
        def __init__(self, payload: bytes) -> None:
            self.buffer = _SpyBytesBuffer(payload)

    big_stdin = _FakeBinaryStdin(b'{"k":"' + b"a" * 200 + b'"}')
    monkeypatch.setattr("sys.stdin", big_stdin)
    with pytest.raises(ValueError, match="maximum allowed size"):
        read_stdin_text(max_bytes=64)
    assert big_stdin.buffer.read_sizes == [65]

    ok_stdin = _FakeBinaryStdin(b'{"ok": true}')
    monkeypatch.setattr("sys.stdin", ok_stdin)
    loaded = load_structured_input(None, use_stdin=True, max_bytes=64)
    assert loaded == {"ok": True}
    assert ok_stdin.buffer.read_sizes == [65]

    # Text-only StringIO fallback (no .buffer) is also strictly bounded
    monkeypatch.setattr("sys.stdin", io.StringIO("x" * 200))
    with pytest.raises(ValueError, match="maximum allowed size"):
        read_stdin_text(max_bytes=64)


# ---------------------------------------------------------------------------
# R23-003 & R23-041: Linear-time ReDoS immunity + extended secret redaction
# ---------------------------------------------------------------------------


def test_r23_003_and_r23_041_redos_linear_and_header_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. PEM private-key ReDoS payload stays linear (< 1.0s CI-safe) while redacting real blocks
    evil_pem = "-----BEGIN PRIVATE KEY-----\n" * 4000 + "tail-without-end"
    t0 = time.perf_counter()
    redacted_evil = redact_secrets(evil_pem)
    viol_evil = detect_provenance_violations(evil_pem)
    assert time.perf_counter() - t0 < 1.0
    assert "BEGIN PRIVATE KEY" not in redacted_evil
    assert "raw_secret_detected" in viol_evil

    real_pem = (
        "before\n-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAsecretKeyMaterial\n"
        "-----END RSA PRIVATE KEY-----\nafter"
    )
    redacted_real = redact_secrets(real_pem)
    assert "secretKeyMaterial" not in redacted_real
    assert redacted_real == "before\n[REDACTED]\nafter"

    # 2. Multi-line user/assistant prompt-dump ReDoS stays linear (< 1.0s CI-safe)
    evil_turns = "user: hello\n" * 4000 + "no-assistant-here"
    t1 = time.perf_counter()
    assert detect_provenance_violations(evil_turns) == []
    assert time.perf_counter() - t1 < 1.0

    assert "raw_prompt_dump_detected" in detect_provenance_violations(
        "user: summarize\nassistant: sure"
    )
    assert detect_provenance_violations("assistant: hi\nuser: bye") == []

    # 3. Extended headers + URL-encoded env secrets
    monkeypatch.setenv("ZOTERO_API_KEY", "zot/secret+key=998877")
    sample = (
        "Zotero-API-Key: zotLiveKey12345\n"
        "Proxy-Authorization: Bearer proxySecretToken1234\n"
        "Cookie: sid=abc123; csrf=xyz\n"
        "Set-Cookie: sessionid=supersecretcookie; HttpOnly\n"
        "X-Auth-Token: authTok99887766\n"
        "X-Access-Token: accessTok554433\n"
        "Private-Token: glpat-privTok12345\n"
        "Authorization: Digest digestSecretValue99\n"
        "encoded=zot%2Fsecret%2Bkey%3D998877\n"
    )
    cleaned = redact_secrets(sample)
    for leaked in (
        "zotLiveKey12345",
        "proxySecretToken1234",
        "abc123",
        "supersecretcookie",
        "authTok99887766",
        "accessTok554433",
        "glpat-privTok12345",
        "digestSecretValue99",
        "zot%2Fsecret%2Bkey%3D998877",
    ):
        assert leaked not in cleaned, f"Secret leaked after redaction: {leaked}"
    assert redact_secrets(cleaned) == cleaned  # idempotent

    # 4. Obfuscated IPv4-mapped IPv6 SSRF literals blocked
    assert is_forbidden_host_literal("::ffff:0177.0.0.1") is True
    assert is_forbidden_host_literal("::ffff:0x7f000001") is True


# ---------------------------------------------------------------------------
# R23-004: OOXML ZIP hardening, figstyle confinement & CWE-1236, pdf_render guard
# ---------------------------------------------------------------------------


def _patch_zip_compress_size_zero(zip_path: Path) -> None:
    """Zero out compressed_size field in central directory header to simulate deceptive bomb."""
    raw = bytearray(zip_path.read_bytes())
    cd_sig = b"PK\x01\x02"
    idx = raw.find(cd_sig)
    assert idx != -1
    # In ZIP central directory header, compressed size is uint32 at offset +20
    struct.pack_into("<I", raw, idx + 20, 0)
    zip_path.write_bytes(bytes(raw))


def test_r23_004_ooxml_zip_hardening_and_pdf_render_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Backslash traversal inside ZIP rejected on Linux/macOS
    bs_zip = tmp_path / "bs.docx"
    with zipfile.ZipFile(bs_zip, "w") as zf:
        zf.writestr("..\\evil.xml", b"<root/>")
    with pytest.raises(ValueError, match="unsafe member path"):
        validate_ooxml_zip(bs_zip)

    # 2. Absolute & Windows-drive paths inside ZIP rejected
    for bad_member in ("/etc/passwd", "\\Windows\\win.ini", "C:/evil.xml"):
        abs_zip = tmp_path / "abs.docx"
        with zipfile.ZipFile(abs_zip, "w") as zf:
            zf.writestr(bad_member, b"<root/>")
        with pytest.raises(ValueError, match="unsafe member path"):
            validate_ooxml_zip(abs_zip)

    # 3. UTF-16LE BOM <!DOCTYPE inside non-.xml member caught
    utf16_zip = tmp_path / "utf16_nonxml.docx"
    payload = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><r/>'.encode("utf-16")
    with zipfile.ZipFile(utf16_zip, "w") as zf:
        zf.writestr("word/custom_payload.bin", payload)
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        validate_ooxml_zip(utf16_zip)

    # 4. Deceptive 0-compressed-size member with >= 4096 bytes rejected
    zero_zip = tmp_path / "zero_comp.docx"
    with zipfile.ZipFile(zero_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("word/data.bin", b"A" * 8192)
    _patch_zip_compress_size_zero(zero_zip)
    with pytest.raises(ValueError, match="zero compressed size"):
        validate_ooxml_zip(zero_zip)

    # 5. pdf_render functions reject XXE DOCX BEFORE ever calling subprocess.run
    xxe_docx = tmp_path / "xxe.docx"
    with zipfile.ZipFile(xxe_docx, "w") as zf:
        zf.writestr("word/document.xml", b"<?xml version='1.0'?><!DOCTYPE a><r/>")

    called = {"n": 0}

    def _forbid_run(*_args: Any, **_kwargs: Any) -> Any:
        called["n"] += 1
        raise AssertionError("subprocess.run must never be invoked on invalid OOXML!")

    monkeypatch.setattr("research_intel.export.pdf_render.subprocess.run", _forbid_run)
    monkeypatch.setattr("research_intel.export.pdf_render.find_powershell", lambda: "powershell")
    monkeypatch.setattr("research_intel.export.pdf_render.find_soffice", lambda: "soffice")

    with pytest.raises(ValueError, match="DTD/ENTITY"):
        render_docx_to_pdf(xxe_docx, tmp_path / "out.pdf")
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        convert_with_word(xxe_docx, tmp_path / "out.pdf")
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        convert_with_soffice(xxe_docx, tmp_path / "out.pdf", "soffice")
    assert called["n"] == 0

    # Verify valid DOCX works cleanly with convert_with_word TemporaryDirectory (zero leftover dirs)
    good_docx = tmp_path / "good.docx"
    Document().save(str(good_docx))
    out_pdf = tmp_path / "good.pdf"

    class _OkProc:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def _fake_word(cmd: list[str], **_kw: Any) -> _OkProc:
        tmp_out = Path(cmd[cmd.index("-Pdf") + 1])
        assert tmp_out.parent != out_pdf.parent
        assert tmp_out.parent.name.startswith(".tmp-word-out-")
        tmp_out.write_bytes(b"%PDF-1.4\n%%EOF\n")
        return _OkProc()

    monkeypatch.setattr("research_intel.export.pdf_render.subprocess.run", _fake_word)
    res = convert_with_word(good_docx, out_pdf)
    assert res.engine == "word"
    assert out_pdf.is_file()
    assert not list(tmp_path.glob(".tmp-word-out-*"))


def test_r23_004_figstyle_confinement_and_csv_formula_neutralization(tmp_path: Path) -> None:
    out_dir = tmp_path / "figs"
    for bad_name in ("../../outside", "..\\outside", "sub/fig", "CON", "fig:ads", ""):
        fig, _ = plt.subplots()
        with pytest.raises(PathEscapeError):
            figstyle.save(
                fig,
                bad_name,
                [{"x": 1}],
                caption="Bad",
                script="test.py",
                synthetic=False,
                output_dir=out_dir,
            )
        plt.close(fig)

    # CWE-1236 formula neutralization (tabular rows + to_csv stub)
    fig, ax = plt.subplots()
    ax.plot([1, 2], [-0.45, 0.80])
    figstyle.save(
        fig,
        "safe_fig",
        [
            {"label": "=CMD|' /C calc'!A0", "delta": -0.45, "note": "+1+1"},
            {"label": "@SUM(A1:A2)", "delta": 0.80, "note": "\t=HYPERLINK(\"http://x\")"},
            {"label": "\u00a0-2+3", "delta": 0.12, "note": "clean"},
        ],
        caption="Formula safety test",
        script="test.py",
        synthetic=False,
        output_dir=out_dir,
    )
    csv_text = (out_dir / "safe_fig.csv").read_text(encoding="utf-8")
    assert "'=CMD|' /C calc'!A0" in csv_text
    assert "'+1+1" in csv_text
    assert "'@SUM(A1:A2)" in csv_text
    assert "'\t=HYPERLINK" in csv_text
    assert "'\u00a0-2+3" in csv_text
    assert ",-0.45," in csv_text  # native float stays numeric

    class _FakeDf:
        def to_csv(self, buf: io.StringIO, index: bool = False) -> None:
            buf.write("col,val\n=1+1,ok\n")

    fig2, _ = plt.subplots()
    figstyle.save(
        fig2,
        "df_fig",
        _FakeDf(),
        caption="DF formula test",
        script="test.py",
        synthetic=False,
        output_dir=out_dir,
    )
    assert "'=1+1,ok" in (out_dir / "df_fig.csv").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# R23-007, R23-035, R23-052: core/text.py fixes & new helpers
# ---------------------------------------------------------------------------


def test_r23_007_norm_words_preserves_math_inequalities_and_strips_html() -> None:
    s1 = "We found p < 0.05 and effect size d > 0.80 in treatment group."
    s2 = "We found p < 0.99 and effect size d > 0.80 in treatment group."
    assert norm_words(s1) == "we found p 0 05 and effect size d 0 80 in treatment group"
    assert text_similarity(s1, s2) < 1.0
    assert norm_words("<b>Bold</b> and <a href='https://example.org'>Link</a>!") == "bold and link"

    # Possessive HTML regex has zero ReDoS on unclosed tag flood
    t0 = time.perf_counter()
    _ = norm_words("<div" + " " * 10_000 + "tail")
    assert time.perf_counter() - t0 < 1.0


def test_r23_035_fold_tr_doi_and_citations() -> None:
    # Ioannidis / English mixed-case I vs Turkish I/İ + non-TR Latin letters
    assert fold_tr("Ioannidis", ascii_fold=False) == "ioannidis"
    assert fold_tr("Introduction", ascii_fold=False) == "introduction"
    assert fold_tr("I", ascii_fold=False) == "ı"
    assert fold_tr("IŞIK", ascii_fold=False) == "ışık"
    assert fold_tr("İstanbul'un Işığı", ascii_fold=False) == "istanbul'un ışığı"
    assert fold_tr("Irmak", ascii_fold=False) == "ırmak"
    assert fold_tr("Impact", ascii_fold=False, locale="en") == "impact"
    assert norm_words("Sørensen Łukasz Straßen Æther Œuvre") == (
        "sorensen lukasz strassen aether oeuvre"
    )

    # DOI normalization: balanced parens, %2F, www.doi.org, urn:doi:, ?utm_
    assert normalize_doi("10.1000/abc(2020).") == "10.1000/abc(2020)"
    assert normalize_doi("10.1000/abc(2020))") == "10.1000/abc(2020)"
    assert (
        normalize_doi("https://www.doi.org/10.1000%2Fxyz(2021)?utm_source=x#sec")
        == "10.1000/xyz(2021)"
    )
    assert normalize_doi("urn:doi:10.1000/Test.2024;") == "10.1000/test.2024"
    assert normalize_doi("10.1000/abc?utm_medium=social") == "10.1000/abc"

    # Turkish "ve diğ." / "ve ark." and nobiliary particles without Turkish "da/de" clitic FP
    cites = extract_citations(
        "Yılmaz ve diğ. (2021), Demir ve ark. (2022), (Öztürk ve diğ., 2023), "
        "van der Waals (2020), (van der Waals, 2019), De Vries (2021), (de Vries, 2018). "
        "Bu konuda da Kaya (2024) bulgusu önemlidir."
    )
    assert ("yılmaz", "2021") in cites
    assert ("demir", "2022") in cites
    assert ("öztürk", "2023") in cites
    assert ("van der waals", "2020") in cites
    assert ("van der waals", "2019") in cites
    assert ("de vries", "2021") in cites
    assert ("de vries", "2018") in cites
    assert ("kaya", "2024") in cites
    assert ("da kaya", "2024") not in cites


def test_r23_052_stem_tr_en_fences_and_generated_reports(tmp_path: Path) -> None:
    # Bilingual stemmer parity on TR Unicode, TR ASCII, lenition, and EN Porter-lite
    equal_pairs = [
        ("sağlığı", "sağlık"),
        ("sagligi", "saglik"),
        ("çalışmalarında", "çalışmada"),
        ("calismalarinda", "calismada"),
        ("çocuğun", "çocukların"),
        ("cocugun", "cocuklarin"),
        ("kitabı", "kitap"),
        ("kitabi", "kitap"),
        ("öğrenmenin", "öğrenme"),
        ("ogrenmenin", "ogrenme"),
        ("alışkanlığı", "alışkanlıkları"),
        ("aliskanligi", "aliskanliklari"),
        ("study", "studies"),
        ("studied", "studying"),
        ("evaluating", "evaluated"),
        ("evaluate", "evaluation"),
        ("algorithm", "algorithmic"),
        ("umudu", "umut"),
    ]
    for left, right in equal_pairs:
        assert stem_tr_en(left) == stem_tr_en(right), (left, right)

    # Short tokens (< 4 chars) and numeric/alphanumeric tokens are never over-stemmed
    assert stem_tr_en("dna") == "dna"
    assert stem_tr_en("ve") == "ve"
    assert stem_tr_en("2209a") == "2209a"
    assert stem_tr_en("p53") == "p53"

    # CommonMark strip_fenced_blocks preserves line numbers & ignores single-line ```x```
    md = (
        "Line 1 ```inline``` text\n"
        "```python\n"
        "secret_code = 1\n"
        "```\n"
        "Line 5 visible\n"
        "~~~~\n"
        "~~~\n"
        "still fenced\n"
        "~~~~\n"
        "Line 10 visible\n"
    )
    stripped = strip_fenced_blocks(md, preserve_newlines=True)
    assert len(stripped.splitlines()) == len(md.splitlines())
    assert "Line 1 ```inline``` text" in stripped
    assert "secret_code" not in stripped
    assert "still fenced" not in stripped
    assert stripped.splitlines()[4] == "Line 5 visible"
    assert stripped.splitlines()[9] == "Line 10 visible"
    compact = strip_fenced_blocks(md, preserve_newlines=False)
    assert compact.splitlines() == [
        "Line 1 ```inline``` text",
        "Line 5 visible",
        "Line 10 visible",
    ]

    # is_generated_report allowlist + marker toggle
    assert is_generated_report(tmp_path / "ai-disclosure.md") is True
    assert is_generated_report("outputs/living-watch.md", allow_marker=False) is True
    marked = tmp_path / "custom.md"
    marked.write_text(f"{GENERATED_REPORT_MARKER}\n# Auto\n", encoding="utf-8")
    assert is_generated_report(marked) is True
    assert is_generated_report(marked, allow_marker=False) is False
    assert is_generated_report(tmp_path / "draft.md", "Normal manuscript") is False


# ---------------------------------------------------------------------------
# R23-025, R23-028, R23-051: fsync, re-entrant lock, append_jsonl_locked,
# covariant emit_result, and unified core/errors.py
# ---------------------------------------------------------------------------


def test_r23_025_fsync_reentrant_lock_and_append_jsonl_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)
    target = tmp_path / "durable.txt"
    write_text_utf8(target, "hello\r\nworld\n")
    assert target.read_text(encoding="utf-8") == "hello\nworld\n"
    assert len(fsync_calls) >= 1
    assert sha256_text("hello") == sha256_text("hello")

    # Same-thread re-entrant workspace_file_lock must not deadlock
    lock_file = tmp_path / "catalog.json"
    with workspace_file_lock(lock_file, timeout_sec=1.0):
        with workspace_file_lock(lock_file, timeout_sec=1.0):
            append_jsonl_locked(tmp_path / "nested.jsonl", {"ok": True}, lock_path=lock_file)
    assert len(read_jsonl(tmp_path / "nested.jsonl")) == 1

    # Concurrent multi-threaded append_jsonl_locked produces zero torn or lost JSONL lines
    jl = tmp_path / "concurrent.jsonl"
    errs: list[Exception] = []

    def _worker(tid: int) -> None:
        try:
            for seq in range(20):
                append_jsonl_locked(jl, {"tid": tid, "seq": seq, "pad": "x" * 200})
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errs == []
    rows = read_jsonl(jl)
    assert len(rows) == 80


def test_r23_028_and_r23_051_covariant_emit_result_and_unified_errors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Covariant Sequence / Mapping inputs accepted cleanly by emit_result
    code = emit_result(
        "ri test",
        True,
        ExitCode.OK,
        data=types.MappingProxyType({"n": 1}),
        warnings=(CliMessage(code="W1", message="warn"),),
        errors=(),
        capability_gates=types.MappingProxyType({"CG1_WORKSPACE_VALID": "passed"}),
        telemetry=types.MappingProxyType({"duration_ms": 1.5}),
        as_json=True,
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"] == {"n": 1}
    assert payload["warnings"][0]["code"] == "W1"

    # Unified error hierarchy exit codes, stdlib inheritance, and secret redaction
    e_block = IntegrityBlockedError(
        "Blocked with Authorization: Bearer secretToken12345678",
        source_id="src-01",
        remediation="Check https://user:topsecret@api.example.org/x",
        details={"nested": [{"header": "X-Auth-Token: leak987654"}]},
    )
    assert isinstance(e_block, ResearchIntelError)
    assert e_block.exit_code == ExitCode.GATE_BLOCKED
    msg = e_block.to_cli_message()
    assert "secretToken12345678" not in msg.message
    assert "topsecret" not in (msg.remediation or "")
    assert "leak987654" not in json.dumps(msg.details)

    e_usage = UsageOrSchemaError("bad input")
    assert isinstance(e_usage, ValueError)
    assert e_usage.exit_code == ExitCode.USAGE_ERROR

    e_net = TransientNetworkError("HTTP 429")
    assert e_net.exit_code == ExitCode.TRANSIENT_ERROR

    e_dep = OptionalDependencyError("missing extra", package="docling", extra="pdf-deep")
    assert isinstance(e_dep, ImportError)
    assert e_dep.exit_code == ExitCode.USAGE_ERROR
    dep_msg = e_dep.to_cli_message()
    assert dep_msg.details["package"] == "docling"
    assert "pdf-deep" in (dep_msg.remediation or "")
