"""Locked Pydantic v2 canonical schemas (v2.0.0) for Research Intelligence Kit.

Uses PEP 562 lazy attribute loading so importing ``research_intel.schemas`` (or
pure-stdlib ``schemas._primitives``) never eagerly loads ``pydantic`` or all 11 schema
modules, while preserving full static typing under ``mypy --strict`` via
``if TYPE_CHECKING:``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from research_intel.schemas.appraisal import (
        AppraisalJudgment as AppraisalJudgment,
    )
    from research_intel.schemas.appraisal import (
        AppraisalSummary as AppraisalSummary,
    )
    from research_intel.schemas.appraisal import (
        AppraisalTool as AppraisalTool,
    )
    from research_intel.schemas.appraisal import (
        AssessorKind as AssessorKind,
    )
    from research_intel.schemas.appraisal import (
        DomainCategory as DomainCategory,
    )
    from research_intel.schemas.appraisal import (
        DomainJudgment as DomainJudgment,
    )
    from research_intel.schemas.appraisal import (
        GradeAdjustment as GradeAdjustment,
    )
    from research_intel.schemas.appraisal import (
        GradeCertaintyLevel as GradeCertaintyLevel,
    )
    from research_intel.schemas.appraisal import (
        GradeDomainAssessment as GradeDomainAssessment,
    )
    from research_intel.schemas.appraisal import (
        GradeDomainName as GradeDomainName,
    )
    from research_intel.schemas.appraisal import (
        GradeDowngradeDomain as GradeDowngradeDomain,
    )
    from research_intel.schemas.appraisal import (
        GradeOutcomeCertainty as GradeOutcomeCertainty,
    )
    from research_intel.schemas.appraisal import (
        GradeStudyDesign as GradeStudyDesign,
    )
    from research_intel.schemas.appraisal import (
        GradeUpgradeDomain as GradeUpgradeDomain,
    )
    from research_intel.schemas.appraisal import (
        Quadas2Judgment as Quadas2Judgment,
    )
    from research_intel.schemas.appraisal import (
        Rob2Judgment as Rob2Judgment,
    )
    from research_intel.schemas.appraisal import (
        RobinsIJudgment as RobinsIJudgment,
    )
    from research_intel.schemas.appraisal import (
        SignalingAnswer as SignalingAnswer,
    )
    from research_intel.schemas.appraisal import (
        StudyAppraisalRecord as StudyAppraisalRecord,
    )
    from research_intel.schemas.catalog import (
        AttestationReason as AttestationReason,
    )
    from research_intel.schemas.catalog import (
        AuthoritySource as AuthoritySource,
    )
    from research_intel.schemas.catalog import (
        CslAuthor as CslAuthor,
    )
    from research_intel.schemas.catalog import (
        CslIssued as CslIssued,
    )
    from research_intel.schemas.catalog import (
        CslItem as CslItem,
    )
    from research_intel.schemas.catalog import (
        CslType as CslType,
    )
    from research_intel.schemas.catalog import (
        IngestMethod as IngestMethod,
    )
    from research_intel.schemas.catalog import (
        LifecycleStatus as LifecycleStatus,
    )
    from research_intel.schemas.catalog import (
        RetractionStatus as RetractionStatus,
    )
    from research_intel.schemas.catalog import (
        SourceCatalog as SourceCatalog,
    )
    from research_intel.schemas.catalog import (
        SourceFiles as SourceFiles,
    )
    from research_intel.schemas.catalog import (
        SourceIdentifiers as SourceIdentifiers,
    )
    from research_intel.schemas.catalog import (
        SourceRecord as SourceRecord,
    )
    from research_intel.schemas.catalog import (
        SourceVerification as SourceVerification,
    )
    from research_intel.schemas.catalog import (
        UserAttestation as UserAttestation,
    )
    from research_intel.schemas.catalog import (
        VorStatus as VorStatus,
    )
    from research_intel.schemas.claims import (
        ClaimEntailment as ClaimEntailment,
    )
    from research_intel.schemas.claims import (
        ClaimModality as ClaimModality,
    )
    from research_intel.schemas.claims import (
        ClaimRecord as ClaimRecord,
    )
    from research_intel.schemas.claims import (
        EntailmentBatchPacket as EntailmentBatchPacket,
    )
    from research_intel.schemas.claims import (
        EntailmentDecision as EntailmentDecision,
    )
    from research_intel.schemas.claims import (
        EntailmentItem as EntailmentItem,
    )
    from research_intel.schemas.claims import (
        EntailmentResultPayload as EntailmentResultPayload,
    )
    from research_intel.schemas.claims import (
        EntailmentStatus as EntailmentStatus,
    )
    from research_intel.schemas.claims import (
        EvidenceLink as EvidenceLink,
    )
    from research_intel.schemas.claims import (
        EvidenceRelation as EvidenceRelation,
    )
    from research_intel.schemas.claims import (
        OverreachFlag as OverreachFlag,
    )
    from research_intel.schemas.common import (
        DOI_PATTERN as DOI_PATTERN,
    )
    from research_intel.schemas.common import (
        KEBAB_ID_PATTERN as KEBAB_ID_PATTERN,
    )
    from research_intel.schemas.common import (
        ORCID_PATTERN as ORCID_PATTERN,
    )
    from research_intel.schemas.common import (
        SCHEMA_VERSION as SCHEMA_VERSION,
    )
    from research_intel.schemas.common import (
        SEMVER_PATTERN as SEMVER_PATTERN,
    )
    from research_intel.schemas.common import (
        SHA256_PATTERN as SHA256_PATTERN,
    )
    from research_intel.schemas.common import (
        VERIFIED_EVIDENCE_TIERS as VERIFIED_EVIDENCE_TIERS,
    )
    from research_intel.schemas.common import (
        CapabilityGateId as CapabilityGateId,
    )
    from research_intel.schemas.common import (
        CliEnvelope as CliEnvelope,
    )
    from research_intel.schemas.common import (
        CliMessage as CliMessage,
    )
    from research_intel.schemas.common import (
        EntailmentVerdict as EntailmentVerdict,
    )
    from research_intel.schemas.common import (
        EvidenceTier as EvidenceTier,
    )
    from research_intel.schemas.common import (
        ExitCode as ExitCode,
    )
    from research_intel.schemas.common import (
        GateState as GateState,
    )
    from research_intel.schemas.common import (
        IsoDatetime as IsoDatetime,
    )
    from research_intel.schemas.common import (
        KebabId as KebabId,
    )
    from research_intel.schemas.common import (
        Locale as Locale,
    )
    from research_intel.schemas.common import (
        Sha256Hex as Sha256Hex,
    )
    from research_intel.schemas.common import (
        SkillDistributionMode as SkillDistributionMode,
    )
    from research_intel.schemas.common import (
        VerificationStatus as VerificationStatus,
    )
    from research_intel.schemas.common import (
        VerifiedEvidenceTier as VerifiedEvidenceTier,
    )
    from research_intel.schemas.common import (
        utc_now as utc_now,
    )
    from research_intel.schemas.common import (
        utc_now_iso as utc_now_iso,
    )
    from research_intel.schemas.evidence import (
        AnchorStatus as AnchorStatus,
    )
    from research_intel.schemas.evidence import (
        DataOrigin as DataOrigin,
    )
    from research_intel.schemas.evidence import (
        EvidenceKind as EvidenceKind,
    )
    from research_intel.schemas.evidence import (
        EvidenceUnit as EvidenceUnit,
    )
    from research_intel.schemas.evidence import (
        ParserEngine as ParserEngine,
    )
    from research_intel.schemas.evidence import (
        SourceSpan as SourceSpan,
    )
    from research_intel.schemas.pack import (
        DisclosureFormat as DisclosureFormat,
    )
    from research_intel.schemas.pack import (
        DisclosurePolicy as DisclosurePolicy,
    )
    from research_intel.schemas.pack import (
        PackManifest as PackManifest,
    )
    from research_intel.schemas.pack import (
        PackRubricSpec as PackRubricSpec,
    )
    from research_intel.schemas.pack import (
        PackSkillSpec as PackSkillSpec,
    )
    from research_intel.schemas.pack import (
        PackTemplateSpec as PackTemplateSpec,
    )
    from research_intel.schemas.pack import (
        PackValidatorSpec as PackValidatorSpec,
    )
    from research_intel.schemas.pack import (
        RulesCatalogEntry as RulesCatalogEntry,
    )
    from research_intel.schemas.pack import (
        SectionEquivalenceRule as SectionEquivalenceRule,
    )
    from research_intel.schemas.pack import (
        TemplateFormat as TemplateFormat,
    )
    from research_intel.schemas.pack import (
        WorkflowStagesConfig as WorkflowStagesConfig,
    )
    from research_intel.schemas.pack import (
        WorkflowStageSpec as WorkflowStageSpec,
    )
    from research_intel.schemas.provenance import (
        ActivityType as ActivityType,
    )
    from research_intel.schemas.provenance import (
        AgentKind as AgentKind,
    )
    from research_intel.schemas.provenance import (
        DisclosureCategory as DisclosureCategory,
    )
    from research_intel.schemas.provenance import (
        HostPlatform as HostPlatform,
    )
    from research_intel.schemas.provenance import (
        ProvenanceEvent as ProvenanceEvent,
    )
    from research_intel.schemas.state import (
        CapabilityGatesMap as CapabilityGatesMap,
    )
    from research_intel.schemas.state import (
        GateCheckResult as GateCheckResult,
    )
    from research_intel.schemas.state import (
        PackStageState as PackStageState,
    )
    from research_intel.schemas.state import (
        WorkflowCounters as WorkflowCounters,
    )
    from research_intel.schemas.state import (
        WorkflowState as WorkflowState,
    )
    from research_intel.schemas.workspace import (
        ActivePackRef as ActivePackRef,
    )
    from research_intel.schemas.workspace import (
        PrivacyPolicy as PrivacyPolicy,
    )
    from research_intel.schemas.workspace import (
        ProjectType as ProjectType,
    )
    from research_intel.schemas.workspace import (
        Researcher as Researcher,
    )
    from research_intel.schemas.workspace import (
        ResearcherRole as ResearcherRole,
    )
    from research_intel.schemas.workspace import (
        WorkspaceConfig as WorkspaceConfig,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # appraisal
    "AppraisalJudgment": ("research_intel.schemas.appraisal", "AppraisalJudgment"),
    "AppraisalSummary": ("research_intel.schemas.appraisal", "AppraisalSummary"),
    "AppraisalTool": ("research_intel.schemas.appraisal", "AppraisalTool"),
    "AssessorKind": ("research_intel.schemas.appraisal", "AssessorKind"),
    "DomainCategory": ("research_intel.schemas.appraisal", "DomainCategory"),
    "DomainJudgment": ("research_intel.schemas.appraisal", "DomainJudgment"),
    "GradeAdjustment": ("research_intel.schemas.appraisal", "GradeAdjustment"),
    "GradeCertaintyLevel": ("research_intel.schemas.appraisal", "GradeCertaintyLevel"),
    "GradeDomainAssessment": ("research_intel.schemas.appraisal", "GradeDomainAssessment"),
    "GradeDomainName": ("research_intel.schemas.appraisal", "GradeDomainName"),
    "GradeDowngradeDomain": ("research_intel.schemas.appraisal", "GradeDowngradeDomain"),
    "GradeOutcomeCertainty": ("research_intel.schemas.appraisal", "GradeOutcomeCertainty"),
    "GradeStudyDesign": ("research_intel.schemas.appraisal", "GradeStudyDesign"),
    "GradeUpgradeDomain": ("research_intel.schemas.appraisal", "GradeUpgradeDomain"),
    "Quadas2Judgment": ("research_intel.schemas.appraisal", "Quadas2Judgment"),
    "Rob2Judgment": ("research_intel.schemas.appraisal", "Rob2Judgment"),
    "RobinsIJudgment": ("research_intel.schemas.appraisal", "RobinsIJudgment"),
    "SignalingAnswer": ("research_intel.schemas.appraisal", "SignalingAnswer"),
    "StudyAppraisalRecord": ("research_intel.schemas.appraisal", "StudyAppraisalRecord"),
    # catalog
    "AttestationReason": ("research_intel.schemas.catalog", "AttestationReason"),
    "AuthoritySource": ("research_intel.schemas.catalog", "AuthoritySource"),
    "CslAuthor": ("research_intel.schemas.catalog", "CslAuthor"),
    "CslIssued": ("research_intel.schemas.catalog", "CslIssued"),
    "CslItem": ("research_intel.schemas.catalog", "CslItem"),
    "CslType": ("research_intel.schemas.catalog", "CslType"),
    "IngestMethod": ("research_intel.schemas.catalog", "IngestMethod"),
    "LifecycleStatus": ("research_intel.schemas.catalog", "LifecycleStatus"),
    "RetractionStatus": ("research_intel.schemas.catalog", "RetractionStatus"),
    "SourceCatalog": ("research_intel.schemas.catalog", "SourceCatalog"),
    "SourceFiles": ("research_intel.schemas.catalog", "SourceFiles"),
    "SourceIdentifiers": ("research_intel.schemas.catalog", "SourceIdentifiers"),
    "SourceRecord": ("research_intel.schemas.catalog", "SourceRecord"),
    "SourceVerification": ("research_intel.schemas.catalog", "SourceVerification"),
    "UserAttestation": ("research_intel.schemas.catalog", "UserAttestation"),
    "VorStatus": ("research_intel.schemas.catalog", "VorStatus"),
    # claims
    "ClaimEntailment": ("research_intel.schemas.claims", "ClaimEntailment"),
    "ClaimModality": ("research_intel.schemas.claims", "ClaimModality"),
    "ClaimRecord": ("research_intel.schemas.claims", "ClaimRecord"),
    "EntailmentBatchPacket": ("research_intel.schemas.claims", "EntailmentBatchPacket"),
    "EntailmentDecision": ("research_intel.schemas.claims", "EntailmentDecision"),
    "EntailmentItem": ("research_intel.schemas.claims", "EntailmentItem"),
    "EntailmentResultPayload": ("research_intel.schemas.claims", "EntailmentResultPayload"),
    "EntailmentStatus": ("research_intel.schemas.claims", "EntailmentStatus"),
    "EvidenceLink": ("research_intel.schemas.claims", "EvidenceLink"),
    "EvidenceRelation": ("research_intel.schemas.claims", "EvidenceRelation"),
    "OverreachFlag": ("research_intel.schemas.claims", "OverreachFlag"),
    # common
    "DOI_PATTERN": ("research_intel.schemas.common", "DOI_PATTERN"),
    "KEBAB_ID_PATTERN": ("research_intel.schemas.common", "KEBAB_ID_PATTERN"),
    "ORCID_PATTERN": ("research_intel.schemas.common", "ORCID_PATTERN"),
    "SCHEMA_VERSION": ("research_intel.schemas.common", "SCHEMA_VERSION"),
    "SEMVER_PATTERN": ("research_intel.schemas.common", "SEMVER_PATTERN"),
    "SHA256_PATTERN": ("research_intel.schemas.common", "SHA256_PATTERN"),
    "VERIFIED_EVIDENCE_TIERS": ("research_intel.schemas.common", "VERIFIED_EVIDENCE_TIERS"),
    "CapabilityGateId": ("research_intel.schemas.common", "CapabilityGateId"),
    "CliEnvelope": ("research_intel.schemas.common", "CliEnvelope"),
    "CliMessage": ("research_intel.schemas.common", "CliMessage"),
    "EntailmentVerdict": ("research_intel.schemas.common", "EntailmentVerdict"),
    "EvidenceTier": ("research_intel.schemas.common", "EvidenceTier"),
    "ExitCode": ("research_intel.schemas.common", "ExitCode"),
    "GateState": ("research_intel.schemas.common", "GateState"),
    "IsoDatetime": ("research_intel.schemas.common", "IsoDatetime"),
    "KebabId": ("research_intel.schemas.common", "KebabId"),
    "Locale": ("research_intel.schemas.common", "Locale"),
    "Sha256Hex": ("research_intel.schemas.common", "Sha256Hex"),
    "SkillDistributionMode": ("research_intel.schemas.common", "SkillDistributionMode"),
    "VerificationStatus": ("research_intel.schemas.common", "VerificationStatus"),
    "VerifiedEvidenceTier": ("research_intel.schemas.common", "VerifiedEvidenceTier"),
    "utc_now": ("research_intel.schemas.common", "utc_now"),
    "utc_now_iso": ("research_intel.schemas.common", "utc_now_iso"),
    # evidence
    "AnchorStatus": ("research_intel.schemas.evidence", "AnchorStatus"),
    "DataOrigin": ("research_intel.schemas.evidence", "DataOrigin"),
    "EvidenceKind": ("research_intel.schemas.evidence", "EvidenceKind"),
    "EvidenceUnit": ("research_intel.schemas.evidence", "EvidenceUnit"),
    "ParserEngine": ("research_intel.schemas.evidence", "ParserEngine"),
    "SourceSpan": ("research_intel.schemas.evidence", "SourceSpan"),
    # pack
    "DisclosureFormat": ("research_intel.schemas.pack", "DisclosureFormat"),
    "DisclosurePolicy": ("research_intel.schemas.pack", "DisclosurePolicy"),
    "PackManifest": ("research_intel.schemas.pack", "PackManifest"),
    "PackRubricSpec": ("research_intel.schemas.pack", "PackRubricSpec"),
    "PackSkillSpec": ("research_intel.schemas.pack", "PackSkillSpec"),
    "PackTemplateSpec": ("research_intel.schemas.pack", "PackTemplateSpec"),
    "PackValidatorSpec": ("research_intel.schemas.pack", "PackValidatorSpec"),
    "RulesCatalogEntry": ("research_intel.schemas.pack", "RulesCatalogEntry"),
    "SectionEquivalenceRule": ("research_intel.schemas.pack", "SectionEquivalenceRule"),
    "TemplateFormat": ("research_intel.schemas.pack", "TemplateFormat"),
    "WorkflowStagesConfig": ("research_intel.schemas.pack", "WorkflowStagesConfig"),
    "WorkflowStageSpec": ("research_intel.schemas.pack", "WorkflowStageSpec"),
    # provenance
    "ActivityType": ("research_intel.schemas.provenance", "ActivityType"),
    "AgentKind": ("research_intel.schemas.provenance", "AgentKind"),
    "DisclosureCategory": ("research_intel.schemas.provenance", "DisclosureCategory"),
    "HostPlatform": ("research_intel.schemas.provenance", "HostPlatform"),
    "ProvenanceEvent": ("research_intel.schemas.provenance", "ProvenanceEvent"),
    # state
    "CapabilityGatesMap": ("research_intel.schemas.state", "CapabilityGatesMap"),
    "GateCheckResult": ("research_intel.schemas.state", "GateCheckResult"),
    "PackStageState": ("research_intel.schemas.state", "PackStageState"),
    "WorkflowCounters": ("research_intel.schemas.state", "WorkflowCounters"),
    "WorkflowState": ("research_intel.schemas.state", "WorkflowState"),
    # workspace
    "ActivePackRef": ("research_intel.schemas.workspace", "ActivePackRef"),
    "PrivacyPolicy": ("research_intel.schemas.workspace", "PrivacyPolicy"),
    "ProjectType": ("research_intel.schemas.workspace", "ProjectType"),
    "Researcher": ("research_intel.schemas.workspace", "Researcher"),
    "ResearcherRole": ("research_intel.schemas.workspace", "ResearcherRole"),
    "WorkspaceConfig": ("research_intel.schemas.workspace", "WorkspaceConfig"),
}

__all__ = sorted(_LAZY_EXPORTS)

if not TYPE_CHECKING:

    def __getattr__(name: str) -> Any:
        target = _LAZY_EXPORTS.get(name)
        if target is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        module_name, attr_name = target
        module = importlib.import_module(module_name)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
