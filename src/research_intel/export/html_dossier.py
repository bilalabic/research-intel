"""Single-file offline interactive HTML5 Evidence Dossier exporter (``ri export report-html``).

Zero external CDN/font/script requests, strict Content Security Policy
(``default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:``),
XSS-hardened DOM + JSON serialization (``html.escape`` + ``</script>`` escaping +
``redact_secrets``), Okabe-Ito colorblind-safe palette, Light/Dark theme support,
and ``@media print`` styling.

Sections:
    (a) CG1-CG5 capability gates & workspace KPI strip
    (b) Inline SVG PRISMA 2020 dual-branch flow diagram (``export.prisma_flow``)
    (c) Interactive vanilla-JS/SVG Synthesis Graph (``SUPPORTS``/``CONTRADICTS``/``QUALIFIES``/
        ``EXTENDS`` edges + Retraction SPOF blast-radius highlighting)
    (d) Critical Appraisal (RoB 2, ROBINS-I v2, QUADAS-2, INSPECT-SR) & GRADE SoF summary
    (e) Optional Meta-Analysis panel (REML/mKH, I^2, 95% PI, pure-SVG mini forest plot)
    (f) 1-Click Cross-Traceability Drawer (Claim -> Evidence quote/page_no/charspan -> Source
        citekey/DOI/evidence_tier)
    (g) Provenance SHA-256 hash-chain integrity summary
"""

from __future__ import annotations

import html
import json
import math
import re
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from research_intel import __version__
from research_intel.core.io_utils import (
    load_structured_input,
    read_jsonl,
    sha256_file,
    write_text_utf8,
)
from research_intel.core.provenance import load_events, record_event, verify_provenance_chain
from research_intel.core.security import (
    DRIVE_RELATIVE_RE,
    PathEscapeError,
    is_windows_reserved_name,
    redact_secrets,
    resolve_safe_path,
)
from research_intel.core.text import normalize_doi
from research_intel.core.workspace import Workspace
from research_intel.export.bib_csl import extract_year, sort_key
from research_intel.knowledge.store import load_claims, load_evidence
from research_intel.schemas.common import SCHEMA_VERSION, EvidenceTier, Locale, utc_now_iso

STRICT_CSP_POLICY: str = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:"
)

VALID_DOSSIER_LOCALES: tuple[str, ...] = ("auto", "tr", "en")

#: Okabe-Ito (2008) colorblind-safe palette aligned with ``prisma_flow.py``.
OKABE_ITO: dict[str, str] = {
    "blue": "#0072B2",
    "sky": "#56B4E9",
    "green": "#009E73",
    "orange": "#E69F00",
    "vermillion": "#D55E00",
    "purple": "#CC79A7",
    "yellow": "#F0E442",
    "ink": "#1B2430",
}

_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>\s*", re.IGNORECASE)
_SVG_FORBIDDEN_TAGS: frozenset[str] = frozenset(
    {"script", "foreignobject", "iframe", "object", "embed", "handler", "listener"}
)
_SVG_DANGEROUS_SCHEME_PREFIXES: tuple[str, ...] = (
    "javascript:",
    "vbscript:",
    "data:text/html",
)


def _xml_local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    return tag.lower()


def _sanitize_inline_svg(svg_raw: str) -> str | None:
    """Structurally parse and sanitize inline SVG via non-network lxml XMLParser."""
    stripped = _XML_DECL_RE.sub("", svg_raw).strip()
    if not stripped:
        return None
    low = stripped.lower()
    if "<!entity" in low or "<!doctype" in low:
        return None

    from lxml import etree

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
        remove_comments=True,
        remove_pis=True,
    )
    try:
        root = etree.fromstring(stripped.encode("utf-8"), parser=parser)
    except etree.XMLSyntaxError:
        return None

    if _xml_local_name(root.tag) != "svg":
        return None

    for elem in list(root.iter()):
        if elem is root:
            continue
        if _xml_local_name(elem.tag) in _SVG_FORBIDDEN_TAGS:
            parent = elem.getparent()
            if parent is not None:
                parent.remove(elem)

    for elem in root.iter():
        for attr_name in list(elem.attrib.keys()):
            local_attr = _xml_local_name(attr_name)
            attr_val = str(elem.attrib.get(attr_name, ""))
            compact_val = "".join(ch for ch in attr_val.lower() if ord(ch) > 0x20)
            if local_attr.startswith("on") or any(
                compact_val.startswith(prefix) for prefix in _SVG_DANGEROUS_SCHEME_PREFIXES
            ):
                del elem.attrib[attr_name]

    serialized = etree.tostring(root, encoding="unicode", method="xml")
    return redact_secrets(serialized)


def _esc(value: Any) -> str:
    """Redact secrets and HTML-escape any scalar value for safe interpolation."""
    return html.escape(redact_secrets(str(value)), quote=True)


def _redact_recursive(value: Any) -> Any:
    """Recursively redact secrets and sanitize non-finite floats for strict JSON embedding."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _redact_recursive(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_recursive(item) for item in value]
    return value


def _safe_json_for_script(payload: Any) -> str:
    """Serialize JSON safely for inline ``<script type='application/json'>`` (XSS-proof)."""
    cleaned = _redact_recursive(payload)
    raw = json.dumps(cleaned, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _resolve_locale(locale: str, ws: Workspace) -> Locale:
    norm = (locale or "auto").strip().lower()
    if norm not in VALID_DOSSIER_LOCALES:
        raise ValueError(
            f"Unsupported HTML dossier locale {locale!r}; expected {VALID_DOSSIER_LOCALES}."
        )
    if norm == "tr":
        return "tr"
    if norm == "en":
        return "en"
    try:
        cfg = ws.load_config()
        if cfg.locale == "tr":
            return "tr"
    except Exception:  # noqa: BLE001
        pass
    return "en"


def _fmt_authors_short(authors: Sequence[Any]) -> str:
    names: list[str] = []
    for author in authors:
        family = getattr(author, "family", None)
        given = getattr(author, "given", None)
        literal = getattr(author, "literal", None)
        if family and given:
            names.append(f"{family}, {given[0]}.")
        elif family:
            names.append(str(family))
        elif literal:
            names.append(str(literal))
        elif given:
            names.append(str(given))
    if not names:
        return "Unknown"
    if len(names) <= 3:
        return "; ".join(names)
    return f"{names[0]} et al."


def _labels(locale: Locale) -> dict[str, str]:
    if locale == "tr":
        return {
            "subtitle": "Tek-Dosyalı Çevrimdışı İnteraktif Kanıt Dosyası (Evidence Dossier)",
            "synthetic_banner": (
                "SENTETİK / SYNTHETIC_DEMO UYARISI: Bu çalışma alanı sentetik tanıtım verisi "
                "içermektedir. Gerçek deneysel sonuç veya nihai bildiri yerine kullanmayın."
            ),
            "theme_toggle": "Tema Değiştir",
            "print_btn": "Yazdır / PDF",
            "sec_kpi": "1. Kalite Kapıları (CG1–CG5) ve Çalışma Alanı KPI Özeti",
            "sec_prisma": "2. PRISMA 2020 Akış Diyagramı",
            "sec_graph": "3. İnteraktif Sentez Grafı ve Geri Çekme SPOF Analizi",
            "sec_appraisal": "4. Eleştirel Değerlendirme (RoB / INSPECT-SR) ve GRADE SoF",
            "sec_meta": "5. Meta-Analiz Özeti (REML / mKH / I² / 95% PI)",
            "sec_trace": "6. Çapraz İzlenebilirlik Matrisi (İddia → Kanıt → Kaynak)",
            "sec_prov": "7. Köken (Provenance) SHA-256 Zincir Özeti",
            "kpi_sources": "Toplam Kaynak",
            "kpi_evidence": "Kanıt Birimi",
            "kpi_claims": "İddia",
            "kpi_appraisals": "Değerlendirme",
            "kpi_edges": "Graf Kenarı",
            "kpi_prov": "Köken Kaydı",
            "drawer_title": "Çapraz İzlenebilirlik Denetçisi",
            "drawer_hint": (
                "Herhangi bir iddia satırına veya Sentez Grafı düğümüne tıklayarak doğrudan "
                "kanıt alıntısını, sayfa/karakter konumunu ve kaynak DOI/katmanını inceleyin."
            ),
            "drawer_close": "Kapat",
            "search_placeholder": "İddia, citekey, DOI veya katman ara...",
            "filter_all": "Tümü",
            "spof_only": "Yalnızca SPOF",
            "reset_view": "Görünümü Sıfırla",
            "no_prisma": "Bu çalışma alanında henüz PRISMA 2020 tarama/eleme kaydı bulunamadı.",
            "no_graph": "Bu çalışma alanında henüz knowledge/synthesis_graph.json bulunmuyor.",
            "no_appraisal": "Bu çalışma alanında henüz sources/appraisal.jsonl kaydı bulunmuyor.",
            "no_claims": "Henüz kayıtlı iddia bulunmuyor.",
            "no_sources": "Katalogda henüz kaynak bulunmuyor.",
            "chain_ok": "SHA-256 ZİNCİRİ DOĞRULANDI",
            "chain_fail": "SHA-256 ZİNCİRİ HATALI",
            "spof_heading": "Proaktif Geri Çekme SPOF Etki Liderlik Tablosu",
            "grade_heading": "Otomatik GRADE Kanıt Kesinliği (SoF) Özeti",
            "gaps_heading": "Kanıta Dayalı Araştırma Boşlukları",
            "claims_tab": "İddialar (1-Tık İzlenebilirlik)",
            "sources_tab": "Kaynak Kataloğu",
            "click_inspect": "İncele →",
        }
    return {
        "subtitle": "Single-File Offline Interactive Evidence Dossier",
        "synthetic_banner": (
            "SYNTHETIC / SYNTHETIC_DEMO NOTICE: This workspace contains synthetic demonstration "
            "records. Do not report synthetic data as real experimental results."
        ),
        "theme_toggle": "Toggle Theme",
        "print_btn": "Print / PDF",
        "sec_kpi": "1. Capability Gates (CG1–CG5) & Workspace KPI Summary",
        "sec_prisma": "2. PRISMA 2020 Flow Diagram",
        "sec_graph": "3. Interactive Synthesis Graph & Retraction SPOF Analysis",
        "sec_appraisal": "4. Critical Appraisal (RoB / INSPECT-SR) & GRADE SoF",
        "sec_meta": "5. Meta-Analysis Summary (REML / mKH / I² / 95% PI)",
        "sec_trace": "6. Cross-Traceability Matrix (Claim → Evidence → Source)",
        "sec_prov": "7. Provenance SHA-256 Chain Summary",
        "kpi_sources": "Total Sources",
        "kpi_evidence": "Evidence Units",
        "kpi_claims": "Claims",
        "kpi_appraisals": "Appraisals",
        "kpi_edges": "Graph Edges",
        "kpi_prov": "Provenance Events",
        "drawer_title": "Cross-Traceability Inspector",
        "drawer_hint": (
            "Click any Claim row or Synthesis Graph node to inspect verbatim Evidence quotes, "
            "page_no/charspan anchors, and parent Source citekey/DOI/tier."
        ),
        "drawer_close": "Close",
        "search_placeholder": "Filter claims, citekey, DOI, or tier...",
        "filter_all": "All",
        "spof_only": "SPOF Only",
        "reset_view": "Reset View",
        "no_prisma": "No PRISMA 2020 screening ledger records available yet.",
        "no_graph": "No knowledge/synthesis_graph.json saved in this workspace yet.",
        "no_appraisal": "No sources/appraisal.jsonl records saved in this workspace yet.",
        "no_claims": "No claims registered yet.",
        "no_sources": "No sources in catalog yet.",
        "chain_ok": "SHA-256 CHAIN VERIFIED",
        "chain_fail": "SHA-256 CHAIN INVALID",
        "spof_heading": "Proactive Retraction SPOF Blast-Radius Leaderboard",
        "grade_heading": "Automatic GRADE Evidence Certainty (SoF) Summary",
        "gaps_heading": "Evidence-Grounded Research Gaps",
        "claims_tab": "Claims (1-Click Traceability)",
        "sources_tab": "Source Catalog",
        "click_inspect": "Inspect →",
    }


def _collect_gates(ws: Workspace) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """Evaluate CG1..CG5 read-only (``persist=False``) with safe fallback to workflow state."""
    from research_intel.audit.capability_gates import evaluate_gates

    try:
        rep = evaluate_gates(ws, persist=False)
        summary = {str(k): str(v) for k, v in (rep.get("capability_gates") or {}).items()}
        details = {
            str(k): {
                "status": str(v.get("status", "pending")),
                "ok": bool(v.get("ok", False)),
                "blocking_issues_count": int(v.get("blocking_issues_count", 0)),
                "errors": [redact_secrets(str(e.get("message", ""))) for e in v.get("errors", [])],
            }
            for k, v in (rep.get("gates") or {}).items()
            if isinstance(v, Mapping)
        }
        return summary, details
    except Exception:  # noqa: BLE001
        try:
            st = ws.load_state()
            summary = st.capability_gates.as_status_dict()
            return summary, {
                k: {"status": v, "ok": v == "pass", "blocking_issues_count": 0, "errors": []}
                for k, v in summary.items()
            }
        except Exception:  # noqa: BLE001
            return {}, {}


def _collect_prisma(ws: Workspace, locale: Locale) -> dict[str, Any]:
    """Render inline PRISMA 2020 SVG safely via ``export.prisma_flow``."""
    from research_intel.export.prisma_flow import export_prisma_flow

    try:
        res = export_prisma_flow(ws, fmt="svg", locale=locale, strict=False)
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "ok": False,
            "svg": None,
            "counts": None,
            "counts_sha256": None,
            "errors": [redact_secrets(str(exc))],
            "warnings": [],
        }

    counts = res.get("counts") or {}
    db = counts.get("database_register") or {}
    om = counts.get("other_methods") or {}
    total_identified = int(db.get("records_identified", 0)) + int(om.get("records_identified", 0))
    svg_raw = res.get("svg")
    inline_svg: str | None = None
    if isinstance(svg_raw, str) and svg_raw.strip():
        inline_svg = _sanitize_inline_svg(svg_raw)

    return {
        "available": bool(inline_svg and total_identified > 0),
        "ok": bool(res.get("ok", False)),
        "svg": inline_svg,
        "counts": counts,
        "counts_sha256": res.get("counts_sha256"),
        "errors": [redact_secrets(str(e)) for e in res.get("errors", [])],
        "warnings": [redact_secrets(str(w)) for w in res.get("warnings", [])],
        "total_identified": total_identified,
    }


def _collect_synthesis_graph(
    ws: Workspace,
    sources_by_id: Mapping[str, Any],
    evidence_by_id: Mapping[str, Any],
    claims_by_id: Mapping[str, Any],
) -> dict[str, Any]:
    """Load and analyze ``knowledge/synthesis_graph.json`` including Retraction SPOF metrics."""
    from research_intel.knowledge.synthesis_graph import (
        analyze_synthesis_graph,
        load_synthesis_graph,
    )

    try:
        graph = load_synthesis_graph(ws)
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "error": redact_secrets(str(exc))}

    if graph is None:
        return {"available": False, "nodes": [], "edges": [], "gaps": [], "spof_leaderboard": []}

    analysis = analyze_synthesis_graph(graph, workspace=ws)
    leaderboard: list[dict[str, Any]] = list(analysis.get("retraction_spof_leaderboard") or [])

    spof_evidence_ids: set[str] = set()
    spof_claim_ids: set[str] = set()
    spof_source_ids: set[str] = set()
    for row in leaderboard:
        if row.get("is_spof"):
            spof_source_ids.add(str(row.get("source_id", "")))
            for eid in row.get("evidence_ids") or []:
                spof_evidence_ids.add(str(eid))
            for cid in row.get("collapsed_claims") or []:
                spof_claim_ids.add(str(cid))

    node_ids: list[str] = []
    seen_nodes: set[str] = set()
    for edge in graph.edges:
        for nid in (edge.from_id, edge.to_id):
            if nid not in seen_nodes:
                seen_nodes.add(nid)
                node_ids.append(nid)

    betweenness = analysis.get("betweenness_centrality") or {}
    pagerank = analysis.get("support_pagerank") or {}
    contested = analysis.get("node_contested_index") or {}

    nodes_payload: list[dict[str, Any]] = []
    for nid in node_ids:
        is_claim = nid in claims_by_id or nid.startswith("clm-")
        if is_claim and nid in claims_by_id:
            clm = claims_by_id[nid]
            label = clm.statement
            tier = clm.strongest_evidence_tier.value
            status = clm.entailment.status.value
            src_citekey = None
        elif nid in evidence_by_id:
            ev = evidence_by_id[nid]
            label = ev.verbatim_quote
            tier = ev.evidence_tier.value
            status = ev.anchor.anchor_status
            src = sources_by_id.get(ev.source_id)
            src_citekey = src.citekey if src is not None else ev.source_id
        else:
            label = nid
            tier = "UNKNOWN"
            status = ""
            src_citekey = None

        short_label = label if len(label) <= 72 else label[:69].rstrip() + "..."
        nodes_payload.append(
            {
                "id": nid,
                "kind": "claim" if is_claim else "evidence",
                "label": short_label,
                "full_label": label,
                "tier": tier,
                "status": status,
                "citekey": src_citekey,
                "is_spof": nid in spof_evidence_ids or nid in spof_claim_ids,
                "betweenness": float(betweenness.get(nid, 0.0)),
                "pagerank": float(pagerank.get(nid, 0.0)),
                "contested_index": float(contested.get(nid, 0.0)),
            }
        )

    edges_payload = [
        {
            "edge_id": e.edge_id,
            "from_id": e.from_id,
            "to_id": e.to_id,
            "relation": e.relation,
            "reason": e.reason,
            "difference_axis": e.difference_axis,
            "evidence_ids": list(e.evidence_ids),
        }
        for e in graph.edges
    ]
    gaps_payload = [
        {
            "gap_id": g.gap_id,
            "statement": g.statement,
            "priority": g.priority,
            "supporting_evidence_ids": list(g.supporting_evidence_ids),
        }
        for g in graph.gaps
    ]

    return {
        "available": True,
        "summary": analysis.get("summary") or {},
        "nodes": nodes_payload,
        "edges": edges_payload,
        "gaps": gaps_payload,
        "themes": list(graph.themes),
        "spof_leaderboard": leaderboard,
        "spof_source_ids": sorted(spof_source_ids),
        "frustrated_triangles": list(analysis.get("frustrated_triangles") or []),
    }


def _collect_appraisals_and_grade(
    ws: Workspace,
    sources_by_id: Mapping[str, Any],
    meta_result: Mapping[str, Any] | None,
    locale: Locale,
) -> dict[str, Any]:
    """Load ``sources/appraisal.jsonl`` (RoB 2 / ROBINS-I v2 / QUADAS-2 / INSPECT-SR) & GRADE."""
    from research_intel.audit.appraisal import (
        appraisal_ledger_path,
        evaluate_grade_certainty,
        load_appraisals,
    )

    ledger = appraisal_ledger_path(ws)
    if not ledger.is_file():
        return {"available": False, "records": [], "grade": None, "summary": {}}

    typed_records: list[Any] = []
    raw_rows: list[dict[str, Any]] = []
    try:
        typed_records = load_appraisals(ws, latest_only=True)
        for rec in typed_records:
            raw_rows.append(rec.model_dump(mode="json"))
    except Exception:  # noqa: BLE001
        # Forward-compatible fallback (e.g., INSPECT-SR or custom appraisal schema records).
        try:
            latest_map: dict[tuple[str, str, str], dict[str, Any]] = {}
            for row in read_jsonl(ledger):
                if isinstance(row, dict):
                    key = (
                        str(row.get("source_id", "")),
                        str(row.get("tool", "")),
                        str(row.get("outcome") or "").strip().lower(),
                    )
                    latest_map[key] = row
            raw_rows = list(latest_map.values())
        except Exception as exc:  # noqa: BLE001
            return {"available": False, "records": [], "grade": None, "error": str(exc)}

    normalized_records: list[dict[str, Any]] = []
    tool_counts: Counter[str] = Counter()
    overall_counts: Counter[str] = Counter()
    for row in raw_rows:
        sid = str(row.get("source_id", ""))
        src = sources_by_id.get(sid)
        citekey = src.citekey if src is not None else (row.get("study_label") or sid)
        tool = str(row.get("tool", "unknown"))
        overall = str(row.get("overall_judgment", "unknown"))
        tool_counts[tool] += 1
        overall_counts[overall] += 1
        domains = []
        for dom in row.get("domains") or []:
            if isinstance(dom, Mapping):
                domains.append(
                    {
                        "domain_id": str(dom.get("domain_id", "")),
                        "domain_name": str(dom.get("domain_name", "")),
                        "judgment": str(dom.get("judgment", "")),
                        "rationale": dom.get("rationale"),
                    }
                )
        normalized_records.append(
            {
                "appraisal_id": str(row.get("appraisal_id", "")),
                "source_id": sid,
                "citekey": str(citekey),
                "study_label": str(row.get("study_label") or citekey),
                "tool": tool,
                "outcome": (
                    row.get("outcome")
                    or ("Primary outcome" if locale == "en" else "Birincil sonuç")
                ),
                "overall_judgment": overall,
                "assessor_id": str(row.get("assessor_id", "")),
                "assessor_kind": str(row.get("assessor_kind", "")),
                "domains": domains,
            }
        )

    grade_payload: dict[str, Any] | None = None
    if typed_records or meta_result is not None:
        tools_present = {r.tool for r in typed_records}
        design = "robins_i_v2" if tools_present == {"robins_i_v2"} else "rct"
        outcome_label = (
            (typed_records[0].outcome if typed_records and typed_records[0].outcome else None)
            or ("Birincil Sonuç" if locale == "tr" else "Primary Outcome")
        )
        try:
            grade_obj = evaluate_grade_certainty(
                outcome_name=outcome_label,
                study_design=design,
                meta_result=meta_result,
                appraisal_records=typed_records if typed_records else None,
                locale=locale,
            )
            grade_payload = grade_obj.model_dump(mode="json")
        except Exception:  # noqa: BLE001
            grade_payload = None

    return {
        "available": bool(normalized_records or grade_payload),
        "records": normalized_records,
        "tool_counts": dict(sorted(tool_counts.items())),
        "overall_counts": dict(sorted(overall_counts.items())),
        "grade": grade_payload,
    }


def _collect_meta_analysis(
    meta_input: Path | str | Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Compute or normalize meta-analysis summary from ``--meta-input``."""
    if meta_input is None:
        return None
    from research_intel.export.meta_analysis import run_meta_analysis

    raw: Any
    if isinstance(meta_input, Mapping):
        raw = dict(meta_input)
    else:
        raw = load_structured_input(Path(meta_input))

    if (
        isinstance(raw, Mapping)
        and raw.get("method") == "meta_analysis"
        and "random_effects" in raw
    ):
        return dict(raw)

    if isinstance(raw, list):
        return run_meta_analysis(raw, measure="auto", estimator="reml", ci_method="mkh")

    if isinstance(raw, Mapping):
        studies = raw.get("studies")
        if not isinstance(studies, list):
            raise ValueError(
                "Meta-analysis input JSON must be a list of studies, a {'studies': [...]} object, "
                "or a precomputed 'ri stats meta' result."
            )
        measure = str(raw.get("measure", "auto"))
        estimator = str(raw.get("estimator", "reml"))
        ci_method = str(raw.get("ci_method", "mkh"))
        confidence = float(raw.get("confidence", 0.95))
        return run_meta_analysis(
            studies,
            measure=measure,  # type: ignore[arg-type]
            estimator=estimator,  # type: ignore[arg-type]
            ci_method=ci_method,  # type: ignore[arg-type]
            confidence=confidence,
        )

    raise ValueError("Unsupported meta-analysis input format; expected JSON/YAML object or array.")


def _render_mini_forest_svg(meta: Mapping[str, Any], locale: Locale) -> str:
    """Render a clean pure-SVG Okabe-Ito mini forest plot for the Meta-Analysis section."""
    studies = list(meta.get("studies") or [])
    re_blk = meta.get("random_effects") or {}
    pi_blk = meta.get("prediction_interval") or {}
    if not studies or not isinstance(re_blk, Mapping):
        return ""

    xs: list[float] = [0.0]
    for st in studies:
        for key in ("yi", "ci_low", "ci_high"):
            val = st.get(key)
            if isinstance(val, (int, float)) and math.isfinite(val):
                xs.append(float(val))
    for key in ("estimate", "ci_low", "ci_high"):
        val = re_blk.get(key)
        if isinstance(val, (int, float)) and math.isfinite(val):
            xs.append(float(val))
    if isinstance(pi_blk, Mapping) and pi_blk.get("available"):
        for key in ("low", "high"):
            val = pi_blk.get(key)
            if isinstance(val, (int, float)) and math.isfinite(val):
                xs.append(float(val))

    lo_x = min(xs)
    hi_x = max(xs)
    span = max(hi_x - lo_x, 0.25)
    lo_x -= span * 0.12
    hi_x += span * 0.12

    width = 760
    label_x = 12
    plot_left = 230
    plot_right = 560
    val_x = 580
    row_h = 28
    top_pad = 36
    pooled_row_idx = len(studies)
    has_pi = bool(isinstance(pi_blk, Mapping) and pi_blk.get("available"))
    total_rows = len(studies) + (2 if has_pi else 1)
    height = top_pad + total_rows * row_h + 36

    def _map_x(val: float) -> float:
        return plot_left + ((val - lo_x) / (hi_x - lo_x)) * (plot_right - plot_left)

    zero_x = _map_x(0.0)
    hdr_study = "Çalışma" if locale == "tr" else "Study"
    hdr_eff = "Etki [%95 GA] · Ağırlık" if locale == "tr" else "Effect [95% CI] · Weight"
    lines: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" role="img" aria-label="Meta-analysis forest plot" class="forest-svg">',
        f'<text x="{label_x}" y="20" font-weight="700" font-size="12" fill="currentColor">'
        f"{_esc(hdr_study)}</text>",
        f'<text x="{val_x}" y="20" font-weight="700" font-size="12" fill="currentColor">'
        f"{_esc(hdr_eff)}</text>",
        f'<line x1="{plot_left}" y1="26" x2="{plot_right}" y2="26" '
        'stroke="currentColor" stroke-opacity="0.2" stroke-width="1"/>',
        f'<line x1="{zero_x:.1f}" y1="28" x2="{zero_x:.1f}" y2="{height - 24}" '
        f'stroke="{OKABE_ITO["vermillion"]}" stroke-dasharray="4 3" stroke-width="1.2"/>',
    ]

    for idx, st in enumerate(studies):
        cy = top_pad + idx * row_h + row_h / 2.0
        sid = str(st.get("label") or st.get("study_id") or f"Study {idx + 1}")
        yi = float(st.get("yi", 0.0))
        ci_l = float(st.get("ci_low", yi))
        ci_h = float(st.get("ci_high", yi))
        w_pct = float(st.get("weight_re_pct", 10.0))
        sq = max(4.0, min(11.0, 3.0 + math.sqrt(max(w_pct, 0.0))))
        x_pt = _map_x(yi)
        x_l = _map_x(ci_l)
        x_h = _map_x(ci_h)
        lines.append(
            f'<text x="{label_x}" y="{cy + 4:.1f}" font-size="11.5" fill="currentColor">'
            f"{_esc(sid[:30])}</text>"
        )
        lines.append(
            f'<line x1="{x_l:.1f}" y1="{cy:.1f}" x2="{x_h:.1f}" y2="{cy:.1f}" '
            f'stroke="{OKABE_ITO["blue"]}" stroke-width="2"/>'
        )
        lines.append(
            f'<rect x="{x_pt - sq / 2:.1f}" y="{cy - sq / 2:.1f}" width="{sq:.1f}" '
            f'height="{sq:.1f}" fill="{OKABE_ITO["blue"]}"/>'
        )
        lines.append(
            f'<text x="{val_x}" y="{cy + 4:.1f}" font-size="11" font-family="monospace" '
            f'fill="currentColor">{yi:+.2f} [{ci_l:+.2f}, {ci_h:+.2f}] ({w_pct:.1f}%)</text>'
        )

    # Pooled RE diamond
    p_cy = top_pad + pooled_row_idx * row_h + row_h / 2.0
    p_est = float(re_blk.get("estimate", 0.0))
    p_lo = float(re_blk.get("ci_low", p_est))
    p_hi = float(re_blk.get("ci_high", p_est))
    px_est, px_lo, px_hi = _map_x(p_est), _map_x(p_lo), _map_x(p_hi)
    est_tag = f"{str(re_blk.get('estimator', 'reml')).upper()}/{re_blk.get('ci_method', 'mkh')}"
    pooled_lbl = f"RE Havuz ({est_tag})" if locale == "tr" else f"RE Pooled ({est_tag})"
    lines.append(
        f'<text x="{label_x}" y="{p_cy + 4:.1f}" font-size="12" font-weight="700" '
        f'fill="{OKABE_ITO["green"]}">{_esc(pooled_lbl)}</text>'
    )
    lines.append(
        f'<polygon points="{px_lo:.1f},{p_cy:.1f} {px_est:.1f},{p_cy - 7:.1f} '
        f'{px_hi:.1f},{p_cy:.1f} {px_est:.1f},{p_cy + 7:.1f}" '
        f'fill="{OKABE_ITO["green"]}" stroke="{OKABE_ITO["green"]}" stroke-width="1"/>'
    )
    lines.append(
        f'<text x="{val_x}" y="{p_cy + 4:.1f}" font-size="11" font-weight="700" '
        f'font-family="monospace" fill="{OKABE_ITO["green"]}">'
        f"{p_est:+.2f} [{p_lo:+.2f}, {p_hi:+.2f}]</text>"
    )

    if has_pi:
        pi_cy = top_pad + (pooled_row_idx + 1) * row_h + row_h / 2.0
        pi_lo = float(pi_blk["low"])
        pi_hi = float(pi_blk["high"])
        pi_lbl = "95% Tahmin Aralığı (PI)" if locale == "tr" else "95% Prediction Interval"
        lines.append(
            f'<text x="{label_x}" y="{pi_cy + 4:.1f}" font-size="11" font-style="italic" '
            f'fill="{OKABE_ITO["purple"]}">{_esc(pi_lbl)}</text>'
        )
        lines.append(
            f'<line x1="{_map_x(pi_lo):.1f}" y1="{pi_cy:.1f}" x2="{_map_x(pi_hi):.1f}" '
            f'y2="{pi_cy:.1f}" stroke="{OKABE_ITO["purple"]}" stroke-width="3" '
            'stroke-dasharray="6 3"/>'
        )
        lines.append(
            f'<text x="{val_x}" y="{pi_cy + 4:.1f}" font-size="11" font-family="monospace" '
            f'fill="{OKABE_ITO["purple"]}">[{pi_lo:+.2f}, {pi_hi:+.2f}]</text>'
        )

    # Axis ticks
    axis_y = height - 18
    lines.append(
        f'<line x1="{plot_left}" y1="{axis_y}" x2="{plot_right}" y2="{axis_y}" '
        'stroke="currentColor" stroke-opacity="0.35" stroke-width="1"/>'
    )
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        val = lo_x + frac * (hi_x - lo_x)
        tx = _map_x(val)
        lines.append(
            f'<text x="{tx:.1f}" y="{axis_y + 13}" text-anchor="middle" font-size="10" '
            f'fill="currentColor" fill-opacity="0.7">{val:.2f}</text>'
        )
    lines.append("</svg>")
    return "\n".join(lines)


def _judgment_badge_class(judgment: str) -> str:
    norm = judgment.strip().lower()
    if norm in {"low", "low_concerns", "pass", "passed", "supported"}:
        return "badge-ok"
    if norm in {"some_concerns", "moderate", "unclear", "partially_supported", "pending"}:
        return "badge-warn"
    if norm in {
        "high",
        "serious",
        "critical",
        "serious_concerns",
        "fail",
        "failed",
        "contradicted",
        "overreach",
        "unsupported_nei",
        "retracted_blocked",
        "unverified_blocked",
    }:
        return "badge-danger"
    return "badge-muted"


def _tier_badge_class(tier: str) -> str:
    if tier == EvidenceTier.L1_FULLTEXT_SPAN.value:
        return "badge-ok"
    if tier == EvidenceTier.L2_ABSTRACT_ONLY.value:
        return "badge-warn"
    if tier == EvidenceTier.L3_METADATA_CITED.value:
        return "badge-info"
    return "badge-danger"


def _build_css() -> str:
    return f"""
:root {{
  --bg: #f7f9fc;
  --surface: #ffffff;
  --surface-alt: #f0f4f8;
  --border: #d5dde8;
  --ink: #17212b;
  --muted: #526275;
  --accent: {OKABE_ITO["blue"]};
  --ok: {OKABE_ITO["green"]};
  --warn: {OKABE_ITO["orange"]};
  --danger: {OKABE_ITO["vermillion"]};
  --spof: {OKABE_ITO["purple"]};
  --sky: {OKABE_ITO["sky"]};
  --shadow: 0 2px 10px rgba(15, 23, 42, 0.06);
  --radius: 10px;
}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
    --bg: #0f1620;
    --surface: #17212e;
    --surface-alt: #1e2a3a;
    --border: #2c3b4f;
    --ink: #ecf2f8;
    --muted: #9eb0c6;
    --shadow: 0 2px 12px rgba(0, 0, 0, 0.35);
  }}
}}
:root[data-theme="dark"] {{
  --bg: #0f1620;
  --surface: #17212e;
  --surface-alt: #1e2a3a;
  --border: #2c3b4f;
  --ink: #ecf2f8;
  --muted: #9eb0c6;
  --shadow: 0 2px 12px rgba(0, 0, 0, 0.35);
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  line-height: 1.5;
  font-size: 14px;
}}
.synthetic-banner {{
  background: var(--danger);
  color: #ffffff;
  padding: 10px 20px;
  font-weight: 700;
  text-align: center;
  letter-spacing: 0.02em;
}}
.topbar {{
  position: sticky;
  top: 0;
  z-index: 30;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  padding: 14px 24px;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  box-shadow: var(--shadow);
}}
.topbar h1 {{ margin: 0; font-size: 19px; line-height: 1.25; }}
.topbar-meta {{ font-size: 12px; color: var(--muted); margin-top: 3px; }}
.topbar-actions {{ display: flex; gap: 8px; align-items: center; }}
button, .pill-btn {{
  cursor: pointer;
  border: 1px solid var(--border);
  background: var(--surface-alt);
  color: var(--ink);
  border-radius: 6px;
  padding: 6px 12px;
  font-size: 12.5px;
  font-weight: 600;
}}
button:hover, .pill-btn:hover {{ border-color: var(--accent); }}
button.active, .pill-btn.active {{
  background: var(--accent);
  color: #ffffff;
  border-color: var(--accent);
}}
.container {{ max-width: 1320px; margin: 0 auto; padding: 20px 24px 64px; }}
.section {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 18px 20px;
  margin-bottom: 20px;
  box-shadow: var(--shadow);
}}
.section h2 {{
  margin: 0 0 14px;
  font-size: 16px;
  border-bottom: 1px solid var(--border);
  padding-bottom: 8px;
}}
.section h3 {{ margin: 16px 0 8px; font-size: 14px; }}
.gate-strip {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(185px, 1fr));
  gap: 10px;
  margin-bottom: 14px;
}}
.gate-card {{
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
  background: var(--surface-alt);
}}
.gate-card .gate-id {{ font-weight: 700; font-size: 12px; font-family: monospace; }}
.kpi-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
}}
.kpi-card {{
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
  background: var(--surface-alt);
}}
.kpi-val {{ font-size: 24px; font-weight: 800; line-height: 1.15; }}
.kpi-lbl {{ font-size: 12px; color: var(--muted); margin-top: 2px; }}
.kpi-sub {{ font-size: 11px; color: var(--muted); margin-top: 4px; }}
.badge {{
  display: inline-block;
  padding: 2px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  font-family: monospace;
  white-space: nowrap;
}}
.badge-ok {{
  background: rgba(0, 158, 115, 0.16); color: var(--ok); border: 1px solid var(--ok);
}}
.badge-warn {{
  background: rgba(230, 159, 0, 0.18); color: #9c6700; border: 1px solid var(--warn);
}}
:root[data-theme="dark"] .badge-warn {{ color: var(--warn); }}
.badge-danger {{
  background: rgba(213, 94, 0, 0.16); color: var(--danger); border: 1px solid var(--danger);
}}
.badge-info {{
  background: rgba(0, 114, 178, 0.16); color: var(--accent); border: 1px solid var(--accent);
}}
.badge-spof {{
  background: rgba(204, 121, 167, 0.2); color: var(--spof); border: 1px solid var(--spof);
}}
.badge-muted {{
  background: var(--surface-alt); color: var(--muted); border: 1px solid var(--border);
}}
.table-wrap {{ overflow-x: auto; }}
table {{
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}}
th, td {{
  text-align: left;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}}
th {{ background: var(--surface-alt); font-weight: 700; font-size: 12px; }}
tr.clickable {{ cursor: pointer; }}
tr.clickable:hover {{ background: var(--surface-alt); }}
.prisma-wrap {{
  overflow-x: auto;
  background: #ffffff;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px;
}}
.prisma-wrap svg {{ max-width: 100%; height: auto; display: block; margin: 0 auto; }}
.graph-controls {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
  align-items: center;
}}
.graph-canvas-wrap {{
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--surface-alt);
  overflow: hidden;
  position: relative;
}}
#synthesis-svg {{ width: 100%; height: 420px; display: block; }}
.graph-node {{ cursor: pointer; }}
.graph-node:hover rect {{ stroke-width: 3; }}
.legend {{
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  font-size: 12px;
  color: var(--muted);
  margin-top: 8px;
}}
.legend-dot {{
  display: inline-block;
  width: 10px;
  height: 10px;
  border-radius: 50%;
  margin-right: 4px;
  vertical-align: middle;
}}
.filter-bar {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
  align-items: center;
}}
.filter-bar input[type="search"] {{
  flex: 1 1 240px;
  padding: 7px 10px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--surface-alt);
  color: var(--ink);
  font-size: 13px;
}}
.callout {{
  border-left: 4px solid var(--accent);
  background: var(--surface-alt);
  padding: 10px 14px;
  border-radius: 0 6px 6px 0;
  margin: 10px 0;
}}
.callout-warn {{ border-left-color: var(--danger); }}
code {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  background: var(--surface-alt);
  padding: 1px 5px;
  border-radius: 4px;
}}
.drawer-backdrop {{
  position: fixed;
  inset: 0;
  background: rgba(10, 15, 24, 0.45);
  z-index: 40;
  display: none;
}}
.drawer-backdrop.open {{ display: block; }}
.trace-drawer {{
  position: fixed;
  top: 0;
  right: 0;
  width: min(560px, 95vw);
  height: 100vh;
  background: var(--surface);
  border-left: 2px solid var(--accent);
  z-index: 50;
  box-shadow: -8px 0 30px rgba(0, 0, 0, 0.28);
  display: none;
  flex-direction: column;
}}
.trace-drawer.open {{ display: flex; }}
.drawer-head {{
  padding: 14px 18px;
  border-bottom: 1px solid var(--border);
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}}
.drawer-body {{
  padding: 16px 18px;
  overflow-y: auto;
  flex: 1;
}}
.evidence-card {{
  border: 1px solid var(--border);
  border-left: 4px solid var(--accent);
  border-radius: 8px;
  padding: 12px;
  margin: 10px 0;
  background: var(--surface-alt);
}}
.quote-box {{
  font-style: italic;
  border-left: 3px solid var(--ok);
  padding: 6px 10px;
  margin: 8px 0;
  background: var(--surface);
  border-radius: 4px;
}}
.meta-kv {{ font-size: 12px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 10px; }}
.forest-svg {{ max-width: 100%; height: auto; }}
.muted {{ color: var(--muted); }}
.hidden {{ display: none !important; }}
@media print {{
  :root, :root[data-theme="dark"] {{
    --bg: #ffffff;
    --surface: #ffffff;
    --surface-alt: #f8fafc;
    --border: #cbd5e1;
    --ink: #000000;
    --muted: #334155;
    --shadow: none;
  }}
  .topbar {{ position: static; box-shadow: none; }}
  .topbar-actions, .graph-controls, .filter-bar, .drawer-backdrop {{ display: none !important; }}
  .section {{ break-inside: avoid; box-shadow: none; border: 1px solid #94a3b8; }}
  .trace-drawer.open {{
    position: static;
    width: 100%;
    height: auto;
    border: 1px solid #94a3b8;
    box-shadow: none;
    margin-top: 12px;
  }}
}}
""".strip()


def _build_js(locale: Locale) -> str:
    txt_open_claim = "İddia Detayı" if locale == "tr" else "Claim Detail"
    txt_open_source = "Kaynak Detayı" if locale == "tr" else "Source Detail"
    txt_open_ev = "Kanıt Detayı" if locale == "tr" else "Evidence Detail"
    txt_linked_ev = "Bağlı Kanıt Birimleri" if locale == "tr" else "Linked Evidence Units"
    txt_linked_claims = "Bağlı İddialar" if locale == "tr" else "Linked Claims"
    txt_source = "Kaynak" if locale == "tr" else "Source"
    txt_page = "Sayfa" if locale == "tr" else "Page"
    txt_charspan = "Karakter Aralığı" if locale == "tr" else "Charspan"
    txt_tier = "Katman" if locale == "tr" else "Tier"
    txt_anchor = "Çapa" if locale == "tr" else "Anchor"
    txt_caveats = "Kapsam Şerhleri" if locale == "tr" else "Scope Caveats"
    txt_no_nodes = (
        "Filtre ile eşleşen graf düğümü yok."
        if locale == "tr"
        else "No graph nodes match filter."
    )

    return f"""
(function() {{
  "use strict";
  var dataEl = document.getElementById("ri-dossier-data");
  if (!dataEl) {{ return; }}
  var DATA = JSON.parse(dataEl.textContent || "{{}}");

  var sourcesById = Object.create(null);
  (DATA.sources || []).forEach(function(s) {{ sourcesById[s.source_id] = s; }});
  var evidenceById = Object.create(null);
  (DATA.evidence || []).forEach(function(e) {{ evidenceById[e.evidence_id] = e; }});
  var claimsById = Object.create(null);
  (DATA.claims || []).forEach(function(c) {{ claimsById[c.claim_id] = c; }});

  function el(tag, attrs, text) {{
    var node = document.createElement(tag);
    if (attrs) {{
      Object.keys(attrs).forEach(function(k) {{
        if (attrs[k] !== null && attrs[k] !== undefined) {{
          node.setAttribute(k, String(attrs[k]));
        }}
      }});
    }}
    if (text !== undefined && text !== null) {{
      node.textContent = String(text);
    }}
    return node;
  }}

  function svgEl(tag, attrs, text) {{
    var node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    if (attrs) {{
      Object.keys(attrs).forEach(function(k) {{
        if (attrs[k] !== null && attrs[k] !== undefined) {{
          node.setAttribute(k, String(attrs[k]));
        }}
      }});
    }}
    if (text !== undefined && text !== null) {{
      node.textContent = String(text);
    }}
    return node;
  }}

  // Theme toggle
  var themeBtn = document.getElementById("btn-theme");
  if (themeBtn) {{
    themeBtn.addEventListener("click", function() {{
      var root = document.documentElement;
      var cur = root.getAttribute("data-theme");
      if (cur === "dark") {{
        root.setAttribute("data-theme", "light");
      }} else if (cur === "light") {{
        root.setAttribute("data-theme", "dark");
      }} else {{
        var mq = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)");
        var prefersDark = Boolean(mq && mq.matches);
        root.setAttribute("data-theme", prefersDark ? "light" : "dark");
      }}
    }});
  }}
  var printBtn = document.getElementById("btn-print");
  if (printBtn) {{
    printBtn.addEventListener("click", function() {{ window.print(); }});
  }}

  // Cross-traceability slide-over drawer
  var drawer = document.getElementById("trace-drawer");
  var backdrop = document.getElementById("drawer-backdrop");
  var drawerTitle = document.getElementById("drawer-title");
  var drawerBody = document.getElementById("drawer-body");
  var closeBtn = document.getElementById("drawer-close");

  function openDrawer(titleText, contentNodes) {{
    if (!drawer || !drawerBody) {{ return; }}
    drawerTitle.textContent = titleText;
    while (drawerBody.firstChild) {{ drawerBody.removeChild(drawerBody.firstChild); }}
    contentNodes.forEach(function(n) {{ drawerBody.appendChild(n); }});
    drawer.classList.add("open");
    if (backdrop) {{ backdrop.classList.add("open"); }}
  }}
  function closeDrawer() {{
    if (drawer) {{ drawer.classList.remove("open"); }}
    if (backdrop) {{ backdrop.classList.remove("open"); }}
  }}
  if (closeBtn) {{ closeBtn.addEventListener("click", closeDrawer); }}
  if (backdrop) {{ backdrop.addEventListener("click", closeDrawer); }}
  document.addEventListener("keydown", function(ev) {{
    if (ev.key === "Escape") {{ closeDrawer(); }}
  }});

  function tierCls(tier) {{
    if (tier === "L1_FULLTEXT_SPAN") {{ return "badge-ok"; }}
    if (tier === "L2_ABSTRACT_ONLY") {{ return "badge-warn"; }}
    return "badge-danger";
  }}

  function buildEvidenceCard(ev, relation) {{
    var src = sourcesById[ev.source_id] || null;
    var card = el("div", {{"class": "evidence-card"}});
    var head = el("div", {{"class": "meta-kv"}});
    head.appendChild(el("code", null, ev.evidence_id));
    if (relation) {{
      head.appendChild(el("span", {{"class": "badge badge-info"}}, relation));
    }}
    head.appendChild(el("span", {{"class": "badge badge-ok"}}, ev.evidence_tier));
    if (ev.data_origin === "synthetic_demo") {{
      head.appendChild(el("span", {{"class": "badge badge-danger"}}, "synthetic_demo"));
    }}
    card.appendChild(head);
    card.appendChild(el("div", {{"class": "quote-box"}}, ev.verbatim_quote));

    var anchorMeta = el("div", {{"class": "meta-kv"}});
    var pageTxt = ev.page_no !== null && ev.page_no !== undefined ? String(ev.page_no) : "-";
    var spanTxt = ev.charspan ? ("[" + ev.charspan[0] + ", " + ev.charspan[1] + "]") : "-";
    anchorMeta.appendChild(el("span", null, "{txt_page}: " + pageTxt));
    anchorMeta.appendChild(el("span", null, "{txt_charspan}: " + spanTxt));
    var ancTxt = "{txt_anchor}: " + ev.anchor_status + " (" + ev.parser_engine + ")";
    anchorMeta.appendChild(el("span", null, ancTxt));
    card.appendChild(anchorMeta);

    if (src) {{
      var boxStyle = "margin-top:8px;padding-top:6px;border-top:1px solid var(--border);";
      var srcBox = el("div", {{"class": "meta-kv", "style": boxStyle}});
      srcBox.appendChild(el("strong", null, "{txt_source}: @" + src.citekey));
      srcBox.appendChild(el("span", null, src.title));
      srcBox.appendChild(el("code", null, src.doi ? ("DOI: " + src.doi) : "DOI: N/A"));
      var tBadge = el("span", {{"class": "badge " + tierCls(src.evidence_tier)}},
        "{txt_tier}: " + src.evidence_tier);
      srcBox.appendChild(tBadge);
      card.appendChild(srcBox);
    }}
    return card;
  }}

  function inspectClaim(claimId) {{
    var claim = claimsById[claimId];
    if (!claim) {{ return; }}
    var nodes = [];
    var meta = el("div", {{"class": "meta-kv"}});
    meta.appendChild(el("code", null, claim.claim_id));
    meta.appendChild(el("span", {{"class": "badge badge-info"}}, claim.modality));
    meta.appendChild(el("span", {{"class": "badge badge-ok"}}, claim.strongest_evidence_tier));
    meta.appendChild(el("span", {{"class": "badge badge-warn"}}, claim.entailment_status));
    nodes.push(meta);
    var stStyle = "font-size:15px;font-weight:600;margin:10px 0;";
    nodes.push(el("p", {{"style": stStyle}}, claim.statement));
    if (claim.scope_caveats && claim.scope_caveats.length) {{
      nodes.push(el("h3", null, "{txt_caveats}"));
      var ul = el("ul", null);
      claim.scope_caveats.forEach(function(cv) {{ ul.appendChild(el("li", null, cv)); }});
      nodes.push(ul);
    }}
    nodes.push(el("h3", null, "{txt_linked_ev} (" + (claim.evidence_links || []).length + ")"));
    (claim.evidence_links || []).forEach(function(link) {{
      var ev = evidenceById[link.evidence_id];
      if (ev) {{
        nodes.push(buildEvidenceCard(ev, link.relation));
      }} else {{
        nodes.push(el("div", {{"class": "callout callout-warn"}}, link.evidence_id + " (missing)"));
      }}
    }});
    openDrawer("{txt_open_claim}: " + claim.claim_id, nodes);
  }}

  function inspectEvidence(evId) {{
    var ev = evidenceById[evId];
    if (!ev) {{ return; }}
    var nodes = [buildEvidenceCard(ev, ev.kind)];
    var linkedClaims = (DATA.claims || []).filter(function(c) {{
      return (c.evidence_links || []).some(function(l) {{ return l.evidence_id === evId; }});
    }});
    nodes.push(el("h3", null, "{txt_linked_claims} (" + linkedClaims.length + ")"));
    linkedClaims.forEach(function(c) {{
      var btnStyle = "display:block;width:100%;text-align:left;margin:6px 0;";
      var btn = el("button", {{"type": "button", "style": btnStyle}},
        c.claim_id + ": " + c.statement);
      btn.addEventListener("click", function() {{ inspectClaim(c.claim_id); }});
      nodes.push(btn);
    }});
    openDrawer("{txt_open_ev}: " + ev.evidence_id, nodes);
  }}

  function inspectSource(sourceId) {{
    var src = sourcesById[sourceId];
    if (!src) {{ return; }}
    var nodes = [];
    var meta = el("div", {{"class": "meta-kv"}});
    meta.appendChild(el("code", null, "@" + src.citekey));
    meta.appendChild(el("code", null, src.source_id));
    meta.appendChild(el("span", {{"class": "badge badge-info"}}, src.evidence_tier));
    meta.appendChild(el("span", {{"class": "badge badge-muted"}}, src.retraction_status));
    nodes.push(meta);
    nodes.push(el("p", {{"style": "font-size:15px;font-weight:600;margin:10px 0;"}}, src.title));
    var bibLine = src.authors + " (" + (src.year || "n.d.") + ") · "
      + (src.venue || "N/A") + " · DOI: " + (src.doi || "N/A");
    nodes.push(el("p", {{"class": "muted"}}, bibLine));
    var evs = (DATA.evidence || []).filter(function(e) {{ return e.source_id === sourceId; }});
    nodes.push(el("h3", null, "{txt_linked_ev} (" + evs.length + ")"));
    evs.forEach(function(ev) {{ nodes.push(buildEvidenceCard(ev, ev.kind)); }});
    openDrawer("{txt_open_source}: @" + src.citekey, nodes);
  }}

  document.querySelectorAll("[data-claim-id]").forEach(function(row) {{
    var cid = row.getAttribute("data-claim-id");
    row.addEventListener("click", function() {{ inspectClaim(cid); }});
    row.addEventListener("keydown", function(ev) {{
      if (ev.key === "Enter" || ev.key === " ") {{ ev.preventDefault(); inspectClaim(cid); }}
    }});
  }});
  document.querySelectorAll("[data-source-id]").forEach(function(row) {{
    var sid = row.getAttribute("data-source-id");
    row.addEventListener("click", function() {{ inspectSource(sid); }});
    row.addEventListener("keydown", function(ev) {{
      if (ev.key === "Enter" || ev.key === " ") {{ ev.preventDefault(); inspectSource(sid); }}
    }});
  }});

  // Traceability tab + search filter
  var tabBtns = document.querySelectorAll("[data-trace-tab]");
  var claimsPanel = document.getElementById("panel-claims");
  var sourcesPanel = document.getElementById("panel-sources");
  tabBtns.forEach(function(btn) {{
    btn.addEventListener("click", function() {{
      var target = btn.getAttribute("data-trace-tab");
      tabBtns.forEach(function(b) {{ b.classList.toggle("active", b === btn); }});
      if (claimsPanel) {{ claimsPanel.classList.toggle("hidden", target !== "claims"); }}
      if (sourcesPanel) {{ sourcesPanel.classList.toggle("hidden", target !== "sources"); }}
    }});
  }});

  var searchInput = document.getElementById("trace-search");
  if (searchInput) {{
    searchInput.addEventListener("input", function() {{
      var q = searchInput.value.trim().toLowerCase();
      document.querySelectorAll("tbody tr[data-search]").forEach(function(tr) {{
        var hay = (tr.getAttribute("data-search") || "").toLowerCase();
        tr.classList.toggle("hidden", q !== "" && hay.indexOf(q) === -1);
      }});
    }});
  }}

  // Interactive Synthesis Graph SVG renderer (zero external deps)
  var svg = document.getElementById("synthesis-svg");
  var graphData = DATA.synthesis_graph || null;
  if (svg && graphData && graphData.available) {{
    var edgeColors = {{
      "SUPPORTS": "{OKABE_ITO["green"]}",
      "CONTRADICTS": "{OKABE_ITO["vermillion"]}",
      "QUALIFIES": "{OKABE_ITO["orange"]}",
      "EXTENDS": "{OKABE_ITO["blue"]}"
    }};
    var activeRel = "ALL";
    var spofOnly = false;
    var zoomScale = 1.0;

    function dashFor(rel) {{
      if (rel === "CONTRADICTS") {{ return "7 4"; }}
      if (rel === "QUALIFIES") {{ return "3 3"; }}
      return "";
    }}

    function renderGraph() {{
      while (svg.firstChild) {{ svg.removeChild(svg.firstChild); }}
      var allNodes = graphData.nodes || [];
      var allEdges = (graphData.edges || []).filter(function(e) {{
        return activeRel === "ALL" || e.relation === activeRel;
      }});
      var activeNodeSet = Object.create(null);
      if (activeRel !== "ALL") {{
        allEdges.forEach(function(e) {{
          activeNodeSet[e.from_id] = true;
          activeNodeSet[e.to_id] = true;
        }});
      }}
      var nodes = allNodes.filter(function(n) {{
        if (spofOnly && !n.is_spof) {{ return false; }}
        if (activeRel !== "ALL" && !activeNodeSet[n.id]) {{ return false; }}
        return true;
      }});
      var keptIds = Object.create(null);
      nodes.forEach(function(n) {{ keptIds[n.id] = true; }});
      var edges = allEdges.filter(function(e) {{ return keptIds[e.from_id] && keptIds[e.to_id]; }});

      var baseW = 980;
      var evNodes = nodes.filter(function(n) {{ return n.kind !== "claim"; }});
      var clNodes = nodes.filter(function(n) {{ return n.kind === "claim"; }});
      var maxCol = Math.max(evNodes.length, clNodes.length, 1);
      var baseH = Math.max(360, maxCol * 110 + 70);
      var vb = "0 0 " + Math.round(baseW / zoomScale) + " " + Math.round(baseH / zoomScale);
      svg.setAttribute("viewBox", vb);

      if (!nodes.length) {{
        var emptyTxt = svgEl(
          "text", {{x: 40, y: 60, fill: "currentColor", "font-size": 14}}, "{txt_no_nodes}"
        );
        svg.appendChild(emptyTxt);
        return;
      }}

      var defs = svgEl("defs");
      Object.keys(edgeColors).forEach(function(rel) {{
        var mk = svgEl("marker", {{
          id: "arr-" + rel,
          viewBox: "0 0 10 10",
          refX: 9,
          refY: 5,
          markerWidth: 7,
          markerHeight: 7,
          orient: "auto-start-reverse"
        }});
        mk.appendChild(svgEl("path", {{d: "M 0 0 L 10 5 L 0 10 z", fill: edgeColors[rel]}}));
        defs.appendChild(mk);
      }});
      svg.appendChild(defs);

      var pos = Object.create(null);
      var boxW = 290;
      var boxH = 68;
      evNodes.forEach(function(n, idx) {{
        pos[n.id] = {{x: 48, y: 36 + idx * 104, w: boxW, h: boxH}};
      }});
      clNodes.forEach(function(n, idx) {{
        var colX = evNodes.length ? 560 : 320;
        pos[n.id] = {{x: colX, y: 36 + idx * 112, w: boxW + 40, h: boxH + 8}};
      }});

      edges.forEach(function(e) {{
        var p1 = pos[e.from_id];
        var p2 = pos[e.to_id];
        if (!p1 || !p2) {{ return; }}
        var color = edgeColors[e.relation] || "{OKABE_ITO["blue"]}";
        var x1, y1, x2, y2, mx, my, pathD;
        if (Math.abs(p1.x - p2.x) < 20) {{
          x1 = p1.x + p1.w;
          y1 = p1.y + p1.h / 2;
          x2 = p2.x + p2.w;
          y2 = p2.y + p2.h / 2;
          var bendX = Math.max(x1, x2) + 74;
          pathD = "M " + x1 + " " + y1 + " C " + bendX + " " + y1
            + ", " + bendX + " " + y2 + ", " + x2 + " " + y2;
          mx = bendX - 18;
          my = (y1 + y2) / 2;
        }} else {{
          x1 = p1.x + p1.w;
          y1 = p1.y + p1.h / 2;
          x2 = p2.x;
          y2 = p2.y + p2.h / 2;
          mx = (x1 + x2) / 2;
          my = (y1 + y2) / 2 - 6;
          pathD = "M " + x1 + " " + y1 + " C " + mx + " " + y1
            + ", " + mx + " " + y2 + ", " + x2 + " " + y2;
        }}
        svg.appendChild(svgEl("path", {{
          d: pathD,
          fill: "none",
          stroke: color,
          "stroke-width": e.relation === "CONTRADICTS" ? 2.6 : 2,
          "stroke-dasharray": dashFor(e.relation),
          "marker-end": "url(#arr-" + e.relation + ")"
        }}));
        var lblTxt = e.relation + (e.difference_axis ? (" (" + e.difference_axis + ")") : "");
        svg.appendChild(svgEl("text", {{
          x: mx,
          y: my,
          "text-anchor": "middle",
          "font-size": 10.5,
          "font-weight": 700,
          fill: color
        }}, lblTxt));
      }});

      nodes.forEach(function(n) {{
        var p = pos[n.id];
        var gAttrs = {{
          "class": "graph-node", "tabindex": "0", "role": "button", "aria-label": n.id
        }};
        var g = svgEl("g", gAttrs);
        var baseStroke = n.kind === "claim" ? "{OKABE_ITO["blue"]}" : "{OKABE_ITO["green"]}";
        var stroke = n.is_spof ? "{OKABE_ITO["purple"]}" : baseStroke;
        if (n.is_spof) {{
          g.appendChild(svgEl("rect", {{
            x: p.x - 4,
            y: p.y - 4,
            width: p.w + 8,
            height: p.h + 8,
            rx: 10,
            fill: "none",
            stroke: "{OKABE_ITO["purple"]}",
            "stroke-width": 2,
            "stroke-dasharray": "5 3"
          }}));
        }}
        g.appendChild(svgEl("rect", {{
          x: p.x,
          y: p.y,
          width: p.w,
          height: p.h,
          rx: 8,
          fill: "var(--surface)",
          stroke: stroke,
          "stroke-width": n.is_spof ? 2.8 : 2
        }}));
        var headerText = n.id + (n.citekey ? (" · @" + n.citekey) : "")
          + (n.is_spof ? " [SPOF]" : "");
        g.appendChild(svgEl("text", {{
          x: p.x + 10,
          y: p.y + 19,
          "font-size": 11,
          "font-weight": 700,
          "font-family": "monospace",
          fill: stroke
        }}, headerText.slice(0, 44)));

        var line1 = n.label.slice(0, 42);
        var line2 = n.label.length > 42 ? n.label.slice(42, 82) : "";
        var t1Attrs = {{x: p.x + 10, y: p.y + 38, "font-size": 11.5, fill: "currentColor"}};
        g.appendChild(svgEl("text", t1Attrs, line1));
        if (line2) {{
          var t2Attrs = {{x: p.x + 10, y: p.y + 54, "font-size": 11.5, fill: "currentColor"}};
          g.appendChild(svgEl("text", t2Attrs, line2));
        }}
        g.addEventListener("click", function() {{
          if (n.kind === "claim") {{ inspectClaim(n.id); }} else {{ inspectEvidence(n.id); }}
        }});
        g.addEventListener("keydown", function(ev) {{
          if (ev.key === "Enter" || ev.key === " ") {{
            ev.preventDefault();
            if (n.kind === "claim") {{ inspectClaim(n.id); }} else {{ inspectEvidence(n.id); }}
          }}
        }});
        svg.appendChild(g);
      }});
    }}

    document.querySelectorAll("[data-rel-filter]").forEach(function(btn) {{
      btn.addEventListener("click", function() {{
        activeRel = btn.getAttribute("data-rel-filter") || "ALL";
        document.querySelectorAll("[data-rel-filter]").forEach(function(b) {{
          b.classList.toggle("active", b === btn);
        }});
        renderGraph();
      }});
    }});
    var spofBtn = document.getElementById("btn-spof-only");
    if (spofBtn) {{
      spofBtn.addEventListener("click", function() {{
        spofOnly = !spofOnly;
        spofBtn.classList.toggle("active", spofOnly);
        renderGraph();
      }});
    }}
    var resetBtn = document.getElementById("btn-graph-reset");
    if (resetBtn) {{
      resetBtn.addEventListener("click", function() {{
        activeRel = "ALL";
        spofOnly = false;
        zoomScale = 1.0;
        document.querySelectorAll("[data-rel-filter]").forEach(function(b) {{
          b.classList.toggle("active", b.getAttribute("data-rel-filter") === "ALL");
        }});
        if (spofBtn) {{ spofBtn.classList.remove("active"); }}
        renderGraph();
      }});
    }}
    renderGraph();
  }}
}})();
""".strip()


def render_html_dossier(
    ws: Workspace,
    *,
    meta_input: Path | str | Mapping[str, Any] | None = None,
    locale: str = "auto",
) -> tuple[str, dict[str, Any]]:
    """Build a complete self-contained offline HTML5 Evidence Dossier and summary metadata."""
    resolved_locale = _resolve_locale(locale, ws)
    lbl = _labels(resolved_locale)
    cfg = ws.load_config()
    catalog = ws.load_catalog()
    sorted_sources = sorted(catalog.sources, key=sort_key)
    evidence_list = load_evidence(ws)
    claims_list = load_claims(ws)

    sources_by_id = {s.source_id: s for s in sorted_sources}
    evidence_by_id = {e.evidence_id: e for e in evidence_list}
    claims_by_id = {c.claim_id: c for c in claims_list}

    gate_summary, gate_details = _collect_gates(ws)
    prisma_info = _collect_prisma(ws, resolved_locale)
    graph_info = _collect_synthesis_graph(ws, sources_by_id, evidence_by_id, claims_by_id)
    meta_info = _collect_meta_analysis(meta_input)
    appraisal_info = _collect_appraisals_and_grade(ws, sources_by_id, meta_info, resolved_locale)
    prov_chain = verify_provenance_chain(ws)
    try:
        prov_events = load_events(ws)
    except Exception:  # noqa: BLE001
        prov_events = []

    tier_counts = Counter(s.evidence_tier.value for s in sorted_sources)
    entailment_counts = Counter(c.entailment.status.value for c in claims_list)
    has_synthetic = (
        any(e.data_origin == "synthetic_demo" for e in evidence_list)
        or any("synthetic_demo" in (s.tags or []) for s in sorted_sources)
        or "synthetic_demo" in cfg.title.lower()
        or "sentetik" in cfg.title.lower()
    )
    generated_at = utc_now_iso()

    # Interactive JSON payload embedded safely (strictly redacted & script-escaped)
    embedded_data: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_version": __version__,
        "workspace_id": cfg.workspace_id,
        "title": cfg.title,
        "locale": resolved_locale,
        "pack_id": cfg.active_pack.pack_id,
        "generated_at": generated_at,
        "has_synthetic_demo": has_synthetic,
        "sources": [
            {
                "source_id": s.source_id,
                "citekey": s.citekey,
                "title": s.csl.title,
                "authors": _fmt_authors_short(s.csl.author or []),
                "year": extract_year(s) or None,
                "venue": s.csl.container_title,
                "doi": normalize_doi(s.identifiers.doi or s.csl.DOI),
                "evidence_tier": s.evidence_tier.value,
                "verification_status": s.verification.status.value,
                "retraction_status": s.verification.retraction_status,
                "lifecycle_status": s.lifecycle_status,
            }
            for s in sorted_sources
        ],
        "evidence": [
            {
                "evidence_id": e.evidence_id,
                "source_id": e.source_id,
                "evidence_tier": e.evidence_tier.value,
                "kind": e.kind,
                "verbatim_quote": e.verbatim_quote,
                "page_no": e.anchor.page_no,
                "charspan": list(e.anchor.charspan) if e.anchor.charspan else None,
                "section_path": e.anchor.section_path,
                "parser_engine": e.anchor.parser_engine,
                "anchor_status": e.anchor.anchor_status,
                "anchor_verified": e.anchor_verified,
                "data_origin": e.data_origin,
            }
            for e in evidence_list
        ],
        "claims": [
            {
                "claim_id": c.claim_id,
                "statement": c.statement,
                "modality": c.modality,
                "strongest_evidence_tier": c.strongest_evidence_tier.value,
                "entailment_status": c.entailment.status.value,
                "scope_caveats": list(c.scope_caveats),
                "evidence_links": [
                    {"evidence_id": lk.evidence_id, "relation": lk.relation}
                    for lk in c.evidence_links
                ],
            }
            for c in claims_list
        ],
        "synthesis_graph": graph_info,
    }

    # --- Build HTML sections ---
    parts: list[str] = [
        "<!DOCTYPE html>",
        f'<html lang="{resolved_locale}">',
        "<head>",
        '<meta charset="UTF-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f'<meta http-equiv="Content-Security-Policy" content="{STRICT_CSP_POLICY}">',
        f"<title>{_esc(cfg.title)} — Evidence Dossier</title>",
        f"<style>{_build_css()}</style>",
        "</head>",
        "<body>",
    ]

    if has_synthetic:
        parts.append(
            f'<div class="synthetic-banner" role="alert">{_esc(lbl["synthetic_banner"])}</div>'
        )

    parts.extend(
        [
            '<header class="topbar">',
            "<div>",
            f"<h1>{_esc(cfg.title)}</h1>",
            (
                f'<div class="topbar-meta">{_esc(lbl["subtitle"])} · '
                f"<code>{_esc(cfg.workspace_id)}</code> · "
                f"pack: <code>{_esc(cfg.active_pack.pack_id)}</code> · "
                f"v{_esc(__version__)} · {_esc(generated_at)}</div>"
            ),
            "</div>",
            '<div class="topbar-actions">',
            f'<button id="btn-theme" type="button">{_esc(lbl["theme_toggle"])}</button>',
            f'<button id="btn-print" type="button">{_esc(lbl["print_btn"])}</button>',
            "</div>",
            "</header>",
            '<main class="container">',
        ]
    )

    # (a) Capability Gates & KPI Strip
    parts.append('<section class="section" id="sec-kpi">')
    parts.append(f'<h2>{_esc(lbl["sec_kpi"])}</h2>')
    parts.append('<div class="gate-strip">')
    for gate_id in (
        "CG1_WORKSPACE_VALID",
        "CG2_SOURCES_VERIFIED",
        "CG3_EVIDENCE_LINKED",
        "CG4_CLAIMS_AUDITED",
        "CG5_PACK_VALIDATED",
    ):
        g_status = gate_summary.get(gate_id, "pending")
        g_detail = gate_details.get(gate_id, {})
        b_cls = _judgment_badge_class(g_status)
        issues_n = int(g_detail.get("blocking_issues_count", 0))
        parts.append(
            f'<div class="gate-card"><div class="gate-id">{_esc(gate_id)}</div>'
            '<div style="margin-top:6px">'
            f'<span class="badge {b_cls}">{_esc(g_status.upper())}</span>'
            + (f' <span class="muted">({issues_n} issue)</span>' if issues_n else "")
            + "</div></div>"
        )
    parts.append("</div>")

    tier_sub = (
        f"L1:{tier_counts.get('L1_FULLTEXT_SPAN', 0)} · "
        f"L2:{tier_counts.get('L2_ABSTRACT_ONLY', 0)} · "
        f"L3:{tier_counts.get('L3_METADATA_CITED', 0)} · "
        f"Retracted:{tier_counts.get('RETRACTED_BLOCKED', 0)}"
    )
    claims_sub = (
        f"SUPPORTED:{entailment_counts.get('SUPPORTED', 0)} · "
        f"PENDING:{entailment_counts.get('PENDING', 0)}"
    )
    graph_edges_n = len(graph_info.get("edges") or [])
    contra_n = sum(1 for e in (graph_info.get("edges") or []) if e.get("relation") == "CONTRADICTS")
    spof_n = len(graph_info.get("spof_source_ids") or [])
    appraisals_n = len(appraisal_info.get("records") or [])
    prov_total = int(prov_chain.get("events_total", len(prov_events)))
    tools_sub = ", ".join(appraisal_info.get("tool_counts", {}).keys()) or "-"

    kpi_cards = [
        (len(sorted_sources), lbl["kpi_sources"], tier_sub),
        (len(evidence_list), lbl["kpi_evidence"], "L1/L2/L3 anchored"),
        (len(claims_list), lbl["kpi_claims"], claims_sub),
        (appraisals_n, lbl["kpi_appraisals"], tools_sub),
        (graph_edges_n, lbl["kpi_edges"], f"CONTRADICTS:{contra_n} · SPOF:{spof_n}"),
        (prov_total, lbl["kpi_prov"], "SHA-256 " + ("OK" if prov_chain.get("ok") else "FAIL")),
    ]
    parts.append('<div class="kpi-grid">')
    for val, label_txt, sub_txt in kpi_cards:
        parts.append(
            f'<div class="kpi-card"><div class="kpi-val">{_esc(val)}</div>'
            f'<div class="kpi-lbl">{_esc(label_txt)}</div>'
            f'<div class="kpi-sub">{_esc(sub_txt)}</div></div>'
        )
    parts.append("</div></section>")

    # (b) Inline SVG PRISMA 2020
    parts.append('<section class="section" id="sec-prisma">')
    parts.append(f'<h2>{_esc(lbl["sec_prisma"])}</h2>')
    if prisma_info["available"] and prisma_info["svg"]:
        sha_val = prisma_info.get("counts_sha256") or ""
        st_inc = prisma_info["counts"].get("studies_included", 0)
        rep_inc = prisma_info["counts"].get("reports_of_included_studies", 0)
        parts.append(
            '<div class="meta-kv" style="margin-bottom:10px">'
            f'<span>counts_sha256: <code>{_esc(sha_val[:16])}...</code></span>'
            f"<span>studies_included: <strong>{_esc(st_inc)}</strong></span>"
            f"<span>reports_included: <strong>{_esc(rep_inc)}</strong></span>"
            "</div>"
        )
        parts.append(f'<div class="prisma-wrap">{prisma_info["svg"]}</div>')
    elif prisma_info.get("errors"):
        parts.append(
            '<div class="callout callout-warn">'
            + "<br>".join(_esc(e) for e in prisma_info["errors"])
            + "</div>"
        )
    else:
        parts.append(f'<p class="muted">{_esc(lbl["no_prisma"])}</p>')
    parts.append("</section>")

    # (c) Interactive Synthesis Graph & Retraction SPOF
    parts.append('<section class="section" id="sec-graph">')
    parts.append(f'<h2>{_esc(lbl["sec_graph"])}</h2>')
    if graph_info.get("available"):
        def _rel_btn(rel_val: str, text_val: str, *, active: bool = False) -> str:
            cls = "pill-btn active" if active else "pill-btn"
            return (
                f'<button type="button" class="{cls}" '
                f'data-rel-filter="{rel_val}">{_esc(text_val)}</button>'
            )

        def _leg_dot(hex_color: str, label_text: str) -> str:
            return (
                f'<span><i class="legend-dot" style="background:{hex_color}"></i>'
                f"{label_text}</span>"
            )

        parts.extend(
            [
                '<div class="graph-controls">',
                _rel_btn("ALL", lbl["filter_all"], active=True),
                _rel_btn("SUPPORTS", "SUPPORTS"),
                _rel_btn("CONTRADICTS", "CONTRADICTS"),
                _rel_btn("QUALIFIES", "QUALIFIES"),
                _rel_btn("EXTENDS", "EXTENDS"),
                (
                    '<button type="button" class="pill-btn" '
                    f'id="btn-spof-only">{_esc(lbl["spof_only"])}</button>'
                ),
                (
                    '<button type="button" class="pill-btn" '
                    f'id="btn-graph-reset">{_esc(lbl["reset_view"])}</button>'
                ),
                "</div>",
                (
                    '<div class="graph-canvas-wrap"><svg id="synthesis-svg" role="img" '
                    'aria-label="Interactive synthesis graph"></svg></div>'
                ),
                '<div class="legend">',
                _leg_dot(OKABE_ITO["green"], "SUPPORTS"),
                _leg_dot(OKABE_ITO["vermillion"], "CONTRADICTS"),
                _leg_dot(OKABE_ITO["orange"], "QUALIFIES"),
                _leg_dot(OKABE_ITO["blue"], "EXTENDS"),
                _leg_dot(OKABE_ITO["purple"], "Retraction SPOF"),
                "</div>",
            ]
        )
        # SPOF leaderboard table
        spof_rows = [r for r in (graph_info.get("spof_leaderboard") or []) if r.get("is_spof")]
        if spof_rows:
            parts.append(f'<h3>{_esc(lbl["spof_heading"])}</h3>')
            parts.append(
                '<div class="table-wrap"><table><thead><tr>'
                "<th>Source</th><th>Citekey</th><th>Collapsed Claims</th>"
                "<th>Orphaned Edges</th><th>Blast Radius</th></tr></thead><tbody>"
            )
            for row in spof_rows:
                ck_disp = _esc(row.get("citekey") or "-")
                parts.append(
                    "<tr>"
                    f"<td><code>{_esc(row.get('source_id'))}</code></td>"
                    f"<td><span class='badge badge-spof'>@{ck_disp}</span></td>"
                    f"<td>{_esc(', '.join(row.get('collapsed_claims') or []))}</td>"
                    f"<td>{_esc(row.get('orphaned_edges_count', 0))}</td>"
                    f"<td><strong>{_esc(row.get('blast_radius_score', 0))}</strong></td>"
                    "</tr>"
                )
            parts.append("</tbody></table></div>")
        # Research gaps
        gaps = graph_info.get("gaps") or []
        if gaps:
            parts.append(f'<h3>{_esc(lbl["gaps_heading"])}</h3><ul>')
            for g in gaps:
                parts.append(
                    f"<li><span class='badge badge-warn'>{_esc(g['priority'])}</span> "
                    f"<code>{_esc(g['gap_id'])}</code>: {_esc(g['statement'])}</li>"
                )
            parts.append("</ul>")
    else:
        parts.append(f'<p class="muted">{_esc(lbl["no_graph"])}</p>')
    parts.append("</section>")

    # (d) Critical Appraisal & GRADE SoF
    parts.append('<section class="section" id="sec-appraisal">')
    parts.append(f'<h2>{_esc(lbl["sec_appraisal"])}</h2>')
    if appraisal_info.get("available"):
        records = appraisal_info.get("records") or []
        if records:
            parts.append(
                '<div class="table-wrap"><table><thead><tr>'
                "<th>Study / Citekey</th><th>Tool</th><th>Domains</th>"
                "<th>Overall</th><th>Assessor</th></tr></thead><tbody>"
            )
            for rec in records:
                dom_pills = " ".join(
                    f'<span class="badge {_judgment_badge_class(d["judgment"])}" '
                    f'title="{_esc(d["domain_name"])}">'
                    f'{_esc(d["domain_id"])}: {_esc(d["judgment"])}</span>'
                    for d in rec.get("domains") or []
                )
                ov_cls = _judgment_badge_class(rec["overall_judgment"])
                parts.append(
                    "<tr>"
                    f"<td><strong>{_esc(rec['study_label'])}</strong><br>"
                    f"<code>{_esc(rec['source_id'])}</code></td>"
                    f"<td><code>{_esc(rec['tool'])}</code></td>"
                    f"<td>{dom_pills}</td>"
                    f'<td><span class="badge {ov_cls}">{_esc(rec["overall_judgment"])}</span></td>'
                    f"<td>{_esc(rec['assessor_id'])} ({_esc(rec['assessor_kind'])})</td>"
                    "</tr>"
                )
            parts.append("</tbody></table></div>")

        grade = appraisal_info.get("grade")
        if isinstance(grade, Mapping):
            parts.append(f'<h3>{_esc(lbl["grade_heading"])}</h3>')
            badge_txt = grade.get("certainty_badge") or grade.get("final_certainty", "")
            parts.append(
                '<div class="callout">'
                f"<strong>{_esc(grade.get('outcome_name', ''))}</strong> · "
                f'<span class="badge badge-info">{_esc(badge_txt)}</span> · '
                f"k={_esc(grade.get('n_studies', '-'))} · "
                f"design=<code>{_esc(grade.get('study_design', '-'))}</code>"
                + (
                    f" · effect: <strong>{_esc(grade.get('effect_summary'))}</strong>"
                    if grade.get("effect_summary")
                    else ""
                )
                + "</div>"
            )
            domains = grade.get("domains") or []
            if domains:
                parts.append(
                    '<div class="table-wrap"><table><thead><tr>'
                    "<th>GRADE Domain</th><th>Adjustment</th><th>Auto-Seeded</th><th>Rationale</th>"
                    "</tr></thead><tbody>"
                )
                for gd in domains:
                    adj = int(gd.get("adjustment", 0))
                    adj_cls = (
                        "badge-ok"
                        if adj >= 0
                        else ("badge-warn" if adj == -1 else "badge-danger")
                    )
                    parts.append(
                        "<tr>"
                        f"<td>{_esc(gd.get('domain', ''))}</td>"
                        f'<td><span class="badge {adj_cls}">{adj:+d}</span></td>'
                        f"<td>{'yes' if gd.get('auto_seeded') else 'manual'}</td>"
                        f"<td>{_esc(gd.get('rationale') or '-')}</td>"
                        "</tr>"
                    )
                parts.append("</tbody></table></div>")
    else:
        parts.append(f'<p class="muted">{_esc(lbl["no_appraisal"])}</p>')
    parts.append("</section>")

    # (e) Optional Meta-Analysis
    if meta_info is not None:
        re_blk = meta_info.get("random_effects") or {}
        fe_blk = meta_info.get("fixed_effect") or {}
        het = meta_info.get("heterogeneity") or {}
        pi = meta_info.get("prediction_interval") or {}
        parts.append('<section class="section" id="sec-meta">')
        parts.append(f'<h2>{_esc(lbl["sec_meta"])}</h2>')
        pi_str = (
            f"[{float(pi['low']):+.3f}, {float(pi['high']):+.3f}]"
            if isinstance(pi, Mapping) and pi.get("available")
            else "N/A (k < 3)"
        )
        re_est_lbl = (
            f"{str(re_blk.get('estimator', 'reml')).upper()}/{re_blk.get('ci_method', 'mkh')}"
        )
        re_ci_sub = (
            f"95% CI [{float(re_blk.get('ci_low', 0.0)):+.3f}, "
            f"{float(re_blk.get('ci_high', 0.0)):+.3f}] · p={float(re_blk.get('p', 1.0)):.4f}"
        )
        het_sub = (
            f"Q={float(het.get('q', 0.0)):.2f} (p={float(het.get('p_q', 1.0)):.4f}) · "
            f"τ²={float(het.get('tau2', 0.0)):.4f}"
        )
        fe_ci_sub = (
            f"95% CI [{float(fe_blk.get('ci_low', 0.0)):+.3f}, "
            f"{float(fe_blk.get('ci_high', 0.0)):+.3f}]"
        )
        parts.append('<div class="kpi-grid" style="margin-bottom:14px">')
        meta_cards = [
            (f"{float(re_blk.get('estimate', 0.0)):+.3f}", f"RE Pooled ({re_est_lbl})", re_ci_sub),
            (f"{float(het.get('i2_percent', 0.0)):.1f}%", "Heterogeneity I²", het_sub),
            (
                pi_str,
                "95% Prediction Interval",
                f"k={meta_info.get('k', 0)} · measure={meta_info.get('measure', 'generic')}",
            ),
            (f"{float(fe_blk.get('estimate', 0.0)):+.3f}", "FE IVW Sensitivity", fe_ci_sub),
        ]
        for val_s, title_s, sub_s in meta_cards:
            parts.append(
                '<div class="kpi-card">'
                f'<div class="kpi-val" style="font-size:19px">{_esc(val_s)}</div>'
                f'<div class="kpi-lbl">{_esc(title_s)}</div>'
                f'<div class="kpi-sub">{_esc(sub_s)}</div></div>'
            )
        parts.append("</div>")
        forest_svg = _render_mini_forest_svg(meta_info, resolved_locale)
        if forest_svg:
            parts.append(f'<div class="table-wrap">{forest_svg}</div>')
        parts.append("</section>")

    # (f) Cross-Traceability Matrix (Claim -> Evidence -> Source)
    parts.append('<section class="section" id="sec-trace">')
    parts.append(f'<h2>{_esc(lbl["sec_trace"])}</h2>')
    parts.append(f'<p class="muted">{_esc(lbl["drawer_hint"])}</p>')
    parts.extend(
        [
            '<div class="filter-bar">',
            (
                '<button type="button" class="pill-btn active" data-trace-tab="claims">'
                f'{_esc(lbl["claims_tab"])} ({len(claims_list)})</button>'
            ),
            (
                '<button type="button" class="pill-btn" data-trace-tab="sources">'
                f'{_esc(lbl["sources_tab"])} ({len(sorted_sources)})</button>'
            ),
            (
                '<input id="trace-search" type="search" '
                f'placeholder="{_esc(lbl["search_placeholder"])}" aria-label="Filter table">'
            ),
            "</div>",
        ]
    )

    # Claims table
    parts.append('<div id="panel-claims" class="table-wrap">')
    if claims_list:
        parts.append(
            "<table><thead><tr>"
            "<th>Claim ID</th><th>Statement</th><th>Tier</th>"
            "<th>Entailment</th><th>Evidence</th><th></th>"
            "</tr></thead><tbody>"
        )
        for clm in claims_list:
            ev_ids = [lk.evidence_id for lk in clm.evidence_links]
            citekeys = []
            for eid in ev_ids:
                ev = evidence_by_id.get(eid)
                if ev is not None:
                    src = sources_by_id.get(ev.source_id)
                    if src is not None and src.citekey not in citekeys:
                        citekeys.append(src.citekey)
            search_blob = " ".join(
                [
                    clm.claim_id,
                    clm.statement,
                    clm.strongest_evidence_tier.value,
                    clm.entailment.status.value,
                    *citekeys,
                    *ev_ids,
                ]
            )
            parts.append(
                f'<tr class="clickable" tabindex="0" data-claim-id="{_esc(clm.claim_id)}" '
                f'data-search="{_esc(search_blob)}">'
                f"<td><code>{_esc(clm.claim_id)}</code></td>"
                f"<td>{_esc(clm.statement)}</td>"
                f'<td><span class="badge {_tier_badge_class(clm.strongest_evidence_tier.value)}">'
                f"{_esc(clm.strongest_evidence_tier.value)}</span></td>"
                f'<td><span class="badge {_judgment_badge_class(clm.entailment.status.value)}">'
                f"{_esc(clm.entailment.status.value)}</span></td>"
                f"<td>{_esc(', '.join(ev_ids))}</td>"
                f'<td><span class="badge badge-info">{_esc(lbl["click_inspect"])}</span></td>'
                "</tr>"
            )
        parts.append("</tbody></table>")
    else:
        parts.append(f'<p class="muted">{_esc(lbl["no_claims"])}</p>')
    parts.append("</div>")

    # Sources table
    parts.append('<div id="panel-sources" class="table-wrap hidden">')
    if sorted_sources:
        parts.append(
            "<table><thead><tr>"
            "<th>Citekey</th><th>Title &amp; Authors</th><th>Year</th>"
            "<th>DOI</th><th>Tier</th><th>Retraction</th>"
            "</tr></thead><tbody>"
        )
        for src in sorted_sources:
            doi = normalize_doi(src.identifiers.doi or src.csl.DOI) or "-"
            yr = extract_year(src) or "-"
            auth = _fmt_authors_short(src.csl.author or [])
            search_blob = " ".join(
                [
                    src.source_id,
                    src.citekey,
                    src.csl.title,
                    auth,
                    doi,
                    src.evidence_tier.value,
                    src.verification.retraction_status,
                ]
            )
            ret_cls = (
                "badge-danger"
                if src.verification.retraction_status == "retracted"
                else ("badge-warn" if src.verification.retraction_status != "clean" else "badge-ok")
            )
            t_cls = _tier_badge_class(src.evidence_tier.value)
            parts.append(
                f'<tr class="clickable" tabindex="0" data-source-id="{_esc(src.source_id)}" '
                f'data-search="{_esc(search_blob)}">'
                f"<td><code>@{_esc(src.citekey)}</code><br>"
                f"<span class='muted'>{_esc(src.source_id)}</span></td>"
                f"<td><strong>{_esc(src.csl.title)}</strong><br>"
                f"<span class='muted'>{_esc(auth)}</span></td>"
                f"<td>{_esc(yr)}</td>"
                f"<td><code>{_esc(doi)}</code></td>"
                f'<td><span class="badge {t_cls}">{_esc(src.evidence_tier.value)}</span></td>'
                f'<td><span class="badge {ret_cls}">'
                f"{_esc(src.verification.retraction_status)}</span></td>"
                "</tr>"
            )
        parts.append("</tbody></table>")
    else:
        parts.append(f'<p class="muted">{_esc(lbl["no_sources"])}</p>')
    parts.append("</div>")
    parts.append("</section>")

    # (g) Provenance SHA-256 Chain Summary
    parts.append('<section class="section" id="sec-prov">')
    parts.append(f'<h2>{_esc(lbl["sec_prov"])}</h2>')
    chain_ok = bool(prov_chain.get("ok", False))
    chain_badge_cls = "badge-ok" if chain_ok else "badge-danger"
    chain_badge_txt = lbl["chain_ok"] if chain_ok else lbl["chain_fail"]
    head_sha = str(prov_chain.get("head_sha256") or "-")
    llm_count = sum(1 for ev in prov_events if ev.llm_involved)
    parts.append(
        '<div class="meta-kv" style="margin-bottom:12px">'
        f'<span class="badge {chain_badge_cls}">{_esc(chain_badge_txt)}</span>'
        f'<span>events_total: <strong>{_esc(prov_chain.get("events_total", 0))}</strong></span>'
        f'<span>chained: <strong>{_esc(prov_chain.get("chained_events", 0))}</strong></span>'
        f'<span>llm_involved: <strong>{_esc(llm_count)}</strong></span>'
        f'<span>head_sha256: <code>{_esc(head_sha)}</code></span>'
        "</div>"
    )
    if prov_events:
        recent = list(reversed(prov_events[-15:]))
        parts.append(
            '<div class="table-wrap"><table><thead><tr>'
            "<th>Timestamp (UTC)</th><th>Tool</th><th>Activity</th>"
            "<th>Agent</th><th>Chain Event SHA-256</th>"
            "</tr></thead><tbody>"
        )
        for ev in recent:
            sha_short = (ev.chain_event_sha256[:16] + "...") if ev.chain_event_sha256 else "legacy"
            parts.append(
                "<tr>"
                f"<td><code>{_esc(ev.timestamp)}</code></td>"
                f"<td><code>{_esc(ev.tool_name)}</code></td>"
                f"<td>{_esc(ev.activity_type)}</td>"
                f"<td>{_esc(ev.agent_id)} ({'LLM' if ev.llm_involved else 'deterministic'})</td>"
                f"<td><code>{_esc(sha_short)}</code></td>"
                "</tr>"
            )
        parts.append("</tbody></table></div>")
    parts.append("</section>")

    parts.append("</main>")

    # Slide-over Cross-Traceability Drawer
    safe_json_blob = _safe_json_for_script(embedded_data)
    parts.extend(
        [
            '<div id="drawer-backdrop" class="drawer-backdrop"></div>',
            '<aside id="trace-drawer" class="trace-drawer" role="dialog" aria-modal="true" '
            'aria-labelledby="drawer-title">',
            '<div class="drawer-head">',
            f'<strong id="drawer-title">{_esc(lbl["drawer_title"])}</strong>',
            f'<button id="drawer-close" type="button">{_esc(lbl["drawer_close"])}</button>',
            "</div>",
            '<div id="drawer-body" class="drawer-body"></div>',
            "</aside>",
            f'<script id="ri-dossier-data" type="application/json">{safe_json_blob}</script>',
            f"<script>{_build_js(resolved_locale)}</script>",
            "</body>",
            "</html>\n",
        ]
    )

    html_doc = "\n".join(parts)
    sections_present = [
        "capability_gates_kpi",
        *(["prisma_2020_svg"] if prisma_info["available"] else []),
        *(["synthesis_graph"] if graph_info.get("available") else []),
        *(["appraisal_grade"] if appraisal_info.get("available") else []),
        *(["meta_analysis"] if meta_info is not None else []),
        "cross_traceability_drawer",
        "provenance_sha256_chain",
    ]
    metadata: dict[str, Any] = {
        "locale": resolved_locale,
        "generated_at": generated_at,
        "has_synthetic_demo": has_synthetic,
        "sections": sections_present,
        "kpi": {
            "sources_total": len(sorted_sources),
            "tier_counts": dict(sorted(tier_counts.items())),
            "evidence_total": len(evidence_list),
            "claims_total": len(claims_list),
            "appraisals_total": appraisals_n,
            "synthesis_edges_total": graph_edges_n,
            "contradictions_total": contra_n,
            "spof_sources_total": spof_n,
            "provenance_events_total": prov_total,
            "provenance_chain_ok": chain_ok,
            "meta_analysis_included": meta_info is not None,
        },
        "warnings": list(prisma_info.get("warnings") or []),
    }
    return html_doc, metadata


_DARWIN_SYSTEM_ROOT_SYMLINKS: frozenset[Path] = frozenset(
    {Path("/tmp"), Path("/var"), Path("/etc")}
)


def _guard_no_symlink_ancestors(raw_path: Path) -> None:
    """Reject symlinks on the target file or any ancestor directory."""
    cur = raw_path
    while True:
        if cur.is_symlink():
            if (
                sys.platform == "darwin"
                and cur in _DARWIN_SYSTEM_ROOT_SYMLINKS
                and cur.resolve() == Path("/private") / cur.name
            ):
                pass
            else:
                raise PathEscapeError(f"Symlink is forbidden in dossier output path: {cur}")
        parent = cur.parent
        if parent == cur:
            break
        cur = parent


def _resolve_dossier_output_path(ws: Workspace, out_path: Path | str | None) -> Path:
    """Validate and resolve the HTML dossier output path fail-closed against traversal/symlinks."""
    if out_path is None:
        raw_outputs = ws.outputs_dir
        raw_default = raw_outputs / "evidence-dossier.html"
        if raw_outputs.is_symlink():
            raise PathEscapeError(
                f"Symlinked workspace outputs directory is forbidden: {raw_outputs}"
            )
        if raw_default.is_symlink():
            raise PathEscapeError(
                f"Symlinked dossier output file is forbidden: {raw_default}"
            )
        target = resolve_safe_path(ws.root, Path("outputs") / "evidence-dossier.html")
        if target.is_dir():
            raise PathEscapeError(f"Dossier output path is an existing directory: {target}")
        return target

    raw = str(out_path)
    if not raw or not raw.strip():
        raise PathEscapeError("Dossier output path must not be empty.")
    if "\x00" in raw:
        raise PathEscapeError("Dossier output path must not contain null bytes.")
    if raw.startswith(("\\\\", "//")):
        raise PathEscapeError(
            f"UNC or network path is forbidden in dossier output path: {out_path!r}"
        )
    if DRIVE_RELATIVE_RE.match(raw):
        raise PathEscapeError(
            f"Drive-relative path is forbidden in dossier output path: {out_path!r}"
        )

    normalized = raw.replace("\\", "/")
    if ".." in Path(normalized).parts or ".." in [seg for seg in normalized.split("/") if seg]:
        raise PathEscapeError(
            f"Parent traversal ('..') is forbidden in dossier output path: {out_path!r}"
        )
    if sys.platform != "win32" and "\\" in raw:
        raise PathEscapeError(
            f"Backslash ('\\\\') is forbidden in POSIX dossier output path: {out_path!r}"
        )

    raw_path = Path(raw)
    if raw.endswith(("/", "\\")) or not raw_path.name or raw_path.name in {".", ".."}:
        raise PathEscapeError(f"Invalid dossier output filename: {out_path!r}")

    if raw_path.is_absolute():
        anchor = raw_path.anchor
        tail = raw[len(anchor) :] if anchor else raw
    else:
        tail = raw
    for seg in (s for s in re.split(r"[/\\]+", tail) if s and s != "."):
        if ":" in seg:
            raise PathEscapeError(
                f"Dossier output path contains forbidden NTFS stream character ':': {out_path!r}"
            )
        if seg != seg.rstrip(". \t\r\n"):
            raise PathEscapeError(
                "Dossier output path component ends with forbidden trailing dot or whitespace: "
                f"{out_path!r}"
            )
        if is_windows_reserved_name(seg):
            raise PathEscapeError(
                "Dossier output path component uses forbidden Windows reserved device name: "
                f"{out_path!r}"
            )

    full_lexical = raw_path if raw_path.is_absolute() else (Path.cwd().resolve() / raw_path)
    _guard_no_symlink_ancestors(full_lexical)

    ws_root_resolved = ws.root.resolve()
    try:
        rel_to_ws = full_lexical.relative_to(ws_root_resolved)
    except ValueError:
        rel_to_ws = None
    if rel_to_ws is not None:
        target = resolve_safe_path(ws.root, rel_to_ws)
    else:
        target = full_lexical.resolve()

    if target.is_dir():
        raise PathEscapeError(f"Dossier output path is an existing directory: {target}")
    return target


def export_html_dossier(
    ws: Workspace,
    *,
    out_path: Path | str | None = None,
    meta_input: Path | str | Mapping[str, Any] | None = None,
    locale: str = "auto",
    record_provenance: bool = False,
) -> dict[str, Any]:
    """Generate and atomically write the single-file offline HTML5 Evidence Dossier."""
    target = _resolve_dossier_output_path(ws, out_path)
    html_doc, meta = render_html_dossier(ws, meta_input=meta_input, locale=locale)
    write_text_utf8(target, html_doc, atomic=True)
    digest = sha256_file(target)
    bytes_written = len(html_doc.encode("utf-8"))

    prov_id: str | None = None
    if record_provenance:
        prov = record_event(
            ws,
            activity_type="export_artifact",
            tool_name="ri export report-html",
            output_sha256=digest,
            summary_note=(
                f"Exported offline HTML5 Evidence Dossier to {target.name} "
                f"({len(meta['sections'])} sections, {bytes_written} bytes)."
            ),
        )
        prov_id = prov.prov_id

    out: dict[str, Any] = {
        "output_path": str(target),
        "sha256": digest,
        "bytes_written": bytes_written,
        "locale": meta["locale"],
        "generated_at": meta["generated_at"],
        "has_synthetic_demo": meta["has_synthetic_demo"],
        "sections": meta["sections"],
        "kpi": meta["kpi"],
        "warnings": meta["warnings"],
    }
    if prov_id is not None:
        out["provenance_event_id"] = prov_id
    return out


__all__ = [
    "STRICT_CSP_POLICY",
    "VALID_DOSSIER_LOCALES",
    "export_html_dossier",
    "render_html_dossier",
]
