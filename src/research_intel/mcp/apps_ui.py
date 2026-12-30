"""Antigravity MCP Apps Evidence Explorer (``ui://research-intel/evidence-explorer``).

Renders a 100% self-contained, offline HTML5 + inline CSS + minimal vanilla JS
interactive Evidence Explorer for a Research Intelligence workspace.

Security & Privacy Guarantees:
- Reads ONLY canonical public workspace files via ``Workspace.open(workspace_root)``:
  ``workspace.json``, ``state/workflow.json``, ``sources/catalog.json``,
  ``knowledge/evidence.jsonl``, ``knowledge/claims.jsonl``, ``logs/provenance.jsonl``.
- NEVER reads ``.research/`` (cache, traces, entailment, tmp), ``sources/pdfs/``,
  or ``data/raw/``.
- Passes rendered text through ``redact_secrets()`` and strict ``html.escape(..., quote=True)``.
- Escapes embedded JSON payloads (``&``, ``<``, ``>``, ``</``, U+2028, U+2029) and
  uses zero ``innerHTML`` writes in client-side JS.
- Emits ZERO external CDN ``<script>``, ``<link>``, or ``<img>`` URLs so the app
  works offline under strict MCP Apps CSP (``default-src 'none'``).
"""

from __future__ import annotations

import functools
import html
import json
import re
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from research_intel import __version__
from research_intel.core.cli_envelope import sanitize_json_value
from research_intel.core.io_utils import read_jsonl
from research_intel.core.security import redact_secrets
from research_intel.core.workspace import Workspace
from research_intel.schemas.catalog import CslAuthor, SourceCatalog, SourceRecord
from research_intel.schemas.claims import ClaimRecord
from research_intel.schemas.common import CapabilityGateId, EvidenceTier, GateState
from research_intel.schemas.evidence import EvidenceUnit
from research_intel.schemas.provenance import ProvenanceEvent
from research_intel.schemas.state import WorkflowState

UI_RESOURCE_URI = "ui://research-intel/evidence-explorer"
UI_RESOURCE_MIME = "text/html;profile=mcp-app"
DEFAULT_MAX_TABLE_ROWS = 250

_EMAIL_MASK_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

_GATE_METADATA: tuple[tuple[CapabilityGateId, str, str], ...] = (
    (CapabilityGateId.CG1_WORKSPACE_VALID, "CG1", "Workspace Valid"),
    (CapabilityGateId.CG2_SOURCES_VERIFIED, "CG2", "Sources Verified"),
    (CapabilityGateId.CG3_EVIDENCE_LINKED, "CG3", "Evidence Linked"),
    (CapabilityGateId.CG4_CLAIMS_AUDITED, "CG4", "Claims Audited"),
    (CapabilityGateId.CG5_PACK_VALIDATED, "CG5", "Pack & Privacy Validated"),
)

_ALL_EVIDENCE_TIERS: tuple[EvidenceTier, ...] = (
    EvidenceTier.L1_FULLTEXT_SPAN,
    EvidenceTier.L2_ABSTRACT_ONLY,
    EvidenceTier.L3_METADATA_CITED,
    EvidenceTier.RETRACTED_BLOCKED,
    EvidenceTier.UNVERIFIED_BLOCKED,
)

_VERDICT_ORDER: tuple[str, ...] = (
    "SUPPORTED",
    "PARTIALLY_SUPPORTED",
    "PENDING",
    "OVERREACH",
    "UNSUPPORTED_NEI",
    "CONTRADICTED",
)


def list_ui_resources() -> list[dict[str, Any]]:
    """Return MCP 2026-07-28 UI resource descriptors for Research Intelligence MCP Apps."""
    return [
        {
            "uri": UI_RESOURCE_URI,
            "name": "Research Intelligence Evidence Explorer",
            "description": (
                "Offline interactive HTML5 Evidence Explorer displaying workspace metadata, "
                "CG1..CG5 Capability Gates, Tiered Evidence source catalog "
                "(L1_FULLTEXT_SPAN, L2_ABSTRACT_ONLY, L3_METADATA_CITED, "
                "RETRACTED_BLOCKED, UNVERIFIED_BLOCKED), Claims & Entailment verdicts, "
                "and scrubbed PROV-O Provenance timeline."
            ),
            "mimeType": UI_RESOURCE_MIME,
            "_meta": {
                "ui": {
                    "prefersBorder": True,
                    "csp": {
                        "connectDomains": [],
                        "resourceDomains": [],
                        "frameDomains": [],
                        "baseUriDomains": [],
                    },
                },
                "com.google.antigravity/ui": {
                    "scrollable": True,
                },
            },
        }
    ]


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _scrub_text(value: Any, *, mask_emails: bool = False) -> str:
    if value is None:
        return ""
    cleaned = redact_secrets(_normalize_lf(str(value)))
    if mask_emails:
        cleaned = _EMAIL_MASK_RE.sub("[EMAIL_REDACTED]", cleaned)
    return cleaned


def _esc(value: Any, *, mask_emails: bool = False) -> str:
    """Scrub secrets and strictly HTML-escape untrusted workspace/paper text."""
    return html.escape(_scrub_text(value, mask_emails=mask_emails), quote=True)


def _safe_json_for_html(payload: Any) -> str:
    """Serialize JSON safely for inline ``<script type="application/json">`` embedding."""
    raw = json.dumps(
        sanitize_json_value(payload),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    # Escape HTML/script-breaking tokens so </script> or <script> can never appear verbatim.
    return (
        raw.replace("&", "\\u0026")
        .replace("</", "<\\/")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _format_authors(authors: list[CslAuthor] | None) -> str:
    if not authors:
        return "Unknown author"
    names: list[str] = []
    for author in authors[:4]:
        if author.literal:
            names.append(author.literal.strip())
        elif author.family and author.given:
            names.append(f"{author.family.strip()}, {author.given.strip()}")
        elif author.family:
            names.append(author.family.strip())
        elif author.given:
            names.append(author.given.strip())
    if not names:
        return "Unknown author"
    suffix = " et al." if len(authors) > 4 else ""
    return "; ".join(names) + suffix


def _extract_year(source: SourceRecord) -> str:
    issued = source.csl.issued
    if issued and issued.date_parts and issued.date_parts[0]:
        return str(issued.date_parts[0][0])
    return "n.d."


def _truncate(text: str, limit: int = 260) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


def _load_state_safe(ws: Workspace, workspace_id: str) -> WorkflowState:
    if not ws.state_path.is_file():
        return WorkflowState(workspace_id=workspace_id)
    try:
        return ws.load_state()
    except (ValidationError, ValueError, OSError):
        return WorkflowState(workspace_id=workspace_id)


def _load_catalog_safe(ws: Workspace) -> SourceCatalog:
    try:
        return ws.load_catalog()
    except (ValidationError, ValueError, OSError):
        return SourceCatalog()


def _load_evidence_rows(ws: Workspace) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        raw_items = read_jsonl(ws.evidence_path)
    except (ValueError, OSError):
        return rows
    for item in raw_items:
        try:
            ev = EvidenceUnit.model_validate(item)
            rows.append(
                {
                    "evidence_id": ev.evidence_id,
                    "source_id": ev.source_id,
                    "evidence_tier": ev.evidence_tier.value,
                    "kind": ev.kind,
                    "verbatim_quote": _scrub_text(ev.verbatim_quote),
                    "anchor_status": ev.anchor.anchor_status,
                    "anchor_verified": ev.anchor_verified,
                    "parser_engine": ev.anchor.parser_engine,
                    "page_no": ev.anchor.page_no,
                    "data_origin": ev.data_origin,
                }
            )
        except ValidationError:
            raw_anchor = item.get("anchor")
            anchor: dict[str, Any] = raw_anchor if isinstance(raw_anchor, dict) else {}
            rows.append(
                {
                    "evidence_id": _scrub_text(item.get("evidence_id", "ev-unknown")),
                    "source_id": _scrub_text(item.get("source_id", "src-unknown")),
                    "evidence_tier": _scrub_text(item.get("evidence_tier", "UNVERIFIED_BLOCKED")),
                    "kind": _scrub_text(item.get("kind", "quote")),
                    "verbatim_quote": _scrub_text(item.get("verbatim_quote", "")),
                    "anchor_status": _scrub_text(anchor.get("anchor_status", "mismatch")),
                    "anchor_verified": bool(item.get("anchor_verified", False)),
                    "parser_engine": _scrub_text(anchor.get("parser_engine", "unknown")),
                    "page_no": anchor.get("page_no"),
                    "data_origin": _scrub_text(item.get("data_origin", "literature_extracted")),
                }
            )
    return rows


def _load_claim_rows(ws: Workspace) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        raw_items = read_jsonl(ws.claims_path)
    except (ValueError, OSError):
        return rows
    for item in raw_items:
        try:
            claim = ClaimRecord.model_validate(item)
            rows.append(
                {
                    "claim_id": claim.claim_id,
                    "statement": _scrub_text(claim.statement),
                    "modality": claim.modality,
                    "strongest_evidence_tier": claim.strongest_evidence_tier.value,
                    "scope_caveats": [_scrub_text(c) for c in claim.scope_caveats],
                    "evidence_links": [
                        {
                            "evidence_id": lnk.evidence_id,
                            "relation": lnk.relation,
                            "evidence_tier": (
                                lnk.evidence_tier.value if lnk.evidence_tier is not None else None
                            ),
                        }
                        for lnk in claim.evidence_links
                    ],
                    "verdict": claim.entailment.status.value,
                    "deterministic_numbers_ok": claim.entailment.deterministic_numbers_ok,
                    "tier_overclaim_ok": claim.entailment.tier_overclaim_ok,
                    "overreach_flags": list(claim.entailment.overreach_flags),
                    "rationale": _scrub_text(claim.entailment.rationale or ""),
                    "verifier_model": _scrub_text(claim.entailment.verifier_model or ""),
                    "checked_at": claim.entailment.checked_at or "",
                }
            )
        except ValidationError:
            raw_ent = item.get("entailment")
            ent: dict[str, Any] = raw_ent if isinstance(raw_ent, dict) else {}
            raw_links = item.get("evidence_links")
            links = raw_links if isinstance(raw_links, list) else []
            rows.append(
                {
                    "claim_id": _scrub_text(item.get("claim_id", "clm-unknown")),
                    "statement": _scrub_text(item.get("statement", "")),
                    "modality": _scrub_text(item.get("modality", "descriptive")),
                    "strongest_evidence_tier": _scrub_text(
                        item.get("strongest_evidence_tier", "L3_METADATA_CITED")
                    ),
                    "scope_caveats": [
                        _scrub_text(c) for c in (item.get("scope_caveats") or [])
                    ],
                    "evidence_links": [
                        {
                            "evidence_id": _scrub_text(lnk.get("evidence_id", "")),
                            "relation": _scrub_text(lnk.get("relation", "supports")),
                            "evidence_tier": (
                                _scrub_text(lnk.get("evidence_tier"))
                                if lnk.get("evidence_tier")
                                else None
                            ),
                        }
                        for lnk in links
                        if isinstance(lnk, dict)
                    ],
                    "verdict": _scrub_text(ent.get("status", "PENDING")),
                    "deterministic_numbers_ok": bool(ent.get("deterministic_numbers_ok", True)),
                    "tier_overclaim_ok": bool(ent.get("tier_overclaim_ok", True)),
                    "overreach_flags": [
                        _scrub_text(f) for f in (ent.get("overreach_flags") or [])
                    ],
                    "rationale": _scrub_text(ent.get("rationale", "")),
                    "verifier_model": _scrub_text(ent.get("verifier_model", "")),
                    "checked_at": _scrub_text(ent.get("checked_at", "")),
                }
            )
    return rows


def _load_provenance_rows(ws: Workspace) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        raw_items = read_jsonl(ws.provenance_path)
    except (ValueError, OSError):
        return rows
    for item in raw_items:
        try:
            ev = ProvenanceEvent.model_validate(item)
            rows.append(
                {
                    "prov_id": ev.prov_id,
                    "timestamp": ev.timestamp,
                    "activity_type": ev.activity_type,
                    "tool_name": _scrub_text(ev.tool_name, mask_emails=True),
                    "tool_version": _scrub_text(ev.tool_version, mask_emails=True),
                    "agent_kind": ev.agent_kind,
                    "agent_id": _scrub_text(ev.agent_id, mask_emails=True),
                    "host_platform": ev.host_platform or "cli_local",
                    "model_id": _scrub_text(ev.model_id or "", mask_emails=True),
                    "llm_involved": ev.llm_involved,
                    "disclosure_category": ev.disclosure_category,
                    "human_verified": ev.human_verified,
                    "used_entity_ids": [
                        _scrub_text(e, mask_emails=True) for e in ev.used_entity_ids
                    ],
                    "generated_entity_ids": [
                        _scrub_text(e, mask_emails=True) for e in ev.generated_entity_ids
                    ],
                    "summary_note": _scrub_text(ev.summary_note or "", mask_emails=True),
                    "privacy_scrubbed": True,
                }
            )
        except ValidationError:
            # Defense-in-depth: scrub tainted/unvalidated provenance lines before display.
            rows.append(
                {
                    "prov_id": _scrub_text(item.get("prov_id", "prov-scrubbed"), mask_emails=True),
                    "timestamp": _scrub_text(item.get("timestamp", ""), mask_emails=True),
                    "activity_type": _scrub_text(
                        item.get("activity_type", "unknown"), mask_emails=True
                    ),
                    "tool_name": _scrub_text(item.get("tool_name", "unknown"), mask_emails=True),
                    "tool_version": _scrub_text(item.get("tool_version", ""), mask_emails=True),
                    "agent_kind": _scrub_text(
                        item.get("agent_kind", "deterministic_tool"), mask_emails=True
                    ),
                    "agent_id": _scrub_text(item.get("agent_id", "unknown"), mask_emails=True),
                    "host_platform": _scrub_text(
                        item.get("host_platform", "cli_local"), mask_emails=True
                    ),
                    "model_id": _scrub_text(item.get("model_id", ""), mask_emails=True),
                    "llm_involved": bool(item.get("llm_involved", False)),
                    "disclosure_category": _scrub_text(
                        item.get("disclosure_category", "none"), mask_emails=True
                    ),
                    "human_verified": bool(item.get("human_verified", False)),
                    "used_entity_ids": [
                        _scrub_text(e, mask_emails=True)
                        for e in (item.get("used_entity_ids") or [])
                    ],
                    "generated_entity_ids": [
                        _scrub_text(e, mask_emails=True)
                        for e in (item.get("generated_entity_ids") or [])
                    ],
                    "summary_note": _scrub_text(
                        item.get("summary_note", "[Redacted invalid provenance record]"),
                        mask_emails=True,
                    ),
                    "privacy_scrubbed": True,
                }
            )
    return rows


def _gate_tone(status: GateState) -> str:
    if status == GateState.PASS:
        return "pass"
    if status == GateState.FAIL:
        return "fail"
    if status == GateState.WAIVED_WITH_HUMAN_APPROVAL:
        return "waived"
    return "pending"


def _tier_tone(tier: str) -> str:
    mapping = {
        EvidenceTier.L1_FULLTEXT_SPAN.value: "tier-l1",
        EvidenceTier.L2_ABSTRACT_ONLY.value: "tier-l2",
        EvidenceTier.L3_METADATA_CITED.value: "tier-l3",
        EvidenceTier.RETRACTED_BLOCKED.value: "tier-retracted",
        EvidenceTier.UNVERIFIED_BLOCKED.value: "tier-unverified",
    }
    return mapping.get(tier, "tier-unverified")


def _verdict_tone(verdict: str) -> str:
    mapping = {
        "SUPPORTED": "verdict-pass",
        "PARTIALLY_SUPPORTED": "verdict-warn",
        "PENDING": "verdict-pending",
        "OVERREACH": "verdict-fail",
        "UNSUPPORTED_NEI": "verdict-fail",
        "CONTRADICTED": "verdict-fail",
    }
    return mapping.get(verdict, "verdict-pending")


def _render_gate_cards(state: WorkflowState) -> tuple[str, list[dict[str, Any]]]:
    cards: list[str] = []
    summary: list[dict[str, Any]] = []
    for gate_id, short_code, label in _GATE_METADATA:
        result = state.capability_gates.get(gate_id)
        tone = _gate_tone(result.status)
        checked_display = result.checked_at or "not checked"
        summary.append(
            {
                "gate_id": gate_id.value,
                "short": short_code,
                "status": result.status.value,
                "blocking_issues_count": result.blocking_issues_count,
                "checked_at": result.checked_at,
            }
        )
        cards.append(
            f'<article class="gate-card tone-{tone}" data-gate="{_esc(gate_id.value)}" '
            f'data-status="{_esc(result.status.value)}">'
            f'<div class="gate-top">'
            f'<span class="gate-short">{_esc(short_code)}</span>'
            f'<span class="badge status-{tone}">{_esc(result.status.value)}</span>'
            f"</div>"
            f'<div class="gate-id"><code>{_esc(gate_id.value)}</code></div>'
            f'<div class="gate-label">{_esc(label)}</div>'
            f'<div class="gate-meta">'
            f"<span>Issues: <strong>{result.blocking_issues_count}</strong></span>"
            f"<span>{_esc(checked_display)}</span>"
            f"</div>"
            f"</article>"
        )
    return "\n".join(cards), summary


def _render_truncation_notice(
    section: str,
    rendered_count: int,
    total_count: int,
    max_rows: int,
    *,
    latest_first: bool = False,
) -> str:
    if total_count <= rendered_count:
        return ""
    window_label = "latest" if latest_first else "first"
    return (
        f'<div class="truncation-notice" data-section="{_esc(section)}" '
        f'data-rendered="{rendered_count}" data-total="{total_count}">'
        f"Showing {window_label} <strong>{rendered_count}</strong> of "
        f"<strong>{total_count}</strong> {_esc(section)} records "
        f"(server-rendered window capped at {max_rows} rows to keep MCP Apps UI bounded; "
        f"use <code>query_evidence</code> for full-corpus queries)."
        "</div>"
    )


def _render_sources_section(
    catalog: SourceCatalog,
    evidence_count_by_source: dict[str, int],
    *,
    max_rows: int = DEFAULT_MAX_TABLE_ROWS,
) -> tuple[str, dict[str, int]]:
    total_sources = len(catalog.sources)
    tier_counts: dict[str, int] = {tier.value: 0 for tier in _ALL_EVIDENCE_TIERS}
    for src in catalog.sources:
        tier_val = src.evidence_tier.value
        tier_counts[tier_val] = tier_counts.get(tier_val, 0) + 1

    filter_buttons: list[str] = [
        f'<button type="button" class="chip active" data-tier-filter="ALL" aria-pressed="true">'
        f'ALL <span class="chip-count">{total_sources}</span></button>'
    ]
    for tier in _ALL_EVIDENCE_TIERS:
        tone = _tier_tone(tier.value)
        count = tier_counts[tier.value]
        filter_buttons.append(
            f'<button type="button" class="chip {tone}" '
            f'data-tier-filter="{_esc(tier.value)}" aria-pressed="false">'
            f'{_esc(tier.value)} <span class="chip-count">{count}</span></button>'
        )

    rendered_sources = catalog.sources[:max_rows]
    rows_html: list[str] = []
    for src in rendered_sources:
        tier_val = src.evidence_tier.value
        tone = _tier_tone(tier_val)
        doi = src.identifiers.doi or src.csl.DOI or ""
        authors_text = _format_authors(src.csl.author)
        year_text = _extract_year(src)
        venue_text = src.csl.container_title or src.csl.type
        ev_count = evidence_count_by_source.get(src.source_id, 0)
        search_blob = " ".join(
            part
            for part in (
                src.source_id,
                src.citekey,
                src.csl.title,
                authors_text,
                year_text,
                venue_text,
                doi,
                tier_val,
                " ".join(src.tags),
            )
            if part
        ).lower()

        blocked_banner = ""
        if tier_val == EvidenceTier.RETRACTED_BLOCKED.value:
            reason = src.verification.retraction_reason or "Retracted publication blocked"
            blocked_banner = (
                f'<div class="inline-alert tone-fail">BLOCKED: {_esc(reason)}</div>'
            )
        elif tier_val == EvidenceTier.UNVERIFIED_BLOCKED.value:
            blocked_banner = (
                '<div class="inline-alert tone-warn">'
                "BLOCKED: Source failed Layer A verification and cannot support claims."
                "</div>"
            )

        doi_html = f"<code>{_esc(doi)}</code>" if doi else '<span class="muted">—</span>'
        tags_html = (
            " ".join(f'<span class="tag">{_esc(tag)}</span>' for tag in src.tags[:5])
            if src.tags
            else ""
        )

        tags_block = f'<div class="tag-row">{tags_html}</div>' if tags_html else ""

        rows_html.append(
            f'<tr class="source-row" data-tier="{_esc(tier_val)}" '
            f'data-search="{_esc(search_blob)}">'
            f'<td class="col-id">'
            f'<div class="mono-primary"><code>{_esc(src.citekey)}</code></div>'
            f'<div class="mono-sub"><code>{_esc(src.source_id)}</code></div>'
            f"</td>"
            f'<td class="col-title">'
            f'<div class="item-title">{_esc(src.csl.title)}</div>'
            f'<div class="item-sub">{_esc(authors_text)} ({_esc(year_text)}) · '
            f"{_esc(venue_text)}</div>"
            f"{blocked_banner}"
            f"{tags_block}"
            f"</td>"
            f'<td><span class="badge {tone}">{_esc(tier_val)}</span></td>'
            f'<td class="col-verif">'
            f"<div><strong>{_esc(src.verification.status.value)}</strong></div>"
            f'<div class="mono-sub">retraction: {_esc(src.verification.retraction_status)} · '
            f"vor: {_esc(src.verification.vor_status)}</div>"
            f"</td>"
            f'<td class="col-doi">{doi_html}</td>'
            f'<td class="col-num">{ev_count}</td>'
            f"</tr>"
        )

    if not rows_html:
        rows_html.append(
            '<tr class="empty-row"><td colspan="6">No sources cataloged yet in '
            "<code>sources/catalog.json</code>.</td></tr>"
        )

    rendered_count = len(rendered_sources)
    truncation_html = _render_truncation_notice("sources", rendered_count, total_sources, max_rows)
    count_label = (
        f"{rendered_count} / {total_sources} shown"
        if total_sources <= max_rows
        else f"{rendered_count} / {total_sources} shown (window capped)"
    )

    section_html = (
        '<section class="panel" id="sources-panel" aria-labelledby="sources-heading">'
        '<div class="panel-head">'
        '<div><h2 id="sources-heading">Source Catalog &amp; Tiered Evidence</h2>'
        '<p class="panel-sub">Filter by verification tier (<code>L1</code>–<code>L3</code>) '
        "or fail-closed block status (<code>RETRACTED_BLOCKED</code> / "
        "<code>UNVERIFIED_BLOCKED</code>).</p></div>"
        f'<div class="count-pill" id="sources-visible-count" '
        f'data-total-count="{total_sources}">{count_label}</div>'
        "</div>"
        '<div class="toolbar">'
        f'<div class="chip-group" role="group" aria-label="Filter sources by tier">'
        f'{"".join(filter_buttons)}</div>'
        '<label class="search-wrap" for="source-search">'
        '<span class="sr-only">Search sources</span>'
        '<input id="source-search" type="search" '
        'placeholder="Search title, citekey, author, DOI, tag…" autocomplete="off">'
        "</label>"
        "</div>"
        f"{truncation_html}"
        '<div class="table-wrap">'
        '<table class="data-table" id="sources-table">'
        "<thead><tr>"
        "<th>Citekey / ID</th>"
        "<th>Bibliographic Record</th>"
        "<th>Evidence Tier</th>"
        "<th>Verification</th>"
        "<th>DOI</th>"
        '<th class="col-num">Evidence</th>'
        "</tr></thead>"
        f'<tbody id="sources-tbody">{"".join(rows_html)}</tbody>'
        "</table>"
        "</div>"
        "</section>"
    )
    return section_html, tier_counts


def _render_evidence_section(
    evidence_rows: list[dict[str, Any]],
    source_citekeys: dict[str, str],
    *,
    max_rows: int = DEFAULT_MAX_TABLE_ROWS,
) -> str:
    total_evidence = len(evidence_rows)
    rendered_evidence = evidence_rows[:max_rows]
    rows_html: list[str] = []
    for ev in rendered_evidence:
        tier = str(ev["evidence_tier"])
        tone = _tier_tone(tier)
        citekey = source_citekeys.get(str(ev["source_id"]), str(ev["source_id"]))
        anchor_state = "verified" if ev["anchor_verified"] else "unverified"
        anchor_tone = "status-pass" if ev["anchor_verified"] else "status-fail"
        origin_badge = (
            '<span class="badge status-fail">SYNTHETIC_DEMO</span>'
            if ev["data_origin"] == "synthetic_demo"
            else f'<span class="tag">{_esc(ev["data_origin"])}</span>'
        )
        page_label = f"p.{ev['page_no']}" if ev["page_no"] is not None else "—"
        rows_html.append(
            '<tr class="evidence-row">'
            f'<td class="col-id"><div class="mono-primary"><code>{_esc(ev["evidence_id"])}</code>'
            f'</div><div class="mono-sub"><code>{_esc(citekey)}</code></div></td>'
            f'<td><span class="badge {tone}">{_esc(tier)}</span> '
            f'<span class="tag">{_esc(ev["kind"])}</span> {origin_badge}</td>'
            f'<td class="quote-cell">{_esc(_truncate(str(ev["verbatim_quote"]), 240))}</td>'
            f'<td class="col-verif">'
            f'<span class="badge {anchor_tone}">{_esc(ev["anchor_status"])}</span>'
            f'<div class="mono-sub">{_esc(ev["parser_engine"])} · {_esc(page_label)} · '
            f"{_esc(anchor_state)}</div>"
            f"</td>"
            "</tr>"
        )

    if not rows_html:
        rows_html.append(
            '<tr class="empty-row"><td colspan="4">No evidence units recorded in '
            "<code>knowledge/evidence.jsonl</code>.</td></tr>"
        )

    rendered_count = len(rendered_evidence)
    truncation_html = _render_truncation_notice(
        "evidence", rendered_count, total_evidence, max_rows
    )
    count_label = (
        f"{total_evidence} unit(s)"
        if total_evidence <= max_rows
        else f"{rendered_count} / {total_evidence} unit(s) shown"
    )

    return (
        '<section class="panel" id="evidence-panel" aria-labelledby="evidence-heading">'
        '<div class="panel-head">'
        '<div><h2 id="evidence-heading">Anchored Evidence Units</h2>'
        '<p class="panel-sub">Deterministic quote/table spans from '
        "<code>knowledge/evidence.jsonl</code>.</p></div>"
        f'<div class="count-pill">{count_label}</div>'
        "</div>"
        f"{truncation_html}"
        '<div class="table-wrap">'
        '<table class="data-table">'
        "<thead><tr>"
        "<th>Evidence / Source</th>"
        "<th>Tier &amp; Origin</th>"
        "<th>Verbatim Quote</th>"
        "<th>Anchor</th>"
        "</tr></thead>"
        f'<tbody>{"".join(rows_html)}</tbody>'
        "</table>"
        "</div>"
        "</section>"
    )


def _render_claims_section(
    claim_rows: list[dict[str, Any]],
    evidence_to_source: dict[str, str],
    source_citekeys: dict[str, str],
    *,
    max_rows: int = DEFAULT_MAX_TABLE_ROWS,
) -> tuple[str, dict[str, int]]:
    total_claims = len(claim_rows)
    verdict_counts: dict[str, int] = {v: 0 for v in _VERDICT_ORDER}
    for claim in claim_rows:
        v = str(claim["verdict"])
        verdict_counts[v] = verdict_counts.get(v, 0) + 1

    filter_buttons: list[str] = [
        f'<button type="button" class="chip active" data-verdict-filter="ALL" aria-pressed="true">'
        f'ALL <span class="chip-count">{total_claims}</span></button>'
    ]
    for verdict in _VERDICT_ORDER:
        cnt = verdict_counts.get(verdict, 0)
        tone = _verdict_tone(verdict)
        filter_buttons.append(
            f'<button type="button" class="chip {tone}" '
            f'data-verdict-filter="{_esc(verdict)}" aria-pressed="false">'
            f'{_esc(verdict)} <span class="chip-count">{cnt}</span></button>'
        )

    rendered_claims = claim_rows[:max_rows]
    rows_html: list[str] = []
    for claim in rendered_claims:
        verdict = str(claim["verdict"])
        v_tone = _verdict_tone(verdict)
        tier = str(claim["strongest_evidence_tier"])
        t_tone = _tier_tone(tier)

        links_html_parts: list[str] = []
        for lnk in claim["evidence_links"]:
            ev_id = str(lnk["evidence_id"])
            rel = str(lnk["relation"])
            src_id = evidence_to_source.get(ev_id, "")
            ck = source_citekeys.get(src_id, src_id)
            label = f"{ev_id} ({ck})" if ck else ev_id
            links_html_parts.append(
                f'<div class="link-pill"><span class="rel-tag">{_esc(rel)}</span> '
                f"<code>{_esc(label)}</code></div>"
            )

        caveats_html = ""
        if claim["scope_caveats"]:
            caveat_items = "".join(
                f"<li>{_esc(c)}</li>" for c in claim["scope_caveats"]
            )
            caveats_html = f'<ul class="caveat-list">{caveat_items}</ul>'

        flags_html = ""
        if claim["overreach_flags"]:
            flags_html = (
                '<div class="flag-row">'
                + " ".join(
                    f'<span class="badge verdict-fail">{_esc(flag)}</span>'
                    for flag in claim["overreach_flags"]
                )
                + "</div>"
            )

        checks_line = (
            f"numbers_ok={str(bool(claim['deterministic_numbers_ok'])).lower()} · "
            f"tier_ok={str(bool(claim['tier_overclaim_ok'])).lower()}"
        )
        verifier_line = (
            f" · verifier={claim['verifier_model']}" if claim["verifier_model"] else ""
        )
        rationale_html = (
            f'<div class="rationale">{_esc(claim["rationale"])}</div>'
            if claim["rationale"]
            else '<div class="muted">Awaiting Layer B rationale.</div>'
        )

        rows_html.append(
            f'<tr class="claim-row" data-verdict="{_esc(verdict)}">'
            f'<td class="col-id">'
            f'<div class="mono-primary"><code>{_esc(claim["claim_id"])}</code></div>'
            f'<div class="mono-sub">{_esc(claim["modality"])}</div>'
            f"</td>"
            f'<td class="col-title">'
            f'<div class="item-title">{_esc(claim["statement"])}</div>'
            f"{caveats_html}"
            f"</td>"
            f'<td><span class="badge {t_tone}">{_esc(tier)}</span></td>'
            f'<td class="col-links">{"".join(links_html_parts)}</td>'
            f'<td class="col-verdict">'
            f'<div><span class="badge {v_tone}">{_esc(verdict)}</span></div>'
            f'<div class="mono-sub">{_esc(checks_line + verifier_line)}</div>'
            f"{flags_html}"
            f"{rationale_html}"
            f"</td>"
            f"</tr>"
        )

    if not rows_html:
        rows_html.append(
            '<tr class="empty-row"><td colspan="5">No claims recorded yet in '
            "<code>knowledge/claims.jsonl</code>.</td></tr>"
        )

    rendered_count = len(rendered_claims)
    truncation_html = _render_truncation_notice("claims", rendered_count, total_claims, max_rows)
    count_label = (
        f"{rendered_count} / {total_claims} shown"
        if total_claims <= max_rows
        else f"{rendered_count} / {total_claims} shown (window capped)"
    )

    section_html = (
        '<section class="panel" id="claims-panel" aria-labelledby="claims-heading">'
        '<div class="panel-head">'
        '<div><h2 id="claims-heading">Claims &amp; Layer B Entailment Verdicts</h2>'
        '<p class="panel-sub">Atomic claims linked to verified evidence units with '
        "overreach and entailment statuses.</p></div>"
        f'<div class="count-pill" id="claims-visible-count" '
        f'data-total-count="{total_claims}">{count_label}</div>'
        "</div>"
        '<div class="toolbar">'
        f'<div class="chip-group" role="group" aria-label="Filter claims by verdict">'
        f'{"".join(filter_buttons)}</div>'
        "</div>"
        f"{truncation_html}"
        '<div class="table-wrap">'
        '<table class="data-table" id="claims-table">'
        "<thead><tr>"
        "<th>Claim / Modality</th>"
        "<th>Statement &amp; Caveats</th>"
        "<th>Strongest Tier</th>"
        "<th>Evidence Links</th>"
        "<th>Entailment Verdict</th>"
        "</tr></thead>"
        f'<tbody id="claims-tbody">{"".join(rows_html)}</tbody>'
        "</table>"
        "</div>"
        "</section>"
    )
    return section_html, verdict_counts


def _render_provenance_section(
    prov_rows: list[dict[str, Any]],
    *,
    max_rows: int = DEFAULT_MAX_TABLE_ROWS,
) -> str:
    total_prov = len(prov_rows)
    rendered_prov = list(reversed(prov_rows[-max_rows:])) if prov_rows else []
    items_html: list[str] = []
    # Display most recent first within the bounded render window
    for ev in rendered_prov:
        llm_badge = (
            f'<span class="badge status-waived">LLM: {_esc(ev["disclosure_category"])}</span>'
            if ev["llm_involved"]
            else '<span class="badge status-pass">deterministic</span>'
        )
        verified_badge = (
            '<span class="tag">human_verified</span>'
            if ev["human_verified"]
            else ""
        )
        model_meta = f" · model={ev['model_id']}" if ev["model_id"] else ""
        io_parts: list[str] = []
        if ev["used_entity_ids"]:
            io_parts.append("used: " + ", ".join(ev["used_entity_ids"][:6]))
        if ev["generated_entity_ids"]:
            io_parts.append("generated: " + ", ".join(ev["generated_entity_ids"][:6]))
        io_line = (
            f'<div class="mono-sub">{_esc(" -> ".join(io_parts))}</div>'
            if io_parts
            else ""
        )
        note_html = (
            f'<div class="prov-note">{_esc(ev["summary_note"])}</div>'
            if ev["summary_note"]
            else ""
        )
        items_html.append(
            '<li class="timeline-item">'
            '<div class="timeline-dot" aria-hidden="true"></div>'
            '<div class="timeline-card">'
            '<div class="timeline-head">'
            f'<span class="mono-primary"><code>{_esc(ev["activity_type"])}</code></span>'
            f"{llm_badge} {verified_badge}"
            f'<span class="timeline-ts">{_esc(ev["timestamp"])}</span>'
            "</div>"
            '<div class="mono-sub">'
            f'<code>{_esc(ev["prov_id"])}</code> · '
            f'{_esc(ev["tool_name"])} ({_esc(ev["tool_version"])}) · '
            f'{_esc(ev["agent_kind"])}:{_esc(ev["agent_id"])} @ {_esc(ev["host_platform"])}'
            f"{_esc(model_meta)}"
            "</div>"
            f"{io_line}"
            f"{note_html}"
            "</div>"
            "</li>"
        )

    if not items_html:
        items_html.append(
            '<li class="timeline-empty">No scrubbed provenance events recorded yet in '
            "<code>logs/provenance.jsonl</code>.</li>"
        )

    llm_count = sum(1 for ev in prov_rows if ev["llm_involved"])
    truncation_html = _render_truncation_notice(
        "provenance", len(rendered_prov), total_prov, max_rows, latest_first=True
    )
    return (
        '<section class="panel" id="provenance-panel" aria-labelledby="provenance-heading">'
        '<div class="panel-head">'
        '<div><h2 id="provenance-heading">Scrubbed PROV-O Provenance Timeline</h2>'
        '<p class="panel-sub">Privacy-scrubbed audit ledger from '
        "<code>logs/provenance.jsonl</code> (zero secrets, emails, PII, or cache reads).</p></div>"
        f'<div class="count-pill">{total_prov} event(s) · {llm_count} LLM</div>'
        "</div>"
        f"{truncation_html}"
        f'<ol class="timeline">{"".join(items_html)}</ol>'
        "</section>"
    )


_EVIDENCE_EXPLORER_TEMPLATE_PATH = (
    Path(__file__).resolve().parent / "assets" / "evidence_explorer.html"
)
_TEMPLATE_TOKEN_RE = re.compile(r"__RI_[A-Z0-9_]+__")


@functools.lru_cache(maxsize=1)
def _load_evidence_explorer_template() -> str:
    """Load the static Evidence Explorer HTML5/CSS/JS template from package assets."""
    return _EVIDENCE_EXPLORER_TEMPLATE_PATH.read_text(encoding="utf-8")


def render_evidence_explorer_html(
    workspace_root: Path | str,
    *,
    allowed_workspace_root: Path | str | None = None,
    max_rows_per_section: int = DEFAULT_MAX_TABLE_ROWS,
) -> str:
    """Render a self-contained offline HTML5 MCP App Evidence Explorer for ``workspace_root``."""
    max_rows = int(max_rows_per_section)
    if max_rows < 1:
        raise ValueError(f"max_rows_per_section must be >= 1, got {max_rows_per_section}.")

    if allowed_workspace_root is not None:
        from research_intel.mcp.tools import open_confined_workspace

        ws = open_confined_workspace(
            workspace_root,
            allowed_workspace_root=allowed_workspace_root,
        )
    else:
        ws = Workspace.open(workspace_root)
    config = ws.load_config()
    state = _load_state_safe(ws, config.workspace_id)
    catalog = _load_catalog_safe(ws)
    evidence_rows = _load_evidence_rows(ws)
    claim_rows = _load_claim_rows(ws)
    provenance_rows = _load_provenance_rows(ws)

    evidence_count_by_source: dict[str, int] = {}
    evidence_to_source: dict[str, str] = {}
    for ev in evidence_rows:
        src_id = str(ev["source_id"])
        evidence_count_by_source[src_id] = evidence_count_by_source.get(src_id, 0) + 1
        evidence_to_source[str(ev["evidence_id"])] = src_id

    source_citekeys = {src.source_id: src.citekey for src in catalog.sources}

    gate_cards_html, gates_summary = _render_gate_cards(state)
    sources_section_html, tier_counts = _render_sources_section(
        catalog,
        evidence_count_by_source,
        max_rows=max_rows,
    )
    evidence_section_html = _render_evidence_section(
        evidence_rows,
        source_citekeys,
        max_rows=max_rows,
    )
    claims_section_html, verdict_counts = _render_claims_section(
        claim_rows,
        evidence_to_source,
        source_citekeys,
        max_rows=max_rows,
    )
    provenance_section_html = _render_provenance_section(
        provenance_rows,
        max_rows=max_rows,
    )

    blocked_total = (
        tier_counts.get(EvidenceTier.RETRACTED_BLOCKED.value, 0)
        + tier_counts.get(EvidenceTier.UNVERIFIED_BLOCKED.value, 0)
    )
    pack = config.active_pack
    pack_stage_pill = (
        f'<span class="meta-pill">Stage: <code>{_esc(state.pack_stage.current_stage)}</code></span>'
        if state.pack_stage is not None
        else ""
    )

    embedded_summary = {
        "resource_uri": UI_RESOURCE_URI,
        "workspace_id": config.workspace_id,
        "title": _scrub_text(config.title),
        "active_pack": {
            "pack_id": pack.pack_id,
            "pack_version": pack.pack_version,
            "rules_file": pack.rules_file,
        },
        "locale": config.locale,
        "capability_gates": gates_summary,
        "counts": {
            "sources": len(catalog.sources),
            "tier_counts": tier_counts,
            "evidence_units": len(evidence_rows),
            "claims": len(claim_rows),
            "verdict_counts": verdict_counts,
            "provenance_events": len(provenance_rows),
        },
        "render_limits": {
            "max_rows_per_section": max_rows,
            "truncated": {
                "sources": len(catalog.sources) > max_rows,
                "evidence_units": len(evidence_rows) > max_rows,
                "claims": len(claim_rows) > max_rows,
                "provenance_events": len(provenance_rows) > max_rows,
            },
        },
    }
    safe_json_blob = _safe_json_for_html(embedded_summary)
    lang = "tr" if config.locale == "tr" else "en"

    replacements: dict[str, str] = {
        "__RI_LANG__": lang,
        "__RI_TITLE__": _esc(config.title),
        "__RI_WORKSPACE_ID__": _esc(config.workspace_id),
        "__RI_PACK_ID__": _esc(pack.pack_id),
        "__RI_PACK_VERSION__": _esc(pack.pack_version),
        "__RI_ENGINE_VERSION__": _esc(__version__),
        "__RI_LOCALE__": _esc(config.locale),
        "__RI_PROJECT_TYPE__": _esc(config.project_type),
        "__RI_PACK_STAGE_PILL__": pack_stage_pill,
        "__RI_KPI_SOURCES__": str(len(catalog.sources)),
        "__RI_KPI_BLOCKED__": str(blocked_total),
        "__RI_KPI_EVIDENCE__": str(len(evidence_rows)),
        "__RI_KPI_CLAIMS__": str(len(claim_rows)),
        "__RI_KPI_PROVENANCE__": str(len(provenance_rows)),
        "__RI_GATE_CARDS__": gate_cards_html,
        "__RI_SOURCES_SECTION__": sources_section_html,
        "__RI_EVIDENCE_SECTION__": evidence_section_html,
        "__RI_CLAIMS_SECTION__": claims_section_html,
        "__RI_PROVENANCE_SECTION__": provenance_section_html,
        "__RI_SAFE_JSON_BLOB__": safe_json_blob,
    }
    template = _load_evidence_explorer_template()
    document = _TEMPLATE_TOKEN_RE.sub(lambda m: replacements.get(m.group(0), m.group(0)), template)
    return _normalize_lf(document)


__all__ = [
    "DEFAULT_MAX_TABLE_ROWS",
    "UI_RESOURCE_MIME",
    "UI_RESOURCE_URI",
    "list_ui_resources",
    "render_evidence_explorer_html",
]
