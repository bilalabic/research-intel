# Setup Guide — Claude Code, OpenAI Codex, and Google Antigravity

This guide configures `research-intel` cleanly on **Windows 11**, **macOS**, and **Linux** with zero symlinks, UTF-8 determinism, and Python `3.11`–`3.14` compatibility.

## 1. Prerequisites

- **Python `>=3.11`** (tested on `3.11`, `3.13`, and `3.14`)
- **[uv](https://docs.astral.sh/uv/)** package manager
- **Git** (standard settings; `core.symlinks` stays disabled safely because `research-intel` uses zero symlinks)
- **Optional PDF rendering backend:**
  - Windows: Microsoft Word (single-pass COM via pure-CRLF `docx_to_pdf.ps1`) or LibreOffice `soffice`
  - macOS / Linux: LibreOffice (`soffice --headless`)

## 2. Install `research-intel`

### Windows (PowerShell 5.1+)

```powershell
git clone <repo-url> research-intel
cd research-intel
uv sync --group dev
uv run ri doctor --json
```

### macOS & Linux

```bash
git clone <repo-url> research-intel
cd research-intel
uv sync --group dev
uv run ri doctor --json
```

Confirm `"ok": true`, zero forbidden dependencies, and UTF-8 stdio in `ri doctor --json`.

## 3. Install Portable Skills Across All Three Agent Platforms

### Recommended Default: Global Installation (`--global`)

Installs all 12 flat skills physically into BOTH user-global roots (zero symlinks) while keeping your research project repositories completely clean (zero copied motor skills):

```bash
uv run ri install-skills --global --json
```

| Platform | Skills Root Read Automatically | Project Instructions Bridge |
| :--- | :--- | :--- |
| **Google Antigravity** | `~/.agents/skills/<name>/SKILL.md` | `AGENTS.md` |
| **OpenAI Codex** | `$HOME/.agents/skills/<name>/SKILL.md` | `AGENTS.md` |
| **Claude Code** | `~/.claude/skills/<name>/SKILL.md` *(physical mirror)* | `CLAUDE.md` (`@AGENTS.md`) |

- Verify an existing global installation without writing:
  ```bash
  uv run ri install-skills --global --check --json
  ```
- Install into a custom home path (e.g., CI or isolated profile):
  ```bash
  uv run ri install-skills --global --home /path/to/profile --json
  ```

### Optional Team / Offline Mode: Project-Local Installation (`--local`)

For self-contained team repositories where collaborators should not run global setup:

```bash
uv run ri sync-adapters --local --workspace /path/to/my-study --json
uv run ri sync-adapters --check --workspace /path/to/my-study --json
```

This materializes `.agents/skills/` and mirrors it physically byte-for-byte into `.claude/skills/`.

## 4. Initialize or Migrate a Research Workspace

### New Workspace

```bash
# Turkish TÜBİTAK 2209-A workspace
uv run ri init ./my-2209a-study --pack tubitak-2209a --locale tr --title "Çalışma Başlığı" --json

# English study workspace
uv run ri init ./my-en-study --pack tubitak-2209a --locale en --title "Empirical Study" --json
```

### Migrate a Legacy `tubitak-2209a-kit` v0.1.x Project

```bash
# 1. Dry run (zero writes)
uv run ri migrate-legacy ./old-2209a-repo --out ./migrated-study --dry-run --json

# 2. Side-by-side lossless migration
uv run ri migrate-legacy ./old-2209a-repo --out ./migrated-study --json

# 3. Verify migrated workspace
uv run ri doctor --workspace ./migrated-study --json
uv run ri check gates --workspace ./migrated-study --json
```

## 5. Optional Environment Variables (Zero-Key Day-1 Ready)

`research-intel` runs out of the box with **zero API keys** via Crossref Polite, Europe PMC, arXiv, and graceful OpenAlex fallback. To increase rate limits or pass polite contact headers:

- `OPENALEX_API_KEY` *(optional)*: Sent strictly in the HTTP `Authorization: Bearer <key>` header — never embedded in URLs, `.research/cache/`, `stderr`, or `logs/provenance.jsonl`.
- `RESEARCH_INTEL_MAILTO` *(optional)*: Contact email for Crossref Polite pool (kept in environment only, never committed to Git).

PowerShell session example:

```powershell
$env:OPENALEX_API_KEY = "your-key-here"
```

## 6. Windows 11 & Agent Sandbox Notes

1. **PowerShell 5.1 Structured Input:** Always pass JSON payloads through `--input <file.json>` or `--stdin` (UTF-8) instead of inline shell JSON arguments.
2. **Codex MXC & Antigravity AppContainer Sandboxes:** Runtime caches, entailment packets, and temp payloads stay strictly inside `<workspace>/.research/` (git-ignored) and never write outside the workspace or user profile without explicit CLI flags.
3. **Engine Contributors:** When modifying skills inside the `research-intel` repository itself, edit `.agents/skills/` (Core) or `packs/<id>/skills/` (Pack) only, then run:
   ```bash
   uv run ri sync-adapters --local --json
   uv run ri sync-adapters --check --json
   ```
