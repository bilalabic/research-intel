---
name: journal-article-prepare-manuscript
description: Scope, draft, format, audit, submit, and revise a TR/EN IMRaD journal article across APA 7, IEEE, and Vancouver (`packs/journal-article/rules/imrad-styles.json`), enforcing abstract bounds, ethics/data/AI disclosures, and point-by-point R&R letters (`ri pack check --strict`).
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: pack
  pack_id: journal-article
  version: "2.3.0"
  gates: "CG5_PACK_VALIDATED"
---

# Prepare, Audit, and Revise IMRaD Journal Manuscript

Guide the researcher through the cyclic 5-stage peer-reviewed journal workflow (`scoping` -> `draft` -> `audit` -> `submit` -> `revise-and-resubmit`) with declarative style-profile enforcement (`apa7`, `ieee`, `vancouver`), mandatory ethics/data-availability declarations, and deterministic citation hygiene.

## When to Use

- Configuring a workspace for `journal-article` (`tr` or `en`) and selecting a target style profile (`apa7`, `ieee`, or `vancouver`).
- Drafting `outputs/drafts/imrad-manuscript.md` from `packs/journal-article/templates/imrad-manuscript.md` (or `imrad-manuscript.tr.md` automatically seeded when `--locale tr --with-templates`).
- Running pre-submission compliance audits or preparing a point-by-point `outputs/drafts/response-to-reviewers.md` (`response-to-reviewers.tr.md` for `tr`) during a `revise-and-resubmit` cycle.

## Step-by-Step Procedure

1. **Stage 1 — Scoping & Style Profile (`scoping`):**
   ```powershell
   ri status --json
   ri pack validate journal-article --require-skills --json
   ```
   Set `pack_config.style_profile` in `workspace.json` (`apa7`, `ieee`, or `vancouver`) using `ri config set --input <file.json> --json` and verify abstract/keyword bounds in `packs/journal-article/rules/imrad-styles.json`.
2. **Stage 2 — IMRaD Drafting (`draft`):**
   - Delegate upstream literature discovery, verification, extraction, synthesis, and data analysis to core skills (`discover-academic-sources`, `verify-academic-sources`, `extract-paper-evidence`, `synthesize-literature-claims`, `analyze-and-visualize-data`).
   - Draft `outputs/drafts/imrad-manuscript.md` covering `Abstract`, `Introduction`, `Methods`, `Results`, `Discussion`, `Declarations`, and `References`; delegate general academic prose revision, semantic critique, and DOCX/PDF formatting to `write-and-publish-manuscript`.
   - Use verified catalog entries (`CG2_SOURCES_VERIFIED`) and anchored evidence (`CG3_EVIDENCE_LINKED`) matching the exact citation format of the active style profile (`[1]` for IEEE, `(Author, Year)` for APA 7, numeric `[1]`/`(1)` for Vancouver).
   - Keep `Results` strictly empirical (effect sizes, uncertainty intervals, exact `N`) and separate interpretation and limitations into `Discussion`.
3. **Mandatory Disclosures & AI Policy:**
   - Include explicit **Ethics Statement** and **Data Availability** declarations (standalone headings or labeled items inside `## Declarations`).
   - Generate the journal-compliant AI disclosure statement:
     ```powershell
     ri export ai-disclosure --format ieee --out outputs/ai-disclosure.md --json
     ```
     (Use `--format elsevier` or `--format generic` when required by the target publisher.)
4. **Stage 3–4 — Audit & Submission Package (`audit`, `submit`):**
   ```powershell
   ri check writing outputs/drafts/imrad-manuscript.md --lang <tr|en> --strict --json
   ri pack check --stage submit --strict --json
   ri check all --strict --json
   ri check gates --strict --json
   ```
   `ri check all --strict --json` runs CG1..CG5, privacy, consistency, writing, forensic `stats-integrity`, `claim-drift`, offline `living-watch`, and SHA-256 `provenance-chain`. Hand off to `audit-and-review-research` for Layer B entailment and 3-persona adversarial review, and complete `packs/journal-article/checklists/submission-checklist.md` (including double-blind anonymization when applicable).
5. **Stage 5 — Cyclic Peer-Review Revision (`revise-and-resubmit`):**
   - Draft `outputs/drafts/response-to-reviewers.md` from `packs/journal-article/templates/response-to-reviewers.md` (or `response-to-reviewers.tr.md` for `tr`), mapping every editor and reviewer comment to exact revised manuscript sections.
   - Verify any newly added references (`ri verify catalog --strict --json`) and re-run `ri check all --strict --json` and `CG2`..`CG5` checks before resubmission.

## Fail-Closed Guardrails

- **Strict Style Profile Enforcement:** Unknown `style_profile` values or mixing IEEE `[1]` brackets into an `apa7` manuscript fail validation immediately.
- **No Missing Ethics or Data Declarations:** Manuscripts omitting Ethics or Data Availability disclosures are blocked from passing `CG5_PACK_VALIDATED`.
- **Zero Retracted/Unverified Citations or Placeholders:** Every reference must resolve cleanly with DOI completeness where present in `sources/catalog.json`.

## Progressive Disclosure

- Detailed comparison of APA 7, IEEE, and Vancouver limits, citation syntax, and publisher AI policies: `references/journal-styles.md`
