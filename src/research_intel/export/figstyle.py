"""Okabe-Ito plotting with 4-file bundle (PNG+SVG+CSV+JSON) and synthetic watermarking."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any, cast

import matplotlib
from cycler import cycler

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter

from research_intel.core.io_utils import write_json, write_text_utf8
from research_intel.core.security import PathEscapeError, resolve_safe_path
from research_intel.export.docx_writer import coerce_tabular
from research_intel.schemas.common import utc_now_iso

# Colorblind-safe Okabe-Ito palette
PALETTE: list[str] = [
    "#0072B2",
    "#E69F00",
    "#009E73",
    "#D55E00",
    "#CC79A7",
    "#56B4E9",
    "#F0E442",
    "#000000",
]

STYLE: dict[str, Any] = {
    "font.family": "Arial",
    "font.size": 10,
    "axes.titlesize": 11,
    "axes.labelsize": 10,
    "xtick.labelsize": 9,
    "ytick.labelsize": 9,
    "legend.fontsize": 9,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "axes.grid": True,
    "grid.alpha": 0.3,
    "axes.prop_cycle": cycler(color=PALETTE),
    "figure.dpi": 100,
    "savefig.dpi": 300,
    "savefig.bbox": "tight",
    "axes.formatter.use_locale": False,
}

# A4 with 2.5 cm margins -> 16 cm text width
TEXT_WIDTH_IN: float = 16.0 / 2.54

DEFAULT_SYNTHETIC_WATERMARK = "SENTETİK VERİ / SYNTHETIC DATA"
_CSV_FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r", "\x0b", "\x0c")
_CSV_FORMULA_TRIGGERS: tuple[str, ...] = ("=", "+", "-", "@")


def apply() -> None:
    """Apply Okabe-Ito publication styling to matplotlib rcParams."""
    cast(Any, plt.rcParams).update(STYLE)


def turkish_decimal(ax: Any, *, axis: str = "y", decimals: int = 2) -> None:
    """Format tick labels on ``x`` or ``y`` axis with Turkish comma decimal separator."""
    fmt = FuncFormatter(lambda v, _: f"{v:.{decimals}f}".replace(".", ","))
    (ax.yaxis if axis == "y" else ax.xaxis).set_major_formatter(fmt)


def add_synthetic_watermark(fig: Any, *, text: str = DEFAULT_SYNTHETIC_WATERMARK) -> None:
    """Stamp an unmistakable diagonal watermark & corner badge onto a synthetic figure."""
    fig.text(
        0.5,
        0.5,
        text,
        fontsize=20,
        fontweight="bold",
        color="#D55E00",
        alpha=0.28,
        ha="center",
        va="center",
        rotation=28,
        transform=fig.transFigure,
        zorder=100,
    )
    fig.text(
        0.99,
        0.99,
        "SENTETİK / SYNTHETIC",
        fontsize=8,
        fontweight="bold",
        color="#FFFFFF",
        ha="right",
        va="top",
        transform=fig.transFigure,
        bbox={
            "boxstyle": "round,pad=0.25",
            "facecolor": "#D55E00",
            "edgecolor": "none",
            "alpha": 0.9,
        },
        zorder=101,
    )


def _safe_csv_cell(value: Any) -> Any:
    """Neutralize CSV/spreadsheet formula injection (CWE-1236) on untrusted string cells."""
    if not isinstance(value, str) or not value:
        return value
    if value[0] in _CSV_FORMULA_PREFIXES or value.lstrip().startswith(_CSV_FORMULA_TRIGGERS):
        return "'" + value
    return value


def _write_csv_data(csv_path: Path, data: Any) -> None:
    if hasattr(data, "to_csv") and callable(data.to_csv):
        raw_buf = io.StringIO()
        data.to_csv(raw_buf, index=False)
        raw_buf.seek(0)
        out_buf = io.StringIO()
        writer = csv.writer(out_buf, lineterminator="\n")
        for row in csv.reader(raw_buf):
            writer.writerow([_safe_csv_cell(cell) for cell in row])
        write_text_utf8(csv_path, out_buf.getvalue())
        return

    headers, rows = coerce_tabular(data)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    if headers:
        writer.writerow([_safe_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow([_safe_csv_cell(cell) for cell in row])
    write_text_utf8(csv_path, buf.getvalue())


def save(
    fig: Any,
    name: str,
    data: Any,
    *,
    caption: str,
    script: str,
    synthetic: bool,
    output_dir: Path | str,
    watermark_text: str = DEFAULT_SYNTHETIC_WATERMARK,
    close: bool = True,
) -> dict[str, Any]:
    """Save 4-file bundle (PNG + SVG + CSV + JSON); watermark when ``synthetic=True``."""
    cleaned_name = str(name).strip()
    if not cleaned_name:
        raise PathEscapeError("Figure name must not be empty.")
    if "/" in cleaned_name or "\\" in cleaned_name:
        raise PathEscapeError(
            f"Figure name must be a single filename stem without path separators: {name!r}"
        )

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    png_path = resolve_safe_path(out_dir, f"{cleaned_name}.png")
    svg_path = resolve_safe_path(out_dir, f"{cleaned_name}.svg")
    csv_path = resolve_safe_path(out_dir, f"{cleaned_name}.csv")
    json_path = resolve_safe_path(out_dir, f"{cleaned_name}.json")

    watermark_applied = False
    if synthetic:
        add_synthetic_watermark(fig, text=watermark_text)
        watermark_applied = True

    fig.savefig(png_path)
    fig.savefig(svg_path)
    _write_csv_data(csv_path, data)

    meta: dict[str, Any] = {
        "name": cleaned_name,
        "caption": caption,
        "script": script,
        "synthetic_data": bool(synthetic),
        "watermark_applied": watermark_applied,
        "watermark_text": watermark_text if watermark_applied else None,
        "data_origin": "synthetic_demo" if synthetic else "real_measured",
        "created_utc": utc_now_iso(),
        "files": [png_path.name, svg_path.name, csv_path.name, json_path.name],
    }
    write_json(json_path, meta)

    if close:
        plt.close(fig)
    return meta
