# Statistical Reporting and Publication Figure Reference

## Reproducible Statistical Primitives (`research_intel.export.stats`)

| Analysis Need | Recommended Primitive | Reporting Checklist |
| :--- | :--- | :--- |
| Proportion / accuracy / pass rate | Wilson 95% CI | Report `k/n`, percentage, and `[lower, upper]` 95% CI |
| Independent 2x2 or RxC frequencies | Chi-square / Fisher exact | Report test statistic, df (if chi2), exact p-value, and cell counts |
| Paired binary comparison (same items) | McNemar test | Report discordant pairs (`b`, `c`) and exact/continuity-corrected p-value |
| Multiple comparisons | Holm-Bonferroni (`holm_adjust`) | Report both raw `p` and adjusted `p_holm` |
| Inter-rater agreement | Cohen kappa | Report `kappa`, 95% CI, raw agreement %, and category prevalence |
| Classifier evaluation | Precision / Recall / F1 | Report confusion matrix counts (`TP/FP/FN/TN`) + Wilson CIs |

## Publication Figure Standards (`research_intel.export.figstyle`)

1. **4-File Archive Bundle (Mandatory per Figure):**
   - `figures/<slug>.png` — 300 dpi raster for DOCX/TYBS insertion.
   - `figures/<slug>.svg` — vector master for journals/scaling.
   - `figures/<slug>.csv` — exact plotted numeric values (reproducibility & consistency checks).
   - `figures/<slug>.json` — title, caption draft, script path, input `sha256`, `locale`, `data_origin` (`"measured"` or `"synthetic_demo"`).
2. **Colorblind-Safe Okabe-Ito Palette:**
   - Blue `#0072B2`, Vermilion `#D55E00`, Bluish Green `#009E73`, Orange `#E69F00`, Sky Blue `#56B4E9`, Reddish Purple `#CC79A7`, Yellow `#F0E442`, Black `#000000`.
   - Combine color with distinct marker shapes or line styles so grayscale printing stays legible.
3. **Typography & Layout:**
   - Axis labels always include units (e.g., `Süre (ms)` / `Latency (ms)`, `Doğruluk (%)` / `Accuracy (%)`).
   - Show uncertainty (error bars / shaded 95% Wilson CI) and sample size (`n=...`) directly in caption or legend.
   - Remove top/right spines where appropriate; avoid 3D charts and dual-axis distortion.
4. **Locale Formatting (`workspace.json:locale`):**
   - `tr`: Turkish labels, `%95 GA` (percent sign before number in Turkish prose), comma decimal separator in Turkish tables (`0,87`), explicit Turkish caption (`Şekil 1. ...`).
   - `en`: English labels, `95% CI`, period decimal separator (`0.87`), explicit English caption (`Figure 1. ...`).
5. **Synthetic Data Watermark Rule:**
   - Whenever `data_origin == "synthetic_demo"`, set `synthetic=True` in `figstyle` to draw a clear diagonal `SENTETİK / SYNTHETIC DEMO` watermark and never copy the figure into final `outputs/`.
