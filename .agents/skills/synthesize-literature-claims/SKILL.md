---
name: synthesize-literature-claims
description: Query canonical `knowledge/evidence.jsonl` via Turkish-folded in-memory search (`ri search`, `ri evidence query`), synthesize themes/contradictions/research gaps across multiple verified papers using OpenScholar self-feedback discipline, and register atomic evidence-linked claims (`ri claim add`). Use when writing a literature synthesis, mapping prior-work gaps, or linking claims to verified evidence.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.0.0"
  gates: "CG3_EVIDENCE_LINKED,CG4_CLAIMS_AUDITED"
---

# Synthesize Literature and Register Evidence-Linked Claims

Synthesize multiple verified `EvidenceUnit` entries by theme, methodology, convergence, and contradiction — and encode every substantive factual claim as an atomic, evidence-linked `ClaimRecord` in `knowledge/claims.jsonl` ready for Layer B entailment auditing.

## When to Use

- Comparing 3+ verified studies from `knowledge/evidence.jsonl` to articulate the exact research gap and study positioning.
- Querying the workspace knowledge store with Turkish `İ/i/I/ı`-safe search (`ri search`, `ri evidence query`).
- Creating atomic `ClaimRecord` entries (`ri claim add --input <file.json>`) with zero orphan claims.
- Preparing thematic synthesis notes in `knowledge/synthesis/` prior to drafting Introduction / Related Work sections.

## Step-by-Step Procedure

1. **Query the Canonical Knowledge Store (No Spreadsheet Parsing):**
   ```powershell
   uv run ri search "<theme or keyword>" --json
   uv run ri evidence query "<method or variable>" --json
   uv run ri evidence list --json
   ```
   Verify every evidence unit's `evidence_tier` (`L1_FULLTEXT_SPAN`, `L2_ABSTRACT_ONLY`, `L3_METADATA_CITED`) before building comparisons.
2. **Cluster by Theme, Method, and Evidence Strength (Not Paper-by-Paper Summaries):**
   - Group findings across studies into coherent thematic axes (e.g., measurement approaches, sample populations, benchmark performance, failure modes, contextual gaps).
   - Explicitly surface **agreements**, **contradictions**, and **methodological boundary conditions** (sample size, setting, population differences).
   - State the **research gap** strictly from what verified sources leave untested — never use generic filler like *"not enough studies exist"* without citing the exact scope boundary.
3. **Register Atomic Claims Linked to Verified Evidence (`knowledge/claims.jsonl`):**
   Write a UTF-8 JSON payload to `.research/tmp/claims_batch.json` where every `ClaimRecord`:
   - States one clear, falsifiable proposition in neutral academic phrasing calibrated to the underlying `evidence_tier`.
   - Lists one or more existing `evidence_id` links (`evidence_links` non-empty — orphan claims are rejected fail-closed!).
   - Respects tier ceilings: `L2_ABSTRACT_ONLY` supports only abstract-level claims; `L3_METADATA_CITED` supports bibliographic attribution only, never full-text findings.
   Commit deterministically:
   ```powershell
   uv run ri claim add --input .research/tmp/claims_batch.json --json
   uv run ri claim list --unverified --json
   ```
4. **Run One OpenScholar Self-Feedback Pass:**
   Review the draft synthesis in `knowledge/synthesis/<topic>.md` against three checks:
   - *Coverage:* Are counter-evidence and author limitations represented fairly?
   - *Calibration:* Do verbs match study design (observational = *associated with / ilişkili*; experimental = *reduced / azalttı*)?
   - *Attribution:* Does every citation exist in `sources/catalog.json` and trace to `knowledge/claims.jsonl`?
5. **Hand Off to Layer B Entailment (`audit-and-review-research`):**
   All newly registered claims stay `unverified` for entailment until `ri audit prepare-entailment` and `ri audit record-entailment` run in an isolated verification pass (`CG4_CLAIMS_AUDITED`).

## Fail-Closed Guardrails

- **Zero orphan claims:** Never include a factual literature claim in a synthesis note without a backing `evidence_id` in `knowledge/claims.jsonl`.
- **Zero overreach from `L2`/`L3`:** Never extrapolate methodological details or causal effects from abstract-only (`L2`) or metadata-only (`L3`) records.
- **No "first/unique" exaggeration:** Replace *"world's first"* with bounded phrasing (*"within the reviewed corpus (N=...)"* / *"incelenen literatür kapsamında"*).

## Progressive Disclosure

Read `references/synthesis-patterns.md` for thematic comparison templates, gap-argument structures (both Turkish and English), and OpenScholar self-feedback criteria.
