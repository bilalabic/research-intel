---
name: analyze-and-visualize-data
description: Run reproducible statistical analyses and meta-analyses via `ri stats` (`wilson`, `ttest`, `mannwhitney`, `anova`, `kruskal`, `kappa`, `alpha`, `power`, `holm`, `mcnemar`, `meta`) and `research_intel.export` (`wilson_ci`, `association_test`, `mcnemar_test`, `holm`, `cohen_kappa`, `pabak`, `gwet_ac1`, `prf1`), audit forensic statistical consistency via `ri check stats-integrity` (`statcheck`, GRIM/A-GRIMMER, DEBIT, Bhatia-Davis, group-t/SD-vs-SE, ANCHOR, tortured phrases, duplicate stats, SPRITE, Carlisle-Stouffer, PORT, table sums, `df <= N-1`), and generate colorblind-safe figures (`figstyle`, forest/funnel plots) with strict `SENTETİK` / `synthetic_demo` isolation.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.3.0"
  gates: "CG4_CLAIMS_AUDITED"
---

# Analyze Data, Run Meta-Analyses, Audit Statistical Forensics & Create Figures

Produce fully reproducible, script-driven statistical analyses and quantitative meta-analyses (`ri stats meta`), run clean-room MIT forensic statistical integrity audits (`ri check stats-integrity`), and generate publication-ready visualizations while enforcing strict separation between real measured data and synthetic/demonstration data. Receives the pre-specified analytical design from **`design-research-study`** and hands verified results and figures to **`write-and-publish-manuscript`** and **`audit-and-review-research`**.

## When to Use

- Cleaning datasets, computing summary statistics, confidence intervals, power analyses, hypothesis tests, or random/fixed-effects meta-analyses (`ri stats meta` with REML/DL/PM/SJ, modified Hartung-Knapp CI, Egger/Begg/trim-and-fill, Baujat influence, and Okabe-Ito forest/funnel plots) via `ri stats` or `research_intel.export`.
- Computing prevalence-robust inter-rater reliability (`pabak` and `gwet_ac1` alongside `cohen_kappa`).
- Auditing reported Turkish decimal-comma or English APA statistics, integer-scale means/SDs (GRIM / A-GRIMMER), binary `(M, SD)` consistency (`debit`), finite-n bounded-scale SD limits (`bhatia_davis`), group-summary t-recomputation & SD-vs-SE confusion (`group_t`), subgroup-to-overall ANOVA variance decomposition (`anchor`), paper-mill tortured phrases (`tortured_phrases`), verbatim duplicate table summary stats (`duplicate_stats`), bounded integer-distribution feasibility (`sprite`), advisory RCT Table 1 baseline p-value uniformity (`carlisle_stouffer`), correlation-matrix positive-semidefiniteness & symmetry (`port`), Markdown pipe-table sums/percentages, and `df <= N-1` via `ri check stats-integrity`.
- Generating colorblind-safe Okabe-Ito publication figures with exact 4-file archiving (`PNG` 300 dpi + `SVG` + source `CSV` + metadata `JSON` via `research_intel.export.figstyle` or `ri stats meta --forest-out PATH --funnel-out PATH`).

## Step-by-Step Procedure

1. **Verify Data Origin & Privacy First:**
   - Confirm whether input data is **real measured data** (`"real_measured"`) or **synthetic/demo data** (`"synthetic_demo"`).
   - Keep raw private/personal datasets inside `data/raw/` (create on demand; git-ignored in `.gitignore`) and never commit PII/KVKK-protected rows or log raw samples into `logs/provenance.jsonl`.
   - Record raw input file SHA-256 (`research_intel.core.io_utils.sha256_file`) in the analysis metadata JSON.

2. **Run Deterministic `ri stats` CLI (Including Meta-Analysis) or Reproducible Scripts under `analysis/` (Layer 0):**
   - For standard single-test calculations and quantitative meta-analyses with automatic provenance logging, call `ri stats` via UTF-8 `--input <file.json>` or `--stdin` (PowerShell 5.1 safe):
     ```powershell
     ri stats wilson --input .research/tmp/wilson.json --out analysis/wilson.json --json
     ri stats ttest --input .research/tmp/ttest.json --out analysis/ttest.json --json
     ri stats mannwhitney --input .research/tmp/mw.json --out analysis/mw.json --json
     ri stats anova --input .research/tmp/anova.json --out analysis/anova.json --json
     ri stats kruskal --input .research/tmp/kruskal.json --out analysis/kruskal.json --json
     ri stats kappa --input .research/tmp/kappa.json --out analysis/kappa.json --json
     ri stats alpha --input .research/tmp/alpha.json --out analysis/alpha.json --json
     ri stats power --input .research/tmp/power.json --out analysis/power.json --json
     ri stats holm --input .research/tmp/holm.json --out analysis/holm.json --json
     ri stats mcnemar --input .research/tmp/mcnemar.json --out analysis/mcnemar.json --json
     ri stats meta --input .research/tmp/meta_studies.json --measure auto --estimator reml --ci mkh --forest-out outputs/figures/meta_forest --funnel-out outputs/figures/meta_funnel --out analysis/meta.json --json
     ```
   - `ri stats meta` executes a clean-room MIT fixed- & random-effects engine (`--measure auto|generic|smd|md|log_or|log_rr|rd|fisher_z`, `--estimator dl|pm|reml|sj`, `--ci mkh|wald`), emitting heterogeneity (`Q`, `I^2`, `H^2`, `tau^2` + Q-profile CI, IntHout prediction interval), small-study/publication-bias diagnostics (Egger regression, Begg-Mazumdar rank test, Duval-Tweedie L0 trim-and-fill), Baujat influence & leave-one-out sensitivity, and optional Okabe-Ito 4-file forest (`--forest-out PATH`) and contour-enhanced funnel (`--funnel-out PATH`) plot bundles.
   - For multi-step pipelines, save a clean Python script in `analysis/<study_analysis>.py` with fixed random seeds and deterministic sorting using validated primitives from `research_intel.export` (`research_intel.export.stats` and `research_intel.export.stats_agreement`):
     - `wilson_ci(successes, n, confidence=0.95)` for proportions and classification rates.
     - `association_test(table)` for independent 2x2 / RxC categorical comparisons (chi-square / Fisher exact).
     - `mcnemar_test(both_yes, only_a, only_b, both_no)` for paired binary model/condition comparisons.
     - `holm(pvalues, alpha=0.05)` for Holm-Bonferroni multiple-testing correction.
     - `cohen_kappa(labels_a, labels_b, confidence=0.95)`, `pabak(table, ratings_a=..., ratings_b=...)` (with `PI`/`BI`), and `gwet_ac1(table, ratings_a=..., ratings_b=..., confidence=0.95)` for inter-rater reliability — always report `pabak` / `gwet_ac1` alongside `cohen_kappa` when category prevalence is skewed (`KAPPA_PREVALENCE_PARADOX_WARNING`).
     - `prf1(tp, fp, fn)` for precision, recall, and F1, and `worst_case_margin(n, confidence=0.95)` for conservative survey margin of error.
   - Execute via `uv run python analysis/<study_analysis>.py` and save structured outputs to `analysis/results_<name>.json` and `analysis/tables/<name>.csv` (or `outputs/tables/<name>.csv`).

3. **Generate Publication Figures via `research_intel.export.figstyle` (or `ri stats meta`):**
   - Apply the Okabe-Ito colorblind-safe palette, clear axis titles with units, readable font sizes, locale-appropriate decimal formatting (`tr`: comma `,` where required by Turkish style; `en`: period `.`), and no chartjunk.
   - Always save the canonical **4-file bundle** under `outputs/figures/<fig_id>.{png,svg,csv,json}` (300 dpi `.png`, vector `.svg`, underlying `.csv` plot data, and `.json` metadata including script path, source data SHA-256, and `data_origin: "real_measured"`). `ri stats meta --forest-out PATH --funnel-out PATH` writes this 4-file bundle automatically.
   - If plotting **synthetic/demonstration data**, you MUST pass `synthetic=True` so the figure is visibly watermarked (`SENTETİK` / `SYNTHETIC DEMO`) and tagged `data_origin: "synthetic_demo"` (save synthetic previews under `analysis/` or `.research/tmp/`, never final `outputs/`).

4. **Audit Forensic Statistical Integrity, Synthetic Isolation & Cross-Document Consistency:**
   ```powershell
   ri check stats-integrity --strict --json
   ri check stats-integrity --docs outputs/drafts/manuscript.md --items 1 --rounding up_or_down --strict --json
   ri check stats-integrity --docs outputs/drafts/manuscript.md --scale-min 1 --scale-max 5 --binary --strict --json
   ri check stats-integrity --checks debit bhatia_davis group_t anchor tortured_phrases duplicate_stats sprite carlisle_stouffer port --strict --json
   ri check stats-integrity --input .research/tmp/forensics.json --checks sprite carlisle_stouffer port --scale-min 1 --scale-max 5 --strict --json
   ri check consistency --json
   ri check privacy --json
   ri check all --strict --json
   ```
   - Clean-room MIT `ri check stats-integrity` runs 15 deterministic checks (selectable via `--checks`; also accepts structured UTF-8 JSON/YAML payloads via `--input <file.json>` or `--stdin` for direct `sprite`, `carlisle_stouffer`, and `port` audits):
     - **Core 6:** `statcheck` p-value recalculation across 6 test families (`t`, `F`, `chi2`, `r`, `z`, `Q`) with structural TR decimal-comma (`digit,digit`) and EN APA grammar plus half-ULP `Decimal` rounding intervals; exact `Decimal` **GRIM** and 3-stage **A-GRIMMER** (`--items k`, `--rounding up_or_down|half_up|half_even|half_down`); Markdown pipe-table `sums` and `n (%)` checks; `df <= N-1`; and `claim_numbers` reconciliation.
     - **Forensic 9:** `debit` binary `{0, 1}` `(M, SD)` consistency (`--binary` elevates failures to `ERROR`), `bhatia_davis` finite-n bounded-scale max SD bound (`--scale-min LOWER --scale-max UPPER` elevates violations to `ERROR`), `group_t` Student/Welch recomputation & SD-vs-SE confusion detection, `anchor` subgroup-to-overall ANOVA variance decomposition, `tortured_phrases` CC-BY-4.0 paper-mill synonym-spinner scan, `duplicate_stats` verbatim multi-decimal `(M, SD)` repetition across `>=3` groups, `sprite` bounded seeded pure-NumPy integer-distribution reconstruction (`--scale-min`, `--scale-max`, `--items`), `carlisle_stouffer` advisory RCT baseline Table 1 p-value combination (with explicit correlated-covariate caveat), and `port` correlation-matrix positive-semidefiniteness (Weyl perturbation tolerance, Cauchy-Schwarz, diagonal/range) & upper/lower triangle symmetry checks.
   - `ri check all --strict --json` runs the full pre-submission floor (`gates`, `privacy`, `consistency`, `writing`, `stats-integrity`, `claim-drift`, offline `living-watch`, and SHA-256 `provenance-chain`; use `--skip CHECK` only when debugging an isolated step).
   - Every number quoted in prose or tables MUST match `analysis/results_<name>.json` and `outputs/figures/<fig_id>.csv`. Hand verified tables and figures off to **`write-and-publish-manuscript`** and **`audit-and-review-research`**.

## Fail-Closed Guardrails

- **Absolute Synthetic Isolation:** Synthetic/demo outputs MUST carry explicit `SENTETİK` / `synthetic_demo` markers and MUST NEVER enter real Results sections or non-draft `outputs/` (`CG4_CLAIMS_AUDITED` blocks `SYNTHETIC_LEAK` with `exit_code=4`).
- **Zero Unchecked Statistical or Forensic Contradictions:** Resolve every `IMPOSSIBLE_STAT`, `STATCHECK_DECISION_ERROR`, `GRIM_INCONSISTENT`, `GRIMMER_INCONSISTENT`, `TABLE_TOTAL_MISMATCH`, `FORENSICS_DEBIT_INCONSISTENT`, `FORENSICS_BHATIA_DAVIS_EXCEEDED`, `FORENSICS_GROUP_T_MISMATCH`, `FORENSICS_SD_VS_SE_CONFUSION`, `FORENSICS_ANCHOR_MISMATCH`, `FORENSICS_TORTURED_PHRASE`, `FORENSICS_DUPLICATE_SUMMARY_STATS`, `FORENSICS_SPRITE_IMPOSSIBLE`, `FORENSICS_PORT_NON_PSD`, and `FORENSICS_PORT_ASYMMETRIC` finding from `ri check stats-integrity --strict` before handoff; investigate advisory `FORENSICS_SPRITE_NO_SOLUTION` (bounded search miss, not mathematical impossibility) and `FORENSICS_CARLISLE_TOO_SIMILAR` / `FORENSICS_CARLISLE_TOO_DIFFERENT` (correlated-covariate caveat) findings transparently.
- **No P-Hacking or Unbacked Visuals:** Report excluded/missing observations (`N_total`, `N_valid`), exact p-values, effect sizes, heterogeneity/prediction intervals (for meta-analyses), and 95% CIs, plus the 4-file archive for every figure.

## Progressive Disclosure

Read `references/stats-and-plots.md` for statistical reporting standards, `pabak`/`gwet_ac1` prevalence-paradox rules, `stats-integrity` checks, Okabe-Ito color codes, locale formatting (`tr` vs `en`), and the 4-file figure archive contract.
