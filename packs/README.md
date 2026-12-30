# Research Intelligence Kit — Domain Packs

Domain Packs bundle declarative JSON rules (`rules/*.json`), stage-aware capability gates (`CG1`..`CG5`), bilingual Markdown/DOCX templates (`templates/`), checklists (`checklists/`), and materialized host skills (`skills/`) behind a single schema (`specs/schemas/pack.schema.json`, `schema_version: "2.0.0"`).

## Built-In Domain Packs Comparison

| Pack ID | Scope & Standard | Locales | Workflow Stages (Mode) | Default Rules | Templates (`--with-templates`) | Pack Skills | AI Disclosure | Guide |
| :--- | :--- | :---: | :--- | :--- | :--- | :--- | :---: | :--- |
| `tubitak-2209a` | TÜBİTAK 2209-A Turkish undergraduate research grants & T07 final reports | `tr` | 7 (`linear`: `scoping` -> `final-report`) | `rules/2209a-2026.json` | `proposal.md`, `tybs-application.md`, `official-report-template.docx` (T07) | `tubitak-2209a-prepare-proposal`, `tubitak-2209a-prepare-final-report`, `tubitak-2209a-sync-call-rules` | `tubitak-uyz` | [README](tubitak-2209a/README.md) |
| `literature-review` | Systematic reviews — PRISMA 2020, RAISE 2025/2026, Cochrane/Campbell/JBI/CEE 2025 | `tr`, `en` | 6 (`cyclic`: `protocol` -> `audit`) | `rules/prisma-2020.json` | `review-protocol.md` (`.tr.md`), `systematic-review.md` (`.tr.md`) | `literature-review-run-prisma` | `generic` | [README](literature-review/README.md) |
| `journal-article` | Peer-reviewed IMRaD manuscripts (APA 7, IEEE, Vancouver) & R&R cycles | `tr`, `en` | 5 (`cyclic`: `scoping` -> `revise-and-resubmit`) | `rules/imrad-styles.json` | `imrad-manuscript.md` (`.tr.md`), `response-to-reviewers.md` (`.tr.md`) | `journal-article-prepare-manuscript` | `ieee` | [README](journal-article/README.md) |
| `thesis` | Graduate MSc/PhD dissertations with mandatory bilingual TR+EN abstracts | `tr`, `en` | 6 (`linear`: `proposal` -> `defense-ready`) | `rules/thesis-structure.json` | `thesis-outline.md` (`.tr.md`) | `thesis-prepare-dissertation` | `generic` | [README](thesis/README.md) |
| `grant-proposal` | Competitive funding proposals (Horizon Europe, NSF, ERC, BAP; non-2209-A) | `tr`, `en` | 6 (`linear`: `concept` -> `submission-ready`) | `rules/grant-generic.json` | `grant-proposal.md` (`.tr.md`) | `grant-proposal-prepare-application` | `generic` | [README](grant-proposal/README.md) |

> **Pack Disambiguation:** Use `tubitak-2209a` strictly for TÜBİTAK 2209-A calls; use `grant-proposal` for Horizon, NSF, ERC, BAP, and other competitive grants. Use `literature-review` for formal PRISMA 2020 systematic reviews; use core discovery/synthesis skills for general narrative literature reviews.

## Pack Lifecycle Commands

Manage built-in and custom packs deterministically with `ri pack list|validate|enable|check|watch`:

```bash
# List all discovered packs (workspace > user > built-in precedence)
ri pack list --json

# Validate a pack manifest, JSON schema, and SHA-256 locks
ri pack validate literature-review --json

# Initialize a new workspace with a pack and copy localized starter templates
ri init my-study --pack journal-article --locale en --with-templates --json

# Switch the active pack in an existing workspace
ri pack enable thesis --json

# Run fail-closed pack validation (CG5_PACK_VALIDATED; exit 4 on violation)
ri pack check --strict --json

# Watch official call documents via allowlisted SHA-256 checks (2209-A)
ri pack watch tubitak-2209a --json

# Run the complete pre-submission deterministic audit suite (CG1..CG5 + stats + drift + privacy)
ri check all --strict --json
```

**Exit Codes:** `0` OK · `1` Unexpected Error · `2` Schema/Usage Error · `3` Transient Network/429 · `4` Fail-Closed Scientific Integrity or Pack Gate Block.

## Zero-Python Custom Declarative Packs

You can define custom institutional, journal, or funder packs purely in JSON — with zero user Python execution — by placing `pack.json` and `rules/*.json` in:

1. **Workspace-local (highest precedence):** `<workspace>/.research/packs/<pack-id>/`
2. **User-global:** `~/.research-intel/packs/<pack-id>/`
3. **Built-in:** `packs/<pack-id>/` (locked to the 5 built-in packs above; never add a 6th built-in directory under `packs/`).

Bind your custom `pack.json` validator to the allowlisted declarative engine:

```json
{
  "id": "custom-rules",
  "entry_point": "research_intel.packs.declarative:validate_declarative_pack",
  "gate": "CG5_PACK_VALIDATED",
  "fail_closed": true
}
```

Supported declarative rule blocks include `document_candidates`, `required_sections`, `word_bounds`, `forbidden_patterns`, `required_patterns`, `placeholders`, `table_checks`, and `min_verified_sources` (all evaluated with ReDoS-bounded regexes). See the full authoring guide in [`docs/guides/custom-packs.md`](../docs/guides/custom-packs.md), then validate and activate your custom pack:

```bash
ri pack validate my-custom-pack --json
ri pack enable my-custom-pack --json
ri pack check --strict --json
```
