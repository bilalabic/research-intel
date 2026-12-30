"""Comprehensive mathematical, property-fuzz, security & CLI tests for Wave 4B Advanced Forensics.

Covers:
- Clean-room MIT bounded seeded pure-NumPy SPRITE (Heathers et al. 2018)
- Carlisle-Stouffer RCT baseline randomization check (Carlisle 2017; Bolland et al.)
- PORT correlation-matrix positive-semidefiniteness (Weyl bound) & 3x3 Cauchy-Schwarz checks
- Markdown correlation-table & RCT Table 1 scanners with zero-FP verification
- CLI ``ri check stats-integrity`` integration (--checks, --input, --stdin, --strict)
- G4 POSIX backslash traversal & NTFS/UNC security hardening in ``export/meta_plots.py``
"""

from __future__ import annotations

import io
import json
import math
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from scipy import stats as scipy_stats

from research_intel.audit.forensics_extra import (
    CARLISLE_CORRELATION_CAVEAT,
    FORENSICS_CHECKS,
    CarlisleStoufferResult,
    PortMatrixResult,
    SpriteResult,
    audit_forensics_payload,
    carlisle_stouffer_check,
    port_matrix_check,
    scan_carlisle_stouffer_tables,
    scan_port_tables,
    sprite_check,
)
from research_intel.audit.stats_integrity import (
    VALID_CHECKS,
    audit_text,
    parse_pipe_tables,
    run_stats_integrity,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json, write_text_utf8
from research_intel.core.security import PathEscapeError
from research_intel.export.meta_analysis import run_meta_analysis
from research_intel.export.meta_plots import (
    _split_output_target,
    render_forest_plot,
    render_funnel_plot,
)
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
    assert dumped


# ---------------------------------------------------------------------------
# 1. Bounded Seeded Pure-NumPy SPRITE (Heathers et al. 2018)
# ---------------------------------------------------------------------------


def test_sprite_reproducibility_exactness_and_impossible_prechecks() -> None:
    # Deterministic reproducibility with identical seed
    r1 = sprite_check("3.40", "1.14", 20, 1, 5, max_solutions=5, seed=2209)
    r2 = sprite_check("3.40", "1.14", 20, 1, 5, max_solutions=5, seed=2209)
    assert isinstance(r1, SpriteResult)
    assert isinstance(r1, dict)
    assert r1.status == "feasible"
    assert r1["status"] == "feasible"
    assert r1.consistent is True
    assert r1.solutions == r2.solutions
    assert r1.solutions_found >= 1
    assert r1.solutions_found <= 5
    assert r1.skewness_range is not None and len(r1.skewness_range) == 2
    assert r1.kurtosis_range is not None and len(r1.kurtosis_range) == 2
    assert r1.bimodality_range is not None and len(r1.bimodality_range) == 2
    assert r1.boundary_pileup_range is not None and len(r1.boundary_pileup_range) == 2
    _assert_finite_json(r1)

    # Every reconstructed distribution MUST match bounds, length, rounded mean, and rounded SD
    for sol in r1.solutions:
        assert len(sol) == 20
        assert all(isinstance(v, int) and 1 <= v <= 5 for v in sol)
        assert f"{statistics.fmean(sol):.2f}" == "3.40"
        assert abs(statistics.stdev(sol) - 1.14) <= 0.005 + 1e-12

    # Exact edge cases: zero variance and max-variance bimodal extreme
    z_res = sprite_check("3.00", "0.00", 10, 1, 5)
    assert z_res.status == "feasible"
    assert z_res.solutions == [[3] * 10]
    _assert_finite_json(z_res)

    max_res = sprite_check("3.00", "2.11", 10, 1, 5)
    assert max_res.status == "feasible"
    assert [1, 1, 1, 1, 1, 5, 5, 5, 5, 5] in max_res.solutions

    # Immediate deterministic mathematical impossibilities (impossible_precheck)
    # 1. GRIM impossible: n=10 can only produce multiples of 0.10
    imp_grim = sprite_check("3.45", "0.50", 10, 1, 5)
    assert imp_grim.status == "impossible_precheck"
    assert imp_grim.consistent is False
    assert imp_grim.solutions == []
    assert imp_grim.restarts_run == 0

    # 2. Bhatia-Davis exceeded: n=100, M=4.80 on [1, 5] has max SD < 0.90
    imp_bd = sprite_check("4.80", "1.20", 100, 1, 5)
    assert imp_bd.status == "impossible_precheck"
    assert imp_bd.consistent is False
    assert imp_bd.restarts_run == 0

    # 3. Sub-minimum discrete variance: n=10, M=3.40 -> S=34 -> min SD = sqrt(2.4/9) = 0.5164
    imp_min = sprite_check("3.40", "0.10", 10, 1, 5)
    assert imp_min.status == "impossible_precheck"
    assert imp_min.consistent is False

    # 4. Mean outside bounds & negative SD
    assert sprite_check("5.30", "0.50", 20, 1, 5).status == "impossible_precheck"
    assert sprite_check("3.00", "-0.50", 20, 1, 5).status == "impossible_precheck"

    # 5. Small-n exact quadratic-form guards: n=2 and n=3 Eisenstein norm (C=4 impossible)
    assert sprite_check("3.00", "1.00", 2, 1, 5).status == "impossible_precheck"
    ok_n2 = sprite_check("3.00", "1.41", 2, 1, 5)
    assert ok_n2.status == "feasible"
    assert [2, 4] in ok_n2.solutions
    assert sprite_check("0.00", "1.41", 3, -5, 5).status == "impossible_precheck"

    # 6. Multi-item Likert (items=5) & negative symmetric scale [-3, 3] & ddof=0
    multi_ok = sprite_check("3.24", "0.75", 10, 1, 5, items=5)
    assert multi_ok.status == "feasible"
    for sol in multi_ok.solutions:
        assert abs(statistics.fmean(sol) - 3.24) <= 0.005 + 1e-12
        assert abs(statistics.stdev(sol) - 0.75) <= 0.005 + 1e-12
    assert sprite_check("3.23", "0.75", 10, 1, 5, items=5).status == "impossible_precheck"

    # Negative symmetric scale [-3, 3]: for n=20, M=-0.50 (S=-10), even C=66 -> SD=1.7918 -> 1.79,
    # while C=68 -> SD=1.8209 -> 1.82, so SD=1.80 is mathematically impossible by A-GRIMMER parity!
    neg_ok = sprite_check("-0.50", "1.79", 20, -3, 3)
    assert neg_ok.status == "feasible"
    assert sprite_check("-0.50", "1.80", 20, -3, 3).status == "impossible_precheck"
    pop_ok = sprite_check("3.00", "1.00", 10, 1, 5, ddof=0)
    assert pop_ok.status == "feasible"

    # 7. Rounding mode tie test: n=8, S=17 -> M=2.125 -> 2.13 (half_up) vs 2.12 (half_even/down)
    assert sprite_check("2.13", "0.83", 8, 1, 5, rounding="half_up").status == "feasible"
    assert (
        sprite_check("2.13", "0.83", 8, 1, 5, rounding="half_down").status
        == "impossible_precheck"
    )
    assert (
        sprite_check("2.13", "0.83", 8, 1, 5, rounding="half_even").status
        == "impossible_precheck"
    )
    assert sprite_check("2.12", "0.83", 8, 1, 5, rounding="half_even").status == "feasible"

    # 8. Bounded search budget exhaustion -> advisory "no_solution_found" (consistent=None)
    exhausted = sprite_check(
        "3.00", "1.40", 40, 1, 5, max_iterations=1, max_restarts=1, seed=2209
    )
    assert exhausted.status == "no_solution_found"
    assert exhausted.consistent is None
    assert exhausted.solutions == []
    _assert_finite_json(exhausted)

    # Validation errors
    with pytest.raises(ValueError):
        sprite_check("3.00", "1.00", True, 1, 5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        sprite_check("3.00", "1.00", 10, 5, 1)
    with pytest.raises(ValueError):
        sprite_check("3.00", "1.00", 10, 1.5, 5)
    with pytest.raises(ValueError):
        sprite_check("3.00", "1.00", 10, 1, 5, seed=-1)


def test_sprite_performance_sla_and_property_fuzz() -> None:
    # Warm up NumPy/SPRITE hot paths before timing SLA for n=100
    sprite_check("3.00", "1.00", 10, 1, 5, max_solutions=1, seed=2209)

    # Bounded < 500 ms SLA even for n=100 on both Likert [1, 5] and [0, 100]
    t0 = time.perf_counter()
    res_likert = sprite_check("3.37", "1.18", 100, 1, 5, max_solutions=5, seed=2209)
    dt_likert = time.perf_counter() - t0
    assert dt_likert < 0.5, f"SPRITE n=100 Likert took {dt_likert*1000:.1f} ms"
    assert res_likert.status == "feasible"
    assert res_likert.solutions_found >= 1

    t1 = time.perf_counter()
    res_wide = sprite_check("52.40", "18.75", 100, 0, 100, max_solutions=5, seed=2209)
    dt_wide = time.perf_counter() - t1
    assert dt_wide < 0.5, f"SPRITE n=100 wide took {dt_wide*1000:.1f} ms"
    assert res_wide.status == "feasible"
    assert res_wide.solutions_found >= 1

    # Seeded property fuzz: 80 true bounded integer samples must NEVER fail impossible_precheck
    rng = np.random.default_rng(20260401)
    scales = [(0, 1), (1, 5), (1, 7), (-3, 3), (0, 20)]
    for case_idx in range(80):
        lo, hi = scales[case_idx % len(scales)]
        items = 1 if case_idx % 4 != 3 else 3
        n = int(rng.integers(3, 65))
        raw = rng.integers(lo * items, hi * items + 1, size=n)
        scores = raw / float(items)
        m_str = f"{float(np.mean(scores)):.2f}"
        sd_str = f"{float(np.std(scores, ddof=1)):.2f}"
        res = sprite_check(m_str, sd_str, n, lo, hi, items=items, max_solutions=2, seed=2209)
        assert res.status != "impossible_precheck", (lo, hi, items, n, m_str, sd_str, res)
        assert res.status == "feasible", (lo, hi, items, n, m_str, sd_str, res)
        sol = res.solutions[0]
        assert len(sol) == n
        assert abs(statistics.fmean(sol) - float(m_str)) <= 0.005 + 1e-12
        assert abs(statistics.stdev(sol) - float(sd_str)) <= 0.005 + 1e-12
        _assert_finite_json(res)


def test_sprite_large_n_partial_subsample_never_false_impossible() -> None:
    """Large-N partial sum subsampling includes multiples of n and avoids false impossibility."""
    # Repro 1: exact constant multi-item distribution [10/3]*30000 -> M="3.33", SD="0.00", items=3
    # Grand sum S=300000 is an exact multiple of n=30000 inside [299250, 300150].
    res_const = sprite_check("3.33", "0.00", 30000, 1, 5, items=3, max_solutions=1, seed=2209)
    assert res_const.status == "feasible"
    assert res_const.consistent is True
    assert res_const.solutions_found == 1
    sol = res_const.solutions[0]
    assert len(sol) == 30000
    assert abs(statistics.fmean(sol) - 3.33) <= 0.005 + 1e-12
    assert abs(statistics.stdev(sol) - 0.00) <= 0.005 + 1e-12
    _assert_finite_json(res_const)

    # Repro 2: valid realizable distribution [1]*10000 + [5]*19999 + [3] -> M="3.7", SD="1.885638"
    # High SD precision on large N yields sparse feasible sums across [s_lo, s_hi] (span > 256).
    # Partial subsample MUST return advisory no_solution_found (consistent=None), not impossible!
    data = [1] * 10000 + [5] * 19999 + [3]
    assert f"{statistics.fmean(data):.1f}" == "3.7"
    assert f"{statistics.stdev(data):.6f}" == "1.885638"

    res_sparse = sprite_check("3.7", "1.885638", 30000, 1, 5)
    assert res_sparse.status == "no_solution_found"
    assert res_sparse.consistent is None
    assert res_sparse["precheck"].get("exhaustive_sum_search") is False
    _assert_finite_json(res_sparse)

    # Payload audit emits advisory FORENSICS_SPRITE_NO_SOLUTION (WARNING), never ERROR
    rep = audit_forensics_payload(
        {
            "sprite": {
                "label": "LargeNSparse",
                "mean": "3.7",
                "sd": "1.885638",
                "n": 30000,
                "scale_min": 1,
                "scale_max": 5,
            }
        }
    )
    assert len(rep["findings"]) == 1
    assert rep["findings"][0]["code"] == "FORENSICS_SPRITE_NO_SOLUTION"
    assert rep["findings"][0]["severity"] == "WARNING"


# ---------------------------------------------------------------------------
# 2. Carlisle-Stouffer RCT Baseline Randomization Check
# ---------------------------------------------------------------------------


def test_carlisle_stouffer_exact_math_tails_multigroup_and_clamping() -> None:
    # 1. Exact Stouffer Z and Fisher chi2 parity vs scipy.stats
    ps = [0.20, 0.45, 0.65, 0.80, 0.35]
    res = carlisle_stouffer_check(ps)
    assert isinstance(res, CarlisleStoufferResult)
    assert res.status == "consistent"
    assert res.consistent is True
    expected_z = sum(float(scipy_stats.norm.isf(p)) for p in ps) / math.sqrt(len(ps))
    expected_p = float(scipy_stats.norm.sf(expected_z))
    expected_chi2 = -2.0 * sum(math.log(p) for p in ps)
    expected_fp = float(scipy_stats.chi2.sf(expected_chi2, 2 * len(ps)))
    assert res.z_stouffer == pytest.approx(expected_z, abs=1e-12)
    assert res.p_stouffer == pytest.approx(expected_p, abs=1e-12)
    assert res.fisher_chi2 == pytest.approx(expected_chi2, abs=1e-12)
    assert res.fisher_p == pytest.approx(expected_fp, abs=1e-12)
    assert CARLISLE_CORRELATION_CAVEAT == res.caveat
    assert "correlated" in res.caveat.lower()
    _assert_finite_json(res)

    # 2. Fabricated overly balanced Table 1 -> too_similar (p_stouffer > 0.9999)
    sim_res = carlisle_stouffer_check([0.99, 0.98, 0.99, 0.97, 0.96, 0.98])
    assert sim_res.status == "too_similar"
    assert sim_res.consistent is False
    assert sim_res.p_stouffer > 0.9999
    assert sim_res.z_stouffer < -3.7

    # 3. Broken randomization -> too_different (p_stouffer < 0.0001)
    diff_res = carlisle_stouffer_check([0.001, 0.002, 0.0005, 0.003, 0.001])
    assert diff_res.status == "too_different"
    assert diff_res.consistent is False
    assert diff_res.p_stouffer < 0.0001
    assert diff_res.z_stouffer > 3.7

    # 4. Raw 2-arm group tuples -> suspiciously identical vs strongly divergent
    over_balanced_vars = [
        (50, "54.10", "8.20", 50, "54.11", "8.19"),
        (50, "26.40", "3.50", 50, "26.41", "3.51"),
        (50, "128.00", "14.20", 50, "128.02", "14.18"),
        (50, "74.50", "9.60", 50, "74.49", "9.61"),
        (50, "98.20", "12.40", 50, "98.21", "12.39"),
        (50, "4.85", "0.92", 50, "4.85", "0.91"),
    ]
    res_raw_sim = carlisle_stouffer_check(variables=over_balanced_vars, method="welch")
    assert res_raw_sim.status == "too_similar"
    assert res_raw_sim.p_stouffer > 0.9999

    divergent_vars = [
        {"name": "Age", "n1": 50, "m1": 58.0, "sd1": 8.0, "n2": 50, "m2": 50.0, "sd2": 8.0},
        {"name": "BMI", "n1": 50, "m1": 29.0, "sd1": 3.5, "n2": 50, "m2": 25.0, "sd2": 3.5},
        {"name": "SBP", "n1": 50, "m1": 140.0, "sd1": 14.0, "n2": 50, "m2": 124.0, "sd2": 14.0},
        {"name": "HR", "n1": 50, "m1": 82.0, "sd1": 9.0, "n2": 50, "m2": 72.0, "sd2": 9.0},
    ]
    res_raw_diff = carlisle_stouffer_check(variables=divergent_vars, method="student")
    assert res_raw_diff.status == "too_different"
    assert res_raw_diff.p_stouffer < 0.0001

    # 5. Multi-group (3 arms) Student ANOVA parity vs scipy.stats.f_oneway
    rng = np.random.default_rng(20260402)
    g1 = rng.normal(50.0, 10.0, size=35)
    g2 = rng.normal(51.0, 10.0, size=35)
    g3 = rng.normal(49.5, 10.0, size=35)
    p_scipy_1 = float(scipy_stats.f_oneway(g1, g2, g3).pvalue)
    h1 = rng.normal(25.0, 4.0, size=35)
    h2 = rng.normal(25.4, 4.0, size=35)
    h3 = rng.normal(24.7, 4.0, size=35)
    p_scipy_2 = float(scipy_stats.f_oneway(h1, h2, h3).pvalue)
    multi_res = carlisle_stouffer_check(
        variables=[
            {
                "name": "Age",
                "groups": [
                    {"n": len(g1), "mean": float(g1.mean()), "sd": float(g1.std(ddof=1))},
                    {"n": len(g2), "mean": float(g2.mean()), "sd": float(g2.std(ddof=1))},
                    {"n": len(g3), "mean": float(g3.mean()), "sd": float(g3.std(ddof=1))},
                ],
            },
            {
                "name": "BMI",
                "groups": [
                    {"n": len(h1), "mean": float(h1.mean()), "sd": float(h1.std(ddof=1))},
                    {"n": len(h2), "mean": float(h2.mean()), "sd": float(h2.std(ddof=1))},
                    {"n": len(h3), "mean": float(h3.mean()), "sd": float(h3.std(ddof=1))},
                ],
            },
        ],
        method="student",
    )
    assert multi_res.p_values[0] == pytest.approx(p_scipy_1, abs=1e-10)
    assert multi_res.p_values[1] == pytest.approx(p_scipy_2, abs=1e-10)
    assert multi_res.status == "consistent"

    # Also test 3-arm Welch ANOVA (runs cleanly with finite outputs)
    multi_welch = carlisle_stouffer_check(
        variables=[
            {
                "name": "V1",
                "groups": [
                    {"n": 30, "mean": 10.0, "sd": 2.0},
                    {"n": 30, "mean": 10.1, "sd": 5.0},
                    {"n": 30, "mean": 9.9, "sd": 3.0},
                ],
            },
            {
                "name": "V2",
                "groups": [
                    {"n": 30, "mean": 20.0, "sd": 4.0},
                    {"n": 30, "mean": 20.2, "sd": 4.2},
                    {"n": 30, "mean": 19.8, "sd": 3.9},
                ],
            },
        ],
        method="welch",
    )
    assert multi_welch.status == "consistent"
    _assert_finite_json(multi_welch)

    # 6. Extreme-tail clamping (0.0 and 1.0) -> finite JSON, exact symmetry
    clamp_res = carlisle_stouffer_check([0.0, 1.0, 0.5])
    assert clamp_res["clamped_count"] == 2
    assert clamp_res.z_stouffer == pytest.approx(0.0, abs=1e-9)
    assert clamp_res.p_stouffer == pytest.approx(0.5, abs=1e-9)
    _assert_finite_json(clamp_res)

    # 7. Custom sensitivity thresholds (0.01 / 0.99)
    sens = carlisle_stouffer_check(
        [0.92, 0.90, 0.91, 0.89], low_threshold=0.01, high_threshold=0.99
    )
    assert sens.status == "too_similar"

    # 8. Input validation errors
    with pytest.raises(ValueError):
        carlisle_stouffer_check([0.5])
    with pytest.raises(ValueError):
        carlisle_stouffer_check([0.5, 1.2])
    with pytest.raises(ValueError):
        carlisle_stouffer_check([0.5, True])
    with pytest.raises(ValueError):
        carlisle_stouffer_check(p_values=[0.5, 0.5], variables=[(10, 1, 1, 10, 1, 1)] * 2)


# ---------------------------------------------------------------------------
# 3. PORT Correlation-Matrix PSD Check & Markdown Table Scanner
# ---------------------------------------------------------------------------


def test_port_matrix_psd_triangle_higher_order_asymmetry_and_bounds() -> None:
    # 1. Valid 3x3 correlation matrix (full & lower-triangular with reliability on diagonal)
    valid_full = [[1.0, 0.5, 0.3], [0.5, 1.0, 0.4], [0.3, 0.4, 1.0]]
    r_ok = port_matrix_check(valid_full, labels=["A", "B", "C"])
    assert isinstance(r_ok, PortMatrixResult)
    assert r_ok.status == "consistent"
    assert r_ok.consistent is True
    assert r_ok.is_psd is True
    assert r_ok.min_eigenvalue is not None and r_ok.min_eigenvalue > 0.0
    assert r_ok.triangle_violations == []
    _assert_finite_json(r_ok)

    valid_lower_apa = [
        ["(.84)", None, None],
        [".52**", "(.88)", None],
        [".48**", ".61**", "(.91)"],
    ]
    r_apa = port_matrix_check(valid_lower_apa)
    assert r_apa.status == "consistent"
    assert r_apa.is_psd is True

    # 2. Classic 3x3 Cauchy-Schwarz triangle & PSD violation: r12=0.9, r13=0.9, r23=-0.5
    bad_tri = [
        ["1.00", "0.90", "0.90"],
        ["0.90", "1.00", "-0.50"],
        ["0.90", "-0.50", "1.00"],
    ]
    r_tri = port_matrix_check(bad_tri, labels=["X1", "X2", "X3"])
    assert r_tri.status == "non_psd"
    assert r_tri.consistent is False
    assert r_tri.is_psd is False
    assert r_tri.min_eigenvalue is not None and r_tri.min_eigenvalue < -0.40
    assert len(r_tri.triangle_violations) == 1
    assert r_tri.triangle_violations[0]["triple"] == ["X1", "X2", "X3"]

    # 3. Higher-order 4x4 non-PSD where EVERY 3x3 triangle passes! (all off-diag = -0.40)
    # 3x3 eigenvalues: 1 + 2*(-0.4) = +0.20 > 0; 4x4 min eigenvalue: 1 + 3*(-0.4) = -0.20 < 0!
    mat_4x4 = [[1.0 if i == j else -0.40 for j in range(4)] for i in range(4)]
    r_4 = port_matrix_check(mat_4x4)
    assert r_4.triangle_violations == []
    assert r_4.is_psd is False
    assert r_4.min_eigenvalue == pytest.approx(-0.20, abs=1e-9)
    assert r_4.status == "non_psd"
    assert r_4.consistent is False

    # 4. Asymmetric contradiction (valid PSD after averaging, still flagged asymmetric)
    asym = [
        ["1.00", "0.50", "0.30"],
        ["0.80", "1.00", "0.40"],
        ["0.30", "0.40", "1.00"],
    ]
    r_asym = port_matrix_check(asym)
    assert r_asym.status == "asymmetric"
    assert r_asym.consistent is False
    assert len(r_asym.asymmetry_violations) == 1
    assert r_asym.asymmetry_violations[0]["upper"] == pytest.approx(0.50)
    assert r_asym.asymmetry_violations[0]["lower"] == pytest.approx(0.80)

    # 5. Diagonal != 1.0 and |r| > 1.0 -> impossible
    bad_diag = [[0.85, 0.2], [0.2, 1.0]]
    r_diag = port_matrix_check(bad_diag)
    assert r_diag.status == "impossible"
    assert len(r_diag.diagonal_violations) == 1

    bad_oob = [[1.0, 1.15], [1.15, 1.0]]
    r_oob = port_matrix_check(bad_oob)
    assert r_oob.status == "impossible"
    assert len(r_oob.out_of_bounds_violations) == 1

    # 6. Validation errors
    with pytest.raises(ValueError):
        port_matrix_check([[1.0]])
    with pytest.raises(ValueError):
        port_matrix_check([[1.0, 0.2], [0.2]])
    with pytest.raises(ValueError):
        port_matrix_check([[1.0, True], [0.2, 1.0]])


def test_port_weyl_rounding_bound_zero_false_positives_fuzz() -> None:
    """200 random true correlation matrices (incl. rank-deficient) rounded to 2/3 dec -> 0 FPs."""
    rng = np.random.default_rng(20260403)
    for idx in range(200):
        k = int(rng.integers(3, 10))
        if idx % 3 == 0:
            # Rank-deficient collinear matrix: true lambda_min == 0.0 (worst case for rounding!)
            n_obs = max(2, k - 2)
        else:
            n_obs = k + int(rng.integers(3, 40))
        x = rng.normal(size=(n_obs + 1, k))
        # Ensure non-zero variance in every column
        x += rng.normal(scale=1e-3, size=x.shape) * (np.std(x, axis=0) == 0)
        corr = np.corrcoef(x, rowvar=False)
        dec = 2 if idx % 2 == 0 else 3
        str_mat = [
            ["1.00" if i == j else f"{float(corr[i, j]):.{dec}f}" for j in range(k)]
            for i in range(k)
        ]
        res = port_matrix_check(str_mat)
        assert res.status == "consistent", (idx, k, dec, res.min_eigenvalue, res.weyl_bound, res)
        assert res.is_psd is True
        assert res.triangle_violations == []


def test_markdown_port_and_carlisle_scanners_and_zero_fp_on_non_corr_tables() -> None:
    # 1. APA lower-triangular correlation table with M/SD + Turkish decimal comma non-PSD table
    md_corr = (
        "Table 2. Descriptive statistics and Pearson correlations.\n\n"
        "| Variable | M | SD | 1 | 2 | 3 |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: |\n"
        "| 1. Anxiety | 12.40 | 3.10 | 1.00 | | |\n"
        "| 2. Depression | 10.20 | 2.80 | .90** | 1.00 | |\n"
        "| 3. Stress | 14.10 | 3.50 | .90** | -.50* | 1.00 |\n\n"
        "Tablo 3. Değişkenler arası korelasyon matrisi (pairwise deletion).\n\n"
        "| Değişken | X1 | X2 | X3 |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| X1 | 1,00 | 0,90 | 0,90 |\n"
        "| X2 | 0,90 | 1,00 | -0,50 |\n"
        "| X3 | 0,90 | -0,50 | 1,00 |\n\n"
        # Non-correlation tables that MUST NEVER false-positive:
        "| Model | Accuracy | Precision | Recall |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| M1 | 0.92 | 0.91 | 0.93 |\n"
        "| M2 | 0.88 | 0.87 | 0.89 |\n"
        "| M3 | 0.85 | 0.84 | 0.86 |\n\n"
        "Pairwise post-hoc p-value matrix.\n\n"
        "| Group | G1 | G2 | G3 |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| G1 | — | 0.90 | 0.90 |\n"
        "| G2 | 0.90 | — | 0.01 |\n"
        "| G3 | 0.90 | 0.01 | — |\n\n"
        "| Item | A | B | C |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| A | 10 | 2 | 1 |\n"
        "| B | 2 | 15 | 3 |\n"
        "| C | 1 | 3 | 12 |\n"
    )
    tbls = parse_pipe_tables(md_corr)
    findings, checked = scan_port_tables(tbls, lang="en")
    # Only the 2 true correlation tables should be checked!
    assert checked == 2
    assert len(findings) == 2
    assert findings[0]["code"] == "FORENSICS_PORT_NON_PSD"
    assert findings[0]["severity"] == "ERROR"
    # Second table explicitly mentions pairwise deletion -> downgraded to WARNING
    assert findings[1]["code"] == "FORENSICS_PORT_NON_PSD"
    assert findings[1]["severity"] == "WARNING"
    assert findings[1]["details"]["pairwise_deletion_noted"] is True

    # 2. RCT Baseline Table 1 scanner (over-balanced arms -> WARNING)
    md_rct = (
        "Table 1. Baseline characteristics of randomized participants.\n\n"
        "| Variable | Control (n = 50) | Intervention (n = 50) |\n"
        "| --- | ---: | ---: |\n"
        "| Age (years) | 54.10 ± 8.20 | 54.11 ± 8.19 |\n"
        "| BMI | 26.40 ± 3.50 | 26.41 ± 3.51 |\n"
        "| SBP (mmHg) | 128.00 ± 14.20 | 128.02 ± 14.18 |\n"
        "| Heart rate | 74.50 ± 9.60 | 74.49 ± 9.61 |\n"
        "| Glucose | 98.20 ± 12.40 | 98.21 ± 12.39 |\n"
        "| HbA1c | 4.85 ± 0.92 | 4.85 ± 0.91 |\n"
    )
    cs_f, cs_n = scan_carlisle_stouffer_tables(parse_pipe_tables(md_rct), lang="en")
    assert cs_n == 1
    assert len(cs_f) == 1
    assert cs_f[0]["code"] == "FORENSICS_CARLISLE_TOO_SIMILAR"
    assert cs_f[0]["severity"] == "WARNING"
    assert "Caveat:" in cs_f[0]["message"]


def test_zero_false_positives_on_repo_markdown_files() -> None:
    """New Wave 4B checks (sprite, carlisle_stouffer, port) must have 0 FPs on repo docs."""
    repo_root = Path(__file__).resolve().parents[1]
    candidates = [repo_root / "AGENTS.md", repo_root / "README.md"]
    skills_dir = repo_root / ".agents" / "skills"
    if skills_dir.is_dir():
        candidates.extend(sorted(skills_dir.glob("*/SKILL.md"))[:16])
    for md_path in candidates:
        if not md_path.is_file():
            continue
        rep = audit_text(
            md_path.read_text(encoding="utf-8"),
            doc=md_path.name,
            checks=["sprite", "carlisle_stouffer", "port"],
        )
        assert rep["findings"] == [], (md_path.name, rep["findings"])


# ---------------------------------------------------------------------------
# 4. End-to-End audit_text, run_stats_integrity & CLI Integration
# ---------------------------------------------------------------------------


def test_cli_stats_integrity_wave4b_checks_input_and_stdin(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for chk in ("sprite", "carlisle_stouffer", "port"):
        assert chk in FORENSICS_CHECKS
        assert chk in VALID_CHECKS

    # 1. Markdown document combining PORT (ERROR), Carlisle-Stouffer (WARNING), SPRITE (ERROR)
    doc = tmp_path / "adv_forensics.md"
    write_text_utf8(
        doc,
        "# Results\n\n"
        "Participants (n = 10) rated satisfaction M = 3.45, SD = 0.50.\n\n"
        "Table 1. Baseline characteristics of randomized groups.\n\n"
        "| Variable | Control (n = 50) | Treatment (n = 50) |\n"
        "| --- | ---: | ---: |\n"
        "| Age | 54.10 ± 8.20 | 54.11 ± 8.19 |\n"
        "| BMI | 26.40 ± 3.50 | 26.41 ± 3.51 |\n"
        "| SBP | 128.00 ± 14.20 | 128.02 ± 14.18 |\n"
        "| DBP | 78.00 ± 9.10 | 78.01 ± 9.11 |\n"
        "| HR | 74.50 ± 9.60 | 74.49 ± 9.61 |\n"
        "| HbA1c | 4.85 ± 0.92 | 4.85 ± 0.91 |\n\n"
        "Table 2. Correlation matrix.\n\n"
        "| Variable | 1 | 2 | 3 |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| 1. A | 1.00 | | |\n"
        "| 2. B | 0.90 | 1.00 | |\n"
        "| 3. C | 0.90 | -0.50 | 1.00 |\n",
    )
    code_doc, env_doc = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--docs",
            str(doc),
            "--checks",
            "sprite,carlisle_stouffer,port",
            "--scale-min",
            "1",
            "--scale-max",
            "5",
            "--no-claims",
            "--json",
        ],
    )
    assert code_doc == int(ExitCode.GATE_BLOCKED)
    assert env_doc["ok"] is False
    err_codes = {e["code"] for e in env_doc["errors"]}
    warn_codes = {w["code"] for w in env_doc["warnings"]}
    assert "FORENSICS_SPRITE_IMPOSSIBLE" in err_codes
    assert "FORENSICS_PORT_NON_PSD" in err_codes
    assert "FORENSICS_CARLISLE_TOO_SIMILAR" in warn_codes
    summary = env_doc["data"]["summary"]
    assert summary["sprite_checked"] == 1
    assert summary["carlisle_stouffer_checked"] == 1
    assert summary["port_checked"] == 1

    # 2. Direct JSON payload via --input FILE (all passing -> ExitCode.OK)
    clean_payload = {
        "sprite": [
            {
                "label": "LikertOK",
                "mean": "3.40",
                "sd": "1.14",
                "n": 20,
                "scale_min": 1,
                "scale_max": 5,
            }
        ],
        "carlisle_stouffer": [
            {"label": "Table1OK", "p_values": [0.22, 0.51, 0.74, 0.38, 0.61]}
        ],
        "port": [
            {
                "label": "CorrOK",
                "labels": ["X1", "X2", "X3"],
                "matrix": [
                    ["1.00", "0.40", "0.30"],
                    ["0.40", "1.00", "0.25"],
                    ["0.30", "0.25", "1.00"],
                ],
            }
        ],
    }
    in_ok = tmp_path / "forensics_ok.json"
    write_json(in_ok, clean_payload)
    code_ok, env_ok = _run_cli_json(
        capsys,
        ["check", "stats-integrity", "--input", str(in_ok), "--no-claims", "--strict", "--json"],
    )
    assert code_ok == int(ExitCode.OK), env_ok
    assert env_ok["ok"] is True
    assert env_ok["data"]["summary"]["sprite_checked"] == 1
    assert env_ok["data"]["summary"]["carlisle_stouffer_checked"] == 1
    assert env_ok["data"]["summary"]["port_checked"] == 1
    assert env_ok["data"]["forensics_results"]["sprite"][0]["status"] == "feasible"
    assert env_ok["data"]["forensics_results"]["carlisle_stouffer"][0]["status"] == "consistent"
    assert env_ok["data"]["forensics_results"]["port"][0]["status"] == "consistent"

    # 3. Direct JSON payload via --stdin: Carlisle warning passes non-strict (0), fails --strict (4)
    warn_payload = {
        "carlisle_stouffer": {
            "label": "FabricatedTable1",
            "p_values": [0.99, 0.98, 0.99, 0.97, 0.96, 0.98],
        },
        "sprite": {
            "label": "BudgetExhausted",
            "mean": "3.00",
            "sd": "1.40",
            "n": 40,
            "scale_min": 1,
            "scale_max": 5,
            "max_iterations": 1,
            "max_restarts": 1,
        },
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(warn_payload)))
    code_w0, env_w0 = _run_cli_json(
        capsys, ["check", "stats-integrity", "--stdin", "--no-claims", "--json"]
    )
    assert code_w0 == int(ExitCode.OK)
    assert {w["code"] for w in env_w0["warnings"]} == {
        "FORENSICS_CARLISLE_TOO_SIMILAR",
        "FORENSICS_SPRITE_NO_SOLUTION",
    }

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(warn_payload)))
    code_w4, env_w4 = _run_cli_json(
        capsys, ["check", "stats-integrity", "--stdin", "--no-claims", "--strict", "--json"]
    )
    assert code_w4 == int(ExitCode.GATE_BLOCKED)
    assert {e["code"] for e in env_w4["errors"]} == {
        "FORENSICS_CARLISLE_TOO_SIMILAR",
        "FORENSICS_SPRITE_NO_SOLUTION",
    }

    # 4. Human-mode rendering shows new counters cleanly
    code_human = cli_main(["check", "stats-integrity", "--input", str(in_ok), "--no-claims"])
    human_out = capsys.readouterr().out
    assert code_human == int(ExitCode.OK)
    assert "sprite_checked" in human_out
    assert "carlisle_stouffer_checked" in human_out
    assert "port_checked" in human_out

    # 5. Usage errors: invalid payload & --input + --stdin conflict -> ExitCode.USAGE_ERROR (2)
    bad_in = tmp_path / "bad_payload.json"
    write_json(bad_in, {"unknown_section": []})
    code_u1, env_u1 = _run_cli_json(
        capsys, ["check", "stats-integrity", "--input", str(bad_in), "--no-claims", "--json"]
    )
    assert code_u1 == int(ExitCode.USAGE_ERROR)
    assert env_u1["ok"] is False

    code_u2, env_u2 = _run_cli_json(
        capsys,
        ["check", "stats-integrity", "--input", str(in_ok), "--stdin", "--no-claims", "--json"],
    )
    assert code_u2 == int(ExitCode.USAGE_ERROR)
    assert env_u2["ok"] is False

    # 6. Direct Python API run_stats_integrity(forensics_input=dict) without docs/workspace
    direct = run_stats_integrity(
        forensics_input={
            "port": {
                "label": "Bad4x4",
                "matrix": [[1.0 if i == j else -0.4 for j in range(4)] for i in range(4)],
            }
        }
    )
    assert direct["ok"] is False
    assert direct["exit_code"] == int(ExitCode.GATE_BLOCKED)
    assert direct["findings"][0]["code"] == "FORENSICS_PORT_NON_PSD"


# ---------------------------------------------------------------------------
# 5. G4 Security Regression: meta_plots.py POSIX Backslash Traversal Fix
# ---------------------------------------------------------------------------


def test_g4_meta_plots_blocks_posix_backslash_traversal_and_unsafe_paths(
    tmp_path: Path,
) -> None:
    # Exact G4 regression vector: a\..\b/c.png MUST raise PathEscapeError on POSIX & Windows!
    unsafe_targets = [
        r"a\..\b/c.png",
        r"..\outside.png",
        r"subdir\..\..\escape.png",
        r"\\server\share\forest.png",
        "//server/share/forest.png",
        "C:relative/forest.png",
        "dir/file\x00name.png",
        str(tmp_path / "CON.png"),
        str(tmp_path / "NUL"),
        str(tmp_path / "aux.svg"),
        str(tmp_path / "fig:ads.png"),
        str(tmp_path / "bad_trailing."),
        str(tmp_path / ".."),
        "   ",
    ]
    if sys.platform != "win32":
        unsafe_targets.extend([r"a\b\c.png", r"\etc\passwd.png"])
    for bad in unsafe_targets:
        with pytest.raises(PathEscapeError, match="."):
            _split_output_target(bad, default_stem="forest_plot")

    # End-to-end render_forest_plot & render_funnel_plot reject a\..\b/c.png fail-closed
    meta_res = run_meta_analysis(
        [
            {"study_id": "S1", "yi": 0.20, "vi": 0.04},
            {"study_id": "S2", "yi": 0.55, "vi": 0.06},
            {"study_id": "S3", "yi": 0.85, "vi": 0.09},
        ]
    )
    with pytest.raises(PathEscapeError):
        render_forest_plot(meta_res, r"a\..\b/c.png")
    with pytest.raises(PathEscapeError):
        render_funnel_plot(meta_res, r"a\..\b/c.png")

    # Valid POSIX paths still work cleanly
    ok_forest = render_forest_plot(meta_res, tmp_path / "safe_forest.png")
    assert Path(ok_forest["paths"]["png"]).is_file()
    ok_dir, ok_stem = _split_output_target(tmp_path / "nested" / "plot.svg", default_stem="f")
    assert ok_dir == tmp_path / "nested"
    assert ok_stem == "plot"
