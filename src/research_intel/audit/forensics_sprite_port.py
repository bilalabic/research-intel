"""Clean-room MIT Advanced Forensics: SPRITE, Carlisle-Stouffer & PORT (Wave 4B).

Independent clean-room implementation written strictly from published mathematical
definitions (stdlib + lazy ``numpy`` / ``scipy.stats`` only; imports shared numeric and
table helpers solely from :mod:`research_intel.audit.forensics_numeric`).

Checks implemented here:
    - Bounded seeded pure-NumPy SPRITE (Heathers et al. 2018)
    - Carlisle-Stouffer RCT baseline randomization check (Carlisle 2017; Bolland et al.)
    - PORT correlation-matrix PSD (Weyl perturbation bound) & 3x3 Cauchy-Schwarz check
    - Markdown scanners for SPRITE, PORT correlation matrices, and RCT Table 1 baselines
"""

from __future__ import annotations

import bisect
import math
import re
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal, localcontext
from typing import Any, Literal

from research_intel.audit.forensics_numeric import (
    _DEC_TOL,
    _METRIC_COL_RE,
    _SUBTOTAL_RE,
    _TOTAL_LABEL_RE,
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    Severity,
    _clean_cell,
    _dec_str,
    _decimals_of,
    _excerpt,
    _extract_cell_msd,
    _extract_inferred_scale_bounds,
    _fmt_opt_float,
    _half_ulp_of,
    _iter_para_n_m_sd,
    _LineIndex,
    _make_finding,
    _numpy,
    _paragraph_spans,
    _parse_dec,
    _parse_pos_int_tok,
    _parse_subgroup_entry,
    _quantize_dec,
    _safe_float,
    _scipy_stats,
    _to_decimal,
    _validate_pos_int,
    _validate_rounding,
    bhatia_davis_check,
)

# ---------------------------------------------------------------------------
# 8. Bounded Seeded Pure-NumPy SPRITE (Heathers et al. 2018)
# ---------------------------------------------------------------------------

_SPRITE_EXACT_SUM_SPAN = 256
_SPRITE_LARGE_N_SUM_SAMPLES = 24
_SPRITE_STALL_CAP = 250
_SPRITE_TEXT_MAX_N = 500


class SpriteResult(dict[str, Any]):
    """Structured JSON-serializable result for :func:`sprite_check`."""

    @property
    def status(self) -> str:
        return str(self["status"])

    @property
    def consistent(self) -> bool | None:
        val = self.get("consistent")
        return None if val is None else bool(val)

    @property
    def solutions(self) -> list[list[int | float]]:
        return list(self["solutions"])

    @property
    def solutions_found(self) -> int:
        return int(self["solutions_found"])

    @property
    def skewness_range(self) -> list[float] | None:
        val = self.get("skewness_range")
        return None if val is None else list(val)

    @property
    def kurtosis_range(self) -> list[float] | None:
        val = self.get("kurtosis_range")
        return None if val is None else list(val)

    @property
    def bimodality_range(self) -> list[float] | None:
        val = self.get("bimodality_range")
        return None if val is None else list(val)

    @property
    def boundary_pileup_range(self) -> list[float] | None:
        val = self.get("boundary_pileup_range")
        return None if val is None else list(val)

    @property
    def n(self) -> int:
        return int(self["n"])

    @property
    def mean(self) -> str:
        return str(self["mean"])

    @property
    def sd(self) -> str:
        return str(self["sd"])

    @property
    def scale_min(self) -> int:
        return int(self["scale_min"])

    @property
    def scale_max(self) -> int:
        return int(self["scale_max"])

    @property
    def seed(self) -> int:
        return int(self["seed"])

    @property
    def reason(self) -> str | None:
        val = self.get("reason")
        return None if val is None else str(val)

    @property
    def restarts_run(self) -> int:
        return int(self["restarts_run"])

    @property
    def iterations_used(self) -> int:
        return int(self["iterations_used"])

    @property
    def elapsed_ms(self) -> float:
        return float(self["elapsed_ms"])

    def to_dict(self) -> dict[str, Any]:
        return dict(self)


def _validate_int_bound(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer scale bound (not bool).")
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        if value.is_finite() and value == value.to_integral_value():
            return int(value)
        raise ValueError(f"{name} must be an integer scale bound; got {value!r}.")
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        raise ValueError(f"{name} must be an integer scale bound; got {value!r}.")
    raise ValueError(f"{name} must be an integer scale bound; got {type(value).__name__}.")


def _is_eisenstein_norm_local(k: int) -> bool:
    """Return True iff ``k`` is representable as ``u^2 + u*v + v^2`` (integers ``u, v``)."""
    if k < 0:
        return False
    if k == 0:
        return True
    rem = k
    e2 = 0
    while rem % 2 == 0:
        rem //= 2
        e2 += 1
    if e2 % 2 != 0:
        return False
    while rem % 3 == 0:
        rem //= 3
    limit = min(math.isqrt(rem), 100_000)
    p = 5
    while p <= limit and rem > 1:
        if rem % p == 0:
            exp = 0
            while rem % p == 0:
                rem //= p
                exp += 1
            if p % 3 == 2 and exp % 2 != 0:
                return False
            limit = min(math.isqrt(rem), 100_000)
        q = p + 2
        if q <= limit and rem % q == 0:
            exp = 0
            while rem % q == 0:
                rem //= q
                exp += 1
            if q % 3 == 2 and exp % 2 != 0:
                return False
            limit = min(math.isqrt(rem), 100_000)
        p += 6
    return not (rem > 1 and rem % 3 == 2)


def _sprite_sum_matches_mean(
    s_sum: int,
    g: int,
    m_dec: Decimal,
    m_int: int,
    d_m: int,
    p_m: int,
    rounding: str,
) -> bool:
    """Exact integer/Decimal check whether ``s_sum / g`` rounds to ``m_dec``."""
    diff = 2 * (s_sum * p_m - m_int * g)
    if abs(diff) < g:
        return True
    if abs(diff) > g:
        return False
    if rounding == "up_or_down":
        return True
    exact_tie = Decimal(2 * m_int + (1 if diff == g else -1)) / Decimal(2 * p_m)
    return _quantize_dec(exact_tie, d_m, rounding) == m_dec


def _sprite_sum_bounds(
    m_dec: Decimal,
    d_m: int,
    g: int,
    lo_sum: int,
    hi_sum: int,
    rounding: str,
) -> tuple[int, int]:
    """Exact feasible integer grand-sum interval ``[s_lo, s_hi]`` inside ``[lo_sum, hi_sum]``."""
    p_m = 10**d_m
    m_int = int(m_dec.scaleb(d_m))
    den = 2 * p_m
    num_lo = g * (2 * m_int - 1)
    num_hi = g * (2 * m_int + 1)
    s_lo = max(lo_sum, -((-num_lo) // den))
    s_hi = min(hi_sum, num_hi // den)
    if rounding != "up_or_down":
        while s_lo <= s_hi and not _sprite_sum_matches_mean(
            s_lo, g, m_dec, m_int, d_m, p_m, rounding
        ):
            s_lo += 1
        while s_hi >= s_lo and not _sprite_sum_matches_mean(
            s_hi, g, m_dec, m_int, d_m, p_m, rounding
        ):
            s_hi -= 1
    return s_lo, s_hi


def _sprite_c_matches_sd(
    c_val: int,
    s_sum: int,
    n: int,
    items: int,
    ddof: int,
    sd_int: int,
    p_s: int,
    rounding: str,
) -> bool:
    """Exact integer arithmetic check whether SD from ``(S, C)`` rounds to ``sd``."""
    ss_num = n * c_val - s_sum * s_sum
    if ss_num < 0:
        return False
    lhs = 4 * (p_s * p_s) * ss_num
    denom = n * (n - ddof) * (items * items)
    rhs_lo = 0 if sd_int == 0 else denom * ((2 * sd_int - 1) ** 2)
    rhs_hi = denom * ((2 * sd_int + 1) ** 2)
    if lhs < rhs_lo or lhs > rhs_hi:
        return False
    if sd_int == 0:
        if lhs < rhs_hi:
            return True
        return rounding in {"up_or_down", "half_down", "half_even"}
    if rhs_lo < lhs < rhs_hi:
        return True
    if lhs == rhs_lo:
        if rounding in {"up_or_down", "half_up"}:
            return True
        if rounding == "half_down":
            return False
        return sd_int % 2 == 0
    if rounding in {"up_or_down", "half_down"}:
        return True
    if rounding == "half_up":
        return False
    return sd_int % 2 == 0


def _sprite_discrete_c_extrema(s_sum: int, n: int, lo_eff: int, hi_eff: int) -> tuple[int, int]:
    """Exact ``(C_min, C_max)`` for sum-of-squares of ``n`` ints in ``[lo_eff, hi_eff]``."""
    q, r = divmod(s_sum, n)
    c_min = n * q * q + 2 * q * r + r
    width = hi_eff - lo_eff
    excess = s_sum - n * lo_eff
    a, b = divmod(excess, width)
    c_max = n * lo_eff * lo_eff + 2 * lo_eff * excess + a * width * width + b * b
    return c_min, c_max


def _sprite_feasible_c_interval(
    s_sum: int,
    n: int,
    items: int,
    lo_eff: int,
    hi_eff: int,
    ddof: int,
    sd_int: int,
    p_s: int,
    rounding: str,
) -> tuple[int, int, int, int] | None:
    """Return ``(c_lo, c_hi, c_min, c_max)`` with parity ``c == s_sum (mod 2)``, or None."""
    c_min, c_max = _sprite_discrete_c_extrema(s_sum, n, lo_eff, hi_eff)
    denom = n * (n - ddof) * (items * items)
    rhs_lo = 0 if sd_int == 0 else denom * ((2 * sd_int - 1) ** 2)
    rhs_hi = denom * ((2 * sd_int + 1) ** 2)
    a_coef = 4 * (p_s * p_s) * n
    s_sq_term = 4 * (p_s * p_s) * (s_sum * s_sum)

    c_lo_raw = -((-(rhs_lo + s_sq_term)) // a_coef)
    c_hi_raw = (rhs_hi + s_sq_term) // a_coef
    c_lo = max(c_min, c_lo_raw)
    c_hi = min(c_max, c_hi_raw)
    if c_lo > c_hi:
        return None
    if rounding != "up_or_down":
        while c_lo <= c_hi and not _sprite_c_matches_sd(
            c_lo, s_sum, n, items, ddof, sd_int, p_s, rounding
        ):
            c_lo += 1
        while c_hi >= c_lo and not _sprite_c_matches_sd(
            c_hi, s_sum, n, items, ddof, sd_int, p_s, rounding
        ):
            c_hi -= 1
    if c_lo % 2 != s_sum % 2:
        c_lo += 1
    if c_hi % 2 != s_sum % 2:
        c_hi -= 1
    if c_lo > c_hi:
        return None

    # Exact small-n quadratic-form feasibility guards (n=2 and n=3).
    if n == 2:
        found_n2 = False
        c_first = c_lo
        c_last = c_hi
        if c_hi - c_lo <= 5000:
            hits_n2: list[int] = []
            for c_val in range(c_lo, c_hi + 1, 2):
                v = 2 * c_val - s_sum * s_sum
                if v < 0:
                    continue
                d_root = math.isqrt(v)
                if d_root * d_root != v or (s_sum - d_root) % 2 != 0:
                    continue
                y1 = (s_sum - d_root) // 2
                y2 = (s_sum + d_root) // 2
                if lo_eff <= y1 <= y2 <= hi_eff:
                    hits_n2.append(c_val)
            if not hits_n2:
                return None
            c_first, c_last = hits_n2[0], hits_n2[-1]
            found_n2 = True
        if found_n2:
            return c_first, c_last, c_min, c_max
    elif n == 3 and c_hi - c_lo <= 2000:
        if not any(
            (3 * c_val - s_sum * s_sum) >= 0
            and (3 * c_val - s_sum * s_sum) % 2 == 0
            and _is_eisenstein_norm_local((3 * c_val - s_sum * s_sum) // 2)
            for c_val in range(c_lo, c_hi + 1, 2)
        ):
            return None

    return c_lo, c_hi, c_min, c_max


def _sprite_init_counts(
    mode: str,
    s_sum: int,
    n: int,
    lo_eff: int,
    hi_eff: int,
    rng: Any,
) -> dict[int, int]:
    """Build an initial bounded integer multiset with exact sum ``s_sum``."""
    width = hi_eff - lo_eff
    if mode == "concentrated":
        q, r = divmod(s_sum, n)
        counts: dict[int, int] = {}
        if n - r > 0:
            counts[q] = n - r
        if r > 0:
            counts[q + 1] = r
        return counts

    if mode == "extreme":
        excess = s_sum - n * lo_eff
        a, b = divmod(excess, width)
        counts = {}
        if a > 0:
            counts[hi_eff] = a
        if b > 0:
            counts[lo_eff + b] = counts.get(lo_eff + b, 0) + 1
            rem_lo = n - a - 1
        else:
            rem_lo = n - a
        if rem_lo > 0:
            counts[lo_eff] = counts.get(lo_eff, 0) + rem_lo
        return counts

    if mode == "left_skew":
        q = s_sum // n
        t = min(hi_eff, q + max(1, width // 3))
        if n * t >= s_sum and t > lo_eff:
            deficit = n * t - s_sum
            step = t - lo_eff
            c_lo, rem = divmod(deficit, step)
            c_t = n - c_lo - (1 if rem > 0 else 0)
            if c_t >= 0:
                counts = {}
                if c_lo > 0:
                    counts[lo_eff] = c_lo
                if rem > 0:
                    counts[t - rem] = counts.get(t - rem, 0) + 1
                if c_t > 0:
                    counts[t] = counts.get(t, 0) + c_t
                return counts
        return _sprite_init_counts("extreme", s_sum, n, lo_eff, hi_eff, rng)

    if mode == "right_skew":
        q = s_sum // n
        t = max(lo_eff, q - max(1, width // 3))
        if n * t <= s_sum and t < hi_eff:
            excess = s_sum - n * t
            step = hi_eff - t
            c_hi, rem = divmod(excess, step)
            c_t = n - c_hi - (1 if rem > 0 else 0)
            if c_t >= 0:
                counts = {}
                if c_hi > 0:
                    counts[hi_eff] = c_hi
                if rem > 0:
                    counts[t + rem] = counts.get(t + rem, 0) + 1
                if c_t > 0:
                    counts[t] = counts.get(t, 0) + c_t
                return counts
        return _sprite_init_counts("concentrated", s_sum, n, lo_eff, hi_eff, rng)

    # Random bounded vector adjusted to exact integer sum s_sum via deterministic NumPy RNG.
    np = _numpy()
    arr = rng.integers(lo_eff, hi_eff + 1, size=n, dtype=np.int64)
    diff = int(s_sum - int(arr.sum()))
    if diff > 0:
        order = rng.permutation(n)
        for idx in order:
            room = hi_eff - int(arr[idx])
            if room <= 0:
                continue
            step = room if room < diff else diff
            arr[idx] += step
            diff -= step
            if diff == 0:
                break
    elif diff < 0:
        need = -diff
        order = rng.permutation(n)
        for idx in order:
            room = int(arr[idx]) - lo_eff
            if room <= 0:
                continue
            step = room if room < need else need
            arr[idx] -= step
            need -= step
            if need == 0:
                break
    vals, cnts = np.unique(arr, return_counts=True)
    return {int(v): int(c) for v, c in zip(vals.tolist(), cnts.tolist(), strict=True)}


def _apply_sprite_swap(
    counts: dict[int, int], v_inc: int, v_dec: int, delta: int = 1
) -> None:
    counts[v_inc] -= 1
    if counts[v_inc] == 0:
        del counts[v_inc]
    counts[v_inc + delta] = counts.get(v_inc + delta, 0) + 1
    counts[v_dec] -= 1
    if counts[v_dec] == 0:
        del counts[v_dec]
    counts[v_dec - delta] = counts.get(v_dec - delta, 0) + 1


def _counts_to_sorted_tuple(counts: Mapping[int, int]) -> tuple[int, ...]:
    out: list[int] = []
    for v in sorted(counts):
        out.extend([v] * counts[v])
    return tuple(out)


def _sprite_solution_stats(
    solutions_raw: Sequence[tuple[int, ...]],
    *,
    lo_eff: int,
    hi_eff: int,
    n: int,
) -> tuple[
    list[float] | None,
    list[float] | None,
    list[float] | None,
    list[float] | None,
]:
    if not solutions_raw:
        return None, None, None, None
    np = _numpy()
    st = _scipy_stats()
    skews: list[float] = []
    kurts: list[float] = []
    bimods: list[float] = []
    pileups: list[float] = []
    for sol in solutions_raw:
        arr = np.asarray(sol, dtype=np.float64)
        boundary_cnt = sum(1 for v in sol if v == lo_eff or v == hi_eff)
        pileups.append(boundary_cnt / float(n))
        if float(np.ptp(arr)) == 0.0:
            skews.append(0.0)
            continue
        if n >= 3:
            g1 = float(st.skew(arr, bias=False))
            if math.isfinite(g1):
                skews.append(g1)
        if n >= 4:
            g2 = float(st.kurtosis(arr, fisher=True, bias=False))
            if math.isfinite(g2):
                kurts.append(g2)
                g1_val = float(st.skew(arr, bias=False))
                denom = g2 + (3.0 * ((n - 1) ** 2)) / float((n - 2) * (n - 3))
                if math.isfinite(g1_val) and math.isfinite(denom) and denom > 1e-12:
                    b_val = (g1_val * g1_val + 1.0) / denom
                    if math.isfinite(b_val):
                        bimods.append(b_val)
        elif n == 3:
            g2_pop = float(st.kurtosis(arr, fisher=True, bias=True))
            if math.isfinite(g2_pop):
                kurts.append(g2_pop)

    skew_rng = [min(skews), max(skews)] if skews else None
    kurt_rng = [min(kurts), max(kurts)] if kurts else None
    bimod_rng = [min(bimods), max(bimods)] if bimods else None
    pileup_rng = [min(pileups), max(pileups)] if pileups else None
    return skew_rng, kurt_rng, bimod_rng, pileup_rng


def sprite_check(
    mean: Any,
    sd: Any,
    n: int,
    scale_min: int | float | Decimal,
    scale_max: int | float | Decimal,
    *,
    items: int = 1,
    max_solutions: int = 5,
    max_iterations: int = 2000,
    max_restarts: int = 12,
    seed: int = 2209,
    ddof: int = 1,
    rounding: str = "up_or_down",
) -> SpriteResult:
    """Clean-room MIT bounded seeded pure-NumPy SPRITE check (Heathers et al. 2018).

    1. Runs exact O(1) GRIM + Bhatia-Davis + discrete integer-sum/variance-extrema/parity
       pre-checks. Any mathematical impossibility returns ``status="impossible_precheck"``
       immediately (``consistent=False``).
    2. Otherwise runs bounded deterministic sum-preserving ``+1/-1`` variance-steering swaps
       seeded strictly with ``np.random.default_rng(seed)`` to reconstruct up to
       ``max_solutions`` integer distributions in ``[scale_min, scale_max]^n`` (or
       ``[items*scale_min, items*scale_max]^n`` divided by ``items``).
    3. If no distribution is found within the bounded search budget, returns
       ``status="no_solution_found"`` (``consistent=None``, advisory WARNING — never claims
       mathematical impossibility beyond exact precheck).
    """
    t0 = time.perf_counter()
    _validate_rounding(rounding)
    if ddof not in (0, 1):
        raise ValueError("ddof must be 0 or 1.")
    _validate_pos_int(n, "n", minimum=2 if ddof == 1 else 1)
    _validate_pos_int(items, "items", minimum=1)
    _validate_pos_int(max_solutions, "max_solutions", minimum=1)
    _validate_pos_int(max_iterations, "max_iterations", minimum=1)
    _validate_pos_int(max_restarts, "max_restarts", minimum=1)
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer.")
    lo_i = _validate_int_bound(scale_min, "scale_min")
    hi_i = _validate_int_bound(scale_max, "scale_max")
    if lo_i >= hi_i:
        raise ValueError("scale_min must be strictly less than scale_max.")

    m_dec = _to_decimal(mean)
    sd_dec = _to_decimal(sd)
    d_m = _decimals_of(m_dec)
    d_s = _decimals_of(sd_dec)
    g = n * items
    lo_eff = lo_i * items
    hi_eff = hi_i * items

    base_out: dict[str, Any] = {
        "test": "sprite",
        "mean": _dec_str(m_dec),
        "sd": _dec_str(sd_dec),
        "n": n,
        "items": items,
        "scale_min": lo_i,
        "scale_max": hi_i,
        "ddof": ddof,
        "rounding": rounding,
        "seed": seed,
        "max_solutions": max_solutions,
        "max_iterations": max_iterations,
        "max_restarts": max_restarts,
        "solutions_found": 0,
        "solutions": [],
        "skewness_range": None,
        "kurtosis_range": None,
        "bimodality_range": None,
        "boundary_pileup_range": None,
        "precheck": {},
        "restarts_run": 0,
        "iterations_used": 0,
        "reason": None,
    }

    def _finish(status: str, consistent: bool | None, **extra: Any) -> SpriteResult:
        out = dict(base_out)
        out.update(extra)
        out["status"] = status
        out["consistent"] = consistent
        out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return SpriteResult(out)

    # --- Phase 1: Exact mathematical impossibility pre-checks ---
    if sd_dec < 0:
        return _finish(
            "impossible_precheck",
            False,
            reason="negative SD",
            precheck={"grim_possible": None, "bhatia_davis_possible": False},
        )

    eps_m = _half_ulp_of(m_dec)
    if m_dec + eps_m < Decimal(lo_i) - _DEC_TOL or m_dec - eps_m > Decimal(hi_i) + _DEC_TOL:
        return _finish(
            "impossible_precheck",
            False,
            reason="mean outside [scale_min, scale_max]",
            precheck={"grim_possible": False, "bhatia_davis_possible": False},
        )

    s_lo, s_hi = _sprite_sum_bounds(m_dec, d_m, g, n * lo_eff, n * hi_eff, rounding)
    if s_lo > s_hi:
        return _finish(
            "impossible_precheck",
            False,
            reason="GRIM infeasible: no integer sum in scale bounds rounds to reported mean",
            precheck={
                "grim_possible": False,
                "bhatia_davis_possible": None,
                "feasible_sum_range": None,
            },
        )

    bd = bhatia_davis_check(
        m_dec, sd_dec, n, lo_i, hi_i, ddof=ddof, rounding=rounding
    )
    if bd["status"] in {"inconsistent", "impossible"}:
        return _finish(
            "impossible_precheck",
            False,
            reason="Bhatia-Davis finite-n bound exceeded on [scale_min, scale_max]",
            precheck={
                "grim_possible": True,
                "bhatia_davis_possible": False,
                "sd_max_bhatia_davis": bd.get("sd_max_exact"),
                "feasible_sum_range": [s_lo, s_hi],
            },
        )

    p_s = 10**d_s
    sd_int = int(sd_dec.scaleb(d_s))
    eps_s = _half_ulp_of(sd_dec)

    # Global O(1) minimum-variance bound for arbitrary N before enumerating sums.
    if (s_lo - 1) // n == s_hi // n:
        r_lo = s_lo % n
        r_hi = s_hi % n
        min_ss_num = min(r_lo * (n - r_lo), r_hi * (n - r_hi))
        with localcontext() as ctx:
            ctx.prec = 50
            sd_min_global = (
                Decimal(min_ss_num) / Decimal(n * (n - ddof) * items * items)
            ).sqrt()
            sd_hi_bound = sd_dec + eps_s
            min_ok = (
                sd_min_global <= sd_hi_bound + _DEC_TOL
                if rounding == "up_or_down"
                else (
                    sd_min_global < sd_hi_bound - _DEC_TOL
                    or (
                        sd_min_global <= sd_hi_bound + _DEC_TOL
                        and _quantize_dec(sd_min_global, d_s, rounding) <= sd_dec
                    )
                )
            )
        if not min_ok:
            return _finish(
                "impossible_precheck",
                False,
                reason="SD below exact discrete minimum variance for feasible integer sums",
                precheck={
                    "grim_possible": True,
                    "bhatia_davis_possible": True,
                    "sd_min_discrete": _safe_float(float(sd_min_global)),
                    "sd_max_bhatia_davis": bd.get("sd_max_exact"),
                    "feasible_sum_range": [s_lo, s_hi],
                },
            )

    # Build exact feasible (s_sum, c_lo, c_hi) targets.
    feasible_targets: list[tuple[int, int, int]] = []
    sd_min_disc: float | None = None
    sd_max_disc: float | None = None
    if s_hi - s_lo <= _SPRITE_EXACT_SUM_SPAN:
        for s_cand in range(s_lo, s_hi + 1):
            c_min_s, c_max_s = _sprite_discrete_c_extrema(s_cand, n, lo_eff, hi_eff)
            denom_f = float(n * (n - ddof) * items * items)
            sd_min_s = math.sqrt(max(0.0, float(n * c_min_s - s_cand * s_cand) / denom_f))
            sd_max_s = math.sqrt(max(0.0, float(n * c_max_s - s_cand * s_cand) / denom_f))
            sd_min_disc = sd_min_s if sd_min_disc is None else min(sd_min_disc, sd_min_s)
            sd_max_disc = sd_max_s if sd_max_disc is None else max(sd_max_disc, sd_max_s)
            iv = _sprite_feasible_c_interval(
                s_cand, n, items, lo_eff, hi_eff, ddof, sd_int, p_s, rounding
            )
            if iv is not None:
                feasible_targets.append((s_cand, iv[0], iv[1]))
        if not feasible_targets:
            return _finish(
                "impossible_precheck",
                False,
                reason="no integer sum-of-squares satisfies discrete bounds and parity (A-GRIMMER)",
                precheck={
                    "grim_possible": True,
                    "bhatia_davis_possible": True,
                    "sd_min_discrete": (
                        _safe_float(sd_min_disc) if sd_min_disc is not None else None
                    ),
                    "sd_max_discrete": (
                        _safe_float(sd_max_disc) if sd_max_disc is not None else None
                    ),
                    "feasible_sum_range": [s_lo, s_hi],
                },
            )
    else:
        # Large N: sample deterministic evenly spaced candidate sums across [s_lo, s_hi],
        # plus exact multiples of n in [s_lo, s_hi] (e.g. constant multi-item distributions).
        s_center = min(max(int(round(float(m_dec) * g)), s_lo), s_hi)
        span = s_hi - s_lo
        cand_set: set[int] = {s_lo, s_center, s_hi}
        for idx in range(1, _SPRITE_LARGE_N_SUM_SAMPLES - 1):
            cand_set.add(s_lo + (span * idx) // (_SPRITE_LARGE_N_SUM_SAMPLES - 1))
        first_q = -((-s_lo) // n)
        last_q = s_hi // n
        if first_q <= last_q:
            n_mults = last_q - first_q + 1
            if n_mults <= _SPRITE_LARGE_N_SUM_SAMPLES:
                for q_mul in range(first_q, last_q + 1):
                    cand_set.add(q_mul * n)
            else:
                q_span = last_q - first_q
                cand_set.add(first_q * n)
                cand_set.add(last_q * n)
                q_center = min(max(int(round(s_center / n)), first_q), last_q)
                cand_set.add(q_center * n)
                for idx in range(1, _SPRITE_LARGE_N_SUM_SAMPLES - 1):
                    cand_set.add(
                        (first_q + (q_span * idx) // (_SPRITE_LARGE_N_SUM_SAMPLES - 1)) * n
                    )
        for s_cand in sorted(cand_set):
            iv = _sprite_feasible_c_interval(
                s_cand, n, items, lo_eff, hi_eff, ddof, sd_int, p_s, rounding
            )
            if iv is not None:
                feasible_targets.append((s_cand, iv[0], iv[1]))
        if not feasible_targets:
            # Partial subsample only: never emit false impossible_precheck without exhaustive proof.
            return _finish(
                "no_solution_found",
                None,
                reason=(
                    f"No sampled feasible integer sum satisfied discrete variance bounds "
                    f"across partial subsample ({len(cand_set)} of {span + 1} candidate sums; "
                    "does not prove mathematical impossibility)."
                ),
                precheck={
                    "grim_possible": True,
                    "bhatia_davis_possible": True,
                    "sd_max_bhatia_davis": bd.get("sd_max_exact"),
                    "feasible_sum_range": [s_lo, s_hi],
                    "sampled_sum_count": len(cand_set),
                    "exhaustive_sum_search": False,
                },
            )

    # Order candidate sums closest to exact reported mean first for fastest convergence.
    target_sum_exact = float(m_dec) * g
    feasible_targets.sort(key=lambda t: (abs(t[0] - target_sum_exact), t[0]))

    precheck_info: dict[str, Any] = {
        "grim_possible": True,
        "bhatia_davis_possible": True,
        "sd_min_discrete": _safe_float(sd_min_disc) if sd_min_disc is not None else None,
        "sd_max_discrete": _safe_float(sd_max_disc) if sd_max_disc is not None else None,
        "sd_max_bhatia_davis": bd.get("sd_max_exact"),
        "feasible_sum_range": [s_lo, s_hi],
        "feasible_sum_count": len(feasible_targets),
    }

    # --- Phase 2: Deterministic Seeded Pure-NumPy Iterative SPRITE ---
    np = _numpy()
    rng = np.random.default_rng(seed)

    # Fast deterministic random integer buffer drawn strictly from PCG64 default_rng(seed).
    rand_buf: list[int] = []
    rand_pos = 0

    def _next_rand(upper: int) -> int:
        nonlocal rand_buf, rand_pos
        if upper <= 1:
            return 0
        if rand_pos >= len(rand_buf):
            rand_buf = rng.integers(0, 1 << 30, size=2048, dtype=np.int64).tolist()
            rand_pos = 0
        val = rand_buf[rand_pos]
        rand_pos += 1
        return val % upper

    solutions_raw: list[tuple[int, ...]] = []
    seen_solutions: set[tuple[int, ...]] = set()
    init_modes = ("concentrated", "extreme", "left_skew", "right_skew")
    restarts_run = 0
    total_iterations = 0
    sd_f = float(sd_dec)

    for restart in range(max_restarts):
        if len(solutions_raw) >= max_solutions:
            break
        restarts_run += 1
        s_sum, c_lo, c_hi = feasible_targets[restart % len(feasible_targets)]
        c_exact = int(round((n - ddof) * (items * items) * sd_f * sd_f + (s_sum * s_sum) / n))
        c_target = min(max(c_exact, c_lo), c_hi)
        if c_target % 2 != s_sum % 2:
            c_target = c_target + 1 if c_target + 1 <= c_hi else c_target - 1

        # Exact closed-form solver for n == 2 (guaranteed hit in O(1)).
        if n == 2:
            for c_val in range(c_lo, c_hi + 1, 2):
                v2 = 2 * c_val - s_sum * s_sum
                if v2 < 0:
                    continue
                d_root = math.isqrt(v2)
                if d_root * d_root == v2 and (s_sum - d_root) % 2 == 0:
                    y1 = (s_sum - d_root) // 2
                    y2 = (s_sum + d_root) // 2
                    if lo_eff <= y1 <= y2 <= hi_eff:
                        cand_t = (y1, y2)
                        if cand_t not in seen_solutions:
                            seen_solutions.add(cand_t)
                            solutions_raw.append(cand_t)
                            if len(solutions_raw) >= max_solutions:
                                break
            continue

        mode = init_modes[restart] if restart < len(init_modes) else "random"
        counts = _sprite_init_counts(mode, s_sum, n, lo_eff, hi_eff, rng)
        cur_c = sum(v * v * cnt for v, cnt in counts.items())

        best_dist = abs(cur_c - c_target)
        stall = 0
        dup_perturbs = 0
        last_move: tuple[int, int, int] | None = None

        for _step in range(max_iterations):
            if c_lo <= cur_c <= c_hi:
                sol_t = _counts_to_sorted_tuple(counts)
                if sol_t not in seen_solutions:
                    seen_solutions.add(sol_t)
                    solutions_raw.append(sol_t)
                    break
                # Already seen: apply bounded random sum-preserving perturbation to seek diversity.
                if dup_perturbs >= 2:
                    break
                dup_perturbs += 1
                moved = False
                for _ in range(3):
                    keys_now = sorted(counts)
                    inc_p = keys_now[:-1] if keys_now[-1] == hi_eff else keys_now
                    dec_p = keys_now[1:] if keys_now[0] == lo_eff else keys_now
                    if not inc_p or not dec_p:
                        break
                    vi = inc_p[_next_rand(len(inc_p))]
                    vj_cands = [
                        v
                        for v in dec_p
                        if v != vi + 1 and (v != vi or counts[vi] >= 2)
                    ]
                    if not vj_cands:
                        break
                    vj = vj_cands[_next_rand(len(vj_cands))]
                    _apply_sprite_swap(counts, vi, vj, 1)
                    cur_c += 2 * (vi - vj + 1)
                    moved = True
                if not moved:
                    break
                stall = 0
                best_dist = abs(cur_c - c_target)
                continue

            total_iterations += 1
            diff = c_target - cur_c
            keys = sorted(counts)
            chosen: tuple[int, int, int] | None = None

            if cur_c < c_lo:
                # Need to INCREASE C: require v_inc < hi_eff, v_dec > lo_eff, v_inc >= v_dec.
                inc_vals = keys[:-1] if keys[-1] == hi_eff else keys
                dec_vals = keys[1:] if keys[0] == lo_eff else keys
                if not inc_vals or not dec_vals:
                    break
                g_want = diff // 2 - 1
                exact_hits: list[tuple[int, int, int]] = []
                if 0 <= g_want <= hi_eff - lo_eff:
                    for vi in inc_vals:
                        vj = vi - g_want
                        if vj > lo_eff and vj in counts and (vj != vi or counts[vi] >= 2):
                            exact_hits.append((vi, vj, 1))
                if exact_hits:
                    chosen = exact_hits[_next_rand(len(exact_hits))]
                else:
                    cands: list[tuple[int, int, int]] = []
                    n_inc = len(inc_vals)
                    for _ in range(6):
                        vi = inc_vals[_next_rand(n_inc)]
                        hi_pos = bisect.bisect_right(dec_vals, vi)
                        if hi_pos > 0 and dec_vals[hi_pos - 1] == vi and counts[vi] < 2:
                            hi_pos -= 1
                        if hi_pos <= 0:
                            continue
                        vj = dec_vals[_next_rand(hi_pos)]
                        room = min(hi_eff - vi, vj - lo_eff)
                        gap = vi - vj
                        if room > 1 and diff > 2 * (gap + 1):
                            d_opt = int(round((-gap + math.sqrt(gap * gap + 2.0 * diff)) * 0.5))
                            d_step = min(room, max(1, d_opt))
                        else:
                            d_step = 1
                        cands.append((vi, vj, d_step))
                    if not cands:
                        for vi in inc_vals:
                            hi_pos = bisect.bisect_right(dec_vals, vi)
                            if hi_pos > 0 and dec_vals[hi_pos - 1] == vi and counts[vi] < 2:
                                hi_pos -= 1
                            for idx_j in range(hi_pos):
                                vj = dec_vals[idx_j]
                                cands.append((vi, vj, 1))
                                if len(cands) >= 12:
                                    break
                            if len(cands) >= 12:
                                break
                    if not cands:
                        break
                    if last_move is not None and len(cands) > 1:
                        inv = (
                            last_move[1] - last_move[2],
                            last_move[0] + last_move[2],
                            last_move[2],
                        )
                        filtered = [c for c in cands if c != inv]
                        if filtered:
                            cands = filtered
                    if _next_rand(100) < 15:
                        chosen = cands[_next_rand(len(cands))]
                    else:
                        chosen = min(
                            cands,
                            key=lambda mv: abs(
                                cur_c + 2 * mv[2] * (mv[0] - mv[1] + mv[2]) - c_target
                            ),
                        )
            else:
                # Need to DECREASE C: require v_dec >= v_inc + 2 (always stays in bounds).
                n_keys = len(keys)
                if n_keys < 2 or keys[-1] - keys[0] < 2:
                    break
                need = -diff
                g_want = need // 2 + 1
                exact_hits = []
                if 2 <= g_want <= hi_eff - lo_eff:
                    for vi in keys:
                        vj = vi + g_want
                        if vj in counts:
                            exact_hits.append((vi, vj, 1))
                if exact_hits:
                    chosen = exact_hits[_next_rand(len(exact_hits))]
                else:
                    cands = []
                    for _ in range(6):
                        vi = keys[_next_rand(n_keys - 1)]
                        lo_pos = bisect.bisect_left(keys, vi + 2)
                        if lo_pos >= n_keys:
                            continue
                        vj = keys[lo_pos + _next_rand(n_keys - lo_pos)]
                        gap = vj - vi
                        max_d = gap // 2
                        if max_d > 1 and need > 2 * (gap - 1):
                            max_dec = 2 * max_d * (gap - max_d)
                            if need >= max_dec:
                                d_step = max_d
                            else:
                                rad = math.sqrt(max(0.0, float(gap * gap) - 2.0 * need))
                                d_opt = int(round((gap - rad) * 0.5))
                                d_step = min(max_d, max(1, d_opt))
                        else:
                            d_step = 1
                        cands.append((vi, vj, d_step))
                    if not cands:
                        for vi in keys:
                            lo_pos = bisect.bisect_left(keys, vi + 2)
                            for idx_j in range(lo_pos, n_keys):
                                cands.append((vi, keys[idx_j], 1))
                                if len(cands) >= 12:
                                    break
                            if len(cands) >= 12:
                                break
                    if not cands:
                        break
                    if last_move is not None and len(cands) > 1:
                        inv = (
                            last_move[1] - last_move[2],
                            last_move[0] + last_move[2],
                            last_move[2],
                        )
                        filtered = [c for c in cands if c != inv]
                        if filtered:
                            cands = filtered
                    if _next_rand(100) < 15:
                        chosen = cands[_next_rand(len(cands))]
                    else:
                        chosen = min(
                            cands,
                            key=lambda mv: abs(
                                cur_c + 2 * mv[2] * (mv[0] - mv[1] + mv[2]) - c_target
                            ),
                        )

            v_inc, v_dec, d_step = chosen
            _apply_sprite_swap(counts, v_inc, v_dec, d_step)
            cur_c += 2 * d_step * (v_inc - v_dec + d_step)
            last_move = (v_inc, v_dec, d_step)

            dist = abs(cur_c - c_target)
            if dist < best_dist:
                best_dist = dist
                stall = 0
            else:
                stall += 1
                if stall >= _SPRITE_STALL_CAP:
                    break

    if not solutions_raw:
        return _finish(
            "no_solution_found",
            None,
            reason=(
                f"No matching bounded distribution found within {restarts_run} restart(s) "
                f"and {total_iterations} iteration(s) (does not prove mathematical impossibility)."
            ),
            precheck=precheck_info,
            restarts_run=restarts_run,
            iterations_used=total_iterations,
        )

    skew_rng, kurt_rng, bimod_rng, pileup_rng = _sprite_solution_stats(
        solutions_raw, lo_eff=lo_eff, hi_eff=hi_eff, n=n
    )
    formatted_solutions: list[list[int | float]] = [
        ([v / items for v in sol] if items > 1 else list(sol)) for sol in solutions_raw
    ]
    return _finish(
        "feasible",
        True,
        solutions_found=len(formatted_solutions),
        solutions=formatted_solutions,
        skewness_range=skew_rng,
        kurtosis_range=kurt_rng,
        bimodality_range=bimod_rng,
        boundary_pileup_range=pileup_rng,
        precheck=precheck_info,
        restarts_run=restarts_run,
        iterations_used=total_iterations,
    )


# ---------------------------------------------------------------------------
# 9. Carlisle-Stouffer RCT Baseline Randomization Check (Carlisle 2017)
# ---------------------------------------------------------------------------

CARLISLE_CORRELATION_CAVEAT = (
    "Caveat: Carlisle-Stouffer assumes independent baseline covariates. Correlated baseline "
    "variables (e.g., height, weight, BMI) increase variance of Stouffer Z and can produce "
    "extreme combined p-values in valid trials; verify raw randomization records and covariate "
    "correlations before concluding fabrication or broken randomization."
)


class CarlisleStoufferResult(dict[str, Any]):
    """Structured JSON-serializable result for :func:`carlisle_stouffer_check`."""

    @property
    def status(self) -> str:
        return str(self["status"])

    @property
    def consistent(self) -> bool:
        return bool(self["consistent"])

    @property
    def k(self) -> int:
        return int(self["k"])

    @property
    def z_stouffer(self) -> float:
        return float(self["z_stouffer"])

    @property
    def p_stouffer(self) -> float:
        return float(self["p_stouffer"])

    @property
    def p_similar_tail(self) -> float:
        return float(self["p_similar_tail"])

    @property
    def fisher_chi2(self) -> float:
        return float(self["fisher_chi2"])

    @property
    def fisher_df(self) -> int:
        return int(self["fisher_df"])

    @property
    def fisher_p(self) -> float:
        return float(self["fisher_p"])

    @property
    def p_values(self) -> list[float]:
        return list(self["p_values"])

    @property
    def caveat(self) -> str:
        return str(self["caveat"])

    def to_dict(self) -> dict[str, Any]:
        return dict(self)


def _baseline_groups_p_value(
    groups: Sequence[tuple[int, float, float]],
    *,
    method: Literal["welch", "student"],
) -> tuple[float, dict[str, Any]]:
    """Compute exact two-sided baseline comparison p-value for 2 or more arms."""
    st = _scipy_stats()
    g_cnt = len(groups)
    if g_cnt < 2:
        raise ValueError("Each baseline variable requires at least 2 groups.")
    for idx, (n_g, m_g, sd_g) in enumerate(groups):
        if n_g < 2:
            raise ValueError(f"Group {idx} sample size must be >= 2; got {n_g}.")
        if not (math.isfinite(m_g) and math.isfinite(sd_g)):
            raise ValueError(f"Group {idx} mean and SD must be finite.")
        if sd_g < 0.0:
            raise ValueError(f"Group {idx} SD must be non-negative; got {sd_g}.")

    # Degenerate all-zero SD handling
    if all(sd_g == 0.0 for _, _, sd_g in groups):
        all_equal = all(m_g == groups[0][1] for _, m_g, _ in groups[1:])
        p_deg = 1.0 if all_equal else 0.0
        return p_deg, {"test": "degenerate", "stat": 0.0 if all_equal else None, "df": None}

    if g_cnt == 2:
        (n1, m1, s1), (n2, m2, s2) = groups[0], groups[1]
        diff = m1 - m2
        if method == "welch":
            v1 = (s1 * s1) / float(n1)
            v2 = (s2 * s2) / float(n2)
            se2 = v1 + v2
            if se2 <= 0.0:
                return (1.0 if diff == 0.0 else 0.0), {"test": "welch_t", "stat": 0.0, "df": None}
            t_val = diff / math.sqrt(se2)
            w_den = (v1 * v1) / float(n1 - 1) + (v2 * v2) / float(n2 - 1)
            df_w = (se2 * se2) / w_den if w_den > 0.0 else float(n1 + n2 - 2)
            p_val = float(min(1.0, max(0.0, 2.0 * float(st.t.sf(abs(t_val), df_w)))))
            return p_val, {"test": "welch_t", "stat": _safe_float(t_val), "df": _safe_float(df_w)}
        df_s = float(n1 + n2 - 2)
        sp2 = ((n1 - 1) * s1 * s1 + (n2 - 1) * s2 * s2) / df_s
        se2 = sp2 * (1.0 / float(n1) + 1.0 / float(n2))
        if se2 <= 0.0:
            return (1.0 if diff == 0.0 else 0.0), {"test": "student_t", "stat": 0.0, "df": df_s}
        t_val = diff / math.sqrt(se2)
        p_val = float(min(1.0, max(0.0, 2.0 * float(st.t.sf(abs(t_val), df_s)))))
        return p_val, {"test": "student_t", "stat": _safe_float(t_val), "df": df_s}

    # Multi-group (G >= 3) one-way Welch ANOVA (Welch 1951) or Student one-way ANOVA
    use_welch = method == "welch" and all(sd_g > 0.0 for _, _, sd_g in groups)
    if use_welch:
        ws = [float(n_g) / (sd_g * sd_g) for n_g, _, sd_g in groups]
        w_sum = sum(ws)
        m_bar = sum(w * m_g for w, (_, m_g, _) in zip(ws, groups, strict=True)) / w_sum
        a_num = sum(w * ((m_g - m_bar) ** 2) for w, (_, m_g, _) in zip(ws, groups, strict=True))
        c_w = sum(
            ((1.0 - w / w_sum) ** 2) / float(n_g - 1)
            for w, (n_g, _, _) in zip(ws, groups, strict=True)
        )
        df1 = float(g_cnt - 1)
        if c_w <= 0.0:
            return 1.0, {"test": "welch_anova", "stat": 0.0, "df1": df1, "df2": None}
        df2 = float(g_cnt * g_cnt - 1) / (3.0 * c_w)
        f_val = (a_num / df1) / (1.0 + (2.0 * float(g_cnt - 2) / float(g_cnt * g_cnt - 1)) * c_w)
        p_val = float(min(1.0, max(0.0, float(st.f.sf(max(0.0, f_val), df1, df2)))))
        return p_val, {
            "test": "welch_anova",
            "stat": _safe_float(f_val),
            "df1": df1,
            "df2": _safe_float(df2),
        }

    n_tot = sum(n_g for n_g, _, _ in groups)
    m_grand = sum(float(n_g) * m_g for n_g, m_g, _ in groups) / float(n_tot)
    ss_b = sum(float(n_g) * ((m_g - m_grand) ** 2) for n_g, m_g, _ in groups)
    ss_w = sum(float(n_g - 1) * (sd_g * sd_g) for n_g, _, sd_g in groups)
    df1 = float(g_cnt - 1)
    df2 = float(n_tot - g_cnt)
    if ss_w <= 0.0:
        return (1.0 if ss_b == 0.0 else 0.0), {"test": "anova", "stat": 0.0, "df1": df1, "df2": df2}
    f_val = (ss_b / df1) / (ss_w / df2)
    p_val = float(min(1.0, max(0.0, float(st.f.sf(max(0.0, f_val), df1, df2)))))
    return p_val, {"test": "anova", "stat": _safe_float(f_val), "df1": df1, "df2": df2}


def _parse_carlisle_variable(
    item: Any,
    idx: int,
    *,
    method: Literal["welch", "student"],
) -> tuple[float, dict[str, Any]]:
    name = f"var_{idx + 1}"
    if isinstance(item, (tuple, list)):
        if len(item) == 6:
            n1 = _validate_pos_int(item[0], f"variables[{idx}].n1", minimum=2)
            m1 = float(_to_decimal(item[1]))
            sd1 = float(_to_decimal(item[2]))
            n2 = _validate_pos_int(item[3], f"variables[{idx}].n2", minimum=2)
            m2 = float(_to_decimal(item[4]))
            sd2 = float(_to_decimal(item[5]))
            p_val, meta = _baseline_groups_p_value(
                [(n1, m1, sd1), (n2, m2, sd2)], method=method
            )
            return p_val, {"name": name, "p_raw": p_val, **meta}
        raise ValueError(
            f"variables[{idx}] tuple/list must have 6 elements (n1, m1, sd1, n2, m2, sd2)."
        )

    if isinstance(item, Mapping):
        name = str(item.get("name") or item.get("variable") or name)
        if "p" in item or "p_value" in item:
            p_raw_val = item["p"] if "p" in item else item["p_value"]
            p_val = float(_to_decimal(p_raw_val))
            if not (0.0 <= p_val <= 1.0):
                raise ValueError(f"variables[{idx}] p-value must lie in [0, 1]; got {p_val}.")
            return p_val, {"name": name, "p_raw": p_val, "test": "precomputed"}
        if "groups" in item:
            raw_groups = item["groups"]
            if not isinstance(raw_groups, Sequence) or isinstance(raw_groups, (str, bytes)):
                raise ValueError(f"variables[{idx}].groups must be a sequence of group summaries.")
            parsed_groups: list[tuple[int, float, float]] = []
            for g_entry in raw_groups:
                n_g, m_d, sd_d = _parse_subgroup_entry(g_entry)
                parsed_groups.append((n_g, float(m_d), float(sd_d)))
            p_val, meta = _baseline_groups_p_value(parsed_groups, method=method)
            return p_val, {"name": name, "p_raw": p_val, "n_groups": len(parsed_groups), **meta}
        if all(k in item for k in ("n1", "m1", "sd1", "n2", "m2", "sd2")):
            n1 = _validate_pos_int(item["n1"], f"variables[{idx}].n1", minimum=2)
            m1 = float(_to_decimal(item["m1"]))
            sd1 = float(_to_decimal(item["sd1"]))
            n2 = _validate_pos_int(item["n2"], f"variables[{idx}].n2", minimum=2)
            m2 = float(_to_decimal(item["m2"]))
            sd2 = float(_to_decimal(item["sd2"]))
            p_val, meta = _baseline_groups_p_value(
                [(n1, m1, sd1), (n2, m2, sd2)], method=method
            )
            return p_val, {"name": name, "p_raw": p_val, "n_groups": 2, **meta}
        raise ValueError(
            f"variables[{idx}] dict must provide (n1,m1,sd1,n2,m2,sd2), 'groups', or 'p'."
        )

    raise ValueError(
        f"Unsupported baseline variable specification at index {idx}: {type(item).__name__}."
    )


def carlisle_stouffer_check(
    p_values: Sequence[Any] | None = None,
    *,
    variables: Sequence[Any] | None = None,
    method: Literal["welch", "student"] = "welch",
    low_threshold: float = 0.0001,
    high_threshold: float = 0.9999,
    clamp_eps: float = 1e-15,
) -> CarlisleStoufferResult:
    """Carlisle-Stouffer baseline randomization check (Carlisle 2017; Bolland et al.).

    Combines baseline Table 1 two-group or multi-group comparison p-values via exact
    Stouffer's Z:

        Z = (1 / sqrt(k)) * sum_i Phi^{-1}(1 - p_i),   p_Stouffer = 1 - Phi(Z)

    alongside Fisher's chi-squared ``-2 * sum_i ln(p_i)`` with extreme-tail clamping
    ``[clamp_eps, 1 - clamp_eps]`` (default ``1e-15 .. 1 - 1e-15``). Flags both suspiciously
    over-balanced arms (``p_Stouffer > high_threshold``) and severely imbalanced arms
    (``p_Stouffer < low_threshold``), always attaching the correlated-covariate caveat.
    """
    if method not in ("welch", "student"):
        raise ValueError(f"method must be 'welch' or 'student'; got {method!r}.")
    if isinstance(low_threshold, bool) or not isinstance(low_threshold, (int, float)):
        raise ValueError("low_threshold must be a finite float in (0, 0.5).")
    if isinstance(high_threshold, bool) or not isinstance(high_threshold, (int, float)):
        raise ValueError("high_threshold must be a finite float in (0.5, 1).")
    if isinstance(clamp_eps, bool) or not isinstance(clamp_eps, (int, float)):
        raise ValueError("clamp_eps must be a finite float in (0, 1e-6).")
    low_t = float(low_threshold)
    high_t = float(high_threshold)
    eps = float(clamp_eps)
    if not (math.isfinite(low_t) and math.isfinite(high_t) and 0.0 < low_t < 0.5 < high_t < 1.0):
        raise ValueError("Thresholds must satisfy 0 < low_threshold < 0.5 < high_threshold < 1.")
    if not (math.isfinite(eps) and 0.0 < eps < 1e-6):
        raise ValueError("clamp_eps must satisfy 0 < clamp_eps < 1e-6.")

    if p_values is not None and variables is not None:
        raise ValueError("Provide either 'p_values' or 'variables', not both.")
    if p_values is None and variables is None:
        raise ValueError("Provide either 'p_values' or 'variables'.")

    raw_ps: list[float] = []
    var_details: list[dict[str, Any]] = []
    if p_values is not None:
        if isinstance(p_values, (str, bytes)):
            raise ValueError("p_values must be a sequence of numbers, not a string.")
        for idx, val in enumerate(p_values):
            p_f = float(_to_decimal(val))
            if not (math.isfinite(p_f) and 0.0 <= p_f <= 1.0):
                raise ValueError(f"p_values[{idx}] must lie in [0, 1]; got {val!r}.")
            raw_ps.append(p_f)
            var_details.append({"name": f"var_{idx + 1}", "p_raw": p_f, "test": "precomputed"})
    else:
        if variables is None:
            raise ValueError("Provide either 'p_values' or 'variables'.")
        if isinstance(variables, (str, bytes)):
            raise ValueError("variables must be a sequence of baseline variable records.")
        for idx, item in enumerate(variables):
            p_f, meta = _parse_carlisle_variable(item, idx, method=method)
            raw_ps.append(p_f)
            var_details.append(meta)

    k = len(raw_ps)
    if k < 2:
        raise ValueError(
            f"Carlisle-Stouffer check requires at least 2 baseline variables/p-values; got {k}."
        )

    st = _scipy_stats()
    clamped_ps: list[float] = []
    z_scores: list[float] = []
    clamped_count = 0
    for p_raw, v_meta in zip(raw_ps, var_details, strict=True):
        p_c = min(1.0 - eps, max(eps, p_raw))
        if p_c != p_raw:
            clamped_count += 1
        # Numerically stable Phi^{-1}(1 - p): symmetric across 0.5 without 1-p cancellation.
        if p_c <= 0.5:
            z_i = float(st.norm.isf(p_c))
        else:
            z_i = -float(st.norm.isf(max(eps, 1.0 - p_c)))
        clamped_ps.append(p_c)
        z_scores.append(z_i)
        v_meta["p_clamped"] = p_c
        v_meta["z_i"] = _safe_float(z_i)

    z_stouffer = sum(z_scores) / math.sqrt(float(k))
    p_stouffer = float(min(1.0, max(0.0, float(st.norm.sf(z_stouffer)))))
    p_similar_tail = float(min(1.0, max(0.0, float(st.norm.cdf(z_stouffer)))))
    two_sided_extreme_p = min(1.0, 2.0 * min(p_stouffer, p_similar_tail))

    fisher_chi2 = -2.0 * sum(math.log(p_c) for p_c in clamped_ps)
    fisher_df = 2 * k
    fisher_p = float(min(1.0, max(0.0, float(st.chi2.sf(fisher_chi2, fisher_df)))))

    high_tail_tol = float(Decimal(1) - Decimal(str(high_t)))
    too_different = p_stouffer < low_t
    too_similar = p_similar_tail < high_tail_tol

    if too_different:
        status = "too_different"
        consistent = False
    elif too_similar:
        status = "too_similar"
        consistent = False
    else:
        status = "consistent"
        consistent = True

    moderate_flag: str | None = None
    if p_stouffer < 0.01:
        moderate_flag = "too_different_p_lt_0_01"
    elif p_similar_tail < 0.01:
        moderate_flag = "too_similar_p_gt_0_99"

    return CarlisleStoufferResult(
        {
            "test": "carlisle_stouffer",
            "status": status,
            "consistent": consistent,
            "k": k,
            "method": method,
            "z_stouffer": _safe_float(z_stouffer),
            "p_stouffer": _safe_float(p_stouffer),
            "p_similar_tail": _safe_float(p_similar_tail),
            "two_sided_extreme_p": _safe_float(two_sided_extreme_p),
            "fisher_chi2": _safe_float(fisher_chi2),
            "fisher_df": fisher_df,
            "fisher_p": _safe_float(fisher_p),
            "low_threshold": low_t,
            "high_threshold": high_t,
            "clamp_eps": eps,
            "clamped_count": clamped_count,
            "moderate_flag": moderate_flag,
            "p_values": raw_ps,
            "z_scores": [_safe_float(z) for z in z_scores],
            "variables": var_details,
            "caveat": CARLISLE_CORRELATION_CAVEAT,
        }
    )


# ---------------------------------------------------------------------------
# 10. PORT Correlation-Matrix Positive-Semidefiniteness (PSD) Check
# ---------------------------------------------------------------------------

_BLANK_CELL_TOKENS: frozenset[str] = frozenset({"", "-", "--", "—", "–", "n/a", "na", "."})
_CORR_STARS_RE = re.compile(r"[*†‡#a-d]+$")
_DIAG_RELIABILITY_RE = re.compile(r"^\([ ]*(?P<v>0?[.,][0-9]{1,6})[ ]*\)$")


class PortMatrixResult(dict[str, Any]):
    """Structured JSON-serializable result for :func:`port_matrix_check`."""

    @property
    def status(self) -> str:
        return str(self["status"])

    @property
    def consistent(self) -> bool | None:
        val = self.get("consistent")
        return None if val is None else bool(val)

    @property
    def k(self) -> int:
        return int(self["k"])

    @property
    def is_psd(self) -> bool | None:
        val = self.get("is_psd")
        return None if val is None else bool(val)

    @property
    def min_eigenvalue(self) -> float | None:
        val = self.get("min_eigenvalue")
        return None if val is None else float(val)

    @property
    def max_eigenvalue(self) -> float | None:
        val = self.get("max_eigenvalue")
        return None if val is None else float(val)

    @property
    def eigenvalues(self) -> list[float]:
        return list(self["eigenvalues"])

    @property
    def weyl_bound(self) -> float:
        return float(self["weyl_bound"])

    @property
    def half_ulp(self) -> float:
        return float(self["half_ulp"])

    @property
    def triangle_violations(self) -> list[dict[str, Any]]:
        return list(self["triangle_violations"])

    @property
    def asymmetry_violations(self) -> list[dict[str, Any]]:
        return list(self["asymmetry_violations"])

    @property
    def diagonal_violations(self) -> list[dict[str, Any]]:
        return list(self["diagonal_violations"])

    @property
    def out_of_bounds_violations(self) -> list[dict[str, Any]]:
        return list(self["out_of_bounds_violations"])

    def to_dict(self) -> dict[str, Any]:
        return dict(self)


def _parse_corr_entry(
    raw: Any,
    *,
    is_diagonal: bool,
    explicit_decimals: int | None,
) -> tuple[float | None, float | None, bool]:
    """Parse one correlation matrix cell -> ``(value, half_ulp, is_implicit_diag)``."""
    if raw is None:
        return (1.0, 0.0, True) if is_diagonal else (None, None, False)
    if isinstance(raw, bool):
        raise ValueError("Boolean is not a valid correlation matrix entry.")
    if isinstance(raw, int):
        hu = 0.5 * (10.0 ** (-explicit_decimals)) if explicit_decimals is not None else 0.0
        return float(raw), hu, False
    if isinstance(raw, float):
        if not math.isfinite(raw):
            raise ValueError(f"Correlation entry must be finite; got {raw!r}.")
        hu = 0.5 * (10.0 ** (-explicit_decimals)) if explicit_decimals is not None else 0.0
        return raw, hu, False
    if isinstance(raw, Decimal):
        if not raw.is_finite():
            raise ValueError(f"Correlation entry must be finite; got {raw!r}.")
        hu = (
            0.5 * (10.0 ** (-explicit_decimals))
            if explicit_decimals is not None
            else float(_half_ulp_of(raw))
        )
        return float(raw), hu, False
    if isinstance(raw, str):
        cleaned = _clean_cell(raw).strip()
        if cleaned.casefold() in _BLANK_CELL_TOKENS:
            return (1.0, 0.0, True) if is_diagonal else (None, None, False)
        if is_diagonal and _DIAG_RELIABILITY_RE.match(cleaned):
            return 1.0, 0.0, True
        stripped = _CORR_STARS_RE.sub("", cleaned).strip()
        stripped = stripped.replace("\u2212", "-").replace("\u2013", "-")
        dec_val = _to_decimal(stripped)
        hu = (
            0.5 * (10.0 ** (-explicit_decimals))
            if explicit_decimals is not None
            else float(_half_ulp_of(dec_val))
        )
        return float(dec_val), hu, False
    raise ValueError(f"Unsupported correlation entry type: {type(raw).__name__}.")


def port_matrix_check(
    matrix: Sequence[Sequence[Any]],
    *,
    labels: Sequence[str] | None = None,
    decimals: int | None = None,
    tol: float = 1e-9,
    check_triangles: bool = True,
    max_triangle_violations: int = 50,
) -> PortMatrixResult:
    """PORT correlation-matrix positive-semidefiniteness & Cauchy-Schwarz triangle check.

    Validates a reported ``k x k`` correlation matrix (full, lower-triangular, or
    upper-triangular):
    1. Diagonal entries equal ``1.0`` (blank/dash/parenthesized reliability treated as 1.0).
    2. Off-diagonal entries satisfy ``|r_ij| <= 1.0`` and symmetry when both triangles exist.
    3. Every ``3 x 3`` triple satisfies the exact angular Cauchy-Schwarz triangle inequality
       ``r_ik in [r_ij*r_jk - sqrt((1-r_ij^2)(1-r_jk^2)), r_ij*r_jk + sqrt((1-r_ij^2)(1-r_jk^2))]``
       with interval-exact rounding margins.
    4. Symmetric eigenvalues via ``np.linalg.eigvalsh`` satisfy
       ``lambda_min >= -(half_ulp * k + tol)`` (Weyl perturbation bound so legitimately
       rounded correlation matrices never false-positive).
    """
    if isinstance(matrix, (str, bytes)) or not isinstance(matrix, Sequence):
        raise ValueError("matrix must be a 2D square sequence of correlation entries.")
    k = len(matrix)
    if k < 2:
        raise ValueError(f"Correlation matrix must be at least 2x2; got {k}x{k}.")
    if decimals is not None:
        if isinstance(decimals, bool) or not isinstance(decimals, int) or decimals < 0:
            raise ValueError("decimals must be a non-negative integer.")
    if (
        isinstance(tol, bool)
        or not isinstance(tol, (int, float))
        or not math.isfinite(tol)
        or tol < 0
    ):
        raise ValueError("tol must be a non-negative finite float.")
    tol_f = float(tol)
    _validate_pos_int(max_triangle_violations, "max_triangle_violations", minimum=1)

    if labels is not None:
        if len(labels) != k:
            raise ValueError(f"labels length ({len(labels)}) must match matrix dimension ({k}).")
        var_labels = [str(lbl) for lbl in labels]
    else:
        var_labels = [f"V{i + 1}" for i in range(k)]

    for r_idx, row in enumerate(matrix):
        if isinstance(row, (str, bytes)) or not isinstance(row, Sequence) or len(row) != k:
            raise ValueError(
                f"Correlation matrix must be square ({k}x{k}); row {r_idx} has invalid shape."
            )

    parsed_vals: list[list[float | None]] = [[None] * k for _ in range(k)]
    parsed_ulps: list[list[float]] = [[0.0] * k for _ in range(k)]
    diagonal_violations: list[dict[str, Any]] = []
    out_of_bounds_violations: list[dict[str, Any]] = []
    asymmetry_violations: list[dict[str, Any]] = []

    for i in range(k):
        for j in range(k):
            val, hu, implicit_diag = _parse_corr_entry(
                matrix[i][j], is_diagonal=(i == j), explicit_decimals=decimals
            )
            parsed_vals[i][j] = val
            parsed_ulps[i][j] = hu or 0.0
            if i == j and not implicit_diag and val is not None:
                if abs(val - 1.0) > max(parsed_ulps[i][j], tol_f) + 1e-12:
                    diagonal_violations.append(
                        {
                            "index": i,
                            "label": var_labels[i],
                            "reported": val,
                            "expected": 1.0,
                        }
                    )

    # Symmetrize lower/upper triangles and collect asymmetry & |r| > 1 violations.
    sym: list[list[float | None]] = [[None] * k for _ in range(k)]
    sym_ulp: list[list[float]] = [[0.0] * k for _ in range(k)]
    for i in range(k):
        sym[i][i] = 1.0
        sym_ulp[i][i] = 0.0

    off_diag_ulps: list[float] = []
    missing_pairs = 0
    for i in range(k):
        for j in range(i + 1, k):
            v_up = parsed_vals[i][j]
            v_lo = parsed_vals[j][i]
            u_up = parsed_ulps[i][j]
            u_lo = parsed_ulps[j][i]
            if v_up is not None and v_lo is not None:
                pair_tol = max(u_up, u_lo, tol_f)
                if abs(v_up - v_lo) > pair_tol + 1e-12:
                    asymmetry_violations.append(
                        {
                            "i": i,
                            "j": j,
                            "pair": [var_labels[i], var_labels[j]],
                            "upper": v_up,
                            "lower": v_lo,
                            "diff": abs(v_up - v_lo),
                        }
                    )
                v_sym = 0.5 * (v_up + v_lo)
                u_sym = max(u_up, u_lo)
            elif v_up is not None:
                v_sym = v_up
                u_sym = u_up
            elif v_lo is not None:
                v_sym = v_lo
                u_sym = u_lo
            else:
                missing_pairs += 1
                continue

            sym[i][j] = v_sym
            sym[j][i] = v_sym
            sym_ulp[i][j] = u_sym
            sym_ulp[j][i] = u_sym
            off_diag_ulps.append(u_sym)

            if abs(v_sym) > 1.0 + tol_f:
                out_of_bounds_violations.append(
                    {
                        "i": i,
                        "j": j,
                        "pair": [var_labels[i], var_labels[j]],
                        "value": v_sym,
                    }
                )

    complete = missing_pairs == 0
    if decimals is not None:
        half_ulp = 0.5 * (10.0 ** (-decimals))
    elif off_diag_ulps:
        half_ulp = max(off_diag_ulps)
    else:
        half_ulp = 0.0
    weyl_bound = (half_ulp * float(k) + tol_f) if half_ulp > 0.0 else tol_f

    # 3x3 exact angular Cauchy-Schwarz triangle inequality check (with exact interval rounding).
    triangle_violations: list[dict[str, Any]] = []
    if check_triangles and k >= 3 and k <= 60 and not out_of_bounds_violations:
        for i in range(k):
            for j in range(i + 1, k):
                r_ij = sym[i][j]
                if r_ij is None:
                    continue
                e_ij = sym_ulp[i][j]
                lo_ij = max(-1.0, r_ij - e_ij)
                hi_ij = min(1.0, r_ij + e_ij)
                t_ij_lo = math.acos(hi_ij)
                t_ij_hi = math.acos(lo_ij)
                for m in range(j + 1, k):
                    r_jm = sym[j][m]
                    r_im = sym[i][m]
                    if r_jm is None or r_im is None:
                        continue
                    e_jm = sym_ulp[j][m]
                    e_im = sym_ulp[i][m]
                    lo_jm = max(-1.0, r_jm - e_jm)
                    hi_jm = min(1.0, r_jm + e_jm)
                    t_jm_lo = math.acos(hi_jm)
                    t_jm_hi = math.acos(lo_jm)

                    # Exact interval for r_im from r_ij in [lo_ij, hi_ij] and r_jm in [lo_jm, hi_jm]
                    theta_sum_max = min(math.pi, t_ij_hi + t_jm_hi)
                    theta_diff_min = max(0.0, t_ij_lo - t_jm_hi, t_jm_lo - t_ij_hi)
                    r_im_min_allowed = math.cos(theta_sum_max)
                    r_im_max_allowed = math.cos(theta_diff_min)

                    r_im_hi = min(1.0, r_im + e_im)
                    r_im_lo = max(-1.0, r_im - e_im)
                    if r_im_hi < r_im_min_allowed - tol_f or r_im_lo > r_im_max_allowed + tol_f:
                        pt_prod = r_ij * r_jm
                        pt_rad = math.sqrt(max(0.0, (1.0 - r_ij * r_ij) * (1.0 - r_jm * r_jm)))
                        triangle_violations.append(
                            {
                                "triple": [var_labels[i], var_labels[j], var_labels[m]],
                                "indices": [i, j, m],
                                "r_ij": r_ij,
                                "r_jk": r_jm,
                                "r_ik": r_im,
                                "allowed_range_point": [
                                    _safe_float(pt_prod - pt_rad),
                                    _safe_float(pt_prod + pt_rad),
                                ],
                                "allowed_range_with_rounding": [
                                    _safe_float(r_im_min_allowed),
                                    _safe_float(r_im_max_allowed),
                                ],
                            }
                        )
                        if len(triangle_violations) >= max_triangle_violations:
                            break
                if len(triangle_violations) >= max_triangle_violations:
                    break
            if len(triangle_violations) >= max_triangle_violations:
                break

    # Symmetric eigenvalue check via np.linalg.eigvalsh.
    eigenvalues: list[float] = []
    min_eig: float | None = None
    max_eig: float | None = None
    is_psd: bool | None = None
    if complete and not out_of_bounds_violations:
        np = _numpy()
        mat = np.array(
            [[1.0 if i == j else float(sym[i][j] or 0.0) for j in range(k)] for i in range(k)],
            dtype=np.float64,
        )
        eigs = np.linalg.eigvalsh(mat)
        eigenvalues = [float(v) for v in eigs.tolist()]
        min_eig = eigenvalues[0]
        max_eig = eigenvalues[-1]
        is_psd = min_eig >= -weyl_bound

    if diagonal_violations or out_of_bounds_violations:
        status = "impossible"
        consistent: bool | None = False
    elif is_psd is False or triangle_violations:
        status = "non_psd"
        consistent = False
    elif asymmetry_violations:
        status = "asymmetric"
        consistent = False
    elif not complete:
        status = "incomplete"
        consistent = None
    else:
        status = "consistent"
        consistent = True

    return PortMatrixResult(
        {
            "test": "port",
            "status": status,
            "consistent": consistent,
            "k": k,
            "labels": var_labels,
            "complete": complete,
            "missing_pairs": missing_pairs,
            "is_psd": is_psd,
            "min_eigenvalue": _safe_float(min_eig) if min_eig is not None else None,
            "max_eigenvalue": _safe_float(max_eig) if max_eig is not None else None,
            "eigenvalues": [_safe_float(e) for e in eigenvalues],
            "half_ulp": half_ulp,
            "weyl_bound": weyl_bound,
            "tol": tol_f,
            "diagonal_violations": diagonal_violations,
            "out_of_bounds_violations": out_of_bounds_violations,
            "asymmetry_violations": asymmetry_violations,
            "triangle_violations": triangle_violations,
        }
    )


# ---------------------------------------------------------------------------
# 11. Document & Table Scanners for SPRITE, Carlisle-Stouffer & PORT
# ---------------------------------------------------------------------------

_CORR_CTX_RE = re.compile(
    r"\b(?:inter[- ]?correlat(?:ion|ions)?|correlat(?:ion|ions)?|pearson|spearman|"
    r"korelasyon(?:lar[ıi]?)?|ilişki\s+matrisi|bivariate\s+r)\b",
    re.IGNORECASE,
)
_PAIRWISE_DEL_RE = re.compile(
    r"\b(?:pairwise\s+(?:deletion|missing|exclusion)|available[- ]case|ikili\s+silme)\b",
    re.IGNORECASE,
)
_NON_CORR_CTX_RE = re.compile(
    r"\b(?:confusion\s+matrix|karmaşıklık\s+matrisi|contingency|çapraz\s+tablo|"
    r"p[- ]?value\s+matrix|pairwise\s+p|post[- ]?hoc|tukey|bonferroni|distance\s+matrix|"
    r"covariance\s+matrix|kovaryans\s+matrisi|transition\s+matrix)\b",
    re.IGNORECASE,
)
_CORR_NUM_HDR_RE = re.compile(r"^(?:[vxr]|\()?[ ]*(?P<idx>[1-9][0-9]?)[ ]*\)?$", re.IGNORECASE)
_CORR_ROW_NUM_PREFIX_RE = re.compile(r"^(?P<idx>[1-9][0-9]?)[.):\s-]+")
_CORR_DESC_SKIP_HDR_RE = re.compile(
    r"^(?:m|mean|ort\.?|ortalama|sd|s\.d\.|std\.?|ss|s\.s\.|n|α|alpha|cronbach|ω|omega|min|max)$",
    re.IGNORECASE,
)
_RCT_BASELINE_CTX_RE = re.compile(
    r"\b(?:baseline|table\s*1\b|tablo\s*1\b|randomi[sz]ed?|rct\b|başlangıç|"
    r"demografik\s+özellik|patient\s+characteristics|participant\s+characteristics)\b",
    re.IGNORECASE,
)
_ARM_HEADER_N_RE = re.compile(r"(?<![A-Za-z0-9_])[nN][ ]{0,2}=[ ]{0,2}(?P<n>[0-9][0-9.,]{0,12})")


def _is_integer_bound(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, Decimal):
        return value.is_finite() and value == value.to_integral_value()
    if isinstance(value, float):
        return math.isfinite(value) and value.is_integer()
    return False


def scan_sprite_text(
    nt: str,
    *,
    lang: str,
    rounding: str = "up_or_down",
    items: int = 1,
    scale_min: int | float | Decimal | None = None,
    scale_max: int | float | Decimal | None = None,
    allow_inferred_bounds: bool = False,
    seed: int = 2209,
    max_solutions: int = 5,
    max_iterations: int = 2000,
    max_restarts: int = 12,
    doc: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Scan normalized text for bounded integer (M, SD, n) SPRITE anomalies.

    Only runs when integer ``(scale_min, scale_max)`` bounds are explicitly provided, or when
    ``allow_inferred_bounds=True`` (explicit ``--checks sprite``) on paragraphs with an
    unambiguous single integer Likert/scale range.
    """
    bounds_asserted = scale_min is not None and scale_max is not None
    explicit_bounds: tuple[int, int] | None = None
    if bounds_asserted:
        if not (_is_integer_bound(scale_min) and _is_integer_bound(scale_max)):
            return [], 0
        explicit_bounds = (
            _validate_int_bound(scale_min, "scale_min"),
            _validate_int_bound(scale_max, "scale_max"),
        )
    elif not allow_inferred_bounds:
        return [], 0

    findings: list[dict[str, Any]] = []
    checked = 0
    lines = _LineIndex(nt)
    imp_sev: Severity = SEVERITY_ERROR if bounds_asserted else SEVERITY_WARNING

    for p_start, p_end in _paragraph_spans(nt):
        para = nt[p_start:p_end]
        bounds: tuple[int, int] | None
        if bounds_asserted:
            bounds = explicit_bounds
        else:
            inferred = _extract_inferred_scale_bounds(para)
            if inferred is None or not (
                _is_integer_bound(inferred[0]) and _is_integer_bound(inferred[1])
            ):
                continue
            bounds = (int(inferred[0]), int(inferred[1]))
        if bounds is None:
            continue
        lo_i, hi_i = bounds
        for start, end, n_val, m_num, sd_num, _ctx in _iter_para_n_m_sd(para, lang=lang):
            if n_val < 2 or n_val > _SPRITE_TEXT_MAX_N:
                continue
            if not bounds_asserted and (m_num.value < lo_i or m_num.value > hi_i):
                continue
            checked += 1
            res = sprite_check(
                m_num.value,
                sd_num.value,
                n_val,
                lo_i,
                hi_i,
                items=items,
                max_solutions=max_solutions,
                max_iterations=max_iterations,
                max_restarts=max_restarts,
                seed=seed,
                rounding=rounding,
            )
            line = lines.line_of(p_start + start)
            excerpt = _excerpt(para, max(0, start - 20), min(len(para), end + 30))
            if res.status == "impossible_precheck":
                findings.append(
                    _make_finding(
                        "FORENSICS_SPRITE_IMPOSSIBLE",
                        imp_sev,
                        "sprite",
                        f"SPRITE: (M = {res.mean}, SD = {res.sd}, n = {n_val}) is impossible on "
                        f"[{lo_i}, {hi_i}] ({res.reason}): {excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details={**res.to_dict(), "scale_bounds_asserted": bounds_asserted},
                    )
                )
            elif res.status == "no_solution_found":
                findings.append(
                    _make_finding(
                        "FORENSICS_SPRITE_NO_SOLUTION",
                        SEVERITY_WARNING,
                        "sprite",
                        f"SPRITE: no bounded distribution found for (M = {res.mean}, "
                        f"SD = {res.sd}, n = {n_val}) on [{lo_i}, {hi_i}] within budget: "
                        f"{excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details={**res.to_dict(), "scale_bounds_asserted": bounds_asserted},
                    )
                )
    return findings, checked


_TABLE_CAPTION_START_RE = re.compile(r"^(?:table|tablo)\s+[0-9]+", re.IGNORECASE)


def _is_pipe_line(ln: str) -> bool:
    return "|" in ln and (ln.startswith("|") or ln.count("|") >= 2)


def _clean_table_own_context(tbl: Any) -> str:
    """Extract only the caption/note lines belonging to ``tbl`` (zero adjacent-table bleed)."""
    before_raw = getattr(tbl, "context_before", None)
    after_raw = getattr(tbl, "context_after", None)
    if before_raw is not None or after_raw is not None:
        b_lines = [ln.strip() for ln in (before_raw or "").split("\n") if ln.strip()]
        # Keep only lines after the last pipe-table row preceding this table.
        last_pipe = -1
        for idx, ln in enumerate(b_lines):
            if _is_pipe_line(ln):
                last_pipe = idx
        kept = b_lines[last_pipe + 1 :]
        a_lines = [ln.strip() for ln in (after_raw or "").split("\n") if ln.strip()]
        for ln in a_lines:
            if _is_pipe_line(ln) or _TABLE_CAPTION_START_RE.match(ln) or ln.startswith("#"):
                break
            kept.append(ln)
        return "\n".join(kept)

    context = getattr(tbl, "context", None) or ""
    raw_lines = [ln.strip() for ln in context.split("\n") if ln.strip()]
    kept = []
    for ln in raw_lines:
        if _is_pipe_line(ln):
            if kept:
                break
            continue
        if kept and (_TABLE_CAPTION_START_RE.match(ln) or ln.startswith("#")):
            break
        kept.append(ln)
    return "\n".join(kept)


def _extract_markdown_corr_matrix(
    tbl: Any, *, lang: str
) -> tuple[list[list[Any]], list[str], bool] | None:
    """Strictly detect and extract a k x k correlation matrix from a Markdown pipe table.

    Returns ``(raw_matrix, labels, pairwise_deletion_hint)`` or ``None`` if the table is not
    an unambiguous correlation matrix (designed for 0% false positives on non-correlation tables).
    """
    headers = [_clean_cell(h) for h in tbl.headers]
    if len(headers) < 4:
        return None
    ctx = _clean_table_own_context(tbl) + "\n" + " ".join(headers)
    has_corr_cue = bool(_CORR_CTX_RE.search(ctx))
    if _NON_CORR_CTX_RE.search(ctx) and not has_corr_cue:
        return None
    if any(_METRIC_COL_RE.search(h.casefold()) for h in headers[1:]):
        return None

    data_rows = [r for r in tbl.rows if any(_clean_cell(c) for c in r)]
    k = len(data_rows)
    if k < 3:
        return None
    for r in data_rows:
        lbl = _clean_cell(r[0]).casefold() if r else ""
        if _TOTAL_LABEL_RE.match(lbl) or _SUBTOTAL_RE.search(lbl):
            return None

    # Skip leading descriptive columns (M, SD, n, alpha) after col 0 if present.
    start_col = 1
    while start_col < len(headers) and _CORR_DESC_SKIP_HDR_RE.match(headers[start_col].strip()):
        start_col += 1
    mat_cols = list(range(start_col, len(headers)))
    n_cols = len(mat_cols)
    if n_cols not in (k, k - 1):
        return None

    row_labels = [_clean_cell(r[0]) or f"V{idx + 1}" for idx, r in enumerate(data_rows)]
    col_headers = [headers[c] for c in mat_cols]

    # Check header-to-row alignment (exact names or 1..k numbering).
    norm_row_names = [
        _CORR_ROW_NUM_PREFIX_RE.sub("", lbl).strip().casefold() for lbl in row_labels
    ]
    norm_col_names = [
        _CORR_ROW_NUM_PREFIX_RE.sub("", h).strip().casefold() for h in col_headers
    ]
    names_match = (n_cols == k) and (norm_row_names == norm_col_names)

    col_nums: list[int] = []
    for h in col_headers:
        m_num = _CORR_NUM_HDR_RE.match(h.strip())
        if m_num is None:
            break
        col_nums.append(int(m_num.group("idx")))
    nums_match = (len(col_nums) == n_cols) and (col_nums == list(range(1, n_cols + 1)))

    if n_cols == k - 1 and not (nums_match and has_corr_cue):
        return None
    if not (names_match or nums_match or (has_corr_cue and n_cols == k)):
        return None

    # Parse every cell in the candidate k x k block; reject non-correlation patterns early.
    raw_mat: list[list[Any]] = [[None] * k for _ in range(k)]
    explicit_one_or_rel_diag = 0
    off_diag_decimals = 0
    off_diag_total = 0
    off_diag_large = 0
    lower_filled = 0
    upper_filled = 0

    for i, row in enumerate(data_rows):
        for j in range(k):
            if j >= n_cols:
                raw_mat[i][j] = None
                continue
            cell = _clean_cell(row[mat_cols[j]]) if mat_cols[j] < len(row) else ""
            if "%" in cell or "±" in cell or "+/-" in cell:
                return None
            if cell.casefold() in _BLANK_CELL_TOKENS:
                raw_mat[i][j] = None
                continue
            if i == j:
                if _DIAG_RELIABILITY_RE.match(cell):
                    raw_mat[i][j] = cell
                    explicit_one_or_rel_diag += 1
                    continue
                stripped = _CORR_STARS_RE.sub("", cell).strip()
                stripped = stripped.replace("\u2212", "-").replace("\u2013", "-")
                p_dec = _parse_dec(stripped, lang=lang)
                if p_dec is None:
                    return None
                if abs(float(p_dec.value) - 1.0) <= float(p_dec.half_ulp) + 1e-9:
                    explicit_one_or_rel_diag += 1
                elif not has_corr_cue:
                    # Without a correlation cue, non-unit numeric diagonals reject non-corr tables.
                    return None
                raw_mat[i][j] = stripped
            else:
                if "(" in cell or ")" in cell:
                    return None
                stripped = _CORR_STARS_RE.sub("", cell).strip()
                stripped = stripped.replace("\u2212", "-").replace("\u2013", "-")
                p_dec = _parse_dec(stripped, lang=lang)
                if p_dec is None:
                    return None
                val_f = float(p_dec.value)
                off_diag_total += 1
                if p_dec.decimals > 0:
                    off_diag_decimals += 1
                if abs(val_f) > 1.5:
                    off_diag_large += 1
                if i > j:
                    lower_filled += 1
                else:
                    upper_filled += 1
                raw_mat[i][j] = stripped

    expected_tri = (k * (k - 1)) // 2
    # Must have at least one complete triangle and genuine decimal correlations.
    if max(lower_filled, upper_filled) < expected_tri or off_diag_decimals == 0:
        return None
    # Reject score/distance/covariance matrices whose entries clearly exceed correlation scale.
    if off_diag_large > max(1, off_diag_total // 4):
        return None
    # Without explicit correlation caption/header, require unit/reliability diagonal on all rows.
    if not has_corr_cue and explicit_one_or_rel_diag < k:
        return None

    pairwise_hint = bool(_PAIRWISE_DEL_RE.search(ctx))
    return raw_mat, row_labels, pairwise_hint


def scan_port_tables(
    tables: Sequence[Any],
    *,
    lang: str,
    doc: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Scan Markdown pipe tables for correlation-matrix PORT PSD & symmetry violations."""
    findings: list[dict[str, Any]] = []
    checked = 0

    for tbl in tables:
        extracted = _extract_markdown_corr_matrix(tbl, lang=lang)
        if extracted is None:
            continue
        raw_mat, var_labels, pairwise_hint = extracted
        checked += 1
        res = port_matrix_check(raw_mat, labels=var_labels)
        line = int(tbl.start_line)
        excerpt_hdr = _excerpt(" | ".join(_clean_cell(h) for h in tbl.headers), 0, 160)
        if res.status in {"non_psd", "impossible"}:
            sev: Severity = SEVERITY_WARNING if pairwise_hint else SEVERITY_ERROR
            min_e = _fmt_opt_float(res.min_eigenvalue, digits=4)
            msg = (
                f"PORT: {res.k}x{res.k} correlation matrix at line {line} is non-PSD / "
                f"impossible (lambda_min = {min_e}, Weyl tol = {res.weyl_bound:.4f}, "
                f"triangle violations = {len(res.triangle_violations)})"
                + (" [pairwise deletion noted]" if pairwise_hint else "")
                + "."
            )
            findings.append(
                _make_finding(
                    "FORENSICS_PORT_NON_PSD",
                    sev,
                    "port",
                    msg,
                    doc=doc,
                    line=line,
                    excerpt=excerpt_hdr,
                    details={**res.to_dict(), "pairwise_deletion_noted": pairwise_hint},
                )
            )
        elif res.status == "asymmetric":
            findings.append(
                _make_finding(
                    "FORENSICS_PORT_ASYMMETRIC",
                    SEVERITY_WARNING,
                    "port",
                    f"PORT: {res.k}x{res.k} correlation matrix at line {line} has "
                    f"{len(res.asymmetry_violations)} asymmetric upper/lower contradiction(s).",
                    doc=doc,
                    line=line,
                    excerpt=excerpt_hdr,
                    details=res.to_dict(),
                )
            )
    return findings, checked


def scan_carlisle_stouffer_tables(
    tables: Sequence[Any],
    *,
    lang: str,
    doc: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Conservative zero-FP RCT baseline Table 1 Carlisle-Stouffer scanner."""
    findings: list[dict[str, Any]] = []
    checked = 0

    for tbl in tables:
        headers = [_clean_cell(h) for h in tbl.headers]
        ctx = _clean_table_own_context(tbl) + "\n" + " ".join(headers)
        if not _RCT_BASELINE_CTX_RE.search(ctx):
            continue

        arm_cols: list[tuple[int, int]] = []
        for j, h in enumerate(headers):
            if j == 0:
                continue
            if _METRIC_COL_RE.search(h.casefold()) or _TOTAL_LABEL_RE.match(h.casefold()):
                continue
            m_n = _ARM_HEADER_N_RE.search(h)
            if m_n is None:
                continue
            n_arm = _parse_pos_int_tok(m_n.group("n"), lang)
            if n_arm is not None and n_arm >= 5:
                arm_cols.append((j, n_arm))
        if len(arm_cols) < 2:
            continue

        variables: list[dict[str, Any]] = []
        for row in tbl.rows:
            lbl = _clean_cell(row[0]) if row else ""
            lbl_low = lbl.casefold()
            if not lbl or _TOTAL_LABEL_RE.match(lbl_low) or _SUBTOTAL_RE.search(lbl_low):
                continue
            if "%" in lbl or "n (" in lbl_low:
                continue
            groups: list[dict[str, Any]] = []
            ok_row = True
            for col_j, n_arm in arm_cols:
                if col_j >= len(row):
                    ok_row = False
                    break
                pair = _extract_cell_msd(row[col_j], headers[col_j], lang=lang)
                if pair is None or pair[1].value <= 0:
                    ok_row = False
                    break
                groups.append({"n": n_arm, "mean": pair[0].value, "sd": pair[1].value})
            if ok_row and len(groups) == len(arm_cols):
                variables.append({"name": lbl, "groups": groups})

        if len(variables) < 4:
            continue
        checked += 1
        res = carlisle_stouffer_check(variables=variables)
        line = int(tbl.start_line)
        excerpt_hdr = _excerpt(" | ".join(headers), 0, 160)
        if res.status == "too_similar":
            findings.append(
                _make_finding(
                    "FORENSICS_CARLISLE_TOO_SIMILAR",
                    SEVERITY_WARNING,
                    "carlisle_stouffer",
                    f"Carlisle-Stouffer: baseline Table 1 ({res.k} variables, line {line}) shows "
                    f"unusually similar arms (Z = {res.z_stouffer:.3f}, "
                    f"p = {res.p_stouffer:.6f}). {CARLISLE_CORRELATION_CAVEAT}",
                    doc=doc,
                    line=line,
                    excerpt=excerpt_hdr,
                    details=res.to_dict(),
                )
            )
        elif res.status == "too_different":
            findings.append(
                _make_finding(
                    "FORENSICS_CARLISLE_TOO_DIFFERENT",
                    SEVERITY_WARNING,
                    "carlisle_stouffer",
                    f"Carlisle-Stouffer: baseline Table 1 ({res.k} variables, line {line}) shows "
                    f"unusually divergent arms (Z = {res.z_stouffer:.3f}, "
                    f"p = {res.p_stouffer:.6g}). {CARLISLE_CORRELATION_CAVEAT}",
                    doc=doc,
                    line=line,
                    excerpt=excerpt_hdr,
                    details=res.to_dict(),
                )
            )
    return findings, checked

__all__ = [
    "CARLISLE_CORRELATION_CAVEAT",
    "CarlisleStoufferResult",
    "PortMatrixResult",
    "SpriteResult",
    "carlisle_stouffer_check",
    "port_matrix_check",
    "scan_carlisle_stouffer_tables",
    "scan_port_tables",
    "scan_sprite_text",
    "sprite_check",
]
