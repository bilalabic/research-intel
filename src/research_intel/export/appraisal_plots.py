"""Okabe-Ito colorblind-safe Risk-of-Bias Traffic-Light & Summary Bar plots.

Supports Cochrane RoB 2 (5 domains), ROBINS-I v2 (7 domains), and QUADAS-2 (4 RoB +
optional 3 applicability domains). Every figure is saved via
:func:`research_intel.export.figstyle.save` as a path-safe 4-file bundle
(``PNG + SVG + CSV + JSON``) with automatic CWE-1236 CSV formula neutralization,
POSIX/Windows path traversal protection, and Turkish localization when ``locale="tr"``.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.font_manager as fm
import matplotlib.pyplot as plt
from matplotlib.patches import Circle, Patch

from research_intel.core.security import PathEscapeError, is_windows_reserved_name
from research_intel.export import figstyle
from research_intel.schemas.appraisal import (
    QUADAS2_APPLICABILITY_DOMAINS,
    TOOL_ALLOWED_JUDGMENTS,
    TOOL_DOMAINS,
    AppraisalTool,
    StudyAppraisalRecord,
)

_BUNDLE_SUFFIXES: frozenset[str] = frozenset({".png", ".svg", ".csv", ".json"})
_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![/\\])")
_HAS_ARIAL: bool | None = None

# Pure Okabe-Ito palette mapping (color + high-contrast symbol + ink color)
_JUDGMENT_STYLE: dict[str, tuple[str, str, str]] = {
    "low": (figstyle.PALETTE[2], "+", "#FFFFFF"),            # Bluish Green #009E73
    "some_concerns": (figstyle.PALETTE[1], "?", "#000000"),  # Orange #E69F00
    "moderate": (figstyle.PALETTE[1], "?", "#000000"),       # Orange #E69F00
    "unclear": (figstyle.PALETTE[1], "?", "#000000"),        # Orange #E69F00
    "high": (figstyle.PALETTE[3], "-", "#FFFFFF"),           # Vermilion #D55E00
    "serious": (figstyle.PALETTE[3], "-", "#FFFFFF"),        # Vermilion #D55E00
    "critical": (figstyle.PALETTE[4], "×", "#FFFFFF"),       # Reddish Purple #CC79A7
    "no_information": (figstyle.PALETTE[5], "i", "#000000"),  # Sky Blue #56B4E9
}

_JUDGMENT_LABELS_EN: dict[str, str] = {
    "low": "Low risk",
    "some_concerns": "Some concerns",
    "moderate": "Moderate risk",
    "unclear": "Unclear risk",
    "high": "High risk",
    "serious": "Serious risk",
    "critical": "Critical risk",
    "no_information": "No information",
}

_JUDGMENT_LABELS_TR: dict[str, str] = {
    "low": "Düşük risk",
    "some_concerns": "Bazı endişeler",
    "moderate": "Orta risk",
    "unclear": "Belirsiz risk",
    "high": "Yüksek risk",
    "serious": "Ciddi risk",
    "critical": "Kritik risk",
    "no_information": "Bilgi yok",
}

_TOOL_TITLES_EN: dict[AppraisalTool, str] = {
    "rob2": "Cochrane RoB 2",
    "robins_i_v2": "ROBINS-I v2",
    "quadas2": "QUADAS-2",
}

_TOOL_TITLES_TR: dict[AppraisalTool, str] = {
    "rob2": "Cochrane RoB 2",
    "robins_i_v2": "ROBINS-I v2",
    "quadas2": "QUADAS-2",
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
    """Resolve ``output_path`` into ``(output_dir, safe_stem)`` blocking traversal & bad names."""
    raw_unstripped = str(output_path)
    raw = raw_unstripped.strip()
    if not raw:
        raise PathEscapeError("Plot output path must not be empty.")
    if "\x00" in raw_unstripped:
        raise PathEscapeError("Plot output path must not contain null bytes.")
    if raw.startswith(("\\\\", "//")):
        raise PathEscapeError(
            f"UNC or network path is forbidden in plot output path: {output_path!r}"
        )
    if _DRIVE_RELATIVE_RE.match(raw):
        raise PathEscapeError(
            f"Drive-relative path is forbidden in plot output path: {output_path!r}"
        )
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
    raw_target = Path(raw_unstripped)
    if target.exists() and target.is_dir():
        out_dir = target
        raw_stem = default_stem
    elif raw_target.suffix.lower() in _BUNDLE_SUFFIXES:
        out_dir = raw_target.parent
        raw_stem = raw_target.stem
    else:
        out_dir = raw_target.parent
        raw_stem = raw_target.name

    stem = raw_stem.strip()
    if (
        not stem
        or stem in {".", ".."}
        or "/" in raw_stem
        or "\\" in raw_stem
        or ":" in raw_stem
        or raw_stem != raw_stem.rstrip(". \t\r\n")
        or is_windows_reserved_name(stem)
    ):
        raise PathEscapeError(
            f"Invalid figure filename stem derived from {output_path!r}: {raw_stem!r}"
        )
    return out_dir, stem


def _coerce_and_filter_records(
    records: Sequence[StudyAppraisalRecord | Mapping[str, Any]],
    *,
    tool: AppraisalTool | None = None,
) -> tuple[list[StudyAppraisalRecord], AppraisalTool]:
    if not records:
        raise ValueError("At least one StudyAppraisalRecord is required to render appraisal plots.")
    parsed: list[StudyAppraisalRecord] = [
        r if isinstance(r, StudyAppraisalRecord) else StudyAppraisalRecord.model_validate(r)
        for r in records
    ]
    if tool is not None:
        parsed = [r for r in parsed if r.tool == tool]
        if not parsed:
            raise ValueError(f"No appraisal records found matching tool='{tool}'.")
        return parsed, tool

    tools_present = sorted({r.tool for r in parsed})
    if len(tools_present) > 1:
        raise ValueError(
            f"Appraisal records contain mixed tools ({tools_present}); specify 'tool=' "
            "explicitly to plot one instrument at a time."
        )
    return parsed, parsed[0].tool


def _ordered_columns(
    records: list[StudyAppraisalRecord],
    tool: AppraisalTool,
    *,
    is_tr: bool,
) -> tuple[list[tuple[str, str]], bool]:
    """Return ``([(col_id, full_label), ...], has_applicability)`` including Overall."""
    cols: list[tuple[str, str]] = [
        (did, label_tr if is_tr else label_en)
        for did, _, label_en, label_tr in TOOL_DOMAINS[tool]
    ]
    cols.append(("Overall", "Genel Yargı" if is_tr else "Overall"))

    has_app = tool == "quadas2" and any(bool(r.applicability_domains) for r in records)
    if has_app:
        for aid, _, label_en, label_tr in QUADAS2_APPLICABILITY_DOMAINS:
            cols.append((aid, label_tr if is_tr else label_en))
        cols.append(("OverallApp", "Genel Uyg." if is_tr else "Overall App."))
    return cols, has_app


def _judgment_for_col(rec: StudyAppraisalRecord, col_id: str) -> str | None:
    if col_id == "Overall":
        return rec.overall_judgment
    if col_id == "OverallApp":
        return rec.overall_applicability
    for d in rec.domains:
        if d.domain_id == col_id:
            return d.judgment
    for a in rec.applicability_domains:
        if a.domain_id == col_id:
            return a.judgment
    return None


def _fmt_pct(val: float, *, is_tr: bool) -> str:
    txt = f"{val:.1f}%"
    return txt.replace(".", ",") if is_tr else txt


def render_rob_traffic_light(
    records: Sequence[StudyAppraisalRecord | Mapping[str, Any]],
    out_path: Path | str,
    *,
    tool: AppraisalTool | None = None,
    title: str | None = None,
    locale: str = "en",
    synthetic: bool = False,
    script: str = "ri appraisal plot",
) -> dict[str, Any]:
    """Render an Okabe-Ito Risk-of-Bias Traffic-Light plot (PNG + SVG + CSV + JSON bundle)."""
    parsed, resolved_tool = _coerce_and_filter_records(records, tool=tool)
    out_dir, stem = _split_output_target(out_path, default_stem=f"{resolved_tool}_traffic_light")
    _apply_plot_style()

    is_tr = str(locale).lower().startswith("tr")
    cols, has_app = _ordered_columns(parsed, resolved_tool, is_tr=is_tr)
    n_rows = len(parsed)
    n_cols = len(cols)
    n_rob_domains = len(TOOL_DOMAINS[resolved_tool])

    fig_w = max(figstyle.TEXT_WIDTH_IN * 1.2, 2.8 + 0.85 * n_cols)
    fig_h = max(3.6, 2.2 + 0.48 * n_rows)
    fig, ax = plt.subplots(figsize=(fig_w, fig_h))

    ax.set_xlim(-0.55, n_cols - 0.45)
    ax.set_ylim(-0.6, n_rows - 0.4)
    ax.set_aspect("equal", adjustable="box")

    # Crisp subtle cell grid
    for x in range(n_cols + 1):
        ax.axvline(x - 0.5, color="#E0E0E0", linewidth=0.7, zorder=1)
    for y in range(n_rows + 1):
        ax.axhline(y - 0.5, color="#E0E0E0", linewidth=0.7, zorder=1)

    # Highlight divider before Overall (and before Applicability block for QUADAS-2)
    ax.axvline(n_rob_domains - 0.5, color="#4D4D4D", linewidth=1.4, zorder=2)
    if has_app:
        ax.axvline(n_rob_domains + 0.5, color="#4D4D4D", linewidth=1.4, linestyle="--", zorder=2)
        ax.axvline(n_cols - 1.5, color="#4D4D4D", linewidth=1.4, zorder=2)

    study_labels: list[str] = []
    csv_rows: list[list[Any]] = []
    used_judgments: list[str] = []

    for r_idx, rec in enumerate(parsed):
        y_pos = float(n_rows - 1 - r_idx)
        raw_lbl = (rec.study_label or rec.source_id).strip()
        disp_lbl = raw_lbl if len(raw_lbl) <= 30 else raw_lbl[:27] + "..."
        study_labels.append(disp_lbl)

        csv_row: list[Any] = [rec.source_id, raw_lbl, rec.tool]
        for c_idx, (col_id, _) in enumerate(cols):
            judg = _judgment_for_col(rec, col_id)
            csv_row.append(judg or "")
            if judg is None:
                continue
            if judg not in used_judgments:
                used_judgments.append(judg)
            facecolor, symbol, ink = _JUDGMENT_STYLE[judg]
            circ = Circle(
                (float(c_idx), y_pos),
                radius=0.33,
                facecolor=facecolor,
                edgecolor="#222222",
                linewidth=0.9,
                zorder=3,
            )
            ax.add_patch(circ)
            ax.text(
                float(c_idx),
                y_pos,
                symbol,
                ha="center",
                va="center",
                color=ink,
                fontsize=11,
                fontweight="bold",
                zorder=4,
            )
        csv_rows.append(csv_row)

    # Axes ticks & headers
    col_headers = [
        ("Genel" if is_tr else "Overall")
        if cid == "Overall"
        else (("Genel Uyg." if is_tr else "App. All") if cid == "OverallApp" else cid)
        for cid, _ in cols
    ]
    ax.set_xticks(range(n_cols))
    ax.set_xticklabels(col_headers, fontweight="bold", fontsize=9.2)
    ax.xaxis.tick_top()
    ax.set_yticks([float(n_rows - 1 - i) for i in range(n_rows)])
    ax.set_yticklabels(study_labels, fontsize=9.0)
    ax.tick_params(length=0)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.grid(False)

    tool_title = (_TOOL_TITLES_TR if is_tr else _TOOL_TITLES_EN)[resolved_tool]
    default_title = (
        f"{tool_title} Yanlılık Riski Trafik Işığı Grafiği (n = {n_rows})"
        if is_tr
        else f"{tool_title} Risk-of-Bias Traffic-Light Plot (n = {n_rows})"
    )
    ax.set_title(title or default_title, fontweight="bold", pad=22, fontsize=11.0)

    # Legend with canonical judgment ordering for this tool
    j_labels = _JUDGMENT_LABELS_TR if is_tr else _JUDGMENT_LABELS_EN
    legend_handles = []
    for judg in TOOL_ALLOWED_JUDGMENTS[resolved_tool]:
        fc, sym, _ = _JUDGMENT_STYLE[judg]
        legend_handles.append(
            Patch(facecolor=fc, edgecolor="#222222", label=f"({sym}) {j_labels[judg]}")
        )
    ax.legend(
        handles=legend_handles,
        loc="upper center",
        bbox_to_anchor=(0.5, -0.06),
        ncol=min(len(legend_handles), 5),
        frameon=False,
        fontsize=8.5,
    )

    # Domain glossary footer
    domain_notes = " · ".join(
        f"{cid}: {clbl}" for cid, clbl in cols if cid not in {"Overall", "OverallApp"}
    )
    fig.text(
        0.5,
        0.01,
        domain_notes,
        ha="center",
        va="bottom",
        fontsize=7.6,
        color="#444444",
        wrap=True,
    )
    fig.subplots_adjust(bottom=0.22, top=0.84)

    csv_headers = ["source_id", "study_label", "tool", *(cid for cid, _ in cols)]
    caption = (
        f"{tool_title} trafik ışığı yanlılık riski grafiği (n={n_rows})."
        if is_tr
        else f"{tool_title} risk-of-bias traffic-light plot (n={n_rows})."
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
        "tool": resolved_tool,
        "n_studies": n_rows,
        "output_dir": str(resolved_dir),
        "paths": {
            "png": str(resolved_dir / f"{stem}.png"),
            "svg": str(resolved_dir / f"{stem}.svg"),
            "csv": str(resolved_dir / f"{stem}.csv"),
            "json": str(resolved_dir / f"{stem}.json"),
        },
    }


def render_rob_summary_bar(
    records: Sequence[StudyAppraisalRecord | Mapping[str, Any]],
    out_path: Path | str,
    *,
    tool: AppraisalTool | None = None,
    title: str | None = None,
    locale: str = "en",
    synthetic: bool = False,
    script: str = "ri appraisal plot",
) -> dict[str, Any]:
    """Render an Okabe-Ito 100% stacked horizontal Risk-of-Bias Summary Bar plot."""
    parsed, resolved_tool = _coerce_and_filter_records(records, tool=tool)
    out_dir, stem = _split_output_target(out_path, default_stem=f"{resolved_tool}_summary")
    _apply_plot_style()

    is_tr = str(locale).lower().startswith("tr")
    cols, _ = _ordered_columns(parsed, resolved_tool, is_tr=is_tr)
    ordered_judgments = list(TOOL_ALLOWED_JUDGMENTS[resolved_tool])
    j_labels = _JUDGMENT_LABELS_TR if is_tr else _JUDGMENT_LABELS_EN

    n_bars = len(cols)
    fig_w = max(figstyle.TEXT_WIDTH_IN * 1.25, 7.8)
    fig_h = max(3.6, 1.8 + 0.50 * n_bars)
    fig, ax = plt.subplots(figsize=(fig_w, fig_h))

    y_positions = [float(n_bars - 1 - i) for i in range(n_bars)]
    bar_labels: list[str] = []
    csv_rows: list[list[Any]] = []

    for idx, (col_id, col_label) in enumerate(cols):
        y_pos = y_positions[idx]
        disp_lbl = col_label if col_id in {"Overall", "OverallApp"} else f"{col_id}: {col_label}"
        bar_labels.append(disp_lbl)

        values = [j for r in parsed if (j := _judgment_for_col(r, col_id)) is not None]
        denom = len(values)
        counts = {j: sum(1 for v in values if v == j) for j in ordered_judgments}
        pcts = {j: (100.0 * counts[j] / denom if denom > 0 else 0.0) for j in ordered_judgments}

        left = 0.0
        for judg in ordered_judgments:
            width = pcts[judg]
            if width <= 0.0:
                continue
            fc, sym, ink = _JUDGMENT_STYLE[judg]
            ax.barh(
                y_pos,
                width,
                left=left,
                height=0.62,
                color=fc,
                edgecolor="#222222",
                linewidth=0.6,
                zorder=3,
            )
            if width >= 9.0:
                ax.text(
                    left + width / 2.0,
                    y_pos,
                    f"{_fmt_pct(width, is_tr=is_tr)}",
                    ha="center",
                    va="center",
                    color=ink,
                    fontsize=8.2,
                    fontweight="bold",
                    zorder=4,
                )
            left += width

        csv_row: list[Any] = [col_id, col_label, denom]
        for judg in ordered_judgments:
            csv_row.append(counts[judg])
            csv_row.append(round(pcts[judg], 2))
        csv_rows.append(csv_row)

    ax.set_xlim(0.0, 100.0)
    ax.set_ylim(-0.65, n_bars - 0.35)
    ax.set_yticks(y_positions)
    ax.set_yticklabels(bar_labels, fontsize=8.8)
    ax.set_xlabel("Çalışma Oranı (%)" if is_tr else "Percentage of Studies (%)")
    if is_tr:
        figstyle.turkish_decimal(ax, axis="x", decimals=0)
    ax.grid(axis="x", alpha=0.3, zorder=1)
    ax.grid(axis="y", visible=False)

    tool_title = (_TOOL_TITLES_TR if is_tr else _TOOL_TITLES_EN)[resolved_tool]
    default_title = (
        f"{tool_title} Yanlılık Riski Özet Grafiği (n = {len(parsed)})"
        if is_tr
        else f"{tool_title} Risk-of-Bias Summary Plot (n = {len(parsed)})"
    )
    ax.set_title(title or default_title, fontweight="bold", fontsize=11.0)

    legend_handles = [
        Patch(
            facecolor=_JUDGMENT_STYLE[j][0],
            edgecolor="#222222",
            label=f"({_JUDGMENT_STYLE[j][1]}) {j_labels[j]}",
        )
        for j in ordered_judgments
    ]
    ax.legend(
        handles=legend_handles,
        loc="upper center",
        bbox_to_anchor=(0.5, -0.16),
        ncol=min(len(legend_handles), 5),
        frameon=False,
        fontsize=8.5,
    )
    fig.subplots_adjust(bottom=0.22)

    csv_headers = ["domain_id", "domain_label", "n_studies"]
    for j in ordered_judgments:
        csv_headers.extend([f"{j}_count", f"{j}_pct"])

    caption = (
        f"{tool_title} alan bazlı yanlılık riski özet grafiği (n={len(parsed)})."
        if is_tr
        else f"{tool_title} domain-level risk-of-bias summary plot (n={len(parsed)})."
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
        "tool": resolved_tool,
        "n_studies": len(parsed),
        "output_dir": str(resolved_dir),
        "paths": {
            "png": str(resolved_dir / f"{stem}.png"),
            "svg": str(resolved_dir / f"{stem}.svg"),
            "csv": str(resolved_dir / f"{stem}.csv"),
            "json": str(resolved_dir / f"{stem}.json"),
        },
    }


__all__ = [
    "render_rob_summary_bar",
    "render_rob_traffic_light",
]
