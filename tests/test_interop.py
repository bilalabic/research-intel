"""Comprehensive 100% offline tests for Zotero, Better BibTeX, Obsidian, and Pandoc interop.

ZERO live network calls: every HTTP test uses ``respx.mock(assert_all_mocked=True)``.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
import yaml

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import read_json, read_text_utf8, write_json, write_text_utf8
from research_intel.core.provenance import load_events
from research_intel.core.workspace import Workspace
from research_intel.interop import (
    DEFAULT_ZOTERO_BASE_URL,
    ZoteroSecurityError,
    export_obsidian_vault,
    export_pandoc_bundle,
    import_better_bibtex_csl,
    pull_from_zotero,
    push_to_zotero,
    run_pandoc_if_available,
    validate_zotero_url,
)
from research_intel.knowledge.store import add_claim, add_evidence
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceFiles,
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
    CliEnvelope,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan

SAMPLE_SHA256 = "a" * 64


def _make_workspace(tmp_path: Path, name: str = "interop-ws") -> Workspace:
    return Workspace.init_workspace(
        tmp_path / name,
        pack_id="tubitak-2209a",
        locale="tr",
        title="Araştırmacı Araçları Entegrasyon Projesi",
    )


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any], str]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload, captured.err


def _seed_rich_workspace(ws: Workspace) -> dict[str, SourceRecord]:
    """Populate workspace with L1/L2/L3/RETRACTED sources, evidence, claims, and synthesis."""
    catalog = ws.load_catalog()

    src_l1 = SourceRecord(
        source_id="src-cohen-1960-kappa",
        citekey="Cohen1960Nominal",
        csl=CslItem(
            id="Cohen1960Nominal",
            type="article-journal",
            title="A Coefficient of Agreement for Nominal Scales",
            author=[CslAuthor(family="Cohen", given="Jacob")],
            issued=CslIssued(date_parts=[[1960]]),
            container_title="Educational and Psychological Measurement",
            volume="20",
            issue="1",
            page="37-46",
            DOI="10.1177/001316446002000104",
            abstract="Defines chance-corrected nominal agreement kappa.",
        ),
        identifiers=SourceIdentifiers(
            doi="10.1177/001316446002000104",
            zotero_item_key="ZOTL1001",
        ),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="full_text_parsed",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            vor_status="vor",
            sources_consulted=["crossref", "openalex"],
        ),
        files=SourceFiles(
            local_pdf_path="sources/pdfs/cohen1960.pdf",
            pdf_sha256=SAMPLE_SHA256,
            ingest_method="oa_api",
        ),
        tags=["statistics", "interrater"],
    )

    src_l2 = SourceRecord(
        source_id="src-yilmaz-2023-nlp",
        citekey="Yilmaz2023Study",
        csl=CslItem(
            id="Yilmaz2023Study",
            type="article-journal",
            title="Türkçe Akademik Metinlerde Atıf Çıkarımı",
            author=[CslAuthor(family="Yılmaz", given="Ayşe")],
            issued=CslIssued(date_parts=[[2023]]),
            container_title="Bilişim Teknolojileri Dergisi",
            DOI="10.17671/gazibtd.123456",
            abstract="Bu çalışma Türkçe bilimsel metinlerde atıf doğruluğunu inceler.",
        ),
        identifiers=SourceIdentifiers(doi="10.17671/gazibtd.123456"),
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            vor_status="vor",
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(ingest_method="abstract_only"),
        tags=["turkish-nlp"],
    )

    src_l3 = SourceRecord(
        source_id="src-kaya-2022-book",
        citekey="Kaya:2022Book",
        csl=CslItem(
            id="Kaya:2022Book",
            type="book",
            title="Araştırma Yöntemleri El Kitabı",
            author=[CslAuthor(family="Kaya", given="Mehmet")],
            issued=CslIssued(date_parts=[[2022]]),
            ISBN="978-605-0000-00-1",
        ),
        identifiers=SourceIdentifiers(isbn="978-605-0000-00-1"),
        evidence_tier=EvidenceTier.L3_METADATA_CITED,
        user_attestation=UserAttestation(
            attested_by="lead-researcher",
            reason="printed_book",
            notes="Checked physical library copy.",
        ),
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.MANUAL_HITL_VERIFIED,
            retraction_status="clean",
            vor_status="not_applicable",
            sources_consulted=["manual_hitl"],
        ),
        files=SourceFiles(ingest_method="metadata_only"),
        tags=["methodology"],
    )

    src_retracted = SourceRecord(
        source_id="src-retracted-2023-bad",
        citekey="Retracted2023Bad",
        csl=CslItem(
            id="Retracted2023Bad",
            type="article-journal",
            title="Fabricated Biomarker Evaluation Study",
            author=[CslAuthor(family="Doe", given="Jane")],
            issued=CslIssued(date_parts=[[2023]]),
            DOI="10.1000/retracted-bad-1",
            abstract="Claimed 99.9% accuracy on synthetic patients.",
        ),
        identifiers=SourceIdentifiers(doi="10.1000/retracted-bad-1"),
        evidence_tier=EvidenceTier.RETRACTED_BLOCKED,
        lifecycle_status="blocked_retracted",
        verification=SourceVerification(
            status=VerificationStatus.RETRACTED_BLOCKED,
            retraction_status="retracted",
            retraction_reason="Falsification/Fabrication of Data",
            sources_consulted=["retraction_watch_offline"],
        ),
        files=SourceFiles(ingest_method="abstract_only"),
        tags=["retracted-sample"],
    )

    for rec in (src_l1, src_l2, src_l3, src_retracted):
        catalog.upsert(rec)
    ws.save_catalog(catalog)

    ev_l1 = EvidenceUnit(
        evidence_id="ev-cohen-0001",
        source_id=src_l1.source_id,
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="quote",
        verbatim_quote="The coefficient kappa is the proportion of agreement after chance.",
        anchor=SourceSpan(
            parser_engine="pypdfium2",
            doc_sha256=SAMPLE_SHA256,
            page_no=2,
            char_start=100,
            char_end=165,
            anchor_status="exact_match",
        ),
        anchor_verified=True,
    )
    add_evidence(ws, ev_l1)

    ev_l2 = EvidenceUnit(
        evidence_id="ev-yilmaz-0002",
        source_id=src_l2.source_id,
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        kind="abstract_summary",
        verbatim_quote="Bu çalışma Türkçe bilimsel metinlerde atıf doğruluğunu inceler.",
        anchor=SourceSpan(
            parser_engine="api_abstract",
            anchor_status="abstract_matched",
        ),
        anchor_verified=True,
    )
    add_evidence(ws, ev_l2)

    claim_l1 = ClaimRecord(
        claim_id="clm-kappa-0001",
        statement="Cohen's kappa corrects nominal inter-rater agreement for chance agreement.",
        modality="methodological",
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        scope_caveats=["Applies to nominal rating categories."],
        evidence_links=[
            EvidenceLink(
                evidence_id=ev_l1.evidence_id,
                relation="supports",
                evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            )
        ],
        entailment=ClaimEntailment(status=EntailmentStatus.SUPPORTED),
    )
    add_claim(ws, claim_l1)

    claim_l2 = ClaimRecord(
        claim_id="clm-tr-nlp-0002",
        statement="Turkish scientific texts require locale-aware citation parsing accuracy.",
        modality="descriptive",
        strongest_evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        scope_caveats=["Based on abstract-only inspection (full text not yet parsed)."],
        evidence_links=[
            EvidenceLink(
                evidence_id=ev_l2.evidence_id,
                relation="supports",
                evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            )
        ],
        entailment=ClaimEntailment(status=EntailmentStatus.PARTIALLY_SUPPORTED),
    )
    add_claim(ws, claim_l2)

    write_text_utf8(
        ws.synthesis_dir / "theme-agreement.md",
        "# Agreement & Citation Theme\n\n"
        "Inter-rater metrics build on [@Cohen1960Nominal] and Turkish citation tools "
        "[@Yilmaz2023Study], while excluding [@Retracted2023Bad].\n",
    )

    return {
        "l1": src_l1,
        "l2": src_l2,
        "l3": src_l3,
        "retracted": src_retracted,
    }


def _parse_frontmatter(md_text: str) -> dict[str, Any]:
    assert md_text.startswith("---\n")
    end_idx = md_text.index("\n---\n", 4)
    raw_yaml = md_text[4:end_idx]
    parsed = yaml.safe_load(raw_yaml)
    assert isinstance(parsed, dict)
    return parsed


# ---------------------------------------------------------------------------
# 1. SSRF Guard & Zotero Local API Pull/Push Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "good_url",
    [
        DEFAULT_ZOTERO_BASE_URL,
        "http://127.0.0.1:23119/api/users/0/items",
        "http://[::1]:23119/api",
        "https://localhost:23119/api/users/0/items",
    ],
)
def test_zotero_ssrf_guard_allows_loopback(good_url: str) -> None:
    assert validate_zotero_url(good_url) == good_url


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://evil.example.com:23119/api/users/0/items",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0:23119/api/users/0/items",
        "http://localhost.evil.com/api/users/0/items",
        "http://user:pass@localhost:23119/api/users/0/items",
        "file:///etc/passwd",
        "http://192.168.1.50:23119/api",
    ],
)
def test_zotero_ssrf_guard_rejects_non_loopback_and_unsafe(bad_url: str) -> None:
    with pytest.raises(ZoteroSecurityError):
        validate_zotero_url(bad_url)


def test_zotero_pull_honest_tiers_dedup_and_provenance(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    # Pre-seed an existing verified L1 source whose DOI overlaps with Zotero payload
    seeded = _seed_rich_workspace(ws)
    existing_l1_doi = seeded["l1"].identifiers.doi

    csl_payload = [
        # 1. Duplicate of existing catalog source (different DOI URL form) -> must NOT overwrite!
        {
            "id": "http://zotero.org/users/local/0/items/DUP0001",
            "type": "article-journal",
            "title": "A Coefficient of Agreement for Nominal Scales",
            "author": [{"family": "Cohen", "given": "Jacob"}],
            "issued": {"date-parts": [[1960]]},
            "DOI": f"https://doi.org/{existing_l1_doi.upper()}",
            "abstract": "Should be skipped as duplicate.",
        },
        # 2. New item WITH abstract -> L2_ABSTRACT_ONLY, UNVERIFIED, retraction unchecked
        {
            "id": "http://zotero.org/users/local/0/items/ZOTNEW01",
            "citation-key": "Vaswani2017Attention",
            "type": "paper-conference",
            "title": "Attention Is All You Need",
            "author": [{"family": "Vaswani", "given": "Ashish"}],
            "issued": {"date-parts": [[2017]]},
            "container-title": "NeurIPS",
            "DOI": "10.48550/arXiv.1706.03762",
            "abstract": "We propose a new simple network architecture, the Transformer.",
            "keyword": "transformers; deep-learning",
        },
        # 3. Duplicate within same Zotero batch -> skipped
        {
            "id": "http://zotero.org/users/local/0/items/ZOTDUP02",
            "type": "paper-conference",
            "title": "Attention Is All You Need (Duplicate)",
            "author": [{"family": "Vaswani", "given": "Ashish"}],
            "issued": {"date-parts": [[2017]]},
            "DOI": "https://doi.org/10.48550/ARXIV.1706.03762",
        },
        # 4. New item WITHOUT abstract -> L3_METADATA_CITED with UserAttestation
        {
            "id": "http://zotero.org/users/local/0/items/ZOTBOOK1",
            "citation-key": "Creswell2018Research",
            "type": "book",
            "title": "Research Design: Qualitative, Quantitative, and Mixed Methods Approaches",
            "author": [{"family": "Creswell", "given": "John W."}],
            "issued": {"date-parts": [[2018]]},
            "ISBN": "978-1506386706",
        },
    ]

    with respx.mock(assert_all_mocked=True) as mock_router:
        route = mock_router.get(
            "http://localhost:23119/api/users/0/items/top",
            params={"format": "csljson", "limit": "100"},
        ).mock(return_value=httpx.Response(200, json=csl_payload))

        res = pull_from_zotero(ws, save=True)
        assert route.called

    assert res.ok is True
    assert res.exit_code == ExitCode.OK
    assert res.new_count == 2
    assert res.saved_count == 2
    assert res.duplicates_skipped == 2
    assert any(w.code == "LAYER_A_VERIFICATION_REQUIRED" for w in res.warnings)
    assert res.provenance_event_id is not None

    by_ck = {r.citekey: r for r in res.records}
    assert set(by_ck) == {"Vaswani2017Attention", "Creswell2018Research"}

    # Honest L2 mapping
    vaswani = by_ck["Vaswani2017Attention"]
    assert vaswani.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
    assert vaswani.user_attestation is None
    assert vaswani.verification.status == VerificationStatus.UNVERIFIED
    assert vaswani.verification.retraction_status == "unchecked"
    assert vaswani.lifecycle_status == "candidate"
    assert vaswani.identifiers.zotero_item_key == "ZOTNEW01"
    assert vaswani.files.ingest_method == "zotero_sync"

    # Honest L3 mapping with UserAttestation (book)
    creswell = by_ck["Creswell2018Research"]
    assert creswell.evidence_tier == EvidenceTier.L3_METADATA_CITED
    assert creswell.user_attestation is not None
    assert creswell.user_attestation.reason == "printed_book"
    assert creswell.verification.status == VerificationStatus.UNVERIFIED
    assert creswell.verification.retraction_status == "unchecked"

    # NEVER fabricates L1_FULLTEXT_SPAN
    assert all(r.evidence_tier != EvidenceTier.L1_FULLTEXT_SPAN for r in res.records)

    # Existing verified L1 catalog source MUST remain intact (not clobbered!)
    reloaded = ws.load_catalog()
    cohen_after = reloaded.get_by_id("src-cohen-1960-kappa")
    assert cohen_after is not None
    assert cohen_after.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN
    assert cohen_after.verification.status == VerificationStatus.VERIFIED
    assert cohen_after.verification.retraction_status == "clean"

    # Scrubbed ProvenanceEvent recorded
    events = load_events(ws)
    prov = next(ev for ev in events if ev.prov_id == res.provenance_event_id)
    assert prov.activity_type == "api_discovery"
    assert prov.tool_name == "ri interop zotero-pull"
    assert prov.privacy_scrubbed is True


def test_zotero_pull_native_items_and_collection_endpoint(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    native_items = [
        {
            "key": "NATV0001",
            "data": {
                "itemType": "journalArticle",
                "title": "Local Zotero Native Normalization Test",
                "creators": [
                    {"creatorType": "author", "firstName": "Deniz", "lastName": "Öztürk"}
                ],
                "date": "2024-05-10",
                "publicationTitle": "Journal of Reproducible Science",
                "DOI": "10.5555/native-test-2024",
                "abstractNote": "Tests native Zotero JSON item parsing.",
                "extra": "Citation Key: Ozturk2024Native",
                "tags": [{"tag": "local-api"}],
            },
        },
        {
            "key": "ATT00001",
            "data": {"itemType": "attachment", "title": "Full Text PDF"},
        },
    ]

    with respx.mock(assert_all_mocked=True) as mock_router:
        route = mock_router.get(
            "http://localhost:23119/api/users/0/collections/COL99/items/top",
            params={"format": "csljson", "limit": "100"},
        ).mock(return_value=httpx.Response(200, json=native_items))

        res = pull_from_zotero(ws, collection_key="COL99", save=False)
        assert route.called

    assert res.ok is True
    assert res.new_count == 1
    assert res.saved_count == 0
    assert res.skipped_items == 1  # attachment skipped
    rec = res.records[0]
    assert rec.citekey == "Ozturk2024Native"
    assert rec.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
    assert rec.identifiers.zotero_item_key == "NATV0001"
    # save=False did not modify catalog
    assert len(ws.load_catalog().sources) == 0


def test_zotero_pull_rejects_redirect_and_external_host(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)

    with pytest.raises(ZoteroSecurityError):
        pull_from_zotero(ws, base_url="https://attacker.example/api/users/0/items")

    with respx.mock(assert_all_mocked=True) as mock_router:
        mock_router.get(
            "http://localhost:23119/api/users/0/items/top",
            params={"format": "csljson", "limit": "100"},
        ).mock(
            return_value=httpx.Response(
                302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
            )
        )
        res = pull_from_zotero(ws)
    assert res.ok is False
    assert res.errors[0].code == "ZOTERO_REDIRECT_BLOCKED"


def test_zotero_push_fail_closed_without_confirm_write(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    _seed_rich_workspace(ws)

    # Zero mocked routes -> proves ZERO HTTP calls happen without confirm_write=True
    with respx.mock(assert_all_mocked=True):
        res = push_to_zotero(ws, confirm_write=False)

    assert res.ok is False
    assert res.exit_code == ExitCode.USAGE_ERROR
    assert res.errors[0].code == "WRITE_CONFIRMATION_REQUIRED"
    assert "--confirm-write" in (res.errors[0].remediation or "")


def test_zotero_push_handles_zotero_7_to_9_405_remediation(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    _seed_rich_workspace(ws)

    with respx.mock(assert_all_mocked=True) as mock_router:
        route = mock_router.post("http://localhost:23119/api/users/0/items").mock(
            return_value=httpx.Response(405, text="Method Not Allowed")
        )
        res = push_to_zotero(ws, confirm_write=True)
        assert route.called

    assert res.ok is False
    assert res.status_code == 405
    assert res.errors[0].code == "ZOTERO_READ_ONLY_API"
    remediation = res.errors[0].remediation or ""
    assert "Zotero 10+" in remediation
    assert "/api/local/authorize" in remediation
    assert "ri export" in remediation


def test_zotero_push_zotero_10_success_skips_blocked_and_scrubs_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_workspace(tmp_path)
    _seed_rich_workspace(ws)
    secret_tok = "zotero-secret-local-token-9999"
    monkeypatch.setenv("ZOTERO_API_KEY", secret_tok)

    captured_payload: list[dict[str, Any]] = []

    def _handle_post(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Zotero-API-Version") == "3"
        assert request.headers.get("Zotero-API-Key") == secret_tok
        body = json.loads(request.content.decode("utf-8"))
        captured_payload.extend(body)
        return httpx.Response(
            200,
            json={"successful": {str(i): {"key": f"K{i}"} for i in range(len(body))}, "failed": {}},
        )

    with respx.mock(assert_all_mocked=True) as mock_router:
        mock_router.post("http://localhost:23119/api/users/0/items").mock(side_effect=_handle_post)
        res = push_to_zotero(ws, confirm_write=True)

    assert res.ok is True
    assert res.exit_code == ExitCode.OK
    # L1, L2, L3 pushed; RETRACTED_BLOCKED skipped!
    assert res.pushed_count == 3
    assert res.skipped_blocked_count == 1
    assert len(captured_payload) == 3
    assert all("Fabricated Biomarker" not in item["title"] for item in captured_payload)
    assert any(w.code == "BLOCKED_SOURCES_SKIPPED" for w in res.warnings)

    # Verify secret token never leaked into provenance log
    raw_prov = read_text_utf8(ws.provenance_path)
    assert secret_tok not in raw_prov


# ---------------------------------------------------------------------------
# 2. Better BibTeX Offline CSL-JSON Import Tests
# ---------------------------------------------------------------------------


def test_better_bibtex_csl_import_offline(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    bbt_file = tmp_path / "better-bibtex-export.json"
    bbt_payload = {
        "items": [
            {
                "id": "vanRossum2024Python",
                "citation-key": "vanRossum2024Python",
                "type": "article-journal",
                "title": "Deterministic Research Pipelines in Python",
                "author": [
                    {"non-dropping-particle": "van", "family": "Rossum", "given": "Guido"}
                ],
                "issued": {"date-parts": [["2024", "06"]]},
                "container-title": "SoftwareX",
                "DOI": "10.1016/j.softx.2024.100001",
                "abstract": "Demonstrates reproducible deterministic pipelines.",
            },
            {
                "id": "YOKThesis2023",
                "type": "thesis",
                "title": "Akademik Bilgi Erişim Sistemlerinin Değerlendirilmesi",
                "author": [{"family": "Demir", "given": "Can"}],
                "issued": {"literal": "2023"},
                "publisher": "İstanbul Teknik Üniversitesi",
            },
        ]
    }
    write_json(bbt_file, bbt_payload)

    # Dry-run (save=False)
    dry_res = import_better_bibtex_csl(ws, bbt_file, save=False)
    assert dry_res.ok is True
    assert dry_res.new_count == 2
    assert dry_res.saved_count == 0
    assert len(ws.load_catalog().sources) == 0

    # Persist (save=True)
    save_res = import_better_bibtex_csl(ws, bbt_file, save=True)
    assert save_res.ok is True
    assert save_res.new_count == 2
    assert save_res.saved_count == 2

    catalog = ws.load_catalog()
    assert len(catalog.sources) == 2
    py_rec = catalog.get_by_citekey("vanRossum2024Python")
    assert py_rec is not None
    assert py_rec.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
    assert py_rec.csl.author and py_rec.csl.author[0].family == "van Rossum"
    assert py_rec.verification.status == VerificationStatus.UNVERIFIED
    assert py_rec.verification.retraction_status == "unchecked"

    thesis_rec = catalog.get_by_citekey("YOKThesis2023")
    assert thesis_rec is not None
    assert thesis_rec.evidence_tier == EvidenceTier.L3_METADATA_CITED
    assert thesis_rec.user_attestation is not None
    assert thesis_rec.user_attestation.reason == "yok_thesis_awaiting_pdf"

    # Re-importing the same file deduplicates both entries cleanly
    dup_res = import_better_bibtex_csl(ws, bbt_file, save=True)
    assert dup_res.ok is True
    assert dup_res.new_count == 0
    assert dup_res.duplicates_skipped == 2


# ---------------------------------------------------------------------------
# 3. Obsidian Vault Exporter Tests
# ---------------------------------------------------------------------------


def test_obsidian_vault_export_frontmatter_wikilinks_and_callouts(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    _seed_rich_workspace(ws)
    vault_dir = tmp_path / "obsidian-vault"

    res = export_obsidian_vault(ws, vault_dir)
    assert res.sources_exported == 4
    assert res.evidence_exported == 2
    assert res.claims_exported == 2
    assert res.synthesis_exported == 1
    assert res.flagged_warnings_count >= 3
    assert res.provenance_event_id is not None
    assert any(w.code == "RETRACTED_SOURCES_FLAGGED" for w in res.warnings)

    # Check L1 source note (frontmatter, zotero link, evidence wikilink, quote callout)
    cohen_note = read_text_utf8(vault_dir / "sources" / "Cohen1960Nominal.md")
    cohen_fm = _parse_frontmatter(cohen_note)
    assert cohen_fm["citekey"] == "Cohen1960Nominal"
    assert cohen_fm["doi"] == "10.1177/001316446002000104"
    assert cohen_fm["year"] == 1960
    assert cohen_fm["evidence_tier"] == "L1_FULLTEXT_SPAN"
    assert cohen_fm["retraction_status"] == "clean"
    assert "statistics" in cohen_fm["tags"]
    assert "[[ev-cohen-0001]]" in cohen_note
    assert "[[clm-kappa-0001]]" in cohen_note
    assert "> [!quote]" in cohen_note
    assert "zotero://select/library/items/ZOTL1001" in cohen_note

    # Check L2 source note has visible L2_ABSTRACT_ONLY warning callout
    l2_note = read_text_utf8(vault_dir / "sources" / "Yilmaz2023Study.md")
    l2_fm = _parse_frontmatter(l2_note)
    assert l2_fm["evidence_tier"] == "L2_ABSTRACT_ONLY"
    assert "> [!warning] L2_ABSTRACT_ONLY" in l2_note

    # Check L3 source note (colon in citekey sanitized safely on Windows!)
    l3_path = vault_dir / "sources" / "Kaya_2022Book.md"
    assert l3_path.is_file()
    l3_note = read_text_utf8(l3_path)
    l3_fm = _parse_frontmatter(l3_note)
    assert l3_fm["citekey"] == "Kaya:2022Book"
    assert l3_fm["evidence_tier"] == "L3_METADATA_CITED"
    assert "> [!warning] L3_METADATA_CITED" in l3_note

    # Check RETRACTED_BLOCKED source note has visible retraction warning callout
    ret_note = read_text_utf8(vault_dir / "sources" / "Retracted2023Bad.md")
    ret_fm = _parse_frontmatter(ret_note)
    assert ret_fm["evidence_tier"] == "RETRACTED_BLOCKED"
    assert ret_fm["retraction_status"] == "retracted"
    assert "> [!warning] RETRACTED_BLOCKED" in ret_note
    assert "Falsification/Fabrication of Data" in ret_note

    # Check Claim note links to both [[evidence_id]] and [[citekey]]
    claim_note = read_text_utf8(vault_dir / "claims" / "clm-kappa-0001.md")
    assert "[[Cohen1960Nominal]]" in claim_note
    assert "[[ev-cohen-0001]]" in claim_note
    assert "> [!quote]" in claim_note

    # Check synthesis note exported with referenced source wikilinks & retracted warning
    synth_note = read_text_utf8(vault_dir / "synthesis" / "theme-agreement.md")
    assert "[[Cohen1960Nominal]]" in synth_note
    assert "[[Yilmaz2023Study]]" in synth_note
    assert "> [!warning] RETRACTED_BLOCKED Reference: Retracted2023Bad" in synth_note

    # Verify all written files are pure LF UTF-8 without BOM
    for fpath_str in res.files_written:
        raw = Path(fpath_str).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")
        assert b"\r" not in raw


# ---------------------------------------------------------------------------
# 4. Pandoc --citeproc Bundle & Runner Tests
# ---------------------------------------------------------------------------


def test_pandoc_bundle_normalizes_citations_excludes_blocked_and_degrades(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_workspace(tmp_path)
    _seed_rich_workspace(ws)

    draft_md = tmp_path / "draft.md"
    write_text_utf8(
        draft_md,
        "# Draft Paper\n\n"
        "Agreement metrics [[Cohen1960Nominal]] and Turkish parsing (Yılmaz, 2023) are key.\n"
        "Also normalized case [@cohen1960nominal] and blocked [@Retracted2023Bad].\n"
        "Preserve inline code `[[Cohen1960Nominal]]` and fenced code:\n\n"
        "```markdown\n"
        "[[Cohen1960Nominal]] and (Yılmaz, 2023)\n"
        "```\n",
    )

    bundle_dir = tmp_path / "pandoc-out"
    bundle = export_pandoc_bundle(
        ws,
        draft_md,
        bundle_dir,
        csl_style="apa",
        output_format="docx",
    )

    # Canonical CSL-JSON bibliography excludes RETRACTED_BLOCKED source
    bib_items = read_json(bundle.bibliography_path)
    assert isinstance(bib_items, list)
    bib_ids = {item["id"] for item in bib_items}
    assert bib_ids == {"Cohen1960Nominal", "Yilmaz2023Study", "Kaya:2022Book"}
    assert "Retracted2023Bad" not in bib_ids
    assert bundle.excluded_blocked_count == 1

    # Inline citations normalized, code blocks preserved
    norm_md = read_text_utf8(bundle.normalized_markdown)
    assert "Agreement metrics [@Cohen1960Nominal] and Turkish parsing [@Yilmaz2023Study]" in norm_md
    assert "normalized case [@Cohen1960Nominal]" in norm_md
    assert "`[[Cohen1960Nominal]]`" in norm_md
    assert "```markdown\n[[Cohen1960Nominal]] and (Yılmaz, 2023)\n```" in norm_md
    assert bundle.normalized_citations_count >= 3
    assert "Retracted2023Bad" in bundle.blocked_citekeys
    assert any(w.code == "BLOCKED_SOURCE_CITED" for w in bundle.warnings)

    # Reproducible command array + manifest JSON
    assert bundle.command[0] == "pandoc"
    assert "--citeproc" in bundle.command
    assert "--bibliography" in bundle.command
    assert str(bundle.bibliography_path) in bundle.command
    assert bundle.manifest_path.is_file()
    manifest = read_json(bundle.manifest_path)
    assert manifest["csl_style"] == "apa"
    assert manifest["output_format"] == "docx"
    assert manifest["command"] == bundle.command

    # Graceful degradation when pandoc is NOT installed
    monkeypatch.setattr("research_intel.interop.pandoc.shutil.which", lambda _name: None)
    exec_res = run_pandoc_if_available(bundle, execute=True)
    assert exec_res.ok is True
    assert exec_res.executed is False
    assert exec_res.available is False
    assert any(w.code == "PANDOC_NOT_INSTALLED" for w in exec_res.warnings)
    assert "--citeproc" in (exec_res.warnings[0].remediation or "")


def test_pandoc_runner_executes_with_timeout_when_available(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_workspace(tmp_path)
    _seed_rich_workspace(ws)
    draft_md = tmp_path / "paper.md"
    write_text_utf8(draft_md, "# Paper\n\nSee [@Cohen1960Nominal].\n")

    bundle = export_pandoc_bundle(
        ws,
        draft_md,
        tmp_path / "bundle-html",
        csl_style="ieee",
        output_format="html",
    )

    called_kwargs: dict[str, Any] = {}

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        called_kwargs["cmd"] = cmd
        called_kwargs["timeout"] = kwargs.get("timeout")
        write_text_utf8(bundle.output_path, "<html><body>Rendered</body></html>\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(
        "research_intel.interop.pandoc.shutil.which", lambda _name: "/usr/bin/pandoc"
    )
    monkeypatch.setattr("research_intel.interop.pandoc.subprocess.run", _fake_run)

    # execute=False must NOT invoke subprocess.run
    no_exec = run_pandoc_if_available(bundle, execute=False)
    assert no_exec.executed is False
    assert no_exec.available is True
    assert "cmd" not in called_kwargs

    # execute=True invokes subprocess.run with timeout=120
    did_exec = run_pandoc_if_available(bundle, execute=True)
    assert did_exec.executed is True
    assert did_exec.ok is True
    assert did_exec.returncode == 0
    assert did_exec.output_path == bundle.output_path
    assert called_kwargs["cmd"][0] == "/usr/bin/pandoc"
    assert "--citeproc" in called_kwargs["cmd"]
    assert called_kwargs["timeout"] == 120


def test_zotero_and_bbt_error_handling_and_pandoc_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_workspace(tmp_path)

    # Zotero 403 local API disabled & ConnectError transient error
    with respx.mock(assert_all_mocked=True) as mock_router:
        mock_router.get(
            "http://localhost:23119/api/users/0/items/top",
            params={"format": "csljson", "limit": "100"},
        ).mock(return_value=httpx.Response(403))
        res_403 = pull_from_zotero(ws)
    assert res_403.ok is False
    assert res_403.errors[0].code == "ZOTERO_LOCAL_API_DISABLED"

    with respx.mock(assert_all_mocked=True) as mock_router:
        mock_router.get(
            "http://localhost:23119/api/users/0/items/top",
            params={"format": "csljson", "limit": "100"},
        ).mock(side_effect=httpx.ConnectError("Connection refused"))
        res_conn = pull_from_zotero(ws)
    assert res_conn.ok is False
    assert res_conn.exit_code == ExitCode.TRANSIENT_ERROR
    assert res_conn.errors[0].code == "ZOTERO_UNREACHABLE"

    # Better BibTeX missing file & malformed JSON
    res_missing = import_better_bibtex_csl(ws, tmp_path / "does-not-exist.json")
    assert res_missing.ok is False
    assert res_missing.exit_code == ExitCode.USAGE_ERROR
    assert res_missing.errors[0].code == "INPUT_FILE_NOT_FOUND"

    bad_json = tmp_path / "broken.json"
    write_text_utf8(bad_json, "{not-json")
    res_bad = import_better_bibtex_csl(ws, bad_json)
    assert res_bad.ok is False
    assert res_bad.errors[0].code == "INVALID_CSL_JSON"

    # Pandoc non-zero exit & timeout handling with explicit .csl file
    _seed_rich_workspace(ws)
    draft_md = tmp_path / "fail.md"
    write_text_utf8(draft_md, "# Test\n\n[@Cohen1960Nominal]\n")
    csl_file = tmp_path / "custom.csl"
    write_text_utf8(csl_file, "<style/>\n")
    bundle = export_pandoc_bundle(
        ws,
        draft_md,
        tmp_path / "bundle-csl",
        csl_style="apa",
        output_format="docx",
        csl_file=csl_file,
    )
    assert "--csl" in bundle.command
    assert str(csl_file.resolve()) in bundle.command

    monkeypatch.setattr(
        "research_intel.interop.pandoc.shutil.which", lambda _name: "/usr/bin/pandoc"
    )
    monkeypatch.setattr(
        "research_intel.interop.pandoc.subprocess.run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="citeproc error"),
    )
    fail_res = run_pandoc_if_available(bundle, execute=True)
    assert fail_res.ok is False
    assert fail_res.returncode == 1
    assert fail_res.errors[0].code == "PANDOC_EXECUTION_FAILED"

    def _raise_timeout(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=120)

    monkeypatch.setattr("research_intel.interop.pandoc.subprocess.run", _raise_timeout)
    to_res = run_pandoc_if_available(bundle, execute=True)
    assert to_res.ok is False
    assert to_res.errors[0].code == "PANDOC_TIMEOUT"


# ---------------------------------------------------------------------------
# 5. CLI `--json` End-to-End Round-Trip Tests (`ri interop ...`)
# ---------------------------------------------------------------------------


def test_cli_interop_round_trips(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_workspace(tmp_path)
    _seed_rich_workspace(ws)

    # 1. Missing subcommand -> USAGE_ERROR envelope
    code, env, _ = _run_cli_json(capsys, ["interop", "--json"])
    assert code == int(ExitCode.USAGE_ERROR)
    assert env["ok"] is False
    assert env["errors"][0]["code"] == "MISSING_SUBCOMMAND"

    # 2. zotero-pull SSRF guard via CLI
    code, env, _ = _run_cli_json(
        capsys,
        [
            "interop",
            "zotero-pull",
            "--workspace",
            str(ws.root),
            "--base-url",
            "http://evil.example.org/api/users/0/items",
            "--json",
        ],
    )
    assert code == int(ExitCode.USAGE_ERROR)
    assert env["errors"][0]["code"] == "SSRF_HOST_REJECTED"

    # 3. zotero-pull success via CLI
    with respx.mock(assert_all_mocked=True) as mock_router:
        mock_router.get(
            "http://localhost:23119/api/users/0/items/top",
            params={"format": "csljson", "limit": "100"},
        ).mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "CliPull2025",
                        "type": "article-journal",
                        "title": "CLI Pulled Paper",
                        "author": [{"family": "Arslan", "given": "Elif"}],
                        "issued": {"date-parts": [[2025]]},
                        "DOI": "10.1000/cli-pull-2025",
                        "abstract": "Abstract present for L2.",
                    }
                ],
            )
        )
        code, env, _ = _run_cli_json(
            capsys,
            ["interop", "zotero-pull", "--workspace", str(ws.root), "--save", "--json"],
        )
    assert code == int(ExitCode.OK)
    assert env["ok"] is True
    assert env["data"]["saved_count"] == 1
    assert env["data"]["records"][0]["evidence_tier"] == "L2_ABSTRACT_ONLY"

    # 4. zotero-push fail-closed without --confirm-write via CLI
    with respx.mock(assert_all_mocked=True):
        code, env, _ = _run_cli_json(
            capsys,
            ["interop", "zotero-push", "--workspace", str(ws.root), "--json"],
        )
    assert code == int(ExitCode.USAGE_ERROR)
    assert env["errors"][0]["code"] == "WRITE_CONFIRMATION_REQUIRED"

    # 5. zotero-push HTTP 405 graceful remediation via CLI
    with respx.mock(assert_all_mocked=True) as mock_router:
        mock_router.post("http://localhost:23119/api/users/0/items").mock(
            return_value=httpx.Response(405)
        )
        code, env, _ = _run_cli_json(
            capsys,
            [
                "interop",
                "zotero-push",
                "--workspace",
                str(ws.root),
                "--confirm-write",
                "--json",
            ],
        )
    assert code == int(ExitCode.ERROR)
    assert env["errors"][0]["code"] == "ZOTERO_READ_ONLY_API"

    # 6. bbt-import via CLI
    bbt_path = tmp_path / "cli-bbt.json"
    write_json(
        bbt_path,
        [
            {
                "id": "BbtCli2024",
                "type": "report",
                "title": "Institutional Technical Report",
                "author": [{"literal": "TÜBİTAK BİDEB"}],
                "issued": {"date-parts": [[2024]]},
            }
        ],
    )
    code, env, _ = _run_cli_json(
        capsys,
        [
            "interop",
            "bbt-import",
            "--workspace",
            str(ws.root),
            "--input",
            str(bbt_path),
            "--save",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert env["data"]["saved_count"] == 1
    assert env["data"]["records"][0]["evidence_tier"] == "L3_METADATA_CITED"

    # 7. obsidian-export via CLI
    obs_out = tmp_path / "cli-vault"
    code, env, _ = _run_cli_json(
        capsys,
        [
            "interop",
            "obsidian-export",
            "--workspace",
            str(ws.root),
            "--out",
            str(obs_out),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert env["data"]["sources_exported"] == 6
    assert (obs_out / "Index.md").is_file()

    # 8. pandoc-bundle --execute graceful degradation via CLI when pandoc missing
    md_file = tmp_path / "cli-draft.md"
    write_text_utf8(md_file, "# CLI Draft\n\nRef [[Cohen1960Nominal]].\n")
    pandoc_out = tmp_path / "cli-pandoc"
    monkeypatch.setattr("research_intel.interop.pandoc.shutil.which", lambda _name: None)
    code, env, _ = _run_cli_json(
        capsys,
        [
            "interop",
            "pandoc-bundle",
            str(md_file),
            "--workspace",
            str(ws.root),
            "--out",
            str(pandoc_out),
            "--style",
            "tubitak",
            "--format",
            "pdf",
            "--execute",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert env["ok"] is True
    assert env["data"]["csl_style"] == "tubitak"
    assert env["data"]["output_format"] == "pdf"
    assert env["data"]["executed"] is False
    assert env["data"]["pandoc_available"] is False
    assert any(w["code"] == "PANDOC_NOT_INSTALLED" for w in env["warnings"])
    assert (pandoc_out / "references.csl.json").is_file()
    assert (pandoc_out / "pandoc-manifest.json").is_file()
