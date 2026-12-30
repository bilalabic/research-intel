"""Wave 2 MCP 2026-07-28 wire parity, ext-apps, Slowloris, hybrid wiring & pooling tests.

Covers backlog items R23-026, R23-028, R23-031, R23-046, R23-047, and R23-048:
- SEP-2549 ``cacheScope == "private"`` + ``ttlMs`` on discover/tools/resources/read.
- SEP-2575 canonical ``io.modelcontextprotocol/*`` ``_meta`` + bounded ``clientCapabilities``.
- SEP-2322 additive ``resultType: "complete"`` + MRTR ``input_required`` helper.
- MCP Apps (``io.modelcontextprotocol/ui``) capability, tool ``_meta.ui.resourceUri``,
  and iframe ``ui/initialize`` handshake in ``apps_ui.py``.
- SEP-2243 HTTP header equality validation (``-32020`` / ``-32022``), ``DELETE``, ``OPTIONS``.
- Slowloris wall-clock total-request deadline (header trickle & body trickle),
  ``allow_nan=False`` RFC 8259 JSON, recursive error ``data`` redaction, byte-safe stdio cap.
- Hybrid search ``resolve_default_embedder(ws)`` wiring in ``mcp/tools.py:query_evidence``.
- Single-pass privacy/consistency audit in ``mcp/tools.py:audit_workspace``.
- Persistent pooled ``AcademicHttpClient`` & mtime-cached ``RetractionWatchIndex`` reuse
  and lifecycle cleanup on ``ResearchIntelMcpServer``.
- Bounded ``apps_ui.py`` table rendering (250-row cap) & cold-start lazy imports.
"""

from __future__ import annotations

import io
import json
import socket
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from research_intel.core.io_utils import append_jsonl, write_text_utf8
from research_intel.core.provenance import record_event
from research_intel.core.workspace import Workspace
from research_intel.discovery.http_client import AcademicHttpClient
from research_intel.mcp.apps_ui import (
    DEFAULT_MAX_TABLE_ROWS,
    UI_RESOURCE_MIME,
    UI_RESOURCE_URI,
    render_evidence_explorer_html,
)
from research_intel.mcp.mcp_server import ResearchIntelMcpServer
from research_intel.mcp.protocol import (
    DEFAULT_CACHE_SCOPE,
    DEFAULT_DISCOVER_TTL_MS,
    HEADER_MISMATCH_ERROR,
    MAX_CLIENT_CAPABILITIES_BYTES,
    MCP_PROTOCOL_VERSION,
    MCP_UI_EXTENSION_ID,
    META_CLIENT_CAPABILITIES_KEY,
    META_CLIENT_INFO_KEY,
    META_PROTOCOL_VERSION_KEY,
    RESULT_TYPE_COMPLETE,
    RESULT_TYPE_INPUT_REQUIRED,
    UNSUPPORTED_PROTOCOL_VERSION_ERROR,
    McpProtocolDispatcher,
    build_mrtr_input_required,
    decode_mrtr_request_state,
    dumps_json_strict,
    jsonrpc_error,
)
from research_intel.mcp.tools import audit_workspace, query_evidence
from research_intel.mcp.transports import create_streamable_http_app, serve_stdio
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
from research_intel.schemas.claims import (
    ClaimEntailment,
    ClaimRecord,
    EntailmentStatus,
    EvidenceLink,
)
from research_intel.schemas.common import CliEnvelope, EvidenceTier, ExitCode, VerificationStatus
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan


def _make_source(
    idx: int,
    *,
    title: str | None = None,
    abstract: str | None = None,
    doi: str | None = None,
    tier: EvidenceTier = EvidenceTier.L2_ABSTRACT_ONLY,
    retracted: bool = False,
) -> SourceRecord:
    src_id = f"src-w2-{idx:04d}"
    citekey = f"Yilmaz{2000 + (idx % 26)}_{idx}"
    eff_doi = doi or f"10.1000/w2.{idx:04d}"
    eff_title = title or f"Deterministic Clinical Sensor Calibration Study #{idx}"
    eff_abstract = (
        abstract or f"Quantitative calibration benchmark and error metric for study {idx}."
    )
    files = (
        SourceFiles(
            local_pdf_path="sources/pdfs/sample.pdf",
            pdf_sha256="b" * 64,
            ingest_method="manual_hitl_upload",
        )
        if tier == EvidenceTier.L1_FULLTEXT_SPAN
        else SourceFiles(ingest_method="abstract_only")
    )
    return SourceRecord(
        source_id=src_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=eff_title,
            author=[CslAuthor(family="Yılmaz", given="Ayşe")],
            issued=CslIssued(date_parts=[[2025]]),
            container_title="Journal of Deterministic Science",
            DOI=eff_doi,
            abstract=eff_abstract,
        ),
        identifiers=SourceIdentifiers(doi=eff_doi),
        files=files,
        evidence_tier=EvidenceTier.RETRACTED_BLOCKED if retracted else tier,
        lifecycle_status="blocked_retracted" if retracted else "verified",
        verification=SourceVerification(
            status=(
                VerificationStatus.RETRACTED_BLOCKED
                if retracted
                else VerificationStatus.VERIFIED
            ),
            retraction_status="retracted" if retracted else "clean",
            retraction_reason="Fabricated dataset" if retracted else None,
            vor_status="vor",
            sources_consulted=["crossref"],
        ),
    )


def _init_sample_workspace(tmp_path: Path, name: str = "w2-ws", n_sources: int = 6) -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / name,
        pack_id="tubitak-2209a",
        locale="tr",
        title="Wave 2 MCP 2026 Test Workspace",
    )
    sources = [_make_source(i) for i in range(1, n_sources + 1)]
    ws.save_catalog(SourceCatalog(sources=sources))
    record_event(
        ws,
        activity_type="source_verify",
        tool_name="ri-test",
        summary_note="Initial fixture verification.",
    )
    return ws


def _http_call(
    url: str,
    *,
    method: str = "POST",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        hdrs = {k.lower(): v for k, v in err.headers.items()}
        return err.code, hdrs, json.loads(raw) if raw else {}


# ---------------------------------------------------------------------------
# 1. R23-026: SEP-2549 caching, SEP-2575 _meta, SEP-2322 resultType/MRTR, SEP-1865 UI
# ---------------------------------------------------------------------------


def test_sep2549_caching_metadata_and_invalid_scope_rejected(tmp_path: Path) -> None:
    ws = _init_sample_workspace(tmp_path)
    assert DEFAULT_CACHE_SCOPE == "private"

    with pytest.raises(ValueError, match="SEP-2549"):
        McpProtocolDispatcher(ws.root, cache_scope="workspace")

    with ResearchIntelMcpServer(ws.root, discover_ttl_ms=120_000, cache_scope="private") as srv:
        disc = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "server/discover"})
        assert disc is not None
        assert disc["result"]["ttlMs"] == 120_000
        assert disc["result"]["cacheScope"] == "private"

        tlist = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert tlist is not None
        assert tlist["result"]["ttlMs"] == 120_000
        assert tlist["result"]["cacheScope"] == "private"

        rlist = srv.handle_request({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
        assert rlist is not None
        assert rlist["result"]["ttlMs"] == 120_000
        assert rlist["result"]["cacheScope"] == "private"

        rread = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "resources/read",
                "params": {"uri": UI_RESOURCE_URI, "workspace_root": str(ws.root)},
            }
        )
        assert rread is not None
        assert rread["result"]["ttlMs"] == 120_000
        assert rread["result"]["cacheScope"] == "private"
        assert rread["result"]["resultType"] == RESULT_TYPE_COMPLETE


def test_sep2575_canonical_meta_and_bounded_client_capabilities(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_tok = "oa-meta-secret-token-88776655"
    monkeypatch.setenv("OPENALEX_API_KEY", secret_tok)
    ws = _init_sample_workspace(tmp_path)

    with ResearchIntelMcpServer(ws.root) as srv:
        # Canonical io.modelcontextprotocol/* keys accepted and emitted alongside legacy keys
        resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "m-1",
                "method": "server/discover",
                "params": {
                    "_meta": {
                        META_PROTOCOL_VERSION_KEY: MCP_PROTOCOL_VERSION,
                        META_CLIENT_CAPABILITIES_KEY: {"elicitation": {"form": True}},
                        META_CLIENT_INFO_KEY: {"name": "test-host", "version": "1.0"},
                        "io.modelcontextprotocol/requestId": "req-canon-1",
                        "io.modelcontextprotocol/progressToken": "tok-canon-2",
                    }
                },
            }
        )
        assert resp is not None
        meta = resp["result"]["_meta"]
        assert meta[META_PROTOCOL_VERSION_KEY] == MCP_PROTOCOL_VERSION
        assert meta["protocolVersion"] == MCP_PROTOCOL_VERSION
        assert meta["clientProtocolVersion"] == MCP_PROTOCOL_VERSION
        assert meta[META_CLIENT_CAPABILITIES_KEY] == {"elicitation": {"form": True}}
        assert meta["clientCapabilities"] == {"elicitation": {"form": True}}
        assert meta[META_CLIENT_INFO_KEY] == {"name": "test-host", "version": "1.0"}
        assert meta["requestId"] == "req-canon-1"
        assert meta["progressToken"] == "tok-canon-2"

        # Oversized clientCapabilities (> 4 KiB) is bounded against response amplification
        bloated = {f"k{i}": "x" * 200 for i in range(40)}
        resp_big = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "m-big",
                "method": "ping",
                "params": {
                    "_meta": {
                        META_CLIENT_CAPABILITIES_KEY: bloated,
                        "requestId": f"req-{secret_tok}",
                    }
                },
            }
        )
        assert resp_big is not None
        meta_big = resp_big["result"]["_meta"]
        assert meta_big[META_CLIENT_CAPABILITIES_KEY]["_truncated"] is True
        assert meta_big[META_CLIENT_CAPABILITIES_KEY]["maxBytes"] == MAX_CLIENT_CAPABILITIES_BYTES
        assert meta_big["clientCapabilities"]["_truncated"] is True
        assert secret_tok not in json.dumps(resp_big)


def test_sep2322_result_type_mrtr_helper_and_ext_apps_discovery(tmp_path: Path) -> None:
    ws = _init_sample_workspace(tmp_path)
    with ResearchIntelMcpServer(ws.root) as srv:
        # 1. Both server/discover and initialize advertise io.modelcontextprotocol/ui extension
        for method in ("server/discover", "initialize"):
            resp = srv.handle_request({"jsonrpc": "2.0", "id": method, "method": method})
            assert resp is not None
            ext = resp["result"]["capabilities"]["extensions"]
            assert MCP_UI_EXTENSION_ID in ext
            assert UI_RESOURCE_MIME in ext[MCP_UI_EXTENSION_ID]["mimeTypes"]

        # 2. Explorer-backed tools declare _meta.ui.resourceUri
        tools_by_name = {t["name"]: t for t in srv.list_tools()}
        for tool_name in ("verify_catalog", "query_evidence", "audit_workspace"):
            assert tools_by_name[tool_name]["_meta"]["ui"]["resourceUri"] == UI_RESOURCE_URI

        # 3. tools/call returns additive resultType == "complete"
        call_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "call-rt",
                "method": "tools/call",
                "params": {
                    "name": "query_evidence",
                    "arguments": {
                        "workspace_root": str(ws.root),
                        "query": "calibration",
                        "mode": "mem",
                    },
                },
            }
        )
        assert call_resp is not None
        assert call_resp["result"]["resultType"] == RESULT_TYPE_COMPLETE

        # 4. MRTR helper + backward-compatible elicitation/create bridge
        mrtr = build_mrtr_input_required(
            "allow_retracted_as_subject",
            "Confirm retracted study as meta-research subject.",
            require_rationale=True,
            request_state={
                "action": "verify",
                "doi": "10.1000/test",
                "note": "Bearer secretToken999999",
            },
        )
        assert mrtr["resultType"] == RESULT_TYPE_INPUT_REQUIRED
        assert len(mrtr["inputRequests"]) == 1
        assert mrtr["inputRequests"][0]["kind"] == "elicitation"
        decoded_state = decode_mrtr_request_state(mrtr["requestState"])
        assert decoded_state["action"] == "verify"
        assert "secretToken999999" not in json.dumps(decoded_state)

        elicit = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "elicit-mrtr",
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "action": "save_catalog",
                    "message": "Confirm catalog write?",
                },
            }
        )
        assert elicit is not None
        assert elicit["result"]["status"] == "pending_client_confirmation"
        assert elicit["result"]["resultType"] == RESULT_TYPE_INPUT_REQUIRED
        assert len(elicit["result"]["inputRequests"]) == 1
        assert isinstance(elicit["result"]["requestState"], str)


def test_allow_nan_false_and_recursive_secret_redaction_in_error_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_secret = "s2-super-secret-env-key-99112233"
    monkeypatch.setenv("S2_API_KEY", env_secret)

    # Recursive secret redaction + NaN sanitization inside jsonrpc_error(data=...)
    err = jsonrpc_error(
        "err-sec",
        -32020,
        f"Failed with Authorization: Bearer topSecretBearerValue123456 and {env_secret}",
        data={
            "nested": [
                {"url": "https://api.openalex.org/works?api_key=MY_SECRET_KEY_777&page=1"},
                {"envLeak": f"token={env_secret}", "badFloat": float("nan"), "inf": float("inf")},
            ]
        },
    )
    serialized = dumps_json_strict(err)
    assert "topSecretBearerValue123456" not in serialized
    assert env_secret not in serialized
    assert "MY_SECRET_KEY_777" not in serialized
    assert "NaN" not in serialized
    assert "Infinity" not in serialized
    parsed = json.loads(serialized)
    assert parsed["error"]["data"]["nested"][1]["badFloat"] is None
    assert parsed["error"]["data"]["nested"][1]["inf"] is None

    # tools/call sanitizes NaN/Inf in tool outputs and never emits non-RFC-8259 JSON
    ws = _init_sample_workspace(tmp_path)
    fake_env = CliEnvelope(
        command="ri search",
        ok=True,
        exit_code=int(ExitCode.OK),
        telemetry={"score": float("nan"), "ratio": float("inf")},
        data={"metric": float("-inf"), "items": [1.0, float("nan")]},
    )
    monkeypatch.setattr("research_intel.mcp.protocol.execute_tool", lambda *a, **kw: fake_env)

    with ResearchIntelMcpServer(ws.root) as srv:
        resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "nan-1",
                "method": "tools/call",
                "params": {"name": "query_evidence", "arguments": {"query": "test"}},
            }
        )
        assert resp is not None
        raw_text = resp["result"]["content"][0]["text"]
        assert "NaN" not in raw_text
        assert "Infinity" not in raw_text
        decoded = json.loads(raw_text)
        assert decoded["data"]["metric"] is None
        assert decoded["data"]["items"] == [1.0, None]
        assert decoded["telemetry"]["score"] is None
        # Also strict-serializable as a full JSON-RPC frame
        json.dumps(resp, allow_nan=False)


# ---------------------------------------------------------------------------
# 2. R23-026: SEP-2243 HTTP Headers, DELETE/OPTIONS, Slowloris & Stdio Byte Cap
# ---------------------------------------------------------------------------


def test_http_sep2243_headers_delete_and_options(tmp_path: Path) -> None:
    ws = _init_sample_workspace(tmp_path)
    server = ResearchIntelMcpServer(ws.root)
    httpd = create_streamable_http_app(
        server,
        host="127.0.0.1",
        port=0,
        require_auth=False,
        allowed_origins=["https://inspector.example.org"],
    )
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        # 1. Matching SEP-2243 headers on tools/call -> 200 OK
        status, hdrs, body = _http_call(
            f"{base_url}/mcp",
            body={
                "jsonrpc": "2.0",
                "id": "sep-1",
                "method": "tools/call",
                "params": {
                    "name": "query_evidence",
                    "arguments": {
                        "workspace_root": str(ws.root),
                        "query": "calibration",
                        "mode": "mem",
                    },
                    "_meta": {META_PROTOCOL_VERSION_KEY: MCP_PROTOCOL_VERSION},
                },
            },
            headers={
                "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
                "Mcp-Method": "tools/call",
                "Mcp-Name": "query_evidence",
                "Origin": "https://inspector.example.org",
            },
        )
        assert status == 200
        assert hdrs.get("access-control-allow-origin") == "https://inspector.example.org"
        assert body["result"]["resultType"] == RESULT_TYPE_COMPLETE

        # 2. Matching SEP-2243 headers on resources/read (Mcp-Name == uri) -> 200 OK
        status, _, body = _http_call(
            f"{base_url}/mcp",
            body={
                "jsonrpc": "2.0",
                "id": "sep-res",
                "method": "resources/read",
                "params": {"uri": UI_RESOURCE_URI, "workspace_root": str(ws.root)},
            },
            headers={
                "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
                "Mcp-Method": "resources/read",
                "Mcp-Name": UI_RESOURCE_URI,
            },
        )
        assert status == 200
        assert body["result"]["ttlMs"] == DEFAULT_DISCOVER_TTL_MS

        # 3. Unsupported MCP-Protocol-Version -> HTTP 400 + JSON-RPC -32022
        status, _, body = _http_call(
            f"{base_url}/mcp",
            body={"jsonrpc": "2.0", "id": "sep-ver", "method": "ping"},
            headers={"MCP-Protocol-Version": "2024-11-05"},
        )
        assert status == 400
        assert body["error"]["code"] == UNSUPPORTED_PROTOCOL_VERSION_ERROR

        # 4. Header vs body protocolVersion mismatch -> HTTP 400 + JSON-RPC -32020
        status, _, body = _http_call(
            f"{base_url}/mcp",
            body={
                "jsonrpc": "2.0",
                "id": "sep-ver-mis",
                "method": "ping",
                "params": {"_meta": {META_PROTOCOL_VERSION_KEY: "2025-06-18"}},
            },
            headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
        )
        assert status == 400
        assert body["error"]["code"] == HEADER_MISMATCH_ERROR

        # 5. Mcp-Method mismatch -> HTTP 400 + JSON-RPC -32020
        status, _, body = _http_call(
            f"{base_url}/mcp",
            body={"jsonrpc": "2.0", "id": "sep-meth", "method": "ping"},
            headers={"Mcp-Method": "tools/list"},
        )
        assert status == 400
        assert body["error"]["code"] == HEADER_MISMATCH_ERROR

        # 6. Mcp-Name mismatch on tools/call -> HTTP 400 + JSON-RPC -32020
        status, _, body = _http_call(
            f"{base_url}/mcp",
            body={
                "jsonrpc": "2.0",
                "id": "sep-name",
                "method": "tools/call",
                "params": {"name": "query_evidence", "arguments": {"query": "test"}},
            },
            headers={"Mcp-Method": "tools/call", "Mcp-Name": "audit_workspace"},
        )
        assert status == 400
        assert body["error"]["code"] == HEADER_MISMATCH_ERROR

        # 7. Mcp-Name supplied on nameless method (ping) -> HTTP 400 + -32020
        status, _, body = _http_call(
            f"{base_url}/mcp",
            body={"jsonrpc": "2.0", "id": "sep-name2", "method": "ping"},
            headers={"Mcp-Name": "query_evidence"},
        )
        assert status == 400
        assert body["error"]["code"] == HEADER_MISMATCH_ERROR

        # 8. DELETE /mcp -> 405 Method Not Allowed (Allow: POST), DELETE /nope -> 404
        status, hdrs, body = _http_call(f"{base_url}/mcp", method="DELETE")
        assert status == 405
        assert hdrs.get("allow") == "POST"
        assert body["error"] == "method_not_allowed"

        status, _, _ = _http_call(f"{base_url}/unknown", method="DELETE")
        assert status == 404

        # 9. OPTIONS /mcp with allowed Origin -> 204 + CORS headers; evil Origin -> 403
        status, hdrs, _ = _http_call(
            f"{base_url}/mcp",
            method="OPTIONS",
            headers={"Origin": "https://inspector.example.org"},
        )
        assert status == 204
        assert hdrs.get("access-control-allow-origin") == "https://inspector.example.org"
        assert "Mcp-Method" in hdrs.get("access-control-allow-headers", "")
        assert "Mcp-Name" in hdrs.get("access-control-allow-headers", "")

        status, _, _ = _http_call(
            f"{base_url}/mcp",
            method="OPTIONS",
            headers={"Origin": "https://evil.attacker.invalid"},
        )
        assert status == 403
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        server.close()


def _wait_for_mcp_slot_ready(
    port: int,
    *,
    httpd: Any | None = None,
    req_id: str = "slot-probe",
    timeout: float = 1.0,
    step: float = 0.02,
) -> tuple[int, dict[str, Any]]:
    """Bounded poll until POST /mcp ping returns 200 and the single slot is released."""
    deadline = time.monotonic() + timeout
    last_status = 0
    last_payload: dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            status, _, payload = _http_call(
                f"http://127.0.0.1:{port}/mcp",
                body={"jsonrpc": "2.0", "id": req_id, "method": "ping"},
                headers={"Connection": "close"},
            )
            last_status, last_payload = status, payload
            if status == 200:
                break
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(step)

    if httpd is not None and last_status == 200:
        sem = getattr(httpd, "_conn_semaphore", None)
        if sem is not None:
            sem_deadline = time.monotonic() + timeout
            while time.monotonic() < sem_deadline:
                if sem.acquire(blocking=False):
                    sem.release()
                    break
                time.sleep(step)
    return last_status, last_payload


def test_http_slowloris_wall_clock_deadline_headers_and_body(tmp_path: Path) -> None:
    ws = _init_sample_workspace(tmp_path)
    server = ResearchIntelMcpServer(ws.root)
    httpd = create_streamable_http_app(
        server,
        host="127.0.0.1",
        port=0,
        require_auth=False,
        max_connections=1,
        request_timeout=0.35,
    )
    port = httpd.server_address[1]
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        # 1. Header trickle Slowloris: 1 byte every 0.10s (always < 0.35s per-recv!)
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.settimeout(1.5)
            hdr_prefix = f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Slow: ".encode("ascii")
            sock.sendall(hdr_prefix)
            received = b""
            for _ in range(10):
                time.sleep(0.10)
                try:
                    sock.sendall(b"a")
                except OSError:
                    break
                # Non-blocking peek to see if server already sent 408
                sock.settimeout(0.01)
                try:
                    chunk = sock.recv(4096)
                    if chunk:
                        received += chunk
                        break
                except TimeoutError:
                    pass
                except OSError:
                    break
                finally:
                    sock.settimeout(1.5)
            if not received:
                try:
                    received = sock.recv(4096)
                except OSError:
                    pass
        elapsed_hdr = time.monotonic() - t0
        assert elapsed_hdr < 1.5, f"Header Slowloris bypassed deadline: {elapsed_hdr:.2f}s"
        assert b"408" in received or received == b""

        # Wait via bounded poll for worker thread to release semaphore before body Slowloris
        probe_status, probe_payload = _wait_for_mcp_slot_ready(port, httpd=httpd)
        assert probe_status == 200
        assert probe_payload["result"]["ok"] is True

        t1 = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.settimeout(1.5)
            sock.sendall(
                (
                    f"POST /mcp HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    "Content-Type: application/json\r\n"
                    "Content-Length: 200\r\n\r\n"
                ).encode("ascii")
            )
            body_resp = b""
            for _ in range(10):
                time.sleep(0.10)
                try:
                    sock.sendall(b"{")
                except OSError:
                    break
                sock.settimeout(0.01)
                try:
                    chunk = sock.recv(4096)
                    if chunk:
                        body_resp += chunk
                        break
                except TimeoutError:
                    pass
                except OSError:
                    break
                finally:
                    sock.settimeout(1.5)
            if not body_resp:
                try:
                    body_resp = sock.recv(4096)
                except OSError:
                    pass
        elapsed_body = time.monotonic() - t1
        assert elapsed_body < 1.5, f"Body Slowloris bypassed deadline: {elapsed_body:.2f}s"
        assert b"408" in body_resp or body_resp == b""

        # 3. Connection slot (max_connections=1) is cleanly released for legitimate requests
        status, payload = _wait_for_mcp_slot_ready(port, req_id="after-slow")
        assert status == 200
        assert payload["result"]["ok"] is True
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        server.close()


def test_stdio_byte_safe_cap_avoids_multibyte_4x_overread(tmp_path: Path) -> None:
    ws = _init_sample_workspace(tmp_path)
    disp = McpProtocolDispatcher(ws.root)

    class _TrackingStringIO(io.StringIO):
        def __init__(self, content: str) -> None:
            super().__init__(content)
            self.readline_sizes: list[int] = []

        def readline(self, size: int | None = -1) -> str:
            if size is not None and size > 0:
                self.readline_sizes.append(size)
            return super().readline(size if size is not None else -1)

    # 4-byte UTF-8 emojis: 60 emojis = 240 bytes (> 128 bytes) even though char count is only 60!
    oversized_emoji = ("😀" * 60) + "\n"
    valid_ping = '{"jsonrpc":"2.0","id":7,"method":"ping"}\n'
    in_buf = _TrackingStringIO(oversized_emoji + valid_ping)
    out_buf = io.StringIO()
    err_buf = io.StringIO()

    rc = serve_stdio(disp, stdin=in_buf, stdout=out_buf, stderr=err_buf, max_line_bytes=128)
    assert rc == 0
    # First chunk read must be <= max_line_bytes // 4 (32 chars = max 128 UTF-8 bytes), NOT 129!
    assert in_buf.readline_sizes[0] <= 32
    lines = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["id"] == 7
    assert lines[1]["result"]["ok"] is True


# ---------------------------------------------------------------------------
# 3. R23-031, R23-046, R23-047, R23-048: Hybrid Wiring, Single Audit, Pooling, Bounded UI
# ---------------------------------------------------------------------------


def test_query_evidence_hybrid_wires_default_embedder_and_excludes_retracted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _init_sample_workspace(tmp_path, n_sources=5)
    # Add a RETRACTED_BLOCKED source matching the exact query term
    cat = ws.load_catalog()
    cat.upsert(
        _make_source(
            99,
            title="Retracted Calibration Outlier Paper",
            abstract="Calibration error dropped to 0.01% (retracted fabrication).",
            retracted=True,
        )
    )
    ws.save_catalog(cat)

    # Mock sqlite_vec availability using blob-compat path (100% offline, zero external wheels)
    fake_sqlite_vec = types.SimpleNamespace(load=lambda _conn: None)
    monkeypatch.setitem(sys.modules, "sqlite_vec", fake_sqlite_vec)
    monkeypatch.setattr(
        "research_intel.index.semantic_vec.is_sqlite_vec_available",
        lambda: True,
    )

    env_hybrid = query_evidence(
        ws.root,
        "calibration",
        mode="hybrid",
        limit=10,
        allowed_workspace_root=ws.root,
    )
    assert env_hybrid.ok is True
    assert env_hybrid.data["mode"] == "hybrid_rrf"
    assert env_hybrid.data["semantic_used"] is True
    assert env_hybrid.data["count"] >= 1
    assert (ws.research_dir / "lsa_model.npz").is_file()
    hit_ids = {h["record_id"] for h in env_hybrid.data["hits"]}
    assert "src-w2-0099" not in hit_ids

    # Also verify semantic=True keyword parameter routes cleanly through resolve_default_embedder
    env_sem = query_evidence(
        ws.root,
        "calibration",
        semantic=True,
        limit=5,
        allowed_workspace_root=ws.root,
    )
    assert env_sem.ok is True
    assert env_sem.data["mode"] == "hybrid_rrf"
    assert env_sem.data["semantic_used"] is True


def test_audit_workspace_eliminates_redundant_privacy_and_consistency_scans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _init_sample_workspace(tmp_path)

    import research_intel.audit.capability_gates as cg_mod
    import research_intel.audit.consistency as cons_mod
    import research_intel.audit.privacy as priv_mod

    counts = {"workspace_privacy": 0, "provenance_privacy": 0, "consistency": 0}
    orig_ws_priv = priv_mod.scan_workspace_privacy
    orig_prov = priv_mod.scan_provenance
    orig_cons = cons_mod.check_consistency

    def _spy_ws_priv(*args: Any, **kwargs: Any) -> dict[str, Any]:
        counts["workspace_privacy"] += 1
        return orig_ws_priv(*args, **kwargs)

    def _spy_prov(*args: Any, **kwargs: Any) -> dict[str, Any]:
        counts["provenance_privacy"] += 1
        return orig_prov(*args, **kwargs)

    def _spy_cons(*args: Any, **kwargs: Any) -> dict[str, Any]:
        counts["consistency"] += 1
        return orig_cons(*args, **kwargs)

    monkeypatch.setattr(priv_mod, "scan_workspace_privacy", _spy_ws_priv)
    monkeypatch.setattr(priv_mod, "scan_provenance", _spy_prov)
    monkeypatch.setattr(cg_mod, "scan_workspace_privacy", _spy_ws_priv)
    monkeypatch.setattr(cg_mod, "scan_provenance", _spy_prov)
    monkeypatch.setattr(cons_mod, "check_consistency", _spy_cons)
    monkeypatch.setattr(cg_mod, "check_consistency", _spy_cons)

    for strict_mode in (True, False):
        counts["workspace_privacy"] = 0
        counts["provenance_privacy"] = 0
        counts["consistency"] = 0

        env = audit_workspace(ws.root, strict=strict_mode, allowed_workspace_root=ws.root)
        assert env.data["privacy"]["ok"] is True
        assert counts["workspace_privacy"] == 1, f"strict={strict_mode} ran workspace privacy twice"
        assert counts["provenance_privacy"] == 1, f"strict={strict_mode} ran provenance scan twice"
        assert counts["consistency"] == 1, f"strict={strict_mode} ran consistency scan twice"


def test_mcp_server_reuses_pooled_http_and_cached_retraction_index_with_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _init_sample_workspace(tmp_path, n_sources=2)
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)

    # 1. Pooled AcademicHttpClient reuse + clean close() lifecycle
    seen_clients: list[AcademicHttpClient] = []
    import research_intel.discovery.orchestrator as orch_mod

    orig_search = orch_mod.search_literature

    def _spy_search(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("http") is not None:
            seen_clients.append(kwargs["http"])
        return orig_search(*args, **kwargs)

    monkeypatch.setattr(orch_mod, "search_literature", _spy_search)

    cr_resp = {
        "status": "ok",
        "message": {
            "items": [
                {
                    "DOI": "10.1000/pool.2026.1",
                    "title": ["Pooled Connection Reuse Study"],
                    "author": [{"family": "Can", "given": "Deniz"}],
                    "issued": {"date-parts": [[2026]]},
                    "type": "journal-article",
                }
            ]
        },
    }

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(200, json=cr_resp)
        )
        with ResearchIntelMcpServer(ws.root) as srv:
            env1 = srv.call_tool(
                "discover_sources",
                {"workspace_root": str(ws.root), "query": "pool-a", "providers": ["crossref"]},
            )
            env2 = srv.call_tool(
                "discover_sources",
                {"workspace_root": str(ws.root), "query": "pool-b", "providers": ["crossref"]},
            )
            assert env1.ok is True and env2.ok is True
            assert len(seen_clients) == 2
            assert seen_clients[0] is seen_clients[1]
            assert seen_clients[0]._client.is_closed is False
        # Exiting context manager closes server-owned pooled AcademicHttpClient
        assert seen_clients[0]._client.is_closed is True

    # Externally injected client MUST NOT be closed by server.close()
    raw = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    ext_client = AcademicHttpClient(client=raw)
    try:
        srv_ext = ResearchIntelMcpServer(ws.root, http=ext_client)
        assert srv_ext.get_http_client(ws.root) is ext_client
        srv_ext.close()
        assert raw.is_closed is False
    finally:
        ext_client.close()
        raw.close()

    # 2. Cached RetractionWatchIndex reuse + automatic invalidation on CSV update
    rw_csv = ws.cache_dir / "retraction_watch.csv"
    header = (
        "Record ID,Title,OriginalPaperDOI,RetractionDOI,"
        "RetractionNature,Reason,RetractionDate\n"
    )
    row_other = (
        "101,Unrelated Retracted Work,10.1000/unrelated.999,10.1000/ret.999,"
        "Retraction,Fake data,2025-01-10\n"
    )
    write_text_utf8(rw_csv, header + row_other)

    import research_intel.verify.retraction as rw_mod

    parse_calls = 0
    orig_parse = rw_mod.parse_retraction_watch_csv_file

    def _spy_parse(path: Path | str) -> Any:
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(path)

    monkeypatch.setattr(rw_mod, "parse_retraction_watch_csv_file", _spy_parse)

    with ResearchIntelMcpServer(ws.root) as srv:
        r1 = srv.call_tool("verify_catalog", {"workspace_root": str(ws.root), "offline": True})
        r2 = srv.call_tool("verify_catalog", {"workspace_root": str(ws.root), "offline": True})
        assert r1.ok is True and r2.ok is True
        assert parse_calls == 1, "RetractionWatchIndex should be cached across calls"

        # Update CSV on disk to retract src-w2-0001 (changes size + mtime)
        row_hit = (
            "102,Deterministic Clinical Sensor Calibration Study #1,10.1000/w2.0001,"
            "10.1000/ret.0001,Retraction,Data fabrication,2026-06-01\n"
        )
        write_text_utf8(rw_csv, header + row_other + row_hit)

        r3 = srv.call_tool("verify_catalog", {"workspace_root": str(ws.root), "offline": True})
        assert parse_calls == 2, "RetractionWatchIndex must reload when CSV changes"
        assert r3.ok is False
        assert r3.exit_code == int(ExitCode.GATE_BLOCKED)
        assert "src-w2-0001" in r3.data["retracted_source_ids"]


def test_apps_ui_bounded_tables_and_ext_apps_iframe_handshake(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "large-ui-ws",
        pack_id="tubitak-2209a",
        locale="en",
        title="Bounded UI Large Workspace",
    )
    n_sources = DEFAULT_MAX_TABLE_ROWS + 30
    n_evidence = DEFAULT_MAX_TABLE_ROWS + 20
    n_claims = DEFAULT_MAX_TABLE_ROWS + 15
    n_prov = DEFAULT_MAX_TABLE_ROWS + 25

    ws.save_catalog(SourceCatalog(sources=[_make_source(i) for i in range(1, n_sources + 1)]))

    ev_lines: list[str] = []
    for i in range(1, n_evidence + 1):
        ev = EvidenceUnit(
            evidence_id=f"ev-big-{i:04d}",
            source_id=f"src-w2-{(i % n_sources) + 1:04d}",
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            kind="quote",
            verbatim_quote=f"Evidence quote number {i}.",
            structured_values={"full_text_read": False},
            anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
            anchor_verified=True,
        )
        ev_lines.append(ev.model_dump_json())
    write_text_utf8(ws.evidence_path, "\n".join(ev_lines) + "\n")

    clm_lines: list[str] = []
    for i in range(1, n_claims + 1):
        clm = ClaimRecord(
            claim_id=f"clm-big-{i:04d}",
            statement=f"Claim statement number {i}.",
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            evidence_links=[
                EvidenceLink(
                    evidence_id=f"ev-big-{(i % n_evidence) + 1:04d}",
                    relation="supports",
                    evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
                )
            ],
            entailment=ClaimEntailment(status=EntailmentStatus.SUPPORTED),
        )
        clm_lines.append(clm.model_dump_json())
    write_text_utf8(ws.claims_path, "\n".join(clm_lines) + "\n")

    for i in range(1, n_prov + 1):
        append_jsonl(
            ws.provenance_path,
            {
                "prov_id": f"prov-big-{i:04d}",
                "timestamp": f"2026-12-25T10:{i // 60:02d}:{i % 60:02d}Z",
                "activity_type": "source_verify",
                "tool_name": "ri verify",
                "tool_version": "2.0.0",
                "agent_kind": "deterministic_tool",
                "agent_id": "ri-cli",
                "llm_involved": False,
                "disclosure_category": "none",
                "human_verified": False,
                "summary_note": f"Event {i}",
            },
        )

    rendered = render_evidence_explorer_html(ws.root, allowed_workspace_root=ws.root)

    # Strictly capped at DEFAULT_MAX_TABLE_ROWS (250) DOM rows per section!
    assert rendered.count('<tr class="source-row"') == DEFAULT_MAX_TABLE_ROWS
    assert rendered.count('<tr class="evidence-row"') == DEFAULT_MAX_TABLE_ROWS
    assert rendered.count('<tr class="claim-row"') == DEFAULT_MAX_TABLE_ROWS
    assert rendered.count('<li class="timeline-item"') == DEFAULT_MAX_TABLE_ROWS

    # Truncation notices emitted for all 4 capped sections
    for section in ("sources", "evidence", "claims", "provenance"):
        assert f'data-section="{section}"' in rendered
    assert "truncation-notice" in rendered

    # Embedded summary preserves TRUE total counts + render_limits metadata
    start = rendered.index('<script type="application/json" id="ri-explorer-data">')
    json_start = rendered.index(">", start) + 1
    json_end = rendered.index("</script>", json_start)
    embedded = json.loads(rendered[json_start:json_end])
    assert embedded["counts"]["sources"] == n_sources
    assert embedded["counts"]["evidence_units"] == n_evidence
    assert embedded["counts"]["claims"] == n_claims
    assert embedded["counts"]["provenance_events"] == n_prov
    assert embedded["render_limits"]["max_rows_per_section"] == DEFAULT_MAX_TABLE_ROWS
    assert all(embedded["render_limits"]["truncated"].values())

    # MCP Apps ext-apps iframe handshake & strict security invariants
    assert '"ui/initialize"' in rendered
    assert '"ui/notifications/initialized"' in rendered
    assert '"ui/notifications/host-context-changed"' in rendered
    assert '"ui/notifications/tool-result"' in rendered
    assert '"ui/resource-teardown"' in rendered
    assert "innerHTML" not in rendered
    assert "http://" not in rendered
    assert "https://" not in rendered


def test_mcp_tools_defers_heavy_imports_on_cold_start() -> None:
    """Verify openpyxl, python-docx, and obsidian are NOT eagerly loaded on MCP import."""
    code = (
        "import sys; "
        "import research_intel.mcp.tools; "
        "import research_intel.mcp.protocol; "
        "import research_intel.mcp.mcp_server; "
        "forbidden = ['openpyxl', 'docx', 'research_intel.interop.obsidian', "
        "'research_intel.export.xlsx_matrix', 'research_intel.index.semantic_vec']; "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "assert not loaded, f'Eagerly loaded heavy modules: {loaded}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
