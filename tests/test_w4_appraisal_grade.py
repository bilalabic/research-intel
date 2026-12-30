"""Wave 4A comprehensive tests: Critical Appraisal (RoB 2, ROBINS-I v2, QUADAS-2),
GRADE Evidence Certainty + meta-analysis auto-seeding, bilingual TR/EN SoF tables,
Okabe-Ito Traffic-Light & Summary Bar plots, fail-closed provenance, and CLI/G5 parity.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from research_intel.audit.appraisal import (
    AppraisalBlockedError,
    AppraisalError,
    build_study_appraisal,
    compute_quadas2_overall,
    compute_rob2_overall,
    compute_robins_i_v2_overall,
    evaluate_grade_certainty,
    evaluate_rob2_domain_signaling,
    load_appraisals,
    record_appraisal,
    render_sof_markdown,
    summarize_appraisals,
)
from research_intel.cli import app as cli_app
from research_intel.cli.app import (
    _COMMAND_HELP,
    _COMMAND_SCOPED_VALUE_OPTIONS,
    _VALUE_TAKING_OPTIONS,
    _action_takes_value,
    _hoist_global_flags,
    build_parser,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json
from research_intel.core.provenance import load_events, verify_provenance_chain
from research_intel.core.security import PathEscapeError
from research_intel.core.workspace import Workspace
from research_intel.export.appraisal_plots import (
    _split_output_target,
    render_rob_summary_bar,
    render_rob_traffic_light,
)
from research_intel.export.meta_analysis import run_meta_analysis
from research_intel.schemas import (
    SCHEMA_VERSION,
    AppraisalSummary,
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    DomainJudgment,
    EvidenceTier,
    ExitCode,
    GradeDomainAssessment,
    GradeOutcomeCertainty,
    ProvenanceEvent,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    StudyAppraisalRecord,
    VerificationStatus,
)


def _make_source(
    source_id: str,
    citekey: str,
    *,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    lifecycle: str = "verified",
    retraction_status: str = "clean",
    ver_status: VerificationStatus = VerificationStatus.VERIFIED,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=f"Study {citekey}",
            author=[CslAuthor(family=citekey[:6], given="A.")],
            issued=CslIssued(date_parts=[[2024]]),
            DOI=f"10.1000/{source_id}",
        ),
        identifiers=SourceIdentifiers(doi=f"10.1000/{source_id}"),
        evidence_tier=tier,
        lifecycle_status=lifecycle,  # type: ignore[arg-type]
        verification=SourceVerification(
            status=ver_status,
            reconciliation_score=0.98,
            retraction_status=retraction_status,  # type: ignore[arg-type]
            vor_status="vor",
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(ingest_method="oa_api"),
    )


def _init_catalog_ws(tmp_path: Path, *, locale: str = "en") -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / f"ws-{locale}",
        locale=locale,  # type: ignore[arg-type]
        title="Appraisal & GRADE Test Workspace",
    )
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source("src-rct001", "Yilmaz2024"),
                _make_source("src-rct002", "Kaya2024"),
                _make_source("src-rct003", "Demir2023"),
                _make_source("src-rct004", "Smith2024"),
                _make_source(
                    "src-retracted01",
                    "BadPaper2021",
                    tier=EvidenceTier.RETRACTED_BLOCKED,
                    lifecycle="blocked_retracted",
                    retraction_status="retracted",
                    ver_status=VerificationStatus.RETRACTED_BLOCKED,
                ),
                _make_source(
                    "src-unverified01",
                    "Ghost2025",
                    tier=EvidenceTier.UNVERIFIED_BLOCKED,
                    lifecycle="blocked_unverified",
                    retraction_status="unchecked",
                    ver_status=VerificationStatus.UNVERIFIED,
                ),
            ]
        )
    )
    return ws


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


# ---------------------------------------------------------------------------
# 1. Schema Contracts & Provenance ActivityType
# ---------------------------------------------------------------------------


def test_appraisal_schemas_and_provenance_activity_type() -> None:
    assert SCHEMA_VERSION == "2.0.0"

    ev = ProvenanceEvent(
        prov_id="prov-20261230-apr00001",
        activity_type="appraisal_audit",
        tool_name="ri appraisal record",
        tool_version="2.2.0",
        agent_kind="deterministic_tool",
        agent_id="ri-cli",
        llm_involved=False,
        disclosure_category="none",
        human_verified=True,
        summary_note="Validated additive appraisal_audit activity type.",
    )
    assert ev.activity_type == "appraisal_audit"
    assert ev.schema_version == "2.0.0"

    # Extra fields forbidden on appraisal schemas
    with pytest.raises(ValidationError):
        DomainJudgment(
            domain_id="D1",
            domain_name="Randomization process",
            judgment="low",
            unexpected="boom",  # type: ignore[call-arg]
        )

    # Wrong judgment for RoB 2 rejected
    with pytest.raises(ValidationError):
        StudyAppraisalRecord(
            appraisal_id="apr-rob2-20261230-abcd",
            source_id="src-rct001",
            tool="rob2",
            domains=[
                DomainJudgment(domain_id=f"D{i}", domain_name=f"Dom {i}", judgment="serious")
                for i in range(1, 6)
            ],
            computed_overall_judgment="high",
            overall_judgment="high",
        )

    # Overriding computed_overall_judgment without rationale rejected
    with pytest.raises(ValidationError):
        StudyAppraisalRecord(
            appraisal_id="apr-rob2-20261230-abce",
            source_id="src-rct001",
            tool="rob2",
            domains=[
                DomainJudgment(domain_id=f"D{i}", domain_name=f"Dom {i}", judgment="low")
                for i in range(1, 6)
            ],
            computed_overall_judgment="low",
            overall_judgment="high",
        )

    # GRADE domain direction mismatch rejected
    with pytest.raises(ValidationError):
        GradeDomainAssessment(
            domain="risk_of_bias",
            direction="upgrade",
            adjustment=1,
            applied_adjustment=1,
        )


# ---------------------------------------------------------------------------
# 2. Cochrane RoB 2, ROBINS-I v2, and QUADAS-2 Deterministic Algorithms
# ---------------------------------------------------------------------------


def test_rob2_overall_and_signaling_algorithms() -> None:
    # Exact Table 2 rollup
    assert compute_rob2_overall(["low", "low", "low", "low", "low"]) == ("low", [])
    overall_one, adv_one = compute_rob2_overall(["low", "some_concerns", "low", "low", "low"])
    assert overall_one == "some_concerns"
    assert adv_one == []

    # Multiple some_concerns without escalation -> some_concerns + advisory
    overall_multi, adv_multi = compute_rob2_overall(
        ["some_concerns", "low", "some_concerns", "low", "low"],
        substantially_lower_confidence=False,
    )
    assert overall_multi == "some_concerns"
    assert len(adv_multi) == 1

    # Multiple some_concerns WITH substantially_lower_confidence=True -> high
    overall_esc, adv_esc = compute_rob2_overall(
        ["some_concerns", "low", "some_concerns", "low", "low"],
        substantially_lower_confidence=True,
    )
    assert overall_esc == "high"
    assert len(adv_esc) == 1

    # Any high -> high
    overall_hi, _ = compute_rob2_overall(["low", "low", "high", "low", "low"])
    assert overall_hi == "high"

    # Signaling question trees (Sterne et al. 2019)
    assert evaluate_rob2_domain_signaling("D1", {"1.1": "Y", "1.2": "PY", "1.3": "N"}) == "low"
    assert evaluate_rob2_domain_signaling("D1", {"1.1": "Y", "1.2": "N", "1.3": "N"}) == "high"
    assert (
        evaluate_rob2_domain_signaling("D1", {"1.1": "Y", "1.2": "NI", "1.3": "N"})
        == "some_concerns"
    )
    assert evaluate_rob2_domain_signaling("D2", {"2.1": "N", "2.2": "N", "2.6": "Y"}) == "low"
    assert (
        evaluate_rob2_domain_signaling(
            "D2", {"2.1": "Y", "2.2": "Y", "2.3": "Y", "2.4": "Y", "2.5": "N", "2.6": "Y"}
        )
        == "high"
    )
    assert evaluate_rob2_domain_signaling("D3", {"3.1": "Y"}) == "low"
    assert (
        evaluate_rob2_domain_signaling("D3", {"3.1": "N", "3.2": "N", "3.3": "Y", "3.4": "Y"})
        == "high"
    )
    assert evaluate_rob2_domain_signaling("D4", {"4.1": "N", "4.2": "N", "4.3": "N"}) == "low"
    assert evaluate_rob2_domain_signaling("D4", {"4.1": "Y", "4.2": "N"}) == "high"
    assert evaluate_rob2_domain_signaling("D5", {"5.1": "Y", "5.2": "N", "5.3": "N"}) == "low"
    assert evaluate_rob2_domain_signaling("D5", {"5.1": "Y", "5.2": "PY", "5.3": "N"}) == "high"

    # Build appraisal deriving judgment automatically from signaling_questions & slug aliases
    rec, _ = build_study_appraisal(
        {
            "source_id": "src-rct001",
            "tool": "rob2",
            "domains": {
                "randomization": {"signaling_questions": {"1.1": "Y", "1.2": "N", "1.3": "N"}},
                "deviations": "low",
                "missing_data": "low",
                "measurement": "low",
                "selection_reported": {"signaling_questions": {"5.1": "Y", "5.2": "N", "5.3": "N"}},
            },
        }
    )
    assert [d.domain_id for d in rec.domains] == ["D1", "D2", "D3", "D4", "D5"]
    assert rec.domains[0].judgment == "high"
    assert rec.domains[4].judgment == "low"
    assert rec.overall_judgment == "high"


def test_robins_i_v2_and_quadas2_deterministic_rollups() -> None:
    # ROBINS-I v2 (7 domains): critical > serious > no_information > moderate > low
    assert compute_robins_i_v2_overall(["low"] * 7) == "low"
    assert (
        compute_robins_i_v2_overall(["low", "moderate", "low", "low", "low", "low", "low"])
        == "moderate"
    )
    assert (
        compute_robins_i_v2_overall(
            ["low", "moderate", "no_information", "low", "low", "low", "low"]
        )
        == "no_information"
    )
    assert (
        compute_robins_i_v2_overall(
            ["low", "serious", "no_information", "low", "low", "low", "low"]
        )
        == "serious"
    )
    assert (
        compute_robins_i_v2_overall(
            ["critical", "serious", "moderate", "low", "low", "low", "no_information"]
        )
        == "critical"
    )

    rec_robins, _ = build_study_appraisal(
        {
            "source_id": "src-rct002",
            "tool": "robins_i_v2",
            "domains": {
                "confounding": "serious",
                "classification": "low",
                "selection": "moderate",
                "deviations": "low",
                "missing_data": "low",
                "measurement": "low",
                "selection_reported": "low",
            },
        }
    )
    assert [d.domain_id for d in rec_robins.domains] == [f"D{i}" for i in range(1, 8)]
    assert rec_robins.overall_judgment == "serious"

    # QUADAS-2 (4 RoB + 3 Applicability)
    assert compute_quadas2_overall(["low", "low", "low", "low"], ["low", "low", "low"]) == (
        "low",
        "low",
    )
    assert compute_quadas2_overall(["low", "unclear", "low", "low"], ["low", "high", "low"]) == (
        "unclear",
        "high",
    )
    assert compute_quadas2_overall(["high", "low", "low", "low"], None) == ("high", None)

    # Inline A1..A3 splitting inside domains
    rec_q2, _ = build_study_appraisal(
        {
            "source_id": "src-rct003",
            "tool": "quadas2",
            "domains": {
                "patient_selection": "low",
                "index_test": "unclear",
                "reference_standard": "low",
                "flow_and_timing": "low",
                "A1": "low",
                "A2": "high",
                "A3": "low",
            },
        }
    )
    assert [d.domain_id for d in rec_q2.domains] == ["D1", "D2", "D3", "D4"]
    assert [a.domain_id for a in rec_q2.applicability_domains] == ["A1", "A2", "A3"]
    assert rec_q2.overall_judgment == "unclear"
    assert rec_q2.overall_applicability == "high"

    # Partial applicability domains rejected
    with pytest.raises(AppraisalError):
        build_study_appraisal(
            {
                "source_id": "src-rct003",
                "tool": "quadas2",
                "domains": {"D1": "low", "D2": "low", "D3": "low", "D4": "low"},
                "applicability_domains": {"A1": "low", "A2": "low"},
            }
        )


# ---------------------------------------------------------------------------
# 3. GRADE Certainty Engine, Live Meta-Analysis Auto-Seeding & Bilingual SoF
# ---------------------------------------------------------------------------


def test_grade_certainty_rules_upgrades_and_clamping() -> None:
    # RCT baseline -> High (4)
    g_rct = evaluate_grade_certainty(outcome_name="Primary efficacy", study_design="rct")
    assert g_rct.starting_certainty == "high"
    assert g_rct.final_certainty == "high"
    assert g_rct.final_score == 4
    assert g_rct.badge_en == "⊕⊕⊕⊕ High"
    assert g_rct.badge_tr == "⊕⊕⊕⊕ Yüksek"

    # Observational with large_effect (+2) & 0 downgrades -> upgraded to High (4)
    g_obs_up = evaluate_grade_certainty(
        outcome_name="Mortality reduction",
        study_design="observational",
        upgrades={"large_effect": {"adjustment": 2, "rationale": "RR < 0.2 across large cohorts."}},
    )
    assert g_obs_up.starting_certainty == "low"
    assert g_obs_up.final_certainty == "high"
    assert g_obs_up.upgrades_suppressed is False

    # Same observational study WITH a downgrade -> upgrade suppressed by default!
    g_obs_supp = evaluate_grade_certainty(
        outcome_name="Mortality reduction",
        study_design="observational",
        downgrades={"inconsistency": -1},
        upgrades={"large_effect": 2},
    )
    assert g_obs_supp.upgrades_suppressed is True
    assert g_obs_supp.total_upgrade_applied == 0
    assert g_obs_supp.final_certainty == "very_low"
    assert any("suppressed" in w.lower() for w in g_obs_supp.warnings)

    # Explicitly allowing upgrades alongside downgrades
    g_obs_allow = evaluate_grade_certainty(
        outcome_name="Mortality reduction",
        study_design="observational",
        downgrades={"inconsistency": -1},
        upgrades={"large_effect": 2},
        allow_upgrade_with_downgrades=True,
    )
    assert g_obs_allow.upgrades_suppressed is False
    assert g_obs_allow.final_score == 3
    assert g_obs_allow.final_certainty == "moderate"

    # ROBINS-I v2 starts High with baseline confounding downgrade option
    g_robins = evaluate_grade_certainty(
        outcome_name="Real-world effectiveness",
        study_design="robins_i_v2",
        baseline_confounding_downgrade=-2,
    )
    assert g_robins.starting_certainty == "high"
    assert g_robins.final_certainty == "low"
    rob_dom = next(d for d in g_robins.downgrades if d.domain == "risk_of_bias")
    assert rob_dom.applied_adjustment == -2

    # Extreme downgrades clamped to 1 (very_low)
    g_floor = evaluate_grade_certainty(
        outcome_name="Noisy surrogate",
        study_design="rct",
        downgrades={
            "risk_of_bias": -2,
            "inconsistency": -2,
            "indirectness": -2,
            "imprecision": -2,
            "publication_bias": -1,
        },
    )
    assert g_floor.raw_score == -5
    assert g_floor.final_score == 1
    assert g_floor.final_certainty == "very_low"


def test_grade_auto_seeding_from_live_meta_analysis_and_appraisals() -> None:
    # Live meta-analysis with k = 12, high heterogeneity (I^2 >= 75%), and strong small-study bias
    asymmetric_studies = [
        {"study_id": f"src-s{i:02d}", "yi": 0.15, "sei": 0.05, "n": 400} for i in range(1, 7)
    ] + [
        {
            "study_id": f"src-s{i:02d}",
            "yi": 1.45 + 0.08 * (i - 7),
            "sei": 0.32 + 0.03 * (i - 7),
            "n": 45,
        }
        for i in range(7, 13)
    ]
    meta_het_biased = run_meta_analysis(asymmetric_studies, measure="generic", estimator="reml")
    assert meta_het_biased["heterogeneity"]["i2_percent"] >= 75.0
    assert meta_het_biased["publication_bias"]["egger"]["p"] < 0.10

    # Appraisals with >= 50% high risk
    appraisals = [
        build_study_appraisal(
            {
                "source_id": "src-rct001",
                "tool": "rob2",
                "domains": {"D1": "high", "D2": "low", "D3": "low", "D4": "low", "D5": "low"},
            }
        )[0],
        build_study_appraisal(
            {
                "source_id": "src-rct002",
                "tool": "rob2",
                "domains": {
                    "D1": "high",
                    "D2": "some_concerns",
                    "D3": "low",
                    "D4": "low",
                    "D5": "low",
                },
            }
        )[0],
        build_study_appraisal(
            {
                "source_id": "src-rct003",
                "tool": "rob2",
                "domains": {"D1": "low", "D2": "low", "D3": "low", "D4": "low", "D5": "low"},
            }
        )[0],
    ]

    seeded = evaluate_grade_certainty(
        outcome_name="Composite symptom score",
        study_design="rct",
        meta_result=meta_het_biased,
        appraisal_records=appraisals,
    )
    by_dom = {d.domain: d for d in seeded.downgrades}
    assert by_dom["risk_of_bias"].applied_adjustment == -2
    assert by_dom["risk_of_bias"].auto_seeded is True
    assert by_dom["inconsistency"].applied_adjustment == -2
    assert by_dom["inconsistency"].auto_seeded is True
    assert by_dom["publication_bias"].applied_adjustment == -1
    assert by_dom["publication_bias"].auto_seeded is True
    assert seeded.n_studies == 12
    assert seeded.n_participants == 6 * 400 + 6 * 45
    assert seeded.effect_summary is not None
    assert seeded.final_certainty == "very_low"

    # Clean homogeneous significant meta-analysis + all-low appraisals -> stays High
    clean_studies = [
        {"study_id": f"src-c{i}", "yi": 0.50 + 0.02 * (i - 2), "sei": 0.08, "n": 200}
        for i in range(1, 6)
    ]
    meta_clean = run_meta_analysis(clean_studies, measure="smd", estimator="reml")
    low_appraisals = [
        build_study_appraisal(
            {
                "source_id": f"src-rct00{i}",
                "tool": "rob2",
                "domains": {"D1": "low", "D2": "low", "D3": "low", "D4": "low", "D5": "low"},
            }
        )[0]
        for i in (1, 2, 3)
    ]
    seeded_clean = evaluate_grade_certainty(
        outcome_name="Functional recovery",
        study_design="rct",
        meta_result=meta_clean,
        appraisal_records=low_appraisals,
    )
    assert seeded_clean.final_certainty == "high"
    assert seeded_clean.total_downgrade == 0

    # Bilingual TR / EN SoF Markdown tables
    md_en = render_sof_markdown(
        [seeded, seeded_clean],
        locale="en",
        population="Adults with chronic condition",
        intervention="Structured CBT",
        comparator="Usual care",
    )
    assert "## Summary of Findings (GRADE)" in md_en
    assert "⊕◯◯◯ Very low" in md_en
    assert "⊕⊕⊕⊕ High" in md_en
    assert "### Footnotes" in md_en
    assert "**[a]**" in md_en
    assert "Risk of bias (-2)" in md_en
    assert "Inconsistency (-2)" in md_en
    assert "Publication bias (-1)" in md_en

    md_tr = render_sof_markdown(
        [seeded, seeded_clean],
        locale="tr",
        population="Kronik hastalığı olan yetişkinler",
        intervention="Yapılandırılmış BDT",
        comparator="Standart bakım",
    )
    assert "## Bulgular Özeti Tablosu (GRADE)" in md_tr
    assert "⊕◯◯◯ Çok düşük" in md_tr
    assert "⊕⊕⊕⊕ Yüksek" in md_tr
    assert "### Dipnotlar" in md_tr
    assert "Yanlılık riski (-2)" in md_tr
    assert "Tutarsızlık (-2)" in md_tr
    assert "Yayın yanlılığı (-1)" in md_tr


# ---------------------------------------------------------------------------
# 4. Fail-Closed Storage, Locking, Retracted Rejection & Provenance Chain
# ---------------------------------------------------------------------------


def test_record_appraisal_fail_closed_and_provenance(tmp_path: Path) -> None:
    ws = _init_catalog_ws(tmp_path, locale="en")

    # Verified source succeeds and logs hash-chained appraisal_audit provenance
    res = record_appraisal(
        ws,
        {
            "source_id": "src-rct001",
            "tool": "rob2",
            "outcome": "Pain score",
            "domains": {
                "D1": "low",
                "D2": "some_concerns",
                "D3": "low",
                "D4": "low",
                "D5": "low",
            },
        },
    )
    assert res["appraisal"]["overall_judgment"] == "some_concerns"
    assert res["appraisal"]["study_label"] == "Yilmaz2024"
    assert res["provenance_event_id"].startswith("prov-")

    # Verify hash-chained provenance integrity
    chain = verify_provenance_chain(ws)
    assert chain["ok"] is True
    events = load_events(ws)
    assert any(
        ev.activity_type == "appraisal_audit" and ev.prov_id == res["provenance_event_id"]
        for ev in events
    )

    # Retracted source -> fail-closed exit 4
    with pytest.raises(AppraisalBlockedError) as exc_ret:
        record_appraisal(
            ws,
            {
                "source_id": "src-retracted01",
                "tool": "rob2",
                "domains": {"D1": "low", "D2": "low", "D3": "low", "D4": "low", "D5": "low"},
            },
        )
    assert exc_ret.value.exit_code == ExitCode.GATE_BLOCKED
    assert exc_ret.value.code == "APPRAISAL_SOURCE_RETRACTED_BLOCKED"

    # Unverified source -> fail-closed exit 4
    with pytest.raises(AppraisalBlockedError) as exc_unv:
        record_appraisal(
            ws,
            {
                "source_id": "src-unverified01",
                "tool": "rob2",
                "domains": {"D1": "low", "D2": "low", "D3": "low", "D4": "low", "D5": "low"},
            },
        )
    assert exc_unv.value.exit_code == ExitCode.GATE_BLOCKED
    assert exc_unv.value.code == "APPRAISAL_SOURCE_UNVERIFIED_BLOCKED"

    # Missing source_id -> fail-closed exit 4
    with pytest.raises(AppraisalBlockedError) as exc_miss:
        record_appraisal(
            ws,
            {
                "source_id": "src-fabricated999",
                "tool": "rob2",
                "domains": {"D1": "low", "D2": "low", "D3": "low", "D4": "low", "D5": "low"},
            },
        )
    assert exc_miss.value.exit_code == ExitCode.GATE_BLOCKED
    assert exc_miss.value.code == "APPRAISAL_SOURCE_NOT_FOUND"

    # Superseding update deduplicates under latest_only=True while keeping full history
    record_appraisal(
        ws,
        {
            "source_id": "src-rct001",
            "tool": "rob2",
            "outcome": "Pain score",
            "domains": {"D1": "low", "D2": "low", "D3": "low", "D4": "low", "D5": "low"},
        },
    )
    latest = load_appraisals(ws, latest_only=True)
    all_hist = load_appraisals(ws, latest_only=False)
    assert len(latest) == 1
    assert latest[0].overall_judgment == "low"
    assert len(all_hist) == 2

    summary = summarize_appraisals(latest)
    assert isinstance(summary, AppraisalSummary)
    assert summary.total_records == 1
    assert summary.overall_counts == {"low": 1}


# ---------------------------------------------------------------------------
# 5. Okabe-Ito Traffic-Light & Summary Plots + CWE-1236 + Path Traversal
# ---------------------------------------------------------------------------


def test_appraisal_plots_bundles_cwe1236_and_traversal_guards(tmp_path: Path) -> None:
    # Include a formula-injection study_label to verify CWE-1236 CSV neutralization!
    rob2_records = [
        build_study_appraisal(
            {
                "source_id": "src-rct001",
                "study_label": "=CMD|'/C calc'!A0",
                "tool": "rob2",
                "domains": {
                    "D1": "low",
                    "D2": "low",
                    "D3": "some_concerns",
                    "D4": "low",
                    "D5": "low",
                },
            }
        )[0],
        build_study_appraisal(
            {
                "source_id": "src-rct002",
                "study_label": "Kaya et al. 2024",
                "tool": "rob2",
                "domains": {
                    "D1": "high",
                    "D2": "some_concerns",
                    "D3": "low",
                    "D4": "low",
                    "D5": "low",
                },
            }
        )[0],
    ]

    tl_meta = render_rob_traffic_light(rob2_records, tmp_path / "figs" / "rob2_tl.png", locale="en")
    sum_meta = render_rob_summary_bar(
        rob2_records, tmp_path / "figs" / "rob2_sum.png", locale="tr", synthetic=True
    )

    for bundle in (tl_meta, sum_meta):
        for ext in ("png", "svg", "csv", "json"):
            p = Path(bundle["paths"][ext])
            assert p.is_file(), f"Missing {ext} bundle output: {p}"
            assert p.stat().st_size > 0
    assert sum_meta["synthetic_data"] is True
    assert sum_meta["watermark_applied"] is True

    # Verify CWE-1236 neutralization in traffic-light CSV
    csv_text = Path(tl_meta["paths"]["csv"]).read_text(encoding="utf-8")
    rows = list(csv.reader(io.StringIO(csv_text)))
    assert rows[1][1].startswith("'=CMD")

    # QUADAS-2 plot with applicability columns
    q2_records = [
        build_study_appraisal(
            {
                "source_id": "src-rct003",
                "study_label": "Demir 2023",
                "tool": "quadas2",
                "domains": {"D1": "low", "D2": "unclear", "D3": "low", "D4": "high"},
                "applicability_domains": {"A1": "low", "A2": "high", "A3": "low"},
            }
        )[0]
    ]
    q2_tl = render_rob_traffic_light(q2_records, tmp_path / "figs" / "q2_tl.png", locale="tr")
    q2_sum = render_rob_summary_bar(q2_records, tmp_path / "figs" / "q2_sum.png", locale="en")
    assert Path(q2_tl["paths"]["png"]).is_file()
    assert Path(q2_sum["paths"]["svg"]).is_file()

    # Path traversal & POSIX backslash traversal (G4) & Windows reserved name blocked
    for bad_path in (
        "../escape.png",
        r"a\..\b/c.png",
        str(tmp_path / "CON.png"),
        "bad\x00name.png",
    ):
        with pytest.raises(PathEscapeError):
            render_rob_traffic_light(rob2_records, bad_path)
        with pytest.raises(PathEscapeError):
            render_rob_summary_bar(rob2_records, bad_path)

    # Mixed tools without tool= fails cleanly
    with pytest.raises(ValueError, match="mixed tools"):
        render_rob_traffic_light(rob2_records + q2_records, tmp_path / "figs" / "mixed.png")


def test_appraisal_plots_blocks_unc_drive_relative_ads_trailing_and_reserved_names(
    tmp_path: Path,
) -> None:
    """appraisal_plots._split_output_target mirrors meta_plots.py strict OS/NTFS path guards."""
    unsafe_targets = [
        r"a\..\b/c.png",
        r"..\outside.png",
        r"subdir\..\..\escape.png",
        r"\\server\share\rob.png",
        "//server/share/rob.png",
        "C:relative/rob.png",
        "dir/file\x00name.png",
        str(tmp_path / "CON.png"),
        str(tmp_path / "NUL"),
        str(tmp_path / "aux.svg"),
        str(tmp_path / "LPT1.png"),
        str(tmp_path / "fig:ads.png"),
        str(tmp_path / "bad_trailing."),
        str(tmp_path / "bad_trailing..png"),
        str(tmp_path / "bad_trailing "),
        str(tmp_path / "bad_trailing .png"),
        str(tmp_path / ".."),
        "   ",
    ]
    if sys.platform != "win32":
        unsafe_targets.extend([r"a\b\c.png", r"\etc\passwd.png"])
    for bad in unsafe_targets:
        with pytest.raises(PathEscapeError, match="."):
            _split_output_target(bad, default_stem="rob_traffic_light")

    # End-to-end render functions reject UNC, drive-relative, ADS & trailing dot/space fail-closed
    rec = build_study_appraisal(
        {
            "source_id": "src-rct001",
            "study_label": "Yilmaz2024",
            "tool": "rob2",
            "domains": {"D1": "low", "D2": "low", "D3": "low", "D4": "low", "D5": "low"},
        }
    )[0]
    for bad in (
        "//server/share/rob.png",
        r"\\server\share\rob.png",
        "C:relative/rob.png",
        str(tmp_path / "fig:ads.png"),
        str(tmp_path / "bad_trailing."),
        str(tmp_path / "bad_trailing .png"),
    ):
        with pytest.raises(PathEscapeError):
            render_rob_traffic_light([rec], bad)
        with pytest.raises(PathEscapeError):
            render_rob_summary_bar([rec], bad)

    # Valid POSIX paths still resolve cleanly
    ok_dir, ok_stem = _split_output_target(
        tmp_path / "nested" / "rob2_plot.svg", default_stem="rob_traffic_light"
    )
    assert ok_dir == tmp_path / "nested"
    assert ok_stem == "rob2_plot"


# ---------------------------------------------------------------------------
# 6. CLI E2E (`ri appraisal record|list|grade|plot`) & G5 Parity
# ---------------------------------------------------------------------------


def test_cli_appraisal_e2e_workflow(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws = _init_catalog_ws(tmp_path, locale="tr")

    # 1. Record batch via --input
    rec_file = tmp_path / "appraisals.json"
    write_json(
        rec_file,
        {
            "records": [
                {
                    "source_id": "src-rct001",
                    "tool": "rob2",
                    "domains": {"D1": "low", "D2": "low", "D3": "low", "D4": "low", "D5": "low"},
                },
                {
                    "source_id": "src-rct002",
                    "tool": "rob2",
                    "domains": {
                        "D1": "high",
                        "D2": "some_concerns",
                        "D3": "low",
                        "D4": "low",
                        "D5": "low",
                    },
                },
            ]
        },
    )
    code_rec, res_rec = _run_cli_json(
        capsys,
        ["appraisal", "record", "--workspace", str(ws.root), "--input", str(rec_file), "--json"],
    )
    assert code_rec == int(ExitCode.OK), res_rec
    assert res_rec["data"]["recorded_count"] == 2
    assert res_rec["provenance_event_id"] is not None

    # 2. Fail-closed CLI exit 4 on retracted source
    bad_file = tmp_path / "retracted_apr.json"
    write_json(
        bad_file,
        {
            "source_id": "src-retracted01",
            "tool": "rob2",
            "domains": {"D1": "low", "D2": "low", "D3": "low", "D4": "low", "D5": "low"},
        },
    )
    code_blk, res_blk = _run_cli_json(
        capsys,
        ["appraisal", "record", "--workspace", str(ws.root), "--input", str(bad_file), "--json"],
    )
    assert code_blk == int(ExitCode.GATE_BLOCKED)
    assert res_blk["errors"][0]["code"] == "APPRAISAL_SOURCE_RETRACTED_BLOCKED"

    # 3. List with --tool filter
    code_ls, res_ls = _run_cli_json(
        capsys,
        ["appraisal", "list", "--workspace", str(ws.root), "--tool", "rob2", "--json"],
    )
    assert code_ls == int(ExitCode.OK)
    assert res_ls["data"]["count"] == 2
    assert res_ls["data"]["summary"]["high_risk_share"] == 0.5

    # 4. GRADE with live meta_result + workspace appraisals auto-seeding + --sof-out (TR)
    # High-risk study src-rct002 has higher precision (sei=0.08 -> RE weight > 50% of pair) -> -2
    meta_live = run_meta_analysis(
        [
            {"study_id": "src-rct001", "yi": 0.45, "sei": 0.12, "n": 140},
            {"study_id": "src-rct002", "yi": 0.40, "sei": 0.08, "n": 240},
            {"study_id": "src-rct003", "yi": 0.48, "sei": 0.11, "n": 160},
        ],
        measure="smd",
        estimator="reml",
    )
    grade_in = tmp_path / "grade_in.json"
    sof_out = tmp_path / "sof_tr.md"
    write_json(
        grade_in,
        {
            "outcome_name": "Klinik iyileşme",
            "study_design": "rct",
            "meta_result": meta_live,
            "population": "Yetişkin hastalar",
        },
    )
    code_gr, res_gr = _run_cli_json(
        capsys,
        [
            "appraisal",
            "grade",
            "--workspace",
            str(ws.root),
            "--input",
            str(grade_in),
            "--sof-out",
            str(sof_out),
            "--locale",
            "tr",
            "--json",
        ],
    )
    assert code_gr == int(ExitCode.OK), res_gr
    assert sof_out.is_file()
    sof_text = sof_out.read_text(encoding="utf-8")
    assert "## Bulgular Özeti Tablosu (GRADE)" in sof_text
    assert "Yanlılık riski (-2)" in sof_text
    # RE-weighted high-risk share >= 50% -> risk_of_bias=-2 -> final_certainty == low
    assert res_gr["data"]["outcome"]["final_certainty"] == "low"
    assert GradeOutcomeCertainty.model_validate(res_gr["data"]["outcome"]).final_score == 2

    # When high-risk study src-rct002 carries smaller RE weight (~31%, in [25%, 50%)), auto-seeds -1
    meta_smaller_high = run_meta_analysis(
        [
            {"study_id": "src-rct001", "yi": 0.45, "sei": 0.08, "n": 240},
            {"study_id": "src-rct002", "yi": 0.40, "sei": 0.12, "n": 140},
            {"study_id": "src-rct003", "yi": 0.48, "sei": 0.11, "n": 160},
        ],
        measure="smd",
        estimator="reml",
    )
    seeded_small = evaluate_grade_certainty(
        outcome_name="Klinik iyileşme",
        study_design="rct",
        meta_result=meta_smaller_high,
        appraisal_records=load_appraisals(ws),
    )
    rob_small = next(d for d in seeded_small.downgrades if d.domain == "risk_of_bias")
    assert rob_small.applied_adjustment == -1
    assert seeded_small.final_certainty == "moderate"

    # 5. Plot both traffic-light and summary bar via CLI
    tl_out = tmp_path / "cli_figs" / "tl.png"
    sum_out = tmp_path / "cli_figs" / "sum.png"
    code_pl, res_pl = _run_cli_json(
        capsys,
        [
            "appraisal",
            "plot",
            "--workspace",
            str(ws.root),
            "--tool",
            "rob2",
            "--traffic-light-out",
            str(tl_out),
            "--summary-out",
            str(sum_out),
            "--locale",
            "tr",
            "--json",
        ],
    )
    assert code_pl == int(ExitCode.OK), res_pl
    assert Path(res_pl["data"]["traffic_light"]["paths"]["png"]).is_file()
    assert Path(res_pl["data"]["summary_bar"]["paths"]["svg"]).is_file()

    # Missing plot output flags -> exit 2
    code_no_out, res_no_out = _run_cli_json(
        capsys, ["appraisal", "plot", "--workspace", str(ws.root), "--json"]
    )
    assert code_no_out == int(ExitCode.USAGE_ERROR)
    assert res_no_out["errors"][0]["code"] == "MISSING_PLOT_OUTPUT"

    # Full provenance hash-chain still 100% intact after all CLI operations
    assert verify_provenance_chain(ws)["ok"] is True


def test_cli_g5_value_taking_options_parity_layer0_and_lazy_imports() -> None:
    eager = build_parser(eager=True)

    # G5: Root description reflects Layer 0 (zero LLM calls in Layer 0)
    assert "Layer 0" in (eager.description or "")
    assert "Layer 1" not in (eager.description or "")

    # G5: Refreshed _COMMAND_HELP includes appraisal and W3 capabilities
    assert "appraisal" in _COMMAND_HELP
    assert "meta-analysis" in _COMMAND_HELP["stats"].lower()
    assert "analyze" in _COMMAND_HELP["synthesis"].lower()
    assert "stats integrity" in _COMMAND_HELP["check"].lower()

    # G5: Exact 100% parity between _VALUE_TAKING_OPTIONS and live eager argparse tree
    val_opts: set[str] = set()
    bool_opts: set[str] = set()

    def _walk(p: argparse.ArgumentParser) -> None:
        for action in p._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sp in action.choices.values():
                    _walk(sp)
            elif action.option_strings:
                target_set = val_opts if _action_takes_value(action) else bool_opts
                for opt in action.option_strings:
                    target_set.add(opt)

    _walk(eager)
    unconditional_val = val_opts - bool_opts - {"--workspace"}
    mixed_opts = val_opts & bool_opts

    assert unconditional_val - _VALUE_TAKING_OPTIONS == set(), (
        f"Missing from _VALUE_TAKING_OPTIONS: {sorted(unconditional_val - _VALUE_TAKING_OPTIONS)}"
    )
    assert _VALUE_TAKING_OPTIONS - val_opts == set(), (
        f"Stale options in _VALUE_TAKING_OPTIONS: {sorted(_VALUE_TAKING_OPTIONS - val_opts)}"
    )
    assert mixed_opts == set(_COMMAND_SCOPED_VALUE_OPTIONS)

    # Confirm all 10 W3 + 4 W4A flags are present and protected from flag-hoist theft
    required_flags = {
        "--ci",
        "--estimator",
        "--forest-out",
        "--funnel-out",
        "--measure",
        "--ranker",
        "--scale-max",
        "--scale-min",
        "--target-recall",
        "--top",
        "--tool",
        "--sof-out",
        "--traffic-light-out",
        "--summary-out",
    }
    assert required_flags <= _VALUE_TAKING_OPTIONS

    for flag in sorted(required_flags):
        hoisted = _hoist_global_flags(["appraisal", "plot", flag, "--json"])
        # '--json' is the argument value of `flag` and MUST NOT be hoisted to index 0!
        assert hoisted == ["appraisal", "plot", flag, "--json"], f"Flag {flag} leaked --json!"

    # Verify registering cmd_appraisal keeps eager parser construction free of matplotlib
    script = """
import sys
from research_intel.cli.app import build_parser
build_parser(eager=True)
assert "matplotlib" not in sys.modules, "matplotlib eagerly imported!"
print("NO_MATPLOTLIB_OK")
"""
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = {**os.environ, "PYTHONPATH": src_dir}
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "NO_MATPLOTLIB_OK" in proc.stdout
    assert cli_app._find_module_for_command("appraisal") == (
        "research_intel.cli.cmd_appraisal",
        ("appraisal",),
    )
