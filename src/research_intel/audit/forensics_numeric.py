"""Clean-room MIT Forensic Numeric Checks & Shared Helpers (R23-054, R23-058).

Independent clean-room implementation of exact Decimal/integer numeric forensic checks
and shared text/table parsing utilities for the ``research_intel.audit`` forensics suite.
Zero LLM API calls, zero intra-package imports (leaf module).

Checks implemented here:
    - DEBIT binary ``{0, 1}`` mean/SD consistency (Heathers & Brown 2019)
    - Bhatia-Davis finite-n range-bound SD (Bhatia & Davis 2000)
    - Group summary t-recalculation (Student & Welch) + SD-vs-SE confusion probe
    - ANCHOR pooled subgroup variance decomposition (ANOVA identity)
    - Duplicate multi-decimal ``(M, SD)`` summary-stat tuple scanner in Markdown tables
"""

from __future__ import annotations

import bisect
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import (
    ROUND_HALF_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Decimal,
    InvalidOperation,
    localcontext,
)
from typing import Any, Literal

Severity = Literal["ERROR", "WARNING", "INFO"]

SEVERITY_ERROR: Severity = "ERROR"
SEVERITY_WARNING: Severity = "WARNING"
SEVERITY_INFO: Severity = "INFO"

VALID_ROUNDING: tuple[str, ...] = ("up_or_down", "half_up", "half_even", "half_down")
FORENSICS_CHECKS: tuple[str, ...] = (
    "debit",
    "bhatia_davis",
    "group_t",
    "anchor",
    "tortured_phrases",
    "duplicate_stats",
    "sprite",
    "carlisle_stouffer",
    "port",
    "group_f",
    "regression_table",
    "contingency_2x2",
    "z_curve",
)

_DEC_TOL = Decimal("1e-12")
_FLOAT_TOL = 1e-9
_K_CANDIDATE_CAP = 25

FORENSICS_REMEDIATION: dict[str, str] = {
    "FORENSICS_DEBIT_INCONSISTENT": (
        "No binary {0, 1} sample of size n can produce this (mean, SD) pair (DEBIT). "
        "Verify n, the mean/proportion, the SD, or whether the variable is truly binary."
    ),
    "FORENSICS_DEBIT_POPULATION_SD": (
        "This binary (mean, SD) pair is only possible with population SD (ddof=0). "
        "Report the sample SD (ddof=1) or state that the population formula was used."
    ),
    "FORENSICS_BHATIA_DAVIS_EXCEEDED": (
        "The reported SD exceeds the mathematical maximum possible for this bounded scale "
        "(Bhatia-Davis finite-n bound), or the mean lies outside [lower, upper]. "
        "Re-check scale bounds, n, mean, and SD."
    ),
    "FORENSICS_GROUP_T_MISMATCH": (
        "Recomputed Student pooled and Welch t-statistics from the reported group (n, M, SD) "
        "summaries do not match the reported t-statistic within rounding tolerance. "
        "Verify group sample sizes, means, SDs, and test statistic."
    ),
    "FORENSICS_SD_VS_SE_CONFUSION": (
        "Reported group spread labeled as SD is inconsistent with the reported test statistic, "
        "but substituting SD = SE * sqrt(n) (or SE = SD / sqrt(n)) reproduces it. "
        "Verify whether standard errors (SE) were mislabeled as standard deviations (SD)."
    ),
    "FORENSICS_ANCHOR_MISMATCH": (
        "Reported overall (N, M, SD) is inconsistent with subgroup (n_i, M_i, SD_i) rows under "
        "exact pooled mean and ANOVA variance decomposition (ANCHOR). Re-check total N, "
        "weighted mean, and pooled SD (do not average subgroup SDs)."
    ),
    "FORENSICS_ANCHOR_POPULATION_SD": (
        "Reported overall SD matches subgroup variance decomposition only under population SD "
        "(ddof=0). Verify whether sample SD (ddof=1) or population SD was reported."
    ),
    "FORENSICS_TORTURED_PHRASE": (
        "Detected a canonical paper-mill synonym-spinner ('tortured') phrase (Cabanac et al., "
        "2021). Replace with standard domain terminology and verify source authenticity."
    ),
    "FORENSICS_DUPLICATE_SUMMARY_STATS": (
        "An identical multi-decimal (M, SD) tuple repeats verbatim across >= 3 distinct groups "
        "in Markdown tables. Verify against raw analysis output for copy-paste errors."
    ),
    "FORENSICS_SPRITE_IMPOSSIBLE": (
        "No bounded integer sample in [scale_min, scale_max]^n can produce this (M, SD) pair "
        "(failed exact GRIM, Bhatia-Davis, discrete bounds, or exhaustive CLOSURE-lite search). "
        "Verify n, item count, scale bounds, mean, and SD."
    ),
    "FORENSICS_SPRITE_NO_SOLUTION": (
        "Bounded SPRITE / CLOSURE-lite search did not finish finding a matching integer "
        "distribution within the iteration/node/time budget (not an impossibility proof). "
        "Re-check data or increase search budget to investigate."
    ),
    "FORENSICS_CARLISLE_TOO_SIMILAR": (
        "Baseline RCT arms appear unusually similar across variables under Carlisle-Stouffer "
        "combined p-value (potential over-balanced or fabricated Table 1). Caveat: correlated "
        "baseline covariates can distort Stouffer Z; inspect raw allocation and covariate "
        "correlations before drawing conclusions."
    ),
    "FORENSICS_CARLISLE_TOO_DIFFERENT": (
        "Baseline RCT arms appear unusually divergent across variables under Carlisle-Stouffer "
        "combined p-value (potential broken randomization or baseline imbalance). Caveat: "
        "correlated baseline covariates can inflate Stouffer Z; verify randomization records "
        "and covariate structure."
    ),
    "FORENSICS_PORT_NON_PSD": (
        "The reported correlation matrix is mathematically impossible (non-positive-semidefinite "
        "beyond Weyl rounding tolerance, Cauchy-Schwarz triangle violation, |r| > 1, or invalid "
        "diagonal). Re-check entries and verify whether pairwise missing-data deletion was used."
    ),
    "FORENSICS_PORT_ASYMMETRIC": (
        "Both upper and lower triangles of the correlation matrix were reported with conflicting "
        "off-diagonal entries (r_ij != r_ji beyond rounding tolerance). Re-check matrix typos."
    ),
    "FORENSICS_GROUP_F_MISMATCH": (
        "Recomputed one-way ANOVA F-statistic (Fisher/Student and Welch) and p-value from "
        "3+ group (n, M, SD) summaries disagree with the reported F/p beyond half-ULP rounding "
        "tolerance. Verify group sample sizes, means, SDs, degrees of freedom, and ANOVA output."
    ),
    "FORENSICS_REGRESSION_TABLE_MISMATCH": (
        "Regression table row exhibits cross-column inconsistency (beta/SE vs t/z, p-value "
        "mismatch, estimate outside CI, or asymmetric linear / non-log-symmetric OR/HR/RR CI "
        "beyond half-ULP rounding tolerance). Verify regression output and CI formula."
    ),
    "FORENSICS_CONTINGENCY_2X2_MISMATCH": (
        "Reported 2x2 contingency table statistic (chi2, Fisher exact p, OR, or RR) disagrees "
        "with deterministic recalculation from cell counts (a, b, c, d) beyond half-ULP "
        "rounding tolerance. Verify cell counts, orientation, and test method."
    ),
    "FORENSICS_Z_CURVE_LOW_K_ADVISORY": (
        "ADVISORY: Fewer than 20 significant test statistics (k_sig < 20) were available for "
        "Z-curve 2.0 estimation; EDR, ERR, and Soric upper-bound FDR have high sampling "
        "variance and should be interpreted cautiously (Bartos & Schimmack, 2022)."
    ),
    "FORENSICS_Z_CURVE_SELECTION_BIAS": (
        "Z-curve 2.0 truncated-normal EM mixture indicates substantial excess of observed "
        "discoveries over expected discovery rate (ODR >> EDR) or elevated Soric upper-bound "
        "FDR, consistent with selective reporting or p-hacking. Inspect protocol completeness, "
        "unreported null outcomes, and sample power."
    ),
}

# ---------------------------------------------------------------------------
# Self-contained exact Decimal & text helpers (zero circular imports)
# ---------------------------------------------------------------------------

_NUM = (
    r"(?:"
    r"[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]{1,12})?"
    r"|[1-9][0-9]{0,2}(?:\.[0-9]{3})+(?:,[0-9]{1,12})?"
    r"|[0-9]{1,15}(?:[.,][0-9]{1,12})?"
    r"|[.,][0-9]{1,12}"
    r")"
)
_LB = r"(?<![A-Za-z0-9_])"
_BODY_RE = re.compile(r"[0-9]{1,30}(?:\.[0-9]{1,30})?")
_EN_THOUSANDS_RE = re.compile(r"[1-9][0-9]{0,2}(?:,[0-9]{3})+")
_TR_THOUSANDS_RE = re.compile(r"[1-9][0-9]{0,2}(?:\.[0-9]{3})+")
_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")

_SCIPY_STATS: Any = None
_NUMPY: Any = None


def _scipy_stats() -> Any:
    global _SCIPY_STATS
    if _SCIPY_STATS is None:
        from scipy import stats as scipy_stats

        _SCIPY_STATS = scipy_stats
    return _SCIPY_STATS


def _numpy() -> Any:
    global _NUMPY
    if _NUMPY is None:
        import numpy as np

        _NUMPY = np
    return _NUMPY


@dataclass(frozen=True)
class _ParsedDec:
    value: Decimal
    decimals: int
    raw: str

    @property
    def half_ulp(self) -> Decimal:
        return Decimal(5).scaleb(-(self.decimals + 1))


class _LineIndex:
    def __init__(self, text: str) -> None:
        self._starts = [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n"]

    def line_of(self, offset: int) -> int:
        return bisect.bisect_right(self._starts, offset)


def _dec_str(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _safe_float(value: float) -> float | None:
    return float(value) if math.isfinite(value) else None


def _excerpt(text: str, start: int, end: int, limit: int = 160) -> str:
    snippet = " ".join(text[start:end].split())
    return snippet if len(snippet) <= limit else snippet[: limit - 3] + "..."


def _paragraph_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    pos = 0
    for m in re.finditer(r"\n[ ]*\n", text):
        spans.append((pos, m.start()))
        pos = m.end()
    spans.append((pos, len(text)))
    return spans


def _parse_dec(
    token: str,
    *,
    lang: str = "en",
    integer_context: bool = False,
) -> _ParsedDec | None:
    if not isinstance(token, str):
        return None
    tok = token.strip()
    if not tok or len(tok) > 48:
        return None
    neg = tok.startswith("-")
    body = tok[1:].strip() if neg else tok
    if not body:
        return None
    has_c = "," in body
    has_d = "." in body
    if has_c and has_d:
        last = max(body.rfind(","), body.rfind("."))
        dec_ch = body[last]
        th_ch = "," if dec_ch == "." else "."
        if body.count(dec_ch) != 1:
            return None
        int_part, frac_part = body.split(dec_ch, 1)
        th_re = _EN_THOUSANDS_RE if th_ch == "," else _TR_THOUSANDS_RE
        if th_ch in int_part and not th_re.fullmatch(int_part):
            return None
        body = int_part.replace(th_ch, "") + "." + frac_part
    elif has_c or has_d:
        ch = "," if has_c else "."
        th_re = _EN_THOUSANDS_RE if ch == "," else _TR_THOUSANDS_RE
        is_grouped = bool(th_re.fullmatch(body))
        multi_grouped = is_grouped and body.count(ch) >= 2
        thousands_ok = (ch == "," and lang == "en") or (ch == "." and lang == "tr")
        if (
            multi_grouped
            or (ch == "," and lang == "en" and is_grouped)
            or (integer_context and thousands_ok and is_grouped)
        ):
            body = body.replace(ch, "")
        else:
            if body.count(ch) != 1:
                return None
            body = body.replace(ch, ".")
    if body.startswith("."):
        body = "0" + body
    if body.endswith("."):
        body = body[:-1]
    if not _BODY_RE.fullmatch(body):
        return None
    try:
        dec = Decimal(body)
    except InvalidOperation:  # pragma: no cover - guarded by regex
        return None
    decimals = len(body.split(".", 1)[1]) if "." in body else 0
    return _ParsedDec(value=-dec if neg else dec, decimals=decimals, raw=token)


def _to_decimal(value: Any) -> Decimal:
    if hasattr(value, "value") and isinstance(value.value, Decimal):
        dec_val: Decimal = value.value
        if not dec_val.is_finite():
            raise ValueError("Decimal value must be finite.")
        return dec_val
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Decimal value must be finite.")
        return value
    if isinstance(value, bool):
        raise ValueError("Boolean is not a numeric value.")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Float value must be finite.")
        return Decimal(repr(value))
    if isinstance(value, str):
        cleaned = value.replace(" ", "")
        if "," in cleaned and "." in cleaned:
            inferred_lang = "en" if cleaned.rfind(".") > cleaned.rfind(",") else "tr"
        else:
            inferred_lang = "tr" if "," in cleaned else "en"
        parsed = _parse_dec(cleaned, lang=inferred_lang)
        if parsed is None:
            raise ValueError(f"Cannot parse numeric value {value!r}.")
        return parsed.value
    raise ValueError(f"Unsupported numeric value type: {type(value).__name__}")


def _decimals_of(value: Decimal) -> int:
    exp = value.as_tuple().exponent
    return -exp if isinstance(exp, int) and exp < 0 else 0


def _half_ulp_of(value: Decimal) -> Decimal:
    return Decimal(5).scaleb(-(_decimals_of(value) + 1))


def _validate_rounding(rounding: str) -> None:
    if rounding not in VALID_ROUNDING:
        raise ValueError(f"rounding must be one of {VALID_ROUNDING}; got {rounding!r}")


def _validate_pos_int(value: Any, name: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}.")
    return value


def _tie_ok(diff: int, g: int, m_int: int, rounding: str) -> bool:
    """Exact rounding check: ``diff = 2*(S*P - M*g)`` with half-unit ``g``."""
    if abs(diff) < g:
        return True
    if abs(diff) > g:
        return False
    if rounding == "up_or_down":
        return True
    if rounding == "half_up":
        return diff == -g
    if rounding == "half_down":
        return diff == g
    return m_int % 2 == 0  # half_even


def _quantize_dec(value: Decimal, decimals: int, rounding: str) -> Decimal:
    mode = {
        "half_up": ROUND_HALF_UP,
        "half_even": ROUND_HALF_EVEN,
        "half_down": ROUND_HALF_DOWN,
    }[rounding]
    return value.quantize(Decimal(1).scaleb(-decimals), rounding=mode)


def _make_finding(
    code: str,
    severity: Severity,
    check: str,
    message: str,
    *,
    doc: str | None = None,
    line: int | None = None,
    excerpt: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "check": check,
        "message": message,
        "remediation": FORENSICS_REMEDIATION.get(code),
        "doc": doc,
        "line": line,
        "excerpt": excerpt,
        "details": dict(details or {}),
    }


def _blank_segment(segment: str) -> str:
    return "".join("\n" if ch == "\n" else " " for ch in segment)


def _blank_fences_and_comments(text: str) -> str:
    """Linear O(N) length-preserving CommonMark code-fence and HTML comment blanker."""
    norm = unicodedata.normalize("NFKC", text.replace("\r\n", "\n").replace("\r", "\n"))
    out_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in norm.split("\n"):
        m = _FENCE_RE.match(line)
        if not in_fence:
            if m:
                marker, info = m.group(1), m.group(2)
                if marker[0] != "`" or "`" not in info:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                    out_lines.append(" " * len(line))
                    continue
            out_lines.append(line)
        else:
            if (
                m
                and m.group(1)[0] == fence_char
                and len(m.group(1)) >= fence_len
                and not m.group(2).strip()
            ):
                in_fence = False
            out_lines.append(" " * len(line))
    norm = "\n".join(out_lines)
    if "<!--" not in norm:
        return norm
    parts: list[str] = []
    pos = 0
    n = len(norm)
    while pos < n:
        start = norm.find("<!--", pos)
        if start == -1:
            parts.append(norm[pos:])
            break
        parts.append(norm[pos:start])
        end = norm.find("-->", start + 4)
        if end == -1:
            parts.append(norm[start:])
            break
        close_end = end + 3
        parts.append(_blank_segment(norm[start:close_end]))
        pos = close_end
    return "".join(parts)


# ---------------------------------------------------------------------------
# 1. DEBIT — Exact Binary (0/1) Mean/SD Consistency (Heathers & Brown 2019)
# ---------------------------------------------------------------------------


def _debit_sd_matches_k(
    k: int,
    n: int,
    sd_int: int,
    d_s: int,
    ddof: int,
    rounding: str,
) -> bool:
    """Exact integer arithmetic check whether ``sqrt(k*(n-k)/(n*(n-ddof)))`` rounds to ``sd``."""
    p_s = 10**d_s
    lhs = 4 * (p_s * p_s) * k * (n - k)
    denom = n * (n - ddof)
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
    if lhs == rhs_lo:  # exact lower half-ULP tie (sd - half_ulp)
        if rounding in {"up_or_down", "half_up"}:
            return True
        if rounding == "half_down":
            return False
        return sd_int % 2 == 0
    # exact upper half-ULP tie (sd + half_ulp)
    if rounding in {"up_or_down", "half_down"}:
        return True
    if rounding == "half_up":
        return False
    return sd_int % 2 == 0


def _debit_find_candidates(
    k_lo: int,
    k_hi: int,
    n: int,
    sd_dec: Decimal,
    d_s: int,
    ddof: int,
    rounding: str,
) -> tuple[bool, list[int]]:
    """O(1) exact search for integer ``k in [k_lo, k_hi]`` matching ``sd`` for binary data."""
    sd_int = int(sd_dec.scaleb(d_s))
    if k_hi - k_lo <= 256:
        hits = [
            k
            for k in range(k_lo, k_hi + 1)
            if _debit_sd_matches_k(k, n, sd_int, d_s, ddof, rounding)
        ]
        return bool(hits), hits[:_K_CANDIDATE_CAP]

    # Solve k*(n-k) in [n*(n-ddof)*sd_lo^2, n*(n-ddof)*sd_hi^2] in O(1) via quadratic roots.
    with localcontext() as ctx:
        ctx.prec = 60
        eps_s = Decimal(5).scaleb(-(d_s + 1))
        sd_lo = max(Decimal(0), sd_dec - eps_s)
        sd_hi = sd_dec + eps_s
        coef = Decimal(n) * Decimal(n - ddof)
        c_lo = coef * sd_lo * sd_lo
        c_hi = coef * sd_hi * sd_hi
        half_n = Decimal(n) / Decimal(2)
        quarter_n2 = Decimal(n * n) / Decimal(4)
        d_outer = quarter_n2 - c_lo
        if d_outer < Decimal("-1e-30"):
            return False, []
        r_outer = d_outer.sqrt() if d_outer > 0 else Decimal(0)
        d_inner = quarter_n2 - c_hi
        r_inner = d_inner.sqrt() if d_inner > 0 else Decimal(0)
        branches = (
            (half_n - r_outer, half_n - r_inner),
            (half_n + r_inner, half_n + r_outer),
        )
        probe_set: set[int] = set()
        for b_lo, b_hi in branches:
            ia = max(k_lo, int(b_lo.to_integral_value(rounding="ROUND_FLOOR")) - 1)
            ib = min(k_hi, int(b_hi.to_integral_value(rounding="ROUND_CEILING")) + 1)
            if ia > ib:
                continue
            if ib - ia <= 40:
                probe_set.update(range(ia, ib + 1))
            else:
                probe_set.update(
                    {
                        ia,
                        ia + 1,
                        ia + 2,
                        (ia + ib) // 2,
                        min(max(n // 2, ia), ib),
                        ib - 2,
                        ib - 1,
                        ib,
                    }
                )
        hits = [
            k
            for k in sorted(probe_set)
            if _debit_sd_matches_k(k, n, sd_int, d_s, ddof, rounding)
        ]
        return bool(hits), hits[:_K_CANDIDATE_CAP]


def debit_check(
    mean: Any,
    sd: Any,
    n: int,
    *,
    rounding: str = "up_or_down",
    ddof: int = 1,
    probe_population: bool = True,
) -> dict[str, Any]:
    """Exact ``Decimal`` DEBIT consistency check for binary ``{0, 1}`` data.

    Implements Heathers & Brown (2019) in O(1) exact integer / high-precision Decimal
    arithmetic for arbitrary sample size ``n``. Pass ``mean`` and ``sd`` as strings or
    ``Decimal`` values to preserve trailing zeros (reported precision).
    """
    _validate_rounding(rounding)
    _validate_pos_int(n, "n", minimum=1)
    if ddof not in (0, 1):
        raise ValueError("ddof must be 0 or 1.")
    m_dec = _to_decimal(mean)
    sd_dec = _to_decimal(sd)
    d_m = _decimals_of(m_dec)
    d_s = _decimals_of(sd_dec)

    out: dict[str, Any] = {
        "test": "debit",
        "mean": _dec_str(m_dec),
        "sd": _dec_str(sd_dec),
        "n": n,
        "ddof": ddof,
        "rounding": rounding,
        "mean_possible": False,
        "k_range": None,
        "k_candidates": [],
        "sd_expected_range": None,
    }
    if sd_dec < 0:
        out.update(status="impossible", consistent=False, reason="negative SD")
        return out
    if m_dec < 0 or m_dec > 1:
        out.update(status="impossible", consistent=False, reason="binary mean outside [0, 1]")
        return out
    if n - ddof <= 0:
        out.update(status="not_applicable", consistent=None)
        return out

    # Exact integer k interval [k_lo, k_hi] in {0, ..., n} whose k/n rounds to mean.
    p_m = 10**d_m
    m_int = int(m_dec.scaleb(d_m))
    den = 2 * p_m
    num_lo = n * (2 * m_int - 1)
    num_hi = n * (2 * m_int + 1)
    k_lo = max(0, -((-num_lo) // den))
    k_hi = min(n, num_hi // den)
    if rounding != "up_or_down":
        while k_lo <= k_hi and not _tie_ok(2 * (k_lo * p_m - m_int * n), n, m_int, rounding):
            k_lo += 1
        while k_hi >= k_lo and not _tie_ok(2 * (k_hi * p_m - m_int * n), n, m_int, rounding):
            k_hi -= 1

    if k_lo > k_hi:
        out.update(status="inconsistent", consistent=False, mean_possible=False)
        return out

    out["mean_possible"] = True
    out["k_range"] = [k_lo, k_hi]

    # Exact achievable SD range over k in [k_lo, k_hi] for requested ddof.
    f_min = min(k_lo * (n - k_lo), k_hi * (n - k_hi))
    k_peak = min(max(n // 2, k_lo), k_hi)
    f_max = k_peak * (n - k_peak)
    with localcontext() as ctx:
        ctx.prec = 50
        denom_d = Decimal(n) * Decimal(n - ddof)
        sd_exp_min = (Decimal(f_min) / denom_d).sqrt()
        sd_exp_max = (Decimal(f_max) / denom_d).sqrt()
    out["sd_expected_range"] = [
        _safe_float(float(sd_exp_min)),
        _safe_float(float(sd_exp_max)),
    ]

    ok, hits = _debit_find_candidates(k_lo, k_hi, n, sd_dec, d_s, ddof, rounding)
    if ok:
        out.update(status="consistent", consistent=True, k_candidates=hits)
        return out

    if probe_population and ddof == 1 and n >= 2:
        ok_pop, hits_pop = _debit_find_candidates(k_lo, k_hi, n, sd_dec, d_s, 0, rounding)
        if ok_pop:
            out.update(
                status="population_sd_suspected",
                consistent=False,
                population_k_candidates=hits_pop,
            )
            return out

    out.update(status="inconsistent", consistent=False)
    return out


# ---------------------------------------------------------------------------
# 2. Bhatia-Davis Range-Bound SD (Bhatia & Davis 2000; exact finite-n bound)
# ---------------------------------------------------------------------------


def bhatia_davis_check(
    mean: Any,
    sd: Any,
    n: int | None,
    lower: Any,
    upper: Any,
    *,
    ddof: int = 1,
    rounding: str = "up_or_down",
) -> dict[str, Any]:
    """O(1) exact Bhatia-Davis finite-n range-bound SD check for arbitrary ``n``.

    For any variable supported on ``[lower, upper]`` (discrete or continuous) with sample
    size ``n`` and mean ``mu``:

        SD_max^2 = (1 / (n - ddof)) * [n * (U - mu) * (mu - L) - (U - L)^2 * r * (1 - r)]

    where ``r = frac(n * (mu - L) / (U - L))``. Maximized exactly over the half-ULP mean
    interval ``[mu - eps_m, mu + eps_m] cap [L, U]`` in O(1) using piecewise convexity.
    """
    _validate_rounding(rounding)
    if ddof not in (0, 1):
        raise ValueError("ddof must be 0 or 1.")
    if n is not None:
        _validate_pos_int(n, "n", minimum=1)
    m_dec = _to_decimal(mean)
    sd_dec = _to_decimal(sd)
    lo_dec = _to_decimal(lower)
    hi_dec = _to_decimal(upper)
    if lo_dec >= hi_dec:
        raise ValueError("lower must be strictly less than upper.")

    d_m = _decimals_of(m_dec)
    d_s = _decimals_of(sd_dec)

    out: dict[str, Any] = {
        "test": "bhatia_davis",
        "mean": _dec_str(m_dec),
        "sd": _dec_str(sd_dec),
        "n": n,
        "lower": _dec_str(lo_dec),
        "upper": _dec_str(hi_dec),
        "ddof": ddof,
        "rounding": rounding,
        "sd_max_exact": None,
        "sd_max_continuous": None,
    }
    if sd_dec < 0:
        out.update(status="impossible", consistent=False, reason="negative SD")
        return out
    if n is None and ddof == 1:
        out.update(status="not_applicable", consistent=None)
        return out
    if n is not None and n - ddof <= 0:
        out.update(status="not_applicable", consistent=None)
        return out

    with localcontext() as ctx:
        ctx.prec = 50
        eps_m = Decimal(5).scaleb(-(d_m + 1))
        eps_s = Decimal(5).scaleb(-(d_s + 1))

        if m_dec + eps_m < lo_dec - _DEC_TOL or m_dec - eps_m > hi_dec + _DEC_TOL:
            out.update(
                status="impossible",
                consistent=False,
                reason="mean outside [lower, upper]",
            )
            return out

        mu_lo = max(lo_dec, m_dec - eps_m)
        mu_hi = min(hi_dec, m_dec + eps_m)
        mid = (lo_dec + hi_dec) / Decimal(2)
        mu_star = min(max(mid, mu_lo), mu_hi)
        var_pop_cont = max(Decimal(0), (hi_dec - mu_star) * (mu_star - lo_dec))

        if n is None:
            sd_max_cont = var_pop_cont.sqrt()
            sd_max_exact = sd_max_cont
        else:
            var_cont = var_pop_cont * Decimal(n) / Decimal(n - ddof)
            sd_max_cont = var_cont.sqrt()

            span = hi_dec - lo_dec
            t_lo = Decimal(n) * (mu_lo - lo_dec) / span
            t_hi = Decimal(n) * (mu_hi - lo_dec) / span

            def _ss_exact(t_val: Decimal) -> Decimal:
                k_u = int(t_val.to_integral_value(rounding="ROUND_FLOOR"))
                if k_u >= n:
                    return Decimal(0)
                if k_u < 0:
                    k_u = 0
                r = t_val - Decimal(k_u)
                ss_unit = Decimal(k_u) + r * r - (t_val * t_val) / Decimal(n)
                return max(Decimal(0), span * span * ss_unit)

            cands: list[Decimal] = [t_lo, t_hi]
            k_a = int(t_lo.to_integral_value(rounding="ROUND_CEILING"))
            k_b = int(t_hi.to_integral_value(rounding="ROUND_FLOOR"))
            if k_a <= k_b:
                cands.append(Decimal(min(max(n // 2, k_a), k_b)))
                cands.append(Decimal(min(max((n + 1) // 2, k_a), k_b)))
            ss_max = max(_ss_exact(t_val) for t_val in cands)
            sd_max_exact = (ss_max / Decimal(n - ddof)).sqrt()

        sd_lo = max(Decimal(0), sd_dec - eps_s)
        if sd_max_exact < sd_lo - _DEC_TOL:
            ok = False
        elif sd_max_exact > sd_lo + _DEC_TOL:
            ok = True
        elif rounding == "up_or_down":
            ok = True
        else:
            ok = _quantize_dec(sd_max_exact, d_s, rounding) >= sd_dec

    out["sd_max_exact"] = _safe_float(float(sd_max_exact))
    out["sd_max_continuous"] = _safe_float(float(sd_max_cont))
    out["consistent"] = ok
    out["status"] = "consistent" if ok else "inconsistent"
    return out


# ---------------------------------------------------------------------------
# 3. Group Summary t-Recalculation + SD-vs-SE Confusion Probe
# ---------------------------------------------------------------------------


def _eval_two_sample_t(
    n1: int,
    m1: float,
    e_m1: float,
    s1: float,
    e_s1: float,
    n2: int,
    m2: float,
    e_m2: float,
    s2: float,
    e_s2: float,
    t_rep_abs: float,
    e_t: float,
) -> dict[str, Any]:
    diff_pt = m1 - m2
    diff_abs = abs(diff_pt)
    diff_lo = max(0.0, diff_abs - (e_m1 + e_m2))
    diff_hi = diff_abs + (e_m1 + e_m2)

    s1_lo = max(0.0, s1 - e_s1)
    s1_hi = s1 + e_s1
    s2_lo = max(0.0, s2 - e_s2)
    s2_hi = s2 + e_s2

    df_stud = float(n1 + n2 - 2)
    inv_n = (1.0 / n1) + (1.0 / n2)

    def _se_stud(a: float, b: float) -> float:
        sp2 = ((n1 - 1) * a * a + (n2 - 1) * b * b) / df_stud
        return math.sqrt(max(0.0, sp2 * inv_n))

    def _se_welch(a: float, b: float) -> float:
        return math.sqrt(max(0.0, (a * a) / n1 + (b * b) / n2))

    def _t_bounds(se_pt: float, se_lo: float, se_hi: float) -> tuple[float, float, float]:
        if se_pt > 0.0:
            t_pt = diff_pt / se_pt
        elif diff_abs == 0.0:
            t_pt = 0.0
        else:
            t_pt = math.copysign(math.inf, diff_pt)
        t_lo = (diff_lo / se_hi) if se_hi > 0.0 else (0.0 if diff_lo == 0.0 else math.inf)
        t_hi = (diff_hi / se_lo) if se_lo > 0.0 else (0.0 if diff_hi == 0.0 else math.inf)
        return t_pt, t_lo, t_hi

    stud_se_pt = _se_stud(s1, s2)
    stud_t_pt, stud_lo, stud_hi = _t_bounds(
        stud_se_pt, _se_stud(s1_lo, s2_lo), _se_stud(s1_hi, s2_hi)
    )

    welch_se_pt = _se_welch(s1, s2)
    welch_t_pt, welch_lo, welch_hi = _t_bounds(
        welch_se_pt, _se_welch(s1_lo, s2_lo), _se_welch(s1_hi, s2_hi)
    )

    v1 = (s1 * s1) / n1
    v2 = (s2 * s2) / n2
    w_den = (v1 * v1) / (n1 - 1) + (v2 * v2) / (n2 - 1)
    df_welch = ((v1 + v2) ** 2) / w_den if w_den > 0.0 else df_stud

    t_rep_lo = max(0.0, t_rep_abs - e_t)
    t_rep_hi = t_rep_abs + e_t

    stud_ok = (stud_lo <= t_rep_hi + _FLOAT_TOL) and (t_rep_lo <= stud_hi + _FLOAT_TOL)
    welch_ok = (welch_lo <= t_rep_hi + _FLOAT_TOL) and (t_rep_lo <= welch_hi + _FLOAT_TOL)

    st = _scipy_stats()
    p_stud = 2.0 * float(st.t.sf(abs(stud_t_pt), df_stud)) if math.isfinite(stud_t_pt) else 0.0
    p_welch = 2.0 * float(st.t.sf(abs(welch_t_pt), df_welch)) if math.isfinite(welch_t_pt) else 0.0

    return {
        "t_student": _safe_float(stud_t_pt),
        "t_student_abs_range": [_safe_float(stud_lo), _safe_float(stud_hi)],
        "df_student": df_stud,
        "p_student": _safe_float(min(1.0, max(0.0, p_stud))),
        "student_consistent": stud_ok,
        "t_welch": _safe_float(welch_t_pt),
        "t_welch_abs_range": [_safe_float(welch_lo), _safe_float(welch_hi)],
        "df_welch": _safe_float(df_welch),
        "p_welch": _safe_float(min(1.0, max(0.0, p_welch))),
        "welch_consistent": welch_ok,
        "degenerate": stud_se_pt == 0.0 and welch_se_pt == 0.0 and diff_abs == 0.0,
    }


def group_t_recalc_check(
    n1: int,
    m1: Any,
    sd1: Any,
    n2: int,
    m2: Any,
    sd2: Any,
    t_reported: Any,
    *,
    p_reported: Any | None = None,
    df_reported: Any | None = None,
    probe_sd_se: bool = True,
) -> dict[str, Any]:
    """Recalculate Student pooled & Welch t from group summaries with SD-vs-SE probe.

    Accounts for half-ULP rounding bounds on ``m1, sd1, m2, sd2, t_reported``. When both
    Student and Welch t fail to match ``|t_reported|``, probes substituting
    ``SD_i = SE_i * sqrt(n_i)`` (SE misreported as SD) and ``SD_i = sd_i / sqrt(n_i)``
    to detect classic SD-vs-SE reporting errors.
    """
    _validate_pos_int(n1, "n1", minimum=2)
    _validate_pos_int(n2, "n2", minimum=2)
    m1_d = _to_decimal(m1)
    sd1_d = _to_decimal(sd1)
    m2_d = _to_decimal(m2)
    sd2_d = _to_decimal(sd2)
    t_d = _to_decimal(t_reported)
    p_d = _to_decimal(p_reported) if p_reported is not None else None
    df_d = _to_decimal(df_reported) if df_reported is not None else None

    out: dict[str, Any] = {
        "test": "group_t",
        "n1": n1,
        "m1": _dec_str(m1_d),
        "sd1": _dec_str(sd1_d),
        "n2": n2,
        "m2": _dec_str(m2_d),
        "sd2": _dec_str(sd2_d),
        "t_reported": _dec_str(t_d),
        "p_reported": _dec_str(p_d),
        "df_reported": _dec_str(df_d),
        "matched_method": None,
        "sd_vs_se_probe": {"detected": False},
    }
    if sd1_d < 0 or sd2_d < 0:
        out.update(status="impossible", consistent=False, reason="negative SD")
        return out
    if df_d is not None and df_d <= 0:
        out.update(status="impossible", consistent=False, reason="df <= 0")
        return out
    if p_d is not None and (p_d < 0 or p_d > 1):
        out.update(status="impossible", consistent=False, reason="p-value outside [0, 1]")
        return out

    e_m1 = float(_half_ulp_of(m1_d))
    e_s1 = float(_half_ulp_of(sd1_d))
    e_m2 = float(_half_ulp_of(m2_d))
    e_s2 = float(_half_ulp_of(sd2_d))
    e_t = float(_half_ulp_of(t_d))

    base = _eval_two_sample_t(
        n1,
        float(m1_d),
        e_m1,
        float(sd1_d),
        e_s1,
        n2,
        float(m2_d),
        e_m2,
        float(sd2_d),
        e_s2,
        abs(float(t_d)),
        e_t,
    )
    out.update({k: v for k, v in base.items() if k != "degenerate"})

    if base["degenerate"] and t_d == 0:
        out.update(status="not_applicable", consistent=None)
        return out

    stud_ok = bool(base["student_consistent"])
    welch_ok = bool(base["welch_consistent"])
    if stud_ok or welch_ok:
        matched = "both" if (stud_ok and welch_ok) else ("student" if stud_ok else "welch")
        out.update(status="consistent", consistent=True, matched_method=matched)
        return out

    if probe_sd_se and (sd1_d > 0 or sd2_d > 0):
        sq1 = math.sqrt(n1)
        sq2 = math.sqrt(n2)
        # Direction A: SE reported in place of SD -> true SD_i = reported_i * sqrt(n_i)
        p_se_as_sd = _eval_two_sample_t(
            n1,
            float(m1_d),
            e_m1,
            float(sd1_d) * sq1,
            e_s1 * sq1,
            n2,
            float(m2_d),
            e_m2,
            float(sd2_d) * sq2,
            e_s2 * sq2,
            abs(float(t_d)),
            e_t,
        )
        if p_se_as_sd["student_consistent"] or p_se_as_sd["welch_consistent"]:
            pm = (
                "both"
                if (p_se_as_sd["student_consistent"] and p_se_as_sd["welch_consistent"])
                else ("student" if p_se_as_sd["student_consistent"] else "welch")
            )
            out.update(
                status="sd_vs_se_confusion",
                consistent=False,
                sd_vs_se_probe={
                    "detected": True,
                    "direction": "se_reported_as_sd",
                    "matched_method": pm,
                    "implied_sd1": _safe_float(float(sd1_d) * sq1),
                    "implied_sd2": _safe_float(float(sd2_d) * sq2),
                    "t_student_recalc": p_se_as_sd["t_student"],
                    "t_welch_recalc": p_se_as_sd["t_welch"],
                },
            )
            return out

        # Direction B: SD treated as SE (extra 1/sqrt(n) factor in t denominator)
        p_sd_as_se = _eval_two_sample_t(
            n1,
            float(m1_d),
            e_m1,
            float(sd1_d) / sq1,
            e_s1 / sq1,
            n2,
            float(m2_d),
            e_m2,
            float(sd2_d) / sq2,
            e_s2 / sq2,
            abs(float(t_d)),
            e_t,
        )
        if p_sd_as_se["student_consistent"] or p_sd_as_se["welch_consistent"]:
            pm = (
                "both"
                if (p_sd_as_se["student_consistent"] and p_sd_as_se["welch_consistent"])
                else ("student" if p_sd_as_se["student_consistent"] else "welch")
            )
            out.update(
                status="sd_vs_se_confusion",
                consistent=False,
                sd_vs_se_probe={
                    "detected": True,
                    "direction": "sd_used_as_se_in_t",
                    "matched_method": pm,
                    "t_student_recalc": p_sd_as_se["t_student"],
                    "t_welch_recalc": p_sd_as_se["t_welch"],
                },
            )
            return out

    out.update(status="inconsistent", consistent=False)
    return out


# ---------------------------------------------------------------------------
# 4. ANCHOR — Pooled Subgroup Variance Decomposition
# ---------------------------------------------------------------------------


def _min_between_ss(
    ns: Sequence[int],
    a_list: Sequence[Decimal],
    b_list: Sequence[Decimal],
) -> Decimal:
    """Exact minimum of ``sum_i n_i * (x_i - x_bar)^2`` for ``x_i in [a_i, b_i]``.

    Equivalently ``min_c sum_i n_i * dist(c, [a_i, b_i])^2``, solved in O(k log k) exact
    Decimal arithmetic by sweeping the piecewise-linear derivative across breakpoints.
    """
    events: dict[Decimal, tuple[int, Decimal]] = {}
    slope_a = 0
    intercept_b = Decimal(0)
    for n_i, a_i, b_i in zip(ns, a_list, b_list, strict=True):
        slope_a += n_i
        intercept_b += Decimal(n_i) * a_i
        da, db = events.get(a_i, (0, Decimal(0)))
        events[a_i] = (da - n_i, db - Decimal(n_i) * a_i)
        da2, db2 = events.get(b_i, (0, Decimal(0)))
        events[b_i] = (da2 + n_i, db2 + Decimal(n_i) * b_i)

    pts = sorted(events.keys())
    c_star = pts[0]
    found = False
    for idx, p in enumerate(pts):
        da, db = events[p]
        slope_a += da
        intercept_b += db
        if idx + 1 < len(pts):
            p_next = pts[idx + 1]
            if slope_a == 0:
                if intercept_b == 0:
                    return Decimal(0)
            else:
                c_cand = intercept_b / Decimal(slope_a)
                if p <= c_cand <= p_next:
                    c_star = c_cand
                    found = True
                    break
    if not found:
        # Evaluate at endpoints; minimum of convex function lies at one of the breakpoints
        def _obj(c_val: Decimal) -> Decimal:
            total = Decimal(0)
            for n_i, a_i, b_i in zip(ns, a_list, b_list, strict=True):
                if c_val < a_i:
                    d = a_i - c_val
                elif c_val > b_i:
                    d = c_val - b_i
                else:
                    continue
                total += Decimal(n_i) * d * d
            return total

        return min(_obj(p) for p in pts)

    ss_min = Decimal(0)
    for n_i, a_i, b_i in zip(ns, a_list, b_list, strict=True):
        if c_star < a_i:
            d = a_i - c_star
        elif c_star > b_i:
            d = c_star - b_i
        else:
            continue
        ss_min += Decimal(n_i) * d * d
    return ss_min


def _parse_subgroup_entry(
    entry: Mapping[str, Any] | Sequence[Any],
) -> tuple[int, Decimal, Decimal]:
    if isinstance(entry, Mapping):
        n_raw = entry.get("n")
        if n_raw is None:
            n_raw = entry.get("N")
        m_raw = entry.get("mean")
        if m_raw is None:
            m_raw = entry.get("m") if entry.get("m") is not None else entry.get("M")
        sd_raw = entry.get("sd")
        if sd_raw is None:
            sd_raw = entry.get("SD")
    elif isinstance(entry, (tuple, list)) and len(entry) == 3:
        n_raw, m_raw, sd_raw = entry
    else:
        raise ValueError("Each subgroup must be a dict {n, mean, sd} or 3-tuple (n, mean, sd).")

    n_i = _validate_pos_int(n_raw, "subgroup n", minimum=1)
    m_i = _to_decimal(m_raw)
    if sd_raw is None and n_i == 1:
        sd_i = Decimal("0")
    else:
        sd_i = _to_decimal(sd_raw)
    return n_i, m_i, sd_i


def anchor_variance_check(
    subgroups: Sequence[dict[str, Any] | tuple[int, Any, Any]],
    total_n: int,
    total_mean: Any,
    total_sd: Any,
    *,
    ddof: int = 1,
    probe_population: bool = True,
) -> dict[str, Any]:
    """Verify total ``(N, M_tot, SD_tot)`` against subgroups ``(n_i, M_i, SD_i)`` (ANCHOR).

    Uses exact ANOVA variance decomposition with half-ULP rounding bounds:

        (N - ddof) * SD_tot^2 = sum_i (n_i - ddof) * SD_i^2 + sum_i n_i * (M_i - M_tot)^2
    """
    if len(subgroups) < 2:
        raise ValueError("subgroups must contain at least 2 groups.")
    if ddof not in (0, 1):
        raise ValueError("ddof must be 0 or 1.")
    _validate_pos_int(total_n, "total_n", minimum=2 if ddof == 1 else 1)

    parsed = [_parse_subgroup_entry(g) for g in subgroups]
    tot_m = _to_decimal(total_mean)
    tot_sd = _to_decimal(total_sd)

    if tot_sd < 0 or any(sd_i < 0 for _, _, sd_i in parsed):
        return {
            "test": "anchor",
            "n_reported": total_n,
            "n_expected": sum(n_i for n_i, _, _ in parsed),
            "n_consistent": sum(n_i for n_i, _, _ in parsed) == total_n,
            "mean_reported": _dec_str(tot_m),
            "sd_reported": _dec_str(tot_sd),
            "consistent": False,
            "status": "impossible",
            "reason": "negative SD",
        }

    ns = [n_i for n_i, _, _ in parsed]
    ms = [m_i for _, m_i, _ in parsed]
    sds = [sd_i for _, _, sd_i in parsed]
    n_sum = sum(ns)
    n_consistent = n_sum == total_n

    with localcontext() as ctx:
        ctx.prec = 50
        e_ms = [_half_ulp_of(m_i) for m_i in ms]
        e_sds = [_half_ulp_of(sd_i) for sd_i in sds]
        e_tot_m = _half_ulp_of(tot_m)
        e_tot_sd = _half_ulp_of(tot_sd)

        m_exp = (
            sum((Decimal(n_i) * m_i for n_i, m_i in zip(ns, ms, strict=True)), Decimal(0))
            / Decimal(n_sum)
        )
        m_lo = sum(
            (Decimal(n_i) * (m_i - e_i) for n_i, m_i, e_i in zip(ns, ms, e_ms, strict=True)),
            Decimal(0),
        ) / Decimal(n_sum)
        m_hi = sum(
            (Decimal(n_i) * (m_i + e_i) for n_i, m_i, e_i in zip(ns, ms, e_ms, strict=True)),
            Decimal(0),
        ) / Decimal(n_sum)
        mean_consistent = (m_lo <= tot_m + e_tot_m + _DEC_TOL) and (
            tot_m - e_tot_m <= m_hi + _DEC_TOL
        )

        # Between-group SS: exact point, exact lower bound, triangle-inequality upper bound
        ss_between_pt = sum(
            (Decimal(n_i) * (m_i - m_exp) ** 2 for n_i, m_i in zip(ns, ms, strict=True)),
            Decimal(0),
        )
        ss_between_lo = _min_between_ss(
            ns,
            [m_i - e_i for m_i, e_i in zip(ms, e_ms, strict=True)],
            [m_i + e_i for m_i, e_i in zip(ms, e_ms, strict=True)],
        )
        eps_norm = sum(
            (Decimal(n_i) * e_i * e_i for n_i, e_i in zip(ns, e_ms, strict=True)),
            Decimal(0),
        ).sqrt()
        ss_between_hi = (ss_between_pt.sqrt() + eps_norm) ** 2

        def _sd_decomposition(dd: int) -> tuple[Decimal, Decimal, Decimal, Decimal, bool]:
            denom = Decimal(n_sum - dd)
            ss_w_pt = sum(
                (
                    Decimal(n_i - dd) * sd_i * sd_i
                    for n_i, sd_i in zip(ns, sds, strict=True)
                    if n_i > dd
                ),
                Decimal(0),
            )
            ss_w_lo = sum(
                (
                    Decimal(n_i - dd) * max(Decimal(0), sd_i - e_i) ** 2
                    for n_i, sd_i, e_i in zip(ns, sds, e_sds, strict=True)
                    if n_i > dd
                ),
                Decimal(0),
            )
            ss_w_hi = sum(
                (
                    Decimal(n_i - dd) * (sd_i + e_i) ** 2
                    for n_i, sd_i, e_i in zip(ns, sds, e_sds, strict=True)
                    if n_i > dd
                ),
                Decimal(0),
            )
            sd_exp = ((ss_w_pt + ss_between_pt) / denom).sqrt()
            sd_lo = ((ss_w_lo + ss_between_lo) / denom).sqrt()
            sd_hi = ((ss_w_hi + ss_between_hi) / denom).sqrt()
            ok_sd = (sd_lo <= tot_sd + e_tot_sd + _DEC_TOL) and (
                tot_sd - e_tot_sd <= sd_hi + _DEC_TOL
            )
            return ss_w_pt, sd_exp, sd_lo, sd_hi, ok_sd

        ss_within_pt, sd_exp, sd_lo, sd_hi, sd_consistent = _sd_decomposition(ddof)

        unweighted_avg_sd = sum(sds, Decimal(0)) / Decimal(len(sds))
        weighted_avg_sd = sum(
            (Decimal(n_i) * sd_i for n_i, sd_i in zip(ns, sds, strict=True)),
            Decimal(0),
        ) / Decimal(n_sum)
        naive_avg_suspected = (not sd_consistent) and (
            abs(tot_sd - unweighted_avg_sd) <= e_tot_sd + Decimal("0.01")
            or abs(tot_sd - weighted_avg_sd) <= e_tot_sd + Decimal("0.01")
        )

        mismatches: list[str] = []
        if not n_consistent:
            mismatches.append("n")
        if not mean_consistent:
            mismatches.append("mean")
        if not sd_consistent:
            mismatches.append("sd")

        consistent = n_consistent and mean_consistent and sd_consistent
        status = "consistent" if consistent else "inconsistent"
        if (
            not sd_consistent
            and n_consistent
            and mean_consistent
            and probe_population
            and ddof == 1
        ):
            _, _, _, _, pop_ok = _sd_decomposition(0)
            if pop_ok:
                status = "population_sd_suspected"

    return {
        "test": "anchor",
        "n_reported": total_n,
        "n_expected": n_sum,
        "n_consistent": n_consistent,
        "mean_reported": _dec_str(tot_m),
        "mean_expected": _safe_float(float(m_exp)),
        "mean_expected_range": [_safe_float(float(m_lo)), _safe_float(float(m_hi))],
        "mean_consistent": mean_consistent,
        "sd_reported": _dec_str(tot_sd),
        "sd_expected": _safe_float(float(sd_exp)),
        "sd_expected_range": [_safe_float(float(sd_lo)), _safe_float(float(sd_hi))],
        "sd_consistent": sd_consistent,
        "ss_within": _safe_float(float(ss_within_pt)),
        "ss_between": _safe_float(float(ss_between_pt)),
        "ddof": ddof,
        "mismatch_components": mismatches,
        "naive_sd_average_suspected": naive_avg_suspected,
        "consistent": consistent,
        "status": status,
    }



# ---------------------------------------------------------------------------
# 6. Markdown Pipe-Table Utilities + Duplicate Summary-Stat Tuple Scanner
# ---------------------------------------------------------------------------


@dataclass
class _SimplePipeTable:
    start_line: int
    headers: list[str]
    rows: list[list[str]]
    context: str
    context_before: str = ""
    context_after: str = ""


def _is_separator_row(line: str) -> bool:
    s = line.strip()
    if "-" not in s or ("---" not in s.replace(":", "").replace(" ", "") and "--" not in s):
        return False
    return bool(s) and all(ch in "|:- " for ch in s) and ("|" in s or s.count("-") >= 3)


def _split_cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.replace("\\|", "|").strip() for c in re.split(r"(?<!\\)\|", s)]


def _parse_pipe_tables_local(text: str) -> list[_SimplePipeTable]:
    lines = text.split("\n")
    tables: list[_SimplePipeTable] = []
    i = 0
    while i < len(lines) - 1:
        if "|" in lines[i] and _is_separator_row(lines[i + 1]) and "|" in lines[i + 1]:
            headers = _split_cells(lines[i])
            j = i + 2
            rows: list[list[str]] = []
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                cells = _split_cells(lines[j])
                rows.append((cells + [""] * len(headers))[: len(headers)])
                j += 1
            before = [ln for ln in lines[max(0, i - 4) : i] if ln.strip()][-3:]
            after = [ln for ln in lines[j : j + 4] if ln.strip()][:3]
            tables.append(
                _SimplePipeTable(
                    start_line=i + 1,
                    headers=headers,
                    rows=rows,
                    context="\n".join(before + after),
                    context_before="\n".join(before),
                    context_after="\n".join(after),
                )
            )
            i = j
            continue
        i += 1
    return tables


def _clean_cell(cell: str) -> str:
    return " ".join(cell.replace("*", " ").replace("_", " ").replace("`", " ").split())


_TOTAL_LABEL_RE = re.compile(
    r"^(?:grand total|genel toplam|total|toplam|overall|sum|all|tümü|tüm|toplam \(n\))\b"
)
_SUBTOTAL_RE = re.compile(r"subtotal|sub-total|ara toplam")
_METRIC_COL_RE = re.compile(
    r"accuracy|precision|recall|\bf1\b|f-1|f[- ]?score|f[- ]?measure|\bauc\b|\broc\b|"
    r"sensitivity|specificity|doğruluk|kesinlik|duyarlılık|özgüllük|\banma\b|kappa|\bmap\b|"
    r"bleu|rouge|\biou\b|dice|error rate|hata oranı|\bppv\b|\bnpv\b|macro|micro"
)
_COUNT_OR_PCT_HDR_RE = re.compile(
    r"^(?:n|f|%|pct)$|frequency|frekans|count|sayı|adet|percent|yüzde|\bn\s*\(\s*%\s*\)"
)
_TBL_MEAN_HDR_RE = re.compile(
    r"(?<![A-Za-zÇĞİÖŞÜçğıöşü])(?:mean|m|ort\.?|ortalama)(?![A-Za-zÇĞİÖŞÜçğıöşü])",
    re.IGNORECASE,
)
_TBL_SD_HDR_RE = re.compile(
    r"(?<![A-Za-zÇĞİÖŞÜçğıöşü])(?:sd|s\.d\.|std\.?|ss|s\.s\.)(?![A-Za-zÇĞİÖŞÜçğıöşü])",
    re.IGNORECASE,
)
_TBL_N_HDR_RE = re.compile(
    r"^(?:n|N)$|\bn\b|sample\s*size|örneklem|count|sayı|katılımcı|participants?",
    re.IGNORECASE,
)
_CELL_PM_RE = re.compile(
    rf"^(?P<m>-?{_NUM})[ ]{{0,6}}(?:±|\+/-)[ ]{{0,6}}(?P<sd>{_NUM})$"
)
_CELL_PAREN_RE = re.compile(
    rf"^(?P<m>-?{_NUM})[ ]{{0,4}}\([ ]{{0,3}}(?P<sd>{_NUM})[ ]{{0,3}}\)$"
)
_CELL_LABELED_MSD_RE = re.compile(
    rf"(?:M|Mean|Ort\.?|Ortalama)[ ]{{0,2}}[=:][ ]{{0,4}}(?P<m>-?{_NUM})"
    rf"[ ]{{0,2}}[,;][ ]{{0,2}}(?:SD|S\.D\.|Std\.?|SS|S\.S\.)[ ]{{0,2}}[=:]"
    rf"[ ]{{0,4}}(?P<sd>{_NUM})",
    re.IGNORECASE,
)
_TR_HINT_RE = re.compile(r"[0-9],[0-9]{1,4}(?![0-9])")
_EN_HINT_RE = re.compile(r"[0-9]\.[0-9]{1,4}(?![0-9])")


def _detect_lang_local(text: str) -> Literal["tr", "en"]:
    sample = text[:200_000]
    tr_n = len(_TR_HINT_RE.findall(sample))
    en_n = len(_EN_HINT_RE.findall(sample))
    return "tr" if tr_n > en_n else "en"


def _is_sd_header(header: str, *, lang: str, paired_mean_header: str = "") -> bool:
    hf = header.casefold()
    if _METRIC_COL_RE.search(hf):
        return False
    m = _TBL_SD_HDR_RE.search(hf)
    if not m:
        return False
    tok = m.group(0).casefold()
    if tok in {"ss", "s.s", "s.s."}:
        return lang == "tr" or ("ort" in paired_mean_header.casefold())
    return True


def _is_mean_header(header: str) -> bool:
    hf = header.casefold()
    if _METRIC_COL_RE.search(hf) or _COUNT_OR_PCT_HDR_RE.search(hf):
        return False
    if _TBL_SD_HDR_RE.search(hf):
        return False
    return bool(_TBL_MEAN_HDR_RE.search(hf))


def _extract_cell_msd(cell: str, header: str, *, lang: str) -> tuple[_ParsedDec, _ParsedDec] | None:
    c = _clean_cell(cell)
    if not c or "%" in c:
        return None
    m = _CELL_PM_RE.match(c) or _CELL_LABELED_MSD_RE.search(c)
    if m:
        mv = _parse_dec(m.group("m"), lang=lang)
        sv = _parse_dec(m.group("sd"), lang=lang)
        if mv is not None and sv is not None:
            return mv, sv
        return None
    m2 = _CELL_PAREN_RE.match(c)
    if m2 and not _COUNT_OR_PCT_HDR_RE.search(header.casefold()):
        mv = _parse_dec(m2.group("m"), lang=lang)
        sv = _parse_dec(m2.group("sd"), lang=lang)
        if mv is not None and sv is not None:
            return mv, sv
    return None


def scan_duplicate_summary_tuples(
    text: str,
    *,
    lang: str = "auto",
    doc: str | None = None,
    min_repeats: int = 3,
    min_decimals: int = 2,
    tables: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    """Detect verbatim repeated non-trivial ``(M, SD)`` tuples across ``>= 3`` distinct groups."""
    _validate_pos_int(min_repeats, "min_repeats", minimum=2)
    _validate_pos_int(min_decimals, "min_decimals", minimum=1)
    if not isinstance(text, str):
        return []
    resolved = _detect_lang_local(text) if lang == "auto" else lang
    parsed_tables = (
        list(tables)
        if tables is not None
        else _parse_pipe_tables_local(_blank_fences_and_comments(text))
    )

    occurrences: dict[tuple[Decimal, int, Decimal, int], list[dict[str, Any]]] = {}

    for tbl in parsed_tables:
        headers = [_clean_cell(h) for h in tbl.headers]
        # Pair adjacent (Mean, SD) columns first
        adj_pairs: list[tuple[int, int, str]] = []
        consumed: set[int] = set()
        j = 0
        while j < len(headers) - 1:
            if _is_mean_header(headers[j]) and _is_sd_header(
                headers[j + 1], lang=resolved, paired_mean_header=headers[j]
            ):
                col_label = f"{headers[j]} / {headers[j + 1]}"
                adj_pairs.append((j, j + 1, col_label))
                consumed.add(j)
                consumed.add(j + 1)
                j += 2
            else:
                j += 1

        for ridx, row in enumerate(tbl.rows):
            row_label_raw = _clean_cell(row[0]) if row else ""
            row_low = row_label_raw.casefold()
            if _TOTAL_LABEL_RE.match(row_low) or _SUBTOTAL_RE.search(row_low):
                continue
            row_label = row_label_raw or f"row_{ridx + 1}"
            row_line = int(tbl.start_line) + 2 + ridx

            # 1. Adjacent (M, SD) column pairs
            for mj, sj, col_label in adj_pairs:
                if mj >= len(row) or sj >= len(row):
                    continue
                mv = _parse_dec(_clean_cell(row[mj]), lang=resolved)
                sv = _parse_dec(_clean_cell(row[sj]), lang=resolved)
                if (
                    mv is None
                    or sv is None
                    or sv.value <= 0
                    or mv.decimals < min_decimals
                    or sv.decimals < min_decimals
                ):
                    continue
                key = (mv.value, mv.decimals, sv.value, sv.decimals)
                occurrences.setdefault(key, []).append(
                    {
                        "row": row_label,
                        "column": col_label,
                        "group_key": (row_label.casefold(), col_label.casefold()),
                        "line": row_line,
                    }
                )

            # 2. Combined single-cell (M ± SD / M (SD) / M = ..., SD = ...)
            for cj, hdr in enumerate(headers):
                if cj == 0 or cj in consumed or cj >= len(row):
                    continue
                if _METRIC_COL_RE.search(hdr.casefold()):
                    continue
                pair = _extract_cell_msd(row[cj], hdr, lang=resolved)
                if pair is None:
                    continue
                mv, sv = pair
                if (
                    sv.value <= 0
                    or mv.decimals < min_decimals
                    or sv.decimals < min_decimals
                ):
                    continue
                key = (mv.value, mv.decimals, sv.value, sv.decimals)
                occurrences.setdefault(key, []).append(
                    {
                        "row": row_label,
                        "column": hdr,
                        "group_key": (row_label.casefold(), hdr.casefold()),
                        "line": row_line,
                    }
                )

    findings: list[dict[str, Any]] = []
    for (m_val, m_dec, sd_val, sd_dec), items in sorted(
        occurrences.items(), key=lambda kv: (kv[1][0]["line"], str(kv[0][0]), str(kv[0][2]))
    ):
        seen_groups: dict[tuple[str, str], dict[str, Any]] = {}
        for it in items:
            gk = it["group_key"]
            if gk not in seen_groups:
                seen_groups[gk] = {
                    "row": it["row"],
                    "column": it["column"],
                    "line": it["line"],
                }
        if len(seen_groups) < min_repeats:
            continue
        m_fmt = f"{m_val:.{m_dec}f}"
        sd_fmt = f"{sd_val:.{sd_dec}f}"
        groups_list = list(seen_groups.values())
        first_line = min(g["line"] for g in groups_list)
        sample_labels = ", ".join(f"{g['row']} ({g['column']})" for g in groups_list[:5])
        findings.append(
            _make_finding(
                "FORENSICS_DUPLICATE_SUMMARY_STATS",
                SEVERITY_WARNING,
                "duplicate_stats",
                f"Identical summary-stat tuple (M = {m_fmt}, SD = {sd_fmt}) repeats verbatim "
                f"across {len(groups_list)} distinct groups: {sample_labels}.",
                doc=doc,
                line=first_line,
                excerpt=f"M = {m_fmt}, SD = {sd_fmt} ({len(groups_list)} groups)",
                details={
                    "mean": m_fmt,
                    "sd": sd_fmt,
                    "distinct_group_count": len(groups_list),
                    "occurrence_count": len(items),
                    "groups": groups_list,
                },
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 7. Document-Level Scanners (Wired into audit_text in stats_integrity.py)
# ---------------------------------------------------------------------------

_MEAN_RE = re.compile(
    rf"{_LB}(?:M|Mean|mean|Ort\.?|ort\.?|Ortalama|ortalama|X\u0304|x\u0304)"
    rf"(?:_[A-Za-zÇĞİÖŞÜçğıöşü0-9]+)?[ ]{{0,2}}[=:][ ]{{0,8}}(?P<m>-?{_NUM})(?![0-9])"
)
_SD_RE = re.compile(
    rf"{_LB}(?P<k>SD|sd|S\.D\.|Std\.?|std\.?|SS|ss|S\.S\.)"
    rf"(?:_[A-Za-zÇĞİÖŞÜçğıöşü0-9]+)?[ ]{{0,2}}[=:][ ]{{0,8}}(?P<sd>-?{_NUM})(?![0-9])"
)
_N_RE = re.compile(
    rf"{_LB}[nN](?:_[A-Za-zÇĞİÖŞÜçğıöşü0-9]+)?[ ]{{0,2}}=[ ]{{0,2}}(?P<n>[0-9][0-9.,]{{0,12}})"
)
_LITTLE_N_RE = re.compile(
    rf"{_LB}n(?:_[A-Za-zÇĞİÖŞÜçğıöşü0-9]+)?[ ]{{0,2}}=[ ]{{0,2}}(?P<n>[0-9][0-9.,]{{0,12}})"
)
_UL = r"[A-Za-zÇĞİÖŞÜçğıöşü]"
_CONT_AFTER_RE = re.compile(
    r"^[ ,]{0,2}(?:ms|msn|milliseconds?|sec|seconds?|saniye|sn|dk|min|minutes?|dakika|years?|"
    r"yıl|yaş|kg|cm|mm|km|hours?|saat|°|%|TL|\$|€|months?|ay\b)"
)
_CONT_BEFORE_RE = re.compile(
    rf"(?<!{_UL})(?:age|yaş|yaşı|reaction time|tepki süresi|weight|height|"
    rf"boy(?:\s+uzunluğu)?|kilo|bmi|income|gelir|time)(?!{_UL})"
)
_BINARY_CUE_RE = re.compile(
    r"\b(?:binary|dichotomous|bernoulli|dummy variable|indicator variable|0\s*/\s*1|"
    r"0\s+or\s+1|coded\s+(?:as\s+)?0|yes\s*/\s*no|pass\s*/\s*fail|true\s*/\s*false|"
    r"presence\s*/\s*absence|ikili\s+(?:değişken|kod|sonuç)|0\s+veya\s+1|kukla\s+değişken|"
    r"evet\s*/\s*hayır|başarılı\s*/\s*başarısız|var\s*/\s*yok)\b",
    re.IGNORECASE,
)
_SUM_SCORE_CUE_RE = re.compile(
    r"\b(?:total\s+score|sum\s+score|summed\s+score|composite\s+score|"
    r"toplam\s+puan|alt\s+ölçek\s+toplam)\b",
    re.IGNORECASE,
)
_SCALE_NPOINT_RE = re.compile(
    r"(?<![0-9])(?P<hi>[3-9]|1[01])(?:[ -]?point\s+likert|['’\-]?(?:li|lu|lı|lü)\s+likert)\b",
    re.IGNORECASE,
)
_SCALE_RANGE_RE = re.compile(
    r"(?:(?<![0-9])(?P<lo1>-?[0-9]{1,4})(?:[ ]{0,2}[-–—][ ]{0,2}|[ -]{1,2}(?:to|ile)[ -]{1,2})"
    r"(?P<hi1>-?[0-9]{1,4})[ ]{1,2}(?:point[ ]+)?(?:likert|scale|rating|puan[ ]+ölçeği|ölçeği|"
    r"arası(?:nda)?[ ]+(?:likert|ölçek|puan))\b|"
    r"\b(?:likert|scale|ölçek|puan[ ]+aralığı)[ ]{0,2}\([ ]{0,2}"
    r"(?P<lo2>-?[0-9]{1,4})(?:[ ]{0,2}[-–—][ ]{0,2}|[ -]{1,2}(?:to|ile)[ -]{1,2})"
    r"(?P<hi2>-?[0-9]{1,4})[ ]{0,2}\)|"
    r"\b(?:rated|scored|ranging|puanlanan)[ ]+(?:from[ ]+)?"
    r"(?P<lo3>-?[0-9]{1,4})(?:[ ]{0,2}[-–—][ ]{0,2}|[ -]{1,2}(?:to|ile)[ -]{1,2})"
    r"(?P<hi3>-?[0-9]{1,4})\b)",
    re.IGNORECASE,
)
_GROUP_T_EXCLUDE_RE = re.compile(
    r"paired[- ]?(?:samples? )?t|dependent[- ]?(?:samples? )?t|within[- ]?subjects?|"
    r"repeated[- ]?measures?|pre[- ]?(?:and|to|vs\.?|[-–—/])[- ]?post|pre[- ]?post|"
    r"bağımlı\s+(?:örneklem|grup)|eşleştirilmiş|tekrarlı\s+ölçüm|"
    r"ancova|manova|mixed[- ]?(?:effects?|model|linear)|\blmm\b|\bglmm\b|"
    r"covariat|adjusted\s+mean|düzeltilmiş\s+ortalama|regression|regresyon",
    re.IGNORECASE,
)
_SE_MENTION_RE = re.compile(
    r"(?<![A-Za-z])(?:SE|SEM|S\.E\.|SH|S\.H\.|standard\s+error|standart\s+hata)(?![A-Za-z])",
    re.IGNORECASE,
)
_PM_IN_TEXT_RE = re.compile(rf"(?P<m>-?{_NUM})[ ]{{0,6}}±[ ]{{0,6}}(?P<sd>{_NUM})(?![0-9])")
_NPCT_LEADING_INT_RE = re.compile(r"^(?P<n>[0-9][0-9.,]{0,15})[ ]*\([^)]*\)$")


def _fmt_opt_float(value: Any, *, digits: int = 3) -> str:
    if isinstance(value, (int, float)) and math.isfinite(value):
        return f"{value:.{digits}f}"
    return "n/a"


def _parse_pos_int_tok(token: str, lang: str) -> int | None:
    tok = token.strip()
    m_npct = _NPCT_LEADING_INT_RE.match(tok)
    if m_npct:
        tok = m_npct.group("n")
    p = _parse_dec(tok.rstrip(".,"), lang=lang, integer_context=True)
    if p is None or p.decimals != 0 or p.value <= 0:
        return None
    return int(p.value)


def _nearest_match(
    matches: Sequence[re.Match[str]], pos: int, max_dist: int
) -> re.Match[str] | None:
    best: re.Match[str] | None = None
    best_d = max_dist + 1
    for m in matches:
        dist = abs(m.start() - pos)
        if dist < best_d:
            best, best_d = m, dist
    return best


def _iter_para_n_m_sd(
    para: str, *, lang: str
) -> list[tuple[int, int, int, _ParsedDec, _ParsedDec, str]]:
    """Extract ``(start_pos, end_pos, n, mean, sd, row_or_clause_ctx)`` from a paragraph."""
    means = list(_MEAN_RE.finditer(para))
    if not means:
        return []
    sds = [
        m
        for m in _SD_RE.finditer(para)
        if (lang == "tr" or m.group("k").upper() != "SS")
        and (lang == "tr" or not m.group("k").upper().startswith("S.S"))
    ]
    ns = list(_N_RE.finditer(para))
    out: list[tuple[int, int, int, _ParsedDec, _ParsedDec, str]] = []
    for mm in means:
        l_start = para.rfind("\n", 0, mm.start()) + 1
        l_end = para.find("\n", mm.end())
        if l_end == -1:
            l_end = len(para)
        row_text = para[l_start:l_end]
        in_pipe = "|" in row_text and (
            row_text.lstrip().startswith("|") or row_text.count("|") >= 2
        )
        cand_ns = [m for m in ns if l_start <= m.start() < l_end] if in_pipe else ns
        cand_sds = [m for m in sds if l_start <= m.start() < l_end] if in_pipe else sds
        n_m = _nearest_match(cand_ns, mm.start(), 160)
        sd_m = _nearest_match(cand_sds, mm.end(), 90)
        if n_m is None or sd_m is None:
            continue
        n_val = _parse_pos_int_tok(n_m.group("n"), lang)
        m_num = _parse_dec(mm.group("m"), lang=lang)
        sd_num = _parse_dec(sd_m.group("sd"), lang=lang)
        if n_val is None or m_num is None or sd_num is None:
            continue
        after = para[mm.end() : mm.end() + 40]
        before_lo = max(l_start, mm.start() - 60) if in_pipe else max(0, mm.start() - 60)
        before = para[before_lo : mm.start()].casefold()
        if _CONT_AFTER_RE.search(after) or _CONT_BEFORE_RE.search(before):
            continue
        ctx_lo = max(l_start if in_pipe else 0, mm.start() - 220)
        end_pos = max(mm.end(), sd_m.end())
        ctx_hi = min(l_end if in_pipe else len(para), end_pos + 60)
        out.append((mm.start(), end_pos, n_val, m_num, sd_num, para[ctx_lo:ctx_hi]))
    return out


def scan_debit_text(
    nt: str,
    *,
    lang: str,
    rounding: str = "up_or_down",
    binary_asserted: bool = False,
    doc: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Scan normalized text for DEBIT binary (M, SD, n) inconsistencies."""
    findings: list[dict[str, Any]] = []
    checked = 0
    lines = _LineIndex(nt)
    fail_sev: Severity = SEVERITY_ERROR if binary_asserted else SEVERITY_WARNING

    for p_start, p_end in _paragraph_spans(nt):
        para = nt[p_start:p_end]
        for start, end, n_val, m_num, sd_num, local_ctx in _iter_para_n_m_sd(para, lang=lang):
            if not binary_asserted:
                if not _BINARY_CUE_RE.search(local_ctx):
                    continue
                if m_num.decimals == 0 or sd_num.decimals == 0:
                    continue
                if m_num.value < 0 or m_num.value > 1:
                    continue
            if n_val < 2:
                continue
            checked += 1
            res = debit_check(m_num.value, sd_num.value, n_val, rounding=rounding)
            line = lines.line_of(p_start + start)
            excerpt = _excerpt(para, max(0, start - 20), min(len(para), end + 30))
            if res["status"] == "population_sd_suspected":
                findings.append(
                    _make_finding(
                        "FORENSICS_DEBIT_POPULATION_SD",
                        SEVERITY_WARNING,
                        "debit",
                        f"DEBIT: binary (M = {res['mean']}, SD = {res['sd']}, n = {n_val}) "
                        f"is only consistent with population SD (ddof=0): {excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details={**res, "binary_asserted": binary_asserted},
                    )
                )
            elif res["status"] in {"inconsistent", "impossible"}:
                sev: Severity = (
                    SEVERITY_ERROR
                    if (binary_asserted or res["status"] == "impossible")
                    else fail_sev
                )
                findings.append(
                    _make_finding(
                        "FORENSICS_DEBIT_INCONSISTENT",
                        sev,
                        "debit",
                        f"DEBIT: binary (M = {res['mean']}, SD = {res['sd']}, n = {n_val}) "
                        f"cannot arise from {{0, 1}} data: {excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details={**res, "binary_asserted": binary_asserted},
                    )
                )
    return findings, checked


def _extract_inferred_scale_bounds(para: str) -> tuple[Decimal, Decimal] | None:
    if _SUM_SCORE_CUE_RE.search(para):
        return None
    bounds: set[tuple[Decimal, Decimal]] = set()
    for m in _SCALE_NPOINT_RE.finditer(para):
        hi = Decimal(m.group("hi"))
        bounds.add((Decimal(1), hi))
    for m in _SCALE_RANGE_RE.finditer(para):
        lo_s = m.group("lo1") or m.group("lo2") or m.group("lo3")
        hi_s = m.group("hi1") or m.group("hi2") or m.group("hi3")
        if lo_s is not None and hi_s is not None:
            lo_d, hi_d = Decimal(lo_s), Decimal(hi_s)
            if lo_d < hi_d:
                bounds.add((lo_d, hi_d))
    if len(bounds) != 1:
        return None
    return next(iter(bounds))


def scan_bhatia_davis_text(
    nt: str,
    *,
    lang: str,
    rounding: str = "up_or_down",
    scale_min: Decimal | float | None = None,
    scale_max: Decimal | float | None = None,
    doc: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Scan normalized text for Bhatia-Davis range-bound SD violations."""
    bounds_asserted = scale_min is not None and scale_max is not None
    explicit_bounds: tuple[Decimal, Decimal] | None = None
    if bounds_asserted:
        explicit_bounds = (_to_decimal(scale_min), _to_decimal(scale_max))
    findings: list[dict[str, Any]] = []
    checked = 0
    lines = _LineIndex(nt)
    sev: Severity = SEVERITY_ERROR if bounds_asserted else SEVERITY_WARNING

    for p_start, p_end in _paragraph_spans(nt):
        para = nt[p_start:p_end]
        bounds = explicit_bounds if bounds_asserted else _extract_inferred_scale_bounds(para)
        if bounds is None:
            continue
        lo_d, hi_d = bounds
        for start, end, n_val, m_num, sd_num, _ctx in _iter_para_n_m_sd(para, lang=lang):
            if n_val < 2:
                continue
            if not bounds_asserted:
                # Avoid false positives on unrelated variables (e.g. age/count) in same paragraph
                if m_num.value < lo_d or m_num.value > hi_d:
                    continue
            checked += 1
            res = bhatia_davis_check(
                m_num.value, sd_num.value, n_val, lo_d, hi_d, rounding=rounding
            )
            if res["status"] in {"inconsistent", "impossible"}:
                line = lines.line_of(p_start + start)
                excerpt = _excerpt(para, max(0, start - 20), min(len(para), end + 30))
                sd_max_val = res.get("sd_max_exact")
                msg = (
                    f"Bhatia-Davis: SD = {res['sd']} exceeds max possible "
                    f"{_fmt_opt_float(sd_max_val, digits=4)} on [{lo_d}, {hi_d}] "
                    f"(n = {n_val}, M = {res['mean']}): {excerpt}"
                    if sd_max_val is not None
                    else f"Bhatia-Davis: impossible value ({res.get('reason')}) on "
                    f"[{lo_d}, {hi_d}]: {excerpt}"
                )
                findings.append(
                    _make_finding(
                        "FORENSICS_BHATIA_DAVIS_EXCEEDED",
                        sev,
                        "bhatia_davis",
                        msg,
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details={**res, "scale_bounds_asserted": bounds_asserted},
                    )
                )
    return findings, checked


def _extract_group_tuples_for_t(
    para: str, *, lang: str
) -> list[tuple[int, int, _ParsedDec, _ParsedDec]]:
    """Extract distinct ``(pos, n, M, SD)`` group summaries for two-sample t recalculation."""
    ns = list(_LITTLE_N_RE.finditer(para))
    if len(ns) < 2:
        return []
    means = list(_MEAN_RE.finditer(para))
    sds = [
        m
        for m in _SD_RE.finditer(para)
        if (lang == "tr" or m.group("k").upper() != "SS")
        and (lang == "tr" or not m.group("k").upper().startswith("S.S"))
    ]
    used_m: set[int] = set()
    used_sd: set[int] = set()
    groups: list[tuple[int, int, _ParsedDec, _ParsedDec]] = []

    for nm in ns:
        n_val = _parse_pos_int_tok(nm.group("n"), lang)
        if n_val is None or n_val < 2:
            continue
        # Find nearest unused M and SD within +-85 chars of this n_i
        best_mi: int | None = None
        best_md = 86
        for idx, mm in enumerate(means):
            if idx in used_m:
                continue
            d = abs(mm.start() - nm.start())
            if d < best_md:
                best_mi, best_md = idx, d
        if best_mi is not None:
            mm = means[best_mi]
            best_si: int | None = None
            best_sd_dist = 75
            for idx, sm in enumerate(sds):
                if idx in used_sd:
                    continue
                d = abs(sm.start() - mm.end())
                if d < best_sd_dist:
                    best_si, best_sd_dist = idx, d
            if best_si is not None:
                sm = sds[best_si]
                mv = _parse_dec(mm.group("m"), lang=lang)
                sv = _parse_dec(sm.group("sd"), lang=lang)
                if mv is not None and sv is not None and sv.value >= 0:
                    used_m.add(best_mi)
                    used_sd.add(best_si)
                    groups.append((min(nm.start(), mm.start()), n_val, mv, sv))
                    continue

        # Fallback: `n = 25, 12.00 ± 1.00` only when SE/SEM is NOT mentioned in paragraph
        if not _SE_MENTION_RE.search(para):
            pm_cands = list(_PM_IN_TEXT_RE.finditer(para))
            pm = _nearest_match(pm_cands, nm.end(), 65)
            if pm is not None:
                mv = _parse_dec(pm.group("m"), lang=lang)
                sv = _parse_dec(pm.group("sd"), lang=lang)
                if mv is not None and sv is not None and sv.value >= 0:
                    groups.append((min(nm.start(), pm.start()), n_val, mv, sv))

    groups.sort(key=lambda g: g[0])
    return groups


def scan_group_t_text(
    nt: str,
    stat_results: Sequence[Any],
    *,
    lang: str,
    doc: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Scan paragraphs for independent-samples group (n, M, SD) vs t recalculation."""
    findings: list[dict[str, Any]] = []
    checked = 0
    lines = _LineIndex(nt)

    for p_start, p_end in _paragraph_spans(nt):
        para = nt[p_start:p_end]
        if _GROUP_T_EXCLUDE_RE.search(para):
            continue
        t_res_list = [
            r
            for r in stat_results
            if p_start <= r.start < p_end
            and r.test == "t"
            and r.stat_op == "="
            and r.df1 is not None
        ]
        if not t_res_list:
            continue
        groups = _extract_group_tuples_for_t(para, lang=lang)
        if len(groups) < 2:
            continue

        for res in t_res_list:
            rel_pos = res.start - p_start
            before = [g for g in groups if g[0] < rel_pos]
            chosen = before[-2:] if len(before) >= 2 else groups[:2]
            (_, n1, m1, sd1), (_, n2, m2, sd2) = chosen[0], chosen[1]
            df_val = float(res.df1.value)
            df_min = float(min(n1, n2) - 1)
            df_max = float(n1 + n2 - 2)
            # Strict df guard: only evaluate when df matches independent 2-group Student/Welch
            if not (df_min - 0.5 <= df_val <= df_max + 0.5):
                continue

            checked += 1
            chk = group_t_recalc_check(
                n1,
                m1.value,
                sd1.value,
                n2,
                m2.value,
                sd2.value,
                res.stat.value,
                p_reported=res.p.value,
                df_reported=res.df1.value,
            )
            line = lines.line_of(res.start)
            excerpt = _excerpt(res.raw, 0, len(res.raw))
            t_stud_s = _fmt_opt_float(chk.get("t_student"))
            t_welch_s = _fmt_opt_float(chk.get("t_welch"))
            if chk["status"] == "sd_vs_se_confusion":
                direction = chk["sd_vs_se_probe"].get("direction", "se_reported_as_sd")
                findings.append(
                    _make_finding(
                        "FORENSICS_SD_VS_SE_CONFUSION",
                        SEVERITY_WARNING,
                        "group_t",
                        f"Group t-recalc mismatch resolved by SD-vs-SE substitution "
                        f"({direction}): reported t = {chk['t_reported']}, naive Student t = "
                        f"{t_stud_s}, Welch t = {t_welch_s}: {excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details=chk,
                    )
                )
            elif chk["status"] == "inconsistent":
                findings.append(
                    _make_finding(
                        "FORENSICS_GROUP_T_MISMATCH",
                        SEVERITY_WARNING,
                        "group_t",
                        f"Reported t = {chk['t_reported']} disagrees with group summaries "
                        f"(Student t = {t_stud_s}, Welch t = {t_welch_s}): "
                        f"{excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details=chk,
                    )
                )
    return findings, checked


def scan_anchor_tables(
    tables: Sequence[Any],
    *,
    lang: str,
    doc: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Run ANCHOR pooled variance decomposition on Markdown tables with subgroup + Total rows."""
    findings: list[dict[str, Any]] = []
    checked = 0

    for tbl in tables:
        headers = [_clean_cell(h) for h in tbl.headers]
        total_idx: int | None = None
        has_subtotal = False
        for idx, row in enumerate(tbl.rows):
            lbl = _clean_cell(row[0]).casefold() if row else ""
            if _SUBTOTAL_RE.search(lbl):
                has_subtotal = True
            elif total_idx is None and _TOTAL_LABEL_RE.match(lbl):
                total_idx = idx
        if total_idx is None or has_subtotal:
            continue
        data_rows = [r for r in tbl.rows[:total_idx] if any(_clean_cell(c) for c in r[1:])]
        if len(data_rows) < 2:
            continue
        total_row = tbl.rows[total_idx]

        # Find sample-size column
        n_col: int | None = None
        for j, h in enumerate(headers):
            if j == 0:
                continue
            if _TBL_N_HDR_RE.search(h) and not _METRIC_COL_RE.search(h.casefold()):
                n_col = j
                break
        if n_col is None:
            continue

        # Identify (m_col, sd_col) adjacent pairs or combined M/SD columns
        targets: list[tuple[int, int | None, str]] = []
        consumed: set[int] = {0, n_col}
        j = 1
        while j < len(headers):
            if j in consumed:
                j += 1
                continue
            if (
                j + 1 < len(headers)
                and (j + 1) not in consumed
                and _is_mean_header(headers[j])
                and _is_sd_header(headers[j + 1], lang=lang, paired_mean_header=headers[j])
            ):
                targets.append((j, j + 1, f"{headers[j]} / {headers[j + 1]}"))
                consumed.add(j)
                consumed.add(j + 1)
                j += 2
                continue
            if not _METRIC_COL_RE.search(headers[j].casefold()) and not _COUNT_OR_PCT_HDR_RE.search(
                headers[j].casefold()
            ):
                if _extract_cell_msd(total_row[j], headers[j], lang=lang) is not None:
                    targets.append((j, None, headers[j]))
            j += 1

        if not targets:
            continue

        tot_n = _parse_pos_int_tok(_clean_cell(total_row[n_col]), lang)
        sub_ns = [_parse_pos_int_tok(_clean_cell(r[n_col]), lang) for r in data_rows]
        if tot_n is None or tot_n < 2 or any(v is None for v in sub_ns):
            continue

        line = int(tbl.start_line)
        excerpt_hdr = _excerpt(" | ".join(headers), 0, 160)

        for mj, sj, col_label in targets:
            if sj is not None:
                tot_m = _parse_dec(_clean_cell(total_row[mj]), lang=lang)
                tot_sd = _parse_dec(_clean_cell(total_row[sj]), lang=lang)
                sub_ms = [_parse_dec(_clean_cell(r[mj]), lang=lang) for r in data_rows]
                sub_sds = [_parse_dec(_clean_cell(r[sj]), lang=lang) for r in data_rows]
            else:
                tp = _extract_cell_msd(total_row[mj], headers[mj], lang=lang)
                if tp is None:
                    continue
                tot_m, tot_sd = tp
                sub_pairs = [_extract_cell_msd(r[mj], headers[mj], lang=lang) for r in data_rows]
                if any(p is None for p in sub_pairs):
                    continue
                sub_ms = [p[0] for p in sub_pairs if p is not None]
                sub_sds = [p[1] for p in sub_pairs if p is not None]

            if (
                tot_m is None
                or tot_sd is None
                or any(m is None for m in sub_ms)
                or any(s is None for s in sub_sds)
            ):
                continue

            subgroups_in: list[tuple[int, Decimal, Decimal]] = [
                (int(ni), mi.value, si.value)
                for ni, mi, si in zip(sub_ns, sub_ms, sub_sds, strict=True)
                if ni is not None and mi is not None and si is not None
            ]
            if len(subgroups_in) < 2:
                continue
            checked += 1
            res = anchor_variance_check(subgroups_in, tot_n, tot_m.value, tot_sd.value)
            if res["status"] == "population_sd_suspected":
                findings.append(
                    _make_finding(
                        "FORENSICS_ANCHOR_POPULATION_SD",
                        SEVERITY_WARNING,
                        "anchor",
                        f"ANCHOR ({col_label}): total SD = {res['sd_reported']} matches subgroup "
                        f"variance decomposition only under population SD (ddof=0; "
                        f"table line {line}).",
                        doc=doc,
                        line=line,
                        excerpt=excerpt_hdr,
                        details={"column": col_label, **res},
                    )
                )
            elif res["status"] in {"inconsistent", "impossible"}:
                mism = ", ".join(res.get("mismatch_components") or ["sd"])
                exp_m = _fmt_opt_float(res.get("mean_expected"))
                exp_sd = _fmt_opt_float(res.get("sd_expected"))
                findings.append(
                    _make_finding(
                        "FORENSICS_ANCHOR_MISMATCH",
                        SEVERITY_WARNING,
                        "anchor",
                        f"ANCHOR ({col_label}): total (N={tot_n}, M={res['mean_reported']}, "
                        f"SD={res['sd_reported']}) disagrees with subgroups on [{mism}] "
                        f"(expected N={res['n_expected']}, M={exp_m}, SD={exp_sd}; "
                        f"table line {line}).",
                        doc=doc,
                        line=line,
                        excerpt=excerpt_hdr,
                        details={"column": col_label, **res},
                    )
                )
    return findings, checked


# ---------------------------------------------------------------------------
# 8. Wave 2B High-Signal Table/Text Forensics:
#    group_f (3+ group One-Way ANOVA), regression_table, contingency_2x2
# ---------------------------------------------------------------------------

_V24_PATTERNS: dict[str, re.Pattern[str]] = {
    "p_expr": re.compile(
        rf"^(?:p[ ]{{0,2}})?(?P<op><=|>=|≤|≥|=|<|>)?[ ]{{0,4}}(?P<val>{_NUM})[*†‡#a-d]*$",
        re.IGNORECASE,
    ),
    "ci_pair": re.compile(
        rf"^[(\[]?[ ]*(?P<lo>-?{_NUM})[ ]*"
        rf"(?:to|ile|;|,(?=[ ]+)|[–—]|(?<=[0-9])[ ]*-[ ]*(?=-?[0-9.,]))"
        rf"[ ]*(?P<hi>-?{_NUM})[ ]*[)\]]?$",
        re.IGNORECASE,
    ),
    "ci_pair_en_nospace": re.compile(
        r"^[(\[]?[ ]*(?P<lo>-?[0-9]*\.[0-9]+)[ ]*,[ ]*(?P<hi>-?[0-9]*\.[0-9]+)[ ]*[)\]]?$"
    ),
    "est_with_ci": re.compile(
        rf"^(?P<est>-?{_NUM})[*†‡#]?[ ]*(?P<ci>[\(\[][^\)\]]+[\)\]])$"
    ),
    "group_f_exclude": re.compile(
        r"repeated[- ]?measures?|rm[- ]?anova|within[- ]?subjects?|mixed[- ]?(?:anova|model|"
        r"effects?|linear)|ancova|manova|two[- ]?way|three[- ]?way|factorial|"
        r"\b[234]\s*[x×]\s*[234]\b|interaction|etkileşim|greenhouse[- ]?geisser|"
        r"huynh[- ]?feldt|sphericity|küresellik|covariat|adjusted\s+mean|"
        r"düzeltilmiş\s+ortalama|tekrarlı\s+ölçüm|iki\s+yönlü|karma\s+anova|"
        r"\blmm\b|\bglmm\b|kruskal|friedman",
        re.IGNORECASE,
    ),
    "table_f_stat": re.compile(
        rf"{_LB}F[ ]{{0,2}}\([ ]{{0,2}}(?P<df1>[0-9][0-9.,]{{0,12}})[ ]{{0,2}}[,;][ ]{{0,2}}"
        rf"(?P<df2>[0-9][0-9.,]{{0,12}})[ ]{{0,2}}\)[ ]{{0,4}}=[ ]{{0,6}}(?P<f>{_NUM})"
        rf"(?:[ ]{{0,3}}[,;][ ]{{0,3}}p[ ]{{0,4}}(?P<pop><=|>=|≤|≥|=|<|>)[ ]{{0,4}}(?P<p>{_NUM}))?"
    ),
    "reg_unstd_hdr": re.compile(
        r"^(?:b|unstd\.?\s*b|coef\.?|coeff\.?|coefficient|estimate|est\.?|slope|β_?unstd|"
        r"log[- ]?odds|log[- ]?hr|log[- ]?rr)$|"
        r"\b(?:unstandardized\s+b|regression\s+coef|katsayı|tahmin)\b",
        re.IGNORECASE,
    ),
    "reg_beta_hdr": re.compile(
        r"^(?:β|beta|std\.?\s*β|std\.?\s*beta|standardized\s+beta|b\s*\(se\)|β\s*\(se\))$",
        re.IGNORECASE,
    ),
    "reg_ratio_hdr": re.compile(
        r"^(?:a?or|a?hr|a?rr|irr|exp\s*\(\s*[bβ]\s*\)|e\^?[bβ]|odds\s*ratio|hazard\s*ratio|"
        r"risk\s*ratio|relative\s*risk|incidence\s*rate\s*ratio)"
        r"(?:[ ]*\([^)]*\))?$",
        re.IGNORECASE,
    ),
    "reg_se_hdr": re.compile(
        r"^(?:se|s\.e\.|std\.?\s*err(?:or)?\.?|standard\s*error|sh|s\.h\.|standart\s*hata)"
        r"(?:[ ]*\([^)]*\))?$",
        re.IGNORECASE,
    ),
    "reg_t_hdr": re.compile(
        r"^(?:\|?t\|?|t[- ]?(?:val(?:ue)?|stat(?:istic)?|score|değer))$",
        re.IGNORECASE,
    ),
    "reg_z_hdr": re.compile(
        r"^(?:\|?z\|?|z[- ]?(?:val(?:ue)?|stat(?:istic)?|score|değer)|wald\s*z)$",
        re.IGNORECASE,
    ),
    "reg_p_hdr": re.compile(
        r"^(?:p|p[- ]?(?:val(?:ue)?|değer)|sig\.?|pr\s*>\s*\|[tz]\|)$",
        re.IGNORECASE,
    ),
    "reg_ci_hdr": re.compile(
        r"(?:9[059]\s*%|%\s*9[059])\s*(?:ci|ga|conf\.?\s*int)|^(?:ci|ga|95%ci|%95ga)$|"
        r"\b(?:confidence\s+interval|güven\s+aralığı)\b",
        re.IGNORECASE,
    ),
    "reg_ci_lo_hdr": re.compile(
        r"^(?:llci|ci[- _]?(?:lo|low|lower|min)|lower(?:[ ]+95%?)?(?:[ ]+ci)?|"
        r"95%?[ ]*ci[ ]*lower|alt[ ]*sınır|ga[ ]*alt)$",
        re.IGNORECASE,
    ),
    "reg_ci_hi_hdr": re.compile(
        r"^(?:ulci|ci[- _]?(?:hi|high|upper|max)|upper(?:[ ]+95%?)?(?:[ ]+ci)?|"
        r"95%?[ ]*ci[ ]*upper|üst[ ]*sınır|ga[ ]*üst)$",
        re.IGNORECASE,
    ),
    "reg_asym_ctx": re.compile(
        r"\b(?:bootstrap(?:ped)?|bca\b|profile\s+likelihood|credible\s+interval|\bcri\b|\bhdi\b|"
        r"bayesian|quantile|percentile\s+ci|exact\s+ci|clopper[- ]?pearson|wilson|"
        r"bias[- ]?corrected)\b",
        re.IGNORECASE,
    ),
    "reg_skip_row": re.compile(
        r"^(?:r\s*2|r²|adj\.?\s*r|adjusted\s+r|pseudo[- ]?r|aic|bic|log[- ]?lik|deviance|"
        r"observations?|obs\.?|sample\s+size|n\b|model\s+fit|f\s*\(|chi2|χ2|total|toplam|"
        r"residual|df\b|nagelkerke|cox[- ]?snell)",
        re.IGNORECASE,
    ),
    "reg_ref_cell": re.compile(
        r"^(?:ref\.?|reference|referans|1(?:\.0+)?[ ]*\(ref\.?\)|—|-|–)$",
        re.IGNORECASE,
    ),
    "reg_df_ctx": re.compile(
        r"(?<![A-Za-z])df[ ]{0,2}=[ ]{0,2}(?P<df>[1-9][0-9]{0,5})\b",
        re.IGNORECASE,
    ),
    "cont_exclude_ctx": re.compile(
        r"\b(?:mcnemar|paired|matched|eşleştirilmiş|bağımlı|mantel[- ]?haenszel|stratified|"
        r"tabakalı|adjusted|düzeltilmiş|\baor\b|\barr\b|\bahr\b|multivariable|multivariate|"
        r"logistic\s+regression|lojistik\s+regresyon|cox\s+regression|poisson|confusion\s+matrix|"
        r"karmaşıklık\s+matrisi)\b",
        re.IGNORECASE,
    ),
    "cont_chi2": re.compile(
        rf"{_LB}(?:χ ?2|χ\^2|[Cc]hi[- ]?(?:2|\^2|squared?|kare)|X2|[Kk]i[- ]?kare)"
        rf"(?:[ ]{{0,2}}\([^)\n]{{1,24}}\))?[ ]{{0,4}}=[ ]{{0,6}}(?P<chi2>{_NUM})"
        rf"(?:[ ]{{0,3}}[,;][ ]{{0,3}}p[ ]{{0,4}}(?P<pop><=|>=|≤|≥|=|<|>)[ ]{{0,4}}(?P<p>{_NUM}))?"
    ),
    "cont_fisher": re.compile(
        rf"\bfisher(?:'s|’s)?[ ]+(?:exact|kesin)(?:[ ]+(?:test|testi))?"
        rf"[ ]{{0,4}}(?:[,;(][ ]{{0,4}})?p[ ]{{0,4}}(?P<pop><=|>=|≤|≥|=|<|>)"
        rf"[ ]{{0,4}}(?P<p>{_NUM})",
        re.IGNORECASE,
    ),
    "cont_or": re.compile(
        rf"(?<![A-Za-z])(?:OR|Odds[ ]+Ratio)[ ]{{0,2}}=[ ]{{0,6}}(?P<or>{_NUM})"
    ),
    "cont_rr": re.compile(
        rf"(?<![A-Za-z])(?:RR|Risk[ ]+Ratio|Relative[ ]+Risk)[ ]{{0,2}}=[ ]{{0,6}}(?P<rr>{_NUM})"
    ),
    "strip_stars": re.compile(r"[*†‡#]+$"),
    "caption_start": re.compile(r"^(?:table|tablo)\s+[0-9]+", re.IGNORECASE),
}


def _norm_p_op(op: str | None) -> str:
    if not op:
        return "="
    if op == "≤":
        return "<="
    if op == "≥":
        return ">="
    return op


def _parse_p_expr(raw: Any, *, lang: str = "en") -> tuple[str, _ParsedDec] | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, _ParsedDec):
        return "=", raw
    if isinstance(raw, (int, float, Decimal)):
        d = _to_decimal(raw)
        return "=", _ParsedDec(value=d, decimals=_decimals_of(d), raw=_dec_str(d) or "")
    if isinstance(raw, str):
        cleaned = _clean_cell(raw).strip()
        if not cleaned or cleaned.casefold() in {"-", "--", "—", "–", "ns", "n.s.", "na", "n/a"}:
            return None
        m = _V24_PATTERNS["p_expr"].match(cleaned)
        if not m:
            return None
        parsed = _parse_dec(m.group("val"), lang=lang)
        if parsed is None:
            return None
        return _norm_p_op(m.group("op")), parsed
    return None


def _p_matches_interval(
    p_dec: _ParsedDec,
    p_op: str,
    p_lo: float,
    p_hi: float,
    *,
    extra_tol: float = 1e-12,
) -> bool:
    pv = float(p_dec.value)
    ep = float(p_dec.half_ulp)
    op = _norm_p_op(p_op)
    if op == "=":
        return (p_lo <= pv + ep + extra_tol) and (pv - ep - extra_tol <= p_hi)
    if op in {"<", "<="}:
        return p_lo <= pv + extra_tol
    if op in {">", ">="}:
        return p_hi >= pv - extra_tol
    return False


def _parse_ci_bounds(raw: Any, *, lang: str = "en") -> tuple[_ParsedDec, _ParsedDec] | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            d_lo = _to_decimal(raw[0])
            d_hi = _to_decimal(raw[1])
        except ValueError:
            return None
        return (
            _ParsedDec(value=d_lo, decimals=_decimals_of(d_lo), raw=_dec_str(d_lo) or ""),
            _ParsedDec(value=d_hi, decimals=_decimals_of(d_hi), raw=_dec_str(d_hi) or ""),
        )
    if isinstance(raw, str):
        cleaned = _clean_cell(raw).strip().replace("\u2212", "-")
        if not cleaned or _V24_PATTERNS["reg_ref_cell"].match(cleaned):
            return None
        m = _V24_PATTERNS["ci_pair"].match(cleaned)
        if m is None and lang == "en":
            m = _V24_PATTERNS["ci_pair_en_nospace"].match(cleaned)
        if m is None:
            return None
        lo = _parse_dec(m.group("lo"), lang=lang)
        hi = _parse_dec(m.group("hi"), lang=lang)
        if lo is None or hi is None:
            return None
        return lo, hi
    return None


def _table_own_context_local(tbl: Any) -> str:
    """Extract only caption/note lines belonging to ``tbl`` (no bleed across adjacent tables)."""
    before_raw = getattr(tbl, "context_before", None)
    after_raw = getattr(tbl, "context_after", None)
    if before_raw is not None or after_raw is not None:
        b_lines = [ln.strip() for ln in (before_raw or "").split("\n") if ln.strip()]
        last_pipe = -1
        for idx, ln in enumerate(b_lines):
            if "|" in ln and (ln.startswith("|") or ln.count("|") >= 2):
                last_pipe = idx
        kept = b_lines[last_pipe + 1 :]
        a_lines = [ln.strip() for ln in (after_raw or "").split("\n") if ln.strip()]
        for ln in a_lines:
            if (
                ("|" in ln and (ln.startswith("|") or ln.count("|") >= 2))
                or _V24_PATTERNS["caption_start"].match(ln)
                or ln.startswith("#")
            ):
                break
            kept.append(ln)
        return "\n".join(kept)
    return str(getattr(tbl, "context", "") or "")


def _welch_oneway_f(
    ns: Sequence[int], ms: Sequence[float], sds: Sequence[float]
) -> tuple[float, float, float] | None:
    """Exact Welch (1951) one-way ANOVA returning ``(F, df1, df2)`` or ``None`` if degenerate."""
    k = len(ns)
    if k < 2 or any(n_i < 2 for n_i in ns) or any(s_i <= 0.0 for s_i in sds):
        return None
    ws = [float(n_i) / (s_i * s_i) for n_i, s_i in zip(ns, sds, strict=True)]
    w_sum = sum(ws)
    if w_sum <= 0.0:
        return None
    m_bar = sum(w * m_i for w, m_i in zip(ws, ms, strict=True)) / w_sum
    a_num = sum(w * ((m_i - m_bar) ** 2) for w, m_i in zip(ws, ms, strict=True))
    c_w = sum(
        ((1.0 - w / w_sum) ** 2) / float(n_i - 1)
        for w, n_i in zip(ws, ns, strict=True)
    )
    df1 = float(k - 1)
    if c_w <= 0.0:
        return 0.0, df1, float(sum(ns) - k)
    df2 = float(k * k - 1) / (3.0 * c_w)
    denom = 1.0 + (2.0 * float(k - 2) / float(k * k - 1)) * c_w
    f_val = (a_num / df1) / denom
    return f_val, df1, df2


def _eval_oneway_f(
    ns: Sequence[int],
    ms_d: Sequence[Decimal],
    sds_d: Sequence[Decimal],
    e_ms_d: Sequence[Decimal],
    e_sds_d: Sequence[Decimal],
    f_rep: float,
    e_f: float,
    p_parsed: tuple[str, _ParsedDec] | None,
) -> dict[str, Any]:
    k = len(ns)
    n_tot = sum(ns)
    df1 = k - 1
    df2 = n_tot - k
    st = _scipy_stats()

    with localcontext() as ctx:
        ctx.prec = 50
        m_grand = (
            sum((Decimal(n_i) * m_i for n_i, m_i in zip(ns, ms_d, strict=True)), Decimal(0))
            / Decimal(n_tot)
        )
        ss_b_pt = sum(
            (Decimal(n_i) * (m_i - m_grand) ** 2 for n_i, m_i in zip(ns, ms_d, strict=True)),
            Decimal(0),
        )
        ss_b_lo = _min_between_ss(
            ns,
            [m_i - e_i for m_i, e_i in zip(ms_d, e_ms_d, strict=True)],
            [m_i + e_i for m_i, e_i in zip(ms_d, e_ms_d, strict=True)],
        )
        eps_norm = sum(
            (Decimal(n_i) * e_i * e_i for n_i, e_i in zip(ns, e_ms_d, strict=True)),
            Decimal(0),
        ).sqrt()
        ss_b_hi = (ss_b_pt.sqrt() + eps_norm) ** 2

        ss_w_pt = sum(
            (
                Decimal(n_i - 1) * sd_i * sd_i
                for n_i, sd_i in zip(ns, sds_d, strict=True)
                if n_i > 1
            ),
            Decimal(0),
        )
        ss_w_lo = sum(
            (
                Decimal(n_i - 1) * max(Decimal(0), sd_i - e_i) ** 2
                for n_i, sd_i, e_i in zip(ns, sds_d, e_sds_d, strict=True)
                if n_i > 1
            ),
            Decimal(0),
        )
        ss_w_hi = sum(
            (
                Decimal(n_i - 1) * (sd_i + e_i) ** 2
                for n_i, sd_i, e_i in zip(ns, sds_d, e_sds_d, strict=True)
                if n_i > 1
            ),
            Decimal(0),
        )

    ms_b_pt = float(ss_b_pt) / float(df1)
    ms_w_pt = float(ss_w_pt) / float(df2)
    if ms_w_pt > 0.0:
        f_stud_pt = ms_b_pt / ms_w_pt
    elif ms_b_pt == 0.0:
        f_stud_pt = 0.0
    else:
        f_stud_pt = math.inf

    ms_b_lo = float(ss_b_lo) / float(df1)
    ms_b_hi = float(ss_b_hi) / float(df1)
    ms_w_lo = float(ss_w_lo) / float(df2)
    ms_w_hi = float(ss_w_hi) / float(df2)
    f_stud_lo = (ms_b_lo / ms_w_hi) if ms_w_hi > 0.0 else (0.0 if ms_b_lo == 0.0 else math.inf)
    f_stud_hi = (ms_b_hi / ms_w_lo) if ms_w_lo > 0.0 else (0.0 if ms_b_hi == 0.0 else math.inf)

    f_rep_lo = max(0.0, f_rep - e_f)
    f_rep_hi = f_rep + e_f
    stud_f_ok = (f_stud_lo <= f_rep_hi + _FLOAT_TOL) and (f_rep_lo <= f_stud_hi + _FLOAT_TOL)

    p_stud_pt = float(st.f.sf(max(0.0, f_stud_pt), df1, df2)) if math.isfinite(f_stud_pt) else 0.0
    p_stud_lo = float(st.f.sf(max(0.0, f_stud_hi), df1, df2)) if math.isfinite(f_stud_hi) else 0.0
    p_stud_hi = float(st.f.sf(max(0.0, f_stud_lo), df1, df2)) if math.isfinite(f_stud_lo) else 0.0
    p_stud_pt = min(1.0, max(0.0, p_stud_pt))
    p_stud_lo = min(1.0, max(0.0, p_stud_lo))
    p_stud_hi = min(1.0, max(0.0, p_stud_hi))
    stud_p_ok = (
        True
        if p_parsed is None
        else _p_matches_interval(p_parsed[1], p_parsed[0], p_stud_lo, p_stud_hi)
    )

    # Welch one-way ANOVA (Welch 1951) with conservative half-ULP sensitivity interval.
    ms_f = [float(m_i) for m_i in ms_d]
    sds_f = [float(s_i) for s_i in sds_d]
    e_ms_f = [float(e_i) for e_i in e_ms_d]
    e_sds_f = [float(e_i) for e_i in e_sds_d]
    welch_pt = _welch_oneway_f(ns, ms_f, sds_f)
    f_welch_pt: float | None = None
    f_welch_lo: float | None = None
    f_welch_hi: float | None = None
    df2_welch: float | None = None
    p_welch_pt: float | None = None
    welch_f_ok = False
    welch_p_ok = p_parsed is None
    if welch_pt is not None:
        fw_val, w_df1, w_df2 = welch_pt
        f_welch_pt = fw_val
        df2_welch = w_df2
        # Linear sensitivity + endpoint spread bounds
        sens = 0.0
        for idx in range(k):
            if e_ms_f[idx] > 0.0:
                h_m = max(1e-6, 1e-6 * abs(ms_f[idx]))
                m_plus = list(ms_f)
                m_minus = list(ms_f)
                m_plus[idx] += h_m
                m_minus[idx] -= h_m
                fp = _welch_oneway_f(ns, m_plus, sds_f)
                fm = _welch_oneway_f(ns, m_minus, sds_f)
                if fp is not None and fm is not None:
                    sens += abs((fp[0] - fm[0]) / (2.0 * h_m)) * e_ms_f[idx]
            if e_sds_f[idx] > 0.0:
                h_s = min(0.25 * sds_f[idx], max(1e-6, 1e-6 * sds_f[idx]))
                if h_s > 0.0:
                    s_plus = list(sds_f)
                    s_minus = list(sds_f)
                    s_plus[idx] += h_s
                    s_minus[idx] -= h_s
                    fp = _welch_oneway_f(ns, ms_f, s_plus)
                    fm = _welch_oneway_f(ns, ms_f, s_minus)
                    if fp is not None and fm is not None:
                        sens += abs((fp[0] - fm[0]) / (2.0 * h_s)) * e_sds_f[idx]
        fw_cands = [max(0.0, fw_val - 1.25 * sens), fw_val + 1.25 * sens]
        sds_hi = [s + e for s, e in zip(sds_f, e_sds_f, strict=True)]
        sds_lo = [max(1e-9, s - e) for s, e in zip(sds_f, e_sds_f, strict=True)]
        w_sh = _welch_oneway_f(ns, ms_f, sds_hi)
        w_sl = _welch_oneway_f(ns, ms_f, sds_lo)
        if w_sh is not None:
            fw_cands.append(w_sh[0])
        if w_sl is not None:
            fw_cands.append(w_sl[0])
        f_welch_lo = max(0.0, min(fw_cands))
        f_welch_hi = max(fw_cands)
        welch_f_ok = (f_welch_lo <= f_rep_hi + _FLOAT_TOL) and (
            f_rep_lo <= f_welch_hi + _FLOAT_TOL
        )
        p_welch_pt = min(1.0, max(0.0, float(st.f.sf(max(0.0, fw_val), w_df1, w_df2))))
        df2_lo_w = min(w_df2, w_sh[2] if w_sh else w_df2, w_sl[2] if w_sl else w_df2)
        df2_hi_w = max(w_df2, w_sh[2] if w_sh else w_df2, w_sl[2] if w_sl else w_df2)
        p_w_lo = min(1.0, max(0.0, float(st.f.sf(max(0.0, f_welch_hi), w_df1, df2_hi_w))))
        p_w_hi = min(1.0, max(0.0, float(st.f.sf(max(0.0, f_welch_lo), w_df1, df2_lo_w))))
        welch_p_ok = (
            True
            if p_parsed is None
            else _p_matches_interval(p_parsed[1], p_parsed[0], p_w_lo, p_w_hi)
        )

    return {
        "f_student": _safe_float(f_stud_pt),
        "f_student_range": [_safe_float(f_stud_lo), _safe_float(f_stud_hi)],
        "df1_student": df1,
        "df2_student": df2,
        "p_student": _safe_float(p_stud_pt),
        "p_student_range": [_safe_float(p_stud_lo), _safe_float(p_stud_hi)],
        "student_f_consistent": stud_f_ok,
        "student_p_consistent": stud_p_ok,
        "student_consistent": stud_f_ok and stud_p_ok,
        "f_welch": _safe_float(f_welch_pt) if f_welch_pt is not None else None,
        "f_welch_range": (
            [_safe_float(f_welch_lo), _safe_float(f_welch_hi)]
            if f_welch_lo is not None and f_welch_hi is not None
            else None
        ),
        "df1_welch": df1 if f_welch_pt is not None else None,
        "df2_welch": _safe_float(df2_welch) if df2_welch is not None else None,
        "p_welch": _safe_float(p_welch_pt) if p_welch_pt is not None else None,
        "welch_f_consistent": welch_f_ok,
        "welch_p_consistent": welch_p_ok,
        "welch_consistent": welch_f_ok and welch_p_ok,
        "degenerate": ms_w_pt == 0.0 and ms_b_pt == 0.0,
    }


def group_f_recalc_check(
    groups: Sequence[dict[str, Any] | tuple[int, Any, Any]],
    f_reported: Any,
    *,
    p_reported: Any | None = None,
    p_op: str = "=",
    df1_reported: Any | None = None,
    df2_reported: Any | None = None,
    probe_sd_se: bool = True,
) -> dict[str, Any]:
    """Recalculate one-way ANOVA F (Student & Welch) from 3+ group ``(n, M, SD)`` summaries.

    Uses exact ``Decimal`` half-ULP rounding bounds on group means, SDs, and reported ``F``/``p``,
    plus an automatic SD-vs-SE confusion probe when ``F`` mismatches.
    """
    if isinstance(groups, (str, bytes)) or len(groups) < 3:
        raise ValueError("group_f_recalc_check requires at least 3 groups.")
    parsed = [_parse_subgroup_entry(g) for g in groups]
    ns = [n_i for n_i, _, _ in parsed]
    ms_d = [m_i for _, m_i, _ in parsed]
    sds_d = [sd_i for _, _, sd_i in parsed]
    k = len(ns)
    n_tot = sum(ns)
    if n_tot <= k:
        raise ValueError(f"Total sample size ({n_tot}) must exceed number of groups ({k}).")

    f_d = _to_decimal(f_reported)
    df1_d = _to_decimal(df1_reported) if df1_reported is not None else None
    df2_d = _to_decimal(df2_reported) if df2_reported is not None else None

    p_parsed: tuple[str, _ParsedDec] | None = None
    if p_reported is not None:
        p_parsed = _parse_p_expr(p_reported)
        if p_parsed is None:
            raise ValueError(f"Cannot parse p_reported value {p_reported!r}.")
        if p_op != "=" and p_parsed[0] == "=":
            p_parsed = (_norm_p_op(p_op), p_parsed[1])

    out: dict[str, Any] = {
        "test": "group_f",
        "k": k,
        "n_total": n_tot,
        "f_reported": _dec_str(f_d),
        "p_reported": _dec_str(p_parsed[1].value) if p_parsed is not None else None,
        "p_op": p_parsed[0] if p_parsed is not None else None,
        "df1_reported": _dec_str(df1_d),
        "df2_reported": _dec_str(df2_d),
        "matched_method": None,
        "df_consistent": True,
        "sd_vs_se_probe": {"detected": False},
    }

    if f_d < 0:
        out.update(status="impossible", consistent=False, reason="negative F-statistic")
        return out
    if any(sd_i < 0 for sd_i in sds_d):
        out.update(status="impossible", consistent=False, reason="negative SD")
        return out
    if df1_d is not None and df1_d <= 0:
        out.update(status="impossible", consistent=False, reason="df1 <= 0")
        return out
    if df2_d is not None and df2_d <= 0:
        out.update(status="impossible", consistent=False, reason="df2 <= 0")
        return out
    if p_parsed is not None and (p_parsed[1].value < 0 or p_parsed[1].value > 1):
        out.update(status="impossible", consistent=False, reason="p-value outside [0, 1]")
        return out

    e_ms_d = [_half_ulp_of(m_i) for m_i in ms_d]
    e_sds_d = [_half_ulp_of(sd_i) for sd_i in sds_d]
    e_f = float(_half_ulp_of(f_d))

    base = _eval_oneway_f(ns, ms_d, sds_d, e_ms_d, e_sds_d, float(f_d), e_f, p_parsed)
    out.update({key: val for key, val in base.items() if key != "degenerate"})

    if base["degenerate"] and f_d == 0:
        out.update(status="not_applicable", consistent=None)
        return out

    df1_ok = df1_d is None or abs(float(df1_d) - float(k - 1)) <= 0.5
    stud_df_ok = df1_ok and (df2_d is None or abs(float(df2_d) - float(n_tot - k)) <= 0.5)
    w_df2 = base.get("df2_welch")
    welch_df_ok = df1_ok and (
        df2_d is None
        or (w_df2 is not None and abs(float(df2_d) - float(w_df2)) <= max(1.0, 0.08 * float(w_df2)))
    )
    out["df_consistent"] = stud_df_ok or welch_df_ok

    stud_ok = bool(base["student_consistent"]) and stud_df_ok
    welch_ok = bool(base["welch_consistent"]) and welch_df_ok
    if stud_ok or welch_ok:
        matched = "both" if (stud_ok and welch_ok) else ("student" if stud_ok else "welch")
        out.update(status="consistent", consistent=True, matched_method=matched)
        return out

    if probe_sd_se and not (base["student_f_consistent"] or base["welch_f_consistent"]) and any(
        sd_i > 0 for sd_i in sds_d
    ):
        with localcontext() as ctx:
            ctx.prec = 30
            sq_ns = [Decimal(n_i).sqrt() for n_i in ns]
            sds_se_as_sd = [sd_i * sq for sd_i, sq in zip(sds_d, sq_ns, strict=True)]
            e_se_as_sd = [e_i * sq for e_i, sq in zip(e_sds_d, sq_ns, strict=True)]
            probe_a = _eval_oneway_f(
                ns, ms_d, sds_se_as_sd, e_ms_d, e_se_as_sd, float(f_d), e_f, p_parsed
            )
            if probe_a["student_f_consistent"] or probe_a["welch_f_consistent"]:
                pm = (
                    "both"
                    if (probe_a["student_f_consistent"] and probe_a["welch_f_consistent"])
                    else ("student" if probe_a["student_f_consistent"] else "welch")
                )
                out.update(
                    status="sd_vs_se_confusion",
                    consistent=False,
                    sd_vs_se_probe={
                        "detected": True,
                        "direction": "se_reported_as_sd",
                        "matched_method": pm,
                        "f_student_recalc": probe_a["f_student"],
                        "f_welch_recalc": probe_a["f_welch"],
                    },
                )
                return out

            sds_sd_as_se = [sd_i / sq for sd_i, sq in zip(sds_d, sq_ns, strict=True)]
            e_sd_as_se = [e_i / sq for e_i, sq in zip(e_sds_d, sq_ns, strict=True)]
            probe_b = _eval_oneway_f(
                ns, ms_d, sds_sd_as_se, e_ms_d, e_sd_as_se, float(f_d), e_f, p_parsed
            )
            if probe_b["student_f_consistent"] or probe_b["welch_f_consistent"]:
                pm = (
                    "both"
                    if (probe_b["student_f_consistent"] and probe_b["welch_f_consistent"])
                    else ("student" if probe_b["student_f_consistent"] else "welch")
                )
                out.update(
                    status="sd_vs_se_confusion",
                    consistent=False,
                    sd_vs_se_probe={
                        "detected": True,
                        "direction": "sd_used_as_se_in_f",
                        "matched_method": pm,
                        "f_student_recalc": probe_b["f_student"],
                        "f_welch_recalc": probe_b["f_welch"],
                    },
                )
                return out

    out.update(status="inconsistent", consistent=False)
    return out


def scan_group_f_text(
    nt: str,
    stat_results: Sequence[Any],
    *,
    lang: str,
    doc: str | None = None,
    tables: Sequence[Any] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Scan paragraphs and Markdown tables for 3+ group one-way ANOVA ``F`` mismatches."""
    findings: list[dict[str, Any]] = []
    checked = 0
    lines = _LineIndex(nt)

    for p_start, p_end in _paragraph_spans(nt):
        para = nt[p_start:p_end]
        if _V24_PATTERNS["group_f_exclude"].search(para):
            continue
        f_res_list = [
            r
            for r in stat_results
            if p_start <= r.start < p_end
            and r.test == "F"
            and r.stat_op == "="
            and r.df1 is not None
            and r.df2 is not None
            and r.df1.decimals == 0
            and int(r.df1.value) >= 2
        ]
        if not f_res_list:
            continue
        groups = _extract_group_tuples_for_t(para, lang=lang)
        if len(groups) < 3:
            continue

        for res in f_res_list:
            k_exp = int(res.df1.value) + 1
            if len(groups) < k_exp:
                continue
            rel_pos = res.start - p_start
            before = [g for g in groups if g[0] < rel_pos]
            chosen = before[-k_exp:] if len(before) >= k_exp else groups[:k_exp]
            if len(chosen) != k_exp:
                continue
            n_tot = sum(g[1] for g in chosen)
            min_n = min(g[1] for g in chosen)
            df2_val = float(res.df2.value)
            if not (float(min_n - 1) - 0.5 <= df2_val <= float(n_tot - k_exp) + 0.5):
                continue

            checked += 1
            chk = group_f_recalc_check(
                [(g[1], g[2].value, g[3].value) for g in chosen],
                res.stat.value,
                p_reported=res.p.value,
                p_op=res.p_op,
                df1_reported=res.df1.value,
                df2_reported=res.df2.value,
            )
            line = lines.line_of(res.start)
            excerpt = _excerpt(res.raw, 0, len(res.raw))
            f_stud_s = _fmt_opt_float(chk.get("f_student"))
            f_welch_s = _fmt_opt_float(chk.get("f_welch"))
            if chk["status"] == "sd_vs_se_confusion":
                direction = chk["sd_vs_se_probe"].get("direction", "se_reported_as_sd")
                findings.append(
                    _make_finding(
                        "FORENSICS_SD_VS_SE_CONFUSION",
                        SEVERITY_WARNING,
                        "group_f",
                        f"One-way ANOVA F mismatch resolved by SD-vs-SE substitution "
                        f"({direction}): reported F = {chk['f_reported']}, naive Student F = "
                        f"{f_stud_s}, Welch F = {f_welch_s}: {excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details=chk,
                    )
                )
            elif chk["status"] in {"inconsistent", "impossible"}:
                sev: Severity = (
                    SEVERITY_ERROR if chk["status"] == "impossible" else SEVERITY_WARNING
                )
                findings.append(
                    _make_finding(
                        "FORENSICS_GROUP_F_MISMATCH",
                        sev,
                        "group_f",
                        f"Reported F = {chk['f_reported']} disagrees with {k_exp}-group summaries "
                        f"(Student F = {f_stud_s}, Welch F = {f_welch_s}): {excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details=chk,
                    )
                )

    if tables:
        for tbl in tables:
            own_ctx = _table_own_context_local(tbl)
            if not own_ctx or _V24_PATTERNS["group_f_exclude"].search(own_ctx):
                continue
            m_f = _V24_PATTERNS["table_f_stat"].search(own_ctx)
            if m_f is None:
                continue
            df1_p = _parse_dec(m_f.group("df1"), lang=lang, integer_context=True)
            df2_p = _parse_dec(m_f.group("df2"), lang=lang, integer_context=True)
            f_p = _parse_dec(m_f.group("f"), lang=lang)
            if df1_p is None or df2_p is None or f_p is None or df1_p.decimals != 0:
                continue
            k_exp = int(df1_p.value) + 1
            if k_exp < 3:
                continue
            headers = [_clean_cell(h) for h in tbl.headers]
            n_col: int | None = None
            m_col: int | None = None
            sd_col: int | None = None
            comb_col: int | None = None
            for j, h in enumerate(headers):
                if j == 0:
                    continue
                if (
                    n_col is None
                    and _TBL_N_HDR_RE.search(h)
                    and not _METRIC_COL_RE.search(h.casefold())
                ):
                    n_col = j
                    continue
                if (
                    m_col is None
                    and j + 1 < len(headers)
                    and _is_mean_header(h)
                    and _is_sd_header(headers[j + 1], lang=lang, paired_mean_header=h)
                ):
                    m_col, sd_col = j, j + 1
            if n_col is None:
                continue
            if m_col is None:
                for j, h in enumerate(headers):
                    if j in {0, n_col}:
                        continue
                    if not _METRIC_COL_RE.search(h.casefold()) and not _COUNT_OR_PCT_HDR_RE.search(
                        h.casefold()
                    ):
                        comb_col = j
                        break
            if m_col is None and comb_col is None:
                continue
            grp_rows: list[tuple[int, Decimal, Decimal]] = []
            for row in tbl.rows:
                lbl = _clean_cell(row[0]).casefold() if row else ""
                if not lbl or _TOTAL_LABEL_RE.match(lbl) or _SUBTOTAL_RE.search(lbl):
                    continue
                n_v = (
                    _parse_pos_int_tok(_clean_cell(row[n_col]), lang)
                    if n_col < len(row)
                    else None
                )
                if n_v is None or n_v < 2:
                    continue
                if m_col is not None and sd_col is not None and sd_col < len(row):
                    mv = _parse_dec(_clean_cell(row[m_col]), lang=lang)
                    sv = _parse_dec(_clean_cell(row[sd_col]), lang=lang)
                elif comb_col is not None and comb_col < len(row):
                    pair = _extract_cell_msd(row[comb_col], headers[comb_col], lang=lang)
                    mv, sv = pair if pair is not None else (None, None)
                else:
                    mv, sv = None, None
                if mv is not None and sv is not None and sv.value >= 0:
                    grp_rows.append((n_v, mv.value, sv.value))
            if len(grp_rows) != k_exp:
                continue
            n_tot = sum(g[0] for g in grp_rows)
            min_n = min(g[0] for g in grp_rows)
            if not (float(min_n - 1) - 0.5 <= float(df2_p.value) <= float(n_tot - k_exp) + 0.5):
                continue
            p_p = _parse_dec(m_f.group("p"), lang=lang) if m_f.group("p") else None
            p_op = _norm_p_op(m_f.group("pop")) if m_f.group("pop") else "="
            checked += 1
            chk = group_f_recalc_check(
                grp_rows,
                f_p.value,
                p_reported=p_p.value if p_p is not None else None,
                p_op=p_op,
                df1_reported=df1_p.value,
                df2_reported=df2_p.value,
            )
            line = int(tbl.start_line)
            excerpt = _excerpt(m_f.group(0), 0, len(m_f.group(0)))
            if chk["status"] == "sd_vs_se_confusion":
                findings.append(
                    _make_finding(
                        "FORENSICS_SD_VS_SE_CONFUSION",
                        SEVERITY_WARNING,
                        "group_f",
                        f"Table one-way ANOVA F mismatch resolved by SD-vs-SE substitution: "
                        f"reported F = {chk['f_reported']}, naive Student F = "
                        f"{_fmt_opt_float(chk.get('f_student'))} (table line {line}).",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details=chk,
                    )
                )
            elif chk["status"] in {"inconsistent", "impossible"}:
                sev = SEVERITY_ERROR if chk["status"] == "impossible" else SEVERITY_WARNING
                f_st_s = _fmt_opt_float(chk.get("f_student"))
                f_wl_s = _fmt_opt_float(chk.get("f_welch"))
                findings.append(
                    _make_finding(
                        "FORENSICS_GROUP_F_MISMATCH",
                        sev,
                        "group_f",
                        f"Table one-way ANOVA F = {chk['f_reported']} disagrees with "
                        f"{k_exp}-group summaries (Student F = {f_st_s}, "
                        f"Welch F = {f_wl_s}; table line {line}).",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details=chk,
                    )
                )

    return findings, checked


def _ratio_interval(
    num: float, e_num: float, den: float, e_den: float
) -> tuple[float, float]:
    n_lo, n_hi = num - e_num, num + e_num
    d_lo = max(1e-12, den - e_den)
    d_hi = den + e_den
    if n_lo <= 0.0 <= n_hi:
        return n_lo / d_lo, n_hi / d_lo
    if n_lo > 0.0:
        return n_lo / d_hi, n_hi / d_lo
    return n_lo / d_lo, n_hi / d_hi


def regression_table_check(
    rows: Sequence[Mapping[str, Any]],
    *,
    scale: Literal["auto", "linear", "ratio"] = "auto",
    ci_level: float = 0.95,
    df: int | float | None = None,
    alpha: float = 0.05,
    allow_asymmetric_ci: bool = False,
) -> dict[str, Any]:
    """Audit regression table rows for cross-column numeric and CI symmetry consistency.

    Linear rows check ``beta / SE`` vs ``t``/``z``, two-sided ``p`` consistency, estimate
    containment inside CI, linear CI midpoint symmetry, and CI half-width vs ``SE``.
    Ratio rows (OR/HR/RR/IRR) check positivity, containment inside CI, log-symmetry
    (``est == sqrt(L * U)`` within half-ULP bounds), and Wald CI vs ``p`` consistency.
    """
    if scale not in ("auto", "linear", "ratio"):
        raise ValueError(f"scale must be 'auto', 'linear', or 'ratio'; got {scale!r}.")
    if (
        isinstance(ci_level, bool)
        or not isinstance(ci_level, (int, float))
        or not (0.0 < ci_level < 1.0)
    ):
        raise ValueError("ci_level must be a finite float in (0, 1).")
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not (0.0 < alpha < 1.0):
        raise ValueError("alpha must be a finite float in (0, 1).")
    if df is not None:
        if (
            isinstance(df, bool)
            or not isinstance(df, (int, float))
            or not math.isfinite(df)
            or df <= 0
        ):
            raise ValueError("df must be a positive finite number.")
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence) or not rows:
        raise ValueError("rows must be a non-empty sequence of regression row mappings.")

    st = _scipy_stats()
    z_crit = float(st.norm.isf((1.0 - float(ci_level)) / 2.0))
    ratio_keys = (
        "or",
        "odds_ratio",
        "aor",
        "hr",
        "hazard_ratio",
        "ahr",
        "rr",
        "risk_ratio",
        "arr",
        "irr",
        "ratio",
    )
    linear_keys = ("beta", "b", "estimate", "coef", "coefficient")

    row_results: list[dict[str, Any]] = []
    any_impossible = False
    inconsistent_rows = 0

    for idx, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise ValueError(f"rows[{idx}] must be a mapping.")
        label = str(
            row.get("label") or row.get("predictor") or row.get("variable") or f"row_{idx + 1}"
        )
        row_scale: Literal["linear", "ratio"]
        ratio_raw: Any = None
        for rk in ratio_keys:
            if row.get(rk) is not None:
                ratio_raw = row[rk]
                break
        linear_raw: Any = None
        for lk in linear_keys:
            if row.get(lk) is not None:
                linear_raw = row[lk]
                break
        if scale == "ratio" or (scale == "auto" and ratio_raw is not None and linear_raw is None):
            row_scale = "ratio"
            est_raw = ratio_raw if ratio_raw is not None else linear_raw
        else:
            row_scale = "linear"
            est_raw = linear_raw if linear_raw is not None else ratio_raw

        est_d = _to_decimal(est_raw) if est_raw is not None else None
        se_d = _to_decimal(row["se"]) if row.get("se") is not None else None

        stat_d: Decimal | None = None
        stat_type = str(row.get("stat_type") or "").lower()
        if row.get("z") is not None:
            stat_d = _to_decimal(row["z"])
            stat_type = "z"
        elif row.get("t") is not None:
            stat_d = _to_decimal(row["t"])
            stat_type = "t"
        elif row.get("stat") is not None:
            stat_d = _to_decimal(row["stat"])
            if stat_type not in ("t", "z"):
                stat_type = "z" if row_scale == "ratio" else "t"
        elif stat_type not in ("t", "z"):
            stat_type = "z" if row_scale == "ratio" else "t"

        p_raw = row.get("p") if row.get("p") is not None else row.get("p_value")
        p_parsed = _parse_p_expr(p_raw) if p_raw is not None else None
        if p_raw is not None and p_parsed is None:
            raise ValueError(f"{label}: cannot parse p-value {p_raw!r}.")
        if p_parsed is not None and row.get("p_op") and p_parsed[0] == "=":
            p_parsed = (_norm_p_op(str(row["p_op"])), p_parsed[1])

        ci_lo_d: Decimal | None = None
        ci_hi_d: Decimal | None = None
        if row.get("ci_low") is not None or row.get("ci_lower") is not None:
            lo_r = row["ci_low"] if row.get("ci_low") is not None else row["ci_lower"]
            hi_r = row["ci_high"] if row.get("ci_high") is not None else row.get("ci_upper")
            if hi_r is not None:
                ci_lo_d = _to_decimal(lo_r)
                ci_hi_d = _to_decimal(hi_r)
        elif row.get("ci") is not None:
            ci_p = _parse_ci_bounds(row["ci"])
            if ci_p is not None:
                ci_lo_d, ci_hi_d = ci_p[0].value, ci_p[1].value

        row_df_raw = row.get("df", df)
        row_df: float | None = None
        if row_df_raw is not None:
            if (
                isinstance(row_df_raw, bool)
                or not isinstance(row_df_raw, (int, float))
                or not math.isfinite(row_df_raw)
                or row_df_raw <= 0
            ):
                raise ValueError(f"{label}: df must be a positive finite number.")
            row_df = float(row_df_raw)
        row_asym = bool(row.get("allow_asymmetric_ci", allow_asymmetric_ci))
        unsigned_stat = bool(row.get("unsigned_stat", False))

        issues: list[str] = []
        impossible = False
        ci_str_pair = (
            [_dec_str(ci_lo_d), _dec_str(ci_hi_d)]
            if ci_lo_d is not None and ci_hi_d is not None
            else None
        )
        details_row: dict[str, Any] = {
            "label": label,
            "scale": row_scale,
            "estimate": _dec_str(est_d),
            "se": _dec_str(se_d),
            "stat": _dec_str(stat_d),
            "stat_type": stat_type if stat_d is not None else None,
            "p_reported": _dec_str(p_parsed[1].value) if p_parsed is not None else None,
            "p_op": p_parsed[0] if p_parsed is not None else None,
            "ci": ci_str_pair,
        }

        if se_d is not None and se_d <= 0:
            impossible = True
            issues.append("se_nonpositive")
        if p_parsed is not None and (p_parsed[1].value < 0 or p_parsed[1].value > 1):
            impossible = True
            issues.append("p_out_of_bounds")
        if ci_lo_d is not None and ci_hi_d is not None and ci_lo_d > ci_hi_d + _DEC_TOL:
            impossible = True
            issues.append("ci_inverted")

        if row_scale == "linear":
            if est_d is not None and ci_lo_d is not None and ci_hi_d is not None:
                e_est = float(_half_ulp_of(est_d))
                e_lo = float(_half_ulp_of(ci_lo_d))
                e_hi = float(_half_ulp_of(ci_hi_d))
                est_f, lo_f, hi_f = float(est_d), float(ci_lo_d), float(ci_hi_d)
                out_lo = est_f < lo_f - (e_est + e_lo) - _FLOAT_TOL
                out_hi = est_f > hi_f + (e_est + e_hi) + _FLOAT_TOL
                if out_lo or out_hi:
                    impossible = True
                    issues.append("estimate_outside_ci")
                elif not row_asym:
                    mid = 0.5 * (lo_f + hi_f)
                    details_row["ci_midpoint"] = _safe_float(mid)
                    if abs(est_f - mid) > e_est + 0.5 * (e_lo + e_hi) + _FLOAT_TOL:
                        issues.append("ci_asymmetric")
                if se_d is not None and se_d > 0 and not row_asym:
                    hw = 0.5 * (hi_f - lo_f)
                    e_hw = 0.5 * (e_lo + e_hi)
                    e_se = float(_half_ulp_of(se_d))
                    se_lo = max(1e-12, float(se_d) - e_se)
                    se_hi = float(se_d) + e_se
                    if stat_type == "z":
                        c_lo = c_hi = z_crit
                    elif row_df is not None:
                        c_lo = c_hi = float(st.t.isf((1.0 - float(ci_level)) / 2.0, row_df))
                    else:
                        c_lo = z_crit
                        c_hi = float(st.t.isf((1.0 - float(ci_level)) / 2.0, 2.0))
                    if (
                        hw + e_hw < c_lo * se_lo - _FLOAT_TOL
                        or hw - e_hw > c_hi * se_hi + _FLOAT_TOL
                    ):
                        issues.append("ci_width_se_mismatch")

            # beta / SE vs t/z
            ratio_rng: tuple[float, float] | None = None
            if est_d is not None and se_d is not None and se_d > 0:
                ratio_rng = _ratio_interval(
                    float(est_d), float(_half_ulp_of(est_d)), float(se_d), float(_half_ulp_of(se_d))
                )
                details_row["stat_expected_range"] = [
                    _safe_float(ratio_rng[0]),
                    _safe_float(ratio_rng[1]),
                ]
                if stat_d is not None:
                    e_st = float(_half_ulp_of(stat_d))
                    st_f = float(stat_d)
                    if unsigned_stat:
                        a_lo = (
                            0.0
                            if ratio_rng[0] <= 0.0 <= ratio_rng[1]
                            else min(abs(ratio_rng[0]), abs(ratio_rng[1]))
                        )
                        a_hi = max(abs(ratio_rng[0]), abs(ratio_rng[1]))
                        ok_rat = (a_lo <= abs(st_f) + e_st + _FLOAT_TOL) and (
                            abs(st_f) - e_st <= a_hi + _FLOAT_TOL
                        )
                    else:
                        ok_rat = (ratio_rng[0] <= st_f + e_st + _FLOAT_TOL) and (
                            st_f - e_st <= ratio_rng[1] + _FLOAT_TOL
                        )
                    if not ok_rat:
                        issues.append("beta_se_stat_mismatch")

            # p consistency from stat (or beta/SE if stat missing)
            if p_parsed is not None and not impossible:
                s_abs_lo: float | None = None
                s_abs_hi: float | None = None
                if stat_d is not None:
                    e_st = float(_half_ulp_of(stat_d))
                    s_abs_lo = max(0.0, abs(float(stat_d)) - e_st)
                    s_abs_hi = abs(float(stat_d)) + e_st
                elif ratio_rng is not None:
                    s_abs_lo = (
                        0.0
                        if ratio_rng[0] <= 0.0 <= ratio_rng[1]
                        else min(abs(ratio_rng[0]), abs(ratio_rng[1]))
                    )
                    s_abs_hi = max(abs(ratio_rng[0]), abs(ratio_rng[1]))
                if s_abs_lo is not None and s_abs_hi is not None:
                    if stat_type == "z":
                        p_lo = min(1.0, max(0.0, math.erfc(s_abs_hi * math.sqrt(0.5))))
                        p_hi = min(1.0, max(0.0, math.erfc(s_abs_lo * math.sqrt(0.5))))
                    elif row_df is not None:
                        p_lo = min(1.0, max(0.0, 2.0 * float(st.t.sf(s_abs_hi, row_df))))
                        p_hi = min(1.0, max(0.0, 2.0 * float(st.t.sf(s_abs_lo, row_df))))
                    else:
                        p_lo = min(1.0, max(0.0, math.erfc(s_abs_hi * math.sqrt(0.5))))
                        p_hi = min(1.0, max(0.0, 2.0 * float(st.t.sf(s_abs_lo, 2.0))))
                    details_row["p_expected_range"] = [_safe_float(p_lo), _safe_float(p_hi)]
                    if not _p_matches_interval(p_parsed[1], p_parsed[0], p_lo, p_hi):
                        issues.append("p_value_mismatch")
        else:
            # Ratio scale: OR / HR / RR / IRR
            if est_d is not None and est_d <= 0:
                impossible = True
                issues.append("ratio_nonpositive")
            if ci_lo_d is not None and ci_lo_d < 0:
                impossible = True
                issues.append("ratio_ci_negative")
            if ci_hi_d is not None and ci_hi_d <= 0:
                impossible = True
                issues.append("ratio_ci_nonpositive")

            if est_d is not None and ci_lo_d is not None and ci_hi_d is not None and not impossible:
                est_f, lo_f, hi_f = float(est_d), float(ci_lo_d), float(ci_hi_d)
                e_est = float(_half_ulp_of(est_d))
                e_lo = float(_half_ulp_of(ci_lo_d))
                e_hi = float(_half_ulp_of(ci_hi_d))
                out_lo_r = est_f < lo_f - (e_est + e_lo) - _FLOAT_TOL
                out_hi_r = est_f > hi_f + (e_est + e_hi) + _FLOAT_TOL
                if out_lo_r or out_hi_r:
                    impossible = True
                    issues.append("estimate_outside_ci")
                elif not row_asym and lo_f > 0.0:
                    l_lo = max(1e-12, lo_f - e_lo)
                    l_hi = lo_f + e_lo
                    u_lo = max(1e-12, hi_f - e_hi)
                    u_hi = hi_f + e_hi
                    gm_lo = math.sqrt(l_lo * u_lo)
                    gm_hi = math.sqrt(l_hi * u_hi)
                    details_row["ci_geom_mean_range"] = [_safe_float(gm_lo), _safe_float(gm_hi)]
                    details_row["log_asymmetry"] = _safe_float(
                        abs(math.log(est_f) - 0.5 * (math.log(lo_f) + math.log(hi_f)))
                    )
                    if est_f + e_est < gm_lo - _FLOAT_TOL or est_f - e_est > gm_hi + _FLOAT_TOL:
                        issues.append("ci_log_asymmetry")

                    # Optional Wald CI vs p consistency (when stat not explicitly given)
                    if p_parsed is not None and stat_d is None and u_lo > l_hi * (1.0 + 1e-6):
                        se_ln_lo = (math.log(u_lo) - math.log(l_hi)) / (2.0 * z_crit)
                        se_ln_hi = (math.log(u_hi) - math.log(l_lo)) / (2.0 * z_crit)
                        est_lo = max(1e-12, est_f - e_est)
                        est_hi = est_f + e_est
                        if est_lo <= 1.0 <= est_hi:
                            abs_ln_lo = 0.0
                        else:
                            abs_ln_lo = min(abs(math.log(est_lo)), abs(math.log(est_hi)))
                        abs_ln_hi = max(abs(math.log(est_lo)), abs(math.log(est_hi)))
                        z_lo = abs_ln_lo / se_ln_hi
                        z_hi = abs_ln_hi / max(1e-12, se_ln_lo)
                        p_lo = min(1.0, max(0.0, math.erfc(z_hi * math.sqrt(0.5))))
                        p_hi = min(1.0, max(0.0, math.erfc(z_lo * math.sqrt(0.5))))
                        details_row["p_expected_range"] = [_safe_float(p_lo), _safe_float(p_hi)]
                        if not _p_matches_interval(p_parsed[1], p_parsed[0], p_lo, p_hi):
                            issues.append("ci_p_mismatch")

            if stat_d is not None and p_parsed is not None and not impossible:
                e_st = float(_half_ulp_of(stat_d))
                s_lo = max(0.0, abs(float(stat_d)) - e_st)
                s_hi = abs(float(stat_d)) + e_st
                p_lo = min(1.0, max(0.0, math.erfc(s_hi * math.sqrt(0.5))))
                p_hi = min(1.0, max(0.0, math.erfc(s_lo * math.sqrt(0.5))))
                details_row["p_expected_range"] = [_safe_float(p_lo), _safe_float(p_hi)]
                if not _p_matches_interval(p_parsed[1], p_parsed[0], p_lo, p_hi):
                    issues.append("p_value_mismatch")

        row_status = "impossible" if impossible else ("inconsistent" if issues else "consistent")
        if impossible:
            any_impossible = True
        if issues:
            inconsistent_rows += 1
        details_row["status"] = row_status
        details_row["consistent"] = not issues
        details_row["issues"] = issues
        row_results.append(details_row)

    overall_status = (
        "impossible"
        if any_impossible
        else ("inconsistent" if inconsistent_rows > 0 else "consistent")
    )
    return {
        "test": "regression_table",
        "status": overall_status,
        "consistent": inconsistent_rows == 0,
        "rows_checked": len(row_results),
        "inconsistent_rows": inconsistent_rows,
        "ci_level": float(ci_level),
        "row_results": row_results,
    }


def scan_regression_tables(
    tables: Sequence[Any],
    *,
    lang: str,
    alpha: float = 0.05,
    doc: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Conservative zero-FP Markdown regression-table cross-consistency scanner."""
    findings: list[dict[str, Any]] = []
    checked = 0

    for tbl in tables:
        headers = [_clean_cell(h) for h in tbl.headers]
        if len(headers) < 3:
            continue
        if any(_METRIC_COL_RE.search(h.casefold()) for h in headers[1:]):
            continue

        unstd_col: int | None = None
        beta_col: int | None = None
        ratio_col: int | None = None
        se_col: int | None = None
        t_col: int | None = None
        z_col: int | None = None
        p_col: int | None = None
        ci_col: int | None = None
        ci_lo_col: int | None = None
        ci_hi_col: int | None = None

        for j, h in enumerate(headers):
            if j == 0:
                continue
            hs = h.strip()
            if ratio_col is None and _V24_PATTERNS["reg_ratio_hdr"].match(hs):
                ratio_col = j
            elif unstd_col is None and _V24_PATTERNS["reg_unstd_hdr"].match(hs):
                unstd_col = j
            elif beta_col is None and _V24_PATTERNS["reg_beta_hdr"].match(hs):
                beta_col = j
            elif se_col is None and _V24_PATTERNS["reg_se_hdr"].match(hs):
                se_col = j
            elif t_col is None and _V24_PATTERNS["reg_t_hdr"].match(hs):
                t_col = j
            elif z_col is None and _V24_PATTERNS["reg_z_hdr"].match(hs):
                z_col = j
            elif p_col is None and _V24_PATTERNS["reg_p_hdr"].match(hs):
                p_col = j
            elif ci_lo_col is None and _V24_PATTERNS["reg_ci_lo_hdr"].match(hs):
                ci_lo_col = j
            elif ci_hi_col is None and _V24_PATTERNS["reg_ci_hi_hdr"].match(hs):
                ci_hi_col = j
            elif ci_col is None and _V24_PATTERNS["reg_ci_hdr"].search(hs):
                ci_col = j

        has_ci = (ci_col is not None) or (ci_lo_col is not None and ci_hi_col is not None)
        coef_col = unstd_col if unstd_col is not None else beta_col
        stat_col = z_col if z_col is not None else t_col
        stat_kind = "z" if z_col is not None else "t"
        unsigned_stat = bool(
            stat_col is not None and headers[stat_col].strip().startswith("|")
        )

        # Require unambiguous regression structure (coef/ratio + cross-checkable partner)
        is_ratio_tbl = ratio_col is not None and (
            has_ci or p_col is not None or stat_col is not None or "(" in headers[ratio_col]
        )
        is_linear_tbl = coef_col is not None and (
            (se_col is not None and stat_col is not None)
            or (se_col is not None and p_col is not None)
            or (stat_col is not None and p_col is not None)
            or has_ci
        )
        if not (is_ratio_tbl or is_linear_tbl):
            continue

        own_ctx = _table_own_context_local(tbl) + "\n" + " ".join(headers)
        allow_asym = bool(_V24_PATTERNS["reg_asym_ctx"].search(own_ctx))
        m_df = _V24_PATTERNS["reg_df_ctx"].search(own_ctx)
        tbl_df = float(m_df.group("df")) if m_df is not None else None
        use_scale: Literal["linear", "ratio"] = "ratio" if is_ratio_tbl else "linear"
        est_col = ratio_col if use_scale == "ratio" else coef_col
        if est_col is None:
            continue

        parsed_rows: list[dict[str, Any]] = []
        row_lines: list[int] = []
        for ridx, row in enumerate(tbl.rows):
            lbl = _clean_cell(row[0]) if row else ""
            if not lbl or _V24_PATTERNS["reg_skip_row"].match(lbl):
                continue
            if est_col >= len(row):
                continue
            est_cell = _clean_cell(row[est_col]).strip()
            if not est_cell or _V24_PATTERNS["reg_ref_cell"].match(est_cell):
                continue

            entry: dict[str, Any] = {
                "label": lbl,
                "allow_asymmetric_ci": allow_asym,
                "unsigned_stat": unsigned_stat,
            }
            m_comb = _V24_PATTERNS["est_with_ci"].match(est_cell)
            if m_comb:
                ev = _parse_dec(m_comb.group("est"), lang=lang)
                ci_pair = _parse_ci_bounds(m_comb.group("ci"), lang=lang)
                if ev is None:
                    continue
                entry["ratio" if use_scale == "ratio" else "beta"] = ev.value
                if ci_pair is not None:
                    entry["ci_low"] = ci_pair[0].value
                    entry["ci_high"] = ci_pair[1].value
            else:
                cleaned_est = _V24_PATTERNS["strip_stars"].sub("", est_cell).strip()
                ev = _parse_dec(cleaned_est, lang=lang)
                if ev is None:
                    continue
                entry["ratio" if use_scale == "ratio" else "beta"] = ev.value

            if se_col is not None and se_col < len(row):
                se_v = _parse_dec(_clean_cell(row[se_col]), lang=lang)
                if se_v is not None:
                    entry["se"] = se_v.value
            if stat_col is not None and stat_col < len(row):
                st_cell = _V24_PATTERNS["strip_stars"].sub("", _clean_cell(row[stat_col])).strip()
                st_v = _parse_dec(st_cell, lang=lang)
                if st_v is not None:
                    entry[stat_kind] = st_v.value
            if p_col is not None and p_col < len(row):
                p_expr = _parse_p_expr(row[p_col], lang=lang)
                if p_expr is not None:
                    entry["p_op"] = p_expr[0]
                    entry["p"] = p_expr[1].value
            if "ci_low" not in entry:
                if ci_col is not None and ci_col < len(row):
                    ci_pair = _parse_ci_bounds(row[ci_col], lang=lang)
                    if ci_pair is not None:
                        entry["ci_low"] = ci_pair[0].value
                        entry["ci_high"] = ci_pair[1].value
                elif ci_lo_col is not None and ci_hi_col is not None and ci_hi_col < len(row):
                    lo_v = _parse_dec(_clean_cell(row[ci_lo_col]), lang=lang)
                    hi_v = _parse_dec(_clean_cell(row[ci_hi_col]), lang=lang)
                    if lo_v is not None and hi_v is not None:
                        entry["ci_low"] = lo_v.value
                        entry["ci_high"] = hi_v.value

            # Require at least one cross-checkable partner on this row
            has_partner = (
                ("se" in entry and (stat_kind in entry or "p" in entry or "ci_low" in entry))
                or (stat_kind in entry and "p" in entry)
                or ("ci_low" in entry and "ci_high" in entry)
            )
            if has_partner:
                parsed_rows.append(entry)
                row_lines.append(int(tbl.start_line) + 2 + ridx)

        if not parsed_rows:
            continue

        checked += 1
        res = regression_table_check(
            parsed_rows,
            scale=use_scale,
            df=tbl_df,
            alpha=alpha,
            allow_asymmetric_ci=allow_asym,
        )
        for rr, rline in zip(res["row_results"], row_lines, strict=True):
            if rr["consistent"]:
                continue
            sev: Severity = SEVERITY_ERROR if rr["status"] == "impossible" else SEVERITY_WARNING
            issues_str = ", ".join(rr["issues"])
            findings.append(
                _make_finding(
                    "FORENSICS_REGRESSION_TABLE_MISMATCH",
                    sev,
                    "regression_table",
                    f"Regression table row '{rr['label']}' ({rr['scale']}) failed consistency "
                    f"checks [{issues_str}] (line {rline}).",
                    doc=doc,
                    line=rline,
                    excerpt=f"{rr['label']}: {issues_str}",
                    details=rr,
                )
            )

    return findings, checked


def contingency_2x2_check(
    a: int,
    b: int,
    c: int,
    d: int,
    *,
    chi2_reported: Any | None = None,
    p_reported: Any | None = None,
    p_op: str = "=",
    fisher_p_reported: Any | None = None,
    fisher_p_op: str = "=",
    or_reported: Any | None = None,
    rr_reported: Any | None = None,
    allow_orientation_swap: bool = False,
) -> dict[str, Any]:
    """Deterministically verify 2x2 contingency table chi2, Fisher exact p, OR, and RR."""
    a_i = _validate_pos_int(a, "a", minimum=0)
    b_i = _validate_pos_int(b, "b", minimum=0)
    c_i = _validate_pos_int(c, "c", minimum=0)
    d_i = _validate_pos_int(d, "d", minimum=0)
    n_tot = a_i + b_i + c_i + d_i
    if n_tot <= 0:
        raise ValueError("2x2 contingency table total count (a+b+c+d) must be > 0.")

    r1 = a_i + b_i
    r2 = c_i + d_i
    c1 = a_i + c_i
    c2 = b_i + d_i
    denom = r1 * r2 * c1 * c2

    if denom > 0:
        det = a_i * d_i - b_i * c_i
        chi2_pearson = float(n_tot * det * det) / float(denom)
        p_pearson = min(1.0, max(0.0, math.erfc(math.sqrt(max(0.0, chi2_pearson) * 0.5))))
        yates_num = max(0.0, abs(float(det)) - 0.5 * float(n_tot))
        chi2_yates = float(n_tot) * (yates_num * yates_num) / float(denom)
        p_yates = min(1.0, max(0.0, math.erfc(math.sqrt(max(0.0, chi2_yates) * 0.5))))
        chi2_n1 = (float(n_tot - 1) / float(n_tot)) * chi2_pearson
        p_n1 = min(1.0, max(0.0, math.erfc(math.sqrt(max(0.0, chi2_n1) * 0.5))))
    else:
        chi2_pearson = chi2_yates = chi2_n1 = 0.0
        p_pearson = p_yates = p_n1 = 1.0

    st = _scipy_stats()
    raw_fisher = float(st.fisher_exact([[a_i, b_i], [c_i, d_i]], alternative="two-sided").pvalue)
    fisher_p = min(1.0, max(0.0, raw_fisher))

    has_zero = 0 in (a_i, b_i, c_i, d_i)
    or_exact: float | None = (
        float(a_i * d_i) / float(b_i * c_i) if (b_i > 0 and c_i > 0) else None
    )
    or_cc: float = ((a_i + 0.5) * (d_i + 0.5)) / ((b_i + 0.5) * (c_i + 0.5))
    rr_exact: float | None = (
        (float(a_i) / float(r1)) / (float(c_i) / float(r2))
        if (r1 > 0 and r2 > 0 and c_i > 0)
        else None
    )
    rr_cc: float = ((a_i + 0.5) / (r1 + 1.0)) / ((c_i + 0.5) / (r2 + 1.0))

    mismatches: list[str] = []
    impossible = False
    chi2_matched_method: str | None = None
    any_reported = False

    if chi2_reported is not None:
        any_reported = True
        chi2_d = _to_decimal(chi2_reported)
        if chi2_d < 0:
            impossible = True
            mismatches.append("chi2_negative")
        else:
            cv = float(chi2_d)
            ec = float(_half_ulp_of(chi2_d))
            for m_name, m_val in (
                ("pearson", chi2_pearson),
                ("yates", chi2_yates),
                ("n_minus_1", chi2_n1),
            ):
                if abs(m_val - cv) <= ec + _FLOAT_TOL:
                    chi2_matched_method = m_name
                    break
            if chi2_matched_method is None:
                mismatches.append("chi2")

    if fisher_p_reported is not None:
        any_reported = True
        fp_parsed = _parse_p_expr(fisher_p_reported)
        if fp_parsed is None:
            raise ValueError(f"Cannot parse fisher_p_reported {fisher_p_reported!r}.")
        if fisher_p_op != "=" and fp_parsed[0] == "=":
            fp_parsed = (_norm_p_op(fisher_p_op), fp_parsed[1])
        if fp_parsed[1].value < 0 or fp_parsed[1].value > 1:
            impossible = True
            mismatches.append("fisher_p_out_of_bounds")
        elif not _p_matches_interval(fp_parsed[1], fp_parsed[0], fisher_p, fisher_p):
            mismatches.append("fisher_p")

    if p_reported is not None:
        any_reported = True
        p_parsed = _parse_p_expr(p_reported)
        if p_parsed is None:
            raise ValueError(f"Cannot parse p_reported {p_reported!r}.")
        if p_op != "=" and p_parsed[0] == "=":
            p_parsed = (_norm_p_op(p_op), p_parsed[1])
        if p_parsed[1].value < 0 or p_parsed[1].value > 1:
            impossible = True
            mismatches.append("p_out_of_bounds")
        else:
            cand_ps = (p_pearson, p_yates, p_n1, fisher_p)
            if not any(_p_matches_interval(p_parsed[1], p_parsed[0], cp, cp) for cp in cand_ps):
                mismatches.append("p")

    if or_reported is not None:
        any_reported = True
        or_d = _to_decimal(or_reported)
        if or_d < 0:
            impossible = True
            mismatches.append("or_negative")
        else:
            ov = float(or_d)
            eo = float(_half_ulp_of(or_d))
            or_cands: list[float] = []
            if or_exact is not None:
                or_cands.append(or_exact)
            if has_zero:
                or_cands.append(or_cc)
            if allow_orientation_swap:
                if a_i > 0 and d_i > 0:
                    or_cands.append(float(b_i * c_i) / float(a_i * d_i))
                if has_zero:
                    or_cands.append(1.0 / or_cc)
            if not any(abs(c_or - ov) <= eo + _FLOAT_TOL for c_or in or_cands):
                mismatches.append("or")

    if rr_reported is not None:
        any_reported = True
        rr_d = _to_decimal(rr_reported)
        if rr_d < 0:
            impossible = True
            mismatches.append("rr_negative")
        else:
            rv = float(rr_d)
            er = float(_half_ulp_of(rr_d))
            rr_cands: list[float] = []
            if rr_exact is not None:
                rr_cands.append(rr_exact)
            if has_zero:
                rr_cands.append(rr_cc)
            if allow_orientation_swap:
                if r1 > 0 and r2 > 0 and a_i > 0:
                    rr_cands.append((float(c_i) / float(r2)) / (float(a_i) / float(r1)))
                if c1 > 0 and c2 > 0 and b_i > 0:
                    rr_cands.append((float(a_i) / float(c1)) / (float(b_i) / float(c2)))
                if c1 > 0 and c2 > 0 and a_i > 0:
                    rr_cands.append((float(b_i) / float(c2)) / (float(a_i) / float(c1)))
                if has_zero:
                    rr_cands.append(1.0 / rr_cc)
                    rr_cands.append(((a_i + 0.5) / (c1 + 1.0)) / ((b_i + 0.5) / (c2 + 1.0)))
                    rr_cands.append(((b_i + 0.5) / (c2 + 1.0)) / ((a_i + 0.5) / (c1 + 1.0)))
            if not any(abs(c_rr - rv) <= er + _FLOAT_TOL for c_rr in rr_cands):
                mismatches.append("rr")

    if impossible:
        status = "impossible"
        consistent = False
    elif not any_reported:
        status = "computed"
        consistent = True
    elif mismatches:
        status = "inconsistent"
        consistent = False
    else:
        status = "consistent"
        consistent = True

    return {
        "test": "contingency_2x2",
        "cells": {"a": a_i, "b": b_i, "c": c_i, "d": d_i},
        "n_total": n_tot,
        "chi2_pearson": _safe_float(chi2_pearson),
        "p_pearson": _safe_float(p_pearson),
        "chi2_yates": _safe_float(chi2_yates),
        "p_yates": _safe_float(p_yates),
        "chi2_n_minus_1": _safe_float(chi2_n1),
        "fisher_exact_p": _safe_float(fisher_p),
        "odds_ratio": _safe_float(or_exact) if or_exact is not None else None,
        "odds_ratio_cc": _safe_float(or_cc),
        "risk_ratio": _safe_float(rr_exact) if rr_exact is not None else None,
        "risk_ratio_cc": _safe_float(rr_cc),
        "chi2_matched_method": chi2_matched_method,
        "mismatches": mismatches,
        "consistent": consistent,
        "status": status,
    }


def _parse_nonneg_count_cell(cell: str, lang: str) -> int | None:
    c = _clean_cell(cell).strip()
    if not c or "±" in c or "+/-" in c:
        return None
    m_npct = _NPCT_LEADING_INT_RE.match(c)
    if m_npct:
        c = m_npct.group("n")
    elif "%" in c:
        return None
    p = _parse_dec(c.rstrip(".,"), lang=lang, integer_context=True)
    if p is None or p.decimals != 0 or p.value < 0:
        return None
    return int(p.value)


def scan_contingency_2x2_tables(
    tables: Sequence[Any],
    *,
    lang: str,
    doc: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Conservative zero-FP Markdown 2x2 contingency table scanner."""
    findings: list[dict[str, Any]] = []
    checked = 0

    for tbl in tables:
        headers = [_clean_cell(h) for h in tbl.headers]
        own_ctx = _table_own_context_local(tbl)
        if not own_ctx:
            continue
        full_ctx = own_ctx + "\n" + " ".join(headers)
        if _V24_PATTERNS["cont_exclude_ctx"].search(full_ctx):
            continue

        m_chi = _V24_PATTERNS["cont_chi2"].search(own_ctx)
        m_fish = _V24_PATTERNS["cont_fisher"].search(own_ctx)
        m_or = _V24_PATTERNS["cont_or"].search(own_ctx)
        m_rr = _V24_PATTERNS["cont_rr"].search(own_ctx)
        if not (m_chi or m_fish or m_or or m_rr):
            continue

        data_cols = [
            j
            for j, h in enumerate(headers)
            if j > 0
            and not _TOTAL_LABEL_RE.match(h.casefold())
            and not _SUBTOTAL_RE.search(h.casefold())
        ]
        if len(data_cols) != 2:
            continue
        data_rows = [
            r
            for r in tbl.rows
            if r
            and any(_clean_cell(c) for c in r)
            and not _TOTAL_LABEL_RE.match(_clean_cell(r[0]).casefold())
            and not _SUBTOTAL_RE.search(_clean_cell(r[0]).casefold())
        ]
        if len(data_rows) != 2:
            continue

        c0, c1 = data_cols[0], data_cols[1]
        a_v = _parse_nonneg_count_cell(data_rows[0][c0], lang) if c0 < len(data_rows[0]) else None
        b_v = _parse_nonneg_count_cell(data_rows[0][c1], lang) if c1 < len(data_rows[0]) else None
        c_v = _parse_nonneg_count_cell(data_rows[1][c0], lang) if c0 < len(data_rows[1]) else None
        d_v = _parse_nonneg_count_cell(data_rows[1][c1], lang) if c1 < len(data_rows[1]) else None
        if a_v is None or b_v is None or c_v is None or d_v is None or (a_v + b_v + c_v + d_v) <= 0:
            continue

        chi2_p = _parse_dec(m_chi.group("chi2"), lang=lang) if m_chi else None
        p_p = _parse_dec(m_chi.group("p"), lang=lang) if (m_chi and m_chi.group("p")) else None
        p_op = _norm_p_op(m_chi.group("pop")) if (m_chi and m_chi.group("pop")) else "="
        fp_p = _parse_dec(m_fish.group("p"), lang=lang) if m_fish else None
        fp_op = _norm_p_op(m_fish.group("pop")) if m_fish else "="
        or_p = _parse_dec(m_or.group("or"), lang=lang) if m_or else None
        rr_p = _parse_dec(m_rr.group("rr"), lang=lang) if m_rr else None
        if not any(v is not None for v in (chi2_p, p_p, fp_p, or_p, rr_p)):
            continue

        checked += 1
        res = contingency_2x2_check(
            a_v,
            b_v,
            c_v,
            d_v,
            chi2_reported=chi2_p.value if chi2_p is not None else None,
            p_reported=p_p.value if p_p is not None else None,
            p_op=p_op,
            fisher_p_reported=fp_p.value if fp_p is not None else None,
            fisher_p_op=fp_op,
            or_reported=or_p.value if or_p is not None else None,
            rr_reported=rr_p.value if rr_p is not None else None,
            allow_orientation_swap=True,
        )
        if not res["consistent"]:
            line = int(tbl.start_line)
            sev: Severity = SEVERITY_ERROR if res["status"] == "impossible" else SEVERITY_WARNING
            mism = ", ".join(res["mismatches"])
            findings.append(
                _make_finding(
                    "FORENSICS_CONTINGENCY_2X2_MISMATCH",
                    sev,
                    "contingency_2x2",
                    f"2x2 contingency table [[{a_v}, {b_v}], [{c_v}, {d_v}]] disagrees on [{mism}] "
                    f"(Pearson chi2 = {_fmt_opt_float(res['chi2_pearson'])}, "
                    f"Fisher p = {_fmt_opt_float(res['fisher_exact_p'], digits=4)}, "
                    f"OR = {_fmt_opt_float(res['odds_ratio'])}, "
                    f"RR = {_fmt_opt_float(res['risk_ratio'])}; line {line}).",
                    doc=doc,
                    line=line,
                    excerpt=f"2x2 [[{a_v},{b_v}],[{c_v},{d_v}]] mismatch: {mism}",
                    details=res,
                )
            )

    return findings, checked


__all__ = [
    "FORENSICS_CHECKS",
    "FORENSICS_REMEDIATION",
    "SEVERITY_ERROR",
    "SEVERITY_INFO",
    "SEVERITY_WARNING",
    "Severity",
    "VALID_ROUNDING",
    "anchor_variance_check",
    "bhatia_davis_check",
    "contingency_2x2_check",
    "debit_check",
    "group_f_recalc_check",
    "group_t_recalc_check",
    "regression_table_check",
    "scan_anchor_tables",
    "scan_bhatia_davis_text",
    "scan_contingency_2x2_tables",
    "scan_debit_text",
    "scan_duplicate_summary_tuples",
    "scan_group_f_text",
    "scan_group_t_text",
    "scan_regression_tables",
]
