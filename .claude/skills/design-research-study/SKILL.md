---
name: design-research-study
description: Refine a raw research idea into testable research questions, hypotheses, operational variables, measurable success criteria, sample size and statistical design, validity threats, and ethics/feasibility checks. Use when scoping a study, reviewing methodology consistency, choosing statistical tests, or checking ethical approval requirements.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.0.0"
  gates: "CG1_WORKSPACE_VALID"
---

# Design Research Study and Review Methodology

Transform an unrefined idea into a coherent, falsifiable, feasible research design — or audit an existing methodology for alignment between research questions, variables, sample size, statistical analysis, validity, and ethics.

## When to Use

- Turning a rough topic into focused research questions, hypotheses, and testable objectives.
- Checking whether sample size, variables, instruments, and statistical tests match the stated objectives.
- Defining quantitative/qualitative success criteria with justified thresholds (no arbitrary magic numbers).
- Assessing ethics committee (IRB / Etik Kurul), data privacy (KVKK/GDPR), and resource feasibility.

## Step-by-Step Procedure

1. **Load current workspace context:**
   ```powershell
   uv run ri status --json
   uv run ri config show --json
   ```
   Respect `locale` (`tr` or `en`) and `active_pack` constraints (e.g., if `tubitak-2209a` is active, undergraduate duration/budget realism applies, while specific TYBS rules live in `tubitak-2209a-prepare-proposal`).
2. **Co-design the research framing (HITL dialogue — never dictate unilaterally):**
   - Clarify the **core problem**, **scope boundary** (what is explicitly excluded), and **research gap** (mark any unverified gap assumptions as hypotheses to verify in `discover-academic-sources`).
   - Formulate 1–3 crisp **Research Questions (RQ)** and, where appropriate, falsifiable **Hypotheses (H0 / H1)** or engineering performance targets.
   - Define **SMART Objectives** (Specific, Measurable, Achievable, Realistic, Time-bound), each paired with a measurable **Success Criterion** and threshold justification (prior benchmark, pilot data, or power calculation).
3. **Audit the Methodological Chain (RQ -> Design -> Variables -> Sample -> Analysis):**
   - Verify every objective maps to a concrete data source, measurement instrument/baseline, and statistical or evaluation procedure.
   - Check sampling strategy (probability vs. convenience), minimum sample size / power rationale, inclusion/exclusion criteria, randomization/blinding/control group (for experiments), or fixed-seed/baseline/split hygiene (for computational/ML studies — zero train/test leakage).
   - Identify primary threats to internal, external, construct, and statistical conclusion validity, plus concrete mitigation / Plan B fallbacks that preserve core objectives.
4. **Screen Ethics, Permissions, and Reproducibility:**
   - Human subjects, surveys, interviews, clinical/biological samples, or personal data -> flag Ethics Committee approval or exemption requirement early and log in `logs/open-questions.md`.
   - Confirm software versions, random seeds, open/licensed dataset terms, and data-minimization rules.
5. **Persist Decisions, Verify Gate & Hand Off:**
   - Record finalized design choices and rejected alternatives in `logs/decisions.md`.
   - Record open methodological questions (e.g., advisor sign-off on sample frame or IRB exemption) in `logs/open-questions.md`.
   - Update `workspace.json` metadata via `uv run ri config set --input <patch.json> --json` and check:
     ```powershell
     uv run ri check gates --gate CG1_WORKSPACE_VALID --json
     ```
   - Hand off literature gap testing to **`discover-academic-sources`** and quantitative power calculations (`ri stats power`), statistical tests, and figure generation to **`analyze-and-visualize-data`**.

## Fail-Closed Guardrails

- Never claim a topic is "novel" or "first in the literature" before running `discover-academic-sources` and `verify-academic-sources`.
- Never invent pilot numbers, baseline accuracies, or power inputs; mark missing inputs as explicit unknowns until computed or provided.
- Never substitute an arbitrary threshold without citing literature precedent, pilot evidence, or domain rationale.

## Progressive Disclosure

Read `references/methodology-checklists.md` for study-type checklists (experimental, survey/scale, computational/ML, field/qualitative), statistical test selection matrix, and ethics screening criteria.
