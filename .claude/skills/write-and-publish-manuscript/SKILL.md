---
name: write-and-publish-manuscript
description: Import drafts (`ri ingest draft`), write or revise bilingual (`tr|en`) academic prose with 3-layer checks (`ri check writing`, `claim-drift`, `stats-integrity`, `semantic-auditor` triage, `deep` Semantic Critique), format citations (`ri export bib|csl|ris`), and export DOCX, PDF, HTML5 dossier (`report-html`), Quarto (`quarto-bundle`), and Obsidian `.canvas`/`.base`.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.4.0"
  gates: "CG4_CLAIMS_AUDITED,CG5_PACK_VALIDATED"
---

# Write, Revise, and Publish Academic Manuscripts

Draft, revise, critique, format citations/tables, and publish clean DOCX, PDF, offline HTML5 Evidence Dossier, Quarto manuscript bundle, and Obsidian vault deliverables in Turkish (`locale: "tr"`) or English (`locale: "en"`) without altering verified facts, escalating modality, or smuggling unsupported claims into prose.

## When to Use

- Importing an existing manuscript or proposal draft (`.docx`, `.pdf`, `.md`) for structured, voice-preserving revision (`ri ingest draft`).
- Running the **3-Layer Writing & Provenance Quality Pass**: Layer 0 deterministic detectors (`ri check writing`, `ri check claim-drift`, `ri check stats-integrity`) + Layer 1 `fast`-tier `semantic-auditor` cross-validation (`claim-drift` triage & 4-class citation context audit) + Layer 2 `deep`-tier **Semantic Manuscript Critique**.
- Exporting verified bibliographies (`ri export bib`, `ri export csl`, `ri export ris`, `ri export citations`), editable OOXML/PDF documents (`ri export docx`, `ri export pdf`, `ri check report`), single-file interactive HTML5 dossiers (`ri export report-html`), reproducible Quarto bundles (`ri interop quarto-bundle`), and Obsidian vaults (`ri interop obsidian-export` with JSON Canvas 1.0 `.canvas` and Bases `.base`).
- Shared drafting/export engine delegated by domain pack skills (`journal-article-prepare-manuscript`, `thesis-prepare-dissertation`, `tubitak-2209a-prepare-proposal`, `tubitak-2209a-prepare-final-report`, `grant-proposal-prepare-application`, `literature-review-run-prisma`).

## Step-by-Step Procedure

1. **Check Locale, Catalog, and Claims First:**
   ```powershell
   ri status --json
   ri config show --json
   ```
   Load the matching language reference (`references/style-tr.md` for `locale: "tr"`, `references/style-en.md` for `locale: "en"`).

2. **If Revising an Existing Draft, Import & Preserve Author Voice:**
   ```powershell
   ri ingest draft <existing_file> --out outputs/drafts/imported.md --json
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
     ri check writing <manuscript.md> --lang <tr|en> --strict --json
     ```
     Catches banned hype words, vague fillers, sentence-length outliers, and placeholder tokens. Passing regex lint is ONLY a mechanical floor — never sufficient on its own.
   - **Layer 0b + Layer 1 — Draft-vs-Claim Drift Detection & `fast`-Tier `semantic-auditor` Triage:**
     ```powershell
     ri check claim-drift --docs <manuscript.md> --prepare-drift-packet --json
     ```
     - Hard `exit_code=4` blocks fire immediately on `CLAIM_NUMERIC_DRIFT` (altered values, sign flips, tightened p-values beyond half-ULP rounding) and `CLAIM_MODALITY_ESCALATION` (correlational claims worded causally) — fix those directly in prose.
     - For advisory warnings (`CLAIM_CAVEAT_DROPPED`, `TIER_OVERCLAIM_DRIFT`, `UNANCHORED_QUANTITATIVE_CLAIM`), delegate `.research/drift/<batch_id>.json` to an isolated **`fast`-tier `semantic-auditor` subagent** (per `AGENTS.md` canonical tier mapping) to triage each item into `CONFIRMED_DRIFT` (revise prose), `ACCEPTABLE_PARAPHRASE`, or `NEEDS_HUMAN`. Add an auditable `<!-- drift-ok: <reason> -->` waiver ONLY after `ACCEPTABLE_PARAPHRASE` verification, then confirm clean closure:
       ```powershell
       ri check claim-drift --docs <manuscript.md> --strict --json
       ```
   - **Layer 0c + Layer 1 — 4-Class Citation Context Grounding (`semantic-auditor`):**
     ```powershell
     ri audit prepare-citation-context --docs <manuscript.md> --json
     ```
     - Have the isolated `fast`-tier `semantic-auditor` label every `±1` sentence window in `.research/citation_context/<batch_id>.json` (`supporting` | `contrasting` | `method_borrowed` | `background`) into `.research/citation_context/<batch_id>.labels.json`, then commit sequentially from the lead coordinator:
       ```powershell
       ri audit record-citation-context --input .research/citation_context/<batch_id>.labels.json --strict --json
       ```
     - Fix any `METHOD_BORROWED_WITHOUT_FULLTEXT` (reusing a protocol/scale from an `L2_ABSTRACT_ONLY` or `L3_METADATA_CITED` source without full text), `ONE_SIDED_SYNTHESIS`, or `CITATION_POLARITY_CONFLICT` (`exit_code=4` under `--strict`).
   - **Layer 0d — Empirical Statistical & Table Consistency (`ri check stats-integrity`):**
     For manuscripts reporting empirical statistics (`t`/`F`/`chi2`/`r`/`z`/`Q`, means/SDs) or Markdown tables:
     ```powershell
     ri check stats-integrity --docs <manuscript.md> --strict --json
     ```
   - **Layer 2 — Host-Agent 5-Axis Semantic Manuscript Critique (`deep`-Tier Cognitive Pass):**
     Critically read the full manuscript against `knowledge/claims.jsonl`, `knowledge/evidence.jsonl`, and `knowledge/synthesis_graph.json` across five semantic failure modes:
     1. **Correlation-vs-Causation Slip:** Observational/correlational findings worded causally (*"causes"*, *"improves"*, *"kanıtlamaktadır"*, *"yol açmaktadır"*).
     2. **Spin & Overclaim:** Highlighting post-hoc subgroups over null primary outcomes, extrapolating small-`N` pilots, unbounded *"first/novel"* claims, or upgrading `L2`/`L3` citations into full-text claims.
     3. **Method-to-Result Gap:** Reporting metrics/tests in Results never defined in Methods, or dropping promised RQs/objectives in Results/Discussion.
     4. **Missing or Buried Limitations:** Omitting sample bias, power constraints, confounders, `L2`/`L3` bounds, or null outcomes.
     5. **Journal / Jury Tone Calibration:** Matching register, precision, and tense discipline to the target venue/panel without promotional fluff.
     Re-run `ri check writing <manuscript.md> --strict --json` and `ri check claim-drift --docs <manuscript.md> --strict --json` after material edits.

5. **Export Verified Bibliography, Editable DOCX/PDF, HTML5 Dossier & Reproducible Interop Bundles:**
   ```powershell
   ri export bib --out sources/library.bib --json
   ri export csl --out outputs/references.csl.json --json
   ri export ris --out outputs/references.ris --json
   ri export docx <manuscript.md> outputs/final/<manuscript>.docx --json
   ri export pdf outputs/final/<manuscript>.docx outputs/final/<manuscript>.pdf --json
   ri check report outputs/final/<manuscript>.docx --json
   ri export report-html --out outputs/evidence-dossier.html --locale auto --json
   ri interop quarto-bundle --out outputs/quarto-manuscript --style apa --json
   ri interop obsidian-export --out outputs/obsidian-vault --json
   ```
   - `ri export report-html` builds a self-contained offline interactive HTML5 Evidence Dossier (optional `--meta-input FILE` embeds meta-analysis charts/tables).
   - `ri export ris` emits standards-compliant `.ris` references (skipping blocked sources by default) for EndNote/Mendeley/Covidence/Rayyan.
   - `ri interop quarto-bundle` packages `_quarto.yml`, `index.qmd`, and `references.csl.json` (`--style apa|ieee|vancouver|tubitak`); `ri interop obsidian-export` emits linked vault notes plus JSON Canvas 1.0 `Synthesis-Graph.canvas` and Obsidian 1.9+ YAML Bases `Dashboard.base`.
   - Inspect rendered PDF page count, margins, table wrapping, and orphaned headings before handing off to **`audit-and-review-research`**.

## Fail-Closed Guardrails

- **Content & Waiver Integrity:** Neither lint fixes nor semantic rewrites may invent facts, alter statistical values, or attach `<!-- drift-ok: <reason> -->` waivers to genuine `CLAIM_NUMERIC_DRIFT` / `CLAIM_MODALITY_ESCALATION` errors.
- **Template Preservation:** Never break official cover tables, signature blocks, or required headings in institutional templates (e.g., TÜBİTAK T07).
- **No Unresolved Placeholders:** Any `TBD`, `TODO`, `XXX`, or `[[...]]` token blocks release (`ri check report` / `ri check consistency`).

## Progressive Disclosure

- Turkish academic register & semantic critique pitfalls: `references/style-tr.md`
- English academic register, IMRaD cohesion & semantic critique pitfalls: `references/style-en.md`
- OOXML table rules, DOCX styles, and Word COM / LibreOffice PDF export: `references/docx-pdf-rules.md`
