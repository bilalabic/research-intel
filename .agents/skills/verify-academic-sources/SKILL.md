---
name: verify-academic-sources
description: Deterministically verify bibliographic metadata, Retraction Watch status, offline Hijacked Journal Guard, Preprint-to-VoR upgrades, Tiered Evidence (`L1`/`L2`/`L3`), and 5-hop `living-watch` surveillance (`ri verify source`, `ri verify catalog`, `ri check living-watch`). Use before citing or monitoring sources.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.4.0"
  gates: "CG2_SOURCES_VERIFIED"
---

# Verify Academic Sources & Living Surveillance (Layer 0 Fail-Closed)

Verify every candidate citation deterministically against multi-source registries, offline retraction data, and the offline **Hijacked Journal Guard** before it enters evidence extraction, synthesis, or manuscripts — and continuously monitor verified catalogs for post-verification retractions, expressions of concern, corrections, and Version-of-Record upgrades via 5-hop impact tracing.

## When to Use

- Before accepting any newly discovered or user-pasted citation into `sources/catalog.json`.
- After `ri discover search`, `ri discover snowball`, `ri discover import`, or `ri migrate-legacy`.
- Checking if a DOI resolves, if a source URL matches a known cloned/hijacked journal domain (`HIJACKED_JOURNAL_SUSPECTED`), if a preprint has a peer-reviewed Version of Record (VoR), or if a cited work suffered a post-verification retraction (`RETRACTED_NEW`), expression of concern (`EOC_NEW`), or correction (`CORRECTION_NEW`).
- Before advancing past `CG2_SOURCES_VERIFIED` or submitting a living/long-running manuscript.

## Step-by-Step Procedure

1. **Verify individual candidate sources (Layer 0 — Zero LLM):**
   ```powershell
   ri verify source --doi "10.xxxx/xxxxx" --save src_id --json
   ri verify source --title "<exact title>" --save src_id --json
   ```
   - Layer 0 reconciles title, authors, year, venue, and DOI across Crossref, OpenAlex, Europe PMC, and `doi.org`, and automatically runs the offline **Hijacked Journal Guard** against candidate URLs.
   - True HTTP `404` / unresolved DOI is flagged as `UNVERIFIED_BLOCKED` (`exit_code=4`).
   - Transient network/timeout/`429` errors return `TRANSIENT_ERROR` (`exit_code=3`) — **never** misclassified as metadata conflict or silently passed.

2. **Check Retraction Watch, Hijacked Journal Guard & Preprint-to-VoR status:**
   ```powershell
   ri verify retractions --json
   ri verify catalog --offline --json
   ```
   - Checks offline Retraction Watch CSV cache (`.research/cache/retraction_watch.csv`), Crossref `update-to`, and OpenAlex `is_retracted`.
   - Any retracted paper is classified `RETRACTED_BLOCKED` (`exit_code=4`). Remove it from active citations unless conducting meta-scientific analysis of retractions, in which case explicit human approval with `--allow-retracted-as-subject` is required.
   - **Offline Hijacked Journal Guard (`HIJACKED_JOURNAL_SUSPECTED`):** Both `ri verify source` and `ri verify catalog` (including `--offline`) check source URLs against the curated built-in Retraction Watch Hijacked Journal Checker index plus an optional workspace-local `.research/cache/hijacked_journals.csv` overlay (with a legitimate-publisher domain safeguard). Matches emit an **advisory** `HIJACKED_JOURNAL_SUSPECTED` warning (never silently dropped) so the researcher audits the authentic publisher DOI/ISSN before relying on the source.
   - If a preprint has a detected peer-reviewed Version of Record (`vor_doi` warning), upgrade to the VoR and re-verify.

3. **Assign Honest Tiered Evidence Levels (ADR-009):**
   - `L1_FULLTEXT_SPAN`: Verified + full text ingested (JATS XML, OpenAlex TEI-XML, or local PDF) with anchor-verified spans.
   - `L2_ABSTRACT_ONLY`: Verified + abstract available (`full_text_read=False`); never cite deep methodological/numeric claims not stated in the abstract.
   - `L3_METADATA_CITED`: Verified real bibliographic source (paywalled article, printed book, legislation, pending YÖK thesis) with explicit user attestation (`span_verified=False`); never present as read full text.

4. **Verify Full Catalog & Gate `CG2_SOURCES_VERIFIED`:**
   ```powershell
   ri verify catalog --strict --json
   ri check gates --gate CG2_SOURCES_VERIFIED --json
   ```

5. **Monitor Post-Verification Deltas & 5-Hop Impact (`ri check living-watch`):**
   Compare `sources/catalog.json` against the PII-free baseline `state/living_watch_snapshot.json` (zero network by default with `--offline`, or live read-only registry re-check + fresh Retraction Watch download with `--online`):
   ```powershell
   ri check living-watch --sync-retractions --strict --json
   ri check living-watch --offline --all-flagged --report-md outputs/living-watch.md --json
   ri check living-watch --online --sync-retractions --report-md outputs/living-watch.md --strict --json
   ```
   - **Delta Classification & Exit Policy:** `RETRACTED_NEW` / `RETRACTED_UNRESOLVED` fail closed immediately (`exit_code=4` unless `allow_retracted_as_subject`); `EOC_NEW` (expression of concern) and `VOR_PUBLISHED` (preprint superseded by published VoR) emit warnings by default and fail closed (`exit_code=4`) under `--strict`; `CORRECTION_NEW` flags numeric claims for re-verification; `--all-flagged` traces all persisting flagged records.
   - **Deterministic 5-Hop Impact Trace:** Pinpoints downstream blast radius across `sources/catalog.json` -> `knowledge/evidence.jsonl` -> `knowledge/claims.jsonl` (`CLAIM_COLLAPSED`, `CLAIM_DEGRADED`, `CLAIM_REVERIFY_NUMBERS`) -> `knowledge/synthesis_graph.json` (affected edges, gaps, themes) -> `outputs/**/*.md` (exact section heading and 1-based line numbers).
   - Export formatted bibliography only after `CG2` and `living-watch` pass (`ri export bib --json`, `ri export csl --json`), then hand verified sources off to **`extract-paper-evidence`**.

## Fail-Closed Guardrails

- **Exit code 4 (`GATE_BLOCKED`)** on any `RETRACTED_BLOCKED`, `UNVERIFIED_BLOCKED`, or unresolved `RETRACTED_NEW` record blocks `CG2_SOURCES_VERIFIED` and submission. Do not bypass or downgrade blocks.
- **Audit Every `HIJACKED_JOURNAL_SUSPECTED` Warning:** Verify the official journal ISSN/publisher domain and replace cloned-site URLs before extraction or citation.
- **Never** label a migrated or abstract-only record as `L1_FULLTEXT_SPAN`; `L1` requires ingested full text with verified span anchors.
- **Never** log or leak `OPENALEX_API_KEY` or author/notice PII into `state/living_watch_snapshot.json`, catalog files, caches, or chat summaries.

## Progressive Disclosure

Read `references/evidence-tiers.md` for the complete `L1`/`L2`/`L3` + blocked tier contract, offline Hijacked Journal Guard rules, `living-watch` delta & 5-hop impact matrix, Preprint-to-VoR upgrade rules, user attestation rules, and transient vs. conflict error handling.
