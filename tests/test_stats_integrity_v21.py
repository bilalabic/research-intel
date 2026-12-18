"""Comprehensive tests for V21-042 clean-room MIT stats-integrity & CG4 activation."""

from __future__ import annotations

import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from research_intel.audit.capability_gates import evaluate_gates
from research_intel.audit.stats_integrity import (
    audit_claims,
    audit_text,
    check_table,
    compute_p_value,
    extract_stat_results,
    grim_check,
    grimmer_check,
    parse_number,
    parse_pipe_tables,
    run_stats_integrity,
    split_f_df,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import read_jsonl, write_jsonl, write_text_utf8
from research_intel.core.provenance import load_events
from research_intel.core.workspace import Workspace
from research_intel.schemas import (
    CapabilityGateId,
    ClaimEntailment,
    ClaimRecord,
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EntailmentStatus,
    EvidenceLink,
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

SAMPLE_SHA256 = "b" * 64


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    out = capsys.readouterr().out
    payload = json.loads(out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _build_workspace_with_claim(
    tmp_path: Path,
    *,
    claim_statement: str,
    evidence_quote: str,
    structured_values: dict[str, Any] | None = None,
) -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / "ws-stats",
        pack_id="tubitak-2209a",
        locale="tr",
        title="İstatistiksel Bütünlük Denetimi",
    )
    src = SourceRecord(
        source_id="src-demo-2024",
        citekey="Demo2024",
        csl=CslItem(
            id="Demo2024",
            type="article-journal",
            title="Empirical Study on Statistical Reporting",
            author=[CslAuthor(family="Yılmaz", given="A.")],
            issued=CslIssued(date_parts=[[2024]]),
            DOI="10.1000/demo2024",
        ),
        identifiers=SourceIdentifiers(doi="10.1000/demo2024"),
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
        files=SourceFiles(
            local_pdf_path="sources/pdfs/demo.pdf",
            pdf_sha256=SAMPLE_SHA256,
            ingest_method="oa_api",
        ),
    )
    ws.save_catalog(SourceCatalog(sources=[src]))
    ev = EvidenceUnit(
        evidence_id="ev-demo-001",
        source_id="src-demo-2024",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="finding",
        verbatim_quote=evidence_quote,
        surrounding_context="Methodological results section.",
        structured_values=dict(structured_values or {}),
        anchor=SourceSpan(
            parser_engine="pypdfium2",
            doc_sha256=SAMPLE_SHA256,
            page_no=3,
            charspan=(0, 80),
            anchor_status="exact_match",
        ),
        anchor_verified=True,
        data_origin="literature_extracted",
    )
    claim = ClaimRecord(
        claim_id="clm-demo-001",
        statement=claim_statement,
        modality="correlational",
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        evidence_links=[EvidenceLink(evidence_id="ev-demo-001", relation="supports")],
        entailment=ClaimEntailment(
            status=EntailmentStatus.SUPPORTED,
            deterministic_numbers_ok=True,
            tier_overclaim_ok=True,
            rationale="Verified against source quote.",
            verifier_model="claude-sonnet-4-6",
        ),
    )
    write_jsonl(ws.evidence_path, [ev])
    write_jsonl(ws.claims_path, [claim])
    return ws


# ---------------------------------------------------------------------------
# 1. Six APA Test Families (EN + Turkish Decimal Comma Grammar)
# ---------------------------------------------------------------------------


def test_six_families_english_consistent() -> None:
    text = (
        "Results showed t(48) = 2.45, p = .018; "
        "F(2, 57) = 4.12, p = .021; "
        "χ2(2, N = 80) = 6.50, p = .039; "
        "r(48) = 0.35, p = .013; "
        "z = 2.15, p = .032; "
        "Q(3) = 8.20, p = .042."
    )
    rep = audit_text(text, lang="en", checks=["statcheck"])
    assert rep["counters"]["statcheck_results"] == 6
    assert rep["counters"]["statcheck_consistent"] == 6
    found_families = {r["test"] for r in rep["stat_results"]}
    assert found_families == {"t", "F", "chi2", "r", "z", "Q"}
    assert [f for f in rep["findings"] if f["severity"] in {"ERROR", "WARNING"}] == []


def test_six_families_turkish_decimal_comma_grammar() -> None:
    # Structural TR decimal commas + Greenhouse-Geisser fractional df in F(1,52, 42,56)
    assert split_f_df("1,52, 42,56") == ("1,52", "42,56")
    assert split_f_df("1,52; 42,56") == ("1,52", "42,56")
    assert split_f_df("2, 57") == ("2", "57")
    assert parse_number("0,018", lang="tr").value == Decimal("0.018")  # type: ignore[union-attr]
    assert parse_number("1.234", lang="tr", integer_context=True).value == Decimal("1234")  # type: ignore[union-attr]

    p_f_gg = compute_p_value("F", 4.12, 1.52, 42.56)
    p_f_tr = f"{p_f_gg:.3f}".replace(".", ",")
    text = (
        f"Bulgular anlamlıdır: t(48) = 2,45, p = 0,018; "
        f"F(1,52, 42,56) = 4,12, p = {p_f_tr}; "
        f"χ2(2, N = 80) = 6,50, p = 0,039; "
        f"r(48) = 0,35, p = 0,013; "
        f"z = 2,15, p = 0,032; "
        f"Q(3) = 8,20, p = 0,042."
    )
    rep = audit_text(text, lang="auto", checks=["statcheck"])
    assert rep["lang"] == "tr"
    assert rep["counters"]["statcheck_results"] == 6
    assert rep["counters"]["statcheck_consistent"] == 6
    f_rec = next(r for r in rep["stat_results"] if r["test"] == "F")
    assert f_rec["df1"] == "1.52"
    assert f_rec["df2"] == "42.56"
    assert [f for f in rep["findings"] if f["severity"] in {"ERROR", "WARNING"}] == []


def test_decision_error_vs_non_decision_and_impossible() -> None:
    # t(48) = 1.20 -> p = 0.236 (non-sig), reported p = .012 (sig) -> decision error (ERROR)
    rep_dec = audit_text("We observed t(48) = 1.20, p = .012.", lang="en", checks=["statcheck"])
    assert any(
        f["code"] == "STATCHECK_DECISION_ERROR" and f["severity"] == "ERROR"
        for f in rep_dec["findings"]
    )

    # t(48) = 2.45 -> p = 0.0180, reported p = .035 (both sig at 0.05) -> WARNING
    rep_warn = audit_text("We observed t(48) = 2.45, p = .035.", lang="en", checks=["statcheck"])
    assert any(
        f["code"] == "STATCHECK_INCONSISTENCY" and f["severity"] == "WARNING"
        for f in rep_warn["findings"]
    )
    assert not any(f["severity"] == "ERROR" for f in rep_warn["findings"])

    # Impossible stats: p > 1, |r| > 1, negative F, df = 0
    bad_text = (
        "r(20) = 1.45, p = .010; F(2, 30) = -3.10, p = .050; "
        "t(0) = 2.00, p = .050; z = 1.96, p = 1.25."
    )
    rep_imp = audit_text(bad_text, lang="en", checks=["statcheck"])
    imp_codes = [f for f in rep_imp["findings"] if f["code"] == "IMPOSSIBLE_STAT"]
    assert len(imp_codes) == 4
    assert all(f["severity"] == "ERROR" for f in imp_codes)


def test_context_downgrades_one_tailed_and_spss_p_zero() -> None:
    # Bonferroni within +-300 chars downgrades decision error from ERROR to WARNING
    bonf = (
        "After Bonferroni correction for multiple comparisons, "
        "we obtained t(48) = 2.45, p = .090."
    )
    rep_bonf = audit_text(bonf, lang="en", checks=["statcheck"])
    assert any(
        f["code"] == "STATCHECK_DECISION_ERROR" and f["severity"] == "WARNING"
        for f in rep_bonf["findings"]
    )
    assert any(
        f["code"] == "STATCHECK_CORRECTION_CONTEXT_DETECTED" and f["severity"] == "INFO"
        for f in rep_bonf["findings"]
    )
    assert not any(f["severity"] == "ERROR" for f in rep_bonf["findings"])

    # One-tailed with explicit cue -> INFO; without cue -> WARNING
    # t(48) = 1.80 -> two-tailed p = 0.0781, one-tailed p = 0.0391
    rep_1t_ok = audit_text(
        "A pre-registered one-tailed test gave t(48) = 1.80, p = .039.",
        lang="en",
        checks=["statcheck"],
    )
    assert any(
        f["code"] == "STATCHECK_ONE_TAILED_MATCHED" and f["severity"] == "INFO"
        for f in rep_1t_ok["findings"]
    )
    assert not any(f["severity"] in {"ERROR", "WARNING"} for f in rep_1t_ok["findings"])

    rep_1t_warn = audit_text(
        "The comparison gave t(48) = 1.80, p = .039.",
        lang="en",
        checks=["statcheck"],
    )
    assert any(
        f["code"] == "STATCHECK_POSSIBLE_ONE_TAILED" and f["severity"] == "WARNING"
        for f in rep_1t_warn["findings"]
    )

    # SPSS p = .000 convention -> INFO APA_P_ZERO_STYLE
    rep_zero = audit_text("The effect was large, t(48) = 5.20, p = .000.", lang="en",
                          checks=["statcheck"])
    assert any(
        f["code"] == "APA_P_ZERO_STYLE" and f["severity"] == "INFO"
        for f in rep_zero["findings"]
    )
    assert not any(f["severity"] in {"ERROR", "WARNING"} for f in rep_zero["findings"])


# ---------------------------------------------------------------------------
# 2. Exact Integer GRIM & 3-Stage O(1) A-GRIMMER
# ---------------------------------------------------------------------------


def test_grim_exact_integer_arithmetic_and_rounding_modes() -> None:
    # Classic Brown & Heathers example: n=12, M=3.45 is impossible (41/12=3.4167, 42/12=3.50)
    res_fail = grim_check("3.45", 12)
    assert res_fail["status"] == "inconsistent"
    assert res_fail["consistent"] is False

    # n=12, M=3.42 -> 41/12 = 3.4166... rounds to 3.42
    res_ok = grim_check("3.42", 12)
    assert res_ok["status"] == "consistent"
    assert res_ok["consistent"] is True
    assert 41 in res_ok["sum_candidates"]

    # items=5 -> granularity = 60, 3.45 * 60 = 207 exact -> consistent
    res_multi = grim_check("3.45", 12, items=5)
    assert res_multi["status"] == "consistent"
    assert 207 in res_multi["sum_candidates"]

    # Rounding tie: n=8, sum=1 -> 0.125 -> 2 decimals: half_up -> 0.13, half_even/half_down -> 0.12
    assert grim_check("0.13", 8, rounding="half_up")["consistent"] is True
    assert grim_check("0.13", 8, rounding="half_down")["consistent"] is False
    assert grim_check("0.13", 8, rounding="half_even")["consistent"] is False
    assert grim_check("0.12", 8, rounding="half_even")["consistent"] is True
    assert grim_check("0.13", 8, rounding="up_or_down")["consistent"] is True

    # Applicability ceiling: n=100, decimals=2 -> g=100 >= 100 -> not_applicable
    assert grim_check("3.45", 100)["status"] == "not_applicable"


def test_agrimmer_valid_impossible_and_population_sd() -> None:
    # Exact integer sample [1, 2, 3, 4, 5]: n=5, M=3.00, sample SD=1.58 (sqrt(2.5)=1.5811)
    assert grimmer_check("3.00", "1.58", 5)["status"] == "consistent"

    # Clean ddof=0-only case:
    # n=4, data=[1, 1, 2, 2] -> sum=6, M=1.50, SS=10; pop SD = sqrt((10-9)/4) = 0.50;
    # sample SD = sqrt((10-9)/3) = 0.5774 -> 0.58.
    # For M=1.50, n=4, SD=0.50: ddof=1 needs 3*(0.50)^2+9 = 9.75 in [9.72, 9.78] -> NO integer c!
    # ddof=0 needs 4*(0.50)^2+9 = 10.00 -> c=10 (parity 10%2 == 6%2 == 0) -> PASSES ddof=0!
    pop_res = grimmer_check("1.50", "0.50", 4)
    assert pop_res["status"] == "population_sd_suspected"
    assert pop_res["consistent"] is False

    # Impossible SD for both ddof=1 and ddof=0: n=4, M=1.50, SD=0.20 (below min variance!)
    imp_res = grimmer_check("1.50", "0.20", 4)
    assert imp_res["status"] == "inconsistent"
    assert imp_res["consistent"] is False

    # Negative SD -> impossible
    assert grimmer_check("1.50", "-0.50", 4)["status"] == "impossible"


# ---------------------------------------------------------------------------
# 3. Pipe-Table Sums, Multi-Select/Metric Exclusions, Subgroup N & df <= N-1
# ---------------------------------------------------------------------------


def test_pipe_tables_totals_pct_and_exclusions() -> None:
    md_bad = (
        "Table 1. Participant distribution (N = 100)\n\n"
        "| Group | n | % |\n"
        "| --- | ---: | ---: |\n"
        "| Control | 40 | 45.0% |\n"
        "| Treatment | 50 | 50.0% |\n"
        "| Total | 100 | 100.0% |\n"
    )
    tables = parse_pipe_tables(md_bad)
    assert len(tables) == 1
    findings = check_table(tables[0], lang="en")
    codes = {f["code"] for f in findings}
    assert "TABLE_TOTAL_MISMATCH" in codes
    assert "TABLE_PCT_COUNT_MISMATCH" in codes
    assert "PCT_SUM_OUT_OF_TOLERANCE" in codes

    # Multi-select ("check all that apply") MUST NOT trigger pct-sum or total mismatch
    md_multi = (
        "Table 2. Tools used (check all that apply, N = 50)\n\n"
        "| Tool | n | % |\n"
        "| --- | ---: | ---: |\n"
        "| Python | 40 | 80.0% |\n"
        "| R | 30 | 60.0% |\n"
        "| SPSS | 20 | 40.0% |\n"
    )
    rep_multi = audit_text(md_multi, lang="en", checks=["sums"])
    bad_codes = {"TABLE_TOTAL_MISMATCH", "PCT_SUM_OUT_OF_TOLERANCE", "TABLE_PCT_COUNT_MISMATCH"}
    assert not any(f["code"] in bad_codes for f in rep_multi["findings"])

    # Classification metrics (Accuracy, Precision, Recall, F1, AUC) MUST NOT be summed to 100%
    md_metrics = (
        "Table 3. Classifier performance\n\n"
        "| Model | Accuracy (%) | Precision (%) | Recall (%) | F1 (%) | AUC (%) |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: |\n"
        "| Baseline | 82.0 | 80.0 | 84.0 | 81.9 | 88.5 |\n"
        "| Proposed | 91.0 | 90.0 | 92.0 | 91.0 | 95.2 |\n"
    )
    rep_metrics = audit_text(md_metrics, lang="en", checks=["sums"])
    assert rep_metrics["findings"] == []


def test_subgroup_n_and_df_exceeds_n_advisory() -> None:
    text = (
        "The sample included N = 50 students (n = 30 female, n = 25 male). "
        "An independent test showed t(60) = 2.10, p = .040.\n\n"
        "In a repeated-measures mixed-effects model with N = 30 participants, "
        "we observed t(85) = 2.50, p = .014."
    )
    rep = audit_text(text, lang="en", checks=["sums", "df"])
    assert any(
        f["code"] == "SUBGROUP_SUM_EXCEEDS_N" and f["severity"] == "WARNING"
        for f in rep["findings"]
    )
    df_findings = [f for f in rep["findings"] if f["code"] == "DF_EXCEEDS_N_ADVISORY"]
    assert len(df_findings) == 2
    assert df_findings[0]["severity"] == "WARNING"
    assert df_findings[1]["severity"] == "INFO"  # suppressed by repeated-measures context


# ---------------------------------------------------------------------------
# 4. Dormant CG4_CLAIMS_AUDITED Activation (--update-claims) & CLI Contract
# ---------------------------------------------------------------------------


def test_update_claims_activates_cg4_fail_closed_and_provenance(tmp_path: Path) -> None:
    ws = _build_workspace_with_claim(
        tmp_path,
        claim_statement=(
            "The intervention increased scores substantially (N = 120, r = 0.68, p = 0.001)."
        ),
        evidence_quote="Across N = 120 participants, the correlation was r = 0.22, p = 0.016.",
        structured_values={"N": 120, "r": 0.22, "p": 0.016},
    )
    # Before --update-claims, CG4 passes (claim is SUPPORTED & deterministic_numbers_ok=True)
    cg4_before = evaluate_gates(ws, gates=[CapabilityGateId.CG4_CLAIMS_AUDITED])
    assert cg4_before["ok"] is True

    # Run audit_claims(update=True) -> marks deterministic_numbers_ok=False + appends provenance
    res = audit_claims(ws, update=True)
    assert res["claims_contradicted"] == ["clm-demo-001"]
    assert res["claims_updated"] == ["clm-demo-001"]
    assert res["provenance_event_id"] is not None

    stored = read_jsonl(ws.claims_path)
    assert stored[0]["entailment"]["deterministic_numbers_ok"] is False

    events = load_events(ws)
    assert any(
        ev.activity_type == "stats_integrity_audit" and ev.prov_id == res["provenance_event_id"]
        for ev in events
    )

    # Now CG4_CLAIMS_AUDITED MUST fail closed with Exit 4 and CLAIM_NUMERIC_CHECK_FAILED!
    cg4_after = evaluate_gates(ws, gates=[CapabilityGateId.CG4_CLAIMS_AUDITED])
    assert cg4_after["ok"] is False
    assert cg4_after["exit_code"] == ExitCode.GATE_BLOCKED
    assert any(e["code"] == "CLAIM_NUMERIC_CHECK_FAILED" for e in cg4_after["errors"])


def test_cli_stats_integrity_json_exit_codes_and_strict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = _build_workspace_with_claim(
        tmp_path,
        claim_statement="The study confirmed r = 0.40 (p = 0.020) across N = 40 participants.",
        evidence_quote="We found r = 0.40, p = 0.020 (N = 40).",
        structured_values={"N": 40, "r": 0.40, "p": 0.020},
    )
    clean_doc = ws.outputs_dir / "clean.md"
    write_text_utf8(clean_doc, "# Bulgular\n\nSonuç: t(48) = 2,45, p = 0,018.\n")

    code_ok, env_ok = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--workspace",
            str(ws.root),
            "--docs",
            str(clean_doc),
            "--json",
        ],
    )
    assert code_ok == int(ExitCode.OK)
    assert env_ok["ok"] is True
    assert env_ok["command"] == "ri check stats-integrity"

    # Warning-only doc: Exit 0 by default, Exit 4 with --strict
    warn_doc = ws.outputs_dir / "warn.md"
    write_text_utf8(warn_doc, "# Results\n\nObserved t(48) = 2.45, p = .035.\n")
    code_w, env_w = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--workspace",
            str(ws.root),
            "--docs",
            str(warn_doc),
            "--no-claims",
            "--json",
        ],
    )
    assert code_w == int(ExitCode.OK)
    assert env_w["data"]["summary"]["warnings"] >= 1

    code_ws, env_ws = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--workspace",
            str(ws.root),
            "--docs",
            str(warn_doc),
            "--no-claims",
            "--strict",
            "--json",
        ],
    )
    assert code_ws == int(ExitCode.GATE_BLOCKED)
    assert env_ws["ok"] is False

    # Error doc (decision error): Exit 4 even without --strict
    err_doc = ws.outputs_dir / "err.md"
    write_text_utf8(err_doc, "# Results\n\nObserved t(48) = 1.20, p = .012.\n")
    code_e, env_e = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--docs",
            str(err_doc),
            "--no-claims",
            "--json",
        ],
    )
    assert code_e == int(ExitCode.GATE_BLOCKED)
    assert env_e["ok"] is False
    assert any(e["code"] == "STATCHECK_DECISION_ERROR" for e in env_e["errors"])

    # Invalid usage (--update-claims + --no-claims) -> Exit 2
    code_u, env_u = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--workspace",
            str(ws.root),
            "--no-claims",
            "--update-claims",
            "--json",
        ],
    )
    assert code_u == int(ExitCode.USAGE_ERROR)
    assert env_u["ok"] is False

    # Direct extraction sanity for Turkish decimal comma
    extracted = extract_stat_results("t(48) = 2,45, p = 0,018", lang="tr")
    assert len(extracted) == 1 and math.isclose(float(extracted[0].p.value), 0.018)

    # Standalone run_stats_integrity without workspace works on explicit docs
    standalone = run_stats_integrity(docs=[clean_doc], claims=False)
    assert standalone["ok"] is True
