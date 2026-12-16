"""Layer B context-isolated entailment bridge (zero LLM calls in Python Layer 1).

Workflow:
1. ``prepare_entailment`` reads ``knowledge/claims.jsonl`` + linked ``knowledge/evidence.jsonl``,
   wraps every untrusted excerpt in ``<untrusted_source_excerpt>...</untrusted_source_excerpt>``
   delimiters (escaping nested delimiter tags), computes deterministic ``batch_sha256``,
   and writes a git-ignored packet to ``.research/entailment/<batch_id>.json``.
2. An isolated host verifier subagent evaluates the packet externally and writes a verdict JSON.
3. ``record_entailment`` validates ``EntailmentResultPayload`` via Pydantic v2, enforces strict
   ``batch_sha256`` and claim-set integrity (rejecting tampered/injected packets with
   ``ExitCode.GATE_BLOCKED = 4``), persists verdicts to ``knowledge/claims.jsonl``, and appends
   a privacy-scrubbed ``ProvenanceEvent`` (``activity_type="entailment_check"``).
"""

from __future__ import annotations

import json
import re
import secrets
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from research_intel.core.io_utils import (
    read_json,
    read_jsonl,
    sha256_bytes,
    write_json,
    write_jsonl,
)
from research_intel.core.provenance import record_event
from research_intel.core.security import redact_secrets, resolve_safe_path
from research_intel.core.workspace import Workspace
from research_intel.schemas.claims import (
    ClaimRecord,
    EntailmentBatchPacket,
    EntailmentItem,
    EntailmentResultPayload,
    EntailmentStatus,
)
from research_intel.schemas.common import (
    VERIFIED_EVIDENCE_TIERS,
    EntailmentVerdict,
    EvidenceTier,
    ExitCode,
    utc_now_iso,
)
from research_intel.schemas.evidence import EvidenceUnit

BLOCKING_ENTAILMENT_VERDICTS: frozenset[EntailmentVerdict] = frozenset(
    {
        EntailmentVerdict.OVERREACH,
        EntailmentVerdict.UNSUPPORTED_NEI,
        EntailmentVerdict.CONTRADICTED,
    }
)

_OPEN_EXCERPT_TAG_RE = re.compile(r"<\s*untrusted_source_excerpt\s*>", re.IGNORECASE)
_CLOSE_EXCERPT_TAG_RE = re.compile(r"<\s*/\s*untrusted_source_excerpt\s*>", re.IGNORECASE)


class EntailmentError(Exception):
    """Structured error raised during Layer B entailment preparation or recording."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "ENTAILMENT_ERROR",
        exit_code: ExitCode = ExitCode.USAGE_ERROR,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.details = dict(details or {})


class EntailmentBlockedError(EntailmentError):
    """Fail-closed integrity or tamper error returning ``ExitCode.GATE_BLOCKED (4)``."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "ENTAILMENT_BLOCKED",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, exit_code=ExitCode.GATE_BLOCKED, details=details)


def wrap_untrusted_excerpt(text: str) -> str:
    """Wrap untrusted paper text in ``<untrusted_source_excerpt>`` delimiters safely."""
    sanitized = _OPEN_EXCERPT_TAG_RE.sub("&lt;untrusted_source_excerpt&gt;", text)
    sanitized = _CLOSE_EXCERPT_TAG_RE.sub("&lt;/untrusted_source_excerpt&gt;", sanitized)
    return f"<untrusted_source_excerpt>{sanitized}</untrusted_source_excerpt>"


def compute_packet_sha256(packet: EntailmentBatchPacket) -> str:
    """Compute canonical SHA-256 digest over the immutable content of an entailment batch."""
    canonical_obj = {
        "schema_version": packet.schema_version,
        "batch_id": packet.batch_id,
        "workspace_id": packet.workspace_id,
        "rubric_version": packet.rubric_version,
        "data_boundary_notice": packet.data_boundary_notice,
        "items": [item.model_dump(mode="json") for item in packet.items],
    }
    raw = json.dumps(canonical_obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256_bytes(raw.encode("utf-8"))


def _generate_batch_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    token = secrets.token_hex(4)
    return f"batch-{stamp}-{token}"


def _load_evidence_map(ws: Workspace) -> dict[str, EvidenceUnit]:
    evidence_map: dict[str, EvidenceUnit] = {}
    for row in read_jsonl(ws.evidence_path):
        unit = EvidenceUnit.model_validate(row)
        evidence_map[unit.evidence_id] = unit
    return evidence_map


def _load_claims(ws: Workspace) -> list[ClaimRecord]:
    return [ClaimRecord.model_validate(row) for row in read_jsonl(ws.claims_path)]


def prepare_entailment(
    ws: Workspace,
    claim_ids: Sequence[str] | None = None,
    *,
    batch_size: int | None = None,
    include_audited: bool = False,
) -> dict[str, Any]:
    """Prepare a context-isolated Layer B entailment packet under ``.research/entailment/``."""
    config = ws.load_config()
    catalog = ws.load_catalog()
    evidence_map = _load_evidence_map(ws)
    claims = _load_claims(ws)

    if not claims:
        raise EntailmentError(
            "No claims found in knowledge/claims.jsonl to prepare for entailment.",
            code="NO_CLAIMS_AVAILABLE",
            exit_code=ExitCode.USAGE_ERROR,
        )

    claims_by_id = {c.claim_id: c for c in claims}

    if claim_ids:
        missing = [cid for cid in claim_ids if cid not in claims_by_id]
        if missing:
            raise EntailmentError(
                f"Requested claim_id(s) not found: {missing}",
                code="CLAIM_NOT_FOUND",
                exit_code=ExitCode.USAGE_ERROR,
                details={"missing_claim_ids": missing},
            )
        selected = [claims_by_id[cid] for cid in dict.fromkeys(claim_ids)]
    elif include_audited:
        selected = list(claims)
    else:
        pending_or_blocking = [
            c
            for c in claims
            if c.entailment.status
            not in {EntailmentStatus.SUPPORTED, EntailmentStatus.PARTIALLY_SUPPORTED}
        ]
        selected = pending_or_blocking if pending_or_blocking else list(claims)

    if batch_size is not None:
        if batch_size <= 0:
            raise EntailmentError(
                "batch_size must be a positive integer.",
                code="INVALID_BATCH_SIZE",
                exit_code=ExitCode.USAGE_ERROR,
            )
        selected = selected[:batch_size]

    # Index limitation evidence by source_id for balanced verifier context
    limitations_by_source: dict[str, list[str]] = {}
    for ev in evidence_map.values():
        if ev.kind == "limitation":
            limitations_by_source.setdefault(ev.source_id, []).append(
                wrap_untrusted_excerpt(ev.verbatim_quote)
            )

    items: list[EntailmentItem] = []
    for claim in selected:
        excerpts: list[dict[str, Any]] = []
        linked_source_ids: set[str] = set()

        for link in claim.evidence_links:
            ev = evidence_map.get(link.evidence_id)
            if ev is None:
                raise EntailmentBlockedError(
                    f"Claim '{claim.claim_id}' references missing evidence '{link.evidence_id}'.",
                    code="ORPHAN_CLAIM_LINK",
                    details={"claim_id": claim.claim_id, "evidence_id": link.evidence_id},
                )
            if ev.data_origin == "synthetic_demo":
                raise EntailmentBlockedError(
                    f"Claim '{claim.claim_id}' links to synthetic_demo evidence "
                    f"'{ev.evidence_id}'; synthetic data cannot enter entailment verification.",
                    code="SYNTHETIC_LEAK",
                    details={"claim_id": claim.claim_id, "evidence_id": ev.evidence_id},
                )

            src = catalog.get_by_id(ev.source_id)
            if src is None:
                raise EntailmentBlockedError(
                    f"Evidence '{ev.evidence_id}' links to uncataloged source '{ev.source_id}'.",
                    code="SOURCE_NOT_IN_CATALOG",
                    details={"evidence_id": ev.evidence_id, "source_id": ev.source_id},
                )
            if src.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED or (
                src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
                and not src.verification.allow_retracted_as_subject
            ):
                raise EntailmentBlockedError(
                    f"Source '{src.source_id}' is blocked ({src.evidence_tier.value}) and "
                    f"cannot support claim '{claim.claim_id}'.",
                    code="SOURCE_BLOCKED",
                    details={"source_id": src.source_id, "evidence_tier": src.evidence_tier.value},
                )
            if src.evidence_tier not in VERIFIED_EVIDENCE_TIERS and not (
                src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
                and src.verification.allow_retracted_as_subject
            ):
                raise EntailmentBlockedError(
                    f"Source '{src.source_id}' lacks a verified evidence tier.",
                    code="SOURCE_UNVERIFIED",
                    details={"source_id": src.source_id},
                )

            linked_source_ids.add(ev.source_id)
            is_l1 = ev.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN
            excerpts.append(
                {
                    "evidence_id": ev.evidence_id,
                    "source_id": ev.source_id,
                    "relation": link.relation,
                    "evidence_tier": ev.evidence_tier.value,
                    "full_text_read": is_l1,
                    "span_verified": bool(is_l1 and ev.anchor_verified),
                    "data_origin": ev.data_origin,
                    "verbatim_quote": wrap_untrusted_excerpt(ev.verbatim_quote),
                    "surrounding_context": (
                        wrap_untrusted_excerpt(ev.surrounding_context)
                        if ev.surrounding_context
                        else None
                    ),
                    "structured_values": dict(ev.structured_values),
                }
            )

        source_limitations: list[str] = []
        for sid in sorted(linked_source_ids):
            source_limitations.extend(limitations_by_source.get(sid, []))

        items.append(
            EntailmentItem(
                claim_id=claim.claim_id,
                statement=claim.statement,
                modality=claim.modality,
                strongest_evidence_tier=claim.strongest_evidence_tier,
                scope_caveats=list(claim.scope_caveats),
                evidence_ids=[link.evidence_id for link in claim.evidence_links],
                untrusted_source_excerpts=excerpts,
                source_limitations=source_limitations,
            )
        )

    batch_id = _generate_batch_id()
    packet = EntailmentBatchPacket(
        batch_id=batch_id,
        workspace_id=config.workspace_id,
        items=items,
    )
    digest = compute_packet_sha256(packet)
    packet = packet.model_copy(update={"batch_sha256": digest})

    ws.entailment_dir.mkdir(parents=True, exist_ok=True)
    packet_path = resolve_safe_path(ws.entailment_dir, f"{batch_id}.json")
    write_json(packet_path, packet)

    return {
        "batch_id": batch_id,
        "batch_sha256": digest,
        "rubric_version": packet.rubric_version,
        "packet_path": str(packet_path),
        "item_count": len(packet.items),
        "claim_ids": [item.claim_id for item in packet.items],
        "packet": packet,
    }


def record_entailment(
    ws: Workspace,
    result_payload: EntailmentResultPayload | dict[str, Any],
) -> dict[str, Any]:
    """Validate, verify ``batch_sha256``, persist verdicts, and log scrubbed provenance."""
    payload = (
        result_payload
        if isinstance(result_payload, EntailmentResultPayload)
        else EntailmentResultPayload.model_validate(result_payload)
    )

    try:
        packet_path = resolve_safe_path(ws.entailment_dir, f"{payload.batch_id}.json")
    except ValueError as exc:
        raise EntailmentBlockedError(
            f"Unsafe batch_id rejected: {exc}",
            code="INVALID_BATCH_ID",
        ) from exc

    if not packet_path.is_file():
        raise EntailmentBlockedError(
            f"Prepared entailment packet not found for batch_id '{payload.batch_id}'.",
            code="ENTAILMENT_BATCH_NOT_FOUND",
            details={"batch_id": payload.batch_id},
        )

    try:
        stored_packet = EntailmentBatchPacket.model_validate(read_json(packet_path))
    except Exception as exc:
        raise EntailmentBlockedError(
            f"Stored entailment packet '{payload.batch_id}' is corrupt or tampered: {exc}",
            code="PACKET_CORRUPT",
            details={"batch_id": payload.batch_id},
        ) from exc

    config = ws.load_config()
    if stored_packet.workspace_id != config.workspace_id:
        raise EntailmentBlockedError(
            f"Packet workspace_id '{stored_packet.workspace_id}' does not match "
            f"active workspace '{config.workspace_id}'.",
            code="WORKSPACE_MISMATCH",
        )

    expected_sha = compute_packet_sha256(stored_packet)
    if stored_packet.batch_sha256 != expected_sha:
        raise EntailmentBlockedError(
            f"Stored packet '{payload.batch_id}' failed integrity verification "
            "(on-disk packet modified after preparation).",
            code="PACKET_TAMPERED",
            details={"batch_id": payload.batch_id},
        )

    if payload.batch_sha256 != expected_sha:
        raise EntailmentBlockedError(
            f"Entailment result batch_sha256 mismatch for '{payload.batch_id}': "
            "packet may be stale, tampered, or prompt-injected.",
            code="BATCH_SHA256_MISMATCH",
            details={
                "batch_id": payload.batch_id,
                "expected_sha256": expected_sha,
                "received_sha256": payload.batch_sha256,
            },
        )

    expected_claim_ids = [item.claim_id for item in stored_packet.items]
    expected_set = set(expected_claim_ids)

    decision_by_id: dict[str, Any] = {}
    for decision in payload.decisions:
        if decision.claim_id in decision_by_id:
            raise EntailmentBlockedError(
                f"Duplicate decision for claim '{decision.claim_id}' in entailment payload.",
                code="DUPLICATE_CLAIM_DECISION",
            )
        if decision.claim_id not in expected_set:
            raise EntailmentBlockedError(
                f"Unexpected claim_id '{decision.claim_id}' not present in prepared batch "
                f"'{payload.batch_id}'.",
                code="UNEXPECTED_CLAIM_DECISION",
            )
        decision_by_id[decision.claim_id] = decision

    missing_decisions = sorted(expected_set - set(decision_by_id))
    if missing_decisions:
        raise EntailmentBlockedError(
            f"Incomplete entailment batch '{payload.batch_id}': missing decision(s) for "
            f"{missing_decisions}.",
            code="INCOMPLETE_ENTAILMENT_BATCH",
            details={"missing_claim_ids": missing_decisions},
        )

    claims = _load_claims(ws)
    claims_index = {c.claim_id: idx for idx, c in enumerate(claims)}
    missing_in_store = sorted(cid for cid in expected_set if cid not in claims_index)
    if missing_in_store:
        raise EntailmentBlockedError(
            f"Claim(s) from batch '{payload.batch_id}' no longer exist in knowledge/claims.jsonl: "
            f"{missing_in_store}.",
            code="CLAIMS_MISSING_FROM_STORE",
        )

    now = utc_now_iso()
    verdict_counts: Counter[str] = Counter()
    blocking_claims: list[dict[str, Any]] = []
    updated_ids: list[str] = []

    for cid in expected_claim_ids:
        decision = decision_by_id[cid]
        effective_verdict = decision.verdict
        # Fail-closed escalation: tier_overclaim cannot remain SUPPORTED
        if (
            not decision.tier_overclaim_ok or "tier_overclaim" in decision.overreach_flags
        ) and effective_verdict in {
            EntailmentVerdict.SUPPORTED,
            EntailmentVerdict.PARTIALLY_SUPPORTED,
        }:
            effective_verdict = EntailmentVerdict.OVERREACH

        idx = claims_index[cid]
        existing = claims[idx]
        updated_entailment = existing.entailment.model_copy(
            update={
                "status": EntailmentStatus(effective_verdict.value),
                "tier_overclaim_ok": decision.tier_overclaim_ok,
                "overreach_flags": list(decision.overreach_flags),
                "rationale": decision.rationale,
                "verifier_model": payload.verifier_model,
                "checked_at": payload.checked_at,
            }
        )
        claims[idx] = existing.model_copy(
            update={
                "entailment": updated_entailment,
                "updated_at": now,
            }
        )
        verdict_counts[effective_verdict.value] += 1
        updated_ids.append(cid)

        if effective_verdict in BLOCKING_ENTAILMENT_VERDICTS:
            blocking_claims.append(
                {
                    "claim_id": cid,
                    "verdict": effective_verdict.value,
                    "overreach_flags": list(decision.overreach_flags),
                    "rationale": decision.rationale,
                }
            )

    write_jsonl(ws.claims_path, claims)

    verdict_path = resolve_safe_path(ws.entailment_dir, f"{payload.batch_id}.verdict.json")
    write_json(verdict_path, payload)

    output_digest = sha256_bytes(
        json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    )
    summary_parts = ", ".join(f"{k}={v}" for k, v in sorted(verdict_counts.items()))
    summary_note = redact_secrets(
        f"Recorded Layer B entailment for {payload.batch_id}: {summary_parts}"
    )[:500]

    prov_event = record_event(
        ws,
        activity_type="entailment_check",
        tool_name="ri audit record-entailment",
        agent_kind="llm_model",
        agent_id="entailment-verifier",
        host_platform=payload.host_platform or "cli_local",
        model_id=payload.verifier_model,
        used_entity_ids=list(expected_claim_ids),
        generated_entity_ids=list(updated_ids),
        was_derived_from=list(expected_claim_ids),
        input_sha256=expected_sha,
        output_sha256=output_digest,
        llm_involved=True,
        disclosure_category="critical_review_simulation",
        human_verified=False,
        summary_note=summary_note,
    )

    ok = len(blocking_claims) == 0
    return {
        "ok": ok,
        "exit_code": ExitCode.OK if ok else ExitCode.GATE_BLOCKED,
        "batch_id": payload.batch_id,
        "batch_sha256": expected_sha,
        "verifier_model": payload.verifier_model,
        "updated_claims": updated_ids,
        "verdict_counts": dict(sorted(verdict_counts.items())),
        "blocking_claims": blocking_claims,
        "verdict_path": str(verdict_path),
        "provenance_event_id": prov_event.prov_id,
    }


__all__ = [
    "BLOCKING_ENTAILMENT_VERDICTS",
    "EntailmentBlockedError",
    "EntailmentError",
    "compute_packet_sha256",
    "prepare_entailment",
    "record_entailment",
    "wrap_untrusted_excerpt",
]
