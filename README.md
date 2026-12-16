# Research Intelligence Kit (`research-intel`)

**Deterministic, evidence-grounded Research Intelligence Operating System** built for zero vendor lock-in across **Claude Code**, **OpenAI Codex**, and **Google Antigravity** (Windows 11 CPU-first, macOS, Linux; Python `>=3.11` including `3.14`).

## Architecture at a Glance

- **Layer 1 — Deterministic Python Kernel (`src/research_intel/`, CLI `ri`):** Zero LLM API calls inside Python.
  - **Discovery & Verification:** Zero-Key Day-1 discovery (OpenAlex, Crossref Polite, Europe PMC, arXiv), Turkish ecosystem connectors (`ri tr-discover`: TR Dizin paced JSON + CSV/XLSX, DergiPark OAI-PMH v2.0, YÖK Tez HITL, ULAKBİM Harman) + Semantic Scholar batch, Layer A reconciliation, offline Retraction Watch, and Preprint-to-VoR resolution.
  - **Ingestion, Indexing & Statistics:** MIT-clean JATS XML & PDF (`pypdfium2` + `pdfplumber`) with span anchoring, optional `--extra parse` IBM Docling ONNX (`<3.14`) and GROBID TEI-XML adapters, fast Turkish-folded in-memory search, disposable SQLite + FTS5 index (`ri index`) with opt-in `--extra semantic` (`sqlite-vec`) hybrid RRF search, and extended analytical statistics (`ri stats`).
  - **Governance, Interop & Evaluation:** 5 non-linear Core Capability Gates (`CG1`..`CG5`), **5 Declarative Domain Packs**, researcher tool interoperability (`ri interop`: Zotero Local API + BBT, Obsidian vault, Pandoc `--citeproc`), privacy-scrubbed flat PROV-O logging, multi-format exports (`BibTeX`, `CSL-JSON`, `XLSX`, `DOCX`, `PDF`, AI disclosures), and evaluation harness (`ri eval`: `pass@k`/`pass^k`, MAST trace scanner, 3-host parity, Promptfoo L2, opt-in `--extra eval` Inspect AI L3).
- **Layer 2 — Portable 3-Platform Agent Layer (16 Consolidated Skills + 4 Compiled Roles):** Strict 5-field `agentskills.io` frontmatter, 1-level flat kebab-case directories, progressive `references/*.md` disclosure, optional 3-target role compiler (`specs/roles/*.yaml` -> `.claude/agents/*.md`, `.agents/agents/*.md`, `.codex/agents/*.toml`), dual plugin packager (Agent Plugins v1.0.0 + `.claude-plugin/`), zero symlinks, and physical mirroring enforced by `CI-G1`..`CI-G8`.

## Quick Start

```bash
# 1. Install dependencies (MIT/Apache/BSD-clean core, Python 3.11–3.14)
uv sync --group dev

# 2. Verify environment & install 16 portable skills globally (zero symlinks)
uv run ri doctor --json
uv run ri install-skills --global --json

# 3. Initialize a clean research workspace (bilingual tr | en, zero copied motor skills)
uv run ri init ./my-study --pack tubitak-2209a --locale tr --title "My Empirical Study" --json
uv run ri status --workspace ./my-study --json
```

See [SETUP.md](SETUP.md) for Windows, macOS, Linux, optional extras (`--extra parse`, `--extra semantic`, `--extra eval`), and Claude Code / Codex / Antigravity setup instructions.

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

## Five Declarative Domain Packs & Sixteen Lifecycle Skills

| # | Layer / Pack | Canonical Skill Name | Progressive `references/` |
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
| 10 | `tubitak-2209a` | `tubitak-2209a-prepare-proposal` | `tybs-rules.md`, `budget-timeline.md` |
| 11 | `tubitak-2209a` | `tubitak-2209a-prepare-final-report` | `t07-template.md` |
| 12 | `tubitak-2209a` | `tubitak-2209a-sync-call-rules` | `call-update-guide.md` |
| 13 | `literature-review` | `literature-review-run-prisma` | `prisma-2020.md` |
| 14 | `journal-article` | `journal-article-prepare-manuscript` | `journal-styles.md` |
| 15 | `thesis` | `thesis-prepare-dissertation` | `thesis-standards.md` |
| 16 | `grant-proposal` | `grant-proposal-prepare-application` | `grant-budget-risks.md` |

## v1.1 / v1.2 CLI Capabilities

| Capability | Commands |
| :--- | :--- |
| **TR Ecosystem & S2** | `ri tr-discover trdizin\|trdizin-import\|dergipark-oai\|yok-plan\|yok-import\|harman-oai\|s2-batch` |
| **FTS5 & Hybrid Search** | `ri index rebuild\|status\|query <q> [--semantic]` (`>500` FTS5, opt-in `--extra semantic` `sqlite-vec`) |
| **Extended Statistics** | `ri stats wilson\|ttest\|mannwhitney\|anova\|kruskal\|kappa\|alpha\|power (--input FILE \| --stdin)` |
| **Researcher Interop** | `ri interop zotero-pull\|zotero-push\|bbt-import\|obsidian-export\|pandoc-bundle` |
| **Roles & Dual Plugins** | `ri compile-roles [--out-root DIR] [--check]` · `ri build-plugins --out DIR [--packs ID ...]` |
| **Evaluation & Parity** | `ri eval list-tasks\|metrics\|mast\|parity\|score-offline` (`evals/promptfoo/`, opt-in `--extra eval`) |
| **Legacy Migration** | `ri migrate-legacy /path/to/old-project --out /path/to/new-workspace [--dry-run] --json` |

## Development & CI Portability Verification

```bash
uv run ruff check .
uv run pytest
uv run ri sync-adapters --check --json
uv run ri compile-roles --check --json
```

`ri sync-adapters --check` enforces all eight portability gates (`CI-G1` mirror parity, `CI-G2` zero symlinks, `CI-G3` 5-field frontmatter & macro lint, `CI-G4` 1-level flat kebab-case & zero wildcard manifests, `CI-G5` size budgets, `CI-G6` `CLAUDE.md` bridge, `CI-G7` live 3-target role compiler freshness & Antigravity tool allowlist, `CI-G8` UTF-8 no-BOM LF/`.ps1` CRLF + MIT-clean dependency hygiene).

## License

MIT — see [LICENSE](LICENSE).
