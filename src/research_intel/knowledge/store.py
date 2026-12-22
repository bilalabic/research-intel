"""Fail-closed Knowledge Store CRUD & validation over ``knowledge/{evidence,claims}.jsonl``."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from research_intel.core.io_utils import (
    read_json,
    read_jsonl,
    workspace_file_lock,
    write_jsonl,
)
from research_intel.core.provenance import record_event
from research_intel.core.workspace import Workspace
from research_intel.ingest.models import CanonicalDocument
from research_intel.schemas.catalog import SourceCatalog, SourceRecord
from research_intel.schemas.claims import ClaimRecord, EntailmentStatus, EvidenceLink
from research_intel.schemas.common import (
    EvidenceTier,
    ExitCode,
    VerificationStatus,
    utc_now_iso,
)
from research_intel.schemas.evidence import EvidenceUnit
from research_intel.schemas.provenance import ProvenanceEvent

_TIER_RANK: dict[EvidenceTier, int] = {
    EvidenceTier.L3_METADATA_CITED: 1,
    EvidenceTier.L2_ABSTRACT_ONLY: 2,
    EvidenceTier.L1_FULLTEXT_SPAN: 3,
}

_BLOCKING_ENTAILMENT_STATUSES: frozenset[EntailmentStatus] = frozenset(
    {
        EntailmentStatus.OVERREACH,
        EntailmentStatus.UNSUPPORTED_NEI,
        EntailmentStatus.CONTRADICTED,
    }
)


class KnowledgeStoreError(ValueError):
    """Base error for deterministic Knowledge Store validation failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "KNOWLEDGE_STORE_ERROR",
        exit_code: ExitCode = ExitCode.GATE_BLOCKED,
        source_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.source_id = source_id
        self.details: dict[str, Any] = dict(details) if details is not None else {}


class SourceBlockedError(KnowledgeStoreError):
    """Raised when a source is RETRACTED_BLOCKED or UNVERIFIED_BLOCKED (fail-closed)."""


class OrphanReferenceError(KnowledgeStoreError):
    """Raised when an EvidenceUnit or ClaimRecord references a missing source or evidence ID."""


class AnchorVerificationError(KnowledgeStoreError):
    """Raised when an L1_FULLTEXT_SPAN quote fails deterministic anchor verification."""


class TierTransparencyError(KnowledgeStoreError):
    """Raised when a record violates L1/L2/L3 tier honesty or overclaims evidence strength."""


class DuplicateRecordError(KnowledgeStoreError):
    """Raised when inserting a duplicate evidence_id or claim_id without ``--update``."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "DUPLICATE_RECORD",
        source_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            exit_code=ExitCode.USAGE_ERROR,
            source_id=source_id,
            details=details,
        )


@dataclass(frozen=True)
class EvidenceWriteResult:
    """Result of recording an ``EvidenceUnit`` with provenance and transparency warnings."""

    evidence: EvidenceUnit
    provenance: ProvenanceEvent
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ClaimWriteResult:
    """Result of recording a ``ClaimRecord`` with provenance and transparency warnings."""

    claim: ClaimRecord
    provenance: ProvenanceEvent
    warnings: list[str] = field(default_factory=list)


def _assert_source_usable(source: SourceRecord) -> None:
    """Fail-closed check that ``source`` is neither retracted-blocked nor unverified-blocked."""
    is_retracted = (
        source.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
        or source.lifecycle_status == "blocked_retracted"
        or source.verification.status == VerificationStatus.RETRACTED_BLOCKED
        or source.verification.retraction_status == "retracted"
    ) and not source.verification.allow_retracted_as_subject
    if is_retracted:
        raise SourceBlockedError(
            f"Source {source.source_id!r} is RETRACTED_BLOCKED and cannot support "
            "evidence or claims.",
            code="SOURCE_RETRACTED_BLOCKED",
            exit_code=ExitCode.GATE_BLOCKED,
            source_id=source.source_id,
        )

    is_unverified = (
        source.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED
        or source.lifecycle_status == "blocked_unverified"
        or source.verification.status
        in {
            VerificationStatus.UNVERIFIED,
            VerificationStatus.NOT_FOUND,
            VerificationStatus.NETWORK_UNAVAILABLE,
            VerificationStatus.TRANSIENT_ERROR,
        }
    )
    if is_unverified:
        raise SourceBlockedError(
            f"Source {source.source_id!r} is UNVERIFIED_BLOCKED "
            f"(status={source.verification.status.value}) and cannot support evidence or claims.",
            code="SOURCE_UNVERIFIED_BLOCKED",
            exit_code=ExitCode.GATE_BLOCKED,
            source_id=source.source_id,
        )


def _load_local_document(
    ws: Workspace,
    source: SourceRecord,
    *,
    document: CanonicalDocument | None = None,
    local_file: Path | str | None = None,
) -> CanonicalDocument | None:
    if document is not None:
        return document

    target: Path | None = None
    if local_file is not None:
        candidate = Path(local_file)
        if not candidate.is_file():
            raise FileNotFoundError(
                f"Local document not found for anchor verification: {candidate}"
            )
        target = candidate
    else:
        for rel in (source.files.jats_xml_path, source.files.local_pdf_path):
            if not rel:
                continue
            try:
                resolved = ws.safe_path(rel)
            except ValueError:
                continue
            if resolved.is_file():
                target = resolved
                break

    if target is None:
        return None

    suffix = target.suffix.lower()
    if suffix == ".json":
        return CanonicalDocument.model_validate(read_json(target))
    if suffix in {".xml", ".nxml", ".jats"}:
        from research_intel.ingest.jats import parse_jats_file

        return parse_jats_file(target, source_id=source.source_id)
    if suffix == ".pdf":
        from research_intel.ingest.pdf_light import parse_pdf

        return parse_pdf(target, source_id=source.source_id, extract_tables=False)
    raise ValueError(f"Unsupported local document format for anchoring: {suffix!r}")


def _sync_workflow_counters(
    ws: Workspace,
    *,
    evidence_count: int | None = None,
    claims: list[ClaimRecord] | None = None,
) -> None:
    if not ws.state_path.is_file():
        return
    try:
        state = ws.load_state()
    except Exception:  # noqa: BLE001
        return
    changed = False
    if evidence_count is not None:
        state.counters.evidence_units = evidence_count
        changed = True
    if claims is not None:
        state.counters.claims_total = len(claims)
        state.counters.claims_blocking_entailment = sum(
            1 for c in claims if c.entailment.status in _BLOCKING_ENTAILMENT_STATUSES
        )
        changed = True
    if changed:
        state.updated_at = utc_now_iso()
        ws.save_state(state)


def load_evidence(ws: Workspace) -> list[EvidenceUnit]:
    """Load and validate all ``EvidenceUnit`` rows from ``knowledge/evidence.jsonl``."""
    return [EvidenceUnit.model_validate(row) for row in read_jsonl(ws.evidence_path)]


def get_evidence(ws: Workspace, evidence_id: str) -> EvidenceUnit | None:
    """Return a single ``EvidenceUnit`` by ID, or ``None`` if absent."""
    for unit in load_evidence(ws):
        if unit.evidence_id == evidence_id:
            return unit
    return None


def list_evidence(
    ws: Workspace,
    *,
    source_id: str | None = None,
    evidence_tier: EvidenceTier | str | None = None,
    limit: int | None = None,
) -> list[EvidenceUnit]:
    """List validated evidence units with optional ``source_id``, ``evidence_tier``, ``limit``."""
    items = load_evidence(ws)
    if source_id is not None:
        items = [e for e in items if e.source_id == source_id]
    if evidence_tier is not None:
        tier_val = (
            evidence_tier.value if isinstance(evidence_tier, EvidenceTier) else str(evidence_tier)
        )
        items = [e for e in items if e.evidence_tier.value == tier_val]
    if limit is not None:
        items = items[: max(0, limit)]
    return items


def _prepare_evidence_unit(
    ws: Workspace,
    unit: EvidenceUnit | dict[str, Any],
    *,
    catalog: SourceCatalog,
    doc_cache: dict[str, CanonicalDocument],
    document: CanonicalDocument | None = None,
    local_file: Path | str | None = None,
) -> tuple[EvidenceUnit, list[str]]:
    """Validate and anchor a single ``EvidenceUnit`` in memory without touching disk."""
    ev = unit if isinstance(unit, EvidenceUnit) else EvidenceUnit.model_validate(unit)
    warnings: list[str] = []

    source = catalog.get_by_id(ev.source_id)
    if source is None:
        raise OrphanReferenceError(
            f"Source {ev.source_id!r} does not exist in sources/catalog.json.",
            code="SOURCE_NOT_FOUND",
            exit_code=ExitCode.GATE_BLOCKED,
            source_id=ev.source_id,
            details={"evidence_id": ev.evidence_id},
        )
    _assert_source_usable(source)

    # Enforce source-tier ceiling matching CG3 (prevent L3/L2 -> L1 tier forgery)
    if source.evidence_tier in _TIER_RANK and ev.evidence_tier in _TIER_RANK:
        if _TIER_RANK[ev.evidence_tier] > _TIER_RANK[source.evidence_tier]:
            raise TierTransparencyError(
                f"Evidence unit {ev.evidence_id!r} declares tier {ev.evidence_tier.value!r}, "
                f"exceeding catalog source {source.source_id!r} tier "
                f"{source.evidence_tier.value!r}.",
                code="TIER_ESCALATION_BLOCKED",
                exit_code=ExitCode.GATE_BLOCKED,
                source_id=ev.source_id,
                details={"evidence_id": ev.evidence_id},
            )

    # Tier-specific anchoring and transparency guarantees
    if ev.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN:
        doc: CanonicalDocument | None = document
        if doc is None:
            cache_key: str | None = None
            if local_file is not None:
                cache_key = f"file:{Path(local_file).resolve()}"
            elif source.files.jats_xml_path or source.files.local_pdf_path:
                cache_key = (
                    f"src:{source.source_id}:{source.files.jats_xml_path}:"
                    f"{source.files.local_pdf_path}"
                )
            if cache_key is not None and cache_key in doc_cache:
                doc = doc_cache[cache_key]
            else:
                doc = _load_local_document(ws, source, document=None, local_file=local_file)
                if doc is not None and cache_key is not None:
                    doc_cache[cache_key] = doc

        if doc is not None:
            from research_intel.ingest.pdf_light import anchor_quote

            verified_span = anchor_quote(doc, ev.verbatim_quote)
            if not verified_span.anchor_verified:
                anchor_details: dict[str, Any] = {
                    "evidence_id": ev.evidence_id,
                    "doc_id": doc.doc_id,
                    "anchor_status": verified_span.anchor_status,
                }
                if verified_span.page_no is not None:
                    anchor_details["page_no"] = verified_span.page_no
                if verified_span.page_end is not None:
                    anchor_details["page_end"] = verified_span.page_end
                if verified_span.bbox is not None:
                    anchor_details["bbox"] = list(verified_span.bbox)
                if verified_span.char_start is not None:
                    anchor_details["char_start"] = verified_span.char_start
                if verified_span.char_end is not None:
                    anchor_details["char_end"] = verified_span.char_end
                if verified_span.section_path is not None:
                    anchor_details["section_path"] = verified_span.section_path
                if verified_span.match_score is not None:
                    anchor_details["match_score"] = verified_span.match_score
                if verified_span.match_diagnostics is not None:
                    anchor_details["match_diagnostics"] = dict(verified_span.match_diagnostics)
                raise AnchorVerificationError(
                    f"L1_FULLTEXT_SPAN quote for {ev.evidence_id!r} could not be anchored in "
                    f"document {doc.doc_id!r} (anchor_status={verified_span.anchor_status!r}).",
                    code="ANCHOR_VERIFICATION_FAILED",
                    exit_code=ExitCode.GATE_BLOCKED,
                    source_id=ev.source_id,
                    details=anchor_details,
                )
            ev = ev.model_copy(update={"anchor": verified_span, "anchor_verified": True})
        else:
            has_fulltext_ref = bool(
                source.files.local_pdf_path
                or source.files.jats_xml_path
                or ev.anchor.doc_sha256
            )
            if (
                not ev.anchor_verified
                or not ev.anchor.anchor_verified
                or ev.anchor.anchor_status not in {"exact_match", "normalized_match"}
                or not has_fulltext_ref
            ):
                raise AnchorVerificationError(
                    f"L1_FULLTEXT_SPAN evidence {ev.evidence_id!r} requires a local full-text "
                    "document and anchor_status in {'exact_match', 'normalized_match'} with "
                    "anchor_verified=True.",
                    code="L1_ANCHOR_UNVERIFIED",
                    exit_code=ExitCode.GATE_BLOCKED,
                    source_id=ev.source_id,
                    details={
                        "evidence_id": ev.evidence_id,
                        "anchor_status": ev.anchor.anchor_status,
                    },
                )
    elif ev.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY:
        if ev.structured_values.get("full_text_read") is True:
            raise TierTransparencyError(
                f"L2_ABSTRACT_ONLY evidence {ev.evidence_id!r} cannot claim full_text_read=True.",
                code="L2_FULLTEXT_FALSE_CLAIM",
                exit_code=ExitCode.GATE_BLOCKED,
                source_id=ev.source_id,
                details={"evidence_id": ev.evidence_id},
            )
        updated_vals = dict(ev.structured_values)
        updated_vals["full_text_read"] = False
        ev = ev.model_copy(update={"structured_values": updated_vals})
        warnings.append(
            f"L2_ABSTRACT_ONLY evidence {ev.evidence_id!r}: "
            "full_text_read=False explicitly enforced."
        )
    elif ev.evidence_tier == EvidenceTier.L3_METADATA_CITED:
        if (
            ev.structured_values.get("full_text_read") is True
            or ev.structured_values.get("span_verified") is True
        ):
            raise TierTransparencyError(
                f"L3_METADATA_CITED evidence {ev.evidence_id!r} cannot claim "
                "full_text_read=True or span_verified=True.",
                code="L3_TRANSPARENCY_VIOLATION",
                exit_code=ExitCode.GATE_BLOCKED,
                source_id=ev.source_id,
                details={"evidence_id": ev.evidence_id},
            )
        updated_vals = dict(ev.structured_values)
        updated_vals["full_text_read"] = False
        updated_vals["span_verified"] = False
        ev = ev.model_copy(update={"structured_values": updated_vals})
        warnings.append(
            f"L3_METADATA_CITED evidence {ev.evidence_id!r}: full_text_read=False and "
            "span_verified=False explicitly enforced."
        )

    return ev, warnings


def record_evidence_batch(
    ws: Workspace,
    units: Sequence[EvidenceUnit | dict[str, Any]],
    *,
    document: CanonicalDocument | None = None,
    local_file: Path | str | None = None,
    update: bool = False,
) -> list[EvidenceWriteResult]:
    """Validate and anchor ALL ``EvidenceUnit`` items in memory, then commit atomically."""
    if not units:
        return []

    catalog = ws.load_catalog()
    doc_cache: dict[str, CanonicalDocument] = {}
    prepared: list[tuple[EvidenceUnit, list[str]]] = []

    with workspace_file_lock(ws.evidence_path):
        existing = load_evidence(ws)
        idx_by_id: dict[str, int] = {item.evidence_id: idx for idx, item in enumerate(existing)}
        seen_in_batch: set[str] = set()

        for raw_unit in units:
            ev, warnings = _prepare_evidence_unit(
                ws,
                raw_unit,
                catalog=catalog,
                doc_cache=doc_cache,
                document=document,
                local_file=local_file,
            )
            if (ev.evidence_id in idx_by_id or ev.evidence_id in seen_in_batch) and not update:
                raise DuplicateRecordError(
                    f"Evidence unit {ev.evidence_id!r} already exists; pass --update to replace.",
                    code="DUPLICATE_EVIDENCE_ID",
                    source_id=ev.source_id,
                    details={"evidence_id": ev.evidence_id},
                )
            seen_in_batch.add(ev.evidence_id)
            prepared.append((ev, warnings))

        merged = list(existing)
        for ev, _ in prepared:
            existing_idx = idx_by_id.get(ev.evidence_id)
            if existing_idx is not None:
                merged[existing_idx] = ev
            else:
                idx_by_id[ev.evidence_id] = len(merged)
                merged.append(ev)

        write_jsonl(ws.evidence_path, merged, atomic=True)
        _sync_workflow_counters(ws, evidence_count=len(merged))

    results: list[EvidenceWriteResult] = []
    for ev, warnings in prepared:
        prov = record_event(
            ws,
            activity_type="evidence_extract",
            tool_name="ri evidence add",
            agent_kind="deterministic_tool",
            agent_id="ri-cli",
            used_entity_ids=[ev.source_id],
            generated_entity_ids=[ev.evidence_id],
            was_derived_from=[ev.source_id],
            llm_involved=False,
            disclosure_category="none",
            human_verified=False,
            summary_note=(
                f"Stored {ev.evidence_tier.value} ({ev.kind}) evidence unit for {ev.source_id}; "
                f"anchor_status={ev.anchor.anchor_status}, verified={ev.anchor_verified}."
            ),
        )
        results.append(EvidenceWriteResult(evidence=ev, provenance=prov, warnings=warnings))
    return results


def record_evidence(
    ws: Workspace,
    unit: EvidenceUnit | dict[str, Any],
    *,
    document: CanonicalDocument | None = None,
    local_file: Path | str | None = None,
    update: bool = False,
) -> EvidenceWriteResult:
    """Validate, verify anchor/tier rules, persist an ``EvidenceUnit``, and log provenance."""
    return record_evidence_batch(
        ws,
        [unit],
        document=document,
        local_file=local_file,
        update=update,
    )[0]


def add_evidence(
    ws: Workspace,
    unit: EvidenceUnit | dict[str, Any],
    *,
    document: CanonicalDocument | None = None,
    local_file: Path | str | None = None,
    update: bool = False,
) -> EvidenceUnit:
    """Validate and persist an ``EvidenceUnit`` to ``knowledge/evidence.jsonl``."""
    return record_evidence(
        ws,
        unit,
        document=document,
        local_file=local_file,
        update=update,
    ).evidence


def load_claims(ws: Workspace) -> list[ClaimRecord]:
    """Load and validate all ``ClaimRecord`` rows from ``knowledge/claims.jsonl``."""
    return [ClaimRecord.model_validate(row) for row in read_jsonl(ws.claims_path)]


def get_claim(ws: Workspace, claim_id: str) -> ClaimRecord | None:
    """Return a single ``ClaimRecord`` by ID, or ``None`` if absent."""
    for claim in load_claims(ws):
        if claim.claim_id == claim_id:
            return claim
    return None


def list_claims(
    ws: Workspace,
    *,
    unverified_only: bool = False,
    limit: int | None = None,
) -> list[ClaimRecord]:
    """List validated claims, optionally restricting to non-``SUPPORTED`` claims."""
    claims = load_claims(ws)
    if unverified_only:
        claims = [c for c in claims if c.entailment.status != EntailmentStatus.SUPPORTED]
    if limit is not None:
        claims = claims[: max(0, limit)]
    return claims


def _prepare_claim_record(
    claim: ClaimRecord | dict[str, Any],
    *,
    evidence_by_id: dict[str, EvidenceUnit],
    catalog: SourceCatalog,
) -> tuple[ClaimRecord, list[str]]:
    """Validate a single ``ClaimRecord`` in memory without touching disk."""
    rec = claim if isinstance(claim, ClaimRecord) else ClaimRecord.model_validate(claim)
    warnings: list[str] = []

    resolved_links: list[EvidenceLink] = []
    linked_units: list[EvidenceUnit] = []
    supporting_tiers: list[EvidenceTier] = []

    for link in rec.evidence_links:
        ev = evidence_by_id.get(link.evidence_id)
        if ev is None:
            raise OrphanReferenceError(
                f"Claim {rec.claim_id!r} references missing evidence_id {link.evidence_id!r} "
                "(zero orphan claims allowed).",
                code="ORPHAN_CLAIM_EVIDENCE_MISSING",
                exit_code=ExitCode.GATE_BLOCKED,
                details={"claim_id": rec.claim_id, "evidence_id": link.evidence_id},
            )
        source = catalog.get_by_id(ev.source_id)
        if source is None:
            raise OrphanReferenceError(
                f"Evidence {ev.evidence_id!r} linked by claim {rec.claim_id!r} references "
                f"missing source {ev.source_id!r}.",
                code="SOURCE_NOT_FOUND",
                exit_code=ExitCode.GATE_BLOCKED,
                source_id=ev.source_id,
                details={"claim_id": rec.claim_id, "evidence_id": ev.evidence_id},
            )
        _assert_source_usable(source)

        if link.evidence_tier is not None and link.evidence_tier != ev.evidence_tier:
            raise TierTransparencyError(
                f"Claim {rec.claim_id!r} link to {ev.evidence_id!r} declares tier "
                f"{link.evidence_tier.value!r}, but evidence has tier {ev.evidence_tier.value!r}.",
                code="LINK_TIER_MISMATCH",
                exit_code=ExitCode.GATE_BLOCKED,
                source_id=ev.source_id,
                details={"claim_id": rec.claim_id, "evidence_id": ev.evidence_id},
            )
        resolved_links.append(
            EvidenceLink(
                evidence_id=link.evidence_id,
                relation=link.relation,
                evidence_tier=ev.evidence_tier,
            )
        )
        linked_units.append(ev)
        if link.relation != "contradicts":
            supporting_tiers.append(ev.evidence_tier)

    tiers_for_strength = supporting_tiers or [ev.evidence_tier for ev in linked_units]
    actual_strongest = max(tiers_for_strength, key=lambda t: _TIER_RANK[t])

    if _TIER_RANK[rec.strongest_evidence_tier] > _TIER_RANK[actual_strongest]:
        raise TierTransparencyError(
            f"Claim {rec.claim_id!r} declares strongest_evidence_tier="
            f"{rec.strongest_evidence_tier.value!r}, exceeding strongest linked evidence tier "
            f"{actual_strongest.value!r}.",
            code="TIER_OVERCLAIM",
            exit_code=ExitCode.GATE_BLOCKED,
            details={"claim_id": rec.claim_id},
        )

    if actual_strongest == EvidenceTier.L3_METADATA_CITED and rec.modality == "causal":
        raise TierTransparencyError(
            f"Claim {rec.claim_id!r} asserts causal modality using only L3_METADATA_CITED "
            "evidence (full text not read).",
            code="L3_CAUSAL_OVERCLAIM",
            exit_code=ExitCode.GATE_BLOCKED,
            details={"claim_id": rec.claim_id},
        )

    if actual_strongest == EvidenceTier.L2_ABSTRACT_ONLY and not rec.scope_caveats:
        warnings.append(
            f"Claim {rec.claim_id!r} is backed only by L2_ABSTRACT_ONLY evidence; "
            "add an explicit abstract-only caveat to scope_caveats for full transparency."
        )
    elif actual_strongest == EvidenceTier.L3_METADATA_CITED and not rec.scope_caveats:
        warnings.append(
            f"Claim {rec.claim_id!r} is backed only by L3_METADATA_CITED evidence; "
            "add an explicit metadata-only caveat to scope_caveats for full transparency."
        )

    if any(ev.data_origin == "synthetic_demo" for ev in linked_units):
        warnings.append(
            f"Claim {rec.claim_id!r} links to synthetic_demo evidence; "
            "do not publish as real empirical findings."
        )

    rec = rec.model_copy(
        update={
            "evidence_links": resolved_links,
            "updated_at": utc_now_iso(),
        }
    )
    return rec, warnings


def record_claims_batch(
    ws: Workspace,
    claims: Sequence[ClaimRecord | dict[str, Any]],
    *,
    update: bool = False,
) -> list[ClaimWriteResult]:
    """Validate ALL ``ClaimRecord`` items in memory, then commit atomically."""
    if not claims:
        return []

    evidence_by_id = {ev.evidence_id: ev for ev in load_evidence(ws)}
    catalog = ws.load_catalog()
    prepared: list[tuple[ClaimRecord, list[str]]] = []

    with workspace_file_lock(ws.claims_path):
        existing = load_claims(ws)
        idx_by_id: dict[str, int] = {item.claim_id: idx for idx, item in enumerate(existing)}
        seen_in_batch: set[str] = set()

        for raw_claim in claims:
            rec, warnings = _prepare_claim_record(
                raw_claim,
                evidence_by_id=evidence_by_id,
                catalog=catalog,
            )
            if (rec.claim_id in idx_by_id or rec.claim_id in seen_in_batch) and not update:
                raise DuplicateRecordError(
                    f"Claim {rec.claim_id!r} already exists; pass --update to replace.",
                    code="DUPLICATE_CLAIM_ID",
                    details={"claim_id": rec.claim_id},
                )
            seen_in_batch.add(rec.claim_id)
            prepared.append((rec, warnings))

        merged = list(existing)
        for rec, _ in prepared:
            existing_idx = idx_by_id.get(rec.claim_id)
            if existing_idx is not None:
                merged[existing_idx] = rec
            else:
                idx_by_id[rec.claim_id] = len(merged)
                merged.append(rec)

        write_jsonl(ws.claims_path, merged, atomic=True)
        _sync_workflow_counters(ws, claims=merged)

    results: list[ClaimWriteResult] = []
    for rec, warnings in prepared:
        ev_ids = [link.evidence_id for link in rec.evidence_links]
        prov = record_event(
            ws,
            activity_type="claim_synthesize",
            tool_name="ri claim add",
            agent_kind="deterministic_tool",
            agent_id="ri-cli",
            used_entity_ids=ev_ids,
            generated_entity_ids=[rec.claim_id],
            was_derived_from=ev_ids,
            llm_involved=False,
            disclosure_category="none",
            human_verified=False,
            summary_note=(
                f"Stored {rec.modality} claim {rec.claim_id} "
                f"(strongest_tier={rec.strongest_evidence_tier.value}, links={len(ev_ids)})."
            ),
        )
        results.append(ClaimWriteResult(claim=rec, provenance=prov, warnings=warnings))
    return results


def record_claim(
    ws: Workspace,
    claim: ClaimRecord | dict[str, Any],
    *,
    update: bool = False,
) -> ClaimWriteResult:
    """Validate links & L2/L3 transparency, persist ``ClaimRecord``, and log provenance."""
    return record_claims_batch(ws, [claim], update=update)[0]


def add_claim(
    ws: Workspace,
    claim: ClaimRecord | dict[str, Any],
    *,
    update: bool = False,
) -> ClaimRecord:
    """Validate and persist a ``ClaimRecord`` to ``knowledge/claims.jsonl``."""
    return record_claim(ws, claim, update=update).claim
