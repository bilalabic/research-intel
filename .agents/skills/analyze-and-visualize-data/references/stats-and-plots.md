# Statistical Reporting, Integrity Audit, and Publication Figure Reference

## 1. Reproducible Statistical Primitives & Meta-Analysis (`research_intel.export` & `ri stats`)

| Analysis Need | Python Primitive / CLI | Reporting Checklist |
| :--- | :--- | :--- |
| Proportion / accuracy / pass rate | `wilson_ci(successes, n, confidence=0.95)` / `ri stats wilson` | Report `k/n`, percentage, and `[lower, upper]` 95% CI |
| Independent 2x2 or RxC frequencies | `association_test(table)` | Report test statistic, df (if chi2), exact p-value, and cell counts |
| Paired binary comparison (same items) | `mcnemar_test(both_yes, only_a, only_b, both_no)` / `ri stats mcnemar` | Report discordant pairs (`b`, `c`) and exact/continuity-corrected p-value |
| Multiple comparisons | `holm(pvalues, alpha=0.05)` / `ri stats holm` | Report both raw `p` and adjusted `p_holm` |
| Inter-rater agreement (balanced) | `cohen_kappa(labels_a, labels_b, confidence=0.95)` / `ri stats kappa` | Report `kappa`, 95% CI, raw agreement %, and category prevalence |
| Inter-rater agreement (skewed prevalence) | `pabak(table, ratings_a=..., ratings_b=...)` & `gwet_ac1(table, ratings_a=..., ratings_b=..., confidence=0.95)` | Report `PABAK` (with `PI` & `BI`) and `Gwet's AC1` (with 95% CI) alongside `cohen_kappa` whenever `KAPPA_PREVALENCE_PARADOX_WARNING` triggers |
| Classifier evaluation | `prf1(tp, fp, fn)` | Report confusion matrix counts (`TP/FP/FN/TN`) + Wilson CIs |
| Group comparisons & reliability/power | `ri stats ttest`, `ri stats mannwhitney`, `ri stats anova`, `ri stats kruskal`, `ri stats alpha`, `ri stats power` | Report test statistic, effect size, exact p-value, sample `N`, and assumptions |
| Quantitative Meta-Analysis | `ri stats meta --input <studies.json> --measure auto --estimator reml --ci mkh --forest-out <stem> --funnel-out <stem> --json` | Report pooled effect, mKH 95% CI, `Q`, `I^2`, `H^2`, `tau^2` (Q-profile CI), IntHout prediction interval, Egger/Begg/trim-and-fill, Baujat/LOO |

### 1.1 Clean-Room MIT Meta-Analysis Engine (`ri stats meta`)

- **Effect-Size Measures (`--measure`):** `auto` (infers from payload), `generic` (pre-computed `yi`/`vi` or `se`), `smd` (Hedges' `g`), `md` (mean difference), `log_or`, `log_rr`, `rd` (risk difference), `fisher_z` (correlations).
- **Between-Study $\tau^2$ Estimators (`--estimator`):** `reml` (Restricted Maximum Likelihood, default), `dl` (DerSimonian-Laird), `pm` (Paule-Mandel), `sj` (Sidik-Jonkman).
- **Confidence Intervals (`--ci`):** `mkh` (modified Hartung-Knapp-Sidik-Jonkman, default) or `wald`.
- **Subgroup, Meta-Regression, Binary Pooling & Clustered Effects:** `--subgroup-col COL` (Borenstein-Higgins subgroup analysis & stratified Forest Plot), `--moderators MOD ...` (weighted meta-regression), `--binary-method ivw|mh|peto` (with `--exclude-double-zero` for Mantel-Haenszel / Peto pooling), and `--cluster-col COL` (with `--rho 0.6` for Pustejovsky-Tipton CHE-RVE CR2 Satterthwaite).
- **Diagnostics & Publication Plots:** Heterogeneity (`Q`, `I^2`, `H^2`, `tau^2` + Q-profile CI, IntHout 95% prediction interval), small-study bias & sensitivity (**Egger**, **Begg-Mazumdar**, **Duval-Tweedie L0 trim-and-fill**, **Peters**, **Harbord**, **Pustejovsky-Rodgers**, **PET-PEESE**, **Mathur-VanderWeele S-value**, **Atal Meta-Fragility Index `MFI`**), Baujat influence & leave-one-out sensitivity, and automatic 4-file Okabe-Ito Forest (`--forest-out PATH`), Contour-Enhanced Funnel (`--funnel-out PATH`), and Meta-Regression Bubble (`--bubble-out PATH`) bundles.

## 2. Clean-Room MIT Forensic Statistical Integrity Audit — All 19 Checks (`ri check stats-integrity`)

Run `ri check stats-integrity --strict --json` across manuscripts (`--docs`) or structured UTF-8 JSON/YAML forensic payloads (`--input <file.json>` / `--stdin`). Select subsets via `--checks`; configure scale/rounding via `--items <k>`, `--scale-min <L> --scale-max <U>`, `--binary`, `--exact-sprite`, `--rounding up_or_down|half_up|half_even|half_down`, `--lang tr|en|auto`, `--alpha 0.05`.

### Core 6 Checks

1. **`statcheck`:** Bilingual recalculation across 6 test families (`t`, `F`, `chi2`, `r`, `z`, `Q`) parsing English APA (`t(48) = 2.41, p = .020`) and Turkish decimal-comma (`F(2; 57) = 4,18, p = 0,020`) with half-ULP `Decimal` rounding intervals (`STATCHECK_DECISION_ERROR`, `STATCHECK_INCONSISTENCY`, `STATCHECK_ROUNDING_TOLERANCE`).
2. **`grim`:** Exact `Decimal` Granularity-Related Inconsistency of Means (`GRIM_INCONSISTENT`). Passing `--items k` asserts integer-valued item data and elevates failures to `ERROR`.
3. **`grimmer`:** 3-stage exact `Decimal` A-GRIMMER standard-deviation consistency (`GRIMMER_INCONSISTENT`, plus `ddof=0` `GRIMMER_POPULATION_SD_SUSPECTED`).
4. **`sums`:** Markdown pipe-table row/column `Total`/`Toplam` sums (`TABLE_TOTAL_MISMATCH`), `n (%)` consistency (`TABLE_PCT_COUNT_MISMATCH`), and mutually exclusive percentage closure (`PCT_SUM_OUT_OF_TOLERANCE`, automatically excluding multi-select & ML `Accuracy`/`F1`/`AUC` columns).
5. **`df`:** Degrees-of-freedom feasibility `df <= N - 1` (`DF_EXCEEDS_N_ADVISORY`, `IMPOSSIBLE_STAT`).
6. **`claim_numbers`:** Claim-vs-evidence numeric reconciliation (`CLAIM_NUMBER_CONTRADICTION`); `--update-claims` persists `deterministic_numbers_ok=False` in `knowledge/claims.jsonl` to gate `CG4_CLAIMS_AUDITED` fail-closed.

### Forensic 13 Checks

7. **`debit`:** Binary `{0, 1}` `(M, SD)` algebraic consistency (`FORENSICS_DEBIT_INCONSISTENT`; `--binary` elevates to `ERROR`).
8. **`bhatia_davis`:** Finite-$n$ bounded-scale maximum variance inequality (`FORENSICS_BHATIA_DAVIS_EXCEEDED`; pairing `--scale-min` + `--scale-max` elevates violations to `ERROR`).
9. **`group_t`:** Group-summary `(n, M, SD)` Student/Welch $t$-test recomputation and SD-vs-SE confusion detection (`FORENSICS_GROUP_T_MISMATCH`, `FORENSICS_SD_VS_SE_CONFUSION`).
10. **`anchor`:** Subgroup-to-overall one-way ANOVA pooled-mean & variance decomposition consistency (`FORENSICS_ANCHOR_MISMATCH`).
11. **`tortured_phrases`:** Curated CC-BY-4.0 paper-mill synonym-spinner detector (e.g., *"counterfeit consciousness"*, *"bosom peril"*; `FORENSICS_TORTURED_PHRASE`).
12. **`duplicate_stats`:** Verbatim multi-decimal `(M, SD)` repetition across `>=3` groups/rows in tables (`FORENSICS_DUPLICATE_SUMMARY_STATS`).
13. **`sprite`:** Bounded, deterministic seeded pure-NumPy integer-distribution reconstruction (`--scale-min`, `--scale-max`, `--items`, `--input`/`--stdin`): separates mathematical impossibility (`FORENSICS_SPRITE_IMPOSSIBLE`) from advisory bounded search misses (`FORENSICS_SPRITE_NO_SOLUTION`); passing **`--exact-sprite`** enables exhaustive CLOSURE-lite branch-and-bound DFS with Popoviciu **Horns index** bounds (`n <= 60`, effective scale width `<= 11`).
14. **`carlisle_stouffer`:** Advisory RCT baseline Table 1 p-value uniformity audit (`FORENSICS_CARLISLE_TOO_SIMILAR`, `FORENSICS_CARLISLE_TOO_DIFFERENT`) — always interpret transparently with the correlated-covariate caveat.
15. **`port`:** Correlation-matrix positive-semidefiniteness (Weyl perturbation tolerance for printed decimal rounding, Cauchy-Schwarz, diagonal/range bounds) and upper/lower triangle symmetry (`FORENSICS_PORT_NON_PSD`, `FORENSICS_PORT_ASYMMETRIC`).
16. **`group_f`:** Group-summary `(n_i, M_i, SD_i)` one-way ANOVA $F$-statistic recalculation and SD-vs-SE consistency audit.
17. **`regression_table`:** Regression coefficient / SE / `t` / `z` / 95% CI / $p$-value table self-consistency audit.
18. **`contingency_2x2`:** $2 \times 2$ contingency-table cell counts vs. reported odds ratio, risk ratio, $\chi^2$, Fisher exact $p$, and confidence interval audit.
19. **`z_curve`:** Advisory Z-curve 2.0 expected discovery rate (EDR) vs. observed discovery rate (ODR) and expected replication rate (ERR) selection-bias diagnostic.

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
