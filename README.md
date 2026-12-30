# Research Intelligence Kit (`research-intel`)

**Deterministic, evidence-grounded Research Intelligence Operating System** built for zero vendor lock-in across **Claude Code**, **OpenAI Codex**, and **Google Antigravity** (Windows 11 CPU-first, macOS, Linux; Python `>=3.11` including `3.14`).

`research-intel` keeps cognitive research intelligence **lean and bloat-free**: zero PydanticAI, LangChain, CrewAI, or heavy LLM SDKs in Python. Instead, a deterministic Python kernel enforces the fail-closed scientific safety floor while strong Host Agents execute structured cognitive playbooks.

## Architecture at a Glance

- **Layer 0 — Deterministic Python Kernel (`src/research_intel/`, CLI `ri`):** Zero LLM API calls inside Python.
  - **Discovery, Verification & Living Watch:** Concurrent Zero-Key Day-1 discovery (OpenAlex with GROBID TEI-XML & credit cost estimation, Crossref Polite, Europe PMC, arXiv) + ASySD deduplication, OpenCitations Index v2 CC0 zero-key snowball fallback (`ri discover snowball`), DNS-pinning `PinnedPublicTransport` (anti-DNS-rebinding TOCTOU SSRF), ETag/`If-None-Match` `304` + 1h negative `404`/`410` + bounded LRU HTTP cache (`ri cache status` / `ri cache prune`), Turkish ecosystem connectors (`ri tr-discover`: TR Dizin paced JSON + CSV/XLSX, DergiPark OAI-PMH v2.0, YÖK Tez HITL, ULAKBİM Harman) + Semantic Scholar batch, Layer A reconciliation, offline Retraction Watch + curated offline **Hijacked Journal Guard** (`HIJACKED_JOURNAL_SUSPECTED` advisory with optional `.research/cache/hijacked_journals.csv` overlay), Preprint-to-VoR resolution, and 5-hop retraction/EoC/VoR impact tracing (`ri check living-watch`).
  - **Ingestion, Indexing, Graphs, Meta-Analysis, Appraisal & Forensic Integrity:** MIT-clean XY-Cut++ PDF (`pypdfium2` + `pdfplumber`) & JATS XML ingestion with deterministic 4-stage `page_no`/`charspan` span locking, optional `--extra parse` IBM Docling ONNX (`<3.14`), incremental Turkish-folded search + disposable SQLite FTS5 (`ri index`, opt-in `--extra semantic` `sqlite-vec`, plus zero-mandatory-dep pluggable dense embedder adapters `Model2VecEmbedder`/`FastEmbedEmbedder`/`resolve_embedder()` with Tier S0 LSA fallback and fail-closed `kind="passage"` full-text chunking), fail-closed **Argument & Contradiction Graph** validator/renderer/analytics (`ri synthesis validate` / `ri synthesis render` / `ri synthesis analyze` — Brandes centrality, Support PageRank, `contested_index`, Retraction SPOF blast radius), deterministic statistics & meta-analysis (`ri stats`, including `ri stats meta` REML/DL/PM/SJ, modified Hartung-Knapp CI, Egger/Begg/trim-and-fill, Okabe-Ito forest/funnel plots), deterministic **Critical Appraisal & GRADE Certainty** (`ri appraisal record|list|grade|plot` — Cochrane RoB 2, ROBINS-I v2, QUADAS-2, bilingual GRADE Summary-of-Findings tables, and Okabe-Ito Traffic-Light/Summary Bar 4-file plot bundles), 15 clean-room MIT forensic checks (`ri check stats-integrity` — `statcheck`, GRIM/A-GRIMMER, sums, df, `claim_numbers`, DEBIT, Bhatia-Davis, group-t/SD-vs-SE, ANCHOR, tortured phrases, duplicate stats, **SPRITE**, advisory **Carlisle-Stouffer**, and **PORT** PSD correlation matrices), zero-LLM draft-vs-claim provenance drift (`ri check claim-drift`), SHA-256 hash-chained provenance + unified `ri check all`, and SHA-256 tamper-sealed review packets (`.research/screening/`, `.research/entailment/`, `.research/citation_context/`, `.research/drift/`).
  - **Governance, Custom Packs, Schemas, PRISMA Screening, Interop, MCP `2026-07-28`, Batch & Exports:** 5 non-linear Core Capability Gates (`CG1`..`CG5`), **5 Built-In Domain Packs** (with Turkish `.tr.md` starter templates across all packs) + **Zero-Python Declarative Custom User Packs** (`.research/packs/` & `~/.research-intel/packs/`), **10 Draft 2020-12 JSON Schemas** (`specs/schemas/`), PRISMA 2020 + RAISE (2025/2026) + Cochrane/Campbell/JBI/CEE 2025 isolated dual-screening ledger, leak-free SAFE active-learning priority screening (`ri screen prepare --prioritize`) & hypergeometric stopping telemetry (`ri screen stats --target-recall R`) + Mermaid/SVG flow export (`ri export prisma-flow`), 4-class citation context ledger (`ri audit prepare-citation-context` / `ri audit record-citation-context`), Zotero/BBT/Obsidian/Pandoc interop (`ri interop`), Thin Dual-Surface **MCP `2026-07-28`** server (`ri mcp` with `SEP-2640` `skills/*` + `skill://`, `SEP-2663` `tasks/*`, RFC 9728 `/.well-known/oauth-protected-resource`, `SEP-2243` `Mcp-Name`, and offline MCP App `ui://research-intel/evidence-explorer`), **Optional Headless Batch Runner** (`ri batch`, optional `--extra batch` Prefect 3.0), live-parser shell completions (`ri completion bash|zsh|powershell`), Dual Plugin Bundles (`agents/` + `AGENTS.md` + `mcp_config.json`), privacy-scrubbed PROV-O provenance, multi-format exports (`BibTeX`, `CSL-JSON`, `citations`, `XLSX`, `DOCX` with `--template`, `PDF`, AI disclosures), and evaluation harness (`ri eval`, opt-in `--extra eval`).
- **Layer 1 — Parallel `fast` / `balanced` Host Subagents (16 Flat Skills + 6 Compiled 3-Host Roles):**
  - **PRISMA 2020 / RAISE (2025/2026) / Cochrane-Campbell-JBI-CEE 2025 Context-Isolated Dual Screening** (`literature-review-run-prisma`, `prisma-screener`, `fast`): Parallel independent slot `a` (high-sensitivity) and slot `b` (strict PICO/SPIDER) screening over `.research/screening/` SHA-256 packets with optional leak-free priority ranking (`--prioritize`), Cohen's kappa, PABAK, Gwet's AC1, and advisory SAFE + hypergeometric stopping telemetry (`ri screen stats --target-recall R`).
  - **PaperQA2 RCS Extraction + Hidden-Flaw Audit** (`extract-paper-evidence`, `paper-reader`, `fast`): Question-conditioned extraction of RQ relevance, effect sizes, design/sample, and unreported methodological flaws written to `.research/tmp/worker_<source_id>.json` and committed via `ri evidence add --input <file.json> --doc <doc.json>`.
  - **Isolated Layer B Entailment & 4-Class Citation / Claim-Drift Semantic Audit** (`audit-and-review-research`, `evidence-verifier`, `semantic-auditor`, `fast`): Context-isolated entailment (`ri audit prepare-entailment` / `ri audit record-entailment` with optional dual-pass cross-check), 4-class citation polarity verification (`supporting`/`contrasting`/`method_borrowed`/`background`), and semantic paraphrase cross-checks over `.research/drift/` packets.
  - **STORM Multi-Perspective Discovery + OpenScholar 2nd-Round Gap Search** (`discover-academic-sources`, `lit-scout`, `balanced`): 3–5 competing lenses + TR↔EN synonym mapping driving `ri discover` & `ri tr-discover`.
- **Layer 2 — High-Reasoning `deep` Referee & Lead Synthesis:**
  - **Escalation Referee & Cross-Study Synthesis** (`synthesize-literature-claims`, `method-reviewer`, `deep`): Resolves low-density/multi-table PDF ambiguities, split entailment/screening verdicts, and borderline `claim-drift` escalations; executes Host-Agent TR↔EN semantic reranking over top-40 FTS5 hits + `SUPPORTS`/`CONTRADICTS`/`QUALIFIES`/`EXTENDS` graph validation & analytics (`ri synthesis validate` / `ri synthesis render` / `ri synthesis analyze`).
  - **5-Axis Semantic Manuscript Critique, 3-Persona Adversarial Peer Review & Human Tie-Breaks** (`write-and-publish-manuscript`, `audit-and-review-research`, `method-reviewer`, `deep`): Pairs `ri check writing` mechanical floor with correlation-vs-causation, spin/overclaim, method-to-result, and limitation audits, 3 isolated adversarial review personas + Meta-Editor synthesis, and mandatory **human** PRISMA conflict resolution (`ri screen resolve`).
  - Strict 5-field `agentskills.io` frontmatter, 1-level flat kebab-case directories, 3-target `model_tier`-aware role compiler (`specs/roles/*.yaml` -> 18 targets: local `.claude/agents/*.md`, `.agents/agents/*.md`, `.codex/agents/*.toml`; global `~/.claude/agents/`, `~/.gemini/config/agents/`, `~/.codex/agents/`), dual plugin packager, zero symlinks, physical mirroring, and mechanical CLI/doc grammar verification enforced by `CI-G1`..`CI-G9`.

## Quick Start

### Standalone Researcher Install (Works From Any Folder)

```bash
# 1. Install the `ri` CLI globally with bundled packs, skills, and role specs
uv tool install .
# (Alternative without uv: pip install .)

# 2. Verify environment & install 16 portable skills + 6 compiled 3-host roles globally
#    (~/.claude/agents, ~/.gemini/config/agents, ~/.codex/agents; zero symlinks)
ri doctor --json
ri install-skills --global --include-roles --json

# 3. Initialize a clean research workspace anywhere (bilingual tr | en, zero copied motor skills)
ri init ./my-study --pack tubitak-2209a --locale tr --title "My Empirical Study" --json
ri quickstart --workspace ./my-study --json
ri status --workspace ./my-study --json
```

> **Bare `ri` CLI Convention:** Standalone researchers and all portable `SKILL.md` / role prompts invoke bare `ri <cmd> --json` directly on `PATH`. Use `uv run ri <cmd> --json` only inside an un-activated editable engine checkout.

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

## Six Compiled 3-Host Roles & `model_tier` Mapping (`CI-G7`)

| Role (`specs/roles/*.yaml`) | `model_tier` | Claude Code (`.claude/agents/*.md`) | Google Antigravity (`.agents/agents/*.md` \| global `~/.gemini/config/agents/*.md`) | OpenAI Codex (`.codex/agents/*.toml`) | Profile & Primary Responsibility |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `prisma-screener` | `fast` | `model: haiku` | `model: flash` | `model_reasoning_effort = "low"` | `packet_write_cli` — Context-isolated PRISMA slot `a`/`b` dual screening (`.research/screening/`) |
| `paper-reader` | `fast` | `model: haiku` | `model: flash` | `model_reasoning_effort = "low"` | `packet_write_cli` — PaperQA2 RCS extraction & flaw audit (`.research/tmp/`) |
| `evidence-verifier` | `fast` | `model: haiku` | `model: flash` | `model_reasoning_effort = "low"` | `packet_write_cli` — Isolated Layer B entailment & dual-pass cross-check (`.research/entailment/`) |
| `semantic-auditor` | `fast` | `model: haiku` | `model: flash` | `model_reasoning_effort = "low"` | `packet_write_cli` — 4-class citation context & `claim-drift` paraphrase check (`.research/citation_context/`, `.research/drift/`) |
| `lit-scout` | `balanced` | `model: sonnet` | `model: inherit` | `model_reasoning_effort = "medium"` | `read_only_cli` — STORM TR/EN multi-perspective literature discovery |
| `method-reviewer` | `deep` | `model: opus` | `model: pro` | `model_reasoning_effort = "high"` | `read_only_cli` — Escalation referee & 3-Persona adversarial peer review |

## CLI Capabilities

| Capability | Commands |
| :--- | :--- |
| **TR Ecosystem & S2** | `ri tr-discover trdizin\|trdizin-import\|dergipark-oai\|yok-plan\|yok-import\|harman-oai\|s2-batch` |
| **PRISMA Dual-Screening & Flow** | `ri screen init-rubric (--input FILE \| --stdin)` · `ri screen prepare --stage title_abstract\|full_text --slot a\|b [--batch-size N] [--auto-advance-uncertain] [--prioritize] [--ranker auto\|cnb\|logreg\|rubric]` · `ri screen record (--input FILE \| --stdin)` · `ri screen resolve (--input FILE \| --stdin)` · `ri screen stats [--stage title_abstract\|full_text] [--target-recall R]` *(SAFE + hypergeometric stopping telemetry; PRISMA 2020 + RAISE 2025/2026 + Cochrane/Campbell/JBI/CEE 2025)* · `ri export prisma-flow [--format mermaid\|svg\|both\|json] [--locale auto\|tr\|en] [--out PATH] [--strict]` |
| **Ingest, FTS5 & Synthesis Graph** | `ri ingest pdf\|jats <path> --source-id <id> --out <out.doc.json> [--no-catalog-update]` · `ri index rebuild` · `ri index status` · `ri index query <q> [--limit 20] [--semantic] [--include-excluded]` *(use `--limit 40` for wide synthesis recall)* · `ri synthesis validate --input <f> [--out <out.md>]` · `ri synthesis render [--out <out.md>]` · `ri synthesis analyze [--input FILE] [--stdin] [--top N]` *(Brandes centrality, Support PageRank, `contested_index`, Retraction SPOF blast radius)* |
| **Forensic & Provenance Integrity** | `ri check stats-integrity [--docs FILE ...] [--input FILE] [--stdin] [--claims] [--update-claims] [--checks CHECK ...] [--lang tr\|en\|auto] [--scale-min LOWER --scale-max UPPER] [--binary] [--strict]` *(15 checks: statcheck, GRIM/A-GRIMMER, sums, df, claim_numbers, `debit`, `bhatia_davis`, `group_t`, `anchor`, `tortured_phrases`, `duplicate_stats`, `sprite`, `carlisle_stouffer`, `port`)* · `ri check living-watch [--sync-retractions] [--online] [--all-flagged] [--report-md PATH] [--strict]` · `ri check claim-drift [--docs FILE ...] [--prepare-drift-packet] [--strict]` · `ri check all [--skip CHECK] [--strict]` *(runs CG1..CG5, privacy, consistency, writing, `stats-integrity`, `claim-drift`, offline `living-watch`, and SHA-256 `provenance-chain`)* |
| **Critical Appraisal & GRADE** | `ri appraisal record (--input FILE \| --stdin)` · `ri appraisal list [--tool rob2\|robins_i_v2\|quadas2] [--all-history]` · `ri appraisal grade (--input FILE \| --stdin) [--sof-out PATH] [--locale tr\|en] [--out OUT]` · `ri appraisal plot [--traffic-light-out PATH] [--summary-out PATH] [--tool rob2\|robins_i_v2\|quadas2] [--locale tr\|en]` *(Cochrane RoB 2, ROBINS-I v2, QUADAS-2, GRADE SoF tables & Okabe-Ito 4-file plot bundles)* |
| **Entailment & Citation Context** | `ri audit prepare-entailment [--batch-size N]` · `ri audit record-entailment (--input FILE \| --stdin) [--compare-input FILE] [--strict]` · `ri audit prepare-citation-context [--docs FILE ...] [--batch-size N]` · `ri audit record-citation-context (--input FILE \| --stdin) [--strict]` |
| **Extended Statistics & Meta-Analysis** | `ri stats wilson\|ttest\|mannwhitney\|anova\|kruskal\|kappa\|alpha\|power\|holm\|mcnemar (--input FILE \| --stdin)` · `ri stats meta (--input FILE \| --stdin) [--measure auto\|generic\|smd\|md\|log_or\|log_rr\|rd\|fisher_z] [--estimator dl\|pm\|reml\|sj] [--ci mkh\|wald] [--forest-out PATH] [--funnel-out PATH]` |
| **Researcher Interop** | `ri interop zotero-pull\|zotero-push\|bbt-import\|obsidian-export\|pandoc-bundle` |
| **MCP `2026-07-28` & UI** | `ri mcp serve\|discover\|call\|generate-configs` (stdio + OAuth 2.1 Streamable HTTP `POST /mcp` & RFC 9728 `/.well-known/oauth-protected-resource`, `SEP-2243` `Mcp-Method`/`Mcp-Name`, `SEP-2640` `skills/*` + `skill://`, `SEP-2663` `tasks/*`, zero legacy SSE; offline MCP App `ui://research-intel/evidence-explorer`) |
| **Headless Batch Runner** | `ri batch validate --spec <file.yaml>` · `ri batch run --spec <file.yaml> [--run-id ID] [--resume]` · `ri batch status [--run-id ID]` *(opt-in `--extra batch` Prefect 3.0 wrapper)* |
| **Shell Completions & Cache** | `ri completion bash\|zsh\|powershell [--out PATH]` · `ri cache status` · `ri cache prune [--older-than-days N] [--max-mb M] [--dry-run]` *(ETag/304 + 1h negative cache + bounded LRU)* |
| **Roles & Dual Plugins** | `ri compile-roles [--out-root DIR] [--check]` · `ri build-plugins --out DIR [--packs ID ...]` *(bundles `skills/`, compiled `agents/`, `AGENTS.md`, `mcp_config.json`, `.mcp.json` / `codex/mcp_research_intel.toml`, and `manifest.sha256.json`)* |
| **Evaluation & Migration** | `ri eval list-tasks\|metrics\|mast\|parity\|score-offline` · `ri migrate-legacy <old> --out <new> [--dry-run]` |

## Development & CI Portability Verification

```bash
# One-command local gate runner (ruff, optional mypy, pytest, compile-roles --check, sync-adapters --check)
./scripts/verify-local.sh

# Or run individual checks:
uv run ruff check .
uv run pytest
uv run ri sync-adapters --check --json
uv run ri compile-roles --check --json
```

`ri sync-adapters --check` enforces all nine portability & grammar gates (`CI-G1` mirror parity, `CI-G2` zero symlinks, `CI-G3` 5-field frontmatter & macro lint, `CI-G4` 1-level flat kebab-case & zero wildcard manifests, `CI-G5` size budgets, `CI-G6` `CLAUDE.md` bridge, `CI-G7` live 3-target role compiler freshness & Antigravity tool allowlist, `CI-G8` UTF-8 no-BOM LF/`.ps1` CRLF + MIT-clean dependency hygiene, `CI-G9` mechanical CLI-vs-Skills/Checklists/Docs grammar drift & zero legacy `tools/*.py`). Canonical JSON contracts are published as **10 Draft 2020-12 JSON Schemas** under `specs/schemas/`.

## Release Notes

See [CHANGELOG.md](CHANGELOG.md) for full **`v2.3.0`** release notes (including `SCHEMA_VERSION = "2.0.0"` backward compatibility, zero new mandatory runtime dependencies, and full quality/coverage/mutation verification metrics).

## License

MIT — see [LICENSE](LICENSE).
