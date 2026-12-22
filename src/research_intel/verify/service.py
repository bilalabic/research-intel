"""Layer A verification service: Tiered Evidence classification, catalog verification & gates.

Implements ADR-009:
- ``RETRACTED_BLOCKED``: fail-closed exit ``ExitCode.GATE_BLOCKED`` (4) unless
  ``allow_retracted_as_subject=True`` is explicitly set.
- ``UNVERIFIED_BLOCKED``: fabricated DOI / unverified -> fail-closed exit 4
  (transient network errors exit ``ExitCode.TRANSIENT_ERROR`` = 3, NEVER false CONFLICT).
- ``L1_FULLTEXT_SPAN``: verified + full text ingested/anchored.
- ``L2_ABSTRACT_ONLY``: verified + abstract available (``full_text_read=False``).
- ``L3_METADATA_CITED``: verified real bibliographic source / book / paywalled / user-attested
  ``UserAttestation`` (``span_verified=False``, ``full_text_read=False``).
"""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from research_intel.core.provenance import record_event
from research_intel.core.security import is_mocked_httpx_client, redact_secrets
from research_intel.core.text import normalize_doi
from research_intel.core.workspace import Workspace
from research_intel.discovery import crossref
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    ProviderRecord,
    clean_doi_for_schema,
    make_citekey,
    make_source_id,
    provider_record_to_source_record,
)
from research_intel.schemas.catalog import (
    AuthoritySource,
    CslIssued,
    CslItem,
    LifecycleStatus,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    UserAttestation,
)
from research_intel.schemas.common import (
    CapabilityGateId,
    CliMessage,
    EvidenceTier,
    ExitCode,
    GateState,
    VerificationStatus,
    utc_now_iso,
)
from research_intel.schemas.state import GateCheckResult
from research_intel.verify.reconcile import ReconciliationResult, reconcile_source
from research_intel.verify.retraction import (
    RetractionCheckResult,
    RetractionWatchIndex,
    check_retraction,
    load_retraction_watch_cache,
)

_VERIFIED_STATUSES: frozenset[VerificationStatus] = frozenset(
    {
        VerificationStatus.VERIFIED,
        VerificationStatus.PARTIAL,
        VerificationStatus.MANUAL_HITL_VERIFIED,
    }
)


@dataclass
class VerifySourceResult:
    """Complete Layer A verification output for a single source."""

    record: SourceRecord
    reconciliation: ReconciliationResult | None
    retraction: RetractionCheckResult
    evidence_tier: EvidenceTier
    full_text_read: bool
    span_verified: bool
    ok: bool
    exit_code: ExitCode
    saved: bool = False
    warnings: list[CliMessage] = field(default_factory=list)
    errors: list[CliMessage] = field(default_factory=list)
    telemetry: dict[str, Any] = field(default_factory=dict)
    provenance_event_id: str | None = None

    def to_data_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.record.source_id,
            "citekey": self.record.citekey,
            "evidence_tier": self.evidence_tier.value,
            "verification_status": self.record.verification.status.value,
            "retraction_status": self.record.verification.retraction_status,
            "allow_retracted_as_subject": self.record.verification.allow_retracted_as_subject,
            "vor_status": self.record.verification.vor_status,
            "vor_doi": self.record.vor_doi,
            "full_text_read": self.full_text_read,
            "span_verified": self.span_verified,
            "saved": self.saved,
            "record": self.record.model_dump(mode="json", by_alias=True),
        }


@dataclass
class VerifyCatalogResult:
    """Aggregate Layer A verification result across ``sources/catalog.json``."""

    total_sources: int
    tier_counts: dict[str, int]
    blocked_source_ids: list[str]
    retracted_source_ids: list[str]
    unverified_source_ids: list[str]
    transient_error_source_ids: list[str]
    strict_violation_source_ids: list[str]
    gate_status: GateState
    ok: bool
    exit_code: ExitCode
    warnings: list[CliMessage] = field(default_factory=list)
    errors: list[CliMessage] = field(default_factory=list)
    telemetry: dict[str, Any] = field(default_factory=dict)
    provenance_event_id: str | None = None


def classify_evidence_tier(
    record: SourceRecord,
    *,
    has_anchored_evidence: bool = False,
) -> tuple[EvidenceTier, bool, bool]:
    """Assign exact v2.0 Tiered Evidence level + ``(full_text_read, span_verified)`` flags.

    Returns:
        ``(evidence_tier, full_text_read, span_verified)``
    """
    if record.verification.retraction_status == "retracted":
        return EvidenceTier.RETRACTED_BLOCKED, False, False

    if record.verification.status not in _VERIFIED_STATUSES:
        return EvidenceTier.UNVERIFIED_BLOCKED, False, False

    has_local_fulltext = bool(
        (record.files.local_pdf_path and record.files.pdf_sha256)
        or (record.files.jats_xml_path and record.files.jats_sha256)
        or has_anchored_evidence
    )
    if has_local_fulltext:
        return EvidenceTier.L1_FULLTEXT_SPAN, True, True

    # User-attested local/paywall/book/YÖK records without API verification remain L3
    if (
        record.verification.status == VerificationStatus.MANUAL_HITL_VERIFIED
        and record.user_attestation is not None
    ):
        return EvidenceTier.L3_METADATA_CITED, False, False

    if record.csl.abstract and record.csl.abstract.strip():
        return EvidenceTier.L2_ABSTRACT_ONLY, False, False

    return EvidenceTier.L3_METADATA_CITED, False, False


def _workspace_mailto(ws: Workspace | None) -> str | None:
    if ws is None:
        return crossref.resolve_crossref_mailto(None)
    try:
        cfg = ws.load_config()
        ws_mailto = cfg.pack_config.get("crossref_mailto")
        if isinstance(ws_mailto, str) and ws_mailto.strip():
            return ws_mailto.strip()
    except (FileNotFoundError, ValueError):
        pass
    return crossref.resolve_crossref_mailto(None)


def _lifecycle_for_tier(
    tier: EvidenceTier,
    current: LifecycleStatus = "candidate",
) -> LifecycleStatus:
    if tier == EvidenceTier.RETRACTED_BLOCKED:
        return "blocked_retracted"
    if tier == EvidenceTier.UNVERIFIED_BLOCKED:
        return "blocked_unverified"
    if tier == EvidenceTier.L1_FULLTEXT_SPAN:
        return current if current in ("synthesized", "cited") else "full_text_parsed"
    return current if current in ("full_text_parsed", "synthesized", "cited") else "verified"


def _merge_consulted(*lists: list[AuthoritySource]) -> list[AuthoritySource]:
    out: list[AuthoritySource] = []
    for items in lists:
        for item in items:
            if item not in out:
                out.append(item)
    return out


def _bind_warning_source_id(
    warnings: Sequence[CliMessage],
    source_id: str,
) -> list[CliMessage]:
    """Ensure every forwarded reconciliation warning carries explicit ``source_id``."""
    out: list[CliMessage] = []
    for w in warnings:
        if w.source_id:
            out.append(w)
        else:
            out.append(w.model_copy(update={"source_id": source_id}))
    return out


def _sync_workspace_state_from_catalog(
    ws: Workspace,
    catalog: SourceCatalog,
    *,
    prov_id: str | None = None,
    strict_blocking: int = 0,
) -> GateState:
    l1 = l2 = l3 = blocked = 0
    for src in catalog.sources:
        if src.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN:
            l1 += 1
        elif src.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY:
            l2 += 1
        elif src.evidence_tier == EvidenceTier.L3_METADATA_CITED:
            l3 += 1
        elif src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED:
            if not src.verification.allow_retracted_as_subject:
                blocked += 1
        else:
            blocked += 1

    total_blocking = blocked + strict_blocking
    gate_state = (
        GateState.FAIL
        if total_blocking > 0
        else (GateState.PASS if catalog.sources else GateState.PENDING)
    )

    try:
        state = ws.load_state()
    except (FileNotFoundError, ValueError):
        return gate_state

    now = utc_now_iso()
    state.counters.total_sources = len(catalog.sources)
    state.counters.l1_fulltext_sources = l1
    state.counters.l2_abstract_sources = l2
    state.counters.l3_metadata_sources = l3
    state.counters.blocked_sources = blocked
    state.capability_gates.set(
        CapabilityGateId.CG2_SOURCES_VERIFIED,
        GateCheckResult(
            status=gate_state,
            blocking_issues_count=total_blocking,
            checked_at=now,
            last_prov_id=prov_id,
        ),
    )
    state.updated_at = now
    ws.save_state(state)
    return gate_state


def _build_record_from_reconciliation(
    *,
    doi: str | None,
    title: str | None,
    year: int | None,
    reconciliation: ReconciliationResult,
    retraction: RetractionCheckResult,
    allow_retracted_as_subject: bool,
    arxiv_id: str | None = None,
    existing: SourceRecord | None = None,
    existing_citekeys: set[str] | None = None,
    save_id: str | None = None,
    user_attestation: UserAttestation | None = None,
    files_override: SourceFiles | None = None,
) -> SourceRecord:
    canonical: ProviderRecord | None = reconciliation.canonical_record
    if canonical is not None:
        record = provider_record_to_source_record(
            canonical,
            existing_citekeys=existing_citekeys,
            explicit_source_id=save_id or (existing.source_id if existing else None),
        )
    else:
        norm_doi = clean_doi_for_schema(doi)
        fallback_title = (title or "").strip() or (
            f"Unresolved DOI {norm_doi}"
            if norm_doi
            else (f"Unresolved arXiv:{arxiv_id}" if arxiv_id else "Unknown source")
        )
        src_id = (
            make_source_id(explicit_id=save_id)
            if save_id
            else (
                existing.source_id
                if existing
                else make_source_id(doi=norm_doi, title=fallback_title, year=year)
            )
        )
        ck = (
            existing.citekey
            if existing
            else make_citekey([], year, fallback_title, existing=existing_citekeys)
        )
        record = SourceRecord(
            source_id=src_id,
            citekey=ck,
            csl=CslItem(
                id=ck,
                type="article",
                title=fallback_title,
                issued=CslIssued(date_parts=[[year]]) if year else None,
                DOI=norm_doi,
            ),
            identifiers=SourceIdentifiers(doi=norm_doi, arxiv_id=arxiv_id),
        )

    # Preserve existing local files, attestation, and tags if updating an existing catalog record
    if existing is not None:
        if not record.files.local_pdf_path and existing.files.local_pdf_path:
            record.files.local_pdf_path = existing.files.local_pdf_path
            record.files.pdf_sha256 = existing.files.pdf_sha256
            record.files.ingest_method = existing.files.ingest_method
        if not record.files.jats_xml_path and existing.files.jats_xml_path:
            record.files.jats_xml_path = existing.files.jats_xml_path
            record.files.jats_sha256 = existing.files.jats_sha256
            record.files.ingest_method = existing.files.ingest_method
        if existing.user_attestation is not None and user_attestation is None:
            record.user_attestation = existing.user_attestation
        for tag in existing.tags:
            if tag not in record.tags:
                record.tags.append(tag)

    if files_override is not None:
        record.files = files_override
    if user_attestation is not None:
        record.user_attestation = user_attestation

    # Merge verification state
    ver_status = (
        VerificationStatus.RETRACTED_BLOCKED
        if retraction.status == "retracted"
        else reconciliation.status
    )
    issues = list(reconciliation.issues)
    if retraction.status == "retracted" and retraction.reason:
        issues.append(f"RETRACTED: {retraction.reason}")

    consulted = _merge_consulted(reconciliation.sources_consulted, retraction.sources_consulted)
    record.verification = SourceVerification(
        status=ver_status,
        reconciliation_score=reconciliation.reconciliation_score,
        retraction_status=retraction.status,
        allow_retracted_as_subject=allow_retracted_as_subject,
        retraction_reason=retraction.reason,
        retraction_doi=clean_doi_for_schema(retraction.retraction_doi),
        retraction_date=retraction.retraction_date,
        retraction_source=retraction.retraction_source,
        vor_status=reconciliation.vor_status,
        superseded_by_doi=clean_doi_for_schema(reconciliation.vor_doi),
        peer_reviewed=reconciliation.peer_reviewed,
        sources_consulted=consulted,
        issues=issues,
        checked_at=utc_now_iso(),
    )
    return record


def verify_source(
    ws: Workspace | None,
    *,
    doi: str | None = None,
    title: str | None = None,
    year: int | None = None,
    author: str | None = None,
    arxiv_id: str | None = None,
    openalex_id: str | None = None,
    save_id: str | None = None,
    allow_retracted_as_subject: bool = False,
    user_attestation: UserAttestation | None = None,
    files_override: SourceFiles | None = None,
    has_anchored_evidence: bool = False,
    http: AcademicHttpClient | None = None,
    rw_index: RetractionWatchIndex | None = None,
) -> VerifySourceResult:
    """Run full Layer A deterministic verification and classify into v2.0 Tiered Evidence."""
    norm_doi = normalize_doi(doi)
    clean_title = (title or "").strip() or None
    clean_arxiv = (arxiv_id or "").strip() or None
    clean_oa_id = (openalex_id or "").strip() or None
    if not norm_doi and not clean_title and not clean_arxiv and not clean_oa_id:
        raise ValueError("verify_source requires --doi, --title, --arxiv-id, or --openalex-id.")

    own_http = http is None
    client = http or AcademicHttpClient(cache_dir=ws.cache_dir if ws is not None else None)
    mailto = _workspace_mailto(ws)
    active_rw = rw_index if rw_index is not None else load_retraction_watch_cache(ws)

    try:
        reconciliation = reconcile_source(
            client,
            doi=norm_doi,
            title=clean_title,
            year=year,
            author=author,
            arxiv_id=clean_arxiv,
            openalex_id=clean_oa_id,
            mailto=mailto,
        )

        # Cross-check offline Retraction Watch CSV + Crossref update-to + OpenAlex is_retracted
        effective_doi = norm_doi or (
            reconciliation.canonical_record.doi if reconciliation.canonical_record else None
        )
        effective_title = (
            reconciliation.canonical_record.title
            if reconciliation.canonical_record
            else clean_title
        )
        retraction = check_retraction(
            doi=effective_doi,
            title=effective_title,
            rw_index=active_rw,
            provider_records=reconciliation.records,
        )

        catalog: SourceCatalog | None = ws.load_catalog() if ws is not None else None
        existing: SourceRecord | None = None
        existing_citekeys: set[str] = set()
        if catalog is not None:
            existing_citekeys = {s.citekey for s in catalog.sources}
            if save_id:
                existing = catalog.get_by_id(make_source_id(explicit_id=save_id))
            if existing is None and effective_doi:
                existing = catalog.get_by_doi(effective_doi)

        record = _build_record_from_reconciliation(
            doi=norm_doi,
            title=clean_title,
            year=year,
            reconciliation=reconciliation,
            retraction=retraction,
            allow_retracted_as_subject=allow_retracted_as_subject,
            arxiv_id=clean_arxiv,
            existing=existing,
            existing_citekeys=existing_citekeys,
            save_id=save_id,
            user_attestation=user_attestation,
            files_override=files_override,
        )

        tier, full_text_read, span_verified = classify_evidence_tier(
            record,
            has_anchored_evidence=has_anchored_evidence,
        )
        record.evidence_tier = tier
        record.lifecycle_status = _lifecycle_for_tier(
            tier,
            current=existing.lifecycle_status if existing else "candidate",
        )
        if tier == EvidenceTier.L2_ABSTRACT_ONLY and record.files.ingest_method == "metadata_only":
            record.files.ingest_method = "abstract_only"

        warnings = _bind_warning_source_id(reconciliation.warnings, record.source_id)
        errors: list[CliMessage] = []
        exit_code = ExitCode.OK
        ok = True

        if tier == EvidenceTier.RETRACTED_BLOCKED:
            if allow_retracted_as_subject:
                warnings.append(
                    CliMessage(
                        code="RETRACTED_ALLOWED_AS_SUBJECT",
                        source_id=record.source_id,
                        message=(
                            f"Source {record.source_id} is RETRACTED "
                            f"({retraction.reason or 'retraction notice'}) "
                            "but explicitly allowed as meta-research subject "
                            "(--allow-retracted-as-subject)."
                        ),
                    )
                )
            else:
                ok = False
                exit_code = ExitCode.GATE_BLOCKED
                errors.append(
                    CliMessage(
                        code="RETRACTED_BLOCKED",
                        source_id=record.source_id,
                        message=(
                            "FAIL-CLOSED: Source is retracted "
                            f"({retraction.reason or 'Retraction detected'})."
                        ),
                        remediation=(
                            "Remove this source from evidence/citations, or pass "
                            "--allow-retracted-as-subject ONLY for meta-research on retractions."
                        ),
                    )
                )
        elif reconciliation.status in (
            VerificationStatus.TRANSIENT_ERROR,
            VerificationStatus.NETWORK_UNAVAILABLE,
        ):
            ok = False
            exit_code = ExitCode.TRANSIENT_ERROR
            errors.append(
                CliMessage(
                    code="TRANSIENT_ERROR",
                    source_id=record.source_id,
                    message=(
                        "Verification could not complete due to transient network/timeout error; "
                        "not classified as bibliographic conflict."
                    ),
                    remediation="Retry verification once network or upstream service recovers.",
                )
            )
        elif tier == EvidenceTier.UNVERIFIED_BLOCKED:
            ok = False
            exit_code = ExitCode.GATE_BLOCKED
            detail = "; ".join(reconciliation.issues) or f"status={reconciliation.status.value}"
            errors.append(
                CliMessage(
                    code="UNVERIFIED_BLOCKED",
                    source_id=record.source_id,
                    message=f"FAIL-CLOSED: Source failed Layer A verification ({detail}).",
                    remediation=(
                        "Check DOI/title accuracy. Do not cite unverified sources; for offline "
                        "books/YÖK theses/paywalled sources, import with explicit UserAttestation."
                    ),
                )
            )
        elif retraction.status == "expression_of_concern":
            warnings.append(
                CliMessage(
                    code="EXPRESSION_OF_CONCERN",
                    source_id=record.source_id,
                    message=f"Expression of concern noted: {retraction.reason}",
                )
            )
        elif tier == EvidenceTier.L2_ABSTRACT_ONLY:
            warnings.append(
                CliMessage(
                    code="ABSTRACT_ONLY_TIER",
                    source_id=record.source_id,
                    message=(
                        "Source verified at L2_ABSTRACT_ONLY (full_text_read=False); "
                        "restrict claims to abstract-level scope until full text is ingested."
                    ),
                )
            )
        elif tier == EvidenceTier.L3_METADATA_CITED:
            warnings.append(
                CliMessage(
                    code="METADATA_ONLY_TIER",
                    source_id=record.source_id,
                    message=(
                        "Source verified at L3_METADATA_CITED (span_verified=False); "
                        "cannot be reported as full-text span-anchored evidence."
                    ),
                )
            )

        saved = False
        prov_id: str | None = None
        if ws is not None:
            if save_id is not None and catalog is not None:
                catalog.upsert(record)
                ws.save_catalog(catalog)
                saved = True

            safe_note = redact_secrets(
                f"Layer A verify {record.source_id}: status={record.verification.status.value}, "
                f"tier={tier.value}, retraction={record.verification.retraction_status}, "
                f"vor={record.verification.vor_status}, saved={saved}."
            )[:480]
            ev = record_event(
                ws,
                activity_type="source_verify",
                tool_name="ri verify source",
                used_entity_ids=[record.source_id] if existing else [],
                generated_entity_ids=[record.source_id] if saved else [],
                llm_involved=False,
                disclosure_category="none",
                human_verified=bool(allow_retracted_as_subject or user_attestation is not None),
                summary_note=safe_note,
            )
            prov_id = ev.prov_id
            if saved and catalog is not None:
                _sync_workspace_state_from_catalog(ws, catalog, prov_id=prov_id)

        return VerifySourceResult(
            record=record,
            reconciliation=reconciliation,
            retraction=retraction,
            evidence_tier=tier,
            full_text_read=full_text_read,
            span_verified=span_verified,
            ok=ok,
            exit_code=exit_code,
            saved=saved,
            warnings=warnings,
            errors=errors,
            telemetry={"openalex": client.openalex_telemetry.to_dict()},
            provenance_event_id=prov_id,
        )
    finally:
        if own_http:
            client.close()


def verify_catalog(
    ws: Workspace,
    *,
    strict: bool = False,
    recheck: bool = False,
    offline: bool = False,
    http: AcademicHttpClient | None = None,
    rw_index: RetractionWatchIndex | None = None,
    max_workers: int | None = None,
) -> VerifyCatalogResult:
    """Verify all entries in ``sources/catalog.json`` and update ``CG2_SOURCES_VERIFIED``.

    Always runs offline Retraction Watch CSV checks across the entire catalog.
    Runs online Layer A reconciliation for unverified ``candidate`` records (or all records when
    ``recheck=True`` and ``offline=False``) using bounded concurrency (``max_workers<=4``)
    while preserving deterministic catalog ordering and sequential catalog writes. Fails closed
    (exit 4) if any source is ``RETRACTED_BLOCKED`` (without ``allow_retracted_as_subject``)
    or ``UNVERIFIED_BLOCKED``.
    """
    catalog = ws.load_catalog()
    active_rw = rw_index if rw_index is not None else load_retraction_watch_cache(ws)
    mailto = _workspace_mailto(ws)

    own_http = http is None
    client = http or AcademicHttpClient(cache_dir=ws.cache_dir)

    warnings: list[CliMessage] = []
    errors: list[CliMessage] = []
    blocked_ids: list[str] = []
    retracted_ids: list[str] = []
    unverified_ids: list[str] = []
    transient_ids: list[str] = []
    strict_violations: list[str] = []
    tier_counts: dict[str, int] = {tier.value: 0 for tier in EvidenceTier}

    try:
        # Phase 1: Prepare per-source metadata and execute online reconciliation (bounded parallel)
        source_meta: list[
            tuple[
                str | None,
                str | None,
                str | None,
                str,
                int | None,
                str | None,
                bool,
                bool,
            ]
        ] = []
        online_tasks: list[
            tuple[int, str | None, str, int | None, str | None, str | None, str | None]
        ] = []

        for idx, src in enumerate(catalog.sources):
            src_doi = normalize_doi(src.identifiers.doi or src.csl.DOI)
            src_arxiv_id = src.identifiers.arxiv_id
            src_openalex_id = src.identifiers.openalex_id
            src_title = src.csl.title
            src_year = (
                src.csl.issued.date_parts[0][0]
                if src.csl.issued and src.csl.issued.date_parts and src.csl.issued.date_parts[0]
                else None
            )
            src_author = (
                src.csl.author[0].family or src.csl.author[0].literal
                if src.csl.author
                else None
            )
            was_verified = (
                src.verification.status in _VERIFIED_STATUSES
                and src.evidence_tier
                not in (EvidenceTier.UNVERIFIED_BLOCKED, EvidenceTier.RETRACTED_BLOCKED)
            )
            should_query_online = not offline and (
                recheck
                or (
                    src.lifecycle_status == "candidate"
                    and src.verification.status != VerificationStatus.MANUAL_HITL_VERIFIED
                    and src.evidence_tier != EvidenceTier.RETRACTED_BLOCKED
                )
            )
            source_meta.append(
                (
                    src_doi,
                    src_arxiv_id,
                    src_openalex_id,
                    src_title,
                    src_year,
                    src_author,
                    was_verified,
                    should_query_online,
                )
            )
            if should_query_online and (src_doi or src_title or src_arxiv_id or src_openalex_id):
                online_tasks.append(
                    (
                        idx,
                        src_doi,
                        src_title,
                        src_year,
                        src_author,
                        src_arxiv_id,
                        src_openalex_id,
                    )
                )

        def _reconcile_one(
            task: tuple[int, str | None, str, int | None, str | None, str | None, str | None],
        ) -> tuple[int, ReconciliationResult]:
            t_idx, t_doi, t_title, t_year, t_author, t_arxiv, t_oa = task
            recon_res = reconcile_source(
                client,
                doi=t_doi,
                title=t_title,
                year=t_year,
                author=t_author,
                arxiv_id=t_arxiv,
                openalex_id=t_oa,
                mailto=mailto,
            )
            return t_idx, recon_res

        if max_workers is not None:
            effective_workers = min(4, max(1, int(max_workers)), max(1, len(online_tasks)))
        elif len(online_tasks) <= 1 or is_mocked_httpx_client(client._client):
            effective_workers = 1
        else:
            effective_workers = min(4, len(online_tasks))

        recon_by_idx: dict[int, ReconciliationResult] = {}
        if online_tasks:
            if effective_workers > 1:
                with ThreadPoolExecutor(max_workers=effective_workers) as pool:
                    futures = [pool.submit(_reconcile_one, task) for task in online_tasks]
                    for fut in futures:
                        t_idx, recon_res = fut.result()
                        recon_by_idx[t_idx] = recon_res
            else:
                for task in online_tasks:
                    t_idx, recon_res = _reconcile_one(task)
                    recon_by_idx[t_idx] = recon_res

        # Phase 2: Sequential deterministic merge, retraction check, and catalog update
        updated_sources: list[SourceRecord] = []
        for idx, src in enumerate(catalog.sources):
            src_doi, _, _, src_title, _, _, was_verified, _ = source_meta[idx]

            provider_records: list[ProviderRecord] = []
            recheck_transient_preserved = False
            recon = recon_by_idx.get(idx)
            if recon is not None:
                provider_records = recon.records
                warnings.extend(_bind_warning_source_id(recon.warnings, src.source_id))
                retraction = check_retraction(
                    doi=src_doi,
                    title=src_title,
                    rw_index=active_rw,
                    provider_records=provider_records,
                )

                is_transient_recon = recon.status in (
                    VerificationStatus.TRANSIENT_ERROR,
                    VerificationStatus.NETWORK_UNAVAILABLE,
                )
                if is_transient_recon and was_verified and retraction.status != "retracted":
                    # Preserve previously verified record across transient outages (AUD-016).
                    recheck_transient_preserved = True
                    if (
                        retraction.status in ("expression_of_concern", "corrected_notice")
                        and src.verification.retraction_status not in ("retracted",)
                    ):
                        src.verification.retraction_status = retraction.status
                        src.verification.retraction_reason = (
                            retraction.reason or src.verification.retraction_reason
                        )
                        src.verification.retraction_doi = (
                            clean_doi_for_schema(retraction.retraction_doi)
                            or src.verification.retraction_doi
                        )
                        src.verification.retraction_date = (
                            retraction.retraction_date or src.verification.retraction_date
                        )
                        src.verification.retraction_source = (
                            retraction.retraction_source or src.verification.retraction_source
                        )
                else:
                    # Update fields on src preserving source_id, citekey, files, attestation
                    if recon.canonical_record is not None:
                        if not src.csl.abstract and recon.canonical_record.abstract:
                            src.csl.abstract = recon.canonical_record.abstract
                        if not src.identifiers.openalex_id and recon.canonical_record.openalex_id:
                            src.identifiers.openalex_id = recon.canonical_record.openalex_id
                        if not src.identifiers.arxiv_id and recon.canonical_record.arxiv_id:
                            src.identifiers.arxiv_id = recon.canonical_record.arxiv_id
                        if not src.files.oa_pdf_url and recon.canonical_record.oa_pdf_url:
                            src.files.oa_pdf_url = recon.canonical_record.oa_pdf_url

                    src.verification.status = (
                        VerificationStatus.RETRACTED_BLOCKED
                        if retraction.status == "retracted"
                        else recon.status
                    )
                    src.verification.reconciliation_score = recon.reconciliation_score
                    src.verification.retraction_status = retraction.status
                    src.verification.retraction_reason = retraction.reason
                    src.verification.retraction_doi = clean_doi_for_schema(
                        retraction.retraction_doi
                    )
                    src.verification.retraction_date = retraction.retraction_date
                    src.verification.retraction_source = retraction.retraction_source
                    src.verification.vor_status = recon.vor_status
                    src.verification.superseded_by_doi = clean_doi_for_schema(recon.vor_doi)
                    src.verification.peer_reviewed = recon.peer_reviewed
                    src.verification.sources_consulted = _merge_consulted(
                        src.verification.sources_consulted,
                        recon.sources_consulted,
                        retraction.sources_consulted,
                    )
                    src.verification.issues = list(recon.issues)
                    src.verification.checked_at = utc_now_iso()
            else:
                # Always run offline Retraction Watch cross-check even without online recheck
                retraction = check_retraction(
                    doi=src_doi,
                    title=src_title,
                    rw_index=active_rw,
                    provider_records=[],
                )
                if retraction.status == "retracted":
                    src.verification.retraction_status = "retracted"
                    src.verification.retraction_reason = (
                        retraction.reason or src.verification.retraction_reason
                    )
                    src.verification.retraction_doi = (
                        clean_doi_for_schema(retraction.retraction_doi)
                        or src.verification.retraction_doi
                    )
                    src.verification.retraction_date = (
                        retraction.retraction_date or src.verification.retraction_date
                    )
                    src.verification.retraction_source = (
                        retraction.retraction_source or src.verification.retraction_source
                    )
                    src.verification.status = VerificationStatus.RETRACTED_BLOCKED
                    src.verification.sources_consulted = _merge_consulted(
                        src.verification.sources_consulted,
                        retraction.sources_consulted,
                    )
                    src.verification.checked_at = utc_now_iso()
                elif (
                    retraction.status in ("expression_of_concern", "corrected_notice")
                    and src.verification.retraction_status not in ("retracted",)
                ):
                    src.verification.retraction_status = retraction.status
                    src.verification.retraction_reason = (
                        retraction.reason or src.verification.retraction_reason
                    )
                    src.verification.retraction_doi = (
                        clean_doi_for_schema(retraction.retraction_doi)
                        or src.verification.retraction_doi
                    )
                    src.verification.retraction_date = (
                        retraction.retraction_date or src.verification.retraction_date
                    )
                    src.verification.retraction_source = (
                        retraction.retraction_source or src.verification.retraction_source
                    )
                elif (
                    retraction.status == "clean"
                    and src.verification.retraction_status == "unchecked"
                ):
                    src.verification.retraction_status = "clean"
                    src.verification.sources_consulted = _merge_consulted(
                        src.verification.sources_consulted,
                        retraction.sources_consulted,
                    )

            # Recompute tiered evidence
            tier, _, _ = classify_evidence_tier(src)
            src.evidence_tier = tier
            src.lifecycle_status = _lifecycle_for_tier(tier, current=src.lifecycle_status)
            tier_counts[tier.value] = tier_counts.get(tier.value, 0) + 1

            if recheck_transient_preserved:
                transient_ids.append(src.source_id)
                warnings.append(
                    CliMessage(
                        code="RECHECK_TRANSIENT_PRESERVED",
                        source_id=src.source_id,
                        message=(
                            f"Transient error while rechecking {src.source_id}; "
                            f"preserved existing verified tier ({tier.value})."
                        ),
                        remediation="Retry 'ri verify catalog --recheck' once upstream recovers.",
                    )
                )
                errors.append(
                    CliMessage(
                        code="TRANSIENT_ERROR",
                        source_id=src.source_id,
                        message=(
                            f"Source {src.source_id} recheck encountered a transient error; "
                            "existing verified record preserved."
                        ),
                    )
                )

            if tier == EvidenceTier.RETRACTED_BLOCKED:
                retracted_ids.append(src.source_id)
                if src.verification.allow_retracted_as_subject:
                    warnings.append(
                        CliMessage(
                            code="RETRACTED_ALLOWED_AS_SUBJECT",
                            source_id=src.source_id,
                            message=(
                                f"Retracted source {src.source_id} allowed as subject "
                                "(allow_retracted_as_subject=True)."
                            ),
                        )
                    )
                else:
                    blocked_ids.append(src.source_id)
                    errors.append(
                        CliMessage(
                            code="RETRACTED_BLOCKED",
                            source_id=src.source_id,
                            message=(
                                f"Source {src.source_id} is RETRACTED_BLOCKED: "
                                f"{src.verification.retraction_reason or 'retraction detected'}."
                            ),
                        )
                    )
            elif src.verification.status in (
                VerificationStatus.TRANSIENT_ERROR,
                VerificationStatus.NETWORK_UNAVAILABLE,
            ):
                transient_ids.append(src.source_id)
                errors.append(
                    CliMessage(
                        code="TRANSIENT_ERROR",
                        source_id=src.source_id,
                        message=(
                            f"Source {src.source_id} could not be verified due to transient error."
                        ),
                    )
                )
            elif tier == EvidenceTier.UNVERIFIED_BLOCKED:
                unverified_ids.append(src.source_id)
                blocked_ids.append(src.source_id)
                errors.append(
                    CliMessage(
                        code="UNVERIFIED_BLOCKED",
                        source_id=src.source_id,
                        message=(
                            f"Source {src.source_id} is UNVERIFIED_BLOCKED "
                            f"(status={src.verification.status.value})."
                        ),
                    )
                )
            else:
                if src.verification.vor_status == "superseded_by_vor":
                    msg = CliMessage(
                        code="PREPRINT_SUPERSEDED_BY_VOR",
                        source_id=src.source_id,
                        message=(
                            f"Source {src.source_id} is superseded by VoR DOI {src.vor_doi}."
                        ),
                    )
                    if strict:
                        strict_violations.append(src.source_id)
                        errors.append(msg)
                    else:
                        warnings.append(msg)
                if src.verification.retraction_status == "expression_of_concern":
                    msg = CliMessage(
                        code="EXPRESSION_OF_CONCERN",
                        source_id=src.source_id,
                        message=(
                            f"Source {src.source_id} carries an expression of concern: "
                            f"{src.verification.retraction_reason}"
                        ),
                    )
                    if strict:
                        strict_violations.append(src.source_id)
                        errors.append(msg)
                    else:
                        warnings.append(msg)

            updated_sources.append(src)

        catalog.sources = updated_sources
        catalog.updated_at = utc_now_iso()
        ws.save_catalog(catalog)

        ev = record_event(
            ws,
            activity_type="source_verify",
            tool_name="ri verify catalog",
            used_entity_ids=[s.source_id for s in catalog.sources],
            generated_entity_ids=[s.source_id for s in catalog.sources],
            llm_involved=False,
            disclosure_category="none",
            human_verified=False,
            summary_note=(
                f"Catalog Layer A verification (strict={strict}): total={len(catalog.sources)}, "
                f"L1={tier_counts['L1_FULLTEXT_SPAN']}, L2={tier_counts['L2_ABSTRACT_ONLY']}, "
                f"L3={tier_counts['L3_METADATA_CITED']}, blocked={len(blocked_ids)}, "
                f"transient={len(transient_ids)}."
            )[:480],
        )

        gate_state = _sync_workspace_state_from_catalog(
            ws,
            catalog,
            prov_id=ev.prov_id,
            strict_blocking=len(strict_violations),
        )

        if blocked_ids or strict_violations:
            ok = False
            exit_code = ExitCode.GATE_BLOCKED
        elif transient_ids:
            ok = False
            exit_code = ExitCode.TRANSIENT_ERROR
        else:
            ok = True
            exit_code = ExitCode.OK

        return VerifyCatalogResult(
            total_sources=len(catalog.sources),
            tier_counts=tier_counts,
            blocked_source_ids=blocked_ids,
            retracted_source_ids=retracted_ids,
            unverified_source_ids=unverified_ids,
            transient_error_source_ids=transient_ids,
            strict_violation_source_ids=strict_violations,
            gate_status=gate_state,
            ok=ok,
            exit_code=exit_code,
            warnings=warnings,
            errors=errors,
            telemetry={"openalex": client.openalex_telemetry.to_dict()},
            provenance_event_id=ev.prov_id,
        )
    finally:
        if own_http:
            client.close()
