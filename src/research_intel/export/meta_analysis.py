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
    Small-study bias   Egger et al. (1997), BMJ 315:629; Begg & Mazumdar (1994), Biometrics 50:1088
    Trim-and-fill      Duval & Tweedie (2000), Biometrics 56:455-463 (L0 estimator)
    Influence          Baujat et al. (2002), Stat. Med. 21:2641-2652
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

VALID_MEASURES: frozenset[str] = frozenset(
    {"auto", "generic", "smd", "md", "log_or", "log_rr", "rd", "fisher_z"}
)
VALID_ESTIMATORS: frozenset[str] = frozenset({"dl", "pm", "reml", "sj"})
VALID_CI_METHODS: frozenset[str] = frozenset({"mkh", "wald"})
VALID_TRIMFILL_SIDES: frozenset[str] = frozenset({"auto", "left", "right"})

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
        sei = math.sqrt(vi)
    elif resolved in {"log_or", "log_rr", "rd"}:
        a, b, c, d = _extract_2x2(study, study_id)
        n_total = a + b + c + d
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
                    "inherent correlation between log OR and its standard error; interpret "
                    "alongside Peters/Harbord-style sensitivity assessments."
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
    """Compute Leave-One-Out sensitivity estimates and Baujat (2002) influence coordinates."""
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
    q_re_full = float(full_fit["q_re"])
    z_crit = float(stats.norm.ppf(1.0 - (1.0 - conf) / 2.0))

    loo_rows: list[dict[str, Any]] = []
    baujat_rows: list[dict[str, Any]] = []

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

    return {
        "leave_one_out": loo_rows,
        "baujat": baujat_rows,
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
    conf = _require_confidence(confidence)
    cc = _require_finite_float(continuity_correction, "continuity_correction")
    if cc <= 0.0:
        raise ValueError(f"continuity_correction must be > 0; got {cc!r}.")

    converted = [
        convert_study_effect(st, measure=measure, continuity_correction=cc, index=idx)
        for idx, st in enumerate(studies)
    ]
    measures_seen = {st["measure"] for st in converted}
    if len(measures_seen) > 1:
        raise ValueError(
            f"Mixed study effect measures detected in a single meta-analysis: "
            f"{sorted(measures_seen)}. Pass a uniform input format or explicit --measure."
        )
    resolved_measure: ResolvedMeasure = converted[0]["measure"]
    back_transform, bt_label = _back_transform_spec(resolved_measure)

    # Disambiguate duplicate study_ids deterministically
    seen_ids: dict[str, int] = {}
    for st in converted:
        base_id = st["study_id"]
        count = seen_ids.get(base_id, 0) + 1
        seen_ids[base_id] = count
        if count > 1:
            st["study_id"] = f"{base_id}_{count}"

    y = np.asarray([st["yi"] for st in converted], dtype=np.float64)
    v = np.asarray([st["vi"] for st in converted], dtype=np.float64)
    k = int(y.size)
    df = k - 1
    alpha = 1.0 - conf
    z_crit = float(stats.norm.ppf(1.0 - alpha / 2.0))

    # Fixed-Effect IVW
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
        bt_st = _back_transform_interval(
            estimate=yi_val, low=ci_l, high=ci_h, transform=back_transform
        )
        if bt_st is not None:
            row["back_transformed"] = bt_st
        study_rows.append(row)

    warnings: list[dict[str, Any]] = []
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
        publication_bias = {
            "egger": eg,
            "begg_mazumdar": begg,
            "trim_and_fill": tf,
        }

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

    return {
        "method": "meta_analysis",
        "measure": resolved_measure,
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


__all__ = [
    "MetaCiMethod",
    "MetaMeasure",
    "ResolvedMeasure",
    "Tau2Estimator",
    "TrimFillSide",
    "VALID_CI_METHODS",
    "VALID_ESTIMATORS",
    "VALID_MEASURES",
    "VALID_TRIMFILL_SIDES",
    "begg_mazumdar_test",
    "convert_study_effect",
    "egger_test",
    "estimate_tau2",
    "leave_one_out_and_baujat",
    "q_profile_ci",
    "run_meta_analysis",
    "trim_and_fill",
]
