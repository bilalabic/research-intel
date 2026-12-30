# Architecture & ADR Registry (`research-intel`)

This document explains the **Three-Tier Hybrid Architecture** of **Research Intelligence Kit (`research-intel` v2.3.0)**, its deterministic module boundaries, security/provenance data flows, and the canonical **Architecture Decision Record (ADR) Registry** (`ADR-001`, `ADR-004`..`ADR-013`).

---

## 1. Core Architectural Thesis

**Scientific accuracy, bibliographic existence, retraction status, verbatim span anchoring (`page_no`/`charspan`/`bbox`), forensic statistical recomputation, and privacy boundaries are never entrusted to probabilistic LLM self-certification.**

Instead, `research-intel` separates **deterministic verification** from **cognitive reasoning** across three strictly layered tiers:

```text
+-----------------------------------------------------------------------------+
| LAYER 2 — High-Reasoning `deep` Referee & Lead Synthesis (Host Agent)       |
|   Escalation referee (split verdicts, low-density PDFs, ambiguous drift),   |
|   cross-study OpenScholar synthesis, 5-axis critique, 3-Persona adversarial |
|   peer review (`method-reviewer`), mandatory human PRISMA tie-breaks.       |
+--------------------------------------+--------------------------------------+
                                       | SHA-256 tamper-sealed packets (.research/)
                                       v
+-----------------------------------------------------------------------------+
| LAYER 1 — Parallel `fast` / `balanced` Host Subagents                       |
|   16 Flat Portable Skills (`agentskills.io`) + 6 Compiled 3-Host Roles      |
|   (`prisma-screener`, `paper-reader`, `evidence-verifier`,                  |
|    `semantic-auditor`, `lit-scout`, `method-reviewer` -> 18 host targets)   |
|   Isolated across Claude Code, OpenAI Codex, and Google Antigravity.        |
+--------------------------------------+--------------------------------------+
                                       | `ri <cmd> --json` or MCP `2026-07-28`
                                       v
+-----------------------------------------------------------------------------+
| LAYER 0 — Deterministic Python Kernel (`src/research_intel/`, CLI `ri`)     |
|   ZERO LLM SDKs / ZERO LLM API calls · 11 MIT/Apache/BSD runtime deps       |
|   Discovery & ASySD Dedup · Layer A Verify/Retractions/Hijacked Guard ·     |
|   XY-Cut++ PDF & JATS Ingest · TR/EN FTS5 & Optional Semantic Index ·       |
|   PRISMA Screening & SAFE Active Learning · Appraisal & GRADE · Meta &      |
|   15 Forensic Checks · Synthesis Graph Analytics · 5+ Custom Packs ·        |
|   10 Draft 2020-12 Schemas · Hash-Chained Provenance · CG1..CG5 · CI-G1..9  |
+-----------------------------------------------------------------------------+
```

---

## 2. Layer 0 Subpackage Map (`src/research_intel/`)

| Subpackage | Responsibility |
| :--- | :--- |
| `core/` | Workspace lifecycle (`workspace.json`, `state/workflow.json`), atomic file I/O & locks (`io_utils.py`), unified error hierarchy (`errors.py`), DNS-pinning SSRF & path/NTFS security (`security.py`), SHA-256 tamper-sealed review packets (`review_packets.py`), SHA-256 hash-chained provenance (`provenance.py`), Turkish text folding & fence-aware Markdown helpers (`text.py`), `doctor` & `quickstart` |
| `schemas/` | Canonical Pydantic v2 models (`SCHEMA_VERSION = "2.0.0"`) with 1:1 parity against the 10 Draft 2020-12 JSON schemas in `specs/schemas/` (`batch_spec`, `catalog`, `citation_context`, `claims`, `evidence`, `pack`, `provenance`, `screening`, `state`, `workspace`) plus `appraisal.py` |
| `discovery/` | Concurrent zero-key Day-1 discovery (`orchestrator.py`: OpenAlex + GROBID TEI-XML & cost estimation, Crossref Polite, Europe PMC, arXiv), OpenCitations v2 CC0 snowball fallback (`opencitations.py`), TR connectors (`tr_dizin.py`, `dergipark_oai.py`, `yok_hitl.py`), Semantic Scholar batch, ASySD deduplication (`dedup.py`), BibTeX/RIS importers (`importers.py`), and ETag/304 + 1h negative + 64-hex LRU HTTP cache (`http_client.py`) |
| `verify/` | Layer A bibliographic reconciliation (`reconcile.py`), offline rare-token Retraction Watch index (`retraction.py`), Preprint-to-VoR upgrades (`service.py`), and curated offline Hijacked Journal Guard (`hijacked_journals.py`) |
| `ingest/` | MIT-clean XY-Cut++ multi-column PDF parser & two-pass Booktabs table/caption recovery + hidden-text prompt-injection stripping (`pdf_light.py`), JATS XML & GROBID TEI adapters, draft Markdown/DOCX ingestion (`draft.py`), and opt-in Tier 2 IBM Docling adapter (`docling_adapter.py`, `<3.14`) |
| `index/` | Incremental WAL SQLite FTS5 with dual TR/EN morphological stemming & trigram recall (`sqlite_fts.py`) and opt-in `--extra semantic` hybrid RRF / pluggable zero-mandatory-dep dense embedders (`Model2VecEmbedder`, `FastEmbedEmbedder`, Tier S0 LSA fallback, fail-closed `kind="passage"` chunking in `semantic_vec.py`) |
| `knowledge/` | Atomic evidence & claim ledger (`store.py`), Turkish-folded fast in-memory search, and Argument & Contradiction Synthesis Graph validation, rendering, and analytics (`synthesis_graph.py`: Brandes centrality, Support PageRank, `contested_index`, Retraction SPOF blast radius) |
| `audit/` | Capability Gates `CG1..CG5`, PRISMA dual-screening & leak-free SAFE priority screening (`priority_screening.py`), Critical Appraisal & GRADE certainty (`appraisal.py`: RoB 2, ROBINS-I v2, QUADAS-2), 15 clean-room MIT forensic checks (`stats_integrity.py`, `forensics_extra.py` facade → `forensics_tortured.py`, `forensics_numeric.py`, `forensics_sprite_port.py`), 5-hop `living_watch.py`, zero-LLM `claim_drift.py`, Layer B entailment & 4-class citation context bridges, cross-doc `consistency.py`, `writing.py`, and `privacy.py` |
| `export/` | Deterministic statistics (`stats_extended.py`), FE/RE meta-analysis (`meta_analysis.py` — DL/PM/REML/SJ, mKH, Q-profile, Egger/Begg/trim-and-fill) & Okabe-Ito plots (`meta_plots.py`, `appraisal_plots.py`), PRISMA 2020 Mermaid/SVG flowcharts (`prisma_flow.py`), BibTeX/CSL-JSON/XLSX/DOCX/PDF, ICMJE/GAIDeT/TÜBİTAK ÜYZ AI disclosures, and PROV-JSONLD |
| `packs/` | Built-in Domain Pack registry (`registry.py`), specialized validators (`tubitak_2209a.py`, `generic_validators.py` facade → `val_{literature_review,journal_article,thesis,grant_proposal}.py`), and zero-Python declarative custom pack engine (`declarative.py`) |
| `adapters/` | Physical zero-symlink skill sync (`sync.py`), 3-target `model_tier` role compiler (`roles.py`), dual plugin bundler (`plugins.py`), 3-host MCP config generator (`mcp_configs.py`), and `CI-G1..CI-G9` gates (`ci_gates.py`, `ci_g9_grammar.py`) |
| `mcp/` | Thin stateless MCP `2026-07-28` server (`protocol.py`, `tools.py`, `transports.py`, `apps_ui.py` + `assets/evidence_explorer.html`) with `SEP-2640` `skills/*`, `SEP-2663` `tasks/*`, RFC 9728 OAuth metadata, `SEP-2243` routing headers, and offline `ui://research-intel/evidence-explorer` |
| `batch/` | Resumable headless Layer 0 batch pipeline runner (`spec.py`, `runner.py`) and optional lazy Prefect 3.0 wrapper (`prefect_flow.py`) |
| `interop/` | Zotero local/API pull & guarded push, Better BibTeX import, Obsidian vault export, and Pandoc `--citeproc` bundles |
| `evals/` | Deterministic evaluation metrics (`pass@k`/`pass^k`, judge kappa, L3 release gates), MAST trace scanner, 3-host cross-parity scorer, and Inspect AI L3 task definitions |
| `migrate/` | Lossless legacy `v0.1` `tubitak-2209a-kit` workspace migrator |
| `cli/` | Lazy-loaded `ri` CLI parser (`app.py`, 32 top-level command groups, structured `CliEnvelope` `--json`, standard exit codes `0`/`1`/`2`/`3`/`4`, live-parser shell completions) |

---

## 3. Core Invariants & Trust Boundaries

1. **Standard Exit Codes:** `0` OK · `1` Unexpected Error · `2` Schema/Usage Error · `3` Transient Network/429 Error · `4` Fail-Closed Scientific Integrity, Security, Pack, or CI Gate Block.
2. **Disposable Sandbox (`.research/`):** All caches, FTS5/vector indexes, SHA-256 tamper-sealed review packets (`.research/{screening,entailment,citation_context,drift}/`), batch checkpoints, and worker temp payloads live exclusively under git-ignored `.research/`.
3. **Hash-Chained Provenance:** Every state-changing Layer 0 action appends a SHA-256 chained event (`chain_prev_sha256` → `chain_event_sha256`) to `logs/provenance.jsonl`, verified mechanically in `ri check all --strict`.
4. **AST Cycle & Hygiene Guards:** Package dependency cycles are strictly bounded (`test_master_07_arch_cycles_contracts.py` — 0 new cycles allowed), runtime dependencies are locked at 11 MIT/Apache/BSD packages with zero LLM SDKs, and `CI-G1..CI-G9` guard all 3-host adapter artifacts.

---

## 4. Canonical ADR Registry (`ADR-001`, `ADR-004`–`ADR-013`)

All architectural references cited across `AGENTS.md`, `README.md`, `specs/`, `evals/`, and `src/research_intel/` resolve to the canonical decisions below:

| ADR | Status | Decision Title | Architectural Summary & Enforcement Surface |
| :--- | :--- | :--- | :--- |
| **ADR-001** | Accepted | **Three-Tier Hybrid Architecture & Headless Batch Boundary** | Separates deterministic zero-LLM Python Layer 0 (`ri` CLI + optional resumable headless `ri batch` / lazy Prefect 3.0 wrapper) from host-agent cognitive Layers 1 & 2. Enforced by `src/research_intel/batch/` and forbidden-import AST guards. |
| **ADR-004** | Accepted | **Single Canonical Root Constitution (`AGENTS.md` + `CLAUDE.md` Bridge)** | Establishes `AGENTS.md` (`<= 200` lines, `<= 16 KB`) as the single canonical instruction file across Claude Code, OpenAI Codex, and Google Antigravity, bridged to Claude Code via a physical `<= 15`-line `CLAUDE.md` (`@AGENTS.md`) with zero symlinks. Enforced by `CI-G2`, `CI-G5`, `CI-G6`. |
| **ADR-005** | Accepted | **Portable 5-Field Flat Agent Skills & Physical Mirroring** | Consolidates skills into 16 flat kebab-case `agentskills.io` directories (9 Core + 7 Pack skills) using the strict 5-field frontmatter intersection (`name`, `description`, `license`, `compatibility`, `metadata`), `<= 500L / 24 KB` budget, 1-level `references/`, and physical mirroring (`.agents/skills/` ↔ `.claude/skills/`). Enforced by `CI-G1`..`CI-G5`, `CI-G9`. |
| **ADR-006** | Accepted | **Thin Dual-Surface MCP `2026-07-28` Server & 3-Host Config Generator** | Exposes 5 coarse-grained tools over stateless JSON-RPC 2.0 (stdio + OAuth 2.1 Streamable HTTP `POST /mcp` + RFC 9728 + `SEP-2243` + `SEP-2640` `skills/*` + `SEP-2663` `tasks/*` + offline `ui://` app); permanently bans deprecated `2024-11-05` SSE, `roots/list`, `sampling/createMessage`, and `logging/setLevel`; pins `--workspace-root`. Enforced by `src/research_intel/mcp/` and `adapters/mcp_configs.py`. |
| **ADR-007** | Accepted | **Deterministic 3-Target `model_tier` Role Compiler & Capability Profiles** | Compiles 6 neutral role specs (`specs/roles/*.yaml`) into 18 host targets (`.claude/agents/*.md`, `.agents/agents/*.md`, `.codex/agents/*.toml`) with `fast`/`balanced`/`deep` tier mapping, Antigravity native tool allowlist validation, and strict `read_only_cli` vs `packet_write_cli` sandboxing. Enforced by `adapters/roles.py` and `CI-G7`. |
| **ADR-008** | Accepted | **Disposable Derived Search Index & Researcher Tool Interop** | Keeps SQLite FTS5 (`.research/index.db`) and opt-in `--extra semantic` (`sqlite-vec` / pluggable `Model2Vec` / `FastEmbed` / Tier S0 LSA fallback) strictly disposable and rebuildable from canonical JSON/JSONL, with Zotero/BBT/Obsidian/Pandoc interop keeping source-of-truth files human-readable. Enforced by `index/` and `interop/`. |
| **ADR-009** | Accepted | **Tiered Evidence Model & Fail-Closed Scientific Integrity** | Classifies every source into honest evidence tiers (`L1_FULLTEXT_SPAN`, `L2_ABSTRACT_ONLY`, `L3_METADATA_CITED`, `UNVERIFIED_BLOCKED`, `RETRACTED_BLOCKED`), enforces Layer A bibliographic reconciliation, Retraction Watch + Preprint-to-VoR checks, and fails closed (`exit_code = 4`) on unverified/retracted sources or tier inflation. Enforced by `schemas/common.py`, `verify/`, and `CG2`–`CG4`. |
| **ADR-010** | Accepted | **Zero-Key Day-1 Ethical Discovery & Secret Hygiene** | Guarantees Day-1 operation with zero API keys (Crossref Polite, Europe PMC, arXiv, OpenCitations v2 CC0, graceful OpenAlex, TR Dizin JSON, DergiPark OAI-PMH), enforces polite rate-pacing, forbids HTML scraping and automated `tez.yok.gov.tr` harvesting (YÖK HITL only), and confines optional API keys strictly to env/headers (never URLs, caches, or logs). Enforced by `discovery/` and `core/security.py`. |
| **ADR-011** | Accepted | **MIT/Apache/BSD Dependency Hygiene & Zero-Framework Policy** | Restricts Layer 0 to permissive OSI licenses (MIT/Apache/BSD), bans AGPL/GPL packages (`pymupdf`, `fitz`, `mineru`, `magic-pdf`, `marker-pdf`) and LLM/agent frameworks (`langchain`, `langgraph`, `crewai`, `autogen`), and gates optional IBM Docling ONNX behind `--extra parse` with `python_version < '3.14'`. Enforced by `CI-G8` and `ri doctor`. |
| **ADR-012** | Accepted | **Turkish Academic Ecosystem & Bilingual (`tr\|en`) Determinism** | Provides first-class Turkish folding (`İ`/`ı`/`ğ`/`ş`/`ç`/`ö`/`ü`), dual TR/EN FTS5 stemming, ethical TR connectors (TR Dizin, DergiPark OAI, YÖK HITL, Harman), TÜBİTAK 2209-A call-rule/TYBS/T07 governance, and localized `.tr.md` templates across all packs without breaking Windows PowerShell 5.1 UTF-8 determinism. Enforced by `core/text.py`, `discovery/tr_*`, and `packs/`. |
| **ADR-013** | Accepted | **Three-Layer Evaluation, Adversarial Red-Team & 3-Host Cross-Parity Harness** | Pairs offline deterministic checks (`L1`) with 8-class adversarial testing (`ADV-01..ADV-08` in `evals/datasets/adversarial_l2.json` & `evals/promptfoo/promptfooconfig.yaml`), `L3` golden tasks (`GT-01..GT-05`), UC Berkeley MAST multi-agent trace scanning, calibrated judge kappa (`>= 0.80`), `pass^3` reliability gates, and 3-host cross-parity scoring. Enforced by `src/research_intel/evals/` and `ri eval`. |
