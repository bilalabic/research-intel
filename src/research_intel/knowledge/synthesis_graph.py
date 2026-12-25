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
from collections import deque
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
    EvidenceTier,
    ExitCode,
    IsoDatetime,
    utc_now_iso,
)
from research_intel.schemas.provenance import (
    AgentKind,
    DisclosureCategory,
    HostPlatform,
    ProvenanceEvent,
)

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

_MULTI_CHAR_HTML_TAGS = (
    "abbr|address|article|aside|audio|bdi|bdo|blockquote|body|br|button|canvas|"
    "caption|cite|code|col|colgroup|data|dd|del|details|dfn|dialog|div|dl|dt|em|embed|"
    "fieldset|figcaption|figure|footer|form|h[1-6]|head|header|hr|html|iframe|img|"
    "input|ins|kbd|label|legend|li|link|main|map|mark|meta|meter|nav|noscript|object|"
    "ol|optgroup|option|output|param|picture|pre|progress|rp|rt|ruby|samp|script|"
    "section|select|small|source|span|strong|style|sub|summary|sup|svg|table|tbody|td|"
    "template|textarea|tfoot|th|thead|time|title|tr|track|ul|var|video|wbr"
)
_HTML_TAG_RE = re.compile(
    rf"</?(?:"
    rf"(?:a|b|i|p|q|s|u)(?:\s*/|\s+[A-Za-z_:][A-Za-z0-9:._-]*\s*=[^<>]*)?"
    rf"|(?:{_MULTI_CHAR_HTML_TAGS})\b(?:\s+[^<>]*)?/?"
    rf"|[A-Za-z][A-Za-z0-9_-]*:[A-Za-z0-9_-]+(?:\s+[^<>]*)?/?"
    rf"|[A-Za-z][A-Za-z0-9_-]*(?:\s+[A-Za-z_:][A-Za-z0-9:._-]*\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))+\s*/?"
    rf"|[A-Za-z][A-Za-z0-9_-]*\s*/"
    rf")>",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_MERMAID_ID_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_]")
_NODE_ID_LITERAL_RE = re.compile(r"^(?:ev|clm)-[A-Za-z0-9_-]+$")
_THEME_SKIP_LITERAL_KEYS: frozenset[str] = frozenset({"theme_id", "id", "edge_id", "gap_id"})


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


def _find_support_cycles(edges: list[SynthesisEdge]) -> list[list[str]]:
    """Detect directed cycles over SUPPORTS/EXTENDS edges via iterative Tarjan SCC."""
    adj: dict[str, list[str]] = {}
    nodes: set[str] = set()
    for edge in edges:
        if edge.relation in ("SUPPORTS", "EXTENDS"):
            adj.setdefault(edge.from_id, []).append(edge.to_id)
            nodes.add(edge.from_id)
            nodes.add(edge.to_id)
    if not nodes:
        return []

    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    cycles: list[list[str]] = []

    for start in sorted(nodes):
        if start in indices:
            continue
        call_stack: list[tuple[str, int]] = [(start, 0)]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        tarjan_stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, child_idx = call_stack[-1]
            neighbors = adj.get(v, [])
            if child_idx < len(neighbors):
                call_stack[-1] = (v, child_idx + 1)
                w = neighbors[child_idx]
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    tarjan_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[v])
                if lowlink[v] == indices[v]:
                    scc: list[str] = []
                    while True:
                        w = tarjan_stack.pop()
                        on_stack.remove(w)
                        scc.append(w)
                        if w == v:
                            break
                    if len(scc) >= 2:
                        cycles.append(sorted(scc))
    return sorted(cycles)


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

    @model_validator(mode="after")
    def _validate_edge_epistemics(self) -> SynthesisEdge:
        if self.from_id == self.to_id:
            raise ValueError(
                f"Self-loop is forbidden in synthesis edge {self.edge_id!r}: "
                f"{self.from_id!r} -> {self.to_id!r}."
            )
        if self.from_id.startswith("clm-") and self.to_id.startswith("ev-"):
            raise ValueError(
                f"Inverted epistemic edge {self.edge_id!r}: claim {self.from_id!r} "
                f"cannot point to raw evidence {self.to_id!r}."
            )
        return self


class ResearchGap(BaseModel):
    """Evidence-grounded literature gap with prioritization for synthesis & study design."""

    model_config = ConfigDict(extra="forbid")

    gap_id: str = Field(..., min_length=1, max_length=128)
    statement: str = Field(..., min_length=1, max_length=2000)
    supporting_evidence_ids: list[str] = Field(..., min_length=1)
    priority: GapPriority = "medium"

    @field_validator("gap_id", "statement")
    @classmethod
    def _validate_non_empty_text(cls, value: str, info: Any) -> str:
        return _strip_non_empty(value, str(info.field_name))

    @field_validator("supporting_evidence_ids")
    @classmethod
    def _validate_supporting_evidence_ids(cls, values: list[str]) -> list[str]:
        cleaned = _strip_id_list(values, "supporting_evidence_ids")
        if not cleaned:
            raise ValueError(
                "supporting_evidence_ids must contain at least one grounded evidence_id."
            )
        return cleaned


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
        pair_relations: dict[frozenset[str], set[RelationType]] = {}
        for edge in self.edges:
            if edge.edge_id in seen_edges:
                raise ValueError(f"Duplicate edge_id in synthesis graph: {edge.edge_id!r}")
            seen_edges.add(edge.edge_id)
            pair = frozenset((edge.from_id, edge.to_id))
            rels = pair_relations.setdefault(pair, set())
            rels.add(edge.relation)
            if "SUPPORTS" in rels and "CONTRADICTS" in rels:
                raise ValueError(
                    f"Contradictory parallel edges on node pair {sorted(pair)}: "
                    "cannot contain both SUPPORTS and CONTRADICTS."
                )

        cycles = _find_support_cycles(self.edges)
        if cycles:
            formatted = "; ".join(" -> ".join(c) for c in cycles)
            raise ValueError(
                f"Circular support cycle detected in synthesis graph (Tarjan SCC): {formatted}"
            )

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


def build_workspace_node_labels(ws: Workspace) -> dict[str, str]:
    """Build ``{node_id: human_label}`` mapping from workspace claims and evidence stores."""
    labels: dict[str, str] = {}
    for clm in load_claims(ws):
        if clm.statement:
            labels[clm.claim_id] = clm.statement
    for ev in load_evidence(ws):
        if ev.verbatim_quote:
            labels[ev.evidence_id] = ev.verbatim_quote
    return labels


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


def _validate_theme_node_recursive(
    obj: Any,
    *,
    path_label: str,
    valid_claim_ids: set[str],
    valid_evidence_ids: set[str],
    valid_source_ids: set[str],
    errors: list[str],
    referenced_ids: set[str],
) -> None:
    if isinstance(obj, dict):
        for key, val in obj.items():
            if val is None:
                continue
            loc = f"{path_label}.{key}"
            if key in ("evidence_ids", "supporting_evidence_ids"):
                if not isinstance(val, list):
                    errors.append(f"{loc} must be a list of strings")
                    continue
                for ev_id in val:
                    if not isinstance(ev_id, str) or not ev_id.strip():
                        errors.append(f"{loc} contains invalid ID {ev_id!r}")
                        continue
                    _check_evidence_id(
                        ev_id.strip(),
                        location=loc,
                        valid_evidence_ids=valid_evidence_ids,
                        errors=errors,
                        referenced_ids=referenced_ids,
                    )
            elif key == "evidence_id":
                if not isinstance(val, str) or not val.strip():
                    errors.append(f"{loc} contains invalid ID {val!r}")
                else:
                    _check_evidence_id(
                        val.strip(),
                        location=loc,
                        valid_evidence_ids=valid_evidence_ids,
                        errors=errors,
                        referenced_ids=referenced_ids,
                    )
            elif key == "claim_ids":
                if not isinstance(val, list):
                    errors.append(f"{loc} must be a list of strings")
                    continue
                for clm_id in val:
                    if not isinstance(clm_id, str) or not clm_id.strip():
                        errors.append(f"{loc} contains invalid ID {clm_id!r}")
                        continue
                    _check_claim_id(
                        clm_id.strip(),
                        location=loc,
                        valid_claim_ids=valid_claim_ids,
                        errors=errors,
                        referenced_ids=referenced_ids,
                    )
            elif key == "claim_id":
                if not isinstance(val, str) or not val.strip():
                    errors.append(f"{loc} contains invalid ID {val!r}")
                else:
                    _check_claim_id(
                        val.strip(),
                        location=loc,
                        valid_claim_ids=valid_claim_ids,
                        errors=errors,
                        referenced_ids=referenced_ids,
                    )
            elif key in ("node_ids", "from_ids", "to_ids"):
                if not isinstance(val, list):
                    errors.append(f"{loc} must be a list of strings")
                    continue
                for nid in val:
                    if not isinstance(nid, str) or not nid.strip():
                        errors.append(f"{loc} contains invalid ID {nid!r}")
                        continue
                    _check_node_id(
                        nid.strip(),
                        location=loc,
                        valid_claim_ids=valid_claim_ids,
                        valid_evidence_ids=valid_evidence_ids,
                        errors=errors,
                        referenced_ids=referenced_ids,
                    )
            elif key in ("node_id", "from_id", "to_id"):
                if not isinstance(val, str) or not val.strip():
                    errors.append(f"{loc} contains invalid ID {val!r}")
                else:
                    _check_node_id(
                        val.strip(),
                        location=loc,
                        valid_claim_ids=valid_claim_ids,
                        valid_evidence_ids=valid_evidence_ids,
                        errors=errors,
                        referenced_ids=referenced_ids,
                    )
            elif key == "source_ids":
                if not isinstance(val, list):
                    errors.append(f"{loc} must be a list of strings")
                    continue
                for sid in val:
                    if not isinstance(sid, str) or not sid.strip():
                        errors.append(f"{loc} contains invalid source_id {sid!r}")
                        continue
                    if valid_source_ids and sid.strip() not in valid_source_ids:
                        errors.append(
                            f"{loc} references missing source_id {sid.strip()!r} "
                            "(not in sources/catalog.json)"
                        )
            elif key == "source_id":
                if not isinstance(val, str) or not val.strip():
                    errors.append(f"{loc} contains invalid source_id {val!r}")
                elif valid_source_ids and val.strip() not in valid_source_ids:
                    errors.append(
                        f"{loc} references missing source_id {val.strip()!r} "
                        "(not in sources/catalog.json)"
                    )
            elif isinstance(val, (dict, list)):
                _validate_theme_node_recursive(
                    val,
                    path_label=loc,
                    valid_claim_ids=valid_claim_ids,
                    valid_evidence_ids=valid_evidence_ids,
                    valid_source_ids=valid_source_ids,
                    errors=errors,
                    referenced_ids=referenced_ids,
                )
            elif isinstance(val, str) and key not in _THEME_SKIP_LITERAL_KEYS:
                stripped = val.strip()
                if _NODE_ID_LITERAL_RE.match(stripped):
                    _check_node_id(
                        stripped,
                        location=loc,
                        valid_claim_ids=valid_claim_ids,
                        valid_evidence_ids=valid_evidence_ids,
                        errors=errors,
                        referenced_ids=referenced_ids,
                    )
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            loc = f"{path_label}[{idx}]"
            if isinstance(item, (dict, list)):
                _validate_theme_node_recursive(
                    item,
                    path_label=loc,
                    valid_claim_ids=valid_claim_ids,
                    valid_evidence_ids=valid_evidence_ids,
                    valid_source_ids=valid_source_ids,
                    errors=errors,
                    referenced_ids=referenced_ids,
                )
            elif isinstance(item, str):
                stripped = item.strip()
                if _NODE_ID_LITERAL_RE.match(stripped):
                    _check_node_id(
                        stripped,
                        location=loc,
                        valid_claim_ids=valid_claim_ids,
                        valid_evidence_ids=valid_evidence_ids,
                        errors=errors,
                        referenced_ids=referenced_ids,
                    )


def _validate_theme_references(
    themes: list[dict[str, Any]],
    *,
    valid_claim_ids: set[str],
    valid_evidence_ids: set[str],
    valid_source_ids: set[str],
    errors: list[str],
    referenced_ids: set[str],
) -> None:
    for idx, theme in enumerate(themes):
        if not isinstance(theme, dict):
            errors.append(f"themes[{idx}] must be a JSON object")
            continue
        theme_label = str(theme.get("theme_id") or theme.get("id") or f"themes[{idx}]")
        _validate_theme_node_recursive(
            theme,
            path_label=f"theme {theme_label!r}",
            valid_claim_ids=valid_claim_ids,
            valid_evidence_ids=valid_evidence_ids,
            valid_source_ids=valid_source_ids,
            errors=errors,
            referenced_ids=referenced_ids,
        )


def _validate_graph_references(ws: Workspace, graph: SynthesisGraph) -> list[str]:
    """Verify every referenced claim/evidence ID exists, is non-retracted, and non-synthetic.

    Returns the sorted list of unique verified entity IDs referenced by ``graph``.
    Raises ``OrphanReferenceError`` (a ``ValueError`` subclass, exit code 4) on any violation.
    """
    evidence_list = load_evidence(ws)
    claims_list = load_claims(ws)
    catalog = ws.load_catalog()

    evidence_by_id = {ev.evidence_id: ev for ev in evidence_list}
    claims_by_id = {clm.claim_id: clm for clm in claims_list}
    sources_by_id = {src.source_id: src for src in catalog.sources}

    valid_evidence_ids = set(evidence_by_id)
    valid_claim_ids = set(claims_by_id)
    valid_source_ids = set(sources_by_id)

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
        if edge.from_id in claims_by_id and edge.to_id in evidence_by_id:
            errors.append(
                f"edge {edge.edge_id!r}: inverted epistemic direction "
                f"(claim {edge.from_id!r} -> evidence {edge.to_id!r})"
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
        if not gap.supporting_evidence_ids:
            errors.append(f"gap {gap.gap_id!r} has empty supporting_evidence_ids")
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
        valid_source_ids=valid_source_ids,
        errors=errors,
        referenced_ids=referenced_ids,
    )

    def _source_retracted_blocked(source_id: str) -> bool:
        src = sources_by_id.get(source_id)
        if src is None:
            return False
        if src.verification.allow_retracted_as_subject:
            return False
        return (
            src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
            or src.verification.retraction_status == "retracted"
            or src.lifecycle_status == "blocked_retracted"
        )

    def _source_is_synthetic(source_id: str) -> bool:
        src = sources_by_id.get(source_id)
        return src is not None and "synthetic_demo" in src.tags

    # Fail-closed against retracted & synthetic_demo nodes referenced anywhere in the graph
    for node_id in sorted(referenced_ids):
        if node_id in evidence_by_id:
            ev = evidence_by_id[node_id]
            if ev.data_origin == "synthetic_demo" or _source_is_synthetic(ev.source_id):
                errors.append(
                    f"synthesis graph references synthetic_demo evidence {node_id!r} "
                    f"(source {ev.source_id!r})"
                )
            if _source_retracted_blocked(ev.source_id):
                errors.append(
                    f"synthesis graph references retracted evidence {node_id!r} "
                    f"(retracted source {ev.source_id!r})"
                )
        elif node_id in claims_by_id:
            clm = claims_by_id[node_id]
            if "synthetic_as_real" in clm.entailment.overreach_flags:
                errors.append(
                    f"synthesis graph references claim {node_id!r} flagged synthetic_as_real"
                )
            for link in clm.evidence_links:
                ev_linked = evidence_by_id.get(link.evidence_id)
                if ev_linked is None:
                    continue
                if ev_linked.data_origin == "synthetic_demo" or _source_is_synthetic(
                    ev_linked.source_id
                ):
                    errors.append(
                        f"synthesis graph references claim {node_id!r} backed by "
                        f"synthetic_demo evidence {ev_linked.evidence_id!r}"
                    )
                if _source_retracted_blocked(ev_linked.source_id):
                    errors.append(
                        f"synthesis graph references claim {node_id!r} backed by "
                        f"retracted source {ev_linked.source_id!r}"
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
    resolved_agent_kind: AgentKind = "llm_model" if llm_involved else "deterministic_tool"
    resolved_agent_id = (
        agent_id
        or (model_id if llm_involved and model_id else None)
        or ("host-agent" if llm_involved else "ri-cli")
    )
    disclosure_category: DisclosureCategory = (
        "summarization_assist" if llm_involved else "none"
    )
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
    """Produce a guaranteed HTML-free, quote-safe, backslash-safe Mermaid label."""
    text = _HTML_TAG_RE.sub(" ", raw)
    text = text.replace("<", " ").replace(">", " ")
    text = (
        text.replace("\\", "/")
        .replace('"', "'")
        .replace("`", "'")
        .replace("|", "/")
        .replace(";", ",")
        .replace("#", "")
    )
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 3].rstrip(" \\") + "..."
    text = text.rstrip("\\").strip()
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


# ---------------------------------------------------------------------------
# Pure-Python Deterministic Graph Analytics & Proactive Retraction SPOF Engine
# ---------------------------------------------------------------------------


def _compute_brandes_betweenness(
    nodes: list[str],
    adj: dict[str, list[str]],
    *,
    directed: bool = False,
    normalized: bool = True,
) -> dict[str, float]:
    """Exact unweighted Brandes (2001) betweenness centrality in O(V(V+E))."""
    n = len(nodes)
    cb: dict[str, float] = {v: 0.0 for v in nodes}
    if n <= 2:
        return cb

    for s in nodes:
        stack: list[str] = []
        pred: dict[str, list[str]] = {w: [] for w in nodes}
        sigma: dict[str, int] = {w: 0 for w in nodes}
        sigma[s] = 1
        dist: dict[str, int] = {w: -1 for w in nodes}
        dist[s] = 0
        queue: deque[str] = deque([s])

        while queue:
            v = queue.popleft()
            stack.append(v)
            dv = dist[v]
            for w in adj.get(v, ()):
                if dist[w] < 0:
                    queue.append(w)
                    dist[w] = dv + 1
                if dist[w] == dv + 1:
                    sigma[w] += sigma[v]
                    pred[w].append(v)

        delta: dict[str, float] = {w: 0.0 for w in nodes}
        while stack:
            w = stack.pop()
            sw = sigma[w]
            if sw > 0:
                coeff = (1.0 + delta[w]) / float(sw)
                for v in pred[w]:
                    delta[v] += float(sigma[v]) * coeff
            if w != s:
                cb[w] += delta[w]

    if not directed:
        # Undirected pairs {s, t} are visited twice; divide by 2.0 before normalization.
        for v in nodes:
            cb[v] /= 2.0

    if normalized:
        denom = float((n - 1) * (n - 2)) if directed else float((n - 1) * (n - 2)) / 2.0
        if denom > 0.0:
            for v in nodes:
                cb[v] /= denom

    return {v: round(cb[v], 6) for v in nodes}


def _compute_support_pagerank(
    nodes: list[str],
    edges: list[SynthesisEdge],
    *,
    damping: float = 0.85,
    max_iter: int = 200,
    tol: float = 1e-10,
) -> dict[str, float]:
    """Deterministic power-iteration PageRank over directed ``SUPPORTS`` / ``EXTENDS`` subgraph."""
    n = len(nodes)
    if n == 0:
        return {}

    out_sets: dict[str, set[str]] = {v: set() for v in nodes}
    for edge in edges:
        if edge.relation in ("SUPPORTS", "EXTENDS"):
            if edge.from_id in out_sets and edge.to_id in out_sets and edge.from_id != edge.to_id:
                out_sets[edge.from_id].add(edge.to_id)

    out_adj: dict[str, list[str]] = {v: sorted(targets) for v, targets in out_sets.items()}
    dangling = [v for v in nodes if not out_adj[v]]
    inv_n = 1.0 / float(n)
    pr: dict[str, float] = {v: inv_n for v in nodes}

    for _ in range(max_iter):
        dangling_mass = sum(pr[v] for v in dangling)
        base = (1.0 - damping) * inv_n + damping * dangling_mass * inv_n
        nxt: dict[str, float] = {v: base for v in nodes}
        for u in nodes:
            targets = out_adj[u]
            if targets:
                share = damping * pr[u] / float(len(targets))
                for w in targets:
                    nxt[w] += share
        l1_diff = sum(abs(nxt[v] - pr[v]) for v in nodes)
        pr = nxt
        if l1_diff < tol:
            break

    return {v: round(pr[v], 6) for v in nodes}


def _detect_frustrated_triangles(
    nodes: list[str],
    edges: list[SynthesisEdge],
) -> list[dict[str, Any]]:
    """Detect signed-graph frustrated triangles: ``A SUPPORTS/EXTENDS B``, ``B SUPPORTS/EXTENDS C``,
    and ``A CONTRADICTS C`` (or ``C CONTRADICTS A``).
    """
    pos_adj: dict[str, list[tuple[str, SynthesisEdge]]] = {}
    contra_by_pair: dict[frozenset[str], list[SynthesisEdge]] = {}

    for edge in sorted(edges, key=lambda e: e.edge_id):
        if edge.relation in ("SUPPORTS", "EXTENDS"):
            pos_adj.setdefault(edge.from_id, []).append((edge.to_id, edge))
        elif edge.relation == "CONTRADICTS":
            pair = frozenset((edge.from_id, edge.to_id))
            contra_by_pair.setdefault(pair, []).append(edge)

    triangles: list[dict[str, Any]] = []
    seen_triples: set[tuple[str, str, str]] = set()
    for a in nodes:
        for b, e_ab in pos_adj.get(a, ()):
            if b == a:
                continue
            for c, e_bc in pos_adj.get(b, ()):
                if c == a or c == b:
                    continue
                contra_list = contra_by_pair.get(frozenset((a, c)))
                if not contra_list:
                    continue
                triple = (a, b, c)
                if triple in seen_triples:
                    continue
                seen_triples.add(triple)
                e_ac = contra_list[0]
                triangles.append(
                    {
                        "nodes": [a, b, c],
                        "chain": f"{a} -> {b} -> {c}",
                        "positive_edges": [e_ab.edge_id, e_bc.edge_id],
                        "contradiction_edge": e_ac.edge_id,
                        "relations": [e_ab.relation, e_bc.relation, e_ac.relation],
                        "code": "UNRESOLVED_TRANSITIVE_CONFLICT",
                    }
                )

    triangles.sort(key=lambda t: tuple(t["nodes"]))
    return triangles


def _collect_theme_entity_and_source_refs(
    themes: list[dict[str, Any]],
) -> tuple[set[str], set[str]]:
    """Recursively collect referenced claim/evidence IDs and explicit source IDs from ``themes``."""
    entity_ids: set[str] = set()
    source_ids: set[str] = set()

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            for key, val in obj.items():
                if val is None:
                    continue
                if key in (
                    "evidence_ids",
                    "supporting_evidence_ids",
                    "claim_ids",
                    "node_ids",
                    "from_ids",
                    "to_ids",
                ):
                    if isinstance(val, list):
                        for item in val:
                            if isinstance(item, str) and item.strip():
                                entity_ids.add(item.strip())
                elif key in ("evidence_id", "claim_id", "node_id", "from_id", "to_id"):
                    if isinstance(val, str) and val.strip():
                        entity_ids.add(val.strip())
                elif key == "source_ids":
                    if isinstance(val, list):
                        for item in val:
                            if isinstance(item, str) and item.strip():
                                source_ids.add(item.strip())
                elif key == "source_id":
                    if isinstance(val, str) and val.strip():
                        source_ids.add(val.strip())
                elif isinstance(val, (dict, list)):
                    _walk(val)
                elif isinstance(val, str) and key not in _THEME_SKIP_LITERAL_KEYS:
                    stripped = val.strip()
                    if _NODE_ID_LITERAL_RE.match(stripped):
                        entity_ids.add(stripped)
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, (dict, list)):
                    _walk(item)
                elif isinstance(item, str):
                    stripped = item.strip()
                    if _NODE_ID_LITERAL_RE.match(stripped):
                        entity_ids.add(stripped)

    for theme in themes:
        if isinstance(theme, dict):
            _walk(theme)
    return entity_ids, source_ids


def _compute_retraction_spof_leaderboard(
    graph: SynthesisGraph,
    workspace: Workspace,
) -> list[dict[str, Any]]:
    """Simulate retracting each referenced source individually to rank epistemic SPOF blast radius.

    Traces ``source -> evidence -> claims -> SUPPORTS/EXTENDS chains`` via deterministic fixed-point
    propagation, distinguishing:
    - ``collapsed_claims``: claims left with zero surviving supporting evidence or upstream claims.
    - ``degraded_claims``: claims that lose at least one supporting evidence/parent while keeping
      other surviving support.
    - ``orphaned_edges`` & ``affected_gaps``: downstream graph artifacts touched by the retraction.
    """
    evidence_list = load_evidence(workspace)
    claims_list = load_claims(workspace)
    catalog = workspace.load_catalog()

    evidence_by_id = {ev.evidence_id: ev for ev in evidence_list}
    claims_by_id = {clm.claim_id: clm for clm in claims_list}
    sources_by_id = {src.source_id: src for src in catalog.sources}

    referenced_entities, explicit_sources = _collect_theme_entity_and_source_refs(graph.themes)
    for edge in graph.edges:
        referenced_entities.add(edge.from_id)
        referenced_entities.add(edge.to_id)
        referenced_entities.update(edge.evidence_ids)
    for gap in graph.gaps:
        referenced_entities.update(gap.supporting_evidence_ids)

    scoped_claims: set[str] = {
        nid for nid in referenced_entities if nid in claims_by_id or nid.startswith("clm-")
    }

    referenced_sources: set[str] = set(explicit_sources)
    for nid in referenced_entities:
        ev = evidence_by_id.get(nid)
        if ev is not None:
            referenced_sources.add(ev.source_id)
        clm = claims_by_id.get(nid)
        if clm is not None:
            for link in clm.evidence_links:
                linked_ev = evidence_by_id.get(link.evidence_id)
                if linked_ev is not None:
                    referenced_sources.add(linked_ev.source_id)

    if not referenced_sources:
        return []

    source_to_evs: dict[str, set[str]] = {}
    for ev in evidence_list:
        source_to_evs.setdefault(ev.source_id, set()).add(ev.evidence_id)

    # Build direct supporting evidence sets and upstream claim SUPPORTS/EXTENDS parents per claim.
    direct_sup_evs: dict[str, set[str]] = {c: set() for c in scoped_claims}
    parent_sup_claims: dict[str, set[str]] = {c: set() for c in scoped_claims}

    for clm_id in scoped_claims:
        clm = claims_by_id.get(clm_id)
        if clm is not None:
            for link in clm.evidence_links:
                if link.relation == "supports":
                    direct_sup_evs[clm_id].add(link.evidence_id)

    for edge in graph.edges:
        if edge.relation not in ("SUPPORTS", "EXTENDS"):
            continue
        if edge.to_id not in scoped_claims:
            continue
        if edge.from_id in evidence_by_id or edge.from_id.startswith("ev-"):
            direct_sup_evs[edge.to_id].add(edge.from_id)
        elif edge.from_id in scoped_claims:
            parent_sup_claims[edge.to_id].add(edge.from_id)

    total_claims_denom = max(len(scoped_claims), 1)
    leaderboard: list[dict[str, Any]] = []

    for sid in sorted(referenced_sources):
        retracted_evs = source_to_evs.get(sid, set())
        collapsed: set[str] = set()
        degraded: set[str] = set()

        changed = True
        while changed:
            changed = False
            for clm_id in sorted(scoped_claims):
                sup_evs = direct_sup_evs[clm_id]
                sup_parents = parent_sup_claims[clm_id]

                lost_evs = sup_evs & retracted_evs
                surviving_evs = sup_evs - retracted_evs
                lost_parents = sup_parents & (collapsed | degraded)
                surviving_parents = sup_parents - collapsed

                if not lost_evs and not lost_parents:
                    continue

                if not surviving_evs and not surviving_parents:
                    if clm_id not in collapsed:
                        collapsed.add(clm_id)
                        degraded.discard(clm_id)
                        changed = True
                elif clm_id not in collapsed and clm_id not in degraded:
                    degraded.add(clm_id)
                    changed = True

        broken_nodes = retracted_evs | collapsed
        orphaned_edges = sorted(
            {
                edge.edge_id
                for edge in graph.edges
                if edge.from_id in broken_nodes
                or edge.to_id in broken_nodes
                or (
                    edge.evidence_ids
                    and all(ev_id in retracted_evs for ev_id in edge.evidence_ids)
                )
            }
        )
        affected_gaps = sorted(
            {
                gap.gap_id
                for gap in graph.gaps
                if any(ev_id in retracted_evs for ev_id in gap.supporting_evidence_ids)
            }
        )

        blast_radius_score = round(
            3.0 * float(len(collapsed))
            + 1.0 * float(len(degraded))
            + 0.5 * float(len(orphaned_edges))
            + 0.5 * float(len(affected_gaps)),
            4,
        )
        affected_claim_ratio = round(
            float(len(collapsed) + len(degraded)) / float(total_claims_denom), 6
        )
        src = sources_by_id.get(sid)
        leaderboard.append(
            {
                "source_id": sid,
                "citekey": src.citekey if src is not None else None,
                "title": src.csl.title if src is not None else None,
                "evidence_ids": sorted(retracted_evs),
                "collapsed_claims": sorted(collapsed),
                "degraded_claims": sorted(degraded),
                "orphaned_edges": orphaned_edges,
                "affected_gaps": affected_gaps,
                "collapsed_count": len(collapsed),
                "degraded_count": len(degraded),
                "orphaned_edges_count": len(orphaned_edges),
                "affected_gaps_count": len(affected_gaps),
                "blast_radius_score": blast_radius_score,
                "affected_claim_ratio": affected_claim_ratio,
                "is_spof": len(collapsed) > 0,
            }
        )

    leaderboard.sort(
        key=lambda row: (
            -float(row["blast_radius_score"]),
            -int(row["collapsed_count"]),
            -int(row["degraded_count"]),
            -int(row["orphaned_edges_count"]),
            str(row["source_id"]),
        )
    )
    return leaderboard


def analyze_synthesis_graph(
    graph: SynthesisGraph,
    workspace: Workspace | None = None,
    *,
    top_n: int | None = None,
    damping: float = 0.85,
    max_pagerank_iter: int = 200,
    pagerank_tol: float = 1e-10,
) -> dict[str, Any]:
    """Run deterministic pure-Python graph analytics and proactive retraction SPOF simulation.

    Computes:
    - **Brandes Betweenness Centrality** (undirected structural bridge + directed flow scores)
    - **Support PageRank** (deterministic power iteration over ``SUPPORTS``/``EXTENDS`` subgraph)
    - **``contested_index``** (global + claim/node-level ``CONTRADICTS`` ratio) and signed-graph
      **frustrated-triangle detection** (``A SUPPORTS/EXTENDS B``, ``B SUPPORTS/EXTENDS C``,
      ``A CONTRADICTS C``)
    - **Proactive Retraction SPOF Blast-Radius Leaderboard** (when ``workspace`` is supplied),
      simulating single-source retraction through ``evidence -> claims -> SUPPORTS/EXTENDS`` chains.
    """
    if not (0.0 < damping < 1.0):
        raise ValueError(f"damping must satisfy 0 < damping < 1, got {damping!r}.")
    if top_n is not None and top_n < 1:
        raise ValueError(f"top_n must be >= 1 when specified, got {top_n!r}.")

    node_set: set[str] = set()
    undirected_sets: dict[str, set[str]] = {}
    directed_sets: dict[str, set[str]] = {}

    for edge in graph.edges:
        u, v = edge.from_id, edge.to_id
        node_set.add(u)
        node_set.add(v)
        if u != v:
            undirected_sets.setdefault(u, set()).add(v)
            undirected_sets.setdefault(v, set()).add(u)
            directed_sets.setdefault(u, set()).add(v)

    nodes = sorted(node_set)
    undirected_adj = {v: sorted(undirected_sets.get(v, set())) for v in nodes}
    directed_adj = {v: sorted(directed_sets.get(v, set())) for v in nodes}

    betweenness_undirected = _compute_brandes_betweenness(
        nodes, undirected_adj, directed=False, normalized=True
    )
    betweenness_directed = _compute_brandes_betweenness(
        nodes, directed_adj, directed=True, normalized=True
    )
    support_pagerank = _compute_support_pagerank(
        nodes,
        graph.edges,
        damping=damping,
        max_iter=max_pagerank_iter,
        tol=pagerank_tol,
    )

    total_edges = len(graph.edges)
    supports_count = sum(1 for e in graph.edges if e.relation == "SUPPORTS")
    extends_count = sum(1 for e in graph.edges if e.relation == "EXTENDS")
    qualifies_count = sum(1 for e in graph.edges if e.relation == "QUALIFIES")
    contradicts_count = sum(1 for e in graph.edges if e.relation == "CONTRADICTS")
    explained_contra = sum(
        1 for e in graph.edges if e.relation == "CONTRADICTS" and e.difference_axis is not None
    )

    global_contested_index = (
        round(float(contradicts_count) / float(total_edges), 6) if total_edges > 0 else 0.0
    )
    sup_plus_contra = supports_count + extends_count + contradicts_count
    contra_to_support_ratio = (
        round(float(contradicts_count) / float(sup_plus_contra), 6)
        if sup_plus_contra > 0
        else 0.0
    )
    explained_contra_ratio = (
        round(float(explained_contra) / float(contradicts_count), 6)
        if contradicts_count > 0
        else 1.0
    )

    incident_total: dict[str, int] = {v: 0 for v in nodes}
    incident_contra: dict[str, int] = {v: 0 for v in nodes}
    for edge in graph.edges:
        incident_total[edge.from_id] += 1
        incident_total[edge.to_id] += 1
        if edge.relation == "CONTRADICTS":
            incident_contra[edge.from_id] += 1
            incident_contra[edge.to_id] += 1

    node_contested_index: dict[str, float] = {
        v: (
            round(float(incident_contra[v]) / float(incident_total[v]), 6)
            if incident_total[v] > 0
            else 0.0
        )
        for v in nodes
    }

    ws_claim_ids: set[str] = set()
    if workspace is not None:
        ws_claim_ids = {clm.claim_id for clm in load_claims(workspace)}
    claim_nodes = [v for v in nodes if v.startswith("clm-") or v in ws_claim_ids]
    evidence_nodes = [v for v in nodes if v not in set(claim_nodes)]
    claim_contested_index: dict[str, float] = {v: node_contested_index[v] for v in claim_nodes}

    frustrated_triangles = _detect_frustrated_triangles(nodes, graph.edges)

    full_leaderboard = (
        _compute_retraction_spof_leaderboard(graph, workspace) if workspace is not None else []
    )
    leaderboard = full_leaderboard[:top_n] if top_n is not None else full_leaderboard

    bridge_rows: list[dict[str, Any]] = [
        {
            "node_id": v,
            "betweenness_centrality": betweenness_undirected[v],
            "directed_betweenness_centrality": betweenness_directed[v],
            "support_pagerank": support_pagerank[v],
            "contested_index": node_contested_index[v],
        }
        for v in nodes
    ]
    bridge_rows.sort(
        key=lambda r: (
            -float(r["betweenness_centrality"]),
            -float(r["directed_betweenness_centrality"]),
            -float(r["support_pagerank"]),
            str(r["node_id"]),
        )
    )
    top_bridge_nodes = bridge_rows[:top_n] if top_n is not None else bridge_rows

    supported_rows: list[dict[str, Any]] = [
        {
            "node_id": v,
            "support_pagerank": support_pagerank[v],
            "betweenness_centrality": betweenness_undirected[v],
            "contested_index": node_contested_index[v],
        }
        for v in nodes
    ]
    supported_rows.sort(
        key=lambda r: (
            -float(r["support_pagerank"]),
            -float(r["betweenness_centrality"]),
            str(r["node_id"]),
        )
    )
    top_supported_nodes = supported_rows[:top_n] if top_n is not None else supported_rows

    return {
        "summary": {
            "nodes_count": len(nodes),
            "claim_nodes_count": len(claim_nodes),
            "evidence_nodes_count": len(evidence_nodes),
            "edges_count": total_edges,
            "supports_count": supports_count,
            "extends_count": extends_count,
            "qualifies_count": qualifies_count,
            "contradicts_count": contradicts_count,
            "themes_count": len(graph.themes),
            "gaps_count": len(graph.gaps),
            "contested_index": global_contested_index,
            "contradiction_to_support_ratio": contra_to_support_ratio,
            "explained_contradiction_ratio": explained_contra_ratio,
            "frustrated_triangles_count": len(frustrated_triangles),
            "sources_analyzed": len(full_leaderboard),
            "spof_sources_count": sum(1 for row in full_leaderboard if row["is_spof"]),
        },
        "contested_index": global_contested_index,
        "claim_contested_index": claim_contested_index,
        "node_contested_index": node_contested_index,
        "betweenness_centrality": betweenness_undirected,
        "directed_betweenness_centrality": betweenness_directed,
        "support_pagerank": support_pagerank,
        "top_bridge_nodes": top_bridge_nodes,
        "top_supported_nodes": top_supported_nodes,
        "frustrated_triangles": frustrated_triangles,
        "retraction_spof_leaderboard": leaderboard,
    }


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
        try:
            _validate_graph_references(ws, graph)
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
        md_content = render_contradiction_matrix_md(
            graph,
            locale=args.locale,
            node_labels=build_workspace_node_labels(ws),
        )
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
    "analyze_synthesis_graph",
    "build_parser",
    "build_workspace_node_labels",
    "load_synthesis_graph",
    "main",
    "render_contradiction_matrix_md",
    "synthesis_graph_path",
    "validate_and_save_graph",
]


if __name__ == "__main__":
    raise SystemExit(main())
