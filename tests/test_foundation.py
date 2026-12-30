"""Comprehensive Wave 1 foundation tests for schemas, core primitives, provenance, and CLI."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import (
    append_jsonl,
    load_structured_input,
    read_jsonl,
    read_text_utf8,
    sha256_bytes,
    sha256_file,
    write_json,
    write_jsonl,
    write_text_utf8,
)
from research_intel.core.provenance import (
    export_ai_disclosure,
    export_prov_jsonld,
    load_events,
    record_event,
    verify_provenance_chain,
)
from research_intel.core.security import (
    assert_clean_provenance,
    redact_secrets,
    resolve_safe_path,
    sanitize_url,
)
from research_intel.core.text import (
    extract_citations,
    fold_tr,
    normalize_doi,
    parse_markdown_sections,
    parse_pipe_tables,
    section_key,
    text_similarity,
)
from research_intel.core.workspace import Workspace
from research_intel.schemas import (
    SCHEMA_VERSION,
    ActivePackRef,
    CapabilityGateId,
    ClaimEntailment,
    ClaimRecord,
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EntailmentBatchPacket,
    EntailmentDecision,
    EntailmentItem,
    EntailmentResultPayload,
    EntailmentStatus,
    EntailmentVerdict,
    EvidenceLink,
    EvidenceTier,
    EvidenceUnit,
    ExitCode,
    GateCheckResult,
    GateState,
    PackManifest,
    PackRubricSpec,
    PackSkillSpec,
    PackTemplateSpec,
    PackValidatorSpec,
    ProvenanceEvent,
    SectionEquivalenceRule,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceSpan,
    SourceVerification,
    UserAttestation,
    VerificationStatus,
    WorkflowStagesConfig,
    WorkflowStageSpec,
    WorkflowState,
    WorkspaceConfig,
)

SAMPLE_SHA256 = "a" * 64


# ---------------------------------------------------------------------------
# 1. Locked Pydantic v2 Schema Tests (all 7 v2.0 schemas)
# ---------------------------------------------------------------------------


def test_workspace_config_valid_and_invalid() -> None:
    cfg = WorkspaceConfig(
        workspace_id="tubitak-demo-2026",
        title="Türkçe Akademik Kanıt Sistemi",
        locale="tr",
        secondary_locales=["en"],
        active_pack=ActivePackRef(
            pack_id="tubitak-2209a",
            pack_version="1.0.0",
            rules_file="rules/2209a-2026.json",
        ),
        institution_aliases={
            "tübitak": ["TÜBİTAK", "Türkiye Bilimsel ve Teknolojik Araştırma Kurumu"]
        },
    )
    dumped = cfg.model_dump(mode="json")
    assert dumped["schema_version"] == SCHEMA_VERSION
    assert WorkspaceConfig.model_validate(dumped).workspace_id == "tubitak-demo-2026"

    with pytest.raises(ValidationError):
        WorkspaceConfig(
            workspace_id="Invalid_ID",
            title="Test Study",
            active_pack=ActivePackRef(
                pack_id="tubitak-2209a", pack_version="1.0.0", rules_file="rules/a.json"
            ),
        )

    with pytest.raises(ValidationError):
        WorkspaceConfig.model_validate({**dumped, "unexpected_field": 123})

    with pytest.raises(ValidationError):
        WorkspaceConfig.model_validate(
            {
                **dumped,
                "privacy_policy": {
                    "scrub_provenance_git": False,
                    "block_secrets_in_cache": True,
                    "kvkk_personal_data_present": False,
                },
            }
        )


def test_workflow_state_and_gate_state_aliases() -> None:
    gate_pass = GateCheckResult(status="PASS", blocking_issues_count=0)
    gate_fail = GateCheckResult(status=GateState.FAIL, blocking_issues_count=2)
    assert gate_pass.status is GateState.PASS
    assert gate_pass.model_dump(mode="json")["status"] == "passed"
    assert gate_fail.model_dump(mode="json")["status"] == "failed"

    state = WorkflowState(workspace_id="demo-study")
    state.capability_gates.set(CapabilityGateId.CG1_WORKSPACE_VALID, gate_pass)
    state.capability_gates.set(CapabilityGateId.CG2_SOURCES_VERIFIED, gate_fail)

    dumped = state.model_dump(mode="json")
    assert dumped["capability_gates"]["CG1_WORKSPACE_VALID"]["status"] == "passed"
    assert dumped["capability_gates"]["CG2_SOURCES_VERIFIED"]["status"] == "failed"
    assert dumped["capability_gates"]["CG3_EVIDENCE_LINKED"]["status"] == "pending"
    assert WorkflowState.model_validate(dumped).workspace_id == "demo-study"

    with pytest.raises(ValidationError):
        GateCheckResult(status=GateState.PASS, blocking_issues_count=-1)


def test_source_catalog_and_source_record() -> None:
    rec = SourceRecord(
        source_id="src-cohen-1960",
        citekey="Cohen1960",
        csl=CslItem(
            id="Cohen1960",
            type="article-journal",
            title="A Coefficient of Agreement for Nominal Scales",
            author=[CslAuthor(family="Cohen", given="Jacob")],
            issued=CslIssued(date_parts=[[1960]]),
            container_title="Educational and Psychological Measurement",
            volume=20,
            issue=1,
            page="37-46",
            DOI="10.1177/001316446002000104",
        ),
        identifiers=SourceIdentifiers(doi="10.1177/001316446002000104", openalex_id="W2100000001"),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="full_text_parsed",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            reconciliation_score=0.98,
            retraction_status="clean",
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref", "openalex"],
        ),
        files=SourceFiles(
            local_pdf_path="sources/pdfs/cohen1960.pdf",
            pdf_sha256=SAMPLE_SHA256,
            ingest_method="oa_api",
        ),
        user_attestation=UserAttestation(
            attested_by="lead", reason="paywalled_paper", notes="Institutional access"
        ),
    )
    assert rec.retraction_status == "clean"
    assert rec.local_pdf_path == "sources/pdfs/cohen1960.pdf"
    assert rec.doc_sha256 == SAMPLE_SHA256
    assert rec.vor_doi is None

    catalog = SourceCatalog()
    catalog.upsert(rec)
    assert catalog.get_by_doi("https://doi.org/10.1177/001316446002000104") is not None
    assert catalog.get_by_citekey("Cohen1960") is not None

    dumped = catalog.model_dump(mode="json", by_alias=True)
    csl_out = dumped["sources"][0]["csl"]
    assert csl_out["container-title"] == "Educational and Psychological Measurement"
    assert "ISBN" not in csl_out
    assert SourceCatalog.model_validate(dumped).get_by_id("src-cohen-1960") is not None

    with pytest.raises(ValidationError):
        SourceIdentifiers(doi="not-a-doi")


def test_evidence_unit_and_source_span() -> None:
    span = SourceSpan(
        parser_engine="pypdfium2",
        doc_sha256=SAMPLE_SHA256,
        page_no=2,
        charspan=(10, 85),
        bbox=(12.0, 44.5, 420.0, 68.0),
        anchor_status="exact_match",
    )
    assert span.charspan == (10, 85)
    assert span.anchor_verified is True

    ev = EvidenceUnit(
        evidence_id="ev-cohen-001",
        source_id="src-cohen-1960",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="quote",
        verbatim_quote="The coefficient kappa is the proportion of agreement after chance.",
        anchor=span,
        anchor_verified=True,
        data_origin="literature_extracted",
    )
    dumped = ev.model_dump(mode="json")
    assert dumped["anchor"]["char_start"] == 10
    assert dumped["anchor"]["char_end"] == 85
    assert EvidenceUnit.model_validate(dumped).evidence_id == "ev-cohen-001"

    # Blocked tiers are rejected for verified EvidenceUnit
    with pytest.raises(ValidationError):
        EvidenceUnit(
            evidence_id="ev-bad-001",
            source_id="src-cohen-1960",
            evidence_tier=EvidenceTier.RETRACTED_BLOCKED,
            kind="quote",
            verbatim_quote="Invalid tier",
            anchor=span,
            anchor_verified=True,
        )

    # Inverted charspan rejected
    with pytest.raises(ValidationError):
        SourceSpan(
            parser_engine="pypdfium2",
            char_start=50,
            char_end=10,
            anchor_status="exact_match",
        )

    # Mismatch cannot claim anchor_verified=True
    with pytest.raises(ValidationError):
        EvidenceUnit(
            evidence_id="ev-bad-002",
            source_id="src-cohen-1960",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="quote",
            verbatim_quote="Mismatch",
            anchor=SourceSpan(parser_engine="pypdfium2", anchor_status="mismatch"),
            anchor_verified=True,
        )


def test_claim_record_and_entailment_packets() -> None:
    claim = ClaimRecord(
        claim_id="clm-kappa-001",
        statement="Cohen's kappa corrects observed nominal agreement for chance agreement.",
        modality="methodological",
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        evidence_links=[EvidenceLink(evidence_id="ev-cohen-001", relation="supports")],
        entailment=ClaimEntailment(
            status=EntailmentStatus.SUPPORTED,
            deterministic_numbers_ok=True,
            tier_overclaim_ok=True,
            verifier_model="claude-sonnet-4-6",
        ),
    )
    dumped = claim.model_dump(mode="json")
    assert "evidence_tier" not in dumped["evidence_links"][0]
    assert ClaimRecord.model_validate(dumped).claim_id == "clm-kappa-001"

    packet = EntailmentBatchPacket(
        batch_id="batch-001",
        workspace_id="demo-study",
        items=[
            EntailmentItem(
                claim_id="clm-kappa-001",
                statement=claim.statement,
                modality="methodological",
                strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                evidence_ids=["ev-cohen-001"],
                untrusted_source_excerpts=[
                    {"evidence_id": "ev-cohen-001", "verbatim_quote": "..."}
                ],
            )
        ],
        batch_sha256=SAMPLE_SHA256,
    )
    assert len(packet.items) == 1

    result = EntailmentResultPayload(
        batch_id="batch-001",
        batch_sha256=SAMPLE_SHA256,
        verifier_model="claude-sonnet-4-6",
        host_platform="claude_code",
        decisions=[
            EntailmentDecision(
                claim_id="clm-kappa-001",
                verdict=EntailmentVerdict.SUPPORTED,
                rationale="Quote directly defines chance-corrected nominal agreement.",
            )
        ],
    )
    assert result.decisions[0].verdict is EntailmentVerdict.SUPPORTED

    # Empty evidence_links rejected
    with pytest.raises(ValidationError):
        ClaimRecord(
            claim_id="clm-orphan-01",
            statement="Orphan claim without any evidence link.",
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[],
        )


def test_provenance_event_valid_and_rejects_secrets_emails_prompts_pii(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid = ProvenanceEvent(
        prov_id="prov-20261216-abcd1234",
        activity_type="source_verify",
        tool_name="ri verify catalog",
        tool_version="1.0.0",
        agent_kind="deterministic_tool",
        agent_id="ri-cli",
        host_platform="cli_local",
        used_entity_ids=["src-cohen-1960"],
        generated_entity_ids=["src-cohen-1960"],
        llm_involved=False,
        disclosure_category="none",
        human_verified=True,
        summary_note="Verified 12 L1 sources via Crossref and OpenAlex.",
    )
    assert valid.privacy_scrubbed is True

    base = valid.model_dump(mode="json")

    # 1. Raw API key / Bearer token
    for bad_note in [
        "Request failed for https://api.openalex.org/works?api_key=supersecret123",
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "Used sk-proj-abcdefghijklmnopqrstuvwxyz123456",
        "Contact researcher@university.edu.tr for dataset",
        "System prompt: You are a helpful assistant",
        "<system>Secret instructions</system>",
        "User: write my paper\nAssistant: sure here it is",
        "Participant TCKN 10000000146 recorded",
    ]:
        with pytest.raises(ValidationError, match="Provenance privacy/security violation"):
            ProvenanceEvent.model_validate({**base, "summary_note": bad_note})

    # 2. Active environment secret leaked into summary_note
    monkeypatch.setenv("OPENALEX_API_KEY", "oa-live-secret-token-999999")
    with pytest.raises(ValidationError, match="raw_secret_detected"):
        ProvenanceEvent.model_validate(
            {**base, "summary_note": "Debug: oa-live-secret-token-999999"}
        )

    # 3. privacy_scrubbed=False rejected
    with pytest.raises(ValidationError):
        ProvenanceEvent.model_validate({**base, "privacy_scrubbed": False})


def test_pack_manifest_and_section_equivalence_rule() -> None:
    manifest = PackManifest(
        pack_id="tubitak-2209a",
        display_name="TÜBİTAK 2209-A Pack",
        version="1.0.0",
        engine_compat=">=1.0.0",
        supported_locales=["tr"],
        default_rules="rules/2209a-2026.json",
        workflow_stages=WorkflowStagesConfig(
            mode="linear",
            stages=[
                WorkflowStageSpec(
                    id="scoping",
                    title="Proje Kapsamı",
                    required_capability_gates=[CapabilityGateId.CG1_WORKSPACE_VALID],
                )
            ],
        ),
        skills=[
            PackSkillSpec(
                source_path="skills/tubitak-2209a-prepare-proposal/SKILL.md",
                materialized_name="tubitak-2209a-prepare-proposal",
                references=["references/tybs-rules.md"],
            )
        ],
        templates=[
            PackTemplateSpec(id="proposal", path="templates/proposal.md", format="markdown")
        ],
        validators=[
            PackValidatorSpec(
                id="tybs-check",
                entry_point="research_intel.packs.tubitak:check_tybs",
                gate=CapabilityGateId.CG5_PACK_VALIDATED,
                fail_closed=True,
            )
        ],
        rubrics=[PackRubricSpec(id="rubric-2209a", path="checklists/rubric-2209a.json")],
        section_equivalence_map=[
            SectionEquivalenceRule(
                role="onem_literatur",
                label="1.1/1.2/2. <-> 1.1",
                document_patterns={"proposal": ["1", "1.*", "2", "2.*"], "tybs": ["1.1"]},
            )
        ],
    )
    dumped = manifest.model_dump(mode="json")
    assert dumped["pack_id"] == "tubitak-2209a"
    assert len(dumped["section_equivalence_map"]) == 1

    with pytest.raises(ValidationError):
        PackManifest.model_validate({**dumped, "supported_locales": ["tr", "tr"]})


# ---------------------------------------------------------------------------
# 2. Core Text, Security & I/O Primitives Tests
# ---------------------------------------------------------------------------


def test_text_primitives_tr_folding_doi_markdown_tables_citations() -> None:
    assert fold_tr("İstanbul'un Işığı Çalışması", ascii_fold=True) == "istanbul'un isigi calismasi"
    assert fold_tr("İstanbul'un Işığı", ascii_fold=False) == "istanbul'un ışığı"
    assert fold_tr(None) == ""
    assert text_similarity("İstanbul Çalışması", "istanbul calismasi") == 1.0

    assert (
        normalize_doi("https://doi.org/10.1177/001316446002000104.")
        == "10.1177/001316446002000104"
    )
    assert normalize_doi("http://dx.doi.org/10.1000/XYZ ") == "10.1000/xyz"
    assert normalize_doi("DOI: 10.1000/ABC;") == "10.1000/abc"
    assert normalize_doi("  ") is None

    md = (
        "\ufeff# Özet\r\n"
        "Giriş metni.\r\n"
        "```python\r\n"
        "# Not a heading\r\n"
        "```\r\n"
        "## 1.1. Konunun Önemi\r\n"
        "| İş Paketi | Ay | Katkı |\r\n"
        "| --- | ---: | ---: |\r\n"
        "| İP1 | 1-3 | %40 |\r\n"
        "| İP2 | 4-6 | %60 |\r\n"
    )
    secs = parse_markdown_sections(md)
    assert list(secs.keys()) == ["Özet", "1.1. Konunun Önemi"]
    assert "# Not a heading" in secs["Özet"]
    assert section_key("1.1. Konunun Önemi") == "1.1"
    assert section_key("Özet") == "özet"

    tables = parse_pipe_tables(md)
    assert len(tables) == 1
    assert tables[0][0] == {"İş Paketi": "İP1", "Ay": "1-3", "Katkı": "%40"}
    assert tables[0][1]["Katkı"] == "%60"

    prose = (
        "Yılmaz'ın (2020) çalışması ve Landis ve Koch'un (1977) ölçeği kullanılmıştır "
        "(Dünya Sağlık Örgütü, 2018; Smith vd.'nin, 2021). "
        "Ayrıca 6698 sayılı Kanun (2016) gözetilmiştir. Ocak (2026) tarihinde başlar."
    )
    aliases = {"dsö": ["Dünya Sağlık Örgütü", "DSÖ"]}
    cites = extract_citations(prose, institution_aliases=aliases)
    assert ("yılmaz", "2020") in cites
    assert ("landis", "1977") in cites
    assert ("dsö", "2018") in cites
    assert ("smith", "2021") in cites
    assert ("6698", "2016") in cites
    assert ("ocak", "2026") not in cites


def test_security_sanitize_redact_and_safe_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_url = "https://user:pass@api.openalex.org/works?search=kappa&api_key=TOPSECRET&mailto=a@b.com&per-page=5"
    clean = sanitize_url(raw_url)
    assert "TOPSECRET" not in clean
    assert "a@b.com" not in clean
    assert "user:pass" not in clean
    assert "search=kappa" in clean
    assert "per-page=5" in clean

    monkeypatch.setenv("OPENALEX_API_KEY", "env-secret-value-42")
    msg = (
        "Failed GET https://api.openalex.org/works?api_key=abc12345 "
        "Authorization: Bearer tok_supersecret123456 with env-secret-value-42"
    )
    redacted = redact_secrets(msg)
    assert "abc12345" not in redacted
    assert "tok_supersecret123456" not in redacted
    assert "env-secret-value-42" not in redacted
    assert "[REDACTED]" in redacted

    # Safe path resolution
    nested = resolve_safe_path(tmp_path, "sources/pdfs/paper.pdf")
    assert nested == (tmp_path / "sources" / "pdfs" / "paper.pdf").resolve()

    with pytest.raises(ValueError, match="escapes root"):
        resolve_safe_path(tmp_path, "../../outside.txt")
    with pytest.raises(ValueError, match="null byte"):
        resolve_safe_path(tmp_path, "bad\x00path.txt")
    with pytest.raises(ValueError, match="UNC"):
        resolve_safe_path(tmp_path, r"\\server\share\file.txt")

    assert_clean_provenance({"note": "Clean metadata verification"})


def test_io_utils_structured_input_and_utf8_lf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pure LF, no BOM output even on CRLF input
    f = tmp_path / "sample.txt"
    write_text_utf8(f, "Satır 1 — Türkçe ğüşiöç\r\nSatır 2\r\n")
    raw_bytes = f.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in raw_bytes
    assert read_text_utf8(f) == "Satır 1 — Türkçe ğüşiöç\nSatır 2\n"
    assert sha256_file(f) == sha256_bytes(raw_bytes)

    # JSONL helpers
    jl = tmp_path / "items.jsonl"
    write_jsonl(jl, [{"id": 1, "text": "Örnek"}])
    append_jsonl(jl, {"id": 2, "text": "İkinci"})
    assert read_jsonl(jl) == [{"id": 1, "text": "Örnek"}, {"id": 2, "text": "İkinci"}]

    # load_structured_input with BOM UTF-8 file
    bom_json = tmp_path / "payload.json"
    bom_json.write_bytes(b"\xef\xbb\xbf" + json.dumps({"title": "Türkçe Başlık"}).encode("utf-8"))
    assert load_structured_input(bom_json, False) == {"title": "Türkçe Başlık"}

    # load_structured_input via --stdin with BOM bytes (PowerShell 5.1 simulation)
    fake_bytes = b"\xef\xbb\xbf" + json.dumps({"locale": "tr", "title": "İstanbul"}).encode("utf-8")

    class _FakeStdin:
        buffer = io.BytesIO(fake_bytes)

    monkeypatch.setattr("sys.stdin", _FakeStdin())
    assert load_structured_input(None, True) == {"locale": "tr", "title": "İstanbul"}

    with pytest.raises(ValueError):
        load_structured_input(bom_json, True)
    with pytest.raises(ValueError):
        load_structured_input(None, False)


# ---------------------------------------------------------------------------
# 3. CLI End-to-End Tests (`ri init`, `status`, `doctor`, `config`, stubs)
# ---------------------------------------------------------------------------


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def test_cli_init_status_doctor_config_and_stubs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_dir = tmp_path / "my-2209a-study"

    # 1. ri init
    code, res = _run_cli_json(
        capsys,
        [
            "init",
            str(ws_dir),
            "--pack",
            "tubitak-2209a",
            "--locale",
            "tr",
            "--title",
            "Makine Öğrenmesi Destekli Analiz",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert res["ok"] is True
    assert res["workspace_id"] == "my-2209a-study"
    assert res["capability_gates"]["CG1_WORKSPACE_VALID"] == "passed"
    assert (ws_dir / "CLAUDE.md").read_text(encoding="utf-8") == "@AGENTS.md\n"
    assert not (ws_dir / ".agents" / "skills").exists()

    # 2. ri status --json (with --workspace after subcommand)
    code, status_res = _run_cli_json(capsys, ["status", "--workspace", str(ws_dir), "--json"])
    assert code == int(ExitCode.OK)
    assert status_res["ok"] is True
    assert status_res["data"]["title"] == "Makine Öğrenmesi Destekli Analiz"
    assert status_res["data"]["live_counts"]["catalog_sources"] == 0

    # 3. ri doctor --json
    code, doc_res = _run_cli_json(capsys, ["doctor", "--workspace", str(ws_dir), "--json"])
    assert code == int(ExitCode.OK)
    assert doc_res["ok"] is True
    assert doc_res["data"]["checks"]["python"]["ok"] is True
    assert doc_res["data"]["checks"]["license_hygiene"]["ok"] is True
    assert doc_res["data"]["checks"]["workspace"]["workspace_json"]["ok"] is True

    # 4. ri config show --json
    code, cfg_show = _run_cli_json(capsys, ["config", "show", "--workspace", str(ws_dir), "--json"])
    assert code == int(ExitCode.OK)
    assert cfg_show["data"]["locale"] == "tr"

    # 5. ri config set --input (valid nested + dotted update)
    patch_file = tmp_path / "patch.json"
    write_json(
        patch_file,
        {
            "title": "Güncellenmiş Araştırma Başlığı",
            "locale": "en",
            "pack_config.call_year": 2026,
        },
    )
    code, cfg_set = _run_cli_json(
        capsys,
        ["config", "set", "--workspace", str(ws_dir), "--input", str(patch_file), "--json"],
    )
    assert code == int(ExitCode.OK)
    assert cfg_set["data"]["title"] == "Güncellenmiş Araştırma Başlığı"
    assert cfg_set["data"]["locale"] == "en"
    assert cfg_set["data"]["pack_config"]["call_year"] == 2026

    # 6. ri config set --input (invalid schema fails closed and leaves file intact)
    bad_patch = tmp_path / "bad_patch.json"
    write_json(bad_patch, {"locale": "fr", "unknown_field": True})
    code, bad_res = _run_cli_json(
        capsys,
        ["config", "set", "--workspace", str(ws_dir), "--input", str(bad_patch), "--json"],
    )
    assert code == int(ExitCode.USAGE_ERROR)
    assert bad_res["ok"] is False
    assert bad_res["errors"][0]["code"] == "CONFIG_VALIDATION_ERROR"
    assert Workspace.open(ws_dir).load_config().locale == "en"

    # 7. Registered command without subcommand returns clean usage error,
    #    and an unregistered module entry returns clean stub envelope
    code, disc_res = _run_cli_json(capsys, ["discover", "--json"])
    assert code == int(ExitCode.USAGE_ERROR)
    assert disc_res["ok"] is False
    assert disc_res["errors"][0]["code"] == "MISSING_SUBCOMMAND"

    from research_intel.cli import app as cli_app

    monkeypatch.setattr(
        cli_app,
        "COMMAND_MODULES",
        (*cli_app.COMMAND_MODULES, ("research_intel.cli.cmd_unregistered_test", ("future-cmd",))),
    )
    code, stub_res = _run_cli_json(capsys, ["future-cmd", "--json"])
    assert code == int(ExitCode.USAGE_ERROR)
    assert stub_res["ok"] is False
    assert stub_res["errors"][0]["code"] == "COMMAND_NOT_REGISTERED"


# ---------------------------------------------------------------------------
# 4. Provenance JSON-LD & Multi-Format AI Disclosure Tests
# ---------------------------------------------------------------------------


def test_provenance_jsonld_and_all_four_ai_disclosure_formats(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "prov-ws",
        pack_id="tubitak-2209a",
        locale="tr",
        title="Kanıt Tabanlı Araştırma",
    )

    # Zero-LLM baseline across all 4 formats
    for fmt in ("tubitak-uyz", "ieee", "elsevier", "generic"):
        text = export_ai_disclosure(ws, fmt=fmt)
        assert isinstance(text, str) and len(text) > 30

    ev1 = record_event(
        ws,
        activity_type="source_verify",
        tool_name="ri verify catalog",
        agent_kind="deterministic_tool",
        agent_id="ri-cli",
        used_entity_ids=["src-cohen-1960"],
        generated_entity_ids=["src-cohen-1960"],
        llm_involved=False,
        disclosure_category="none",
        human_verified=True,
        summary_note="Layer A reconciliation clean.",
    )
    ev2 = record_event(
        ws,
        activity_type="language_edit",
        tool_name="host-agent",
        agent_kind="llm_model",
        agent_id="claude-editor",
        host_platform="claude_code",
        model_id="claude-sonnet-4-6",
        used_entity_ids=["ev-cohen-001"],
        generated_entity_ids=["art-draft-01"],
        was_derived_from=["ev-cohen-001"],
        llm_involved=True,
        disclosure_category="language_editing",
        human_verified=True,
        summary_note="Academic Turkish proofreading checked by lead researcher.",
    )
    ev3 = record_event(
        ws,
        activity_type="reviewer_simulation",
        tool_name="host-agent",
        agent_kind="llm_model",
        agent_id="codex-critic",
        host_platform="openai_codex",
        model_id="gpt-5.4",
        used_entity_ids=["art-draft-01"],
        generated_entity_ids=["art-review-01"],
        llm_involved=True,
        disclosure_category="critical_review_simulation",
        human_verified=False,
        summary_note="Simulated independent reviewer checklist.",
    )

    events = load_events(ws)
    assert [e.prov_id for e in events] == [ev1.prov_id, ev2.prov_id, ev3.prov_id]
    chain_rep = verify_provenance_chain(ws)
    assert chain_rep["ok"] is True
    assert chain_rep["chained_events"] == 3
    assert ev2.chain_prev_sha256 == ev1.chain_event_sha256
    assert ev3.chain_prev_sha256 == ev2.chain_event_sha256

    jsonld = export_prov_jsonld(ws)
    assert "@context" in jsonld and jsonld["@context"]["prov"] == "http://www.w3.org/ns/prov#"
    graph = jsonld["@graph"]
    graph_ids = [node["@id"] for node in graph]
    assert len(graph_ids) == len(set(graph_ids))
    types = {node["@type"] for node in graph}
    assert {"prov:Activity", "prov:Agent", "prov:Entity"}.issubset(types)
    derived_nodes = [n for n in graph if "prov:wasDerivedFrom" in n]
    assert len(derived_nodes) == 1
    assert derived_nodes[0]["@id"] == "urn:ri:entity:art-draft-01"

    uyz = export_ai_disclosure(ws, fmt="tubitak-uyz")
    assert "TÜBİTAK" in uyz
    assert "claude-sonnet-4-6" in uyz
    assert "gpt-5.4" in uyz
    assert "UYARI" in uyz  # ev3 has human_verified=False

    ieee = export_ai_disclosure(ws, fmt="ieee")
    assert "IEEE" in ieee
    assert "claude-sonnet-4-6" in ieee
    assert "WARNING" in ieee

    elsevier = export_ai_disclosure(ws, fmt="elsevier")
    assert "Declaration of Generative AI" in elsevier
    assert "gpt-5.4" in elsevier

    generic_tr = export_ai_disclosure(ws, fmt="generic")
    assert "Yapay Zekâ Kullanım Şeffaflık Özeti" in generic_tr

    with pytest.raises(ValueError, match="Unsupported AI disclosure format"):
        export_ai_disclosure(ws, fmt="invalid-fmt")  # type: ignore[arg-type]


def test_zero_circular_imports_from_any_entry_package() -> None:
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor

    modules = (
        "research_intel.schemas",
        "research_intel.core",
        "research_intel.cli.app",
    )

    def _check_import(module: str) -> tuple[str, subprocess.CompletedProcess[str]]:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", f"import {module}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return module, proc

    with ThreadPoolExecutor(max_workers=len(modules)) as pool:
        for module, proc in pool.map(_check_import, modules):
            assert proc.returncode == 0, f"Importing {module} failed: {proc.stderr}"
