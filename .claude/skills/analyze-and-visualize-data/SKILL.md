---
name: analyze-and-visualize-data
description: "Run reproducible stats and meta-analyses (`ri stats meta` incl. subgroup, meta-regression, MH/Peto, CHE-RVE, bubble plots), audit 19 forensic checks (`ri check stats-integrity`: statcheck, GRIM/A-GRIMMER, `--exact-sprite` CLOSURE/Horns, `group_f`, `regression_table`, `contingency_2x2`, `z_curve`), and generate Okabe-Ito 4-file figures with strict `SENTETİK` isolation."
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.4.0"
  gates: "CG4_CLAIMS_AUDITED"
---

# Analyze Data, Run Meta-Analyses, Audit Statistical Forensics & Create Figures

Produce fully reproducible, script-driven statistical analyses and quantitative meta-analyses (`ri stats meta`), run clean-room MIT forensic statistical integrity audits (`ri check stats-integrity`), and generate publication-ready visualizations while enforcing strict separation between real measured data and synthetic/demonstration data. Receives the pre-specified analytical design from **`design-research-study`** (`RESEARCH_PLAN.md`) and hands verified results and figures to **`write-and-publish-manuscript`** and **`audit-and-review-research`**.

## When to Use

- Computing confidence intervals, power analyses, hypothesis tests, reliability metrics (`cohen_kappa`, `pabak`, `gwet_ac1`), or fixed/random-effects meta-analyses (`ri stats meta` with subgroup/meta-regression/MH-Peto/CHE-RVE, publication-bias/sensitivity diagnostics, and forest/funnel/bubble plots).
- Auditing Turkish decimal-comma or English APA manuscripts and JSON/YAML forensic payloads across all **19** deterministic `ri check stats-integrity` checks (Core 6 + Forensic 13, incl. `--exact-sprite` CLOSURE/Horns and Z-curve 2.0).
- Generating colorblind-safe Okabe-Ito publication figures with exact 4-file archiving (`PNG` 300 dpi + `SVG` + source `CSV` + metadata `JSON`).

## Step-by-Step Procedure

1. **Verify Data Origin & Privacy First:**
   - Confirm whether input data is **real measured data** (`"real_measured"`) or **synthetic/demo data** (`"synthetic_demo"`).
   - Keep raw private/personal datasets inside `data/raw/` (create on demand; git-ignored in `.gitignore`) and never commit PII/KVKK-protected rows or log raw samples into `logs/provenance.jsonl`.
   - Record raw input file SHA-256 (`research_intel.core.io_utils.sha256_file`) in the analysis metadata JSON.

2. **Run Deterministic `ri stats` CLI (Including Meta-Analysis) or Reproducible Scripts under `analysis/` (Layer 0):**
   - For standard calculations and quantitative meta-analyses with automatic provenance logging, pass UTF-8 JSON/YAML via `--input <file.json>` or `--stdin` (PowerShell 5.1 safe):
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
     # Subgroup, meta-regression (bubble plot), Mantel-Haenszel/Peto binary pooling, or CHE-RVE clustered effects:
     ri stats meta --input .research/tmp/meta_studies.json --subgroup-col subgroup --moderators year --binary-method mh --cluster-col cluster_id --bubble-out outputs/figures/meta_bubble --out analysis/meta_advanced.json --json
     ```
     - `ri stats meta` supports `--subgroup-col`, `--moderators`, `--binary-method ivw|mh|peto` (with `--exclude-double-zero`), `--cluster-col` (Pustejovsky-Tipton CHE-RVE CR2 Satterthwaite with `--rho`), `--bubble-out PATH`, and automatically computes small-study bias & sensitivity diagnostics: **Egger**, **Begg**, **trim-and-fill**, **Peters**, **Harbord**, **Pustejovsky-Rodgers**, **PET-PEESE**, **Mathur-VanderWeele S-value**, and **Atal Meta-Fragility Index (`MFI`)** *(full contract in `references/stats-and-plots.md`)*.
   - For multi-step pipelines, save a clean Python script in `analysis/<study_analysis>.py` with fixed random seeds and deterministic sorting using validated primitives from `research_intel.export` (`research_intel.export.stats` and `research_intel.export.stats_agreement`):
     - `wilson_ci(successes, n, confidence=0.95)`, `association_test(table)`, `mcnemar_test(both_yes, only_a, only_b, both_no)`, `holm(pvalues, alpha=0.05)`, `prf1(tp, fp, fn)`, and `worst_case_margin(n, confidence=0.95)`.
     - `cohen_kappa(labels_a, labels_b, confidence=0.95)`, `pabak(table, ratings_a=..., ratings_b=...)` (with `PI`/`BI`), and `gwet_ac1(table, ratings_a=..., ratings_b=..., confidence=0.95)` — always report `pabak` / `gwet_ac1` alongside `cohen_kappa` when `KAPPA_PREVALENCE_PARADOX_WARNING` fires.
   - Execute via `uv run python analysis/<study_analysis>.py` and save structured outputs to `analysis/results_<name>.json` and `analysis/tables/<name>.csv` (or `outputs/tables/<name>.csv`).

3. **Generate Publication Figures via `research_intel.export.figstyle` (or `ri stats meta`):**
   - Apply the Okabe-Ito colorblind-safe palette, clear axis titles with units, readable font sizes, locale-appropriate decimal formatting (`tr`: comma `,`; `en`: period `.`), and no chartjunk.
   - Always save the canonical **4-file bundle** under `outputs/figures/<fig_id>.{png,svg,csv,json}` (`PNG` 300 dpi, vector `SVG`, underlying `CSV`, and `JSON` metadata with `data_origin: "real_measured"`). `ri stats meta --forest-out PATH --funnel-out PATH --bubble-out PATH` writes these bundles automatically.
   - For **synthetic/demonstration data**, pass `synthetic=True` so the figure carries a visible `SENTETİK / SYNTHETIC DEMO` watermark and `data_origin: "synthetic_demo"` (save only under `analysis/` or `.research/tmp/`, never final `outputs/`).

4. **Audit Forensic Statistical Integrity (19 Checks), Synthetic Isolation & Cross-Document Consistency:**
   ```powershell
   ri check stats-integrity --strict --json
   ri check stats-integrity --docs outputs/drafts/manuscript.md --items 1 --rounding up_or_down --strict --json
   ri check stats-integrity --docs outputs/drafts/manuscript.md --scale-min 1 --scale-max 5 --binary --strict --json
   ri check stats-integrity --input .research/tmp/forensics.json --checks sprite carlisle_stouffer port group_f regression_table contingency_2x2 z_curve --scale-min 1 --scale-max 5 --exact-sprite --strict --json
   ri check consistency --json
   ri check privacy --json
   ri check all --strict --json
   ```
   - `ri check stats-integrity` runs all **19** deterministic MIT checks — **Core 6** (`statcheck`, `grim`, `grimmer`, `sums`, `df`, `claim_numbers`) + **Forensic 13** (`debit`, `bhatia_davis`, `group_t`, `anchor`, `tortured_phrases`, `duplicate_stats`, `sprite` with optional `--exact-sprite` CLOSURE-lite DFS + Popoviciu Horns index bounds, `carlisle_stouffer`, `port`, `group_f`, `regression_table`, `contingency_2x2`, `z_curve`; full catalog in `references/stats-and-plots.md`).
   - `ri check all --strict --json` validates the complete pre-submission floor (`gates`, `privacy`, `consistency`, `writing`, `stats-integrity`, `claim-drift`, offline `living-watch`, and SHA-256 `provenance-chain`).
   - Every number quoted in prose or tables MUST match `analysis/results_<name>.json` and `outputs/figures/<fig_id>.csv`. Hand verified tables and figures off to **`write-and-publish-manuscript`** and **`audit-and-review-research`**.

## Fail-Closed Guardrails

- **Absolute Synthetic Isolation:** Synthetic/demo outputs MUST carry explicit `SENTETİK` / `synthetic_demo` markers and MUST NEVER enter real Results sections or non-draft `outputs/` (`CG4_CLAIMS_AUDITED` blocks `SYNTHETIC_LEAK` with `exit_code=4`).
- **Zero Unchecked Statistical or Forensic Contradictions:** Resolve every error-grade `ri check stats-integrity --strict` finding (`IMPOSSIBLE_STAT`, `STATCHECK_*`, `GRIM*`, `TABLE_*`, `FORENSICS_*` — full code table in `references/stats-and-plots.md`) before handoff; investigate advisory `FORENSICS_SPRITE_NO_SOLUTION`, `FORENSICS_CARLISLE_*` (correlated-covariate caveat), and `z_curve` flags transparently.
- **No P-Hacking or Unbacked Visuals:** Report excluded/missing observations (`N_total`, `N_valid`), exact p-values, effect sizes, heterogeneity/prediction intervals (for meta-analyses), and 95% CIs, plus the 4-file archive for every figure.

## Progressive Disclosure

Read `references/stats-and-plots.md` for `ri stats meta` specifications (subgroup/meta-regression/MH-Peto/CHE-RVE, Peters/Harbord/Pustejovsky-Rodgers/PET-PEESE/S-value/MFI), all 19 `ri check stats-integrity` forensic checks and finding codes, `pabak`/`gwet_ac1` prevalence-paradox rules, Okabe-Ito color codes, locale formatting (`tr` vs `en`), and the 4-file figure archive contract.
