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

import hmac
import json
from collections import Counter
from collections.abc import Sequence
from typing import Any

from research_intel.core.errors import IntegrityBlockedError, UsageOrSchemaError
from research_intel.core.io_utils import (
    read_jsonl,
    sha256_bytes,
    workspace_file_lock,
    write_json,
    write_jsonl,
)
from research_intel.core.provenance import record_event
from research_intel.core.review_packets import (
    ReviewPacketBlockedError,
    ReviewPacketError,
    canonical_packet_digest,
    generate_batch_id,
    load_and_verify_packet,
    seal_and_write_packet,
    wrap_untrusted_excerpt,
)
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
BLOCKING_OVERREACH_FLAGS: frozenset[str] = frozenset(
    {
        "tier_overclaim",
        "correlation_as_causation",
        "unsupported_magnitude",
        "preprint_as_peer_reviewed",
        "synthetic_as_real",
    }
)
_ENTAILMENT_DIGEST_EXCLUDE: frozenset[str] = frozenset({"batch_sha256", "created_at"})


class EntailmentError(UsageOrSchemaError):
    """Structured error raised during Layer B entailment preparation or recording."""

    default_code: str = "ENTAILMENT_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str = "ENTAILMENT_ERROR",
        exit_code: ExitCode = ExitCode.USAGE_ERROR,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, exit_code=exit_code, details=details)


class EntailmentBlockedError(EntailmentError, IntegrityBlockedError):
    """Fail-closed integrity or tamper error returning ``ExitCode.GATE_BLOCKED (4)``."""

    default_code: str = "ENTAILMENT_BLOCKED"
    default_exit_code: ExitCode = ExitCode.GATE_BLOCKED

    def __init__(
        self,
        message: str,
        *,
        code: str = "ENTAILMENT_BLOCKED",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, exit_code=ExitCode.GATE_BLOCKED, details=details)


def compute_packet_sha256(packet: EntailmentBatchPacket) -> str:
    """Compute canonical SHA-256 digest over the immutable content of an entailment batch."""
    return canonical_packet_digest(packet, exclude_fields=_ENTAILMENT_DIGEST_EXCLUDE)


def _generate_batch_id() -> str:
    return generate_batch_id("batch", token_bytes=4)


def _load_evidence_map(ws: Workspace) -> dict[str, EvidenceUnit]:
    evidence_map: dict[str, EvidenceUnit] = {}
    for row in read_jsonl(ws.evidence_path):
        unit = EvidenceUnit.model_validate(row)
        evidence_map[unit.evidence_id] = unit
    return evidence_map


def _load_claims(ws: Workspace) -> list[ClaimRecord]:
    return [ClaimRecord.model_validate(row) for row in read_jsonl(ws.claims_path)]


def _sync_workflow_claim_counters(ws: Workspace, claims: Sequence[ClaimRecord], now: str) -> None:
    """Keep ``state/workflow.json`` claim counters synchronized under file lock."""
    if not ws.state_path.is_file():
        return
    blocking_statuses = {
        EntailmentStatus.PENDING,
        EntailmentStatus.CONTRADICTED,
        EntailmentStatus.OVERREACH,
        EntailmentStatus.UNSUPPORTED_NEI,
    }
    try:
        with workspace_file_lock(ws.state_path):
            state = ws.load_state()
            with workspace_file_lock(ws.claims_path):
                live_claims = _load_claims(ws) if ws.claims_path.is_file() else list(claims)
            blocking_count = sum(
                1 for c in live_claims if c.entailment.status in blocking_statuses
            )
            updated_counters = state.counters.model_copy(
                update={
                    "claims_total": len(live_claims),
                    "claims_blocking_entailment": blocking_count,
                }
            )
            ws.save_state(
                state.model_copy(
                    update={"counters": updated_counters, "updated_at": now}
                )
            )
    except FileNotFoundError:
        return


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

    # Index limitation evidence by source_id for balanced verifier context (skip synthetic_demo)
    limitations_by_source: dict[str, list[str]] = {}
    for lim_ev in evidence_map.values():
        if lim_ev.kind == "limitation" and lim_ev.data_origin != "synthetic_demo":
            limitations_by_source.setdefault(lim_ev.source_id, []).append(
                wrap_untrusted_excerpt(lim_ev.verbatim_quote)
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
    packet_path, digest, _sealed = seal_and_write_packet(
        ws.entailment_dir,
        batch_id,
        packet,
        digest_field="batch_sha256",
        exclude_fields=_ENTAILMENT_DIGEST_EXCLUDE,
    )
    packet = packet.model_copy(update={"batch_sha256": digest})

    return {
        "batch_id": batch_id,
        "batch_sha256": digest,
        "rubric_version": packet.rubric_version,
        "packet_path": str(packet_path),
        "item_count": len(packet.items),
        "claim_ids": [item.claim_id for item in packet.items],
        "packet": packet,
    }


def _effective_verdict(decision: Any) -> EntailmentVerdict:
    verdict = decision.verdict
    has_blocking_flag = any(flag in BLOCKING_OVERREACH_FLAGS for flag in decision.overreach_flags)
    if (not decision.tier_overclaim_ok or has_blocking_flag) and verdict in {
        EntailmentVerdict.SUPPORTED,
        EntailmentVerdict.PARTIALLY_SUPPORTED,
    }:
        return EntailmentVerdict.OVERREACH
    return verdict


def _validate_decision_map(
    payload: EntailmentResultPayload,
    expected_set: set[str],
) -> dict[str, Any]:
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
    return decision_by_id


def _verify_live_packet_fidelity(
    batch_id: str,
    packet_item: EntailmentItem,
    live_claim: ClaimRecord,
    evidence_map: dict[str, EvidenceUnit],
) -> None:
    """Fail closed if live claim fields or linked evidence quotes drifted since prepare."""
    live_ev_ids = [link.evidence_id for link in live_claim.evidence_links]
    if (
        live_claim.statement != packet_item.statement
        or live_claim.modality != packet_item.modality
        or live_claim.strongest_evidence_tier != packet_item.strongest_evidence_tier
        or live_ev_ids != list(packet_item.evidence_ids)
        or list(live_claim.scope_caveats) != list(packet_item.scope_caveats)
    ):
        raise EntailmentBlockedError(
            f"Claim '{live_claim.claim_id}' was modified after entailment packet '{batch_id}' "
            "was prepared; re-run 'ri audit prepare-entailment'.",
            code="STALE_PACKET_CLAIM_MUTATED",
            details={"batch_id": batch_id, "claim_id": live_claim.claim_id},
        )

    for excerpt in packet_item.untrusted_source_excerpts:
        eid = str(excerpt.get("evidence_id") or "")
        ev = evidence_map.get(eid)
        if ev is None:
            raise EntailmentBlockedError(
                f"Evidence '{eid}' referenced by sealed packet '{batch_id}' was deleted.",
                code="ORPHAN_CLAIM_LINK",
                details={"batch_id": batch_id, "claim_id": live_claim.claim_id, "evidence_id": eid},
            )
        if ev.data_origin == "synthetic_demo":
            raise EntailmentBlockedError(
                f"Evidence '{eid}' in claim '{live_claim.claim_id}' is synthetic_demo.",
                code="SYNTHETIC_LEAK",
                details={"batch_id": batch_id, "claim_id": live_claim.claim_id, "evidence_id": eid},
            )
        live_wrapped_quote = wrap_untrusted_excerpt(ev.verbatim_quote)
        live_wrapped_ctx = (
            wrap_untrusted_excerpt(ev.surrounding_context) if ev.surrounding_context else None
        )
        if (
            live_wrapped_quote != excerpt.get("verbatim_quote")
            or live_wrapped_ctx != excerpt.get("surrounding_context")
            or ev.evidence_tier.value != excerpt.get("evidence_tier")
            or ev.data_origin != excerpt.get("data_origin", ev.data_origin)
        ):
            raise EntailmentBlockedError(
                f"Evidence '{eid}' quote/tier changed after entailment packet '{batch_id}' "
                "was prepared; re-run 'ri audit prepare-entailment'.",
                code="STALE_PACKET_EVIDENCE_MUTATED",
                details={"batch_id": batch_id, "claim_id": live_claim.claim_id, "evidence_id": eid},
            )


def record_entailment(
    ws: Workspace,
    result_payload: EntailmentResultPayload | dict[str, Any],
    *,
    compare_payload: EntailmentResultPayload | dict[str, Any] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Verify ``batch_sha256``, live catalog/claims/evidence, replay guard, and persist verdicts."""
    payload = (
        result_payload
        if isinstance(result_payload, EntailmentResultPayload)
        else EntailmentResultPayload.model_validate(result_payload)
    )
    cmp_payload: EntailmentResultPayload | None = None
    if compare_payload is not None:
        cmp_payload = (
            compare_payload
            if isinstance(compare_payload, EntailmentResultPayload)
            else EntailmentResultPayload.model_validate(compare_payload)
        )

    config = ws.load_config()
    try:
        _packet_path, raw_packet, expected_sha = load_and_verify_packet(
            ws.entailment_dir,
            payload.batch_id,
            expected_sha256=payload.batch_sha256,
            expected_workspace_id=config.workspace_id,
            digest_field="batch_sha256",
            exclude_fields=_ENTAILMENT_DIGEST_EXCLUDE,
        )
    except ReviewPacketError as exc:
        raise EntailmentBlockedError(
            f"Prepared entailment packet not found for batch_id '{payload.batch_id}'.",
            code="ENTAILMENT_BATCH_NOT_FOUND",
            details={"batch_id": payload.batch_id},
        ) from exc
    except ReviewPacketBlockedError as exc:
        mapped_code = "WORKSPACE_MISMATCH" if exc.code == "WORKSPACE_ID_MISMATCH" else exc.code
        raise EntailmentBlockedError(
            str(exc),
            code=mapped_code,
            details=dict(exc.details) or {"batch_id": payload.batch_id},
        ) from exc

    try:
        stored_packet = EntailmentBatchPacket.model_validate(raw_packet)
    except Exception as exc:
        raise EntailmentBlockedError(
            f"Stored entailment packet '{payload.batch_id}' is corrupt or tampered: {exc}",
            code="PACKET_CORRUPT",
            details={"batch_id": payload.batch_id},
        ) from exc

    packet_item_by_id = {item.claim_id: item for item in stored_packet.items}
    expected_claim_ids = [item.claim_id for item in stored_packet.items]
    expected_set = set(expected_claim_ids)
    decision_by_id = _validate_decision_map(payload, expected_set)
    cmp_by_id: dict[str, Any] | None = None

    # Dual-pass split detection (V22-010): require deep adjudication on any verdict split
    if cmp_payload is not None:
        if cmp_payload.batch_id != payload.batch_id:
            raise EntailmentBlockedError(
                f"Compare payload batch_id '{cmp_payload.batch_id}' does not match "
                f"primary batch_id '{payload.batch_id}'.",
                code="COMPARE_BATCH_ID_MISMATCH",
                details={
                    "batch_id": payload.batch_id,
                    "compare_batch_id": cmp_payload.batch_id,
                },
            )
        if not hmac.compare_digest(cmp_payload.batch_sha256, expected_sha):
            raise EntailmentBlockedError(
                f"Compare payload batch_sha256 mismatch for '{payload.batch_id}'.",
                code="BATCH_SHA256_MISMATCH",
                details={
                    "batch_id": payload.batch_id,
                    "expected_sha256": expected_sha,
                    "received_sha256": cmp_payload.batch_sha256,
                },
            )
        cmp_by_id = _validate_decision_map(cmp_payload, expected_set)
        disputes: list[dict[str, Any]] = []
        for cid in expected_claim_ids:
            dec_a = decision_by_id[cid]
            dec_b = cmp_by_id[cid]
            va = _effective_verdict(dec_a)
            vb = _effective_verdict(dec_b)
            if va != vb:
                disputes.append(
                    {
                        "claim_id": cid,
                        "pass_a_verdict": va.value,
                        "pass_b_verdict": vb.value,
                        "pass_a_model": payload.verifier_model,
                        "pass_b_model": cmp_payload.verifier_model,
                        "pass_a_flags": list(dec_a.overreach_flags),
                        "pass_b_flags": list(dec_b.overreach_flags),
                        "pass_a_rationale": redact_secrets(dec_a.rationale)[:1000],
                        "pass_b_rationale": redact_secrets(dec_b.rationale)[:1000],
                    }
                )
        if disputes:
            disputes_path = resolve_safe_path(
                ws.entailment_dir, f"{payload.batch_id}.disputes.json"
            )
            write_json(
                disputes_path,
                {
                    "batch_id": payload.batch_id,
                    "batch_sha256": expected_sha,
                    "created_at": utc_now_iso(),
                    "pass_a_model": payload.verifier_model,
                    "pass_b_model": cmp_payload.verifier_model,
                    "disputed_claim_ids": [d["claim_id"] for d in disputes],
                    "disputes": disputes,
                },
            )
            raise EntailmentBlockedError(
                f"Dual-pass entailment split detected on {len(disputes)} claim(s) in batch "
                f"'{payload.batch_id}'; deep-tier adjudication is required.",
                code="SPLIT_VERDICT_DEEP_REQUIRED",
                details={
                    "batch_id": payload.batch_id,
                    "disputes_path": str(disputes_path),
                    "disputed_claim_ids": [d["claim_id"] for d in disputes],
                    "disputes": disputes,
                },
            )

    verdict_path = resolve_safe_path(ws.entailment_dir, f"{payload.batch_id}.verdict.json")
    now = utc_now_iso()
    verdict_counts: Counter[str] = Counter()
    blocking_claims: list[dict[str, Any]] = []
    updated_ids: list[str] = []
    blocking_verdicts = BLOCKING_ENTAILMENT_VERDICTS | (
        {EntailmentVerdict.PARTIALLY_SUPPORTED} if strict else frozenset()
    )

    with workspace_file_lock(ws.claims_path):
        claims = _load_claims(ws)
        claims_index = {c.claim_id: idx for idx, c in enumerate(claims)}
        missing_in_store = sorted(cid for cid in expected_set if cid not in claims_index)
        if missing_in_store:
            raise EntailmentBlockedError(
                f"Claim(s) from batch '{payload.batch_id}' no longer exist in "
                f"knowledge/claims.jsonl: {missing_in_store}.",
                code="CLAIMS_MISSING_FROM_STORE",
            )

        # Live catalog & evidence re-verification (fail-closed: never skip deleted/synthetic)
        catalog = ws.load_catalog()
        evidence_map = _load_evidence_map(ws)
        stale_sources: list[dict[str, Any]] = []
        for cid in expected_claim_ids:
            existing = claims[claims_index[cid]]
            decision = decision_by_id[cid]
            eff = _effective_verdict(decision)
            for link in existing.evidence_links:
                ev = evidence_map.get(link.evidence_id)
                if ev is None:
                    raise EntailmentBlockedError(
                        f"Claim '{cid}' references deleted/missing evidence '{link.evidence_id}'.",
                        code="ORPHAN_CLAIM_LINK",
                        details={
                            "batch_id": payload.batch_id,
                            "claim_id": cid,
                            "evidence_id": link.evidence_id,
                        },
                    )
                if ev.data_origin == "synthetic_demo":
                    raise EntailmentBlockedError(
                        f"Claim '{cid}' links to synthetic_demo evidence '{ev.evidence_id}'.",
                        code="SYNTHETIC_LEAK",
                        details={
                            "batch_id": payload.batch_id,
                            "claim_id": cid,
                            "evidence_id": ev.evidence_id,
                        },
                    )
                src = catalog.get_by_id(ev.source_id)
                if src is None:
                    raise EntailmentBlockedError(
                        f"Evidence '{ev.evidence_id}' links to missing catalog source "
                        f"'{ev.source_id}'.",
                        code="STALE_PACKET_SOURCE_MISSING",
                        details={
                            "batch_id": payload.batch_id,
                            "claim_id": cid,
                            "evidence_id": ev.evidence_id,
                            "source_id": ev.source_id,
                        },
                    )
                if eff in {EntailmentVerdict.SUPPORTED, EntailmentVerdict.PARTIALLY_SUPPORTED}:
                    is_retracted_blocked = (
                        src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
                        or src.verification.retraction_status == "retracted"
                    ) and not src.verification.allow_retracted_as_subject
                    is_unverified_blocked = src.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED
                    if is_retracted_blocked or is_unverified_blocked:
                        stale_sources.append(
                            {
                                "claim_id": cid,
                                "evidence_id": ev.evidence_id,
                                "source_id": src.source_id,
                                "evidence_tier": src.evidence_tier.value,
                                "retraction_status": src.verification.retraction_status,
                            }
                        )
        if stale_sources:
            raise EntailmentBlockedError(
                f"Entailment packet '{payload.batch_id}' is stale: {len(stale_sources)} linked "
                "source(s) are now RETRACTED_BLOCKED or UNVERIFIED_BLOCKED in "
                "sources/catalog.json.",
                code="STALE_PACKET_SOURCE_RETRACTED",
                details={
                    "batch_id": payload.batch_id,
                    "stale_sources": stale_sources,
                },
            )

        # Verify live claim statement & linked evidence quotes match sealed packet
        for cid in expected_claim_ids:
            _verify_live_packet_fidelity(
                payload.batch_id,
                packet_item_by_id[cid],
                claims[claims_index[cid]],
                evidence_map,
            )

        # Block replay of an already-applied verdict packet
        if verdict_path.is_file():
            raise EntailmentBlockedError(
                f"Entailment batch '{payload.batch_id}' was already recorded at "
                f"'{verdict_path.name}'; replay is blocked. Prepare a new batch first.",
                code="BATCH_ALREADY_RECORDED",
                details={"batch_id": payload.batch_id, "verdict_path": str(verdict_path)},
            )

        has_hard_blocking = False
        for cid in expected_claim_ids:
            decision = decision_by_id[cid]
            merged_flags = list(decision.overreach_flags)
            merged_tier_ok = bool(decision.tier_overclaim_ok)
            if cmp_by_id is not None:
                dec_b = cmp_by_id[cid]
                for flag in dec_b.overreach_flags:
                    if flag not in merged_flags:
                        merged_flags.append(flag)
                merged_tier_ok = merged_tier_ok and bool(dec_b.tier_overclaim_ok)
                merged_decision = decision.model_copy(
                    update={
                        "overreach_flags": merged_flags,
                        "tier_overclaim_ok": merged_tier_ok,
                    }
                )
            else:
                merged_decision = decision

            effective_verdict = _effective_verdict(merged_decision)
            if effective_verdict in BLOCKING_ENTAILMENT_VERDICTS:
                has_hard_blocking = True

            idx = claims_index[cid]
            existing = claims[idx]
            updated_entailment = existing.entailment.model_copy(
                update={
                    "status": EntailmentStatus(effective_verdict.value),
                    "tier_overclaim_ok": merged_tier_ok,
                    "overreach_flags": merged_flags,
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

            if effective_verdict in blocking_verdicts:
                blocking_claims.append(
                    {
                        "claim_id": cid,
                        "verdict": effective_verdict.value,
                        "overreach_flags": merged_flags,
                        "rationale": decision.rationale,
                    }
                )

        write_jsonl(ws.claims_path, claims)

        ok = len(blocking_claims) == 0
        # Seal verdict file once batch is accepted or definitively hard-blocked (prevents replay)
        if ok or has_hard_blocking:
            write_json(verdict_path, payload)

    _sync_workflow_claim_counters(ws, claims, now)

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

    return {
        "ok": ok,
        "exit_code": ExitCode.OK if ok else ExitCode.GATE_BLOCKED,
        "batch_id": payload.batch_id,
        "batch_sha256": expected_sha,
        "verifier_model": payload.verifier_model,
        "strict": bool(strict),
        "dual_pass_compared": cmp_payload is not None,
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
