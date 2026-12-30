---
name: init-research-workspace
description: Initialize, diagnose, migrate, or load context for a Research Intelligence Kit v2.0 workspace (`workspace.json`, `state/workflow.json`, Capability Gates CG1..CG5, bilingual `tr|en` locale, built-in or custom declarative Domain Packs under `.research/packs/`), and manage skills, shell completions (`ri completion`), HTTP cache (`ri cache`), and MCP `2026-07-28` (`ri mcp discover`). Use when starting a new project, checking workspace status, migrating a legacy v0.1 tubitak-2209a-kit folder, or installing skills across Claude Code, Codex, and Antigravity.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.3.0"
  gates: "CG1_WORKSPACE_VALID"
---

# Initialize and Load Research Workspace

Establish a clean, schema-validated Research Intelligence workspace (zero copied motor skills by default) or reload current project context and Capability Gate status (`CG1`..`CG5`).

## When to Use

- First-time project setup (`ri init --pack <id> --locale tr|en`, built-in or zero-Python custom declarative packs under `.research/packs/`).
- Loading active project context before any research, analysis, or writing task (`ri status --json`, `ri doctor --json`).
- Installing or verifying 3-platform skills (`ri install-skills --global`, optional `--local`), generating shell completions (`ri completion`), inspecting/pruning the disposable HTTP cache (`ri cache`), or inspecting MCP `2026-07-28` capabilities (`ri mcp discover`).
- Migrating an existing `tubitak-2209a-kit` v0.1.x project cleanly with backup/rollback (`ri migrate-legacy`).

## Step-by-Step Procedure

1. **Check environment & workspace health:**
   ```powershell
   ri doctor --json
   ```
   Confirm Python `>=3.11`, MIT-clean core dependencies, UTF-8 stdio, and whether a `workspace.json` already exists (use `ri doctor --fix --json` to repair missing `.research/` subdirectories or default rules paths).
2. **Ensure portable skills (and optional 3-host roles) are installed (default global, zero symlinks):**
   ```powershell
   ri install-skills --global --dry-run --json
   ri install-skills --global --include-roles --json
   ```
   - Installs all **16 flat skills** (9 Core + 7 Pack skills across 5 Domain Packs) physically into `~/.agents/skills/` (Antigravity + Codex) and `~/.claude/skills/` (Claude Code), and when `--include-roles` (alias `--with-roles`) is passed, compiles all **6 roles (18 targets)** (`prisma-screener`, `paper-reader`, `evidence-verifier`, `semantic-auditor`, `lit-scout`, `method-reviewer`) into `~/.claude/agents/`, `~/.gemini/config/agents/`, and `~/.codex/agents/`.
   - For self-contained offline/team repos only, opt in with `ri install-skills --local --include-roles --json` (or `ri sync-adapters --local --json` + `ri compile-roles --out-root <dir> --json`).
3. **Create or inspect the workspace (Built-In or Zero-Python Custom Declarative Packs):**
   - **New project:** Ask the researcher for project title, `locale` (`tr` or `en`), `project_type`, and Domain Pack (list available built-in and custom packs with `ri pack list --json`; e.g., `tubitak-2209a`, `literature-review`, `journal-article`, `thesis`, `grant-proposal`; passing `--with-templates` seeds localized starter drafts including Turkish `.tr.md` templates when `--locale tr`). Then run:
     ```powershell
     ri init <dir> --pack tubitak-2209a --locale tr --title "<Title>" --json
     ri quickstart --workspace <dir> --json
     ```
   - **Zero-Python custom declarative user packs:** Place JSON-only custom packs under `<workspace>/.research/packs/<pack_id>/` or `~/.research-intel/packs/<pack_id>/` (precedence: workspace > user > built-in; zero arbitrary user Python execution, validated against `specs/schemas/pack.schema.json`), then verify and enable:
     ```powershell
     ri pack list --json
     ri pack validate <pack_id> --json
     ri pack enable <pack_id> --json
     ```
   - **Existing v2.0 workspace:** Load canonical state before doing any work:
     ```powershell
     ri status --json
     ri config show --json
     ```
   - **Legacy v0.1 `tubitak-2209a-kit` folder:** Always dry-run first, then migrate side-by-side and run Layer A verification:
     ```powershell
     ri migrate-legacy <legacy_dir> --out <new_dir> --dry-run --json
     ri migrate-legacy <legacy_dir> --out <new_dir> --json
     ri verify catalog --workspace <new_dir> --json
     ```
4. **Update configuration safely (PowerShell 5.1 UTF-8 safe):**
   Write updates to a UTF-8 JSON file (never raw inline JSON shell strings) and apply via:
   ```powershell
   ri config set --input .research/tmp/config_patch.json --json
   ```
   Invalid schema updates fail closed (`exit_code=2`) without modifying `workspace.json`.
5. **Optional CLI Shell Completions, Disposable HTTP Cache & MCP `2026-07-28` Inspection:**
   ```powershell
   ri completion bash --out .research/tmp/ri-completion.bash
   ri completion zsh --out .research/tmp/_ri
   ri completion powershell --out .research/tmp/ri-completion.ps1
   ri cache status --json
   ri cache prune --older-than-days 7 --max-mb 100 --dry-run --json
   ri mcp discover --json
   ```
   - `ri completion bash|zsh|powershell [--out PATH]` generates completions directly from the live CLI parser.
   - `ri cache status` / `ri cache prune` inspects and safely prunes `.research/cache/*.json` (ETag/304 conditional refresh + 1h negative cache + bounded LRU entries) without touching non-cache files.
   - `ri mcp discover --json` emits the live MCP `2026-07-28` manifest advertising coarse-grained tools, offline `ui://` evidence explorer, **`SEP-2640`** skills (`skills/list`, `skills/get`, `skill://<name>`), and **`SEP-2663`** async batch tasks (`tasks/list`, `tasks/get`).
6. **Verify `CG1_WORKSPACE_VALID` and hand off to the next lifecycle skill:**
   ```powershell
   ri check gates --gate CG1_WORKSPACE_VALID --json
   ```
   Summarize known facts, open gaps (`logs/open-questions.md`), current `CG1..CG5` states, active `pack_stage`, and hand off explicitly to **`design-research-study`** (scoping/methodology), **`discover-academic-sources`** (literature search), or the active Domain Pack skill (`tubitak-2209a-prepare-proposal`, `literature-review-run-prisma`, `journal-article-prepare-manuscript`, `thesis-prepare-dissertation`, `grant-proposal-prepare-application`).

## Fail-Closed Guardrails

- Never fabricate missing project metadata (advisor, dates, sample size, budget); keep unknowns explicit in `logs/open-questions.md` until confirmed by the researcher.
- Never commit `.research/` (disposable caches, raw traces, temp files) or raw secrets/PII into canonical files (`workspace.json`, `logs/provenance.jsonl`).
- Never copy motor skills manually into a project repo; always use `ri install-skills` or `ri sync-adapters`.

## Progressive Disclosure

Read `references/workspace-layout.md` for the exact canonical vs. disposable directory contract, `workspace.json` / `state/workflow.json` structure, and exit code table.
