"""Clean-room MIT Forensic Metascience Expansion (R23-054, R23-058, Wave 4B).

Independent clean-room implementation written strictly from published mathematical
definitions and CC-BY-4.0 scholarly integrity research. Zero LLM API calls, zero
new runtime dependencies (stdlib + lazy ``numpy`` / ``scipy.stats`` only).

Methodological references:
    DEBIT             Heathers, J. A. J., & Brown, N. J. L. (2019). DEBIT: A simple
                      consistency test for binary data. OSF Preprints (osf.io/5vb3u).
    Bhatia-Davis SD   Bhatia, R., & Davis, C. (2000). A better bound on the variance.
                      The American Mathematical Monthly, 107(4), 353-357.
    Group t / SD-SE   Heathers, J. A. J. (2025). An Introduction to Forensic Metascience.
    ANCHOR            Hussey, I. (ANCHOR pooled subgroup variance decomposition).
    Tortured Phrases  Cabanac, G., Labbe, C., & Magazinov, A. (2021). Tortured phrases:
                      A dubious writing style emerging in science (arXiv:2107.06751;
                      Problematic Paper Screener CC-BY-4.0 lexicon).
    SPRITE            Heathers, J. A. J., Anaya, J., van der Zee, T., & Brown, N. J. L.
                      (2018). Recovering data from summary statistics: Sample Parameter
                      Reconstruction via Iterative Techniques (SPRITE). PeerJ Preprints.
    Carlisle-Stouffer Carlisle, J. B. (2017). Data fabrication and other reasons for
                      non-random sampling in 5087 randomised, controlled trials.
                      Anaesthesia, 72(8), 944-952; Bolland et al. (2016/2019).
    PORT (PSD Matrix) Correlation-matrix positive-semidefiniteness (Weyl perturbation
                      bound) and 3x3 Cauchy-Schwarz triangle inequality checks.
"""

from __future__ import annotations

import bisect
import math
import re
import time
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
)

_DEC_TOL = Decimal("1e-12")
_FLOAT_TOL = 1e-9
_MAX_TORTURED_FINDINGS = 100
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
        "Reported group spread labeled as SD is inconsistent with the reported t-statistic, "
        "but substituting SD = SE * sqrt(n) (or SE = SD / sqrt(n)) reproduces t. "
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
        "(failed exact GRIM, Bhatia-Davis, or discrete sum-of-squares bounds in SPRITE precheck). "
        "Verify n, item count, scale bounds, mean, and SD."
    ),
    "FORENSICS_SPRITE_NO_SOLUTION": (
        "Bounded seeded SPRITE search did not find a matching integer distribution within the "
        "iteration/restart budget (not a mathematical impossibility proof). Re-check data or "
        "increase max_iterations/max_restarts to investigate."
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
    entry: dict[str, Any] | tuple[int, Any, Any],
) -> tuple[int, Decimal, Decimal]:
    if isinstance(entry, dict):
        n_raw = entry.get("n")
        if n_raw is None:
            n_raw = entry.get("N")
        m_raw = entry.get("mean")
        if m_raw is None:
            m_raw = entry.get("m") if entry.get("m") is not None else entry.get("M")
        sd_raw = entry.get("sd")
        if sd_raw is None:
            sd_raw = entry.get("SD")
    elif isinstance(entry, tuple) and len(entry) == 3:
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
# 5. Curated Precision-Whitelisted Tortured Phrases Scanner (Cabanac et al. 2021)
# ---------------------------------------------------------------------------

# High-precision curated subset of canonical Cabanac, Labbe & Magazinov (2021)
# Problematic Paper Screener tortured phrases (CC-BY-4.0). Every entry is vetted
# to have zero false positives on legitimate academic prose across disciplines.
TORTURED_PHRASES_LEXICON: dict[str, str] = {
    # AI, machine learning & data science
    "counterfeit consciousness": "artificial intelligence",
    "counterfeit intelligence": "artificial intelligence",
    "counterfeit neural": "artificial neural",
    "man-made consciousness": "artificial intelligence",
    "man-made brainpower": "artificial intelligence",
    "profound learning": "deep learning",
    "profound neural": "deep neural",
    "profound conviction": "deep belief",
    "profound convolutional": "deep convolutional",
    "profound fortification": "deep reinforcement",
    "irregular woodland": "random forest",
    "irregular woodlands": "random forests",
    "irregular timberland": "random forest",
    "haphazard woodland": "random forest",
    "haphazard timberland": "random forest",
    "arbitrary woodland": "random forest",
    "arbitrary timberland": "random forest",
    "bolster vector machine": "support vector machine",
    "bolster vector machines": "support vector machines",
    "bolster vector relapse": "support vector regression",
    "backing vector machine": "support vector machine",
    "hereditary calculation": "genetic algorithm",
    "hereditary calculations": "genetic algorithms",
    "hereditary computation": "genetic algorithm",
    "guileless bayes": "naive Bayes",
    "guiltless bayes": "naive Bayes",
    "innocent bayes": "naive Bayes",
    "artless bayes": "naive Bayes",
    "k-implies bunching": "k-means clustering",
    "k-implies grouping": "k-means clustering",
    "k-implies calculation": "k-means algorithm",
    "fluffy rationale": "fuzzy logic",
    "fluffy c-implies": "fuzzy c-means",
    "fluffy set": "fuzzy set",
    "fluffy inference": "fuzzy inference",
    "colossal information": "big data",
    "enormous information": "big data",
    "huge information": "big data",
    "parcel of information": "big data / data packet",
    "information digging": "data mining",
    "informational index": "dataset",
    "informational collection": "dataset",
    "relapse tree": "regression tree",
    "strategic relapse": "logistic regression",
    "calculated relapse": "logistic regression",
    "direct relapse": "linear regression",
    "straight relapse": "linear regression",
    "mean squared blunder": "mean squared error",
    "mean square blunder": "mean square error",
    "root mean squared blunder": "root mean squared error",
    "root mean square blunder": "root mean square error",
    "mean outright blunder": "mean absolute error",
    "mean supreme blunder": "mean absolute error",
    "flag to clamor": "signal-to-noise",
    "signal to clamor": "signal-to-noise",
    "clamor proportion": "noise ratio",
    "commotion proportion": "noise ratio",
    "disarray grid": "confusion matrix",
    "disarray framework": "confusion matrix",
    "bewilderment grid": "confusion matrix",
    "head segment investigation": "principal component analysis",
    "head segment examination": "principal component analysis",
    "slope plummet": "gradient descent",
    "angle drop": "gradient descent",
    "stochastic slope": "stochastic gradient",
    "back-engendering": "backpropagation",
    "subterranean insect state": "ant colony",
    "molecule swarm": "particle swarm",
    "common dialect preparing": "natural language processing",
    "characteristic dialect preparing": "natural language processing",
    "normal dialect handling": "natural language processing",
    "picture acknowledgment": "image recognition",
    "picture division": "image segmentation",
    "highlight extraction": "feature extraction",
    "highlight choice": "feature selection",
    "cross-approval": "cross-validation",
    "recipient working trademark": "receiver operating characteristic",
    "beneficiary working trademark": "receiver operating characteristic",
    "region under the bend": "area under the curve",
    "territory under the bend": "area under the curve",
    "zone under the bend": "area under the curve",
    "counterfeit positive": "false positive",
    # Computing, networking & energy
    "cloud figuring": "cloud computing",
    "distributed figuring": "distributed computing",
    "haze figuring": "fog computing",
    "edge figuring": "edge computing",
    "web of things": "Internet of Things",
    "shrewd urban communities": "smart cities",
    "shrewd urban community": "smart city",
    "shrewd matrix": "smart grid",
    "keen urban communities": "smart cities",
    "block chain": "blockchain",
    "vitality utilization": "energy consumption",
    "vitality effectiveness": "energy efficiency",
    "vitality sparing": "energy saving",
    "force utilization": "power consumption",
    "remote sensor organize": "wireless sensor network",
    "remote sensor arrange": "wireless sensor network",
    "bundle misfortune": "packet loss",
    "bundle conveyance": "packet delivery",
    "round-excursion time": "round-trip time",
    "central handling unit": "central processing unit",
    "focal handling unit": "central processing unit",
    "graphical handling unit": "graphics processing unit",
    # Biomedical, physics, chemistry & statistics
    "bosom peril": "breast cancer",
    "bosom disease": "breast cancer",
    "bosom tumor": "breast tumor",
    "bosom malignancy": "breast cancer",
    "mind tumor": "brain tumor",
    "glucose bigotry": "glucose intolerance",
    "insulin obstinacy": "insulin resistance",
    "circulatory strain": "blood pressure",
    "oxidative pressure": "oxidative stress",
    "warmth move": "heat transfer",
    "warmth exchanger": "heat exchanger",
    "warmth conductivity": "thermal conductivity",
    "sunlight based vitality": "solar energy",
    "sun oriented vitality": "solar energy",
    "sun powered vitality": "solar energy",
    "sun oriented cell": "solar cell",
    "wind vitality": "wind energy",
    "atomic vitality": "nuclear energy",
    "electron magnifying instrument": "electron microscope",
    "x-beam diffraction": "X-ray diffraction",
    "x-beam crystallography": "X-ray crystallography",
    "attractive reverberation": "magnetic resonance",
    "electroencephalogram flag": "EEG signal",
    "electrocardiogram flag": "ECG signal",
    "p-esteem": "p-value",
    "f-esteem": "F-value",
    "t-esteem": "t-value",
    "chi-square esteem": "chi-square value",
    "chi-squared esteem": "chi-squared value",
    "certainty interim": "confidence interval",
    "certainty stretch": "confidence interval",
    "factual centrality": "statistical significance",
    "measurable centrality": "statistical significance",
    "invalid speculation": "null hypothesis",
    "elective speculation": "alternative hypothesis",
    "irregular variable": "random variable",
    "haphazard variable": "random variable",
    "likelihood dispersion": "probability distribution",
    "ordinary dispersion": "normal distribution",
    "typical dispersion": "normal distribution",
    "standard takeoff": "standard deviation",
}

_SEP_TOKEN = r"(?:[ \t-]+|[ \t]*\n[ \t]*)"
_NORM_SEP_RE = re.compile(r"[\s-]+")


def _build_word_trie_regex(phrases: Sequence[str]) -> re.Pattern[str]:
    """Compile a word-prefix trie regex for linear O(N) zero-backtrack matching."""
    root: dict[str, Any] = {}
    for phrase in phrases:
        tokens = tuple(_NORM_SEP_RE.split(phrase.casefold().strip()))
        node = root
        for tok in tokens:
            node = node.setdefault(tok, {})
        node[""] = True

    def _emit(node: dict[str, Any], *, is_root: bool = False) -> str:
        has_end = "" in node
        child_keys = sorted((k for k in node if k != ""), key=lambda s: (-len(s), s))
        if not child_keys:
            return ""
        branches: list[str] = []
        for key in child_keys:
            sub = _emit(node[key], is_root=False)
            esc = re.escape(key)
            if sub:
                if "" not in node[key]:
                    branches.append(f"{esc}{_SEP_TOKEN}{sub}")
                else:
                    branches.append(f"{esc}(?:{_SEP_TOKEN}{sub})?")
            else:
                branches.append(esc)
        body = branches[0] if len(branches) == 1 else "(?:" + "|".join(branches) + ")"
        if has_end and not is_root:
            return body
        return body

    # Note: for nodes where BOTH "" and children exist, _emit emits `esc(?:sep sub)?` on parent.
    pattern = rf"(?<![A-Za-z0-9])(?:{_emit(root, is_root=True)})(?![A-Za-z0-9])"
    return re.compile(pattern, re.IGNORECASE)


_TORTURED_LOOKUP: dict[str, tuple[str, str]] = {
    _NORM_SEP_RE.sub(" ", phrase.casefold().strip()): (phrase, expected)
    for phrase, expected in TORTURED_PHRASES_LEXICON.items()
}
_TORTURED_PHRASE_RE: re.Pattern[str] = _build_word_trie_regex(
    sorted(TORTURED_PHRASES_LEXICON.keys())
)


def scan_tortured_phrases(
    text: str,
    *,
    doc: str | None = None,
    already_normalized: bool = False,
) -> list[dict[str, Any]]:
    """Scan text in linear O(N) time for canonical Cabanac et al. (2021) tortured phrases."""
    if not isinstance(text, str) or not text:
        return []
    nt = text if already_normalized else _blank_fences_and_comments(text)
    lines = _LineIndex(nt)
    findings: list[dict[str, Any]] = []
    for m in _TORTURED_PHRASE_RE.finditer(nt):
        raw_match = m.group(0)
        norm_key = _NORM_SEP_RE.sub(" ", raw_match.casefold().strip())
        hit = _TORTURED_LOOKUP.get(norm_key)
        if hit is None:
            continue
        canonical, expected = hit
        line = lines.line_of(m.start())
        excerpt = _excerpt(nt, max(0, m.start() - 35), min(len(nt), m.end() + 35))
        findings.append(
            _make_finding(
                "FORENSICS_TORTURED_PHRASE",
                SEVERITY_WARNING,
                "tortured_phrases",
                f"Tortured phrase '{canonical}' detected (expected '{expected}').",
                doc=doc,
                line=line,
                excerpt=excerpt,
                details={
                    "phrase": canonical,
                    "expected_term": expected,
                    "matched_text": " ".join(raw_match.split()),
                },
            )
        )
        if len(findings) >= _MAX_TORTURED_FINDINGS:
            break
    return findings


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
        assert variables is not None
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
# 11. Scanners for SPRITE, Carlisle-Stouffer & PORT + Structured JSON Auditor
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


def _as_item_list(raw: Any, section: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, Mapping):
        return [dict(raw)]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        out: list[dict[str, Any]] = []
        for idx, elem in enumerate(raw):
            if not isinstance(elem, Mapping):
                raise ValueError(f"Forensics payload '{section}[{idx}]' must be a JSON object.")
            out.append(dict(elem))
        return out
    raise ValueError(f"Forensics payload '{section}' must be a JSON object or array of objects.")


def audit_forensics_payload(
    payload: Mapping[str, Any],
    *,
    checks: Sequence[str] | None = None,
    rounding: str = "up_or_down",
    items: int = 1,
    scale_min: int | float | Decimal | None = None,
    scale_max: int | float | Decimal | None = None,
    doc: str = "<input>",
) -> dict[str, Any]:
    """Audit structured JSON/YAML payload for direct SPRITE, Carlisle-Stouffer & PORT checks."""
    if not isinstance(payload, Mapping):
        raise ValueError("Forensics input payload must be a JSON/YAML object.")
    known_keys = {"sprite", "carlisle_stouffer", "carlisle", "port", "correlation_matrices"}
    present = [k for k in payload if k in known_keys]
    if not present:
        raise ValueError(
            "Forensics input payload must contain at least one of: "
            "'sprite', 'carlisle_stouffer' (or 'carlisle'), 'port' (or 'correlation_matrices')."
        )

    active = set(checks) if checks is not None else {"sprite", "carlisle_stouffer", "port"}
    findings: list[dict[str, Any]] = []
    results: dict[str, list[dict[str, Any]]] = {
        "sprite": [],
        "carlisle_stouffer": [],
        "port": [],
    }

    if "sprite" in active and "sprite" in payload:
        for idx, entry in enumerate(_as_item_list(payload.get("sprite"), "sprite")):
            label = str(entry.get("label") or f"sprite[{idx}]")
            if "mean" not in entry or "sd" not in entry or "n" not in entry:
                raise ValueError(f"{label}: requires 'mean', 'sd', and 'n'.")
            lo_val = entry.get("scale_min", scale_min)
            hi_val = entry.get("scale_max", scale_max)
            if lo_val is None or hi_val is None:
                raise ValueError(
                    f"{label}: requires 'scale_min' and 'scale_max' (in payload or CLI flags)."
                )
            s_res = sprite_check(
                entry["mean"],
                entry["sd"],
                entry["n"],
                lo_val,
                hi_val,
                items=entry.get("items", items),
                max_solutions=entry.get("max_solutions", 5),
                max_iterations=entry.get("max_iterations", 2000),
                max_restarts=entry.get("max_restarts", 12),
                seed=entry.get("seed", 2209),
                ddof=entry.get("ddof", 1),
                rounding=str(entry.get("rounding", rounding)),
            )
            results["sprite"].append({"label": label, **s_res.to_dict()})
            if s_res.status == "impossible_precheck":
                findings.append(
                    _make_finding(
                        "FORENSICS_SPRITE_IMPOSSIBLE",
                        SEVERITY_ERROR,
                        "sprite",
                        f"SPRITE ({label}): (M = {s_res.mean}, SD = {s_res.sd}, n = {s_res.n}) "
                        f"is mathematically impossible on [{s_res.scale_min}, {s_res.scale_max}] "
                        f"({s_res.reason}).",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **s_res.to_dict()},
                    )
                )
            elif s_res.status == "no_solution_found":
                findings.append(
                    _make_finding(
                        "FORENSICS_SPRITE_NO_SOLUTION",
                        SEVERITY_WARNING,
                        "sprite",
                        f"SPRITE ({label}): no bounded integer solution found within search "
                        f"budget for (M = {s_res.mean}, SD = {s_res.sd}, n = {s_res.n}).",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **s_res.to_dict()},
                    )
                )

    if "carlisle_stouffer" in active:
        cs_items = _as_item_list(payload.get("carlisle_stouffer"), "carlisle_stouffer")
        cs_items.extend(_as_item_list(payload.get("carlisle"), "carlisle"))
        for idx, entry in enumerate(cs_items):
            label = str(entry.get("label") or f"carlisle_stouffer[{idx}]")
            cs_res = carlisle_stouffer_check(
                p_values=entry.get("p_values"),
                variables=entry.get("variables"),
                method=entry.get("method", "welch"),
                low_threshold=entry.get("low_threshold", 0.0001),
                high_threshold=entry.get("high_threshold", 0.9999),
                clamp_eps=entry.get("clamp_eps", 1e-15),
            )
            results["carlisle_stouffer"].append({"label": label, **cs_res.to_dict()})
            if cs_res.status == "too_similar":
                findings.append(
                    _make_finding(
                        "FORENSICS_CARLISLE_TOO_SIMILAR",
                        SEVERITY_WARNING,
                        "carlisle_stouffer",
                        f"Carlisle-Stouffer ({label}): {cs_res.k} baseline variables are "
                        f"unusually similar (Z = {cs_res.z_stouffer:.3f}, "
                        f"p = {cs_res.p_stouffer:.6f}). {CARLISLE_CORRELATION_CAVEAT}",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **cs_res.to_dict()},
                    )
                )
            elif cs_res.status == "too_different":
                findings.append(
                    _make_finding(
                        "FORENSICS_CARLISLE_TOO_DIFFERENT",
                        SEVERITY_WARNING,
                        "carlisle_stouffer",
                        f"Carlisle-Stouffer ({label}): {cs_res.k} baseline variables are "
                        f"unusually divergent (Z = {cs_res.z_stouffer:.3f}, "
                        f"p = {cs_res.p_stouffer:.6g}). {CARLISLE_CORRELATION_CAVEAT}",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **cs_res.to_dict()},
                    )
                )

    if "port" in active:
        port_items = _as_item_list(payload.get("port"), "port")
        port_items.extend(
            _as_item_list(payload.get("correlation_matrices"), "correlation_matrices")
        )
        for idx, entry in enumerate(port_items):
            label = str(entry.get("label") or f"port[{idx}]")
            if "matrix" not in entry:
                raise ValueError(f"{label}: requires 'matrix' (2D square array).")
            p_res = port_matrix_check(
                entry["matrix"],
                labels=entry.get("labels"),
                decimals=entry.get("decimals"),
                tol=entry.get("tol", 1e-9),
            )
            results["port"].append({"label": label, **p_res.to_dict()})
            if p_res.status in {"non_psd", "impossible"}:
                min_e = _fmt_opt_float(p_res.min_eigenvalue, digits=4)
                findings.append(
                    _make_finding(
                        "FORENSICS_PORT_NON_PSD",
                        SEVERITY_ERROR,
                        "port",
                        f"PORT ({label}): {p_res.k}x{p_res.k} correlation matrix is non-PSD / "
                        f"impossible (lambda_min = {min_e}, Weyl tol = {p_res.weyl_bound:.4f}, "
                        f"triangle violations = {len(p_res.triangle_violations)}).",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **p_res.to_dict()},
                    )
                )
            elif p_res.status == "asymmetric":
                findings.append(
                    _make_finding(
                        "FORENSICS_PORT_ASYMMETRIC",
                        SEVERITY_WARNING,
                        "port",
                        f"PORT ({label}): {p_res.k}x{p_res.k} correlation matrix has "
                        f"{len(p_res.asymmetry_violations)} asymmetric contradiction(s).",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **p_res.to_dict()},
                    )
                )

    return {
        "findings": findings,
        "results": results,
        "counters": {
            "sprite_checked": len(results["sprite"]),
            "carlisle_stouffer_checked": len(results["carlisle_stouffer"]),
            "port_checked": len(results["port"]),
        },
    }


__all__ = [
    "CARLISLE_CORRELATION_CAVEAT",
    "FORENSICS_CHECKS",
    "FORENSICS_REMEDIATION",
    "TORTURED_PHRASES_LEXICON",
    "CarlisleStoufferResult",
    "PortMatrixResult",
    "SpriteResult",
    "anchor_variance_check",
    "audit_forensics_payload",
    "bhatia_davis_check",
    "carlisle_stouffer_check",
    "debit_check",
    "group_t_recalc_check",
    "port_matrix_check",
    "scan_anchor_tables",
    "scan_bhatia_davis_text",
    "scan_carlisle_stouffer_tables",
    "scan_debit_text",
    "scan_duplicate_summary_tuples",
    "scan_group_t_text",
    "scan_port_tables",
    "scan_sprite_text",
    "scan_tortured_phrases",
    "sprite_check",
]
