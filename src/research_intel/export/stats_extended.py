"""Extended continuous, non-parametric, reliability, and power statistics (pure scipy/numpy).

Methodological references:
    t_test_two_sample      Welch (1947) / Student (1908); Cohen (1988) d; Hedges (1981) g
    mann_whitney_u         Mann & Whitney (1947); Wendt (1972) / Kerby (2014) rank-biserial r
    anova_oneway           Fisher (1925) one-way ANOVA; Hays (1963) omega-squared
    kruskal_wallis         Kruskal & Wallis (1952); Tomczak & Tomczak (2014) epsilon-squared
    cronbach_alpha         Cronbach (1951); Feldt (1965) F-distribution confidence interval
    power_two_sample_t     Cohen (1988) via exact non-central t (scipy.stats.nct)
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any, Literal

import numpy as np
from scipy import stats

AlternativeTwoSample = Literal["two-sided", "less", "greater"]
PowerAlternative = Literal["two-sided", "one-sided"]
MannWhitneyMethod = Literal["auto", "exact", "asymptotic"]

_MAX_POWER_SEARCH_N = 10_000_000


def _to_1d_finite(values: Sequence[float], *, name: str, min_len: int = 1) -> np.ndarray:
    arr = np.asarray(values, dtype=float)
    if arr.ndim != 1:
        raise ValueError(f"{name} must be a 1-dimensional numeric sequence.")
    if arr.size < min_len:
        raise ValueError(f"{name} must contain at least {min_len} observation(s); got {arr.size}.")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} must contain only finite numeric values (no NaN/Inf).")
    return arr


def t_test_two_sample(
    a: Sequence[float],
    b: Sequence[float],
    equal_var: bool = False,
    *,
    confidence: float = 0.95,
    alternative: AlternativeTwoSample = "two-sided",
) -> dict[str, Any]:
    """Two-sample independent t-test (Welch default or Student) with Cohen's d, Hedges' g, CI."""
    if not 0.0 < confidence < 1.0:
        raise ValueError("Require 0 < confidence < 1.")
    if alternative not in {"two-sided", "less", "greater"}:
        raise ValueError(
            f"Unsupported alternative {alternative!r}; expected 'two-sided', 'less', or 'greater'."
        )

    x = _to_1d_finite(a, name="a", min_len=2)
    y = _to_1d_finite(b, name="b", min_len=2)

    n1 = int(x.size)
    n2 = int(y.size)
    mean_a = float(np.mean(x))
    mean_b = float(np.mean(y))
    sd_a = float(np.std(x, ddof=1))
    sd_b = float(np.std(y, ddof=1))
    var_a = sd_a * sd_a
    var_b = sd_b * sd_b
    mean_diff = mean_a - mean_b

    df_pooled = float(n1 + n2 - 2)
    pooled_var = ((n1 - 1) * var_a + (n2 - 1) * var_b) / df_pooled
    pooled_sd = math.sqrt(max(0.0, pooled_var))

    if equal_var:
        df = df_pooled
        se_diff = math.sqrt(max(0.0, pooled_var * (1.0 / n1 + 1.0 / n2)))
    else:
        se2 = var_a / n1 + var_b / n2
        se_diff = math.sqrt(max(0.0, se2))
        if se2 > 0.0:
            denom = ((var_a / n1) ** 2) / (n1 - 1) + ((var_b / n2) ** 2) / (n2 - 1)
            df = float((se2 * se2) / denom) if denom > 0.0 else df_pooled
        else:
            df = df_pooled

    if se_diff == 0.0 and mean_diff == 0.0:
        t_stat = 0.0
        p_val = 1.0
    else:
        res = stats.ttest_ind(x, y, equal_var=equal_var, alternative=alternative)
        t_stat = float(res.statistic)
        p_val = float(res.pvalue)
        res_df = getattr(res, "df", None)
        if res_df is not None and math.isfinite(float(res_df)):
            df = float(res_df)

    alpha = 1.0 - confidence
    if alternative == "two-sided":
        t_crit = float(stats.t.ppf(1.0 - alpha / 2.0, df))
        ci_low = float(mean_diff - t_crit * se_diff)
        ci_high = float(mean_diff + t_crit * se_diff)
    elif alternative == "greater":
        t_crit = float(stats.t.ppf(1.0 - alpha, df))
        ci_low = float(mean_diff - t_crit * se_diff)
        ci_high = float("inf")
    else:
        t_crit = float(stats.t.ppf(1.0 - alpha, df))
        ci_low = float("-inf")
        ci_high = float(mean_diff + t_crit * se_diff)

    if pooled_sd == 0.0:
        cohens_d = 0.0 if mean_diff == 0.0 else math.copysign(float("inf"), mean_diff)
    else:
        cohens_d = mean_diff / pooled_sd

    # Hedges (1981) small-sample bias correction factor J
    correction_j = 1.0 - 3.0 / (4.0 * df_pooled - 1.0)
    hedges_g = cohens_d * correction_j

    return {
        "method": "student_t" if equal_var else "welch_t",
        "equal_var": bool(equal_var),
        "alternative": alternative,
        "n_a": n1,
        "n_b": n2,
        "mean_a": mean_a,
        "mean_b": mean_b,
        "sd_a": sd_a,
        "sd_b": sd_b,
        "mean_diff": mean_diff,
        "se_diff": se_diff,
        "statistic": t_stat,
        "df": df,
        "p": p_val,
        "confidence": float(confidence),
        "ci_low": ci_low,
        "ci_high": ci_high,
        "cohens_d": float(cohens_d),
        "hedges_g": float(hedges_g),
    }


def mann_whitney_u(
    a: Sequence[float],
    b: Sequence[float],
    *,
    alternative: AlternativeTwoSample = "two-sided",
    method: MannWhitneyMethod = "auto",
) -> dict[str, Any]:
    """Mann-Whitney U test with exact/asymptotic p-value and signed rank-biserial r."""
    if alternative not in {"two-sided", "less", "greater"}:
        raise ValueError(
            f"Unsupported alternative {alternative!r}; expected 'two-sided', 'less', or 'greater'."
        )
    if method not in {"auto", "exact", "asymptotic"}:
        raise ValueError(
            f"Unsupported method {method!r}; expected 'auto', 'exact', or 'asymptotic'."
        )

    x = _to_1d_finite(a, name="a", min_len=1)
    y = _to_1d_finite(b, name="b", min_len=1)
    n1 = int(x.size)
    n2 = int(y.size)

    combined = np.concatenate((x, y))
    has_ties = bool(np.unique(combined).size < combined.size)

    if method == "exact" and has_ties:
        # SciPy falls back to asymptotic or raises when exact cannot handle ties; use asymptotic
        resolved_method: Literal["exact", "asymptotic"] = "asymptotic"
    elif method == "auto":
        resolved_method = "exact" if (not has_ties and n1 <= 8 and n2 <= 8) else "asymptotic"
    else:
        resolved_method = method

    res = stats.mannwhitneyu(x, y, alternative=alternative, method=resolved_method)
    u1 = float(res.statistic)
    n_prod = float(n1 * n2)
    u2 = n_prod - u1
    # Signed rank-biserial correlation r = (U1 - U2) / (n1 * n2) = 2*U1/(n1*n2) - 1
    rank_biserial_r = (2.0 * u1 / n_prod) - 1.0

    return {
        "method": "mann_whitney_u",
        "pvalue_method": resolved_method,
        "alternative": alternative,
        "has_ties": has_ties,
        "n_a": n1,
        "n_b": n2,
        "median_a": float(np.median(x)),
        "median_b": float(np.median(y)),
        "u_statistic": u1,
        "u_complement": u2,
        "p": float(res.pvalue),
        "rank_biserial_r": float(rank_biserial_r),
    }


def anova_oneway(*groups: Sequence[float]) -> dict[str, Any]:
    """One-way fixed-effects ANOVA with F-statistic, p-value, eta-squared, and omega-squared."""
    if len(groups) < 2:
        raise ValueError("anova_oneway requires at least 2 groups.")

    arrays = [_to_1d_finite(g, name=f"group_{idx}", min_len=1) for idx, g in enumerate(groups)]
    k = len(arrays)
    ns = [int(g.size) for g in arrays]
    n_total = sum(ns)
    if n_total <= k:
        raise ValueError(
            f"Total observations ({n_total}) must exceed number of groups ({k}) for ANOVA."
        )

    means = [float(np.mean(g)) for g in arrays]
    sds = [float(np.std(g, ddof=1)) if g.size > 1 else 0.0 for g in arrays]
    grand_mean = float(np.mean(np.concatenate(arrays)))

    ss_between = float(
        sum(n_i * ((m_i - grand_mean) ** 2) for n_i, m_i in zip(ns, means, strict=True))
    )
    ss_within = float(
        sum(float(np.sum((g - m_i) ** 2)) for g, m_i in zip(arrays, means, strict=True))
    )
    ss_total = ss_between + ss_within

    df_between = k - 1
    df_within = n_total - k
    ms_between = ss_between / df_between
    ms_within = ss_within / df_within

    if ss_total == 0.0:
        f_stat = 0.0
        p_val = 1.0
        eta_sq = 0.0
        omega_sq_raw = 0.0
        omega_sq = 0.0
    else:
        res = stats.f_oneway(*arrays)
        f_stat = float(res.statistic)
        p_val = float(res.pvalue)
        eta_sq = ss_between / ss_total
        denom = ss_total + ms_within
        omega_sq_raw = (ss_between - df_between * ms_within) / denom if denom > 0.0 else 0.0
        omega_sq = max(0.0, omega_sq_raw)

    return {
        "method": "anova_oneway",
        "k_groups": k,
        "n_total": n_total,
        "group_sizes": ns,
        "group_means": means,
        "group_sds": sds,
        "df_between": df_between,
        "df_within": df_within,
        "ss_between": ss_between,
        "ss_within": ss_within,
        "ss_total": ss_total,
        "ms_between": ms_between,
        "ms_within": ms_within,
        "f_statistic": f_stat,
        "p": p_val,
        "eta_squared": float(eta_sq),
        "omega_squared": float(omega_sq),
        "omega_squared_raw": float(omega_sq_raw),
    }


def kruskal_wallis(*groups: Sequence[float]) -> dict[str, Any]:
    """Kruskal-Wallis H test with non-parametric epsilon-squared effect size."""
    if len(groups) < 2:
        raise ValueError("kruskal_wallis requires at least 2 groups.")

    arrays = [_to_1d_finite(g, name=f"group_{idx}", min_len=1) for idx, g in enumerate(groups)]
    k = len(arrays)
    ns = [int(g.size) for g in arrays]
    n_total = sum(ns)
    if n_total < 3:
        raise ValueError("kruskal_wallis requires at least 3 total observations.")

    res = stats.kruskal(*arrays)
    h_stat = float(res.statistic)
    p_val = float(res.pvalue)

    # Tomczak & Tomczak (2014) Eq. 5: E^2_R = H / ((N^2 - 1) / (N + 1)) = H / (N - 1)
    epsilon_sq = float(min(1.0, max(0.0, h_stat / (n_total - 1))))
    eta_sq_h = (
        float(min(1.0, max(0.0, (h_stat - k + 1.0) / (n_total - k)))) if n_total > k else 0.0
    )

    return {
        "method": "kruskal_wallis",
        "k_groups": k,
        "n_total": n_total,
        "group_sizes": ns,
        "group_medians": [float(np.median(g)) for g in arrays],
        "df": k - 1,
        "h_statistic": h_stat,
        "p": p_val,
        "epsilon_squared": epsilon_sq,
        "eta_squared_h": eta_sq_h,
    }


def cronbach_alpha(
    matrix: Sequence[Sequence[float]],
    *,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Cronbach's alpha (1951) internal consistency with Feldt (1965) confidence interval.

    ``matrix`` has shape ``(n_respondents, k_items)``.
    """
    if not 0.0 < confidence < 1.0:
        raise ValueError("Require 0 < confidence < 1.")

    arr = np.asarray(matrix, dtype=float)
    if arr.ndim != 2:
        raise ValueError("cronbach_alpha requires a 2D matrix of shape (n_respondents, k_items).")
    n, k = int(arr.shape[0]), int(arr.shape[1])
    if n < 2 or k < 2:
        raise ValueError(
            f"cronbach_alpha requires at least 2 respondents and 2 items; got ({n}, {k})."
        )
    if not np.all(np.isfinite(arr)):
        raise ValueError("cronbach_alpha matrix must contain only finite numeric values.")

    item_vars = np.var(arr, axis=0, ddof=1)
    sum_item_vars = float(np.sum(item_vars))
    total_scores = np.sum(arr, axis=1)
    total_var = float(np.var(total_scores, ddof=1))
    if total_var <= 0.0:
        raise ValueError("Total score variance is zero; Cronbach's alpha is undefined.")

    alpha_val = float((k / (k - 1.0)) * (1.0 - sum_item_vars / total_var))

    # Feldt (1965) F-distribution confidence interval for Cronbach's alpha
    tail = (1.0 - confidence) / 2.0
    df1 = n - 1
    df2 = (n - 1) * (k - 1)
    f_upper = float(stats.f.ppf(1.0 - tail, df1, df2))
    f_lower = float(stats.f.ppf(tail, df1, df2))
    ci_low = float(1.0 - (1.0 - alpha_val) * f_upper)
    ci_high = float(1.0 - (1.0 - alpha_val) * f_lower)

    return {
        "method": "cronbach_alpha",
        "n": n,
        "n_items": k,
        "alpha": alpha_val,
        "confidence": float(confidence),
        "ci_low": ci_low,
        "ci_high": ci_high,
        "sum_item_variances": sum_item_vars,
        "total_variance": total_var,
        "item_variances": [float(v) for v in item_vars],
    }


def achieved_power_two_sample_t(
    effect_size_d: float,
    n1: int,
    n2: int | None = None,
    *,
    alpha: float = 0.05,
    alternative: PowerAlternative = "two-sided",
) -> float:
    """Compute exact achieved power for a two-sample t-test using ``scipy.stats.nct``."""
    if not math.isfinite(effect_size_d) or effect_size_d <= 0.0:
        raise ValueError("effect_size_d must be a finite number > 0.")
    if not 0.0 < alpha < 1.0:
        raise ValueError("Require 0 < alpha < 1.")
    if alternative not in {"two-sided", "one-sided"}:
        raise ValueError("alternative must be 'two-sided' or 'one-sided'.")

    n2_eff = n1 if n2 is None else n2
    if n1 < 2 or n2_eff < 2:
        raise ValueError("Both n1 and n2 must be >= 2.")

    df = n1 + n2_eff - 2
    nc = abs(effect_size_d) * math.sqrt((n1 * n2_eff) / (n1 + n2_eff))
    if alternative == "two-sided":
        t_crit = float(stats.t.ppf(1.0 - alpha / 2.0, df))
        return float(stats.nct.sf(t_crit, df, nc) + stats.nct.cdf(-t_crit, df, nc))
    t_crit = float(stats.t.ppf(1.0 - alpha, df))
    return float(stats.nct.sf(t_crit, df, nc))


def power_two_sample_t(
    effect_size_d: float,
    alpha: float = 0.05,
    power: float = 0.80,
    ratio: float = 1.0,
    *,
    alternative: PowerAlternative = "two-sided",
    n1: int | None = None,
    n2: int | None = None,
) -> dict[str, Any]:
    """A-priori sample size (``n1``, ``n2``) or post-hoc achieved power via ``scipy.stats.nct``.

    Matches G*Power 3.1 exact non-central t calculations for independent two-sample t-tests.
    When ``n1`` is omitted, solves for the smallest integer ``n1 >= 2`` (with
    ``n2 = max(2, ceil(n1 * ratio))``) whose achieved power is ``>= power``.
    When ``n1`` is provided, computes achieved power for ``(n1, n2)``.
    """
    if not math.isfinite(effect_size_d) or effect_size_d <= 0.0:
        raise ValueError("effect_size_d must be a finite number > 0.")
    if not 0.0 < alpha < 1.0:
        raise ValueError("Require 0 < alpha < 1.")
    if not 0.0 < power < 1.0:
        raise ValueError("Require 0 < power < 1.")
    if not math.isfinite(ratio) or ratio <= 0.0:
        raise ValueError("Require finite allocation ratio > 0.")
    if alternative not in {"two-sided", "one-sided"}:
        raise ValueError("alternative must be 'two-sided' or 'one-sided'.")

    if n1 is not None:
        if n1 < 2:
            raise ValueError("n1 must be >= 2.")
        resolved_n1 = int(n1)
        resolved_n2 = int(n2) if n2 is not None else max(2, math.ceil(resolved_n1 * ratio))
        if resolved_n2 < 2:
            raise ValueError("n2 must be >= 2.")
        ach = achieved_power_two_sample_t(
            effect_size_d,
            resolved_n1,
            resolved_n2,
            alpha=alpha,
            alternative=alternative,
        )
    else:
        def _eval(cand_n1: int) -> tuple[int, float]:
            cand_n2 = max(2, math.ceil(cand_n1 * ratio))
            return cand_n2, achieved_power_two_sample_t(
                effect_size_d,
                cand_n1,
                cand_n2,
                alpha=alpha,
                alternative=alternative,
            )

        low = 2
        high = 2
        while True:
            _, p_hi = _eval(high)
            if p_hi >= power:
                break
            low = high + 1
            high = min(high * 2, _MAX_POWER_SEARCH_N)
            if low > _MAX_POWER_SEARCH_N:
                raise ValueError(
                    f"Required sample size exceeds {_MAX_POWER_SEARCH_N} per group for "
                    f"d={effect_size_d}, alpha={alpha}, power={power}."
                )

        while low < high:
            mid = (low + high) // 2
            _, p_mid = _eval(mid)
            if p_mid >= power:
                high = mid
            else:
                low = mid + 1

        resolved_n1 = low
        resolved_n2, ach = _eval(resolved_n1)

    df = resolved_n1 + resolved_n2 - 2
    nc = abs(effect_size_d) * math.sqrt((resolved_n1 * resolved_n2) / (resolved_n1 + resolved_n2))
    t_crit = float(
        stats.t.ppf(1.0 - (alpha / 2.0 if alternative == "two-sided" else alpha), df)
    )

    return {
        "method": "power_two_sample_t",
        "alternative": alternative,
        "effect_size_d": float(effect_size_d),
        "alpha": float(alpha),
        "target_power": float(power),
        "ratio": float(ratio),
        "n1": int(resolved_n1),
        "n2": int(resolved_n2),
        "n_total": int(resolved_n1 + resolved_n2),
        "df": int(df),
        "noncentrality": float(nc),
        "critical_t": t_crit,
        "achieved_power": float(ach),
    }
