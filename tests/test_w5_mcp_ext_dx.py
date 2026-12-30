"""Wave 5.1 (W5B) tests: MCP SEP-2640 Skills, SEP-2663 Tasks, RFC 9728 OAuth 2.1,
SEP-2243 Mcp-Name, G2 CG5 Non-Strict Privacy Parity, ri completion, ri cache, & G6 CI-G9.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import shutil
import subprocess
import sys
import threading
import types
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from research_intel.adapters.ci_g9_grammar import (
    _is_portable_skill_or_prompt,
    check_ci_g9_cli_and_doc_grammar_drift,
)
from research_intel.audit import capability_gates as cg_mod
from research_intel.audit.capability_gates import evaluate_gates
from research_intel.audit.privacy import scan_workspace_privacy
from research_intel.batch.spec import BatchRunState, StepCheckpoint
from research_intel.cli.app import (
    _COMMAND_SCOPED_VALUE_OPTIONS,
    _VALUE_TAKING_OPTIONS,
    _action_takes_value,
    build_parser,
)
from research_intel.cli.app import main as cli_main
from research_intel.cli.cmd_cache import inspect_cache_status, prune_cache
from research_intel.cli.cmd_completion import (
    generate_bash_completion,
    generate_powershell_completion,
    generate_zsh_completion,
)
from research_intel.core.io_utils import write_json, write_jsonl, write_text_utf8
from research_intel.core.provenance import record_event
from research_intel.core.workspace import Workspace
from research_intel.mcp.mcp_server import ResearchIntelMcpServer
from research_intel.mcp.protocol import (
    DEFAULT_CACHE_SCOPE,
    DEFAULT_DISCOVER_TTL_MS,
    DEFAULT_UI_RESOURCE_URI,
    HEADER_MISMATCH_ERROR,
    INVALID_PARAMS,
    MCP_PROTOCOL_VERSION,
    MCP_SKILLS_EXTENSION_ID,
    MCP_TASKS_EXTENSION_ID,
    MCP_UI_EXTENSION_ID,
    RESULT_TYPE_COMPLETE,
    SKILL_RESOURCE_MIME,
    McpProtocolDispatcher,
)
from research_intel.mcp.tools import TOOL_NAMES, audit_workspace
from research_intel.mcp.transports import (
    OAUTH_BEARER_METHODS_SUPPORTED,
    OAUTH_PROTECTED_RESOURCE_PATH,
    OAUTH_SCOPES_SUPPORTED,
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
from research_intel.schemas.claims import (
    ClaimEntailment,
    ClaimRecord,
    EntailmentStatus,
    EvidenceLink,
)
from research_intel.schemas.common import (
    CliEnvelope,
    EvidenceTier,
    ExitCode,
    GateState,
    VerificationStatus,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_SHA = "a" * 64


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    assert captured.out.strip(), f"Expected JSON stdout for {argv}; stderr={captured.err}"
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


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


def _build_clean_workspace(tmp_path: Path, name: str = "w5-ws") -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / name,
        pack_id="tubitak-2209a",
        locale="en",
        title="Wave 5 Test Workspace",
    )
    src = SourceRecord(
        source_id="src-w5-001",
        citekey="Smith2025",
        csl=CslItem(
            id="Smith2025",
            type="article-journal",
            title="Deterministic Verification in Scientific Workflows",
            author=[CslAuthor(family="Smith", given="Alex")],
            issued=CslIssued(date_parts=[[2025]]),
            DOI="10.1000/w5.001",
        ),
        identifiers=SourceIdentifiers(doi="10.1000/w5.001"),
        files=SourceFiles(
            local_pdf_path="sources/pdfs/paper.pdf",
            pdf_sha256=SAMPLE_SHA,
            ingest_method="oa_api",
        ),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="full_text_parsed",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            reconciliation_score=0.99,
            retraction_status="clean",
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
    )
    ws.save_catalog(SourceCatalog(sources=[src]))
    ev = EvidenceUnit(
        evidence_id="ev-w5-001",
        source_id="src-w5-001",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="quote",
        verbatim_quote="Deterministic checks prevent silent regression.",
        anchor=SourceSpan(
            parser_engine="pypdfium2",
            doc_sha256=SAMPLE_SHA,
            page_no=1,
            charspan=(0, 46),
            anchor_status="exact_match",
        ),
        anchor_verified=True,
        data_origin="literature_extracted",
    )
    write_jsonl(ws.evidence_path, [ev])
    clm = ClaimRecord(
        claim_id="clm-w5-001",
        statement="Deterministic checks prevent silent regression.",
        modality="methodological",
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        evidence_links=[EvidenceLink(evidence_id="ev-w5-001", relation="supports")],
        entailment=ClaimEntailment(
            status=EntailmentStatus.SUPPORTED,
            deterministic_numbers_ok=True,
            tier_overclaim_ok=True,
            rationale="Direct verbatim match.",
            verifier_model="claude-sonnet-4-6",
        ),
    )
    write_jsonl(ws.claims_path, [clm])
    record_event(
        ws,
        activity_type="source_verify",
        tool_name="ri verify catalog",
        summary_note="Verified sample catalog cleanly.",
    )
    return ws


def _install_mock_pack_runner(monkeypatch: pytest.MonkeyPatch, *, ok: bool = True) -> None:
    import research_intel.packs  # noqa: F401

    runner_mod = types.ModuleType("research_intel.packs.runner")

    def _validate_active_pack(
        ws: Workspace, *, stage: str | None = None, strict: bool = False
    ) -> dict[str, Any]:
        del ws
        return {
            "ok": ok,
            "pack_id": "tubitak-2209a",
            "errors": [] if ok else ["mock pack error"],
            "warnings": [],
            "checks": {"stage": stage, "strict": strict},
        }

    runner_mod.validate_active_pack = _validate_active_pack  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "research_intel.packs.runner", runner_mod)


def _seed_batch_run(
    ws: Workspace,
    *,
    run_id: str,
    status: str,
    batch_name: str = "nightly-audit",
    started_at: str = "2026-12-30T07:00:00Z",
    finished_at: str | None = "2026-12-30T07:01:00Z",
    exit_code: int = 0,
    steps: list[StepCheckpoint] | None = None,
) -> Path:
    runs_dir = ws.research_dir / "batch-runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    state = BatchRunState(
        run_id=run_id,
        batch_name=batch_name,
        spec_sha256="b" * 64,
        status=status,  # type: ignore[arg-type]
        started_at=started_at,
        finished_at=finished_at,
        exit_code=exit_code,
        steps=steps
        or [
            StepCheckpoint(
                step_id="step-verify",
                kind="verify_catalog",
                status="passed" if status != "pending" else "pending",
                exit_code=0 if status != "pending" else None,
                duration_ms=12.5,
            )
        ],
    )
    cp_path = runs_dir / f"{run_id}.json"
    write_json(cp_path, state)
    return cp_path


# ---------------------------------------------------------------------------
# 1. MCP SEP-2640 Skills Extension (skills/list, skills/get, skill://)
# ---------------------------------------------------------------------------


def test_mcp_sep2640_skills_discovery_get_and_resource_read(tmp_path: Path) -> None:
    ws = _build_clean_workspace(tmp_path)
    with ResearchIntelMcpServer(ws.root) as srv:
        # Both initialize and server/discover advertise UI, Skills, and Tasks extensions
        # while preserving the exact 5 coarse-grained tools.
        for method in ("initialize", "server/discover"):
            resp = srv.handle_request({"jsonrpc": "2.0", "id": method, "method": method})
            assert resp is not None and "error" not in resp
            ext = resp["result"]["capabilities"]["extensions"]
            assert MCP_UI_EXTENSION_ID in ext
            assert MCP_SKILLS_EXTENSION_ID in ext
            assert MCP_TASKS_EXTENSION_ID in ext
            assert "skills/list" in ext[MCP_SKILLS_EXTENSION_ID]["methods"]
            assert "skills/get" in ext[MCP_SKILLS_EXTENSION_ID]["methods"]
            assert "tasks/list" in ext[MCP_TASKS_EXTENSION_ID]["methods"]
            assert "tasks/get" in ext[MCP_TASKS_EXTENSION_ID]["methods"]
            if method == "server/discover":
                assert [t["name"] for t in resp["result"]["tools"]] == list(TOOL_NAMES)
                assert len(resp["result"]["tools"]) == 5
                assert len(resp["result"]["skills"]) == 16

        # skills/list returns all 16 flat canonical skills with SEP-2640 + SEP-2549 metadata
        slist = srv.handle_request({"jsonrpc": "2.0", "id": "s-list", "method": "skills/list"})
        assert slist is not None and "error" not in slist
        res = slist["result"]
        assert res["cacheScope"] == DEFAULT_CACHE_SCOPE == "private"
        assert res["ttlMs"] == DEFAULT_DISCOVER_TTL_MS
        skills = res["skills"]
        assert len(skills) == 16
        by_name = {s["name"]: s for s in skills}
        assert "init-research-workspace" in by_name
        assert "verify-academic-sources" in by_name
        assert "tubitak-2209a-prepare-proposal" in by_name
        for name, item in by_name.items():
            assert item["uri"] == f"skill://{name}"
            assert item["cacheScope"] == "private"
            assert item["ttlMs"] == DEFAULT_DISCOVER_TTL_MS
            assert isinstance(item["description"], str) and len(item["description"]) > 10

        # skills/get returns path-confined SKILL.md + references listing
        sget = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "s-get",
                "method": "skills/get",
                "params": {"name": "verify-academic-sources"},
            }
        )
        assert sget is not None and "error" not in sget
        g_res = sget["result"]
        assert g_res["resultType"] == RESULT_TYPE_COMPLETE
        assert g_res["name"] == "verify-academic-sources"
        assert g_res["uri"] == "skill://verify-academic-sources"
        assert g_res["mimeType"] == SKILL_RESOURCE_MIME
        assert "name: verify-academic-sources" in g_res["content"]
        ref_names = [r["name"] for r in g_res["references"]]
        assert "evidence-tiers.md" in ref_names

        # skills/get with explicit reference parameter reads confined reference file
        sref = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "s-ref",
                "method": "skills/get",
                "params": {
                    "name": "verify-academic-sources",
                    "reference": "evidence-tiers.md",
                },
            }
        )
        assert sref is not None and "error" not in sref
        assert sref["result"]["uri"] == "skill://verify-academic-sources/references/evidence-tiers.md"
        assert len(sref["result"]["content"]) > 50

        # resources/list exposes ui:// AND all 16 skill:// URIs
        rlist = srv.handle_request({"jsonrpc": "2.0", "id": "r-list", "method": "resources/list"})
        assert rlist is not None
        uris = {r["uri"] for r in rlist["result"]["resources"]}
        assert DEFAULT_UI_RESOURCE_URI in uris
        assert "skill://init-research-workspace" in uris
        assert sum(1 for u in uris if u.startswith("skill://")) == 16

        # resources/read supports skill://<name> and skill://<name>/references/<ref.md>
        rread = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "r-skill",
                "method": "resources/read",
                "params": {"uri": "skill://init-research-workspace"},
            }
        )
        assert rread is not None and "error" not in rread
        assert rread["result"]["resultType"] == RESULT_TYPE_COMPLETE
        assert rread["result"]["cacheScope"] == "private"
        assert rread["result"]["contents"][0]["uri"] == "skill://init-research-workspace"
        assert rread["result"]["contents"][0]["mimeType"] == SKILL_RESOURCE_MIME
        assert "init-research-workspace" in rread["result"]["contents"][0]["text"]

        rread_ref = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "r-skill-ref",
                "method": "resources/read",
                "params": {"uri": "skill://verify-academic-sources/references/evidence-tiers.md"},
            }
        )
        assert rread_ref is not None and "error" not in rread_ref
        assert (
            rread_ref["result"]["contents"][0]["uri"]
            == "skill://verify-academic-sources/references/evidence-tiers.md"
        )


@pytest.mark.parametrize(
    "bad_name",
    [
        "../etc/passwd",
        "..\\secret",
        "init-research-workspace/../secret",
        "..",
        "/etc/passwd",
        "Bad_Skill_Name",
        "",
        "nonexistent-skill-name",
        "init-research-workspace\x00.md",
    ],
)
def test_mcp_sep2640_skills_rejects_traversal_and_invalid_names(
    tmp_path: Path,
    bad_name: str,
) -> None:
    ws = _build_clean_workspace(tmp_path)
    with ResearchIntelMcpServer(ws.root) as srv:
        resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "bad-skill",
                "method": "skills/get",
                "params": {"name": bad_name},
            }
        )
        assert resp is not None and "error" in resp
        assert resp["error"]["code"] == INVALID_PARAMS

        res_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "bad-uri",
                "method": "resources/read",
                "params": {"uri": f"skill://{bad_name}"},
            }
        )
        assert res_resp is not None and "error" in res_resp
        assert res_resp["error"]["code"] == INVALID_PARAMS


def test_mcp_sep2640_skills_rejects_symlink_escape(tmp_path: Path) -> None:
    ws = _build_clean_workspace(tmp_path)
    fake_skills = tmp_path / "skills_dir"
    fake_skills.mkdir()
    secret_file = tmp_path / "secret.md"
    write_text_utf8(secret_file, "TOP SECRET\n")
    evil_dir = fake_skills / "evil-skill"
    evil_dir.mkdir()
    try:
        (evil_dir / "SKILL.md").symlink_to(secret_file)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    disp = McpProtocolDispatcher(ws.root, skills_root=fake_skills)
    assert disp.list_skills() == []
    resp = disp.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "sym-1",
            "method": "skills/get",
            "params": {"name": "evil-skill"},
        }
    )
    assert resp is not None and "error" in resp
    assert resp["error"]["code"] == INVALID_PARAMS


# ---------------------------------------------------------------------------
# 2. MCP SEP-2663 Async Tasks (tasks/list, tasks/get)
# ---------------------------------------------------------------------------


def test_mcp_sep2663_tasks_list_get_status_mapping_and_traversal_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_tok = "oa-task-secret-99887766"
    monkeypatch.setenv("OPENALEX_API_KEY", secret_tok)
    ws = _build_clean_workspace(tmp_path)
    ws_other = _build_clean_workspace(tmp_path, name="other-ws")

    _seed_batch_run(
        ws,
        run_id="run-completed-01",
        status="passed",
        started_at="2026-12-30T06:00:00Z",
        finished_at="2026-12-30T06:02:00Z",
        exit_code=0,
        steps=[
            StepCheckpoint(step_id="s1", kind="verify_catalog", status="passed", exit_code=0),
            StepCheckpoint(step_id="s2", kind="check_gates", status="passed", exit_code=0),
        ],
    )
    _seed_batch_run(
        ws,
        run_id="run-working-02",
        status="running",
        started_at="2026-12-30T07:00:00Z",
        finished_at=None,
        exit_code=0,
        steps=[
            StepCheckpoint(step_id="s1", kind="verify_catalog", status="passed", exit_code=0),
            StepCheckpoint(step_id="s2", kind="rebuild_index", status="pending"),
        ],
    )
    _seed_batch_run(
        ws,
        run_id="run-failed-03",
        status="failed",
        started_at="2026-12-30T08:00:00Z",
        finished_at="2026-12-30T08:00:10Z",
        exit_code=4,
        steps=[
            StepCheckpoint(
                step_id="s1",
                kind="check_gates",
                status="failed",
                exit_code=4,
                error=f"Gate blocked with leaked key {secret_tok}",
            ),
        ],
    )

    with ResearchIntelMcpServer(ws.root) as srv:
        # tasks/list returns newest-first with mapped MCP task statuses & progress
        tlist = srv.handle_request({"jsonrpc": "2.0", "id": "t-list", "method": "tasks/list"})
        assert tlist is not None and "error" not in tlist
        tasks = tlist["result"]["tasks"]
        assert [t["taskId"] for t in tasks] == [
            "run-failed-03",
            "run-working-02",
            "run-completed-01",
        ]
        by_id = {t["taskId"]: t for t in tasks}
        assert by_id["run-completed-01"]["status"] == "completed"
        assert by_id["run-completed-01"]["progress"] == {
            "completed": 2,
            "total": 2,
            "percent": 100.0,
        }
        assert by_id["run-completed-01"]["result"] is not None
        assert by_id["run-completed-01"]["error"] is None

        assert by_id["run-working-02"]["status"] == "working"
        assert by_id["run-working-02"]["progress"] == {
            "completed": 1,
            "total": 2,
            "percent": 50.0,
        }
        assert by_id["run-working-02"]["updatedAt"] == "2026-12-30T07:00:00Z"

        assert by_id["run-failed-03"]["status"] == "failed"
        assert by_id["run-failed-03"]["error"]["code"] == "BATCH_TASK_FAILED"
        assert secret_tok not in json.dumps(by_id["run-failed-03"])

        # tasks/list status filter
        tlist_work = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "t-filter",
                "method": "tasks/list",
                "params": {"status": "working"},
            }
        )
        assert tlist_work is not None
        assert [t["taskId"] for t in tlist_work["result"]["tasks"]] == ["run-working-02"]

        # tasks/get returns single task object
        tget = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "t-get",
                "method": "tasks/get",
                "params": {"taskId": "run-completed-01"},
            }
        )
        assert tget is not None and "error" not in tget
        assert tget["result"]["resultType"] == RESULT_TYPE_COMPLETE
        assert tget["result"]["taskId"] == "run-completed-01"
        assert tget["result"]["status"] == "completed"
        assert tget["result"]["createdAt"] == "2026-12-30T06:00:00Z"
        assert tget["result"]["updatedAt"] == "2026-12-30T06:02:00Z"

        # Strict run_id validation rejects traversal, Windows reserved names, missing, unknown
        for bad_id in ("../escape", "..\\escape", "a/b", "CON", "NUL.json", "", "unknown-run"):
            bad = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": f"bad-{bad_id}",
                    "method": "tasks/get",
                    "params": {"taskId": bad_id},
                }
            )
            assert bad is not None and "error" in bad
            assert bad["error"]["code"] == INVALID_PARAMS

        # Out-of-boundary workspace_root rejected
        esc = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "esc-1",
                "method": "tasks/list",
                "params": {"workspace_root": str(ws_other.root)},
            }
        )
        assert esc is not None and "error" in esc
        assert esc["error"]["code"] == INVALID_PARAMS
        assert esc["error"]["data"]["code"] == "WORKSPACE_BOUNDARY_VIOLATION"


# ---------------------------------------------------------------------------
# 3. RFC 9728 OAuth 2.1 Protected Resource Metadata & SEP-2243 Mcp-Name
# ---------------------------------------------------------------------------


def test_http_oauth_protected_resource_and_sep2243_skills_tasks_mcp_name(
    tmp_path: Path,
) -> None:
    ws = _build_clean_workspace(tmp_path)
    _seed_batch_run(ws, run_id="http-task-42", status="passed")
    token = "w5-bearer-secret-token-7788"

    server = ResearchIntelMcpServer(ws.root)
    httpd = create_streamable_http_app(
        server,
        host="127.0.0.1",
        port=0,
        require_auth=True,
        expected_token=token,
        allowed_origins=["https://client.example.org"],
    )
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        # 1. GET /.well-known/oauth-protected-resource is strictly unauthenticated (RFC 9728)
        for path in (OAUTH_PROTECTED_RESOURCE_PATH, f"{OAUTH_PROTECTED_RESOURCE_PATH}/mcp"):
            status, hdrs, body = _http_call(
                f"{base_url}{path}",
                method="GET",
                headers={"Origin": "https://client.example.org"},
            )
            assert status == 200
            assert hdrs.get("access-control-allow-origin") == "https://client.example.org"
            assert body["resource"] == f"http://127.0.0.1:{port}/mcp"
            assert body["bearer_methods_supported"] == list(OAUTH_BEARER_METHODS_SUPPORTED)
            assert body["bearer_methods_supported"] == ["header"]
            assert body["scopes_supported"] == list(OAUTH_SCOPES_SUPPORTED)
            assert body["scopes_supported"] == ["research-intel:read", "research-intel:write"]
            assert body["mcp_protocol_version"] == MCP_PROTOCOL_VERSION

        # 2. RFC 9728 endpoint STILL enforces Origin / Host anti-CSRF & DNS-rebinding guards
        status, _, body = _http_call(
            f"{base_url}{OAUTH_PROTECTED_RESOURCE_PATH}",
            method="GET",
            headers={"Origin": "https://evil.attacker.invalid"},
        )
        assert status == 403
        assert body["error"] == "forbidden_origin"

        # 3. POST /mcp STILL fails closed without Bearer token
        status, _, _ = _http_call(
            f"{base_url}/mcp",
            body={"jsonrpc": "2.0", "id": "unauth", "method": "skills/list"},
        )
        assert status == 401

        auth_hdrs = {
            "Authorization": f"Bearer {token}",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }

        # 4. SEP-2243 Mcp-Name on skills/get: match -> 200, mismatch -> 400 (-32020)
        status, _, body = _http_call(
            f"{base_url}/mcp",
            body={
                "jsonrpc": "2.0",
                "id": "sk-ok",
                "method": "skills/get",
                "params": {"name": "init-research-workspace"},
            },
            headers={
                **auth_hdrs,
                "Mcp-Method": "skills/get",
                "Mcp-Name": "init-research-workspace",
            },
        )
        assert status == 200
        assert body["result"]["name"] == "init-research-workspace"

        status, _, body = _http_call(
            f"{base_url}/mcp",
            body={
                "jsonrpc": "2.0",
                "id": "sk-bad",
                "method": "skills/get",
                "params": {"name": "init-research-workspace"},
            },
            headers={
                **auth_hdrs,
                "Mcp-Method": "skills/get",
                "Mcp-Name": "verify-academic-sources",
            },
        )
        assert status == 400
        assert body["error"]["code"] == HEADER_MISMATCH_ERROR

        # 5. SEP-2243 Mcp-Name on tasks/get: match -> 200, mismatch -> 400 (-32020)
        status, _, body = _http_call(
            f"{base_url}/mcp",
            body={
                "jsonrpc": "2.0",
                "id": "tk-ok",
                "method": "tasks/get",
                "params": {"taskId": "http-task-42"},
            },
            headers={
                **auth_hdrs,
                "Mcp-Method": "tasks/get",
                "Mcp-Name": "http-task-42",
            },
        )
        assert status == 200
        assert body["result"]["taskId"] == "http-task-42"
        assert body["result"]["status"] == "completed"

        status, _, body = _http_call(
            f"{base_url}/mcp",
            body={
                "jsonrpc": "2.0",
                "id": "tk-bad",
                "method": "tasks/get",
                "params": {"taskId": "http-task-42"},
            },
            headers={
                **auth_hdrs,
                "Mcp-Method": "tasks/get",
                "Mcp-Name": "wrong-task-id",
            },
        )
        assert status == 400
        assert body["error"]["code"] == HEADER_MISMATCH_ERROR
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        server.close()


# ---------------------------------------------------------------------------
# 4. G2: CG5 Non-Strict Privacy Scope Unification
# ---------------------------------------------------------------------------


def test_g2_cg5_nonstrict_privacy_parity_across_gates_check_all_and_mcp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_mock_pack_runner(monkeypatch, ok=True)
    ws = _build_clean_workspace(tmp_path)

    # Inject a privacy finding ONLY under outputs/ (provenance stays 100% clean)
    write_text_utf8(
        ws.outputs_dir / "draft.md",
        "# Draft\n\nContact reviewer@example.org for supplemental notes.\n",
    )

    # 1. Non-strict `ri check gates` -> CG5 PASS
    rc_gates, rep_gates = _run_cli_json(
        capsys,
        ["check", "gates", "--workspace", str(ws.root), "--json"],
    )
    assert rc_gates == int(ExitCode.OK)
    assert rep_gates["capability_gates"]["CG5_PACK_VALIDATED"] == "passed"
    assert ws.load_state().capability_gates.CG5_PACK_VALIDATED.status is GateState.PASS

    # 2. Non-strict `ri check all` -> CG5 MUST ALSO PASS (and persist PASS),
    # while overall `check all` still flags the workspace privacy error.
    rc_all, rep_all = _run_cli_json(
        capsys,
        [
            "check",
            "all",
            "--workspace",
            str(ws.root),
            "--skip",
            "writing,stats-integrity,claim-drift,living-watch,provenance-chain",
            "--json",
        ],
    )
    assert rc_all == int(ExitCode.GATE_BLOCKED)
    assert rep_all["capability_gates"]["CG5_PACK_VALIDATED"] == "passed"
    assert rep_all["data"]["gates"]["CG5_PACK_VALIDATED"]["ok"] is True
    assert rep_all["data"]["privacy"]["ok"] is False
    assert ws.load_state().capability_gates.CG5_PACK_VALIDATED.status is GateState.PASS

    # 3. Non-strict MCP `audit_workspace` -> IDENTICAL CG5 PASS decision
    env_mcp = audit_workspace(ws.root, strict=False, allowed_workspace_root=ws.root)
    assert env_mcp.capability_gates is not None
    assert env_mcp.capability_gates["CG5_PACK_VALIDATED"] == "passed"
    assert env_mcp.data["gates"]["CG5_PACK_VALIDATED"]["ok"] is True
    assert env_mcp.data["privacy"]["ok"] is False
    assert env_mcp.exit_code == int(ExitCode.GATE_BLOCKED)

    # 4. Strict mode -> ALL THREE fail CG5 identically on outputs/ privacy violation
    rc_gates_s, rep_gates_s = _run_cli_json(
        capsys,
        ["check", "gates", "--workspace", str(ws.root), "--strict", "--json"],
    )
    assert rc_gates_s == int(ExitCode.GATE_BLOCKED)
    assert rep_gates_s["capability_gates"]["CG5_PACK_VALIDATED"] == "failed"

    rc_all_s, rep_all_s = _run_cli_json(
        capsys,
        [
            "check",
            "all",
            "--workspace",
            str(ws.root),
            "--strict",
            "--skip",
            "writing,stats-integrity,claim-drift,living-watch,provenance-chain",
            "--json",
        ],
    )
    assert rc_all_s == int(ExitCode.GATE_BLOCKED)
    assert rep_all_s["capability_gates"]["CG5_PACK_VALIDATED"] == "failed"

    env_mcp_s = audit_workspace(ws.root, strict=True, allowed_workspace_root=ws.root)
    assert env_mcp_s.capability_gates is not None
    assert env_mcp_s.capability_gates["CG5_PACK_VALIDATED"] == "failed"

    # 5. Pre-computed multi-scope privacy_report in non-strict mode does NOT trigger rescan,
    # while a privacy_report missing 'provenance' scope safely falls back to scan_provenance.
    full_priv = scan_workspace_privacy(ws)
    prov_calls = 0
    orig_scan_prov = cg_mod.scan_provenance

    def _spy_prov(*args: Any, **kwargs: Any) -> Any:
        nonlocal prov_calls
        prov_calls += 1
        return orig_scan_prov(*args, **kwargs)

    monkeypatch.setattr(cg_mod, "scan_provenance", _spy_prov)
    rep_direct = evaluate_gates(
        ws,
        gates=["CG5_PACK_VALIDATED"],
        strict=False,
        persist=False,
        privacy_report=full_priv,
    )
    assert rep_direct["ok"] is True
    assert prov_calls == 0

    outputs_only_priv = scan_workspace_privacy(ws, scopes=["outputs"])
    rep_fallback = evaluate_gates(
        ws,
        gates=["CG5_PACK_VALIDATED"],
        strict=False,
        persist=False,
        privacy_report=outputs_only_priv,
    )
    assert rep_fallback["ok"] is True
    assert prov_calls == 1


# ---------------------------------------------------------------------------
# 5. CLI DX: ri completion, ri cache & _VALUE_TAKING_OPTIONS parity
# ---------------------------------------------------------------------------


def test_ri_completion_bash_zsh_powershell_and_out_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = build_parser(eager=True)
    bash_s = generate_bash_completion(parser)
    zsh_s = generate_zsh_completion(parser)
    ps_s = generate_powershell_completion(parser)

    # Dynamic parser introspection includes new Wave 4 & Wave 5 commands & flags
    for script in (bash_s, zsh_s, ps_s):
        for expected in (
            "appraisal",
            "cache",
            "completion",
            "--older-than-days",
            "--max-mb",
            "--strict",
            "powershell",
        ):
            assert expected in script

    # Generated bash completion passes real `bash -n` syntax validation on POSIX hosts
    bash_bin = shutil.which("bash") if sys.platform != "win32" else None
    if bash_bin is not None:
        proc = subprocess.run(
            [bash_bin, "-n"],
            input=bash_s,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    assert zsh_s.startswith("#compdef ri\n")
    assert "compdef _ri ri" in zsh_s
    assert "Register-ArgumentCompleter -Native -CommandName 'ri'" in ps_s
    assert "CompletionResult" in ps_s

    # CLI raw stdout mode emits valid script directly
    rc_raw = cli_main(["completion", "bash"])
    raw_out = capsys.readouterr().out
    assert rc_raw == int(ExitCode.OK)
    assert "_ri_completions()" in raw_out

    # CLI --json + --out writes pure LF UTF-8 script and emits structured envelope
    out_file = tmp_path / "completions" / "_ri.zsh"
    rc_out, payload = _run_cli_json(
        capsys,
        ["completion", "zsh", "--out", str(out_file), "--json"],
    )
    assert rc_out == int(ExitCode.OK)
    assert payload["ok"] is True
    assert payload["data"]["shell"] == "zsh"
    assert payload["data"]["commands_count"] >= 25
    assert out_file.is_file()
    raw_bytes = out_file.read_bytes()
    assert b"\r\n" not in raw_bytes
    assert raw_bytes.decode("utf-8").startswith("#compdef ri\n")

    # Missing subcommand -> Exit 2 JSON error
    rc_missing, err_payload = _run_cli_json(capsys, ["completion", "--json"])
    assert rc_missing == int(ExitCode.USAGE_ERROR)
    assert err_payload["errors"][0]["code"] == "MISSING_SUBCOMMAND"


def test_ri_cache_status_prune_safety_and_zero_http_client_import(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Zero overlap contract: cli/cmd_cache.py MUST NOT import discovery/http_client.py
    cache_mod_path = REPO_ROOT / "src" / "research_intel" / "cli" / "cmd_cache.py"
    tree = ast.parse(cache_mod_path.read_text(encoding="utf-8"))
    imported_mods: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_mods.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_mods.append(node.module)
    assert not any("discovery" in m or "http_client" in m for m in imported_mods), imported_mods

    # 2. Seed cache directory with mixed old, fresh, negative, etag, corrupt, & non-cache files
    ws = _build_clean_workspace(tmp_path)
    ws.cache_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)

    def _hex_name(ch: str) -> str:
        return f"{ch * 64}.json"

    old_ts = (now - timedelta(days=12)).isoformat().replace("+00:00", "Z")
    mid_ts = (now - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    fresh_ts = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")

    old_file = ws.cache_dir / _hex_name("1")
    write_text_utf8(
        old_file,
        json.dumps(
            {
                "url": "https://api.crossref.org/works/10.1000/old",
                "fetched_utc": old_ts,
                "status_code": 200,
                "content_type": "json",
                "body": {"pad": "x" * 4000},
            }
        ),
    )

    mid_file = ws.cache_dir / _hex_name("2")
    write_text_utf8(
        mid_file,
        json.dumps(
            {
                "url": "https://api.openalex.org/works/W123",
                "fetched_utc": mid_ts,
                "status_code": 404,
                "negative": True,
                "content_type": "json",
                "body": {"pad": "y" * 4000},
            }
        ),
    )

    fresh_file = ws.cache_dir / _hex_name("3")
    write_text_utf8(
        fresh_file,
        json.dumps(
            {
                "url": "https://api.openalex.org/works/W456",
                "fetched_utc": fresh_ts,
                "status_code": 200,
                "etag": '"abc-etag-1"',
                "content_type": "json",
                "body": {"pad": "z" * 4000},
            }
        ),
    )

    corrupt_file = ws.cache_dir / _hex_name("4")
    write_text_utf8(corrupt_file, "{truncated-json")
    old_epoch = (now - timedelta(days=10)).timestamp()
    os.utime(corrupt_file, (old_epoch, old_epoch))

    # Non-cache files that MUST NEVER be deleted by `ri cache prune`
    rw_csv = ws.cache_dir / "retraction_watch.csv"
    rw_etag = ws.cache_dir / "retraction_watch.csv.etag"
    user_json = ws.cache_dir / "custom_notes.json"
    tmp_atomic = ws.cache_dir / ".ri_tmp_inprogress.json"
    sub_watch = ws.cache_dir / "pack-watch" / "t01.html"
    write_text_utf8(rw_csv, "Record ID,Title\n")
    write_text_utf8(rw_etag, '"etag-rw"\n')
    write_text_utf8(user_json, json.dumps({"user_note": "keep me"}))
    write_text_utf8(tmp_atomic, "{}")
    write_text_utf8(sub_watch, "<html>keep</html>")

    # 3. `ri cache status --json`
    rc_st, st_payload = _run_cli_json(
        capsys,
        ["cache", "status", "--workspace", str(ws.root), "--json"],
    )
    assert rc_st == int(ExitCode.OK)
    st_data = st_payload["data"]
    assert st_data["exists"] is True
    assert st_data["entry_count"] == 4
    assert st_data["valid_entries"] == 3
    assert st_data["corrupt_entries"] == 1
    assert st_data["negative_entries"] == 1
    assert st_data["etag_entries"] == 1
    assert st_data["non_cache_files"] == 4  # rw_csv, rw_etag, user_json, tmp_atomic
    assert st_data["total_bytes"] > 12_000
    assert st_data["age_buckets"] == {"lt_24h": 1, "d1_to_7d": 1, "gt_7d": 2}

    # 4. `ri cache prune --older-than-days 7 --dry-run --json` does NOT delete anything
    rc_dry, dry_payload = _run_cli_json(
        capsys,
        [
            "cache",
            "prune",
            "--older-than-days",
            "7",
            "--dry-run",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_dry == int(ExitCode.OK)
    assert dry_payload["data"]["dry_run"] is True
    assert dry_payload["data"]["pruned_count"] == 2
    assert old_file.is_file() and corrupt_file.is_file()

    # 5. Live `ri cache prune --older-than-days 7 --json` removes ONLY the 2 >7d cache files
    rc_pr, pr_payload = _run_cli_json(
        capsys,
        ["cache", "prune", "--older-than-days", "7", "--workspace", str(ws.root), "--json"],
    )
    assert rc_pr == int(ExitCode.OK)
    assert pr_payload["data"]["pruned_count"] == 2
    assert pr_payload["data"]["remaining_entries"] == 2
    assert not old_file.exists()
    assert not corrupt_file.exists()
    assert mid_file.is_file()
    assert fresh_file.is_file()

    # 6. `ri cache prune --max-mb` evicts oldest remaining cache file first (mid before fresh)
    fresh_size = fresh_file.stat().st_size
    budget_mb = (fresh_size + 256) / (1024.0 * 1024.0)
    pr_mb = prune_cache(ws, max_mb=budget_mb, dry_run=False)
    assert pr_mb["pruned_count"] == 1
    assert pr_mb["pruned_files"] == [mid_file.name]
    assert not mid_file.exists()
    assert fresh_file.is_file()

    # All non-cache files remain 100% untouched even after `--max-mb 0`
    rc_zero, zero_payload = _run_cli_json(
        capsys,
        ["cache", "prune", "--max-mb", "0", "--workspace", str(ws.root), "--json"],
    )
    assert rc_zero == int(ExitCode.OK)
    assert zero_payload["data"]["remaining_entries"] == 0
    assert not fresh_file.exists()
    for preserved in (rw_csv, rw_etag, user_json, tmp_atomic, sub_watch):
        assert preserved.is_file(), f"Non-cache file unexpectedly removed: {preserved}"

    # 7. Invalid negative arguments fail closed with Exit 2
    rc_bad, bad_payload = _run_cli_json(
        capsys,
        ["cache", "prune", "--older-than-days", "-2", "--workspace", str(ws.root), "--json"],
    )
    assert rc_bad == int(ExitCode.USAGE_ERROR)
    assert bad_payload["errors"][0]["code"] == "INVALID_PRUNE_OPTION"

    # Empty cache status still returns cleanly
    st_after = inspect_cache_status(ws)
    assert st_after["entry_count"] == 0


def test_value_taking_options_exact_live_parser_parity() -> None:
    parser = build_parser(eager=True)
    live_val_opts: set[str] = set()
    live_bool_opts: set[str] = set()

    def _walk(node: argparse.ArgumentParser) -> None:
        for action in node._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sp in action.choices.values():
                    if isinstance(sp, argparse.ArgumentParser):
                        _walk(sp)
                continue
            if not action.option_strings:
                continue
            if _action_takes_value(action):
                live_val_opts.update(action.option_strings)
            else:
                live_bool_opts.update(action.option_strings)

    _walk(parser)
    known = set(_VALUE_TAKING_OPTIONS) | set(_COMMAND_SCOPED_VALUE_OPTIONS)
    assert sorted(live_val_opts - known) == []
    assert sorted(_VALUE_TAKING_OPTIONS - live_val_opts) == []
    assert "--older-than-days" in _VALUE_TAKING_OPTIONS
    assert "--max-mb" in _VALUE_TAKING_OPTIONS


# ---------------------------------------------------------------------------
# 6. G6: Tightened CI-G9 Bare-`ri` Enforcement Across */references/*.md
# ---------------------------------------------------------------------------


def test_g6_ci_g9_bans_uv_run_ri_in_skill_references_and_passes_live_repo(tmp_path: Path) -> None:
    # Helper checks both core and pack reference paths while keeping root docs exempt
    assert _is_portable_skill_or_prompt(
        ".agents/skills/sample-skill/references/guide.md",
        Path("guide.md"),
    )
    assert _is_portable_skill_or_prompt(
        "packs/demo-pack/skills/demo-pack-run/references/ops.md",
        Path("ops.md"),
    )
    assert not _is_portable_skill_or_prompt("AGENTS.md", Path("AGENTS.md"))
    assert not _is_portable_skill_or_prompt(
        "packs/demo-pack/templates/report.md",
        Path("report.md"),
    )

    # Temp repo with `uv run ri` inside a skill references/*.md MUST fail CI-G9
    repo = tmp_path / "repo-g6"
    core_ref = repo / ".agents" / "skills" / "sample-skill" / "references" / "guide.md"
    pack_ref = repo / "packs" / "demo-pack" / "skills" / "demo-pack-run" / "references" / "ops.md"
    write_text_utf8(
        repo / ".agents" / "skills" / "sample-skill" / "SKILL.md",
        "---\nname: sample-skill\ndescription: Sample.\n---\nRun `ri status --json`.\n",
    )
    write_text_utf8(
        core_ref,
        "# Guide\n\n```bash\nuv run ri status --json\n```\n",
    )
    write_text_utf8(
        pack_ref,
        "# Pack Ops\n\nRun `uv run --frozen ri cache status --json`.\n",
    )

    g9_fail = check_ci_g9_cli_and_doc_grammar_drift(repo)
    assert g9_fail.passed is False
    assert any(
        "references/guide.md" in v and "Hardcoded 'uv run ri' is forbidden" in v
        for v in g9_fail.violations
    ), g9_fail.violations
    assert any(
        "references/ops.md" in v and "Hardcoded 'uv run ri' is forbidden" in v
        for v in g9_fail.violations
    ), g9_fail.violations

    # Cleaning to bare `ri` makes CI-G9 pass cleanly
    write_text_utf8(core_ref, "# Guide\n\n```bash\nri status --json\n```\n")
    write_text_utf8(pack_ref, "# Pack Ops\n\nRun `ri cache status --json`.\n")
    g9_pass = check_ci_g9_cli_and_doc_grammar_drift(repo)
    assert g9_pass.passed is True, g9_pass.violations

    # Live repository passes tightened CI-G9 cleanly
    live_g9 = check_ci_g9_cli_and_doc_grammar_drift(REPO_ROOT)
    assert live_g9.passed is True, live_g9.violations


# ---------------------------------------------------------------------------
# 7. Wave 5.1 Security & DX Hardening Regressions (Fixes 5–7)
# ---------------------------------------------------------------------------


def test_mcp_tasks_redacts_secrets_in_batch_name_and_nested_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 5a: OPENALEX_API_KEY embedded in batch_name or stepId MUST be redacted in both
    tasks/list and tasks/get.
    """
    secret_tok = "oa-secret-batchname-88776655"
    monkeypatch.setenv("OPENALEX_API_KEY", secret_tok)
    ws = _build_clean_workspace(tmp_path, name="mcp-task-redact-ws")

    _seed_batch_run(
        ws,
        run_id="run-secret-name-01",
        status="passed",
        batch_name=f"nightly-sync-with-{secret_tok}",
        steps=[
            StepCheckpoint(
                step_id=f"step-{secret_tok}",
                kind="verify_catalog",
                status="passed",
                exit_code=0,
            )
        ],
    )

    with ResearchIntelMcpServer(ws.root) as srv:
        tlist = srv.handle_request({"jsonrpc": "2.0", "id": "tl-red", "method": "tasks/list"})
        assert tlist is not None and "error" not in tlist
        assert secret_tok not in json.dumps(tlist)
        task_item = tlist["result"]["tasks"][0]
        assert "[REDACTED]" in task_item["name"]
        assert "[REDACTED]" in task_item["result"]["batchName"]
        assert "[REDACTED]" in task_item["result"]["steps"][0]["stepId"]

        tget = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": "tg-red",
                "method": "tasks/get",
                "params": {"taskId": "run-secret-name-01"},
            }
        )
        assert tget is not None and "error" not in tget
        assert secret_tok not in json.dumps(tget)
        assert "[REDACTED]" in tget["result"]["name"]
        assert "[REDACTED]" in tget["result"]["result"]["batchName"]
        assert "[REDACTED]" in tget["result"]["result"]["steps"][0]["stepId"]


def test_mcp_skills_excludes_intra_dir_symlink_in_list_and_get(tmp_path: Path) -> None:
    """Fix 5b: An intra-directory symlink SKILL.md MUST be excluded from skills/list AND
    rejected by skills/get consistently.
    """
    ws = _build_clean_workspace(tmp_path, name="mcp-skill-intrasym-ws")
    skills_root = tmp_path / "skills_intra"
    skills_root.mkdir()

    # Create one legitimate skill so _locate_skills_root recognizes the directory
    good_dir = skills_root / "good-skill"
    good_dir.mkdir()
    write_text_utf8(
        good_dir / "SKILL.md",
        "---\nname: good-skill\ndescription: Legitimate skill.\n---\n# Good\n",
    )

    # Create a second skill whose SKILL.md is an intra-directory symlink to real.md
    sym_dir = skills_root / "intra-sym-skill"
    sym_dir.mkdir()
    real_target = sym_dir / "real.md"
    write_text_utf8(
        real_target,
        "---\nname: intra-sym-skill\ndescription: Symlinked skill.\n---\n# Symlink\n",
    )
    try:
        (sym_dir / "SKILL.md").symlink_to(real_target)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    disp = McpProtocolDispatcher(ws.root, skills_root=skills_root)
    listed = disp.list_skills()
    listed_names = [s["name"] for s in listed]
    assert listed_names == ["good-skill"]
    assert "intra-sym-skill" not in listed_names

    slist_resp = disp.handle_request({"jsonrpc": "2.0", "id": "sl-intra", "method": "skills/list"})
    assert slist_resp is not None and "error" not in slist_resp
    assert [s["name"] for s in slist_resp["result"]["skills"]] == ["good-skill"]

    sget_resp = disp.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "sg-intra",
            "method": "skills/get",
            "params": {"name": "intra-sym-skill"},
        }
    )
    assert sget_resp is not None and "error" in sget_resp
    assert sget_resp["error"]["code"] == INVALID_PARAMS


def test_ri_cache_prune_overflow_guard_intradir_symlink_refusal_and_negative_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fix 6: --max-mb 1e305 returns Exit 2 (no OverflowError); intra-dir symlinks are refused
    before resolve_safe_path/unlink; W5A negative_status entries are counted in ri cache status.
    """
    from research_intel.cli import cmd_cache

    ws = _build_clean_workspace(tmp_path, name="cache-hardening-ws")
    ws.cache_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    fresh_ts = (now - timedelta(minutes=15)).isoformat().replace("+00:00", "Z")
    old_ts = (now - timedelta(days=15)).isoformat().replace("+00:00", "Z")

    # 1. W5A negative_status cache entries (both standard 64-hex and schema-detected non-hex)
    neg_w5a_hex = ws.cache_dir / ("d" * 64 + ".json")
    write_text_utf8(
        neg_w5a_hex,
        json.dumps(
            {
                "url": "https://api.crossref.org/works/10.9999/not-found",
                "fetched_utc": fresh_ts,
                "status_code": 404,
                "content_type": "json",
                "body": None,
                "negative_status": 404,
            }
        ),
    )
    neg_schema_only = ws.cache_dir / "legacy_neg_entry.json"
    write_text_utf8(
        neg_schema_only,
        json.dumps(
            {
                "fetched_utc": fresh_ts,
                "negative_status": 410,
            }
        ),
    )

    rc_st, st_payload = _run_cli_json(
        capsys,
        ["cache", "status", "--workspace", str(ws.root), "--json"],
    )
    assert rc_st == int(ExitCode.OK)
    assert st_payload["data"]["entry_count"] == 2
    assert st_payload["data"]["negative_entries"] == 2

    # 2. Huge --max-mb 1e305 and huge --older-than-days fail closed with Exit 2 (no OverflowError!)
    for bad_args in (
        ["cache", "prune", "--max-mb", "1e305"],
        ["cache", "prune", "--max-mb", "1e20"],
        ["cache", "prune", "--max-mb", "inf"],
        ["cache", "prune", "--max-mb", "nan"],
        ["cache", "prune", "--older-than-days", "1e305"],
        ["cache", "prune", "--older-than-days", "400000"],
    ):
        rc_bad, bad_payload = _run_cli_json(
            capsys,
            [*bad_args, "--workspace", str(ws.root), "--json"],
        )
        assert rc_bad == int(ExitCode.USAGE_ERROR), bad_args
        assert bad_payload["errors"][0]["code"] == "INVALID_PRUNE_OPTION", bad_args

    # 3. Intra-dir symlink refusal (both scan-time and pre-unlink TOCTOU swap)
    protected_target = ws.cache_dir / "retraction_watch.csv"
    write_text_utf8(protected_target, "Record ID,Title\n1,Protected\n")

    # (a) Scan-time intra-dir symlink is skipped and target is untouched
    scan_symlink = ws.cache_dir / ("e" * 64 + ".json")
    try:
        scan_symlink.symlink_to(protected_target)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    st_sym = inspect_cache_status(ws)
    assert st_sym["symlinks_skipped"] == 1
    assert protected_target.is_file()

    # (b) Pre-unlink TOCTOU swap: a regular cache file replaced by an intra-dir symlink after scan
    # MUST be caught BEFORE resolve_safe_path() and MUST NOT unlink the target!
    swapped_file = ws.cache_dir / ("f" * 64 + ".json")
    write_text_utf8(
        swapped_file,
        json.dumps(
            {
                "url": "https://api.crossref.org/works/10.1000/swap-test",
                "fetched_utc": old_ts,
                "status_code": 200,
                "content_type": "json",
                "body": {"ok": True},
            }
        ),
    )
    orig_scan = cmd_cache._scan_cache_directory

    def _scan_then_swap(workspace: Workspace) -> Any:
        result = orig_scan(workspace)
        swapped_file.unlink()
        swapped_file.symlink_to(protected_target)
        return result

    monkeypatch.setattr(cmd_cache, "_scan_cache_directory", _scan_then_swap)
    prune_report = prune_cache(ws, older_than_days=7.0, dry_run=False)
    assert swapped_file.name not in prune_report["pruned_files"]
    assert protected_target.is_file()
    assert "Protected" in protected_target.read_text(encoding="utf-8")
    assert swapped_file.is_symlink()


def test_ri_completion_introspects_cli_tree_only_once(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fix 7: _handle_completion_shell reuses a single introspect_cli_tree() invocation."""
    from research_intel.cli import cmd_completion

    calls = 0
    orig_introspect = cmd_completion.introspect_cli_tree

    def _spy_introspect(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return orig_introspect(*args, **kwargs)

    monkeypatch.setattr(cmd_completion, "introspect_cli_tree", _spy_introspect)
    rc, payload = _run_cli_json(capsys, ["completion", "bash", "--json"])
    assert rc == int(ExitCode.OK)
    assert payload["ok"] is True
    assert "_ri_completions()" in payload["data"]["script"]
    assert calls == 1

