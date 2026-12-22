# Statistical Reporting, Integrity Audit, and Publication Figure Reference

## Reproducible Statistical Primitives (`research_intel.export` & `ri stats`)

| Analysis Need | Python Primitive / CLI | Reporting Checklist |
| :--- | :--- | :--- |
| Proportion / accuracy / pass rate | `wilson_ci(successes, n, confidence=0.95)` / `ri stats wilson` | Report `k/n`, percentage, and `[lower, upper]` 95% CI |
| Independent 2x2 or RxC frequencies | `association_test(table)` | Report test statistic, df (if chi2), exact p-value, and cell counts |
| Paired binary comparison (same items) | `mcnemar_test(both_yes, only_a, only_b, both_no)` | Report discordant pairs (`b`, `c`) and exact/continuity-corrected p-value |
| Multiple comparisons | `holm(pvalues, alpha=0.05)` | Report both raw `p` and adjusted `p_holm` |
| Inter-rater agreement (balanced) | `cohen_kappa(labels_a, labels_b, confidence=0.95)` / `ri stats kappa` | Report `kappa`, 95% CI, raw agreement %, and category prevalence |
| Inter-rater agreement (skewed prevalence) | `pabak(table, ratings_a=..., ratings_b=...)` & `gwet_ac1(table, ratings_a=..., ratings_b=..., confidence=0.95)` | Report `PABAK` (with `PI` & `BI`) and `Gwet's AC1` (with 95% CI) alongside `cohen_kappa` whenever `KAPPA_PREVALENCE_PARADOX_WARNING` triggers |
| Classifier evaluation | `prf1(tp, fp, fn)` | Report confusion matrix counts (`TP/FP/FN/TN`) + Wilson CIs |
| Group comparisons & reliability/power | `ri stats ttest`, `ri stats mannwhitney`, `ri stats anova`, `ri stats kruskal`, `ri stats alpha`, `ri stats power` | Report test statistic, effect size, exact p-value, sample `N`, and assumptions |

## Clean-Room MIT Statistical Consistency Audit (`ri check stats-integrity`)

Run `uv run ri check stats-integrity --strict --json` (and `--items <k> --rounding up_or_down|half_up|half_even|half_down` when auditing Likert/integer item scales):

1. **Bilingual `statcheck` P-Value Recalculation (`t`, `F`, `chi2`, `r`, `z`, `Q`):** Parses both English APA (`t(48) = 2.41, p = .020`) and structural Turkish decimal-comma (`F(2; 57) = 4,18, p = 0,020`) syntax without destructive global comma replacement, applying half-ULP `Decimal` rounding intervals to separate genuine `STATCHECK_DECISION_ERROR` / `STATCHECK_INCONSISTENCY` defects from legitimate rounding (`STATCHECK_ROUNDING_TOLERANCE`).
2. **Exact `Decimal` GRIM & 3-Stage A-GRIMMER:** Tests whether reported means (`GRIM_INCONSISTENT`) and standard deviations (`GRIMMER_INCONSISTENT`, plus `ddof=0` `GRIMMER_POPULATION_SD_SUSPECTED` detection) are algebraically possible for sample size `n` and scale item count `--items 1` (or `k`).
3. **Markdown Pipe-Table & Degrees-of-Freedom Checks:** Audits row/column `Total`/`Toplam` sums (`TABLE_TOTAL_MISMATCH`), `n (%)` cell consistency (`TABLE_PCT_COUNT_MISMATCH`), mutually exclusive percentage column closure (`PCT_SUM_OUT_OF_TOLERANCE`, automatically excluding multi-select and ML `Accuracy`/`F1`/`AUC` columns), subgroup `n` sums, and `df <= N - 1` (`DF_EXCEEDS_N_ADVISORY`).
4. **Claim-vs-Evidence Numeric Reconciliation:** Passing `--update-claims` persists `deterministic_numbers_ok=False` on contradicting `ClaimRecord` entries (`CLAIM_NUMBER_CONTRADICTION`), blocking `CG4_CLAIMS_AUDITED` fail-closed (`exit_code=4`).

## Publication Figure Standards (`research_intel.export.figstyle`)

1. **4-File Archive Bundle (Mandatory per Figure under `outputs/figures/`):**
   - `outputs/figures/<slug>.png` — 300 dpi raster for DOCX/TYBS insertion.
   - `outputs/figures/<slug>.svg` — vector master for journals/scaling.
   - `outputs/figures/<slug>.csv` — exact plotted numeric values (reproducibility & consistency checks).
   - `outputs/figures/<slug>.json` — title, caption draft, script path, input `sha256`, `locale`, `data_origin` (`"real_measured"`, `"literature_extracted"`, or `"synthetic_demo"`).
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
