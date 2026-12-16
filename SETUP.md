# Setup Guide (v2.0.0) — Claude Code, OpenAI Codex, and Google Antigravity

This guide configures `research-intel` v2.0.0 cleanly on **Windows 11**, **macOS**, and **Linux** with zero symlinks, UTF-8 determinism, lean Agent-First cognitive playbooks (zero mandatory LLM frameworks), and Python `3.11`–`3.14` compatibility.

## 1. Prerequisites

- **Python `>=3.11`** (tested on `3.11`, `3.13`, and `3.14`)
- **[uv](https://docs.astral.sh/uv/)** package manager
- **Git** (standard settings; `core.symlinks` stays disabled safely because `research-intel` uses zero symlinks)
- **Optional external tools:**
  - **PDF rendering:** Microsoft Word (Windows single-pass COM via pure-CRLF `docx_to_pdf.ps1`) or LibreOffice (`soffice --headless`)
  - **Pandoc (`--citeproc`):** Optional `pandoc` binary for `ri interop pandoc-bundle --execute`
  - **Zotero Desktop:** Local loopback API (`127.0.0.1:23119`) for `ri interop zotero-pull` / `zotero-push`

## 2. Install `research-intel`

### Core + Dev Dependencies (Python 3.11–3.14)

```powershell
# Windows (PowerShell 5.1+) / macOS / Linux
git clone <repo-url> research-intel
cd research-intel
uv sync --group dev
uv run ri doctor --json
```

Confirm `"ok": true`, zero forbidden dependencies, and UTF-8 stdio in `ri doctor --json`.

### Optional v2.0.0 Extras

All heavy or specialized dependencies stay strictly opt-in so core `research-intel` remains lightweight, zero-LLM-SDK, and Python `3.14`-ready:

| Extra | Install Command | Purpose & Notes |
| :--- | :--- | :--- |
| `parse` | `uv sync --extra parse` | Tier 2 IBM Docling ONNX (`<3.14` wheel marker) for complex multi-column/table PDFs |
| `semantic` | `uv sync --extra semantic` | Opt-in `sqlite-vec` hybrid RRF search (`ri index query --semantic`, only needed `>2,000` docs; standard studies use zero-overhead Host-Agent reranking over top-40 FTS5 hits) |
| `eval` | `uv sync --extra eval` | Inspect AI L3 trajectory evaluation runner (`ri eval`, paired with `evals/promptfoo/`) |
| `batch` | `uv sync --extra batch` | Optional lazy Prefect 3.0 `@flow` scheduler wrapping deterministic `ri batch` pipelines (`prefect>=3.0`, never imported eagerly) |

## 3. Install Portable Skills, Compiled Roles & Plugin Bundles

### Recommended Default: Global Skill Installation (`--global`)

Installs all **16 flat skills** (9 Core + 7 Pack skills across 5 Domain Packs) physically into BOTH user-global roots (zero symlinks) while keeping research project repositories clean:

```bash
uv run ri install-skills --global --json
```

| Platform | Skills Root Read Automatically | Compiled Role Agents (`CI-G7`) | Instructions Bridge |
| :--- | :--- | :--- | :--- |
| **Google Antigravity** | `~/.agents/skills/<name>/SKILL.md` | `.agents/agents/<role>.md` | `AGENTS.md` |
| **OpenAI Codex** | `$HOME/.agents/skills/<name>/SKILL.md` | `.codex/agents/<role>.toml` | `AGENTS.md` |
| **Claude Code** | `~/.claude/skills/<name>/SKILL.md` *(physical mirror)* | `.claude/agents/<role>.md` | `CLAUDE.md` (`@AGENTS.md`) |

- Verify an existing global installation without writing:
  ```bash
  uv run ri install-skills --global --check --json
  ```
- Install only specific packs alongside the 9 Core skills (or into a custom `--home` directory):
  ```bash
  uv run ri install-skills --global --packs tubitak-2209a literature-review --json
  ```

### Optional Project-Local Sync, 3-Target Role Compilation & Dual Plugin Packaging

```bash
# Self-contained team workspace (local .agents/skills + .claude/skills physical mirror)
uv run ri sync-adapters --local --workspace /path/to/my-study --json
uv run ri sync-adapters --check --workspace /path/to/my-study --json

# Compile 4 neutral role specs (specs/roles/*.yaml) into Claude, Antigravity, and Codex targets (12 files)
uv run ri compile-roles --json
uv run ri compile-roles --check --json

# Build dual zero-symlink plugin bundles (Agent Plugins v1.0.0 + .claude-plugin/) with SHA-256 manifest
uv run ri build-plugins --out ./dist/plugins --json
```

## 4. Phase 3 MCP `2026-07-28` Server & Offline Evidence Explorer (`ui://`)

`research-intel` ships a **Thin Dual-Surface MCP `2026-07-28` Server** wrapping the exact same Layer 1 kernel (5 coarse-grained tools: `discover_sources`, `verify_catalog`, `query_evidence`, `audit_workspace`, `export_artifact`; zero legacy `2024-11-05` SSE) plus a 100% offline Antigravity MCP Apps UI resource (`ui://research-intel/evidence-explorer`, strict `default-src 'none'` CSP, zero external CDNs).

```bash
# Inspect MCP 2026-07-28 server/discover manifest (tools, capabilities, ui:// resource)
uv run ri mcp discover --workspace ./my-study --json

# Direct CLI-to-MCP tool parity invocation (UTF-8 --input or --stdin)
uv run ri mcp call audit_workspace --workspace ./my-study --json

# Generate or verify deterministic 3-host MCP configs (.mcp.json, .agents/mcp_config.json, .codex/mcp_research_intel.toml)
uv run ri mcp generate-configs --out-root ./my-study --transport stdio --json
uv run ri mcp generate-configs --out-root ./my-study --transport stdio --check --json

# Run local stdio MCP server (pinned workspace boundary)
uv run ri mcp serve --transport stdio --workspace-root ./my-study

# Or run Streamable HTTP (POST /mcp) with OAuth 2.1 Bearer authentication
uv run ri mcp serve --transport http --host 127.0.0.1 --port 8765 --require-auth --workspace-root ./my-study
```

## 5. Optional Headless Layer 1 Batch Runner (`ri batch`)

Run unattended, deterministic Layer 1 verification/indexing/export pipelines (`verify_catalog`, `rebuild_index`, `check_gates`, `check_privacy`, `mast_scan`, `export_disclosure`, `export_bib`) with zero LLM calls and SHA-256 checkpointed `--resume` under `.research/batch-runs/`:

```bash
# Validate a declarative YAML/JSON batch pipeline spec
uv run ri batch validate --spec ./nightly-audit.yaml --workspace ./my-study --json

# Execute or resume a checkpointed batch run
uv run ri batch run --spec ./nightly-audit.yaml --workspace ./my-study --json
uv run ri batch run --spec ./nightly-audit.yaml --run-id <run_id> --resume --workspace ./my-study --json

# Inspect persisted batch run checkpoints
uv run ri batch status --workspace ./my-study --json
```

Install `uv sync --extra batch` only if you want to schedule these deterministic pipelines through Prefect 3.0 (`research_intel.batch.prefect_flow.build_prefect_flow`).

## 6. Initialize or Migrate a Research Workspace

### New Workspace (5 Declarative Domain Packs)

Available packs (`uv run ri pack list --json`): `tubitak-2209a`, `literature-review`, `journal-article`, `thesis`, `grant-proposal`.

```bash
# Turkish TÜBİTAK 2209-A workspace
uv run ri init ./my-2209a-study --pack tubitak-2209a --locale tr --title "Çalışma Başlığı" --json

# PRISMA 2020 systematic literature review (EN or TR)
uv run ri init ./my-prisma --pack literature-review --locale en --title "Systematic Review" --json

# IMRaD journal article, graduate thesis, or international grant proposal
uv run ri init ./my-paper --pack journal-article --locale en --title "Empirical Study" --json
```

### Migrate a Legacy `tubitak-2209a-kit` v0.1.x Project

```bash
uv run ri migrate-legacy ./old-2209a-repo --out ./migrated-study --dry-run --json
uv run ri migrate-legacy ./old-2209a-repo --out ./migrated-study --json
uv run ri check gates --workspace ./migrated-study --json
```

## 7. Optional Environment Variables (Zero-Key Day-1 Ready)

`research-intel` runs out of the box with **zero API keys** via Crossref Polite, Europe PMC, arXiv, TR Dizin JSON, DergiPark OAI-PMH, and graceful OpenAlex fallback. Optional environment variables (never committed to Git or logged in `.research/cache/` or `logs/provenance.jsonl`):

- `OPENALEX_API_KEY` *(optional)*: Sent strictly via `Authorization: Bearer <key>` header.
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
2. **Codex MXC & Antigravity AppContainer Sandboxes:** Disposable caches, SQLite FTS5 index (`.research/index.db`), entailment packets, batch run checkpoints (`.research/batch-runs/`), and temp payloads stay strictly inside `<workspace>/.research/` (git-ignored).
3. **Engine Contributors:** Edit Core skills only under `.agents/skills/`, Pack skills only under `packs/<id>/skills/`, and role specs only under `specs/roles/`, then run:
   ```bash
   uv run ri compile-roles --json
   uv run ri compile-roles --check --json
   uv run ri sync-adapters --local --json
   uv run ri sync-adapters --check --json
   ```
