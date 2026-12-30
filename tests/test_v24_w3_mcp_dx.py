"""Wave 3B MCP 2026-07-28 compliance & zero-friction CLI DX tests (v2.4).

Covers:
1. SEP-2322 ``resultType: "complete"`` across all MCP JSON-RPC responses.
2. ``prompts/list`` & ``prompts/get`` (4 native prompts + strict argument validation).
3. ``resources/templates/list`` & confined ``ri://workspace/{section}`` reads + redaction,
   preserving exact ``list_ui_resources() == 1`` and ``skill:// == 16`` locks.
4. Exact 5-tool ADR-006 lock with ``title``, ``outputSchema``, ``destructiveHint: False``,
   ``audit_workspace(checks=...)``, and ``export_artifact`` (``ris``, ``prisma-flow``,
   ``report-html``).
5. ``tasks/cancel`` (``BatchRunStatus``-compatible persistence + idempotency + terminal guard).
6. RFC 9728 configurable ``public_base_url`` and optional ``authorization_servers``.
7. ``ri status --json`` ``next_actions`` and ``ri status --next`` (human + JSON).
8. ``ri explain <CODE>`` (``--locale tr|en``, ``--list``, exit codes, CG1..CG5, tiers, forensics).
9. ``difflib`` "Did you mean ...?" argparse suggestions (JSON + human mode).
10. ``ri mcp discover`` readable human summary table (preserving ``--json`` unchanged).
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from research_intel.batch.runner import load_batch_run
from research_intel.batch.spec import BatchRunState, StepCheckpoint
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json
from research_intel.core.provenance import record_event
from research_intel.core.workspace import Workspace
from research_intel.mcp.apps_ui import list_ui_resources
from research_intel.mcp.mcp_server import ResearchIntelMcpServer
from research_intel.mcp.protocol import (
    HEADER_MISMATCH_ERROR,
    INVALID_PARAMS,
    MCP_PROTOCOL_VERSION,
    MCP_TASKS_EXTENSION_ID,
    PROMPT_NAMES,
    RESULT_TYPE_COMPLETE,
    WORKSPACE_RESOURCE_MIME,
    WORKSPACE_RESOURCE_SECTIONS,
    WORKSPACE_RESOURCE_TEMPLATE_URI,
    McpProtocolDispatcher,
)
from research_intel.mcp.tools import TOOL_NAMES, audit_workspace, export_artifact
from research_intel.mcp.transports import (
    OAUTH_PROTECTED_RESOURCE_PATH,
    create_streamable_http_app,
)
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
from research_intel.schemas.common import (
    SCHEMA_VERSION,
    CliEnvelope,
    EvidenceTier,
    ExitCode,
    GateState,
    VerificationStatus,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    out = capsys.readouterr().out
    assert out.strip(), f"Empty JSON stdout for argv={argv!r}"
    payload = json.loads(out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _http_call(
    url: str,
    *,
    method: str = "GET",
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


def _build_rich_workspace(
    tmp_path: Path,
    *,
    name: str = "w3-mcp-dx-ws",
    locale: str = "en",
    title: str = "Wave 3B MCP & CLI DX Workspace",
) -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / name,
        pack_id="journal-article",
        locale=locale,  # type: ignore[arg-type]
        title=title,
    )
    src = SourceRecord(
        source_id="src-w3-001",
        citekey="Demir2025",
        csl=CslItem(
            id="Demir2025",
            type="article-journal",
            title="Deterministic Evidence Verification in Academic Workflows",
            author=[CslAuthor(family="Demir", given="Can")],
            issued=CslIssued(date_parts=[[2025]]),
            container_title="Journal of Reproducible Research",
            DOI="10.1000/w3.2025.001",
            abstract="Anchored evidence reduces citation overreach.",
        ),
        identifiers=SourceIdentifiers(doi="10.1000/w3.2025.001"),
        files=SourceFiles(
            local_pdf_path="sources/pdfs/demir2025.pdf",
            pdf_sha256="a" * 64,
            ingest_method="manual_hitl_upload",
        ),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            vor_status="vor",
            sources_consulted=["crossref"],
        ),
    )
    ws.save_catalog(SourceCatalog(sources=[src]))
    from research_intel.knowledge.store import add_claim, add_evidence
    from research_intel.schemas.claims import ClaimRecord, EvidenceLink

    ev = EvidenceUnit(
        evidence_id="ev-w3-0001",
        source_id="src-w3-001",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="finding",
        verbatim_quote="Anchored evidence reduces citation overreach by 42%.",
        anchor=SourceSpan(
            page_no=3,
            char_start=10,
            char_end=60,
            anchor_status="exact_match",
        ),
        anchor_verified=True,
    )
    add_evidence(ws, ev)
    clm = ClaimRecord(
        claim_id="clm-w3-0001",
        statement="Deterministic evidence anchoring reduces citation overreach.",
        modality="descriptive",
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        evidence_links=[EvidenceLink(evidence_id="ev-w3-0001", relation="supports")],
    )
    add_claim(ws, clm)
    record_event(
        ws,
        activity_type="source_verify",
        tool_name="ri-test",
        summary_note="Seeded verified source for Wave 3B tests.",
    )
    return ws


def _seed_batch_run(
    ws: Workspace,
    *,
    run_id: str,
    status: str,
    steps: list[StepCheckpoint] | None = None,
) -> Path:
    runs_dir = ws.research_dir / "batch-runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    state = BatchRunState(
        run_id=run_id,
        batch_name="w3-cancel-batch",
        spec_sha256="c" * 64,
        status=status,  # type: ignore[arg-type]
        started_at="2026-12-30T10:00:00Z",
        finished_at=None if status in {"pending", "running"} else "2026-12-30T10:05:00Z",
        exit_code=0 if status != "failed" else 4,
        steps=steps
        or [
            StepCheckpoint(step_id="s1", kind="verify_catalog", status="passed", exit_code=0),
            StepCheckpoint(
                step_id="s2",
                kind="check_gates",
                status="pending" if status in {"pending", "running"} else "passed",
                exit_code=None if status in {"pending", "running"} else 0,
            ),
        ],
    )
    cp_path = runs_dir / f"{run_id}.json"
    write_json(cp_path, state)
    return cp_path


# ---------------------------------------------------------------------------
# 1. SEP-2322 resultType == "complete" Across All MCP Methods
# ---------------------------------------------------------------------------


def test_mcp_sep2322_result_type_complete_across_all_methods(tmp_path: Path) -> None:
    ws = _build_rich_workspace(tmp_path)
    _seed_batch_run(ws, run_id="run-rt-01", status="running")

    with ResearchIntelMcpServer(ws.root) as srv:
        calls: list[tuple[str, dict[str, Any]]] = [
            ("initialize", {}),
            ("server/discover", {}),
            ("ping", {}),
            ("tools/list", {}),
            ("resources/list", {}),
            ("resources/templates/list", {}),
            ("skills/list", {}),
            ("prompts/list", {}),
            ("prompts/get", {"name": "audit-claims"}),
            ("tasks/list", {}),
            ("tasks/get", {"taskId": "run-rt-01"}),
            ("tasks/cancel", {"taskId": "run-rt-01", "reason": "User cancelled test"}),
        ]
        for idx, (method, params) in enumerate(calls, start=1):
            resp = srv.handle_request(
                {"jsonrpc": "2.0", "id": f"rt-{idx}", "method": method, "params": params}
            )
            assert resp is not None and "error" not in resp, f"{method} failed: {resp}"
            assert resp["result"]["resultType"] == RESULT_TYPE_COMPLETE, (
                f"{method} missing SEP-2322 resultType='complete': {resp['result'].keys()}"
            )


# ---------------------------------------------------------------------------
# 2. MCP Prompts (prompts/list, prompts/get, capabilities.prompts, Validation)
# ---------------------------------------------------------------------------


def test_mcp_prompts_list_get_and_argument_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_val = "oa-prompt-secret-445566"
    monkeypatch.setenv("OPENALEX_API_KEY", secret_val)
    ws = _build_rich_workspace(tmp_path)

    with ResearchIntelMcpServer(ws.root) as srv:
        # capabilities.prompts advertised on initialize & server/discover
        for method in ("initialize", "server/discover"):
            resp = srv.handle_request({"jsonrpc": "2.0", "id": method, "method": method})
            assert resp is not None
            assert resp["result"]["capabilities"]["prompts"] == {"listChanged": False}

        # prompts/list returns exact 4 native slash-command templates
        plist = srv.handle_request({"jsonrpc": "2.0", "id": "p-list", "method": "prompts/list"})
        assert plist is not None and "error" not in plist
        prompts = plist["result"]["prompts"]
        assert [p["name"] for p in prompts] == list(PROMPT_NAMES)
        assert set(PROMPT_NAMES) == {
            "prisma-triage",
            "audit-claims",
            "peer-review",
            "tubitak-2209a-check",
        }

        # Valid prompts/get for all 4 templates
        r1 = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "p1",
                "method": "prompts/get",
                "params": {
                    "name": "prisma-triage",
                    "arguments": {"stage": "title_abstract", "slot": "b", "prioritize": "true"},
                },
            }
        )
        assert r1 is not None and "error" not in r1
        r1_text = r1["result"]["messages"][0]["content"]["text"]
        assert "--stage title_abstract --slot b --prioritize" in r1_text

        r2 = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "p2",
                "method": "prompts/get",
                "params": {"name": "audit-claims", "arguments": {"scope": "claim-drift"}},
            }
        )
        assert r2 is not None and "error" not in r2
        assert "scope=claim-drift" in r2["result"]["messages"][0]["content"]["text"]

        r3 = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "p3",
                "method": "prompts/get",
                "params": {
                    "name": "peer-review",
                    "arguments": {"manuscript_path": "outputs/drafts/paper.md", "locale": "tr"},
                },
            }
        )
        assert r3 is not None and "error" not in r3
        assert "outputs/drafts/paper.md" in r3["result"]["messages"][0]["content"]["text"]
        assert "3-Kişilikli" in r3["result"]["messages"][0]["content"]["text"]

        r4 = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "p4",
                "method": "prompts/get",
                "params": {
                    "name": "tubitak-2209a-check",
                    "arguments": {"stage": "proposal", "call_year": "2026"},
                },
            }
        )
        assert r4 is not None and "error" not in r4
        assert "--stage proposal" in r4["result"]["messages"][0]["content"]["text"]

        # Secret redaction in rendered prompt text
        r_sec = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "p-sec",
                "method": "prompts/get",
                "params": {
                    "name": "peer-review",
                    "arguments": {"manuscript_path": f"outputs/{secret_val}.md"},
                },
            }
        )
        assert r_sec is not None and "error" not in r_sec
        assert secret_val not in json.dumps(r_sec)

        # Invalid arguments fail closed with -32602
        bad_cases: list[dict[str, Any]] = [
            {"name": "unknown-prompt"},
            {"name": "prisma-triage"},  # missing required stage
            {"name": "prisma-triage", "arguments": {"stage": "invalid_stage"}},
            {"name": "prisma-triage", "arguments": {"stage": "full_text", "extra": "x"}},
            {"name": "peer-review", "arguments": {"manuscript_path": "../escape.md"}},
            {"name": "peer-review", "arguments": {"manuscript_path": "/etc/passwd"}},
            {"name": "tubitak-2209a-check", "arguments": {"call_year": "26"}},
            {"name": "audit-claims", "arguments": {"strict": True}},  # non-string
        ]
        for idx, params in enumerate(bad_cases):
            bad = srv.handle_request(
                {"jsonrpc": "2.0", "id": f"bad-p-{idx}", "method": "prompts/get", "params": params}
            )
            assert bad is not None and "error" in bad, f"Expected error for {params}"
            assert bad["error"]["code"] == INVALID_PARAMS


# ---------------------------------------------------------------------------
# 3. Resource Templates & Confined ri://workspace/{section} + Locks
# ---------------------------------------------------------------------------


def test_mcp_resource_templates_and_confined_workspace_sections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_tok = "oa-ws-res-secret-778899"
    monkeypatch.setenv("OPENALEX_API_KEY", secret_tok)
    ws = _build_rich_workspace(
        tmp_path,
        name="ws-res-main",
        title=f"Sensitive Study {secret_tok}",
    )
    ws_other = _build_rich_workspace(tmp_path, name="ws-res-other")

    # CRITICAL LOCKS: list_ui_resources() == 1 and skill:// count == 16
    assert len(list_ui_resources()) == 1

    with ResearchIntelMcpServer(ws.root) as srv:
        rlist = srv.handle_request({"jsonrpc": "2.0", "id": "rl", "method": "resources/list"})
        assert rlist is not None and "error" not in rlist
        uris = [r["uri"] for r in rlist["result"]["resources"]]
        assert sum(1 for u in uris if u.startswith("ui://")) == 1
        assert sum(1 for u in uris if u.startswith("skill://")) == 16

        # resources/templates/list advertises ri://workspace/{section}
        tlist = srv.handle_request(
            {"jsonrpc": "2.0", "id": "rtl", "method": "resources/templates/list"}
        )
        assert tlist is not None and "error" not in tlist
        templates = tlist["result"]["resourceTemplates"]
        assert any(t["uriTemplate"] == WORKSPACE_RESOURCE_TEMPLATE_URI for t in templates)

        # Read all 5 canonical workspace sections with secret redaction
        for section in WORKSPACE_RESOURCE_SECTIONS:
            resp = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": f"sec-{section}",
                    "method": "resources/read",
                    "params": {"uri": f"ri://workspace/{section}"},
                }
            )
            assert resp is not None and "error" not in resp, f"section={section} failed: {resp}"
            assert resp["result"]["resultType"] == RESULT_TYPE_COMPLETE
            content = resp["result"]["contents"][0]
            assert content["uri"] == f"ri://workspace/{section}"
            assert content["mimeType"] == WORKSPACE_RESOURCE_MIME
            assert secret_tok not in content["text"]
            parsed = json.loads(content["text"])
            assert parsed["section"] == section
            if section == "status":
                assert parsed["live_counts"]["catalog_sources"] == 1
                assert parsed["live_counts"]["claims"] == 1
            elif section == "catalog":
                assert parsed["count"] == 1
            elif section == "claims":
                assert parsed["count"] == 1
            elif section == "synthesis-graph":
                assert parsed["exists"] is False

        # Populate synthesis_graph.json and verify snapshot returns exists=True
        write_json(ws.knowledge_dir / "synthesis_graph.json", {"themes": [], "edges": []})
        sg_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "sec-sg-exists",
                "method": "resources/read",
                "params": {"uri": "ri://workspace/synthesis-graph"},
            }
        )
        assert sg_resp is not None and "error" not in sg_resp
        sg_data = json.loads(sg_resp["result"]["contents"][0]["text"])
        assert sg_data["exists"] is True
        assert sg_data["graph"] == {"themes": [], "edges": []}

        # Boundary confinement & invalid URIs rejected
        for bad_uri in (
            "ri://workspace/unknown",
            "ri://workspace/../workspace.json",
            "ri://workspace/status?x=1",
            "ri://workspace/status/extra",
        ):
            bad = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": f"bad-uri-{bad_uri}",
                    "method": "resources/read",
                    "params": {"uri": bad_uri},
                }
            )
            assert bad is not None and "error" in bad
            assert bad["error"]["code"] == INVALID_PARAMS

        esc = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "esc-ws",
                "method": "resources/read",
                "params": {"uri": "ri://workspace/status", "workspace_root": str(ws_other.root)},
            }
        )
        assert esc is not None and "error" in esc
        assert esc["error"]["code"] == INVALID_PARAMS
        assert esc["error"]["data"]["code"] == "WORKSPACE_BOUNDARY_VIOLATION"


# ---------------------------------------------------------------------------
# 4. 5-Tool Lock, outputSchema/title/destructiveHint, audit_workspace checks,
#    and export_artifact (ris, prisma-flow, report-html)
# ---------------------------------------------------------------------------


def test_mcp_5_tool_lock_output_schema_audit_checks_and_new_exports(tmp_path: Path) -> None:
    ws = _build_rich_workspace(tmp_path)

    with ResearchIntelMcpServer(ws.root) as srv:
        tools = srv.list_tools()
        assert len(tools) == 5
        assert [t["name"] for t in tools] == list(TOOL_NAMES)
        for tool in tools:
            assert isinstance(tool.get("title"), str) and tool["title"].strip()
            out_schema = tool.get("outputSchema")
            assert isinstance(out_schema, dict)
            assert out_schema.get("type") == "object"
            assert "ok" in out_schema.get("properties", {})
            assert "exit_code" in out_schema.get("properties", {})
            assert tool["annotations"]["destructiveHint"] is False

        # audit_workspace with optional checks parameter
        env_checks = audit_workspace(
            ws.root,
            strict=False,
            checks=["stats-integrity", "claim-drift", "living-watch"],
            allowed_workspace_root=ws.root,
        )
        assert env_checks.data["checks_run"] == ["stats-integrity", "claim-drift", "living-watch"]
        assert "stats_integrity" in env_checks.data
        assert "claim_drift" in env_checks.data
        assert "living_watch" in env_checks.data

        env_bad_checks = audit_workspace(
            ws.root,
            checks=["bogus-check"],
            allowed_workspace_root=ws.root,
        )
        assert env_bad_checks.ok is False
        assert env_bad_checks.exit_code == int(ExitCode.USAGE_ERROR)
        assert env_bad_checks.errors[0].code == "INVALID_AUDIT_CHECKS"

        # export_artifact: ris
        env_ris = export_artifact(
            ws.root,
            format="ris",
            out_rel_path="outputs/refs.ris",
            allowed_workspace_root=ws.root,
        )
        assert env_ris.ok is True
        assert env_ris.data["entries_count"] == 1
        ris_file = ws.root / "outputs" / "refs.ris"
        assert ris_file.is_file()
        assert "TY  - JOUR" in ris_file.read_text(encoding="utf-8")

        # export_artifact: prisma-flow
        env_prisma = export_artifact(
            ws.root,
            format="prisma-flow",
            out_rel_path="outputs/prisma-out",
            allowed_workspace_root=ws.root,
        )
        assert env_prisma.ok is True
        assert (ws.root / "outputs" / "prisma-out" / "prisma-flow.svg").is_file()
        assert (ws.root / "outputs" / "prisma-out" / "prisma-flow.mmd").is_file()

        # export_artifact: report-html
        env_html = export_artifact(
            ws.root,
            format="report-html",
            out_rel_path="outputs/dossier.html",
            allowed_workspace_root=ws.root,
        )
        assert env_html.ok is True
        html_file = ws.root / "outputs" / "dossier.html"
        assert html_file.is_file()
        assert "<html" in html_file.read_text(encoding="utf-8").lower()

        # Path escape still blocked for new export formats
        env_esc = export_artifact(
            ws.root,
            format="report-html",
            out_rel_path="../outside.html",
            allowed_workspace_root=ws.root,
        )
        assert env_esc.ok is False
        assert env_esc.errors[0].code == "WORKSPACE_BOUNDARY_VIOLATION"


# ---------------------------------------------------------------------------
# 5. tasks/cancel (BatchRunStatus compatibility + Idempotency + Terminal Guard)
# ---------------------------------------------------------------------------


def test_mcp_tasks_cancel_persistence_and_guards(tmp_path: Path) -> None:
    ws = _build_rich_workspace(tmp_path)
    _seed_batch_run(ws, run_id="run-active-01", status="running")
    _seed_batch_run(ws, run_id="run-done-02", status="passed")

    disp = McpProtocolDispatcher(ws.root)
    init = disp.handle_request({"jsonrpc": "2.0", "id": "i", "method": "initialize"})
    assert init is not None
    task_ext = init["result"]["capabilities"]["extensions"][MCP_TASKS_EXTENSION_ID]
    assert "tasks/cancel" in task_ext["methods"]

    # Cancel active run
    c1 = disp.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "c1",
            "method": "tasks/cancel",
            "params": {"taskId": "run-active-01", "reason": "Stop requested by researcher"},
        }
    )
    assert c1 is not None and "error" not in c1
    assert c1["result"]["resultType"] == RESULT_TYPE_COMPLETE
    assert c1["result"]["cancelled"] is True
    assert c1["result"]["alreadyTerminal"] is False
    assert c1["result"]["status"] == "cancelled"

    # Persisted checkpoint still validates cleanly against BatchRunState (BatchRunStatus)
    reloaded = load_batch_run(ws, "run-active-01")
    assert reloaded.status == "failed"
    assert reloaded.finished_at is not None

    # Subsequent tasks/get and tasks/list(status="cancelled") report cancelled
    tget = disp.handle_request(
        {"jsonrpc": "2.0", "id": "g1", "method": "tasks/get", "params": {"taskId": "run-active-01"}}
    )
    assert tget is not None and tget["result"]["status"] == "cancelled"

    tlist = disp.handle_request(
        {"jsonrpc": "2.0", "id": "l1", "method": "tasks/list", "params": {"status": "cancelled"}}
    )
    assert tlist is not None
    assert [t["taskId"] for t in tlist["result"]["tasks"]] == ["run-active-01"]

    # Idempotent re-cancel
    c_again = disp.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "c2",
            "method": "tasks/cancel",
            "params": {"taskId": "run-active-01"},
        }
    )
    assert c_again is not None and "error" not in c_again
    assert c_again["result"]["cancelled"] is True
    assert c_again["result"]["alreadyTerminal"] is True

    # Already completed run is NOT mutated
    c_done = disp.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "c3",
            "method": "tasks/cancel",
            "params": {"taskId": "run-done-02"},
        }
    )
    assert c_done is not None and "error" not in c_done
    assert c_done["result"]["cancelled"] is False
    assert c_done["result"]["alreadyTerminal"] is True
    assert c_done["result"]["status"] == "completed"
    assert load_batch_run(ws, "run-done-02").status == "passed"

    # Unknown / traversal run_id rejected
    c_bad = disp.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "c4",
            "method": "tasks/cancel",
            "params": {"taskId": "../evil"},
        }
    )
    assert c_bad is not None and c_bad["error"]["code"] == INVALID_PARAMS


# ---------------------------------------------------------------------------
# 6. RFC 9728 public_base_url & authorization_servers + HTTP SEP-2243 tasks/cancel
# ---------------------------------------------------------------------------


def test_http_rfc9728_public_base_url_and_authorization_servers(tmp_path: Path) -> None:
    ws = _build_rich_workspace(tmp_path)
    _seed_batch_run(ws, run_id="http-cancel-01", status="pending")
    srv = ResearchIntelMcpServer(ws.root)

    # Reject invalid URLs
    with pytest.raises(ValueError, match="public_base_url"):
        create_streamable_http_app(srv, host="127.0.0.1", port=0, public_base_url="ftp://bad.test")
    with pytest.raises(ValueError, match="authorization_servers"):
        create_streamable_http_app(
            srv,
            host="127.0.0.1",
            port=0,
            authorization_servers=["http://remote.insecure.example"],
        )

    httpd = create_streamable_http_app(
        srv,
        host="127.0.0.1",
        port=0,
        require_auth=False,
        public_base_url="https://mcp.lab.example.edu/research/",
        authorization_servers=[
            "https://auth.lab.example.edu/",
            "https://auth.lab.example.edu",  # deduplicated
        ],
    )
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        status, _, body = _http_call(f"{base_url}{OAUTH_PROTECTED_RESOURCE_PATH}", method="GET")
        assert status == 200
        assert body["resource"] == "https://mcp.lab.example.edu/research/mcp"
        assert body["authorization_servers"] == ["https://auth.lab.example.edu"]
        assert body["mcp_protocol_version"] == MCP_PROTOCOL_VERSION

        # SEP-2243 Mcp-Name verification on tasks/cancel (mismatch -> 400 -32020, match -> 200)
        st_bad, _, err_body = _http_call(
            f"{base_url}/mcp",
            method="POST",
            body={
                "jsonrpc": "2.0",
                "id": "tc-bad",
                "method": "tasks/cancel",
                "params": {"taskId": "http-cancel-01"},
            },
            headers={
                "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
                "Mcp-Method": "tasks/cancel",
                "Mcp-Name": "wrong-id",
            },
        )
        assert st_bad == 400
        assert err_body["error"]["code"] == HEADER_MISMATCH_ERROR

        st_ok, _, ok_body = _http_call(
            f"{base_url}/mcp",
            method="POST",
            body={
                "jsonrpc": "2.0",
                "id": "tc-ok",
                "method": "tasks/cancel",
                "params": {"taskId": "http-cancel-01"},
            },
            headers={
                "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
                "Mcp-Method": "tasks/cancel",
                "Mcp-Name": "http-cancel-01",
            },
        )
        assert st_ok == 200
        assert ok_body["result"]["cancelled"] is True
        assert ok_body["result"]["status"] == "cancelled"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        srv.close()


# ---------------------------------------------------------------------------
# 7. CLI DX: ri status --json next_actions & ri status --next
# ---------------------------------------------------------------------------


def test_cli_status_next_actions_and_next_flag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "ws-next",
        pack_id="tubitak-2209a",
        locale="tr",
        title="Next Action Test",
    )

    rc, rep = _run_cli_json(capsys, ["status", "--workspace", str(ws.root), "--json"])
    assert rc == int(ExitCode.OK)
    actions = rep["data"]["next_actions"]
    assert isinstance(actions, list) and len(actions) >= 1
    first = actions[0]
    assert set(first.keys()) == {"priority", "gate", "reason", "command", "skill"}
    assert first["priority"] == 1
    assert first["gate"] == "CG2_SOURCES_VERIFIED"
    assert "discover search" in first["command"]
    assert first["skill"] == "discover-academic-sources"

    # --next --json returns focused next_action + next_actions
    rc_nj, rep_nj = _run_cli_json(
        capsys, ["status", "--next", "--workspace", str(ws.root), "--json"]
    )
    assert rc_nj == int(ExitCode.OK)
    assert rep_nj["data"]["next_action"] == first

    # --next human mode prints single prioritized deterministic command
    rc_nh = cli_main(["status", "--next", "--workspace", str(ws.root)])
    human_out = capsys.readouterr().out
    assert rc_nh == int(ExitCode.OK)
    assert "[NEXT] ri status" in human_out
    assert first["command"] in human_out
    assert "CG2_SOURCES_VERIFIED" in human_out

    # When all 5 gates pass, next_action transitions to READY
    state = ws.load_state()
    for gate_attr in (
        "CG1_WORKSPACE_VALID",
        "CG2_SOURCES_VERIFIED",
        "CG3_EVIDENCE_LINKED",
        "CG4_CLAIMS_AUDITED",
        "CG5_PACK_VALIDATED",
    ):
        getattr(state.capability_gates, gate_attr).status = GateState.PASS
    ws.save_state(state)
    rc_ready, rep_ready = _run_cli_json(
        capsys, ["status", "--next", "--workspace", str(ws.root), "--json"]
    )
    assert rc_ready == int(ExitCode.OK)
    assert rep_ready["data"]["next_action"]["gate"] == "READY"
    assert "ri check all --strict" in rep_ready["data"]["next_action"]["command"]


# ---------------------------------------------------------------------------
# 8. CLI DX: ri explain <CODE> (--locale tr|en, --list)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query_code", "expected_canonical", "expected_category"),
    [
        ("0", "0", "exit_code"),
        ("4", "4", "exit_code"),
        ("CG2", "CG2_SOURCES_VERIFIED", "capability_gate"),
        ("CG5_PACK_VALIDATED", "CG5_PACK_VALIDATED", "capability_gate"),
        ("L1_FULLTEXT_SPAN", "L1_FULLTEXT_SPAN", "evidence_tier"),
        ("RETRACTED_BLOCKED", "RETRACTED_BLOCKED", "evidence_tier"),
        ("GRIM", "GRIM", "forensic_check"),
        ("A-GRIMMER", "A-GRIMMER", "forensic_check"),
        ("SPRITE", "SPRITE", "forensic_check"),
        ("CLOSURE", "CLOSURE", "forensic_check"),
        ("PORT", "PORT", "forensic_check"),
        ("CARLISLE", "CARLISLE", "forensic_check"),
        ("STATCHECK", "STATCHECK", "forensic_check"),
        ("Z_CURVE", "Z_CURVE", "forensic_check"),
    ],
)
def test_cli_explain_codes_tr_and_en(
    capsys: pytest.CaptureFixture[str],
    query_code: str,
    expected_canonical: str,
    expected_category: str,
) -> None:
    for loc in ("tr", "en"):
        rc, rep = _run_cli_json(capsys, ["explain", query_code, "--locale", loc, "--json"])
        assert rc == int(ExitCode.OK)
        data = rep["data"]
        assert data["code"] == expected_canonical
        assert data["category"] == expected_category
        assert data["locale"] == loc
        assert data["title"] and data["summary"] and data["remediation"]
        assert data["fix_command"].startswith("ri ")


def test_cli_explain_list_human_and_unknown_suggestions(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_list, rep_list = _run_cli_json(capsys, ["explain", "--list", "--locale", "tr", "--json"])
    assert rc_list == int(ExitCode.OK)
    assert rep_list["data"]["count"] >= 20
    assert "Z_CURVE" in rep_list["data"]["codes"]

    rc_h = cli_main(["explain", "CG2", "--locale", "tr"])
    out_h = capsys.readouterr().out
    assert rc_h == int(ExitCode.OK)
    assert "[OK] ri explain CG2_SOURCES_VERIFIED" in out_h
    assert "fix_command" in out_h

    rc_bad, rep_bad = _run_cli_json(capsys, ["explain", "GRIMM", "--json"])
    assert rc_bad == int(ExitCode.USAGE_ERROR)
    err = rep_bad["errors"][0]
    assert err["code"] == "UNKNOWN_EXPLAIN_CODE"
    assert "GRIM" in err["details"]["suggestions"]
    assert "Did you mean" in (err["remediation"] or "")


# ---------------------------------------------------------------------------
# 9. CLI DX: difflib "Did you mean ...?" Argparse Suggestions
# ---------------------------------------------------------------------------


def test_cli_argparse_did_you_mean_suggestions_json_and_human(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Misspelled top-level command (--json)
    rc1, rep1 = _run_cli_json(capsys, ["stauts", "--json"])
    assert rc1 == int(ExitCode.USAGE_ERROR)
    err1 = rep1["errors"][0]
    assert err1["code"] == "ARGPARSE_ERROR"
    assert "status" in err1["details"]["suggestions"]
    assert "Did you mean" in (err1["remediation"] or "")

    # Misspelled subcommand (--json)
    rc2, rep2 = _run_cli_json(capsys, ["check", "gtes", "--json"])
    assert rc2 == int(ExitCode.USAGE_ERROR)
    err2 = rep2["errors"][0]
    assert "gates" in err2["details"]["suggestions"]
    assert "Did you mean" in (err2["remediation"] or "")

    # Misspelled subcommand flag (--json)
    rc3, rep3 = _run_cli_json(capsys, ["status", "--nxet", "--json"])
    assert rc3 == int(ExitCode.USAGE_ERROR)
    err3 = rep3["errors"][0]
    assert "--next" in err3["details"]["suggestions"]
    assert "Did you mean" in (err3["remediation"] or "")

    # Human mode prints Did you mean on stderr while keeping original error text
    rc4 = cli_main(["status", "--nxet"])
    captured4 = capsys.readouterr()
    assert rc4 == int(ExitCode.USAGE_ERROR)
    assert "unrecognized arguments" in captured4.err
    assert "Did you mean:" in captured4.err
    assert "--next" in captured4.err


# ---------------------------------------------------------------------------
# 10. CLI DX: ri mcp discover Readable Human Summary Table vs --json
# ---------------------------------------------------------------------------


def test_cli_mcp_discover_human_table_and_json_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _build_rich_workspace(tmp_path)

    rc_h = cli_main(["mcp", "discover", "--workspace", str(ws.root)])
    human_out = capsys.readouterr().out
    assert rc_h == int(ExitCode.OK)
    assert not human_out.lstrip().startswith("{")
    assert "[OK] ri mcp discover" in human_out
    assert "Tools (5):" in human_out
    assert "Prompts (4):" in human_out
    assert "Resource Templates (1):" in human_out
    assert WORKSPACE_RESOURCE_TEMPLATE_URI in human_out
    assert "discover_sources" in human_out

    rc_j, rep_j = _run_cli_json(
        capsys, ["mcp", "discover", "--workspace", str(ws.root), "--json"]
    )
    assert rc_j == int(ExitCode.OK)
    assert rep_j["data"]["protocolVersion"] == MCP_PROTOCOL_VERSION
    assert rep_j["data"]["resultType"] == RESULT_TYPE_COMPLETE
    assert len(rep_j["data"]["tools"]) == 5
    assert len(rep_j["data"]["prompts"]) == 4
    assert SCHEMA_VERSION == "2.0.0"


# ---------------------------------------------------------------------------
# 11. Round-2 Security & DX Regressions (Symlinked knowledge/, A-GRIMMER, RFC 9728 NUL)
# ---------------------------------------------------------------------------


def test_mcp_synthesis_graph_rejects_symlinked_knowledge_dir_and_leaf(tmp_path: Path) -> None:
    import os
    import shutil

    from research_intel.core.security import PathEscapeError

    ws = _build_rich_workspace(tmp_path, name="ws-sg-symlink")
    outside_dir = tmp_path / "outside-knowledge"
    outside_dir.mkdir()
    outside_graph = outside_dir / "synthesis_graph.json"
    write_json(outside_graph, {"leaked": True, "secret_payload": "outside"})
    outside_victim_html = outside_dir / "victim.html"
    outside_victim_html.write_text("KEEP_VICTIM", encoding="utf-8")

    # Backup original knowledge dir and replace with symlink to outside_dir
    orig_knowledge_backup = tmp_path / "knowledge-backup"
    shutil.move(str(ws.knowledge_dir), str(orig_knowledge_backup))
    try:
        os.symlink(outside_dir, ws.knowledge_dir, target_is_directory=True)
        symlink_ok = True
    except (OSError, NotImplementedError):
        shutil.move(str(orig_knowledge_backup), str(ws.knowledge_dir))
        symlink_ok = False

    if not symlink_ok:
        pytest.skip("OS does not permit symlink creation")

    with ResearchIntelMcpServer(ws.root) as srv:
        resp_dir = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "sg-sym-dir",
                "method": "resources/read",
                "params": {"uri": "ri://workspace/synthesis-graph"},
            }
        )
        assert resp_dir is not None and "error" in resp_dir
        assert resp_dir["error"]["code"] == INVALID_PARAMS
        assert resp_dir["error"]["data"]["code"] == "WORKSPACE_BOUNDARY_VIOLATION"
        assert "leaked" not in json.dumps(resp_dir)

        # Restore real knowledge/ dir and test symlinked leaf synthesis_graph.json
        ws.knowledge_dir.unlink()
        shutil.move(str(orig_knowledge_backup), str(ws.knowledge_dir))
        os.symlink(outside_graph, ws.knowledge_dir / "synthesis_graph.json")

        resp_leaf = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "sg-sym-leaf",
                "method": "resources/read",
                "params": {"uri": "ri://workspace/synthesis-graph"},
            }
        )
        assert resp_leaf is not None and "error" in resp_leaf
        assert resp_leaf["error"]["code"] == INVALID_PARAMS
        assert resp_leaf["error"]["data"]["code"] == "WORKSPACE_BOUNDARY_VIOLATION"
        assert "leaked" not in json.dumps(resp_leaf)

        # MCP export_artifact(format="report-html", out_rel_path=None) refuses symlinked output
        os.symlink(outside_victim_html, ws.outputs_dir / "evidence-dossier.html")
        with pytest.raises(PathEscapeError):
            export_artifact(
                ws.root,
                format="report-html",
                out_rel_path=None,
                allowed_workspace_root=ws.root,
            )
        assert outside_victim_html.read_text(encoding="utf-8") == "KEEP_VICTIM"


def test_cli_explain_agrimmer_fix_command_valid_in_stats_integrity_live(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import shlex

    from research_intel.audit.stats_integrity import VALID_CHECKS

    rc_exp, rep_exp = _run_cli_json(capsys, ["explain", "A-GRIMMER", "--locale", "en", "--json"])
    assert rc_exp == int(ExitCode.OK)
    fix_cmd = rep_exp["data"]["fix_command"]
    assert "--checks grimmer" in fix_cmd
    assert "agrimmer" not in fix_cmd

    # Every --checks token advertised by any `ri explain` entry must be in VALID_CHECKS
    rc_list, rep_list = _run_cli_json(capsys, ["explain", "--list", "--locale", "en", "--json"])
    assert rc_list == int(ExitCode.OK)
    for code_name in rep_list["data"]["codes"]:
        rc_item, rep_item = _run_cli_json(
            capsys, ["explain", code_name, "--locale", "en", "--json"]
        )
        assert rc_item == int(ExitCode.OK)
        tokens = shlex.split(rep_item["data"]["fix_command"])
        if "--checks" in tokens:
            idx = tokens.index("--checks") + 1
            while idx < len(tokens) and not tokens[idx].startswith("-"):
                assert tokens[idx] in VALID_CHECKS, (
                    f"explain {code_name!r} references unknown check {tokens[idx]!r}"
                )
                idx += 1

    # Execute the exact `ri explain A-GRIMMER` fix_command live against a clean workspace
    ws = _build_rich_workspace(tmp_path, name="ws-agrimmer-live")
    rc_live, rep_live = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--checks",
            "grimmer",
            "--strict",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_live == int(ExitCode.OK)
    assert rep_live["ok"] is True


def test_http_rfc9728_rejects_ascii_control_chars_including_nul(tmp_path: Path) -> None:
    ws = _build_rich_workspace(tmp_path, name="ws-rfc9728-ctrl")
    with ResearchIntelMcpServer(ws.root) as srv:
        bad_base_urls = [
            "https://mcp.example.com/a\x00b",
            "https://mcp.example.com/\x07bell",
            "https://mcp.example.com/\x1fsep",
            "https://mcp.example.com/\x7fdel",
            "\x0bhttps://mcp.example.com",
            "https://mcp.example.com\r\nX-Injected: 1",
            "https://mcp.example.com/has space",
        ]
        for bad_url in bad_base_urls:
            with pytest.raises(ValueError, match="public_base_url"):
                create_streamable_http_app(
                    srv, host="127.0.0.1", port=0, public_base_url=bad_url
                )

        bad_issuers = [
            "https://auth.example.com/a\x00b",
            "https://auth.example.com/\x07bell",
            "https://auth.example.com/\x1fsep",
            "https://auth.example.com/\x7fdel",
            "\x0bhttps://auth.example.com",
            "https://auth.example.com/has space",
        ]
        for bad_issuer in bad_issuers:
            with pytest.raises(ValueError, match="authorization_servers"):
                create_streamable_http_app(
                    srv,
                    host="127.0.0.1",
                    port=0,
                    authorization_servers=[bad_issuer],
                )

