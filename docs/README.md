# Documentation Hub (`research-intel`)

Welcome to the **Research Intelligence Kit (`research-intel`)** documentation index, organized by the [Diátaxis](https://diataxis.fr/) four-quadrant contract so each document serves one clear purpose without mixed-mode bloat.

---

## Documentation Map (Diátaxis Quadrants)

| Quadrant | Goal | Documents |
| :--- | :--- | :--- |
| **Tutorial** *(Learn by doing)* | Get from zero to a verified workspace & HTML dossier in 60 seconds | [`README.md`](../README.md) (Front-Door Showcase & 60s Offline `ri demo` Walkthrough) |
| **How-To Guides** *(Solve a concrete task)* | Install, configure hosts, build custom packs, or elevate any new project from Day 1 | [`SETUP.md`](../SETUP.md) (Install, `uvx research-intel`, 3-Host Setup, MCP, Batch, Env Vars) · [`docs/guides/custom-packs.md`](guides/custom-packs.md) (60s Zero-Python Declarative Packs) · [`docs/guides/project-quality-blueprint.md`](guides/project-quality-blueprint.md) (Reusable L0–L4 Project Quality Blueprint, TR+EN) · [`CONTRIBUTING.md`](../CONTRIBUTING.md) (Contributor, 12-Job CI & Mirroring Workflow) |
| **Reference** *(Exact technical lookup)* | Canonical CLI commands, skills, roles, packs, schemas, benchmarks, and release history | [`AGENTS.md`](../AGENTS.md) (§4 Skills/Roles & §6 Complete `ri` CLI Reference) · [`docs/BENCHMARKS.md`](BENCHMARKS.md) (7-Suite Offline Scientific Accuracy Benchmarks via `ri eval benchmark`) · [`packs/README.md`](../packs/README.md) (5 Built-In Domain Packs Index) · [`specs/schemas/`](../specs/schemas/) (11 Draft 2020-12 JSON Schemas) · [`CHANGELOG.md`](../CHANGELOG.md) (Keep a Changelog History) · [`CITATION.cff`](../CITATION.cff) (FAIR4RS Citation Metadata) |
| **Explanation** *(Architecture & rationale)* | Understand system boundaries, ADRs, security invariants, and empirical R&D evidence | [`docs/ARCHITECTURE.md`](ARCHITECTURE.md) (Three-Tier Hybrid Architecture & `ADR-001` / `ADR-004`–`ADR-013` Registry) · [`SECURITY.md`](../SECURITY.md) (Threat Model & Vulnerability Policy) · [`CODE_OF_CONDUCT.md`](../CODE_OF_CONDUCT.md) (Contributor Covenant v2.1) · [`docs/research/v2.3-autonomous-rd-report.md`](research/v2.3-autonomous-rd-report.md) (v2.2.0 → v2.3.0 R&D Archive + Post-Wave-9 & v2.4.0 Addendum) |

---

## Quick Navigation by Role

### Researchers & End Users
1. **First 60 seconds (zero API keys, offline):** [`README.md`](../README.md) → run `ri demo ./demo-study --locale en` (or `--locale tr`) and open the Interactive HTML Evidence Dossier (`ri export report-html`), then install 16 skills + 6 roles and initialize your workspace.
2. **Host & environment setup:** [`SETUP.md`](../SETUP.md) → `uvx research-intel` / `uv tool install .`, Claude Code, OpenAI Codex, Google Antigravity, MCP `2026-07-28`, optional extras, and troubleshooting.
3. **Scientific accuracy proof:** [`docs/BENCHMARKS.md`](BENCHMARKS.md) → reproducible `<3s` offline scorecard (`ri eval benchmark --suite all --strict --json`) covering R `metafor` parity, ASySD dedup, forensics, SAFE screening, PDF fidelity, TR/EN FTS5 retrieval, and claim-drift.
4. **Choosing or building a Domain Pack:** [`packs/README.md`](../packs/README.md) for the 5 built-in packs; [`docs/guides/custom-packs.md`](guides/custom-packs.md) to author a custom JSON pack in 60 seconds.
5. **Starting any new project at top quality:** [`docs/guides/project-quality-blueprint.md`](guides/project-quality-blueprint.md) → Day-1 Kickoff Protocol, L0–L4 Maturity Rubric, Anti-Drift Playbook, and Pre-Submission 7-Gate Audit.

### Engine Contributors & Maintainers
1. **Contributor contract:** [`CONTRIBUTING.md`](../CONTRIBUTING.md) → `./scripts/verify-local.sh` / `.\scripts\verify-local.ps1` (`mypy==2.5.0`), 12-job CI matrix, SSOT skill/role editing rules, `CI-G1`..`CI-G9`, and [`CODE_OF_CONDUCT.md`](../CODE_OF_CONDUCT.md).
2. **System design & ADRs:** [`docs/ARCHITECTURE.md`](ARCHITECTURE.md) → Three-tier design, subpackage layout (`11` JSON schemas, `4 -> 1` cycle cut), and canonical ADR registry (`ADR-001`, `ADR-004`..`ADR-013`).
3. **Agent constitution:** [`AGENTS.md`](../AGENTS.md) → Canonical root instructions mirrored by [`CLAUDE.md`](../CLAUDE.md) (`@AGENTS.md`).
4. **Security & release provenance:** [`SECURITY.md`](../SECURITY.md) · [`CHANGELOG.md`](../CHANGELOG.md) · [`docs/BENCHMARKS.md`](BENCHMARKS.md) · [`docs/research/v2.3-autonomous-rd-report.md`](research/v2.3-autonomous-rd-report.md).
