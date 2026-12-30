# Setup Guide — Claude Code, OpenAI Codex, and Google Antigravity

This guide configures `research-intel` (`v2.3.0`, see [CHANGELOG.md](CHANGELOG.md)) cleanly on **Windows 11**, **macOS**, and **Linux** with zero symlinks, UTF-8 determinism, lean Agent-First cognitive playbooks (zero mandatory LLM frameworks), and Python `3.11`–`3.14` compatibility.

## 1. Prerequisites

- **Python `>=3.11`** (tested on `3.11`, `3.13`, and `3.14`)
- **[uv](https://docs.astral.sh/uv/)** package manager *(or standard `pip`)*
- **Git** (standard settings; `core.symlinks` stays disabled safely because `research-intel` uses zero symlinks)
- **Optional external tools:**
  - **PDF rendering:** Microsoft Word (Windows single-pass COM via pure-CRLF `docx_to_pdf.ps1`) or LibreOffice (`soffice --headless`)
  - **Pandoc (`--citeproc`):** Optional `pandoc` binary for `ri interop pandoc-bundle <md> --execute`
  - **Zotero Desktop:** Local loopback API (`127.0.0.1:23119`) for `ri interop zotero-pull` / `ri interop zotero-push`

## 2. Install `research-intel`

### Option A — Recommended Global Researcher Install (Works in Any Folder)

Install `ri` once onto your global `PATH`; the wheel bundles `packs/`, `.agents/skills/`, `specs/roles/`, `specs/schemas/`, and `evals/datasets/` under `research_intel/_bundled/` so `ri pack list`, `ri init`, `ri eval list-tasks`, and `ri install-skills` work from any standalone research folder without needing `uv run`:

```powershell
# Windows (PowerShell 5.1+) / macOS / Linux
git clone <repo-url> research-intel
cd research-intel
uv tool install .
# Alternative without uv: pip install .

ri doctor --json
```

### Option B — Editable Engine Developer Checkout

```powershell
git clone <repo-url> research-intel
cd research-intel
uv sync --group dev
uv run ri doctor --json
```

> **Bare `ri` vs. `uv run ri`:** Standalone researcher workspaces and all portable `SKILL.md` / role prompts invoke bare `ri <cmd> --json` directly on `PATH` (required by `CI-G9`). Prefix commands with `uv run ri ...` only when running inside an un-activated editable engine checkout.

Confirm `"ok": true` and zero forbidden dependencies in `ri doctor --json`. On Windows PowerShell 5.1, `ri doctor` also checks the active Windows console output codepage (`GetConsoleOutputCP()`) and prints a hint (`chcp 65001`) if an OEM codepage is active; run `ri doctor --fix --json` inside a workspace to auto-repair missing `.research/` subdirectories or default rules paths.

### Optional Extras

All heavy or specialized dependencies stay strictly opt-in so core `research-intel` remains lightweight, zero-LLM-SDK, and Python `3.14`-ready:

| Extra | Install Command | Purpose & Notes |
| :--- | :--- | :--- |
| `parse` | `uv sync --extra parse` | Tier 2 IBM Docling ONNX (`<3.14` wheel marker; not needed on Python 3.14 where MIT-clean `pypdfium2` + `pdfplumber` handles PDFs) |
| `semantic` | `uv sync --extra semantic` | Opt-in `sqlite-vec` hybrid RRF search (`ri index query <q> --semantic`, only needed `>2,000` docs; standard studies use zero-overhead Host-Agent reranking over top-40 FTS5 hits). Also supports lazy zero-mandatory-dep pluggable dense embedders (`Model2VecEmbedder`, `FastEmbedEmbedder`, `resolve_embedder()` with deterministic Tier S0 LSA fallback) and fail-closed full-text `kind="passage"` chunking (`index/semantic_vec.py`) |
| `eval` | `uv sync --extra eval` | Inspect AI L3 trajectory evaluation runner (`ri eval`, paired with `evals/promptfoo/`) |
| `batch` | `uv sync --extra batch` | Optional lazy Prefect 3.0 `@flow` scheduler wrapping deterministic `ri batch` pipelines (`prefect>=3.0`, never imported eagerly) |

## 3. Install Portable Skills, Compiled Roles & Plugin Bundles

### Recommended Default: Global Skill & Role Installation (`--global --include-roles`)

Installs all **16 flat skills** (9 Core + 7 Pack skills across 5 Domain Packs) physically into BOTH user-global roots (zero symlinks) and, with `--include-roles` (alias `--with-roles`), compiles all **6 roles** (`prisma-screener`, `paper-reader`, `evidence-verifier`, `semantic-auditor`, `lit-scout`, `method-reviewer` -> **18 compiled targets**) into the user-global agent roots (`~/.claude/agents/`, `~/.gemini/config/agents/`, and `~/.codex/agents/`, preserving unrelated personal agents) while keeping research project repositories clean:

```bash
# Preview exact file changes without writing to disk
ri install-skills --global --include-roles --dry-run --json

# Install all 16 skills + 6 compiled 3-host roles (18 targets) globally (zero symlinks)
ri install-skills --global --include-roles --json
```

| Platform | Skills Root Read Automatically | Compiled Role Agents (`CI-G7`, 6 Roles -> 18 Targets) | `model_tier` (`fast` / `balanced` / `deep`) | Instructions Bridge |
| :--- | :--- | :--- | :--- | :--- |
| **Google Antigravity** | `~/.agents/skills/<name>/SKILL.md` | `~/.gemini/config/agents/<role>.md` *(local: `<ws>/.agents/agents/`)* | `model: flash` / `inherit` / `pro` | `AGENTS.md` |
| **OpenAI Codex** | `$HOME/.agents/skills/<name>/SKILL.md` | `~/.codex/agents/<role>.toml` *(local: `<ws>/.codex/agents/`)* | `model_reasoning_effort = "low"` / `"medium"` / `"high"` | `AGENTS.md` + `.codex/config.toml` |
| **Claude Code** | `~/.claude/skills/<name>/SKILL.md` *(physical mirror)* | `~/.claude/agents/<role>.md` *(local: `<ws>/.claude/agents/`)* | `model: haiku` / `sonnet` / `opus` | `CLAUDE.md` (`@AGENTS.md`) |

- Verify an existing global installation without writing:
  ```bash
  ri install-skills --global --include-roles --check --json
  ```
- Install only specific packs alongside the 9 Core skills (or into a custom `--home` directory):
  ```bash
  ri install-skills --global --packs tubitak-2209a literature-review --json
  ```

### Optional Project-Local Sync, 3-Target Role Compilation & Dual Plugin Packaging

```bash
# Self-contained team workspace (local skills + compiled 3-host roles)
ri install-skills --local --include-roles --workspace /path/to/my-study --json
ri sync-adapters --check --workspace /path/to/my-study --json

# Or compile 6 neutral role specs (specs/roles/*.yaml -> 18 targets) into any target root directly
ri compile-roles --out-root /path/to/my-study --json
ri compile-roles --out-root /path/to/my-study --check --json

# Build dual zero-symlink plugin bundles with SHA-256 manifest:
#   agent-plugin/ (Agent Plugins v1.0.0: plugin.json + skills/ + compiled agents/ & agents/codex/ + AGENTS.md + mcp_config.json + codex/mcp_research_intel.toml)
#   claude-plugin/ (.claude-plugin/ + skills/ + compiled agents/ + AGENTS.md + .mcp.json & mcp_config.json)
ri build-plugins --out ./dist/plugins --json
```

### Shell Completions & HTTP Cache Maintenance (`ri completion`, `ri cache`)

Generate tab-completion scripts directly from the live CLI parser, and inspect or safely prune `.research/cache/*.json` (DNS-pinning `PinnedPublicTransport`, ETag/`If-None-Match` `304` refresh, 1h negative `404`/`410` cache, and bounded 64-hex LRU eviction):

```bash
# Generate live-parser shell completions for bash, zsh, or PowerShell
ri completion bash --out ~/.local/share/bash-completion/completions/ri
ri completion zsh --out ~/.zsh/completions/_ri
ri completion powershell --out ./ri-completion.ps1

# Inspect disposable HTTP cache disk usage & age distribution, or safely prune old/oversized entries
ri cache status --workspace ./my-study --json
ri cache prune --older-than-days 7 --max-mb 100 --dry-run --workspace ./my-study --json
ri cache prune --older-than-days 7 --workspace ./my-study --json
```

## 4. MCP `2026-07-28` Server & Offline Evidence Explorer (`ui://`)

`research-intel` ships a **Thin Dual-Surface MCP `2026-07-28` Server** wrapping the exact same Layer 0 kernel (5 coarse-grained tools: `discover_sources`, `verify_catalog`, `query_evidence`, `audit_workspace`, `export_artifact`; zero legacy `2024-11-05` SSE) plus:
- **`SEP-2640` Skills:** `skills/list`, `skills/get`, and `skill://<name>` resources (`io.modelcontextprotocol/skills`).
- **`SEP-2663` Async Tasks:** `tasks/list` and `tasks/get` exposing secret-redacted `ri batch` checkpoints (`io.modelcontextprotocol/tasks`).
- **RFC 9728 OAuth Protected Resource Metadata & `SEP-2243` Routing Headers:** `GET /.well-known/oauth-protected-resource` plus strict `Mcp-Method` / `Mcp-Name` header verification on Streamable HTTP (`POST /mcp`).
- **Offline MCP Apps UI:** `ui://research-intel/evidence-explorer` (strict `default-src 'none'` CSP, zero external CDNs).

```bash
# Inspect MCP 2026-07-28 server/discover manifest (tools, SEP-2640 skills, SEP-2663 tasks, ui:// resource)
ri mcp discover --workspace ./my-study --json

# Direct CLI-to-MCP tool parity invocation (UTF-8 --input or --stdin)
ri mcp call audit_workspace --workspace ./my-study --json

# Generate or verify deterministic 3-host MCP configs (.mcp.json, .agents/mcp_config.json, .codex/mcp_research_intel.toml)
ri mcp generate-configs --out-root ./my-study --transport stdio --json
ri mcp generate-configs --out-root ./my-study --transport stdio --check --json

# Run local stdio MCP server (pinned workspace boundary)
ri mcp serve --transport stdio --workspace-root ./my-study

# Or run Streamable HTTP (POST /mcp + GET /.well-known/oauth-protected-resource) with OAuth 2.1 Bearer authentication
ri mcp serve --transport http --host 127.0.0.1 --port 8765 --require-auth --workspace-root ./my-study
```

## 5. Optional Headless Layer 0 Batch Runner (`ri batch`)

Run unattended, deterministic Layer 0 verification/indexing/export pipelines (`verify_catalog`, `rebuild_index`, `check_gates`, `check_privacy`, `mast_scan`, `export_disclosure`, `export_bib`) with zero LLM calls and SHA-256 checkpointed `--resume` under `.research/batch-runs/`:

```bash
# Validate a declarative YAML/JSON batch pipeline spec
ri batch validate --spec ./nightly-audit.yaml --workspace ./my-study --json

# Execute or resume a checkpointed batch run
ri batch run --spec ./nightly-audit.yaml --workspace ./my-study --json
ri batch run --spec ./nightly-audit.yaml --run-id <run_id> --resume --workspace ./my-study --json

# Inspect persisted batch run checkpoints
ri batch status --workspace ./my-study --json
```

Install `uv sync --extra batch` only if you want to schedule these deterministic pipelines through Prefect 3.0 (`research_intel.batch.prefect_flow.build_prefect_flow`).

## 6. Initialize or Migrate a Research Workspace

### New Workspace (5 Built-In Domain Packs + Zero-Python Custom Declarative Packs)

Built-in packs (`ri pack list --json`): `tubitak-2209a`, `literature-review`, `journal-article`, `thesis`, `grant-proposal`. Each pack automatically populates its real `default_rules`, initial `pack_stage`, and dynamic `ri pack check --stage <stage>` validation. Passing `--locale tr --with-templates` seeds localized Turkish `.tr.md` starter templates across all five packs (`review-protocol.tr.md`, `systematic-review.tr.md`, `imrad-manuscript.tr.md`, `response-to-reviewers.tr.md`, `thesis-outline.tr.md`, `grant-proposal.tr.md`, plus TÜBİTAK 2209-A Turkish templates).

You can also add **Zero-Python Declarative Custom User Packs** purely as JSON under `<workspace>/.research/packs/<pack_id>/` or `~/.research-intel/packs/<pack_id>/` (precedence: workspace > user > built-in; zero arbitrary user Python execution, validated against the **10 Draft 2020-12 JSON Schemas** under `specs/schemas/`, including `specs/schemas/pack.schema.json`), then validate and enable via `ri pack validate <pack_id> --json` and `ri pack enable <pack_id> --json`.

```bash
# Turkish TÜBİTAK 2209-A workspace (pass --with-templates to seed starter drafts)
ri init ./my-2209a-study --pack tubitak-2209a --locale tr --title "Çalışma Başlığı" --with-templates --json
ri quickstart --workspace ./my-2209a-study --json

# PRISMA 2020 systematic literature review (EN or TR; --locale tr --with-templates seeds Turkish .tr.md templates)
ri init ./my-prisma --pack literature-review --locale tr --title "Sistematik Derleme" --with-templates --json

# IMRaD journal article, graduate thesis, or international grant proposal (all support --locale tr --with-templates)
ri init ./my-paper --pack journal-article --locale en --title "Empirical Study" --with-templates --json
```

### Migrate a Legacy `tubitak-2209a-kit` v0.1.x Project

Legacy migration imports bibliographic records with `retraction_status: "unchecked"` and zero claims initially; run `ri verify catalog` before checking Capability Gates (note that `CG3`/`CG4` remain pending until full-text evidence spans and entailed claims are added):

```bash
ri migrate-legacy ./old-2209a-repo --out ./migrated-study --dry-run --json
ri migrate-legacy ./old-2209a-repo --out ./migrated-study --json
ri verify catalog --workspace ./migrated-study --json
ri check gates --workspace ./migrated-study --json
```

### PRISMA 2020 / RAISE (2025/2026) Dual-Screening, Appraisal/GRADE, Meta-Analysis, Graph Analytics & Pre-Submission Audits

Run isolated dual-screener PRISMA 2020 + RAISE (2025/2026) + Cochrane/Campbell/JBI/CEE 2025 workflows (`prisma-screener` slots `a` & `b` with optional leak-free SAFE priority ranking + mandatory human conflict resolution), critical appraisal & GRADE certainty (RoB 2, ROBINS-I v2, QUADAS-2, bilingual SoF tables & Okabe-Ito plots), deterministic meta-analysis, synthesis graph SPOF analytics, and pre-submission forensic (15 checks incl. SPRITE, Carlisle-Stouffer, PORT), Hijacked Journal advisory guard, living-watch, claim-drift, hash-chained provenance, and 4-class citation-context audits:

```bash
# PRISMA 2020 / RAISE isolated dual-screening (optional --prioritize), human tie-break, SAFE/hypergeometric stats & flow export
ri screen init-rubric --input ./rubric.json --workspace ./my-prisma --json
ri screen prepare --stage title_abstract --slot a --batch-size 25 --prioritize --ranker auto --workspace ./my-prisma --json
ri screen prepare --stage title_abstract --slot b --batch-size 25 --prioritize --ranker auto --workspace ./my-prisma --json
ri screen record --input ./.research/screening/batch-a.votes.json --workspace ./my-prisma --json
ri screen record --input ./.research/screening/batch-b.votes.json --workspace ./my-prisma --json
ri screen resolve --input ./human-resolutions.json --workspace ./my-prisma --json
ri screen stats --stage title_abstract --target-recall 0.95 --workspace ./my-prisma --json
ri export prisma-flow --format both --locale auto --strict --workspace ./my-prisma --json

# Critical appraisal (RoB 2 / ROBINS-I v2 / QUADAS-2), Okabe-Ito plots & GRADE Summary-of-Findings
ri appraisal record --input ./appraisals.json --workspace ./my-prisma --json
ri appraisal list --tool rob2 --workspace ./my-prisma --json
ri appraisal plot --tool rob2 --locale en --traffic-light-out ./outputs/figures/rob2_traffic --summary-out ./outputs/figures/rob2_summary --workspace ./my-prisma --json
ri appraisal grade --input ./grade_inputs.json --sof-out ./outputs/tables/grade-sof.md --locale en --out ./analysis/grade.json --workspace ./my-prisma --json

# Deterministic meta-analysis (REML/DL/PM/SJ + mKH + Okabe-Ito forest/funnel bundles) & synthesis graph SPOF analytics
ri stats meta --input ./studies.json --measure auto --estimator reml --ci mkh --forest-out ./outputs/figures/forest --funnel-out ./outputs/figures/funnel --workspace ./my-prisma --json
ri synthesis analyze --top 10 --workspace ./my-paper --json

# Pre-submission forensic stats-integrity (15 checks incl. statcheck/GRIM/A-GRIMMER/DEBIT/Bhatia-Davis/group_t/ANCHOR/tortured/dup/SPRITE/Carlisle-Stouffer/PORT), living-watch, claim-drift, unified check all & entailment/citation-context
ri check stats-integrity --scale-min 1 --scale-max 5 --strict --workspace ./my-paper --json
ri check stats-integrity --input ./forensics.json --checks sprite carlisle_stouffer port --scale-min 1 --scale-max 5 --strict --workspace ./my-paper --json
ri check living-watch --sync-retractions --strict --workspace ./my-paper --json
ri check claim-drift --prepare-drift-packet --strict --workspace ./my-paper --json
# Unified pre-submission sweep (CG1..CG5, privacy, consistency, writing, stats-integrity, claim-drift, offline living-watch, SHA-256 provenance-chain; optional --skip <check>)
ri check all --strict --workspace ./my-paper --json
ri audit record-entailment --input ./.research/entailment/batch-a.verdict.json --compare-input ./.research/entailment/batch-b.verdict.json --strict --workspace ./my-paper --json
ri audit prepare-citation-context --batch-size 25 --workspace ./my-paper --json
ri audit record-citation-context --input ./.research/citation_context/labels.json --strict --workspace ./my-paper --json
```

## 7. Optional Environment Variables (Zero-Key Day-1 Ready)

`research-intel` runs out of the box with **zero API keys** via Crossref Polite, Europe PMC, arXiv, TR Dizin JSON, DergiPark OAI-PMH, **OpenCitations Index v2 CC0** snowball fallback (`ri discover snowball`), graceful OpenAlex fallback (including GROBID TEI-XML & credit cost estimation on `*.openalex.org`), and the curated offline Retraction Watch **Hijacked Journal Guard** (`HIJACKED_JOURNAL_SUSPECTED` advisory in `ri verify source` / `ri verify catalog`, with optional `.research/cache/hijacked_journals.csv` overlay). All outbound requests use DNS-pinning `PinnedPublicTransport` against DNS-rebinding SSRF. Optional environment variables (never committed to Git or logged in `.research/cache/` or `logs/provenance.jsonl`):

- `OPENALEX_API_KEY` *(optional)*: Sent strictly via `Authorization: Bearer <key>` header to verified `https://*.openalex.org` hosts.
- `S2_API_KEY` *(optional)*: Semantic Scholar API key sent strictly via `x-api-key` header for `ri tr-discover s2-batch`.
- `RESEARCH_INTEL_MAILTO` *(optional)*: Contact email for Crossref Polite pool.
- `ZOTERO_API_KEY` *(optional)*: Used only for explicit Zotero 10+ write calls (`ri interop zotero-push --confirm-write`).
- `RI_MCP_AUTH_TOKEN` *(optional)*: Bearer token verified by `ri mcp serve --transport http --require-auth`.

PowerShell session example:

```powershell
$env:OPENALEX_API_KEY = "your-key-here"
```

## 8. Windows 11 & Agent Sandbox Notes

1. **PowerShell 5.1 Structured Input:** Always pass JSON payloads through `--input <file.json>` or `--stdin` (UTF-8) instead of inline shell JSON arguments.
2. **Codex MXC, Antigravity AppContainer & `packet_write_cli` Sandboxes:** Disposable caches, SQLite FTS5 index (`.research/index.db`), SHA-256 review packets (`.research/screening/`, `.research/entailment/`, `.research/citation_context/`, `.research/drift/`), batch run checkpoints (`.research/batch-runs/`), and temp payloads stay strictly inside `<workspace>/.research/` (git-ignored). The 4 fast packet roles (`prisma-screener`, `paper-reader`, `evidence-verifier`, `semantic-auditor`) use `packet_write_cli` (forbidding `edit_file`/`Edit` and restricting writes solely to `.research/`), while `lit-scout` and `method-reviewer` remain strictly `read_only_cli`.
3. **Engine Contributors:** Edit Core skills only under `.agents/skills/`, Pack skills only under `packs/<id>/skills/`, and role specs only under `specs/roles/` (always writing bare `ri` in portable skills and role prompts), then regenerate mirrors and run the one-command local verification script (`./scripts/verify-local.sh` runs `ruff`, optional `mypy`, `pytest`, `ri compile-roles --check --json`, and `ri sync-adapters --check --json`):
   ```bash
   uv run ri compile-roles --json
   uv run ri sync-adapters --local --json
   ./scripts/verify-local.sh
   ```
