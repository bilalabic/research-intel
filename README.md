# Research Intelligence Kit (`research-intel`)

[![CI](https://github.com/bilalabic/research-intel/actions/workflows/ci.yml/badge.svg)](https://github.com/bilalabic/research-intel/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/version-2.3.0-blue.svg)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.11%20%E2%80%93%203.14-3776ab.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Layer 0](https://img.shields.io/badge/Layer%200-Zero%20LLM%20SDKs-0f766e.svg)](docs/ARCHITECTURE.md)
[![Tests](https://img.shields.io/badge/tests-1%2C019%2B%20offline-16a34a.svg)](scripts/verify-local.sh)
[![Gates](https://img.shields.io/badge/portability-CI--G1..CI--G9-0284c7.svg)](AGENTS.md)

[Setup](SETUP.md) · [Docs Hub](docs/README.md) · [Architecture & ADRs](docs/ARCHITECTURE.md) · [Quality Blueprint](docs/guides/project-quality-blueprint.md) · [Custom Packs](docs/guides/custom-packs.md) · [Agent Constitution](AGENTS.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md) · [Cite](CITATION.cff)

**Deterministic, evidence-grounded Research Intelligence Operating System** built for zero vendor lock-in across **Claude Code**, **OpenAI Codex**, and **Google Antigravity** (Windows 11 CPU-first, macOS, Linux).

`research-intel` runs **zero LLM SDKs and zero LLM API calls inside Python**. A lean 11-dependency MIT/Apache/BSD Python kernel (`ri` CLI) enforces the fail-closed scientific safety floor — bibliographic verification, retraction/hijacked-journal screening, exact PDF/JATS span anchoring, PRISMA dual screening, RoB 2 / GRADE appraisal, meta-analysis, and 15 forensic metascience checks — while your host AI agent executes portable cognitive playbooks.

---

## 60-Second Quickstart

```bash
# 1. Install `ri` globally with bundled packs, skills, role specs, and schemas
uv tool install .
# (Alternative without uv: pip install .)

# 2. Verify environment & install 16 portable skills + 6 compiled 3-host roles (zero symlinks)
ri doctor --json
ri install-skills --global --include-roles --json

# 3. Initialize a clean research workspace anywhere (bilingual tr | en)
ri init ./my-study --pack journal-article --locale en --title "My Empirical Study" --with-templates --json
ri quickstart --workspace ./my-study --json
ri status --workspace ./my-study --json
```

> **Next Steps:** See [`SETUP.md`](SETUP.md) for OS-specific setup, optional extras (`parse`, `semantic`, `eval`, `batch`), MCP `2026-07-28` host configs, headless batch specs, and environment variables. For engine development, see [`CONTRIBUTING.md`](CONTRIBUTING.md).

---

## Three-Tier Hybrid Architecture

```text
Layer 2 (Host `deep` Referee)   : Escalation referee, cross-study synthesis, 5-axis critique, 3-persona peer review, human tie-breaks
              ^  SHA-256 tamper-sealed packets (.research/)
Layer 1 (Host `fast`/`balanced`): 16 flat portable skills + 6 compiled 3-host roles (18 targets, read_only_cli / packet_write_cli)
              ^  `ri <cmd> --json` or thin stateless MCP 2026-07-28
Layer 0 (Python Kernel `ri`)    : 100% deterministic · 0 LLM SDKs · 11 MIT-clean deps · CG1..CG5 · 10 JSON schemas · hash-chained provenance
```

| Layer | Surface | Key Guarantees |
| :--- | :--- | :--- |
| **Layer 0 — Python Kernel** | `src/research_intel/` (`ri` CLI) | Zero LLM calls; concurrent zero-key discovery + ASySD dedup + TR connectors; Layer A verify/retractions + Hijacked Journal Guard; XY-Cut++ PDF/Booktabs + hidden-text stripping; TR/EN FTS5 + optional semantic passages; synthesis graph analytics; REML/mKH meta-analysis; RoB 2/ROBINS-I v2/QUADAS-2 & GRADE; 15 forensic checks; SHA-256 provenance chain |
| **Layer 1 — Host Subagents** | 16 Skills + 6 Compiled Roles | Isolated PRISMA dual screening (`prisma-screener`), PaperQA2 RCS extraction (`paper-reader`), isolated Layer B entailment (`evidence-verifier`), 4-class citation & drift checks (`semantic-auditor`), STORM TR/EN discovery (`lit-scout`) |
| **Layer 2 — Deep Referee** | `method-reviewer` + Human-in-the-Loop | Split-verdict escalation, TR↔EN semantic reranking, 3-persona adversarial peer review, and mandatory human PRISMA conflict resolution (`ri screen resolve`) |

Full subpackage map & canonical **`ADR-001` / `ADR-004`–`ADR-013` registry**: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

---

## Core Scientific Guarantees

### Tiered Evidence Model (`ADR-009`)

| Tier | Status | Fail-Closed Guarantee |
| :--- | :--- | :--- |
| `L1_FULLTEXT_SPAN` | Verified | Full text ingested (JATS/PDF) with `anchor_verified=True` (`page_no` + `charspan` / `bbox` or JATS `xpath`) |
| `L2_ABSTRACT_ONLY` | Verified | Verified abstract only (`full_text_read=False`); overreach blocked in Layer B |
| `L3_METADATA_CITED` | Verified | Real paywalled/book/thesis/legislation record (`span_verified=False`); never misrepresented as full text |
| `UNVERIFIED_BLOCKED` | **Blocked (`exit=4`)** | Fabricated or unresolved citation; fails closed |
| `RETRACTED_BLOCKED` | **Blocked (`exit=4`)** | Retracted source (Retraction Watch / Crossref / OpenAlex); fails closed unless `--allow-retracted-as-subject` |

### Five Core Capability Gates (`CG1`..`CG5`)

1. **`CG1_WORKSPACE_VALID`** — Valid `workspace.json` (`locale: tr|en`), `state/workflow.json`, and active Domain Pack.
2. **`CG2_SOURCES_VERIFIED`** — Verified `sources/catalog.json`, zero blocked sources, explicit `L1`/`L2`/`L3` tiers.
3. **`CG3_EVIDENCE_LINKED`** — `knowledge/evidence.jsonl` units anchored to verified sources.
4. **`CG4_CLAIMS_AUDITED`** — `knowledge/claims.jsonl` linked (zero orphans), Layer B entailment verified, zero synthetic leaks, consistent numbers.
5. **`CG5_PACK_VALIDATED`** — Active Domain Pack validators pass, privacy scan clean, AI disclosure exported.

---

## Domain Packs (5 Built-In + Zero-Python Custom Packs)

| Pack ID | Domain & Standards | Templates & Skills |
| :--- | :--- | :--- |
| `tubitak-2209a` | TÜBİTAK 2209-A Turkish proposals, TYBS & T07 final reports | Native TR `.md` / preserved T07 `.docx`; 3 pack skills |
| `literature-review` | PRISMA 2020 + RAISE (2025/2026) + Cochrane/Campbell/JBI/CEE 2025 | EN + `.tr.md` protocol & review templates; `literature-review-run-prisma` |
| `journal-article` | Peer-reviewed IMRaD articles (APA 7, IEEE, Vancouver) & R&R | EN + `.tr.md` manuscript & response templates; `journal-article-prepare-manuscript` |
| `thesis` | MSc / PhD dissertations with bilingual TR+EN abstracts | EN + `.tr.md` thesis outline; `thesis-prepare-dissertation` |
| `grant-proposal` | Competitive grants (Horizon, NSF, ERC, BAP) | EN + `.tr.md` proposal template; `grant-proposal-prepare-application` |
| *Custom JSON Packs* | Lab/journal rules in `.research/packs/` or `~/.research-intel/packs/` | Zero-Python JSON rules — [`docs/guides/custom-packs.md`](docs/guides/custom-packs.md) |

Full pack catalog, checklists, and stage graphs: [`packs/README.md`](packs/README.md).

---

## CLI Command Families (All 32 `ri` Commands)

All commands support `--json` and standard exit codes (`0` OK · `1` Error · `2` Schema/Usage · `3` Network/429 · `4` Integrity/Gate Block). Full flag reference: [`AGENTS.md`](AGENTS.md) §6.

| Domain | Commands |
| :--- | :--- |
| **Workspace & Diagnostics** | `ri init` · `ri quickstart` · `ri status` · `ri doctor` · `ri config show\|set` · `ri migrate-legacy` |
| **Discovery & Verify** | `ri discover search\|snowball\|import` · `ri tr-discover trdizin\|trdizin-import\|dergipark-oai\|yok-plan\|yok-import\|harman-oai\|s2-batch` · `ri verify source\|catalog\|retractions` |
| **PRISMA Screening** | `ri screen init-rubric\|prepare\|record\|resolve\|stats` *(isolated slots `a`/`b`, SAFE `--prioritize`, hypergeometric stopping)* · `ri export prisma-flow` |
| **Ingest, Index & Graph** | `ri ingest pdf\|jats\|draft` · `ri evidence add\|list\|query` · `ri claim add\|list` · `ri search` · `ri index rebuild\|status\|query` · `ri synthesis validate\|render\|analyze` |
| **Stats & Appraisal** | `ri stats wilson\|ttest\|mannwhitney\|anova\|kruskal\|kappa\|alpha\|power\|holm\|mcnemar\|meta` · `ri appraisal record\|list\|grade\|plot` *(RoB 2, ROBINS-I v2, QUADAS-2, GRADE SoF)* |
| **Forensic, Drift & Audit** | `ri check stats-integrity` *(15 MIT checks: statcheck, GRIM/A-GRIMMER, SPRITE, Carlisle-Stouffer, PORT)* · `ri check living-watch` · `ri check claim-drift` · `ri check gates\|writing\|consistency\|report\|privacy\|all` · `ri audit prepare-entailment\|record-entailment\|prepare-citation-context\|record-citation-context` |
| **Exports & Interop** | `ri export bib\|csl\|citations\|table\|docx\|pdf\|ai-disclosure\|prov-jsonld\|prisma-flow` · `ri interop zotero-pull\|zotero-push\|bbt-import\|obsidian-export\|pandoc-bundle` |
| **Packs, MCP & Batch** | `ri pack list\|validate\|enable\|check\|watch` · `ri mcp serve\|discover\|call\|generate-configs` *(MCP `2026-07-28`, `SEP-2640`, `SEP-2663`, RFC 9728, offline `ui://`)* · `ri batch validate\|run\|status` |
| **Adapters, DX & Evals** | `ri install-skills` · `ri sync-adapters` · `ri compile-roles` · `ri build-plugins` · `ri completion bash\|zsh\|powershell` · `ri cache status\|prune` · `ri eval list-tasks\|metrics\|mast\|parity\|score-offline` |

---

## Three-Host Compatibility (`CI-G1`..`CI-G9`)

`ri install-skills --global --include-roles --json` installs **16 flat skills** and compiles **6 neutral roles → 18 host targets** with **zero symlinks**:

| Host Agent | Skills Root | Compiled Roles (`CI-G7`) | `model_tier` (`fast` / `balanced` / `deep`) | Root Bridge |
| :--- | :--- | :--- | :--- | :--- |
| **Claude Code** | `~/.claude/skills/` *(physical mirror)* | `~/.claude/agents/*.md` *(local: `.claude/agents/`)* | `haiku` / `sonnet` / `opus` | `CLAUDE.md` (`@AGENTS.md`) |
| **OpenAI Codex** | `$HOME/.agents/skills/` | `~/.codex/agents/*.toml` *(local: `.codex/agents/`)* | `low` / `medium` / `high` | `AGENTS.md` + `.codex/config.toml` |
| **Google Antigravity** | `~/.agents/skills/` | `~/.gemini/config/agents/*.md` *(local: `.agents/agents/`)* | `flash` / `inherit` / `pro` | `AGENTS.md` |

---

## Documentation Hub & Verification

| Document | Purpose |
| :--- | :--- |
| [`SETUP.md`](SETUP.md) | Install, optional extras, 3-host config, MCP `2026-07-28`, batch, env vars & troubleshooting |
| [`docs/README.md`](docs/README.md) | Diátaxis documentation index |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Three-tier design, subpackage map, and canonical `ADR-001` / `ADR-004`–`ADR-013` registry |
| [`docs/guides/project-quality-blueprint.md`](docs/guides/project-quality-blueprint.md) | Reusable `L0 → L4` Project Quality Blueprint & Day-1 Kickoff Protocol (TR + EN) |
| [`docs/guides/custom-packs.md`](docs/guides/custom-packs.md) | 60-second Zero-Python declarative custom Domain Pack guide |
| [`packs/README.md`](packs/README.md) | Built-in Domain Packs reference index |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Developer workflow, SSOT skill/role editing, `./scripts/verify-local.{sh,ps1}`, AI PR disclosure |
| [`SECURITY.md`](SECURITY.md) | Supported versions, private vulnerability reporting, and fail-closed threat model |
| [`CHANGELOG.md`](CHANGELOG.md) | Full `v2.3.0` release notes (`SCHEMA_VERSION = "2.0.0"`) |
| [`docs/research/v2.3-autonomous-rd-report.md`](docs/research/v2.3-autonomous-rd-report.md) | Archived `v2.2.0 → v2.3.0` R&D audit, B1–B8 benchmarks, coverage & 16/16 mutation report |

**Local verification (contributors):** run `./scripts/verify-local.sh` (Linux/macOS) or `.\scripts\verify-local.ps1` (Windows) to execute `ruff`, `mypy`, `pytest`, `ri compile-roles --check --json`, and `ri sync-adapters --check --json`.

## License

MIT — see [LICENSE](LICENSE). Cite via [CITATION.cff](CITATION.cff).
