---
name: literature-review-run-prisma
description: Design, execute, dual-screen, extract, appraise (RoB 2 / ROBINS-I v2 / QUADAS-2 & GRADE SoF via `ri appraisal`), synthesize, and audit a PRISMA 2020 / RAISE (2025/2026) / Cochrane-Campbell-JBI-CEE 2025 systematic literature review in Turkish or English using `packs/literature-review/rules/prisma-2020.json`, isolated `fast`-tier `prisma-screener` dual screening (`ri screen`, optional leak-free SAFE `--prioritize`), mandatory human tie-breaks, PABAK/Gwet's AC1 & hypergeometric stopping telemetry (`ri screen stats --target-recall R`), dual-branch Mermaid/SVG flow export (`ri export prisma-flow`), and `ri check living-watch`.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: pack
  pack_id: literature-review
  version: "2.3.0"
  gates: "CG5_PACK_VALIDATED"
---

# Run PRISMA 2020 Systematic Literature Review (RAISE 2025/2026 & Cochrane/Campbell/JBI/CEE 2025)

Guide the researcher through the cyclic 6-stage PRISMA 2020 workflow (`protocol` -> `search` -> `screen` -> `extract` -> `synthesize` -> `audit`) using **3-Layer Tiered Orchestration**:
- **Layer 0 (`Python ri`):** Tamper-sealed screening packets with optional leak-free SAFE active-learning prioritization (`ri screen prepare --prioritize --ranker auto|cnb|logreg|rubric`), prevalence-paradox-aware reliability & advisory SAFE + hypergeometric stopping telemetry (`ri screen stats --target-recall R`), deterministic study-level critical appraisal & GRADE certainty (`ri appraisal record|list|grade|plot` for RoB 2, ROBINS-I v2, QUADAS-2, bilingual GRADE SoF tables, and Okabe-Ito Traffic-Light/Summary Bar 4-file plot bundles), dual-branch Mermaid + Okabe-Ito SVG flow export (`ri export prisma-flow`), 5-hop living surveillance (`ri check living-watch`), and fail-closed arithmetic/integrity checks (`ri pack check --strict`, `ri check all --strict`).
- **Layer 1 (Parallel `fast`-tier `prisma-screener` subagents):** Independent, vote-blind Slot A (high-sensitivity) vs. Slot B (strict PICO/SPIDER) screening.
- **Layer 2 (`deep`-tier conflict comparison + mandatory human tie-break):** Side-by-side discrepancy framing handed to a human resolver (`resolver_kind: "human"`).

## When to Use

- Initializing or switching a workspace to the `literature-review` Domain Pack (`tr` or `en`).
- Drafting a reproducible review protocol (`outputs/drafts/review-protocol.md`) and locking `sources/screening_rubric.json`.
- Running isolated dual-screener title/abstract and full-text screening (`ri screen`, with optional leak-free SAFE `--prioritize`), computing Cohen's kappa + PABAK + Gwet's AC1 + advisory hypergeometric stopping telemetry (`ri screen stats --target-recall R`), recording study-level Risk-of-Bias appraisals (RoB 2, ROBINS-I v2, QUADAS-2) and GRADE certainty Summary-of-Findings tables & Okabe-Ito plots (`ri appraisal`), exporting dual-branch PRISMA 2020 flow diagrams (`ri export prisma-flow`), or auditing PRISMA 2020 / RAISE (2025/2026) / Cochrane-Campbell-JBI-CEE 2025 compliance.

## Step-by-Step Procedure

1. **Confirm Active Pack, Locale (`tr` or `en`), and Rules:**
   ```powershell
   ri status --json
   ri pack validate literature-review --require-skills --json
   ```
   Read section bounds, required methodological elements, and PRISMA flow invariants from `packs/literature-review/rules/prisma-2020.json`.

2. **Stage 1 — Protocol & Eligibility Rubric (`protocol`):**
   - Draft `outputs/drafts/review-protocol.md` from `packs/literature-review/templates/review-protocol.md` (or `review-protocol.tr.md` automatically copied when running `ri init --pack literature-review --locale tr --with-templates`).
   - Lock the research question (`PICO` / `PICOS` / `SPIDER` / `PEO`), inclusion/exclusion criteria, target databases, Boolean search strings, risk-of-bias instrument, and 12-code exclusion taxonomy into `.research/tmp/screening_rubric.json` and persist `sources/screening_rubric.json` before screening begins:
     ```powershell
     ri screen init-rubric --input .research/tmp/screening_rubric.json --json
     ```

3. **Stage 2 — Reproducible Multi-Branch Search & Verification (`search`):**
   - Delegate multi-database STORM searches (`database_register` branch) and snowball/import passes (`other_methods` branch) to `discover-academic-sources` (`ri discover ... --json`, automatically logged in `sources/search_log.jsonl`) and Layer A verification to `verify-academic-sources` (`ri verify ... --json`) so `CG2_SOURCES_VERIFIED` passes with zero `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED` entries.

4. **Stage 3 — RAISE (2025/2026) & Cochrane/Campbell/JBI/CEE 2025 Isolated Dual Screening (`screen`):**
   - **4a. Prepare Independent Vote-Free Packets (`title_abstract`, then `full_text`):**
     ```powershell
     ri screen prepare --stage title_abstract --slot a --json
     ri screen prepare --stage title_abstract --slot b --json
     # Optional leak-free SAFE active-learning prioritization (trains ONLY on finalized consensus; 0% Slot A<->B leakage):
     ri screen prepare --stage title_abstract --slot a --prioritize --ranker auto --json
     ri screen prepare --stage title_abstract --slot b --prioritize --ranker auto --json
     ```
     - **Leak-Free SAFE Priority Screening (`--prioritize`):** When screening large corpora, `--prioritize` ranks remaining candidates with a pure-SciPy bilingual TR/EN TF-IDF ranker (`--ranker auto|cnb|logreg|rubric`; default `auto` follows the 3-stage SAFE schedule: Phase 1 cold-start rubric cosine -> Phase 2 dynamic-balanced Complement Naive Bayes -> Phase 3 class-balanced L2 Logistic Regression once `>=10` finalized includes and `>=50` finalized decisions exist). Because it trains strictly on finalized consensus over the non-blocked stage pool with deterministic `source_id` tie-breaking, Slot A and Slot B receive identical prioritized batches with **0% cross-slot leakage**.
     - **Ingest OA Full Texts BEFORE Full-Text Screening:** After `title_abstract` screening completes, download and ingest available open-access full texts (`ri ingest pdf` / `ri ingest jats`) BEFORE calling `ri screen prepare --stage full_text --slot a --json` and `--slot b --json` (adding `--auto-advance-uncertain` when protocol rules advance uncertain title/abstract records directly to full-text review). This populates `full_text_available` accurately so full-text screeners evaluate actual manuscripts rather than abstracts alone.
   - **4b. Spawn Two Isolated Parallel `fast`-Tier `prisma-screener` Subagents (`Layer 1`, `packet_write_cli`):**
     - Pass `.research/screening/<batch_id>-a.json` ONLY to **Screener A** (`slot: "a"`, high-sensitivity inclusive screening: prefers `"uncertain"` over `"exclude"` when abstract evidence is ambiguous) and `.research/screening/<batch_id>-b.json` ONLY to **Screener B** (`slot: "b"`, strict literal PICO/SPIDER enforcement) — both running at `fast` tier (`haiku` / `flash` / `low` reasoning effort) under the `packet_write_cli` profile (write access restricted solely to transient `.research/` JSON artifacts) with distinct `screener_id`, `screener_kind: "llm_model"`, explicit `model_id`, and zero visibility into the other slot's decisions. *(On Google Antigravity, when `/swarm` is explicitly invoked, spawn isolated Slot A and Slot B helpers in parallel with separate packet paths.)*
     - Every `"exclude"` vote MUST declare one of the **12 canonical `ExclusionReasonCode` values** (`wrong_population_sample`, `wrong_intervention_phenomenon`, `wrong_comparator`, `wrong_outcome_evaluation`, `wrong_study_design_research_type`, `wrong_setting_or_timeframe`, `wrong_language`, `wrong_publication_type`, `duplicate_record`, `retracted_or_corrupted`, `full_text_not_retrieved`, `other_specified`).
     - Workers write `.research/screening/<batch_id>-a.votes.json` and `.research/screening/<batch_id>-b.votes.json`; the **lead agent commits sequentially** into `sources/screening.jsonl`:
       ```powershell
       ri screen record --input .research/screening/<batch_id>-a.votes.json --json
       ri screen record --input .research/screening/<batch_id>-b.votes.json --json
       ```
   - **4c. Compute Prevalence-Robust Agreement & Advisory Stopping Telemetry (`Layer 0`):**
     ```powershell
     ri screen stats --target-recall 0.95 --json
     ```
     Inspect and report Cohen's kappa, **PABAK** (with Prevalence Index `PI` and Bias Index `BI`), **Gwet's AC1** (with 95% normal-approximation CI), `KAPPA_PREVALENCE_PARADOX_WARNING` (common when ~90–95% of abstracts are excluded), `conflict_pending` counts, the **SAFE 4-criterion readiness tracker** (`min_screened_pct`, `consecutive_irrelevant`, `model_switched`, `key_papers_found`), and the **Callaghan & Müller-Hansen conservative hypergeometric stopping p-value** for `--target-recall R` (default `0.95`). Stopping telemetry is **strictly advisory** — it never auto-excludes records.
   - **4d. Layer 2 `deep`-Tier Discrepancy Summary, `agreed_exclude` Spot-Check & Mandatory Human Tie-Break (`resolver_kind: "human"`):**
     - For every `conflict_pending` record, synthesize a concise **`deep`-tier comparison summary** contrasting Slot A vs. Slot B rationales against the PICO/SPIDER criteria, and pause for **mandatory human adjudication** (AI-only tie-breaks are structurally rejected with `exit_code=4` under RAISE (2025/2026) and the Cochrane/Campbell/JBI/CEE 2025 Joint Position Statement).
     - Also perform **human spot-check verification on `agreed_exclude` records** (sampling at `human_verification_sample_rate`, typically 5–10%): whenever human review detects a false-negative exclusion, record a human override (`final_decision: "include"`, `resolver_kind: "human"`) via `ri screen resolve` so the audit trail stays append-only and transparent.
     - Persist the researcher's final decisions (`resolver_kind: "human"`, explicit `resolver_id` and `rationale`) and sync `pack_config.prisma`:
       ```powershell
       ri screen resolve --input .research/tmp/resolutions.json --json
       ```

5. **Stage 4–5 — Tiered Extraction, Risk-of-Bias Appraisal, Synthesis & GRADE Certainty (`extract`, `synthesize`):**
   - Delegate full-text extraction of included studies to `extract-paper-evidence` (parallel `fast`-tier `paper-reader` workers -> sequential `ri evidence add`, `CG3_EVIDENCE_LINKED`), preserving exact `L1_FULLTEXT_SPAN`, `L2_ABSTRACT_ONLY`, and `L3_METADATA_CITED` tiers.
   - **Critical Appraisal (Cochrane RoB 2 / ROBINS-I v2 / QUADAS-2) & GRADE Certainty (`ri appraisal`):** Record study-level domain judgments into `sources/appraisal.jsonl` (fail-closed against unverified/blocked `source_id` records), summarize aggregate judgments, render Okabe-Ito 4-file Traffic-Light & Summary Bar plot bundles, and evaluate outcome-level GRADE certainty with bilingual Summary-of-Findings (SoF) table export:
     ```powershell
     ri appraisal record --input .research/tmp/appraisals.json --json
     ri appraisal list --tool rob2 --json
     ri appraisal plot --tool rob2 --locale en --traffic-light-out outputs/figures/rob2_traffic --summary-out outputs/figures/rob2_summary --json
     ri appraisal grade --input .research/tmp/grade.json --sof-out outputs/tables/grade-sof.md --locale en --out analysis/grade.json --json
     ```
     *(Supports `--tool rob2|robins_i_v2|quadas2` and `--locale tr|en`; `ri appraisal grade` supports automatic RoB/meta-analysis seeding across GRADE downgrade/upgrade domains.)*
   - Delegate thematic comparison, contradiction mapping, structural graph/SPOF analytics (`ri synthesis analyze`), 4-class citation polarity (`prepare-citation-context` / `record-citation-context`), and claim registration to `synthesize-literature-claims`; when quantitative pooling is feasible, delegate random/fixed-effects meta-analysis and forest/funnel plots (`ri stats meta`) to `analyze-and-visualize-data`; then draft `outputs/drafts/systematic-review.md` via `write-and-publish-manuscript`.
   - Hand off to `audit-and-review-research` for Layer B claim entailment (`CG4_CLAIMS_AUDITED`). Re-enter `search` / `screen` cyclically whenever snowballing or living updates add records.

6. **Stage 6 — Dual-Branch PRISMA Flow Export, Living Watch & Fail-Closed Audit (`audit`):**
   ```powershell
   ri export prisma-flow --format both --locale auto --out outputs/prisma --strict --json
   ri check living-watch --report-md outputs/living-watch.md --strict --json
   ri pack check --stage audit --strict --json
   ri check all --strict --json
   ri export ai-disclosure --format generic --out outputs/ai-disclosure.md --json
   ```
   - `ri export prisma-flow --format both --locale auto --out outputs/prisma --strict --json` deterministically aggregates `sources/search_log.jsonl` (`database_register` + `other_methods` branches) and `sources/screening.jsonl`, verifies exact per-branch integer closure and zero pending conflicts, and writes localized (`--locale auto|tr|en`) HTML-free Mermaid (`outputs/prisma/prisma-flow.mmd`) plus standalone Okabe-Ito colorblind-safe SVG (`outputs/prisma/prisma-flow.svg`).
   - `ri check all --strict --json` validates CG1..CG5, privacy, consistency, writing, forensic `stats-integrity`, `claim-drift`, offline `living-watch`, and SHA-256 `provenance-chain` in one pass.

## Fail-Closed Guardrails

- **Mandatory Human Tie-Break (`resolver_kind: "human"`):** Never fabricate or substitute an LLM tie-breaker for `ri screen resolve`; unresolved `conflict_pending` items block `ri export prisma-flow --strict`.
- **Advisory Stopping Only (Zero Auto-Exclusion):** `--prioritize` reorders candidate queues without Slot A<->B leakage, and `ri screen stats --target-recall R` emits strictly advisory SAFE/hypergeometric stopping telemetry — never auto-exclude unscreened records without documented human protocol approval under RAISE (2025/2026) and Cochrane/Campbell/JBI/CEE 2025 guidance.
- **Zero Arithmetic Drift:** Never round, estimate, or leave inconsistent PRISMA flow numbers across `sources/search_log.jsonl`, `sources/screening.jsonl`, `workspace.json` (`pack_config.prisma`), and the manuscript flow table.
- **No Unverified or Retracted Studies:** `RETRACTED_BLOCKED` and `RETRACTED_NEW` records block submission (`exit_code=4`) unless explicitly approved as meta-research subjects.

## Progressive Disclosure

- Dual-branch PRISMA 2020 flow equations, 12-code `ExclusionReasonCode` taxonomy, `ri screen` JSON schemas, and bilingual heading aliases: `references/prisma-2020.md`
