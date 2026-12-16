"""Global-default and local adapter skill synchronization engine (zero symlinks)."""

from __future__ import annotations

import filecmp
import json
import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from research_intel.adapters.ci_gates import (
    CiGateResult,
    CiSuiteResult,
    check_ci_g2_zero_symlinks,
    check_ci_g3_frontmatter_and_macros,
    check_ci_g4_flat_structure_and_naming,
    check_ci_g5_size_budgets,
    run_all_ci_gates,
)


@dataclass(frozen=True)
class SyncReport:
    """Result of ``sync_adapters(...)``."""

    ok: bool
    target_root: Path
    check_only: bool
    skills: list[str]
    changes: list[str]
    suite: CiSuiteResult

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "target_root": str(self.target_root),
            "check_only": self.check_only,
            "skills_count": len(self.skills),
            "skills": list(self.skills),
            "changes": list(self.changes),
            "ci_gates": self.suite.to_dict(),
        }


@dataclass(frozen=True)
class GlobalInstallReport:
    """Result of ``install_skills_global(...)``."""

    ok: bool
    home_dir: Path
    agents_skills_dir: Path
    claude_skills_dir: Path
    check_only: bool
    skills: list[str]
    changes: list[str]
    gates: dict[str, CiGateResult] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "home_dir": str(self.home_dir),
            "agents_skills_dir": str(self.agents_skills_dir),
            "claude_skills_dir": str(self.claude_skills_dir),
            "check_only": self.check_only,
            "skills_count": len(self.skills),
            "skills": list(self.skills),
            "changes": list(self.changes),
            "ci_gates": {gid: g.to_dict() for gid, g in self.gates.items()},
        }


def find_engine_root(hint: Path | str | None = None) -> Path:
    """Locate the ``research-intel`` engine root containing ``.agents/skills/`` and ``packs/``."""
    candidates: list[Path] = []
    if hint is not None:
        candidates.append(Path(hint).resolve())

    # Source / editable checkout: <repo>/src/research_intel/adapters/sync.py -> parents[3]
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidates.append(parent)

    cwd = Path.cwd().resolve()
    candidates.append(cwd)
    candidates.extend(cwd.parents)

    seen: set[Path] = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        if (cand / ".agents" / "skills").is_dir() and (cand / "packs").is_dir():
            return cand

    # Fallback: locate a directory containing .agents/skills directly
    for cand in candidates:
        if (cand / ".agents" / "skills").is_dir():
            return cand

    raise FileNotFoundError(
        "Could not locate Research Intelligence engine skills directory ('.agents/skills/')."
    )


def discover_pack_skills(
    engine_root: Path,
    pack_ids: Sequence[str] | None = None,
) -> dict[str, Path]:
    """Discover flat skill directories declared under ``packs/<pack_id>/skills/<name>/``."""
    packs_dir = engine_root / "packs"
    if not packs_dir.is_dir():
        if pack_ids:
            raise FileNotFoundError(f"No packs directory found under {engine_root}")
        return {}

    if pack_ids is not None:
        target_packs: list[Path] = []
        for pid in pack_ids:
            pdir = packs_dir / pid
            if not pdir.is_dir():
                raise ValueError(f"Unknown pack ID: {pid!r} (not found under {packs_dir})")
            target_packs.append(pdir)
    else:
        target_packs = sorted(p for p in packs_dir.iterdir() if p.is_dir())

    skills: dict[str, Path] = {}
    for pdir in target_packs:
        sdir = pdir / "skills"
        if not sdir.is_dir():
            continue
        for entry in sorted(sdir.iterdir()):
            if entry.is_dir() and (entry / "SKILL.md").is_file():
                skills[entry.name] = entry
    return skills


def discover_core_skills(engine_root: Path) -> dict[str, Path]:
    """Discover canonical Core skills under ``.agents/skills/`` excluding pack-sourced skills."""
    agents_skills = engine_root / ".agents" / "skills"
    if not agents_skills.is_dir():
        return {}
    all_pack_skill_names = set(discover_pack_skills(engine_root, pack_ids=None).keys())
    core: dict[str, Path] = {}
    for entry in sorted(agents_skills.iterdir()):
        if entry.is_dir() and (entry / "SKILL.md").is_file():
            if entry.name not in all_pack_skill_names:
                core[entry.name] = entry
    return core


def _assert_no_symlinks_in_tree(root: Path) -> None:
    if root.is_symlink():
        raise ValueError(f"Refusing to sync symlinked directory: {root}")
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        for name in (*dirnames, *filenames):
            candidate = dp / name
            if candidate.is_symlink():
                raise ValueError(f"Refusing to sync symlinked path: {candidate}")


def _trees_equal(src: Path, dst: Path) -> bool:
    if not src.is_dir() or not dst.is_dir():
        return False
    src_files = {p.relative_to(src) for p in src.rglob("*") if p.is_file()}
    dst_files = {p.relative_to(dst) for p in dst.rglob("*") if p.is_file()}
    if src_files != dst_files:
        return False
    src_dirs = {p.relative_to(src) for p in src.rglob("*") if p.is_dir()}
    dst_dirs = {p.relative_to(dst) for p in dst.rglob("*") if p.is_dir()}
    if src_dirs != dst_dirs:
        return False
    for rel in src_files:
        sp = src / rel
        dp = dst / rel
        if sp.is_symlink() or dp.is_symlink():
            return False
        if not filecmp.cmp(sp, dp, shallow=False):
            return False
    return True


def _copy_skill_physical(src_skill: Path, dst_skill: Path) -> bool:
    """Physically mirror a single skill directory byte-for-byte with zero symlinks.

    Returns ``True`` if destination was created or updated.
    """
    _assert_no_symlinks_in_tree(src_skill)
    if dst_skill.is_symlink():
        dst_skill.unlink()
    elif dst_skill.exists() and _trees_equal(src_skill, dst_skill):
        return False
    elif dst_skill.exists():
        shutil.rmtree(dst_skill)

    dst_skill.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src_skill, followlinks=False):
        dp = Path(dirpath)
        rel_dir = dp.relative_to(src_skill)
        out_dir = dst_skill / rel_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        for dname in dirnames:
            (out_dir / dname).mkdir(parents=True, exist_ok=True)
        for fname in filenames:
            src_file = dp / fname
            dst_file = out_dir / fname
            shutil.copyfile(src_file, dst_file)
    return True


def _mirror_tree_exact(src_root: Path, dst_root: Path) -> list[str]:
    """Mirror ``src_root`` -> ``dst_root`` physically with exact parity and zero symlinks."""
    _assert_no_symlinks_in_tree(src_root)
    changes: list[str] = []
    if dst_root.is_symlink():
        dst_root.unlink()
        changes.append(f"removed-symlink:{dst_root.name}")

    if dst_root.exists() and _trees_equal(src_root, dst_root):
        return changes

    dst_root.mkdir(parents=True, exist_ok=True)

    # Remove orphan files/dirs in dst_root not present in src_root.
    src_names = {p.name for p in src_root.iterdir()}
    for entry in sorted(dst_root.iterdir()):
        if entry.name not in src_names:
            if entry.is_symlink() or entry.is_file():
                entry.unlink()
            else:
                shutil.rmtree(entry)
            changes.append(f"removed:{entry.name}")

    # Physically copy every child directory/file.
    for entry in sorted(src_root.iterdir()):
        dst_entry = dst_root / entry.name
        if entry.is_dir():
            if _copy_skill_physical(entry, dst_entry):
                changes.append(f"synced:{entry.name}")
        else:
            if dst_entry.is_symlink():
                dst_entry.unlink()
            if not dst_entry.is_file() or not filecmp.cmp(entry, dst_entry, shallow=False):
                shutil.copyfile(entry, dst_entry)
                changes.append(f"synced:{entry.name}")
    return changes


def _workspace_default_pack_ids(target_root: Path) -> list[str] | None:
    ws_json = target_root / "workspace.json"
    if not ws_json.is_file():
        return None
    try:
        payload = json.loads(ws_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    active = payload.get("active_pack") if isinstance(payload, dict) else None
    if isinstance(active, dict) and isinstance(active.get("pack_id"), str):
        return [active["pack_id"]]
    return None


def sync_adapters(
    repo_root: Path | str,
    *,
    local: bool = True,
    check: bool = False,
    pack_ids: Sequence[str] | None = None,
    engine_root: Path | str | None = None,
) -> SyncReport:
    """Materialize pack skills flat into ``.agents/skills/`` and mirror to ``.claude/skills/``.

    When ``check=True``, performs zero writes and verifies all portability gates (CI-G1..CI-G8).
    """
    _ = local  # Always targets local repo/workspace root in sync_adapters.
    target = Path(repo_root).resolve()
    agents_dir = target / ".agents" / "skills"
    claude_dir = target / ".claude" / "skills"
    changes: list[str] = []

    is_engine_repo = (target / "packs").is_dir() and (
        engine_root is None or Path(engine_root).resolve() == target
    )

    if not check:
        if is_engine_repo:
            pack_skills = discover_pack_skills(target, pack_ids=pack_ids)
            agents_dir.mkdir(parents=True, exist_ok=True)
            for skill_name, src_skill in sorted(pack_skills.items()):
                if _copy_skill_physical(src_skill, agents_dir / skill_name):
                    changes.append(f"materialized:.agents/skills/{skill_name}")
            mirror_changes = _mirror_tree_exact(agents_dir, claude_dir)
            changes.extend(f".claude/skills/{c}" for c in mirror_changes)
        else:
            eng = find_engine_root(engine_root)
            selected_packs = (
                list(pack_ids) if pack_ids is not None else _workspace_default_pack_ids(target)
            )
            core_skills = discover_core_skills(eng)
            pack_skills = discover_pack_skills(eng, pack_ids=selected_packs)
            combined = {**core_skills, **pack_skills}
            agents_dir.mkdir(parents=True, exist_ok=True)
            for skill_name, src_skill in sorted(combined.items()):
                if _copy_skill_physical(src_skill, agents_dir / skill_name):
                    changes.append(f"installed:.agents/skills/{skill_name}")
            mirror_changes = _mirror_tree_exact(agents_dir, claude_dir)
            changes.extend(f".claude/skills/{c}" for c in mirror_changes)

    suite = run_all_ci_gates(target, pack_ids=pack_ids if is_engine_repo else None)
    skills = (
        sorted(p.name for p in agents_dir.iterdir() if p.is_dir()) if agents_dir.is_dir() else []
    )
    return SyncReport(
        ok=suite.ok,
        target_root=target,
        check_only=check,
        skills=skills,
        changes=changes,
        suite=suite,
    )


def install_skills_global(
    home_dir: Path | str | None = None,
    pack_ids: Sequence[str] | None = None,
    *,
    check: bool = False,
    engine_root: Path | str | None = None,
) -> GlobalInstallReport:
    """Install canonical flat skills physically into ``<home>/.agents/skills/`` and
    ``<home>/.claude/skills/`` with zero symlinks (preserving unrelated user skills).
    """
    home = Path(home_dir).resolve() if home_dir is not None else Path.home().resolve()
    eng = find_engine_root(engine_root)
    core_skills = discover_core_skills(eng)
    pack_skills = discover_pack_skills(eng, pack_ids=pack_ids)
    managed = dict(sorted({**core_skills, **pack_skills}.items()))

    agents_dst = home / ".agents" / "skills"
    claude_dst = home / ".claude" / "skills"
    changes: list[str] = []

    if not check:
        agents_dst.mkdir(parents=True, exist_ok=True)
        claude_dst.mkdir(parents=True, exist_ok=True)
        for skill_name, src_skill in managed.items():
            if _copy_skill_physical(src_skill, agents_dst / skill_name):
                changes.append(f"installed:.agents/skills/{skill_name}")
            if _copy_skill_physical(src_skill, claude_dst / skill_name):
                changes.append(f"installed:.claude/skills/{skill_name}")

    # Verify parity for every managed skill across source, ~/.agents/skills, and ~/.claude/skills.
    parity_violations: list[str] = []
    managed_agents_dirs: list[Path] = []
    managed_claude_dirs: list[Path] = []
    for skill_name, src_skill in managed.items():
        a_dir = agents_dst / skill_name
        c_dir = claude_dst / skill_name
        managed_agents_dirs.append(a_dir)
        managed_claude_dirs.append(c_dir)
        if not a_dir.is_dir():
            parity_violations.append(f"Missing global skill in .agents/skills: {skill_name}")
        elif not _trees_equal(src_skill, a_dir):
            parity_violations.append(
                f"Drift between engine source and .agents/skills/{skill_name}"
            )
        if not c_dir.is_dir():
            parity_violations.append(f"Missing global mirror in .claude/skills: {skill_name}")
        elif not _trees_equal(src_skill, c_dir):
            parity_violations.append(
                f"Drift between engine source and .claude/skills/{skill_name}"
            )

    g1 = CiGateResult(
        gate_id="CI-G1",
        name="Physical Mirror Parity (Global)",
        passed=len(parity_violations) == 0,
        status="passed" if not parity_violations else "failed",
        violations=parity_violations,
        details={"managed_skills": len(managed)},
    )

    managed_names = frozenset(managed.keys())
    existing_scan_dirs = [d for d in (*managed_agents_dirs, *managed_claude_dirs) if d.exists()]
    g2_violations: list[str] = []
    for root_dir in (agents_dst, claude_dst):
        if root_dir.is_symlink():
            g2_violations.append(f"Symlink directory forbidden: {root_dir}")
    if existing_scan_dirs:
        g2_scan = check_ci_g2_zero_symlinks(
            existing_scan_dirs[0], extra_dirs=existing_scan_dirs[1:]
        )
        g2_violations.extend(g2_scan.violations)
    elif parity_violations:
        g2_violations.append("No installed skill directories to scan for symlinks.")

    g2 = CiGateResult(
        gate_id="CI-G2",
        name="Zero Symlinks",
        passed=len(g2_violations) == 0,
        status="passed" if not g2_violations else "failed",
        violations=g2_violations,
        details={"scanned_skill_dirs": len(existing_scan_dirs)},
    )
    g3 = check_ci_g3_frontmatter_and_macros([agents_dst], only_skill_names=managed_names)
    g4 = check_ci_g4_flat_structure_and_naming(
        agents_dst, repo_root=None, only_skill_names=managed_names
    )
    g5 = check_ci_g5_size_budgets(None, [agents_dst], only_skill_names=managed_names)

    gates = {"CI-G1": g1, "CI-G2": g2, "CI-G3": g3, "CI-G4": g4, "CI-G5": g5}
    ok = all(g.passed for g in gates.values())
    return GlobalInstallReport(
        ok=ok,
        home_dir=home,
        agents_skills_dir=agents_dst,
        claude_skills_dir=claude_dst,
        check_only=check,
        skills=list(managed.keys()),
        changes=changes,
        gates=gates,
    )
