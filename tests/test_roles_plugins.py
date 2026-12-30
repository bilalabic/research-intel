"""Comprehensive tests for the 3-target role compiler (ADR-007) and dual plugin packager."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

from research_intel.adapters import roles as roles_mod
from research_intel.adapters.ci_gates import (
    ANTIGRAVITY_ALLOWED_TOOLS,
    CANONICAL_CORE_SKILLS,
    CANONICAL_PACK_SKILLS,
    check_ci_g2_zero_symlinks,
    parse_frontmatter,
)
from research_intel.adapters.plugins import (
    AGENT_PLUGINS_SCHEMA_VERSION,
    AgentPluginManifest,
    ClaudeMarketplaceManifest,
    ClaudePluginManifest,
    PluginBuildError,
    build_plugins,
)
from research_intel.adapters.roles import (
    VERIFIED_ANTIGRAVITY_MODELS,
    VERIFIED_ANTIGRAVITY_TOOLS,
    VERIFIED_CLAUDE_MODEL_ALIASES,
    RoleCompilationError,
    RoleSpec,
    compile_roles,
    load_role_spec,
)
from research_intel.adapters.sync import (
    discover_core_skills,
    discover_pack_skills,
    find_engine_root,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import sha256_file
from research_intel.schemas.common import ExitCode

REPO_ROOT = find_engine_root()
EXPECTED_ROLES = [
    "evidence-verifier",
    "lit-scout",
    "method-reviewer",
    "paper-reader",
    "prisma-screener",
    "semantic-auditor",
]
PACKET_WRITE_ROLES = frozenset(
    {
        "evidence-verifier",
        "paper-reader",
        "prisma-screener",
        "semantic-auditor",
    }
)
READ_ONLY_CLI_ROLES = frozenset({"lit-scout", "method-reviewer"})
EXPECTED_ROLE_TIERS: dict[str, tuple[str, str, str, str]] = {
    "evidence-verifier": ("fast", "haiku", "flash", "low"),
    "lit-scout": ("balanced", "sonnet", "inherit", "medium"),
    "method-reviewer": ("deep", "opus", "pro", "high"),
    "paper-reader": ("fast", "haiku", "flash", "low"),
    "prisma-screener": ("fast", "haiku", "flash", "low"),
    "semantic-auditor": ("fast", "haiku", "flash", "low"),
}
ALL_12_SKILLS = sorted((*CANONICAL_CORE_SKILLS, *CANONICAL_PACK_SKILLS["tubitak-2209a"]))


def _write_lf(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))
    return path


def _assert_pure_lf_no_bom(path: Path) -> bytes:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {path}"
    assert b"\r" not in raw, f"CR/CRLF found in {path}"
    raw.decode("utf-8")
    return raw


# ---------------------------------------------------------------------------
# Role Compiler: 6 Real Canonical Specs -> 18 Host Targets
# ---------------------------------------------------------------------------


def test_real_role_specs_and_prompts_utf8_no_bom_pure_lf() -> None:
    roles_dir = REPO_ROOT / "specs" / "roles"
    prompts_dir = roles_dir / "prompts"

    yaml_files = sorted(p.stem for p in roles_dir.glob("*.yaml"))
    prompt_files = sorted(p.stem for p in prompts_dir.glob("*.md"))
    assert yaml_files == EXPECTED_ROLES
    assert prompt_files == EXPECTED_ROLES

    forbidden_patterns = (
        re.compile(r"!\x60[^\x60]+\x60"),
        re.compile(r"\$\{CLAUDE_[A-Za-z0-9_]*\}"),
        re.compile(r"\bBash\("),
        re.compile(r"\bcurl\s+-s\b"),
    )
    for role in EXPECTED_ROLES:
        _assert_pure_lf_no_bom(roles_dir / f"{role}.yaml")
        prompt_text = _assert_pure_lf_no_bom(prompts_dir / f"{role}.md").decode("utf-8")
        for pat in forbidden_patterns:
            assert pat.search(prompt_text) is None, f"Forbidden macro in {role}.md"


def test_real_role_specs_compile_all_18_targets_into_tmp_path(tmp_path: Path) -> None:
    report = compile_roles(REPO_ROOT, out_root=tmp_path, check=False)

    assert report.ok is True
    assert report.roles == EXPECTED_ROLES
    assert len(report.targets) == 18
    assert len(report.changes) == 18
    assert report.violations == []
    assert len(report.manifest_sha256) == 64

    # Zero symlinks across compiled tree
    assert check_ci_g2_zero_symlinks(tmp_path).passed is True

    targets_by_key = {(t.role_name, t.platform): t for t in report.targets}

    for role in EXPECTED_ROLES:
        exp_tier, exp_claude, exp_ag, exp_effort = EXPECTED_ROLE_TIERS[role]
        for platform in ("claude_code", "antigravity", "codex"):
            target_meta = targets_by_key[(role, platform)]
            assert target_meta.model_tier == exp_tier
            assert target_meta.to_dict()["model_tier"] == exp_tier

        claude_path = tmp_path / ".claude" / "agents" / f"{role}.md"
        ag_path = tmp_path / ".agents" / "agents" / f"{role}.md"
        codex_path = tmp_path / ".codex" / "agents" / f"{role}.toml"

        assert claude_path.is_file() and not claude_path.is_symlink()
        assert ag_path.is_file() and not ag_path.is_symlink()
        assert codex_path.is_file() and not codex_path.is_symlink()

        # Pure LF, UTF-8 no BOM
        claude_text = _assert_pure_lf_no_bom(claude_path).decode("utf-8")
        ag_text = _assert_pure_lf_no_bom(ag_path).decode("utf-8")
        codex_text = _assert_pure_lf_no_bom(codex_path).decode("utf-8")

        # 1. Claude Code camelCase frontmatter, model mapping & profile enforcement
        c_meta, c_body, c_err = parse_frontmatter(claude_text)
        assert c_err is None and c_meta is not None
        assert set(c_meta.keys()) <= {
            "name",
            "description",
            "model",
            "tools",
            "disallowedTools",
            "maxTurns",
            "omitClaudeMd",
        }
        assert c_meta["name"] == role
        assert c_meta["model"] == exp_claude
        assert f"model_tier={exp_tier}" in c_body
        assert isinstance(c_meta["description"], str) and c_meta["description"].strip()
        assert "Read" in c_meta["tools"]
        assert "Bash" in c_meta["tools"]
        assert "Edit" in c_meta["disallowedTools"]
        assert "Edit" not in c_meta["tools"]
        if role in PACKET_WRITE_ROLES:
            assert "Write" in c_meta["tools"]
            assert "Write" not in c_meta["disallowedTools"]
            assert c_meta["maxTurns"] == 15
            assert c_meta.get("omitClaudeMd") is True
        else:
            assert role in READ_ONLY_CLI_ROLES
            assert "Write" in c_meta["disallowedTools"]
            assert "Write" not in c_meta["tools"]
            assert c_meta["maxTurns"] == 25
            assert "omitClaudeMd" not in c_meta
        assert c_body.strip()

        # 2. Google Antigravity frontmatter, model mapping & strict allowlist
        a_meta, a_body, a_err = parse_frontmatter(ag_text)
        assert a_err is None and a_meta is not None
        assert a_meta["name"] == role
        assert a_meta["model"] == exp_ag
        assert a_meta["model"] in VERIFIED_ANTIGRAVITY_MODELS
        assert a_meta["subagent"] is True
        assert a_meta["mainAgent"] is False
        assert a_meta["commandExecutionPolicy"] == "sandbox"
        assert isinstance(a_meta["tools"], list) and len(a_meta["tools"]) >= 3
        for tool in a_meta["tools"]:
            assert tool in VERIFIED_ANTIGRAVITY_TOOLS
            assert tool in ANTIGRAVITY_ALLOWED_TOOLS
        assert "edit_file" not in a_meta["tools"]
        if role in PACKET_WRITE_ROLES:
            assert "write_file" in a_meta["tools"]
        else:
            assert "write_file" not in a_meta["tools"]
        if role in ("evidence-verifier", "prisma-screener", "semantic-auditor"):
            assert "search_web" not in a_meta["tools"]
            assert "<untrusted_source_excerpt>" in a_body
        assert a_body.strip()

        # 3. OpenAI Codex TOML parsed with stdlib tomllib + provider-agnostic effort + guard
        parsed_toml = tomllib.loads(codex_text)
        assert parsed_toml["name"] == role
        assert parsed_toml["description"] == c_meta["description"]
        assert parsed_toml["model_reasoning_effort"] == exp_effort
        assert "model" not in parsed_toml
        assert parsed_toml["features"]["apps"] is False
        assert parsed_toml["features"]["plugins"] is False
        assert parsed_toml["features"]["memories"] is False
        assert parsed_toml["features"]["request_permissions_tool"] is False
        dev_inst = parsed_toml["developer_instructions"]
        exp_profile = "packet_write_cli" if role in PACKET_WRITE_ROLES else "read_only_cli"
        assert (
            f"[CODEX SANDBOX-INHERITANCE GUARD — CAPABILITY PROFILE: {exp_profile} "
            f"| MODEL TIER: {exp_tier}]"
        ) in dev_inst
        assert "sandbox_mode" in dev_inst
        assert "approval_policy" in dev_inst
        assert "mcp_servers" in dev_inst
        if role in PACKET_WRITE_ROLES:
            assert ".research/" in dev_inst
            assert "NEVER edit, overwrite, or delete" in dev_inst
            assert parsed_toml["skills"]["include_instructions"] is False
        else:
            assert "skills" not in parsed_toml

    # Idempotence & determinism: re-running yields zero changes and identical manifest SHA-256
    second = compile_roles(REPO_ROOT, out_root=tmp_path, check=False)
    assert second.ok is True
    assert second.changes == []
    assert second.manifest_sha256 == report.manifest_sha256


def test_compile_roles_cli_fresh_and_drift_detection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Compile into tmp_path via CLI
    code = cli_main(
        [
            "compile-roles",
            "--workspace",
            str(REPO_ROOT),
            "--out-root",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == int(ExitCode.OK)
    assert payload["ok"] is True
    assert payload["data"]["roles_count"] == 6
    assert payload["data"]["targets_count"] == 18

    # 2. --check passes when fresh
    check_code = cli_main(
        [
            "compile-roles",
            "--workspace",
            str(REPO_ROOT),
            "--out-root",
            str(tmp_path),
            "--check",
            "--json",
        ]
    )
    check_payload = json.loads(capsys.readouterr().out)
    assert check_code == int(ExitCode.OK)
    assert check_payload["ok"] is True
    assert check_payload["data"]["violations"] == []

    # 3. Introduce byte drift in one Codex target -> --check fails with exit 4
    codex_file = tmp_path / ".codex" / "agents" / "evidence-verifier.toml"
    codex_file.write_bytes(codex_file.read_bytes() + b"\n# tampered drift\n")

    drift_code = cli_main(
        [
            "compile-roles",
            "--workspace",
            str(REPO_ROOT),
            "--out-root",
            str(tmp_path),
            "--check",
            "--json",
        ]
    )
    drift_payload = json.loads(capsys.readouterr().out)
    assert drift_code == int(ExitCode.GATE_BLOCKED)
    assert drift_payload["ok"] is False
    assert any(
        "Byte drift" in v and ".codex/agents/evidence-verifier.toml" in v
        for v in drift_payload["data"]["violations"]
    )

    # 4. Delete one Claude target -> --check fails with missing target violation (exit 4)
    claude_file = tmp_path / ".claude" / "agents" / "paper-reader.md"
    claude_file.unlink()

    missing_code = cli_main(
        [
            "compile-roles",
            "--workspace",
            str(REPO_ROOT),
            "--out-root",
            str(tmp_path),
            "--check",
            "--json",
        ]
    )
    missing_payload = json.loads(capsys.readouterr().out)
    assert missing_code == int(ExitCode.GATE_BLOCKED)
    assert missing_payload["ok"] is False
    assert any(
        "Missing compiled role target" in v and ".claude/agents/paper-reader.md" in v
        for v in missing_payload["data"]["violations"]
    )


@pytest.mark.parametrize(
    "bad_tool",
    [
        "readFile",
        "runCommand",
        "bash",
        "grep",
        "delete_file",
        "Read",
    ],
)
def test_fail_closed_rejects_typo_antigravity_tools(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_tool: str,
) -> None:
    # Direct Pydantic model validation rejects unknown/typo tool fail-closed (exit 4)
    with pytest.raises(RoleCompilationError) as exc_info:
        RoleSpec(
            name="custom-checker",
            description="Test role with invalid Antigravity tool.",
            capability_profile="read_only_cli",
            instructions_file="prompts/custom-checker.md",
            antigravity_tools=["read_file", bad_tool],
        )
    assert exc_info.value.exit_code == ExitCode.GATE_BLOCKED
    assert exc_info.value.code == "INVALID_ANTIGRAVITY_TOOL"

    # End-to-end CLI compile-roles also rejects with ExitCode.GATE_BLOCKED (4)
    fake_repo = tmp_path / f"repo-{bad_tool}"
    _write_lf(
        fake_repo / "specs" / "roles" / "prompts" / "custom-checker.md",
        "# Custom Checker\n\nRead-only checker prompt.\n",
    )
    _write_lf(
        fake_repo / "specs" / "roles" / "custom-checker.yaml",
        (
            "schema_version: '2.0.0'\n"
            "name: custom-checker\n"
            "description: Test role with typo tool.\n"
            "capability_profile: read_only_cli\n"
            "instructions_file: prompts/custom-checker.md\n"
            "antigravity_tools:\n"
            "  - read_file\n"
            f"  - {bad_tool}\n"
        ),
    )

    code = cli_main(
        [
            "compile-roles",
            "--workspace",
            str(fake_repo),
            "--out-root",
            str(tmp_path / f"out-{bad_tool}"),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == int(ExitCode.GATE_BLOCKED)
    assert payload["ok"] is False
    assert payload["errors"][0]["code"] == "INVALID_ANTIGRAVITY_TOOL"
    assert bad_tool in payload["errors"][0]["message"]


def test_capability_profile_enforcement_and_workspace_write(tmp_path: Path) -> None:
    # 1. read_only_cli cannot declare write_file / edit_file or Claude Write / Edit
    with pytest.raises(RoleCompilationError) as exc_ag:
        RoleSpec(
            name="ro-cli-bad",
            description="Should fail.",
            capability_profile="read_only_cli",
            instructions_file="prompts/ro-cli-bad.md",
            antigravity_tools=["read_file", "write_file"],
        )
    assert exc_ag.value.code == "PROFILE_TOOL_VIOLATION"
    assert exc_ag.value.exit_code == ExitCode.GATE_BLOCKED

    with pytest.raises(RoleCompilationError) as exc_cl:
        RoleSpec(
            name="ro-cli-bad-cl",
            description="Should fail.",
            capability_profile="read_only_cli",
            instructions_file="prompts/ro-cli-bad-cl.md",
            claude_tools=["Read", "Edit"],
        )
    assert exc_cl.value.code == "PROFILE_TOOL_VIOLATION"

    # 2. read_only forbids run_command and Bash
    with pytest.raises(RoleCompilationError) as exc_ro:
        RoleSpec(
            name="ro-bad",
            description="Should fail.",
            capability_profile="read_only",
            instructions_file="prompts/ro-bad.md",
            antigravity_tools=["read_file", "run_command"],
        )
    assert exc_ro.value.code == "PROFILE_TOOL_VIOLATION"

    # 3. Valid read_only and workspace_write roles compile cleanly
    repo = tmp_path / "repo"
    _write_lf(
        repo / "specs" / "roles" / "prompts" / "strict-reader.md",
        "# Strict Reader\n\nInspect files only.\n",
    )
    _write_lf(
        repo / "specs" / "roles" / "strict-reader.yaml",
        (
            "name: strict-reader\n"
            "description: Pure read-only reviewer.\n"
            "capability_profile: read_only\n"
            "instructions_file: prompts/strict-reader.md\n"
        ),
    )
    _write_lf(
        repo / "specs" / "roles" / "prompts" / "draft-editor.md",
        "# Draft Editor\n\nEdit authorized manuscript files.\n",
    )
    _write_lf(
        repo / "specs" / "roles" / "draft-editor.yaml",
        (
            "name: draft-editor\n"
            "description: Authorized workspace writer with task management.\n"
            "capability_profile: workspace_write\n"
            "instructions_file: prompts/draft-editor.md\n"
            "antigravity_tools:\n"
            "  - read_file\n"
            "  - edit_file\n"
            "  - write_file\n"
            "  - run_command\n"
            "  - manage_task\n"
            "  - send_message\n"
        ),
    )

    out = tmp_path / "out"
    report = compile_roles(repo, out_root=out, check=False)
    assert report.ok is True
    assert report.roles == ["draft-editor", "strict-reader"]

    ro_claude, _, err = parse_frontmatter(
        (out / ".claude" / "agents" / "strict-reader.md").read_text(encoding="utf-8")
    )
    assert err is None and ro_claude is not None
    assert "Bash" in ro_claude["disallowedTools"]
    assert "Edit" in ro_claude["disallowedTools"]
    assert "Write" in ro_claude["disallowedTools"]

    ww_claude, _, err2 = parse_frontmatter(
        (out / ".claude" / "agents" / "draft-editor.md").read_text(encoding="utf-8")
    )
    assert err2 is None and ww_claude is not None
    assert "disallowedTools" not in ww_claude
    assert "Edit" in ww_claude["tools"] and "Write" in ww_claude["tools"]

    ww_ag, _, err3 = parse_frontmatter(
        (out / ".agents" / "agents" / "draft-editor.md").read_text(encoding="utf-8")
    )
    assert err3 is None and ww_ag is not None
    assert "manage_task" in ww_ag["tools"]


def test_role_spec_security_guards_path_traversal_name_mismatch_and_toml_escaping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Path traversal rejected fail-closed
    with pytest.raises(RoleCompilationError) as exc_path:
        RoleSpec(
            name="traversal-test",
            description="Attempts path traversal.",
            capability_profile="read_only",
            instructions_file="../../outside.md",
        )
    assert exc_path.value.code == "INVALID_INSTRUCTIONS_PATH"
    assert exc_path.value.exit_code == ExitCode.GATE_BLOCKED

    # 2. Filename stem vs name mismatch rejected fail-closed
    repo_mismatch = tmp_path / "mismatch"
    _write_lf(repo_mismatch / "specs" / "roles" / "prompts" / "actual-name.md", "# Body\n")
    _write_lf(
        repo_mismatch / "specs" / "roles" / "expected-file.yaml",
        (
            "name: actual-name\n"
            "description: Mismatched stem.\n"
            "capability_profile: read_only\n"
            "instructions_file: prompts/actual-name.md\n"
        ),
    )
    with pytest.raises(RoleCompilationError) as exc_mm:
        compile_roles(repo_mismatch, out_root=tmp_path / "out_mm")
    assert exc_mm.value.code == "ROLE_NAME_MISMATCH"

    # 3. Special TOML characters (triple quotes, backslashes, Turkish UTF-8) round-trip cleanly
    repo_esc = tmp_path / "toml_escape"
    tricky_prompt = (
        "# Türkçe Örnek — İğüşıöç\n\n"
        'Windows path: C:\\Users\\bilal\\projects\\research-intel\\file.json\n'
        'Triple quotes inside prompt: """quoted block""" and trailing quote "'
    )
    _write_lf(repo_esc / "specs" / "roles" / "prompts" / "tricky-role.md", tricky_prompt)
    _write_lf(
        repo_esc / "specs" / "roles" / "tricky-role.yaml",
        (
            "name: tricky-role\n"
            'description: "Role with: colons, \\"quotes\\", and Türkçe chars"\n'
            "capability_profile: read_only_cli\n"
            "instructions_file: prompts/tricky-role.md\n"
        ),
    )
    out_esc = tmp_path / "out_esc"
    rep_esc = compile_roles(repo_esc, out_root=out_esc)
    assert rep_esc.ok is True
    parsed_codex = tomllib.loads(
        (out_esc / ".codex" / "agents" / "tricky-role.toml").read_text(encoding="utf-8")
    )
    assert parsed_codex["name"] == "tricky-role"
    assert '"""quoted block"""' in parsed_codex["developer_instructions"]
    assert "C:\\Users\\bilal\\projects\\research-intel\\file.json" in parsed_codex[
        "developer_instructions"
    ]
    assert "İğüşıöç" in parsed_codex["developer_instructions"]

    # 4. Symlink target detection (simulated cleanly for Windows without Developer Mode)
    orig_is_symlink = Path.is_symlink

    def _fake_is_symlink(self: Path) -> bool:
        if self.name == "tricky-role.toml":
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    with pytest.raises(RoleCompilationError) as exc_sym:
        compile_roles(repo_esc, out_root=out_esc, check=True)
    assert exc_sym.value.code == "SYMLINK_FORBIDDEN"


# ---------------------------------------------------------------------------
# Dual Plugin Packager: Agent Plugins v1.0.0 + Claude Code Plugin
# ---------------------------------------------------------------------------


def test_build_plugins_cli_produces_valid_dual_bundles_zero_symlinks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    expected_skill_map = dict(
        sorted({**discover_core_skills(REPO_ROOT), **discover_pack_skills(REPO_ROOT)}.items())
    )
    expected_skills = sorted(expected_skill_map.keys())
    expected_packs = sorted(p.name for p in (REPO_ROOT / "packs").iterdir() if p.is_dir())
    assert len(expected_skills) >= len(ALL_12_SKILLS)
    assert set(ALL_12_SKILLS).issubset(expected_skills)
    assert "tubitak-2209a" in expected_packs

    dist_dir = tmp_path / "dist"
    code = cli_main(
        [
            "build-plugins",
            "--workspace",
            str(REPO_ROOT),
            "--out",
            str(dist_dir),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == int(ExitCode.OK)
    assert payload["ok"] is True
    assert payload["data"]["plugin_name"] == "research-intel"
    assert payload["data"]["skills_count"] == len(expected_skills)
    assert payload["data"]["skills"] == expected_skills
    assert payload["data"]["pack_ids"] == expected_packs

    # 1. Agent Plugins v1.0.0 bundle (Google Antigravity + OpenAI Codex)
    agent_dir = dist_dir / "agent-plugin"
    agent_manifest_path = agent_dir / "plugin.json"
    assert agent_manifest_path.is_file()
    _assert_pure_lf_no_bom(agent_manifest_path)

    agent_raw = json.loads(agent_manifest_path.read_text(encoding="utf-8"))
    agent_model = AgentPluginManifest.model_validate(agent_raw)
    assert agent_model.schemaVersion == AGENT_PLUGINS_SCHEMA_VERSION == "1.0.0"
    assert agent_model.name == "research-intel"
    assert agent_model.license == "MIT"
    assert agent_model.skills == [f"skills/{s}" for s in expected_skills]
    assert "com.google.antigravity" in agent_model.extensions
    assert "com.openai" in agent_model.extensions

    # 2. Claude Code Plugin bundle (.claude-plugin/plugin.json + marketplace.json)
    claude_dir = dist_dir / "claude-plugin"
    claude_manifest_path = claude_dir / ".claude-plugin" / "plugin.json"
    marketplace_path = claude_dir / ".claude-plugin" / "marketplace.json"
    assert claude_manifest_path.is_file()
    assert marketplace_path.is_file()
    _assert_pure_lf_no_bom(claude_manifest_path)
    _assert_pure_lf_no_bom(marketplace_path)

    claude_model = ClaudePluginManifest.model_validate(
        json.loads(claude_manifest_path.read_text(encoding="utf-8"))
    )
    assert claude_model.name == "research-intel"
    assert claude_model.license == "MIT"
    assert claude_model.skills == [f"./skills/{s}" for s in expected_skills]

    market_model = ClaudeMarketplaceManifest.model_validate(
        json.loads(marketplace_path.read_text(encoding="utf-8"))
    )
    assert market_model.name == "research-intel-marketplace"
    assert len(market_model.plugins) == 1
    assert market_model.plugins[0].name == "research-intel"
    assert market_model.plugins[0].source == "./"
    assert market_model.plugins[0].skills == [f"./skills/{s}" for s in expected_skills]

    # 3. Physical skill parity & zero symlinks across both bundles
    assert check_ci_g2_zero_symlinks(dist_dir).passed is True
    for skill_name, src_skill_dir in expected_skill_map.items():
        src_bytes = (src_skill_dir / "SKILL.md").read_bytes()
        ag_skill = agent_dir / "skills" / skill_name / "SKILL.md"
        cl_skill = claude_dir / "skills" / skill_name / "SKILL.md"
        assert ag_skill.is_file() and not ag_skill.is_symlink()
        assert cl_skill.is_file() and not cl_skill.is_symlink()
        assert ag_skill.read_bytes() == src_bytes
        assert cl_skill.read_bytes() == src_bytes

    # 4. Verify SHA-256 manifest inventory matches every file on disk
    sha_manifest_path = dist_dir / "manifest.sha256.json"
    assert sha_manifest_path.is_file()
    _assert_pure_lf_no_bom(sha_manifest_path)
    sha_manifest = json.loads(sha_manifest_path.read_text(encoding="utf-8"))
    assert sha_manifest["manifest_sha256"] == payload["data"]["manifest_sha256"]

    for bundle_key, bundle_root in (("agent-plugin", agent_dir), ("claude-plugin", claude_dir)):
        bundle_info = sha_manifest["bundles"][bundle_key]
        assert bundle_info["file_count"] == len(bundle_info["files"])
        assert bundle_info["file_count"] > len(expected_skills)
        for entry in bundle_info["files"]:
            fp = bundle_root / entry["relative_path"]
            assert fp.is_file() and not fp.is_symlink()
            assert sha256_file(fp) == entry["sha256"]
            assert fp.stat().st_size == entry["size_bytes"]

    # 5. Determinism check: building a second time into another directory yields identical SHA-256
    dist_dir_2 = tmp_path / "dist2"
    report_2 = build_plugins(REPO_ROOT, dist_dir_2)
    assert report_2.manifest_sha256 == payload["data"]["manifest_sha256"]
    assert report_2.agent_plugin.bundle_sha256 == payload["data"]["agent_plugin"]["bundle_sha256"]
    assert report_2.claude_plugin.bundle_sha256 == payload["data"]["claude_plugin"]["bundle_sha256"]


def test_build_plugins_pack_filtering_and_error_handling(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Core-only build (pack_ids=[]) includes exact 9 Core skills
    core_report = build_plugins(REPO_ROOT, tmp_path / "core_only", pack_ids=[])
    assert core_report.ok is True
    assert core_report.pack_ids == []
    assert core_report.skills == sorted(CANONICAL_CORE_SKILLS)
    assert len(core_report.skills) == 9

    # 2. Explicit --packs tubitak-2209a via CLI includes 12 skills
    code_ok = cli_main(
        [
            "build-plugins",
            "--workspace",
            str(REPO_ROOT),
            "--out",
            str(tmp_path / "with_pack"),
            "--packs",
            "tubitak-2209a",
            "--json",
        ]
    )
    ok_payload = json.loads(capsys.readouterr().out)
    assert code_ok == int(ExitCode.OK)
    assert ok_payload["ok"] is True
    assert ok_payload["data"]["skills_count"] == 12
    assert ok_payload["data"]["pack_ids"] == ["tubitak-2209a"]

    # 3. Unknown pack ID fails with ExitCode.USAGE_ERROR (2)
    code_bad = cli_main(
        [
            "build-plugins",
            "--workspace",
            str(REPO_ROOT),
            "--out",
            str(tmp_path / "bad_pack"),
            "--packs",
            "nonexistent-pack",
            "--json",
        ]
    )
    bad_payload = json.loads(capsys.readouterr().out)
    assert code_bad == int(ExitCode.USAGE_ERROR)
    assert bad_payload["ok"] is False
    assert bad_payload["errors"][0]["code"] == "PLUGIN_SOURCE_ERROR"

    # 4. Symlink inside source skills fails closed with ExitCode.GATE_BLOCKED (4)
    orig_is_symlink = Path.is_symlink

    def _fake_skill_symlink(self: Path) -> bool:
        if self.name == "SKILL.md" and self.parent.name == "init-research-workspace":
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_skill_symlink)
    with pytest.raises(PluginBuildError) as exc_sym:
        build_plugins(REPO_ROOT, tmp_path / "symlink_fail", pack_ids=[])
    assert exc_sym.value.code == "SYMLINK_FORBIDDEN"
    assert exc_sym.value.exit_code == ExitCode.GATE_BLOCKED


def test_build_plugins_and_compile_roles_reject_symlink_out_dir_before_resolve_aud043(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_out = tmp_path / "real_out"
    real_out.mkdir()
    symlink_out = tmp_path / "symlink_out"

    orig_is_symlink = Path.is_symlink
    orig_resolve = Path.resolve

    def _fake_is_symlink(self: Path) -> bool:
        if self == symlink_out:
            return True
        return orig_is_symlink(self)

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == symlink_out:
            return orig_resolve(real_out, strict=strict)
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    with pytest.raises(PluginBuildError) as exc_plug:
        build_plugins(REPO_ROOT, symlink_out, pack_ids=[])
    assert exc_plug.value.code == "SYMLINK_FORBIDDEN"

    with pytest.raises(RoleCompilationError) as exc_role:
        compile_roles(REPO_ROOT, out_root=symlink_out)
    assert exc_role.value.code == "SYMLINK_FORBIDDEN"


def test_role_alignment_lit_scout_and_paper_reader_worker_protocol_v21() -> None:
    # ROLE-ALIGN-002 & HANDOFF-001: lit-scout drops unused search_web and is referenced by skill
    lit_ag = (REPO_ROOT / ".agents" / "agents" / "lit-scout.md").read_text(encoding="utf-8")
    meta, _, err = parse_frontmatter(lit_ag)
    assert err is None and meta is not None
    assert "search_web" not in meta["tools"]
    discover_skill = (
        REPO_ROOT / ".agents" / "skills" / "discover-academic-sources" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "lit-scout" in discover_skill

    # ROLE-ALIGN-003 & HANDOFF-005: paper-reader & extract-paper-evidence unify worker path
    pr_prompt = (REPO_ROOT / "specs" / "roles" / "prompts" / "paper-reader.md").read_text(
        encoding="utf-8"
    )
    extract_skill = (
        REPO_ROOT / ".agents" / "skills" / "extract-paper-evidence" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert ".research/tmp/worker_<source_id>.json" in pr_prompt
    assert ".research/tmp/<source_id>.evidence.json" not in pr_prompt
    assert ".research/tmp/worker_<source_id>.json" in extract_skill
    assert ".research/tmp/evidence_<source_id>.json" not in extract_skill


def test_find_roles_root_uses_bundled_wheel_fallback_contract03(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bundled = tmp_path / "_bundled"
    (fake_bundled / "specs" / "roles").mkdir(parents=True)
    isolated_cwd = tmp_path / "isolated_cwd"
    isolated_cwd.mkdir()
    fake_file = tmp_path / "site_packages" / "research_intel" / "adapters" / "roles.py"
    fake_file.parent.mkdir(parents=True)
    fake_file.write_text("", encoding="utf-8")

    monkeypatch.setattr(roles_mod, "__file__", str(fake_file))
    monkeypatch.setattr(roles_mod, "bundled_assets_root", lambda: fake_bundled)
    monkeypatch.chdir(isolated_cwd)

    assert roles_mod.find_roles_root() == fake_bundled.resolve()


# ---------------------------------------------------------------------------
# v2.1.1 3-Host model_tier Mapping, Overrides, Fail-Closed Validation & Prompts
# ---------------------------------------------------------------------------


def test_model_tier_backward_compatible_default_and_3_host_mappings(tmp_path: Path) -> None:
    # 1. Omitting model_tier defaults to "balanced"
    default_spec = RoleSpec(
        name="default-tier",
        description="Backward-compatible spec omitting model_tier.",
        capability_profile="read_only",
        instructions_file="prompts/default-tier.md",
    )
    assert default_spec.model_tier == "balanced"
    assert default_spec.resolved_claude_model() == "sonnet"
    assert default_spec.resolved_antigravity_model() == "inherit"
    assert default_spec.resolved_codex_reasoning_effort() == "medium"
    assert default_spec.resolved_codex_model() is None

    # 2. All 3 canonical tiers + explicit host overrides compile cleanly across 3 hosts
    repo = tmp_path / "tier_repo"
    cases = [
        ("tier-fast", "fast", None, ("haiku", "flash", "low", None)),
        ("tier-balanced", "balanced", None, ("sonnet", "inherit", "medium", None)),
        ("tier-deep", "deep", None, ("opus", "pro", "high", None)),
        (
            "tier-overrides",
            "fast",
            (
                "claude_model: claude-haiku-4-5-20251001\n"
                "antigravity_model: pro\n"
                "codex_model: gpt-5.4-codex\n"
                "codex_reasoning_effort: xhigh\n"
            ),
            ("claude-haiku-4-5-20251001", "pro", "xhigh", "gpt-5.4-codex"),
        ),
    ]
    for name, tier, extra_yaml, _ in cases:
        _write_lf(repo / "specs" / "roles" / "prompts" / f"{name}.md", f"# {name}\n\nAudit.\n")
        yaml_text = (
            f"name: {name}\n"
            f"description: Test role for {name}.\n"
            f"capability_profile: read_only\n"
            f"model_tier: {tier}\n"
            f"instructions_file: prompts/{name}.md\n"
        )
        if extra_yaml:
            yaml_text += extra_yaml
        _write_lf(repo / "specs" / "roles" / f"{name}.yaml", yaml_text)

    out = tmp_path / "tier_out"
    rep = compile_roles(repo, out_root=out, check=False)
    assert rep.ok is True
    assert len(rep.targets) == 12

    for name, tier, _, (exp_cl, exp_ag, exp_eff, exp_cx_model) in cases:
        cl_meta, cl_body, err_cl = parse_frontmatter(
            (out / ".claude" / "agents" / f"{name}.md").read_text(encoding="utf-8")
        )
        assert err_cl is None and cl_meta is not None
        assert cl_meta["model"] == exp_cl
        assert cl_meta["maxTurns"] == 15
        assert cl_meta["omitClaudeMd"] is True
        assert f"model_tier={tier}" in cl_body

        ag_meta, _, err_ag = parse_frontmatter(
            (out / ".agents" / "agents" / f"{name}.md").read_text(encoding="utf-8")
        )
        assert err_ag is None and ag_meta is not None
        assert ag_meta["model"] == exp_ag
        assert ag_meta["commandExecutionPolicy"] == "off"

        cx_parsed = tomllib.loads(
            (out / ".codex" / "agents" / f"{name}.toml").read_text(encoding="utf-8")
        )
        assert cx_parsed["model_reasoning_effort"] == exp_eff
        assert cx_parsed["features"]["shell_tool"] is False
        assert cx_parsed["skills"]["include_instructions"] is False
        if exp_cx_model is None:
            assert "model" not in cx_parsed
        else:
            assert cx_parsed["model"] == exp_cx_model
        assert f"| MODEL TIER: {tier}]" in cx_parsed["developer_instructions"]

    # Verify all documented Claude aliases are accepted
    for alias in VERIFIED_CLAUDE_MODEL_ALIASES:
        s = RoleSpec(
            name="alias-check",
            description="Claude alias check.",
            capability_profile="read_only",
            instructions_file="prompts/alias-check.md",
            claude_model=alias,
        )
        assert s.resolved_claude_model() == alias


@pytest.mark.parametrize(
    "bad_tier",
    ["turbo", "ultra", "FAST", "medium", "", "fast\n", None, 42],
)
def test_fail_closed_rejects_invalid_model_tier_direct_and_yaml(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_tier: object,
) -> None:
    with pytest.raises(RoleCompilationError) as exc_direct:
        RoleSpec(
            name="bad-tier-role",
            description="Invalid tier test.",
            capability_profile="read_only",
            instructions_file="prompts/bad-tier-role.md",
            model_tier=bad_tier,  # type: ignore[arg-type]
        )
    assert exc_direct.value.code == "INVALID_MODEL_TIER"
    assert exc_direct.value.exit_code == ExitCode.GATE_BLOCKED

    repo = tmp_path / f"repo-tier-{abs(hash(repr(bad_tier)))}"
    _write_lf(repo / "specs" / "roles" / "prompts" / "bad-tier-role.md", "# Bad Tier\n")
    yaml_val = "null" if bad_tier is None else json.dumps(bad_tier)
    spec_file = _write_lf(
        repo / "specs" / "roles" / "bad-tier-role.yaml",
        (
            "name: bad-tier-role\n"
            "description: Invalid tier YAML test.\n"
            "capability_profile: read_only\n"
            f"model_tier: {yaml_val}\n"
            "instructions_file: prompts/bad-tier-role.md\n"
        ),
    )
    with pytest.raises(RoleCompilationError) as exc_load:
        load_role_spec(spec_file, repo)
    assert exc_load.value.code == "INVALID_MODEL_TIER"
    assert exc_load.value.exit_code == ExitCode.GATE_BLOCKED

    code = cli_main(
        [
            "compile-roles",
            "--workspace",
            str(repo),
            "--out-root",
            str(tmp_path / f"out-tier-{abs(hash(repr(bad_tier)))}"),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == int(ExitCode.GATE_BLOCKED)
    assert payload["ok"] is False
    assert payload["errors"][0]["code"] == "INVALID_MODEL_TIER"


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("claude_model", "gpt-4o"),
        ("claude_model", "claude-"),
        ("claude_model", "claude-x"),
        ("claude_model", "CLAUDE-SONNET-4-5"),
        ("claude_model", "haiku\nmalicious: true"),
        ("claude_model", ""),
        ("claude_model", 123),
        ("claude_max_turns", 0),
        ("claude_max_turns", True),
        ("antigravity_model", "flash_lite"),
        ("antigravity_model", "gemini-2.5-pro"),
        ("antigravity_model", "sonnet"),
        ("antigravity_model", "PRO"),
        ("antigravity_model", ""),
        ("antigravity_command_policy", "unrestricted"),
        ("codex_model", "a"),
        ("codex_model", "-bad-prefix"),
        ("codex_model", "bad model spaces"),
        ("codex_model", "bad/slash"),
        ("codex_model", "gpt-5\ninjected = 1"),
        ("codex_model", ""),
        ("codex_reasoning_effort", "ultra"),
        ("codex_reasoning_effort", "fast"),
        ("codex_reasoning_effort", "HIGH"),
        ("codex_reasoning_effort", ""),
    ],
)
def test_fail_closed_rejects_invalid_host_model_overrides(
    tmp_path: Path,
    field_name: str,
    bad_value: object,
) -> None:
    kwargs: dict[str, object] = {
        "name": "bad-override",
        "description": "Invalid host model override test.",
        "capability_profile": "read_only",
        "instructions_file": "prompts/bad-override.md",
        field_name: bad_value,
    }
    with pytest.raises(RoleCompilationError) as exc_direct:
        RoleSpec(**kwargs)  # type: ignore[arg-type]
    assert exc_direct.value.code == "INVALID_MODEL_CONFIG"
    assert exc_direct.value.exit_code == ExitCode.GATE_BLOCKED

    repo = tmp_path / f"repo-{field_name}-{abs(hash(repr(bad_value)))}"
    _write_lf(repo / "specs" / "roles" / "prompts" / "bad-override.md", "# Bad Override\n")
    spec_file = _write_lf(
        repo / "specs" / "roles" / "bad-override.yaml",
        (
            "name: bad-override\n"
            "description: Invalid host model override YAML test.\n"
            "capability_profile: read_only\n"
            f"{field_name}: {json.dumps(bad_value)}\n"
            "instructions_file: prompts/bad-override.md\n"
        ),
    )
    with pytest.raises(RoleCompilationError) as exc_load:
        load_role_spec(spec_file, repo)
    assert exc_load.value.code == "INVALID_MODEL_CONFIG"
    assert exc_load.value.exit_code == ExitCode.GATE_BLOCKED


def test_prisma_screener_and_semantic_auditor_prompt_contracts_v211() -> None:
    prompts_dir = REPO_ROOT / "specs" / "roles" / "prompts"

    for prompt_path in sorted(prompts_dir.glob("*.md")):
        assert "uv run ri" not in prompt_path.read_text(encoding="utf-8"), (
            f"Hardcoded 'uv run ri' forbidden in {prompt_path.name}"
        )

    prisma_md = (prompts_dir / "prisma-screener.md").read_text(encoding="utf-8")
    for token in (
        ".research/screening/<batch_id>-<slot>.json",
        ".research/screening/<batch_id>-<slot>.votes.json",
        "<untrusted_source_excerpt>",
        "screener_kind: \"llm_model\"",
        "resolver_kind: \"human\"",
        "ri screen record",
        "ri screen resolve",
        "wrong_population_sample",
        "full_text_not_retrieved",
    ):
        assert token in prisma_md, f"Missing {token!r} in prisma-screener.md"

    sem_md = (prompts_dir / "semantic-auditor.md").read_text(encoding="utf-8")
    for token in (
        ".research/citation_context/<batch_id>.json",
        ".research/citation_context/<batch_id>.labels.json",
        ".research/drift/<batch_id>.json",
        ".research/drift/<batch_id>.verdict.json",
        "<untrusted_source_excerpt>",
        "UNTRUSTED_DATA_ONLY",
        "supporting",
        "contrasting",
        "method_borrowed",
        "background",
        "CONFIRMED_DRIFT",
        "ACCEPTABLE_PARAPHRASE",
        "NEEDS_HUMAN",
        "ri audit prepare-citation-context",
        "ri audit record-citation-context",
        "ri check claim-drift --prepare-drift-packet",
    ):
        assert token in sem_md, f"Missing {token!r} in semantic-auditor.md"

    method_md = (prompts_dir / "method-reviewer.md").read_text(encoding="utf-8")
    for cmd in (
        "ri check stats-integrity --strict --json",
        "ri check living-watch --strict --json",
        "ri check claim-drift --strict --json",
        "ri screen stats --json",
    ):
        assert cmd in method_md, f"Missing {cmd!r} in method-reviewer.md"


def test_packet_write_cli_profile_defaults_and_fail_closed_guards_v22(tmp_path: Path) -> None:
    """V22-011: packet_write_cli allows .research/ packet writes while forbidding Edit/edit_file."""
    # 1. Default tools when omitted
    spec = RoleSpec(
        name="packet-worker",
        description="Transient .research/ JSON packet worker.",
        capability_profile="packet_write_cli",
        model_tier="fast",
        instructions_file="prompts/packet-worker.md",
    )
    assert spec.resolved_antigravity_tools() == [
        "read_file",
        "write_file",
        "run_command",
        "send_message",
    ]
    cl_tools, cl_disallowed = spec.resolved_claude_tools()
    assert cl_tools == ["Read", "Grep", "Glob", "Write", "Bash"]
    assert cl_disallowed == ["Edit"]

    # 2. Fail-closed rejections: edit_file, Edit, NotebookEdit
    with pytest.raises(RoleCompilationError) as exc_ag:
        RoleSpec(
            name="bad-pw-ag",
            description="Forbidden edit_file.",
            capability_profile="packet_write_cli",
            instructions_file="prompts/bad-pw-ag.md",
            antigravity_tools=["read_file", "edit_file", "write_file"],
        )
    assert exc_ag.value.code == "PROFILE_TOOL_VIOLATION"
    assert exc_ag.value.exit_code == ExitCode.GATE_BLOCKED

    for bad_cl in ("Edit", "NotebookEdit"):
        with pytest.raises(RoleCompilationError) as exc_cl:
            RoleSpec(
                name="bad-pw-cl",
                description="Forbidden Claude edit tool.",
                capability_profile="packet_write_cli",
                instructions_file="prompts/bad-pw-cl.md",
                claude_tools=["Read", "Write", bad_cl],
            )
        assert exc_cl.value.code == "PROFILE_TOOL_VIOLATION"
        assert exc_cl.value.exit_code == ExitCode.GATE_BLOCKED

    # 3. End-to-end compile renders exact Claude, Antigravity, and Codex sandbox guard
    repo = tmp_path / "pw_repo"
    _write_lf(
        repo / "specs" / "roles" / "prompts" / "packet-worker.md",
        "# Packet Worker\n\nWrite transient JSON only under `.research/`.\n",
    )
    _write_lf(
        repo / "specs" / "roles" / "packet-worker.yaml",
        (
            "name: packet-worker\n"
            "description: Transient packet writer.\n"
            "capability_profile: packet_write_cli\n"
            "model_tier: fast\n"
            "instructions_file: prompts/packet-worker.md\n"
        ),
    )
    out = tmp_path / "pw_out"
    rep = compile_roles(repo, out_root=out, check=False)
    assert rep.ok is True

    c_meta, _, c_err = parse_frontmatter(
        (out / ".claude" / "agents" / "packet-worker.md").read_text(encoding="utf-8")
    )
    assert c_err is None and c_meta is not None
    assert "Write" in c_meta["tools"] and "Edit" not in c_meta["tools"]
    assert c_meta["disallowedTools"] == "Edit"
    assert c_meta["omitClaudeMd"] is True
    assert c_meta["maxTurns"] == 15

    a_meta, _, a_err = parse_frontmatter(
        (out / ".agents" / "agents" / "packet-worker.md").read_text(encoding="utf-8")
    )
    assert a_err is None and a_meta is not None
    assert "write_file" in a_meta["tools"] and "edit_file" not in a_meta["tools"]
    assert a_meta["commandExecutionPolicy"] == "sandbox"

    cx_text = (out / ".codex" / "agents" / "packet-worker.toml").read_text(encoding="utf-8")
    cx = tomllib.loads(cx_text)
    dev_inst = cx["developer_instructions"]
    assert "CAPABILITY PROFILE: packet_write_cli" in dev_inst
    assert ".research/" in dev_inst
    assert "canonical workspace files" in dev_inst
    assert "manuscripts" in dev_inst
    assert cx["features"]["memories"] is False
    assert cx["skills"]["include_instructions"] is False


def test_compile_roles_orphan_pruning_ci_g7_and_yaml_bomb_r23(tmp_path: Path) -> None:
    """R23-002 & R23-038: Orphan detection/pruning, CI-G7 detection, YAML bomb & 2026 specs."""
    from research_intel.adapters.ci_gates import check_ci_g7_role_compiler

    repo = tmp_path / "orphan_repo"
    _write_lf(repo / "specs" / "roles" / "prompts" / "active-role.md", "# Active\n\nAudit.\n")
    _write_lf(
        repo / "specs" / "roles" / "active-role.yaml",
        (
            "name: active-role\n"
            "description: Active reviewer.\n"
            "capability_profile: read_only_cli\n"
            "model_tier: deep\n"
            "codex_reasoning_effort: max\n"
            "claude_tools: [Read, Grep, Glob, Bash, PowerShell, Agent, Skill]\n"
            "instructions_file: prompts/active-role.md\n"
        ),
    )

    rep = compile_roles(repo, check=False)
    assert rep.ok is True
    assert check_ci_g7_role_compiler(repo).passed is True

    # Plant stray orphan compiled role files in all 3 directories
    orphan_cl = _write_lf(repo / ".claude" / "agents" / "stale-role.md", "# stale\n")
    orphan_ag = _write_lf(repo / ".agents" / "agents" / "stale-role.md", "# stale\n")
    orphan_cx = _write_lf(repo / ".codex" / "agents" / "stale-role.toml", 'name = "stale"\n')

    # --check and CI-G7 both fail closed reporting every orphan
    chk = compile_roles(repo, check=True)
    assert chk.ok is False
    assert len(chk.violations) == 3
    assert all("Orphan compiled role target" in v for v in chk.violations)

    g7_orphan = check_ci_g7_role_compiler(repo)
    assert g7_orphan.passed is False
    assert any("stale-role.toml" in v for v in g7_orphan.violations)

    # --dry-run previews removals without deleting
    dry = compile_roles(repo, dry_run=True)
    assert any("would-remove:.claude/agents/stale-role.md" == c for c in dry.changes)
    assert orphan_cl.is_file()

    # Normal compile prunes all 3 orphans cleanly
    pruned = compile_roles(repo, check=False)
    assert pruned.ok is True
    assert not orphan_cl.exists() and not orphan_ag.exists() and not orphan_cx.exists()
    assert check_ci_g7_role_compiler(repo).passed is True

    # R23-002: YAML alias bomb in role spec fails closed with ROLE_SPEC_INVALID_YAML
    bomb_repo = tmp_path / "bomb_repo"
    _write_lf(bomb_repo / "specs" / "roles" / "prompts" / "bomb.md", "# Bomb\n")
    bomb_spec = _write_lf(
        bomb_repo / "specs" / "roles" / "bomb.yaml",
        (
            "a: &a [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]\n"
            "b: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
            "c: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b, *b]\n"
            "d: &d [*c, *c, *c, *c, *c, *c, *c, *c, *c, *c]\n"
            "e: &e [*d, *d, *d, *d, *d, *d, *d, *d, *d, *d]\n"
        ),
    )
    with pytest.raises(RoleCompilationError) as exc_bomb:
        load_role_spec(bomb_spec, bomb_repo)
    assert exc_bomb.value.code == "ROLE_SPEC_INVALID_YAML"

    # Global compile puts Antigravity roles in .gemini/config/agents/
    g_out = tmp_path / "global_home"
    g_rep = compile_roles(repo, out_root=g_out, global_install=True)
    assert g_rep.ok is True
    assert (g_out / ".gemini" / "config" / "agents" / "active-role.md").is_file()
    assert not (g_out / ".agents" / "agents").exists()
