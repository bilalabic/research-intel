"""Deterministic CI portability & grammar gates (CI-G1..CI-G9) for 3-host compatibility.

These repository/adapter portability gates are distinct from the 5 non-linear scientific
Capability Gates (CG1..CG5) evaluated per research workspace.
"""

from __future__ import annotations

import argparse
import filecmp
import json
import os
import re
import subprocess
import tomllib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

# Strict 5-field portable Agent Skills frontmatter intersection (ADR-005).
ALLOWED_FRONTMATTER_KEYS: frozenset[str] = frozenset(
    {"name", "description", "license", "compatibility", "metadata"}
)
REQUIRED_FRONTMATTER_KEYS: frozenset[str] = frozenset({"name", "description"})

# Size budgets (ADR-004, ADR-005).
AGENTS_MAX_LINES: int = 200
AGENTS_MAX_BYTES: int = 16_384
SKILL_MAX_LINES: int = 500
SKILL_MAX_BYTES: int = 24_000
CLAUDE_MAX_LINES: int = 15

# Canonical v2.0 Phase 2 consolidated lifecycle skills (9 Core + 7 Pack across 5 packs = 16).
CANONICAL_CORE_SKILLS: tuple[str, ...] = (
    "init-research-workspace",
    "design-research-study",
    "discover-academic-sources",
    "verify-academic-sources",
    "extract-paper-evidence",
    "synthesize-literature-claims",
    "analyze-and-visualize-data",
    "write-and-publish-manuscript",
    "audit-and-review-research",
)

CANONICAL_PACK_SKILLS: dict[str, tuple[str, ...]] = {
    "tubitak-2209a": (
        "tubitak-2209a-prepare-proposal",
        "tubitak-2209a-prepare-final-report",
        "tubitak-2209a-sync-call-rules",
    ),
    "literature-review": ("literature-review-run-prisma",),
    "journal-article": ("journal-article-prepare-manuscript",),
    "thesis": ("thesis-prepare-dissertation",),
    "grant-proposal": ("grant-proposal-prepare-application",),
}

# MIT/Apache/BSD dependency & zero-framework hygiene blocklist (CI-G8, ADR-011).
FORBIDDEN_DEPENDENCIES: frozenset[str] = frozenset(
    {
        "pymupdf",
        "fitz",
        "mineru",
        "magic-pdf",
        "marker-pdf",
        "langgraph",
        "crewai",
        "langchain",
        "autogen",
        "pyautogen",
    }
)

# Optional-only heavy/version-gated dependencies banned in core [project].dependencies (CI-G8).
OPTIONAL_ONLY_PARSE_DEPENDENCIES: frozenset[str] = frozenset({"docling"})
OPTIONAL_ONLY_BATCH_DEPENDENCIES: frozenset[str] = frozenset({"prefect"})

# Verified Antigravity native tool allowlist for Phase 2 role compiler (ADR-007 / CI-G7).
ANTIGRAVITY_ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "edit_file",
        "write_file",
        "run_command",
        "manage_task",
        "search_web",
        "send_message",
    }
)

KEBAB_SKILL_RE: re.Pattern[str] = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")
REF_MD_RE: re.Pattern[str] = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*\.md$")
_FRONTMATTER_RE: re.Pattern[str] = re.compile(
    r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL
)
_DEP_NAME_RE: re.Pattern[str] = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_PY_LT_314_MARKER_RE: re.Pattern[str] = re.compile(r"""python_version\s*<\s*['"]3\.14['"]""")
_MARKER_OR_RE: re.Pattern[str] = re.compile(r"\bor\b")
_WILDCARD_OR_REGEX_RE: re.Pattern[str] = re.compile(r"(\*|\?|\.\*|\.\+|\[.*\]|\^|\$)")

_FORBIDDEN_BODY_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "SHELL_MACRO",
        re.compile(r"!\x60[^\x60]+\x60"),
        "Forbidden Claude Code shell-injection macro (!`cmd`) detected.",
    ),
    (
        "CLAUDE_ENV_MACRO",
        re.compile(r"\$\{CLAUDE_[A-Za-z0-9_]*\}"),
        "Forbidden Claude-specific variable macro (${CLAUDE_*}) detected.",
    ),
    (
        "CLAUDE_BASH_TOOL",
        re.compile(r"\bBash\("),
        "Forbidden Claude-specific tool syntax (Bash(...)) detected.",
    ),
    (
        "RAW_CURL",
        re.compile(r"\bcurl\s+-[A-Za-z]*s\b"),
        "Forbidden raw 'curl -s' command detected; use deterministic 'ri' CLI instead.",
    ),
)

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".research",
        "dist",
        "build",
    }
)

_LF_TEXT_EXTS: frozenset[str] = frozenset(
    {
        ".py",
        ".md",
        ".json",
        ".jsonl",
        ".yaml",
        ".yml",
        ".toml",
        ".txt",
        ".cfg",
        ".ini",
        ".sh",
    }
)

_LF_TEXT_NAMES: frozenset[str] = frozenset(
    {
        ".gitattributes",
        ".gitignore",
        "LICENSE",
    }
)


@dataclass(frozen=True)
class CiGateResult:
    """Result of evaluating a single CI portability/grammar gate (CI-G1..CI-G9)."""

    gate_id: str
    name: str
    passed: bool
    status: str = "passed"
    violations: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "name": self.name,
            "passed": self.passed,
            "status": self.status,
            "violations": list(self.violations),
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class CiSuiteResult:
    """Aggregated evaluation result across CI-G1..CI-G9."""

    ok: bool
    gates: dict[str, CiGateResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "passed_count": sum(1 for g in self.gates.values() if g.passed),
            "total_gates": len(self.gates),
            "gates": {gid: gate.to_dict() for gid, gate in self.gates.items()},
        }

    def all_violations(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for gid, gate in self.gates.items():
            for violation in gate.violations:
                out.append((gid, violation))
        return out


def parse_frontmatter(text: str) -> tuple[dict[str, Any] | None, str, str | None]:
    """Parse YAML frontmatter from a Markdown document.

    Returns ``(metadata_dict, body_text, error_message)``.
    """
    from research_intel.core.io_utils import safe_load_yaml

    match = _FRONTMATTER_RE.match(text)
    if match is None:
        return None, text, "Missing or unclosed YAML frontmatter delimited by '---'."
    raw_yaml = match.group(1)
    body = text[match.end() :]
    try:
        loaded = safe_load_yaml(raw_yaml)
    except (yaml.YAMLError, ValueError) as exc:
        return None, body, f"Invalid YAML frontmatter: {exc}"
    if not isinstance(loaded, dict):
        return None, body, "YAML frontmatter must parse to a key-value mapping."
    return loaded, body, None


def _rel_files(root: Path) -> set[Path]:
    if not root.is_dir():
        return set()
    files: set[Path] = set()
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        for fname in filenames:
            files.add((dp / fname).relative_to(root))
    return files


def _rel_dirs(root: Path) -> set[Path]:
    if not root.is_dir():
        return set()
    dirs: set[Path] = set()
    for dirpath, dirnames, _filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        for dname in dirnames:
            dirs.add((dp / dname).relative_to(root))
    return dirs


def _compare_trees(src: Path, dst: Path, *, label_src: str, label_dst: str) -> list[str]:
    violations: list[str] = []
    if not src.is_dir():
        return [f"Source skills directory missing: {label_src}"]
    if not dst.is_dir():
        return [f"Mirror skills directory missing: {label_dst}"]

    src_files = _rel_files(src)
    dst_files = _rel_files(dst)
    for rel in sorted(src_files - dst_files):
        violations.append(f"Missing in {label_dst}: {rel.as_posix()}")
    for rel in sorted(dst_files - src_files):
        violations.append(f"Extra/orphan file in {label_dst}: {rel.as_posix()}")
    for rel in sorted(src_files & dst_files):
        src_p = src / rel
        dst_p = dst / rel
        if src_p.is_symlink() or dst_p.is_symlink():
            violations.append(f"Symlink detected during mirror comparison: {rel.as_posix()}")
            continue
        if not filecmp.cmp(src_p, dst_p, shallow=False):
            violations.append(f"Byte drift between {label_src} and {label_dst}: {rel.as_posix()}")

    src_dirs = _rel_dirs(src)
    dst_dirs = _rel_dirs(dst)
    for rel in sorted(dst_dirs - src_dirs):
        violations.append(f"Extra/orphan directory in {label_dst}: {rel.as_posix()}")
    return violations


def check_ci_g1_mirror_parity(
    agents_skills_dir: Path,
    claude_skills_dir: Path,
    *,
    repo_root: Path | None = None,
    pack_ids: Sequence[str] | None = None,
) -> CiGateResult:
    """CI-G1: Byte-for-byte physical parity between .agents/skills/ and .claude/skills/."""
    violations = _compare_trees(
        agents_skills_dir,
        claude_skills_dir,
        label_src=".agents/skills",
        label_dst=".claude/skills",
    )

    # Also verify canonical packs/<pack_id>/skills/<name>/ matches materialized .agents/skills/.
    checked_pack_skills: list[str] = []
    if repo_root is not None and (repo_root / "packs").is_dir():
        packs_dir = repo_root / "packs"
        selected = set(pack_ids) if pack_ids is not None else None
        for pack_dir in sorted(p for p in packs_dir.iterdir() if p.is_dir()):
            if selected is not None and pack_dir.name not in selected:
                continue
            pack_skills_dir = pack_dir / "skills"
            if not pack_skills_dir.is_dir():
                continue
            for skill_dir in sorted(p for p in pack_skills_dir.iterdir() if p.is_dir()):
                checked_pack_skills.append(skill_dir.name)
                mat_dir = agents_skills_dir / skill_dir.name
                if not mat_dir.is_dir():
                    violations.append(
                        f"Pack skill 'packs/{pack_dir.name}/skills/{skill_dir.name}' "
                        f"is not materialized in .agents/skills/{skill_dir.name}."
                    )
                    continue
                violations.extend(
                    _compare_trees(
                        skill_dir,
                        mat_dir,
                        label_src=f"packs/{pack_dir.name}/skills/{skill_dir.name}",
                        label_dst=f".agents/skills/{skill_dir.name}",
                    )
                )

    passed = len(violations) == 0
    return CiGateResult(
        gate_id="CI-G1",
        name="Physical Mirror Parity",
        passed=passed,
        status="passed" if passed else "failed",
        violations=violations,
        details={
            "agents_files": len(_rel_files(agents_skills_dir)),
            "claude_files": len(_rel_files(claude_skills_dir)),
            "checked_pack_skills": checked_pack_skills,
        },
    )


def check_ci_g2_zero_symlinks(
    root: Path,
    *,
    extra_dirs: Sequence[Path] | None = None,
) -> CiGateResult:
    """CI-G2: Zero symlinks in filesystem tree and Git index (mode 120000 == 0)."""
    violations: list[str] = []
    scan_roots: list[Path] = [root]
    if extra_dirs:
        scan_roots.extend(extra_dirs)

    checked_paths = 0
    seen_roots: set[Path] = set()
    for base in scan_roots:
        if base.is_symlink():
            violations.append(f"Symlink directory detected: {base}")
            continue
        resolved = base.resolve()
        if resolved in seen_roots or not resolved.exists():
            continue
        seen_roots.add(resolved)
        for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False):
            dp = Path(dirpath)
            pruned: list[str] = []
            for dname in dirnames:
                if dname in _SKIP_DIRS:
                    continue
                candidate = dp / dname
                checked_paths += 1
                if candidate.is_symlink():
                    rel = candidate.relative_to(resolved).as_posix()
                    violations.append(f"Symlink directory forbidden: {rel}")
                else:
                    pruned.append(dname)
            dirnames[:] = pruned
            for fname in filenames:
                candidate = dp / fname
                checked_paths += 1
                if candidate.is_symlink():
                    rel = candidate.relative_to(resolved).as_posix()
                    violations.append(f"Symlink file forbidden: {rel}")

    git_checked = False
    if (root / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "ls-files", "-s"],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                git_checked = True
                for line in proc.stdout.splitlines():
                    if line.startswith("120000 "):
                        violations.append(f"Git index symlink (mode 120000) forbidden: {line}")
        except (OSError, subprocess.SubprocessError):
            git_checked = False

    passed = len(violations) == 0
    return CiGateResult(
        gate_id="CI-G2",
        name="Zero Symlinks",
        passed=passed,
        status="passed" if passed else "failed",
        violations=violations,
        details={"checked_paths": checked_paths, "git_index_checked": git_checked},
    )


def _iter_skill_dirs(
    skills_dirs: Iterable[Path],
    only_skill_names: frozenset[str] | set[str] | None = None,
) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for base in skills_dirs:
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if entry.is_dir():
                if only_skill_names is not None and entry.name not in only_skill_names:
                    continue
                resolved = entry.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(entry)
    return found


def check_ci_g3_frontmatter_and_macros(
    skills_dirs: Sequence[Path],
    *,
    only_skill_names: frozenset[str] | set[str] | None = None,
) -> CiGateResult:
    """CI-G3: Strict 5-field frontmatter, name == folder_name, and zero forbidden macros."""
    violations: list[str] = []
    skill_dirs = _iter_skill_dirs(skills_dirs, only_skill_names=only_skill_names)
    checked_skills = 0

    if not skill_dirs:
        violations.append("No skill directories found to validate for CI-G3.")

    for skill_dir in skill_dirs:
        checked_skills += 1
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            violations.append(f"{skill_dir.name}: missing SKILL.md")
            continue
        try:
            text = skill_md.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            violations.append(f"{skill_dir.name}/SKILL.md: invalid UTF-8 ({exc})")
            continue

        meta, _body, err = parse_frontmatter(text)
        if err is not None or meta is None:
            violations.append(f"{skill_dir.name}/SKILL.md: {err}")
        else:
            keys = set(meta.keys())
            missing = REQUIRED_FRONTMATTER_KEYS - keys
            for mkey in sorted(missing):
                violations.append(
                    f"{skill_dir.name}/SKILL.md: missing required frontmatter key '{mkey}'."
                )
            disallowed = keys - ALLOWED_FRONTMATTER_KEYS
            for dkey in sorted(disallowed):
                val_hint = f" (value={meta[dkey]!r})" if dkey == "context" else ""
                violations.append(
                    f"{skill_dir.name}/SKILL.md: forbidden frontmatter key '{dkey}'{val_hint}; "
                    f"only {sorted(ALLOWED_FRONTMATTER_KEYS)} are allowed."
                )
            name_val = meta.get("name")
            if not isinstance(name_val, str) or not name_val.strip():
                violations.append(f"{skill_dir.name}/SKILL.md: 'name' must be a non-empty string.")
            elif name_val.strip() != skill_dir.name:
                violations.append(
                    f"{skill_dir.name}/SKILL.md: frontmatter name '{name_val}' "
                    f"does not match folder name '{skill_dir.name}'."
                )
            desc_val = meta.get("description")
            if not isinstance(desc_val, str) or not desc_val.strip():
                violations.append(
                    f"{skill_dir.name}/SKILL.md: 'description' must be a non-empty string."
                )

        # Scan SKILL.md and any references/*.md for forbidden host-specific macros/commands.
        md_files = [skill_md]
        refs_dir = skill_dir / "references"
        if refs_dir.is_dir():
            md_files.extend(sorted(p for p in refs_dir.rglob("*.md") if p.is_file()))

        for md_path in md_files:
            rel_label = md_path.relative_to(skill_dir.parent).as_posix()
            try:
                content = md_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for _code, pattern, message in _FORBIDDEN_BODY_PATTERNS:
                if pattern.search(content):
                    violations.append(f"{rel_label}: {message}")

    passed = len(violations) == 0
    return CiGateResult(
        gate_id="CI-G3",
        name="5-Field Frontmatter & Macro Lint",
        passed=passed,
        status="passed" if passed else "failed",
        violations=violations,
        details={"checked_skills": checked_skills},
    )


def _check_manifest_wildcards(repo_root: Path) -> list[str]:
    """AGY-07: Reject wildcard or regex filters in skills.json / plugins.json manifests."""
    violations: list[str] = []
    candidates = [
        repo_root / "skills.json",
        repo_root / "plugins.json",
        repo_root / ".agents" / "skills.json",
        repo_root / ".agents" / "plugins.json",
        repo_root / ".claude" / "skills.json",
        repo_root / ".claude" / "plugins.json",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        rel = path.relative_to(repo_root).as_posix()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            violations.append(f"{rel}: unreadable manifest JSON ({exc})")
            continue
        if not isinstance(payload, dict):
            continue
        for key in ("include", "exclude", "patterns", "filters", "skills"):
            val = payload.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str) and _WILDCARD_OR_REGEX_RE.search(item):
                        violations.append(
                            f"{rel}: wildcard/regex filter {item!r} in '{key}' is forbidden "
                            "(AGY-07 portability rule)."
                        )
    return violations


def check_ci_g4_flat_structure_and_naming(
    agents_skills_dir: Path,
    *,
    repo_root: Path | None = None,
    only_skill_names: frozenset[str] | set[str] | None = None,
) -> CiGateResult:
    """CI-G4: 1-level flat depth, verb-noun kebab-case naming, and zero wildcard manifests."""
    violations: list[str] = []
    discovered: list[str] = []

    if not agents_skills_dir.is_dir():
        violations.append(f"Skills directory not found: {agents_skills_dir}")
    else:
        for entry in sorted(agents_skills_dir.iterdir()):
            if only_skill_names is not None:
                if not entry.is_dir() or entry.name not in only_skill_names:
                    continue
            if not entry.is_dir():
                violations.append(
                    f".agents/skills/{entry.name}: stray top-level file; "
                    "only 1-level skill directories are allowed."
                )
                continue
            skill_name = entry.name
            discovered.append(skill_name)
            if len(skill_name) > 64 or not KEBAB_SKILL_RE.match(skill_name):
                violations.append(
                    f".agents/skills/{skill_name}: invalid skill name; must be verb-noun "
                    "kebab-case (^[a-z0-9]+(?:-[a-z0-9]+)+$, <=64 chars)."
                )
            if not (entry / "SKILL.md").is_file():
                violations.append(f".agents/skills/{skill_name}: missing SKILL.md.")

            for child in sorted(entry.iterdir()):
                if child.name == "SKILL.md" and child.is_file():
                    continue
                if child.name == "references" and child.is_dir():
                    for ref_child in sorted(child.iterdir()):
                        if ref_child.is_dir():
                            violations.append(
                                f".agents/skills/{skill_name}/references/{ref_child.name}: "
                                "nested subdirectories inside references/ are forbidden "
                                "(max depth 1)."
                            )
                        elif not REF_MD_RE.match(ref_child.name):
                            violations.append(
                                f".agents/skills/{skill_name}/references/{ref_child.name}: "
                                "reference files must be kebab-case .md files."
                            )
                    continue
                if child.is_dir():
                    violations.append(
                        f".agents/skills/{skill_name}/{child.name}: nested subdirectory "
                        "forbidden under 1-level flat skill layout."
                    )
                else:
                    violations.append(
                        f".agents/skills/{skill_name}/{child.name}: unexpected file; "
                        "place progressive disclosure docs under references/*.md."
                    )

        if not discovered:
            violations.append("No skill directories found in .agents/skills/.")

    if repo_root is not None:
        violations.extend(_check_manifest_wildcards(repo_root))

    passed = len(violations) == 0
    return CiGateResult(
        gate_id="CI-G4",
        name="1-Level Flat Depth & Kebab-Case Naming",
        passed=passed,
        status="passed" if passed else "failed",
        violations=violations,
        details={"skill_count": len(discovered), "skills": discovered},
    )


def check_ci_g5_size_budgets(
    repo_root: Path | None,
    skills_dirs: Sequence[Path],
    *,
    only_skill_names: frozenset[str] | set[str] | None = None,
) -> CiGateResult:
    """CI-G5: AGENTS.md <= 200 lines & <= 16,384 bytes; SKILL.md <= 500 lines & <= 24,000 bytes."""
    violations: list[str] = []
    agents_stats: dict[str, int] | None = None

    if repo_root is not None:
        agents_md = repo_root / "AGENTS.md"
        if not agents_md.is_file():
            violations.append("AGENTS.md is missing at repository/workspace root.")
        else:
            raw = agents_md.read_bytes()
            text = raw.decode("utf-8", errors="replace")
            line_count = len(text.splitlines())
            byte_count = len(raw)
            agents_stats = {"lines": line_count, "bytes": byte_count}
            if line_count > AGENTS_MAX_LINES:
                violations.append(
                    f"AGENTS.md exceeds line budget: {line_count} > {AGENTS_MAX_LINES} lines."
                )
            if byte_count > AGENTS_MAX_BYTES:
                violations.append(
                    f"AGENTS.md exceeds byte budget: {byte_count} > {AGENTS_MAX_BYTES} bytes."
                )

    skill_stats: dict[str, dict[str, int]] = {}
    for skill_dir in _iter_skill_dirs(skills_dirs, only_skill_names=only_skill_names):
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            continue
        raw = skill_md.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        line_count = len(text.splitlines())
        byte_count = len(raw)
        skill_stats[skill_dir.name] = {"lines": line_count, "bytes": byte_count}
        if line_count > SKILL_MAX_LINES:
            violations.append(
                f"{skill_dir.name}/SKILL.md exceeds line budget: "
                f"{line_count} > {SKILL_MAX_LINES} lines."
            )
        if byte_count > SKILL_MAX_BYTES:
            violations.append(
                f"{skill_dir.name}/SKILL.md exceeds byte budget: "
                f"{byte_count} > {SKILL_MAX_BYTES} bytes."
            )

    passed = len(violations) == 0
    return CiGateResult(
        gate_id="CI-G5",
        name="Size Budgets",
        passed=passed,
        status="passed" if passed else "failed",
        violations=violations,
        details={"agents_md": agents_stats, "skills_checked": len(skill_stats)},
    )


def check_ci_g6_claude_bridge(repo_root: Path) -> CiGateResult:
    """CI-G6: CLAUDE.md exists, is not a symlink, contains @AGENTS.md, and is <= 15 lines."""
    violations: list[str] = []
    claude_md = repo_root / "CLAUDE.md"
    line_count = 0
    has_import = False

    if not claude_md.exists():
        violations.append("CLAUDE.md is missing at repository/workspace root.")
    elif claude_md.is_symlink():
        violations.append("CLAUDE.md must be a physical file, never a symlink.")
    else:
        raw = claude_md.read_text(encoding="utf-8", errors="replace")
        lines = raw.splitlines()
        line_count = len(lines)
        has_import = any(line.strip() == "@AGENTS.md" for line in lines)
        if not has_import:
            violations.append("CLAUDE.md must contain '@AGENTS.md' import directive.")
        if line_count > CLAUDE_MAX_LINES:
            violations.append(
                f"CLAUDE.md exceeds line budget: {line_count} > {CLAUDE_MAX_LINES} lines."
            )

    passed = len(violations) == 0
    return CiGateResult(
        gate_id="CI-G6",
        name="Claude Bridge Verification",
        passed=passed,
        status="passed" if passed else "failed",
        violations=violations,
        details={"lines": line_count, "has_agents_import": has_import},
    )


def check_ci_g7_role_compiler(repo_root: Path) -> CiGateResult:
    """CI-G7: Phase 2 3-target role compiler freshness and tool-allowlist verification (ADR-007)."""
    from research_intel.adapters.roles import RoleCompilationError, compile_roles

    roles_dir = repo_root / "specs" / "roles"
    if not roles_dir.exists() and not roles_dir.is_symlink():
        return CiGateResult(
            gate_id="CI-G7",
            name="Role Compiler & Tool Allowlist (Phase 2)",
            passed=True,
            status="not_enabled_in_phase_1",
            violations=[],
            details={
                "phase": 1,
                "roles_enabled": False,
                "role_count": 0,
                "message": "No specs/roles/*.yaml role specs present (clean pass).",
            },
        )

    role_files: list[Path] = []
    if roles_dir.is_dir() and not roles_dir.is_symlink():
        role_files = sorted(
            p
            for p in roles_dir.iterdir()
            if p.suffix.lower() in {".yaml", ".yml"} and (p.is_file() or p.is_symlink())
        )
        if not role_files:
            return CiGateResult(
                gate_id="CI-G7",
                name="Role Compiler & Tool Allowlist (Phase 2)",
                passed=True,
                status="not_enabled_in_phase_1",
                violations=[],
                details={
                    "phase": 1,
                    "roles_enabled": False,
                    "role_count": 0,
                    "message": "No specs/roles/*.yaml role specs present (clean pass).",
                },
            )

    try:
        report = compile_roles(repo_root, check=True)
    except RoleCompilationError as exc:
        return CiGateResult(
            gate_id="CI-G7",
            name="Role Compiler & Tool Allowlist (Phase 2)",
            passed=False,
            status="failed",
            violations=[f"[{exc.code}] {exc}"],
            details={
                "phase": 2,
                "roles_enabled": True,
                "role_count": len(role_files),
                "error_code": exc.code,
                **exc.details,
            },
        )

    passed = report.ok
    return CiGateResult(
        gate_id="CI-G7",
        name="Role Compiler & Tool Allowlist (Phase 2)",
        passed=passed,
        status="passed" if passed else "failed",
        violations=list(report.violations),
        details={
            "phase": 2,
            "roles_enabled": True,
            "role_count": len(report.roles),
            "roles": list(report.roles),
            "targets_count": len(report.targets),
            "manifest_sha256": report.manifest_sha256,
        },
    )


def _extract_dep_name(spec: str) -> str | None:
    match = _DEP_NAME_RE.match(spec)
    if match is None:
        return None
    return match.group(1).lower().replace("_", "-")


def _has_python_lt_314_marker(spec: str) -> bool:
    if ";" not in spec:
        return False
    marker = spec.split(";", 1)[1].strip()
    if not marker or _MARKER_OR_RE.search(marker):
        return False
    return _PY_LT_314_MARKER_RE.search(marker) is not None


def _check_pyproject_licenses(pyproject_path: Path) -> tuple[list[str], int]:
    violations: list[str] = []
    checked_deps = 0
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [f"pyproject.toml: parse error ({exc})"], 0

    project = data.get("project", {})
    if isinstance(project, dict):
        lic = project.get("license")
        lic_text = ""
        if isinstance(lic, str):
            lic_text = lic
        elif isinstance(lic, dict) and isinstance(lic.get("text"), str):
            lic_text = lic["text"]
        if lic_text and ("gpl" in lic_text.lower()):
            violations.append(
                f"pyproject.toml: non-permissive project license {lic_text!r} "
                "(MIT/Apache/BSD required)."
            )

    dep_lists: list[tuple[str, list[Any]]] = []
    if isinstance(project, dict):
        deps = project.get("dependencies")
        if isinstance(deps, list):
            dep_lists.append(("project.dependencies", deps))
        opt = project.get("optional-dependencies")
        if isinstance(opt, dict):
            for grp, grp_deps in opt.items():
                if isinstance(grp_deps, list):
                    dep_lists.append((f"project.optional-dependencies.{grp}", grp_deps))

    dep_groups = data.get("dependency-groups")
    if isinstance(dep_groups, dict):
        for grp, grp_deps in dep_groups.items():
            if isinstance(grp_deps, list):
                dep_lists.append((f"dependency-groups.{grp}", grp_deps))

    for section, specs in dep_lists:
        for spec in specs:
            if not isinstance(spec, str):
                continue
            checked_deps += 1
            pkg = _extract_dep_name(spec)
            if pkg in FORBIDDEN_DEPENDENCIES:
                violations.append(
                    f"pyproject.toml ({section}): forbidden dependency {spec!r} "
                    f"(AGPL/non-OSI/framework blocklist: {sorted(FORBIDDEN_DEPENDENCIES)})."
                )
            elif pkg in OPTIONAL_ONLY_PARSE_DEPENDENCIES:
                if section != "project.optional-dependencies.parse":
                    violations.append(
                        f"pyproject.toml ({section}): forbidden dependency {spec!r} "
                        f"('{pkg}' is banned outside project.optional-dependencies.parse)."
                    )
                elif not _has_python_lt_314_marker(spec):
                    violations.append(
                        f"pyproject.toml ({section}): forbidden dependency {spec!r} "
                        f"('{pkg}' in optional 'parse' extra must be gated with "
                        "python_version < '3.14' marker)."
                    )
            elif pkg in OPTIONAL_ONLY_BATCH_DEPENDENCIES:
                if section != "project.optional-dependencies.batch":
                    violations.append(
                        f"pyproject.toml ({section}): forbidden dependency {spec!r} "
                        f"('{pkg}' is banned outside project.optional-dependencies.batch)."
                    )
    return violations, checked_deps


def check_ci_g8_encoding_eol_license(repo_root: Path) -> CiGateResult:
    """CI-G8: UTF-8 no-BOM, LF (and CRLF for .ps1), plus MIT/Apache dependency license hygiene."""
    violations: list[str] = []
    checked_files = 0

    for dirpath, dirnames, filenames in os.walk(repo_root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        dp = Path(dirpath)
        for fname in filenames:
            path = dp / fname
            if path.is_symlink():
                continue
            suffix = path.suffix.lower()
            is_ps1 = suffix == ".ps1"
            is_lf_text = suffix in _LF_TEXT_EXTS or fname in _LF_TEXT_NAMES
            if not (is_ps1 or is_lf_text):
                continue

            checked_files += 1
            rel = path.relative_to(repo_root).as_posix()
            raw = path.read_bytes()

            if raw.startswith(b"\xef\xbb\xbf"):
                violations.append(f"{rel}: UTF-8 BOM detected (must be UTF-8 without BOM).")

            try:
                raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                violations.append(f"{rel}: invalid UTF-8 encoding ({exc}).")
                continue

            if is_ps1:
                if b"\n" in raw:
                    lf_count = raw.count(b"\n")
                    crlf_count = raw.count(b"\r\n")
                    cr_count = raw.count(b"\r")
                    if lf_count != crlf_count or cr_count != crlf_count:
                        violations.append(
                            f"{rel}: PowerShell script must use pure CRLF line endings."
                        )
            elif b"\r" in raw:
                violations.append(f"{rel}: CR/CRLF line ending detected (must be pure LF).")

    deps_checked = 0
    pyproject_path = repo_root / "pyproject.toml"
    if pyproject_path.is_file():
        lic_violations, deps_checked = _check_pyproject_licenses(pyproject_path)
        violations.extend(lic_violations)

    passed = len(violations) == 0
    return CiGateResult(
        gate_id="CI-G8",
        name="UTF-8 No-BOM, EOL & License Hygiene",
        passed=passed,
        status="passed" if passed else "failed",
        violations=violations,
        details={"checked_text_files": checked_files, "checked_dependencies": deps_checked},
    )


# ---------------------------------------------------------------------------
# CI-G9: Mechanical CLI-vs-Skills / Checklists / Templates / Docs Grammar Gate
# ---------------------------------------------------------------------------

_SHELL_FENCE_LANGS: frozenset[str] = frozenset(
    {
        "",
        "bash",
        "sh",
        "shell",
        "zsh",
        "powershell",
        "pwsh",
        "ps1",
        "console",
        "text",
        "cmd",
        "dos",
    }
)
_FENCE_OPEN_RE: re.Pattern[str] = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_LEGACY_TOOLS_RE: re.Pattern[str] = re.compile(r"\btools/[A-Za-z0-9_-]+\.py\b")
_DEAD_STATS_API_RE: re.Pattern[str] = re.compile(
    r"\b(chi2_or_fisher|holm_adjust|classification_metrics)\b"
)
_BAD_WILSON_ALPHA_RE: re.Pattern[str] = re.compile(r"\bwilson_ci\s*\([^)]*\balpha\s*=")
_RI_CMD_PREFIX_RE: re.Pattern[str] = re.compile(r"^(?:uv\s+run\s+(?:--frozen\s+)?)?ri(?:\s+|$)")
_UV_RUN_RI_RE: re.Pattern[str] = re.compile(r"\buv\s+run\s+(?:--frozen\s+)?ri(?:\s+|$)")
_EVAL_RI_START_RE: re.Pattern[str] = re.compile(
    r"(?<![A-Za-z0-9_./-])(?:uv\s+run\s+(?:--frozen\s+)?)?ri(?=[ \t]+[a-z0-9-])"
)
_PROMPT_PREFIX_RE: re.Pattern[str] = re.compile(r"^(?:\$|PS(?: [^>]+)?>)\s+")
_METAVAR_RE: re.Pattern[str] = re.compile(r"^[A-Z][A-Z0-9_]*$")
_SUBCMD_WORD_RE: re.Pattern[str] = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_PAREN_CHOICE_RE: re.Pattern[str] = re.compile(r"\(([^()]*\|[^()]*)\)")
_INLINE_CODE_RE: re.Pattern[str] = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1")

_ZERO_ARG_ACTION_TYPES: tuple[type[argparse.Action], ...] = (
    argparse._StoreTrueAction,
    argparse._StoreFalseAction,
    argparse._StoreConstAction,
    argparse._AppendConstAction,
    argparse._CountAction,
    argparse._HelpAction,
    argparse._VersionAction,
)


@dataclass(frozen=True)
class _OptionSpec:
    takes_value: bool
    nargs: int | str | None
    choices: frozenset[str] | None


@dataclass(frozen=True)
class _ParserNode:
    path: tuple[str, ...]
    subcommands: dict[str, _ParserNode]
    options: dict[str, _OptionSpec]
    min_positionals: int
    max_positionals: int | None


@dataclass(frozen=True)
class _CmdToken:
    text: str
    quoted: bool
    is_placeholder: bool


def _extract_parser_node(
    parser: argparse.ArgumentParser,
    path: tuple[str, ...] = ("ri",),
) -> _ParserNode:
    options: dict[str, _OptionSpec] = {}
    subcommands: dict[str, _ParserNode] = {}
    min_pos = 0
    max_pos: int | None = 0

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, subparser in action.choices.items():
                if isinstance(subparser, argparse.ArgumentParser):
                    subcommands[str(name)] = _extract_parser_node(subparser, (*path, str(name)))
            continue

        if action.option_strings:
            takes_value = not (
                isinstance(action, _ZERO_ARG_ACTION_TYPES) or action.nargs == 0
            )
            choices = (
                frozenset(str(c) for c in action.choices)
                if action.choices is not None
                else None
            )
            spec = _OptionSpec(
                takes_value=takes_value,
                nargs=0 if not takes_value else action.nargs,
                choices=choices,
            )
            for opt in action.option_strings:
                options[opt] = spec
            continue

        if isinstance(action, argparse._HelpAction):
            continue

        nargs = action.nargs
        if nargs is None:
            min_pos += 1
            if max_pos is not None:
                max_pos += 1
        elif nargs == "?":
            if max_pos is not None:
                max_pos += 1
        elif nargs == "+":
            min_pos += 1
            max_pos = None
        elif nargs in ("*", argparse.REMAINDER, "..."):
            max_pos = None
        elif isinstance(nargs, int):
            min_pos += nargs
            if max_pos is not None:
                max_pos += nargs

    return _ParserNode(
        path=path,
        subcommands=subcommands,
        options=options,
        min_positionals=min_pos,
        max_positionals=max_pos,
    )


def _split_shell_chain(command_line: str) -> list[str]:
    """Split a shell line on unquoted ``&&``, ``||``, or ``;`` separators."""
    parts: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    angle_depth = 0
    idx = 0
    n = len(command_line)
    while idx < n:
        ch = command_line[idx]
        if in_quote is not None:
            buf.append(ch)
            if ch == in_quote and (idx == 0 or command_line[idx - 1] != "\\"):
                in_quote = None
            idx += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            buf.append(ch)
            idx += 1
            continue
        if ch == "<":
            angle_depth += 1
            buf.append(ch)
            idx += 1
            continue
        if ch == ">" and angle_depth > 0:
            angle_depth -= 1
            buf.append(ch)
            idx += 1
            continue
        if angle_depth == 0:
            if command_line[idx : idx + 2] in ("&&", "||"):
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                idx += 2
                continue
            if ch == ";":
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                idx += 1
                continue
        buf.append(ch)
        idx += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _expand_paren_choices(raw: str, *, limit: int = 16) -> list[str]:
    """Expand parenthesized option alternatives like ``(--input FILE | --stdin)``."""
    variants = [raw]
    for _ in range(4):
        next_variants: list[str] = []
        changed = False
        for item in variants:
            match = _PAREN_CHOICE_RE.search(item)
            if match is None:
                next_variants.append(item)
                continue
            branches = [b.strip() for b in match.group(1).split("|") if b.strip()]
            if not branches:
                next_variants.append(item)
                continue
            changed = True
            for branch in branches:
                expanded = f"{item[: match.start()]} {branch} {item[match.end() :]}"
                next_variants.append(expanded)
                if len(next_variants) >= limit:
                    break
            if len(next_variants) >= limit:
                break
        variants = next_variants
        if not changed:
            break
    return variants


def _tokenize_ri_command(raw: str) -> list[_CmdToken]:
    """Tokenize a Markdown CLI snippet preserving quoted strings and ``<placeholder>`` groups."""
    tokens: list[_CmdToken] = []
    idx = 0
    n = len(raw)
    while idx < n:
        ch = raw[idx]
        if ch.isspace() or ch in "[]":
            idx += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            idx += 1
            start = idx
            while idx < n and not (raw[idx] == quote and raw[idx - 1] != "\\"):
                idx += 1
            text = raw[start:idx]
            if idx < n and raw[idx] == quote:
                idx += 1
            is_ph = (
                text == "..."
                or (text.startswith("<") and text.endswith(">"))
                or (text.startswith("{") and text.endswith("}"))
            )
            tokens.append(_CmdToken(text=text, quoted=True, is_placeholder=is_ph))
            continue
        if ch in "<{":
            close_ch = ">" if ch == "<" else "}"
            end = raw.find(close_ch, idx + 1)
            if end != -1:
                text = raw[idx : end + 1]
                tokens.append(_CmdToken(text=text, quoted=False, is_placeholder=True))
                idx = end + 1
                continue
        start = idx
        while idx < n and not raw[idx].isspace() and raw[idx] not in "[]":
            if raw[idx] == "<":
                end_angle = raw.find(">", idx + 1)
                if end_angle != -1:
                    idx = end_angle + 1
                    continue
            idx += 1
        word = raw[start:idx]
        if word:
            is_ph = (
                word == "..."
                or ("<" in word and ">" in word)
                or ("{" in word and "}" in word)
                or bool(_METAVAR_RE.match(word))
            )
            tokens.append(_CmdToken(text=word, quoted=False, is_placeholder=is_ph))
    return tokens


def _is_negative_number(token: str) -> bool:
    if not token.startswith("-") or len(token) < 2:
        return False
    try:
        float(token)
        return True
    except ValueError:
        return False


def _validate_choice_value(
    val_tok: _CmdToken,
    choices: frozenset[str],
    opt_name: str,
    cmd_label: str,
) -> str | None:
    if val_tok.is_placeholder or not val_tok.text:
        return None
    text = val_tok.text
    if "|" in text:
        alts = [part.strip() for part in text.split("|") if part.strip()]
        if alts and all(alt in choices for alt in alts):
            return None
        bad = [alt for alt in alts if alt not in choices]
        return (
            f"Invalid choice(s) {bad!r} for '{opt_name}' on '{cmd_label}' "
            f"(allowed: {sorted(choices)})."
        )
    if text not in choices:
        return (
            f"Invalid choice '{text}' for '{opt_name}' on '{cmd_label}' "
            f"(allowed: {sorted(choices)})."
        )
    return None


def _validate_tokens_against_node(
    tokens: list[_CmdToken],
    node: _ParserNode,
    *,
    root_options: dict[str, _OptionSpec],
    is_code_block: bool,
) -> list[str]:
    violations: list[str] = []
    idx = 0
    cur = node
    n = len(tokens)

    # 1. Descend command / subcommand tree (allowing hoisted global options before commands).
    while cur.subcommands and idx < n:
        tok = tokens[idx]
        if tok.text == "...":
            return violations
        if tok.text.startswith("-") and tok.text != "-":
            opt_name, has_eq, inline_val = tok.text.partition("=")
            spec = cur.options.get(opt_name) or root_options.get(opt_name)
            if spec is None:
                violations.append(
                    f"Unknown flag '{opt_name}' for '{' '.join(cur.path)}'."
                )
                return violations
            idx += 1
            if spec.takes_value and not has_eq:
                if idx >= n or (
                    tokens[idx].text.startswith("-")
                    and tokens[idx].text != "-"
                    and not _is_negative_number(tokens[idx].text)
                ):
                    violations.append(
                        f"Missing value for flag '{opt_name}' on '{' '.join(cur.path)}'."
                    )
                    return violations
                if spec.choices is not None:
                    err = _validate_choice_value(
                        tokens[idx], spec.choices, opt_name, " ".join(cur.path)
                    )
                    if err:
                        violations.append(err)
                idx += 1
            elif spec.takes_value and has_eq and spec.choices is not None:
                err = _validate_choice_value(
                    _CmdToken(text=inline_val, quoted=False, is_placeholder=False),
                    spec.choices,
                    opt_name,
                    " ".join(cur.path),
                )
                if err:
                    violations.append(err)
            elif not spec.takes_value and has_eq:
                violations.append(
                    f"Flag '{opt_name}' on '{' '.join(cur.path)}' does not take a value."
                )
            continue

        if tok.is_placeholder:
            # Generic placeholder like `ri <cmd> --json` or `ri discover ... --json`.
            idx += 1
            break

        # Pipe or slash shorthand across subcommands (`list|validate|check` or `source/catalog`).
        if "|" in tok.text or (
            "/" in tok.text
            and "." not in tok.text
            and all(_SUBCMD_WORD_RE.match(p) for p in tok.text.split("/") if p)
        ):
            sep = "|" if "|" in tok.text else "/"
            alts = [part for part in tok.text.split(sep) if part]
            rest = tokens[idx + 1 :]
            for alt in alts:
                alt_tok = _CmdToken(text=alt, quoted=False, is_placeholder=False)
                violations.extend(
                    _validate_tokens_against_node(
                        [alt_tok, *rest],
                        cur,
                        root_options=root_options,
                        is_code_block=is_code_block,
                    )
                )
            return violations

        if tok.text not in cur.subcommands:
            violations.append(
                f"Unknown subcommand '{tok.text}' for '{' '.join(cur.path)}' "
                f"(valid: {sorted(cur.subcommands.keys())})."
            )
            return violations

        cur = cur.subcommands[tok.text]
        idx += 1

    # 2. Validate remaining options and positional arguments on the resolved parser node.
    cmd_label = " ".join(cur.path)
    allowed_opts = {**root_options, **cur.options}
    positional_count = 0
    saw_any_flag = False
    saw_help = False
    has_ellipsis = False
    stop_options = False

    while idx < n:
        tok = tokens[idx]
        if tok.text == "...":
            has_ellipsis = True
            idx += 1
            continue
        if not stop_options and tok.text == "--":
            stop_options = True
            idx += 1
            continue
        if (
            not stop_options
            and tok.text.startswith("-")
            and tok.text != "-"
            and not _is_negative_number(tok.text)
        ):
            opt_name, has_eq, inline_val = tok.text.partition("=")
            if opt_name in ("-h", "--help", "-V", "--version"):
                saw_help = True
                idx += 1
                continue
            spec = allowed_opts.get(opt_name)
            if spec is None:
                violations.append(f"Unknown flag '{opt_name}' for '{cmd_label}'.")
                idx += 1
                continue
            saw_any_flag = True
            idx += 1
            if not spec.takes_value:
                if has_eq:
                    violations.append(f"Flag '{opt_name}' on '{cmd_label}' does not take a value.")
                continue
            if has_eq:
                if spec.choices is not None:
                    err = _validate_choice_value(
                        _CmdToken(text=inline_val, quoted=False, is_placeholder=False),
                        spec.choices,
                        opt_name,
                        cmd_label,
                    )
                    if err:
                        violations.append(err)
                continue
            if spec.nargs == "+":
                consumed = 0
                while idx < n:
                    nxt = tokens[idx]
                    if nxt.text == "...":
                        has_ellipsis = True
                        consumed += 1
                        idx += 1
                        continue
                    if (
                        nxt.text.startswith("-")
                        and nxt.text != "-"
                        and not _is_negative_number(nxt.text)
                    ):
                        break
                    if spec.choices is not None:
                        err = _validate_choice_value(nxt, spec.choices, opt_name, cmd_label)
                        if err:
                            violations.append(err)
                    consumed += 1
                    idx += 1
                if consumed == 0 and not has_ellipsis:
                    violations.append(f"Missing value for flag '{opt_name}' on '{cmd_label}'.")
                continue
            if spec.nargs in ("*", "?"):
                if idx < n and not (
                    tokens[idx].text.startswith("-")
                    and tokens[idx].text != "-"
                    and not _is_negative_number(tokens[idx].text)
                ):
                    idx += 1
                continue
            # Single-value option (nargs is None or 1)
            if idx >= n:
                if not has_ellipsis:
                    violations.append(f"Missing value for flag '{opt_name}' on '{cmd_label}'.")
                continue
            val_tok = tokens[idx]
            if val_tok.text == "...":
                has_ellipsis = True
                idx += 1
                continue
            if (
                val_tok.text.startswith("-")
                and val_tok.text != "-"
                and not _is_negative_number(val_tok.text)
            ):
                violations.append(f"Missing value for flag '{opt_name}' on '{cmd_label}'.")
                continue
            if spec.choices is not None:
                err = _validate_choice_value(val_tok, spec.choices, opt_name, cmd_label)
                if err:
                    violations.append(err)
            idx += 1
            continue

        positional_count += 1
        idx += 1

    if not cur.subcommands:
        if cur.max_positionals is not None and positional_count > cur.max_positionals:
            violations.append(
                f"Unexpected extra positional argument(s) on '{cmd_label}' "
                f"(got {positional_count}, max {cur.max_positionals})."
            )
        if (
            cur.min_positionals > 0
            and positional_count < cur.min_positionals
            and (is_code_block or saw_any_flag)
            and not has_ellipsis
            and not saw_help
        ):
            violations.append(
                f"Missing required positional argument(s) on '{cmd_label}' "
                f"(got {positional_count}, required {cur.min_positionals})."
            )
    return violations


def _validate_ri_snippet(
    snippet: str,
    root_node: _ParserNode,
    *,
    is_code_block: bool,
) -> list[str]:
    cleaned = snippet.strip()
    if not _RI_CMD_PREFIX_RE.match(cleaned):
        return []
    if cleaned.startswith("uv run "):
        cleaned = cleaned[len("uv run ") :].strip()
        if cleaned.startswith("--frozen "):
            cleaned = cleaned[len("--frozen ") :].strip()
    if cleaned == "ri":
        return []
    rest = cleaned[2:].strip()
    if not rest:
        return []

    violations: list[str] = []
    for variant in _expand_paren_choices(rest):
        tokens = _tokenize_ri_command(variant)
        if not tokens:
            continue
        violations.extend(
            _validate_tokens_against_node(
                tokens,
                root_node,
                root_options=root_node.options,
                is_code_block=is_code_block,
            )
        )
    return violations


def _is_portable_skill_or_prompt(rel: str, path: Path) -> bool:
    """Return True for installed SKILL.md files and role prompt specs that must use bare ``ri``."""
    if path.name == "SKILL.md" and (
        rel.startswith(".agents/skills/") or rel.startswith("packs/")
    ):
        return True
    return rel.startswith("specs/roles/prompts/") and path.suffix.lower() == ".md"


def _iter_json_strings(obj: Any, prefix: str = "") -> Iterable[tuple[str, str]]:
    if isinstance(obj, str):
        yield prefix or "$", obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            sub = f"{prefix}.{k}" if prefix else str(k)
            yield from _iter_json_strings(v, sub)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            sub = f"{prefix}[{idx}]"
            yield from _iter_json_strings(item, sub)


def _validate_prose_ri_commands(
    text: str,
    root_node: _ParserNode,
) -> tuple[int, list[str]]:
    """Validate ``ri <cmd> ...`` invocations embedded in JSON eval dataset prose strings."""
    checked = 0
    violations: list[str] = []
    for match in _EVAL_RI_START_RE.finditer(text):
        tail = text[match.end() :].lstrip()
        raw_words = [
            w.rstrip(".:!?'\"")
            for w in re.split(r"[\s,;()\[\]{}]+", tail)
            if w.rstrip(".:!?'\"")
        ]
        if not raw_words:
            continue
        checked += 1
        cur = root_node
        idx = 0
        n = len(raw_words)
        failed = False

        while cur.subcommands and idx < n:
            w = raw_words[idx]
            if w.startswith("-") and w != "-":
                opt_name, has_eq, _ = w.partition("=")
                spec = cur.options.get(opt_name) or root_node.options.get(opt_name)
                if spec is None:
                    violations.append(
                        f"Unknown flag '{opt_name}' for '{' '.join(cur.path)}'."
                    )
                    failed = True
                    break
                idx += 1
                if spec.takes_value and not has_eq and idx < n:
                    idx += 1
                continue
            if w not in cur.subcommands:
                violations.append(
                    f"Unknown subcommand '{w}' for '{' '.join(cur.path)}' "
                    f"(valid: {sorted(cur.subcommands.keys())})."
                )
                failed = True
                break
            cur = cur.subcommands[w]
            idx += 1

        if failed or cur.subcommands:
            continue

        allowed_opts = {**root_node.options, **cur.options}
        cmd_label = " ".join(cur.path)
        while idx < n:
            w = raw_words[idx]
            if not (w.startswith("-") and w != "-" and not _is_negative_number(w)):
                break
            opt_name, has_eq, inline_val = w.partition("=")
            if opt_name in ("-h", "--help", "-V", "--version"):
                idx += 1
                continue
            spec = allowed_opts.get(opt_name)
            if spec is None:
                violations.append(f"Unknown flag '{opt_name}' for '{cmd_label}'.")
                idx += 1
                continue
            idx += 1
            if spec.takes_value and has_eq and spec.choices is not None:
                err = _validate_choice_value(
                    _CmdToken(text=inline_val, quoted=False, is_placeholder=False),
                    spec.choices,
                    opt_name,
                    cmd_label,
                )
                if err:
                    violations.append(err)
            elif spec.takes_value and not has_eq and idx < n and not raw_words[idx].startswith("-"):
                if spec.choices is not None:
                    err = _validate_choice_value(
                        _CmdToken(text=raw_words[idx], quoted=False, is_placeholder=False),
                        spec.choices,
                        opt_name,
                        cmd_label,
                    )
                    if err:
                        violations.append(err)
                idx += 1
    return checked, violations


def _collect_ci_g9_files(
    repo_root: Path,
    *,
    pack_ids: Sequence[str] | None = None,
) -> list[Path]:
    selected = set(pack_ids) if pack_ids is not None else None
    candidates: list[Path] = []

    agents_skills = repo_root / ".agents" / "skills"
    if agents_skills.is_dir():
        candidates.extend(sorted(agents_skills.glob("*/SKILL.md")))
        candidates.extend(sorted(agents_skills.glob("*/references/*.md")))

    packs_dir = repo_root / "packs"
    if packs_dir.is_dir():
        for pack_dir in sorted(p for p in packs_dir.iterdir() if p.is_dir()):
            if selected is not None and pack_dir.name not in selected:
                continue
            candidates.extend(sorted(pack_dir.glob("skills/*/SKILL.md")))
            candidates.extend(sorted(pack_dir.glob("skills/*/references/*.md")))
            candidates.extend(sorted(pack_dir.glob("checklists/*.md")))
            candidates.extend(sorted(pack_dir.glob("templates/*.md")))

    prompts_dir = repo_root / "specs" / "roles" / "prompts"
    if prompts_dir.is_dir():
        candidates.extend(sorted(prompts_dir.glob("*.md")))

    for root_doc in ("AGENTS.md", "README.md", "SETUP.md"):
        doc_path = repo_root / root_doc
        if doc_path.is_file():
            candidates.append(doc_path)

    seen: set[Path] = set()
    unique: list[Path] = []
    for cand in candidates:
        if cand.is_symlink() or not cand.is_file():
            continue
        resolved = cand.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(cand)
    return unique


def check_ci_g9_cli_and_doc_grammar_drift(
    repo_root: Path,
    *,
    pack_ids: Sequence[str] | None = None,
    parser: argparse.ArgumentParser | None = None,
) -> CiGateResult:
    """CI-G9: Mechanical CLI-vs-Skills/Checklists/Templates/Docs/Evals grammar & legacy gate.

    Introspects ``research_intel.cli.app.build_parser(eager=True)`` and fails closed whenever
    any skill, reference, checklist, template, role prompt, root doc, or eval dataset JSON
    cites a non-existent ``ri`` command/subcommand/flag/choice, hardcoded ``uv run ri`` in
    portable skills/role prompts, legacy v0.1 ``tools/*.py`` script, or removed
    ``research_intel.export.stats`` symbol.
    """
    if parser is None:
        from research_intel.cli.app import build_parser

        parser = build_parser(eager=True)

    root_node = _extract_parser_node(parser, ("ri",))
    files = _collect_ci_g9_files(repo_root, pack_ids=pack_ids)
    violations: list[str] = []
    commands_checked = 0
    checked_files = len(files)

    for md_path in files:
        rel = md_path.relative_to(repo_root).as_posix()
        is_portable = _is_portable_skill_or_prompt(rel, md_path)
        try:
            text = md_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        lines = text.splitlines()
        in_fence = False
        fence_char = ""
        fence_len = 0
        fence_is_shell = False
        ignore_block = False
        ignore_next_fence = False
        ignore_this_fence = False
        pending_cmd = ""
        pending_line = 0

        for line_no, raw_line in enumerate(lines, 1):
            stripped = raw_line.strip()

            if "<!-- ci-g9:ignore-start -->" in raw_line:
                ignore_block = True
                continue
            if "<!-- ci-g9:ignore-end -->" in raw_line:
                ignore_block = False
                continue

            if not in_fence:
                if "<!-- ci-g9:ignore -->" in raw_line:
                    ignore_next_fence = True
                    continue
                m_open = _FENCE_OPEN_RE.match(raw_line)
                if m_open is not None:
                    fence_token = m_open.group(1)
                    info = m_open.group(2).strip()
                    if not (fence_token[0] == "`" and "`" in info):
                        in_fence = True
                        fence_char = fence_token[0]
                        fence_len = len(fence_token)
                        lang = info.split()[0].lower() if info else ""
                        fence_is_shell = lang in _SHELL_FENCE_LANGS
                        ignore_this_fence = ignore_block or ignore_next_fence
                        ignore_next_fence = False
                        pending_cmd = ""
                        pending_line = 0
                        continue
            else:
                if (
                    stripped
                    and set(stripped) == {fence_char}
                    and len(stripped) >= fence_len
                ):
                    if pending_cmd and fence_is_shell and not ignore_this_fence:
                        for seg in _split_shell_chain(pending_cmd):
                            seg = _PROMPT_PREFIX_RE.sub("", seg).strip()
                            if _RI_CMD_PREFIX_RE.match(seg):
                                commands_checked += 1
                                for msg in _validate_ri_snippet(
                                    seg, root_node, is_code_block=True
                                ):
                                    violations.append(f"{rel}:{pending_line}: {msg} [{seg}]")
                    in_fence = False
                    pending_cmd = ""
                    pending_line = 0
                    ignore_this_fence = False
                    continue

            if ignore_block or (in_fence and ignore_this_fence) or "ci-g9:ignore" in raw_line:
                continue

            # Ban hardcoded `uv run ri` inside portable SKILL.md files and role prompts.
            if is_portable and _UV_RUN_RI_RE.search(raw_line):
                violations.append(
                    f"{rel}:{line_no}: Hardcoded 'uv run ri' is forbidden in portable "
                    "skills and role prompts; use bare 'ri' instead."
                )

            # Check dead legacy v0.1 tools/*.py and broken export.stats symbols everywhere.
            for legacy_m in _LEGACY_TOOLS_RE.finditer(raw_line):
                violations.append(
                    f"{rel}:{line_no}: Legacy v0.1 script reference '{legacy_m.group(0)}' "
                    "is forbidden; use deterministic 'ri' CLI."
                )
            for api_m in _DEAD_STATS_API_RE.finditer(raw_line):
                violations.append(
                    f"{rel}:{line_no}: Non-existent research_intel.export.stats symbol "
                    f"'{api_m.group(1)}' (use association_test, holm, or prf1)."
                )
            if _BAD_WILSON_ALPHA_RE.search(raw_line):
                violations.append(
                    f"{rel}:{line_no}: Invalid wilson_ci(..., alpha=...) signature "
                    "(use confidence=0.95)."
                )

            if in_fence:
                if not fence_is_shell:
                    continue
                if not stripped or stripped.startswith("#"):
                    continue
                if pending_cmd:
                    combined = f"{pending_cmd} {stripped}"
                else:
                    combined = stripped
                    pending_line = line_no
                if combined.endswith("\\") or combined.endswith("`"):
                    pending_cmd = combined[:-1].rstrip()
                    continue
                pending_cmd = ""
                for seg in _split_shell_chain(combined):
                    seg = _PROMPT_PREFIX_RE.sub("", seg).strip()
                    if _RI_CMD_PREFIX_RE.match(seg):
                        commands_checked += 1
                        for msg in _validate_ri_snippet(seg, root_node, is_code_block=True):
                            violations.append(f"{rel}:{pending_line}: {msg} [{seg}]")
                continue

            # Outside code blocks: reset single-line ignore_next_fence on non-empty prose
            if stripped:
                ignore_next_fence = False

            for code_m in _INLINE_CODE_RE.finditer(raw_line):
                snippet = code_m.group(2).replace(r"\|", "|").strip()
                if not _RI_CMD_PREFIX_RE.match(snippet):
                    continue
                commands_checked += 1
                for msg in _validate_ri_snippet(snippet, root_node, is_code_block=False):
                    violations.append(f"{rel}:{line_no}: {msg} [{snippet}]")

    # Also validate CLI commands embedded in evals/datasets/*.json.
    evals_datasets_dir = repo_root / "evals" / "datasets"
    if evals_datasets_dir.is_dir() and not evals_datasets_dir.is_symlink():
        for json_path in sorted(evals_datasets_dir.glob("*.json")):
            if json_path.is_symlink() or not json_path.is_file():
                continue
            checked_files += 1
            rel = json_path.relative_to(repo_root).as_posix()
            try:
                payload = json.loads(json_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                violations.append(f"{rel}: unreadable eval dataset JSON ({exc})")
                continue
            for jpath, text_val in _iter_json_strings(payload):
                for legacy_m in _LEGACY_TOOLS_RE.finditer(text_val):
                    violations.append(
                        f"{rel}:{jpath}: Legacy v0.1 script reference '{legacy_m.group(0)}' "
                        "is forbidden; use deterministic 'ri' CLI."
                    )
                for api_m in _DEAD_STATS_API_RE.finditer(text_val):
                    violations.append(
                        f"{rel}:{jpath}: Non-existent research_intel.export.stats symbol "
                        f"'{api_m.group(1)}' (use association_test, holm, or prf1)."
                    )
                n_checked, cmd_errs = _validate_prose_ri_commands(text_val, root_node)
                commands_checked += n_checked
                for msg in cmd_errs:
                    violations.append(f"{rel}:{jpath}: {msg}")

    passed = len(violations) == 0
    return CiGateResult(
        gate_id="CI-G9",
        name="CLI & Doc Grammar Drift",
        passed=passed,
        status="passed" if passed else "failed",
        violations=violations,
        details={
            "checked_files": checked_files,
            "commands_checked": commands_checked,
        },
    )


def run_all_ci_gates(
    repo_root: Path,
    *,
    pack_ids: Sequence[str] | None = None,
) -> CiSuiteResult:
    """Evaluate all nine portability and grammar gates (CI-G1..CI-G9) on ``repo_root``."""
    raw_root = Path(repo_root)
    root = raw_root.resolve()
    agents_skills = root / ".agents" / "skills"
    claude_skills = root / ".claude" / "skills"

    skills_dirs_for_lint: list[Path] = [agents_skills]
    if (root / "packs").is_dir():
        selected = set(pack_ids) if pack_ids is not None else None
        for pack_dir in sorted(p for p in (root / "packs").iterdir() if p.is_dir()):
            if selected is not None and pack_dir.name not in selected:
                continue
            ps = pack_dir / "skills"
            if ps.is_dir():
                skills_dirs_for_lint.append(ps)

    gates: dict[str, CiGateResult] = {
        "CI-G1": check_ci_g1_mirror_parity(
            agents_skills, claude_skills, repo_root=root, pack_ids=pack_ids
        ),
        "CI-G2": check_ci_g2_zero_symlinks(raw_root),
        "CI-G3": check_ci_g3_frontmatter_and_macros(skills_dirs_for_lint),
        "CI-G4": check_ci_g4_flat_structure_and_naming(agents_skills, repo_root=root),
        "CI-G5": check_ci_g5_size_budgets(root, skills_dirs_for_lint),
        "CI-G6": check_ci_g6_claude_bridge(root),
        "CI-G7": check_ci_g7_role_compiler(root),
        "CI-G8": check_ci_g8_encoding_eol_license(root),
        "CI-G9": check_ci_g9_cli_and_doc_grammar_drift(root, pack_ids=pack_ids),
    }
    ok = all(g.passed for g in gates.values())
    return CiSuiteResult(ok=ok, gates=gates)
