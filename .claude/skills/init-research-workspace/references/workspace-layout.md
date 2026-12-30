# Workspace Layout and Configuration Reference

## Canonical vs. Disposable Directory Contract

| Path | Git-Tracked | Role |
| :--- | :---: | :--- |
| `AGENTS.md` | Yes | Canonical project instructions (<= 200 lines, <= 16 KB) |
| `CLAUDE.md` | Yes | Thin physical bridge containing `@AGENTS.md` (<= 15 lines, zero symlinks) |
| `README.md` | Yes | Day-1 localized workspace overview, folder contract, `CG1..CG5` gates, and command quickstart (seeded automatically by `ri init`) |
| `RESEARCH_PLAN.md` | Yes | Day-1 localized study charter anchoring `RQ1`..`RQn` IDs, hypotheses, SMART criteria, if-then rules, and protocol deviations (seeded automatically by `ri init`) |
| `workspace.json` | Yes | Static project config (`schema_version: "2.0.0"`, `locale: "tr"\|"en"`, `active_pack`, `researchers`, `institution_aliases`, `privacy_policy`) |
| `state/workflow.json` | Yes | Dynamic Capability Gates (`CG1`..`CG5`), optional `pack_stage`, live counters |
| `state/living_watch_snapshot.json` | Yes | PII-free baseline snapshot for 5-hop post-verification `ri check living-watch` surveillance |
| `sources/catalog.json` | Yes | Canonical CSL-JSON bibliography + Layer A verification & Tier (`L1`/`L2`/`L3`) |
| `sources/search_log.jsonl` | Yes | Reproducible multi-branch search provenance (`database_register` & `other_methods` for PRISMA 2020) |
| `sources/screening_rubric.json` | Yes | Locked PICO/SPIDER eligibility rubric & 12-code exclusion taxonomy (`ri screen init-rubric`) |
| `sources/screening.jsonl` | Yes | Append-only dual-screener votes & mandatory human tie-breaks (`ri screen record`, `ri screen resolve`) |
| `sources/appraisal.jsonl` | Yes | Study-level critical appraisals (Cochrane RoB 2, ROBINS-I v2, QUADAS-2 via `ri appraisal record`) |
| `sources/pdfs/` | No (`.gitignore`) | Copyrighted local full-text PDFs (never committed) |
| `knowledge/evidence.jsonl` | Yes | Atomic `EvidenceUnit` records with `SourceSpan` (`page_no`/`charspan`/`bbox`) anchors |
| `knowledge/claims.jsonl` | Yes | Atomic `ClaimRecord` statements linked to `evidence_id` + Layer B entailment verdicts |
| `knowledge/synthesis_graph.json` | Yes | Fail-closed ID-verified Argument & Contradiction Graph (`ri synthesis validate` / `analyze`) |
| `knowledge/citation_contexts.jsonl` | Yes | 4-class prose citation polarity audit log (`supporting`/`contrasting`/`method_borrowed`/`background`) |
| `knowledge/synthesis/` | Yes | Thematic synthesis notes, contradiction matrices, and gap reports |
| `analysis/` | Yes | Reproducible Python analysis scripts, structured results JSON, meta-analysis outputs, and `analysis/tables/` CSVs |
| `data/raw/` | No (`.gitignore`) | Raw private/personal datasets (created on demand; never committed) |
| `outputs/` | Yes | Drafts (`outputs/drafts/`), figures (`outputs/figures/` 4-file bundles), tables (`outputs/tables/`), PRISMA flows (`outputs/prisma/`), final exports (`outputs/final/*.docx\|pdf`, `outputs/references.csl.json`, AI disclosures) |
| `logs/provenance.jsonl` | Yes | Hash-chained W3C PROV-O audit log (strictly privacy-scrubbed; zero secrets/PII/prompts) |
| `logs/decisions.md` | Yes | Human/researcher methodological decisions log |
| `logs/open-questions.md` | Yes | Explicit unknowns waiting for researcher/advisor confirmation |
| `.research/` | No (`.gitignore`) | Disposable sandbox: `cache/` (HTTP ETag/LRU cache, `retraction_watch.csv`, optional `hijacked_journals.csv`), `index.db` (SQLite FTS5), `lsa_model.npz`, `packs/` (custom declarative packs), `screening/`, `entailment/`, `citation_context/`, `drift/`, `batch-runs/`, `traces/`, `tmp/` |

## Standard CLI Exit Codes

| Exit Code | Enum | Meaning |
| :---: | :--- | :--- |
| `0` | `OK` | Command and requested checks passed |
| `1` | `ERROR` | Unexpected runtime error |
| `2` | `USAGE_ERROR` | Invalid arguments or schema validation error |
| `3` | `TRANSIENT_ERROR` | Transient network/timeout/rate-limit error (never conflated with conflict) |
| `4` | `GATE_BLOCKED` | Fail-closed scientific integrity, Domain Pack rule/check failure, or CI gate block (`RETRACTED_BLOCKED`, `UNVERIFIED_BLOCKED`, `OVERREACH`, `SYNTHETIC_LEAK`, `ri pack check`, `CI-G*` fail) |

## Five Non-Linear Core Capability Gates

1. `CG1_WORKSPACE_VALID`: `workspace.json` (`locale` in `tr|en`) and `state/workflow.json` valid.
2. `CG2_SOURCES_VERIFIED`: Active catalog has verified sources, zero `RETRACTED_BLOCKED` / `UNVERIFIED_BLOCKED`, explicit `L1`/`L2`/`L3` tiers.
3. `CG3_EVIDENCE_LINKED`: Every `EvidenceUnit` links to a verified `source_id`; `L1` spans are anchor-verified; `L2`/`L3` disclose non-fulltext limits.
4. `CG4_CLAIMS_AUDITED`: Every `ClaimRecord` links to >=1 `evidence_id`, passes isolated Layer B entailment (zero `CONTRADICTED`/`OVERREACH`/`UNSUPPORTED_NEI`), zero synthetic leaks, consistent cross-doc numbers.
5. `CG5_PACK_VALIDATED`: Active Domain Pack validators pass, privacy scan clean, AI disclosure generated.
