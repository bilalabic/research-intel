---
name: discover-academic-sources
description: Build a reproducible bilingual search strategy and discover peer-reviewed academic sources using the Zero-Key Day-1 deterministic CLI (`ri discover search`, `ri discover snowball`, `ri discover import`) across OpenAlex, Crossref, Europe PMC, and arXiv, plus local BibTeX/RIS import for Turkish/paywalled records. Use when searching literature, expanding citations, or proving a research gap.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.0.0"
  gates: "CG2_SOURCES_VERIFIED"
---

# Discover Academic Sources

Design a transparent, reproducible literature search strategy and gather candidate academic works strictly through the deterministic `ri discover` CLI (Zero-Key Day-1 compatible — no raw shell HTTP scripts or LLM-invented citations).

## When to Use

- Starting a literature search from research questions or keywords (`tr` and/or `en`).
- Performing forward/backward citation snowballing around key anchor papers.
- Importing local metadata exports (BibTeX/RIS/JSON from YÖK National Thesis Center, DergiPark, TR Dizin, or library databases).
- Establishing the smallest sufficient source set that closes the research gap cleanly.

## Step-by-Step Procedure

1. **Formulate Multi-Perspective Queries (STORM-style):**
   - Decompose the research question into 2–4 concept blocks (population/domain, method/intervention, outcome/context).
   - Prepare both English and Turkish keyword sets (where `locale: "tr"` or regional literature is relevant), including synonyms and MeSH/domain controlled terms.
   - Define explicit inclusion/exclusion rules (date window, study types, peer-review preference, language) and log them in `logs/decisions.md`.
2. **Execute Zero-Key Day-1 Deterministic Discovery:**
   ```powershell
   uv run ri discover search "<query>" --providers openalex crossref europe_pmc arxiv --limit 25 --save --json
   ```
   - For complex queries on Windows PowerShell 5.1, pass UTF-8 JSON input via `--input .research/tmp/search_query.json`.
   - Zero-Key Day-1 guarantees Crossref Polite, Europe PMC, and arXiv run without API keys, and OpenAlex runs cleanly (using Bearer auth header automatically if `OPENALEX_API_KEY` is set in environment — never print or embed keys in URLs).
3. **Run Citation Snowballing on Key Anchor Papers:**
   ```powershell
   uv run ri discover snowball <source_id> --direction both --save --json
   ```
   Use `cited_by` (forward) to find recent developments/replications and `references` (backward) to trace foundational methods.
4. **Import Local / Regional / Paywalled Records (HITL):**
   For YÖK Thesis Center, DergiPark, TR Dizin, printed books, or publisher RIS/BibTeX exports:
   ```powershell
   uv run ri discover import --input .research/tmp/local_export.bib --json
   ```
   Imported records enter `sources/catalog.json` cleanly and await verification/attestation (`L3_METADATA_CITED` when no full text is ingested).
5. **Apply the Stopping Rule ("Smallest Set That Closes the Topic"):**
   - Stop expanding when new queries repeat already-seen anchor papers and no new methodological counter-evidence appears.
   - Hand off all saved candidates immediately to **`verify-academic-sources`** (`ri verify catalog --json`) before citing or synthesizing them.

## Fail-Closed Guardrails

- **Never** invent or recall bibliographic records from model memory; every candidate must come from `ri discover` or an explicit user-supplied file.
- **Never** run ad-hoc shell HTTP fetches to scrape academic APIs; use `ri discover` so disk caching, rate-limiting, secret redaction, and `logs/provenance.jsonl` logging are guaranteed.
- **Never** treat a discovered candidate as verified until `verify-academic-sources` reconciles it and passes retraction checks (`CG2_SOURCES_VERIFIED`).

## Progressive Disclosure

Read `references/search-databases.md` for provider capabilities, Zero-Key Day-1 pacing/budget notes, Turkish database import workflows (DergiPark, TR Dizin, YÖK Tez), and search-log documentation conventions.
