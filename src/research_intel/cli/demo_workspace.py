"""60-second offline "wow" demo workspace generator (``ri demo``).

Creates a complete, explicitly labeled ``SENTETİK / synthetic_demo`` (ADR-009 compliant)
research workspace with zero network requests, zero API keys, and <3s runtime:

- 6 realistic synthetic sources:
  * 4 ``L1_FULLTEXT_SPAN`` verified studies
  * 1 ``L2_ABSTRACT_ONLY`` conference abstract (not retrieved at full-text screening)
  * 1 ``RETRACTED_BLOCKED`` quarantined study (removed prior to screening)
- PRISMA 2020 search log + screening rubric + isolated dual-slot screening + 1 resolved
  human tie-break conflict (zero pending conflicts, 100% flow math valid)
- 4 ``synthetic_demo`` anchored L1 evidence units + 3 claims + validated Synthesis Graph
  with ``SUPPORTS``, ``CONTRADICTS``, and ``QUALIFIES`` edges + 1 Research Gap + SPOF signal
- 4 Cochrane RoB 2 study appraisals (low, some_concerns, high, low)
- 1 intentionally ``statcheck``-inconsistent synthetic draft caught deterministically
- 1 synthetic meta-analysis input file (``analysis/demo-meta-input.json``)
- Auto-generated ``outputs/prisma-flow.svg`` and ``outputs/evidence-dossier.html``
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Literal, cast

from research_intel.audit.appraisal import record_appraisal
from research_intel.audit.screening import (
    init_rubric,
    prepare_screening,
    record_screening,
    resolve_screening,
    search_log_path,
)
from research_intel.audit.stats_integrity import run_stats_integrity
from research_intel.core.io_utils import write_json, write_text_utf8
from research_intel.core.provenance import record_event, verify_provenance_chain
from research_intel.core.security import PathEscapeError
from research_intel.core.workspace import Workspace
from research_intel.export.html_dossier import export_html_dossier
from research_intel.export.prisma_flow import export_prisma_flow
from research_intel.knowledge.store import add_claim, add_evidence
from research_intel.knowledge.synthesis_graph import (
    SynthesisGraph,
    analyze_synthesis_graph,
    synthesis_graph_path,
)
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.claims import (
    ClaimEntailment,
    ClaimRecord,
    EntailmentStatus,
    EvidenceLink,
)
from research_intel.schemas.common import (
    EvidenceTier,
    Locale,
    VerificationStatus,
    utc_now_iso,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan
from research_intel.schemas.screening import (
    ScreeningCriterion,
    ScreeningRubric,
    SearchLogEntry,
)
from research_intel.schemas.workspace import ProjectType

DemoPackId = Literal["literature-review", "journal-article", "tubitak-2209a"]
VALID_DEMO_PACKS: tuple[str, ...] = ("literature-review", "journal-article", "tubitak-2209a")
VALID_DEMO_LOCALES: tuple[str, ...] = ("tr", "en")

_PACK_PROJECT_TYPE: dict[str, ProjectType] = {
    "literature-review": "systematic_review",
    "journal-article": "empirical_study",
    "tubitak-2209a": "empirical_study",
}


def _demo_sha(seed: str) -> str:
    return hashlib.sha256(f"research-intel-synthetic-demo:{seed}".encode()).hexdigest()


def _build_demo_sources(locale: Locale) -> list[SourceRecord]:
    """Construct 6 clearly labeled ``SENTETİK / synthetic_demo`` sources."""
    is_tr = locale == "tr"
    tag_base = ["synthetic_demo", "SENTETİK"]
    return [
        SourceRecord(
            source_id="src-demo-0001",
            citekey="Kaya2025Demo",
            csl=CslItem(
                id="Kaya2025Demo",
                type="article-journal",
                title=(
                    "SENTETİK DEMO: Üçüncü Basamak Hastanelerde Klinik Karar Destek "
                    "Yapay Zekâ Sisteminin Triyaj Doğruluğuna Etkisi (RCT)"
                    if is_tr
                    else "SYNTHETIC DEMO: Clinical AI Decision Support for Emergency Triage "
                    "Accuracy in Tertiary Hospitals (RCT)"
                ),
                author=[
                    CslAuthor(family="Kaya", given="Deniz"),
                    CslAuthor(family="Arslan", given="Mert"),
                ],
                issued=CslIssued(date_parts=[[2025]]),
                container_title="Synthetic Journal of Medical Informatics",
                volume="18",
                issue="2",
                page="112-128",
                DOI="10.5555/demo.ri.2025.001",
                language=locale,
                abstract=(
                    "SENTETİK / synthetic_demo RCT (N = 320): EHR-integrated AI triage improved "
                    "diagnostic triage accuracy by +14.2 percentage points (d = 0.48)."
                ),
            ),
            identifiers=SourceIdentifiers(doi="10.5555/demo.ri.2025.001"),
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            lifecycle_status="full_text_parsed",
            verification=SourceVerification(
                status=VerificationStatus.VERIFIED,
                retraction_status="clean",
                vor_status="vor",
                sources_consulted=["manual_hitl"],
            ),
            files=SourceFiles(),
            tags=[*tag_base, "rct", "tertiary-hospital"],
        ),
        SourceRecord(
            source_id="src-demo-0002",
            citekey="Demir2024Demo",
            csl=CslItem(
                id="Demir2024Demo",
                type="article-journal",
                title=(
                    "SENTETİK DEMO: Çok Merkezli Elektronik Sağlık Kaydı Entegre Yapay Zekâ "
                    "Triyaj Replikasyon Çalışması"
                    if is_tr
                    else "SYNTHETIC DEMO: Multicenter EHR-Integrated AI Triage Replication Trial"
                ),
                author=[
                    CslAuthor(family="Demir", given="Selin"),
                    CslAuthor(family="Yıldız", given="Kerem"),
                ],
                issued=CslIssued(date_parts=[[2024]]),
                container_title="Synthetic Digital Health Review",
                volume="9",
                issue="4",
                page="45-61",
                DOI="10.5555/demo.ri.2024.002",
                language=locale,
                abstract=(
                    "SENTETİK / synthetic_demo multicenter RCT (N = 410): EHR-integrated AI "
                    "reduced median diagnostic delay by 18.5 minutes (d = 0.41)."
                ),
            ),
            identifiers=SourceIdentifiers(doi="10.5555/demo.ri.2024.002"),
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            lifecycle_status="full_text_parsed",
            verification=SourceVerification(
                status=VerificationStatus.VERIFIED,
                retraction_status="clean",
                vor_status="vor",
                sources_consulted=["manual_hitl"],
            ),
            files=SourceFiles(),
            tags=[*tag_base, "rct", "multicenter"],
        ),
        SourceRecord(
            source_id="src-demo-0003",
            citekey="Chen2024Demo",
            csl=CslItem(
                id="Chen2024Demo",
                type="article-journal",
                title=(
                    "SENTETİK DEMO: Kırsal Kliniklerde Düşük EHR Entegrasyonu Altında Yapay Zekâ "
                    "Uyarı Yorgunluğu ve Sıfır Etki Bulgusu"
                    if is_tr
                    else "SYNTHETIC DEMO: Null Effectiveness and Alert Fatigue of Standalone AI "
                    "Decision Support in Rural Clinics"
                ),
                author=[
                    CslAuthor(family="Chen", given="Lin"),
                    CslAuthor(family="Miller", given="Owen"),
                ],
                issued=CslIssued(date_parts=[[2024]]),
                container_title="Synthetic Pragmatic Trials",
                volume="14",
                issue="1",
                page="19-34",
                DOI="10.5555/demo.ri.2024.003",
                language="en",
                abstract=(
                    "SENTETİK / synthetic_demo pragmatic trial (N = 260) in rural clinics lacking "
                    "native EHR integration: no triage gain (d = -0.08) and 68% alert override."
                ),
            ),
            identifiers=SourceIdentifiers(doi="10.5555/demo.ri.2024.003"),
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            lifecycle_status="full_text_parsed",
            verification=SourceVerification(
                status=VerificationStatus.VERIFIED,
                retraction_status="clean",
                vor_status="vor",
                sources_consulted=["manual_hitl"],
            ),
            files=SourceFiles(),
            tags=[*tag_base, "rct", "rural-clinic"],
        ),
        SourceRecord(
            source_id="src-demo-0004",
            citekey="Ozkan2023Demo",
            csl=CslItem(
                id="Ozkan2023Demo",
                type="article-journal",
                title=(
                    "SENTETİK DEMO: Yapılandırılmış Uyarı Yorgunluğu Eğitiminin Hekim Uyumuna "
                    "Düzenleyici Etkisi"
                    if is_tr
                    else "SYNTHETIC DEMO: Structured Alert-Fatigue Onboarding Moderates Clinician "
                    "Adherence to AI Prompts"
                ),
                author=[CslAuthor(family="Özkan", given="Elif")],
                issued=CslIssued(date_parts=[[2023]]),
                container_title="Synthetic Clinical Human Factors",
                volume="7",
                issue="3",
                page="201-215",
                DOI="10.5555/demo.ri.2023.004",
                language=locale,
                abstract=(
                    "SENTETİK / synthetic_demo randomized onboarding study (N = 190): structured "
                    "clinician calibration preserved alert adherence (d = 0.22)."
                ),
            ),
            identifiers=SourceIdentifiers(doi="10.5555/demo.ri.2023.004"),
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            lifecycle_status="full_text_parsed",
            verification=SourceVerification(
                status=VerificationStatus.VERIFIED,
                retraction_status="clean",
                vor_status="vor",
                sources_consulted=["manual_hitl"],
            ),
            files=SourceFiles(),
            tags=[*tag_base, "rct", "human-factors"],
        ),
        SourceRecord(
            source_id="src-demo-0005",
            citekey="Patel2025AbstractDemo",
            csl=CslItem(
                id="Patel2025AbstractDemo",
                type="paper-conference",
                title=(
                    "SENTETİK DEMO: Yalnızca Özet Konferans Bildirisi — Acil Servis Yapay Zekâ "
                    "Pilot Gözlemi"
                    if is_tr
                    else "SYNTHETIC DEMO: Conference Abstract Only — Emergency AI Pilot Observation"
                ),
                author=[CslAuthor(family="Patel", given="Aarav")],
                issued=CslIssued(date_parts=[[2025]]),
                container_title="Synthetic Conference Abstracts in Digital Health",
                page="S44",
                DOI="10.5555/demo.ri.2025.005",
                language="en",
                abstract=(
                    "SENTETİK / synthetic_demo abstract-only pilot (full text unavailable): "
                    "preliminary workflow feasibility report."
                ),
            ),
            identifiers=SourceIdentifiers(doi="10.5555/demo.ri.2025.005"),
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            lifecycle_status="verified",
            verification=SourceVerification(
                status=VerificationStatus.VERIFIED,
                retraction_status="clean",
                vor_status="vor",
                sources_consulted=["manual_hitl"],
            ),
            files=SourceFiles(),
            tags=[*tag_base, "abstract-only"],
        ),
        SourceRecord(
            source_id="src-demo-0006",
            citekey="Vance2022RetractedDemo",
            csl=CslItem(
                id="Vance2022RetractedDemo",
                type="article-journal",
                title=(
                    "SENTETİK DEMO [GERİ ÇEKİLMİŞ]: Yapay Zekâ Destekli Tanıda %99.8 Doğruluk "
                    "İddiası (Geri Çekildi)"
                    if is_tr
                    else "SYNTHETIC DEMO [RETRACTED]: Claimed 99.8% Diagnostic Accuracy with "
                    "Black-Box AI (Retracted)"
                ),
                author=[CslAuthor(family="Vance", given="Victor")],
                issued=CslIssued(date_parts=[[2022]]),
                container_title="Synthetic Archive of Retracted Studies",
                volume="3",
                issue="1",
                page="1-9",
                DOI="10.5555/demo.ri.2022.006",
                language="en",
                abstract="SENTETİK / synthetic_demo retracted placeholder record.",
            ),
            identifiers=SourceIdentifiers(doi="10.5555/demo.ri.2022.006"),
            evidence_tier=EvidenceTier.RETRACTED_BLOCKED,
            lifecycle_status="blocked_retracted",
            verification=SourceVerification(
                status=VerificationStatus.RETRACTED_BLOCKED,
                retraction_status="retracted",
                retraction_reason=(
                    "SENTETİK demo: Fabricated clinical cohort and unverified endpoints."
                ),
                vor_status="vor",
                sources_consulted=["manual_hitl"],
            ),
            files=SourceFiles(),
            tags=[*tag_base, "retracted-demo"],
        ),
    ]


def _run_demo_screening(ws: Workspace, locale: Locale) -> dict[str, Any]:
    """Run deterministic search log + dual screening + 1 resolved human tie-break."""
    # 1. Search log (8 raw records -> 6 unique in catalog, i.e., 2 duplicates removed)
    entry = SearchLogEntry(
        search_id="srch-demo-20250101-01",
        tool_name="ri demo (synthetic offline search)",
        branch="database_register",
        source_kind="local_import",
        query="SENTETİK synthetic_demo clinical AI decision support triage RCT",
        providers=["openalex_demo_offline", "crossref_demo_offline"],
        raw_count=8,
        dedup_count=6,
        saved_count=6,
        saved=True,
        per_provider_counts={"openalex_demo_offline": 5, "crossref_demo_offline": 3},
        source_ids=[
            "src-demo-0001",
            "src-demo-0002",
            "src-demo-0003",
            "src-demo-0004",
            "src-demo-0005",
            "src-demo-0006",
        ],
        notes="SENTETİK / synthetic_demo offline search log (2 duplicates removed).",
    )
    slog = search_log_path(ws)
    write_text_utf8(
        slog,
        json.dumps(entry.model_dump(mode="json", by_alias=True), ensure_ascii=False) + "\n",
    )

    # 2. PICO screening rubric
    rubric = ScreeningRubric(
        rubric_id="demo-clinical-ai-pico",
        rubric_version="1.0.0",
        framework="PICO",
        research_question=(
            "SENTETİK DEMO: Klinik karar destek yapay zekâ sistemleri acil triyaj doğruluğunu "
            "iyileştiriyor mu?"
            if locale == "tr"
            else "SYNTHETIC DEMO: Does clinical AI decision support improve emergency triage?"
        ),
        criteria=[
            ScreeningCriterion(
                criterion_id="population-clinical",
                element="Population",
                include="Adult patients in emergency or outpatient clinical triage.",
                exclude="Non-clinical or animal benchmarks.",
                exclusion_reason_code="wrong_population_sample",
            ),
            ScreeningCriterion(
                criterion_id="design-rct",
                element="Study Design",
                include="Prospective randomized or pragmatic controlled trials with full text.",
                exclude="Abstract-only reports without full text or retracted studies.",
                exclusion_reason_code="full_text_not_retrieved",
            ),
        ],
    )
    init_rubric(ws, rubric)

    # 3. Title/Abstract screening (5 non-blocked sources; intentional conflict on src-demo-0004)
    ta_a = prepare_screening(ws, stage="title_abstract", slot="a")
    ta_b = prepare_screening(ws, stage="title_abstract", slot="b")

    record_screening(
        ws,
        {
            "batch_id": ta_a["batch_id"],
            "slot": "a",
            "batch_sha256": ta_a["batch_sha256"],
            "screener_id": "demo-screener-a",
            "screener_kind": "human",
            "votes": [
                {"source_id": sid, "decision": "include", "confidence": 0.92}
                for sid in ta_a["source_ids"]
            ],
        },
    )
    ta_b_votes = []
    for sid in ta_b["source_ids"]:
        if sid == "src-demo-0004":
            # Intentional conflict: Slot B flags setting/timeframe concern
            ta_b_votes.append(
                {
                    "source_id": sid,
                    "decision": "exclude",
                    "exclusion_reason": "wrong_setting_or_timeframe",
                    "confidence": 0.68,
                    "rationale": "SENTETİK demo: Onboarding focus requires human tie-break.",
                }
            )
        else:
            ta_b_votes.append({"source_id": sid, "decision": "include", "confidence": 0.90})
    record_screening(
        ws,
        {
            "batch_id": ta_b["batch_id"],
            "slot": "b",
            "batch_sha256": ta_b["batch_sha256"],
            "screener_id": "demo-screener-b",
            "screener_kind": "human",
            "votes": ta_b_votes,
        },
    )

    # 4. Mandatory human tie-break resolving the single conflict on src-demo-0004 -> include
    resolve_screening(
        ws,
        {
            "resolutions": [
                {
                    "stage": "title_abstract",
                    "source_id": "src-demo-0004",
                    "final_decision": "include",
                    "resolver_id": "demo-human-referee",
                    "resolver_kind": "human",
                    "rationale": (
                        "SENTETİK demo human tie-break: Study evaluates clinician adherence in "
                        "live clinical AI triage workflow; advance to full-text review."
                    ),
                }
            ]
        },
    )

    # 5. Full-Text screening (src-demo-0005 L2_ABSTRACT_ONLY -> full_text_not_retrieved; 4 included)
    ft_a = prepare_screening(ws, stage="full_text", slot="a")
    ft_b = prepare_screening(ws, stage="full_text", slot="b")

    def _ft_votes(source_ids: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for sid in source_ids:
            if sid == "src-demo-0005":
                out.append(
                    {
                        "source_id": sid,
                        "decision": "exclude",
                        "exclusion_reason": "full_text_not_retrieved",
                        "confidence": 0.99,
                        "rationale": "L2_ABSTRACT_ONLY conference abstract; full text unavailable.",
                    }
                )
            else:
                out.append({"source_id": sid, "decision": "include", "confidence": 0.95})
        return out

    record_screening(
        ws,
        {
            "batch_id": ft_a["batch_id"],
            "slot": "a",
            "batch_sha256": ft_a["batch_sha256"],
            "screener_id": "demo-screener-a",
            "screener_kind": "human",
            "votes": _ft_votes(ft_a["source_ids"]),
        },
    )
    record_screening(
        ws,
        {
            "batch_id": ft_b["batch_id"],
            "slot": "b",
            "batch_sha256": ft_b["batch_sha256"],
            "screener_id": "demo-screener-b",
            "screener_kind": "human",
            "votes": _ft_votes(ft_b["source_ids"]),
        },
    )

    return {
        "conflict_source_id": "src-demo-0004",
        "conflict_stage": "title_abstract",
        "conflict_resolution": "include",
        "not_retrieved_source_id": "src-demo-0005",
        "quarantined_retracted_source_id": "src-demo-0006",
    }


def _populate_demo_knowledge(ws: Workspace, locale: Locale) -> dict[str, Any]:
    """Add 4 synthetic_demo evidence units, 3 claims, and a validated Synthesis Graph."""
    is_tr = locale == "tr"
    ev_specs = [
        (
            "ev-demo-0001",
            "src-demo-0001",
            4,
            120,
            268,
            "Results > Primary Outcome",
            (
                "SENTETİK DEMO: EHR-entegre yapay zekâ triyajı, üçüncü basamak acil serviste "
                "tanısal triyaj doğruluğunu +14,2 puan artırdı (d = 0.48, N = 320)."
                if is_tr
                else "SYNTHETIC DEMO: EHR-integrated AI triage increased tertiary ED diagnostic "
                "accuracy by +14.2 percentage points (d = 0.48, N = 320)."
            ),
            {"effect_d": 0.48, "n": 320, "synthetic_demo": True},
        ),
        (
            "ev-demo-0002",
            "src-demo-0002",
            7,
            410,
            562,
            "Results > Multicenter Trial",
            (
                "SENTETİK DEMO: Çok merkezli replikasyonda EHR-entegre karar destek ortanca "
                "tanı gecikmesini 18,5 dakika azalttı (d = 0.41, N = 410)."
                if is_tr
                else "SYNTHETIC DEMO: Multicenter replication confirmed an 18.5-minute reduction "
                "in median diagnostic delay with EHR-integrated AI (d = 0.41, N = 410)."
            ),
            {"effect_d": 0.41, "n": 410, "synthetic_demo": True},
        ),
        (
            "ev-demo-0003",
            "src-demo-0003",
            5,
            205,
            358,
            "Results > Rural Pragmatic Arm",
            (
                "SENTETİK DEMO: Yerel EHR entegrasyonu olmayan kırsal kliniklerde anlamlı fayda "
                "görülmedi (d = -0.08, N = 260) ve uyarı reddi %68'e yükseldi."
                if is_tr
                else "SYNTHETIC DEMO: In rural clinics lacking native EHR integration, standalone "
                "AI showed no triage benefit (d = -0.08, N = 260) with 68% alert overrides."
            ),
            {"effect_d": -0.08, "n": 260, "synthetic_demo": True},
        ),
        (
            "ev-demo-0004",
            "src-demo-0004",
            9,
            88,
            224,
            "Results > Onboarding Moderation",
            (
                "SENTETİK DEMO: Yapılandırılmış uyarı yorgunluğu eğitimi hekim uyumunu korudu "
                "ve orta düzeyde iyileşme sağladı (d = 0.22, N = 190)."
                if is_tr
                else "SYNTHETIC DEMO: Structured alert-fatigue onboarding preserved clinician "
                "adherence and yielded modest triage gains (d = 0.22, N = 190)."
            ),
            {"effect_d": 0.22, "n": 190, "synthetic_demo": True},
        ),
    ]

    for eid, sid, page_no, c_start, c_end, sec_path, quote, svals in ev_specs:
        ev = EvidenceUnit(
            evidence_id=eid,
            source_id=sid,
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote=quote,
            structured_values=svals,
            anchor=SourceSpan(
                parser_engine="pypdfium2",
                doc_sha256=_demo_sha(sid),
                page_no=page_no,
                char_start=c_start,
                char_end=c_end,
                section_path=sec_path,
                anchor_status="exact_match",
            ),
            anchor_verified=True,
            data_origin="synthetic_demo",
        )
        add_evidence(ws, ev)

    claims = [
        ClaimRecord(
            claim_id="clm-demo-0001",
            statement=(
                "SENTETİK DEMO: EHR-entegre klinik karar destek yapay zekâsı, üçüncü basamak "
                "hastanelerde triyaj doğruluğunu ve hızını anlamlı biçimde iyileştirir."
                if is_tr
                else "SYNTHETIC DEMO: EHR-integrated clinical AI decision support significantly "
                "improves triage accuracy and diagnostic speed in tertiary hospitals."
            ),
            modality="causal",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            scope_caveats=[
                "Applies to tertiary hospitals with native EHR integration (synthetic_demo)."
            ],
            evidence_links=[
                EvidenceLink(
                    evidence_id="ev-demo-0001",
                    relation="supports",
                    evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                ),
                EvidenceLink(
                    evidence_id="ev-demo-0002",
                    relation="supports",
                    evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                ),
            ],
            entailment=ClaimEntailment(
                status=EntailmentStatus.SUPPORTED,
                rationale=(
                    "SENTETİK demo: Two independent L1 RCT spans corroborate tertiary EHR benefit."
                ),
                checked_at=utc_now_iso(),
            ),
        ),
        ClaimRecord(
            claim_id="clm-demo-0002",
            statement=(
                "SENTETİK DEMO: Yerel EHR entegrasyonu bulunmayan kırsal kliniklerde bağımsız "
                "yapay zekâ triyaj araçları fayda sağlamaz ve uyarı yorgunluğunu artırır."
                if is_tr
                else "SYNTHETIC DEMO: Standalone clinical AI triage tools fail to improve "
                "outcomes and raise alert override fatigue in rural clinics without native EHR."
            ),
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            scope_caveats=["Observed in single rural pragmatic trial (synthetic_demo)."],
            evidence_links=[
                EvidenceLink(
                    evidence_id="ev-demo-0003",
                    relation="supports",
                    evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                ),
            ],
            entailment=ClaimEntailment(
                status=EntailmentStatus.SUPPORTED,
                rationale="SENTETİK demo: Directly anchored to rural pragmatic trial span.",
                checked_at=utc_now_iso(),
            ),
        ),
        ClaimRecord(
            claim_id="clm-demo-0003",
            statement=(
                "SENTETİK DEMO: Yapılandırılmış hekim eğitimi, klinik karar destek uyarılarına "
                "uyumu düzenleyerek etki boyutunu sınır koşulunda korur."
                if is_tr
                else "SYNTHETIC DEMO: Structured clinician onboarding moderates adherence to "
                "clinical AI prompts and preserves positive triage performance."
            ),
            modality="correlational",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            scope_caveats=[
                "Single-site onboarding trial; needs multicenter replication (synthetic_demo)."
            ],
            evidence_links=[
                EvidenceLink(
                    evidence_id="ev-demo-0004",
                    relation="supports",
                    evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                ),
            ],
            entailment=ClaimEntailment(
                status=EntailmentStatus.PARTIALLY_SUPPORTED,
                rationale=(
                    "SENTETİK demo: Single-center moderation evidence; pending broader replication."
                ),
                checked_at=utc_now_iso(),
            ),
        ),
    ]
    for claim in claims:
        add_claim(ws, claim)

    # Validated Synthesis Graph with SUPPORTS, CONTRADICTS, QUALIFIES + 1 Gap
    graph_payload: dict[str, Any] = {
        "themes": [
            {
                "theme_id": "thm-tertiary-efficacy",
                "title": (
                    "Üçüncü Basamak EHR-Entegre Etkinlik (SENTETİK)"
                    if is_tr
                    else "Tertiary EHR-Integrated Efficacy (SYNTHETIC)"
                ),
                "claim_ids": ["clm-demo-0001"],
                "evidence_ids": ["ev-demo-0001", "ev-demo-0002"],
            },
            {
                "theme_id": "thm-rural-fatigue",
                "title": (
                    "Kırsal Klinik Çelişkisi ve Uyarı Yorgunluğu (SENTETİK)"
                    if is_tr
                    else "Rural Clinic Contradiction & Alert Fatigue (SYNTHETIC)"
                ),
                "claim_ids": ["clm-demo-0002", "clm-demo-0003"],
                "evidence_ids": ["ev-demo-0003", "ev-demo-0004"],
            },
        ],
        "edges": [
            {
                "edge_id": "edge-demo-01",
                "from_id": "ev-demo-0001",
                "to_id": "clm-demo-0001",
                "relation": "SUPPORTS",
                "reason": "Tertiary ED RCT (+14.2 pp accuracy, d = 0.48) directly supports claim.",
                "evidence_ids": ["ev-demo-0001"],
            },
            {
                "edge_id": "edge-demo-02",
                "from_id": "ev-demo-0002",
                "to_id": "clm-demo-0001",
                "relation": "SUPPORTS",
                "reason": "Multicenter replication (-18.5 min delay, d = 0.41) corroborates claim.",
                "evidence_ids": ["ev-demo-0002"],
            },
            {
                "edge_id": "edge-demo-03",
                "from_id": "ev-demo-0003",
                "to_id": "clm-demo-0002",
                "relation": "SUPPORTS",
                "reason": "Rural pragmatic trial (d = -0.08, 68% overrides) backs rural claim.",
                "evidence_ids": ["ev-demo-0003"],
            },
            {
                "edge_id": "edge-demo-04",
                "from_id": "ev-demo-0004",
                "to_id": "clm-demo-0003",
                "relation": "SUPPORTS",
                "reason": "Structured alert-fatigue onboarding trial (d = 0.22) backs claim.",
                "evidence_ids": ["ev-demo-0004"],
            },
            {
                "edge_id": "edge-demo-05",
                "from_id": "clm-demo-0002",
                "to_id": "clm-demo-0001",
                "relation": "CONTRADICTS",
                "difference_axis": "geography",
                "reason": (
                    "Rural low-EHR clinics observed d = -0.08 and 68% override fatigue, "
                    "contradicting universal effectiveness claims."
                ),
                "evidence_ids": ["ev-demo-0003"],
            },
            {
                "edge_id": "edge-demo-06",
                "from_id": "clm-demo-0003",
                "to_id": "clm-demo-0001",
                "relation": "QUALIFIES",
                "difference_axis": "method",
                "reason": (
                    "Structured clinician onboarding moderates whether real-world teams sustain "
                    "triage accuracy gains."
                ),
                "evidence_ids": ["ev-demo-0004"],
            },
        ],
        "gaps": [
            {
                "gap_id": "gap-demo-01",
                "statement": (
                    "SENTETİK DEMO: Kırsal hastanelerde yerel EHR entegrasyonu + yapılandırılmış "
                    "eğitim kombinasyonunu sınayan çok merkezli RCT eksikliği."
                    if is_tr
                    else "SYNTHETIC DEMO: Lack of multicenter RCTs combining lightweight EHR "
                    "integration with alert-fatigue onboarding in rural clinics."
                ),
                "supporting_evidence_ids": ["ev-demo-0003", "ev-demo-0004"],
                "priority": "high",
            }
        ],
    }
    graph = SynthesisGraph.model_validate(graph_payload)
    graph_path = synthesis_graph_path(ws)
    write_json(graph_path, graph.model_dump(mode="json", by_alias=True))
    record_event(
        ws,
        activity_type="claim_synthesize",
        tool_name="ri demo",
        used_entity_ids=["ev-demo-0001", "ev-demo-0002", "ev-demo-0003", "ev-demo-0004"],
        generated_entity_ids=["clm-demo-0001", "clm-demo-0002", "clm-demo-0003"],
        summary_note=(
            "Saved structurally validated synthetic_demo SynthesisGraph "
            "(ADR-009 isolated; contains CONTRADICTS + QUALIFIES + ResearchGap)."
        ),
    )
    analysis = analyze_synthesis_graph(graph, workspace=ws)
    return {
        "edges_count": len(graph.edges),
        "contradictions_count": sum(1 for e in graph.edges if e.relation == "CONTRADICTS"),
        "spof_sources_count": int(analysis["summary"]["spof_sources_count"]),
        "gaps_count": len(graph.gaps),
    }


def _populate_demo_appraisals(ws: Workspace, locale: Locale) -> dict[str, Any]:
    """Record 4 Cochrane RoB 2 appraisals for the included L1 studies."""
    outcome = (
        "Acil Triyaj Doğruluğu (SENTETİK)"
        if locale == "tr"
        else "Emergency Triage Accuracy (SYNTHETIC)"
    )
    low_all = {"D1": "low", "D2": "low", "D3": "low", "D4": "low", "D5": "low"}
    specs = [
        ("src-demo-0001", "Kaya2025Demo", low_all),
        (
            "src-demo-0002",
            "Demir2024Demo",
            {"D1": "low", "D2": "some_concerns", "D3": "low", "D4": "low", "D5": "low"},
        ),
        (
            "src-demo-0003",
            "Chen2024Demo",
            {"D1": "low", "D2": "high", "D3": "some_concerns", "D4": "low", "D5": "low"},
        ),
        ("src-demo-0004", "Ozkan2023Demo", low_all),
    ]
    overall_dist: dict[str, int] = {}
    for sid, label, doms in specs:
        res = record_appraisal(
            ws,
            {
                "source_id": sid,
                "study_label": label,
                "tool": "rob2",
                "outcome": outcome,
                "domains": doms,
                "assessor_id": "demo-methodologist",
                "assessor_kind": "human",
                "notes": "SENTETİK / synthetic_demo RoB 2 appraisal.",
            },
        )
        ov = str(res["appraisal"]["overall_judgment"])
        overall_dist[ov] = overall_dist.get(ov, 0) + 1
    return {"count": len(specs), "tool": "rob2", "overall_distribution": overall_dist}


def _write_demo_draft_and_audit_stats(ws: Workspace, locale: Locale) -> tuple[Path, dict[str, Any]]:
    """Write a synthetic draft with 1 intentional statcheck error and audit it."""
    draft_path = ws.outputs_dir / "drafts" / "demo-synthetic-draft.md"
    if locale == "tr":
        content = (
            "# SENTETİK DEMO Taslak — Klinik Yapay Zekâ Triyaj Bulguları (synthetic_demo)\n\n"
            "> **UYARI (SENTETİK / synthetic_demo):** Bu dosya yalnızca `ri demo` aracıyla "
            "üretilmiş sentetik bir doğrulama örneğidir; gerçek deneysel bulgu değildir.\n\n"
            "## Bulgular (SENTETİK)\n\n"
            "Üçüncü basamak EHR-entegre grupta triyaj doğruluğu anlamlı düzeyde artmıştır "
            "[@Kaya2025Demo; @Demir2024Demo], t(62) = 2.85, p = .006.\n\n"
            "Kırsal alt-grup analizinde (kasıtlı `statcheck` hatası örneği) bildirilen "
            "test istatistiği tutarsızdır [@Chen2024Demo]: t(48) = 1.20, p = .012.\n"
        )
    else:
        content = (
            "# SYNTHETIC DEMO Draft — Clinical AI Triage Findings (synthetic_demo)\n\n"
            "> **WARNING (SENTETİK / synthetic_demo):** This draft is generated offline by "
            "`ri demo` purely for verification demonstration; do not report as real results.\n\n"
            "## Results (SYNTHETIC)\n\n"
            "In tertiary EHR-integrated emergency departments, AI decision support significantly "
            "improved triage accuracy [@Kaya2025Demo; @Demir2024Demo], t(62) = 2.85, p = .006.\n\n"
            "In a rural subgroup check (intentional `statcheck` inconsistency demo), the reported "
            "statistic contradicts its p-value [@Chen2024Demo]: t(48) = 1.20, p = .012.\n"
        )
    write_text_utf8(draft_path, content)
    stats_report = run_stats_integrity(
        ws,
        docs=[draft_path],
        claims=False,
        checks=["statcheck"],
    )
    return draft_path, stats_report


def _write_demo_meta_input(ws: Workspace) -> Path:
    """Write a synthetic 4-study meta-analysis payload matching ``src-demo-0001..0004``."""
    meta_path = ws.analysis_dir / "demo-meta-input.json"
    payload = {
        "data_origin": "synthetic_demo",
        "measure": "generic",
        "estimator": "reml",
        "ci_method": "mkh",
        "studies": [
            {
                "study_id": "Kaya2025Demo",
                "source_id": "src-demo-0001",
                "yi": 0.48,
                "sei": 0.11,
                "n": 320,
            },
            {
                "study_id": "Demir2024Demo",
                "source_id": "src-demo-0002",
                "yi": 0.41,
                "sei": 0.10,
                "n": 410,
            },
            {
                "study_id": "Chen2024Demo",
                "source_id": "src-demo-0003",
                "yi": -0.08,
                "sei": 0.12,
                "n": 260,
            },
            {
                "study_id": "Ozkan2023Demo",
                "source_id": "src-demo-0004",
                "yi": 0.22,
                "sei": 0.14,
                "n": 190,
            },
        ],
    }
    write_json(meta_path, payload)
    return meta_path


def create_demo_workspace(
    target_dir: Path | str = "research-intel-demo",
    *,
    pack: DemoPackId = "literature-review",
    locale: Locale = "tr",
    force: bool = False,
) -> dict[str, Any]:
    """Build a complete, 100% offline ``SENTETİK / synthetic_demo`` workspace in <3s."""
    t0 = time.perf_counter()
    if pack not in VALID_DEMO_PACKS:
        raise ValueError(
            f"Unsupported demo pack {pack!r}; expected one of {', '.join(VALID_DEMO_PACKS)}."
        )
    if locale not in VALID_DEMO_LOCALES:
        raise ValueError(
            f"Unsupported demo locale {locale!r}; expected one of {', '.join(VALID_DEMO_LOCALES)}."
        )

    title = (
        "SENTETİK DEMO — Klinik Yapay Zekâ Karar Destek Sentezi (synthetic_demo)"
        if locale == "tr"
        else "SYNTHETIC DEMO — Clinical AI Decision Support Synthesis (synthetic_demo)"
    )
    target_path = Path(target_dir)
    if target_path.is_symlink():
        raise PathEscapeError(f"Demo workspace target must not be a symlink: {target_path}")
    if target_path.exists():
        if target_path.is_file() or not target_path.is_dir():
            raise FileExistsError(
                f"Demo target path already exists and is not a directory: {target_path}"
            )
        if not force and any(target_path.iterdir()):
            raise FileExistsError(
                f"Demo target directory is not empty: {target_path}; "
                "pass force=True or choose an empty/new directory."
            )

    ws = Workspace.init_workspace(
        target_path,
        pack_id=pack,
        locale=locale,
        title=title,
        project_type=_PACK_PROJECT_TYPE[pack],
        force=force,
        with_templates=False,
    )

    if force:
        for stale_file in (
            ws.sources_dir / "screening.jsonl",
            ws.sources_dir / "screening_rubric.json",
            ws.sources_dir / "search_log.jsonl",
            ws.sources_dir / "appraisal.jsonl",
            synthesis_graph_path(ws),
        ):
            if stale_file.is_file():
                stale_file.unlink()
        if ws.screening_dir.is_dir():
            for pkt in ws.screening_dir.glob("*.json"):
                if pkt.is_file():
                    pkt.unlink()

    # 1. Populate 6 synthetic_demo catalog sources (1 RETRACTED + 1 L2 + 4 L1)
    sources = _build_demo_sources(locale)
    ws.save_catalog(SourceCatalog(sources=sources))

    # 2. PRISMA 2020 search log + rubric + dual screening + 1 resolved conflict
    screening_summary = _run_demo_screening(ws, locale)

    # 3. Evidence (4 synthetic_demo), Claims (3), and Synthesis Graph (with CONTRADICTS)
    knowledge_summary = _populate_demo_knowledge(ws, locale)

    # 4. RoB 2 critical appraisals (4 included L1 studies)
    appraisal_summary = _populate_demo_appraisals(ws, locale)

    # 5. Intentional statcheck-inconsistent draft + deterministic audit catch
    draft_path, stats_report = _write_demo_draft_and_audit_stats(ws, locale)
    statcheck_findings = [
        {
            "code": str(f.get("code", "")),
            "severity": str(f.get("severity", "")),
            "message": str(f.get("message", "")),
        }
        for f in stats_report.get("findings") or []
    ]

    # 6. Synthetic meta-analysis input + auto-generated PRISMA SVG + HTML Evidence Dossier
    meta_path = _write_demo_meta_input(ws)

    prisma_res = export_prisma_flow(ws, fmt="svg", locale=locale, strict=True)
    prisma_svg_path = (ws.outputs_dir / "prisma-flow.svg").resolve()
    svg_payload = prisma_res.get("svg")
    if not prisma_res.get("ok") or not isinstance(svg_payload, str):
        raise RuntimeError(
            f"Demo PRISMA 2020 flow validation unexpectedly failed: {prisma_res.get('errors')}"
        )
    write_text_utf8(prisma_svg_path, svg_payload, atomic=True)

    dossier_info = export_html_dossier(
        ws,
        out_path=None,
        meta_input=meta_path,
        locale=locale,
        record_provenance=True,
    )
    dossier_path = Path(str(dossier_info["output_path"]))

    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri demo",
        output_sha256=str(dossier_info["sha256"]),
        summary_note=(
            f"Generated offline synthetic_demo workspace ({pack}, {locale}) with 6 sources, "
            "PRISMA SVG, Synthesis Graph, RoB 2, statcheck trap, and HTML Evidence Dossier."
        ),
    )
    prov_chain = verify_provenance_chain(ws)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "workspace_root": str(ws.root),
        "workspace_id": ws.load_config().workspace_id,
        "pack": pack,
        "locale": locale,
        "data_origin": "synthetic_demo",
        "synthetic_disclaimer": "SENTETİK / synthetic_demo (ADR-009 isolated demo workspace)",
        "elapsed_ms": elapsed_ms,
        "counts": {
            "sources_total": len(sources),
            "l1_fulltext_sources": 4,
            "l2_abstract_only_sources": 1,
            "retracted_blocked_sources": 1,
            "evidence_units": 4,
            "claims": 3,
            "synthesis_edges": knowledge_summary["edges_count"],
            "synthesis_contradictions": knowledge_summary["contradictions_count"],
            "synthesis_spof_sources": knowledge_summary["spof_sources_count"],
            "rob2_appraisals": appraisal_summary["count"],
            "provenance_events": int(prov_chain.get("events_total", 0)),
        },
        "caught_findings": {
            "retracted_source_quarantined": {
                "source_id": "src-demo-0006",
                "citekey": "Vance2022RetractedDemo",
                "tier": EvidenceTier.RETRACTED_BLOCKED.value,
            },
            "abstract_only_flagged": {
                "source_id": "src-demo-0005",
                "citekey": "Patel2025AbstractDemo",
                "tier": EvidenceTier.L2_ABSTRACT_ONLY.value,
                "prisma_disposition": "full_text_not_retrieved",
            },
            "screening_conflict_resolved": screening_summary,
            "synthesis_contradiction": {
                "edge_id": "edge-demo-05",
                "from_id": "clm-demo-0002",
                "to_id": "clm-demo-0001",
                "relation": "CONTRADICTS",
                "difference_axis": "geography",
            },
            "rob2_overall_distribution": appraisal_summary["overall_distribution"],
            "statcheck_inconsistency_caught": {
                "draft_path": str(draft_path),
                "ok": bool(stats_report.get("ok", False)),
                "errors_count": int(stats_report["summary"]["errors"]),
                "findings": statcheck_findings,
            },
            "provenance_chain": {
                "ok": bool(prov_chain.get("ok", False)),
                "events_total": int(prov_chain.get("events_total", 0)),
                "head_sha256": prov_chain.get("head_sha256"),
            },
        },
        "artifacts": {
            "prisma_flow_svg": str(prisma_svg_path),
            "evidence_dossier_html": str(dossier_path),
            "synthesis_graph_json": str((ws.knowledge_dir / "synthesis_graph.json").resolve()),
            "appraisal_jsonl": str((ws.sources_dir / "appraisal.jsonl").resolve()),
            "synthetic_draft_md": str(draft_path.resolve()),
            "demo_meta_input_json": str(meta_path.resolve()),
        },
        "provenance_event_id": prov.prov_id,
    }


def format_demo_human_summary(result: dict[str, Any]) -> str:
    """Format a crisp bilingual human-readable summary for ``ri demo``."""
    loc = cast(Locale, result.get("locale", "tr"))
    caught = result["caught_findings"]
    arts = result["artifacts"]
    st_catch = caught["statcheck_inconsistency_caught"]
    ret_ck = caught["retracted_source_quarantined"]["citekey"]
    abs_ck = caught["abstract_only_flagged"]["citekey"]
    rob_dist = caught["rob2_overall_distribution"]
    chain = caught["provenance_chain"]
    first_msg = (
        st_catch["findings"][0]["code"] + ": " + st_catch["findings"][0]["message"]
        if st_catch["findings"]
        else "none"
    )
    if loc == "tr":
        lines = [
            f"[OK] ri demo — Çevrimdışı SENTETİK / synthetic_demo ({result['elapsed_ms']} ms)",
            f"  Dizin        : {result['workspace_root']}",
            f"  Paket / Dil  : {result['pack']} / {loc}",
            "  Etiket       : SENTETİK / synthetic_demo (0 internet, 0 API anahtarı)",
            "",
            "Yakalanan Bilimsel Bütünlük Bulguları:",
            f"  1. Geri Çekilmiş Kaynak Karantinası : {ret_ck} (RETRACTED_BLOCKED)",
            f"  2. Yalnızca Özet Uyarı Katmanı      : {abs_ck} (L2_ABSTRACT_ONLY)",
            "  3. PRISMA Çatışma Çözümü            : src-demo-0004 (insan hakem onayı)",
            "  4. Sentez Grafı Çelişkisi           : clm-demo-0002 CONTRADICTS clm-demo-0001",
            f"  5. RoB 2 Dağılımı                   : {rob_dist}",
            f"  6. statcheck Taslak Yakalaması      : {first_msg}",
            f"  7. Provenance SHA-256 Zinciri       : ok={chain['ok']} ({chain['events_total']})",
            "",
            "Oluşturulan Çıktılar:",
            f"  - HTML Evidence Dossier : {arts['evidence_dossier_html']}",
            f"  - PRISMA 2020 SVG       : {arts['prisma_flow_svg']}",
            f"  - Sentez Grafı JSON     : {arts['synthesis_graph_json']}",
            f"  - Sentetik Taslak (MD)  : {arts['synthetic_draft_md']}",
        ]
        return "\n".join(lines)

    lines = [
        f"[OK] ri demo — Offline SYNTHETIC / synthetic_demo ({result['elapsed_ms']} ms)",
        f"  Directory    : {result['workspace_root']}",
        f"  Pack / Lang  : {result['pack']} / {loc}",
        "  Origin       : SENTETİK / synthetic_demo (0 internet, 0 API keys)",
        "",
        "Caught Scientific Integrity Highlights:",
        f"  1. Retracted Source Quarantined : {ret_ck} (RETRACTED_BLOCKED)",
        f"  2. Abstract-Only Tier Flagged   : {abs_ck} (L2_ABSTRACT_ONLY)",
        "  3. PRISMA Conflict Resolved     : src-demo-0004 (human tie-break)",
        "  4. Synthesis Contradiction      : clm-demo-0002 CONTRADICTS clm-demo-0001",
        f"  5. RoB 2 Appraisal Distribution : {rob_dist}",
        f"  6. statcheck Draft Catch        : {first_msg}",
        f"  7. Provenance SHA-256 Chain     : ok={chain['ok']} ({chain['events_total']})",
        "",
        "Generated Artifacts:",
        f"  - HTML Evidence Dossier : {arts['evidence_dossier_html']}",
        f"  - PRISMA 2020 SVG       : {arts['prisma_flow_svg']}",
        f"  - Synthesis Graph JSON  : {arts['synthesis_graph_json']}",
        f"  - Synthetic Draft (MD)  : {arts['synthetic_draft_md']}",
    ]
    return "\n".join(lines)


__all__ = [
    "DemoPackId",
    "VALID_DEMO_LOCALES",
    "VALID_DEMO_PACKS",
    "create_demo_workspace",
    "format_demo_human_summary",
]
