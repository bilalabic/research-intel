---
name: write-and-publish-manuscript
description: Import existing drafts (`ri ingest draft`), write or revise bilingual (`tr|en`) academic prose using fast `ri check writing` regex lint as a mechanical floor paired with Host-Agent Semantic Manuscript Critique (correlation-vs-causation, spin/overclaim, method-to-result alignment, limitations, venue tone), format verified citations (`ri export bib|csl`), build editable academic tables and DOCX/PDF deliverables (`ri export docx|pdf`), and visually inspect rendered pages. Use when polishing prose, revising drafts, creating Word tables, or exporting manuscripts.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.0.0"
  gates: "CG4_CLAIMS_AUDITED,CG5_PACK_VALIDATED"
---

# Write, Revise, and Publish Academic Manuscripts

Draft, revise, critique, format citations/tables, and publish clean DOCX and PDF deliverables in Turkish (`locale: "tr"`) or English (`locale: "en"`) without altering verified facts or smuggling unsupported claims into prose.

## When to Use

- Importing an existing manuscript or proposal draft (`.docx`, `.pdf`, `.md`) for structured, voice-preserving revision (`ri ingest draft`).
- Running the 2-tier writing quality pass: fast mechanical regex floor (`ri check writing`) PLUS deep Host-Agent **Semantic Manuscript Critique**.
- Exporting verified bibliographies (`ri export bib`, `ri export csl`, `ri export citations`) and editable OOXML tables/documents (`ri export docx`).
- Rendering PDF (`ri export pdf`) via single-pass Word COM or LibreOffice fallback and auditing layout integrity (`ri check report`).
- Acts as the shared drafting/export engine delegated by domain pack skills (`journal-article-prepare-manuscript`, `thesis-prepare-dissertation`, `tubitak-2209a-prepare-proposal`, `tubitak-2209a-prepare-final-report`, `grant-proposal-prepare-application`, `literature-review-run-prisma`) for prose polish and DOCX/PDF production.

## Step-by-Step Procedure

1. **Check Locale, Catalog, and Claims First:**
   ```powershell
   uv run ri status --json
   uv run ri config show --json
   ```
   Load the matching language reference (`references/style-tr.md` for `locale: "tr"`, `references/style-en.md` for `locale: "en"`).

2. **If Revising an Existing Draft, Import & Preserve Author Voice:**
   ```powershell
   uv run ri ingest draft <existing_file> --out outputs/drafts/imported.md --json
   ```
   - Never overwrite the original file blindly; keep a read-only baseline copy and build a prioritized revision plan (critical scientific/evidence gaps first, style polish last).
   - Preserve the research team's core argument and voice wherever accurate; never silently alter verified numbers, CIs, or citations.

3. **Draft / Edit with Strict Evidence Grounding:**
   - Cite ONLY verified sources in `sources/catalog.json` (zero `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED`).
   - Keep **planned goals** (prospective future tense) strictly separate from **measured outcomes** (completed past tense) and preserve visible limitations.
   - Maintain neutral `RI Body` / `RI Caption` / `RI Reference` DOCX styling and editable Word tables (caption above table, `SEQ` numbering, repeating header rows, non-splitting rows, right-aligned numbers, locale decimals).

4. **Run Two-Tier Writing Quality Pass (Mechanical Floor + Semantic Manuscript Critique):**
   - **Tier 1 — Fast Mechanical Floor (`ri check writing`, regex lint ONLY):**
     ```powershell
     uv run ri check writing <manuscript.md> --lang <tr|en> --strict --json
     ```
     Treat `ri check writing` strictly as a **fast deterministic mechanical floor** (catching banned hype words, vague fillers, sentence-length outliers, and placeholder tokens). Passing regex lint does NOT prove scientific writing quality!
   - **Tier 2 — Host-Agent Semantic Manuscript Critique (Cognitive Pass):**
     Critically read the entire manuscript against `knowledge/claims.jsonl`, `knowledge/evidence.jsonl`, and `knowledge/synthesis_graph.json` across **five semantic failure modes** that regex lint cannot detect:
     1. **Correlation-vs-Causation Slip:** Observational, cross-sectional, or correlational findings worded causally (*"causes"*, *"improves"*, *"kanıtlamaktadır"*, *"yol açmaktadır"*).
     2. **Spin & Overclaim:** Highlighting post-hoc subgroups over null primary outcomes, extrapolating pilot/small-`N` results broadly, claiming *"first/novel"* without bounded corpus scope, or upgrading `L2_ABSTRACT_ONLY` / `L3_METADATA_CITED` citations into full-text claims.
     3. **Method-to-Result Gap:** Reporting metrics, subgroups, or statistical tests in Results that were never defined in Methods — or promising research questions/objectives in Introduction/Methods that disappear in Results/Discussion.
     4. **Missing or Buried Limitations:** Omitting sample bias, power/sample-size constraints, confounding threats, `L2`/`L3` source limits, or negative/null outcomes instead of presenting them plainly.
     5. **Journal / Jury Tone Calibration:** Matching register, precision, and tense discipline to the exact decision-maker (e.g., TÜBİTAK 2209-A panelist clarity vs. peer-reviewed IMRaD journal conciseness) without promotional fluff or defensive hedging.
     Log material semantic edits and re-run `ri check writing <manuscript.md> --strict --json` after every revision.

5. **Export Verified Bibliography, Editable DOCX & PDF, and Visually Inspect:**
   ```powershell
   uv run ri export bib --out sources/library.bib --json
   uv run ri export csl --out outputs/references.csl.json --json
   uv run ri export docx <manuscript.md> outputs/final/<manuscript>.docx --json
   uv run ri export pdf outputs/final/<manuscript>.docx outputs/final/<manuscript>.pdf --json
   uv run ri check report outputs/final/<manuscript>.docx --json
   ```
   Inspect rendered PDF page count, margins, table wrapping, and orphaned headings before handing off to **`audit-and-review-research`** for final gate verification and 3-persona adversarial peer review.

## Fail-Closed Guardrails

- **Content Integrity:** Neither regex lint fixes nor semantic rewrites may invent facts, alter statistical values, drop verified citations, or introduce unverified references.
- **Template Preservation:** When filling an official institutional template (e.g., TÜBİTAK T07 via `tubitak-2209a-prepare-final-report`), never break official cover tables, signature blocks, or required headings.
- **No Unresolved Placeholders:** Any `TBD`, `TODO`, `XXX`, or `[[...]]` token blocks release (`ri check report` / `ri check consistency`).

## Progressive Disclosure

- Turkish academic register & semantic critique pitfalls: `references/style-tr.md`
- English academic register, IMRaD cohesion & semantic critique pitfalls: `references/style-en.md`
- OOXML table rules, DOCX styles, and Word COM / LibreOffice PDF export: `references/docx-pdf-rules.md`
