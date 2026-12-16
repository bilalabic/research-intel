"""Workspace manifest schema (``workspace.json``, v2.0.0)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from research_intel.schemas.common import (
    ORCID_PATTERN,
    SCHEMA_VERSION,
    SEMVER_PATTERN,
    IsoDatetime,
    KebabId,
    Locale,
    SkillDistributionMode,
    utc_now_iso,
)

ProjectType = Literal[
    "empirical_study",
    "software_system",
    "experiment_lab",
    "survey_field",
    "systematic_review",
    "theoretical_method",
    "mixed_methods",
]

ResearcherRole = Literal["lead", "co_researcher", "advisor", "reviewer"]


class ActivePackRef(BaseModel):
    """Reference to the active Domain Pack configured for a workspace."""

    model_config = ConfigDict(extra="forbid")

    pack_id: KebabId
    pack_version: str = Field(..., pattern=SEMVER_PATTERN)
    rules_file: str = Field(..., min_length=1)


class Researcher(BaseModel):
    """Researcher / advisor / reviewer entry in workspace metadata."""

    model_config = ConfigDict(extra="forbid")

    role: ResearcherRole
    display_name: str = Field(..., min_length=1)
    orcid: str | None = Field(default=None, pattern=ORCID_PATTERN)
    affiliation: str | None = None


class PrivacyPolicy(BaseModel):
    """Mandatory workspace privacy and KVKK/ethics settings."""

    model_config = ConfigDict(extra="forbid")

    scrub_provenance_git: Literal[True] = True
    block_secrets_in_cache: Literal[True] = True
    kvkk_personal_data_present: bool = False
    ethics_approval_required: bool = False
    ethics_approval_ref: str | None = None


class WorkspaceConfig(BaseModel):
    """Canonical ``workspace.json`` model matching ``workspace.schema.json`` v2.0.0."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    workspace_id: KebabId
    title: str = Field(..., min_length=3, max_length=300)
    project_type: ProjectType = "empirical_study"
    locale: Locale = "tr"
    secondary_locales: list[Locale] = Field(default_factory=list)
    skill_distribution_mode: SkillDistributionMode = "global"
    active_pack: ActivePackRef
    engine_compat: str = Field(default=">=1.0.0", pattern=r"^>=?[0-9]+\.[0-9]+\.[0-9]+.*$")
    researchers: list[Researcher] = Field(default_factory=list)
    institution_aliases: dict[str, list[str]] = Field(default_factory=dict)
    privacy_policy: PrivacyPolicy = Field(default_factory=PrivacyPolicy)
    pack_config: dict[str, Any] = Field(default_factory=dict)
    created_at: IsoDatetime = Field(default_factory=utc_now_iso)
    updated_at: IsoDatetime = Field(default_factory=utc_now_iso)

    @field_validator("secondary_locales")
    @classmethod
    def _unique_secondary_locales(cls, values: list[Locale]) -> list[Locale]:
        if len(values) != len(set(values)):
            raise ValueError("secondary_locales must not contain duplicate entries")
        return values

    @field_validator("institution_aliases")
    @classmethod
    def _non_empty_alias_values(cls, mapping: dict[str, list[str]]) -> dict[str, list[str]]:
        for key, aliases in mapping.items():
            if any(not a for a in aliases):
                raise ValueError(f"institution_aliases[{key!r}] contains empty alias")
        return mapping
