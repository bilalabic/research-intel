# Workspace Layout and Configuration Reference

## Canonical vs. Disposable Directory Contract

| Path | Git-Tracked | Role |
| :--- | :---: | :--- |
| `AGENTS.md` | Yes | Canonical project instructions (<= 200 lines, <= 16 KB) |
| `CLAUDE.md` | Yes | Thin physical bridge containing `@AGENTS.md` (<= 15 lines, zero symlinks) |
| `workspace.json` | Yes | Static project config (`schema_version: "2.0.0"`, `locale: "tr"\|"en"`, `active_pack`, `privacy_policy`) |
| `state/workflow.json` | Yes | Dynamic Capability Gates (`CG1`..`CG5`), optional `pack_stage`, live counters |
| `sources/catalog.json` | Yes | Canonical CSL-JSON bibliography + Layer A verification & Tier (`L1`/`L2`/`L3`) |
| `sources/pdfs/` | No (`.gitignore`) | Copyrighted local full-text PDFs (never committed) |
| `knowledge/evidence.jsonl` | Yes | Atomic `EvidenceUnit` records with `SourceSpan` anchors |
| `knowledge/claims.jsonl` | Yes | Atomic `ClaimRecord` statements linked to `evidence_id` + Layer B entailment verdicts |
| `knowledge/synthesis/` | Yes | Thematic synthesis notes and gap matrices |
| `analysis/` | Yes | Reproducible Python analysis scripts, structured results JSON, and derived `analysis/tables/` CSVs |
| `data/raw/` | No (`.gitignore`) | Raw private/personal datasets (created on demand; never committed) |
| `outputs/` | Yes | Drafts (`outputs/drafts/`), figures (`outputs/figures/` 4-file bundles), final exports (`outputs/final/*.docx|pdf`, `outputs/references.csl.json`, `xlsx`, AI disclosures) |
| `logs/provenance.jsonl` | Yes | Flat PROV-O audit log (strictly privacy-scrubbed; zero secrets/PII/prompts) |
| `logs/decisions.md` | Yes | Human/researcher methodological decisions log |
| `logs/open-questions.md` | Yes | Explicit unknowns waiting for researcher/advisor confirmation |
| `.research/` | No (`.gitignore`) | Disposable caches (`cache/`), entailment packets (`entailment/`), traces (`traces/`), temp payloads (`tmp/`) |

## Standard CLI Exit Codes

| Exit Code | Enum | Meaning |
| :---: | :--- | :--- |
| `0` | `OK` | Command and requested checks passed |
| `1` | `ERROR` | Unexpected runtime error |
| `2` | `USAGE_ERROR` | Invalid arguments, schema validation error, or Domain Pack rule error |
| `3` | `TRANSIENT_ERROR` | Transient network/timeout/rate-limit error (never conflated with conflict) |
| `4` | `GATE_BLOCKED` | Scientific integrity or CI gate block (`RETRACTED_BLOCKED`, `UNVERIFIED_BLOCKED`, `OVERREACH`, `SYNTHETIC_LEAK`, `CI-G*` fail) |

## Five Non-Linear Core Capability Gates

1. `CG1_WORKSPACE_VALID`: `workspace.json` (`locale` in `tr|en`) and `state/workflow.json` valid.
2. `CG2_SOURCES_VERIFIED`: Active catalog has verified sources, zero `RETRACTED_BLOCKED` / `UNVERIFIED_BLOCKED`, explicit `L1`/`L2`/`L3` tiers.
3. `CG3_EVIDENCE_LINKED`: Every `EvidenceUnit` links to a verified `source_id`; `L1` spans are anchor-verified; `L2`/`L3` disclose non-fulltext limits.
4. `CG4_CLAIMS_AUDITED`: Every `ClaimRecord` links to >=1 `evidence_id`, passes isolated Layer B entailment (zero `CONTRADICTED`/`OVERREACH`/`UNSUPPORTED_NEI`), zero synthetic leaks, consistent cross-doc numbers.
5. `CG5_PACK_VALIDATED`: Active Domain Pack validators pass, privacy scan clean, AI disclosure generated.
