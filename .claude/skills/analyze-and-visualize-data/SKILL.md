---
name: analyze-and-visualize-data
description: Run reproducible statistical analyses (Wilson CI, chi-square/Fisher, McNemar, Holm correction, Cohen kappa, precision/recall/F1) and generate publication-grade colorblind-safe figures (300 dpi PNG + SVG + CSV + JSON via `research_intel.export.stats` and `figstyle`) with strict synthetic-data isolation (`SENTETİK` / `synthetic_demo`). Use when cleaning data, computing statistics, or producing report figures.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.0.0"
  gates: "CG4_CLAIMS_AUDITED"
---

# Analyze Data and Create Publication-Grade Figures

Produce fully reproducible, script-driven statistical analyses and publication-ready visualizations while enforcing strict separation between real measured data and synthetic/demonstration data.

## When to Use

- Cleaning datasets, computing summary statistics, confidence intervals, or hypothesis tests (`research_intel.export.stats`).
- Choosing and running deterministic statistical comparisons for empirical, survey, or ML benchmark results.
- Generating colorblind-safe Okabe-Ito publication figures with exact 4-file archiving (`PNG` 300 dpi + `SVG` + source `CSV` + metadata `JSON` via `research_intel.export.figstyle`).
- Ensuring raw data SHA-256 hashes and analysis scripts are logged cleanly in `logs/provenance.jsonl`.

## Step-by-Step Procedure

1. **Verify Data Origin & Privacy First:**
   - Confirm whether input data is **real measured data** or **synthetic/demo data**.
   - Keep raw private/personal datasets inside `data/raw/` (git-ignored) and never commit PII/KVKK-protected rows or log raw samples into `logs/provenance.jsonl`.
   - Record raw input file SHA-256 (`research_intel.core.io_utils.sha256_file`) in the analysis metadata JSON.
2. **Write Reproducible Analysis Scripts under `analysis/`:**
   - Never compute final report numbers by hand or in ephemeral one-liners; save a clean Python script in `analysis/<study_analysis>.py` with fixed random seeds and deterministic sorting.
   - Use built-in validated primitives from `research_intel.export.stats`:
     - `wilson_ci(k, n, alpha=0.05)` for proportions and classification rates.
     - `chi2_or_fisher(...)` for independent categorical comparisons.
     - `mcnemar_test(...)` for paired binary model/condition comparisons.
     - `holm_adjust(p_values)` for multiple-testing correction.
     - `cohen_kappa(...)` for inter-rater reliability.
     - `classification_metrics(...)` for precision, recall, and F1.
   - Execute via `uv run python analysis/<study_analysis>.py` and save structured numeric outputs to `analysis/results_<name>.json` and `tables/<name>.csv`.
3. **Generate Publication Figures via `research_intel.export.figstyle`:**
   - Apply the Okabe-Ito colorblind-safe palette, clear axis titles with units, readable font sizes, locale-appropriate decimal formatting (`tr`: comma `,` where required by Turkish style; `en`: period `.`), and no chartjunk.
   - Always save the canonical **4-file bundle** (`figures/<fig_id>.png` at 300 dpi, `.svg`, `.csv` underlying plot data, and `.json` metadata including script path and source data SHA-256).
   - If plotting **synthetic/demonstration data**, you MUST pass `synthetic=True` so the figure is visibly watermarked (`SENTETİK` / `SYNTHETIC DEMO`) and tagged `data_origin: "synthetic_demo"`.
4. **Verify Zero Synthetic Leaks & Consistent Numbers:**
   ```powershell
   uv run ri check consistency --json
   uv run ri check privacy --json
   ```
   Every number quoted in prose or tables MUST match `analysis/results_<name>.json` and `figures/<fig_id>.csv`.

## Fail-Closed Guardrails

- **Absolute Synthetic Isolation:** Synthetic/demo outputs MUST carry explicit `SENTETİK` / `synthetic_demo` markers and MUST NEVER enter real Results sections or non-draft `outputs/` (`CG4_CLAIMS_AUDITED` blocks `SYNTHETIC_LEAK` with `exit_code=4`).
- **No P-Hacking or Silent Filtering:** Report excluded/missing observations (`N_total`, `N_valid`), exact p-values, effect sizes, and 95% confidence intervals — not just `p < 0.05`.
- **No Unbacked Visuals:** Every figure in a manuscript requires its generating script, CSV source data, and JSON metadata.

## Progressive Disclosure

Read `references/stats-and-plots.md` for statistical reporting standards, Okabe-Ito color codes, locale decimal/unit formatting (`tr` vs `en`), and the 4-file figure archive contract.
