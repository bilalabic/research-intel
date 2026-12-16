---
name: init-research-workspace
description: Initialize, diagnose, migrate, or load context for a Research Intelligence Kit v2.0 workspace (`workspace.json`, `state/workflow.json`, Capability Gates CG1..CG5, bilingual `tr|en` locale, and active Domain Pack). Use when starting a new project, checking workspace status, migrating a legacy v0.1 tubitak-2209a-kit folder, or installing skills across Claude Code, Codex, and Antigravity.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.0.0"
  gates: "CG1_WORKSPACE_VALID"
---

# Initialize and Load Research Workspace

Establish a clean, schema-validated Research Intelligence workspace (zero copied motor skills by default) or reload current project context and Capability Gate status (`CG1`..`CG5`).

## When to Use

- First-time project setup (`ri init --pack <id> --locale tr|en`).
- Loading active project context before any research, analysis, or writing task (`ri status --json`, `ri doctor --json`).
- Installing or verifying 3-platform skills (`ri install-skills --global`, optional `--local`).
- Migrating an existing `tubitak-2209a-kit` v0.1.x project cleanly with backup/rollback (`ri migrate-legacy`).

## Step-by-Step Procedure

1. **Check environment & workspace health:**
   ```powershell
   uv run ri doctor --json
   ```
   Confirm Python `>=3.11`, MIT-clean core dependencies, UTF-8 stdio, and whether a `workspace.json` already exists.
2. **Ensure portable skills are installed (default global, zero symlinks):**
   ```powershell
   uv run ri install-skills --global --json
   ```
   - Installs all 12 flat skills physically into `~/.agents/skills/` (Antigravity + Codex) and `~/.claude/skills/` (Claude Code), keeping user project repos free of duplicated motor skills.
   - For self-contained offline/team repos only, opt in with `uv run ri sync-adapters --local --json`.
3. **Create or inspect the workspace:**
   - **New project:** Ask the researcher for project title, `locale` (`tr` or `en`), `project_type`, and Domain Pack (list available packs with `uv run ri pack list --json`; e.g., `tubitak-2209a`). Then run:
     ```powershell
     uv run ri init <dir> --pack tubitak-2209a --locale tr --title "<Title>" --json
     ```
   - **Existing v2.0 workspace:** Load canonical state before doing any work:
     ```powershell
     uv run ri status --json
     uv run ri config show --json
     ```
   - **Legacy v0.1 `tubitak-2209a-kit` folder:** Always dry-run first, then migrate side-by-side:
     ```powershell
     uv run ri migrate-legacy <legacy_dir> --out <new_dir> --dry-run --json
     uv run ri migrate-legacy <legacy_dir> --out <new_dir> --json
     ```
4. **Update configuration safely (PowerShell 5.1 UTF-8 safe):**
   Write updates to a UTF-8 JSON file (never raw inline JSON shell strings) and apply via:
   ```powershell
   uv run ri config set --input .research/tmp/config_patch.json --json
   ```
   Invalid schema updates fail closed (`exit_code=2`) without modifying `workspace.json`.
5. **Verify `CG1_WORKSPACE_VALID` and orient the team:**
   ```powershell
   uv run ri check gates --gate CG1_WORKSPACE_VALID --json
   ```
   Summarize known facts, open gaps (`logs/open-questions.md`), current `CG1..CG5` states, active `pack_stage`, and recommend the next focused skill.

## Fail-Closed Guardrails

- Never fabricate missing project metadata (advisor, dates, sample size, budget); keep unknowns explicit in `logs/open-questions.md` until confirmed by the researcher.
- Never commit `.research/` (disposable caches, raw traces, temp files) or raw secrets/PII into canonical files (`workspace.json`, `logs/provenance.jsonl`).
- Never copy motor skills manually into a project repo; always use `ri install-skills` or `ri sync-adapters`.

## Progressive Disclosure

Read `references/workspace-layout.md` for the exact canonical vs. disposable directory contract, `workspace.json` / `state/workflow.json` structure, and exit code table.
