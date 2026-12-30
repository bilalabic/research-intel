"""Fail-closed Knowledge Store CRUD & validation over ``knowledge/{evidence,claims}.jsonl``."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from research_intel import __version__
from research_intel.core.io_utils import (
    read_json,
    read_jsonl,
    read_text_utf8,
    sha256_file,
    workspace_file_lock,
    write_jsonl,
    write_text_utf8,
)
from research_intel.core.provenance import generate_prov_id, record_events_batch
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


_BLOCKING_ENTAILMENT_VALUES: frozenset[str] = frozenset(
    s.value for s in _BLOCKING_ENTAILMENT_STATUSES
)


def _file_stat_sig(path: Path) -> tuple[bool, int, int]:
    """Return lightweight ``(exists, size_bytes, mtime_ns)`` signature for TOCTOU checks."""
    try:
        st = path.stat()
    except OSError:
        return (False, 0, 0)
    return (True, int(st.st_size), int(st.st_mtime_ns))


def _append_serialized_jsonl_lines(target: Path, json_lines: Sequence[str]) -> None:
    """Append pre-serialized compact UTF-8 LF JSONL lines with flush + fsync (caller holds lock)."""
    if not json_lines:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = ("\n".join(json_lines) + "\n").encode("utf-8")
    with target.open("a+b") as fh:
        fh.seek(0, os.SEEK_END)
        if fh.tell() > 0:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")
            fh.seek(0, os.SEEK_END)
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())


def _scan_jsonl_ids(
    path: Path,
    *,
    id_key: str,
    count_blocking_entailment: bool = False,
) -> tuple[set[str], int, int]:
    """Stream existing record IDs (and optional blocking entailment count) without Pydantic."""
    if not path.is_file():
        return set(), 0, 0
    seen_ids: set[str] = set()
    total = 0
    blocking = 0
    with path.open("r", encoding="utf-8-sig") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Malformed JSONL in {path} at line {line_no}: {exc}") from exc
            if not isinstance(obj, dict):
                raise ValueError(f"JSONL line {line_no} in {path} must be a JSON object")
            rec_id = obj.get(id_key)
            if isinstance(rec_id, str):
                seen_ids.add(rec_id)
            total += 1
            if count_blocking_entailment:
                ent = obj.get("entailment")
                if isinstance(ent, dict) and ent.get("status") in _BLOCKING_ENTAILMENT_VALUES:
                    blocking += 1
    return seen_ids, total, blocking


def _record_provenance_batch(
    ws: Workspace,
    events: Sequence[ProvenanceEvent],
) -> list[ProvenanceEvent]:
    """Persist a batch of validated, SHA-256 hash-chained ``ProvenanceEvent`` rows under lock."""
    if not events:
        return []
    return record_events_batch(ws, events)


def _parsed_doc_cache_path(ws: Workspace, file_sha256: str) -> Path:
    return ws.parsed_dir / f"{file_sha256}.doc.json"


def _load_cached_parsed_document(
    ws: Workspace,
    *,
    file_sha256: str,
    source_id: str,
) -> CanonicalDocument | None:
    cache_path = _parsed_doc_cache_path(ws, file_sha256)
    if not cache_path.is_file():
        return None
    try:
        cached = CanonicalDocument.model_validate_json(read_text_utf8(cache_path))
    except Exception:  # noqa: BLE001
        return None
    if cached.doc_sha256 != file_sha256:
        return None
    if cached.source_id != source_id:
        cached = cached.model_copy(update={"source_id": source_id})
    return cached


def _save_cached_parsed_document(
    ws: Workspace,
    *,
    file_sha256: str,
    doc: CanonicalDocument,
) -> None:
    if doc.doc_sha256 != file_sha256:
        return
    try:
        cache_path = _parsed_doc_cache_path(ws, file_sha256)
        write_text_utf8(cache_path, doc.model_dump_json(by_alias=True) + "\n", atomic=True)
    except OSError:
        # .research/parsed/ is a disposable cache; never fail canonical writes on cache IO error.
        return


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
        file_sha = sha256_file(target)
        cached = _load_cached_parsed_document(
            ws, file_sha256=file_sha, source_id=source.source_id
        )
        if cached is not None:
            return cached
        from research_intel.ingest.jats import parse_jats_file

        parsed = parse_jats_file(target, source_id=source.source_id)
        _save_cached_parsed_document(ws, file_sha256=file_sha, doc=parsed)
        return parsed
    if suffix == ".pdf":
        file_sha = sha256_file(target)
        cached = _load_cached_parsed_document(
            ws, file_sha256=file_sha, source_id=source.source_id
        )
        if cached is not None:
            return cached
        from research_intel.ingest.pdf_light import parse_pdf

        parsed = parse_pdf(target, source_id=source.source_id, extract_tables=False)
        _save_cached_parsed_document(ws, file_sha256=file_sha, doc=parsed)
        return parsed
    raise ValueError(f"Unsupported local document format for anchoring: {suffix!r}")


def _sync_workflow_counters(
    ws: Workspace,
    *,
    evidence_count: int | None = None,
    claims: list[ClaimRecord] | None = None,
    claims_count: int | None = None,
    claims_blocking: int | None = None,
) -> None:
    if not ws.state_path.is_file():
        return
    try:
        with workspace_file_lock(ws.state_path):
            state = ws.load_state()
            changed = False
            if evidence_count is not None:
                with workspace_file_lock(ws.evidence_path):
                    if ws.evidence_path.is_file():
                        _, live_evidence_count, _ = _scan_jsonl_ids(
                            ws.evidence_path, id_key="evidence_id"
                        )
                    else:
                        live_evidence_count = evidence_count
                state.counters.evidence_units = live_evidence_count
                changed = True
            if claims is not None or claims_count is not None:
                with workspace_file_lock(ws.claims_path):
                    if ws.claims_path.is_file():
                        _, live_claims_count, live_claims_blocking = _scan_jsonl_ids(
                            ws.claims_path,
                            id_key="claim_id",
                            count_blocking_entailment=True,
                        )
                    elif claims is not None:
                        live_claims_count = len(claims)
                        live_claims_blocking = sum(
                            1
                            for c in claims
                            if c.entailment.status in _BLOCKING_ENTAILMENT_STATUSES
                        )
                    else:
                        live_claims_count = claims_count or 0
                        live_claims_blocking = (
                            claims_blocking
                            if claims_blocking is not None
                            else state.counters.claims_blocking_entailment
                        )
                state.counters.claims_total = live_claims_count
                state.counters.claims_blocking_entailment = live_claims_blocking
                changed = True
            if changed:
                state.updated_at = utc_now_iso()
                ws.save_state(state)
    except FileNotFoundError:
        return


def load_evidence(ws: Workspace) -> list[EvidenceUnit]:
    """Load and validate all ``EvidenceUnit`` rows from ``knowledge/evidence.jsonl``."""
    return [EvidenceUnit.model_validate(row) for row in read_jsonl(ws.evidence_path)]


def get_evidence(ws: Workspace, evidence_id: str) -> EvidenceUnit | None:
    """Return a single ``EvidenceUnit`` by ID via streaming scan, or ``None`` if absent."""
    if not ws.evidence_path.is_file():
        return None
    needle = f'"{evidence_id}"'
    with ws.evidence_path.open("r", encoding="utf-8-sig") as fh:
        for raw_line in fh:
            if needle not in raw_line:
                continue
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("evidence_id") == evidence_id:
                return EvidenceUnit.model_validate(obj)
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


def _reverify_evidence_against_catalog(
    ev: EvidenceUnit,
    catalog: SourceCatalog,
) -> None:
    """Fast fail-closed source usability & tier-ceiling re-check inside write lock (TOCTOU)."""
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


def _load_catalog_for_ids(ws: Workspace, needed_source_ids: set[str]) -> SourceCatalog:
    """Load only referenced ``SourceRecord`` entries from ``sources/catalog.json`` (fast path)."""
    if not ws.catalog_path.is_file():
        return SourceCatalog()
    if not needed_source_ids:
        return SourceCatalog()
    raw = json.loads(read_text_utf8(ws.catalog_path))
    if not isinstance(raw, dict) or raw.get("schema_version") != "2.0.0":
        return ws.load_catalog()
    raw_sources = raw.get("sources")
    if not isinstance(raw_sources, list):
        return ws.load_catalog()
    matched: list[SourceRecord] = []
    for item in raw_sources:
        if isinstance(item, dict) and item.get("source_id") in needed_source_ids:
            matched.append(SourceRecord.model_validate(item))
    return SourceCatalog(sources=matched)


def record_evidence_batch(
    ws: Workspace,
    units: Sequence[EvidenceUnit | dict[str, Any]],
    *,
    document: CanonicalDocument | None = None,
    local_file: Path | str | None = None,
    update: bool = False,
) -> list[EvidenceWriteResult]:
    """Validate and anchor ALL ``EvidenceUnit`` items outside lock, then commit atomically."""
    if not units:
        return []

    # Step 1: Run slow document loading, PDF parsing, and quote anchoring OUTSIDE file lock.
    needed_ids: set[str] = set()
    for raw_unit in units:
        sid = (
            raw_unit.source_id
            if isinstance(raw_unit, EvidenceUnit)
            else raw_unit.get("source_id") if isinstance(raw_unit, dict) else None
        )
        if isinstance(sid, str) and sid:
            needed_ids.add(sid)

    cat_sig_before = _file_stat_sig(ws.catalog_path)
    catalog = _load_catalog_for_ids(ws, needed_ids)
    doc_cache: dict[str, CanonicalDocument] = {}
    prepared: list[tuple[EvidenceUnit, list[str]]] = []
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
        if ev.evidence_id in seen_in_batch and not update:
            raise DuplicateRecordError(
                f"Evidence unit {ev.evidence_id!r} already exists; pass --update to replace.",
                code="DUPLICATE_EVIDENCE_ID",
                source_id=ev.source_id,
                details={"evidence_id": ev.evidence_id},
            )
        seen_in_batch.add(ev.evidence_id)
        prepared.append((ev, warnings))

    # Step 2: Acquire evidence.jsonl.lock ONLY for brief TOCTOU check + read-check-write.
    total_evidence: int
    with workspace_file_lock(ws.evidence_path):
        if _file_stat_sig(ws.catalog_path) != cat_sig_before:
            fresh_catalog = _load_catalog_for_ids(ws, {ev.source_id for ev, _ in prepared})
            for ev, _ in prepared:
                _reverify_evidence_against_catalog(ev, fresh_catalog)

        if not update:
            existing_ids, existing_count, _ = _scan_jsonl_ids(
                ws.evidence_path, id_key="evidence_id"
            )
            for ev, _ in prepared:
                if ev.evidence_id in existing_ids:
                    raise DuplicateRecordError(
                        f"Evidence unit {ev.evidence_id!r} already exists; "
                        "pass --update to replace.",
                        code="DUPLICATE_EVIDENCE_ID",
                        source_id=ev.source_id,
                        details={"evidence_id": ev.evidence_id},
                    )
            serialized = [ev.model_dump_json(by_alias=True) for ev, _ in prepared]
            _append_serialized_jsonl_lines(ws.evidence_path, serialized)
            total_evidence = existing_count + len(prepared)
        else:
            existing = load_evidence(ws)
            idx_by_id: dict[str, int] = {
                item.evidence_id: idx for idx, item in enumerate(existing)
            }
            merged = list(existing)
            for ev, _ in prepared:
                existing_idx = idx_by_id.get(ev.evidence_id)
                if existing_idx is not None:
                    merged[existing_idx] = ev
                else:
                    idx_by_id[ev.evidence_id] = len(merged)
                    merged.append(ev)
            write_jsonl(ws.evidence_path, merged, atomic=True)
            total_evidence = len(merged)

    # Step 3: Sync workflow counters & append provenance under their own locks (no nested locks).
    _sync_workflow_counters(ws, evidence_count=total_evidence)

    prov_events: list[ProvenanceEvent] = []
    for ev, _warnings in prepared:
        prov = ProvenanceEvent(
            prov_id=generate_prov_id(),
            activity_type="evidence_extract",
            tool_name="ri evidence add",
            tool_version=__version__,
            agent_kind="deterministic_tool",
            agent_id="ri-cli",
            host_platform="cli_local",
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
        prov_events.append(prov)
    chained_events = _record_provenance_batch(ws, prov_events)
    return [
        EvidenceWriteResult(evidence=ev, provenance=chained_prov, warnings=warnings)
        for (ev, warnings), chained_prov in zip(prepared, chained_events, strict=True)
    ]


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
    """Return a single ``ClaimRecord`` by ID via streaming scan, or ``None`` if absent."""
    if not ws.claims_path.is_file():
        return None
    needle = f'"{claim_id}"'
    with ws.claims_path.open("r", encoding="utf-8-sig") as fh:
        for raw_line in fh:
            if needle not in raw_line:
                continue
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("claim_id") == claim_id:
                return ClaimRecord.model_validate(obj)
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
    """Validate ALL ``ClaimRecord`` items outside lock, then commit atomically."""
    if not claims:
        return []

    ev_sig_before = _file_stat_sig(ws.evidence_path)
    cat_sig_before = _file_stat_sig(ws.catalog_path)
    evidence_by_id = {ev.evidence_id: ev for ev in load_evidence(ws)}
    catalog = ws.load_catalog()

    def _prepare_all(
        ev_map: dict[str, EvidenceUnit],
        cat: SourceCatalog,
    ) -> list[tuple[ClaimRecord, list[str]]]:
        out: list[tuple[ClaimRecord, list[str]]] = []
        seen_in_batch: set[str] = set()
        for raw_claim in claims:
            rec, warnings = _prepare_claim_record(
                raw_claim,
                evidence_by_id=ev_map,
                catalog=cat,
            )
            if rec.claim_id in seen_in_batch and not update:
                raise DuplicateRecordError(
                    f"Claim {rec.claim_id!r} already exists; pass --update to replace.",
                    code="DUPLICATE_CLAIM_ID",
                    details={"claim_id": rec.claim_id},
                )
            seen_in_batch.add(rec.claim_id)
            out.append((rec, warnings))
        return out

    prepared = _prepare_all(evidence_by_id, catalog)

    total_claims: int
    total_blocking: int
    with workspace_file_lock(ws.claims_path):
        if (
            _file_stat_sig(ws.evidence_path) != ev_sig_before
            or _file_stat_sig(ws.catalog_path) != cat_sig_before
        ):
            fresh_ev = {ev.evidence_id: ev for ev in load_evidence(ws)}
            fresh_cat = ws.load_catalog()
            prepared = _prepare_all(fresh_ev, fresh_cat)

        if not update:
            existing_ids, existing_count, existing_blocking = _scan_jsonl_ids(
                ws.claims_path,
                id_key="claim_id",
                count_blocking_entailment=True,
            )
            for rec, _ in prepared:
                if rec.claim_id in existing_ids:
                    raise DuplicateRecordError(
                        f"Claim {rec.claim_id!r} already exists; pass --update to replace.",
                        code="DUPLICATE_CLAIM_ID",
                        details={"claim_id": rec.claim_id},
                    )
            serialized = [rec.model_dump_json(by_alias=True) for rec, _ in prepared]
            _append_serialized_jsonl_lines(ws.claims_path, serialized)
            total_claims = existing_count + len(prepared)
            total_blocking = existing_blocking + sum(
                1
                for rec, _ in prepared
                if rec.entailment.status in _BLOCKING_ENTAILMENT_STATUSES
            )
        else:
            existing = load_claims(ws)
            idx_by_id: dict[str, int] = {
                item.claim_id: idx for idx, item in enumerate(existing)
            }
            merged = list(existing)
            for rec, _ in prepared:
                existing_idx = idx_by_id.get(rec.claim_id)
                if existing_idx is not None:
                    merged[existing_idx] = rec
                else:
                    idx_by_id[rec.claim_id] = len(merged)
                    merged.append(rec)
            write_jsonl(ws.claims_path, merged, atomic=True)
            total_claims = len(merged)
            total_blocking = sum(
                1 for c in merged if c.entailment.status in _BLOCKING_ENTAILMENT_STATUSES
            )

    _sync_workflow_counters(
        ws,
        claims_count=total_claims,
        claims_blocking=total_blocking,
    )

    prov_events: list[ProvenanceEvent] = []
    for rec, _warnings in prepared:
        ev_ids = [link.evidence_id for link in rec.evidence_links]
        prov = ProvenanceEvent(
            prov_id=generate_prov_id(),
            activity_type="claim_synthesize",
            tool_name="ri claim add",
            tool_version=__version__,
            agent_kind="deterministic_tool",
            agent_id="ri-cli",
            host_platform="cli_local",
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
        prov_events.append(prov)
    chained_events = _record_provenance_batch(ws, prov_events)
    return [
        ClaimWriteResult(claim=rec, provenance=chained_prov, warnings=warnings)
        for (rec, warnings), chained_prov in zip(prepared, chained_events, strict=True)
    ]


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
