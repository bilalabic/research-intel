"""Master Test Suite 04 (Category C8): Chaos, Fault Injection, Crash Recovery & Connectors.

100% deterministic offline test suite using ``httpx.MockTransport`` and monkeypatched seams:
1. Truncated/corrupt disk recovery (truncated JSONL mid-write, corrupt ``.research/cache/*.json``
   auto-recovery & re-fetch, corrupt ``state/workflow.json`` explicit fail-closed Exit 2/4).
2. Transient fault taxonomy (HTTP 429 with ``Retry-After``, 503, ``TimeoutException`` -> Exit 3,
   never misclassified as conflict/retraction, never negative-cached).
3. Direct unit & resilience tests of ``discovery.openalex``, ``discovery.arxiv``,
   ``discovery.opencitations`` (+ ``orchestrator.snowball()`` failover), and
   ``verify.hijacked_journals`` (advisory ``HIJACKED_JOURNAL_SUSPECTED``, safe-list 0 FP,
   corrupted/oversized CSV handling).
4. Resumable batch runner (checkpoint resume without re-running passed steps, spec-drift
   fail-closed block) and direct offline unit tests of ``batch.prefect_flow``.
"""

from __future__ import annotations

import io
import json
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from research_intel.audit.capability_gates import evaluate_gates
from research_intel.batch import prefect_flow
from research_intel.batch.prefect_flow import (
    OptionalBatchDependencyError,
    build_prefect_flow,
    is_prefect_available,
)
from research_intel.batch.runner import (
    BatchSpecDriftError,
    run_batch,
)
from research_intel.batch.spec import BatchSpec, BatchStepSpec
from research_intel.cli import app as cli_app
from research_intel.core.io_utils import read_jsonl
from research_intel.core.provenance import record_event, verify_provenance_chain
from research_intel.core.workspace import Workspace
from research_intel.discovery import arxiv, openalex, opencitations, orchestrator
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    cache_key_for_url,
    canonical_cache_url,
)
from research_intel.schemas.catalog import (
    CslItem,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.common import (
    CapabilityGateId,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
)
from research_intel.verify.hijacked_journals import (
    LEGITIMATE_PUBLISHER_DOMAINS,
    HijackedJournalIndex,
    load_hijacked_journal_index,
    parse_hijacked_journals_csv,
    parse_hijacked_journals_csv_file,
)
from research_intel.verify.service import verify_source

_VALID_TEI_XML = """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <teiHeader>
    <fileDesc>
      <titleStmt><title type="main">Chaos Resilient Full-Text Ingestion</title></titleStmt>
    </fileDesc>
  </teiHeader>
  <text>
    <body>
      <div coords="1,50,100,400,20">
        <head n="1">Introduction</head>
        <p coords="1,50,130,400,40">Deterministic offline TEI XML parsing avoids external
        dependencies and preserves page coordinates accurately.</p>
      </div>
    </body>
  </text>
</TEI>
"""


def _make_mock_http(
    handler: Any,
    *,
    cache_dir: Path | None = None,
    max_retries: int = 2,
    use_cache: bool = True,
    sleeps: list[float] | None = None,
) -> tuple[AcademicHttpClient, httpx.Client]:
    raw_client = httpx.Client(transport=httpx.MockTransport(handler))
    sleep_fn = (lambda d: sleeps.append(d)) if sleeps is not None else (lambda _d: None)
    http = AcademicHttpClient(
        cache_dir=cache_dir,
        client=raw_client,
        max_retries=max_retries,
        backoff_base=0.1,
        jitter=False,
        sleep_fn=sleep_fn,
        use_cache=use_cache,
        emit_stderr_warnings=False,
    )
    return http, raw_client


def _make_verified_source(
    source_id: str,
    citekey: str,
    *,
    doi: str | None = "10.1000/chaos.1",
    openalex_id: str | None = None,
    url: str | None = None,
    title: str = "Chaos Engineering Study",
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            abstract="Deterministic abstract supporting resilience testing.",
            DOI=doi,
            URL=url,
        ),
        identifiers=SourceIdentifiers(doi=doi, openalex_id=openalex_id),
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
        ),
    )


# ---------------------------------------------------------------------------
# 1. Truncated / Corrupt Disk Recovery
# ---------------------------------------------------------------------------


def test_c8_01_truncated_jsonl_mid_write_fails_closed(tmp_path: Path) -> None:
    """Truncated JSONL lines in provenance/evidence/claims raise explicit fail-closed errors."""
    ws = Workspace.init_workspace(tmp_path / "ws-trunc", locale="en", title="Truncated Disk WS")

    # Seed valid provenance event then simulate power-loss mid-write truncation on line 2
    record_event(ws, activity_type="source_verify", tool_name="ri verify source")
    with ws.provenance_path.open("a", encoding="utf-8") as fh:
        fh.write('{"prov_id":"prov-truncated","activity_type":"source_ver')

    with pytest.raises(ValueError, match="Malformed JSONL.*line 2"):
        read_jsonl(ws.provenance_path)

    chain_rep = verify_provenance_chain(ws)
    assert chain_rep["ok"] is False
    assert chain_rep["exit_code"] == int(ExitCode.GATE_BLOCKED)
    assert any(err["code"] == "PROVENANCE_CHAIN_MALFORMED_LINE" for err in chain_rep["errors"])

    # Appending onto a corrupted provenance tail MUST fail closed (never silently ignore tail)
    with pytest.raises(ValueError, match="malformed"):
        record_event(ws, activity_type="export_artifact", tool_name="ri export bib")

    # Truncated evidence.jsonl & claims.jsonl fail closed in capability gates (Exit 4)
    ws.evidence_path.write_text('{"evidence_id":"ev-broken01", "source_id":\n', encoding="utf-8")
    ws.claims_path.write_text('{"claim_id":"clm-broken01", "statement": "trunc\n', encoding="utf-8")

    rep_cg3 = evaluate_gates(ws, gates=[CapabilityGateId.CG3_EVIDENCE_LINKED], persist=False)
    assert rep_cg3["ok"] is False
    assert rep_cg3["exit_code"] == int(ExitCode.GATE_BLOCKED)

    rep_cg4 = evaluate_gates(ws, gates=[CapabilityGateId.CG4_CLAIMS_AUDITED], persist=False)
    assert rep_cg4["ok"] is False
    assert rep_cg4["exit_code"] == int(ExitCode.GATE_BLOCKED)


def test_c8_02_corrupt_http_cache_json_auto_recovers_and_refetches(tmp_path: Path) -> None:
    """Corrupt .research/cache/<64hex>.json is bypassed cleanly, re-fetched, and repaired."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    target_url = "https://api.example.org/works/W42"
    cache_file = cache_dir / f"{cache_key_for_url(canonical_cache_url(target_url))}.json"

    calls = 0

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"id": "W42", "recovered": True, "call": calls})

    http, raw = _make_mock_http(_handler, cache_dir=cache_dir, use_cache=True)
    try:
        for bad_payload in (
            '{"url": "https://api.example.org/works/W42", "body": {"broken":',
            '"not-a-json-object"\n',
            json.dumps({"url": target_url, "content_type": "text", "body": "wrong-type"}),
        ):
            cache_file.write_text(bad_payload, encoding="utf-8")
            before_calls = calls
            res = http.get_json(target_url)
            assert res.ok is True
            assert res.from_cache is False
            assert calls == before_calls + 1
            assert res.payload["recovered"] is True

            # Repaired cache file on disk must now be valid JSON and serve subsequent cache hit
            repaired = json.loads(cache_file.read_text(encoding="utf-8"))
            assert repaired["body"]["recovered"] is True
            hit = http.get_json(target_url)
            assert hit.ok is True
            assert hit.from_cache is True
            assert calls == before_calls + 1
    finally:
        raw.close()


def test_c8_03_corrupt_workflow_state_fails_closed_exit_2_or_4(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Corrupt state/workflow.json fails closed with explicit Exit 2/4 (never silent pass)."""
    ws = Workspace.init_workspace(tmp_path / "ws-bad-state", locale="en", title="Bad State WS")

    for corrupt_content in (
        "{not valid json at all",
        json.dumps({"schema_version": "2.0.0"}),  # missing required fields
    ):
        ws.state_path.write_text(corrupt_content, encoding="utf-8")

        gate_rep = evaluate_gates(
            ws,
            gates=[CapabilityGateId.CG1_WORKSPACE_VALID],
            persist=False,
        )
        assert gate_rep["ok"] is False
        assert gate_rep["exit_code"] == int(ExitCode.GATE_BLOCKED)
        assert any(e["code"] == "INVALID_WORKFLOW_STATE" for e in gate_rep["errors"])

        # CLI `ri check gates --json` -> Exit 4 (GATE_BLOCKED)
        buf = io.StringIO()
        monkeypatch.setattr(sys, "stdout", buf)
        rc_gates = cli_app.main(["check", "gates", "--workspace", str(ws.root), "--json"])
        env_gates = json.loads(buf.getvalue())
        assert rc_gates == int(ExitCode.GATE_BLOCKED)
        assert env_gates["ok"] is False
        assert any(e["code"] == "INVALID_WORKFLOW_STATE" for e in env_gates["errors"])

        # CLI `ri status --json` -> Exit 2 (USAGE_ERROR / WORKSPACE_SCHEMA_ERROR), never 0
        buf = io.StringIO()
        monkeypatch.setattr(sys, "stdout", buf)
        rc_status = cli_app.main(["status", "--workspace", str(ws.root), "--json"])
        env_status = json.loads(buf.getvalue())
        assert rc_status in (int(ExitCode.USAGE_ERROR), int(ExitCode.GATE_BLOCKED))
        assert env_status["ok"] is False
        assert len(env_status["errors"]) >= 1


# ---------------------------------------------------------------------------
# 2. Transient Fault Taxonomy (Exit 3 — Never Conflict/Retraction/Negative-Cached)
# ---------------------------------------------------------------------------


def test_c8_04_transient_429_retry_after_503_and_timeout_taxonomy(tmp_path: Path) -> None:
    """HTTP 429 (with Retry-After), 503, and TimeoutException map strictly to transient Exit 3."""
    cache_dir = tmp_path / "transient_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    sleeps: list[float] = []
    attempts = {"429_recover": 0}

    def _handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/429-recover":
            attempts["429_recover"] += 1
            if attempts["429_recover"] == 1:
                return httpx.Response(429, headers={"Retry-After": "3"})
            return httpx.Response(200, json={"recovered": True})
        if path == "/429-always":
            return httpx.Response(429, headers={"Retry-After": "2"})
        if path == "/503-always":
            return httpx.Response(503, text="Service Unavailable")
        if path == "/timeout":
            raise httpx.ReadTimeout("simulated read timeout", request=req)
        return httpx.Response(503, text="Upstream outage")

    http, raw = _make_mock_http(
        _handler, cache_dir=cache_dir, max_retries=2, use_cache=True, sleeps=sleeps
    )
    try:
        # 429 with Retry-After honors delay and recovers on retry
        res_rec = http.get_json("https://api.example.org/429-recover")
        assert res_rec.ok is True
        assert res_rec.payload == {"recovered": True}
        assert 3.0 in sleeps

        # Persistent 429 -> transient_error=True, not_found=False, NEVER negative-cached
        res_429 = http.get_json("https://api.example.org/429-always")
        assert res_429.status_code == 429
        assert res_429.transient_error is True
        assert res_429.not_found is False
        assert not (
            cache_dir / f"{cache_key_for_url('https://api.example.org/429-always')}.json"
        ).exists()

        # Persistent 503 -> transient_error=True, not_found=False, NEVER negative-cached
        res_503 = http.get_json("https://api.example.org/503-always")
        assert res_503.status_code == 503
        assert res_503.transient_error is True
        assert res_503.not_found is False
        assert not (
            cache_dir / f"{cache_key_for_url('https://api.example.org/503-always')}.json"
        ).exists()

        # TimeoutException -> transient_error=True, not_found=False, NEVER negative-cached
        res_to = http.get_json("https://api.example.org/timeout")
        assert res_to.status_code is None
        assert res_to.transient_error is True
        assert res_to.not_found is False
        assert not (
            cache_dir / f"{cache_key_for_url('https://api.example.org/timeout')}.json"
        ).exists()
    finally:
        raw.close()

    # End-to-end verify_source under total upstream 429/503/timeout outage -> Exit 3 (NOT Exit 4!)
    ws = Workspace.init_workspace(tmp_path / "ws-transient", locale="en", title="Transient WS")
    existing = _make_verified_source("src-keep-0001", "Keep2026a", doi="10.1000/keep.1")
    with ws.update_catalog() as cat:
        cat.upsert(existing)

    for mode in ("429", "503", "timeout"):

        def _outage_handler(req: httpx.Request, m: str = mode) -> httpx.Response:
            if m == "429":
                return httpx.Response(429, headers={"Retry-After": "0"})
            if m == "503":
                return httpx.Response(503, text="Service Unavailable")
            raise httpx.ConnectTimeout("simulated timeout", request=req)

        outage_http, outage_raw = _make_mock_http(
            _outage_handler, cache_dir=ws.cache_dir, max_retries=1, use_cache=False
        )
        try:
            # Brand-new DOI under outage -> Exit 3 TRANSIENT_ERROR (never CONFLICT / RETRACTED)
            ver_new = verify_source(ws, doi="10.1000/outage.99", http=outage_http)
            assert ver_new.ok is False
            assert ver_new.exit_code == ExitCode.TRANSIENT_ERROR
            assert ver_new.record.verification.status in (
                VerificationStatus.TRANSIENT_ERROR,
                VerificationStatus.NETWORK_UNAVAILABLE,
            )
            assert ver_new.record.verification.status != VerificationStatus.CONFLICT
            assert ver_new.evidence_tier != EvidenceTier.RETRACTED_BLOCKED

            # Existing verified DOI under outage -> Exit 3 AND preserved unchanged in catalog!
            ver_existing = verify_source(ws, doi="10.1000/keep.1", http=outage_http)
            assert ver_existing.ok is False
            assert ver_existing.exit_code == ExitCode.TRANSIENT_ERROR
            assert ver_existing.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
            assert any(w.code == "RECHECK_TRANSIENT_PRESERVED" for w in ver_existing.warnings)
        finally:
            outage_raw.close()


# ---------------------------------------------------------------------------
# 3. Direct Connector Resilience: OpenAlex, arXiv, OpenCitations, Hijacked Journals
# ---------------------------------------------------------------------------


def test_c8_05_direct_openalex_connector_parsing_cost_grobid_and_429(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct unit tests of discovery.openalex: parsing, cost estimator, GROBID XML, and 429."""
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)

    # 1. Abstract inverted-index reconstruction (including unsorted / malformed positions)
    reconstructed = openalex.reconstruct_abstract(
        {"world": [1], "Hello": [0], "again": [2], "bad": ["not-int", -1]}  # type: ignore[dict-item]
    )
    assert reconstructed == "Hello world again"
    assert openalex.reconstruct_abstract(None) is None
    assert openalex.reconstruct_abstract({}) is None

    # 2. parse_openalex_work: rich work, retracted work, preprint->VoR, missing title
    assert openalex.parse_openalex_work({"id": "https://openalex.org/W1"}) is None
    rich_work = {
        "id": "https://openalex.org/W2100000001",
        "doi": "https://doi.org/10.1000/oa.2026.1",
        "title": "OpenAlex Direct Unit Test Study",
        "publication_year": 2026,
        "type": "article",
        "authorships": [{"author": {"display_name": "Ada Lovelace"}}],
        "primary_location": {
            "source": {"display_name": "Journal of Resilience", "type": "journal"},
            "landing_page_url": "https://journal.example.org/oa-1",
            "version": "publishedVersion",
        },
        "best_oa_location": {"pdf_url": "https://journal.example.org/oa-1.pdf", "license": "cc-by"},
        "abstract_inverted_index": {"Deterministic": [0], "results.": [1]},
        "is_retracted": False,
        "has_content": {"grobid_xml": True},
        "biblio": {"volume": "12", "issue": "3", "first_page": "10", "last_page": "24"},
        "referenced_works": ["https://openalex.org/W999999"],
        "cited_by_count": 42,
    }
    parsed = openalex.parse_openalex_work(rich_work)
    assert parsed is not None
    assert parsed.openalex_id == "W2100000001"
    assert parsed.doi == "10.1000/oa.2026.1"
    assert parsed.abstract == "Deterministic results."
    assert parsed.page == "10-24"
    assert parsed.has_grobid_xml is True
    assert parsed.grobid_xml_url == "https://content.openalex.org/works/W2100000001.grobid-xml"
    assert parsed.vor_status == "vor"
    assert parsed.referenced_openalex_ids == ["W999999"]

    retracted_parsed = openalex.parse_openalex_work({**rich_work, "is_retracted": True})
    assert retracted_parsed is not None
    assert retracted_parsed.retraction_status == "retracted"

    # 3. estimate_openalex_query_cost (zero network, search/list/downloads/warnings)
    est = openalex.estimate_openalex_query_cost(
        "systematic review " * 600,  # > 8 KB
        per_page=25,
        max_pages=5,
        content_downloads=120,
    )
    assert est["cost_tier"] == "search"
    assert est["within_free_daily_budget"] is False
    assert est["total_cost_usd"] == pytest.approx(5 * 0.001 + 120 * 0.01)
    assert len(est["warnings"]) == 3

    est_list = openalex.estimate_openalex_query_cost(
        "", filter_only=True, per_page=100, max_pages=2
    )
    assert est_list["cost_tier"] == "list"
    assert est_list["within_free_daily_budget"] is True
    assert est_list["warnings"] == []

    # 4. search_works, lookup_doi, fetch_openalex_grobid_xml, and 429 handling via MockTransport
    seen_requests: list[tuple[str, str | None]] = []
    secret = SecretStr("oa-live-secret-token-9988")

    def _oa_handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append((str(req.url), req.headers.get("authorization")))
        assert "api_key" not in str(req.url).lower()
        if "rate-limit-me" in str(req.url):
            return httpx.Response(429, headers={"Retry-After": "0"})
        if req.url.host == "content.openalex.org":
            if req.url.path.endswith("W2100000001.grobid-xml"):
                return httpx.Response(200, text=_VALID_TEI_XML)
            if req.url.path.endswith("W2100000002.grobid-xml"):
                return httpx.Response(
                    200,
                    text='<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><TEI/>',
                )
            if req.url.path.endswith("W2100000003.grobid-xml"):
                return httpx.Response(503, text="GROBID content unavailable")
        if req.url.path == "/works":
            return httpx.Response(200, json={"results": [rich_work]})
        if req.url.path.startswith("/works/doi:"):
            return httpx.Response(200, json=rich_work)
        return httpx.Response(404, json={"error": "not found"})

    http, raw = _make_mock_http(_oa_handler, cache_dir=tmp_path / "oa_cache", max_retries=1)
    try:
        recs, s_res = openalex.search_works(http, "resilience", api_key=secret)
        assert s_res.ok is True and len(recs) == 1
        assert seen_requests[-1][1] == "Bearer oa-live-secret-token-9988"

        # 429 handling
        recs_429, res_429 = openalex.search_works(http, "rate-limit-me", api_key=secret)
        assert recs_429 == []
        assert res_429.transient_error is True
        assert res_429.status_code == 429

        # Invalid DOI & work ID fail cleanly without network call
        rec_inv, res_inv = openalex.lookup_doi(http, "")
        assert rec_inv is None and res_inv.not_found is True
        rec_wid, res_wid = openalex.lookup_work_id(http, "not-an-openalex-id")
        assert rec_wid is None and res_wid.not_found is True

        # GROBID TEI-XML happy path + attacker content_urls refusal (fallback to OpenAlex host)
        evil_work = {
            **rich_work,
            "content_urls": {"grobid_xml": "https://attacker.evil.example/steal.xml"},
        }
        doc, xml_res = openalex.fetch_openalex_grobid_xml(
            evil_work, http, source_id="src-oa-0001", api_key=secret
        )
        assert xml_res.ok is True
        assert doc is not None
        assert doc.metadata["openalex_id"] == "W2100000001"
        assert all("attacker.evil.example" not in u for u, _ in seen_requests)

        # has_content.grobid_xml=False with require_has_content=True skips download cleanly
        no_grobid_doc, no_grobid_res = openalex.fetch_openalex_grobid_xml(
            {**rich_work, "has_content": {"grobid_xml": False}},
            http,
            require_has_content=True,
        )
        assert no_grobid_doc is None and no_grobid_res.not_found is True

        # DTD/ENTITY XXE payload raises ValueError fail-closed
        with pytest.raises(ValueError, match="DTD|ENTITY"):
            openalex.fetch_openalex_grobid_xml(
                {**rich_work, "id": "https://openalex.org/W2100000002"},
                http,
                api_key=secret,
            )

        # Upstream 503 on GROBID XML returns (None, transient FetchResult)
        err_doc, err_res = openalex.fetch_openalex_grobid_xml(
            {**rich_work, "id": "https://openalex.org/W2100000003"},
            http,
            api_key=secret,
        )
        assert err_doc is None and err_res.transient_error is True
    finally:
        raw.close()


def test_c8_06_direct_arxiv_connector_atom_xml_dtd_and_faults(tmp_path: Path) -> None:
    """Direct unit tests of discovery.arxiv: Atom XML, DTD rejection, missing fields, and 503."""
    assert arxiv.normalize_arxiv_id("https://arxiv.org/abs/2401.12345v2") == "2401.12345v2"
    assert arxiv.normalize_arxiv_id("hep-th/9901001v1") == "hep-th/9901001v1"
    assert arxiv.normalize_arxiv_id("not-an-arxiv-id") is None

    atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
      <entry>
        <id>http://arxiv.org/abs/2501.00001v1</id>
        <published>2025-01-15T00:00:00Z</published>
        <title>  Deterministic Chaos Testing   for Preprints </title>
        <summary>Evaluates offline resilience.</summary>
        <author><name>Grace Hopper</name></author>
        <arxiv:doi>10.1000/published.vor.2025</arxiv:doi>
        <arxiv:journal_ref>IEEE Trans Software Eng 2025</arxiv:journal_ref>
        <link title="pdf" href="https://arxiv.org/pdf/2501.00001v1.pdf" type="application/pdf"/>
      </entry>
      <entry>
        <id>http://arxiv.org/abs/2501.00002v1</id>
        <title>Preprint Without DOI Or Date</title>
      </entry>
      <entry>
        <id>http://arxiv.org/api/errors#malformed</id>
        <title>Error</title>
      </entry>
    </feed>
    """
    records = arxiv.parse_arxiv_feed(atom_xml)
    assert len(records) == 2
    r0, r1 = records
    assert r0.arxiv_id == "2501.00001v1"
    assert r0.year == 2025
    assert r0.vor_status == "superseded_by_vor"
    assert r0.vor_doi == "10.1000/published.vor.2025"
    assert r0.venue == "IEEE Trans Software Eng 2025"
    assert r0.oa_pdf_url == "https://arxiv.org/pdf/2501.00001v1.pdf"
    assert r0.is_preprint is True and r0.peer_reviewed is False

    assert r1.arxiv_id == "2501.00002v1"
    assert r1.year is None
    assert r1.vor_status == "preprint_only"
    assert r1.venue == "arXiv"

    # Malformed XML degrades gracefully to []
    assert arxiv.parse_arxiv_feed("<feed><entry><title>unclosed") == []
    assert arxiv.parse_arxiv_feed("") == []

    # DTD / ENTITY declaration rejected fail-closed
    xxe_atom = '<?xml version="1.0"?><!DOCTYPE feed [<!ENTITY xxe "pwn">]><feed/>'
    with pytest.raises(ValueError, match="DTD|ENTITY"):
        arxiv.parse_arxiv_feed(xxe_atom)

    # Pacer deterministic clock & search_works/lookup_arxiv_id transient error handling
    now_box = [100.0]
    pacer_sleeps: list[float] = []

    def _clock() -> float:
        return now_box[0]

    def _pacer_sleep(sec: float) -> None:
        pacer_sleeps.append(sec)
        now_box[0] += sec

    pacer = arxiv.ArxivPacer(min_interval_seconds=3.0, clock=_clock, sleep_fn=_pacer_sleep)

    def _arxiv_handler(req: httpx.Request) -> httpx.Response:
        if "transient-fail" in str(req.url):
            return httpx.Response(503, text="arXiv temporarily down")
        return httpx.Response(200, text=atom_xml)

    http, raw = _make_mock_http(_arxiv_handler, cache_dir=tmp_path / "arx_cache", max_retries=1)
    try:
        hits, res_ok = arxiv.search_works(http, "chaos", limit=5, pacer=pacer)
        assert res_ok.ok is True and len(hits) == 2
        assert pacer_sleeps == []  # first request needs no sleep

        # Second uncached query triggers 3.0s polite pacing
        hits_err, res_err = arxiv.search_works(http, "transient-fail", limit=5, pacer=pacer)
        assert hits_err == [] and res_err.transient_error is True
        assert pacer_sleeps == [pytest.approx(3.0)]

        # Lookup by arXiv ID
        single, res_single = arxiv.lookup_arxiv_id(http, "2501.00001v1", pacer=pacer)
        assert res_single.ok is True and single is not None
        assert single.arxiv_id == "2501.00001v1"

        empty_rec, empty_res = arxiv.lookup_arxiv_id(http, "   ", pacer=pacer)
        assert empty_rec is None and empty_res.not_found is True
    finally:
        raw.close()


def test_c8_07_direct_opencitations_and_snowball_failover(tmp_path: Path) -> None:
    """Direct tests of discovery.opencitations + orchestrator.snowball OpenAlex->OC failover."""
    # 1. ID field & edge parsing
    parsed_ids = opencitations.parse_opencitations_id_field(
        "omid:br/0610180 doi:10.1000/cite.1 openalex:W777 pmid:123456 pmcid:PMC99999"
    )
    assert parsed_ids == {
        "doi": "10.1000/cite.1",
        "openalex_id": "W777",
        "pmid": "123456",
        "pmcid": "PMC99999",
        "omid": "br/0610180",
    }
    assert opencitations.parse_opencitations_id_field("")["doi"] is None

    # 2. Direct get_citations / get_references: valid, empty, malformed JSON, traversal DOI
    oc_calls: list[str] = []

    def _oc_handler(req: httpx.Request) -> httpx.Response:
        oc_calls.append(str(req.url))
        url_s = str(req.url)
        if "10.1000/empty.1" in url_s:
            return httpx.Response(200, json=[])
        if "10.1000/malformed.1" in url_s:
            return httpx.Response(200, text="{not-json")
        if "/citations/" in url_s:
            return httpx.Response(
                200,
                json=[
                    {
                        "oci": "0610-0620",
                        "citing": "doi:10.1000/citing.a openalex:W101",
                        "cited": "doi:10.1000/seed.1",
                        "creation": "2025-04",
                        "journal_sc": "no",
                        "author_sc": "yes",
                    },
                    # Self-citation must be filtered out
                    {
                        "citing": "doi:10.1000/seed.1",
                        "cited": "doi:10.1000/seed.1",
                    },
                ],
            )
        if "/references/" in url_s:
            return httpx.Response(
                200,
                json=[
                    {
                        "citing": "doi:10.1000/seed.1",
                        "cited": "doi:10.1000/ref.b openalex:W202",
                        "creation": "2020",
                    }
                ],
            )
        return httpx.Response(404, json=[])

    http, raw = _make_mock_http(_oc_handler, cache_dir=tmp_path / "oc_cache", max_retries=1)
    try:
        cites, c_res = opencitations.get_citations(http, "10.1000/seed.1")
        assert c_res.ok is True and len(cites) == 1
        assert cites[0].doi == "10.1000/citing.a" and cites[0].year == 2025

        refs, r_res = opencitations.get_references(http, "10.1000/seed.1")
        assert r_res.ok is True and len(refs) == 1
        assert refs[0].doi == "10.1000/ref.b"

        empty_c, empty_res = opencitations.get_citations(http, "10.1000/empty.1")
        assert empty_res.ok is True and empty_c == []

        bad_c, bad_res = opencitations.get_citations(http, "10.1000/malformed.1")
        assert bad_c == [] and bad_res.transient_error is True

        # Path-traversal DOI rejected with ZERO HTTP requests
        count_before = len(oc_calls)
        trav_c, trav_res = opencitations.get_citations(http, "10.1000/..%2fsecret")
        assert trav_c == [] and trav_res.not_found is True
        assert len(oc_calls) == count_before
    finally:
        raw.close()

    # 3. orchestrator.snowball() failover on OpenAlex 500 AND OpenAlex 0-edge responses
    ws = Workspace.init_workspace(tmp_path / "ws-snowball", locale="en", title="Snowball Failover")
    with ws.update_catalog() as cat:
        cat.upsert(
            _make_verified_source(
                "src-seed-snow",
                "SeedSnow2024",
                doi="10.1000/seed.1",
                openalex_id="W555555",
            )
        )

    for oa_mode in ("500", "zero_edges"):

        def _snowball_handler(req: httpx.Request, mode: str = oa_mode) -> httpx.Response:
            if req.url.host == "api.openalex.org":
                if mode == "500":
                    return httpx.Response(500, text="OpenAlex internal error")
                if req.url.path == "/works/W555555":
                    return httpx.Response(
                        200,
                        json={
                            "id": "https://openalex.org/W555555",
                            "doi": "https://doi.org/10.1000/seed.1",
                            "title": "Seed Paper",
                            "referenced_works": [],
                        },
                    )
                return httpx.Response(200, json={"results": []})
            if req.url.host == "api.crossref.org":
                return httpx.Response(200, json={"message": {"reference": []}})
            if req.url.host == "api.opencitations.net":
                return _oc_handler(req)
            return httpx.Response(404)

        sb_http, sb_raw = _make_mock_http(
            _snowball_handler,
            cache_dir=tmp_path / f"sb_cache_{oa_mode}",
            max_retries=1,
            use_cache=False,
        )
        try:
            sb_res = orchestrator.snowball(
                ws,
                "src-seed-snow",
                direction="both",
                limit=10,
                save=False,
                http=sb_http,
                use_opencitations_fallback=True,
            )
            assert sb_res.cited_by_count == 1, f"Failed cited_by fallback in mode={oa_mode}"
            assert sb_res.references_count == 1, f"Failed references fallback in mode={oa_mode}"
            assert any(w.code == "OPENCITATIONS_FALLBACK_USED" for w in sb_res.warnings)
        finally:
            sb_raw.close()


def test_c8_08_hijacked_journal_checker_advisory_safelist_and_corrupt_csv(
    tmp_path: Path,
) -> None:
    """Hijacked clone emits advisory warning (NOT RETRACTED_BLOCKED), 0 FP on safe-list."""
    ws = Workspace.init_workspace(tmp_path / "ws-hijack", locale="en", title="Hijacked Guard WS")

    # 1. Legitimate publisher safe-list yields 0 FP even if poisoned inside a custom CSV overlay
    poisoned_csv = (
        "Journal,Hijacked URL,Authentic URL\n"
        "Nature,https://www.nature.com/articles/s41586,https://nature.com\n"
        "DergiPark,https://dergipark.org.tr/tr/pub/x,https://dergipark.org.tr\n"
        "Custom Fake,https://cloned-fake-journal.example/paper,https://authentic.example\n"
    )
    idx = parse_hijacked_journals_csv(poisoned_csv, include_builtin=True)
    for safe_domain in list(LEGITIMATE_PUBLISHER_DOMAINS)[:15]:
        assert idx.check_url(f"https://{safe_domain}/article/123") is None
        assert idx.check_url(f"https://sub.{safe_domain}/article/123") is None
    hit_custom = idx.check_url("https://sub.cloned-fake-journal.example/p/1")
    assert hit_custom is not None
    assert hit_custom.match_type == "subdomain_of_hijacked"

    # 2. Corrupted / oversized / symlinked CSV overlays in .research/cache/ are gracefully ignored
    csv_path = ws.cache_dir / "hijacked_journals.csv"
    csv_path.write_bytes(b"\x00\xff\xfe\x00corrupt-not-csv")
    fallback_idx = load_hijacked_journal_index(ws)
    assert isinstance(fallback_idx, HijackedJournalIndex)
    assert fallback_idx.check_url("https://wulfeniajournal.at/paper/1") is not None

    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        parse_hijacked_journals_csv(poisoned_csv, max_bytes=20)
    big_csv = tmp_path / "oversized.csv"
    big_csv.write_text(poisoned_csv, encoding="utf-8")
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        parse_hijacked_journals_csv_file(big_csv, max_bytes=20)

    # 3. verify_source emits advisory HIJACKED_JOURNAL_SUSPECTED (ok=True, Exit 0, NOT retracted)
    def _hijack_provider_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "doi.org":
            return httpx.Response(
                200,
                json={"responseCode": 1, "handle": "10.1000/hijacked.2026"},
            )
        if req.url.host == "api.crossref.org":
            return httpx.Response(
                200,
                json={
                    "message": {
                        "DOI": "10.1000/hijacked.2026",
                        "title": ["Cloned Venue Empirical Paper"],
                        "author": [{"family": "Kaya", "given": "Deniz"}],
                        "issued": {"date-parts": [[2026]]},
                        "container-title": ["Wulfenia"],
                        "URL": "https://wulfeniajournal.at/articles/2026-01",
                        "abstract": "Real article indexed via hijacked clone landing URL.",
                    }
                },
            )
        if req.url.host == "api.openalex.org":
            return httpx.Response(
                200,
                json={
                    "id": "https://openalex.org/W888888",
                    "doi": "https://doi.org/10.1000/hijacked.2026",
                    "title": "Cloned Venue Empirical Paper",
                    "publication_year": 2026,
                    "type": "article",
                    "authorships": [{"author": {"display_name": "Deniz Kaya"}}],
                    "primary_location": {
                        "landing_page_url": "https://wulfeniajournal.at/articles/2026-01",
                        "source": {"display_name": "Wulfenia", "type": "journal"},
                        "version": "publishedVersion",
                    },
                    "is_retracted": False,
                },
            )
        return httpx.Response(404)

    http, raw = _make_mock_http(_hijack_provider_handler, cache_dir=ws.cache_dir, use_cache=False)
    try:
        ver = verify_source(ws, doi="10.1000/hijacked.2026", http=http)
        assert ver.ok is True
        assert ver.exit_code == ExitCode.OK
        assert ver.evidence_tier != EvidenceTier.RETRACTED_BLOCKED
        assert ver.record.verification.retraction_status != "retracted"
        assert any(w.code == "HIJACKED_JOURNAL_SUSPECTED" for w in ver.warnings)
    finally:
        raw.close()


# ---------------------------------------------------------------------------
# 4. Batch Runner Resume + Spec-Drift Guard + batch.prefect_flow Direct Tests
# ---------------------------------------------------------------------------


def test_c8_09_batch_interrupted_resume_and_spec_drift_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interrupted batch resumes from checkpoint without re-running passed steps; drift blocks."""
    ws = Workspace.init_workspace(tmp_path / "ws-batch", locale="en", title="Batch Chaos WS")
    with ws.update_catalog() as cat:
        cat.upsert(_make_verified_source("src-b-0001", "Batch2026a", doi="10.1000/batch.1"))

    spec = BatchSpec(
        batch_name="chaos-resume-pipeline",
        fail_fast=True,
        steps=[
            BatchStepSpec(step_id="step-index", kind="rebuild_index", required=True),
            BatchStepSpec(step_id="step-privacy", kind="check_privacy", required=True),
            BatchStepSpec(
                step_id="step-bib",
                kind="export_bib",
                params={"out": "outputs/batch-refs.bib"},
                required=True,
            ),
        ],
    )

    from research_intel.batch import runner as batch_runner

    orig_execute = batch_runner._execute_step
    executed_step_ids: list[str] = []
    fail_once = {"armed": True}

    def _fault_injected_execute(
        workspace: Workspace,
        step: BatchStepSpec,
    ) -> tuple[bool, ExitCode, dict[str, Any], str | None]:
        executed_step_ids.append(step.step_id)
        if step.step_id == "step-privacy" and fail_once["armed"]:
            fail_once["armed"] = False
            raise RuntimeError("Simulated power-loss crash during step-privacy")
        return orig_execute(workspace, step)

    monkeypatch.setattr(batch_runner, "_execute_step", _fault_injected_execute)

    # Run 1: step-index passes, step-privacy crashes, step-bib skipped
    run1 = run_batch(ws, spec, run_id="chaos-run-01", resume=False)
    assert run1.status == "failed"
    assert run1.exit_code == int(ExitCode.GATE_BLOCKED)
    assert [s.status for s in run1.steps] == ["passed", "failed", "skipped"]
    assert executed_step_ids == ["step-index", "step-privacy"]

    # Run 2 (resume=True): step-index MUST be skipped (not re-executed); remaining steps pass
    executed_step_ids.clear()
    run2 = run_batch(ws, spec, run_id="chaos-run-01", resume=True)
    assert run2.status == "passed"
    assert run2.exit_code == int(ExitCode.OK)
    assert run2.resumed is True
    assert "step-index" in run2.resumed_step_ids
    assert "step-index" not in executed_step_ids
    assert executed_step_ids == ["step-privacy", "step-bib"]
    assert (ws.outputs_dir / "batch-refs.bib").is_file()

    # Spec-drift mutation between pause and resume -> fail-closed BatchSpecDriftError
    drifted_spec = BatchSpec(
        batch_name="chaos-resume-pipeline",
        fail_fast=True,
        steps=[
            BatchStepSpec(step_id="step-index", kind="rebuild_index", required=True),
            BatchStepSpec(step_id="step-privacy", kind="check_privacy", required=False),
            BatchStepSpec(
                step_id="step-bib",
                kind="export_bib",
                params={"out": "outputs/drifted-refs.bib"},
                required=True,
            ),
        ],
    )
    with pytest.raises(BatchSpecDriftError, match="spec SHA-256 mismatch"):
        run_batch(ws, drifted_spec, run_id="chaos-run-01", resume=True)


def test_c8_10_direct_batch_prefect_flow_offline_fallback_and_wrapper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct offline unit tests of batch.prefect_flow: absent dep, broken dep, and @flow wrap."""
    ws = Workspace.init_workspace(tmp_path / "ws-prefect", locale="en", title="Prefect Wrapper WS")
    spec = BatchSpec(
        batch_name="offline-prefect-batch",
        steps=[BatchStepSpec(step_id="s1", kind="rebuild_index", required=True)],
    )
    spec_yaml = tmp_path / "batch-spec.yaml"
    spec_yaml.write_text(
        "schema_version: '2.0.0'\n"
        "batch_name: offline-prefect-yaml\n"
        "steps:\n"
        "  - step_id: idx\n"
        "    kind: rebuild_index\n"
        "    required: true\n",
        encoding="utf-8",
    )

    # 1. Zero eager prefect import at module load time
    assert "prefect" not in sys.modules

    # 2. Absent prefect -> clean OptionalBatchDependencyError with remediation
    monkeypatch.setitem(sys.modules, "prefect", None)
    assert is_prefect_available() is False
    with pytest.raises(OptionalBatchDependencyError, match="uv sync --extra batch"):
        build_prefect_flow(spec, ws.root)

    # 3. Broken prefect module missing callable @flow -> OptionalBatchDependencyError
    broken_prefect = types.ModuleType("prefect")
    monkeypatch.setitem(sys.modules, "prefect", broken_prefect)
    assert is_prefect_available() is True
    with pytest.raises(OptionalBatchDependencyError, match="@flow"):
        build_prefect_flow(spec, ws.root)

    # 4. Working offline mock prefect.@flow wraps deterministic run_batch cleanly
    captured_flow_names: list[str] = []
    fake_prefect = types.ModuleType("prefect")

    def _fake_flow(*, name: str) -> Any:
        captured_flow_names.append(name)

        def _decorator(fn: Any) -> Any:
            fn.prefect_flow_name = name
            return fn

        return _decorator

    fake_prefect.flow = _fake_flow  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "prefect", fake_prefect)

    flow_fn = build_prefect_flow(spec, ws.root)
    assert captured_flow_names[-1] == "research-intel-offline-prefect-batch"
    state = flow_fn(run_id="prefect-offline-01")
    assert state.status == "passed"
    assert state.exit_code == int(ExitCode.OK)
    assert state.run_id == "prefect-offline-01"

    # Also accepts YAML spec path & explicit custom flow_name
    flow_from_path = prefect_flow.build_prefect_flow(
        spec_yaml, ws.root, flow_name="custom-ci-flow"
    )
    assert captured_flow_names[-1] == "custom-ci-flow"
    state_yaml = flow_from_path(run_id="prefect-offline-02")
    assert state_yaml.status == "passed"
    assert state_yaml.batch_name == "offline-prefect-yaml"
