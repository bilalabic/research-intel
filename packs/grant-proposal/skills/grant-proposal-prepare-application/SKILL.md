---
name: grant-proposal-prepare-application
description: Structure, draft, budget, schedule, risk-proof, and audit a bilingual TR/EN grant proposal (Horizon, NSF, ERC, BAP — outside 2209-A) via `packs/grant-proposal/rules/grant-generic.json`, enforcing 100% WP weights, duration/budget caps, and `ri pack check --strict`.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: pack
  pack_id: grant-proposal
  version: "2.4.0"
  gates: "CG5_PACK_VALIDATED"
---

# Prepare and Audit Competitive Grant Proposal

Guide the PI and research team through the linear 6-stage grant workflow (`concept` -> `literature` -> `methodology` -> `budget-timeline` -> `review` -> `submission-ready`) with fail-closed validation of work-package contribution weights, timeline caps, budget arithmetic, and verified literature claims.

## When to Use

- Preparing a competitive research grant application (`tr` or `en`) for national or international funders **outside TÜBİTAK 2209-A** (e.g., Horizon, NSF, ERC, university BAP, foundation grants; for 2209-A use `tubitak-2209a-prepare-proposal`).
- Checking work-package contribution totals (`== 100%`), project duration bounds, and budget table summation against `workspace.json` `pack_config`.
- Auditing proposal completeness and claim-evidence integrity prior to institutional sign-off and submission.

## Step-by-Step Procedure

1. **Stage 1 — Concept & Funder Constraints (`concept`):**
   ```powershell
   ri status --json
   ri pack validate grant-proposal --require-skills --json
   ```
   Record funder-specific limits in `workspace.json` (`pack_config.max_months`, `pack_config.budget.max_amount`, `pack_config.budget.excluded_items`) via `ri config set --input <file.json> --json`.
2. **Stages 2–3 — State of the Art & Methodology (`literature`, `methodology`):**
   - Delegate literature search, verification, extraction, and synthesis to `discover-academic-sources`, `verify-academic-sources`, `extract-paper-evidence`, and `synthesize-literature-claims`, and study design checks to `design-research-study`.
   - Start from `packs/grant-proposal/templates/grant-proposal.md` (or `packs/grant-proposal/templates/grant-proposal.tr.md` automatically seeded by `ri init --pack grant-proposal --locale tr --with-templates`) to author `outputs/drafts/grant-proposal.md` (delegating prose polish and DOCX/PDF export to `write-and-publish-manuscript`).
   - Ground every state-of-the-art claim in verified catalog entries (`CG2_SOURCES_VERIFIED`) and anchored evidence (`CG3_EVIDENCE_LINKED`).
   - Distinguish completed pilot work cleanly from planned deliverables; never present unexecuted hypotheses as findings.
3. **Stage 4 — Work Packages, Risks & Budget (`budget-timeline`):**
   - Build at least 2 concrete work packages in `## Work Packages` with deliverable milestones, month ranges within `max_months`, and contribution weights summing strictly to `100%`.
   - Pair every major technical, recruitment, or data risk in `## Risk Management` with an actionable Plan B that preserves core aims.
   - Link every line item in `## Budget Justification` to a specific work package; verify line items sum strictly to the `Total` row, match `pack_config.budget.total` (if configured), stay within `max_amount`, and exclude ineligible categories.
4. **Stages 5–6 — Mock Panel Review & Submission Readiness (`review`, `submission-ready`):**
   ```powershell
   ri pack check --stage submission-ready --strict --json
   ri check all --strict --json
   ri check gates --strict --json
   ri export ai-disclosure --format generic --out outputs/ai-disclosure.md --json
   ```
   `ri check all --strict --json` validates CG1..CG5, privacy, consistency, writing, forensic `stats-integrity`, `claim-drift`, offline `living-watch`, and SHA-256 `provenance-chain` in one pass. Hand off to `audit-and-review-research` for Layer B entailment and 3-persona mock panel review, and verify every row of `packs/grant-proposal/checklists/grant-readiness.md` before final portal submission.

## Fail-Closed Guardrails

- **Exact Arithmetic Closure:** Any mismatch between budget line items and the `Total` row, any discrepancy between `workspace.json` and the Markdown budget table, or work-package weights not totaling `100%` blocks `CG5_PACK_VALIDATED`.
- **Zero Fabricated Quotes or Citations:** Mark pending vendor quotes in `logs/open-questions.md` and resolve all `TBD`/`TODO` placeholders before final audit.
- **No Excluded Categories or Retracted References:** Blocked sources (`exit 4`) and excluded expense lines fail closed.

## Progressive Disclosure

- Funder `pack_config` schema, budget arithmetic rules, and risk-matrix patterns: `references/grant-budget-risks.md`
