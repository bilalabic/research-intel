"""Pure-stdlib statistical primitives shared by ``audit`` and ``export`` (zero scipy/numpy).

Centralizing stdlib-only proportion intervals (:func:`wilson_ci`, :func:`worst_case_margin`)
and inter-rater agreement statistics (:func:`pabak`, :func:`gwet_ac1`,
:func:`cohen_kappa_table`) in ``core.stats_primitives`` breaks the ``audit <-> export``
subpackage cycle while keeping ``export.stats`` and ``export.stats_agreement`` 100%
backward-compatible facades.
"""

from __future__ import annotations

import math
from collections.abc import Hashable, Sequence
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any

_STD_NORM = NormalDist()

# ---------------------------------------------------------------------------
# Binomial proportion confidence intervals (Wilson 1927)
# ---------------------------------------------------------------------------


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
    z = float(_STD_NORM.inv_cdf(1.0 - (1.0 - confidence) / 2.0))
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
    z = float(_STD_NORM.inv_cdf(1.0 - (1.0 - confidence) / 2.0))
    return float(z * math.sqrt(0.25 / n))


# ---------------------------------------------------------------------------
# Inter-rater agreement robust to the kappa prevalence paradox (PABAK / AC1)
# ---------------------------------------------------------------------------

KAPPA_PREVALENCE_PARADOX_WARNING = "KAPPA_PREVALENCE_PARADOX_WARNING"

#: Observed agreement at or above which a low kappa is considered paradoxical.
PARADOX_MIN_OBSERVED_AGREEMENT = 0.80
#: Minimum gap ``p_o - kappa`` that triggers the paradox warning.
PARADOX_MIN_GAP = 0.30

_MAX_CELL = 10**12


def _coerce_count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Contingency counts must be numeric integers, got {value!r}.")
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            raise ValueError(f"Contingency counts must be finite integers, got {value!r}.")
        value = int(value)
    if value < 0 or value > _MAX_CELL:
        raise ValueError(f"Contingency counts must be within [0, {_MAX_CELL}], got {value!r}.")
    return int(value)


def _coerce_table(table: Sequence[Sequence[Any]]) -> list[list[int]]:
    if not isinstance(table, Sequence) or isinstance(table, (str, bytes)):
        raise ValueError("Contingency table must be a square nested sequence of counts.")
    rows = [list(row) for row in table]
    q = len(rows)
    if q < 2:
        raise ValueError("Agreement statistics require at least 2 rating categories.")
    if any(len(row) != q for row in rows):
        raise ValueError("Contingency table must be square (q x q).")
    out = [[_coerce_count(cell) for cell in row] for row in rows]
    if sum(sum(row) for row in out) <= 0:
        raise ValueError("Contingency table must contain at least one rated subject.")
    return out


def contingency_table(
    ratings_a: Sequence[Hashable],
    ratings_b: Sequence[Hashable],
    *,
    categories: Sequence[Hashable] | None = None,
) -> tuple[list[Hashable], list[list[int]]]:
    """Build a ``q x q`` table (rows = rater A, columns = rater B) from paired ratings."""
    if len(ratings_a) != len(ratings_b):
        raise ValueError("Paired rating sequences must have equal length.")
    if not ratings_a:
        raise ValueError("Paired rating sequences must be non-empty.")
    if categories is None:
        cats: list[Hashable] = sorted(set(ratings_a) | set(ratings_b), key=str)
    else:
        cats = list(dict.fromkeys(categories))
        unknown = (set(ratings_a) | set(ratings_b)) - set(cats)
        if unknown:
            raise ValueError(
                f"Ratings contain categories outside {cats!r}: {sorted(unknown, key=str)}"
            )
    if len(cats) < 2:
        cats = [*cats, "__other__"]
    index = {cat: i for i, cat in enumerate(cats)}
    table = [[0] * len(cats) for _ in cats]
    for ra, rb in zip(ratings_a, ratings_b, strict=True):
        table[index[ra]][index[rb]] += 1
    return cats, table


def _resolve_table(
    table: Sequence[Sequence[Any]] | None,
    ratings_a: Sequence[Hashable] | None,
    ratings_b: Sequence[Hashable] | None,
    categories: Sequence[Hashable] | None,
) -> tuple[list[Hashable] | None, list[list[int]]]:
    if table is not None:
        if ratings_a is not None or ratings_b is not None:
            raise ValueError("Pass either a contingency table or paired ratings, not both.")
        return (list(categories) if categories is not None else None), _coerce_table(table)
    if ratings_a is None or ratings_b is None:
        raise ValueError("Provide a contingency table or both ratings_a and ratings_b.")
    cats, built = contingency_table(ratings_a, ratings_b, categories=categories)
    return cats, _coerce_table(built)


def _marginals(t: list[list[int]]) -> tuple[int, float, list[float], list[float]]:
    n = sum(sum(row) for row in t)
    q = len(t)
    p_a = [sum(t[k]) / n for k in range(q)]
    p_b = [sum(t[r][k] for r in range(q)) / n for k in range(q)]
    return n, sum(t[k][k] for k in range(q)) / n, p_a, p_b


def cohen_kappa_table(table: Sequence[Sequence[Any]]) -> float | None:
    """Unweighted Cohen's kappa from a ``q x q`` table (``None`` when ``p_e == 1``)."""
    t = _coerce_table(table)
    _n, po, p_a, p_b = _marginals(t)
    pe = sum(a * b for a, b in zip(p_a, p_b, strict=True))
    if math.isclose(pe, 1.0, rel_tol=0.0, abs_tol=1e-12):
        return None
    return (po - pe) / (1.0 - pe)


def _paradox_warnings(
    po: float,
    kappa: float | None,
    *,
    prevalence_index: float | None,
    alternative_name: str,
    alternative_value: float,
) -> list[dict[str, Any]]:
    if po < PARADOX_MIN_OBSERVED_AGREEMENT:
        return []
    if kappa is not None and kappa > po - PARADOX_MIN_GAP:
        return []
    kappa_txt = "undefined" if kappa is None else f"{kappa:.3f}"
    pi_txt = "" if prevalence_index is None else f", prevalence index PI = {prevalence_index:.3f}"
    return [
        {
            "code": KAPPA_PREVALENCE_PARADOX_WARNING,
            "message": (
                f"High observed agreement (p_o = {po:.3f}) collides with low Cohen's kappa "
                f"({kappa_txt}){pi_txt}: kappa is deflated by skewed prevalence. Report "
                f"{alternative_name} = {alternative_value:.3f} alongside kappa."
            ),
            "observed_agreement": round(po, 6),
            "cohen_kappa": None if kappa is None else round(kappa, 6),
            "prevalence_index": None if prevalence_index is None else round(prevalence_index, 6),
        }
    ]


def pabak(
    table: Sequence[Sequence[Any]] | None = None,
    *,
    ratings_a: Sequence[Hashable] | None = None,
    ratings_b: Sequence[Hashable] | None = None,
    categories: Sequence[Hashable] | None = None,
) -> dict[str, Any]:
    """Prevalence-Adjusted Bias-Adjusted Kappa with prevalence (PI) and bias (BI) indices.

    For a binary table ``[[a, b], [c, d]]`` (rows = rater A, columns = rater B, first
    category = positive/include) this returns ``PABAK = 2 * p_o - 1``,
    ``PI = (a - d) / n`` and ``BI = (b - c) / n``.
    """
    cats, t = _resolve_table(table, ratings_a, ratings_b, categories)
    q = len(t)
    n, po, _p_a, _p_b = _marginals(t)
    value = (q * po - 1.0) / (q - 1.0)
    prevalence_index: float | None = None
    bias_index: float | None = None
    if q == 2:
        prevalence_index = (t[0][0] - t[1][1]) / n
        bias_index = (t[0][1] - t[1][0]) / n
    kappa = cohen_kappa_table(t)
    return {
        "statistic": "pabak",
        "pabak": value,
        "observed_agreement": po,
        "prevalence_index": prevalence_index,
        "bias_index": bias_index,
        "cohen_kappa": kappa,
        "n": n,
        "q": q,
        "categories": [str(c) for c in cats] if cats is not None else None,
        "table": t,
        "warnings": _paradox_warnings(
            po,
            kappa,
            prevalence_index=prevalence_index,
            alternative_name="PABAK",
            alternative_value=value,
        ),
    }


def gwet_ac1(
    table: Sequence[Sequence[Any]] | None = None,
    *,
    ratings_a: Sequence[Hashable] | None = None,
    ratings_b: Sequence[Hashable] | None = None,
    categories: Sequence[Hashable] | None = None,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Gwet's AC1 (Gwet 2008) with two-rater asymptotic SE and normal-approximation CI.

    ``AC1 = (p_a - p_e) / (1 - p_e)`` with ``p_e = 1/(q-1) * sum_k pi_k (1 - pi_k)`` and
    ``pi_k = (p_{A,k} + p_{B,k}) / 2``. The variance follows Gwet (2008, eq. for two raters)::

        v = 1 / (n (1 - p_e)^2) * [ p_a (1 - p_a)
            - 4 (1 - AC1) (1/(q-1) * sum_k p_kk (1 - pi_k) - p_a p_e)
            + 4 (1 - AC1)^2 (1/(q-1)^2 * sum_kl p_kl (1 - (pi_k + pi_l)/2)^2 - p_e^2) ]
    """
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
        raise ValueError("confidence must be a float in (0, 1).")
    if not math.isfinite(confidence) or not (0.0 < confidence < 1.0):
        raise ValueError("confidence must be a finite float in (0, 1).")
    cats, t = _resolve_table(table, ratings_a, ratings_b, categories)
    q = len(t)
    n, pa, p_a, p_b = _marginals(t)
    pi = [(a + b) / 2.0 for a, b in zip(p_a, p_b, strict=True)]
    c = 1.0 / (q - 1.0)
    pe = c * sum(p * (1.0 - p) for p in pi)
    ac1 = (pa - pe) / (1.0 - pe)

    sum_diag = c * sum((t[k][k] / n) * (1.0 - pi[k]) for k in range(q))
    sum_cross = (c**2) * sum(
        (t[k][m] / n) * (1.0 - (pi[k] + pi[m]) / 2.0) ** 2 for k in range(q) for m in range(q)
    )
    bracket = (
        pa * (1.0 - pa)
        - 4.0 * (1.0 - ac1) * (sum_diag - pa * pe)
        + 4.0 * (1.0 - ac1) ** 2 * (sum_cross - pe**2)
    )
    variance = max(0.0, bracket / (n * (1.0 - pe) ** 2))
    se = math.sqrt(variance)
    z = _STD_NORM.inv_cdf(0.5 + confidence / 2.0)
    ci_low = max(-1.0, ac1 - z * se)
    ci_high = min(1.0, ac1 + z * se)

    kappa = cohen_kappa_table(t)
    pabak_value = (q * pa - 1.0) / (q - 1.0)
    prevalence_index = (t[0][0] - t[1][1]) / n if q == 2 else None
    return {
        "statistic": "gwet_ac1",
        "ac1": ac1,
        "se": se,
        "confidence": float(confidence),
        "ci_low": ci_low,
        "ci_high": ci_high,
        "observed_agreement": pa,
        "chance_agreement": pe,
        "cohen_kappa": kappa,
        "pabak": pabak_value,
        "prevalence_index": prevalence_index,
        "n": n,
        "q": q,
        "categories": [str(cat) for cat in cats] if cats is not None else None,
        "table": t,
        "ci_method": "normal_approximation",
        "warnings": _paradox_warnings(
            pa,
            kappa,
            prevalence_index=prevalence_index,
            alternative_name="Gwet's AC1",
            alternative_value=ac1,
        ),
    }


__all__ = [
    "KAPPA_PREVALENCE_PARADOX_WARNING",
    "PARADOX_MIN_GAP",
    "PARADOX_MIN_OBSERVED_AGREEMENT",
    "Proportion",
    "cohen_kappa_table",
    "contingency_table",
    "gwet_ac1",
    "pabak",
    "wilson_ci",
    "worst_case_margin",
]
