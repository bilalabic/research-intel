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
# (Implemented in research_intel.adapters.ci_g9_grammar; re-exported here)
# ---------------------------------------------------------------------------


def check_ci_g9_cli_and_doc_grammar_drift(
    repo_root: Path,
    *,
    pack_ids: Sequence[str] | None = None,
    parser: argparse.ArgumentParser | None = None,
) -> CiGateResult:
    """CI-G9: Mechanical CLI-vs-Skills/Checklists/Templates/Docs/Evals grammar & legacy gate."""
    from research_intel.adapters.ci_g9_grammar import (
        check_ci_g9_cli_and_doc_grammar_drift as _impl,
    )

    return _impl(repo_root, pack_ids=pack_ids, parser=parser)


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
