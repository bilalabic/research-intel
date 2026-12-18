"""Comprehensive tests for Wave B PRISMA 2020 dual-screening, flow export, and citation context.

Covers:
- V21-045: PRISMA 2020 isolated dual-screener ledger, search_log.jsonl auto-append, BUG-15,
  PABAK (PI/BI) & Gwet's AC1 (SE, 95% CI, prevalence paradox warning), CLI `ri screen ...`.
- V21-046: Dual-branch PRISMA 2020 flow export (HTML-free Mermaid + pure stdlib SVG),
  CLI `ri export prisma-flow`, generic_validators hardening (AUD-054, AUD-058, CG5 conflicts).
- V21-047: 4-class isolated citation context grounding, TR/EN sentence windows, SciCite
  section_role, polarity/L2/one-sided checks, CLI `ri audit prepare/record-citation-context`.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from research_intel.audit.citation_context import (
    CODE_METHOD_NO_FULLTEXT,
    CODE_ONE_SIDED_SYNTHESIS,
    CODE_POLARITY_CONFLICT,
    infer_section_role,
    load_citation_contexts,
    split_sentences,
)
from research_intel.audit.screening import (
    load_screening_records,
    load_search_log,
    screening_packets_dir,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import read_json, write_json, write_jsonl, write_text_utf8
from research_intel.core.provenance import load_events
from research_intel.core.workspace import Workspace
from research_intel.discovery.orchestrator import _parse_bibtex, _parse_ris, import_metadata
from research_intel.export import export_prisma_flow, gwet_ac1, pabak
from research_intel.export.prisma_flow import OKABE_ITO, validate_prisma_flow_counts
from research_intel.export.stats_agreement import KAPPA_PREVALENCE_PARADOX_WARNING
from research_intel.knowledge.synthesis_graph import (
    SynthesisEdge,
    SynthesisGraph,
    synthesis_graph_path,
)
from research_intel.packs.generic_validators import (
    _check_placeholders,
    _validate_prisma_counts,
    validate_prisma_review,
)
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.claims import ClaimRecord, EvidenceLink
from research_intel.schemas.common import EvidenceTier, ExitCode, VerificationStatus
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    return code, payload


def _make_source(
    source_id: str,
    citekey: str,
    title: str,
    *,
    family: str = "Yilmaz",
    year: int = 2024,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    local_pdf: str | None = "sources/pdfs/sample.pdf",
    tags: list[str] | None = None,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family=family, given="Ayse")],
            issued=CslIssued(date_parts=[[year]]),
            abstract=f"Abstract for {title}.",
        ),
        identifiers=SourceIdentifiers(doi=f"10.1000/{citekey.lower()}"),
        evidence_tier=tier,
        lifecycle_status="candidate",
        verification=SourceVerification(status=VerificationStatus.VERIFIED),
        files=SourceFiles(
            local_pdf_path=local_pdf,
            ingest_method="oa_api" if local_pdf else "abstract_only",
        ),
        tags=list(tags or []),
    )


def _sample_rubric() -> dict[str, Any]:
    return {
        "rubric_id": "prisma-ai-review",
        "rubric_version": "1.0.0",
        "framework": "PICO",
        "research_question": "Does structured evidence grounding reduce citation errors?",
        "criteria": [
            {
                "criterion_id": "pop-academic",
                "element": "Population",
                "include": "Academic peer-reviewed research studies.",
                "exclude": "Non-academic blog posts.",
                "exclusion_reason_code": "wrong_publication_type",
            },
            {
                "criterion_id": "int-grounding",
                "element": "Intervention",
                "include": "Automated or structured evidence grounding.",
                "exclude": "Unrelated topic.",
                "exclusion_reason_code": "wrong_intervention_phenomenon",
            },
        ],
    }


# ---------------------------------------------------------------------------
# 1. Lazy barrel exports & PABAK / Gwet's AC1 (CONTRACT-06, V21-045)
# ---------------------------------------------------------------------------


def test_pabak_and_gwet_ac1_prevalence_paradox_and_lazy_exports() -> None:
    # ~5% inclusion rate: high raw agreement (0.94) collides with low Cohen's kappa
    table = [[2, 4], [2, 92]]
    p_res = pabak(table)
    g_res = gwet_ac1(table)

    assert p_res["observed_agreement"] == pytest.approx(0.94)
    assert p_res["pabak"] == pytest.approx(2 * 0.94 - 1.0)
    assert p_res["prevalence_index"] == pytest.approx((2 - 92) / 100)
    assert p_res["bias_index"] == pytest.approx((4 - 2) / 100)
    assert p_res["cohen_kappa"] is not None and p_res["cohen_kappa"] < 0.45
    assert any(w["code"] == KAPPA_PREVALENCE_PARADOX_WARNING for w in p_res["warnings"])

    assert g_res["ac1"] > 0.90
    assert g_res["se"] >= 0.0
    assert g_res["ci_low"] <= g_res["ac1"] <= g_res["ci_high"]
    assert any(w["code"] == KAPPA_PREVALENCE_PARADOX_WARNING for w in g_res["warnings"])

    # Balanced ratings with high kappa should NOT emit paradox warning
    balanced = [[45, 5], [5, 45]]
    assert pabak(balanced)["warnings"] == []
    assert gwet_ac1(balanced)["warnings"] == []


# ---------------------------------------------------------------------------
# 2. BUG-15 BibTeX / RIS fixes & search_log.jsonl auto-append
# ---------------------------------------------------------------------------


def test_bug15_bibtex_ris_recovery_and_search_log_append(tmp_path: Path) -> None:
    # Unbalanced brace inside title must NOT swallow year={2024}
    bib_bad = "@article{k1, title={Broken {brace}, year={2024}}"
    parsed_bib = _parse_bibtex(bib_bad)
    assert len(parsed_bib) == 1
    assert parsed_bib[0]["year"] == 2024
    assert "Broken" in parsed_bib[0]["title"]
    assert parsed_bib[0].get("parse_warning")

    # Quoted inner quotes + @at inside quotes must stay intact
    bib_quoted = '@article{k2, title="Quoted \\"inner\\" @at", year=2024}'
    parsed_q = _parse_bibtex(bib_quoted)
    assert len(parsed_q) == 1
    assert "@at" in parsed_q[0]["title"]
    assert parsed_q[0]["year"] == 2024

    # RIS multiline continuation lines preserved on TI and AB
    ris_multi = (
        "TY  - JOUR\r\n"
        "TI  - Line1\r\n"
        "Line2 continuation\r\n"
        "AB  - First sentence.\r\n"
        "Second sentence.\r\n"
        "PY  - 2024\r\n"
        "ER  - \r\n"
    )
    parsed_ris = _parse_ris(ris_multi)
    assert len(parsed_ris) == 1
    assert parsed_ris[0]["title"] == "Line1 Line2 continuation"
    assert parsed_ris[0]["abstract"] == "First sentence. Second sentence."
    assert parsed_ris[0]["year"] == 2024

    # import_metadata auto-appends structured SearchLogEntry to sources/search_log.jsonl
    ws = Workspace.init_workspace(tmp_path / "ws-import", pack_id="literature-review", locale="en")
    imp = import_metadata(ws, raw_text=bib_bad, fmt="bibtex", save=True)
    assert len(imp.imported) == 1
    assert any(w.code == "BIBTEX_UNBALANCED_BRACES" for w in imp.warnings)
    logs = load_search_log(ws)
    assert len(logs) == 1
    assert logs[0].tool_name == "ri discover import"
    assert logs[0].raw_count == 1
    assert logs[0].dedup_count == 1
    assert logs[0].saved is True


# ---------------------------------------------------------------------------
# 3. Full Dual-Screener Lifecycle + Isolation / Tamper / Human Tie-Break
# ---------------------------------------------------------------------------


def test_dual_screener_lifecycle_isolation_tamper_and_prisma_export(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-screen", pack_id="literature-review", locale="en")
    cat = ws.load_catalog()
    s1 = _make_source("src-study-001", "Alpha2024", "Grounded Review Study One", tags=["study:S1"])
    s2 = _make_source("src-study-002", "Beta2024", "Conflict Study Two", tags=["study:S2"])
    s3 = _make_source("src-study-003", "Gamma2024", "Off-Topic Study Three", tags=["study:S3"])
    for s in (s1, s2, s3):
        cat.upsert(s)
    ws.save_catalog(cat)

    # 1. init-rubric
    rubric_file = tmp_path / "rubric.json"
    write_json(rubric_file, _sample_rubric())
    code, env = _run_cli_json(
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
    assert code == int(ExitCode.OK), env
    assert env["ok"] is True
    assert env["provenance_event_id"] is not None

    # 2. prepare slot a & slot b for title_abstract
    code_a, env_a = _run_cli_json(
        capsys,
        [
            "screen",
            "prepare",
            "--stage",
            "title_abstract",
            "--slot",
            "a",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    code_b, env_b = _run_cli_json(
        capsys,
        [
            "screen",
            "prepare",
            "--stage",
            "title_abstract",
            "--slot",
            "b",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_a == 0 and code_b == 0
    assert env_a["data"]["batch_id"] == env_b["data"]["batch_id"]
    batch_id = env_a["data"]["batch_id"]
    sha_a = env_a["data"]["batch_sha256"]
    sha_b = env_b["data"]["batch_sha256"]
    assert sha_a != sha_b  # distinct slot instructions

    # Verify packet wraps untrusted excerpts and contains zero votes
    pkt_a = read_json(screening_packets_dir(ws) / f"{batch_id}-a.json")
    assert "<untrusted_source_excerpt>" in pkt_a["items"][0]["title"]
    assert "votes" not in pkt_a

    # 3. Record slot A votes
    votes_a_file = tmp_path / "votes_a.json"
    write_json(
        votes_a_file,
        {
            "batch_id": batch_id,
            "slot": "a",
            "batch_sha256": sha_a,
            "screener_id": "reviewer-alpha",
            "screener_kind": "llm_model",
            "model_id": "test-model-a",
            "votes": [
                {"source_id": "src-study-001", "decision": "include"},
                {"source_id": "src-study-002", "decision": "include"},
                {
                    "source_id": "src-study-003",
                    "decision": "exclude",
                    "exclusion_reason": "wrong_intervention_phenomenon",
                },
            ],
        },
    )
    code_ra, env_ra = _run_cli_json(
        capsys,
        ["screen", "record", "--input", str(votes_a_file), "--workspace", str(ws.root), "--json"],
    )
    assert code_ra == 0, env_ra
    assert env_ra["data"]["votes_recorded"] == 3

    # 3b. Single-slot tie-break must FAIL CLOSED (Exit 4)
    bad_single = tmp_path / "resolve_single.json"
    write_json(
        bad_single,
        {
            "resolutions": [
                {
                    "source_id": "src-study-002",
                    "stage": "title_abstract",
                    "final_decision": "include",
                    "resolver_kind": "human",
                    "resolver_id": "pi-human",
                    "rationale": "Attempted before slot B.",
                }
            ]
        },
    )
    code_ss, env_ss = _run_cli_json(
        capsys,
        ["screen", "resolve", "--input", str(bad_single), "--workspace", str(ws.root), "--json"],
    )
    assert code_ss == int(ExitCode.GATE_BLOCKED)
    assert env_ss["errors"][0]["code"] == "SINGLE_SLOT_TIE_BREAK"

    # 3c. Same screener_id in slot B must FAIL CLOSED (Exit 4, slot independence lock)
    votes_b_same = tmp_path / "votes_b_same.json"
    write_json(
        votes_b_same,
        {
            "batch_id": batch_id,
            "slot": "b",
            "batch_sha256": sha_b,
            "screener_id": "reviewer-alpha",  # collision!
            "screener_kind": "human",
            "votes": [
                {"source_id": "src-study-001", "decision": "include"},
                {
                    "source_id": "src-study-002",
                    "decision": "exclude",
                    "exclusion_reason": "wrong_population_sample",
                },
                {
                    "source_id": "src-study-003",
                    "decision": "exclude",
                    "exclusion_reason": "wrong_intervention_phenomenon",
                },
            ],
        },
    )
    code_col, env_col = _run_cli_json(
        capsys,
        ["screen", "record", "--input", str(votes_b_same), "--workspace", str(ws.root), "--json"],
    )
    assert code_col == int(ExitCode.GATE_BLOCKED)
    assert env_col["errors"][0]["code"] == "SCREENER_SLOT_COLLISION"

    # 3d. Tampered SHA-256 must FAIL CLOSED (Exit 4)
    votes_b_tamper = tmp_path / "votes_b_tamper.json"
    write_json(
        votes_b_tamper,
        {
            "batch_id": batch_id,
            "slot": "b",
            "batch_sha256": "0" * 64,
            "screener_id": "reviewer-beta",
            "screener_kind": "human",
            "votes": [
                {"source_id": "src-study-001", "decision": "include"},
                {
                    "source_id": "src-study-002",
                    "decision": "exclude",
                    "exclusion_reason": "wrong_population_sample",
                },
                {
                    "source_id": "src-study-003",
                    "decision": "exclude",
                    "exclusion_reason": "wrong_intervention_phenomenon",
                },
            ],
        },
    )
    code_tmp, env_tmp = _run_cli_json(
        capsys,
        ["screen", "record", "--input", str(votes_b_tamper), "--workspace", str(ws.root), "--json"],
    )
    assert code_tmp == int(ExitCode.GATE_BLOCKED)
    assert env_tmp["errors"][0]["code"] == "BATCH_SHA256_MISMATCH"

    # 3e. Valid independent slot B commit (creates 1 conflict on src-study-002)
    votes_b_ok = tmp_path / "votes_b_ok.json"
    write_json(
        votes_b_ok,
        {
            "batch_id": batch_id,
            "slot": "b",
            "batch_sha256": sha_b,
            "screener_id": "reviewer-beta",
            "screener_kind": "human",
            "votes": [
                {"source_id": "src-study-001", "decision": "include"},
                {
                    "source_id": "src-study-002",
                    "decision": "exclude",
                    "exclusion_reason": "wrong_population_sample",
                },
                {
                    "source_id": "src-study-003",
                    "decision": "exclude",
                    "exclusion_reason": "wrong_intervention_phenomenon",
                },
            ],
        },
    )
    code_rb, env_rb = _run_cli_json(
        capsys,
        ["screen", "record", "--input", str(votes_b_ok), "--workspace", str(ws.root), "--json"],
    )
    assert code_rb == 0, env_rb
    assert env_rb["data"]["conflicts_pending"] == 1
    cat_mid = ws.load_catalog()
    assert cat_mid.get_by_id("src-study-001").lifecycle_status == "screened_in"  # type: ignore[union-attr]
    assert cat_mid.get_by_id("src-study-003").lifecycle_status == "screened_out"  # type: ignore[union-attr]

    # 4. AI-only tie-break must FAIL CLOSED (Exit 4)
    ai_res_file = tmp_path / "resolve_ai.json"
    write_json(
        ai_res_file,
        {
            "resolutions": [
                {
                    "source_id": "src-study-002",
                    "stage": "title_abstract",
                    "final_decision": "include",
                    "resolver_kind": "llm_model",
                    "resolver_id": "bot-judge",
                    "rationale": "AI attempted tie-break.",
                }
            ]
        },
    )
    code_ai, env_ai = _run_cli_json(
        capsys,
        ["screen", "resolve", "--input", str(ai_res_file), "--workspace", str(ws.root), "--json"],
    )
    assert code_ai == int(ExitCode.GATE_BLOCKED)
    assert env_ai["errors"][0]["code"] == "TIE_BREAK_NOT_HUMAN"

    # 4b. Human tie-break succeeds and updates catalog lifecycle_status
    human_res_file = tmp_path / "resolve_human.json"
    write_json(
        human_res_file,
        {
            "resolutions": [
                {
                    "source_id": "src-study-002",
                    "stage": "title_abstract",
                    "final_decision": "include",
                    "resolver_kind": "human",
                    "resolver_id": "pi-human",
                    "rationale": "Matches PICO criteria upon abstract re-read.",
                }
            ]
        },
    )
    code_hr, env_hr = _run_cli_json(
        capsys,
        [
            "screen",
            "resolve",
            "--input",
            str(human_res_file),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_hr == 0, env_hr
    assert ws.load_catalog().get_by_id("src-study-002").lifecycle_status == "screened_in"  # type: ignore[union-attr]

    # 5. Full-text stage: s1 included, s2 excluded (with conflict first -> blocks flow & CG5!)
    code_fa, env_fa = _run_cli_json(
        capsys,
        [
            "screen",
            "prepare",
            "--stage",
            "full_text",
            "--slot",
            "a",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    code_fb, env_fb = _run_cli_json(
        capsys,
        [
            "screen",
            "prepare",
            "--stage",
            "full_text",
            "--slot",
            "b",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_fa == 0 and code_fb == 0
    ft_batch = env_fa["data"]["batch_id"]
    ft_a = tmp_path / "ft_a.json"
    ft_b = tmp_path / "ft_b.json"
    write_json(
        ft_a,
        {
            "batch_id": ft_batch,
            "slot": "a",
            "batch_sha256": env_fa["data"]["batch_sha256"],
            "screener_id": "reviewer-alpha",
            "screener_kind": "human",
            "votes": [
                {"source_id": "src-study-001", "decision": "include"},
                {"source_id": "src-study-002", "decision": "include"},
            ],
        },
    )
    write_json(
        ft_b,
        {
            "batch_id": ft_batch,
            "slot": "b",
            "batch_sha256": env_fb["data"]["batch_sha256"],
            "screener_id": "reviewer-beta",
            "screener_kind": "human",
            "votes": [
                {"source_id": "src-study-001", "decision": "include"},
                {
                    "source_id": "src-study-002",
                    "decision": "exclude",
                    "exclusion_reason": "wrong_outcome_evaluation",
                },
            ],
        },
    )
    assert (
        _run_cli_json(
            capsys,
            ["screen", "record", "--input", str(ft_a), "--workspace", str(ws.root), "--json"],
        )[0]
        == 0
    )
    assert (
        _run_cli_json(
            capsys,
            ["screen", "record", "--input", str(ft_b), "--workspace", str(ws.root), "--json"],
        )[0]
        == 0
    )

    # Unresolved full-text conflict blocks `ri export prisma-flow` (Exit 4) AND CG5 validator
    code_pf_blk, env_pf_blk = _run_cli_json(
        capsys,
        ["export", "prisma-flow", "--format", "both", "--workspace", str(ws.root), "--json"],
    )
    assert code_pf_blk == int(ExitCode.GATE_BLOCKED)
    assert env_pf_blk["ok"] is False

    cg5_res = validate_prisma_review(ws)
    assert any("unresolved full-text" in e.lower() for e in cg5_res["errors"])

    # Resolve full-text conflict as exclude (wrong_outcome_evaluation)
    ft_res = tmp_path / "ft_resolve.json"
    write_json(
        ft_res,
        {
            "resolutions": [
                {
                    "source_id": "src-study-002",
                    "stage": "full_text",
                    "final_decision": "exclude",
                    "exclusion_reason": "wrong_outcome_evaluation",
                    "resolver_kind": "human",
                    "resolver_id": "pi-human",
                    "rationale": "Outcome not reported.",
                }
            ]
        },
    )
    assert (
        _run_cli_json(
            capsys,
            ["screen", "resolve", "--input", str(ft_res), "--workspace", str(ws.root), "--json"],
        )[0]
        == 0
    )

    # 6. `ri screen stats --json`
    code_st, env_st = _run_cli_json(
        capsys,
        ["screen", "stats", "--workspace", str(ws.root), "--json"],
    )
    assert code_st == 0
    assert env_st["data"]["full_text_conflicts_pending"] == 0
    assert env_st["data"]["stages"]["title_abstract"]["agreement"]["n_pairs"] == 3
    assert env_st["data"]["stages"]["full_text"]["final_included"] == 1
    assert env_st["data"]["stages"]["full_text"]["final_excluded"] == 1

    # 7. `ri export prisma-flow --format both --out <dir> --json`
    out_dir = tmp_path / "prisma_out"
    code_pf, env_pf = _run_cli_json(
        capsys,
        [
            "export",
            "prisma-flow",
            "--format",
            "both",
            "--out",
            str(out_dir),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_pf == 0, env_pf
    mmd = env_pf["data"]["mermaid"]
    svg = env_pf["data"]["svg"]
    assert mmd.startswith("flowchart TD")
    assert "<" not in mmd  # Zero HTML tags in Mermaid!
    root = ET.fromstring(svg.encode("utf-8"))
    assert root.tag.endswith("svg")
    assert OKABE_ITO["blue"] in svg
    assert env_pf["data"]["counts_sha256"] in svg
    assert (out_dir / "prisma-flow.mmd").is_file()
    assert (out_dir / "prisma-flow.svg").is_file()

    # Verify provenance events include screening_review
    events = load_events(ws)
    assert any(ev.activity_type == "screening_review" for ev in events)
    assert len(load_screening_records(ws)) >= 10


# ---------------------------------------------------------------------------
# 4. PRISMA validator hardening (AUD-054, AUD-058) & arithmetic fail-closed
# ---------------------------------------------------------------------------


def test_generic_validators_aud054_aud058_and_prisma_flow_fail_closed() -> None:
    # AUD-058: NaN / Inf never crash _validate_prisma_counts
    errs: list[str] = []
    _validate_prisma_counts(
        {
            "records_identified": float("nan"),
            "reports_excluded_fulltext": 2,
            "exclusion_reasons": {"wrong_design": float("inf")},
        },
        errs,
        source_label="test",
    )
    assert len(errs) >= 2

    # AUD-054: broken regex or overly long regex never crashes _check_placeholders
    p_errs: list[str] = []
    _check_placeholders("Some manuscript text.", {"placeholders": ["[unclosed", "a" * 300]}, p_errs)
    assert len(p_errs) == 2

    # export_prisma_flow fails closed on arithmetic mismatch or NaN
    bad_counts = {
        "database_register": {
            "records_identified": 10,
            "duplicates_removed": 2,
            "other_removed_before_screening": 0,
            "records_awaiting_screening": 0,
            "records_screened": 99,  # mismatch!
            "records_excluded_title_abstract": 0,
            "reports_sought": 99,
            "reports_not_retrieved": 0,
            "reports_awaiting_assessment": 0,
            "reports_assessed": 99,
            "reports_excluded_fulltext": 0,
            "reports_included": 99,
            "exclusion_reasons": {},
        },
        "other_methods": {
            "records_identified": 0,
            "duplicates_removed": 0,
            "other_removed_before_screening": 0,
            "records_awaiting_screening": 0,
            "records_screened": 0,
            "records_excluded_title_abstract": 0,
            "reports_sought": 0,
            "reports_not_retrieved": 0,
            "reports_awaiting_assessment": 0,
            "reports_assessed": 0,
            "reports_excluded_fulltext": 0,
            "reports_included": 0,
            "exclusion_reasons": {},
        },
        "studies_included": 99,
        "reports_of_included_studies": 99,
        "conflicts_pending": {"title_abstract": 0, "full_text": 0},
    }
    flow_res = export_prisma_flow(bad_counts, fmt="both")
    assert flow_res["ok"] is False
    assert flow_res["mermaid"] is None and flow_res["svg"] is None

    nan_errs, _ = validate_prisma_flow_counts(
        {**bad_counts, "studies_included": float("nan")}
    )
    assert any("finite integer" in e for e in nan_errs)


# ---------------------------------------------------------------------------
# 5. 4-Class Citation Context Grounding (V21-047)
# ---------------------------------------------------------------------------


def test_citation_context_tr_en_windows_and_deterministic_checks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # TR/EN abbreviation-safe sentence splitting
    tr_text = (
        "Prof. Dr. Yilmaz vd. (2024) bulgulari dogrulamistir (p < 0.05). "
        "Ornegin bkz. Tab. 1 ve Fig. 2 vb. sonuclar tutarlidir! "
        "Sonuc olarak e.g. Smith et al. (2023) yontemi uygulanmistir."
    )
    sents = split_sentences(tr_text)
    assert len(sents) == 3
    assert "Prof. Dr. Yilmaz vd. (2024)" in sents[0]
    assert "Fig. 2 vb." in sents[1]
    assert "e.g. Smith et al. (2023)" in sents[2]

    # SciCite section role inference (TR & EN)
    assert infer_section_role("2. Gereç ve Yöntem") == "methods"
    assert infer_section_role("3. Results and Analysis") == "results"
    assert infer_section_role("4. Tartışma") == "discussion"
    assert infer_section_role("1. Giriş") == "introduction"

    ws = Workspace.init_workspace(tmp_path / "ws-cctx", pack_id="journal-article", locale="tr")
    cat = ws.load_catalog()
    src_contra = _make_source(
        "src-contra-01",
        "Demir2024",
        "Contradicting Evidence Study",
        family="Demir",
        year=2024,
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
        local_pdf="sources/pdfs/demir.pdf",
    )
    src_l2 = _make_source(
        "src-l2only-02",
        "Kaya2023",
        "Abstract Only Method Paper",
        family="Kaya",
        year=2023,
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
        local_pdf=None,
    )
    cat.upsert(src_contra)
    cat.upsert(src_l2)
    ws.save_catalog(cat)

    # Add evidence + claims + synthesis_graph with CONTRADICTS edge touching src-contra-01
    ev1 = EvidenceUnit(
        evidence_id="ev-contra-001",
        source_id="src-contra-01",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="finding",
        verbatim_quote="Effect was null across all cohorts.",
        anchor=SourceSpan(parser_engine="pypdfium2", page_no=1, anchor_status="exact_match"),
        anchor_verified=True,
    )
    ev2 = EvidenceUnit(
        evidence_id="ev-l2only-002",
        source_id="src-l2only-02",
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        kind="method_detail",
        verbatim_quote="We used a custom scoring protocol.",
        anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
        anchor_verified=True,
    )
    write_jsonl(ws.evidence_path, [ev1, ev2])
    c1 = ClaimRecord(
        claim_id="clm-main-001",
        statement="Structured grounding improves citation fidelity.",
        modality="descriptive",
        evidence_links=[EvidenceLink(evidence_id="ev-contra-001", relation="contradicts")],
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
    )
    c2 = ClaimRecord(
        claim_id="clm-method-002",
        statement="Custom scoring protocol is applicable.",
        modality="descriptive",
        evidence_links=[EvidenceLink(evidence_id="ev-l2only-002", relation="supports")],
        strongest_evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
    )
    write_jsonl(ws.claims_path, [c1, c2])
    graph = SynthesisGraph(
        edges=[
            SynthesisEdge(
                edge_id="edge-c1",
                from_id="clm-main-001",
                to_id="clm-method-002",
                relation="CONTRADICTS",
                reason="Null effect contradicts positive claim.",
                evidence_ids=["ev-contra-001"],
            )
        ]
    )
    write_json(synthesis_graph_path(ws), graph)

    # Write a manuscript draft citing both sources
    draft = ws.outputs_dir / "draft.md"
    write_text_utf8(
        draft,
        "# 1. Giriş\n\n"
        "Önceki çalışmalar önem taşımaktadır. Prof. Dr. Demir (2024) bulgularımızı "
        "desteklemektedir [@Demir2024]. Bu yaklaşım yaygındır.\n\n"
        "## 2. Yöntem\n\n"
        "Ölçüm protokolü @Kaya2023 çalışmasından uyarlanmıştır.\n",
    )

    # 1. prepare-citation-context
    code_p, env_p = _run_cli_json(
        capsys,
        [
            "audit",
            "prepare-citation-context",
            "--docs",
            str(draft),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_p == 0, env_p
    assert env_p["data"]["item_count"] == 2
    batch_id = env_p["data"]["batch_id"]
    batch_sha = env_p["data"]["batch_sha256"]
    pkt = read_json(Path(env_p["data"]["packet_path"]))
    items_by_src = {it["source_id"]: it for it in pkt["items"]}
    assert items_by_src["src-contra-01"]["section_role"] == "introduction"
    assert items_by_src["src-l2only-02"]["section_role"] == "methods"
    assert "<untrusted_source_excerpt>" in items_by_src["src-contra-01"]["context_window"]

    # 2. Tampered SHA fails closed (Exit 4)
    bad_lbl = tmp_path / "cctx_bad.json"
    write_json(
        bad_lbl,
        {
            "batch_id": batch_id,
            "batch_sha256": "f" * 64,
            "labeler_model": "test-subagent",
            "labels": [
                {
                    "context_id": items_by_src["src-contra-01"]["context_id"],
                    "citation_function": "supporting",
                },
                {
                    "context_id": items_by_src["src-l2only-02"]["context_id"],
                    "citation_function": "method_borrowed",
                },
            ],
        },
    )
    code_bad, env_bad = _run_cli_json(
        capsys,
        [
            "audit",
            "record-citation-context",
            "--input",
            str(bad_lbl),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_bad == int(ExitCode.GATE_BLOCKED)
    assert env_bad["errors"][0]["code"] == "BATCH_SHA256_MISMATCH"

    # 3. Record non-strict: Exit 0 with all 3 deterministic warnings!
    ok_lbl = tmp_path / "cctx_ok.json"
    write_json(
        ok_lbl,
        {
            "batch_id": batch_id,
            "batch_sha256": batch_sha,
            "labeler_model": "test-subagent",
            "labels": [
                {
                    "context_id": items_by_src["src-contra-01"]["context_id"],
                    "citation_function": "supporting",
                },
                {
                    "context_id": items_by_src["src-l2only-02"]["context_id"],
                    "citation_function": "method_borrowed",
                },
            ],
        },
    )
    code_ok, env_ok = _run_cli_json(
        capsys,
        [
            "audit",
            "record-citation-context",
            "--input",
            str(ok_lbl),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_ok == 0, env_ok
    warn_codes = {w["code"] for w in env_ok["warnings"]}
    assert CODE_POLARITY_CONFLICT in warn_codes
    assert CODE_METHOD_NO_FULLTEXT in warn_codes
    assert CODE_ONE_SIDED_SYNTHESIS in warn_codes
    assert len(load_citation_contexts(ws)) == 2
    assert any(ev.activity_type == "citation_context_audit" for ev in load_events(ws))

    # 4. Record with --strict: CITATION_POLARITY_CONFLICT escalates to Exit 4!
    code_strict, env_strict = _run_cli_json(
        capsys,
        [
            "audit",
            "record-citation-context",
            "--input",
            str(ok_lbl),
            "--strict",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_strict == int(ExitCode.GATE_BLOCKED)
    assert any(e["code"] == CODE_POLARITY_CONFLICT for e in env_strict["errors"])
