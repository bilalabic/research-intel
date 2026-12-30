"""Wave 3 tests for clean-room MIT meta-analysis engine, plots, and cmd_stats P1 polish.

Covers backlog items:
- R23-057: Deterministic meta-analysis (`export/meta_analysis.py`), Okabe-Ito Forest &
           Contour-Enhanced Funnel plots (`export/meta_plots.py`), and `ri stats meta` CLI.
- R23-054: Clean modular placement with zero new dependencies & SCHEMA_VERSION == "2.0.0".
- R23-032: Strict Python boolean rejection in `cli/cmd_stats.py` numeric JSON payloads.
- R23-033: `KAPPA_PREVALENCE_PARADOX_WARNING` gated on actual kappa deflation in `cmd_stats.py`.
"""

from __future__ import annotations

import csv
import io
import json
import math
import sys
from pathlib import Path
from typing import Any

import pytest
from scipy import stats as sp_stats

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import read_json, write_json
from research_intel.core.provenance import load_events
from research_intel.core.security import PathEscapeError
from research_intel.core.workspace import Workspace
from research_intel.export.meta_analysis import (
    begg_mazumdar_test,
    convert_study_effect,
    egger_test,
    estimate_tau2,
    leave_one_out_and_baujat,
    q_profile_ci,
    run_meta_analysis,
    trim_and_fill,
)
from research_intel.export.meta_plots import render_forest_plot, render_funnel_plot
from research_intel.export.stats_agreement import KAPPA_PREVALENCE_PARADOX_WARNING
from research_intel.export.stats_extended import hedges_j
from research_intel.schemas.common import SCHEMA_VERSION, CliEnvelope, ExitCode

# Classic Colditz et al. (1994) BCG Vaccine dataset (13 trials; canonical metafor benchmark)
BCG_STUDIES: list[dict[str, Any]] = [
    {"study_id": "Aronson 1948", "a": 4, "b": 119, "c": 11, "d": 128},
    {"study_id": "Ferguson 1949", "a": 6, "b": 300, "c": 29, "d": 274},
    {"study_id": "Rosenthal 1960", "a": 3, "b": 228, "c": 11, "d": 209},
    {"study_id": "Hart 1977", "a": 62, "b": 13536, "c": 248, "d": 12619},
    {"study_id": "Frimodt-Moller 1973", "a": 33, "b": 5036, "c": 47, "d": 5761},
    {"study_id": "Stein 1953", "a": 180, "b": 1361, "c": 372, "d": 1079},
    {"study_id": "Vandiviere 1973", "a": 8, "b": 2537, "c": 10, "d": 619},
    {"study_id": "TPT Madras 1980", "a": 505, "b": 87886, "c": 499, "d": 87892},
    {"study_id": "Coetzee 1968", "a": 29, "b": 7470, "c": 45, "d": 7232},
    {"study_id": "Rosenthal 1961", "a": 17, "b": 1699, "c": 65, "d": 1600},
    {"study_id": "Comstock 1974", "a": 186, "b": 50448, "c": 141, "d": 27197},
    {"study_id": "Comstock 1976", "a": 5, "b": 2493, "c": 3, "d": 2338},
    {"study_id": "Comstock 1974b", "a": 27, "b": 16886, "c": 29, "d": 17825},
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


def _q_eval(yi: list[float], vi: list[float], tau2: float) -> float:
    w = [1.0 / (v + tau2) for v in vi]
    mu = sum(wi * y for wi, y in zip(w, yi, strict=True)) / sum(w)
    return sum(wi * ((y - mu) ** 2) for wi, y in zip(w, yi, strict=True))


# ---------------------------------------------------------------------------
# 1. Effect-size converters (SMD, MD, log_or, log_rr, rd, fisher_z, generic)
# ---------------------------------------------------------------------------


def test_effect_size_converters_exact_formulas_and_continuity_correction() -> None:
    # SMD with exact Gamma Hedges J(df=2) = 1 / sqrt(pi) (not the 1.3%-error approx 4/7)
    smd_small = convert_study_effect(
        {"study_id": "S_small", "m1": 12.0, "sd1": 2.0, "n1": 2, "m2": 10.0, "sd2": 2.0, "n2": 2},
        measure="smd",
    )
    expected_j2 = 1.0 / math.sqrt(math.pi)
    assert smd_small["hedges_j"] == pytest.approx(expected_j2, rel=1e-12)
    assert smd_small["cohens_d"] == pytest.approx(1.0, rel=1e-12)
    expected_g = expected_j2 * 1.0
    expected_vg = (4.0 / 4.0) + (expected_g**2) / 8.0
    assert smd_small["yi"] == pytest.approx(expected_g, rel=1e-12)
    assert smd_small["vi"] == pytest.approx(expected_vg, rel=1e-12)
    assert smd_small["n"] == 4

    # Larger SMD exact check
    smd_med = convert_study_effect(
        {"study_id": "S_med", "m1": 85.0, "sd1": 10.0, "n1": 30, "m2": 78.0, "sd2": 12.0, "n2": 28},
        measure="smd",
    )
    sp = math.sqrt((29 * 100.0 + 27 * 144.0) / 56.0)
    g_med = hedges_j(56.0) * ((85.0 - 78.0) / sp)
    vg_med = (58.0 / (30.0 * 28.0)) + (g_med**2) / (2.0 * 58.0)
    assert smd_med["yi"] == pytest.approx(g_med, rel=1e-12)
    assert smd_med["vi"] == pytest.approx(vg_med, rel=1e-12)

    # Mean difference (MD)
    md = convert_study_effect(
        {"study_id": "MD1", "m1": 20.5, "sd1": 4.0, "n1": 25, "m2": 17.5, "sd2": 3.0, "n2": 36},
        measure="md",
    )
    assert md["yi"] == pytest.approx(3.0, rel=1e-12)
    assert md["vi"] == pytest.approx(16.0 / 25.0 + 9.0 / 36.0, rel=1e-12)

    # Binary log_or without zero cells (no continuity correction)
    lor_clean = convert_study_effect(
        {"study_id": "OR1", "a": 12, "b": 38, "c": 6, "d": 44}, measure="log_or"
    )
    assert lor_clean["continuity_corrected"] is False
    assert lor_clean["yi"] == pytest.approx(math.log((12 * 44) / (38 * 6)), rel=1e-12)
    assert lor_clean["vi"] == pytest.approx(1 / 12 + 1 / 38 + 1 / 6 + 1 / 44, rel=1e-12)

    # Binary log_or with zero cell -> Haldane-Anscombe +0.5 correction on all 4 cells
    lor_zero = convert_study_effect(
        {"study_id": "OR0", "events1": 0, "total1": 20, "events2": 5, "total2": 20},
        measure="log_or",
    )
    assert lor_zero["continuity_corrected"] is True
    assert lor_zero["yi"] == pytest.approx(math.log((0.5 * 15.5) / (20.5 * 5.5)), rel=1e-12)
    assert lor_zero["vi"] == pytest.approx(1 / 0.5 + 1 / 20.5 + 1 / 5.5 + 1 / 15.5, rel=1e-12)

    # Double-zero study stays strictly finite
    lor_dbl = convert_study_effect(
        {"study_id": "OR00", "a": 0, "b": 25, "c": 0, "d": 25}, measure="log_or"
    )
    assert lor_dbl["continuity_corrected"] is True
    assert lor_dbl["yi"] == pytest.approx(0.0, abs=1e-12)
    assert lor_dbl["vi"] > 0.0 and math.isfinite(lor_dbl["vi"])

    # Binary log_rr & rd
    lrr = convert_study_effect(
        {"study_id": "RR1", "a": 10, "b": 40, "c": 20, "d": 30}, measure="log_rr"
    )
    assert lrr["yi"] == pytest.approx(math.log((10 / 50) / (20 / 50)), rel=1e-12)
    assert lrr["vi"] == pytest.approx(40 / (10 * 50) + 30 / (20 * 50), rel=1e-12)

    rd = convert_study_effect(
        {"study_id": "RD1", "a": 10, "b": 40, "c": 20, "d": 30}, measure="rd"
    )
    assert rd["yi"] == pytest.approx(0.2 - 0.4, rel=1e-12)
    assert rd["vi"] == pytest.approx(0.2 * 0.8 / 50 + 0.4 * 0.6 / 50, rel=1e-12)
    assert rd["continuity_corrected"] is False

    # Zero-variance RD falls back to continuity correction so vi > 0
    rd_zero = convert_study_effect(
        {"study_id": "RD0", "a": 0, "b": 20, "c": 0, "d": 20}, measure="rd"
    )
    assert rd_zero["continuity_corrected"] is True
    assert rd_zero["yi"] == pytest.approx(0.0, abs=1e-12)
    assert rd_zero["vi"] > 0.0

    # Fisher's z correlation
    fz = convert_study_effect({"study_id": "R1", "r": 0.40, "n": 53}, measure="fisher_z")
    assert fz["yi"] == pytest.approx(math.atanh(0.40), rel=1e-12)
    assert fz["vi"] == pytest.approx(1.0 / 50.0, rel=1e-12)

    # Precomputed (yi, sei) and invalid input rejections
    gen = convert_study_effect({"study_id": "G1", "yi": 0.5, "sei": 0.2})
    assert gen["vi"] == pytest.approx(0.04, rel=1e-12)

    for bad_study, bad_measure in (
        ({"yi": True, "vi": 0.1}, "generic"),
        ({"yi": 0.5, "vi": 0.0}, "generic"),
        ({"yi": 0.5, "vi": -0.2}, "generic"),
        ({"yi": float("nan"), "vi": 0.1}, "generic"),
        ({"yi": 0.5, "vi": 0.1, "sei": 0.9}, "generic"),
        ({"r": 1.0, "n": 20}, "fisher_z"),
        ({"r": 0.3, "n": 3}, "fisher_z"),
        ({"events1": 25, "total1": 20, "events2": 5, "total2": 20}, "log_or"),
    ):
        with pytest.raises(ValueError):
            convert_study_effect(bad_study, measure=bad_measure)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Classic Colditz et al. (1994) BCG benchmark vs exact Viechtbauer/metafor
# ---------------------------------------------------------------------------


def test_bcg_vaccine_benchmark_against_metafor_and_defining_equations() -> None:
    res = run_meta_analysis(BCG_STUDIES, measure="log_rr", estimator="reml", ci_method="mkh")
    _assert_finite_json(res)

    assert SCHEMA_VERSION == "2.0.0"
    assert res["k"] == 13
    assert res["measure"] == "log_rr"
    assert res["back_transform"] == "exp"
    assert res["back_transform_label"] == "RR"

    het = res["heterogeneity"]
    assert het["df"] == 12
    assert het["q"] == pytest.approx(152.2330, abs=1e-3)
    assert het["p_q"] < 1e-25

    # Exact metafor benchmark values for all 4 tau^2 estimators on Colditz et al. (1994)
    t2_all = het["tau2_estimators"]
    assert t2_all["dl"] == pytest.approx(0.3088, abs=1e-3)
    assert t2_all["pm"] == pytest.approx(0.3181, abs=1e-3)
    assert t2_all["reml"] == pytest.approx(0.3132, abs=1e-3)
    assert t2_all["sj"] == pytest.approx(0.3455, abs=1e-3)

    # Verify Paule-Mandel defining equation Q(tau2_PM) == k - 1 to machine precision
    yi = [st["yi"] for st in res["studies"]]
    vi = [st["vi"] for st in res["studies"]]
    assert _q_eval(yi, vi, t2_all["pm"]) == pytest.approx(12.0, abs=1e-9)

    # Verify REML first-order stationarity d(-2*ell)/dtau2 == 0
    t_reml = t2_all["reml"]
    w_r = [1.0 / (v + t_reml) for v in vi]
    sum_wr = sum(w_r)
    mu_r = sum(wi * y for wi, y in zip(w_r, yi, strict=True)) / sum_wr
    tr_p = sum_wr - sum(wi * wi for wi in w_r) / sum_wr
    yp2y = sum((wi * wi) * ((y - mu_r) ** 2) for wi, y in zip(w_r, yi, strict=True))
    assert tr_p - yp2y == pytest.approx(0.0, abs=1e-8)

    # Verify Q-profile 95% CI defining equations and metafor benchmark bounds
    t2_lo, t2_hi = het["tau2_ci"]
    assert t2_lo == pytest.approx(0.1197, abs=1e-3)
    assert t2_hi == pytest.approx(1.1115, abs=1e-3)
    assert _q_eval(yi, vi, t2_lo) == pytest.approx(float(sp_stats.chi2.ppf(0.975, 12)), abs=1e-8)
    assert _q_eval(yi, vi, t2_hi) == pytest.approx(float(sp_stats.chi2.ppf(0.025, 12)), abs=1e-8)

    assert het["i2_re_percent"] == pytest.approx(92.22, abs=0.05)
    assert het["i2_percent_ci"][0] == pytest.approx(81.92, abs=0.1)
    assert het["i2_percent_ci"][1] == pytest.approx(97.68, abs=0.1)

    # Fixed-effect IVW & Random-effects REML (both mKH and Wald)
    fe = res["fixed_effect"]
    assert fe["estimate"] == pytest.approx(-0.4303, abs=1e-3)
    assert fe["se"] == pytest.approx(0.0405, abs=1e-3)
    assert fe["back_transformed"]["estimate"] == pytest.approx(math.exp(fe["estimate"]), rel=1e-12)

    re = res["random_effects"]
    assert re["estimate"] == pytest.approx(-0.7145, abs=1e-3)
    assert re["wald"]["se"] == pytest.approx(0.1798, abs=1e-3)
    assert re["mkh"]["se"] == pytest.approx(0.1808, abs=1e-3)
    assert re["mkh"]["ci_low"] == pytest.approx(-1.1084, abs=1e-3)
    assert re["mkh"]["ci_high"] == pytest.approx(-0.3206, abs=1e-3)
    assert re["ci_low"] == re["mkh"]["ci_low"]

    # IntHout (2016) 95% Prediction Interval
    pi = res["prediction_interval"]
    assert pi["available"] is True
    assert pi["df"] == 11
    assert pi["low"] == pytest.approx(-2.0091, abs=1e-3)
    assert pi["high"] == pytest.approx(0.5800, abs=1e-3)
    assert pi["low"] < re["ci_low"] < re["estimate"] < re["ci_high"] < pi["high"]

    # Weights sum to 100%
    assert sum(st["weight_fe_pct"] for st in res["studies"]) == pytest.approx(100.0, abs=1e-9)
    assert sum(st["weight_re_pct"] for st in res["studies"]) == pytest.approx(100.0, abs=1e-9)

    # Begg-Mazumdar matches metafor::ranktest
    assert res["publication_bias"]["begg_mazumdar"]["tau"] == pytest.approx(0.0256, abs=1e-3)


# ---------------------------------------------------------------------------
# 3. Analytical identities: equal-variance theorem, homogeneous tau2=0, k=2, scale invariance
# ---------------------------------------------------------------------------


def test_equal_variance_identity_homogeneous_mkh_truncation_and_scale_invariance() -> None:
    # Equal-variance theorem: when all vi == v0, DL == PM == REML == max(0, s_y^2 - v0)
    y_eq = [0.2, 0.9, 1.4, -0.3, 0.7]
    v0 = 0.08
    v_eq = [v0] * len(y_eq)
    mean_y = sum(y_eq) / len(y_eq)
    sy2 = sum((y - mean_y) ** 2 for y in y_eq) / (len(y_eq) - 1)
    expected_t2 = max(0.0, sy2 - v0)
    for est in ("dl", "pm", "reml"):
        assert estimate_tau2(y_eq, v_eq, estimator=est) == pytest.approx(expected_t2, rel=1e-8)

    # Homogeneous studies (Q < k-1, tau^2 == 0) + mKH truncation q* = max(1, q)
    hom_studies = [
        {"study_id": "H1", "yi": 0.49, "vi": 0.10},
        {"study_id": "H2", "yi": 0.51, "vi": 0.12},
        {"study_id": "H3", "yi": 0.50, "vi": 0.09},
        {"study_id": "H4", "yi": 0.50, "vi": 0.11},
    ]
    res_hom = run_meta_analysis(hom_studies, estimator="reml", ci_method="mkh")
    _assert_finite_json(res_hom)
    assert res_hom["heterogeneity"]["tau2"] == 0.0
    assert res_hom["heterogeneity"]["tau2_estimators"]["dl"] == 0.0
    assert res_hom["heterogeneity"]["tau2_estimators"]["pm"] == 0.0
    assert res_hom["heterogeneity"]["i2"] == 0.0
    assert res_hom["random_effects"]["mkh"]["truncated"] is True
    assert res_hom["random_effects"]["mkh"]["q_hksj"] < 1.0
    assert res_hom["random_effects"]["mkh"]["q_star"] == 1.0
    # Röver-Knapp-Friede truncation ensures SE_mKH >= SE_Wald (never anti-conservatively narrow)
    assert res_hom["random_effects"]["mkh"]["se"] == pytest.approx(
        res_hom["random_effects"]["wald"]["se"], rel=1e-12
    )

    # Identical y_i across all studies -> zero across all 4 estimators (including SJ)
    ident = [{"study_id": f"I{i}", "yi": 0.25, "vi": 0.05 * (i + 1)} for i in range(4)]
    res_id = run_meta_analysis(ident, estimator="sj")
    _assert_finite_json(res_id)
    assert all(v == 0.0 for v in res_id["heterogeneity"]["tau2_estimators"].values())
    assert res_id["heterogeneity"]["tau2_ci"] == [0.0, 0.0]

    # Scale invariance across 9 orders of magnitude
    base_y = [0.2, 0.7, 1.1, 0.4, 1.5]
    base_v = [0.04, 0.09, 0.16, 0.05, 0.20]
    base = run_meta_analysis(
        [
            {"study_id": f"S{i}", "yi": y, "vi": v}
            for i, (y, v) in enumerate(zip(base_y, base_v, strict=True))
        ]
    )
    for scale_c in (1e-5, 1e4):
        scaled = run_meta_analysis(
            [
                {"study_id": f"S{i}", "yi": y * scale_c, "vi": v * (scale_c**2)}
                for i, (y, v) in enumerate(zip(base_y, base_v, strict=True))
            ]
        )
        _assert_finite_json(scaled)
        assert scaled["random_effects"]["estimate"] == pytest.approx(
            base["random_effects"]["estimate"] * scale_c, rel=1e-7
        )
        for est_name in ("dl", "pm", "reml", "sj"):
            assert scaled["heterogeneity"]["tau2_estimators"][est_name] == pytest.approx(
                base["heterogeneity"]["tau2_estimators"][est_name] * (scale_c**2), rel=1e-6
            )
        assert scaled["heterogeneity"]["i2"] == pytest.approx(
            base["heterogeneity"]["i2"], abs=1e-9
        )
        assert scaled["heterogeneity"]["tau2_ci"][0] == pytest.approx(
            base["heterogeneity"]["tau2_ci"][0] * (scale_c**2), rel=1e-6
        )
        assert scaled["heterogeneity"]["tau2_ci"][1] == pytest.approx(
            base["heterogeneity"]["tau2_ci"][1] * (scale_c**2), rel=1e-6
        )

    # Edge case k == 2
    k2 = run_meta_analysis(
        [{"study_id": "A", "yi": 0.2, "vi": 0.04}, {"study_id": "B", "yi": 0.9, "vi": 0.09}],
        estimator="dl",
        ci_method="mkh",
    )
    _assert_finite_json(k2)
    assert k2["k"] == 2
    assert k2["prediction_interval"]["available"] is False
    assert k2["publication_bias"]["egger"]["available"] is False
    assert k2["publication_bias"]["begg_mazumdar"]["available"] is False
    assert k2["publication_bias"]["trim_and_fill"]["available"] is False
    assert len(k2["influence"]["leave_one_out"]) == 2
    assert all(row["tau2"] is None for row in k2["influence"]["leave_one_out"])
    assert any(w["code"] == "MKH_SMALL_K_WARNING" for w in k2["warnings"])


# ---------------------------------------------------------------------------
# 4. Publication bias (Egger, Begg, Trim-and-Fill) & LOO / Baujat influence
# ---------------------------------------------------------------------------


def test_publication_bias_egger_begg_trim_and_fill_and_baujat_influence() -> None:
    # Strongly right-skewed funnel (small imprecise studies report huge positive effects)
    asym_studies: list[dict[str, Any]] = [
        {"study_id": "Large1", "yi": 0.05, "sei": 0.05},
        {"study_id": "Large2", "yi": 0.08, "sei": 0.06},
        {"study_id": "Large3", "yi": 0.12, "sei": 0.08},
        {"study_id": "Med1", "yi": 0.22, "sei": 0.12},
        {"study_id": "Med2", "yi": 0.30, "sei": 0.15},
        {"study_id": "Med3", "yi": 0.42, "sei": 0.20},
        {"study_id": "Small1", "yi": 0.75, "sei": 0.30},
        {"study_id": "Small2", "yi": 0.95, "sei": 0.38},
        {"study_id": "Small3", "yi": 1.25, "sei": 0.45},
        {"study_id": "Small4", "yi": 1.50, "sei": 0.55},
    ]
    res_asym = run_meta_analysis(asym_studies, estimator="reml", ci_method="wald")
    _assert_finite_json(res_asym)

    eg = res_asym["publication_bias"]["egger"]
    assert eg["available"] is True
    assert eg["intercept"] > 1.5
    assert eg["p"] < 0.01

    bg = res_asym["publication_bias"]["begg_mazumdar"]
    assert bg["available"] is True
    assert bg["tau"] > 0.7
    assert bg["p"] < 0.01

    tf = res_asym["publication_bias"]["trim_and_fill"]
    assert tf["available"] is True
    assert tf["side"] == "left"
    assert tf["k0_imputed"] >= 2
    assert len(tf["imputed_studies"]) == tf["k0_imputed"]
    assert tf["adjusted_estimate"] < res_asym["random_effects"]["estimate"]

    # Perfectly symmetric funnel -> Egger p > 0.9, Trim-and-Fill k0 == 0
    sym_studies: list[dict[str, Any]] = [
        {"study_id": "S1", "yi": 0.50, "sei": 0.08},
        {"study_id": "S2", "yi": 0.35, "sei": 0.15},
        {"study_id": "S3", "yi": 0.65, "sei": 0.15},
        {"study_id": "S4", "yi": 0.20, "sei": 0.25},
        {"study_id": "S5", "yi": 0.80, "sei": 0.25},
        {"study_id": "S6", "yi": 0.10, "sei": 0.35},
        {"study_id": "S7", "yi": 0.90, "sei": 0.35},
    ]
    res_sym = run_meta_analysis(sym_studies, estimator="dl")
    _assert_finite_json(res_sym)
    assert abs(res_sym["publication_bias"]["egger"]["intercept"]) < 1e-10
    assert res_sym["publication_bias"]["egger"]["p"] > 0.99
    assert res_sym["publication_bias"]["trim_and_fill"]["k0_imputed"] == 0
    assert any(w["code"] == "EGGER_LOW_POWER_WARNING" for w in res_sym["warnings"])

    # log_or measure triggers Egger binary-correlation warning
    eg_or = egger_test([0.1, 0.3, 0.6, 0.9], [0.05, 0.10, 0.20, 0.40], measure="log_or")
    assert any(w["code"] == "EGGER_LOG_OR_CORRELATION_WARNING" for w in eg_or["warnings"])

    # Identical SEs -> Egger & Begg gracefully unavailable (zero NaN)
    eg_const = egger_test([0.1, 0.2, 0.3, 0.4], [0.1, 0.1, 0.1, 0.1])
    bg_const = begg_mazumdar_test([0.1, 0.2, 0.3, 0.4], [0.1, 0.1, 0.1, 0.1])
    assert eg_const["available"] is False
    assert bg_const["available"] is False
    _assert_finite_json({"eg": eg_const, "bg": bg_const})

    # Mirror check: left-skewed funnel imputes on the "right"
    tf_right = trim_and_fill(
        [-float(s["yi"]) for s in asym_studies],
        [float(s["sei"]) ** 2 for s in asym_studies],
        side="auto",
    )
    assert tf_right["side"] == "right"
    assert tf_right["k0_imputed"] >= 2
    assert tf_right["adjusted_estimate"] > -res_asym["random_effects"]["estimate"]

    # Leave-One-Out & Baujat: single outlier dominates heterogeneity and influence
    outlier_studies: list[dict[str, Any]] = [
        {"study_id": "Core1", "yi": 0.20, "vi": 0.04},
        {"study_id": "Core2", "yi": 0.22, "vi": 0.05},
        {"study_id": "Core3", "yi": 0.19, "vi": 0.04},
        {"study_id": "Core4", "yi": 0.21, "vi": 0.05},
        {"study_id": "Outlier", "yi": 2.40, "vi": 0.04},
    ]
    inf = leave_one_out_and_baujat(
        [float(s["yi"]) for s in outlier_studies],
        [float(s["vi"]) for s in outlier_studies],
        study_ids=[str(s["study_id"]) for s in outlier_studies],
        estimator="reml",
    )
    _assert_finite_json(inf)
    baujat = {b["study_id"]: b for b in inf["baujat"]}
    assert sum(b["heterogeneity_share"] for b in inf["baujat"]) == pytest.approx(1.0, abs=1e-9)
    assert (
        baujat["Outlier"]["heterogeneity_contribution"]
        > 10.0 * baujat["Core1"]["heterogeneity_contribution"]
    )
    assert baujat["Outlier"]["influence_on_result"] > 10.0 * baujat["Core1"]["influence_on_result"]

    loo_by_id = {row["omitted_study_id"]: row for row in inf["leave_one_out"]}
    assert loo_by_id["Outlier"]["tau2"] == pytest.approx(0.0, abs=1e-6)
    assert loo_by_id["Outlier"]["estimate"] == pytest.approx(0.204, abs=0.01)


# ---------------------------------------------------------------------------
# 5. Okabe-Ito Forest & Contour-Enhanced Funnel Plots (4-file bundles + safety)
# ---------------------------------------------------------------------------


def test_forest_and_funnel_plots_bundles_tr_locale_watermark_and_csv_safety(
    tmp_path: Path,
) -> None:
    res = run_meta_analysis(BCG_STUDIES, measure="log_rr", estimator="reml", ci_method="mkh")
    # Inject a formula-injection study_id to verify CWE-1236 neutralization in plot CSVs
    res_csv_test = run_meta_analysis(
        [
            {"study_id": "=CMD|' /C calc'!A0", "yi": 0.2, "sei": 0.1},
            {"study_id": "+SUM(A1:A2)", "yi": 0.5, "sei": 0.2},
            {"study_id": "SafeStudy", "yi": 0.9, "sei": 0.35},
            {"study_id": "SmallStudy", "yi": 1.3, "sei": 0.45},
        ],
        estimator="pm",
    )

    forest_meta = render_forest_plot(
        res, tmp_path / "bcg_forest.png", locale="tr", synthetic=False
    )
    funnel_meta = render_funnel_plot(
        res_csv_test, tmp_path / "bias_funnel", locale="en", synthetic=True
    )

    for meta in (forest_meta, funnel_meta):
        _assert_finite_json(meta)
        paths = meta["paths"]
        png_p = Path(paths["png"])
        svg_p = Path(paths["svg"])
        csv_p = Path(paths["csv"])
        json_p = Path(paths["json"])
        for p in (png_p, svg_p, csv_p, json_p):
            assert p.is_file() and p.stat().st_size > 0
        assert png_p.read_bytes().startswith(b"\x89PNG")
        assert "<svg" in svg_p.read_text(encoding="utf-8")
        json_meta = read_json(json_p)
        assert len(json_meta["files"]) == 4

    assert forest_meta["synthetic_data"] is False
    assert forest_meta["watermark_applied"] is False
    assert funnel_meta["synthetic_data"] is True
    assert funnel_meta["watermark_applied"] is True

    # Verify CWE-1236 neutralization in funnel plot CSV
    with Path(funnel_meta["paths"]["csv"]).open(encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    for row in rows[1:]:
        assert not row[1].startswith(("=", "+", "-", "@")), f"Unescaped formula cell: {row[1]!r}"

    # Verify k=2 plot rendering works cleanly without PI or imputed studies
    k2_res = run_meta_analysis(
        [{"study_id": "A", "yi": 0.3, "vi": 0.05}, {"study_id": "B", "yi": 0.7, "vi": 0.08}]
    )
    k2_forest = render_forest_plot(k2_res, tmp_path / "k2_dir", locale="en")
    assert Path(k2_forest["paths"]["png"]).is_file()

    # Invalid empty or traversal stem fails closed
    with pytest.raises(PathEscapeError):
        render_forest_plot(res, "   ")
    with pytest.raises(PathEscapeError):
        render_funnel_plot(res, tmp_path / "..")


# ---------------------------------------------------------------------------
# 6. CLI `ri stats meta` + R23-032 bool rejection + R23-033 kappa paradox gate
# ---------------------------------------------------------------------------


def test_cli_stats_meta_file_stdin_plots_and_provenance(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-meta", locale="tr", title="Meta Analiz Testi")
    in_file = tmp_path / "bcg_meta.json"
    out_file = tmp_path / "bcg_meta_out.json"
    forest_stem = tmp_path / "plots" / "bcg_forest"
    funnel_stem = tmp_path / "plots" / "bcg_funnel"
    write_json(in_file, {"measure": "log_rr", "studies": BCG_STUDIES})

    code, env = _run_cli_json(
        capsys,
        [
            "stats",
            "meta",
            "--input",
            str(in_file),
            "--estimator",
            "pm",
            "--ci",
            "mkh",
            "--forest-out",
            str(forest_stem),
            "--funnel-out",
            str(funnel_stem),
            "--out",
            str(out_file),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK), env
    assert env["ok"] is True
    assert env["schema_version"] == "2.0.0"
    assert env["command"] == "ri stats meta"
    assert env["provenance_event_id"] is not None
    assert env["data"]["estimator"] == "pm"
    assert env["data"]["ci_method"] == "mkh"
    assert env["data"]["heterogeneity"]["tau2"] == pytest.approx(0.3181, abs=1e-3)
    assert out_file.is_file()
    assert Path(env["data"]["forest_plot"]["paths"]["png"]).is_file()
    assert Path(env["data"]["forest_plot"]["paths"]["svg"]).is_file()
    assert Path(env["data"]["funnel_plot"]["paths"]["png"]).is_file()
    assert Path(env["data"]["funnel_plot"]["paths"]["csv"]).is_file()

    events = load_events(ws)
    assert len(events) == 1
    assert events[0].tool_name == "ri stats meta"

    # --stdin round-trip with SMD raw arms + synthetic_demo flag + wald CI + dl estimator
    smd_payload = {
        "measure": "smd",
        "data_origin": "synthetic_demo",
        "studies": [
            {"study_id": "T1", "m1": 15.0, "sd1": 3.0, "n1": 25, "m2": 12.0, "sd2": 3.2, "n2": 25},
            {"study_id": "T2", "m1": 16.0, "sd1": 2.8, "n1": 30, "m2": 13.5, "sd2": 3.1, "n2": 28},
            {"study_id": "T3", "m1": 14.2, "sd1": 3.5, "n1": 20, "m2": 12.8, "sd2": 3.4, "n2": 22},
        ],
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(smd_payload)))
    code2, env2 = _run_cli_json(
        capsys,
        ["stats", "meta", "--stdin", "--estimator", "dl", "--ci", "wald", "--json"],
    )
    assert code2 == int(ExitCode.OK), env2
    assert env2["data"]["estimator"] == "dl"
    assert env2["data"]["ci_method"] == "wald"
    assert env2["data"]["data_origin"] == "synthetic_demo"
    assert any(w["code"] == "SYNTHETIC_DATA_WARNING" for w in env2["warnings"])
    assert env2["data"]["random_effects"]["estimate"] > 0.5


def test_r23_032_cmd_stats_rejects_boolean_numeric_payloads(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bool_cases: list[tuple[str, dict[str, Any]]] = [
        ("wilson", {"successes": True, "n": 10}),
        ("wilson", {"successes": 5, "n": True}),
        ("wilson", {"successes": 5, "n": 10, "confidence": True}),
        ("power", {"effect_size_d": True}),
        ("power", {"effect_size_d": 0.5, "alpha": False}),
        ("power", {"effect_size_d": 0.5, "n1": True}),
        ("power", {"effect_size_d": 0.5, "n1": 20, "n2": True}),
        ("ttest", {"a": [1.0, True, 3.0], "b": [2.0, 3.0, 4.0]}),
        ("ttest", {"a": [1.0, 2.0, 3.0], "b": [2.0, 3.0, 4.0], "confidence": True}),
        ("mannwhitney", {"a": [1.0, False, 3.0], "b": [2.0, 3.0, 4.0]}),
        ("anova", {"groups": [[1.0, True], [2.0, 3.0]]}),
        ("kruskal", {"groups": {"g1": [1.0, 2.0], "g2": [True, 4.0]}}),
        ("kappa", {"labels_a": ["a", "b"], "labels_b": ["a", "b"], "confidence": True}),
        ("alpha", {"matrix": [[1, 2], [True, 4], [5, 6]]}),
        ("holm", {"pvalues": [0.01, True, 0.05]}),
        ("holm", {"pvalues": [0.01, 0.05], "alpha": True}),
        ("mcnemar", {"both_yes": True, "only_a": 1, "only_b": 2, "both_no": 3}),
        ("meta", {"studies": [{"yi": True, "vi": 0.1}, {"yi": 0.2, "vi": 0.1}]}),
        ("meta", {"studies": [{"yi": 0.1, "vi": 0.1}, {"yi": 0.2, "vi": 0.1}], "confidence": True}),
    ]
    for idx, (subcmd, bad_payload) in enumerate(bool_cases):
        in_path = tmp_path / f"bool_{idx}_{subcmd}.json"
        write_json(in_path, bad_payload)
        code, env = _run_cli_json(
            capsys, ["stats", subcmd, "--input", str(in_path), "--json"]
        )
        assert code == int(ExitCode.USAGE_ERROR), f"{subcmd} accepted bool payload {bad_payload}"
        assert env["ok"] is False
        assert env["errors"][0]["code"] == "STATS_COMPUTATION_ERROR"


def test_r23_033_cmd_stats_kappa_paradox_gated_on_actual_deflation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Skewed prevalence with PERFECT agreement [[2, 0], [0, 18]]:
    #    p_o = 1.0, kappa = 1.000, AC1 = 1.000, PI = -0.80 -> MUST NOT emit paradox warning!
    perf_in = tmp_path / "kappa_perfect_skewed.json"
    labels = ["include"] * 2 + ["exclude"] * 18
    write_json(perf_in, {"labels_a": labels, "labels_b": labels})
    code_p, env_p = _run_cli_json(capsys, ["stats", "kappa", "--input", str(perf_in), "--json"])
    assert code_p == int(ExitCode.OK)
    assert env_p["data"]["kappa"] == pytest.approx(1.0)
    assert abs(env_p["data"]["pabak"]["PI"]) == pytest.approx(0.80)
    assert not any(w["code"] == KAPPA_PREVALENCE_PARADOX_WARNING for w in env_p["warnings"])

    # 2. Undefined 0/0 kappa [[20, 0], [0, 0]]: MUST still emit paradox warning
    zero_in = tmp_path / "kappa_zero_var.json"
    all_inc = ["include"] * 20
    write_json(zero_in, {"labels_a": all_inc, "labels_b": all_inc})
    code_z, env_z = _run_cli_json(capsys, ["stats", "kappa", "--input", str(zero_in), "--json"])
    assert code_z == int(ExitCode.OK)
    assert env_z["data"]["kappa"] is None
    assert any(w["code"] == KAPPA_PREVALENCE_PARADOX_WARNING for w in env_z["warnings"])

    # 3. Genuine paradox [[1, 1], [1, 17]] (p_o=0.90, kappa=0.444, PI=-0.80): MUST emit warning
    defl_in = tmp_path / "kappa_deflated.json"
    la = ["include", "include", "exclude"] + ["exclude"] * 17
    lb = ["include", "exclude", "include"] + ["exclude"] * 17
    write_json(defl_in, {"labels_a": la, "labels_b": lb})
    code_d, env_d = _run_cli_json(capsys, ["stats", "kappa", "--input", str(defl_in), "--json"])
    assert code_d == int(ExitCode.OK)
    assert env_d["data"]["kappa"] < 0.5
    assert any(w["code"] == KAPPA_PREVALENCE_PARADOX_WARNING for w in env_d["warnings"])


def test_q_profile_degenerate_zero_and_all_estimators_valid_bounds() -> None:
    # Degenerate zero Q-profile when Q(0) <= chi2_{df, alpha/2}
    qp_zero = q_profile_ci([0.50, 0.5001, 0.4999, 0.50], [1.0, 1.0, 1.0, 1.0])
    assert qp_zero["degenerate_zero"] is True
    assert qp_zero["tau2_ci"] == [0.0, 0.0]
    assert qp_zero["i2_ci"] == [0.0, 0.0]
