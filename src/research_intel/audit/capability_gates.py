"""Non-linear, domain-agnostic Core Capability Gates (``CG1``..``CG5``).

Evaluates all five v2.0 capability gates independently, updates ``state/workflow.json``,
and fails closed with ``ExitCode.GATE_BLOCKED (4)`` whenever any requested gate fails.
Contains zero linear 2209-A stages (delegates pack checks lazily to ``packs.runner``).
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from research_intel.audit.consistency import (
    _source_citation_keys,
    check_consistency,
)
from research_intel.audit.entailment import BLOCKING_OVERREACH_FLAGS
from research_intel.audit.privacy import (
    _extract_docx_lines,
    scan_provenance,
    scan_workspace_privacy,
)
from research_intel.audit.writing_lint import is_generated_report
from research_intel.core.io_utils import read_jsonl, read_text_utf8, workspace_file_lock
from research_intel.core.security import PathEscapeError, resolve_safe_path
from research_intel.core.text import extract_citations, fold_tr, normalize_doi
from research_intel.core.workspace import Workspace
from research_intel.schemas.catalog import SourceCatalog, SourceRecord
from research_intel.schemas.claims import ClaimRecord, EntailmentStatus
from research_intel.schemas.common import (
    VERIFIED_EVIDENCE_TIERS,
    CapabilityGateId,
    EvidenceTier,
    ExitCode,
    GateState,
    VerificationStatus,
    utc_now_iso,
)
from research_intel.schemas.evidence import EvidenceUnit
from research_intel.schemas.state import (
    CapabilityGatesMap,
    GateCheckResult,
    WorkflowCounters,
    WorkflowState,
)
from research_intel.schemas.workspace import WorkspaceConfig

_TITLE_PLACEHOLDER_RE = re.compile(r"\b(?:TBD|TODO|XXX)\b|\?\?\?")

_TIER_RANK: dict[EvidenceTier, int] = {
    EvidenceTier.L1_FULLTEXT_SPAN: 3,
    EvidenceTier.L2_ABSTRACT_ONLY: 2,
    EvidenceTier.L3_METADATA_CITED: 1,
    EvidenceTier.UNVERIFIED_BLOCKED: 0,
    EvidenceTier.RETRACTED_BLOCKED: 0,
}

_BLOCKING_VERIFICATION_STATUSES: frozenset[VerificationStatus] = frozenset(
    {
        VerificationStatus.CONFLICT,
        VerificationStatus.UNVERIFIED,
        VerificationStatus.NOT_FOUND,
        VerificationStatus.NETWORK_UNAVAILABLE,
        VerificationStatus.TRANSIENT_ERROR,
        VerificationStatus.RETRACTED_BLOCKED,
    }
)

_L1_ANCHOR_OK: frozenset[str] = frozenset({"exact_match", "normalized_match"})
_ALLOWED_CLAIM_STATUSES: frozenset[EntailmentStatus] = frozenset(
    {EntailmentStatus.SUPPORTED, EntailmentStatus.PARTIALLY_SUPPORTED}
)
_BLOCKING_CLAIM_STATUSES: frozenset[EntailmentStatus] = frozenset(
    {
        EntailmentStatus.CONTRADICTED,
        EntailmentStatus.OVERREACH,
        EntailmentStatus.UNSUPPORTED_NEI,
    }
)
_VALID_SCREENING_RECORD_TYPES: frozenset[str] = frozenset({"vote", "resolution"})
_VALID_SCREENING_DECISIONS: frozenset[str] = frozenset({"include", "exclude", "uncertain"})


def _issue(code: str, message: str, *, source_id: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"code": code, "message": message}
    if source_id is not None:
        out["source_id"] = source_id
    return out


def _is_retracted(src: SourceRecord) -> bool:
    return (
        src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
        or src.verification.retraction_status == "retracted"
        or src.verification.status == VerificationStatus.RETRACTED_BLOCKED
    )


def _is_source_verified(src: SourceRecord) -> bool:
    if src.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED:
        return False
    if _is_retracted(src):
        return bool(src.verification.allow_retracted_as_subject)
    if src.evidence_tier not in VERIFIED_EVIDENCE_TIERS:
        return False
    if src.verification.status in _BLOCKING_VERIFICATION_STATUSES:
        return False
    return True


def _eval_cg1(ws: Workspace) -> tuple[dict[str, Any], WorkspaceConfig | None, WorkflowState | None]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    config: WorkspaceConfig | None = None
    state: WorkflowState | None = None

    if not ws.config_path.is_file():
        errors.append(_issue("MISSING_WORKSPACE_JSON", f"Missing {ws.config_path.name}."))
    else:
        try:
            config = ws.load_config()
            if config.locale not in ("tr", "en"):
                errors.append(
                    _issue("INVALID_LOCALE", f"Unsupported workspace locale: {config.locale!r}.")
                )
            if _TITLE_PLACEHOLDER_RE.search(config.title):
                errors.append(
                    _issue(
                        "TITLE_PLACEHOLDER",
                        f"Workspace title contains unresolved placeholder: {config.title!r}.",
                    )
                )
        except (ValidationError, ValueError, FileNotFoundError) as exc:
            errors.append(_issue("INVALID_WORKSPACE_JSON", f"workspace.json invalid: {exc}"))

    if not ws.state_path.is_file():
        errors.append(_issue("MISSING_WORKFLOW_STATE", "Missing state/workflow.json."))
    else:
        try:
            state = ws.load_state()
            if config is not None and state.workspace_id != config.workspace_id:
                errors.append(
                    _issue(
                        "WORKSPACE_ID_MISMATCH",
                        f"state/workflow.json workspace_id '{state.workspace_id}' != "
                        f"workspace.json workspace_id '{config.workspace_id}'.",
                    )
                )
        except (ValidationError, ValueError, FileNotFoundError) as exc:
            errors.append(_issue("INVALID_WORKFLOW_STATE", f"state/workflow.json invalid: {exc}"))

    gitignore_path = ws.root / ".gitignore"
    if not gitignore_path.is_file() or ".research/" not in read_text_utf8(gitignore_path):
        warnings.append(
            _issue(
                "MISSING_RESEARCH_GITIGNORE",
                "Workspace .gitignore does not explicitly exclude '.research/'.",
            )
        )

    ok = len(errors) == 0
    report = {
        "gate": CapabilityGateId.CG1_WORKSPACE_VALID.value,
        "status": GateState.PASS.value if ok else GateState.FAIL.value,
        "ok": ok,
        "blocking_issues_count": len(errors),
        "errors": errors,
        "warnings": warnings,
        "details": {
            "workspace_id": config.workspace_id if config is not None else None,
            "locale": config.locale if config is not None else None,
            "active_pack": config.active_pack.pack_id if config is not None else None,
        },
    }
    return report, config, state


def _load_output_citation_context(
    ws: Workspace,
    institution_aliases: dict[str, list[str]],
) -> tuple[list[str], set[tuple[str, str]], list[tuple[Path, str]]]:
    """Read outputs/**/*.md and outputs/**/*.docx for citation / source reference checks."""
    texts: list[str] = []
    cited_author_years: set[tuple[str, str]] = set()
    unreadable_docx: list[tuple[Path, str]] = []
    if not ws.outputs_dir.is_dir():
        return texts, cited_author_years, unreadable_docx

    for path in sorted(ws.outputs_dir.rglob("*")):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix == ".md":
            if is_generated_report(path):
                continue
            try:
                text = read_text_utf8(path)
            except OSError:
                continue
        elif suffix == ".docx":
            try:
                text = "\n".join(_extract_docx_lines(path))
            except Exception as exc:  # noqa: BLE001
                unreadable_docx.append((path, str(exc)))
                continue
        else:
            continue
        texts.append(text)
        for auth, yr in extract_citations(text, institution_aliases=institution_aliases):
            auth_fold = fold_tr(auth, ascii_fold=True)
            yr_low = yr.lower()
            cited_author_years.add((auth_fold, yr_low))
            if yr_low and yr_low[0].isdigit():
                cited_author_years.add((auth_fold, yr_low[:4]))
    return texts, cited_author_years, unreadable_docx


def _load_prisma_pre_screening_context(
    ws: Workspace,
    institution_aliases: dict[str, list[str]],
) -> tuple[
    bool,
    set[str],
    set[str],
    set[str],
    list[str],
    set[tuple[str, str]],
    list[tuple[Path, str]],
]:
    """Collect evidence/screening/output refs for PRISMA screening & exclusion verification.

    Returns ``(eligible, evidenced_ids, included_screening_ids, resolved_excluded_ids,
    output_texts, cited_author_years, unreadable_docx)``.
    A missing, 0-byte, or malformed ``sources/screening.jsonl`` yields ``eligible=False`` so CG2
    remains strictly fail-closed.
    """
    evidenced_ids: set[str] = set()
    ev_readable = True
    try:
        for row in read_jsonl(ws.evidence_path):
            if row.get("source_id"):
                evidenced_ids.add(str(row["source_id"]))
    except ValueError:
        ev_readable = False

    output_texts, cited_author_years, unreadable_docx = _load_output_citation_context(
        ws, institution_aliases
    )

    screening_path = ws.sources_dir / "screening.jsonl"
    if not ev_readable or not screening_path.is_file():
        return False, evidenced_ids, set(), set(), output_texts, cited_author_years, unreadable_docx

    included_ids: set[str] = set()
    vote_decisions: dict[tuple[str, str], dict[str, str]] = {}
    resolutions: dict[tuple[str, str], str] = {}
    valid_record_count = 0

    try:
        rows = read_jsonl(screening_path)
    except ValueError:
        return False, evidenced_ids, set(), set(), output_texts, cited_author_years, unreadable_docx

    for row in rows:
        rec_type = row.get("record_type")
        sid = row.get("source_id")
        decision = row.get("decision")
        stage = str(row.get("stage") or "title_abstract")
        if (
            rec_type not in _VALID_SCREENING_RECORD_TYPES
            or not isinstance(sid, str)
            or not sid.strip()
            or decision not in _VALID_SCREENING_DECISIONS
        ):
            return (
                False,
                evidenced_ids,
                set(),
                set(),
                output_texts,
                cited_author_years,
                unreadable_docx,
            )
        valid_record_count += 1
        if decision == "include":
            included_ids.add(sid)
        if rec_type == "resolution":
            resolutions[(stage, sid)] = str(decision)
        elif rec_type == "vote":
            slot = str(row.get("slot") or "")
            if slot in {"a", "b"}:
                vote_decisions.setdefault((stage, sid), {})[slot] = str(decision)

    # Reject 0-byte / empty screening.jsonl bypass (must contain >= 1 valid screening record)
    if valid_record_count < 1:
        return False, evidenced_ids, set(), set(), output_texts, cited_author_years, unreadable_docx

    # Determine sources explicitly excluded by human resolution or agreed dual-screening votes
    resolved_excluded_ids: set[str] = set()
    all_stage_sids = set(vote_decisions) | set(resolutions)
    for stage, sid in all_stage_sids:
        if (stage, sid) in resolutions:
            if resolutions[(stage, sid)] == "exclude":
                resolved_excluded_ids.add(sid)
        else:
            slots = vote_decisions.get((stage, sid), {})
            if slots.get("a") == "exclude" and slots.get("b") == "exclude":
                resolved_excluded_ids.add(sid)

    return (
        True,
        evidenced_ids,
        included_ids,
        resolved_excluded_ids,
        output_texts,
        cited_author_years,
        unreadable_docx,
    )


def _is_source_cited_in_outputs(
    src: SourceRecord,
    output_texts: Sequence[str],
    cited_author_years: set[tuple[str, str]],
    institution_aliases: dict[str, list[str]] | None = None,
) -> bool:
    if not output_texts:
        return False
    if _source_citation_keys(src, institution_aliases) & cited_author_years:
        return True
    src_doi = normalize_doi(src.identifiers.doi or src.csl.DOI)
    ck_pat = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(src.citekey)}(?![A-Za-z0-9_-])")
    for text in output_texts:
        if src.source_id in text:
            return True
        if ck_pat.search(text):
            return True
        if src_doi and src_doi in text.lower():
            return True
    return False


def _validate_l1_fulltext_files(ws: Workspace, src: SourceRecord) -> list[dict[str, Any]]:
    """Enforce DL-03: L1_FULLTEXT_SPAN sources require PDF/JATS path+sha256 & safe path."""
    issues: list[dict[str, Any]] = []
    has_pdf = bool(src.files.local_pdf_path and src.files.pdf_sha256)
    has_jats = bool(src.files.jats_xml_path and src.files.jats_sha256)
    if not (has_pdf or has_jats):
        issues.append(
            _issue(
                "L1_MISSING_FULLTEXT_FILE",
                f"L1_FULLTEXT_SPAN source '{src.source_id}' requires "
                "(local_pdf_path + pdf_sha256) or (jats_xml_path + jats_sha256).",
                source_id=src.source_id,
            )
        )
        return issues

    for label, raw_path in (
        ("local_pdf_path", src.files.local_pdf_path),
        ("jats_xml_path", src.files.jats_xml_path),
    ):
        if not raw_path:
            continue
        try:
            resolve_safe_path(ws.root, raw_path)
        except (PathEscapeError, ValueError, OSError) as exc:
            issues.append(
                _issue(
                    "L1_INVALID_FULLTEXT_PATH",
                    f"L1_FULLTEXT_SPAN source '{src.source_id}' has unsafe {label}: {exc}",
                    source_id=src.source_id,
                )
            )
    return issues


def _eval_cg2(
    ws: Workspace,
    *,
    strict: bool = False,
    config: WorkspaceConfig | None = None,
) -> tuple[dict[str, Any], SourceCatalog | None, dict[str, int]]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    counts = {
        "total_sources": 0,
        "l1_fulltext_sources": 0,
        "l2_abstract_sources": 0,
        "l3_metadata_sources": 0,
        "blocked_sources": 0,
        "pre_screening_excluded": 0,
    }

    if not ws.catalog_path.is_file():
        errors.append(_issue("MISSING_CATALOG", "sources/catalog.json does not exist."))
        return (
            {
                "gate": CapabilityGateId.CG2_SOURCES_VERIFIED.value,
                "status": GateState.FAIL.value,
                "ok": False,
                "blocking_issues_count": len(errors),
                "errors": errors,
                "warnings": warnings,
                "details": counts,
            },
            None,
            counts,
        )

    try:
        catalog = ws.load_catalog()
    except (ValidationError, ValueError) as exc:
        errors.append(_issue("INVALID_CATALOG", f"sources/catalog.json invalid: {exc}"))
        return (
            {
                "gate": CapabilityGateId.CG2_SOURCES_VERIFIED.value,
                "status": GateState.FAIL.value,
                "ok": False,
                "blocking_issues_count": len(errors),
                "errors": errors,
                "warnings": warnings,
                "details": counts,
            },
            None,
            counts,
        )

    institution_aliases: dict[str, list[str]] = {}
    if config is not None:
        institution_aliases = config.institution_aliases
    elif ws.config_path.is_file():
        try:
            institution_aliases = ws.load_config().institution_aliases
        except Exception:  # noqa: BLE001
            institution_aliases = {}

    (
        has_screening_ctx,
        evidenced_ids,
        included_screening_ids,
        resolved_excluded_ids,
        output_texts,
        cited_author_years,
        unreadable_docx,
    ) = _load_prisma_pre_screening_context(ws, institution_aliases)

    for docx_path, err_detail in unreadable_docx:
        try:
            rel_docx = docx_path.resolve().relative_to(ws.root.resolve()).as_posix()
        except ValueError:
            rel_docx = docx_path.name
        errors.append(
            _issue(
                "DOCX_UNREADABLE",
                f"Output DOCX '{rel_docx}' could not be read for citation verification: "
                f"{err_detail}",
            )
        )

    active_sources: list[SourceRecord] = []
    for src in catalog.sources:
        if src.lifecycle_status == "screened_out":
            cited = _is_source_cited_in_outputs(
                src, output_texts, cited_author_years, institution_aliases
            )
            evidenced = src.source_id in evidenced_ids
            if cited or evidenced:
                counts["blocked_sources"] += 1
                errors.append(
                    _issue(
                        "SCREENED_OUT_SOURCE_IN_USE",
                        f"Source '{src.source_id}' is marked 'screened_out' but is still "
                        f"{'evidenced' if evidenced else 'cited in outputs'}.",
                        source_id=src.source_id,
                    )
                )
                continue
            if not _is_source_verified(src) and src.source_id not in resolved_excluded_ids:
                # Prevent bypassing CG2 by setting lifecycle_status='screened_out' without screening
                active_sources.append(src)
                continue
            continue
        active_sources.append(src)

    counts["total_sources"] = len(active_sources)
    verified_count = 0

    for src in active_sources:
        if (
            has_screening_ctx
            and src.lifecycle_status in {"blocked_unverified", "blocked_retracted"}
            and not (_is_retracted(src) and src.verification.allow_retracted_as_subject)
            and src.source_id not in evidenced_ids
            and src.source_id not in included_screening_ids
            and not _is_source_cited_in_outputs(
                src, output_texts, cited_author_years, institution_aliases
            )
        ):
            counts["pre_screening_excluded"] += 1
            warnings.append(
                _issue(
                    "PRE_SCREENING_BLOCKED_EXCLUDED",
                    f"Blocked source '{src.source_id}' ({src.lifecycle_status}) excluded "
                    "before PRISMA screening (not evidenced, not cited, no include vote).",
                    source_id=src.source_id,
                )
            )
            continue

        if src.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED:
            counts["blocked_sources"] += 1
            errors.append(
                _issue(
                    "UNVERIFIED_BLOCKED",
                    f"Active source '{src.source_id}' is UNVERIFIED_BLOCKED.",
                    source_id=src.source_id,
                )
            )
            continue

        if _is_retracted(src):
            if src.verification.allow_retracted_as_subject:
                warnings.append(
                    _issue(
                        "RETRACTED_ALLOWED_AS_SUBJECT",
                        f"Retracted source '{src.source_id}' explicitly permitted "
                        "(allow_retracted_as_subject=True).",
                        source_id=src.source_id,
                    )
                )
                if src.evidence_tier in VERIFIED_EVIDENCE_TIERS:
                    verified_count += 1
                continue
            counts["blocked_sources"] += 1
            errors.append(
                _issue(
                    "RETRACTED_BLOCKED",
                    f"Active source '{src.source_id}' is retracted and blocked.",
                    source_id=src.source_id,
                )
            )
            continue

        if src.verification.status in _BLOCKING_VERIFICATION_STATUSES:
            counts["blocked_sources"] += 1
            errors.append(
                _issue(
                    "SOURCE_VERIFICATION_FAILED",
                    f"Active source '{src.source_id}' has unresolved verification status "
                    f"'{src.verification.status.value}'.",
                    source_id=src.source_id,
                )
            )
            continue

        if src.evidence_tier not in VERIFIED_EVIDENCE_TIERS:
            counts["blocked_sources"] += 1
            errors.append(
                _issue(
                    "MISSING_EVIDENCE_TIER",
                    f"Source '{src.source_id}' lacks a valid L1/L2/L3 evidence_tier.",
                    source_id=src.source_id,
                )
            )
            continue

        if src.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN:
            l1_issues = _validate_l1_fulltext_files(ws, src)
            if l1_issues:
                counts["blocked_sources"] += 1
                errors.extend(l1_issues)
                continue
            verified_count += 1
            counts["l1_fulltext_sources"] += 1
        elif src.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY:
            verified_count += 1
            counts["l2_abstract_sources"] += 1
        elif src.evidence_tier == EvidenceTier.L3_METADATA_CITED:
            verified_count += 1
            counts["l3_metadata_sources"] += 1
            if src.user_attestation is None:
                att_issue = _issue(
                    "L3_MISSING_ATTESTATION",
                    f"L3_METADATA_CITED source '{src.source_id}' has no user_attestation.",
                    source_id=src.source_id,
                )
                if strict:
                    errors.append(att_issue)
                else:
                    warnings.append(att_issue)

    if verified_count < 1:
        errors.append(
            _issue(
                "NO_VERIFIED_SOURCES",
                "Catalog must contain at least one verified active source (L1/L2/L3).",
            )
        )

    ok = len(errors) == 0
    return (
        {
            "gate": CapabilityGateId.CG2_SOURCES_VERIFIED.value,
            "status": GateState.PASS.value if ok else GateState.FAIL.value,
            "ok": ok,
            "blocking_issues_count": len(errors),
            "errors": errors,
            "warnings": warnings,
            "details": {**counts, "verified_sources": verified_count},
        },
        catalog,
        counts,
    )


def _eval_cg3(
    ws: Workspace,
    catalog: SourceCatalog | None,
) -> tuple[dict[str, Any], list[EvidenceUnit]]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    units: list[EvidenceUnit] = []

    if catalog is None:
        try:
            catalog = ws.load_catalog()
        except (ValidationError, ValueError) as exc:
            errors.append(_issue("INVALID_CATALOG", f"Cannot verify evidence links: {exc}"))
            catalog = SourceCatalog()

    try:
        raw_rows = read_jsonl(ws.evidence_path)
    except ValueError as exc:
        errors.append(_issue("INVALID_EVIDENCE_JSONL", str(exc)))
        return (
            {
                "gate": CapabilityGateId.CG3_EVIDENCE_LINKED.value,
                "status": GateState.FAIL.value,
                "ok": False,
                "blocking_issues_count": len(errors),
                "errors": errors,
                "warnings": warnings,
                "details": {"evidence_units": 0},
            },
            [],
        )

    for idx, row in enumerate(raw_rows, start=1):
        try:
            units.append(EvidenceUnit.model_validate(row))
        except ValidationError as exc:
            errors.append(
                _issue(
                    "INVALID_EVIDENCE_UNIT",
                    f"knowledge/evidence.jsonl line {idx} invalid: {exc.errors(include_url=False)}",
                )
            )

    if not units and not errors:
        errors.append(
            _issue(
                "NO_EVIDENCE_UNITS",
                "knowledge/evidence.jsonl must contain at least one verified EvidenceUnit.",
            )
        )

    for ev in units:
        if ev.data_origin == "synthetic_demo":
            errors.append(
                _issue(
                    "SYNTHETIC_LEAK",
                    f"Evidence '{ev.evidence_id}' has data_origin='synthetic_demo' and cannot "
                    "pass CG3_EVIDENCE_LINKED.",
                    source_id=ev.source_id,
                )
            )
            continue

        src = catalog.get_by_id(ev.source_id)
        if src is None:
            errors.append(
                _issue(
                    "EVIDENCE_ORPHAN_SOURCE",
                    f"Evidence '{ev.evidence_id}' links to missing source '{ev.source_id}'.",
                    source_id=ev.source_id,
                )
            )
            continue

        if src.lifecycle_status == "screened_out":
            errors.append(
                _issue(
                    "EVIDENCE_SCREENED_OUT_SOURCE",
                    f"Evidence '{ev.evidence_id}' links to screened_out source '{ev.source_id}'.",
                    source_id=ev.source_id,
                )
            )
            continue

        if not _is_source_verified(src):
            errors.append(
                _issue(
                    "EVIDENCE_UNVERIFIED_SOURCE",
                    f"Evidence '{ev.evidence_id}' links to non-verified/blocked source "
                    f"'{ev.source_id}' ({src.evidence_tier.value}).",
                    source_id=ev.source_id,
                )
            )
            continue

        # Tier honesty: evidence cannot claim a stronger tier than its catalog source
        if (
            src.evidence_tier in VERIFIED_EVIDENCE_TIERS
            and _TIER_RANK[ev.evidence_tier] > _TIER_RANK[src.evidence_tier]
        ):
            errors.append(
                _issue(
                    "TIER_ESCALATION_BLOCKED",
                    f"Evidence '{ev.evidence_id}' claims {ev.evidence_tier.value} "
                    f"but source '{src.source_id}' is only {src.evidence_tier.value}.",
                    source_id=ev.source_id,
                )
            )

        if ev.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN:
            if not ev.anchor_verified or ev.anchor.anchor_status not in _L1_ANCHOR_OK:
                errors.append(
                    _issue(
                        "L1_ANCHOR_UNVERIFIED",
                        f"L1_FULLTEXT_SPAN evidence '{ev.evidence_id}' requires "
                        f"anchor_verified=True with exact/normalized match (got "
                        f"anchor_verified={ev.anchor_verified}, status={ev.anchor.anchor_status}).",
                        source_id=ev.source_id,
                    )
                )
        elif ev.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY:
            ft_read = ev.structured_values.get("full_text_read")
            sp_ver = ev.structured_values.get("span_verified")
            if ft_read is not False:
                errors.append(
                    _issue(
                        "L2_MISSING_DISCLOSURE",
                        f"L2_ABSTRACT_ONLY evidence '{ev.evidence_id}' must explicitly "
                        "disclose structured_values.full_text_read=False.",
                        source_id=ev.source_id,
                    )
                )
            if sp_ver is True:
                errors.append(
                    _issue(
                        "L2_INVALID_SPAN_CLAIM",
                        f"L2_ABSTRACT_ONLY evidence '{ev.evidence_id}' cannot claim "
                        "span_verified=True.",
                        source_id=ev.source_id,
                    )
                )
        elif ev.evidence_tier == EvidenceTier.L3_METADATA_CITED:
            ft_read = ev.structured_values.get("full_text_read")
            sp_ver = ev.structured_values.get("span_verified")
            if sp_ver is not False:
                errors.append(
                    _issue(
                        "L3_MISSING_DISCLOSURE",
                        f"L3_METADATA_CITED evidence '{ev.evidence_id}' must explicitly "
                        "disclose structured_values.span_verified=False.",
                        source_id=ev.source_id,
                    )
                )
            if ft_read is True:
                errors.append(
                    _issue(
                        "L3_INVALID_FULLTEXT_CLAIM",
                        f"L3_METADATA_CITED evidence '{ev.evidence_id}' cannot claim "
                        "full_text_read=True.",
                        source_id=ev.source_id,
                    )
                )

    ok = len(errors) == 0
    return (
        {
            "gate": CapabilityGateId.CG3_EVIDENCE_LINKED.value,
            "status": GateState.PASS.value if ok else GateState.FAIL.value,
            "ok": ok,
            "blocking_issues_count": len(errors),
            "errors": errors,
            "warnings": warnings,
            "details": {"evidence_units": len(units)},
        },
        units,
    )


def _eval_cg4(
    ws: Workspace,
    evidence_units: list[EvidenceUnit] | None,
    *,
    catalog: SourceCatalog | None = None,
    strict: bool = False,
    consistency_report: dict[str, Any] | None = None,
    synthetic_report: Sequence[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], int, int]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    if catalog is None:
        if ws.catalog_path.is_file():
            try:
                catalog = ws.load_catalog()
            except (ValidationError, ValueError) as exc:
                errors.append(_issue("INVALID_CATALOG", f"Cannot verify claim sources: {exc}"))
                catalog = SourceCatalog()
        else:
            catalog = SourceCatalog()

    if evidence_units is None:
        evidence_units = []
        try:
            for row in read_jsonl(ws.evidence_path):
                evidence_units.append(EvidenceUnit.model_validate(row))
        except (ValidationError, ValueError) as exc:
            errors.append(_issue("INVALID_EVIDENCE_JSONL", str(exc)))

    evidence_by_id = {ev.evidence_id: ev for ev in evidence_units}

    claims: list[ClaimRecord] = []
    try:
        raw_claims = read_jsonl(ws.claims_path)
    except ValueError as exc:
        errors.append(_issue("INVALID_CLAIMS_JSONL", str(exc)))
        raw_claims = []

    for idx, row in enumerate(raw_claims, start=1):
        try:
            claims.append(ClaimRecord.model_validate(row))
        except ValidationError as exc:
            errors.append(
                _issue(
                    "INVALID_CLAIM_RECORD",
                    f"knowledge/claims.jsonl line {idx} invalid: {exc.errors(include_url=False)}",
                )
            )

    if not claims and not errors:
        errors.append(
            _issue(
                "NO_CLAIMS_RECORDED",
                "knowledge/claims.jsonl must contain at least one audited ClaimRecord.",
            )
        )

    blocking_entailment_count = 0

    for claim in claims:
        claim_is_blocking = False
        if not claim.evidence_links:
            errors.append(
                _issue(
                    "ORPHAN_CLAIM",
                    f"Claim '{claim.claim_id}' has no evidence links.",
                )
            )

        linked_supporting_tiers: list[EvidenceTier] = []
        linked_all_tiers: list[EvidenceTier] = []
        has_supporting_link = False

        for link in claim.evidence_links:
            if link.relation == "supports":
                has_supporting_link = True
            ev = evidence_by_id.get(link.evidence_id)
            if ev is None:
                errors.append(
                    _issue(
                        "ORPHAN_CLAIM_LINK",
                        f"Claim '{claim.claim_id}' links to missing evidence '{link.evidence_id}'.",
                    )
                )
                continue
            if ev.data_origin == "synthetic_demo":
                errors.append(
                    _issue(
                        "SYNTHETIC_LEAK",
                        f"Claim '{claim.claim_id}' links to synthetic_demo evidence "
                        f"'{ev.evidence_id}'.",
                    )
                )
                continue

            linked_all_tiers.append(ev.evidence_tier)
            if link.relation == "supports":
                linked_supporting_tiers.append(ev.evidence_tier)

            # Live source verification/retraction guard even when CG4 runs standalone
            src = catalog.get_by_id(ev.source_id)
            if src is None:
                errors.append(
                    _issue(
                        "CLAIM_SOURCE_MISSING",
                        f"Claim '{claim.claim_id}' evidence '{ev.evidence_id}' links to "
                        f"uncataloged source '{ev.source_id}'.",
                        source_id=ev.source_id,
                    )
                )
            elif src.lifecycle_status == "screened_out" or not _is_source_verified(src):
                errors.append(
                    _issue(
                        "CLAIM_SOURCE_BLOCKED",
                        f"Claim '{claim.claim_id}' relies on blocked/unverified/screened_out "
                        f"source '{ev.source_id}' ({src.evidence_tier.value}).",
                        source_id=ev.source_id,
                    )
                )

        # Claim-vs-evidence tier ceiling
        tier_pool = linked_supporting_tiers or linked_all_tiers
        if tier_pool:
            max_ev_rank = max(_TIER_RANK[t] for t in tier_pool)
            claim_rank = _TIER_RANK[EvidenceTier(claim.strongest_evidence_tier)]
            if claim_rank > max_ev_rank:
                errors.append(
                    _issue(
                        "CLAIM_TIER_ESCALATION_BLOCKED",
                        f"Claim '{claim.claim_id}' declares strongest_evidence_tier="
                        f"{claim.strongest_evidence_tier} exceeding its linked evidence tier.",
                    )
                )

        status = claim.entailment.status
        if status in _BLOCKING_CLAIM_STATUSES:
            claim_is_blocking = True
            errors.append(
                _issue(
                    f"ENTAILMENT_{status.value}",
                    f"Claim '{claim.claim_id}' has blocking entailment verdict '{status.value}'.",
                )
            )
        elif strict and status == EntailmentStatus.PARTIALLY_SUPPORTED:
            claim_is_blocking = True
            errors.append(
                _issue(
                    "ENTAILMENT_PARTIALLY_SUPPORTED_STRICT",
                    f"Claim '{claim.claim_id}' is PARTIALLY_SUPPORTED and blocked under --strict.",
                )
            )
        elif status not in _ALLOWED_CLAIM_STATUSES:
            claim_is_blocking = True
            errors.append(
                _issue(
                    "CLAIM_ENTAILMENT_PENDING",
                    f"Claim '{claim.claim_id}' has not completed Layer B entailment "
                    f"(status='{status.value}').",
                )
            )

        if status in _ALLOWED_CLAIM_STATUSES and claim.evidence_links and not has_supporting_link:
            claim_is_blocking = True
            errors.append(
                _issue(
                    "CLAIM_NO_SUPPORTING_EVIDENCE",
                    f"Claim '{claim.claim_id}' is marked '{status.value}' without any "
                    "relation='supports' evidence link.",
                )
            )

        blocking_flags = [
            f for f in claim.entailment.overreach_flags if f in BLOCKING_OVERREACH_FLAGS
        ]
        if blocking_flags:
            claim_is_blocking = True
            errors.append(
                _issue(
                    "CLAIM_OVERREACH_FLAG",
                    f"Claim '{claim.claim_id}' carries blocking overreach flag(s): "
                    f"{blocking_flags}.",
                )
            )

        if not claim.entailment.deterministic_numbers_ok:
            errors.append(
                _issue(
                    "CLAIM_NUMERIC_CHECK_FAILED",
                    f"Claim '{claim.claim_id}' failed deterministic numeric verification.",
                )
            )
        if not claim.entailment.tier_overclaim_ok:
            claim_is_blocking = True
            errors.append(
                _issue(
                    "CLAIM_TIER_OVERCLAIM",
                    f"Claim '{claim.claim_id}' failed evidence-tier overclaim check.",
                )
            )

        if claim_is_blocking:
            blocking_entailment_count += 1

    # Cross-doc consistency & synthetic leak checks (reuses pre-computed reports when supplied)
    consistency_rep = (
        consistency_report if consistency_report is not None else check_consistency(ws)
    )
    seen_synth_msgs = {e["message"] for e in errors}
    for prob in consistency_rep["problems"]:
        if prob["message"] not in seen_synth_msgs:
            errors.append(_issue(str(prob["code"]), str(prob["message"])))
            seen_synth_msgs.add(prob["message"])
    for warn in consistency_rep["warnings"]:
        warnings.append(_issue(str(warn["code"]), str(warn["message"])))

    synth_leaks = (
        list(synthetic_report)
        if synthetic_report is not None
        else list(consistency_rep.get("synthetic_leaks") or [])
    )
    for leak in synth_leaks:
        if leak["message"] not in seen_synth_msgs:
            errors.append(_issue(str(leak.get("code") or "SYNTHETIC_LEAK"), str(leak["message"])))
            seen_synth_msgs.add(leak["message"])

    ok = len(errors) == 0
    return (
        {
            "gate": CapabilityGateId.CG4_CLAIMS_AUDITED.value,
            "status": GateState.PASS.value if ok else GateState.FAIL.value,
            "ok": ok,
            "blocking_issues_count": len(errors),
            "errors": errors,
            "warnings": warnings,
            "details": {
                "claims_total": len(claims),
                "claims_blocking_entailment": blocking_entailment_count,
                "consistency_ok": consistency_rep["ok"],
                "synthetic_leaks_count": len(synth_leaks),
            },
        },
        len(claims),
        blocking_entailment_count,
    )


def _filter_provenance_privacy_report(report: dict[str, Any]) -> dict[str, Any]:
    """Restrict a pre-computed workspace privacy report strictly to ``scope == 'provenance'``."""
    prov_errors = [
        f for f in (report.get("errors") or []) if f.get("scope") == "provenance"
    ]
    prov_warnings = [
        f for f in (report.get("warnings") or []) if f.get("scope") == "provenance"
    ]
    scopes = report.get("scopes")
    filtered: dict[str, Any] = {
        "ok": len(prov_errors) == 0,
        "errors": prov_errors,
        "warnings": prov_warnings,
    }
    if isinstance(scopes, dict) and "provenance" in scopes:
        filtered["scopes"] = {"provenance": scopes["provenance"]}
    return filtered


def _eval_cg5(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    privacy_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    pack_result: dict[str, Any] | None = None
    pack_available = False

    try:
        runner_mod = importlib.import_module("research_intel.packs.runner")
        validate_fn = getattr(runner_mod, "validate_active_pack", None)
        if callable(validate_fn):
            pack_available = True
            pack_result = validate_fn(ws, stage=stage, strict=strict)
        else:
            errors.append(
                _issue(
                    "PACK_RUNNER_UNAVAILABLE",
                    "research_intel.packs.runner does not expose validate_active_pack "
                    "(CG5 fails closed).",
                )
            )
    except ModuleNotFoundError as exc:
        if exc.name in {"research_intel.packs", "research_intel.packs.runner"}:
            errors.append(
                _issue(
                    "PACK_RUNNER_UNAVAILABLE",
                    "Domain Pack runner (research_intel.packs.runner) is not installed; "
                    "CG5_PACK_VALIDATED fails closed.",
                )
            )
        else:
            errors.append(
                _issue("PACK_RUNNER_IMPORT_ERROR", f"Pack runner import failed: {exc}")
            )
    except Exception as exc:  # noqa: BLE001
        errors.append(
            _issue("PACK_VALIDATION_EXCEPTION", f"Active pack validator raised error: {exc}")
        )

    if pack_result is not None:
        pack_id = str(pack_result.get("pack_id", "unknown"))
        for msg in pack_result.get("warnings") or []:
            warnings.append(_issue("PACK_WARNING", f"[{pack_id}] {msg}"))
        for msg in pack_result.get("errors") or []:
            errors.append(_issue("PACK_VALIDATION_ERROR", f"[{pack_id}] {msg}"))
        if not pack_result.get("ok", False) and not (pack_result.get("errors") or []):
            errors.append(
                _issue(
                    "PACK_VALIDATION_FAILED",
                    f"Active pack '{pack_id}' validation returned ok=False.",
                )
            )

    # Mandatory privacy check on logs/provenance.jsonl (plus full workspace scan in strict mode).
    # In non-strict mode, filter any supplied multi-scope privacy_report to scope == "provenance"
    # so `ri check gates`, `ri check all`, and MCP `audit_workspace` emit identical CG5 decisions.
    required_strict_scopes = {"provenance", "outputs", "cache"}
    if strict:
        if privacy_report is not None and required_strict_scopes <= set(
            privacy_report.get("scopes") or {}
        ):
            privacy_rep = privacy_report
        else:
            privacy_rep = scan_workspace_privacy(ws)
    else:
        if privacy_report is not None and (
            "scopes" not in privacy_report
            or "provenance" in (privacy_report.get("scopes") or {})
        ):
            privacy_rep = _filter_provenance_privacy_report(privacy_report)
        else:
            privacy_rep = scan_provenance(ws)

    for finding in privacy_rep.get("errors") or []:
        errors.append(
            _issue(
                "PROVENANCE_PRIVACY_VIOLATION"
                if finding.get("scope") == "provenance"
                else "PRIVACY_VIOLATION",
                str(finding["message"]),
            )
        )
    for finding in privacy_rep.get("warnings") or []:
        warnings.append(_issue("PRIVACY_WARNING", str(finding["message"])))

    ok = len(errors) == 0
    return {
        "gate": CapabilityGateId.CG5_PACK_VALIDATED.value,
        "status": GateState.PASS.value if ok else GateState.FAIL.value,
        "ok": ok,
        "blocking_issues_count": len(errors),
        "errors": errors,
        "warnings": warnings,
        "details": {
            "pack_runner_available": pack_available,
            "pack_id": pack_result.get("pack_id") if pack_result is not None else None,
            "pack_ok": pack_result.get("ok") if pack_result is not None else None,
            "pack_checks": pack_result.get("checks", {}) if pack_result is not None else {},
            "provenance_privacy_ok": privacy_rep["ok"],
        },
    }


def evaluate_gates(
    ws: Workspace,
    gates: Sequence[CapabilityGateId | str] | None = None,
    *,
    stage: str | None = None,
    strict: bool = False,
    persist: bool = True,
    consistency_report: dict[str, Any] | None = None,
    privacy_report: dict[str, Any] | None = None,
    synthetic_report: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate requested non-linear capability gates (default: all CG1..CG5) and persist state."""
    if gates:
        requested: list[CapabilityGateId] = []
        for g in gates:
            gid = g if isinstance(g, CapabilityGateId) else CapabilityGateId(str(g).strip())
            if gid not in requested:
                requested.append(gid)
    else:
        requested = list(CapabilityGateId)

    now = utc_now_iso()
    gate_reports: dict[str, dict[str, Any]] = {}
    all_errors: list[dict[str, Any]] = []
    all_warnings: list[dict[str, Any]] = []

    config: WorkspaceConfig | None = None
    state: WorkflowState | None = None
    catalog: SourceCatalog | None = None
    evidence_units: list[EvidenceUnit] | None = None

    # Load existing state/config cleanly when CG1 wasn't explicitly requested
    cg1_corrupt = False
    if CapabilityGateId.CG1_WORKSPACE_VALID in requested:
        cg1_rep, config, state = _eval_cg1(ws)
        gate_reports[CapabilityGateId.CG1_WORKSPACE_VALID.value] = cg1_rep
        cg1_corrupt = config is None or state is None
    else:
        try:
            config = ws.load_config()
            state = ws.load_state()
        except Exception:  # noqa: BLE001
            cg1_corrupt = True

    counters_update: dict[str, int] = {}

    if CapabilityGateId.CG2_SOURCES_VERIFIED in requested:
        cg2_rep, catalog, src_counts = _eval_cg2(ws, strict=strict, config=config)
        gate_reports[CapabilityGateId.CG2_SOURCES_VERIFIED.value] = cg2_rep
        counters_update.update(
            {k: v for k, v in src_counts.items() if k in WorkflowCounters.model_fields}
        )

    if CapabilityGateId.CG3_EVIDENCE_LINKED in requested:
        cg3_rep, evidence_units = _eval_cg3(ws, catalog)
        gate_reports[CapabilityGateId.CG3_EVIDENCE_LINKED.value] = cg3_rep
        counters_update["evidence_units"] = len(evidence_units)

    if CapabilityGateId.CG4_CLAIMS_AUDITED in requested:
        cg4_rep, claims_total, claims_blocking = _eval_cg4(
            ws,
            evidence_units,
            catalog=catalog,
            strict=strict,
            consistency_report=consistency_report,
            synthetic_report=synthetic_report,
        )
        gate_reports[CapabilityGateId.CG4_CLAIMS_AUDITED.value] = cg4_rep
        counters_update["claims_total"] = claims_total
        counters_update["claims_blocking_entailment"] = claims_blocking

    if CapabilityGateId.CG5_PACK_VALIDATED in requested:
        cg5_rep = _eval_cg5(ws, stage=stage, strict=strict, privacy_report=privacy_report)
        gate_reports[CapabilityGateId.CG5_PACK_VALIDATED.value] = cg5_rep

    # Persist updated gate snapshots + counters to state/workflow.json under file lock
    if state is not None and not cg1_corrupt:
        updated_gates = state.capability_gates.model_copy(deep=True)
        for gid in requested:
            rep = gate_reports[gid.value]
            updated_gates.set(
                gid,
                GateCheckResult(
                    status=GateState.PASS if rep["ok"] else GateState.FAIL,
                    blocking_issues_count=int(rep["blocking_issues_count"]),
                    checked_at=now,
                ),
            )
        updated_counters = state.counters.model_copy(update=counters_update)
        state = state.model_copy(
            update={
                "capability_gates": updated_gates,
                "counters": updated_counters,
                "updated_at": now,
            }
        )
        if persist:
            with workspace_file_lock(ws.state_path):
                ws.save_state(state)
        capability_gates_summary = state.capability_gates.as_status_dict()
        counters_dump = state.counters.model_dump(mode="json")
    else:
        fallback_map = CapabilityGatesMap()
        for gid in requested:
            rep = gate_reports[gid.value]
            fallback_map.set(
                gid,
                GateCheckResult(
                    status=GateState.PASS if rep["ok"] else GateState.FAIL,
                    blocking_issues_count=int(rep["blocking_issues_count"]),
                    checked_at=now,
                ),
            )
        capability_gates_summary = fallback_map.as_status_dict()
        counters_dump = WorkflowCounters(**counters_update).model_dump(mode="json")

    for gid in requested:
        rep = gate_reports[gid.value]
        for err in rep["errors"]:
            all_errors.append({"gate": gid.value, **err})
        for warn in rep["warnings"]:
            all_warnings.append({"gate": gid.value, **warn})

    all_ok = all(gate_reports[gid.value]["ok"] for gid in requested)
    return {
        "ok": all_ok,
        "exit_code": ExitCode.OK if all_ok else ExitCode.GATE_BLOCKED,
        "workspace_id": config.workspace_id if config is not None else None,
        "locale": config.locale if config is not None else None,
        "evaluated_gates": [gid.value for gid in requested],
        "gates": gate_reports,
        "capability_gates": capability_gates_summary,
        "counters": counters_dump,
        "errors": all_errors,
        "warnings": all_warnings,
    }


__all__ = ["evaluate_gates"]
