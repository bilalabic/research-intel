"""Offline respx unit, security, and CLI round-trip tests for discovery and Layer A verification.

ZERO live network calls: every HTTP test uses ``respx.mock(assert_all_mocked=True)``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json, write_text_utf8
from research_intel.core.provenance import load_events
from research_intel.core.workspace import Workspace
from research_intel.discovery import arxiv, openalex
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    cache_key_for_url,
    canonical_cache_url,
)
from research_intel.discovery.orchestrator import search_literature, snowball
from research_intel.schemas import (
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EvidenceTier,
    ExitCode,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    UserAttestation,
    VerificationStatus,
)
from research_intel.verify.reconcile import author_matches, doi_resolves
from research_intel.verify.retraction import (
    RETRACTION_WATCH_CSV_URL,
    sync_retraction_watch,
)
from research_intel.verify.service import classify_evidence_tier, verify_catalog, verify_source

SAMPLE_SHA256 = "b" * 64

ARXIV_ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2409.13740v1</id>
    <published>2024-09-20T12:00:00Z</published>
    <title>PaperQA2: Language Agents Achieve Superhuman Synthesis of Scientific Knowledge</title>
    <summary>We introduce PaperQA2 for grounded retrieval-augmented literature synthesis.</summary>
    <author><name>Michael Skarlinski</name></author>
    <author><name>Sam Cox</name></author>
    <arxiv:doi>10.1038/s41586-025-00001-x</arxiv:doi>
    <link href="http://arxiv.org/abs/2409.13740v1" rel="alternate" type="text/html"/>
    <link title="pdf" href="http://arxiv.org/pdf/2409.13740v1"
          rel="related" type="application/pdf"/>
  </entry>
</feed>
"""

SAMPLE_RETRACTION_CSV = (
    "Record ID,Title,Subject,Institution,Journal,Publisher,Country,Author,URLS,ArticleType,"
    "RetractionDate,RetractionDOI,RetractionPubMedID,OriginalPaperDate,OriginalPaperDOI,"
    "OriginalPaperPubMedID,RetractionNature,Reason,Paywalled,Notes\n"
    "10001,Fabricated Clinical Biomarker Study,Bio,Uni,Journal X,Pub,US,Doe J,,Research Article,"
    "2025-01-15,10.1000/ret-notice-1,0,2023-05-01,10.1000/retracted-paper-1,0,Retraction,"
    "+Falsification/Fabrication of Data;+Duplication of Image,No,\n"
    "10002,Uncertain Methodological Trial,Bio,Uni,Journal Y,Pub,US,Smith A,,Research Article,"
    "2025-03-01,10.1000/eoc-notice-2,0,2024-01-10,10.1000/eoc-paper-2,0,Expression of concern,"
    "+Concerns/Issues About Data,No,\n"
)


def _make_workspace(tmp_path: Path, name: str = "disc-ws") -> Workspace:
    return Workspace.init_workspace(
        tmp_path / name,
        pack_id="tubitak-2209a",
        locale="tr",
        title="Kanıt Tabanlı Literatür Tarama",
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


def _crossref_work_payload(
    *,
    doi: str = "10.1177/001316446002000104",
    title: str = "A Coefficient of Agreement for Nominal Scales",
    year: int = 1960,
    family: str = "Cohen",
    given: str = "Jacob",
    venue: str = "Educational and Psychological Measurement",
    abstract: str | None = "<jats:p>Defines chance-corrected nominal agreement kappa.</jats:p>",
    work_type: str = "journal-article",
    relation: dict[str, Any] | None = None,
    update_to: list[dict[str, Any]] | None = None,
    references: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "DOI": doi,
        "type": work_type,
        "title": [title],
        "author": [{"family": family, "given": given}],
        "published-print": {"date-parts": [[year]]},
        "container-title": [venue],
        "URL": f"https://doi.org/{doi}",
    }
    if abstract is not None:
        msg["abstract"] = abstract
    if relation is not None:
        msg["relation"] = relation
    if update_to is not None:
        msg["update-to"] = update_to
    if references is not None:
        msg["reference"] = references
    return {"status": "ok", "message": msg}


def _openalex_work_payload(
    *,
    oa_id: str = "https://openalex.org/W2100000001",
    doi: str = "https://doi.org/10.1177/001316446002000104",
    title: str = "A Coefficient of Agreement for Nominal Scales",
    year: int = 1960,
    author_name: str = "Jacob Cohen",
    venue: str = "Educational and Psychological Measurement",
    abstract_inverted_index: dict[str, list[int]] | None = None,
    is_retracted: bool = False,
    work_type: str = "article",
    referenced_works: list[str] | None = None,
) -> dict[str, Any]:
    inv = (
        abstract_inverted_index
        if abstract_inverted_index is not None
        else {"Nominal": [0], "agreement": [1], "kappa": [2]}
    )
    return {
        "id": oa_id,
        "doi": doi,
        "title": title,
        "publication_year": year,
        "type": work_type,
        "is_retracted": is_retracted,
        "authorships": [{"author": {"display_name": author_name}}],
        "primary_location": {
            "source": {"display_name": venue, "type": "journal"},
            "version": "publishedVersion",
        },
        "best_oa_location": {
            "pdf_url": "https://example.org/cohen1960.pdf",
            "license": "cc-by",
        },
        "locations": [
            {
                "source": {"display_name": venue, "type": "journal"},
                "version": "publishedVersion",
            }
        ],
        "abstract_inverted_index": inv,
        "ids": {"openalex": oa_id, "doi": doi},
        "referenced_works": referenced_works or [],
        "cited_by_count": 42000,
    }


# ---------------------------------------------------------------------------
# 1. OpenAlex Secret Hygiene, Cache-Key Invariance, Backoff & Telemetry
# ---------------------------------------------------------------------------


def test_openalex_bearer_header_zero_secret_leakage_and_cache_key_invariance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "secret-ws")
    secret_v1 = "oa-supersecret-key-alpha-987654321"
    secret_v2 = "oa-supersecret-key-beta-123456789"
    monkeypatch.setenv("OPENALEX_API_KEY", secret_v1)

    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get("https://api.openalex.org/works").mock(
            return_value=httpx.Response(
                200,
                json={"results": [_openalex_work_payload()]},
                headers={"X-RateLimit-Remaining": "997"},
            )
        )

        # Call 1 with secret_v1
        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client1:
            recs1, res1 = openalex.search_works(client1, "nominal agreement kappa", limit=5)
            assert res1.ok and not res1.from_cache
            assert len(recs1) == 1
            assert recs1[0].abstract == "Nominal agreement kappa"

            # Verify Bearer header sent, NEVER api_key in URL, per_page=100 & select present
            assert route.call_count == 1
            sent_req = route.calls[0].request
            assert sent_req.headers["Authorization"] == f"Bearer {secret_v1}"
            assert "api_key" not in str(sent_req.url)
            assert secret_v1 not in str(sent_req.url)
            assert sent_req.url.params["per_page"] == "100"
            assert "select" in sent_req.url.params

            # Verify telemetry tracking
            tel = client1.openalex_telemetry.to_dict()
            assert tel["requests_count"] == 1
            assert tel["cost_usd_est"] == pytest.approx(0.001)
            assert tel["x_ratelimit_remaining"] == 997
            assert tel["key_configured"] is True

        # Rotate key -> secret_v2; MUST hit the exact same disk cache entry (0 new HTTP calls!)
        monkeypatch.setenv("OPENALEX_API_KEY", secret_v2)
        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client2:
            recs2, res2 = openalex.search_works(client2, "nominal agreement kappa", limit=5)
            assert res2.ok and res2.from_cache
            assert len(recs2) == 1
            assert route.call_count == 1  # Still 1: pure cache hit across key rotation!
            assert client2.openalex_telemetry.cache_hits == 1
            assert client2.openalex_telemetry.requests_count == 0

    # Verify cache-key invariance helper directly
    u1 = "https://api.openalex.org/works?search=kappa&api_key=secret1&per_page=100"
    u2 = "https://api.openalex.org/works?per_page=100&search=kappa&api_key=secret2"
    assert canonical_cache_url(u1) == canonical_cache_url(u2)
    assert cache_key_for_url(u1) == cache_key_for_url(u2)

    # Verify ZERO secret leakage anywhere in .research/cache/ files
    cache_files = list(ws.cache_dir.glob("*.json"))
    assert len(cache_files) == 1
    cache_text = cache_files[0].read_text(encoding="utf-8")
    assert secret_v1 not in cache_text
    assert secret_v2 not in cache_text
    assert "Authorization" not in cache_text
    assert "Bearer" not in cache_text

    # Simulate an upstream error that echoes the secret -> verify ZERO secret leakage in stderr
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.openalex.org/works").mock(
            return_value=httpx.Response(
                401,
                text=f"Unauthorized for Bearer {secret_v2} (api_key={secret_v2})",
            )
        )
        with AcademicHttpClient(
            cache_dir=ws.cache_dir,
            use_cache=False,
            sleep_fn=lambda _: None,
        ) as client3:
            recs3, res3 = openalex.search_works(client3, "failing query", limit=5)
            assert recs3 == []
            assert res3.transient_error is True
            assert res3.error_message is not None
            assert secret_v2 not in res3.error_message
            assert "[REDACTED]" in res3.error_message

    stderr_out = capsys.readouterr().err
    assert secret_v1 not in stderr_out
    assert secret_v2 not in stderr_out
    assert "[REDACTED]" in stderr_out


def test_http_client_retry_after_and_exponential_backoff(tmp_path: Path) -> None:
    sleeps: list[float] = []
    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get("https://api.crossref.org/works/10.1000/retry-test").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "2"}),
                httpx.Response(503),
                httpx.Response(200, json=_crossref_work_payload(doi="10.1000/retry-test")),
            ]
        )
        with AcademicHttpClient(
            cache_dir=tmp_path / "cache",
            max_retries=3,
            backoff_base=0.5,
            jitter=False,
            sleep_fn=sleeps.append,
        ) as client:
            res = client.get_json("https://api.crossref.org/works/10.1000/retry-test")
            assert res.ok
            assert route.call_count == 3
            assert sleeps == [2.0, 1.0]  # Retry-After=2s, then backoff 0.5 * 2^1 = 1.0s

    # Default jitter=True honors Retry-After exactly and applies bounded decorrelated jitter on 503
    jittered_sleeps: list[float] = []
    with respx.mock(assert_all_mocked=True) as mock:
        route2 = mock.get("https://api.crossref.org/works/10.1000/retry-jitter").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "2"}),
                httpx.Response(503),
                httpx.Response(200, json=_crossref_work_payload(doi="10.1000/retry-jitter")),
            ]
        )
        with AcademicHttpClient(
            cache_dir=tmp_path / "cache-jitter",
            max_retries=3,
            backoff_base=0.5,
            sleep_fn=jittered_sleeps.append,
        ) as client2:
            res2 = client2.get_json("https://api.crossref.org/works/10.1000/retry-jitter")
            assert res2.ok
            assert route2.call_count == 3
            assert len(jittered_sleeps) == 2
            assert jittered_sleeps[0] == 2.0
            assert 0.5 <= jittered_sleeps[1] <= 1.5


# ---------------------------------------------------------------------------
# 2. Zero-Key Day-1 Discovery Fallback, JATS Flag, arXiv 3s Pacing & Deduplication
# ---------------------------------------------------------------------------


def test_zero_key_day1_discovery_deduplication_and_arxiv_pacing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_workspace(tmp_path, "day1-ws")
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    monkeypatch.setenv("CROSSREF_MAILTO", "researcher@university.edu.tr")

    with respx.mock(assert_all_mocked=True) as mock:
        cr_route = mock.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(
                200,
                json={
                    "message": {
                        "items": [
                            _crossref_work_payload(
                                doi="10.1177/001316446002000104",
                                title="A Coefficient of Agreement for Nominal Scales",
                                year=1960,
                            )["message"]
                        ]
                    }
                },
            )
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "resultList": {
                        "result": [
                            {
                                "id": "123456",
                                "source": "MED",
                                "pmid": "123456",
                                "pmcid": "PMC987654",
                                "doi": "10.1177/001316446002000104",
                                "title": "A Coefficient of Agreement for Nominal Scales.",
                                "pubYear": "1960",
                                "isOpenAccess": "Y",
                                "inEPMC": "Y",
                                "abstractText": "Chance-corrected nominal agreement.",
                                "authorList": {
                                    "author": [{"lastName": "Cohen", "firstName": "Jacob"}]
                                },
                            },
                            {
                                "id": "999111",
                                "source": "MED",
                                "pmid": "999111",
                                "pmcid": "PMC555111",
                                "doi": "10.1000/epmc-jats-only",
                                "title": "Biomedical Evidence Grounding via JATS XML",
                                "pubYear": "2025",
                                "isOpenAccess": "Y",
                                "abstractText": "Structured JATS XML extraction.",
                                "authorList": {
                                    "author": [{"lastName": "Yılmaz", "firstName": "Ayşe"}]
                                },
                            },
                        ]
                    }
                },
            )
        )
        mock.get("https://export.arxiv.org/api/query").mock(
            return_value=httpx.Response(200, text=ARXIV_ATOM_XML)
        )

        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            res = search_literature(
                ws, "nominal agreement synthesis", limit=10, save=True, http=client
            )

        assert res.providers_queried == ["crossref", "europe_pmc", "arxiv"]
        assert res.providers_succeeded == ["crossref", "europe_pmc", "arxiv"]
        assert any(w.code == "OPENALEX_KEYLESS_FALLBACK" for w in res.warnings)
        # Crossref Polite mailto sent in User-Agent, never leaked into provenance or cache!
        cr_ua = cr_route.calls[0].request.headers["User-Agent"]
        assert "mailto:researcher@university.edu.tr" in cr_ua

        # Deduplicated: Cohen 1960 merged across crossref + europe_pmc -> 3 unique candidates total
        assert len(res.candidates) == 3
        cohen = next(c for c in res.candidates if c.identifiers.doi == "10.1177/001316446002000104")
        assert cohen.identifiers.pmcid == "PMC987654"
        assert "jats_xml_available" in cohen.tags
        assert set(cohen.verification.sources_consulted) == {"crossref", "europe_pmc"}

        paperqa = next(c for c in res.candidates if c.identifiers.arxiv_id == "2409.13740v1")
        assert paperqa.vor_doi == "10.1038/s41586-025-00001-x"
        assert paperqa.verification.vor_status == "superseded_by_vor"
        assert paperqa.files.content_license is not None and "CC0" in paperqa.files.content_license

        # Saved cleanly to catalog and scrubbed provenance logged (zero email leak!)
        assert res.saved_count == 3
        assert len(ws.load_catalog().sources) == 3
        events = load_events(ws)
        assert len(events) == 1
        assert events[0].activity_type == "api_discovery"
        assert "researcher@university.edu.tr" not in (events[0].summary_note or "")

    # Verify arXiv 3-second pacing helper with simulated clock
    now = [100.0]
    paced_sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        paced_sleeps.append(sec)
        now[0] += sec

    pacer = arxiv.ArxivPacer(min_interval_seconds=3.0, clock=lambda: now[0], sleep_fn=fake_sleep)
    assert pacer.wait_if_needed() == 0.0
    now[0] += 0.5
    slept = pacer.wait_if_needed()
    assert slept == pytest.approx(2.5)
    assert paced_sleeps == [pytest.approx(2.5)]


def test_explicit_openalex_keyless_gracefully_degrades_to_zero_key_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_workspace(tmp_path, "degrade-ws")
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.openalex.org/works").mock(
            return_value=httpx.Response(403, json={"error": "Keyless search quota exceeded"})
        )
        mock.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(
                200, json={"message": {"items": [_crossref_work_payload()["message"]]}}
            )
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(200, json={"resultList": {"result": []}})
        )
        mock.get("https://export.arxiv.org/api/query").mock(
            return_value=httpx.Response(200, text="<feed xmlns='http://www.w3.org/2005/Atom'/>")
        )

        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            res = search_literature(ws, "kappa", providers=["openalex"], http=client)

    assert len(res.candidates) == 1
    assert "crossref" in res.providers_succeeded
    assert any(w.code == "OPENALEX_KEYLESS_DEGRADED" for w in res.warnings)


# ---------------------------------------------------------------------------
# 3. 404 vs TimeoutError (TRANSIENT_ERROR, NEVER false CONFLICT) & Author Match
# ---------------------------------------------------------------------------


def test_doi_404_vs_timeout_transient_error_never_false_conflict(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, "timeout-ws")

    # Turkish-folded exact token author matching (no 'And' -> 'Andrew' false positive!)
    assert author_matches("Yılmaz", ["Ayşe Yilmaz"]) is True
    assert author_matches("And", ["Andrew Smith"]) is False
    assert author_matches("van der Waals", ["Johannes van der Waals"]) is True

    # Case A: True 404 from doi.org (fabricated DOI) -> UNVERIFIED_BLOCKED, exit 4
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works/10.9999/fabricated-doi").mock(
            return_value=httpx.Response(404)
        )
        mock.get("https://api.openalex.org/works/doi:10.9999/fabricated-doi").mock(
            return_value=httpx.Response(404)
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(200, json={"resultList": {"result": []}})
        )
        mock.get("https://doi.org/api/handles/10.9999/fabricated-doi").mock(
            return_value=httpx.Response(404)
        )
        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            resolved, _ = doi_resolves(client, "10.9999/fabricated-doi")
            assert resolved is False
            res = verify_source(ws, doi="10.9999/fabricated-doi", http=client)
            assert res.ok is False
            assert res.exit_code == ExitCode.GATE_BLOCKED
            assert res.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED
            assert res.record.verification.status == VerificationStatus.NOT_FOUND

    # Case B: TimeoutError on doi.org -> None -> TRANSIENT_ERROR exit 3, NEVER false CONFLICT!
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works/10.1177/001316446002000104").mock(
            return_value=httpx.Response(200, json=_crossref_work_payload())
        )
        mock.get("https://api.openalex.org/works/doi:10.1177/001316446002000104").mock(
            return_value=httpx.Response(200, json=_openalex_work_payload())
        )
        mock.get("https://doi.org/api/handles/10.1177/001316446002000104").mock(
            side_effect=httpx.ReadTimeout("doi.org timed out")
        )
        with AcademicHttpClient(
            cache_dir=ws.cache_dir,
            use_cache=False,
            max_retries=2,
            sleep_fn=lambda _: None,
        ) as client:
            resolved, handle_res = doi_resolves(client, "10.1177/001316446002000104")
            assert resolved is None
            assert handle_res.transient_error is True

            res = verify_source(ws, doi="10.1177/001316446002000104", http=client)
            assert res.ok is False
            assert res.exit_code == ExitCode.TRANSIENT_ERROR
            assert res.record.verification.status == VerificationStatus.TRANSIENT_ERROR
            assert res.record.verification.status != VerificationStatus.CONFLICT


# ---------------------------------------------------------------------------
# 4. Retraction Watch CSV Fail-Closed (Exit 4) + Override & Cross-Check
# ---------------------------------------------------------------------------


def test_retraction_watch_fail_closed_and_allow_retracted_override(
    tmp_path: Path,
) -> None:
    ws = _make_workspace(tmp_path, "ret-ws")

    # Sync Retraction Watch CSV from mocked Crossref GitLab endpoint
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(RETRACTION_WATCH_CSV_URL).mock(
            return_value=httpx.Response(200, text=SAMPLE_RETRACTION_CSV)
        )
        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            sync_res = sync_retraction_watch(ws, http=client)
            assert sync_res.record_count == 2
            assert sync_res.doi_index_count == 2
            assert "Center for Scientific Integrity" in sync_res.attribution
            assert (ws.cache_dir / "retraction_watch.csv").is_file()
            assert ws.load_state().last_retraction_sync_at is not None

    # Verify retracted DOI -> fail-closed RETRACTED_BLOCKED exit 4
    retracted_doi = "10.1000/retracted-paper-1"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{retracted_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_work_payload(
                    doi=retracted_doi,
                    title="Fabricated Clinical Biomarker Study",
                    year=2023,
                    family="Doe",
                ),
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{retracted_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_work_payload(
                    doi=f"https://doi.org/{retracted_doi}",
                    title="Fabricated Clinical Biomarker Study",
                    year=2023,
                    author_name="Jane Doe",
                    is_retracted=True,
                ),
            )
        )
        mock.get(f"https://doi.org/api/handles/{retracted_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )

        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            blocked = verify_source(ws, doi=retracted_doi, save_id="ret-study", http=client)
            assert blocked.ok is False
            assert blocked.exit_code == ExitCode.GATE_BLOCKED
            assert blocked.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
            assert blocked.record.retraction_status == "retracted"
            assert "retraction_watch_offline" in blocked.record.verification.sources_consulted
            assert "openalex" in blocked.record.verification.sources_consulted

            # Explicit meta-research override (--allow-retracted-as-subject) -> exit 0 with warning
            override = verify_source(
                ws,
                doi=retracted_doi,
                save_id="ret-study",
                allow_retracted_as_subject=True,
                http=client,
            )
            assert override.ok is True
            assert override.exit_code == ExitCode.OK
            assert override.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
            assert override.record.verification.allow_retracted_as_subject is True
            assert any(w.code == "RETRACTED_ALLOWED_AS_SUBJECT" for w in override.warnings)


def test_crossref_update_to_retraction_blocks_without_csv(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, "cr-ret-ws")
    doi = "10.1000/crossref-retracted"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{doi}").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_work_payload(
                    doi=doi,
                    title="Retracted Via Crossref Update-To",
                    year=2022,
                    update_to=[{"type": "retraction", "DOI": "10.1000/retraction-notice"}],
                ),
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{doi}").mock(return_value=httpx.Response(404))
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(200, json={"resultList": {"result": []}})
        )
        mock.get(f"https://doi.org/api/handles/{doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            res = verify_source(ws, doi=doi, http=client)
            assert res.ok is False
            assert res.exit_code == ExitCode.GATE_BLOCKED
            assert res.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
            assert res.record.retraction_status == "retracted"


# ---------------------------------------------------------------------------
# 5. Preprint -> VoR Detection & Tiered Evidence Levels (L1 / L2 / L3)
# ---------------------------------------------------------------------------


def test_preprint_to_vor_detection_and_tiered_evidence_levels(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, "tiers-ws")
    preprint_doi = "10.1101/2024.05.01.592001"
    vor_doi = "10.1038/s41592-025-02001-z"

    # Preprint with Crossref relation is-preprint-of -> vor_doi + PREPRINT_SUPERSEDED_BY_VOR warning
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{preprint_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_work_payload(
                    doi=preprint_doi,
                    title="Preprint Study Later Published in Nature Methods",
                    year=2024,
                    work_type="posted-content",
                    relation={"is-preprint-of": [{"id-type": "doi", "id": vor_doi}]},
                    abstract="<jats:p>Preprint abstract text.</jats:p>",
                ),
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{preprint_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_work_payload(
                    doi=f"https://doi.org/{preprint_doi}",
                    title="Preprint Study Later Published in Nature Methods",
                    year=2024,
                    work_type="preprint",
                ),
            )
        )
        mock.get(f"https://doi.org/api/handles/{preprint_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )

        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            res = verify_source(ws, doi=preprint_doi, save_id="preprint-01", http=client)

    assert res.ok is True
    assert res.exit_code == ExitCode.OK
    assert res.record.vor_doi == vor_doi
    assert res.record.verification.vor_status == "superseded_by_vor"
    assert res.record.verification.peer_reviewed is False
    assert any(w.code == "PREPRINT_SUPERSEDED_BY_VOR" for w in res.warnings)
    # Verified + abstract available (no local PDF) -> L2_ABSTRACT_ONLY with full_text_read=False
    assert res.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
    assert res.full_text_read is False
    assert res.span_verified is False

    # L1_FULLTEXT_SPAN when local PDF + SHA-256 present
    l1_rec = res.record.model_copy(deep=True)
    l1_rec.files = SourceFiles(
        local_pdf_path="sources/pdfs/paper.pdf",
        pdf_sha256=SAMPLE_SHA256,
        ingest_method="oa_api",
    )
    tier_l1, ft_l1, span_l1 = classify_evidence_tier(l1_rec)
    assert tier_l1 == EvidenceTier.L1_FULLTEXT_SPAN
    assert ft_l1 is True and span_l1 is True

    # L3_METADATA_CITED for verified paywalled source without abstract / user-attested book
    l3_rec = SourceRecord(
        source_id="src-book-2020",
        citekey="Karasar2020",
        csl=CslItem(
            id="Karasar2020",
            type="book",
            title="Bilimsel Araştırma Yöntemi",
            author=[CslAuthor(family="Karasar", given="Niyazi")],
            issued=CslIssued(date_parts=[[2020]]),
        ),
        user_attestation=UserAttestation(attested_by="lead", reason="printed_book"),
        verification=SourceVerification(status=VerificationStatus.MANUAL_HITL_VERIFIED),
    )
    tier_l3, ft_l3, span_l3 = classify_evidence_tier(l3_rec)
    assert tier_l3 == EvidenceTier.L3_METADATA_CITED
    assert ft_l3 is False and span_l3 is False


# ---------------------------------------------------------------------------
# 6. Snowballing (cited_by + references)
# ---------------------------------------------------------------------------


def test_snowball_both_directions_via_openalex_and_crossref(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, "snow-ws")
    seed = SourceRecord(
        source_id="src-cohen-1960",
        citekey="Cohen1960",
        csl=CslItem(
            id="Cohen1960",
            type="article-journal",
            title="A Coefficient of Agreement for Nominal Scales",
            author=[CslAuthor(family="Cohen", given="Jacob")],
            issued=CslIssued(date_parts=[[1960]]),
            DOI="10.1177/001316446002000104",
        ),
        identifiers=SourceIdentifiers(
            doi="10.1177/001316446002000104",
            openalex_id="W2100000001",
        ),
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="verified",
        verification=SourceVerification(status=VerificationStatus.VERIFIED),
    )
    cat = ws.load_catalog()
    cat.upsert(seed)
    ws.save_catalog(cat)

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.openalex.org/works/W2100000001").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_work_payload(
                    oa_id="https://openalex.org/W2100000001",
                    referenced_works=["https://openalex.org/W1000000002"],
                ),
            )
        )
        mock.get("https://api.openalex.org/works").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={
                    "results": [
                        _openalex_work_payload(
                            oa_id="https://openalex.org/W3000000003",
                            doi="https://doi.org/10.2307/2529310",
                            title="The Measurement of Observer Agreement for Categorical Data",
                            year=1977,
                            author_name="J. Richard Landis",
                        )
                    ]
                    if "cites:W2100000001" in req.url.params.get("filter", "")
                    else [
                        _openalex_work_payload(
                            oa_id="https://openalex.org/W1000000002",
                            doi="https://doi.org/10.1086/266577",
                            title="Reliability of Content Analysis: Nominal Scale Coding",
                            year=1955,
                            author_name="William A. Scott",
                        )
                    ]
                },
            )
        )
        mock.get("https://api.crossref.org/works/10.1177/001316446002000104").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_work_payload(
                    references=[
                        {
                            "DOI": "10.1086/266577",
                            "article-title": (
                                "Reliability of Content Analysis: Nominal Scale Coding"
                            ),
                            "author": "Scott",
                            "year": "1955",
                        },
                        {
                            "DOI": "10.1000/extra-crossref-ref",
                            "article-title": "Foundations of Nominal Measurement",
                            "author": "Goodman",
                            "year": "1954",
                        },
                    ]
                ),
            )
        )

        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            res = snowball(ws, "src-cohen-1960", direction="both", limit=10, save=True, http=client)

    assert res.cited_by_count == 1
    assert res.references_count == 3  # 1 OpenAlex + 2 Crossref (1 duplicate DOI merged!)
    assert len(res.candidates) == 3  # Landis 1977 + Scott 1955 + Goodman 1954
    assert res.saved_count == 3
    assert len(ws.load_catalog().sources) == 4
    events = load_events(ws)
    assert events[-1].activity_type == "api_discovery"
    assert events[-1].was_derived_from == ["src-cohen-1960"]


# ---------------------------------------------------------------------------
# 7. CLI --json Round-Trips (discover search/snowball/import & verify source/catalog/retractions)
# ---------------------------------------------------------------------------


def test_cli_discover_and_verify_json_round_trips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "cli-ws")
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)

    # 1. ri discover search via PowerShell-safe UTF-8 --input JSON + --save
    query_file = tmp_path / "query.json"
    write_json(query_file, {"query": "Türkçe doğrulama", "providers": ["crossref"], "limit": 5})

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(
                200,
                json={"message": {"items": [_crossref_work_payload()["message"]]}},
            )
        )
        code, search_env, _ = _run_cli_json(
            capsys,
            [
                "discover",
                "search",
                "--workspace",
                str(ws.root),
                "--input",
                str(query_file),
                "--save",
                "--json",
            ],
        )
    assert code == int(ExitCode.OK)
    assert search_env["ok"] is True
    assert search_env["data"]["count"] == 1
    assert search_env["data"]["saved_count"] == 1

    # 2. ri discover import (BibTeX YÖK thesis + RIS book -> L3_METADATA_CITED)
    bib_file = tmp_path / "yok_thesis.bib"
    write_text_utf8(
        bib_file,
        "@phdthesis{Yilmaz2024Tez,\n"
        "  author = {Yılmaz, Mehmet},\n"
        "  title = {Yapay Zekâ Destekli Bilimsel Metin Analizi},\n"
        "  school = {İstanbul Teknik Üniversitesi},\n"
        "  year = {2024},\n"
        "  yok_thesis_no = {845123}\n"
        "}\n",
    )
    code, imp_env, _ = _run_cli_json(
        capsys,
        [
            "discover",
            "import",
            "--workspace",
            str(ws.root),
            "--input",
            str(bib_file),
            "--attested-by",
            "lead",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert imp_env["ok"] is True
    assert imp_env["data"]["format"] == "bibtex"
    assert imp_env["data"]["evidence_tier"] == "L3_METADATA_CITED"
    assert imp_env["data"]["span_verified"] is False
    thesis_rec = imp_env["data"]["sources"][0]
    assert thesis_rec["identifiers"]["yok_thesis_no"] == "845123"
    assert thesis_rec["user_attestation"]["reason"] == "yok_thesis_awaiting_pdf"

    ris_file = tmp_path / "book.ris"
    write_text_utf8(
        ris_file,
        "TY  - BOOK\n"
        "TI  - Research Design Qualitative Quantitative and Mixed Methods\n"
        "AU  - Creswell, John W.\n"
        "PY  - 2018\n"
        "PB  - SAGE Publications\n"
        "SN  - 9781506386706\n"
        "ER  - \n",
    )
    code, ris_env, _ = _run_cli_json(
        capsys,
        ["discover", "import", "--workspace", str(ws.root), "--input", str(ris_file), "--json"],
    )
    assert code == int(ExitCode.OK)
    assert ris_env["data"]["format"] == "ris"
    assert ris_env["data"]["sources"][0]["user_attestation"]["reason"] == "printed_book"

    # 3. ri verify retractions --csv local.csv --json
    local_csv = tmp_path / "rw_local.csv"
    write_text_utf8(local_csv, SAMPLE_RETRACTION_CSV)
    code, ret_env, _ = _run_cli_json(
        capsys,
        [
            "verify",
            "retractions",
            "--workspace",
            str(ws.root),
            "--csv",
            str(local_csv),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert ret_env["data"]["record_count"] == 2
    assert "Retraction Watch" in ret_env["data"]["attribution"]

    # 4. ri verify source --doi <valid> --save cohen-1960 --json
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works/10.1177/001316446002000104").mock(
            return_value=httpx.Response(200, json=_crossref_work_payload())
        )
        mock.get("https://api.openalex.org/works/doi:10.1177/001316446002000104").mock(
            return_value=httpx.Response(200, json=_openalex_work_payload())
        )
        mock.get("https://doi.org/api/handles/10.1177/001316446002000104").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        code, ver_env, _ = _run_cli_json(
            capsys,
            [
                "verify",
                "source",
                "--workspace",
                str(ws.root),
                "--doi",
                "10.1177/001316446002000104",
                "--save",
                "cohen-1960",
                "--json",
            ],
        )
    assert code == int(ExitCode.OK)
    assert ver_env["ok"] is True
    assert ver_env["data"]["evidence_tier"] == "L2_ABSTRACT_ONLY"
    assert ver_env["data"]["full_text_read"] is False
    assert ver_env["data"]["saved"] is True

    # 5. ri verify catalog --strict --json (all sources verified L2/L3 -> exit 0, CG2 passed)
    # Remove the initial unverified candidate duplicate if separate ID existed
    cat = ws.load_catalog()
    cat.sources = [s for s in cat.sources if s.evidence_tier != EvidenceTier.UNVERIFIED_BLOCKED]
    ws.save_catalog(cat)

    code, cat_ok_env, _ = _run_cli_json(
        capsys,
        ["verify", "catalog", "--workspace", str(ws.root), "--strict", "--offline", "--json"],
    )
    assert code == int(ExitCode.OK)
    assert cat_ok_env["ok"] is True
    assert cat_ok_env["data"]["cg2_status"] == "passed"

    # 6. Inject retracted source -> ri verify catalog --strict MUST fail closed (exit 4)
    cat = ws.load_catalog()
    cat.upsert(
        SourceRecord(
            source_id="src-bad-retracted",
            citekey="Doe2023Retracted",
            csl=CslItem(
                id="Doe2023Retracted",
                type="article-journal",
                title="Fabricated Clinical Biomarker Study",
                issued=CslIssued(date_parts=[[2023]]),
                DOI="10.1000/retracted-paper-1",
            ),
            identifiers=SourceIdentifiers(doi="10.1000/retracted-paper-1"),
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            lifecycle_status="verified",
            verification=SourceVerification(status=VerificationStatus.VERIFIED),
        )
    )
    ws.save_catalog(cat)

    code, cat_fail_env, _ = _run_cli_json(
        capsys,
        ["verify", "catalog", "--workspace", str(ws.root), "--strict", "--offline", "--json"],
    )
    assert code == int(ExitCode.GATE_BLOCKED)
    assert cat_fail_env["ok"] is False
    assert "src-bad-retracted" in cat_fail_env["data"]["retracted_source_ids"]
    assert cat_fail_env["data"]["cg2_status"] == "failed"

    # Verify every provenance event recorded in workspace is privacy-scrubbed and valid
    events = load_events(ws)
    assert len(events) >= 5
    assert all(ev.privacy_scrubbed is True for ev in events)


def test_verify_catalog_fails_closed_on_unverified_and_strict_superseded_vor(
    tmp_path: Path,
) -> None:
    ws = _make_workspace(tmp_path, "strict-ws")
    cat = ws.load_catalog()
    cat.upsert(
        SourceRecord(
            source_id="src-unverified-01",
            citekey="Fake2026Paper",
            csl=CslItem(id="Fake2026Paper", type="article", title="Hallucinated Paper"),
            evidence_tier=EvidenceTier.UNVERIFIED_BLOCKED,
            lifecycle_status="blocked_unverified",
            verification=SourceVerification(status=VerificationStatus.NOT_FOUND),
        )
    )
    ws.save_catalog(cat)

    res_unv = verify_catalog(ws, strict=False, offline=True)
    assert res_unv.ok is False
    assert res_unv.exit_code == ExitCode.GATE_BLOCKED
    assert "src-unverified-01" in res_unv.unverified_source_ids

    # Verified preprint superseded by VoR -> default warns (exit 0), strict blocks (exit 4)
    cat.sources = [
        SourceRecord(
            source_id="src-preprint-vor",
            citekey="Pre2024Work",
            csl=CslItem(
                id="Pre2024Work",
                type="article",
                title="Preprint With Published VoR",
                abstract="Summary.",
            ),
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            lifecycle_status="verified",
            verification=SourceVerification(
                status=VerificationStatus.VERIFIED,
                retraction_status="clean",
                vor_status="superseded_by_vor",
                superseded_by_doi="10.1038/s41592-025-02001-z",
                peer_reviewed=False,
            ),
        )
    ]
    ws.save_catalog(cat)

    res_warn = verify_catalog(ws, strict=False, offline=True)
    assert res_warn.ok is True
    assert res_warn.exit_code == ExitCode.OK
    assert any(w.code == "PREPRINT_SUPERSEDED_BY_VOR" for w in res_warn.warnings)

    res_strict = verify_catalog(ws, strict=True, offline=True)
    assert res_strict.ok is False
    assert res_strict.exit_code == ExitCode.GATE_BLOCKED
    assert "src-preprint-vor" in res_strict.strict_violation_source_ids


def test_cli_snowball_json_import_title_verify_and_has_preprint_vor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "extra-cli-ws")
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)

    # 1. Local JSON metadata import (paywalled article -> L3_METADATA_CITED)
    json_meta = tmp_path / "paywalled.json"
    write_json(
        json_meta,
        [
            {
                "title": "Paywalled Landmark Review on Research Synthesis",
                "authors": ["Elena Rossi", "Ahmet Demir"],
                "year": 2021,
                "doi": "10.1000/paywalled-review",
                "openalex_id": "W4400000001",
                "type": "article-journal",
                "venue": "Annual Review of Methodology",
            }
        ],
    )
    code, imp_env, _ = _run_cli_json(
        capsys,
        ["discover", "import", "--workspace", str(ws.root), "--input", str(json_meta), "--json"],
    )
    assert code == int(ExitCode.OK)
    assert imp_env["data"]["format"] == "json"
    assert imp_env["data"]["imported_count"] == 1
    seed_id = imp_env["data"]["sources"][0]["source_id"]

    # 2. ri discover snowball <source_id> --direction cited_by --json
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.openalex.org/works/W4400000001").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_work_payload(
                    oa_id="https://openalex.org/W4400000001",
                    doi="https://doi.org/10.1000/paywalled-review",
                ),
            )
        )
        mock.get("https://api.openalex.org/works").mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        _openalex_work_payload(
                            oa_id="https://openalex.org/W4400000099",
                            doi="https://doi.org/10.1000/citing-study",
                            title="Follow-up Empirical Validation",
                            year=2024,
                            author_name="Zeynep Kaya",
                        )
                    ]
                },
            )
        )
        code, snow_env, _ = _run_cli_json(
            capsys,
            [
                "discover",
                "snowball",
                seed_id,
                "--workspace",
                str(ws.root),
                "--direction",
                "cited_by",
                "--json",
            ],
        )
    assert code == int(ExitCode.OK)
    assert snow_env["data"]["cited_by_count"] == 1
    assert snow_env["data"]["count"] == 1

    # 3. Title-based verification with Turkish folding & Crossref has-preprint confirming VoR
    vor_doi = "10.1000/turkish-vor-study"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(
                200,
                json={
                    "message": {
                        "items": [
                            _crossref_work_payload(
                                doi=vor_doi,
                                title="İstanbul Üniversitesi Bilimsel Değerlendirme Çalışması",
                                year=2025,
                                family="Yılmaz",
                                given="Ayşe",
                                abstract=None,
                                relation={
                                    "has-preprint": [
                                        {"id-type": "doi", "id": "10.1101/2024.01.01.000001"}
                                    ]
                                },
                            )["message"]
                        ]
                    }
                },
            )
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "resultList": {
                        "result": [
                            {
                                "id": "777111",
                                "source": "MED",
                                "doi": vor_doi,
                                "title": "Istanbul Universitesi Bilimsel Degerlendirme Calismasi",
                                "pubYear": "2025",
                                "authorList": {
                                    "author": [{"lastName": "Yilmaz", "firstName": "Ayse"}]
                                },
                            }
                        ]
                    }
                },
            )
        )
        mock.get(f"https://doi.org/api/handles/{vor_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        code, ver_title_env, _ = _run_cli_json(
            capsys,
            [
                "verify",
                "source",
                "--workspace",
                str(ws.root),
                "--title",
                "Istanbul Universitesi Bilimsel Degerlendirme Calismasi",
                "--year",
                "2025",
                "--author",
                "Yılmaz",
                "--json",
            ],
        )
    assert code == int(ExitCode.OK)
    assert ver_title_env["data"]["verification_status"] == "verified"
    assert ver_title_env["data"]["vor_status"] == "vor"
    # No abstract and no local PDF -> L3_METADATA_CITED (span_verified=False)
    assert ver_title_env["data"]["evidence_tier"] == "L3_METADATA_CITED"
    assert ver_title_env["data"]["span_verified"] is False


# ---------------------------------------------------------------------------
# 8. V21-022 & CONTRACT-05 Hardening Regression Tests
# ---------------------------------------------------------------------------


def test_v21_022_catalog_default_status_retraction_fields_and_epmc_crossref_openalex(
    tmp_path: Path,
) -> None:
    from research_intel.discovery.crossref import parse_crossref_item
    from research_intel.discovery.europe_pmc import parse_europe_pmc_item

    # 1. SourceVerification default status is UNVERIFIED + optional retraction_doi/date/source
    default_ver = SourceVerification()
    assert default_ver.status == VerificationStatus.UNVERIFIED
    assert default_ver.retraction_doi is None
    assert default_ver.retraction_date is None
    assert default_ver.retraction_source is None

    # 2. Europe PMC hasFullTextXML='N' MUST NOT evaluate as truthy (AUD-020)
    epmc_no_xml = parse_europe_pmc_item(
        {
            "title": "Non-OA PMC Paper",
            "pmcid": "PMC999999",
            "hasFullTextXML": "N",
            "pubYear": "2024",
        }
    )
    assert epmc_no_xml is not None
    assert epmc_no_xml.jats_xml_available is False
    assert epmc_no_xml.jats_xml_url is None

    epmc_yes_xml = parse_europe_pmc_item(
        {
            "title": "OA PMC Paper",
            "pmcid": "PMC888888",
            "hasFullTextXML": "Y",
            "pubYear": "2024",
        }
    )
    assert epmc_yes_xml is not None
    assert epmc_yes_xml.jats_xml_available is True
    assert epmc_yes_xml.jats_xml_url == (
        "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC888888/fullTextXML"
    )

    # 3. Crossref strips <jats:title>Abstract</jats:title> heading (AUD-055)
    cr_item = parse_crossref_item(
        {
            "DOI": "10.1038/s41586-020-2649-2",
            "type": "journal-article",
            "title": ["Array programming with NumPy"],
            "abstract": (
                "<jats:title>Abstract</jats:title>"
                "<jats:p>Array programming provides...</jats:p>"
            ),
        }
    )
    assert cr_item is not None
    assert cr_item.abstract == "Array programming provides..."

    # 4. OpenAlex passes include_pulled=true across search, cited_by, works_by_ids & lookups
    with respx.mock(assert_all_mocked=True) as mock:
        r_search = mock.get("https://api.openalex.org/works").mock(
            return_value=httpx.Response(
                200, json={"results": [_openalex_work_payload(is_retracted=True)]}
            )
        )
        r_doi = mock.get("https://api.openalex.org/works/doi:10.1177/001316446002000104").mock(
            return_value=httpx.Response(200, json=_openalex_work_payload(is_retracted=True))
        )
        with AcademicHttpClient(
            cache_dir=tmp_path / "oa-cache", use_cache=False, sleep_fn=lambda _: None
        ) as client:
            recs_s, _ = openalex.search_works(client, "pulled test", limit=5)
            recs_c, _ = openalex.get_cited_by(client, "W2100000001", limit=5)
            recs_b, _ = openalex.get_works_by_ids(client, ["W2100000001"], limit=5)
            rec_d, _ = openalex.lookup_doi(client, "10.1177/001316446002000104")
        assert len(recs_s) == 1 and recs_s[0].retraction_status == "retracted"
        assert len(recs_c) == 1 and len(recs_b) == 1 and rec_d is not None
        assert r_search.call_count == 3
        for call in r_search.calls:
            assert call.request.url.params.get("include_pulled") == "true"
        assert r_doi.calls[0].request.url.params.get("include_pulled") == "true"


def test_v21_022_recheck_503_preserves_verified_and_persists_retraction_metadata(
    tmp_path: Path,
) -> None:
    ws = _make_workspace(tmp_path, "recheck-503-ws")
    cat = ws.load_catalog()
    good_doi = "10.1177/001316446002000104"
    cat.upsert(
        SourceRecord(
            source_id="src-good01",
            citekey="Cohen1960",
            csl=CslItem(
                id="Cohen1960",
                type="article-journal",
                title="A Coefficient of Agreement for Nominal Scales",
                author=[CslAuthor(family="Cohen", given="Jacob")],
                issued=CslIssued(date_parts=[[1960]]),
                DOI=good_doi,
                abstract="Defines kappa.",
            ),
            identifiers=SourceIdentifiers(doi=good_doi),
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            lifecycle_status="verified",
            verification=SourceVerification(
                status=VerificationStatus.VERIFIED,
                reconciliation_score=1.0,
                retraction_status="clean",
                vor_status="vor",
                sources_consulted=["crossref", "openalex"],
            ),
        )
    )
    ws.save_catalog(cat)

    # Recheck during HTTP 503 outage -> exit 3, but VERIFIED catalog tier & status stay INTACT!
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{good_doi}").mock(return_value=httpx.Response(503))
        mock.get(f"https://api.openalex.org/works/doi:{good_doi}").mock(
            return_value=httpx.Response(503)
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(503)
        )
        mock.get(f"https://doi.org/api/handles/{good_doi}").mock(return_value=httpx.Response(503))
        with AcademicHttpClient(
            cache_dir=ws.cache_dir, use_cache=False, max_retries=1, sleep_fn=lambda _: None
        ) as client:
            res = verify_catalog(ws, recheck=True, http=client)

    assert res.ok is False
    assert res.exit_code == ExitCode.TRANSIENT_ERROR
    assert "src-good01" in res.transient_error_source_ids
    assert res.blocked_source_ids == []
    assert any(w.code == "RECHECK_TRANSIENT_PRESERVED" for w in res.warnings)

    reloaded = ws.load_catalog().get_by_id("src-good01")
    assert reloaded is not None
    assert reloaded.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
    assert reloaded.verification.status == VerificationStatus.VERIFIED
    assert reloaded.lifecycle_status == "verified"

    # Retraction metadata (retraction_doi/date/source) persisted (BUG-V20-05)
    local_csv = tmp_path / "rw.csv"
    write_text_utf8(local_csv, SAMPLE_RETRACTION_CSV)
    sync_retraction_watch(ws, csv_path=local_csv)
    ret_doi = "10.1000/retracted-paper-1"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{ret_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_work_payload(
                    doi=ret_doi, title="Fabricated Clinical Biomarker Study", year=2023
                ),
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{ret_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_work_payload(
                    doi=f"https://doi.org/{ret_doi}",
                    title="Fabricated Clinical Biomarker Study",
                    year=2023,
                    is_retracted=True,
                ),
            )
        )
        mock.get(f"https://doi.org/api/handles/{ret_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            ret_res = verify_source(ws, doi=ret_doi, save_id="ret-meta", http=client)

    assert ret_res.record.verification.retraction_doi == "10.1000/ret-notice-1"
    assert ret_res.record.verification.retraction_date == "2025-01-15"
    assert ret_res.record.verification.retraction_source == "retraction_watch_offline"
    saved_ret = ws.load_catalog().get_by_id("src-ret-meta")
    assert saved_ret is not None
    assert saved_ret.verification.retraction_doi == "10.1000/ret-notice-1"
    assert saved_ret.verification.retraction_date == "2025-01-15"
    assert saved_ret.verification.retraction_source == "retraction_watch_offline"


def test_v21_022_reconcile_title_conflict_arxiv_fallback_and_cmd_verify_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from research_intel.verify.reconcile import reconcile_source

    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)

    # 1. Title-only reconciliation with distinct papers (DOI/year/author conflict) -> CONFLICT
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(
                200,
                json={
                    "message": {
                        "items": [
                            _crossref_work_payload(
                                doi="10.1000/paper-a",
                                title="Deep Learning Survey",
                                year=2018,
                                family="Smith",
                                given="Alice",
                            )["message"]
                        ]
                    }
                },
            )
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "resultList": {
                        "result": [
                            {
                                "id": "90001",
                                "source": "MED",
                                "doi": "10.1000/paper-b",
                                "title": "Deep Learning Survey",
                                "pubYear": "2024",
                                "authorList": {
                                    "author": [{"lastName": "Jones", "firstName": "Bob"}]
                                },
                            }
                        ]
                    }
                },
            )
        )
        mock.get("https://doi.org/api/handles/10.1000/paper-a").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        mock.get("https://doi.org/api/handles/10.1000/paper-b").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(
            cache_dir=tmp_path / "c1", use_cache=False, sleep_fn=lambda _: None
        ) as client:
            recon = reconcile_source(client, title="Deep Learning Survey", include_europe_pmc=True)

    assert recon.status == VerificationStatus.CONFLICT
    assert any("DOI conflict" in issue for issue in recon.issues)
    assert any("year conflict" in issue for issue in recon.issues)
    assert any("author conflict" in issue for issue in recon.issues)
    assert recon.reconciliation_score is not None and recon.reconciliation_score < 0.5

    # 2. Deterministic arXiv reconciliation verifies arXiv preprint even when Europe PMC 503s
    ws = _make_workspace(tmp_path, "arxiv-verify-ws")
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(200, json={"message": {"items": []}})
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(503)
        )
        mock.get("https://export.arxiv.org/api/query").mock(
            return_value=httpx.Response(200, text=ARXIV_ATOM_XML)
        )
        with AcademicHttpClient(
            cache_dir=ws.cache_dir, use_cache=False, max_retries=1, sleep_fn=lambda _: None
        ) as client:
            arx_res = verify_source(
                ws,
                title=(
                    "PaperQA2: Language Agents Achieve Superhuman Synthesis of "
                    "Scientific Knowledge"
                ),
                arxiv_id="2409.13740v1",
                save_id="paperqa2",
                http=client,
            )
    assert arx_res.ok is True
    assert arx_res.record.verification.status == VerificationStatus.PARTIAL
    assert "arxiv" in arx_res.record.verification.sources_consulted
    assert arx_res.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY

    # 3. CLI --save-id alias, --recheck, and retractions --url flags
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works/10.1177/001316446002000104").mock(
            return_value=httpx.Response(200, json=_crossref_work_payload())
        )
        mock.get("https://api.openalex.org/works/doi:10.1177/001316446002000104").mock(
            return_value=httpx.Response(200, json=_openalex_work_payload())
        )
        mock.get("https://doi.org/api/handles/10.1177/001316446002000104").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        code, env, _ = _run_cli_json(
            capsys,
            [
                "verify",
                "source",
                "--workspace",
                str(ws.root),
                "--doi",
                "10.1177/001316446002000104",
                "--save-id",
                "cohen-alias",
                "--json",
            ],
        )
    assert code == int(ExitCode.OK), env
    assert env["data"]["source_id"] == "src-cohen-alias"
    assert env["data"]["saved"] is True

    # Test retractions --url custom URL
    custom_url = "https://example.org/custom-retractions.csv"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(custom_url).mock(return_value=httpx.Response(200, text=SAMPLE_RETRACTION_CSV))
        code_r, env_r, _ = _run_cli_json(
            capsys,
            ["verify", "retractions", "--workspace", str(ws.root), "--url", custom_url, "--json"],
        )
    assert code_r == int(ExitCode.OK), env_r
    assert env_r["data"]["source_origin"] == custom_url


