---
name: thesis-prepare-dissertation
description: Plan, draft, verify, and audit a TR/EN MSc/PhD thesis via `packs/thesis/rules/thesis-structure.json`, enforcing stage-aware chapters (`proposal` to `defense-ready`), bilingual `Özet`+`Abstract` parity, ethics/originality declarations, and `ri pack check --strict`.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: pack
  pack_id: thesis
  version: "2.3.0"
  gates: "CG5_PACK_VALIDATED"
---

# Prepare and Audit Graduate Thesis / Dissertation

Guide the graduate researcher through the linear 6-stage dissertation lifecycle (`proposal` -> `literature` -> `methodology` -> `findings` -> `writing` -> `defense-ready`) with bilingual Turkish/English abstract enforcement, chapter alignment, ethics compliance, and fail-closed evidence auditing.

## When to Use

- Initializing or switching a graduate research workspace to the `thesis` Domain Pack (`tr` or `en`).
- Structuring a thesis proposal, expanding chapters (`outputs/drafts/thesis.md`), or auditing bilingual `Özet` + `Abstract` parity.
- Completing final pre-defense validation (`defense-ready`) before advisor and committee submission.

## Step-by-Step Procedure

1. **Confirm Active Pack, Locale (`tr` or `en`), and Rules:**
   ```powershell
   ri status --json
   ri pack validate thesis --require-skills --json
   ```
   Review chapter requirements, bilingual abstract bounds (`50-350` words each), and ethics declaration rules in `packs/thesis/rules/thesis-structure.json`.
2. **Stages 1–3 — Proposal, Literature & Methodology (`proposal`, `literature`, `methodology`):**
   - Start from `packs/thesis/templates/thesis-outline.md` (or `packs/thesis/templates/thesis-outline.tr.md` automatically seeded by `ri init --pack thesis --locale tr --with-templates`) to build `outputs/drafts/thesis.md`.
   - Delegate literature search, verification, extraction, synthesis, and methodology checks to core skills (`discover-academic-sources`, `verify-academic-sources`, `extract-paper-evidence`, `synthesize-literature-claims`, `design-research-study`).
   - Verify every source in `sources/catalog.json` (`CG2_SOURCES_VERIFIED`), extract `SourceSpan` units preserving `L1`/`L2`/`L3` tiers (`CG3_EVIDENCE_LINKED`), and document institutional ethics committee approval/exemption and KVKK safeguards in `workspace.json` (`privacy_policy`).
3. **Stage 4 — Findings & Reproducible Analysis (`findings`):**
   - Delegate statistical analyses and publication figures to `analyze-and-visualize-data`; keep Chapter 4 (`Findings` / `Bulgular`) strictly grounded in real analysis outputs (never synthetic demo fixtures), reporting exact `N`, effect sizes, and confidence intervals.
4. **Stage 5 — Full Dissertation Writing & Bilingual Abstracts (`writing`):**
   - Delegate general prose critique, table formatting, and DOCX/PDF export to `write-and-publish-manuscript`.
   - Draft both Turkish `Özet` and English `Abstract` (50-350 words each) with distinct language text and identical numeric values across both summaries.
   - Complete Chapter 5 (`Discussion and Conclusion` / `Tartışma ve Sonuç`), explicit study limitations, and the Declaration of Originality and Ethics.
   - Generate the institutional AI disclosure statement:
     ```powershell
     ri export ai-disclosure --format generic --out outputs/ai-disclosure.md --json
     ```
5. **Stage 6 — Defense Readiness Audit (`defense-ready`):**
   ```powershell
   ri pack check --stage defense-ready --strict --json
   ri check all --strict --json
   ri check gates --strict --json
   ```
   `ri check all --strict --json` validates CG1..CG5, privacy, consistency, writing, forensic `stats-integrity`, `claim-drift`, offline `living-watch`, and SHA-256 `provenance-chain`. Hand off to `audit-and-review-research` for Layer B entailment and mock jury review, and review every line of `packs/thesis/checklists/defense-checklist.md` with the thesis advisor prior to similarity reporting and jury distribution.

## Fail-Closed Guardrails

- **Mandatory Bilingual TR+EN Abstracts:** Missing either `Özet` or `Abstract`, violating word bounds, or copy-pasting identical text fails `validate_thesis_workspace` unless explicitly disabled in `pack_config.require_bilingual_abstract: false` for non-bilingual institutes.
- **Mandatory Ethics/Originality Declaration:** Writing and defense stages block completion if ethics/originality declarations are absent.
- **Zero Retracted Sources, Synthetic Leaks, or Placeholders:** Every chapter must pass `CG2`..`CG5` with zero `TBD`/`TODO` markers.

## Progressive Disclosure

- Bilingual chapter heading aliases, YÖK Tez Merkezi abstract guidelines, and stage progression matrix: `references/thesis-standards.md`
