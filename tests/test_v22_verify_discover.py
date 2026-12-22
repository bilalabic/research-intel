"""Regression tests for v2.2.0 discovery & verification hardening (V22-001..003, V22-013, V22-014).

ZERO live network calls: all HTTP interactions use ``respx.mock(assert_all_mocked=True)``
or ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from research_intel.audit.capability_gates import evaluate_gates
from research_intel.audit.screening import load_search_log
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json, write_jsonl, write_text_utf8
from research_intel.core.workspace import Workspace
from research_intel.discovery import dergipark_oai, semantic_scholar, tr_dizin
from research_intel.discovery.http_client import AcademicHttpClient
from research_intel.discovery.orchestrator import search_literature
from research_intel.export.prisma_flow import compute_prisma_counts
from research_intel.schemas import (
    CapabilityGateId,
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EvidenceTier,
    EvidenceUnit,
    ExitCode,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceSpan,
    SourceVerification,
    VerificationStatus,
)
from research_intel.schemas.screening import ScreeningRecord, SearchLogEntry
from research_intel.verify.reconcile import _are_linked_zenodo_dois, reconcile_source
from research_intel.verify.retraction import (
    RETRACTION_WATCH_CSV_URL,
    default_retraction_etag_path,
    sync_retraction_watch,
)
from research_intel.verify.service import verify_catalog, verify_source

SAMPLE_CSV = (
    "Record ID,Title,Subject,Institution,Journal,Publisher,Country,Author,URLS,ArticleType,"
    "RetractionDate,RetractionDOI,RetractionPubMedID,OriginalPaperDate,OriginalPaperDOI,"
    "OriginalPaperPubMedID,RetractionNature,Reason,Paywalled,Notes\n"
    "20001,Retracted Study Alpha,Bio,Uni,Journal A,Pub,US,Doe J,,Research Article,"
    "2025-02-01,10.1000/ret-notice-a,0,2023-01-01,10.1000/ret-alpha,0,Retraction,"
    "+Data Fabrication,No,\n"
    "20002,Concern Study Beta,Bio,Uni,Journal B,Pub,US,Smith A,,Research Article,"
    "2025-03-01,10.1000/eoc-notice-b,0,2024-01-01,10.1000/eoc-beta,0,Expression of concern,"
    "+Data Issues,No,\n"
)


def _make_workspace(
    tmp_path: Path,
    name: str,
    *,
    pack_id: str = "literature-review",
    locale: str = "tr",
) -> Workspace:
    return Workspace.init_workspace(
        tmp_path / name,
        pack_id=pack_id,
        locale=locale,  # type: ignore[arg-type]
        title="Sistematik Alanyazın Değerlendirme Testi",
    )


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _crossref_payload(
    *,
    doi: str,
    title: str,
    year: int = 2025,
    family: str = "Yılmaz",
    given: str = "Ayşe",
    original_title: list[str] | None = None,
    subtitle: list[str] | None = None,
    relation: dict[str, Any] | None = None,
    work_type: str = "journal-article",
    language: str | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "DOI": doi,
        "type": work_type,
        "title": [title],
        "author": [{"family": family, "given": given}],
        "published-print": {"date-parts": [[year]]},
        "container-title": ["Turkish Journal of Educational Research"],
        "abstract": "<jats:p>Empirical study abstract text.</jats:p>",
        "URL": f"https://doi.org/{doi}",
    }
    if original_title is not None:
        msg["original-title"] = original_title
    if subtitle is not None:
        msg["subtitle"] = subtitle
    if relation is not None:
        msg["relation"] = relation
    if language is not None:
        msg["language"] = language
    return {"status": "ok", "message": msg}


def _openalex_payload(
    *,
    oa_id: str = "https://openalex.org/W7222693601",
    doi: str | None = None,
    title: str = "The Effect of Large Language Models on Academic Writing Skills",
    year: int = 2025,
    author_name: str = "Ayşe Yılmaz",
    work_type: str = "article",
    language: str = "en",
    locations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ids_obj: dict[str, Any] = {"openalex": oa_id}
    if doi:
        ids_obj["doi"] = doi
    return {
        "id": oa_id,
        "doi": doi,
        "title": title,
        "display_name": title,
        "publication_year": year,
        "type": work_type,
        "language": language,
        "is_retracted": False,
        "authorships": [{"author": {"display_name": author_name}}],
        "primary_location": {
            "source": {"display_name": "Journal of Higher Education", "type": "journal"},
            "version": "publishedVersion",
        },
        "locations": locations
        if locations is not None
        else [
            {
                "source": {"display_name": "Journal of Higher Education", "type": "journal"},
                "version": "publishedVersion",
            }
        ],
        "abstract_inverted_index": {
            "Formative": [0],
            "feedback": [1],
            "improves": [2],
            "writing": [3],
        },
        "ids": ids_obj,
        "referenced_works": [],
        "cited_by_count": 5,
    }


# ---------------------------------------------------------------------------
# V22-001 (FRIC-01): Streaming download_to_file + Retraction Watch ETag/304
# ---------------------------------------------------------------------------


def test_v22_001_streaming_retraction_watch_etag_304_and_ssrf_size_guards(
    tmp_path: Path,
) -> None:
    ws = _make_workspace(tmp_path, "v22-001-ws")
    # Build a CSV >1024 B (tiny get_text cap) to prove sync streams via download_to_file
    big_rows = [SAMPLE_CSV.strip()]
    for i in range(40):
        big_rows.append(
            f"3{i:04d},Bulk Study {i},Bio,Uni,Journal {i},Pub,US,Author {i},,Research Article,"
            f"2025-04-01,10.1000/ret-bulk-{i},0,2023-01-01,10.1000/orig-bulk-{i},0,Retraction,"
            "+Duplication,No,"
        )
    large_csv = "\n".join(big_rows) + "\n"
    assert len(large_csv.encode("utf-8")) > 4096

    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(RETRACTION_WATCH_CSV_URL).mock(
            side_effect=[
                httpx.Response(200, text=large_csv, headers={"ETag": '"rw-etag-v1"'}),
                httpx.Response(304, headers={"ETag": '"rw-etag-v1"'}),
            ]
        )
        # Set tiny max_response_bytes=1024 (which would fail get_text) — sync MUST still succeed!
        with AcademicHttpClient(
            cache_dir=ws.cache_dir,
            max_response_bytes=1024,
            sleep_fn=lambda _: None,
        ) as client:
            sync1 = sync_retraction_watch(ws, http=client)
            assert sync1.record_count == 42
            assert sync1.doi_index_count == 42
            assert sync1.not_modified is False
            assert sync1.etag == '"rw-etag-v1"'
            assert sync1.cache_path.is_file()
            assert default_retraction_etag_path(ws).is_file()

            # Second sync sends If-None-Match and receives 304 Not Modified cleanly
            sync2 = sync_retraction_watch(ws, http=client)
            assert sync2.not_modified is True
            assert sync2.record_count == 42
            assert sync2.doi_index_count == 42
            assert route.call_count == 2
            assert route.calls[1].request.headers.get("If-None-Match") == '"rw-etag-v1"'

    # Verify max_bytes enforcement & temp file cleanup
    dest_small = tmp_path / "dl" / "capped.csv"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://example.org/huge.csv").mock(
            return_value=httpx.Response(200, content=b"x" * 2048)
        )
        with AcademicHttpClient(sleep_fn=lambda _: None) as client:
            with pytest.raises(ValueError, match="maximum allowed size"):
                client.download_to_file(
                    "https://example.org/huge.csv",
                    dest_small,
                    max_bytes=512,
                )
    assert not dest_small.exists()
    assert list(dest_small.parent.glob(".ri_dl_*")) == []

    # Verify redirect-safe SSRF validation blocks loopback redirects
    dest_ssrf = tmp_path / "dl" / "ssrf.csv"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://example.org/redirect-to-local").mock(
            return_value=httpx.Response(302, headers={"Location": "http://127.0.0.1/secret.csv"})
        )
        with AcademicHttpClient(sleep_fn=lambda _: None) as client:
            with pytest.raises(ValueError, match="SSRF protection"):
                client.download_to_file("https://example.org/redirect-to-local", dest_ssrf)
    assert not dest_ssrf.exists()


# ---------------------------------------------------------------------------
# V22-002 (FRIC-02): Bilingual TR<->EN Reconciliation & Zenodo Version/Concept
# ---------------------------------------------------------------------------


def test_v22_002_bilingual_tr_en_reconciliation_and_same_language_fail_closed(
    tmp_path: Path,
) -> None:
    doi = "10.35675/befdergi.1647707"
    tr_title = (
        "Yükseköğretimde Büyük Dil Modelleri Destekli Biçimlendirici Geri Bildirimin "
        "Akademik Yazma Becerilerine Etkisi"
    )
    en_title = (
        "The Effect of Large Language Model-Assisted Formative Feedback on "
        "Academic Writing Skills in Higher Education"
    )

    # Case A: TR title queried against EN Crossref + OpenAlex (no original-title) -> VERIFIED!
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{doi}").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_payload(doi=doi, title=en_title, year=2025, family="Yılmaz"),
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_payload(
                    doi=f"https://doi.org/{doi}",
                    title=en_title,
                    year=2025,
                    author_name="Ayşe Yılmaz",
                ),
            )
        )
        mock.get(f"https://doi.org/api/handles/{doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(cache_dir=tmp_path / "c1", use_cache=False) as client:
            recon = reconcile_source(
                client,
                doi=doi,
                title=tr_title,
                year=2025,
                author="Yılmaz",
            )
    assert recon.status == VerificationStatus.VERIFIED
    assert recon.issues == []
    assert any(w.code == "BILINGUAL_TITLE_VARIANT" for w in recon.warnings)

    # Case B: Crossref original-title matches Turkish title directly -> VERIFIED!
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{doi}").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_payload(
                    doi=doi,
                    title=en_title,
                    original_title=[tr_title],
                    year=2025,
                    family="Yılmaz",
                ),
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_payload(
                    doi=f"https://doi.org/{doi}",
                    title=en_title,
                    year=2025,
                    author_name="Ayşe Yılmaz",
                ),
            )
        )
        mock.get(f"https://doi.org/api/handles/{doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(cache_dir=tmp_path / "c2", use_cache=False) as client:
            recon_orig = reconcile_source(
                client,
                doi=doi,
                title=tr_title,
                year=2025,
                author="Yılmaz",
            )
    assert recon_orig.status == VerificationStatus.VERIFIED
    assert recon_orig.issues == []

    # Case C: Fail-closed — completely wrong SAME-LANGUAGE English title -> STILL CONFLICT!
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{doi}").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_payload(doi=doi, title=en_title, year=2025, family="Yılmaz"),
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_payload(
                    doi=f"https://doi.org/{doi}",
                    title=en_title,
                    year=2025,
                    author_name="Ayşe Yılmaz",
                ),
            )
        )
        mock.get(f"https://doi.org/api/handles/{doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(cache_dir=tmp_path / "c3", use_cache=False) as client:
            recon_bad = reconcile_source(
                client,
                doi=doi,
                title="Quantum Entanglement in Deep Space Propulsion Systems",
                year=2025,
                author="Yılmaz",
            )
    assert recon_bad.status == VerificationStatus.CONFLICT
    assert any("title mismatch" in issue for issue in recon_bad.issues)


def test_v22_002_zenodo_version_concept_doi_equivalence(tmp_path: Path) -> None:
    version_doi = "10.5281/zenodo.19520454"
    concept_doi = "10.5281/zenodo.19520453"

    # 1. Crossref relation.is-version-of links version <-> concept
    cr_rel = _crossref_payload(
        doi=version_doi,
        title="Open Dataset for Turkish Academic Writing",
        relation={"is-version-of": [{"id-type": "doi", "id": concept_doi}]},
    )
    assert _are_linked_zenodo_dois(version_doi, concept_doi, cr_rel, None) is True

    # 2. OpenAlex locations URL links record ID to concept DOI
    oa_loc = _openalex_payload(
        doi=f"https://doi.org/{concept_doi}",
        title="Open Dataset for Turkish Academic Writing",
        locations=[{"landing_page_url": "https://zenodo.org/records/19520454"}],
    )
    assert _are_linked_zenodo_dois(version_doi, concept_doi, None, oa_loc) is True

    # 3. Numeric proximity + matching authors/title -> True; mismatched authors/title -> False!
    cr_same = _crossref_payload(
        doi=version_doi,
        title="Open Dataset for Turkish Academic Writing",
        family="Demir",
        given="Can",
    )
    oa_same = _openalex_payload(
        doi=f"https://doi.org/{concept_doi}",
        title="Open Dataset for Turkish Academic Writing",
        author_name="Can Demir",
    )
    oa_unrelated = _openalex_payload(
        doi=f"https://doi.org/{concept_doi}",
        title="Marine Biology Coral Reef Survey in Australia",
        author_name="Olivia Walker",
    )
    assert _are_linked_zenodo_dois(version_doi, concept_doi, cr_same, oa_same) is True
    assert _are_linked_zenodo_dois(version_doi, concept_doi, cr_same, oa_unrelated) is False
    assert _are_linked_zenodo_dois(version_doi, concept_doi, None, None) is False
    assert _are_linked_zenodo_dois("10.1000/abc", "10.1000/abd", cr_same, oa_same) is False

    # 4. End-to-end reconcile_source when OpenAlex returns parent concept DOI for version DOI
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{version_doi}").mock(
            return_value=httpx.Response(404)
        )
        mock.get(f"https://api.openalex.org/works/doi:{version_doi}").mock(
            return_value=httpx.Response(200, json=oa_same)
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(200, json={"resultList": {"result": []}})
        )
        mock.get(f"https://doi.org/api/handles/{version_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(cache_dir=tmp_path / "z-cache", use_cache=False) as client:
            recon = reconcile_source(
                client,
                doi=version_doi,
                title="Open Dataset for Turkish Academic Writing",
                year=2025,
                author="Demir",
            )
    assert recon.status == VerificationStatus.PARTIAL
    assert recon.issues == []
    assert any(w.code == "ZENODO_VERSION_CONCEPT_DOI" for w in recon.warnings)


# ---------------------------------------------------------------------------
# V22-003 (FRIC-03): CG2 vs CG5 PRISMA Pre-Screening Deadlock Resolution
# ---------------------------------------------------------------------------


def _make_catalog_source(
    source_id: str,
    citekey: str,
    *,
    family: str = "Smith",
    year: int = 2025,
    tier: EvidenceTier = EvidenceTier.L2_ABSTRACT_ONLY,
    lifecycle: str = "verified",
    ver_status: VerificationStatus = VerificationStatus.VERIFIED,
    retraction_status: str = "clean",
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=f"Study Title {source_id}",
            author=[CslAuthor(family=family, given="A.")],
            issued=CslIssued(date_parts=[[year]]),
            abstract="Abstract text.",
        ),
        identifiers=SourceIdentifiers(doi=f"10.1000/{source_id}"),
        evidence_tier=tier,
        lifecycle_status=lifecycle,  # type: ignore[arg-type]
        verification=SourceVerification(
            status=ver_status,
            retraction_status=retraction_status,  # type: ignore[arg-type]
            vor_status="vor",
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(ingest_method="abstract_only"),
    )


def test_v22_003_cg2_prisma_pre_screening_exclusions_and_fail_closed_guards(
    tmp_path: Path,
) -> None:
    ws = _make_workspace(tmp_path, "v22-003-ws")
    good = _make_catalog_source("src-verified-01", "Good2025", family="Good")
    blocked_unv = _make_catalog_source(
        "src-pre-unver",
        "Unver2025",
        family="Ghost",
        tier=EvidenceTier.UNVERIFIED_BLOCKED,
        lifecycle="blocked_unverified",
        ver_status=VerificationStatus.NOT_FOUND,
    )
    blocked_ret = _make_catalog_source(
        "src-pre-retract",
        "Retract2025",
        family="Fraud",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        lifecycle="blocked_retracted",
        ver_status=VerificationStatus.RETRACTED_BLOCKED,
        retraction_status="retracted",
    )
    ws.save_catalog(SourceCatalog(sources=[good, blocked_unv, blocked_ret]))

    # 1. Without screening.jsonl -> strict fail-closed CG2 failure!
    rep_no_scr = evaluate_gates(ws, gates=[CapabilityGateId.CG2_SOURCES_VERIFIED])
    assert rep_no_scr["ok"] is False
    assert rep_no_scr["exit_code"] == ExitCode.GATE_BLOCKED

    # 2. With screening.jsonl (good included; blocked records unvoted, unevidenced, uncited)
    scr_record = ScreeningRecord(
        record_id="scrrec-ta-good-0001",
        record_type="vote",
        stage="title_abstract",
        source_id="src-verified-01",
        batch_id="scr-ta-abcdef012345",
        slot="a",
        actor_id="screener-a",
        actor_kind="human",
        decision="include",
    )
    write_jsonl(ws.sources_dir / "screening.jsonl", [scr_record])

    rep_ok = evaluate_gates(ws, gates=[CapabilityGateId.CG2_SOURCES_VERIFIED], strict=True)
    assert rep_ok["ok"] is True
    assert rep_ok["exit_code"] == ExitCode.OK
    cg2_details = rep_ok["gates"]["CG2_SOURCES_VERIFIED"]["details"]
    assert cg2_details["pre_screening_excluded"] == 2
    assert cg2_details["blocked_sources"] == 0
    warn_codes = [w["code"] for w in rep_ok["warnings"]]
    assert warn_codes.count("PRE_SCREENING_BLOCKED_EXCLUDED") == 2

    # PRISMA flow counts them cleanly as other_removed_before_screening!
    prisma_counts = compute_prisma_counts(ws)
    assert prisma_counts["other_methods"]["other_removed_before_screening"] == 2

    # 3. Fail-closed if blocked source is cited in outputs/**/*.md
    draft_md = ws.outputs_dir / "drafts" / "review.md"
    write_text_utf8(draft_md, "# Review\nCiting blocked study (Ghost, 2025).\n")
    rep_cited = evaluate_gates(ws, gates=[CapabilityGateId.CG2_SOURCES_VERIFIED])
    assert rep_cited["ok"] is False
    assert any(
        e["code"] == "UNVERIFIED_BLOCKED" and e.get("source_id") == "src-pre-unver"
        for e in rep_cited["errors"]
    )
    draft_md.unlink()

    # 4. Fail-closed if blocked source is referenced in knowledge/evidence.jsonl
    ev_unit = EvidenceUnit(
        evidence_id="ev-bad-001",
        source_id="src-pre-unver",
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        kind="quote",
        verbatim_quote="Some quote from blocked source.",
        structured_values={"full_text_read": False, "span_verified": False},
        anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
        anchor_verified=True,
    )
    write_jsonl(ws.evidence_path, [ev_unit])
    rep_ev = evaluate_gates(ws, gates=[CapabilityGateId.CG2_SOURCES_VERIFIED])
    assert rep_ev["ok"] is False
    assert any(
        e["code"] == "UNVERIFIED_BLOCKED" and e.get("source_id") == "src-pre-unver"
        for e in rep_ev["errors"]
    )
    ws.evidence_path.unlink()

    # 5. Fail-closed if blocked source has an "include" vote in screening.jsonl
    bad_vote = ScreeningRecord(
        record_id="scrrec-ta-bad-0002",
        record_type="vote",
        stage="title_abstract",
        source_id="src-pre-retract",
        batch_id="scr-ta-abcdef012345",
        slot="a",
        actor_id="screener-a",
        actor_kind="human",
        decision="include",
    )
    write_jsonl(ws.sources_dir / "screening.jsonl", [scr_record, bad_vote])
    rep_inc = evaluate_gates(ws, gates=[CapabilityGateId.CG2_SOURCES_VERIFIED])
    assert rep_inc["ok"] is False
    assert any(
        e["code"] == "RETRACTED_BLOCKED" and e.get("source_id") == "src-pre-retract"
        for e in rep_inc["errors"]
    )


# ---------------------------------------------------------------------------
# V22-013 (FRIC-08, FRIC-09): Round-Robin Interleaving, True Dedup & tr-discover
# ---------------------------------------------------------------------------


def test_v22_013_round_robin_interleaving_and_true_prisma_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Backward compatibility of SearchLogEntry without limit_truncated_count
    legacy_entry = SearchLogEntry.model_validate(
        {
            "search_id": "srch-20261222-abcd1234",
            "tool_name": "ri discover search",
            "raw_count": 5,
            "dedup_count": 4,
            "saved_count": 4,
            "saved": True,
        }
    )
    assert legacy_entry.limit_truncated_count == 0

    ws = _make_workspace(tmp_path, "v22-013-interleave")
    monkeypatch.setenv("OPENALEX_API_KEY", "test-oa-key-123456")

    # 4 providers x 5 hits = 20 raw hits; oa[0] and cr[0] share DOI (1 true duplicate!)
    shared_doi = "10.1000/shared-top-hit"
    oa_topics = [
        "Shared Top Hit Across Providers",
        "Rubric Alignment in Graduate Seminar Writing",
        "Automated Peer Assessment in Biology Labs",
        "Metacognitive Prompting During Essay Revision",
        "Scaffolding Scientific Argumentation Skills",
    ]
    cr_topics = [
        "Shared Top Hit Across Providers",
        "Longitudinal Tracking of Rhetorical Coherence",
        "Dialogic Feedback Cycles in Composition Courses",
        "Self-Efficacy Gains Among First-Year Writers",
        "Multimodal Drafting Workflows in Engineering",
    ]
    epmc_topics = [
        "Clinical Communication Feedback in Medical Schools",
        "Structured Reflection Logs for Nursing Students",
        "Biomedical Manuscript Editing Interventions",
        "Problem-Based Learning Narratives in Pharmacy",
        "Health Literacy Writing Rubrics for Trainees",
    ]
    arxiv_topics = [
        "Retrieval-Augmented Critiques for Technical Papers",
        "Token-Level Calibration of Essay Scoring Models",
        "Contrastive Revision Graphs for Scholarly Drafts",
        "Zero-Shot Citation Grounding in Academic Prose",
        "Prompt Sensitivity in Educational Grading Agents",
    ]
    oa_results = [
        _openalex_payload(
            oa_id=f"https://openalex.org/W900000000{i}",
            doi=f"https://doi.org/{shared_doi if i == 0 else f'10.1000/oa-only-{i}'}",
            title=oa_topics[i],
            year=2025,
            author_name=f"OA Author{i}",
        )
        for i in range(5)
    ]
    cr_items = [
        _crossref_payload(
            doi=shared_doi if i == 0 else f"10.1000/cr-only-{i}",
            title=cr_topics[i],
            year=2025,
            family=f"CRAuthor{i}",
        )["message"]
        for i in range(5)
    ]
    epmc_items = [
        {
            "id": f"8800{i}",
            "source": "MED",
            "doi": f"10.1000/epmc-only-{i}",
            "title": epmc_topics[i],
            "pubYear": "2025",
            "abstractText": "Abstract.",
            "authorList": {"author": [{"lastName": f"EPMCAuthor{i}", "firstName": "A"}]},
        }
        for i in range(5)
    ]
    arxiv_entries = "\n".join(
        f"""  <entry>
    <id>http://arxiv.org/abs/2501.0000{i}v1</id>
    <published>2025-01-0{i + 1}T12:00:00Z</published>
    <title>{arxiv_topics[i]}</title>
    <summary>ArXiv abstract {i}.</summary>
    <author><name>Arxiv Author{i}</name></author>
  </entry>"""
        for i in range(5)
    )
    arxiv_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom">\n'
        f"{arxiv_entries}\n</feed>\n"
    )

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.openalex.org/works").mock(
            return_value=httpx.Response(200, json={"results": oa_results})
        )
        mock.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(200, json={"message": {"items": cr_items}})
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(200, json={"resultList": {"result": epmc_items}})
        )
        mock.get("https://export.arxiv.org/api/query").mock(
            return_value=httpx.Response(200, text=arxiv_xml)
        )
        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            res = search_literature(
                ws,
                "formative feedback",
                providers=["openalex", "crossref", "europe_pmc", "arxiv"],
                limit=8,
                save=True,
                http=client,
            )

    assert len(res.candidates) == 8
    assert res.saved_count == 8
    # 19 unique across 20 fetched -> 8 kept, 11 truncated by --limit
    assert res.limit_truncated_count == 11

    # Every succeeding provider MUST be represented (no OpenAlex starvation!)
    providers_in_kept = {p for c in res.candidates for p in c.verification.sources_consulted}
    assert providers_in_kept == {"openalex", "crossref", "europe_pmc", "arxiv"}

    # SearchLogEntry tracks raw_count (20 fetched), dedup_count (8), limit_truncated_count (11)
    logs = load_search_log(ws)
    assert len(logs) == 1
    assert logs[0].raw_count == 20
    assert logs[0].dedup_count == 8
    assert logs[0].saved_count == 8
    assert logs[0].limit_truncated_count == 11

    # PRISMA accounts for 11 limit-truncated separately so duplicates_removed == 1 (NOT 12!)
    counts = compute_prisma_counts(ws)
    assert counts["database_register"]["records_identified"] == 20
    assert counts["database_register"]["other_removed_before_screening"] == 11
    assert counts["database_register"]["duplicates_removed"] == 1


def test_v22_013_tr_discover_save_logs_database_register_and_unverified_tier(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_workspace(tmp_path, "v22-013-tr")

    class _NoSleepClock:
        def __init__(self) -> None:
            self.now = 100.0

        def clock(self) -> float:
            return self.now

        def sleep(self, sec: float) -> None:
            self.now += sec

    fc = _NoSleepClock()
    monkeypatch.setattr(
        tr_dizin,
        "_DEFAULT_PACER",
        tr_dizin.TrDizinPacer(min_interval_sec=2.0, clock=fc.clock, sleep_fn=fc.sleep),
    )
    monkeypatch.setattr(
        tr_dizin,
        "_DEFAULT_BREAKER",
        tr_dizin.TrDizinCircuitBreaker(clock=fc.clock),
    )
    monkeypatch.setattr(dergipark_oai.time, "sleep", fc.sleep)
    monkeypatch.setattr(semantic_scholar.time, "sleep", fc.sleep)

    trd_payload = {
        "hits": {
            "total": {"value": 1},
            "hits": [
                {
                    "_id": "777001",
                    "_source": {
                        "id": 777001,
                        "publicationYear": 2025,
                        "doi": "10.35675/befdergi.777001",
                        "publicationType": "RESEARCH_ARTICLE",
                        "language": "TUR",
                        "authors": [{"inOrderName": "Ayşe Yılmaz"}],
                        "abstracts": [
                            {
                                "language": "TUR",
                                "title": "TR Dizin Deneme Makalesi",
                                "abstract": "Özet metni.",
                            }
                        ],
                    },
                }
            ],
        }
    }
    oai_xml = """<?xml version="1.0" encoding="UTF-8"?>
<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
  <ListRecords>
    <record>
      <header><identifier>oai:dergipark.org.tr:test/1</identifier></header>
      <metadata>
        <oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/"
                   xmlns:dc="http://purl.org/dc/elements/1.1/">
          <dc:title>DergiPark OAI Makalesi</dc:title>
          <dc:creator>Kaya, Ali</dc:creator>
          <dc:date>2025</dc:date>
          <dc:identifier>10.5555/dp.2025.001</dc:identifier>
          <dc:description>DergiPark özet metni.</dc:description>
        </oai_dc:dc>
      </metadata>
    </record>
  </ListRecords>
</OAI-PMH>"""

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(tr_dizin.TRDIZIN_API_URL).mock(return_value=httpx.Response(200, json=trd_payload))
        mock.get("https://dergipark.org.tr/api/public/oai/test").mock(
            return_value=httpx.Response(200, text=oai_xml, headers={"Content-Type": "text/xml"})
        )
        mock.get("https://acikerisim.itu.edu.tr/oai/request").mock(
            return_value=httpx.Response(200, text=oai_xml, headers={"Content-Type": "text/xml"})
        )
        mock.post(semantic_scholar.S2_PAPER_BATCH_URL).mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "paperId": "a" * 40,
                        "externalIds": {"DOI": "10.1000/s2-batch-test"},
                        "title": "S2 Batch Study",
                        "abstract": "S2 abstract.",
                        "year": 2025,
                        "authors": [{"name": "Jane Doe"}],
                    }
                ],
            )
        )

        # 1. trdizin --save
        c1, env1 = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "trdizin",
                "yapay zeka",
                "--save",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert c1 == int(ExitCode.OK)
        assert env1["data"]["records"][0]["evidence_tier"] == "UNVERIFIED_BLOCKED"
        assert env1["data"]["records"][0]["lifecycle_status"] == "candidate"

        # 2. trdizin-import --save
        csv_f = tmp_path / "trd.csv"
        write_text_utf8(
            csv_f,
            "ID;Başlık;Yazarlar;Yayın Yılı;DOI;Öz\n"
            "777002;CSV Kaydı;Demir, E.;2025;10.5555/csv.1;Özet\n",
        )
        c2, env2 = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "trdizin-import",
                "--input",
                str(csv_f),
                "--save",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert c2 == int(ExitCode.OK)
        assert env2["data"]["records"][0]["evidence_tier"] == "UNVERIFIED_BLOCKED"

        # 3. dergipark-oai --save
        c3, env3 = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "dergipark-oai",
                "--base-url",
                "https://dergipark.org.tr/api/public/oai/test",
                "--save",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert c3 == int(ExitCode.OK)
        assert env3["data"]["records"][0]["evidence_tier"] == "UNVERIFIED_BLOCKED"

        # 4. harman-oai --save
        c4, env4 = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "harman-oai",
                "--base-url",
                "https://acikerisim.itu.edu.tr/oai/request",
                "--save",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert c4 == int(ExitCode.OK)
        assert env4["data"]["records"][0]["evidence_tier"] == "UNVERIFIED_BLOCKED"

        # 5. s2-batch --save
        c5, _ = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "s2-batch",
                "--ids",
                "10.1000/s2-batch-test",
                "--save",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert c5 == int(ExitCode.OK)

        # 6. yok-import --save
        yok_f = tmp_path / "yok.json"
        write_json(
            yok_f,
            {
                "thesis_no": "889900",
                "title": "YÖK Tez Örneği",
                "author": "Yıldız, Can",
                "year": 2024,
                "university": "ODTÜ",
            },
        )
        c6, _ = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "yok-import",
                "--input",
                str(yok_f),
                "--save",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert c6 == int(ExitCode.OK)

    # All 6 commands appended SearchLogEntry(branch="database_register")!
    logs = load_search_log(ws)
    assert len(logs) == 6
    assert all(entry.branch == "database_register" and entry.saved is True for entry in logs)
    assert {entry.tool_name for entry in logs} == {
        "ri tr-discover trdizin",
        "ri tr-discover trdizin-import",
        "ri tr-discover dergipark-oai",
        "ri tr-discover harman-oai",
        "ri tr-discover s2-batch",
        "ri tr-discover yok-import",
    }

    # Verify PRISMA attributes TR Dizin under database_register (NOT manual_or_unlogged!)
    counts = compute_prisma_counts(ws)
    assert "tr_dizin" in counts["database_register"]["per_provider_identified"]
    assert "manual_or_unlogged" not in counts["other_methods"]["per_provider_identified"]


# ---------------------------------------------------------------------------
# V22-014 (FRIC-10): Zero-Key OpenAlex Work-ID Lookup, source_id & Parallel Verify
# ---------------------------------------------------------------------------


def test_v22_014_zero_key_openalex_work_id_lookup_and_warning_source_id_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    ws = _make_workspace(tmp_path, "v22-014-oa-ws")

    # DOI-less OpenAlex record in catalog + Preprint record (to check source_id binding on warnings)
    oa_only_src = SourceRecord(
        source_id="src-oa-only-01",
        citekey="Yilmaz2025OA",
        csl=CslItem(
            id="Yilmaz2025OA",
            type="article-journal",
            title="Zero-Key OpenAlex Work Without DOI",
            author=[CslAuthor(family="Yılmaz", given="Ayşe")],
            issued=CslIssued(date_parts=[[2025]]),
        ),
        identifiers=SourceIdentifiers(openalex_id="W7222693601"),
        evidence_tier=EvidenceTier.UNVERIFIED_BLOCKED,
        lifecycle_status="candidate",
    )
    preprint_src = SourceRecord(
        source_id="src-preprint-02",
        citekey="Pre2025Study",
        csl=CslItem(
            id="Pre2025Study",
            type="article",
            title="Preprint Study Without Published VoR",
            author=[CslAuthor(family="Doe", given="Jane")],
            issued=CslIssued(date_parts=[[2025]]),
            DOI="10.1101/2025.01.01.999999",
        ),
        identifiers=SourceIdentifiers(doi="10.1101/2025.01.01.999999"),
        evidence_tier=EvidenceTier.UNVERIFIED_BLOCKED,
        lifecycle_status="candidate",
    )
    ws.save_catalog(SourceCatalog(sources=[oa_only_src, preprint_src]))

    with respx.mock(assert_all_mocked=True) as mock:
        # DOI-less OpenAlex work-ID lookup ($0 unkeyed!)
        mock.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(200, json={"message": {"items": []}})
        )
        oa_work_route = mock.get("https://api.openalex.org/works/W7222693601").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_payload(
                    oa_id="https://openalex.org/W7222693601",
                    doi=None,
                    title="Zero-Key OpenAlex Work Without DOI",
                    year=2025,
                    author_name="Ayşe Yılmaz",
                ),
            )
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(200, json={"resultList": {"result": []}})
        )

        # Preprint without VoR
        pre_doi = "10.1101/2025.01.01.999999"
        mock.get(f"https://api.crossref.org/works/{pre_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_payload(
                    doi=pre_doi,
                    title="Preprint Study Without Published VoR",
                    year=2025,
                    family="Doe",
                    given="Jane",
                    work_type="posted-content",
                ),
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{pre_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_payload(
                    oa_id="https://openalex.org/W7222693602",
                    doi=f"https://doi.org/{pre_doi}",
                    title="Preprint Study Without Published VoR",
                    year=2025,
                    author_name="Jane Doe",
                    work_type="preprint",
                ),
            )
        )
        mock.get(f"https://doi.org/api/handles/{pre_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )

        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            res = verify_catalog(ws, http=client)

        assert res.ok is True
        assert res.exit_code == ExitCode.OK
        assert oa_work_route.call_count == 1
        assert "Authorization" not in oa_work_route.calls[0].request.headers
        assert res.telemetry["openalex"]["cost_usd_est"] == 0.0

        reloaded = ws.load_catalog()
        oa_saved = reloaded.get_by_id("src-oa-only-01")
        assert oa_saved is not None
        assert oa_saved.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
        assert oa_saved.verification.status == VerificationStatus.PARTIAL

        # Every forwarded warning MUST have explicit source_id bound (NEVER None!)
        preprint_warns = [w for w in res.warnings if w.code == "PREPRINT_NOT_PEER_REVIEWED"]
        assert len(preprint_warns) == 1
        assert preprint_warns[0].source_id == "src-preprint-02"
        assert all(w.source_id is not None for w in res.warnings)

        # Also check verify_source binds source_id on PREPRINT_NOT_PEER_REVIEWED
        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client2:
            single = verify_source(ws, doi=pre_doi, save_id="preprint-single", http=client2)
        single_pre_warns = [w for w in single.warnings if w.code == "PREPRINT_NOT_PEER_REVIEWED"]
        assert len(single_pre_warns) == 1
        assert single_pre_warns[0].source_id == "src-preprint-single"


def test_v22_014_bounded_parallel_verify_catalog_preserves_deterministic_order(
    tmp_path: Path,
) -> None:
    ws = _make_workspace(tmp_path, "v22-014-parallel")
    sources: list[SourceRecord] = []
    for idx in range(4):
        doi = f"10.1000/par-study-{idx}"
        sources.append(
            SourceRecord(
                source_id=f"src-par-{idx:02d}",
                citekey=f"Par{idx}2025",
                csl=CslItem(
                    id=f"Par{idx}2025",
                    type="article-journal",
                    title=f"Parallel Study Title Number {idx}",
                    author=[CslAuthor(family=f"Author{idx}", given="A.")],
                    issued=CslIssued(date_parts=[[2025]]),
                    DOI=doi,
                ),
                identifiers=SourceIdentifiers(doi=doi),
                evidence_tier=EvidenceTier.UNVERIFIED_BLOCKED,
                lifecycle_status="candidate",
            )
        )
    ws.save_catalog(SourceCatalog(sources=sources))

    seen_threads: set[int] = set()
    lock = threading.Lock()

    def _handler(request: httpx.Request) -> httpx.Response:
        with lock:
            seen_threads.add(threading.get_ident())
        url_str = str(request.url)
        # Reverse delay by index so later items finish before earlier items
        for idx in range(4):
            doi = f"10.1000/par-study-{idx}"
            if doi in url_str:
                time.sleep(0.03 * (3 - idx))
                if "api.crossref.org" in url_str:
                    return httpx.Response(
                        200,
                        json=_crossref_payload(
                            doi=doi,
                            title=f"Parallel Study Title Number {idx}",
                            year=2025,
                            family=f"Author{idx}",
                            work_type="posted-content",
                        ),
                    )
                if "api.openalex.org" in url_str:
                    return httpx.Response(
                        200,
                        json=_openalex_payload(
                            oa_id=f"https://openalex.org/W800000000{idx}",
                            doi=f"https://doi.org/{doi}",
                            title=f"Parallel Study Title Number {idx}",
                            year=2025,
                            author_name=f"A. Author{idx}",
                            work_type="preprint",
                        ),
                    )
                if "doi.org/api/handles" in url_str:
                    return httpx.Response(200, json={"responseCode": 1})
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    with httpx.Client(transport=transport) as raw_client:
        with AcademicHttpClient(
            cache_dir=ws.cache_dir,
            use_cache=False,
            client=raw_client,
            sleep_fn=lambda _: None,
        ) as http_client:
            res = verify_catalog(ws, http=http_client, max_workers=4)

    assert res.ok is True
    assert res.exit_code == ExitCode.OK
    assert len(seen_threads) >= 2  # Verified real concurrent worker execution

    # Exact deterministic ordering preserved in catalog and warnings
    reloaded = ws.load_catalog()
    assert [s.source_id for s in reloaded.sources] == [f"src-par-{i:02d}" for i in range(4)]
    warn_sids = [w.source_id for w in res.warnings if w.code == "PREPRINT_NOT_PEER_REVIEWED"]
    assert warn_sids == [f"src-par-{i:02d}" for i in range(4)]
