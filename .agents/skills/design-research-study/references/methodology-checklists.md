# Methodology Design, `RESEARCH_PLAN.md` Charter & Alignment Checklists

## 1. Day-1 `RESEARCH_PLAN.md` Study Charter Blueprint

Maintain `RESEARCH_PLAN.md` at workspace root (seeded by `ri init --with-templates`) so every downstream skill (`discover`, `extract`, `analyze`, `write`, `audit`) shares one stable anchor:

1. **Core Problem, Scope & Exclusions:** Explicit boundaries of what the study will and will not claim.
2. **Research Questions (`RQ1`..`RQ3`) & Hypotheses (`H0` / `H1`):** Stable IDs reused as `structured_values.question_id` during `extract-paper-evidence`.
3. **SMART Objectives & Success Criteria Table:** Quantitative/observable threshold + rationale (literature precedent, pilot data, or *a priori* `ri stats power`).
4. **If-Then Decision Rules & Plan B:** Pre-specified branching triggers (e.g., if recruitment < target by Week 6 or assumption test fails -> switch to pre-specified non-parametric `mannwhitney`/`kruskal` or secondary dataset).
5. **Milestones, Ethics Lead Time & Pre-Registration:** Target IRB/Etik Kurul submission date (factoring 4–8 week review lead time), OSF / PROSPERO / AsPredicted pre-registration URL/ID, and key deliverables.
6. **Protocol Deviations Log:** Append-only table (`Date | Deviation | Reason | Impact on Analysis`) so post-hoc edits stay transparent.

## 2. Core Alignment Matrix (Every Objective Must Complete a Row)

| Objective / RQ | Independent / Grouping Variable | Dependent / Outcome Metric | Data Source & Sample Size | Pre-Specified Analysis (`ri stats`) | Success Threshold & Rationale |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `O1 / RQ1` | Factor / Intervention / Model | Primary metric + scale | Frame + `ri stats power` `N` | Exact test + alpha / 95% CI | Literature benchmark or pilot basis |

## 3. Study-Type Minimum Requirements

- **Survey / Psychometric Scale:** Target population and sampling frame; non-response bias plan; validated instrument (with permission/adaptation citation) or reliability/validity plan (`ri stats alpha` Cronbach's alpha / McDonald's omega, CFA); Ethics Committee (Etik Kurul / IRB) approval or written exemption.
- **Laboratory / Controlled Experiment:** Control and treatment conditions; randomization and replication count; confounder control; instrument calibration/precision; *a priori* power (`ri stats power`); pre-registered primary outcome; safety/biosafety approvals.
- **Computational / Software / ML Benchmark:** Well-defined baseline(s) from verified literature; strict train/validation/test or grouped cross-validation split with zero leakage; fixed random seeds and pinned dependency versions; uncertainty reporting (Wilson 95% CI, paired `ri stats mcnemar`, Holm-Bonferroni correction); compute feasibility check.
- **Field / Observational Study:** Site access permissions; standardized observation/measurement protocol; inter-rater reliability plan (`ri stats kappa` + `pabak` / `gwet_ac1` when prevalence is skewed); missing-data handling strategy; concrete Plan B if access is delayed.
- **Systematic / Scoping Review & Meta-Analysis:** Explicit protocol via `literature-review-run-prisma` (PRISMA 2020 / RAISE 2025/2026 / Cochrane-Campbell-JBI-CEE 2025), PICO/SPIDER rubric locked with `ri screen init-rubric`, reproducible multi-database search (`sources/search_log.jsonl`), isolated dual screening with mandatory human tie-breaks, critical appraisal & certainty plan (**RoB 2** / **ROBINS-I v2** / **QUADAS-2** & **GRADE** via `ri appraisal`), and pooling plan (`ri stats meta`) when homogeneous.

## 4. Quick Deterministic Statistical Test Selection Guide (`ri stats`)

| Data / Design | Deterministic Layer 0 CLI / Primitive | Key Reporting Notes |
| :--- | :--- | :--- |
| *A priori* sample size & power (Day 1) | `ri stats power --input <f.json> --json` | Justify target `N`, expected effect size, alpha, and power `>= 0.80` before collection |
| Single proportion / accuracy / pass rate | `ri stats wilson` / `wilson_ci(k, n, confidence=0.95)` | Preferred over Wald CI near 0 or 1 |
| Two groups (continuous, parametric) | `ri stats ttest` (Student / Welch / paired) | Report mean, SD, `t(df)`, exact `p`, Cohen's `d` / Hedges' `g`, 95% CI |
| Two groups (ordinal / skewed non-parametric) | `ri stats mannwhitney` | Report median, IQR, `U`, exact `p`, rank-biserial `r` |
| 3+ independent groups (parametric / non-param.) | `ri stats anova` / `ri stats kruskal` | Report `F`/`H`, `df`, exact `p`, eta-squared / epsilon-squared + post-hoc `holm` |
| Independent 2x2 or RxC categorical counts | `association_test(table)` | Use Fisher exact when expected cell count < 5 |
| Paired binary outcomes (same items/models) | `ri stats mcnemar` / `mcnemar_test(...)` | Mandatory for paired classifier comparison |
| Internal consistency (multi-item scale) | `ri stats alpha` | Report Cronbach's alpha, item-total correlations, `N`, and item count |
| Inter-rater agreement (2 raters, categorical) | `ri stats kappa` + `pabak` & `gwet_ac1` | Always pair `pabak` (PI/BI) & `gwet_ac1` with Cohen's kappa under skewed prevalence |
| Multiple simultaneous hypothesis tests | `ri stats holm` / `holm(pvalues, alpha=0.05)` | Controls FWER without excessive Bonferroni conservatism |
| Quantitative meta-analysis (pooling studies) | `ri stats meta` (REML/DL/PM/SJ + mKH CI) | Report pooled effect, mKH 95% CI, `I^2`/`tau^2`/prediction interval, Egger/Begg, forest/funnel |
| Classification evaluation | `prf1(tp, fp, fn)` + `wilson_ci` | Report confusion matrix counts + per-class and macro/weighted averages |

## 5. Ethics, Privacy & Pre-Registration Screening (KVKK / GDPR / IRB)

Flag as **REQUIRED** before data collection whenever the study involves:
1. Direct human participation (surveys, interviews, usability tests, behavioral experiments).
2. Personal or sensitive data (health, demographics, student grades, voice/video, location).
3. Institutional internal records requiring formal administrative permission.
4. Animal subjects or hazardous biological/chemical materials.

Document required permits, IRB review lead times, and OSF/PROSPERO pre-registration IDs in `RESEARCH_PLAN.md` and `logs/open-questions.md`. Never commit raw personal data into Git (`data/raw/` is git-ignored).
