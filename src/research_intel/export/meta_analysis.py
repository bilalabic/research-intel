"""Clean-room MIT deterministic meta-analysis engine (pure numpy + scipy).

Zero LLM calls, zero external dependencies beyond ``numpy`` and ``scipy`` already in
``pyproject.toml``, and strict RFC-8259 finite JSON outputs (no ``NaN``/``Inf``).

Methodological references:
    Effect sizes       Hedges (1981); Hedges & Olkin (1985); Haldane (1956) / Anscombe (1956)
    FE / DL            DerSimonian & Laird (1986), Control. Clin. Trials 7:177-188
    PM                 Paule & Mandel (1982), J. Res. NBS 87:377-385
    REML / Q-profile   Viechtbauer (2005), JEBS 30:261-293; Viechtbauer (2007), Stat. Med. 26:37-52
    SJ                 Sidik & Jonkman (2005), Stat. Med. 24:1137-1150
    mKH                Hartung & Knapp (2001); Sidik & Jonkman (2002);
                       Rover, Knapp & Friede (2015), BMC Med. Res. Methodol. 15:99
    Prediction int.    IntHout, Ioannidis, Rovers & Goeman (2016), BMJ Open 6:e010247
    Small-study bias   Egger et al. (1997), BMJ 315:629; Begg & Mazumdar (1994), Biometrics 50:1088;
                       Peters et al. (2006), JAMA 295:676;
                       Harbord et al. (2006), Stat. Med. 25:3443;
                       Pustejovsky & Rodgers (2019), Res. Synth. Methods 10:57;
                       Stanley & Doucouliagos (2014), Res. Synth. Methods 5:60 (PET-PEESE);
                       Mathur & VanderWeele (2020), JRSS-C 69:1091 (Worst-case & S-value)
    Fragility          Walsh et al. (2014), J. Clin. Epidemiol. 67:622;
                       Atal et al. (2019), J. Clin. Epidemiol. 111:91 (MFI)
    Trim-and-fill      Duval & Tweedie (2000), Biometrics 56:455-463 (L0 estimator)
    Subgroup/Meta-reg  Borenstein & Higgins (2013), Prev. Sci. 14:134;
                       Knapp & Hartung (2003), Stat. Med. 22:2693; Viechtbauer (2010), JSS 36(3)
    Rare-event binary  Mantel & Haenszel (1959); Robins, Breslow & Greenland (1986);
                       Yusuf, Peto et al. (1985)
    CHE-RVE            Pustejovsky & Tipton (2022), Prev. Sci. 23:425;
                       Tipton (2015), Psych. Methods 20:375
    Influence          Baujat et al. (2002), Stat. Med. 21:2641;
                       Viechtbauer & Cheung (2010), Res. Synth. Methods 1:112
    Cumulative / RIS   Lau et al. (1992), NEJM 327:248; Wetterslev et al. (2009), BMC MRM 9:86
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any, Literal

import numpy as np
from scipy import optimize, stats

from research_intel.export.stats_extended import hedges_j

MetaMeasure = Literal["auto", "generic", "smd", "md", "log_or", "log_rr", "rd", "fisher_z"]
ResolvedMeasure = Literal["generic", "smd", "md", "log_or", "log_rr", "rd", "fisher_z"]
Tau2Estimator = Literal["dl", "pm", "reml", "sj"]
MetaCiMethod = Literal["mkh", "wald"]
TrimFillSide = Literal["auto", "left", "right"]
BinaryMethod = Literal["ivw", "mh", "peto"]

VALID_MEASURES: frozenset[str] = frozenset(
    {"auto", "generic", "smd", "md", "log_or", "log_rr", "rd", "fisher_z"}
)
VALID_ESTIMATORS: frozenset[str] = frozenset({"dl", "pm", "reml", "sj"})
VALID_CI_METHODS: frozenset[str] = frozenset({"mkh", "wald"})
VALID_TRIMFILL_SIDES: frozenset[str] = frozenset({"auto", "left", "right"})
VALID_BINARY_METHODS: frozenset[str] = frozenset({"ivw", "mh", "peto"})

_EXP_SAFE_LIMIT = 700.0
_ZERO_TOL = 1e-14


# ---------------------------------------------------------------------------
# Strict numeric validation helpers (reject Python bool, NaN, Inf)
# ---------------------------------------------------------------------------


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
        raise ValueError(f"'{name}' must be a finite real number (not bool); got {value!r}.")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"'{name}' must be finite (no NaN/Inf); got {value!r}.")
    return fval


def _require_int_at_least(value: Any, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"'{name}' must be an integer >= {minimum} (not bool); got {value!r}.")
    ival = int(value)
    if ival < minimum:
        raise ValueError(f"'{name}' must be >= {minimum}; got {ival}.")
    return ival


def _require_confidence(confidence: Any) -> float:
    conf = _require_finite_float(confidence, "confidence")
    if not (0.0 < conf < 1.0):
        raise ValueError(f"Require finite 0 < confidence < 1; got {confidence!r}.")
    return conf


def _pick_field(study: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in study and study[key] is not None:
            return study[key]
    return None


def _back_transform_spec(measure: ResolvedMeasure) -> tuple[str | None, str | None]:
    if measure == "log_or":
        return "exp", "OR"
    if measure == "log_rr":
        return "exp", "RR"
    if measure == "fisher_z":
        return "tanh", "r"
    return None, None


def _apply_back_transform_scalar(val: float, transform: str) -> float | None:
    if not math.isfinite(val):
        return None
    if transform == "exp":
        if val > _EXP_SAFE_LIMIT:
            return None
        if val < -_EXP_SAFE_LIMIT:
            return 0.0
        out = math.exp(val)
        return float(out) if math.isfinite(out) else None
    if transform == "tanh":
        return float(math.tanh(val))
    return None


def _back_transform_interval(
    *,
    estimate: float | None = None,
    low: float,
    high: float,
    transform: str | None,
) -> dict[str, Any] | None:
    if transform is None:
        return None
    out: dict[str, Any] = {
        "transform": transform,
        "ci_low": _apply_back_transform_scalar(low, transform),
        "ci_high": _apply_back_transform_scalar(high, transform),
    }
    if estimate is not None:
        out["estimate"] = _apply_back_transform_scalar(estimate, transform)
    return out


def _detect_study_measure(study: Mapping[str, Any]) -> ResolvedMeasure:
    has_yi = _pick_field(study, "yi", "effect", "es") is not None
    has_var = _pick_field(study, "vi", "sei", "se") is not None
    if has_yi and has_var:
        return "generic"
    if _pick_field(study, "r", "cor") is not None and _pick_field(study, "n") is not None:
        return "fisher_z"
    if (
        _pick_field(study, "m1", "mean1") is not None
        and _pick_field(study, "m2", "mean2") is not None
    ):
        return "smd"
    if (
        all(k in study and study[k] is not None for k in ("a", "b", "c", "d"))
        or (
            _pick_field(study, "events1", "e1") is not None
            and _pick_field(study, "total1", "n1") is not None
            and _pick_field(study, "events2", "e2") is not None
            and _pick_field(study, "total2", "n2") is not None
        )
    ):
        return "log_or"
    raise ValueError(
        "Cannot auto-detect study effect measure: provide precomputed ('yi', 'vi'|'sei'), "
        "continuous ('m1','sd1','n1','m2','sd2','n2'), binary 2x2 ('a','b','c','d' or "
        "'events1','total1','events2','total2'), or correlation ('r','n')."
    )


def _extract_2x2(study: Mapping[str, Any], study_id: str) -> tuple[int, int, int, int]:
    if all(k in study and study[k] is not None for k in ("a", "b", "c", "d")):
        a = _require_int_at_least(study["a"], f"{study_id}.a", 0)
        b = _require_int_at_least(study["b"], f"{study_id}.b", 0)
        c = _require_int_at_least(study["c"], f"{study_id}.c", 0)
        d = _require_int_at_least(study["d"], f"{study_id}.d", 0)
    else:
        e1_raw = _pick_field(study, "events1", "e1")
        n1_raw = _pick_field(study, "total1", "n1")
        e2_raw = _pick_field(study, "events2", "e2")
        n2_raw = _pick_field(study, "total2", "n2")
        if any(x is None for x in (e1_raw, n1_raw, e2_raw, n2_raw)):
            raise ValueError(
                f"Study '{study_id}': binary 2x2 measure requires ('a','b','c','d') or "
                "('events1','total1','events2','total2')."
            )
        a = _require_int_at_least(e1_raw, f"{study_id}.events1", 0)
        n1 = _require_int_at_least(n1_raw, f"{study_id}.total1", 1)
        c = _require_int_at_least(e2_raw, f"{study_id}.events2", 0)
        n2 = _require_int_at_least(n2_raw, f"{study_id}.total2", 1)
        if a > n1 or c > n2:
            raise ValueError(
                f"Study '{study_id}': events cannot exceed group total "
                f"(events1={a}/{n1}, events2={c}/{n2})."
            )
        b = n1 - a
        d = n2 - c

    if a + b < 1 or c + d < 1:
        raise ValueError(
            f"Study '{study_id}': each arm must have at least 1 participant "
            f"(n1={a + b}, n2={c + d})."
        )
    return a, b, c, d


# ---------------------------------------------------------------------------
# 1.1 Effect-size converter
# ---------------------------------------------------------------------------


def convert_study_effect(
    study: Mapping[str, Any],
    *,
    measure: MetaMeasure = "auto",
    continuity_correction: float = 0.5,
    index: int = 0,
) -> dict[str, Any]:
    """Convert one study record into canonical generic effect size ``(yi, vi, sei)``."""
    if not isinstance(study, Mapping):
        raise ValueError(f"Study at index {index} must be a JSON object.")
    if measure not in VALID_MEASURES:
        raise ValueError(
            f"Unsupported measure {measure!r}; expected one of {sorted(VALID_MEASURES)}."
        )
    cc = _require_finite_float(continuity_correction, "continuity_correction")
    if cc <= 0.0:
        raise ValueError(f"continuity_correction must be > 0; got {cc!r}.")

    raw_id = _pick_field(study, "study_id", "id", "label", "name")
    study_id = (
        str(raw_id).strip()
        if raw_id is not None and str(raw_id).strip()
        else f"study_{index + 1}"
    )
    label_raw = _pick_field(study, "label", "name", "study_id", "id")
    label = (
        str(label_raw).strip()
        if label_raw is not None and str(label_raw).strip()
        else study_id
    )

    resolved: ResolvedMeasure = (
        _detect_study_measure(study) if measure == "auto" else measure  # type: ignore[assignment]
    )

    continuity_corrected = False
    n_total: int | None = None
    extra_meta: dict[str, Any] = {}

    raw_yi = _pick_field(study, "yi", "effect", "es")
    raw_vi = _pick_field(study, "vi")
    raw_sei = _pick_field(study, "sei", "se")

    if raw_yi is not None and (raw_vi is not None or raw_sei is not None):
        yi = _require_finite_float(raw_yi, f"{study_id}.yi")
        if raw_vi is not None and raw_sei is not None:
            vi = _require_finite_float(raw_vi, f"{study_id}.vi")
            sei = _require_finite_float(raw_sei, f"{study_id}.sei")
            if vi <= 0.0 or sei <= 0.0:
                raise ValueError(f"Study '{study_id}': vi and sei must be strictly positive.")
            if not math.isclose(vi, sei * sei, rel_tol=1e-2, abs_tol=1e-6):
                raise ValueError(
                    f"Study '{study_id}': inconsistent vi={vi} and sei^2={sei * sei}."
                )
        elif raw_vi is not None:
            vi = _require_finite_float(raw_vi, f"{study_id}.vi")
            if vi <= 0.0:
                raise ValueError(f"Study '{study_id}': vi must be strictly positive; got {vi}.")
            sei = math.sqrt(vi)
        else:
            sei = _require_finite_float(raw_sei, f"{study_id}.sei")
            if sei <= 0.0:
                raise ValueError(f"Study '{study_id}': sei must be strictly positive; got {sei}.")
            vi = sei * sei
        if "n" in study and study["n"] is not None:
            n_total = _require_int_at_least(study["n"], f"{study_id}.n", 1)
        if "n1" in study and study["n1"] is not None and "n2" in study and study["n2"] is not None:
            n1_pre = _require_int_at_least(study["n1"], f"{study_id}.n1", 1)
            n2_pre = _require_int_at_least(study["n2"], f"{study_id}.n2", 1)
            extra_meta["n1"] = int(n1_pre)
            extra_meta["n2"] = int(n2_pre)
            if n_total is None:
                n_total = n1_pre + n2_pre
    elif resolved == "generic":
        raise ValueError(
            f"Study '{study_id}': measure='generic' requires 'yi' and ('vi' or 'sei')."
        )
    elif resolved in {"smd", "md"}:
        m1 = _require_finite_float(_pick_field(study, "m1", "mean1"), f"{study_id}.m1")
        sd1 = _require_finite_float(_pick_field(study, "sd1"), f"{study_id}.sd1")
        n1 = _require_int_at_least(_pick_field(study, "n1"), f"{study_id}.n1", 2)
        m2 = _require_finite_float(_pick_field(study, "m2", "mean2"), f"{study_id}.m2")
        sd2 = _require_finite_float(_pick_field(study, "sd2"), f"{study_id}.sd2")
        n2 = _require_int_at_least(_pick_field(study, "n2"), f"{study_id}.n2", 2)
        if sd1 < 0.0 or sd2 < 0.0:
            raise ValueError(f"Study '{study_id}': standard deviations must be non-negative.")
        n_total = n1 + n2
        extra_meta["n1"] = int(n1)
        extra_meta["n2"] = int(n2)
        if resolved == "smd":
            df = float(n1 + n2 - 2)
            sp2 = ((n1 - 1) * (sd1 * sd1) + (n2 - 1) * (sd2 * sd2)) / df
            if sp2 <= 0.0:
                raise ValueError(
                    f"Study '{study_id}': pooled variance must be strictly positive for SMD."
                )
            d_val = (m1 - m2) / math.sqrt(sp2)
            j_corr = hedges_j(df)
            yi = j_corr * d_val
            # Exact Hedges & Olkin (1985) unbiased variance of Hedges' g
            vi = (n1 + n2) / (n1 * n2) + (yi * yi) / (2.0 * (n1 + n2))
            extra_meta["cohens_d"] = float(d_val)
            extra_meta["hedges_j"] = float(j_corr)
        else:
            yi = m1 - m2
            vi = (sd1 * sd1) / n1 + (sd2 * sd2) / n2
            if vi <= 0.0:
                raise ValueError(
                    f"Study '{study_id}': sampling variance must be strictly positive for MD."
                )
            sp2_md = ((n1 - 1) * (sd1 * sd1) + (n2 - 1) * (sd2 * sd2)) / float(n1 + n2 - 2)
            if sp2_md > 0.0:
                extra_meta["sd_pooled"] = float(math.sqrt(sp2_md))
        sei = math.sqrt(vi)
    elif resolved in {"log_or", "log_rr", "rd"}:
        a, b, c, d = _extract_2x2(study, study_id)
        n_total = a + b + c + d
        extra_meta["a"] = int(a)
        extra_meta["b"] = int(b)
        extra_meta["c"] = int(c)
        extra_meta["d"] = int(d)
        extra_meta["double_zero"] = bool(a == 0 and c == 0)
        if resolved == "log_or":
            if a == 0 or b == 0 or c == 0 or d == 0:
                af, bf, cf, df_c = a + cc, b + cc, c + cc, d + cc
                continuity_corrected = True
            else:
                af, bf, cf, df_c = float(a), float(b), float(c), float(d)
            yi = math.log((af * df_c) / (bf * cf))
            vi = 1.0 / af + 1.0 / bf + 1.0 / cf + 1.0 / df_c
        elif resolved == "log_rr":
            if a == 0 or b == 0 or c == 0 or d == 0:
                af, bf, cf, df_c = a + cc, b + cc, c + cc, d + cc
                continuity_corrected = True
            else:
                af, bf, cf, df_c = float(a), float(b), float(c), float(d)
            n1f = af + bf
            n2f = cf + df_c
            yi = math.log((af / n1f) / (cf / n2f))
            vi = (bf / (af * n1f)) + (df_c / (cf * n2f))
        else:
            n1f = float(a + b)
            n2f = float(c + d)
            p1 = a / n1f
            p2 = c / n2f
            vi = p1 * (1.0 - p1) / n1f + p2 * (1.0 - p2) / n2f
            if vi <= 0.0:
                af, bf, cf, df_c = a + cc, b + cc, c + cc, d + cc
                n1f = af + bf
                n2f = cf + df_c
                p1 = af / n1f
                p2 = cf / n2f
                vi = p1 * (1.0 - p1) / n1f + p2 * (1.0 - p2) / n2f
                continuity_corrected = True
            yi = p1 - p2
        sei = math.sqrt(vi)
    elif resolved == "fisher_z":
        r_val = _require_finite_float(_pick_field(study, "r", "cor"), f"{study_id}.r")
        if not (-1.0 < r_val < 1.0):
            raise ValueError(
                f"Study '{study_id}': correlation r must satisfy -1 < r < 1; got {r_val}."
            )
        n_val = _require_int_at_least(_pick_field(study, "n"), f"{study_id}.n", 4)
        n_total = n_val
        yi = math.atanh(r_val)
        vi = 1.0 / float(n_val - 3)
        sei = math.sqrt(vi)
        extra_meta["r"] = float(r_val)
    else:
        raise ValueError(f"Unsupported measure {resolved!r}.")

    if not (
        math.isfinite(yi)
        and math.isfinite(vi)
        and vi > 0.0
        and math.isfinite(sei)
        and sei > 0.0
    ):
        raise ValueError(
            f"Study '{study_id}': computed non-finite or non-positive effect/variance."
        )

    out: dict[str, Any] = {
        "study_id": study_id,
        "label": label,
        "measure": resolved,
        "yi": float(yi),
        "vi": float(vi),
        "sei": float(sei),
        "continuity_corrected": continuity_corrected,
    }
    if n_total is not None:
        out["n"] = int(n_total)
    if "year" in study and study["year"] is not None:
        out["year"] = study["year"]
    if "source_id" in study and study["source_id"] is not None:
        out["source_id"] = str(study["source_id"])
    out.update(extra_meta)
    return out


# ---------------------------------------------------------------------------
# Core internal numerical primitives (scale-normalized for precision)
# ---------------------------------------------------------------------------


def _validate_yi_vi(yi: Sequence[float], vi: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    if len(yi) != len(vi):
        raise ValueError(f"yi and vi must have equal length; got {len(yi)} vs {len(vi)}.")
    if len(yi) < 2:
        raise ValueError(f"Meta-analysis requires at least k >= 2 studies; got k = {len(yi)}.")
    y_list = [_require_finite_float(val, f"yi[{i}]") for i, val in enumerate(yi)]
    v_list = [_require_finite_float(val, f"vi[{i}]") for i, val in enumerate(vi)]
    for i, val in enumerate(v_list):
        if val <= 0.0:
            raise ValueError(f"vi[{i}] must be strictly positive; got {val}.")
    return np.asarray(y_list, dtype=np.float64), np.asarray(v_list, dtype=np.float64)


def _scale_factor(y: np.ndarray, v: np.ndarray) -> float:
    """Return a positive variance scale factor S so (y/sqrt(S), v/S) are O(1)."""
    v_scale = float(np.median(v))
    y_var = float(np.var(y, ddof=1)) if y.size >= 2 else 0.0
    s = max(v_scale, y_var)
    if not math.isfinite(s) or s <= 0.0:
        return 1.0
    return s


def _weighted_summary(
    y: np.ndarray, v: np.ndarray, tau2: float
) -> tuple[float, float, float, np.ndarray]:
    """Return (mu, sum_w, Q(tau2), weights) for given tau2 >= 0."""
    w = 1.0 / (v + tau2)
    sum_w = float(np.sum(w))
    mu = float(np.dot(w, y) / sum_w)
    resid = y - mu
    q_val = float(np.dot(w, resid * resid))
    return mu, sum_w, q_val, w


def _tau2_dl_scaled(y: np.ndarray, v: np.ndarray) -> float:
    k = int(y.size)
    _mu, sum_w, q_val, w = _weighted_summary(y, v, 0.0)
    c_denom = sum_w - float(np.dot(w, w)) / sum_w
    if c_denom <= 0.0:
        return 0.0
    return max(0.0, (q_val - (k - 1)) / c_denom)


def _tau2_pm_scaled(y: np.ndarray, v: np.ndarray) -> float:
    k = int(y.size)
    df = float(k - 1)
    _mu, _sum_w, q0, _w = _weighted_summary(y, v, 0.0)
    if q0 <= df:
        return 0.0

    syy = float(np.sum((y - float(np.mean(y))) ** 2))
    if syy <= 0.0:
        return 0.0

    # Analytically guaranteed upper bound: Q(tau2) < syy / tau2, so Q(syy/df) < df.
    hi = max(syy / df, _tau2_dl_scaled(y, v), 1.0)
    while _weighted_summary(y, v, hi)[2] >= df and hi < 1e30:
        hi *= 4.0
    if _weighted_summary(y, v, hi)[2] >= df:
        return float(hi)

    root = optimize.brentq(
        lambda t: _weighted_summary(y, v, float(t))[2] - df,
        0.0,
        hi,
        xtol=1e-12,
        rtol=1e-12,
        maxiter=200,
    )
    return max(0.0, float(root))


def _reml_neg2ll_and_grad(y: np.ndarray, v: np.ndarray, tau2: float) -> tuple[float, float, float]:
    """Return (-2*ell_REML(tau2), d(-2*ell)/d(tau2), 2*FisherInfo = tr(P^2))."""
    vt = v + tau2
    w = 1.0 / vt
    sum_w = float(np.sum(w))
    mu = float(np.dot(w, y) / sum_w)
    resid = y - mu
    q_val = float(np.dot(w, resid * resid))

    neg2ll = float(np.sum(np.log(vt))) + math.log(sum_w) + q_val

    w2 = w * w
    sum_w2 = float(np.sum(w2))
    sum_w3 = float(np.sum(w2 * w))
    tr_p = sum_w - (sum_w2 / sum_w)
    y_p2_y = float(np.dot(w2, resid * resid))
    grad = tr_p - y_p2_y
    tr_p2 = sum_w2 - 2.0 * (sum_w3 / sum_w) + (sum_w2 / sum_w) ** 2
    return neg2ll, grad, max(0.0, tr_p2)


def _tau2_reml_scaled(y: np.ndarray, v: np.ndarray) -> float:
    k = int(y.size)
    syy = float(np.sum((y - float(np.mean(y))) ** 2))
    if syy <= 0.0:
        return 0.0

    # Upper bracket where d(-2*ell_REML)/dtau2 > 0
    t_dl = _tau2_dl_scaled(y, v)
    t_pm = _tau2_pm_scaled(y, v)
    hi = max(1.0, 4.0 * t_dl, 4.0 * t_pm, 4.0 * (syy / (k - 1)) + float(np.max(v)))
    while _reml_neg2ll_and_grad(y, v, hi)[1] <= 0.0 and hi < 1e20:
        hi *= 4.0

    # Coarse log-spaced grid guards against rare non-unimodal edge cases with wide variance spread
    grid = np.concatenate(([0.0], np.geomspace(1e-10 * max(1.0, hi), hi, 32)))
    vals = [_reml_neg2ll_and_grad(y, v, float(g))[0] for g in grid]
    best_idx = int(np.argmin(vals))
    best_t = float(grid[best_idx])
    best_obj = vals[best_idx]

    lo_b = float(grid[max(0, best_idx - 1)])
    hi_b = float(grid[min(len(grid) - 1, best_idx + 1)])

    res_local = optimize.minimize_scalar(
        lambda t: _reml_neg2ll_and_grad(y, v, float(t))[0],
        bounds=(lo_b, hi_b),
        method="bounded",
        options={"xatol": 1e-12, "maxiter": 500},
    )
    cand_local = max(0.0, float(res_local.x))
    obj_local = _reml_neg2ll_and_grad(y, v, cand_local)[0]
    if obj_local < best_obj:
        best_t, best_obj = cand_local, obj_local

    # Also check full bounded search on [0, hi]
    res_full = optimize.minimize_scalar(
        lambda t: _reml_neg2ll_and_grad(y, v, float(t))[0],
        bounds=(0.0, hi),
        method="bounded",
        options={"xatol": 1e-12, "maxiter": 500},
    )
    cand_full = max(0.0, float(res_full.x))
    obj_full = _reml_neg2ll_and_grad(y, v, cand_full)[0]
    if obj_full < best_obj:
        best_t, best_obj = cand_full, obj_full

    # Damped Fisher scoring refinement (Viechtbauer 2005)
    t_cur = best_t
    for _ in range(40):
        obj_cur, grad_cur, tr_p2 = _reml_neg2ll_and_grad(y, v, t_cur)
        if t_cur == 0.0 and grad_cur >= 0.0:
            break
        if abs(grad_cur) <= 1e-13 * (1.0 + tr_p2) or tr_p2 <= 0.0:
            break
        step = -grad_cur / tr_p2
        t_next = max(0.0, t_cur + step)
        if abs(t_next - t_cur) <= 1e-14 * (1.0 + t_cur):
            obj_next, grad_next, _ = _reml_neg2ll_and_grad(y, v, t_next)
            if obj_next < obj_cur or abs(grad_next) < abs(grad_cur):
                t_cur = t_next
            break
        # Backtracking: accept objective drop or strict gradient drop within float64 noise
        alpha_step = 1.0
        accepted = False
        obj_tol = 1e-12 * (1.0 + abs(obj_cur))
        while alpha_step >= 1e-6:
            cand = max(0.0, t_cur + alpha_step * step)
            obj_cand, grad_cand, _ = _reml_neg2ll_and_grad(y, v, cand)
            grad_improved = obj_cand <= obj_cur + obj_tol and abs(grad_cand) < abs(grad_cur)
            if obj_cand < obj_cur or grad_improved:
                t_cur = cand
                accepted = True
                break
            alpha_step *= 0.5
        if not accepted:
            break

    # Explicitly compare boundary tau2 = 0.0 against interior optimum
    obj_zero = _reml_neg2ll_and_grad(y, v, 0.0)[0]
    obj_final = _reml_neg2ll_and_grad(y, v, t_cur)[0]
    if obj_zero <= obj_final + 1e-14:
        return 0.0
    return max(0.0, float(t_cur))


def _tau2_reml_warm_scaled(y: np.ndarray, v: np.ndarray, hint: float) -> float:
    """Fast exact REML via damped Fisher scoring from ``hint``, falling back to global search."""
    t_cur = max(0.0, float(hint))
    converged = False
    for _ in range(25):
        obj_cur, grad_cur, tr_p2 = _reml_neg2ll_and_grad(y, v, t_cur)
        if t_cur == 0.0 and grad_cur >= -1e-12:
            converged = True
            break
        if abs(grad_cur) <= 1e-11 * (1.0 + tr_p2):
            converged = True
            break
        if tr_p2 <= 0.0:
            break
        step = -grad_cur / tr_p2
        t_next = max(0.0, t_cur + step)
        if abs(t_next - t_cur) <= 1e-13 * (1.0 + t_cur):
            converged = True
            t_cur = t_next
            break
        alpha_step = 1.0
        accepted = False
        obj_tol = 1e-12 * (1.0 + abs(obj_cur))
        while alpha_step >= 1e-4:
            cand = max(0.0, t_cur + alpha_step * step)
            obj_cand, grad_cand, _ = _reml_neg2ll_and_grad(y, v, cand)
            grad_ok = obj_cand <= obj_cur + obj_tol and abs(grad_cand) < abs(grad_cur)
            if obj_cand < obj_cur or grad_ok:
                t_cur = cand
                accepted = True
                break
            alpha_step *= 0.5
        if not accepted:
            break
    if not converged:
        return _tau2_reml_scaled(y, v)
    obj_zero = _reml_neg2ll_and_grad(y, v, 0.0)[0]
    obj_final = _reml_neg2ll_and_grad(y, v, t_cur)[0]
    if obj_zero <= obj_final + 1e-14:
        return 0.0
    return max(0.0, float(t_cur))


def _tau2_sj_scaled(y: np.ndarray, v: np.ndarray) -> float:
    k = int(y.size)
    tau2_0 = float(np.sum((y - float(np.mean(y))) ** 2)) / float(k)
    if tau2_0 <= 0.0:
        return 0.0
    r_vec = v / tau2_0
    w0 = 1.0 / (1.0 + r_vec)
    mu0 = float(np.dot(w0, y) / np.sum(w0))
    resid = y - mu0
    return max(0.0, float(np.dot(w0, resid * resid)) / float(k - 1))


# ---------------------------------------------------------------------------
# 1.2 Public tau^2 estimators & Q-profile CI
# ---------------------------------------------------------------------------


def estimate_tau2(
    yi: Sequence[float],
    vi: Sequence[float],
    *,
    estimator: Tau2Estimator = "reml",
) -> float:
    """Estimate between-study heterogeneity variance ``tau^2`` via DL, PM, REML, or SJ."""
    if estimator not in VALID_ESTIMATORS:
        raise ValueError(
            f"Unsupported estimator {estimator!r}; expected one of {sorted(VALID_ESTIMATORS)}."
        )
    y, v = _validate_yi_vi(yi, vi)
    scale = _scale_factor(y, v)
    ys = y / math.sqrt(scale)
    vs = v / scale

    if estimator == "dl":
        tau2_s = _tau2_dl_scaled(ys, vs)
    elif estimator == "pm":
        tau2_s = _tau2_pm_scaled(ys, vs)
    elif estimator == "reml":
        tau2_s = _tau2_reml_scaled(ys, vs)
    else:
        tau2_s = _tau2_sj_scaled(ys, vs)
    return max(0.0, float(tau2_s * scale))


def q_profile_ci(
    yi: Sequence[float],
    vi: Sequence[float],
    *,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Exact Viechtbauer (2007) Q-profile CI for ``tau^2``, ``tau``, and ``I^2``."""
    conf = _require_confidence(confidence)
    y, v = _validate_yi_vi(yi, vi)
    k = int(y.size)
    df = float(k - 1)
    alpha = 1.0 - conf

    c_low = float(stats.chi2.ppf(alpha / 2.0, df))
    c_high = float(stats.chi2.ppf(1.0 - alpha / 2.0, df))

    scale = _scale_factor(y, v)
    ys = y / math.sqrt(scale)
    vs = v / scale
    _mu0, sum_w0, q0, w0 = _weighted_summary(ys, vs, 0.0)
    c_denom = sum_w0 - float(np.dot(w0, w0)) / sum_w0
    s2_scaled = (df / c_denom) if c_denom > 0.0 else float(np.mean(vs))

    syy = float(np.sum((ys - float(np.mean(ys))) ** 2))

    def _solve_q_eq(target: float) -> float:
        if q0 <= target or syy <= 0.0:
            return 0.0
        # Analytically guaranteed upper bound: Q(tau2) < syy / tau2
        hi = max(syy / max(target, 1e-12) + float(np.max(vs)) + 1.0, 1.0)
        while _weighted_summary(ys, vs, hi)[2] >= target and hi < 1e30:
            hi *= 4.0
        if _weighted_summary(ys, vs, hi)[2] >= target:
            return float(hi)
        root = optimize.brentq(
            lambda t: _weighted_summary(ys, vs, float(t))[2] - target,
            0.0,
            hi,
            xtol=1e-12,
            rtol=1e-12,
            maxiter=250,
        )
        return max(0.0, float(root))

    tau2_low_s = _solve_q_eq(c_high)
    tau2_high_s = _solve_q_eq(c_low)
    if tau2_low_s > tau2_high_s:
        tau2_low_s = tau2_high_s

    tau2_low = float(tau2_low_s * scale)
    tau2_high = float(tau2_high_s * scale)
    i2_low = float(tau2_low_s / (tau2_low_s + s2_scaled)) if (tau2_low_s + s2_scaled) > 0.0 else 0.0
    i2_high = (
        float(tau2_high_s / (tau2_high_s + s2_scaled)) if (tau2_high_s + s2_scaled) > 0.0 else 0.0
    )

    return {
        "confidence": conf,
        "method": "q_profile",
        "tau2_ci": [tau2_low, tau2_high],
        "tau_ci": [math.sqrt(tau2_low), math.sqrt(tau2_high)],
        "i2_ci": [i2_low, i2_high],
        "i2_percent_ci": [100.0 * i2_low, 100.0 * i2_high],
        "typical_sampling_variance": float(s2_scaled * scale),
        "degenerate_zero": bool(q0 <= c_low),
    }


def _fit_re_core(
    y: np.ndarray,
    v: np.ndarray,
    *,
    estimator: Tau2Estimator,
    ci_method: MetaCiMethod,
    confidence: float,
    tau2_override: float | None = None,
) -> dict[str, Any]:
    """Internal RE core returning pooled estimate, mKH + Wald CIs, weights, and tau^2."""
    k = int(y.size)
    df = k - 1
    alpha = 1.0 - confidence

    tau2 = (
        max(0.0, float(tau2_override))
        if tau2_override is not None
        else estimate_tau2(y.tolist(), v.tolist(), estimator=estimator)
    )
    mu, sum_w, q_re, w_re = _weighted_summary(y, v, tau2)
    var_wald = 1.0 / sum_w
    se_wald = math.sqrt(var_wald)
    z_crit = float(stats.norm.ppf(1.0 - alpha / 2.0))
    z_wald = mu / se_wald
    p_wald = float(2.0 * stats.norm.sf(abs(z_wald)))
    wald_lo = mu - z_crit * se_wald
    wald_hi = mu + z_crit * se_wald

    # Modified Hartung-Knapp-Sidik-Jonkman (Rover, Knapp & Friede 2015 truncation q* = max(1, q))
    q_hksj = q_re / float(df)
    q_star = max(1.0, q_hksj)
    se_mkh = math.sqrt(q_star / sum_w)
    t_crit = float(stats.t.ppf(1.0 - alpha / 2.0, df))
    t_mkh = mu / se_mkh
    p_mkh = float(2.0 * stats.t.sf(abs(t_mkh), df))
    mkh_lo = mu - t_crit * se_mkh
    mkh_hi = mu + t_crit * se_mkh

    if ci_method == "mkh":
        se_p, stat_p, df_p, p_p, lo_p, hi_p = se_mkh, t_mkh, df, p_mkh, mkh_lo, mkh_hi
    else:
        se_p, stat_p, df_p, p_p, lo_p, hi_p = se_wald, z_wald, None, p_wald, wald_lo, wald_hi

    return {
        "tau2": float(tau2),
        "estimate": float(mu),
        "se": float(se_p),
        "statistic": float(stat_p),
        "df": df_p,
        "p": float(p_p),
        "ci_low": float(lo_p),
        "ci_high": float(hi_p),
        "weights_raw": w_re,
        "sum_w": float(sum_w),
        "q_re": float(q_re),
        "mkh": {
            "estimate": float(mu),
            "se": float(se_mkh),
            "t": float(t_mkh),
            "df": int(df),
            "p": float(p_mkh),
            "ci_low": float(mkh_lo),
            "ci_high": float(mkh_hi),
            "q_hksj": float(q_hksj),
            "q_star": float(q_star),
            "truncated": bool(q_hksj < 1.0),
        },
        "wald": {
            "estimate": float(mu),
            "se": float(se_wald),
            "z": float(z_wald),
            "p": float(p_wald),
            "ci_low": float(wald_lo),
            "ci_high": float(wald_hi),
        },
    }


# ---------------------------------------------------------------------------
# 1.4 Small-study bias, trim-and-fill, and influence diagnostics
# ---------------------------------------------------------------------------


def egger_test(
    yi: Sequence[float],
    vi: Sequence[float],
    *,
    confidence: float = 0.95,
    measure: str = "generic",
) -> dict[str, Any]:
    """Egger et al. (1997) regression intercept test for funnel-plot asymmetry."""
    conf = _require_confidence(confidence)
    y, v = _validate_yi_vi(yi, vi)
    k = int(y.size)
    if k < 3:
        return {
            "available": False,
            "k": k,
            "reason": "Egger's regression test requires at least k >= 3 studies.",
        }

    sei = np.sqrt(v)
    precision = 1.0 / sei
    snd = y / sei  # standardized normal deviate z_i = y_i / se_i

    p_mean = float(np.mean(precision))
    z_mean = float(np.mean(snd))
    dp = precision - p_mean
    s_pp = float(np.dot(dp, dp))
    if s_pp <= _ZERO_TOL * (p_mean * p_mean * k + 1.0):
        return {
            "available": False,
            "k": k,
            "reason": (
                "All studies have identical standard errors (zero precision variance); "
                "Egger's regression intercept is not identifiable."
            ),
        }

    slope = float(np.dot(dp, snd - z_mean) / s_pp)
    intercept = float(z_mean - slope * p_mean)
    resid = snd - (intercept + slope * precision)
    df = k - 2
    s2 = float(np.dot(resid, resid)) / float(df)
    se_intercept = math.sqrt(max(0.0, s2 * (1.0 / float(k) + (p_mean * p_mean) / s_pp)))

    t_crit = float(stats.t.ppf(1.0 - (1.0 - conf) / 2.0, df))
    t_stat: float | None
    if se_intercept == 0.0:
        if abs(intercept) <= _ZERO_TOL:
            t_stat = 0.0
            p_val = 1.0
        else:
            t_stat = None
            p_val = 0.0
        ci_low = intercept
        ci_high = intercept
    else:
        t_stat = float(intercept / se_intercept)
        p_val = float(2.0 * stats.t.sf(abs(t_stat), df))
        ci_low = float(intercept - t_crit * se_intercept)
        ci_high = float(intercept + t_crit * se_intercept)

    warnings: list[dict[str, Any]] = []
    if k < 10:
        warnings.append(
            {
                "code": "EGGER_LOW_POWER_WARNING",
                "message": (
                    f"Egger's test was computed on k = {k} studies (< 10); statistical power "
                    "to distinguish chance from true funnel asymmetry is low."
                ),
            }
        )
    if measure == "log_or":
        warnings.append(
            {
                "code": "EGGER_LOG_OR_CORRELATION_WARNING",
                "message": (
                    "Egger's test on log odds ratios can inflate false positives due to "
                    "inherent correlation between log OR and its standard error; consult "
                    "Peters (2006) and Harbord (2006) tests."
                ),
            }
        )
    if measure == "smd":
        warnings.append(
            {
                "code": "EGGER_SMD_CORRELATION_WARNING",
                "message": (
                    "Egger's test on standardized mean differences (Hedges' g) can inflate "
                    "Type I error due to mathematical coupling between g and its SE; consult "
                    "the Pustejovsky & Rodgers (2019) variance-stabilized test."
                ),
            }
        )

    return {
        "available": True,
        "k": k,
        "df": int(df),
        "intercept": float(intercept),
        "se": float(se_intercept),
        "slope": float(slope),
        "t": t_stat,
        "p": float(p_val),
        "confidence": conf,
        "ci_low": float(ci_low),
        "ci_high": float(ci_high),
        "warnings": warnings,
    }


def begg_mazumdar_test(
    yi: Sequence[float],
    vi: Sequence[float],
) -> dict[str, Any]:
    """Begg & Mazumdar (1994) rank correlation test (Kendall's tau_b)."""
    y, v = _validate_yi_vi(yi, vi)
    k = int(y.size)
    if k < 3:
        return {
            "available": False,
            "k": k,
            "reason": "Begg-Mazumdar rank correlation requires at least k >= 3 studies.",
        }

    mu_fe, sum_w, _q0, _w = _weighted_summary(y, v, 0.0)
    var_fe = 1.0 / sum_w
    v_star = v - var_fe
    if bool(np.any(v_star <= 0.0)):
        return {
            "available": False,
            "k": k,
            "reason": (
                "Extreme variance dominance caused non-positive residual variance v_i*; "
                "Begg-Mazumdar standardization is undefined."
            ),
        }

    t_star = (y - mu_fe) / np.sqrt(v_star)
    kt = stats.kendalltau(t_star, v)
    tau_val = float(kt.statistic)
    p_val = float(kt.pvalue)
    if not (math.isfinite(tau_val) and math.isfinite(p_val)):
        return {
            "available": False,
            "k": k,
            "reason": (
                "Zero variance in study variances or standardized effects; "
                "Begg-Mazumdar Kendall's tau is undefined."
            ),
        }

    return {
        "available": True,
        "k": k,
        "tau": tau_val,
        "p": p_val,
    }


def _round_half_up_nonneg(val: float) -> int:
    if val <= 0.0:
        return 0
    return int(math.floor(val + 0.5))


def _resolve_trimfill_side(
    y: np.ndarray, v: np.ndarray, side: TrimFillSide
) -> Literal["left", "right"]:
    if side == "left":
        return "left"
    if side == "right":
        return "right"
    # Automatic side selection via Egger asymmetry direction (matching metafor::trimfill):
    # positive Egger intercept => small studies skew positive => missing studies on the left.
    eg = egger_test(y.tolist(), v.tolist())
    if eg.get("available"):
        return "left" if float(eg["intercept"]) >= 0.0 else "right"
    # Fallback when all SEs are equal: compare initial L0 on both sides
    mu0, _, _, _ = _weighted_summary(y, v, 0.0)
    d = y - mu0
    ranks = stats.rankdata(np.abs(d), method="average")
    s_pos = float(np.sum(ranks[d > 0.0]))
    s_neg = float(np.sum(ranks[d < 0.0]))
    return "left" if s_pos >= s_neg else "right"


def trim_and_fill(
    yi: Sequence[float],
    vi: Sequence[float],
    *,
    study_ids: Sequence[str] | None = None,
    estimator: Tau2Estimator = "reml",
    ci_method: MetaCiMethod = "mkh",
    confidence: float = 0.95,
    side: TrimFillSide = "auto",
    max_iter: int = 100,
    back_transform: str | None = None,
) -> dict[str, Any]:
    """Duval & Tweedie (2000) trim-and-fill (``L0`` estimator) for publication bias adjustment."""
    if estimator not in VALID_ESTIMATORS:
        raise ValueError(f"Unsupported estimator {estimator!r}.")
    if ci_method not in VALID_CI_METHODS:
        raise ValueError(f"Unsupported ci_method {ci_method!r}.")
    if side not in VALID_TRIMFILL_SIDES:
        raise ValueError(f"Unsupported trimfill side {side!r}.")
    conf = _require_confidence(confidence)
    y, v = _validate_yi_vi(yi, vi)
    k = int(y.size)
    ids = list(study_ids) if study_ids is not None else [f"study_{i + 1}" for i in range(k)]
    if len(ids) != k:
        raise ValueError("study_ids length must match yi length.")

    if k < 3:
        return {
            "available": False,
            "k_original": k,
            "reason": "Duval-Tweedie trim-and-fill requires at least k >= 3 studies.",
        }

    resolved_side = _resolve_trimfill_side(y, v, side)
    sign = 1.0 if resolved_side == "left" else -1.0
    y_work = sign * y  # Always trim rightmost (largest y_work) and mirror to the left

    def _center_estimate(y_sub: np.ndarray, v_sub: np.ndarray) -> float:
        if y_sub.size == 1:
            return float(y_sub[0])
        fit = _fit_re_core(
            y_sub,
            v_sub,
            estimator=estimator,
            ci_method=ci_method,
            confidence=conf,
        )
        return float(fit["estimate"])

    mu_curr = _center_estimate(y_work, v)
    k0 = 0
    converged = False
    iterations = 0
    seen_k0: set[int] = set()

    for it in range(1, max_iter + 1):
        iterations = it
        d = y_work - mu_curr
        ranks = stats.rankdata(np.abs(d), method="average")
        s_rank = float(np.sum(ranks[d > 0.0]))
        l0_raw = (4.0 * s_rank - float(k * (k + 1))) / float(2 * k - 1)
        k0_new = min(k - 1, _round_half_up_nonneg(l0_raw))

        if k0_new == k0:
            converged = True
            break

        k0 = k0_new
        order = np.argsort(y_work, kind="mergesort")
        keep = order[: k - k0]
        mu_curr = _center_estimate(y_work[keep], v[keep])

        if k0 in seen_k0:
            # Prevent 2-cycle oscillation on pathological ties
            converged = True
            break
        seen_k0.add(k0)

    mu_trim_orig = float(sign * mu_curr)
    imputed_studies: list[dict[str, Any]] = []
    if k0 > 0:
        order = np.argsort(y_work, kind="mergesort")
        trimmed_indices = order[k - k0 :]
        # Sort from most extreme inward for deterministic ordering
        for rank_idx, orig_idx in enumerate(reversed(trimmed_indices.tolist()), start=1):
            y_imp = float(2.0 * mu_trim_orig - y[orig_idx])
            v_imp = float(v[orig_idx])
            se_imp = math.sqrt(v_imp)
            z_crit = float(stats.norm.ppf(1.0 - (1.0 - conf) / 2.0))
            imp_rec: dict[str, Any] = {
                "study_id": f"imputed_{rank_idx}",
                "mirrored_from": ids[orig_idx],
                "yi": y_imp,
                "vi": v_imp,
                "sei": se_imp,
                "ci_low": float(y_imp - z_crit * se_imp),
                "ci_high": float(y_imp + z_crit * se_imp),
            }
            bt_imp = _back_transform_interval(
                estimate=y_imp,
                low=imp_rec["ci_low"],
                high=imp_rec["ci_high"],
                transform=back_transform,
            )
            if bt_imp is not None:
                imp_rec["back_transformed"] = bt_imp
            imputed_studies.append(imp_rec)

        y_filled = np.concatenate([y, np.asarray([s["yi"] for s in imputed_studies], dtype=float)])
        v_filled = np.concatenate([v, np.asarray([s["vi"] for s in imputed_studies], dtype=float)])
    else:
        y_filled = y
        v_filled = v

    filled_fit = _fit_re_core(
        y_filled,
        v_filled,
        estimator=estimator,
        ci_method=ci_method,
        confidence=conf,
    )
    out: dict[str, Any] = {
        "available": True,
        "estimator_l0": "L0",
        "side": resolved_side,
        "k_original": k,
        "k0_imputed": int(k0),
        "k_total": int(k + k0),
        "converged": converged,
        "iterations": int(iterations),
        "trimmed_center": mu_trim_orig,
        "adjusted_estimate": filled_fit["estimate"],
        "adjusted_se": filled_fit["se"],
        "adjusted_p": filled_fit["p"],
        "adjusted_ci_low": filled_fit["ci_low"],
        "adjusted_ci_high": filled_fit["ci_high"],
        "adjusted_tau2": filled_fit["tau2"],
        "imputed_studies": imputed_studies,
    }
    bt_adj = _back_transform_interval(
        estimate=filled_fit["estimate"],
        low=filled_fit["ci_low"],
        high=filled_fit["ci_high"],
        transform=back_transform,
    )
    if bt_adj is not None:
        out["back_transformed"] = bt_adj
    return out


def leave_one_out_and_baujat(
    yi: Sequence[float],
    vi: Sequence[float],
    *,
    study_ids: Sequence[str] | None = None,
    estimator: Tau2Estimator = "reml",
    ci_method: MetaCiMethod = "mkh",
    confidence: float = 0.95,
    back_transform: str | None = None,
) -> dict[str, Any]:
    """Compute Leave-One-Out, Baujat (2002), and Viechtbauer & Cheung (2010) diagnostics."""
    if estimator not in VALID_ESTIMATORS:
        raise ValueError(f"Unsupported estimator {estimator!r}.")
    if ci_method not in VALID_CI_METHODS:
        raise ValueError(f"Unsupported ci_method {ci_method!r}.")
    conf = _require_confidence(confidence)
    y, v = _validate_yi_vi(yi, vi)
    k = int(y.size)
    ids = list(study_ids) if study_ids is not None else [f"study_{i + 1}" for i in range(k)]
    if len(ids) != k:
        raise ValueError("study_ids length must match yi length.")

    full_fit = _fit_re_core(y, v, estimator=estimator, ci_method=ci_method, confidence=conf)
    mu_full = float(full_fit["estimate"])
    w_full: np.ndarray = full_fit["weights_raw"]
    sum_w_full = float(full_fit["sum_w"])
    var_full = 1.0 / sum_w_full
    q_re_full = float(full_fit["q_re"])
    z_crit = float(stats.norm.ppf(1.0 - (1.0 - conf) / 2.0))
    dffits_thresh = 3.0 * math.sqrt(1.0 / float(max(1, k - 1)))
    hat_thresh = 3.0 / float(k)

    loo_rows: list[dict[str, Any]] = []
    baujat_rows: list[dict[str, Any]] = []
    diag_rows: list[dict[str, Any]] = []

    for i in range(k):
        mask = np.ones(k, dtype=bool)
        mask[i] = False
        y_sub = y[mask]
        v_sub = v[mask]

        if y_sub.size == 1:
            mu_loo = float(y_sub[0])
            var_loo = float(v_sub[0])
            se_loo = math.sqrt(var_loo)
            lo_loo = mu_loo - z_crit * se_loo
            hi_loo = mu_loo + z_crit * se_loo
            p_loo = float(2.0 * stats.norm.sf(abs(mu_loo / se_loo)))
            tau2_loo: float | None = None
            tau2_loo_num = 0.0
            i2_loo: float | None = None
            q_loo: float | None = None
        else:
            sub_fit = _fit_re_core(
                y_sub, v_sub, estimator=estimator, ci_method=ci_method, confidence=conf
            )
            mu_loo = float(sub_fit["estimate"])
            var_loo = 1.0 / float(sub_fit["sum_w"])
            se_loo = float(sub_fit["se"])
            lo_loo = float(sub_fit["ci_low"])
            hi_loo = float(sub_fit["ci_high"])
            p_loo = float(sub_fit["p"])
            tau2_loo = float(sub_fit["tau2"])
            tau2_loo_num = tau2_loo
            _, _, q0_sub, _ = _weighted_summary(y_sub, v_sub, 0.0)
            df_sub = float(y_sub.size - 1)
            q_loo = float(q0_sub)
            i2_loo = float(max(0.0, (q0_sub - df_sub) / q0_sub)) if q0_sub > 0.0 else 0.0

        loo_entry: dict[str, Any] = {
            "omitted_study_id": ids[i],
            "estimate": mu_loo,
            "se": se_loo,
            "ci_low": lo_loo,
            "ci_high": hi_loo,
            "p": p_loo,
            "tau2": tau2_loo,
            "i2": i2_loo,
            "i2_percent": None if i2_loo is None else 100.0 * i2_loo,
            "q": q_loo,
            "estimate_shift": float(mu_loo - mu_full),
        }
        bt_loo = _back_transform_interval(
            estimate=mu_loo, low=lo_loo, high=hi_loo, transform=back_transform
        )
        if bt_loo is not None:
            loo_entry["back_transformed"] = bt_loo
        loo_rows.append(loo_entry)

        # Baujat (2002): x_i = w_i^* (y_i - mu_RE)^2, y_i = (mu_RE - mu_{-i})^2 / Var(mu_{-i})
        baujat_x = float(w_full[i] * ((y[i] - mu_full) ** 2))
        baujat_y = float(((mu_full - mu_loo) ** 2) / var_loo) if var_loo > 0.0 else 0.0
        baujat_rows.append(
            {
                "study_id": ids[i],
                "heterogeneity_contribution": baujat_x,
                "heterogeneity_share": float(baujat_x / q_re_full) if q_re_full > 0.0 else 0.0,
                "influence_on_result": baujat_y,
            }
        )

        # Viechtbauer & Cheung (2010) influence diagnostics (Res. Synth. Methods 1:112-125)
        hat_i = float(w_full[i] / sum_w_full)
        var_del_resid = float(v[i]) + tau2_loo_num + var_loo
        rstudent_i = (
            float((y[i] - mu_loo) / math.sqrt(var_del_resid)) if var_del_resid > 0.0 else 0.0
        )
        cooks_d_i = float(((mu_full - mu_loo) ** 2) / var_full) if var_full > 0.0 else 0.0
        dffits_denom = hat_i * (float(v[i]) + tau2_loo_num)
        dffits_i = (
            float((mu_full - mu_loo) / math.sqrt(dffits_denom))
            if dffits_denom > 0.0
            else 0.0
        )
        cov_r_i = float(var_loo / var_full) if var_full > 0.0 else 1.0
        is_influential = bool(
            k >= 3
            and (
                abs(dffits_i) > dffits_thresh
                or cooks_d_i > 0.45
                or hat_i > hat_thresh
            )
        )
        diag_rows.append(
            {
                "study_id": ids[i],
                "rstudent": rstudent_i,
                "cooks_d": cooks_d_i,
                "dffits": dffits_i,
                "hat": hat_i,
                "cov_r": cov_r_i,
                "is_influential": is_influential,
            }
        )

    return {
        "leave_one_out": loo_rows,
        "baujat": baujat_rows,
        "diagnostics": diag_rows,
    }


def influence_diagnostics(
    yi: Sequence[float],
    vi: Sequence[float],
    *,
    study_ids: Sequence[str] | None = None,
    estimator: Tau2Estimator = "reml",
    ci_method: MetaCiMethod = "mkh",
    confidence: float = 0.95,
) -> list[dict[str, Any]]:
    """Compute Viechtbauer & Cheung (2010) per-study influence diagnostics."""
    res = leave_one_out_and_baujat(
        yi,
        vi,
        study_ids=study_ids,
        estimator=estimator,
        ci_method=ci_method,
        confidence=confidence,
    )
    return list(res["diagnostics"])


# ---------------------------------------------------------------------------
# 1.5 Measure-specific publication bias, PET-PEESE, S-value & Fragility
# ---------------------------------------------------------------------------


def _wls_simple_regression(
    x: np.ndarray,
    y: np.ndarray,
    w: np.ndarray,
    *,
    confidence: float,
) -> dict[str, Any] | None:
    """Closed-form WLS ``y = intercept + slope * x`` with multiplicative dispersion."""
    k = int(y.size)
    if k < 3:
        return None
    w_sum = float(np.sum(w))
    if not math.isfinite(w_sum) or w_sum <= 0.0:
        return None
    x_mean = float(np.dot(w, x) / w_sum)
    y_mean = float(np.dot(w, y) / w_sum)
    dx = x - x_mean
    dy = y - y_mean
    s_xx = float(np.dot(w, dx * dx))
    if not math.isfinite(s_xx) or s_xx <= _ZERO_TOL * (w_sum * (x_mean * x_mean + 1.0)):
        return None
    s_xy = float(np.dot(w, dx * dy))
    slope = float(s_xy / s_xx)
    intercept = float(y_mean - slope * x_mean)
    resid = y - (intercept + slope * x)
    df = k - 2
    rss_w = float(np.dot(w, resid * resid))
    s2 = max(0.0, rss_w / float(df))

    se_slope = math.sqrt(max(0.0, s2 / s_xx))
    se_intercept = math.sqrt(max(0.0, s2 * (1.0 / w_sum + (x_mean * x_mean) / s_xx)))
    t_crit = float(stats.t.ppf(1.0 - (1.0 - confidence) / 2.0, df))

    def _infer(est: float, se: float) -> tuple[float | None, float, float, float]:
        if se == 0.0:
            if abs(est) <= _ZERO_TOL:
                return 0.0, 1.0, est, est
            return None, 0.0, est, est
        t_val = float(est / se)
        p_val = float(2.0 * stats.t.sf(abs(t_val), df))
        return t_val, p_val, float(est - t_crit * se), float(est + t_crit * se)

    t_slope, p_slope, slope_lo, slope_hi = _infer(slope, se_slope)
    t_int, p_int, int_lo, int_hi = _infer(intercept, se_intercept)
    return {
        "k": k,
        "df": int(df),
        "intercept": intercept,
        "se_intercept": float(se_intercept),
        "t_intercept": t_int,
        "p_intercept": p_int,
        "ci_low_intercept": int_lo,
        "ci_high_intercept": int_hi,
        "slope": slope,
        "se_slope": float(se_slope),
        "t_slope": t_slope,
        "p_slope": p_slope,
        "ci_low_slope": slope_lo,
        "ci_high_slope": slope_hi,
        "dispersion": float(s2),
    }


def _extract_2x2_list(
    studies: Sequence[Mapping[str, Any] | tuple[int, int, int, int]],
) -> list[tuple[str, int, int, int, int]]:
    out: list[tuple[str, int, int, int, int]] = []
    for idx, item in enumerate(studies):
        if isinstance(item, Mapping):
            raw_id = _pick_field(item, "study_id", "id", "label", "name")
            sid = (
                str(raw_id).strip()
                if raw_id is not None and str(raw_id).strip()
                else f"study_{idx + 1}"
            )
            a, b, c, d = _extract_2x2(item, sid)
            out.append((sid, a, b, c, d))
        elif isinstance(item, tuple) and len(item) == 4:
            sid = f"study_{idx + 1}"
            a = _require_int_at_least(item[0], f"{sid}.a", 0)
            b = _require_int_at_least(item[1], f"{sid}.b", 0)
            c = _require_int_at_least(item[2], f"{sid}.c", 0)
            d = _require_int_at_least(item[3], f"{sid}.d", 0)
            if a + b < 1 or c + d < 1:
                raise ValueError(f"Study '{sid}': each arm must have >= 1 participant.")
            out.append((sid, a, b, c, d))
        else:
            raise ValueError(
                f"Entry {idx} must be a 2x2 study mapping or 4-tuple (a, b, c, d)."
            )
    return out


def pustejovsky_rodgers_test(
    yi: Sequence[float],
    n1: Sequence[int],
    n2: Sequence[int],
    *,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Pustejovsky & Rodgers (2019) variance-stabilized Egger test for SMD (Hedges' g).

    Uses the variance-stabilized predictor ``W_i = sqrt((n1 + n2) / (n1 * n2))`` which is
    mathematically independent of ``g_i``, avoiding artifactual SMD-SE correlation.
    """
    conf = _require_confidence(confidence)
    if not (len(yi) == len(n1) == len(n2)):
        raise ValueError("yi, n1, and n2 must have equal length.")
    k = len(yi)
    if k < 3:
        return {
            "available": False,
            "method": "pustejovsky_rodgers_2019",
            "k": k,
            "reason": "Pustejovsky-Rodgers (2019) test requires at least k >= 3 studies.",
        }

    y_arr = np.asarray(
        [_require_finite_float(val, f"yi[{i}]") for i, val in enumerate(yi)],
        dtype=np.float64,
    )
    n1_arr = np.asarray(
        [_require_int_at_least(val, f"n1[{i}]", 1) for i, val in enumerate(n1)],
        dtype=np.float64,
    )
    n2_arr = np.asarray(
        [_require_int_at_least(val, f"n2[{i}]", 1) for i, val in enumerate(n2)],
        dtype=np.float64,
    )
    w_pred = np.sqrt((n1_arr + n2_arr) / (n1_arr * n2_arr))
    weights = 1.0 / (w_pred * w_pred)  # effective sample size n1*n2/(n1+n2)

    fit = _wls_simple_regression(w_pred, y_arr, weights, confidence=conf)
    if fit is None:
        return {
            "available": False,
            "method": "pustejovsky_rodgers_2019",
            "k": k,
            "reason": (
                "All studies have identical variance-stabilized precision W_i; "
                "Pustejovsky-Rodgers regression is not identifiable."
            ),
        }

    warnings_list: list[dict[str, Any]] = []
    if k < 10:
        warnings_list.append(
            {
                "code": "PUSTEJOVSKY_RODGERS_LOW_POWER_WARNING",
                "message": (
                    f"Pustejovsky-Rodgers test was computed on k = {k} studies (< 10); "
                    "power to detect small-study effects is limited."
                ),
            }
        )

    return {
        "available": True,
        "method": "pustejovsky_rodgers_2019",
        "predictor": "sqrt((n1+n2)/(n1*n2))",
        "k": k,
        "df": fit["df"],
        # In Egger SND-vs-precision form (g/W = b0 + b1*(1/W)), b0 == WLS slope on W_i
        "intercept": fit["slope"],
        "asymmetry_slope": fit["slope"],
        "slope": fit["intercept"],
        "limit_estimate": fit["intercept"],
        "se": fit["se_slope"],
        "t": fit["t_slope"],
        "p": fit["p_slope"],
        "confidence": conf,
        "ci_low": fit["ci_low_slope"],
        "ci_high": fit["ci_high_slope"],
        "dispersion": fit["dispersion"],
        "warnings": warnings_list,
    }


def peters_test(
    studies: Sequence[Mapping[str, Any] | tuple[int, int, int, int]],
    *,
    confidence: float = 0.95,
    continuity_correction: float = 0.5,
) -> dict[str, Any]:
    """Peters et al. (2006, JAMA 295:676) regression test for binary log odds ratios.

    Regresses ``log(OR_i)`` on ``1 / N_i`` weighted by ``(a_i + c_i)(b_i + d_i) / N_i``.
    """
    conf = _require_confidence(confidence)
    cc = _require_finite_float(continuity_correction, "continuity_correction")
    if cc <= 0.0:
        raise ValueError(f"continuity_correction must be > 0; got {cc!r}.")
    rows = _extract_2x2_list(studies)
    k_total = len(rows)

    x_list: list[float] = []
    y_list: list[float] = []
    w_list: list[float] = []
    excluded = 0
    for _sid, a, b, c, d in rows:
        n_tot = a + b + c + d
        m1 = a + c
        m0 = b + d
        if m1 == 0 or m0 == 0:
            excluded += 1
            continue
        if a == 0 or b == 0 or c == 0 or d == 0:
            af, bf, cf, df_c = a + cc, b + cc, c + cc, d + cc
        else:
            af, bf, cf, df_c = float(a), float(b), float(c), float(d)
        y_list.append(math.log((af * df_c) / (bf * cf)))
        x_list.append(1.0 / float(n_tot))
        w_list.append(float(m1 * m0) / float(n_tot))

    if len(y_list) < 3:
        return {
            "available": False,
            "method": "peters_2006",
            "k": len(y_list),
            "k_total": k_total,
            "k_excluded_zero_margin": excluded,
            "reason": "Peters' (2006) test requires at least k >= 3 informative binary studies.",
        }

    fit = _wls_simple_regression(
        np.asarray(x_list, dtype=np.float64),
        np.asarray(y_list, dtype=np.float64),
        np.asarray(w_list, dtype=np.float64),
        confidence=conf,
    )
    if fit is None:
        return {
            "available": False,
            "method": "peters_2006",
            "k": len(y_list),
            "k_total": k_total,
            "k_excluded_zero_margin": excluded,
            "reason": (
                "All informative studies have identical total sample size N; "
                "Peters' 1/N regression slope is not identifiable."
            ),
        }

    return {
        "available": True,
        "method": "peters_2006",
        "predictor": "1/N",
        "k": fit["k"],
        "k_total": k_total,
        "k_excluded_zero_margin": excluded,
        "df": fit["df"],
        "slope": fit["slope"],
        "bias": fit["slope"],
        "intercept": fit["intercept"],
        "se": fit["se_slope"],
        "t": fit["t_slope"],
        "p": fit["p_slope"],
        "confidence": conf,
        "ci_low": fit["ci_low_slope"],
        "ci_high": fit["ci_high_slope"],
        "dispersion": fit["dispersion"],
    }


def harbord_test(
    studies: Sequence[Mapping[str, Any] | tuple[int, int, int, int]],
    *,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Harbord, Egger & Sterne (2006, Stat. Med. 25:3443) modified score test for binary OR.

    Regresses ``Z_i / sqrt(V_i)`` on ``sqrt(V_i)`` using exact hypergeometric score ``Z_i``
    and Fisher information ``V_i`` with zero continuity correction.
    """
    conf = _require_confidence(confidence)
    rows = _extract_2x2_list(studies)
    k_total = len(rows)

    x_list: list[float] = []
    y_list: list[float] = []
    excluded = 0
    for _sid, a, b, c, d in rows:
        n1 = a + b
        n2 = c + d
        n_tot = n1 + n2
        m1 = a + c
        m0 = b + d
        if m1 == 0 or m0 == 0 or n_tot <= 1:
            excluded += 1
            continue
        v_i = float(n1 * n2 * m1 * m0) / float((n_tot * n_tot) * (n_tot - 1))
        if v_i <= 0.0:
            excluded += 1
            continue
        z_i = float(a * d - b * c) / float(n_tot)
        sv = math.sqrt(v_i)
        x_list.append(sv)
        y_list.append(z_i / sv)

    if len(y_list) < 3:
        return {
            "available": False,
            "method": "harbord_2006",
            "k": len(y_list),
            "k_total": k_total,
            "k_excluded_zero_var": excluded,
            "reason": "Harbord's (2006) score test requires at least k >= 3 informative studies.",
        }

    x_arr = np.asarray(x_list, dtype=np.float64)
    y_arr = np.asarray(y_list, dtype=np.float64)
    fit = _wls_simple_regression(x_arr, y_arr, np.ones_like(x_arr), confidence=conf)
    if fit is None:
        return {
            "available": False,
            "method": "harbord_2006",
            "k": len(y_list),
            "k_total": k_total,
            "k_excluded_zero_var": excluded,
            "reason": (
                "All informative studies have identical score information V_i; "
                "Harbord's score intercept is not identifiable."
            ),
        }

    return {
        "available": True,
        "method": "harbord_2006",
        "k": fit["k"],
        "k_total": k_total,
        "k_excluded_zero_var": excluded,
        "df": fit["df"],
        "intercept": fit["intercept"],
        "bias": fit["intercept"],
        "slope": fit["slope"],
        "se": fit["se_intercept"],
        "t": fit["t_intercept"],
        "p": fit["p_intercept"],
        "confidence": conf,
        "ci_low": fit["ci_low_intercept"],
        "ci_high": fit["ci_high_intercept"],
        "dispersion": fit["dispersion"],
    }


def pet_peese_test(
    yi: Sequence[float],
    vi: Sequence[float],
    *,
    confidence: float = 0.95,
    pet_alpha: float = 0.10,
    back_transform: str | None = None,
) -> dict[str, Any]:
    """Stanley & Doucouliagos (2014) conditional PET-PEESE bias-adjusted estimator.

    Selects PEESE when PET rejects ``H0: beta_0 = 0`` at ``pet_alpha`` (default ``0.10``
    two-sided, matching one-sided 0.05 in Stanley & Doucouliagos 2014); otherwise selects PET.
    """
    conf = _require_confidence(confidence)
    p_alpha = _require_confidence(1.0 - pet_alpha)
    pet_thresh = 1.0 - p_alpha
    y, v = _validate_yi_vi(yi, vi)
    k = int(y.size)
    if k < 3:
        return {
            "available": False,
            "method": "pet_peese_2014",
            "k": k,
            "reason": "PET-PEESE requires at least k >= 3 studies.",
        }

    sei = np.sqrt(v)
    w = 1.0 / v
    fit_pet = _wls_simple_regression(sei, y, w, confidence=conf)
    fit_peese = _wls_simple_regression(v, y, w, confidence=conf)
    if fit_pet is None or fit_peese is None:
        return {
            "available": False,
            "method": "pet_peese_2014",
            "k": k,
            "reason": (
                "All studies have identical sampling variances; PET-PEESE is not identifiable."
            ),
        }

    pet_block: dict[str, Any] = {
        "estimate": fit_pet["intercept"],
        "se": fit_pet["se_intercept"],
        "t": fit_pet["t_intercept"],
        "df": fit_pet["df"],
        "p": fit_pet["p_intercept"],
        "ci_low": fit_pet["ci_low_intercept"],
        "ci_high": fit_pet["ci_high_intercept"],
        "bias_slope": fit_pet["slope"],
        "bias_se": fit_pet["se_slope"],
        "bias_p": fit_pet["p_slope"],
        "dispersion": fit_pet["dispersion"],
    }
    peese_block: dict[str, Any] = {
        "estimate": fit_peese["intercept"],
        "se": fit_peese["se_intercept"],
        "t": fit_peese["t_intercept"],
        "df": fit_peese["df"],
        "p": fit_peese["p_intercept"],
        "ci_low": fit_peese["ci_low_intercept"],
        "ci_high": fit_peese["ci_high_intercept"],
        "bias_slope": fit_peese["slope"],
        "bias_se": fit_peese["se_slope"],
        "bias_p": fit_peese["p_slope"],
        "dispersion": fit_peese["dispersion"],
    }
    bt_pet = _back_transform_interval(
        estimate=pet_block["estimate"],
        low=pet_block["ci_low"],
        high=pet_block["ci_high"],
        transform=back_transform,
    )
    if bt_pet is not None:
        pet_block["back_transformed"] = bt_pet
    bt_peese = _back_transform_interval(
        estimate=peese_block["estimate"],
        low=peese_block["ci_low"],
        high=peese_block["ci_high"],
        transform=back_transform,
    )
    if bt_peese is not None:
        peese_block["back_transformed"] = bt_peese

    mu_fe_unadj, _sw_fe, _q_fe, _w_fe = _weighted_summary(y, v, 0.0)
    pet_est_val = float(pet_block["estimate"])
    same_direction = (
        True
        if abs(mu_fe_unadj) <= _ZERO_TOL
        else (pet_est_val * mu_fe_unadj > 0.0)
    )
    selected_model: Literal["pet", "peese"] = (
        "peese" if (float(pet_block["p"]) < pet_thresh and same_direction) else "pet"
    )
    chosen = peese_block if selected_model == "peese" else pet_block
    out: dict[str, Any] = {
        "available": True,
        "method": "pet_peese_2014",
        "k": k,
        "df": int(k - 2),
        "confidence": conf,
        "pet_alpha": float(pet_thresh),
        "selected_model": selected_model,
        "selected_estimate": chosen["estimate"],
        "selected_se": chosen["se"],
        "selected_p": chosen["p"],
        "selected_ci_low": chosen["ci_low"],
        "selected_ci_high": chosen["ci_high"],
        "pet": pet_block,
        "peese": peese_block,
    }
    if "back_transformed" in chosen:
        out["back_transformed"] = dict(chosen["back_transformed"])
    return out


def mathur_vanderweele_sensitivity(
    yi: Sequence[float],
    vi: Sequence[float],
    *,
    estimator: Tau2Estimator = "reml",
    ci_method: MetaCiMethod = "mkh",
    confidence: float = 0.95,
    alpha_select: float = 0.05,
    q_target: float = 0.0,
    favor_positive: bool | None = None,
    back_transform: str | None = None,
) -> dict[str, Any]:
    """Mathur & VanderWeele (2020, JRSS-C 69:1091) Worst-Case Meta-Analysis and S-value.

    Computes:
      1. Worst-case (non-affirmative only) pooled estimate (limiting case ``eta -> inf``).
      2. ``s_value_null``: selection ratio ``eta`` (how many times more likely affirmative
         studies must be published than non-affirmative studies) to attenuate the pooled
         estimate to ``q_target`` (default ``0.0``). ``None`` (with ``null_attainable=False``)
         when no finite selection bias can explain away the effect.
      3. ``s_value_ci``: selection ratio ``eta`` to shift the CI bound to ``q_target``.
    """
    if estimator not in VALID_ESTIMATORS:
        raise ValueError(f"Unsupported estimator {estimator!r}.")
    if ci_method not in VALID_CI_METHODS:
        raise ValueError(f"Unsupported ci_method {ci_method!r}.")
    conf = _require_confidence(confidence)
    a_sel = _require_finite_float(alpha_select, "alpha_select")
    if not (0.0 < a_sel < 1.0):
        raise ValueError(f"alpha_select must satisfy 0 < alpha_select < 1; got {a_sel!r}.")
    q_val = _require_finite_float(q_target, "q_target")
    y, v = _validate_yi_vi(yi, vi)
    k = int(y.size)

    unadj_fit = _fit_re_core(y, v, estimator=estimator, ci_method=ci_method, confidence=conf)
    mu_unadj = float(unadj_fit["estimate"])
    if favor_positive is None:
        fav_pos = bool(mu_unadj >= q_val)
    else:
        if not isinstance(favor_positive, bool):
            raise ValueError("favor_positive must be a boolean or None.")
        fav_pos = favor_positive

    sign = 1.0 if fav_pos else -1.0
    y_w = sign * y
    q_w = sign * q_val
    sei = np.sqrt(v)
    z_sel = float(stats.norm.ppf(1.0 - a_sel / 2.0))
    aff_mask = (y_w / sei) >= z_sel
    non_aff_mask = ~aff_mask
    k_aff = int(np.sum(aff_mask))
    k_non_aff = int(np.sum(non_aff_mask))

    alpha_ci = 1.0 - conf
    z_ci = float(stats.norm.ppf(1.0 - alpha_ci / 2.0))
    t_ci_df = max(1, k - 1)
    t_ci = float(stats.t.ppf(1.0 - alpha_ci / 2.0, t_ci_df))

    # 1. Worst-case (non-affirmative only) meta-analysis
    worst_case: dict[str, Any]
    if k_non_aff == 0:
        worst_case = {
            "available": False,
            "k_non_affirmative": 0,
            "reason": "No non-affirmative studies present; worst-case meta-analysis is undefined.",
        }
    elif k_non_aff == 1:
        y_na = float(y[non_aff_mask][0])
        v_na = float(v[non_aff_mask][0])
        se_na = math.sqrt(v_na)
        lo_na = y_na - z_ci * se_na
        hi_na = y_na + z_ci * se_na
        p_na = float(2.0 * stats.norm.sf(abs(y_na / se_na)))
        worst_case = {
            "available": True,
            "k_non_affirmative": 1,
            "estimate": y_na,
            "se": se_na,
            "p": p_na,
            "ci_low": lo_na,
            "ci_high": hi_na,
            "tau2": None,
        }
        bt_wc = _back_transform_interval(
            estimate=y_na, low=lo_na, high=hi_na, transform=back_transform
        )
        if bt_wc is not None:
            worst_case["back_transformed"] = bt_wc
    else:
        wc_fit = _fit_re_core(
            y[non_aff_mask],
            v[non_aff_mask],
            estimator=estimator,
            ci_method=ci_method,
            confidence=conf,
        )
        worst_case = {
            "available": True,
            "k_non_affirmative": k_non_aff,
            "estimate": wc_fit["estimate"],
            "se": wc_fit["se"],
            "p": wc_fit["p"],
            "ci_low": wc_fit["ci_low"],
            "ci_high": wc_fit["ci_high"],
            "tau2": wc_fit["tau2"],
        }
        bt_wc = _back_transform_interval(
            estimate=wc_fit["estimate"],
            low=wc_fit["ci_low"],
            high=wc_fit["ci_high"],
            transform=back_transform,
        )
        if bt_wc is not None:
            worst_case["back_transformed"] = bt_wc

    # 2. Mathur & VanderWeele (2020) IPSW weighted RE estimator for selection ratio eta >= 1
    def _ipsw_eval(eta: float) -> tuple[float, float, float, float]:
        s_vec = np.where(aff_mask, 1.0, float(eta))
        s_sum = float(np.sum(s_vec))
        s_norm = s_vec / s_sum
        denom_t2 = 1.0 - float(np.dot(s_norm, s_norm))
        if denom_t2 > 1e-12:
            y_bar = float(np.dot(s_norm, y_w))
            num_t2 = float(
                np.dot(s_norm, (y_w - y_bar) ** 2) - np.dot(s_norm * (1.0 - s_norm), v)
            )
            tau2_eta = max(0.0, num_t2 / denom_t2)
        else:
            tau2_eta = 0.0
        w_eta = s_vec / (v + tau2_eta)
        sum_w = float(np.sum(w_eta))
        est = float(np.dot(w_eta, y_w) / sum_w)
        resid = y_w - est
        var_model = float(np.dot(w_eta * w_eta, v + tau2_eta)) / (sum_w * sum_w)
        var_sand = (
            (float(k) / float(k - 1))
            * float(np.dot(w_eta * w_eta, resid * resid))
            / (sum_w * sum_w)
        )
        se_rob = math.sqrt(max(var_sand, var_model))
        ci_lower = est - t_ci * se_rob
        return est, se_rob, ci_lower, tau2_eta

    def _ipsw_limit_inf() -> tuple[float, float, float]:
        if k_non_aff == 0:
            est1, se1, lo1, _ = _ipsw_eval(1.0)
            return est1, se1, lo1
        y_na_w = y_w[non_aff_mask]
        v_na = v[non_aff_mask]
        if k_non_aff == 1:
            est_l = float(y_na_w[0])
            se_l = math.sqrt(float(v_na[0]))
            return est_l, se_l, est_l - z_ci * se_l
        s_norm = np.full(k_non_aff, 1.0 / float(k_non_aff), dtype=np.float64)
        denom_t2 = 1.0 - 1.0 / float(k_non_aff)
        y_bar = float(np.mean(y_na_w))
        num_t2 = float(
            np.dot(s_norm, (y_na_w - y_bar) ** 2) - np.dot(s_norm * (1.0 - s_norm), v_na)
        )
        tau2_inf = max(0.0, num_t2 / denom_t2)
        w_inf = 1.0 / (v_na + tau2_inf)
        sum_w = float(np.sum(w_inf))
        est_l = float(np.dot(w_inf, y_na_w) / sum_w)
        resid = y_na_w - est_l
        var_model = float(np.dot(w_inf * w_inf, v_na + tau2_inf)) / (sum_w * sum_w)
        var_sand = (
            (float(k_non_aff) / float(k_non_aff - 1))
            * float(np.dot(w_inf * w_inf, resid * resid))
            / (sum_w * sum_w)
        )
        se_l = math.sqrt(max(var_sand, var_model))
        t_na = float(stats.t.ppf(1.0 - alpha_ci / 2.0, max(1, k_non_aff - 1)))
        return est_l, se_l, est_l - t_na * se_l

    est_1, _se_1, ci_lo_1, _ = _ipsw_eval(1.0)
    est_inf, _se_inf, _ci_lo_inf = _ipsw_limit_inf()

    # Exact FE closed-form S-value (Mathur & VanderWeele 2020, Theorem 1)
    u_fe = 1.0 / v
    u1 = float(np.sum(u_fe[aff_mask])) if k_aff > 0 else 0.0
    y1 = float(np.dot(u_fe[aff_mask], y_w[aff_mask])) if k_aff > 0 else 0.0
    u0 = float(np.sum(u_fe[non_aff_mask])) if k_non_aff > 0 else 0.0
    y0 = float(np.dot(u_fe[non_aff_mask], y_w[non_aff_mask])) if k_non_aff > 0 else 0.0
    fe_at_1 = (y1 + y0) / (u1 + u0)
    s_value_null_fe: float | None
    if fe_at_1 <= q_w:
        s_value_null_fe = 1.0
    elif u0 <= 0.0 or (y0 / u0) > q_w or (q_w * u0 - y0) <= _ZERO_TOL:
        s_value_null_fe = None
    else:
        raw_s_fe = (y1 - q_w * u1) / (q_w * u0 - y0)
        s_value_null_fe = float(max(1.0, raw_s_fe)) if math.isfinite(raw_s_fe) else None

    # RE S-value for point estimate
    s_value_null: float | None
    null_attainable: bool
    if est_1 <= q_w:
        s_value_null = 1.0
        null_attainable = True
    elif k_non_aff == 0 or k_aff == 0 or est_inf > q_w:
        s_value_null = None
        null_attainable = False
    else:
        hi = 2.0
        while _ipsw_eval(hi)[0] > q_w and hi < 1e12:
            hi *= 4.0
        if _ipsw_eval(hi)[0] > q_w:
            s_value_null = None
            null_attainable = False
        else:
            root_est = optimize.brentq(
                lambda eta: _ipsw_eval(float(eta))[0] - q_w,
                1.0,
                hi,
                xtol=1e-10,
                rtol=1e-10,
                maxiter=200,
            )
            s_value_null = float(max(1.0, float(root_est)))
            null_attainable = True

    # RE S-value for CI lower bound
    s_value_ci: float | None
    ci_null_attainable: bool
    if ci_lo_1 <= q_w:
        s_value_ci = 1.0
        ci_null_attainable = True
    elif k_non_aff == 0 or k_aff == 0:
        s_value_ci = None
        ci_null_attainable = False
    else:
        hi_ci = 2.0
        while _ipsw_eval(hi_ci)[2] > q_w and hi_ci < 1e12:
            hi_ci *= 4.0
        if _ipsw_eval(hi_ci)[2] > q_w:
            s_value_ci = None
            ci_null_attainable = False
        else:
            root_ci = optimize.brentq(
                lambda eta: _ipsw_eval(float(eta))[2] - q_w,
                1.0,
                hi_ci,
                xtol=1e-10,
                rtol=1e-10,
                maxiter=200,
            )
            s_value_ci = float(max(1.0, float(root_ci)))
            ci_null_attainable = True

    eta_curve: list[dict[str, Any]] = []
    for eta_val in (1.0, 2.0, 5.0, 10.0):
        e_w, se_e, _lo_e, t2_e = _ipsw_eval(eta_val)
        est_orig = float(sign * e_w)
        ci_l_orig = float(est_orig - t_ci * se_e)
        ci_h_orig = float(est_orig + t_ci * se_e)
        eta_curve.append(
            {
                "eta": eta_val,
                "estimate": est_orig,
                "se": float(se_e),
                "ci_low": ci_l_orig,
                "ci_high": ci_h_orig,
                "tau2": float(t2_e),
            }
        )

    return {
        "available": True,
        "method": "mathur_vanderweele_2020",
        "k": k,
        "k_affirmative": k_aff,
        "k_non_affirmative": k_non_aff,
        "favor_positive": fav_pos,
        "alpha_select": a_sel,
        "q_target": q_val,
        "confidence": conf,
        "worst_case": worst_case,
        "s_value_null": s_value_null,
        "s_value_null_fe": s_value_null_fe,
        "null_attainable": null_attainable,
        "s_value_ci": s_value_ci,
        "ci_null_attainable": ci_null_attainable,
        "eta_curve": eta_curve,
    }


def walsh_fragility_index(
    a: int,
    b: int,
    c: int,
    d: int,
    *,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Single-RCT Walsh et al. (2014, JCE 67:622) Fragility Index via Fisher's exact test."""
    a_i = _require_int_at_least(a, "a", 0)
    b_i = _require_int_at_least(b, "b", 0)
    c_i = _require_int_at_least(c, "c", 0)
    d_i = _require_int_at_least(d, "d", 0)
    n1 = a_i + b_i
    n2 = c_i + d_i
    if n1 < 1 or n2 < 1:
        raise ValueError(f"Each arm must have >= 1 participant (n1={n1}, n2={n2}).")
    alpha_f = _require_finite_float(alpha, "alpha")
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must satisfy 0 < alpha < 1; got {alpha!r}.")

    n_total = n1 + n2
    p0 = float(stats.fisher_exact([[a_i, b_i], [c_i, d_i]], alternative="two-sided").pvalue)
    init_tab = {"a": a_i, "b": b_i, "c": c_i, "d": d_i}
    if p0 >= alpha_f:
        return {
            "method": "walsh_2014",
            "fragility_index": 0,
            "fragility_quotient": 0.0,
            "n_total": n_total,
            "significant_at_baseline": False,
            "alpha": alpha_f,
            "p_initial": p0,
            "p_final": p0,
            "modified_arm": None,
            "initial_table": init_tab,
            "final_table": dict(init_tab),
        }

    # Add events (subtract non-events) in the arm with lower event rate (equals fewer events
    # when arm sizes are balanced; handles unequal arms without moving away from the null).
    rate1 = a_i / float(n1)
    rate2 = c_i / float(n2)
    cur_a, cur_b, cur_c, cur_d = a_i, b_i, c_i, d_i
    if rate1 <= rate2:
        mod_arm = "arm1"
        fi = 0
        p_cur = p0
        while p_cur < alpha_f and cur_b > 0:
            cur_a += 1
            cur_b -= 1
            fi += 1
            p_cur = float(
                stats.fisher_exact([[cur_a, cur_b], [cur_c, cur_d]], alternative="two-sided").pvalue
            )
    else:
        mod_arm = "arm2"
        fi = 0
        p_cur = p0
        while p_cur < alpha_f and cur_d > 0:
            cur_c += 1
            cur_d -= 1
            fi += 1
            p_cur = float(
                stats.fisher_exact([[cur_a, cur_b], [cur_c, cur_d]], alternative="two-sided").pvalue
            )

    return {
        "method": "walsh_2014",
        "fragility_index": int(fi),
        "fragility_quotient": float(fi / float(n_total)),
        "n_total": int(n_total),
        "significant_at_baseline": True,
        "alpha": alpha_f,
        "p_initial": p0,
        "p_final": float(p_cur),
        "modified_arm": mod_arm,
        "initial_table": init_tab,
        "final_table": {"a": cur_a, "b": cur_b, "c": cur_c, "d": cur_d},
    }


def _binary_cell_yi_vi(
    a: int,
    b: int,
    c: int,
    d: int,
    measure: ResolvedMeasure,
    cc: float,
) -> tuple[float, float]:
    if measure == "log_or":
        if a == 0 or b == 0 or c == 0 or d == 0:
            af, bf, cf, df_c = a + cc, b + cc, c + cc, d + cc
        else:
            af, bf, cf, df_c = float(a), float(b), float(c), float(d)
        return math.log((af * df_c) / (bf * cf)), 1.0 / af + 1.0 / bf + 1.0 / cf + 1.0 / df_c
    if measure == "log_rr":
        if a == 0 or b == 0 or c == 0 or d == 0:
            af, bf, cf, df_c = a + cc, b + cc, c + cc, d + cc
        else:
            af, bf, cf, df_c = float(a), float(b), float(c), float(d)
        n1f = af + bf
        n2f = cf + df_c
        return math.log((af / n1f) / (cf / n2f)), (bf / (af * n1f)) + (df_c / (cf * n2f))
    n1f = float(a + b)
    n2f = float(c + d)
    p1 = a / n1f
    p2 = c / n2f
    vi = p1 * (1.0 - p1) / n1f + p2 * (1.0 - p2) / n2f
    if vi <= 0.0:
        af, bf, cf, df_c = a + cc, b + cc, c + cc, d + cc
        n1f = af + bf
        n2f = cf + df_c
        p1 = af / n1f
        p2 = cf / n2f
        vi = p1 * (1.0 - p1) / n1f + p2 * (1.0 - p2) / n2f
    return p1 - p2, vi


def meta_fragility_index(
    studies: Sequence[Mapping[str, Any] | tuple[int, int, int, int]],
    *,
    measure: Literal["log_or", "log_rr", "rd"] = "log_or",
    estimator: Tau2Estimator = "reml",
    ci_method: MetaCiMethod = "mkh",
    confidence: float = 0.95,
    continuity_correction: float = 0.5,
    max_iter: int = 50,
) -> dict[str, Any]:
    """Atal et al. (2019, JCE 111:91) Meta-Analytic Fragility Index (MFI) for binary outcomes."""
    if measure not in {"log_or", "log_rr", "rd"}:
        raise ValueError(
            f"MFI applies to binary measures ('log_or', 'log_rr', 'rd'); got {measure!r}."
        )
    if estimator not in VALID_ESTIMATORS:
        raise ValueError(f"Unsupported estimator {estimator!r}.")
    if ci_method not in VALID_CI_METHODS:
        raise ValueError(f"Unsupported ci_method {ci_method!r}.")
    conf = _require_confidence(confidence)
    cc = _require_finite_float(continuity_correction, "continuity_correction")
    if cc <= 0.0:
        raise ValueError(f"continuity_correction must be > 0; got {cc!r}.")
    max_steps = _require_int_at_least(max_iter, "max_iter", 1)

    rows = _extract_2x2_list(studies)
    k = len(rows)
    if k < 2:
        return {
            "available": False,
            "method": "atal_2019_mfi",
            "reason": "Meta-analytic fragility index requires at least k >= 2 binary studies.",
        }

    ids = [r[0] for r in rows]
    counts: list[list[int]] = [[r[1], r[2], r[3], r[4]] for r in rows]
    total_n = int(sum(c[0] + c[1] + c[2] + c[3] for c in counts))

    y = np.empty(k, dtype=np.float64)
    v = np.empty(k, dtype=np.float64)
    for i, (a, b, c, d) in enumerate(counts):
        yi_v, vi_v = _binary_cell_yi_vi(a, b, c, d, measure, cc)
        y[i] = yi_v
        v[i] = vi_v

    fit0 = _fit_re_core(y, v, estimator=estimator, ci_method=ci_method, confidence=conf)
    ci0_lo = float(fit0["ci_low"])
    ci0_hi = float(fit0["ci_high"])
    p0 = float(fit0["p"])
    sig0 = bool(ci0_lo > 0.0 or ci0_hi < 0.0)

    if not sig0:
        return {
            "available": True,
            "method": "atal_2019_mfi",
            "measure": measure,
            "estimator": estimator,
            "ci_method": ci_method,
            "mfi": 0,
            "fragility_quotient": 0.0,
            "total_participants": total_n,
            "significant_at_baseline": False,
            "direction": "already_nonsig",
            "ci_initial": [ci0_lo, ci0_hi],
            "ci_final": [ci0_lo, ci0_hi],
            "p_initial": p0,
            "p_final": p0,
            "converged": True,
            "max_iter_reached": False,
            "study_modifications": {},
        }

    is_pos = ci0_lo > 0.0
    mods: dict[str, dict[str, int]] = {}
    cur_lo, cur_hi, cur_p = ci0_lo, ci0_hi, p0
    cur_tau2 = float(fit0["tau2"])
    df_int = k - 1
    alpha_ci = 1.0 - conf
    crit_val = (
        float(stats.t.ppf(1.0 - alpha_ci / 2.0, df_int))
        if ci_method == "mkh"
        else float(stats.norm.ppf(1.0 - alpha_ci / 2.0))
    )
    mfi = 0
    converged = False

    def _fast_ci_bounds(tau2_hint: float) -> tuple[float, float, float]:
        sc = _scale_factor(y, v)
        inv_sqrt_sc = 1.0 / math.sqrt(sc)
        ys = y * inv_sqrt_sc
        vs = v / sc
        if estimator == "dl":
            t2_s = _tau2_dl_scaled(ys, vs)
        elif estimator == "pm":
            t2_s = _tau2_pm_scaled(ys, vs)
        elif estimator == "reml":
            t2_s = _tau2_reml_warm_scaled(ys, vs, tau2_hint / sc)
        else:
            t2_s = _tau2_sj_scaled(ys, vs)
        t2 = max(0.0, float(t2_s * sc))
        mu_c, sum_w_c, q_re_c, _w_c = _weighted_summary(y, v, t2)
        if ci_method == "mkh":
            q_star_c = max(1.0, q_re_c / float(df_int))
            se_c = math.sqrt(q_star_c / sum_w_c)
        else:
            se_c = math.sqrt(1.0 / sum_w_c)
        return float(mu_c - crit_val * se_c), float(mu_c + crit_val * se_c), t2

    for _step in range(max_steps):
        best_choice: (
            tuple[int, int, tuple[int, int, int, int], float, float, float, float, float] | None
        ) = None
        for i in range(k):
            a, b, c, d = counts[i]
            candidates: list[tuple[int, tuple[int, int, int, int]]] = []
            if is_pos:
                if a > 0:
                    candidates.append((1, (a - 1, b + 1, c, d)))
                if d > 0:
                    candidates.append((2, (a, b, c + 1, d - 1)))
            else:
                if b > 0:
                    candidates.append((1, (a + 1, b - 1, c, d)))
                if c > 0:
                    candidates.append((2, (a, b, c - 1, d + 1)))

            for arm_idx, cand_abcd in candidates:
                y_new, v_new = _binary_cell_yi_vi(
                    cand_abcd[0], cand_abcd[1], cand_abcd[2], cand_abcd[3], measure, cc
                )
                old_y, old_v = y[i], v[i]
                y[i] = y_new
                v[i] = v_new
                c_lo, c_hi, c_t2 = _fast_ci_bounds(cur_tau2)
                y[i] = old_y
                v[i] = old_v
                if best_choice is None:
                    best_choice = (i, arm_idx, cand_abcd, y_new, v_new, c_lo, c_hi, c_t2)
                elif is_pos:
                    if c_lo < best_choice[5]:
                        best_choice = (i, arm_idx, cand_abcd, y_new, v_new, c_lo, c_hi, c_t2)
                else:
                    if c_hi > best_choice[6]:
                        best_choice = (i, arm_idx, cand_abcd, y_new, v_new, c_lo, c_hi, c_t2)

        if best_choice is None:
            break
        bi, barm, babcd, by_new, bv_new, _clo, _chi, ct2 = best_choice
        counts[bi] = [babcd[0], babcd[1], babcd[2], babcd[3]]
        y[bi] = by_new
        v[bi] = bv_new
        step_fit = _fit_re_core(
            y, v, estimator=estimator, ci_method=ci_method, confidence=conf, tau2_override=ct2
        )
        cur_lo = float(step_fit["ci_low"])
        cur_hi = float(step_fit["ci_high"])
        cur_p = float(step_fit["p"])
        cur_tau2 = float(step_fit["tau2"])
        mfi += 1
        sid = ids[bi]
        rec = mods.setdefault(
            sid, {"arm1_events_delta": 0, "arm2_events_delta": 0, "total_changes": 0}
        )
        if barm == 1:
            rec["arm1_events_delta"] += -1 if is_pos else 1
        else:
            rec["arm2_events_delta"] += 1 if is_pos else -1
        rec["total_changes"] += 1

        if (is_pos and cur_lo <= 0.0) or ((not is_pos) and cur_hi >= 0.0):
            converged = True
            break

    return {
        "available": True,
        "method": "atal_2019_mfi",
        "measure": measure,
        "estimator": estimator,
        "ci_method": ci_method,
        "mfi": int(mfi),
        "fragility_quotient": float(mfi / float(total_n)) if total_n > 0 else 0.0,
        "total_participants": total_n,
        "significant_at_baseline": True,
        "direction": "sig_to_nonsig",
        "ci_initial": [ci0_lo, ci0_hi],
        "ci_final": [cur_lo, cur_hi],
        "p_initial": p0,
        "p_final": cur_p,
        "converged": converged,
        "max_iter_reached": bool((not converged) and mfi >= max_steps),
        "study_modifications": mods,
    }


# ---------------------------------------------------------------------------
# 1.6 Rare-event binary pooling, subgroups, meta-regression, CHE-RVE,
#     cumulative meta-analysis, and OIS / D^2-adjusted RIS
# ---------------------------------------------------------------------------


def mantel_haenszel_pool(
    studies: Sequence[Mapping[str, Any] | tuple[int, int, int, int]],
    *,
    measure: Literal["log_or", "log_rr", "rd"] = "log_or",
    confidence: float = 0.95,
    exclude_double_zero: bool = False,
) -> dict[str, Any]:
    """Zero-continuity-correction Mantel-Haenszel pooling (RBG 1986 / GR 1985 variance)."""
    if measure not in {"log_or", "log_rr", "rd"}:
        raise ValueError(
            f"Mantel-Haenszel pooling supports 'log_or', 'log_rr', or 'rd'; got {measure!r}."
        )
    conf = _require_confidence(confidence)
    z_crit = float(stats.norm.ppf(1.0 - (1.0 - conf) / 2.0))
    rows = _extract_2x2_list(studies)
    k_total = len(rows)
    if k_total < 2:
        raise ValueError(f"Mantel-Haenszel pooling requires k >= 2 studies; got {k_total}.")

    dz_ids = [sid for sid, a, _b, c, _d in rows if a == 0 and c == 0]
    active = [r for r in rows if not (exclude_double_zero and r[1] == 0 and r[3] == 0)]
    excluded_dz = list(dz_ids) if exclude_double_zero else []

    if len(active) < 1:
        return {
            "available": False,
            "method": "mh",
            "measure": measure,
            "zero_continuity_correction": True,
            "k_total": k_total,
            "k_informative": 0,
            "double_zero_count": len(dz_ids),
            "double_zero_study_ids": dz_ids,
            "excluded_double_zero_studies": excluded_dz,
            "reason": "No studies remain after excluding double-zero trials.",
        }

    # Cochran-Mantel-Haenszel exact test statistic
    sum_oe = 0.0
    sum_v_cmh = 0.0
    for _sid, a, b, c, d in active:
        n1_i = a + b
        n2_i = c + d
        n_tot_i = n1_i + n2_i
        m1_i = a + c
        m0_i = b + d
        if n_tot_i > 1 and m1_i > 0 and m0_i > 0:
            sum_oe += float(a) - float(n1_i * m1_i) / float(n_tot_i)
            sum_v_cmh += float(n1_i * n2_i * m1_i * m0_i) / float(
                (n_tot_i * n_tot_i) * (n_tot_i - 1)
            )

    q_cmh = float((sum_oe * sum_oe) / sum_v_cmh) if sum_v_cmh > 0.0 else 0.0
    p_cmh = float(stats.chi2.sf(q_cmh, 1)) if sum_v_cmh > 0.0 else 1.0

    back_transform, bt_label = _back_transform_spec(measure)

    if measure == "log_or":
        r_sum = 0.0
        s_sum = 0.0
        pr_sum = 0.0
        ps_qr_sum = 0.0
        qs_sum = 0.0
        k_inf = 0
        for _sid, a, b, c, d in active:
            n_tot_f = float(a + b + c + d)
            r_i = float(a * d) / n_tot_f
            s_i = float(b * c) / n_tot_f
            if r_i > 0.0 or s_i > 0.0:
                k_inf += 1
            p_i = float(a + d) / n_tot_f
            q_i = float(b + c) / n_tot_f
            r_sum += r_i
            s_sum += s_i
            pr_sum += p_i * r_i
            ps_qr_sum += p_i * s_i + q_i * r_i
            qs_sum += q_i * s_i
        if r_sum <= 0.0 or s_sum <= 0.0:
            return {
                "available": False,
                "method": "mh",
                "measure": measure,
                "zero_continuity_correction": True,
                "k_total": k_total,
                "k_informative": k_inf,
                "double_zero_count": len(dz_ids),
                "double_zero_study_ids": dz_ids,
                "excluded_double_zero_studies": excluded_dz,
                "reason": (
                    "Mantel-Haenszel OR is undefined because pooled R or S equals zero "
                    "(all events concentrated in one arm)."
                ),
            }
        est = math.log(r_sum / s_sum)
        # Robins, Breslow & Greenland (1986, Biometrics 42:311-323) exact variance
        var_mh = (
            pr_sum / (2.0 * r_sum * r_sum)
            + ps_qr_sum / (2.0 * r_sum * s_sum)
            + qs_sum / (2.0 * s_sum * s_sum)
        )
        variance_method = "robins_breslow_greenland_1986"
    elif measure == "log_rr":
        r_sum = 0.0
        s_sum = 0.0
        p_num = 0.0
        k_inf = 0
        for _sid, a, b, c, d in active:
            n1_f = float(a + b)
            n2_f = float(c + d)
            n_tot_f = n1_f + n2_f
            m1_f = float(a + c)
            r_i = float(a) * n2_f / n_tot_f
            s_i = float(c) * n1_f / n_tot_f
            if r_i > 0.0 or s_i > 0.0:
                k_inf += 1
            r_sum += r_i
            s_sum += s_i
            p_num += (n1_f * n2_f * m1_f - float(a * c) * n_tot_f) / (n_tot_f * n_tot_f)
        if r_sum <= 0.0 or s_sum <= 0.0 or p_num <= 0.0:
            return {
                "available": False,
                "method": "mh",
                "measure": measure,
                "zero_continuity_correction": True,
                "k_total": k_total,
                "k_informative": k_inf,
                "double_zero_count": len(dz_ids),
                "double_zero_study_ids": dz_ids,
                "excluded_double_zero_studies": excluded_dz,
                "reason": "Mantel-Haenszel RR is undefined (zero events in one pooled arm).",
            }
        est = math.log(r_sum / s_sum)
        var_mh = p_num / (r_sum * s_sum)
        variance_method = "greenland_robins_1985"
    else:
        w_sum = 0.0
        num_sum = 0.0
        var_num = 0.0
        k_inf = len(active)
        for _sid, a, b, c, d in active:
            n1_f = float(a + b)
            n2_f = float(c + d)
            n_tot_f = n1_f + n2_f
            w_i = (n1_f * n2_f) / n_tot_f
            w_sum += w_i
            num_sum += (float(a) * n2_f - float(c) * n1_f) / n_tot_f
            var_num += (float(a * b) * (n2_f**3) + float(c * d) * (n1_f**3)) / (
                n1_f * n2_f * n_tot_f * n_tot_f
            )
        if w_sum <= 0.0:
            return {
                "available": False,
                "method": "mh",
                "measure": measure,
                "zero_continuity_correction": True,
                "k_total": k_total,
                "k_informative": 0,
                "double_zero_count": len(dz_ids),
                "double_zero_study_ids": dz_ids,
                "excluded_double_zero_studies": excluded_dz,
                "reason": "Mantel-Haenszel RD total weight is zero.",
            }
        est = num_sum / w_sum
        var_mh = var_num / (w_sum * w_sum)
        variance_method = "greenland_robins_sato"

    se = math.sqrt(max(0.0, var_mh))
    if se == 0.0:
        z_stat: float | None = 0.0 if abs(est) <= _ZERO_TOL else None
        p_val = 1.0 if abs(est) <= _ZERO_TOL else 0.0
    else:
        z_stat = float(est / se)
        p_val = float(2.0 * stats.norm.sf(abs(z_stat)))
    ci_lo = float(est - z_crit * se)
    ci_hi = float(est + z_crit * se)

    out: dict[str, Any] = {
        "available": True,
        "method": "mh",
        "measure": measure,
        "variance_method": variance_method,
        "zero_continuity_correction": True,
        "k_total": k_total,
        "k_informative": int(k_inf),
        "double_zero_count": len(dz_ids),
        "double_zero_study_ids": dz_ids,
        "excluded_double_zero_studies": excluded_dz,
        "estimate": float(est),
        "se": float(se),
        "z": z_stat,
        "p": float(p_val),
        "ci_low": ci_lo,
        "ci_high": ci_hi,
        "confidence": conf,
        "q_cmh": q_cmh,
        "p_cmh": p_cmh,
    }
    bt = _back_transform_interval(estimate=est, low=ci_lo, high=ci_hi, transform=back_transform)
    if bt is not None:
        out["back_transformed"] = bt
        out["back_transform_label"] = bt_label
    return out


def peto_pool(
    studies: Sequence[Mapping[str, Any] | tuple[int, int, int, int]],
    *,
    confidence: float = 0.95,
    exclude_double_zero: bool = False,
) -> dict[str, Any]:
    """Yusuf & Peto (1985) one-step log odds ratio pooling with zero continuity correction."""
    conf = _require_confidence(confidence)
    z_crit = float(stats.norm.ppf(1.0 - (1.0 - conf) / 2.0))
    rows = _extract_2x2_list(studies)
    k_total = len(rows)
    if k_total < 2:
        raise ValueError(f"Peto pooling requires k >= 2 studies; got {k_total}.")

    dz_ids = [sid for sid, a, _b, c, _d in rows if a == 0 and c == 0]
    active = [r for r in rows if not (exclude_double_zero and r[1] == 0 and r[3] == 0)]
    excluded_dz = list(dz_ids) if exclude_double_zero else []

    sum_oe = 0.0
    sum_v = 0.0
    sum_oe2_over_v = 0.0
    k_inf = 0
    max_arm_ratio = 1.0

    for _sid, a, b, c, d in active:
        n1 = a + b
        n2 = c + d
        n_tot = n1 + n2
        max_arm_ratio = max(max_arm_ratio, max(n1 / float(n2), n2 / float(n1)))
        m1 = a + c
        m0 = b + d
        if n_tot <= 1 or m1 == 0 or m0 == 0:
            continue
        v_i = float(n1 * n2 * m1 * m0) / float((n_tot * n_tot) * (n_tot - 1))
        if v_i <= 0.0:
            continue
        oe_i = float(a * d - b * c) / float(n_tot)
        sum_oe += oe_i
        sum_v += v_i
        sum_oe2_over_v += (oe_i * oe_i) / v_i
        k_inf += 1

    if sum_v <= 0.0 or k_inf == 0:
        return {
            "available": False,
            "method": "peto",
            "measure": "log_or",
            "zero_continuity_correction": True,
            "k_total": k_total,
            "k_informative": 0,
            "double_zero_count": len(dz_ids),
            "double_zero_study_ids": dz_ids,
            "excluded_double_zero_studies": excluded_dz,
            "reason": "Peto OR is undefined because total hypergeometric variance sum(V_i) == 0.",
        }

    est = float(sum_oe / sum_v)
    se = float(1.0 / math.sqrt(sum_v))
    z_stat = float(est / se)
    p_val = float(2.0 * stats.norm.sf(abs(z_stat)))
    ci_lo = float(est - z_crit * se)
    ci_hi = float(est + z_crit * se)
    q_peto = max(0.0, float(sum_oe2_over_v - (sum_oe * sum_oe) / sum_v))
    df_peto = max(0, k_inf - 1)
    p_q_peto = float(stats.chi2.sf(q_peto, df_peto)) if df_peto >= 1 else 1.0

    warnings_list: list[dict[str, Any]] = []
    if max_arm_ratio > 4.0 or abs(est) > 1.5:
        warnings_list.append(
            {
                "code": "PETO_IMBALANCE_OR_LARGE_EFFECT_WARNING",
                "message": (
                    "Peto one-step OR can be biased when treatment/control arm sizes are "
                    "strongly imbalanced (>4:1) or the true effect is very large (|log OR| > 1.5); "
                    "compare against Mantel-Haenszel ('mh')."
                ),
                "max_arm_ratio": round(max_arm_ratio, 3),
            }
        )

    out: dict[str, Any] = {
        "available": True,
        "method": "peto",
        "measure": "log_or",
        "zero_continuity_correction": True,
        "k_total": k_total,
        "k_informative": int(k_inf),
        "double_zero_count": len(dz_ids),
        "double_zero_study_ids": dz_ids,
        "excluded_double_zero_studies": excluded_dz,
        "estimate": est,
        "se": se,
        "z": z_stat,
        "p": p_val,
        "ci_low": ci_lo,
        "ci_high": ci_hi,
        "confidence": conf,
        "sum_o_minus_e": float(sum_oe),
        "sum_v": float(sum_v),
        "q_peto": q_peto,
        "df_peto": int(df_peto),
        "p_q_peto": p_q_peto,
        "warnings": warnings_list,
    }
    bt = _back_transform_interval(estimate=est, low=ci_lo, high=ci_hi, transform="exp")
    if bt is not None:
        out["back_transformed"] = bt
        out["back_transform_label"] = "OR"
    return out


def subgroup_analysis(
    studies: Sequence[Mapping[str, Any]],
    *,
    subgroup_col: str,
    measure: MetaMeasure = "auto",
    estimator: Tau2Estimator = "reml",
    ci_method: MetaCiMethod = "mkh",
    confidence: float = 0.95,
    continuity_correction: float = 0.5,
) -> dict[str, Any]:
    """Borenstein & Higgins (2013) subgroup meta-analysis with Q_within, Q_between, p_between."""
    if not isinstance(subgroup_col, str) or not subgroup_col.strip():
        raise ValueError("subgroup_col must be a non-empty string.")
    if estimator not in VALID_ESTIMATORS:
        raise ValueError(f"Unsupported estimator {estimator!r}.")
    if ci_method not in VALID_CI_METHODS:
        raise ValueError(f"Unsupported ci_method {ci_method!r}.")
    conf = _require_confidence(confidence)
    cc = _require_finite_float(continuity_correction, "continuity_correction")
    if len(studies) < 2:
        raise ValueError(f"Subgroup analysis requires k >= 2 studies; got {len(studies)}.")

    converted = [
        convert_study_effect(st, measure=measure, continuity_correction=cc, index=idx)
        for idx, st in enumerate(studies)
    ]
    measures_seen = {st["measure"] for st in converted}
    if len(measures_seen) > 1:
        raise ValueError(f"Mixed effect measures in subgroup_analysis: {sorted(measures_seen)}.")
    resolved_measure: ResolvedMeasure = converted[0]["measure"]
    back_transform, _bt_lbl = _back_transform_spec(resolved_measure)

    # Disambiguate duplicate study_ids consistently with run_meta_analysis
    seen_ids: dict[str, int] = {}
    for st in converted:
        base_id = st["study_id"]
        cnt = seen_ids.get(base_id, 0) + 1
        seen_ids[base_id] = cnt
        if cnt > 1:
            st["study_id"] = f"{base_id}_{cnt}"

    groups_idx: dict[str, list[int]] = {}
    for idx, raw_st in enumerate(studies):
        if subgroup_col not in raw_st or raw_st[subgroup_col] is None:
            raise ValueError(
                f"Study '{converted[idx]['study_id']}' is missing subgroup column '{subgroup_col}'."
            )
        g_val = str(raw_st[subgroup_col]).strip()
        if not g_val:
            sid_err = converted[idx]["study_id"]
            raise ValueError(
                f"Study '{sid_err}' has empty subgroup value for '{subgroup_col}'."
            )
        groups_idx.setdefault(g_val, []).append(idx)

    if len(groups_idx) < 2:
        return {
            "available": False,
            "subgroup_col": subgroup_col,
            "num_subgroups": len(groups_idx),
            "reason": "Subgroup analysis requires at least 2 distinct subgroups.",
        }

    y_all = np.asarray([st["yi"] for st in converted], dtype=np.float64)
    v_all = np.asarray([st["vi"] for st in converted], dtype=np.float64)
    mu_tot_fe, _sum_w_tot_fe, q_tot_fe, _w_tot_fe = _weighted_summary(y_all, v_all, 0.0)
    alpha = 1.0 - conf
    z_crit = float(stats.norm.ppf(1.0 - alpha / 2.0))

    subgroups_out: list[dict[str, Any]] = []
    q_within_fe = 0.0
    df_within = 0
    q_between_fe = 0.0
    re_mu_list: list[float] = []
    re_w_list: list[float] = []

    for g_name, indices in groups_idx.items():
        y_g = y_all[indices]
        v_g = v_all[indices]
        k_g = len(indices)
        ids_g = [converted[i]["study_id"] for i in indices]

        mu_fe_g, sum_w_fe_g, q_g, _w_fe_g = _weighted_summary(y_g, v_g, 0.0)
        se_fe_g = math.sqrt(1.0 / sum_w_fe_g)
        z_fe_g = mu_fe_g / se_fe_g
        p_fe_g = float(2.0 * stats.norm.sf(abs(z_fe_g)))
        fe_lo_g = mu_fe_g - z_crit * se_fe_g
        fe_hi_g = mu_fe_g + z_crit * se_fe_g
        df_g = k_g - 1
        p_q_g = float(stats.chi2.sf(q_g, df_g)) if df_g >= 1 else 1.0
        i2_g = float(max(0.0, (q_g - float(df_g)) / q_g)) if (df_g >= 1 and q_g > 0.0) else 0.0

        q_within_fe += q_g
        df_within += df_g
        q_between_fe += sum_w_fe_g * ((mu_fe_g - mu_tot_fe) ** 2)

        fe_g_block: dict[str, Any] = {
            "estimate": float(mu_fe_g),
            "se": float(se_fe_g),
            "z": float(z_fe_g),
            "p": float(p_fe_g),
            "ci_low": float(fe_lo_g),
            "ci_high": float(fe_hi_g),
        }
        bt_fe_g = _back_transform_interval(
            estimate=mu_fe_g, low=fe_lo_g, high=fe_hi_g, transform=back_transform
        )
        if bt_fe_g is not None:
            fe_g_block["back_transformed"] = bt_fe_g

        if k_g == 1:
            tau2_g = 0.0
            mu_re_g = float(y_g[0])
            var_re_wald_g = float(v_g[0])
            se_re_g = math.sqrt(var_re_wald_g)
            re_lo_g = mu_re_g - z_crit * se_re_g
            re_hi_g = mu_re_g + z_crit * se_re_g
            p_re_g = float(2.0 * stats.norm.sf(abs(mu_re_g / se_re_g)))
            re_g_block: dict[str, Any] = {
                "estimate": mu_re_g,
                "se": se_re_g,
                "p": p_re_g,
                "ci_low": re_lo_g,
                "ci_high": re_hi_g,
                "wald_se": se_re_g,
                "single_study": True,
            }
        else:
            re_fit_g = _fit_re_core(
                y_g, v_g, estimator=estimator, ci_method=ci_method, confidence=conf
            )
            tau2_g = float(re_fit_g["tau2"])
            mu_re_g = float(re_fit_g["estimate"])
            var_re_wald_g = 1.0 / float(re_fit_g["sum_w"])
            re_g_block = {
                "estimate": mu_re_g,
                "se": float(re_fit_g["se"]),
                "p": float(re_fit_g["p"]),
                "ci_low": float(re_fit_g["ci_low"]),
                "ci_high": float(re_fit_g["ci_high"]),
                "wald_se": math.sqrt(var_re_wald_g),
                "single_study": False,
            }
        bt_re_g = _back_transform_interval(
            estimate=re_g_block["estimate"],
            low=re_g_block["ci_low"],
            high=re_g_block["ci_high"],
            transform=back_transform,
        )
        if bt_re_g is not None:
            re_g_block["back_transformed"] = bt_re_g

        re_mu_list.append(mu_re_g)
        re_w_list.append(1.0 / var_re_wald_g)

        subgroups_out.append(
            {
                "name": g_name,
                "k": int(k_g),
                "study_ids": ids_g,
                "fixed_effect": fe_g_block,
                "random_effects": re_g_block,
                "heterogeneity": {
                    "q": float(q_g),
                    "df": int(df_g),
                    "p_q": float(p_q_g),
                    "tau2": float(tau2_g),
                    "tau": float(math.sqrt(tau2_g)),
                    "i2": float(i2_g),
                    "i2_percent": 100.0 * float(i2_g),
                },
            }
        )

    # Borenstein & Higgins (2013) mixed-effects Q_between across subgroup RE estimates
    w_re_arr = np.asarray(re_w_list, dtype=np.float64)
    mu_re_arr = np.asarray(re_mu_list, dtype=np.float64)
    mu_bar_re = float(np.dot(w_re_arr, mu_re_arr) / np.sum(w_re_arr))
    q_between_re = float(np.dot(w_re_arr, (mu_re_arr - mu_bar_re) ** 2))
    df_between = len(subgroups_out) - 1
    p_between_re = float(stats.chi2.sf(q_between_re, df_between))
    p_between_fe = float(stats.chi2.sf(q_between_fe, df_between))
    p_within_fe = float(stats.chi2.sf(q_within_fe, df_within)) if df_within >= 1 else 1.0

    return {
        "available": True,
        "method": "borenstein_higgins_2013",
        "subgroup_col": subgroup_col,
        "estimator": estimator,
        "ci_method": ci_method,
        "confidence": conf,
        "num_subgroups": len(subgroups_out),
        "subgroups": subgroups_out,
        "q_within": float(q_within_fe),
        "df_within": int(df_within),
        "p_within": p_within_fe,
        "q_between": q_between_re,
        "df_between": int(df_between),
        "p_between": p_between_re,
        "q_between_re": q_between_re,
        "p_between_re": p_between_re,
        "q_between_fe": float(q_between_fe),
        "p_between_fe": p_between_fe,
        "q_total": float(q_tot_fe),
    }


def _meta_reg_eval_z(
    y: np.ndarray,
    v: np.ndarray,
    z_mat: np.ndarray,
    tau2: float,
) -> tuple[float, float, float, float, np.ndarray, np.ndarray]:
    """Evaluate WLS & REML quantities for design matrix ``z_mat`` at ``tau2 >= 0``.

    Returns ``(neg2ll, grad, tr_p2, q_e, beta_z, ztwz_inv)``.
    """
    vt = v + tau2
    w = 1.0 / vt
    sw = np.sqrt(w)
    xw = z_mat * sw[:, None]
    yw = y * sw

    q_mat, r_mat = np.linalg.qr(xw, mode="reduced")
    beta_z = np.linalg.solve(r_mat, q_mat.T @ yw)
    resid = y - z_mat @ beta_z
    q_e = float(np.dot(w, resid * resid))

    r_inv = np.linalg.inv(r_mat)
    ztwz_inv = r_inv @ r_inv.T
    logdet = 2.0 * float(np.sum(np.log(np.abs(np.diag(r_mat)))))
    neg2ll = float(np.sum(np.log(vt))) + logdet + q_e

    zw = z_mat * w[:, None]
    b1 = zw.T @ zw  # Z^T W^2 Z
    zw15 = z_mat * (w * sw)[:, None]
    b2 = zw15.T @ zw15  # Z^T W^3 Z
    m1 = ztwz_inv @ b1
    tr_p = float(np.sum(w)) - float(np.trace(m1))
    tr_p2 = (
        float(np.sum(w * w))
        - 2.0 * float(np.trace(ztwz_inv @ b2))
        + float(np.trace(m1 @ m1))
    )
    yp2y = float(np.dot(w * w, resid * resid))
    grad = tr_p - yp2y
    return neg2ll, grad, max(0.0, tr_p2), q_e, beta_z, ztwz_inv


def _tau2_metareg_scaled(
    y: np.ndarray,
    v: np.ndarray,
    z_mat: np.ndarray,
    estimator: Tau2Estimator,
) -> float:
    k, p = z_mat.shape
    df_e = float(k - p)

    # OLS residuals for scale bounds & SJ initialization
    q_ols, r_ols = np.linalg.qr(z_mat, mode="reduced")
    beta_ols = np.linalg.solve(r_ols, q_ols.T @ y)
    rss_ols = float(np.sum((y - z_mat @ beta_ols) ** 2))
    if rss_ols <= _ZERO_TOL:
        return 0.0

    # DL estimator at tau2 = 0
    _n2ll0, _g0, _tp20, qe0, _b0, ztwz_inv0 = _meta_reg_eval_z(y, v, z_mat, 0.0)
    w0 = 1.0 / v
    zw0 = z_mat * w0[:, None]
    tr_p0 = float(np.sum(w0)) - float(np.trace(ztwz_inv0 @ (zw0.T @ zw0)))
    tau2_dl = max(0.0, (qe0 - df_e) / tr_p0) if tr_p0 > 0.0 else 0.0

    if estimator == "dl":
        return tau2_dl

    if estimator == "sj":
        tau2_0 = rss_ols / float(k)
        if tau2_0 <= 0.0:
            return 0.0
        w_sj = 1.0 / (1.0 + v / tau2_0)
        sw_sj = np.sqrt(w_sj)
        q_sj, r_sj = np.linalg.qr(z_mat * sw_sj[:, None], mode="reduced")
        b_sj = np.linalg.solve(r_sj, q_sj.T @ (y * sw_sj))
        res_sj = y - z_mat @ b_sj
        return max(0.0, float(np.dot(w_sj, res_sj * res_sj)) / df_e)

    if estimator == "pm":
        if qe0 <= df_e:
            return 0.0
        hi = max(rss_ols / df_e, tau2_dl, 1.0)
        while _meta_reg_eval_z(y, v, z_mat, hi)[3] >= df_e and hi < 1e30:
            hi *= 4.0
        if _meta_reg_eval_z(y, v, z_mat, hi)[3] >= df_e:
            return float(hi)
        root = optimize.brentq(
            lambda t: _meta_reg_eval_z(y, v, z_mat, float(t))[3] - df_e,
            0.0,
            hi,
            xtol=1e-12,
            rtol=1e-12,
            maxiter=200,
        )
        return max(0.0, float(root))

    # REML: bracket, coarse log grid, bounded scalar search, damped Fisher scoring
    hi = max(1.0, 4.0 * tau2_dl, 4.0 * (rss_ols / df_e) + float(np.max(v)))
    while _meta_reg_eval_z(y, v, z_mat, hi)[1] <= 0.0 and hi < 1e20:
        hi *= 4.0

    grid = np.concatenate(([0.0], np.geomspace(1e-10 * max(1.0, hi), hi, 32)))
    vals = [_meta_reg_eval_z(y, v, z_mat, float(g))[0] for g in grid]
    best_idx = int(np.argmin(vals))
    best_t = float(grid[best_idx])
    best_obj = vals[best_idx]

    lo_b = float(grid[max(0, best_idx - 1)])
    hi_b = float(grid[min(len(grid) - 1, best_idx + 1)])
    res_local = optimize.minimize_scalar(
        lambda t: _meta_reg_eval_z(y, v, z_mat, float(t))[0],
        bounds=(lo_b, hi_b),
        method="bounded",
        options={"xatol": 1e-12, "maxiter": 500},
    )
    cand_local = max(0.0, float(res_local.x))
    obj_local = _meta_reg_eval_z(y, v, z_mat, cand_local)[0]
    if obj_local < best_obj:
        best_t, best_obj = cand_local, obj_local

    res_full = optimize.minimize_scalar(
        lambda t: _meta_reg_eval_z(y, v, z_mat, float(t))[0],
        bounds=(0.0, hi),
        method="bounded",
        options={"xatol": 1e-12, "maxiter": 500},
    )
    cand_full = max(0.0, float(res_full.x))
    obj_full = _meta_reg_eval_z(y, v, z_mat, cand_full)[0]
    if obj_full < best_obj:
        best_t, best_obj = cand_full, obj_full

    t_cur = best_t
    for _ in range(40):
        obj_cur, grad_cur, tr_p2, _, _, _ = _meta_reg_eval_z(y, v, z_mat, t_cur)
        if t_cur == 0.0 and grad_cur >= 0.0:
            break
        if abs(grad_cur) <= 1e-13 * (1.0 + tr_p2) or tr_p2 <= 0.0:
            break
        step = -grad_cur / tr_p2
        t_next = max(0.0, t_cur + step)
        if abs(t_next - t_cur) <= 1e-14 * (1.0 + t_cur):
            obj_next, grad_next, _, _, _, _ = _meta_reg_eval_z(y, v, z_mat, t_next)
            if obj_next < obj_cur or abs(grad_next) < abs(grad_cur):
                t_cur = t_next
            break
        alpha_step = 1.0
        accepted = False
        obj_tol = 1e-12 * (1.0 + abs(obj_cur))
        while alpha_step >= 1e-6:
            cand = max(0.0, t_cur + alpha_step * step)
            obj_cand, grad_cand, _, _, _, _ = _meta_reg_eval_z(y, v, z_mat, cand)
            grad_ok = obj_cand <= obj_cur + obj_tol and abs(grad_cand) < abs(grad_cur)
            if obj_cand < obj_cur or grad_ok:
                t_cur = cand
                accepted = True
                break
            alpha_step *= 0.5
        if not accepted:
            break

    obj_zero = _meta_reg_eval_z(y, v, z_mat, 0.0)[0]
    obj_final = _meta_reg_eval_z(y, v, z_mat, t_cur)[0]
    if obj_zero <= obj_final + 1e-14:
        return 0.0
    return max(0.0, float(t_cur))


def meta_regression(
    studies: Sequence[Mapping[str, Any]],
    *,
    moderators: Sequence[str],
    measure: MetaMeasure = "auto",
    estimator: Tau2Estimator = "reml",
    ci_method: MetaCiMethod = "mkh",
    confidence: float = 0.95,
    continuity_correction: float = 0.5,
) -> dict[str, Any]:
    """Mixed-effects meta-regression (REML/PM/DL/SJ) with Knapp-Hartung F_M, Q_E, and pseudo-R^2."""
    if not isinstance(moderators, Sequence) or isinstance(moderators, (str, bytes)):
        raise ValueError("'moderators' must be a non-empty sequence of column names.")
    mod_names = [str(m).strip() for m in moderators if str(m).strip()]
    if not mod_names:
        raise ValueError("'moderators' must contain at least one moderator column name.")
    if len(set(mod_names)) != len(mod_names):
        raise ValueError(f"Duplicate moderator names provided: {mod_names!r}.")
    if estimator not in VALID_ESTIMATORS:
        raise ValueError(f"Unsupported estimator {estimator!r}.")
    if ci_method not in VALID_CI_METHODS:
        raise ValueError(f"Unsupported ci_method {ci_method!r}.")
    conf = _require_confidence(confidence)
    cc = _require_finite_float(continuity_correction, "continuity_correction")
    if len(studies) < 3:
        raise ValueError(f"Meta-regression requires at least k >= 3 studies; got {len(studies)}.")

    converted = [
        convert_study_effect(st, measure=measure, continuity_correction=cc, index=idx)
        for idx, st in enumerate(studies)
    ]
    measures_seen = {st["measure"] for st in converted}
    if len(measures_seen) > 1:
        raise ValueError(f"Mixed effect measures in meta_regression: {sorted(measures_seen)}.")
    resolved_measure: ResolvedMeasure = converted[0]["measure"]

    seen_ids: dict[str, int] = {}
    for st in converted:
        base_id = st["study_id"]
        cnt = seen_ids.get(base_id, 0) + 1
        seen_ids[base_id] = cnt
        if cnt > 1:
            st["study_id"] = f"{base_id}_{cnt}"

    k = len(converted)
    y = np.asarray([st["yi"] for st in converted], dtype=np.float64)
    v = np.asarray([st["vi"] for st in converted], dtype=np.float64)

    # Build design matrix (numeric columns directly; string columns dummy-coded)
    col_names: list[str] = ["intercept"]
    cols: list[np.ndarray] = [np.ones(k, dtype=np.float64)]
    numeric_moderators: list[str] = []
    raw_mod_values: dict[str, list[Any]] = {}

    for m_col in mod_names:
        vals: list[Any] = []
        for idx, raw_st in enumerate(studies):
            if m_col not in raw_st or raw_st[m_col] is None:
                raise ValueError(
                    f"Study '{converted[idx]['study_id']}' is missing moderator '{m_col}'."
                )
            vals.append(raw_st[m_col])
        raw_mod_values[m_col] = vals
        if all(
            (not isinstance(val, bool)) and isinstance(val, (int, float, np.integer, np.floating))
            for val in vals
        ):
            arr = np.asarray(
                [_require_finite_float(val, f"{m_col}[{i}]") for i, val in enumerate(vals)],
                dtype=np.float64,
            )
            col_names.append(m_col)
            cols.append(arr)
            numeric_moderators.append(m_col)
        elif all(isinstance(val, str) for val in vals):
            levels = sorted({str(val).strip() for val in vals})
            if len(levels) < 2:
                raise ValueError(f"Categorical moderator '{m_col}' has fewer than 2 levels.")
            for lvl in levels[1:]:
                col_names.append(f"{m_col}[{lvl}]")
                cols.append(
                    np.asarray(
                        [1.0 if str(val).strip() == lvl else 0.0 for val in vals],
                        dtype=np.float64,
                    )
                )
        else:
            raise ValueError(
                f"Moderator '{m_col}' must contain all finite numbers (not bool) or all strings."
            )

    x_orig = np.column_stack(cols)
    p = int(x_orig.shape[1])
    m_df = p - 1
    df_e = k - p
    if df_e < 1:
        raise ValueError(
            f"Meta-regression requires k > p (got k={k}, parameters p={p} including intercept)."
        )

    # Standardize non-intercept columns for numerical stability; exact affine Jacobian T back
    z_mat = np.ones_like(x_orig)
    t_mat = np.eye(p, dtype=np.float64)
    col_means: dict[str, float] = {}
    col_ranges: dict[str, list[float]] = {}
    for j in range(1, p):
        cj = x_orig[:, j]
        mu_j = float(np.mean(cj))
        sd_j = float(np.std(cj, ddof=0))
        if not math.isfinite(sd_j) or sd_j <= _ZERO_TOL:
            raise ValueError(
                f"Moderator column '{col_names[j]}' has zero variance (collinear with intercept)."
            )
        z_mat[:, j] = (cj - mu_j) / sd_j
        t_mat[j, j] = 1.0 / sd_j
        t_mat[0, j] = -mu_j / sd_j
        col_means[col_names[j]] = mu_j
        col_ranges[col_names[j]] = [float(np.min(cj)), float(np.max(cj))]

    # Check full column rank via SVD on standardized Z
    svals = np.linalg.svd(z_mat, compute_uv=False)
    if float(np.min(svals)) <= 1e-10 * float(np.max(svals)):
        raise ValueError(
            "Meta-regression design matrix is rank-deficient (collinear moderators)."
        )

    scale = _scale_factor(y, v)
    ys = y / math.sqrt(scale)
    vs = v / scale

    tau2_resid_s = _tau2_metareg_scaled(ys, vs, z_mat, estimator)
    tau2_resid = max(0.0, float(tau2_resid_s * scale))
    tau2_null = estimate_tau2(y.tolist(), v.tolist(), estimator=estimator)

    # Cochran residual heterogeneity Q_E at tau^2 = 0
    _n0, _g0, _tp0, q_e_zero, _b0, _inv0 = _meta_reg_eval_z(y, v, z_mat, 0.0)
    p_qe = float(stats.chi2.sf(q_e_zero, df_e))

    # Fitted RE model at tau2_resid
    _nf, _gf, _tpf, q_e_re, beta_z, ztwz_inv = _meta_reg_eval_z(y, v, z_mat, tau2_resid)
    beta = t_mat @ beta_z
    vcov_wald = t_mat @ ztwz_inv @ t_mat.T
    # Symmetrize floating-point noise
    vcov_wald = 0.5 * (vcov_wald + vcov_wald.T)

    q_kh = float(q_e_re / float(df_e))
    q_star = max(1.0, q_kh)
    vcov_mkh = q_star * vcov_wald
    vcov_active = vcov_mkh if ci_method == "mkh" else vcov_wald

    alpha = 1.0 - conf
    z_crit = float(stats.norm.ppf(1.0 - alpha / 2.0))
    t_crit = float(stats.t.ppf(1.0 - alpha / 2.0, df_e))

    # Omnibus test of moderators (excluding intercept)
    beta_m = beta[1:]
    vcov_m_wald = vcov_wald[1:, 1:]
    q_m = float(beta_m @ np.linalg.solve(vcov_m_wald, beta_m))
    q_m = max(0.0, q_m)
    p_qm = float(stats.chi2.sf(q_m, m_df))
    f_m = float((q_m / float(m_df)) / q_star)
    p_fm = float(stats.f.sf(f_m, m_df, df_e))

    # Pseudo-R^2 (Raudenbush 2009 / metafor)
    if tau2_null > 0.0:
        r2 = max(0.0, min(1.0, 1.0 - (tau2_resid / tau2_null)))
    else:
        r2 = 0.0

    # Residual I^2 and H^2 (metafor::rma definition)
    w0 = 1.0 / v
    zw0 = z_mat * w0[:, None]
    tr_p0 = float(np.sum(w0)) - float(np.trace(_inv0 @ (zw0.T @ zw0)))
    s2_typ_res = (float(df_e) / tr_p0) if tr_p0 > 0.0 else float(np.mean(v))
    denom_i2_res = tau2_resid + s2_typ_res
    i2_res = float(tau2_resid / denom_i2_res) if denom_i2_res > 0.0 else 0.0
    h2_res = float((tau2_resid + s2_typ_res) / s2_typ_res) if s2_typ_res > 0.0 else 1.0

    # Coefficient table
    coef_rows: list[dict[str, Any]] = []
    for j, cname in enumerate(col_names):
        b_j = float(beta[j])
        se_w = math.sqrt(max(0.0, float(vcov_wald[j, j])))
        se_k = math.sqrt(max(0.0, float(vcov_mkh[j, j])))
        z_j = float(b_j / se_w) if se_w > 0.0 else 0.0
        p_w = float(2.0 * stats.norm.sf(abs(z_j))) if se_w > 0.0 else 1.0
        t_j = float(b_j / se_k) if se_k > 0.0 else 0.0
        p_k = float(2.0 * stats.t.sf(abs(t_j), df_e)) if se_k > 0.0 else 1.0

        if ci_method == "mkh":
            se_p, stat_p, df_p, p_p = se_k, t_j, int(df_e), p_k
            ci_lo = float(b_j - t_crit * se_k)
            ci_hi = float(b_j + t_crit * se_k)
        else:
            se_p, stat_p, df_p, p_p = se_w, z_j, None, p_w
            ci_lo = float(b_j - z_crit * se_w)
            ci_hi = float(b_j + z_crit * se_w)

        coef_rows.append(
            {
                "name": cname,
                "estimate": b_j,
                "se": se_p,
                "statistic": stat_p,
                "df": df_p,
                "p": p_p,
                "ci_low": ci_lo,
                "ci_high": ci_hi,
                "se_wald": se_w,
                "z_wald": z_j,
                "p_wald": p_w,
                "se_mkh": se_k,
                "t_mkh": t_j,
                "p_mkh": p_k,
            }
        )

    w_re = 1.0 / (v + tau2_resid)
    w_re_sum = float(np.sum(w_re))
    fitted = x_orig @ beta
    residuals = y - fitted
    study_points: list[dict[str, Any]] = []
    for i, st in enumerate(converted):
        pt: dict[str, Any] = {
            "study_id": st["study_id"],
            "label": st["label"],
            "yi": float(y[i]),
            "vi": float(v[i]),
            "sei": float(math.sqrt(v[i])),
            "weight_re": float(w_re[i] / w_re_sum),
            "weight_re_pct": 100.0 * float(w_re[i] / w_re_sum),
            "fitted": float(fitted[i]),
            "residual": float(residuals[i]),
            "moderators": {
                col_names[j]: float(x_orig[i, j]) for j in range(1, p)
            },
        }
        study_points.append(pt)

    return {
        "available": True,
        "method": "mixed_effects_meta_regression",
        "measure": resolved_measure,
        "estimator": estimator,
        "ci_method": ci_method,
        "confidence": conf,
        "k": int(k),
        "p_params": int(p),
        "moderators": mod_names,
        "numeric_moderators": numeric_moderators,
        "column_names": col_names,
        "coefficients": coef_rows,
        "omnibus": {
            "df1": int(m_df),
            "df2": int(df_e),
            "q_m": q_m,
            "p_qm": p_qm,
            "f_m": f_m,
            "p_fm": p_fm,
            "statistic": f_m if ci_method == "mkh" else q_m,
            "p": p_fm if ci_method == "mkh" else p_qm,
        },
        "knapp_hartung": {
            "q_kh": q_kh,
            "q_star": q_star,
            "truncated": bool(q_kh < 1.0),
            "df": int(df_e),
        },
        "residual_heterogeneity": {
            "q_e": float(q_e_zero),
            "df_e": int(df_e),
            "p_qe": p_qe,
            "tau2": tau2_resid,
            "tau": float(math.sqrt(tau2_resid)),
            "tau2_null": float(tau2_null),
            "r2": float(r2),
            "r2_percent": 100.0 * float(r2),
            "i2_residual": i2_res,
            "i2_residual_percent": 100.0 * i2_res,
            "h2_residual": h2_res,
        },
        "vcov": [[float(val) for val in row] for row in vcov_active.tolist()],
        "vcov_wald": [[float(val) for val in row] for row in vcov_wald.tolist()],
        "column_means": col_means,
        "column_ranges": col_ranges,
        "study_points": study_points,
    }


def _che_eval_clusters(
    clusters_y: list[np.ndarray],
    clusters_v: list[np.ndarray],
    rho: float,
    tau2: float,
    omega2: float,
) -> tuple[float, float, float, list[float], list[float]]:
    """Evaluate CHE working model REML -2*ll and cluster precision/score vectors."""
    sum_logdet = 0.0
    w_j_list: list[float] = []
    wy_j_list: list[float] = []
    w_inv_e_pairs: list[tuple[np.ndarray, np.ndarray]] = []
    w_tot = 0.0
    wy_tot = 0.0

    for y_j, v_j in zip(clusters_y, clusters_v, strict=True):
        kj = int(y_j.size)
        if kj == 1:
            s_val = float(v_j[0]) + tau2 + omega2
            if s_val <= 0.0:
                return 1e30, 0.0, 0.0, [], []
            inv_s = 1.0 / s_val
            sum_logdet += math.log(s_val)
            w_j = inv_s
            wy_j = inv_s * float(y_j[0])
            w_j_list.append(w_j)
            wy_j_list.append(wy_j)
            w_tot += w_j
            wy_tot += wy_j
            w_inv_e_pairs.append((np.asarray([inv_s], dtype=np.float64), y_j))
        else:
            s_j = np.sqrt(v_j)
            v_mat = rho * np.outer(s_j, s_j)
            np.fill_diagonal(v_mat, v_j)
            sigma_j = v_mat + tau2 + omega2 * np.eye(kj, dtype=np.float64)
            try:
                chol = np.linalg.cholesky(sigma_j)
            except np.linalg.LinAlgError:
                return 1e30, 0.0, 0.0, [], []
            sum_logdet += 2.0 * float(np.sum(np.log(np.diag(chol))))
            ones = np.ones(kj, dtype=np.float64)
            # Solve Sigma_j^{-1} [1, y_j] via Cholesky
            rhs = np.column_stack((ones, y_j))
            z_sol = np.linalg.solve(chol, rhs)
            sol = np.linalg.solve(chol.T, z_sol)
            winv_1 = sol[:, 0]
            winv_y = sol[:, 1]
            w_j = float(np.sum(winv_1))
            wy_j = float(np.sum(winv_y))
            w_j_list.append(w_j)
            wy_j_list.append(wy_j)
            w_tot += w_j
            wy_tot += wy_j
            w_inv_e_pairs.append((winv_1, y_j))

    if w_tot <= 0.0 or not math.isfinite(w_tot):
        return 1e30, 0.0, 0.0, [], []

    mu = wy_tot / w_tot
    quad = 0.0
    scores: list[float] = []
    for idx, (y_j, v_j) in enumerate(zip(clusters_y, clusters_v, strict=True)):
        e_j = y_j - mu
        winv_1 = w_inv_e_pairs[idx][0]
        scores.append(float(np.dot(winv_1, e_j)))
        kj = int(y_j.size)
        if kj == 1:
            quad += float(winv_1[0]) * float(e_j[0] * e_j[0])
        else:
            s_j = np.sqrt(v_j)
            v_mat = rho * np.outer(s_j, s_j)
            np.fill_diagonal(v_mat, v_j)
            sigma_j = v_mat + tau2 + omega2 * np.eye(kj, dtype=np.float64)
            chol = np.linalg.cholesky(sigma_j)
            z_e = np.linalg.solve(chol, e_j)
            quad += float(np.dot(z_e, z_e))

    neg2ll = sum_logdet + math.log(w_tot) + quad
    return float(neg2ll), float(mu), float(w_tot), w_j_list, scores


def _fit_che_rve_single_rho(
    clusters_y: list[np.ndarray],
    clusters_v: list[np.ndarray],
    *,
    rho: float,
    confidence: float,
    back_transform: str | None = None,
) -> dict[str, Any]:
    y_all = np.concatenate(clusters_y)
    v_all = np.concatenate(clusters_v)
    scale = _scale_factor(y_all, v_all)
    cy_s = [cy / math.sqrt(scale) for cy in clusters_y]
    cv_s = [cv / scale for cv in clusters_v]
    has_multi = any(cy.size > 1 for cy in clusters_y)

    if not has_multi:
        tau2_s = _tau2_reml_scaled(y_all / math.sqrt(scale), v_all / scale)
        omega2_s = 0.0
    else:
        t_dl = _tau2_dl_scaled(y_all / math.sqrt(scale), v_all / scale)
        starts: list[tuple[float, float]] = [
            (0.0, 0.0),
            (max(0.05, t_dl), 0.0),
            (0.0, max(0.05, t_dl)),
            (max(0.02, 0.5 * t_dl), max(0.02, 0.5 * t_dl)),
        ]
        best_val = float("inf")
        best_pair = (0.0, 0.0)
        for st_pair in starts:
            res_opt = optimize.minimize(
                lambda params: _che_eval_clusters(
                    cy_s, cv_s, rho, max(0.0, float(params[0])), max(0.0, float(params[1]))
                )[0],
                x0=np.asarray(st_pair, dtype=np.float64),
                method="L-BFGS-B",
                bounds=[(0.0, None), (0.0, None)],
                options={"ftol": 1e-13, "gtol": 1e-9, "maxiter": 250},
            )
            cand_t = max(0.0, float(res_opt.x[0]))
            cand_w = max(0.0, float(res_opt.x[1]))
            cand_val = _che_eval_clusters(cy_s, cv_s, rho, cand_t, cand_w)[0]
            if cand_val < best_val:
                best_val = cand_val
                best_pair = (cand_t, cand_w)
        # Also verify pure boundary (0, 0)
        val00 = _che_eval_clusters(cy_s, cv_s, rho, 0.0, 0.0)[0]
        if val00 <= best_val + 1e-13:
            best_pair = (0.0, 0.0)
        tau2_s, omega2_s = best_pair

    tau2 = max(0.0, float(tau2_s * scale))
    omega2 = max(0.0, float(omega2_s * scale))
    _n2ll, mu, w_tot, w_j_list, scores = _che_eval_clusters(
        clusters_y, clusters_v, rho, tau2, omega2
    )

    h_arr = np.asarray([w_j / w_tot for w_j in w_j_list], dtype=np.float64)
    s_arr = np.asarray(scores, dtype=np.float64)
    one_minus_h = np.maximum(1.0 - h_arr, 1e-12)

    # Exact CR2 bias-reduced linearization variance (Tipton 2015 / clubSandwich CR2)
    var_cr2 = float(np.sum((s_arr * s_arr) / one_minus_h)) / (w_tot * w_tot)
    se_cr2 = math.sqrt(max(0.0, var_cr2))
    se_model = math.sqrt(1.0 / w_tot)

    # Exact Bell-McCaffrey / Tipton (2015) Satterthwaite df for intercept-only CR2
    h2 = h_arr * h_arr
    ratio_term = h2 / one_minus_h
    sum_ratio = float(np.sum(ratio_term))
    denom_satt = (
        float(np.sum(h2))
        + (sum_ratio * sum_ratio)
        - float(np.sum(ratio_term * ratio_term))
    )
    df_satt = max(1.0, float(1.0 / denom_satt)) if denom_satt > 0.0 else 1.0

    t_crit = float(stats.t.ppf(1.0 - (1.0 - confidence) / 2.0, df_satt))
    t_stat: float | None
    if se_cr2 == 0.0:
        t_stat = 0.0 if abs(mu) <= _ZERO_TOL else None
        p_val = 1.0 if abs(mu) <= _ZERO_TOL else 0.0
        ci_lo = mu
        ci_hi = mu
    else:
        t_stat = float(mu / se_cr2)
        p_val = float(2.0 * stats.t.sf(abs(t_stat), df_satt))
        ci_lo = float(mu - t_crit * se_cr2)
        ci_hi = float(mu + t_crit * se_cr2)

    out: dict[str, Any] = {
        "rho": float(rho),
        "estimate": float(mu),
        "se_cr2": float(se_cr2),
        "se_model": float(se_model),
        "df_satt": float(df_satt),
        "t": t_stat,
        "p": float(p_val),
        "ci_low": ci_lo,
        "ci_high": ci_hi,
        "tau2_between": tau2,
        "omega2_within": omega2,
        "total_heterogeneity": float(tau2 + omega2),
    }
    bt = _back_transform_interval(estimate=mu, low=ci_lo, high=ci_hi, transform=back_transform)
    if bt is not None:
        out["back_transformed"] = bt
    return out


def che_rve_meta(
    studies: Sequence[Mapping[str, Any]],
    *,
    cluster_col: str,
    rho: float = 0.6,
    measure: MetaMeasure = "auto",
    confidence: float = 0.95,
    continuity_correction: float = 0.5,
    sensitivity_rhos: Sequence[float] = (0.2, 0.5, 0.8),
) -> dict[str, Any]:
    """Pustejovsky & Tipton (2022) CHE working model + CR2 Satterthwaite RVE."""
    if not isinstance(cluster_col, str) or not cluster_col.strip():
        raise ValueError("cluster_col must be a non-empty string.")
    rho_f = _require_finite_float(rho, "rho")
    if not (0.0 <= rho_f < 1.0):
        raise ValueError(f"rho must satisfy 0.0 <= rho < 1.0; got {rho!r}.")
    conf = _require_confidence(confidence)
    cc = _require_finite_float(continuity_correction, "continuity_correction")
    if len(studies) < 2:
        raise ValueError(f"CHE-RVE requires at least k >= 2 effect sizes; got {len(studies)}.")

    converted = [
        convert_study_effect(st, measure=measure, continuity_correction=cc, index=idx)
        for idx, st in enumerate(studies)
    ]
    measures_seen = {st["measure"] for st in converted}
    if len(measures_seen) > 1:
        raise ValueError(f"Mixed effect measures in che_rve_meta: {sorted(measures_seen)}.")
    resolved_measure: ResolvedMeasure = converted[0]["measure"]
    back_transform, _bt_lbl = _back_transform_spec(resolved_measure)

    cluster_map: dict[str, list[int]] = {}
    for idx, raw_st in enumerate(studies):
        if cluster_col not in raw_st or raw_st[cluster_col] is None:
            raise ValueError(
                f"Study '{converted[idx]['study_id']}' is missing cluster column '{cluster_col}'."
            )
        cid = str(raw_st[cluster_col]).strip()
        if not cid:
            raise ValueError(
                f"Study '{converted[idx]['study_id']}' has empty cluster value for '{cluster_col}'."
            )
        cluster_map.setdefault(cid, []).append(idx)

    n_clusters = len(cluster_map)
    if n_clusters < 2:
        return {
            "available": False,
            "method": "che_rve_cr2",
            "cluster_col": cluster_col,
            "num_clusters": n_clusters,
            "k": len(converted),
            "reason": "CHE-RVE requires at least J >= 2 independent clusters.",
        }

    clusters_y = [
        np.asarray([converted[i]["yi"] for i in idxs], dtype=np.float64)
        for idxs in cluster_map.values()
    ]
    clusters_v = [
        np.asarray([converted[i]["vi"] for i in idxs], dtype=np.float64)
        for idxs in cluster_map.values()
    ]

    primary = _fit_che_rve_single_rho(
        clusters_y, clusters_v, rho=rho_f, confidence=conf, back_transform=back_transform
    )
    sens_rows: list[dict[str, Any]] = []
    for r_val in sensitivity_rhos:
        rf = _require_finite_float(r_val, "sensitivity_rho")
        if 0.0 <= rf < 1.0:
            sens_rows.append(
                _fit_che_rve_single_rho(
                    clusters_y, clusters_v, rho=rf, confidence=conf, back_transform=back_transform
                )
            )

    warnings_list: list[dict[str, Any]] = []
    if float(primary["df_satt"]) < 4.0:
        warnings_list.append(
            {
                "code": "CHE_RVE_LOW_DF_WARNING",
                "message": (
                    f"CR2 Satterthwaite degrees of freedom ({primary['df_satt']:.2f}) < 4.0 "
                    "(Tipton 2015); Type I error may be inflated—interpret p-value cautiously."
                ),
                "df_satt": round(float(primary["df_satt"]), 4),
            }
        )

    return {
        "available": True,
        "method": "che_rve_cr2",
        "working_model": "CHE",
        "vcov": "CR2",
        "df_method": "Satterthwaite",
        "cluster_col": cluster_col,
        "k": len(converted),
        "num_clusters": int(n_clusters),
        "cluster_sizes": {cid: len(idxs) for cid, idxs in cluster_map.items()},
        "confidence": conf,
        **primary,
        "rho_sensitivity": sens_rows,
        "warnings": warnings_list,
    }


def compute_cumulative_meta(
    studies: Sequence[Mapping[str, Any]],
    *,
    measure: MetaMeasure = "auto",
    estimator: Tau2Estimator = "reml",
    ci_method: MetaCiMethod = "mkh",
    confidence: float = 0.95,
    continuity_correction: float = 0.5,
    sort_by: str | None = "year",
) -> dict[str, Any]:
    """Chronological (or input-order) cumulative random-effects meta-analysis (Lau et al. 1992)."""
    if estimator not in VALID_ESTIMATORS:
        raise ValueError(f"Unsupported estimator {estimator!r}.")
    if ci_method not in VALID_CI_METHODS:
        raise ValueError(f"Unsupported ci_method {ci_method!r}.")
    conf = _require_confidence(confidence)
    cc = _require_finite_float(continuity_correction, "continuity_correction")
    if len(studies) < 2:
        raise ValueError(f"Cumulative meta-analysis requires k >= 2 studies; got {len(studies)}.")

    converted = [
        convert_study_effect(st, measure=measure, continuity_correction=cc, index=idx)
        for idx, st in enumerate(studies)
    ]
    measures_seen = {st["measure"] for st in converted}
    if len(measures_seen) > 1:
        raise ValueError(
            f"Mixed effect measures in compute_cumulative_meta: {sorted(measures_seen)}."
        )
    resolved_measure: ResolvedMeasure = converted[0]["measure"]
    back_transform, _bt_lbl = _back_transform_spec(resolved_measure)

    seen_ids: dict[str, int] = {}
    for st in converted:
        base_id = st["study_id"]
        cnt = seen_ids.get(base_id, 0) + 1
        seen_ids[base_id] = cnt
        if cnt > 1:
            st["study_id"] = f"{base_id}_{cnt}"

    order_basis = "input_order"
    ordered_indices = list(range(len(converted)))
    if sort_by:
        sort_vals: list[float] = []
        all_sortable = True
        for raw_st in studies:
            raw_v = raw_st.get(sort_by)
            if (
                raw_v is None
                or isinstance(raw_v, bool)
                or not isinstance(raw_v, (int, float, np.integer, np.floating))
                or not math.isfinite(float(raw_v))
            ):
                all_sortable = False
                break
            sort_vals.append(float(raw_v))
        if all_sortable:
            ordered_indices = sorted(ordered_indices, key=lambda idx: (sort_vals[idx], idx))
            order_basis = sort_by

    y_ord = np.asarray([converted[i]["yi"] for i in ordered_indices], dtype=np.float64)
    v_ord = np.asarray([converted[i]["vi"] for i in ordered_indices], dtype=np.float64)
    z_crit = float(stats.norm.ppf(1.0 - (1.0 - conf) / 2.0))

    steps: list[dict[str, Any]] = []
    n_cum: int | None = 0
    for step_idx, orig_i in enumerate(ordered_indices, start=1):
        st = converted[orig_i]
        if n_cum is not None:
            st_n = st.get("n")
            if isinstance(st_n, int) and not isinstance(st_n, bool):
                n_cum += st_n
            else:
                n_cum = None

        if step_idx == 1:
            est = float(y_ord[0])
            se = math.sqrt(float(v_ord[0]))
            lo = est - z_crit * se
            hi = est + z_crit * se
            p_val = float(2.0 * stats.norm.sf(abs(est / se)))
            tau2_v: float | None = None
            i2_v: float | None = None
        else:
            y_sub = y_ord[:step_idx]
            v_sub = v_ord[:step_idx]
            fit = _fit_re_core(
                y_sub, v_sub, estimator=estimator, ci_method=ci_method, confidence=conf
            )
            est = float(fit["estimate"])
            se = float(fit["se"])
            lo = float(fit["ci_low"])
            hi = float(fit["ci_high"])
            p_val = float(fit["p"])
            tau2_v = float(fit["tau2"])
            _, _, q0_sub, _ = _weighted_summary(y_sub, v_sub, 0.0)
            df_sub = float(step_idx - 1)
            i2_v = float(max(0.0, (q0_sub - df_sub) / q0_sub)) if q0_sub > 0.0 else 0.0

        row: dict[str, Any] = {
            "step": int(step_idx),
            "k_cum": int(step_idx),
            "added_study_id": st["study_id"],
            "year": st.get("year"),
            "n_cumulative": n_cum,
            "estimate": est,
            "se": se,
            "p": p_val,
            "ci_low": lo,
            "ci_high": hi,
            "tau2": tau2_v,
            "i2": i2_v,
            "i2_percent": None if i2_v is None else 100.0 * i2_v,
        }
        bt = _back_transform_interval(estimate=est, low=lo, high=hi, transform=back_transform)
        if bt is not None:
            row["back_transformed"] = bt
        steps.append(row)

    return {
        "available": True,
        "method": "cumulative_meta_analysis",
        "order_basis": order_basis,
        "estimator": estimator,
        "ci_method": ci_method,
        "confidence": conf,
        "k": len(steps),
        "steps": steps,
    }


def compute_ois_ris(
    *,
    measure: ResolvedMeasure = "generic",
    estimate: float | None = None,
    vi: Sequence[float] | None = None,
    tau2: float = 0.0,
    n_accrued: int | None = None,
    control_event_rate: float | None = None,
    sd_pooled: float | None = None,
    alpha: float = 0.05,
    power: float = 0.80,
    allocation_ratio: float = 1.0,
    studies: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute GRADE Optimal Information Size (OIS) and Wetterslev (2009) D^2-adjusted RIS.

    Uses pure ``scipy.stats.norm`` quantiles and Wetterslev et al. (2009) diversity:
    ``D^2 = 1 - V_FE / V_RE`` and ``RIS = OIS / (1 - D^2)``.
    """
    alpha_f = _require_finite_float(alpha, "alpha")
    power_f = _require_finite_float(power, "power")
    ratio_f = _require_finite_float(allocation_ratio, "allocation_ratio")
    tau2_f = _require_finite_float(tau2, "tau2")
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must satisfy 0 < alpha < 1; got {alpha!r}.")
    if not (0.0 < power_f < 1.0):
        raise ValueError(f"power must satisfy 0 < power < 1; got {power!r}.")
    if ratio_f <= 0.0:
        raise ValueError(f"allocation_ratio must be > 0; got {allocation_ratio!r}.")
    if tau2_f < 0.0:
        raise ValueError(f"tau2 must be >= 0; got {tau2!r}.")

    z_alpha = float(stats.norm.ppf(1.0 - alpha_f / 2.0))
    z_beta = float(stats.norm.ppf(power_f))
    z_sum2 = (z_alpha + z_beta) ** 2

    # Derive study-level vi, n_accrued, control_event_rate, sd_pooled when studies provided
    v_arr: np.ndarray | None = None
    if vi is not None:
        v_list = [_require_finite_float(x, f"vi[{i}]") for i, x in enumerate(vi)]
        if any(x <= 0.0 for x in v_list):
            raise ValueError("All sampling variances vi must be strictly positive.")
        v_arr = np.asarray(v_list, dtype=np.float64)
    elif studies is not None and len(studies) > 0:
        if all("vi" in st and st["vi"] is not None for st in studies):
            v_arr = np.asarray([float(st["vi"]) for st in studies], dtype=np.float64)

    if n_accrued is None and studies is not None and len(studies) > 0:
        if all(
            isinstance(st.get("n"), int) and not isinstance(st.get("n"), bool)
            for st in studies
        ):
            n_accrued = int(sum(int(st["n"]) for st in studies))

    if control_event_rate is None and studies is not None and measure in {"log_or", "log_rr", "rd"}:
        if all(k_c in st for st in studies for k_c in ("c", "d")):
            c_tot = sum(int(st["c"]) for st in studies)
            n2_tot = sum(int(st["c"]) + int(st["d"]) for st in studies)
            if n2_tot > 0 and 0 < c_tot < n2_tot:
                control_event_rate = c_tot / float(n2_tot)

    if sd_pooled is None and studies is not None and measure == "md":
        sds = [
            float(st["sd_pooled"])
            for st in studies
            if st.get("sd_pooled") is not None and float(st["sd_pooled"]) > 0.0
        ]
        if sds:
            sd_pooled = float(np.median(sds))

    # Wetterslev et al. (2009) Diversity D^2 = 1 - V_FE / V_RE
    v_fe: float | None = None
    v_re: float | None = None
    d2 = 0.0
    if v_arr is not None and v_arr.size >= 1:
        sum_w_fe = float(np.sum(1.0 / v_arr))
        sum_w_re = float(np.sum(1.0 / (v_arr + tau2_f)))
        v_fe = 1.0 / sum_w_fe
        v_re = 1.0 / sum_w_re
        d2 = max(0.0, min(1.0 - 1e-12, 1.0 - (v_fe / v_re)))

    if estimate is None:
        return {
            "available": False,
            "method": "ois_d2_ris",
            "measure": measure,
            "d2": d2,
            "d2_percent": 100.0 * d2,
            "reason": "Target or pooled effect estimate is required to compute OIS/RIS.",
        }
    est_f = _require_finite_float(estimate, "estimate")
    if abs(est_f) <= 1e-12:
        return {
            "available": False,
            "method": "ois_d2_ris",
            "measure": measure,
            "alpha": alpha_f,
            "power": power_f,
            "d2": d2,
            "d2_percent": 100.0 * d2,
            "n_accrued": n_accrued,
            "reason": "Effect estimate is indistinguishable from zero; OIS is unbounded.",
        }

    # Fisher-information OIS (always defined for any non-zero effect)
    info_ois = float(z_sum2 / (est_f * est_f))
    info_ris = float(info_ois / (1.0 - d2))
    info_accrued_re = float(1.0 / v_re) if v_re is not None else None

    ois_participants: float | None = None
    ois_basis = "fisher_information"
    p_e_derived: float | None = None

    if measure == "smd":
        ois_participants = float(((1.0 + ratio_f) ** 2 / ratio_f) * z_sum2 / (est_f * est_f))
        ois_basis = "continuous_smd"
    elif measure == "md" and sd_pooled is not None and sd_pooled > 0.0:
        ois_participants = float(
            ((1.0 + ratio_f) ** 2 / ratio_f) * z_sum2 * (sd_pooled * sd_pooled) / (est_f * est_f)
        )
        ois_basis = "continuous_md"
    elif measure == "fisher_z":
        ois_participants = float(z_sum2 / (est_f * est_f) + 3.0)
        ois_basis = "correlation_fisher_z"
    elif measure in {"log_or", "log_rr", "rd"} and control_event_rate is not None:
        pc = _require_finite_float(control_event_rate, "control_event_rate")
        if 0.0 < pc < 1.0:
            if measure == "log_rr":
                if est_f > _EXP_SAFE_LIMIT:
                    pe = 1.0 - 1e-9
                elif est_f < -_EXP_SAFE_LIMIT:
                    pe = 1e-9
                else:
                    pe = min(1.0 - 1e-9, max(1e-9, pc * math.exp(est_f)))
            elif measure == "log_or":
                if est_f > _EXP_SAFE_LIMIT:
                    pe = 1.0 - 1e-9
                elif est_f < -_EXP_SAFE_LIMIT:
                    pe = 1e-9
                else:
                    odds_e = (pc / (1.0 - pc)) * math.exp(est_f)
                    pe = min(1.0 - 1e-9, max(1e-9, odds_e / (1.0 + odds_e)))
            else:
                pe = min(1.0 - 1e-9, max(1e-9, pc + est_f))
            diff = abs(pe - pc)
            if diff > 1e-12:
                p_e_derived = pe
                p_bar = (ratio_f * pe + pc) / (1.0 + ratio_f)
                num_term = (
                    z_alpha * math.sqrt((1.0 + 1.0 / ratio_f) * p_bar * (1.0 - p_bar))
                    + z_beta * math.sqrt(pe * (1.0 - pe) / ratio_f + pc * (1.0 - pc))
                )
                n2_req = (num_term * num_term) / (diff * diff)
                ois_participants = float((1.0 + ratio_f) * n2_req)
                ois_basis = f"binary_{measure}"
    elif (
        measure == "generic"
        and studies is not None
        and v_arr is not None
        and all(
            isinstance(st.get("n"), int) and not isinstance(st.get("n"), bool) and int(st["n"]) > 0
            for st in studies
        )
    ):
        nv_unit = float(
            np.median(
                [float(st["n"]) * float(v_arr[i]) for i, st in enumerate(studies)]
            )
        )
        if nv_unit > 0.0:
            ois_participants = float(z_sum2 * nv_unit / (est_f * est_f))
            ois_basis = "generic_unit_variance"

    # Guard against extreme numerical overflow (> 1e15 participants)
    if ois_participants is not None and (
        not math.isfinite(ois_participants) or ois_participants > 1e15
    ):
        ois_participants = None

    ris_participants: float | None = None
    if ois_participants is not None:
        raw_ris = ois_participants / (1.0 - d2)
        if math.isfinite(raw_ris) and raw_ris <= 1e15:
            ris_participants = float(raw_ris)

    ois_met: bool | None = None
    ris_met: bool | None = None
    info_frac: float | None = None
    if ois_participants is not None and n_accrued is not None:
        ois_met = bool(n_accrued >= ois_participants)
        if ris_participants is not None and ris_participants > 0.0:
            ris_met = bool(n_accrued >= ris_participants)
            info_frac = float(n_accrued / ris_participants)
    elif info_accrued_re is not None and info_ris > 0.0:
        ois_met = bool((1.0 / v_fe) >= info_ois) if v_fe is not None else None
        ris_met = bool(info_accrued_re >= info_ris)
        info_frac = float(info_accrued_re / info_ris)

    return {
        "available": True,
        "method": "ois_d2_ris",
        "measure": measure,
        "ois_basis": ois_basis,
        "alpha": alpha_f,
        "power": power_f,
        "allocation_ratio": ratio_f,
        "target_effect": est_f,
        "control_event_rate": control_event_rate,
        "derived_intervention_event_rate": p_e_derived,
        "d2": float(d2),
        "d2_percent": 100.0 * float(d2),
        "diversity_inflation_factor": float(1.0 / (1.0 - d2)),
        "ois": int(math.ceil(ois_participants)) if ois_participants is not None else None,
        "ois_exact": ois_participants,
        "ris": int(math.ceil(ris_participants)) if ris_participants is not None else None,
        "ris_exact": ris_participants,
        "fisher_info_ois": info_ois,
        "fisher_info_ris": info_ris,
        "fisher_info_accrued_re": info_accrued_re,
        "n_accrued": n_accrued,
        "ois_met": ois_met,
        "ris_met": ris_met,
        "information_fraction": info_frac,
    }


# ---------------------------------------------------------------------------
# Public orchestrator: run_meta_analysis
# ---------------------------------------------------------------------------


def run_meta_analysis(
    studies: Sequence[Mapping[str, Any]],
    *,
    measure: MetaMeasure = "auto",
    estimator: Tau2Estimator = "reml",
    ci_method: MetaCiMethod = "mkh",
    confidence: float = 0.95,
    continuity_correction: float = 0.5,
    trimfill_side: TrimFillSide = "auto",
    include_bias: bool = True,
    include_influence: bool = True,
    subgroup_col: str | None = None,
    moderators: Sequence[str] | None = None,
    binary_method: BinaryMethod = "ivw",
    exclude_double_zero: bool = False,
    cluster_col: str | None = None,
    rho: float = 0.6,
    include_cumulative: bool = True,
    include_ois_ris: bool = True,
) -> dict[str, Any]:
    """Run a complete deterministic fixed- and random-effects meta-analysis."""
    if not isinstance(studies, Sequence) or isinstance(studies, (str, bytes)):
        raise ValueError("'studies' must be a list of study objects.")
    if len(studies) < 2:
        raise ValueError(
            f"Meta-analysis requires at least k >= 2 studies; got k = {len(studies)}."
        )
    if measure not in VALID_MEASURES:
        raise ValueError(
            f"Unsupported measure {measure!r}; expected one of {sorted(VALID_MEASURES)}."
        )
    if estimator not in VALID_ESTIMATORS:
        raise ValueError(
            f"Unsupported estimator {estimator!r}; expected one of {sorted(VALID_ESTIMATORS)}."
        )
    if ci_method not in VALID_CI_METHODS:
        raise ValueError(
            f"Unsupported ci_method {ci_method!r}; expected one of {sorted(VALID_CI_METHODS)}."
        )
    if trimfill_side not in VALID_TRIMFILL_SIDES:
        raise ValueError(
            f"Unsupported trimfill_side {trimfill_side!r}; "
            f"expected one of {sorted(VALID_TRIMFILL_SIDES)}."
        )
    if binary_method not in VALID_BINARY_METHODS:
        raise ValueError(
            f"Unsupported binary_method {binary_method!r}; "
            f"expected one of {sorted(VALID_BINARY_METHODS)}."
        )
    if not isinstance(exclude_double_zero, bool):
        raise ValueError(f"exclude_double_zero must be a boolean; got {exclude_double_zero!r}.")
    rho_f = _require_finite_float(rho, "rho")
    if not (0.0 <= rho_f < 1.0):
        raise ValueError(f"rho must satisfy 0.0 <= rho < 1.0; got {rho!r}.")
    conf = _require_confidence(confidence)
    cc = _require_finite_float(continuity_correction, "continuity_correction")
    if cc <= 0.0:
        raise ValueError(f"continuity_correction must be > 0; got {cc!r}.")

    converted_all = [
        convert_study_effect(st, measure=measure, continuity_correction=cc, index=idx)
        for idx, st in enumerate(studies)
    ]
    measures_seen = {st["measure"] for st in converted_all}
    if len(measures_seen) > 1:
        raise ValueError(
            f"Mixed study effect measures detected in a single meta-analysis: "
            f"{sorted(measures_seen)}. Pass a uniform input format or explicit --measure."
        )
    resolved_measure: ResolvedMeasure = converted_all[0]["measure"]
    back_transform, bt_label = _back_transform_spec(resolved_measure)

    # Disambiguate duplicate study_ids deterministically
    seen_ids: dict[str, int] = {}
    for st in converted_all:
        base_id = st["study_id"]
        count = seen_ids.get(base_id, 0) + 1
        seen_ids[base_id] = count
        if count > 1:
            st["study_id"] = f"{base_id}_{count}"

    has_raw_2x2 = resolved_measure in {"log_or", "log_rr", "rd"} and all(
        all(cell_k in st for cell_k in ("a", "b", "c", "d")) for st in converted_all
    )
    if binary_method == "peto" and resolved_measure != "log_or":
        raise ValueError(
            f"binary_method='peto' is only valid for measure='log_or'; got {resolved_measure!r}."
        )
    if binary_method == "mh" and resolved_measure not in {"log_or", "log_rr", "rd"}:
        raise ValueError(
            "binary_method='mh' is only valid for binary measures ('log_or', 'log_rr', 'rd'); "
            f"got {resolved_measure!r}."
        )
    if binary_method in {"mh", "peto"} and not has_raw_2x2:
        raise ValueError(
            f"binary_method={binary_method!r} requires raw 2x2 cell counts (a, b, c, d) "
            "or (events1, total1, events2, total2) for every study."
        )

    warnings: list[dict[str, Any]] = []

    # Detect double-zero binary studies (a == 0 and c == 0)
    dz_study_ids = [
        st["study_id"] for st in converted_all if bool(st.get("double_zero", False))
    ]
    excluded_dz_ids: list[str] = []
    if dz_study_ids:
        warnings.append(
            {
                "code": "DOUBLE_ZERO_STUDIES_DETECTED",
                "message": (
                    f"Detected {len(dz_study_ids)} double-zero binary study/studies "
                    f"(a = 0, c = 0): {', '.join(dz_study_ids)}. "
                    + (
                        "Excluded from pooling (--exclude-double-zero)."
                        if exclude_double_zero
                        else (
                            "Zero-event studies contribute zero weight in Mantel-Haenszel/Peto."
                            if binary_method in {"mh", "peto"}
                            else "Retained with continuity correction under default IVW; consider "
                            "binary_method='mh'|'peto' or exclude_double_zero=True."
                        )
                    )
                ),
                "double_zero_count": len(dz_study_ids),
                "double_zero_study_ids": dz_study_ids,
                "excluded": exclude_double_zero,
            }
        )

    if exclude_double_zero and has_raw_2x2 and dz_study_ids:
        active_indices = [
            idx for idx, st in enumerate(converted_all) if not bool(st.get("double_zero", False))
        ]
        excluded_dz_ids = list(dz_study_ids)
        if len(active_indices) < 2:
            raise ValueError(
                "Excluding double-zero studies leaves fewer than k = 2 studies "
                f"(remaining={len(active_indices)})."
            )
        converted = [converted_all[i] for i in active_indices]
        raw_active: list[Mapping[str, Any]] = [studies[i] for i in active_indices]
    else:
        converted = converted_all
        raw_active = list(studies)

    y = np.asarray([st["yi"] for st in converted], dtype=np.float64)
    v = np.asarray([st["vi"] for st in converted], dtype=np.float64)
    k = int(y.size)
    df = k - 1
    alpha = 1.0 - conf
    z_crit = float(stats.norm.ppf(1.0 - alpha / 2.0))

    # Fixed-Effect IVW (plus optional MH / Peto rare-event binary pooling)
    mu_fe, sum_w_fe, q_val, w_fe = _weighted_summary(y, v, 0.0)
    se_fe = math.sqrt(1.0 / sum_w_fe)
    z_fe = mu_fe / se_fe
    p_fe = float(2.0 * stats.norm.sf(abs(z_fe)))
    fe_lo = mu_fe - z_crit * se_fe
    fe_hi = mu_fe + z_crit * se_fe
    p_q = float(stats.chi2.sf(q_val, df))

    fixed_effect: dict[str, Any] = {
        "estimate": float(mu_fe),
        "se": float(se_fe),
        "z": float(z_fe),
        "p": float(p_fe),
        "ci_low": float(fe_lo),
        "ci_high": float(fe_hi),
        "confidence": conf,
    }
    bt_fe = _back_transform_interval(
        estimate=mu_fe, low=fe_lo, high=fe_hi, transform=back_transform
    )
    if bt_fe is not None:
        fixed_effect["back_transformed"] = bt_fe

    binary_pooling: dict[str, Any] | None = None
    if binary_method == "mh" and (
        resolved_measure == "log_or"
        or resolved_measure == "log_rr"
        or resolved_measure == "rd"
    ):
        binary_pooling = mantel_haenszel_pool(
            studies,
            measure=resolved_measure,
            confidence=conf,
            exclude_double_zero=exclude_double_zero,
        )
        if binary_pooling.get("available"):
            fixed_effect = {
                "method": "mh",
                "estimate": binary_pooling["estimate"],
                "se": binary_pooling["se"],
                "z": binary_pooling["z"],
                "p": binary_pooling["p"],
                "ci_low": binary_pooling["ci_low"],
                "ci_high": binary_pooling["ci_high"],
                "confidence": conf,
            }
            if "back_transformed" in binary_pooling:
                fixed_effect["back_transformed"] = dict(binary_pooling["back_transformed"])
        else:
            warnings.append(
                {
                    "code": "BINARY_POOLING_DEGENERATE",
                    "message": str(binary_pooling.get("reason") or "MH pooling unavailable."),
                }
            )
    elif binary_method == "peto":
        binary_pooling = peto_pool(
            studies,
            confidence=conf,
            exclude_double_zero=exclude_double_zero,
        )
        for w_item in binary_pooling.get("warnings", []):
            warnings.append(dict(w_item))
        if binary_pooling.get("available"):
            fixed_effect = {
                "method": "peto",
                "estimate": binary_pooling["estimate"],
                "se": binary_pooling["se"],
                "z": binary_pooling["z"],
                "p": binary_pooling["p"],
                "ci_low": binary_pooling["ci_low"],
                "ci_high": binary_pooling["ci_high"],
                "confidence": conf,
            }
            if "back_transformed" in binary_pooling:
                fixed_effect["back_transformed"] = dict(binary_pooling["back_transformed"])
        else:
            warnings.append(
                {
                    "code": "BINARY_POOLING_DEGENERATE",
                    "message": str(binary_pooling.get("reason") or "Peto pooling unavailable."),
                }
            )
    elif exclude_double_zero and has_raw_2x2:
        binary_pooling = {
            "available": True,
            "method": "ivw",
            "measure": resolved_measure,
            "double_zero_count": len(dz_study_ids),
            "double_zero_study_ids": dz_study_ids,
            "excluded_double_zero_studies": excluded_dz_ids,
        }

    # All 4 tau^2 estimators for sensitivity reporting
    tau2_all: dict[str, float] = {
        "dl": estimate_tau2(y.tolist(), v.tolist(), estimator="dl"),
        "pm": estimate_tau2(y.tolist(), v.tolist(), estimator="pm"),
        "reml": estimate_tau2(y.tolist(), v.tolist(), estimator="reml"),
        "sj": estimate_tau2(y.tolist(), v.tolist(), estimator="sj"),
    }
    tau2 = tau2_all[estimator]

    re_core = _fit_re_core(
        y,
        v,
        estimator=estimator,
        ci_method=ci_method,
        confidence=conf,
        tau2_override=tau2,
    )
    w_re: np.ndarray = re_core["weights_raw"]
    sum_w_re = float(re_core["sum_w"])

    mkh_block = dict(re_core["mkh"])
    wald_block = dict(re_core["wald"])
    bt_mkh = _back_transform_interval(
        estimate=mkh_block["estimate"],
        low=mkh_block["ci_low"],
        high=mkh_block["ci_high"],
        transform=back_transform,
    )
    if bt_mkh is not None:
        mkh_block["back_transformed"] = bt_mkh
    bt_wald = _back_transform_interval(
        estimate=wald_block["estimate"],
        low=wald_block["ci_low"],
        high=wald_block["ci_high"],
        transform=back_transform,
    )
    if bt_wald is not None:
        wald_block["back_transformed"] = bt_wald

    random_effects: dict[str, Any] = {
        "estimator": estimator,
        "ci_method": ci_method,
        "estimate": re_core["estimate"],
        "se": re_core["se"],
        "statistic": re_core["statistic"],
        "df": re_core["df"],
        "p": re_core["p"],
        "ci_low": re_core["ci_low"],
        "ci_high": re_core["ci_high"],
        "confidence": conf,
        "mkh": mkh_block,
        "wald": wald_block,
    }
    bt_re = _back_transform_interval(
        estimate=re_core["estimate"],
        low=re_core["ci_low"],
        high=re_core["ci_high"],
        transform=back_transform,
    )
    if bt_re is not None:
        random_effects["back_transformed"] = bt_re

    # Heterogeneity & Q-profile CI
    qp = q_profile_ci(y.tolist(), v.tolist(), confidence=conf)
    s2_typ = float(qp["typical_sampling_variance"])
    i2_q = float(max(0.0, (q_val - float(df)) / q_val)) if q_val > 0.0 else 0.0
    i2_re = float(tau2 / (tau2 + s2_typ)) if (tau2 + s2_typ) > 0.0 else 0.0
    h2_q = float(q_val / float(df))
    h2_re = float((tau2 + s2_typ) / s2_typ) if s2_typ > 0.0 else 1.0

    heterogeneity: dict[str, Any] = {
        "q": float(q_val),
        "df": int(df),
        "p_q": float(p_q),
        "tau2": float(tau2),
        "tau": float(math.sqrt(tau2)),
        "tau2_ci": qp["tau2_ci"],
        "tau_ci": qp["tau_ci"],
        "i2": i2_q,
        "i2_percent": 100.0 * i2_q,
        "i2_re": i2_re,
        "i2_re_percent": 100.0 * i2_re,
        "i2_ci": qp["i2_ci"],
        "i2_percent_ci": qp["i2_percent_ci"],
        "h2": h2_q,
        "h2_re": h2_re,
        "typical_sampling_variance": s2_typ,
        "ci_method": "q_profile",
        "tau2_estimators": tau2_all,
    }

    # Prediction interval (IntHout et al. 2016; k >= 3)
    prediction_interval: dict[str, Any]
    if k >= 3:
        df_pi = k - 2
        se_pi = math.sqrt(tau2 + float(re_core["se"]) ** 2)
        t_pi = float(stats.t.ppf(1.0 - alpha / 2.0, df_pi))
        pi_low = float(re_core["estimate"] - t_pi * se_pi)
        pi_high = float(re_core["estimate"] + t_pi * se_pi)
        prediction_interval = {
            "available": True,
            "method": "inthout_2016",
            "confidence": conf,
            "df": int(df_pi),
            "se_pi": float(se_pi),
            "low": pi_low,
            "high": pi_high,
        }
        bt_pi = _back_transform_interval(low=pi_low, high=pi_high, transform=back_transform)
        if bt_pi is not None:
            prediction_interval["back_transformed"] = {
                "transform": bt_pi["transform"],
                "low": bt_pi["ci_low"],
                "high": bt_pi["ci_high"],
            }
    else:
        prediction_interval = {
            "available": False,
            "method": "inthout_2016",
            "confidence": conf,
            "reason": "95% Prediction Interval (IntHout 2016) requires at least k >= 3 studies.",
        }

    # Per-study summary records with weights & CIs
    study_rows: list[dict[str, Any]] = []
    for idx, st in enumerate(converted):
        yi_val = float(st["yi"])
        sei_val = float(st["sei"])
        ci_l = float(yi_val - z_crit * sei_val)
        ci_h = float(yi_val + z_crit * sei_val)
        wfe_share = float(w_fe[idx] / sum_w_fe)
        wre_share = float(w_re[idx] / sum_w_re)
        row = dict(st)
        row.update(
            {
                "ci_low": ci_l,
                "ci_high": ci_h,
                "weight_fe": wfe_share,
                "weight_fe_pct": 100.0 * wfe_share,
                "weight_re": wre_share,
                "weight_re_pct": 100.0 * wre_share,
            }
        )
        if subgroup_col is not None and subgroup_col in raw_active[idx]:
            row["subgroup"] = str(raw_active[idx][subgroup_col]).strip()
        if cluster_col is not None and cluster_col in raw_active[idx]:
            row["cluster"] = str(raw_active[idx][cluster_col]).strip()
        bt_st = _back_transform_interval(
            estimate=yi_val, low=ci_l, high=ci_h, transform=back_transform
        )
        if bt_st is not None:
            row["back_transformed"] = bt_st
        study_rows.append(row)

    if k == 2 and ci_method == "mkh":
        warnings.append(
            {
                "code": "MKH_SMALL_K_WARNING",
                "message": (
                    "Modified Hartung-Knapp (mKH) with k = 2 studies uses t(df=1), producing "
                    "very wide confidence intervals; inspect the accompanying Wald RE CI as a "
                    "sensitivity check."
                ),
            }
        )
    if any(st["continuity_corrected"] for st in study_rows):
        n_cc = sum(1 for st in study_rows if st["continuity_corrected"])
        warnings.append(
            {
                "code": "CONTINUITY_CORRECTION_APPLIED",
                "message": (
                    f"Haldane-Anscombe continuity correction (+{cc:g}) was applied to "
                    f"{n_cc} study/studies containing zero cells."
                ),
                "corrected_studies": n_cc,
            }
        )

    study_ids = [st["study_id"] for st in study_rows]
    publication_bias: dict[str, Any] = {}
    if include_bias:
        eg = egger_test(y.tolist(), v.tolist(), confidence=conf, measure=resolved_measure)
        for w_item in eg.get("warnings", []):
            warnings.append(dict(w_item))
        begg = begg_mazumdar_test(y.tolist(), v.tolist())
        tf = trim_and_fill(
            y.tolist(),
            v.tolist(),
            study_ids=study_ids,
            estimator=estimator,
            ci_method=ci_method,
            confidence=conf,
            side=trimfill_side,
            back_transform=back_transform,
        )
        pp = pet_peese_test(
            y.tolist(),
            v.tolist(),
            confidence=conf,
            back_transform=back_transform,
        )
        mv = mathur_vanderweele_sensitivity(
            y.tolist(),
            v.tolist(),
            estimator=estimator,
            ci_method=ci_method,
            confidence=conf,
            back_transform=back_transform,
        )
        publication_bias = {
            "egger": eg,
            "begg_mazumdar": begg,
            "trim_and_fill": tf,
            "pet_peese": pp,
            "mathur_vanderweele": mv,
        }
        if resolved_measure == "smd":
            if all("n1" in st and "n2" in st for st in study_rows):
                pr = pustejovsky_rodgers_test(
                    y.tolist(),
                    [int(st["n1"]) for st in study_rows],
                    [int(st["n2"]) for st in study_rows],
                    confidence=conf,
                )
            else:
                pr = {
                    "available": False,
                    "method": "pustejovsky_rodgers_2019",
                    "k": k,
                    "reason": (
                        "Pustejovsky-Rodgers (2019) test requires per-arm sample sizes "
                        "(n1, n2) for all studies."
                    ),
                }
            publication_bias["pustejovsky_rodgers"] = pr
        if resolved_measure == "log_or":
            if has_raw_2x2:
                publication_bias["peters"] = peters_test(
                    study_rows, confidence=conf, continuity_correction=cc
                )
                publication_bias["harbord"] = harbord_test(study_rows, confidence=conf)
            else:
                publication_bias["peters"] = {
                    "available": False,
                    "method": "peters_2006",
                    "k": k,
                    "reason": "Peters' (2006) test requires raw 2x2 counts (a, b, c, d).",
                }
                publication_bias["harbord"] = {
                    "available": False,
                    "method": "harbord_2006",
                    "k": k,
                    "reason": "Harbord's (2006) test requires raw 2x2 counts (a, b, c, d).",
                }
        if has_raw_2x2 and resolved_measure in {"log_or", "log_rr", "rd"}:
            bin_m: Literal["log_or", "log_rr", "rd"] = resolved_measure  # type: ignore[assignment]
            publication_bias["mfi"] = meta_fragility_index(
                study_rows,
                measure=bin_m,
                estimator=estimator,
                ci_method=ci_method,
                confidence=conf,
                continuity_correction=cc,
                max_iter=50,
            )

    influence: dict[str, Any] = {}
    if include_influence:
        influence = leave_one_out_and_baujat(
            y.tolist(),
            v.tolist(),
            study_ids=study_ids,
            estimator=estimator,
            ci_method=ci_method,
            confidence=conf,
            back_transform=back_transform,
        )

    result: dict[str, Any] = {
        "method": "meta_analysis",
        "measure": resolved_measure,
        "binary_method": binary_method,
        "back_transform": back_transform,
        "back_transform_label": bt_label,
        "estimator": estimator,
        "ci_method": ci_method,
        "confidence": conf,
        "k": k,
        "studies": study_rows,
        "fixed_effect": fixed_effect,
        "random_effects": random_effects,
        "heterogeneity": heterogeneity,
        "prediction_interval": prediction_interval,
        "publication_bias": publication_bias,
        "influence": influence,
        "warnings": warnings,
    }

    if binary_pooling is not None:
        result["binary_pooling"] = binary_pooling

    if subgroup_col is not None:
        result["subgroup_analysis"] = subgroup_analysis(
            raw_active,
            subgroup_col=subgroup_col,
            measure=resolved_measure,
            estimator=estimator,
            ci_method=ci_method,
            confidence=conf,
            continuity_correction=cc,
        )

    if moderators is not None and len(moderators) > 0:
        result["meta_regression"] = meta_regression(
            raw_active,
            moderators=moderators,
            measure=resolved_measure,
            estimator=estimator,
            ci_method=ci_method,
            confidence=conf,
            continuity_correction=cc,
        )

    if cluster_col is not None:
        che_res = che_rve_meta(
            raw_active,
            cluster_col=cluster_col,
            rho=rho_f,
            measure=resolved_measure,
            confidence=conf,
            continuity_correction=cc,
        )
        for w_item in che_res.get("warnings", []):
            warnings.append(dict(w_item))
        result["che_rve"] = che_res

    if include_cumulative:
        result["cumulative"] = compute_cumulative_meta(
            raw_active,
            measure=resolved_measure,
            estimator=estimator,
            ci_method=ci_method,
            confidence=conf,
            continuity_correction=cc,
        )

    if include_ois_ris:
        result["ois_ris"] = compute_ois_ris(
            measure=resolved_measure,
            estimate=float(re_core["estimate"]),
            vi=v.tolist(),
            tau2=float(tau2),
            studies=study_rows,
            alpha=1.0 - conf,
        )

    return result


__all__ = [
    "BinaryMethod",
    "MetaCiMethod",
    "MetaMeasure",
    "ResolvedMeasure",
    "Tau2Estimator",
    "TrimFillSide",
    "VALID_BINARY_METHODS",
    "VALID_CI_METHODS",
    "VALID_ESTIMATORS",
    "VALID_MEASURES",
    "VALID_TRIMFILL_SIDES",
    "begg_mazumdar_test",
    "che_rve_meta",
    "compute_cumulative_meta",
    "compute_ois_ris",
    "convert_study_effect",
    "egger_test",
    "estimate_tau2",
    "harbord_test",
    "influence_diagnostics",
    "leave_one_out_and_baujat",
    "mantel_haenszel_pool",
    "mathur_vanderweele_sensitivity",
    "meta_fragility_index",
    "meta_regression",
    "pet_peese_test",
    "peters_test",
    "peto_pool",
    "pustejovsky_rodgers_test",
    "q_profile_ci",
    "run_meta_analysis",
    "subgroup_analysis",
    "trim_and_fill",
    "walsh_fragility_index",
]
