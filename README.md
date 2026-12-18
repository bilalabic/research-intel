# Research Intelligence Kit (`research-intel`)

**Deterministic, evidence-grounded Research Intelligence Operating System** built for zero vendor lock-in across **Claude Code**, **OpenAI Codex**, and **Google Antigravity** (Windows 11 CPU-first, macOS, Linux; Python `>=3.11` including `3.14`).

`research-intel` keeps cognitive research intelligence **lean and bloat-free**: zero PydanticAI, LangChain, CrewAI, or heavy LLM SDKs in Python. Instead, a deterministic Python kernel enforces the fail-closed scientific safety floor while strong Host Agents execute structured cognitive playbooks.

## Architecture at a Glance

- **Layer 1 — Deterministic Python Safety Floor (`src/research_intel/`, CLI `ri`):** Zero LLM API calls inside Python.
  - **Discovery & Verification:** Zero-Key Day-1 discovery (OpenAlex, Crossref Polite, Europe PMC, arXiv), Turkish ecosystem connectors (`ri tr-discover`: TR Dizin paced JSON + CSV/XLSX, DergiPark OAI-PMH v2.0, YÖK Tez HITL, ULAKBİM Harman) + Semantic Scholar batch, Layer A reconciliation, offline Retraction Watch, and Preprint-to-VoR resolution.
  - **Ingestion, Indexing, Graphs & Statistics:** MIT-clean JATS XML & PDF (`pypdfium2` + `pdfplumber`) with deterministic `page_no`/`charspan` span locking, optional `--extra parse` IBM Docling ONNX (`<3.14`), fast Turkish-folded search + disposable SQLite FTS5 (`ri index`, opt-in `--extra semantic` `sqlite-vec`), fail-closed **Argument & Contradiction Graph** validator/renderer (`ri synthesis validate` / `ri synthesis render`), and deterministic statistics (`ri stats`).
  - **Governance, Interop, MCP `2026-07-28`, Batch & Eval:** 5 non-linear Core Capability Gates (`CG1`..`CG5`), **5 Declarative Domain Packs**, Zotero/BBT/Obsidian/Pandoc interop (`ri interop`), Thin Dual-Surface **MCP `2026-07-28`** server (`ri mcp`) + offline MCP Apps UI (`ui://research-intel/evidence-explorer`), **Optional Headless Batch Runner** (`ri batch`, optional `--extra batch` Prefect 3.0), privacy-scrubbed PROV-O provenance, multi-format exports (`BibTeX`, `CSL-JSON`, `citations`, `XLSX`, `DOCX` with `--template`, `PDF`, AI disclosures), and evaluation harness (`ri eval`, opt-in `--extra eval`).
- **Layer 2 — Lean Agent-First Cognitive Playbooks (16 Flat Skills + 4 Compiled 3-Host Roles):**
  - **STORM Multi-Perspective Discovery + OpenScholar 2nd-Round Gap Search** (`discover-academic-sources`, `lit-scout`): 3–5 competing lenses + TR↔EN synonym mapping driving `ri discover` & `ri tr-discover`.
  - **PaperQA2 RCS Extraction + Hidden-Flaw Audit** (`extract-paper-evidence`, `paper-reader`): Question-conditioned extraction of RQ relevance, effect sizes, design/sample, and unreported methodological flaws written to `.research/tmp/worker_<source_id>.json` and committed by the lead agent via `ri evidence add --input <file.json> --doc <doc.json>` so Python deterministically locks `page_no`/`charspan`.
  - **Host-Agent TR↔EN Semantic Reranking + Contradiction Mapping** (`synthesize-literature-claims`): Top-40 fast lexical recall reranked semantically by the host model (zero vector DB overhead) + `SUPPORTS`/`CONTRADICTS`/`QUALIFIES`/`EXTENDS` graph persisted via `ri synthesis validate` and rendered via `ri synthesis render`.
  - **Semantic Manuscript Critique + 3-Persona Parallel Adversarial Peer Review** (`write-and-publish-manuscript`, `audit-and-review-research`, `method-reviewer`, `evidence-verifier`): Treats `ri check writing` regex lint strictly as a mechanical floor while host agents audit correlation-vs-causation slips, spin/overclaim, method-to-result gaps, buried limitations, and run 3 isolated adversarial review personas + Meta-Editor synthesis.
  - Strict 5-field `agentskills.io` frontmatter, 1-level flat kebab-case directories, 3-target role compiler (`specs/roles/*.yaml` -> `.claude/agents/*.md`, `.agents/agents/*.md`, `.codex/agents/*.toml`), dual plugin packager, zero symlinks, physical mirroring, and mechanical CLI/doc grammar verification enforced by `CI-G1`..`CI-G9`.

## Quick Start

### Standalone Researcher Install (Works From Any Folder)

```bash
# 1. Install the `ri` CLI globally with bundled packs, skills, and role specs
uv tool install .
# (Alternative without uv: pip install .)

# 2. Verify environment & install 16 portable skills + 4 compiled 3-host roles globally (zero symlinks)
ri doctor --json
ri install-skills --global --include-roles --json

# 3. Initialize a clean research workspace anywhere (bilingual tr | en, zero copied motor skills)
ri init ./my-study --pack tubitak-2209a --locale tr --title "My Empirical Study" --json
ri quickstart --workspace ./my-study --json
ri status --workspace ./my-study --json
```

### Engine Contributors (Editable Checkout)

```bash
uv sync --group dev
uv run ri doctor --json
```

See [SETUP.md](SETUP.md) for Windows, macOS, Linux, optional extras (`--extra parse`, `--extra semantic`, `--extra eval`, `--extra batch`), MCP `2026-07-28` host configs, headless batch specs, and Claude Code / Codex / Antigravity setup instructions.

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

## CLI Capabilities

| Capability | Commands |
| :--- | :--- |
| **TR Ecosystem & S2** | `ri tr-discover trdizin\|trdizin-import\|dergipark-oai\|yok-plan\|yok-import\|harman-oai\|s2-batch` |
| **FTS5 & Synthesis Graph** | `ri index rebuild` · `ri index status` · `ri index query <q> [--limit 20] [--semantic]` *(use `--limit 40` for wide synthesis recall)* · `ri synthesis validate --input <f> [--out <out.md>]` · `ri synthesis render [--out <out.md>]` |
| **Extended Statistics** | `ri stats wilson\|ttest\|mannwhitney\|anova\|kruskal\|kappa\|alpha\|power (--input FILE \| --stdin)` |
| **Researcher Interop** | `ri interop zotero-pull\|zotero-push\|bbt-import\|obsidian-export\|pandoc-bundle` |
| **MCP `2026-07-28` & UI** | `ri mcp serve\|discover\|call\|generate-configs` (stdio + OAuth 2.1 Streamable HTTP `POST /mcp`, zero legacy SSE; offline MCP App `ui://research-intel/evidence-explorer`) |
| **Headless Batch Runner** | `ri batch validate --spec <file.yaml>` · `ri batch run --spec <file.yaml> [--run-id ID] [--resume]` · `ri batch status [--run-id ID]` *(opt-in `--extra batch` Prefect 3.0 wrapper)* |
| **Roles & Dual Plugins** | `ri compile-roles [--out-root DIR] [--check]` · `ri build-plugins --out DIR [--packs ID ...]` |
| **Evaluation & Migration** | `ri eval list-tasks\|metrics\|mast\|parity\|score-offline` · `ri migrate-legacy <old> --out <new> [--dry-run]` |

## Development & CI Portability Verification

```bash
uv run ruff check .
uv run pytest
uv run ri sync-adapters --check --json
uv run ri compile-roles --check --json
```

`ri sync-adapters --check` enforces all nine portability & grammar gates (`CI-G1` mirror parity, `CI-G2` zero symlinks, `CI-G3` 5-field frontmatter & macro lint, `CI-G4` 1-level flat kebab-case & zero wildcard manifests, `CI-G5` size budgets, `CI-G6` `CLAUDE.md` bridge, `CI-G7` live 3-target role compiler freshness & Antigravity tool allowlist, `CI-G8` UTF-8 no-BOM LF/`.ps1` CRLF + MIT-clean dependency hygiene, `CI-G9` mechanical CLI-vs-Skills/Checklists/Docs grammar drift & zero legacy `tools/*.py`).

## License

MIT — see [LICENSE](LICENSE).
