---
name: discover-academic-sources
description: Build a bilingual STORM multi-perspective and OpenScholar 2nd-round gap search via `ri discover` (OpenAlex TEI-XML, Crossref, Europe PMC, arXiv, OpenCitations v2 CC0 snowball, BibTeX/RIS) and `ri tr-discover` (TR Dizin, DergiPark, YÖK HITL, Harman, S2). Use when searching or proving literature gaps.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.3.0"
  gates: "CG2_SOURCES_VERIFIED"
---

# Discover Academic Sources

Combine **Host-Agent STORM Multi-Perspective Query Expansion** and **OpenScholar Iterative Gap Search** with deterministic Layer 0 `ri discover` and `ri tr-discover` CLIs (Zero-Key Day-1 compatible, DNS-pinning `PinnedPublicTransport`, ETag/304 + 1h negative-cache + bounded LRU HTTP cache, zero raw shell scrapers, zero LLM-invented citations).

## When to Use

- Starting a literature search from `RESEARCH_PLAN.md` research questions or hypotheses (`tr` and/or `en`).
- Expanding coverage across competing viewpoints (methodology skeptics, counter-evidence, Turkish/local context) instead of one narrow keyword query.
- Running Round 2 OpenScholar gap searches after inspecting initial verified hits.
- Performing forward/backward citation snowballing (OpenAlex + zero-key **OpenCitations Index v2 CC0** fallback) or importing Turkish/paywalled records (TR Dizin, DergiPark, YÖK Tez, Harman, Semantic Scholar batch).

## Step-by-Step Procedure

1. **STORM Multi-Perspective Query Expansion (3–5 Competing Lenses):**
   Before running any CLI call, decompose the research question from **3 to 5 distinct analytical perspectives** so confirmation bias does not narrow the corpus:
   - **Lens 1 — Domain Specialist:** Core construct, intervention/mechanism, canonical benchmark tasks, and controlled vocabulary (MeSH / IEEE / ACM / TR Dizin subject terms).
   - **Lens 2 — Methodology Skeptic:** Measurement validity, instrument reliability, baseline/control standards, statistical power, and known methodological confounders.
   - **Lens 3 — Counter-Evidence Hunter:** Null results, replication failures, negative transfer, edge cases, adverse effects, and critiques of dominant methods.
   - **Lens 4 — TR / Local Context (`locale: "tr"` or regional transfer):** Turkish terminology equivalents (non-literal idioms — see bilingual synonym tables in `references/search-databases.md`), national datasets, TR Dizin/DergiPark journals, and YÖK theses.
   - **Lens 5 *(optional)* — Adjacent / Transfer Domain:** Parallel methods or policy/regulatory frameworks solving the same structural problem in a neighboring field.
   Log the perspective queries, inclusion/exclusion rules (date window, study types, language), and bilingual synonyms in `logs/decisions.md`.

2. **Execute Round 1 Deterministic Discovery (`ri discover` + `ri tr-discover`):**
   - **International Zero-Key Day-1 search** (Crossref Polite, Europe PMC, arXiv, graceful OpenAlex with selective field projection, `has_content.grobid_xml` TEI-XML metadata, and `estimate_openalex_query_cost` budget discipline):
     ```powershell
     ri discover search "<query>" --providers openalex,crossref,europe_pmc,arxiv --limit 25 --save --json
     ```
     For structured queries on Windows PowerShell 5.1, pass UTF-8 JSON via `--input .research/tmp/search_round1.json` (never inline shell JSON).
   - **Turkish ecosystem & Semantic Scholar (`ri tr-discover`)** when `locale: "tr"` or regional evidence applies:
     ```powershell
     ri tr-discover trdizin "<turkish query>" --limit 20 --save --json
     ri tr-discover dergipark-oai --base-url "<journal_oai_url>" --from-date 2021-01-01 --save --json
     ri tr-discover harman-oai --base-url "<repo_oai_url>" --from-date 2021-01-01 --save --json
     ri tr-discover yok-plan "<thesis topic>" --year-from 2019 --out .research/tmp/yok_plan.md --json
     ```
     For offline portal exports or manual YÖK theses, ingest deterministically via `ri tr-discover trdizin-import --input <file.csv|xlsx> --save --json`, `ri tr-discover yok-import --input <meta.json> --save --json`, or `ri discover import --input <file.bib|ris> --json`. Use `ri tr-discover s2-batch --input .research/tmp/s2_ids.json --save --json` for Semantic Scholar batch enrichment when `S2_API_KEY` is configured.
   - **HTTP Cache Hygiene & Optional Parallel Role Delegation (`lit-scout`):** All providers share DNS-pinning `PinnedPublicTransport` and ETag/304 conditional refresh + bounded LRU caching (`ri cache status --json`). For multi-lens bilingual discovery or large snowball runs, delegate perspective execution to the compiled **`lit-scout`** subagent role (operating strictly via `ri discover`, `ri tr-discover`, and `ri verify` CLIs with a <=10-line blackboard handoff).

3. **Run Citation Snowballing (OpenAlex + OpenCitations v2 CC0 Fallback) & Layer A Verification:**
   ```powershell
   ri verify catalog --json
   ri discover snowball <source_id> --direction both --limit 25 --save --json
   ```
   - Use `cited_by` (forward) for recent replications/critiques and `references` (backward) for foundational instruments/methods.
   - When OpenAlex is keyless or yields zero edges, `ri discover snowball` automatically falls back to **OpenCitations Index v2 (CC0)** (`OPENCITATIONS_FALLBACK_USED`) with zero API keys.
   - Note OpenAlex works reporting `has_content.grobid_xml` for hosted **GROBID TEI-XML** full-text parsing during extraction, and re-run `ri verify catalog --json` after snowballing.

4. **Execute OpenScholar 2nd-Round Iterative Gap Search:**
   Inspect the verified Round 1 catalog titles, abstracts, years, and methods as a critical reader, then explicitly list **missing corpus slices**:
   - *Missing counter-evidence?* -> Run a targeted Lens 3 query (`"null result"`, `"replication"`, `"limitations"`, `"olumsuz"`, `"eleştiri"`).
   - *Missing methodological standard or baseline?* -> Run a targeted Lens 2 query for psychometric validation, benchmark baselines, or diagnostic metrics.
   - *Missing recent post-2023 or Turkish/local studies?* -> Run targeted `ri tr-discover` (`trdizin`, `harman-oai`, `yok-plan`) or `cited_by` snowball on the most-cited anchor paper.
   - *Preprint with `VOR_AVAILABLE` or `HIJACKED_JOURNAL_SUSPECTED` alert?* -> Reconcile the peer-reviewed Version of Record and audit cloned-journal alerts during `verify-academic-sources`.
   Execute Round 2 queries via `ri discover search` / `ri tr-discover`, log the Round 2 rationale in `logs/decisions.md`, and run `ri verify catalog --json`.

5. **Apply the Stopping Rule ("Smallest Set That Closes the Topic"):**
   - Stop expanding once Round 2 yields mostly already-seen anchor papers, every STORM lens (especially counter-evidence and TR/local context) has verified coverage, and the research gap is defensibly proved.
   - Hand off all verified candidates (`CG2_SOURCES_VERIFIED`) to **`verify-academic-sources`** (if any conflicts/attestations/hijacked-journal alerts remain) or **`extract-paper-evidence`**.

## Fail-Closed Guardrails

- **Never** invent or recall bibliographic records, DOIs, or author lists from model memory; every candidate MUST come from `ri discover`, `ri tr-discover`, or an explicit user-supplied file.
- **Never** run ad-hoc shell HTTP scrapers or attempt to bypass CAPTCHAs (especially on YÖK Tez or TR Dizin); use `ri discover` / `ri tr-discover` so `PinnedPublicTransport`, ETag/LRU caching, >=2s pacing, 403/429 circuit breakers, secret redaction, and `logs/provenance.jsonl` logging remain intact.
- **Never** cite a discovered candidate before `verify-academic-sources` reconciles it and passes retraction checks (`CG2_SOURCES_VERIFIED`, `exit_code == 0`).

## Progressive Disclosure

Read `references/search-databases.md` for the STORM perspective worksheet, bilingual TR↔EN synonym tables, OpenScholar Round-2 gap checklist, provider capabilities (incl. OpenCitations v2 CC0, OpenAlex GROBID TEI-XML & cost estimator, ETag/LRU cache), and Turkish database HITL workflows.
