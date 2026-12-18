---
name: analyze-and-visualize-data
description: Run reproducible statistical analyses via `ri stats` (`wilson`, `ttest`, `mannwhitney`, `anova`, `kruskal`, `kappa`, `alpha`, `power`) and `research_intel.export.stats` (`wilson_ci`, `association_test`, `mcnemar_test`, `holm`, `cohen_kappa`, `prf1`) and generate publication-grade colorblind-safe figures (300 dpi PNG + SVG + CSV + JSON via `figstyle`) with strict synthetic-data isolation (`SENTETİK` / `synthetic_demo`). Use when cleaning data, computing statistics, or producing report figures.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.0.0"
  gates: "CG4_CLAIMS_AUDITED"
---

# Analyze Data and Create Publication-Grade Figures

Produce fully reproducible, script-driven statistical analyses and publication-ready visualizations while enforcing strict separation between real measured data and synthetic/demonstration data. Receives the pre-specified analytical design from **`design-research-study`** and hands verified results and figures to **`write-and-publish-manuscript`** and **`audit-and-review-research`**.

## When to Use

- Cleaning datasets, computing summary statistics, confidence intervals, power analyses, or hypothesis tests via `ri stats` or `research_intel.export.stats`.
- Choosing and running deterministic statistical comparisons for empirical, survey, or ML benchmark results.
- Generating colorblind-safe Okabe-Ito publication figures with exact 4-file archiving (`PNG` 300 dpi + `SVG` + source `CSV` + metadata `JSON` via `research_intel.export.figstyle`).
- Ensuring raw data SHA-256 hashes and analysis scripts are logged cleanly in `logs/provenance.jsonl`.

## Step-by-Step Procedure

1. **Verify Data Origin & Privacy First:**
   - Confirm whether input data is **real measured data** (`"real_measured"`) or **synthetic/demo data** (`"synthetic_demo"`).
   - Keep raw private/personal datasets inside `data/raw/` (create on demand; git-ignored in `.gitignore`) and never commit PII/KVKK-protected rows or log raw samples into `logs/provenance.jsonl`.
   - Record raw input file SHA-256 (`research_intel.core.io_utils.sha256_file`) in the analysis metadata JSON.
2. **Run Deterministic `ri stats` CLI or Reproducible Scripts under `analysis/`:**
   - For standard single-test calculations with automatic provenance logging, call `ri stats` via UTF-8 `--input <file.json>` or `--stdin` (PowerShell 5.1 safe):
     ```powershell
     uv run ri stats wilson --input .research/tmp/wilson.json --out analysis/wilson.json --json
     uv run ri stats ttest --input .research/tmp/ttest.json --out analysis/ttest.json --json
     uv run ri stats mannwhitney --input .research/tmp/mw.json --out analysis/mw.json --json
     uv run ri stats anova --input .research/tmp/anova.json --out analysis/anova.json --json
     uv run ri stats kruskal --input .research/tmp/kruskal.json --out analysis/kruskal.json --json
     uv run ri stats kappa --input .research/tmp/kappa.json --out analysis/kappa.json --json
     uv run ri stats alpha --input .research/tmp/alpha.json --out analysis/alpha.json --json
     uv run ri stats power --input .research/tmp/power.json --out analysis/power.json --json
     ```
   - For multi-step pipelines, save a clean Python script in `analysis/<study_analysis>.py` with fixed random seeds and deterministic sorting using validated primitives from `research_intel.export.stats`:
     - `wilson_ci(successes, n, confidence=0.95)` for proportions and classification rates.
     - `association_test(table)` for independent 2x2 / RxC categorical comparisons (chi-square / Fisher exact).
     - `mcnemar_test(both_yes, only_a, only_b, both_no)` for paired binary model/condition comparisons.
     - `holm(pvalues, alpha=0.05)` for Holm-Bonferroni multiple-testing correction.
     - `cohen_kappa(labels_a, labels_b, confidence=0.95)` for inter-rater reliability.
     - `prf1(tp, fp, fn)` for precision, recall, and F1.
     - `worst_case_margin(n, confidence=0.95)` for conservative survey margin of error.
   - Execute via `uv run python analysis/<study_analysis>.py` and save structured outputs to `analysis/results_<name>.json` and `analysis/tables/<name>.csv` (or `outputs/tables/<name>.csv`).
3. **Generate Publication Figures via `research_intel.export.figstyle`:**
   - Apply the Okabe-Ito colorblind-safe palette, clear axis titles with units, readable font sizes, locale-appropriate decimal formatting (`tr`: comma `,` where required by Turkish style; `en`: period `.`), and no chartjunk.
   - Always save the canonical **4-file bundle** under `outputs/figures/<fig_id>.{png,svg,csv,json}` (300 dpi `.png`, vector `.svg`, underlying `.csv` plot data, and `.json` metadata including script path, source data SHA-256, and `data_origin: "real_measured"`).
   - If plotting **synthetic/demonstration data**, you MUST pass `synthetic=True` so the figure is visibly watermarked (`SENTETİK` / `SYNTHETIC DEMO`) and tagged `data_origin: "synthetic_demo"` (save synthetic previews under `analysis/` or `.research/tmp/`, never final `outputs/`).
4. **Verify Zero Synthetic Leaks, Consistent Numbers & Hand Off:**
   ```powershell
   uv run ri check consistency --json
   uv run ri check privacy --json
   ```
   Every number quoted in prose or tables MUST match `analysis/results_<name>.json` and `outputs/figures/<fig_id>.csv`. Hand verified tables and figures off to **`write-and-publish-manuscript`** for manuscript integration and **`audit-and-review-research`** for final verification.

## Fail-Closed Guardrails

- **Absolute Synthetic Isolation:** Synthetic/demo outputs MUST carry explicit `SENTETİK` / `synthetic_demo` markers and MUST NEVER enter real Results sections or non-draft `outputs/` (`CG4_CLAIMS_AUDITED` blocks `SYNTHETIC_LEAK` with `exit_code=4`).
- **No P-Hacking or Silent Filtering:** Report excluded/missing observations (`N_total`, `N_valid`), exact p-values, effect sizes, and 95% confidence intervals — not just `p < 0.05`.
- **No Unbacked Visuals:** Every figure in a manuscript requires its generating script, CSV source data, and JSON metadata.

## Progressive Disclosure

Read `references/stats-and-plots.md` for statistical reporting standards, Okabe-Ito color codes, locale decimal/unit formatting (`tr` vs `en`), and the 4-file figure archive contract.
