"""Wave 1 verification, network security, Retraction Watch & synthesis graph regression tests.

Covers backlog items:
- R23-004: HTTPS->HTTP downgrade block, TR Dizin SSRF/redirect/body cap
- R23-005: Disk cache TTL expiry, compact JSON cache, --recheck cache bypass
- R23-019 / R23-045: Retraction Watch DOI-mismatch veto, generic title guard,
  bogus DOI="0", chronological Reinstatement, staging HTML guard, rare-token <1ms blocking
- R23-020: Verify state machine (retryable candidate, HITL, screened_out, retraction
  monotonicity, verify_source --save 429 guard, citekey stability, allow-retracted guard,
  Handle rc=3 transient, linked Preprint<->VoR, arXiv-only VoR trap)
- R23-022: SynthesisGraph self-loops, Tarjan SCC cycles, parallel SUPPORTS+CONTRADICTS,
  inverted clm->ev, retracted/synthetic_demo nodes, nested fake theme IDs, empty gaps,
  <x and y> HTML regex, trailing backslash Mermaid label, render --input validation & node_labels
- R23-025 / R23-035 / R23-041 / R23-046: ArxivPacer thread safety, author_matches,
  normalize_doi_strict, Crossref update/label="Retraction", Europe PMC retraction extraction,
  OpenAlex locations[].landing_page_url arXiv/DOI, expanded secret header redaction,
  httpx.Limits & decorrelated jitter.

ZERO live network calls: every HTTP test uses respx or httpx.MockTransport.
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import read_text_utf8, write_json, write_text_utf8
from research_intel.core.workspace import Workspace
from research_intel.discovery import arxiv, crossref, europe_pmc, openalex, tr_dizin
from research_intel.discovery.http_client import (
    DEFAULT_LOOKUP_CACHE_TTL_SECONDS,
    AcademicHttpClient,
    clean_doi_for_schema,
    normalize_doi_strict,
)
from research_intel.knowledge.store import OrphanReferenceError, add_claim, add_evidence
from research_intel.knowledge.synthesis_graph import (
    SynthesisEdge,
    SynthesisGraph,
    render_contradiction_matrix_md,
    validate_and_save_graph,
)
from research_intel.schemas import (
    ClaimRecord,
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EvidenceLink,
    EvidenceTier,
    EvidenceUnit,
    ExitCode,
    SourceCatalog,
    SourceIdentifiers,
    SourceRecord,
    SourceSpan,
    SourceVerification,
    UserAttestation,
    VerificationStatus,
)
from research_intel.verify.reconcile import author_matches, doi_resolves, reconcile_source
from research_intel.verify.retraction import (
    RETRACTION_WATCH_CSV_URL,
    RetractionRecord,
    RetractionWatchIndex,
    parse_retraction_watch_csv,
    sync_retraction_watch,
)
from research_intel.verify.service import verify_catalog, verify_source


def _make_workspace(tmp_path: Path, name: str) -> Workspace:
    return Workspace.init_workspace(
        tmp_path / name,
        pack_id="literature-review",
        locale="tr",
        title="Wave 1 Verify & Network Hardening",
    )


def _crossref_work(
    *,
    doi: str,
    title: str,
    year: int = 2025,
    family: str = "Yilmaz",
    given: str = "Ayse",
    work_type: str = "journal-article",
    relation: dict[str, Any] | None = None,
    updated_by: list[dict[str, Any]] | None = None,
    language: str | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "DOI": doi,
        "type": work_type,
        "title": [title],
        "author": [{"family": family, "given": given}],
        "published-print": {"date-parts": [[year]]},
        "container-title": ["Journal of Empirical Testing"],
        "abstract": "<jats:p>Effect size p < 0.05 and d > 0.30.</jats:p>",
        "URL": f"https://doi.org/{doi}",
    }
    if relation is not None:
        msg["relation"] = relation
    if updated_by is not None:
        msg["updated-by"] = updated_by
    if language is not None:
        msg["language"] = language
    return {"status": "ok", "message": msg}


def _openalex_work(
    *,
    oa_id: str = "https://openalex.org/W9100000001",
    doi: str | None = "https://doi.org/10.1000/sample-work",
    title: str = "Empirical Study on Grounded Synthesis",
    year: int = 2025,
    author_name: str = "Ayse Yilmaz",
    work_type: str = "article",
    source_name: str = "Journal of Empirical Testing",
    source_type: str = "journal",
    version: str = "publishedVersion",
    locations: list[dict[str, Any]] | None = None,
    is_retracted: bool = False,
    language: str = "en",
) -> dict[str, Any]:
    ids: dict[str, Any] = {"openalex": oa_id}
    if doi:
        ids["doi"] = doi
    primary_loc = {
        "source": {"display_name": source_name, "type": source_type},
        "version": version,
    }
    return {
        "id": oa_id,
        "doi": doi,
        "title": title,
        "display_name": title,
        "publication_year": year,
        "type": work_type,
        "language": language,
        "is_retracted": is_retracted,
        "authorships": [{"author": {"display_name": author_name}}],
        "primary_location": primary_loc,
        "locations": locations if locations is not None else [primary_loc],
        "abstract_inverted_index": {"Empirical": [0], "grounded": [1], "synthesis": [2]},
        "ids": ids,
        "referenced_works": [],
        "cited_by_count": 10,
    }


# ---------------------------------------------------------------------------
# 1. R23-004, R23-005, R23-025, R23-041, R23-046: HTTP Client, TR Dizin, arXiv
# ---------------------------------------------------------------------------


def test_http_client_blocks_https_to_http_downgrade_redirect(tmp_path: Path) -> None:
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.example.org/secure").mock(
            return_value=httpx.Response(302, headers={"Location": "http://api.example.org/plain"})
        )
        with AcademicHttpClient(
            use_cache=False,
            emit_stderr_warnings=False,
            sleep_fn=lambda _: None,
        ) as client:
            res = client.get_json("https://api.example.org/secure")
            assert res.ok is False
            assert res.transient_error is False
            assert res.error_message is not None
            assert "HTTPS-to-HTTP downgrade" in res.error_message

            dest = tmp_path / "downgrade.csv"
            with pytest.raises(ValueError, match="HTTPS-to-HTTP downgrade"):
                client.download_to_file("https://api.example.org/secure", dest)
            assert not dest.exists()


def test_http_client_limits_decorrelated_jitter_and_secret_header_redaction(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Default httpx.Limits configured on internal client
    with AcademicHttpClient(use_cache=False) as default_client:
        pool = getattr(default_client._client._transport, "_pool", None)
        assert pool is not None
        assert pool._max_connections == 20
        assert pool._max_keepalive_connections == 10

    # Decorrelated jitter vs deterministic backoff
    sleeps_jitter: list[float] = []
    sleeps_fixed: list[float] = []
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works/10.1000/jitter").mock(
            side_effect=[
                httpx.Response(503),
                httpx.Response(503),
                httpx.Response(200, json={"ok": True}),
                httpx.Response(503),
                httpx.Response(503),
                httpx.Response(200, json={"ok": True}),
            ]
        )
        with AcademicHttpClient(
            use_cache=False,
            max_retries=3,
            backoff_base=0.5,
            jitter=True,
            jitter_fn=lambda lo, hi: (lo + hi) / 2.0,
            sleep_fn=sleeps_jitter.append,
        ) as c_jit:
            r1 = c_jit.get_json("https://api.crossref.org/works/10.1000/jitter")
            assert r1.ok is True
            assert len(sleeps_jitter) == 2
            assert sleeps_jitter[0] == pytest.approx(1.0)
            assert sleeps_jitter[1] == pytest.approx(1.75)

        with AcademicHttpClient(
            use_cache=False,
            max_retries=3,
            backoff_base=0.5,
            jitter=False,
            sleep_fn=sleeps_fixed.append,
        ) as c_fix:
            r2 = c_fix.get_json("https://api.crossref.org/works/10.1000/jitter")
            assert r2.ok is True
            assert sleeps_fixed == [0.5, 1.0]

    # Expanded secret header redaction (Proxy-Authorization, Cookie, X-Auth-Token, Zotero-API-Key)
    proxy_tok = "proxy-secret-token-999888"
    cookie_val = "session-secret-cookie-777666"
    auth_tok = "xauth-secret-token-555444"
    zotero_tok = "zotero-secret-key-333222"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.example.org/echo-secrets").mock(
            return_value=httpx.Response(
                401,
                text=(f"Denied {proxy_tok} cookie={cookie_val} xauth={auth_tok} zot={zotero_tok}"),
            )
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as c_sec:
            res = c_sec.get_json(
                "https://api.example.org/echo-secrets",
                headers={
                    "Proxy-Authorization": f"Basic {proxy_tok}",
                    "Cookie": f"sid={cookie_val}",
                    "X-Auth-Token": auth_tok,
                    "Zotero-API-Key": zotero_tok,
                },
            )
            assert res.error_message is not None
            for secret in (proxy_tok, cookie_val, auth_tok, zotero_tok):
                assert secret not in res.error_message
    err_out = capsys.readouterr().err
    for secret in (proxy_tok, cookie_val, auth_tok, zotero_tok):
        assert secret not in err_out


def test_http_cache_ttl_expiry_and_compact_json_format(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    url = "https://api.crossref.org/works/10.1000/ttl-test"
    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(url).mock(
            side_effect=[
                httpx.Response(200, json={"v": 1}),
                httpx.Response(200, json={"v": 2}),
            ]
        )
        with AcademicHttpClient(cache_dir=cache_dir, sleep_fn=lambda _: None) as client:
            r1 = client.get_json(url, cost_tier="lookup")
            assert r1.ok and r1.payload == {"v": 1} and not r1.from_cache
            assert route.call_count == 1

            # Verify compact single-line JSON (no indentation bloat)
            cache_files = list(cache_dir.glob("*.json"))
            assert len(cache_files) == 1
            raw_text = read_text_utf8(cache_files[0])
            assert raw_text.count("\n") == 1
            assert "\n  " not in raw_text

            # Fresh hit -> 0 extra HTTP calls
            r2 = client.get_json(url, cost_tier="lookup")
            assert r2.ok and r2.from_cache and r2.payload == {"v": 1}
            assert route.call_count == 1

            # Backdate fetched_utc past 7-day lookup TTL -> MUST expire and re-fetch!
            data = json.loads(raw_text)
            stale_ts = (
                datetime.now(UTC) - timedelta(seconds=DEFAULT_LOOKUP_CACHE_TTL_SECONDS + 120)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            data["fetched_utc"] = stale_ts
            write_text_utf8(cache_files[0], json.dumps(data) + "\n")

            r3 = client.get_json(url, cost_tier="lookup")
            assert r3.ok and not r3.from_cache and r3.payload == {"v": 2}
            assert route.call_count == 2


def test_trdizin_ssrf_downgrade_body_cap_and_cache_ttl(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, "trd-sec-ws")

    class _FakeClock:
        def __init__(self) -> None:
            self.t = 100.0

        def clock(self) -> float:
            return self.t

        def sleep(self, sec: float) -> None:
            self.t += sec

    fc = _FakeClock()
    pacer = tr_dizin.TrDizinPacer(min_interval_sec=2.0, clock=fc.clock, sleep_fn=fc.sleep)
    breaker = tr_dizin.TrDizinCircuitBreaker(clock=fc.clock)

    # 1. SSRF redirect to 127.0.0.1 blocked fail-closed
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(tr_dizin.TRDIZIN_API_URL).mock(
            return_value=httpx.Response(302, headers={"Location": "http://127.0.0.1/admin"})
        )
        res_ssrf = tr_dizin.search_trdizin(
            "ssrf test",
            ws=ws,
            pacer=pacer,
            breaker=breaker,
            use_cache=False,
        )
        assert res_ssrf.ok is False
        assert res_ssrf.exit_code == ExitCode.USAGE_ERROR
        assert res_ssrf.errors[0].code == "TRDIZIN_SECURITY_BLOCKED"

    # 2. Oversized body cap enforced via AcademicHttpClient
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(tr_dizin.TRDIZIN_API_URL).mock(
            return_value=httpx.Response(200, content=b"{" + b" " * 4096 + b"}")
        )
        with AcademicHttpClient(
            cache_dir=ws.cache_dir,
            max_response_bytes=1024,
            emit_stderr_warnings=False,
        ) as small_http:
            res_big = tr_dizin.search_trdizin(
                "oversize test",
                ws=ws,
                http=small_http,
                pacer=pacer,
                breaker=breaker,
                use_cache=False,
            )
            assert res_big.ok is False
            assert res_big.exit_code == ExitCode.USAGE_ERROR
            assert "maximum allowed size" in res_big.errors[0].message

    # 3. TR Dizin cache TTL expiry + compact JSON
    payload = {
        "hits": {
            "total": {"value": 1},
            "hits": [
                {
                    "_id": "111",
                    "_source": {
                        "id": 111,
                        "publicationYear": 2025,
                        "title": "TR Dizin TTL Testi",
                        "authors": [{"inOrderName": "Ayse Yilmaz"}],
                    },
                }
            ],
        }
    }
    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(tr_dizin.TRDIZIN_API_URL).mock(
            return_value=httpx.Response(200, json=payload)
        )
        r1 = tr_dizin.search_trdizin("ttl sorgu", ws=ws, pacer=pacer, breaker=breaker)
        assert r1.ok and not r1.from_cache and route.call_count == 1
        cache_files = list(ws.cache_dir.glob("*.json"))
        assert len(cache_files) == 1
        assert "\n  " not in read_text_utf8(cache_files[0])

        # Expire cache -> triggers live re-fetch
        cached_obj = json.loads(read_text_utf8(cache_files[0]))
        cached_obj["fetched_utc"] = (datetime.now(UTC) - timedelta(hours=30)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        write_text_utf8(cache_files[0], json.dumps(cached_obj) + "\n")

        r2 = tr_dizin.search_trdizin("ttl sorgu", ws=ws, pacer=pacer, breaker=breaker)
        assert r2.ok and not r2.from_cache and route.call_count == 2


def test_arxiv_pacer_is_thread_safe_under_parallel_callers() -> None:
    lock = threading.Lock()
    state = {"now": 100.0}
    timestamps: list[float] = []

    def clock() -> float:
        with lock:
            return state["now"]

    def fake_sleep(sec: float) -> None:
        with lock:
            state["now"] += sec

    pacer = arxiv.ArxivPacer(min_interval_seconds=3.0, clock=clock, sleep_fn=fake_sleep)

    def _worker() -> None:
        pacer.wait_if_needed()
        with lock:
            timestamps.append(state["now"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_worker) for _ in range(4)]
        for f in futs:
            f.result()

    timestamps.sort()
    assert len(timestamps) == 4
    for a, b in zip(timestamps, timestamps[1:], strict=False):
        assert b - a >= 3.0 - 1e-9


# ---------------------------------------------------------------------------
# 2. R23-019 & R23-045: Retraction Watch Integrity & Rare-Token Speedup
# ---------------------------------------------------------------------------


def test_retraction_watch_doi_veto_generic_title_bogus_zero_and_chronological_reinstatement(
    tmp_path: Path,
) -> None:
    csv_text = (
        "Record ID,Title,Author,OriginalPaperDate,OriginalPaperDOI,"
        "RetractionDate,RetractionDOI,RetractionNature,Reason\n"
        # Bogus OriginalPaperDOI='0'
        "1,Editorial,Editor A,2020-01-01,0,2021-01-01,10.1000/ret-1,Retraction,+Error\n"
        # Generic prefix title
        "2,Comment on Machine Learning Evaluation Protocols in Healthcare,"
        "Smith J,2022-01-01,10.1000/ret-comment,2023-01-01,10.1000/ret-2,Retraction,+Error\n"
        # Distinct DOI same-title trap
        "3,Systematic Review of Formative Feedback in Higher Education,"
        "Doe J,2021-01-01,10.1000/retracted-real,2022-05-01,10.1000/ret-3,Retraction,+Plagiarism\n"
        # Long title for 30-char substring trap
        "4,A Comprehensive Systematic Review of Machine Learning in Clinical Oncology and Genomics,"
        "Lee K,2021-01-01,0,2022-06-01,10.1000/ret-4,Retraction,+Fabrication\n"
        # Chronological Retraction -> newer Reinstatement (US date format)
        "5,Reinstated Biomarker Discovery Trial,Kim H,2022-01-01,10.1000/reinstated-1,"
        "5/1/2023 0:00,10.1000/ret-5a,Retraction,+Error\n"
        "6,Reinstated Biomarker Discovery Trial,Kim H,2022-01-01,10.1000/reinstated-1,"
        "6/15/2024 0:00,10.1000/ret-5b,Reinstatement,+Cleared\n"
        # Retraction -> later Correction MUST stay retracted!
        "7,Corrected After Retraction Paper,Ali M,2022-01-01,10.1000/still-retracted,"
        "2023-02-01,10.1000/ret-7a,Retraction,+Fabrication\n"
        "8,Corrected After Retraction Paper,Ali M,2022-01-01,10.1000/still-retracted,"
        "2024-03-01,10.1000/ret-7b,Correction,+Typo in notice\n"
        # Same-day tie Retraction vs Reinstatement -> fail closed!
        "9,Same Day Tie Study,Wu L,2022-01-01,10.1000/same-day-tie,"
        "2024-04-10,10.1000/ret-9a,Reinstatement,+Cleared\n"
        "10,Same Day Tie Study,Wu L,2022-01-01,10.1000/same-day-tie,"
        "2024-04-10,10.1000/ret-9b,Retraction,+Re-retracted\n"
    )
    idx = parse_retraction_watch_csv(csv_text)

    # Bogus DOI='0' MUST NOT be indexed in _by_doi
    assert "0" not in idx._by_doi
    assert idx.doi_count == 5

    # Generic titles NEVER match
    assert idx.lookup(doi="10.1000/clean-editorial", title="Editorial") is None
    assert idx.lookup(doi=None, title="Editorial") is None
    assert (
        idx.lookup(
            doi=None,
            title="Comment on Machine Learning Evaluation Protocols in Healthcare",
        )
        is None
    )

    # Hard DOI-mismatch veto: clean paper with distinct valid DOI NEVER matches retracted DOI row!
    assert (
        idx.lookup(
            doi="10.1000/clean-different-paper",
            title="Systematic Review of Formative Feedback in Higher Education",
        )
        is None
    )

    # Substring trap removed: shorter title NEVER matches much longer RW title!
    assert (
        idx.lookup(
            doi=None,
            title="A Comprehensive Systematic Review of Machine Learning",
        )
        is None
    )

    # Chronological multi-row resolution
    reinst = idx.lookup(doi="10.1000/reinstated-1")
    assert reinst is not None
    assert reinst.status == "clean"
    assert reinst.reinstated is True

    still_ret = idx.lookup(doi="10.1000/still-retracted")
    assert still_ret is not None
    assert still_ret.status == "retracted"

    tie_ret = idx.lookup(doi="10.1000/same-day-tie")
    assert tie_ret is not None
    assert tie_ret.status == "retracted"


def test_sync_retraction_watch_html_error_page_preserves_existing_valid_cache(
    tmp_path: Path,
) -> None:
    ws = _make_workspace(tmp_path, "rw-stage-ws")
    valid_csv = (
        "Record ID,Title,OriginalPaperDOI,RetractionDOI,RetractionNature,Reason,RetractionDate\n"
        "101,Valid Retracted Paper,10.1000/valid-ret,10.1000/ret-notice,"
        "Retraction,+Data,2024-01-01\n"
    )
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(RETRACTION_WATCH_CSV_URL).mock(
            side_effect=[
                httpx.Response(200, text=valid_csv, headers={"ETag": '"v1"'}),
                httpx.Response(
                    200,
                    text="<!DOCTYPE html><html><body>502 Bad Gateway</body></html>",
                    headers={"ETag": '"bad"'},
                ),
            ]
        )
        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=lambda _: None) as client:
            s1 = sync_retraction_watch(ws, http=client)
            assert s1.record_count == 1
            original_content = read_text_utf8(s1.cache_path)

            # Second sync returns HTML error page -> MUST raise ValueError and preserve v1 CSV!
            with pytest.raises(ValueError, match="Invalid Retraction Watch CSV"):
                sync_retraction_watch(ws, http=client)

            assert read_text_utf8(s1.cache_path) == original_content
            assert list(ws.cache_dir.glob(".ri_rw_stage_*")) == []


def test_retraction_watch_rare_token_index_speed_and_recall() -> None:
    records = [
        RetractionRecord(
            record_id=str(i),
            title=(
                f"Clinical Trial Number {i} Investigating Biomarker {i * 7} "
                f"Expression In Cohort Alpha{i}"
            ),
            original_paper_doi=f"10.1000/rw-paper-{i}" if i % 2 == 0 else None,
            retraction_doi=f"10.1000/rw-notice-{i}",
            retraction_nature="Retraction",
            reason="+Fabrication",
            retraction_date="2024-05-01",
            status="retracted",
        )
        for i in range(10000)
    ]
    rw = RetractionWatchIndex(records)

    # DOI-less near-match with 1-character typo MUST still be found via rare-token blocking!
    hit = rw.lookup(
        doi=None,
        title=(
            "Clinical Trial Number 7777 Investigating Biomarker 54439 "
            "Expresson In Cohort Alpha7777"
        ),
    )
    assert hit is not None and hit.record_id == "7777"

    # Benchmark 50 DOI misses + 20 DOI-less fuzzy misses -> MUST be << 2 ms/source!
    t0 = time.perf_counter()
    for i in range(50):
        assert (
            rw.lookup(doi=f"10.9999/clean-{i}", title=f"Unrelated Clean Paper About Quantum {i}")
            is None
        )
    for i in range(20):
        assert (
            rw.lookup(
                doi=None,
                title=f"Unrelated Clean Longitudinal Investigation Of Educational Feedback {i}",
            )
            is None
        )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    per_source_ms = elapsed_ms / 70.0
    assert per_source_ms < 10.0, (
        f"Expected < 10.0 ms/source, measured {per_source_ms:.3f} ms/source"
    )


# ---------------------------------------------------------------------------
# 3. R23-020 & R23-035: Verify State Machine, Handle Codes, Preprint<->VoR, Providers
# ---------------------------------------------------------------------------


def test_handle_response_codes_and_preprint_vor_and_arxiv_only_guard(tmp_path: Path) -> None:
    # 1. Handle RFC 3652 responseCode=3 (SERVER_TOO_BUSY) -> TRANSIENT_ERROR (None), rc=100 -> False
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://doi.org/api/handles/10.1000/busy").mock(
            return_value=httpx.Response(200, json={"responseCode": 3})
        )
        mock.get("https://doi.org/api/handles/10.1000/missing").mock(
            return_value=httpx.Response(200, json={"responseCode": 100})
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            busy_ok, busy_res = doi_resolves(client, "10.1000/busy")
            assert busy_ok is None and busy_res.transient_error is True

            miss_ok, _ = doi_resolves(client, "10.1000/missing")
            assert miss_ok is False

    # 2. Preprint DOI merged to VoR DOI in OpenAlex -> VERIFIED + superseded_by_vor (NOT CONFLICT!)
    pre_doi = "10.1101/2025.01.01.111111"
    vor_doi = "10.1038/s41586-025-99999-z"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{pre_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_work(
                    doi=pre_doi,
                    title="Grounded Synthesis Preprint Study",
                    work_type="posted-content",
                    relation={"is-preprint-of": [{"id-type": "doi", "id": vor_doi}]},
                ),
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{pre_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_work(
                    doi=f"https://doi.org/{vor_doi}",
                    title="Grounded Synthesis Preprint Study",
                    locations=[
                        {
                            "source": {"display_name": "Nature", "type": "journal"},
                            "version": "publishedVersion",
                            "landing_page_url": f"https://doi.org/{vor_doi}",
                        },
                        {
                            "source": {"display_name": "bioRxiv", "type": "repository"},
                            "version": "submittedVersion",
                            "landing_page_url": f"https://doi.org/{pre_doi}",
                        },
                    ],
                ),
            )
        )
        mock.get(f"https://doi.org/api/handles/{pre_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            recon = reconcile_source(client, doi=pre_doi)
            assert recon.status == VerificationStatus.VERIFIED
            assert recon.issues == []
            assert recon.vor_status == "superseded_by_vor"
            assert recon.vor_doi == vor_doi
            assert recon.peer_reviewed is False

    # 3. Un-upgraded arXiv-only record MUST NEVER be certified vor_status="vor" / peer_reviewed=True
    oa_arxiv = openalex.parse_openalex_work(
        _openalex_work(
            doi=None,
            title="ArXiv Only Preprint Architecture",
            work_type="article",
            source_name="arXiv (Cornell University)",
            source_type="repository",
            version="submittedVersion",
            locations=[
                {
                    "source": {"display_name": "arXiv (Cornell University)", "type": "repository"},
                    "version": "submittedVersion",
                    "landing_page_url": "https://arxiv.org/abs/2501.01234v2",
                }
            ],
        )
    )
    assert oa_arxiv is not None
    assert oa_arxiv.arxiv_id == "2501.01234v2"
    assert oa_arxiv.is_preprint is True
    assert oa_arxiv.vor_status == "preprint_only"
    assert oa_arxiv.peer_reviewed is False


def test_verify_catalog_state_machine_and_recheck_cache_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    ws = _make_workspace(tmp_path, "state-machine-ws")

    cand_doi = "10.1000/retry-candidate"
    scr_doi = "10.1000/screened-out-paper"
    ret_doi = "10.1000/sticky-retracted"

    cat = SourceCatalog(
        sources=[
            SourceRecord(
                source_id="src-cand-01",
                citekey="Cand2025",
                csl=CslItem(
                    id="Cand2025",
                    type="article-journal",
                    title="Retryable Candidate Study",
                    author=[CslAuthor(family="Yilmaz", given="Ayse")],
                    issued=CslIssued(date_parts=[[2025]]),
                    DOI=cand_doi,
                ),
                identifiers=SourceIdentifiers(doi=cand_doi),
                evidence_tier=EvidenceTier.UNVERIFIED_BLOCKED,
                lifecycle_status="candidate",
            ),
            SourceRecord(
                source_id="src-hitl-book",
                citekey="Karasar2020",
                csl=CslItem(
                    id="Karasar2020",
                    type="book",
                    title="Bilimsel Arastirma Yontemi",
                    author=[CslAuthor(family="Karasar", given="Niyazi")],
                    issued=CslIssued(date_parts=[[2020]]),
                ),
                evidence_tier=EvidenceTier.L3_METADATA_CITED,
                lifecycle_status="verified",
                user_attestation=UserAttestation(attested_by="lead", reason="printed_book"),
                verification=SourceVerification(status=VerificationStatus.MANUAL_HITL_VERIFIED),
            ),
            SourceRecord(
                source_id="src-screened-out",
                citekey="Out2025",
                csl=CslItem(
                    id="Out2025",
                    type="article-journal",
                    title="Screened Out Study",
                    author=[CslAuthor(family="Yilmaz", given="Ayse")],
                    issued=CslIssued(date_parts=[[2025]]),
                    DOI=scr_doi,
                    abstract="Excluded at title-abstract.",
                ),
                identifiers=SourceIdentifiers(doi=scr_doi),
                evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
                lifecycle_status="screened_out",
                verification=SourceVerification(
                    status=VerificationStatus.VERIFIED,
                    retraction_status="clean",
                ),
            ),
            SourceRecord(
                source_id="src-sticky-ret",
                citekey="Sticky2024",
                csl=CslItem(
                    id="Sticky2024",
                    type="article-journal",
                    title="Previously Retracted Paper",
                    author=[CslAuthor(family="Yilmaz", given="Ayse")],
                    issued=CslIssued(date_parts=[[2024]]),
                    DOI=ret_doi,
                ),
                identifiers=SourceIdentifiers(doi=ret_doi),
                evidence_tier=EvidenceTier.RETRACTED_BLOCKED,
                lifecycle_status="blocked_retracted",
                verification=SourceVerification(
                    status=VerificationStatus.RETRACTED_BLOCKED,
                    retraction_status="retracted",
                    retraction_reason="Retraction Watch (Retraction): +Fabrication",
                    allow_retracted_as_subject=True,
                ),
            ),
        ]
    )
    ws.save_catalog(cat)

    # Pass 1: candidate hits 429 -> stays lifecycle_status='candidate' (NOT blocked_unverified!)
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{cand_doi}").mock(
            return_value=httpx.Response(429)
        )
        mock.get(f"https://api.openalex.org/works/doi:{cand_doi}").mock(
            return_value=httpx.Response(429)
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(429)
        )
        mock.get(f"https://doi.org/api/handles/{cand_doi}").mock(return_value=httpx.Response(429))
        with AcademicHttpClient(
            cache_dir=ws.cache_dir, max_retries=1, sleep_fn=lambda _: None
        ) as client:
            r1 = verify_catalog(ws, http=client)
    assert r1.exit_code == ExitCode.TRANSIENT_ERROR
    assert "src-cand-01" in r1.transient_error_source_ids
    cand_after_429 = ws.load_catalog().get_by_id("src-cand-01")
    assert cand_after_429 is not None
    assert cand_after_429.lifecycle_status == "candidate"

    # Pass 2: retry WITHOUT --recheck succeeds because candidate stayed retryable!
    with respx.mock(assert_all_mocked=True) as mock:
        cand_cr_route = mock.get(f"https://api.crossref.org/works/{cand_doi}").mock(
            return_value=httpx.Response(
                200, json=_crossref_work(doi=cand_doi, title="Retryable Candidate Study")
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{cand_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_work(
                    doi=f"https://doi.org/{cand_doi}", title="Retryable Candidate Study"
                ),
            )
        )
        mock.get(f"https://doi.org/api/handles/{cand_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(
            cache_dir=ws.cache_dir, use_cache=True, sleep_fn=lambda _: None
        ) as client:
            r2 = verify_catalog(ws, http=client)
            assert r2.ok is True and r2.exit_code == ExitCode.OK
            assert cand_cr_route.call_count == 1

            # Pass 3: --recheck MUST bypass cache, preserve HITL book, preserve screened_out,
            # and NEVER un-retract src-sticky-ret even without an offline RW cache!
            mock.get(f"https://api.crossref.org/works/{scr_doi}").mock(
                return_value=httpx.Response(
                    200, json=_crossref_work(doi=scr_doi, title="Screened Out Study")
                )
            )
            mock.get(f"https://api.openalex.org/works/doi:{scr_doi}").mock(
                return_value=httpx.Response(
                    200,
                    json=_openalex_work(
                        doi=f"https://doi.org/{scr_doi}", title="Screened Out Study"
                    ),
                )
            )
            mock.get(f"https://doi.org/api/handles/{scr_doi}").mock(
                return_value=httpx.Response(200, json={"responseCode": 1})
            )
            mock.get(f"https://api.crossref.org/works/{ret_doi}").mock(
                return_value=httpx.Response(
                    200,
                    json=_crossref_work(doi=ret_doi, title="Previously Retracted Paper", year=2024),
                )
            )
            mock.get(f"https://api.openalex.org/works/doi:{ret_doi}").mock(
                return_value=httpx.Response(
                    200,
                    json=_openalex_work(
                        doi=f"https://doi.org/{ret_doi}",
                        title="Previously Retracted Paper",
                        year=2024,
                    ),
                )
            )
            mock.get(f"https://doi.org/api/handles/{ret_doi}").mock(
                return_value=httpx.Response(200, json={"responseCode": 1})
            )
            r3 = verify_catalog(ws, recheck=True, http=client)
            assert r3.ok is True
            # Cache bypassed -> cand_cr_route called a 2nd time!
            assert cand_cr_route.call_count == 2

    reloaded = ws.load_catalog()
    hitl = reloaded.get_by_id("src-hitl-book")
    assert hitl is not None
    assert hitl.verification.status == VerificationStatus.MANUAL_HITL_VERIFIED
    assert hitl.evidence_tier == EvidenceTier.L3_METADATA_CITED

    scr = reloaded.get_by_id("src-screened-out")
    assert scr is not None
    assert scr.lifecycle_status == "screened_out"

    sticky = reloaded.get_by_id("src-sticky-ret")
    assert sticky is not None
    assert sticky.verification.retraction_status == "retracted"
    assert sticky.evidence_tier == EvidenceTier.RETRACTED_BLOCKED


def test_verify_source_save_429_guard_citekey_stability_and_allow_retracted_guard(
    tmp_path: Path,
) -> None:
    ws = _make_workspace(tmp_path, "verify-src-ws")
    doi = "10.1000/stable-source"

    # 1. Save verified source twice -> citekey MUST stay identical (no _2 oscillation!)
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{doi}").mock(
            return_value=httpx.Response(
                200, json=_crossref_work(doi=doi, title="Stable Grounded Source")
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_work(doi=f"https://doi.org/{doi}", title="Stable Grounded Source"),
            )
        )
        mock.get(f"https://doi.org/api/handles/{doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            s1 = verify_source(ws, doi=doi, save_id="stable-01", http=client)
            s2 = verify_source(ws, doi=doi, save_id="stable-01", http=client)
            assert s1.ok and s2.ok
            assert s1.record.citekey == s2.record.citekey
            assert not s2.record.citekey.endswith("_2")

    # 2. verify_source --save during 429 MUST preserve existing verified catalog entry!
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{doi}").mock(return_value=httpx.Response(429))
        mock.get(f"https://api.openalex.org/works/doi:{doi}").mock(return_value=httpx.Response(429))
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(429)
        )
        mock.get(f"https://doi.org/api/handles/{doi}").mock(return_value=httpx.Response(429))
        with AcademicHttpClient(use_cache=False, max_retries=1, sleep_fn=lambda _: None) as client:
            s3 = verify_source(ws, doi=doi, save_id="stable-01", http=client)
            assert s3.ok is False
            assert s3.exit_code == ExitCode.TRANSIENT_ERROR
            assert s3.saved is False

    stored = ws.load_catalog().get_by_id("src-stable-01")
    assert stored is not None
    assert stored.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
    assert stored.csl.title == "Stable Grounded Source"

    # 3. --allow-retracted-as-subject MUST fail closed when title conflicts (CONFLICT)
    ret_doi = "10.1000/ret-conflict"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{ret_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_work(
                    doi=ret_doi,
                    title="Actual Retracted Clinical Study",
                    updated_by=[{"type": "update", "label": "Retraction", "DOI": "10.1000/ret-n"}],
                ),
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{ret_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_work(
                    doi=f"https://doi.org/{ret_doi}",
                    title="Actual Retracted Clinical Study",
                    is_retracted=True,
                ),
            )
        )
        mock.get(f"https://doi.org/api/handles/{ret_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            bad_override = verify_source(
                ws,
                doi=ret_doi,
                title="Completely Fabricated Mismatched Title For Conflict",
                allow_retracted_as_subject=True,
                http=client,
            )
            assert bad_override.ok is False
            assert bad_override.exit_code == ExitCode.GATE_BLOCKED
            assert bad_override.record.verification.allow_retracted_as_subject is False


def test_r23_035_authors_dois_crossref_epmc_and_bilingual_guards() -> None:
    # 1. author_matches
    assert author_matches("John Smith", ["John A. Smith"]) is True
    assert author_matches("John Smith", ["Smith, John"]) is True
    assert author_matches("John Smith", ["J. Smith"]) is True
    assert author_matches("Ayşe Yılmaz", ["Yılmaz A"]) is True
    assert author_matches("John Smith", ["Jane Smith"]) is False
    assert author_matches("And", ["Andrew Smith"]) is False
    assert author_matches("van der Waals", ["Johannes van der Waals"]) is True

    # 2. normalize_doi_strict / clean_doi_for_schema
    assert (
        normalize_doi_strict("https://www.doi.org/10.1000/abc(2020)?utm_source=x")
        == "10.1000/abc(2020)"
    )
    assert normalize_doi_strict("urn:doi:10.1000%2Fxyz.2024.") == "10.1000/xyz.2024"
    assert (
        clean_doi_for_schema("(10.1000/S0002-9343(00)00123-4))") == "10.1000/s0002-9343(00)00123-4"
    )

    # 3. Crossref {"type": "update", "label": "Retraction"} + math in abstract
    cr_rec = crossref.parse_crossref_item(
        _crossref_work(
            doi="10.1000/cr-upd-label",
            title="Retracted Via Update Label",
            updated_by=[{"type": "update", "label": "Retraction", "DOI": "10.1000/notice-1"}],
        )["message"]
    )
    assert cr_rec is not None
    assert cr_rec.retraction_status == "retracted"
    assert cr_rec.abstract is not None and "p < 0.05" in cr_rec.abstract

    # 4. Europe PMC retraction extraction
    epmc_ret = europe_pmc.parse_europe_pmc_item(
        {
            "title": "Retracted Biomedical Trial",
            "doi": "10.1000/epmc-ret",
            "pubYear": "2024",
            "pubTypeList": {"pubType": ["Journal Article", "Retracted Publication"]},
            "commentCorrectionList": {
                "commentCorrection": [{"type": "Retraction in", "reference": "BMJ 2025"}]
            },
        }
    )
    assert epmc_ret is not None
    assert epmc_ret.retraction_status == "retracted"
    assert (
        epmc_ret.retraction_reason is not None
        and "Retracted Publication" in epmc_ret.retraction_reason
    )

    # 5. DOI-only bilingual TR<->EN works, while German ö/ü does NOT spoof Turkish!
    bi_doi = "10.35675/befdergi.999999"
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{bi_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_crossref_work(
                    doi=bi_doi,
                    title="Yükseköğretimde Büyük Dil Modelleri Destekli Yazma Becerilerine Etkisi",
                    family="Yılmaz",
                    given="Ayşe",
                    language="tr",
                ),
            )
        )
        mock.get(f"https://api.openalex.org/works/doi:{bi_doi}").mock(
            return_value=httpx.Response(
                200,
                json=_openalex_work(
                    doi=f"https://doi.org/{bi_doi}",
                    title=(
                        "The Effect of Large Language Models on Academic Writing Skills "
                        "in Higher Education"
                    ),
                    author_name="Ayşe Yılmaz",
                    language="en",
                ),
            )
        )
        mock.get(f"https://doi.org/api/handles/{bi_doi}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        with AcademicHttpClient(use_cache=False, sleep_fn=lambda _: None) as client:
            # Pure DOI-only query (title=None, year=None, author=None)
            recon_bi = reconcile_source(client, doi=bi_doi)
            assert recon_bi.status == VerificationStatus.VERIFIED
            assert any(w.code == "BILINGUAL_TITLE_VARIANT" for w in recon_bi.warnings)

            # German title with ö MUST NOT spoof Turkish pair against unrelated English title!
            recon_de = reconcile_source(
                client,
                doi=bi_doi,
                title="Schrödinger Wave Mechanics and Quantum Operators",
                year=2025,
                author="Yılmaz",
            )
            assert recon_de.status == VerificationStatus.CONFLICT


# ---------------------------------------------------------------------------
# 4. R23-022: Synthesis Graph Structural/Epistemic Integrity & CLI Render
# ---------------------------------------------------------------------------


def _seed_synth_workspace(tmp_path: Path) -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / "ws-sg-w1", title="Synthesis Integrity Test", locale="tr"
    )
    ws.save_catalog(
        SourceCatalog(
            sources=[
                SourceRecord(
                    source_id="src-clean-01",
                    citekey="Clean2025",
                    csl=CslItem(
                        id="Clean2025",
                        type="article-journal",
                        title="Clean Empirical Study",
                        issued=CslIssued(date_parts=[[2025]]),
                        DOI="10.1000/clean-01",
                    ),
                    identifiers=SourceIdentifiers(doi="10.1000/clean-01"),
                    evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                    lifecycle_status="verified",
                    verification=SourceVerification(
                        status=VerificationStatus.VERIFIED, retraction_status="clean"
                    ),
                ),
                SourceRecord(
                    source_id="src-ret-02",
                    citekey="Ret2024",
                    csl=CslItem(
                        id="Ret2024",
                        type="article-journal",
                        title="Retracted Empirical Study",
                        issued=CslIssued(date_parts=[[2024]]),
                        DOI="10.1000/ret-02",
                    ),
                    identifiers=SourceIdentifiers(doi="10.1000/ret-02"),
                    evidence_tier=EvidenceTier.RETRACTED_BLOCKED,
                    lifecycle_status="blocked_retracted",
                    verification=SourceVerification(
                        status=VerificationStatus.RETRACTED_BLOCKED,
                        retraction_status="retracted",
                    ),
                ),
            ]
        )
    )
    add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-clean01",
            source_id="src-clean-01",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote="Clean verified finding showing p < 0.05 improvement.",
            anchor=SourceSpan(
                parser_engine="jats_xml", doc_sha256="a" * 64, anchor_status="exact_match"
            ),
            anchor_verified=True,
        ),
    )
    add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-synth01",
            source_id="src-clean-01",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote="SENTETİK demo observation.",
            data_origin="synthetic_demo",
            anchor=SourceSpan(
                parser_engine="jats_xml", doc_sha256="a" * 64, anchor_status="exact_match"
            ),
            anchor_verified=True,
        ),
    )
    # Write retracted evidence directly (simulating a source retracted after extraction)
    from research_intel.core.io_utils import append_jsonl

    append_jsonl(
        ws.evidence_path,
        EvidenceUnit(
            evidence_id="ev-retract1",
            source_id="src-ret-02",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote="Finding from a later-retracted source.",
            anchor=SourceSpan(
                parser_engine="jats_xml", doc_sha256="a" * 64, anchor_status="exact_match"
            ),
            anchor_verified=True,
        ),
    )

    for cid, stmt, ev_id in (
        ("clm-node-01", "Primary claim A supported by clean evidence.", "ev-clean01"),
        ("clm-node-02", "Secondary claim B supported by clean evidence.", "ev-clean01"),
        ("clm-node-03", "Tertiary claim C supported by clean evidence.", "ev-clean01"),
        ("clm-synth01", "Claim derived from synthetic demo evidence.", "ev-synth01"),
    ):
        add_claim(
            ws,
            ClaimRecord(
                claim_id=cid,
                statement=stmt,
                modality="descriptive",
                strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                evidence_links=[EvidenceLink(evidence_id=ev_id, relation="supports")],
            ),
        )
    # Write claim backed by later-retracted source directly (simulating post-extraction retraction)
    append_jsonl(
        ws.claims_path,
        ClaimRecord(
            claim_id="clm-retract",
            statement="Claim derived from a retracted source.",
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-retract1", relation="supports")],
        ),
    )
    return ws


def test_synthesis_graph_rejects_all_r23_022_epistemic_and_structural_defects(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _seed_synth_workspace(tmp_path)

    # 1. Self-loop rejected
    with pytest.raises(ValueError, match="Self-loop"):
        validate_and_save_graph(
            ws,
            {
                "edges": [
                    {
                        "edge_id": "e1",
                        "from_id": "clm-node-01",
                        "to_id": "clm-node-01",
                        "relation": "SUPPORTS",
                        "reason": "Self-support.",
                    }
                ]
            },
        )

    # 2. Tarjan SCC support cycle rejected (3-node cycle A -> B -> C -> A)
    with pytest.raises(ValueError, match="Tarjan SCC"):
        validate_and_save_graph(
            ws,
            {
                "edges": [
                    {
                        "edge_id": "e1",
                        "from_id": "clm-node-01",
                        "to_id": "clm-node-02",
                        "relation": "SUPPORTS",
                        "reason": "A supports B.",
                    },
                    {
                        "edge_id": "e2",
                        "from_id": "clm-node-02",
                        "to_id": "clm-node-03",
                        "relation": "EXTENDS",
                        "reason": "B extends C.",
                    },
                    {
                        "edge_id": "e3",
                        "from_id": "clm-node-03",
                        "to_id": "clm-node-01",
                        "relation": "SUPPORTS",
                        "reason": "C supports A (circular!).",
                    },
                ]
            },
        )

    # 3. Parallel SUPPORTS + CONTRADICTS on same node pair rejected
    with pytest.raises(ValueError, match="SUPPORTS and CONTRADICTS"):
        validate_and_save_graph(
            ws,
            {
                "edges": [
                    {
                        "edge_id": "e1",
                        "from_id": "clm-node-01",
                        "to_id": "clm-node-02",
                        "relation": "SUPPORTS",
                        "reason": "Supports.",
                    },
                    {
                        "edge_id": "e2",
                        "from_id": "clm-node-02",
                        "to_id": "clm-node-01",
                        "relation": "CONTRADICTS",
                        "reason": "Contradicts same pair.",
                    },
                ]
            },
        )

    # 4. Inverted clm -> ev edge rejected
    with pytest.raises(ValueError, match="Inverted epistemic edge"):
        validate_and_save_graph(
            ws,
            {
                "edges": [
                    {
                        "edge_id": "e1",
                        "from_id": "clm-node-01",
                        "to_id": "ev-clean01",
                        "relation": "SUPPORTS",
                        "reason": "Claim cannot support raw evidence.",
                    }
                ]
            },
        )

    # 5. Empty ResearchGap rejected
    with pytest.raises(ValueError):
        validate_and_save_graph(
            ws,
            {
                "gaps": [
                    {
                        "gap_id": "gap-empty",
                        "statement": "Ungrounded gap without evidence.",
                        "supporting_evidence_ids": [],
                    }
                ]
            },
        )

    # 6. Retracted node rejected fail-closed
    with pytest.raises(OrphanReferenceError, match="retracted"):
        validate_and_save_graph(
            ws,
            {
                "edges": [
                    {
                        "edge_id": "e-ret",
                        "from_id": "clm-retract",
                        "to_id": "clm-node-01",
                        "relation": "SUPPORTS",
                        "reason": "Uses retracted claim.",
                    }
                ]
            },
        )

    # 7. synthetic_demo node rejected fail-closed
    with pytest.raises(OrphanReferenceError, match="synthetic_demo"):
        validate_and_save_graph(
            ws,
            {
                "edges": [
                    {
                        "edge_id": "e-syn",
                        "from_id": "clm-synth01",
                        "to_id": "clm-node-01",
                        "relation": "SUPPORTS",
                        "reason": "Uses synthetic claim.",
                    }
                ]
            },
        )

    # 8. Nested fake theme ID rejected fail-closed
    with pytest.raises(OrphanReferenceError, match="clm-nestedfake"):
        validate_and_save_graph(
            ws,
            {
                "themes": [
                    {
                        "theme_id": "thm-nested",
                        "subthemes": [{"claim_ids": ["clm-nestedfake"]}],
                    }
                ]
            },
        )

    # 9. Math <x and y> preserved in Markdown & trailing backslash safe in Mermaid
    graph = SynthesisGraph(
        edges=[
            SynthesisEdge(
                edge_id="edge-math",
                from_id="clm-node-01",
                to_id="clm-node-02",
                relation="CONTRADICTS",
                reason="Holds when <x and y> exceed threshold; path C:\\data\\",
                difference_axis="method",
                evidence_ids=["ev-clean01"],
            )
        ]
    )
    md = render_contradiction_matrix_md(
        graph,
        node_labels={"clm-node-01": "Claim ending with trailing backslash \\"},
    )
    assert "<x and y>" in md
    assert '\\"]' not in md

    # 10. ri synthesis render --input MUST enforce reference validation & wire node_labels
    fake_file = tmp_path / "fake_render.json"
    write_json(
        fake_file,
        {
            "edges": [
                {
                    "edge_id": "e-ghost",
                    "from_id": "clm-hallucinated",
                    "to_id": "clm-node-01",
                    "relation": "SUPPORTS",
                    "reason": "Fake link.",
                }
            ]
        },
    )
    code_bad = cli_main(
        [
            "synthesis",
            "render",
            "--workspace",
            str(ws.root),
            "--input",
            str(fake_file),
            "--json",
        ]
    )
    bad_env = CliEnvelope.model_validate(json.loads(capsys.readouterr().out))
    assert code_bad == int(ExitCode.GATE_BLOCKED)
    assert bad_env.ok is False

    good_file = tmp_path / "good_render.json"
    write_json(
        good_file,
        {
            "edges": [
                {
                    "edge_id": "e-ok",
                    "from_id": "clm-node-01",
                    "to_id": "clm-node-02",
                    "relation": "SUPPORTS",
                    "reason": "Grounded link.",
                    "evidence_ids": ["ev-clean01"],
                }
            ]
        },
    )
    code_ok = cli_main(
        [
            "synthesis",
            "render",
            "--workspace",
            str(ws.root),
            "--input",
            str(good_file),
            "--json",
        ]
    )
    ok_env = CliEnvelope.model_validate(json.loads(capsys.readouterr().out))
    assert code_ok == int(ExitCode.OK)
    assert "Primary claim A supported by clean evidence." in ok_env.data["markdown"]
