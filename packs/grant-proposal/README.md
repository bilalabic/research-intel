# Competitive Research Grant Proposal Domain Pack (`grant-proposal`)

Declarative bilingual Domain Pack for non-2209-A competitive funding proposals (**Horizon Europe, NSF, ERC, institutional BAP**, and similar grant calls), enforcing work-package **100% weight closure**, funder duration caps, budget arithmetic & cap compliance, risk/Plan B coverage, and verified citations.

> **Note:** For TÜBİTAK 2209-A Turkish undergraduate proposals, use [`packs/tubitak-2209a/`](../tubitak-2209a/README.md) instead.

- **Pack ID:** `grant-proposal` · **Supported Locales:** `["tr", "en"]`
- **Default Rules:** `rules/grant-generic.json`
- **AI Disclosure Policy:** `generic` (`Funder AI & Research Integrity Disclosure Policy`)
- **Pack Skill:** `grant-proposal-prepare-application`

## Workflow Stages (`linear`)

| Stage ID | Title | Required Capability Gates |
| :--- | :--- | :--- |
| `concept` | Concept Note, Objectives & Funder Fit | `CG1_WORKSPACE_VALID` |
| `literature` | State of the Art & Research Gap | `CG1`..`CG3` |
| `methodology` | Research Design, Ethics & Validation Plan | `CG1`..`CG3` |
| `budget-timeline` | Work Packages, Milestones, Risks & Budget | `CG1`..`CG3`, `CG5_PACK_VALIDATED` |
| `review` | Mock Panel & Claim-Evidence Audit | `CG1`..`CG5` |
| `submission-ready` | Final Compliance & Submission Package | `CG1`..`CG5` |

## Enforced Grant Rules (`rules/grant-generic.json`)

- **Executive Summary / Abstract:** `50–400` words covering problem significance, SMART objectives, methodology, management, and impact.
- **Work-Package Closure:** At least `2` work packages, duration within funder `max_months` (default `36`), and contribution weights summing strictly to **`100%`**.
- **Budget Arithmetic & Cap Compliance:** Line items must sum strictly to the `Total` / `Toplam` row, match configured `pack_config.budget` (when set), stay within `budget.max_amount`, and exclude ineligible expenses (`alcohol`, `entertainment`, `unjustified overhead`, `temsil ve agirlama`).
- **Risk Matrix & Citations:** High-impact risks paired with objective-preserving Plan B contingencies; 1:1 verified DOI citations; zero unresolved placeholders (`TBD`/`TODO`).

Configure funder-specific duration and budget caps via a JSON file (PowerShell 5.1 UTF-8 safe):

```json
{
  "pack_config": {
    "max_months": 24,
    "budget": {
      "currency": "EUR",
      "max_amount": 250000,
      "requested_total": 240000
    }
  }
}
```

Apply with `ri config set --input grant-config.json --json`.

## Bundled Templates & Checklist

- `templates/grant-proposal.md` (and `grant-proposal.tr.md`) -> scaffolded to `outputs/drafts/grant-proposal.md`
- [`checklists/grant-readiness.md`](checklists/grant-readiness.md) — 13-item PI pre-submission verification rubric.

## End-to-End CLI Workflow

```bash
# 1. Initialize workspace with bilingual grant proposal template
ri init my-grant --pack grant-proposal --locale en --with-templates --json

# 2. Configure funder-specific max_months and budget cap
ri config set --input grant-config.json --json

# 3. Verify state-of-the-art literature and post-verification retraction status
ri verify catalog --strict --json
ri check living-watch --strict --json

# 4. Validate work-package 100% weight closure, budget arithmetic, prose, stats, and claim drift
ri pack check --stage budget-timeline --strict --json
ri check writing outputs/drafts/grant-proposal.md --locale en --strict --json
ri check stats-integrity --strict --json
ri check claim-drift --strict --json

# 5. Run full pre-submission deterministic gate suite and export disclosures/references
ri check all --strict --json
ri export ai-disclosure --format generic --out outputs/ai-disclosure.md --json
ri export bib --out outputs/references.bib --json
```
