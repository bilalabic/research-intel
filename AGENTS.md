# Research Intelligence Kit (`research-intel`) — Canonical Agent Constitution

> **TR / EN:** Bu dosya Claude Code (`CLAUDE.md` -> `@AGENTS.md`), OpenAI Codex ve Google Antigravity için tek kanonik kök talimat dosyasıdır (<= 200 satır, <= 16 KB, sıfır symlink).
> Single canonical root instruction file across Claude Code, OpenAI Codex, and Google Antigravity (`ADR-004`, `CI-G5`, `CI-G6`).

## 1. Three-Tier Hybrid Architecture (Üç Katmanlı Hibrit Mimari)

1. **Layer 0 — Deterministic Python Kernel (`src/research_intel/`, CLI `ri`):**
   - **Zero LLM API calls inside Python.** Concurrent discovery + ASySD dedup (DNS-pinning `PinnedPublicTransport`, ETag/304 & LRU HTTP cache via `ri cache`, OpenAlex ORCID/ROR & TEI-XML, OpenCitations v2 CC0 snowball fallback), TR connectors, Layer A verification/retractions/VoR + offline Hijacked Journal guard, MIT-clean XY-Cut++ PDF/JATS ingestion (`pypdfium2` + `pdfplumber`, math/citation/continued-table precision), incremental Turkish-folded & SQLite FTS5 search, synthesis graph validation & analytics (`ri synthesis analyze`), extended statistics & Meta-Analysis v2 (`ri stats meta` — REML/DL/PM/SJ, mKH, Pustejovsky-Rodgers/Peters/Harbord/PET-PEESE, Mathur-VanderWeele, FI/MFI, subgroup/meta-regression/MH/Peto/CHE-RVE/OIS), critical appraisal & GRADE certainty (`ri appraisal record|list|grade|plot` — Cochrane RoB 2, ROBINS-I v2, QUADAS-2, Cochrane 2026 INSPECT-SR, GRADE SoF + Auto-OIS), 19 MIT forensic checks (`ri check stats-integrity` — `statcheck`/GRIM/A-GRIMMER/DEBIT/Bhatia-Davis/group-t/ANCHOR/tortured-phrase/duplicate-stats/SPRITE/CLOSURE-lite/Carlisle-Stouffer/PORT/group-F/regression-table/2x2/Z-Curve 2.0), leak-free SAFE priority screening (`ri screen prepare --prioritize --random-sample N`), 5-hop `living-watch` (`ri check living-watch`), zero-LLM `claim-drift` (`ri check claim-drift`), SHA-256 tamper-sealed review packets (`.research/screening/`, `.research/entailment/`, `.research/citation_context/`, `.research/drift/`) & hash-chained provenance (`ri check all`), Capability Gates (`CG1`..`CG5`), 5 built-in + zero-Python declarative custom packs (`.research/packs/`), 11 Draft 2020-12 JSON schemas (`specs/schemas/`), interop (Zotero/Obsidian Canvas+Bases/Pandoc/Quarto `ri interop quarto-bundle`), MCP `2026-07-28` (`SEP-2322`, `SEP-2640` `skills/*`, `SEP-2663` `tasks/*`, `prompts/*`, `resources/templates/list`, RFC 9728 OAuth), headless batch, `ri demo`, `ri explain`, `ri status --next`, shell completions (`ri completion`), 7-suite offline scientific benchmarks (`ri eval benchmark`), and exports (`ri export prisma-flow`, offline HTML Dossier `report-html`, RIS, DOCX/PDF/BibTeX/CSL, RAISE 2025/2026 AI disclosure) run deterministically via `ri <cmd> --json` (or `uv run ri <cmd> --json` inside the engine checkout).
   - **Standard Exit Codes:** `0` OK · `1` Unexpected Error · `2` Schema/Usage Error · `3` Transient Network/429 Error (never misclassified as conflict) · `4` Fail-Closed Scientific Integrity, Pack Check, or CI Gate Block.
2. **Layer 1 — Parallel `fast` / `balanced` Host Subagents (16 Consolidated Skills + Compiled Roles):**
   - High-volume isolated PRISMA dual-screening (`prisma-screener`, `fast`), PDF/JATS PaperQA2 RCS extraction (`paper-reader`, `fast`), Layer B claim entailment (`evidence-verifier`, `fast`), 4-class citation context & `claim-drift` semantic cross-check (`semantic-auditor`, `fast`), and STORM TR/EN multi-perspective discovery (`lit-scout`, `balanced`) execute inside host subagents via portable 5-field `SKILL.md` + `references/*.md` + compiled roles (`specs/roles/*.yaml`).
3. **Layer 2 — High-Reasoning `deep` Referee & Lead Synthesis:**
   - Split-verdict/ambiguity escalation (low-density/multi-table PDFs, split screening/entailment verdicts, ambiguous drift), OpenScholar cross-study synthesis & TR↔EN semantic reranking, 5-axis Semantic Manuscript Critique, 3-Persona adversarial peer review (`method-reviewer`, `deep`), and mandatory human tie-breaks (`ri screen resolve`).

## 2. Scientific Integrity & Fail-Closed Rules (Bilimsel Bütünlük Kuralları)

- **Tiered Evidence (`ADR-009`):** `L1_FULLTEXT_SPAN` (full text + `anchor_verified=True`), `L2_ABSTRACT_ONLY` (`full_text_read=False`, abstract scope only), `L3_METADATA_CITED` (`span_verified=False`, never presented as read full text), `UNVERIFIED_BLOCKED` & `RETRACTED_BLOCKED` (**fail-closed `exit_code=4`** unless `--allow-retracted-as-subject` meta-research approval).
- **Five Non-Linear Core Capability Gates (`state/workflow.json`):**
  1. `CG1_WORKSPACE_VALID` — valid `workspace.json` (`locale: "tr" | "en"`) and `state/workflow.json`.
  2. `CG2_SOURCES_VERIFIED` — `sources/catalog.json` verified, zero blocked sources, explicit `L1`/`L2`/`L3` tiers.
  3. `CG3_EVIDENCE_LINKED` — `knowledge/evidence.jsonl` anchored to verified `source_id` records.
  4. `CG4_CLAIMS_AUDITED` — `knowledge/claims.jsonl` linked (zero orphans), isolated Layer B entailment passed, zero synthetic leaks, cross-doc consistent.
  5. `CG5_PACK_VALIDATED` — active Domain Pack validators pass, privacy scan clean, AI disclosure exported.
- **Outcome-First & Synthetic Isolation:** Verbal claims never substitute for `ri` exit `0`. Demo/synthetic data MUST carry `SENTETİK` / `synthetic_demo` and never enter real Results or final `outputs/`.

## 3. Windows, Security & Privacy Guardrails

- **PowerShell 5.1 UTF-8 Safety:** Always pass structured JSON/YAML payloads via `--input <file.json>` or `--stdin` (never raw inline JSON CLI arguments). Never embed raw shell HTTP scrapers in skills.
- **Secret & PII Hygiene:** `OPENALEX_API_KEY` (`Authorization: Bearer`), `S2_API_KEY` (`x-api-key`), `ZOTERO_API_KEY`, and `RI_MCP_AUTH_TOKEN` stay strictly in env/headers — never in URLs, `.research/cache/`, `stderr`, or `logs/provenance.jsonl`.
- **Disposable Sandbox Boundary:** Write caches, FTS5 index, SHA-256 review packets (`.research/screening/`, `.research/entailment/`, `.research/citation_context/`, `.research/drift/`), batch checkpoints, and worker payloads strictly under `.research/` (git-ignored).
- **MIT/Apache/BSD Hygiene (`CI-G8`):** Never add AGPL/GPL or framework bloat (`pymupdf`, `fitz`, `mineru`, `magic-pdf`, `marker-pdf`, `langgraph`, `crewai`, `langchain`, `autogen`, `pyautogen`).

## 4. Sixteen Canonical Consolidated Skills & Six Compiled Roles (`ADR-005`, `ADR-007`)

- **9 Core Skills (`.agents/skills/<name>/`):**
  `init-research-workspace`, `design-research-study`, `discover-academic-sources`, `verify-academic-sources`, `extract-paper-evidence`, `synthesize-literature-claims`, `analyze-and-visualize-data`, `write-and-publish-manuscript`, `audit-and-review-research`.
- **7 Pack Skills across 5 Domain Packs (`packs/<pack_id>/skills/<name>/` -> materialized flat into `.agents/skills/`):**
  - `tubitak-2209a`: `tubitak-2209a-prepare-proposal`, `tubitak-2209a-prepare-final-report`, `tubitak-2209a-sync-call-rules`.
  - `literature-review`: `literature-review-run-prisma`.
  - `journal-article`: `journal-article-prepare-manuscript`.
  - `thesis`: `thesis-prepare-dissertation`.
  - `grant-proposal`: `grant-proposal-prepare-application`.
- **6 Compiled 3-Host Roles (`specs/roles/*.yaml` -> 18 targets under `.claude/agents/`, `.agents/agents/`, `.codex/agents/`):**
  `prisma-screener` (`fast`, `packet_write_cli`), `paper-reader` (`fast`, `packet_write_cli`), `evidence-verifier` (`fast`, `packet_write_cli`), `semantic-auditor` (`fast`, `packet_write_cli`), `lit-scout` (`balanced`, `read_only_cli`), `method-reviewer` (`deep`, `read_only_cli`) — `model_tier` maps `fast` -> `haiku`/`flash`/`low` · `balanced` -> `sonnet`/`inherit`/`medium` · `deep` -> `opus`/`pro`/`high`. `packet_write_cli` allows transient JSON writes solely under `.research/` (forbids `edit_file`/`Edit`).

### Codex Skill Selection Matrix (Disambiguation When `omit_skill_descriptions = true`)

| User Intent | Choose This Skill | Delegate / Do Not Confuse With |
| :--- | :--- | :--- |
| General prose edit, semantic critique, DOCX/PDF export | `write-and-publish-manuscript` | Pack rules live in `journal-article-prepare-manuscript` / `thesis-prepare-dissertation` |
| Peer-reviewed IMRaD journal article (APA7/IEEE/Vancouver, R&R) | `journal-article-prepare-manuscript` | Delegates prose/DOCX/PDF to `write-and-publish-manuscript` |
| MSc/PhD thesis chapters & bilingual TR+EN abstracts | `thesis-prepare-dissertation` | Delegates prose/DOCX/PDF to `write-and-publish-manuscript` |
| General STORM + TR/EN literature search or synthesis | `discover-academic-sources` / `synthesize-literature-claims` | Use `literature-review-run-prisma` ONLY for formal PRISMA 2020 systematic reviews |
| Formal PRISMA 2020 systematic review protocol & screening math | `literature-review-run-prisma` | Delegates search/extraction/synthesis to core skills |
| TÜBİTAK 2209-A Turkish undergraduate proposal / TYBS | `tubitak-2209a-prepare-proposal` | Do NOT use `grant-proposal-prepare-application` for 2209-A |
| Non-2209-A competitive grant (Horizon, NSF, ERC, BAP) | `grant-proposal-prepare-application` | Do NOT use `tubitak-2209a-prepare-proposal` outside 2209-A |

## 5. Skill Authoring & Repository Maintenance (`CI-G1`..`CI-G9`)

- **Default User Install:** `ri install-skills --global --include-roles --json` (preview with `--dry-run`) copies all **16 flat skills** into `~/.agents/skills/` and `~/.claude/skills/` and compiles all **6 roles** (18 targets) into `~/.claude/agents/`, `~/.gemini/config/agents/`, and `~/.codex/agents/` with zero symlinks.
- **Engine Repo Editing Rule:** Edit Core skills ONLY under `.agents/skills/`, Pack skills ONLY under `packs/<pack_id>/skills/`, and Role specs ONLY under `specs/roles/`. NEVER hand-edit `.claude/skills/` or compiled agent files! After edits, run:
  ```powershell
  uv run ri compile-roles --json
  uv run ri sync-adapters --local --json
  uv run ri sync-adapters --check --json
  ```
  Run `./scripts/verify-local.sh` for one-command local verification (`ruff`, pinned `mypy==2.5.0`, `pytest`, `compile-roles --check`, `sync-adapters --check`).
- **Portability & Grammar Gates (`CI-G1`..`CI-G9`):** Mirror parity (`CI-G1`), zero symlinks (`CI-G2`), strict 5-field frontmatter & zero forbidden macros (`CI-G3`), 1-level flat kebab-case & zero wildcard manifests (`CI-G4`), size budgets `AGENTS.md <= 200L/16KB` & `SKILL.md <= 500L/24KB` (`CI-G5`), `CLAUDE.md` `@AGENTS.md` <= 15L (`CI-G6`), live 3-target role compiler freshness & Antigravity tool allowlist (`CI-G7`), pure UTF-8 no-BOM LF/`.ps1` CRLF + MIT-clean deps (`CI-G8`), mechanical CLI-vs-Skills/Checklists/Docs grammar drift & zero legacy `tools/*.py` (`CI-G9`).

## 6. Essential `ri` CLI Quick Reference

| Area | Commands |
| :--- | :--- |
| Workspace & Adapters | `ri doctor [--fix]` · `ri init --pack <id> --locale tr\|en` · `ri demo [--pack literature-review\|journal-article\|tubitak-2209a] [--locale tr\|en]` · `ri quickstart` · `ri status [--next]` · `ri explain [CODE] [--list]` · `ri config show` · `ri config set --input <f>` · `ri install-skills --global [--include-roles] [--dry-run]` · `ri sync-adapters --check` · `ri completion bash\|zsh\|powershell [--out PATH]` · `ri cache status` · `ri cache prune [--older-than-days N] [--max-mb M] [--dry-run]` |
| Discovery, Verify & Screen | `ri discover search\|snowball\|import` · `ri tr-discover trdizin\|trdizin-import\|dergipark-oai\|yok-plan\|yok-import\|harman-oai\|s2-batch` · `ri verify source\|catalog\|retractions` · `ri screen init-rubric\|record\|resolve` · `ri screen prepare --stage title_abstract\|full_text --slot a\|b [--prioritize] [--ranker auto\|cnb\|logreg\|rubric] [--random-sample N]` · `ri screen stats [--target-recall R]` |
| Ingest, Index & Graph | `ri ingest jats\|pdf <path> --source-id <id> --out <out.doc.json> [--no-catalog-update]` · `ri ingest draft <md>` · `ri evidence add\|list\|query` · `ri claim add\|list` · `ri search <q>` · `ri index rebuild` · `ri index status` · `ri index query <q> [--limit 20] [--semantic] [--include-excluded]` · `ri synthesis validate\|render` · `ri synthesis analyze [--input FILE] [--stdin] [--top N]` |
| Stats, Appraisal, Audit & Export | `ri stats wilson\|ttest\|mannwhitney\|anova\|kruskal\|kappa\|alpha\|power\|holm\|mcnemar` · `ri stats meta (--input FILE \| --stdin) [--measure auto\|generic\|smd\|md\|log_or\|log_rr\|rd\|fisher_z] [--estimator dl\|pm\|reml\|sj] [--ci mkh\|wald] [--binary-method ivw\|mh\|peto] [--subgroup-col COL] [--moderators M] [--cluster-col COL] [--forest-out PATH] [--funnel-out PATH] [--bubble-out PATH]` · `ri appraisal record\|list\|grade\|plot` · `ri check gates --strict` · `ri check writing <md> --strict` · `ri check stats-integrity [--input FILE] [--stdin] [--checks CHECK ...] [--scale-min LOWER --scale-max UPPER] [--binary] [--exact-sprite] [--strict]` · `ri check living-watch [--strict]` · `ri check claim-drift [--prepare-drift-packet] [--strict]` · `ri check all [--skip CHECK] --strict` · `ri check consistency` · `ri check report <docx>` · `ri check privacy` · `ri audit prepare-entailment` · `ri audit record-entailment (--input FILE \| --stdin) [--compare-input FILE] [--strict]` · `ri audit prepare-citation-context\|record-citation-context` · `ri export bib\|csl\|ris\|citations\|table\|docx\|pdf\|report-html\|ai-disclosure\|prov-jsonld` · `ri export prisma-flow [--format mermaid\|svg\|both\|json] [--locale auto\|tr\|en] [--out PATH] [--strict]` |
| Packs, Interop & Ops | `ri pack list\|validate\|enable\|check\|watch` · `ri interop zotero-pull\|zotero-push\|bbt-import\|obsidian-export\|pandoc-bundle\|quarto-bundle` · `ri mcp serve\|discover\|call\|generate-configs` · `ri batch validate\|run\|status` · `ri compile-roles [--check]` · `ri build-plugins --out <dir>` · `ri eval benchmark\|list-tasks\|metrics\|mast\|parity\|score-offline` · `ri migrate-legacy <dir> --out <new> [--dry-run]` |
