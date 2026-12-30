"""Wave 1 regression tests for P0/P1 stats integrity, screening, PRISMA flow & export stats.

Covers backlog items:
- R23-003: Linear O(N) HTML comment blanking (ReDoS-free)
- R23-009: stat_op inequality interval algebra (sign-aware, zero bogus rounding INFO)
- R23-010: compare_claim_numbers sign strictness (r/beta), exact </> bounds, 100x scoping
- R23-011: A-GRIMMER decoupled for arbitrary N >= 100 / multi-item Likert & exact n=3 Eisenstein
- R23-012: Paired-t triangle strict cues, two-group/ANCOVA exclusion, df1+1 priority & severity
- R23-013: Blocked/retracted sources excluded from FT/PRISMA, stage-precedence lifecycle sync,
           and superseded auto-advanced TA conflicts in prisma_flow --strict
- R23-024: PRISMA 2020 + RAISE (2025/2026) + Cochrane/Campbell/JBI/CEE 2025 framing (SCHEMA 2.0.0)
- R23-025: Locked claims.jsonl update and atomic locked screening ledger commits
- R23-032: HTML entities, EN/TR thousands, APA 7 clauses, chi2 lowercase n, impossible p < 0 / > 1,
           one-tailed counter, unanchored z, +/-80-char non-Pearson r, pipe-table count/rate fixes,
           negative GRIM sums, cohen_kappa 0/0 -> None, exact Gamma Hedges J(df)
- R23-033: 3-class + binary screening agreement (no hidden uncertain conflicts) & paradox gating
"""

from __future__ import annotations

import inspect
import json
import math
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from research_intel.audit import screening as screening_mod
from research_intel.audit.screening import (
    ScreeningBlockedError,
    ScreeningError,
    init_rubric,
    load_screening_records,
    prepare_screening,
    record_screening,
    resolve_screening,
    screening_ledger_path,
    screening_stats,
)
from research_intel.audit.stats_integrity import (
    audit_claims,
    audit_text,
    check_table,
    compare_claim_numbers,
    extract_stat_results,
    grim_check,
    grimmer_check,
    normalize_text,
    parse_number,
    parse_pipe_tables,
)
from research_intel.core.io_utils import write_jsonl
from research_intel.core.workspace import Workspace
from research_intel.export.prisma_flow import (
    compute_prisma_counts,
    export_prisma_flow,
    validate_prisma_flow_counts,
)
from research_intel.export.stats import cohen_kappa
from research_intel.export.stats_agreement import KAPPA_PREVALENCE_PARADOX_WARNING
from research_intel.export.stats_extended import hedges_j, t_test_two_sample
from research_intel.schemas import screening as screening_schema_mod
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
    EvidenceTier,
    VerificationStatus,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan


def _make_source(
    source_id: str,
    citekey: str,
    *,
    lifecycle: str = "verified",
    tier: EvidenceTier = EvidenceTier.L2_ABSTRACT_ONLY,
    retraction_status: str = "clean",
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=f"Study {citekey} on Evidence Grounding",
            author=[CslAuthor(family=citekey, given="A.")],
            issued=CslIssued(date_parts=[[2024]]),
            abstract=f"Abstract for {citekey}.",
        ),
        identifiers=SourceIdentifiers(doi=f"10.1000/{citekey.lower()}"),
        evidence_tier=tier,
        lifecycle_status=lifecycle,  # type: ignore[arg-type]
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status=retraction_status,  # type: ignore[arg-type]
        ),
        files=SourceFiles(ingest_method="abstract_only"),
    )


def _init_review_ws(
    tmp_path: Path,
    sources: list[SourceRecord],
    *,
    auto_advance: bool = False,
) -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / "ws-review", pack_id="literature-review", locale="en", title="Review"
    )
    ws.save_catalog(SourceCatalog(sources=sources))
    init_rubric(
        ws,
        {
            "rubric_id": "w1-rubric",
            "rubric_version": "1.0.0",
            "framework": "PICO",
            "research_question": "Does evidence grounding reduce errors?",
            "auto_advance_uncertain_title_abstract": auto_advance,
            "criteria": [
                {
                    "criterion_id": "pop-1",
                    "element": "Population",
                    "include": "Empirical academic studies.",
                    "exclude": "Opinion pieces.",
                    "exclusion_reason_code": "wrong_publication_type",
                }
            ],
        },
    )
    return ws


# ---------------------------------------------------------------------------
# R23-009: stat_op inequality interval algebra
# ---------------------------------------------------------------------------


def test_r23_009_stat_op_inequalities_positive_and_negative() -> None:
    # Valid inequalities must pass with zero ERROR/WARNING and zero bogus rounding INFO
    for valid_text in (
        "All t(48) > 2.00, p < .001.",
        "All t(48) < -2.50, p < .001.",
        "F(1, 40) < 1.50, p = .45.",
        "chi2(2) > 10.0, p < .01.",
        "r(48) > 0.50, p < .001.",
        "t(48) < 0.00, p = .01.",
    ):
        rep = audit_text(valid_text, lang="en", checks=["statcheck"])
        assert rep["counters"]["statcheck_results"] == 1, valid_text
        assert rep["counters"]["statcheck_consistent"] == 1, valid_text
        assert rep["findings"] == [], (valid_text, rep["findings"])

    # Invalid inequalities that contradict p-value decision MUST fire STATCHECK_DECISION_ERROR
    for bad_text in (
        "All t(48) < -4.00, p > .05.",
        "All t(48) > 4.00, p > .05.",
        "F(1, 40) < 1.50, p < .001.",
        "r(48) < -0.50, p > .05.",
    ):
        rep = audit_text(bad_text, lang="en", checks=["statcheck"])
        assert any(
            f["code"] == "STATCHECK_DECISION_ERROR" and f["severity"] == "ERROR"
            for f in rep["findings"]
        ), (bad_text, rep["findings"])

    # Non-decision mismatch on inequality still warns
    rep_incons = audit_text("F(1, 40) > 4.00, p = .06.", lang="en", checks=["statcheck"])
    assert any(f["code"] == "STATCHECK_INCONSISTENCY" for f in rep_incons["findings"])


# ---------------------------------------------------------------------------
# R23-010: compare_claim_numbers 3-way bypass closure
# ---------------------------------------------------------------------------


def test_r23_010_compare_claim_numbers_sign_bounds_and_100x() -> None:
    # 1. Sign reversal on r and beta MUST be flagged as contradiction
    c_r = compare_claim_numbers("We found r = 0.45.", ["Correlation was r = -0.45."], lang="en")
    assert len(c_r["contradictions"]) == 1
    assert c_r["contradictions"][0]["key"] == "r"

    c_b = compare_claim_numbers("Slope β = 0.35.", ["Regression gave β = -0.35."], lang="en")
    assert len(c_b["contradictions"]) == 1
    assert c_b["contradictions"][0]["key"] == "β"

    # 2. Strict < / > bounds MUST NOT be inflated by half_ulp
    c_p1 = compare_claim_numbers(
        "Effect was significant (p < 0.05).", ["Result was p = 0.054."], lang="en"
    )
    assert len(c_p1["contradictions"]) == 1
    c_p2 = compare_claim_numbers(
        "Effect was significant (p < 0.05).", ["Result was p = 0.051."], lang="en"
    )
    assert len(c_p2["contradictions"]) == 1
    c_p3 = compare_claim_numbers(
        "Effect was significant (p < 0.05).", ["Result was p > 0.05."], lang="en"
    )
    assert len(c_p3["contradictions"]) == 1
    # Truly consistent p < 0.05 vs p = 0.042 passes cleanly
    c_pok = compare_claim_numbers(
        "Effect was significant (p < 0.05).", ["Result was p = 0.042."], lang="en"
    )
    assert c_pok["contradictions"] == []

    # 3. 100x scale tolerance strictly restricted to % <-> R2/eta2/omega2/proportion
    c_wild = compare_claim_numbers(
        "Result was p = 0.45.", ["Sample N = 45 (50% female), p = 0.003."], lang="en"
    )
    assert len(c_wild["contradictions"]) == 1
    assert c_wild["contradictions"][0]["key"] == "p"

    c_r_pct = compare_claim_numbers(
        "Correlation was r = 0.50.", ["Sample was 50% female, r = 0.10."], lang="en"
    )
    assert len(c_r_pct["contradictions"]) == 1

    # Valid dual % <-> R2 equivalence still passes in both directions
    c_dual = compare_claim_numbers(
        "The model reached R2 = 0.63.", ["The model explained 63% of variance."], lang="en"
    )
    assert c_dual["contradictions"] == []
    assert c_dual["ungrounded"] == []

    # Decimal(0) lower bound must not trigger falsy bug
    c_zero = compare_claim_numbers("Mean M = 0.00.", ["Mean M = 0.00."], lang="en")
    assert c_zero["contradictions"] == []


# ---------------------------------------------------------------------------
# R23-011 & R23-032(SI-11): A-GRIMMER for N >= 100, n = 3 Eisenstein, neg GRIM
# ---------------------------------------------------------------------------


def test_r23_011_agrimmer_large_n_eisenstein_n3_and_negative_grim() -> None:
    # N = 100: GRIM is not_applicable, but A-GRIMMER catches impossible SD = 0.05 (SD_min = 0.50)
    assert grim_check("3.45", 100)["status"] == "not_applicable"
    g100_bad = grimmer_check("3.45", "0.05", 100)
    assert g100_bad["status"] == "inconsistent"
    assert g100_bad["consistent"] is False
    assert grimmer_check("3.45", "0.50", 100)["status"] == "consistent"

    # 5-item Likert scale with N = 20 (granularity g = 100 >= 10^2)
    g_likert = grimmer_check("3.45", "0.01", 20, items=5)
    assert g_likert["status"] == "inconsistent"
    assert g_likert["consistent"] is False
    assert grimmer_check("3.45", "0.09", 20, items=5)["status"] == "consistent"

    # Arbitrary large N = 100_000 (uses O(1) minimum-variance bound, finishes in milliseconds)
    t0 = time.perf_counter()
    g_huge_bad = grimmer_check("3.45", "0.05", 100_000)
    g_huge_ok = grimmer_check("3.45", "0.50", 100_000)
    g_huge_int = grimmer_check("3.00", "0.01", 100_000)
    assert time.perf_counter() - t0 < 1.0
    assert g_huge_bad["status"] == "inconsistent"
    assert g_huge_ok["status"] == "consistent"
    assert g_huge_int["status"] == "consistent"

    # audit_text no longer skips A-GRIMMER when GRIM is not_applicable
    rep_n100 = audit_text(
        "Scale scores (N = 100) showed M = 3.45, SD = 0.05.",
        lang="en",
        checks=["grim", "grimmer"],
    )
    assert any(f["code"] == "GRIMMER_INCONSISTENT" for f in rep_n100["findings"])

    # n = 3 exact Eisenstein norm: C = 4 (SD 1.41), C = 10 (SD 2.24), C = 20 (SD 3.16) impossible
    g3_c4_no_probe = grimmer_check("0.00", "1.41", 3, probe_population=False)
    assert g3_c4_no_probe["status"] == "inconsistent"
    g3_c4_probe = grimmer_check("0.00", "1.41", 3, probe_population=True)
    # Population SD for [-2, 1, 1] is sqrt(6/3) = 1.414 -> 1.41, while sample SD is impossible!
    assert g3_c4_probe["status"] == "population_sd_suspected"
    assert g3_c4_probe["consistent"] is False
    assert grimmer_check("0.00", "2.24", 3)["status"] == "inconsistent"
    assert grimmer_check("0.00", "3.16", 3)["status"] == "inconsistent"
    # Valid n = 3 integer sample [-1, 0, 1] -> M = 0.00, sample SD = 1.00
    assert grimmer_check("0.00", "1.00", 3)["status"] == "consistent"

    # SI-11: negative GRIM mean returns negative sum_candidates
    neg_grim = grim_check("-1.25", 12)
    assert neg_grim["consistent"] is True
    assert neg_grim["sum_candidates"] == [-15]


# ---------------------------------------------------------------------------
# R23-012: Paired-t triangle hardening
# ---------------------------------------------------------------------------


def test_r23_012_paired_t_triangle_strict_cues_df1_and_severity() -> None:
    # Independent unequal-n pretest comparison must NOT fire PAIRED_T_IMPOSSIBLE_CORRELATION
    rep_indep = audit_text(
        "Pretest scores differed between Group A (M = 10.0, SD = 2.0) and "
        "Group B (M = 11.0, SD = 2.0), t(58) = 1.68, p = .098.",
        lang="en",
        checks=["statcheck"],
    )
    assert not any(f["code"] == "PAIRED_T_IMPOSSIBLE_CORRELATION" for f in rep_indep["findings"])

    # ANCOVA pre-post context must be excluded
    rep_ancova = audit_text(
        "An ANCOVA pre-post comparison yielded M_pre = 18.40 (SD_pre = 3.12) and "
        "M_post = 21.05 (SD_post = 3.45), t(63) = 2.84, p = .006.",
        lang="en",
        checks=["statcheck"],
    )
    assert not any(f["code"] == "PAIRED_T_IMPOSSIBLE_CORRELATION" for f in rep_ancova["findings"])

    # Attrition: N = 100 enrolled, complete-case paired t(49) -> pair count is df1 + 1 = 50!
    # SD_diff = 2.0 * sqrt(50) / 3.60 = 3.928 <= 2.0 + 2.0 = 4.0 (valid at n=50, impossible at 100)
    rep_attrition = audit_text(
        "We enrolled N = 100 students. In a paired-samples t-test on complete cases, "
        "M_pre = 10.00 (SD_pre = 2.00) increased to M_post = 12.00 (SD_post = 2.00), "
        "t(49) = 3.60, p < .001.",
        lang="en",
        checks=["statcheck"],
    )
    assert not any(
        f["code"] == "PAIRED_T_IMPOSSIBLE_CORRELATION" for f in rep_attrition["findings"]
    )

    # Heuristic paired match (generic M/SD without _pre/_post or arrow) downgrades to WARNING
    rep_heur = audit_text(
        "In a paired-samples t-test, scores rose from M = 18.40 (SD = 3.12) "
        "to M = 21.05 (SD = 3.45), t(63) = 2.84, p = .006.",
        lang="en",
        checks=["statcheck"],
    )
    paired_f = [f for f in rep_heur["findings"] if f["code"] == "PAIRED_T_IMPOSSIBLE_CORRELATION"]
    assert len(paired_f) == 1
    assert paired_f[0]["severity"] == "WARNING"
    assert paired_f[0]["details"]["extraction_mode"] == "heuristic"


# ---------------------------------------------------------------------------
# R23-003, R23-025, R23-032: ReDoS, HTML entities, thousands, APA 7, z/r, tables, stats
# ---------------------------------------------------------------------------


def test_r23_003_and_r23_032_parsing_redos_entities_tables_and_stats(tmp_path: Path) -> None:
    # R23-003: HTML comment ReDoS eliminated (O(N) linear)
    evil = "<!-- " * 4000
    t0 = time.perf_counter()
    norm_evil = normalize_text(evil)
    assert time.perf_counter() - t0 < 1.0
    assert len(norm_evil) == len(evil)

    # SI-05: HTML entities with normal spaces (&lt;, &gt;, &le;, &ge;, &minus;)
    rep_ent = audit_text(
        "Results: t(48) = 2.45, p &lt; .05; t(48) = &minus;2.45, p = .018; "
        "F(1, 40) &gt; 4.50, p &lt; .05.",
        lang="en",
        checks=["statcheck"],
    )
    assert rep_ent["counters"]["statcheck_results"] == 3
    assert rep_ent["counters"]["statcheck_consistent"] == 3

    # SI-06: EN thousands separators in M and chi2 (31261/25 = 1250.44 is GRIM-valid;
    # previously truncated to "1,250" -> Decimal("1.250") which falsely failed GRIM!)
    assert parse_number("1,250.44", lang="en") is not None
    assert parse_number("1,250.44", lang="en").value == Decimal("1250.44")  # type: ignore[union-attr]
    assert parse_number("1,250", lang="en").value == Decimal("1250")  # type: ignore[union-attr]
    assert parse_number("1,250", lang="en").decimals == 0  # type: ignore[union-attr]
    rep_thou = audit_text(
        "Sample n = 25 had M = 1,250.44, SD = 120.30 and chi2(2) = 1,245.6, p < .001.\n\n"
        "Integer mean with thousands comma: n = 25, M = 1,250.",
        lang="en",
        checks=["statcheck", "grim"],
    )
    assert rep_thou["counters"]["statcheck_results"] == 1
    assert rep_thou["counters"]["statcheck_consistent"] == 1
    assert not any(f["code"] == "GRIM_INCONSISTENT" for f in rep_thou["findings"])

    # SI-07: APA 7 intermediate d / MSE / CI, lowercase chi2 n, optional df=
    apa_text = (
        "t(48) = 0.50, d = 0.14, p = .001; "
        "F(2, 45) = 0.50, MSE = 1.2, p = .001; "
        "t(df = 48) = 2.45, 95% CI [0.12, 1.45], p = .018; "
        "chi2(1, n = 100) = 0.20, p = .001."
    )
    ext = extract_stat_results(normalize_text(apa_text), lang="en")
    assert len(ext) == 4
    chi_res = next(r for r in ext if r.test == "chi2")
    assert chi_res.n_total == 100

    # SI-08: Impossible strict inequalities p < 0 and p > 1
    rep_imp = audit_text(
        "t(100) = 15.00, p < .000; t(50) = 0.00, p > 1.00.",
        lang="en",
        checks=["statcheck"],
    )
    imp = [f for f in rep_imp["findings"] if f["code"] == "IMPOSSIBLE_STAT"]
    assert len(imp) == 2

    # SI-09: One-tailed matched increments statcheck_consistent; unanchored z & non-Pearson r safe
    rep_1t = audit_text(
        "A one-tailed test showed t(48) = 1.80, p = .039.", lang="en", checks=["statcheck"]
    )
    assert rep_1t["counters"]["statcheck_consistent"] == 1
    assert rep_1t["stat_results"][0]["consistent"] is True
    assert rep_1t["stat_results"][0]["decision_error"] is False

    rep_z_phys = audit_text("At depth z = 10, p = 0.50.", lang="en", checks=["statcheck"])
    assert rep_z_phys["counters"]["statcheck_results"] == 0

    rep_r_np = audit_text(
        "We found r = 0.35, p = .045 (N = 30, Spearman rank correlation). "
        "Partial correlation yielded r = 0.35, p = .045, N = 30.",
        lang="en",
        checks=["statcheck"],
    )
    assert rep_r_np["counters"]["statcheck_results"] == 0

    # SI-10: Pipe-table non-additive column (Days) skipped; inferred generic int -> WARNING
    tbl_days = parse_pipe_tables(
        "| Group | Days | Widgets |\n"
        "| --- | ---: | ---: |\n"
        "| A | 30 | 30 |\n"
        "| B | 30 | 30 |\n"
        "| Total | 30 | 30 |\n"
    )[0]
    f_tbl = check_table(tbl_days, lang="en")
    assert not any(f["details"].get("column") == "Days" for f in f_tbl)
    widg = [f for f in f_tbl if f["details"].get("column") == "Widgets"]
    assert len(widg) == 1 and widg[0]["severity"] == "WARNING"

    # SI-10b: Mismatch-rate basis selects column (2/6 = 33%) over row (1/2 = 50% when fewer checked)
    tbl_rate = parse_pipe_tables(
        "| Stratum | Pass (n = 100) | Fail (n = 100) | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| R1 | 20 (20.0%) | 20 (20.0%) | 40 |\n"
        "| R2 | 30 (30.0%) | 30 (30.0%) | - |\n"
        "| R3 | 50 (50.0%) | 50 (50.0%) | - |\n"
    )[0]
    f_rate = check_table(tbl_rate, lang="en")
    assert not any(f["code"] == "TABLE_PCT_COUNT_MISMATCH" for f in f_rate)

    # SI-12: cohen_kappa 0/0 returns None (RFC-8259 safe) & exact Gamma Hedges J(df)
    k0 = cohen_kappa(["a", "a", "a"], ["a", "a", "a"])
    assert k0["kappa"] is None
    assert k0["kappa_ci"] is None
    assert k0["kappa_ci95"] is None
    assert "note" in k0
    json.dumps(k0, allow_nan=False)

    assert math.isclose(hedges_j(2.0), 1.0 / math.sqrt(math.pi), rel_tol=1e-12)
    assert math.isclose(hedges_j(1e6), 1.0 - 0.75 / 1e6, rel_tol=1e-11)
    tt = t_test_two_sample([1.0, 2.0], [3.0, 5.0], equal_var=True)
    assert tt["cohens_d"] is not None and tt["hedges_g"] is not None
    assert math.isclose(tt["hedges_g"], tt["cohens_d"] * hedges_j(2.0), rel_tol=1e-12)

    # R23-025: audit_claims(update=True) locks claims.jsonl via workspace_file_lock
    ws = Workspace.init_workspace(tmp_path / "ws-lock", locale="en", title="Lock Test")
    ws.save_catalog(SourceCatalog(sources=[_make_source("src-lock-01", "Lock2024")]))
    ev = EvidenceUnit(
        evidence_id="ev-lock-001",
        source_id="src-lock-01",
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        kind="finding",
        verbatim_quote="Correlation r = -0.45.",
        anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
        anchor_verified=True,
    )
    clm = ClaimRecord(
        claim_id="clm-lock-001",
        statement="Correlation was r = 0.45.",
        modality="correlational",
        strongest_evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        evidence_links=[EvidenceLink(evidence_id="ev-lock-001", relation="supports")],
        entailment=ClaimEntailment(
            status=EntailmentStatus.SUPPORTED, deterministic_numbers_ok=True
        ),
    )
    write_jsonl(ws.evidence_path, [ev])
    write_jsonl(ws.claims_path, [clm])
    res_ac = audit_claims(ws, update=True)
    assert res_ac["claims_updated"] == ["clm-lock-001"]
    assert Path(f"{ws.claims_path}.lock").exists()


# ---------------------------------------------------------------------------
# R23-013, R23-024, R23-033: Screening, PRISMA flow, 3-class agreement, paradox
# ---------------------------------------------------------------------------


def test_r23_013_retracted_excluded_from_ft_prisma_and_stage_precedence(tmp_path: Path) -> None:
    s1 = _make_source("src-paper-01", "PaperOne2024")
    s2 = _make_source("src-paper-02", "PaperTwo2024")
    s3 = _make_source("src-paper-03", "PaperThree2024")
    ws = _init_review_ws(tmp_path, [s1, s2, s3], auto_advance=True)

    # TA: s1 & s2 agreed include; s3 conflict (include vs uncertain -> auto-advances to FT)
    ta_a = prepare_screening(ws, stage="title_abstract", slot="a")
    ta_b = prepare_screening(ws, stage="title_abstract", slot="b")
    record_screening(
        ws,
        {
            "batch_id": ta_a["batch_id"],
            "slot": "a",
            "batch_sha256": ta_a["batch_sha256"],
            "screener_id": "rev-a",
            "screener_kind": "human",
            "votes": [
                {"source_id": "src-paper-01", "decision": "include"},
                {"source_id": "src-paper-02", "decision": "include"},
                {"source_id": "src-paper-03", "decision": "include"},
            ],
        },
    )
    record_screening(
        ws,
        {
            "batch_id": ta_b["batch_id"],
            "slot": "b",
            "batch_sha256": ta_b["batch_sha256"],
            "screener_id": "rev-b",
            "screener_kind": "human",
            "votes": [
                {"source_id": "src-paper-01", "decision": "include"},
                {"source_id": "src-paper-02", "decision": "include"},
                {"source_id": "src-paper-03", "decision": "uncertain"},
            ],
        },
    )

    # Retract s1 AFTER title/abstract screening!
    cat = ws.load_catalog()
    rec1 = cat.get_by_id("src-paper-01")
    assert rec1 is not None
    rec1.lifecycle_status = "blocked_retracted"
    rec1.evidence_tier = EvidenceTier.RETRACTED_BLOCKED
    rec1.verification.retraction_status = "retracted"
    ws.save_catalog(cat)

    # 1. prepare_screening(full_text) MUST exclude retracted src-paper-01!
    ft_a = prepare_screening(ws, stage="full_text", slot="a")
    ft_b = prepare_screening(ws, stage="full_text", slot="b")
    assert ft_a["source_ids"] == ["src-paper-02", "src-paper-03"]

    # Complete FT: s2 agreed include, s3 agreed exclude
    for prep, slot, sid in ((ft_a, "a", "rev-a"), (ft_b, "b", "rev-b")):
        record_screening(
            ws,
            {
                "batch_id": prep["batch_id"],
                "slot": slot,
                "batch_sha256": prep["batch_sha256"],
                "screener_id": sid,
                "screener_kind": "human",
                "votes": [
                    {"source_id": "src-paper-02", "decision": "include"},
                    {
                        "source_id": "src-paper-03",
                        "decision": "exclude",
                        "exclusion_reason": "wrong_publication_type",
                    },
                ],
            },
        )
    assert ws.load_catalog().get_by_id("src-paper-03").lifecycle_status == "screened_out"  # type: ignore[union-attr]

    # 2. PRISMA flow: s1 is NEVER included (counted under retracted_or_corrupted), AND
    #    s3's auto-advanced TA conflict is superseded by finalized FT -> --strict passes!
    counts = compute_prisma_counts(ws)
    om = counts["other_methods"]
    assert om["reports_included"] == 1  # only s2!
    assert om["exclusion_reasons"]["retracted_or_corrupted"] == 1
    assert counts["conflicts_pending"]["title_abstract"] == 0
    flow_strict = export_prisma_flow(ws, fmt="both", strict=True)
    assert flow_strict["ok"] is True, flow_strict["errors"]

    # 3. Resolving old TA conflict for s3 as 'include' MUST NOT revert FT 'screened_out'!
    res_ta = resolve_screening(
        ws,
        {
            "resolutions": [
                {
                    "source_id": "src-paper-03",
                    "stage": "title_abstract",
                    "final_decision": "include",
                    "resolver_kind": "human",
                    "resolver_id": "pi-human",
                    "rationale": "Historical TA conflict audit resolution.",
                }
            ]
        },
    )
    assert any(w["code"] == "SUPERSEDED_BY_FULL_TEXT_DECISION" for w in res_ta["warnings"])
    assert ws.load_catalog().get_by_id("src-paper-03").lifecycle_status == "screened_out"  # type: ignore[union-attr]

    # 4. If FT-included s2 is later retracted, PRISMA NEVER includes it and fails closed!
    cat2 = ws.load_catalog()
    rec2 = cat2.get_by_id("src-paper-02")
    assert rec2 is not None
    rec2.lifecycle_status = "blocked_retracted"
    rec2.evidence_tier = EvidenceTier.RETRACTED_BLOCKED
    ws.save_catalog(cat2)
    counts_post = compute_prisma_counts(ws)
    assert counts_post["other_methods"]["reports_included"] == 0
    assert counts_post["blocked_included_source_ids"] == ["src-paper-02"]
    errs_post, _ = validate_prisma_flow_counts(counts_post)
    assert any("retracted or unverified" in e for e in errs_post)


def test_r23_033_and_r23_024_screening_agreement_paradox_locking_and_framing(
    tmp_path: Path,
) -> None:
    # 1. (include, uncertain) conflict must NOT inflate agreement to kappa=AC1=1.0
    sources = [_make_source(f"src-a-{i:02d}", f"A2024_{i:02d}") for i in range(20)]
    ws = _init_review_ws(tmp_path / "unc", sources)
    ta_a = prepare_screening(ws, stage="title_abstract", slot="a")
    ta_b = prepare_screening(ws, stage="title_abstract", slot="b")

    votes_a: list[dict[str, Any]] = []
    votes_b: list[dict[str, Any]] = []
    for i, src in enumerate(sources):
        if i < 2:
            votes_a.append({"source_id": src.source_id, "decision": "include"})
            votes_b.append({"source_id": src.source_id, "decision": "include"})
        elif i == 2:
            # Conflict: (include, uncertain)
            votes_a.append({"source_id": src.source_id, "decision": "include"})
            votes_b.append({"source_id": src.source_id, "decision": "uncertain"})
        else:
            votes_a.append(
                {
                    "source_id": src.source_id,
                    "decision": "exclude",
                    "exclusion_reason": "wrong_publication_type",
                }
            )
            votes_b.append(
                {
                    "source_id": src.source_id,
                    "decision": "exclude",
                    "exclusion_reason": "wrong_publication_type",
                }
            )
    record_screening(
        ws,
        {
            "batch_id": ta_a["batch_id"],
            "slot": "a",
            "batch_sha256": ta_a["batch_sha256"],
            "screener_id": "rev-a",
            "screener_kind": "human",
            "votes": votes_a,
        },
    )
    record_screening(
        ws,
        {
            "batch_id": ta_b["batch_id"],
            "slot": "b",
            "batch_sha256": ta_b["batch_sha256"],
            "screener_id": "rev-b",
            "screener_kind": "human",
            "votes": votes_b,
        },
    )
    # Lock file created for atomic batch commit
    assert Path(f"{screening_ledger_path(ws)}.lock").exists()
    assert len(load_screening_records(ws)) == 40

    st = screening_stats(ws, stage="title_abstract")
    agr = st["stages"]["title_abstract"]["agreement"]
    assert agr["categories"] == ["include", "exclude", "uncertain"]
    assert agr["observed_agreement"] == pytest.approx(19 / 20)
    assert agr["cohen_kappa"] < 1.0
    assert agr["gwet_ac1"] < 1.0
    assert agr["uncertain_collapsed_pairs"] == 1
    assert agr["binary_advance_agreement"]["observed_agreement"] == pytest.approx(1.0)
    assert agr["binary_advance_agreement"]["uncertain_collapsed_pairs"] == 1
    assert agr["three_class_agreement"]["observed_agreement"] == pytest.approx(19 / 20)

    # 2. Perfect agreement with skewed prevalence [[2, 0], [0, 18]] (kappa = 1.0, PI = -0.80)
    #    MUST NOT emit KAPPA_PREVALENCE_PARADOX_WARNING!
    sources2 = [_make_source(f"src-b-{i:02d}", f"B2024_{i:02d}") for i in range(20)]
    ws2 = _init_review_ws(tmp_path / "perf", sources2)
    p2_a = prepare_screening(ws2, stage="title_abstract", slot="a")
    p2_b = prepare_screening(ws2, stage="title_abstract", slot="b")
    perf_votes = [
        {"source_id": s.source_id, "decision": "include"}
        if i < 2
        else {
            "source_id": s.source_id,
            "decision": "exclude",
            "exclusion_reason": "wrong_publication_type",
        }
        for i, s in enumerate(sources2)
    ]
    for prep, slot, sid in ((p2_a, "a", "rev-a"), (p2_b, "b", "rev-b")):
        record_screening(
            ws2,
            {
                "batch_id": prep["batch_id"],
                "slot": slot,
                "batch_sha256": prep["batch_sha256"],
                "screener_id": sid,
                "screener_kind": "human",
                "votes": perf_votes,
            },
        )
    st2 = screening_stats(ws2, stage="title_abstract")
    agr2 = st2["stages"]["title_abstract"]["agreement"]
    assert agr2["cohen_kappa"] == pytest.approx(1.0)
    assert agr2["prevalence_index"] == pytest.approx(-0.80)
    assert not any(w["code"] == KAPPA_PREVALENCE_PARADOX_WARNING for w in st2["warnings"])

    # 3. R23-024: PRISMA-trAIce 2025 disavowal reframed & SCHEMA_VERSION == "2.0.0" preserved
    assert SCHEMA_VERSION == "2.0.0"
    assert "trAIce" not in inspect.getsource(screening_schema_mod)
    assert "trAIce" not in inspect.getsource(screening_mod)
    with pytest.raises(ScreeningBlockedError) as exc_info:
        resolve_screening(
            ws2,
            {
                "resolutions": [
                    {
                        "source_id": "src-b-00",
                        "stage": "title_abstract",
                        "final_decision": "include",
                        "resolver_kind": "llm_model",
                        "resolver_id": "bot",
                        "rationale": "AI attempt",
                    }
                ]
            },
        )
    assert "RAISE" in str(exc_info.value)
    assert "trAIce" not in str(exc_info.value)

    # Confirm invalid stage still raises ScreeningError
    with pytest.raises(ScreeningError):
        screening_stats(ws2, stage="invalid")


def test_r23_013_unverified_candidate_ta_screening_sync_ft_block_and_prisma_counts(
    tmp_path: Path,
) -> None:
    def _unverified(
        source_id: str,
        citekey: str,
        *,
        lifecycle: str = "candidate",
        tier: EvidenceTier = EvidenceTier.UNVERIFIED_BLOCKED,
        retraction_status: str = "unchecked",
    ) -> SourceRecord:
        src = _make_source(
            source_id,
            citekey,
            lifecycle=lifecycle,
            tier=tier,
            retraction_status=retraction_status,
        )
        src.verification.status = (
            VerificationStatus.RETRACTED_BLOCKED
            if tier == EvidenceTier.RETRACTED_BLOCKED
            else VerificationStatus.UNVERIFIED
        )
        return src

    cand_in = _unverified("src-cand-in", "CandIn2026")
    cand_out = _unverified("src-cand-out", "CandOut2026")
    cand_conflict = _unverified("src-cand-conflict", "CandConflict2026")
    cand_retracted = _unverified(
        "src-cand-ret",
        "CandRet2026",
        lifecycle="candidate",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        retraction_status="retracted",
    )
    blocked_unv = _unverified(
        "src-blocked-unv",
        "BlockedUnv2026",
        lifecycle="blocked_unverified",
        tier=EvidenceTier.UNVERIFIED_BLOCKED,
    )
    verified_ok = _make_source(
        "src-verified-ok",
        "VerifiedOk2026",
        lifecycle="verified",
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
    )
    ws = _init_review_ws(
        tmp_path,
        [cand_in, cand_out, cand_conflict, cand_retracted, blocked_unv, verified_ok],
        auto_advance=False,
    )

    # 1. Pre-screening PRISMA counts: unverified candidates await screening, while retracted
    #    and blocked_unverified are removed before screening.
    pre_counts = compute_prisma_counts(ws)
    pre_om = pre_counts["other_methods"]
    assert pre_om["records_identified"] == 6
    assert pre_om["records_awaiting_screening"] == 4
    assert pre_om["other_removed_before_screening"] == 2
    assert validate_prisma_flow_counts(pre_counts)[0] == []

    # 2. prepare_screening(title_abstract) admits freshly discovered unverified candidates
    #    while strictly excluding RETRACTED_BLOCKED and blocked_unverified.
    ta_a = prepare_screening(ws, stage="title_abstract", slot="a")
    ta_b = prepare_screening(ws, stage="title_abstract", slot="b")
    expected_ta = ["src-cand-conflict", "src-cand-in", "src-cand-out", "src-verified-ok"]
    assert ta_a["source_ids"] == expected_ta
    assert ta_b["source_ids"] == expected_ta

    rec_a = record_screening(
        ws,
        {
            "batch_id": ta_a["batch_id"],
            "slot": "a",
            "batch_sha256": ta_a["batch_sha256"],
            "screener_id": "rev-a",
            "screener_kind": "human",
            "votes": [
                {"source_id": "src-cand-conflict", "decision": "include"},
                {"source_id": "src-cand-in", "decision": "include"},
                {
                    "source_id": "src-cand-out",
                    "decision": "exclude",
                    "exclusion_reason": "wrong_publication_type",
                },
                {"source_id": "src-verified-ok", "decision": "include"},
            ],
        },
    )
    assert rec_a["catalog_updated"] == []

    rec_b = record_screening(
        ws,
        {
            "batch_id": ta_b["batch_id"],
            "slot": "b",
            "batch_sha256": ta_b["batch_sha256"],
            "screener_id": "rev-b",
            "screener_kind": "human",
            "votes": [
                {
                    "source_id": "src-cand-conflict",
                    "decision": "exclude",
                    "exclusion_reason": "wrong_publication_type",
                },
                {"source_id": "src-cand-in", "decision": "include"},
                {
                    "source_id": "src-cand-out",
                    "decision": "exclude",
                    "exclusion_reason": "wrong_publication_type",
                },
                {"source_id": "src-verified-ok", "decision": "include"},
            ],
        },
    )
    assert sorted(rec_b["catalog_updated"]) == ["src-cand-in", "src-cand-out", "src-verified-ok"]
    assert rec_b["warnings"] == []
    cat_after_ta = ws.load_catalog()
    assert cat_after_ta.get_by_id("src-cand-in").lifecycle_status == "screened_in"  # type: ignore[union-attr]
    assert cat_after_ta.get_by_id("src-cand-out").lifecycle_status == "screened_out"  # type: ignore[union-attr]
    assert cat_after_ta.get_by_id("src-cand-conflict").lifecycle_status == "candidate"  # type: ignore[union-attr]

    # Pending TA conflict on unverified candidate is visible in PRISMA counts
    mid_counts = compute_prisma_counts(ws)
    assert mid_counts["conflicts_pending"]["title_abstract"] == 1
    assert mid_counts["other_methods"]["records_awaiting_screening"] == 1

    # Human tie-break at TA syncs unverified candidate -> screened_in
    res_ta = resolve_screening(
        ws,
        {
            "resolutions": [
                {
                    "source_id": "src-cand-conflict",
                    "stage": "title_abstract",
                    "final_decision": "include",
                    "resolver_kind": "human",
                    "resolver_id": "pi-human",
                    "rationale": "Candidate meets PICO inclusion criteria for full-text check.",
                }
            ]
        },
    )
    assert res_ta["catalog_updated"] == ["src-cand-conflict"]
    assert res_ta["warnings"] == []
    assert ws.load_catalog().get_by_id("src-cand-conflict").lifecycle_status == "screened_in"  # type: ignore[union-attr]

    # 3. Full-text screening MUST still strictly block UNVERIFIED_BLOCKED sources!
    ft_a = prepare_screening(ws, stage="full_text", slot="a")
    assert ft_a["source_ids"] == ["src-verified-ok"]

    # PRISMA counts NEVER admit unverified sources into reports_included or awaiting FT
    ft_counts = compute_prisma_counts(ws)
    ft_om = ft_counts["other_methods"]
    assert ft_om["records_screened"] == 4
    assert ft_om["records_excluded_title_abstract"] == 1
    assert ft_om["reports_sought"] == 3
    assert ft_om["reports_awaiting_assessment"] == 1
    assert ft_om["reports_excluded_fulltext"] == 2
    assert ft_om["exclusion_reasons"] == {"retracted_or_corrupted": 2}
    assert ft_om["reports_included"] == 0
    assert validate_prisma_flow_counts(ft_counts)[0] == []

    # 4. Once verified, cand_in enters FT; if later downgraded back to UNVERIFIED_BLOCKED
    #    after FT include, PRISMA fails closed and never counts it in reports_included.
    cat_v = ws.load_catalog()
    rec_in = cat_v.get_by_id("src-cand-in")
    assert rec_in is not None
    rec_in.evidence_tier = EvidenceTier.L2_ABSTRACT_ONLY
    rec_in.verification.status = VerificationStatus.VERIFIED
    cat_v.upsert(rec_in)
    ws.save_catalog(cat_v)

    ft_a2 = prepare_screening(ws, stage="full_text", slot="a")
    ft_b2 = prepare_screening(ws, stage="full_text", slot="b")
    assert ft_a2["source_ids"] == ["src-cand-in", "src-verified-ok"]
    for prep, slot, sid in ((ft_a2, "a", "rev-a"), (ft_b2, "b", "rev-b")):
        record_screening(
            ws,
            {
                "batch_id": prep["batch_id"],
                "slot": slot,
                "batch_sha256": prep["batch_sha256"],
                "screener_id": sid,
                "screener_kind": "human",
                "votes": [
                    {"source_id": "src-cand-in", "decision": "include"},
                    {"source_id": "src-verified-ok", "decision": "include"},
                ],
            },
        )
    assert compute_prisma_counts(ws)["other_methods"]["reports_included"] == 2

    cat_deg = ws.load_catalog()
    rec_deg = cat_deg.get_by_id("src-cand-in")
    assert rec_deg is not None
    rec_deg.evidence_tier = EvidenceTier.UNVERIFIED_BLOCKED
    cat_deg.upsert(rec_deg)
    ws.save_catalog(cat_deg)
    deg_counts = compute_prisma_counts(ws)
    assert deg_counts["other_methods"]["reports_included"] == 1
    assert deg_counts["blocked_included_source_ids"] == ["src-cand-in"]
    assert any("retracted or unverified" in e for e in validate_prisma_flow_counts(deg_counts)[0])
