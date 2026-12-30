"""PRISMA 2020 isolated dual-screener bridge (zero LLM calls in Python Layer 1).

Workflow (``ri screen ...``):

1. ``init_rubric`` validates a PICO/SPIDER :class:`ScreeningRubric` and persists it to
   ``sources/screening_rubric.json``.
2. ``prepare_screening`` writes one isolated packet per slot to
   ``.research/screening/<batch_id>-<slot>.json``. Packets only carry bibliographic metadata
   wrapped in ``<untrusted_source_excerpt>`` delimiters and **never** any screener vote, so
   slot ``a`` cannot see slot ``b`` decisions (and vice versa) before committing.
3. ``record_screening`` verifies the packet SHA-256 (tamper -> exit 4), the slot independence
   lock (same ``(batch_id, screener_id)`` in both slots, duplicate slot commits -> exit 4),
   full item coverage, and appends vote records to ``sources/screening.jsonl``.
4. ``resolve_screening`` records **human-only** tie-breaks (AI-only or single-slot tie-breaks
   fail closed with exit 4) and syncs ``sources/catalog.json`` lifecycle status to
   ``screened_in`` / ``screened_out``.
5. ``screening_stats`` reports Cohen's kappa, PABAK (PI/BI), Gwet's AC1 (SE + 95% CI) and the
   automatic ``KAPPA_PREVALENCE_PARADOX_WARNING``.

Every committing step appends a privacy-scrubbed ``ProvenanceEvent`` with
``activity_type="screening_review"``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from research_intel.core.errors import IntegrityBlockedError, UsageOrSchemaError
from research_intel.core.io_utils import (
    read_json,
    read_jsonl,
    read_text_utf8,
    sha256_bytes,
    workspace_file_lock,
    write_json,
    write_text_utf8,
)
from research_intel.core.provenance import record_event
from research_intel.core.review_packets import (
    ReviewPacketBlockedError,
    ReviewPacketError,
    canonical_packet_digest,
    load_and_verify_packet,
    seal_and_write_packet,
    wrap_untrusted_excerpt,
)
from research_intel.core.security import redact_secrets, resolve_safe_path
from research_intel.core.workspace import Workspace
from research_intel.schemas.catalog import SourceRecord
from research_intel.schemas.common import EvidenceTier, ExitCode, utc_now_iso
from research_intel.schemas.screening import (
    SCREENING_STAGES,
    SLOT_INSTRUCTIONS,
    STAGE_ABBREVIATIONS,
    ScreeningPacket,
    ScreeningPacketItem,
    ScreeningRecord,
    ScreeningResolvePayload,
    ScreeningRubric,
    ScreeningVotePayload,
    SearchLogEntry,
)

SCREENING_LEDGER_FILENAME = "screening.jsonl"
SCREENING_RUBRIC_FILENAME = "screening_rubric.json"
SEARCH_LOG_FILENAME = "search_log.jsonl"

STATUS_PENDING_SECOND_SLOT = "pending_second_slot"
STATUS_AGREED_INCLUDE = "agreed_include"
STATUS_AGREED_EXCLUDE = "agreed_exclude"
STATUS_CONFLICT_PENDING = "conflict_pending"
STATUS_RESOLVED_INCLUDE = "resolved_include"
STATUS_RESOLVED_EXCLUDE = "resolved_exclude"

_BLOCKED_LIFECYCLES: frozenset[str] = frozenset({"blocked_retracted", "blocked_unverified"})
_BLOCKED_TIERS: frozenset[EvidenceTier] = frozenset(
    {EvidenceTier.RETRACTED_BLOCKED, EvidenceTier.UNVERIFIED_BLOCKED}
)
_SCREEN_IN_OVERRIDABLE: frozenset[str] = frozenset({"candidate", "verified", "screened_out"})
_SCREEN_OUT_OVERRIDABLE: frozenset[str] = frozenset(
    {"candidate", "verified", "screened_in", "full_text_parsed"}
)
_AGREEMENT_CATEGORIES: tuple[str, str] = ("include", "exclude")
_SCREENING_3CLASS_CATEGORIES: tuple[str, str, str] = ("include", "exclude", "uncertain")
_VALID_RANKERS: tuple[str, ...] = ("auto", "cnb", "logreg", "rubric")
_SCREENING_DIGEST_EXCLUDE: frozenset[str] = frozenset({"batch_sha256"})


class ScreeningError(UsageOrSchemaError):
    """Structured screening error (default exit code 2)."""

    default_code: str = "SCREENING_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str = "SCREENING_ERROR",
        exit_code: ExitCode = ExitCode.USAGE_ERROR,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, exit_code=exit_code, details=details)


class ScreeningBlockedError(ScreeningError, IntegrityBlockedError):
    """Fail-closed integrity / independence violation returning ``ExitCode.GATE_BLOCKED``."""

    default_code: str = "SCREENING_BLOCKED"
    default_exit_code: ExitCode = ExitCode.GATE_BLOCKED

    def __init__(
        self,
        message: str,
        *,
        code: str = "SCREENING_BLOCKED",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, exit_code=ExitCode.GATE_BLOCKED, details=details)


# ---------------------------------------------------------------------------
# Paths & loaders
# ---------------------------------------------------------------------------


def screening_ledger_path(ws: Workspace) -> Path:
    """Return ``sources/screening.jsonl``."""
    return ws.sources_dir / SCREENING_LEDGER_FILENAME


def screening_rubric_path(ws: Workspace) -> Path:
    """Return ``sources/screening_rubric.json``."""
    return ws.sources_dir / SCREENING_RUBRIC_FILENAME


def search_log_path(ws: Workspace) -> Path:
    """Return ``sources/search_log.jsonl``."""
    return ws.sources_dir / SEARCH_LOG_FILENAME


def screening_packets_dir(ws: Workspace) -> Path:
    """Return the git-ignored isolation bridge directory ``.research/screening``."""
    return ws.research_dir / "screening"


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256_bytes(raw.encode("utf-8"))


def compute_rubric_sha256(rubric: ScreeningRubric) -> str:
    """Canonical SHA-256 over the rubric content (excluding ``created_at``)."""
    return canonical_packet_digest(rubric, exclude_fields={"created_at"})


def compute_screening_packet_sha256(packet: ScreeningPacket) -> str:
    """Canonical SHA-256 over every immutable packet field (excluding ``batch_sha256``)."""
    return canonical_packet_digest(packet, exclude_fields=_SCREENING_DIGEST_EXCLUDE)


def load_rubric(ws: Workspace) -> ScreeningRubric | None:
    """Load the active screening rubric, or ``None`` when absent."""
    path = screening_rubric_path(ws)
    if not path.is_file():
        return None
    return ScreeningRubric.model_validate(read_json(path))


def load_screening_records(ws: Workspace) -> list[ScreeningRecord]:
    """Load and validate every ledger line in ``sources/screening.jsonl``."""
    return [ScreeningRecord.model_validate(row) for row in read_jsonl(screening_ledger_path(ws))]


def load_search_log(ws: Workspace) -> list[SearchLogEntry]:
    """Load and validate every entry in ``sources/search_log.jsonl``."""
    return [SearchLogEntry.model_validate(row) for row in read_jsonl(search_log_path(ws))]


def make_screening_batch_id(stage: str, source_ids: Iterable[str]) -> str:
    """Deterministic batch id shared by both slots for the same item set."""
    abbr = STAGE_ABBREVIATIONS.get(stage)
    if abbr is None:
        raise ScreeningError(f"Unknown screening stage {stage!r}.", code="INVALID_STAGE")
    digest = hashlib.sha256(
        (stage + "\n" + "\n".join(sorted(source_ids))).encode("utf-8")
    ).hexdigest()
    return f"scr-{abbr}-{digest[:12]}"


def _record_id(prefix: str) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    return f"scrrec-{prefix}-{stamp}-{secrets.token_hex(4)}"


# ---------------------------------------------------------------------------
# Ledger state derivation
# ---------------------------------------------------------------------------


@dataclass
class SourceScreeningState:
    """Derived per-``(stage, source_id)`` screening state (never shown to screeners)."""

    stage: str
    source_id: str
    votes: dict[str, ScreeningRecord] = field(default_factory=dict)
    resolution: ScreeningRecord | None = None

    @property
    def status(self) -> str:
        if self.resolution is not None:
            return (
                STATUS_RESOLVED_INCLUDE
                if self.resolution.decision == "include"
                else STATUS_RESOLVED_EXCLUDE
            )
        if len(self.votes) < 2:
            return STATUS_PENDING_SECOND_SLOT
        a, b = self.votes["a"].decision, self.votes["b"].decision
        if a == b == "include":
            return STATUS_AGREED_INCLUDE
        if a == b == "exclude":
            return STATUS_AGREED_EXCLUDE
        return STATUS_CONFLICT_PENDING

    @property
    def final_decision(self) -> str | None:
        status = self.status
        if status in (STATUS_AGREED_INCLUDE, STATUS_RESOLVED_INCLUDE):
            return "include"
        if status in (STATUS_AGREED_EXCLUDE, STATUS_RESOLVED_EXCLUDE):
            return "exclude"
        return None

    @property
    def final_reason(self) -> str | None:
        if self.resolution is not None:
            return self.resolution.exclusion_reason
        if self.status == STATUS_AGREED_EXCLUDE:
            # Slot B applies the rubric strictly: its reason is canonical when both differ.
            return self.votes["b"].exclusion_reason or self.votes["a"].exclusion_reason
        return None

    @property
    def was_agreed_before_resolution(self) -> bool:
        if len(self.votes) < 2:
            return False
        a, b = self.votes["a"].decision, self.votes["b"].decision
        return a == b and a in ("include", "exclude")


def screening_states(
    records: Sequence[ScreeningRecord],
) -> dict[tuple[str, str], SourceScreeningState]:
    """Fold the append-only ledger into per-``(stage, source_id)`` states."""
    states: dict[tuple[str, str], SourceScreeningState] = {}
    for rec in records:
        key = (rec.stage, rec.source_id)
        st = states.setdefault(key, SourceScreeningState(stage=rec.stage, source_id=rec.source_id))
        if rec.record_type == "vote" and rec.slot is not None:
            st.votes[rec.slot] = rec
        elif rec.record_type == "resolution":
            st.resolution = rec
    return states


def _auto_advance_enabled(ws: Workspace, override: bool | None) -> bool:
    if override:
        return True
    try:
        rubric = load_rubric(ws)
    except (ValidationError, ValueError):
        return False
    return bool(rubric and rubric.auto_advance_uncertain_title_abstract)


def title_abstract_advanced_ids(
    states: Mapping[tuple[str, str], SourceScreeningState],
    *,
    auto_advance_uncertain: bool,
) -> list[str]:
    """Source IDs that advance to full-text screening (final include or auto-advanced)."""
    out: list[str] = []
    for (stage, sid), st in sorted(states.items()):
        if stage != "title_abstract":
            continue
        if st.final_decision == "include" or (
            auto_advance_uncertain and st.status == STATUS_CONFLICT_PENDING
        ):
            out.append(sid)
    return out


def summarize_screening(
    ws: Workspace, *, auto_advance_uncertain: bool | None = None
) -> dict[str, Any]:
    """Aggregate ledger status per stage (used by CG5 validators and PRISMA flow export)."""
    path = screening_ledger_path(ws)
    records = load_screening_records(ws)
    states = screening_states(records)
    auto_adv = _auto_advance_enabled(ws, auto_advance_uncertain)
    stages: dict[str, Any] = {}
    for stage in SCREENING_STAGES:
        counter: Counter[str] = Counter()
        conflicts: list[str] = []
        for (st_stage, sid), st in sorted(states.items()):
            if st_stage != stage:
                continue
            status = st.status
            counter[status] += 1
            if status == STATUS_CONFLICT_PENDING:
                conflicts.append(sid)
        stages[stage] = {
            "sources_with_votes": sum(counter.values()),
            "status_counts": dict(sorted(counter.items())),
            "conflicts_pending": len(conflicts),
            "conflicts_pending_ids": conflicts,
            "pending_second_slot": counter.get(STATUS_PENDING_SECOND_SLOT, 0),
        }
    return {
        "ledger_present": path.is_file(),
        "records": len(records),
        "auto_advance_uncertain": auto_adv,
        "stages": stages,
    }


# ---------------------------------------------------------------------------
# Catalog lifecycle sync
# ---------------------------------------------------------------------------


def _is_source_blocked(rec: SourceRecord, *, stage: str = "full_text") -> bool:
    if (
        rec.lifecycle_status in _BLOCKED_LIFECYCLES
        or rec.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
    ):
        return True
    if rec.evidence_tier in _BLOCKED_TIERS:
        return not (stage == "title_abstract" and rec.lifecycle_status == "candidate")
    return False


def _effective_lifecycle_decision_with_stage(
    states: Mapping[tuple[str, str], SourceScreeningState],
    source_id: str,
) -> tuple[str, str] | None:
    """Return ``(stage, decision)`` by stage precedence (full_text > title_abstract)."""
    ft = states.get(("full_text", source_id))
    if ft is not None and ft.final_decision is not None:
        return ("full_text", ft.final_decision)
    ta = states.get(("title_abstract", source_id))
    if ta is not None and ta.final_decision is not None:
        return ("title_abstract", ta.final_decision)
    return None


def _append_screening_records_atomic(ledger: Path, new_records: Sequence[ScreeningRecord]) -> None:
    """Commit all records in one atomic buffer write (caller must hold workspace_file_lock)."""
    if not new_records:
        return
    buf = "".join(
        json.dumps(
            rec.model_dump(mode="json", by_alias=True),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n"
        for rec in new_records
    )
    existing = read_text_utf8(ledger) if ledger.is_file() else ""
    if existing and not existing.endswith("\n"):
        existing += "\n"
    write_text_utf8(ledger, existing + buf, atomic=True)


def _sync_catalog_lifecycle(
    ws: Workspace,
    decisions: Mapping[str, str],
    *,
    stages: Mapping[str, str] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    if not decisions:
        return [], []
    with workspace_file_lock(ws.catalog_path):
        catalog = ws.load_catalog()
        updated: list[str] = []
        skipped: list[dict[str, Any]] = []
        changed = False
        for sid, decision in sorted(decisions.items()):
            rec = catalog.get_by_id(sid)
            if rec is None:
                skipped.append(
                    {
                        "code": "SCREENED_SOURCE_NOT_IN_CATALOG",
                        "message": f"Screened source '{sid}' is no longer present in the catalog.",
                        "source_id": sid,
                    }
                )
                continue
            eff_stage = stages.get(sid, "full_text") if stages is not None else "full_text"
            if _is_source_blocked(rec, stage=eff_stage):
                skipped.append(
                    {
                        "code": "LIFECYCLE_SYNC_SKIPPED",
                        "message": (
                            f"Source '{sid}' is blocked ({rec.lifecycle_status} / "
                            f"{rec.evidence_tier.value}); screening decision '{decision}' cannot "
                            "override it."
                        ),
                        "source_id": sid,
                    }
                )
                continue
            target = "screened_in" if decision == "include" else "screened_out"
            allowed = _SCREEN_IN_OVERRIDABLE if decision == "include" else _SCREEN_OUT_OVERRIDABLE
            if rec.lifecycle_status == target:
                continue
            if rec.lifecycle_status not in allowed:
                skipped.append(
                    {
                        "code": "LIFECYCLE_SYNC_SKIPPED",
                        "message": (
                            f"Source '{sid}' keeps lifecycle_status '{rec.lifecycle_status}' "
                            f"(screening decision '{decision}' cannot override it)."
                        ),
                        "source_id": sid,
                    }
                )
                continue
            rec.lifecycle_status = target  # type: ignore[assignment]
            catalog.upsert(rec)
            updated.append(sid)
            changed = True
        if changed:
            ws.save_catalog(catalog)
    return updated, skipped


# ---------------------------------------------------------------------------
# init-rubric
# ---------------------------------------------------------------------------


def init_rubric(ws: Workspace, payload: ScreeningRubric | Mapping[str, Any]) -> dict[str, Any]:
    """Validate and persist ``sources/screening_rubric.json`` (+ provenance)."""
    rubric = (
        payload if isinstance(payload, ScreeningRubric) else ScreeningRubric.model_validate(payload)
    )
    path = screening_rubric_path(ws)
    previous = None
    if path.is_file():
        try:
            previous = load_rubric(ws)
        except (ValidationError, ValueError):
            previous = None
    write_json(path, rubric)
    digest = compute_rubric_sha256(rubric)
    prov = record_event(
        ws,
        activity_type="screening_review",
        tool_name="ri screen init-rubric",
        agent_kind="human",
        agent_id="screening-rubric-author",
        output_sha256=digest,
        llm_involved=False,
        disclosure_category="none",
        human_verified=True,
        summary_note=redact_secrets(
            f"Screening rubric {rubric.rubric_id} v{rubric.rubric_version} "
            f"({rubric.framework}, {len(rubric.criteria)} criteria) initialized."
        )[:500],
    )
    return {
        "rubric_id": rubric.rubric_id,
        "rubric_version": rubric.rubric_version,
        "rubric_sha256": digest,
        "framework": rubric.framework,
        "criteria_count": len(rubric.criteria),
        "rubric_path": str(path),
        "replaced_previous": previous is not None,
        "provenance_event_id": prov.prov_id,
    }


# ---------------------------------------------------------------------------
# prepare
# ---------------------------------------------------------------------------


_FULLTEXT_EXCERPT_MAX_CHARS = 1200
_FULLTEXT_SECTION_KEYWORDS: tuple[str, ...] = (
    "method",
    "methodology",
    "materials",
    "participant",
    "sample",
    "design",
    "procedure",
    "result",
    "finding",
    "analysis",
    "yontem",
    "yöntem",
    "metodoloji",
    "katilimci",
    "katılımcı",
    "orneklem",
    "örneklem",
    "bulgu",
    "sonuc",
    "sonuç",
)


def _extract_fulltext_screening_excerpt(ws: Workspace, source_id: str) -> str | None:
    """Read a compact Methods/Results excerpt (<=1200 chars) from ``.research/tmp/*.doc.json``."""
    tmp_dir = ws.research_dir / "tmp"
    try:
        doc_path = resolve_safe_path(tmp_dir, f"{source_id}.doc.json")
    except ValueError:
        return None
    if not doc_path.is_file():
        return None
    try:
        raw = read_json(doc_path)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None

    parts: list[str] = []
    sections = raw.get("sections")
    if isinstance(sections, list):
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            title = str(sec.get("title") or "").strip()
            body = str(sec.get("text") or "").strip()
            if not body:
                continue
            low = title.casefold()
            if any(kw in low for kw in _FULLTEXT_SECTION_KEYWORDS):
                header = f"[{title}] " if title else ""
                parts.append(f"{header}{' '.join(body.split())}")

    combined = " ".join(parts).strip()
    if not combined:
        full_text = str(raw.get("full_text") or "").strip()
        combined = " ".join(full_text.split())
    if not combined:
        return None
    return combined[:_FULLTEXT_EXCERPT_MAX_CHARS]


def _packet_item(
    rec: SourceRecord,
    *,
    ws: Workspace | None = None,
    stage: str = "title_abstract",
) -> ScreeningPacketItem:
    year: int | None = None
    if rec.csl.issued and rec.csl.issued.date_parts and rec.csl.issued.date_parts[0]:
        first = rec.csl.issued.date_parts[0][0]
        year = int(first) if isinstance(first, int) else None
    ft_excerpt = (
        _extract_fulltext_screening_excerpt(ws, rec.source_id)
        if ws is not None and stage == "full_text"
        else None
    )
    full_text = bool(
        ft_excerpt
        or rec.files.local_pdf_path
        or rec.files.jats_xml_path
        or rec.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN
    )
    abstract_field: str | None = (
        wrap_untrusted_excerpt(rec.csl.abstract) if rec.csl.abstract else None
    )
    if ft_excerpt:
        wrapped_ft = wrap_untrusted_excerpt(ft_excerpt)
        if abstract_field:
            abstract_field = (
                f"{abstract_field}\n\n[Full-Text Methods/Results Excerpt]\n{wrapped_ft}"
            )
        else:
            abstract_field = wrapped_ft
    return ScreeningPacketItem(
        source_id=rec.source_id,
        citekey=rec.citekey,
        title=wrap_untrusted_excerpt(rec.csl.title),
        abstract=abstract_field,
        year=year,
        venue=rec.csl.container_title,
        doi=rec.identifiers.doi or rec.csl.DOI,
        evidence_tier=rec.evidence_tier.value,
        full_text_available=full_text,
    )


_CALIBRATION_LEDGER_FILENAME = "calibration_samples.json"


def screening_calibration_path(ws: Workspace) -> Path:
    """Return the git-ignored calibration sample metadata file under ``.research/screening/``."""
    return screening_packets_dir(ws) / _CALIBRATION_LEDGER_FILENAME


def _deterministic_random_permutation(
    pool_ids: Sequence[str],
    *,
    workspace_id: str,
    stage: str,
    seed: int | None = None,
) -> tuple[list[str], str]:
    """Return a platform-independent, slot-invariant uniform permutation of ``pool_ids``."""
    seed_val = 0 if seed is None else int(seed)
    seed_tag = f"{workspace_id}:{stage}:calibration:{seed_val}"
    seed_fp = hashlib.sha256(seed_tag.encode("utf-8")).hexdigest()[:16]
    keyed = [
        (hashlib.sha256(f"{seed_tag}:{sid}".encode()).hexdigest(), sid)
        for sid in sorted(dict.fromkeys(pool_ids))
    ]
    keyed.sort(key=lambda pair: (pair[0], pair[1]))
    return [sid for _, sid in keyed], seed_fp


def _record_calibration_sample(
    ws: Workspace,
    *,
    stage: str,
    batch_id: str,
    entry: Mapping[str, Any],
) -> None:
    """Idempotently persist random calibration sample metadata (lock-protected)."""
    cal_path = screening_calibration_path(ws)
    cal_path.parent.mkdir(parents=True, exist_ok=True)
    with workspace_file_lock(cal_path):
        data: dict[str, Any] = {}
        if cal_path.is_file():
            try:
                loaded = read_json(cal_path)
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
        stage_map = data.get(stage)
        if not isinstance(stage_map, dict):
            stage_map = {}
            data[stage] = stage_map
        stage_map[batch_id] = dict(entry)
        write_json(cal_path, data)


def _load_calibration_samples(ws: Workspace, stage: str) -> dict[str, float]:
    """Return ``source_id -> inclusion_probability`` for recorded calibration batches."""
    cal_path = screening_calibration_path(ws)
    if not cal_path.is_file():
        return {}
    try:
        with workspace_file_lock(cal_path):
            loaded = read_json(cal_path)
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, Mapping):
        return {}
    stage_map = loaded.get(stage)
    if not isinstance(stage_map, Mapping):
        return {}
    pi_by_sid: dict[str, float] = {}
    for entry in stage_map.values():
        if not isinstance(entry, Mapping):
            continue
        raw_pi = entry.get("inclusion_probability")
        raw_sids = entry.get("source_ids")
        if (
            isinstance(raw_pi, (int, float))
            and not isinstance(raw_pi, bool)
            and math.isfinite(float(raw_pi))
            and 0.0 < float(raw_pi) <= 1.0
            and isinstance(raw_sids, list)
        ):
            pi_f = float(raw_pi)
            for sid in raw_sids:
                if isinstance(sid, str) and sid.strip():
                    pi_by_sid[sid.strip()] = pi_f
    return pi_by_sid


def prepare_screening(
    ws: Workspace,
    *,
    stage: str,
    slot: str,
    batch_size: int | None = None,
    auto_advance_uncertain: bool = False,
    prioritize: bool = False,
    ranker: str = "auto",
    random_sample: int | None = None,
    random_seed: int | None = None,
) -> dict[str, Any]:
    """Write an isolated, vote-free packet for one slot under ``.research/screening/``.

    When ``prioritize=True``, unscreened candidates are ranked by the deterministic bilingual
    active-learning engine trained **strictly on consensus-finalized decisions**
    (``final_decision in ("include", "exclude")``) over the full non-blocked stage pool.
    Pending single-slot votes and unresolved conflicts never enter training, ensuring Slot A
    and Slot B receive identical prioritized batches in identical order with 0% leakage.

    When ``random_sample=K`` is supplied, draws ``min(K, eligible)`` candidates uniformly at
    random using a slot-invariant SHA-256 permutation (preserving exact Slot A<->B parity) and
    records exact inclusion probabilities ``pi = k / N_eligible`` for unbiased prevalence
    estimation in :func:`screening_stats`.
    """
    if stage not in SCREENING_STAGES:
        raise ScreeningError(f"Unknown screening stage {stage!r}.", code="INVALID_STAGE")
    if slot not in SLOT_INSTRUCTIONS:
        raise ScreeningError(f"Unknown screener slot {slot!r}.", code="INVALID_SLOT")
    if batch_size is not None and batch_size <= 0:
        raise ScreeningError("batch_size must be a positive integer.", code="INVALID_BATCH_SIZE")
    if random_sample is not None and (isinstance(random_sample, bool) or random_sample <= 0):
        raise ScreeningError(
            "random_sample must be a positive integer.", code="INVALID_RANDOM_SAMPLE"
        )
    if ranker not in _VALID_RANKERS:
        raise ScreeningError(
            f"Unknown screening ranker {ranker!r}; expected one of {', '.join(_VALID_RANKERS)}.",
            code="INVALID_RANKER",
        )

    rubric = load_rubric(ws)
    if rubric is None:
        raise ScreeningError(
            "No screening rubric found (sources/screening_rubric.json).",
            code="SCREENING_RUBRIC_MISSING",
            details={"remediation": "Run 'ri screen init-rubric --input rubric.json' first."},
        )
    config = ws.load_config()
    catalog = ws.load_catalog()
    states = screening_states(load_screening_records(ws))

    already_voted = {
        sid for (st_stage, sid), st in states.items() if st_stage == stage and slot in st.votes
    }
    blocked_ids = {
        rec.source_id for rec in catalog.sources if _is_source_blocked(rec, stage=stage)
    }
    if stage == "title_abstract":
        pool = [rec.source_id for rec in catalog.sources if rec.source_id not in blocked_ids]
    else:
        auto_adv = auto_advance_uncertain or rubric.auto_advance_uncertain_title_abstract
        pool = [
            sid
            for sid in title_abstract_advanced_ids(states, auto_advance_uncertain=auto_adv)
            if sid not in blocked_ids
        ]

    unique_pool = list(dict.fromkeys(pool))
    unvoted_candidates = sorted(sid for sid in unique_pool if sid not in already_voted)
    if not unvoted_candidates:
        raise ScreeningError(
            f"No sources awaiting slot '{slot}' screening at stage '{stage}'.",
            code="NO_SCREENING_CANDIDATES",
            details={"stage": stage, "slot": slot},
        )

    random_sample_meta: dict[str, Any] | None = None
    rand_selected: list[str] = []
    if random_sample is not None:
        perm, seed_fp = _deterministic_random_permutation(
            unique_pool,
            workspace_id=config.workspace_id,
            stage=stage,
            seed=random_seed,
        )
        unvoted_set_for_rand = set(unvoted_candidates)
        cap = batch_size if batch_size is not None else len(unvoted_candidates)
        k_draw = min(random_sample, cap, len(unvoted_candidates))
        rand_selected = [sid for sid in perm if sid in unvoted_set_for_rand][:k_draw]
        inclusion_prob = len(rand_selected) / len(unvoted_candidates)
        random_sample_meta = {
            "enabled": True,
            "requested_k": random_sample,
            "drawn_k": len(rand_selected),
            "eligible_pool_size": len(unvoted_candidates),
            "inclusion_probability": round(inclusion_prob, 8),
            "source_ids": list(rand_selected),
            "seed_fingerprint": seed_fp,
        }

    prioritization_meta: dict[str, Any] | None = None
    if prioritize:
        from research_intel.audit.priority_screening import (
            WeightedDocument,
            rank_screening_candidates,
        )

        # Build TF-IDF documents over the full non-blocked stage pool (slot-invariant).
        pool_docs: list[WeightedDocument] = []
        missing_in_candidates: list[str] = []
        unvoted_set = set(unvoted_candidates)
        for sid in sorted(unique_pool):
            rec = catalog.get_by_id(sid)
            if rec is None:
                if sid in unvoted_set:
                    missing_in_candidates.append(sid)
                continue
            ft_excerpt = (
                _extract_fulltext_screening_excerpt(ws, sid) or ""
                if stage == "full_text"
                else ""
            )
            pool_docs.append(
                WeightedDocument(
                    source_id=sid,
                    title=rec.csl.title,
                    abstract=rec.csl.abstract or "",
                    venue=rec.csl.container_title or "",
                    fulltext_excerpt=ft_excerpt,
                )
            )
        if missing_in_candidates:
            missing_sid = missing_in_candidates[0]
            raise ScreeningBlockedError(
                f"Screening candidate '{missing_sid}' is missing from sources/catalog.json.",
                code="SOURCE_NOT_IN_CATALOG",
                details={"source_id": missing_sid},
            )

        # CRITICAL SLOT A<->B ISOLATION INVARIANT:
        # Train strictly on consensus-finalized decisions (both slots agreed or human resolved);
        # single-slot pending votes and unresolved conflicts MUST NEVER enter training.
        consensus_labels: dict[str, str] = {}
        for sid in unique_pool:
            st = states.get((stage, sid))
            if st is not None and st.final_decision in ("include", "exclude"):
                consensus_labels[sid] = st.final_decision

        pos_fields: list[tuple[str, float]] = [(rubric.research_question, 2.0)]
        if config.title:
            pos_fields.append((config.title, 1.0))
        neg_fields: list[tuple[str, float]] = []
        for crit in rubric.criteria:
            pos_fields.append((crit.include, 1.5))
            pos_fields.append((crit.element, 0.5))
            if crit.exclude:
                neg_fields.append((crit.exclude, 1.0))

        ranking = rank_screening_candidates(
            pool_documents=pool_docs,
            candidate_ids=unvoted_candidates,
            consensus_labels=consensus_labels,
            rubric_positive_fields=pos_fields,
            rubric_negative_fields=neg_fields,
            ranker=ranker,
        )
        if rand_selected:
            rand_set = set(rand_selected)
            eff_total = batch_size if batch_size is not None else len(unvoted_candidates)
            prio_slots = max(0, eff_total - len(rand_selected))
            prio_ranked = [e for e in ranking.ranked if e.source_id not in rand_set][:prio_slots]
            rand_ranked = [e for e in ranking.ranked if e.source_id in rand_set]
            rank_by_id = {e.source_id: e for e in rand_ranked}
            selected_ranked = [
                *prio_ranked,
                *(rank_by_id[sid] for sid in rand_selected if sid in rank_by_id),
            ]
            candidates = [entry.source_id for entry in prio_ranked] + list(rand_selected)
        else:
            selected_ranked = (
                ranking.ranked[:batch_size] if batch_size is not None else ranking.ranked
            )
            candidates = [entry.source_id for entry in selected_ranked]
        prioritization_meta = {
            "enabled": True,
            "requested_ranker": ranking.requested_ranker,
            "effective_ranker": ranking.effective_ranker,
            "phase": ranking.phase,
            "fallback_reason": ranking.fallback_reason,
            "leak_free_consensus_only": True,
            "training_counts": {
                "final_included": ranking.n_train_included,
                "final_excluded": ranking.n_train_excluded,
                "total_finalized": ranking.n_train_total,
            },
            "pool_size": ranking.pool_size,
            "unscreened_candidates": len(unvoted_candidates),
            "vocab_size": ranking.vocab_size,
            "scores": {entry.source_id: entry.score for entry in selected_ranked},
        }
    elif rand_selected:
        candidates = list(rand_selected)
    else:
        candidates = (
            unvoted_candidates[:batch_size] if batch_size is not None else unvoted_candidates
        )

    items: list[ScreeningPacketItem] = []
    for sid in candidates:
        rec = catalog.get_by_id(sid)
        if rec is None:
            raise ScreeningBlockedError(
                f"Screening candidate '{sid}' is missing from sources/catalog.json.",
                code="SOURCE_NOT_IN_CATALOG",
                details={"source_id": sid},
            )
        items.append(_packet_item(rec, ws=ws, stage=stage))

    batch_id = make_screening_batch_id(stage, candidates)
    packet = ScreeningPacket(
        batch_id=batch_id,
        slot=slot,  # type: ignore[arg-type]
        stage=stage,  # type: ignore[arg-type]
        workspace_id=config.workspace_id,
        rubric_id=rubric.rubric_id,
        rubric_version=rubric.rubric_version,
        rubric_sha256=compute_rubric_sha256(rubric),
        criteria=list(rubric.criteria),
        allowed_exclusion_reasons=list(rubric.allowed_exclusion_reasons),
        slot_instructions=SLOT_INSTRUCTIONS[slot],
        items=items,
    )
    packet_path, digest, _sealed = seal_and_write_packet(
        screening_packets_dir(ws),
        batch_id,
        packet,
        digest_field="batch_sha256",
        filename=f"{batch_id}-{slot}.json",
        exclude_fields=_SCREENING_DIGEST_EXCLUDE,
    )
    if random_sample_meta is not None:
        _record_calibration_sample(
            ws,
            stage=stage,
            batch_id=batch_id,
            entry={
                **random_sample_meta,
                "batch_id": batch_id,
                "stage": stage,
                "created_at": utc_now_iso(),
            },
        )
    out: dict[str, Any] = {
        "batch_id": batch_id,
        "batch_sha256": digest,
        "slot": slot,
        "stage": stage,
        "packet_path": str(packet_path),
        "item_count": len(items),
        "source_ids": candidates,
        "rubric_id": rubric.rubric_id,
        "rubric_version": rubric.rubric_version,
        "prioritized": prioritize,
    }
    if prioritization_meta is not None:
        out["prioritization"] = prioritization_meta
    if random_sample_meta is not None:
        out["random_sample"] = random_sample_meta
    return out


# ---------------------------------------------------------------------------
# record
# ---------------------------------------------------------------------------


def _load_verified_packet(ws: Workspace, batch_id: str, slot: str) -> tuple[ScreeningPacket, str]:
    try:
        _packet_path, raw_packet, expected = load_and_verify_packet(
            screening_packets_dir(ws),
            batch_id,
            digest_field="batch_sha256",
            filename=f"{batch_id}-{slot}.json",
            exclude_fields=_SCREENING_DIGEST_EXCLUDE,
        )
    except ReviewPacketError as exc:
        raise ScreeningBlockedError(
            f"Prepared screening packet not found for batch '{batch_id}' slot '{slot}'.",
            code="SCREENING_BATCH_NOT_FOUND",
            details={"batch_id": batch_id, "slot": slot},
        ) from exc
    except ReviewPacketBlockedError as exc:
        raise ScreeningBlockedError(
            str(exc),
            code=exc.code,
            details={"batch_id": batch_id, "slot": slot},
        ) from exc
    try:
        packet = ScreeningPacket.model_validate(raw_packet)
    except Exception as exc:  # noqa: BLE001
        raise ScreeningBlockedError(
            f"Stored screening packet '{batch_id}-{slot}' is corrupt or tampered: {exc}",
            code="PACKET_CORRUPT",
            details={"batch_id": batch_id, "slot": slot},
        ) from exc
    if packet.batch_id != batch_id or packet.slot != slot:
        raise ScreeningBlockedError(
            "Screening packet identity does not match its file name.",
            code="PACKET_IDENTITY_MISMATCH",
            details={"batch_id": batch_id, "slot": slot},
        )
    return packet, expected


def record_screening(
    ws: Workspace,
    payload: ScreeningVotePayload | Mapping[str, Any],
) -> dict[str, Any]:
    """Validate an isolated slot commit, enforce independence locks, and append votes."""
    vote_payload = (
        payload
        if isinstance(payload, ScreeningVotePayload)
        else ScreeningVotePayload.model_validate(payload)
    )
    packet, expected_sha = _load_verified_packet(ws, vote_payload.batch_id, vote_payload.slot)

    config = ws.load_config()
    if packet.workspace_id != config.workspace_id:
        raise ScreeningBlockedError(
            f"Packet workspace_id '{packet.workspace_id}' does not match active workspace.",
            code="WORKSPACE_MISMATCH",
        )
    if not hmac.compare_digest(vote_payload.batch_sha256, expected_sha):
        raise ScreeningBlockedError(
            f"Screening payload batch_sha256 mismatch for '{vote_payload.batch_id}': packet may "
            "be stale, tampered, or prompt-injected.",
            code="BATCH_SHA256_MISMATCH",
            details={
                "batch_id": vote_payload.batch_id,
                "expected_sha256": expected_sha,
                "received_sha256": vote_payload.batch_sha256,
            },
        )

    rubric = load_rubric(ws)
    if rubric is None:
        raise ScreeningError(
            "No screening rubric found (sources/screening_rubric.json).",
            code="SCREENING_RUBRIC_MISSING",
        )
    if not hmac.compare_digest(compute_rubric_sha256(rubric), packet.rubric_sha256):
        raise ScreeningBlockedError(
            "The active screening rubric changed after this packet was prepared.",
            code="RUBRIC_CHANGED_SINCE_PREPARE",
            details={"batch_id": packet.batch_id},
        )

    ledger = screening_ledger_path(ws)
    expected_ids = [item.source_id for item in packet.items]
    expected_set = set(expected_ids)
    votes_by_id: dict[str, Any] = {}
    for vote in vote_payload.votes:
        if vote.source_id in votes_by_id:
            raise ScreeningBlockedError(
                f"Duplicate vote for '{vote.source_id}' in screening payload.",
                code="DUPLICATE_VOTE",
            )
        if vote.source_id not in expected_set:
            raise ScreeningBlockedError(
                f"Unexpected source_id '{vote.source_id}' not present in batch "
                f"'{packet.batch_id}'.",
                code="UNEXPECTED_VOTE",
            )
        if vote.exclusion_reason is not None and (
            vote.exclusion_reason not in rubric.allowed_exclusion_reasons
        ):
            raise ScreeningError(
                f"Exclusion reason '{vote.exclusion_reason}' is not allowed by rubric "
                f"'{rubric.rubric_id}'.",
                code="EXCLUSION_REASON_NOT_ALLOWED",
                details={"source_id": vote.source_id},
            )
        votes_by_id[vote.source_id] = vote
    missing = sorted(expected_set - set(votes_by_id))
    if missing:
        raise ScreeningBlockedError(
            f"Incomplete screening batch '{packet.batch_id}': missing vote(s) for {missing}.",
            code="INCOMPLETE_SCREENING_BATCH",
            details={"missing_source_ids": missing},
        )

    other_slot = "b" if packet.slot == "a" else "a"
    with workspace_file_lock(ledger):
        records = load_screening_records(ws)
        for rec in records:
            if rec.record_type != "vote":
                continue
            if rec.batch_id == packet.batch_id and rec.slot == packet.slot:
                raise ScreeningBlockedError(
                    f"Slot '{packet.slot}' already committed batch '{packet.batch_id}'.",
                    code="SLOT_ALREADY_COMMITTED",
                    details={"batch_id": packet.batch_id, "slot": packet.slot},
                )
            if (
                rec.batch_id == packet.batch_id
                and rec.slot == other_slot
                and rec.actor_id == vote_payload.screener_id
            ):
                raise ScreeningBlockedError(
                    f"Screener '{vote_payload.screener_id}' already committed slot '{other_slot}' "
                    f"for batch '{packet.batch_id}'; dual screening requires two independent "
                    "screeners.",
                    code="SCREENER_SLOT_COLLISION",
                    details={"batch_id": packet.batch_id, "screener_id": vote_payload.screener_id},
                )

        states = screening_states(records)
        for sid in expected_ids:
            st = states.get((packet.stage, sid))
            if st is None:
                continue
            if packet.slot in st.votes:
                raise ScreeningBlockedError(
                    f"Slot '{packet.slot}' already voted on '{sid}' at stage '{packet.stage}'.",
                    code="SLOT_ALREADY_COMMITTED",
                    details={"source_id": sid, "slot": packet.slot},
                )
            other = st.votes.get(other_slot)
            if other is not None and other.actor_id == vote_payload.screener_id:
                raise ScreeningBlockedError(
                    f"Screener '{vote_payload.screener_id}' already screened '{sid}' in slot "
                    f"'{other_slot}'; the same screener cannot occupy both slots.",
                    code="SCREENER_SLOT_COLLISION",
                    details={"source_id": sid, "screener_id": vote_payload.screener_id},
                )

        now = utc_now_iso()
        new_records: list[ScreeningRecord] = []
        for sid in expected_ids:
            vote = votes_by_id[sid]
            new_records.append(
                ScreeningRecord(
                    record_id=_record_id("vote"),
                    record_type="vote",
                    stage=packet.stage,
                    source_id=sid,
                    batch_id=packet.batch_id,
                    batch_sha256=expected_sha,
                    slot=packet.slot,
                    actor_id=vote_payload.screener_id,
                    actor_kind=vote_payload.screener_kind,
                    model_id=vote_payload.model_id,
                    decision=vote.decision,
                    exclusion_reason=vote.exclusion_reason,
                    confidence=vote.confidence,
                    rationale=redact_secrets(vote.rationale)[:1000] if vote.rationale else None,
                    recorded_at=now,
                )
            )
        _append_screening_records_atomic(ledger, new_records)

    post_states = screening_states([*records, *new_records])
    decision_counts: Counter[str] = Counter(v.decision for v in votes_by_id.values())
    status_counts: Counter[str] = Counter()
    lifecycle_decisions: dict[str, str] = {}
    lifecycle_stages: dict[str, str] = {}
    for sid in expected_ids:
        st = post_states[(packet.stage, sid)]
        status_counts[st.status] += 1
        resolved = _effective_lifecycle_decision_with_stage(post_states, sid)
        if resolved is not None:
            lifecycle_stages[sid], lifecycle_decisions[sid] = resolved
    updated, skipped = _sync_catalog_lifecycle(ws, lifecycle_decisions, stages=lifecycle_stages)

    is_llm = vote_payload.screener_kind == "llm_model"
    prov = record_event(
        ws,
        activity_type="screening_review",
        tool_name="ri screen record",
        agent_kind="llm_model" if is_llm else "human",
        agent_id=f"screener-slot-{packet.slot}",
        host_platform=vote_payload.host_platform or "cli_local",
        model_id=vote_payload.model_id if is_llm else None,
        used_entity_ids=list(expected_ids),
        generated_entity_ids=[r.record_id for r in new_records],
        input_sha256=expected_sha,
        output_sha256=_canonical_sha256([r.model_dump(mode="json") for r in new_records]),
        llm_involved=is_llm,
        disclosure_category="literature_search_assist" if is_llm else "none",
        human_verified=not is_llm,
        summary_note=redact_secrets(
            f"Recorded {packet.stage} slot {packet.slot} votes for {packet.batch_id}: "
            + ", ".join(f"{k}={v}" for k, v in sorted(decision_counts.items()))
        )[:500],
    )
    return {
        "ok": True,
        "exit_code": ExitCode.OK,
        "batch_id": packet.batch_id,
        "batch_sha256": expected_sha,
        "stage": packet.stage,
        "slot": packet.slot,
        "screener_kind": vote_payload.screener_kind,
        "votes_recorded": len(new_records),
        "decision_counts": dict(sorted(decision_counts.items())),
        "status_counts": dict(sorted(status_counts.items())),
        "conflicts_pending": status_counts.get(STATUS_CONFLICT_PENDING, 0),
        "catalog_updated": updated,
        "warnings": skipped,
        "provenance_event_id": prov.prov_id,
    }


# ---------------------------------------------------------------------------
# resolve (mandatory human tie-break)
# ---------------------------------------------------------------------------


def resolve_screening(
    ws: Workspace,
    payload: ScreeningResolvePayload | Mapping[str, Any],
) -> dict[str, Any]:
    """Record human tie-breaks; AI-only or single-slot tie-breaks fail closed (exit 4)."""
    if isinstance(payload, Mapping):
        raw_items = payload.get("resolutions")
        if isinstance(raw_items, list):
            for item in raw_items:
                if isinstance(item, Mapping) and item.get("resolver_kind", "human") != "human":
                    raise ScreeningBlockedError(
                        "Tie-break resolutions must be made by a human resolver "
                        f"(got resolver_kind={item.get('resolver_kind')!r}); AI-only "
                        "tie-breaks are forbidden by PRISMA 2020, RAISE (2025/2026), and "
                        "the Cochrane/Campbell/JBI/CEE 2025 Joint Position Statement.",
                        code="TIE_BREAK_NOT_HUMAN",
                        details={"source_id": item.get("source_id")},
                    )
        resolve_payload = ScreeningResolvePayload.model_validate(payload)
    else:
        resolve_payload = payload

    rubric = load_rubric(ws)
    ledger = screening_ledger_path(ws)
    seen: set[tuple[str, str]] = set()
    warnings: list[dict[str, Any]] = []
    kinds: Counter[str] = Counter()

    with workspace_file_lock(ledger):
        records = load_screening_records(ws)
        states = screening_states(records)
        for res in resolve_payload.resolutions:
            key = (res.stage, res.source_id)
            if key in seen:
                raise ScreeningBlockedError(
                    f"Duplicate tie-break for '{res.source_id}' at stage '{res.stage}'.",
                    code="DUPLICATE_RESOLUTION",
                )
            seen.add(key)
            st = states.get(key)
            if st is None or len(st.votes) < 2:
                raise ScreeningBlockedError(
                    f"Cannot resolve '{res.source_id}' at stage '{res.stage}': both independent "
                    "slots must commit before a tie-break (single-slot screening fails closed).",
                    code="SINGLE_SLOT_TIE_BREAK",
                    details={"source_id": res.source_id, "stage": res.stage},
                )
            if st.resolution is not None:
                raise ScreeningBlockedError(
                    f"'{res.source_id}' at stage '{res.stage}' was already resolved.",
                    code="ALREADY_RESOLVED",
                    details={"source_id": res.source_id, "stage": res.stage},
                )
            if (
                rubric is not None
                and res.exclusion_reason is not None
                and res.exclusion_reason not in rubric.allowed_exclusion_reasons
            ):
                raise ScreeningError(
                    f"Exclusion reason '{res.exclusion_reason}' is not allowed by the rubric.",
                    code="EXCLUSION_REASON_NOT_ALLOWED",
                    details={"source_id": res.source_id},
                )
            voters = {v.actor_id for v in st.votes.values()}
            if res.resolver_id in voters:
                warnings.append(
                    {
                        "code": "RESOLVER_WAS_SCREENER",
                        "message": (
                            f"Resolver '{res.resolver_id}' also screened '{res.source_id}'; an "
                            "independent third reviewer is recommended."
                        ),
                        "source_id": res.source_id,
                    }
                )
            kinds["verification_sample" if st.was_agreed_before_resolution else "conflict"] += 1

        now = utc_now_iso()
        new_records = [
            ScreeningRecord(
                record_id=_record_id("res"),
                record_type="resolution",
                stage=res.stage,
                source_id=res.source_id,
                actor_id=res.resolver_id,
                actor_kind="human",
                decision=res.final_decision,
                exclusion_reason=res.exclusion_reason,
                rationale=redact_secrets(res.rationale)[:1000],
                recorded_at=now,
            )
            for res in resolve_payload.resolutions
        ]
        _append_screening_records_atomic(ledger, new_records)

    post_states = screening_states([*records, *new_records])
    decisions = {res.source_id: res.final_decision for res in resolve_payload.resolutions}
    lifecycle_decisions: dict[str, str] = {}
    lifecycle_stages: dict[str, str] = {}
    for res in resolve_payload.resolutions:
        resolved = _effective_lifecycle_decision_with_stage(post_states, res.source_id)
        if resolved is not None:
            lifecycle_stages[res.source_id], lifecycle_decisions[res.source_id] = resolved
        if res.stage == "title_abstract":
            ft_st = post_states.get(("full_text", res.source_id))
            if ft_st is not None and ft_st.final_decision is not None and (
                ft_st.final_decision != res.final_decision
            ):
                warnings.append(
                    {
                        "code": "SUPERSEDED_BY_FULL_TEXT_DECISION",
                        "message": (
                            f"Title/abstract resolution '{res.final_decision}' for "
                            f"'{res.source_id}' is superseded by finalized full-text decision "
                            f"'{ft_st.final_decision}'; catalog lifecycle preserved."
                        ),
                        "source_id": res.source_id,
                    }
                )
    updated, skipped = _sync_catalog_lifecycle(ws, lifecycle_decisions, stages=lifecycle_stages)
    warnings.extend(skipped)
    prov = record_event(
        ws,
        activity_type="screening_review",
        tool_name="ri screen resolve",
        agent_kind="human",
        agent_id="screening-tie-breaker",
        used_entity_ids=sorted({res.source_id for res in resolve_payload.resolutions}),
        generated_entity_ids=[r.record_id for r in new_records],
        output_sha256=_canonical_sha256([r.model_dump(mode="json") for r in new_records]),
        llm_involved=False,
        disclosure_category="none",
        human_verified=True,
        summary_note=(
            f"Recorded {len(new_records)} human tie-break(s): "
            + ", ".join(f"{k}={v}" for k, v in sorted(kinds.items()))
        )[:500],
    )
    return {
        "ok": True,
        "exit_code": ExitCode.OK,
        "resolved": len(new_records),
        "resolution_kinds": dict(sorted(kinds.items())),
        "final_decisions": dict(sorted(Counter(decisions.values()).items())),
        "catalog_updated": updated,
        "warnings": warnings,
        "provenance_event_id": prov.prov_id,
    }


# ---------------------------------------------------------------------------
# stats
# ---------------------------------------------------------------------------


def _binary(decision: str) -> str:
    # Conservative screening convention: 'uncertain' counts as include (advances).
    return "exclude" if decision == "exclude" else "include"


def _chronological_finalized_outcomes(
    records: Sequence[ScreeningRecord],
    states: Mapping[tuple[str, str], SourceScreeningState],
    *,
    stage: str,
    allowed_ids: set[str] | None = None,
) -> tuple[list[int], list[str]]:
    """Return chronological consensus outcomes (1=include, 0=exclude) and finalized include IDs."""
    seen_votes: dict[str, dict[str, str]] = {}
    finalized_at: dict[str, int] = {}
    for idx, rec in enumerate(records):
        if rec.stage != stage:
            continue
        sid = rec.source_id
        if allowed_ids is not None and sid not in allowed_ids:
            continue
        st = states.get((stage, sid))
        if st is None or st.final_decision not in ("include", "exclude"):
            continue
        if rec.record_type == "vote" and rec.slot is not None:
            slot_map = seen_votes.setdefault(sid, {})
            slot_map[rec.slot] = rec.decision
            if (
                sid not in finalized_at
                and len(slot_map) == 2
                and slot_map.get("a") == slot_map.get("b")
                and slot_map.get("a") in ("include", "exclude")
            ):
                finalized_at[sid] = idx
        elif rec.record_type == "resolution" and sid not in finalized_at:
            finalized_at[sid] = idx

    ordered_sids = sorted(finalized_at, key=lambda sid: (finalized_at[sid], sid))
    outcomes: list[int] = []
    included_ids: list[str] = []
    for sid in ordered_sids:
        dec = states[(stage, sid)].final_decision
        if dec == "include":
            outcomes.append(1)
            included_ids.append(sid)
        elif dec == "exclude":
            outcomes.append(0)
    return outcomes, included_ids


def screening_stats(
    ws: Workspace,
    *,
    stage: str | None = None,
    target_recall: float = 0.95,
) -> dict[str, Any]:
    """Agreement statistics (kappa, PABAK + PI/BI, Gwet's AC1) & SAFE stopping telemetry."""
    from research_intel.audit.priority_screening import (
        KEY_PAPER_TAGS,
        compute_stopping_telemetry,
    )
    from research_intel.core.stats_primitives import (
        KAPPA_PREVALENCE_PARADOX_WARNING,
        gwet_ac1,
        pabak,
    )

    if stage is not None and stage not in SCREENING_STAGES:
        raise ScreeningError(f"Unknown screening stage {stage!r}.", code="INVALID_STAGE")
    if not math.isfinite(target_recall) or not (0.0 < target_recall < 1.0):
        raise ScreeningError(
            "target_recall must be finite and strictly within (0, 1).",
            code="INVALID_TARGET_RECALL",
        )
    rubric = load_rubric(ws)
    sample_rate = rubric.human_verification_sample_rate if rubric is not None else 0.05
    records = load_screening_records(ws)
    states = screening_states(records)
    catalog = ws.load_catalog()
    auto_adv = _auto_advance_enabled(ws, None)
    stages = [stage] if stage else list(SCREENING_STAGES)

    out_stages: dict[str, Any] = {}
    warnings: list[dict[str, Any]] = []
    for stg in stages:
        stage_states = [st for (s, _sid), st in sorted(states.items()) if s == stg]
        paired = [st for st in stage_states if len(st.votes) == 2]
        status_counts: Counter[str] = Counter(st.status for st in stage_states)
        agreement: dict[str, Any] | None = None
        if paired:
            raw_a = [st.votes["a"].decision for st in paired]
            raw_b = [st.votes["b"].decision for st in paired]
            bin_a = [_binary(d) for d in raw_a]
            bin_b = [_binary(d) for d in raw_b]
            has_uncertain = any(d == "uncertain" for d in raw_a) or any(
                d == "uncertain" for d in raw_b
            )
            uncertain_pairs = sum(
                1 for a, b in zip(raw_a, raw_b, strict=True) if a == "uncertain" or b == "uncertain"
            )
            uncertain_collapsed_pairs = sum(
                1
                for a, b in zip(raw_a, raw_b, strict=True)
                if a != b and _binary(a) == _binary(b)
            )

            pab_bin = pabak(ratings_a=bin_a, ratings_b=bin_b, categories=_AGREEMENT_CATEGORIES)
            ac1_bin = gwet_ac1(ratings_a=bin_a, ratings_b=bin_b, categories=_AGREEMENT_CATEGORIES)
            pab_3 = pabak(
                ratings_a=raw_a, ratings_b=raw_b, categories=_SCREENING_3CLASS_CATEGORIES
            )
            ac1_3 = gwet_ac1(
                ratings_a=raw_a, ratings_b=raw_b, categories=_SCREENING_3CLASS_CATEGORIES
            )

            three_class_agreement = {
                "n_pairs": len(paired),
                "table": pab_3["table"],
                "categories": list(_SCREENING_3CLASS_CATEGORIES),
                "observed_agreement": pab_3["observed_agreement"],
                "cohen_kappa": pab_3["cohen_kappa"],
                "pabak": pab_3["pabak"],
                "gwet_ac1": ac1_3["ac1"],
                "gwet_ac1_se": ac1_3["se"],
                "gwet_ac1_ci95": [ac1_3["ci_low"], ac1_3["ci_high"]],
            }
            binary_advance_agreement = {
                "n_pairs": len(paired),
                "table": pab_bin["table"],
                "categories": list(_AGREEMENT_CATEGORIES),
                "observed_agreement": pab_bin["observed_agreement"],
                "cohen_kappa": pab_bin["cohen_kappa"],
                "pabak": pab_bin["pabak"],
                "prevalence_index": pab_bin["prevalence_index"],
                "bias_index": pab_bin["bias_index"],
                "gwet_ac1": ac1_bin["ac1"],
                "gwet_ac1_se": ac1_bin["se"],
                "gwet_ac1_ci95": [ac1_bin["ci_low"], ac1_bin["ci_high"]],
                "uncertain_pairs": uncertain_pairs,
                "uncertain_collapsed_pairs": uncertain_collapsed_pairs,
            }

            # Use true 3-class metrics as primary whenever 'uncertain' votes appear so
            # (include, uncertain) conflicts are never hidden as perfect agreement (1.0).
            pab_primary = pab_3 if has_uncertain else pab_bin
            ac1_primary = ac1_3 if has_uncertain else ac1_bin
            primary_cats = (
                list(_SCREENING_3CLASS_CATEGORIES)
                if has_uncertain
                else list(_AGREEMENT_CATEGORIES)
            )
            agreement = {
                "n_pairs": len(paired),
                "table": pab_primary["table"],
                "categories": primary_cats,
                "observed_agreement": pab_primary["observed_agreement"],
                "cohen_kappa": pab_primary["cohen_kappa"],
                "pabak": pab_primary["pabak"],
                "prevalence_index": pab_primary["prevalence_index"],
                "bias_index": pab_primary["bias_index"],
                "gwet_ac1": ac1_primary["ac1"],
                "gwet_ac1_se": ac1_primary["se"],
                "gwet_ac1_ci95": [ac1_primary["ci_low"], ac1_primary["ci_high"]],
                "uncertain_collapsed_pairs": uncertain_collapsed_pairs,
                "three_class_agreement": three_class_agreement,
                "binary_advance_agreement": binary_advance_agreement,
            }
            for w in ac1_primary["warnings"]:
                warnings.append({**w, "stage": stg})
            has_paradox = any(
                w.get("code") == KAPPA_PREVALENCE_PARADOX_WARNING and w.get("stage") == stg
                for w in warnings
            )
            pi_val = pab_bin["prevalence_index"]
            po_val = pab_primary["observed_agreement"]
            kappa_val = pab_primary["cohen_kappa"]
            ac1_val = ac1_primary["ac1"]
            # Require actual kappa deflation (or undefined 0/0 kappa); never flag kappa == 1.000.
            kappa_deflated = (
                kappa_val is None
                or (po_val - kappa_val) >= 0.25
                or (ac1_val - kappa_val) >= 0.25
            )
            if not has_paradox and kappa_deflated and (
                (pi_val is not None and abs(pi_val) >= 0.75)
                or (po_val >= 0.75 and (kappa_val is None or (ac1_val - kappa_val) >= 0.30))
            ):
                kappa_txt = "undefined" if kappa_val is None else f"{kappa_val:.3f}"
                pi_txt = "" if pi_val is None else f", prevalence index PI = {pi_val:.3f}"
                warnings.append(
                    {
                        "code": KAPPA_PREVALENCE_PARADOX_WARNING,
                        "message": (
                            f"High observed agreement (p_o = {po_val:.3f}) or skewed prevalence "
                            f"collides with low Cohen's kappa ({kappa_txt}){pi_txt}: report "
                            f"Gwet's AC1 = {ac1_val:.3f} and PABAK = {pab_primary['pabak']:.3f} "
                            "alongside kappa."
                        ),
                        "observed_agreement": round(po_val, 6),
                        "cohen_kappa": None if kappa_val is None else round(kappa_val, 6),
                        "prevalence_index": None if pi_val is None else round(pi_val, 6),
                        "stage": stg,
                    }
                )

        decided = [st for st in stage_states if st.final_decision is not None]
        included = sum(1 for st in decided if st.final_decision == "include")
        agreed_excl = status_counts.get(STATUS_AGREED_EXCLUDE, 0)
        verified_excl = sum(
            1
            for st in stage_states
            if st.resolution is not None
            and st.was_agreed_before_resolution
            and st.votes["a"].decision == "exclude"
        )
        required = math.ceil(sample_rate * (agreed_excl + verified_excl))
        conflicts = status_counts.get(STATUS_CONFLICT_PENDING, 0)
        if conflicts:
            warnings.append(
                {
                    "code": "UNRESOLVED_SCREENING_CONFLICTS",
                    "message": (
                        f"{conflicts} unresolved {stg} conflict(s) require a human tie-break "
                        "('ri screen resolve')."
                        + (" Full-text conflicts block CG5." if stg == "full_text" else "")
                    ),
                    "stage": stg,
                    "count": conflicts,
                }
            )
        if verified_excl < required:
            warnings.append(
                {
                    "code": "HUMAN_VERIFICATION_SAMPLE_PENDING",
                    "message": (
                        f"{stg}: {verified_excl}/{required} human verification(s) of agreed "
                        f"exclusions recorded (sample rate {sample_rate:.0%})."
                    ),
                    "stage": stg,
                }
            )

        blocked_stg = {
            rec.source_id for rec in catalog.sources if _is_source_blocked(rec, stage=stg)
        }
        if stg == "title_abstract":
            stage_pool = {
                rec.source_id for rec in catalog.sources if rec.source_id not in blocked_stg
            }
        else:
            stage_pool = {
                sid
                for sid in title_abstract_advanced_ids(states, auto_advance_uncertain=auto_adv)
                if sid not in blocked_stg
            }
        decided_non_blocked = {
            st.source_id
            for st in decided
            if st.source_id not in blocked_stg
        }
        effective_pool = stage_pool | decided_non_blocked
        key_source_ids = sorted(
            rec.source_id
            for rec in catalog.sources
            if rec.source_id in effective_pool
            and any(tag.strip().lower() in KEY_PAPER_TAGS for tag in rec.tags)
        )
        chron_outcomes, chron_inc_ids = _chronological_finalized_outcomes(
            records, states, stage=stg, allowed_ids=effective_pool
        )

        # Wire any recorded --random-sample calibration batches into unbiased prevalence
        cal_pi_by_sid = _load_calibration_samples(ws, stg)
        finalized_by_sid: dict[str, int] = {}
        for st in decided:
            if st.source_id in effective_pool:
                finalized_by_sid[st.source_id] = 1 if st.final_decision == "include" else 0
        rand_finalized_sids = [sid for sid in finalized_by_sid if sid in cal_pi_by_sid]
        rand_sample_n = len(rand_finalized_sids)
        rand_sample_inc = sum(finalized_by_sid[sid] for sid in rand_finalized_sids)
        ht_obs: list[tuple[int, float]] | None = None
        if rand_sample_n > 0:
            ht_obs = [
                (outcome, cal_pi_by_sid.get(sid, 1.0))
                for sid, outcome in sorted(finalized_by_sid.items())
            ]

        stopping_telemetry = compute_stopping_telemetry(
            finalized_outcomes=chron_outcomes,
            total_pool_size=len(effective_pool),
            finalized_included_ids=chron_inc_ids,
            key_source_ids=key_source_ids,
            target_recall=target_recall,
            random_sample_size=rand_sample_n,
            random_sample_included=rand_sample_inc,
            ht_observations=ht_obs,
        )

        ai_val = compute_ai_validation(stage_states)
        if (
            ai_val["available"]
            and ai_val["sensitivity"] is not None
            and float(ai_val["sensitivity"]) < 0.95
        ):
            warnings.append(
                {
                    "code": "AI_SCREENING_SENSITIVITY_BELOW_THRESHOLD",
                    "message": (
                        f"{stg}: AI screening sensitivity against human reference is "
                        f"{float(ai_val['sensitivity']):.3f} (< 0.95, "
                        f"false_exclusion_rate={float(ai_val['false_exclusion_rate']):.3f}, "
                        f"n={ai_val['n_validated']}); expand human verification sampling."
                    ),
                    "stage": stg,
                    "sensitivity": ai_val["sensitivity"],
                    "false_exclusion_rate": ai_val["false_exclusion_rate"],
                    "n_validated": ai_val["n_validated"],
                }
            )

        out_stages[stg] = {
            "sources_with_votes": len(stage_states),
            "status_counts": dict(sorted(status_counts.items())),
            "pending_second_slot": status_counts.get(STATUS_PENDING_SECOND_SLOT, 0),
            "conflicts_pending": conflicts,
            "final_included": included,
            "final_excluded": len(decided) - included,
            "inclusion_rate": (included / len(decided)) if decided else None,
            "human_verification": {
                "sample_rate": sample_rate,
                "agreed_excludes": agreed_excl + verified_excl,
                "required": required,
                "verified": verified_excl,
            },
            "agreement": agreement,
            "ai_validation": ai_val,
            "stopping_telemetry": stopping_telemetry,
        }

    blocking = out_stages.get("full_text", {}).get("conflicts_pending", 0)
    return {
        "stages": out_stages,
        "stopping_telemetry": {stg: out_stages[stg]["stopping_telemetry"] for stg in stages},
        "ai_validation": {stg: out_stages[stg]["ai_validation"] for stg in stages},
        "warnings": warnings,
        "full_text_conflicts_pending": blocking,
        "rubric_id": rubric.rubric_id if rubric is not None else None,
    }


def _confusion_metrics(
    tp: int,
    fp: int,
    tn: int,
    fn: int,
    *,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Compute sensitivity, specificity, NPV, PPV, and false exclusion rate with Wilson 95% CI."""
    from research_intel.core.stats_primitives import wilson_ci

    n_total = tp + fp + tn + fn

    def _rate_and_ci(num: int, den: int) -> tuple[float | None, list[float] | None]:
        if den <= 0:
            return None, None
        prop = wilson_ci(num, den, confidence=confidence)
        return round(prop.estimate, 6), [round(prop.low, 6), round(prop.high, 6)]

    sens, sens_ci = _rate_and_ci(tp, tp + fn)
    spec, spec_ci = _rate_and_ci(tn, tn + fp)
    npv, npv_ci = _rate_and_ci(tn, tn + fn)
    ppv, ppv_ci = _rate_and_ci(tp, tp + fp)
    fer, fer_ci = _rate_and_ci(fn, tp + fn)
    for_rate, for_ci = _rate_and_ci(fn, tn + fn)
    return {
        "n_validated": n_total,
        "confusion_matrix": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
        "sensitivity": sens,
        "sensitivity_ci95": sens_ci,
        "specificity": spec,
        "specificity_ci95": spec_ci,
        "npv": npv,
        "npv_ci95": npv_ci,
        "ppv": ppv,
        "ppv_ci95": ppv_ci,
        "false_exclusion_rate": fer,
        "false_exclusion_rate_ci95": fer_ci,
        "false_omission_rate": for_rate,
        "false_omission_rate_ci95": for_ci,
    }


def compute_ai_validation(
    stage_states: Sequence[SourceScreeningState],
    *,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Evaluate AI screener votes (Slot A/B & combined) against human ground-truth decisions.

    Human reference precedence per source:
    1. ``st.resolution`` (always ``actor_kind="human"`` — conflict tie-breaks or human
       verification samples).
    2. When ``st.resolution is None``, the paired human co-screener vote in the opposite slot
       (``actor_kind="human"`` with decisive ``include`` or ``exclude``).

    Follows the conservative PRISMA/RAISE binary convention where ``uncertain`` advances
    (counts as positive / ``include``) and only explicit ``exclude`` drops a record.
    """
    slot_counts: dict[str, list[int]] = {"a": [0, 0, 0, 0], "b": [0, 0, 0, 0]}  # tp, fp, tn, fn
    slot_models: dict[str, set[str]] = {"a": set(), "b": set()}
    comb_counts = [0, 0, 0, 0]
    all_models: set[str] = set()

    def _tally(bucket: list[int], pred: str, truth: str) -> None:
        if pred == "include" and truth == "include":
            bucket[0] += 1
        elif pred == "include" and truth == "exclude":
            bucket[1] += 1
        elif pred == "exclude" and truth == "exclude":
            bucket[2] += 1
        else:
            bucket[3] += 1

    for st in stage_states:
        llm_slots: list[str] = []
        for slot_name in ("a", "b"):
            vote = st.votes.get(slot_name)
            if vote is None or vote.actor_kind != "llm_model":
                continue
            llm_slots.append(slot_name)
            if vote.model_id:
                slot_models[slot_name].add(vote.model_id)
                all_models.add(vote.model_id)

            truth: str | None = None
            if st.resolution is not None and st.resolution.decision in ("include", "exclude"):
                truth = st.resolution.decision
            else:
                other_slot = "b" if slot_name == "a" else "a"
                other_vote = st.votes.get(other_slot)
                if (
                    other_vote is not None
                    and other_vote.actor_kind == "human"
                    and other_vote.decision in ("include", "exclude")
                ):
                    truth = other_vote.decision
            if truth is not None:
                _tally(slot_counts[slot_name], _binary(vote.decision), truth)

        if not llm_slots:
            continue

        comb_truth: str | None = None
        if st.resolution is not None and st.resolution.decision in ("include", "exclude"):
            comb_truth = st.resolution.decision
        elif len(llm_slots) == 1:
            other_slot = "b" if llm_slots[0] == "a" else "a"
            other_vote = st.votes.get(other_slot)
            if (
                other_vote is not None
                and other_vote.actor_kind == "human"
                and other_vote.decision in ("include", "exclude")
            ):
                comb_truth = other_vote.decision

        if comb_truth is not None:
            if len(llm_slots) == 2:
                # Conservative dual-AI rule: exclude only when both slots agree on exclude.
                a_bin = _binary(st.votes["a"].decision)
                b_bin = _binary(st.votes["b"].decision)
                comb_pred = "exclude" if (a_bin == "exclude" and b_bin == "exclude") else "include"
            else:
                comb_pred = _binary(st.votes[llm_slots[0]].decision)
            _tally(comb_counts, comb_pred, comb_truth)

    by_slot: dict[str, Any] = {}
    for slot_name in ("a", "b"):
        tp_s, fp_s, tn_s, fn_s = slot_counts[slot_name]
        if tp_s + fp_s + tn_s + fn_s > 0:
            by_slot[slot_name] = {
                **_confusion_metrics(tp_s, fp_s, tn_s, fn_s, confidence=confidence),
                "models": sorted(slot_models[slot_name]),
            }

    tp_c, fp_c, tn_c, fn_c = comb_counts
    n_comb = tp_c + fp_c + tn_c + fn_c
    if n_comb == 0:
        return {
            "available": False,
            "n_validated": 0,
            "confusion_matrix": {"tp": 0, "fp": 0, "tn": 0, "fn": 0},
            "sensitivity": None,
            "sensitivity_ci95": None,
            "specificity": None,
            "specificity_ci95": None,
            "npv": None,
            "npv_ci95": None,
            "ppv": None,
            "ppv_ci95": None,
            "false_exclusion_rate": None,
            "false_exclusion_rate_ci95": None,
            "false_omission_rate": None,
            "false_omission_rate_ci95": None,
            "models": sorted(all_models),
            "by_slot": by_slot,
            "note": (
                "No LLM-assisted screening votes paired with human reference decisions "
                "recorded for this stage."
            ),
        }

    return {
        "available": True,
        **_confusion_metrics(tp_c, fp_c, tn_c, fn_c, confidence=confidence),
        "models": sorted(all_models),
        "by_slot": by_slot,
    }


__all__ = [
    "STATUS_AGREED_EXCLUDE",
    "STATUS_AGREED_INCLUDE",
    "STATUS_CONFLICT_PENDING",
    "STATUS_PENDING_SECOND_SLOT",
    "STATUS_RESOLVED_EXCLUDE",
    "STATUS_RESOLVED_INCLUDE",
    "ScreeningBlockedError",
    "ScreeningError",
    "SourceScreeningState",
    "compute_ai_validation",
    "compute_rubric_sha256",
    "compute_screening_packet_sha256",
    "init_rubric",
    "load_rubric",
    "load_screening_records",
    "load_search_log",
    "make_screening_batch_id",
    "prepare_screening",
    "record_screening",
    "resolve_screening",
    "screening_calibration_path",
    "screening_ledger_path",
    "screening_packets_dir",
    "screening_rubric_path",
    "screening_states",
    "screening_stats",
    "search_log_path",
    "summarize_screening",
    "title_abstract_advanced_ids",
]
