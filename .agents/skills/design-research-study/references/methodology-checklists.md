# Methodology Design and Alignment Checklists

## Core Alignment Matrix (Every Objective Must Complete a Row)

| Objective / RQ | Independent / Grouping Variable | Dependent / Outcome Metric | Data Source & Sample Size | Analysis / Test | Success Threshold & Rationale |
| :--- | :--- | :--- | :--- | :--- | :--- |
| O1 | Factor / Intervention / Model | Primary metric + scale | Frame + justified `N` | Pre-specified test + alpha / CI | Literature benchmark or pilot basis |

## Study-Type Minimum Requirements

- **Survey / Psychometric Scale:** Target population and sampling frame; non-response bias plan; validated instrument (with permission/adaptation citation) or reliability/validity plan (e.g., Cronbach alpha / McDonald omega, CFA); Ethics Committee (Etik Kurul / IRB) approval or written exemption.
- **Laboratory / Controlled Experiment:** Control and treatment conditions; randomization and replication count; confounder control; instrument calibration/precision; pre-registered primary outcome; safety/biosafety approvals.
- **Computational / Software / ML Benchmark:** Well-defined baseline(s) from verified literature; strict train/validation/test or cross-validation split with zero leakage; fixed random seeds and pinned dependency versions; uncertainty reporting (confidence intervals, McNemar/bootstrap tests, not point estimates alone); compute feasibility check.
- **Field / Observational Study:** Site access permissions; standardized observation/measurement protocol; inter-rater reliability plan (e.g., Cohen kappa); missing-data handling strategy; concrete Plan B if access is delayed.
- **Systematic / Scoping Review:** Explicit protocol (PRISMA/PRISMA-ScR), PICOS/PECO eligibility criteria, reproducible search strings across >=2 databases, dual screening or transparent inclusion log, quality/bias appraisal rubric.

## Quick Statistical Test Selection Guide

| Data / Design | Appropriate Deterministic Test | Key Notes |
| :--- | :--- | :--- |
| Single proportion / accuracy rate | Wilson score 95% CI | Preferred over Wald CI near 0 or 1 |
| Two independent categorical groups | Chi-square or Fisher exact test | Use Fisher exact when expected cell count < 5 |
| Paired binary outcomes (two models/conditions on same items) | McNemar test | Mandatory for paired classifier comparison |
| Inter-rater agreement (2 raters, categorical) | Cohen kappa (+ 95% CI) | Report prevalence/bias context |
| Multiple simultaneous hypothesis tests | Holm-Bonferroni correction | Controls family-wise error rate without excessive Bonferroni conservatism |
| Classification evaluation | Precision, Recall, F1 + Wilson CI | Report per-class and macro/weighted averages |

## Ethics and Privacy Screening (KVKK / GDPR / Institutional IRB)

Flag as **REQUIRED** before data collection whenever the study involves:
1. Direct human participation (surveys, interviews, usability tests, behavioral experiments).
2. Personal or sensitive data (health, demographics, student grades, voice/video, location).
3. Institutional internal records requiring formal administrative permission.
4. Animal subjects or hazardous biological/chemical materials.

Document required permits in `logs/open-questions.md` and never commit raw personal data into Git (`data/raw/` is git-ignored).
