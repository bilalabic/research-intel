"""Wave 2A tests for Meta-Analysis Engine v2 (R `metafor` / Cochrane numerical parity).

Covers:
1. Measure-specific publication bias & robustness:
   - Pustejovsky & Rodgers (2019) variance-stabilized Egger test for SMD
   - Peters (2006) `1/N` WLS test & Harbord (2006) score test for binary `log_or`
   - Stanley & Doucouliagos (2014) conditional PET-PEESE estimator
   - Mathur & VanderWeele (2020, JRSS-C) Worst-Case meta-analysis & S-value
   - Walsh et al. (2014) single-RCT Fragility Index & Atal et al. (2019) binary MFI
2. Subgroup analysis (Borenstein & Higgins 2013) + stratified Okabe-Ito Forest Plot
3. Mixed-effects meta-regression (REML/PM/DL/SJ + KH F_M, Q_E, R^2) + Bubble Plot
4. Rare-event binary pooling (MH RBG/GR, Peto OR, double-zero warning/exclusion)
5. CHE-RVE clustered effects (Pustejovsky & Tipton 2022 + CR2 + rho sensitivity)
6. Viechtbauer & Cheung (2010) influence (`rstudent`, `cooks_d`, `dffits`, `hat`, `cov_r`)
7. Cumulative meta-analysis & Wetterslev (2009) OIS / D^2-adjusted RIS
8. CLI `ri stats meta` integration for all new options and plots
"""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from scipy import stats as sp_stats

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import read_json, write_json
from research_intel.core.security import PathEscapeError
from research_intel.export.meta_analysis import (
    che_rve_meta,
    compute_cumulative_meta,
    compute_ois_ris,
    egger_test,
    harbord_test,
    influence_diagnostics,
    mantel_haenszel_pool,
    mathur_vanderweele_sensitivity,
    meta_fragility_index,
    meta_regression,
    pet_peese_test,
    peters_test,
    peto_pool,
    pustejovsky_rodgers_test,
    run_meta_analysis,
    subgroup_analysis,
    walsh_fragility_index,
)
from research_intel.export.meta_plots import (
    plot_meta_bubble,
    render_forest_plot,
)
from research_intel.schemas.common import SCHEMA_VERSION, CliEnvelope, ExitCode

# Canonical Colditz et al. (1994, JAMA) BCG Vaccine dataset (R `metafor::dat.bcg`)
BCG_DAT: list[dict[str, Any]] = [
    {
        "study_id": "Aronson 1948",
        "a": 4, "b": 119, "c": 11, "d": 128, "year": 1948, "ablat": 44, "alloc": "random",
    },
    {
        "study_id": "Ferguson 1949",
        "a": 6, "b": 300, "c": 29, "d": 274, "year": 1949, "ablat": 55, "alloc": "random",
    },
    {
        "study_id": "Rosenthal 1960",
        "a": 3, "b": 228, "c": 11, "d": 209, "year": 1960, "ablat": 42, "alloc": "random",
    },
    {
        "study_id": "Hart 1977",
        "a": 62, "b": 13536, "c": 248, "d": 12619, "year": 1977, "ablat": 52, "alloc": "random",
    },
    {
        "study_id": "Frimodt-Moller 1973",
        "a": 33, "b": 5036, "c": 47, "d": 5761, "year": 1973, "ablat": 13, "alloc": "alternate",
    },
    {
        "study_id": "Stein 1953",
        "a": 180, "b": 1361, "c": 372, "d": 1079, "year": 1953, "ablat": 44, "alloc": "alternate",
    },
    {
        "study_id": "Vandiviere 1973",
        "a": 8, "b": 2537, "c": 10, "d": 619, "year": 1973, "ablat": 19, "alloc": "random",
    },
    {
        "study_id": "TPT Madras 1980",
        "a": 505, "b": 87886, "c": 499, "d": 87892, "year": 1980, "ablat": 13, "alloc": "random",
    },
    {
        "study_id": "Coetzee 1968",
        "a": 29, "b": 7470, "c": 45, "d": 7232, "year": 1968, "ablat": 27, "alloc": "random",
    },
    {
        "study_id": "Rosenthal 1961",
        "a": 17, "b": 1699, "c": 65, "d": 1600, "year": 1961, "ablat": 42, "alloc": "systematic",
    },
    {
        "study_id": "Comstock 1974",
        "a": 186, "b": 50448, "c": 141, "d": 27197,
        "year": 1974, "ablat": 18, "alloc": "systematic",
    },
    {
        "study_id": "Comstock 1976",
        "a": 5, "b": 2493, "c": 3, "d": 2338, "year": 1976, "ablat": 33, "alloc": "systematic",
    },
    {
        "study_id": "Comstock 1974b",
        "a": 27, "b": 16886, "c": 29, "d": 17825, "year": 1974, "ablat": 33, "alloc": "systematic",
    },
]


def _assert_finite_json(obj: Any) -> None:
    dumped = json.dumps(obj, allow_nan=False)
    assert "NaN" not in dumped and "Infinity" not in dumped


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    out = capsys.readouterr().out
    payload = json.loads(out)
    CliEnvelope.model_validate(payload)
    return code, payload


# ---------------------------------------------------------------------------
# 1. Measure-specific publication bias: Pustejovsky-Rodgers, Peters, Harbord
# ---------------------------------------------------------------------------


def test_pustejovsky_rodgers_smd_exact_oracle_and_warning() -> None:
    """Verify Pustejovsky & Rodgers (2019) W_i regression matches OLS(g/W ~ 1/W) to 1e-12."""
    smd_studies = [
        {"study_id": "S1", "m1": 52.0, "sd1": 10.0, "n1": 150, "m2": 50.0, "sd2": 10.0, "n2": 150},
        {"study_id": "S2", "m1": 52.5, "sd1": 10.0, "n1": 100, "m2": 50.0, "sd2": 10.0, "n2": 100},
        {"study_id": "S3", "m1": 54.0, "sd1": 10.0, "n1": 60, "m2": 50.0, "sd2": 10.0, "n2": 60},
        {"study_id": "S4", "m1": 56.5, "sd1": 10.0, "n1": 35, "m2": 50.0, "sd2": 10.0, "n2": 35},
        {"study_id": "S5", "m1": 59.0, "sd1": 10.0, "n1": 22, "m2": 50.0, "sd2": 10.0, "n2": 22},
        {"study_id": "S6", "m1": 62.5, "sd1": 10.0, "n1": 15, "m2": 50.0, "sd2": 10.0, "n2": 15},
    ]
    res = run_meta_analysis(smd_studies, measure="smd", estimator="reml")
    _assert_finite_json(res)

    # Standard Egger emits SMD correlation warning
    assert any(w["code"] == "EGGER_SMD_CORRELATION_WARNING" for w in res["warnings"])

    pr = res["publication_bias"]["pustejovsky_rodgers"]
    assert pr["available"] is True
    assert pr["method"] == "pustejovsky_rodgers_2019"
    assert pr["df"] == 4

    # Independent algebraic oracle: OLS of (g_i / W_i) on (1 / W_i)
    g_arr = np.array([st["yi"] for st in res["studies"]], dtype=float)
    n1_arr = np.array([st["n1"] for st in res["studies"]], dtype=float)
    n2_arr = np.array([st["n2"] for st in res["studies"]], dtype=float)
    w_arr = np.sqrt((n1_arr + n2_arr) / (n1_arr * n2_arr))
    lr = sp_stats.linregress(1.0 / w_arr, g_arr / w_arr)

    assert pr["intercept"] == pytest.approx(lr.intercept, abs=1e-12)
    assert pr["asymmetry_slope"] == pytest.approx(lr.intercept, abs=1e-12)
    assert pr["slope"] == pytest.approx(lr.slope, abs=1e-12)
    assert pr["se"] == pytest.approx(lr.intercept_stderr, abs=1e-12)
    assert pr["t"] == pytest.approx(lr.intercept / lr.intercept_stderr, abs=1e-12)
    assert pr["p"] < 0.005

    # Equal arm sizes across all studies -> unidentifiable, strictly finite
    pr_const = pustejovsky_rodgers_test([0.2, 0.4, 0.6], [20, 20, 20], [20, 20, 20])
    assert pr_const["available"] is False
    _assert_finite_json(pr_const)


def test_peters_and_harbord_binary_log_or_oracles_on_bcg_and_asymmetric_funnel() -> None:
    """Verify Peters (2006) & Harbord (2006) against exact R `meta::metabias` formulas."""
    res_or = run_meta_analysis(BCG_DAT, measure="log_or", estimator="reml")
    _assert_finite_json(res_or)
    assert any(w["code"] == "EGGER_LOG_OR_CORRELATION_WARNING" for w in res_or["warnings"])

    peters = res_or["publication_bias"]["peters"]
    harbord = res_or["publication_bias"]["harbord"]
    assert peters["available"] is True
    assert harbord["available"] is True
    assert peters["df"] == 11
    assert harbord["df"] == 11

    # Independent R `meta::metabias(..., method="peters")` WLS oracle on BCG
    x_inv_n = np.array([1.0 / (s["a"] + s["b"] + s["c"] + s["d"]) for s in BCG_DAT], dtype=float)
    y_lor = np.array(
        [math.log((s["a"] * s["d"]) / (s["b"] * s["c"])) for s in BCG_DAT], dtype=float
    )
    w_pet = np.array(
        [
            (s["a"] + s["c"]) * (s["b"] + s["d"]) / (s["a"] + s["b"] + s["c"] + s["d"])
            for s in BCG_DAT
        ],
        dtype=float,
    )
    w_sum = float(np.sum(w_pet))
    xm = float(np.dot(w_pet, x_inv_n) / w_sum)
    ym = float(np.dot(w_pet, y_lor) / w_sum)
    sxx = float(np.dot(w_pet, (x_inv_n - xm) ** 2))
    slope_pet = float(np.dot(w_pet, (x_inv_n - xm) * (y_lor - ym)) / sxx)
    int_pet = ym - slope_pet * xm
    rss_pet = float(np.dot(w_pet, (y_lor - (int_pet + slope_pet * x_inv_n)) ** 2))
    se_pet = math.sqrt((rss_pet / 11.0) / sxx)
    t_pet = slope_pet / se_pet
    p_pet = float(2.0 * sp_stats.t.sf(abs(t_pet), 11))

    assert peters["slope"] == pytest.approx(slope_pet, abs=1e-10)
    assert peters["se"] == pytest.approx(se_pet, abs=1e-10)
    assert peters["t"] == pytest.approx(t_pet, abs=1e-10)
    assert peters["p"] == pytest.approx(p_pet, abs=1e-10)
    assert peters["t"] == pytest.approx(-1.36248, abs=1e-4)
    assert peters["p"] == pytest.approx(0.20029, abs=1e-4)

    # Independent R `meta::metabias(..., method="score")` Harbord OLS oracle on BCG
    z_vec, v_vec = [], []
    for s in BCG_DAT:
        n1, n2 = s["a"] + s["b"], s["c"] + s["d"]
        nt = n1 + n2
        z_vec.append((s["a"] * s["d"] - s["b"] * s["c"]) / nt)
        v_vec.append((n1 * n2 * (s["a"] + s["c"]) * (s["b"] + s["d"])) / ((nt**2) * (nt - 1)))
    z_arr = np.array(z_vec, dtype=float)
    sv_arr = np.sqrt(np.array(v_vec, dtype=float))
    lr_h = sp_stats.linregress(sv_arr, z_arr / sv_arr)
    t_h = lr_h.intercept / lr_h.intercept_stderr
    p_h = float(2.0 * sp_stats.t.sf(abs(t_h), 11))

    assert harbord["intercept"] == pytest.approx(lr_h.intercept, abs=1e-10)
    assert harbord["se"] == pytest.approx(lr_h.intercept_stderr, abs=1e-10)
    assert harbord["t"] == pytest.approx(t_h, abs=1e-10)
    assert harbord["p"] == pytest.approx(p_h, abs=1e-10)
    assert harbord["t"] == pytest.approx(-1.25647, abs=1e-4)
    assert harbord["p"] == pytest.approx(0.23497, abs=1e-4)

    # Strongly asymmetric binary funnel with a double-zero study excluded gracefully
    asym_bin = [
        {"study_id": "L1", "a": 100, "b": 900, "c": 98, "d": 902},
        {"study_id": "L2", "a": 80, "b": 720, "c": 77, "d": 723},
        {"study_id": "M1", "a": 35, "b": 165, "c": 22, "d": 178},
        {"study_id": "M2", "a": 28, "b": 122, "c": 14, "d": 136},
        {"study_id": "S1", "a": 22, "b": 28, "c": 6, "d": 44},
        {"study_id": "S2", "a": 18, "b": 17, "c": 3, "d": 32},
        {"study_id": "S3", "a": 14, "b": 11, "c": 1, "d": 24},
        {"study_id": "DZ", "a": 0, "b": 20, "c": 0, "d": 20},
    ]
    p_asym = peters_test(asym_bin)
    h_asym = harbord_test(asym_bin)
    assert p_asym["k_excluded_zero_margin"] == 1
    assert h_asym["k_excluded_zero_var"] == 1
    assert p_asym["p"] < 0.01
    assert h_asym["p"] < 0.01


# ---------------------------------------------------------------------------
# 2. PET-PEESE (Stanley & Doucouliagos 2014) & Mathur-VanderWeele S-value
# ---------------------------------------------------------------------------


def test_pet_peese_conditional_selection_and_egger_identity() -> None:
    """Verify exact PET-Egger algebraic identity and conditional PET vs PEESE switching."""
    # Case A: Pure null effect (true theta = 0) with strong small-study publication bias
    # + realistic sampling scatter -> PET stays near 0 (selects PET, never false PEESE)
    null_biased_y = [0.06, 0.14, 0.12, 0.30, 0.34, 0.62, 0.72, 1.08]
    null_biased_se = [0.04, 0.06, 0.09, 0.14, 0.21, 0.30, 0.42, 0.55]
    null_biased_v = [s * s for s in null_biased_se]

    pp_null = pet_peese_test(null_biased_y, null_biased_v)
    eg_null = egger_test(null_biased_y, null_biased_v)
    _assert_finite_json(pp_null)
    assert pp_null["available"] is True
    # Exact algebraic identity between PET (y ~ se, w=1/v) and Egger (y/se ~ 1/se)
    assert pp_null["pet"]["estimate"] == pytest.approx(eg_null["slope"], abs=1e-12)
    assert pp_null["pet"]["bias_slope"] == pytest.approx(eg_null["intercept"], abs=1e-12)
    assert pp_null["pet"]["bias_p"] == pytest.approx(eg_null["p"], abs=1e-12)
    assert pp_null["pet"]["p"] >= 0.10
    assert pp_null["selected_model"] == "pet"
    assert abs(pp_null["selected_estimate"]) < 0.15

    # Case A2: Over-corrected PET crossing zero (negative intercept despite positive unadj effect)
    # -> Stanley & Doucouliagos (2014) directional rule keeps PET instead of falsely using PEESE!
    overcorr_y = [0.02, 0.05, 0.10, 0.18, 0.30, 0.52, 0.78, 1.05]
    pp_over = pet_peese_test(overcorr_y, null_biased_v)
    assert pp_over["pet"]["estimate"] < 0.0
    assert pp_over["selected_model"] == "pet"

    # Case B: Genuine strong positive effect (~0.60) + small-study quadratic bias
    # -> PET rejects H0 in the positive direction at p < 0.10 -> conditionally switches to PEESE!
    true_y = [0.61, 0.63, 0.66, 0.72, 0.80, 0.94, 1.12, 1.38]
    true_se = [0.04, 0.06, 0.09, 0.13, 0.18, 0.25, 0.34, 0.45]
    true_v = [s * s for s in true_se]

    pp_true = pet_peese_test(true_y, true_v)
    _assert_finite_json(pp_true)
    assert pp_true["pet"]["p"] < 0.10
    assert pp_true["selected_model"] == "peese"
    assert pp_true["selected_estimate"] == pytest.approx(pp_true["peese"]["estimate"], abs=1e-12)
    assert pp_true["peese"]["estimate"] == pytest.approx(0.60, abs=0.06)


def test_mathur_vanderweele_worst_case_and_s_value_exact_identities() -> None:
    """Verify Mathur & VanderWeele (2020) worst-case estimate, FE Theorem 1, and RE S-value."""
    # Mix of affirmative (z >= 1.96) and negative non-affirmative studies -> finite S-value > 1
    yi = [0.85, 0.70, 0.65, 0.55, -0.12, -0.18, 0.05]
    vi = [0.04, 0.05, 0.06, 0.05, 0.06, 0.07, 0.08]
    mv = mathur_vanderweele_sensitivity(yi, vi, estimator="reml", ci_method="mkh")
    _assert_finite_json(mv)
    assert mv["available"] is True
    assert mv["favor_positive"] is True
    assert mv["k_affirmative"] == 4
    assert mv["k_non_affirmative"] == 3
    assert mv["null_attainable"] is True
    assert mv["s_value_null"] is not None and mv["s_value_null"] > 1.0

    # Exact Mathur & VanderWeele (2020) Theorem 1 FE S-value: Y1 / (-Y0)
    y_arr = np.array(yi)
    v_arr = np.array(vi)
    aff = (y_arr / np.sqrt(v_arr)) >= sp_stats.norm.ppf(0.975)
    y1 = float(np.sum(y_arr[aff] / v_arr[aff]))
    y0 = float(np.sum(y_arr[~aff] / v_arr[~aff]))
    assert mv["s_value_null_fe"] == pytest.approx(y1 / (-y0), rel=1e-10)

    # Worst-case matches RE meta-analysis on non-affirmative studies alone
    na_studies = [
        {"study_id": f"NA{i}", "yi": float(y), "vi": float(v)}
        for i, (y, v) in enumerate(zip(y_arr[~aff], v_arr[~aff], strict=True))
    ]
    na_fit = run_meta_analysis(na_studies, estimator="reml", ci_method="mkh", include_bias=False)
    assert mv["worst_case"]["available"] is True
    assert mv["worst_case"]["estimate"] == pytest.approx(
        na_fit["random_effects"]["estimate"], abs=1e-10
    )

    # Unattainable null: non-affirmative studies stay positive -> s_value_null is None (finite),
    # yet worst_case CI crosses 0 -> ci_null_attainable MUST be True with finite s_value_ci!
    pos_yi = [0.90, 0.80, 0.75, 0.30, 0.25]
    pos_vi = [0.04, 0.05, 0.05, 0.09, 0.10]
    mv_unatt = mathur_vanderweele_sensitivity(pos_yi, pos_vi)
    _assert_finite_json(mv_unatt)
    assert mv_unatt["null_attainable"] is False
    assert mv_unatt["s_value_null"] is None
    assert mv_unatt["worst_case"]["estimate"] > 0.0
    assert mv_unatt["worst_case"]["ci_low"] < 0.0
    assert mv_unatt["ci_null_attainable"] is True
    assert mv_unatt["s_value_ci"] is not None and mv_unatt["s_value_ci"] >= 1.0

    # Regression (k_non_aff == 1): sandwich variance shrinks as O(1/eta^2) -> 0,
    # so se_rob MUST enforce the model-variance floor sqrt(var_model) at every eta.
    k1_yi = [0.90, 0.85, 0.80, 0.20]
    k1_vi = [0.04, 0.05, 0.05, 0.09]
    mv_k1 = mathur_vanderweele_sensitivity(k1_yi, k1_vi, estimator="reml", ci_method="mkh")
    _assert_finite_json(mv_k1)
    assert mv_k1["k_non_affirmative"] == 1
    assert mv_k1["null_attainable"] is False
    assert mv_k1["s_value_null"] is None
    assert mv_k1["worst_case"]["ci_low"] < 0.0
    assert mv_k1["ci_null_attainable"] is True
    assert mv_k1["s_value_ci"] is not None and mv_k1["s_value_ci"] >= 1.0
    y_k1 = np.array(k1_yi, dtype=float)
    v_k1 = np.array(k1_vi, dtype=float)
    aff_k1 = (y_k1 / np.sqrt(v_k1)) >= sp_stats.norm.ppf(0.975)
    for pt in mv_k1["eta_curve"]:
        s_vec = np.where(aff_k1, 1.0, float(pt["eta"]))
        w_eta = s_vec / (v_k1 + float(pt["tau2"]))
        var_model = float(np.dot(w_eta * w_eta, v_k1 + float(pt["tau2"]))) / (
            float(np.sum(w_eta)) ** 2
        )
        assert pt["se"] >= math.sqrt(var_model) - 1e-12

    # Negative favored direction (BCG protective effect)
    res_bcg = run_meta_analysis(BCG_DAT, measure="log_rr", estimator="reml")
    mv_bcg = res_bcg["publication_bias"]["mathur_vanderweele"]
    assert mv_bcg["favor_positive"] is False
    assert mv_bcg["k_affirmative"] >= 1


# ---------------------------------------------------------------------------
# 3. Fragility Index: Walsh (2014) single-RCT & Atal (2019) binary MFI
# ---------------------------------------------------------------------------


def test_walsh_single_rct_and_atal_meta_fragility_index() -> None:
    """Verify exact Walsh Fisher-exact step transition and Atal binary MFI convergence."""
    # Single-RCT Walsh FI: statistically significant trial (15/100 vs 5/100)
    w = walsh_fragility_index(15, 85, 5, 95, alpha=0.05)
    _assert_finite_json(w)
    assert w["significant_at_baseline"] is True
    fi = w["fragility_index"]
    assert fi >= 1
    assert w["p_initial"] < 0.05
    assert w["p_final"] >= 0.05
    assert w["modified_arm"] == "arm2"
    # Verify exact boundary: fi - 1 moves is STILL < 0.05, fi moves is >= 0.05
    p_before = float(sp_stats.fisher_exact([[15, 85], [5 + fi - 1, 95 - (fi - 1)]]).pvalue)
    p_after = float(sp_stats.fisher_exact([[15, 85], [5 + fi, 95 - fi]]).pvalue)
    assert p_before < 0.05 <= p_after
    assert w["fragility_quotient"] == pytest.approx(fi / 200.0, abs=1e-12)

    # Non-significant RCT -> FI == 0
    w_ns = walsh_fragility_index(10, 90, 9, 91)
    assert w_ns["significant_at_baseline"] is False
    assert w_ns["fragility_index"] == 0

    # Atal (2019) Meta-Analytic Fragility Index on a fragile 4-trial binary meta-analysis
    fragile_ma = [
        {"study_id": "T1", "a": 12, "b": 88, "c": 24, "d": 76},
        {"study_id": "T2", "a": 10, "b": 90, "c": 20, "d": 80},
        {"study_id": "T3", "a": 14, "b": 86, "c": 22, "d": 78},
        {"study_id": "T4", "a": 9, "b": 91, "c": 18, "d": 82},
    ]
    mfi = meta_fragility_index(fragile_ma, measure="log_or", estimator="dl", ci_method="wald")
    _assert_finite_json(mfi)
    assert mfi["available"] is True
    assert mfi["significant_at_baseline"] is True
    assert mfi["converged"] is True
    assert 1 <= mfi["mfi"] <= 20
    assert mfi["ci_initial"][1] < 0.0
    assert mfi["ci_final"][1] >= 0.0
    assert sum(m["total_changes"] for m in mfi["study_modifications"].values()) == mfi["mfi"]
    assert mfi["fragility_quotient"] == pytest.approx(mfi["mfi"] / 800.0, abs=1e-12)

    # Non-significant binary meta-analysis -> mfi == 0
    nonsig_ma = [
        {"study_id": "N1", "a": 10, "b": 90, "c": 11, "d": 89},
        {"study_id": "N2", "a": 12, "b": 88, "c": 11, "d": 89},
        {"study_id": "N3", "a": 9, "b": 91, "c": 10, "d": 90},
    ]
    mfi_ns = meta_fragility_index(nonsig_ma, measure="log_or")
    assert mfi_ns["mfi"] == 0
    assert mfi_ns["significant_at_baseline"] is False


# ---------------------------------------------------------------------------
# 4. Subgroup Analysis (Borenstein & Higgins 2013) + Stratified Forest Plot
# ---------------------------------------------------------------------------


def test_subgroup_analysis_cochran_identity_and_stratified_forest_plot(tmp_path: Path) -> None:
    """Verify Q_within + Q_between_fe == Q_total, RE Q_between, and stratified Forest Plot."""
    res = run_meta_analysis(
        BCG_DAT,
        measure="log_rr",
        estimator="reml",
        ci_method="mkh",
        subgroup_col="alloc",
    )
    _assert_finite_json(res)
    sg = res["subgroup_analysis"]
    assert sg["available"] is True
    assert sg["subgroup_col"] == "alloc"
    assert sg["num_subgroups"] == 3
    assert {g["name"] for g in sg["subgroups"]} == {"random", "alternate", "systematic"}

    # Exact Cochran additive partition: Q_within + Q_between_fe == Q_total
    assert sg["df_within"] + sg["df_between"] == res["heterogeneity"]["df"]
    assert sg["q_within"] + sg["q_between_fe"] == pytest.approx(
        res["heterogeneity"]["q"], abs=1e-9
    )

    # Independent verification of Borenstein-Higgins RE Q_between
    w_re = np.array([1.0 / (g["random_effects"]["wald_se"] ** 2) for g in sg["subgroups"]])
    mu_re = np.array([g["random_effects"]["estimate"] for g in sg["subgroups"]])
    mu_bar = float(np.dot(w_re, mu_re) / np.sum(w_re))
    qb_expected = float(np.dot(w_re, (mu_re - mu_bar) ** 2))
    assert sg["q_between"] == pytest.approx(qb_expected, abs=1e-10)
    assert sg["p_between"] == pytest.approx(float(sp_stats.chi2.sf(qb_expected, 2)), abs=1e-10)

    # Strong true subgroup separation -> p_between < 0.001
    div_studies = [
        {"study_id": "A1", "yi": 0.95, "vi": 0.04, "arm": "high_dose"},
        {"study_id": "A2", "yi": 1.05, "vi": 0.05, "arm": "high_dose"},
        {"study_id": "A3", "yi": 0.90, "vi": 0.04, "arm": "high_dose"},
        {"study_id": "B1", "yi": -0.35, "vi": 0.05, "arm": "low_dose"},
        {"study_id": "B2", "yi": -0.25, "vi": 0.04, "arm": "low_dose"},
        {"study_id": "B3", "yi": -0.30, "vi": 0.04, "arm": "low_dose"},
    ]
    sg_div = subgroup_analysis(div_studies, subgroup_col="arm", estimator="reml")
    assert sg_div["p_between"] < 1e-6

    # Stratified Okabe-Ito Forest Plot 4-file bundle (both TR and EN)
    forest_meta = render_forest_plot(res, tmp_path / "bcg_stratified_forest.png", locale="tr")
    _assert_finite_json(forest_meta)
    assert forest_meta["stratified"] is True
    assert forest_meta["subgroup_col"] == "alloc"
    for ext in ("png", "svg", "csv", "json"):
        p = Path(forest_meta["paths"][ext])
        assert p.is_file() and p.stat().st_size > 0
    assert Path(forest_meta["paths"]["png"]).read_bytes().startswith(b"\x89PNG")
    with Path(forest_meta["paths"]["csv"]).open(encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    row_types = [r[0] for r in rows[1:]]
    assert row_types.count("subgroup_re") == 3
    assert row_types.count("study") == 13


# ---------------------------------------------------------------------------
# 5. Mixed-Effects Meta-Regression (R `metafor` BCG Golden Parity) + Bubble Plot
# ---------------------------------------------------------------------------


def test_meta_regression_bcg_ablat_matches_r_metafor_and_bubble_plot(tmp_path: Path) -> None:
    """Verify BCG `log_rr ~ ablat` (REML+KH) against R `metafor` (Viechtbauer 2010, JSS 36(3))."""
    res = run_meta_analysis(
        BCG_DAT,
        measure="log_rr",
        estimator="reml",
        ci_method="mkh",
        moderators=["ablat"],
    )
    _assert_finite_json(res)
    mr = res["meta_regression"]
    assert mr["available"] is True
    assert mr["k"] == 13
    assert mr["p_params"] == 2

    # Published R `metafor` golden references (Viechtbauer 2010, JSS 36(3), p. 12)
    rhet = mr["residual_heterogeneity"]
    assert rhet["tau2"] == pytest.approx(0.07635, abs=5e-5)
    assert rhet["r2_percent"] == pytest.approx(75.63, abs=0.05)
    assert rhet["q_e"] == pytest.approx(30.73309, abs=5e-5)
    assert rhet["df_e"] == 11
    assert rhet["p_qe"] == pytest.approx(0.001214, abs=5e-5)

    coefs = {c["name"]: c for c in mr["coefficients"]}
    assert coefs["intercept"]["estimate"] == pytest.approx(0.25147, abs=5e-5)
    assert coefs["intercept"]["se_wald"] == pytest.approx(0.24910, abs=5e-5)
    assert coefs["ablat"]["estimate"] == pytest.approx(-0.02910, abs=5e-5)
    assert coefs["ablat"]["se_wald"] == pytest.approx(0.00720, abs=5e-5)
    assert coefs["ablat"]["se_mkh"] == pytest.approx(0.00820, abs=5e-5)

    omni = mr["omnibus"]
    assert omni["q_m"] == pytest.approx(16.35823, abs=5e-4)
    assert omni["f_m"] == pytest.approx(12.59098, abs=5e-4)
    assert omni["df1"] == 1 and omni["df2"] == 11
    # Exact single-moderator algebraic identity: F_M == t_mkh^2 and p_fm == p_mkh
    assert omni["f_m"] == pytest.approx(coefs["ablat"]["t_mkh"] ** 2, abs=1e-10)
    assert omni["p_fm"] == pytest.approx(coefs["ablat"]["p_mkh"], abs=1e-10)

    # Multi-moderator meta-regression across REML / PM / DL / SJ
    for est in ("reml", "pm", "dl", "sj"):
        mr_multi = meta_regression(
            BCG_DAT,
            moderators=["ablat", "year"],
            measure="log_rr",
            estimator=est,  # type: ignore[arg-type]
            ci_method="mkh",
        )
        _assert_finite_json(mr_multi)
        assert mr_multi["p_params"] == 3
        assert mr_multi["omnibus"]["df1"] == 2
        assert mr_multi["omnibus"]["df2"] == 10
        assert mr_multi["residual_heterogeneity"]["tau2"] >= 0.0

    # Okabe-Ito Bubble Plot (4-file bundle, TR & EN, watermark & G4 path traversal guard)
    bubble_en = plot_meta_bubble(res, tmp_path / "bcg_bubble_en.png", locale="en", synthetic=False)
    bubble_tr = plot_meta_bubble(mr, tmp_path / "bcg_bubble_tr", locale="tr", synthetic=True)
    for bmeta in (bubble_en, bubble_tr):
        _assert_finite_json(bmeta)
        assert bmeta["moderator"] == "ablat"
        for ext in ("png", "svg", "csv", "json"):
            p = Path(bmeta["paths"][ext])
            assert p.is_file() and p.stat().st_size > 0
        assert Path(bmeta["paths"]["png"]).read_bytes().startswith(b"\x89PNG")
        assert "<svg" in Path(bmeta["paths"]["svg"]).read_text(encoding="utf-8")
        jmeta = read_json(Path(bmeta["paths"]["json"]))
        assert len(jmeta["files"]) == 4
    assert bubble_tr["watermark_applied"] is True
    with pytest.raises(PathEscapeError):
        plot_meta_bubble(res, r"a\..\b/evil.png")


# ---------------------------------------------------------------------------
# 6. Rare-Event Binary Pooling (Mantel-Haenszel & Peto + Double-Zero Handling)
# ---------------------------------------------------------------------------


def test_rare_event_mh_peto_golden_parity_and_double_zero_handling() -> None:
    """Verify MH (RBG/GR) and Peto against R `metafor::rma.mh` / `rma.peto`."""
    # Exact R `metafor::rma.mh` & `metafor::rma.peto` golden references on BCG
    mh_or = mantel_haenszel_pool(BCG_DAT, measure="log_or")
    mh_rr = mantel_haenszel_pool(BCG_DAT, measure="log_rr")
    peto = peto_pool(BCG_DAT)
    _assert_finite_json({"mh_or": mh_or, "mh_rr": mh_rr, "peto": peto})

    assert mh_or["zero_continuity_correction"] is True
    assert mh_or["estimate"] == pytest.approx(-0.473411, abs=5e-5)
    assert mh_or["se"] == pytest.approx(0.041008, abs=5e-5)
    assert mh_or["variance_method"] == "robins_breslow_greenland_1986"

    assert mh_rr["estimate"] == pytest.approx(-0.453710, abs=5e-5)
    assert mh_rr["se"] == pytest.approx(0.039337, abs=5e-5)

    assert peto["estimate"] == pytest.approx(-0.474446, abs=5e-5)
    assert peto["se"] == pytest.approx(0.040659, abs=5e-5)
    assert peto["q_peto"] == pytest.approx(167.7302, abs=1e-3)

    # Rare-event dataset with single-zero AND double-zero (a=0, c=0) trials
    rare_trials = [
        {"study_id": "R1", "a": 0, "b": 100, "c": 4, "d": 96},
        {"study_id": "R2", "a": 1, "b": 149, "c": 5, "d": 145},
        {"study_id": "R3", "a": 0, "b": 80, "c": 0, "d": 80},  # double-zero!
        {"study_id": "R4", "a": 2, "b": 198, "c": 7, "d": 193},
        {"study_id": "R5", "a": 0, "b": 60, "c": 0, "d": 60},  # double-zero!
    ]

    # MH and Peto naturally ignore double-zero trials (zero continuity correction!)
    res_mh_keep = run_meta_analysis(
        rare_trials, measure="log_or", binary_method="mh", exclude_double_zero=False
    )
    res_mh_excl = run_meta_analysis(
        rare_trials, measure="log_or", binary_method="mh", exclude_double_zero=True
    )
    res_peto = run_meta_analysis(rare_trials, measure="log_or", binary_method="peto")
    _assert_finite_json({"mh_keep": res_mh_keep, "mh_excl": res_mh_excl, "peto": res_peto})

    assert res_mh_keep["fixed_effect"]["estimate"] == pytest.approx(
        res_mh_excl["fixed_effect"]["estimate"], abs=1e-12
    )
    assert res_mh_keep["fixed_effect"]["se"] == pytest.approx(
        res_mh_excl["fixed_effect"]["se"], abs=1e-12
    )
    assert res_mh_keep["k"] == 5
    assert res_mh_excl["k"] == 3
    assert set(res_mh_excl["binary_pooling"]["excluded_double_zero_studies"]) == {"R3", "R5"}
    assert any(w["code"] == "DOUBLE_ZERO_STUDIES_DETECTED" for w in res_mh_keep["warnings"])
    assert any(w["code"] == "DOUBLE_ZERO_STUDIES_DETECTED" for w in res_peto["warnings"])

    # Default IVW preserves backward-compatible retention of double-zero trials
    res_ivw_def = run_meta_analysis(rare_trials, measure="log_or")
    assert res_ivw_def["binary_method"] == "ivw"
    assert res_ivw_def["k"] == 5
    assert any(w["code"] == "DOUBLE_ZERO_STUDIES_DETECTED" for w in res_ivw_def["warnings"])

    # Peto on non-log_or fails closed
    with pytest.raises(ValueError, match="log_or"):
        run_meta_analysis(rare_trials, measure="log_rr", binary_method="peto")


# ---------------------------------------------------------------------------
# 7. CHE-RVE Clustered Dependent Effects (Pustejovsky & Tipton 2022 + CR2)
# ---------------------------------------------------------------------------


def test_che_rve_clustered_effects_cr2_satterthwaite_and_rho_sensitivity() -> None:
    """Verify CHE REML, CR2 Satterthwaite df exact theorems, and rho=(0.2, 0.5, 0.8) sensitivity."""
    # Balanced clustered dataset: J=6 equal-weight clusters x 2 outcomes => df_satt == J - 1 == 5.0
    balanced_clustered: list[dict[str, Any]] = []
    cluster_means = [0.25, 0.45, 0.65, 0.35, 0.80, 0.50]
    for j, cmean in enumerate(cluster_means, start=1):
        balanced_clustered.append(
            {"study_id": f"C{j}_a", "cluster": f"CL{j}", "yi": cmean - 0.05, "vi": 0.04}
        )
        balanced_clustered.append(
            {"study_id": f"C{j}_b", "cluster": f"CL{j}", "yi": cmean + 0.05, "vi": 0.04}
        )

    che_bal = che_rve_meta(balanced_clustered, cluster_col="cluster", rho=0.6)
    _assert_finite_json(che_bal)
    assert che_bal["available"] is True
    assert che_bal["num_clusters"] == 6
    assert che_bal["k"] == 12
    # Exact mathematical theorem: equal cluster weights => Satterthwaite df == J - 1 == 5.0
    assert che_bal["df_satt"] == pytest.approx(5.0, abs=1e-9)
    assert che_bal["estimate"] == pytest.approx(float(np.mean(cluster_means)), abs=1e-9)
    # CR2 SE matches sample SD of cluster means / sqrt(J) identically for equal weights!
    expected_cr2_se = float(np.std(cluster_means, ddof=1) / math.sqrt(6.0))
    assert che_bal["se_cr2"] == pytest.approx(expected_cr2_se, abs=1e-9)

    # Sensitivity table covers rho in (0.2, 0.5, 0.8)
    sens_rhos = [row["rho"] for row in che_bal["rho_sensitivity"]]
    assert sens_rhos == [0.2, 0.5, 0.8]

    # Exact theorem for J = 2 clusters with unequal weights -> df_satt == 1.0 + low-df warning
    two_clusters = [
        {"study_id": "A1", "cid": "G1", "yi": 0.30, "vi": 0.02},
        {"study_id": "A2", "cid": "G1", "yi": 0.40, "vi": 0.03},
        {"study_id": "A3", "cid": "G1", "yi": 0.35, "vi": 0.025},
        {"study_id": "B1", "cid": "G2", "yi": 0.85, "vi": 0.08},
    ]
    res_che2 = run_meta_analysis(two_clusters, cluster_col="cid", rho=0.5)
    _assert_finite_json(res_che2)
    assert res_che2["che_rve"]["df_satt"] == pytest.approx(1.0, abs=1e-9)
    assert any(w["code"] == "CHE_RVE_LOW_DF_WARNING" for w in res_che2["warnings"])

    # Singleton clusters (1 effect per cluster) -> CHE tau2_between matches standard REML tau2
    bcg_base = run_meta_analysis(
        BCG_DAT, measure="log_rr", include_bias=False, include_influence=False
    )
    singletons = [
        {"study_id": f"U{i}", "cid": f"U{i}", "yi": st["yi"], "vi": st["vi"]}
        for i, st in enumerate(bcg_base["studies"])
    ]
    che_single = che_rve_meta(singletons, cluster_col="cid", rho=0.6)
    assert che_single["tau2_between"] == pytest.approx(0.313243, abs=1e-4)
    assert che_single["omega2_within"] == 0.0


# ---------------------------------------------------------------------------
# 8. Influence Diagnostics (Viechtbauer & Cheung 2010), Cumulative & OIS/RIS
# ---------------------------------------------------------------------------


def test_viechtbauer_cheung_influence_diagnostics_exact_identities() -> None:
    """Verify rstudent, cooks_d, dffits, hat, cov_r formulas and outlier flagging."""
    outlier_data: list[dict[str, Any]] = [
        {"study_id": "Core1", "yi": 0.20, "vi": 0.04},
        {"study_id": "Core2", "yi": 0.22, "vi": 0.05},
        {"study_id": "Core3", "yi": 0.19, "vi": 0.04},
        {"study_id": "Core4", "yi": 0.21, "vi": 0.05},
        {"study_id": "Core5", "yi": 0.20, "vi": 0.045},
        {"study_id": "Outlier", "yi": 2.40, "vi": 0.04},
    ]
    res = run_meta_analysis(outlier_data, estimator="reml", ci_method="mkh")
    _assert_finite_json(res)
    diags = res["influence"]["diagnostics"]
    assert len(diags) == 6

    # Standalone entry point matches embedded diagnostics
    diags_direct = influence_diagnostics(
        [s["yi"] for s in outlier_data],
        [s["vi"] for s in outlier_data],
        study_ids=[s["study_id"] for s in outlier_data],
        estimator="reml",
    )
    assert diags_direct == diags

    # Hat values sum to 1.0 identically
    assert sum(d["hat"] for d in diags) == pytest.approx(1.0, abs=1e-12)

    by_id = {d["study_id"]: d for d in diags}
    out_d = by_id["Outlier"]
    core_d = by_id["Core1"]
    assert out_d["is_influential"] is True
    assert out_d["rstudent"] > 8.0
    assert out_d["cooks_d"] > 10.0 * core_d["cooks_d"]
    assert abs(out_d["dffits"]) > 10.0 * abs(core_d["dffits"])
    assert out_d["cov_r"] < 0.25  # Omitting outlier collapses tau^2 and sharply shrinks Var(mu)


def test_cumulative_meta_and_ois_d2_ris_theorems() -> None:
    """Verify chronological cumulative meta-analysis and Wetterslev (2009) OIS/D^2/RIS theorems."""
    cum = compute_cumulative_meta(BCG_DAT, measure="log_rr", estimator="reml", ci_method="mkh")
    _assert_finite_json(cum)
    assert cum["available"] is True
    assert cum["order_basis"] == "year"
    assert cum["k"] == 13

    years = [step["year"] for step in cum["steps"]]
    assert years == sorted(years)
    assert cum["steps"][0]["tau2"] is None
    assert cum["steps"][0]["added_study_id"] == "Aronson 1948"

    # Final cumulative step equals full RE meta-analysis exactly
    full = run_meta_analysis(BCG_DAT, measure="log_rr", estimator="reml", ci_method="mkh")
    last_step = cum["steps"][-1]
    assert last_step["estimate"] == pytest.approx(full["random_effects"]["estimate"], abs=1e-10)
    assert last_step["tau2"] == pytest.approx(full["heterogeneity"]["tau2"], abs=1e-10)

    # Wetterslev et al. (2009) exact theorems on BCG OIS / RIS
    ois_bcg = full["ois_ris"]
    _assert_finite_json(ois_bcg)
    assert ois_bcg["available"] is True
    # Theorem 1: D^2 = 1 - V_FE / V_RE >= I^2_re for unequal study variances
    v_fe = full["fixed_effect"]["se"] ** 2
    v_re = full["random_effects"]["wald"]["se"] ** 2
    expected_d2 = 1.0 - v_fe / v_re
    assert ois_bcg["d2"] == pytest.approx(expected_d2, abs=1e-12)
    assert ois_bcg["d2_percent"] >= full["heterogeneity"]["i2_re_percent"]
    assert ois_bcg["ris_exact"] == pytest.approx(
        ois_bcg["ois_exact"] / (1.0 - expected_d2), rel=1e-12
    )
    assert ois_bcg["n_accrued"] == sum(
        s["a"] + s["b"] + s["c"] + s["d"] for s in BCG_DAT
    )

    # Exact closed-form SMD OIS formula & zero-heterogeneity D^2 == 0 => RIS == OIS
    z_a = float(sp_stats.norm.ppf(0.975))
    z_b = float(sp_stats.norm.ppf(0.80))
    ois_smd = compute_ois_ris(
        measure="smd",
        estimate=0.50,
        vi=[0.05, 0.05, 0.05, 0.05],
        tau2=0.0,
        n_accrued=100,
        alpha=0.05,
        power=0.80,
    )
    expected_ois_smd = 4.0 * ((z_a + z_b) ** 2) / (0.50**2)
    assert ois_smd["d2"] == 0.0
    assert ois_smd["ois_exact"] == pytest.approx(expected_ois_smd, rel=1e-12)
    assert ois_smd["ris_exact"] == pytest.approx(expected_ois_smd, rel=1e-12)
    assert ois_smd["ois_met"] is False
    assert ois_smd["ris_met"] is False


# ---------------------------------------------------------------------------
# 9. CLI `ri stats meta` End-to-End Tests for All New Wave 2A Flags
# ---------------------------------------------------------------------------


def test_cli_stats_meta_v2_flags_subgroup_metareg_mh_che_and_bubble_plot(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify all new CLI flags on `ri stats meta` end-to-end with strict JSON envelopes."""
    bcg_file = tmp_path / "bcg.json"
    write_json(bcg_file, {"measure": "log_rr", "studies": BCG_DAT})

    forest_out = tmp_path / "cli_strat_forest"
    bubble_out = tmp_path / "cli_bubble"

    code, env = _run_cli_json(
        capsys,
        [
            "stats",
            "meta",
            "--input",
            str(bcg_file),
            "--subgroup-col",
            "alloc",
            "--moderators",
            "ablat",
            "--binary-method",
            "mh",
            "--forest-out",
            str(forest_out),
            "--bubble-out",
            str(bubble_out),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK), env
    assert env["ok"] is True
    assert env["schema_version"] == SCHEMA_VERSION == "2.0.0"
    data = env["data"]
    assert data["binary_method"] == "mh"
    assert data["fixed_effect"]["estimate"] == pytest.approx(-0.453710, abs=5e-5)
    assert data["subgroup_analysis"]["available"] is True
    assert data["meta_regression"]["available"] is True
    assert data["meta_regression"]["residual_heterogeneity"]["tau2"] == pytest.approx(
        0.07635, abs=5e-5
    )
    assert data["cumulative"]["available"] is True
    assert data["ois_ris"]["available"] is True
    assert len(data["influence"]["diagnostics"]) == 13
    assert Path(data["forest_plot"]["paths"]["png"]).is_file()
    assert data["forest_plot"]["stratified"] is True
    assert Path(data["bubble_plot"]["paths"]["png"]).is_file()
    assert Path(data["bubble_plot"]["paths"]["svg"]).is_file()
    assert Path(data["bubble_plot"]["paths"]["csv"]).is_file()

    # CHE-RVE via CLI with --cluster-col & --rho
    che_file = tmp_path / "clustered.json"
    write_json(
        che_file,
        {
            "studies": [
                {"study_id": "S1a", "grp": "G1", "yi": 0.30, "vi": 0.04},
                {"study_id": "S1b", "grp": "G1", "yi": 0.38, "vi": 0.05},
                {"study_id": "S2a", "grp": "G2", "yi": 0.55, "vi": 0.04},
                {"study_id": "S2b", "grp": "G2", "yi": 0.62, "vi": 0.05},
                {"study_id": "S3a", "grp": "G3", "yi": 0.42, "vi": 0.04},
                {"study_id": "S4a", "grp": "G4", "yi": 0.70, "vi": 0.04},
                {"study_id": "S5a", "grp": "G5", "yi": 0.48, "vi": 0.04},
            ]
        },
    )
    code_che, env_che = _run_cli_json(
        capsys,
        [
            "stats",
            "meta",
            "--input",
            str(che_file),
            "--cluster-col",
            "grp",
            "--rho",
            "0.7",
            "--json",
        ],
    )
    assert code_che == int(ExitCode.OK), env_che
    assert env_che["data"]["che_rve"]["rho"] == pytest.approx(0.7)
    assert env_che["data"]["che_rve"]["num_clusters"] == 5

    # --exclude-double-zero + --binary-method peto via CLI
    rare_file = tmp_path / "rare.json"
    write_json(
        rare_file,
        {
            "measure": "log_or",
            "studies": [
                {"study_id": "R1", "a": 0, "b": 90, "c": 5, "d": 85},
                {"study_id": "R2", "a": 2, "b": 98, "c": 7, "d": 93},
                {"study_id": "R3", "a": 0, "b": 50, "c": 0, "d": 50},
            ],
        },
    )
    code_dz, env_dz = _run_cli_json(
        capsys,
        [
            "stats",
            "meta",
            "--input",
            str(rare_file),
            "--binary-method",
            "peto",
            "--exclude-double-zero",
            "--json",
        ],
    )
    assert code_dz == int(ExitCode.OK), env_dz
    assert env_dz["data"]["k"] == 2
    assert env_dz["data"]["binary_pooling"]["excluded_double_zero_studies"] == ["R3"]

    # Fail-closed validation errors: --bubble-out without --moderators, invalid --rho
    code_bad1, env_bad1 = _run_cli_json(
        capsys,
        [
            "stats",
            "meta",
            "--input",
            str(bcg_file),
            "--bubble-out",
            str(tmp_path / "bad_b"),
            "--json",
        ],
    )
    assert code_bad1 == int(ExitCode.USAGE_ERROR)
    assert env_bad1["ok"] is False

    code_bad2, env_bad2 = _run_cli_json(
        capsys,
        [
            "stats",
            "meta",
            "--input",
            str(che_file),
            "--cluster-col",
            "grp",
            "--rho",
            "1.0",
            "--json",
        ],
    )
    assert code_bad2 == int(ExitCode.USAGE_ERROR)
    assert env_bad2["ok"] is False
