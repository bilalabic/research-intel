"""Declarative Domain Pack manifest schema (``packs/<pack-id>/pack.json``, v2.0.0)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer

from research_intel.schemas.common import (
    SCHEMA_VERSION,
    SEMVER_PATTERN,
    CapabilityGateId,
    KebabId,
    Locale,
    Sha256Hex,
)

DisclosureFormat = Literal["tubitak-uyz", "ieee", "elsevier", "generic"]
TemplateFormat = Literal["markdown", "docx", "csl", "latex", "json"]


class RulesCatalogEntry(BaseModel):
    """Versioned rule JSON file bundled in a Domain Pack."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    path: str = Field(..., pattern=r"^rules/.+\.json$")
    sha256: Sha256Hex


class WorkflowStageSpec(BaseModel):
    """Single stage inside a Domain Pack's optional ``workflow_stages`` graph."""

    model_config = ConfigDict(extra="forbid")

    id: KebabId
    title: str = Field(..., min_length=2)
    required_capability_gates: list[CapabilityGateId] = Field(default_factory=list)

    @field_validator("required_capability_gates")
    @classmethod
    def _unique_gates(cls, gates: list[CapabilityGateId]) -> list[CapabilityGateId]:
        if len(gates) != len(set(gates)):
            raise ValueError("required_capability_gates must not contain duplicates")
        return gates


class WorkflowStagesConfig(BaseModel):
    """Optional linear or cyclic workflow stage graph declared by a Domain Pack."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["linear", "cyclic"]
    stages: list[WorkflowStageSpec] = Field(..., min_length=1)


class PackSkillSpec(BaseModel):
    """Declarative skill entry materialized flat by ``ri install-skills``."""

    model_config = ConfigDict(extra="forbid")

    source_path: str = Field(..., pattern=r"^skills/[a-z0-9-]+/SKILL\.md$")
    materialized_name: str = Field(..., pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)+$", max_length=64)
    references: list[str] = Field(default_factory=list)

    @field_validator("references")
    @classmethod
    def _validate_ref_paths(cls, refs: list[str]) -> list[str]:
        import re

        pat = re.compile(r"^references/[a-z0-9-]+\.md$")
        for ref in refs:
            if not pat.match(ref):
                raise ValueError(f"Invalid pack skill reference path: {ref!r}")
        return refs


class PackTemplateSpec(BaseModel):
    """Template asset declared by a Domain Pack."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    path: str = Field(..., pattern=r"^templates/.+$")
    format: TemplateFormat
    sha256: Sha256Hex | None = None


class PackValidatorSpec(BaseModel):
    """Deterministic Python validator entry point bound to a capability gate."""

    model_config = ConfigDict(extra="forbid")

    id: KebabId
    entry_point: str = Field(
        ...,
        pattern=r"^research_intel\.packs\.[a-zA-Z0-9_.]+:[a-zA-Z][a-zA-Z0-9_]*$",
    )
    gate: CapabilityGateId
    fail_closed: bool


class PackRubricSpec(BaseModel):
    """Checklist or review rubric bundled in a Domain Pack."""

    model_config = ConfigDict(extra="forbid")

    id: KebabId
    path: str = Field(..., pattern=r"^checklists/.+\.(md|json)$")


class DisclosurePolicy(BaseModel):
    """AI/ÜYZ disclosure policy for a Domain Pack."""

    model_config = ConfigDict(extra="forbid")

    required: bool = True
    default_format: DisclosureFormat = "generic"
    standard_ref: str | None = None

    @model_serializer(mode="wrap")
    def _omit_none_standard_ref(self, handler: Any) -> dict[str, Any]:
        raw = handler(self)
        if raw.get("standard_ref") is None:
            raw.pop("standard_ref", None)
        return raw


class SectionEquivalenceRule(BaseModel):
    """Semantic cross-document section mapping rule (fixes legacy BUG-07)."""

    model_config = ConfigDict(extra="forbid")

    role: str = Field(..., min_length=1)
    label: str = Field(..., min_length=1)
    document_patterns: dict[str, list[str]] = Field(..., min_length=1)
    title_keywords: list[str] = Field(default_factory=list)


class PackManifest(BaseModel):
    """Canonical ``packs/<pack-id>/pack.json`` model matching ``pack.schema.json`` v2.0.0."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    pack_id: KebabId
    display_name: str = Field(..., min_length=2, max_length=120)
    version: str = Field(..., pattern=SEMVER_PATTERN)
    engine_compat: str = Field(..., min_length=3)
    supported_locales: list[Locale] = Field(..., min_length=1)
    default_rules: str = Field(..., pattern=r"^rules/.+\.json$")
    rules_catalog: list[RulesCatalogEntry] = Field(default_factory=list)
    workflow_stages: WorkflowStagesConfig | None = None
    skills: list[PackSkillSpec] = Field(default_factory=list)
    templates: list[PackTemplateSpec] = Field(default_factory=list)
    validators: list[PackValidatorSpec] = Field(default_factory=list)
    rubrics: list[PackRubricSpec] = Field(default_factory=list)
    disclosure_policy: DisclosurePolicy | None = None
    section_equivalence_map: list[SectionEquivalenceRule] = Field(default_factory=list)

    @field_validator("supported_locales")
    @classmethod
    def _unique_locales(cls, locales: list[Locale]) -> list[Locale]:
        if len(locales) != len(set(locales)):
            raise ValueError("supported_locales must not contain duplicate entries")
        return locales

    @model_serializer(mode="wrap")
    def _omit_optional_empties(self, handler: Any) -> dict[str, Any]:
        raw = handler(self)
        if raw.get("workflow_stages") is None:
            raw.pop("workflow_stages", None)
        if raw.get("disclosure_policy") is None:
            raw.pop("disclosure_policy", None)
        if not raw.get("section_equivalence_map"):
            raw.pop("section_equivalence_map", None)
        return raw
