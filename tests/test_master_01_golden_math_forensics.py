"""Master Test Suite 01 — Category C2: Golden Math, Meta-Analysis, Forensics & Appraisal.

100% offline, deterministic, high-precision mathematical oracle verification covering:
1. Meta-analysis (`export/meta_analysis.py`) against published R `metafor` golden reference
   values on Colditz et al. (1994) 13-study BCG Vaccine (`log_rr` and `log_or`) within
   `<= 5e-5` across REML, DL, PM, SJ, plus SMD (Hedges' g), MD, RD, Fisher's z, Egger's
   regression, Duval-Tweedie Trim-and-Fill, Leave-One-Out / Baujat influence, and Cochran
   subgroup Q-between decomposition.
2. Forensic statistical integrity oracles (`audit/stats_integrity.py` & `audit/forensics_extra.py`):
   statcheck (t/F/r/chi2/z vs scipy.stats, decision errors, one-tailed vs two-tailed),
   GRIM & A-GRIMMER, DEBIT, Bhatia-Davis, Group-t / SD-vs-SE, seeded SPRITE (with large-N
   guard), Carlisle-Stouffer vs scipy.stats.norm, PORT (PSD eigenvalues + 3x3 triangle +
   4x4 higher-order non-PSD), ANCHOR, duplicate_stats, and df <= N-1.
3. Critical appraisal & GRADE schemas + deterministic decision tables (`schemas/appraisal.py`
   direct import & `audit/appraisal.py`): StudyAppraisalRecord, DomainJudgment,
   GradeOutcomeCertainty, AppraisalSummary, Cochrane RoB 2 (5 domains + signaling trees),
   ROBINS-I v2 (7 domains), QUADAS-2 (4 RoB + 3 applicability), GRADE (5 downgrade + 3
   upgrade domains + suppression + bilingual TR/EN SoF Markdown).
"""

from __future__ import annotations

import json
import math
import statistics
from typing import Any

import numpy as np
import pytest
from pydantic import ValidationError
from scipy import stats as sp_stats

from research_intel.audit.appraisal import (
    AppraisalError,
    build_study_appraisal,
    compute_quadas2_overall,
    compute_rob2_overall,
    compute_robins_i_v2_overall,
    evaluate_grade_certainty,
    evaluate_rob2_domain_signaling,
    render_sof_markdown,
)
from research_intel.audit.forensics_extra import (
    CARLISLE_CORRELATION_CAVEAT,
    CarlisleStoufferResult,
    PortMatrixResult,
    SpriteResult,
    anchor_variance_check,
    bhatia_davis_check,
    carlisle_stouffer_check,
    debit_check,
    group_t_recalc_check,
    port_matrix_check,
    scan_duplicate_summary_tuples,
    sprite_check,
)
from research_intel.audit.stats_integrity import (
    audit_text,
    compute_p_value,
    evaluate_stat_result,
    extract_stat_results,
    grim_check,
    grimmer_check,
)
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
from research_intel.export.stats_extended import hedges_j
from research_intel.schemas.appraisal import (
    GRADE_DOWNGRADE_DOMAINS,
    GRADE_LEVEL_TO_SCORE,
    GRADE_SCORE_TO_LEVEL,
    GRADE_UPGRADE_DOMAINS,
    QUADAS2_APPLICABILITY_DOMAINS,
    QUADAS2_ROB_DOMAINS,
    ROB2_DOMAINS,
    ROBINS_I_V2_DOMAINS,
    TOOL_ALLOWED_JUDGMENTS,
    TOOL_DOMAINS,
    AppraisalSummary,
    DomainJudgment,
    GradeDomainAssessment,
    GradeOutcomeCertainty,
    StudyAppraisalRecord,
)
from research_intel.schemas.common import SCHEMA_VERSION

# ---------------------------------------------------------------------------
# Golden Reference Dataset: Colditz et al. (1994, JAMA) BCG Vaccine (13 RCTs)
# Official allocation subgroups match R `metafor::dat.bcg$alloc`.
# ---------------------------------------------------------------------------

BCG_COLDITZ_1994: list[dict[str, Any]] = [
    {"study_id": "Aronson 1948", "a": 4, "b": 119, "c": 11, "d": 128, "alloc": "random"},
    {"study_id": "Ferguson 1949", "a": 6, "b": 300, "c": 29, "d": 274, "alloc": "random"},
    {"study_id": "Rosenthal 1960", "a": 3, "b": 228, "c": 11, "d": 209, "alloc": "random"},
    {"study_id": "Hart 1977", "a": 62, "b": 13536, "c": 248, "d": 12619, "alloc": "random"},
    {
        "study_id": "Frimodt-Moller 1973",
        "a": 33,
        "b": 5036,
        "c": 47,
        "d": 5761,
        "alloc": "alternate",
    },
    {"study_id": "Stein 1953", "a": 180, "b": 1361, "c": 372, "d": 1079, "alloc": "alternate"},
    {"study_id": "Vandiviere 1973", "a": 8, "b": 2537, "c": 10, "d": 619, "alloc": "random"},
    {"study_id": "TPT Madras 1980", "a": 505, "b": 87886, "c": 499, "d": 87892, "alloc": "random"},
    {"study_id": "Coetzee 1968", "a": 29, "b": 7470, "c": 45, "d": 7232, "alloc": "random"},
    {"study_id": "Rosenthal 1961", "a": 17, "b": 1699, "c": 65, "d": 1600, "alloc": "systematic"},
    {
        "study_id": "Comstock 1974",
        "a": 186,
        "b": 50448,
        "c": 141,
        "d": 27197,
        "alloc": "systematic",
    },
    {"study_id": "Comstock 1976", "a": 5, "b": 2493, "c": 3, "d": 2338, "alloc": "systematic"},
    {"study_id": "Comstock 1974b", "a": 27, "b": 16886, "c": 29, "d": 17825, "alloc": "systematic"},
]

# R `metafor` golden values for `escalc(measure="RR", data=dat.bcg)` & `rma(..., test="knha")`
METAFOR_GOLDEN_BCG_LOG_RR: dict[str, dict[str, float]] = {
    "reml": {
        "estimate": -0.71453234,
        "se_wald": 0.17978152,
        "se_mkh": 0.18079174,
        "mkh_ci_low": -1.10844371,
        "mkh_ci_high": -0.32062097,
        "tau2": 0.31324326,
        "i2_re_pct": 92.221385,
        "h2_re": 12.855758,
        "pi_low": -2.00905765,
        "pi_high": 0.57999297,
    },
    "dl": {
        "estimate": -0.71411722,
        "se_wald": 0.17874209,
        "se_mkh": 0.18069663,
        "mkh_ci_low": -1.10782135,
        "mkh_ci_high": -0.32041309,
        "tau2": 0.30876026,
        "i2_re_pct": 92.117347,
        "h2_re": 12.686084,
        "pi_low": -2.00016235,
        "pi_high": 0.57192791,
    },
    "pm": {
        "estimate": -0.71496815,
        "se_wald": 0.18089219,
        "se_mkh": 0.18089219,
        "mkh_ci_low": -1.10909838,
        "mkh_ci_high": -0.32083793,
        "tau2": 0.31806845,
        "i2_re_pct": 92.330338,
        "h2_re": 13.038384,
        "pi_low": -2.01855805,
        "pi_high": 0.58862175,
    },
    "sj": {
        "estimate": -0.71724859,
        "se_wald": 0.18705946,
        "se_mkh": 0.18705946,
        "mkh_ci_low": -1.12481614,
        "mkh_ci_high": -0.30968104,
        "tau2": 0.34551570,
        "i2_re_pct": 92.896324,
        "h2_re": 14.077219,
        "pi_low": -2.07493168,
        "pi_high": 0.64043449,
    },
}

# R `metafor` golden values for `escalc(measure="OR", data=dat.bcg)` & `rma(..., test="knha")`
METAFOR_GOLDEN_BCG_LOG_OR: dict[str, dict[str, float]] = {
    "reml": {
        "estimate": -0.74517777,
        "se_wald": 0.18602791,
        "se_mkh": 0.18672619,
        "mkh_ci_low": -1.15201918,
        "mkh_ci_high": -0.33833636,
        "tau2": 0.33777203,
        "i2_re_pct": 92.072691,
        "h2_re": 12.614622,
        "pi_low": -2.08875023,
        "pi_high": 0.59839469,
    },
    "dl": {
        "estimate": -0.74739235,
        "se_wald": 0.19226285,
        "se_mkh": 0.19226285,
        "mkh_ci_low": -1.16629711,
        "mkh_ci_high": -0.32848759,
        "tau2": 0.36634341,
        "i2_re_pct": 92.645478,
        "h2_re": 13.597076,
        "pi_low": -2.14516247,
        "pi_high": 0.65037777,
    },
    "pm": {
        "estimate": -0.74546039,
        "se_wald": 0.18679034,
        "se_mkh": 0.18679034,
        "mkh_ci_low": -1.15244157,
        "mkh_ci_high": -0.33847921,
        "tau2": 0.34120510,
        "i2_re_pct": 92.146188,
        "h2_re": 12.732671,
        "pi_low": -2.09525073,
        "pi_high": 0.60432995,
    },
    "sj": {
        "estimate": -0.74754183,
        "se_wald": 0.19270661,
        "se_mkh": 0.19270661,
        "mkh_ci_low": -1.16741346,
        "mkh_ci_high": -0.32767020,
        "tau2": 0.36841996,
        "i2_re_pct": 92.683898,
        "h2_re": 13.668481,
        "pi_low": -2.14920100,
        "pi_high": 0.65411733,
    },
}


def _assert_finite_json(obj: Any) -> None:
    dumped = json.dumps(obj, allow_nan=False)
    assert "NaN" not in dumped and "Infinity" not in dumped


# ===========================================================================
# SECTION 1: Meta-Analysis vs R `metafor` Colditz (1994) Golden Reference
# ===========================================================================


@pytest.mark.parametrize("estimator", ["reml", "dl", "pm", "sj"])
def test_bcg_log_rr_all_four_estimators_match_metafor_within_5e5(estimator: str) -> None:
    """Verify REML, DL, PM, SJ on Colditz (1994) BCG `log_rr` match R `metafor` <= 5e-5."""
    res = run_meta_analysis(
        BCG_COLDITZ_1994,
        measure="log_rr",
        estimator=estimator,  # type: ignore[arg-type]
        ci_method="mkh",
    )
    _assert_finite_json(res)
    ref = METAFOR_GOLDEN_BCG_LOG_RR[estimator]

    assert res["k"] == 13
    assert res["measure"] == "log_rr"
    assert res["back_transform"] == "exp"
    assert res["back_transform_label"] == "RR"

    # Fixed-effect IVW & Cochran's Q exact golden reference
    fe = res["fixed_effect"]
    assert fe["estimate"] == pytest.approx(-0.43028516, abs=5e-5)
    assert fe["se"] == pytest.approx(0.04047240, abs=5e-5)

    het = res["heterogeneity"]
    assert het["df"] == 12
    assert het["q"] == pytest.approx(152.23300808, abs=5e-5)
    assert het["p_q"] == pytest.approx(1.99676459e-26, rel=1e-5)
    assert het["tau2"] == pytest.approx(ref["tau2"], abs=5e-5)
    assert het["i2_re_percent"] == pytest.approx(ref["i2_re_pct"], abs=5e-4)
    assert het["h2_re"] == pytest.approx(ref["h2_re"], abs=5e-5)

    # Exact Viechtbauer (2007) Q-profile 95% CI
    qp_lo, qp_hi = het["tau2_ci"]
    assert qp_lo == pytest.approx(0.11971836, abs=5e-5)
    assert qp_hi == pytest.approx(1.11147908, abs=5e-5)

    # Random-effects pooled estimate, Wald SE, and mKH (Knapp-Hartung) CI
    re = res["random_effects"]
    assert re["estimate"] == pytest.approx(ref["estimate"], abs=5e-5)
    assert re["wald"]["se"] == pytest.approx(ref["se_wald"], abs=5e-5)
    assert re["mkh"]["se"] == pytest.approx(ref["se_mkh"], abs=5e-5)
    assert re["mkh"]["ci_low"] == pytest.approx(ref["mkh_ci_low"], abs=5e-5)
    assert re["mkh"]["ci_high"] == pytest.approx(ref["mkh_ci_high"], abs=5e-5)
    assert re["back_transformed"]["estimate"] == pytest.approx(math.exp(re["estimate"]), rel=1e-12)

    # Verify Röver-Knapp-Friede mKH truncation invariant
    if estimator == "sj":
        assert re["mkh"]["truncated"] is True
        assert re["mkh"]["q_star"] == 1.0
    elif estimator in ("reml", "dl"):
        assert re["mkh"]["truncated"] is False
        assert re["mkh"]["q_star"] > 1.0
    elif estimator == "pm":
        assert re["mkh"]["q_hksj"] == pytest.approx(1.0, abs=1e-9)

    # IntHout (2016) 95% Prediction Interval
    pi = res["prediction_interval"]
    assert pi["available"] is True
    assert pi["df"] == 11
    assert pi["low"] == pytest.approx(ref["pi_low"], abs=5e-5)
    assert pi["high"] == pytest.approx(ref["pi_high"], abs=5e-5)
    assert pi["back_transformed"]["low"] == pytest.approx(math.exp(pi["low"]), rel=1e-12)
    assert pi["back_transformed"]["high"] == pytest.approx(math.exp(pi["high"]), rel=1e-12)


@pytest.mark.parametrize("estimator", ["reml", "dl", "pm", "sj"])
def test_bcg_log_or_all_four_estimators_match_metafor_within_5e5(estimator: str) -> None:
    """Verify REML, DL, PM, SJ on Colditz (1994) BCG `log_or` match R `metafor` <= 5e-5."""
    res = run_meta_analysis(
        BCG_COLDITZ_1994,
        measure="log_or",
        estimator=estimator,  # type: ignore[arg-type]
        ci_method="mkh",
    )
    _assert_finite_json(res)
    ref = METAFOR_GOLDEN_BCG_LOG_OR[estimator]

    assert res["measure"] == "log_or"
    assert res["back_transform"] == "exp"
    assert res["back_transform_label"] == "OR"

    assert res["fixed_effect"]["estimate"] == pytest.approx(-0.43613908, abs=5e-5)

    het = res["heterogeneity"]
    assert het["q"] == pytest.approx(163.16491518, abs=5e-5)
    assert het["p_q"] == pytest.approx(1.18877259e-28, rel=1e-5)
    assert het["tau2"] == pytest.approx(ref["tau2"], abs=5e-5)
    assert het["i2_re_percent"] == pytest.approx(ref["i2_re_pct"], abs=5e-4)
    assert het["h2_re"] == pytest.approx(ref["h2_re"], abs=5e-5)
    assert het["tau2_ci"][0] == pytest.approx(0.13014912, abs=5e-5)
    assert het["tau2_ci"][1] == pytest.approx(1.18118579, abs=5e-5)

    re = res["random_effects"]
    assert re["estimate"] == pytest.approx(ref["estimate"], abs=5e-5)
    assert re["wald"]["se"] == pytest.approx(ref["se_wald"], abs=5e-5)
    assert re["mkh"]["se"] == pytest.approx(ref["se_mkh"], abs=5e-5)
    assert re["mkh"]["ci_low"] == pytest.approx(ref["mkh_ci_low"], abs=5e-5)
    assert re["mkh"]["ci_high"] == pytest.approx(ref["mkh_ci_high"], abs=5e-5)

    pi = res["prediction_interval"]
    assert pi["low"] == pytest.approx(ref["pi_low"], abs=5e-5)
    assert pi["high"] == pytest.approx(ref["pi_high"], abs=5e-5)


def test_meta_analysis_smd_md_rd_and_fisher_z_exact_end_to_end() -> None:
    """Verify exact end-to-end formulas across SMD (Hedges' g), MD, RD, and Fisher's z."""
    # 1. SMD (Hedges' g) with exact log-gamma J(df) across 5 continuous-arm trials
    cont_trials = [
        {"study_id": "C1", "m1": 82.4, "sd1": 10.2, "n1": 24, "m2": 75.1, "sd2": 9.8, "n2": 25},
        {"study_id": "C2", "m1": 86.0, "sd1": 11.5, "n1": 30, "m2": 79.4, "sd2": 10.9, "n2": 28},
        {"study_id": "C3", "m1": 79.2, "sd1": 9.1, "n1": 18, "m2": 74.8, "sd2": 8.7, "n2": 20},
        {"study_id": "C4", "m1": 90.1, "sd1": 12.0, "n1": 35, "m2": 81.2, "sd2": 11.4, "n2": 33},
        {"study_id": "C5", "m1": 84.5, "sd1": 10.6, "n1": 22, "m2": 80.1, "sd2": 10.1, "n2": 24},
    ]
    res_smd = run_meta_analysis(cont_trials, measure="smd", estimator="reml", ci_method="mkh")
    _assert_finite_json(res_smd)
    assert res_smd["measure"] == "smd"
    assert res_smd["back_transform"] is None

    # Verify each study's Hedges' g & Hedges-Olkin variance independently
    exp_yi, exp_vi = [], []
    for st, row in zip(cont_trials, res_smd["studies"], strict=True):
        n1, n2 = st["n1"], st["n2"]
        sp = math.sqrt(((n1 - 1) * st["sd1"] ** 2 + (n2 - 1) * st["sd2"] ** 2) / (n1 + n2 - 2))
        g = hedges_j(float(n1 + n2 - 2)) * (st["m1"] - st["m2"]) / sp
        vg = (n1 + n2) / (n1 * n2) + (g * g) / (2.0 * (n1 + n2))
        assert row["yi"] == pytest.approx(g, rel=1e-12)
        assert row["vi"] == pytest.approx(vg, rel=1e-12)
        exp_yi.append(g)
        exp_vi.append(vg)
    w_fe = [1.0 / v for v in exp_vi]
    mu_fe_expected = sum(w * y for w, y in zip(w_fe, exp_yi, strict=True)) / sum(w_fe)
    assert res_smd["fixed_effect"]["estimate"] == pytest.approx(mu_fe_expected, rel=1e-12)
    assert res_smd["random_effects"]["estimate"] > 0.45

    # 2. Raw Mean Difference (MD) on the exact same continuous dataset
    res_md = run_meta_analysis(cont_trials, measure="md", estimator="pm", ci_method="wald")
    _assert_finite_json(res_md)
    assert res_md["measure"] == "md"
    for st, row in zip(cont_trials, res_md["studies"], strict=True):
        assert row["yi"] == pytest.approx(st["m1"] - st["m2"], rel=1e-12)
        assert row["vi"] == pytest.approx(
            (st["sd1"] ** 2) / st["n1"] + (st["sd2"] ** 2) / st["n2"], rel=1e-12
        )
    assert res_md["fixed_effect"]["estimate"] > 5.0

    # 3. Risk Difference (RD) with one double-zero continuity-corrected trial
    rd_trials = [
        {"study_id": "RD1", "a": 14, "b": 86, "c": 26, "d": 74},
        {"study_id": "RD2", "a": 9, "b": 91, "c": 21, "d": 79},
        {"study_id": "RD3", "a": 0, "b": 40, "c": 0, "d": 40},  # double-zero -> cc applied
        {"study_id": "RD4", "a": 18, "b": 102, "c": 34, "d": 86},
    ]
    res_rd = run_meta_analysis(rd_trials, measure="rd", estimator="dl", ci_method="mkh")
    _assert_finite_json(res_rd)
    assert res_rd["measure"] == "rd"
    assert res_rd["studies"][2]["continuity_corrected"] is True
    assert any(w["code"] == "CONTINUITY_CORRECTION_APPLIED" for w in res_rd["warnings"])
    assert res_rd["studies"][0]["yi"] == pytest.approx(0.14 - 0.26, rel=1e-12)
    assert res_rd["random_effects"]["estimate"] < 0.0

    # 4. Fisher's z correlation meta-analysis with exact tanh back-transformation
    corr_trials = [
        {"study_id": "R1", "r": 0.34, "n": 65},
        {"study_id": "R2", "r": 0.48, "n": 92},
        {"study_id": "R3", "r": 0.29, "n": 50},
        {"study_id": "R4", "r": 0.52, "n": 110},
        {"study_id": "R5", "r": 0.41, "n": 78},
        {"study_id": "R6", "r": 0.37, "n": 84},
    ]
    res_fz = run_meta_analysis(corr_trials, measure="fisher_z", estimator="reml", ci_method="mkh")
    _assert_finite_json(res_fz)
    assert res_fz["measure"] == "fisher_z"
    assert res_fz["back_transform"] == "tanh"
    assert res_fz["back_transform_label"] == "r"
    for st, row in zip(corr_trials, res_fz["studies"], strict=True):
        assert row["yi"] == pytest.approx(math.atanh(st["r"]), rel=1e-12)
        assert row["vi"] == pytest.approx(1.0 / (st["n"] - 3), rel=1e-12)
    bt_re = res_fz["random_effects"]["back_transformed"]
    assert -1.0 < bt_re["ci_low"] < bt_re["estimate"] < bt_re["ci_high"] < 1.0
    assert bt_re["estimate"] == pytest.approx(
        math.tanh(res_fz["random_effects"]["estimate"]), rel=1e-12
    )


def test_egger_ols_oracle_trimfill_mirror_loo_exactness_and_subgroup_q_between() -> None:
    """Verify Egger OLS, Trim-and-Fill mirror geometry, LOO parity, and subgroup Q-between."""
    res_bcg = run_meta_analysis(BCG_COLDITZ_1994, measure="log_rr", estimator="reml")
    yi = np.array([s["yi"] for s in res_bcg["studies"]], dtype=float)
    vi = np.array([s["vi"] for s in res_bcg["studies"]], dtype=float)
    sei = np.sqrt(vi)

    # 1. Egger's regression test exact OLS oracle via scipy.stats.linregress
    eg = egger_test(yi.tolist(), vi.tolist(), measure="log_rr")
    prec = 1.0 / sei
    snd = yi / sei
    lr = sp_stats.linregress(prec, snd)
    assert eg["available"] is True
    assert eg["slope"] == pytest.approx(lr.slope, abs=1e-12)
    assert eg["intercept"] == pytest.approx(lr.intercept, abs=1e-12)
    assert eg["se"] == pytest.approx(lr.intercept_stderr, abs=1e-12)
    t_oracle = lr.intercept / lr.intercept_stderr
    p_oracle = 2.0 * float(sp_stats.t.sf(abs(t_oracle), len(yi) - 2))
    assert eg["t"] == pytest.approx(t_oracle, abs=1e-12)
    assert eg["p"] == pytest.approx(p_oracle, abs=1e-12)

    # Begg-Mazumdar rank correlation finite oracle
    bm = begg_mazumdar_test(yi.tolist(), vi.tolist())
    assert bm["available"] is True
    assert -1.0 <= bm["tau"] <= 1.0 and 0.0 <= bm["p"] <= 1.0

    # 2. Duval-Tweedie Trim-and-Fill exact reflection invariants on skewed funnel
    skew_y = [0.04, 0.07, 0.11, 0.18, 0.28, 0.45, 0.72, 0.98, 1.30, 1.65]
    skew_v = [s * s for s in [0.05, 0.06, 0.08, 0.11, 0.15, 0.21, 0.29, 0.36, 0.44, 0.52]]
    ids = [f"S{i + 1}" for i in range(len(skew_y))]
    tf = trim_and_fill(skew_y, skew_v, study_ids=ids, estimator="reml", side="auto")
    assert tf["available"] is True
    assert tf["converged"] is True
    assert tf["side"] == "left"
    assert tf["k0_imputed"] >= 2
    assert tf["k_total"] == len(skew_y) + tf["k0_imputed"]
    id_to_yv = {sid: (y_val, v_val) for sid, y_val, v_val in zip(ids, skew_y, skew_v, strict=True)}
    for imp in tf["imputed_studies"]:
        orig_y, orig_v = id_to_yv[imp["mirrored_from"]]
        assert imp["yi"] == pytest.approx(2.0 * tf["trimmed_center"] - orig_y, abs=1e-12)
        assert imp["vi"] == pytest.approx(orig_v, abs=1e-12)

    # 3. Leave-One-Out exactness against full re-fit + Baujat heterogeneity sum == Q_RE
    loo_out = leave_one_out_and_baujat(
        yi.tolist(),
        vi.tolist(),
        study_ids=[s["study_id"] for s in res_bcg["studies"]],
        estimator="reml",
        ci_method="mkh",
    )
    assert len(loo_out["leave_one_out"]) == 13
    for idx, row in enumerate(loo_out["leave_one_out"]):
        sub = BCG_COLDITZ_1994[:idx] + BCG_COLDITZ_1994[idx + 1 :]
        sub_res = run_meta_analysis(
            sub, measure="log_rr", estimator="reml", ci_method="mkh",
            include_bias=False, include_influence=False,
        )
        assert row["estimate"] == pytest.approx(sub_res["random_effects"]["estimate"], abs=1e-10)
        assert row["tau2"] == pytest.approx(sub_res["heterogeneity"]["tau2"], abs=1e-10)
    assert sum(b["heterogeneity_share"] for b in loo_out["baujat"]) == pytest.approx(1.0, abs=1e-12)
    tau2_reml = res_bcg["heterogeneity"]["tau2"]
    mu_reml = res_bcg["random_effects"]["estimate"]
    q_re_exact = float(np.sum((yi - mu_reml) ** 2 / (vi + tau2_reml)))
    assert sum(b["heterogeneity_contribution"] for b in loo_out["baujat"]) == pytest.approx(
        q_re_exact, rel=1e-10
    )

    # 4. Cochran Subgroup Q-Between Exact Additive Partition on BCG `alloc` subgroups
    #    Identity: Q_total == Q_within + Q_between, where
    #    Q_within = sum_g Q_g and Q_between = sum_g W_g * (mu_g - mu_total)^2 (df = G - 1 = 2).
    groups: dict[str, list[dict[str, Any]]] = {}
    for st in BCG_COLDITZ_1994:
        groups.setdefault(str(st["alloc"]), []).append(st)
    assert set(groups.keys()) == {"random", "alternate", "systematic"}

    mu_total_fe = res_bcg["fixed_effect"]["estimate"]
    q_total = res_bcg["heterogeneity"]["q"]

    q_within = 0.0
    q_between = 0.0
    df_within = 0
    for grp_studies in groups.values():
        g_res = run_meta_analysis(
            grp_studies,
            measure="log_rr",
            estimator="reml",
            include_bias=False,
            include_influence=False,
        )
        q_within += g_res["heterogeneity"]["q"]
        df_within += g_res["heterogeneity"]["df"]
        w_g = 1.0 / (g_res["fixed_effect"]["se"] ** 2)
        q_between += w_g * ((g_res["fixed_effect"]["estimate"] - mu_total_fe) ** 2)

    df_between = len(groups) - 1
    assert df_within + df_between == res_bcg["heterogeneity"]["df"]
    assert q_within + q_between == pytest.approx(q_total, abs=1e-9)
    p_between = float(sp_stats.chi2.sf(q_between, df_between))
    assert q_between > 0.0 and 0.0 <= p_between <= 1.0

    # Direct check of estimate_tau2 & q_profile_ci standalone entry points
    assert estimate_tau2(yi.tolist(), vi.tolist(), estimator="reml") == pytest.approx(
        tau2_reml, abs=1e-12
    )
    qp_direct = q_profile_ci(yi.tolist(), vi.tolist())
    assert qp_direct["tau2_ci"] == res_bcg["heterogeneity"]["tau2_ci"]

    # Direct convert_study_effect sanity on explicit event/total aliases
    conv_alias = convert_study_effect(
        {"study_id": "Alias1", "events1": 4, "total1": 123, "events2": 11, "total2": 139},
        measure="log_rr",
    )
    assert conv_alias["yi"] == pytest.approx(res_bcg["studies"][0]["yi"], rel=1e-12)
    assert conv_alias["vi"] == pytest.approx(res_bcg["studies"][0]["vi"], rel=1e-12)


# ===========================================================================
# SECTION 2: Forensic Statistical Integrity Oracles
# ===========================================================================


def test_statcheck_oracle_scipy_recomputation_decision_errors_and_tailedness() -> None:
    """Verify exact p-value recomputation vs scipy.stats, decision errors, and one-tailed cues."""
    # Exact p-value oracle across all 6 test families
    assert compute_p_value("t", 2.45, df1=48) == pytest.approx(
        2.0 * float(sp_stats.t.sf(2.45, 48)), abs=1e-12
    )
    assert compute_p_value("F", 4.12, df1=2, df2=57) == pytest.approx(
        float(sp_stats.f.sf(4.12, 2, 57)), abs=1e-12
    )
    t_from_r = 0.42 * math.sqrt(38.0 / (1.0 - 0.42**2))
    assert compute_p_value("r", 0.42, df1=38) == pytest.approx(
        2.0 * float(sp_stats.t.sf(t_from_r, 38)), abs=1e-12
    )
    assert compute_p_value("chi2", 9.48, df1=3) == pytest.approx(
        float(sp_stats.chi2.sf(9.48, 3)), abs=1e-12
    )
    assert compute_p_value("z", 2.33) == pytest.approx(
        2.0 * float(sp_stats.norm.sf(2.33)), abs=1e-12
    )
    assert compute_p_value("Q", 15.2, df1=5) == pytest.approx(
        float(sp_stats.chi2.sf(15.2, 5)), abs=1e-12
    )

    # 1. Clean APA results across all families produce zero ERROR/WARNING findings
    clean_text = (
        "Group scores differed significantly, t(48) = 2.45, p = .018. "
        "ANOVA confirmed an omnibus effect, F(2, 57) = 4.12, p = .021. "
        "Pearson correlation was moderate, r(38) = .42, p = .007. "
        "Contingency test was significant, chi2(3) = 9.48, p = .024. "
        "The pooled z-test confirmed significance, z = 2.33, p = .020."
    )
    clean_audit = audit_text(clean_text, checks=["statcheck"])
    bad_clean = [f for f in clean_audit["findings"] if f["severity"] in ("ERROR", "WARNING")]
    assert bad_clean == []

    # 2. Decision error: reported p < 0.05 when computed p >= 0.05
    #    t(48) = 1.65 -> exact two-tailed p = 0.10547 >= 0.05, reported p = .032 (< 0.05)
    err_text = "The difference was reported as significant, t(48) = 1.65, p = .032."
    extracted = extract_stat_results(err_text, lang="en")
    assert len(extracted) == 1
    rec, finds = evaluate_stat_result(extracted[0], text=err_text, alpha=0.05)
    assert rec["consistent"] is False
    assert rec["decision_error"] is True
    assert any(
        f["code"] == "STATCHECK_DECISION_ERROR" and f["severity"] == "ERROR" for f in finds
    )

    # 3. Reverse decision error: computed p < 0.05 (0.00926) but reported p = .085 (>= 0.05)
    rev_text = "Omnibus F was nonsignificant, F(2, 45) = 5.20, p = .085."
    rev_audit = audit_text(rev_text, checks=["statcheck"])
    assert any(
        f["code"] == "STATCHECK_DECISION_ERROR" and f["severity"] == "ERROR"
        for f in rev_audit["findings"]
    )

    # 4. One-tailed vs two-tailed handling
    #    t(30) = 1.75 -> two-tailed p = 0.09033, one-tailed p = 0.04516
    unmarked_1t = "Treatment improved scores, t(30) = 1.75, p = .045."
    res_unmarked = audit_text(unmarked_1t, checks=["statcheck"])
    assert any(
        f["code"] == "STATCHECK_POSSIBLE_ONE_TAILED" and f["severity"] == "WARNING"
        for f in res_unmarked["findings"]
    )

    explicit_1t = "Using a pre-registered one-tailed hypothesis test, t(30) = 1.75, p = .045."
    res_explicit = audit_text(explicit_1t, checks=["statcheck"])
    assert not any(f["severity"] in ("ERROR", "WARNING") for f in res_explicit["findings"])
    assert any(
        f["code"] == "STATCHECK_ONE_TAILED_MATCHED" and f["severity"] == "INFO"
        for f in res_explicit["findings"]
    )

    # 5. Impossible statistics -> IMPOSSIBLE_STAT (ERROR)
    imp_text = "Impossible entries: r(20) = 1.15, p = .010 and F(2, 30) = -3.10, p = .050."
    res_imp = audit_text(imp_text, checks=["statcheck"])
    imp_codes = [f for f in res_imp["findings"] if f["code"] == "IMPOSSIBLE_STAT"]
    assert len(imp_codes) == 2
    assert all(f["severity"] == "ERROR" for f in imp_codes)


def test_grim_and_agrimmer_exact_mathematical_oracles() -> None:
    """Verify GRIM integer-mean impossibility and A-GRIMMER variance/parity/Eisenstein checks."""
    # Exact GRIM canonical cases
    grim_imp = grim_check("3.45", 12)
    assert grim_imp["consistent"] is False
    assert grim_imp["status"] == "inconsistent"
    assert grim_imp["sum_candidates"] == []

    grim_ok = grim_check("3.40", 10)
    assert grim_ok["consistent"] is True
    assert grim_ok["status"] == "consistent"
    assert grim_ok["sum_candidates"] == [34]

    # Exact tie rounding-mode discrimination: N=8, S=17 -> 17/8 = 2.125
    assert grim_check("2.13", 8, rounding="half_up")["consistent"] is True
    assert grim_check("2.13", 8, rounding="half_even")["consistent"] is False
    assert grim_check("2.13", 8, rounding="half_down")["consistent"] is False
    assert grim_check("2.12", 8, rounding="half_even")["consistent"] is True

    # Multi-item scale: N=10, items=5 -> granularity = 50 -> step = 0.02
    assert grim_check("3.24", 10, items=5)["consistent"] is True
    assert grim_check("3.23", 10, items=5)["consistent"] is False

    # A-GRIMMER on known integer sample [1, 2, 3, 4, 5, 5, 4, 3, 2, 1]
    sample = [1, 2, 3, 4, 5, 5, 4, 3, 2, 1]
    m_str = f"{statistics.fmean(sample):.2f}"  # "3.00"
    sd_sample_str = f"{statistics.stdev(sample):.2f}"  # "1.49"

    g_sample = grimmer_check(m_str, sd_sample_str, len(sample))
    assert g_sample["consistent"] is True
    assert g_sample["status"] == "consistent"

    # Population SD (ddof=0) flagged as population_sd_suspected when tested as sample SD (ddof=1)
    # Use n=10, [1]*5 + [5]*5 -> M="3.00", sample SD=2.1082 ("2.11"), pop SD=2.0000 ("2.00")
    # For n=10, S=30: (10-1)*2.00^2 + 90 = 126 (even), wait 2.00 IS possible as sample SD!
    # Pick n=6, [1, 1, 1, 3, 3, 3] -> M="2.00", sample SD=1.0954 ("1.10"), pop SD=1.0000 ("1.00").
    # Sample SD=1.00 requires C = 5*1.00^2 + 24 = 29 (ODD! Parity impossible for even S=12!).
    g_pop = grimmer_check("2.00", "1.00", 6, ddof=1, probe_population=True)
    assert g_pop["consistent"] is False
    assert g_pop["status"] == "population_sd_suspected"

    # Pure parity impossibility (neither sample nor pop SD possible):
    # n=10, M="3.00" (S=30 even): C=90 -> SD=0.00, C=92 -> SD=0.4714 (sample) / 0.4472 (pop);
    # SD="0.33" requires C=91 (odd!) -> impossible for both ddof=1 and ddof=0!
    g_parity = grimmer_check("3.00", "0.33", 10)
    assert g_parity["consistent"] is False
    assert g_parity["status"] == "inconsistent"

    # Exact Eisenstein norm impossibility for n=3 sample SD (C=4 -> 3*4/2=6 not a norm),
    # while population SD matches [-2, 1, 1] (C=6 -> sqrt(6/3)=1.4142 -> "1.41")!
    g_eis_sample = grimmer_check("0.00", "1.41", 3, probe_population=False)
    assert g_eis_sample["consistent"] is False
    assert g_eis_sample["status"] == "inconsistent"
    g_eis_pop = grimmer_check("0.00", "1.41", 3, probe_population=True)
    assert g_eis_pop["consistent"] is False
    assert g_eis_pop["status"] == "population_sd_suspected"


def test_debit_bhatia_davis_and_group_t_sd_vs_se_oracles() -> None:
    """Verify DEBIT binary SD formula, Bhatia-Davis variance bound, and Group-t SD-vs-SE probe."""
    # 1. DEBIT: exact binary SD = sqrt(p*(1-p)*N/(N-1))
    n_bin, k_bin = 50, 17
    p_bin = k_bin / n_bin  # 0.34
    sd_bin_exact = math.sqrt(p_bin * (1.0 - p_bin) * n_bin / (n_bin - 1))  # 0.478518...
    d_ok = debit_check(f"{p_bin:.2f}", f"{sd_bin_exact:.2f}", n_bin)
    assert d_ok["consistent"] is True
    assert d_ok["status"] == "consistent"
    assert k_bin in d_ok["k_candidates"]

    d_bad = debit_check("0.34", "0.30", n_bin)
    assert d_bad["consistent"] is False
    assert d_bad["status"] == "inconsistent"

    # DEBIT population SD detection: N=12, k=6 -> p=0.50, sample SD=0.5222, pop SD=0.5000
    d_pop = debit_check("0.50", "0.50", 12, ddof=1, probe_population=True)
    assert d_pop["consistent"] is False
    assert d_pop["status"] == "population_sd_suspected"

    # 2. Bhatia-Davis: variance upper bound (U - mu)*(mu - L) * N/(N-1)
    bd_pass = bhatia_davis_check("4.50", "1.20", 25, 1, 5)
    assert bd_pass["consistent"] is True
    assert bd_pass["status"] == "consistent"
    # Continuous bound maximizes over [4.495, 4.505] -> mu* = 4.495 (closest to midpoint 3.0)
    expected_bd_cont = math.sqrt((5.0 - 4.495) * (4.495 - 1.0) * 25.0 / 24.0)
    assert bd_pass["sd_max_continuous"] == pytest.approx(expected_bd_cont, rel=1e-6)

    bd_fail = bhatia_davis_check("4.50", "1.80", 25, 1, 5)
    assert bd_fail["consistent"] is False
    assert bd_fail["status"] == "inconsistent"

    bd_oob = bhatia_davis_check("5.40", "0.50", 25, 1, 5)
    assert bd_oob["consistent"] is False
    assert bd_oob["status"] == "impossible"

    # 3. Group-t recalculation & SE-mistakenly-reported-as-SD probe
    n1, m1, sd1 = 25, 12.40, 3.20
    n2, m2, sd2 = 25, 10.10, 2.80
    sp2 = ((n1 - 1) * sd1**2 + (n2 - 1) * sd2**2) / (n1 + n2 - 2)
    t_exact = (m1 - m2) / math.sqrt(sp2 * (1.0 / n1 + 1.0 / n2))  # 2.7048...

    gt_ok = group_t_recalc_check(n1, "12.40", "3.20", n2, "10.10", "2.80", f"{t_exact:.2f}")
    assert gt_ok["consistent"] is True
    assert gt_ok["status"] == "consistent"

    # Author mistakenly puts SE = SD / sqrt(n) in the SD column (0.64 and 0.56)
    se1_str = f"{sd1 / math.sqrt(n1):.2f}"  # "0.64"
    se2_str = f"{sd2 / math.sqrt(n2):.2f}"  # "0.56"
    gt_se = group_t_recalc_check(n1, "12.40", se1_str, n2, "10.10", se2_str, f"{t_exact:.2f}")
    assert gt_se["consistent"] is False
    assert gt_se["status"] == "sd_vs_se_confusion"
    assert gt_se["sd_vs_se_probe"]["detected"] is True
    assert gt_se["sd_vs_se_probe"]["direction"] == "se_reported_as_sd"

    # Genuine mismatch not explained by SE-vs-SD confusion
    gt_bad = group_t_recalc_check(n1, "12.40", "3.20", n2, "10.10", "2.80", "7.50")
    assert gt_bad["consistent"] is False
    assert gt_bad["status"] == "inconsistent"
    assert gt_bad["sd_vs_se_probe"]["detected"] is False


def test_sprite_deterministic_seeded_reconstruction_and_large_n_guard() -> None:
    """Verify deterministic SPRITE with seed=42, rounding exactness, and large-N non-FP guard."""
    # Realizable: n=20, M=3.40 (S=68), C=256 -> SD=sqrt((256-231.2)/19)=1.1425 -> "1.14"
    r1 = sprite_check("3.40", "1.14", 20, 1, 5, max_solutions=4, seed=42)
    r2 = sprite_check("3.40", "1.14", 20, 1, 5, max_solutions=4, seed=42)
    assert isinstance(r1, SpriteResult)
    assert r1.status == "feasible"
    assert r1.consistent is True
    assert r1.solutions_found >= 1
    assert r1.solutions == r2.solutions
    _assert_finite_json(r1)

    for sol in r1.solutions:
        assert len(sol) == 20
        assert all(isinstance(v, int) and 1 <= v <= 5 for v in sol)
        assert abs(statistics.fmean(sol) - 3.40) <= 0.005 + 1e-12
        assert abs(statistics.stdev(sol) - 1.14) <= 0.005 + 1e-12

    # Mathematically impossible cases cleanly flagged as impossible_precheck:
    # GRIM impossible, A-GRIMMER gap (C=256 -> 1.14, C=258 -> 1.19 so 1.15 impossible!),
    # Bhatia-Davis exceeded, and sub-minimum discrete variance.
    assert sprite_check("3.45", "1.00", 12, 1, 5, seed=42).status == "impossible_precheck"
    assert sprite_check("3.40", "1.15", 20, 1, 5, seed=42).status == "impossible_precheck"
    assert sprite_check("4.70", "1.50", 40, 1, 5, seed=42).status == "impossible_precheck"
    assert sprite_check("3.40", "0.05", 10, 1, 5, seed=42).status == "impossible_precheck"

    # Large-N guard: real realizable N=25,000 distribution must NEVER produce impossible_precheck
    large_data = [1] * 8000 + [5] * 16999 + [3]
    m_lg = f"{statistics.fmean(large_data):.1f}"
    sd_lg = f"{statistics.stdev(large_data):.6f}"
    res_lg = sprite_check(m_lg, sd_lg, len(large_data), 1, 5, seed=42)
    assert res_lg.status != "impossible_precheck"
    assert res_lg.consistent is not False
    _assert_finite_json(res_lg)


def test_carlisle_stouffer_exact_scipy_oracle_and_baseline_regimes() -> None:
    """Verify exact Stouffer Z, p-values, and Fisher chi2 against scipy.stats across 3 regimes."""
    # 1. Uniform well-randomized Table 1 p-values
    p_uniform = [0.18, 0.42, 0.57, 0.71, 0.85, 0.31]
    cs_uni = carlisle_stouffer_check(p_uniform)
    assert isinstance(cs_uni, CarlisleStoufferResult)
    assert cs_uni.status == "consistent"
    assert cs_uni.consistent is True
    assert cs_uni["moderate_flag"] is None
    assert cs_uni["caveat"] == CARLISLE_CORRELATION_CAVEAT

    # Direct scipy.stats mathematical oracle check to 1e-12
    z_vec = [float(sp_stats.norm.isf(p)) for p in p_uniform]
    z_expected = sum(z_vec) / math.sqrt(len(p_uniform))
    p_expected = float(sp_stats.norm.sf(z_expected))
    p_sim_expected = float(sp_stats.norm.cdf(z_expected))
    two_sided_expected = min(1.0, 2.0 * min(p_expected, p_sim_expected))
    fisher_expected = -2.0 * sum(math.log(p) for p in p_uniform)
    assert cs_uni["z_stouffer"] == pytest.approx(z_expected, abs=1e-12)
    assert cs_uni["p_stouffer"] == pytest.approx(p_expected, abs=1e-12)
    assert cs_uni["p_similar_tail"] == pytest.approx(p_sim_expected, abs=1e-12)
    assert cs_uni["two_sided_extreme_p"] == pytest.approx(two_sided_expected, abs=1e-12)
    assert cs_uni["fisher_chi2"] == pytest.approx(fisher_expected, abs=1e-12)
    assert cs_uni["fisher_p"] == pytest.approx(
        float(sp_stats.chi2.sf(fisher_expected, 2 * len(p_uniform))), abs=1e-12
    )

    # 2. Suspiciously similar over-balanced arms (p_stouffer > 0.9999)
    p_sim = [0.92, 0.96, 0.94, 0.98, 0.95, 0.97, 0.93, 0.99]
    cs_sim = carlisle_stouffer_check(p_sim)
    assert cs_sim.status == "too_similar"
    assert cs_sim.consistent is False
    assert cs_sim["p_stouffer"] > 0.9999
    assert cs_sim["moderate_flag"] == "too_similar_p_gt_0_99"

    # 3. Suspiciously extreme/imbalanced arms (p_stouffer < 0.0001)
    p_ext = [0.01, 0.02, 0.005, 0.03, 0.015, 0.008, 0.02, 0.01]
    cs_ext = carlisle_stouffer_check(p_ext)
    assert cs_ext.status == "too_different"
    assert cs_ext.consistent is False
    assert cs_ext["p_stouffer"] < 0.0001
    assert cs_ext["moderate_flag"] == "too_different_p_lt_0_01"

    # 4. Raw Table 1 baseline group variables mode verified against scipy Welch t-test
    t1_vars = [
        {"name": "Age", "n1": 50, "m1": 58.2, "sd1": 8.4, "n2": 50, "m2": 57.9, "sd2": 8.1},
        {"name": "BMI", "n1": 50, "m1": 27.1, "sd1": 3.6, "n2": 50, "m2": 26.8, "sd2": 3.9},
        {"name": "SBP", "n1": 50, "m1": 132.4, "sd1": 14.2, "n2": 50, "m2": 133.1, "sd2": 13.8},
    ]
    cs_vars = carlisle_stouffer_check(variables=t1_vars, method="welch")
    assert cs_vars.status == "consistent"
    for v_spec, v_out in zip(t1_vars, cs_vars["variables"], strict=True):
        expected_p = float(
            sp_stats.ttest_ind_from_stats(
                v_spec["m1"], v_spec["sd1"], v_spec["n1"],
                v_spec["m2"], v_spec["sd2"], v_spec["n2"],
                equal_var=False,
            ).pvalue
        )
        assert v_out["p_raw"] == pytest.approx(expected_p, abs=1e-12)


def test_port_correlation_matrix_psd_eigenvalues_and_triangle_inequality() -> None:
    """Verify PORT on valid PSD, canonical non-PSD 3x3, higher-order non-PSD 4x4, and asymmetry."""
    # 1. Valid positive-definite 3x3 correlation matrix
    valid_mat = [
        [1.0, 0.60, 0.30],
        [0.60, 1.0, 0.50],
        [0.30, 0.50, 1.0],
    ]
    res_ok = port_matrix_check(valid_mat, labels=["X", "Y", "Z"])
    assert isinstance(res_ok, PortMatrixResult)
    assert res_ok.status == "consistent"
    assert res_ok.consistent is True
    assert res_ok.is_psd is True
    assert res_ok.min_eigenvalue is not None and res_ok.min_eigenvalue > 0.0
    expected_eigs_ok = np.linalg.eigvalsh(np.array(valid_mat, dtype=float)).tolist()
    assert res_ok.eigenvalues == pytest.approx(expected_eigs_ok, abs=1e-12)
    assert res_ok.triangle_violations == []

    # 2. Canonical impossible 3x3 matrix: [[1, 0.9, 0.9], [0.9, 1, -0.9], [0.9, -0.9, 1]]
    #    Analytical eigenvalues: [-0.8, 1.9, 1.9]; Cauchy-Schwarz violated on (V1, V2, V3)
    bad_3x3 = [
        [1.0, 0.9, 0.9],
        [0.9, 1.0, -0.9],
        [0.9, -0.9, 1.0],
    ]
    res_bad3 = port_matrix_check(bad_3x3, labels=["A", "B", "C"])
    assert res_bad3.status == "non_psd"
    assert res_bad3.consistent is False
    assert res_bad3.is_psd is False
    assert res_bad3.min_eigenvalue is not None and res_bad3.min_eigenvalue < -1e-6
    assert res_bad3.min_eigenvalue == pytest.approx(-0.8, abs=1e-12)
    assert res_bad3.eigenvalues == pytest.approx([-0.8, 1.9, 1.9], abs=1e-12)
    assert len(res_bad3.triangle_violations) == 1
    assert res_bad3.triangle_violations[0]["triple"] == ["A", "B", "C"]

    # 3. Higher-order 4x4 equicorrelation r = -0.40:
    #    Every 3x3 submatrix is PSD (min eig = 1 + 2*(-0.40) = +0.20, 0 triangle violations),
    #    yet the full 4x4 matrix has min eigenvalue = 1 + 3*(-0.40) = -0.20 < 0!
    bad_4x4 = [[1.0 if i == j else -0.40 for j in range(4)] for i in range(4)]
    res_bad4 = port_matrix_check(bad_4x4)
    assert res_bad4.status == "non_psd"
    assert res_bad4.is_psd is False
    assert res_bad4.triangle_violations == []
    assert res_bad4.min_eigenvalue == pytest.approx(-0.20, abs=1e-12)

    # 4. Conflicting upper vs lower triangle triggers asymmetry status
    asym_mat = [
        [1.0, 0.50, 0.20],
        [0.10, 1.0, 0.30],
        [0.20, 0.30, 1.0],
    ]
    res_asym = port_matrix_check(asym_mat)
    assert res_asym.status == "asymmetric"
    assert len(res_asym.asymmetry_violations) == 1


def test_anchor_duplicate_stats_and_df_le_n_minus_1_oracles() -> None:
    """Verify ANCHOR variance decomposition, duplicate summary tuples, and df <= N-1 check."""
    # 1. ANCHOR exact pooled mean & ANOVA variance decomposition across 3 numeric subgroups
    g1 = [10.0, 12.0, 14.0, 16.0, 18.0]
    g2 = [20.0, 22.0, 24.0, 26.0, 28.0, 30.0]
    g3 = [15.0, 17.0, 19.0, 21.0]
    pooled = g1 + g2 + g3
    subgroups = [
        {"n": len(g), "mean": f"{statistics.fmean(g):.2f}", "sd": f"{statistics.stdev(g):.2f}"}
        for g in (g1, g2, g3)
    ]
    tot_m = f"{statistics.fmean(pooled):.2f}"
    tot_sd = f"{statistics.stdev(pooled):.2f}"
    tot_psd = f"{statistics.pstdev(pooled):.2f}"

    anc_ok = anchor_variance_check(subgroups, len(pooled), tot_m, tot_sd)
    assert anc_ok["consistent"] is True
    assert anc_ok["status"] == "consistent"

    # Naive average of subgroup SDs omits between-group SS -> flagged as naive_sd_average_suspected
    naive_sd = f"{statistics.fmean([statistics.stdev(g) for g in (g1, g2, g3)]):.2f}"
    anc_naive = anchor_variance_check(subgroups, len(pooled), tot_m, naive_sd)
    assert anc_naive["consistent"] is False
    assert anc_naive["naive_sd_average_suspected"] is True

    # Population SD (ddof=0) on total row when subgroups use sample SD (ddof=1):
    # Check with tightly rounded 3-decimal values so ddof=0 and ddof=1 intervals do not overlap
    sub_3d = [
        {"n": len(g), "mean": f"{statistics.fmean(g):.3f}", "sd": f"{statistics.stdev(g):.3f}"}
        for g in (g1, g2, g3)
    ]
    anc_pop = anchor_variance_check(
        sub_3d, len(pooled), f"{statistics.fmean(pooled):.3f}", f"{float(tot_psd):.3f}"
    )
    assert anc_pop["consistent"] is False

    # 2. Duplicate summary stats scanner (>= 3 identical multi-decimal (M, SD) tuples in table)
    dup_table = (
        "| Group | N | M | SD |\n"
        "| :--- | ---: | ---: | ---: |\n"
        "| Cohort A | 40 | 14.27 | 3.84 |\n"
        "| Cohort B | 42 | 14.27 | 3.84 |\n"
        "| Cohort C | 38 | 14.27 | 3.84 |\n"
        "| Cohort D | 41 | 16.05 | 4.12 |\n"
    )
    dup_finds = scan_duplicate_summary_tuples(dup_table)
    assert any(f["code"] == "FORENSICS_DUPLICATE_SUMMARY_STATS" for f in dup_finds)

    clean_table = (
        "| Group | N | M | SD |\n"
        "| :--- | ---: | ---: | ---: |\n"
        "| Cohort A | 40 | 14.27 | 3.84 |\n"
        "| Cohort B | 42 | 15.12 | 3.91 |\n"
        "| Cohort C | 38 | 13.85 | 3.52 |\n"
    )
    assert scan_duplicate_summary_tuples(clean_table) == []

    # 3. df <= N - 1 check
    bad_df_text = "In our cross-sectional sample of N = 30 adults, t(42) = 2.50, p = .016."
    df_audit_bad = audit_text(bad_df_text, checks=["statcheck", "df"])
    assert any(
        f["code"] == "DF_EXCEEDS_N_ADVISORY" and f["severity"] == "WARNING"
        for f in df_audit_bad["findings"]
    )

    ok_df_text = "In our cross-sectional sample of N = 30 adults, t(28) = 2.50, p = .019."
    df_audit_ok = audit_text(ok_df_text, checks=["statcheck", "df"])
    assert not any(f["code"] == "DF_EXCEEDS_N_ADVISORY" for f in df_audit_ok["findings"])


# ===========================================================================
# SECTION 3: Appraisal & GRADE Schemas + Deterministic Decision Tables
# ===========================================================================


def _make_domains(
    tool_domains: tuple[tuple[str, str, str, str], ...],
    judgments: list[str],
    *,
    category: str = "risk_of_bias",
) -> list[DomainJudgment]:
    return [
        DomainJudgment(
            domain_id=did,
            domain_name=label_en,
            category=category,  # type: ignore[arg-type]
            judgment=j,  # type: ignore[arg-type]
        )
        for (did, _slug, label_en, _label_tr), j in zip(tool_domains, judgments, strict=True)
    ]


def test_schemas_appraisal_direct_models_roundtrip_and_strict_validation() -> None:
    """Direct unit tests on `schemas.appraisal` models, serialization round-trip, and validation."""
    assert SCHEMA_VERSION == "2.0.0"
    assert len(ROB2_DOMAINS) == 5
    assert len(ROBINS_I_V2_DOMAINS) == 7
    assert len(QUADAS2_ROB_DOMAINS) == 4
    assert len(QUADAS2_APPLICABILITY_DOMAINS) == 3
    assert set(TOOL_DOMAINS.keys()) == {"rob2", "robins_i_v2", "quadas2", "inspect_sr"}
    assert set(TOOL_ALLOWED_JUDGMENTS.keys()) == {"rob2", "robins_i_v2", "quadas2", "inspect_sr"}
    assert len(GRADE_DOWNGRADE_DOMAINS) == 5
    assert len(GRADE_UPGRADE_DOMAINS) == 3
    assert GRADE_LEVEL_TO_SCORE["high"] == 4 and GRADE_SCORE_TO_LEVEL[1] == "very_low"

    # 1. StudyAppraisalRecord serialization round-trip + canonical domain ordering normalization
    rob2_doms_reversed = list(
        reversed(_make_domains(ROB2_DOMAINS, ["low", "some_concerns", "low", "low", "low"]))
    )
    rec = StudyAppraisalRecord(
        appraisal_id="apr-rob2-20261230-0001",
        source_id="src-trial-0001",
        study_label="Yilmaz 2025",
        tool="rob2",
        outcome="30-day mortality",
        domains=rob2_doms_reversed,
        computed_overall_judgment="some_concerns",
        overall_judgment="some_concerns",
        assessor_id="reviewer-a",
        assessor_kind="human",
    )
    assert [d.domain_id for d in rec.domains] == ["D1", "D2", "D3", "D4", "D5"]
    reloaded = StudyAppraisalRecord.model_validate_json(rec.model_dump_json())
    assert reloaded == rec

    # QUADAS-2 record with applicability domains (reversed input -> normalized A1..A3)
    q2_rec = StudyAppraisalRecord(
        appraisal_id="apr-q2-20261230-0002",
        source_id="src-diag-0002",
        tool="quadas2",
        domains=_make_domains(QUADAS2_ROB_DOMAINS, ["low", "unclear", "low", "low"]),
        applicability_domains=list(
            reversed(
                _make_domains(
                    QUADAS2_APPLICABILITY_DOMAINS,
                    ["low", "high", "low"],
                    category="applicability",
                )
            )
        ),
        computed_overall_judgment="unclear",
        overall_judgment="unclear",
        overall_applicability="high",
    )
    assert [a.domain_id for a in q2_rec.applicability_domains] == ["A1", "A2", "A3"]
    assert StudyAppraisalRecord.model_validate_json(q2_rec.model_dump_json()) == q2_rec

    # 2. GradeOutcomeCertainty & AppraisalSummary JSON round-trip
    grade_obj = evaluate_grade_certainty(
        outcome_name="All-cause mortality",
        study_design="rct",
        downgrades={"risk_of_bias": -1, "inconsistency": -1},
        n_studies=6,
        n_participants=1240,
        effect_summary="RR 0.78 (95% CI: 0.65-0.94)",
    )
    assert isinstance(grade_obj, GradeOutcomeCertainty)
    assert GradeOutcomeCertainty.model_validate_json(grade_obj.model_dump_json()) == grade_obj

    summary = AppraisalSummary(
        tool="rob2",
        total_records=2,
        unique_sources=2,
        source_ids=["src-trial-0001", "src-trial-0002"],
        tool_counts={"rob2": 2},
        overall_counts={"low": 1, "high": 1},
        overall_percentages={"low": 50.0, "high": 50.0},
        high_risk_share=0.5,
    )
    assert AppraisalSummary.model_validate_json(summary.model_dump_json()) == summary

    # 3. Strict validation rejections
    # Invalid judgment for RoB 2 ("serious" belongs to ROBINS-I v2)
    with pytest.raises(ValidationError):
        StudyAppraisalRecord(
            appraisal_id="apr-rob2-20261230-bad1",
            source_id="src-trial-0001",
            tool="rob2",
            domains=_make_domains(ROB2_DOMAINS, ["serious", "low", "low", "low", "low"]),
            computed_overall_judgment="high",
            overall_judgment="high",
        )

    # Duplicate domain_id rejected
    dup_doms = _make_domains(ROB2_DOMAINS, ["low"] * 5)
    dup_doms[4] = DomainJudgment(domain_id="D1", domain_name="Dup", judgment="low")
    with pytest.raises(ValidationError):
        StudyAppraisalRecord(
            appraisal_id="apr-rob2-20261230-bad2",
            source_id="src-trial-0001",
            tool="rob2",
            domains=dup_doms,
            computed_overall_judgment="low",
            overall_judgment="low",
        )

    # Override without rationale rejected
    with pytest.raises(ValidationError):
        StudyAppraisalRecord(
            appraisal_id="apr-rob2-20261230-bad3",
            source_id="src-trial-0001",
            tool="rob2",
            domains=_make_domains(ROB2_DOMAINS, ["low"] * 5),
            computed_overall_judgment="low",
            overall_judgment="high",
            override_rationale="   ",
        )

    # Applicability domains on non-QUADAS-2 tool rejected
    with pytest.raises(ValidationError):
        StudyAppraisalRecord(
            appraisal_id="apr-rob2-20261230-bad4",
            source_id="src-trial-0001",
            tool="rob2",
            domains=_make_domains(ROB2_DOMAINS, ["low"] * 5),
            applicability_domains=_make_domains(
                QUADAS2_APPLICABILITY_DOMAINS, ["low"] * 3, category="applicability"
            ),
            computed_overall_judgment="low",
            overall_judgment="low",
            overall_applicability="low",
        )

    # Extra unknown field forbidden
    with pytest.raises(ValidationError):
        DomainJudgment(
            domain_id="D1", domain_name="Randomization", judgment="low", extra_field=123  # type: ignore[call-arg]
        )

    # GradeDomainAssessment direction / sign violations
    with pytest.raises(ValidationError):
        GradeDomainAssessment(
            domain="inconsistency", direction="downgrade", adjustment=1, applied_adjustment=1
        )
    with pytest.raises(ValidationError):
        GradeDomainAssessment(
            domain="large_effect", direction="upgrade", adjustment=-1, applied_adjustment=-1
        )

    # GradeOutcomeCertainty score vs certainty mismatch rejected
    bad_grade_dict = grade_obj.model_dump()
    bad_grade_dict["final_certainty"] = "high"  # mismatches final_score == 2
    with pytest.raises(ValidationError):
        GradeOutcomeCertainty.model_validate(bad_grade_dict)


@pytest.mark.parametrize(
    ("judgments", "substantially_lower", "expected_overall", "expect_advisory"),
    [
        (["low", "low", "low", "low", "low"], False, "low", False),
        (["low", "some_concerns", "low", "low", "low"], False, "some_concerns", False),
        (["some_concerns", "low", "some_concerns", "low", "low"], False, "some_concerns", True),
        (["some_concerns", "low", "some_concerns", "low", "low"], True, "high", True),
        (["some_concerns"] * 5, True, "high", True),
        (["low", "low", "high", "low", "low"], False, "high", False),
        (["high", "some_concerns", "some_concerns", "low", "low"], False, "high", False),
    ],
)
def test_rob2_decision_table_rollup(
    judgments: list[str],
    substantially_lower: bool,
    expected_overall: str,
    expect_advisory: bool,
) -> None:
    """Verify Cochrane RoB 2 overall rollup decision table."""
    overall, advisories = compute_rob2_overall(
        judgments, substantially_lower_confidence=substantially_lower
    )
    assert overall == expected_overall
    assert bool(advisories) is expect_advisory


def test_rob2_signaling_trees_all_five_domains() -> None:
    """Verify Cochrane RoB 2 signaling question decision trees for all 5 domains D1..D5."""
    assert evaluate_rob2_domain_signaling("D1", {"1.1": "Y", "1.2": "Y", "1.3": "N"}) == "low"
    assert (
        evaluate_rob2_domain_signaling("D1", {"1.1": "Y", "1.2": "NI", "1.3": "N"})
        == "some_concerns"
    )
    assert evaluate_rob2_domain_signaling("D1", {"1.1": "Y", "1.2": "N", "1.3": "N"}) == "high"

    assert evaluate_rob2_domain_signaling("D2", {"2.1": "N", "2.2": "N", "2.6": "Y"}) == "low"
    assert (
        evaluate_rob2_domain_signaling("D2", {"2.1": "Y", "2.2": "Y", "2.3": "NI", "2.6": "Y"})
        == "some_concerns"
    )
    assert (
        evaluate_rob2_domain_signaling("D2", {"2.1": "N", "2.2": "N", "2.6": "N", "2.7": "Y"})
        == "high"
    )

    assert evaluate_rob2_domain_signaling("D3", {"3.1": "Y"}) == "low"
    assert (
        evaluate_rob2_domain_signaling("D3", {"3.1": "N", "3.2": "N", "3.3": "Y", "3.4": "N"})
        == "some_concerns"
    )
    assert (
        evaluate_rob2_domain_signaling("D3", {"3.1": "N", "3.2": "N", "3.3": "Y", "3.4": "Y"})
        == "high"
    )

    assert evaluate_rob2_domain_signaling("D4", {"4.1": "N", "4.2": "N", "4.3": "N"}) == "low"
    d4_sc = {"4.1": "N", "4.2": "N", "4.3": "Y", "4.4": "Y", "4.5": "N"}
    assert evaluate_rob2_domain_signaling("D4", d4_sc) == "some_concerns"
    assert evaluate_rob2_domain_signaling("D4", {"4.1": "Y"}) == "high"

    assert evaluate_rob2_domain_signaling("D5", {"5.1": "Y", "5.2": "N", "5.3": "N"}) == "low"
    assert (
        evaluate_rob2_domain_signaling("D5", {"5.1": "NI", "5.2": "N", "5.3": "N"})
        == "some_concerns"
    )
    assert evaluate_rob2_domain_signaling("D5", {"5.1": "Y", "5.2": "Y", "5.3": "N"}) == "high"


@pytest.mark.parametrize(
    ("judgments", "expected"),
    [
        (["low"] * 7, "low"),
        (["low", "moderate", "low", "low", "low", "low", "low"], "moderate"),
        (["low", "moderate", "no_information", "low", "low", "low", "low"], "no_information"),
        (["low", "moderate", "no_information", "serious", "low", "low", "low"], "serious"),
        (["low", "serious", "no_information", "critical", "moderate", "low", "low"], "critical"),
    ],
)
def test_robins_i_v2_and_quadas2_decision_tables(judgments: list[str], expected: str) -> None:
    """Verify ROBINS-I v2 (7 domains) precedence ladder & QUADAS-2 (4 RoB + 3 Applicability)."""
    assert compute_robins_i_v2_overall(judgments) == expected

    with pytest.raises(AppraisalError):
        compute_robins_i_v2_overall(["low"] * 6)  # wrong domain count

    # QUADAS-2 4 risk + 3 applicability decision table
    q2_cases = [
        (["low", "low", "low", "low"], ["low", "low", "low"], ("low", "low")),
        (["low", "unclear", "low", "low"], ["low", "low", "unclear"], ("unclear", "unclear")),
        (["low", "unclear", "high", "low"], ["low", "high", "unclear"], ("high", "high")),
        (["low", "low", "low", "low"], None, ("low", None)),
    ]
    for rob_j, app_j, exp_pair in q2_cases:
        assert compute_quadas2_overall(rob_j, app_j) == exp_pair

    # Payload builder splits mixed QUADAS-2 D1..D4 + A1..A3 cleanly
    q2_rec, _ = build_study_appraisal(
        {
            "source_id": "src-q2-001",
            "tool": "quadas2",
            "domains": {
                "D1": "low",
                "D2": "unclear",
                "D3": "low",
                "D4": "low",
                "A1": "low",
                "A2": "high",
                "A3": "low",
            },
        }
    )
    assert q2_rec.overall_judgment == "unclear"
    assert q2_rec.overall_applicability == "high"
    assert len(q2_rec.domains) == 4 and len(q2_rec.applicability_domains) == 3


def test_grade_decision_table_all_domains_suppression_and_bilingual_sof() -> None:
    """Verify GRADE 5-downgrade / 3-upgrade decision table, auto-seeding, and TR/EN SoF."""
    # 1. RCT baseline (high=4) across all 5 downgrade domains & floor clamp at very_low (1)
    g_high = evaluate_grade_certainty(outcome_name="Mortality", study_design="rct", n_studies=5)
    assert (g_high.starting_score, g_high.final_score, g_high.final_certainty) == (4, 4, "high")

    g_mod = evaluate_grade_certainty(
        outcome_name="Mortality", study_design="rct", downgrades={"indirectness": -1}
    )
    assert (g_mod.final_score, g_mod.final_certainty) == (3, "moderate")

    g_low = evaluate_grade_certainty(
        outcome_name="Mortality",
        study_design="rct",
        downgrades={"imprecision": -1, "publication_bias": -1},
    )
    assert (g_low.final_score, g_low.final_certainty) == (2, "low")

    g_clamped_floor = evaluate_grade_certainty(
        outcome_name="Mortality",
        study_design="rct",
        downgrades={
            "risk_of_bias": -2,
            "inconsistency": -2,
            "indirectness": -2,
            "imprecision": -2,
            "publication_bias": -2,
        },
    )
    assert g_clamped_floor.raw_score == -6
    assert (g_clamped_floor.final_score, g_clamped_floor.final_certainty) == (1, "very_low")

    # 2. Observational baseline (low=2) across all 3 upgrade domains + ceiling clamp at high (4)
    g_obs_up = evaluate_grade_certainty(
        outcome_name="TB incidence",
        study_design="observational",
        upgrades={"large_effect": 2, "dose_response": 1, "residual_confounding": 1},
    )
    assert g_obs_up.starting_score == 2
    assert g_obs_up.total_upgrade_applied == 4
    assert g_obs_up.raw_score == 6
    assert (g_obs_up.final_score, g_obs_up.final_certainty) == (4, "high")

    # 3. Upgrade suppression when any downgrade < 0 (unless allow_upgrade_with_downgrades=True)
    g_suppressed = evaluate_grade_certainty(
        outcome_name="TB incidence",
        study_design="observational",
        downgrades={"inconsistency": -1},
        upgrades={"large_effect": 2},
        allow_upgrade_with_downgrades=False,
    )
    assert g_suppressed.upgrades_suppressed is True
    assert g_suppressed.total_upgrade_applied == 0
    assert (g_suppressed.final_score, g_suppressed.final_certainty) == (1, "very_low")

    g_allowed = evaluate_grade_certainty(
        outcome_name="TB incidence",
        study_design="observational",
        downgrades={"inconsistency": -1},
        upgrades={"large_effect": 2},
        allow_upgrade_with_downgrades=True,
    )
    assert g_allowed.upgrades_suppressed is False
    assert g_allowed.total_upgrade_applied == 2
    assert (g_allowed.final_score, g_allowed.final_certainty) == (3, "moderate")

    # 4. Auto-seeding from BCG meta-analysis (I^2 = 92.2% >= 75% -> inconsistency = -2)
    bcg_meta = run_meta_analysis(BCG_COLDITZ_1994, measure="log_rr", estimator="reml")
    g_bcg_en = evaluate_grade_certainty(
        outcome_name="Tuberculosis infection (BCG vs control)",
        study_design="rct",
        meta_result=bcg_meta,
        locale="en",
    )
    inc_dom = next(d for d in g_bcg_en.downgrades if d.domain == "inconsistency")
    assert inc_dom.auto_seeded is True
    assert inc_dom.applied_adjustment == -2
    assert g_bcg_en.final_certainty == "low"

    # 5. Bilingual EN & TR Summary-of-Findings (SoF) Markdown rendering
    outcomes_all_levels = [g_high, g_mod, g_bcg_en, g_clamped_floor]
    sof_en = render_sof_markdown(
        outcomes_all_levels,
        locale="en",
        population="Adults at risk of TB",
        intervention="BCG vaccination",
        comparator="No vaccination",
    )
    assert "## Summary of Findings (GRADE)" in sof_en
    assert "| Outcome | Studies (Participants) | Design | Effect Estimate (95% CI) |" in sof_en
    assert "⊕⊕⊕⊕ High" in sof_en
    assert "⊕⊕⊕◯ Moderate" in sof_en
    assert "⊕⊕◯◯ Low" in sof_en
    assert "⊕◯◯◯ Very low" in sof_en
    assert "### Footnotes" in sof_en
    assert "**[a]**" in sof_en

    sof_tr = render_sof_markdown(
        outcomes_all_levels,
        locale="tr",
        population="Tüberküloz riski taşıyan erişkinler",
        intervention="BCG aşısı",
        comparator="Aşısız kontrol",
    )
    assert "## Bulgular Özeti Tablosu (GRADE)" in sof_tr
    assert "| Sonuç Ölçütü | Çalışma (Katılımcı) | Tasarım | Etki Tahmini (%95 GA) |" in sof_tr
    assert "⊕⊕⊕⊕ Yüksek" in sof_tr
    assert "⊕⊕⊕◯ Orta" in sof_tr
    assert "⊕⊕◯◯ Düşük" in sof_tr
    assert "⊕◯◯◯ Çok düşük" in sof_tr
    assert "### Dipnotlar" in sof_tr
    assert "- **Popülasyon:** Tüberküloz riski taşıyan erişkinler" in sof_tr
