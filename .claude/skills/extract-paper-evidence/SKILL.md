---
name: extract-paper-evidence
description: Ingest verified academic full texts (JATS XML or local PDF via MIT-clean `pypdfium2` + `pdfplumber`) and extract structured, span-anchored `EvidenceUnit` records into `knowledge/evidence.jsonl` using PaperQA2 RCS discipline. Use when reading a verified paper, extracting aims/methods/sample/findings/limitations, or verifying quote anchors (`CG3_EVIDENCE_LINKED`).
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.0.0"
  gates: "CG3_EVIDENCE_LINKED"
---

# Extract Paper Evidence (Ingestion & RCS Anchoring)

Convert verified full-text sources into canonical, span-anchored `EvidenceUnit` records stored in `knowledge/evidence.jsonl` (replacing legacy binary Excel matrices as the source of truth).

## When to Use

- Ingesting a verified Europe PMC/PMC JATS XML file (`ri ingest jats`) or local PDF (`ri ingest pdf`).
- Extracting structured study facts (objective, method, sample, key quantitative/qualitative findings, and explicit limitations) with exact verbatim quotes.
- Verifying `SourceSpan` anchors (`page_no`, `charspan`, `doc_sha256`, or JATS `xpath`) and passing `CG3_EVIDENCE_LINKED`.

## Step-by-Step Procedure

1. **Confirm Source Verification (`CG2`) First:**
   Ensure the target `source_id` exists in `sources/catalog.json` and is NOT `RETRACTED_BLOCKED` or `UNVERIFIED_BLOCKED` (adding evidence for blocked/unknown sources fails closed).
2. **Ingest Full Text via MIT-Clean Layer 1 Parsers:**
   - **Tier 0 (Preferred when open JATS XML exists):**
     ```powershell
     uv run ri ingest jats <path/to/article.xml> --source-id <source_id> --json
     ```
   - **Tier 1 (Local PDF in `sources/pdfs/` via `pypdfium2` + `pdfplumber`):**
     ```powershell
     uv run ri ingest pdf sources/pdfs/<file>.pdf --source-id <source_id> --out .research/tmp/<source_id>.doc.json --json
     ```
   - Inspect `low_text_density_warning`: if a PDF is a scanned image without selectable text, flag it honestly rather than guessing unreadable text.
3. **Extract Evidence Units with RCS Discipline (Contextual Summarization):**
   Read the ingested sections/pages (never invent content from the title/abstract alone) and draft one or more atomic `EvidenceUnit` JSON objects into `.research/tmp/evidence_<source_id>.json` covering:
   - `source_id` and honest `evidence_tier` (`L1_FULLTEXT_SPAN` if full text ingested and quote anchored; `L2_ABSTRACT_ONLY` if only verified abstract read).
   - Structured extraction fields: aim, method/design, sample/dataset, key result (exact numbers/units/CIs as printed), and explicit **limitations** reported by the authors.
   - Verbatim `quote` and surrounding context so `ri evidence add` anchors `page_no`, `charspan`, and `doc_sha256` (`anchor_verified=True` for `L1`).
4. **Persist Deterministically via `--input` (PowerShell 5.1 Safe):**
   ```powershell
   uv run ri evidence add --input .research/tmp/evidence_<source_id>.json --json
   ```
   For parallel multi-paper reading (Effort Scaling Tier 2–3), have each worker write its JSON payload to `.research/tmp/worker_<id>.json` and return <=10 summary lines; the lead agent merges deterministically with `ri evidence add`.
5. **Verify Gate `CG3_EVIDENCE_LINKED` & Optional Matrix View:**
   ```powershell
   uv run ri check gates --gate CG3_EVIDENCE_LINKED --json
   uv run ri evidence list --json
   ```
   If the researcher/advisor wants a spreadsheet view, generate a one-way derived export:
   `uv run ri export table --format xlsx --json`.

## Fail-Closed Guardrails

- **Never** fabricate verbatim quotes or alter numbers/units from the source document.
- **Never** mark an `L2_ABSTRACT_ONLY` or `L3_METADATA_CITED` extraction as `L1_FULLTEXT_SPAN`.
- **Never** omit author-stated limitations; `audit-and-review-research` checks limitations explicitly during Layer B entailment.
- Do not edit binary `.xlsx` exports as primary data; `knowledge/evidence.jsonl` is the single canonical store.

## Progressive Disclosure

Read `references/rcs-rubric.md` for the PaperQA2-inspired RCS scoring rubric, required `EvidenceUnit` fields, verbatim anchor troubleshooting, and multi-worker blackboard handoff format.
