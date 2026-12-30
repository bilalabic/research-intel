---
name: design-research-study
description: Turn a research idea into a Day-1 `RESEARCH_PLAN.md` charter with testable RQs, hypotheses, operational variables, SMART criteria, *a priori* power/statistical design (`ri stats`), validity threats, and ethics/KVKK checks. Use when scoping a study or reviewing methodology alignment.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.3.0"
  gates: "CG1_WORKSPACE_VALID"
---

# Design Research Study and Review Methodology

Transform an unrefined idea into a coherent, falsifiable, feasible research design anchored in a Day-1 **`RESEARCH_PLAN.md`** study charter — or audit an existing methodology for alignment between research questions, variables, sample size, statistical analysis, appraisal protocol, validity, and ethics.

## When to Use

- Turning a rough topic into focused `RQ1`/`RQ2` IDs, falsifiable hypotheses (`H0`/`H1`), SMART objectives, and if-then decision rules inside `RESEARCH_PLAN.md`.
- Checking whether sample size (*a priori* power), variables, instruments, statistical/meta-analytic tests, and Risk-of-Bias/GRADE plans match the stated objectives.
- Defining quantitative/qualitative success criteria with justified thresholds (no arbitrary magic numbers).
- Assessing ethics committee (IRB / Etik Kurul) lead time, OSF/PROSPERO pre-registration, data privacy (KVKK/GDPR), and resource feasibility.

## Step-by-Step Procedure

1. **Load current workspace context & Day-1 study charter:**
   ```powershell
   ri status --json
   ri config show --json
   ```
   Respect `locale` (`tr` or `en`) and `active_pack` constraints (e.g., `tubitak-2209a` undergraduate caps live in `tubitak-2209a-prepare-proposal`; PRISMA 2020 protocol rules live in `literature-review-run-prisma`). Open or create `RESEARCH_PLAN.md` at the workspace root (seeded by `ri init --with-templates`).
2. **Co-design the `RESEARCH_PLAN.md` study charter (HITL dialogue — never dictate unilaterally):**
   - Clarify the **core problem**, **scope boundary** (explicit exclusions), and **working gap** (mark unverified gap assumptions as hypotheses to test in `discover-academic-sources`).
   - Lock stable **`RQ1`..`RQ3` IDs** (reused downstream as `question_id` during `extract-paper-evidence`) and falsifiable **Hypotheses (`H0` / `H1`)** or engineering targets.
   - Define **SMART Objectives**, each paired with a measurable **Success Criterion**, justified threshold (literature precedent, pilot data, or *a priori* power), explicit **If-Then Decision Rules** (including Plan B triggers), and a **Protocol Deviations Log** table.
3. **Audit the Methodological Chain (RQ -> Design -> Variables -> Sample -> Analysis -> Appraisal):**
   - Run *a priori* sample-size/power planning on Day 1 via `ri stats power --input .research/tmp/power.json --json` (never guess `N`), and pre-specify exact analytical tests (`ri stats` primitives: `wilson`, `ttest`, `mannwhitney`, `anova`, `kruskal`, `kappa` + `pabak`/`gwet_ac1`, `alpha`, `holm`, `mcnemar`, `meta`).
   - For systematic/scoping reviews, pre-specify the screening rubric (`ri screen init-rubric` via `literature-review-run-prisma`) and critical appraisal / certainty plan (**RoB 2**, **ROBINS-I v2**, **QUADAS-2**, and **GRADE** via `ri appraisal`).
   - Verify controls/baselines, inclusion/exclusion rules, randomization/blinding (experiments) or fixed-seed/split leakage guards (computational/ML), and primary threats to internal, external, construct, and statistical conclusion validity.
4. **Screen Ethics, Pre-Registration, Permissions & Reproducibility:**
   - Human subjects, surveys, interviews, clinical/biological samples, or personal data -> flag Ethics Committee (IRB / Etik Kurul) approval or written exemption lead time early in `RESEARCH_PLAN.md` milestones and `logs/open-questions.md`.
   - Record OSF / PROSPERO / AsPredicted pre-registration target (where applicable), software versions, random seeds, dataset licenses, and KVKK/GDPR data-minimization rules.
5. **Persist Charter, Decisions & Hand Off:**
   - Save the finalized study charter in `RESEARCH_PLAN.md`, log key design choices and rejected alternatives in `logs/decisions.md`, and track pending advisor/IRB items in `logs/open-questions.md`.
   - Update `workspace.json` metadata via `ri config set --input .research/tmp/config_patch.json --json` and verify:
     ```powershell
     ri check gates --gate CG1_WORKSPACE_VALID --json
     ```
   - Hand off literature gap testing to **`discover-academic-sources`**, systematic review rubric locking to **`literature-review-run-prisma`**, and quantitative power/statistical/meta-analysis execution to **`analyze-and-visualize-data`**.

## Fail-Closed Guardrails

- Never claim a topic is "novel" or "first in the literature" before running `discover-academic-sources` and `verify-academic-sources`.
- Never invent pilot numbers, baseline accuracies, or power inputs; mark missing inputs as explicit unknowns until computed via `ri stats power` or provided by the researcher.
- Never substitute an arbitrary threshold without citing literature precedent, pilot evidence, or domain rationale.

## Progressive Disclosure

Read `references/methodology-checklists.md` for the `RESEARCH_PLAN.md` charter blueprint, study-type checklists (experimental, survey/scale, computational/ML, field/qualitative, PRISMA/RoB/GRADE systematic review), full `ri stats` test-selection matrix, and ethics/pre-registration screening criteria.
