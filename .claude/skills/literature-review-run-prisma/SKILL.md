---
name: literature-review-run-prisma
description: Design, execute, screen, extract, synthesize, and audit a PRISMA 2020 systematic literature review in Turkish or English using `packs/literature-review/rules/prisma-2020.json`, reproducible multi-database search logs, strict PRISMA flow arithmetic validation, and tiered evidence synthesis (`ri pack check --strict`). Use when writing a systematic review protocol, tracking screening counts, or auditing PRISMA 2020 compliance.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: pack
  pack_id: literature-review
  version: "2.0.0"
  gates: "CG5_PACK_VALIDATED"
---

# Run PRISMA 2020 Systematic Literature Review

Guide the researcher through the cyclic 6-stage PRISMA 2020 workflow (`protocol` -> `search` -> `screen` -> `extract` -> `synthesize` -> `audit`) with fail-closed arithmetic checks on screening counts, verified source provenance, and transparent `L1`/`L2`/`L3` evidence reporting.

## When to Use

- Initializing or switching a workspace to the `literature-review` Domain Pack (`tr` or `en`).
- Drafting a reproducible review protocol (`outputs/drafts/review-protocol.md`) with inclusion/exclusion criteria and Boolean search strings.
- Auditing PRISMA 2020 screening counts, full-text exclusion tallies, risk-of-bias reporting, and citation hygiene in `outputs/drafts/systematic-review.md`.

## Step-by-Step Procedure

1. **Confirm Active Pack, Locale (`tr` or `en`), and Rules:**
   ```powershell
   uv run ri status --json
   uv run ri pack validate literature-review --require-skills --json
   ```
   Read all section bounds, required methodological elements, and PRISMA flow invariants from `packs/literature-review/rules/prisma-2020.json`.
2. **Stage 1 — Protocol (`protocol`):**
   - Draft `outputs/drafts/review-protocol.md` from `packs/literature-review/templates/review-protocol.md`.
   - Lock the research question (PICO/SPIDER/PCC), explicit inclusion/exclusion criteria, target databases, search strings, and quality/risk-of-bias instrument before screening begins.
3. **Stage 2 — Search & Verification (`search`):**
   - Delegate multi-database STORM search execution to `discover-academic-sources` (`uv run ri discover ... --json`) and Layer A verification to `verify-academic-sources` (`uv run ri verify ... --json`) so `CG2_SOURCES_VERIFIED` passes with zero `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED` entries.
   - Record exact search dates, query strings, and per-database hit counts in `logs/decisions.md`.
4. **Stage 3 — Screening & PRISMA Arithmetic (`screen`):**
   - Record deduplication, title/abstract screening exclusions, retrieval failures, and full-text exclusion reasons both in `workspace.json` (`pack_config.prisma`) and in the manuscript PRISMA flow summary table.
   - Verify exact arithmetic closure:
     - `records_identified - duplicates_removed - other_removed_before_screening == records_screened`
     - `records_screened - records_excluded_title_abstract == reports_sought`
     - `reports_sought - reports_not_retrieved == reports_assessed`
     - `reports_assessed - reports_excluded_fulltext == studies_included`
     - `sum(exclusion_reasons) == reports_excluded_fulltext`
5. **Stage 4–5 — Tiered Extraction & Synthesis (`extract`, `synthesize`):**
   - Delegate full-text extraction to `extract-paper-evidence` (`CG3_EVIDENCE_LINKED`), preserving exact `L1_FULLTEXT_SPAN`, `L2_ABSTRACT_ONLY`, and `L3_METADATA_CITED` tiers without upgrading abstract-only findings.
   - Delegate thematic comparison, contradiction mapping, and claim registration to `synthesize-literature-claims`, then draft `outputs/drafts/systematic-review.md` from `packs/literature-review/templates/systematic-review.md` (using `write-and-publish-manuscript` for prose polish and DOCX/PDF export).
   - Hand off to `audit-and-review-research` for isolated Layer B claim entailment (`CG4_CLAIMS_AUDITED`).
   - Re-enter `search` or `screen` cyclically whenever snowballing or updated searches add newly verified records, updating all PRISMA counts atomically.
6. **Stage 6 — Fail-Closed PRISMA Audit (`audit`):**
   ```powershell
   uv run ri pack check --stage audit --strict --json
   uv run ri check gates --strict --json
   uv run ri export ai-disclosure --format generic --out outputs/ai-disclosure.md --json
   ```

## Fail-Closed Guardrails

- **Zero Arithmetic Drift:** Never round, estimate, or leave inconsistent PRISMA flow numbers between `workspace.json` and the manuscript table; `validate_prisma_review` blocks submission on any arithmetic mismatch.
- **No Unverified or Retracted Studies:** Retracted records are blocked (`exit 4`) unless explicitly flagged as meta-research subjects.
- **Zero Placeholders or Relative Local Links:** Resolve every `TBD`, `TODO`, `[CITATION]`, and local file link before passing `audit`.

## Progressive Disclosure

- Detailed PRISMA 2020 flow equations, exclusion reason taxonomy, and bilingual heading aliases: `references/prisma-2020.md`
