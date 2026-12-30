"""Comprehensive offline tests for the Thin Dual-Surface MCP 2026-07-28 Server (ADR-006).

Covers:
- Mandatory ``server/discover`` RPC (``protocolVersion == "2026-07-28"``, 5 tools, ``ttlMs``,
  ``cacheScope == "private"``, MCP Apps UI resource).
- Stateless ``_meta`` propagation on every RPC without any stateful handshake.
- Explicit rejection (``-32601``) of deprecated MCP 2026-07-28 primitives
  (``roots/list``, ``sampling/createMessage``, ``logging/setLevel``).
- Exact CLI vs MCP output parity across all 5 coarse-grained tools (100% offline via ``respx``).
- Fail-closed Path-Traversal & Workspace Boundary Lock (``..``, ``C:\\Windows\\System32``,
  ``/etc/passwd``, UNC, null bytes, sibling workspace escape, escaping ``out_rel_path``,
  and symlink escape) across tools and ``resources/read``.
- ``elicitation/create`` structured Form-mode confirmation payload helper & RPC.
- Stdio transport in-memory round-trip + zero-sandbox ``stderr`` trust-boundary warning
  with zero ``stdout`` corruption.
- Streamable HTTP ``POST /mcp`` with OAuth 2.1 Bearer ``401`` challenge, constant-time
  verification, ``200`` authenticated round-trip, query-token rejection, and legacy SSE ``405``.
- ``ri mcp discover``, ``ri mcp call --input/--stdin``, ``ri mcp serve``, and
  ``ri mcp generate-configs`` CLI round-trips.
"""

from __future__ import annotations

import io
import json
import os
import socket
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json, write_text_utf8
from research_intel.core.provenance import record_event
from research_intel.core.workspace import Workspace
from research_intel.discovery.http_client import AcademicHttpClient
from research_intel.knowledge.store import record_claim, record_evidence
from research_intel.mcp import (
    DEFAULT_AUTH_TOKEN_ENV,
    DEFAULT_CACHE_SCOPE,
    DEFAULT_DISCOVER_TTL_MS,
    DEFAULT_UI_RESOURCE_MIME,
    DEFAULT_UI_RESOURCE_URI,
    MCP_PROTOCOL_VERSION,
    STDIO_TRUST_WARNING_PREFIX,
    TOOL_NAMES,
    ResearchIntelMcpServer,
    WorkspaceBoundaryError,
    build_confirmation_elicitation,
    build_form_elicitation,
    create_streamable_http_app,
    resolve_confined_output_path,
    serve_stdio,
    validate_workspace_path,
)
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.claims import ClaimEntailment, EntailmentStatus
from research_intel.schemas.common import (
    CliEnvelope,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
)


def _make_verified_source(
    source_id: str,
    citekey: str,
    title: str,
    doi: str,
    *,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    abstract: str | None = None,
    retracted: bool = False,
) -> SourceRecord:
    files = (
        SourceFiles(
            local_pdf_path="sources/pdfs/sample.pdf",
            pdf_sha256="a" * 64,
            ingest_method="manual_hitl_upload",
        )
        if tier == EvidenceTier.L1_FULLTEXT_SPAN
        else SourceFiles(ingest_method="abstract_only")
    )
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family="Yılmaz", given="Ayşe")],
            issued=CslIssued(date_parts=[[2025]]),
            container_title="Journal of Deterministic Research",
            DOI=doi,
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(doi=doi),
        files=files,
        evidence_tier=EvidenceTier.RETRACTED_BLOCKED if retracted else tier,
        lifecycle_status="blocked_retracted" if retracted else "full_text_parsed",
        verification=SourceVerification(
            status=(
                VerificationStatus.RETRACTED_BLOCKED
                if retracted
                else VerificationStatus.VERIFIED
            ),
            retraction_status="retracted" if retracted else "clean",
            retraction_reason="Fabricated figures" if retracted else None,
            vor_status="vor",
            sources_consulted=["crossref"],
        ),
    )


def _build_populated_workspace(tmp_path: Path, name: str = "demo-ws") -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / name,
        pack_id="tubitak-2209a",
        locale="tr",
        title="İstanbul İklim ve Işık Çalışması",
    )
    catalog = ws.load_catalog()
    src_l1 = _make_verified_source(
        "src-yilmaz-2025",
        "yilmaz2025",
        "İstanbul Kentsel Işık Kirliliği ve Sensör Kalibrasyonu",
        "10.1000/jdr.2025.001",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
        abstract="İstanbul bölgesinde saha çalışması ve sensör kalibrasyonu sonuçları.",
    )
    src_l2 = _make_verified_source(
        "src-kaya-2024",
        "kaya2024",
        "Deterministic Verification Pipelines in Academic Workflows",
        "10.1000/jdr.2024.002",
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
        abstract="Abstract-only overview of reproducible verification workflows.",
    )
    catalog.upsert(src_l1)
    catalog.upsert(src_l2)
    ws.save_catalog(catalog)

    record_evidence(
        ws,
        {
            "evidence_id": "ev-calib-001",
            "source_id": "src-yilmaz-2025",
            "evidence_tier": "L1_FULLTEXT_SPAN",
            "kind": "metric",
            "verbatim_quote": (
                "Kalibrasyon sonrası İstanbul sensör hatası %2.4 seviyesine düşmüştür."
            ),
            "anchor": {
                "parser_engine": "pypdfium2",
                "page_no": 4,
                "section_path": "Results",
                "char_start": 100,
                "char_end": 168,
                "anchor_status": "exact_match",
            },
            "anchor_verified": True,
            "data_origin": "literature_extracted",
            "structured_values": {"error_pct": 2.4},
        },
    )
    record_claim(
        ws,
        {
            "claim_id": "clm-calib-001",
            "statement": "Sensör kalibrasyonu sonrasında ölçüm hatası %2.4 düzeyindedir.",
            "modality": "descriptive",
            "strongest_evidence_tier": "L1_FULLTEXT_SPAN",
            "evidence_links": [{"evidence_id": "ev-calib-001", "relation": "supports"}],
            "entailment": ClaimEntailment(
                status=EntailmentStatus.SUPPORTED,
                deterministic_numbers_ok=True,
                tier_overclaim_ok=True,
                rationale="Direct match to anchored L1 evidence ev-calib-001.",
            ).model_dump(mode="json"),
        },
    )
    record_event(
        ws,
        activity_type="language_edit",
        tool_name="ri-test",
        agent_kind="llm_model",
        agent_id="claude-sonnet",
        host_platform="claude_code",
        model_id="claude-sonnet-4-6",
        llm_involved=True,
        disclosure_category="language_editing",
        human_verified=True,
        summary_note="Human-reviewed Turkish abstract copyediting.",
    )
    return ws


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    assert captured.out.strip(), f"Expected JSON stdout for {argv}; stderr={captured.err}"
    return code, json.loads(captured.out)


# ---------------------------------------------------------------------------
# 1. Protocol Core: server/discover, stateless _meta, deprecated rejection
# ---------------------------------------------------------------------------


def test_server_discover_and_stateless_meta_propagation(tmp_path: Path) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    # Zero stateful handshake: invoke server/discover immediately on a brand-new server
    resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "server/discover",
            "params": {
                "_meta": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "clientCapabilities": {"elicitation": {"form": True}},
                    "requestId": "req-discover-1",
                    "progressToken": "prog-9",
                }
            },
        }
    )
    assert resp is not None
    assert resp["jsonrpc"] == "2.0"
    assert resp["id"] == 1
    assert "error" not in resp

    result = resp["result"]
    assert result["protocolVersion"] == "2026-07-28"
    assert result["serverInfo"]["name"] == "research-intel"
    assert result["ttlMs"] == DEFAULT_DISCOVER_TTL_MS
    assert result["cacheScope"] == DEFAULT_CACHE_SCOPE == "private"
    assert "tools" in result["capabilities"]
    assert "resources" in result["capabilities"]
    assert result["capabilities"]["elicitation"]["form"] is True

    tool_names = [t["name"] for t in result["tools"]]
    assert tool_names == list(TOOL_NAMES)
    assert len(tool_names) == 5

    resources = result["resources"]
    assert any(
        r["uri"] == DEFAULT_UI_RESOURCE_URI and r["mimeType"] == DEFAULT_UI_RESOURCE_MIME
        for r in resources
    )

    meta = result["_meta"]
    assert meta["protocolVersion"] == "2026-07-28"
    assert meta["stateless"] is True
    assert meta["clientProtocolVersion"] == "2026-07-28"
    assert meta["clientCapabilities"] == {"elicitation": {"form": True}}
    assert meta["requestId"] == "req-discover-1"
    assert meta["progressToken"] == "prog-9"


@pytest.mark.parametrize(
    "deprecated_method",
    ["roots/list", "sampling/createMessage", "logging/setLevel"],
)
def test_deprecated_mcp_2026_07_28_primitives_rejected(
    tmp_path: Path,
    deprecated_method: str,
) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": f"dep-{deprecated_method}",
            "method": deprecated_method,
            "params": {},
        }
    )
    assert resp is not None
    assert "error" in resp
    err = resp["error"]
    assert err["code"] == -32601
    assert "deprecated" in err["message"].lower()
    assert "2026-07-28" in err["message"]
    assert "ADR-006" in err["message"]
    assert err["data"]["deprecatedIn"] == "2026-07-28"
    assert err["data"]["method"] == deprecated_method


def test_resources_list_and_read_evidence_explorer(tmp_path: Path) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    list_resp = server.handle_request({"jsonrpc": "2.0", "id": 10, "method": "resources/list"})
    assert list_resp is not None
    uris = [r["uri"] for r in list_resp["result"]["resources"]]
    assert DEFAULT_UI_RESOURCE_URI in uris

    read_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "resources/read",
            "params": {
                "uri": DEFAULT_UI_RESOURCE_URI,
                "workspace_root": str(ws.root),
            },
        }
    )
    assert read_resp is not None
    assert "error" not in read_resp
    contents = read_resp["result"]["contents"]
    assert len(contents) == 1
    assert contents[0]["uri"] == DEFAULT_UI_RESOURCE_URI
    assert contents[0]["mimeType"] == "text/html;profile=mcp-app"
    assert "<html" in contents[0]["text"].lower()


def test_elicitation_create_form_mode_helper_and_rpc(tmp_path: Path) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    helper_payload = build_confirmation_elicitation(
        "allow_retracted_as_subject",
        "Confirm including retracted source strictly as a meta-research subject.",
        require_rationale=True,
    )
    assert helper_payload["mode"] == "form"
    assert helper_payload["requestedSchema"]["required"] == ["confirmed", "rationale"]

    custom = build_form_elicitation(
        "Specify export approval details",
        {
            "confirmed": {"type": "boolean"},
            "reviewer": {"type": "string", "minLength": 2},
        },
        required=["confirmed"],
        title="Export Approval",
    )
    assert custom["requestedSchema"]["title"] == "Export Approval"

    # Reject non-primitive nested schemas in Form-mode elicitation
    with pytest.raises(ValueError, match="unsupported type"):
        build_form_elicitation("bad", {"nested": {"type": "object"}})

    rpc_ok = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "elicitation/create",
            "params": {
                "mode": "form",
                "action": "save_catalog",
                "message": "Approve persisting 5 discovered records into catalog.json?",
                "_meta": {"protocolVersion": MCP_PROTOCOL_VERSION},
            },
        }
    )
    assert rpc_ok is not None
    assert rpc_ok["result"]["mode"] == "form"
    assert rpc_ok["result"]["status"] == "pending_client_confirmation"
    assert "confirmed" in rpc_ok["result"]["requestedSchema"]["properties"]

    rpc_bad_mode = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "elicitation/create",
            "params": {"mode": "url", "message": "Redirect"},
        }
    )
    assert rpc_bad_mode is not None
    assert rpc_bad_mode["error"]["code"] == -32602


# ---------------------------------------------------------------------------
# 2. All 5 Dual-Surface Tools + CLI vs MCP Output Parity (100% offline)
# ---------------------------------------------------------------------------


def test_parity_discover_sources_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _build_populated_workspace(tmp_path)
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)

    crossref_payload = {
        "status": "ok",
        "message": {
            "items": [
                {
                    "DOI": "10.1000/mock.2026.101",
                    "title": ["Offline Reproducible Calibration Study"],
                    "author": [{"family": "Demir", "given": "Deniz"}],
                    "issued": {"date-parts": [[2026]]},
                    "container-title": ["Open Calibration Letters"],
                    "type": "journal-article",
                }
            ]
        },
    }

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(200, json=crossref_payload)
        )

        # CLI invocation
        cli_code, cli_env = _run_cli_json(
            capsys,
            [
                "discover",
                "search",
                "calibration",
                "--providers",
                "crossref",
                "--limit",
                "5",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )

        # MCP invocation via JSON-RPC tools/call
        server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)
        rpc_resp = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "disc-1",
                "method": "tools/call",
                "params": {
                    "name": "discover_sources",
                    "arguments": {
                        "workspace_root": str(ws.root),
                        "query": "calibration",
                        "providers": ["crossref"],
                        "limit": 5,
                        "save": False,
                    },
                },
            }
        )

    assert rpc_resp is not None
    mcp_env = rpc_resp["result"]["structuredContent"]
    validated = CliEnvelope.model_validate(mcp_env)
    assert rpc_resp["result"]["isError"] is False
    assert cli_code == int(ExitCode.OK)
    assert validated.ok == cli_env["ok"] is True
    assert validated.exit_code == cli_env["exit_code"] == 0
    assert validated.data["query"] == cli_env["data"]["query"] == "calibration"
    assert validated.data["count"] == cli_env["data"]["count"] == 1
    assert validated.data["candidates"][0]["identifiers"]["doi"] == "10.1000/mock.2026.101"
    assert (
        validated.data["candidates"][0]["csl"]["title"]
        == cli_env["data"]["candidates"][0]["csl"]["title"]
    )


def test_parity_verify_catalog_and_single_source_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _build_populated_workspace(tmp_path)
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)

    # 1. Full catalog offline verification parity
    cli_code, cli_env = _run_cli_json(
        capsys,
        ["verify", "catalog", "--offline", "--workspace", str(ws.root), "--json"],
    )

    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)
    rpc_cat = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "ver-cat",
            "method": "tools/call",
            "params": {
                "name": "verify_catalog",
                "arguments": {"workspace_root": str(ws.root), "offline": True},
            },
        }
    )
    assert rpc_cat is not None
    mcp_cat = rpc_cat["result"]["structuredContent"]
    CliEnvelope.model_validate(mcp_cat)
    assert cli_code == mcp_cat["exit_code"] == int(ExitCode.OK)
    assert mcp_cat["ok"] == cli_env["ok"] is True
    assert mcp_cat["data"] == cli_env["data"]

    # 2. Single source DOI verification parity (100% mocked via respx)
    target_doi = "10.1000/verified.2025.77"
    cr_work = {
        "status": "ok",
        "message": {
            "DOI": target_doi,
            "title": ["Verified Sensor Study"],
            "author": [{"family": "Aydın", "given": "Ece"}],
            "issued": {"date-parts": [[2025]]},
            "container-title": ["Journal of Metrology"],
            "type": "journal-article",
            "abstract": "<jats:p>Verified abstract text.</jats:p>",
        },
    }

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{target_doi}").mock(
            return_value=httpx.Response(200, json=cr_work)
        )
        mock.get(f"https://doi.org/api/handles/{target_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1, "handle": target_doi})
        )
        mock.get(f"https://api.openalex.org/works/doi:{target_doi}").mock(
            return_value=httpx.Response(404, json={"error": "not found"})
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(200, json={"resultList": {"result": []}})
        )

        src_cli_code, src_cli_env = _run_cli_json(
            capsys,
            [
                "verify",
                "source",
                "--doi",
                target_doi,
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        rpc_src = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "ver-src",
                "method": "tools/call",
                "params": {
                    "name": "verify_catalog",
                    "arguments": {"workspace_root": str(ws.root), "doi": target_doi},
                },
            }
        )

    assert rpc_src is not None
    mcp_src = rpc_src["result"]["structuredContent"]
    assert src_cli_code == mcp_src["exit_code"] == int(ExitCode.OK)
    assert mcp_src["data"]["source_id"] == src_cli_env["data"]["source_id"]
    assert mcp_src["data"]["evidence_tier"] == src_cli_env["data"]["evidence_tier"]
    assert mcp_src["data"]["verification_status"] == src_cli_env["data"]["verification_status"]

    # 3. Fail-closed RETRACTED_BLOCKED parity (exit 4)
    cat = ws.load_catalog()
    cat.upsert(
        _make_verified_source(
            "src-bad-2020",
            "bad2020",
            "Retracted Paper",
            "10.1000/bad.2020.999",
            retracted=True,
        )
    )
    ws.save_catalog(cat)

    ret_cli_code, ret_cli_env = _run_cli_json(
        capsys,
        ["verify", "catalog", "--offline", "--workspace", str(ws.root), "--json"],
    )
    rpc_ret = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "ver-ret",
            "method": "tools/call",
            "params": {
                "name": "verify_catalog",
                "arguments": {"workspace_root": str(ws.root), "offline": True},
            },
        }
    )
    assert rpc_ret is not None
    mcp_ret = rpc_ret["result"]["structuredContent"]
    assert rpc_ret["result"]["isError"] is True
    assert ret_cli_code == mcp_ret["exit_code"] == int(ExitCode.GATE_BLOCKED) == 4
    assert mcp_ret["ok"] == ret_cli_env["ok"] is False
    assert mcp_ret["data"]["retracted_source_ids"] == ["src-bad-2020"]


def test_parity_query_evidence_mem_fts_hybrid_auto(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    # mem mode vs `ri search`
    cli_code, cli_mem = _run_cli_json(
        capsys,
        ["search", "İstanbul", "--limit", "10", "--workspace", str(ws.root), "--json"],
    )
    rpc_mem = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "q-mem",
            "method": "tools/call",
            "params": {
                "name": "query_evidence",
                "arguments": {
                    "workspace_root": str(ws.root),
                    "query": "İstanbul",
                    "mode": "mem",
                    "limit": 10,
                },
            },
        }
    )
    assert rpc_mem is not None
    mcp_mem = rpc_mem["result"]["structuredContent"]
    assert cli_code == mcp_mem["exit_code"] == 0
    assert mcp_mem["data"]["count"] == cli_mem["data"]["count"] >= 2
    assert mcp_mem["data"]["hits"] == cli_mem["data"]["hits"]

    # fts mode vs `ri index query`
    cli_fts_code, cli_fts = _run_cli_json(
        capsys,
        ["index", "query", "kalibrasyon", "--limit", "10", "--workspace", str(ws.root), "--json"],
    )
    rpc_fts = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "q-fts",
            "method": "tools/call",
            "params": {
                "name": "query_evidence",
                "arguments": {
                    "workspace_root": str(ws.root),
                    "query": "kalibrasyon",
                    "mode": "fts",
                    "limit": 10,
                },
            },
        }
    )
    assert rpc_fts is not None
    mcp_fts = rpc_fts["result"]["structuredContent"]
    assert cli_fts_code == mcp_fts["exit_code"] == 0
    assert mcp_fts["data"] == cli_fts["data"]

    # hybrid mode vs `ri index query --semantic` (graceful FTS5 fallback warning)
    cli_hyb_code, cli_hyb = _run_cli_json(
        capsys,
        [
            "index",
            "query",
            "kalibrasyon",
            "--semantic",
            "--limit",
            "10",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    rpc_hyb = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "q-hyb",
            "method": "tools/call",
            "params": {
                "name": "query_evidence",
                "arguments": {
                    "workspace_root": str(ws.root),
                    "query": "kalibrasyon",
                    "mode": "hybrid",
                    "limit": 10,
                },
            },
        }
    )
    assert rpc_hyb is not None
    mcp_hyb = rpc_hyb["result"]["structuredContent"]
    assert cli_hyb_code == mcp_hyb["exit_code"] == 0
    assert mcp_hyb["data"] == cli_hyb["data"]
    assert mcp_hyb["warnings"] == cli_hyb["warnings"]

    # auto mode uses FTS5 once .research/index.db exists
    rpc_auto = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "q-auto",
            "method": "tools/call",
            "params": {
                "name": "query_evidence",
                "arguments": {
                    "workspace_root": str(ws.root),
                    "query": "kalibrasyon",
                    "mode": "auto",
                    "limit": 10,
                },
            },
        }
    )
    assert rpc_auto is not None
    assert rpc_auto["result"]["structuredContent"]["data"]["mode"] == "fts5_only"


def test_parity_audit_workspace_gates_and_privacy(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    cli_code, cli_gates = _run_cli_json(
        capsys,
        ["check", "gates", "--workspace", str(ws.root), "--json"],
    )
    _, cli_priv = _run_cli_json(
        capsys,
        ["check", "privacy", "--workspace", str(ws.root), "--json"],
    )

    rpc_audit = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "aud-1",
            "method": "tools/call",
            "params": {
                "name": "audit_workspace",
                "arguments": {"workspace_root": str(ws.root), "strict": False},
            },
        }
    )
    assert rpc_audit is not None
    mcp_audit = rpc_audit["result"]["structuredContent"]
    CliEnvelope.model_validate(mcp_audit)

    assert mcp_audit["ok"] == (cli_gates["ok"] and cli_priv["ok"])
    assert mcp_audit["exit_code"] == cli_code
    assert mcp_audit["capability_gates"] == cli_gates["capability_gates"]
    assert mcp_audit["data"]["gates"] == cli_gates["data"]["gates"]
    assert mcp_audit["data"]["counters"] == cli_gates["data"]["counters"]
    assert mcp_audit["data"]["privacy"]["ok"] == cli_priv["data"]["ok"] is True

    # Introduce a leaked API key into outputs/ and confirm audit_workspace fails closed
    write_text_utf8(ws.outputs_dir / "leaked.md", "OPENALEX_API_KEY=secret_live_key_1234567890\n")
    rpc_leak = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "aud-leak",
            "method": "tools/call",
            "params": {
                "name": "audit_workspace",
                "arguments": {"workspace_root": str(ws.root)},
            },
        }
    )
    assert rpc_leak is not None
    mcp_leak = rpc_leak["result"]["structuredContent"]
    assert mcp_leak["ok"] is False
    assert mcp_leak["exit_code"] == int(ExitCode.GATE_BLOCKED)
    assert mcp_leak["data"]["privacy"]["ok"] is False


def test_parity_export_artifact_all_six_formats(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    # 1. ai-disclosure parity
    _, cli_disc = _run_cli_json(
        capsys,
        [
            "export",
            "ai-disclosure",
            "--format",
            "tubitak-uyz",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    mcp_disc = server.call_tool(
        "export_artifact",
        {
            "workspace_root": str(ws.root),
            "format": "ai-disclosure",
            "disclosure_format": "tubitak-uyz",
            "out_rel_path": "outputs/uyz-beyani.md",
        },
    ).model_dump(mode="json")
    assert mcp_disc["ok"] is True
    assert mcp_disc["data"]["content"] == cli_disc["data"]["content"]
    assert (ws.root / "outputs" / "uyz-beyani.md").is_file()

    # 2. prov-jsonld parity
    _, cli_prov = _run_cli_json(
        capsys,
        ["export", "prov-jsonld", "--workspace", str(ws.root), "--json"],
    )
    mcp_prov = server.call_tool(
        "export_artifact",
        {
            "workspace_root": str(ws.root),
            "format": "prov-jsonld",
            "out_rel_path": "outputs/prov.jsonld",
        },
    ).model_dump(mode="json")
    assert mcp_prov["ok"] is True
    assert mcp_prov["data"]["node_count"] == cli_prov["data"]["node_count"]
    assert mcp_prov["data"]["jsonld"] == cli_prov["data"]["jsonld"]
    assert (ws.root / "outputs" / "prov.jsonld").is_file()

    # 3. bib parity
    _, cli_bib = _run_cli_json(
        capsys,
        ["export", "bib", "--workspace", str(ws.root), "--json"],
    )
    mcp_bib = server.call_tool(
        "export_artifact",
        {
            "workspace_root": str(ws.root),
            "format": "bib",
            "out_rel_path": "outputs/custom.bib",
        },
    ).model_dump(mode="json")
    assert mcp_bib["ok"] is True
    assert mcp_bib["data"]["entries_count"] == cli_bib["data"]["entries_count"] == 2
    assert mcp_bib["data"]["sha256"] == cli_bib["data"]["sha256"]

    # 4. csl parity
    _, cli_csl = _run_cli_json(
        capsys,
        ["export", "csl", "--workspace", str(ws.root), "--json"],
    )
    mcp_csl = server.call_tool(
        "export_artifact",
        {
            "workspace_root": str(ws.root),
            "format": "csl",
            "out_rel_path": "outputs/custom.csl.json",
        },
    ).model_dump(mode="json")
    assert mcp_csl["ok"] is True
    assert mcp_csl["data"]["entries_count"] == cli_csl["data"]["entries_count"] == 2
    assert mcp_csl["data"]["sha256"] == cli_csl["data"]["sha256"]

    # 5. xlsx parity
    mcp_xlsx = server.call_tool(
        "export_artifact",
        {
            "workspace_root": str(ws.root),
            "format": "xlsx",
            "out_rel_path": "outputs/matrix.xlsx",
        },
    ).model_dump(mode="json")
    assert mcp_xlsx["ok"] is True
    assert mcp_xlsx["data"]["sources_count"] == 2
    assert mcp_xlsx["data"]["evidence_count"] == 1
    assert (ws.root / "outputs" / "matrix.xlsx").is_file()

    # 6. obsidian parity
    mcp_obs = server.call_tool(
        "export_artifact",
        {
            "workspace_root": str(ws.root),
            "format": "obsidian",
            "out_rel_path": "outputs/obsidian-mcp",
        },
    ).model_dump(mode="json")
    assert mcp_obs["ok"] is True
    assert mcp_obs["data"]["sources_exported"] == 2
    assert mcp_obs["data"]["evidence_exported"] == 1
    assert mcp_obs["data"]["claims_exported"] == 1
    assert (ws.root / "outputs" / "obsidian-mcp").is_dir()


# ---------------------------------------------------------------------------
# 3. Path-Traversal & Workspace Boundary Lock Attacks (100% Blocked)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "attack_ws_path",
    [
        "../outside",
        "..\\outside",
        "subdir/../../outside",
        "C:\\Windows\\System32",
        "/etc/passwd",
        "\\\\evil-server\\share\\workspace",
        "//evil-server/share/workspace",
        "valid\x00escape",
    ],
)
def test_path_traversal_workspace_root_blocked_across_tools(
    tmp_path: Path,
    attack_ws_path: str,
) -> None:
    ws = _build_populated_workspace(tmp_path, name="pinned-ws")
    # Also create a valid sibling workspace that MUST remain unreachable
    _build_populated_workspace(tmp_path, name="outside")
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    for tool_name, base_args in (
        ("discover_sources", {"query": "test"}),
        ("verify_catalog", {"offline": True}),
        ("query_evidence", {"query": "test", "mode": "mem"}),
        ("audit_workspace", {}),
        ("export_artifact", {"format": "ai-disclosure"}),
    ):
        rpc = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": f"atk-{tool_name}",
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": {"workspace_root": attack_ws_path, **base_args},
                },
            }
        )
        assert rpc is not None
        res = rpc["result"]
        assert res["isError"] is True
        env = res["structuredContent"]
        assert env["ok"] is False
        assert env["exit_code"] == int(ExitCode.GATE_BLOCKED)
        assert env["errors"][0]["code"] == "WORKSPACE_BOUNDARY_VIOLATION"

    # resources/read also blocks traversal
    res_atk = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "res-atk",
            "method": "resources/read",
            "params": {
                "uri": DEFAULT_UI_RESOURCE_URI,
                "workspace_root": attack_ws_path,
            },
        }
    )
    assert res_atk is not None
    assert res_atk["error"]["code"] == -32602
    assert res_atk["error"]["data"]["code"] == "WORKSPACE_BOUNDARY_VIOLATION"


def test_sibling_absolute_workspace_escape_blocked(tmp_path: Path) -> None:
    ws_pinned = _build_populated_workspace(tmp_path, name="pinned")
    ws_sibling = _build_populated_workspace(tmp_path, name="sibling-secret")
    server = ResearchIntelMcpServer(allowed_workspace_root=ws_pinned.root)

    env = server.call_tool("audit_workspace", {"workspace_root": str(ws_sibling.root)})
    assert env.ok is False
    assert env.exit_code == int(ExitCode.GATE_BLOCKED)
    assert env.errors[0].code == "WORKSPACE_BOUNDARY_VIOLATION"


@pytest.mark.parametrize(
    "bad_out_path",
    [
        "../escape.md",
        "..\\escape.md",
        "outputs/../../escape.bib",
        "C:\\Windows\\Temp\\pwn.md",
        "C:relative-drive.md",
        "/tmp/pwn.md",
        "\\Windows\\System32\\pwn.md",
        "\\\\evil\\share\\pwn.md",
        "outputs/bad\x00.md",
    ],
)
def test_export_artifact_escaping_out_rel_path_blocked(
    tmp_path: Path,
    bad_out_path: str,
) -> None:
    ws = _build_populated_workspace(tmp_path, name="confined-ws")
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    env = server.call_tool(
        "export_artifact",
        {
            "workspace_root": str(ws.root),
            "format": "ai-disclosure",
            "out_rel_path": bad_out_path,
        },
    )
    assert env.ok is False
    assert env.exit_code == int(ExitCode.GATE_BLOCKED)
    assert env.errors[0].code == "WORKSPACE_BOUNDARY_VIOLATION"
    assert not (tmp_path / "escape.md").exists()
    assert not (tmp_path / "escape.bib").exists()


def test_symlink_escape_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _build_populated_workspace(tmp_path, name="ws-root")
    outside_dir = tmp_path / "outside-target"
    outside_dir.mkdir()

    # 1. Real filesystem symlink test when OS privileges allow creating symlinks
    link_path = ws.outputs_dir / "escape-link"
    created_real_symlink = False
    try:
        os.symlink(outside_dir, link_path, target_is_directory=True)
        created_real_symlink = True
    except OSError:
        created_real_symlink = False

    if created_real_symlink:
        with pytest.raises(WorkspaceBoundaryError):
            resolve_confined_output_path(
                ws.root,
                "outputs/escape-link/pwn.md",
                allowed_workspace_root=ws.root,
            )
        with pytest.raises(WorkspaceBoundaryError):
            validate_workspace_path(
                str(link_path),
                allowed_workspace_root=ws.root,
            )

    # 2. Deterministic resolution-mock test so symlink escape guard is ALWAYS exercised on Win11
    real_resolve = Path.resolve

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "sym-escape.md":
            return real_resolve(outside_dir / "sym-escape.md", strict=strict)
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)
    with pytest.raises(WorkspaceBoundaryError):
        resolve_confined_output_path(
            ws.root,
            "outputs/sym-escape.md",
            allowed_workspace_root=ws.root,
        )


# ---------------------------------------------------------------------------
# 4. Stdio Transport: in-memory round-trip + stderr trust-boundary warning
# ---------------------------------------------------------------------------


def test_stdio_transport_round_trip_and_stderr_warning(tmp_path: Path) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    frames = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "server/discover"}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),  # no reply
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "query_evidence",
                    "arguments": {"query": "İstanbul", "mode": "mem", "limit": 5},
                },
            }
        ),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "roots/list"}),
        "{not valid json",
    ]
    in_buf = io.StringIO("\n".join(frames) + "\n")
    out_buf = io.StringIO()
    err_buf = io.StringIO()

    rc = serve_stdio(server, stdin=in_buf, stdout=out_buf, stderr=err_buf)
    assert rc == 0

    # Trust-boundary warning emitted strictly to stderr (NEVER stdout)
    err_text = err_buf.getvalue()
    assert STDIO_TRUST_WARNING_PREFIX in err_text
    assert str(ws.root) in err_text
    assert "NO process sandbox" in err_text

    # Every line on stdout must be pure valid JSON-RPC 2.0
    out_lines = [line for line in out_buf.getvalue().splitlines() if line.strip()]
    assert len(out_lines) == 4  # discover, tools/call, roots/list error, parse error
    parsed = [json.loads(line) for line in out_lines]

    assert parsed[0]["id"] == 1
    assert parsed[0]["result"]["protocolVersion"] == "2026-07-28"

    assert parsed[1]["id"] == 2
    assert parsed[1]["result"]["structuredContent"]["ok"] is True
    assert parsed[1]["result"]["structuredContent"]["data"]["count"] >= 2

    assert parsed[2]["id"] == 3
    assert parsed[2]["error"]["code"] == -32601

    assert parsed[3]["id"] is None
    assert parsed[3]["error"]["code"] == -32700


# ---------------------------------------------------------------------------
# 5. Streamable HTTP Transport: POST /mcp + OAuth 2.1 Bearer + Zero SSE
# ---------------------------------------------------------------------------


def _http_request(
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


def test_streamable_http_oauth21_bearer_and_zero_sse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _build_populated_workspace(tmp_path)
    secret_token = "ri-oauth21-super-secret-token-998877"
    monkeypatch.setenv(DEFAULT_AUTH_TOKEN_ENV, secret_token)

    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)
    httpd = create_streamable_http_app(
        server,
        host="127.0.0.1",
        port=0,
        require_auth=True,
        auth_token_env=DEFAULT_AUTH_TOKEN_ENV,
    )
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"

    thread = threading.Thread(
        target=httpd.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        discover_req = {"jsonrpc": "2.0", "id": "http-1", "method": "server/discover"}

        # 1. Missing Authorization -> 401 + WWW-Authenticate: Bearer realm="research-intel"
        status, hdrs, payload = _http_request(f"{base_url}/mcp", body=discover_req)
        assert status == 401
        assert 'Bearer realm="research-intel"' in hdrs["www-authenticate"]
        assert payload["error"] == "unauthorized"

        # 2. Invalid Bearer token -> 401
        status, hdrs, payload = _http_request(
            f"{base_url}/mcp",
            body=discover_req,
            headers={"Authorization": "Bearer wrong-token-value"},
        )
        assert status == 401
        assert "invalid_token" in hdrs["www-authenticate"]

        # 3. Query-string token prohibited by OAuth 2.1 -> 401 even with valid token
        status, hdrs, _ = _http_request(
            f"{base_url}/mcp?access_token={secret_token}",
            body=discover_req,
            headers={"Authorization": f"Bearer {secret_token}"},
        )
        assert status == 401

        # 4. Valid Bearer token -> 200 application/json JSON-RPC 2.0
        status, hdrs, payload = _http_request(
            f"{base_url}/mcp",
            body=discover_req,
            headers={"Authorization": f"Bearer {secret_token}"},
        )
        assert status == 200
        assert hdrs["content-type"].startswith("application/json")
        assert hdrs["mcp-protocol-version"] == "2026-07-28"
        assert payload["result"]["protocolVersion"] == "2026-07-28"
        assert len(payload["result"]["tools"]) == 5

        # 5. Authenticated tools/call round-trip
        status, _, call_payload = _http_request(
            f"{base_url}/mcp",
            body={
                "jsonrpc": "2.0",
                "id": "http-2",
                "method": "tools/call",
                "params": {
                    "name": "export_artifact",
                    "arguments": {
                        "workspace_root": str(ws.root),
                        "format": "ai-disclosure",
                        "disclosure_format": "ieee",
                    },
                },
            },
            headers={"Authorization": f"Bearer {secret_token}"},
        )
        assert status == 200
        assert call_payload["result"]["structuredContent"]["ok"] is True
        assert "IEEE" in call_payload["result"]["structuredContent"]["data"]["content"]

        # 6. Legacy 2024-11-05 SSE endpoints explicitly rejected with 405
        for sse_path in ("/sse", "/mcp"):
            status, hdrs, sse_payload = _http_request(
                f"{base_url}{sse_path}",
                method="GET",
                headers={"Accept": "text/event-stream"},
            )
            assert status == 405
            assert hdrs.get("allow") == "POST"
            assert "SSE" in sse_payload["message"]

        # 7. Unset env token fails closed (never bypasses require_auth)
        monkeypatch.delenv(DEFAULT_AUTH_TOKEN_ENV, raising=False)
        status, _, _ = _http_request(
            f"{base_url}/mcp",
            body=discover_req,
            headers={"Authorization": f"Bearer {secret_token}"},
        )
        assert status == 401
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------------------
# 6. CLI `ri mcp` Tests: discover, call (--input / --stdin), serve, generate-configs
# ---------------------------------------------------------------------------


def test_cli_mcp_discover_and_call_input_and_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _build_populated_workspace(tmp_path)

    # `ri mcp discover --json`
    code, env = _run_cli_json(
        capsys,
        ["mcp", "discover", "--workspace", str(ws.root), "--json"],
    )
    assert code == 0
    assert env["ok"] is True
    assert env["data"]["protocolVersion"] == "2026-07-28"
    assert env["data"]["cacheScope"] == "private"
    assert len(env["data"]["tools"]) == 5

    # `ri mcp discover` (readable human summary table, not raw json.dumps)
    raw_code = cli_main(["mcp", "discover", "--workspace", str(ws.root)])
    human_out = capsys.readouterr().out
    assert raw_code == 0
    assert not human_out.lstrip().startswith("{")
    assert "2026-07-28" in human_out
    assert "private" in human_out
    assert "Tools (5):" in human_out
    assert "discover_sources" in human_out

    # `ri mcp call query_evidence --input <file>`
    args_file = tmp_path / "query_args.json"
    write_json(
        args_file,
        {"workspace_root": str(ws.root), "query": "İstanbul", "mode": "mem", "limit": 5},
    )
    call_code, call_env = _run_cli_json(
        capsys,
        [
            "mcp",
            "call",
            "query_evidence",
            "--input",
            str(args_file),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert call_code == 0
    assert call_env["ok"] is True
    assert call_env["data"]["count"] >= 2

    # `ri mcp call export_artifact --stdin` with traversal attack -> exit 4 blocked
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "workspace_root": str(ws.root),
                    "format": "ai-disclosure",
                    "out_rel_path": "../pwned.md",
                }
            )
        ),
    )
    atk_code, atk_env = _run_cli_json(
        capsys,
        [
            "mcp",
            "call",
            "export_artifact",
            "--stdin",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert atk_code == int(ExitCode.GATE_BLOCKED) == 4
    assert atk_env["ok"] is False
    assert atk_env["errors"][0]["code"] == "WORKSPACE_BOUNDARY_VIOLATION"


def test_cli_mcp_serve_auth_fail_fast_and_generate_configs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _build_populated_workspace(tmp_path)
    monkeypatch.delenv("UNSET_TEST_MCP_TOKEN", raising=False)

    # `ri mcp serve --transport http --require-auth` fails fast if token env is unset
    serve_code, serve_env = _run_cli_json(
        capsys,
        [
            "mcp",
            "serve",
            "--transport",
            "http",
            "--workspace-root",
            str(ws.root),
            "--require-auth",
            "--auth-token-env",
            "UNSET_TEST_MCP_TOKEN",
            "--json",
        ],
    )
    assert serve_code == int(ExitCode.USAGE_ERROR)
    assert serve_env["ok"] is False
    assert serve_env["errors"][0]["code"] == "MISSING_AUTH_TOKEN"

    # `ri mcp generate-configs` delegates to adapters.mcp_configs.generate_mcp_configs
    out_root = tmp_path / "mcp-configs-out"
    out_root.mkdir()
    gen_code, gen_env = _run_cli_json(
        capsys,
        [
            "mcp",
            "generate-configs",
            "--out-root",
            str(out_root),
            "--workspace",
            str(ws.root),
            "--transport",
            "stdio",
            "--json",
        ],
    )
    assert gen_code == 0
    assert gen_env["ok"] is True
    assert ".mcp.json" in gen_env["data"]["files"]
    assert ".agents/mcp_config.json" in gen_env["data"]["files"]
    assert ".codex/mcp_research_intel.toml" in gen_env["data"]["files"]

    # `--check` passes when fresh
    chk_code, chk_env = _run_cli_json(
        capsys,
        [
            "mcp",
            "generate-configs",
            "--out-root",
            str(out_root),
            "--workspace",
            str(ws.root),
            "--transport",
            "stdio",
            "--check",
            "--json",
        ],
    )
    assert chk_code == 0
    assert chk_env["ok"] is True

    # `--check` fails closed (exit 4) when drifted
    write_text_utf8(out_root / ".mcp.json", '{"drifted": true}\n')
    drift_code, drift_env = _run_cli_json(
        capsys,
        [
            "mcp",
            "generate-configs",
            "--out-root",
            str(out_root),
            "--workspace",
            str(ws.root),
            "--transport",
            "stdio",
            "--check",
            "--json",
        ],
    )
    assert drift_code == int(ExitCode.GATE_BLOCKED) == 4
    assert drift_env["ok"] is False
    assert ".mcp.json" in drift_env["data"]["drifted"]


def test_direct_http_client_injection_for_discover_sources(tmp_path: Path) -> None:
    """Verify AcademicHttpClient injection works deterministically for offline testing."""
    ws = _build_populated_workspace(tmp_path)

    def _handler(request: httpx.Request) -> httpx.Response:
        if "api.crossref.org" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "message": {
                        "items": [
                            {
                                "DOI": "10.1000/injected.2026.1",
                                "title": ["Injected Transport Study"],
                                "author": [{"family": "Can", "given": "Ali"}],
                                "issued": {"date-parts": [[2026]]},
                                "type": "journal-article",
                            }
                        ]
                    },
                },
            )
        return httpx.Response(404, json={"error": "not mocked"})

    raw_client = httpx.Client(transport=httpx.MockTransport(_handler))
    client = AcademicHttpClient(client=raw_client)
    try:
        server = ResearchIntelMcpServer(allowed_workspace_root=ws.root, http=client)
        env = server.call_tool(
            "discover_sources",
            {
                "workspace_root": str(ws.root),
                "query": "injected",
                "providers": ["crossref"],
                "limit": 3,
                "save": True,
            },
        )
        assert env.ok is True
        assert env.data["count"] == 1
        assert env.data["saved_count"] == 1
        assert ws.load_catalog().get_by_doi("10.1000/injected.2026.1") is not None
    finally:
        client.close()
        raw_client.close()


# ---------------------------------------------------------------------------
# 7. v2.1 Security & Protocol Hardening Regressions (V21-001/008/013/014/037)
# ---------------------------------------------------------------------------


def _raw_http_exchange(port: int, payload: bytes, *, timeout: float = 2.0) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            try:
                data = sock.recv(4096)
            except (TimeoutError, ConnectionResetError, ConnectionAbortedError):
                break
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)


def test_http_origin_host_content_type_and_non_loopback_auth_v21_001(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    # Non-loopback bind without require_auth=True MUST fail closed (API + CLI)
    with pytest.raises(ValueError, match="non-loopback"):
        create_streamable_http_app(server, host="0.0.0.0", port=0, require_auth=False)

    monkeypatch.delenv(DEFAULT_AUTH_TOKEN_ENV, raising=False)
    with pytest.raises(ValueError, match="non-empty Bearer token"):
        create_streamable_http_app(server, host="0.0.0.0", port=0, require_auth=True)

    cli_rc, cli_env = _run_cli_json(
        capsys,
        [
            "mcp",
            "serve",
            "--transport",
            "http",
            "--host",
            "0.0.0.0",
            "--workspace-root",
            str(ws.root),
            "--json",
        ],
    )
    assert cli_rc == int(ExitCode.USAGE_ERROR)
    assert cli_env["ok"] is False
    assert cli_env["errors"][0]["code"] == "NON_LOOPBACK_AUTH_REQUIRED"

    # Loopback server with require_auth=False still enforces Host, Origin, and Content-Type
    httpd = server.create_http_app(host="127.0.0.1", port=0, require_auth=False)
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(
        target=httpd.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        discover_req = {"jsonrpc": "2.0", "id": "sec-1", "method": "server/discover"}

        # 1. Evil Origin -> 403 + Connection: close
        status, hdrs, payload = _http_request(
            f"{base_url}/mcp",
            body=discover_req,
            headers={"Origin": "https://evil.example"},
        )
        assert status == 403
        assert hdrs.get("connection", "").lower() == "close"
        assert payload["error"] == "forbidden_origin"

        # 2. Sandboxed Origin: null -> 403
        status, hdrs, _ = _http_request(
            f"{base_url}/mcp",
            body=discover_req,
            headers={"Origin": "null"},
        )
        assert status == 403
        assert hdrs.get("connection", "").lower() == "close"

        # 3. Evil Host (DNS rebinding) on POST and GET -> 403 + Connection: close
        raw_body = json.dumps(discover_req).encode("utf-8")
        raw_evil_host_post = (
            f"POST /mcp HTTP/1.1\r\n"
            f"Host: evil.example:{port}\r\n"
            f"Origin: https://evil.example\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(raw_body)}\r\n"
            f"\r\n"
        ).encode("ascii") + raw_body
        resp_post = _raw_http_exchange(port, raw_evil_host_post)
        assert resp_post.startswith(b"HTTP/1.1 403")
        assert b"connection: close" in resp_post.lower()

        raw_evil_host_get = f"GET /mcp HTTP/1.1\r\nHost: evil.example:{port}\r\n\r\n".encode(
            "ascii"
        )
        resp_get = _raw_http_exchange(port, raw_evil_host_get)
        assert resp_get.startswith(b"HTTP/1.1 403")
        assert b"connection: close" in resp_get.lower()

        # 4. Content-Type: text/plain -> 415 Unsupported Media Type
        status, hdrs, payload = _http_request(
            f"{base_url}/mcp",
            body=discover_req,
            headers={"Content-Type": "text/plain"},
        )
        assert status == 415
        assert hdrs.get("connection", "").lower() == "close"
        assert payload["error"] == "unsupported_media_type"

        # 5. Valid loopback request without Origin -> 200 OK
        status, _, payload = _http_request(
            f"{base_url}/mcp",
            body=discover_req,
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        assert status == 200
        assert payload["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION

        # 6. Valid local inspector Origin -> 200 OK
        status, _, payload = _http_request(
            f"{base_url}/mcp",
            body=discover_req,
            headers={"Origin": "http://localhost:3000"},
        )
        assert status == 200
        assert payload["id"] == "sec-1"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_http_413_keepalive_smuggling_chunked_recursion_and_concurrency_v21_013(
    tmp_path: Path,
) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)
    httpd = create_streamable_http_app(
        server,
        host="127.0.0.1",
        port=0,
        require_auth=False,
        max_body_bytes=512,
        max_connections=2,
        request_timeout=5.0,
    )
    port = httpd.server_address[1]
    thread = threading.Thread(
        target=httpd.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        # 1. Live MCP-11 keep-alive 413 request smuggling probe: socket MUST close after 413
        smuggled_body = json.dumps(
            {"jsonrpc": "2.0", "id": 999, "method": "server/discover"}
        ).encode("utf-8")
        smuggled_req = (
            f"POST /mcp HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(smuggled_body)}\r\n"
            f"\r\n"
        ).encode("ascii") + smuggled_body
        padded_body = smuggled_req + (b"A" * (1024 - len(smuggled_req)))
        smuggle_probe = (
            f"POST /mcp HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Connection: keep-alive\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(padded_body)}\r\n"
            f"\r\n"
        ).encode("ascii") + padded_body
        raw_resp = _raw_http_exchange(port, smuggle_probe)
        assert raw_resp.startswith(b"HTTP/1.1 413")
        assert b"connection: close" in raw_resp.lower()
        assert b"HTTP/1.1 200" not in raw_resp
        assert b"999" not in raw_resp

        # 2. Transfer-Encoding: chunked rejected with 411 Length Required + close
        chunked_probe = (
            f"POST /mcp HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"\r\n"
            f"2\r\n{{}}\r\n0\r\n\r\n"
        ).encode("ascii")
        chunked_resp = _raw_http_exchange(port, chunked_probe)
        assert chunked_resp.startswith(b"HTTP/1.1 411")
        assert b"connection: close" in chunked_resp.lower()

        # 3. Duplicate Content-Length headers rejected with 400 + close
        dup_cl_probe = (
            f"POST /mcp HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: 2\r\n"
            f"Content-Length: 2\r\n"
            f"\r\n"
            f"{{}}"
        ).encode("ascii")
        dup_resp = _raw_http_exchange(port, dup_cl_probe)
        assert dup_resp.startswith(b"HTTP/1.1 400")
        assert b"connection: close" in dup_resp.lower()

        # 4. Deeply nested JSON (RecursionError) handled cleanly as 400 -32700 without crash
        # Use separate app with higher max_body_bytes to deliver 2000 nested brackets
        nested_httpd = create_streamable_http_app(
            server,
            host="127.0.0.1",
            port=0,
            require_auth=False,
            max_connections=1,
            request_timeout=3.0,
        )
        nport = nested_httpd.server_address[1]
        nthread = threading.Thread(
            target=nested_httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        nthread.start()
        try:
            deep_json = ("[" * 2000 + "]" * 2000).encode("ascii")
            deep_req = (
                f"POST /mcp HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{nport}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(deep_json)}\r\n"
                f"\r\n"
            ).encode("ascii") + deep_json
            deep_resp = _raw_http_exchange(nport, deep_req)
            assert deep_resp.startswith(b"HTTP/1.1 400")
            assert b"-32700" in deep_resp

            # 5. Bounded concurrency (max_connections=1): second connection gets 503
            holder = socket.create_connection(("127.0.0.1", nport), timeout=2.0)
            try:
                # Send partial request so worker thread stays occupied inside socket read
                holder.sendall(
                    f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{nport}\r\n"
                    "Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{".encode(
                        "ascii"
                    )
                )
                # Poll briefly until semaphore is acquired, then issue 2nd concurrent probe
                busy_seen = False
                for _ in range(20):
                    probe = _raw_http_exchange(
                        nport,
                        f"GET /mcp HTTP/1.1\r\nHost: 127.0.0.1:{nport}\r\n\r\n".encode("ascii"),
                        timeout=1.0,
                    )
                    if probe.startswith(b"HTTP/1.1 503"):
                        busy_seen = True
                        break
                assert busy_seen is True
            finally:
                holder.close()
        finally:
            nested_httpd.shutdown()
            nested_httpd.server_close()
            nthread.join(timeout=5)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_protocol_invalid_utf8_notifications_bool_id_and_schema_validation_v21_008(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    # 1. Invalid UTF-8 bytes -> -32700 Parse Error (never crashes)
    bad_utf8 = server.handle_raw(b"\xff\xfe")
    assert bad_utf8 is not None
    assert bad_utf8["error"]["code"] == -32700
    assert bad_utf8["id"] is None

    # 2. Deep nesting & RecursionError -> -32700 Parse Error (never crashes)
    deep = server.handle_raw("[" * 200 + "]" * 200)
    assert deep is not None
    assert deep["error"]["code"] == -32700

    orig_loads = json.loads

    def _raise_recursion(_s: str, *_args: Any, **_kwargs: Any) -> Any:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr("research_intel.mcp.protocol.json.loads", _raise_recursion)
    rec_resp = server.handle_raw('{"jsonrpc":"2.0","id":1,"method":"ping"}')
    assert rec_resp is not None
    assert rec_resp["error"]["code"] == -32700
    monkeypatch.setattr("research_intel.mcp.protocol.json.loads", orig_loads)

    # 3. Missing-id JSON-RPC notifications (even non-'notifications/*' methods) -> None
    assert server.handle_raw('{"jsonrpc":"2.0","method":"tools/list"}') is None
    assert server.handle_request({"jsonrpc": "2.0", "method": "server/discover"}) is None

    # 4. Boolean id (True / False) -> -32600 Invalid Request
    for bad_id in (True, False):
        resp_bool = server.handle_request(
            {"jsonrpc": "2.0", "id": bad_id, "method": "tools/list"}
        )
        assert resp_bool is not None
        assert resp_bool["error"]["code"] == -32600

    # 5. Integer 0 and string IDs remain valid
    resp_zero = server.handle_request({"jsonrpc": "2.0", "id": 0, "method": "ping"})
    assert resp_zero is not None
    assert resp_zero["id"] == 0
    assert resp_zero["result"]["ok"] is True

    # 6. Runtime inputSchema validation -> -32602 INVALID_PARAMS
    invalid_calls = [
        ("verify_catalog", {"doi": 12345}),
        ("discover_sources", {"query": "test", "providers": 123}),
        ("discover_sources", {"query": "test", "providers": ["not_a_provider"]}),
        ("query_evidence", {"query": "test", "limit": 10**20}),
        ("query_evidence", {"query": "test", "limit": True}),
        ("query_evidence", {"query": "x" * 2001}),
        ("query_evidence", {}),
    ]
    for tool_name, bad_args in invalid_calls:
        resp = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": f"bad-{tool_name}",
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": bad_args},
            }
        )
        assert resp is not None
        assert "error" in resp, f"Expected -32602 for {tool_name}({bad_args})"
        assert resp["error"]["code"] == -32602

    # 7. Unexpected tool exception -> generic -32603 without leaking OS paths or secrets
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(
            r"Disk failure at C:\Users\alice\secret_dir\file.py token=sk-live123456789012345678"
        )

    monkeypatch.setattr("research_intel.mcp.protocol.execute_tool", _boom)
    err_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "err-1",
            "method": "tools/call",
            "params": {"name": "audit_workspace", "arguments": {}},
        }
    )
    assert err_resp is not None
    assert err_resp["error"]["code"] == -32603
    assert "C:\\Users\\alice" not in err_resp["error"]["message"]
    assert "sk-live" not in err_resp["error"]["message"]


@pytest.mark.parametrize(
    "protected_rel",
    [
        "workspace.json",
        "logs/provenance.jsonl",
        "AGENTS.md",
        "CLAUDE.md",
        ".gitignore",
        ".git/config",
        ".research/evil.md",
        "state/workflow.json",
        "sources/catalog.json",
        "outputs/carrier.xlsx:hidden_stream",
        "outputs/NUL",
        "outputs/CON.md",
        "outputs/workspace.json.",
        "outputs",
    ],
)
def test_export_artifact_blocks_protected_files_and_ntfs_vectors_v21_014(
    tmp_path: Path,
    protected_rel: str,
) -> None:
    ws = _build_populated_workspace(tmp_path)
    orig_ws_json = ws.config_path.read_text(encoding="utf-8")
    orig_agents = (ws.root / "AGENTS.md").read_text(encoding="utf-8")
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    env = server.call_tool(
        "export_artifact",
        {
            "workspace_root": str(ws.root),
            "format": "ai-disclosure",
            "out_rel_path": protected_rel,
        },
    )
    assert env.ok is False
    assert env.exit_code == int(ExitCode.GATE_BLOCKED)
    assert env.errors[0].code == "WORKSPACE_BOUNDARY_VIOLATION"
    assert ws.config_path.read_text(encoding="utf-8") == orig_ws_json
    assert (ws.root / "AGENTS.md").read_text(encoding="utf-8") == orig_agents

    # Also verify format="xlsx" blocks NTFS ADS stream creation
    env_xlsx = server.call_tool(
        "export_artifact",
        {
            "workspace_root": str(ws.root),
            "format": "xlsx",
            "out_rel_path": "outputs/carrier.xlsx:hidden_stream",
        },
    )
    assert env_xlsx.ok is False
    assert env_xlsx.errors[0].code == "WORKSPACE_BOUNDARY_VIOLATION"


def test_export_artifact_allows_library_bib_only_for_bib_and_blocks_drive_relative_ws(
    tmp_path: Path,
) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    # sources/library.bib allowed for format="bib", rejected for format="ai-disclosure"
    ok_bib = server.call_tool(
        "export_artifact",
        {"workspace_root": str(ws.root), "format": "bib", "out_rel_path": "sources/library.bib"},
    )
    assert ok_bib.ok is True
    assert ws.library_bib_path.is_file()

    bad_disc = server.call_tool(
        "export_artifact",
        {
            "workspace_root": str(ws.root),
            "format": "ai-disclosure",
            "out_rel_path": "sources/library.bib",
        },
    )
    assert bad_disc.ok is False
    assert bad_disc.errors[0].code == "WORKSPACE_BOUNDARY_VIOLATION"

    # Drive-relative Windows path C:foo in workspace_root MUST be blocked (AUD-006 / MCP-09a)
    bad_ws = server.call_tool("audit_workspace", {"workspace_root": "C:foo"})
    assert bad_ws.ok is False
    assert bad_ws.exit_code == int(ExitCode.GATE_BLOCKED)
    assert bad_ws.errors[0].code == "WORKSPACE_BOUNDARY_VIOLATION"


def test_resources_read_blocks_upward_workspace_open_escape_v21_014(tmp_path: Path) -> None:
    parent_ws = _build_populated_workspace(tmp_path, name="parent-secret-ws")
    sandbox_dir = parent_ws.root / "sandbox"
    sandbox_dir.mkdir()
    assert not (sandbox_dir / "workspace.json").exists()

    server = ResearchIntelMcpServer(allowed_workspace_root=sandbox_dir)
    for ws_arg in (None, str(sandbox_dir)):
        params: dict[str, Any] = {"uri": DEFAULT_UI_RESOURCE_URI}
        if ws_arg is not None:
            params["workspace_root"] = ws_arg
        resp = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "res-upward",
                "method": "resources/read",
                "params": params,
            }
        )
        assert resp is not None
        assert "error" in resp
        assert resp["error"]["code"] == -32602
        assert resp["error"]["data"]["code"] == "WORKSPACE_BOUNDARY_VIOLATION"


def test_stdio_windows_utf8_reconfigure_and_line_cap_v21_013(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    class _ReconfigurableStringIO(io.StringIO):
        def __init__(self, initial: str = "") -> None:
            super().__init__(initial)
            self.reconfigured: list[tuple[str | None, str | None]] = []

        def reconfigure(
            self,
            *,
            encoding: str | None = None,
            errors: str | None = None,
        ) -> None:
            self.reconfigured.append((encoding, errors))

    turkish_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "tr-1",
            "method": "tools/call",
            "params": {
                "name": "query_evidence",
                "arguments": {"query": "İstanbul sensör", "mode": "mem", "limit": 5},
            },
        },
        ensure_ascii=False,
    )
    fake_in = _ReconfigurableStringIO(turkish_req + "\n")
    fake_out = _ReconfigurableStringIO()
    fake_err = _ReconfigurableStringIO()
    monkeypatch.setattr("sys.stdin", fake_in)
    monkeypatch.setattr("sys.stdout", fake_out)
    monkeypatch.setattr("sys.stderr", fake_err)

    rc = server.serve_stdio()
    assert rc == 0
    assert fake_in.reconfigured == [("utf-8", "replace")]
    assert fake_out.reconfigured == [("utf-8", "replace")]
    assert fake_err.reconfigured == [("utf-8", "replace")]
    reply = json.loads(fake_out.getvalue().strip())
    assert reply["id"] == "tr-1"
    assert reply["result"]["structuredContent"]["ok"] is True

    # Oversized stdio line rejected with -32700 while preserving subsequent valid frame
    oversized = '{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + ("x" * 300) + '"}\n'
    valid_next = '{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
    out2 = io.StringIO()
    err2 = io.StringIO()
    rc2 = server.serve_stdio(
        stdin=io.StringIO(oversized + valid_next),
        stdout=out2,
        stderr=err2,
        max_line_bytes=128,
    )
    assert rc2 == 0
    lines = [json.loads(line) for line in out2.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["id"] == 2
    assert lines[1]["result"]["ok"] is True


def test_query_evidence_mem_evidence_tier_filter_before_limit_v21_037(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(tmp_path / "tier-parity-ws", title="Tier Filter Parity")
    cat = ws.load_catalog()
    cat.upsert(
        _make_verified_source(
            "src-l2-top",
            "top2025",
            "Quantum Quantum Quantum Metrology Review",
            "10.1000/q.2025.1",
            tier=EvidenceTier.L2_ABSTRACT_ONLY,
            abstract="Quantum quantum quantum benchmark results.",
        )
    )
    cat.upsert(
        _make_verified_source(
            "src-l1-match",
            "l1match2025",
            "Quantum Calibration Notes",
            "10.1000/q.2025.2",
            tier=EvidenceTier.L1_FULLTEXT_SPAN,
            abstract="Single quantum mention.",
        )
    )
    ws.save_catalog(cat)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    mem_env = server.call_tool(
        "query_evidence",
        {
            "workspace_root": str(ws.root),
            "query": "quantum",
            "mode": "mem",
            "limit": 1,
            "evidence_tier": "L1_FULLTEXT_SPAN",
        },
    )
    fts_env = server.call_tool(
        "query_evidence",
        {
            "workspace_root": str(ws.root),
            "query": "quantum",
            "mode": "fts",
            "limit": 1,
            "evidence_tier": "L1_FULLTEXT_SPAN",
        },
    )
    assert mem_env.ok is True
    assert fts_env.ok is True
    assert mem_env.data["count"] == fts_env.data["count"] == 1
    assert mem_env.data["hits"][0]["record_id"] == "src-l1-match"
    assert fts_env.data["hits"][0]["record_id"] == "src-l1-match"


def test_mcp_server_facade_direct_methods_coverage_upg_11(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _build_populated_workspace(tmp_path)
    server = ResearchIntelMcpServer(allowed_workspace_root=ws.root)

    assert [t["name"] for t in server.list_tools()] == list(TOOL_NAMES)
    assert any(r["uri"] == DEFAULT_UI_RESOURCE_URI for r in server.list_resources())
    ping_raw = server.handle_raw('{"jsonrpc":"2.0","id":"m1","method":"ping"}')
    assert ping_raw is not None and ping_raw["result"]["ok"] is True

    # Exercise serve_http banner + clean KeyboardInterrupt shutdown without blocking
    def _interrupt(_self: Any, *_args: Any, **_kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(
        "research_intel.mcp.transports.StreamableHttpMcpServer.serve_forever",
        _interrupt,
    )
    err_buf = io.StringIO()
    rc = server.serve_http(host="127.0.0.1", port=0, require_auth=False, stderr=err_buf)
    assert rc == 0
    assert "Streamable HTTP MCP" in err_buf.getvalue()
