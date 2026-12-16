# Setup Guide — Claude Code, OpenAI Codex, and Google Antigravity

This guide configures `research-intel` cleanly on **Windows 11**, **macOS**, and **Linux** with zero symlinks, UTF-8 determinism, and Python `3.11`–`3.14` compatibility.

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

### Optional v1.1 / v1.2 Extras

All heavy or specialized dependencies stay opt-in so the core remains lightweight and Python `3.14`-ready:

| Extra | Install Command | Purpose & Notes |
| :--- | :--- | :--- |
| `parse` | `uv sync --extra parse` | Tier 2 IBM Docling ONNX (`<3.14` wheel marker) for complex multi-column/table PDFs |
| `semantic` | `uv sync --extra semantic` | Opt-in `sqlite-vec` hybrid RRF search (`ri index query --semantic`, recommended `>2,000` docs or TR↔EN gap) |
| `eval` | `uv sync --extra eval` | Inspect AI L3 trajectory evaluation runner (`ri eval`, paired with `evals/promptfoo/`) |

## 3. Install Portable Skills, Roles & Plugin Bundles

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

# Compile 4 neutral role specs (specs/roles/*.yaml) into Claude, Antigravity, and Codex targets
uv run ri compile-roles --json
uv run ri compile-roles --check --json

# Build dual zero-symlink plugin bundles (Agent Plugins v1.0.0 + .claude-plugin/) with SHA-256 manifest
uv run ri build-plugins --out ./dist/plugins --json
```

## 4. Initialize or Migrate a Research Workspace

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

## 5. Optional Environment Variables (Zero-Key Day-1 Ready)

`research-intel` runs out of the box with **zero API keys** via Crossref Polite, Europe PMC, arXiv, TR Dizin JSON, DergiPark OAI-PMH, and graceful OpenAlex fallback. Optional environment variables (never committed to Git or logged in `.research/cache/` or `logs/provenance.jsonl`):

- `OPENALEX_API_KEY` *(optional)*: Sent strictly via `Authorization: Bearer <key>` header.
- `S2_API_KEY` *(optional)*: Semantic Scholar API key sent strictly via `x-api-key` header for `ri tr-discover s2-batch`.
- `RESEARCH_INTEL_MAILTO` *(optional)*: Contact email for Crossref Polite pool.
- `ZOTERO_API_KEY` *(optional)*: Used only for explicit Zotero 10+ write calls (`ri interop zotero-push --confirm-write`).

PowerShell session example:

```powershell
$env:OPENALEX_API_KEY = "your-key-here"
```

## 6. Windows 11 & Agent Sandbox Notes

1. **PowerShell 5.1 Structured Input:** Always pass JSON payloads through `--input <file.json>` or `--stdin` (UTF-8) instead of inline shell JSON arguments.
2. **Codex MXC & Antigravity AppContainer Sandboxes:** Disposable caches, SQLite FTS5 index (`.research/index.db`), entailment packets, and temp payloads stay strictly inside `<workspace>/.research/` (git-ignored).
3. **Engine Contributors:** Edit Core skills only under `.agents/skills/`, Pack skills only under `packs/<id>/skills/`, and role specs only under `specs/roles/`, then run:
   ```bash
   uv run ri compile-roles --json
   uv run ri sync-adapters --local --json
   uv run ri sync-adapters --check --json
   ```
