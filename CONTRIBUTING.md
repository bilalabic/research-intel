# Contributing to Research Intelligence Kit (`research-intel`)

Thank you for contributing to **Research Intelligence Kit (`research-intel`)**! This repository enforces deterministic scientific integrity, zero vendor lock-in across **Claude Code**, **OpenAI Codex**, and **Google Antigravity**, and fail-closed portability gates (`CI-G1`..`CI-G9`).

---

## 1. Local Development Setup

Prerequisites: Python `>=3.11` (`3.11`–`3.14`), [uv](https://docs.astral.sh/uv/), and Git (`core.symlinks = false`).

```bash
git clone https://github.com/bilalabic/research-intel.git
cd research-intel
uv sync --frozen --group dev
uv run --frozen ri doctor --json
```

> **Never mutate `uv.lock` unintentionally.** Always invoke project commands with `uv run --frozen ...` inside an editable checkout unless you are deliberately updating dependencies in an approved PR.

---

## 2. One-Command Local Verification (Required Before Every PR)

Run the full local gate suite before pushing or opening a pull request:

```bash
# Linux / macOS
./scripts/verify-local.sh
```

```powershell
# Windows (PowerShell 5.1+ / PowerShell 7+)
.\scripts\verify-local.ps1
```

Both scripts verify all five mandatory gates in order (matching the **12-job GitHub Actions CI matrix**: `ubuntu-latest`, `macos-latest`, `windows-latest` × Python `3.11`, `3.12`, `3.13`, `3.14`):

1. `uv run --frozen ruff check .` — lint & security hygiene (`select = ["E", "F", "I", "UP", "B", "W", "S101"]`, `line-length = 100`, target `py311`)
2. `uvx --from "mypy==2.5.0" mypy --python-version 3.11 --ignore-missing-imports --follow-imports=silent src/research_intel` — pinned static type safety (`mypy==2.5.0`, `0` errors)
3. `uv run --frozen pytest -q` — full offline deterministic test suite
4. `uv run --frozen ri compile-roles --check --json` — 3-host role freshness (`CI-G7`, 6 roles / 18 targets)
5. `uv run --frozen ri sync-adapters --check --json` — full `CI-G1`..`CI-G9` portability & grammar audit

Optional packaging & scientific accuracy checks (mirroring `.github/workflows/ci.yml` and `release.yml`):

```bash
uv build --wheel --sdist
uv run --frozen ri eval benchmark --suite all --strict --json
```

> **Automated Security & Supply-Chain Workflows:** Pull requests and pushes to `main` also run `.github/workflows/security.yml` (`uv audit --locked --no-dev`, CodeQL, `zizmor`, and OpenSSF Scorecard on `main`/schedule), and version tags (`v*`) run `.github/workflows/release.yml` (CycloneDX 1.5 SBOM, SLSA build provenance attestation, `benchmarks.json`, `SHA256SUMS.txt`, and PyPI OIDC Trusted Publishing) with 40-hex SHA-pinned GitHub Actions.

---

## 3. Single Source of Truth (SSOT) & Mirroring Rules

`research-intel` uses **zero symlinks** (`CI-G2`) and deterministic physical mirroring (`CI-G1`, `CI-G7`). Never hand-edit generated mirrors or compiled role files:

| Asset Type | Canonical Source (Edit Here) | Generated Mirror / Target (DO NOT HAND-EDIT) |
| :--- | :--- | :--- |
| **Core Skills (9)** | `.agents/skills/<name>/` | `.claude/skills/<name>/` |
| **Pack Skills (7)** | `packs/<pack_id>/skills/<name>/` | `.agents/skills/<name>/` & `.claude/skills/<name>/` |
| **Compiled Roles (6 → 18)** | `specs/roles/*.yaml` & `specs/roles/prompts/*.md` | `.claude/agents/*.md`, `.agents/agents/*.md`, `.codex/agents/*.toml` |
| **JSON Schemas (11)** | `src/research_intel/schemas/*.py` | `specs/schemas/*.schema.json` |
| **Root Agent Rules** | `AGENTS.md` (`<= 200L`, `<= 16 KB`) | `CLAUDE.md` (`@AGENTS.md` physical shim, `<= 15L`) |

After editing any canonical skill, reference, or role spec, regenerate mirrors and verify deterministically:

```bash
uv run --frozen ri compile-roles --json
uv run --frozen ri sync-adapters --local --json
uv run --frozen ri sync-adapters --check --json
```

### Portable Skill & Reference Conventions (`CI-G3`, `CI-G5`, `CI-G9`)

- Use **bare `ri <cmd> --json`** (never hardcoded `uv run ri ...`) in all portable `SKILL.md`, `references/*.md`, and `specs/roles/prompts/*.md` files.
- Keep `SKILL.md` frontmatter to the strict 5-field `agentskills.io` intersection (`name`, `description`, `license`, `compatibility`, `metadata`) and within size budgets (`<= 500` lines, `<= 24 KB`, 1-level flat kebab-case `references/`).
- Pass structured JSON payloads via `--input <file.json>` or `--stdin` (never raw inline shell JSON) for Windows PowerShell 5.1 UTF-8 safety.

---

## 4. Non-Negotiable Architectural & Hygiene Invariants

Every pull request must uphold these invariants (enforced mechanically in tests and `CI-G1`..`CI-G9`):

1. **Zero LLM SDKs in Python Layer 0:** Never add LLM client SDKs or orchestration frameworks (`openai`, `anthropic`, `google-genai`, `litellm`, `langchain`, `langgraph`, `crewai`, `autogen`) to `src/research_intel/` or `pyproject.toml`. Layer 0 stays 100% deterministic.
2. **MIT / Apache / BSD License Hygiene (`CI-G8`):** Never add AGPL/GPL dependencies (`pymupdf`, `fitz`, `mineru`, `magic-pdf`, `marker-pdf`). Optional heavy extras (`parse`, `semantic`, `eval`, `batch`) must remain strictly lazy and opt-in (`docling` requires `python_version < '3.14'`).
3. **Schema & Provenance Compatibility:** Keep `SCHEMA_VERSION == "2.0.0"` backward compatible, keep all **11** Draft 2020-12 JSON schemas in `specs/schemas/` synchronized with Pydantic models, and route provenance audit entries through `research_intel.core.provenance`.
4. **Encoding & Line Endings (`CI-G8`):**
   - Pure **UTF-8 without BOM** and **LF** (`\n`) for all source, Markdown, JSON, YAML, TOML, and `.sh` files.
   - Pure **CRLF** (`\r\n`) without BOM for all PowerShell `.ps1` scripts (e.g., `scripts/verify-local.ps1`, `docx_to_pdf.ps1`).
5. **Zero New AST Package Cycles:** Runtime package cycles were cut from `4 -> 1` (leaving only `adapters <-> cli`); do not introduce any new circular imports across `src/research_intel/` subpackages (guarded by `tests/test_master_07_arch_cycles_contracts.py`).
6. **Offline Deterministic Tests:** All unit and integration tests must run 100% offline with zero live network calls or API keys (mock HTTP via `respx` or local fixtures).
7. **Secret & Privacy Safety:** Never commit `.env` files, API tokens, real personal data, or unredacted PII fixtures.

---

## 5. Community Standards, Pull Request Expectations & AI-Assisted Disclosure

- **Code of Conduct:** Participation in this project is governed by our [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) (Contributor Covenant v2.1).
- Keep PRs focused, small, and linked to an issue or architectural decision (`docs/ARCHITECTURE.md`).
- Update relevant documentation in the same PR (following Diátaxis separation — see [`docs/README.md`](docs/README.md) and [`docs/guides/project-quality-blueprint.md`](docs/guides/project-quality-blueprint.md)).
- Add an entry under `## [Unreleased]` in [`CHANGELOG.md`](CHANGELOG.md) for user-visible changes.
- **AI-Assisted PR Disclosure:** Following OpenSSF and academic transparency norms, disclose in the PR template whether AI coding assistants were used, summarize which changes were AI-assisted, and confirm that a human contributor reviewed, understood, and locally verified every changed line (`./scripts/verify-local.sh` / `.ps1`).

---

## 6. Helpful References

- [`AGENTS.md`](AGENTS.md) — Canonical agent constitution and complete `ri` CLI quick reference
- [`SETUP.md`](SETUP.md) — End-user installation, host setup, and troubleshooting
- [`SECURITY.md`](SECURITY.md) — Security policy, threat model, and vulnerability reporting
- [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) — Community standards (Contributor Covenant v2.1)
- [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md) — 7-suite offline scientific accuracy benchmark scorecard
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — Three-tier architecture and `ADR-001` / `ADR-004`–`ADR-013` registry
- [`docs/guides/project-quality-blueprint.md`](docs/guides/project-quality-blueprint.md) — Master project quality blueprint (`L0`–`L4`)
