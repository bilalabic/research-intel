---
name: write-and-publish-manuscript
description: Import existing drafts (`ri ingest draft`), write or revise bilingual (`tr|en`) academic prose using Layer 0 provenance/statistical checks (`ri check writing`, `ri check claim-drift`, `ri check stats-integrity`, `ri audit prepare-citation-context` / `ri audit record-citation-context`) paired with `fast`-tier `semantic-auditor` triage and `deep`-tier Semantic Manuscript Critique, format verified citations (`ri export bib|csl`), and export DOCX/PDF deliverables (`ri export docx|pdf`).
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.1.1"
  gates: "CG4_CLAIMS_AUDITED,CG5_PACK_VALIDATED"
---

# Write, Revise, and Publish Academic Manuscripts

Draft, revise, critique, format citations/tables, and publish clean DOCX and PDF deliverables in Turkish (`locale: "tr"`) or English (`locale: "en"`) without altering verified facts, escalating modality, or smuggling unsupported claims into prose.

## When to Use

- Importing an existing manuscript or proposal draft (`.docx`, `.pdf`, `.md`) for structured, voice-preserving revision (`ri ingest draft`).
- Running the **3-Layer Writing & Provenance Quality Pass**: Layer 0 deterministic detectors (`ri check writing`, `ri check claim-drift`, `ri check stats-integrity`) + Layer 1 `fast`-tier `semantic-auditor` cross-validation (`claim-drift` triage & 4-class citation context audit) + Layer 2 `deep`-tier **Semantic Manuscript Critique**.
- Exporting verified bibliographies (`ri export bib`, `ri export csl`, `ri export citations`) and editable OOXML tables/documents (`ri export docx`, `ri export pdf`, `ri check report`).
- Shared drafting/export engine delegated by domain pack skills (`journal-article-prepare-manuscript`, `thesis-prepare-dissertation`, `tubitak-2209a-prepare-proposal`, `tubitak-2209a-prepare-final-report`, `grant-proposal-prepare-application`, `literature-review-run-prisma`).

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
   - Never overwrite the original file blindly; keep a read-only baseline copy and prioritize critical scientific/evidence gaps before stylistic polish.
   - Preserve the research team's core argument and voice wherever accurate; never silently alter verified numbers, CIs, or citations.

3. **Draft / Edit with Strict Evidence Grounding & Invisible Claim Anchors:**
   - Cite ONLY verified sources in `sources/catalog.json` (zero `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED`).
   - Bind empirical prose statements directly to verified `knowledge/claims.jsonl` records using invisible `<!-- clm:<claim_id> -->` HTML comments so downstream provenance checks match sentences deterministically at Tier-1 confidence (`1.0`).
   - Keep **planned goals** (prospective future tense) strictly separate from **measured outcomes** (completed past tense), preserve visible limitations, and maintain neutral `RI Body` / `RI Caption` / `RI Reference` DOCX styling and editable Word tables.

4. **Run Three-Layer Writing, Drift & Citation Quality Pass:**
   - **Layer 0a — Fast Mechanical Prose Floor (`ri check writing`, regex lint ONLY):**
     ```powershell
     uv run ri check writing <manuscript.md> --lang <tr|en> --strict --json
     ```
     Catches banned hype words, vague fillers, sentence-length outliers, and placeholder tokens. Passing regex lint is ONLY a mechanical floor — never sufficient on its own.
   - **Layer 0b + Layer 1 — Draft-vs-Claim Drift Detection & `fast`-Tier `semantic-auditor` Triage:**
     ```powershell
     uv run ri check claim-drift --docs <manuscript.md> --prepare-drift-packet --json
     ```
     - Hard `exit_code=4` blocks fire immediately on `CLAIM_NUMERIC_DRIFT` (altered values, sign flips, tightened p-values beyond half-ULP rounding) and `CLAIM_MODALITY_ESCALATION` (correlational claims worded causally) — fix those directly in prose.
     - For advisory warnings (`CLAIM_CAVEAT_DROPPED`, `TIER_OVERCLAIM_DRIFT`, `UNANCHORED_QUANTITATIVE_CLAIM`), delegate `.research/drift/<batch_id>.json` to an isolated **`fast`-tier `semantic-auditor` subagent** (`haiku` / `flash` / `low` reasoning effort) to triage each item into `CONFIRMED_DRIFT` (must revise prose), `ACCEPTABLE_PARAPHRASE`, or `NEEDS_HUMAN` (preventing rigid regex false-positives while catching real drift). Add an auditable `<!-- drift-ok: <reason> -->` waiver ONLY after `ACCEPTABLE_PARAPHRASE` verification, then confirm clean closure:
       ```powershell
       uv run ri check claim-drift --docs <manuscript.md> --strict --json
       ```
   - **Layer 0c + Layer 1 — 4-Class Citation Context Grounding (`semantic-auditor`):**
     ```powershell
     uv run ri audit prepare-citation-context --docs <manuscript.md> --json
     ```
     - Have the isolated `fast`-tier `semantic-auditor` label every `±1` sentence window in `.research/citation_context/<batch_id>.json` (`supporting` | `contrasting` | `method_borrowed` | `background`), write `.research/citation_context/<batch_id>.labels.json`, and commit:
       ```powershell
       uv run ri audit record-citation-context --input .research/citation_context/<batch_id>.labels.json --strict --json
       ```
     - Fix any `METHOD_BORROWED_WITHOUT_FULLTEXT` (reusing a protocol/scale from an `L2_ABSTRACT_ONLY` or `L3_METADATA_CITED` source without full text), `ONE_SIDED_SYNTHESIS`, or `CITATION_POLARITY_CONFLICT` (`exit_code=4` under `--strict`).
   - **Layer 0d — Empirical Statistical & Table Consistency (`ri check stats-integrity`):**
     For manuscripts reporting empirical statistics (`t`/`F`/`chi2`/`r`/`z`/`Q`, means/SDs) or Markdown tables:
     ```powershell
     uv run ri check stats-integrity --docs <manuscript.md> --strict --json
     ```
   - **Layer 2 — Host-Agent 5-Axis Semantic Manuscript Critique (`deep`-Tier Cognitive Pass):**
     Critically read the full manuscript against `knowledge/claims.jsonl`, `knowledge/evidence.jsonl`, and `knowledge/synthesis_graph.json` across five semantic failure modes:
     1. **Correlation-vs-Causation Slip:** Observational/correlational findings worded causally (*"causes"*, *"improves"*, *"kanıtlamaktadır"*, *"yol açmaktadır"*).
     2. **Spin & Overclaim:** Highlighting post-hoc subgroups over null primary outcomes, extrapolating small-`N` pilots, unbounded *"first/novel"* claims, or upgrading `L2`/`L3` citations into full-text claims.
     3. **Method-to-Result Gap:** Reporting metrics/tests in Results never defined in Methods, or dropping promised RQs/objectives in Results/Discussion.
     4. **Missing or Buried Limitations:** Omitting sample bias, power constraints, confounders, `L2`/`L3` bounds, or null outcomes.
     5. **Journal / Jury Tone Calibration:** Matching register, precision, and tense discipline to the target venue/panel without promotional fluff.
     Re-run `uv run ri check writing <manuscript.md> --strict --json` and `uv run ri check claim-drift --docs <manuscript.md> --strict --json` after material edits.

5. **Export Verified Bibliography, Editable DOCX & PDF, and Visually Inspect:**
   ```powershell
   uv run ri export bib --out sources/library.bib --json
   uv run ri export csl --out outputs/references.csl.json --json
   uv run ri export docx <manuscript.md> outputs/final/<manuscript>.docx --json
   uv run ri export pdf outputs/final/<manuscript>.docx outputs/final/<manuscript>.pdf --json
   uv run ri check report outputs/final/<manuscript>.docx --json
   ```
   Inspect rendered PDF page count, margins, table wrapping, and orphaned headings before handing off to **`audit-and-review-research`**.

## Fail-Closed Guardrails

- **Content & Waiver Integrity:** Neither lint fixes nor semantic rewrites may invent facts, alter statistical values, or attach `<!-- drift-ok: <reason> -->` waivers to genuine `CLAIM_NUMERIC_DRIFT` / `CLAIM_MODALITY_ESCALATION` errors.
- **Template Preservation:** Never break official cover tables, signature blocks, or required headings in institutional templates (e.g., TÜBİTAK T07).
- **No Unresolved Placeholders:** Any `TBD`, `TODO`, `XXX`, or `[[...]]` token blocks release (`ri check report` / `ri check consistency`).

## Progressive Disclosure

- Turkish academic register & semantic critique pitfalls: `references/style-tr.md`
- English academic register, IMRaD cohesion & semantic critique pitfalls: `references/style-en.md`
- OOXML table rules, DOCX styles, and Word COM / LibreOffice PDF export: `references/docx-pdf-rules.md`
