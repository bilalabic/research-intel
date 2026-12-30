# Peer-Reviewed Journal Article Domain Pack (`journal-article`)

Declarative bilingual Domain Pack for peer-reviewed **IMRaD** manuscripts and **revise-and-resubmit (R&R)** cycles supporting **APA 7**, **IEEE**, and **Vancouver** style profiles.

- **Pack ID:** `journal-article` · **Supported Locales:** `["tr", "en"]`
- **Default Rules:** `rules/imrad-styles.json`
- **AI Disclosure Policy:** `ieee` (supports `ieee`, `elsevier`, `generic` via `ri export ai-disclosure`)
- **Pack Skill:** `journal-article-prepare-manuscript`

## Workflow Stages (`cyclic`)

| Stage ID | Title | Required Capability Gates |
| :--- | :--- | :--- |
| `scoping` | Journal Target, Style Profile & Outline | `CG1_WORKSPACE_VALID` |
| `draft` | IMRaD Manuscript Drafting | `CG1`..`CG3` |
| `audit` | Evidence, Style & Disclosure Audit | `CG1`..`CG5` |
| `submit` | Submission Package & Cover Checklist | `CG1`..`CG5` |
| `revise-and-resubmit` | Peer Review Response & Revision Cycle | `CG1`..`CG5` |

## Style Profiles (`rules/imrad-styles.json`)

| Profile | Citation Style | Abstract Words | Keywords | DOI Required | Default AI Disclosure |
| :--- | :--- | :---: | :---: | :---: | :---: |
| `apa7` | Author-year `(Author, Year)` | `50–250` | `3–6` | Yes | `generic` |
| `ieee` *(default)* | Numeric bracket `[1]` | `50–250` | `3–6` | Yes | `ieee` |
| `vancouver` | Numeric ICMJE biomedical | `50–300` | `3–10` | Yes | `generic` |

Configure your target journal's profile cleanly via a JSON file (PowerShell 5.1 UTF-8 safe):

```json
{
  "pack_config": {
    "style_profile": "apa7"
  }
}
```

Apply with `ri config set --input style-config.json --json`.

## Bundled Templates & Checklist

- `templates/imrad-manuscript.md` (and `imrad-manuscript.tr.md`) -> scaffolded to `outputs/drafts/imrad-manuscript.md`
- `templates/response-to-reviewers.md` (and `response-to-reviewers.tr.md`) -> scaffolded to `outputs/drafts/response-to-reviewers.md`
- [`checklists/submission-checklist.md`](checklists/submission-checklist.md) — 14-item IMRaD submission, blind-review, forensic stats, claim-drift, and R&R verification rubric.

**Required Sections & Disclosures:** Abstract, Introduction, Methods, Results, Discussion, References, Ethics Statement (`error`), Data & Code Availability (`error`), and AI Usage Disclosure (`warning`).

## End-to-End CLI Workflow

```bash
# 1. Initialize workspace with bilingual IMRaD and R&R templates
ri init my-paper --pack journal-article --locale en --with-templates --json

# 2. Set active style profile (apa7 | ieee | vancouver)
ri config set --input style-config.json --json

# 3. Verify sources and check post-verification retractions / VoR upgrades
ri verify catalog --strict --json
ri check living-watch --strict --json

# 4. Run writing, forensic statistical integrity, and claim-drift audits
ri check writing outputs/drafts/imrad-manuscript.md --locale en --strict --json
ri check stats-integrity --strict --json
ri check claim-drift --strict --json

# 5. Validate IMRaD compliance, R&R revision letter, and full pre-submission gates
ri pack check --strict --json
ri pack check --stage revise-and-resubmit --strict --json
ri check all --strict --json

# 6. Export AI disclosure, BibTeX bibliography, DOCX, and PDF deliverables
ri export ai-disclosure --format ieee --out outputs/ai-disclosure.md --json
ri export bib --out outputs/references.bib --json
ri export docx outputs/drafts/imrad-manuscript.md outputs/manuscript.docx --style apa --locale en --json
ri export pdf outputs/manuscript.docx outputs/manuscript.pdf --json
```
