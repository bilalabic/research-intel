"""Optional 3-target deterministic role compiler (ADR-007 / CI-G7).

Compiles canonical neutral role specifications under ``specs/roles/*.yaml`` into:
1. Claude Code: ``.claude/agents/<role>.md`` (camelCase YAML frontmatter + ``disallowedTools``)
2. Google Antigravity: ``.agents/agents/<role>.md`` (``subagent: true``, ``mainAgent: false``,
   strict fail-closed Antigravity tool allowlist)
3. OpenAI Codex: ``.codex/agents/<role>.toml`` (stdlib ``tomllib``-verified TOML with explicit
   sandbox-inheritance guard in ``developer_instructions``)

All outputs are pure UTF-8 (no BOM), pure LF, deterministic, and strictly zero-symlink.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from research_intel.adapters.ci_gates import parse_frontmatter
from research_intel.core.cli_helpers import bundled_assets_root
from research_intel.core.io_utils import read_text_utf8, sha256_bytes, write_text_utf8
from research_intel.schemas.common import KEBAB_ID_PATTERN, SCHEMA_VERSION, ExitCode

CapabilityProfile = Literal["read_only", "read_only_cli", "packet_write_cli", "workspace_write"]
TargetPlatform = Literal["claude_code", "antigravity", "codex"]
ModelTier = Literal["fast", "balanced", "deep"]
CodexReasoningEffort = Literal["low", "medium", "high", "xhigh"]

VERIFIED_MODEL_TIERS: frozenset[str] = frozenset({"fast", "balanced", "deep"})
VERIFIED_CODEX_REASONING_EFFORTS: frozenset[str] = frozenset({"low", "medium", "high", "xhigh"})
VERIFIED_ANTIGRAVITY_MODELS: frozenset[str] = frozenset({"flash_lite", "flash", "inherit", "pro"})
VERIFIED_CLAUDE_MODEL_ALIASES: frozenset[str] = frozenset({"haiku", "sonnet", "opus", "inherit"})

_CLAUDE_MODEL_ID_RE: re.Pattern[str] = re.compile(r"^claude-[a-z0-9][a-z0-9.-]{1,63}\Z")
_CODEX_MODEL_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{1,127}\Z")

_TIER_TO_CLAUDE_MODEL: dict[str, str] = {
    "fast": "haiku",
    "balanced": "sonnet",
    "deep": "opus",
}
_TIER_TO_ANTIGRAVITY_MODEL: dict[str, str] = {
    "fast": "flash",
    "balanced": "inherit",
    "deep": "pro",
}
_TIER_TO_CODEX_EFFORT: dict[str, str] = {
    "fast": "low",
    "balanced": "medium",
    "deep": "high",
}

# Verified Google Antigravity native tool allowlist (fail-closed — ADR-007 / CI-G7).
VERIFIED_ANTIGRAVITY_TOOLS: frozenset[str] = frozenset(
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

# Verified Claude Code subagent tool allowlist (camelCase tool names).
VERIFIED_CLAUDE_TOOLS: frozenset[str] = frozenset(
    {
        "Read",
        "Grep",
        "Glob",
        "Bash",
        "Edit",
        "Write",
        "WebFetch",
        "WebSearch",
        "NotebookEdit",
        "Task",
        "TodoWrite",
    }
)

_KEBAB_RE: re.Pattern[str] = re.compile(KEBAB_ID_PATTERN)

_DEFAULT_ANTIGRAVITY_TOOLS: dict[CapabilityProfile, tuple[str, ...]] = {
    "read_only": ("read_file", "send_message"),
    "read_only_cli": ("read_file", "run_command", "send_message"),
    "packet_write_cli": ("read_file", "write_file", "run_command", "send_message"),
    "workspace_write": ("read_file", "edit_file", "write_file", "run_command", "send_message"),
}

_FORBIDDEN_ANTIGRAVITY_BY_PROFILE: dict[CapabilityProfile, frozenset[str]] = {
    "read_only": frozenset({"edit_file", "write_file", "run_command", "manage_task"}),
    "read_only_cli": frozenset({"edit_file", "write_file"}),
    "packet_write_cli": frozenset({"edit_file"}),
    "workspace_write": frozenset(),
}

_DEFAULT_CLAUDE_TOOLS: dict[CapabilityProfile, tuple[str, ...]] = {
    "read_only": ("Read", "Grep", "Glob"),
    "read_only_cli": ("Read", "Grep", "Glob", "Bash"),
    "packet_write_cli": ("Read", "Grep", "Glob", "Write", "Bash"),
    "workspace_write": ("Read", "Grep", "Glob", "Edit", "Write", "Bash"),
}

_REQUIRED_CLAUDE_DISALLOWED: dict[CapabilityProfile, tuple[str, ...]] = {
    "read_only": ("Edit", "Write", "Bash"),
    "read_only_cli": ("Edit", "Write"),
    "packet_write_cli": ("Edit",),
    "workspace_write": (),
}

_FORBIDDEN_CLAUDE_BY_PROFILE: dict[CapabilityProfile, frozenset[str]] = {
    "read_only": frozenset({"Edit", "Write", "Bash", "NotebookEdit"}),
    "read_only_cli": frozenset({"Edit", "Write", "NotebookEdit"}),
    "packet_write_cli": frozenset({"Edit", "NotebookEdit"}),
    "workspace_write": frozenset(),
}


class RoleCompilationError(Exception):
    """Fail-closed role specification or compilation error (default exit code 4)."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "ROLE_COMPILATION_ERROR",
        exit_code: ExitCode = ExitCode.GATE_BLOCKED,
        role_name: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.role_name = role_name
        self.details = dict(details or {})


def _dedupe_preserve_order(items: list[str] | tuple[str, ...]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


class RoleSpec(BaseModel):
    """Canonical host-neutral subagent role specification (``specs/roles/<role>.yaml``)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    name: str = Field(..., min_length=2, max_length=64)
    description: str = Field(..., min_length=1, max_length=1000)
    capability_profile: CapabilityProfile
    instructions_file: str = Field(..., min_length=1, max_length=256)
    model_tier: str = "balanced"
    claude_model: str | None = None
    antigravity_model: str | None = None
    codex_model: str | None = None
    codex_reasoning_effort: str | None = None
    antigravity_tools: list[str] | None = None
    claude_tools: list[str] | None = None
    claude_disallowed_tools: list[str] | None = None
    sandbox_note: str | None = None

    @field_validator("model_tier", mode="before")
    @classmethod
    def _validate_model_tier(cls, value: Any) -> str:
        if not isinstance(value, str) or value not in VERIFIED_MODEL_TIERS:
            raise RoleCompilationError(
                f"Invalid model_tier {value!r}; allowed tiers are strictly "
                f"{sorted(VERIFIED_MODEL_TIERS)}.",
                code="INVALID_MODEL_TIER",
                exit_code=ExitCode.GATE_BLOCKED,
                details={
                    "model_tier": value,
                    "allowed_tiers": sorted(VERIFIED_MODEL_TIERS),
                },
            )
        return value

    @field_validator("claude_model", mode="before")
    @classmethod
    def _validate_claude_model(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or (
            value not in VERIFIED_CLAUDE_MODEL_ALIASES and not _CLAUDE_MODEL_ID_RE.match(value)
        ):
            raise RoleCompilationError(
                f"Invalid claude_model {value!r}; expected one of "
                f"{sorted(VERIFIED_CLAUDE_MODEL_ALIASES)} or explicit Claude ID matching "
                r"'^claude-[a-z0-9][a-z0-9.-]{1,63}$'.",
                code="INVALID_MODEL_CONFIG",
                exit_code=ExitCode.GATE_BLOCKED,
                details={
                    "claude_model": value,
                    "allowed_aliases": sorted(VERIFIED_CLAUDE_MODEL_ALIASES),
                },
            )
        return value

    @field_validator("antigravity_model", mode="before")
    @classmethod
    def _validate_antigravity_model(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or value not in VERIFIED_ANTIGRAVITY_MODELS:
            raise RoleCompilationError(
                f"Invalid antigravity_model {value!r}; allowed models are strictly "
                f"{sorted(VERIFIED_ANTIGRAVITY_MODELS)}.",
                code="INVALID_MODEL_CONFIG",
                exit_code=ExitCode.GATE_BLOCKED,
                details={
                    "antigravity_model": value,
                    "allowed_models": sorted(VERIFIED_ANTIGRAVITY_MODELS),
                },
            )
        return value

    @field_validator("codex_model", mode="before")
    @classmethod
    def _validate_codex_model(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not _CODEX_MODEL_ID_RE.match(value):
            raise RoleCompilationError(
                f"Invalid codex_model {value!r}; must match "
                r"'^[A-Za-z0-9][A-Za-z0-9._:-]{1,127}$'.",
                code="INVALID_MODEL_CONFIG",
                exit_code=ExitCode.GATE_BLOCKED,
                details={"codex_model": value},
            )
        return value

    @field_validator("codex_reasoning_effort", mode="before")
    @classmethod
    def _validate_codex_reasoning_effort(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or value not in VERIFIED_CODEX_REASONING_EFFORTS:
            raise RoleCompilationError(
                f"Invalid codex_reasoning_effort {value!r}; allowed values are strictly "
                f"{sorted(VERIFIED_CODEX_REASONING_EFFORTS)}.",
                code="INVALID_MODEL_CONFIG",
                exit_code=ExitCode.GATE_BLOCKED,
                details={
                    "codex_reasoning_effort": value,
                    "allowed_efforts": sorted(VERIFIED_CODEX_REASONING_EFFORTS),
                },
            )
        return value

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not _KEBAB_RE.match(cleaned):
            raise ValueError(
                f"Role name {value!r} must be lowercase kebab-case ({KEBAB_ID_PATTERN})."
            )
        return cleaned

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Role description must not be empty.")
        return cleaned

    @field_validator("instructions_file")
    @classmethod
    def _validate_instructions_file(cls, value: str) -> str:
        cleaned = value.strip().replace("\\", "/")
        if not cleaned:
            raise ValueError("instructions_file must not be empty.")
        if cleaned.startswith("/") or ":" in cleaned:
            raise RoleCompilationError(
                f"instructions_file must be a relative path, got {value!r}.",
                code="INVALID_INSTRUCTIONS_PATH",
                details={"instructions_file": value},
            )
        parts = [part for part in cleaned.split("/") if part]
        if any(part == ".." for part in parts):
            raise RoleCompilationError(
                f"Path traversal ('..') is forbidden in instructions_file: {value!r}.",
                code="INVALID_INSTRUCTIONS_PATH",
                details={"instructions_file": value},
            )
        return "/".join(parts)

    @model_validator(mode="after")
    def _validate_tool_allowlists_and_profile(self) -> RoleSpec:
        # Validate Antigravity tools fail-closed against VERIFIED_ANTIGRAVITY_TOOLS.
        if self.antigravity_tools is not None:
            if not self.antigravity_tools:
                raise RoleCompilationError(
                    f"Role '{self.name}': antigravity_tools must not be an empty list.",
                    code="INVALID_ANTIGRAVITY_TOOL",
                    role_name=self.name,
                )
            unknown_ag = [t for t in self.antigravity_tools if t not in VERIFIED_ANTIGRAVITY_TOOLS]
            if unknown_ag:
                raise RoleCompilationError(
                    f"Role '{self.name}': unknown Antigravity tool(s) {unknown_ag!r}; "
                    f"allowed tools are strictly {sorted(VERIFIED_ANTIGRAVITY_TOOLS)}.",
                    code="INVALID_ANTIGRAVITY_TOOL",
                    role_name=self.name,
                    details={
                        "unknown_tools": unknown_ag,
                        "allowed_tools": sorted(VERIFIED_ANTIGRAVITY_TOOLS),
                    },
                )
            forbidden_ag = [
                t
                for t in self.antigravity_tools
                if t in _FORBIDDEN_ANTIGRAVITY_BY_PROFILE[self.capability_profile]
            ]
            if forbidden_ag:
                raise RoleCompilationError(
                    f"Role '{self.name}' with capability_profile '{self.capability_profile}' "
                    f"cannot declare Antigravity tool(s) {forbidden_ag!r}.",
                    code="PROFILE_TOOL_VIOLATION",
                    role_name=self.name,
                    details={
                        "capability_profile": self.capability_profile,
                        "forbidden_tools": forbidden_ag,
                    },
                )

        # Validate Claude tools against VERIFIED_CLAUDE_TOOLS and profile.
        if self.claude_tools is not None:
            if not self.claude_tools:
                raise RoleCompilationError(
                    f"Role '{self.name}': claude_tools must not be an empty list.",
                    code="INVALID_CLAUDE_TOOL",
                    role_name=self.name,
                )
            unknown_cl = [t for t in self.claude_tools if t not in VERIFIED_CLAUDE_TOOLS]
            if unknown_cl:
                raise RoleCompilationError(
                    f"Role '{self.name}': unknown Claude tool(s) {unknown_cl!r}; "
                    f"allowed tools are {sorted(VERIFIED_CLAUDE_TOOLS)}.",
                    code="INVALID_CLAUDE_TOOL",
                    role_name=self.name,
                    details={
                        "unknown_tools": unknown_cl,
                        "allowed_tools": sorted(VERIFIED_CLAUDE_TOOLS),
                    },
                )
            forbidden_cl = [
                t
                for t in self.claude_tools
                if t in _FORBIDDEN_CLAUDE_BY_PROFILE[self.capability_profile]
            ]
            if forbidden_cl:
                raise RoleCompilationError(
                    f"Role '{self.name}' with capability_profile '{self.capability_profile}' "
                    f"cannot declare Claude tool(s) {forbidden_cl!r}.",
                    code="PROFILE_TOOL_VIOLATION",
                    role_name=self.name,
                    details={
                        "capability_profile": self.capability_profile,
                        "forbidden_tools": forbidden_cl,
                    },
                )

        if self.claude_disallowed_tools is not None:
            unknown_dis = [
                t for t in self.claude_disallowed_tools if t not in VERIFIED_CLAUDE_TOOLS
            ]
            if unknown_dis:
                raise RoleCompilationError(
                    f"Role '{self.name}': unknown Claude disallowed tool(s) {unknown_dis!r}.",
                    code="INVALID_CLAUDE_TOOL",
                    role_name=self.name,
                    details={"unknown_tools": unknown_dis},
                )

        # Ensure resolved Claude allowed and disallowed sets never overlap.
        cl_tools, cl_disallowed = self.resolved_claude_tools()
        overlap = sorted(set(cl_tools) & set(cl_disallowed))
        if overlap:
            raise RoleCompilationError(
                f"Role '{self.name}': Claude tools {overlap!r} appear in both "
                "tools and disallowedTools.",
                code="PROFILE_TOOL_VIOLATION",
                role_name=self.name,
                details={"overlap": overlap},
            )
        return self

    def resolved_antigravity_tools(self) -> list[str]:
        """Return deterministic, validated Antigravity tool list for this role."""
        raw = (
            self.antigravity_tools
            if self.antigravity_tools is not None
            else _DEFAULT_ANTIGRAVITY_TOOLS[self.capability_profile]
        )
        tools = _dedupe_preserve_order(raw)
        unknown = [t for t in tools if t not in VERIFIED_ANTIGRAVITY_TOOLS]
        if unknown:
            raise RoleCompilationError(
                f"Role '{self.name}': unknown Antigravity tool(s) {unknown!r}.",
                code="INVALID_ANTIGRAVITY_TOOL",
                role_name=self.name,
                details={"unknown_tools": unknown},
            )
        return tools

    def resolved_claude_tools(self) -> tuple[list[str], list[str]]:
        """Return ``(tools, disallowed_tools)`` enforcing read-only profiles."""
        raw_tools = (
            self.claude_tools
            if self.claude_tools is not None
            else _DEFAULT_CLAUDE_TOOLS[self.capability_profile]
        )
        tools = _dedupe_preserve_order(raw_tools)
        required_disallowed = list(_REQUIRED_CLAUDE_DISALLOWED[self.capability_profile])
        extra_disallowed = list(self.claude_disallowed_tools or ())
        disallowed = _dedupe_preserve_order([*required_disallowed, *extra_disallowed])
        return tools, disallowed

    def resolved_claude_model(self) -> str:
        """Return deterministic Claude Code model alias or explicit ID for this role."""
        if self.claude_model is not None:
            return self.claude_model
        return _TIER_TO_CLAUDE_MODEL[self.model_tier]

    def resolved_antigravity_model(self) -> str:
        """Return deterministic Google Antigravity model selector for this role."""
        if self.antigravity_model is not None:
            return self.antigravity_model
        return _TIER_TO_ANTIGRAVITY_MODEL[self.model_tier]

    def resolved_codex_reasoning_effort(self) -> str:
        """Return deterministic OpenAI Codex ``model_reasoning_effort`` for this role."""
        if self.codex_reasoning_effort is not None:
            return self.codex_reasoning_effort
        return _TIER_TO_CODEX_EFFORT[self.model_tier]

    def resolved_codex_model(self) -> str | None:
        """Return explicit OpenAI Codex ``model`` override, or ``None`` (provider-agnostic)."""
        return self.codex_model


@dataclass(frozen=True)
class CompiledRoleTarget:
    """Metadata for one compiled host-specific role file."""

    role_name: str
    platform: TargetPlatform
    path: Path
    relative_path: str
    sha256: str
    status: str
    model_tier: str = "balanced"

    def to_dict(self) -> dict[str, Any]:
        return {
            "role_name": self.role_name,
            "platform": self.platform,
            "path": str(self.path),
            "relative_path": self.relative_path,
            "sha256": self.sha256,
            "status": self.status,
            "model_tier": self.model_tier,
        }


@dataclass(frozen=True)
class RoleCompileReport:
    """Result of ``compile_roles(...)`` for CLI reporting and CI-G7 verification."""

    ok: bool
    repo_root: Path
    out_root: Path
    check_only: bool
    roles: list[str]
    targets: list[CompiledRoleTarget]
    changes: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    manifest_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "repo_root": str(self.repo_root),
            "out_root": str(self.out_root),
            "check_only": self.check_only,
            "roles_count": len(self.roles),
            "roles": list(self.roles),
            "targets_count": len(self.targets),
            "targets": [t.to_dict() for t in self.targets],
            "changes": list(self.changes),
            "violations": list(self.violations),
            "manifest_sha256": self.manifest_sha256,
        }


def _assert_not_symlink(path: Path, *, label: str) -> None:
    if path.is_symlink():
        raise RoleCompilationError(
            f"Symlink forbidden ({label}): {path}",
            code="SYMLINK_FORBIDDEN",
            details={"path": str(path), "label": label},
        )


def _check_ancestors_no_symlink(path: Path, stop_at: Path) -> None:
    cur = path
    stop_resolved = stop_at.resolve()
    while True:
        _assert_not_symlink(cur, label="role_path")
        if cur.resolve() == stop_resolved or cur.parent == cur:
            break
        cur = cur.parent


def _resolve_instructions_path(repo_root: Path, spec_path: Path, instructions_file: str) -> Path:
    repo_resolved = repo_root.resolve()
    candidates = [
        spec_path.parent / instructions_file,
        repo_resolved / instructions_file,
    ]
    for candidate in candidates:
        resolved = candidate.resolve()
        try:
            resolved.relative_to(repo_resolved)
        except ValueError as exc:
            raise RoleCompilationError(
                f"Instructions path escapes repository root: {instructions_file!r}",
                code="INVALID_INSTRUCTIONS_PATH",
                details={"instructions_file": instructions_file},
            ) from exc
        if candidate.is_symlink():
            raise RoleCompilationError(
                f"Symlink instructions file forbidden: {candidate}",
                code="SYMLINK_FORBIDDEN",
                details={"path": str(candidate)},
            )
        if candidate.is_file():
            return candidate
    raise RoleCompilationError(
        f"Instructions file not found for spec '{spec_path.name}': {instructions_file!r}",
        code="INSTRUCTIONS_NOT_FOUND",
        details={"spec": spec_path.name, "instructions_file": instructions_file},
    )


def load_role_spec(spec_path: Path, repo_root: Path) -> tuple[RoleSpec, str]:
    """Load and strictly validate a ``specs/roles/<role>.yaml`` file and its prompt body."""
    _assert_not_symlink(spec_path, label="role_spec")
    try:
        raw_text = read_text_utf8(spec_path)
    except (OSError, UnicodeDecodeError) as exc:
        raise RoleCompilationError(
            f"Failed to read role spec '{spec_path.name}': {exc}",
            code="ROLE_SPEC_UNREADABLE",
            details={"spec": str(spec_path)},
        ) from exc

    try:
        loaded = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise RoleCompilationError(
            f"Invalid YAML in role spec '{spec_path.name}': {exc}",
            code="ROLE_SPEC_INVALID_YAML",
            details={"spec": str(spec_path)},
        ) from exc

    if not isinstance(loaded, dict):
        raise RoleCompilationError(
            f"Role spec '{spec_path.name}' must parse to a YAML mapping.",
            code="ROLE_SPEC_INVALID",
            details={"spec": str(spec_path)},
        )

    try:
        spec = RoleSpec.model_validate(loaded)
    except ValidationError as exc:
        raise RoleCompilationError(
            f"Role spec '{spec_path.name}' failed schema validation: {exc}",
            code="ROLE_SPEC_INVALID",
            details={
                "spec": spec_path.name,
                "validation_errors": exc.errors(include_url=False),
            },
        ) from exc

    if spec.name != spec_path.stem:
        raise RoleCompilationError(
            f"Role spec '{spec_path.name}': field name '{spec.name}' "
            f"must match filename stem '{spec_path.stem}'.",
            code="ROLE_NAME_MISMATCH",
            role_name=spec.name,
            details={"spec_stem": spec_path.stem, "spec_name": spec.name},
        )

    instructions_path = _resolve_instructions_path(repo_root, spec_path, spec.instructions_file)
    instructions = read_text_utf8(instructions_path).strip()
    if not instructions:
        raise RoleCompilationError(
            f"Role '{spec.name}': instructions file '{spec.instructions_file}' is empty.",
            code="EMPTY_INSTRUCTIONS",
            role_name=spec.name,
        )
    return spec, instructions


def _yaml_quoted(value: str) -> str:
    """Serialize a single-line string as a safe YAML double-quoted scalar."""
    return json.dumps(value, ensure_ascii=False)


def _toml_basic_string(value: str) -> str:
    """Serialize a single-line string as a valid TOML basic string."""
    return json.dumps(value, ensure_ascii=False)


def _toml_multiline_basic(value: str) -> str:
    """Serialize multi-line text as a lossless, spec-valid TOML multiline basic string."""
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    idx = 0
    length = len(normalized)
    while idx < length:
        ch = normalized[idx]
        if ch == "\\":
            out.append("\\\\")
            idx += 1
        elif ch == '"':
            end = idx
            while end < length and normalized[end] == '"':
                end += 1
            run_len = end - idx
            if run_len >= 2 or end == length:
                out.append('\\"' * run_len)
            else:
                out.append('"')
            idx = end
        elif ch in ("\n", "\t"):
            out.append(ch)
            idx += 1
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
            idx += 1
        else:
            out.append(ch)
            idx += 1
    body = "".join(out)
    return f'"""\n{body}"""'


def _codex_sandbox_guard(spec: RoleSpec) -> str:
    """Build explicit Codex sandbox-inheritance guard banner for ``developer_instructions``."""
    header = (
        f"[CODEX SANDBOX-INHERITANCE GUARD — CAPABILITY PROFILE: {spec.capability_profile} "
        f"| MODEL TIER: {spec.model_tier}]"
    )
    if spec.capability_profile == "read_only":
        guard = (
            f"{header}\n"
            "OpenAI Codex TOML subagents inherit the parent session's sandbox_mode, "
            "approval_policy, and mcp_servers and CANNOT downgrade them declaratively. "
            "You MUST strictly self-enforce read-only discipline: NEVER run mutating shell "
            "commands and NEVER edit, write, or delete any repository or workspace files."
        )
    elif spec.capability_profile == "read_only_cli":
        guard = (
            f"{header}\n"
            "OpenAI Codex TOML subagents inherit the parent session's sandbox_mode, "
            "approval_policy, and mcp_servers and CANNOT downgrade them declaratively. "
            "You MUST strictly self-enforce read-only workspace discipline: NEVER edit, "
            "overwrite, or delete manuscript drafts, sources/catalog.json, or canonical "
            "workspace files directly. Execute only read-only inspections and authorized "
            "`ri` CLI commands (writing transient packets strictly under `.research/` "
            "when required by the CLI contract)."
        )
    elif spec.capability_profile == "packet_write_cli":
        guard = (
            f"{header}\n"
            "OpenAI Codex TOML subagents inherit the parent session's sandbox_mode, "
            "approval_policy, and mcp_servers and CANNOT downgrade them declaratively. "
            "You MUST strictly self-enforce packet-write-only discipline: file writes are "
            "restricted SOLELY to transient JSON artifacts under `.research/` (such as "
            "`.research/screening/`, `.research/entailment/`, `.research/citation_context/`, "
            "`.research/drift/`, or `.research/tmp/`). NEVER edit, overwrite, or delete "
            "canonical workspace files (`workspace.json`, `sources/`, `knowledge/`, `state/`) "
            "or manuscripts (`outputs/`)."
        )
    else:
        guard = (
            f"{header}\n"
            "OpenAI Codex TOML subagents inherit the parent session's sandbox_mode, "
            "approval_policy, and mcp_servers. Restrict writes strictly to authorized "
            "workspace files and `.research/` temporary artifacts; never mutate `.git/`, "
            "`.agents/`, `.claude/`, or `.codex/` outside explicit tooling contracts."
        )
    if spec.sandbox_note and spec.sandbox_note.strip():
        guard = f"{guard}\n{spec.sandbox_note.strip()}"
    return guard


def render_claude_agent(spec: RoleSpec, instructions: str) -> str:
    """Render deterministic Claude Code subagent Markdown (``.claude/agents/<role>.md``)."""
    tools, disallowed = spec.resolved_claude_tools()
    claude_model = spec.resolved_claude_model()
    lines = [
        "---",
        f"name: {spec.name}",
        f"description: {_yaml_quoted(spec.description)}",
        f"model: {claude_model}",
        f"tools: {', '.join(tools)}",
    ]
    if disallowed:
        lines.append(f"disallowedTools: {', '.join(disallowed)}")
    lines.extend(
        [
            "---",
            "",
            (
                f"<!-- Generated by `ri compile-roles` from specs/roles/{spec.name}.yaml "
                f"(model_tier={spec.model_tier}; do not hand-edit). -->"
            ),
            "",
            instructions.strip(),
            "",
        ]
    )
    rendered = "\n".join(lines)
    meta, _body, err = parse_frontmatter(rendered)
    if (
        err is not None
        or meta is None
        or meta.get("name") != spec.name
        or meta.get("model") != claude_model
    ):
        raise RoleCompilationError(
            f"Compiled Claude Code agent for '{spec.name}' produced invalid frontmatter: {err}",
            code="RENDER_VALIDATION_ERROR",
            role_name=spec.name,
        )
    return rendered


def render_antigravity_agent(spec: RoleSpec, instructions: str) -> str:
    """Render deterministic Google Antigravity subagent Markdown (``.agents/agents/<role>.md``)."""
    ag_tools = spec.resolved_antigravity_tools()
    ag_model = spec.resolved_antigravity_model()
    lines = [
        "---",
        f"name: {spec.name}",
        f"description: {_yaml_quoted(spec.description)}",
        f"model: {ag_model}",
        "subagent: true",
        "mainAgent: false",
        "tools:",
        *(f"  - {tool}" for tool in ag_tools),
        "---",
        "",
        (
            f"<!-- Generated by `ri compile-roles` from specs/roles/{spec.name}.yaml "
            f"(model_tier={spec.model_tier}; do not hand-edit). -->"
        ),
        "",
        instructions.strip(),
        "",
    ]
    rendered = "\n".join(lines)
    meta, _body, err = parse_frontmatter(rendered)
    if err is not None or meta is None:
        raise RoleCompilationError(
            f"Compiled Antigravity agent for '{spec.name}' produced invalid frontmatter: {err}",
            code="RENDER_VALIDATION_ERROR",
            role_name=spec.name,
        )
    parsed_tools = meta.get("tools")
    if (
        meta.get("name") != spec.name
        or meta.get("model") != ag_model
        or meta.get("model") not in VERIFIED_ANTIGRAVITY_MODELS
        or meta.get("subagent") is not True
        or meta.get("mainAgent") is not False
        or not isinstance(parsed_tools, list)
        or any(t not in VERIFIED_ANTIGRAVITY_TOOLS for t in parsed_tools)
    ):
        raise RoleCompilationError(
            f"Compiled Antigravity agent for '{spec.name}' failed post-render invariant check.",
            code="RENDER_VALIDATION_ERROR",
            role_name=spec.name,
        )
    return rendered


def render_codex_agent(spec: RoleSpec, instructions: str) -> str:
    """Render deterministic OpenAI Codex subagent TOML (``.codex/agents/<role>.toml``)."""
    effort = spec.resolved_codex_reasoning_effort()
    codex_model = spec.resolved_codex_model()
    full_instructions = f"{_codex_sandbox_guard(spec)}\n\n{instructions.strip()}\n"
    toml_lines = [
        (
            f"# Generated by 'ri compile-roles' from specs/roles/{spec.name}.yaml "
            f"(model_tier={spec.model_tier}; do not hand-edit)."
        ),
        f"name = {_toml_basic_string(spec.name)}",
        f"description = {_toml_basic_string(spec.description)}",
    ]
    if codex_model is not None:
        toml_lines.append(f"model = {_toml_basic_string(codex_model)}")
    toml_lines.append(f"model_reasoning_effort = {_toml_basic_string(effort)}")
    toml_lines.append(f"developer_instructions = {_toml_multiline_basic(full_instructions)}")
    rendered = "\n".join(toml_lines) + "\n"
    try:
        parsed = tomllib.loads(rendered)
    except tomllib.TOMLDecodeError as exc:
        raise RoleCompilationError(
            f"Compiled Codex TOML for '{spec.name}' failed tomllib.loads(): {exc}",
            code="INVALID_CODEX_TOML",
            role_name=spec.name,
        ) from exc
    expected_model_ok = (
        parsed.get("model") == codex_model if codex_model is not None else "model" not in parsed
    )
    if (
        parsed.get("name") != spec.name
        or parsed.get("description") != spec.description
        or parsed.get("model_reasoning_effort") != effort
        or not expected_model_ok
        or parsed.get("developer_instructions") != full_instructions
    ):
        raise RoleCompilationError(
            f"Compiled Codex TOML for '{spec.name}' failed round-trip integrity verification.",
            code="INVALID_CODEX_TOML",
            role_name=spec.name,
        )
    return rendered


def _compute_targets_manifest_sha256(targets: list[CompiledRoleTarget]) -> str:
    canonical = sorted((t.relative_path, t.sha256) for t in targets)
    raw = json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return sha256_bytes(raw)


def find_roles_root(hint: Path | str | None = None) -> Path:
    """Locate a root directory containing ``specs/roles/`` (source checkout or wheel _bundled)."""
    candidates: list[Path] = []
    if hint is not None:
        candidates.append(Path(hint).resolve())

    here = Path(__file__).resolve()
    candidates.extend(here.parents)

    cwd = Path.cwd().resolve()
    candidates.append(cwd)
    candidates.extend(cwd.parents)

    bundled = bundled_assets_root()
    if bundled is not None:
        candidates.append(bundled)

    seen: set[Path] = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        if (cand / "specs" / "roles").is_dir():
            return cand

    raise FileNotFoundError(
        "Could not locate Research Intelligence role specs directory ('specs/roles/')."
    )


def discover_role_specs(repo_root: Path | str) -> list[Path]:
    """Return sorted ``specs/roles/*.yaml`` / ``*.yml`` paths under ``repo_root``."""
    raw_root = Path(repo_root)
    _assert_not_symlink(raw_root, label="repo_root")
    root = raw_root.resolve()
    roles_dir = root / "specs" / "roles"
    if not roles_dir.exists() and not roles_dir.is_symlink():
        return []
    _assert_not_symlink(roles_dir, label="specs/roles")
    if not roles_dir.is_dir():
        raise RoleCompilationError(
            f"Expected directory at {roles_dir}, found non-directory.",
            code="INVALID_ROLES_DIR",
        )
    return sorted(
        p
        for p in roles_dir.iterdir()
        if p.suffix.lower() in {".yaml", ".yml"} and (p.is_file() or p.is_symlink())
    )


def compile_roles(
    repo_root: Path | str,
    *,
    out_root: Path | str | None = None,
    check: bool = False,
    dry_run: bool = False,
) -> RoleCompileReport:
    """Compile all ``specs/roles/*.yaml`` specs deterministically into 3 host targets.

    Args:
        repo_root: Repository root containing ``specs/roles/*.yaml``.
        out_root: Optional output root directory (defaults to ``repo_root``).
        check: If ``True``, perform zero writes and verify byte-for-byte freshness
            and zero-symlink compliance for every generated target.
        dry_run: If ``True``, perform zero writes and return planned creation/update
            actions in ``changes`` without failing on missing targets.

    Raises:
        RoleCompilationError: On invalid YAML/schema, unknown/typo Antigravity tools,
            profile violations, path traversal, or forbidden symlinks (exit code 4).
    """
    raw_root = Path(repo_root)
    _assert_not_symlink(raw_root, label="repo_root")
    root = raw_root.resolve()
    if out_root is not None:
        raw_out = Path(out_root)
        _assert_not_symlink(raw_out, label="out_root")
        target_root = raw_out.resolve()
    else:
        target_root = root

    spec_paths = discover_role_specs(root)
    if not spec_paths:
        return RoleCompileReport(
            ok=True,
            repo_root=root,
            out_root=target_root,
            check_only=check or dry_run,
            roles=[],
            targets=[],
            changes=[],
            violations=[],
            manifest_sha256=_compute_targets_manifest_sha256([]),
        )

    roles: list[str] = []
    targets: list[CompiledRoleTarget] = []
    changes: list[str] = []
    violations: list[str] = []

    # Check agent parent directories for symlinks up front.
    for rel_dir in (
        Path(".claude") / "agents",
        Path(".agents") / "agents",
        Path(".codex") / "agents",
    ):
        cand_dir = target_root / rel_dir
        if cand_dir.parent.exists() or cand_dir.parent.is_symlink():
            _assert_not_symlink(cand_dir.parent, label=rel_dir.parent.as_posix())
        if cand_dir.exists() or cand_dir.is_symlink():
            _assert_not_symlink(cand_dir, label=rel_dir.as_posix())

    for spec_path in spec_paths:
        spec, instructions = load_role_spec(spec_path, root)
        roles.append(spec.name)

        rendered_map: tuple[tuple[TargetPlatform, Path, str], ...] = (
            (
                "claude_code",
                target_root / ".claude" / "agents" / f"{spec.name}.md",
                render_claude_agent(spec, instructions),
            ),
            (
                "antigravity",
                target_root / ".agents" / "agents" / f"{spec.name}.md",
                render_antigravity_agent(spec, instructions),
            ),
            (
                "codex",
                target_root / ".codex" / "agents" / f"{spec.name}.toml",
                render_codex_agent(spec, instructions),
            ),
        )

        for platform, dst_path, expected_text in rendered_map:
            rel_posix = dst_path.relative_to(target_root).as_posix()
            expected_bytes = expected_text.encode("utf-8")
            expected_sha = sha256_bytes(expected_bytes)

            if dst_path.is_symlink():
                raise RoleCompilationError(
                    f"Symlink target forbidden: {rel_posix}",
                    code="SYMLINK_FORBIDDEN",
                    role_name=spec.name,
                    details={"path": rel_posix},
                )

            if dry_run:
                existed = dst_path.is_file()
                if existed and dst_path.read_bytes() == expected_bytes:
                    status = "unchanged"
                else:
                    action = "would-update" if existed else "would-create"
                    changes.append(f"{action}:{rel_posix}")
                    status = action
            elif check:
                if not dst_path.is_file():
                    violations.append(f"Missing compiled role target: {rel_posix}")
                    status = "missing"
                else:
                    actual_bytes = dst_path.read_bytes()
                    if actual_bytes != expected_bytes:
                        violations.append(f"Byte drift in compiled role target: {rel_posix}")
                        status = "drifted"
                    else:
                        status = "fresh"
            else:
                if dst_path.exists():
                    _check_ancestors_no_symlink(dst_path, target_root)
                existed = dst_path.is_file()
                if existed and dst_path.read_bytes() == expected_bytes:
                    status = "unchanged"
                else:
                    write_text_utf8(dst_path, expected_text, atomic=True)
                    action = "updated" if existed else "created"
                    changes.append(f"{action}:{rel_posix}")
                    status = action

            targets.append(
                CompiledRoleTarget(
                    role_name=spec.name,
                    platform=platform,
                    path=dst_path,
                    relative_path=rel_posix,
                    sha256=expected_sha,
                    status=status,
                    model_tier=spec.model_tier,
                )
            )

    manifest_sha = _compute_targets_manifest_sha256(targets)
    return RoleCompileReport(
        ok=len(violations) == 0,
        repo_root=root,
        out_root=target_root,
        check_only=check or dry_run,
        roles=roles,
        targets=targets,
        changes=changes,
        violations=violations,
        manifest_sha256=manifest_sha,
    )


__all__ = [
    "CapabilityProfile",
    "CodexReasoningEffort",
    "CompiledRoleTarget",
    "ModelTier",
    "RoleCompilationError",
    "RoleCompileReport",
    "RoleSpec",
    "TargetPlatform",
    "VERIFIED_ANTIGRAVITY_MODELS",
    "VERIFIED_ANTIGRAVITY_TOOLS",
    "VERIFIED_CLAUDE_MODEL_ALIASES",
    "VERIFIED_CLAUDE_TOOLS",
    "VERIFIED_CODEX_REASONING_EFFORTS",
    "VERIFIED_MODEL_TIERS",
    "compile_roles",
    "discover_role_specs",
    "find_roles_root",
    "load_role_spec",
    "render_antigravity_agent",
    "render_claude_agent",
    "render_codex_agent",
]
