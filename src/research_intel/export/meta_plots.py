"""Okabe-Ito publication-grade Forest and Contour-Enhanced Funnel plots for meta-analysis.

All figures are saved via :func:`research_intel.export.figstyle.save` as a path-safe 4-file
bundle (``PNG + SVG + CSV + JSON``) with automatic CWE-1236 CSV neutralization, Turkish decimal
comma formatting when ``locale="tr"``, and unmistakable synthetic watermarking when
``synthetic=True``.
"""

from __future__ import annotations

import math
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import matplotlib
import numpy as np
from scipy import stats

matplotlib.use("Agg")
import matplotlib.font_manager as fm
import matplotlib.pyplot as plt
from matplotlib.gridspec import GridSpec
from matplotlib.patches import Patch, Polygon

from research_intel.core.security import PathEscapeError, is_windows_reserved_name
from research_intel.export import figstyle

_BUNDLE_SUFFIXES: frozenset[str] = frozenset({".png", ".svg", ".csv", ".json"})
_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![/\\])")
_HAS_ARIAL: bool | None = None

_MEASURE_LABELS_EN: dict[str, str] = {
    "generic": "Effect Size",
    "smd": "Hedges' g (SMD)",
    "md": "Mean Difference (MD)",
    "log_or": "Log Odds Ratio",
    "log_rr": "Log Risk Ratio",
    "rd": "Risk Difference",
    "fisher_z": "Fisher's z",
}

_MEASURE_LABELS_TR: dict[str, str] = {
    "generic": "Etki Büyüklüğü",
    "smd": "Hedges g (SMD)",
    "md": "Ortalama Farkı (MD)",
    "log_or": "Log Olasılık Oranı (log OR)",
    "log_rr": "Log Risk Oranı (log RR)",
    "rd": "Risk Farkı (RD)",
    "fisher_z": "Fisher z",
}


def _apply_plot_style() -> None:
    """Apply Okabe-Ito figstyle with clean sans-serif fallback on headless Linux without Arial."""
    global _HAS_ARIAL
    figstyle.apply()
    if _HAS_ARIAL is None:
        try:
            fm.findfont("Arial", fallback_to_default=False)
            _HAS_ARIAL = True
        except ValueError:
            _HAS_ARIAL = False
    if not _HAS_ARIAL:
        plt.rcParams["font.family"] = "sans-serif"
        plt.rcParams["font.sans-serif"] = ["DejaVu Sans", "Liberation Sans", "Arial", "sans-serif"]


def _split_output_target(output_path: Path | str, *, default_stem: str) -> tuple[Path, str]:
    """Resolve ``output_path`` into ``(output_dir, safe_stem)`` for :func:`figstyle.save`."""
    raw = str(output_path).strip()
    if not raw:
        raise PathEscapeError("Plot output path must not be empty.")
    if "\x00" in raw:
        raise PathEscapeError("Plot output path must not contain null bytes.")
    if raw.startswith(("\\\\", "//")):
        raise PathEscapeError(
            f"UNC or network path is forbidden in plot output path: {output_path!r}"
        )
    if _DRIVE_RELATIVE_RE.match(raw):
        raise PathEscapeError(
            f"Drive-relative path is forbidden in plot output path: {output_path!r}"
        )
    # Normalize Windows backslash separators before traversal check so payloads like
    # ``a\\..\\b/c.png`` are blocked consistently on POSIX as well as Windows (G4).
    normalized = raw.replace("\\", "/")
    if ".." in Path(normalized).parts or ".." in [seg for seg in normalized.split("/") if seg]:
        raise PathEscapeError(
            f"Parent traversal ('..') is forbidden in plot output path: {output_path!r}"
        )
    if sys.platform != "win32" and "\\" in raw:
        raise PathEscapeError(
            f"Backslash ('\\\\') is forbidden in POSIX plot output path: {output_path!r}"
        )

    target = Path(raw)
    if target.exists() and target.is_dir():
        out_dir = target
        stem = default_stem
    elif target.suffix.lower() in _BUNDLE_SUFFIXES:
        out_dir = target.parent
        stem = target.stem
    else:
        out_dir = target.parent
        stem = target.name

    stem = stem.strip()
    if (
        not stem
        or stem in {".", ".."}
        or "/" in stem
        or "\\" in stem
        or ":" in stem
        or stem != stem.rstrip(". \t\r\n")
        or is_windows_reserved_name(stem)
    ):
        raise PathEscapeError(
            f"Invalid figure filename stem derived from {output_path!r}: {stem!r}"
        )
    return out_dir, stem


def _fmt_num(val: float, *, decimals: int = 2, locale: str = "en") -> str:
    txt = f"{val:.{decimals}f}"
    return txt.replace(".", ",") if locale == "tr" else txt


def _fmt_p(p_val: float, *, locale: str = "en") -> str:
    if p_val < 0.001:
        return "< 0,001" if locale == "tr" else "< 0.001"
    return _fmt_num(p_val, decimals=3, locale=locale)


def _validate_meta_result(meta_result: Mapping[str, Any]) -> None:
    if not isinstance(meta_result, Mapping):
        raise ValueError("meta_result must be a mapping returned by run_meta_analysis().")
    for req in ("studies", "fixed_effect", "random_effects", "heterogeneity"):
        if req not in meta_result:
            raise ValueError(f"meta_result is missing required key '{req}'.")
    if not meta_result["studies"]:
        raise ValueError("meta_result['studies'] must be non-empty.")


def _draw_diamond(
    ax: Any,
    *,
    center_x: float,
    low_x: float,
    high_x: float,
    center_y: float,
    half_height: float,
    facecolor: str,
    edgecolor: str = "#000000",
    zorder: int = 4,
) -> None:
    verts = [
        (low_x, center_y),
        (center_x, center_y + half_height),
        (high_x, center_y),
        (center_x, center_y - half_height),
    ]
    poly = Polygon(
        verts,
        closed=True,
        facecolor=facecolor,
        edgecolor=edgecolor,
        linewidth=1.0,
        zorder=zorder,
    )
    ax.add_patch(poly)


def render_forest_plot(
    meta_result: Mapping[str, Any],
    output_path: Path | str,
    *,
    title: str | None = None,
    locale: str = "en",
    synthetic: bool = False,
    script: str = "ri stats meta",
) -> dict[str, Any]:
    """Render an Okabe-Ito publication-grade Forest Plot (PNG + SVG + CSV + JSON bundle).

    Includes RE-weight-scaled study boxes, 95% CIs, null reference line, pooled Fixed-Effect
    and Random-Effects diamonds, dashed IntHout (2016) 95% Prediction Interval whisker (when
    ``k >= 3``), side table (Study | Effect [95% CI] | Weight), and heterogeneity footer.
    """
    _validate_meta_result(meta_result)
    out_dir, stem = _split_output_target(output_path, default_stem="forest_plot")
    _apply_plot_style()

    is_tr = str(locale).lower().startswith("tr")
    loc_key = "tr" if is_tr else "en"

    studies = list(meta_result["studies"])
    fe = meta_result["fixed_effect"]
    re = meta_result["random_effects"]
    het = meta_result["heterogeneity"]
    pi = meta_result.get("prediction_interval") or {}
    measure = str(meta_result.get("measure", "generic"))
    estimator = str(re.get("estimator", "reml")).upper()
    ci_method = str(re.get("ci_method", "mkh")).upper()
    conf = float(meta_result.get("confidence", 0.95))
    conf_pct = int(round(conf * 100))

    has_pi = bool(pi.get("available")) and pi.get("low") is not None and pi.get("high") is not None
    k = len(studies)
    summary_rows = 3 if has_pi else 2
    total_rows = k + summary_rows + 1  # +1 divider gap

    # Y coordinates from top (total_rows - 1) down to 0
    y_studies = [float(total_rows - 1 - i) for i in range(k)]
    y_divider = float(summary_rows)
    y_fe = float(summary_rows - 1)
    y_re = float(summary_rows - 2)
    y_pi = 0.0 if has_pi else None

    # Compute safe finite x-axis bounds across all CIs, diamonds, PI, and null=0
    x_candidates: list[float] = [
        0.0,
        float(fe["ci_low"]),
        float(fe["ci_high"]),
        float(re["ci_low"]),
        float(re["ci_high"]),
    ]
    for st in studies:
        x_candidates.append(float(st["ci_low"]))
        x_candidates.append(float(st["ci_high"]))
    if has_pi:
        x_candidates.append(float(pi["low"]))
        x_candidates.append(float(pi["high"]))

    x_min = min(x_candidates)
    x_max = max(x_candidates)
    span = x_max - x_min
    if not math.isfinite(span) or span <= 1e-12:
        pad = max(0.5, abs(x_min) * 0.25)
    else:
        pad = 0.08 * span
    xlim = (x_min - pad, x_max + pad)

    fig_w = max(figstyle.TEXT_WIDTH_IN * 1.55, 9.6)
    fig_h = max(3.8, 1.9 + 0.38 * total_rows)
    fig = plt.figure(figsize=(fig_w, fig_h))
    gs = GridSpec(1, 3, width_ratios=[1.9, 3.3, 2.3], wspace=0.04, figure=fig)

    ax_left = fig.add_subplot(gs[0, 0])
    ax_mid = fig.add_subplot(gs[0, 1])
    ax_right = fig.add_subplot(gs[0, 2])

    y_lo, y_hi = -0.8, float(total_rows) + 0.25
    for ax in (ax_left, ax_mid, ax_right):
        ax.set_ylim(y_lo, y_hi)

    ax_left.axis("off")
    ax_right.axis("off")
    ax_left.set_xlim(0.0, 1.0)
    ax_right.set_xlim(0.0, 1.0)

    # Column headers
    hdr_y = float(total_rows) - 0.15
    study_hdr = "Çalışma" if is_tr else "Study"
    effect_hdr = (
        f"Etki [%{conf_pct} GA]   Ağ. (%)"
        if is_tr
        else f"Effect [{conf_pct}% CI]   Wt (%)"
    )
    ax_left.text(0.02, hdr_y, study_hdr, ha="left", va="center", fontweight="bold", fontsize=9.5)
    ax_right.text(0.04, hdr_y, effect_hdr, ha="left", va="center", fontweight="bold", fontsize=9.5)

    # Center forest panel styling
    ax_mid.set_xlim(*xlim)
    ax_mid.axvline(0.0, color="#4D4D4D", linestyle="--", linewidth=1.0, zorder=1)
    ax_mid.axvline(
        float(re["estimate"]),
        color=figstyle.PALETTE[2],
        linestyle=":",
        linewidth=1.1,
        alpha=0.75,
        zorder=1,
    )
    ax_mid.axhline(y_divider, color="#BBBBBB", linestyle="-", linewidth=0.8, zorder=1)
    ax_mid.set_yticks([])
    ax_mid.spines["left"].set_visible(False)
    ax_mid.grid(axis="x", alpha=0.3)
    ax_mid.grid(axis="y", visible=False)

    xlabel = (_MEASURE_LABELS_TR if is_tr else _MEASURE_LABELS_EN).get(measure, "Effect Size")
    ax_mid.set_xlabel(xlabel)
    if is_tr:
        figstyle.turkish_decimal(ax_mid, axis="x", decimals=2)

    weights_re = [max(0.0, float(st["weight_re"])) for st in studies]
    max_w = max(weights_re) if weights_re and max(weights_re) > 0.0 else 1.0

    csv_rows: list[list[Any]] = []
    for st, y_pos in zip(studies, y_studies, strict=True):
        yi_v = float(st["yi"])
        lo_v = float(st["ci_low"])
        hi_v = float(st["ci_high"])
        w_re_pct = float(st["weight_re_pct"])
        w_fe_pct = float(st["weight_fe_pct"])
        label = str(st.get("label") or st["study_id"])
        if len(label) > 32:
            label = label[:29] + "..."

        # Study CI whisker + weight-scaled square marker (Okabe-Ito Blue #0072B2)
        ax_mid.plot([lo_v, hi_v], [y_pos, y_pos], color="#000000", linewidth=1.25, zorder=2)
        cap = 0.10
        ax_mid.plot(
            [lo_v, lo_v], [y_pos - cap, y_pos + cap], color="#000000", linewidth=1.0, zorder=2
        )
        ax_mid.plot(
            [hi_v, hi_v], [y_pos - cap, y_pos + cap], color="#000000", linewidth=1.0, zorder=2
        )

        ms = 4.5 + 6.0 * math.sqrt(max(0.0, float(st["weight_re"])) / max_w)
        ax_mid.plot(
            yi_v,
            y_pos,
            marker="s",
            markersize=ms,
            color=figstyle.PALETTE[0],
            markeredgecolor="#000000",
            markeredgewidth=0.6,
            zorder=3,
        )

        ax_left.text(0.02, y_pos, label, ha="left", va="center", fontsize=8.8)
        eff_txt = (
            f"{_fmt_num(yi_v, locale=loc_key)} "
            f"[{_fmt_num(lo_v, locale=loc_key)}, {_fmt_num(hi_v, locale=loc_key)}]  "
            f"{_fmt_num(w_re_pct, decimals=1, locale=loc_key)}%"
        )
        ax_right.text(
            0.04, y_pos, eff_txt, ha="left", va="center", fontsize=8.5, family="monospace"
        )

        csv_rows.append(
            [
                "study",
                st["study_id"],
                yi_v,
                float(st["sei"]),
                lo_v,
                hi_v,
                w_fe_pct,
                w_re_pct,
            ]
        )

    # Pooled Fixed-Effect diamond (Okabe-Ito Sky Blue #56B4E9)
    fe_est = float(fe["estimate"])
    fe_lo = float(fe["ci_low"])
    fe_hi = float(fe["ci_high"])
    _draw_diamond(
        ax_mid,
        center_x=fe_est,
        low_x=fe_lo,
        high_x=fe_hi,
        center_y=y_fe,
        half_height=0.25,
        facecolor=figstyle.PALETTE[5],
    )
    fe_label = "Sabit Etki (IVW)" if is_tr else "Fixed Effect (IVW)"
    ax_left.text(0.02, y_fe, fe_label, ha="left", va="center", fontweight="bold", fontsize=8.8)
    ax_right.text(
        0.04,
        y_fe,
        f"{_fmt_num(fe_est, locale=loc_key)} "
        f"[{_fmt_num(fe_lo, locale=loc_key)}, {_fmt_num(fe_hi, locale=loc_key)}]  100%",
        ha="left",
        va="center",
        fontweight="bold",
        fontsize=8.5,
        family="monospace",
    )
    csv_rows.append(["fixed_effect", "FE_IVW", fe_est, float(fe["se"]), fe_lo, fe_hi, 100.0, ""])

    # Pooled Random-Effects diamond (Okabe-Ito Bluish Green #009E73)
    re_est = float(re["estimate"])
    re_lo = float(re["ci_low"])
    re_hi = float(re["ci_high"])
    _draw_diamond(
        ax_mid,
        center_x=re_est,
        low_x=re_lo,
        high_x=re_hi,
        center_y=y_re,
        half_height=0.28,
        facecolor=figstyle.PALETTE[2],
    )
    re_label = (
        f"Rastgele Etkiler ({estimator}, {ci_method})"
        if is_tr
        else f"Random Effects ({estimator}, {ci_method})"
    )
    ax_left.text(0.02, y_re, re_label, ha="left", va="center", fontweight="bold", fontsize=8.8)
    ax_right.text(
        0.04,
        y_re,
        f"{_fmt_num(re_est, locale=loc_key)} "
        f"[{_fmt_num(re_lo, locale=loc_key)}, {_fmt_num(re_hi, locale=loc_key)}]  100%",
        ha="left",
        va="center",
        fontweight="bold",
        fontsize=8.5,
        family="monospace",
    )
    csv_rows.append(
        [
            "random_effects",
            f"RE_{estimator}_{ci_method}",
            re_est,
            float(re["se"]),
            re_lo,
            re_hi,
            "",
            100.0,
        ]
    )

    # Prediction Interval dashed whisker (Okabe-Ito Orange #E69F00)
    if has_pi and y_pi is not None:
        pi_lo = float(pi["low"])
        pi_hi = float(pi["high"])
        ax_mid.plot(
            [pi_lo, pi_hi],
            [y_pi, y_pi],
            color=figstyle.PALETTE[1],
            linestyle="--",
            linewidth=2.0,
            zorder=3,
        )
        ax_mid.plot(
            [pi_lo, pi_lo],
            [y_pi - 0.14, y_pi + 0.14],
            color=figstyle.PALETTE[1],
            linewidth=1.6,
            zorder=3,
        )
        ax_mid.plot(
            [pi_hi, pi_hi],
            [y_pi - 0.14, y_pi + 0.14],
            color=figstyle.PALETTE[1],
            linewidth=1.6,
            zorder=3,
        )
        pi_label = f"%{conf_pct} Öngörü Aralığı" if is_tr else f"{conf_pct}% Prediction Interval"
        ax_left.text(0.02, y_pi, pi_label, ha="left", va="center", style="italic", fontsize=8.6)
        ax_right.text(
            0.04,
            y_pi,
            f"[{_fmt_num(pi_lo, locale=loc_key)}, {_fmt_num(pi_hi, locale=loc_key)}]",
            ha="left",
            va="center",
            style="italic",
            fontsize=8.5,
            family="monospace",
        )
        csv_rows.append(
            [
                "prediction_interval",
                "PI_INTHOUT_2016",
                re_est,
                float(pi["se_pi"]),
                pi_lo,
                pi_hi,
                "",
                "",
            ]
        )

    # Title & Heterogeneity footer
    default_title = (
        f"Orman Grafiği (k = {k}, {estimator} + {ci_method})"
        if is_tr
        else f"Forest Plot (k = {k}, {estimator} + {ci_method})"
    )
    fig.suptitle(title or default_title, fontsize=11.5, fontweight="bold", y=0.98)

    i2_pct = float(het["i2_percent"])
    i2_ci_lo, i2_ci_hi = float(het["i2_percent_ci"][0]), float(het["i2_percent_ci"][1])
    tau2_val = float(het["tau2"])
    q_val = float(het["q"])
    df_q = int(het["df"])
    pq_val = float(het["p_q"])

    if is_tr:
        footer = (
            f"Heterojenlik: Q({df_q}) = {_fmt_num(q_val, locale='tr')}, "
            f"p = {_fmt_p(pq_val, locale='tr')}, "
            f"τ² = {_fmt_num(tau2_val, decimals=3, locale='tr')}, "
            f"I² = %{_fmt_num(i2_pct, decimals=1, locale='tr')} "
            f"[%{conf_pct} GA: {_fmt_num(i2_ci_lo, decimals=1, locale='tr')}–"
            f"{_fmt_num(i2_ci_hi, decimals=1, locale='tr')}]"
        )
    else:
        footer = (
            f"Heterogeneity: Q({df_q}) = {_fmt_num(q_val)}, "
            f"p = {_fmt_p(pq_val)}, "
            f"τ² = {_fmt_num(tau2_val, decimals=3)}, "
            f"I² = {_fmt_num(i2_pct, decimals=1)}% "
            f"[{conf_pct}% CI: {_fmt_num(i2_ci_lo, decimals=1)}%–"
            f"{_fmt_num(i2_ci_hi, decimals=1)}%]"
        )
    fig.text(0.5, 0.015, footer, ha="center", va="bottom", fontsize=8.5, color="#333333")
    fig.subplots_adjust(left=0.02, right=0.98, top=0.90, bottom=0.14)

    headers = [
        "row_type",
        "study_id",
        "yi",
        "sei",
        "ci_low",
        "ci_high",
        "weight_fe_pct",
        "weight_re_pct",
    ]
    caption = (
        f"Meta-analiz orman grafiği (k={k}, {estimator}/{ci_method})."
        if is_tr
        else f"Meta-analysis forest plot (k={k}, {estimator}/{ci_method})."
    )
    meta = figstyle.save(
        fig,
        stem,
        (headers, csv_rows),
        caption=caption,
        script=script,
        synthetic=synthetic,
        output_dir=out_dir,
    )
    resolved_dir = out_dir.resolve()
    return {
        **meta,
        "output_dir": str(resolved_dir),
        "paths": {
            "png": str(resolved_dir / f"{stem}.png"),
            "svg": str(resolved_dir / f"{stem}.svg"),
            "csv": str(resolved_dir / f"{stem}.csv"),
            "json": str(resolved_dir / f"{stem}.json"),
        },
    }


def render_funnel_plot(
    meta_result: Mapping[str, Any],
    output_path: Path | str,
    *,
    title: str | None = None,
    locale: str = "en",
    synthetic: bool = False,
    script: str = "ri stats meta",
) -> dict[str, Any]:
    """Render a Peters et al. (2008) Contour-Enhanced Funnel Plot (PNG + SVG + CSV + JSON).

    Plots standard error on an inverted y-axis, neutral p < 0.01 / 0.05 / 0.10 significance
    contours centered at the null (y = 0), pooled RE vertical line and pseudo-95% funnel,
    observed studies (Okabe-Ito Blue), hollow imputed Trim-and-Fill studies (Okabe-Ito
    Vermilion) when ``k0 > 0``, and Egger / Begg / Trim-and-Fill annotations.
    """
    _validate_meta_result(meta_result)
    out_dir, stem = _split_output_target(output_path, default_stem="funnel_plot")
    _apply_plot_style()

    is_tr = str(locale).lower().startswith("tr")
    loc_key = "tr" if is_tr else "en"

    studies = list(meta_result["studies"])
    re = meta_result["random_effects"]
    measure = str(meta_result.get("measure", "generic"))
    bias = meta_result.get("publication_bias") or {}
    egger = bias.get("egger") or {}
    begg = bias.get("begg_mazumdar") or {}
    tf = bias.get("trim_and_fill") or {}

    obs_y = [float(st["yi"]) for st in studies]
    obs_se = [float(st["sei"]) for st in studies]
    imputed = list(tf.get("imputed_studies") or []) if tf.get("available") else []
    imp_y = [float(st["yi"]) for st in imputed]
    imp_se = [float(st["sei"]) for st in imputed]

    mu_re = float(re["estimate"])
    se_max = max(obs_se + imp_se) if (obs_se or imp_se) else 1.0
    y_max = max(se_max * 1.15, 1e-6)
    y_grid = np.linspace(0.0, y_max, 200)

    z90 = float(stats.norm.ppf(0.95))    # two-sided p = 0.10
    z95 = float(stats.norm.ppf(0.975))   # two-sided p = 0.05
    z99 = float(stats.norm.ppf(0.995))   # two-sided p = 0.01

    all_x = (
        obs_y
        + imp_y
        + [
            0.0,
            mu_re,
            mu_re - z95 * y_max,
            mu_re + z95 * y_max,
            -z99 * y_max,
            z99 * y_max,
        ]
    )
    x_min, x_max = min(all_x), max(all_x)
    x_span = x_max - x_min
    x_pad = max(0.08 * x_span, 0.1) if math.isfinite(x_span) and x_span > 1e-12 else 0.5
    x_lo = x_min - x_pad
    x_hi = x_max + x_pad

    fig, ax = plt.subplots(figsize=(max(figstyle.TEXT_WIDTH_IN * 1.15, 7.2), 5.2))

    # Peters et al. (2008) significance contours centered at null (0.0)
    # Layer from outermost (p <= 0.01) inward to innermost (p > 0.10 white)
    ax.fill_betweenx(y_grid, x_lo, x_hi, color="#D4D4D4", alpha=0.65, zorder=0)
    ax.fill_betweenx(y_grid, -z99 * y_grid, z99 * y_grid, color="#E4E4E4", alpha=0.85, zorder=1)
    ax.fill_betweenx(y_grid, -z95 * y_grid, z95 * y_grid, color="#F2F2F2", alpha=0.95, zorder=2)
    ax.fill_betweenx(y_grid, -z90 * y_grid, z90 * y_grid, color="#FFFFFF", alpha=1.0, zorder=3)

    for z_val in (z90, z95, z99):
        ax.plot(-z_val * y_grid, y_grid, color="#8C8C8C", linestyle=":", linewidth=0.7, zorder=4)
        ax.plot(z_val * y_grid, y_grid, color="#8C8C8C", linestyle=":", linewidth=0.7, zorder=4)

    # Pooled RE vertical reference & pseudo-95% confidence funnel
    ax.axvline(mu_re, color=figstyle.PALETTE[0], linestyle="-", linewidth=1.3, zorder=5)
    ax.plot(
        mu_re - z95 * y_grid,
        y_grid,
        color=figstyle.PALETTE[0],
        linestyle="--",
        linewidth=1.1,
        zorder=5,
    )
    ax.plot(
        mu_re + z95 * y_grid,
        y_grid,
        color=figstyle.PALETTE[0],
        linestyle="--",
        linewidth=1.1,
        zorder=5,
    )

    if imputed and tf.get("adjusted_estimate") is not None:
        ax.axvline(
            float(tf["adjusted_estimate"]),
            color=figstyle.PALETTE[3],
            linestyle=":",
            linewidth=1.3,
            zorder=5,
        )

    # Observed & Trim-and-Fill imputed points
    ax.scatter(
        obs_y,
        obs_se,
        s=44,
        facecolor=figstyle.PALETTE[0],
        edgecolor="#000000",
        linewidth=0.7,
        zorder=6,
        label=("Gözlenen çalışmalar" if is_tr else "Observed studies"),
    )
    if imputed:
        ax.scatter(
            imp_y,
            imp_se,
            s=48,
            facecolor="#FFFFFF",
            edgecolor=figstyle.PALETTE[3],
            linewidth=1.5,
            zorder=7,
            label=(
                f"Atanan çalışmalar (Trim-and-Fill, k0={len(imputed)})"
                if is_tr
                else f"Imputed studies (Trim-and-Fill, k0={len(imputed)})"
            ),
        )

    ax.set_xlim(x_lo, x_hi)
    ax.set_ylim(y_max, 0.0)  # Inverted standard error axis (0 at top)
    ax.grid(False)

    xlabel = (_MEASURE_LABELS_TR if is_tr else _MEASURE_LABELS_EN).get(measure, "Effect Size")
    ylabel = "Standart Hata (SE)" if is_tr else "Standard Error (SE)"
    ax.set_xlabel(xlabel)
    ax.set_ylabel(ylabel)
    if is_tr:
        figstyle.turkish_decimal(ax, axis="x", decimals=2)
        figstyle.turkish_decimal(ax, axis="y", decimals=2)

    default_title = (
        f"Kontur-Zenginleştirilmiş Huni Grafiği (k = {len(studies)})"
        if is_tr
        else f"Contour-Enhanced Funnel Plot (k = {len(studies)})"
    )
    ax.set_title(title or default_title, fontweight="bold")

    # Legend with contour bands + study points
    handles, labels = ax.get_legend_handles_labels()
    contour_handles = [
        Patch(facecolor="#FFFFFF", edgecolor="#8C8C8C", label="p > 0,10" if is_tr else "p > 0.10"),
        Patch(
            facecolor="#F2F2F2",
            edgecolor="#8C8C8C",
            label="0,05 < p ≤ 0,10" if is_tr else "0.05 < p ≤ 0.10",
        ),
        Patch(
            facecolor="#E4E4E4",
            edgecolor="#8C8C8C",
            label="0,01 < p ≤ 0,05" if is_tr else "0.01 < p ≤ 0.05",
        ),
        Patch(facecolor="#D4D4D4", edgecolor="#8C8C8C", label="p ≤ 0,01" if is_tr else "p ≤ 0.01"),
    ]
    ax.legend(
        handles=handles + contour_handles,
        loc="upper right",
        frameon=True,
        framealpha=0.92,
        fontsize=8.0,
    )

    # Bias test annotation box (Egger / Begg / Trim-and-Fill)
    notes: list[str] = []
    if egger.get("available"):
        notes.append(
            f"Egger: b0 = {_fmt_num(float(egger['intercept']), locale=loc_key)}, "
            f"p = {_fmt_p(float(egger['p']), locale=loc_key)}"
        )
    else:
        notes.append("Egger: N/A")
    if begg.get("available"):
        notes.append(
            f"Begg: τ = {_fmt_num(float(begg['tau']), locale=loc_key)}, "
            f"p = {_fmt_p(float(begg['p']), locale=loc_key)}"
        )
    if tf.get("available"):
        notes.append(
            f"Trim-and-Fill (L0): k0 = {int(tf['k0_imputed'])} ({tf['side']})"
        )
    ax.text(
        0.02,
        0.03,
        "\n".join(notes),
        transform=ax.transAxes,
        ha="left",
        va="bottom",
        fontsize=8.2,
        bbox={
            "boxstyle": "round,pad=0.35",
            "facecolor": "#FFFFFF",
            "edgecolor": "#999999",
            "alpha": 0.92,
        },
        zorder=8,
    )

    csv_headers = ["kind", "study_id", "yi", "sei", "ci_low", "ci_high"]
    csv_rows: list[list[Any]] = [
        [
            "observed",
            st["study_id"],
            float(st["yi"]),
            float(st["sei"]),
            float(st["ci_low"]),
            float(st["ci_high"]),
        ]
        for st in studies
    ] + [
        [
            "imputed",
            st["study_id"],
            float(st["yi"]),
            float(st["sei"]),
            float(st["ci_low"]),
            float(st["ci_high"]),
        ]
        for st in imputed
    ]

    caption = (
        f"Kontur-zenginleştirilmiş huni grafiği (k={len(studies)}, atanan k0={len(imputed)})."
        if is_tr
        else f"Contour-enhanced funnel plot (k={len(studies)}, imputed k0={len(imputed)})."
    )
    meta = figstyle.save(
        fig,
        stem,
        (csv_headers, csv_rows),
        caption=caption,
        script=script,
        synthetic=synthetic,
        output_dir=out_dir,
    )
    resolved_dir = out_dir.resolve()
    return {
        **meta,
        "output_dir": str(resolved_dir),
        "paths": {
            "png": str(resolved_dir / f"{stem}.png"),
            "svg": str(resolved_dir / f"{stem}.svg"),
            "csv": str(resolved_dir / f"{stem}.csv"),
            "json": str(resolved_dir / f"{stem}.json"),
        },
    }


__all__ = [
    "render_forest_plot",
    "render_funnel_plot",
]
