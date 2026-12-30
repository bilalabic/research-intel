"""Clean-room MIT statistical & numeric integrity audit (``ri check stats-integrity``).

LEGAL (RT-02): this module is an independent clean-room implementation written strictly from
the published mathematical descriptions below. It contains NO code, regular expressions, or
test fixtures from the GPL-3.0 CRAN ``statcheck`` package or ``statcheck_python``.

Methodological references:
    Recomputed p-values   Nuijten et al. (2016) Behav. Res. Methods 48(4):1205-1226;
                          Nuijten & Polanin (2020) Res. Synth. Methods 11(5):574-579.
    GRIM                  Brown & Heathers (2017) Soc. Psychol. Personal. Sci. 8(4):363-369.
    A-GRIMMER             Allard (2018) "Analytic-GRIMMER: a new way of testing the
                          possibility of standard deviations" (bound + parity tests).

Capabilities (V21-042):
    * 6 APA test families (t, F, chi2, r, z, Q) with structural Turkish decimal-comma grammar:
      decimal comma = ``digit,digit`` (no space); list separator = ``,`` + whitespace or ``;``.
      ``F(...)`` degrees of freedom are split by ``;`` first, then ``,\\s+``, and only as a last
      resort by a single bare ``,``. A global comma->dot replacement is NEVER performed.
    * Half-ULP ``Decimal`` rounding intervals on both the reported statistic and the reported
      p-value, so legitimate rounding is never flagged.
    * Exact integer GRIM (rounding ``up_or_down`` [default], ``half_up``, ``half_even``,
      ``half_down``; multi-item scales via ``items=k``) and the 3-stage O(1) A-GRIMMER test
      (``Decimal`` prec=50, automatic ``ddof=0`` population-SD probe).
    * Markdown pipe-table column/row totals, ``n (%)`` pct-count, pct-sum (multi-select tables
      and accuracy/precision/recall/F1/AUC metric columns excluded), subgroup ``n`` sums and the
      advisory ``df <= N - 1`` check.
    * Claim-vs-evidence numeric contradiction audit that activates the dormant
      ``CG4_CLAIMS_AUDITED`` hook (``ClaimEntailment.deterministic_numbers_ok``; BUG-V20-01).

3-tier false-positive policy:
    ERROR   (exit 4)                   IMPOSSIBLE_STAT, uncontexted STATCHECK_DECISION_ERROR,
                                       TABLE_TOTAL_MISMATCH, TABLE_PCT_COUNT_MISMATCH,
                                       CLAIM_NUMBER_CONTRADICTION (and GRIM/GRIMMER failures
                                       when the caller explicitly asserts integer item data
                                       via ``items=``).
    WARNING (exit 0, --strict exit 4)  STATCHECK_INCONSISTENCY, context-downgraded
                                       STATCHECK_DECISION_ERROR, STATCHECK_POSSIBLE_ONE_TAILED,
                                       GRIM_INCONSISTENT, GRIMMER_INCONSISTENT,
                                       GRIMMER_POPULATION_SD_SUSPECTED, PCT_SUM_OUT_OF_TOLERANCE,
                                       SUBGROUP_SUM_EXCEEDS_N, DF_EXCEEDS_N_ADVISORY,
                                       CLAIM_NUMBER_UNGROUNDED.
    INFO    (exit 0)                   APA_P_ZERO_STYLE, STATCHECK_ROUNDING_TOLERANCE,
                                       STATCHECK_ONE_TAILED_MATCHED,
                                       STATCHECK_CORRECTION_CONTEXT_DETECTED, GRIM_NOT_APPLICABLE,
                                       SUBGROUP_SUM_UNDER_N, suppressed DF_EXCEEDS_N_ADVISORY.
"""

from __future__ import annotations

import bisect
import functools
import math
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import (
    ROUND_HALF_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Decimal,
    InvalidOperation,
    localcontext,
)
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from research_intel.audit.forensics_extra import (
    CARLISLE_CORRELATION_CAVEAT,
    FORENSICS_CHECKS,
    FORENSICS_REMEDIATION,
    Z_CURVE_LOW_K_ADVISORY,
    CarlisleStoufferResult,
    PortMatrixResult,
    SpriteResult,
    ZCurveResult,
    anchor_variance_check,
    audit_forensics_payload,
    bhatia_davis_check,
    carlisle_stouffer_check,
    contingency_2x2_check,
    debit_check,
    group_f_recalc_check,
    group_t_recalc_check,
    port_matrix_check,
    regression_table_check,
    scan_anchor_tables,
    scan_bhatia_davis_text,
    scan_carlisle_stouffer_tables,
    scan_contingency_2x2_tables,
    scan_debit_text,
    scan_duplicate_summary_tuples,
    scan_group_f_text,
    scan_group_t_text,
    scan_port_tables,
    scan_regression_tables,
    scan_sprite_text,
    scan_tortured_phrases,
    scan_z_curve_results,
    sprite_check,
    z_curve_check,
)
from research_intel.core.text import is_generated_report as _core_is_generated_report

if TYPE_CHECKING:  # pragma: no cover - typing only
    from research_intel.core.workspace import Workspace

Severity = Literal["ERROR", "WARNING", "INFO"]

SEVERITY_ERROR: Severity = "ERROR"
SEVERITY_WARNING: Severity = "WARNING"
SEVERITY_INFO: Severity = "INFO"

VALID_CHECKS: tuple[str, ...] = (
    "statcheck",
    "grim",
    "grimmer",
    "sums",
    "df",
    "claim_numbers",
    *FORENSICS_CHECKS,
)
VALID_ROUNDING: tuple[str, ...] = ("up_or_down", "half_up", "half_even", "half_down")
VALID_LANGS: tuple[str, ...] = ("tr", "en", "auto")
STAT_FAMILIES: tuple[str, ...] = ("t", "F", "chi2", "r", "z", "Q")

MAX_DOC_BYTES = 10 * 1024 * 1024
CONTEXT_WINDOW_CHARS = 300
_ABS_TOL = 1e-12
_DEC_TOL = Decimal("1e-12")
_GRIMMER_SCAN_CAP = 10_000

REMEDIATION: dict[str, str] = {
    "IMPOSSIBLE_STAT": (
        "The reported value is mathematically impossible (e.g. p > 1, |r| > 1, negative F/chi2/SD "
        "or df <= 0). Re-check the source output and correct the typo."
    ),
    "PAIRED_T_IMPOSSIBLE_CORRELATION": (
        "The paired/pre-post t-statistic, sample size, means, and SDs violate the Cauchy-Schwarz "
        "triangle inequality (|SD_pre - SD_post| <= SD_diff <= SD_pre + SD_post; |r| > 1). "
        "Re-check N, pre/post means, SDs, and whether an independent vs paired t-test was run."
    ),
    "STATCHECK_DECISION_ERROR": (
        "The recomputed p-value flips the significance decision at alpha. Re-run the analysis or "
        "correct the test statistic, degrees of freedom, or p-value."
    ),
    "STATCHECK_INCONSISTENCY": (
        "Reported p-value does not match the p-value recomputed from the test statistic and df "
        "(after half-ULP rounding tolerance). Verify the numbers against the analysis output."
    ),
    "STATCHECK_POSSIBLE_ONE_TAILED": (
        "The reported p matches a one-tailed test only. State explicitly that a one-tailed "
        "(directional) test was pre-registered, or report the two-tailed p-value."
    ),
    "STATCHECK_ONE_TAILED_MATCHED": "One-tailed p-value consistent with the stated direction.",
    "STATCHECK_CORRECTION_CONTEXT_DETECTED": (
        "A multiple-comparison / sphericity / exact-test context was detected near this result; "
        "make sure the adjusted p-value and its method are reported explicitly."
    ),
    "STATCHECK_ROUNDING_TOLERANCE": (
        "Consistent only within the half-ULP rounding interval of the reported statistic; "
        "consider reporting one more decimal."
    ),
    "APA_P_ZERO_STYLE": "Report 'p < .001' instead of the SPSS-style 'p = .000' (APA 7).",
    "GRIM_INCONSISTENT": (
        "No integer sum of integer-valued responses can produce this mean for the given n "
        "(GRIM). Check n, the number of items, the mean, or whether the data are integer-valued."
    ),
    "GRIM_NOT_APPLICABLE": "GRIM cannot test this mean (granularity too fine or continuous data).",
    "GRIMMER_INCONSISTENT": (
        "No integer-valued sample with this n and mean can produce the reported SD (A-GRIMMER). "
        "Re-check the SD, mean, and n."
    ),
    "GRIMMER_POPULATION_SD_SUSPECTED": (
        "The SD is only possible as a population SD (denominator n). Report the sample SD "
        "(denominator n - 1) or state that the population formula was used."
    ),
    "TABLE_TOTAL_MISMATCH": "Recompute the table total row/column so that it equals the sum.",
    "TABLE_PCT_COUNT_MISMATCH": (
        "The percentage does not equal 100 * n / N within rounding. Recompute the percentage "
        "or correct the count / denominator."
    ),
    "PCT_SUM_OUT_OF_TOLERANCE": (
        "Mutually exclusive category percentages should sum to 100 within rounding. Mark the "
        "table as multiple-response if categories overlap."
    ),
    "SUBGROUP_SUM_EXCEEDS_N": "Subgroup n values sum above the total N; check sample sizes.",
    "SUBGROUP_SUM_UNDER_N": "Subgroup n values sum below N; report missing/excluded cases.",
    "DF_EXCEEDS_N_ADVISORY": (
        "Degrees of freedom exceed N - 1 for the reported sample; verify N and df "
        "(suppressed for repeated-measures / mixed / meta-analytic designs)."
    ),
    "CLAIM_NUMBER_CONTRADICTION": (
        "A number in the claim contradicts the linked evidence. Correct the claim statement "
        "and re-run 'ri check stats-integrity --update-claims'."
    ),
    "CLAIM_NUMBER_UNGROUNDED": (
        "A statistic in the claim does not appear in any linked evidence unit; link the "
        "evidence that reports it or remove the number."
    ),
    "DOC_TOO_LARGE": "Split the document; files above 10 MiB are skipped.",
    **FORENSICS_REMEDIATION,
}


# ---------------------------------------------------------------------------
# Number grammar (structural TR/EN decimal handling — never global replacement)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParsedNumber:
    """Exact decimal value with its reported number of decimals (precision)."""

    value: Decimal
    decimals: int
    raw: str

    @property
    def half_ulp(self) -> Decimal:
        """Half unit in the last reported place: ``0.5 * 10**-decimals``."""
        return Decimal(5).scaleb(-(self.decimals + 1))


_NUM = (
    r"(?:"
    r"[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]{1,12})?"
    r"|[1-9][0-9]{0,2}(?:\.[0-9]{3})+(?:,[0-9]{1,12})?"
    r"|[0-9]{1,15}(?:[.,][0-9]{1,12})?"
    r"|[.,][0-9]{1,12}"
    r")"
)
_LB = r"(?<![A-Za-z0-9_])"
_OPS = r"<=|>=|=|<|>|≤|≥"
_BODY_RE = re.compile(r"[0-9]{1,30}(?:\.[0-9]{1,30})?")
_EN_THOUSANDS_RE = re.compile(r"[1-9][0-9]{0,2}(?:,[0-9]{3})+")
_TR_THOUSANDS_RE = re.compile(r"[1-9][0-9]{0,2}(?:\.[0-9]{3})+")


def parse_number(
    token: str,
    *,
    lang: str = "en",
    integer_context: bool = False,
) -> ParsedNumber | None:
    """Parse a reported numeric token structurally (TR decimal comma vs EN decimal point).

    * Two different separators: the last one is the decimal mark, the other is thousands
      (validated for 3-digit grouping).
    * One separator kind: multi-group thousands (``1,234,567`` / ``1.234.567``), English comma
      thousands (``1,250``), and Turkish integer-context dot thousands (``1.234``) are parsed as
      thousands; otherwise the separator is a decimal mark.
    * Returns ``None`` for anything that is not a finite plain decimal (NaN/inf/unicode digits).
    """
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
        if multi_grouped or (ch == "," and lang == "en" and is_grouped) or (
            integer_context and thousands_ok and is_grouped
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
    return ParsedNumber(value=-dec if neg else dec, decimals=decimals, raw=token)


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, ParsedNumber):
        return value.value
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
        parsed = parse_number(cleaned, lang=inferred_lang)
        if parsed is None:
            raise ValueError(f"Cannot parse numeric value {value!r}.")
        return parsed.value
    raise ValueError(f"Unsupported numeric value type: {type(value).__name__}")


def _decimals_of(value: Decimal) -> int:
    exp = value.as_tuple().exponent
    return -exp if isinstance(exp, int) and exp < 0 else 0


# ---------------------------------------------------------------------------
# Text normalization & language detection
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_DASH_MINUS_RE = re.compile(r"[\u2212\u2013\u2014](?=[ ]?[0-9.,])")


def _blank(segment: str) -> str:
    return "".join("\n" if ch == "\n" else " " for ch in segment)


def _blank_html_comments(text: str) -> str:
    """Linear O(N) length-preserving HTML comment blanker (ReDoS-free)."""
    if "<!--" not in text:
        return text
    parts: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        start = text.find("<!--", pos)
        if start == -1:
            parts.append(text[pos:])
            break
        parts.append(text[pos:start])
        end = text.find("-->", start + 4)
        if end == -1:
            parts.append(text[start:])
            break
        close_end = end + 3
        parts.append(_blank(text[start:close_end]))
        pos = close_end
    return "".join(parts)


def normalize_text(text: str) -> str:
    """NFKC + whitespace/minus/emphasis normalization; code fences & HTML comments blanked.

    Every replacement after NFKC is length-preserving so offsets stay aligned for the
    +-300 character context window and line numbers.
    """
    norm = unicodedata.normalize("NFKC", text.replace("\r\n", "\n").replace("\r", "\n"))
    norm = norm.replace("\u00a0", " ").replace("\u2009", " ").replace("\u202f", " ")
    norm = norm.replace("\t", " ").replace("\x00", " ")

    # Blank multi-line CommonMark fenced code blocks first (before stripping inline backticks)
    # so single-line inline backtick spans like ```t(48) = 2.45``` are not misclassified as fences.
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

    norm = _blank_html_comments(norm)
    norm = _DASH_MINUS_RE.sub("-", norm)
    # Length-preserving HTML entity normalization (keeps offsets & spacing inside regex bounds)
    norm = norm.replace("&lt;", " <  ").replace("&gt;", " >  ")
    norm = norm.replace("&le;", " ≤  ").replace("&ge;", " ≥  ")
    norm = norm.replace("&minus;", "      -").replace("&plusmn;", "   ±    ")
    norm = norm.replace("*", " ").replace("`", " ")
    norm = re.sub(r"(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])", " ", norm)
    return norm


_TR_P_RE = re.compile(r"(?<![A-Za-z])p[ ]{0,6}(?:=|<|>|≤|≥)[ ]{0,6}0?,[0-9]{1,6}")
_EN_P_RE = re.compile(r"(?<![A-Za-z])p[ ]{0,6}(?:=|<|>|≤|≥)[ ]{0,6}0?\.[0-9]{1,6}")
_TR_DEC_RE = re.compile(r"(?:=|<|>)[ ]{0,6}-?[0-9]{1,6},[0-9]{1,2}(?![0-9])")
_EN_DEC_RE = re.compile(r"(?:=|<|>)[ ]{0,6}-?[0-9]{1,6}\.[0-9]{1,2}(?![0-9])")
_TR_WORD_RE = re.compile(
    r"(?<![a-zçğıöşü])(?:ve|ile|için|bir|bu|anlamlı|arasında|olarak|göre|grup|katılımcı)"
    r"(?![a-zçğıöşü])"
)


def detect_lang(text: str) -> Literal["tr", "en"]:
    """Detect document number style: TR decimal comma vs EN decimal point."""
    sample = text[:400_000]
    tr_score = 3 * len(_TR_P_RE.findall(sample)) + len(_TR_DEC_RE.findall(sample))
    en_score = 3 * len(_EN_P_RE.findall(sample)) + len(_EN_DEC_RE.findall(sample))
    if tr_score > en_score:
        return "tr"
    if en_score > tr_score:
        return "en"
    return "tr" if len(_TR_WORD_RE.findall(sample.casefold())) >= 3 else "en"


class _LineIndex:
    def __init__(self, text: str) -> None:
        self._starts = [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n"]

    def line_of(self, offset: int) -> int:
        return bisect.bisect_right(self._starts, offset)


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


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------


def make_finding(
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
    """Build a JSON-safe finding dictionary."""
    return {
        "code": code,
        "severity": severity,
        "check": check,
        "message": message,
        "remediation": REMEDIATION.get(code),
        "doc": doc,
        "line": line,
        "excerpt": excerpt,
        "details": dict(details or {}),
    }


def _dec_str(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _safe_float(value: float) -> float | None:
    return float(value) if math.isfinite(value) else None


# ---------------------------------------------------------------------------
# Statcheck clean-room: extraction
# ---------------------------------------------------------------------------


@dataclass
class StatResult:
    """One APA-style reported test result extracted from text."""

    test: str
    df1: ParsedNumber | None
    df2: ParsedNumber | None
    stat_op: str
    stat: ParsedNumber
    p_op: str
    p: ParsedNumber
    start: int
    end: int
    raw: str
    n_total: int | None = None
    notes: list[str] = field(default_factory=list)


_P_TAIL = (
    rf"(?:[ ]{{0,3}}[,;(][ ]{{0,3}}|[ ]{{1,3}})p[ ]{{0,6}}(?P<pop>{_OPS})"
    rf"[ ]{{0,6}}(?P<p>{_NUM})(?![0-9])"
)
_STAT_TAIL = rf"[ ]{{0,6}}(?P<op>{_OPS})[ ]{{0,8}}(?P<stat>-?{_NUM})"
_CI_CLAUSE = (
    r"(?:(?:9[059] ?%|% ?9[059]) ?(?:CI|GA)|(?:CI|GA))[ ]{0,2}"
    r"(?:=[ ]{0,2})?\[[^\[\]\n]{1,40}\]"
)
_EFFECT_CLAUSE = (
    r"(?:MSE|SE|SD|SS|BF10|BF01|ηp2|η2|ω2|R2|OR|RR|HR|d|g|ηp|η|ω|β|r2)"
    rf"[ ]{{0,2}}=[ ]{{0,8}}-?{_NUM}"
)
_INTERVENING = rf"(?:[ ]{{0,2}}[,;][ ]{{0,2}}(?:{_CI_CLAUSE}|{_EFFECT_CLAUSE})){{0,2}}"
_DF_SIMPLE = r"\([ ]{0,2}(?:df[ ]{0,2}=[ ]{0,2})?(?P<df>[0-9][0-9.,]{0,20})[ ]{0,2}\)"
_NON_PEARSON_R_RE = re.compile(
    r"spearman|kendall|rank[- ]?biserial|mann[- ]?whitney|wilcoxon|sıra[- ]?çift|"
    r"point[- ]?biserial|semi[- ]?partial|\bpartial\b|yarı[- ]?kısmi|kısmi|"
    r"adjusted\s+(?:r|correl|korel)|intraclass|\bicc\b|polychoric|tetrachoric|"
    r"polyserial|biserial|\bphi\b|cram[eé]r|\brho\b|\btau\b"
)
_NON_STAT_Z_BEFORE_RE = re.compile(
    r"(?:\b(?:depth|height|altitude|axis|coord(?:inate)?|position|layer|plane|slice|level|"
    r"atomic|proton|impedance|redshift|derinlik|yükseklik|koordinat|eksen|katman)[ ]{1,3}$|"
    r"[xy][ ]{0,2}=[ ]{0,2}-?[0-9.,]{1,12}[ ]{0,2}[,;][ ]{0,3}$)"
)
_STAT_Z_CONTEXT_RE = re.compile(
    r"\b(?:z[- ]?(?:test|score|stat|value|değer|testi|puan)|wilcoxon|mann[- ]?whitney|"
    r"wald|mantel|haenszel|sobel|jonckheere|mcnemar|cochran|proportion|oran|sign test|"
    r"meta[- ]?analy|pooled|overall effect|significance|anlamlı|two[- ]?tailed|one[- ]?tailed)\b"
)
_R_NO_DF_PATTERNS: tuple[re.Pattern[str], ...] = (
    # N = 90, r = 0.38, p = 0.002  /  N = 90 katılımcıda r = 0,38, p = 0,002
    re.compile(
        rf"{_LB}N[ ]{{0,2}}=[ ]{{0,2}}(?P<n>[0-9][0-9.,]{{0,12}})"
        rf"(?:[ ]{{1,2}}(?:kat[ıi]l[ıi]mc[ıi][A-Za-zÇĞİÖŞÜçğıöşü]{{0,8}}|"
        rf"öğrenci[A-Za-zÇĞİÖŞÜçğıöşü]{{0,8}}|kişi[A-Za-zÇĞİÖŞÜçğıöşü]{{0,8}}|"
        rf"örneklem[A-Za-zÇĞİÖŞÜçğıöşü]{{0,8}}|participants?|students?|subjects?))?"
        rf"(?:[ ]{{0,3}}[,;(][ ]{{0,3}}|[ ]{{1,3}})r{_STAT_TAIL}{_INTERVENING}{_P_TAIL}"
    ),
    # r = 0.38, N = 90, p = 0.002  /  r = 0.38 (N = 90, p = 0.002)
    re.compile(
        rf"{_LB}r{_STAT_TAIL}(?:[ ]{{0,3}}[,;(][ ]{{0,3}}|[ ]{{1,3}})"
        rf"N[ ]{{0,2}}=[ ]{{0,2}}(?P<n>[0-9][0-9.,]{{0,12}})[ ]{{0,2}}\)?{_INTERVENING}{_P_TAIL}"
    ),
    # r = 0.38, p = 0.002 (N = 90)  /  r = 0.38, p = 0.002, N = 90
    re.compile(
        rf"{_LB}r{_STAT_TAIL}{_INTERVENING}{_P_TAIL}[ ]{{0,3}}[,;(][ ]{{0,3}}"
        rf"N[ ]{{0,2}}=[ ]{{0,2}}(?P<n>[0-9][0-9.,]{{0,12}})"
    ),
)

_STAT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("t", re.compile(rf"{_LB}t[ ]{{0,2}}{_DF_SIMPLE}{_STAT_TAIL}{_INTERVENING}{_P_TAIL}")),
    ("r", re.compile(rf"{_LB}r[ ]{{0,2}}{_DF_SIMPLE}{_STAT_TAIL}{_INTERVENING}{_P_TAIL}")),
    ("Q", re.compile(rf"{_LB}Q[ ]{{0,2}}{_DF_SIMPLE}{_STAT_TAIL}{_INTERVENING}{_P_TAIL}")),
    (
        "F",
        re.compile(
            rf"{_LB}F[ ]{{0,2}}\([ ]{{0,2}}(?P<df>[0-9][0-9.,; ]{{0,40}})\)"
            rf"{_STAT_TAIL}{_INTERVENING}{_P_TAIL}"
        ),
    ),
    (
        "chi2",
        re.compile(
            rf"{_LB}(?:χ ?2|χ\^2|[Cc]hi[- ]?(?:2|\^2|squared?|kare)|X2|[Kk]i[- ]?kare)"
            rf"[ ]{{0,2}}\([ ]{{0,2}}(?:df[ ]{{0,2}}=[ ]{{0,2}})?(?P<df>[0-9][0-9.,]{{0,12}})"
            rf"(?:[ ]{{0,2}}[,;][ ]{{0,2}}[nN][ ]{{0,2}}=[ ]{{0,2}}(?P<n>[0-9][0-9.,]{{0,15}}))?"
            rf"[ ]{{0,2}}\){_STAT_TAIL}{_INTERVENING}{_P_TAIL}"
        ),
    ),
    ("z", re.compile(rf"{_LB}[zZ]{_STAT_TAIL}{_INTERVENING}{_P_TAIL}")),
)


def split_f_df(content: str) -> tuple[str, str] | None:
    """Split ``F(...)`` df content: ``;`` first, then ``,\\s+``, last resort a single bare ``,``."""
    c = content.strip().rstrip(",;").strip()
    if not c:
        return None
    if ";" in c:
        parts = c.split(";")
    elif re.search(r",[ ]+", c):
        parts = re.split(r"[ ]*,[ ]+", c)
    elif c.count(",") == 1:
        parts = c.split(",")
    elif re.fullmatch(r"[0-9.]+[ ]+[0-9.]+", c):
        parts = c.split()
    else:
        return None
    parts = [p.strip() for p in parts]
    if len(parts) != 2 or not all(parts):
        return None
    return parts[0], parts[1]


def extract_stat_results(text: str, *, lang: str = "auto") -> list[StatResult]:
    """Extract APA results for the 6 families from (normalized) text."""
    nt = text
    resolved = detect_lang(nt) if lang == "auto" else lang
    results: list[StatResult] = []
    seen: set[tuple[int, int]] = set()
    for test, pattern in _STAT_PATTERNS:
        for m in pattern.finditer(nt):
            key = (m.start(), m.end())
            if key in seen:
                continue
            gd = m.groupdict()
            df1: ParsedNumber | None = None
            df2: ParsedNumber | None = None
            if test == "F":
                split = split_f_df(gd.get("df") or "")
                if split is None:
                    continue
                df1 = parse_number(split[0], lang=resolved, integer_context=True)
                df2 = parse_number(split[1], lang=resolved, integer_context=True)
                if df1 is None or df2 is None:
                    continue
            elif test != "z":
                df1 = parse_number(
                    (gd.get("df") or "").rstrip(".,"), lang=resolved, integer_context=True
                )
                if df1 is None:
                    continue
            stat = parse_number(gd["stat"], lang=resolved)
            pval = parse_number(gd["p"], lang=resolved)
            if stat is None or pval is None:
                continue
            if test == "z":
                pre_z = nt[max(0, m.start() - 40) : m.start()].casefold()
                around_z = nt[max(0, m.start() - 80) : min(len(nt), m.end() + 80)].casefold()
                has_stat_ctx = bool(_STAT_Z_CONTEXT_RE.search(around_z))
                if not has_stat_ctx and (
                    _NON_STAT_Z_BEFORE_RE.search(pre_z)
                    or (stat.decimals == 0 and abs(stat.value) >= 4)
                ):
                    continue
            n_total: int | None = None
            if gd.get("n"):
                n_parsed = parse_number(gd["n"].rstrip(".,"), lang=resolved, integer_context=True)
                if n_parsed is not None and n_parsed.decimals == 0:
                    n_total = int(n_parsed.value)
            seen.add(key)
            results.append(
                StatResult(
                    test=test,
                    df1=df1,
                    df2=df2,
                    stat_op=gd["op"],
                    stat=stat,
                    p_op=gd["pop"],
                    p=pval,
                    start=m.start(),
                    end=m.end(),
                    raw=m.group(0),
                    n_total=n_total,
                )
            )
    # Clean-room V22-009: Pearson r with explicit N and omitted (df) -> exact df = N - 2
    for r_pat in _R_NO_DF_PATTERNS:
        for m in r_pat.finditer(nt):
            span = (m.start(), m.end())
            if any(not (span[1] <= r.start or span[0] >= r.end) for r in results):
                continue
            p_lo, p_hi = _enclosing_paragraph_bounds(nt, m.start(), m.end())
            r_ctx = nt[max(p_lo, m.start() - 80) : min(p_hi, m.end() + 80)].casefold()
            if _NON_PEARSON_R_RE.search(r_ctx):
                continue
            gd = m.groupdict()
            n_parsed = parse_number(
                (gd.get("n") or "").rstrip(".,"), lang=resolved, integer_context=True
            )
            stat = parse_number(gd["stat"], lang=resolved)
            pval = parse_number(gd["p"], lang=resolved)
            if n_parsed is None or n_parsed.decimals != 0 or stat is None or pval is None:
                continue
            n_int = int(n_parsed.value)
            df_int = n_int - 2
            df1_inferred = ParsedNumber(value=Decimal(df_int), decimals=0, raw=str(df_int))
            results.append(
                StatResult(
                    test="r",
                    df1=df1_inferred,
                    df2=None,
                    stat_op=gd["op"],
                    stat=stat,
                    p_op=gd["pop"],
                    p=pval,
                    start=m.start(),
                    end=m.end(),
                    raw=m.group(0),
                    n_total=n_int,
                    notes=["df_inferred_from_N"],
                )
            )
    results.sort(key=lambda r: r.start)
    return results


# ---------------------------------------------------------------------------
# Statcheck clean-room: recomputation
# ---------------------------------------------------------------------------

_SCIPY_STATS: Any = None


def _scipy_stats() -> Any:
    global _SCIPY_STATS
    if _SCIPY_STATS is None:
        from scipy import stats as scipy_stats

        _SCIPY_STATS = scipy_stats
    return _SCIPY_STATS


_INV_SQRT2 = math.sqrt(0.5)


def _compute_p_value_uncached(
    test: str,
    stat: float,
    df1: float | None,
    df2: float | None,
) -> float:
    if test == "z":
        p = math.erfc(abs(stat) * _INV_SQRT2)
    elif test in {"chi2", "Q"} and df1 == 1.0:
        if math.isnan(stat):
            return 1.0
        p = 1.0 if stat <= 0.0 else math.erfc(math.sqrt(stat * 0.5))
    else:
        st = _scipy_stats()
        a = abs(stat)
        if test == "t":
            p = 2.0 * float(st.t.sf(a, float(df1 or 0)))
        elif test == "F":
            p = float(st.f.sf(stat, float(df1 or 0), float(df2 or 0)))
        elif test in {"chi2", "Q"}:
            p = float(st.chi2.sf(stat, float(df1 or 0)))
        elif test == "r":
            if a >= 1.0:
                p = 0.0
            else:
                dfv = float(df1 or 0)
                tval = a * math.sqrt(dfv / max(1e-300, 1.0 - a * a))
                p = 2.0 * float(st.t.sf(tval, dfv))
        else:
            raise ValueError(f"Unsupported test family {test!r}")
    if not math.isfinite(p):
        return 1.0
    return min(1.0, max(0.0, p))


@functools.lru_cache(maxsize=8192)
def _compute_p_value_cached(
    test: str,
    stat: float,
    df1: float | None,
    df2: float | None,
) -> float:
    return _compute_p_value_uncached(test, stat, df1, df2)


def compute_p_value(
    test: str,
    stat: float,
    df1: float | None = None,
    df2: float | None = None,
) -> float:
    """Two-tailed (t, z, r) or upper-tail (F, chi2, Q) p-value (fast erfc + scipy LRU)."""
    stat_f = float(stat)
    d1_f = float(df1) if df1 is not None else None
    d2_f = float(df2) if df2 is not None else None
    if test in {"t", "z", "r"}:
        stat_f = abs(stat_f)
    if (
        math.isnan(stat_f)
        or (d1_f is not None and math.isnan(d1_f))
        or (d2_f is not None and math.isnan(d2_f))
    ):
        return _compute_p_value_uncached(test, stat_f, d1_f, d2_f)
    return _compute_p_value_cached(test, stat_f, d1_f, d2_f)


def _one_tailed_allowed(res: StatResult) -> bool:
    if res.test in {"t", "z", "r"}:
        return True
    if res.test == "F":
        return res.df1 is not None and res.df1.value == 1
    if res.test == "chi2":
        return res.df1 is not None and res.df1.value == 1
    return False


def _impossible_reason(res: StatResult) -> str | None:
    if res.p.value < 0 or res.p.value > 1:
        return "p-value outside [0, 1]"
    if res.p_op == "<" and res.p.value <= 0:
        return "impossible strict inequality p < 0"
    if res.p_op == ">" and res.p.value >= 1:
        return "impossible strict inequality p > 1"
    if res.test in {"F", "chi2", "Q"}:
        if res.stat.value < 0:
            return f"negative {res.test} statistic"
        if res.stat_op == "<" and res.stat.value <= 0:
            return f"impossible strict inequality {res.test} < 0"
    if res.test == "r":
        if abs(res.stat.value) > 1:
            return "|r| > 1"
        if (res.stat_op == ">" and res.stat.value >= 1) or (
            res.stat_op == "<" and res.stat.value <= -1
        ):
            return "impossible strict inequality |r| > 1"
    for dfv in (res.df1, res.df2):
        if dfv is not None and dfv.value <= 0:
            return "degrees of freedom <= 0"
    if res.test == "F" and (res.df1 is None or res.df2 is None):
        return "missing F degrees of freedom"
    return None


def _p_range_for_eps(res: StatResult, eps: Decimal) -> tuple[float, float, float]:
    """Return ``(p_min, p_max, p_point)`` consistent with ``res.stat_op``, sign, and ``eps``."""
    s = res.stat.value
    x = abs(s)
    d1 = float(res.df1.value) if res.df1 is not None else None
    d2 = float(res.df2.value) if res.df2 is not None else None
    p_point = compute_p_value(res.test, float(x), d1, d2)

    op = res.stat_op
    if op == "=":
        lo = max(Decimal(0), x - eps)
        hi = x + eps
        if res.test == "r":
            hi = min(hi, Decimal(1))
            lo = min(lo, Decimal(1))
        p_at_lo = compute_p_value(res.test, float(lo), d1, d2)
        p_at_hi = compute_p_value(res.test, float(hi), d1, d2)
        return min(p_at_lo, p_at_hi), max(p_at_lo, p_at_hi), p_point

    if res.test in {"F", "chi2", "Q"}:
        if op in {">", ">=", "≥"}:
            lo = max(Decimal(0), s - eps)
            p_hi = compute_p_value(res.test, float(lo), d1, d2)
            return 0.0, p_hi, p_point
        if op in {"<", "<=", "≤"}:
            hi = max(Decimal(0), s + eps)
            p_lo = compute_p_value(res.test, float(hi), d1, d2)
            return p_lo, 1.0, p_point

    # Symmetric signed two-tailed families (t, z, r): p(|u|) decreases monotonically with |u|.
    if op in {">", ">=", "≥"}:
        if s >= 0:
            mag_lo = max(Decimal(0), s - eps)
            if res.test == "r":
                mag_lo = min(mag_lo, Decimal(1))
            p_hi = compute_p_value(res.test, float(mag_lo), d1, d2)
            return 0.0, p_hi, p_point
        # Signed u >= s - eps with s < 0 contains 0 and arbitrarily large positive values (or 1).
        return 0.0, 1.0, p_point

    if op in {"<", "<=", "≤"}:
        if s <= 0:
            # Signed lower tail: u <= s + eps; when s + eps < 0, |u| >= |s + eps|.
            if s + eps < 0:
                mag_lo = abs(s + eps)
                if res.test == "r":
                    mag_lo = min(mag_lo, Decimal(1))
                p_hi = compute_p_value(res.test, float(mag_lo), d1, d2)
                return 0.0, p_hi, p_point
            return 0.0, 1.0, p_point
        # APA magnitude shorthand for positive threshold (e.g. t(48) < 1.50 -> |t| <= 1.50 + eps).
        mag_hi = s + eps
        if res.test == "r":
            mag_hi = min(mag_hi, Decimal(1))
        p_lo = compute_p_value(res.test, float(mag_hi), d1, d2)
        return p_lo, 1.0, p_point

    return p_point, p_point, p_point


def _p_range(res: StatResult) -> tuple[float, float, float]:
    """Return (p_min, p_max, p_point) over the half-ULP interval of the reported statistic."""
    return _p_range_for_eps(res, res.stat.half_ulp)


def _consistent(op: str, p_rep: ParsedNumber, p_min: float, p_max: float) -> bool:
    rep = float(p_rep.value)
    if op == "=":
        if p_rep.value == 0:
            return p_min <= float(p_rep.half_ulp) + _ABS_TOL
        eps = float(p_rep.half_ulp)
        return p_max >= rep - eps - _ABS_TOL and p_min <= rep + eps + _ABS_TOL
    if op in {"<", "≤", "<="}:
        return p_min <= rep + _ABS_TOL if op != "<" else p_min < rep + _ABS_TOL
    if op in {">", "≥", ">="}:
        return p_max >= rep - _ABS_TOL
    return True


def _reported_sig(op: str, p_rep: Decimal, alpha: Decimal) -> bool | None:
    if op == "=":
        if p_rep == 0 or p_rep < alpha:
            return True
        if p_rep > alpha:
            return False
        return None
    if op in {"<", "≤", "<="}:
        return True if p_rep <= alpha else None
    if op in {">", "≥", ">="}:
        return False if p_rep >= alpha else None
    return None


def _computed_sig(p_min: float, p_max: float, alpha: float) -> bool | None:
    if p_max < alpha:
        return True
    if p_min >= alpha:
        return False
    return None


_CORRECTION_CUES_RE = re.compile(
    r"bonferroni|holm|benjamini|hochberg|\bfdr\b|false discovery|tukey|\bhsd\b|[sš]id[aá]k|"
    r"games[- ]howell|scheff|dunnett|greenhouse|geisser|huynh|feldt|sphericity|küresellik|"
    r"exact test|fisher'?s exact|fisher exact|kesin test|yates|permutation|permütasyon|"
    r"bootstrap|bayes|monte carlo|adjusted p|düzeltilmiş|düzeltme|corrected|welch"
)
_MT_INFLATING_CUES_RE = re.compile(
    r"bonferroni|holm|benjamini|hochberg|\bfdr\b|false discovery|[sš]id[aá]k"
)
_NON_MONOTONIC_CUES_RE = re.compile(
    r"tukey|\bhsd\b|games[- ]howell|scheff|dunnett|greenhouse|geisser|huynh|feldt|"
    r"sphericity|küresellik|exact test|fisher'?s exact|fisher exact|kesin test|yates|"
    r"permutation|permütasyon|bootstrap|bayes|monte carlo|welch"
)
_ONE_TAILED_CUES_RE = re.compile(
    r"one[- ]tailed|one[- ]sided|directional hypothes|tek[- ]y[öo]nl[üu]|tek[- ]kuyruk"
)
_REPEATED_CUES_RE = re.compile(
    r"repeated[- ]measure|within[- ]subject|mixed[- ](?:model|design|effect|anova)|multilevel|"
    r"hierarchical linear|meta[- ]analy|longitudinal|tekrarl[ıi] ölçüm|denek ?içi|"
    r"karma (?:desen|model|anova)|çok düzeyli|meta[- ]analiz|boylamsal|observations|gözlem"
)
_HEADING_LINE_RE = re.compile(r"(?:^|\n)[ ]{0,3}#{1,6}[ ]+[^\n]*(?:\n|$)")
_HEADING_START_RE = re.compile(r"(?:^|\n)[ ]{0,3}#{1,6}[ ]+")


def _enclosing_paragraph_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    """Bound context lookup to the enclosing paragraph without crossing blank lines or headings."""
    lo = 0
    for m in re.finditer(r"\n[ ]*\n", text[:start]):
        lo = m.end()
    m_hi = re.search(r"\n[ ]*\n", text[end:])
    hi = end + m_hi.start() if m_hi else len(text)
    for hm in _HEADING_LINE_RE.finditer(text[lo:start]):
        cand = lo + hm.end()
        if cand <= start:
            lo = cand
    hm_after = _HEADING_START_RE.search(text[end:hi])
    if hm_after:
        hi = end + hm_after.start()
    return lo, hi


def _cues(regex: re.Pattern[str], text: str, start: int, end: int) -> list[str]:
    p_lo, p_hi = _enclosing_paragraph_bounds(text, start, end)
    win_lo = max(p_lo, start - CONTEXT_WINDOW_CHARS)
    win_hi = min(p_hi, end + CONTEXT_WINDOW_CHARS)
    window = text[win_lo:win_hi].casefold()
    return sorted({m.group(0) for m in regex.finditer(window)})


def evaluate_stat_result(
    res: StatResult,
    *,
    text: str = "",
    alpha: float = 0.05,
    doc: str | None = None,
    line: int | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Recompute p for one result and classify it under the 3-tier policy."""
    excerpt = _excerpt(res.raw, 0, len(res.raw))
    base_details: dict[str, Any] = {
        "test": res.test,
        "df1": _dec_str(res.df1.value) if res.df1 else None,
        "df2": _dec_str(res.df2.value) if res.df2 else None,
        "stat_operator": res.stat_op,
        "statistic": _dec_str(res.stat.value),
        "p_operator": res.p_op,
        "p_reported": _dec_str(res.p.value),
    }
    record: dict[str, Any] = {**base_details, "line": line, "consistent": None}
    findings: list[dict[str, Any]] = []

    reason = _impossible_reason(res)
    if reason is not None:
        record["consistent"] = False
        findings.append(
            make_finding(
                "IMPOSSIBLE_STAT",
                SEVERITY_ERROR,
                "statcheck",
                f"Impossible reported result ({reason}): {excerpt}",
                doc=doc,
                line=line,
                excerpt=excerpt,
                details={**base_details, "reason": reason},
            )
        )
        return record, findings

    p_min, p_max, p_point = _p_range(res)
    record.update(
        {
            "p_computed": _safe_float(p_point),
            "p_computed_min": _safe_float(p_min),
            "p_computed_max": _safe_float(p_max),
        }
    )
    details = {
        **base_details,
        "p_computed": _safe_float(p_point),
        "p_computed_range": [_safe_float(p_min), _safe_float(p_max)],
        "alpha": alpha,
    }
    consistent = _consistent(res.p_op, res.p, p_min, p_max)
    record["consistent"] = consistent

    if consistent:
        if res.p_op == "=" and res.p.value == 0:
            findings.append(
                make_finding(
                    "APA_P_ZERO_STYLE",
                    SEVERITY_INFO,
                    "statcheck",
                    f"SPSS-style 'p = .000' reported; use 'p < .001': {excerpt}",
                    doc=doc,
                    line=line,
                    excerpt=excerpt,
                    details=details,
                )
            )
        else:
            p_ex_min, p_ex_max, _ = _p_range_for_eps(res, Decimal(0))
            if not _consistent(res.p_op, res.p, p_ex_min, p_ex_max):
                findings.append(
                    make_finding(
                        "STATCHECK_ROUNDING_TOLERANCE",
                        SEVERITY_INFO,
                        "statcheck",
                        f"Consistent only within the half-ULP rounding interval: {excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details=details,
                    )
                )
        return record, findings

    alpha_dec = Decimal(repr(alpha))
    decision_error = False
    rep_sig = _reported_sig(res.p_op, res.p.value, alpha_dec)
    comp_sig = _computed_sig(p_min, p_max, alpha)
    if rep_sig is not None and comp_sig is not None and rep_sig != comp_sig:
        decision_error = True
    record["decision_error"] = decision_error

    if _one_tailed_allowed(res) and _consistent(res.p_op, res.p, p_min / 2.0, p_max / 2.0):
        one_cues = _cues(_ONE_TAILED_CUES_RE, text, res.start, res.end) if text else []
        if one_cues:
            record["consistent"] = True
            record["decision_error"] = False
            findings.append(
                make_finding(
                    "STATCHECK_ONE_TAILED_MATCHED",
                    SEVERITY_INFO,
                    "statcheck",
                    f"Reported p matches a one-tailed test with a stated direction: {excerpt}",
                    doc=doc,
                    line=line,
                    excerpt=excerpt,
                    details={**details, "context_cues": one_cues},
                )
            )
        else:
            findings.append(
                make_finding(
                    "STATCHECK_POSSIBLE_ONE_TAILED",
                    SEVERITY_WARNING,
                    "statcheck",
                    f"Reported p matches only a one-tailed test (no direction stated): {excerpt}",
                    doc=doc,
                    line=line,
                    excerpt=excerpt,
                    details={**details, "decision_error": decision_error},
                )
            )
        return record, findings

    corr_cues = _cues(_CORRECTION_CUES_RE, text, res.start, res.end) if text else []
    if decision_error:
        has_mt_inflating = any(_MT_INFLATING_CUES_RE.search(c) for c in corr_cues)
        has_non_monotonic = any(_NON_MONOTONIC_CUES_RE.search(c) for c in corr_cues)
        allow_downgrade = bool(corr_cues)
        if has_mt_inflating and not has_non_monotonic and float(res.p.value) < p_min - 1e-4:
            # Familywise/FDR corrections (Holm, Bonferroni, FDR, Sidak) can only inflate p-values.
            allow_downgrade = False
        if allow_downgrade:
            findings.append(
                make_finding(
                    "STATCHECK_DECISION_ERROR",
                    SEVERITY_WARNING,
                    "statcheck",
                    "Decision-flipping inconsistency downgraded by correction/exact-test "
                    f"context ({', '.join(corr_cues)}): {excerpt}",
                    doc=doc,
                    line=line,
                    excerpt=excerpt,
                    details={**details, "context_downgraded": True, "context_cues": corr_cues},
                )
            )
            findings.append(
                make_finding(
                    "STATCHECK_CORRECTION_CONTEXT_DETECTED",
                    SEVERITY_INFO,
                    "statcheck",
                    f"Correction/exact-test context detected near: {excerpt}",
                    doc=doc,
                    line=line,
                    excerpt=excerpt,
                    details={"context_cues": corr_cues},
                )
            )
        else:
            findings.append(
                make_finding(
                    "STATCHECK_DECISION_ERROR",
                    SEVERITY_ERROR,
                    "statcheck",
                    f"Recomputed p={p_point:.4g} flips the significance decision at "
                    f"alpha={alpha}: {excerpt}",
                    doc=doc,
                    line=line,
                    excerpt=excerpt,
                    details={**details, "context_downgraded": False},
                )
            )
        return record, findings

    findings.append(
        make_finding(
            "STATCHECK_INCONSISTENCY",
            SEVERITY_WARNING,
            "statcheck",
            f"Reported p does not match recomputed p={p_point:.4g}: {excerpt}",
            doc=doc,
            line=line,
            excerpt=excerpt,
            details={**details, "context_cues": corr_cues},
        )
    )
    return record, findings


# ---------------------------------------------------------------------------
# GRIM & A-GRIMMER (exact integer / Decimal arithmetic)
# ---------------------------------------------------------------------------


def _validate_rounding(rounding: str) -> None:
    if rounding not in VALID_ROUNDING:
        raise ValueError(f"rounding must be one of {VALID_ROUNDING}; got {rounding!r}")


def _tie_ok(diff: int, g: int, m_int: int, rounding: str) -> bool:
    """Exact rounding acceptance; ``diff = 2*(S*P - M*g)`` and the half-unit equals ``g``."""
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


def grim_check(
    mean: Any,
    n: int,
    *,
    items: int = 1,
    rounding: str = "up_or_down",
) -> dict[str, Any]:
    """Exact integer GRIM test (Brown & Heathers 2017).

    ``mean`` should be passed as a string or ``Decimal`` so trailing zeros (reported
    precision) are preserved. Granularity ``g = n * items``; the test is only applicable when
    ``g < 10**decimals``.
    """
    _validate_rounding(rounding)
    if isinstance(n, bool) or not isinstance(n, int) or n <= 0:
        raise ValueError("n must be a positive integer.")
    if isinstance(items, bool) or not isinstance(items, int) or items <= 0:
        raise ValueError("items must be a positive integer.")
    m = _to_decimal(mean)
    d = _decimals_of(m)
    g = n * items
    p_scale = 10**d
    out: dict[str, Any] = {
        "test": "grim",
        "mean": _dec_str(m),
        "n": n,
        "items": items,
        "granularity": g,
        "decimals": d,
        "rounding": rounding,
        "sum_candidates": [],
    }
    if d == 0 or g >= p_scale:
        out["status"] = "not_applicable"
        out["consistent"] = None
        return out
    m_int = int(abs(m).scaleb(d))
    base = (m_int * g) // p_scale
    pos_candidates = [
        s
        for s in (base - 1, base, base + 1, base + 2)
        if s >= 0 and _tie_ok(2 * (s * p_scale - m_int * g), g, m_int, rounding)
    ]
    candidates = [-s for s in reversed(pos_candidates)] if m < 0 else pos_candidates
    out["sum_candidates"] = candidates
    out["consistent"] = bool(candidates)
    out["status"] = "consistent" if candidates else "inconsistent"
    return out


def _quantize_sd(value: Decimal, decimals: int, rounding: str) -> Decimal:
    mode = {"half_up": ROUND_HALF_UP, "half_even": ROUND_HALF_EVEN, "half_down": ROUND_HALF_DOWN}[
        rounding
    ]
    return value.quantize(Decimal(1).scaleb(-decimals), rounding=mode)


def _is_eisenstein_norm(k: int) -> bool:
    """Return True iff ``k`` is representable as ``u^2 + u*v + v^2`` (integers ``u, v``).

    For ``n = 3``, integers ``y1, y2, y3`` with sum ``S`` and sum of squares ``C`` exist iff
    ``3*C - S^2 = 2*(u^2 + u*v + v^2)`` (with ``u = y1 - y2, v = y2 - y3``), i.e. ``k = (3*C -
    S^2) // 2`` has every prime factor ``p == 2 (mod 3)`` occurring with an even exponent.
    """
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
    if rem > 1 and rem % 3 == 2:
        # Exact when rem <= 10^10 (prime), and still exact for any unfactored composite
        # because a product of primes == 1 (mod 3) and even powers of primes == 2 (mod 3)
        # must be == 1 (mod 3).
        return False
    return True


def _grimmer_sum_bounds(m: Decimal, d: int, g: int, rounding: str) -> tuple[int, int]:
    """Return exact feasible integer grand-sum interval ``(s_min, s_max)`` for any ``g``."""
    p_scale = 10**d
    m_abs_int = int(abs(m).scaleb(d))
    den = 2 * p_scale
    num_lo = g * (2 * m_abs_int - 1)
    num_hi = g * (2 * m_abs_int + 1)
    pos_lo = max(0, -((-num_lo) // den))
    pos_hi = num_hi // den
    if rounding != "up_or_down":
        while pos_lo <= pos_hi and not _tie_ok(
            2 * (pos_lo * p_scale - m_abs_int * g), g, m_abs_int, rounding
        ):
            pos_lo += 1
        while pos_hi >= pos_lo and not _tie_ok(
            2 * (pos_hi * p_scale - m_abs_int * g), g, m_abs_int, rounding
        ):
            pos_hi -= 1
    if m < 0:
        return -pos_hi, -pos_lo
    return pos_lo, pos_hi


def _grimmer_min_var_possible(
    s_min: int,
    s_max: int,
    sd: Decimal,
    sd_decimals: int,
    n: int,
    items: int,
    ddof: int,
    rounding: str,
) -> bool:
    """O(1) exact minimum-variance bound over ``S in [s_min, s_max]`` for large ``N``."""
    if s_min > s_max:
        return False
    # If [s_min, s_max] contains any multiple of n, fractional part f = 0 -> min_var = 0.
    if (s_min - 1) // n < s_max // n:
        return True
    r_lo = s_min % n
    r_hi = s_max % n
    min_num = min(r_lo * (n - r_lo), r_hi * (n - r_hi))
    with localcontext() as ctx:
        ctx.prec = 50
        min_var = Decimal(min_num) / Decimal(n * (n - ddof) * items * items)
        min_sd = min_var.sqrt()
        eps = Decimal(5).scaleb(-(sd_decimals + 1))
        sd_hi = sd + eps
        if rounding == "up_or_down":
            return min_sd <= sd_hi + _DEC_TOL
        if min_sd < sd_hi - _DEC_TOL:
            return True
        if min_sd > sd_hi + _DEC_TOL:
            return False
        return _quantize_sd(min_sd, sd_decimals, rounding) <= sd


def _grimmer_for_sum(
    s_sum: int,
    sd: Decimal,
    sd_decimals: int,
    n: int,
    items: int,
    ddof: int,
    rounding: str,
) -> bool:
    with localcontext() as ctx:
        ctx.prec = 50
        eps = Decimal(5).scaleb(-(sd_decimals + 1))
        sd_lo = max(Decimal(0), sd - eps)
        sd_hi = sd + eps
        coef = Decimal((n - ddof) * items * items)
        base = Decimal(s_sum * s_sum) / Decimal(n)
        ss_lo = coef * sd_lo * sd_lo + base
        ss_hi = coef * sd_hi * sd_hi + base
        q, r = divmod(s_sum, n)
        ss_min = n * q * q + 2 * q * r + r
        c_lo = max(ss_min, int(ss_lo.to_integral_value(rounding="ROUND_CEILING")))
        c_hi = int(ss_hi.to_integral_value(rounding="ROUND_FLOOR"))
        # Test 1: an integer sum of squares must exist above the minimum-variance bound.
        if c_lo > c_hi:
            return False
        # Test 2 (O(1) interior shortcut): >= 2 strictly interior integers exist, one of which
        # matches the parity of S (Test 3), and interior points round correctly by construction.
        if c_hi - c_lo >= 3 and n not in (2, 3):
            return True
        if c_hi - c_lo > _GRIMMER_SCAN_CAP:
            return True  # conservative: never flag what we cannot scan exhaustively
        for c in range(c_lo, c_hi + 1):
            # Test 3: sum(y^2) == sum(y) (mod 2) because y^2 == y (mod 2).
            if c % 2 != s_sum % 2:
                continue
            if n == 2:
                v = 2 * c - s_sum * s_sum
                if v < 0 or math.isqrt(v) ** 2 != v:
                    continue
            elif n == 3:
                v3 = 3 * c - s_sum * s_sum
                if v3 < 0 or v3 % 2 != 0 or not _is_eisenstein_norm(v3 // 2):
                    continue
            var = (Decimal(c) - base) / Decimal(n - ddof)
            if var < 0:
                continue
            sd_c = var.sqrt() / Decimal(items)
            if rounding == "up_or_down":
                if abs(sd_c - sd) <= eps + _DEC_TOL:
                    return True
            elif _quantize_sd(sd_c, sd_decimals, rounding) == sd:
                return True
    return False


_GRIMMER_EXACT_SUM_SPAN = 200


def grimmer_check(
    mean: Any,
    sd: Any,
    n: int,
    *,
    items: int = 1,
    rounding: str = "up_or_down",
    ddof: int = 1,
    probe_population: bool = True,
) -> dict[str, Any]:
    """Three-stage O(1) A-GRIMMER test (Allard 2018) for arbitrary ``N``, with ``ddof=0`` probe."""
    _validate_rounding(rounding)
    if ddof not in (0, 1):
        raise ValueError("ddof must be 0 or 1.")
    sd_dec = _to_decimal(sd)
    sd_decimals = _decimals_of(sd_dec)
    m_dec = _to_decimal(mean)
    m_decimals = _decimals_of(m_dec)
    grim = grim_check(mean, n, items=items, rounding=rounding)
    out: dict[str, Any] = {
        "test": "grimmer",
        "mean": grim["mean"],
        "sd": _dec_str(sd_dec),
        "n": n,
        "items": items,
        "ddof": ddof,
        "rounding": rounding,
        "grim": grim,
    }
    if sd_dec < 0:
        out.update(status="impossible", consistent=False)
        return out
    if n - ddof <= 0 or m_decimals == 0 or sd_decimals == 0:
        out.update(status="not_applicable", consistent=None)
        return out
    if grim["status"] == "inconsistent":
        out.update(status="grim_inconsistent", consistent=False)
        return out

    if grim["status"] == "consistent":
        sum_candidates: list[int] | None = list(grim["sum_candidates"])
        s_min = s_max = 0
    else:
        # Decoupled from GRIM's g < 10^d cutoff: compute exact integer grand-sum interval
        # [s_min, s_max] for arbitrary N (e.g. N >= 100 or N >= 20 on 5-item Likert scales).
        s_min, s_max = _grimmer_sum_bounds(m_dec, m_decimals, n * items, rounding)
        if s_min > s_max:
            out.update(status="grim_inconsistent", consistent=False)
            return out
        if s_max - s_min <= _GRIMMER_EXACT_SUM_SPAN:
            sum_candidates = list(range(s_min, s_max + 1))
        else:
            sum_candidates = None

    def _passes(dd: int) -> bool:
        if sum_candidates is not None:
            return any(
                _grimmer_for_sum(s, sd_dec, sd_decimals, n, items, dd, rounding)
                for s in sum_candidates
            )
        return _grimmer_min_var_possible(s_min, s_max, sd_dec, sd_decimals, n, items, dd, rounding)

    if _passes(ddof):
        out.update(status="consistent", consistent=True)
        return out
    if probe_population and ddof == 1 and n >= 2 and _passes(0):
        out.update(status="population_sd_suspected", consistent=False)
        return out
    out.update(status="inconsistent", consistent=False)
    return out


_MEAN_RE = re.compile(
    rf"{_LB}(?:M|Mean|mean|Ort\.?|ort\.?|Ortalama|ortalama|X\u0304|x\u0304)[ ]{{0,2}}[=:]"
    rf"[ ]{{0,8}}(?P<m>-?{_NUM})(?![0-9])"
)
_SD_RE = re.compile(
    rf"{_LB}(?P<k>SD|sd|S\.D\.|Std\.?|std\.?|SS|ss|S\.S\.)[ ]{{0,2}}[=:][ ]{{0,8}}"
    rf"(?P<sd>-?{_NUM})(?![0-9])"
)
_SMALL_N_RE = re.compile(rf"{_LB}[nN][ ]{{0,2}}=[ ]{{0,2}}(?P<n>[0-9][0-9.,]{{0,12}})")
_BIG_N_RE = re.compile(rf"{_LB}N[ ]{{0,2}}=[ ]{{0,2}}(?P<n>[0-9][0-9.,]{{0,12}})")
_LITTLE_N_RE = re.compile(rf"{_LB}n[ ]{{0,2}}=[ ]{{0,2}}(?P<n>[0-9][0-9.,]{{0,12}})")
_CONTINUOUS_AFTER_RE = re.compile(
    r"^[ ,]{0,2}(?:ms|msn|milliseconds?|sec|seconds?|saniye|sn|dk|min|minutes?|dakika|years?|"
    r"yıl|yaş|kg|cm|mm|km|hours?|saat|°|%|TL|\$|€|months?|ay\b)"
)
_UL = r"[A-Za-zÇĞİÖŞÜçğıöşü]"
_CONTINUOUS_BEFORE_RE = re.compile(
    rf"(?<!{_UL})(?:age|yaş|yaşı|reaction time|tepki süresi|weight|height|"
    rf"boy(?:\s+uzunluğu)?|kilo|bmi|income|gelir|time)(?!{_UL})"
)
_STRICT_PAIRED_CUES_RE = re.compile(
    r"paired[- ]?(?:samples? )?t|dependent[- ]?(?:samples? )?t|within[- ]?subjects?|"
    r"pre[- ]?(?:and|to|vs\.?|[-–—/])[- ]?post|pre[- ]?post|"
    r"bağımlı\s+(?:örneklem|grup)|eşleştirilmiş|"
    r"ön[- ]?test\s*(?:[-–—/]|ve|ile)\s*son[- ]?test|öncesi\s+ve\s+sonrası"
)
_PAIRED_EXCLUDE_CUES_RE = re.compile(
    r"independent[- ]?(?:samples? )?t|welch|bağımsız\s+(?:örneklem|grup)|"
    r"between[- ]?groups?|gruplar\s+arası|control\s+group|kontrol\s+grubu|"
    r"experimental\s+group|deney\s+grubu|treatment\s+group|intervention\s+group|"
    r"\bgroup\s+[ab12]\b|\bgrup\s+[ab12]\b|ancova|manova|"
    r"mixed[- ]?(?:effects?|model|linear)|linear\s+mixed|\blmm\b|\bglmm\b|"
    r"covariat|adjusted\s+mean|düzeltilmiş\s+ortalama|follow[- ]?up|izlem"
)
_PAIRED_MEAN_RE = re.compile(
    rf"{_LB}(?:M|Mean|mean|Ort\.?|ort\.?|Ortalama|ortalama)(?P<sub>_[A-Za-zÇĞİÖŞÜçğıöşü0-9]+)?"
    rf"[ ]{{0,2}}[=:][ ]{{0,8}}(?P<m>-?{_NUM})(?![0-9])"
)
_PAIRED_SD_RE = re.compile(
    rf"{_LB}(?P<k>SD|sd|S\.D\.|Std\.?|std\.?|SS|ss|S\.S\.)(?P<sub>_[A-Za-zÇĞİÖŞÜçğıöşü0-9]+)?"
    rf"[ ]{{0,2}}[=:][ ]{{0,8}}(?P<sd>-?{_NUM})(?![0-9])"
)
_PM_PAIR_RE = re.compile(rf"(?P<m>-?{_NUM})[ ]{{0,6}}±[ ]{{0,6}}(?P<sd>{_NUM})(?![0-9])")
_ARROW_MEAN_RE = re.compile(
    rf"{_LB}(?:M|Mean|Ort\.?|Ortalama)[ ]{{0,2}}[=:][ ]{{0,8}}(?P<m1>-?{_NUM})"
    rf"[ ]{{0,2}}(?:->|→|to)[ ]{{0,8}}(?P<m2>-?{_NUM})(?![0-9])"
)
_ARROW_SD_RE = re.compile(
    rf"{_LB}(?:SD|SS|Std\.?)[ ]{{0,2}}[=:][ ]{{0,8}}(?P<sd1>{_NUM})"
    rf"[ ]{{0,2}}(?:->|→|to)[ ]{{0,8}}(?P<sd2>{_NUM})(?![0-9])"
)


def _parse_int(token: str, lang: str) -> int | None:
    parsed = parse_number(token.rstrip(".,"), lang=lang, integer_context=True)
    if parsed is None or parsed.decimals != 0 or parsed.value <= 0:
        return None
    return int(parsed.value)


def _nearest(matches: Sequence[re.Match[str]], pos: int, max_dist: int) -> re.Match[str] | None:
    best: re.Match[str] | None = None
    best_d = max_dist + 1
    for m in matches:
        dist = abs(m.start() - pos)
        if dist < best_d:
            best, best_d = m, dist
    return best


def _scan_grim(
    nt: str,
    *,
    lang: str,
    rounding: str,
    items: int,
    items_asserted: bool,
    run_grim: bool,
    run_grimmer: bool,
    doc: str | None,
    lines: _LineIndex,
) -> tuple[list[dict[str, Any]], int, int]:
    findings: list[dict[str, Any]] = []
    grim_n = grimmer_n = 0
    fail_sev: Severity = SEVERITY_ERROR if items_asserted else SEVERITY_WARNING
    for p_start, p_end in _paragraph_spans(nt):
        para = nt[p_start:p_end]
        means = list(_MEAN_RE.finditer(para))
        if not means:
            continue
        sds = [m for m in _SD_RE.finditer(para) if lang == "tr" or m.group("k").upper() != "SS"]
        sds = [m for m in sds if not m.group("k").upper().startswith("S.S") or lang == "tr"]
        ns = list(_SMALL_N_RE.finditer(para))
        for mm in means:
            l_start = para.rfind("\n", 0, mm.start()) + 1
            l_end = para.find("\n", mm.end())
            if l_end == -1:
                l_end = len(para)
            row_text = para[l_start:l_end]
            in_pipe_row = "|" in row_text and (
                row_text.lstrip().startswith("|") or row_text.count("|") >= 2
            )
            cand_ns = [m for m in ns if l_start <= m.start() < l_end] if in_pipe_row else ns
            cand_sds = [m for m in sds if l_start <= m.start() < l_end] if in_pipe_row else sds
            n_match = _nearest(cand_ns, mm.start(), 160)
            if n_match is None:
                continue
            n_val = _parse_int(n_match.group("n"), lang)
            mean_num = parse_number(mm.group("m"), lang=lang)
            if n_val is None or mean_num is None or mean_num.decimals == 0:
                continue
            line = lines.line_of(p_start + mm.start())
            excerpt = _excerpt(para, max(0, mm.start() - 20), mm.end() + 40)
            after = para[mm.end() : mm.end() + 40]
            before_lo = max(l_start, mm.start() - 60) if in_pipe_row else max(0, mm.start() - 60)
            before = para[before_lo : mm.start()].casefold()
            if _CONTINUOUS_AFTER_RE.search(after) or _CONTINUOUS_BEFORE_RE.search(before):
                findings.append(
                    make_finding(
                        "GRIM_NOT_APPLICABLE",
                        SEVERITY_INFO,
                        "grim",
                        f"Mean of a continuous measure; GRIM not applicable: {excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details={"reason": "continuous_measure"},
                    )
                )
                continue
            if run_grim:
                grim_n += 1
                g = grim_check(mean_num.value, n_val, items=items, rounding=rounding)
                if g["status"] == "not_applicable":
                    findings.append(
                        make_finding(
                            "GRIM_NOT_APPLICABLE",
                            SEVERITY_INFO,
                            "grim",
                            f"GRIM not applicable (n*items={g['granularity']} >= "
                            f"10^{g['decimals']}): {excerpt}",
                            doc=doc,
                            line=line,
                            excerpt=excerpt,
                            details=g,
                        )
                    )
                elif g["status"] == "inconsistent":
                    findings.append(
                        make_finding(
                            "GRIM_INCONSISTENT",
                            fail_sev,
                            "grim",
                            f"GRIM: mean {g['mean']} impossible for n={n_val}, items={items}: "
                            f"{excerpt}",
                            doc=doc,
                            line=line,
                            excerpt=excerpt,
                            details={**g, "integer_data_asserted": items_asserted},
                        )
                    )
                    continue
            if not run_grimmer:
                continue
            sd_match = _nearest(cand_sds, mm.end(), 90)
            if sd_match is None:
                continue
            sd_num = parse_number(sd_match.group("sd"), lang=lang)
            if sd_num is None:
                continue
            if sd_num.value < 0:
                findings.append(
                    make_finding(
                        "IMPOSSIBLE_STAT",
                        SEVERITY_ERROR,
                        "grimmer",
                        f"Negative standard deviation reported: {excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details={"reason": "negative SD", "sd": _dec_str(sd_num.value)},
                    )
                )
                continue
            grimmer_n += 1
            gm = grimmer_check(
                mean_num.value, sd_num.value, n_val, items=items, rounding=rounding
            )
            gm_details = {k: v for k, v in gm.items() if k != "grim"}
            if gm["status"] == "inconsistent":
                findings.append(
                    make_finding(
                        "GRIMMER_INCONSISTENT",
                        fail_sev,
                        "grimmer",
                        f"A-GRIMMER: SD {gm['sd']} impossible for n={n_val}, mean {gm['mean']}: "
                        f"{excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details={**gm_details, "integer_data_asserted": items_asserted},
                    )
                )
            elif gm["status"] == "population_sd_suspected":
                findings.append(
                    make_finding(
                        "GRIMMER_POPULATION_SD_SUSPECTED",
                        SEVERITY_WARNING,
                        "grimmer",
                        f"A-GRIMMER: SD {gm['sd']} only possible as population SD (ddof=0): "
                        f"{excerpt}",
                        doc=doc,
                        line=line,
                        excerpt=excerpt,
                        details=gm_details,
                    )
                )
    return findings, grim_n, grimmer_n


# ---------------------------------------------------------------------------
# Markdown pipe tables & sample-size consistency
# ---------------------------------------------------------------------------


@dataclass
class PipeTable:
    """Parsed Markdown pipe table with nearby caption/note context."""

    start_line: int
    headers: list[str]
    rows: list[list[str]]
    context: str
    context_before: str = ""
    context_after: str = ""


def _is_separator_row(line: str) -> bool:
    s = line.strip()
    if "-" not in s or "---" not in s.replace(":", "").replace(" ", "") and "--" not in s:
        return False
    return bool(s) and all(ch in "|:- " for ch in s) and ("|" in s or s.count("-") >= 3)


def _split_cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.replace("\\|", "|").strip() for c in re.split(r"(?<!\\)\|", s)]


def parse_pipe_tables(text: str) -> list[PipeTable]:
    """Parse GitHub-flavored Markdown pipe tables (header + separator + body rows)."""
    lines = text.split("\n")
    tables: list[PipeTable] = []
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
                PipeTable(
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


_TOTAL_LABEL_RE = re.compile(
    r"^(?:grand total|genel toplam|total|toplam|overall|sum|all|tümü|tüm|toplam \(n\))\b"
)
_SUBTOTAL_RE = re.compile(r"subtotal|sub-total|ara toplam")
_MULTI_SELECT_RE = re.compile(
    r"check all that apply|select all that apply|all that apply|multiple (?:responses?|"
    r"selections?|choices?|answers?)|multi[- ]?select|more than one (?:option|answer|response)|"
    r"birden (?:fazla|çok) (?:seçenek|yanıt|cevap|seçim)|çoklu (?:seçim|yanıt|cevap)|"
    r"(?:may|do|does) not (?:sum|add up) to 100|toplam(?:ı)? 100'?(?:ü|e)? (?:eşit değil|vermez)"
)
_METRIC_COL_RE = re.compile(
    r"accuracy|precision|recall|\bf1\b|f-1|f[- ]?score|f[- ]?measure|\bauc\b|\broc\b|"
    r"sensitivity|specificity|doğruluk|kesinlik|duyarlılık|özgüllük|\banma\b|kappa|\bmap\b|"
    r"bleu|rouge|\biou\b|dice|error rate|hata oranı|\bppv\b|\bnpv\b|macro|micro"
)
_PCT_COL_RE = re.compile(r"%|percent|yüzde|\bpct\b")
_COUNT_COL_RE = re.compile(
    r"^(?:n|f)$|frequency|frekans|count|sayı|adet|number of|katılımcı|participants?|"
    r"respondents?|cases|vaka|kişi|öğrenci|students?|^n\b|\(n\)"
)
_NONADDITIVE_COL_RE = re.compile(
    r"\bmean\b|\bm\b|\bort|average|\bsd\b|\bss\b|std|median|medyan|\bmin\b|\bmax\b|range|"
    r"aralık|\bage\b|yaş|\byear\b|\byıl|\bp\b|\bt\b|\br\b|χ|chi|\bci\b|\bga\b|\bor\b|\brr\b|"
    r"\bhr\b|β|beta|\bse\b|\bdf\b|score|puan|\brate\b|oran|ratio|weight|ağırlık|\bid\b|rank|"
    r"sıra|\bno\b|item|madde|^#$|\bdays?\b|\bgün\b|\bweeks?\b|\bhafta\b|\bmonths?\b|\bay\b|"
    r"\bhours?\b|\bsaat\b|\bminutes?\b|\bdakika\b|\bsessions?\b|\boturum\b|\btrials?\b|"
    r"\bdeneme\b|\bduration\b|\bsüre\b|\blength\b|\buzunluk\b|\bwaves?\b|\bdalga\b|"
    r"\bgrade\b|\bsınıf\b|\blevel\b|\bdüzey\b"
)
_HEADER_N_RE = re.compile(r"(?<![A-Za-z0-9_])[nN] ?= ?(?P<n>[0-9][0-9.,]{0,12})")
_NPCT_CELL_RE = re.compile(
    r"^(?P<n>[0-9][0-9.,]{0,15}) ?\( ?%? ?(?P<pct>[0-9][0-9.,]{0,15}|[.,][0-9]{1,12}) ?%? ?\)$"
)
_PCT_CELL_RE = re.compile(r"^%? ?(?P<v>[0-9][0-9.,]{0,15}|[.,][0-9]{1,12}) ?%?$")
_INT_CELL_RE = re.compile(r"^[0-9][0-9.,]{0,20}$")


def _clean_cell(cell: str) -> str:
    return " ".join(cell.replace("*", " ").replace("_", " ").replace("`", " ").split())


@dataclass
class _ColInfo:
    kind: str  # "label" | "metric" | "count" | "pct" | "npct" | "other"
    header: str
    explicit_count: bool = False


def _classify_columns(table: PipeTable, data_rows: list[list[str]], lang: str) -> list[_ColInfo]:
    infos: list[_ColInfo] = []
    for j, raw_h in enumerate(table.headers):
        h = _clean_cell(raw_h)
        hf = h.casefold()
        cells = [_clean_cell(r[j]) for r in data_rows if j < len(r) and _clean_cell(r[j])]
        if j == 0 and not all(_INT_CELL_RE.match(c) for c in cells or ["x"]):
            infos.append(_ColInfo("label", h))
            continue
        if _METRIC_COL_RE.search(hf):
            infos.append(_ColInfo("metric", h))
            continue
        if cells and sum(1 for c in cells if _NPCT_CELL_RE.match(c)) >= max(1, len(cells) // 2 + 1):
            infos.append(_ColInfo("npct", h, explicit_count=True))
            continue
        if _PCT_COL_RE.search(hf):
            infos.append(_ColInfo("pct", h))
            continue
        h_wo_n = _HEADER_N_RE.sub("", h).strip(" ()").casefold()
        is_count_header = bool(_COUNT_COL_RE.search(hf)) or h.strip() in {"n", "N", "f"}
        has_header_n = bool(_HEADER_N_RE.search(h))
        nonadd = bool(_NONADDITIVE_COL_RE.search(h_wo_n)) or h.strip() == "F"
        all_int = bool(cells) and all(
            _INT_CELL_RE.match(c)
            and (p := parse_number(c, lang=lang, integer_context=True)) is not None
            and p.decimals == 0
            for c in cells
        )
        if is_count_header:
            infos.append(_ColInfo("count", h, explicit_count=True))
        elif all_int and not nonadd and has_header_n:
            infos.append(_ColInfo("count", h, explicit_count=True))
        elif all_int and not nonadd and h_wo_n != "":
            infos.append(_ColInfo("count", h, explicit_count=False))
        else:
            infos.append(_ColInfo("other", h))
    return infos


def _cell_count(cell: str, kind: str, lang: str) -> int | None:
    c = _clean_cell(cell)
    if kind == "npct":
        m = _NPCT_CELL_RE.match(c)
        if not m:
            return None
        c = m.group("n")
    if not _INT_CELL_RE.match(c):
        return None
    p = parse_number(c, lang=lang, integer_context=True)
    if p is None or p.decimals != 0:
        return None
    return int(p.value)


def _cell_pct(cell: str, kind: str, lang: str) -> ParsedNumber | None:
    c = _clean_cell(cell)
    if kind == "npct":
        m = _NPCT_CELL_RE.match(c)
        if not m:
            return None
        return parse_number(m.group("pct"), lang=lang)
    m2 = _PCT_CELL_RE.match(c)
    if not m2:
        return None
    return parse_number(m2.group("v"), lang=lang)


def _pct_matches(n: int, denom: int, pct: ParsedNumber) -> bool:
    if denom <= 0:
        return False
    with localcontext() as ctx:
        ctx.prec = 50
        exact = Decimal(100) * Decimal(n) / Decimal(denom)
        return abs(exact - pct.value) <= pct.half_ulp + _DEC_TOL


def check_table(
    table: PipeTable,
    *,
    lang: str = "en",
    doc: str | None = None,
    line_offset: int = 0,
) -> list[dict[str, Any]]:
    """Run total / pct-count / pct-sum / subgroup checks on one parsed pipe table."""
    findings: list[dict[str, Any]] = []
    line = table.start_line + line_offset
    ctx_hdr = (table.context + " " + " ".join(table.headers)).casefold()
    multi_select = bool(_MULTI_SELECT_RE.search(ctx_hdr))
    total_idx: int | None = None
    has_subtotal = False
    for idx, row in enumerate(table.rows):
        label = _clean_cell(row[0]).casefold() if row else ""
        if _SUBTOTAL_RE.search(label):
            has_subtotal = True
        elif total_idx is None and _TOTAL_LABEL_RE.match(label):
            total_idx = idx
    data_rows = table.rows[:total_idx] if total_idx is not None else list(table.rows)
    data_rows = [r for r in data_rows if any(_clean_cell(c) for c in r[1:])]
    if not data_rows:
        return findings
    cols = _classify_columns(table, data_rows, lang)
    total_row = table.rows[total_idx] if total_idx is not None else None
    excerpt_hdr = _excerpt(" | ".join(table.headers), 0, 10_000)

    # --- column totals (TABLE_TOTAL_MISMATCH) ---------------------------------------------
    col_totals: dict[int, int] = {}
    if total_row is not None and not multi_select and not has_subtotal:
        for j, info in enumerate(cols):
            if info.kind not in {"count", "npct"} or j >= len(total_row):
                continue
            tot = _cell_count(total_row[j], info.kind, lang)
            vals = [_cell_count(r[j], info.kind, lang) for r in data_rows]
            if tot is None or any(v is None for v in vals):
                continue
            col_totals[j] = tot
            s = sum(v for v in vals if v is not None)
            if s != tot:
                col_sev: Severity = SEVERITY_ERROR if info.explicit_count else SEVERITY_WARNING
                findings.append(
                    make_finding(
                        "TABLE_TOTAL_MISMATCH",
                        col_sev,
                        "sums",
                        f"Column '{info.header}' sums to {s} but the total row reports {tot} "
                        f"(table at line {line}).",
                        doc=doc,
                        line=line,
                        excerpt=excerpt_hdr,
                        details={
                            "axis": "column",
                            "column": info.header,
                            "sum": s,
                            "total": tot,
                            "inferred_column": not info.explicit_count,
                        },
                    )
                )
    elif total_row is not None:
        for j, info in enumerate(cols):
            if info.kind in {"count", "npct"} and j < len(total_row):
                tot = _cell_count(total_row[j], info.kind, lang)
                if tot is not None:
                    col_totals[j] = tot

    # --- row totals ------------------------------------------------------------------------
    last = len(cols) - 1
    row_totals: dict[int, int] = {}
    if (
        last >= 2
        and _TOTAL_LABEL_RE.match(_HEADER_N_RE.sub("", _clean_cell(table.headers[last])).casefold())
        and cols[last].kind in {"count", "npct", "other"}
        and not multi_select
    ):
        part_cols = [j for j in range(1, last) if cols[j].kind in {"count", "npct"}]
        if len(part_cols) >= 2:
            last_kind = "npct" if cols[last].kind == "npct" else "count"
            row_explicit = cols[last].explicit_count or all(
                cols[j].explicit_count for j in part_cols
            )
            row_sev: Severity = SEVERITY_ERROR if row_explicit else SEVERITY_WARNING
            for ridx, row in enumerate(data_rows):
                tot = _cell_count(row[last], last_kind, lang)
                vals = [_cell_count(row[j], cols[j].kind, lang) for j in part_cols]
                if tot is None or any(v is None for v in vals):
                    continue
                row_totals[ridx] = tot
                s = sum(v for v in vals if v is not None)
                if s != tot:
                    label = _clean_cell(row[0])
                    findings.append(
                        make_finding(
                            "TABLE_TOTAL_MISMATCH",
                            row_sev,
                            "sums",
                            f"Row '{label}' sums to {s} but its total column reports {tot} "
                            f"(table at line {line}).",
                            doc=doc,
                            line=line,
                            excerpt=excerpt_hdr,
                            details={
                                "axis": "row",
                                "row": label,
                                "sum": s,
                                "total": tot,
                                "inferred_column": not row_explicit,
                            },
                        )
                    )

    # --- pct-count (TABLE_PCT_COUNT_MISMATCH) ----------------------------------------------
    ctx_ns = {
        _parse_int(m.group("n"), lang)
        for m in _BIG_N_RE.finditer(table.context)
    } - {None}
    pairs: list[tuple[int, int | None, str]] = []  # (count_col, pct_col or None for npct, header)
    for j, info in enumerate(cols):
        if info.kind == "npct":
            pairs.append((j, None, info.header))
        elif info.kind == "count" and j + 1 < len(cols) and cols[j + 1].kind == "pct":
            pairs.append((j, j + 1, info.header))
    row_basis_used = False
    if pairs:
        n_npct_cols = len(pairs)
        col_mismatch: list[dict[str, Any]] = []
        col_checked = 0
        row_mismatch: list[dict[str, Any]] = []
        row_checked = 0
        for cj, pj, header in pairs:
            hdr_n = None
            hm = _HEADER_N_RE.search(_clean_cell(table.headers[cj]))
            if hm:
                hdr_n = _parse_int(hm.group("n"), lang)
            denom = hdr_n or col_totals.get(cj)
            if denom is None and n_npct_cols == 1 and len(ctx_ns) == 1:
                denom = next(iter(ctx_ns))
            for ridx, row in enumerate(data_rows):
                n_val = _cell_count(row[cj], cols[cj].kind, lang)
                pct = (
                    _cell_pct(row[cj], "npct", lang)
                    if pj is None
                    else _cell_pct(row[pj], "pct", lang)
                )
                if n_val is None or pct is None:
                    continue
                label = _clean_cell(row[0])
                if denom is not None:
                    col_checked += 1
                    if not _pct_matches(n_val, denom, pct):
                        col_mismatch.append(
                            {"row": label, "column": header, "n": n_val, "N": denom,
                             "pct": _dec_str(pct.value)}
                        )
                rt = row_totals.get(ridx)
                if rt is not None:
                    row_checked += 1
                    if not _pct_matches(n_val, rt, pct):
                        row_mismatch.append(
                            {"row": label, "column": header, "n": n_val, "N": rt,
                             "pct": _dec_str(pct.value)}
                        )
        candidates: list[tuple[str, list[dict[str, Any]], int]] = []
        if col_checked:
            candidates.append(("column", col_mismatch, col_checked))
        if row_checked:
            candidates.append(("row", row_mismatch, row_checked))
        if candidates:
            basis, mism, _checked = min(
                candidates, key=lambda c: (len(c[1]) / c[2], len(c[1]))
            )
            row_basis_used = basis == "row"
            for mm in mism:
                findings.append(
                    make_finding(
                        "TABLE_PCT_COUNT_MISMATCH",
                        SEVERITY_ERROR,
                        "sums",
                        f"'{mm['row']}' / '{mm['column']}': {mm['pct']}% != 100*{mm['n']}/"
                        f"{mm['N']} (table at line {line}).",
                        doc=doc,
                        line=line,
                        excerpt=excerpt_hdr,
                        details={**mm, "basis": basis},
                    )
                )

    # --- pct-sum (PCT_SUM_OUT_OF_TOLERANCE) ------------------------------------------------
    if not multi_select and not row_basis_used:
        for j, info in enumerate(cols):
            if info.kind not in {"pct", "npct"}:
                continue
            pcts = [_cell_pct(r[j], info.kind, lang) for r in data_rows]
            if len(pcts) < 2 or any(p is None for p in pcts):
                continue
            pct_vals = [p for p in pcts if p is not None]
            with localcontext() as ctx:
                ctx.prec = 50
                pct_sum = sum((p.value for p in pct_vals), Decimal(0))
                tol = sum((p.half_ulp for p in pct_vals), Decimal(0)) + _DEC_TOL
            if total_row is None and not (Decimal(95) <= pct_sum <= Decimal(105)):
                continue
            if abs(pct_sum - Decimal(100)) > tol:
                findings.append(
                    make_finding(
                        "PCT_SUM_OUT_OF_TOLERANCE",
                        SEVERITY_WARNING,
                        "sums",
                        f"Percentages in column '{info.header}' sum to {_dec_str(pct_sum)} "
                        f"(100 +/- {_dec_str(tol.normalize())}) (table at line {line}).",
                        doc=doc,
                        line=line,
                        excerpt=excerpt_hdr,
                        details={"column": info.header, "sum": _dec_str(pct_sum),
                                 "tolerance": _dec_str(tol)},
                    )
                )

    # --- subgroup n in headers -------------------------------------------------------------
    sub_ns: list[int] = []
    total_n: int | None = None
    for j, raw_h in enumerate(table.headers):
        h = _clean_cell(raw_h)
        m = _HEADER_N_RE.search(h)
        if not m:
            continue
        val = _parse_int(m.group("n"), lang)
        if val is None:
            continue
        if _TOTAL_LABEL_RE.match(h.casefold()) or (j == last and "N" in m.group(0)):
            total_n = val
        else:
            sub_ns.append(val)
    if total_n is None and len(ctx_ns) == 1:
        total_n = next(iter(ctx_ns))
    if total_n is not None and len(sub_ns) >= 2:
        findings.extend(
            _subgroup_findings(sub_ns, total_n, doc=doc, line=line, excerpt=excerpt_hdr)
        )
    return findings


def _subgroup_findings(
    sub_ns: list[int],
    total_n: int,
    *,
    doc: str | None,
    line: int | None,
    excerpt: str,
) -> list[dict[str, Any]]:
    s = sum(sub_ns)
    if s > total_n:
        return [
            make_finding(
                "SUBGROUP_SUM_EXCEEDS_N",
                SEVERITY_WARNING,
                "sums",
                f"Subgroup sizes {sub_ns} sum to {s} > N = {total_n}.",
                doc=doc,
                line=line,
                excerpt=excerpt,
                details={"subgroups": sub_ns, "sum": s, "N": total_n},
            )
        ]
    if s < total_n:
        return [
            make_finding(
                "SUBGROUP_SUM_UNDER_N",
                SEVERITY_INFO,
                "sums",
                f"Subgroup sizes {sub_ns} sum to {s} < N = {total_n}.",
                doc=doc,
                line=line,
                excerpt=excerpt,
                details={"subgroups": sub_ns, "sum": s, "N": total_n},
            )
        ]
    return []


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])[ \n]+(?=[A-ZÇĞİÖŞÜ(])")


def _scan_paragraph_sizes(
    nt: str,
    results: list[StatResult],
    *,
    lang: str,
    run_sums: bool,
    run_df: bool,
    doc: str | None,
    lines: _LineIndex,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for p_start, p_end in _paragraph_spans(nt):
        para = nt[p_start:p_end]
        if "|" in para and any(_is_separator_row(ln) for ln in para.split("\n")):
            continue  # tables are handled by check_table
        big = {_parse_int(m.group("n"), lang) for m in _BIG_N_RE.finditer(para)} - {None}
        for r in results:
            if p_start <= r.start < p_end and r.n_total:
                big.add(r.n_total)
        if len(big) != 1:
            continue
        total_n = next(iter(big))
        if total_n is None:
            raise RuntimeError("Unexpected None sample size after filtering.")
        if run_sums:
            pos = 0
            for sent in _SENTENCE_SPLIT_RE.split(para):
                offset = para.find(sent, pos)
                pos = max(pos, offset)
                subs = [
                    v for m in _LITTLE_N_RE.finditer(sent)
                    if (v := _parse_int(m.group("n"), lang)) is not None
                ]
                if len(subs) >= 2:
                    findings.extend(
                        _subgroup_findings(
                            subs,
                            total_n,
                            doc=doc,
                            line=lines.line_of(p_start + max(0, offset)),
                            excerpt=_excerpt(sent, 0, len(sent)),
                        )
                    )
        if run_df:
            for r in results:
                if not (p_start <= r.start < p_end) or r.test in {"chi2", "Q", "z"}:
                    continue
                df_main = r.df2 if r.test == "F" else r.df1
                if df_main is None or df_main.value <= Decimal(total_n - 1):
                    continue
                cues = _cues(_REPEATED_CUES_RE, para, r.start - p_start, r.end - p_start)
                excerpt = _excerpt(r.raw, 0, len(r.raw))
                findings.append(
                    make_finding(
                        "DF_EXCEEDS_N_ADVISORY",
                        SEVERITY_INFO if cues else SEVERITY_WARNING,
                        "df",
                        f"df = {_dec_str(df_main.value)} exceeds N - 1 = {total_n - 1}"
                        + (f" (suppressed: {', '.join(cues)})" if cues else "")
                        + f": {excerpt}",
                        doc=doc,
                        line=lines.line_of(r.start),
                        excerpt=excerpt,
                        details={"df": _dec_str(df_main.value), "N": total_n,
                                 "suppressed": bool(cues), "context_cues": cues},
                    )
                )
    return findings


# ---------------------------------------------------------------------------
# Document-level audit
# ---------------------------------------------------------------------------


def _resolve_checks(checks: Iterable[str] | None) -> list[str]:
    if checks is None:
        return list(VALID_CHECKS)
    out: list[str] = []
    for item in checks:
        for tok in str(item).split(","):
            t = tok.strip()
            if not t:
                continue
            if t not in VALID_CHECKS:
                raise ValueError(f"Unknown check {t!r}; valid: {', '.join(VALID_CHECKS)}")
            if t not in out:
                out.append(t)
    return out or list(VALID_CHECKS)


def _extract_paired_mean_sd_pairs(
    para: str,
    *,
    lang: str,
) -> tuple[list[tuple[int, ParsedNumber, ParsedNumber]], bool]:
    """Extract ordered ``(pos, mean, sd)`` pairs and whether paired syntax was explicit."""
    am = _ARROW_MEAN_RE.search(para)
    asd = _ARROW_SD_RE.search(para)
    if am and asd:
        m1 = parse_number(am.group("m1"), lang=lang)
        m2 = parse_number(am.group("m2"), lang=lang)
        s1 = parse_number(asd.group("sd1"), lang=lang)
        s2 = parse_number(asd.group("sd2"), lang=lang)
        if m1 and m2 and s1 and s2 and s1.value > 0 and s2.value > 0:
            return [(am.start(), m1, s1), (am.end(), m2, s2)], True

    pm_pairs: list[tuple[int, ParsedNumber, ParsedNumber]] = []
    for m in _PM_PAIR_RE.finditer(para):
        mv = parse_number(m.group("m"), lang=lang)
        sv = parse_number(m.group("sd"), lang=lang)
        if mv and sv and sv.value > 0:
            pm_pairs.append((m.start(), mv, sv))
    if len(pm_pairs) >= 2:
        return pm_pairs, False

    means = list(_PAIRED_MEAN_RE.finditer(para))
    sds = [
        m
        for m in _PAIRED_SD_RE.finditer(para)
        if (lang == "tr" or m.group("k").upper() != "SS")
        and (lang == "tr" or not m.group("k").upper().startswith("S.S"))
    ]
    used_sds: set[int] = set()
    pairs: list[tuple[int, ParsedNumber, ParsedNumber]] = []
    all_subscripted = True
    for mm in means:
        mv = parse_number(mm.group("m"), lang=lang)
        if mv is None:
            continue
        best_idx: int | None = None
        best_dist = 65
        for idx, sm in enumerate(sds):
            if idx in used_sds:
                continue
            dist = abs(sm.start() - mm.end())
            if dist < best_dist:
                best_idx, best_dist = idx, dist
        if best_idx is None:
            continue
        sm_match = sds[best_idx]
        sv = parse_number(sm_match.group("sd"), lang=lang)
        if sv is None or sv.value <= 0:
            continue
        used_sds.add(best_idx)
        if not (mm.group("sub") and sm_match.group("sub")):
            all_subscripted = False
        pairs.append((mm.start(), mv, sv))
    is_explicit = len(pairs) == 2 and all_subscripted
    return pairs, is_explicit


def _scan_paired_t_triangle(
    nt: str,
    results: list[StatResult],
    *,
    lang: str,
    doc: str | None,
    lines: _LineIndex,
) -> list[dict[str, Any]]:
    """Check Cauchy-Schwarz triangle inequality for strict paired/pre-post t-tests."""
    findings: list[dict[str, Any]] = []
    for p_start, p_end in _paragraph_spans(nt):
        para = nt[p_start:p_end]
        para_low = para.casefold()
        if not _STRICT_PAIRED_CUES_RE.search(para_low):
            continue
        if _PAIRED_EXCLUDE_CUES_RE.search(para_low):
            continue
        if len(list(_LITTLE_N_RE.finditer(para))) >= 2:
            continue
        t_results = [
            r
            for r in results
            if p_start <= r.start < p_end
            and r.test == "t"
            and r.stat_op == "="
            and r.stat.value != 0
        ]
        if not t_results:
            continue
        pairs, is_explicit = _extract_paired_mean_sd_pairs(para, lang=lang)
        if len(pairs) < 2:
            continue
        big_ns = {_parse_int(m.group("n"), lang) for m in _BIG_N_RE.finditer(para)} - {None}
        unambiguous = is_explicit and len(pairs) == 2 and len(t_results) == 1
        sev: Severity = SEVERITY_ERROR if unambiguous else SEVERITY_WARNING
        for res in t_results:
            # Always prefer exact paired-t pair count df1 + 1 over paragraph total N (attrition!).
            if res.df1 is not None and res.df1.decimals == 0 and int(res.df1.value) >= 1:
                n_val: int | None = int(res.df1.value) + 1
            elif len(big_ns) == 1:
                n_val = next(iter(big_ns))
            else:
                continue
            if n_val is None or n_val < 2:
                continue
            rel_pos = res.start - p_start
            before_pairs = [p for p in pairs if p[0] < rel_pos]
            chosen = before_pairs[-2:] if len(before_pairs) >= 2 else pairs[:2]
            _, m1_n, sd1_n = chosen[0]
            _, m2_n, sd2_n = chosen[1]

            m1, e_m1 = float(m1_n.value), float(m1_n.half_ulp)
            m2, e_m2 = float(m2_n.value), float(m2_n.half_ulp)
            sd1, e_sd1 = float(sd1_n.value), float(sd1_n.half_ulp)
            sd2, e_sd2 = float(sd2_n.value), float(sd2_n.half_ulp)
            t_abs, e_t = abs(float(res.stat.value)), float(res.stat.half_ulp)
            if t_abs <= 0 or sd1 <= 0 or sd2 <= 0:
                continue

            sqrt_n = math.sqrt(n_val)
            sd_diff_point = abs(m2 - m1) * sqrt_n / t_abs
            r_implied = (sd1 * sd1 + sd2 * sd2 - sd_diff_point * sd_diff_point) / (2.0 * sd1 * sd2)

            diff_min = max(0.0, abs(m2 - m1) - (e_m1 + e_m2))
            diff_max = abs(m2 - m1) + (e_m1 + e_m2)
            t_lo = max(1e-12, t_abs - e_t)
            t_hi = t_abs + e_t
            sd_diff_min = diff_min * sqrt_n / t_hi
            sd_diff_max = diff_max * sqrt_n / t_lo
            sum_sd_max = (sd1 + e_sd1) + (sd2 + e_sd2)
            diff_sd_min = max(0.0, abs(sd1 - sd2) - (e_sd1 + e_sd2))

            if sd_diff_min > sum_sd_max + 1e-9 or sd_diff_max < diff_sd_min - 1e-9:
                excerpt = _excerpt(res.raw, 0, len(res.raw))
                findings.append(
                    make_finding(
                        "PAIRED_T_IMPOSSIBLE_CORRELATION",
                        sev,
                        "statcheck",
                        f"Paired t-test implies impossible pre-post correlation r={r_implied:.3f} "
                        f"(SD_diff = {sd_diff_point:.3f} outside "
                        f"[{abs(sd1 - sd2):.3f}, {sd1 + sd2:.3f}] for N = {n_val}): {excerpt}",
                        doc=doc,
                        line=lines.line_of(res.start),
                        excerpt=excerpt,
                        details={
                            "N": n_val,
                            "mean_pre": m1,
                            "mean_post": m2,
                            "sd_pre": sd1,
                            "sd_post": sd2,
                            "t_abs": t_abs,
                            "sd_diff_implied": _safe_float(sd_diff_point),
                            "sd_pre_plus_post": _safe_float(sd1 + sd2),
                            "r_implied": _safe_float(r_implied),
                            "extraction_mode": "explicit" if unambiguous else "heuristic",
                        },
                    )
                )
    return findings


def _validate_scale_bounds(
    scale_min: float | Decimal | None,
    scale_max: float | Decimal | None,
) -> tuple[Decimal | None, Decimal | None]:
    if (scale_min is None) != (scale_max is None):
        raise ValueError("Both scale_min and scale_max must be provided together.")
    if scale_min is None or scale_max is None:
        return None, None
    lo = _to_decimal(scale_min)
    hi = _to_decimal(scale_max)
    if lo >= hi:
        raise ValueError("scale_min must be strictly less than scale_max.")
    return lo, hi


def audit_text(
    text: str,
    *,
    doc: str | None = None,
    lang: str = "auto",
    alpha: float = 0.05,
    rounding: str = "up_or_down",
    items: int = 1,
    items_asserted: bool = False,
    checks: Iterable[str] | None = None,
    scale_min: float | Decimal | None = None,
    scale_max: float | Decimal | None = None,
    binary_asserted: bool = False,
    allow_inferred_sprite: bool | None = None,
    exact_sprite: bool = False,
    allow_low_k_z_curve: bool | None = None,
) -> dict[str, Any]:
    """Audit one document's text; returns findings, per-result records and counters."""
    if not isinstance(text, str):
        raise ValueError("text must be a str.")
    if lang not in VALID_LANGS:
        raise ValueError(f"lang must be one of {VALID_LANGS}")
    if not (isinstance(alpha, (int, float)) and math.isfinite(alpha) and 0.0 < alpha < 1.0):
        raise ValueError("alpha must be finite and within (0, 1).")
    _validate_rounding(rounding)
    if isinstance(items, bool) or not isinstance(items, int) or items < 1:
        raise ValueError("items must be an integer >= 1.")
    lo_bound, hi_bound = _validate_scale_bounds(scale_min, scale_max)
    active = _resolve_checks(checks)

    nt = normalize_text(text)
    resolved_lang = detect_lang(nt) if lang == "auto" else lang
    lines = _LineIndex(nt)
    findings: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []

    results = (
        extract_stat_results(nt, lang=resolved_lang)
        if (
            "statcheck" in active
            or "df" in active
            or "sums" in active
            or "group_t" in active
            or "group_f" in active
            or "z_curve" in active
        )
        else []
    )
    if "statcheck" in active:
        for res in results:
            line = lines.line_of(res.start)
            rec, fnds = evaluate_stat_result(res, text=nt, alpha=float(alpha), doc=doc, line=line)
            records.append(rec)
            findings.extend(fnds)
        findings.extend(
            _scan_paired_t_triangle(nt, results, lang=resolved_lang, doc=doc, lines=lines)
        )

    grim_n = grimmer_n = 0
    if "grim" in active or "grimmer" in active:
        g_f, grim_n, grimmer_n = _scan_grim(
            nt,
            lang=resolved_lang,
            rounding=rounding,
            items=items,
            items_asserted=items_asserted,
            run_grim="grim" in active,
            run_grimmer="grimmer" in active,
            doc=doc,
            lines=lines,
        )
        findings.extend(g_f)

    tables: list[PipeTable] = []
    if (
        "sums" in active
        or "anchor" in active
        or "duplicate_stats" in active
        or "port" in active
        or "carlisle_stouffer" in active
        or "group_f" in active
        or "regression_table" in active
        or "contingency_2x2" in active
    ):
        tables = parse_pipe_tables(nt)
    if "sums" in active:
        for tbl in tables:
            findings.extend(check_table(tbl, lang=resolved_lang, doc=doc))
    if "sums" in active or "df" in active:
        findings.extend(
            _scan_paragraph_sizes(
                nt,
                results,
                lang=resolved_lang,
                run_sums="sums" in active,
                run_df="df" in active,
                doc=doc,
                lines=lines,
            )
        )

    debit_n = bd_n = group_t_n = anchor_n = tortured_n = dup_n = 0
    sprite_n = cs_n = port_n = 0
    group_f_n = reg_tbl_n = cont_2x2_n = z_curve_n = 0
    if "debit" in active:
        d_f, debit_n = scan_debit_text(
            nt,
            lang=resolved_lang,
            rounding=rounding,
            binary_asserted=binary_asserted,
            doc=doc,
        )
        findings.extend(d_f)
    if "bhatia_davis" in active:
        bd_f, bd_n = scan_bhatia_davis_text(
            nt,
            lang=resolved_lang,
            rounding=rounding,
            scale_min=lo_bound,
            scale_max=hi_bound,
            doc=doc,
        )
        findings.extend(bd_f)
    if "group_t" in active:
        gt_f, group_t_n = scan_group_t_text(nt, results, lang=resolved_lang, doc=doc)
        findings.extend(gt_f)
    if "group_f" in active:
        gf_f, group_f_n = scan_group_f_text(
            nt, results, lang=resolved_lang, doc=doc, tables=tables
        )
        findings.extend(gf_f)
    if "anchor" in active and tables:
        anc_f, anchor_n = scan_anchor_tables(tables, lang=resolved_lang, doc=doc)
        findings.extend(anc_f)
    if "tortured_phrases" in active:
        tp_f = scan_tortured_phrases(nt, doc=doc, already_normalized=True)
        tortured_n = len(tp_f)
        findings.extend(tp_f)
    if "duplicate_stats" in active and tables:
        dup_f = scan_duplicate_summary_tuples(nt, lang=resolved_lang, doc=doc, tables=tables)
        dup_n = len(dup_f)
        findings.extend(dup_f)
    if "sprite" in active:
        infer_sprite = (
            bool(allow_inferred_sprite)
            if allow_inferred_sprite is not None
            else (checks is not None and "sprite" in active)
        )
        sp_f, sprite_n = scan_sprite_text(
            nt,
            lang=resolved_lang,
            rounding=rounding,
            items=items,
            scale_min=lo_bound,
            scale_max=hi_bound,
            allow_inferred_bounds=infer_sprite,
            exact=exact_sprite,
            doc=doc,
        )
        findings.extend(sp_f)
    if "carlisle_stouffer" in active and tables:
        cs_f, cs_n = scan_carlisle_stouffer_tables(tables, lang=resolved_lang, doc=doc)
        findings.extend(cs_f)
    if "port" in active and tables:
        port_f, port_n = scan_port_tables(tables, lang=resolved_lang, doc=doc)
        findings.extend(port_f)
    if "regression_table" in active and tables:
        reg_f, reg_tbl_n = scan_regression_tables(
            tables, lang=resolved_lang, alpha=float(alpha), doc=doc
        )
        findings.extend(reg_f)
    if "contingency_2x2" in active and tables:
        c2_f, cont_2x2_n = scan_contingency_2x2_tables(tables, lang=resolved_lang, doc=doc)
        findings.extend(c2_f)
    if "z_curve" in active:
        explicit_zc = (
            bool(allow_low_k_z_curve)
            if allow_low_k_z_curve is not None
            else (checks is not None and "z_curve" in active)
        )
        zc_f, z_curve_n, _zc_meta = scan_z_curve_results(
            results,
            alpha=float(alpha),
            explicit_z_curve=explicit_zc,
            doc=doc,
        )
        findings.extend(zc_f)

    findings.sort(key=lambda f: (f.get("line") or 0, f["code"]))
    return {
        "doc": doc,
        "lang": resolved_lang,
        "checks": active,
        "findings": findings,
        "stat_results": records,
        "counters": {
            "statcheck_results": len(records),
            "statcheck_consistent": sum(1 for r in records if r.get("consistent")),
            "grim_checked": grim_n,
            "grimmer_checked": grimmer_n,
            "tables_checked": len(tables),
            "debit_checked": debit_n,
            "bhatia_davis_checked": bd_n,
            "group_t_checked": group_t_n,
            "group_f_checked": group_f_n,
            "anchor_checked": anchor_n,
            "tortured_phrases_found": tortured_n,
            "duplicate_stat_tuples_found": dup_n,
            "sprite_checked": sprite_n,
            "carlisle_stouffer_checked": cs_n,
            "port_checked": port_n,
            "regression_table_checked": reg_tbl_n,
            "contingency_2x2_checked": cont_2x2_n,
            "z_curve_checked": z_curve_n,
        },
    }


# ---------------------------------------------------------------------------
# Claim-vs-evidence numeric audit (activates dormant CG4_CLAIMS_AUDITED hook)
# ---------------------------------------------------------------------------

_CLAIM_KEY_RE = re.compile(
    rf"{_LB}(?P<key>p|t|F|r|z|Q|N|n|M|SD|SS|d|g|OR|RR|HR|R2|β|κ|kappa|η2|ηp2|ω2|χ2|chi2|Ort)"
    rf"(?:[ ]{{0,2}}\([^()\n]{{0,30}}\))?[ ]{{0,6}}(?P<op>{_OPS})[ ]{{0,8}}(?P<val>-?{_NUM})"
    rf"(?![0-9])"
)
_PCT_RE = re.compile(rf"(?:(?<![0-9.,])(?P<a>{_NUM}) ?%|%[ ]?(?P<b>{_NUM})(?![0-9]))")
_ANY_NUM_RE = re.compile(rf"(?<![0-9.,])-?{_NUM}(?![0-9])")
_ABS_KEYS = frozenset({"t", "z", "d", "g"})
_SIGNED_STRICT_KEYS = frozenset({"r", "β"})
_PROP_100X_KEYS = frozenset({"R2", "η2", "ηp2", "ω2", "prop"})
_STRUCT_KEY_MAP: dict[str, str] = {
    "n": "N", "N": "N", "sample_size": "N", "p": "p", "p_value": "p", "pvalue": "p",
    "mean": "M", "m": "M", "sd": "SD", "std": "SD", "r": "r", "percent": "%", "pct": "%",
    "percentage": "%", "t": "t", "f": "F", "chi2": "chi2", "z": "z", "d": "d",
    "cohens_d": "d", "kappa": "kappa", "r2": "R2", "R2": "R2", "r_squared": "R2",
    "eta2": "η2", "eta_squared": "η2", "eta_p2": "ηp2", "omega2": "ω2", "proportion": "prop",
}
_PCT_PROP_CTX_RE = re.compile(r"%|yüzde|percent|varyans|variance|\br\s*2\b|r²", re.IGNORECASE)


@dataclass(frozen=True)
class KeyedValue:
    """A number bound to a statistical key (e.g. ``p``, ``N``, ``%``) with its operator."""

    key: str
    op: str
    num: ParsedNumber

    def interval(self) -> tuple[Decimal | None, Decimal | None]:
        v = abs(self.num.value) if self.key in _ABS_KEYS else self.num.value
        eps = self.num.half_ulp
        if self.op == "=":
            return v - eps, v + eps
        if self.op in {"<", "≤", "<="}:
            return None, v
        return v, None


def _norm_key(key: str, lang: str) -> str:
    if key in {"n", "N"}:
        return "N"
    if key in {"Ort"}:
        return "M"
    if key == "SS":
        return "SD" if lang == "tr" else "SS"
    if key in {"χ2", "chi2"}:
        return "chi2"
    if key in {"κ", "kappa"}:
        return "kappa"
    return key


def extract_keyed_values(text: str, *, lang: str = "auto") -> list[KeyedValue]:
    """Extract keyed statistics and percentages (``45%`` and Turkish ``%45``)."""
    nt = normalize_text(text)
    resolved = detect_lang(nt) if lang == "auto" else lang
    out: list[KeyedValue] = []
    for m in _CLAIM_KEY_RE.finditer(nt):
        key = _norm_key(m.group("key"), resolved)
        num = parse_number(m.group("val"), lang=resolved, integer_context=key == "N")
        if num is not None:
            out.append(KeyedValue(key=key, op=m.group("op"), num=num))
    for m in _PCT_RE.finditer(nt):
        tok = m.group("a") or m.group("b")
        num = parse_number(tok, lang=resolved) if tok else None
        if num is not None:
            out.append(KeyedValue(key="%", op="=", num=num))
    return out


def _overlap(a: KeyedValue, b: KeyedValue) -> bool:
    a_lo, a_hi = a.interval()
    b_lo, b_hi = b.interval()
    a_lo_strict = a.op == ">"
    a_hi_strict = a.op == "<"
    b_lo_strict = b.op == ">"
    b_hi_strict = b.op == "<"

    lo: Decimal | None
    lo_strict = False
    if a_lo is not None and b_lo is not None:
        if a_lo > b_lo:
            lo, lo_strict = a_lo, a_lo_strict
        elif b_lo > a_lo:
            lo, lo_strict = b_lo, b_lo_strict
        else:
            lo, lo_strict = a_lo, (a_lo_strict or b_lo_strict)
    elif a_lo is not None:
        lo, lo_strict = a_lo, a_lo_strict
    elif b_lo is not None:
        lo, lo_strict = b_lo, b_lo_strict
    else:
        lo = None

    hi: Decimal | None
    hi_strict = False
    if a_hi is not None and b_hi is not None:
        if a_hi < b_hi:
            hi, hi_strict = a_hi, a_hi_strict
        elif b_hi < a_hi:
            hi, hi_strict = b_hi, b_hi_strict
        else:
            hi, hi_strict = a_hi, (a_hi_strict or b_hi_strict)
    elif a_hi is not None:
        hi, hi_strict = a_hi, a_hi_strict
    elif b_hi is not None:
        hi, hi_strict = b_hi, b_hi_strict
    else:
        hi = None

    if lo is None or hi is None:
        return True
    if lo_strict or hi_strict:
        return lo < hi
    return lo <= hi + _DEC_TOL


def compare_claim_numbers(
    claim_text: str,
    evidence_texts: Sequence[str],
    *,
    evidence_struct: Sequence[dict[str, Any]] = (),
    lang: str = "auto",
) -> dict[str, list[dict[str, Any]]]:
    """Return ``{"contradictions": [...], "ungrounded": [...]}`` for one claim."""
    joined = "\n".join(t for t in evidence_texts if t)
    resolved = detect_lang(normalize_text(claim_text + "\n" + joined)) if lang == "auto" else lang
    claim_vals = extract_keyed_values(claim_text, lang=resolved)
    ev_vals = extract_keyed_values(joined, lang=resolved) if joined else []
    for struct in evidence_struct:
        for k, v in struct.items():
            key = _STRUCT_KEY_MAP.get(str(k)) or _STRUCT_KEY_MAP.get(str(k).casefold())
            if key is None or isinstance(v, bool) or v is None:
                continue
            if isinstance(v, (int, float)) and not (isinstance(v, float) and not math.isfinite(v)):
                num = parse_number(repr(v) if isinstance(v, float) else str(v), lang="en")
            elif isinstance(v, str):
                num = parse_number(v.strip(), lang=resolved, integer_context=key == "N")
            else:
                num = None
            if num is not None:
                ev_vals.append(KeyedValue(key=key, op="=", num=num))
    ev_numbers: set[Decimal] = set()
    ev_signed_numbers: set[Decimal] = set()
    for m in _ANY_NUM_RE.finditer(normalize_text(joined)):
        num = parse_number(m.group(0), lang=resolved)
        if num is not None:
            ev_numbers.add(abs(num.value).normalize())
            ev_signed_numbers.add(num.value.normalize())
    for kv in ev_vals:
        ev_numbers.add(abs(kv.num.value).normalize())
        ev_signed_numbers.add(kv.num.value.normalize())

    has_pct_prop_ctx = bool(_PCT_PROP_CTX_RE.search(claim_text + "\n" + joined))

    def _matches_100x_equiv(cv: KeyedValue) -> bool:
        if not has_pct_prop_ctx:
            return False
        val = cv.num.value
        if cv.key == "%" and Decimal(0) <= val <= Decimal(100):
            prop = val / Decimal(100)
            eps_c = cv.num.half_ulp / Decimal(100)
            for ev in ev_vals:
                if ev.key not in _PROP_100X_KEYS:
                    continue
                if Decimal(0) <= ev.num.value <= Decimal(1):
                    if abs(prop - ev.num.value) <= max(eps_c, ev.num.half_ulp) + _DEC_TOL:
                        return True
        elif cv.key in _PROP_100X_KEYS and Decimal(0) <= val <= Decimal(1):
            pct = val * Decimal(100)
            eps_c = cv.num.half_ulp * Decimal(100)
            for ev in ev_vals:
                if ev.key != "%":
                    continue
                if Decimal(0) <= ev.num.value <= Decimal(100):
                    if abs(pct - ev.num.value) <= max(eps_c, ev.num.half_ulp) + _DEC_TOL:
                        return True
        return False

    contradictions: list[dict[str, Any]] = []
    ungrounded: list[dict[str, Any]] = []
    for cv in claim_vals:
        same_key = [ev for ev in ev_vals if ev.key == cv.key]
        entry = {"key": cv.key, "operator": cv.op, "value": _dec_str(cv.num.value)}
        if same_key:
            if not any(_overlap(cv, ev) for ev in same_key) and not _matches_100x_equiv(cv):
                ev_vals_str = sorted({_dec_str(e.num.value) or "" for e in same_key})
                contradictions.append({**entry, "evidence_values": ev_vals_str})
        else:
            in_ev = (
                cv.num.value.normalize() in ev_signed_numbers
                if cv.key in _SIGNED_STRICT_KEYS
                else abs(cv.num.value).normalize() in ev_numbers
            )
            if not in_ev and not _matches_100x_equiv(cv):
                ungrounded.append(entry)
    return {"contradictions": contradictions, "ungrounded": ungrounded}


def audit_claims(
    ws: Workspace,
    *,
    alpha: float = 0.05,
    lang: str = "auto",
    update: bool = False,
) -> dict[str, Any]:
    """Audit claims in ``knowledge/claims.jsonl`` against linked evidence numbers.

    With ``update=True`` contradicting claims get ``entailment.deterministic_numbers_ok=False``
    (locked atomic rewrite of ``claims.jsonl``) and a ``stats_integrity_audit`` provenance event is
    appended, which makes ``CG4_CLAIMS_AUDITED`` fail closed. Never flips a flag back to True.
    """
    import json

    from research_intel.core.io_utils import (
        read_jsonl,
        sha256_bytes,
        workspace_file_lock,
        write_jsonl,
    )
    from research_intel.schemas.claims import ClaimRecord
    from research_intel.schemas.common import utc_now_iso
    from research_intel.schemas.evidence import EvidenceUnit

    raw_claims = read_jsonl(ws.claims_path)
    claims = [ClaimRecord.model_validate(row) for row in raw_claims]
    evidence: dict[str, EvidenceUnit] = {}
    for row in read_jsonl(ws.evidence_path):
        unit = EvidenceUnit.model_validate(row)
        evidence[unit.evidence_id] = unit

    findings: list[dict[str, Any]] = []
    contradicted: list[str] = []
    for claim in claims:
        units = [
            evidence[lk.evidence_id]
            for lk in claim.evidence_links
            if lk.evidence_id in evidence
        ]
        texts = [t for u in units for t in (u.verbatim_quote, u.surrounding_context or "")]
        structs = [dict(u.structured_values) for u in units]
        is_contradicted = False

        internal = audit_text(claim.statement, doc=claim.claim_id, lang=lang, alpha=alpha,
                              checks=["statcheck"])
        for f in internal["findings"]:
            if f["severity"] == SEVERITY_ERROR:
                is_contradicted = True
                findings.append(
                    make_finding(
                        "CLAIM_NUMBER_CONTRADICTION",
                        SEVERITY_ERROR,
                        "claim_numbers",
                        f"Claim '{claim.claim_id}' is internally inconsistent ({f['code']}): "
                        f"{f.get('excerpt')}",
                        doc="knowledge/claims.jsonl",
                        excerpt=f.get("excerpt"),
                        details={"claim_id": claim.claim_id, "reason": f["code"]},
                    )
                )
        if units:
            cmp = compare_claim_numbers(claim.statement, texts, evidence_struct=structs, lang=lang)
            for c in cmp["contradictions"]:
                is_contradicted = True
                findings.append(
                    make_finding(
                        "CLAIM_NUMBER_CONTRADICTION",
                        SEVERITY_ERROR,
                        "claim_numbers",
                        f"Claim '{claim.claim_id}' reports {c['key']} {c['operator']} {c['value']} "
                        f"but linked evidence reports {', '.join(c['evidence_values'])}.",
                        doc="knowledge/claims.jsonl",
                        excerpt=_excerpt(claim.statement, 0, len(claim.statement)),
                        details={"claim_id": claim.claim_id, **c,
                                 "evidence_ids": [u.evidence_id for u in units]},
                    )
                )
            for u in cmp["ungrounded"]:
                findings.append(
                    make_finding(
                        "CLAIM_NUMBER_UNGROUNDED",
                        SEVERITY_WARNING,
                        "claim_numbers",
                        f"Claim '{claim.claim_id}' reports {u['key']} {u['operator']} {u['value']} "
                        "which does not appear in linked evidence.",
                        doc="knowledge/claims.jsonl",
                        excerpt=_excerpt(claim.statement, 0, len(claim.statement)),
                        details={"claim_id": claim.claim_id, **u},
                    )
                )
        if is_contradicted:
            contradicted.append(claim.claim_id)

    updated: list[str] = []
    prov_id: str | None = None
    if update and claims:
        with workspace_file_lock(ws.claims_path):
            before_sha = (
                sha256_bytes(ws.claims_path.read_bytes()) if ws.claims_path.exists() else None
            )
            now = utc_now_iso()
            flagged = set(contradicted)
            locked_claims = [ClaimRecord.model_validate(row) for row in read_jsonl(ws.claims_path)]
            new_claims = []
            for claim in locked_claims:
                if claim.claim_id in flagged and claim.entailment.deterministic_numbers_ok:
                    new_ent = claim.entailment.model_copy(
                        update={"deterministic_numbers_ok": False}
                    )
                    claim = claim.model_copy(update={"entailment": new_ent, "updated_at": now})
                    updated.append(claim.claim_id)
                new_claims.append(claim)
            if updated:
                write_jsonl(ws.claims_path, new_claims)
            after_sha = (
                sha256_bytes(ws.claims_path.read_bytes()) if ws.claims_path.exists() else None
            )

        from research_intel.core.provenance import record_event

        params_sha = sha256_bytes(
            json.dumps({"alpha": alpha, "lang": lang, "update": True}, sort_keys=True).encode()
        )
        event = record_event(
            ws,
            activity_type="stats_integrity_audit",
            tool_name="ri check stats-integrity",
            agent_kind="deterministic_tool",
            agent_id="ri-cli",
            llm_involved=False,
            disclosure_category="none",
            human_verified=False,
            used_entity_ids=[c.claim_id for c in claims][:500],
            generated_entity_ids=list(updated),
            was_derived_from=[c.claim_id for c in claims][:500],
            parameters_sha256=params_sha,
            input_sha256=before_sha,
            output_sha256=after_sha,
            summary_note=(
                f"Stats-integrity claim audit: {len(claims)} checked, "
                f"{len(contradicted)} contradicted, {len(updated)} flagged "
                "deterministic_numbers_ok=False."
            )[:500],
        )
        prov_id = event.prov_id

    return {
        "claims_checked": len(claims),
        "claims_contradicted": contradicted,
        "claims_updated": updated,
        "provenance_event_id": prov_id,
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def _resolve_docs(ws: Workspace | None, docs: Sequence[Path | str] | None) -> list[Path]:
    if docs:
        resolved: list[Path] = []
        for item in docs:
            p = Path(item)
            if not p.is_absolute() and ws is not None:
                cand = ws.root / p
                p = cand if cand.exists() else p
            if not p.is_file():
                raise FileNotFoundError(f"Document not found for stats-integrity check: {item}")
            resolved.append(p)
        return resolved
    if ws is None:
        return []
    if not ws.outputs_dir.is_dir():
        return []
    return sorted(
        p
        for p in ws.outputs_dir.rglob("*.md")
        if p.is_file() and not _core_is_generated_report(p, allow_marker=False)
    )


def _doc_label(ws: Workspace | None, path: Path) -> str:
    if ws is not None:
        try:
            return path.resolve().relative_to(ws.root.resolve()).as_posix()
        except ValueError:
            pass
    return path.name


def run_stats_integrity(
    workspace: Workspace | None = None,
    *,
    docs: Sequence[Path | str] | None = None,
    claims: bool | None = None,
    update_claims: bool = False,
    checks: Iterable[str] | None = None,
    lang: str = "auto",
    alpha: float = 0.05,
    rounding: str = "up_or_down",
    items: int | None = None,
    strict: bool = False,
    scale_min: float | Decimal | None = None,
    scale_max: float | Decimal | None = None,
    binary_asserted: bool = False,
    exact_sprite: bool = False,
    forensics_input: Mapping[str, Any] | Path | str | None = None,
) -> dict[str, Any]:
    """Run the full stats-integrity audit over documents, payloads, and (optionally) claims."""
    from research_intel.core.io_utils import load_structured_input, read_text_utf8
    from research_intel.schemas.common import ExitCode

    active = _resolve_checks(checks)
    explicit_sprite = checks is not None and "sprite" in active
    explicit_z_curve = checks is not None and "z_curve" in active
    if lang not in VALID_LANGS:
        raise ValueError(f"lang must be one of {VALID_LANGS}")
    if not (isinstance(alpha, (int, float)) and math.isfinite(alpha) and 0.0 < alpha < 1.0):
        raise ValueError("alpha must be finite and within (0, 1).")
    _validate_rounding(rounding)
    if items is not None and (isinstance(items, bool) or not isinstance(items, int) or items < 1):
        raise ValueError("items must be an integer >= 1.")
    lo_bound, hi_bound = _validate_scale_bounds(scale_min, scale_max)
    if update_claims:
        if claims is False:
            raise ValueError("--update-claims cannot be combined with --no-claims.")
        claims = True
    if claims and workspace is None:
        raise ValueError("Claim auditing requires a workspace ('--workspace DIR').")
    if claims and "claim_numbers" not in active:
        active.append("claim_numbers")

    doc_paths = _resolve_docs(workspace, docs)
    run_claims = bool(claims) if claims is not None else (
        workspace is not None and workspace.claims_path.is_file() and "claim_numbers" in active
    )
    if not doc_paths and not run_claims and forensics_input is None and workspace is None:
        raise ValueError(
            "No documents or structured payload to audit; pass '--docs FILE ...', "
            "'--input FILE'/'--stdin', or '--workspace DIR'."
        )

    findings: list[dict[str, Any]] = []
    docs_out: list[dict[str, Any]] = []
    stat_records: list[dict[str, Any]] = []
    counters = {
        "statcheck_results": 0,
        "statcheck_consistent": 0,
        "grim_checked": 0,
        "grimmer_checked": 0,
        "tables_checked": 0,
        "debit_checked": 0,
        "bhatia_davis_checked": 0,
        "group_t_checked": 0,
        "group_f_checked": 0,
        "anchor_checked": 0,
        "tortured_phrases_found": 0,
        "duplicate_stat_tuples_found": 0,
        "sprite_checked": 0,
        "carlisle_stouffer_checked": 0,
        "port_checked": 0,
        "regression_table_checked": 0,
        "contingency_2x2_checked": 0,
        "z_curve_checked": 0,
    }
    text_checks = [c for c in active if c != "claim_numbers"]
    for path in doc_paths:
        label = _doc_label(workspace, path)
        if path.stat().st_size > MAX_DOC_BYTES:
            findings.append(
                make_finding(
                    "DOC_TOO_LARGE",
                    SEVERITY_WARNING,
                    "input",
                    f"Skipped '{label}' (> {MAX_DOC_BYTES} bytes).",
                    doc=label,
                )
            )
            continue
        if not text_checks:
            continue
        rep = audit_text(
            read_text_utf8(path),
            doc=label,
            lang=lang,
            alpha=float(alpha),
            rounding=rounding,
            items=items or 1,
            items_asserted=items is not None,
            checks=text_checks,
            scale_min=lo_bound,
            scale_max=hi_bound,
            binary_asserted=binary_asserted,
            allow_inferred_sprite=explicit_sprite,
            exact_sprite=bool(exact_sprite),
            allow_low_k_z_curve=explicit_z_curve,
        )
        findings.extend(rep["findings"])
        for rec in rep["stat_results"]:
            stat_records.append({"doc": label, **rec})
        for k in counters:
            counters[k] += int(rep["counters"].get(k, 0))
        docs_out.append({"doc": label, "lang": rep["lang"], **rep["counters"]})

    forensics_results: dict[str, list[dict[str, Any]]] = {}
    if forensics_input is not None:
        if isinstance(forensics_input, Mapping):
            payload_obj: Any = forensics_input
            payload_doc = "<input>"
        else:
            p_in = Path(forensics_input)
            if not p_in.is_absolute() and workspace is not None:
                cand = workspace.root / p_in
                p_in = cand if cand.exists() else p_in
            payload_obj = load_structured_input(p_in)
            payload_doc = _doc_label(workspace, p_in)
        f_rep = audit_forensics_payload(
            payload_obj,
            checks=active,
            rounding=rounding,
            items=items or 1,
            scale_min=lo_bound,
            scale_max=hi_bound,
            exact_sprite=bool(exact_sprite),
            doc=payload_doc,
        )
        findings.extend(f_rep["findings"])
        forensics_results = f_rep["results"]
        for k, val in f_rep["counters"].items():
            if k in counters:
                counters[k] += int(val)

    claims_rep: dict[str, Any] = {
        "claims_checked": 0,
        "claims_contradicted": [],
        "claims_updated": [],
        "provenance_event_id": None,
    }
    if run_claims and workspace is not None:
        crep = audit_claims(workspace, alpha=float(alpha), lang=lang, update=update_claims)
        findings.extend(crep.pop("findings"))
        claims_rep = crep

    n_err = sum(1 for f in findings if f["severity"] == SEVERITY_ERROR)
    n_warn = sum(1 for f in findings if f["severity"] == SEVERITY_WARNING)
    n_info = sum(1 for f in findings if f["severity"] == SEVERITY_INFO)
    ok = n_err == 0 and (not strict or n_warn == 0)
    return {
        "ok": ok,
        "exit_code": int(ExitCode.OK if ok else ExitCode.GATE_BLOCKED),
        "strict": bool(strict),
        "lang": lang,
        "alpha": float(alpha),
        "rounding": rounding,
        "items": items or 1,
        "items_asserted": items is not None,
        "checks": active,
        "claims_enabled": run_claims,
        "docs": docs_out,
        "summary": {
            "errors": n_err,
            "warnings": n_warn,
            "infos": n_info,
            **counters,
            "claims_checked": claims_rep["claims_checked"],
            "claims_contradicted": len(claims_rep["claims_contradicted"]),
            "claims_updated": len(claims_rep["claims_updated"]),
        },
        "findings": findings,
        "stat_results": stat_records,
        "forensics_results": forensics_results,
        "claims_contradicted": claims_rep["claims_contradicted"],
        "claims_updated": claims_rep["claims_updated"],
        "provenance_event_id": claims_rep["provenance_event_id"],
    }


__all__ = [
    "CARLISLE_CORRELATION_CAVEAT",
    "REMEDIATION",
    "STAT_FAMILIES",
    "VALID_CHECKS",
    "VALID_LANGS",
    "VALID_ROUNDING",
    "Z_CURVE_LOW_K_ADVISORY",
    "CarlisleStoufferResult",
    "KeyedValue",
    "ParsedNumber",
    "PipeTable",
    "PortMatrixResult",
    "SpriteResult",
    "StatResult",
    "ZCurveResult",
    "anchor_variance_check",
    "audit_claims",
    "audit_forensics_payload",
    "audit_text",
    "bhatia_davis_check",
    "carlisle_stouffer_check",
    "check_table",
    "compare_claim_numbers",
    "compute_p_value",
    "contingency_2x2_check",
    "debit_check",
    "detect_lang",
    "evaluate_stat_result",
    "extract_keyed_values",
    "extract_stat_results",
    "grim_check",
    "grimmer_check",
    "group_f_recalc_check",
    "group_t_recalc_check",
    "make_finding",
    "normalize_text",
    "parse_number",
    "parse_pipe_tables",
    "port_matrix_check",
    "regression_table_check",
    "run_stats_integrity",
    "scan_carlisle_stouffer_tables",
    "scan_contingency_2x2_tables",
    "scan_duplicate_summary_tuples",
    "scan_group_f_text",
    "scan_port_tables",
    "scan_regression_tables",
    "scan_sprite_text",
    "scan_tortured_phrases",
    "scan_z_curve_results",
    "split_f_df",
    "sprite_check",
    "z_curve_check",
]
