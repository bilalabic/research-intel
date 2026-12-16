---
name: tubitak-2209a-sync-call-rules
description: Watch official `tubitak.gov.tr` call documents via allowlisted SHA-256 verification (`ri pack watch tubitak-2209a`), verify every changed rule directly from official PDFs/pages (`T01`–`T07`), create or update versioned `packs/tubitak-2209a/rules/2209a-<year>.json`, and bind the workspace cleanly to the verified call year. Use when a new 2209-A call opens or official TÜBİTAK documents change.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: pack
  pack_id: tubitak-2209a
  version: "2.0.0"
  gates: "CG1_WORKSPACE_VALID,CG5_PACK_VALIDATED"
---

# Sync TÜBİTAK 2209-A Official Call Rules

Verify official TÜBİTAK 2209-A documents (`T01`–`T07`) deterministically when a new call year opens or official PDFs update, ensuring every rule threshold traces to a verified official document SHA-256.

## When to Use

- A new annual TÜBİTAK 2209-A call (e.g., 2027) is published.
- Checking whether official `tubitak.gov.tr` PDFs (`T02` Call Announcement, `T03` Application Info Note, `T05` ÜYZ Guide, `T07` Final Report Template) have changed mid-cycle.
- Updating `workspace.json` (`active_pack.rules_file`) to target a newly verified call rules JSON.

## Step-by-Step Procedure

1. **Run Allowlisted Official Source Watcher (Layer 1 — Redirect-Safe):**
   ```powershell
   uv run ri pack watch tubitak-2209a --json
   ```
   - Checks only allowlisted `tubitak.gov.tr` domains via redirect-safe HTTP client (`url_watch.py`) and compares 16-char/64-char SHA-256 digests against `packs/tubitak-2209a/rules/2209a-<year>.json`.
   - Never bypasses domain allowlists or uses ad-hoc shell scrapers.
2. **Inspect Changed or New Call Documents Carefully:**
   For every modified or new document (`T01` program page, `T02` call PDF, `T03` application info note, `T05` ÜYZ guide, `T06` bibliographic format, `T07` official DOCX template):
   - Download/read the official document via verified `tubitak.gov.tr` URLs.
   - Check every single rule block against the new text: deadlines (`timeline`), budget ceiling & allowed/excluded items (`budget`), max months (`duration`), abstract/section/keyword bounds (`abstract`, `section_min_chars`, `keywords`), forbidden work-plan steps (`work_plan`), eligibility (`eligibility`), ethics & AI disclosure (`ethics`, `ai_use`, `ai_disclosure`), evaluation weights (`evaluation`), monitoring rules (`monitoring`), and template SHA-256 (`T07`).
   - Keep **official document rules** strictly distinct from **TYBS portal UI observations** (e.g., character limits or ÜYZ field layout seen only on TYBS screens).
3. **Create Versioned Call Rules JSON & Update Pack Manifest (When Updating the Engine Pack):**
   - Copy the prior year file to `packs/tubitak-2209a/rules/2209a-<new_year>.json` (preserving prior year file for active projects!).
   - Update `year`, `checked_on`, every modified value, and every updated `sources[].url` + `sha256_16` + `source` section citations.
   - If `T07` (`official-report-template.docx`) changed, replace the template file cleanly and record its new SHA-256 in `pack.json` and `rules/2209a-<new_year>.json`.
4. **Bind Workspace & Re-Validate Pack + Gates:**
   - Update the workspace config safely via `--input` (`active_pack.rules_file: "rules/2209a-<new_year>.json"`):
     ```powershell
     uv run ri config set --input .research/tmp/set_rules.json --json
     uv run ri pack validate tubitak-2209a --json
     uv run ri check gates --strict --json
     ```
   - Log the call-rule update and exact SHA-256 verification dates in `logs/decisions.md`.

## Fail-Closed Guardrails

- **Never Guess Next-Year Rules:** If an official PDF for the new call year is not yet published, keep the previous verified rules file and mark the pending check in `logs/open-questions.md`.
- **Never Delete Prior-Year Rules Files:** Keep `2209a-2026.json` alongside `2209a-2027.json` so ongoing funded projects completing their Final Report remain validated against their call year's rules.
- **Zero Unverified Third-Party Mirrors:** Accept rule changes ONLY from official `tubitak.gov.tr` documents (`T01`–`T07`).

## Progressive Disclosure

Read `references/call-update-guide.md` for the official `T01`–`T07` document checklist, rule-field audit matrix, and schema validation checklist.
