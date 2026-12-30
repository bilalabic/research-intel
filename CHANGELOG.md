# Changelog

All notable changes to **Research Intelligence Kit (`research-intel`)** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.4.0] - 2026-12-30

### Added
- **Meta-Analysis v2 (`ri stats meta`, `export/meta_analysis.py`, `export/meta_plots.py` — 0 new deps):** Added Pustejovsky-Rodgers SMD Egger test, Peters & Harbord `log_or` small-study bias tests, PET-PEESE, Mathur-VanderWeele non-affirmative worst-case & S-value sensitivity, Walsh Fragility Index (FI) & Atal Multi-Study FI (MFI), Subgroup `Q_between` + stratified Okabe-Ito Forest Plot (`--subgroup-col`), REML+KH Meta-Regression + Bubble Plot (`--moderators`, `--bubble-out`), Mantel-Haenszel & Peto rare-event binary pooling (`--binary-method mh|peto`, `--exclude-double-zero`) with double-zero warnings, CHE-RVE CR2 Satterthwaite clustered variance (`--cluster-col`, `--rho`), Influence Diagnostics, and Cumulative Meta-Analysis + Wetterslev $D^2$-adjusted OIS/RIS (R `metafor` parity `<= 2.64e-5 <= 5e-5`).
- **Forensics v2 — 19 MIT-Clean Checks (`ri check stats-integrity`, `audit/forensics_{numeric,sprite_port,extra}.py`):** Expanded deterministic forensic metascience from 15 to **19** clean-room checks by adding CLOSURE-lite exact bounded branch-and-bound DFS + Popoviciu Horns index `h` (`--exact-sprite`), `group_f` ANOVA consistency, `regression_table` (linear + OR/HR log-symmetry), `contingency_2x2` reconstruction, and Z-Curve 2.0 (ODR/EDR/ERR/Soric FDR + `K_sig < 20` advisory) with `0` clean-text false positives.
- **Cochrane 2026 INSPECT-SR, 11th JSON Schema, ORCID/ROR & RAISE 2025/2026 (`audit/appraisal.py`, `specs/schemas/appraisal.schema.json`, `audit/priority_screening.py`, `discovery/openalex.py`, `core/provenance.py`):** Added Cochrane 2026 **INSPECT-SR** 4-domain trustworthiness appraisal with `--auto-seed` (`ri appraisal record --tool inspect_sr`), the **11th** canonical Draft 2020-12 JSON schema (`specs/schemas/appraisal.schema.json`), GRADE Auto-OIS imprecision support, OpenAlex ORCID/ROR preservation + citation-integrity advisory, unbiased active-learning prevalence calibration (`ri screen prepare --random-sample` + Horvitz-Thompson/Chapman-Chao) + AI-vs-Human Sensitivity/Specificity/NPV Wilson CIs, and **RAISE 2025/2026** AI disclosure (`ri export ai-disclosure --format raise-2025`).
- **JATS & PDF Ingestion Precision (`ingest/jats.py`, `ingest/pdf_light.py`):** Preserved JATS `<tex-math>` / MathML equations and linked `<xref ref-type="bibr">` inline citations; added multi-page `(continued)` / `(devamı)` PDF table merging, XY-Cut++ table/figure pre-masking, and bounded structured PDF reference extraction.
- **Interactive HTML Evidence Dossier, 60s Offline `ri demo`, RIS & Interop (`export/html_dossier.py`, `cli/{cmd_demo,demo_workspace}.py`, `interop/{obsidian,quarto}.py`):** Added single-file offline 0-CDN strict-CSP **Interactive HTML Evidence Dossier** (`ri export report-html`) with 1-click `Claim → Quote → Source` audit drawer; `<3s` offline golden demo workspace (`ri demo`, explicitly labeled `SENTETİK / synthetic_demo`); RIS bibliography exporter (`ri export ris`); Obsidian 2026 `Synthesis-Graph.canvas` + `Dashboard.base`; and Quarto 1.5+ manuscript project bundle (`ri interop quarto-bundle`).
- **MCP `2026-07-28` Extensions & CLI DX (`mcp/{protocol,tools,transports}.py`, `core/explain.py`, `cli/{cmd_explain,cmd_workspace,app}.py`):** Added `SEP-2322` `resultType: "complete"`, `prompts/list` & `prompts/get`, `resources/templates/list` + confined `ri://workspace/*`, tool `outputSchema`/`title`/`annotations` (preserving ADR-006 5-tool budget), `tasks/cancel`, and RFC 9728 `public_base_url`/`authorization_servers`; expanded CLI to **34** top-level command groups with `ri status --next` + structured JSON `next_actions`, offline bilingual `ri explain <CODE>` / `--list`, `difflib` Did-You-Mean suggestions, and clean human table formatting in `ri mcp discover`.
- **7-Suite Offline Scientific Accuracy Benchmarks (`ri eval benchmark`, `evals/benchmarks.py`, `docs/BENCHMARKS.md`):** Added single-command `<3s` zero-LLM, zero-network benchmark suite (`metafor`, `dedup`, `forensics`, `screening`, `pdf`, `retrieval`, `drift` — `7/7` PASS, SHA-256 dataset fingerprinted) generating reproducible Markdown/JSON scorecards.
- **OSS Packaging, Supply-Chain Security & Governance (`.github/workflows/{ci,security,release}.yml`, `CODE_OF_CONDUCT.md`, `src/research_intel/py.typed`):** Added PEP 561 `py.typed` marker + `Typing :: Typed` classifier, PEP 639 SPDX `license = "MIT"` + `license-files = ["LICENSE"]` (`hatchling>=1.27`), dual `ri` + `research-intel` console scripts (`uvx research-intel`), leaner sdist excludes, 40-hex SHA-pinned GitHub Actions across a 12-job CI matrix (3 OS × Python `3.11`–`3.14` with pinned `mypy==2.5.0`), `security.yml` (`uv audit --locked --no-dev`, CodeQL, `zizmor`, OpenSSF Scorecard), `release.yml` (CycloneDX 1.5 SBOM, SLSA build provenance attestation, `benchmarks.json`, `SHA256SUMS.txt`, PyPI OIDC Trusted Publishing), Dependabot 7-day cooldown, `CODE_OF_CONDUCT.md` (Contributor Covenant v2.1), `.github/ISSUE_TEMPLATE/config.yml`, and expanded `CI-G9` scanning (`CONTRIBUTING.md`, `SECURITY.md`, `docs/guides/*.md`).

### Changed
- **Architecture Cycle Cuts (`4 -> 1`) & Hygiene:** Broke 3 of 4 runtime AST package cycles (leaving only `adapters <-> cli`) by extracting `core/http_transport.py`, `core/pack_registry.py`, `core/stats_primitives.py`, and zero-dep `schemas/_primitives.py`; replaced all 12 production `assert` statements and enabled Ruff `S101`; deduplicated TCKN/NTFS/drive-regex/CLI helpers; removed dead `--no-color` flag and 9 zero-caller constants.
- **Flagship Front-Door README & Zero-Drift Docs Sync:** Refreshed `README.md` with visual assets and synchronized version SSOT (`2.4.0` across `pyproject.toml`, `src/research_intel/__init__.py`, `CITATION.cff`), `AGENTS.md`, `SETUP.md`, `docs/README.md`, `docs/ARCHITECTURE.md`, `CONTRIBUTING.md`, `SECURITY.md`, `packs/tubitak-2209a/README.md`, and `docs/research/v2.3-autonomous-rd-report.md` (Post-Wave-9 & v2.4.0 Addendum).

### Security & Reliability
- **Concurrency, Windows Crash-Safety & SSRF/XXE Unification:** Centralized `retry_win_io` (`WinError 5/32`) across `read_text_utf8`, `read_jsonl`, `sha256_file`, `append_jsonl_locked`, and `write_bytes_atomic`; hardened shared SQLite locking & `enable_wal=False` read-only paths in `index/semantic_vec.py`, lock-guarded `verify_catalog` reload-merge, live locked counters in `knowledge/store.py` & `audit/entailment.py`, fail-closed `DOCX_UNREADABLE` in `capability_gates.py`, transient lock resilience in `cli/cmd_cache.py`, and `weakref.finalize` HTTP pool eviction in `mcp/mcp_server.py`.
- **Unified DNS-Pinning SSRF & Bounded Parsers:** Unified `PinnedPublicTransport` / `build_pinned_httpx_client` / `SsrfBlockedError(ValueError)` in `core/http_transport.py` across Zotero, GROBID, URL watch, and Semantic Scholar; enforced `MAX_PDF_BYTES`/`MAX_PDF_PAGES` in `docling_adapter`/`pdf_check`, `MAX_JATS_BYTES` + byte-level fail-closed `<!ENTITY` rejection (preserving benign PMC `<!DOCTYPE`) in `ingest/jats.py`, and `allow_marker=False` in `stats_integrity.py`.

### Performance
- **3–5× Startup & Lossless Hot-Loop Speedups:** Added PEP 562 lazy barrels (`TYPE_CHECKING`-typed) in `schemas`/`core`/`export`/`ingest` and handler-local lazy CLI imports (`build_parser(eager=True)`: `3.34 s -> 0.59 s`, full test suite `415 s -> 291 s`); lossless ASySD `discovery/dedup.py` exact equivalence + `O(1)` sound certificate (`N=600`: `48 s -> 0.77 s`); lossless `audit/claim_drift.py` inverted token index (`8.4 s -> 0.17 s`); PDFium `text_obj` FFI cache (`>98%` fewer FFI calls); `stats_integrity.py` `math.erfc` fast-path; and amortized HTTP cache eviction.

### Verification
- **Zero Dependency & Schema Drift:** `11` MIT/Apache/BSD runtime dependencies (`0` new mandatory deps), `0` LLM SDKs in Layer 0 Python, `SCHEMA_VERSION == "2.0.0"`, `11/11` Draft 2020-12 JSON schemas validated against live Pydantic models, and `4 -> 1` AST package cycle guard (`adapters <-> cli` only).
- **Quality, Benchmarks & Portability Gates:** **`1,151`** offline deterministic pytest tests passing across **`76`** `tests/test_*.py` files (`173` source modules), `0` `ruff` warnings (with `S101`), `0` `mypy==2.5.0` errors, `7/7` `ri eval benchmark --suite all --strict` PASS in `<3 s`, and `9/9` `CI-G1..CI-G9` PASS (`16` skills, `6` roles / `18/18` targets fresh, `0` symlinks) across the live 12-job cross-OS GitHub CI matrix (`ubuntu`/`macos`/`windows` × Python `3.11`–`3.14`).

## [2.3.0] - 2026-12-30

### Added
- **Deterministic Meta-Analysis & Plots (`ri stats meta`):** Random-effects/fixed-effects engine (`export/meta_analysis.py`, `export/meta_plots.py`) supporting `smd`, `md`, `log_or`, `log_rr`, `rd`, `fisher_z`, and generic effect sizes across `dl`, `pm`, `reml`, and `sj` estimators, modified Knapp-Hartung (`mkh`) and Wald CIs, Q-profile intervals, Egger/Begg/trim-and-fill publication bias checks, leave-one-out sensitivity, and publication-grade Okabe-Ito Forest and Contour-Enhanced Funnel plots (R `metafor` Colditz BCG parity within `<= 4.3e-5`).
- **Critical Appraisal & GRADE Certainty (`ri appraisal record|list|grade|plot`):** Full deterministic support for Cochrane RoB 2 (5 domains + signaling-question algorithm), ROBINS-I v2 (7 domains), QUADAS-2 (4 domains + applicability), GRADE 4-level certainty with bilingual TR/EN Summary of Findings (SoF) tables (`schemas/appraisal.py`, `audit/appraisal.py`), and traffic-light / summary bar plots (`export/appraisal_plots.py`).
- **Expanded Zero-Dep Forensic Metascience (`ri check stats-integrity`):** Added DEBIT, Bhatia-Davis variance bounds, Group-t / SD-vs-SE detection, ANCHOR, tortured-phrases lexicon scanner, duplicate-statistics checks, bounded seeded pure-NumPy SPRITE, Carlisle-Stouffer baseline randomization tests, and PORT correlation-matrix PSD / triangle-inequality checks (`audit/forensics_extra.py`, modularized into `audit/forensics_tortured.py`, `audit/forensics_numeric.py`, and `audit/forensics_sprite_port.py`).
- **Leak-Free SAFE Active-Learning Priority Screening (`ri screen prepare --prioritize`):** Pure NumPy/SciPy Complement Naive Bayes (`cnb`), Logistic Regression (`logreg`), and rubric rankers with strict Slot A / Slot B blinding (zero cross-slot leakage), SAFE/hypergeometric stopping telemetry (`ri screen stats --target-recall`), and deterministic tie-breaking (`audit/priority_screening.py`).
- **ASySD Multi-Source Deduplication (`discovery/dedup.py`):** Multi-stage bibliographic deduplication with strict DOI/Part/Erratum hard vetoes, monotonic survival preference, and auditable `dedup_log.jsonl`.
- **Two-Pass Academic Booktabs PDF Tables & Synthesis Graph Analytics (`ri synthesis analyze`):** Line-gated two-pass Booktabs table and caption recovery in `ingest/pdf_light.py`, plus Brandes betweenness centrality, Support PageRank, `contested_index`, blocked-triangle detection, and Retraction SPOF blast-radius analytics (`knowledge/synthesis_graph.py`).
- **Open Science Connectors & Offline Guardrails:** OpenAlex GROBID TEI-XML & cost estimation (`discovery/openalex.py`, `ingest/grobid_adapter.py`), OpenCitations Index v2 CC0 zero-key snowball fallback (`discovery/opencitations.py`), and offline curated Hijacked Journal Checker (`verify/hijacked_journals.py`).
- **Pluggable Zero-Mandatory-Dep Semantic Embedders & Passage Chunking:** Lazy optional adapters (`Model2VecEmbedder`, `FastEmbedEmbedder`, `is_model2vec_available()`, `is_fastembed_available()`, `resolve_embedder()`) and full-text `kind="passage"` chunking (`PassageChunk`, `chunk_fulltext_passages()`) in `index/semantic_vec.py` with fail-closed `RETRACTED_BLOCKED` / `UNVERIFIED_BLOCKED` isolation.
- **Draft 2020-12 Canonical JSON Schemas & Declarative Custom Packs:** Ten bundled Draft 2020-12 schemas (`specs/schemas/*.schema.json`), zero-Python declarative user packs (`src/research_intel/packs/declarative.py` under `.research/packs/` and `~/.research-intel/packs/`), four additional Turkish templates (`packs/*/templates/*.tr.md`), and full dual plugin bundles (`adapters/plugins.py`).
- **MCP `2026-07-28` Extensions & CLI DX:** `SEP-2640` (`skills/list`, `skills/get`, `skill://`), `SEP-2663` (`tasks/list`, `tasks/get` wrapping `batch/runner`), RFC 9728 `/.well-known/oauth-protected-resource`, `SEP-2243` `Mcp-Name`, shell completions (`ri completion bash|zsh|powershell`), HTTP cache inspection/pruning (`ri cache status|prune`), and portable `scripts/verify-local.sh` + `scripts/verify-local.ps1` (pure CRLF).
- **Cryptographic Provenance Hash Chain:** SHA-256 hash-chained `logs/provenance.jsonl` (`chain_prev_sha256` / `chain_event_sha256`) verified inside an expanded 8-stage `ri check all --strict` (`core/provenance.py`).
- **Day-1 New-Project Quality Scaffolding, Quality Blueprint & OSS Governance:** Localized (`tr|en`) workspace `README.md` & `RESEARCH_PLAN.md` seeded automatically by `ri init` (`core/workspace.py`), reusable `L0 → L4` Master Project Quality Blueprint ([`docs/guides/project-quality-blueprint.md`](docs/guides/project-quality-blueprint.md)), 60-second custom pack guide ([`docs/guides/custom-packs.md`](docs/guides/custom-packs.md)), Diátaxis docs hub ([`docs/README.md`](docs/README.md)), `ADR-001`/`ADR-004`–`ADR-013` registry ([`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)), `packs/README.md` + 5 `packs/<id>/README.md`, `CONTRIBUTING.md`, `SECURITY.md`, `CITATION.cff`, and `.github/` PR/issue templates.
- **13-Category Master Test Battery (`C1..C13`) & 16/16 Mutation Audit:** Eight offline deterministic test suites (`tests/test_master_01..08`, `105` tests, `11,490 LOC`) covering schema parity, golden math oracles, labeled TR+EN corpus P/R/F1, bilingual E2E workflows, CLI UX matrix, penetration testing, 8-thread concurrency, chaos/fault injection, MCP wire compliance, 3-host portability, seeded fuzzing, AST import-cycle guards, and **Category C13 live OS-subprocess & MCP stdio pipe E2E** (`tests/test_master_08_subprocess_protocols.py`, `16` tests), paired with a 16-mutant security/math/scientific-integrity mutation audit (`16/16 = 100.0%` kill score).

### Changed
- **Modular Architecture Refactors (100% Backward-Compatible Facades):** Decomposed six large modules (`src/research_intel/packs/generic_validators.py`, `discovery/orchestrator.py`, `cli/cmd_workspace.py`, `adapters/ci_gates.py`, `mcp/apps_ui.py`, and `audit/forensics_extra.py`) into focused sub-modules plus external `mcp/assets/evidence_explorer.html` with zero new AST package cycles.
- **Unified Error & Review-Packet Plumbing:** Consolidated exception hierarchy in `core/errors.py`, unified SHA-256 tamper-sealed review packet verification (`core/review_packets.py` with `hmac.compare_digest`), and shared `is_generated_report` / `strip_fenced_blocks(preserve_offsets=True)` utilities.
- **Incremental Turkish-Folded SQLite FTS5:** Switched `index/sqlite_fts.py` to incremental delta sync, dual TR/EN stemming + trigram recall (`Recall@10` `5.0% -> 100.0%`), and reader-safe atomic in-place WAL rebuild.
- **Wheel/Sdist Packaging & CI Workflow Hardening:** Bundled `evals/datasets` and `specs/schemas` via `pyproject.toml` `force-include` (preserving exact `11` MIT/Apache/BSD runtime dependencies, zero LLM SDKs, and `SCHEMA_VERSION == "2.0.0"`); enriched `pyproject.toml` metadata (`[project.urls]`, `classifiers`, `[tool.mypy]`, `sdist`/`wheel` excludes); hardened `.gitignore` and `.github/workflows/ci.yml` (`--frozen` / `--no-sync`, `mypy`, `uv build --wheel --sdist`).
- **Diátaxis Docs, 16-Skill Token Hygiene & Adapter Parity:** Refactored `README.md` (`19.7 KB -> 11.7 KB` covering all 32 CLI groups) and `SETUP.md` (pure How-To); synchronized `AGENTS.md`, `CHANGELOG.md`, [`docs/research/v2.3-autonomous-rd-report.md`](docs/research/v2.3-autonomous-rd-report.md), all 16 canonical `SKILL.md` playbooks (`-41.8%` description token reduction: `7.6 KB -> 4.4 KB`), 15/21 references, and all 6 compiled roles (`18/18` targets); tightened `CI-G9` to cover `*/references/*.md` and `packs/**/README.md`.

### Fixed
- **Provenance Hash-Chain Integrity (`knowledge/store.py`, `migrate/legacy.py`):** Routed all `record_evidence`, `record_claim`, and legacy migration audit writes through `core.provenance.record_events_batch()` so `verify_provenance_chain()` never breaks across mixed workflows.
- **SQLite FTS5 Concurrent WAL Rebuild (`index/sqlite_fts.py`):** Replaced destructive `-wal`/`-shm` unlinking during `rebuild_index(force=True)` with atomic single-transaction in-place WAL rebuild and strict corruption-only error classification (`_is_sqlite_corruption_error()`), preserving `docs_vec*` tables under concurrent readers.
- **Out-of-CWD `--workspace` Pack Resolution:** Forwarded `workspace_root` across `cli/cmd_pack.py`, `core/{workspace,doctor,quickstart}.py`, `audit/consistency.py`, and `src/research_intel/packs/{generic_validators,tubitak_2209a}.py` with fail-closed `Exit 2` (`WORKSPACE_NOT_FOUND`) on invalid explicit paths.
- **Claim-Drift Epistemic Hedge Separation (`audit/claim_drift.py`):** Separated epistemic hedges from associational verbs (`"linked to"`, `"associated"`) so `TIER_OVERCLAIM_DRIFT` is no longer suppressed on overclaiming `L2_ABSTRACT_ONLY` sentences.
- **DOCX `lxml` Ephemeral-Proxy `id()` Reuse (`ingest/draft.py`, `audit/privacy.py`):** Replaced `id(tc)` / `id(el)` integer-address tracking with strong-reference `_Element` sets so CPython GC address reuse can neither wipe unrelated DOCX table cells nor skip DOCX comment/footnote/endnote PII scanning.
- **TCKN-in-SHA-256 Privacy False Positive (`audit/privacy.py`, `core/security.py`, `migrate/legacy.py`):** Tightened `_ELEVEN_DIGITS_RE` to non-alphanumeric boundaries (`(?<![A-Za-z0-9])...(?![A-Za-z0-9])`), eliminating `0.041%`-per-hash (`~15%` per 100-event workspace) false `pii_tckn_detected` blocks on valid SHA-256 digests while keeping standalone/delimited TCKN detection intact.
- **Day-1 Scaffolding, CLI UX & Docs Parity Fixes:** Fixed fresh `ri init -> ri doctor` `MISSING_WORKSPACE_DIRS`, `tubitak-2209a` TYBS `outputs/drafts/tybs-application.md` discovery, `ri quickstart --locale en` `LOCALE_MISMATCH`, `ri export prisma-flow` help/metavar, broken `'ri knowledge'` hint (`'ri claim add'`), stale `RESEARCH_INTEL_MAILTO` (`CROSSREF_MAILTO`), `evals/promptfoo/promptfooconfig.yaml` keys, and `.codex/config.toml` size comment (`~4.4 KB`).
- **Cross-OS & Quality Gate Fixes:** Resolved all `5` baseline Linux test failures (`5 -> 0`), unified non-strict `CG5` provenance privacy scope across `check gates` / `check all` / MCP (`G2`), fixed POSIX backslash path handling in `export/meta_plots.py` (`G4`), aligned CLI flag hoisting (`G5`), and eliminated `219 -> 0` `mypy` errors across `src/research_intel/`.

### Removed
- Obsolete `docs/plans/v2.1-master-plan.{md,json}` planning artifacts (`0` code/test/CI references) and `18` verified zero-reference dead private symbols (`7` functions + `11` constants) across `src/research_intel/`.

### Security
- **DNS-Rebinding TOCTOU Defense:** Added `PinnedPublicBackend` / `PinnedPublicTransport` (`core/security.py`, `discovery/http_client.py`) performing single-lookup public-IP validation and IP-pinned TCP connections while preserving TLS SNI and `Host` headers.
- **PDF Hidden-Text Prompt-Injection Stripping:** Deterministically strips white-on-white, `<1pt` tiny-font, and invisible `Tr=3` text streams in `ingest/pdf_light.py` while emitting `PDF_HIDDEN_TEXT_INJECTION_DETECTED` warnings and preserving dark-banner legitimate text.
- **Hardened Parsers & Bounds:** Blocked YAML alias DAG bombs (`_NoAliasSafeLoader`), eliminated catastrophic ReDoS across privacy/stat regexes (`135x` to `50,611x` speedups), blocked POSIX backslash path escapes and NTFS reserved device names, hardened OpenAlex Bearer/HTTPS trust, OpenCitations DOI path validation, Hijacked Journal CSV symlink/`25 MiB` guards, and full `redact_recursive` scrubbing on MCP task responses.
- **Fail-Closed Retraction Isolation:** Prevented `RETRACTED_BLOCKED` and `UNVERIFIED_BLOCKED` records from leaking through semantic vector search, passage chunks, or FTS5 queries.

### Performance
- **Retraction Watch Inverted Index:** Rare-token inverted index + DOI fast path accelerated lookups by `>200,000x` (`5,710 ms -> 0.022 ms` at 15K rows; `<0.041 ms` at 60K rows).
- **PDF Anchoring & Layout:** LRU-cached `anchor_quote` accelerated normalized anchoring `231.9x` (`101.35 ms -> 0.437 ms`) and warm misses `370.2x` (`6,660.91 ms -> 17.99 ms`); graphical line gating accelerated `parse_pdf(..., extract_tables=True)` `2.26x` and Y-sweep `_merge_inline_boxes` `7.0x`.
- **Concurrent Discovery & HTTP Cache:** 4-provider parallel discovery (`max_workers=4`) achieved `3.82x` speedup with 100% deterministic output parity; backward-compatible ETag/`If-None-Match` 304 refresh, 1h negative 404/410 caching, and 64-hex bounded LRU eviction reduced redundant network calls.
- **Catalog, Store & FTS5:** Mutation-safe `O(1)` catalog indexes (`get_by_doi` `67.6x`, `get_by_id` `7.5x`), `2.74x` faster / `36.5%` lower-memory `save_catalog`, `7.3x` faster incremental FTS5 delta sync (`29.42 ms` vs v2.2.0), and deduplicated 8-stage `ri check all --strict` (`2.12x` faster on equivalent 4 stages).

### Verification
- **Zero Dependency, Schema & Packaging Drift:** `11` MIT/Apache/BSD runtime dependencies (`0` new mandatory deps), `0` LLM SDKs in Layer 0 Python, `SCHEMA_VERSION == "2.0.0"`, zero third-party dependency changes in `uv.lock` (root package version metadata only), and dual `wheel + sdist` byte-identical rebuild parity verified (`uv build --wheel --sdist`).
- **Quality & Portability Gates:** **`1,019`** offline deterministic pytest tests passing across **`65`** `tests/test_*.py` files (`0` failed, `0` skipped, `0` xfailed; including `105` Master Battery tests `C1..C13` with Category C13 live OS-subprocess & MCP stdio pipe E2E and `6/6` live new-project sandboxes), `0` `ruff` warnings, `0` `mypy` errors across `162` source files (`--python-version 3.11`), and `9/9` `CI-G1..CI-G9` PASS (`16` skills, `6` roles / `18/18` targets fresh, `91` files / `1,141` CLI commands, `0` symlinks).
- **Empirical Coverage & Mutation Audit:** Python `3.12.16` `sys.monitoring` execution coverage of **`162/162` (`100.0%`)** source modules (`0` unexecuted modules, including `src/research_intel/__main__.py`), **`44,151/50,180` (`87.99%`)** AST-executable lines, **`72,024/83,511` (`86.24%`)** bytecode lines, **`142/142` (`100.0%`)** direct functional module imports, and **`16/16` (`100.0%`)** security/math/scientific-integrity mutation kill score (`0` survivors after closing Round-1 blindspots `M03`, `M14`, and `M16`).

## [2.2.0] - 2026-12-22

### Added
- `packet_write_cli` role capability profile allowing transient JSON writes strictly under `.research/` while forbidding arbitrary file edits across `prisma-screener`, `paper-reader`, `evidence-verifier`, and `semantic-auditor`.
- Dual-pass entailment verification workflow (`--compare-input`) and Turkish PRISMA templates (`packs/literature-review/templates/review-protocol.tr.md`, `systematic-review.tr.md`).

### Changed
- Pilot-driven hardening across PDF XY-Cut++ ingestion/anchoring (`ingest/pdf_light.py`), atomic Knowledge Store writes (`knowledge/store.py`), SQLite FTS5 indexing (`index/sqlite_fts.py`), Turkish discovery connectors (`cli/cmd_discover_tr.py`), reconciliation/retraction verification (`verify/`), and audit modules (`audit/`).

## [2.1.1] - 2026-12-22

### Added
- Three-host `model_tier` role compiler (`fast`, `balanced`, `deep` mapped to Claude Code, Antigravity, and Codex model tiers) and two new compiled roles (`prisma-screener`, `semantic-auditor`) bringing the total to `6` roles / `18` compiled targets (`adapters/roles.py`).

### Changed
- Synchronized canonical skills, references, and documentation across `.agents/skills/`, `.claude/skills/`, and Domain Packs for Wave B workflows.

## [2.1.0] - 2026-12-18

### Added
- MIT-clean XY-Cut++ multi-column PDF layout engine (`ingest/pdf_light.py`), MIT forensic statistical integrity engine (`audit/stats_integrity.py` — `statcheck`, GRIM/A-GRIMMER, table sums, `df <= N-1`), 5-hop `living-watch`, zero-LLM `claim-drift`, PRISMA dual screening with PABAK/Gwet's AC1 and Mermaid/SVG flow export (`export/prisma_flow.py`), 4-class citation context audit, `CI-G9` mechanical CLI/docs grammar drift gate, and a 13-target fuzz test suite.

### Changed
- Hardened security and I/O layers (`core/security.py`, `core/io_utils.py`, `mcp/transports.py`), introduced lazy CLI/export/ingest barrels delivering `~30x` CLI startup speedup, and expanded `ri doctor --fix` and `ri quickstart`.

## [2.0.0] - 2026-12-16

### Added
- Phase 3 completion: thin MCP `2026-07-28` server (`mcp/protocol.py`, `mcp/tools.py`, `mcp/transports.py`), Antigravity MCP Apps UI (`ui://`, `mcp/apps_ui.py`), 3-host MCP config generator (`adapters/mcp_configs.py`), headless batch runner with optional Prefect adapter (`batch/`), Argument & Contradiction synthesis graph (`knowledge/synthesis_graph.py`), and lean Agent+Python cognitive role playbooks.

## [1.2.0] - 2026-12-16

### Added
- Phase 2 completion: five Domain Packs (`tubitak-2209a`, `literature-review`, `journal-article`, `thesis`, `grant-proposal`), Turkish academic connectors (TR Dizin, DergiPark OAI, YÖK HITL, Harman, Semantic Scholar batch), SQLite FTS5 + optional `sqlite-vec` semantic search (`index/`), Zotero/Obsidian/Pandoc interop (`interop/`), 3-target role compiler & Agent Plugins v1.0.0 (`adapters/`), extended statistics (`export/stats_extended.py`), and L2/L3 evaluation & 3-host parity tooling (`evals/`).

## [1.0.0] - 2026-12-16

### Added
- Initial Research Intelligence Kit lean core MVP implementing the three-tier hybrid architecture (`SCHEMA_VERSION = "2.0.0"`), Capability Gates `CG1..CG5`, deterministic discovery/verification/retraction checks, JATS/PDF/draft ingestion, evidence/claim store, DOCX/PDF/BibTeX/CSL/XLSX exporters, legacy `v0.1` workspace migrator, `12` portable skills, and `tubitak-2209a` Domain Pack #1.

[Unreleased]: https://github.com/bilalabic/research-intel/compare/v2.4.0...HEAD
[2.4.0]: https://github.com/bilalabic/research-intel/compare/v2.3.0...v2.4.0
[2.3.0]: https://github.com/bilalabic/research-intel/compare/v2.2.0...v2.3.0
[2.2.0]: https://github.com/bilalabic/research-intel/compare/v2.1.1...v2.2.0
[2.1.1]: https://github.com/bilalabic/research-intel/compare/v2.1.0...v2.1.1
[2.1.0]: https://github.com/bilalabic/research-intel/compare/v2.0.0...v2.1.0
[2.0.0]: https://github.com/bilalabic/research-intel/compare/v1.2.0...v2.0.0
[1.2.0]: https://github.com/bilalabic/research-intel/compare/v1.0.0...v1.2.0
[1.0.0]: https://github.com/bilalabic/research-intel/releases/tag/v1.0.0
