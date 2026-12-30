"""Wave 5.1 (W5A) offline tests: DNS-pinning TOCTOU defense, ETag/304 & negative-404 LRU HTTP
cache, OpenAlex 2026 TEI-XML & cost preview, OpenCitations Index v2 CC0 snowball fallback,
and Offline Hijacked Journal Guard.

ZERO live network calls: every test uses fake DNS resolvers, in-memory httpcore streams,
a local loopback test server, httpx.MockTransport, or respx.mock(assert_all_mocked=True).
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pytest
import respx

from research_intel.audit.screening import load_search_log
from research_intel.core.io_utils import read_text_utf8, write_text_utf8
from research_intel.core.security import resolve_and_validate_public_ips
from research_intel.core.workspace import Workspace
from research_intel.discovery import openalex, opencitations
from research_intel.discovery.http_client import (
    DEFAULT_LOOKUP_CACHE_TTL_SECONDS,
    DEFAULT_NEGATIVE_CACHE_TTL_SECONDS,
    AcademicHttpClient,
    PinnedPublicBackend,
    PinnedPublicTransport,
    canonical_cache_url,
)
from research_intel.discovery.orchestrator import snowball
from research_intel.ingest.grobid_adapter import parse_grobid_tei_bytes
from research_intel.ingest.pdf_light import anchor_quote
from research_intel.schemas import (
    CslAuthor,
    CslIssued,
    CslItem,
    EvidenceTier,
    ExitCode,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    VerificationStatus,
)
from research_intel.verify.hijacked_journals import (
    HijackedJournalIndex,
    default_hijacked_cache_path,
    load_hijacked_journal_index,
    normalize_journal_host,
)
from research_intel.verify.retraction import check_retraction
from research_intel.verify.service import verify_catalog, verify_source

SAMPLE_OPENALEX_TEI_XML = """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <teiHeader>
    <fileDesc>
      <titleStmt>
        <title type="main">OpenAlex Hosted GROBID Full-Text Synthesis Benchmark</title>
      </titleStmt>
      <sourceDesc>
        <biblStruct>
          <analytic>
            <author>
              <persName><forename>Ayse</forename><surname>Yilmaz</surname></persName>
            </author>
            <idno type="DOI">10.1000/oa-tei-2026</idno>
          </analytic>
          <monogr>
            <title>Journal of Open Scholarly Systems</title>
            <imprint><date when="2026-03-01">2026</date></imprint>
          </monogr>
        </biblStruct>
      </sourceDesc>
    </fileDesc>
    <profileDesc>
      <abstract>
        <p coords="1,72,120,460,40">Structured TEI-XML enables reproducible span anchoring.</p>
      </abstract>
    </profileDesc>
  </teiHeader>
  <text>
    <body>
      <div xml:id="sec-intro">
        <head n="1" coords="1,72,180,200,18">Introduction</head>
        <p coords="1,72,210,460,36">
          Hosted GROBID XML avoids local JVM overhead with Cohen kappa = 0.91 across 120 papers.
        </p>
      </div>
      <figure type="table" coords="2,72,100,450,120">
        <label>Table 1</label>
        <head>Extraction Fidelity</head>
        <table>
          <row role="label"><cell>Backend</cell><cell>F1</cell></row>
          <row><cell>OpenAlex TEI-XML</cell><cell>0.94</cell></row>
        </table>
      </figure>
    </body>
  </text>
</TEI>
"""


def _make_workspace(tmp_path: Path, name: str) -> Workspace:
    return Workspace.init_workspace(
        tmp_path / name,
        pack_id="literature-review",
        locale="en",
        title="Wave 5 Net Cache Connectors Test",
    )


def _fake_addrinfo(ips: list[str], port: int = 443) -> list[Any]:
    out: list[Any] = []
    for ip in ips:
        if ":" in ip:
            out.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0)))
        else:
            out.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)))
    return out


# ---------------------------------------------------------------------------
# 1. DNS-Rebinding TOCTOU Defense (G8 / R23-068)
# ---------------------------------------------------------------------------


def test_resolve_and_validate_public_ips_enforces_strict_public_checks() -> None:
    # Public IPv4 + IPv6 deduplicated in order
    ips = resolve_and_validate_public_ips(
        "api.example.org",
        443,
        dns_resolver=lambda _h, p, **_kw: _fake_addrinfo(
            ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"], p
        ),
    )
    assert ips == ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]

    # IPv4-mapped public IPv6 unwraps cleanly
    mapped_pub = resolve_and_validate_public_ips(
        "mapped.example.org",
        443,
        dns_resolver=lambda _h, p, **_kw: _fake_addrinfo(["::ffff:93.184.216.34"], p),
    )
    assert mapped_pub == ["93.184.216.34"]

    # Mixed public + ANY non-public IP MUST fail closed (reject entire host!)
    for bad_ip in (
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.5",
        "192.168.1.10",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:10.0.0.7",
    ):
        with pytest.raises(ValueError, match="non-public"):
            resolve_and_validate_public_ips(
                "mixed.example.org",
                443,
                dns_resolver=lambda _h, p, ip=bad_ip, **_kw: _fake_addrinfo(
                    ["93.184.216.34", ip], p
                ),
            )

    # Obfuscated IP literals and local hostnames blocked by default
    for bad_host in (
        "localhost",
        "sub.localhost",
        "service.internal",
        "printer.local",
        "127.0.0.1",
        "0x7f000001",
        "2130706433",
        "127.1",
        "::1",
    ):
        with pytest.raises(ValueError, match="SSRF protection"):
            resolve_and_validate_public_ips(bad_host, 443)

    # allow_loopback=True permits loopback ONLY (still blocks IMDS / RFC1918 / .internal)
    assert resolve_and_validate_public_ips("127.0.0.1", 8080, allow_loopback=True) == [
        "127.0.0.1"
    ]
    assert resolve_and_validate_public_ips(
        "loop.example.org",
        8080,
        allow_loopback=True,
        dns_resolver=lambda _h, p, **_kw: _fake_addrinfo(["127.0.0.1"], p),
    ) == ["127.0.0.1"]
    with pytest.raises(ValueError, match="non-public"):
        resolve_and_validate_public_ips(
            "imds.example.org",
            80,
            allow_loopback=True,
            dns_resolver=lambda _h, p, **_kw: _fake_addrinfo(["169.254.169.254"], p),
        )

    # Empty DNS result or gaierror raises ValueError
    with pytest.raises(ValueError, match="no addresses"):
        resolve_and_validate_public_ips(
            "empty.example.org", 443, dns_resolver=lambda _h, _p, **_kw: []
        )

    def _raise_gai(_h: str, _p: int, **_kw: Any) -> list[Any]:
        raise socket.gaierror("NXDOMAIN")

    with pytest.raises(ValueError, match="DNS resolution failed"):
        resolve_and_validate_public_ips("missing.example.org", 443, dns_resolver=_raise_gai)


def test_pinned_public_transport_defeats_dns_rebinding_and_preserves_sni_and_host() -> None:
    """Prove DNS is resolved ONCE inside connect_tcp, TCP connects to the pinned IP,
    TLS start_tls preserves original server_hostname (SNI), and HTTP Host header is intact.
    """
    dns_calls: list[tuple[str, int]] = []
    tcp_targets: list[tuple[str, int]] = []
    sni_hosts: list[str | None] = []
    sent_wire_chunks: list[bytes] = []

    def _rebinding_dns(host: str, port: int, **_kw: Any) -> list[Any]:
        dns_calls.append((host, port))
        # Attacker returns public IP on call #1, IMDS 169.254.169.254 on call #2!
        if len(dns_calls) == 1:
            return _fake_addrinfo(["93.184.216.34"], port)
        return _fake_addrinfo(["169.254.169.254"], port)

    class _FakeTlsStream(httpcore.NetworkStream):
        def __init__(self) -> None:
            self._response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 16\r\n"
                b"Connection: close\r\n\r\n"
                b'{"pinned": true}'
            )
            self._offset = 0

        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if self._offset >= len(self._response):
                return b""
            chunk = self._response[self._offset : self._offset + max_bytes]
            self._offset += len(chunk)
            return chunk

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            sent_wire_chunks.append(bytes(buffer))

        def close(self) -> None:
            return None

        def start_tls(
            self,
            ssl_context: ssl.SSLContext,
            server_hostname: str | None = None,
            timeout: float | None = None,
        ) -> httpcore.NetworkStream:
            sni_hosts.append(server_hostname)
            return self

        def get_extra_info(self, info: str) -> Any:
            return None

    class _SpyBackend(httpcore.SyncBackend):
        def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> httpcore.NetworkStream:
            tcp_targets.append((host, port))
            return _FakeTlsStream()

    backend = PinnedPublicBackend(dns_resolver=_rebinding_dns, inner_backend=_SpyBackend())
    transport = PinnedPublicTransport(network_backend=backend)
    with httpx.Client(transport=transport, follow_redirects=False) as raw_client:
        with AcademicHttpClient(client=raw_client, use_cache=False) as client:
            res = client.get_json("https://api.example.org/v1/pinned")

    assert res.ok is True
    assert res.payload == {"pinned": True}
    # DNS resolved EXACTLY ONCE -> attacker's 2nd rebind answer (169.254.169.254) never used!
    assert dns_calls == [("api.example.org", 443)]
    # TCP socket connected directly to verified IP literal, NOT hostname!
    assert tcp_targets == [("93.184.216.34", 443)]
    # HTTPS TLS SNI received original hostname!
    assert sni_hosts == ["api.example.org"]
    # Wire HTTP/1.1 request preserved original Host header!
    wire_text = b"".join(sent_wire_chunks).decode("latin-1")
    assert "host: api.example.org\r\n" in wire_text.lower()

    # Now verify direct block when DNS resolves to private IP inside connect_tcp
    tcp_targets_blocked: list[tuple[str, int]] = []

    class _NeverConnectBackend(httpcore.SyncBackend):
        def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> httpcore.NetworkStream:
            tcp_targets_blocked.append((host, port))
            raise AssertionError("TCP connect MUST NOT run on blocked private IP!")

    bad_backend = PinnedPublicBackend(
        dns_resolver=lambda _h, p, **_kw: _fake_addrinfo(["169.254.169.254"], p),
        inner_backend=_NeverConnectBackend(),
    )
    bad_transport = PinnedPublicTransport(network_backend=bad_backend)
    with httpx.Client(transport=bad_transport, follow_redirects=False) as raw_bad:
        with AcademicHttpClient(
            client=raw_bad, use_cache=False, emit_stderr_warnings=False
        ) as bad_client:
            bad_res = bad_client.get_json("https://rebound.example.org/secret")
    assert bad_res.ok is False
    assert bad_res.transient_error is False
    assert "non-public" in (bad_res.error_message or "").lower()
    assert tcp_targets_blocked == []


def test_pinned_public_transport_live_loopback_server_and_default_client_compat() -> None:
    """Test real socket connection through PinnedPublicTransport with Host header preservation."""
    received_hosts: list[str] = []

    class _EchoHostHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received_hosts.append(self.headers.get("Host", ""))
            body = b'{"status":"pinned_ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), _EchoHostHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        dns_calls = 0

        def _loopback_dns(_h: str, p: int, **_kw: Any) -> list[Any]:
            nonlocal dns_calls
            dns_calls += 1
            return _fake_addrinfo(["127.0.0.1"], p)

        # Default allow_loopback=False MUST block before hitting the local server!
        with AcademicHttpClient(
            use_cache=False,
            emit_stderr_warnings=False,
            dns_resolver=_loopback_dns,
        ) as strict_client:
            assert isinstance(strict_client._client._transport, PinnedPublicTransport)
            blocked = strict_client.get_json(f"http://pinned-demo.example.org:{port}/ping")
            assert blocked.ok is False
            assert blocked.transient_error is False
            assert "non-public" in (blocked.error_message or "").lower()
            assert received_hosts == []
            assert dns_calls == 1

        # Explicit allow_loopback=True connects directly to 127.0.0.1 preserving Host header!
        dns_calls = 0
        with AcademicHttpClient(
            use_cache=False,
            allow_loopback=True,
            dns_resolver=_loopback_dns,
        ) as local_client:
            ok_res = local_client.get_json(f"http://pinned-demo.example.org:{port}/ping")
            assert ok_res.ok is True
            assert ok_res.payload == {"status": "pinned_ok"}
            assert dns_calls == 1
            assert received_hosts == [f"pinned-demo.example.org:{port}"]
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 2. Conditional ETag/304 Refresh, 1h Negative 404 Cache & Bounded LRU Eviction
# ---------------------------------------------------------------------------


def test_http_cache_etag_304_conditional_refresh_and_compat_format(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    url = "https://api.crossref.org/works/10.1000/etag-refresh"

    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(url).mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={"title": "ETag Cached Paper", "rev": 1},
                    headers={
                        "ETag": '"cr-etag-v1"',
                        "Last-Modified": "Wed, 21 Oct 2026 07:28:00 GMT",
                    },
                ),
                httpx.Response(304, headers={"ETag": '"cr-etag-v1"'}),
            ]
        )
        with AcademicHttpClient(cache_dir=cache_dir, sleep_fn=lambda _: None) as client:
            # 1. Initial fetch caches payload + additive etag & last_modified
            r1 = client.get_json(url, cost_tier="lookup")
            assert r1.ok is True and r1.from_cache is False
            assert r1.payload == {"title": "ETag Cached Paper", "rev": 1}
            assert route.call_count == 1

            cache_files = list(cache_dir.glob("*.json"))
            assert len(cache_files) == 1
            stored = json.loads(read_text_utf8(cache_files[0]))
            assert stored["url"] == canonical_cache_url(url)
            assert "fetched_utc" in stored
            assert stored["body"] == {"title": "ETag Cached Paper", "rev": 1}
            assert stored["etag"] == '"cr-etag-v1"'
            assert stored["last_modified"] == "Wed, 21 Oct 2026 07:28:00 GMT"

            # 2. Expire fetched_utc past TTL -> triggers conditional If-None-Match -> HTTP 304!
            stale_ts = (
                datetime.now(UTC) - timedelta(seconds=DEFAULT_LOOKUP_CACHE_TTL_SECONDS + 300)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            stored["fetched_utc"] = stale_ts
            write_text_utf8(cache_files[0], json.dumps(stored) + "\n")

            r2 = client.get_json(url, cost_tier="lookup")
            assert r2.ok is True
            assert r2.status_code == 200
            assert r2.from_cache is True
            assert r2.payload == {"title": "ETag Cached Paper", "rev": 1}
            assert r2.headers.get("x-cache-revalidated") == "304"
            assert route.call_count == 2
            sent_hdrs = route.calls[1].request.headers
            assert sent_hdrs.get("If-None-Match") == '"cr-etag-v1"'
            assert sent_hdrs.get("If-Modified-Since") == "Wed, 21 Oct 2026 07:28:00 GMT"

            # Verify fetched_utc was refreshed atomically on disk
            refreshed = json.loads(read_text_utf8(cache_files[0]))
            assert refreshed["fetched_utc"] != stale_ts

            # 3. Subsequent read hits fresh disk cache with ZERO extra HTTP requests!
            r3 = client.get_json(url, cost_tier="lookup")
            assert r3.ok is True and r3.from_cache is True
            assert r3.payload == {"title": "ETag Cached Paper", "rev": 1}
            assert route.call_count == 2


def test_http_cache_negative_404_410_ttl_and_recheck_bypass(tmp_path: Path) -> None:
    cache_dir = tmp_path / "neg-cache"
    url_404 = "https://api.crossref.org/works/10.9999/missing-doi"
    url_410 = "https://api.crossref.org/works/10.9999/gone-doi"

    with respx.mock(assert_all_mocked=True) as mock:
        route_404 = mock.get(url_404).mock(
            side_effect=[
                httpx.Response(404),
                httpx.Response(404),
                httpx.Response(200, json={"recovered": True}),
            ]
        )
        route_410 = mock.get(url_410).mock(return_value=httpx.Response(410))

        with AcademicHttpClient(
            cache_dir=cache_dir,
            cache_negative=True,
            sleep_fn=lambda _: None,
        ) as client:
            # 1st miss hits upstream and stores negative_status=404
            m1 = client.get_json(url_404)
            assert m1.not_found is True and m1.status_code == 404 and m1.from_cache is False
            assert route_404.call_count == 1

            neg_file = client._cache_file(url_404)
            assert neg_file is not None and neg_file.is_file()
            neg_data = json.loads(read_text_utf8(neg_file))
            assert neg_data["negative_status"] == 404
            assert neg_data["status_code"] == 404

            # 2nd lookup within 1h TTL serves cached negative 404 with ZERO upstream hits!
            m2 = client.get_json(url_404)
            assert m2.not_found is True and m2.status_code == 404 and m2.from_cache is True
            assert route_404.call_count == 1

            # use_cache=False (--recheck) bypasses negative cache cleanly!
            m3 = client.get_json(url_404, use_cache=False)
            assert m3.not_found is True and m3.from_cache is False
            assert route_404.call_count == 2

            # Expire 1h negative TTL -> re-queries upstream and upgrades to 200 OK!
            expired_ts = (
                datetime.now(UTC) - timedelta(seconds=DEFAULT_NEGATIVE_CACHE_TTL_SECONDS + 120)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            neg_data["fetched_utc"] = expired_ts
            write_text_utf8(neg_file, json.dumps(neg_data) + "\n")

            m4 = client.get_json(url_404)
            assert m4.ok is True and m4.from_cache is False
            assert m4.payload == {"recovered": True}
            assert route_404.call_count == 3

            # HTTP 410 Gone is also negative-cached
            g1 = client.get_json(url_410)
            g2 = client.get_json(url_410)
            assert g1.not_found is True and g1.status_code == 410 and not g1.from_cache
            assert g2.not_found is True and g2.status_code == 410 and g2.from_cache
            assert route_410.call_count == 1


def test_http_cache_bounded_lru_eviction_by_entries_and_bytes(tmp_path: Path) -> None:
    cache_dir = tmp_path / "lru-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Non-.json sibling files MUST NEVER be evicted!
    rw_csv = cache_dir / "retraction_watch.csv"
    rw_csv.write_text("Record ID,Title\n1,Test\n", encoding="utf-8")

    # 1. Eviction by max_cache_entries with LRU read touch
    with respx.mock(assert_all_mocked=True) as mock:
        for i in range(5):
            mock.get(f"https://api.example.org/item/{i}").mock(
                return_value=httpx.Response(200, json={"id": i})
            )
        with AcademicHttpClient(
            cache_dir=cache_dir,
            max_cache_entries=3,
            max_cache_bytes=10 * 1024 * 1024,
            sleep_fn=lambda _: None,
        ) as client:
            base_t = 1_700_000_000.0
            for i in range(3):
                r = client.get_json(f"https://api.example.org/item/{i}")
                assert r.ok
                fpath = client._cache_file(f"https://api.example.org/item/{i}")
                assert fpath is not None
                os.utime(fpath, (base_t + i * 10, base_t + i * 10))

            # Read item/0 so its LRU mtime is bumped to NOW (item/1 becomes oldest!)
            hit0 = client.get_json("https://api.example.org/item/0")
            assert hit0.ok and hit0.from_cache

            # Write item/3 and item/4 -> must evict item/1 and item/2, keeping item/0, 3, 4!
            assert client.get_json("https://api.example.org/item/3").ok
            assert client.get_json("https://api.example.org/item/4").ok

            remaining_json = list(cache_dir.glob("*.json"))
            assert len(remaining_json) == 3
            f0 = client._cache_file("https://api.example.org/item/0")
            f1 = client._cache_file("https://api.example.org/item/1")
            assert f0 is not None and f0.is_file()
            assert f1 is not None and not f1.is_file()
            assert rw_csv.is_file()

    # 2. Eviction by max_cache_bytes
    byte_dir = tmp_path / "byte-cache"
    with respx.mock(assert_all_mocked=True) as mock:
        for i in range(4):
            mock.get(f"https://api.example.org/blob/{i}").mock(
                return_value=httpx.Response(200, json={"blob": "x" * 700, "idx": i})
            )
        with AcademicHttpClient(
            cache_dir=byte_dir,
            max_cache_entries=100,
            max_cache_bytes=1800,
            sleep_fn=lambda _: None,
        ) as bclient:
            for i in range(4):
                assert bclient.get_json(f"https://api.example.org/blob/{i}").ok
            json_files = list(byte_dir.glob("*.json"))
            total_sz = sum(f.stat().st_size for f in json_files)
            assert len(json_files) <= 2
            assert total_sz <= 1800


# ---------------------------------------------------------------------------
# 3. OpenAlex 2026 Content TEI-XML & Cost Preview (R23-064)
# ---------------------------------------------------------------------------


def test_estimate_openalex_query_cost_offline_zero_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    # Must make ZERO network calls (asserted by empty respx mock)
    with respx.mock(assert_all_mocked=True):
        est_search = openalex.estimate_openalex_query_cost(
            "systematic review machine learning",
            per_page=25,
            max_pages=4,
            content_downloads=10,
        )
        assert est_search["cost_tier"] == "search"
        assert est_search["query_cost_usd"] == pytest.approx(0.004)
        assert est_search["content_cost_usd"] == pytest.approx(0.10)
        assert est_search["total_cost_usd"] == pytest.approx(0.104)
        assert est_search["max_results_estimate"] == 100
        assert est_search["within_free_daily_budget"] is True
        assert any("per_page=25" in w for w in est_search["warnings"])

        est_list = openalex.estimate_openalex_query_cost(
            "",
            per_page=100,
            max_pages=5,
            content_downloads=0,
            filter_only=True,
        )
        assert est_list["cost_tier"] == "list"
        assert est_list["query_cost_usd"] == pytest.approx(0.0005)
        assert est_list["total_cost_usd"] == pytest.approx(0.0005)
        assert est_list["warnings"] == []

        # Over 8 KB query + over $1/day budget warnings
        est_over = openalex.estimate_openalex_query_cost(
            "a" * 9000,
            per_page=100,
            max_pages=2,
            content_downloads=120,
        )
        assert est_over["within_free_daily_budget"] is False
        assert est_over["total_cost_usd"] == pytest.approx(1.202)
        assert any("8 KB" in w for w in est_over["warnings"])
        assert any("free daily budget" in w for w in est_over["warnings"])


def test_fetch_openalex_grobid_xml_and_dtd_xxe_hardening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_key = "oa-secret-tei-token-99887766"
    monkeypatch.setenv("OPENALEX_API_KEY", secret_key)

    # 1. Work advertising has_content.grobid_xml=False -> 0 HTTP calls!
    work_no_xml = {
        "id": "https://openalex.org/W2100000099",
        "title": "No Hosted XML Paper",
        "has_content": {"pdf": False, "grobid_xml": False},
    }
    with respx.mock(assert_all_mocked=True):
        with AcademicHttpClient(cache_dir=tmp_path / "c0", sleep_fn=lambda _: None) as client:
            doc_none, res_none = openalex.fetch_openalex_grobid_xml(work_no_xml, client=client)
            assert doc_none is None
            assert res_none.not_found is True

    # 2. Work dict with has_content.grobid_xml=True -> downloads TEI-XML with Bearer header
    work_with_xml = {
        "id": "https://openalex.org/W2100000001",
        "doi": "https://doi.org/10.1000/oa-tei-2026",
        "title": "OpenAlex Hosted GROBID Full-Text Synthesis Benchmark",
        "publication_year": 2026,
        "has_content": {"pdf": True, "grobid_xml": True},
        "primary_location": {
            "landing_page_url": "https://example.org/oa-tei-2026",
            "source": {"display_name": "Journal of Open Scholarly Systems", "type": "journal"},
        },
    }
    parsed_rec = openalex.parse_openalex_work(work_with_xml)
    assert parsed_rec is not None
    assert parsed_rec.has_grobid_xml is True
    assert parsed_rec.grobid_xml_url == "https://content.openalex.org/works/W2100000001.grobid-xml"
    assert parsed_rec.landing_page_url == "https://example.org/oa-tei-2026"

    with respx.mock(assert_all_mocked=True) as mock:
        tei_route = mock.get("https://content.openalex.org/works/W2100000001.grobid-xml").mock(
            return_value=httpx.Response(
                200,
                text=SAMPLE_OPENALEX_TEI_XML,
                headers={"Content-Type": "application/xml"},
            )
        )
        with AcademicHttpClient(cache_dir=tmp_path / "c1", sleep_fn=lambda _: None) as client:
            doc, res = openalex.fetch_openalex_grobid_xml(
                work_with_xml,
                client=client,
                source_id="src-oa-tei-01",
            )
            assert res.ok is True
            assert doc is not None
            assert doc.parser_backend == "grobid"
            assert doc.source_id == "src-oa-tei-01"
            assert doc.title == "OpenAlex Hosted GROBID Full-Text Synthesis Benchmark"
            assert doc.metadata["openalex_id"] == "W2100000001"
            assert doc.metadata["grobid_source"] == "openalex_content_api"
            assert len(doc.tables) == 1
            assert doc.tables[0].rows == [["OpenAlex TEI-XML", "0.94"]]
            span = anchor_quote(doc, "Cohen kappa = 0.91 across 120 papers")
            assert span.anchor_verified is True

            # Secret hygiene: Bearer header sent, NEVER in URL or disk cache!
            sent = tei_route.calls[0].request
            assert sent.headers.get("Authorization") == f"Bearer {secret_key}"
            assert secret_key not in str(sent.url)
            assert client.openalex_telemetry.cost_usd_est == pytest.approx(0.01)

            for cf in (tmp_path / "c1").glob("*.json"):
                assert secret_key not in read_text_utf8(cf)

    # 3. Work ID string resolves metadata then downloads TEI-XML
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.openalex.org/works/W2100000001").mock(
            return_value=httpx.Response(200, json=work_with_xml)
        )
        mock.get("https://content.openalex.org/works/W2100000001.grobid-xml").mock(
            return_value=httpx.Response(200, text=SAMPLE_OPENALEX_TEI_XML)
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            doc_id_res, xml_res = openalex.fetch_openalex_grobid_xml("W2100000001", client=client)
            assert xml_res.ok and doc_id_res is not None
            assert doc_id_res.metadata["openalex_id"] == "W2100000001"

    # 4. XML DTD / ENTITY (XXE & Billion Laughs) rejected fail-closed!
    malicious_tei = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE tei [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>\n'
        '<TEI xmlns="http://www.tei-c.org/ns/1.0"><text><body><p>&xxe;</p></body></text></TEI>'
    )
    with pytest.raises(ValueError, match="DTD or ENTITY"):
        parse_grobid_tei_bytes(malicious_tei)

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://content.openalex.org/works/W2100000001.grobid-xml").mock(
            return_value=httpx.Response(200, text=malicious_tei)
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            with pytest.raises(ValueError, match="DTD or ENTITY"):
                openalex.fetch_openalex_grobid_xml(work_with_xml, client=client)


# ---------------------------------------------------------------------------
# 4. OpenCitations Index v2 CC0 Snowball Fallback (R23-064)
# ---------------------------------------------------------------------------


def test_opencitations_v2_rest_client_and_snowball_fallback(tmp_path: Path) -> None:
    # 1. Identifier parsing unit test
    ids = opencitations.parse_opencitations_id_field(
        "omid:br/06101801781 doi:10.1000/citing-alpha openalex:W555 pmid:98765 pmcid:PMC12345"
    )
    assert ids["doi"] == "10.1000/citing-alpha"
    assert ids["openalex_id"] == "W555"
    assert ids["pmid"] == "98765"
    assert ids["pmcid"] == "PMC12345"

    # 2. Direct zero-key OpenCitations v2 REST calls (dedup + self-citation filter)
    seed_doi = "10.1177/001316446002000104"
    cit_payload = [
        {
            "oci": "0610-0618",
            "citing": "omid:br/1 doi:10.1000/citing-one openalex:W7001",
            "cited": f"omid:br/0 doi:{seed_doi}",
            "creation": "2024-06-15",
            "timespan": "P64Y",
            "journal_sc": "no",
            "author_sc": "no",
        },
        # Duplicate target DOI -> deduplicated
        {
            "oci": "0610-0618-dup",
            "citing": "omid:br/1 doi:10.1000/citing-one",
            "cited": f"omid:br/0 doi:{seed_doi}",
            "creation": "2024-06-15",
        },
        # Self-citation -> excluded
        {
            "oci": "0610-self",
            "citing": f"omid:br/0 doi:{seed_doi}",
            "cited": f"omid:br/0 doi:{seed_doi}",
            "creation": "1960-01-01",
        },
    ]
    ref_payload = [
        {
            "oci": "0618-0500",
            "citing": f"omid:br/0 doi:{seed_doi}",
            "cited": "omid:br/2 doi:10.1086/266577",
            "creation": "1960-04-01",
        },
    ]

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.opencitations.net/index/v2/citations/doi:{seed_doi}").mock(
            return_value=httpx.Response(200, json=cit_payload)
        )
        mock.get(f"https://api.opencitations.net/index/v2/references/doi:{seed_doi}").mock(
            return_value=httpx.Response(200, json=ref_payload)
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            cits, cit_res = opencitations.get_citations(client, seed_doi, limit=10)
            refs, ref_res = opencitations.get_references(client, seed_doi, limit=10)
            assert cit_res.ok and len(cits) == 1
            assert cits[0].doi == "10.1000/citing-one"
            assert cits[0].year == 2024
            assert cits[0].openalex_id == "W7001"
            assert ref_res.ok and len(refs) == 1
            assert refs[0].doi == "10.1086/266577"

    # 3. End-to-end snowball() automatic fallback when OpenAlex fails (500) & Crossref fails (503)
    ws = _make_workspace(tmp_path, "oc-snowball-ws")
    seed = SourceRecord(
        source_id="src-seed-oc",
        citekey="Cohen1960",
        csl=CslItem(
            id="Cohen1960",
            type="article-journal",
            title="A Coefficient of Agreement for Nominal Scales",
            author=[CslAuthor(family="Cohen", given="Jacob")],
            issued=CslIssued(date_parts=[[1960]]),
            DOI=seed_doi,
        ),
        identifiers=SourceIdentifiers(doi=seed_doi, openalex_id="W2100000001"),
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="verified",
        verification=SourceVerification(status=VerificationStatus.VERIFIED),
    )
    cat = ws.load_catalog()
    cat.upsert(seed)
    ws.save_catalog(cat)

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.openalex.org/works/W2100000001").mock(
            return_value=httpx.Response(500)
        )
        mock.get("https://api.openalex.org/works").mock(return_value=httpx.Response(500))
        mock.get(f"https://api.crossref.org/works/{seed_doi}").mock(
            return_value=httpx.Response(503)
        )
        mock.get(f"https://api.opencitations.net/index/v2/citations/doi:{seed_doi}").mock(
            return_value=httpx.Response(200, json=cit_payload)
        )
        mock.get(f"https://api.opencitations.net/index/v2/references/doi:{seed_doi}").mock(
            return_value=httpx.Response(200, json=ref_payload)
        )
        with AcademicHttpClient(
            cache_dir=ws.cache_dir,
            max_retries=1,
            sleep_fn=lambda _: None,
            emit_stderr_warnings=False,
        ) as client:
            snow = snowball(ws, "src-seed-oc", direction="both", limit=10, save=True, http=client)

    assert snow.cited_by_count == 1
    assert snow.references_count == 1
    assert len(snow.candidates) == 2
    assert snow.saved_count == 2
    assert snow.telemetry["opencitations_fallback_used"] is True
    assert snow.telemetry["opencitations_cited_by_count"] == 1
    assert snow.telemetry["opencitations_references_count"] == 1
    assert any(w.code == "OPENCITATIONS_FALLBACK_USED" for w in snow.warnings)
    # Catalog persistence validated under SCHEMA_VERSION 2.0.0
    reloaded = ws.load_catalog()
    assert reloaded.get_by_doi("10.1000/citing-one") is not None
    assert reloaded.get_by_doi("10.1086/266577") is not None
    # Search log includes opencitations provider
    logs = load_search_log(ws)
    assert logs and "opencitations" in logs[-1].providers

    # 4. Also triggers automatically when OpenAlex succeeds with 0 edges (empty results)
    ws2 = _make_workspace(tmp_path, "oc-empty-oa-ws")
    cat2 = ws2.load_catalog()
    cat2.upsert(seed.model_copy(deep=True))
    ws2.save_catalog(cat2)
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.openalex.org/works/W2100000001").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "https://openalex.org/W2100000001",
                    "doi": f"https://doi.org/{seed_doi}",
                    "title": "A Coefficient of Agreement for Nominal Scales",
                    "publication_year": 1960,
                    "referenced_works": [],
                },
            )
        )
        mock.get("https://api.openalex.org/works").mock(
            return_value=httpx.Response(200, json={"results": []})
        )
        mock.get(f"https://api.opencitations.net/index/v2/citations/doi:{seed_doi}").mock(
            return_value=httpx.Response(200, json=cit_payload)
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            snow_empty = snowball(
                ws2, "src-seed-oc", direction="cited_by", limit=10, save=False, http=client
            )
    assert snow_empty.cited_by_count == 1
    assert snow_empty.telemetry["opencitations_fallback_used"] is True


# ---------------------------------------------------------------------------
# 5. Offline Hijacked Journal Guard (R23-064)
# ---------------------------------------------------------------------------


def test_hijacked_journal_index_precision_zero_fp_and_csv_overlay(tmp_path: Path) -> None:
    idx = HijackedJournalIndex(include_builtin=True)
    assert idx.count >= 20

    # Known Retraction Watch Hijacked Journal Checker clone domains MUST match
    for bad_url, expected_domain in (
        ("https://wulfeniajournal.at/article/123.pdf", "wulfeniajournal.at"),
        ("https://www.jokulljournal.com/vol74/paper.pdf", "jokulljournal.com"),
        ("http://ojs.ilkogretim-online.org/index.php/io/article/view/99", "ilkogretim-online.org"),
        ("https://turkjphysiotherrehabil.org/pub/2021.pdf", "turkjphysiotherrehabil.org"),
        ("https://seyboldreport.net/articles/sample", "seyboldreport.net"),
        ("https://sylwan.ibles.org/2015/article.pdf", "sylwan.ibles.org"),
    ):
        hit = idx.check_url(bad_url)
        assert hit is not None, f"Expected match for {bad_url}"
        assert hit.entry.hijacked_domain == expected_domain

    # ZERO false positives on authentic publishers, indices, and TR platforms
    for legit_url in (
        "https://www.nature.com/articles/s41586-026-00001-x",
        "https://www.sciencedirect.com/science/article/pii/S0140673625000011",
        "https://link.springer.com/article/10.1007/s11192-025-05001-1",
        "https://ieeexplore.ieee.org/document/10123456",
        "https://dergipark.org.tr/tr/pub/ilkonline/issue/12345",
        "https://arxiv.org/abs/2501.01234",
        "https://dl.acm.org/doi/10.1145/1234567",
        "https://onlinelibrary.wiley.com/doi/10.1002/jrsm.1234",
        "https://www.tandfonline.com/doi/full/10.1080/12345678",
        "https://pubmed.ncbi.nlm.nih.gov/41639446/",
        "https://europepmc.org/article/MED/41639446",
        "https://zenodo.org/records/19520454",
        "https://doi.org/10.1177/001316446002000104",
        "https://search.trdizin.gov.tr/tr/yayin/detay/12345",
        "https://tez.yok.gov.tr/UlusalTezMerkezi/",
        "https://jokulljournal.is/archive/",  # Authentic Icelandic Jokull!
        "https://sylwan.lasy.gov.pl/apex/f?p=105:1",  # Authentic Polish Sylwan!
        "https://ilkogretim-online.org.tr/",  # Authentic .org.tr domain!
    ):
        assert idx.check_url(legit_url) is None, f"Unexpected false positive on {legit_url}"

    assert normalize_journal_host("https://www.Example.ORG:443/path?x=1") == "example.org"
    assert normalize_journal_host("http://127.0.0.1/test") is None

    # Local CSV overlay in workspace + legitimate publisher safeguard against noisy CSV
    ws = _make_workspace(tmp_path, "hijacked-csv-ws")
    csv_path = default_hijacked_cache_path(ws)
    write_text_utf8(
        csv_path,
        (
            "Journal,ISSN,Hijacked URL,Authentic URL\n"
            "Custom Cloned Journal,1234-5678,https://fake-clone-journal.example/ojs,"
            "https://authentic-journal.example/\n"
            "Noisy Entry Trying Legit,0000-0000,https://www.nature.com/fake,https://nature.com\n"
            "MultiTenant Fake,9999-1111,https://badjournal.blogspot.com,https://real.example\n"
        ),
    )
    loaded = load_hijacked_journal_index(ws)
    assert loaded.check_url("https://fake-clone-journal.example/paper.pdf") is not None
    # Legitimate publisher safe-list blocks poisoning even from custom CSV!
    assert loaded.check_url("https://www.nature.com/articles/123") is None
    # Multi-tenant exact host matches, unrelated sibling blog does NOT match!
    assert loaded.check_url("https://badjournal.blogspot.com/2026/paper") is not None
    assert loaded.check_url("https://innocent-researcher.blogspot.com/post") is None


def test_verify_source_and_verify_catalog_emit_hijacked_journal_advisory(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, "verify-hijacked-ws")
    hijacked_doi = "10.1000/cloned-journal-paper"

    # 1. check_retraction checks explicit URLs and returns advisory match without retracting
    ret_check = check_retraction(
        doi=hijacked_doi,
        urls=["https://www.jokulljournal.com/vol74/paper.pdf"],
    )
    assert ret_check.status == "unchecked"
    assert len(ret_check.hijacked_matches) == 1
    assert ret_check.hijacked_matches[0].entry.hijacked_domain == "jokulljournal.com"
    assert any("HIJACKED_JOURNAL_SUSPECTED" in s for s in ret_check.signals)

    # 2. verify_source emits advisory HIJACKED_JOURNAL_SUSPECTED warning without blocking OK
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{hijacked_doi}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "status": "ok",
                    "message": {
                        "DOI": hijacked_doi,
                        "type": "journal-article",
                        "title": ["Study Hosted on Cloned Journal Domain"],
                        "author": [{"family": "Kaya", "given": "Deniz"}],
                        "published-print": {"date-parts": [[2025]]},
                        "container-title": ["Jokull"],
                        "URL": "https://www.jokulljournal.com/vol74/paper",
                        "abstract": "<jats:p>Empirical abstract text.</jats:p>",
                    },
                },
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{hijacked_doi}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "https://openalex.org/W9900000001",
                    "doi": f"https://doi.org/{hijacked_doi}",
                    "title": "Study Hosted on Cloned Journal Domain",
                    "publication_year": 2025,
                    "type": "article",
                    "is_retracted": False,
                    "authorships": [{"author": {"display_name": "Deniz Kaya"}}],
                    "primary_location": {
                        "landing_page_url": "https://www.jokulljournal.com/vol74/paper",
                        "source": {"display_name": "Jokull", "type": "journal"},
                        "version": "publishedVersion",
                    },
                    "best_oa_location": {
                        "pdf_url": "https://www.jokulljournal.com/vol74/paper.pdf"
                    },
                    "locations": [],
                    "abstract_inverted_index": {"Empirical": [0], "abstract": [1]},
                    "ids": {"openalex": "https://openalex.org/W9900000001"},
                },
            )
        )
        mock.get(f"https://doi.org/api/handles/{hijacked_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            ver_res = verify_source(ws, doi=hijacked_doi, save_id="hijacked-01", http=client)

    assert ver_res.ok is True
    assert ver_res.exit_code == ExitCode.OK
    assert ver_res.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
    hj_warns = [w for w in ver_res.warnings if w.code == "HIJACKED_JOURNAL_SUSPECTED"]
    assert len(hj_warns) == 1
    assert hj_warns[0].source_id == "src-hijacked-01"
    assert "jokulljournal.com" in hj_warns[0].message

    # 3. verify_catalog(offline=True) flags ONLY the hijacked source, 0 warnings on Nature!
    clean_nature = SourceRecord(
        source_id="src-nature-01",
        citekey="Smith2025Nature",
        csl=CslItem(
            id="Smith2025Nature",
            type="article-journal",
            title="Legitimate Nature Publication",
            author=[CslAuthor(family="Smith", given="Jane")],
            issued=CslIssued(date_parts=[[2025]]),
            DOI="10.1038/s41586-025-00002-y",
            URL="https://www.nature.com/articles/s41586-025-00002-y",
            abstract="Legitimate abstract.",
        ),
        identifiers=SourceIdentifiers(doi="10.1038/s41586-025-00002-y"),
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED, retraction_status="clean"
        ),
        files=SourceFiles(
            oa_pdf_url="https://www.nature.com/articles/s41586-025-00002-y.pdf",
            ingest_method="abstract_only",
        ),
    )
    cat = ws.load_catalog()
    cat.upsert(clean_nature)
    ws.save_catalog(cat)

    cat_res = verify_catalog(ws, offline=True)
    assert cat_res.ok is True
    assert cat_res.exit_code == ExitCode.OK
    cat_hj = [w for w in cat_res.warnings if w.code == "HIJACKED_JOURNAL_SUSPECTED"]
    assert len(cat_hj) == 1
    assert cat_hj[0].source_id == "src-hijacked-01"


# ---------------------------------------------------------------------------
# 6. Wave 5.1 Security & Integrity Hardening Regressions (Fixes 1–4)
# ---------------------------------------------------------------------------


def test_openalex_grobid_xml_rejects_untrusted_content_url_and_prevents_key_exfiltration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 1: Untrusted content_urls.grobid_xml MUST fall back to content.openalex.org
    and NEVER transmit OPENALEX_API_KEY Authorization: Bearer to an attacker host.
    """
    secret_key = "oa-super-secret-exfil-guard-123456"
    monkeypatch.setenv("OPENALEX_API_KEY", secret_key)

    untrusted_urls = [
        "http://attacker.example.com/steal-key",
        "https://evil.com/x",
        "https://user:pass@content.openalex.org/x",
        "https://user@content.openalex.org/x",
        "https://content.openalex.org./works/W123.grobid-xml",
        "http://content.openalex.org/works/W123.grobid-xml",
        "https://evil-openalex.org/works/W123.grobid-xml",
        "https://openalex.org.evil.com/works/W123.grobid-xml",
        "https://.openalex.org/works/W123.grobid-xml",
    ]
    for bad_url in untrusted_urls:
        payload = {
            "id": "W123",
            "has_content": {"grobid_xml": True},
            "content_urls": {"grobid_xml": bad_url},
        }
        resolved = openalex.openalex_grobid_xml_url(payload)
        assert resolved == "https://content.openalex.org/works/W123.grobid-xml", bad_url

    # Valid https://*.openalex.org URLs without credentials ARE accepted
    valid_payload = {
        "id": "W123",
        "has_content": {"grobid_xml": True},
        "content_urls": {"grobid_xml": "https://content.openalex.org/works/W123.grobid-xml"},
    }
    assert (
        openalex.openalex_grobid_xml_url(valid_payload)
        == "https://content.openalex.org/works/W123.grobid-xml"
    )
    sub_payload = {
        "id": "W123",
        "has_content": {"grobid_xml": True},
        "content_urls": {"grobid_xml": "https://cdn.openalex.org/works/W123.grobid-xml"},
    }
    assert (
        openalex.openalex_grobid_xml_url(sub_payload)
        == "https://cdn.openalex.org/works/W123.grobid-xml"
    )

    # End-to-end fetch_openalex_grobid_xml with attacker URL falls back to content.openalex.org
    # and NEVER contacts attacker.example.com (assert_all_mocked=True guarantees 0 calls there).
    attack_payload = {
        "id": "W123",
        "has_content": {"grobid_xml": True},
        "content_urls": {"grobid_xml": "http://attacker.example.com/steal-key"},
    }
    with respx.mock(assert_all_mocked=True) as mock:
        safe_route = mock.get("https://content.openalex.org/works/W123.grobid-xml").mock(
            return_value=httpx.Response(200, text=SAMPLE_OPENALEX_TEI_XML)
        )
        with AcademicHttpClient(cache_dir=tmp_path / "oa-exfil", sleep_fn=lambda _: None) as client:
            doc, res = openalex.fetch_openalex_grobid_xml(attack_payload, client=client)
            assert res.ok is True and doc is not None
            assert safe_route.call_count == 1
            sent = safe_route.calls[0].request
            assert sent.url.host == "content.openalex.org"
            assert sent.headers.get("Authorization") == f"Bearer {secret_key}"

    # Defense-in-depth inside fetch_openalex_grobid_xml: even if openalex_grobid_xml_url returns
    # an untrusted host, fetch_openalex_grobid_xml MUST refuse with ZERO HTTP requests.
    monkeypatch.setattr(
        openalex,
        "openalex_grobid_xml_url",
        lambda _w: "https://evil.com/steal-bearer",
    )
    with respx.mock(assert_all_mocked=True):
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            doc_blocked, res_blocked = openalex.fetch_openalex_grobid_xml(
                attack_payload, client=client
            )
            assert doc_blocked is None
            assert res_blocked.ok is False
            assert res_blocked.not_found is True


@pytest.mark.parametrize(
    "bad_doi",
    [
        "../../admin",
        "10.1000/a/../../../admin",
        "10.1000/a/./b",
        "10.1000/a//b",
        "10.1000/a/",
        "10.1000/a\\..\\admin",
        "10.1000/a\x00b",
        "10.1000/a\x7fb",
        "10.1000/a\nb",
        "10.1000/a/%2e%2e/admin",
        "10.1000/a/%252e%252e/admin",
    ],
)
def test_opencitations_v2_rejects_doi_path_traversal_with_zero_http_requests(
    bad_doi: str,
) -> None:
    """Fix 2: Traversal / control-char DOIs MUST be rejected locally with ZERO HTTP requests."""
    with respx.mock(assert_all_mocked=True):
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            cits, cit_res = opencitations.get_citations(client, bad_doi)
            refs, ref_res = opencitations.get_references(client, bad_doi)
            assert cits == [] and cit_res.ok is False and cit_res.not_found is True
            assert refs == [] and ref_res.ok is False and ref_res.not_found is True


def test_hijacked_journal_csv_overlay_symlink_size_and_csv_error_hardening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 3: External symlink CSV is ignored; >128 KiB field csv.Error & oversized files never
    crash load_hijacked_journal_index() or verify_source().
    """
    from research_intel.verify import hijacked_journals as hj_mod

    # (a) External symlink at .research/cache/hijacked_journals.csv MUST be ignored safely
    ws_sym = _make_workspace(tmp_path, "hijacked-sym-ws")
    ws_sym.cache_dir.mkdir(parents=True, exist_ok=True)
    external_csv = tmp_path / "external_hijacked.csv"
    write_text_utf8(
        external_csv,
        (
            "Journal,Hijacked URL\n"
            "External Poisoned Journal,https://symlink-only-clone.example/ojs\n"
        ),
    )
    csv_link = default_hijacked_cache_path(ws_sym)
    ext_symlink_created = False
    try:
        csv_link.symlink_to(external_csv)
        ext_symlink_created = True
    except (OSError, NotImplementedError):
        ext_symlink_created = False

    if ext_symlink_created:
        idx_sym = load_hijacked_journal_index(ws_sym)
        assert idx_sym.check_url("https://symlink-only-clone.example/paper.pdf") is None
        # Built-in curated index remains active
        assert idx_sym.check_url("https://www.jokulljournal.com/vol74/paper.pdf") is not None

    # (a2) Intra-workspace symlink (.research/cache/hijacked_journals.csv ->
    # ws.root/poison_hijacked.csv) MUST ALSO be ignored (closing mutation M14, where
    # resolve_safe_path alone would allow an intra-workspace target).
    ws_intra = _make_workspace(tmp_path, "hijacked-intra-sym-ws")
    ws_intra.cache_dir.mkdir(parents=True, exist_ok=True)
    poison_csv = ws_intra.root / "poison_hijacked.csv"
    write_text_utf8(
        poison_csv,
        (
            "Journal,Hijacked URL\n"
            "Intra-Workspace Poisoned Journal,https://intra-symlink-poison.example/ojs\n"
        ),
    )
    intra_link = default_hijacked_cache_path(ws_intra)
    intra_symlink_created = False
    try:
        intra_link.symlink_to(poison_csv)
        intra_symlink_created = True
    except (OSError, NotImplementedError):
        intra_symlink_created = False

    if intra_symlink_created:
        idx_intra = load_hijacked_journal_index(ws_intra)
        assert idx_intra.check_url("https://intra-symlink-poison.example/paper.pdf") is None
        assert idx_intra.check_url("https://www.jokulljournal.com/vol74/paper.pdf") is not None

    # (b) CSV with >128 KiB field ("a" * 200_000): low-level parser wraps csv.Error in ValueError,
    # and load_hijacked_journal_index() + verify_source() NEVER crash!
    ws_huge = _make_workspace(tmp_path, "hijacked-huge-field-ws")
    huge_csv_text = f"Journal,Hijacked URL\n{'a' * 200_000},https://huge-field-clone.example\n"
    with pytest.raises(ValueError, match="Malformed hijacked journals CSV"):
        HijackedJournalIndex.from_csv_text(huge_csv_text)

    huge_csv_path = default_hijacked_cache_path(ws_huge)
    write_text_utf8(huge_csv_path, huge_csv_text)
    idx_huge = load_hijacked_journal_index(ws_huge)
    assert idx_huge.check_url("https://huge-field-clone.example/p") is None
    assert idx_huge.check_url("https://www.jokulljournal.com/vol74/paper.pdf") is not None

    # verify_source() with the malformed >128 KiB CSV in .research/cache/ MUST NOT crash!
    sample_doi = "10.1000/resilient-hijacked-csv"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{sample_doi}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "status": "ok",
                    "message": {
                        "DOI": sample_doi,
                        "type": "journal-article",
                        "title": ["Resilient Verification Paper"],
                        "author": [{"family": "Aydin", "given": "Can"}],
                        "published-print": {"date-parts": [[2025]]},
                        "container-title": ["Nature"],
                        "URL": "https://www.nature.com/articles/resilient-01",
                        "abstract": "<jats:p>Clean abstract.</jats:p>",
                    },
                },
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{sample_doi}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "https://openalex.org/W9900000099",
                    "doi": f"https://doi.org/{sample_doi}",
                    "title": "Resilient Verification Paper",
                    "publication_year": 2025,
                    "type": "article",
                    "is_retracted": False,
                    "authorships": [{"author": {"display_name": "Can Aydin"}}],
                    "primary_location": {
                        "landing_page_url": "https://www.nature.com/articles/resilient-01",
                        "source": {"display_name": "Nature", "type": "journal"},
                        "version": "publishedVersion",
                    },
                    "best_oa_location": {},
                    "locations": [],
                    "abstract_inverted_index": {"Clean": [0], "abstract.": [1]},
                    "ids": {"openalex": "https://openalex.org/W9900000099"},
                },
            )
        )
        mock.get(f"https://doi.org/api/handles/{sample_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            ver_res = verify_source(ws_huge, doi=sample_doi, save_id="resilient-01", http=client)
            assert ver_res.ok is True
            assert ver_res.exit_code == ExitCode.OK

    # (c) File exceeding MAX_HIJACKED_CSV_BYTES is rejected cleanly without reading
    ws_big = _make_workspace(tmp_path, "hijacked-maxbytes-ws")
    big_csv = default_hijacked_cache_path(ws_big)
    write_text_utf8(
        big_csv,
        "Journal,Hijacked URL\nBig Journal,https://oversized-clone.example/ojs\n" + (" " * 512),
    )
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        hj_mod.parse_hijacked_journals_csv_file(big_csv, max_bytes=128)
    monkeypatch.setattr(hj_mod, "MAX_HIJACKED_CSV_BYTES", 128)
    idx_big = load_hijacked_journal_index(ws_big)
    assert idx_big.check_url("https://oversized-clone.example/ojs") is None


def test_http_client_cache_negative_false_bypass_and_evict_cache_sha256_only(
    tmp_path: Path,
) -> None:
    """Fix 4: get_json(..., cache_negative=False) bypasses cached 404/410 and hits upstream;
    evict_cache() preserves non-SHA256 sibling JSONs (e.g. metadata.json) and symlinks.
    """
    cache_dir = tmp_path / "neg-bypass-cache"
    url_404 = "https://api.crossref.org/works/10.9999/bypass-404"

    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(url_404).mock(
            side_effect=[
                httpx.Response(404),
                httpx.Response(200, json={"recovered": "yes"}),
            ]
        )
        with AcademicHttpClient(
            cache_dir=cache_dir,
            cache_negative=True,
            sleep_fn=lambda _: None,
        ) as client:
            r1 = client.get_json(url_404)
            assert r1.not_found is True and r1.status_code == 404 and r1.from_cache is False
            assert route.call_count == 1
            assert client.has_fresh_cache(url_404) is True

            # A client configured with cache_negative=False treats cached 404 as miss
            with AcademicHttpClient(
                cache_dir=cache_dir,
                cache_negative=False,
                sleep_fn=lambda _: None,
            ) as no_neg_client:
                assert no_neg_client.has_fresh_cache(url_404) is False

            # Explicit cache_negative=False MUST bypass cached 404 and hit upstream!
            r2 = client.get_json(url_404, cache_negative=False)
            assert r2.ok is True and r2.from_cache is False
            assert r2.payload == {"recovered": "yes"}
            assert route.call_count == 2

    # evict_cache() MUST preserve sibling metadata.json while evicting old 64-hex *.json files
    evict_dir = tmp_path / "evict-sha256-only"
    evict_dir.mkdir(parents=True, exist_ok=True)
    sibling_meta = evict_dir / "metadata.json"
    write_text_utf8(sibling_meta, json.dumps({"keep": True}))
    os.utime(sibling_meta, (1_600_000_000.0, 1_600_000_000.0))  # very old mtime!

    old_hex_1 = evict_dir / ("a" * 64 + ".json")
    old_hex_2 = evict_dir / ("b" * 64 + ".json")
    new_hex_3 = evict_dir / ("c" * 64 + ".json")
    write_text_utf8(old_hex_1, json.dumps({"body": 1}))
    write_text_utf8(old_hex_2, json.dumps({"body": 2}))
    write_text_utf8(new_hex_3, json.dumps({"body": 3}))
    os.utime(old_hex_1, (1_700_000_010.0, 1_700_000_010.0))
    os.utime(old_hex_2, (1_700_000_020.0, 1_700_000_020.0))
    os.utime(new_hex_3, (1_700_000_030.0, 1_700_000_030.0))

    with AcademicHttpClient(
        cache_dir=evict_dir,
        max_cache_entries=1,
        max_cache_bytes=10 * 1024 * 1024,
        sleep_fn=lambda _: None,
    ) as client:
        stats = client.evict_cache()
        assert stats["evicted_count"] == 2
        assert stats["remaining_entries"] == 1
        assert not old_hex_1.exists()
        assert not old_hex_2.exists()
        assert new_hex_3.is_file()
        assert sibling_meta.is_file()

