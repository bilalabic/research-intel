"""Lean flat PROV-O provenance logger, JSON-LD exporter, and multi-format AI disclosure."""

from __future__ import annotations

import secrets
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from research_intel import __version__
from research_intel.core.io_utils import append_jsonl, read_jsonl
from research_intel.core.workspace import Workspace
from research_intel.schemas.pack import DisclosureFormat
from research_intel.schemas.provenance import (
    ActivityType,
    AgentKind,
    DisclosureCategory,
    HostPlatform,
    ProvenanceEvent,
)

_DISCLOSURE_LABELS_TR: dict[str, str] = {
    "literature_search_assist": "Literatür tarama ve anahtar kelime desteği",
    "summarization_assist": "Kaynak özetleme ve yapısal sentez desteği",
    "language_editing": "Akademik dil ve yazım düzenlemesi",
    "code_analysis_assist": "Veri analizi ve kod geliştirme desteği",
    "critical_review_simulation": "Eleştirel değerlendirme ve hakem simülasyonu",
    "formatting_assist": "Biçimlendirme ve şablon uyarlama desteği",
}

_DISCLOSURE_LABELS_EN: dict[str, str] = {
    "literature_search_assist": "Literature discovery and query formulation assistance",
    "summarization_assist": "Source summarization and structured synthesis assistance",
    "language_editing": "Academic language editing and proofreading",
    "code_analysis_assist": "Data analysis and software scripting assistance",
    "critical_review_simulation": "Critical review and reviewer simulation",
    "formatting_assist": "Document formatting and template alignment",
}


def generate_prov_id() -> str:
    """Generate a unique schema-compliant ``prov-*`` event identifier."""
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    token = secrets.token_hex(4)
    return f"prov-{stamp}-{token}"


def record_event(
    workspace: Workspace,
    *,
    activity_type: ActivityType,
    tool_name: str,
    agent_kind: AgentKind = "deterministic_tool",
    agent_id: str = "ri-cli",
    llm_involved: bool = False,
    disclosure_category: DisclosureCategory = "none",
    human_verified: bool = False,
    tool_version: str = __version__,
    used_entity_ids: list[str] | None = None,
    generated_entity_ids: list[str] | None = None,
    was_derived_from: list[str] | None = None,
    parameters_sha256: str | None = None,
    input_sha256: str | None = None,
    output_sha256: str | None = None,
    host_platform: HostPlatform | None = "cli_local",
    model_id: str | None = None,
    summary_note: str | None = None,
    prov_id: str | None = None,
) -> ProvenanceEvent:
    """Validate (including privacy/secret scrubbing) and append a provenance event."""
    event = ProvenanceEvent(
        prov_id=prov_id or generate_prov_id(),
        activity_type=activity_type,
        tool_name=tool_name,
        tool_version=tool_version,
        parameters_sha256=parameters_sha256,
        agent_kind=agent_kind,
        agent_id=agent_id,
        host_platform=host_platform,
        model_id=model_id,
        used_entity_ids=list(used_entity_ids or []),
        generated_entity_ids=list(generated_entity_ids or []),
        was_derived_from=list(was_derived_from or []),
        input_sha256=input_sha256,
        output_sha256=output_sha256,
        llm_involved=llm_involved,
        disclosure_category=disclosure_category,
        human_verified=human_verified,
        summary_note=summary_note,
    )
    append_jsonl(workspace.provenance_path, event)
    return event


def load_events(workspace: Workspace) -> list[ProvenanceEvent]:
    """Load and validate all events from ``logs/provenance.jsonl``."""
    return [ProvenanceEvent.model_validate(row) for row in read_jsonl(workspace.provenance_path)]


def export_prov_jsonld(workspace: Workspace) -> dict[str, Any]:
    """Export lean ``logs/provenance.jsonl`` as a W3C PROV-O JSON-LD graph."""
    events = load_events(workspace)
    graph: list[dict[str, Any]] = []
    seen_agents: set[str] = set()
    seen_entities: set[str] = set()

    for ev in events:
        agent_iri = f"urn:ri:agent:{ev.agent_id}"
        if agent_iri not in seen_agents:
            seen_agents.add(agent_iri)
            agent_node: dict[str, Any] = {
                "@id": agent_iri,
                "@type": "prov:Agent",
                "ri:agentKind": ev.agent_kind,
                "ri:agentId": ev.agent_id,
            }
            if ev.host_platform:
                agent_node["ri:hostPlatform"] = ev.host_platform
            if ev.model_id:
                agent_node["ri:modelId"] = ev.model_id
            graph.append(agent_node)

        activity_iri = f"urn:ri:activity:{ev.prov_id}"
        activity_node: dict[str, Any] = {
            "@id": activity_iri,
            "@type": "prov:Activity",
            "ri:activityType": ev.activity_type,
            "ri:toolName": ev.tool_name,
            "ri:toolVersion": ev.tool_version,
            "prov:endedAtTime": {"@value": ev.timestamp, "@type": "xsd:dateTime"},
            "prov:wasAssociatedWith": {"@id": agent_iri},
            "ri:llmInvolved": ev.llm_involved,
            "ri:disclosureCategory": ev.disclosure_category,
            "ri:humanVerified": ev.human_verified,
            "ri:privacyScrubbed": ev.privacy_scrubbed,
        }
        if ev.used_entity_ids:
            activity_node["prov:used"] = [
                {"@id": f"urn:ri:entity:{eid}"} for eid in ev.used_entity_ids
            ]
        if ev.summary_note:
            activity_node["ri:summaryNote"] = ev.summary_note
        if ev.parameters_sha256:
            activity_node["ri:parametersSha256"] = ev.parameters_sha256
        if ev.input_sha256:
            activity_node["ri:inputSha256"] = ev.input_sha256
        if ev.output_sha256:
            activity_node["ri:outputSha256"] = ev.output_sha256
        graph.append(activity_node)

        for eid in ev.used_entity_ids:
            ent_iri = f"urn:ri:entity:{eid}"
            if ent_iri not in seen_entities:
                seen_entities.add(ent_iri)
                graph.append({"@id": ent_iri, "@type": "prov:Entity", "ri:entityId": eid})

        for eid in ev.generated_entity_ids:
            ent_iri = f"urn:ri:entity:{eid}"
            ent_node: dict[str, Any] = {
                "@id": ent_iri,
                "@type": "prov:Entity",
                "ri:entityId": eid,
                "prov:wasGeneratedBy": {"@id": activity_iri},
            }
            if ev.was_derived_from:
                ent_node["prov:wasDerivedFrom"] = [
                    {"@id": f"urn:ri:entity:{src_id}"} for src_id in ev.was_derived_from
                ]
            seen_entities.add(ent_iri)
            graph.append(ent_node)

    return {
        "@context": {
            "prov": "http://www.w3.org/ns/prov#",
            "ri": "https://research-intel.local/ns/v2#",
            "xsd": "http://www.w3.org/2001/XMLSchema#",
        },
        "@graph": graph,
    }


def _summarize_llm_events(events: list[ProvenanceEvent]) -> dict[str, Any]:
    llm_events = [ev for ev in events if ev.llm_involved]
    models = sorted({ev.model_id for ev in llm_events if ev.model_id})
    platforms = sorted({ev.host_platform for ev in llm_events if ev.host_platform})
    categories: dict[str, int] = defaultdict(int)
    for ev in llm_events:
        categories[ev.disclosure_category] += 1
    unverified_count = sum(1 for ev in llm_events if not ev.human_verified)
    return {
        "total_events": len(events),
        "llm_events": llm_events,
        "llm_count": len(llm_events),
        "models": models,
        "platforms": platforms,
        "categories": dict(sorted(categories.items())),
        "unverified_count": unverified_count,
    }


def export_ai_disclosure(
    workspace: Workspace,
    fmt: DisclosureFormat = "generic",
) -> str:
    """Render an AI/ÜYZ usage disclosure statement from ``logs/provenance.jsonl``."""
    valid_formats: set[str] = {"tubitak-uyz", "ieee", "elsevier", "generic"}
    if fmt not in valid_formats:
        raise ValueError(
            f"Unsupported AI disclosure format {fmt!r}; expected one of {sorted(valid_formats)}"
        )

    config = workspace.load_config()
    events = load_events(workspace)
    summary = _summarize_llm_events(events)

    models_str = ", ".join(summary["models"]) if summary["models"] else "Belirtilmedi / None"
    models_en = ", ".join(summary["models"]) if summary["models"] else "None"
    platforms_str = ", ".join(summary["platforms"]) if summary["platforms"] else "cli_local"

    if fmt == "tubitak-uyz":
        lines = [
            "# Üretken Yapay Zekâ (ÜYZ) Kullanım Beyanı (TÜBİTAK ÜYZ Rehberi)",
            "",
            f"- **Proje / Çalışma Alanı:** {config.title} (`{config.workspace_id}`)",
            (
                f"- **Toplam Köken Kaydı:** {summary['total_events']} "
                f"(ÜYZ içeren: {summary['llm_count']})"
            ),
        ]
        if summary["llm_count"] == 0:
            lines.extend(
                [
                    "",
                    "Bu çalışmanın hazırlanması ve raporlanması sürecinde üretken yapay zekâ "
                    "araçları kullanılmamıştır. Tüm deterministik veri/kaynak işlemleri "
                    "`logs/provenance.jsonl` köken defterinde kayıtlıdır.",
                ]
            )
        else:
            cat_lines = [
                f"  - {_DISCLOSURE_LABELS_TR.get(cat, cat)} (`{cat}`): {cnt} işlem"
                for cat, cnt in summary["categories"].items()
            ]
            lines.extend(
                [
                    f"- **Kullanılan Model(ler):** {models_str}",
                    f"- **Çalışma Ortamı / Platform:** {platforms_str}",
                    "- **Kullanım Kapsamı:**",
                    *cat_lines,
                    "",
                    "ÜYZ araçları hiçbir bilimsel veri, deneysel ölçüm veya akademik kaynak "
                    "uydurmak amacıyla kullanılmamıştır. Tüm kaynaklar deterministik olarak "
                    "doğrulanmış; metin, analiz ve sonuçların bilimsel sorumluluğu tamamen "
                    "araştırmacı ekibe aittir.",
                ]
            )
            if summary["unverified_count"] > 0:
                lines.extend(
                    [
                        "",
                        f"> **UYARI:** {summary['unverified_count']} adet ÜYZ destekli kayıt "
                        "henüz `human_verified=true` olarak onaylanmamıştır; teslim öncesi "
                        "insan denetimi tamamlanmalıdır.",
                    ]
                )
        return "\n".join(lines) + "\n"

    if fmt == "ieee":
        lines = [
            "## Disclosure of AI-Assisted Technologies (IEEE Style)",
            "",
            f"Project: **{config.title}** (`{config.workspace_id}`).",
            "",
        ]
        if summary["llm_count"] == 0:
            lines.append(
                "No generative AI or AI-assisted technologies were used in the preparation "
                "of this work, as recorded in `logs/provenance.jsonl`."
            )
        else:
            cats = ", ".join(
                f"{_DISCLOSURE_LABELS_EN.get(cat, cat)} ({cnt})"
                for cat, cnt in summary["categories"].items()
            )
            lines.append(
                f"During the preparation of this work, the authors used {models_en} "
                f"(platform: {platforms_str}) for the following documented activities: {cats}. "
                "All bibliographic references and quantitative findings were verified via "
                "deterministic provenance checks, and the authors assume full responsibility "
                "for the accuracy and integrity of the final content."
            )
            if summary["unverified_count"] > 0:
                lines.extend(
                    [
                        "",
                        f"WARNING: {summary['unverified_count']} AI-assisted provenance event(s) "
                        "are pending human verification (`human_verified=false`).",
                    ]
                )
        return "\n".join(lines) + "\n"

    if fmt == "elsevier":
        lines = [
            "## Declaration of Generative AI and AI-Assisted Technologies in the Writing Process",
            "",
        ]
        if summary["llm_count"] == 0:
            lines.append(
                f"During the preparation of \"{config.title}\", the authors did not use "
                "generative AI or AI-assisted technologies."
            )
        else:
            cats = "; ".join(
                f"{_DISCLOSURE_LABELS_EN.get(cat, cat)} ({cnt} event(s))"
                for cat, cnt in summary["categories"].items()
            )
            lines.append(
                f"During the preparation of this work, the authors used {models_en} in order to "
                f"support: {cats}. After using this tool/service, the authors reviewed and edited "
                "the content as needed and take full responsibility for the content of the "
                "publication."
            )
            if summary["unverified_count"] > 0:
                lines.extend(
                    [
                        "",
                        f"Note: {summary['unverified_count']} event(s) still require explicit "
                        "human verification before submission.",
                    ]
                )
        return "\n".join(lines) + "\n"

    # generic (locale-aware)
    if config.locale == "tr":
        lines = [
            "# Yapay Zekâ Kullanım Şeffaflık Özeti",
            "",
            f"- **Çalışma Alanı:** {config.title} (`{config.workspace_id}`)",
            f"- **Toplam Olay:** {summary['total_events']}",
            f"- **ÜYZ İçeren Olay:** {summary['llm_count']}",
            f"- **Modeller:** {models_str}",
            f"- **İnsan Onayı Bekleyen ÜYZ Olayı:** {summary['unverified_count']}",
        ]
        for cat, cnt in summary["categories"].items():
            lines.append(f"- **{_DISCLOSURE_LABELS_TR.get(cat, cat)}:** {cnt}")
        return "\n".join(lines) + "\n"

    lines = [
        "# AI Usage Transparency Summary",
        "",
        f"- **Workspace:** {config.title} (`{config.workspace_id}`)",
        f"- **Total Provenance Events:** {summary['total_events']}",
        f"- **LLM-Involved Events:** {summary['llm_count']}",
        f"- **Models:** {models_en}",
        f"- **Pending Human Verification:** {summary['unverified_count']}",
    ]
    for cat, cnt in summary["categories"].items():
        lines.append(f"- **{_DISCLOSURE_LABELS_EN.get(cat, cat)}:** {cnt}")
    return "\n".join(lines) + "\n"
