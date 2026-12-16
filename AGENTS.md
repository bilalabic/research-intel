# Research Intelligence Kit (`research-intel`) — Canonical Agent Constitution

> **TR / EN:** Bu dosya Claude Code (`CLAUDE.md` -> `@AGENTS.md`), OpenAI Codex ve Google Antigravity için tek kanonik kök talimat dosyasıdır (<= 200 satır, <= 16 KB, sıfır symlink).
> This file is the single canonical root instruction file across Claude Code, OpenAI Codex, and Google Antigravity (`ADR-004`, `CI-G5`, `CI-G6`).

## 1. Two-Layer Hybrid Architecture (İki Katmanlı Hibrit Mimari)

1. **Layer 1 — Deterministic Python Kernel (`src/research_intel/`, CLI `ri`):**
   - **Zero LLM API calls inside Python.** All academic discovery, Layer A bibliographic/retraction/VoR verification, MIT-clean JATS/PDF ingestion (`pypdfium2` + `pdfplumber`), Turkish-folded in-memory search, non-linear Capability Gates (`CG1`..`CG5`), Domain Pack validation, provenance, and exports run deterministically via `uv run ri <cmd> --json`.
   - **Standard Exit Codes:** `0` OK · `1` Unexpected Error · `2` Schema/Usage/Pack Rule Error · `3` Transient Network/429 Error (never misclassified as conflict) · `4` Fail-Closed Scientific Integrity or CI Gate Block.
2. **Layer 2 — Portable Host-Native Agent Layer (12 Consolidated Skills):**
   - Reasoning, multi-perspective search framing, PaperQA2 RCS extraction, OpenScholar synthesis, context-isolated Layer B entailment verification, and peer-review simulation run inside the host agent using portable 5-field `SKILL.md` files + `references/*.md` progressive disclosure.

## 2. Scientific Integrity & Fail-Closed Rules (Bilimsel Bütünlük Kuralları)

- **Tiered Evidence (`ADR-009`):** Every source carries an explicit tier:
  - `L1_FULLTEXT_SPAN`: Verified + full text ingested with `anchor_verified=True` (`page_no` + `charspan` or JATS `xpath`).
  - `L2_ABSTRACT_ONLY`: Verified + abstract only (`full_text_read=False`); never extrapolate deep methods/subgroup stats.
  - `L3_METADATA_CITED`: Verified bibliographic/paywalled/book/legislation record (`span_verified=False`); never present as read full text.
  - `UNVERIFIED_BLOCKED` & `RETRACTED_BLOCKED`: **Fail-closed (`exit_code=4`)** — never cite unless explicit meta-research `--allow-retracted-as-subject` is approved.
- **Five Non-Linear Core Capability Gates (`state/workflow.json`):**
  1. `CG1_WORKSPACE_VALID` — valid `workspace.json` (`locale: "tr" | "en"`) and `state/workflow.json`.
  2. `CG2_SOURCES_VERIFIED` — `sources/catalog.json` verified, zero blocked sources, explicit `L1`/`L2`/`L3` tiers.
  3. `CG3_EVIDENCE_LINKED` — `knowledge/evidence.jsonl` anchored to verified `source_id` records.
  4. `CG4_CLAIMS_AUDITED` — `knowledge/claims.jsonl` linked (zero orphans), isolated Layer B entailment verified (zero `CONTRADICTED`/`OVERREACH`/`UNSUPPORTED_NEI`), zero synthetic leaks, cross-doc consistent.
  5. `CG5_PACK_VALIDATED` — active Domain Pack validators pass, privacy scan clean, AI disclosure exported.
- **Outcome-First Principle:** An agent's verbal claim ("verified") NEVER substitutes for a passing `ri` CLI exit code (`0`).
- **Synthetic Data Isolation:** Demo/synthetic data MUST carry `SENTETİK` / `synthetic_demo` markers and MUST NEVER enter real Results or final `outputs/`.

## 3. Windows, Security & Privacy Guardrails

- **PowerShell 5.1 UTF-8 Safety:** Always pass structured JSON payloads via `--input <file.json>` or `--stdin` (never raw inline JSON CLI arguments). Never embed raw shell HTTP scrapers in skills.
- **Secret & PII Hygiene:** `OPENALEX_API_KEY` is read from env and sent ONLY via `Authorization: Bearer` header — never in URLs, `.research/cache/`, `stderr`, or `logs/provenance.jsonl`. Never commit raw secrets, emails, TCKN/PII, or raw prompt dumps.
- **Disposable Sandbox Boundary:** Write temporary payloads, caches, entailment packets, and traces strictly under `.research/` (git-ignored) to remain compatible with Codex MXC and Antigravity AppContainer sandboxes.
- **MIT/Apache/BSD License Hygiene (`CI-G8`):** Never add AGPL/GPL or non-OSI commercial-threshold dependencies (`pymupdf`, `fitz`, `mineru`, `magic-pdf`, `marker-pdf`).

## 4. Twelve Canonical Consolidated Skills (`ADR-005`)

- **9 Core Skills (`.agents/skills/<name>/`):**
  `init-research-workspace`, `design-research-study`, `discover-academic-sources`, `verify-academic-sources`, `extract-paper-evidence`, `synthesize-literature-claims`, `analyze-and-visualize-data`, `write-and-publish-manuscript`, `audit-and-review-research`.
- **3 Pack #1 Skills (`packs/tubitak-2209a/skills/<name>/` -> materialized flat into `.agents/skills/`):**
  `tubitak-2209a-prepare-proposal`, `tubitak-2209a-prepare-final-report`, `tubitak-2209a-sync-call-rules`.

## 5. Skill Authoring & Repository Maintenance (`CI-G1`..`CI-G8`)

- **Default User Install:** `uv run ri install-skills --global --json` copies all 12 flat skills physically into `~/.agents/skills/` (Antigravity + Codex) and `~/.claude/skills/` (Claude Code) with zero symlinks, keeping user research repos clean.
- **Engine Repo Editing Rule:** Edit Core skills ONLY under `.agents/skills/` and Pack skills ONLY under `packs/<pack_id>/skills/`. NEVER hand-edit `.claude/skills/`! After any skill edit, run:
  ```powershell
  uv run ri sync-adapters --local --json
  uv run ri sync-adapters --check --json
  ```
- **Portability Gates (`CI-G1`..`CI-G8`):** Byte-for-byte physical mirror (`CI-G1`), zero symlinks (`CI-G2`), strict 5-field frontmatter `name|description|license|compatibility|metadata` & zero host-specific macros (`CI-G3`), 1-level flat kebab-case depth & zero wildcard manifests (`CI-G4`), size budgets `AGENTS.md <= 200L/16KB` & `SKILL.md <= 500L/24KB` (`CI-G5`), `CLAUDE.md` `@AGENTS.md` <= 15L (`CI-G6`), Phase 2 role-compiler stub (`CI-G7`), pure UTF-8 no-BOM LF (`.ps1` CRLF) + MIT-clean dependencies (`CI-G8`).

## 6. Essential `ri` CLI Quick Reference

| Area | Commands |
| :--- | :--- |
| Workspace & Skills | `ri doctor` · `ri init --pack <id> --locale tr\|en` · `ri status` · `ri config show\|set --input <f>` · `ri install-skills --global` · `ri sync-adapters --check` |
| Discovery & Verify | `ri discover search\|snowball\|import` · `ri verify source\|catalog\|retractions` |
| Ingest & Knowledge | `ri ingest jats\|pdf\|draft` · `ri evidence add\|list\|query` · `ri claim add\|list` · `ri search <q>` |
| Audit & Export | `ri check gates\|writing\|consistency\|report\|privacy\|all --strict` · `ri audit prepare-entailment\|record-entailment` · `ri export bib\|csl\|table\|docx\|pdf\|ai-disclosure\|prov-jsonld` |
| Packs & Migration | `ri pack list\|validate\|enable\|check\|watch` · `ri migrate-legacy <dir> --out <new> [--dry-run]` |
