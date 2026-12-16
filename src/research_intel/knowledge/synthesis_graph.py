"""Argument & Contradiction Knowledge Graph validation, persistence, and Markdown/Mermaid rendering.

Zero-dependency (beyond core Pydantic v2) deterministic helper module so Host Agents can:
1. Validate structured synthesis graphs against real workspace ``knowledge/evidence.jsonl`` and
   ``knowledge/claims.jsonl`` records (fail-closed on any fabricated or missing ID).
2. Persist validated graphs atomically to ``knowledge/synthesis_graph.json`` with a scrubbed
   ``ProvenanceEvent`` (``activity_type="claim_synthesize"``).
3. Render clean Turkish/English Markdown Contradiction & Research Gap reports with an HTML-free
   Mermaid ``flowchart LR`` diagram.

Runnable directly via::

    python -m research_intel.knowledge.synthesis_graph \\
        --workspace DIR (--input FILE | --stdin) [--render-md OUT_MD] [--json]
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from research_intel.core.cli_envelope import emit_result
from research_intel.core.io_utils import (
    configure_utf8_stdio,
    load_structured_input,
    read_json,
    sha256_bytes,
    write_text_utf8,
)
from research_intel.core.provenance import record_event
from research_intel.core.security import assert_clean_provenance
from research_intel.core.workspace import Workspace
from research_intel.knowledge.store import OrphanReferenceError, load_claims, load_evidence
from research_intel.schemas.common import (
    SCHEMA_VERSION,
    CliMessage,
    ExitCode,
    IsoDatetime,
    utc_now_iso,
)
from research_intel.schemas.provenance import HostPlatform, ProvenanceEvent

RelationType = Literal["SUPPORTS", "CONTRADICTS", "QUALIFIES", "EXTENDS"]

DifferenceAxis = Literal[
    "sample",
    "method",
    "instrument",
    "geography",
    "time_period",
    "definition",
    "other",
]

GapPriority = Literal["high", "medium", "low"]

RenderLocale = Literal["bilingual", "tr", "en"]

SYNTHESIS_GRAPH_FILENAME = "synthesis_graph.json"

_PRIORITY_RANK: dict[GapPriority, int] = {"high": 0, "medium": 1, "low": 2}

_PRIORITY_LABELS: dict[RenderLocale, dict[GapPriority, str]] = {
    "bilingual": {
        "high": "`high` / Yüksek",
        "medium": "`medium` / Orta",
        "low": "`low` / Düşük",
    },
    "tr": {
        "high": "Yüksek (`high`)",
        "medium": "Orta (`medium`)",
        "low": "Düşük (`low`)",
    },
    "en": {
        "high": "High (`high`)",
        "medium": "Medium (`medium`)",
        "low": "Low (`low`)",
    },
}

_AXIS_LABELS_TR: dict[str, str] = {
    "sample": "örneklem",
    "method": "yöntem",
    "instrument": "ölçüm aracı",
    "geography": "coğrafya",
    "time_period": "zaman aralığı",
    "definition": "tanım",
    "other": "diğer",
}

_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
_WHITESPACE_RE = re.compile(r"\s+")
_MERMAID_ID_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_]")


def _strip_non_empty(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be a non-empty string.")
    return cleaned


def _strip_id_list(values: list[str], field_name: str) -> list[str]:
    out: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"All items in {field_name} must be non-empty strings.")
        out.append(item.strip())
    return out


class SynthesisEdge(BaseModel):
    """Directed epistemic relationship between two grounded claim/evidence nodes."""

    model_config = ConfigDict(extra="forbid")

    edge_id: str = Field(..., min_length=1, max_length=128)
    from_id: str = Field(..., min_length=1, max_length=128)
    to_id: str = Field(..., min_length=1, max_length=128)
    relation: RelationType
    reason: str = Field(..., min_length=1, max_length=2000)
    difference_axis: DifferenceAxis | None = None
    evidence_ids: list[str] = Field(default_factory=list)

    @field_validator("edge_id", "from_id", "to_id", "reason")
    @classmethod
    def _validate_non_empty_text(cls, value: str, info: Any) -> str:
        return _strip_non_empty(value, str(info.field_name))

    @field_validator("evidence_ids")
    @classmethod
    def _validate_evidence_ids(cls, values: list[str]) -> list[str]:
        return _strip_id_list(values, "evidence_ids")


class ResearchGap(BaseModel):
    """Evidence-grounded literature gap with prioritization for synthesis & study design."""

    model_config = ConfigDict(extra="forbid")

    gap_id: str = Field(..., min_length=1, max_length=128)
    statement: str = Field(..., min_length=1, max_length=2000)
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    priority: GapPriority = "medium"

    @field_validator("gap_id", "statement")
    @classmethod
    def _validate_non_empty_text(cls, value: str, info: Any) -> str:
        return _strip_non_empty(value, str(info.field_name))

    @field_validator("supporting_evidence_ids")
    @classmethod
    def _validate_supporting_evidence_ids(cls, values: list[str]) -> list[str]:
        return _strip_id_list(values, "supporting_evidence_ids")


class SynthesisGraph(BaseModel):
    """Canonical ``knowledge/synthesis_graph.json`` container (schema v2.0.0)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    updated_at: IsoDatetime = Field(default_factory=utc_now_iso)
    themes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[SynthesisEdge] = Field(default_factory=list)
    gaps: list[ResearchGap] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_unique_ids(self) -> SynthesisGraph:
        seen_edges: set[str] = set()
        for edge in self.edges:
            if edge.edge_id in seen_edges:
                raise ValueError(f"Duplicate edge_id in synthesis graph: {edge.edge_id!r}")
            seen_edges.add(edge.edge_id)

        seen_gaps: set[str] = set()
        for gap in self.gaps:
            if gap.gap_id in seen_gaps:
                raise ValueError(f"Duplicate gap_id in synthesis graph: {gap.gap_id!r}")
            seen_gaps.add(gap.gap_id)

        return self


def synthesis_graph_path(ws: Workspace) -> Path:
    """Return canonical path ``knowledge/synthesis_graph.json`` for ``ws``."""
    return ws.knowledge_dir / SYNTHESIS_GRAPH_FILENAME


def load_synthesis_graph(ws: Workspace) -> SynthesisGraph | None:
    """Load and validate ``knowledge/synthesis_graph.json`` if present, else ``None``."""
    path = synthesis_graph_path(ws)
    if not path.is_file():
        return None
    return SynthesisGraph.model_validate(read_json(path))


def _check_node_id(
    node_id: str,
    *,
    location: str,
    valid_claim_ids: set[str],
    valid_evidence_ids: set[str],
    errors: list[str],
    referenced_ids: set[str],
) -> None:
    if node_id.startswith("ev-"):
        if node_id not in valid_evidence_ids:
            errors.append(
                f"{location} references missing evidence_id {node_id!r} "
                "(not in knowledge/evidence.jsonl)"
            )
            return
    elif node_id.startswith("clm-"):
        if node_id not in valid_claim_ids:
            errors.append(
                f"{location} references missing claim_id {node_id!r} "
                "(not in knowledge/claims.jsonl)"
            )
            return
    elif node_id not in valid_claim_ids and node_id not in valid_evidence_ids:
        errors.append(
            f"{location} references unknown claim/evidence ID {node_id!r} "
            "(not in knowledge/claims.jsonl or knowledge/evidence.jsonl)"
        )
        return
    referenced_ids.add(node_id)


def _check_evidence_id(
    ev_id: str,
    *,
    location: str,
    valid_evidence_ids: set[str],
    errors: list[str],
    referenced_ids: set[str],
) -> None:
    if ev_id not in valid_evidence_ids:
        errors.append(
            f"{location} references missing evidence_id {ev_id!r} "
            "(not in knowledge/evidence.jsonl)"
        )
        return
    referenced_ids.add(ev_id)


def _check_claim_id(
    clm_id: str,
    *,
    location: str,
    valid_claim_ids: set[str],
    errors: list[str],
    referenced_ids: set[str],
) -> None:
    if clm_id not in valid_claim_ids:
        errors.append(
            f"{location} references missing claim_id {clm_id!r} "
            "(not in knowledge/claims.jsonl)"
        )
        return
    referenced_ids.add(clm_id)


def _validate_theme_references(
    themes: list[dict[str, Any]],
    *,
    valid_claim_ids: set[str],
    valid_evidence_ids: set[str],
    errors: list[str],
    referenced_ids: set[str],
) -> None:
    for idx, theme in enumerate(themes):
        if not isinstance(theme, dict):
            errors.append(f"themes[{idx}] must be a JSON object")
            continue
        theme_label = str(theme.get("theme_id") or theme.get("id") or f"themes[{idx}]")

        for key in ("evidence_ids", "supporting_evidence_ids"):
            if key in theme and theme[key] is not None:
                raw_ids = theme[key]
                if not isinstance(raw_ids, list):
                    errors.append(f"theme {theme_label!r}.{key} must be a list of strings")
                    continue
                for ev_id in raw_ids:
                    if not isinstance(ev_id, str) or not ev_id.strip():
                        errors.append(f"theme {theme_label!r}.{key} contains invalid ID {ev_id!r}")
                        continue
                    _check_evidence_id(
                        ev_id.strip(),
                        location=f"theme {theme_label!r}.{key}",
                        valid_evidence_ids=valid_evidence_ids,
                        errors=errors,
                        referenced_ids=referenced_ids,
                    )

        if "evidence_id" in theme and theme["evidence_id"] is not None:
            raw_ev = theme["evidence_id"]
            if not isinstance(raw_ev, str) or not raw_ev.strip():
                errors.append(f"theme {theme_label!r}.evidence_id contains invalid ID {raw_ev!r}")
            else:
                _check_evidence_id(
                    raw_ev.strip(),
                    location=f"theme {theme_label!r}.evidence_id",
                    valid_evidence_ids=valid_evidence_ids,
                    errors=errors,
                    referenced_ids=referenced_ids,
                )

        if "claim_ids" in theme and theme["claim_ids"] is not None:
            raw_claims = theme["claim_ids"]
            if not isinstance(raw_claims, list):
                errors.append(f"theme {theme_label!r}.claim_ids must be a list of strings")
            else:
                for clm_id in raw_claims:
                    if not isinstance(clm_id, str) or not clm_id.strip():
                        errors.append(
                            f"theme {theme_label!r}.claim_ids contains invalid ID {clm_id!r}"
                        )
                        continue
                    _check_claim_id(
                        clm_id.strip(),
                        location=f"theme {theme_label!r}.claim_ids",
                        valid_claim_ids=valid_claim_ids,
                        errors=errors,
                        referenced_ids=referenced_ids,
                    )

        if "claim_id" in theme and theme["claim_id"] is not None:
            raw_clm = theme["claim_id"]
            if not isinstance(raw_clm, str) or not raw_clm.strip():
                errors.append(f"theme {theme_label!r}.claim_id contains invalid ID {raw_clm!r}")
            else:
                _check_claim_id(
                    raw_clm.strip(),
                    location=f"theme {theme_label!r}.claim_id",
                    valid_claim_ids=valid_claim_ids,
                    errors=errors,
                    referenced_ids=referenced_ids,
                )


def _validate_graph_references(ws: Workspace, graph: SynthesisGraph) -> list[str]:
    """Verify every referenced claim_id and evidence_id exists in the workspace stores.

    Returns the sorted list of unique verified entity IDs referenced by ``graph``.
    Raises ``OrphanReferenceError`` (a ``ValueError`` subclass) on any missing/fabricated ID.
    """
    valid_evidence_ids = {ev.evidence_id for ev in load_evidence(ws)}
    valid_claim_ids = {clm.claim_id for clm in load_claims(ws)}

    errors: list[str] = []
    referenced_ids: set[str] = set()

    for edge in graph.edges:
        _check_node_id(
            edge.from_id,
            location=f"edge {edge.edge_id!r}.from_id",
            valid_claim_ids=valid_claim_ids,
            valid_evidence_ids=valid_evidence_ids,
            errors=errors,
            referenced_ids=referenced_ids,
        )
        _check_node_id(
            edge.to_id,
            location=f"edge {edge.edge_id!r}.to_id",
            valid_claim_ids=valid_claim_ids,
            valid_evidence_ids=valid_evidence_ids,
            errors=errors,
            referenced_ids=referenced_ids,
        )
        for ev_id in edge.evidence_ids:
            _check_evidence_id(
                ev_id,
                location=f"edge {edge.edge_id!r}.evidence_ids",
                valid_evidence_ids=valid_evidence_ids,
                errors=errors,
                referenced_ids=referenced_ids,
            )

    for gap in graph.gaps:
        for ev_id in gap.supporting_evidence_ids:
            _check_evidence_id(
                ev_id,
                location=f"gap {gap.gap_id!r}.supporting_evidence_ids",
                valid_evidence_ids=valid_evidence_ids,
                errors=errors,
                referenced_ids=referenced_ids,
            )

    _validate_theme_references(
        graph.themes,
        valid_claim_ids=valid_claim_ids,
        valid_evidence_ids=valid_evidence_ids,
        errors=errors,
        referenced_ids=referenced_ids,
    )

    if errors:
        raise OrphanReferenceError(
            "SynthesisGraph fail-closed reference validation failed (zero hallucinated links): "
            + "; ".join(errors),
            code="ORPHAN_SYNTHESIS_REFERENCE",
            exit_code=ExitCode.GATE_BLOCKED,
        )

    return sorted(referenced_ids)


def _validate_and_save_graph_with_prov(
    ws: Workspace,
    payload: dict[str, Any] | SynthesisGraph,
    *,
    llm_involved: bool = False,
    model_id: str | None = None,
    host_platform: HostPlatform | None = None,
    agent_id: str | None = None,
    human_verified: bool = False,
) -> tuple[SynthesisGraph, ProvenanceEvent, Path]:
    """Validate ``payload``, persist ``knowledge/synthesis_graph.json``, and log provenance."""
    graph = (
        payload
        if isinstance(payload, SynthesisGraph)
        else SynthesisGraph.model_validate(payload)
    )
    referenced_ids = _validate_graph_references(ws, graph)

    contradictions_count = sum(1 for e in graph.edges if e.relation == "CONTRADICTS")
    qualifies_count = sum(1 for e in graph.edges if e.relation == "QUALIFIES")
    resolved_agent_kind = "llm_model" if llm_involved else "deterministic_tool"
    resolved_agent_id = (
        agent_id
        or (model_id if llm_involved and model_id else None)
        or ("host-agent" if llm_involved else "ri-cli")
    )
    disclosure_category = "summarization_assist" if llm_involved else "none"
    summary_note = (
        f"Saved synthesis graph (themes={len(graph.themes)}, edges={len(graph.edges)}, "
        f"contradictions={contradictions_count}, qualifies={qualifies_count}, "
        f"gaps={len(graph.gaps)})."
    )

    # Pre-check provenance cleanliness before writing any file on disk (fail-closed atomicity).
    assert_clean_provenance(
        {
            "tool_name": "research_intel.knowledge.synthesis_graph",
            "agent_id": resolved_agent_id,
            "model_id": model_id,
            "used_entity_ids": referenced_ids,
            "generated_entity_ids": ["synthesis-graph"],
            "was_derived_from": referenced_ids,
            "summary_note": summary_note,
        }
    )

    serialized = (
        json.dumps(graph.model_dump(mode="json", by_alias=True), ensure_ascii=False, indent=2)
        + "\n"
    )
    output_digest = sha256_bytes(serialized.encode("utf-8"))
    out_path = write_text_utf8(synthesis_graph_path(ws), serialized)

    prov = record_event(
        ws,
        activity_type="claim_synthesize",
        tool_name="research_intel.knowledge.synthesis_graph",
        agent_kind=resolved_agent_kind,
        agent_id=resolved_agent_id,
        host_platform=host_platform or "cli_local",
        model_id=model_id,
        used_entity_ids=referenced_ids,
        generated_entity_ids=["synthesis-graph"],
        was_derived_from=referenced_ids,
        output_sha256=output_digest,
        llm_involved=llm_involved,
        disclosure_category=disclosure_category,
        human_verified=human_verified,
        summary_note=summary_note,
    )
    return graph, prov, out_path


def validate_and_save_graph(
    ws: Workspace,
    payload: dict[str, Any] | SynthesisGraph,
    *,
    llm_involved: bool = False,
    model_id: str | None = None,
    host_platform: HostPlatform | None = None,
    agent_id: str | None = None,
    human_verified: bool = False,
) -> SynthesisGraph:
    """Deterministically validate all claim/evidence IDs, save ``knowledge/synthesis_graph.json``,
    and record a scrubbed ``ProvenanceEvent`` (``activity_type="claim_synthesize"``).
    """
    graph, _, _ = _validate_and_save_graph_with_prov(
        ws,
        payload,
        llm_involved=llm_involved,
        model_id=model_id,
        host_platform=host_platform,
        agent_id=agent_id,
        human_verified=human_verified,
    )
    return graph


def _sanitize_md_cell(value: Any) -> str:
    """Escape Markdown table cell text cleanly with zero HTML tags and single-line spacing."""
    text = str(value) if value is not None else ""
    text = _HTML_TAG_RE.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text.replace("|", "\\|")


def _format_id_codes(ids: list[str]) -> str:
    if not ids:
        return "—"
    return ", ".join(f"`{_sanitize_md_cell(item)}`" for item in ids)


def _format_axis(axis: DifferenceAxis | None, locale: RenderLocale) -> str:
    if axis is None:
        return "—"
    tr_label = _AXIS_LABELS_TR.get(axis, axis)
    if locale == "tr":
        return f"{tr_label} (`{axis}`)"
    if locale == "en":
        return f"`{axis}`"
    return f"`{axis}` ({tr_label})"


def _sanitize_mermaid_label(raw: str, *, max_len: int = 72) -> str:
    """Produce a guaranteed HTML-free, double-quote-safe Mermaid label."""
    text = _HTML_TAG_RE.sub(" ", raw)
    text = text.replace("<", " ").replace(">", " ")
    text = text.replace('"', "'").replace("|", "/").replace(";", ",").replace("#", "")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 3].rstrip() + "..."
    return text or "node"


def _build_mermaid_node_ids(node_ids: list[str]) -> dict[str, str]:
    """Map arbitrary claim/evidence IDs to unique, keyword-safe Mermaid identifiers."""
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for raw_id in node_ids:
        if raw_id in mapping:
            continue
        base = "id_" + (_MERMAID_ID_UNSAFE_RE.sub("_", raw_id).strip("_") or "node")
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate)
        mapping[raw_id] = candidate
    return mapping


def _render_mermaid_flowchart(
    graph: SynthesisGraph,
    *,
    locale: RenderLocale,
    node_labels: dict[str, str] | None = None,
) -> list[str]:
    """Render a clean HTML-free Mermaid ``flowchart LR`` code block."""
    lines: list[str] = ["```mermaid", "flowchart LR"]
    if not graph.edges:
        empty_label = {
            "bilingual": "Henüz sentez kenarı yok / No synthesis edges recorded",
            "tr": "Henüz sentez kenarı yok",
            "en": "No synthesis edges recorded",
        }[locale]
        lines.append(f'    id_empty["{_sanitize_mermaid_label(empty_label)}"]')
        lines.append("```")
        return lines

    ordered_nodes: list[str] = []
    seen_nodes: set[str] = set()
    for edge in graph.edges:
        for node_id in (edge.from_id, edge.to_id):
            if node_id not in seen_nodes:
                seen_nodes.add(node_id)
                ordered_nodes.append(node_id)

    mermaid_ids = _build_mermaid_node_ids(ordered_nodes)
    labels_map = node_labels or {}

    for node_id in ordered_nodes:
        mid = mermaid_ids[node_id]
        raw_label = labels_map.get(node_id, node_id)
        if raw_label != node_id:
            display = f"{node_id}: {raw_label}"
        else:
            display = node_id
        lines.append(f'    {mid}["{_sanitize_mermaid_label(display)}"]')

    for edge in graph.edges:
        src_mid = mermaid_ids[edge.from_id]
        dst_mid = mermaid_ids[edge.to_id]
        edge_label = (
            f"{edge.relation} ({edge.difference_axis})"
            if edge.difference_axis
            else edge.relation
        )
        safe_edge_label = _sanitize_mermaid_label(edge_label, max_len=48)
        arrow = "-.->" if edge.relation in ("CONTRADICTS", "QUALIFIES") else "-->"
        lines.append(f'    {src_mid} {arrow}|"{safe_edge_label}"| {dst_mid}')

    lines.append("```")
    return lines


def render_contradiction_matrix_md(
    graph: SynthesisGraph,
    *,
    locale: RenderLocale = "bilingual",
    node_labels: dict[str, str] | None = None,
) -> str:
    """Render a Turkish/English Markdown Contradiction & Gap Report + HTML-free Mermaid graph."""
    conflict_order = {"CONTRADICTS": 0, "QUALIFIES": 1}
    conflict_edges = sorted(
        (e for e in graph.edges if e.relation in ("CONTRADICTS", "QUALIFIES")),
        key=lambda e: (conflict_order[e.relation], e.edge_id),
    )
    support_edges = sorted(
        (e for e in graph.edges if e.relation in ("SUPPORTS", "EXTENDS")),
        key=lambda e: (0 if e.relation == "SUPPORTS" else 1, e.edge_id),
    )
    sorted_gaps = sorted(
        graph.gaps,
        key=lambda g: (_PRIORITY_RANK[g.priority], g.gap_id),
    )

    headings = {
        "bilingual": {
            "title": (
                "# Çelişki Matrisi ve Araştırma Boşlukları / "
                "Contradiction Matrix & Research Gaps"
            ),
            "themes": "## Temalar / Themes",
            "matrix": "## Çelişki ve Sınırlandırma Matrisi / Contradiction & Qualification Matrix",
            "support": (
                "## Destekleyici ve Genişletici İlişkiler / "
                "Supporting & Extending Relations"
            ),
            "gaps": "## Öncelikli Araştırma Boşlukları / Prioritized Research Gaps",
            "diagram": "## Argüman ve Çelişki Grafiği / Argument & Contradiction Graph",
            "no_conflicts": (
                "_Kayıtlı `CONTRADICTS` veya `QUALIFIES` ilişkisi bulunmamaktadır. / "
                "No `CONTRADICTS` or `QUALIFIES` edges recorded._"
            ),
            "no_gaps": (
                "_Kayıtlı araştırma boşluğu bulunmamaktadır. / No research gaps recorded._"
            ),
        },
        "tr": {
            "title": "# Çelişki Matrisi ve Araştırma Boşlukları",
            "themes": "## Temalar",
            "matrix": "## Çelişki ve Sınırlandırma Matrisi",
            "support": "## Destekleyici ve Genişletici İlişkiler",
            "gaps": "## Öncelikli Araştırma Boşlukları",
            "diagram": "## Argüman ve Çelişki Grafiği",
            "no_conflicts": "_Kayıtlı `CONTRADICTS` veya `QUALIFIES` ilişkisi bulunmamaktadır._",
            "no_gaps": "_Kayıtlı araştırma boşluğu bulunmamaktadır._",
        },
        "en": {
            "title": "# Contradiction Matrix & Research Gaps",
            "themes": "## Themes",
            "matrix": "## Contradiction & Qualification Matrix",
            "support": "## Supporting & Extending Relations",
            "gaps": "## Prioritized Research Gaps",
            "diagram": "## Argument & Contradiction Graph",
            "no_conflicts": "_No `CONTRADICTS` or `QUALIFIES` edges recorded._",
            "no_gaps": "_No research gaps recorded._",
        },
    }[locale]

    lines: list[str] = [
        headings["title"],
        "",
        f"- **Schema Version:** `{graph.schema_version}`",
        f"- **Updated At / Güncelleme:** `{graph.updated_at}`"
        if locale == "bilingual"
        else (
            f"- **Güncelleme:** `{graph.updated_at}`"
            if locale == "tr"
            else f"- **Updated At:** `{graph.updated_at}`"
        ),
        (
            f"- **Özet / Summary:** {len(graph.themes)} tema/themes · "
            f"{len(graph.edges)} ilişki/edges ({len(conflict_edges)} çelişki-sınırlandırma / "
            f"contradicts-qualifies) · {len(graph.gaps)} araştırma boşluğu/gaps"
            if locale == "bilingual"
            else (
                f"- **Özet:** {len(graph.themes)} tema · {len(graph.edges)} ilişki "
                f"({len(conflict_edges)} çelişki/sınırlandırma) · {len(graph.gaps)} boşluk"
                if locale == "tr"
                else f"- **Summary:** {len(graph.themes)} themes · {len(graph.edges)} edges "
                f"({len(conflict_edges)} contradicts/qualifies) · {len(graph.gaps)} gaps"
            )
        ),
        "",
    ]

    if graph.themes:
        lines.extend([headings["themes"], ""])
        for idx, theme in enumerate(graph.themes, start=1):
            label = _sanitize_md_cell(
                theme.get("title")
                or theme.get("name")
                or theme.get("label")
                or theme.get("theme_id")
                or theme.get("id")
                or f"Theme {idx}"
            )
            tid = theme.get("theme_id") or theme.get("id")
            summary = _sanitize_md_cell(theme.get("summary") or theme.get("description") or "")
            prefix = f"**{label}** (`{_sanitize_md_cell(tid)}`)" if tid else f"**{label}**"
            lines.append(f"- {prefix}: {summary}" if summary else f"- {prefix}")
        lines.append("")

    # Contradiction & Qualification Matrix
    lines.extend([headings["matrix"], ""])
    if conflict_edges:
        if locale == "bilingual":
            header = (
                "| Edge ID | Kaynak / From | Hedef / To | İlişki / Relation | "
                "Farklılık Ekseni / Difference Axis | Gerekçe / Reason | Kanıtlar / Evidence IDs |"
            )
        elif locale == "tr":
            header = (
                "| Kenar ID | Kaynak | Hedef | İlişki | Farklılık Ekseni | Gerekçe | Kanıtlar |"
            )
        else:
            header = (
                "| Edge ID | From | To | Relation | Difference Axis | Reason | Evidence IDs |"
            )
        lines.extend([header, "| --- | --- | --- | --- | --- | --- | --- |"])
        for edge in conflict_edges:
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{_sanitize_md_cell(edge.edge_id)}`",
                        f"`{_sanitize_md_cell(edge.from_id)}`",
                        f"`{_sanitize_md_cell(edge.to_id)}`",
                        f"**{edge.relation}**",
                        _format_axis(edge.difference_axis, locale),
                        _sanitize_md_cell(edge.reason),
                        _format_id_codes(edge.evidence_ids),
                    ]
                )
                + " |"
            )
    else:
        lines.append(headings["no_conflicts"])
    lines.append("")

    # Supporting & Extending Relations (included when present)
    if support_edges:
        lines.extend([headings["support"], ""])
        if locale == "bilingual":
            sup_header = (
                "| Edge ID | Kaynak / From | Hedef / To | İlişki / Relation | "
                "Gerekçe / Reason | Kanıtlar / Evidence IDs |"
            )
        elif locale == "tr":
            sup_header = "| Kenar ID | Kaynak | Hedef | İlişki | Gerekçe | Kanıtlar |"
        else:
            sup_header = "| Edge ID | From | To | Relation | Reason | Evidence IDs |"
        lines.extend([sup_header, "| --- | --- | --- | --- | --- | --- |"])
        for edge in support_edges:
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{_sanitize_md_cell(edge.edge_id)}`",
                        f"`{_sanitize_md_cell(edge.from_id)}`",
                        f"`{_sanitize_md_cell(edge.to_id)}`",
                        f"`{edge.relation}`",
                        _sanitize_md_cell(edge.reason),
                        _format_id_codes(edge.evidence_ids),
                    ]
                )
                + " |"
            )
        lines.append("")

    # Prioritized Research Gaps
    lines.extend([headings["gaps"], ""])
    if sorted_gaps:
        if locale == "bilingual":
            gap_header = (
                "| Öncelik / Priority | Gap ID | Boşluk İfadesi / Gap Statement | "
                "Dayanak Kanıtlar / Supporting Evidence IDs |"
            )
        elif locale == "tr":
            gap_header = "| Öncelik | Boşluk ID | Boşluk İfadesi | Dayanak Kanıtlar |"
        else:
            gap_header = "| Priority | Gap ID | Gap Statement | Supporting Evidence IDs |"
        lines.extend([gap_header, "| --- | --- | --- | --- |"])
        prio_labels = _PRIORITY_LABELS[locale]
        for gap in sorted_gaps:
            lines.append(
                "| "
                + " | ".join(
                    [
                        prio_labels[gap.priority],
                        f"`{_sanitize_md_cell(gap.gap_id)}`",
                        _sanitize_md_cell(gap.statement),
                        _format_id_codes(gap.supporting_evidence_ids),
                    ]
                )
                + " |"
            )
    else:
        lines.append(headings["no_gaps"])
    lines.append("")

    # Mermaid flowchart LR diagram (guaranteed HTML-free)
    lines.extend([headings["diagram"], ""])
    lines.extend(_render_mermaid_flowchart(graph, locale=locale, node_labels=node_labels))
    lines.append("")

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Construct CLI parser for ``python -m research_intel.knowledge.synthesis_graph``."""
    parser = argparse.ArgumentParser(
        prog="python -m research_intel.knowledge.synthesis_graph",
        description=(
            "Validate, persist, and render Argument & Contradiction Synthesis Graphs "
            "against grounded workspace evidence/claims (PowerShell 5.1 UTF-8 safe)."
        ),
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="Path to Research Intelligence workspace (defaults to auto-discovery from cwd).",
    )
    parser.add_argument(
        "--input",
        default=None,
        help="UTF-8 JSON/YAML synthesis graph payload file (or '-' for stdin).",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read UTF-8 JSON/YAML synthesis graph payload from stdin.",
    )
    parser.add_argument(
        "--render-md",
        default=None,
        help="Optional output path to write Markdown Contradiction Matrix + Mermaid diagram.",
    )
    parser.add_argument(
        "--locale",
        choices=["bilingual", "tr", "en"],
        default="bilingual",
        help="Markdown report language mode when --render-md is set (default: bilingual).",
    )
    parser.add_argument(
        "--llm-involved",
        action="store_true",
        help="Record llm_involved=True in logs/provenance.jsonl (default: False).",
    )
    parser.add_argument(
        "--model-id",
        default=None,
        help="Optional LLM model identifier recorded in provenance when --llm-involved is set.",
    )
    parser.add_argument(
        "--host-platform",
        choices=["claude_code", "openai_codex", "google_antigravity", "cli_local"],
        default=None,
        help="Optional host platform recorded in provenance.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit canonical CliEnvelope JSON on stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python -m research_intel.knowledge.synthesis_graph``."""
    configure_utf8_stdio()
    command = "research_intel.knowledge.synthesis_graph"
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(args.json)

    try:
        ws = Workspace.open(args.workspace)
    except FileNotFoundError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="WORKSPACE_NOT_FOUND",
                    message=str(exc),
                    remediation="Run 'ri init' or pass '--workspace <dir>'.",
                )
            ],
        )

    cfg = ws.load_config()
    has_input = args.input is not None or bool(args.stdin)
    prov_id: str | None = None
    graph_path = synthesis_graph_path(ws)

    if has_input:
        try:
            payload = load_structured_input(args.input, bool(args.stdin))
        except (FileNotFoundError, ValueError) as exc:
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
            )

        if not isinstance(payload, dict):
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="SynthesisGraph payload must be a JSON object.",
                    )
                ],
            )

        try:
            graph, prov, graph_path = _validate_and_save_graph_with_prov(
                ws,
                payload,
                llm_involved=bool(args.llm_involved),
                model_id=args.model_id,
                host_platform=args.host_platform,
            )
            prov_id = prov.prov_id
        except OrphanReferenceError as exc:
            return emit_result(
                command,
                ok=False,
                exit_code=exc.exit_code,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[CliMessage(code=exc.code, message=str(exc))],
            )
        except (ValidationError, ValueError) as exc:
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[CliMessage(code="SYNTHESIS_GRAPH_VALIDATION_ERROR", message=str(exc))],
            )
    elif args.render_md is not None:
        existing = load_synthesis_graph(ws)
        if existing is None:
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[
                    CliMessage(
                        code="SYNTHESIS_GRAPH_NOT_FOUND",
                        message=(
                            f"No saved synthesis graph found at {graph_path}; "
                            "provide --input FILE or --stdin."
                        ),
                    )
                ],
            )
        graph = existing
    else:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="Structured input requires --input <file> or --stdin.",
                )
            ],
        )

    rendered_md_path: str | None = None
    if args.render_md is not None:
        md_content = render_contradiction_matrix_md(graph, locale=args.locale)
        out_md = write_text_utf8(Path(args.render_md).resolve(), md_content)
        rendered_md_path = str(out_md)

    contradictions_count = sum(1 for e in graph.edges if e.relation == "CONTRADICTS")
    qualifies_count = sum(1 for e in graph.edges if e.relation == "QUALIFIES")

    return emit_result(
        command,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=prov_id,
        data={
            "graph_path": str(graph_path),
            "rendered_md_path": rendered_md_path,
            "themes_count": len(graph.themes),
            "edges_count": len(graph.edges),
            "contradictions_count": contradictions_count,
            "qualifies_count": qualifies_count,
            "gaps_count": len(graph.gaps),
            "graph": graph.model_dump(mode="json", by_alias=True),
        },
    )


__all__ = [
    "DifferenceAxis",
    "GapPriority",
    "RelationType",
    "RenderLocale",
    "ResearchGap",
    "SYNTHESIS_GRAPH_FILENAME",
    "SynthesisEdge",
    "SynthesisGraph",
    "build_parser",
    "load_synthesis_graph",
    "main",
    "render_contradiction_matrix_md",
    "synthesis_graph_path",
    "validate_and_save_graph",
]


if __name__ == "__main__":
    raise SystemExit(main())
