"""Wave-1 regression tests for v2.4 concurrency, Windows I/O retry, SSRF pinning, and DoS bounds.

100% deterministic and offline: covers every fix in `w1-concur-ssrf` without live network calls.
"""

from __future__ import annotations

import ast
import errno
import gc
import hashlib
import json
import os
import socket
import subprocess
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from pypdf import PdfWriter

from research_intel.cli import cmd_cache
from research_intel.core import io_utils
from research_intel.core.http_transport import (
    PinnedPublicBackend,
    PinnedPublicTransport,
    SsrfBlockedError,
    build_pinned_httpx_client,
    is_loopback_url,
)
from research_intel.core.io_utils import (
    _is_retryable_io_error,
    _is_retryable_replace_error,
    append_jsonl,
    append_jsonl_locked,
    atomic_replace,
    read_jsonl,
    read_text_utf8,
    retry_win_io,
    sha256_file,
    workspace_file_lock,
    write_bytes_atomic,
    write_text_utf8,
)
from research_intel.core.workspace import Workspace
from research_intel.discovery import http_client as http_client_mod
from research_intel.discovery.http_client import AcademicHttpClient
from research_intel.discovery.semantic_scholar import (
    S2_PAPER_BATCH_URL,
    S2Pacer,
    _execute_s2_request,
    _make_pooled_s2_client,
)
from research_intel.export.pdf_check import check_pdf
from research_intel.ingest import jats
from research_intel.ingest.docling_adapter import convert_docling_dict, parse_pdf_docling
from research_intel.ingest.grobid_adapter import parse_pdf_grobid
from research_intel.ingest.jats import MAX_JATS_BYTES, parse_jats_bytes, parse_jats_file
from research_intel.interop.zotero import (
    ZoteroSecurityError,
    pull_from_zotero,
    push_to_zotero,
)
from research_intel.mcp.mcp_server import _MAX_POOLED_HTTP_CLIENTS, ResearchIntelMcpServer
from research_intel.packs.url_watch import RedirectBlockedError, fetch_allowlisted, watch_sources
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.common import EvidenceTier, ExitCode, VerificationStatus
from research_intel.verify import service as verify_service
from research_intel.verify.reconcile import ReconciliationResult
from research_intel.verify.service import verify_catalog

REPO_ROOT = Path(__file__).resolve().parent.parent


class _WinErr(PermissionError):
    """Cross-platform simulated Windows OSError carrying an explicit ``winerror`` code."""

    def __init__(self, msg: str, winerror: int) -> None:
        super().__init__(errno.EACCES, msg)
        self.winerror = winerror


def _fake_addrinfo(ips: list[str], port: int) -> list[Any]:
    out: list[Any] = []
    for ip in ips:
        fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sa = (ip, port, 0, 0) if fam == socket.AF_INET6 else (ip, port)
        out.append((fam, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sa))
    return out


def _make_blank_multipage_pdf(path: Path, n_pages: int) -> Path:
    writer = PdfWriter()
    for _ in range(n_pages):
        writer.add_blank_page(width=595.3, height=841.9)
    with path.open("wb") as fh:
        writer.write(fh)
    return path


def _make_source(
    source_id: str,
    citekey: str,
    *,
    doi: str | None = None,
    tier: EvidenceTier = EvidenceTier.UNVERIFIED_BLOCKED,
    status: VerificationStatus = VerificationStatus.UNVERIFIED,
    lifecycle: str = "candidate",
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=f"Deterministic Study {source_id}",
            author=[CslAuthor(family="Yilmaz", given="A.")],
            issued=CslIssued(date_parts=[[2025]]),
            DOI=doi,
            abstract="Structured empirical abstract for verification merge testing.",
        ),
        identifiers=SourceIdentifiers(doi=doi),
        evidence_tier=tier,
        lifecycle_status=lifecycle,  # type: ignore[arg-type]
        verification=SourceVerification(status=status),
        files=SourceFiles(),
    )


# ---------------------------------------------------------------------------
# 1. Centralized Windows WinError 5/32 I/O Retry & Lock Hardening (core/io_utils.py)
# ---------------------------------------------------------------------------


def test_win_io_retry_classification_and_all_read_write_hash_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Alias parity and classification bounds
    assert _is_retryable_replace_error is _is_retryable_io_error
    assert _is_retryable_io_error(_WinErr("Access denied", 5)) is True
    assert _is_retryable_io_error(_WinErr("Sharing violation", 32)) is True
    assert _is_retryable_io_error(FileNotFoundError(errno.ENOENT, "Missing")) is False
    fnf_weird = FileNotFoundError(errno.ENOENT, "Missing")
    fnf_weird.winerror = 5  # type: ignore[attr-defined]
    assert _is_retryable_io_error(fnf_weird) is False
    assert _is_retryable_io_error(OSError(errno.EBADF, "Bad fd")) is False

    # Fast zero-sleep retries for test speed
    monkeypatch.setattr(io_utils.time, "sleep", lambda _s: None)

    # 1a. read_text_utf8 retries transient WinError 32
    txt_file = tmp_path / "sample.txt"
    txt_file.write_text("merhaba\r\ndünya", encoding="utf-8")
    read_calls = {"n": 0}
    real_read_text = Path.read_text

    def _flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == txt_file:
            read_calls["n"] += 1
            if read_calls["n"] <= 2:
                raise _WinErr("Sharing violation", 32)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _flaky_read_text)
    assert read_text_utf8(txt_file) == "merhaba\ndünya"
    assert read_calls["n"] == 3

    # 1b. read_jsonl inherits retry via read_text_utf8 and never retries malformed JSON
    jsonl_file = tmp_path / "items.jsonl"
    jsonl_file.write_text('{"id": 1}\n{"id": 2}\n', encoding="utf-8")
    jl_calls = {"n": 0}

    def _flaky_jsonl_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == jsonl_file:
            jl_calls["n"] += 1
            if jl_calls["n"] <= 2:
                raise _WinErr("Sharing violation", 32)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _flaky_jsonl_read)
    assert read_jsonl(jsonl_file) == [{"id": 1}, {"id": 2}]
    assert jl_calls["n"] == 3
    monkeypatch.setattr(Path, "read_text", real_read_text)

    bad_jsonl = tmp_path / "bad.jsonl"
    bad_jsonl.write_text("{broken json\n", encoding="utf-8")
    bad_attempts = {"n": 0}

    def _spy_bad_read() -> Any:
        bad_attempts["n"] += 1
        return read_jsonl(bad_jsonl)

    with pytest.raises(ValueError, match="Malformed JSONL"):
        retry_win_io(_spy_bad_read)
    assert bad_attempts["n"] == 1

    # 1c. sha256_file retries WinError 32 cleanly with fresh hasher
    bin_file = tmp_path / "blob.bin"
    payload = b"deterministic-hash-payload-2026"
    bin_file.write_bytes(payload)
    expected_sha = hashlib.sha256(payload).hexdigest()
    real_open = Path.open
    open_calls = {"n": 0}

    def _flaky_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if self == bin_file and "rb" in mode:
            open_calls["n"] += 1
            if open_calls["n"] <= 2:
                raise _WinErr("Locked for AV scan", 32)
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _flaky_open)
    assert sha256_file(bin_file) == expected_sha
    assert open_calls["n"] == 3

    # 1d. append_jsonl & append_jsonl_locked retry WinError 32 on open("a") without duplicating
    log_file = tmp_path / "events.jsonl"
    append_calls = {"n": 0}

    def _flaky_append_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if self == log_file and "a" in mode:
            append_calls["n"] += 1
            if append_calls["n"] in {1, 2, 4}:
                raise _WinErr("Sharing violation", 32)
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _flaky_append_open)
    append_jsonl(log_file, {"seq": 1})
    append_jsonl_locked(log_file, {"seq": 2})
    monkeypatch.setattr(Path, "open", real_open)
    assert read_jsonl(log_file) == [{"seq": 1}, {"seq": 2}]
    assert append_calls["n"] == 5

    # 1e. atomic_replace preserves signature & monkeypatch compatibility
    src_a = tmp_path / "a.tmp"
    dst_a = tmp_path / "a.out"
    src_a.write_text("ok", encoding="utf-8")
    rep_calls = {"n": 0}
    real_replace = os.replace

    def _flaky_replace(a: Any, b: Any) -> None:
        rep_calls["n"] += 1
        if rep_calls["n"] == 1:
            raise _WinErr("Locked", 32)
        real_replace(a, b)

    monkeypatch.setattr(os, "replace", _flaky_replace)
    atomic_replace(src_a, dst_a, max_attempts=4, base_delay_sec=0.0)
    assert rep_calls["n"] == 2 and dst_a.read_text(encoding="utf-8") == "ok"


def test_write_text_and_bytes_atomic_suppress_cleanup_unlink_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(io_utils.time, "sleep", lambda _s: None)

    def _boom_replace(_a: Any, _b: Any) -> None:
        raise RuntimeError("root-replace-failure")

    def _failing_unlink(self: Path, missing_ok: bool = False) -> None:
        raise _WinErr("AV holds tmp file", 32)

    monkeypatch.setattr(os, "replace", _boom_replace)
    monkeypatch.setattr(Path, "unlink", _failing_unlink)

    with pytest.raises(RuntimeError, match="root-replace-failure"):
        write_text_utf8(tmp_path / "masked.txt", "content")

    with pytest.raises(RuntimeError, match="root-replace-failure"):
        write_bytes_atomic(tmp_path / "masked.bin", b"bytes")


def test_workspace_file_lock_win32_retries_contention_but_fails_fast_on_ebadf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(io_utils.sys, "platform", "win32")
    monkeypatch.setattr(io_utils.time, "sleep", lambda _s: None)

    # 1. Contention (winerror=33) retries and succeeds
    calls = {"n": 0}
    fake_msvcrt = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0)

    def _flaky_locking(_fd: int, mode: int, _nbytes: int) -> None:
        if mode == fake_msvcrt.LK_NBLCK:
            calls["n"] += 1
            if calls["n"] <= 2:
                err = OSError(errno.EACCES, "Lock violation")
                err.winerror = 33  # type: ignore[attr-defined]
                raise err

    fake_msvcrt.locking = _flaky_locking
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)

    with workspace_file_lock(tmp_path / "data.json", timeout_sec=1.0):
        pass
    assert calls["n"] == 3

    # 2. Permanent EBADF fails immediately on attempt #1 (never waits for timeout)
    ebadf_calls = {"n": 0}

    def _ebadf_locking(_fd: int, mode: int, _nbytes: int) -> None:
        if mode == fake_msvcrt.LK_NBLCK:
            ebadf_calls["n"] += 1
            raise OSError(errno.EBADF, "Bad file descriptor")

    fake_msvcrt.locking = _ebadf_locking
    with pytest.raises(OSError) as exc_info:
        with workspace_file_lock(tmp_path / "broken.json", timeout_sec=5.0):
            pass
    assert exc_info.value.errno == errno.EBADF
    assert ebadf_calls["n"] == 1


# ---------------------------------------------------------------------------
# 2. Shared SSRF-Safe HTTP Transport, Zero-Cycle, Zero Cold-Start, 4-Module Classification
# ---------------------------------------------------------------------------


def test_http_transport_cold_startup_zero_cycle_and_reexport_parity() -> None:
    # 1. Importing research_intel.core MUST NOT pull httpx/httpcore/http_transport
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, research_intel.core; "
                "bad = [m for m in ('httpx', 'httpcore', 'research_intel.core.http_transport') "
                "if m in sys.modules]; "
                "assert not bad, f'Unexpected eager imports: {bad}'"
            ),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # 2. ingest/grobid_adapter.py MUST import from core.http_transport, NEVER discovery.*
    grobid_src = (REPO_ROOT / "src/research_intel/ingest/grobid_adapter.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(grobid_src)
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
    assert "research_intel.core.http_transport" in imported_modules
    assert not any(m.startswith("research_intel.discovery") for m in imported_modules)

    # 3. Re-export identity parity in discovery.http_client
    assert http_client_mod.PinnedPublicBackend is PinnedPublicBackend
    assert http_client_mod.PinnedPublicTransport is PinnedPublicTransport
    assert http_client_mod.SsrfBlockedError is SsrfBlockedError
    assert http_client_mod.build_pinned_httpx_client is build_pinned_httpx_client
    assert http_client_mod.is_loopback_url is is_loopback_url
    assert issubclass(SsrfBlockedError, ValueError)

    # 4. Zero assert statements in core/http_transport.py
    ht_src = (REPO_ROOT / "src/research_intel/core/http_transport.py").read_text(encoding="utf-8")
    ht_tree = ast.parse(ht_src)
    assert not any(isinstance(n, ast.Assert) for n in ast.walk(ht_tree))

    # 5. is_loopback_url strict boundary
    assert is_loopback_url("http://localhost:23119/api") is True
    assert is_loopback_url("http://127.0.0.1:8070") is True
    assert is_loopback_url("http://[::1]:8070") is True
    assert is_loopback_url("https://api.zotero.org/users/1") is False
    assert is_loopback_url("https://169.254.169.254/latest") is False
    assert is_loopback_url("http://127.1:8070") is False
    assert is_loopback_url("http://0x7f000001:8070") is False

    # 6. build_pinned_httpx_client sets trust_env=False and PinnedPublicTransport
    with build_pinned_httpx_client(allow_loopback=False) as cli:
        assert cli._trust_env is False
        assert isinstance(cli._transport, PinnedPublicTransport)


def test_ssrf_blocked_error_classification_across_all_four_modules(tmp_path: Path) -> None:
    def _imds_dns(_h: str, p: int, **_kw: Any) -> list[Any]:
        return _fake_addrinfo(["169.254.169.254"], p)

    def _loopback_dns(_h: str, p: int, **_kw: Any) -> list[Any]:
        return _fake_addrinfo(["127.0.0.1"], p)

    # --- Module 1: interop/zotero.py (pull & push) ---
    ws = Workspace.init_workspace(tmp_path / "ws-zot-ssrf", locale="en", title="Zotero SSRF")
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source(
                    "src-zot-01",
                    "Zot2025",
                    doi="10.1000/zot.1",
                    tier=EvidenceTier.L2_ABSTRACT_ONLY,
                    status=VerificationStatus.VERIFIED,
                    lifecycle="verified",
                )
            ]
        )
    )
    with build_pinned_httpx_client(allow_loopback=False, dns_resolver=_imds_dns) as pinned_imds:
        # Must raise ZoteroSecurityError (NEVER misclassified as ZOTERO_RESPONSE_TOO_LARGE!)
        with pytest.raises(ZoteroSecurityError, match="SSRF protection"):
            pull_from_zotero(
                ws,
                base_url="https://rebound.example.org/api/users/0/items",
                allow_non_loopback=True,
                client=pinned_imds,
            )
        with pytest.raises(ZoteroSecurityError, match="SSRF protection"):
            push_to_zotero(
                ws,
                base_url="https://rebound.example.org/api/users/0/items",
                allow_non_loopback=True,
                confirm_write=True,
                client=pinned_imds,
            )

    # Genuine oversized response STILL produces ZOTERO_RESPONSE_TOO_LARGE
    huge_payload = b"x" * 2048
    monkeypatch_zot = pytest.MonkeyPatch()
    try:
        from research_intel.interop import zotero as zotero_mod

        monkeypatch_zot.setattr(zotero_mod, "MAX_ZOTERO_RESPONSE_BYTES", 256)
        with httpx.Client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=huge_payload))
        ) as huge_client:
            res_big = pull_from_zotero(ws, client=huge_client)
            assert res_big.ok is False
            assert res_big.errors[0].code == "ZOTERO_RESPONSE_TOO_LARGE"
    finally:
        monkeypatch_zot.undo()

    # --- Module 2: ingest/grobid_adapter.py ---
    pdf_file = _make_blank_multipage_pdf(tmp_path / "grobid_sample.pdf", 1)
    dns_hits = {"n": 0}

    def _counting_loopback_dns(host: str, port: int, **_kw: Any) -> list[Any]:
        dns_hits["n"] += 1
        return _fake_addrinfo(["127.0.0.1"], port)

    # Remote allow_non_loopback=True MUST use allow_loopback=False -> blocks loopback rebind!
    with pytest.raises(SsrfBlockedError, match="SSRF protection"):
        parse_pdf_grobid(
            pdf_file,
            grobid_url="https://grobid-rebind.example.org",
            allow_non_loopback=True,
            dns_resolver=_counting_loopback_dns,
        )
    # Single DNS lookup inside PinnedPublicBackend (no double DNS TOCTOU!)
    assert dns_hits["n"] == 1

    # --- Module 3: packs/url_watch.py ---
    uw_dns_hits = {"n": 0}

    def _counting_imds_dns(host: str, port: int, **_kw: Any) -> list[Any]:
        uw_dns_hits["n"] += 1
        return _fake_addrinfo(["169.254.169.254"], port)

    with pytest.raises(RedirectBlockedError, match="SSRF protection"):
        fetch_allowlisted(
            "https://tubitak.gov.tr/call.pdf",
            allowed_domains=["tubitak.gov.tr"],
            dns_resolver=_counting_imds_dns,
        )
    assert uw_dns_hits["n"] == 1

    # watch_sources classifies pinned SsrfBlockedError as BLOCKED & writes cache atomically
    with build_pinned_httpx_client(allow_loopback=False, dns_resolver=_loopback_dns) as uw_bad:
        watch_bad = watch_sources(
            [{"id": "T01", "url": "https://tubitak.gov.tr/doc.pdf"}],
            allowed_domains=["tubitak.gov.tr"],
            client=uw_bad,
        )
    assert watch_bad["blocked_count"] == 1
    assert watch_bad["results"][0]["status"] == "BLOCKED"

    cache_out = tmp_path / "url_watch_cache"
    with httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"official-pdf-bytes"))
    ) as ok_client:
        watch_ok = watch_sources(
            [{"id": "T01", "url": "https://tubitak.gov.tr/cagri.pdf"}],
            allowed_domains=["tubitak.gov.tr"],
            cache_dir=cache_out,
            client=ok_client,
        )
    assert watch_ok["ok"] is True
    assert (cache_out / "cagri.pdf").read_bytes() == b"official-pdf-bytes"
    assert not list(cache_out.glob(".ri_tmp_*"))

    # --- Module 4: discovery/semantic_scholar.py ---
    with _make_pooled_s2_client() as s2_cli:
        assert s2_cli._trust_env is False
        assert isinstance(s2_cli._transport, PinnedPublicTransport)

    with build_pinned_httpx_client(allow_loopback=False, dns_resolver=_imds_dns) as s2_bad:
        s2_res = _execute_s2_request(
            method="POST",
            url=S2_PAPER_BATCH_URL,
            params={"fields": "title"},
            json_body={"ids": ["DOI:10.1000/test"]},
            api_key=None,
            http=None,
            httpx_client=s2_bad,
            pacer=S2Pacer(sleep_fn=lambda _: None),
            max_retries=3,
            emit_stderr_warnings=False,
        )
    assert s2_res.ok is False
    assert s2_res.transient_error is False
    assert "ssrf protection" in (s2_res.error_message or "").lower()

    # respx.mock compatibility verified on _make_pooled_s2_client
    with respx.mock(assert_all_mocked=True) as mock:
        mock.post(S2_PAPER_BATCH_URL).mock(return_value=httpx.Response(200, json=[]))
        s2_ok = _execute_s2_request(
            method="POST",
            url=S2_PAPER_BATCH_URL,
            params={"fields": "title"},
            json_body={"ids": ["DOI:10.1000/ok"]},
            api_key=None,
            http=None,
            httpx_client=None,
            pacer=S2Pacer(sleep_fn=lambda _: None),
            emit_stderr_warnings=False,
        )
    assert s2_ok.ok is True


def test_http_client_write_cache_amortizes_evict_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "http_cache"
    evict_calls = {"n": 0}
    with AcademicHttpClient(cache_dir=cache_dir, use_cache=True) as client:
        real_evict = client.evict_cache

        def _spy_evict(*, protect_name: str | None = None) -> dict[str, int]:
            evict_calls["n"] += 1
            return real_evict(protect_name=protect_name)

        monkeypatch.setattr(client, "evict_cache", _spy_evict)
        for i in range(15):
            client._write_cache(
                f"https://api.example.org/work/{i}",
                {"i": i},
                status_code=200,
                expect_json=True,
            )
        assert evict_calls["n"] == 0
        client._write_cache(
            "https://api.example.org/work/15",
            {"i": 15},
            status_code=200,
            expect_json=True,
        )
        assert evict_calls["n"] == 1


# ---------------------------------------------------------------------------
# 3. verify_catalog Lost-Update In-Lock Reload-Merge (verify/service.py)
# ---------------------------------------------------------------------------


def test_verify_catalog_reload_merge_preserves_concurrent_adds_deletes_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-verify-merge", locale="en", title="Merge Test")
    s1 = _make_source("src-keep-01", "Keep2025a", doi="10.1000/keep.1")
    s2 = _make_source("src-del-02", "Del2025b", doi="10.1000/del.2")
    s3 = _make_source("src-keep-03", "Keep2025c", doi="10.1000/keep.3")
    ws.save_catalog(SourceCatalog(sources=[s1, s2, s3]))

    mutated = {"done": False}

    def _fake_reconcile(
        client: Any,
        *,
        doi: str | None = None,
        **kwargs: Any,
    ) -> ReconciliationResult:
        # Simulate another concurrent process modifying sources/catalog.json mid-verification!
        if not mutated["done"]:
            mutated["done"] = True
            with ws.update_catalog() as live_cat:
                # Delete src-del-02
                live_cat.sources = [s for s in live_cat.sources if s.source_id != "src-del-02"]
                # Concurrently ingest PDF + add tag on src-keep-01
                for rec in live_cat.sources:
                    if rec.source_id == "src-keep-01":
                        rec.files.local_pdf_path = "sources/pdfs/keep1.pdf"
                        rec.files.pdf_sha256 = "a" * 64
                        rec.files.ingest_method = "manual_hitl_upload"
                        rec.tags.append("concurrent-tag")
                # Concurrently add a brand-new already-verified source
                live_cat.sources.append(
                    _make_source(
                        "src-added-04",
                        "Added2025d",
                        doi="10.1000/added.4",
                        tier=EvidenceTier.L2_ABSTRACT_ONLY,
                        status=VerificationStatus.VERIFIED,
                        lifecycle="verified",
                    )
                )
        return ReconciliationResult(
            status=VerificationStatus.VERIFIED,
            reconciliation_score=0.98,
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        )

    monkeypatch.setattr(verify_service, "reconcile_source", _fake_reconcile)

    with AcademicHttpClient(
        client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))),
        use_cache=False,
    ) as fake_http:
        res = verify_catalog(ws, http=fake_http, max_workers=1)

    assert res.ok is True
    assert res.exit_code == ExitCode.OK

    final_cat = ws.load_catalog()
    final_ids = [s.source_id for s in final_cat.sources]
    # Deterministic order preserved, concurrent add kept, concurrent delete NOT resurrected!
    assert final_ids == ["src-keep-01", "src-keep-03", "src-added-04"]

    keep1 = final_cat.get_by_id("src-keep-01")
    assert keep1 is not None
    assert keep1.verification.status == VerificationStatus.VERIFIED
    assert keep1.files.local_pdf_path == "sources/pdfs/keep1.pdf"
    assert keep1.files.pdf_sha256 == "a" * 64
    assert "concurrent-tag" in keep1.tags
    assert keep1.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN

    # Verify workflow.json counters and result reflect fresh_cat (3 sources, 1 L1, 2 L2)
    state = ws.load_state()
    assert res.total_sources == 3
    assert state.counters.total_sources == 3
    assert state.counters.l1_fulltext_sources == 1
    assert state.counters.l2_abstract_sources == 2
    assert state.counters.blocked_sources == 0


# ---------------------------------------------------------------------------
# 4. Ingest / PDF / JATS DoS Guardrails & ENTITY/DTD Pre-Check
# ---------------------------------------------------------------------------


def test_docling_pdf_check_and_jats_dos_and_entity_guardrails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    three_page_pdf = _make_blank_multipage_pdf(tmp_path / "three_pages.pdf", 3)
    empty_pdf = tmp_path / "empty.pdf"
    empty_pdf.write_bytes(b"")

    # 4a. docling_adapter: parse_pdf_docling & convert_docling_dict fail-closed bounds
    with pytest.raises(ValueError, match="empty"):
        parse_pdf_docling(empty_pdf)
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        parse_pdf_docling(three_page_pdf, max_bytes=32)
    with pytest.raises(ValueError, match="exceeding guardrail of 2"):
        parse_pdf_docling(three_page_pdf, max_pages=2)
    with pytest.raises(ValueError, match="exceeding guardrail of 2"):
        convert_docling_dict(
            {"pages": {"1": {}, "2": {}, "3": {}}, "texts": []},
            doc_sha256="b" * 64,
            max_pages=2,
        )

    # 4b. export/pdf_check: check_pdf fails closed on empty / max_bytes / max_pages before mkdir
    out_dir = tmp_path / "should_not_exist"
    with pytest.raises(ValueError, match="empty"):
        check_pdf(empty_pdf, outdir=out_dir)
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        check_pdf(three_page_pdf, max_bytes=32, outdir=out_dir)
    with pytest.raises(ValueError, match="exceeding guardrail of 2"):
        check_pdf(three_page_pdf, max_pages=2, outdir=out_dir)
    assert not out_dir.exists()

    # 4c. ingest/jats: MAX_JATS_BYTES (50 MiB), fail-closed <!ENTITY (UTF-8 & UTF-16), benign DTD
    assert MAX_JATS_BYTES == 50 * 1024 * 1024
    valid_jats = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<!DOCTYPE article PUBLIC "-//NLM//DTD JATS (Z39.96) Journal Archiving and '
        b'Interchange DTD v1.3 20210610//EN" "JATS-archivearticle1-3.dtd">'
        b"<article><front><article-meta><title-group>"
        b"<article-title>Valid PMC JATS Article</article-title>"
        b"</title-group></article-meta></front><body><sec><title>Methods</title>"
        b"<p>Reproducible clinical benchmark with N = 120 participants.</p></sec></body></article>"
    )
    doc_ok = parse_jats_bytes(valid_jats)
    assert doc_ok.title == "Valid PMC JATS Article"

    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        parse_jats_bytes(valid_jats, max_bytes=64)

    jats_file = tmp_path / "big.xml"
    jats_file.write_bytes(valid_jats)
    read_called = {"flag": False}
    real_read_bytes = Path.read_bytes

    def _spy_read_bytes(self: Path) -> bytes:
        if self == jats_file:
            read_called["flag"] = True
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _spy_read_bytes)
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        parse_jats_file(jats_file, max_bytes=64)
    assert read_called["flag"] is False
    monkeypatch.setattr(Path, "read_bytes", real_read_bytes)

    # <!ENTITY fails closed in both UTF-8 and UTF-16
    entity_utf8 = (
        b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        b"<article><body><p>&x;</p></body></article>"
    )
    with pytest.raises(ValueError, match="ENTITY"):
        parse_jats_bytes(entity_utf8)
    entity_utf16 = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<!DOCTYPE a [<!ENTITY x "boom">]><article/>'
    ).encode("utf-16")
    with pytest.raises(ValueError, match="ENTITY"):
        parse_jats_bytes(entity_utf16)

    # Explicit reject_dtd=True also rejects benign <!DOCTYPE
    with pytest.raises(ValueError, match="DTD or ENTITY"):
        parse_jats_bytes(valid_jats, reject_dtd=True)

    # Confirm jats.py exports MAX_JATS_BYTES cleanly
    assert jats.MAX_JATS_BYTES == 50 * 1024 * 1024


# ---------------------------------------------------------------------------
# 5. cli/cmd_cache.py Transient Lock Resilience & mcp/mcp_server.py Pool Eviction Race
# ---------------------------------------------------------------------------


def test_cmd_cache_transient_read_and_unlink_permission_resilience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(io_utils.time, "sleep", lambda _s: None)
    ws = Workspace.init_workspace(tmp_path / "ws-cache-race", locale="en", title="Cache Race")
    ws.cache_dir.mkdir(parents=True, exist_ok=True)

    old_ts = (datetime.now(UTC) - timedelta(days=14)).isoformat().replace("+00:00", "Z")
    key_hex = hashlib.sha256(b"https://api.example.org/item/1").hexdigest()
    cache_file = ws.cache_dir / f"{key_hex}.json"
    cache_file.write_text(
        json.dumps(
            {
                "url": "https://api.example.org/item/1",
                "fetched_utc": old_ts,
                "status_code": 200,
                "content_type": "json",
                "body": {"ok": True},
            }
        ),
        encoding="utf-8",
    )

    # 1. Transient WinError 32 on read recovers via retry_win_io (NOT marked corrupt!)
    real_read_text = Path.read_text
    attempts = {"n": 0}

    def _transient_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == cache_file:
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise _WinErr("Sharing violation", 32)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _transient_read)
    st_ok = cmd_cache.inspect_cache_status(ws)
    assert attempts["n"] == 3
    assert st_ok["valid_entries"] == 1
    assert st_ok["corrupt_entries"] == 0

    # 2. Persistent WinError 32 skips without marking live cache file corrupt!
    def _always_locked_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == cache_file:
            raise _WinErr("Persistent AV lock", 32)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _always_locked_read)
    st_locked = cmd_cache.inspect_cache_status(ws)
    assert st_locked["corrupt_entries"] == 0
    monkeypatch.setattr(Path, "read_text", real_read_text)

    # 3. PermissionError on unlink during prune skips gracefully without crashing
    real_unlink = Path.unlink

    def _locked_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == cache_file:
            raise _WinErr("Cannot unlink open file", 32)
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _locked_unlink)
    pruned = cmd_cache.prune_cache(ws, older_than_days=7.0, dry_run=False)
    assert pruned["pruned_count"] == 0
    assert pruned["locked_skipped"] == 1
    assert cache_file.is_file()


def test_mcp_server_pool_eviction_defers_close_until_in_flight_ref_released(
    tmp_path: Path,
) -> None:
    root = tmp_path / "mcp_root"
    root.mkdir()
    with ResearchIntelMcpServer(root) as srv:
        first_ws = root / "ws_00"
        first_ws.mkdir()
        first_client = srv.get_http_client(first_ws)
        raw_first = first_client._client
        assert raw_first.is_closed is False

        # Fill pool beyond _MAX_POOLED_HTTP_CLIENTS to evict first_client
        for idx in range(1, _MAX_POOLED_HTTP_CLIENTS + 2):
            sub_ws = root / f"ws_{idx:02d}"
            sub_ws.mkdir()
            srv.get_http_client(sub_ws)

        # Evicted client MUST remain open while caller still holds an active reference!
        assert first_client not in srv._owned_http_clients.values()
        assert raw_first.is_closed is False

        # Dropping caller reference + GC MUST close underlying httpx.Client cleanly (no FD leak)
        del first_client
        gc.collect()
        assert raw_first.is_closed is True
