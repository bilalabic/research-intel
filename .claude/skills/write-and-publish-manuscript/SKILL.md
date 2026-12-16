---
name: write-and-publish-manuscript
description: Import existing drafts (`ri ingest draft`), write or revise bilingual (`tr|en`) academic prose, lint writing style (`ri check writing`), format CSL-JSON/BibTeX/APA/TÜBİTAK citations (`ri export bib|csl`), build editable academic tables and DOCX/PDF deliverables (`ri export docx|pdf`), and visually inspect rendered PDF pages. Use when polishing academic prose, revising an existing draft, creating Word tables, or exporting DOCX/PDF manuscripts.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.0.0"
  gates: "CG4_CLAIMS_AUDITED,CG5_PACK_VALIDATED"
---

# Write, Revise, and Publish Academic Manuscripts

Draft, revise, lint, format citations/tables, and publish clean DOCX and PDF deliverables in either Turkish (`locale: "tr"`) or English (`locale: "en"`) without altering factual claims or introducing unsupported text.

## When to Use

- Importing an existing manuscript or proposal draft (`.docx`, `.pdf`, `.md`) for iterative revision (`ri ingest draft`).
- Polishing academic Turkish or English register, removing hype/vagueness, and running language-parameterized `ri check writing`.
- Generating verified bibliographies (`ri export bib`, `ri export csl`) and editable OOXML tables/documents (`ri export docx`).
- Rendering PDF (`ri export pdf`) via single-pass Word COM or LibreOffice fallback and checking PDF layout quality (`ri check report`).

## Step-by-Step Procedure

1. **Check Locale, Catalog, and Claims First:**
   ```powershell
   uv run ri status --json
   uv run ri config show --json
   ```
   Load the matching language style reference (`references/style-tr.md` for `locale: "tr"`, `references/style-en.md` for `locale: "en"`).
2. **If Revising an Existing Draft, Import & Preserve Author Voice:**
   ```powershell
   uv run ri ingest draft <existing_file> --out outputs/drafts/imported.md --json
   ```
   - Never overwrite the original draft blindly; keep a read-only copy and build a prioritized revision plan (critical scientific/evidence gaps first, formatting/prose polish last).
   - Preserve the research team's core argument and wording wherever accurate; do not silently rewrite verified numbers or citations.
3. **Draft / Edit with Strict Evidence Grounding:**
   - Cite ONLY verified sources in `sources/catalog.json` (never `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED`).
   - Keep **planned goals** (future tense) strictly distinct from **measured results** (past tense) and never hide study limitations.
   - Maintain neutral `RI Body` / `RI Caption` / `RI Reference` DOCX styling and editable Word tables (caption above table, `SEQ` numbering, repeating header rows, non-splitting rows, right-aligned numbers, locale decimal formatting).
4. **Lint Academic Writing & Export Verified Bibliography:**
   ```powershell
   uv run ri check writing <manuscript.md> --lang <tr|en> --strict --json
   uv run ri export bib --out sources/library.bib --json
   uv run ri export csl --out sources/catalog.csl.json --json
   ```
   Resolve every style/hype/hedge warning without distorting scientific accuracy.
5. **Render Editable DOCX & PDF and Run Structural Audit:**
   ```powershell
   uv run ri export docx <manuscript.md> outputs/final/<manuscript>.docx --json
   uv run ri export pdf outputs/final/<manuscript>.docx outputs/final/<manuscript>.pdf --json
   uv run ri check report outputs/final/<manuscript>.docx --json
   ```
   Always visually inspect rendered PDF pages (or page counts/margins/orphaned headings) before delivery, and hand off to **`audit-and-review-research`** for final gate validation.

## Fail-Closed Guardrails

- **Content Integrity:** Prose polishing (`ri check writing`) MUST NOT invent facts, change statistical values, drop citations, or add unverified references.
- **Template Preservation:** When exporting into an official institutional template (e.g., TÜBİTAK T07 via `tubitak-2209a-prepare-final-report`), never break official cover pages, signature tables, or required heading structures.
- **No Unresolved Placeholders:** `TBD`, `TODO`, `XXX`, or `[[...]]` tokens block final release (`ri check report` / `ri check consistency`).

## Progressive Disclosure

- Turkish academic register & reviewer pitfalls: `references/style-tr.md`
- English academic register & IMRaD standards: `references/style-en.md`
- OOXML table rules, DOCX styles, and Word COM / LibreOffice PDF export: `references/docx-pdf-rules.md`
