"""Non-linear Capability Gates state schema (``state/workflow.json``, v2.0.0)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from research_intel.schemas.common import (
    SCHEMA_VERSION,
    CapabilityGateId,
    GateState,
    IsoDatetime,
    KebabId,
    utc_now_iso,
)


class GateCheckResult(BaseModel):
    """Status snapshot for a single capability gate (``$defs/gate_status``)."""

    model_config = ConfigDict(extra="forbid")

    status: GateState = GateState.PENDING
    blocking_issues_count: int = Field(default=0, ge=0)
    checked_at: IsoDatetime | None = None
    last_prov_id: str | None = None


class CapabilityGatesMap(BaseModel):
    """All five core non-linear capability gates (CG1..CG5)."""

    model_config = ConfigDict(extra="forbid")

    CG1_WORKSPACE_VALID: GateCheckResult = Field(default_factory=GateCheckResult)
    CG2_SOURCES_VERIFIED: GateCheckResult = Field(default_factory=GateCheckResult)
    CG3_EVIDENCE_LINKED: GateCheckResult = Field(default_factory=GateCheckResult)
    CG4_CLAIMS_AUDITED: GateCheckResult = Field(default_factory=GateCheckResult)
    CG5_PACK_VALIDATED: GateCheckResult = Field(default_factory=GateCheckResult)

    def get(self, gate: CapabilityGateId | str) -> GateCheckResult:
        name = gate.value if isinstance(gate, CapabilityGateId) else str(gate)
        return getattr(self, name)

    def set(self, gate: CapabilityGateId | str, result: GateCheckResult) -> None:
        name = gate.value if isinstance(gate, CapabilityGateId) else str(gate)
        if name not in type(self).model_fields:
            raise KeyError(f"Unknown capability gate: {name!r}")
        setattr(self, name, result)

    def as_status_dict(self) -> dict[str, str]:
        return {
            gate.value: self.get(gate).status.value
            for gate in CapabilityGateId
        }


class PackStageState(BaseModel):
    """Optional Domain Pack stage tracking when the active pack declares ``workflow_stages``."""

    model_config = ConfigDict(extra="forbid")

    pack_id: KebabId
    current_stage: KebabId
    completed_stages: list[KebabId] = Field(default_factory=list)


class WorkflowCounters(BaseModel):
    """Summary counters for sources, evidence units, and claims."""

    model_config = ConfigDict(extra="forbid")

    total_sources: int = Field(default=0, ge=0)
    l1_fulltext_sources: int = Field(default=0, ge=0)
    l2_abstract_sources: int = Field(default=0, ge=0)
    l3_metadata_sources: int = Field(default=0, ge=0)
    blocked_sources: int = Field(default=0, ge=0)
    evidence_units: int = Field(default=0, ge=0)
    claims_total: int = Field(default=0, ge=0)
    claims_blocking_entailment: int = Field(default=0, ge=0)


class WorkflowState(BaseModel):
    """Canonical ``state/workflow.json`` model matching ``state.schema.json`` v2.0.0."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    workspace_id: KebabId
    capability_gates: CapabilityGatesMap = Field(default_factory=CapabilityGatesMap)
    pack_stage: PackStageState | None = None
    counters: WorkflowCounters = Field(default_factory=WorkflowCounters)
    last_retraction_sync_at: IsoDatetime | None = None
    last_index_rebuild_at: IsoDatetime | None = None
    updated_at: IsoDatetime = Field(default_factory=utc_now_iso)
