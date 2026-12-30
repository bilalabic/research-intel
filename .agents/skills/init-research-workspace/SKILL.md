---
name: init-research-workspace
description: Initialize, demo (`ri demo`), diagnose (`ri doctor`, `ri explain`), migrate, or load a research-intel workspace (`CG1..CG5`, `tr|en`, `ri status --next`), run offline benchmarks (`ri eval benchmark`), install 3-host skills/roles, and configure MCP `2026-07-28`. Use on Day-1 setup, status checks, or v0.1 migration.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.4.0"
  gates: "CG1_WORKSPACE_VALID"
---

# Initialize and Load Research Workspace

Establish a clean, schema-validated Research Intelligence workspace (zero copied motor skills by default) or reload current project context and Capability Gate status (`CG1`..`CG5`).

## When to Use

- First-time project setup (`ri init --pack <id> --locale tr|en --with-templates`, built-in or zero-Python custom declarative packs under `.research/packs/`) or instant offline sandbox exploration (`ri demo`).
- Loading active project context and next deterministic action before any research, analysis, or writing task (`ri status --next --json`, `ri doctor --json`, `ri explain <CODE>`).
- Verifying offline engine accuracy (`ri eval benchmark`), installing 3-platform skills/roles (`ri install-skills --global --include-roles`), generating shell completions (`ri completion`), managing the HTTP cache (`ri cache`), or configuring MCP `2026-07-28` (`ri mcp discover`, `ri mcp generate-configs`).
- Migrating an existing `tubitak-2209a-kit` v0.1.x project cleanly with backup/rollback (`ri migrate-legacy`).

## Step-by-Step Procedure

1. **Check environment, workspace health & offline diagnostic codes:**
   ```powershell
   ri doctor --json
   ri explain --list --json
   ri explain CG2 --locale tr --json
   ```
   Confirm Python `>=3.11`, MIT-clean core dependencies, UTF-8 stdio, and whether a `workspace.json` already exists (use `ri doctor --fix --json` to repair missing `.research/` subdirectories or default rules paths; use `ri explain <CODE> --locale tr|en` to inspect any exit code, Capability Gate, evidence tier, or forensic code offline).
2. **Ensure portable skills and 3-host compiled roles are installed (default global, zero symlinks):**
   ```powershell
   ri install-skills --global --dry-run --json
   ri install-skills --global --include-roles --json
   ```
   - Installs all **16 flat skills** (9 Core + 7 Pack skills across 5 Domain Packs) into `~/.agents/skills/` and `~/.claude/skills/`, and with `--include-roles` (alias `--with-roles`) compiles all **6 roles (18 targets)** into `~/.claude/agents/`, `~/.gemini/config/agents/`, and `~/.codex/agents/`.
   - For self-contained offline/team repos only, opt in with `ri install-skills --local --include-roles --json` (or `ri sync-adapters --local --json` + `ri compile-roles --out-root <dir> --json`).
3. **Create, demo, or inspect the workspace with guided Day-1 intake:**
   - **Instant offline demo sandbox (zero network, synthetic-marked):** Explore end-to-end artifacts safely before creating a real project:
     ```powershell
     ri demo --pack literature-review --locale tr --json
     ```
   - **New project:** Conduct a concise Day-1 intake covering: (a) project `title`, `locale` (`tr` or `en`), and `project_type`; (b) **Domain Pack** (`ri pack list --json`: built-in `tubitak-2209a`, `literature-review`, `journal-article`, `thesis`, `grant-proposal`, or custom `.research/packs/`); (c) `researchers[]` (names, roles, ORCIDs), `institution_aliases` (e.g., `TÜİK`, `WHO`, `TÜBİTAK`), and `privacy_policy` (KVKK/GDPR, ethics approval status). Run `ri init` with **`--with-templates`** to scaffold Day-1 `README.md`, `RESEARCH_PLAN.md`, and localized pack drafts (including Turkish `.tr.md` templates when `--locale tr`):
     ```powershell
     ri init <dir> --pack tubitak-2209a --locale tr --title "<Title>" --with-templates --json
     ri quickstart --workspace <dir> --json
     ```
     Follow `docs/guides/project-quality-blueprint.md` (when present in the engine repository) for the end-to-end Day-1 quality charter and gate roadmap.
   - **Zero-Python custom declarative user packs:** Place JSON-only custom packs under `<workspace>/.research/packs/<pack_id>/` or `~/.research-intel/packs/<pack_id>/` (precedence: workspace > user > built-in; validated against `specs/schemas/pack.schema.json`), then verify and enable:
     ```powershell
     ri pack list --json
     ri pack validate <pack_id> --json
     ri pack enable <pack_id> --json
     ```
   - **Existing Research Intelligence workspace:** Load canonical state and the single highest-priority deterministic next action before doing any work:
     ```powershell
     ri status --json
     ri status --next --json
     ri config show --json
     ```
   - **Legacy v0.1 `tubitak-2209a-kit` folder:** Always dry-run first, then migrate side-by-side and run Layer A verification:
     ```powershell
     ri migrate-legacy <legacy_dir> --out <new_dir> --dry-run --json
     ri migrate-legacy <legacy_dir> --out <new_dir> --json
     ri verify catalog --workspace <new_dir> --json
     ```
4. **Apply Day-1 metadata safely (PowerShell 5.1 UTF-8 safe):**
   Write `researchers`, `institution_aliases`, `privacy_policy`, or `pack_config` patches to a UTF-8 JSON file (never raw inline JSON shell strings) and apply via:
   ```powershell
   ri config set --input .research/tmp/config_patch.json --json
   ```
   Invalid schema updates fail closed (`exit_code=2`) without modifying `workspace.json`.
5. **Shell Completions, HTTP Cache, Offline Benchmarks & MCP `2026-07-28` (incl. RFC 9728 OAuth 2.1):**
   ```powershell
   ri completion bash --out .research/tmp/ri-completion.bash
   ri completion zsh --out .research/tmp/_ri
   ri completion powershell --out .research/tmp/ri-completion.ps1
   ri cache status --json
   ri cache prune --older-than-days 7 --max-mb 100 --dry-run --json
   ri eval benchmark --suite all --json
   ri mcp discover --json
   ri mcp generate-configs --transport stdio --json
   ```
   - `ri cache status` / `ri cache prune` manages `.research/cache/*.json` (ETag/304 conditional refresh + 1h negative 404/410 cache + bounded LRU entries).
   - `ri eval benchmark --suite all|metafor|dedup|forensics|screening|pdf|retrieval|drift [--strict]` runs deterministic offline verification benchmarks across the 7 scientific engine suites.
   - `ri mcp discover --json` advertises MCP `2026-07-28` coarse tools, offline `ui://` evidence explorer, **`SEP-2640`** skills (`skills/list`, `skills/get`, `skill://<name>`), and **`SEP-2663`** async tasks (`tasks/list`, `tasks/get`).
   - `ri mcp generate-configs --transport stdio|http [--check] --json` generates/checks host MCP configs across Claude Code, Codex, and Antigravity. For authenticated Streamable HTTP with RFC 9728 `/.well-known/oauth-protected-resource` metadata, run `ri mcp serve --transport http --require-auth --auth-token-env RI_MCP_AUTH_TOKEN` (keep tokens strictly in env vars, never committed).
6. **Verify `CG1_WORKSPACE_VALID` and hand off to the next lifecycle skill:**
   ```powershell
   ri check gates --gate CG1_WORKSPACE_VALID --json
   ```
   Summarize known facts, open gaps (`logs/open-questions.md`), current `CG1..CG5` states, active `pack_stage`, and hand off explicitly to **`design-research-study`** (to complete `RESEARCH_PLAN.md`), **`discover-academic-sources`**, or the active Domain Pack skill.

## Fail-Closed Guardrails

- Never fabricate missing project metadata (ORCID, advisor, dates, sample size, budget); keep unknowns explicit in `logs/open-questions.md` until confirmed by the researcher.
- Never commit `.research/` (disposable caches, raw traces, temp files) or raw secrets/PII into canonical files (`workspace.json`, `logs/provenance.jsonl`).
- Never copy motor skills manually into a project repo; always use `ri install-skills` or `ri sync-adapters`.

## Progressive Disclosure

Read `references/workspace-layout.md` for the complete canonical vs. disposable directory contract (including Day-1 `README.md`, `RESEARCH_PLAN.md`, `sources/appraisal.jsonl`, and `.research/` sandboxes), `workspace.json` / `state/workflow.json` structure, and exit code table.
