"""Dual plugin packager: Agent Plugins v1.0.0 (Antigravity + Codex) & Claude Code Plugin.

Builds two deterministic, zero-symlink plugin bundles from the canonical skill tree:
1. ``<out_dir>/agent-plugin/`` — Agent Plugins v1.0.0 (root ``plugin.json`` + physical ``skills/``)
   for Google Antigravity and OpenAI Codex.
2. ``<out_dir>/claude-plugin/`` — Claude Code Plugin (``.claude-plugin/plugin.json`` +
   ``.claude-plugin/marketplace.json`` + physical ``skills/``) for Claude Code.

Also writes a deterministic ``<out_dir>/manifest.sha256.json`` inventory with per-file and
per-bundle SHA-256 digests and validates every emitted JSON manifest strictly via Pydantic v2.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from research_intel import __version__
from research_intel.adapters.sync import discover_core_skills, discover_pack_skills
from research_intel.core.io_utils import read_json, sha256_bytes, sha256_file, write_json
from research_intel.schemas.common import KEBAB_ID_PATTERN, SEMVER_PATTERN, ExitCode

AGENT_PLUGINS_SCHEMA_VERSION: Literal["1.0.0"] = "1.0.0"

_KEBAB_RE: re.Pattern[str] = re.compile(KEBAB_ID_PATTERN)
_SEMVER_RE: re.Pattern[str] = re.compile(SEMVER_PATTERN)
_REVERSE_DOMAIN_RE: re.Pattern[str] = re.compile(r"^[a-z0-9]+(?:\.[a-z0-9-]+)+$")
_WILDCARD_OR_REGEX_RE: re.Pattern[str] = re.compile(r"(\*|\?|\.\*|\.\+|\[.*\]|\^|\$)")

_DEFAULT_DESCRIPTION = (
    "Deterministic Research Intelligence Kit — evidence-grounded academic research OS"
)
_DEFAULT_AUTHOR = "Research Intelligence Kit Contributors"
_DEFAULT_KEYWORDS: tuple[str, ...] = (
    "research",
    "academic",
    "citations",
    "evidence",
    "reproducibility",
)


class PluginBuildError(Exception):
    """Structured error raised during dual plugin packaging."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "PLUGIN_BUILD_ERROR",
        exit_code: ExitCode = ExitCode.GATE_BLOCKED,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.details = dict(details or {})


def _validate_no_wildcards(paths: list[str], *, field_label: str) -> list[str]:
    if not paths:
        raise ValueError(f"{field_label} must contain at least one explicit skill path.")
    for item in paths:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field_label} entries must be non-empty strings.")
        if _WILDCARD_OR_REGEX_RE.search(item):
            raise ValueError(
                f"{field_label} entry {item!r} contains forbidden wildcard/regex characters "
                "(AGY-07 portability rule)."
            )
    return paths


class AgentPluginManifest(BaseModel):
    """Strict Agent Plugins v1.0.0 manifest (``<out_dir>/agent-plugin/plugin.json``)."""

    model_config = ConfigDict(extra="forbid")

    schemaVersion: Literal["1.0.0"] = AGENT_PLUGINS_SCHEMA_VERSION
    name: str = Field(..., min_length=2, max_length=64)
    version: str = Field(..., min_length=5, max_length=32)
    description: str = Field(..., min_length=1, max_length=1000)
    license: str = Field(default="MIT", min_length=1, max_length=64)
    skills: list[str] = Field(..., min_length=1)
    extensions: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not _KEBAB_RE.match(value):
            raise ValueError(f"Plugin name {value!r} must be kebab-case.")
        return value

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: str) -> str:
        if not _SEMVER_RE.match(value):
            raise ValueError(f"Plugin version {value!r} must be semantic version X.Y.Z.")
        return value

    @field_validator("skills")
    @classmethod
    def _check_skills(cls, value: list[str]) -> list[str]:
        return _validate_no_wildcards(value, field_label="skills")

    @field_validator("extensions")
    @classmethod
    def _check_extensions(cls, value: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        for key in value:
            if not _REVERSE_DOMAIN_RE.match(key):
                raise ValueError(
                    f"Extension key {key!r} must use reverse-domain notation "
                    "(e.g. 'com.google.antigravity', 'com.openai')."
                )
        return value


class ClaudePluginAuthor(BaseModel):
    """Author metadata block for Claude Code plugin and marketplace manifests."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=128)


class ClaudePluginManifest(BaseModel):
    """Strict Claude Code plugin manifest (``.claude-plugin/plugin.json``)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=2, max_length=64)
    version: str = Field(..., min_length=5, max_length=32)
    description: str = Field(..., min_length=1, max_length=1000)
    license: str = Field(default="MIT", min_length=1, max_length=64)
    author: ClaudePluginAuthor
    keywords: list[str] = Field(default_factory=list)
    skills: list[str] = Field(..., min_length=1)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not _KEBAB_RE.match(value):
            raise ValueError(f"Claude plugin name {value!r} must be kebab-case.")
        return value

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: str) -> str:
        if not _SEMVER_RE.match(value):
            raise ValueError(f"Claude plugin version {value!r} must be semantic version X.Y.Z.")
        return value

    @field_validator("skills")
    @classmethod
    def _check_skills(cls, value: list[str]) -> list[str]:
        _validate_no_wildcards(value, field_label="skills")
        for item in value:
            if not item.startswith("./skills/"):
                raise ValueError(
                    f"Claude plugin skill path {item!r} must be a relative './skills/<name>' path."
                )
        return value


class ClaudeMarketplaceMetadata(BaseModel):
    """Metadata block inside ``.claude-plugin/marketplace.json``."""

    model_config = ConfigDict(extra="forbid")

    description: str = Field(..., min_length=1, max_length=1000)
    version: str = Field(..., min_length=5, max_length=32)


class ClaudeMarketplacePluginEntry(BaseModel):
    """Single plugin entry inside ``.claude-plugin/marketplace.json``."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=2, max_length=64)
    source: str = Field(..., min_length=1, max_length=256)
    description: str = Field(..., min_length=1, max_length=1000)
    version: str = Field(..., min_length=5, max_length=32)
    license: str = Field(default="MIT", min_length=1, max_length=64)
    skills: list[str] = Field(..., min_length=1)

    @field_validator("skills")
    @classmethod
    def _check_skills(cls, value: list[str]) -> list[str]:
        return _validate_no_wildcards(value, field_label="marketplace.plugins[].skills")


class ClaudeMarketplaceManifest(BaseModel):
    """Strict Claude Code marketplace manifest (``.claude-plugin/marketplace.json``)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=2, max_length=80)
    owner: ClaudePluginAuthor
    metadata: ClaudeMarketplaceMetadata
    plugins: list[ClaudeMarketplacePluginEntry] = Field(..., min_length=1)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not _KEBAB_RE.match(value):
            raise ValueError(f"Marketplace name {value!r} must be kebab-case.")
        return value


@dataclass(frozen=True)
class ManifestFileEntry:
    """Single deterministic file entry inside a plugin bundle."""

    relative_path: str
    size_bytes: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class PluginBundleSummary:
    """Built artifact metadata and SHA-256 inventory for one plugin target."""

    bundle_id: str
    format: str
    target_hosts: list[str]
    bundle_dir: Path
    manifest_path: Path
    extra_manifest_paths: list[Path]
    file_count: int
    bundle_sha256: str
    files: list[ManifestFileEntry]

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "format": self.format,
            "target_hosts": list(self.target_hosts),
            "bundle_dir": str(self.bundle_dir),
            "manifest_path": str(self.manifest_path),
            "extra_manifest_paths": [str(p) for p in self.extra_manifest_paths],
            "file_count": self.file_count,
            "bundle_sha256": self.bundle_sha256,
            "files": [f.to_dict() for f in self.files],
        }


@dataclass(frozen=True)
class PluginBuildReport:
    """Result of ``build_plugins(...)`` covering both Agent Plugins v1.0.0 and Claude Code."""

    ok: bool
    repo_root: Path
    out_dir: Path
    plugin_name: str
    plugin_version: str
    pack_ids: list[str]
    skills: list[str]
    agent_plugin: PluginBundleSummary
    claude_plugin: PluginBundleSummary
    sha256_manifest_path: Path
    manifest_sha256: str
    violations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "repo_root": str(self.repo_root),
            "out_dir": str(self.out_dir),
            "plugin_name": self.plugin_name,
            "plugin_version": self.plugin_version,
            "pack_ids": list(self.pack_ids),
            "skills_count": len(self.skills),
            "skills": list(self.skills),
            "agent_plugin": self.agent_plugin.to_dict(),
            "claude_plugin": self.claude_plugin.to_dict(),
            "sha256_manifest_path": str(self.sha256_manifest_path),
            "manifest_sha256": self.manifest_sha256,
            "violations": list(self.violations),
        }


def _read_package_metadata(repo_root: Path) -> tuple[str, str, str, str]:
    """Read ``(name, version, description, license)`` from ``pyproject.toml`` with safe defaults."""
    name = "research-intel"
    version = __version__
    description = _DEFAULT_DESCRIPTION
    license_id = "MIT"

    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return name, version, description, license_id

    try:
        parsed = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return name, version, description, license_id

    project = parsed.get("project")
    if isinstance(project, dict):
        raw_name = project.get("name")
        if isinstance(raw_name, str) and _KEBAB_RE.match(raw_name.strip()):
            name = raw_name.strip()
        raw_ver = project.get("version")
        if isinstance(raw_ver, str) and _SEMVER_RE.match(raw_ver.strip()):
            version = raw_ver.strip()
        raw_desc = project.get("description")
        if isinstance(raw_desc, str) and raw_desc.strip():
            description = raw_desc.strip()
        raw_lic = project.get("license")
        if isinstance(raw_lic, str) and raw_lic.strip():
            license_id = raw_lic.strip()
        elif isinstance(raw_lic, dict) and isinstance(raw_lic.get("text"), str):
            license_id = raw_lic["text"].strip() or "MIT"

    return name, version, description, license_id


def _assert_no_symlinks_tree(root: Path, *, label: str) -> None:
    if root.is_symlink():
        raise PluginBuildError(
            f"Symlink forbidden ({label}): {root}",
            code="SYMLINK_FORBIDDEN",
            exit_code=ExitCode.GATE_BLOCKED,
            details={"path": str(root)},
        )
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        for entry_name in (*dirnames, *filenames):
            candidate = dp / entry_name
            if candidate.is_symlink():
                raise PluginBuildError(
                    f"Symlink forbidden inside {label}: {candidate}",
                    code="SYMLINK_FORBIDDEN",
                    exit_code=ExitCode.GATE_BLOCKED,
                    details={"path": str(candidate)},
                )


def _copy_skill_dir_physical(src_skill: Path, dst_skill: Path) -> None:
    """Physically copy a skill directory tree byte-for-byte with zero symlinks."""
    _assert_no_symlinks_tree(src_skill, label=f"skill:{src_skill.name}")
    dst_skill.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src_skill, followlinks=False):
        dp = Path(dirpath)
        rel_dir = dp.relative_to(src_skill)
        out_dir = dst_skill / rel_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        for dname in sorted(dirnames):
            (out_dir / dname).mkdir(parents=True, exist_ok=True)
        for fname in sorted(filenames):
            src_file = dp / fname
            dst_file = out_dir / fname
            shutil.copyfile(src_file, dst_file)


def _prepare_clean_bundle_dir(bundle_dir: Path) -> None:
    if bundle_dir.is_symlink():
        raise PluginBuildError(
            f"Refusing to write plugin bundle into symlinked directory: {bundle_dir}",
            code="SYMLINK_FORBIDDEN",
            exit_code=ExitCode.GATE_BLOCKED,
        )
    if bundle_dir.exists():
        _assert_no_symlinks_tree(bundle_dir, label=bundle_dir.name)
        shutil.rmtree(bundle_dir)
    bundle_dir.mkdir(parents=True, exist_ok=True)


def _inventory_bundle(bundle_dir: Path, *, label: str) -> tuple[list[ManifestFileEntry], str]:
    """Scan bundle files deterministically, asserting zero symlinks and computing SHA-256."""
    _assert_no_symlinks_tree(bundle_dir, label=label)
    rel_paths: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(bundle_dir, followlinks=False):
        dp = Path(dirpath)
        for fname in filenames:
            rel_paths.append((dp / fname).relative_to(bundle_dir))

    entries: list[ManifestFileEntry] = []
    for rel in sorted(rel_paths, key=lambda p: p.as_posix()):
        full = bundle_dir / rel
        entries.append(
            ManifestFileEntry(
                relative_path=rel.as_posix(),
                size_bytes=full.stat().st_size,
                sha256=sha256_file(full),
            )
        )

    canonical_digest_input = json.dumps(
        [(e.relative_path, e.sha256) for e in entries],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return entries, sha256_bytes(canonical_digest_input)


def _verify_manifest_skill_paths(
    bundle_dir: Path,
    skill_paths: Sequence[str],
    *,
    manifest_label: str,
) -> None:
    for rel_skill in skill_paths:
        cleaned = rel_skill[2:] if rel_skill.startswith("./") else rel_skill
        skill_dir = bundle_dir / cleaned
        if skill_dir.is_symlink() or not skill_dir.is_dir():
            raise PluginBuildError(
                f"{manifest_label}: referenced skill directory missing or symlinked: {rel_skill!r}",
                code="MANIFEST_VALIDATION_ERROR",
                exit_code=ExitCode.GATE_BLOCKED,
            )
        skill_md = skill_dir / "SKILL.md"
        if skill_md.is_symlink() or not skill_md.is_file():
            raise PluginBuildError(
                f"{manifest_label}: referenced skill missing SKILL.md: {rel_skill!r}",
                code="MANIFEST_VALIDATION_ERROR",
                exit_code=ExitCode.GATE_BLOCKED,
            )


def build_plugins(
    repo_root: Path | str,
    out_dir: Path | str,
    *,
    pack_ids: Sequence[str] | None = None,
) -> PluginBuildReport:
    """Build both Agent Plugins v1.0.0 and Claude Code Plugin bundles into ``out_dir``.

    Args:
        repo_root: Repository root containing ``.agents/skills/`` and optional ``packs/``.
        out_dir: Output directory where ``agent-plugin/``, ``claude-plugin/``, and
            ``manifest.sha256.json`` are written.
        pack_ids: Optional explicit pack IDs to include alongside Core skills. When ``None``,
            all packs under ``packs/`` are included; when ``[]``, only Core skills are packaged.

    Raises:
        PluginBuildError: On unknown pack IDs (exit 2), missing skills (exit 2), symlinks
            (exit 4), or manifest validation failures (exit 4).
    """
    raw_root = Path(repo_root)
    if raw_root.is_symlink():
        raise PluginBuildError(
            f"Refusing to build plugins from symlinked repository root: {raw_root}",
            code="SYMLINK_FORBIDDEN",
            exit_code=ExitCode.GATE_BLOCKED,
        )
    raw_out = Path(out_dir)
    if raw_out.is_symlink():
        raise PluginBuildError(
            f"Refusing to build plugins into symlinked output directory: {raw_out}",
            code="SYMLINK_FORBIDDEN",
            exit_code=ExitCode.GATE_BLOCKED,
        )
    root = raw_root.resolve()
    target_out = raw_out.resolve()

    try:
        core_skills = discover_core_skills(root)
        pack_skills = discover_pack_skills(root, pack_ids=pack_ids)
    except (FileNotFoundError, ValueError) as exc:
        raise PluginBuildError(
            str(exc),
            code="PLUGIN_SOURCE_ERROR",
            exit_code=ExitCode.USAGE_ERROR,
        ) from exc

    combined_skills = dict(sorted({**core_skills, **pack_skills}.items()))
    if not combined_skills:
        raise PluginBuildError(
            f"No skills found under {root / '.agents' / 'skills'} or {root / 'packs'}.",
            code="NO_SKILLS_FOUND",
            exit_code=ExitCode.USAGE_ERROR,
        )

    if pack_ids is not None:
        resolved_pack_ids = list(dict.fromkeys(pack_ids))
    else:
        packs_dir = root / "packs"
        resolved_pack_ids = (
            sorted(p.name for p in packs_dir.iterdir() if p.is_dir())
            if packs_dir.is_dir()
            else []
        )

    plugin_name, plugin_version, description, license_id = _read_package_metadata(root)
    skill_names = sorted(combined_skills.keys())

    target_out.mkdir(parents=True, exist_ok=True)
    agent_dir = target_out / "agent-plugin"
    claude_dir = target_out / "claude-plugin"
    _prepare_clean_bundle_dir(agent_dir)
    _prepare_clean_bundle_dir(claude_dir)

    # Physically copy all skills into both bundles (ZERO symlinks!).
    for skill_name, src_skill in combined_skills.items():
        _copy_skill_dir_physical(src_skill, agent_dir / "skills" / skill_name)
        _copy_skill_dir_physical(src_skill, claude_dir / "skills" / skill_name)

    # 1. Build & write Agent Plugins v1.0.0 manifest (Antigravity + Codex).
    agent_skill_refs = [f"skills/{name}" for name in skill_names]
    agent_manifest_model = AgentPluginManifest(
        schemaVersion=AGENT_PLUGINS_SCHEMA_VERSION,
        name=plugin_name,
        version=plugin_version,
        description=description,
        license=license_id,
        skills=agent_skill_refs,
        extensions={
            "com.google.antigravity": {
                "displayName": "Research Intelligence Kit",
                "skillsRoot": "skills",
                "cliBinary": "ri",
                "packs": resolved_pack_ids,
            },
            "com.openai": {
                "displayName": "Research Intelligence Kit",
                "skillsRoot": "skills",
                "cliBinary": "ri",
                "packs": resolved_pack_ids,
            },
        },
    )
    agent_manifest_path = agent_dir / "plugin.json"
    write_json(agent_manifest_path, agent_manifest_model, indent=2, atomic=True)

    # 2. Build & write Claude Code plugin + marketplace manifests.
    claude_skill_refs = [f"./skills/{name}" for name in skill_names]
    claude_manifest_model = ClaudePluginManifest(
        name=plugin_name,
        version=plugin_version,
        description=description,
        license=license_id,
        author=ClaudePluginAuthor(name=_DEFAULT_AUTHOR),
        keywords=list(_DEFAULT_KEYWORDS),
        skills=claude_skill_refs,
    )
    claude_manifest_path = claude_dir / ".claude-plugin" / "plugin.json"
    write_json(claude_manifest_path, claude_manifest_model, indent=2, atomic=True)

    marketplace_model = ClaudeMarketplaceManifest(
        name=f"{plugin_name}-marketplace",
        owner=ClaudePluginAuthor(name=_DEFAULT_AUTHOR),
        metadata=ClaudeMarketplaceMetadata(
            description=description,
            version=plugin_version,
        ),
        plugins=[
            ClaudeMarketplacePluginEntry(
                name=plugin_name,
                source="./",
                description=description,
                version=plugin_version,
                license=license_id,
                skills=claude_skill_refs,
            )
        ],
    )
    marketplace_path = claude_dir / ".claude-plugin" / "marketplace.json"
    write_json(marketplace_path, marketplace_model, indent=2, atomic=True)

    # 3. Strict post-write validation of all three emitted JSON manifests from disk.
    try:
        loaded_agent = AgentPluginManifest.model_validate(read_json(agent_manifest_path))
        loaded_claude = ClaudePluginManifest.model_validate(read_json(claude_manifest_path))
        loaded_market = ClaudeMarketplaceManifest.model_validate(read_json(marketplace_path))
    except (OSError, json.JSONDecodeError, ValidationError) as exc:
        raise PluginBuildError(
            f"Emitted plugin manifest failed strict JSON/schema validation: {exc}",
            code="MANIFEST_VALIDATION_ERROR",
            exit_code=ExitCode.GATE_BLOCKED,
        ) from exc

    _verify_manifest_skill_paths(
        agent_dir, loaded_agent.skills, manifest_label="agent-plugin/plugin.json"
    )
    _verify_manifest_skill_paths(
        claude_dir, loaded_claude.skills, manifest_label="claude-plugin/.claude-plugin/plugin.json"
    )
    for entry in loaded_market.plugins:
        _verify_manifest_skill_paths(
            claude_dir,
            entry.skills,
            manifest_label="claude-plugin/.claude-plugin/marketplace.json",
        )

    # 4. Deterministic file list & SHA-256 manifest inventory.
    agent_files, agent_sha = _inventory_bundle(agent_dir, label="agent-plugin")
    claude_files, claude_sha = _inventory_bundle(claude_dir, label="claude-plugin")

    agent_summary = PluginBundleSummary(
        bundle_id="agent-plugin",
        format="agent-plugins-v1.0.0",
        target_hosts=["antigravity", "codex"],
        bundle_dir=agent_dir,
        manifest_path=agent_manifest_path,
        extra_manifest_paths=[],
        file_count=len(agent_files),
        bundle_sha256=agent_sha,
        files=agent_files,
    )
    claude_summary = PluginBundleSummary(
        bundle_id="claude-plugin",
        format="claude-code-plugin",
        target_hosts=["claude-code"],
        bundle_dir=claude_dir,
        manifest_path=claude_manifest_path,
        extra_manifest_paths=[marketplace_path],
        file_count=len(claude_files),
        bundle_sha256=claude_sha,
        files=claude_files,
    )

    overall_digest_input = json.dumps(
        [
            ("agent-plugin", agent_sha),
            ("claude-plugin", claude_sha),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    manifest_sha = sha256_bytes(overall_digest_input)

    sha256_manifest_path = target_out / "manifest.sha256.json"
    sha256_payload = {
        "schema_version": "2.0.0",
        "plugin_name": plugin_name,
        "plugin_version": plugin_version,
        "license": license_id,
        "pack_ids": resolved_pack_ids,
        "skills": skill_names,
        "manifest_sha256": manifest_sha,
        "bundles": {
            "agent-plugin": {
                "format": agent_summary.format,
                "target_hosts": agent_summary.target_hosts,
                "bundle_sha256": agent_summary.bundle_sha256,
                "file_count": agent_summary.file_count,
                "files": [f.to_dict() for f in agent_summary.files],
            },
            "claude-plugin": {
                "format": claude_summary.format,
                "target_hosts": claude_summary.target_hosts,
                "bundle_sha256": claude_summary.bundle_sha256,
                "file_count": claude_summary.file_count,
                "files": [f.to_dict() for f in claude_summary.files],
            },
        },
    }
    write_json(sha256_manifest_path, sha256_payload, indent=2, atomic=True)

    return PluginBuildReport(
        ok=True,
        repo_root=root,
        out_dir=target_out,
        plugin_name=plugin_name,
        plugin_version=plugin_version,
        pack_ids=resolved_pack_ids,
        skills=skill_names,
        agent_plugin=agent_summary,
        claude_plugin=claude_summary,
        sha256_manifest_path=sha256_manifest_path,
        manifest_sha256=manifest_sha,
        violations=[],
    )


__all__ = [
    "AGENT_PLUGINS_SCHEMA_VERSION",
    "AgentPluginManifest",
    "ClaudeMarketplaceManifest",
    "ClaudeMarketplaceMetadata",
    "ClaudeMarketplacePluginEntry",
    "ClaudePluginAuthor",
    "ClaudePluginManifest",
    "ManifestFileEntry",
    "PluginBuildError",
    "PluginBuildReport",
    "PluginBundleSummary",
    "build_plugins",
]
