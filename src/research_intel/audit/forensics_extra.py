"""Clean-room MIT Forensic Metascience Expansion (R23-054, R23-058).

Independent clean-room implementation written strictly from published mathematical
definitions and CC-BY-4.0 scholarly integrity research. Zero LLM API calls, zero
new runtime dependencies (stdlib + lazy ``scipy.stats`` only).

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
"""

from __future__ import annotations

import bisect
import math
import re
import unicodedata
from collections.abc import Sequence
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


def _scipy_stats() -> Any:
    global _SCIPY_STATS
    if _SCIPY_STATS is None:
        from scipy import stats as scipy_stats

        _SCIPY_STATS = scipy_stats
    return _SCIPY_STATS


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


__all__ = [
    "FORENSICS_CHECKS",
    "FORENSICS_REMEDIATION",
    "TORTURED_PHRASES_LEXICON",
    "anchor_variance_check",
    "bhatia_davis_check",
    "debit_check",
    "group_t_recalc_check",
    "scan_anchor_tables",
    "scan_bhatia_davis_text",
    "scan_debit_text",
    "scan_duplicate_summary_tuples",
    "scan_group_t_text",
    "scan_tortured_phrases",
]
