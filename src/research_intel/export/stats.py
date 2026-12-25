"""Pure scipy/numpy academic statistical tests (Wilson CI, chi2/Fisher, McNemar, Holm, kappa, PRF1).

Methodological references:
    wilson_ci          Wilson (1927)
    holm               Holm (1979)
    mcnemar_test       McNemar (1947)
    cohen_kappa        Cohen (1960); Fleiss, Cohen, & Everitt (1969) SE
    prf1               Precision, recall, F1 with Wilson 95% CIs
    association_test   Pearson chi-square / Fisher exact test
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
from scipy import stats


@dataclass(frozen=True)
class Proportion:
    """Proportion point estimate with Wilson score confidence interval."""

    successes: int
    n: int
    estimate: float
    low: float
    high: float
    method: str = "wilson"
    confidence: float = 0.95


def wilson_ci(successes: int, n: int, confidence: float = 0.95) -> Proportion:
    """Exact closed-form Wilson (1927) score interval for a binomial proportion."""
    if n <= 0 or not 0 <= successes <= n:
        raise ValueError("Require n > 0 and 0 <= successes <= n.")
    if not math.isfinite(confidence) or not (0.0 < confidence < 1.0):
        raise ValueError("Require finite 0 < confidence < 1.")

    p_hat = successes / n
    z = float(stats.norm.ppf(1.0 - (1.0 - confidence) / 2.0))
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p_hat + z2 / (2.0 * n)) / denom
    half = (z / denom) * math.sqrt((p_hat * (1.0 - p_hat) / n) + (z2 / (4.0 * n * n)))
    low = max(0.0, center - half)
    high = min(1.0, center + half)
    return Proportion(
        successes=successes,
        n=n,
        estimate=p_hat,
        low=float(low),
        high=float(high),
        method="wilson",
        confidence=confidence,
    )


def worst_case_margin(n: int, confidence: float = 0.95) -> float:
    """Normal-approximation half-width at p=0.5 (for sample-size planning)."""
    if n <= 0:
        raise ValueError("Require n > 0.")
    if not math.isfinite(confidence) or not (0.0 < confidence < 1.0):
        raise ValueError("Require finite 0 < confidence < 1.")
    z = float(stats.norm.ppf(1.0 - (1.0 - confidence) / 2.0))
    return float(z * math.sqrt(0.25 / n))


def holm(pvalues: Sequence[float], alpha: float = 0.05) -> list[dict[str, Any]]:
    """Holm-Bonferroni (1979) step-down multiple-testing adjustment."""
    if not math.isfinite(alpha) or not (0.0 <= alpha <= 1.0):
        raise ValueError("alpha must be finite and within [0, 1].")
    m = len(pvalues)
    if m == 0:
        return []
    cleaned: list[float] = []
    for idx, raw_p in enumerate(pvalues):
        p_val = float(raw_p)
        if not math.isfinite(p_val) or p_val < 0.0 or p_val > 1.0:
            raise ValueError(
                f"pvalues[{idx}]={raw_p!r} is invalid; all p-values must be finite and in [0, 1]."
            )
        cleaned.append(p_val)

    indexed = sorted(enumerate(cleaned), key=lambda pair: pair[1])
    adjusted = [0.0] * m
    running_max = 0.0
    for rank, (orig_idx, p_val) in enumerate(indexed):
        cand = (m - rank) * p_val
        running_max = min(1.0, max(running_max, cand))
        adjusted[orig_idx] = running_max

    return [
        {"p": float(p), "p_holm": float(adj), "reject": bool(adj <= alpha)}
        for p, adj in zip(cleaned, adjusted, strict=True)
    ]


def mcnemar_test(both_yes: int, only_a: int, only_b: int, both_no: int) -> dict[str, Any]:
    """Paired binary McNemar (1947) test (exact binomial when discordant pairs < 25)."""
    if any(v < 0 for v in (both_yes, only_a, only_b, both_no)):
        raise ValueError("Contingency counts must be non-negative.")
    table = [[both_yes, only_a], [only_b, both_no]]
    discordant = only_a + only_b
    exact = discordant < 25

    if exact:
        k = min(only_a, only_b)
        pvalue = 1.0 if discordant == 0 else float(
            stats.binomtest(k, discordant, 0.5, alternative="two-sided").pvalue
        )
        statistic = float(k)
    else:
        diff = abs(only_a - only_b)
        statistic = float(((max(0.0, diff - 1.0)) ** 2) / discordant)
        pvalue = float(stats.chi2.sf(statistic, df=1))

    return {
        "table": table,
        "exact": exact,
        "statistic": statistic,
        "p": pvalue,
    }


def cohen_kappa(
    labels_a: Sequence[Any],
    labels_b: Sequence[Any],
    *,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Unweighted Cohen's kappa (1960) with Fleiss-Cohen-Everitt (1969) asymptotic CI."""
    if not math.isfinite(confidence) or not (0.0 < confidence < 1.0):
        raise ValueError("Require finite 0 < confidence < 1.")
    if len(labels_a) != len(labels_b) or not labels_a:
        raise ValueError("Label sequences must be non-empty and have equal length.")
    cats = sorted(set(labels_a) | set(labels_b), key=str)
    idx = {cat: i for i, cat in enumerate(cats)}
    k = len(cats)
    table = np.zeros((k, k), dtype=int)
    for a, b in zip(labels_a, labels_b, strict=True):
        table[idx[a], idx[b]] += 1

    n = int(table.sum())
    probs = table.astype(float) / n
    row_marg = probs.sum(axis=1)
    col_marg = probs.sum(axis=0)

    p_o = float(np.trace(probs))
    p_e = float(np.dot(row_marg, col_marg))

    kappa: float | None
    ci: tuple[float, float] | None
    note: str | None = None
    if math.isclose(1.0 - p_e, 0.0, abs_tol=1e-12):
        kappa = None
        ci = None
        note = (
            "Chance agreement p_e == 1.0 (zero rating variance / 0/0); "
            "Cohen's kappa is undefined. Report observed agreement, PABAK, or Gwet's AC1."
        )
    else:
        one_minus_pe = 1.0 - p_e
        kappa = (p_o - p_e) / one_minus_pe
        one_minus_k = 1.0 - kappa

        # Fleiss, Cohen, & Everitt (1969) asymptotic variance for unweighted kappa
        diag_term = sum(
            float(probs[i, i]) * ((1.0 - (row_marg[i] + col_marg[i]) * one_minus_k) ** 2)
            for i in range(k)
        )
        off_diag_term = 0.0
        for i in range(k):
            for j in range(k):
                if i != j and probs[i, j] > 0.0:
                    off_diag_term += float(probs[i, j]) * ((col_marg[i] + row_marg[j]) ** 2)
        off_diag_term *= one_minus_k ** 2
        c_term = (kappa - p_e * one_minus_k) ** 2
        var_kappa = max(0.0, (diag_term + off_diag_term - c_term) / (n * (one_minus_pe ** 2)))
        se_kappa = math.sqrt(var_kappa)
        z = float(stats.norm.ppf(1.0 - (1.0 - confidence) / 2.0))
        ci = (
            max(-1.0, float(kappa - z * se_kappa)),
            min(1.0, float(kappa + z * se_kappa)),
        )

    out: dict[str, Any] = {
        "categories": cats,
        "table": table.tolist(),
        "raw_agreement": p_o,
        "kappa": None if kappa is None else float(kappa),
        "confidence": float(confidence),
        "kappa_ci": ci,
        "n": n,
    }
    if math.isclose(confidence, 0.95, abs_tol=1e-12):
        out["kappa_ci95"] = ci
    if note is not None:
        out["note"] = note
    return out


def prf1(tp: int, fp: int, fn: int) -> dict[str, Any]:
    """Precision, recall, and F1 score with Wilson 95% confidence intervals (RFC-8259 finite)."""
    if any(v < 0 for v in (tp, fp, fn)):
        raise ValueError("Confusion counts tp, fp, fn must be non-negative.")
    precision: float | None = (tp / (tp + fp)) if (tp + fp) > 0 else None
    recall: float | None = (tp / (tp + fn)) if (tp + fn) > 0 else None
    f1: float | None = (
        (2.0 * tp) / (2.0 * tp + fp + fn) if (2 * tp + fp + fn) > 0 else None
    )
    out: dict[str, Any] = {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": precision,
        "recall": recall,
        "f1": f1,
    }
    if tp + fp:
        out["precision_ci95"] = asdict(wilson_ci(tp, tp + fp))
    if tp + fn:
        out["recall_ci95"] = asdict(wilson_ci(tp, tp + fn))
    return out


def association_test(table: Sequence[Sequence[int]]) -> dict[str, Any]:
    """Categorical association test on r x c contingency table (Fisher exact for sparse 2x2)."""
    arr = np.asarray(table, dtype=int)
    if arr.ndim != 2 or arr.shape[0] < 2 or arr.shape[1] < 2:
        raise ValueError("Contingency table must be at least 2x2.")
    if (arr < 0).any():
        raise ValueError("Contingency counts must be non-negative.")
    if int(arr.sum()) == 0:
        raise ValueError("Contingency table cannot be all zeros.")

    has_zero_marginal = bool((arr.sum(axis=1) == 0).any() or (arr.sum(axis=0) == 0).any())
    if has_zero_marginal:
        if arr.shape == (2, 2):
            _, p_exact = stats.fisher_exact(arr)
            return {
                "method": "fisher_exact",
                "p": float(p_exact),
                "sparse": True,
                "note": (
                    "Degenerate 2x2 table with zero row or column marginal; "
                    "evaluated via Fisher exact test."
                ),
            }
        raise ValueError(
            "Contingency table contains an all-zero row or column; "
            "chi-square expected frequencies would be zero."
        )

    chi2, p, dof, expected = stats.chi2_contingency(arr)
    sparse = bool((expected < 5).any())
    if sparse and arr.shape == (2, 2):
        _, p_exact = stats.fisher_exact(arr)
        return {
            "method": "fisher_exact",
            "p": float(p_exact),
            "sparse": True,
        }
    return {
        "method": "chi2",
        "statistic": float(chi2),
        "dof": int(dof),
        "p": float(p),
        "sparse": sparse,
        "note": (
            "Sparse r x c contingency table: consider exact or permutation follow-up test."
            if sparse
            else ""
        ),
    }
