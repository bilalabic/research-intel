# Research Intelligence Kit (`research-intel`)

**Deterministic, evidence-grounded Research Intelligence Operating System** built for zero vendor lock-in across **Claude Code**, **OpenAI Codex**, and **Google Antigravity** (Windows 11 CPU-first, macOS, Linux; Python `>=3.11` including `3.14`).

## Architecture at a Glance

- **Layer 1 — Deterministic Python Kernel (`src/research_intel/`, CLI `ri`):** Zero LLM API calls inside Python. Handles Zero-Key Day-1 academic discovery (OpenAlex, Crossref Polite, Europe PMC, arXiv), Layer A multi-source verification + offline Retraction Watch + Preprint-to-VoR resolution, MIT-clean JATS XML & PDF (`pypdfium2` + `pdfplumber`) ingestion with span anchoring, fast Turkish-folded in-memory search, 5 non-linear Core Capability Gates (`CG1`..`CG5`), declarative Domain Packs (`packs/tubitak-2209a/`), privacy-scrubbed flat PROV-O logging, and academic exports (`BibTeX`, `CSL-JSON`, `XLSX`, `DOCX`, `PDF`, AI disclosures).
- **Layer 2 — Portable 3-Platform Agent Layer (12 Consolidated Skills):** Strict 5-field `agentskills.io` frontmatter, 1-level flat kebab-case directories, progressive `references/*.md` disclosure, zero symlinks, and physical mirroring enforced by `CI-G1`..`CI-G8`.

## Quick Start

```bash
# 1. Install dependencies (MIT/Apache/BSD-clean core, Python 3.11–3.14)
uv sync --group dev

# 2. Verify environment & install 12 portable skills globally (zero symlinks)
uv run ri doctor --json
uv run ri install-skills --global --json

# 3. Initialize a clean research workspace (bilingual tr | en, zero copied motor skills)
uv run ri init ./my-study --pack tubitak-2209a --locale tr --title "My Empirical Study" --json
uv run ri status --workspace ./my-study --json
```

See [SETUP.md](SETUP.md) for detailed Windows, macOS, Linux, Claude Code, Codex, and Antigravity setup instructions.

## Core Scientific Guarantees

### Tiered Evidence Model (`ADR-009`)

| Tier | Status | Guarantee |
| :--- | :--- | :--- |
| `L1_FULLTEXT_SPAN` | Verified | Full text ingested (JATS or PDF) with `anchor_verified=True` (`page_no` + `charspan` or JATS `xpath`) |
| `L2_ABSTRACT_ONLY` | Verified | Bibliographically verified with abstract only (`full_text_read=False`); overreach blocked in Layer B |
| `L3_METADATA_CITED` | Verified | Real paywalled/book/legislation/thesis citation (`span_verified=False`); never fabricated as full text |
| `UNVERIFIED_BLOCKED` | **Blocked (`exit=4`)** | Fabricated or unresolved citation; fails closed |
| `RETRACTED_BLOCKED` | **Blocked (`exit=4`)** | Retracted work (Retraction Watch / Crossref / OpenAlex); fails closed unless `--allow-retracted-as-subject` |

### Five Non-Linear Core Capability Gates (`CG1`..`CG5`)

1. **`CG1_WORKSPACE_VALID`** — Valid `workspace.json` (`locale: tr|en`), `state/workflow.json`, and active Domain Pack.
2. **`CG2_SOURCES_VERIFIED`** — Verified `sources/catalog.json`, zero blocked sources, explicit `L1`/`L2`/`L3` tiers.
3. **`CG3_EVIDENCE_LINKED`** — `knowledge/evidence.jsonl` units linked to verified sources with honest span anchors.
4. **`CG4_CLAIMS_AUDITED`** — `knowledge/claims.jsonl` linked (zero orphans), isolated Layer B entailment verified, zero synthetic leaks, consistent cross-doc numbers.
5. **`CG5_PACK_VALIDATED`** — Active Domain Pack validators pass, privacy scan clean, AI disclosure exported.

## Twelve Consolidated Lifecycle Skills

| # | Layer | Canonical Skill Name | Progressive `references/` |
| --: | :--- | :--- | :--- |
| 1 | Core | `init-research-workspace` | `workspace-layout.md` |
| 2 | Core | `design-research-study` | `methodology-checklists.md` |
| 3 | Core | `discover-academic-sources` | `search-databases.md` |
| 4 | Core | `verify-academic-sources` | `evidence-tiers.md` |
| 5 | Core | `extract-paper-evidence` | `rcs-rubric.md` |
| 6 | Core | `synthesize-literature-claims` | `synthesis-patterns.md` |
| 7 | Core | `analyze-and-visualize-data` | `stats-and-plots.md` |
| 8 | Core | `write-and-publish-manuscript` | `style-tr.md`, `style-en.md`, `docx-pdf-rules.md` |
| 9 | Core | `audit-and-review-research` | `audit-checklist.md`, `reviewer-rubric.md`, `ai-disclosure.md` |
| 10 | Pack #1 | `tubitak-2209a-prepare-proposal` | `tybs-rules.md`, `budget-timeline.md` |
| 11 | Pack #1 | `tubitak-2209a-prepare-final-report` | `t07-template.md` |
| 12 | Pack #1 | `tubitak-2209a-sync-call-rules` | `call-update-guide.md` |

## Legacy Migration (`tubitak-2209a-kit` v0.1.x -> v2.0)

Migrate existing v0.1 projects losslessly with SHA-256 backup and rollback support:

```bash
uv run ri migrate-legacy /path/to/old-project --out /path/to/new-workspace --dry-run --json
uv run ri migrate-legacy /path/to/old-project --out /path/to/new-workspace --json
```

## Development & CI Portability Verification

```bash
uv run ruff check .
uv run pytest
uv run ri sync-adapters --check --json
```

`ri sync-adapters --check` enforces all eight portability gates (`CI-G1` mirror parity, `CI-G2` zero symlinks, `CI-G3` 5-field frontmatter & macro lint, `CI-G4` 1-level flat kebab-case & zero wildcard manifests, `CI-G5` size budgets, `CI-G6` `CLAUDE.md` bridge, `CI-G7` Phase 2 role-compiler readiness, `CI-G8` UTF-8 no-BOM LF/`.ps1` CRLF + MIT-clean dependency hygiene).

## License

MIT — see [LICENSE](LICENSE).
