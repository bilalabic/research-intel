---
name: literature-review-run-prisma
description: "Execute a TR/EN PRISMA 2020 / RAISE / Cochrane-Campbell-JBI-CEE 2025 systematic review: isolated dual screening (`ri screen`, SAFE `--prioritize`, `--random-sample` calibration, human tie-breaks), RoB/INSPECT-SR/GRADE (`ri appraisal`), `prisma-flow`, `raise-2025` disclosure, and `living-watch`."
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: pack
  pack_id: literature-review
  version: "2.4.0"
  gates: "CG5_PACK_VALIDATED"
---

# Run PRISMA 2020 Systematic Literature Review (RAISE 2025/2026 & Cochrane/Campbell/JBI/CEE 2025)

Guide the researcher through the cyclic 6-stage PRISMA 2020 workflow (`protocol` -> `search` -> `screen` -> `extract` -> `synthesize` -> `audit`) using **3-Layer Tiered Orchestration**:
- **Layer 0 (`Python ri`):** Tamper-sealed screening packets with optional leak-free SAFE prioritization (`ri screen prepare --prioritize`) and unbiased prevalence calibration (`--random-sample K`), agreement + advisory stopping telemetry (`ri screen stats --target-recall R`), study-level trustworthiness & appraisal (`INSPECT-SR`, RoB 2 / ROBINS-I v2 / QUADAS-2) + GRADE certainty (`ri appraisal record|list|grade|plot`), dual-branch Mermaid + Okabe-Ito SVG flow export (`ri export prisma-flow`), RAISE 2025/2026 AI disclosure (`ri export ai-disclosure --format raise-2025`), 5-hop living surveillance (`ri check living-watch`), and fail-closed audits (`ri pack check --strict`, `ri check all --strict`).
- **Layer 1 (Parallel `fast`-tier `prisma-screener` subagents):** Independent, vote-blind Slot A (high-sensitivity) vs. Slot B (strict PICO/SPIDER) screening.
- **Layer 2 (`deep`-tier conflict comparison + mandatory human tie-break):** Side-by-side discrepancy framing handed to a human resolver (`resolver_kind: "human"`).

## When to Use

- Initializing or switching a workspace to the `literature-review` Domain Pack (`tr` or `en`).
- Drafting a reproducible review protocol (`outputs/drafts/review-protocol.md`) and locking `sources/screening_rubric.json`.
- Running isolated dual-screener title/abstract and full-text screening (`ri screen` with `--prioritize` + `--random-sample`), recording **INSPECT-SR** trustworthiness and RoB 2 / ROBINS-I v2 / QUADAS-2 appraisals + GRADE SoF tables (`ri appraisal`), exporting dual-branch PRISMA 2020 flows (`ri export prisma-flow`), or auditing PRISMA 2020 / RAISE (2025/2026) / Cochrane-Campbell-JBI-CEE 2025 compliance.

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
   - Delegate multi-database STORM searches (`database_register` branch) and snowball/import passes (`other_methods` branch) to `discover-academic-sources` (`ri discover search`, `ri discover snowball`, `ri discover import` — automatically logged in `sources/search_log.jsonl`) and Layer A verification to `verify-academic-sources` (`ri verify catalog --strict --json`) so `CG2_SOURCES_VERIFIED` passes with zero `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED` entries.

4. **Stage 3 — RAISE (2025/2026) & Cochrane/Campbell/JBI/CEE 2025 Isolated Dual Screening (`screen`):**
   - **4a. Prepare Independent Vote-Free Packets (`title_abstract`, then `full_text`):**
     ```powershell
     ri screen prepare --stage title_abstract --slot a --json
     ri screen prepare --stage title_abstract --slot b --json
     # Optional leak-free SAFE active-learning prioritization (0% Slot A<->B leakage):
     ri screen prepare --stage title_abstract --slot a --prioritize --ranker auto --json
     ri screen prepare --stage title_abstract --slot b --prioritize --ranker auto --json
     # Unbiased active-learning prevalence calibration (deterministic slot-invariant uniform random sample):
     ri screen prepare --stage title_abstract --slot a --random-sample 20 --json
     ri screen prepare --stage title_abstract --slot b --random-sample 20 --json
     ```
     - **Leak-Free SAFE Priority Screening (`--prioritize --ranker auto|cnb|logreg|rubric`) & Unbiased Calibration (`--random-sample K`):** `--prioritize` trains strictly on finalized consensus with deterministic `source_id` tie-breaking so Slot A and Slot B receive identical prioritized batches with 0% cross-slot leakage (3-stage SAFE schedule in `references/prisma-2020.md`). Pair with `--random-sample K` to draw a slot-invariant uniform-random calibration sample so `ri screen stats` estimates true pool prevalence without active-learning upward bias.
     - **Ingest OA Full Texts BEFORE Full-Text Screening:** Download and ingest open-access full texts (`ri ingest pdf` / `ri ingest jats`) BEFORE calling `ri screen prepare --stage full_text --slot a --json` and `--slot b --json` (adding `--auto-advance-uncertain` when protocol rules advance uncertain title/abstract records) so `full_text_available` is accurately populated.
   - **4b. Spawn Two Isolated Parallel `fast`-Tier `prisma-screener` Subagents (`Layer 1`, `packet_write_cli`):**
     - Pass `.research/screening/<batch_id>-a.json` ONLY to **Screener A** (`slot: "a"`, high-sensitivity recall) and `.research/screening/<batch_id>-b.json` ONLY to **Screener B** (`slot: "b"`, strict literal PICO/SPIDER enforcement) — both running at `fast` tier (per `AGENTS.md` canonical tier mapping) under `packet_write_cli` with distinct `screener_id`, `screener_kind: "llm_model"`, explicit `model_id`, and zero cross-slot visibility. *(On Google Antigravity, when `/swarm` is explicitly invoked, spawn isolated Slot A and Slot B helpers in parallel.)*
     - Every `"exclude"` vote MUST declare one of the 12 canonical `ExclusionReasonCode` values (`references/prisma-2020.md`).
     - Workers write `.research/screening/<batch_id>-a.votes.json` and `.research/screening/<batch_id>-b.votes.json`; the **lead agent commits sequentially** into `sources/screening.jsonl`:
       ```powershell
       ri screen record --input .research/screening/<batch_id>-a.votes.json --json
       ri screen record --input .research/screening/<batch_id>-b.votes.json --json
       ```
   - **4c. Compute Prevalence-Robust Agreement & Advisory Stopping Telemetry (`Layer 0`):**
     ```powershell
     ri screen stats --target-recall 0.95 --json
     ```
     Report Cohen's kappa, **PABAK** (`PI`/`BI`), **Gwet's AC1** (95% CI), `KAPPA_PREVALENCE_PARADOX_WARNING`, `conflict_pending`, unbiased `--random-sample` prevalence estimate, and strictly advisory SAFE 4-criterion + Callaghan & Müller-Hansen hypergeometric stopping telemetry (`references/prisma-2020.md`) — never auto-exclude records.
   - **4d. Layer 2 `deep`-Tier Discrepancy Summary, `agreed_exclude` Spot-Check & Mandatory Human Tie-Break (`resolver_kind: "human"`):**
     - For every `conflict_pending` record, prepare a concise `deep`-tier side-by-side summary contrasting Slot A vs. Slot B rationales and pause for **mandatory human adjudication** (AI-only tie-breaks fail closed with `exit_code=4`).
     - Spot-check a random sample of `agreed_exclude` records (`human_verification_sample_rate`, typically 5–10%) and persist all human decisions (`resolver_kind: "human"`) via:
       ```powershell
       ri screen resolve --input .research/tmp/resolutions.json --json
       ```

5. **Stage 4–5 — Tiered Extraction, Trustworthiness (`INSPECT-SR`), Risk-of-Bias Appraisal, Synthesis & GRADE Certainty (`extract`, `synthesize`):**
   - Delegate full-text extraction to `extract-paper-evidence` (parallel `fast`-tier `paper-reader` workers -> sequential `ri evidence add`, `CG3_EVIDENCE_LINKED`), preserving `L1`/`L2`/`L3` honesty.
   - **Trustworthiness (`INSPECT-SR`), Critical Appraisal (RoB 2 / ROBINS-I v2 / QUADAS-2) & GRADE Certainty (`ri appraisal`):** Auto-seed **INSPECT-SR** 4-domain trustworthiness assessments (`D1..D4`) from retraction, hijacked-journal, and forensic signals alongside RoB 2 / ROBINS-I v2 / QUADAS-2 judgments in `sources/appraisal.jsonl`, render Okabe-Ito Traffic-Light & Summary Bar 4-file plot bundles, and compute bilingual GRADE Summary-of-Findings (SoF) tables with `--auto-ois` (schemas in `references/prisma-2020.md`):
     ```powershell
     ri appraisal record --tool inspect_sr --source-id <source_id> --auto-seed --json
     ri appraisal record --input .research/tmp/appraisals.json --json
     ri appraisal list --tool rob2 --json
     ri appraisal plot --tool rob2 --locale en --traffic-light-out outputs/figures/rob2_traffic --summary-out outputs/figures/rob2_summary --json
     ri appraisal grade --input .research/tmp/grade.json --auto-ois --sof-out outputs/tables/grade-sof.md --locale en --out analysis/grade.json --json
     ```
   - Delegate thematic/contradiction synthesis, `ri synthesis analyze` (SPOF), and 4-class citation polarity to `synthesize-literature-claims`; when quantitative pooling is feasible, delegate random/fixed-effects meta-analysis (`ri stats meta`) to `analyze-and-visualize-data`; draft `outputs/drafts/systematic-review.md` (`systematic-review.tr.md` for `tr`) via `write-and-publish-manuscript`; then audit via `audit-and-review-research` (`CG4_CLAIMS_AUDITED`).

6. **Stage 6 — Dual-Branch PRISMA Flow Export, Living Watch, RAISE 2025/2026 Disclosure & Fail-Closed Audit (`audit`):**
   ```powershell
   ri export prisma-flow --format both --locale auto --out outputs/prisma --strict --json
   ri check living-watch --report-md outputs/living-watch.md --strict --json
   ri pack check --stage audit --strict --json
   ri check all --strict --json
   ri export ai-disclosure --format raise-2025 --out outputs/ai-disclosure.md --json
   ```
   - `ri export prisma-flow --format both --locale auto --out outputs/prisma --strict --json` verifies exact per-branch integer closure and zero pending conflicts, emitting localized HTML-free Mermaid (`prisma-flow.mmd`) and Okabe-Ito SVG (`prisma-flow.svg`).
   - `ri export ai-disclosure --format raise-2025 --out outputs/ai-disclosure.md --json` generates the structured **RAISE 2025/2026** systematic-review AI transparency statement directly from `logs/provenance.jsonl`.
   - `ri check all --strict --json` validates CG1..CG5, privacy, consistency, writing, forensic `stats-integrity`, `claim-drift`, offline `living-watch`, and SHA-256 `provenance-chain` in one pass.

## Fail-Closed Guardrails

- **Mandatory Human Tie-Break (`resolver_kind: "human"`):** Never substitute an LLM tie-breaker for `ri screen resolve`; unresolved `conflict_pending` items block `ri export prisma-flow --strict`.
- **Advisory Stopping Only (Zero Auto-Exclusion):** `--prioritize` reorders candidate queues without Slot A<->B leakage, `--random-sample K` provides unbiased prevalence calibration, and `ri screen stats --target-recall R` is strictly advisory — never auto-exclude unscreened records without documented human protocol approval under RAISE (2025/2026) and Cochrane/Campbell/JBI/CEE 2025 guidance.
- **Zero Arithmetic Drift:** Never round, estimate, or leave inconsistent PRISMA flow numbers across `sources/search_log.jsonl`, `sources/screening.jsonl`, `workspace.json` (`pack_config.prisma`), and the manuscript flow table.
- **No Unverified or Retracted Studies:** `RETRACTED_BLOCKED` and `RETRACTED_NEW` records block submission (`exit_code=4`) unless explicitly approved as meta-research subjects.

## Progressive Disclosure

- Dual-branch PRISMA 2020 flow equations, 12-code `ExclusionReasonCode` taxonomy, `ri screen` / SAFE `--prioritize` / `--random-sample` / `--target-recall` details, `ri appraisal` (`inspect_sr` / RoB 2 / ROBINS-I v2 / QUADAS-2 / GRADE `--auto-ois` SoF) JSON schemas, and bilingual heading aliases: `references/prisma-2020.md`
