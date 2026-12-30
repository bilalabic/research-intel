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
_SCALE_GUARD_THRESHOLD = 1e140


def _finite_or_none(value: float | None) -> float | None:
    if value is None:
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def hedges_j(df: float) -> float:
    """Exact Hedges (1981) small-sample bias correction factor J(df) via log-gamma.

    Computes ``Gamma(df/2) / (sqrt(df/2) * Gamma((df-1)/2))`` using ``math.lgamma`` for
    ``df <= 1e4`` and the exact asymptotic Stirling series for larger ``df`` to avoid
    float64 cancellation.
    """
    if isinstance(df, bool) or not isinstance(df, (int, float)):
        raise ValueError(f"Hedges J requires finite numeric df > 1; got {df!r}.")
    df_f = float(df)
    if not math.isfinite(df_f) or df_f <= 1.0:
        raise ValueError(f"Hedges J requires finite df > 1; got {df!r}.")
    if df_f > 1e4:
        inv = 1.0 / df_f
        return float(math.exp(-0.75 * inv - 0.5 * (inv * inv) - 0.375 * (inv**3)))
    half = 0.5 * df_f
    return float(math.exp(math.lgamma(half) - 0.5 * math.log(half) - math.lgamma(half - 0.5)))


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
    if not math.isfinite(confidence) or not (0.0 < confidence < 1.0):
        raise ValueError("Require finite 0 < confidence < 1.")
    if alternative not in {"two-sided", "less", "greater"}:
        raise ValueError(
            f"Unsupported alternative {alternative!r}; expected 'two-sided', 'less', or 'greater'."
        )

    x = _to_1d_finite(a, name="a", min_len=2)
    y = _to_1d_finite(b, name="b", min_len=2)

    n1 = int(x.size)
    n2 = int(y.size)

    # Scale-invariant guard preventing float64 overflow on extreme magnitudes (e.g. ~1e155)
    max_abs = float(max(np.max(np.abs(x)), np.max(np.abs(y))))
    scale = max_abs if max_abs > _SCALE_GUARD_THRESHOLD else 1.0
    xs = x / scale if scale != 1.0 else x
    ys = y / scale if scale != 1.0 else y

    mean_a_s = float(np.mean(xs))
    mean_b_s = float(np.mean(ys))
    sd_a_s = float(np.std(xs, ddof=1))
    sd_b_s = float(np.std(ys, ddof=1))
    var_a_s = sd_a_s * sd_a_s
    var_b_s = sd_b_s * sd_b_s
    mean_diff_s = mean_a_s - mean_b_s

    df_pooled = float(n1 + n2 - 2)
    pooled_var_s = ((n1 - 1) * var_a_s + (n2 - 1) * var_b_s) / df_pooled
    pooled_sd_s = math.sqrt(max(0.0, pooled_var_s))

    if equal_var:
        df = df_pooled
        se_diff_s = math.sqrt(max(0.0, pooled_var_s * (1.0 / n1 + 1.0 / n2)))
    else:
        se2_s = var_a_s / n1 + var_b_s / n2
        se_diff_s = math.sqrt(max(0.0, se2_s))
        if se2_s > 0.0:
            denom = ((var_a_s / n1) ** 2) / (n1 - 1) + ((var_b_s / n2) ** 2) / (n2 - 1)
            df = float((se2_s * se2_s) / denom) if denom > 0.0 else df_pooled
        else:
            df = df_pooled

    note: str | None = None
    t_stat: float | None
    if se_diff_s == 0.0 and mean_diff_s == 0.0:
        t_stat = 0.0
        p_val = 1.0
    elif se_diff_s == 0.0:
        # Both samples are constant with distinct means -> finite RFC-8259 safe representation
        t_stat = None
        if alternative == "two-sided":
            p_val = 0.0
        elif alternative == "greater":
            p_val = 0.0 if mean_diff_s > 0.0 else 1.0
        else:
            p_val = 0.0 if mean_diff_s < 0.0 else 1.0
        note = (
            "Zero within-group variance with distinct group means; "
            "t-statistic and standardized effect size are undefined."
        )
    else:
        res = stats.ttest_ind(xs, ys, equal_var=equal_var, alternative=alternative)
        t_stat = _finite_or_none(float(res.statistic))
        p_val = float(res.pvalue)
        if not math.isfinite(p_val):
            p_val = 1.0 if mean_diff_s == 0.0 else 0.0
        res_df = getattr(res, "df", None)
        if res_df is not None and math.isfinite(float(res_df)):
            df = float(res_df)

    alpha = 1.0 - confidence
    ci_low: float | None
    ci_high: float | None
    if alternative == "two-sided":
        t_crit = float(stats.t.ppf(1.0 - alpha / 2.0, df))
        ci_low = _finite_or_none((mean_diff_s - t_crit * se_diff_s) * scale)
        ci_high = _finite_or_none((mean_diff_s + t_crit * se_diff_s) * scale)
    elif alternative == "greater":
        t_crit = float(stats.t.ppf(1.0 - alpha, df))
        ci_low = _finite_or_none((mean_diff_s - t_crit * se_diff_s) * scale)
        ci_high = None
    else:
        t_crit = float(stats.t.ppf(1.0 - alpha, df))
        ci_low = None
        ci_high = _finite_or_none((mean_diff_s + t_crit * se_diff_s) * scale)

    cohens_d: float | None
    hedges_g: float | None
    if pooled_sd_s == 0.0:
        if mean_diff_s == 0.0:
            cohens_d = 0.0
            hedges_g = 0.0
        else:
            cohens_d = None
            hedges_g = None
    else:
        cohens_d = _finite_or_none(mean_diff_s / pooled_sd_s)
        # Exact Hedges (1981) small-sample bias correction factor J(df_pooled) via log-gamma
        correction_j = hedges_j(df_pooled)
        hedges_g = _finite_or_none(cohens_d * correction_j) if cohens_d is not None else None

    out: dict[str, Any] = {
        "method": "student_t" if equal_var else "welch_t",
        "equal_var": bool(equal_var),
        "alternative": alternative,
        "n_a": n1,
        "n_b": n2,
        "mean_a": float(mean_a_s * scale),
        "mean_b": float(mean_b_s * scale),
        "sd_a": float(sd_a_s * scale),
        "sd_b": float(sd_b_s * scale),
        "mean_diff": _finite_or_none(mean_diff_s * scale),
        "se_diff": _finite_or_none(se_diff_s * scale),
        "statistic": t_stat,
        "df": float(df),
        "p": float(p_val),
        "confidence": float(confidence),
        "ci_low": ci_low,
        "ci_high": ci_high,
        "cohens_d": cohens_d,
        "hedges_g": hedges_g,
    }
    if note is not None:
        out["note"] = note
    return out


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
    unique_count = int(np.unique(combined).size)
    has_ties = bool(unique_count < combined.size)

    if method == "exact" and has_ties:
        # SciPy falls back to asymptotic or raises when exact cannot handle ties; use asymptotic
        resolved_method: Literal["exact", "asymptotic"] = "asymptotic"
    elif method == "auto":
        resolved_method = "exact" if (not has_ties and n1 <= 8 and n2 <= 8) else "asymptotic"
    else:
        resolved_method = method

    n_prod = float(n1 * n2)
    note: str | None = None
    if unique_count <= 1:
        u1 = 0.5 * n_prod
        u2 = 0.5 * n_prod
        p_val = 1.0
        rank_biserial_r = 0.0
        note = "All observations across both groups are identical; U is centered and p=1.0."
    else:
        res = stats.mannwhitneyu(x, y, alternative=alternative, method=resolved_method)
        u1 = float(res.statistic)
        u2 = n_prod - u1
        p_val = float(res.pvalue)
        if not math.isfinite(p_val):
            p_val = 1.0
        # Signed rank-biserial correlation r = (U1 - U2) / (n1 * n2) = 2*U1/(n1*n2) - 1
        rank_biserial_r = (2.0 * u1 / n_prod) - 1.0

    out: dict[str, Any] = {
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
        "p": p_val,
        "rank_biserial_r": float(rank_biserial_r),
    }
    if note is not None:
        out["note"] = note
    return out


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

    max_abs = float(max(np.max(np.abs(g)) for g in arrays))
    scale = max_abs if max_abs > _SCALE_GUARD_THRESHOLD else 1.0
    scaled = [g / scale if scale != 1.0 else g for g in arrays]

    means_s = [float(np.mean(g)) for g in scaled]
    sds_s = [float(np.std(g, ddof=1)) if g.size > 1 else 0.0 for g in scaled]
    grand_mean_s = float(np.mean(np.concatenate(scaled)))

    ss_between_s = float(
        sum(n_i * ((m_i - grand_mean_s) ** 2) for n_i, m_i in zip(ns, means_s, strict=True))
    )
    ss_within_s = float(
        sum(float(np.sum((g - m_i) ** 2)) for g, m_i in zip(scaled, means_s, strict=True))
    )
    ss_total_s = ss_between_s + ss_within_s

    df_between = k - 1
    df_within = n_total - k
    ms_between_s = ss_between_s / df_between
    ms_within_s = ss_within_s / df_within

    note: str | None = None
    f_stat: float | None
    if ss_total_s == 0.0:
        f_stat = 0.0
        p_val = 1.0
        eta_sq = 0.0
        omega_sq_raw = 0.0
        omega_sq = 0.0
    elif ss_within_s == 0.0:
        f_stat = None
        p_val = 0.0
        eta_sq = 1.0
        omega_sq_raw = 1.0
        omega_sq = 1.0
        note = "Zero within-group variance with distinct group means; F-statistic is undefined."
    else:
        res = stats.f_oneway(*scaled)
        f_stat = _finite_or_none(float(res.statistic))
        p_val = float(res.pvalue)
        if not math.isfinite(p_val):
            p_val = 1.0 if ss_between_s == 0.0 else 0.0
        eta_sq = ss_between_s / ss_total_s
        denom = ss_total_s + ms_within_s
        omega_sq_raw = (ss_between_s - df_between * ms_within_s) / denom if denom > 0.0 else 0.0
        omega_sq = max(0.0, omega_sq_raw)

    scale_sq = (scale * scale) if scale == 1.0 else (
        float("inf") if scale > 1e153 else scale * scale
    )
    out: dict[str, Any] = {
        "method": "anova_oneway",
        "k_groups": k,
        "n_total": n_total,
        "group_sizes": ns,
        "group_means": [float(m * scale) for m in means_s],
        "group_sds": [float(s * scale) for s in sds_s],
        "df_between": df_between,
        "df_within": df_within,
        "ss_between": _finite_or_none(ss_between_s * scale_sq),
        "ss_within": _finite_or_none(ss_within_s * scale_sq),
        "ss_total": _finite_or_none(ss_total_s * scale_sq),
        "ms_between": _finite_or_none(ms_between_s * scale_sq),
        "ms_within": _finite_or_none(ms_within_s * scale_sq),
        "f_statistic": f_stat,
        "p": float(p_val),
        "eta_squared": float(eta_sq),
        "omega_squared": float(omega_sq),
        "omega_squared_raw": float(omega_sq_raw),
    }
    if note is not None:
        out["note"] = note
    return out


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

    combined = np.concatenate(arrays)
    note: str | None = None
    if int(np.unique(combined).size) <= 1:
        h_stat = 0.0
        p_val = 1.0
        note = "All observations across groups are identical; H=0.0 and p=1.0."
    else:
        res = stats.kruskal(*arrays)
        h_stat = float(res.statistic)
        p_val = float(res.pvalue)
        if not math.isfinite(h_stat):
            h_stat = 0.0
        if not math.isfinite(p_val):
            p_val = 1.0

    # Tomczak & Tomczak (2014) Eq. 5: E^2_R = H / ((N^2 - 1) / (N + 1)) = H / (N - 1)
    epsilon_sq = float(min(1.0, max(0.0, h_stat / (n_total - 1))))
    eta_sq_h = (
        float(min(1.0, max(0.0, (h_stat - k + 1.0) / (n_total - k)))) if n_total > k else 0.0
    )

    out: dict[str, Any] = {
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
    if note is not None:
        out["note"] = note
    return out


def cronbach_alpha(
    matrix: Sequence[Sequence[float]],
    *,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Cronbach's alpha (1951) internal consistency with Feldt (1965) confidence interval.

    ``matrix`` has shape ``(n_respondents, k_items)``.
    """
    if not math.isfinite(confidence) or not (0.0 < confidence < 1.0):
        raise ValueError("Require finite 0 < confidence < 1.")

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

    max_abs = float(np.max(np.abs(arr)))
    scale = max_abs if max_abs > _SCALE_GUARD_THRESHOLD else 1.0
    arr_s = arr / scale if scale != 1.0 else arr

    item_vars_s = np.var(arr_s, axis=0, ddof=1)
    sum_item_vars_s = float(np.sum(item_vars_s))
    total_scores_s = np.sum(arr_s, axis=1)
    total_var_s = float(np.var(total_scores_s, ddof=1))
    if not math.isfinite(total_var_s) or total_var_s <= 0.0:
        raise ValueError("Total score variance is zero; Cronbach's alpha is undefined.")

    alpha_val = float((k / (k - 1.0)) * (1.0 - sum_item_vars_s / total_var_s))

    # Feldt (1965) F-distribution confidence interval for Cronbach's alpha
    tail = (1.0 - confidence) / 2.0
    df1 = n - 1
    df2 = (n - 1) * (k - 1)
    f_upper = float(stats.f.ppf(1.0 - tail, df1, df2))
    f_lower = float(stats.f.ppf(tail, df1, df2))
    ci_low = float(1.0 - (1.0 - alpha_val) * f_upper)
    ci_high = float(1.0 - (1.0 - alpha_val) * f_lower)

    scale_sq = (scale * scale) if scale == 1.0 else (
        float("inf") if scale > 1e153 else scale * scale
    )
    return {
        "method": "cronbach_alpha",
        "n": n,
        "n_items": k,
        "alpha": alpha_val,
        "confidence": float(confidence),
        "ci_low": ci_low,
        "ci_high": ci_high,
        "sum_item_variances": _finite_or_none(sum_item_vars_s * scale_sq),
        "total_variance": _finite_or_none(total_var_s * scale_sq),
        "item_variances": [_finite_or_none(float(v) * scale_sq) for v in item_vars_s],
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
