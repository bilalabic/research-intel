"""Offline tests for MCP Apps Evidence Explorer UI and 3-Host MCP Config Generator."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

from research_intel.adapters.mcp_configs import (
    CODEX_ENV_VARS_ALLOWLIST,
    DEFAULT_HTTP_SERVER_URL,
    DEFAULT_STARTUP_TIMEOUT_SEC,
    MCP_PROTOCOL_VERSION,
    generate_mcp_configs,
)
from research_intel.core.io_utils import append_jsonl, write_text_utf8
from research_intel.core.provenance import record_event
from research_intel.core.workspace import Workspace
from research_intel.mcp.apps_ui import (
    UI_RESOURCE_MIME,
    UI_RESOURCE_URI,
    list_ui_resources,
    render_evidence_explorer_html,
)
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceCatalog,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    UserAttestation,
)
from research_intel.schemas.claims import (
    ClaimEntailment,
    ClaimRecord,
    EntailmentStatus,
    EvidenceLink,
)
from research_intel.schemas.common import (
    CapabilityGateId,
    EvidenceTier,
    GateState,
    VerificationStatus,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan
from research_intel.schemas.state import (
    CapabilityGatesMap,
    GateCheckResult,
    PackStageState,
    WorkflowState,
)

_EXTERNAL_RESOURCE_TAG_RE = re.compile(
    r"<(?:script|link|img|iframe)\b[^>]*(?:src|href)\s*=\s*['\"]?https?://",
    re.IGNORECASE,
)
_JSON_SCRIPT_RE = re.compile(
    r'<script\s+type="application/json"\s+id="ri-explorer-data">(.*?)</script>',
    re.DOTALL,
)


def _build_populated_workspace(tmp_path: Path) -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / "demo-ws",
        pack_id="tubitak-2209a",
        locale="tr",
        title="Türkçe Klinik NLP Kanıt Araştırması",
        workspace_id="klinik-nlp-2026",
    )

    state = WorkflowState(
        workspace_id=ws.load_config().workspace_id,
        capability_gates=CapabilityGatesMap(
            CG1_WORKSPACE_VALID=GateCheckResult(
                status=GateState.PASS,
                blocking_issues_count=0,
                checked_at="2026-12-16T10:00:00Z",
            ),
            CG2_SOURCES_VERIFIED=GateCheckResult(
                status=GateState.FAIL,
                blocking_issues_count=2,
                checked_at="2026-12-16T10:05:00Z",
            ),
            CG3_EVIDENCE_LINKED=GateCheckResult(
                status=GateState.PASS,
                blocking_issues_count=0,
                checked_at="2026-12-16T10:10:00Z",
            ),
            CG4_CLAIMS_AUDITED=GateCheckResult(
                status=GateState.FAIL,
                blocking_issues_count=1,
                checked_at="2026-12-16T10:12:00Z",
            ),
            CG5_PACK_VALIDATED=GateCheckResult(
                status=GateState.WAIVED_WITH_HUMAN_APPROVAL,
                blocking_issues_count=0,
                checked_at="2026-12-16T10:15:00Z",
            ),
        ),
        pack_stage=PackStageState(
            pack_id="tubitak-2209a",
            current_stage="proposal",
            completed_stages=["scoping", "discovery"],
        ),
    )
    ws.save_state(state)

    sources = [
        SourceRecord(
            source_id="src-l1full01",
            citekey="Yilmaz2025",
            csl=CslItem(
                id="src-l1full01",
                type="article-journal",
                title="Deterministic Anchor Verification in Biomedical Corpus Extraction",
                author=[CslAuthor(family="Yılmaz", given="Ayşe")],
                issued=CslIssued(**{"date-parts": [[2025]]}),
                **{"container-title": "Journal of Biomedical Informatics"},
                DOI="10.1000/jbi.2025.001",
            ),
            identifiers=SourceIdentifiers(doi="10.1000/jbi.2025.001"),
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            lifecycle_status="full_text_parsed",
            verification=SourceVerification(
                status=VerificationStatus.VERIFIED,
                reconciliation_score=0.98,
                retraction_status="clean",
                vor_status="vor",
                sources_consulted=["crossref", "europe_pmc"],
            ),
            tags=["nlp", "clinical"],
        ),
        SourceRecord(
            source_id="src-l2abst02",
            citekey="Demir2024",
            csl=CslItem(
                id="src-l2abst02",
                type="article-journal",
                title="Abstract-Level Screening Benchmarks for Turkish Medical Abstracts",
                author=[CslAuthor(family="Demir", given="Mehmet")],
                issued=CslIssued(**{"date-parts": [[2024]]}),
                **{"container-title": "Turkish Journal of Electrical Engineering"},
                DOI="10.1000/tjee.2024.042",
            ),
            identifiers=SourceIdentifiers(doi="10.1000/tjee.2024.042"),
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            lifecycle_status="verified",
            verification=SourceVerification(
                status=VerificationStatus.VERIFIED,
                reconciliation_score=0.92,
                retraction_status="clean",
                vor_status="vor",
                sources_consulted=["crossref"],
            ),
        ),
        SourceRecord(
            source_id="src-l3meta03",
            citekey="Kaya2023",
            csl=CslItem(
                id="src-l3meta03",
                type="book",
                title="Bilimsel Araştırma Yöntemleri ve Biyoistatistik",
                author=[CslAuthor(family="Kaya", given="Deniz")],
                issued=CslIssued(**{"date-parts": [[2023]]}),
            ),
            evidence_tier=EvidenceTier.L3_METADATA_CITED,
            user_attestation=UserAttestation(
                attested_by="researcher-lead",
                reason="printed_book",
                notes="Checked physical library edition chapter 4.",
            ),
            lifecycle_status="verified",
            verification=SourceVerification(
                status=VerificationStatus.MANUAL_HITL_VERIFIED,
                retraction_status="clean",
                vor_status="not_applicable",
                sources_consulted=["manual_hitl"],
            ),
        ),
        SourceRecord(
            source_id="src-retr04",
            citekey="FakeRetracted2022",
            csl=CslItem(
                id="src-retr04",
                type="article-journal",
                title="Retracted Study on Fabricated Clinical Outcomes",
                author=[CslAuthor(family="Doe", given="Jane")],
                issued=CslIssued(**{"date-parts": [[2022]]}),
                DOI="10.1000/retracted.2022.999",
            ),
            identifiers=SourceIdentifiers(doi="10.1000/retracted.2022.999"),
            evidence_tier=EvidenceTier.RETRACTED_BLOCKED,
            lifecycle_status="blocked_retracted",
            verification=SourceVerification(
                status=VerificationStatus.RETRACTED_BLOCKED,
                retraction_status="retracted",
                retraction_reason="Data fabrication confirmed by Retraction Watch.",
                sources_consulted=["retraction_watch_offline"],
            ),
        ),
        SourceRecord(
            source_id="src-unver05",
            citekey="Hallucinated2026",
            csl=CslItem(
                id="src-unver05",
                type="article-journal",
                title="Unverified Phantom Citation Candidate",
                author=[CslAuthor(literal="Ghost Consortium")],
                issued=CslIssued(**{"date-parts": [[2026]]}),
            ),
            evidence_tier=EvidenceTier.UNVERIFIED_BLOCKED,
            lifecycle_status="blocked_unverified",
            verification=SourceVerification(
                status=VerificationStatus.NOT_FOUND,
                retraction_status="unchecked",
                sources_consulted=["crossref"],
            ),
        ),
    ]
    ws.save_catalog(SourceCatalog(sources=sources))

    ev1 = EvidenceUnit(
        evidence_id="ev-l1quote01",
        source_id="src-l1full01",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="finding",
        verbatim_quote="Anchored span verification reduced citation errors from 18.4% to 1.2%.",
        anchor=SourceSpan(
            parser_engine="jats_xml",
            page_no=4,
            char_start=120,
            char_end=190,
            anchor_status="exact_match",
        ),
        anchor_verified=True,
        data_origin="literature_extracted",
    )
    ev2 = EvidenceUnit(
        evidence_id="ev-l2abst02",
        source_id="src-l2abst02",
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        kind="abstract_summary",
        verbatim_quote="Macro-F1 reached 0.87 on the Turkish clinical abstract benchmark.",
        structured_values={"full_text_read": False},
        anchor=SourceSpan(
            parser_engine="api_abstract",
            anchor_status="abstract_matched",
        ),
        anchor_verified=True,
        data_origin="literature_extracted",
    )
    append_jsonl(ws.evidence_path, ev1)
    append_jsonl(ws.evidence_path, ev2)

    clm1 = ClaimRecord(
        claim_id="clm-anchored01",
        statement="Deterministic span anchoring substantially reduces citation error rates.",
        modality="descriptive",
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        scope_caveats=["Measured on biomedical JATS full-text corpus."],
        evidence_links=[
            EvidenceLink(
                evidence_id="ev-l1quote01",
                relation="supports",
                evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            )
        ],
        entailment=ClaimEntailment(
            status=EntailmentStatus.SUPPORTED,
            deterministic_numbers_ok=True,
            tier_overclaim_ok=True,
            rationale="Verbatim span directly entails the reduced error rate.",
            verifier_model="isolated-verifier-v1",
            checked_at="2026-12-16T10:11:00Z",
        ),
    )
    clm2 = ClaimRecord(
        claim_id="clm-overreach02",
        statement="Abstract screening universally proves clinical efficacy across hospitals.",
        modality="causal",
        strongest_evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        evidence_links=[
            EvidenceLink(
                evidence_id="ev-l2abst02",
                relation="supports",
                evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            )
        ],
        entailment=ClaimEntailment(
            status=EntailmentStatus.OVERREACH,
            deterministic_numbers_ok=True,
            tier_overclaim_ok=False,
            overreach_flags=["tier_overclaim", "correlation_as_causation"],
            rationale="L2 abstract benchmark cannot support universal causal clinical efficacy.",
            verifier_model="isolated-verifier-v1",
            checked_at="2026-12-16T10:12:00Z",
        ),
    )
    append_jsonl(ws.claims_path, clm1)
    append_jsonl(ws.claims_path, clm2)

    record_event(
        ws,
        activity_type="source_verify",
        tool_name="ri verify",
        agent_kind="deterministic_tool",
        agent_id="ri-cli",
        used_entity_ids=["src-l1full01", "src-retr04"],
        generated_entity_ids=["sources/catalog.json"],
        llm_involved=False,
        disclosure_category="none",
        human_verified=True,
        summary_note="Verified 3 sources and blocked 1 retracted + 1 unverified candidate.",
    )
    record_event(
        ws,
        activity_type="entailment_check",
        tool_name="ri audit record-entailment",
        agent_kind="llm_model",
        agent_id="verifier-subagent",
        host_platform="google_antigravity",
        model_id="gemini-2.5-pro",
        used_entity_ids=["clm-anchored01", "clm-overreach02"],
        generated_entity_ids=["knowledge/claims.jsonl"],
        llm_involved=True,
        disclosure_category="critical_review_simulation",
        human_verified=False,
        summary_note="Layer B isolated entailment flagged 1 overreach claim.",
    )

    # Plant secret decoy in git-ignored .research/cache/ — renderer MUST NEVER touch it!
    write_text_utf8(
        ws.cache_dir / "secret_cache.json",
        json.dumps({"cached_secret": "CACHE_ONLY_DO_NOT_LEAK_999999"}) + "\n",
    )
    return ws


# ---------------------------------------------------------------------------
# 1. MCP Apps UI Resource Descriptor & Offline Evidence Explorer HTML tests
# ---------------------------------------------------------------------------


def test_list_ui_resources_contract() -> None:
    resources = list_ui_resources()
    assert isinstance(resources, list)
    assert len(resources) == 1
    res = resources[0]
    assert res["uri"] == "ui://research-intel/evidence-explorer"
    assert res["uri"] == UI_RESOURCE_URI
    assert res["mimeType"] == "text/html;profile=mcp-app"
    assert res["mimeType"] == UI_RESOURCE_MIME
    assert res["name"]
    assert res["description"]
    csp = res["_meta"]["ui"]["csp"]
    assert csp["connectDomains"] == []
    assert csp["resourceDomains"] == []
    assert csp["frameDomains"] == []
    assert csp["baseUriDomains"] == []


def test_render_evidence_explorer_populated_workspace_offline(tmp_path: Path) -> None:
    ws = _build_populated_workspace(tmp_path)
    rendered = render_evidence_explorer_html(ws.root)

    # HTML5 structure, pure LF, adaptive dark/light CSS + MCP Apps host variables
    assert rendered.startswith("<!DOCTYPE html>\n")
    assert '<html lang="tr">' in rendered
    assert "\r" not in rendered
    assert "prefers-color-scheme: dark" in rendered
    assert "--color-background-primary" in rendered

    # Workspace header metadata
    assert "Türkçe Klinik NLP Kanıt Araştırması" in rendered
    assert "klinik-nlp-2026" in rendered
    assert "tubitak-2209a" in rendered
    assert "proposal" in rendered

    # All 5 CG1..CG5 Capability Gate cards
    for gate in CapabilityGateId:
        assert gate.value in rendered
    assert "waived_with_human_approval" in rendered

    # All 5 Evidence Tier badges
    for tier in EvidenceTier:
        assert tier.value in rendered
    assert "Data fabrication confirmed by Retraction Watch." in rendered

    # Evidence units, Claims, Entailment verdicts, and Provenance timeline
    assert "ev-l1quote01" in rendered
    assert "clm-anchored01" in rendered
    assert "clm-overreach02" in rendered
    assert "SUPPORTED" in rendered
    assert "OVERREACH" in rendered
    assert "tier_overclaim" in rendered
    assert "critical_review_simulation" in rendered
    assert "Layer B isolated entailment flagged 1 overreach claim." in rendered

    # ZERO external CDN <script>/<link>/<img> URLs
    assert _EXTERNAL_RESOURCE_TAG_RE.search(rendered) is None
    assert "http://" not in rendered
    assert "https://" not in rendered

    # NEVER reads .research/cache/
    assert "CACHE_ONLY_DO_NOT_LEAK_999999" not in rendered

    # Embedded JSON summary parses cleanly
    match = _JSON_SCRIPT_RE.search(rendered)
    assert match is not None
    embedded = json.loads(match.group(1))
    assert embedded["resource_uri"] == UI_RESOURCE_URI
    assert embedded["workspace_id"] == "klinik-nlp-2026"
    assert embedded["counts"]["sources"] == 5
    assert embedded["counts"]["claims"] == 2
    assert embedded["counts"]["provenance_events"] == 2


def test_render_evidence_explorer_xss_and_secret_escaping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_val = "oa-live-secret-token-778899"
    monkeypatch.setenv("OPENALEX_API_KEY", secret_val)

    xss_script = "<script>alert(1)</script>"
    xss_breakout = '</script><img src=x onerror=alert("xss")>'
    xss_attr = '"><svg onload=alert(3)>'

    ws = Workspace.init_workspace(
        tmp_path / "xss-ws",
        pack_id="tubitak-2209a",
        locale="en",
        title=f"Title {xss_script} {xss_breakout}",
        workspace_id="xss-test-ws",
    )

    malicious_source = SourceRecord(
        source_id="src-xss001",
        citekey="EvilPaper2026",
        csl=CslItem(
            id="src-xss001",
            type="article-journal",
            title=f"Adversarial PDF {xss_script} key={secret_val} {xss_attr}",
            author=[CslAuthor(literal=f"Mallory {xss_breakout}")],
            issued=CslIssued(**{"date-parts": [[2026]]}),
            **{"container-title": f"Journal {xss_script}"},
            DOI="10.1000/xss.2026.001",
        ),
        identifiers=SourceIdentifiers(doi="10.1000/xss.2026.001"),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="full_text_parsed",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            vor_status="vor",
            sources_consulted=["crossref"],
        ),
    )
    ws.save_catalog(SourceCatalog(sources=[malicious_source]))

    ev = EvidenceUnit(
        evidence_id="ev-xss0001",
        source_id="src-xss001",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="quote",
        verbatim_quote=f"Injected quote {xss_script} and {xss_breakout}",
        anchor=SourceSpan(
            parser_engine="pdfplumber",
            page_no=1,
            anchor_status="exact_match",
        ),
        anchor_verified=True,
    )
    append_jsonl(ws.evidence_path, ev)

    claim = ClaimRecord(
        claim_id="clm-xss0001",
        statement=f"Malicious claim statement {xss_script} with {xss_attr}",
        modality="descriptive",
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        scope_caveats=[f"Caveat {xss_breakout}"],
        evidence_links=[
            EvidenceLink(
                evidence_id="ev-xss0001",
                relation="supports",
                evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            )
        ],
        entailment=ClaimEntailment(
            status=EntailmentStatus.OVERREACH,
            rationale=f"Verifier saw {xss_script} and {xss_breakout}",
        ),
    )
    append_jsonl(ws.claims_path, claim)

    rendered = render_evidence_explorer_html(ws.root)

    # Zero unescaped XSS payloads anywhere in the entire HTML document
    assert "<script>alert(1)" not in rendered
    assert "<script>alert(1)</script>" not in rendered
    assert "<img src=x onerror=" not in rendered
    assert "<svg onload=" not in rendered

    # Escaped forms are faithfully rendered as inert text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "&lt;img src=x onerror=" in rendered

    # Active environment secret is scrubbed before rendering
    assert secret_val not in rendered
    assert "[REDACTED]" in rendered

    # Embedded JSON script block remains valid JSON and unbreakable by </script>
    match = _JSON_SCRIPT_RE.search(rendered)
    assert match is not None
    raw_json_chunk = match.group(1)
    assert "</script>" not in raw_json_chunk
    assert "<script>" not in raw_json_chunk
    parsed_summary = json.loads(raw_json_chunk)
    assert "<script>alert(1)</script>" in parsed_summary["title"]


def test_render_evidence_explorer_empty_and_missing_workspace(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "empty-ws",
        pack_id="tubitak-2209a",
        locale="en",
        title="Empty Fresh Workspace",
    )
    rendered = render_evidence_explorer_html(ws.root)
    assert '<html lang="en">' in rendered
    assert "Empty Fresh Workspace" in rendered
    for gate in CapabilityGateId:
        assert gate.value in rendered
    assert "No sources cataloged yet" in rendered
    assert "No claims recorded yet" in rendered

    with pytest.raises(FileNotFoundError):
        render_evidence_explorer_html(tmp_path / "does-not-exist")


# ---------------------------------------------------------------------------
# 2. Single-Source 3-Host MCP Config Generator tests (stdio + Streamable HTTP)
# ---------------------------------------------------------------------------


def test_generate_mcp_configs_stdio_all_three_hosts(tmp_path: Path) -> None:
    out_root = tmp_path / "out-stdio"
    ws_root = tmp_path / "my-workspace"
    ws_root.mkdir()

    report = generate_mcp_configs(out_root, workspace_root=ws_root, transport="stdio")
    assert report["ok"] is True
    assert report["transport"] == "stdio"
    assert report["protocol_version"] == MCP_PROTOCOL_VERSION
    assert report["server_url"] is None
    assert report["drifted"] == []
    assert report["missing"] == []
    assert report["files"] == [
        ".mcp.json",
        ".agents/mcp_config.json",
        ".codex/mcp_research_intel.toml",
    ]
    assert set(report["written"]) == set(report["files"])

    claude_path = out_root / ".mcp.json"
    agy_path = out_root / ".agents" / "mcp_config.json"
    codex_path = out_root / ".codex" / "mcp_research_intel.toml"

    # Pure LF, UTF-8 without BOM, zero symlinks, ZERO "sse" transport anywhere
    for cfg_path in (claude_path, agy_path, codex_path):
        assert cfg_path.is_file()
        assert not cfg_path.is_symlink()
        raw_bytes = cfg_path.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" not in raw_bytes
        text = raw_bytes.decode("utf-8")
        assert text.endswith("\n")
        assert "sse" not in text.lower()

    # 1. Claude Code (.mcp.json) — default global 'ri' launcher (UPG-04 / V21-014)
    claude_data = json.loads(claude_path.read_text(encoding="utf-8"))
    claude_srv = claude_data["mcpServers"]["research-intel"]
    assert claude_srv["type"] == "stdio"
    assert claude_srv["command"] == "ri"
    assert claude_srv["args"][:4] == ["mcp", "serve", "--transport", "stdio"]
    assert "--workspace-root" in claude_srv["args"]
    assert ws_root.resolve().as_posix() in claude_srv["args"]
    assert claude_srv["env"]["OPENALEX_API_KEY"] == "${OPENALEX_API_KEY:-}"
    assert claude_srv["env"]["S2_API_KEY"] == "${S2_API_KEY:-}"

    # 2. Google Antigravity (.agents/mcp_config.json) — AGY-04 compliant
    agy_text = agy_path.read_text(encoding="utf-8")
    agy_data = json.loads(agy_text)
    assert "AGY-04" in agy_data["_note"]
    assert "${" not in agy_text
    agy_srv = agy_data["mcpServers"]["research-intel"]
    assert agy_srv["command"] == "ri"
    assert agy_srv["args"][:4] == ["mcp", "serve", "--transport", "stdio"]
    assert "--workspace-root" in agy_srv["args"]
    assert "env" not in agy_srv

    # 3. OpenAI Codex (.codex/mcp_research_intel.toml) — tomllib verified
    codex_data = tomllib.loads(codex_path.read_text(encoding="utf-8"))
    codex_srv = codex_data["mcp_servers"]["research_intel"]
    assert codex_srv["command"] == "ri"
    assert codex_srv["args"][:4] == ["mcp", "serve", "--transport", "stdio"]
    assert "--workspace-root" in codex_srv["args"]
    assert codex_srv["env_vars"] == list(CODEX_ENV_VARS_ALLOWLIST)
    assert codex_srv["startup_timeout_sec"] == DEFAULT_STARTUP_TIMEOUT_SEC

    # Second run is idempotent (0 writes)
    second = generate_mcp_configs(out_root, workspace_root=ws_root, transport="stdio")
    assert second["ok"] is True
    assert second["written"] == []
    assert set(second["unchanged"]) == set(report["files"])


def test_generate_mcp_configs_streamable_http_all_three_hosts(tmp_path: Path) -> None:
    out_root = tmp_path / "out-http"
    custom_url = "https://research-mcp.university.edu/mcp"

    report = generate_mcp_configs(out_root, transport="http", server_url=custom_url)
    assert report["ok"] is True
    assert report["transport"] == "http"
    assert report["server_url"] == custom_url

    claude_path = out_root / ".mcp.json"
    agy_path = out_root / ".agents" / "mcp_config.json"
    codex_path = out_root / ".codex" / "mcp_research_intel.toml"

    for cfg_path in (claude_path, agy_path, codex_path):
        raw_bytes = cfg_path.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" not in raw_bytes
        assert "sse" not in raw_bytes.decode("utf-8").lower()

    # 1. Claude Code (.mcp.json)
    claude_srv = json.loads(claude_path.read_text(encoding="utf-8"))["mcpServers"]["research-intel"]
    assert claude_srv["type"] == "http"
    assert claude_srv["url"] == custom_url
    assert claude_srv["headers"]["Authorization"] == "Bearer ${RI_MCP_AUTH_TOKEN:-}"
    assert "command" not in claude_srv

    # 2. Google Antigravity (.agents/mcp_config.json)
    agy_text = agy_path.read_text(encoding="utf-8")
    agy_data = json.loads(agy_text)
    assert "AGY-04" in agy_data["_note"]
    assert "${" not in agy_text
    agy_srv = agy_data["mcpServers"]["research-intel"]
    assert agy_srv["serverUrl"] == custom_url
    assert "command" not in agy_srv

    # 3. OpenAI Codex (.codex/mcp_research_intel.toml)
    codex_srv = tomllib.loads(codex_path.read_text(encoding="utf-8"))["mcp_servers"][
        "research_intel"
    ]
    assert codex_srv["url"] == custom_url
    assert codex_srv["bearer_token_env_var"] == "RI_MCP_AUTH_TOKEN"
    assert codex_srv["env_vars"] == list(CODEX_ENV_VARS_ALLOWLIST)
    assert codex_srv["startup_timeout_sec"] == DEFAULT_STARTUP_TIMEOUT_SEC
    assert "command" not in codex_srv

    # Default URL fallback check
    default_out = tmp_path / "out-http-default"
    default_rep = generate_mcp_configs(default_out, transport="http")
    assert default_rep["server_url"] == DEFAULT_HTTP_SERVER_URL


def test_generate_mcp_configs_check_mode_and_drift_detection(tmp_path: Path) -> None:
    out_root = tmp_path / "drift-test"

    # Check before writing: zero writes, reports all 3 missing
    pre_check = generate_mcp_configs(out_root, transport="stdio", check=True)
    assert pre_check["ok"] is False
    assert pre_check["written"] == []
    assert pre_check["drifted"] == []
    assert set(pre_check["missing"]) == {
        ".mcp.json",
        ".agents/mcp_config.json",
        ".codex/mcp_research_intel.toml",
    }
    assert not out_root.exists()

    # Generate fresh configs -> check=True passes
    generate_mcp_configs(out_root, transport="stdio", check=False)
    fresh_check = generate_mcp_configs(out_root, transport="stdio", check=True)
    assert fresh_check["ok"] is True
    assert fresh_check["drifted"] == []
    assert fresh_check["missing"] == []

    # Introduce content drift in .mcp.json and CRLF drift in Codex TOML
    claude_path = out_root / ".mcp.json"
    claude_tampered = claude_path.read_text(encoding="utf-8").replace("stdio", "stdio-edited")
    claude_path.write_text(claude_tampered, encoding="utf-8", newline="\n")

    codex_path = out_root / ".codex" / "mcp_research_intel.toml"
    codex_crlf = codex_path.read_bytes().replace(b"\n", b"\r\n")
    codex_path.write_bytes(codex_crlf)

    # Delete Antigravity config to test missing + drifted simultaneously
    agy_path = out_root / ".agents" / "mcp_config.json"
    agy_path.unlink()

    drift_check = generate_mcp_configs(out_root, transport="stdio", check=True)
    assert drift_check["ok"] is False
    assert set(drift_check["drifted"]) == {".mcp.json", ".codex/mcp_research_intel.toml"}
    assert drift_check["missing"] == [".agents/mcp_config.json"]
    # Verify check=True did not mutate disk
    assert not agy_path.exists()
    assert "stdio-edited" in claude_path.read_text(encoding="utf-8")

    # Switching transport in check=True also flags drift on fresh stdio files
    generate_mcp_configs(out_root, transport="stdio", check=False)
    wrong_transport_check = generate_mcp_configs(out_root, transport="http", check=True)
    assert wrong_transport_check["ok"] is False
    assert set(wrong_transport_check["drifted"]) == set(wrong_transport_check["files"])


def test_generate_mcp_configs_rejects_legacy_sse_and_unsafe_urls(tmp_path: Path) -> None:
    out_root = tmp_path / "bad-configs"

    with pytest.raises(ValueError, match="SSE"):
        generate_mcp_configs(out_root, transport="sse")

    with pytest.raises(ValueError, match="Unsupported MCP transport"):
        generate_mcp_configs(out_root, transport="websocket")

    with pytest.raises(ValueError, match="/sse"):
        generate_mcp_configs(out_root, transport="http", server_url="https://example.org/sse")

    with pytest.raises(ValueError, match="credentials"):
        generate_mcp_configs(
            out_root, transport="http", server_url="https://user:pass@example.org/mcp"
        )

    with pytest.raises(ValueError, match="Sensitive query parameter"):
        generate_mcp_configs(
            out_root, transport="http", server_url="https://example.org/mcp?api_key=secret123"
        )

    with pytest.raises(ValueError, match="Invalid Streamable HTTP"):
        generate_mcp_configs(out_root, transport="http", server_url="ftp://example.org/mcp")


def test_render_evidence_explorer_scrubs_tainted_provenance_and_marks_synthetic(
    tmp_path: Path,
) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "scrub-ws",
        pack_id="tubitak-2209a",
        locale="en",
        title="Scrubbing Verification Workspace",
    )
    src = SourceRecord(
        source_id="src-syn001",
        citekey="Demo2026",
        csl=CslItem(
            id="src-syn001",
            type="article-journal",
            title="Synthetic Demo Verification Source",
        ),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="full_text_parsed",
        verification=SourceVerification(status=VerificationStatus.VERIFIED),
    )
    ws.save_catalog(SourceCatalog(sources=[src]))

    ev = EvidenceUnit(
        evidence_id="ev-syn0001",
        source_id="src-syn001",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="metric",
        verbatim_quote="Synthetic metric sample 99.1%.",
        anchor=SourceSpan(parser_engine="pdfplumber", anchor_status="exact_match"),
        anchor_verified=True,
        data_origin="synthetic_demo",
    )
    append_jsonl(ws.evidence_path, ev)

    # Simulate a hand-tampered provenance line containing an email & bearer token
    write_text_utf8(
        ws.provenance_path,
        json.dumps(
            {
                "prov_id": "prov-tampered-01",
                "timestamp": "2026-12-16T11:00:00Z",
                "activity_type": "source_verify",
                "tool_name": "ri verify",
                "tool_version": "2.0.0",
                "agent_kind": "deterministic_tool",
                "agent_id": "ri-cli",
                "llm_involved": False,
                "disclosure_category": "none",
                "human_verified": False,
                "summary_note": (
                    "Contact researcher@university.edu with "
                    "Authorization: Bearer superSecretBearerToken987654"
                ),
            }
        )
        + "\n",
    )

    rendered = render_evidence_explorer_html(ws.root)
    assert "SYNTHETIC_DEMO" in rendered
    assert "researcher@university.edu" not in rendered
    assert "superSecretBearerToken987654" not in rendered
    assert "[EMAIL_REDACTED]" in rendered
    assert "[REDACTED]" in rendered


def test_generate_mcp_configs_rejects_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_root = tmp_path / "symlink-out"
    out_root.mkdir()
    target_file = (out_root / ".mcp.json").resolve()

    orig_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self.resolve() == target_file:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)

    with pytest.raises(ValueError, match="Symlink forbidden"):
        generate_mcp_configs(out_root, transport="stdio")


def test_apps_ui_postmessage_source_css_allowlist_and_csp_hardening_v21_036(
    tmp_path: Path,
) -> None:
    ws = _build_populated_workspace(tmp_path)
    rendered = render_evidence_explorer_html(ws.root, allowed_workspace_root=ws.root)

    # 1. postMessage enforces event.source === window.parent
    assert "event.source !== window.parent" in rendered

    # 2. Explicit CSS variable allowlist excludes security-critical status colors
    assert "ALLOWED_HOST_CSS_VARS" in rendered
    assert '"--color-background-primary": true' in rendered
    assert '"--font-sans": true' in rendered
    js_block = rendered.split("var ALLOWED_HOST_CSS_VARS = {", 1)[1].split("};", 1)[0]
    for forbidden_var in ("--fail-bg", "--fail-fg", "--pass-bg", "--pass-fg", "--warn-bg"):
        assert forbidden_var not in js_block

    # 3. Rejects url( / expression( / @import in host CSS variable values
    assert "UNSAFE_CSS_VALUE_RE" in rendered
    assert "url\\s*\\(" in rendered

    # 4. Hardened CSP meta tag includes base-uri, form-action, object-src 'none'
    assert "base-uri 'none'" in rendered
    assert "form-action 'none'" in rendered
    assert "object-src 'none'" in rendered

    # 5. Direct render_evidence_explorer_html blocks upward Workspace.open() escape
    sandbox = ws.root / "empty-sandbox"
    sandbox.mkdir()
    with pytest.raises(ValueError, match="escapes pinned"):
        render_evidence_explorer_html(sandbox, allowed_workspace_root=sandbox)


def test_generate_mcp_configs_optional_uv_run_launcher_and_invalid_launcher_v21_014(
    tmp_path: Path,
) -> None:
    out_uv = tmp_path / "out-uv"
    ws_root = tmp_path / "ws"
    ws_root.mkdir()

    rep = generate_mcp_configs(
        out_uv,
        workspace_root=ws_root,
        transport="stdio",
        launcher="uv-run",
    )
    assert rep["ok"] is True
    assert rep["launcher"] == "uv-run"

    claude_srv = json.loads((out_uv / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"][
        "research-intel"
    ]
    assert claude_srv["command"] == "uv"
    assert claude_srv["args"][:6] == ["run", "ri", "mcp", "serve", "--transport", "stdio"]

    agy_srv = json.loads((out_uv / ".agents" / "mcp_config.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]["research-intel"]
    assert agy_srv["command"] == "uv"

    codex_srv = tomllib.loads(
        (out_uv / ".codex" / "mcp_research_intel.toml").read_text(encoding="utf-8")
    )["mcp_servers"]["research_intel"]
    assert codex_srv["command"] == "uv"

    with pytest.raises(ValueError, match="Unsupported MCP stdio launcher"):
        generate_mcp_configs(tmp_path / "bad-launcher", transport="stdio", launcher="npx")

