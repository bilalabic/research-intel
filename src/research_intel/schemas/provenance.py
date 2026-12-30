"""Lean flat PROV-O-aligned provenance event schema (``logs/provenance.jsonl``, v2.0.0)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_intel.schemas.common import (
    SCHEMA_VERSION,
    IsoDatetime,
    Sha256Hex,
    utc_now_iso,
)

ActivityType = Literal[
    "api_discovery",
    "source_verify",
    "retraction_sync",
    "document_parse",
    "evidence_extract",
    "claim_synthesize",
    "entailment_check",
    "statistical_analysis",
    "draft_write",
    "language_edit",
    "reviewer_simulation",
    "export_artifact",
    "human_review",
    "legacy_migration",
    "stats_integrity_audit",
    "living_watch_check",
    "claim_drift_audit",
    "screening_review",
    "citation_context_audit",
    "appraisal_audit",
]

AgentKind = Literal["human", "deterministic_tool", "llm_model"]

HostPlatform = Literal["claude_code", "openai_codex", "google_antigravity", "cli_local"]

DisclosureCategory = Literal[
    "none",
    "literature_search_assist",
    "summarization_assist",
    "language_editing",
    "code_analysis_assist",
    "critical_review_simulation",
    "formatting_assist",
]


class ProvenanceEvent(BaseModel):
    """Single lean flat PROV-O-aligned event in ``logs/provenance.jsonl``.

    Runtime validator fails closed on raw API keys, bearer tokens, email addresses,
    TCKN PII, and raw prompt dumps.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    prov_id: str = Field(..., pattern=r"^prov-[a-z0-9_-]{8,64}$")
    timestamp: IsoDatetime = Field(default_factory=utc_now_iso)
    activity_type: ActivityType
    tool_name: str = Field(..., min_length=1)
    tool_version: str = Field(..., min_length=1)
    parameters_sha256: Sha256Hex | None = None
    agent_kind: AgentKind
    agent_id: str = Field(..., min_length=1)
    host_platform: HostPlatform | None = None
    model_id: str | None = None
    used_entity_ids: list[str] = Field(default_factory=list)
    generated_entity_ids: list[str] = Field(default_factory=list)
    was_derived_from: list[str] = Field(default_factory=list)
    input_sha256: Sha256Hex | None = None
    output_sha256: Sha256Hex | None = None
    llm_involved: bool
    disclosure_category: DisclosureCategory
    human_verified: bool
    summary_note: str | None = Field(default=None, max_length=500)
    privacy_scrubbed: Literal[True] = True
    chain_prev_sha256: Sha256Hex | None = None
    chain_event_sha256: Sha256Hex | None = None

    @model_validator(mode="after")
    def _enforce_privacy_cleanliness(self) -> ProvenanceEvent:
        from research_intel.schemas._primitives import assert_clean_provenance

        assert_clean_provenance(
            {
                "tool_name": self.tool_name,
                "agent_id": self.agent_id,
                "model_id": self.model_id,
                "used_entity_ids": self.used_entity_ids,
                "generated_entity_ids": self.generated_entity_ids,
                "was_derived_from": self.was_derived_from,
                "summary_note": self.summary_note,
            }
        )
        return self
