"""Comprehensive unit, fuzz, performance & CLI tests for Wave 3 Forensic Metascience Expansion.

Covers backlog items R23-054 and R23-058:
- DEBIT binary {0, 1} mean/SD consistency (Heathers & Brown 2019)
- Bhatia-Davis finite-n range-bound SD (Bhatia & Davis 2000)
- Group summary t-recalculation (Student & Welch) + SD-vs-SE confusion probe
- ANCHOR pooled subgroup variance decomposition (ANOVA identity)
- Curated precision-whitelisted Cabanac et al. (2021) tortured phrases trie scanner
- Duplicate multi-decimal (M, SD) summary-stat tuple scanner in Markdown tables
- Full audit_text / run_stats_integrity / CLI integration & zero-FP verification
"""

from __future__ import annotations

import json
import math
import random
import statistics
import time
from pathlib import Path
from typing import Any

import pytest
from scipy import stats as scipy_stats

from research_intel.audit.forensics_extra import (
    FORENSICS_CHECKS,
    TORTURED_PHRASES_LEXICON,
    anchor_variance_check,
    bhatia_davis_check,
    debit_check,
    group_t_recalc_check,
    scan_duplicate_summary_tuples,
    scan_tortured_phrases,
)
from research_intel.audit.stats_integrity import (
    VALID_CHECKS,
    audit_text,
    run_stats_integrity,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_text_utf8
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


# ---------------------------------------------------------------------------
# 1. DEBIT (Heathers & Brown 2019)
# ---------------------------------------------------------------------------


def test_debit_exact_cases_rounding_and_population_probe() -> None:
    # Classic Heathers & Brown (2019): n=10, k=5 -> M=0.50, sample SD=sqrt(25/90)=0.5270 -> 0.53
    ok_res = debit_check("0.50", "0.53", 10)
    assert ok_res["status"] == "consistent"
    assert ok_res["consistent"] is True
    assert ok_res["k_candidates"] == [5]

    # Population SD trap: n=10, k=5 -> pop SD = sqrt(25/100) = 0.50, sample SD cannot be 0.50!
    pop_res = debit_check("0.50", "0.50", 10)
    assert pop_res["status"] == "population_sd_suspected"
    assert pop_res["consistent"] is False
    assert pop_res["population_k_candidates"] == [5]

    # With probe_population=False it reports plain inconsistent
    no_probe = debit_check("0.50", "0.50", 10, probe_population=False)
    assert no_probe["status"] == "inconsistent"
    assert no_probe["consistent"] is False

    # Impossible SD for both ddof=1 and ddof=0
    bad_sd = debit_check("0.50", "0.25", 100)
    assert bad_sd["status"] == "inconsistent"
    assert bad_sd["consistent"] is False
    assert bad_sd["mean_possible"] is True

    # Impossible binary mean (n=20 can only produce multiples of 0.05)
    bad_m = debit_check("0.43", "0.51", 20)
    assert bad_m["status"] == "inconsistent"
    assert bad_m["consistent"] is False
    assert bad_m["mean_possible"] is False

    # Boundary binary means 0.00 and 1.00
    assert debit_check("0.00", "0.00", 20)["status"] == "consistent"
    assert debit_check("1.00", "0.00", 20)["status"] == "consistent"
    assert debit_check("0.00", "0.22", 20)["status"] == "inconsistent"
    # Large n=300: k=1 -> M=0.0033 -> "0.00", sample SD=1/sqrt(300)=0.0577 -> "0.06"
    assert debit_check("0.00", "0.06", 300)["status"] == "consistent"

    # Rounding modes on exact mean tie: n=8, k=1 -> M=0.125, sample SD=sqrt(7/56)=0.3536 -> 0.35
    assert debit_check("0.13", "0.35", 8, rounding="half_up")["consistent"] is True
    assert debit_check("0.13", "0.35", 8, rounding="half_down")["consistent"] is False
    assert debit_check("0.13", "0.35", 8, rounding="half_even")["consistent"] is False
    assert debit_check("0.12", "0.35", 8, rounding="half_even")["consistent"] is True
    assert debit_check("0.13", "0.35", 8, rounding="up_or_down")["consistent"] is True

    # Exact SD upper tie: n=16, k=8, ddof=0 -> sigma = 0.5 exact
    assert debit_check("0.5", "0", 16, ddof=0, rounding="half_up")["consistent"] is False
    assert debit_check("0.5", "0", 16, ddof=0, rounding="half_down")["consistent"] is True
    assert debit_check("0.5", "0", 16, ddof=0, rounding="half_even")["consistent"] is True

    # Turkish decimal comma input
    assert debit_check("0,50", "0,53", 10)["status"] == "consistent"

    # Impossible / not_applicable / validation errors
    assert debit_check("-0.10", "0.30", 20)["status"] == "impossible"
    assert debit_check("1.05", "0.30", 20)["status"] == "impossible"
    assert debit_check("0.50", "-0.10", 20)["status"] == "impossible"
    assert debit_check("0.00", "0.00", 1, ddof=1)["status"] == "not_applicable"
    assert debit_check("0.00", "0.00", 1, ddof=0)["status"] == "consistent"
    with pytest.raises(ValueError):
        debit_check("0.50", "0.50", True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        debit_check("0.50", "0.50", 0)
    with pytest.raises(ValueError):
        debit_check("0.50", "0.50", 10, ddof=2)


def test_debit_large_n_o1_and_random_fuzz() -> None:
    t0 = time.perf_counter()
    res_ok = debit_check("0.35", "0.48", 1_000_000)
    res_bad = debit_check("0.35", "0.20", 1_000_000)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5
    assert res_ok["status"] == "consistent"
    assert res_bad["status"] == "inconsistent"

    # Randomized fuzz: every true binary sample must ALWAYS pass DEBIT
    rng = random.Random(20260301)
    for _ in range(120):
        n = rng.randint(2, 600)
        k = rng.randint(0, n)
        mu = k / n
        sd = math.sqrt((k * (n - k)) / (n * (n - 1)))
        d = rng.choice((2, 3))
        res = debit_check(f"{mu:.{d}f}", f"{sd:.{d}f}", n)
        assert res["status"] == "consistent", (n, k, mu, sd, d, res)


# ---------------------------------------------------------------------------
# 2. Bhatia-Davis Range-Bound SD
# ---------------------------------------------------------------------------


def test_bhatia_davis_exact_finite_n_and_edge_cases() -> None:
    # 1-5 Likert, N=100, M=4.80 -> max SD ~ 0.886; SD=1.20 is impossible!
    bad = bhatia_davis_check("4.80", "1.20", 100, 1, 5)
    assert bad["status"] == "inconsistent"
    assert bad["consistent"] is False
    assert bad["sd_max_exact"] is not None and bad["sd_max_exact"] < 0.90

    # Valid SD on 1-5 Likert
    ok = bhatia_davis_check("3.00", "2.02", 50, 1, 5)
    assert ok["status"] == "consistent"
    bad_mid = bhatia_davis_check("3.00", "2.10", 50, 1, 5)
    assert bad_mid["status"] == "inconsistent"

    # Tight finite-n extreme-point bound beats continuous Bhatia-Davis at small odd n:
    # n=3 on [1, 5], M=3.00 -> max continuous BD = sqrt(6) = 2.4495, exact finite-n = 2.00!
    tight_ok = bhatia_davis_check("3.00", "2.00", 3, 1, 5)
    tight_bad = bhatia_davis_check("3.00", "2.30", 3, 1, 5)
    assert tight_ok["status"] == "consistent"
    assert tight_bad["status"] == "inconsistent"
    assert tight_bad["sd_max_exact"] < 2.05
    assert tight_bad["sd_max_continuous"] > 2.40

    # Boundary mean M=5.00 on [1, 5], n=50 -> exact finite-n max SD ~ 0.0354
    assert bhatia_davis_check("5.00", "0.00", 50, 1, 5)["status"] == "consistent"
    assert bhatia_davis_check("5.00", "0.03", 50, 1, 5)["status"] == "consistent"
    assert bhatia_davis_check("5.00", "0.20", 50, 1, 5)["status"] == "inconsistent"

    # Negative symmetric scale [-3, +3]
    assert bhatia_davis_check("2.50", "2.50", 50, -3, 3)["status"] == "inconsistent"
    assert bhatia_davis_check("2.50", "1.50", 50, -3, 3)["status"] == "consistent"

    # Arbitrary large N = 1_000_000 in O(1)
    t0 = time.perf_counter()
    huge_bad = bhatia_davis_check("4.90", "0.85", 1_000_000, 1, 5)
    huge_ok = bhatia_davis_check("4.90", "0.50", 1_000_000, 1, 5)
    assert time.perf_counter() - t0 < 0.5
    assert huge_bad["status"] == "inconsistent"
    assert huge_ok["status"] == "consistent"

    # n=None with ddof=0 uses continuous population bound; ddof=1 -> not_applicable
    assert bhatia_davis_check("4.80", "1.20", None, 1, 5, ddof=0)["status"] == "inconsistent"
    assert bhatia_davis_check("4.80", "0.80", None, 1, 5, ddof=0)["status"] == "consistent"
    assert bhatia_davis_check("4.80", "1.20", None, 1, 5, ddof=1)["status"] == "not_applicable"

    # Mean outside [lower, upper] or negative SD -> impossible
    assert bhatia_davis_check("5.40", "0.50", 50, 1, 5)["status"] == "impossible"
    assert bhatia_davis_check("3.00", "-0.50", 50, 1, 5)["status"] == "impossible"
    with pytest.raises(ValueError):
        bhatia_davis_check("3.00", "1.00", 50, 5, 1)


def test_bhatia_davis_random_bounded_fuzz() -> None:
    rng = random.Random(20260302)
    for _ in range(120):
        lo = rng.choice((-3, 0, 1))
        hi = lo + rng.choice((4, 6, 10, 100))
        n = rng.randint(2, 80)
        xs: list[float]
        if rng.random() < 0.5:
            # Extreme / bimodal distribution on [lo, hi]
            xs = [float(lo if rng.random() < 0.5 else hi) for _ in range(n)]
        else:
            xs = [rng.uniform(lo, hi) for _ in range(n)]
        mu = statistics.fmean(xs)
        sd = statistics.stdev(xs)
        res = bhatia_davis_check(f"{mu:.2f}", f"{sd:.2f}", n, lo, hi)
        assert res["status"] == "consistent", (lo, hi, n, mu, sd, res)


# ---------------------------------------------------------------------------
# 3. Group Summary t-Recalculation + SD-vs-SE Probe
# ---------------------------------------------------------------------------


def test_group_t_recalc_student_welch_and_sd_vs_se_probe() -> None:
    # Equal n, equal SD -> matches both Student and Welch (sign-invariant)
    ok_pos = group_t_recalc_check(25, "12.00", "5.00", 25, "10.00", "5.00", "1.41")
    assert ok_pos["status"] == "consistent"
    assert ok_pos["matched_method"] == "both"
    ok_neg = group_t_recalc_check(25, "10.00", "5.00", 25, "12.00", "5.00", "1.41")
    assert ok_neg["status"] == "consistent"

    # Unequal n & unequal SD -> Student t = 3.956 vs Welch t = 1.964
    stud_only = group_t_recalc_check(10, "15.00", "8.00", 50, "10.00", "2.00", "3.96")
    assert stud_only["status"] == "consistent"
    assert stud_only["matched_method"] == "student"

    welch_only = group_t_recalc_check(10, "15.00", "8.00", 50, "10.00", "2.00", "1.96")
    assert welch_only["status"] == "consistent"
    assert welch_only["matched_method"] == "welch"

    # Classic SD-vs-SE confusion (Direction A: SE reported as SD, equal n=25)
    se_as_sd = group_t_recalc_check(25, "12.00", "1.00", 25, "10.00", "1.00", "1.41")
    assert se_as_sd["status"] == "sd_vs_se_confusion"
    assert se_as_sd["consistent"] is False
    assert se_as_sd["sd_vs_se_probe"]["detected"] is True
    assert se_as_sd["sd_vs_se_probe"]["direction"] == "se_reported_as_sd"
    assert math.isclose(se_as_sd["sd_vs_se_probe"]["implied_sd1"], 5.0, rel_tol=1e-6)

    # Unequal-n SD-vs-SE confusion: n1=16 (true SD=4 -> SE=1), n2=36 (true SD=6 -> SE=1)
    # True Welch t = 2 / sqrt(1 + 1) = 1.414; True Student t = 1.215
    se_uneq_w = group_t_recalc_check(16, "12.00", "1.00", 36, "10.00", "1.00", "1.41")
    assert se_uneq_w["status"] == "sd_vs_se_confusion"
    assert se_uneq_w["sd_vs_se_probe"]["matched_method"] == "welch"

    se_uneq_s = group_t_recalc_check(16, "12.00", "1.00", 36, "10.00", "1.00", "1.22")
    assert se_uneq_s["status"] == "sd_vs_se_confusion"
    assert se_uneq_s["sd_vs_se_probe"]["matched_method"] == "student"

    # Direction B: true SDs reported (5.00, 5.00) but t computed with extra 1/sqrt(n) -> t=7.07
    sd_as_se = group_t_recalc_check(25, "12.00", "5.00", 25, "10.00", "5.00", "7.07")
    assert sd_as_se["status"] == "sd_vs_se_confusion"
    assert sd_as_se["sd_vs_se_probe"]["direction"] == "sd_used_as_se_in_t"

    # Unrelated mismatch -> plain inconsistent (not SD-vs-SE)
    mismatch = group_t_recalc_check(25, "12.00", "5.00", 25, "10.00", "5.00", "3.20")
    assert mismatch["status"] == "inconsistent"
    assert mismatch["sd_vs_se_probe"]["detected"] is False

    # Degenerate / impossible / invalid
    deg = group_t_recalc_check(10, "5.00", "0.00", 10, "5.00", "0.00", "0.00")
    assert deg["status"] == "not_applicable"
    imp = group_t_recalc_check(10, "5.00", "-1.00", 10, "4.00", "1.00", "1.00")
    assert imp["status"] == "impossible"
    with pytest.raises(ValueError):
        group_t_recalc_check(1, "5.00", "1.00", 10, "4.00", "1.00", "1.00")


def test_group_t_recalc_fuzz_against_scipy() -> None:
    rng = random.Random(20260303)
    for _ in range(60):
        n1 = rng.randint(5, 60)
        n2 = rng.randint(5, 60)
        x1 = [rng.gauss(10.0, 2.5) for _ in range(n1)]
        x2 = [rng.gauss(11.5, 4.0) for _ in range(n2)]
        m1, s1 = statistics.fmean(x1), statistics.stdev(x1)
        m2, s2 = statistics.fmean(x2), statistics.stdev(x2)
        t_stud = float(scipy_stats.ttest_ind(x1, x2, equal_var=True).statistic)
        t_welch = float(scipy_stats.ttest_ind(x1, x2, equal_var=False).statistic)
        r_s = group_t_recalc_check(
            n1, f"{m1:.2f}", f"{s1:.2f}", n2, f"{m2:.2f}", f"{s2:.2f}", f"{t_stud:.2f}"
        )
        r_w = group_t_recalc_check(
            n1, f"{m1:.2f}", f"{s1:.2f}", n2, f"{m2:.2f}", f"{s2:.2f}", f"{t_welch:.2f}"
        )
        assert r_s["consistent"] is True, r_s
        assert r_w["consistent"] is True, r_w


# ---------------------------------------------------------------------------
# 4. ANCHOR Pooled Variance Decomposition
# ---------------------------------------------------------------------------


def test_anchor_variance_exact_naive_avg_and_population_probe() -> None:
    # Two equal-n groups: n1=30 (M=10, SD=2), n2=30 (M=20, SD=2)
    # SS_w = 29*4 + 29*4 = 232, SS_b = 30*25 + 30*25 = 1500 -> SD_tot = sqrt(1732/59) = 5.4181
    ok = anchor_variance_check(
        [(30, "10.00", "2.00"), (30, "20.00", "2.00")],
        total_n=60,
        total_mean="15.00",
        total_sd="5.42",
    )
    assert ok["status"] == "consistent"
    assert ok["consistent"] is True
    assert ok["mismatch_components"] == []

    # Classic paper-mill / novice mistake: averaging subgroup SDs (reporting SD_tot = 2.00)
    naive = anchor_variance_check(
        [{"n": 30, "mean": "10.00", "sd": "2.00"}, {"n": 30, "mean": "20.00", "sd": "2.00"}],
        total_n=60,
        total_mean="15.00",
        total_sd="2.00",
    )
    assert naive["status"] == "inconsistent"
    assert naive["n_consistent"] is True
    assert naive["mean_consistent"] is True
    assert naive["sd_consistent"] is False
    assert naive["naive_sd_average_suspected"] is True
    assert naive["mismatch_components"] == ["sd"]

    # Unweighted mean mistake on unequal-n groups: n1=10 (M=10), n2=90 (M=20) -> true M=19.00
    bad_mean = anchor_variance_check(
        [(10, "10.00", "2.00"), (90, "20.00", "2.00")],
        total_n=100,
        total_mean="15.00",
        total_sd="3.60",
    )
    assert bad_mean["mean_consistent"] is False
    assert "mean" in bad_mean["mismatch_components"]

    # Wrong total N
    bad_n = anchor_variance_check(
        [(30, "10.00", "2.00"), (30, "20.00", "2.00")],
        total_n=65,
        total_mean="15.00",
        total_sd="5.42",
    )
    assert bad_n["n_consistent"] is False
    assert "n" in bad_n["mismatch_components"]

    # Population SD (ddof=0) probe:
    # n1=4 (M=1.50, pop_sd=0.50), n2=4 (M=3.50, pop_sd=0.50) -> pop_sd = sqrt(10/8) = 1.12
    # sample_sd_tot = sqrt(9.5/7) = 1.165 -> 1.17
    pop = anchor_variance_check(
        [(4, "1.50", "0.50"), (4, "3.50", "0.50")],
        total_n=8,
        total_mean="2.50",
        total_sd="1.12",
    )
    assert pop["status"] == "population_sd_suspected"
    assert pop["consistent"] is False

    # Subgroup with n_i = 1 (SD=None allowed when ddof=1)
    # Group 1: [10] (n=1, M=10), Group 2: [20, 22, 24] (n=3, M=22, SD=2.00)
    # Combined [10, 20, 22, 24]: N=4, M=19.00, SD=sqrt((81+1+9+25)/3)=sqrt(116/3)=6.218 -> 6.22
    single_n = anchor_variance_check(
        [{"n": 1, "mean": "10.00", "sd": None}, {"n": 3, "mean": "22.00", "sd": "2.00"}],
        total_n=4,
        total_mean="19.00",
        total_sd="6.22",
    )
    assert single_n["status"] == "consistent"


def test_anchor_variance_random_multigroup_fuzz() -> None:
    rng = random.Random(20260304)
    for _ in range(100):
        k = rng.randint(2, 6)
        groups_raw = [
            [
                rng.gauss(rng.uniform(-20, 50), rng.uniform(0.5, 10.0))
                for _ in range(rng.randint(2, 40))
            ]
            for _ in range(k)
        ]
        all_vals = [x for g in groups_raw for x in g]
        subs = [
            (len(g), f"{statistics.fmean(g):.2f}", f"{statistics.stdev(g):.2f}")
            for g in groups_raw
        ]
        res = anchor_variance_check(
            subs,
            total_n=len(all_vals),
            total_mean=f"{statistics.fmean(all_vals):.2f}",
            total_sd=f"{statistics.stdev(all_vals):.2f}",
        )
        assert res["consistent"] is True, res


# ---------------------------------------------------------------------------
# 5. Curated Tortured Phrases Scanner
# ---------------------------------------------------------------------------


def test_tortured_phrases_coverage_boundaries_perf_and_zero_fp() -> None:
    assert len(TORTURED_PHRASES_LEXICON) >= 60

    # Every single curated phrase in the lexicon MUST be matched cleanly by the compiled trie
    for phrase, expected in TORTURED_PHRASES_LEXICON.items():
        hits = scan_tortured_phrases(f"Our method applies {phrase} to benchmark data.")
        assert len(hits) == 1, (phrase, hits)
        assert hits[0]["code"] == "FORENSICS_TORTURED_PHRASE"
        assert hits[0]["severity"] == "WARNING"
        assert hits[0]["details"]["phrase"] == phrase
        assert hits[0]["details"]["expected_term"] == expected

    # Case-insensitivity, hyphens, line wraps, and word boundaries
    tricky = (
        "We trained COUNTERFEIT\nCONSCIOUSNESS and flag-to-clamor filters with "
        "K implies bunching, plus bosom peril screening.\n"
        "```\n# counterfeit consciousness inside code block must be ignored\n```\n"
        "<!-- irregular woodland inside HTML comment must be ignored -->\n"
    )
    hits = scan_tortured_phrases(tricky)
    matched_phrases = [h["details"]["phrase"] for h in hits]
    assert matched_phrases == [
        "counterfeit consciousness",
        "flag to clamor",
        "k-implies bunching",
        "bosom peril",
    ]

    # Zero false positives on rich legitimate academic prose (EN + TR)
    clean_academic = (
        "Artificial intelligence and deep neural networks achieved high area under the "
        "receiver operating characteristic curve (AUC = 0.94) using random forest, support "
        "vector machine, naive Bayes, genetic algorithm, k-means clustering, and fuzzy logic "
        "baselines. We evaluated mean squared error, signal-to-noise ratio, confusion matrix, "
        "principal component analysis, stochastic gradient descent, and 10-fold cross-validation "
        "on cloud computing and Internet of Things smart cities energy consumption datasets. "
        "Clinical analyses of breast cancer, oxidative stress, blood pressure, insulin resistance, "
        "magnetic resonance imaging, and scanning electron microscopy reported 95% confidence "
        "intervals, p-values, null hypotheses, random variables, and normal distributions. "
        "Yapay zeka tabanlı derin öğrenme modelleri, rastgele orman ve destek vektör makineleri "
        "ile çapraz doğrulama kullanılarak karşılaştırılmıştır."
    )
    assert scan_tortured_phrases(clean_academic) == []

    # Zero false positives on repository AGENTS.md
    agents_md = Path(__file__).resolve().parents[1] / "AGENTS.md"
    if agents_md.is_file():
        assert scan_tortured_phrases(agents_md.read_text(encoding="utf-8")) == []

    # Linear O(N) performance on 200 KB document (< 1.0s CI-safe)
    big_doc = (clean_academic + "\n\n") * 200 + "Final note on colossal information.\n"
    t0 = time.perf_counter()
    big_hits = scan_tortured_phrases(big_doc)
    assert time.perf_counter() - t0 < 1.0
    assert len(big_hits) == 1
    assert big_hits[0]["details"]["phrase"] == "colossal information"


# ---------------------------------------------------------------------------
# 6. Duplicate Summary-Stat Tuple Scanner
# ---------------------------------------------------------------------------


def test_duplicate_summary_stat_tuples_detection_and_exclusions() -> None:
    # 1. Suspicious verbatim repeat across 3 distinct rows (separate M / SD columns)
    md_dup_cols = (
        "| Group | n | M | SD |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Group A | 30 | 14.37 | 2.89 |\n"
        "| Group B | 30 | 14.37 | 2.89 |\n"
        "| Group C | 30 | 14.37 | 2.89 |\n"
    )
    hits1 = scan_duplicate_summary_tuples(md_dup_cols, lang="en")
    assert len(hits1) == 1
    assert hits1[0]["code"] == "FORENSICS_DUPLICATE_SUMMARY_STATS"
    assert hits1[0]["severity"] == "WARNING"
    assert hits1[0]["details"]["distinct_group_count"] == 3

    # 2. Inline M ± SD (Turkish decimal comma) across 3 rows
    md_dup_tr = (
        "| Grup | Puan (Ort ± SS) |\n"
        "| --- | ---: |\n"
        "| Kontrol | 14,37 ± 2,89 |\n"
        "| Deney 1 | 14,37 ± 2,89 |\n"
        "| Deney 2 | 14,37 ± 2,89 |\n"
    )
    hits_tr = scan_duplicate_summary_tuples(md_dup_tr, lang="tr")
    assert len(hits_tr) == 1

    # 3. Wide horizontal table with 3 distinct group columns
    md_wide = (
        "| Measure | Group A | Group B | Group C |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Anxiety | 18.42 (3.17) | 18.42 (3.17) | 18.42 (3.17) |\n"
    )
    hits_wide = scan_duplicate_summary_tuples(md_wide, lang="en")
    assert len(hits_wide) == 1

    # 4. Only 2 groups + Total row -> NOT flagged (Total excluded; < 3 distinct groups)
    md_two_plus_tot = (
        "| Group | n | M | SD |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Group A | 30 | 14.37 | 2.89 |\n"
        "| Group B | 30 | 14.37 | 2.89 |\n"
        "| Total | 60 | 14.37 | 2.89 |\n"
    )
    assert scan_duplicate_summary_tuples(md_two_plus_tot, lang="en") == []

    # 5. Same group re-reported across 3 tables -> only 1 distinct group_key -> 0 findings!
    md_same_group = (
        "Table 1\n\n| Group | M | SD |\n| --- | ---: | ---: |\n| Intervention | 14.37 | 2.89 |\n\n"
        "Table 2\n\n| Group | M | SD |\n| --- | ---: | ---: |\n| Intervention | 14.37 | 2.89 |\n\n"
        "Table 3\n\n| Group | M | SD |\n| --- | ---: | ---: |\n| Intervention | 14.37 | 2.89 |\n"
    )
    assert scan_duplicate_summary_tuples(md_same_group, lang="en") == []

    # 6. Metric columns, n (%) columns, and SD = 0.00 excluded -> 0 findings
    md_exclusions = (
        "| Model | Accuracy (%) | F1 (%) | n (%) | Zero M | Zero SD |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: |\n"
        "| M1 | 85.12 | 84.33 | 40 (40.00%) | 12.34 | 0.00 |\n"
        "| M2 | 85.12 | 84.33 | 40 (40.00%) | 12.34 | 0.00 |\n"
        "| M3 | 85.12 | 84.33 | 40 (40.00%) | 12.34 | 0.00 |\n"
    )
    assert scan_duplicate_summary_tuples(md_exclusions, lang="en") == []


# ---------------------------------------------------------------------------
# 7. End-to-End audit_text, run_stats_integrity & CLI Integration
# ---------------------------------------------------------------------------


def test_audit_text_and_cli_integration_all_forensics_checks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for chk in FORENSICS_CHECKS:
        assert chk in VALID_CHECKS

    doc_text = (
        "# Results\n\n"
        "For the binary outcome (n = 100), respondents had M = 0.50, SD = 0.25.\n\n"
        "On a 1-5 Likert scale (n = 100), satisfaction averaged M = 4.80, SD = 1.20.\n\n"
        "Group 1 (n = 25, M = 12.00, SD = 1.00) and Group 2 (n = 25, M = 10.00, SD = 1.00) "
        "showed t(48) = 1.41, p = .165.\n\n"
        "The model leveraged counterfeit consciousness and irregular woodland classifiers.\n\n"
        "| Group | n | M | SD |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Cohort 1 | 30 | 10.00 | 2.00 |\n"
        "| Cohort 2 | 30 | 20.00 | 2.00 |\n"
        "| Total | 60 | 15.00 | 2.00 |\n\n"
        "| Arm | M | SD |\n"
        "| --- | ---: | ---: |\n"
        "| Arm A | 14.37 | 2.89 |\n"
        "| Arm B | 14.37 | 2.89 |\n"
        "| Arm C | 14.37 | 2.89 |\n"
    )

    rep = audit_text(doc_text, lang="en")
    codes = {f["code"] for f in rep["findings"]}
    assert "FORENSICS_DEBIT_INCONSISTENT" in codes
    assert "FORENSICS_BHATIA_DAVIS_EXCEEDED" in codes
    assert "FORENSICS_SD_VS_SE_CONFUSION" in codes
    assert "FORENSICS_ANCHOR_MISMATCH" in codes
    assert "FORENSICS_TORTURED_PHRASE" in codes
    assert "FORENSICS_DUPLICATE_SUMMARY_STATS" in codes
    assert rep["counters"]["debit_checked"] >= 1
    assert rep["counters"]["bhatia_davis_checked"] >= 1
    assert rep["counters"]["group_t_checked"] >= 1
    assert rep["counters"]["anchor_checked"] >= 1
    assert rep["counters"]["tortured_phrases_found"] == 2
    assert rep["counters"]["duplicate_stat_tuples_found"] == 1

    # CLI: default non-strict passes with WARNINGs (exit 0); --strict fails closed (exit 4)
    doc_path = tmp_path / "forensics_draft.md"
    write_text_utf8(doc_path, doc_text)

    code_warn, env_warn = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--docs",
            str(doc_path),
            "--checks",
            "debit,bhatia_davis,group_t,anchor,tortured_phrases,duplicate_stats",
            "--no-claims",
            "--json",
        ],
    )
    assert code_warn == int(ExitCode.OK)
    assert env_warn["ok"] is True
    assert env_warn["data"]["summary"]["warnings"] >= 7

    code_strict, env_strict = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--docs",
            str(doc_path),
            "--checks",
            "tortured_phrases",
            "--no-claims",
            "--strict",
            "--json",
        ],
    )
    assert code_strict == int(ExitCode.GATE_BLOCKED)
    assert env_strict["ok"] is False
    assert any(e["code"] == "FORENSICS_TORTURED_PHRASE" for e in env_strict["errors"])

    # CLI: explicit --scale-min/--scale-max & --binary elevate to ERROR (exit 4 without --strict)
    scale_doc = tmp_path / "scale_doc.md"
    write_text_utf8(scale_doc, "Participants (n = 80) scored M = 4.80, SD = 1.25.\n")
    code_bd, env_bd = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--docs",
            str(scale_doc),
            "--checks",
            "bhatia_davis",
            "--scale-min",
            "1",
            "--scale-max",
            "5",
            "--no-claims",
            "--json",
        ],
    )
    assert code_bd == int(ExitCode.GATE_BLOCKED)
    assert any(e["code"] == "FORENSICS_BHATIA_DAVIS_EXCEEDED" for e in env_bd["errors"])

    bin_doc = tmp_path / "bin_doc.md"
    write_text_utf8(bin_doc, "Outcome (n = 50): M = 0.50, SD = 0.20.\n")
    code_bin, env_bin = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--docs",
            str(bin_doc),
            "--checks",
            "debit",
            "--binary",
            "--no-claims",
            "--json",
        ],
    )
    assert code_bin == int(ExitCode.GATE_BLOCKED)
    assert any(e["code"] == "FORENSICS_DEBIT_INCONSISTENT" for e in env_bin["errors"])

    # Invalid half-specified --scale-min without --scale-max -> ExitCode.USAGE_ERROR (2)
    code_bad, env_bad = _run_cli_json(
        capsys,
        [
            "check",
            "stats-integrity",
            "--docs",
            str(scale_doc),
            "--scale-min",
            "1",
            "--no-claims",
            "--json",
        ],
    )
    assert code_bad == int(ExitCode.USAGE_ERROR)
    assert env_bad["ok"] is False

    # Sum-score Likert paragraph and clean independent t-test MUST have zero false positives
    clean_doc = tmp_path / "clean_doc.md"
    write_text_utf8(
        clean_doc,
        "# Clean Results\n\n"
        "Total score on the 10-item 5-point Likert questionnaire (n = 100) was "
        "M = 34.50, SD = 6.20.\n\n"
        "Group 1 (n = 25, M = 12.00, SD = 5.00) and Group 2 (n = 25, M = 10.00, SD = 5.00) "
        "did not differ significantly, t(48) = 1.41, p = .165.\n\n"
        "| Group | n | M | SD |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Control | 30 | 10.00 | 2.00 |\n"
        "| Treatment | 30 | 20.00 | 2.00 |\n"
        "| Total | 60 | 15.00 | 5.42 |\n",
    )
    res_clean = run_stats_integrity(docs=[clean_doc], claims=False, strict=True)
    assert res_clean["ok"] is True, res_clean["findings"]
    assert res_clean["summary"]["errors"] == 0
    assert res_clean["summary"]["warnings"] == 0
