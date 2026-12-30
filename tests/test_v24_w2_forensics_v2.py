"""Comprehensive tests for Wave 2B Forensics v2 (`team-forensics-v2`).

Covers:
1. CLOSURE-lite exact branch-and-bound DFS + Popoviciu Horns index (h) in `sprite_check`
2. `group_f`: 3+ group one-way ANOVA F/p recalculation (Student & Welch + SD-vs-SE probe)
3. `regression_table`: linear (beta/SE/t/z/p/CI) & ratio (OR/HR/RR log-symmetry + CI-p)
4. `contingency_2x2`: Pearson/Yates chi2, Fisher exact p, OR, RR (+ zero-cell Haldane CC)
5. `z_curve`: Z-Curve 2.0 truncated-normal EM (ODR, EDR, ERR, Soric FDR, k_sig < 20 ADVISORY)
6. CLI (`ri check stats-integrity --checks ... --exact-sprite --input --stdin`) & 0-FP on repo docs
"""

from __future__ import annotations

import io
import itertools
import json
import math
import random
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from scipy import stats as scipy_stats

from research_intel.audit.forensics_extra import (
    FORENSICS_CHECKS,
    Z_CURVE_LOW_K_ADVISORY,
    SpriteResult,
    ZCurveResult,
    contingency_2x2_check,
    group_f_recalc_check,
    regression_table_check,
    scan_contingency_2x2_tables,
    scan_regression_tables,
    sprite_check,
    z_curve_check,
)
from research_intel.audit.stats_integrity import (
    VALID_CHECKS,
    audit_text,
    parse_pipe_tables,
    run_stats_integrity,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json, write_text_utf8
from research_intel.schemas import SCHEMA_VERSION, CliEnvelope, ExitCode


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    out = capsys.readouterr().out
    payload = json.loads(out)
    CliEnvelope.model_validate(payload)
    assert payload["schema_version"] == SCHEMA_VERSION
    return code, payload


def _assert_finite_json(obj: Any) -> None:
    dumped = json.dumps(obj, allow_nan=False)
    assert "NaN" not in dumped and "Infinity" not in dumped


def _bruteforce_closure_solutions(
    mean_str: str,
    sd_str: str,
    n: int,
    lo: int,
    hi: int,
) -> list[tuple[int, ...]]:
    """Independent brute-force oracle for small n over non-decreasing tuples in [lo, hi]^n."""
    m_target = float(mean_str)
    sd_target = float(sd_str)
    d_m = len(mean_str.split(".")[1]) if "." in mean_str else 0
    d_s = len(sd_str.split(".")[1]) if "." in sd_str else 0
    eps_m = 0.5 * (10.0 ** (-d_m)) + 1e-12
    eps_s = 0.5 * (10.0 ** (-d_s)) + 1e-12
    hits: list[tuple[int, ...]] = []
    for comb in itertools.combinations_with_replacement(range(lo, hi + 1), n):
        m = sum(comb) / float(n)
        if abs(m - m_target) > eps_m:
            continue
        var = sum((x - m) ** 2 for x in comb) / float(n - 1)
        if abs(math.sqrt(var) - sd_target) <= eps_s:
            hits.append(comb)
    return hits


# ---------------------------------------------------------------------------
# 1. CLOSURE-lite Exact Branch-and-Bound DFS + Popoviciu Horns Index (h)
# ---------------------------------------------------------------------------


def test_closure_lite_exact_impossible_proof_beating_precheck() -> None:
    """n=4 on [1, 5], M=2.00, SD=1.63 / 1.83 pass GRIM+BD+parity yet have 0 integer solutions."""
    # Exact partitions of shifted sum 4 into 4 parts in [0..4] yield SD in:
    # {0.00, 0.82, 1.15, 1.41, 2.00}. SD=1.63 (C'=12) & SD=1.83 (C'=14) pass A-GRIMMER parity!
    for sd_imp in ("1.63", "1.83"):
        assert _bruteforce_closure_solutions("2.00", sd_imp, 4, 1, 5) == []

        # Default heuristic SPRITE cannot prove impossibility beyond Phase-1 precheck
        heur = sprite_check("2.00", sd_imp, 4, 1, 5, exact=False, max_restarts=4)
        assert heur.status == "no_solution_found"
        assert heur.consistent is None
        assert heur.exhaustive is False

        # CLOSURE-lite exact DFS exhausts all frequency vectors and proves impossibility
        ex = sprite_check("2.00", sd_imp, 4, 1, 5, exact=True)
        assert isinstance(ex, SpriteResult)
        assert ex.status == "impossible_exhaustive"
        assert ex.consistent is False
        assert ex.exhaustive is True
        assert ex.exact is True
        assert ex.solutions_found == 0
        assert ex.solutions == []
        assert ex.horns_index is None
        assert ex.horns_min is None
        assert ex.horns_max is None
        assert ex.nodes_visited >= 1
        _assert_finite_json(ex)

    # Precheck-impossible case under exact=True also returns impossible_exhaustive
    ex_grim = sprite_check("3.45", "0.50", 10, 1, 5, exact=True)
    assert ex_grim.status == "impossible_exhaustive"
    assert ex_grim.consistent is False
    assert ex_grim.exhaustive is True


def test_closure_lite_exact_oracle_parity_and_horns_index_bounds() -> None:
    """Verify exact solution count and Popoviciu Horns index [horns_min, horns_max] vs oracle."""
    # 1. Exact brute-force parity on n=6, [1, 5], M=3.00, SD=1.41
    oracle_6 = _bruteforce_closure_solutions("3.00", "1.41", 6, 1, 5)
    assert len(oracle_6) >= 1
    res_6 = sprite_check("3.00", "1.41", 6, 1, 5, exact=True, max_solutions=10)
    assert res_6.status == "consistent"
    assert res_6.consistent is True
    assert res_6.exhaustive is True
    assert res_6.solutions_found == len(oracle_6)
    s2_max_6 = ((6 // 2) * ((6 + 1) // 2) / (6.0 * 5.0)) * (4.0**2)
    oracle_horns_6 = [statistics.variance(c) / s2_max_6 for c in oracle_6]
    assert res_6.horns_min == pytest.approx(min(oracle_horns_6), abs=1e-12)
    assert res_6.horns_max == pytest.approx(max(oracle_horns_6), abs=1e-12)
    assert res_6.horns_index == pytest.approx(statistics.fmean(oracle_horns_6), abs=1e-12)
    assert 0.0 <= res_6.horns_min <= res_6.horns_index <= res_6.horns_max <= 1.0
    assert len(res_6.solution_horns) == len(res_6.solutions)
    _assert_finite_json(res_6)

    # 2. Brute-force parity with distinct variances (n=15: SS=26 & SS=28 -> horns_min < horns_max)
    oracle_15 = _bruteforce_closure_solutions("3.0", "1.4", 15, 1, 5)
    assert len(oracle_15) >= 2
    res_15 = sprite_check("3.0", "1.4", 15, 1, 5, exact=True, max_solutions=5)
    assert res_15.status == "consistent"
    assert res_15.solutions_found == len(oracle_15)
    s2_max_15 = ((15 // 2) * ((15 + 1) // 2) / (15.0 * 14.0)) * (4.0**2)
    oracle_horns_15 = [statistics.variance(c) / s2_max_15 for c in oracle_15]
    assert res_15.horns_min == pytest.approx(min(oracle_horns_15), abs=1e-12)
    assert res_15.horns_max == pytest.approx(max(oracle_horns_15), abs=1e-12)
    assert res_15.horns_min < res_15.horns_max

    # 3. Horns extremes: constant sample (h == 0.0) and maximally bimodal horns (h == 1.0)
    h_zero = sprite_check("3.00", "0.00", 10, 1, 5, exact=True)
    assert h_zero.status == "consistent"
    assert h_zero.solutions_found == 1
    assert h_zero.horns_index == pytest.approx(0.0, abs=1e-12)
    assert h_zero.horns_min == pytest.approx(0.0, abs=1e-12)
    assert h_zero.horns_max == pytest.approx(0.0, abs=1e-12)

    h_one_even = sprite_check("3.00", "2.11", 10, 1, 5, exact=True)
    assert h_one_even.status == "consistent"
    assert h_one_even.horns_max == pytest.approx(1.0, abs=1e-12)

    # Odd n=3 maximally bimodal sample [1, 1, 5]: M=2.33, SD=2.31 -> h == 1.0 exact
    h_one_odd = sprite_check("2.33", "2.31", 3, 1, 5, exact=True)
    assert h_one_odd.status == "consistent"
    assert h_one_odd.horns_index == pytest.approx(1.0, abs=1e-12)

    # 4. Medium Likert n=20 runs fast (< 0.2s) and exhaustively
    t0 = time.perf_counter()
    res_20 = sprite_check("3.40", "1.14", 20, 1, 5, exact=True, max_solutions=5)
    assert time.perf_counter() - t0 < 0.2
    assert res_20.status == "consistent"
    assert res_20.exhaustive is True
    assert res_20.solutions_found >= 10
    assert res_20.horns_index is not None and 0.0 < res_20.horns_index < 1.0

    # 5. Budget exhaustion: tiny max_nodes and out-of-domain n > 60 / wide scale
    ex_nodes = sprite_check("3.50", "1.70", 30, 1, 7, exact=True, max_nodes=3)
    assert ex_nodes.status == "budget_exhausted"
    assert ex_nodes.exhaustive is False
    _assert_finite_json(ex_nodes)

    ex_big_n = sprite_check("3.00", "1.20", 65, 1, 5, exact=True)
    assert ex_big_n.status == "budget_exhausted"
    assert ex_big_n.consistent is None
    assert ex_big_n.exhaustive is False

    ex_wide = sprite_check("10.00", "3.00", 20, 0, 20, exact=True)
    assert ex_wide.status == "budget_exhausted"
    assert ex_wide.consistent is None

    # 6. Default exact=False mode also populates additive Popoviciu horns_index & solution_horns
    heur_ok = sprite_check("3.40", "1.14", 20, 1, 5, exact=False, max_solutions=4, seed=2209)
    assert heur_ok.status == "feasible"
    assert heur_ok.consistent is True
    assert heur_ok.exact is False
    assert heur_ok.horns_index is not None and 0.0 <= heur_ok.horns_index <= 1.0
    assert heur_ok.horns_min is not None and heur_ok.horns_max is not None
    assert heur_ok.horns_min <= heur_ok.horns_index <= heur_ok.horns_max
    assert len(heur_ok.solution_horns) == len(heur_ok.solutions)
    _assert_finite_json(heur_ok)


# ---------------------------------------------------------------------------
# 2. group_f — 3+ Group One-Way ANOVA F/p Recalculation
# ---------------------------------------------------------------------------


def test_group_f_student_welch_sd_vs_se_and_fuzz() -> None:
    # Exact 3-group ANOVA against scipy.stats.f_oneway
    rng = random.Random(20262401)
    for _ in range(40):
        k = rng.choice((3, 4, 5))
        raw_groups = [
            [rng.gauss(10.0 + 1.5 * g, 2.0 + 0.5 * g) for _ in range(rng.randint(8, 30))]
            for g in range(k)
        ]
        f_sp, p_sp = scipy_stats.f_oneway(*raw_groups)
        summaries = [
            (len(g), f"{statistics.fmean(g):.2f}", f"{statistics.stdev(g):.2f}")
            for g in raw_groups
        ]
        n_tot = sum(len(g) for g in raw_groups)
        chk = group_f_recalc_check(
            summaries,
            f"{float(f_sp):.2f}",
            p_reported=f"{float(p_sp):.3f}",
            df1_reported=k - 1,
            df2_reported=n_tot - k,
        )
        assert chk["status"] == "consistent", (summaries, f_sp, p_sp, chk)
        assert chk["consistent"] is True
        assert chk["student_consistent"] is True
        _assert_finite_json(chk)

    # Corrupted F -> inconsistent
    groups_3 = [(20, "10.00", "2.00"), (20, "12.00", "2.00"), (20, "14.00", "2.00")]
    # True SS_b = 20*4 + 0 + 20*4 = 160, MS_b = 80; SS_w = 57*4 = 228, MS_w = 4 -> F = 20.00 exact!
    ok_f = group_f_recalc_check(
        groups_3, "20.00", p_reported="< 0.001", df1_reported=2, df2_reported=57
    )
    assert ok_f["status"] == "consistent"
    assert ok_f["f_student"] == pytest.approx(20.0, abs=1e-9)

    bad_f = group_f_recalc_check(
        groups_3, "4.50", p_reported="0.015", df1_reported=2, df2_reported=57
    )
    assert bad_f["status"] == "inconsistent"
    assert bad_f["consistent"] is False

    # Corrupted p with valid F -> inconsistent
    bad_p = group_f_recalc_check(
        groups_3, "20.00", p_reported="0.450", df1_reported=2, df2_reported=57
    )
    assert bad_p["status"] == "inconsistent"
    assert bad_p["student_f_consistent"] is True
    assert bad_p["student_p_consistent"] is False

    # SD-vs-SE confusion in 3-group ANOVA: true SD=4.00, n=16 -> SE=1.00 reported as SD; true F=4.00
    se_groups = [(16, "10.00", "1.00"), (16, "12.00", "1.00"), (16, "14.00", "1.00")]
    sd_se = group_f_recalc_check(se_groups, "4.00", df1_reported=2, df2_reported=45)
    assert sd_se["status"] == "sd_vs_se_confusion"
    assert sd_se["consistent"] is False
    assert sd_se["sd_vs_se_probe"]["detected"] is True
    assert sd_se["sd_vs_se_probe"]["direction"] == "se_reported_as_sd"

    # Welch one-way ANOVA with unequal variances (SDs 1.0, 4.0, 9.0)
    welch_groups = [(10, "10.00", "1.00"), (20, "12.00", "4.00"), (30, "15.00", "9.00")]
    probe = group_f_recalc_check(welch_groups, "0.00")
    w_f = probe["f_welch"]
    w_df2 = probe["df2_welch"]
    w_p = probe["p_welch"]
    assert w_f is not None and w_df2 is not None and w_p is not None
    ok_welch = group_f_recalc_check(
        welch_groups,
        f"{w_f:.2f}",
        p_reported=f"{w_p:.3f}",
        df1_reported=2,
        df2_reported=f"{w_df2:.2f}",
    )
    assert ok_welch["status"] == "consistent"
    assert ok_welch["matched_method"] == "welch"

    # Impossible negative F & invalid < 3 groups
    assert group_f_recalc_check(groups_3, "-1.50")["status"] == "impossible"
    with pytest.raises(ValueError):
        group_f_recalc_check([(10, "1.0", "1.0"), (10, "2.0", "1.0")], "2.00")


def test_group_f_markdown_scanner_and_exclusions() -> None:
    md = (
        "Group A (n = 20, M = 10.00, SD = 2.00), Group B (n = 20, M = 12.00, SD = 2.00), "
        "and Group C (n = 20, M = 14.00, SD = 2.00) differed significantly, "
        "F(2, 57) = 5.20, p = 0.008.\n\n"
        # Clean one-way ANOVA must NOT flag
        "Control (n = 20, M = 10.00, SD = 2.00), Low (n = 20, M = 12.00, SD = 2.00), "
        "and High (n = 20, M = 14.00, SD = 2.00) showed F(2, 57) = 20.00, p < 0.001.\n\n"
        # Repeated-measures ANOVA must be EXCLUDED (0 FP)
        "A repeated-measures ANOVA across Time 1 (n = 20, M = 10.00, SD = 2.00), "
        "Time 2 (n = 20, M = 12.00, SD = 2.00), and Time 3 (n = 20, M = 14.00, SD = 2.00) "
        "yielded F(2, 57) = 5.20, p = 0.008.\n"
    )
    rep = audit_text(md, checks=["group_f"])
    assert rep["counters"]["group_f_checked"] == 2
    assert len(rep["findings"]) == 1
    assert rep["findings"][0]["code"] == "FORENSICS_GROUP_F_MISMATCH"


# ---------------------------------------------------------------------------
# 3. regression_table — Linear & Ratio (OR/HR/RR) Cross-Consistency
# ---------------------------------------------------------------------------


def test_regression_table_linear_and_ratio_direct_api() -> None:
    # 1. Consistent linear regression table (exact t & 95% CI with df=98, plus a z-row)
    t_crit_98 = float(scipy_stats.t.isf(0.025, 98))
    b1, se1 = 0.50, 0.20
    t1 = b1 / se1  # 2.50
    p1 = 2.0 * float(scipy_stats.t.sf(abs(t1), 98))
    lin_ok = regression_table_check(
        [
            {
                "label": "Treatment",
                "beta": f"{b1:.2f}",
                "se": f"{se1:.2f}",
                "t": f"{t1:.2f}",
                "p": f"{p1:.3f}",
                "ci_low": f"{b1 - t_crit_98 * se1:.2f}",
                "ci_high": f"{b1 + t_crit_98 * se1:.2f}",
            },
            {
                "label": "Age",
                "beta": "-0.12",
                "se": "0.06",
                "z": "-2.00",
                "p": "0.046",
                "ci_low": "-0.24",
                "ci_high": "0.00",
            },
        ],
        df=98,
    )
    assert lin_ok["status"] == "consistent"
    assert lin_ok["consistent"] is True
    assert lin_ok["inconsistent_rows"] == 0
    _assert_finite_json(lin_ok)

    # 2. Broken linear rows: beta/SE != t, wrong p, asymmetric CI, estimate outside CI
    lin_bad = regression_table_check(
        [
            {"label": "BadRatio", "beta": "0.50", "se": "0.20", "t": "4.20", "p": "0.001"},
            {"label": "BadP", "beta": "0.50", "se": "0.20", "z": "2.50", "p": "0.450"},
            {
                "label": "AsymCI",
                "beta": "0.50",
                "se": "0.20",
                "z": "2.50",
                "ci_low": "0.11",
                "ci_high": "1.50",
            },
            {"label": "OutsideCI", "beta": "1.20", "ci_low": "0.10", "ci_high": "0.90"},
        ]
    )
    assert lin_bad["status"] == "impossible"
    assert lin_bad["consistent"] is False
    assert lin_bad["inconsistent_rows"] == 4
    by_lbl = {r["label"]: r for r in lin_bad["row_results"]}
    assert "beta_se_stat_mismatch" in by_lbl["BadRatio"]["issues"]
    assert "p_value_mismatch" in by_lbl["BadP"]["issues"]
    assert "ci_asymmetric" in by_lbl["AsymCI"]["issues"]
    assert "estimate_outside_ci" in by_lbl["OutsideCI"]["issues"]
    assert by_lbl["OutsideCI"]["status"] == "impossible"

    # 3. Consistent ratio table (OR / HR log-symmetry: OR = sqrt(L * U) & CI-vs-p)
    # beta = 0.70, SE = 0.25 -> OR = 2.01, L = 1.23, U = 3.29, z = 2.80, p = 0.005
    ratio_ok = regression_table_check(
        [
            {"label": "Smoking", "or": "2.01", "ci_low": "1.23", "ci_high": "3.29", "p": "0.005"},
            {"label": "Dose", "hr": "0.61", "ci": "[0.45, 0.82]", "p": "0.001"},
        ]
    )
    assert ratio_ok["status"] == "consistent"
    assert ratio_ok["consistent"] is True

    # 4. Broken ratio rows: log-asymmetry (OR=2.50), CI-vs-p contradiction, estimate outside CI
    ratio_bad = regression_table_check(
        [
            {"label": "BadLogSym", "or": "2.50", "ci_low": "1.23", "ci_high": "3.29"},
            {"label": "BadCIP", "or": "2.01", "ci_low": "1.23", "ci_high": "3.29", "p": "0.450"},
            {"label": "OutsideOR", "hr": "3.80", "ci_low": "1.23", "ci_high": "3.29"},
        ]
    )
    assert ratio_bad["status"] == "impossible"
    assert ratio_bad["inconsistent_rows"] == 3
    r_lbl = {r["label"]: r for r in ratio_bad["row_results"]}
    assert "ci_log_asymmetry" in r_lbl["BadLogSym"]["issues"]
    assert "ci_p_mismatch" in r_lbl["BadCIP"]["issues"]
    assert "estimate_outside_ci" in r_lbl["OutsideOR"]["issues"]

    # 5. Per-row df validation parity with top-level df (reject 0, negative, NaN, Inf, bool)
    for bad_row_df in (0, -3, float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError, match="df"):
            regression_table_check(
                [
                    {
                        "label": "BadRowDF",
                        "beta": "0.50",
                        "se": "0.20",
                        "t": "2.50",
                        "p": "0.014",
                        "df": bad_row_df,
                    }
                ]
            )
    row_df_ok = regression_table_check(
        [
            {
                "label": "ValidRowDF",
                "beta": f"{b1:.2f}",
                "se": f"{se1:.2f}",
                "t": f"{t1:.2f}",
                "p": f"{p1:.3f}",
                "df": 98,
            }
        ]
    )
    assert row_df_ok["status"] == "consistent"
    assert row_df_ok["consistent"] is True


def test_regression_table_markdown_scanner_en_tr_and_apa_unstd_b() -> None:
    md = (
        "Table 3. Linear regression predicting score (df = 98).\n\n"
        "| Predictor | B | SE | Beta | t | p |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: |\n"
        "| Motivation | 0.50 | 0.20 | 0.31 | 2.50 | 0.014 |\n"
        "| Hours | 0.80 | 0.20 | 0.42 | 1.10 | 0.274 |\n\n"
        "Tablo 4. Lojistik regresyon sonuçları.\n\n"
        "| Değişken | aOR | %95 GA | p |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Referans | 1,00 | Ref. | — |\n"
        "| Sigara | 2,01 | 1,23–3,29 | 0,005 |\n"
        "| Hatalı | 2,65 | 1,23–3,29 | 0,005 |\n\n"
        "Table 5. Bootstrapped regression estimates (BCa 95% CI).\n\n"
        "| Predictor | B | 95% CI |\n"
        "| --- | ---: | ---: |\n"
        "| SkewedVar | 0.50 | [0.10, 1.40] |\n"
    )
    tbls = parse_pipe_tables(md)
    findings, checked = scan_regression_tables(tbls, lang="en")
    assert checked == 3
    bad_labels = {f["details"]["label"] for f in findings}
    assert "Hours" in bad_labels
    assert "Hatalı" in bad_labels
    assert "Motivation" not in bad_labels
    assert "Sigara" not in bad_labels
    assert "SkewedVar" not in bad_labels


# ---------------------------------------------------------------------------
# 4. contingency_2x2 — chi2, Fisher exact p, OR, RR
# ---------------------------------------------------------------------------


def test_contingency_2x2_direct_api_and_markdown_scanner() -> None:
    # [[30, 10], [10, 30]]: N=80, Pearson chi2 = 20.00, Yates = 18.05, OR = 9.00, RR = 3.00
    fisher_ref = float(
        scipy_stats.fisher_exact([[30, 10], [10, 30]], alternative="two-sided").pvalue
    )
    ok_p = contingency_2x2_check(
        30,
        10,
        10,
        30,
        chi2_reported="20.00",
        fisher_p_reported=f"{fisher_ref:.6f}",
        or_reported="9.00",
        rr_reported="3.00",
    )
    assert ok_p["status"] == "consistent"
    assert ok_p["consistent"] is True
    assert ok_p["chi2_matched_method"] == "pearson"
    assert ok_p["fisher_exact_p"] == pytest.approx(fisher_ref, abs=1e-12)
    _assert_finite_json(ok_p)

    # Yates continuity-corrected chi2 = 18.05 also passes!
    ok_y = contingency_2x2_check(30, 10, 10, 30, chi2_reported="18.05")
    assert ok_y["status"] == "consistent"
    assert ok_y["chi2_matched_method"] == "yates"

    # Zero-cell table with Haldane-Anscombe +0.5 OR/RR
    zero_ok = contingency_2x2_check(0, 20, 10, 10, or_reported="0.024", rr_reported="0.048")
    assert zero_ok["status"] == "consistent"
    assert zero_ok["odds_ratio"] == 0.0

    # Mismatches caught deterministically
    bad_c2 = contingency_2x2_check(
        30,
        10,
        10,
        30,
        chi2_reported="12.50",
        fisher_p_reported="0.250",
        or_reported="4.50",
        rr_reported="1.80",
    )
    assert bad_c2["status"] == "inconsistent"
    assert bad_c2["consistent"] is False
    assert set(bad_c2["mismatches"]) == {"chi2", "fisher_p", "or", "rr"}

    # Negative reported chi2 -> impossible
    assert contingency_2x2_check(30, 10, 10, 30, chi2_reported="-2.00")["status"] == "impossible"

    # Markdown 2x2 scanner: flags corrupted stats, passes valid, excludes McNemar & plain counts
    md = (
        "Table 1. Exposure vs outcome (chi2(1) = 12.50, p = 0.0004, OR = 4.50, RR = 1.80).\n\n"
        "| Group | Event | No Event | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Exposed | 30 | 10 | 40 |\n"
        "| Unexposed | 10 | 30 | 40 |\n"
        "| Total | 40 | 40 | 80 |\n\n"
        "Table 2. Valid 2x2 (chi2(1) = 20.00, OR = 9.00, RR = 3.00).\n\n"
        "| Arm | Event | No Event |\n"
        "| --- | ---: | ---: |\n"
        "| Drug | 30 | 10 |\n"
        "| Placebo | 10 | 30 |\n\n"
        "Table 3. Paired McNemar test (chi2(1) = 1.20, p = 0.273).\n\n"
        "| Pre | Post+ | Post- |\n"
        "| --- | ---: | ---: |\n"
        "| Pre+ | 30 | 10 |\n"
        "| Pre- | 10 | 30 |\n\n"
        "Table 4. Plain counts without stats.\n\n"
        "| Cat | A | B |\n"
        "| --- | ---: | ---: |\n"
        "| Row1 | 12 | 8 |\n"
        "| Row2 | 5 | 15 |\n"
    )
    findings, checked = scan_contingency_2x2_tables(parse_pipe_tables(md), lang="en")
    assert checked == 2
    assert len(findings) == 1
    assert findings[0]["code"] == "FORENSICS_CONTINGENCY_2X2_MISMATCH"
    assert set(findings[0]["details"]["mismatches"]) == {"chi2", "p", "or", "rr"}


# ---------------------------------------------------------------------------
# 5. Z-Curve 2.0 Replicability & Selective Reporting Audit
# ---------------------------------------------------------------------------


def test_z_curve_real_effect_vs_phacked_honest_null_and_low_k_advisory() -> None:
    rng = np.random.default_rng(20260424)

    # 1. Real strong-effect corpus (K=60, true mu=3.5 -> power ~ 0.94): consistent, high EDR & ERR
    z_real = np.abs(rng.normal(loc=3.5, scale=1.0, size=60))
    res_real = z_curve_check(z_values=z_real.tolist())
    assert isinstance(res_real, ZCurveResult)
    assert res_real.status == "consistent"
    assert res_real.consistent is True
    assert res_real.low_k_advisory is False
    assert res_real.advisory is None
    assert res_real.k_sig >= 45
    assert res_real.edr is not None and res_real.edr > 0.70
    assert res_real.err is not None and res_real.err > 0.75
    assert res_real.soric_fdr is not None and res_real.soric_fdr < 0.05
    assert res_real.converged is True
    _assert_finite_json(res_real)

    # Verify exact Soric upper-bound FDR formula: min(1, (alpha/(1-alpha))*((1-EDR)/EDR))
    expected_fdr = min(1.0, (0.05 / 0.95) * ((1.0 - res_real.edr) / res_real.edr))
    assert res_real.soric_fdr == pytest.approx(expected_fdr, abs=1e-12)

    # 2. P-hacked / selectively published corpus: 40 significant tests in |z| in [1.97, 2.35]
    z_phacked = rng.uniform(1.97, 2.35, size=40)
    res_hack = z_curve_check(z_values=z_phacked.tolist())
    assert res_hack.status == "selection_bias_suspected"
    assert res_hack.consistent is False
    assert res_hack.low_k_advisory is False
    assert res_hack.odr == pytest.approx(1.0, abs=1e-12)
    assert res_hack.edr is not None and res_hack.edr < 0.35
    assert res_hack.err is not None and res_hack.err < 0.45
    assert res_hack.soric_fdr is not None and res_hack.soric_fdr > 0.10
    _assert_finite_json(res_hack)

    # 3. Equivalence between p_values and z_values inputs
    p_equiv = [float(2.0 * scipy_stats.norm.sf(abs(z))) for z in z_phacked]
    res_p = z_curve_check(p_values=p_equiv)
    assert res_p.k_sig == res_hack.k_sig
    assert res_p.odr == pytest.approx(res_hack.odr, abs=1e-12)
    assert res_p.edr == pytest.approx(res_hack.edr, abs=1e-6)
    assert res_p.err == pytest.approx(res_hack.err, abs=1e-6)
    assert res_p.soric_fdr == pytest.approx(res_hack.soric_fdr, abs=1e-6)

    # 4. Honest all-null corpus (600 studies from N(0, 1), all reported -> ODR ~ 0.05, EDR ~ 0.05)
    z_null = np.abs(rng.normal(loc=0.0, scale=1.0, size=600))
    res_null = z_curve_check(z_values=z_null.tolist())
    assert res_null.k_sig >= 20
    assert res_null.status == "consistent"  # Honest null reporting MUST NOT trigger selection bias!
    assert res_null.edr is not None and res_null.edr < 0.25

    # 5. Mandatory k_sig < 20 high-variance ADVISORY warning!
    res_low_k = z_curve_check(z_values=[2.1, 2.3, 2.5, 2.8, 3.1, 0.5, 1.1])
    assert res_low_k.k_sig == 5
    assert res_low_k.low_k_advisory is True
    assert res_low_k.status == "advisory_low_k"
    assert res_low_k.consistent is None
    assert res_low_k.advisory == Z_CURVE_LOW_K_ADVISORY
    assert "ADVISORY" in res_low_k.advisory and "20" in res_low_k.advisory
    assert res_low_k.edr is not None and res_low_k.err is not None
    assert res_low_k.soric_fdr is not None
    _assert_finite_json(res_low_k)

    # 6. Zero significant tests & all-extreme |z| > 6 edge cases
    res_zero = z_curve_check(z_values=[0.2, 0.8, 1.2, 1.5])
    assert res_zero.status == "insufficient_data"
    assert res_zero.k_sig == 0
    assert res_zero.low_k_advisory is True
    assert res_zero.odr == 0.0

    res_ext = z_curve_check(z_values=[7.5] * 25)
    assert res_ext.status == "consistent"
    assert res_ext.k_extreme == 25
    assert res_ext.k_fit == 0
    assert res_ext.edr == pytest.approx(1.0, abs=1e-12)
    assert res_ext.err == pytest.approx(1.0, abs=1e-12)
    assert res_ext.soric_fdr == pytest.approx(0.0, abs=1e-12)


# ---------------------------------------------------------------------------
# 6. CLI Integration (--checks, --exact-sprite, --input/--stdin) & 0-FP Docs
# ---------------------------------------------------------------------------


def test_cli_v24_forensics_checks_exact_sprite_and_zero_fp_repo_docs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for chk in ("group_f", "regression_table", "contingency_2x2", "z_curve"):
        assert chk in FORENSICS_CHECKS
        assert chk in VALID_CHECKS

    # 1. --exact-sprite CLI proves CLOSURE-lite impossibility on n=4, M=2.00, SD=1.63, [1, 5]
    sp_payload = {
        "sprite": {
            "label": "ClosureImpossible",
            "mean": "2.00",
            "sd": "1.63",
            "n": 4,
            "scale_min": 1,
            "scale_max": 5,
        }
    }
    sp_file = tmp_path / "closure_imp.json"
    write_json(sp_file, sp_payload)

    # Without --exact-sprite -> advisory WARNING (exit 0)
    code_heur, env_heur = _run_cli_json(
        capsys, ["check", "stats-integrity", "--input", str(sp_file), "--no-claims", "--json"]
    )
    assert code_heur == int(ExitCode.OK)
    assert env_heur["data"]["forensics_results"]["sprite"][0]["status"] == "no_solution_found"

    # With --exact-sprite -> mathematical impossibility proof ERROR (exit 4!)
    code_ex, env_ex = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--input",
            str(sp_file),
            "--exact-sprite",
            "--no-claims",
            "--json",
        ],
    )
    assert code_ex == int(ExitCode.GATE_BLOCKED)
    assert env_ex["data"]["forensics_results"]["sprite"][0]["status"] == "impossible_exhaustive"
    assert any(e["code"] == "FORENSICS_SPRITE_IMPOSSIBLE" for e in env_ex["errors"])

    # 2. Combined --stdin payload exercising group_f, regression_table, contingency_2x2, z_curve
    combo_payload = {
        "group_f": {
            "label": "BadANOVA",
            "groups": [(20, "10.00", "2.00"), (20, "12.00", "2.00"), (20, "14.00", "2.00")],
            "f_reported": "4.00",
            "df1": 2,
            "df2": 57,
        },
        "regression_table": {
            "label": "BadOR",
            "rows": [{"label": "X1", "or": "2.60", "ci_low": "1.23", "ci_high": "3.29"}],
        },
        "contingency_2x2": {
            "label": "Bad2x2",
            "a": 30,
            "b": 10,
            "c": 10,
            "d": 30,
            "chi2": "11.00",
            "or": "5.00",
        },
        "z_curve": {
            "label": "LowK",
            "z_values": [2.1, 2.2, 2.4, 2.5, 2.6],
        },
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(combo_payload)))
    code_all, env_all = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--stdin",
            "--checks",
            "group_f,regression_table,contingency_2x2,z_curve",
            "--no-claims",
            "--json",
        ],
    )
    assert code_all == int(ExitCode.OK)
    warn_codes = {w["code"] for w in env_all["warnings"]}
    assert warn_codes == {
        "FORENSICS_GROUP_F_MISMATCH",
        "FORENSICS_REGRESSION_TABLE_MISMATCH",
        "FORENSICS_CONTINGENCY_2X2_MISMATCH",
        "FORENSICS_Z_CURVE_LOW_K_ADVISORY",
    }
    summ = env_all["data"]["summary"]
    assert summ["group_f_checked"] == 1
    assert summ["regression_table_checked"] == 1
    assert summ["contingency_2x2_checked"] == 1
    assert summ["z_curve_checked"] == 1

    # Human mode renders new counters cleanly
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(combo_payload)))
    code_hum = cli_main(["check", "stats-integrity", "--stdin", "--no-claims"])
    hum_out = capsys.readouterr().out
    assert code_hum == int(ExitCode.OK)
    assert "group_f_checked" in hum_out
    assert "regression_table_checked" in hum_out
    assert "contingency_2x2_checked" in hum_out
    assert "z_curve_checked" in hum_out

    # 3. Document-level Z-curve 2.0 on a p-hacked 25-test Markdown manuscript
    phacked_doc = tmp_path / "phacked_corpus.md"
    lines_md = ["# Meta-Corpus Results\n"]
    for i in range(25):
        z_v = 1.98 + (i % 7) * 0.05
        p_v = float(2.0 * scipy_stats.norm.sf(z_v))
        lines_md.append(f"Study {i + 1} yielded z = {z_v:.2f}, p = {p_v:.3f}.\n")
    write_text_utf8(phacked_doc, "\n".join(lines_md))
    zc_rep = run_stats_integrity(docs=[phacked_doc], checks=["z_curve"], claims=False)
    assert zc_rep["summary"]["z_curve_checked"] == 1
    assert any(f["code"] == "FORENSICS_Z_CURVE_SELECTION_BIAS" for f in zc_rep["findings"])

    # 4. ZERO false positives on clean repository Markdown docs (README.md, AGENTS.md, SKILL.md)
    repo_root = Path(__file__).resolve().parents[1]
    clean_candidates = [repo_root / "README.md", repo_root / "AGENTS.md"]
    skills_dir = repo_root / ".agents" / "skills"
    if skills_dir.is_dir():
        clean_candidates.extend(sorted(skills_dir.glob("*/SKILL.md"))[:16])
    for md_path in clean_candidates:
        if not md_path.is_file():
            continue
        rep_new = audit_text(
            md_path.read_text(encoding="utf-8"),
            doc=md_path.name,
            checks=["group_f", "regression_table", "contingency_2x2", "z_curve", "sprite", "port"],
        )
        assert rep_new["findings"] == [], (md_path.name, rep_new["findings"])
