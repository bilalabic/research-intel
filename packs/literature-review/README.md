# Systematic Literature Review Domain Pack (`literature-review`)

Declarative bilingual Domain Pack for formal systematic literature reviews aligned with **PRISMA 2020** (Page et al., 2021), **RAISE (2025/2026)** AI-assisted review reporting, and **Cochrane / Campbell / JBI / CEE 2025** synthesis standards.

- **Pack ID:** `literature-review` · **Supported Locales:** `["tr", "en"]`
- **Default Rules:** `rules/prisma-2020.json`
- **AI Disclosure Policy:** `generic` (`PRISMA 2020 Statement (Page et al., 2021)`)
- **Pack Skill:** `literature-review-run-prisma`

## Workflow Stages (`cyclic`)

| Stage ID | Title | Required Capability Gates |
| :--- | :--- | :--- |
| `protocol` | Review Protocol & Eligibility Criteria | `CG1_WORKSPACE_VALID` |
| `search` | Multi-Database Search & Deduplication | `CG1`..`CG2` |
| `screen` | Title/Abstract & Full-Text Screening | `CG1`..`CG2` |
| `extract` | Data Extraction & Risk of Bias Appraisal | `CG1`..`CG3` |
| `synthesize` | Evidence Synthesis & PRISMA Flow | `CG1`..`CG4` |
| `audit` | PRISMA 2020 Compliance Audit | `CG1`..`CG5` |

## Bundled Templates & Checklist

- `templates/review-protocol.md` (and `review-protocol.tr.md`) -> scaffolded to `outputs/drafts/review-protocol.md`
- `templates/systematic-review.md` (and `systematic-review.tr.md`) -> scaffolded to `outputs/drafts/systematic-review.md`
- [`checklists/prisma-checklist.md`](checklists/prisma-checklist.md) — 16-item PRISMA 2020 + RAISE + appraisal + living-watch verification rubric.

> With `--with-templates`, `ri init` automatically selects `.tr.md` when `--locale tr` is set.

## Key Enforced Invariants (`rules/prisma-2020.json`)

- **Protocol & Manuscript Structure:** Structured abstract (`50–350` words), explicit PICO/SPIDER/PCC objectives, eligibility criteria, databases & Boolean search strings, risk-of-bias instrument, limitations, and 1:1 verified DOI references.
- **Exact PRISMA 2020 Flow Arithmetic:**
  - `records_identified - duplicates_removed - other_removed_before_screening == records_screened`
  - `records_screened - records_excluded_title_abstract == reports_sought`
  - `reports_sought - reports_not_retrieved == reports_assessed`
  - `reports_assessed - reports_excluded_fulltext == studies_included`
  - Full-text exclusion reason counts sum strictly to `reports_excluded_fulltext`.
- **Workspace Config:** Store PRISMA flow counts under `pack_config.prisma` via `ri config set --input prisma-config.json --json`.

## End-to-End CLI Workflow

```bash
# 1. Initialize workspace with bilingual PRISMA templates
ri init my-review --pack literature-review --locale en --with-templates --json

# 2. Multi-database discovery, citation snowballing, and catalog verification
ri discover search "systematic review clinical decision support" --save --json
ri discover snowball S1 --direction both --save --json
ri verify catalog --strict --json

# 3. Isolated dual screening (slot a/b), SAFE active prioritization, tie-breaks & stopping telemetry
ri screen init-rubric --input rubric.json --json
ri screen prepare --stage title_abstract --slot a --prioritize --ranker auto --json
ri screen prepare --stage title_abstract --slot b --json
ri screen record --input decisions.json --json
ri screen resolve --input tiebreak.json --json
ri screen stats --stage title_abstract --target-recall 0.95 --json

# 4. Critical appraisal (Cochrane RoB 2, ROBINS-I v2, QUADAS-2) & GRADE Summary of Findings
ri appraisal record --input appraisal.json --json
ri appraisal list --json
ri appraisal grade --input grade.json --sof-out outputs/grade-sof.md --locale en --json
ri appraisal plot --traffic-light-out outputs/rob-traffic.png --summary-out outputs/rob-summary.png --json

# 5. Synthesis graph analytics, meta-analysis, and dual-branch PRISMA flow diagram
ri synthesis analyze --input knowledge/synthesis/graph.json --json
ri stats meta --input meta.json --measure auto --estimator reml --ci mkh --forest-out outputs/forest.png --funnel-out outputs/funnel.png --json
ri export prisma-flow --format both --locale auto --out outputs/prisma-flow --strict --json

# 6. Living surveillance, forensic integrity, claim drift, and final gate suite
ri check living-watch --strict --json
ri check stats-integrity --strict --json
ri check claim-drift --strict --json
ri pack check --strict --json
ri check all --strict --json
```
