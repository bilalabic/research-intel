## Summary

<!-- Briefly describe what this PR changes and why. -->

- Related issue / ADR: <!-- e.g., Fixes #123 / ADR-009 -->

## Type of Change

- [ ] Bug fix (non-breaking change fixing an issue)
- [ ] Feature (non-breaking change adding deterministic or workflow capability)
- [ ] Documentation / Governance / Blueprint update
- [ ] Skill, Role, or Domain Pack update
- [ ] Refactor / Performance / Security hardening

## Architectural & Scientific Integrity Checklist

- [ ] **Zero LLM SDKs in Python Layer 0:** No LLM client SDKs or orchestration frameworks added to `src/research_intel/` or `pyproject.toml`.
- [ ] **MIT/Apache/BSD Hygiene (`CI-G8`):** No AGPL/GPL dependencies added; `uv.lock` is untouched unless explicitly part of this PR.
- [ ] **Schema & Provenance Parity:** `SCHEMA_VERSION == "2.0.0"` preserved; `specs/schemas/*.schema.json` matches Pydantic models.
- [ ] **SSOT Mirroring:** If skills or roles were edited, changes were made only in canonical sources (`.agents/skills/`, `packs/*/skills/`, `specs/roles/`) and regenerated via CLI.
- [ ] **Encoding & Line Endings (`CI-G8`):** Pure UTF-8 no-BOM LF (and pure CRLF for `.ps1`), zero symlinks (`CI-G2`).
- [ ] **Documentation & Changelog:** Relevant docs and `CHANGELOG.md` (`[Unreleased]`) updated.

## Verification

Paste or confirm local verification results (`./scripts/verify-local.sh` on Linux/macOS or `.\scripts\verify-local.ps1` on Windows):

- [ ] `uv run --frozen ruff check .`
- [ ] `mypy --python-version 3.11 --ignore-missing-imports --follow-imports=silent src/research_intel`
- [ ] `uv run --frozen pytest -q` (100% offline deterministic)
- [ ] `uv run --frozen ri compile-roles --check --json`
- [ ] `uv run --frozen ri sync-adapters --check --json` (`CI-G1`..`CI-G9` 9/9 PASS)

## AI-Assisted Contribution Disclosure

<!-- Required for transparency (OpenSSF / academic provenance norms). -->

- [ ] No AI coding tools were used in preparing this PR.
- [ ] AI coding assistant(s) were used (specify tool/scope below), and I have personally reviewed, understood, and locally verified every changed line and test.

**AI usage details (if applicable):** <!-- e.g., Drafting initial unit tests / refactoring doc tables; all logic and tests verified locally. -->
