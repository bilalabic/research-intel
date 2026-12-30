<div align="center">

![Research Intelligence Kit (research-intel)](https://raw.githubusercontent.com/bilalabic/research-intel/main/docs/assets/hero-banner.svg)

[![CI](https://github.com/bilalabic/research-intel/actions/workflows/ci.yml/badge.svg)](https://github.com/bilalabic/research-intel/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/bilalabic/research-intel?color=2563eb)](https://github.com/bilalabic/research-intel/releases/latest)
[![Python](https://img.shields.io/badge/python-3.11%20%E2%80%93%203.14-3776ab.svg)][py]
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)][lic]
[![Layer 0](https://img.shields.io/badge/Layer%200-Zero%20LLM%20SDKs-0f766e.svg)][arch]
[![MCP](https://img.shields.io/badge/MCP-2026--07--28-0284c7.svg)][setup]

[Setup][setup] · [Benchmarks][bench] · [Architecture][arch] · [Docs Hub][docs] · [Custom Packs][pg] · [Agent Constitution][agents] · [Contributing][dev] · [Security][sec] · [Changelog][cl] · [Cite][cite]

</div>

AI coding agents are great at reading and writing — and notorious for fabricating citations, citing retracted papers, and hallucinating statistics. **`research-intel`** separates **deterministic scientific verification (Layer 0 Python)** from **cognitive reasoning (your host AI agent)** so unverified claims fail closed (`exit 4`) before they ever reach a manuscript.

- **Zero LLM SDKs:** Lean 11-dependency MIT/Apache/BSD Python kernel (`ri`) runs offline verification, deduplication, PDF/JATS anchoring, meta-analysis, and 19 forensic checks with zero API calls.
- **Zero vendor lock-in:** Runs across **Claude Code**, **OpenAI Codex**, and **Google Antigravity** via 16 flat portable skills, 6 compiled roles, and stateless MCP `2026-07-28`.
- **Publication-ready outputs:** Exports PRISMA 2020 SVGs, Okabe-Ito plots, GRADE tables, Quarto/Obsidian/Zotero bundles, and offline HTML5 Evidence Dossiers with 1-click traceability.

## Try It in 30 Seconds

Zero internet, zero API keys — run a complete offline walkthrough:

```bash
# Install globally (or check CLI via: uvx research-intel --version)
uv tool install .

# Generate an offline synthetic demo workspace (--locale en | tr)
ri demo ./demo --locale en
```

```text
[OK] ri demo — Offline SYNTHETIC / synthetic_demo (0 internet, 0 API keys)
  1. Retracted Source Quarantined : Vance2022RetractedDemo (RETRACTED_BLOCKED)
  2. Abstract-Only Tier Flagged   : Patel2025AbstractDemo (L2_ABSTRACT_ONLY)
  3. PRISMA Conflict Resolved     : src-demo-0004 (human tie-break)
  4. Synthesis Contradiction      : clm-demo-0002 CONTRADICTS clm-demo-0001
  5. statcheck Draft Catch        : STATCHECK_DECISION_ERROR (t(48) = 1.20, p = .012 -> p = 0.236)
  6. Provenance SHA-256 Chain     : ok=True (20 hash-chained events)
Outputs:
  - ./demo/outputs/prisma-flow.svg        (PRISMA 2020 dual-branch SVG)
  - ./demo/outputs/evidence-dossier.html  (offline HTML5 dossier, 1-click traceability)
```

Start a real study and install 3-host skills/roles (extras & MCP in [`SETUP.md`][setup]):

```bash
ri install-skills --global --include-roles --json
ri init ./my-study --pack journal-article --locale en --with-templates --json
ri status --workspace ./my-study --next
```

## Real Deterministic Outputs & Architecture

Generated offline by the `ri` Python kernel — zero mockups.

| PRISMA 2020 Flow SVG (`ri export prisma-flow`) | Meta-Analysis Forest Plot (`ri stats meta`) |
| :---: | :---: |
| ![PRISMA 2020 SVG](https://raw.githubusercontent.com/bilalabic/research-intel/main/docs/assets/prisma-flow-demo.svg) | ![Okabe-Ito Forest Plot](https://raw.githubusercontent.com/bilalabic/research-intel/main/docs/assets/meta-forest-demo.png) |
| *Real `ri demo` output: 8 identified, 4 included, 1 retracted quarantined.* | *Colditz BCG (13 RCTs, REML+mKH): RR = 0.49 [0.33, 0.73], I² = 92.1%.* |

```mermaid
flowchart LR
  subgraph PIPE["Researcher Workflow"]
    direction LR
    P1["1. Discover"] --> P2["2. Verify"] --> P3["3. Screen"] --> P4["4. Ingest & Anchor"] --> P5["5. Meta & Appraise"] --> P6["6. Audit & Export"]
  end
  subgraph L0["Layer 0: Python Kernel (ri · 0 LLM SDKs · Fail-Closed exit 4)"]
    direction LR
    K1["ASySD Dedup · Retractions · Hijacked Guard"]
    K2["XY-Cut++ PDF/JATS · FTS5 · 11 Schemas"]
    K3["REML/mKH Meta · RoB 2 / INSPECT-SR · 19 Forensics"]
  end
  subgraph L12["Layer 1 & 2: Host Agents (Claude Code · Codex · Antigravity)"]
    direction LR
    H1["16 Flat Skills & 6 Roles"]
    H2["SHA-256 Packets & MCP 2026-07-28"]
    H3["Deep Referee & Tie-Breaks"]
  end
  PIPE <-->|"ri --json / MCP"| L0
  L12 <-->|"Portable Playbooks"| L0
```

## Verified Scientific Accuracy

Offline golden benchmarks (`7/7` passing — full report in [`docs/BENCHMARKS.md`][bench]):

| Suite | Oracle / Ground-Truth Corpus | Measured Result | Gate |
| :--- | :--- | :--- | :---: |
| **Meta-Analysis** (`metafor`) | Colditz BCG (13 RCTs, REML/DL/PM/SJ, 116 checks) | Max error `<= 2.64e-5` vs R `metafor` | PASS |
| **Deduplication** (`dedup`) | ASySD bilingual TR+EN (30 records, hard vetoes) | `F1 = 1.00` · `0` false DOI merges | PASS |
| **Forensic Integrity** (`forensics`) | 19 MIT checks (`statcheck`, GRIM, SPRITE, tortured) | `F1 = 1.00` · `0` clean-text FP | PASS |
| **Priority Screening** (`screening`) | Leak-free SAFE active ranker (40 TR+EN papers) | `WSS@95 = 0.70` · `0` slot leaks | PASS |
| **Bilingual Retrieval** (`retrieval`) | TR-ASCII/Unicode + EN FTS5 (+ retracted guard) | `nDCG@10 = 0.96` · `Recall@10 = 1.00` | PASS |

Reproduce all 7 suites (incl. XY-Cut++ PDF prompt-injection & `claim-drift`): `ri eval benchmark --format markdown`.

## Scientific Guarantees & Domain Packs

- **Tiered Evidence ([`ADR-009`][arch]):** `L1_FULLTEXT_SPAN` (`page_no` + `charspan`/`bbox`), `L2_ABSTRACT_ONLY`, and `L3_METADATA_CITED` tiers. Fabricated (`UNVERIFIED_BLOCKED`) and retracted (`RETRACTED_BLOCKED`) sources fail closed (`exit 4`).
- **Capability Gates (`CG1`..`CG5`):** `CG1` Workspace → `CG2` Verified Sources → `CG3` Anchored Evidence → `CG4` Audited Claims (0 orphans, Layer B entailment, 0 synthetic leaks) → `CG5` Pack Checks, Privacy & RAISE 2025/2026 AI Disclosure.

| Pack ID | Domain & Standards | Templates & Skills |
| :--- | :--- | :--- |
| `literature-review` | PRISMA 2020 + RAISE 2025/2026 + Cochrane/JBI | EN + `.tr.md` · `literature-review-run-prisma` |
| `journal-article` | IMRaD (APA 7, IEEE, Vancouver) & R&R | EN + `.tr.md` · `journal-article-prepare-manuscript` |
| `thesis` | MSc / PhD dissertations + bilingual abstracts | EN + `.tr.md` · `thesis-prepare-dissertation` |
| `grant-proposal` | Competitive grants (Horizon, NSF, ERC, BAP) | EN + `.tr.md` · `grant-proposal-prepare-application` |
| `tubitak-2209a` | TÜBİTAK 2209-A proposals, TYBS & T07 reports | TR `.md` / T07 `.docx` · 3 pack skills |
| *Custom JSON Packs* | Zero-Python rules in `.research/packs/` | Guide: [`docs/guides/custom-packs.md`][pg] |

<details>
<summary><b>Complete CLI Reference</b> (34 command groups · JSON &amp; fail-closed exit codes)</summary>

Every command supports `--json` and exit codes `0` OK · `1` Error · `2` Usage · `3` Network/429 · `4` Gate Block (`ri explain <CODE>`; flags: [`AGENTS.md`][agents]).

| Domain | Commands |
| :--- | :--- |
| **Workspace & DX** | `ri demo` · `ri init` · `ri quickstart` · `ri status --next` · `ri explain` · `ri doctor` · `ri config show\|set` · `ri migrate-legacy` |
| **Discovery & Verify** | `ri discover search\|snowball\|import` · `ri tr-discover trdizin\|trdizin-import\|dergipark-oai\|yok-plan\|yok-import\|harman-oai\|s2-batch` · `ri verify source\|catalog\|retractions` |
| **PRISMA Screening** | `ri screen init-rubric\|prepare\|record\|resolve\|stats` · `ri export prisma-flow` |
| **Ingest & Graph** | `ri ingest pdf\|jats\|draft` · `ri evidence add\|list\|query` · `ri claim add\|list` · `ri search` · `ri index rebuild\|status\|query` · `ri synthesis validate\|render\|analyze` |
| **Stats & Appraisal** | `ri stats wilson\|ttest\|mannwhitney\|anova\|kruskal\|kappa\|alpha\|power\|holm\|mcnemar\|meta` · `ri appraisal record\|list\|grade\|plot` *(RoB 2, ROBINS-I v2, QUADAS-2, INSPECT-SR, GRADE)* |
| **Forensics & Audit** | `ri check stats-integrity` · `ri check living-watch` · `ri check claim-drift` · `ri check gates\|writing\|consistency\|report\|privacy\|all` · `ri audit prepare-entailment\|record-entailment\|prepare-citation-context\|record-citation-context` |
| **Exports & Interop** | `ri export bib\|csl\|ris\|citations\|table\|docx\|pdf\|report-html\|ai-disclosure\|prov-jsonld\|prisma-flow` · `ri interop zotero-pull\|zotero-push\|bbt-import\|obsidian-export\|pandoc-bundle\|quarto-bundle` |
| **Packs, MCP & Batch** | `ri pack list\|validate\|enable\|check\|watch` · `ri mcp serve\|discover\|call\|generate-configs` · `ri batch validate\|run\|status` |
| **Adapters & Evals** | `ri install-skills` · `ri sync-adapters` · `ri compile-roles` · `ri build-plugins` · `ri completion bash\|zsh\|powershell` · `ri cache status\|prune` · `ri eval benchmark\|list-tasks\|metrics\|mast\|parity\|score-offline` |

</details>

<details>
<summary><b>Three-Host Compatibility</b> (Claude Code · OpenAI Codex · Google Antigravity — 16 Skills, 6 Roles)</summary>

`ri install-skills --global --include-roles --json` installs **16 flat skills** + **6 roles → 18 targets** (**0 symlinks**, `CI-G1`..`CI-G9`):

| Host Agent | Skills Root | Compiled Roles (`CI-G7`) | `model_tier` (`fast` / `balanced` / `deep`) | Root Bridge |
| :--- | :--- | :--- | :--- | :--- |
| **Claude Code** | `~/.claude/skills/` *(mirror)* | `~/.claude/agents/*.md` | `haiku` / `sonnet` / `opus` | `CLAUDE.md` (`@AGENTS.md`) |
| **OpenAI Codex** | `$HOME/.agents/skills/` | `~/.codex/agents/*.toml` | `low` / `medium` / `high` | `AGENTS.md` + `.codex/config.toml` |
| **Google Antigravity** | `~/.agents/skills/` | `~/.gemini/config/agents/*.md` | `flash` / `inherit` / `pro` | `AGENTS.md` |

</details>

<details>
<summary><b>Documentation Hub &amp; Contributor Verification</b></summary>

- **Guides:** [`SETUP.md`][setup] · [`docs/README.md`][docs] · [`docs/guides/custom-packs.md`][pg] · [`docs/guides/project-quality-blueprint.md`][bp]
- **Reference:** [`docs/BENCHMARKS.md`][bench] · [`docs/ARCHITECTURE.md`][arch] · [`packs/README.md`][packs] · [`AGENTS.md`][agents] · [`CHANGELOG.md`][cl]
- **Governance:** [`CONTRIBUTING.md`][dev] · [`CODE_OF_CONDUCT.md`][coc] · [`SECURITY.md`][sec] · [`CITATION.cff`][cite]
- **Verify locally:** `./scripts/verify-local.sh` (Linux/macOS) or `.\scripts\verify-local.ps1` (Windows) — `ruff`, `mypy`, `pytest`, `ri compile-roles --check --json`, `ri sync-adapters --check --json`.

</details>

---

**License:** [MIT][lic] · **Cite:** [`CITATION.cff`][cite]

[py]: https://github.com/bilalabic/research-intel/blob/main/pyproject.toml
[lic]: https://github.com/bilalabic/research-intel/blob/main/LICENSE
[setup]: https://github.com/bilalabic/research-intel/blob/main/SETUP.md
[bench]: https://github.com/bilalabic/research-intel/blob/main/docs/BENCHMARKS.md
[arch]: https://github.com/bilalabic/research-intel/blob/main/docs/ARCHITECTURE.md
[docs]: https://github.com/bilalabic/research-intel/blob/main/docs/README.md
[pg]: https://github.com/bilalabic/research-intel/blob/main/docs/guides/custom-packs.md
[bp]: https://github.com/bilalabic/research-intel/blob/main/docs/guides/project-quality-blueprint.md
[packs]: https://github.com/bilalabic/research-intel/blob/main/packs/README.md
[agents]: https://github.com/bilalabic/research-intel/blob/main/AGENTS.md
[dev]: https://github.com/bilalabic/research-intel/blob/main/CONTRIBUTING.md
[coc]: https://github.com/bilalabic/research-intel/blob/main/CODE_OF_CONDUCT.md
[sec]: https://github.com/bilalabic/research-intel/blob/main/SECURITY.md
[cl]: https://github.com/bilalabic/research-intel/blob/main/CHANGELOG.md
[cite]: https://github.com/bilalabic/research-intel/blob/main/CITATION.cff
