# Graduate Thesis & Dissertation Domain Pack (`thesis`)

Declarative bilingual Domain Pack for **MSc and PhD theses/dissertations**, featuring stage-aware chapter validation (`proposal` -> `defense-ready`), mandatory bilingual **Turkish `Özet` + English `Abstract`** parity checks, and YÖK / institutional academic integrity safeguards.

- **Pack ID:** `thesis` · **Supported Locales:** `["tr", "en"]`
- **Default Rules:** `rules/thesis-structure.json`
- **AI Disclosure Policy:** `generic` (`YÖK Graduate Thesis Guide & Institutional Academic Integrity Policy`)
- **Pack Skill:** `thesis-prepare-dissertation`

## Workflow Stages (`linear`) & Stage-Aware Chapters

| Stage ID | Title | Required Capability Gates | Required Chapters & Declarations |
| :--- | :--- | :--- | :--- |
| `proposal` | Thesis Proposal & Committee Approval | `CG1_WORKSPACE_VALID` | Introduction, Methodology, References |
| `literature` | Comprehensive Literature Review | `CG1`..`CG3` | + Literature Review |
| `methodology` | Research Design, Ethics & Protocol | `CG1`..`CG3` | Introduction, Literature Review, Methodology, References |
| `findings` | Data Analysis & Empirical Findings | `CG1`..`CG4` | + Findings / Empirical Results |
| `writing` | Full Dissertation Drafting & Bilingual Abstracts | `CG1`..`CG4` | + Discussion & Conclusion, Ethics & Originality Declaration |
| `defense-ready` | Defense Readiness, Ethics & Format Audit | `CG1`..`CG5` | All chapters + Bilingual `Özet`/`Abstract` + Ethics/Originality + zero placeholders |

## Mandatory Bilingual Abstract Rules (`rules/thesis-structure.json`)

- Both **Turkish `Özet`** and **English `Abstract`** are required (`50–350` words each, `3–6` keywords each).
- The two abstracts must not be identical copy-paste text and must preserve cross-language numeric parity (verified deterministically alongside `ri check consistency --json`).
- Every in-text citation must map 1:1 to a verified catalog entry with DOI where available (`CG2_SOURCES_VERIFIED`), preserving honest `L1`/`L2`/`L3` evidence tiers (`CG3_EVIDENCE_LINKED`).

## Bundled Templates & Checklist

- `templates/thesis-outline.md` (and `thesis-outline.tr.md`) -> scaffolded to `outputs/drafts/thesis-outline.md` (the validator also accepts `outputs/drafts/thesis.md`, `outputs/drafts/dissertation.md`, and `outputs/thesis.md`).
- [`checklists/defense-checklist.md`](checklists/defense-checklist.md) — 13-item committee and defense readiness verification rubric.

## End-to-End CLI Workflow

```bash
# 1. Initialize graduate thesis workspace with localized thesis-outline template
ri init my-thesis --pack thesis --locale tr --with-templates --json

# 2. Plan YÖK Tez Merkezi screening and verify literature catalog
ri tr-discover yok-plan --keywords "araştırma konusu" --out outputs/yok-plan.json --json
ri verify catalog --strict --json

# 3. Validate stage-specific proposal or defense-ready requirements
ri pack check --stage proposal --strict --json
ri pack check --stage defense-ready --strict --json

# 4. Run prose, consistency, forensic stats, claim-drift, and living-watch audits
ri check writing outputs/drafts/thesis-outline.md --locale tr --strict --json
ri check consistency --json
ri check stats-integrity --strict --json
ri check claim-drift --strict --json
ri check living-watch --strict --json

# 5. Run full pre-defense deterministic gate suite and export deliverables
ri check all --strict --json
ri export ai-disclosure --format generic --out outputs/ai-disclosure.md --json
ri export bib --out outputs/references.bib --json
ri export docx outputs/drafts/thesis-outline.md outputs/thesis.docx --locale tr --json
```
