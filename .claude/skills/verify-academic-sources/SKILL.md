---
name: verify-academic-sources
description: Deterministically verify source existence, bibliographic metadata, Retraction Watch status, Preprint-to-VoR upgrades, and honest Tiered Evidence levels (L1_FULLTEXT_SPAN, L2_ABSTRACT_ONLY, L3_METADATA_CITED) via Layer A CLI (`ri verify source`, `ri verify catalog`, `ri verify retractions`). Use before adding any reference to a catalog, matrix, or manuscript, or when checking whether a DOI/citation is real.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.0.0"
  gates: "CG2_SOURCES_VERIFIED"
---

# Verify Academic Sources (Layer A Fail-Closed)

Verify every candidate citation deterministically against multi-source registries and offline retraction data before it can enter evidence extraction, synthesis, or manuscripts. Eliminate fabricated (hallucinated) citations and retracted works fail-closed.

## When to Use

- Before accepting any newly discovered or user-pasted citation into `sources/catalog.json`.
- After `ri discover search`, `ri discover snowball`, `ri discover import`, or `ri migrate-legacy`.
- Whenever checking if a DOI resolves, if a preprint has a peer-reviewed Version of Record (VoR), or if a paper was retracted.
- Before advancing past `CG2_SOURCES_VERIFIED`.

## Step-by-Step Procedure

1. **Verify individual candidate sources:**
   ```powershell
   uv run ri verify source --doi "10.xxxx/xxxxx" --save src_id --json
   uv run ri verify source --title "<exact title>" --save src_id --json
   ```
   - Layer A reconciles title, authors, year, venue, and DOI across Crossref, OpenAlex, Europe PMC, and `doi.org`.
   - True HTTP `404` / unresolved DOI is flagged as `UNVERIFIED_BLOCKED` (`exit_code=4`).
   - Transient network/timeout/`429` errors return `TRANSIENT_ERROR` (`exit_code=3`) — **never** misclassified as metadata conflict or silently passed.
2. **Check Retraction Watch & Preprint-to-VoR status:**
   ```powershell
   uv run ri verify retractions --json
   ```
   - Checks offline Retraction Watch CSV cache (`.research/cache/retraction_watch.csv`) plus Crossref `update-to` and OpenAlex `is_retracted`.
   - Any retracted paper is classified `RETRACTED_BLOCKED` (`exit_code=4`). Remove it from active citations unless conducting meta-scientific analysis of retractions, in which case explicit human approval with `--allow-retracted-as-subject` is required.
   - If a preprint has a detected peer-reviewed Version of Record (`vor_doi` warning), prefer upgrading to the VoR and re-verifying.
3. **Assign Honest Tiered Evidence Levels (ADR-009):**
   - `L1_FULLTEXT_SPAN`: Verified + full text ingested (JATS XML or local PDF) with anchor-verified spans.
   - `L2_ABSTRACT_ONLY`: Verified + abstract available (`full_text_read=False`); never cite deep methodological/numeric claims not stated in the abstract.
   - `L3_METADATA_CITED`: Verified real bibliographic source (paywalled article, printed book, legislation, pending YÖK thesis) with explicit user attestation (`span_verified=False`); never present as read full text.
4. **Verify Full Catalog, Gate `CG2_SOURCES_VERIFIED` & Hand Off:**
   ```powershell
   uv run ri verify catalog --strict --json
   uv run ri check gates --gate CG2_SOURCES_VERIFIED --json
   ```
   Export formatted bibliography only after `CG2` passes (`ri export bib --json`, `ri export csl --json`), and hand verified sources off to **`extract-paper-evidence`** for full-text ingestion and PaperQA2 RCS extraction.

## Fail-Closed Guardrails

- **Exit code 4 (`GATE_BLOCKED`)** on any `RETRACTED_BLOCKED` or `UNVERIFIED_BLOCKED` record blocks `CG2_SOURCES_VERIFIED`. Do not bypass or downgrade blocks.
- **Never** label a migrated or abstract-only record as `L1_FULLTEXT_SPAN`; `L1` requires ingested full text with verified span anchors.
- **Never** log or leak `OPENALEX_API_KEY` or other secrets into catalog files, caches, or chat summaries.

## Progressive Disclosure

Read `references/evidence-tiers.md` for the complete `L1`/`L2`/`L3` + blocked tier contract, Preprint-to-VoR upgrade rules, user attestation rules for books/paywalled works, and transient vs. conflict error handling.
