"""Wave 4 OSS packaging, supply-chain hardening, and governance contract tests."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import yaml

import research_intel
from research_intel.adapters.ci_g9_grammar import (
    _collect_ci_g9_files,
    check_ci_g9_cli_and_doc_grammar_drift,
)
from research_intel.adapters.sync import find_engine_root

REPO_ROOT = find_engine_root()
_SHA_PINNED_USES_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
_USES_VERSION_COMMENT_RE = re.compile(r"uses:\s+\S+@[0-9a-f]{40}\s+#\s+v\d+")


def _assert_pure_lf_no_bom(path: Path) -> str:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{path} has UTF-8 BOM"
    assert b"\r" not in raw, f"{path} must use pure LF line endings"
    return raw.decode("utf-8")


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    text = _assert_pure_lf_no_bom(path)
    loaded = yaml.safe_load(text)
    assert isinstance(loaded, dict), f"{path} must parse to a YAML mapping"
    return loaded


def _workflow_triggers(wf: dict[str, Any]) -> dict[str, Any]:
    # PyYAML 1.1 loads bare `on:` as boolean True.
    raw = wf.get("on", wf.get(True))
    assert isinstance(raw, dict), f"Workflow triggers must be a mapping, got: {type(raw)!r}"
    return raw


def test_pep561_py_typed_marker_and_classifier() -> None:
    py_typed = REPO_ROOT / "src" / "research_intel" / "py.typed"
    assert py_typed.is_file(), "PEP 561 marker src/research_intel/py.typed is missing"
    assert not py_typed.is_symlink(), "src/research_intel/py.typed must not be a symlink"
    assert py_typed.read_bytes() == b"", "PEP 561 py.typed marker must be an empty file"

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    classifiers = pyproject["project"]["classifiers"]
    assert "Typing :: Typed" in classifiers


def test_pep639_metadata_scripts_and_sdist_excludes() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    # Build system: hatchling>=1.27 for modern PEP 639 support
    requires = pyproject["build-system"]["requires"]
    assert "hatchling>=1.27" in requires

    # PEP 639 license hygiene: SPDX license expression + zero deprecated License :: classifiers
    project = pyproject["project"]
    assert project["license"] == "MIT"
    assert project["license-files"] == ["LICENSE"]
    license_classifiers = [c for c in project["classifiers"] if c.startswith("License ::")]
    assert license_classifiers == [], f"Deprecated PEP 639 classifiers found: {license_classifiers}"

    # 11 core MIT-clean dependencies preserved
    assert len(project["dependencies"]) == 11

    # Console script aliases: both `ri` and `research-intel`
    scripts = project["scripts"]
    assert scripts["ri"] == "research_intel.cli.app:main"
    assert scripts["research-intel"] == "research_intel.cli.app:main"

    # Slim sdist excludes heavy/non-source directories and uv.lock
    sdist_exclude = set(pyproject["tool"]["hatch"]["build"]["targets"]["sdist"]["exclude"])
    required_excludes = {"uv.lock", ".github", ".claude", ".codex", ".research"}
    assert required_excludes.issubset(sdist_exclude), (
        f"Missing sdist excludes: {required_excludes - sdist_exclude}"
    )


def test_version_ssot_across_pyproject_package_and_citation_cff() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    citation = _load_yaml_dict(REPO_ROOT / "CITATION.cff")

    pyproject_ver = str(pyproject["project"]["version"])
    pkg_ver = str(research_intel.__version__)
    citation_ver = str(citation["version"])

    assert pyproject_ver == pkg_ver == citation_ver, (
        f"Version SSOT mismatch: pyproject.toml={pyproject_ver!r}, "
        f"__version__={pkg_ver!r}, CITATION.cff={citation_ver!r}"
    )


def test_all_github_workflows_valid_yaml_and_strict_40hex_sha_pinning() -> None:
    wf_dir = REPO_ROOT / ".github" / "workflows"
    wf_files = sorted(list(wf_dir.glob("*.yml")) + list(wf_dir.glob("*.yaml")))
    wf_names = {p.name for p in wf_files}
    assert {"ci.yml", "security.yml", "release.yml"}.issubset(wf_names)

    total_uses_checked = 0
    for wf_path in wf_files:
        raw_text = _assert_pure_lf_no_bom(wf_path)
        wf = yaml.safe_load(raw_text)
        assert isinstance(wf, dict), f"{wf_path.name} is not a valid workflow YAML object"
        jobs = wf.get("jobs")
        assert isinstance(jobs, dict) and jobs, f"{wf_path.name} defines no jobs"

        # Every `uses:` line in raw text must carry an inline `# v...` version tag comment
        for line_no, line in enumerate(raw_text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("uses:") or stripped.startswith("- uses:"):
                assert _USES_VERSION_COMMENT_RE.search(stripped), (
                    f"{wf_path.name}:{line_no} `uses:` must be 40-hex SHA-pinned with "
                    f"`# vX.Y.Z` comment: {stripped!r}"
                )

        # Every parsed step `uses:` must match 40-hex SHA pinning and harden checkout/setup-uv
        for job_id, job in jobs.items():
            assert isinstance(job, dict), f"{wf_path.name}:{job_id} must be a mapping"
            for step in job.get("steps", []):
                uses = step.get("uses")
                if not uses:
                    continue
                total_uses_checked += 1
                assert _SHA_PINNED_USES_RE.match(uses), (
                    f"{wf_path.name}:{job_id} action not pinned to 40-hex commit SHA: {uses!r}"
                )
                step_with = step.get("with") or {}
                if uses.startswith("actions/checkout@"):
                    assert step_with.get("persist-credentials") is False, (
                        f"{wf_path.name}:{job_id} actions/checkout must set "
                        "persist-credentials: false"
                    )
                if uses.startswith("astral-sh/setup-uv@"):
                    assert step_with.get("require-checksums") is True, (
                        f"{wf_path.name}:{job_id} setup-uv must set require-checksums: true"
                    )
                    assert step_with.get("version") == "latest-known", (
                        f"{wf_path.name}:{job_id} setup-uv with require-checksums must pin "
                        "version: latest-known"
                    )

    assert total_uses_checked >= 15


def test_ci_workflow_12_job_matrix_and_security_release_contracts() -> None:
    # 1. CI workflow: 3 OS x 4 Python versions = 12 jobs
    ci = _load_yaml_dict(REPO_ROOT / ".github" / "workflows" / "ci.yml")
    matrix = ci["jobs"]["verify"]["strategy"]["matrix"]
    assert set(matrix["os"]) == {"ubuntu-latest", "macos-latest", "windows-latest"}
    assert set(matrix["python-version"]) == {"3.11", "3.12", "3.13", "3.14"}
    assert len(matrix["os"]) * len(matrix["python-version"]) == 12

    # 2. Security workflow: uv-audit, codeql, zizmor, scorecard
    sec = _load_yaml_dict(REPO_ROOT / ".github" / "workflows" / "security.yml")
    assert sec.get("permissions") == {}
    sec_on = _workflow_triggers(sec)
    assert {"push", "pull_request", "schedule", "workflow_dispatch"}.issubset(sec_on.keys())
    sec_jobs = sec["jobs"]
    assert {"uv-audit", "codeql", "zizmor", "scorecard"}.issubset(sec_jobs.keys())

    uv_audit_runs = "\n".join(str(s.get("run", "")) for s in sec_jobs["uv-audit"]["steps"])
    assert "uv audit --locked --no-dev" in uv_audit_runs

    codeql_job = sec_jobs["codeql"]
    assert codeql_job["permissions"]["security-events"] == "write"
    codeql_uses = [str(s.get("uses", "")) for s in codeql_job["steps"]]
    assert any(u.startswith("github/codeql-action/init@") for u in codeql_uses)
    assert any(u.startswith("github/codeql-action/analyze@") for u in codeql_uses)

    zizmor_uses = [str(s.get("uses", "")) for s in sec_jobs["zizmor"]["steps"]]
    assert any(u.startswith("zizmorcore/zizmor-action@") for u in zizmor_uses)

    sc_job = sec_jobs["scorecard"]
    sc_if = str(sc_job.get("if", ""))
    assert "refs/heads/main" in sc_if and "schedule" in sc_if
    assert "pull_request" not in sc_if
    sc_steps = [
        s for s in sc_job["steps"] if str(s.get("uses", "")).startswith("ossf/scorecard-action@")
    ]
    assert len(sc_steps) == 1
    assert sc_steps[0]["with"]["publish_results"] is True

    # 3. Release workflow: build, attest, release, publish-pypi
    rel = _load_yaml_dict(REPO_ROOT / ".github" / "workflows" / "release.yml")
    assert rel.get("permissions") == {}
    rel_on = _workflow_triggers(rel)
    assert "v*" in rel_on["push"]["tags"]
    assert "workflow_dispatch" in rel_on
    rel_jobs = rel["jobs"]
    assert {"build", "attest", "release", "publish-pypi"}.issubset(rel_jobs.keys())

    build_runs = "\n".join(str(s.get("run", "")) for s in rel_jobs["build"]["steps"])
    assert "uv build --wheel --sdist" in build_runs
    assert "cyclonedx1.5" in build_runs
    assert "ri eval benchmark --format json --out dist/benchmarks.json" in build_runs
    assert "SHA256SUMS.txt" in build_runs
    assert "research-intel --version" in build_runs

    attest_job = rel_jobs["attest"]
    assert attest_job["permissions"]["id-token"] == "write"
    assert attest_job["permissions"]["attestations"] == "write"
    assert any(
        str(s.get("uses", "")).startswith("actions/attest-build-provenance@")
        for s in attest_job["steps"]
    )

    gh_rel_job = rel_jobs["release"]
    assert "refs/tags/v" in str(gh_rel_job.get("if", ""))
    assert gh_rel_job["permissions"]["contents"] == "write"
    gh_rel_runs = "\n".join(str(s.get("run", "")) for s in gh_rel_job["steps"])
    assert "gh release create" in gh_rel_runs
    assert "SHA256SUMS.txt" in gh_rel_runs
    assert "benchmarks.json" in gh_rel_runs

    pypi_job = rel_jobs["publish-pypi"]
    assert "refs/tags/v" in str(pypi_job.get("if", ""))
    assert pypi_job["environment"]["name"] == "pypi"
    assert pypi_job["permissions"]["id-token"] == "write"
    assert any(
        str(s.get("uses", "")).startswith("pypa/gh-action-pypi-publish@")
        for s in pypi_job["steps"]
    )


def test_dependabot_cooldown_and_governance_files() -> None:
    # Dependabot cooldown on both ecosystems
    dep = _load_yaml_dict(REPO_ROOT / ".github" / "dependabot.yml")
    updates_by_eco = {u["package-ecosystem"]: u for u in dep["updates"]}
    assert {"github-actions", "uv"}.issubset(updates_by_eco.keys())
    for eco in ("github-actions", "uv"):
        assert updates_by_eco[eco]["cooldown"]["default-days"] == 7

    # CODE_OF_CONDUCT.md (Contributor Covenant v2.1)
    coc_path = REPO_ROOT / "CODE_OF_CONDUCT.md"
    assert coc_path.is_file()
    coc_text = _assert_pure_lf_no_bom(coc_path)
    assert "Contributor Covenant" in coc_text
    assert "version 2.1" in coc_text
    assert "SECURITY.md" in coc_text
    assert "https://github.com/bilalabic/research-intel/discussions" in coc_text

    # .github/ISSUE_TEMPLATE/config.yml
    cfg = _load_yaml_dict(REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "config.yml")
    assert cfg["blank_issues_enabled"] is False
    links = [str(item.get("url", "")) for item in cfg.get("contact_links", [])]
    assert any("security/advisories/new" in url for url in links)
    assert any("/discussions" in url for url in links)


def test_verify_local_scripts_mypy_pin_and_ci_g9_doc_coverage() -> None:
    # verify-local.sh (pure LF) and verify-local.ps1 (pure CRLF) both pin mypy==2.5.0
    sh_text = _assert_pure_lf_no_bom(REPO_ROOT / "scripts" / "verify-local.sh")
    assert "mypy==2.5.0" in sh_text
    assert "/opt/pipx/bin/mypy" in sh_text

    ps1_raw = (REPO_ROOT / "scripts" / "verify-local.ps1").read_bytes()
    assert not ps1_raw.startswith(b"\xef\xbb\xbf")
    assert ps1_raw.count(b"\n") == ps1_raw.count(b"\r\n") == ps1_raw.count(b"\r")
    assert "mypy==2.5.0" in ps1_raw.decode("utf-8")

    # CI-G9 scans docs/guides/*.md, CONTRIBUTING.md, and SECURITY.md cleanly
    scanned_rels = {p.relative_to(REPO_ROOT).as_posix() for p in _collect_ci_g9_files(REPO_ROOT)}
    assert "CONTRIBUTING.md" in scanned_rels
    assert "SECURITY.md" in scanned_rels
    for guide in (REPO_ROOT / "docs" / "guides").glob("*.md"):
        assert guide.relative_to(REPO_ROOT).as_posix() in scanned_rels

    g9 = check_ci_g9_cli_and_doc_grammar_drift(REPO_ROOT)
    assert g9.passed is True, g9.violations
