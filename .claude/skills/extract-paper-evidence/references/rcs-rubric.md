# PaperQA2 RCS Evidence Extraction Rubric & Anchor Guide

## Contextual Evidence Extraction Principles (RCS)

1. **Atomicity:** Split distinct empirical findings, methodological parameters, and limitations into focused `EvidenceUnit` entries rather than dumping a multi-page summary into one blob.
2. **Relevance Scoring (1–10):** Rate each extracted unit against the workspace's active research questions so synthesis prioritizes high-signal primary evidence over tangential background citations.
3. **Verbatim Fidelity:** Copy quotes verbatim from the ingested `CanonicalDocument` text (preserving exact decimal separators, units, confidence intervals, sample sizes, and hedging qualifiers like "associated with" vs. "caused").
4. **Mandatory Limitations Capture:** Always capture the authors' stated limitations (sample bias, single-center design, small `N`, missing control, short follow-up, domain shift) alongside positive findings so downstream claims cannot overreach.

## Minimum Structured Fields per `EvidenceUnit`

| Field | Guidance |
| :--- | :--- |
| `evidence_id` | Deterministic kebab/snake ID (e.g., `ev_smith2024_01`) |
| `source_id` | Verified ID present in `sources/catalog.json` |
| `evidence_tier` | `L1_FULLTEXT_SPAN` (full text + anchored span) or `L2_ABSTRACT_ONLY` (`full_text_read=False`) |
| `claim_summary` / `finding` | Concise factual statement without extrapolating beyond the source |
| `verbatim_quote` | Exact substring from ingested document (for `L1`) or verified abstract (for `L2`) |
| `source_span` | `page_no`, `charspan: [start, end]`, `doc_sha256`, `anchor_verified: true` (or JATS `xpath`) |
| `study_metadata` | Study design, sample size `N`, population/dataset, key metric + effect size/CI |
| `limitations_excerpt` | Direct author limitation note or explicit `"not reported in source"` |

## Handling Anchor Mismatches & Low-Density PDFs

- **Line-break / hyphenation mismatch:** Copy the quote from the normalized page text produced by `ri ingest pdf --out ...` so `charspan` matches deterministically (`anchor_verified=True`).
- **Tables in PDFs:** Inspect the `tables` array extracted by `pdfplumber` in the ingested JSON; reference the exact table number and page number.
- **Scanned / Image-Only PDF (`low_text_density_warning=True`):** Do not hallucinate unreadable OCR text. Mark the limitation in `logs/open-questions.md` and keep the source at `L2_ABSTRACT_ONLY` or `L3_METADATA_CITED` until a clean text PDF or JATS XML is obtained.

## Parallel Worker Blackboard Protocol (<= 10-Line Handoff)

When reading 5+ papers in parallel:
- Each reader writes ONLY to `.research/tmp/worker_<source_id>.json`.
- Each reader returns at most 10 lines to the lead agent: file path, `source_id`, `evidence_tier`, count of extracted units, anchor verification status, and any blocker (e.g., scanned PDF).
- Lead agent validates and commits deterministically via `uv run ri evidence add --input <file> --json`.
