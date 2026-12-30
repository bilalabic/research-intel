# Setup Guide — Claude Code, OpenAI Codex, and Google Antigravity

This How-To guide configures **Research Intelligence Kit (`research-intel` v2.3.0)** on **Windows 11**, **macOS**, and **Linux** with zero symlinks, UTF-8 determinism, and Python `3.11`–`3.14` compatibility.

- For a high-level overview, see [`README.md`](README.md).
- For engine development, skill/role editing, and local CI gates (`./scripts/verify-local.{sh,ps1}`), see [`CONTRIBUTING.md`](CONTRIBUTING.md).
- For the full `ri` CLI flag reference, see [`AGENTS.md`](AGENTS.md) §6.

---

## 1. Prerequisites

- **Python `>=3.11`** (tested on `3.11`, `3.13`, and `3.14`)
- **[uv](https://docs.astral.sh/uv/)** package manager *(or standard `pip`)*
- **Git** (`core.symlinks` may stay `false`; `research-intel` uses zero symlinks)
- **Optional external tools:**
  - **PDF export:** Microsoft Word (Windows single-pass COM via pure-CRLF `docx_to_pdf.ps1`) or LibreOffice (`soffice --headless`)
  - **Pandoc (`--citeproc`):** Optional `pandoc` binary for `ri interop pandoc-bundle`
  - **Zotero Desktop:** Local loopback API (`127.0.0.1:23119`) for `ri interop zotero-pull` / `ri interop zotero-push`

---

## 2. Install `ri` (Standalone Researcher Install)

Installing globally puts `ri` on your `PATH` and bundles `packs/`, `.agents/skills/`, `specs/roles/`, `specs/schemas/`, and `evals/datasets/` inside the wheel so every command works from any folder:

```powershell
# Windows (PowerShell 5.1+) / macOS / Linux
git clone https://github.com/bilalabic/research-intel.git
cd research-intel
uv tool install .
# Alternative without uv: pip install .
# (SSH clone alternative: git clone git@github.com:bilalabic/research-intel.git)

ri doctor --json
```

Confirm `"ok": true` and zero forbidden dependencies in `ri doctor --json`. Inside a workspace, run `ri doctor --fix --json` to repair missing `.research/` subdirectories or default rules paths.

> **Bare `ri` Convention:** Standalone researcher workspaces and all portable `SKILL.md` / role prompts invoke bare `ri <cmd> --json` on `PATH` (enforced by `CI-G9`). Engine contributors working in an editable checkout should follow [`CONTRIBUTING.md`](CONTRIBUTING.md).

### Optional Extras

Core `research-intel` ships with 11 lightweight MIT/Apache/BSD dependencies and zero LLM SDKs. Heavy extras remain strictly opt-in:

| Extra | Install Command (Editable Checkout) | Purpose & Notes |
| :--- | :--- | :--- |
| `parse` | `uv sync --extra parse` | Tier 2 IBM Docling ONNX (`python_version < '3.14'`; MIT-clean `pypdfium2` + `pdfplumber` handles PDFs natively on Python 3.14) |
| `semantic` | `uv sync --extra semantic` | Opt-in `sqlite-vec` hybrid RRF search (`ri index query <q> --semantic`, recommended only for `>2,000` docs); also supports zero-mandatory-dep lazy `Model2VecEmbedder`/`FastEmbedEmbedder` with Tier S0 LSA fallback |
| `eval` | `uv sync --extra eval` | Inspect AI L3 trajectory evaluation runner (`ri eval`, paired with `evals/promptfoo/promptfooconfig.yaml`) |
| `batch` | `uv sync --extra batch` | Optional lazy Prefect 3.0 `@flow` scheduler wrapping deterministic `ri batch` pipelines (`prefect>=3.0`) |

---

## 3. Install Portable Skills, Compiled Roles & Shell Completions

### Global Skill & Role Installation (Recommended Default)

Installs all **16 flat skills** physically into both user-global roots (zero symlinks) and compiles all **6 roles → 18 host targets** into `~/.claude/agents/`, `~/.gemini/config/agents/`, and `~/.codex/agents/` (preserving unrelated personal agents):

```bash
# Preview exact changes without writing to disk
ri install-skills --global --include-roles --dry-run --json

# Install 16 skills + 6 compiled 3-host roles globally
ri install-skills --global --include-roles --json

# Verify an existing global install without writing
ri install-skills --global --include-roles --check --json

# Optional: install only selected packs alongside the 9 core skills
ri install-skills --global --packs tubitak-2209a literature-review --json
```

### Project-Local Sync, Role Compilation & Dual Plugin Bundles

```bash
# Self-contained team workspace (local skills + compiled 3-host roles)
ri install-skills --local --include-roles --workspace ./my-study --json
ri sync-adapters --check --workspace ./my-study --json

# Compile 6 neutral role specs (specs/roles/*.yaml -> 18 targets) into a target root
ri compile-roles --out-root ./my-study --json
ri compile-roles --out-root ./my-study --check --json

# Build dual zero-symlink plugin bundles with SHA-256 manifest (agent-plugin/ + claude-plugin/)
ri build-plugins --out ./dist/plugins --json
```

### Shell Completions & HTTP Cache Maintenance

```bash
# Generate tab completions from the live CLI parser
ri completion bash --out ~/.local/share/bash-completion/completions/ri
ri completion zsh --out ~/.zsh/completions/_ri
ri completion powershell --out ./ri-completion.ps1

# Inspect or safely prune .research/cache/*.json (ETag/304 + 1h negative + bounded LRU)
ri cache status --workspace ./my-study --json
ri cache prune --older-than-days 7 --max-mb 100 --dry-run --workspace ./my-study --json
ri cache prune --older-than-days 7 --workspace ./my-study --json
```

---

## 4. Configure MCP `2026-07-28` Server & Offline UI (`ui://`)

`research-intel` exposes a thin, stateless **MCP `2026-07-28`** server wrapping Layer 0 (5 coarse-grained tools: `discover_sources`, `verify_catalog`, `query_evidence`, `audit_workspace`, `export_artifact`, plus `SEP-2640` `skills/*` + `skill://`, `SEP-2663` `tasks/*`, RFC 9728 OAuth metadata, `SEP-2243` routing headers, and offline `ui://research-intel/evidence-explorer`; zero legacy SSE):

```bash
# Inspect MCP 2026-07-28 manifest
ri mcp discover --workspace ./my-study --json

# Direct CLI-to-MCP parity call
ri mcp call audit_workspace --workspace ./my-study --json

# Generate or verify deterministic 3-host MCP configs (.mcp.json, .agents/mcp_config.json, .codex/mcp_research_intel.toml)
ri mcp generate-configs --out-root ./my-study --transport stdio --json
ri mcp generate-configs --out-root ./my-study --transport stdio --check --json

# Run local stdio MCP server pinned to a workspace boundary
ri mcp serve --transport stdio --workspace-root ./my-study

# Or run Streamable HTTP (POST /mcp + GET /.well-known/oauth-protected-resource) with OAuth 2.1 Bearer auth
ri mcp serve --transport http --host 127.0.0.1 --port 8765 --require-auth --workspace-root ./my-study
```

---

## 5. Headless Layer 0 Batch Pipelines (`ri batch`)

Run unattended, deterministic Layer 0 verification/indexing/export pipelines with zero LLM calls and SHA-256 checkpointed `--resume` under `.research/batch-runs/`:

```bash
ri batch validate --spec ./nightly-audit.yaml --workspace ./my-study --json
ri batch run --spec ./nightly-audit.yaml --workspace ./my-study --json
ri batch run --spec ./nightly-audit.yaml --run-id <run_id> --resume --workspace ./my-study --json
ri batch status --workspace ./my-study --json
```

---

## 6. Initialize or Migrate a Research Workspace

### New Workspace (Built-In & Declarative Custom Packs)

Built-in packs (`ri pack list --json`): `tubitak-2209a`, `literature-review`, `journal-article`, `thesis`, `grant-proposal` (see [`packs/README.md`](packs/README.md)). Passing `--locale tr --with-templates` seeds localized Turkish starter templates (`6` `.tr.md` files across the 4 international packs plus native Turkish TÜBİTAK 2209-A templates).

For **Zero-Python Declarative Custom Packs** (`.research/packs/<pack_id>/` or `~/.research-intel/packs/<pack_id>/`), follow the 60-second guide in [`docs/guides/custom-packs.md`](docs/guides/custom-packs.md).

```bash
# TÜBİTAK 2209-A workspace (Turkish)
ri init ./my-2209a-study --pack tubitak-2209a --locale tr --title "Çalışma Başlığı" --with-templates --json
ri quickstart --workspace ./my-2209a-study --json

# PRISMA 2020 systematic literature review (TR or EN)
ri init ./my-prisma --pack literature-review --locale tr --title "Sistematik Derleme" --with-templates --json

# IMRaD journal article (EN or TR)
ri init ./my-paper --pack journal-article --locale en --title "Empirical Study" --with-templates --json
```

### Migrate a Legacy `tubitak-2209a-kit` v0.1.x Folder

Legacy migration imports bibliographic entries with `retraction_status: "unchecked"` and zero claims; run `ri verify catalog` before checking Capability Gates:

```bash
ri migrate-legacy ./old-2209a-repo --out ./migrated-study --dry-run --json
ri migrate-legacy ./old-2209a-repo --out ./migrated-study --json
ri verify catalog --workspace ./migrated-study --json
ri check gates --workspace ./migrated-study --json
```

### Common End-to-End Audit & Synthesis Recipes

```bash
# PRISMA dual-screening + SAFE priority ranking + flow export
ri screen init-rubric --input ./rubric.json --workspace ./my-prisma --json
ri screen prepare --stage title_abstract --slot a --batch-size 25 --prioritize --ranker auto --workspace ./my-prisma --json
ri screen prepare --stage title_abstract --slot b --batch-size 25 --prioritize --ranker auto --workspace ./my-prisma --json
ri screen record --input ./.research/screening/batch-a.votes.json --workspace ./my-prisma --json
ri screen record --input ./.research/screening/batch-b.votes.json --workspace ./my-prisma --json
ri screen resolve --input ./human-resolutions.json --workspace ./my-prisma --json
ri screen stats --stage title_abstract --target-recall 0.95 --workspace ./my-prisma --json
ri export prisma-flow --format both --locale auto --strict --workspace ./my-prisma --json

# Critical appraisal (RoB 2 / ROBINS-I v2 / QUADAS-2), GRADE SoF & meta-analysis
ri appraisal record --input ./appraisals.json --workspace ./my-prisma --json
ri appraisal plot --tool rob2 --locale en --traffic-light-out ./outputs/figures/rob2_traffic --summary-out ./outputs/figures/rob2_summary --workspace ./my-prisma --json
ri appraisal grade --input ./grade_inputs.json --sof-out ./outputs/tables/grade-sof.md --locale en --out ./analysis/grade.json --workspace ./my-prisma --json
ri stats meta --input ./studies.json --measure auto --estimator reml --ci mkh --forest-out ./outputs/figures/forest --funnel-out ./outputs/figures/funnel --workspace ./my-prisma --json
ri synthesis analyze --top 10 --workspace ./my-paper --json

# Full pre-submission deterministic sweep (CG1..CG5, privacy, consistency, writing, 15 forensic checks, claim-drift, living-watch, SHA-256 provenance)
ri check stats-integrity --scale-min 1 --scale-max 5 --strict --workspace ./my-paper --json
ri check living-watch --sync-retractions --strict --workspace ./my-paper --json
ri check claim-drift --prepare-drift-packet --strict --workspace ./my-paper --json
ri check all --strict --workspace ./my-paper --json
ri audit prepare-citation-context --batch-size 25 --workspace ./my-paper --json
ri audit record-citation-context --input ./.research/citation_context/labels.json --strict --workspace ./my-paper --json
```

---

## 7. Optional Environment Variables (Zero-Key Day-1 Ready)

`research-intel` works out of the box with **zero API keys** (Crossref Polite, Europe PMC, arXiv, TR Dizin JSON, DergiPark OAI-PMH, OpenCitations Index v2 CC0 snowball fallback, graceful OpenAlex degradation, and offline Retraction Watch + Hijacked Journal Guard with optional `.research/cache/hijacked_journals.csv` overlay). All outbound requests traverse DNS-pinning `PinnedPublicTransport`.

Optional environment variables (never committed to Git, cached, or logged):

| Variable | Required? | Purpose |
| :--- | :---: | :--- |
| `CROSSREF_MAILTO` | Optional | Contact email for the Crossref Polite pool (higher rate limits in `ri discover`, `ri verify`, and `ri check living-watch`) |
| `OPENALEX_API_KEY` | Optional | Sent strictly via `Authorization: Bearer` header to verified `https://*.openalex.org` hosts |
| `S2_API_KEY` | Optional | Semantic Scholar API key sent strictly via `x-api-key` header for `ri tr-discover s2-batch` |
| `ZOTERO_API_KEY` | Optional | Required only for explicit Zotero write operations (`ri interop zotero-push --confirm-write`) |
| `RI_MCP_AUTH_TOKEN` | Optional | OAuth 2.1 Bearer token verified by `ri mcp serve --transport http --require-auth` |
| `RESEARCH_INTEL_PACKS_DIR` | Optional | Overrides the default built-in Domain Packs directory (precedence: `<ws>/.research/packs/` > `~/.research-intel/packs/` > `RESEARCH_INTEL_PACKS_DIR` / built-in) |

Example session exports:

```bash
# Linux / macOS
export CROSSREF_MAILTO="researcher@university.edu"
export OPENALEX_API_KEY="your-key-here"
```

```powershell
# Windows PowerShell
$env:CROSSREF_MAILTO = "researcher@university.edu"
$env:OPENALEX_API_KEY = "your-key-here"
```

---

## 8. Windows 11 & Troubleshooting Notes

1. **PowerShell 5.1 UTF-8 Codepage:** If `ri doctor --json` reports an OEM console codepage, run `chcp 65001` before invoking Turkish output commands. Always pass JSON payloads via `--input <file.json>` or `--stdin` (never raw inline JSON CLI arguments).
2. **Agent Sandbox Boundaries (`.research/`):** Disposable caches, `.research/index.db`, SHA-256 review packets (`.research/{screening,entailment,citation_context,drift}/`), batch checkpoints, and worker temp files stay strictly inside git-ignored `<workspace>/.research/`.
3. **Custom Pack Not Found:** Confirm no symlinks exist along the pack path and verify discovery order with `ri pack list --workspace <dir> --json` and `ri pack validate <pack_id> --workspace <dir> --json`.
4. **Contributor / Engine Maintenance:** See [`CONTRIBUTING.md`](CONTRIBUTING.md) for editable checkouts, SSOT skill/role regeneration, and `./scripts/verify-local.sh` / `.\scripts\verify-local.ps1`.
