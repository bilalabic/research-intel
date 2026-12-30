"""Master Test Suite 06 — Bilingual TR/EN End-to-End Lifecycles, Declarative User Packs,
Live CLI Parser Introspection & Flag-Hoisting Parity, G2 CG5 Privacy Parity, and Direct
Error/Edge/Happy-Path Coverage Across All 20 ``cli.cmd_*`` Modules.

Covers Master Test Plan Categories C4 & C5 (100% deterministic offline).
"""

from __future__ import annotations

import argparse
import io
import json
import shutil
import subprocess
import sys
import time
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from docx import Document

from research_intel.adapters.sync import find_engine_root
from research_intel.cli import (
    cmd_adapters,
    cmd_appraisal,
    cmd_audit,
    cmd_batch,
    cmd_demo,
    cmd_discover,
    cmd_discover_tr,
    cmd_eval,
    cmd_explain,
    cmd_export,
    cmd_index,
    cmd_ingest,
    cmd_interop,
    cmd_knowledge,
    cmd_mcp,
    cmd_migrate,
    cmd_pack,
    cmd_roles_plugins,
    cmd_screen,
    cmd_stats,
    cmd_synthesis,
    cmd_verify,
    cmd_workspace,
    ext_audit_citation_context,
    ext_check_drift,
    ext_check_living,
    ext_check_stats,
    ext_export_prisma,
)
from research_intel.cli.app import (
    _COMMAND_SCOPED_VALUE_OPTIONS,
    _VALUE_TAKING_OPTIONS,
    _action_takes_value,
    _hoist_global_flags,
    build_parser,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import (
    sha256_file,
    write_json,
    write_jsonl,
    write_text_utf8,
)
from research_intel.core.provenance import record_event, verify_provenance_chain
from research_intel.core.workspace import Workspace
from research_intel.mcp.tools import audit_workspace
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
    SCHEMA_VERSION,
    CliEnvelope,
    EvidenceTier,
    ExitCode,
    GateState,
    VerificationStatus,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan

REPO_ROOT: Path = find_engine_root()
SAMPLE_SHA: str = "b" * 64

ALL_20_CMD_MODULES: tuple[tuple[str, Any], ...] = (
    ("cli.cmd_adapters", cmd_adapters),
    ("cli.cmd_audit", cmd_audit),
    ("cli.cmd_batch", cmd_batch),
    ("cli.cmd_demo", cmd_demo),
    ("cli.cmd_discover", cmd_discover),
    ("cli.cmd_discover_tr", cmd_discover_tr),
    ("cli.cmd_eval", cmd_eval),
    ("cli.cmd_explain", cmd_explain),
    ("cli.cmd_export", cmd_export),
    ("cli.cmd_index", cmd_index),
    ("cli.cmd_interop", cmd_interop),
    ("cli.cmd_knowledge", cmd_knowledge),
    ("cli.cmd_mcp", cmd_mcp),
    ("cli.cmd_migrate", cmd_migrate),
    ("cli.cmd_pack", cmd_pack),
    ("cli.cmd_roles_plugins", cmd_roles_plugins),
    ("cli.cmd_stats", cmd_stats),
    ("cli.cmd_synthesis", cmd_synthesis),
    ("cli.cmd_verify", cmd_verify),
    ("cli.cmd_workspace", cmd_workspace),
)

LAZY_3_CMD_MODULES: tuple[tuple[str, Any, str, tuple[str, ...]], ...] = (
    (
        "cli.cmd_appraisal",
        cmd_appraisal,
        "appraisal",
        (
            "handle_appraisal_record",
            "handle_appraisal_list",
            "handle_appraisal_grade",
            "handle_appraisal_plot",
        ),
    ),
    (
        "cli.cmd_ingest",
        cmd_ingest,
        "ingest",
        ("handle_ingest_pdf", "handle_ingest_jats", "handle_ingest_draft"),
    ),
    (
        "cli.cmd_screen",
        cmd_screen,
        "screen",
        (
            "handle_screen_init_rubric",
            "handle_screen_prepare",
            "handle_screen_record",
            "handle_screen_resolve",
            "handle_screen_stats",
        ),
    ),
)

EXT_5_CLI_MODULES: tuple[tuple[str, Any, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "cli.ext_audit_citation_context",
        ext_audit_citation_context,
        ("prepare-citation-context", "record-citation-context"),
        ("handle_audit_prepare_citation_context", "handle_audit_record_citation_context"),
    ),
    (
        "cli.ext_check_drift",
        ext_check_drift,
        ("claim-drift",),
        ("handle_check_claim_drift",),
    ),
    (
        "cli.ext_check_living",
        ext_check_living,
        ("living-watch",),
        ("handle_check_living_watch",),
    ),
    (
        "cli.ext_check_stats",
        ext_check_stats,
        ("stats-integrity",),
        ("handle_check_stats_integrity",),
    ),
    (
        "cli.ext_export_prisma",
        ext_export_prisma,
        ("prisma-flow",),
        ("handle_export_prisma_flow",),
    ),
)


# ---------------------------------------------------------------------------
# Shared Deterministic Helpers
# ---------------------------------------------------------------------------


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    assert captured.out.strip(), f"Empty stdout for argv={argv!r}; stderr={captured.err!r}"
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _crossref_payload(
    *,
    doi: str,
    title: str,
    year: int,
    family: str,
    given: str,
    venue: str,
    abstract: str,
) -> dict[str, Any]:
    return {
        "message": {
            "DOI": doi,
            "type": "journal-article",
            "title": [title],
            "author": [{"family": family, "given": given}],
            "published-print": {"date-parts": [[year]]},
            "container-title": [venue],
            "volume": "12",
            "issue": "3",
            "page": "45-62",
            "URL": f"https://doi.org/{doi}",
            "abstract": f"<jats:p>{abstract}</jats:p>",
        }
    }


def _build_jats_xml(*, doi: str, title: str, quote_text: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<article article-type="research-article">\n'
        "  <front>\n"
        "    <journal-meta>\n"
        "      <journal-title-group>\n"
        "        <journal-title>Journal of Deterministic Evidence</journal-title>\n"
        "      </journal-title-group>\n"
        "    </journal-meta>\n"
        "    <article-meta>\n"
        f'      <article-id pub-id-type="doi">{doi}</article-id>\n'
        f"      <title-group><article-title>{title}</article-title></title-group>\n"
        '      <pub-date pub-type="epub"><year>2025</year></pub-date>\n'
        f'      <abstract id="abs-1"><p>{quote_text}</p></abstract>\n'
        "    </article-meta>\n"
        "  </front>\n"
        "  <body>\n"
        '    <sec id="sec-results">\n'
        "      <title>Results</title>\n"
        f"      <p>{quote_text}</p>\n"
        "    </sec>\n"
        "  </body>\n"
        "</article>\n"
    )


def _seed_verified_workspace(tmp_path: Path, name: str = "ws-seeded") -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / name,
        pack_id="journal-article",
        locale="en",
        title="Master UX Test Workspace",
    )
    src = SourceRecord(
        source_id="src-ux-0001",
        citekey="Yilmaz2025",
        csl=CslItem(
            id="Yilmaz2025",
            type="article-journal",
            title="Deterministic Evidence Verification in Academic Workflows",
            author=[CslAuthor(family="Yılmaz", given="Deniz")],
            issued=CslIssued(date_parts=[[2025]]),
            container_title="Journal of Empirical Audits",
            DOI="10.1000/ux.2025.001",
        ),
        identifiers=SourceIdentifiers(doi="10.1000/ux.2025.001"),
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
        evidence_id="ev-ux-0001",
        source_id="src-ux-0001",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="finding",
        verbatim_quote="Deterministic checks reduced citation drift by 38% across cohorts.",
        anchor=SourceSpan(
            parser_engine="pypdfium2",
            doc_sha256=SAMPLE_SHA,
            page_no=1,
            charspan=(0, 64),
            anchor_status="exact_match",
        ),
        anchor_verified=True,
        data_origin="literature_extracted",
    )
    write_jsonl(ws.evidence_path, [ev])
    clm = ClaimRecord(
        claim_id="clm-ux-0001",
        statement="Deterministic checks reduced citation drift by 38% across cohorts.",
        modality="descriptive",
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        evidence_links=[EvidenceLink(evidence_id="ev-ux-0001", relation="supports")],
        entailment=ClaimEntailment(
            status=EntailmentStatus.SUPPORTED,
            deterministic_numbers_ok=True,
            tier_overclaim_ok=True,
            rationale="Direct verbatim match from L1 verified full text.",
            verifier_model="haiku",
        ),
    )
    write_jsonl(ws.claims_path, [clm])
    record_event(
        ws,
        activity_type="source_verify",
        tool_name="ri verify catalog",
        summary_note="Verified UX workspace catalog cleanly.",
    )
    return ws


def _install_mock_pack_runner(monkeypatch: pytest.MonkeyPatch, *, ok: bool = True) -> None:
    import research_intel.packs  # noqa: F401

    runner_mod = types.ModuleType("research_intel.packs.runner")

    def _validate_active_pack(
        ws: Workspace, *, stage: str | None = None, strict: bool = False
    ) -> dict[str, Any]:
        pack_id = ws.load_config().active_pack.pack_id
        return {
            "ok": ok,
            "pack_id": pack_id,
            "errors": [] if ok else ["mock pack error"],
            "warnings": [],
            "checks": {"stage": stage, "strict": strict},
        }

    runner_mod.validate_active_pack = _validate_active_pack  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "research_intel.packs.runner", runner_mod)


# ---------------------------------------------------------------------------
# 1. C4 — Full Bilingual End-to-End Lifecycles (locale="tr" AND locale="en")
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("locale", ["tr", "en"])
def test_c4_bilingual_full_e2e_lifecycle(
    locale: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)

    is_tr = locale == "tr"
    ws_dir = tmp_path / f"e2e-lifecycle-{locale}"
    study_title = (
        "Türkçe Sistematik Derleme ve Kanıt Doğrulama Çalışması"
        if is_tr
        else "Systematic Evidence Verification and Meta-Analysis Review"
    )

    # 1. `ri init --with-templates`
    rc_init, rep_init = _run_cli_json(
        capsys,
        [
            "init",
            str(ws_dir),
            "--pack",
            "literature-review",
            "--locale",
            locale,
            "--title",
            study_title,
            "--with-templates",
            "--json",
        ],
    )
    assert rc_init == int(ExitCode.OK), rep_init
    assert rep_init["ok"] is True
    assert rep_init["locale"] == locale
    assert rep_init["capability_gates"]["CG1_WORKSPACE_VALID"] == "passed"
    ws = Workspace.open(ws_dir)

    # Verify localized starter templates were materialized
    sys_rev_draft = ws.outputs_dir / "drafts" / "systematic-review.md"
    assert sys_rev_draft.is_file()
    expected_tpl_src = (
        REPO_ROOT
        / "packs"
        / "literature-review"
        / "templates"
        / ("systematic-review.tr.md" if is_tr else "systematic-review.md")
    )
    assert sys_rev_draft.read_bytes() == expected_tpl_src.read_bytes()

    # 2. `ri discover import` (BibTeX with 3 entries)
    doi_1 = f"10.1000/e2e.{locale}.001"
    doi_2 = f"10.1000/e2e.{locale}.002"
    doi_3 = f"10.1000/e2e.{locale}.003"
    t1 = (
        "İstanbul Okullarında Öğrenme Güçlüğü Müdahale Çalışması"
        if is_tr
        else "Structured Evidence Grounding in Randomized Trials"
    )
    t2 = (
        "Çok Merkezli Eğitim Değerlendirmesinde Tutarlılık Analizi"
        if is_tr
        else "Multicenter Reproducibility Audit Across Clinical Cohorts"
    )
    t3 = "Kapsam Dışı Jeoloji Saha Raporu" if is_tr else "Off-Topic Geological Survey Field Report"
    bib_file = tmp_path / f"sources_{locale}.bib"
    write_text_utf8(
        bib_file,
        f"@article{{Yilmaz2025,\n"
        f"  title={{{t1}}},\n"
        f"  author={{Yılmaz, Ayşe}},\n"
        f"  year={{2025}},\n"
        f"  journal={{Journal of Empirical Evidence}},\n"
        f"  doi={{{doi_1}}},\n"
        f"  abstract={{Randomized intervention improved grounding accuracy by 24 percent.}}\n"
        f"}}\n\n"
        f"@article{{Demir2024,\n"
        f"  title={{{t2}}},\n"
        f"  author={{Demir, Kerem}},\n"
        f"  year={{2024}},\n"
        f"  journal={{Review Methodology Quarterly}},\n"
        f"  doi={{{doi_2}}},\n"
        f"  abstract={{Multicenter audit observed moderate effect with 18 percent reduction.}}\n"
        f"}}\n\n"
        f"@article{{Kaya2023,\n"
        f"  title={{{t3}}},\n"
        f"  author={{Kaya, Burak}},\n"
        f"  year={{2023}},\n"
        f"  journal={{Earth Sciences Bulletin}},\n"
        f"  doi={{{doi_3}}},\n"
        f"  abstract={{Mineral composition across granite strata.}}\n"
        f"}}\n",
    )
    rc_imp, rep_imp = _run_cli_json(
        capsys,
        [
            "discover",
            "import",
            "--input",
            str(bib_file),
            "--format",
            "bibtex",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_imp == int(ExitCode.OK), rep_imp
    assert rep_imp["data"]["imported_count"] == 3

    # 3. Offline `ri verify catalog` via mocked Crossref + Europe PMC (zero live network!)
    cr_map = {
        doi_1: _crossref_payload(
            doi=doi_1,
            title=t1,
            year=2025,
            family="Yılmaz",
            given="Ayşe",
            venue="Journal of Empirical Evidence",
            abstract="Randomized intervention improved grounding accuracy by 24 percent.",
        ),
        doi_2: _crossref_payload(
            doi=doi_2,
            title=t2,
            year=2024,
            family="Demir",
            given="Kerem",
            venue="Review Methodology Quarterly",
            abstract="Multicenter audit observed moderate effect with 18 percent reduction.",
        ),
        doi_3: _crossref_payload(
            doi=doi_3,
            title=t3,
            year=2023,
            family="Kaya",
            given="Burak",
            venue="Earth Sciences Bulletin",
            abstract="Mineral composition across granite strata.",
        ),
    }

    def _crossref_handler(request: httpx.Request) -> httpx.Response:
        raw_path = str(request.url.path)
        for d, body in cr_map.items():
            if d in raw_path or d.replace("/", "%2F") in raw_path:
                return httpx.Response(200, json=body)
        return httpx.Response(404, json={"status": "not-found"})

    def _openalex_payload(
        doi: str, title: str, year: int, author_name: str, venue: str
    ) -> dict[str, Any]:
        return {
            "id": f"https://openalex.org/W{abs(hash(doi)) % 10**9}",
            "doi": f"https://doi.org/{doi}",
            "title": title,
            "publication_year": year,
            "type": "article",
            "is_retracted": False,
            "authorships": [{"author": {"display_name": author_name}}],
            "primary_location": {
                "source": {"display_name": venue, "type": "journal"},
                "version": "publishedVersion",
            },
            "locations": [
                {
                    "source": {"display_name": venue, "type": "journal"},
                    "version": "publishedVersion",
                }
            ],
            "ids": {"doi": f"https://doi.org/{doi}"},
        }

    oa_map = {
        doi_1: _openalex_payload(doi_1, t1, 2025, "Ayşe Yılmaz", "Journal of Empirical Evidence"),
        doi_2: _openalex_payload(doi_2, t2, 2024, "Kerem Demir", "Review Methodology Quarterly"),
        doi_3: _openalex_payload(doi_3, t3, 2023, "Burak Kaya", "Earth Sciences Bulletin"),
    }

    def _openalex_handler(request: httpx.Request) -> httpx.Response:
        raw_url = str(request.url)
        for d, body in oa_map.items():
            if d in raw_url or d.replace("/", "%2F") in raw_url:
                return httpx.Response(200, json=body)
        return httpx.Response(404, json={"error": "not-found"})

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as mock:
        cr_route = mock.route(host="api.crossref.org").mock(side_effect=_crossref_handler)
        mock.route(host="doi.org").mock(
            return_value=httpx.Response(200, json={"responseCode": 1, "values": []})
        )
        mock.route(host="www.ebi.ac.uk").mock(
            return_value=httpx.Response(200, json={"resultList": {"result": []}})
        )
        mock.route(host="api.openalex.org").mock(side_effect=_openalex_handler)
        rc_ver, rep_ver = _run_cli_json(
            capsys,
            ["verify", "catalog", "--recheck", "--workspace", str(ws.root), "--json"],
        )
    assert cr_route.called
    assert rc_ver == int(ExitCode.OK), rep_ver
    catalog = ws.load_catalog()
    by_doi = {s.identifiers.doi: s for s in catalog.sources}
    src1, src2, src3 = by_doi[doi_1], by_doi[doi_2], by_doi[doi_3]
    assert src1.verification.status == VerificationStatus.VERIFIED
    assert src2.verification.status == VerificationStatus.VERIFIED
    assert src3.verification.status == VerificationStatus.VERIFIED

    # 4. PRISMA Screening: `init-rubric` -> `prepare --prioritize` -> `record` (A & B) -> `stats`
    rubric_file = tmp_path / f"rubric_{locale}.json"
    write_json(
        rubric_file,
        {
            "rubric_id": f"prisma-e2e-{locale}",
            "rubric_version": "1.0.0",
            "framework": "PICO",
            "research_question": (
                "Yapılandırılmış kanıt doğrulama hata oranını azaltır mı?"
                if is_tr
                else "Does structured evidence grounding reduce citation errors?"
            ),
            "criteria": [
                {
                    "criterion_id": "pop-empirical",
                    "element": "Population",
                    "include": "Peer-reviewed empirical intervention or audit studies.",
                    "exclude": "Non-empirical or geological surveys.",
                    "exclusion_reason_code": "wrong_population_sample",
                },
                {
                    "criterion_id": "int-grounding",
                    "element": "Intervention",
                    "include": "Evidence grounding or consistency verification.",
                    "exclude": "Unrelated topic.",
                    "exclusion_reason_code": "wrong_intervention_phenomenon",
                },
            ],
        },
    )
    rc_rub, rep_rub = _run_cli_json(
        capsys,
        [
            "screen",
            "init-rubric",
            "--input",
            str(rubric_file),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_rub == int(ExitCode.OK), rep_rub

    rc_pa, rep_pa = _run_cli_json(
        capsys,
        [
            "screen",
            "prepare",
            "--stage",
            "title_abstract",
            "--slot",
            "a",
            "--prioritize",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    rc_pb, rep_pb = _run_cli_json(
        capsys,
        [
            "screen",
            "prepare",
            "--stage",
            "title_abstract",
            "--slot",
            "b",
            "--prioritize",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_pa == int(ExitCode.OK) and rc_pb == int(ExitCode.OK)
    batch_id = rep_pa["data"]["batch_id"]
    assert rep_pb["data"]["batch_id"] == batch_id

    for slot, sha_val, reviewer in (
        ("a", rep_pa["data"]["batch_sha256"], "reviewer-a"),
        ("b", rep_pb["data"]["batch_sha256"], "reviewer-b"),
    ):
        votes_path = tmp_path / f"votes_{locale}_{slot}.json"
        write_json(
            votes_path,
            {
                "batch_id": batch_id,
                "slot": slot,
                "batch_sha256": sha_val,
                "screener_id": reviewer,
                "screener_kind": "human",
                "votes": [
                    {"source_id": src1.source_id, "decision": "include"},
                    {"source_id": src2.source_id, "decision": "include"},
                    {
                        "source_id": src3.source_id,
                        "decision": "exclude",
                        "exclusion_reason": "wrong_population_sample",
                    },
                ],
            },
        )
        rc_rec, rep_rec = _run_cli_json(
            capsys,
            [
                "screen",
                "record",
                "--input",
                str(votes_path),
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert rc_rec == int(ExitCode.OK), rep_rec

    rc_st, rep_st = _run_cli_json(
        capsys,
        [
            "screen",
            "stats",
            "--stage",
            "title_abstract",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_st == int(ExitCode.OK), rep_st
    assert rep_st["data"]["stages"]["title_abstract"]["final_included"] == 2
    assert rep_st["data"]["stages"]["title_abstract"]["final_excluded"] == 1

    # 5. `ri ingest jats` -> `doc.json` & upgrades source 1 to L1_FULLTEXT_SPAN
    quote_l1 = (
        "Yapılandırılmış doğrulama hatayı %24 oranında azaltmıştır (n = 120)."
        if is_tr
        else "Structured grounding reduced citation error rates by 24% (n = 120)."
    )
    jats_path = tmp_path / f"paper1_{locale}.xml"
    write_text_utf8(jats_path, _build_jats_xml(doi=doi_1, title=t1, quote_text=quote_l1))
    doc_out = ws.research_dir / f"doc_{locale}.json"
    rc_jats, rep_jats = _run_cli_json(
        capsys,
        [
            "ingest",
            "jats",
            str(jats_path),
            "--source-id",
            src1.source_id,
            "--out",
            str(doc_out),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_jats == int(ExitCode.OK), rep_jats
    assert doc_out.is_file()

    # 6. `ri evidence add --doc <doc.json>` (L1) + L2 abstract evidence for src2
    ev1_in = tmp_path / f"ev1_{locale}.json"
    write_json(
        ev1_in,
        {
            "evidence_id": f"ev-{locale}-0001",
            "source_id": src1.source_id,
            "evidence_tier": "L1_FULLTEXT_SPAN",
            "kind": "finding",
            "verbatim_quote": quote_l1,
            "anchor": {"parser_engine": "jats_xml", "section_path": "Results"},
        },
    )
    rc_ev1, rep_ev1 = _run_cli_json(
        capsys,
        [
            "evidence",
            "add",
            "--input",
            str(ev1_in),
            "--doc",
            str(doc_out),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_ev1 == int(ExitCode.OK), rep_ev1
    assert rep_ev1["data"]["evidence"][0]["anchor_verified"] is True

    ev2_in = tmp_path / f"ev2_{locale}.json"
    write_json(
        ev2_in,
        {
            "evidence_id": f"ev-{locale}-0002",
            "source_id": src2.source_id,
            "evidence_tier": "L2_ABSTRACT_ONLY",
            "kind": "finding",
            "verbatim_quote": (
                "Multicenter audit observed moderate effect with 18 percent reduction."
            ),
            "anchor": {"parser_engine": "api_abstract", "anchor_status": "abstract_matched"},
            "anchor_verified": True,
        },
    )
    rc_ev2, rep_ev2 = _run_cli_json(
        capsys,
        [
            "evidence",
            "add",
            "--input",
            str(ev2_in),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_ev2 == int(ExitCode.OK), rep_ev2

    # 7. `ri appraisal record` (RoB 2) + `ri appraisal grade` (GRADE SoF TR/EN)
    rob2_in = tmp_path / f"rob2_{locale}.json"
    write_json(
        rob2_in,
        {
            "records": [
                {
                    "source_id": src1.source_id,
                    "tool": "rob2",
                    "domains": {"D1": "low", "D2": "low", "D3": "low", "D4": "low", "D5": "low"},
                },
                {
                    "source_id": src2.source_id,
                    "tool": "rob2",
                    "domains": {
                        "D1": "some_concerns",
                        "D2": "low",
                        "D3": "low",
                        "D4": "low",
                        "D5": "low",
                    },
                },
            ]
        },
    )
    rc_apr, rep_apr = _run_cli_json(
        capsys,
        [
            "appraisal",
            "record",
            "--input",
            str(rob2_in),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_apr == int(ExitCode.OK), rep_apr
    assert rep_apr["data"]["recorded_count"] == 2

    # 8. `ri stats meta` (run before GRADE so GRADE can auto-seed from real meta_result!)
    meta_in = tmp_path / f"meta_{locale}.json"
    write_json(
        meta_in,
        {
            "measure": "smd",
            "studies": [
                {
                    "study_id": src1.source_id,
                    "m1": 86.0,
                    "sd1": 9.5,
                    "n1": 60,
                    "m2": 79.0,
                    "sd2": 10.2,
                    "n2": 60,
                },
                {
                    "study_id": src2.source_id,
                    "m1": 83.0,
                    "sd1": 10.0,
                    "n1": 55,
                    "m2": 78.5,
                    "sd2": 10.5,
                    "n2": 55,
                },
            ],
        },
    )
    rc_meta, rep_meta = _run_cli_json(
        capsys,
        [
            "stats",
            "meta",
            "--input",
            str(meta_in),
            "--estimator",
            "pm",
            "--ci",
            "mkh",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_meta == int(ExitCode.OK), rep_meta
    assert rep_meta["data"]["k"] == 2

    grade_in = tmp_path / f"grade_{locale}.json"
    sof_out = ws.outputs_dir / f"grade_sof_{locale}.md"
    write_json(
        grade_in,
        {
            "outcome_name": "Atıf hata azaltımı" if is_tr else "Citation error reduction",
            "study_design": "rct",
            "meta_result": rep_meta["data"],
            "population": "Akademik çalışmalar" if is_tr else "Academic studies",
        },
    )
    rc_gr, rep_gr = _run_cli_json(
        capsys,
        [
            "appraisal",
            "grade",
            "--input",
            str(grade_in),
            "--sof-out",
            str(sof_out),
            "--locale",
            locale,
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_gr == int(ExitCode.OK), rep_gr
    assert sof_out.is_file()
    sof_text = sof_out.read_text(encoding="utf-8")
    if is_tr:
        assert "## Bulgular Özeti Tablosu (GRADE)" in sof_text
    else:
        assert "## Summary of Findings (GRADE)" in sof_text

    # 9. `ri claim add` + Layer B entailment round-trip so CG4 passes
    clm1_id = f"clm-{locale}-0001"
    clm2_id = f"clm-{locale}-0002"
    for clm_id, ev_id, tier, stmt in (
        (
            clm1_id,
            f"ev-{locale}-0001",
            "L1_FULLTEXT_SPAN",
            (
                "Yapılandırılmış doğrulama hatayı %24 oranında azaltmıştır."
                if is_tr
                else "Structured grounding reduced citation error rates by 24%."
            ),
        ),
        (
            clm2_id,
            f"ev-{locale}-0002",
            "L2_ABSTRACT_ONLY",
            (
                "Özet düzeyinde çok merkezli çalışmada %18 azalma gözlenmiştir."
                if is_tr
                else "Abstract-level multicenter audit reported an 18% reduction."
            ),
        ),
    ):
        clm_file = tmp_path / f"{clm_id}.json"
        write_json(
            clm_file,
            {
                "claim_id": clm_id,
                "statement": stmt,
                "modality": "descriptive",
                "strongest_evidence_tier": tier,
                "evidence_links": [{"evidence_id": ev_id, "relation": "supports"}],
            },
        )
        rc_clm, rep_clm = _run_cli_json(
            capsys,
            [
                "claim",
                "add",
                "--input",
                str(clm_file),
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert rc_clm == int(ExitCode.OK), rep_clm

    rc_pe, rep_pe = _run_cli_json(
        capsys,
        ["audit", "prepare-entailment", "--workspace", str(ws.root), "--json"],
    )
    assert rc_pe == int(ExitCode.OK), rep_pe
    ent_verdict = tmp_path / f"ent_{locale}.json"
    write_json(
        ent_verdict,
        {
            "batch_id": rep_pe["data"]["batch_id"],
            "batch_sha256": rep_pe["data"]["batch_sha256"],
            "verifier_model": "haiku",
            "decisions": [
                {
                    "claim_id": clm1_id,
                    "verdict": "SUPPORTED",
                    "rationale": "Exact match against verified L1 JATS full-text span.",
                },
                {
                    "claim_id": clm2_id,
                    "verdict": "SUPPORTED",
                    "rationale": "Scoped accurately to L2 abstract-only evidence.",
                },
            ],
        },
    )
    rc_re, rep_re = _run_cli_json(
        capsys,
        [
            "audit",
            "record-entailment",
            "--input",
            str(ent_verdict),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_re == int(ExitCode.OK), rep_re

    # 10. `ri synthesis validate` + `ri synthesis analyze`
    graph_in = tmp_path / f"graph_{locale}.json"
    write_json(
        graph_in,
        {
            "schema_version": SCHEMA_VERSION,
            "themes": [
                {
                    "theme_id": "thm-grounding",
                    "title": "Kanıt Doğrulama Etkisi" if is_tr else "Evidence Grounding Effect",
                    "summary": "Consistent error reduction across studies.",
                    "claim_ids": [clm1_id, clm2_id],
                    "evidence_ids": [f"ev-{locale}-0001", f"ev-{locale}-0002"],
                }
            ],
            "edges": [
                {
                    "edge_id": "edge-001",
                    "from_id": f"ev-{locale}-0001",
                    "to_id": clm1_id,
                    "relation": "SUPPORTS",
                    "reason": "L1 JATS full-text finding supports primary claim.",
                    "evidence_ids": [f"ev-{locale}-0001"],
                },
                {
                    "edge_id": "edge-002",
                    "from_id": clm2_id,
                    "to_id": clm1_id,
                    "relation": "QUALIFIES",
                    "reason": "Multicenter abstract sample reports smaller effect.",
                    "difference_axis": "sample",
                    "evidence_ids": [f"ev-{locale}-0002"],
                },
            ],
            "gaps": [
                {
                    "gap_id": "gap-001",
                    "statement": "Longitudinal follow-up beyond 12 months remains sparse.",
                    "supporting_evidence_ids": [f"ev-{locale}-0002"],
                    "priority": "high",
                }
            ],
        },
    )
    rc_sv, rep_sv = _run_cli_json(
        capsys,
        [
            "synthesis",
            "validate",
            "--input",
            str(graph_in),
            "--locale",
            locale,
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_sv == int(ExitCode.OK), rep_sv
    rc_sa, rep_sa = _run_cli_json(
        capsys,
        ["synthesis", "analyze", "--workspace", str(ws.root), "--json"],
    )
    assert rc_sa == int(ExitCode.OK), rep_sa
    assert "summary" in rep_sa["data"]
    assert "retraction_spof_leaderboard" in rep_sa["data"]

    # Replace starter template placeholders with grounded review drafts before `ri check all`
    clean_draft_body = (
        f"# {study_title}\n\n"
        "## Özet\n\n"
        f"Bu sistematik derleme [@{src1.citekey}; @{src2.citekey}] çalışmalarını sentezler.\n"
        if is_tr
        else f"# {study_title}\n\n"
        "## Abstract\n\n"
        f"This systematic review synthesizes [@{src1.citekey}; @{src2.citekey}].\n"
    )
    for tpl_draft in (ws.outputs_dir / "drafts").glob("*.md"):
        write_text_utf8(tpl_draft, clean_draft_body)

    # 11. `ri check all` (100% offline deterministic check suite)
    rc_all, rep_all = _run_cli_json(
        capsys,
        ["check", "all", "--workspace", str(ws.root), "--json"],
    )
    assert rc_all in (int(ExitCode.OK), int(ExitCode.GATE_BLOCKED))
    gates = rep_all["capability_gates"]
    assert gates["CG1_WORKSPACE_VALID"] == "passed", rep_all["data"]["gates"]
    assert gates["CG2_SOURCES_VERIFIED"] == "passed", rep_all["data"]["gates"]
    assert gates["CG3_EVIDENCE_LINKED"] == "passed", rep_all["data"]["gates"]
    assert gates["CG4_CLAIMS_AUDITED"] == "passed", rep_all["data"]["gates"]["CG4_CLAIMS_AUDITED"]
    # Check exports before asserting provenance chain so every pipeline stage is exercised
    bib_out = ws.outputs_dir / f"refs_{locale}.bib"
    rc_bib, rep_bib = _run_cli_json(
        capsys,
        ["export", "bib", "--out", str(bib_out), "--workspace", str(ws.root), "--json"],
    )
    assert rc_bib == int(ExitCode.OK), rep_bib
    assert bib_out.is_file() and "@article{" in bib_out.read_text(encoding="utf-8")

    prisma_stem = ws.outputs_dir / f"prisma_flow_{locale}"
    rc_pf, rep_pf = _run_cli_json(
        capsys,
        [
            "export",
            "prisma-flow",
            "--format",
            "both",
            "--locale",
            locale,
            "--out",
            str(prisma_stem),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_pf == int(ExitCode.OK), rep_pf
    assert rep_pf["data"]["mermaid"] and rep_pf["data"]["svg"]
    out_paths = rep_pf["data"]["output_paths"]
    assert isinstance(out_paths, dict) and out_paths
    for p_str in out_paths.values():
        assert Path(p_str).is_file()

    ai_out = ws.outputs_dir / f"ai_disclosure_{locale}.md"
    rc_ai, rep_ai = _run_cli_json(
        capsys,
        [
            "export",
            "ai-disclosure",
            "--out",
            str(ai_out),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_ai == int(ExitCode.OK), rep_ai
    assert ai_out.is_file() and ai_out.stat().st_size > 20

    clean_md = ws.outputs_dir / "drafts" / f"clean_report_{locale}.md"
    write_text_utf8(
        clean_md,
        (
            f"# {study_title}\n\n"
            "## Özet\n\n"
            f"Bu sistematik derleme [@{src1.citekey}; @{src2.citekey}] çalışmalarını sentezler.\n"
            if is_tr
            else f"# {study_title}\n\n"
            "## Abstract\n\n"
            f"This systematic review synthesizes [@{src1.citekey}; @{src2.citekey}].\n"
        ),
    )
    docx_out = ws.outputs_dir / f"report_{locale}.docx"
    rc_docx, rep_docx = _run_cli_json(
        capsys,
        [
            "export",
            "docx",
            str(clean_md),
            str(docx_out),
            "--locale",
            locale,
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_docx == int(ExitCode.OK), rep_docx
    assert docx_out.is_file() and docx_out.stat().st_size > 0
    doc_loaded = Document(str(docx_out))
    assert any(study_title in p.text for p in doc_loaded.paragraphs)

    # Strict provenance hash-chain integrity across the full E2E lifecycle (catches store.py bug!)
    assert rep_all["data"]["provenance_chain"]["ok"] is True, rep_all["data"]["provenance_chain"]
    assert verify_provenance_chain(ws)["ok"] is True


def _seed_custom_declarative_pack(ws: Workspace, pack_id: str = "custom-lab-pack") -> Path:
    pack_dir = ws.research_dir / "packs" / pack_id
    rules_path = pack_dir / "rules" / "lab-rules.json"
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(
        rules_path,
        {
            "document_candidates": ["outputs/drafts/lab-report.md"],
            "require_document": True,
            "required_sections": [
                {"id": "abstract", "aliases": ["abstract", "ozet"], "min_words": 8},
                {"id": "methods", "aliases": ["methods", "yontem"], "min_words": 8},
            ],
            "forbidden_patterns": [
                {"id": "no-todo", "pattern": r"\bTODO\b", "message": "Remove TODO markers."}
            ],
            "required_patterns": [
                {"id": "ethics-code", "pattern": r"IRB-\d{4}-\d{2}", "min_matches": 1}
            ],
            "source_checks": {"min_verified_sources": 1},
        },
        indent=2,
    )
    rules_sha = sha256_file(rules_path)
    write_json(
        pack_dir / "pack.json",
        {
            "schema_version": SCHEMA_VERSION,
            "pack_id": pack_id,
            "display_name": "Custom Lab Declarative Pack",
            "version": "1.0.0",
            "engine_compat": ">=2.0.0",
            "supported_locales": ["tr", "en"],
            "default_rules": "rules/lab-rules.json",
            "rules_catalog": [
                {"id": "lab-rules", "path": "rules/lab-rules.json", "sha256": rules_sha}
            ],
            "workflow_stages": {
                "mode": "linear",
                "stages": [
                    {
                        "id": "submission",
                        "title": "Submission",
                        "required_capability_gates": [
                            "CG1_WORKSPACE_VALID",
                            "CG5_PACK_VALIDATED",
                        ],
                    }
                ],
            },
            "validators": [
                {
                    "id": "lab-declarative",
                    "entry_point": "research_intel.packs.declarative:validate_declarative_pack",
                    "gate": "CG5_PACK_VALIDATED",
                    "fail_closed": True,
                }
            ],
        },
        indent=2,
    )
    return pack_dir


def test_c4_custom_declarative_user_pack_e2e_from_cwd(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom declarative user pack under `.research/packs/` works E2E inside workspace CWD."""
    ws = _seed_verified_workspace(tmp_path, name="ws-custom-pack-cwd")
    _seed_custom_declarative_pack(ws, pack_id="custom-lab-pack")
    monkeypatch.chdir(ws.root)

    rc_val, rep_val = _run_cli_json(capsys, ["pack", "validate", "custom-lab-pack", "--json"])
    assert rc_val == int(ExitCode.OK), rep_val
    assert rep_val["ok"] is True

    rc_en, rep_en = _run_cli_json(capsys, ["pack", "enable", "custom-lab-pack", "--json"])
    assert rc_en == int(ExitCode.OK), rep_en

    # Violating draft (contains TODO, lacks IRB code) -> fail-closed Exit 4
    draft_path = ws.outputs_dir / "drafts" / "lab-report.md"
    write_text_utf8(
        draft_path,
        "## Abstract\nTODO complete summary of this reproducible evaluation study soon.\n\n"
        "## Methods\nWe applied deterministic verification pipelines across verified records.\n",
    )
    rc_bad, rep_bad = _run_cli_json(capsys, ["pack", "check", "--strict", "--json"])
    assert rc_bad == int(ExitCode.GATE_BLOCKED), rep_bad
    assert rep_bad["ok"] is False

    # Compliant draft -> Exit 0
    write_text_utf8(
        draft_path,
        "## Abstract\nThis empirical lab report evaluates deterministic verification across "
        "verified academic records cleanly.\n\n"
        "## Methods\nStudy protocol IRB-2026-07 applied reproducible deterministic checks "
        "with verified source citations [@Yilmaz2025].\n",
    )
    rc_ok, rep_ok = _run_cli_json(capsys, ["pack", "check", "--strict", "--json"])
    assert rc_ok == int(ExitCode.OK), rep_ok
    assert rep_ok["ok"] is True


def test_c4_custom_declarative_user_pack_via_explicit_workspace_flag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit `--workspace <ws>` MUST resolve workspace-local `.research/packs/` custom packs."""
    ws = _seed_verified_workspace(tmp_path, name="ws-custom-pack-flag")
    _seed_custom_declarative_pack(ws, pack_id="custom-lab-pack")
    outside_dir = tmp_path / "outside-cwd"
    outside_dir.mkdir()
    monkeypatch.chdir(outside_dir)

    rc_val, rep_val = _run_cli_json(
        capsys,
        ["pack", "validate", "custom-lab-pack", "--workspace", str(ws.root), "--json"],
    )
    assert rc_val == int(ExitCode.OK), rep_val
    assert rep_val["ok"] is True

    rc_en, rep_en = _run_cli_json(
        capsys,
        ["pack", "enable", "custom-lab-pack", "--workspace", str(ws.root), "--json"],
    )
    assert rc_en == int(ExitCode.OK), rep_en

    draft_path = ws.outputs_dir / "drafts" / "lab-report.md"
    write_text_utf8(
        draft_path,
        "## Abstract\nThis empirical lab report evaluates deterministic verification across "
        "verified academic records cleanly.\n\n"
        "## Methods\nStudy protocol IRB-2026-07 applied reproducible deterministic checks "
        "with verified source citations [@Yilmaz2025].\n",
    )
    rc_ok, rep_ok = _run_cli_json(
        capsys,
        ["pack", "check", "--strict", "--workspace", str(ws.root), "--json"],
    )
    assert rc_ok == int(ExitCode.OK), rep_ok


def test_c4_turkish_template_resolution_journal_thesis_grant(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `.tr.md` vs `.md` template resolution for journal-article, thesis, grant-proposal."""
    pack_templates: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("journal-article", ("imrad-manuscript.md", "response-to-reviewers.md")),
        ("thesis", ("thesis-outline.md",)),
        ("grant-proposal", ("grant-proposal.md",)),
    )
    for pack_id, filenames in pack_templates:
        tr_dir = tmp_path / f"tpl-{pack_id}-tr"
        en_dir = tmp_path / f"tpl-{pack_id}-en"
        rc_t, _ = _run_cli_json(
            capsys,
            [
                "init",
                str(tr_dir),
                "--pack",
                pack_id,
                "--locale",
                "tr",
                "--with-templates",
                "--json",
            ],
        )
        rc_e, _ = _run_cli_json(
            capsys,
            [
                "init",
                str(en_dir),
                "--pack",
                pack_id,
                "--locale",
                "en",
                "--with-templates",
                "--json",
            ],
        )
        assert rc_t == int(ExitCode.OK) and rc_e == int(ExitCode.OK)
        for fname in filenames:
            stem = Path(fname).stem
            tr_src = REPO_ROOT / "packs" / pack_id / "templates" / f"{stem}.tr.md"
            en_src = REPO_ROOT / "packs" / pack_id / "templates" / fname
            assert tr_src.is_file() and en_src.is_file()
            tr_copied = tr_dir / "outputs" / "drafts" / fname
            en_copied = en_dir / "outputs" / "drafts" / fname
            assert tr_copied.is_file() and en_copied.is_file()
            assert tr_copied.read_bytes() == tr_src.read_bytes()
            assert en_copied.read_bytes() == en_src.read_bytes()
            assert tr_copied.read_bytes() != en_copied.read_bytes()


# ---------------------------------------------------------------------------
# 2. C5 — Full Live CLI Parser Introspection, Flag-Hoisting, Completion, Cache & G2
# ---------------------------------------------------------------------------


def test_c5_live_cli_parser_introspection_help_and_value_taking_options_zero_drift(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root_parser = build_parser(eager=True)

    all_nodes: list[tuple[str, ...]] = []
    leaves: list[tuple[tuple[str, ...], argparse.ArgumentParser, str]] = []
    value_opts_by_path: dict[str, set[tuple[str, ...]]] = {}
    bool_opts_by_path: dict[str, set[tuple[str, ...]]] = {}

    def _walk(
        parser: argparse.ArgumentParser,
        path: tuple[str, ...],
        choice_help: str,
    ) -> None:
        all_nodes.append(path)
        for action in parser._actions:
            if not action.option_strings:
                continue
            takes_val = _action_takes_value(action)
            for opt in action.option_strings:
                if opt in ("-h", "--help", "-V", "--version"):
                    continue
                if takes_val:
                    value_opts_by_path.setdefault(opt, set()).add(path)
                else:
                    bool_opts_by_path.setdefault(opt, set()).add(path)

        sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        if not sub_actions:
            leaves.append((path, parser, choice_help))
            return

        for sa in sub_actions:
            help_by_id: dict[int, str] = {}
            for ca in getattr(sa, "_choices_actions", []):
                target = sa.choices.get(ca.dest)
                if target is not None and ca.help:
                    help_by_id[id(target)] = str(ca.help)
            for name, subp in sa.choices.items():
                resolved_help = help_by_id.get(id(subp), "") or (subp.description or "")
                _walk(subp, path + (name,), resolved_help)

    _walk(root_parser, (), root_parser.description or "")

    # Expect 120+ total parser nodes and 100+ leaf subcommands
    assert len(all_nodes) >= 120, f"Unexpectedly few CLI nodes: {len(all_nodes)}"
    assert len(leaves) >= 105, f"Unexpectedly few CLI leaf commands: {len(leaves)}"

    # Every leaf subcommand has non-empty help AND cleanly parses `--help` (SystemExit(0))
    for path, leaf_parser, help_text in leaves:
        assert help_text.strip(), f"Leaf command {' '.join(path)!r} has empty help text!"
        with pytest.raises(SystemExit) as exc_info:
            leaf_parser.parse_args(["--help"])
        assert exc_info.value.code == 0, f"--help failed on {' '.join(path)!r}"
        help_out = capsys.readouterr().out
        assert "usage:" in help_out.lower(), f"Missing usage output on {' '.join(path)!r}"

    # 100% parity between live parser value-taking options & cli/app.py static tables (ZERO drift!)
    live_value_opts = set(value_opts_by_path.keys())
    static_value_opts = set(_VALUE_TAKING_OPTIONS) | set(_COMMAND_SCOPED_VALUE_OPTIONS.keys())
    missing = sorted(live_value_opts - static_value_opts)
    stale = sorted(static_value_opts - live_value_opts)
    assert not missing, f"Flags missing from _VALUE_TAKING_OPTIONS: {missing}"
    assert not stale, f"Stale flags in _VALUE_TAKING_OPTIONS not found in parser: {stale}"

    # Polarity-colliding flags (value in one command, bool in another) live ONLY in scoped table
    collisions = sorted(set(value_opts_by_path) & set(bool_opts_by_path))
    assert set(collisions) == set(_COMMAND_SCOPED_VALUE_OPTIONS.keys())
    for opt in collisions:
        assert opt not in _VALUE_TAKING_OPTIONS
        assert value_opts_by_path[opt] == set(_COMMAND_SCOPED_VALUE_OPTIONS[opt])


def test_c5_flag_hoisting_stdin_exit_codes_completion_and_cache(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _seed_verified_workspace(tmp_path, name="ws-ux-flags")

    # 1. Global flag hoisting before vs after subcommands (identical JSON payloads)
    rc_before, rep_before = _run_cli_json(
        capsys, ["--json", "--workspace", str(ws.root), "--verbose", "status"]
    )
    rc_after, rep_after = _run_cli_json(
        capsys, ["status", "--workspace", str(ws.root), "--verbose", "--json"]
    )
    rc_eq, rep_eq = _run_cli_json(capsys, ["status", f"--workspace={ws.root}", "--json"])
    assert rc_before == rc_after == rc_eq == int(ExitCode.OK)
    assert rep_before["workspace_id"] == rep_after["workspace_id"] == rep_eq["workspace_id"]
    assert rep_before["data"] == rep_after["data"]

    # --quiet suppresses human-mode stdout on Exit 0
    rc_q = cli_main(["status", "--workspace", str(ws.root), "--quiet"])
    assert rc_q == int(ExitCode.OK)
    assert capsys.readouterr().out == ""

    # Option values matching global flags (e.g. `--title --json`) are never stolen
    hoisted = _hoist_global_flags(["init", "proj", "--title", "--json", "--quiet"])
    assert hoisted == ["--quiet", "init", "proj", "--title", "--json"]

    # 2. `--stdin` piping works cleanly
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"k": 18, "n": 20})))
    rc_stdin, rep_stdin = _run_cli_json(capsys, ["stats", "wilson", "--stdin", "--json"])
    assert rc_stdin == int(ExitCode.OK)
    assert rep_stdin["data"]["estimate"] == pytest.approx(0.9)

    # 3. Standard exit codes: 0 OK, 2 Usage/Schema, 4 Fail-Closed Integrity
    rc_usage1, rep_usage1 = _run_cli_json(capsys, ["status", "--nonexistent-flag-xyz", "--json"])
    assert rc_usage1 == int(ExitCode.USAGE_ERROR)
    assert rep_usage1["errors"][0]["code"] == "ARGPARSE_ERROR"

    rc_usage2, rep_usage2 = _run_cli_json(capsys, ["check", "--json"])
    assert rc_usage2 == int(ExitCode.USAGE_ERROR)
    assert rep_usage2["errors"][0]["code"] == "MISSING_SUBCOMMAND"

    # Inject retracted source to trigger Exit 4 fail-closed on CG2
    ws_blk = _seed_verified_workspace(tmp_path, name="ws-blk")
    cat = ws_blk.load_catalog()
    cat.sources[0].evidence_tier = EvidenceTier.RETRACTED_BLOCKED
    cat.sources[0].verification.retraction_status = "retracted"
    ws_blk.save_catalog(cat)
    rc_gate4, rep_gate4 = _run_cli_json(
        capsys,
        [
            "check",
            "gates",
            "--gate",
            "CG2_SOURCES_VERIFIED",
            "--workspace",
            str(ws_blk.root),
            "--json",
        ],
    )
    assert rc_gate4 == int(ExitCode.GATE_BLOCKED)
    assert rep_gate4["capability_gates"]["CG2_SOURCES_VERIFIED"] == "failed"

    # 4. `ri completion bash|zsh|powershell` + `bash -n` syntax validation
    for shell, marker in (
        ("bash", "_ri_completions()"),
        ("zsh", "#compdef ri"),
        ("powershell", "Register-ArgumentCompleter"),
    ):
        rc_comp = cli_main(["completion", shell])
        script = capsys.readouterr().out
        assert rc_comp == int(ExitCode.OK)
        assert marker in script
        bash_bin = shutil.which("bash") if shell == "bash" and sys.platform != "win32" else None
        if bash_bin is not None:
            proc = subprocess.run(
                [bash_bin, "-n"],
                input=script,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                check=False,
            )
            assert proc.returncode == 0, f"bash -n syntax error: {proc.stderr}"

    # 5. `ri cache status|prune` preserving non-cache files
    ws.cache_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    old_file = ws.cache_dir / f"{'1' * 64}.json"
    fresh_file = ws.cache_dir / f"{'2' * 64}.json"
    rw_file = ws.cache_dir / "retraction_watch.csv"
    write_json(
        old_file,
        {
            "url": "https://api.crossref.org/works/10.1000/old",
            "fetched_utc": (now - timedelta(days=15)).isoformat().replace("+00:00", "Z"),
            "status_code": 200,
            "content_type": "json",
            "body": {"k": "v" * 2048},
        },
    )
    write_json(
        fresh_file,
        {
            "url": "https://api.crossref.org/works/10.1000/fresh",
            "fetched_utc": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            "status_code": 200,
            "content_type": "json",
            "body": {"k": "v" * 512},
        },
    )
    write_text_utf8(rw_file, "Record ID,Title\n")

    rc_cst, rep_cst = _run_cli_json(
        capsys, ["cache", "status", "--workspace", str(ws.root), "--json"]
    )
    assert rc_cst == int(ExitCode.OK)
    assert rep_cst["data"]["entry_count"] == 2
    assert rep_cst["data"]["non_cache_files"] == 1

    rc_pr_dry, rep_pr_dry = _run_cli_json(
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
    assert rc_pr_dry == int(ExitCode.OK)
    assert rep_pr_dry["data"]["pruned_count"] == 1
    assert old_file.is_file()  # dry-run preserves files

    rc_pr, rep_pr = _run_cli_json(
        capsys,
        [
            "cache",
            "prune",
            "--older-than-days",
            "7",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_pr == int(ExitCode.OK)
    assert rep_pr["data"]["pruned_count"] == 1
    assert not old_file.exists()
    assert fresh_file.is_file()
    assert rw_file.is_file()


def test_c5_g2_cg5_nonstrict_privacy_parity_across_gates_check_all_and_mcp(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_mock_pack_runner(monkeypatch, ok=True)
    ws = _seed_verified_workspace(tmp_path, name="ws-g2-parity")

    # Inject a deliberate non-provenance privacy leak (PII email) strictly under outputs/
    write_text_utf8(
        ws.outputs_dir / "draft_leak.md",
        "# Draft\n\nPlease email private.author@example.edu for raw notes.\n",
    )

    # Non-strict mode: `check gates`, `check all`, and MCP `audit_workspace` MUST match identically
    rc_g, rep_g = _run_cli_json(capsys, ["check", "gates", "--workspace", str(ws.root), "--json"])
    rc_a, rep_a = _run_cli_json(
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
    env_m = audit_workspace(ws.root, strict=False, allowed_workspace_root=ws.root)

    assert rc_g == int(ExitCode.OK)
    assert rep_g["capability_gates"]["CG5_PACK_VALIDATED"] == "passed"
    assert rep_a["capability_gates"]["CG5_PACK_VALIDATED"] == "passed"
    assert env_m.capability_gates is not None
    assert env_m.capability_gates["CG5_PACK_VALIDATED"] == "passed"
    assert rep_a["data"]["privacy"]["ok"] is False
    assert env_m.data["privacy"]["ok"] is False
    assert ws.load_state().capability_gates.CG5_PACK_VALIDATED.status is GateState.PASS

    # Strict mode: ALL THREE fail closed with Exit 4 and CG5_PACK_VALIDATED == "failed"
    rc_gs, rep_gs = _run_cli_json(
        capsys, ["check", "gates", "--strict", "--workspace", str(ws.root), "--json"]
    )
    rc_as, rep_as = _run_cli_json(
        capsys,
        [
            "check",
            "all",
            "--strict",
            "--workspace",
            str(ws.root),
            "--skip",
            "writing,stats-integrity,claim-drift,living-watch,provenance-chain",
            "--json",
        ],
    )
    env_ms = audit_workspace(ws.root, strict=True, allowed_workspace_root=ws.root)

    assert rc_gs == int(ExitCode.GATE_BLOCKED)
    assert rc_as == int(ExitCode.GATE_BLOCKED)
    assert env_ms.exit_code == int(ExitCode.GATE_BLOCKED)
    assert rep_gs["capability_gates"]["CG5_PACK_VALIDATED"] == "failed"
    assert rep_as["capability_gates"]["CG5_PACK_VALIDATED"] == "failed"
    assert env_ms.capability_gates is not None
    assert env_ms.capability_gates["CG5_PACK_VALIDATED"] == "failed"


# ---------------------------------------------------------------------------
# 3. C5 — Direct Import & Error/Edge/Happy-Path Coverage Across All 20 cmd_* Modules
# ---------------------------------------------------------------------------


def test_c5_all_20_cmd_modules_register_cleanly() -> None:
    assert len(ALL_20_CMD_MODULES) == 20
    for mod_label, mod in ALL_20_CMD_MODULES:
        register_fn = getattr(mod, "register", None)
        assert callable(register_fn), f"{mod_label} missing callable register(subparsers)"
        parser = argparse.ArgumentParser(prog="ri-test")
        sub = parser.add_subparsers(dest="cmd")
        register_fn(sub)
        assert sub.choices, f"{mod_label}.register() registered zero commands"


def test_c5_lazy_and_extension_cli_modules_register_cleanly() -> None:
    """Verify the remaining 8 lazy/extension CLI modules register cleanly with callable handlers."""
    assert len(LAZY_3_CMD_MODULES) == 3
    for mod_label, mod, expected_cmd, handler_names in LAZY_3_CMD_MODULES:
        register_fn = getattr(mod, "register", None)
        assert callable(register_fn), f"{mod_label} missing callable register(subparsers)"
        parser = argparse.ArgumentParser(prog="ri-test")
        sub = parser.add_subparsers(dest="cmd")
        register_fn(sub)
        assert expected_cmd in sub.choices, (
            f"{mod_label}.register() did not register {expected_cmd}"
        )
        for h_name in handler_names:
            assert callable(getattr(mod, h_name, None)), f"{mod_label}.{h_name} is not callable"

    assert len(EXT_5_CLI_MODULES) == 5
    for mod_label, mod, expected_cmds, handler_names in EXT_5_CLI_MODULES:
        register_fn = getattr(mod, "register_subcommands", None)
        assert callable(register_fn), (
            f"{mod_label} missing callable register_subcommands(subparsers, global_parent)"
        )
        parent = argparse.ArgumentParser(add_help=False)
        parser = argparse.ArgumentParser(prog="ri-ext-test")
        sub = parser.add_subparsers(dest="subcmd")
        register_fn(sub, parent)
        for cmd_name in expected_cmds:
            assert cmd_name in sub.choices, (
                f"{mod_label}.register_subcommands() did not register {cmd_name}"
            )
            bound_handler = sub.choices[cmd_name].get_default("handler")
            assert callable(bound_handler), (
                f"{mod_label} subparser {cmd_name} missing callable handler"
            )
        for h_name in handler_names:
            assert callable(getattr(mod, h_name, None)), f"{mod_label}.{h_name} is not callable"


def test_c5_doctor_invalid_explicit_workspace_no_cwd_fallback_and_t07_workspace_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid explicit --workspace in doctor skips CWD fallback; T07 forwards workspace_root."""
    from research_intel.core.doctor import run_doctor
    from research_intel.packs.tubitak_2209a import verify_t07_template_hash

    # 1. CWD is a valid workspace with a local pack, while explicit --workspace is invalid
    cwd_ws = Workspace.init_workspace(tmp_path / "cwd-ws", locale="en", title="CWD Workspace")
    custom_pack_dir = cwd_ws.research_dir / "packs" / "cwd-only-sentinel-pack"
    custom_pack_dir.mkdir(parents=True, exist_ok=True)
    write_json(
        custom_pack_dir / "pack.json",
        {
            "schema_version": SCHEMA_VERSION,
            "pack_id": "cwd-only-sentinel-pack",
            "name": "CWD Sentinel Pack",
            "version": "1.0.0",
            "description": "Should never leak when explicit --workspace is invalid.",
            "default_locale": "en",
            "supported_locales": ["en"],
            "rules_file": "rules/main.json",
            "skills": [],
            "validators": [],
        },
    )
    (custom_pack_dir / "rules").mkdir(parents=True, exist_ok=True)
    write_json(custom_pack_dir / "rules" / "main.json", {"schema_version": SCHEMA_VERSION})

    invalid_ws = tmp_path / "not-a-workspace-at-all"
    invalid_ws.mkdir()
    monkeypatch.chdir(cwd_ws.root)

    rep = run_doctor(workspace=invalid_ws, fix=False)
    assert rep.ok is False
    assert rep.exit_code == int(ExitCode.USAGE_ERROR)
    assert any(err.get("code") == "WORKSPACE_NOT_FOUND" for err in rep.errors)
    assert "cwd-only-sentinel-pack" not in rep.checks["skills_and_packs"]["packs"]
    assert rep.checks["skills_and_packs"]["packs"] == []

    # 2. verify_t07_template_hash accepts optional workspace_root and forwards to pack_root()
    t07_default = verify_t07_template_hash()
    assert t07_default["ok"] is True
    t07_with_ws = verify_t07_template_hash(workspace_root=cwd_ws.root)
    assert t07_with_ws["ok"] is True
    assert t07_with_ws["actual_sha256_16"] == t07_default["actual_sha256_16"]


def test_c5_cmd_modules_batch_1_workspace_adapters_roles_pack_migrate_mcp(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _seed_verified_workspace(tmp_path, name="ws-m1")
    empty_dir = tmp_path / "not-a-workspace"
    empty_dir.mkdir()

    # 1. cli.cmd_workspace: helper _deep_merge + missing workspace + config show/set + doctor/qs
    assert cmd_workspace._deep_merge({"a": {"x": 1}, "b": 2}, {"a": {"y": 3}}) == {
        "a": {"x": 1, "y": 3},
        "b": 2,
    }
    rc, rep = _run_cli_json(capsys, ["status", "--workspace", str(empty_dir), "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, rep = _run_cli_json(capsys, ["doctor", "--workspace", str(ws.root), "--json"])
    assert rc == int(ExitCode.OK)
    rc, rep = _run_cli_json(capsys, ["config", "show", "--workspace", str(ws.root), "--json"])
    assert rc == int(ExitCode.OK) and rep["data"]["locale"] == "en"
    bad_cfg = tmp_path / "bad_cfg.json"
    write_text_utf8(bad_cfg, "{not-valid-json")
    rc, _ = _run_cli_json(
        capsys, ["config", "set", "--input", str(bad_cfg), "--workspace", str(ws.root), "--json"]
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(capsys, ["quickstart", "--pack", "no-such-pack-xyz", "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, rep = _run_cli_json(capsys, ["quickstart", "--workspace", str(ws.root), "--json"])
    assert rc == int(ExitCode.OK)

    # 2. cli.cmd_adapters: sync-adapters --check + install-skills --dry-run
    rc, rep = _run_cli_json(capsys, ["sync-adapters", "--check", "--json"])
    assert rc == int(ExitCode.OK) and rep["ok"] is True
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    rc, rep = _run_cli_json(
        capsys, ["install-skills", "--global", "--home", str(fake_home), "--dry-run", "--json"]
    )
    assert rc == int(ExitCode.OK) and rep["data"]["dry_run"] is True

    # 3. cli.cmd_roles_plugins: compile-roles --check + build-plugins (happy + invalid pack)
    rc, rep = _run_cli_json(capsys, ["compile-roles", "--check", "--json"])
    assert rc == int(ExitCode.OK) and rep["ok"] is True
    plugins_out = tmp_path / "cmd-plugins-out"
    rc, rep = _run_cli_json(capsys, ["build-plugins", "--out", str(plugins_out), "--json"])
    assert rc == int(ExitCode.OK) and (plugins_out / "manifest.sha256.json").is_file()
    rc, _ = _run_cli_json(
        capsys,
        ["build-plugins", "--out", str(tmp_path / "bad-plg"), "--packs", "bogus-pack", "--json"],
    )
    assert rc == int(ExitCode.USAGE_ERROR)

    # 4. cli.cmd_pack: list + validate (ok & unknown) + check (missing ws)
    rc, rep = _run_cli_json(capsys, ["pack", "list", "--json"])
    assert rc == int(ExitCode.OK) and len(rep["data"]["packs"]) >= 5
    rc, _ = _run_cli_json(capsys, ["pack", "validate", "journal-article", "--json"])
    assert rc == int(ExitCode.OK)
    rc, _ = _run_cli_json(capsys, ["pack", "validate", "nonexistent-pack-999", "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(capsys, ["pack", "check", "--workspace", str(empty_dir), "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)

    # 5. cli.cmd_migrate: nonexistent dir error + dry-run on minimal legacy dir
    rc, _ = _run_cli_json(
        capsys, ["migrate-legacy", str(tmp_path / "does-not-exist"), "--dry-run", "--json"]
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    leg = tmp_path / "min-legacy"
    leg.mkdir()
    write_json(
        leg / "project.json",
        {
            "project": {"title": "Mini Legacy", "short_name": "mini"},
            "call": {"rules_file": "2209a-2026.json"},
        },
    )
    rc, rep = _run_cli_json(
        capsys,
        [
            "migrate-legacy",
            str(leg),
            "--out",
            str(tmp_path / "min-migrated"),
            "--dry-run",
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK) and rep["data"]["dry_run"] is True

    # 6. cli.cmd_mcp: discover + generate-configs + call (unknown tool + valid tool)
    rc, rep = _run_cli_json(capsys, ["mcp", "discover", "--json"])
    assert rc == int(ExitCode.OK)
    assert len(rep["data"]["tools"]) >= 5
    assert rep["data"]["protocolVersion"] == "2026-07-28"
    cfg_root = tmp_path / "mcp-cfgs"
    rc, rep = _run_cli_json(
        capsys, ["mcp", "generate-configs", "--out-root", str(cfg_root), "--json"]
    )
    assert rc == int(ExitCode.OK)
    rc, _ = _run_cli_json(capsys, ["mcp", "call", "nonexistent_tool_xyz", "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    mcp_in = tmp_path / "mcp_call.json"
    write_json(mcp_in, {"query": "citation"})
    rc, rep = _run_cli_json(
        capsys,
        [
            "mcp",
            "call",
            "query_evidence",
            "--input",
            str(mcp_in),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK), rep


def test_c5_cmd_modules_batch_2_discover_tr_verify_knowledge_index_synthesis(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _seed_verified_workspace(tmp_path, name="ws-m2")
    empty_dir = tmp_path / "empty-m2"
    empty_dir.mkdir()

    # 7. cli.cmd_discover: provider parser, missing subcmd, bad provider & missing import
    assert cmd_discover._parse_provider_list(["crossref,openalex"]) == ["crossref", "openalex"]
    rc, _ = _run_cli_json(capsys, ["discover", "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, rep_bogus = _run_cli_json(
        capsys, ["discover", "search", "test", "--providers", "bogus_provider", "--json"]
    )
    assert rc == int(ExitCode.OK)
    assert any(w["code"] == "UNKNOWN_PROVIDER" for w in rep_bogus["warnings"])
    rc, _ = _run_cli_json(
        capsys, ["discover", "import", "--input", str(tmp_path / "missing.bib"), "--json"]
    )
    assert rc == int(ExitCode.USAGE_ERROR)

    # 8. cli.cmd_discover_tr: CSV split, missing subcmd, yok-plan, bad import & empty s2-batch
    assert cmd_discover_tr._split_csv_list("a, b , c") == ["a", "b", "c"]
    rc, _ = _run_cli_json(capsys, ["tr-discover", "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, rep = _run_cli_json(
        capsys,
        [
            "tr-discover",
            "yok-plan",
            "yapay zeka",
            "--year-from",
            "2020",
            "--year-to",
            "2026",
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK)
    rc, _ = _run_cli_json(
        capsys,
        ["tr-discover", "trdizin-import", "--input", str(tmp_path / "missing.csv"), "--json"],
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(capsys, ["tr-discover", "s2-batch", "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)

    # 9. cli.cmd_verify: missing subcmd, missing id/workspace & local retractions CSV import
    rc, _ = _run_cli_json(capsys, ["verify", "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(capsys, ["verify", "source", "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(capsys, ["verify", "catalog", "--workspace", str(empty_dir), "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rw_csv = tmp_path / "rw_local.csv"
    write_text_utf8(
        rw_csv,
        "Record ID,Title,OriginalPaperDOI,RetractionNature,Reason,RetractionDate\n"
        "101,Sample Retracted Study,10.1000/ret.101,Retraction,Fabrication,2024-01-01\n",
    )
    rc, rep = _run_cli_json(
        capsys,
        ["verify", "retractions", "--csv", str(rw_csv), "--workspace", str(ws.root), "--json"],
    )
    assert rc == int(ExitCode.OK) and rep["data"]["record_count"] == 1

    # 10. cli.cmd_knowledge: evidence list/query/add error + claim list/add error + search
    rc, rep = _run_cli_json(capsys, ["evidence", "list", "--workspace", str(ws.root), "--json"])
    assert rc == int(ExitCode.OK) and rep["data"]["count"] == 1
    rc, rep = _run_cli_json(
        capsys, ["evidence", "query", "drift", "--workspace", str(ws.root), "--json"]
    )
    assert rc == int(ExitCode.OK)
    rc, _ = _run_cli_json(
        capsys,
        [
            "evidence",
            "add",
            "--input",
            str(tmp_path / "missing_ev.json"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, rep = _run_cli_json(capsys, ["claim", "list", "--workspace", str(ws.root), "--json"])
    assert rc == int(ExitCode.OK) and rep["data"]["count"] == 1
    rc, _ = _run_cli_json(
        capsys,
        [
            "claim",
            "add",
            "--input",
            str(tmp_path / "missing_clm.json"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, rep = _run_cli_json(capsys, ["search", "citation", "--workspace", str(ws.root), "--json"])
    assert rc == int(ExitCode.OK)
    rc, _ = _run_cli_json(capsys, ["evidence", "list", "--workspace", str(empty_dir), "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)

    # 11. cli.cmd_index: status (missing ws + valid) + rebuild + query
    rc, _ = _run_cli_json(capsys, ["index", "status", "--workspace", str(empty_dir), "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, rep = _run_cli_json(capsys, ["index", "rebuild", "--workspace", str(ws.root), "--json"])
    assert rc == int(ExitCode.OK)
    rc, rep = _run_cli_json(capsys, ["index", "status", "--workspace", str(ws.root), "--json"])
    assert rc == int(ExitCode.OK)
    rc, rep = _run_cli_json(
        capsys, ["index", "query", "citation", "--workspace", str(ws.root), "--json"]
    )
    assert rc == int(ExitCode.OK)

    # 12. cli.cmd_synthesis: missing workspace / missing graph / invalid input
    rc, _ = _run_cli_json(
        capsys,
        [
            "synthesis",
            "validate",
            "--input",
            str(tmp_path / "missing_g.json"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(capsys, ["synthesis", "render", "--workspace", str(ws.root), "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(capsys, ["synthesis", "analyze", "--workspace", str(empty_dir), "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)


def test_c5_cmd_modules_batch_3_audit_stats_export_interop_batch_eval(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _seed_verified_workspace(tmp_path, name="ws-m3")
    empty_dir = tmp_path / "empty-m3"
    empty_dir.mkdir()

    # 13. cli.cmd_audit: _parse_gate_args error + _parse_skip_args + missing files
    with pytest.raises(ValueError):
        cmd_audit._parse_gate_args(["INVALID_GATE_99"])
    assert "writing" in cmd_audit._parse_skip_args(["writing,claim-drift"])
    rc, _ = _run_cli_json(capsys, ["check", "gates", "--workspace", str(empty_dir), "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(
        capsys,
        ["check", "writing", str(tmp_path / "missing.md"), "--workspace", str(ws.root), "--json"],
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(
        capsys,
        ["check", "report", str(tmp_path / "missing.docx"), "--workspace", str(ws.root), "--json"],
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(
        capsys,
        [
            "audit",
            "record-entailment",
            "--input",
            str(tmp_path / "no.json"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.USAGE_ERROR)

    # 14. cli.cmd_stats: happy paths + strict Python boolean rejection (Exit 2)
    stats_cases: tuple[tuple[str, dict[str, Any]], ...] = (
        ("wilson", {"k": 12, "n": 20}),
        ("ttest", {"x": [10.0, 12.0, 11.5, 13.0], "y": [8.0, 9.0, 8.5, 7.5]}),
        ("mannwhitney", {"x": [10.0, 12.0, 11.5], "y": [7.0, 8.0, 7.5]}),
        ("anova", {"groups": [[1.0, 2.0, 1.5], [4.0, 5.0, 4.5], [7.0, 8.0, 7.5]]}),
        ("kruskal", {"groups": [[1.0, 2.0, 1.5], [4.0, 5.0, 4.5], [7.0, 8.0, 7.5]]}),
        (
            "kappa",
            {"labels_a": [1, 1, 0, 0, 1, 0, 1, 0], "labels_b": [1, 1, 0, 0, 1, 1, 1, 0]},
        ),
        ("alpha", {"matrix": [[4, 5, 4], [2, 2, 3], [5, 5, 5], [1, 2, 1]]}),
        ("power", {"effect_size_d": 0.5, "alpha": 0.05, "power": 0.8}),
        ("holm", {"p_values": [0.01, 0.04, 0.25]}),
        ("mcnemar", {"both_yes": 20, "only_a": 12, "only_b": 2, "both_no": 16}),
    )
    for subcmd, payload in stats_cases:
        p_file = tmp_path / f"stats_{subcmd}.json"
        write_json(p_file, payload)
        rc, rep = _run_cli_json(capsys, ["stats", subcmd, "--input", str(p_file), "--json"])
        assert rc == int(ExitCode.OK), f"stats {subcmd} failed: {rep}"

    # Reject boolean disguised as integer (R23-032)
    bad_bool_file = tmp_path / "stats_bad_bool.json"
    write_json(bad_bool_file, {"k": True, "n": 20})
    rc_bool, _ = _run_cli_json(capsys, ["stats", "wilson", "--input", str(bad_bool_file), "--json"])
    assert rc_bool == int(ExitCode.USAGE_ERROR)

    # 15. cli.cmd_export: csl, citations, table, prov-jsonld + error branches
    rc, _ = _run_cli_json(capsys, ["export", "bib", "--workspace", str(empty_dir), "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, rep = _run_cli_json(
        capsys,
        [
            "export",
            "csl",
            "--out",
            str(tmp_path / "refs.csl.json"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK) and (tmp_path / "refs.csl.json").is_file()
    rc, rep = _run_cli_json(
        capsys,
        [
            "export",
            "citations",
            "--out",
            str(tmp_path / "cites.md"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK) and (tmp_path / "cites.md").is_file()
    rc, rep = _run_cli_json(
        capsys,
        [
            "export",
            "table",
            "--out",
            str(tmp_path / "matrix.xlsx"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK) and (tmp_path / "matrix.xlsx").is_file()
    rc, rep = _run_cli_json(
        capsys,
        [
            "export",
            "prov-jsonld",
            "--out",
            str(tmp_path / "prov.jsonld"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK) and (tmp_path / "prov.jsonld").is_file()
    rc, _ = _run_cli_json(
        capsys,
        [
            "export",
            "docx",
            str(tmp_path / "no.md"),
            str(tmp_path / "no.docx"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.USAGE_ERROR)

    # 16. cli.cmd_interop: missing subcmd, obsidian/pandoc happy paths & error branches
    rc, _ = _run_cli_json(capsys, ["interop", "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    obs_out = tmp_path / "obsidian-vault"
    rc, rep = _run_cli_json(
        capsys,
        [
            "interop",
            "obsidian-export",
            "--out",
            str(obs_out),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK) and obs_out.is_dir()
    sample_md = ws.outputs_dir / "drafts" / "pandoc_sample.md"
    write_text_utf8(sample_md, "# Sample\n\nCitation [@Yilmaz2025].\n")
    pandoc_out = tmp_path / "pandoc-bundle"
    rc, rep = _run_cli_json(
        capsys,
        [
            "interop",
            "pandoc-bundle",
            str(sample_md),
            "--out",
            str(pandoc_out),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK) and pandoc_out.is_dir()
    rc, _ = _run_cli_json(
        capsys,
        [
            "interop",
            "bbt-import",
            "--input",
            str(tmp_path / "missing_bbt.json"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    monkeypatch.delenv("ZOTERO_API_KEY", raising=False)
    monkeypatch.delenv("ZOTERO_LIBRARY_ID", raising=False)
    with respx.mock(assert_all_mocked=True) as mock_z:
        mock_z.route(host="127.0.0.1").mock(side_effect=httpx.ConnectError("offline mock"))
        rc, _ = _run_cli_json(
            capsys,
            [
                "interop",
                "zotero-pull",
                "--base-url",
                "http://127.0.0.1:23119",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
    assert rc == int(ExitCode.TRANSIENT_ERROR)

    # 17. cli.cmd_batch: validate (valid + invalid) + status (missing ws + empty runs)
    spec_file = tmp_path / "batch_ok.json"
    write_json(
        spec_file,
        {
            "schema_version": SCHEMA_VERSION,
            "batch_name": "master-ux-batch",
            "steps": [{"step_id": "s1", "kind": "check_gates", "params": {"strict": False}}],
        },
    )
    rc, rep = _run_cli_json(capsys, ["batch", "validate", "--spec", str(spec_file), "--json"])
    assert rc == int(ExitCode.OK) and rep["ok"] is True
    rc, _ = _run_cli_json(
        capsys, ["batch", "validate", "--spec", str(tmp_path / "missing_spec.json"), "--json"]
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(capsys, ["batch", "status", "--workspace", str(empty_dir), "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, rep = _run_cli_json(capsys, ["batch", "status", "--workspace", str(ws.root), "--json"])
    assert rc == int(ExitCode.OK)

    # 18. cli.cmd_eval: list-tasks + metrics (valid & bad) + mast (missing dir) + parity (bad input)
    rc, rep = _run_cli_json(capsys, ["eval", "list-tasks", "--json"])
    assert rc == int(ExitCode.OK) and rep["data"]["count"] >= 1
    metrics_in = tmp_path / "eval_metrics.json"
    write_json(
        metrics_in,
        {
            "items": [
                {
                    "task_id": "t1",
                    "passed": True,
                    "citation_grounded": True,
                    "hallucinated_citation": False,
                }
            ]
        },
    )
    rc, _ = _run_cli_json(
        capsys, ["eval", "metrics", "--input", str(tmp_path / "missing_m.json"), "--json"]
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(
        capsys, ["eval", "mast", "--traces-dir", str(tmp_path / "missing-traces"), "--json"]
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(
        capsys, ["eval", "parity", "--input", str(tmp_path / "missing_p.json"), "--json"]
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    rc, _ = _run_cli_json(
        capsys,
        [
            "eval",
            "score-offline",
            "--task-id",
            "nonexistent-task",
            "--input",
            str(metrics_in),
            "--json",
        ],
    )
    assert rc == int(ExitCode.USAGE_ERROR)
