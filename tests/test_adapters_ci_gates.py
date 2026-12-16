"""Comprehensive tests for 3-platform adapter sync and CI-G1..CI-G8 portability gates."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from research_intel.adapters.ci_gates import (
    CANONICAL_CORE_SKILLS,
    CANONICAL_PACK_SKILLS,
    check_ci_g1_mirror_parity,
    check_ci_g2_zero_symlinks,
    check_ci_g3_frontmatter_and_macros,
    check_ci_g4_flat_structure_and_naming,
    check_ci_g5_size_budgets,
    check_ci_g6_claude_bridge,
    check_ci_g7_role_compiler,
    check_ci_g8_encoding_eol_license,
    run_all_ci_gates,
)
from research_intel.adapters.roles import compile_roles
from research_intel.adapters.sync import (
    find_engine_root,
    install_skills_global,
    sync_adapters,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import ExitCode

REPO_ROOT = find_engine_root()
ALL_PACK_SKILLS = tuple(
    skill_name for pack_skills in CANONICAL_PACK_SKILLS.values() for skill_name in pack_skills
)
ALL_16_SKILLS = sorted((*CANONICAL_CORE_SKILLS, *ALL_PACK_SKILLS))

EXPECTED_REFERENCES: dict[str, tuple[str, ...]] = {
    "init-research-workspace": ("workspace-layout.md",),
    "design-research-study": ("methodology-checklists.md",),
    "discover-academic-sources": ("search-databases.md",),
    "verify-academic-sources": ("evidence-tiers.md",),
    "extract-paper-evidence": ("rcs-rubric.md",),
    "synthesize-literature-claims": ("synthesis-patterns.md",),
    "analyze-and-visualize-data": ("stats-and-plots.md",),
    "write-and-publish-manuscript": ("style-tr.md", "style-en.md", "docx-pdf-rules.md"),
    "audit-and-review-research": (
        "audit-checklist.md",
        "reviewer-rubric.md",
        "ai-disclosure.md",
    ),
    "tubitak-2209a-prepare-proposal": ("tybs-rules.md", "budget-timeline.md"),
    "tubitak-2209a-prepare-final-report": ("t07-template.md",),
    "tubitak-2209a-sync-call-rules": ("call-update-guide.md",),
    "literature-review-run-prisma": ("prisma-2020.md",),
    "journal-article-prepare-manuscript": ("journal-styles.md",),
    "thesis-prepare-dissertation": ("thesis-standards.md",),
    "grant-proposal-prepare-application": ("grant-budget-risks.md",),
}


def _write_lf(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))
    return path


def _make_minimal_valid_repo(root: Path, skill_name: str = "sample-research-skill") -> Path:
    """Create a self-contained minimal repo passing CI-G1..CI-G8."""
    _write_lf(
        root / "AGENTS.md",
        "# Agents\n\nCanonical root instructions.\n",
    )
    _write_lf(
        root / "CLAUDE.md",
        "@AGENTS.md\n",
    )
    _write_lf(
        root / "pyproject.toml",
        '[project]\nname = "demo"\nversion = "1.0.0"\nlicense = "MIT"\n'
        'dependencies = ["pydantic>=2.9", "pypdfium2>=4.30"]\n',
    )
    skill_md = (
        f"---\n"
        f"name: {skill_name}\n"
        f"description: Deterministic test skill for CI gate verification.\n"
        f"license: MIT\n"
        f"compatibility: Claude Code, Codex, Antigravity\n"
        f"metadata:\n"
        f"  layer: core\n"
        f"---\n\n"
        f"# {skill_name}\n\nRun `uv run ri status --json`.\n"
    )
    ref_md = "# Reference Guide\n\nProgressive disclosure details.\n"
    for target in (root / ".agents" / "skills", root / ".claude" / "skills"):
        _write_lf(target / skill_name / "SKILL.md", skill_md)
        _write_lf(target / skill_name / "references" / "guide.md", ref_md)
    return root


# ---------------------------------------------------------------------------
# Live repository & CI workflow verification
# ---------------------------------------------------------------------------


def test_live_repo_has_exact_16_skills_references_and_12_compiled_roles() -> None:
    agents_dir = REPO_ROOT / ".agents" / "skills"
    claude_dir = REPO_ROOT / ".claude" / "skills"

    agents_names = sorted(p.name for p in agents_dir.iterdir() if p.is_dir())
    claude_names = sorted(p.name for p in claude_dir.iterdir() if p.is_dir())

    assert len(ALL_16_SKILLS) == 16
    assert agents_names == ALL_16_SKILLS
    assert claude_names == ALL_16_SKILLS

    for pack_id, expected_pack_skills in CANONICAL_PACK_SKILLS.items():
        pack_skills_dir = REPO_ROOT / "packs" / pack_id / "skills"
        assert pack_skills_dir.is_dir(), f"Missing skills dir for pack {pack_id}"
        actual_pack_names = sorted(p.name for p in pack_skills_dir.iterdir() if p.is_dir())
        assert actual_pack_names == sorted(expected_pack_skills)

    for skill_name, expected_refs in EXPECTED_REFERENCES.items():
        for base in (agents_dir, claude_dir):
            ref_dir = base / skill_name / "references"
            assert ref_dir.is_dir(), f"Missing references dir for {skill_name}"
            actual_refs = sorted(p.name for p in ref_dir.iterdir() if p.is_file())
            assert actual_refs == sorted(expected_refs)

    expected_roles = ["evidence-verifier", "lit-scout", "method-reviewer", "paper-reader"]
    for role in expected_roles:
        assert (REPO_ROOT / ".claude" / "agents" / f"{role}.md").is_file()
        assert (REPO_ROOT / ".agents" / "agents" / f"{role}.md").is_file()
        assert (REPO_ROOT / ".codex" / "agents" / f"{role}.toml").is_file()


def test_live_repo_sync_adapters_check_cli_passes_all_gates(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = cli_main(["sync-adapters", "--check", "--workspace", str(REPO_ROOT), "--json"])
    out = capsys.readouterr().out
    payload = json.loads(out)

    assert code == int(ExitCode.OK)
    assert payload["ok"] is True
    assert payload["data"]["skills_count"] == 16
    gates = payload["data"]["ci_gates"]["gates"]
    assert sorted(gates.keys()) == [f"CI-G{i}" for i in range(1, 9)]
    for gid, gate in gates.items():
        assert gate["passed"] is True, f"{gid} failed: {gate['violations']}"
    assert gates["CI-G7"]["status"] == "passed"
    assert gates["CI-G7"]["details"]["phase"] == 2
    assert gates["CI-G7"]["details"]["role_count"] == 4
    assert gates["CI-G7"]["details"]["targets_count"] == 12


def test_github_ci_workflow_matrix_and_commands() -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert wf_path.is_file()
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    matrix = wf["jobs"]["verify"]["strategy"]["matrix"]
    assert set(matrix["os"]) == {"ubuntu-latest", "macos-latest", "windows-latest"}
    assert set(matrix["python-version"]) == {"3.11", "3.13", "3.14"}
    steps_run = "\n".join(step.get("run", "") for step in wf["jobs"]["verify"]["steps"])
    assert "ruff check ." in steps_run
    assert "pytest" in steps_run
    assert "ri sync-adapters --check --json" in steps_run


# ---------------------------------------------------------------------------
# Global & local skill distribution tests
# ---------------------------------------------------------------------------


def test_install_skills_global_cli_installs_16_skills_both_roots_zero_symlinks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "home"
    code = cli_main(["install-skills", "--global", "--home", str(fake_home), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert code == int(ExitCode.OK)
    assert payload["ok"] is True
    assert payload["data"]["mode"] == "global"
    assert payload["data"]["skills_count"] == 16

    agents_skills = fake_home / ".agents" / "skills"
    claude_skills = fake_home / ".claude" / "skills"
    assert sorted(p.name for p in agents_skills.iterdir() if p.is_dir()) == ALL_16_SKILLS
    assert sorted(p.name for p in claude_skills.iterdir() if p.is_dir()) == ALL_16_SKILLS

    g1 = check_ci_g1_mirror_parity(agents_skills, claude_skills)
    g2 = check_ci_g2_zero_symlinks(fake_home)
    assert g1.passed is True
    assert g2.passed is True

    # Verify --check mode is clean and idempotent
    check_code = cli_main(
        ["install-skills", "--global", "--home", str(fake_home), "--check", "--json"]
    )
    check_payload = json.loads(capsys.readouterr().out)
    assert check_code == int(ExitCode.OK)
    assert check_payload["ok"] is True
    assert check_payload["data"]["changes"] == []


def test_install_skills_global_preserves_unrelated_user_skills(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    unrelated = fake_home / ".agents" / "skills" / "custom-user-tool" / "SKILL.md"
    _write_lf(
        unrelated,
        "---\nname: custom-user-tool\ndescription: User personal skill.\n"
        "allowed-tools: Bash\n---\n",
    )

    report = install_skills_global(home_dir=fake_home)
    assert report.ok is True
    assert len(report.skills) == 16
    assert unrelated.is_file()


def test_install_skills_unknown_pack_fails_with_usage_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = cli_main(
        [
            "install-skills",
            "--global",
            "--home",
            str(tmp_path / "home"),
            "--packs",
            "nonexistent-pack",
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == int(ExitCode.USAGE_ERROR)
    assert payload["ok"] is False


def test_install_skills_local_on_user_workspace(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws_dir = tmp_path / "my-study"
    Workspace.init_workspace(ws_dir, pack_id="tubitak-2209a", locale="tr", title="Demo")
    assert not (ws_dir / ".agents" / "skills").exists()

    code = cli_main(["install-skills", "--local", "--workspace", str(ws_dir), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == int(ExitCode.OK)
    assert payload["ok"] is True
    assert payload["data"]["skills_count"] == 12

    check_code = cli_main(["sync-adapters", "--check", "--workspace", str(ws_dir), "--json"])
    check_payload = json.loads(capsys.readouterr().out)
    assert check_code == int(ExitCode.OK)
    assert check_payload["ok"] is True


# ---------------------------------------------------------------------------
# Fail-closed negative tests for CI-G1..CI-G8
# ---------------------------------------------------------------------------


def test_ci_g1_fails_on_mirror_drift_and_pack_drift_then_recovers(tmp_path: Path) -> None:
    repo = _make_minimal_valid_repo(tmp_path / "repo")
    assert run_all_ci_gates(repo).ok is True

    # Introduce byte drift in .claude/skills mirror
    claude_skill = repo / ".claude" / "skills" / "sample-research-skill" / "SKILL.md"
    _write_lf(claude_skill, claude_skill.read_text(encoding="utf-8") + "\nDrift!\n")
    suite = run_all_ci_gates(repo)
    assert suite.ok is False
    assert suite.gates["CI-G1"].passed is False
    assert any("Byte drift" in v for v in suite.gates["CI-G1"].violations)

    # Introduce orphan file in .claude/skills
    _write_lf(repo / ".claude" / "skills" / "orphan.md", "orphan\n")
    suite_orphan = run_all_ci_gates(repo)
    assert suite_orphan.gates["CI-G1"].passed is False
    assert any("orphan" in v.lower() for v in suite_orphan.gates["CI-G1"].violations)

    # Running sync_adapters recovers mirror cleanly
    pack_skill = repo / "packs" / "demo-pack" / "skills" / "demo-pack-run" / "SKILL.md"
    _write_lf(
        pack_skill,
        "---\nname: demo-pack-run\ndescription: Demo pack skill.\n---\n# Demo\n",
    )
    # Before sync: pack drift fails CI-G1 (CLI returns GATE_BLOCKED = 4)
    assert run_all_ci_gates(repo).gates["CI-G1"].passed is False
    assert cli_main(["sync-adapters", "--check", "--workspace", str(repo), "--json"]) == int(
        ExitCode.GATE_BLOCKED
    )
    # After sync: materialized + mirrored -> passes
    synced = sync_adapters(repo, check=False)
    assert synced.ok is True
    assert "demo-pack-run" in synced.skills


def test_ci_g2_fails_when_symlink_detected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_minimal_valid_repo(tmp_path / "repo")
    target = repo / "AGENTS.md"
    link = repo / "linked.md"
    created_real_symlink = False
    try:
        link.symlink_to(target)
        created_real_symlink = True
    except OSError:
        # Windows without Developer Mode/admin cannot create OS symlinks; simulate via is_symlink.
        orig_is_symlink = Path.is_symlink

        def _fake_is_symlink(self: Path) -> bool:
            if self.name == "CLAUDE.md":
                return True
            return orig_is_symlink(self)

        monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)

    gate = check_ci_g2_zero_symlinks(repo)
    assert gate.passed is False
    assert gate.violations
    if created_real_symlink:
        link.unlink()


@pytest.mark.parametrize(
    ("bad_content", "expected_fragment"),
    [
        (
            "---\nname: sample-research-skill\ndescription: Test.\n"
            "allowed-tools: Bash(git *)\n---\n# Body\n",
            "allowed-tools",
        ),
        (
            "---\nname: sample-research-skill\ndescription: Test.\ncontext: fork\n---\n# Body\n",
            "context",
        ),
        (
            "---\nname: sample-research-skill\ndescription: Test.\n---\n"
            "Run !`echo dynamic` now.\n",
            "shell-injection macro",
        ),
        (
            "---\nname: sample-research-skill\ndescription: Test.\n---\n"
            "Path: ${CLAUDE_PLUGIN_ROOT}/foo\n",
            "CLAUDE_*",
        ),
        (
            "---\nname: sample-research-skill\ndescription: Test.\n---\n"
            "Fetch via curl -s https://example.com\n",
            "curl -s",
        ),
        (
            "---\nname: wrong-folder-name\ndescription: Test.\n---\n# Body\n",
            "does not match folder name",
        ),
    ],
)
def test_ci_g3_rejects_forbidden_frontmatter_and_macros(
    tmp_path: Path,
    bad_content: str,
    expected_fragment: str,
) -> None:
    repo = _make_minimal_valid_repo(tmp_path / "repo")
    _write_lf(repo / ".agents" / "skills" / "sample-research-skill" / "SKILL.md", bad_content)
    gate = check_ci_g3_frontmatter_and_macros([repo / ".agents" / "skills"])
    assert gate.passed is False
    assert any(expected_fragment in v for v in gate.violations), gate.violations


def test_ci_g4_rejects_nested_dir_bad_name_and_wildcard_manifest(tmp_path: Path) -> None:
    repo = _make_minimal_valid_repo(tmp_path / "repo")
    # 1. Nested directory inside skill
    _write_lf(
        repo / ".agents" / "skills" / "sample-research-skill" / "subskill" / "SKILL.md",
        "---\nname: subskill\ndescription: Nested.\n---\n",
    )
    g4_nested = check_ci_g4_flat_structure_and_naming(repo / ".agents" / "skills", repo_root=repo)
    assert g4_nested.passed is False
    assert any("nested subdirectory" in v for v in g4_nested.violations)

    # 2. Nested directory inside references/
    repo2 = _make_minimal_valid_repo(tmp_path / "repo2")
    _write_lf(
        repo2 / ".agents" / "skills" / "sample-research-skill" / "references" / "deep" / "x.md",
        "# Deep\n",
    )
    g4_ref = check_ci_g4_flat_structure_and_naming(repo2 / ".agents" / "skills", repo_root=repo2)
    assert g4_ref.passed is False
    assert any("references/" in v for v in g4_ref.violations)

    # 3. Non-kebab-case directory name
    repo3 = _make_minimal_valid_repo(tmp_path / "repo3")
    _write_lf(
        repo3 / ".agents" / "skills" / "Bad_Skill" / "SKILL.md",
        "---\nname: Bad_Skill\ndescription: Bad name.\n---\n",
    )
    g4_name = check_ci_g4_flat_structure_and_naming(repo3 / ".agents" / "skills", repo_root=repo3)
    assert g4_name.passed is False
    assert any("kebab-case" in v for v in g4_name.violations)

    # 4. Wildcard/regex manifest (AGY-07)
    repo4 = _make_minimal_valid_repo(tmp_path / "repo4")
    _write_lf(
        repo4 / ".agents" / "skills.json",
        json.dumps({"exclude": ["experimental-.*"], "include": ["load-*"]}) + "\n",
    )
    g4_manifest = check_ci_g4_flat_structure_and_naming(
        repo4 / ".agents" / "skills", repo_root=repo4
    )
    assert g4_manifest.passed is False
    assert any("wildcard/regex" in v for v in g4_manifest.violations)


def test_ci_g5_rejects_oversized_skill_and_agents_md(tmp_path: Path) -> None:
    repo = _make_minimal_valid_repo(tmp_path / "repo")
    # Oversized SKILL.md (> 500 lines)
    huge_skill = (
        "---\nname: sample-research-skill\ndescription: Huge.\n---\n"
        + ("line content\n" * 510)
    )
    _write_lf(repo / ".agents" / "skills" / "sample-research-skill" / "SKILL.md", huge_skill)
    g5 = check_ci_g5_size_budgets(repo, [repo / ".agents" / "skills"])
    assert g5.passed is False
    assert any("exceeds line budget" in v for v in g5.violations)

    # Oversized SKILL.md (> 24,000 bytes even with < 500 lines)
    repo2 = _make_minimal_valid_repo(tmp_path / "repo2")
    wide_skill = (
        "---\nname: sample-research-skill\ndescription: Wide.\n---\n"
        + ("x" * 25_000)
        + "\n"
    )
    _write_lf(repo2 / ".agents" / "skills" / "sample-research-skill" / "SKILL.md", wide_skill)
    g5_bytes = check_ci_g5_size_budgets(repo2, [repo2 / ".agents" / "skills"])
    assert g5_bytes.passed is False
    assert any("exceeds byte budget" in v for v in g5_bytes.violations)

    # Oversized AGENTS.md (> 200 lines)
    repo3 = _make_minimal_valid_repo(tmp_path / "repo3")
    _write_lf(repo3 / "AGENTS.md", "# Agents\n" + ("rule\n" * 205))
    g5_agents = check_ci_g5_size_budgets(repo3, [repo3 / ".agents" / "skills"])
    assert g5_agents.passed is False
    assert any("AGENTS.md exceeds line budget" in v for v in g5_agents.violations)


def test_ci_g6_rejects_broken_or_oversized_claude_md(tmp_path: Path) -> None:
    repo = _make_minimal_valid_repo(tmp_path / "repo")
    _write_lf(repo / "CLAUDE.md", "# Missing import directive\n")
    g6_missing_import = check_ci_g6_claude_bridge(repo)
    assert g6_missing_import.passed is False
    assert any("@AGENTS.md" in v for v in g6_missing_import.violations)

    _write_lf(repo / "CLAUDE.md", "@AGENTS.md\n" + ("extra line\n" * 16))
    g6_too_long = check_ci_g6_claude_bridge(repo)
    assert g6_too_long.passed is False
    assert any("exceeds line budget" in v for v in g6_too_long.violations)


def test_ci_g7_phase_1_stub_and_phase_2_validation(tmp_path: Path) -> None:
    repo = _make_minimal_valid_repo(tmp_path / "repo")
    g7_p1 = check_ci_g7_role_compiler(repo)
    assert g7_p1.passed is True
    assert g7_p1.status == "not_enabled_in_phase_1"

    # 1. Invalid Antigravity tool name fails closed with INVALID_ANTIGRAVITY_TOOL
    _write_lf(repo / "specs" / "roles" / "prompts" / "verifier.md", "# Verifier\n\nAudit.\n")
    _write_lf(
        repo / "specs" / "roles" / "verifier.yaml",
        (
            "name: verifier\n"
            "description: Test verifier role.\n"
            "capability_profile: read_only_cli\n"
            "instructions_file: prompts/verifier.md\n"
            "antigravity_tools:\n"
            "  - nonexistent_tool\n"
        ),
    )
    g7_bad_tool = check_ci_g7_role_compiler(repo)
    assert g7_bad_tool.passed is False
    assert g7_bad_tool.status == "failed"
    assert any("nonexistent_tool" in v for v in g7_bad_tool.violations)
    assert g7_bad_tool.details.get("error_code") == "INVALID_ANTIGRAVITY_TOOL"

    # 2. Valid spec with missing compiled targets fails CI-G7 listing missing targets
    _write_lf(
        repo / "specs" / "roles" / "verifier.yaml",
        (
            "name: verifier\n"
            "description: Test verifier role.\n"
            "capability_profile: read_only_cli\n"
            "instructions_file: prompts/verifier.md\n"
            "antigravity_tools:\n"
            "  - read_file\n"
            "  - run_command\n"
            "  - send_message\n"
        ),
    )
    g7_missing = check_ci_g7_role_compiler(repo)
    assert g7_missing.passed is False
    assert any(".codex/agents/verifier.toml" in v for v in g7_missing.violations)
    assert any(".claude/agents/verifier.md" in v for v in g7_missing.violations)
    assert any(".agents/agents/verifier.md" in v for v in g7_missing.violations)

    # 3. After compiling roles, active CI-G7 passes cleanly
    compiled = compile_roles(repo, check=False)
    assert compiled.ok is True
    g7_fresh = check_ci_g7_role_compiler(repo)
    assert g7_fresh.passed is True
    assert g7_fresh.status == "passed"
    assert g7_fresh.details["phase"] == 2
    assert g7_fresh.details["role_count"] == 1
    assert g7_fresh.details["targets_count"] == 3
    assert run_all_ci_gates(repo).ok is True

    # 4. Byte drift on compiled target fails CI-G7 fail-closed
    codex_target = repo / ".codex" / "agents" / "verifier.toml"
    _write_lf(codex_target, codex_target.read_text(encoding="utf-8") + "\n# drift\n")
    g7_drift = check_ci_g7_role_compiler(repo)
    assert g7_drift.passed is False
    assert any(
        "Byte drift" in v and ".codex/agents/verifier.toml" in v for v in g7_drift.violations
    )
    assert run_all_ci_gates(repo).ok is False


@pytest.mark.parametrize(
    "bad_dep",
    [
        "pymupdf>=1.24",
        "fitz",
        "mineru>=1.0",
        "marker-pdf>=1.0",
        "langgraph>=0.2",
        "crewai>=0.5",
        "docling>=2.15",
        "docling[onnxruntime]>=2.15; python_version < '3.14'",
    ],
)
def test_ci_g8_rejects_forbidden_license_dependencies(tmp_path: Path, bad_dep: str) -> None:
    repo = _make_minimal_valid_repo(tmp_path / "repo")
    _write_lf(
        repo / "pyproject.toml",
        f'[project]\nname = "demo"\nversion = "1.1.0"\nlicense = "MIT"\n'
        f'dependencies = ["pydantic>=2.9", "{bad_dep}"]\n',
    )
    g8 = check_ci_g8_encoding_eol_license(repo)
    assert g8.passed is False
    assert any("forbidden dependency" in v for v in g8.violations)


def test_ci_g8_optional_parse_docling_marker_and_banned_extras(tmp_path: Path) -> None:
    # 1. MIT optional parse extra with docling[onnxruntime] gated < 3.14 passes
    repo_ok = _make_minimal_valid_repo(tmp_path / "repo_ok")
    _write_lf(
        repo_ok / "pyproject.toml",
        '[project]\nname = "demo"\nversion = "1.1.0"\nlicense = "MIT"\n'
        'dependencies = ["pydantic>=2.9", "pypdfium2>=4.30"]\n\n'
        "[project.optional-dependencies]\n"
        'parse = ["docling[onnxruntime]>=2.15; python_version < \'3.14\'"]\n'
        'semantic = ["sqlite-vec>=0.1.6"]\n'
        'eval = ["inspect-ai>=0.3"]\n',
    )
    assert check_ci_g8_encoding_eol_license(repo_ok).passed is True

    # 2. Optional parse extra with docling missing python_version < '3.14' marker fails
    repo_no_marker = _make_minimal_valid_repo(tmp_path / "repo_no_marker")
    _write_lf(
        repo_no_marker / "pyproject.toml",
        '[project]\nname = "demo"\nversion = "1.1.0"\nlicense = "MIT"\n'
        'dependencies = ["pydantic>=2.9"]\n\n'
        "[project.optional-dependencies]\n"
        'parse = ["docling[onnxruntime]>=2.15"]\n',
    )
    g8_no_marker = check_ci_g8_encoding_eol_license(repo_no_marker)
    assert g8_no_marker.passed is False
    assert any("python_version < '3.14'" in v for v in g8_no_marker.violations)

    # 3. docling in non-parse optional group fails even with < '3.14' marker
    repo_wrong_group = _make_minimal_valid_repo(tmp_path / "repo_wrong_group")
    _write_lf(
        repo_wrong_group / "pyproject.toml",
        '[project]\nname = "demo"\nversion = "1.1.0"\nlicense = "MIT"\n'
        'dependencies = ["pydantic>=2.9"]\n\n'
        "[project.optional-dependencies]\n"
        'semantic = ["docling[onnxruntime]>=2.15; python_version < \'3.14\'"]\n',
    )
    g8_wrong_group = check_ci_g8_encoding_eol_license(repo_wrong_group)
    assert g8_wrong_group.passed is False
    assert any("forbidden dependency" in v for v in g8_wrong_group.violations)

    # 4. AGPL/GPL deps remain banned even in optional parse extra with marker
    repo_agpl = _make_minimal_valid_repo(tmp_path / "repo_agpl")
    _write_lf(
        repo_agpl / "pyproject.toml",
        '[project]\nname = "demo"\nversion = "1.1.0"\nlicense = "MIT"\n'
        'dependencies = ["pydantic>=2.9"]\n\n'
        "[project.optional-dependencies]\n"
        'parse = ["pymupdf>=1.24; python_version < \'3.14\'", "marker-pdf>=1.0"]\n',
    )
    g8_agpl = check_ci_g8_encoding_eol_license(repo_agpl)
    assert g8_agpl.passed is False
    assert len(g8_agpl.violations) == 2


def test_ci_g8_enforces_utf8_no_bom_and_lf_vs_ps1_crlf(tmp_path: Path) -> None:
    # 1. UTF-8 BOM fails
    repo1 = _make_minimal_valid_repo(tmp_path / "repo1")
    (repo1 / "AGENTS.md").write_bytes(b"\xef\xbb\xbf# Agents\n")
    g8_bom = check_ci_g8_encoding_eol_license(repo1)
    assert g8_bom.passed is False
    assert any("UTF-8 BOM" in v for v in g8_bom.violations)

    # 2. CRLF in Markdown fails
    repo2 = _make_minimal_valid_repo(tmp_path / "repo2")
    (repo2 / "AGENTS.md").write_bytes(b"# Agents\r\nLine 2\r\n")
    g8_crlf = check_ci_g8_encoding_eol_license(repo2)
    assert g8_crlf.passed is False
    assert any("pure LF" in v for v in g8_crlf.violations)

    # 3. Bare LF in .ps1 fails; pure CRLF in .ps1 passes
    repo3 = _make_minimal_valid_repo(tmp_path / "repo3")
    ps1 = repo3 / "script.ps1"
    ps1.write_bytes(b"Write-Host 'hi'\nWrite-Host 'bye'\n")
    g8_ps1_lf = check_ci_g8_encoding_eol_license(repo3)
    assert g8_ps1_lf.passed is False
    assert any("pure CRLF" in v for v in g8_ps1_lf.violations)

    ps1.write_bytes(b"Write-Host 'hi'\r\nWrite-Host 'bye'\r\n")
    g8_ps1_crlf = check_ci_g8_encoding_eol_license(repo3)
    assert g8_ps1_crlf.passed is True
